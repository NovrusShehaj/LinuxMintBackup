"""Backup source discovery, excludes, and inventory walking."""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import logging
import os
import re
import stat
import unicodedata
from collections import defaultdict
from pathlib import Path, PurePosixPath

from operatingsystembackup.errors import InaccessibleSourceError
from operatingsystembackup.fsutil import expand_path, is_relative_to, resolve_path
from operatingsystembackup.models import FolderRecord, InventoryItem, MissedFiles, UnreadablePath

log = logging.getLogger("operatingsystembackup")

HOME_PREFIX = "home"
ETC_PREFIX = "etc"
EXTRA_PREFIX = "extra"
METADATA_PREFIX = "metadata"


def means_gone(error: OSError) -> bool:
    """Return whether ``error`` shows that a file was deleted or replaced.

    Other errors mean that it is still there, but that it cannot be read.
    """
    return (
        isinstance(error, (FileNotFoundError, NotADirectoryError, IsADirectoryError))
        or error.errno == errno.ELOOP
    )


def classify_source(path: Path, *, home: Path | None = None) -> tuple[str, Path]:
    home = home or Path.home()
    resolved = resolve_path(path)
    home_r = resolve_path(home)
    etc = Path("/etc")
    try:
        if resolved == home_r or is_relative_to(resolved, home_r):
            return HOME_PREFIX, resolved
    except (OSError, ValueError):
        pass
    try:
        if resolved == resolve_path(etc) or is_relative_to(resolved, etc):
            return ETC_PREFIX, resolved
    except (OSError, ValueError):
        pass
    return f"{EXTRA_PREFIX}/{resolved.name or 'src'}", resolved


def _clash_key(prefix: str) -> str:
    # Windows, macOS and exFAT drives treat "Docs" and "docs" as one folder.
    return unicodedata.normalize("NFC", prefix).casefold()


def _unique_prefix(root: Path) -> str:
    parent = root.parent.name or re.sub(r"\W+", "", root.drive) or "root"
    path_id = hashlib.sha256(os.fsencode(root)).hexdigest()[:8]
    return f"{EXTRA_PREFIX}/{parent}-{path_id}/{root.name or 'src'}"


def source_prefixes(sources: list[Path], *, home: Path | None = None) -> list[str]:
    """Return the archive prefix of each source, in order.

    Sources in home and /etc share a prefix, because their files keep their path
    below it. Other sources use ``extra/<name>``. When different sources have the
    same name, each gets ``extra/<parent>-<id>/<name>``. The id depends only on
    the source path, so reordering the sources cannot swap their files.
    """
    classified = [classify_source(source, home=home) for source in sources]
    roots: dict[str, set[Path]] = defaultdict(set)
    for prefix, root in classified:
        roots[_clash_key(prefix)].add(root)
    return [
        _unique_prefix(root)
        if prefix not in {HOME_PREFIX, ETC_PREFIX} and len(roots[_clash_key(prefix)]) > 1
        else prefix
        for prefix, root in classified
    ]


def source_subdirs(sources: list[Path], *, home: Path | None = None) -> list[str]:
    """Return the snapshot folder that receives each source, as in the manifest.

    This is the folder for the contents of a source folder, or the folder that
    holds a source file.
    """
    subdirs: list[str] = []
    for source, prefix in zip(sources, source_prefixes(sources, home=home)):
        root = resolve_path(source)
        location = PurePosixPath(archive_relpath(root, root, prefix, home=home))
        subdirs.append(str(location.parent if root.is_file() else location))
    return subdirs


def archive_relpath(source_root: Path, file_path: Path, prefix: str, *, home: Path | None = None) -> str:
    home = home or Path.home()
    file_r = Path(file_path)
    root_r = Path(source_root)
    try:
        rel = file_r.relative_to(root_r)
    except ValueError:
        rel = Path(file_r.name)
    rel_s = rel.as_posix()
    if prefix == HOME_PREFIX:
        try:
            rel_home = _resolve_folder(file_r).relative_to(resolve_path(home))
            return f"{HOME_PREFIX}/{rel_home.as_posix()}"
        except ValueError:
            return f"{HOME_PREFIX}/{rel_s}"
    if prefix == ETC_PREFIX:
        try:
            rel_etc = _resolve_folder(file_r).relative_to(resolve_path(Path("/etc")))
            return f"{ETC_PREFIX}/{rel_etc.as_posix()}"
        except ValueError:
            return f"{ETC_PREFIX}/{rel_s}"
    return f"{prefix}/{rel_s}".replace("\\", "/")


