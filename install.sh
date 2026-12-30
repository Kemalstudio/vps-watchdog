#!/usr/bin/env bash
# Install:    curl -fsSL https://raw.githubusercontent.com/Kemalstudio/vps-watchdog/main/install.sh | sudo bash
# Uninstall:  curl -fsSL https://raw.githubusercontent.com/Kemalstudio/vps-watchdog/main/install.sh | sudo bash -s -- --uninstall
set -euo pipefail

REF="${REF:-main}"
BASE_URL="https://raw.githubusercontent.com/Kemalstudio/vps-watchdog/${REF}"
BIN=/usr/local/bin/vps-watchdog
CONFIG_DIR=/etc/vps-watchdog
CONFIG="${CONFIG_DIR}/config.env"
UNIT_DIR=/etc/systemd/system

die() { echo "error: $*" >&2; exit 1; }

uninstall() {
    systemctl disable --now vps-watchdog.timer 2>/dev/null || true
    rm -f "$BIN" "${UNIT_DIR}/vps-watchdog.service" "${UNIT_DIR}/vps-watchdog.timer"
    systemctl daemon-reload
    systemctl stop vps-watchdog.service 2>/dev/null || true
    rm -rf /var/lib/vps-watchdog /var/lib/private/vps-watchdog
    userdel vps-watchdog 2>/dev/null || true
    echo "Removed. Your settings are still in ${CONFIG_DIR}; delete that folder if you do not need them."
}

# Use files next to this script when run from a clone, otherwise download them.
fetch() {
    local file="$1" target="$2" here
    here="$(cd "$(dirname "${BASH_SOURCE[0]:-/dev/null}")" && pwd)"
    if [[ -f "${here}/watchdog.py" && -f "${here}/${file}" ]]; then
        cp "${here}/${file}" "$target"
    else
        curl -fsSL "${BASE_URL}/${file}" -o "$target"
    fi
}

ask() {
    local prompt="$1" variable="$2" answer
    [[ -n "${!variable:-}" ]] && return
    { : </dev/tty; } 2>/dev/null || die "no terminal to ask for ${variable}; pass it as a variable"
    read -r -p "$prompt" answer </dev/tty
    printf -v "$variable" '%s' "$answer"
}

main() {
    [[ $EUID -eq 0 ]] || die "run as root (use sudo)"
    [[ -d /run/systemd/system ]] || die "systemd is required"
    if [[ "${1:-}" == "--uninstall" ]]; then uninstall; return; fi

    command -v curl >/dev/null || die "curl is required"
    command -v python3 >/dev/null || die "python3 is required: apt install python3"
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or newer is required"

    TMP_DIR="$(mktemp -d)"
    trap 'rm -rf "$TMP_DIR"' EXIT
    fetch watchdog.py "$TMP_DIR/watchdog.py"
    fetch config.example.env "$TMP_DIR/config.env"
    fetch systemd/vps-watchdog.service "$TMP_DIR/vps-watchdog.service"
    fetch systemd/vps-watchdog.timer "$TMP_DIR/vps-watchdog.timer"

    if [[ -f "$CONFIG" ]]; then
        echo "Keeping existing settings: ${CONFIG}"
    else
        BOT_TOKEN="${BOT_TOKEN:-}"
        CHAT_ID="${CHAT_ID:-}"
        ask "Telegram bot token (from @BotFather): " BOT_TOKEN
        [[ "$BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || die "this does not look like a bot token"
        if [[ -z "$CHAT_ID" ]]; then
            CHAT_ID="$(BOT_TOKEN="$BOT_TOKEN" python3 "$TMP_DIR/watchdog.py" pair)" || CHAT_ID=""
        fi
        ask "Telegram chat ID (a number, @userinfobot shows it): " CHAT_ID
        [[ "$CHAT_ID" =~ ^-?[0-9]+$ ]] || die "the chat ID must be a number"
        sed -i -e "s|^BOT_TOKEN=.*|BOT_TOKEN=${BOT_TOKEN}|" \
               -e "s|^CHAT_ID=.*|CHAT_ID=${CHAT_ID}|" "$TMP_DIR/config.env"
        install -d -m 700 "$CONFIG_DIR"
        install -m 600 "$TMP_DIR/config.env" "$CONFIG"
    fi

    install -m 755 "$TMP_DIR/watchdog.py" "$BIN"
    install -m 644 "$TMP_DIR/vps-watchdog.service" "$TMP_DIR/vps-watchdog.timer" "$UNIT_DIR/"
    id vps-watchdog &>/dev/null ||
        useradd --system --user-group --no-create-home --home-dir /nonexistent \
                --shell /usr/sbin/nologin vps-watchdog
    systemctl daemon-reload
    systemctl enable --now vps-watchdog.timer

    if "$BIN" test; then
        echo "Done. The server is checked every minute."
    else
        echo "Installed, but the test message failed. Fix ${CONFIG}, then run: sudo vps-watchdog test"
    fi
    echo "Settings: ${CONFIG}   Current state: sudo vps-watchdog"
}

main "$@"
