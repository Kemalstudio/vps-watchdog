#!/usr/bin/env python3
"""vps-watchdog: lightweight VPS monitoring with Telegram alerts.

Runs once, checks the server, sends a message only when something changes,
then exits. A systemd timer starts it every minute. Standard library only.
"""

import argparse
import http.client
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple

__version__ = "1.1.0"

DEFAULT_CONFIG = "/etc/vps-watchdog/config.env"
DEFAULT_STATE_DIR = "/var/lib/vps-watchdog"
SSL_CACHE_SECONDS = 6 * 3600
TELEGRAM_LIMIT = 4000
PAIR_SECONDS = 180

# key: "group:name", used to remember the check between runs
# after: how many failed runs in a row are needed before an alert
Result = namedtuple("Result", "key title ok detail after")
Event = namedtuple("Event", "kind key text")


# --- languages -------------------------------------------------------------

LANGUAGES = ("en", "ru")
language = "en"

# English text -> Russian text. A missing line is simply shown in English.
RUSSIAN = {
    "Memory": "Память",
    "Disk %s": "Диск %s",
    "Service %s": "Сервис %s",
    "Unit %s": "Юнит %s",
    "Check %s": "Проверка %s",
    "%.0f%% (limit %d%%)": "%.0f%% (лимит %d%%)",
    "%.0f%% used, %.1f GB free (limit %d%%)": "занято %.0f%%, свободно %.1f ГБ (лимит %d%%)",
    "top: %s": "больше всех: %s",
    "cannot check: %s": "не удалось проверить: %s",
    "cannot run, see journalctl -u vps-watchdog":
        "не запускается, смотри journalctl -u vps-watchdog",
    "expires in %d days": "осталось дней: %d",
    "active": "работает",
    "inactive": "остановлен",
    "failed": "упал с ошибкой",
    "activating": "запускается",
    "deactivating": "останавливается",
    "less than a minute": "меньше минуты",
    "%d min": "%d мин",
    "%d h %d min": "%d ч %d мин",
    "%d d %d h": "%d д %d ч",
    "%s (lasted %s)": "%s (длилось %s)",
    "%s (for %s)": "%s (уже %s)",
    "🔴 Problem on %s": "🔴 Проблема на %s",
    "🟠 Still failing on %s": "🟠 Всё ещё не работает на %s",
    "🟢 Recovered on %s": "🟢 Восстановлено на %s",
    "📋 Daily report for %s": "📋 Отчёт за день: %s",
    "🔄 %s was restarted": "🔄 Сервер %s перезагрузился",
    "✅ vps-watchdog is connected on %s": "✅ vps-watchdog подключён на %s",
    "Test message sent.": "Тестовое сообщение отправлено.",
    "Report sent.": "Отчёт отправлен.",
    "Messages are now in English.": "Теперь сообщения на русском.",
    "OK": "ОК",
    "FAIL": "СБОЙ",
    "error: %s": "ошибка: %s",
    "Telegram answered %d: %s": "Telegram ответил %d: %s",
    "cannot reach Telegram: %s": "нет связи с Telegram: %s",
    "open your bot and press Start": "открой своего бота и нажми Start",
    "nobody opened the link in time": "ссылку никто не открыл вовремя",
    "Open this link and press Start:": "Открой эту ссылку и нажми Start:",
    "Waiting...": "Жду...",
}


def t(text):
    return RUSSIAN.get(text, text) if language == "ru" else text


def set_language(name):
    global language
    if name not in LANGUAGES:
        raise ValueError("MESSAGE_LANG must be one of: %s" % ", ".join(LANGUAGES))
    language = name


# --- configuration ---------------------------------------------------------

