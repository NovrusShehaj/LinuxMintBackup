# OperatingSystemBackup

Cross-platform command-line backup tool for Debian-family Linux (including **Linux Mint**), Red Hat-family Linux, Arch-family Linux, macOS, and Windows. It creates incremental file backups to a local disk, a ZIP archive under your home directory, or an optional S3-compatible bucket.

The GitHub repository may still be named `LinuxMintBackup`; the local project, package, and CLI are **OperatingSystemBackup**.

This is a file-level backup utility, not a full-disk imager, not an encryption product, and not a restic/borg replacement.

## Overview

- CLI `osbackup` (alias `operatingsystembackup`) and `python3 -m operatingsystembackup`
- Interactive menus (`osbackup interactive`) and non-interactive flags for automation
- Genuine incrementals: rsync `--link-dest` on POSIX local disks when rsync is usable; copy + hardlink fallback; JSON manifests with added/changed/deleted files
- Destinations: `external` and `internal` local drives, `zip-home` archives, `cloud` (S3-compatible, optional extra)
- Package inventories as snapshot metadata when `dpkg`/`rpm`/`pacman`/`brew`/`winget` exist; missing tools are warnings
- Linux Mint is distro id `linuxmint` on the Debian-family adapter (home + `/etc`, cache/Trash excludes)

## Supported platforms

Keep this table in sync with `operatingsystembackup.platforms.FAMILY_REGISTRY` (`osbackup platforms` prints the live list).

| Family | OS | Distro ids |
|---|---|---|
| debian | linux | debian, ubuntu, linuxmint, pop, raspbian, neon, elementary, zorin |
| redhat | linux | fedora, rhel, centos, rocky, almalinux, ol |
| arch | linux | arch, manjaro, endeavouros, garuda, cachyos |
| macos | macos | macos, darwin |
| windows | windows | windows |

Unknown Linux `ID` values can still map through `ID_LIKE` (for example Mint’s `ID=linuxmint` `ID_LIKE=ubuntu debian`).

## Installation

Requires **Python 3.10+**. Linux Mint 20 / Python 3.8 is not supported.

```bash
python3 -m pip install -e .
osbackup --help
```

Optional:

```bash
python3 -m pip install -e ".[dev]"     # pytest
python3 -m pip install -e ".[s3]"      # boto3 for S3-compatible cloud
```

External binaries are **not** Python dependencies:

| Binary | Role |
|---|---|
| rsync | Preferred for local POSIX snapshots (GNU rsync on Linux; OpenRsync on macOS is probed and may fall back to copy) |
| dpkg, apt-mark | Debian-family package lists |
| rpm, dnf | Red Hat-family package lists |
| pacman | Arch-family package lists |
| brew | macOS Brewfile metadata |
| winget | Windows package list |

## CLI usage

```bash
osbackup --help
osbackup --version
osbackup detect
osbackup platforms
osbackup interactive
osbackup backup --destination-type internal --destination /mnt/backup/operatingsystembackup --yes
osbackup backup --destination-type zip-home --source /path/to/tree --dry-run --yes
osbackup config path
osbackup config init
osbackup config validate
osbackup dest validate /mnt/backup/operatingsystembackup
osbackup history --destination /mnt/backup/operatingsystembackup
osbackup restore BACKUP_ID --destination /mnt/backup/operatingsystembackup --to /tmp/restore --yes
osbackup history --destination-type zip-home --zip-dir ~/osbackup-archives
osbackup restore BACKUP_ID --destination-type zip-home --zip-dir ~/osbackup-archives --to /tmp/restore --yes
```

`python3 backup.py` still starts the CLI and prints a deprecation warning.

Non-interactive `backup` reads config plus flags. `--source` / `--exclude` are repeatable. `--full` forces a new baseline; otherwise a complete parent is used when one exists. `--yes` skips the TTY confirmation prompt. Without a TTY, backup proceeds without prompting.

If stdin is a TTY and no local destination is configured, `osbackup backup` switches to interactive mode instead of crashing.

### `osbackup backup` flags

