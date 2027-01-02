"""Filesystem helpers for destination validation and loop detection."""

from __future__ import annotations

import logging
import os
import stat
import tempfile
from pathlib import Path

from operatingsystembackup.errors import DestinationLoopError

log = logging.getLogger("operatingsystembackup")


def expand_path(value: Path | str) -> Path:
    return Path(value).expanduser()


def resolve_path(value: Path | str) -> Path:
    path = expand_path(value)
    # Before Python 3.13, resolve() fails for some symlinks.
    for _attempt in range(3):
        try:
            try:
                return path.resolve(strict=False)
            except RuntimeError:  # it leads back to itself
                return Path(os.path.realpath(path))
        except OSError as exc:  # it was replaced just now, or nobody may read it
            error = exc
    if path.parent == path:
        raise error
    return resolve_path(path.parent) / path.name


def allow_reading(path: Path | str) -> None:
    """Let the current user read ``path``, which is a file or a folder in a snapshot.

    A snapshot also gets the permissions of files and folders that their owner
    cannot open. Without this, it would not be possible to restore them.
    """
    if os.name == "nt" or os.geteuid() == 0:
        return  # root can read everything
    try:
        mode = os.lstat(path).st_mode
        needed = 0o500 if stat.S_ISDIR(mode) else 0o400 if stat.S_ISREG(mode) else 0
        if mode & needed != needed:
            os.chmod(path, stat.S_IMODE(mode) | needed)
    except OSError:
        log.debug("cannot change the permissions of %s", path, exc_info=True)


def allow_reading_all(root: Path) -> None:
    """Do the same as ``allow_reading`` for a folder and all of its content."""
    if os.name == "nt" or os.geteuid() == 0:
        return
    allow_reading(root)
    for folder, folders, files in os.walk(root):
        for name in [*folders, *files]:  # before os.walk opens the folders
            allow_reading(os.path.join(folder, name))


def short_list(entries: list[Path] | list[str], *, shown: int = 8) -> str:
    """Join ``entries`` for a message, and only count the rest of a long list."""
    more = f" and {len(entries) - shown} more" if len(entries) > shown else ""
    return ", ".join(str(entry) for entry in entries[:shown]) + more


def is_relative_to(path: Path, parent: Path) -> bool:
    try:
        return resolve_path(path).is_relative_to(resolve_path(parent))
    except (OSError, ValueError):
        return False


def dest_inside_source(dest: Path, sources: list[Path]) -> Path | None:
    dest_r = resolve_path(dest)
    for source in sources:
        try:
            src_r = resolve_path(source)
        except OSError:
            continue
        if dest_r == src_r or is_relative_to(dest_r, src_r):
            return source
    return None


def refuse_destination_loop(dest: Path, sources: list[Path]) -> None:
    hit = dest_inside_source(dest, sources)
    if hit is not None:
        raise DestinationLoopError(
            f"destination {resolve_path(dest)} is inside source {resolve_path(hit)}; "
            "choose a path outside the backup sources"
        )


def is_writable_dir(path: Path) -> bool:
    path = expand_path(path)
    probe_dir = path if path.is_dir() else path.parent
    if not probe_dir.exists():
        return False
    try:
        fd, name = tempfile.mkstemp(prefix=".osbackup-write-test-", dir=str(probe_dir))
        os.close(fd)
        os.unlink(name)
        return True
    except OSError:
        return False


def free_bytes(path: Path) -> int | None:
    path = expand_path(path)
    probe = path if path.exists() else path.parent
    if not probe.exists():
        return None
    try:
        usage = os.statvfs(probe) if hasattr(os, "statvfs") else None
        if usage is not None:
            return int(usage.f_bavail * usage.f_frsize)
    except OSError:
        pass
    try:
        import shutil

        return int(shutil.disk_usage(probe).free)
    except OSError:
        return None


def device_id(path: Path) -> int | None:
    try:
        return resolve_path(path).stat().st_dev
    except OSError:
        try:
            parent = resolve_path(path).parent
            return parent.stat().st_dev if parent.exists() else None
        except OSError:
            return None


def same_mount(a: Path, b: Path) -> bool | None:
    da = device_id(a)
    db = device_id(b)
    if da is None or db is None:
        return None
    return da == db


def list_candidate_mounts() -> list[Path]:
    import platform

    system = platform.system().lower()
    found: list[Path] = []
    if system == "darwin":
        volumes = Path("/Volumes")
        if volumes.is_dir():
            found.extend(sorted(p for p in volumes.iterdir() if p.is_dir()))
    elif system == "linux":
        user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
        for base in (Path("/media") / user, Path("/run/media") / user, Path("/mnt")):
            if base.is_dir():
                found.extend(sorted(p for p in base.iterdir() if p.is_dir()))
    return found


def ensure_dir(path: Path, *, mode: int | None = 0o700) -> Path:
    path = expand_path(path)
    path.mkdir(parents=True, exist_ok=True)
    if mode is not None and os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    return path


def atomic_replace(src: Path, dest: Path) -> None:
    os.replace(src, dest)