def parse_env(text):
    """Parse simple KEY=value lines (a subset of systemd's EnvironmentFile)."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def as_bool(value):
    return value.strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self, values):
        def number(key, default):
            raw = values.get(key) or default
            try:
                return int(raw)
            except ValueError:
                raise ValueError("%s must be a whole number, got %r" % (key, raw))

        self.bot_token = values.get("BOT_TOKEN", "")
        self.chat_id = values.get("CHAT_ID", "")
        self.server_name = values.get("SERVER_NAME") or socket.gethostname()
        self.language = (values.get("MESSAGE_LANG") or "en").strip().lower()
        self.telegram_api = (values.get("TELEGRAM_API") or "https://api.telegram.org").rstrip("/")
        self.cpu_limit = number("CPU_LIMIT", 90)
        self.memory_limit = number("MEMORY_LIMIT", 90)
        self.disk_limit = number("DISK_LIMIT", 85)
        self.disk_paths = (values.get("DISK_PATHS") or "/").split()
        self.services = values.get("SERVICES", "").split()
        self.check_failed_units = as_bool(values.get("CHECK_FAILED_UNITS") or "true")
        self.ignore_units = values.get("IGNORE_UNITS", "").split()
        self.ssl_domains = values.get("SSL_DOMAINS", "").split()
        self.ssl_days = number("SSL_DAYS", 14)
        self.fail_after = max(1, number("FAIL_AFTER", 3))
        self.remind_hours = number("REMIND_HOURS", 24)
        self.notify_reboot = as_bool(values.get("NOTIFY_REBOOT") or "true")
        self.report_hour = number("DAILY_REPORT_HOUR", -1)
        if not -1 <= self.report_hour <= 23:
            raise ValueError("DAILY_REPORT_HOUR must be between 0 and 23, or empty")
        self.heartbeat_url = values.get("HEARTBEAT_URL", "")
        if self.heartbeat_url and not self.heartbeat_url.startswith(("https://", "http://")):
            raise ValueError("HEARTBEAT_URL must start with https:// or http://")


def load_config(path):
    values = {}
    try:
        with open(path, encoding="utf-8") as handle:
            values = parse_env(handle.read())
    except FileNotFoundError:
        pass
    except PermissionError:
        # Under systemd the file is root-only and arrives through the environment.
        if "BOT_TOKEN" not in os.environ:
            raise
    values.update(os.environ)
    return Config(values)


# --- checks ----------------------------------------------------------------

def parse_cpu(text):
    """Return (busy, total) ticks from the first line of /proc/stat."""
    # user nice system idle iowait irq softirq steal
    ticks = [int(part) for part in text.splitlines()[0].split()[1:9]]
    total = sum(ticks)
    return total - ticks[3] - ticks[4], total


def read_file(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def parse_process(text):
    """Return (name, cpu ticks, memory pages) from /proc/PID/stat."""
    name, _, rest = text.partition("(")[2].rpartition(")")  # a name may contain ")"
    fields = rest.split()
    return name, int(fields[11]) + int(fields[12]), int(fields[21])


def read_processes():
    processes = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            processes[pid] = parse_process(read_file("/proc/%s/stat" % pid))
        except (OSError, ValueError, IndexError):
            pass  # the process has already exited
    return processes


def format_top(usage, total):
    """Describe the three biggest users: usage is a list of (name, amount)."""
    sums = {}
    for name, amount in usage:
        sums[name] = sums.get(name, 0) + amount
    biggest = sorted(sums.items(), key=lambda item: -item[1])[:3]
    parts = ["%s %.0f%%" % (name, 100.0 * amount / max(1, total))
             for name, amount in biggest if 100.0 * amount >= total]
    return ", " + t("top: %s") % ", ".join(parts) if parts else ""


def check_cpu(config, state, now):
    busy1, total1 = parse_cpu(read_file("/proc/stat"))
    time.sleep(1)
    busy2, total2 = parse_cpu(read_file("/proc/stat"))
    percent = 100.0 * (busy2 - busy1) / max(1, total2 - total1)
    ok = percent < config.cpu_limit
    detail = t("%.0f%% (limit %d%%)") % (percent, config.cpu_limit)
    if not ok:  # measure processes only when there is something to explain
        before = read_processes()
        time.sleep(1)
        after, total3 = read_processes(), parse_cpu(read_file("/proc/stat"))[1]
        usage = [(name, ticks - before[pid][1])
                 for pid, (name, ticks, _) in after.items() if pid in before]
        detail += format_top(usage, total3 - total2)
    return [Result("cpu:total", "CPU", ok, detail, config.fail_after)]


def memory_percent(text):
    values = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        if rest.split():
            values[name] = int(rest.split()[0])
    return 100.0 * (values["MemTotal"] - values["MemAvailable"]) / values["MemTotal"]


def check_memory(config, state, now):
    percent = memory_percent(read_file("/proc/meminfo"))
    ok = percent < config.memory_limit
    detail = t("%.0f%% (limit %d%%)") % (percent, config.memory_limit)
    if not ok:
        usage = [(name, pages) for name, _, pages in read_processes().values()]
        detail += format_top(usage, os.sysconf("SC_PHYS_PAGES"))
    return [Result("memory:total", t("Memory"), ok, detail, config.fail_after)]


def check_disk(config, state, now):
    results = []
    for path in config.disk_paths:
        try:
            usage = shutil.disk_usage(path)
        except OSError as error:
            results.append(Result("disk:" + path, t("Disk %s") % path, False,
                                  t("cannot check: %s") % error.strerror, 1))
            continue
        # Same formula as df: space reserved for root does not count as free.
        percent = 100.0 * usage.used / max(1, usage.used + usage.free)
        results.append(Result("disk:" + path, t("Disk %s") % path, percent < config.disk_limit,
                              t("%.0f%% used, %.1f GB free (limit %d%%)")
                              % (percent, usage.free / 1e9, config.disk_limit), 1))
    return results


def systemctl(*args):
    done = subprocess.run(("systemctl",) + args, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True, timeout=10)
    if not done.stdout.strip() and done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or "systemctl failed")
    return done.stdout


def unit_name(name):
    return name if "." in name else name + ".service"


def check_services(config, state, now):
    results = []
    for name in config.services:
        status = systemctl("is-active", unit_name(name)).strip()
        results.append(Result("service:" + unit_name(name), t("Service %s") % name,
                              status == "active", t(status), 2))
    return results


def parse_failed_units(text):
    return [line.split()[0] for line in text.splitlines() if line.strip()]


def check_units(config, state, now):
    if not config.check_failed_units:
        return []
    skip = {unit_name(name) for name in config.services + config.ignore_units}
    skip.add("vps-watchdog.service")
    output = systemctl("list-units", "--state=failed", "--plain", "--no-legend", "--full")
    return [Result("unit:" + unit, t("Unit %s") % unit, False, t("failed"), 2)
            for unit in parse_failed_units(output) if unit not in skip]


def certificate_expiry(domain):
    host, _, port = domain.partition(":")
    context = ssl.create_default_context()
    with socket.create_connection((host, int(port or 443)), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname=host) as secure:
            return ssl.cert_time_to_seconds(secure.getpeercert()["notAfter"])


def check_ssl(config, state, now):
    cache = state.setdefault("ssl", {})
    for domain in list(cache):
        if domain not in config.ssl_domains:
            del cache[domain]
    results = []
    for domain in config.ssl_domains:
        key, title = "ssl:" + domain, "SSL " + domain
        entry = cache.get(domain)
        expiring = entry and entry["expires"] - now < config.ssl_days * 86400
        # Re-check an expiring certificate every run, to notice the renewal at once.
        if not entry or expiring or now - entry["checked"] > SSL_CACHE_SECONDS:
            try:
                entry = {"expires": certificate_expiry(domain), "checked": now}
                cache[domain] = entry
            except ssl.SSLCertVerificationError as error:
                cache.pop(domain, None)
                results.append(Result(key, title, False, error.verify_message, 1))
                continue
            except (OSError, ValueError) as error:
                results.append(Result(key, title, False, t("cannot check: %s") % error,
                                      config.fail_after))
                continue
        days = int((entry["expires"] - now) // 86400)
        results.append(Result(key, title, days >= config.ssl_days,
                              t("expires in %d days") % days, 1))
    return results


CHECKS = [
    ("cpu", check_cpu),
    ("memory", check_memory),
    ("disk", check_disk),
    ("service", check_services),
    ("unit", check_units),
    ("ssl", check_ssl),
]


def run_checks(config, state, now):
    """Return (results, broken): broken groups could not be checked this run."""
    results, broken = [], set()
    for group, check in CHECKS:
        try:
            results.extend(check(config, state, now))
        except Exception as error:  # one broken check must not stop the others
            broken.add(group)
            print("check %s failed: %s" % (group, error), file=sys.stderr)
            results.append(Result("check:" + group, t("Check %s") % group, False,
                                  t("cannot run, see journalctl -u vps-watchdog"),
                                  config.fail_after))
    return results, broken


# --- what to report --------------------------------------------------------

def format_duration(seconds):
    minutes = max(0, int(seconds // 60))
    if not minutes:
        return t("less than a minute")
    if minutes < 60:
        return t("%d min") % minutes
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return t("%d h %d min") % (hours, minutes)
    return t("%d d %d h") % divmod(hours, 24)


def evaluate(results, broken, checks, now, remind_hours):
    """Update failure counters in `checks` and return the events to send."""
    events, seen = [], set()
    for result in results:
        seen.add(result.key)
        entry = checks.get(result.key)
        if result.ok:
            if entry and entry["alerted"]:
                events.append(Event("recovered", result.key, t("%s (lasted %s)") % (
                    "%s: %s" % (result.title, result.detail),
                    format_duration(now - entry["since"]))))
            else:
                checks.pop(result.key, None)
            continue
        if not entry:
            entry = checks[result.key] = {"fails": 0, "since": now, "alerted": 0,
                                          "title": result.title}
        entry["fails"] += 1
        text = "%s: %s" % (result.title, result.detail)
        if not entry["alerted"]:
            if entry["fails"] >= result.after:
                events.append(Event("problem", result.key, text))
        elif remind_hours > 0 and now - entry["alerted"] >= remind_hours * 3600:
            events.append(Event("reminder", result.key, t("%s (for %s)") % (
                text, format_duration(now - entry["since"]))))

    # A failed unit that is no longer listed has recovered.
    for key in list(checks):
        if key in seen or key.split(":", 1)[0] in broken:
            continue
        entry = checks[key]
        if entry["alerted"]:
            events.append(Event("recovered", key, t("%s (lasted %s)") % (
                "%s: %s" % (entry["title"], t("OK")), format_duration(now - entry["since"]))))
        else:
            del checks[key]
    return events


def mark_sent(events, checks, now):
    """Call only after Telegram accepted the message, so nothing gets lost."""
    for event in events:
        if event.kind == "recovered":
            checks.pop(event.key, None)
        else:
            checks[event.key]["alerted"] = now


def format_message(server_name, events):
    sections = [("problem", "🔴 Problem on %s"), ("reminder", "🟠 Still failing on %s"),
                ("recovered", "🟢 Recovered on %s")]
    parts = []
    for kind, heading in sections:
        lines = ["• " + event.text for event in events if event.kind == kind]
        if lines:
            parts.append("%s\n%s" % (t(heading) % server_name, "\n".join(lines)))
    return "\n\n".join(parts)


def format_report(server_name, results):
    lines = [t("📋 Daily report for %s") % server_name]
    lines += ["%s %s: %s" % ("🟢" if result.ok else "🔴", result.title, result.detail)
              for result in results]
    return "\n".join(lines)


def report_due(config, state, now):
    """Return today's date if the report must be sent now, otherwise None."""
    local = time.localtime(now)
    today = time.strftime("%Y-%m-%d", local)
    if local.tm_hour == config.report_hour and state.get("report_date") != today:
        return today
    return None


