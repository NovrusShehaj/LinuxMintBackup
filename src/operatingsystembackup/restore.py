"""Restore from local snapshots, ZIP chains, and cloud packs."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import zipfile
from pathlib import Path

from operatingsystembackup.copy_backend import copy_tree
from operatingsystembackup.destinations.zip_home import validate_arcname
from operatingsystembackup.errors import ArchiveError, IncompatibleManifestError
from operatingsystembackup.fsutil import short_list
from operatingsystembackup.incremental import load_parent_chain, reconstruct_inventory
from operatingsystembackup.models import FileRecord, Manifest
from operatingsystembackup.sources import is_relative_to

log = logging.getLogger("operatingsystembackup")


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
    for folder, _folders, _files in os.walk(path, topdown=False):
        os.rmdir(folder)


def _open_private(path: Path, flags: int) -> int:
    return os.open(path, flags, 0o600)


def extract_zip(archive: Path, target: Path, *, dry_run: bool = False) -> dict[str, int]:
    """Extract ``archive``, and return the file modes that it contains.

    Only the current user can read the new files until their permissions are set.
    """
    modes: dict[str, int] = {}
    try:
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                if name.endswith("/"):
                    continue
                if name.startswith("OSBACKUP/"):
                    continue
                dest = safe_extract_path(target, name)
                if dry_run:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                _remove_empty_folder(dest, name)
                if dest.is_file():
                    with contextlib.suppress(OSError):
                        dest.chmod(0o600)  # it may be read-only
                with zf.open(info, "r") as src, open(dest, "wb", opener=_open_private) as out:
                    shutil.copyfileobj(src, out)
                modes[name] = info.external_attr >> 16
    except zipfile.BadZipFile as exc:
        raise ArchiveError(f"corrupt zip {archive}: {exc}") from exc
    return modes


def restored_permissions(modes: list[int], *, umask: int, from_windows: bool = False) -> int:
    """Return the permissions for a restored file, from the first usable mode.

    Old backups recorded the mode of a symlink instead of the file behind it, so
    there can be more than one. The setuid and setgid bits are left out, because
    a ZIP does not contain the owner. Windows has no permissions for other users.
    """
    for mode in modes:
        if stat.S_ISREG(mode):
            permissions = mode & 0o777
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
        path.chmod(permissions)
    except OSError:
        log.debug("cannot set the permissions of %s", path, exc_info=True)
        worked = False
    return worked


def _restore_details(
    target: Path, modes: dict[str, int], records: dict[str, FileRecord], *, from_windows: bool
) -> None:
    """Set the dates and permissions of the files in ``modes``.

    This comes last, because a later backup of the chain may have to replace a
    file that is read-only.
    """
    umask = os.umask(0o077)
    os.umask(umask)
    failed: list[str] = []
    for name, mode in modes.items():
        record = records.get(name)
        permissions = restored_permissions(
            [record.mode, mode] if record else [mode], umask=umask, from_windows=from_windows
        )
        mtime_ns = record.mtime_ns if record else None
        if not _set_details(safe_extract_path(target, name), mtime_ns, permissions):
            failed.append(name)
    if failed:
        log.warning(
            "could not restore the date or the permissions of %s file(s): %s",
            len(failed),
            short_list(failed),
        )


def _apply_backup(
    archive: Path, target: Path, manifest: Manifest, modes: dict[str, int], *, dry_run: bool
) -> None:
    """Apply one backup of a chain to the files that the earlier backups restored.

    Deletions come first. A deleted file can be in the way of a new folder, and
    after a rename from ``Notes`` to ``notes`` both names are the same file on
    Windows and macOS. ``modes`` keeps track of the restored files.
    """
    apply_deletions(target, manifest.files, dry_run=dry_run)
    for record in manifest.files:
        if record.status == "deleted":
            modes.pop(record.path, None)
    modes.update(extract_zip(archive, target, dry_run=dry_run))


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
        copy_tree(snapshot, target, dry_run=dry_run)
        return manifest

    chain = load_parent_chain(backup_id, destination.open_manifest)
    modes: dict[str, int] = {}

    def restore_details() -> None:
        if not dry_run:
            _restore_details(
                target,
                modes,
                reconstruct_inventory(chain),
                from_windows=manifest.platform.get("os") == "windows",
            )

    if kind == "zip-home":
        for item in chain:
            archive = destination.locate(item.backup_id)
            if archive is None:
                raise IncompatibleManifestError(f"zip for {item.backup_id} is missing")
            log.info("OperatingSystemBackup: applying zip %s", archive)
            _apply_backup(archive, target, item, modes, dry_run=dry_run)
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
                _apply_backup(local_pack, target, item, modes, dry_run=dry_run)
        restore_details()
        return manifest

    raise ArchiveError(f"cannot restore destination kind {kind!r}")
