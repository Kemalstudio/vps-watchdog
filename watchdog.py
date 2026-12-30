#!/usr/bin/env python3
"""vps-watchdog: lightweight VPS monitoring with Telegram alerts.

Runs once, checks the server, sends a message only when something changes,
then exits. A systemd timer starts it every minute. Standard library only.
"""

import argparse
import json
import os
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

__version__ = "0.1.0"

DEFAULT_CONFIG = "/etc/vps-watchdog/config.env"
DEFAULT_STATE_DIR = "/var/lib/vps-watchdog"
SSL_CACHE_SECONDS = 6 * 3600
TELEGRAM_LIMIT = 4000

# key: "group:name", used to remember the check between runs
# after: how many failed runs in a row are needed before an alert
Result = namedtuple("Result", "key title ok detail after")
Event = namedtuple("Event", "kind key text")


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


def check_cpu(config, state, now):
    busy1, total1 = parse_cpu(read_file("/proc/stat"))
    time.sleep(1)
    busy2, total2 = parse_cpu(read_file("/proc/stat"))
    percent = 100.0 * (busy2 - busy1) / max(1, total2 - total1)
    return [Result("cpu:total", "CPU", percent < config.cpu_limit,
                   "%.0f%% (limit %d%%)" % (percent, config.cpu_limit), config.fail_after)]


def memory_percent(text):
    values = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        if rest.split():
            values[name] = int(rest.split()[0])
    return 100.0 * (values["MemTotal"] - values["MemAvailable"]) / values["MemTotal"]


def check_memory(config, state, now):
    percent = memory_percent(read_file("/proc/meminfo"))
    return [Result("memory:total", "Memory", percent < config.memory_limit,
                   "%.0f%% (limit %d%%)" % (percent, config.memory_limit), config.fail_after)]


def check_disk(config, state, now):
    results = []
    for path in config.disk_paths:
        try:
            usage = shutil.disk_usage(path)
        except OSError as error:
            results.append(Result("disk:" + path, "Disk " + path, False,
                                  "cannot check: %s" % error.strerror, 1))
            continue
        # Same formula as df: space reserved for root does not count as free.
        percent = 100.0 * usage.used / max(1, usage.used + usage.free)
        results.append(Result("disk:" + path, "Disk " + path, percent < config.disk_limit,
                              "%.0f%% used, %.1f GB free (limit %d%%)"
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
        results.append(Result("service:" + unit_name(name), "Service " + name,
                              status == "active", status, 2))
    return results


def parse_failed_units(text):
    return [line.split()[0] for line in text.splitlines() if line.strip()]


def check_units(config, state, now):
    if not config.check_failed_units:
        return []
    skip = {unit_name(name) for name in config.services + config.ignore_units}
    skip.add("vps-watchdog.service")
    output = systemctl("list-units", "--state=failed", "--plain", "--no-legend", "--full")
    return [Result("unit:" + unit, "Unit " + unit, False, "failed", 2)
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
                results.append(Result(key, title, False, "cannot check: %s" % error,
                                      config.fail_after))
                continue
        days = int((entry["expires"] - now) // 86400)
        results.append(Result(key, title, days >= config.ssl_days,
                              "expires in %d days" % days, 1))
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
    return results, broken


# --- what to report --------------------------------------------------------

def format_duration(seconds):
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return "%d min" % minutes
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return "%d h %d min" % (hours, minutes)
    return "%d d %d h" % divmod(hours, 24)


def evaluate(results, broken, checks, now, remind_hours):
    """Update failure counters in `checks` and return the events to send."""
    events, seen = [], set()
    for result in results:
        seen.add(result.key)
        entry = checks.get(result.key)
        if result.ok:
            if entry and entry["alerted"]:
                events.append(Event("recovered", result.key, "%s: %s (lasted %s)" % (
                    result.title, result.detail, format_duration(now - entry["since"]))))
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
            events.append(Event("reminder", result.key, "%s (for %s)" % (
                text, format_duration(now - entry["since"]))))

    # A failed unit that is no longer listed has recovered.
    for key in list(checks):
        if key in seen or key.split(":", 1)[0] in broken:
            continue
        entry = checks[key]
        if entry["alerted"]:
            events.append(Event("recovered", key, "%s: OK (lasted %s)" % (
                entry["title"], format_duration(now - entry["since"]))))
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
    sections = [("problem", "🔴 Problem"), ("reminder", "🟠 Still failing"),
                ("recovered", "🟢 Recovered")]
    parts = []
    for kind, heading in sections:
        lines = ["• " + event.text for event in events if event.kind == kind]
        if lines:
            parts.append("%s on %s\n%s" % (heading, server_name, "\n".join(lines)))
    message = "\n\n".join(parts)
    return message if len(message) <= TELEGRAM_LIMIT else message[:TELEGRAM_LIMIT] + "\n…"


# --- Telegram and state ----------------------------------------------------

def send_telegram(config, text):
    if not config.bot_token or not config.chat_id:
        raise RuntimeError("BOT_TOKEN and CHAT_ID are not set")
    url = "%s/bot%s/sendMessage" % (config.telegram_api, config.bot_token)
    data = urllib.parse.urlencode({"chat_id": config.chat_id, "text": text}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=10) as response:
            response.read()
    except urllib.error.HTTPError as error:
        try:
            reason = json.loads(error.read().decode())["description"]
        except (ValueError, KeyError):
            reason = error.reason
        raise RuntimeError("Telegram answered %d: %s" % (error.code, reason))
    except OSError as error:
        raise RuntimeError("cannot reach Telegram: %s" % getattr(error, "reason", error))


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
    try:
        if events:
            send_telegram(config, format_message(config.server_name, events))
            mark_sent(events, state["checks"], now)
            print("sent %d event(s)" % len(events))
    finally:
        save_state(path, state)
    return 0


def command_status(config):
    results, broken = run_checks(config, {}, time.time())
    for result in results:
        print("%-5s %-28s %s" % ("OK" if result.ok else "FAIL", result.title, result.detail))
    for group in sorted(broken):
        print("%-5s %-28s could not be checked" % ("?", group))
    return 0 if not broken and all(result.ok for result in results) else 1


def command_test(config):
    send_telegram(config, "✅ vps-watchdog is connected on %s" % config.server_name)
    print("Test message sent.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="vps-watchdog", description=__doc__.split("\n")[0])
    parser.add_argument("command", nargs="?", default="status",
                        choices=["status", "test", "run"],
                        help="status: print all checks (default); test: send a test "
                             "message; run: check and alert, used by the timer")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    commands = {"status": command_status, "test": command_test, "run": command_run}
    try:
        return commands[args.command](load_config(args.config))
    except PermissionError as error:
        print("error: %s (try sudo)" % error, file=sys.stderr)
    except (RuntimeError, ValueError) as error:
        print("error: %s" % error, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
