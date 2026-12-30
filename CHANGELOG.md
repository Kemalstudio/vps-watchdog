# Changelog

## 1.0.0

### Added

- The installer finds your chat ID through a one-time link
- Message after a server restart (`NOTIFY_REBOOT`)
- Daily report (`DAILY_REPORT_HOUR`) and the `vps-watchdog report` command
- Heartbeat for an external service that notices a dead server (`HEARTBEAT_URL`)
- Alert when a check itself cannot run; before, this was only visible in the log

### Fixed

- Service checks did not work on minimal servers without `libnss-systemd`

To update, run the install command again. Your settings are kept; copy the new options from `config.example.env` if you want them.

## 0.1.0

- First version: CPU, memory, disk, services, failed systemd units, SSL certificates
