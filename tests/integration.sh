#!/usr/bin/env bash
# Full test on a real systemd machine: install, alert, recovery, uninstall.
# It changes the system, so run it only in CI or on a throwaway VM.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "${CI:-}" == "true" ]] || { echo "Refusing to run outside CI. Set CI=true on a throwaway VM."; exit 1; }

LOG="$(mktemp)"
API=http://127.0.0.1:8081
CONFIG=/etc/vps-watchdog/config.env
python3 tests/fake_telegram.py "$LOG" &
FAKE=$!
trap 'kill $FAKE; echo "--- messages"; cat "$LOG"; journalctl -u vps-watchdog --no-pager | tail -n 20' EXIT
for _ in {1..20}; do curl -fs "$API/ready" >/dev/null && break; sleep 0.5; done

expect() { grep -qF -- "$1" "$LOG" || { echo "FAIL: no message with: $1"; exit 1; }; echo "ok: $1"; }

echo "== pairing by one-time link"
export TELEGRAM_API=$API BOT_TOKEN=1:test
python3 watchdog.py pair >pair.out 2>pair.err &
PAIR=$!
for _ in {1..20}; do grep -q 'start=' pair.err && break; sleep 0.5; done
curl -fs "$API/say?text=/start%20wrong" >/dev/null
curl -fs "$API/say?text=/start%20$(grep -o 'start=.*' pair.err | cut -d= -f2)" >/dev/null
wait $PAIR
[[ "$(cat pair.out)" == 42 ]] || { echo "FAIL: wrong chat ID"; exit 1; }
rm pair.out pair.err
echo "ok: chat ID found"

echo "== install"
CHAT_ID=42 ./install.sh
expect "[42] ✅ vps-watchdog is connected"
unset TELEGRAM_API BOT_TOKEN
[[ "$(stat -c '%a %U' $CONFIG)" == "600 root" ]] || { echo "FAIL: config is readable by others"; exit 1; }
systemctl is-enabled --quiet vps-watchdog.timer
systemctl stop vps-watchdog.timer  # from here on we start every run ourselves
mkdir -p /run/systemd/system/vps-watchdog.service.d  # we start it far more often than the timer
printf "[Unit]\nStartLimitIntervalSec=0\n" >/run/systemd/system/vps-watchdog.service.d/test.conf

printf '[Service]\nExecStart=/bin/sleep infinity\n' >/run/systemd/system/demo.service
systemctl daemon-reload
systemctl start demo
{ echo "TELEGRAM_API=$API"; echo "HEARTBEAT_URL=$API/heartbeat"
  echo "SERVICES=demo"; echo "CHECK_FAILED_UNITS=false"; echo "DISK_LIMIT=101"; } >>$CONFIG

echo "== healthy, broken, healthy again"
systemctl start vps-watchdog
expect "[heartbeat] ping"
if grep -q "demo" "$LOG"; then echo "FAIL: alert for a healthy service"; exit 1; fi
systemctl stop demo
systemctl start vps-watchdog
systemctl start vps-watchdog
expect "• Service demo: inactive"
systemctl start demo
systemctl start vps-watchdog
expect "• Service demo: active"

echo "== busy server names the process"
{ echo "MEMORY_LIMIT=0"; echo "FAIL_AFTER=1"; } >>$CONFIG
systemctl start vps-watchdog
expect "(limit 0%), top: "

echo "== Russian"
vps-watchdog lang ru
[[ "$(stat -c '%a %U' $CONFIG)" == "600 root" ]] || { echo "FAIL: config rights changed"; exit 1; }
systemctl stop demo
systemctl start vps-watchdog
systemctl start vps-watchdog
expect "🔴 Проблема на"
expect "• Сервис demo: остановлен"
vps-watchdog lang en

echo "== report and uninstall"
vps-watchdog report
expect "📋 Daily report"
./install.sh --uninstall
[[ ! -e /usr/local/bin/vps-watchdog && -f $CONFIG ]] || { echo "FAIL: uninstall"; exit 1; }
if id vps-watchdog &>/dev/null; then echo "FAIL: user was not removed"; exit 1; fi
echo "All good."