| Flag | Role |
|---|---|
| `--platform {linux,macos,windows}` | Manual OS override |
| `--family` | Family override (`debian`, `redhat`, `arch`, `macos`, `windows`) |
| `--distro ID` | Distro id from `osbackup platforms` (for example `linuxmint`) |
| `--destination-type {external,internal,zip-home,cloud}` | Required unless config `default_destination_type` is set |
| `--destination PATH` | Local path for external/internal |
| `--zip-dir PATH` | ZIP archive directory (zip-home) |
| `--incremental` / `--full` | Incremental when a baseline exists (default) or force full |
| `--dry-run` | Report planned id, parent, and added/changed/deleted counts; **does not write**. The rsync argv is logged when rsync would be used; it is not executed |
| `--config PATH` | Config override |
| `--source PATH` | Repeatable source override (replaces adapter/config sources) |
| `--exclude PATH` | Repeatable extra exclude: a folder or file (`'~/Downloads'`), the end of a path in a source (`'docs/private'`, `'docs/*.tmp'`), or a pattern for names or full paths (`'*.tmp'`, `'~$*'`). With a `/` at the end (`'build/'`), only folders are excluded. A name without a `/` only counts below the source, so `media` does not exclude the source `/media/disk/photos`. Please use single quotes, so that the shell does not change it |
| `--yes` | Skip confirmation |
| `--verbose` / `--quiet` | Logging |
| `--strict-sources` | Fail if any requested source is missing |
| `--checksum-always` | Hash every file (slow) |

## Destinations

**External** and **internal** local drives share one implementation. Snapshots live under `PATH/osbackup/<YYYY-MM-DD_HH-MM-SS>-<id>/` with `manifest.json` and `files.jsonl`. On POSIX, `latest` is a relative symlink (plus `latest.json`). On Windows, `latest.json` is the pointer. If the path is on the same device as `$HOME`, external mode warns but still allows the run.

A destination inside a source is refused (`DestinationLoopError`).

**ZIP home** writes `~/osbackup-archives/` (mode `0700` on POSIX) unless `archive.zip_dir` / `--zip-dir` is set. Names look like `osbackup-macos-macos-20260914T160000-ab12cd34.zip`. Files are written as `*.zip.partial` then renamed. Incremental zips contain added/changed files only; deletions are recorded in the manifest. A sidecar `*.manifest.json` sits next to the zip for inspection. History, parent selection and restore use the published ZIP's embedded `OSBACKUP/manifest.json` and file inventory, not stale sidecar metadata. Archives must be regular files: a symlinked ZIP is skipped with a warning. Broken symlinks, sockets and named pipes have no content that a ZIP can store, so ZIP and cloud backups skip them and show a warning.