def expand_excludes(excludes: list[str]) -> list[str]:
    return [str(Path(item).expanduser()) if item.startswith("~") else item for item in excludes]


def _resolve_folder(path: Path) -> Path:
    """Resolve the folder of ``path``, but keep its own name if it is a symlink.

    A resolved link has the name of its target, and would then replace the
    target in the backup.
    """
    return path.parent.resolve(strict=False) / path.name


def is_excluded(path: Path, excludes: list[str], *, dest: Path | None = None) -> bool:
    resolved = resolve_path(path)
    if dest is not None:
        dest_r = resolve_path(dest)
        if resolved == dest_r or is_relative_to(resolved, dest_r):
            return True
    text = str(resolved)
    posix = resolved.as_posix()
    for raw in excludes:
        if not raw:
            continue
        pattern = str(Path(raw).expanduser()) if raw.startswith("~") else raw
        try:
            exp = resolve_path(pattern) if not any(ch in pattern for ch in "*?[]") else None
        except (OSError, ValueError):
            exp = None
        if exp is not None and (resolved == exp or is_relative_to(resolved, exp)):
            return True
        if fnmatch.fnmatch(text, pattern) or fnmatch.fnmatch(posix, pattern.replace("\\", "/")):
            return True
        if fnmatch.fnmatch(path.name, pattern):
            return True
        try:
            if any(fnmatch.fnmatch(part, pattern) for part in resolved.parts):
                return True
        except Exception:
            pass
    return False


def discover_sources(
    requested: list[Path | str],
    *,
    strict: bool = False,
) -> tuple[list[Path], list[str]]:
    found: list[Path] = []
    skipped: list[str] = []
    for raw in requested:
        path = expand_path(raw)
        if not path.exists():
            skipped.append(str(path))
            log.warning("skipping missing source %s", path)
            continue
        found.append(path)
    if not found:
        raise InaccessibleSourceError(
            "no usable sources remain "
            + (f"(missing: {', '.join(skipped)})" if skipped else "(empty source list)")
        )
    if strict and skipped:
        raise InaccessibleSourceError(f"strict-sources: missing {', '.join(skipped)}")
    return found, skipped


def merge_source_lists(
    adapter_defaults: list[Path],
    config_sources: list[str] | None,
    cli_sources: list[Path] | None,
) -> list[Path]:
    if cli_sources:
        return [expand_path(p) for p in cli_sources]
    if config_sources:
        return [expand_path(p) for p in config_sources]
    return list(adapter_defaults)


