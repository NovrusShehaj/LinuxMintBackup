"""Home-directory ZIP archives (full and incremental packs)."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from operatingsystembackup.errors import ArchiveError, IncompatibleManifestError
from operatingsystembackup.fsutil import dest_inside_source, ensure_dir, free_bytes, is_writable_dir, resolve_path
from operatingsystembackup.incremental import unique_zip_path, zip_stem
from operatingsystembackup.manifest import MANIFEST_INNER_NAME, load_manifest, parse_manifest_data, summarize
from operatingsystembackup.models import (
    FileRecord,
    FolderRecord,
    InventoryItem,
    Manifest,
    ManifestSummary,
    MissedFiles,
    StagingLocation,
    ValidationReport,
)
from operatingsystembackup.sources import note_missed

log = logging.getLogger("operatingsystembackup")

DEFAULT_ZIP_DIRNAME = "osbackup-archives"
INNER_FILES = "OSBACKUP/files.jsonl"
INNER_FOLDERS = "OSBACKUP/folders.jsonl"


class ZipHomeDestination:
    kind = "zip-home"

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        sources: list[Path] | None = None,
        compression: str = "deflate",
        platform: str = "unknown",
        distro: str = "unknown",
    ) -> None:
        self.directory = resolve_path(directory) if directory else resolve_path(Path.home() / DEFAULT_ZIP_DIRNAME)
        self.sources = list(sources or [])
        self.compression = zipfile.ZIP_DEFLATED if compression != "stored" else zipfile.ZIP_STORED
        self.platform = platform
        self.distro = distro

    def validate(self) -> ValidationReport:
        messages: list[str] = []
        warnings: list[str] = []
        errors: list[str] = []
        path = self.directory
        if path.exists() and not path.is_dir():
            errors.append(f"zip directory is not a directory: {path}")
        elif path.exists() and not is_writable_dir(path):
            errors.append(f"zip directory is not writable: {path}")
        elif not path.exists():
            parent = path.parent
            if not parent.exists() or not is_writable_dir(parent):
                errors.append(f"cannot create zip directory {path}")
            else:
                messages.append(f"{path} will be created")
        if self.sources:
            hit = dest_inside_source(path, self.sources)
            if hit is not None:
                warnings.append(
                    f"zip directory {path} is inside source {resolve_path(hit)} and will be excluded from the archive"
                )
        leftover = []
        if path.is_dir():
            leftover = sorted(p.name for p in path.glob("*.zip.partial"))
        if leftover:
            warnings.append("leftover partial zip files will be ignored: " + ", ".join(leftover[:8]))
        return ValidationReport(
            ok=not errors,
            messages=messages,
            warnings=warnings,
            errors=errors,
            free_bytes=free_bytes(path if path.exists() else path.parent),
        )

    def planned_name(self, backup_id: str, stamp: str | None = None) -> str:
        from datetime import datetime, timezone

        moment = None
        if stamp:
            try:
                moment = datetime.strptime(stamp, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=timezone.utc)
            except ValueError:
                moment = None
        return unique_zip_path(self.directory, zip_stem(self.platform, self.distro, backup_id, moment)).name

    def prepare_backup(self, backup_id: str, *, stamp: str) -> StagingLocation:
        ensure_dir(self.directory, mode=0o700)
        from datetime import datetime, timezone

        try:
            moment = datetime.strptime(stamp, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=timezone.utc)
        except ValueError:
            moment = None
        final = unique_zip_path(self.directory, zip_stem(self.platform, self.distro, backup_id, moment))
        partial = final.with_name(final.name + ".partial")
        if partial.exists():
            partial.unlink()
        return StagingLocation(
            path=partial,
            backup_id=backup_id,
            final_path=final,
            stamp=stamp,
            extra={"sidecar": str(final.with_suffix(".manifest.json"))},
        )

    def commit(self, staging: StagingLocation) -> Path:
        final = staging.final_path
        if final is None:
            raise ArchiveError("zip staging is missing final_path")
        if not staging.path.is_file():
            raise ArchiveError(f"partial zip missing: {staging.path}")
        if final.exists():
            raise ArchiveError(f"refusing to overwrite {final}")
        os.replace(staging.path, final)
        staging.is_partial = False
        return final

    def abort(self, staging: StagingLocation) -> None:
        if staging.path.exists() and staging.is_partial:
            try:
                staging.path.unlink()
            except OSError:
                pass

    def _archives(self) -> list[Path]:
        return sorted(self.directory.glob("*.zip")) if self.directory.is_dir() else []

    def _read_complete(self, archive: Path) -> Manifest | None:
        """Return the manifest of ``archive``, or ``None`` if it is not a usable backup."""
        if archive.is_symlink():
            log.warning("ignoring symlinked ZIP %s: archives must be regular files", archive)
            return None
        if not archive.is_file():
            return None
        try:
            manifest = read_zip_manifest(archive)
        except (IncompatibleManifestError, ArchiveError) as exc:
            log.warning("ignoring unavailable or invalid ZIP %s: %s", archive, exc)
            return None
        return manifest if manifest.state == "complete" else None

    def list_history(self) -> list[ManifestSummary]:
        # Only published archives with readable, complete embedded manifests
        # are eligible parents. Sidecars can survive a deleted/corrupt ZIP or
        # be absent after interruption between the archive and sidecar writes;
        # neither situation should create a phantom or missing backup.
        found: dict[str, ManifestSummary] = {}
        for archive in self._archives():
            manifest = self._read_complete(archive)
            if manifest is not None:
                found.setdefault(manifest.backup_id, summarize(manifest, archive))
        return list(found.values())

    def _find(self, backup_id: str) -> tuple[Path, Manifest] | None:
        # The name of an archive has its id, so the others are only read if it was renamed.
        for archive in sorted(self._archives(), key=lambda path: backup_id not in path.name):
            manifest = self._read_complete(archive)
            if manifest is not None and manifest.backup_id == backup_id:
                return archive, manifest
        return None

    def locate(self, backup_id: str) -> Path | None:
        found = self._find(backup_id)
        return found[0] if found else None

    def open_manifest(self, backup_id: str) -> Manifest:
        found = self._find(backup_id)
        if found is None:
            raise IncompatibleManifestError(f"backup {backup_id} not found in {self.directory}")
        archive, manifest = found
        manifest.directory = str(archive)
        return manifest

    def delete_backup(self, backup_id: str) -> None:
        archive = self.locate(backup_id)
        sidecar = None
        if archive is not None:
            jsonl = archive.with_name(archive.stem + ".files.jsonl")
            jsonl.unlink(missing_ok=True)
            sidecar = archive.with_name(archive.stem + ".manifest.json")
            if archive.parent != resolve_path(self.directory):
                raise ArchiveError(f"refusing to delete unmanaged path {archive}")
            log.info("retention deleting %s", archive)
            archive.unlink(missing_ok=True)
        if sidecar is not None and sidecar.is_file():
            sidecar.unlink(missing_ok=True)
        elif self.directory.is_dir():
            for path in self.directory.glob("*.manifest.json"):
                try:
                    if load_manifest(path).backup_id == backup_id:
                        path.unlink(missing_ok=True)
                except IncompatibleManifestError:
                    continue


def write_manifest_sidecar(archive: Path, manifest: Manifest) -> None:
    from operatingsystembackup.manifest import write_json
    import json

    sidecar = archive.with_name(archive.stem + ".manifest.json")
    payload = manifest.to_json()
    payload["files"] = []
    write_json(sidecar, payload)
    jsonl = archive.with_name(archive.stem + ".files.jsonl")
    with jsonl.open("w", encoding="utf-8") as handle:
        for rec in manifest.files:
            handle.write(json.dumps(rec.to_json(), separators=(",", ":")) + "\n")


def read_zip_manifest(archive: Path) -> Manifest:
    try:
        with zipfile.ZipFile(archive) as zf:
            try:
                raw = zf.read(MANIFEST_INNER_NAME)
            except KeyError as exc:
                raise IncompatibleManifestError(f"{archive} has no {MANIFEST_INNER_NAME}") from exc
            import json

            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise IncompatibleManifestError(f"{archive} manifest must be a JSON object")
            manifest = parse_manifest_data(data, origin=str(archive))
            try:
                jsonl = zf.read(INNER_FILES).decode("utf-8")
            except KeyError:
                jsonl = ""
            if jsonl and not manifest.files:
                from operatingsystembackup.models import FileRecord

                records = []
                for line in jsonl.splitlines():
                    if line.strip():
                        record = json.loads(line)
                        if not isinstance(record, dict):
                            raise IncompatibleManifestError(f"{archive} file record must be a JSON object")
                        records.append(FileRecord.from_json(record))
                manifest.files = records
            _require_complete_inventory(manifest, archive)
            return manifest
    except (zipfile.BadZipFile, EOFError, OSError, RuntimeError, zlib.error) as exc:
        raise ArchiveError(f"unreadable zip {archive}: {exc}") from exc
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise IncompatibleManifestError(f"invalid embedded ZIP metadata in {archive}: {exc}") from exc


def _require_complete_inventory(manifest: Manifest, archive: Path) -> None:
    """Reject an archive whose file records do not match its manifest counts.

    The next incremental is compared with these records, so a file missing from
    them is never recorded as deleted and would come back on restore. Count
    records, not unique paths: a source that is listed twice repeats its paths.
    """
    listed = Counter(record.status for record in manifest.files)
    for status in ("added", "changed", "deleted"):
        expected = manifest.counts.get(status)
        if expected is not None and listed[status] != expected:
            raise IncompatibleManifestError(
                f"{archive} file inventory is incomplete or inconsistent: "
                f"{listed[status]} {status} files listed, manifest counts {expected}"
            )


def read_zip_folders(archive: Path) -> list[FolderRecord]:
    """Return the folders of a backup. Older backups do not have this list."""
    import json

    try:
        with zipfile.ZipFile(archive) as zf:
            if INNER_FOLDERS not in zf.namelist():
                return []
            lines = zf.read(INNER_FOLDERS).decode("utf-8").splitlines()
        return [FolderRecord.from_json(json.loads(line)) for line in lines]
    except (zipfile.BadZipFile, zlib.error, KeyError, TypeError, ValueError) as exc:
        raise ArchiveError(f"cannot read the folder list of {archive}: {exc}") from exc


def read_zip_files(archive: Path) -> list[FileRecord]:
    try:
        manifest = read_zip_manifest(archive)
    except (IncompatibleManifestError, ArchiveError):
        return []
    return list(manifest.files)


def validate_arcname(name: str) -> str:
    """Return the name of a file in a ZIP, and refuse names that lead out of a folder.

    Only Windows uses a backslash to separate folders. On other systems it is a
    normal character, for example in ``dev-disk\\x2duuid.swap``.
    """
    raw = name.replace("\\", "/") if os.name == "nt" else name
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        raise ArchiveError(f"refusing absolute archive member {name!r}")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if ".." in parts:
        raise ArchiveError(f"refusing archive member path traversal {name!r}")
    if not parts:
        raise ArchiveError(f"refusing empty archive member {name!r}")
    return "/".join(parts)


def can_pack(path: Path) -> bool:
    """Return whether ``path`` is a file, or a symlink that leads to one.

    A broken symlink has no content, and reading a socket or a named pipe fails
    or never ends. ``/dev/null`` is allowed, because it reads as an empty file
    and systemd uses links to it to disable a unit.

    A file without access is not broken. It is accepted here, so that the
    comparison with the parent backup reports it and keeps its last version.
    """
    try:
        found = path.stat()
        return stat.S_ISREG(found.st_mode) or (
            stat.S_ISCHR(found.st_mode)
            and os.path.samestat(found, os.stat(os.devnull))
        )
    except PermissionError:
        return True
    except OSError:
        return False


def split_packable(
    items: list[InventoryItem],
) -> tuple[list[InventoryItem], list[InventoryItem]]:
    """Split ``items`` into those that a ZIP can store and those that it cannot."""
    packable: list[InventoryItem] = []
    skipped: list[InventoryItem] = []
    for item in items:
        if not can_pack(item.abs_path):
            skipped.append(item)
            continue
        if item.is_symlink:
            _describe_target(item)
        packable.append(item)
    return packable, skipped


def _describe_target(item: InventoryItem) -> None:
    """Describe the file behind a symlink, because a ZIP stores its content.

    The link itself stays the same when that file changes.
    """
    item.target = str(resolve_path(item.abs_path))
    try:
        found = item.abs_path.stat()
    except OSError:
        return  # the comparison reports it as unreadable
    if stat.S_ISREG(found.st_mode):
        item.size = int(found.st_size)
        item.mtime_ns = int(found.st_mtime_ns)
        item.mode = int(found.st_mode)


def _open_source(item: InventoryItem, missed: MissedFiles) -> BinaryIO | None:
    """Open ``item``, or add it to ``missed`` if it is gone or unreadable."""
    try:
        if can_pack(item.abs_path):
            return item.abs_path.open("rb")
    except OSError:
        pass
    return None if note_missed(item, missed) else item.abs_path.open("rb")


def _zip_info(name: str, found: os.stat_result) -> zipfile.ZipInfo:
    """Describe a file for a ZIP, which can only store dates from 1980 to 2107.

    Other dates are replaced by the nearest possible one. The manifest keeps the
    real date.
    """
    # Windows cannot convert dates before 1970.
    date = time.localtime(min(max(found.st_mtime, 0), 2**33))[:6]
    date = min(max(date, (1980, 1, 1, 0, 0, 0)), (2107, 12, 31, 23, 59, 59))
    info = zipfile.ZipInfo(name, date)
    info.external_attr = (found.st_mode & 0xFFFF) << 16
    info.file_size = found.st_size
    return info


def pack_zip(
    zip_path: Path,
    items: list[InventoryItem],
    *,
    manifest: Manifest,
    on_missed: Callable[[MissedFiles], None],
    folders: list[FolderRecord],
    metadata: dict[str, str] | None = None,
    compression: int = zipfile.ZIP_DEFLATED,
) -> None:
    """Write ``items``, the manifest and the list of all folders to a ZIP.

    ``on_missed`` gets the files that could not be stored, and can still correct
    ``manifest``.
    """
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    import json

    missed = MissedFiles()
    try:
        with zipfile.ZipFile(zip_path, "w", compression=compression, allowZip64=True) as zf:
            for item in sorted(items, key=lambda item: item.relpath):
                name = validate_arcname(item.relpath)
                source = _open_source(item, missed)
                if source is None:
                    continue
                with source:
                    # The open file still has its details if the path is deleted now.
                    info = _zip_info(name, os.fstat(source.fileno()))
                    info.compress_type = compression
                    with zf.open(info, "w") as packed:
                        shutil.copyfileobj(source, packed)
            on_missed(missed)
            slim = manifest.to_json()
            slim["files"] = []

            def lines(records: list[FileRecord] | list[FolderRecord]) -> str:
                return "".join(
                    json.dumps(record.to_json(), separators=(",", ":")) + "\n"
                    for record in records
                )

            for name, content in sorted((metadata or {}).items()):
                zf.writestr(validate_arcname(name), content)
            zf.writestr(MANIFEST_INNER_NAME, json.dumps(slim, indent=2) + "\n")
            zf.writestr(INNER_FILES, lines(manifest.files))
            zf.writestr(INNER_FOLDERS, lines(folders))
    except zipfile.LargeZipFile as exc:
        raise ArchiveError(f"zip too large (ZIP64 required): {exc}") from exc
    except OSError as exc:
        raise ArchiveError(f"failed to write zip {zip_path}: {exc}") from exc