# --- Telegram and state ----------------------------------------------------

class Unreachable(RuntimeError):
    """Telegram did not answer, so it makes sense to try again."""


def retry(action, attempts=3):
    for _ in range(attempts - 1):
        try:
            return action()
        except Unreachable:
            time.sleep(2)
    return action()


def call_telegram(config, method, params=None, timeout=10):
    if not config.bot_token:
        raise RuntimeError("BOT_TOKEN is not set")
    url = "%s/bot%s/%s" % (config.telegram_api, config.bot_token, method)
    data = urllib.parse.urlencode(params or {}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=timeout) as response:
            return json.loads(response.read().decode())["result"]
    except urllib.error.HTTPError as error:
        try:
            reason = json.loads(error.read().decode())["description"]
        except (ValueError, KeyError):
            reason = error.reason
        if "chat not found" in reason:
            reason += " (%s)" % t("open your bot and press Start")
        raise RuntimeError(t("Telegram answered %d: %s") % (error.code, reason))
    except (OSError, http.client.HTTPException) as error:
        raise Unreachable(t("cannot reach Telegram: %s") % getattr(error, "reason", error))


def send_telegram(config, text):
    if not config.chat_id:
        raise RuntimeError("CHAT_ID is not set")
    if len(text) > TELEGRAM_LIMIT:
        text = text[:TELEGRAM_LIMIT] + "\n…"
    call_telegram(config, "sendMessage", {"chat_id": config.chat_id, "text": text})


