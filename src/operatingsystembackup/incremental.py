"""Parent selection, change detection, backup ids, and chain retention."""

from __future__ import annotations

import logging
import secrets
from collections import defaultdict
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from operatingsystembackup.errors import IncompatibleManifestError
from operatingsystembackup.manifest import chain_root_id
from operatingsystembackup.models import (
    DiffResult,
    FileRecord,
    InventoryItem,
    Manifest,
    ManifestSummary,
    MissedFiles,
    UnreadablePath,
)
from operatingsystembackup.sources import hash_file, means_gone

log = logging.getLogger("operatingsystembackup")


def new_backup_id() -> str:
    return secrets.token_hex(4)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def stamp_prefix(moment: datetime | None = None) -> str:
    moment = moment or utc_now()
    return moment.strftime("%Y-%m-%d_%H-%M-%S")


def snapshot_dir_name(backup_id: str, moment: datetime | None = None) -> str:
    return f"{stamp_prefix(moment)}-{backup_id}"


def zip_stem(platform: str, distro: str, backup_id: str, moment: datetime | None = None) -> str:
    moment = moment or utc_now()
    stamp = moment.strftime("%Y%m%dT%H%M%S")
    plat = (platform or "unknown").replace("/", "-")
    dist = (distro or "unknown").replace("/", "-")
    return f"osbackup-{plat}-{dist}-{stamp}-{backup_id}"


def complete_backups(history: list[ManifestSummary]) -> list[ManifestSummary]:
    return [item for item in history if item.state == "complete" and not item.legacy]


def newest_complete(history: list[ManifestSummary]) -> ManifestSummary | None:
    complete = complete_backups(history)
    if not complete:
        return None
    return sorted(complete, key=lambda item: (item.timestamp, item.backup_id))[-1]


def select_parent(history: list[ManifestSummary], *, force_full: bool = False) -> ManifestSummary | None:
    if force_full:
        return None
    return newest_complete(history)


def reconstruct_inventory(chain_oldest_first: list[Manifest]) -> dict[str, FileRecord]:
    index: dict[str, FileRecord] = {}
    for manifest in chain_oldest_first:
        if manifest.kind == "full":
            index = {
                record.path: record
                for record in manifest.files
                if record.status != "deleted"
            }
            continue
        for record in manifest.files:
            if record.status == "deleted":
                index.pop(record.path, None)
            else:
                index[record.path] = record
    return index


def load_parent_chain(parent_id: str, opener) -> list[Manifest]:
    chain: list[Manifest] = []
    current: str | None = parent_id
    seen: set[str] = set()
    while current:
        if current in seen:
            raise IncompatibleManifestError(f"parent chain cycle involving {current}")
        seen.add(current)
        try:
            manifest = opener(current)
        except IncompatibleManifestError:
            raise
        except Exception as exc:
            raise IncompatibleManifestError(f"cannot open parent manifest {current}: {exc}") from exc
        chain.append(manifest)
        current = manifest.parent_id
    chain.reverse()
    if chain and chain[0].kind != "full" and chain[0].parent_id:
        raise IncompatibleManifestError(
            f"incomplete parent chain (oldest {chain[0].backup_id} is incremental); use --full"
        )
    return chain


def parent_file_index(parent: ManifestSummary | None, opener) -> dict[str, FileRecord]:
    if parent is None:
        return {}
    chain = load_parent_chain(parent.backup_id, opener)
    _require_clear_names(chain)
    return reconstruct_inventory(chain)


def _require_clear_names(chain: list[Manifest]) -> None:
    """Raise ``IncompatibleManifestError`` if two files of a backup have the same place.

    Older versions replaced each backslash in a name, so the file ``end\\`` is listed
    as ``end/``. To delete it would also delete the file ``end``.
    """
    if not _has_clash({record.path for manifest in chain for record in manifest.files}):
        return
    # This can also be a file that was replaced by a folder in a later backup.
    for end in range(1, len(chain) + 1):
        if _has_clash(reconstruct_inventory(chain[:end])):
            raise IncompatibleManifestError(
                "an older version saved a wrong name for a file with a backslash"
            )


