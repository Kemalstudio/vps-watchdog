# vps-watchdog

[![Tests](https://github.com/Kemalstudio/vps-watchdog/actions/workflows/tests.yml/badge.svg)](https://github.com/Kemalstudio/vps-watchdog/actions/workflows/tests.yml)

Lightweight VPS monitoring with Telegram alerts. One Python file, no dependencies, no dashboard to host.

```text
🔴 Problem on my-vps
• Disk /: 91% used, 4.2 GB free (limit 85%)
• Service nginx: failed

🟢 Recovered on my-vps
• Service nginx: active (lasted 6 min)
```

## What it checks

- CPU, memory and disk usage
- Services you choose, plus any systemd unit in the `failed` state
- SSL certificates that are about to expire

You get one message when a problem starts, one when it ends, and a reminder every 24 hours in between. Short CPU and memory spikes are ignored.

## Install

You need a Linux server with systemd and Python 3.8+ (Ubuntu 20.04+, Debian 11+).

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Open your new bot and press **Start**, otherwise it cannot write to you.
3. Get your numeric chat ID, for example from [@userinfobot](https://t.me/userinfobot).
4. Run on the server:

```bash
curl -fsSL https://raw.githubusercontent.com/Kemalstudio/vps-watchdog/main/install.sh | sudo bash
```

The installer asks for the token and chat ID, then sends a test message.

## Configure

Settings are in `/etc/vps-watchdog/config.env` and apply from the next check, no restart needed:

```bash
SERVICES=nginx docker postgresql
SSL_DOMAINS=example.com
DISK_LIMIT=85
```

See [config.example.env](config.example.env) for every option.

## Commands

```bash
sudo vps-watchdog          # show all checks now
sudo vps-watchdog test     # send a test message
journalctl -u vps-watchdog # logs
```

To update, run the install command again. Your settings are kept. To remove:

```bash
curl -fsSL https://raw.githubusercontent.com/Kemalstudio/vps-watchdog/main/install.sh | sudo bash -s -- --uninstall
```

## Security

- The check runs as a temporary unprivileged user, not as root.
- The bot token is stored in a file only root can read.
- It opens no ports and sends data only to Telegram.

## Limitations

It runs on the server itself, so it cannot tell you when the whole server is down. Use an external uptime check for that.

## Contributing

Issues and pull requests are welcome. Run the tests with `python3 -m unittest discover -s tests`.

## License

[MIT](LICENSE)
