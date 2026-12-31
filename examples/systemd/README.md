# systemd user timer for OperatingSystemBackup

Example **user** units (not system-wide, not an installer). They run `osbackup`
with an explicit config path and send stdout/stderr to the user journal.

These files live next to this README:

| File | Role |
|---|---|
| `osbackup.service` | oneshot: `osbackup --config … backup --yes` |
| `osbackup.timer` | daily 02:30 local time, plus a 15-minute random delay |

`--config` is a parent CLI flag and **must precede** the `backup` subcommand.
`osbackup backup --config …` is rejected by argparse.

## Prerequisites

1. Python 3.10+ and `osbackup` on the account that will run the timer
   (`python3 -m pip install --user -e .` from a clone, or an equivalent venv).
2. A validated config at `~/.config/operatingsystembackup/config.json`
   (`osbackup config init`, then edit `destination` / sources).
3. A dry run that succeeds:

   ```bash
   osbackup --config ~/.config/operatingsystembackup/config.json backup --dry-run --yes
   ```

Leave `logging.file` unset in that config if you want journal-only output.
A file path there writes a second copy; it does not replace the journal.

## Install

```bash
mkdir -p ~/.config/systemd/user
cp examples/systemd/osbackup.service examples/systemd/osbackup.timer ~/.config/systemd/user/
```

If `osbackup` is not `~/.local/bin/osbackup`, edit `ExecStart=` in the service
to the absolute path from `command -v osbackup`.

```bash
systemctl --user daemon-reload
systemctl --user enable --now osbackup.timer
systemctl --user list-timers --all
```

`enable --now` starts the **timer**, not an immediate backup. Trigger one
manually with `systemctl --user start osbackup.service`.

## Linger (run while logged out)

User timers stop when the last session ends unless lingering is enabled:

```bash
sudo loginctl enable-linger "$USER"
```

## Logs

```bash
journalctl --user -u osbackup.service -e
journalctl --user -u osbackup.service -f
```

`SyslogIdentifier=osbackup` is set so `_SYSTEMD_UNIT=osbackup.service` and
the identifier `osbackup` both match.

## Schedule

`OnCalendar=*-*-* 02:30:00` is local time. Change it, then:

```bash
systemctl --user daemon-reload
systemctl --user restart osbackup.timer
```

Examples: `hourly`, `Mon..Fri 06:00`, `*-*-01 03:00:00` (monthly). See
`man systemd.time`.

## Uninstall

```bash
systemctl --user disable --now osbackup.timer
rm -f ~/.config/systemd/user/osbackup.service ~/.config/systemd/user/osbackup.timer
systemctl --user daemon-reload
```
