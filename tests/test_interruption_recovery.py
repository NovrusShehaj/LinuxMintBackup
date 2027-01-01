from __future__ import annotations

import json
import logging
import zipfile
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import (
    INNER_FILES,
    ZipHomeDestination,
    read_zip_manifest,
)
from operatingsystembackup.errors import IncompatibleManifestError
from operatingsystembackup.manifest import MANIFEST_INNER_NAME
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore


def _restore_texts(destination, backup_id: str, target: Path) -> dict[str, str]:
    restore(destination, backup_id, target)
    return {p.name: p.read_text(encoding="utf-8") for p in target.rglob("*.txt")}


def test_local_interruption_leaves_previous_snapshot_recoverable(
    tmp_path, force_copy, monkeypatch
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "keep.txt").write_text("first", encoding="utf-8")
    (source / "remove.txt").write_text("old", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    request = BackupRequest(
        destination_type="internal",
        destination=dest,
        sources=[source],
        excludes=[],
        yes=True,
        incremental=True,
        platform="macos",
    )
    adapter = MacOSAdapter()
    first = run_backup(request, {}, adapter=adapter)
    local = LocalDriveDestination(dest, sources=[source])
    latest = local.container / "latest.json"
    previous_pointer = latest.read_bytes()

    (source / "keep.txt").write_text("changed content", encoding="utf-8")
    (source / "remove.txt").unlink()
    (source / "added.txt").write_text("new", encoding="utf-8")

    def interrupt_after_partial_write(items, staging, **kwargs):
        # Simulated abrupt interruption: write only a synthetic marker in the
        # engine's new staging directory, not in the previous snapshot.
        (staging / "torn.txt").write_text("partial", encoding="utf-8")
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(backup_engine, "copy_materialize", interrupt_after_partial_write)
        with pytest.raises(KeyboardInterrupt):
            run_backup(request, {}, adapter=adapter)

    partial = list(local.container.glob("partial-*"))
    assert len(partial) == 1
    assert (partial[0] / "torn.txt").is_file()
    assert latest.read_bytes() == previous_pointer
    assert [entry.backup_id for entry in local.list_history()] == [first.backup_id]
    assert _restore_texts(local, first.backup_id, tmp_path / "prior-restore") == {
        "keep.txt": "first",
        "remove.txt": "old",
    }

    second = run_backup(request, {}, adapter=adapter)
    assert second.kind == "incremental"
    assert second.parent_id == first.backup_id
    assert _restore_texts(local, second.backup_id, tmp_path / "new-restore") == {
        "keep.txt": "changed content",
        "added.txt": "new",
    }
    assert _restore_texts(local, first.backup_id, tmp_path / "prior-restore-again") == {
        "keep.txt": "first",
        "remove.txt": "old",
    }


def _zip_request(source: Path, directory: Path) -> BackupRequest:
    return BackupRequest(
        destination_type="zip-home",
        destination=None,
        sources=[source],
        excludes=[],
        yes=True,
        incremental=True,
        zip_dir=directory,
        platform="macos",
    )


@pytest.mark.parametrize(
    "damage",
    ["missing", "bad_zip", "bad_metadata", "missing_inventory", "bad_inventory"],
)
def test_stale_sidecar_never_becomes_an_incremental_parent(
    tmp_path, force_copy, damage
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "original.txt").write_text("synthetic base", encoding="utf-8")
    directory = tmp_path / "archives"
    request = _zip_request(source, directory)
    first = run_backup(request, {}, adapter=MacOSAdapter())
    assert first.kind == "full"
    archive = Path(first.destination)
    sidecar = archive.with_suffix(".manifest.json")
    assert sidecar.is_file()

    # Damage only the synthetic fixture archive; its intact sidecar is stale.
    if damage == "missing":
        archive.unlink()
    elif damage == "bad_zip":
        archive.write_bytes(b"interrupted archive")
    elif damage == "bad_metadata":
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(MANIFEST_INNER_NAME, "{invalid")
    else:
        # Embedded manifest describes added data but the inventory is missing
        # or malformed. The opportunistic external sidecar must not rescue it.
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(MANIFEST_INNER_NAME, sidecar.read_text(encoding="utf-8"))
            if damage == "bad_inventory":
                zf.writestr("OSBACKUP/files.jsonl", "[1,2]\n")

    dest = ZipHomeDestination(directory, sources=[source])
    assert dest.list_history() == []
    assert dest.locate(first.backup_id) is None
    with pytest.raises(IncompatibleManifestError):
        dest.open_manifest(first.backup_id)

    (source / "original.txt").write_text("new synthetic full file", encoding="utf-8")
    next_backup = run_backup(request, {}, adapter=MacOSAdapter())
    assert next_backup.kind == "full"
    assert next_backup.parent_id is None
    assert _restore_texts(dest, next_backup.backup_id, tmp_path / "restored") == {
        "original.txt": "new synthetic full file"
    }


def test_published_zip_is_recoverable_if_sidecar_write_is_interrupted(
    tmp_path,
    force_copy,
    monkeypatch,
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "first.txt").write_text("base", encoding="utf-8")
    directory = tmp_path / "archives"
    request = _zip_request(source, directory)

    def interrupted_sidecar(*args, **kwargs):
        raise OSError("synthetic metadata interruption")

    with monkeypatch.context() as patch:
        patch.setattr(backup_engine, "write_manifest_sidecar", interrupted_sidecar)
        with pytest.raises(OSError, match="synthetic metadata interruption"):
            run_backup(request, {}, adapter=MacOSAdapter())

    dest = ZipHomeDestination(directory, sources=[source])
    history = dest.list_history()
    assert len(history) == 1
    first = history[0]
    assert first.state == "complete"
    assert not list(directory.glob("*.manifest.json"))
    assert _restore_texts(dest, first.backup_id, tmp_path / "first-restored") == {
        "first.txt": "base"
    }

    (source / "next.txt").write_text("delta", encoding="utf-8")
    second = run_backup(request, {}, adapter=MacOSAdapter())
    assert second.kind == "incremental"
    assert second.parent_id == first.backup_id
    assert _restore_texts(dest, second.backup_id, tmp_path / "second-restored") == {
        "first.txt": "base",
        "next.txt": "delta",
    }


@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_broken_middle_archive_forces_a_restorable_full_backup(
    tmp_path, force_copy, damage
):
    source = tmp_path / "source"
    source.mkdir()
    directory = tmp_path / "archives"
    request = _zip_request(source, directory)
    results = []
    for index in range(3):
        (source / f"file{index}.txt").write_text(f"content {index}", encoding="utf-8")
        results.append(run_backup(request, {}, adapter=MacOSAdapter()))
    assert [result.kind for result in results] == ["full", "incremental", "incremental"]

    # The newest archive is intact, but it needs the damaged one in the middle.
    middle = Path(results[1].destination)
    if damage == "corrupt":
        middle.write_bytes(b"damaged archive")
    else:
        middle.unlink()

    (source / "file3.txt").write_text("content 3", encoding="utf-8")
    recovered = run_backup(request, {}, adapter=MacOSAdapter())
    assert recovered.kind == "full"
    assert recovered.parent_id is None
    dest = ZipHomeDestination(directory, sources=[source])
    assert _restore_texts(dest, recovered.backup_id, tmp_path / "restored") == {
        f"file{index}.txt": f"content {index}" for index in range(4)
    }


def test_truncated_zip_member_does_not_stop_the_next_backup(
    tmp_path, force_copy, monkeypatch
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_text("content", encoding="utf-8")
    directory = tmp_path / "archives"
    request = _zip_request(source, directory)
    run_backup(request, {}, adapter=MacOSAdapter())

    # zipfile raises EOFError when a damaged header points past the file end.
    def truncated(*args, **kwargs):
        raise EOFError

    dest = ZipHomeDestination(directory, sources=[source])
    with monkeypatch.context() as patch:
        patch.setattr(zipfile.ZipFile, "read", truncated)
        assert dest.list_history() == []
        assert run_backup(request, {}, adapter=MacOSAdapter()).kind == "full"


def test_symlinked_archive_is_skipped_with_a_warning(
    tmp_path, force_copy, caplog, monkeypatch
):
    # CLI tests turn propagation off, and older pytest versions then capture nothing.
    monkeypatch.setattr(logging.getLogger("operatingsystembackup"), "propagate", True)
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_text("content", encoding="utf-8")
    directory = tmp_path / "archives"
    first = run_backup(_zip_request(source, directory), {}, adapter=MacOSAdapter())
    archive = Path(first.destination)
    moved = tmp_path / "moved.zip"
    archive.rename(moved)
    try:
        archive.symlink_to(moved)
    except OSError:
        pytest.skip("symlinks are not available")

    with caplog.at_level("WARNING", logger="operatingsystembackup"):
        assert ZipHomeDestination(directory, sources=[source]).list_history() == []
    assert "ignoring symlinked ZIP" in caplog.text


def _rewrite_inventory(archive: Path, edit) -> None:
    """Replace the embedded file records and keep the archive otherwise valid."""
    with zipfile.ZipFile(archive) as zf:
        members = [(info, zf.read(info)) for info in zf.infolist()]
    with zipfile.ZipFile(archive, "w") as zf:
        for info, data in members:
            if info.filename == INNER_FILES:
                records = [json.loads(line) for line in data.decode("utf-8").splitlines()]
                data = "".join(json.dumps(rec) + "\n" for rec in edit(records)).encode()
            zf.writestr(info, data)


def _without(name: str):
    return lambda records: [rec for rec in records if not rec["path"].endswith(name)]


def _with_wrong_status(records):
    return [{**rec, "status": "changed"} for rec in records]


@pytest.mark.parametrize(
    "edit",
    [_without("remove.txt"), lambda records: records + records[:1], _with_wrong_status],
    ids=["missing_record", "extra_record", "wrong_status"],
)
def test_inventory_that_does_not_match_counts_is_not_a_parent(
    tmp_path, force_copy, edit
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "keep.txt").write_text("keep", encoding="utf-8")
    (source / "remove.txt").write_text("remove", encoding="utf-8")
    directory = tmp_path / "archives"
    request = _zip_request(source, directory)
    first = run_backup(request, {}, adapter=MacOSAdapter())
    _rewrite_inventory(Path(first.destination), edit)

    dest = ZipHomeDestination(directory, sources=[source])
    assert dest.list_history() == []
    with pytest.raises(IncompatibleManifestError, match="inventory is incomplete"):
        read_zip_manifest(Path(first.destination))

    (source / "remove.txt").unlink()
    second = run_backup(request, {}, adapter=MacOSAdapter())
    assert second.kind == "full"
    assert second.parent_id is None
    assert _restore_texts(dest, second.backup_id, tmp_path / "restored") == {
        "keep.txt": "keep"
    }


def test_missing_deletion_record_is_not_restored_silently(tmp_path, force_copy):
    source = tmp_path / "source"
    source.mkdir()
    (source / "keep.txt").write_text("keep", encoding="utf-8")
    (source / "remove.txt").write_text("remove", encoding="utf-8")
    directory = tmp_path / "archives"
    request = _zip_request(source, directory)
    first = run_backup(request, {}, adapter=MacOSAdapter())
    (source / "remove.txt").unlink()
    (source / "added.txt").write_text("added", encoding="utf-8")
    second = run_backup(request, {}, adapter=MacOSAdapter())
    assert second.kind == "incremental"
    _rewrite_inventory(Path(second.destination), _without("remove.txt"))

    # Restoring this backup would bring remove.txt back, so it is refused.
    dest = ZipHomeDestination(directory, sources=[source])
    with pytest.raises(IncompatibleManifestError):
        restore(dest, second.backup_id, tmp_path / "refused")

    third = run_backup(request, {}, adapter=MacOSAdapter())
    assert third.parent_id == first.backup_id
    assert _restore_texts(dest, third.backup_id, tmp_path / "restored") == {
        "keep.txt": "keep",
        "added.txt": "added",
    }


@pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
def test_complete_inventory_with_repeated_paths_is_still_a_parent(tmp_path, force_copy):
    # Sources with the same folder name share archive paths, so the inventory
    # has more records than unique paths. That is not an incomplete inventory.
    sources = [tmp_path / parent / "docs" for parent in ("one", "two")]
    for source in sources:
        source.mkdir(parents=True)
        (source / "same.txt").write_text(source.parent.name, encoding="utf-8")
    directory = tmp_path / "archives"
    request = _zip_request(sources[0], directory)
    request.sources = sources
    first = run_backup(request, {}, adapter=MacOSAdapter())
    records = read_zip_manifest(Path(first.destination)).files
    assert len(records) == first.counts["added"] > len({rec.path for rec in records})

    second = run_backup(request, {}, adapter=MacOSAdapter())
    assert second.kind == "incremental"
    assert second.parent_id == first.backup_id