def find_chat(updates, code):
    """Return the chat that sent the one-time code, so a stranger cannot be paired."""
    for update in updates:
        message = update.get("message") or {}
        if message.get("text", "").split()[-1:] == [code]:
            return message["chat"]["id"]
    return None


def send_heartbeat(config):
    """Tell an external service we are alive. It raises the alarm when this stops."""
    try:
        with urllib.request.urlopen(config.heartbeat_url, timeout=5) as response:
            response.read()
    except (OSError, ValueError) as error:
        print("heartbeat failed: %s" % getattr(error, "reason", error), file=sys.stderr)


def load_state(path):
    try:
        state = json.loads(read_file(path))
        if isinstance(state, dict) and isinstance(state.get("checks"), dict):
            return state
    except (FileNotFoundError, ValueError):
        pass
    return {"checks": {}, "ssl": {}}


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(temporary, path)


# --- commands --------------------------------------------------------------

def command_run(config):
    directory = os.environ.get("STATE_DIRECTORY") or DEFAULT_STATE_DIR
    path = os.path.join(directory, "state.json")
    state, now = load_state(path), time.time()
    results, broken = run_checks(config, state, now)
    events = evaluate(results, broken, state["checks"], now, config.remind_hours)
    # State changes only after Telegram accepted the message, so nothing gets lost.
    try:
        boot_id = read_file("/proc/sys/kernel/random/boot_id").strip()
        if config.notify_reboot and state.get("boot_id", boot_id) != boot_id:
            send_telegram(config, t("🔄 %s was restarted") % config.server_name)
        state["boot_id"] = boot_id
        if events:
            send_telegram(config, format_message(config.server_name, events))
            mark_sent(events, state["checks"], now)
            print("sent %d event(s)" % len(events))
        today = report_due(config, state, now)
        if today:
            send_telegram(config, format_report(config.server_name, results))
            state["report_date"] = today
    finally:
        save_state(path, state)
    # Skipped when Telegram fails: the external service then reports the silence.
    if config.heartbeat_url:
        send_heartbeat(config)
    return 0