def _has_clash(paths: Collection[str]) -> bool:
    """Return whether two files, or a file and a folder, have the same place in a restore."""
    places = {
        "/".join(name for name in path.split("/") if name not in {"", "."}) for path in paths
    }
    folders: set[str] = set()
    for place in places:
        while (place := place.rpartition("/")[0]) and place not in folders:
            folders.add(place)
    return len(places) < len(paths) or not places.isdisjoint(folders)


def _content_hash(item: InventoryItem) -> str | None:
    """Hash the content of ``item``. Raise ``OSError`` if it cannot be read."""
    if item.is_symlink and item.target is None:
        return None
    if item.is_special:
        return None
    return hash_file(item.abs_path)


def _is_unreadable(path: str, unreadable: set[str]) -> bool:
    location = PurePosixPath(path)
    return any(str(part) in unreadable for part in (location, *location.parents))


def diff_against_parent(
    current: list[InventoryItem],
    parent_index: dict[str, FileRecord],
    *,
    checksum_always: bool = False,
    unreadable: list[UnreadablePath] | None = None,
) -> DiffResult:
    """Compare the current files with the parent backup.

    Files that cannot be read are not added or changed, and they are not deleted
    either: ``kept`` lists the records of their last readable version.
    ``unreadable`` holds what the inventory could not read.
    """
    unreadable = list(unreadable or [])
    found: set[str] = set()
    added: list[InventoryItem] = []
    changed: list[InventoryItem] = []
    unchanged: list[InventoryItem] = []
    touched: list[InventoryItem] = []

    for item in current:
        previous = parent_index.get(item.relpath)
        meta_same = previous is not None and (
            item.size == previous.size
            and item.mtime_ns == previous.mtime_ns
            and item.mode == previous.mode
            and item.target == previous.target
        )
        if meta_same and not checksum_always:
            item.status = "unchanged"
            item.sha256 = previous.sha256
            unchanged.append(item)
            found.add(item.relpath)
            continue

        try:
            item.sha256 = _content_hash(item)
        except OSError as exc:
            if not means_gone(exc):
                unreadable.append(UnreadablePath(item.abs_path, item.relpath))
            continue

        found.add(item.relpath)
        if previous is None:
            item.status = "added"
            added.append(item)
        elif (item.sha256 and item.sha256 == previous.sha256) or (
            item.sha256 is None and meta_same
        ):
            item.status = "unchanged"
            unchanged.append(item)
            if not meta_same:
                touched.append(item)
        else:
            item.status = "changed"
            changed.append(item)

    unreadable_paths = {str(PurePosixPath(entry.relpath)) for entry in unreadable}
    kept: list[FileRecord] = []
    deleted: list[FileRecord] = []
    for path, record in parent_index.items():
        if path in found:
            continue
        if unreadable_paths and _is_unreadable(path, unreadable_paths):
            kept.append(record)
            continue
        deleted.append(_deleted_record(record))
    deleted.sort(key=lambda rec: rec.path)
    return DiffResult(
        added=added,
        changed=changed,
        deleted=deleted,
        unchanged=unchanged,
        touched=touched,
        kept=kept,
        unreadable=unreadable,
    )


def _deleted_record(record: FileRecord) -> FileRecord:
    return FileRecord(
        path=record.path,
        size=record.size,
        mtime_ns=record.mtime_ns,
        mode=record.mode,
        sha256=record.sha256,
        status="deleted",
    )


def leave_out_missed(
    diff: DiffResult, missed: MissedFiles, parent_index: dict[str, FileRecord]
) -> None:
    """Correct ``diff`` for files that could not be stored after the comparison."""
    paths = {item.relpath for item in [*missed.gone, *missed.unreadable, *missed.unstorable]}
    for items in (diff.added, diff.changed, diff.unchanged, diff.touched):
        items[:] = [item for item in items if item.relpath not in paths]
    for item in missed.gone:
        if item.relpath in parent_index:
            diff.deleted.append(_deleted_record(parent_index[item.relpath]))
    diff.deleted.sort(key=lambda record: record.path)
    for item in missed.unreadable:
        diff.unreadable.append(UnreadablePath(item.abs_path, item.relpath))
    for item in [*missed.unreadable, *missed.unstorable]:
        diff.skipped += 1
        if item.relpath in parent_index:
            diff.kept.append(parent_index[item.relpath])