def merge_excludes(
    adapter_defaults: list[str],
    config_excludes: list[str] | None,
    cli_excludes: list[str] | None,
) -> list[str]:
    merged: list[str] = []
    for group in (adapter_defaults, config_excludes or [], cli_excludes or []):
        for item in group:
            if item not in merged:
                merged.append(item)
    return expand_excludes(merged)


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def walk_inventory(
    sources: list[Path],
    excludes: list[str],
    *,
    dest: Path | None = None,
    home: Path | None = None,
    unreadable: list[UnreadablePath] | None = None,
    mounted: list[Path] | None = None,
    folders: list[FolderRecord] | None = None,
) -> tuple[list[InventoryItem], int]:
    """List the files of all sources, and count what had to be skipped.

    Files and folders that cannot be read are added to ``unreadable``. With
    ``mounted``, folders on another file system than their source are added to it
    and are not listed, because rsync does not enter them. All folders of the
    sources are added to ``folders``.
    """
    home = home or Path.home()
    items: list[InventoryItem] = []
    skipped = 0

    def add_folder(path: Path, root: Path, prefix: str) -> None:
        if folders is None:
            return
        try:
            found = path.stat() if path == root else path.lstat()
        except OSError:
            return  # os.walk reports it
        if stat.S_ISDIR(found.st_mode):
            relpath = PurePosixPath(archive_relpath(root, path, prefix, home=home))
            folders.append(FolderRecord(str(relpath), found.st_mode, found.st_mtime_ns))

    def skip(path: Path, root: Path, prefix: str, error: OSError) -> None:
        nonlocal skipped
        skipped += 1
        log.debug("skip unreadable %s: %s", path, error)
        if unreadable is not None and not means_gone(error):
            relpath = archive_relpath(root, path, prefix, home=home)
            unreadable.append(UnreadablePath(path, relpath))

    for source, prefix in zip(sources, source_prefixes(sources, home=home)):
        root = resolve_path(source)
        log.debug("source %s is stored under %s", source, prefix)
        try:
            walk_root = root if root.is_dir() else root.parent
        except OSError as exc:
            skip(root, root, prefix, exc)
            continue
        if root.is_file() or root.is_symlink():
            try:
                items.append(_item_for(root, root, prefix, home))
            except OSError as exc:
                skip(root, root, prefix, exc)
            continue

        def skip_folder(error: OSError, root: Path = root, prefix: str = prefix) -> None:
            # os.walk ignores folders that it cannot open, unless it gets a handler.
            skip(Path(error.filename or root), root, prefix, error)

        try:
            device = _device_of(root)
        except OSError:
            device = None  # os.walk reports it
        add_folder(root, root, prefix)
        for dirpath, dirnames, filenames in os.walk(root, onerror=skip_folder, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = [
                name
                for name in dirnames
                if not is_excluded(current / name, excludes, dest=dest)
            ]
            if mounted is not None and device is not None:
                elsewhere = [name for name in dirnames if _is_mounted(current / name, device)]
                mounted.extend(current / name for name in elsewhere)
                dirnames[:] = [name for name in dirnames if name not in elsewhere]
            for name in dirnames:
                add_folder(current / name, root, prefix)
            for name in filenames:
                path = current / name
                if is_excluded(path, excludes, dest=dest):
                    continue
                try:
                    items.append(_item_for(path, root, prefix, home))
                except OSError as exc:
                    skip(path, root, prefix, exc)
    items.sort(key=lambda item: item.relpath)
    return items, skipped


def _item_for(path: Path, source_root: Path, prefix: str, home: Path) -> InventoryItem:
    found = path.lstat()
    rel = archive_relpath(source_root, path, prefix, home=home)
    return InventoryItem(
        relpath=rel,
        abs_path=path,
        size=int(found.st_size),
        mtime_ns=int(getattr(found, "st_mtime_ns", int(found.st_mtime * 1_000_000_000))),
        mode=int(found.st_mode),
        is_symlink=path.is_symlink(),
    )


def note_missed(item: InventoryItem, missed: MissedFiles) -> bool:
    """Add ``item`` to ``missed`` if its source is the reason that it was not stored.

    Files can be deleted, replaced or locked while a backup is running. Return
    ``False`` if the source is fine.
    """
    try:
        # With a target, the backup stores the file behind the link.
        found = os.stat(item.abs_path, follow_symlinks=item.target is not None)
        if stat.S_IFMT(found.st_mode) != stat.S_IFMT(item.mode):
            missed.gone.append(item)
            return True
        if stat.S_ISREG(found.st_mode):
            with item.abs_path.open("rb"):
                pass
    except OSError as exc:
        (missed.gone if means_gone(exc) else missed.unreadable).append(item)
        return True
    return False


def _device_of(folder: Path) -> int | None:
    """Return the device that holds ``folder``, or ``None`` if the folder is gone."""
    try:
        # The final dot makes sure that an automatic mount is active.
        return os.stat(os.path.join(folder, os.curdir)).st_dev
    except (FileNotFoundError, NotADirectoryError):
        return None


def _is_mounted(folder: Path, device: int) -> bool:
    """Return whether ``folder`` is on another file system than ``device``."""
    try:
        return folder.lstat().st_dev != device
    except OSError:
        return False  # os.walk reports it


def source_devices(sources: list[Path]) -> dict[Path, int | None]:
    """Remember where the source folders are, for ``require_same_devices``."""
    devices: dict[Path, int | None] = {}
    for source in sources:
        try:
            folder = source if source.is_dir() else source.parent
            devices[folder] = _device_of(folder)
        except OSError as exc:
            log.debug("cannot check %s: %s", source, exc)  # the inventory reports it
    return devices


def require_same_devices(devices: dict[Path, int | None]) -> None:
    """Raise ``InaccessibleSourceError`` if a source was moved or disconnected.

    All of its files would look deleted otherwise.
    """
    for folder, device in devices.items():
        try:
            if _device_of(folder) == device:
                continue
        except OSError as exc:
            log.debug("cannot check %s: %s", folder, exc)
            continue
        raise InaccessibleSourceError(
            f"{folder} was moved or disconnected during the backup, so this backup was not saved"
        )


def estimate_bytes(items: list[InventoryItem]) -> int:
    return sum(item.size for item in items if not item.is_symlink)
