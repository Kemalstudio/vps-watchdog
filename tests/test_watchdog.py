import os
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import watchdog  # noqa: E402
from watchdog import Config, Result  # noqa: E402

DAY = 86400


def cpu(ok, after=3):
    return [Result("cpu:total", "CPU", ok, "95%", after)]


class ConfigTest(unittest.TestCase):
    def test_parse_env(self):
        text = "# comment\n\nBOT_TOKEN='1:a=b'\nSERVICES=nginx docker\nbroken line\n"
        self.assertEqual(watchdog.parse_env(text),
                         {"BOT_TOKEN": "1:a=b", "SERVICES": "nginx docker"})

    def test_empty_values_use_defaults(self):
        config = Config({"CPU_LIMIT": "", "DISK_PATHS": ""})
        self.assertEqual((config.cpu_limit, config.disk_paths), (90, ["/"]))

    def test_bad_number_is_explained(self):
        with self.assertRaisesRegex(ValueError, "CPU_LIMIT"):
            Config({"CPU_LIMIT": "lots"})


class ParsingTest(unittest.TestCase):
    def test_cpu_ignores_idle_and_iowait(self):
        self.assertEqual(watchdog.parse_cpu("cpu 10 0 5 80 5 0 0 0 0 0\ncpu0 1"), (15, 100))

    def test_memory_uses_available(self):
        text = "MemTotal: 1000 kB\nMemFree: 10 kB\nMemAvailable: 400 kB\n"
        self.assertEqual(watchdog.memory_percent(text), 60.0)

    def test_failed_units(self):
        text = "nginx.service loaded failed failed A web server\n"
        self.assertEqual(watchdog.parse_failed_units(text), ["nginx.service"])


class EvaluateTest(unittest.TestCase):
    def run_once(self, checks, results, now=0, broken=(), sent=True):
        events = watchdog.evaluate(results, set(broken), checks, now, 24)
        if sent:
            watchdog.mark_sent(events, checks, now or 1)
        return [event.kind for event in events]

    def test_alert_once_then_recovery(self):
        checks = {}
        self.assertEqual(self.run_once(checks, cpu(False)), [])
        self.assertEqual(self.run_once(checks, cpu(False)), [])
        self.assertEqual(self.run_once(checks, cpu(False)), ["problem"])
        self.assertEqual(self.run_once(checks, cpu(False)), [])
        self.assertEqual(self.run_once(checks, cpu(True)), ["recovered"])
        self.assertEqual(checks, {})

    def test_short_spike_is_silent(self):
        checks = {}
        self.run_once(checks, cpu(False))
        self.assertEqual(self.run_once(checks, cpu(True)), [])
        self.assertEqual(checks, {})

    def test_unsent_messages_are_retried(self):
        checks = {}
        self.assertEqual(self.run_once(checks, cpu(False, 1), sent=False), ["problem"])
        self.assertEqual(self.run_once(checks, cpu(False, 1)), ["problem"])
        self.assertEqual(self.run_once(checks, cpu(True), sent=False), ["recovered"])
        self.assertEqual(self.run_once(checks, cpu(True)), ["recovered"])

    def test_reminder_after_a_day(self):
        checks = {}
        self.run_once(checks, cpu(False, 1), now=1000)
        self.assertEqual(self.run_once(checks, cpu(False, 1), now=1000 + DAY - 1), [])
        self.assertEqual(self.run_once(checks, cpu(False, 1), now=1000 + DAY), ["reminder"])

    def test_unit_gone_from_list_means_recovered(self):
        checks = {}
        self.run_once(checks, [Result("unit:a.service", "Unit a", False, "failed", 1)])
        self.assertEqual(self.run_once(checks, []), ["recovered"])

    def test_broken_check_is_not_a_recovery(self):
        checks = {}
        self.run_once(checks, [Result("unit:a.service", "Unit a", False, "failed", 1)])
        self.assertEqual(self.run_once(checks, [], broken=["unit"]), [])
        self.assertIn("unit:a.service", checks)


