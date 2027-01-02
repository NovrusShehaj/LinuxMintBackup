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
   (`sudo apt install pipx`, then `pipx install .` in a clone, or a venv).
2. A validated config at `~/.config/operatingsystembackup/config.json`
   (`osbackup config init`, then edit `destination` / sources).
3. A dry run that succeeds:

   ```bash
   osbackup --config ~/.config/operatingsystembackup/config.json backup --dry-run --yes
   ```

Leave `logging.file` unset in that config if you want journal-only output.
A file path there writes a second copy; it does not replace the journal.

If the destination is on another drive, uncomment `AssertPathIsMountPoint=` in
the service and set it to that drive's mount point. Otherwise a backup can
write into the empty folder on the internal disk while the drive is unmounted.

ZIP and cloud destinations keep the whole incremental chain until you start a
new one with `--full`. This timer never does that by itself; run
`osbackup --config … backup --full --yes` from time to time (for example once
a month) if you use those destinations.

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
manually with `systemctl --user start osbackup.service`. Enable the timer, not
the service: the service has no `[Install]` section on purpose.

To cancel a running backup without disabling the schedule:

```bash
systemctl --user stop osbackup.service
```

## Linger (run while logged out)

User timers stop when the last session ends unless lingering is enabled:

```bash
loginctl enable-linger "$USER"
```

If that is refused, run the same command with `sudo`.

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

## Update

`pipx install .` makes a copy of the program. The timer keeps using this copy, so
please install it again after each update of the clone:

```bash
git pull
pipx install --force .
```

In a venv, run `pip install .` again instead.

## Uninstall

```bash
systemctl --user disable --now osbackup.timer
rm -f ~/.config/systemd/user/osbackup.service ~/.config/systemd/user/osbackup.timer
systemctl --user daemon-reload
```
