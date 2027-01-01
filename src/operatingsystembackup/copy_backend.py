"""Copy/hardlink backend for Windows and when rsync is unusable."""

from __future__ import annotations

import logging
import os
import shutil
import stat
from pathlib import Path

from operatingsystembackup.models import DiffResult, FileRecord, InventoryItem
from operatingsystembackup.sources import hash_file

log = logging.getLogger("operatingsystembackup")

# FAT stores modification times in steps of two seconds.
_MTIME_TOLERANCE_NS = 2_000_000_000


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def copy_one(src: Path, dest: Path) -> None:
    _ensure_parent(dest)
    if dest.exists() or dest.is_symlink():
        if dest.is_dir() and not dest.is_symlink():
            shutil.rmtree(dest)
        else:
            dest.unlink()
    if src.is_symlink():
        dest.symlink_to(os.readlink(src))
        return
    shutil.copy2(src, dest, follow_symlinks=False)


def hardlink_or_copy(src: Path, dest: Path) -> None:
    _ensure_parent(dest)
    if dest.exists() or dest.is_symlink():
        if dest.is_dir() and not dest.is_symlink():
            shutil.rmtree(dest)
        else:
            dest.unlink()
    try:
        os.link(src, dest)
        return
    except OSError:
        copy_one(src, dest)


def _snapshot_has(item: InventoryItem | FileRecord, parent_file: Path) -> bool:
    """Return whether the parent snapshot really holds this version of the file.

    The manifest is not enough. Older versions could store two files at the same
    path, and the snapshot can then hold the other one.
    """
    try:
        found = parent_file.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(found.st_mode)
        and found.st_size == item.size
        and abs(found.st_mtime_ns - item.mtime_ns) <= _MTIME_TOLERANCE_NS
    )


def materialize(
    items: list[InventoryItem],
    dest_root: Path,
    *,
    diff: DiffResult | None = None,
    parent_root: Path | None = None,
    kind: str = "full",
    dry_run: bool = False,
) -> None:
    """Build a complete snapshot tree at dest_root.

    Full copies every source file. Incremental copies added/changed files and
    hardlinks unchanged files from parent_root when possible. Symlinks are always
    created again, because macOS would hardlink the target instead of the link.
    """
    if dry_run:
        log.info("copy backend dry-run: %s files", len(items))
        return
    dest_root.mkdir(parents=True, exist_ok=True)
    if kind == "full" or diff is None or parent_root is None:
        for item in items:
            copy_one(item.abs_path, dest_root / item.relpath)
        return
    for item in [*diff.added, *diff.changed]:
        copy_one(item.abs_path, dest_root / item.relpath)
    for item in diff.unchanged:
        parent_file = parent_root / item.relpath
        target = dest_root / item.relpath
        if not item.is_symlink and _snapshot_has(item, parent_file):
            hardlink_or_copy(parent_file, target)
        else:
            copy_one(item.abs_path, target)


def keep_previous(
    records: list[FileRecord], dest_root: Path, parent_root: Path
) -> list[Path]:
    """Carry over the last readable version of files that cannot be read now.

    Return the files for which this was not possible.
    """
    missing: list[Path] = []
    for record in records:
        parent_file = parent_root / record.path
        target = dest_root / record.path
        try:
            if os.path.lexists(target):
                continue
            if stat.S_ISLNK(record.mode) and parent_file.is_symlink():
                copy_one(parent_file, target)
            elif _snapshot_has(record, parent_file) or (
                record.sha256 and hash_file(parent_file) == record.sha256
            ):
                hardlink_or_copy(parent_file, target)
            else:
                missing.append(target)
        except (PermissionError, FileNotFoundError, NotADirectoryError, FileExistsError):
            log.debug("cannot keep the earlier version of %s", record.path, exc_info=True)
            missing.append(target)
    return missing


def copy_tree(src: Path, dest: Path, *, dry_run: bool = False) -> None:
    if dry_run:
        log.info("would copy %s -> %s", src, dest)
        return
    dest.mkdir(parents=True, exist_ok=True)
    # Path.is_dir() follows symlinks, so a `latest` snapshot link copies as a tree
    # instead of restoring a single symlink named "latest".
    if src.is_dir():
        shutil.copytree(src, dest, dirs_exist_ok=True, symlinks=True, ignore_dangling_symlinks=True)
        return
    copy_one(src, dest / src.name)
