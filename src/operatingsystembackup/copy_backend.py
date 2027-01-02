"""Copy/hardlink backend for Windows and when rsync is unusable."""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

from operatingsystembackup.errors import OSBackupError
from operatingsystembackup.fsutil import allow_reading, is_writable_dir, short_list
from operatingsystembackup.models import (
    DiffResult,
    FileRecord,
    FolderRecord,
    InventoryItem,
    MissedFiles,
)
from operatingsystembackup.sources import hash_file, note_missed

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
    allow_reading(dest)


def _is_drive_problem(error: OSError, root: Path) -> bool:
    """Return whether the drive of ``root`` has a problem, and not only one file.

    Drives can refuse single files. For example, FAT and exFAT do not allow
    symlinks, names like ``what?`` and files that are too large.
    """
    if error.errno in {errno.ENOSPC, errno.EDQUOT, errno.EIO}:
        return True  # there can still be space for the small file of the next check
    return not root.is_dir() or not is_writable_dir(root)


def store(item: InventoryItem, root: Path, missed: MissedFiles) -> None:
    """Copy ``item`` into the snapshot ``root``, or add it to ``missed``.

    Raise an error if the drive has a problem that would also affect other files.
    """
    dest = root / item.relpath
    for attempt in (1, 2):  # the file could just have been replaced
        try:
            copy_one(item.abs_path, dest)
            return
        except OSError as exc:
            if not note_missed(item, missed):
                if attempt == 1 and exc.errno != errno.EFBIG:
                    continue
                if exc.errno not in missed.refused_with:
                    if _is_drive_problem(exc, root):
                        raise
                    missed.refused_with.add(exc.errno)
                log.debug("the drive cannot store %s", item.abs_path, exc_info=True)
                missed.unstorable.append(item)
        with contextlib.suppress(OSError):
            dest.unlink()  # a part of the file can be there
        return


def hardlink_or_copy(src: Path, dest: Path) -> None:
    _ensure_parent(dest)
    if dest.exists() or dest.is_symlink():
        if dest.is_dir() and not dest.is_symlink():
            shutil.rmtree(dest)
        else:
            dest.unlink()
    allow_reading(src)  # older versions could store it without read permission
    try:
        os.link(src, dest)
        return
    except OSError:
        copy_one(src, dest)