def leave_out_kept(diff: DiffResult, missing: list[FileRecord]) -> None:
    """Correct ``diff`` for unreadable files whose last version is not available."""
    paths = {record.path for record in missing}
    diff.kept[:] = [record for record in diff.kept if record.path not in paths]
    diff.deleted.extend(_deleted_record(record) for record in missing)
    diff.deleted.sort(key=lambda record: record.path)


def records_for_manifest(diff: DiffResult, *, kind: str) -> list[FileRecord]:
    records: list[FileRecord] = []
    if kind == "full":
        for item in [*diff.added, *diff.changed, *diff.unchanged]:
            records.append(_item_record(item, item.status or "added"))
        return records
    for item in diff.added:
        records.append(_item_record(item, "added"))
    for item in diff.changed:
        records.append(_item_record(item, "changed"))
    for item in diff.touched:
        records.append(_item_record(item, "unchanged"))
    records.extend(diff.deleted)
    return records


def _item_record(item: InventoryItem, status: str) -> FileRecord:
    return FileRecord(
        path=item.relpath,
        size=item.size,
        mtime_ns=item.mtime_ns,
        mode=item.mode,
        sha256=item.sha256,
        status=status,  # type: ignore[arg-type]
        target=item.target,
    )


def children_first(chain: list[ManifestSummary]) -> list[ManifestSummary]:
    """Return ``chain`` in the order to delete it.

    If the deletion stops, no backup is left without its parent. Timestamps are
    not enough for this, because the clock of a computer can be set back.
    """
    parents = {item.backup_id: item.parent_id for item in chain}

    def depth(item: ManifestSummary) -> int:
        count, parent = 0, item.parent_id
        while parent in parents and count < len(chain):
            count, parent = count + 1, parents[parent]
        return count

    return sorted(chain, key=depth, reverse=True)


def apply_retention(
    history: list[ManifestSummary],
    *,
    max_backups: int = 14,
    max_days: int | None = None,
    now: datetime | None = None,
    independent: bool = False,
) -> list[list[ManifestSummary]]:
    """Return the old backups that should be deleted, grouped by their chain.

    The newest ``max_backups`` backups always stay, unless they are older than
    ``max_days``. A ZIP needs all earlier backups of its chain, so a chain is only
    deleted as a whole, which can keep more backups. The snapshots on a drive are
    ``independent``, so each of them can be deleted on its own. The newest backup
    and its chain are never deleted.
    """
    complete = complete_backups(history)
    by_id = {item.backup_id: item for item in complete}
    roots = {backup_id: chain_root_id(backup_id, by_id) for backup_id in by_id}
    grouped: dict[str, list[ManifestSummary]] = defaultdict(list)
    for item in complete:
        grouped[item.backup_id if independent else roots[item.backup_id]].append(item)
    units = sorted(
        grouped.values(),
        key=lambda members: max((member.timestamp, member.backup_id) for member in members),
    )

    cutoff = ""
    if max_days is not None and max_days > 0:
        cutoff = ((now or utc_now()) - timedelta(days=max_days)).isoformat()
    kept = len(complete)
    doomed: dict[str, list[ManifestSummary]] = defaultdict(list)
    for members in units[:-1]:
        too_old = max(member.timestamp for member in members) < cutoff
        if not too_old and kept - len(members) < max_backups:
            break
        kept -= len(members)
        for member in members:
            doomed[roots[member.backup_id]].append(member)

    if doomed:
        log.info(
            "old backups to delete: %s, backups to keep: %s (the limit is %s)",
            len(complete) - kept,
            kept,
            max_backups,
        )
    if units and len(units[-1]) > max_backups:
        log.info(
            "%s backups are kept, which is more than the limit of %s, because the newest one "
            "needs the others. You can start again with --full. The old ones are then deleted "
            "as soon as there are %s newer backups",
            kept,
            max_backups,
            max_backups,
        )
    return list(doomed.values())


def unique_zip_path(directory: Path, stem: str) -> Path:
    candidate = directory / f"{stem}.zip"
    n = 2
    while candidate.exists() or candidate.with_name(candidate.name + ".partial").exists():
        candidate = directory / f"{stem}-{n}.zip"
        n += 1
    return candidate
