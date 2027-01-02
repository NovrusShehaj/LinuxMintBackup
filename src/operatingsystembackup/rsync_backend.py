"""rsync argv builder and optional execution. Successor of backup.py run_backup."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from operatingsystembackup.copy_backend import (
    is_behind_link,
    snapshot_has,
    store,
    writable_folders,
)
from operatingsystembackup.errors import OSBackupError, PartialBackupError
from operatingsystembackup.fsutil import allow_reading_all, resolve_path, short_list
from operatingsystembackup.models import InventoryItem, MissedFiles
from operatingsystembackup.process import run, which
from operatingsystembackup.sources import note_missed, source_subdirs

log = logging.getLogger("operatingsystembackup")


@dataclass
class RsyncCapabilities:
    available: bool
    binary: str | None = None
    variant: str = "none"
    acls: bool = False
    xattrs: bool = False
    numeric_ids: bool = False
    link_dest: bool = False
    dry_run: bool = False
    one_file_system: bool = False
    hardlinks: bool = False
    partial: bool = False
    delay_updates: bool = False
    delete: bool = False
    version_text: str = ""


_CACHED: RsyncCapabilities | None = None


def probe(force: bool = False) -> RsyncCapabilities:
    global _CACHED
    if _CACHED is not None and not force:
        return _CACHED
    binary = which("rsync")
    if binary is None:
        _CACHED = RsyncCapabilities(available=False)
        return _CACHED
    version = run([binary, "--version"], timeout=8)
    help_result = run([binary, "--help"], timeout=8)
    text = f"{version.stdout or ''}{version.stderr or ''}{help_result.stdout or ''}{help_result.stderr or ''}"
    lowered = text.lower()
    openrsync = "openrsync" in lowered
    gnu = (not openrsync) and ("rsync  version" in lowered or "samba" in lowered or "protocol version" in lowered)
    variant = "openrsync" if openrsync else ("gnu" if gnu else "unknown")
    caps = RsyncCapabilities(
        available=True,
        binary=binary,
        variant=variant,
        acls="--acls" in lowered or " -A," in text or "\n -A " in text,
        xattrs="--xattrs" in lowered or " -X," in text,
        numeric_ids="--numeric-ids" in lowered,
        link_dest="--link-dest" in lowered,
        dry_run="--dry-run" in lowered,
        one_file_system="--one-file-system" in lowered or " -x," in text,
        hardlinks="--hard-links" in lowered or " -H," in text,
        partial="--partial" in lowered,
        delay_updates="--delay-updates" in lowered,
        delete="--delete" in lowered,
        version_text=(version.stdout or version.stderr or "").splitlines()[0] if (version.stdout or version.stderr) else "",
    )
    if openrsync:
        caps.acls = False
        caps.numeric_ids = "--numeric-ids" in lowered
        caps.xattrs = "--xattrs" in lowered
    _CACHED = caps
    return caps


def gnu_rsync_available() -> bool:
    caps = probe()
    return caps.available and caps.variant == "gnu"


def build_command(
    source: Path,
    dest: Path,
    excludes: list[str],
    *,
    link_dest: Path | None = None,
    dry_run: bool = False,
    caps: RsyncCapabilities | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    caps = caps or probe()
    if not caps.available or not caps.binary:
        raise OSBackupError("rsync is not available")
    cmd = [caps.binary, "-a"]
    if caps.hardlinks:
        cmd.append("-H")
    if caps.acls:
        cmd.append("-A")
    if caps.xattrs:
        cmd.append("-X")
    if caps.numeric_ids:
        cmd.append("--numeric-ids")
    if caps.one_file_system:
        cmd.append("-x")
    if caps.partial:
        cmd.append("--partial")
    if caps.delay_updates:
        cmd.append("--delay-updates")
    if caps.delete:
        cmd.append("--delete")
    if dry_run and caps.dry_run:
        cmd.append("--dry-run")
    if link_dest is not None and caps.link_dest:
        cmd.extend(["--link-dest", str(link_dest.resolve())])
    for pattern in excludes:
        cmd.extend(["--exclude", pattern])
    if extra_args:
        cmd.extend(extra_args)
    src = str(source)
    if source.is_dir() and not src.endswith("/"):
        src += "/"
    cmd.extend([src, str(dest)])
    return cmd


def run_rsync(
    cmd: list[str], *, allow_partial: bool = True, stdin: bytes | None = None
) -> None:
    log.info("OperatingSystemBackup: running %s", cmd[0])
    log.info("%s", " ".join(cmd))
    result = run(cmd, stdin=stdin)
    if result.returncode == 0:
        return
    stderr = (result.stderr or result.stdout or "").strip()
    if allow_partial and result.returncode in {23, 24}:
        # There can be a line for each file, and the backup shows its own warnings.
        lines = short_list(stderr.splitlines(), shown=3)
        log.warning("rsync could not store everything (code %s): %s", result.returncode, lines)
        log.debug("all messages of rsync: %s", stderr)
        return
    if result.returncode in {23, 24}:
        raise PartialBackupError(f"rsync partial transfer (code {result.returncode}): {stderr}")
    raise OSBackupError(f"rsync exited {result.returncode}: {stderr}")


def store_new_permissions(touched: list[InventoryItem], snapshot: Path) -> None:
    """Store files again if rsync kept their old permissions.

    If only the permissions changed, openrsync makes a hardlink to the last
    snapshot. Setting them there would also change that older snapshot.
    """
    for item in touched:
        stored = snapshot / item.relpath
        try:
            found = stored.lstat()
        except OSError:
            continue  # find_missed reports it
        if (
            stat.S_ISREG(found.st_mode)
            and found.st_nlink > 1
            and stat.S_IMODE(found.st_mode) != stat.S_IMODE(item.mode)
        ):
            stored.unlink()
            cmd = build_command(item.abs_path, stored.parent, [])
            run_rsync([part for part in cmd if part != "--delete"])


def find_missed(items: list[InventoryItem], snapshot: Path) -> MissedFiles:
    """Store the files that rsync missed, and return those for which this is not possible.

    Files can change during the backup, and the drive can refuse some of them.
    """
    missed = MissedFiles()
    with writable_folders() as open_folder:
        for item in items:
            stored = snapshot / item.relpath
            try:
                is_stored = not stat.S_ISDIR(stored.lstat().st_mode)
            except OSError:
                is_stored = False
            if is_stored:
                if item.status == "changed" and not snapshot_has(item, stored):
                    # openrsync leaves the last version there if it cannot read the file.
                    problem = MissedFiles()
                    note_missed(item, problem)
                    missed.unreadable.extend(problem.unreadable)
            elif note_missed(item, missed):
                pass
            elif is_behind_link(stored, snapshot):
                missed.gone.append(item)
            elif item.is_special:
                missed.unstorable.append(item)
            else:
                with contextlib.suppress(OSError):
                    open_folder(stored.parent)
                store(item, snapshot, missed)
    return missed


def exact_excludes(excluded: list[Path], source: Path) -> bytes:
    """Return the patterns that make rsync leave out exactly the ``excluded`` paths of ``source``."""
    root = resolve_path(source)
    patterns: list[bytes] = []
    for path in dict.fromkeys(excluded):
        if path.is_relative_to(root):
            pattern = "/" + path.relative_to(root).as_posix()
            if any(ch in pattern for ch in "*?["):
                # Without a wildcard, rsync reads a backslash as part of the name.
                pattern = re.sub(r"([\\*?\[])", r"\\\1", pattern)
            patterns.append(os.fsencode(pattern) + b"\0")
    return b"".join(patterns)


def sync_sources(
    sources: list[Path],
    snapshot: Path,
    excludes: list[str],
    *,
    parent_snapshot: Path | None = None,
    dry_run: bool = False,
    caps: RsyncCapabilities | None = None,
    home: Path | None = None,
    excluded: list[Path] | None = None,
) -> list[list[str]]:
    """Rsync each source into its own folder. Omits --link-dest when parent is missing.

    Every source needs its own folder, because --delete removes what another
    source has already copied there. The paths in ``excluded`` are not copied
    either, because rsync reads some excludes in another way than the file list.
    """
    caps = caps or probe()
    commands: list[list[str]] = []
    used_xattrs = bool(caps.xattrs)
    for source, subdir in zip(sources, source_subdirs(sources, home=home)):
        dest_dir = snapshot / subdir
        dest_dir.mkdir(parents=True, exist_ok=True)
        if resolve_path(source) in (excluded or []):
            continue  # the source is a single file, and openrsync would not leave it out
        link = None
        if parent_snapshot is not None:
            candidate = parent_snapshot / subdir
            if candidate.is_dir() and caps.link_dest:
                link = candidate
        # There can be too many paths for a command line, so rsync reads them from stdin.
        exact = exact_excludes(excluded or [], source) or None
        exact_args = ["--from0", "--exclude-from=-"] if exact else []
        cmd = build_command(
            source,
            dest_dir,
            excludes,
            link_dest=link,
            dry_run=dry_run,
            caps=caps,
            extra_args=exact_args,
        )
        commands.append(cmd)
        if dry_run:
            log.info("would run: %s", " ".join(cmd))
            continue
        try:
            run_rsync(cmd, allow_partial=True, stdin=exact)
        except OSBackupError:
            if used_xattrs and "-X" in cmd:
                log.warning("rsync -X failed; retrying without xattrs")
                caps_no_x = RsyncCapabilities(**{**caps.__dict__, "xattrs": False})
                cmd = build_command(
                    source,
                    dest_dir,
                    excludes,
                    link_dest=link,
                    dry_run=dry_run,
                    caps=caps_no_x,
                    extra_args=exact_args,
                )
                run_rsync(cmd, allow_partial=True, stdin=exact)
            else:
                raise
        allow_reading_all(dest_dir)
    return commands