class SslTest(unittest.TestCase):
    def check(self, days, state):
        config = Config({"SSL_DOMAINS": "example.com", "SSL_DAYS": "14"})
        with mock.patch.object(watchdog, "certificate_expiry",
                               return_value=1000 + days * DAY) as expiry:
            result = watchdog.check_ssl(config, state, 1000)[0]
        return result.ok, expiry.call_count

    def test_healthy_certificate_is_cached(self):
        state = {}
        self.assertEqual(self.check(60, state), (True, 1))
        self.assertEqual(self.check(60, state), (True, 0))

    def test_expiring_certificate_is_rechecked(self):
        state = {}
        self.assertEqual(self.check(5, state), (False, 1))
        self.assertEqual(self.check(90, state), (True, 1))


class StateTest(unittest.TestCase):
    def test_round_trip_and_damaged_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            state = {"checks": {"a:b": {"fails": 1}}, "ssl": {}}
            watchdog.save_state(path, state)
            self.assertEqual(watchdog.load_state(path), state)
            with open(path, "w") as handle:
                handle.write("{broken")
            self.assertEqual(watchdog.load_state(path), {"checks": {}, "ssl": {}})


class BrokenCheckTest(unittest.TestCase):
    def test_a_check_that_cannot_run_is_reported(self):
        def crash(*args):
            raise RuntimeError("no bus")

        checks, config = {}, Config({"FAIL_AFTER": "1"})
        with mock.patch.object(watchdog, "CHECKS", [("service", crash)]), \
                mock.patch("sys.stderr"):
            results, broken = watchdog.run_checks(config, {}, 0)
        events = watchdog.evaluate(results, broken, checks, 1, 24)
        self.assertEqual([event.key for event in events], ["check:service"])
        watchdog.mark_sent(events, checks, 1)
        self.assertEqual(watchdog.evaluate([], set(), checks, 2, 24)[0].kind, "recovered")


class LanguageTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(watchdog.set_language, "en")

    def test_translations_keep_the_same_placeholders(self):
        for english, russian in watchdog.RUSSIAN.items():
            pattern = r"%(?:\.\d)?[sdf%]"
            self.assertEqual(re.findall(pattern, english), re.findall(pattern, russian), english)

    def test_every_text_is_translated(self):
        with open(watchdog.__file__, encoding="utf-8") as handle:
            source = handle.read()
        used = re.findall(r'\bt\(\s*"([^"]+)"\)', source)
        self.assertGreater(len(used), 20)
        self.assertEqual([text for text in used if text not in watchdog.RUSSIAN], [])

    def test_russian_message(self):
        watchdog.set_language("ru")
        events = [watchdog.Event("problem", "a", "x"), watchdog.Event("recovered", "b", "y")]
        self.assertEqual(watchdog.format_message("box", events),
                         "🔴 Проблема на box\n• x\n\n🟢 Восстановлено на box\n• y")
        self.assertEqual(watchdog.format_duration(3 * 3600 + 60), "3 ч 1 мин")

    def test_unknown_language_is_explained(self):
        with self.assertRaisesRegex(ValueError, "MESSAGE_LANG"):
            watchdog.set_language("xx")

    def test_lang_command_changes_only_its_line(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch("builtins.print"):
            path = os.path.join(folder, "config.env")
            for before, after in (("A=1\nMESSAGE_LANG=en\nB=2\n", "A=1\nMESSAGE_LANG=ru\nB=2\n"),
                                  ("A=1\n", "A=1\nMESSAGE_LANG=ru\n")):
                with open(path, "w") as handle:
                    handle.write(before)
                watchdog.command_lang(path, "ru")
                self.assertEqual(watchdog.read_file(path), after)


class ProcessTest(unittest.TestCase):
    def test_name_with_brackets(self):
        text = "7 (a (b) c) S " + " ".join(str(n) for n in range(1, 40))
        self.assertEqual(watchdog.parse_process(text), ("a (b) c", 11 + 12, 21))

    def test_top_is_grouped_and_skips_small_ones(self):
        usage = [("php", 20), ("php", 30), ("db", 15), ("idle", 0)]
        self.assertEqual(watchdog.format_top(usage, 100), ", top: php 50%, db 15%")
        self.assertEqual(watchdog.format_top([], 100), "")


class RetryTest(unittest.TestCase):
    def test_only_lost_connections_are_retried(self):
        action = mock.Mock(side_effect=[watchdog.Unreachable("x"), "ok"])
        with mock.patch.object(watchdog.time, "sleep"):
            self.assertEqual(watchdog.retry(action), "ok")
        refused = mock.Mock(side_effect=RuntimeError("bad token"))
        with self.assertRaises(RuntimeError):
            watchdog.retry(refused)
        self.assertEqual(refused.call_count, 1)

    def test_pairing_survives_a_lost_connection(self):
        update = {"update_id": 1, "message": {"chat": {"id": 42}, "text": "/start abc"}}
        answers = [watchdog.Unreachable("x"), {"username": "bot"},
                   watchdog.Unreachable("x"), [update]]
        with mock.patch.object(watchdog, "call_telegram", side_effect=answers), \
                mock.patch.object(watchdog.secrets, "token_hex", return_value="abc"), \
                mock.patch.object(watchdog.time, "sleep"), \
                mock.patch("sys.stderr"), mock.patch("builtins.print") as output:
            watchdog.command_pair(Config({}))
        self.assertEqual(output.call_args[0], (42,))


class ReportTest(unittest.TestCase):
    def test_report_is_sent_once_in_its_hour(self):
        now = 1_800_000_000
        hour = watchdog.time.localtime(now).tm_hour
        config, state = Config({"DAILY_REPORT_HOUR": str(hour)}), {}
        today = watchdog.report_due(config, state, now)
        self.assertTrue(today)
        self.assertIsNone(watchdog.report_due(config, {"report_date": today}, now))
        self.assertIsNone(watchdog.report_due(config, state, now + 3600))
        self.assertIsNone(watchdog.report_due(Config({}), state, now))

    def test_bad_hour_is_explained(self):
        with self.assertRaisesRegex(ValueError, "DAILY_REPORT_HOUR"):
            Config({"DAILY_REPORT_HOUR": "24"})


class PairTest(unittest.TestCase):
    def test_only_the_one_time_code_is_accepted(self):
        def update(chat, text):
            return {"update_id": chat, "message": {"chat": {"id": chat}, "text": text}}
        updates = [update(1, "/start"), {"update_id": 2}, update(3, ""),
                   update(4, "/start wrong"), update(5, "/start abc")]
        self.assertEqual(watchdog.find_chat(updates, "abc"), 5)
        self.assertIsNone(watchdog.find_chat(updates[:4], "abc"))


class RunTest(unittest.TestCase):
    """command_run with Telegram replaced by a list of sent messages."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.sent, self.boot, self.down = [], "boot-1", False
        real_read = watchdog.read_file

        def send(config, text):
            if self.down:
                raise RuntimeError("cannot reach Telegram")
            self.sent.append(text)

        def read(path):
            return self.boot if path.endswith("boot_id") else real_read(path)

        self.heartbeat = mock.Mock()
        for patch in (mock.patch.dict(os.environ, {"STATE_DIRECTORY": folder.name}),
                      mock.patch.object(watchdog, "send_telegram", send),
                      mock.patch.object(watchdog, "read_file", read),
                      mock.patch.object(watchdog, "send_heartbeat", self.heartbeat),
                      mock.patch.object(watchdog, "run_checks", lambda *args: ([], set()))):
            patch.start()
            self.addCleanup(patch.stop)
        self.config = Config({"SERVER_NAME": "box", "HEARTBEAT_URL": "https://example.com"})

    def test_first_run_is_silent_and_reboot_is_reported_once(self):
        watchdog.command_run(self.config)
        self.assertEqual(self.sent, [])
        self.boot = "boot-2"
        watchdog.command_run(self.config)
        watchdog.command_run(self.config)
        self.assertEqual(self.sent, ["🔄 box was restarted"])
        self.assertEqual(self.heartbeat.call_count, 3)

    def test_reboot_message_is_retried_and_heartbeat_waits(self):
        watchdog.command_run(self.config)
        self.boot, self.down = "boot-2", True
        with self.assertRaises(RuntimeError):
            watchdog.command_run(self.config)
        self.assertEqual(self.heartbeat.call_count, 1)
        self.down = False
        watchdog.command_run(self.config)
        self.assertEqual(self.sent, ["🔄 box was restarted"])


if __name__ == "__main__":
    unittest.main()
