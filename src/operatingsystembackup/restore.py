"""Restore from local snapshots, ZIP chains, and cloud packs."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import unicodedata
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from operatingsystembackup.copy_backend import copy_tree
from operatingsystembackup.destinations.zip_home import read_zip_folders, validate_arcname
from operatingsystembackup.errors import ArchiveError, IncompatibleManifestError, OSBackupError
from operatingsystembackup.fsutil import allow_reading_all, short_list
from operatingsystembackup.incremental import load_parent_chain, reconstruct_inventory
from operatingsystembackup.models import FileRecord, FolderRecord, Manifest
from operatingsystembackup.sources import is_relative_to

log = logging.getLogger("operatingsystembackup")

# On Windows, Python 3.13 would block other users for good with 0o700.
_PRIVATE_FOLDER = 0o777 if os.name == "nt" else 0o700


def safe_extract_path(root: Path, member: str) -> Path:
    name = validate_arcname(member)
    dest = (root / name).resolve()
    if not is_relative_to(dest, root.resolve()):
        raise ArchiveError(f"refusing to extract {member!r} outside {root}")
    return dest


def apply_deletions(root: Path, records: list[FileRecord], *, dry_run: bool = False) -> int:
    count = 0
    for record in records:
        if record.status != "deleted":
            continue
        target = safe_extract_path(root, record.path)
        if dry_run:
            count += 1
            continue
        if target.is_symlink() or target.is_file():
            target.unlink()
            count += 1
        elif target.is_dir():
            shutil.rmtree(target)
            count += 1
    return count


def _remove_empty_folder(path: Path, name: str) -> None:
    """Make room for the file ``name`` if only empty folders are left at ``path``.

    Backups only list files, so deleting the files of a folder leaves it behind.
    """
    if not path.is_dir():
        return
    if any(entry.is_symlink() or not entry.is_dir() for entry in path.rglob("*")):
        raise ArchiveError(
            f"cannot restore {name!r}: the folder {path} contains other files. "
            "Please restore to an empty folder"
        )
    for folder, _folders, _files in os.walk(path):
        with contextlib.suppress(PermissionError):  # it belongs to another user
            os.chmod(folder, 0o700)  # it may be read-only
    for folder, _folders, _files in os.walk(path, topdown=False):
        os.rmdir(folder)


@dataclass
class _Restored:
    """What a restore has written, to set the permissions and dates at the end."""

    # The mode in the ZIP of each file.
    modes: dict[str, int] = field(default_factory=dict)
    new_folders: set[Path] = field(default_factory=set)
    # Folders that were read-only before, with their permissions.
    opened_folders: dict[Path, int] = field(default_factory=dict)


def _open_private(path: Path, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _prepare_folder(folder: Path, target: Path, restored: _Restored) -> None:
    """Create ``folder`` in ``target``, or make sure that it is writable.

    A folder that was restored before can be gone again, if it was a file in a
    later backup of the chain.
    """
    known = folder in restored.new_folders or folder in restored.opened_folders
    if known and folder.is_dir():
        return
    missing: list[Path] = []
    while not folder.exists():
        missing.append(folder)
        folder = folder.parent
    if (
        folder != target.resolve()
        and folder.is_dir()
        and not os.access(folder, os.W_OK | os.X_OK)
    ):
        permissions = stat.S_IMODE(folder.stat().st_mode)
        with contextlib.suppress(PermissionError):  # it belongs to another user
            folder.chmod(permissions | 0o700)
            restored.opened_folders[folder] = permissions
    for path in reversed(missing):
        path.mkdir(mode=_PRIVATE_FOLDER)
        restored.new_folders.add(path)


def _renamed_files(manifest: Manifest, stored: list[str]) -> dict[str, list[FileRecord]]:
    """Return the files of a ZIP from an older version, by their name in it.

    Older versions replaced each backslash, so the file ``a\\b`` became ``b`` in a
    folder ``a``. The list of the backup still has the right name. A file that
    really is ``a/b`` is also returned, because both are in the ZIP.
    """
    if any("\\" in name for name in stored):
        return {}
    renamed: dict[str, list[FileRecord]] = defaultdict(list)
    for record in sorted(manifest.files, key=lambda record: record.path):
        # An incremental backup also lists files with new permissions, without their content.
        if record.status in {"added", "changed"} or manifest.kind == "full":
            names = record.path.replace("\\", "/").split("/")
            renamed["/".join(name for name in names if name not in {"", "."})].append(record)
    return renamed


def _original_name(info: zipfile.ZipInfo, renamed: dict[str, list[FileRecord]]) -> str:
    records = renamed.get(info.filename)
    if not records:
        return info.filename
    same_size = (record for record in records if record.size == info.file_size)
    record = next(same_size, records[0])
    if len(records) > 1:
        records.remove(record)  # the next file with this name is another one
    return record.path


def extract_zip(
    archive: Path,
    target: Path,
    restored: _Restored | None = None,
    *,
    manifest: Manifest | None = None,
    dry_run: bool = False,
) -> None:
    """Extract ``archive``, and add what was written to ``restored``.

    Only the current user can read new files and folders until their permissions
    are set. With the ``manifest``, files get their names from its list.
    """
    restored = restored or _Restored()
    try:
        with zipfile.ZipFile(archive) as zf:
            renamed = _renamed_files(manifest, zf.namelist()) if manifest else {}
            for info in zf.infolist():
                if info.filename.endswith("/") or info.filename.startswith("OSBACKUP/"):
                    continue
                name = validate_arcname(_original_name(info, renamed))
                dest = safe_extract_path(target, name)
                if dry_run:
                    continue
                _prepare_folder(dest.parent, target, restored)
                _remove_empty_folder(dest, name)
                if dest.is_file():
                    with contextlib.suppress(OSError):
                        dest.chmod(0o600)  # it may be read-only
                with zf.open(info, "r") as src, open(dest, "wb", opener=_open_private) as out:
                    shutil.copyfileobj(src, out)
                restored.modes[name] = info.external_attr >> 16
    except zipfile.BadZipFile as exc:
        raise ArchiveError(f"corrupt zip {archive}: {exc}") from exc


def restored_permissions(modes: list[int], *, umask: int, from_windows: bool = False) -> int:
    """Return the permissions for a file or a folder, from the first usable mode.

    Old backups recorded the mode of a symlink instead of the file behind it, so
    there can be more than one. The setuid and setgid bits are left out, because
    a ZIP does not contain the owner. Windows has no permissions for other users.
    The owner can always open a folder, to reach the restored files in it.
    """
    for mode in modes:
        if stat.S_ISREG(mode):
            permissions = mode & 0o777
        elif stat.S_ISDIR(mode):
            permissions = mode & 0o1777 | 0o500
        else:
            continue
        return permissions & ~umask if from_windows else permissions
    return 0o666 & ~umask


def _set_details(path: Path, mtime_ns: int | None, permissions: int) -> bool:
    """Set the date and the permissions of ``path``. Return whether both worked."""
    worked = True
    try:
        if mtime_ns is not None:
            os.utime(path, ns=(mtime_ns, mtime_ns))
    except (OSError, OverflowError):
        log.debug("cannot set the date of %s", path, exc_info=True)
        worked = False
    try:
        if os.name != "nt" or not path.is_dir():
            path.chmod(permissions)
    except OSError:
        log.debug("cannot set the permissions of %s", path, exc_info=True)
        worked = False
    return worked


def _restore_folders(
    target: Path, restored: _Restored, folders: list[FolderRecord]
) -> tuple[dict[Path, FolderRecord], list[str]]:
    """Create the empty folders of the backup, and remove those that it does not have.

    The earlier backups of a chain can have folders that were deleted later. Only
    folders that this restore created are removed.
    """
    records: dict[Path, FolderRecord] = {}
    failed: list[str] = []
    for folder in sorted(folders, key=lambda folder: folder.path):
        path = safe_extract_path(target, folder.path)
        try:
            _prepare_folder(path, target, restored)
        except OSError:
            log.debug("cannot create the folder %s", path, exc_info=True)
        if path.is_dir():
            records[path] = folder
        else:
            failed.append(folder.path)
    if records:
        for path in sorted(restored.new_folders - records.keys(), reverse=True):
            with contextlib.suppress(OSError):  # it is not empty
                path.rmdir()
    return records, failed


def _restore_details(
    target: Path,
    restored: _Restored,
    files: dict[str, FileRecord],
    folders: list[FolderRecord],
    *,
    from_windows: bool,
) -> None:
    """Set the dates and permissions of everything that was restored.

    This comes last, because a later backup of the chain may have to replace a
    file that is read-only.
    """
    umask = os.umask(0o077)
    os.umask(umask)
    folder_records, failed = _restore_folders(target, restored, folders)
    for name, mode in restored.modes.items():
        file = files.get(name)
        permissions = restored_permissions(
            [file.mode, mode] if file else [mode], umask=umask, from_windows=from_windows
        )
        mtime_ns = file.mtime_ns if file else None
        if not _set_details(safe_extract_path(target, name), mtime_ns, permissions):
            failed.append(name)
    # A folder comes after its content, which would change its date.
    for path in sorted(
        {*restored.new_folders, *restored.opened_folders, *folder_records}, reverse=True
    ):
        if not path.is_dir():
            continue
        folder = folder_records.get(path)
        if folder is not None:
            permissions = restored_permissions(
                [folder.mode], umask=umask, from_windows=from_windows
            )
        else:
            permissions = restored.opened_folders.get(path, 0o777 & ~umask)
        if not _set_details(path, folder.mtime_ns if folder else None, permissions):
            failed.append(str(path.relative_to(target.resolve())))
    if failed:
        log.warning(
            "could not restore the date or the permissions of %s file(s) or folder(s): %s",
            len(failed),
            short_list(failed),
        )


def _apply_backup(
    archive: Path, target: Path, manifest: Manifest, restored: _Restored, *, dry_run: bool
) -> None:
    """Apply one backup of a chain to the files that the earlier backups restored.

    Deletions come first. A deleted file can be in the way of a new folder, and
    after a rename from ``Notes`` to ``notes`` both names are the same file on
    Windows and macOS.
    """
    apply_deletions(target, manifest.files, dry_run=dry_run)
    for record in manifest.files:
        if record.status == "deleted":
            restored.modes.pop(validate_arcname(record.path), None)
    extract_zip(archive, target, restored, manifest=manifest, dry_run=dry_run)


def _find_missing(destination, manifest: Manifest, snapshot: Path) -> str:
    """Describe the files that are in the list of a drive backup, but not in ``snapshot``.

    Older versions could delete a part of an old backup and keep it in the list.
    They also listed files that they could not read.
    """
    try:
        records = reconstruct_inventory(
            load_parent_chain(manifest.backup_id, destination.open_manifest)
        )
    except IncompatibleManifestError:  # the parent is gone, which a restore does not need
        records = {item.path: item for item in manifest.files if item.status != "deleted"}
    # Only files count. Older versions listed broken links with a wrong name.
    missing = [
        path
        for path, record in records.items()
        if stat.S_IFMT(record.mode) in {0, stat.S_IFREG} and not os.path.lexists(snapshot / path)
    ]
    if missing:
        # A drive can store the same name with other characters, for example "e" and an accent.
        # Names in the list do not count, because both names can also be different files.
        stored = (
            Path(folder, name).relative_to(snapshot).as_posix()
            for folder, _names, files in os.walk(snapshot)
            for name in files
        )
        renamed = {unicodedata.normalize("NFC", path) for path in stored if path not in records}
        missing = [path for path in missing if unicodedata.normalize("NFC", path) not in renamed]
    if not missing:
        return ""
    return (
        f"this backup is not complete. {len(missing)} file(s) of its list are missing in "
        f"{snapshot}: {short_list(missing)}"
    )


def restore(
    destination,
    backup_id: str,
    target: Path,
    *,
    dry_run: bool = False,
) -> Manifest:
    manifest = destination.open_manifest(backup_id)
    if manifest.state != "complete":
        raise IncompatibleManifestError(f"backup {backup_id} is not complete (state={manifest.state})")
    target = Path(target)
    if not dry_run:
        target.mkdir(parents=True, exist_ok=True)

    kind = getattr(destination, "kind", "")
    if kind in {"internal", "external"}:
        snapshot = destination.locate(backup_id)
        if snapshot is None:
            raise IncompatibleManifestError(f"snapshot directory for {backup_id} is missing")
        log.info("OperatingSystemBackup: restoring local snapshot %s -> %s", snapshot, target)
        if not dry_run:
            allow_reading_all(snapshot)  # older versions could store files without read permission
        missing = _find_missing(destination, manifest, snapshot)
        try:
            copy_tree(snapshot, target, dry_run=dry_run)
        except OSBackupError as exc:
            raise OSBackupError(f"{exc}. Also, {missing}" if missing else str(exc)) from exc
        if missing:
            raise OSBackupError(
                missing if dry_run else f"{missing}. Everything else was restored to {target}"
            )
        return manifest

    chain = load_parent_chain(backup_id, destination.open_manifest)
    restored = _Restored()
    folders: list[FolderRecord] = []

    def restore_details() -> None:
        if not dry_run:
            _restore_details(
                target,
                restored,
                {validate_arcname(path): file for path, file in reconstruct_inventory(chain).items()},
                folders,
                from_windows=manifest.platform.get("os") == "windows",
            )

    if kind == "zip-home":
        for item in chain:
            archive = destination.locate(item.backup_id)
            if archive is None:
                raise IncompatibleManifestError(f"zip for {item.backup_id} is missing")
            log.info("OperatingSystemBackup: applying zip %s", archive)
            _apply_backup(archive, target, item, restored, dry_run=dry_run)
            folders = read_zip_folders(archive)  # each backup has the full list
        restore_details()
        return manifest

    if kind == "cloud":
        import tempfile

        with tempfile.TemporaryDirectory(prefix="osbackup-restore-") as tmp:
            tmp_path = Path(tmp)
            for item in chain:
                prefix = destination.object_prefix(item.backup_id)
                pack_name = "full.zip" if item.kind == "full" else "delta.zip"
                local_pack = tmp_path / f"{item.backup_id}-{pack_name}"
                destination.provider.download(f"{prefix}/{pack_name}", local_pack)
                _apply_backup(local_pack, target, item, restored, dry_run=dry_run)
                folders = read_zip_folders(local_pack)
        restore_details()
        return manifest

    raise ArchiveError(f"cannot restore destination kind {kind!r}")
