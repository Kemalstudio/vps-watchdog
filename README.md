# vps-watchdog

**English** | [Русский](README.ru.md)

[![Release](https://img.shields.io/github/v/release/Kemalstudio/vps-watchdog)](https://github.com/Kemalstudio/vps-watchdog/releases)
[![Tests](https://github.com/Kemalstudio/vps-watchdog/actions/workflows/tests.yml/badge.svg)](https://github.com/Kemalstudio/vps-watchdog/actions/workflows/tests.yml)

Lightweight VPS monitoring with Telegram alerts. One Python file, no dependencies, no dashboard to host.

<img src="docs/demo.svg" width="520" alt="Example alerts: disk is 91% full and nginx has failed, then nginx has recovered">

## What it checks

- CPU, memory and disk usage
- Services you choose, plus any systemd unit in the `failed` state
- SSL certificates that are about to expire
- Server restarts

CPU and memory alerts name the processes that use the most. Messages are in English or Russian.

You get one message when a problem starts, one when it ends, and a reminder every 24 hours in between. Short CPU and memory spikes are ignored. A daily report is optional.

## Install

It is light: about 20 MB of memory for one or two seconds each minute, nothing in between.

You need a Linux server with systemd and Python 3.8+ (Ubuntu 20.04+, Debian 11+).

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Run on the server:

```bash
curl -fsSL https://raw.githubusercontent.com/Kemalstudio/vps-watchdog/main/install.sh | sudo bash
```

The installer asks for the language and the token (it stays hidden) and prints a one-time link to your bot. Open it and press **Start**: your chat is found automatically and you get a test message.

## Configure

Settings are in `/etc/vps-watchdog/config.env` and apply from the next check, no restart needed:

```bash
SERVICES=nginx docker postgresql
SSL_DOMAINS=example.com
DISK_LIMIT=85
DAILY_REPORT_HOUR=9
```

See [config.example.env](config.example.env) for every option.

## Commands

```bash
sudo vps-watchdog          # show all checks now
sudo vps-watchdog test     # send a test message
sudo vps-watchdog report   # send the full report now
sudo vps-watchdog lang ru  # Russian messages; lang en for English
journalctl -u vps-watchdog # logs
```

To update, run the install command again. Your settings are kept. To remove:

```bash
curl -fsSL https://raw.githubusercontent.com/Kemalstudio/vps-watchdog/main/install.sh | sudo bash -s -- --uninstall
```

## Security

- The check runs as its own unprivileged user, not as root.
- The bot token is stored in a file only root can read.
- It opens no ports and sends your server data only to Telegram.

Found a vulnerability? See [SECURITY.md](SECURITY.md).

## When the whole server goes down

A program on the server cannot report that the server itself is dead. For that, create a free check on [healthchecks.io](https://healthchecks.io) or a similar service and put its URL into `HEARTBEAT_URL`. vps-watchdog opens the URL after every successful run, and the service warns you when that stops.

## Contributing

Issues and pull requests are welcome. Run the tests with `python3 -m unittest discover -s tests`. CI also installs the program on a real systemd machine, see [tests/integration.sh](tests/integration.sh).

Follow [@Kemalstudio](https://github.com/Kemalstudio) for more DevOps tools.

## License

[MIT](LICENSE)