**Cloud** is S3-compatible only in v1 (AWS S3, MinIO, Backblaze B2’s S3 API, and similar). Install `operatingsystembackup[s3]`. Credentials come from the environment (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_PROFILE`) or the shared AWS credentials file — never from committed JSON. Object layout: `s3://bucket/<prefix>/osbackup/<backup_id>/` with pack zip, `files.jsonl`, and `manifest.json` uploaded last.

Google Drive, OneDrive, and Dropbox are not implemented.

## Incremental backups

- Local POSIX disk: rsync into a new snapshot directory with `--link-dest` pointing at the last **complete** snapshot (not a dangling `latest` on first run). `--link-dest` is omitted when there is no parent. `--delete` applies only inside that snapshot prefix, never to the backup root.
- Local Windows / rsync-unavailable: copy added/changed files; `os.link` unchanged files from the parent snapshot when the volume allows it.
- ZIP and cloud: full pack, then delta packs plus parent ids. Restore replays the chain and honors deletions.
- Every ZIP and cloud backup has a list of all current folders (`OSBACKUP/folders.jsonl`), including empty ones. Copy backups create the same folders in the snapshot, and the owner always keeps access to them.
- Files and folders that cannot be read, for example without `sudo`, do not stop the backup. They are skipped with a warning, and the last version that could be read is kept if an earlier backup in the chain has one.
- Files that are deleted while a backup is running are left out of it. If a whole source is moved or disconnected, for example an external drive, the backup stops with an error and is not saved, because all files would look deleted otherwise.
- rsync stays on the file system of each source. A folder inside a source where another drive or a network share is mounted is skipped with a warning. To back it up, add it as its own source next to the others. To hide the warning, exclude the folder. ZIP, cloud and copy backups include mounted folders.
- If the excludes leave out all files of a source, for example because its full path is excluded, the backup shows a warning. Incremental backups treat these files as deleted, and older backups still have them.
- Manifest schema version `1`. Incremental manifests list added/changed/deleted; unchanged files are counted, and only listed if their permissions or date changed. Full backups list every file (via `files.jsonl`).
- Retention keeps the newest `incremental.retention_max_backups` backups (default 14) and deletes older ones after each backup. With `retention_max_days`, backups that are older than this are also deleted. The newest backup always stays, and the destination root is never deleted. To keep more backups, please set a higher number before the next backup. `backup --dry-run` shows how many old backups would be deleted.
- Each snapshot on a drive has all of its files, so old snapshots are deleted one by one. A ZIP or cloud backup needs all earlier backups of its **chain** (a full backup and the incrementals after it), so a chain is only deleted as a whole, when there are enough newer backups. Until you start a new chain with `--full`, all ZIP and cloud backups are kept.
- Only snapshot directories that match OperatingSystemBackup ids are removed. An old drive backup is renamed to `.deleting-*` first, so it is not in the history anymore while it is deleted. If the deletion is interrupted or fails, the next backup tries again.

Interrupted runs can leave `partial-*` directories or `*.zip.partial` files. The next run will not use a partial as a parent, and an existing complete backup remains available. For ZIP backups, a leftover sidecar without a readable published archive is ignored. If interruption occurs after a ZIP is published but before its sidecars are written, the valid embedded manifest still makes the archive discoverable. If a needed parent ZIP is missing or invalid, or its file list does not match its manifest counts, the next run falls back to a full backup. This metadata recovery is not an exhaustive content-integrity check of every archived file.

Older versions could delete an old drive backup only in part, for example if it had read-only folders. Restoring such a backup restores everything that is left, and then fails with the names of the missing files. If a folder in `osbackup/` has no `manifest.json` anymore, the program shows a warning and does not delete it. If you do not need it, please delete it like this:

```bash
find FOLDER -type d -exec chmod u+rwx {} +
rm -rf FOLDER
```

Please do not use `chmod -R` there, because newer backups can share the same files.

## Configuration

| Platform | User config path |
|---|---|
| Linux | `$XDG_CONFIG_HOME/operatingsystembackup/config.json` (default `~/.config/operatingsystembackup/config.json`) |
| macOS | `~/Library/Application Support/operatingsystembackup/config.json` |
| Windows | `%APPDATA%\operatingsystembackup\config.json` |

`osbackup config path` prints the platform path. `osbackup config init` writes `config.example.json`-style defaults. `--config` overrides.

If `~/backup/config.json` or `./config.json` exists, it is loaded with a warning (legacy keys `sources`, `exclude`, `destination`, `log_file`). Empty `sources` means adapter defaults (home + `/etc` on Linux families; home only on macOS/Windows).

See `config.example.json`. Do not put AWS secret keys in JSON; those keys are rejected on load.

## Scheduling (systemd user timer)

Example **user** units in [`examples/systemd/`](examples/systemd/) run the CLI with an explicit config path and log to the journal. They are not a package installer.

```bash
# --config is a parent flag and must come before the backup subcommand
osbackup --config ~/.config/operatingsystembackup/config.json backup --yes
```

Copy `osbackup.service` and `osbackup.timer` to `~/.config/systemd/user/`, adjust `ExecStart` if `osbackup` is not `~/.local/bin/osbackup`, then `systemctl --user enable --now osbackup.timer`. Enable lingering (`loginctl enable-linger "$USER"`) if the timer should fire while you are logged out. Full steps: [`examples/systemd/README.md`](examples/systemd/README.md).

`osbackup backup --config …` is rejected by argparse; put `--config` before `backup`.

ZIP and cloud destinations keep the whole incremental chain until you start a new one with `--full`. The timer never does that by itself; run `--full` from time to time (for example once a month) if you use those destinations.

## Detection and overrides

`osbackup detect` reads `platform.system()` and Linux `/etc/os-release`. Flags `--platform` / `--family` / `--distro` always win over detection. Config `default_family` / `default_distro` apply only when detection fails.

## Permissions

The CLI does not `sudo` itself. `/etc` is best-effort: unreadable files are skipped and counted. rsync exit codes 23 and 24 (partial transfer because of permissions) are treated as warnings so a non-root home+`/etc` backup can still complete. Other rsync failures fall back to the copy backend when possible, or abort without updating `latest`.

Windows does not require Developer Mode symlinks.

## Security

- Destinations inside sources are refused
- Subprocess calls use argv lists (`shell=False`)
- ZIP restore rejects `..` and absolute members
- Retention never `rm -rf`s the destination root
- Logs redact `AKIA…` / `ASIA…` keys, `Bearer` tokens, and `aws_secret…`
- A default home backup **includes** `~/.ssh` and browser profiles; add excludes if you do not want that
- Do not commit backup data, zips, or `config.json`

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `unsupported distribution` | Unknown `ID` without a usable `ID_LIKE`; see `osbackup platforms` |
| `rsync is not available` / copy used | Install rsync, or accept the copy backend |
| OpenRsync flag errors | The engine probes flags and retries without `-X`; it may fall back to copy |
| `destination is not writable` / disconnected | Mount the drive; path must exist or have a writable parent |
| `pip install 'operatingsystembackup[s3]'` | Cloud selected without boto3 |
| `cloud.bucket is required` | Set `cloud.bucket` in config |
| `S3 authentication failed` | Fix `AWS_PROFILE` / keys; nothing is read from committed JSON |
| `incompatible manifest` | `schema_version` newer or corrupt JSON; use `--full` |
| `no usable sources remain` | Every `--source` was missing; pass `--strict-sources` to fail earlier |

## Development

```bash
python3 -m pip install -e ".[dev]"
python3 -m pytest
```

## Testing / CI

GitHub Actions runs pytest on Ubuntu, macOS, and Windows (Python 3.10 and 3.12). An optional Fedora container job smoke-tests Red Hat adapters and is allowed to fail. This repository’s audit/development host is macOS: it cannot execute real `apt`/`dnf`/`pacman`/`winget` against Mint/Fedora/Arch/Windows. Those paths are mocked in tests.

## Current limitations

- No Google Drive, OneDrive, or Dropbox
- No systemd unit installer (example user units: [`examples/systemd/`](examples/systemd/))
- No backup encryption
- ZIP and cloud backups store the content of a symlink's target instead of the link, and store it again when that content changes. Links to folders are only kept by rsync.
- No full-disk image
- Windows incremental without rsync is copy + hardlink
- Restore is file-level into `--to` (snapshot layout `home/…`, `etc/…`, or `extra/<name>/…` depending on the source path). Sources outside home and `/etc` that have the same name are stored as `extra/<parent>-<id>/<name>/…`, so they cannot overwrite each other
- Restoring a ZIP or cloud backup sets the permissions and dates of files and folders, but not the owner. Backups from older versions do not contain empty folders or the permissions of folders, so their folders get default permissions. Files belong to the user who runs the restore, so please run it without `sudo` for your own files
- Restoring a drive backup skips sockets, named pipes and devices with a warning. If a file cannot be read, everything else is restored and the command ends with an error that lists it. The user who makes a drive backup can always read the files and folders in it, even if the permissions of the original do not allow this. Otherwise it would not be possible to restore them
- Drives with FAT or exFAT, like many USB sticks, cannot store symlinks, names with characters like `:` or `?`, and, on FAT32, files of 4 GB or more. A backup skips such files with a warning, except for links to folders, which only rsync reports. These drives also see no difference between `Name` and `name`. If two files have the same name for the drive, only one of them is stored, and a warning lists the other one. The files of two such folders are stored in one folder, and a dot at the end of a name is lost. If you need all of these files, please use a ZIP backup or a drive with another file system
- No AUR helper inventory
- Dry-run does not execute rsync (it reports the file diff and planned path)

## Project structure

```text
LinuxMintBackup/                          # clone directory name may stay
├── .cursor/operating-system-backup-plan.md
├── .github/workflows/ci.yml
├── .gitignore
├── LICENSE
├── README.md
├── pyproject.toml
├── config.example.json
├── backup.py                             # deprecated shim
├── examples/systemd/                     # user service + timer (not an installer)
├── src/operatingsystembackup/
└── tests/
```

## Roadmap

More cloud providers and AUR helpers are later work. Example systemd user units are in [`examples/systemd/`](examples/systemd/); there is still no installer.

## Author

Novrus Shehaj
GitHub: https://github.com/NovrusShehaj
Repository (current GitHub name): https://github.com/NovrusShehaj/LinuxMintBackup

## License

MIT. See [LICENSE](LICENSE).