def command_status(config):
    results, _ = run_checks(config, {}, time.time())
    for result in results:
        print("%-5s %-28s %s" % (t("OK") if result.ok else t("FAIL"), result.title, result.detail))
    return 0 if all(result.ok for result in results) else 1


def command_test(config):
    text = t("✅ vps-watchdog is connected on %s") % config.server_name
    retry(lambda: send_telegram(config, text))
    print(t("Test message sent."))
    return 0


def command_report(config):
    results, _ = run_checks(config, {}, time.time())
    send_telegram(config, format_report(config.server_name, results))
    print(t("Report sent."))
    return 0


def command_pair(config):
    """Print the chat ID of whoever opens the one-time link. Used by install.sh."""
    code = secrets.token_hex(8)
    bot = retry(lambda: call_telegram(config, "getMe"))["username"]
    print("%s\n\n  https://t.me/%s?start=%s\n\n%s" % (
        t("Open this link and press Start:"), bot, code, t("Waiting...")), file=sys.stderr)
    deadline, offset = time.time() + PAIR_SECONDS, 0
    while time.time() < deadline:
        try:
            updates = call_telegram(config, "getUpdates",
                                    {"offset": offset, "timeout": 10}, timeout=20)
        except Unreachable:  # a lost connection is normal here, keep waiting
            time.sleep(2)
            continue
        chat_id = find_chat(updates, code)
        if chat_id is not None:
            print(chat_id)
            return 0
        if updates:
            offset = updates[-1]["update_id"] + 1
        time.sleep(1)
    raise RuntimeError(t("nobody opened the link in time"))


def command_lang(path, name):
    """Change MESSAGE_LANG in the settings file and leave the rest as it is."""
    set_language(name)
    setting, lines = "MESSAGE_LANG=" + name, read_file(path).splitlines()
    found = [i for i, line in enumerate(lines) if line.startswith("MESSAGE_LANG=")]
    for i in found:
        lines[i] = setting
    if not found:  # settings from version 1.0
        lines.append(setting)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    print(t("Messages are now in English."))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="vps-watchdog", description=__doc__.split("\n")[0])
    parser.add_argument("command", nargs="?", default="status",
                        choices=["status", "test", "report", "lang", "run", "pair"],
                        help="status: print all checks (default); test: send a test "
                             "message; report: send the full report now; lang en|ru: "
                             "change the language; run: check and "
                             "alert, used by the timer; pair: find your chat ID")
    parser.add_argument("value", nargs="?", help="language for the lang command: en or ru")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    commands = {"status": command_status, "test": command_test,
                "report": command_report, "run": command_run, "pair": command_pair}
    if args.command == "lang" and args.value not in LANGUAGES:
        parser.error("use: vps-watchdog lang en, or: vps-watchdog lang ru")
    try:
        if args.command == "lang":
            return command_lang(args.config, args.value)
        config = load_config(args.config)
        set_language(config.language)
        return commands[args.command](config)
    except PermissionError as error:
        print(t("error: %s") % error, "(sudo?)", file=sys.stderr)
    except (OSError, RuntimeError, ValueError) as error:
        print(t("error: %s") % error, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