def snapshot_has(item: InventoryItem | FileRecord, parent_file: Path) -> bool:
    """Return whether a snapshot really holds this version of the file.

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
) -> MissedFiles:
    """Build a complete snapshot tree at dest_root, and return what is missing in it.

    Full copies every source file. Incremental copies added/changed files and
    hardlinks unchanged files from parent_root when possible. Symlinks are always
    created again, because macOS would hardlink the target instead of the link.
    """
    missed = MissedFiles()
    if dry_run:
        log.info("copy backend dry-run: %s files", len(items))
        return missed
    dest_root.mkdir(parents=True, exist_ok=True)
    if kind == "full" or diff is None or parent_root is None:
        for item in items:
            store(item, dest_root, missed)
        return missed
    for item in [*diff.added, *diff.changed]:
        store(item, dest_root, missed)
    # A hardlink would keep the old permissions.
    touched = {item.relpath for item in diff.touched}
    for item in diff.unchanged:
        parent_file = parent_root / item.relpath
        target = dest_root / item.relpath
        if (
            not item.is_symlink
            and item.relpath not in touched
            and snapshot_has(item, parent_file)
        ):
            with contextlib.suppress(OSError):
                hardlink_or_copy(parent_file, target)
                continue
        store(item, dest_root, missed)
    return missed


@contextlib.contextmanager
def writable_folders() -> Iterator[Callable[[Path], None]]:
    """Yield a function that lets the current user add files to a folder in a snapshot.

    The folders get their permissions and dates back at the end.
    """
    opened: dict[Path, os.stat_result] = {}

    def open_folder(folder: Path) -> None:
        while not folder.exists():
            folder = folder.parent
        if folder.is_dir() and folder not in opened:
            found = opened[folder] = folder.stat()
            if not os.access(folder, os.W_OK | os.X_OK):
                folder.chmod(stat.S_IMODE(found.st_mode) | 0o700)

    yield open_folder
    for folder, found in opened.items():
        with contextlib.suppress(OSError):
            os.utime(folder, ns=(found.st_atime_ns, found.st_mtime_ns))
            folder.chmod(stat.S_IMODE(found.st_mode))


def is_behind_link(target: Path, root: Path) -> bool:
    """Return whether ``target`` is in another place than the snapshot ``root``.

    This happens if a link replaced a folder during the backup.
    """
    folders = target.parents[: len(target.parts) - len(root.parts) - 1]
    return any(folder.is_symlink() for folder in folders)


def keep_previous(
    records: list[FileRecord], dest_root: Path, parent_root: Path
) -> list[FileRecord]:
    """Carry over the last version of files that cannot be read or stored now.

    Return the files for which this was not possible.
    """
    missing: list[FileRecord] = []
    with writable_folders() as open_folder:
        for record in records:
            parent_file = parent_root / record.path
            target = dest_root / record.path
            try:
                if is_behind_link(target, dest_root):
                    missing.append(record)
                    continue
                if target.is_dir() and not target.is_symlink():
                    missing.append(record)  # a folder has replaced the file
                    continue
                if os.path.lexists(target):
                    continue
                open_folder(target.parent)
                if stat.S_ISLNK(record.mode) and parent_file.is_symlink():
                    copy_one(parent_file, target)
                elif snapshot_has(record, parent_file) or (
                    record.sha256 and hash_file(parent_file) == record.sha256
                ):
                    hardlink_or_copy(parent_file, target)
                else:
                    missing.append(record)
            except (PermissionError, FileNotFoundError, NotADirectoryError, FileExistsError):
                log.debug("cannot keep the earlier version of %s", record.path, exc_info=True)
                missing.append(record)
    return missing


def store_folders(folders: list[FolderRecord], dest_root: Path) -> list[str]:
    """Create all ``folders`` in a snapshot, and set their permissions and dates.

    The owner always keeps access, because later backups have to read the
    snapshot and delete it one day. Return the paths that the drive does not allow.
    """
    by_path: list[FolderRecord] = []
    refused: list[str] = []
    for folder in sorted(folders, key=lambda folder: folder.path):
        try:
            with contextlib.suppress(FileExistsError, NotADirectoryError):
                (dest_root / folder.path).mkdir(parents=True, exist_ok=True)
            by_path.append(folder)
        except OSError as exc:
            if _is_drive_problem(exc, dest_root):
                raise
            refused.append(folder.path)
    for folder in reversed(by_path):  # a folder comes after its content
        target = dest_root / folder.path
        if target.is_symlink() or not target.is_dir():
            continue
        try:
            os.utime(target, ns=(folder.mtime_ns, folder.mtime_ns))
            target.chmod(stat.S_IMODE(folder.mode) & 0o1777 | 0o700)
        except (OSError, OverflowError):
            log.debug("cannot set the details of %s", target, exc_info=True)
    return refused


def _is_special(path: str) -> bool:
    try:
        kind = stat.S_IFMT(os.lstat(path).st_mode)
    except OSError:
        return False
    return kind not in {stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK}


def copy_tree(src: Path, dest: Path, *, dry_run: bool = False) -> None:
    """Copy a snapshot to ``dest``.

    Sockets, named pipes and devices have no content, so they are skipped with a
    warning. Raise ``OSBackupError`` after the copy if anything else is missing.
    """
    if dry_run:
        log.info("would copy %s -> %s", src, dest)
        return
    dest.mkdir(parents=True, exist_ok=True)
    # Path.is_dir() follows symlinks, so a `latest` snapshot link copies as a tree
    # instead of restoring a single symlink named "latest".
    if src.is_dir():
        special: list[str] = []

        def skip_special(folder: str, names: list[str]) -> set[str]:
            found = {name for name in names if _is_special(os.path.join(folder, name))}
            special.extend(os.path.join(folder, name) for name in sorted(found))
            return found

        failed: list[str] = []
        try:
            shutil.copytree(
                src,
                dest,
                dirs_exist_ok=True,
                symlinks=True,
                ignore=skip_special,
                ignore_dangling_symlinks=True,
            )
        except shutil.Error as exc:
            failed = [str(reason) for _source, _target, reason in exc.args[0]]
        if special:
            log.warning(
                "skipped %s socket(s) or other special file(s) that cannot be restored: %s",
                len(special),
                short_list(special),
            )
        if failed:
            raise OSBackupError(
                f"the restore is not complete. {len(failed)} file(s) or folder(s) could not "
                f"be copied, and everything else was restored to {dest}: {short_list(failed)}"
            )
        return
    copy_one(src, dest / src.name)
