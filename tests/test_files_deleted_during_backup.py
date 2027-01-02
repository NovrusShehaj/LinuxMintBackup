"""Files that are deleted, replaced or locked while a backup is running."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, copy_backend
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.errors import InaccessibleSourceError
from operatingsystembackup.incremental import (
    diff_against_parent,
    load_parent_chain,
    reconstruct_inventory,
)
from operatingsystembackup.models import BackupRequest, FileRecord
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import find_missed, probe
from operatingsystembackup.sources import source_devices, walk_inventory


class Backups:
    def __init__(self, kind: str, source: Path, tmp_path: Path, monkeypatch) -> None:
        self.kind = kind
        self.source = source
        self.tmp_path = tmp_path
        self.type = {"zip": "zip-home", "cloud": "cloud"}.get(kind, "external")
        self.drive = tmp_path / "drive"
        self.drive.mkdir()
        self.cloud = MemoryCloudProvider()
        self._before_copy = None
        if self.type == "zip-home":
            self.destination = ZipHomeDestination(self.drive, sources=[source])
        elif self.type == "cloud":
            self.destination = CloudDestination(self.cloud, sources=[source])
        else:
            self.destination = LocalDriveDestination(self.drive, sources=[source])
        compare = backup_engine.diff_against_parent

        def compare_then_change(*args, **kwargs):
            diff = compare(*args, **kwargs)
            if self._before_copy is not None:
                self._before_copy()
            return diff

        monkeypatch.setattr(backup_engine, "diff_against_parent", compare_then_change)
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: kind == "rsync")

    def run(self, before_copy=None):
        """Make a backup, and call ``before_copy`` after the comparison."""
        self._before_copy = before_copy
        request = BackupRequest(
            destination_type=self.type,
            destination=self.drive if self.type == "external" else None,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=True,
            zip_dir=self.drive if self.type == "zip-home" else None,
            platform="macos",
        )
        return run_backup(request, {}, adapter=MacOSAdapter(), cloud_provider=self.cloud)

    def listed(self, result) -> set[str]:
        chain = load_parent_chain(result.backup_id, self.destination.open_manifest)
        return {path.removeprefix("extra/data/") for path in reconstruct_inventory(chain)}

    def restored(self, result) -> dict[str, str]:
        target = self.tmp_path / f"restored-{result.backup_id}"
        restore(self.destination, result.backup_id, target)
        root = target / "extra" / "data"
        return {
            path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in root.rglob("*")
            if path.is_file()
        }


@pytest.fixture
def source(tmp_path) -> Path:
    source = tmp_path / "data"
    source.mkdir()
    (source / "keep.txt").write_text("keep", encoding="utf-8")
    (source / "temp.txt").write_text("first", encoding="utf-8")
    return source


@pytest.fixture(params=["zip", "cloud", "copy", "rsync"])
def backups(request, source, tmp_path, monkeypatch) -> Backups:
    if request.param == "rsync" and not probe().available:
        pytest.skip("rsync is not available")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    return Backups(request.param, source, tmp_path, monkeypatch)


def test_deleted_new_file_is_not_listed(backups, source):
    result = backups.run(before_copy=(source / "temp.txt").unlink)
    assert backups.listed(result) == {"keep.txt"}
    assert backups.restored(result) == {"keep.txt": "keep"}
    assert result.counts["added"] == 1
    assert not any("file(s)" in warning for warning in result.warnings)


def test_deleted_changed_file_is_recorded_as_deleted(backups, source):
    first = backups.run()
    (source / "temp.txt").write_text("second version", encoding="utf-8")
    second = backups.run(before_copy=(source / "temp.txt").unlink)
    assert second.kind == "incremental"
    assert (second.counts["changed"], second.counts["deleted"]) == (0, 1)
    assert backups.listed(second) == {"keep.txt"}
    assert backups.restored(second) == {"keep.txt": "keep"}
    assert backups.restored(first)["temp.txt"] == "first"


def test_deleted_unchanged_file_is_listed_only_if_it_is_stored(backups, source):
    backups.run()
    second = backups.run(before_copy=(source / "temp.txt").unlink)
    assert backups.listed(second) == set(backups.restored(second))
    third = backups.run()
    assert backups.listed(third) == set(backups.restored(third)) == {"keep.txt"}


def test_file_that_comes_back_is_stored_again(backups, source):
    backups.run(before_copy=(source / "temp.txt").unlink)
    (source / "temp.txt").write_text("back", encoding="utf-8")
    assert backups.restored(backups.run()) == {"keep.txt": "keep", "temp.txt": "back"}


def test_file_that_becomes_a_folder_is_not_listed(backups, source):
    def replace() -> None:
        (source / "temp.txt").unlink()
        (source / "temp.txt").mkdir()

    result = backups.run(before_copy=replace)
    assert backups.listed(result) == {"keep.txt"}
    assert backups.restored(result) == {"keep.txt": "keep"}


def test_deleted_file_behind_a_link(backups, source, tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("content", encoding="utf-8")
    try:
        (source / "link.txt").symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available")
    result = backups.run(before_copy=target.unlink)
    # A drive keeps the link itself, but a ZIP needs the content behind it.
    expected = {"keep.txt", "temp.txt"} | ({"link.txt"} if backups.type == "external" else set())
    assert backups.listed(result) == expected


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
)
def test_file_that_becomes_unreadable_keeps_its_last_version(backups, source):
    backups.run()
    (source / "temp.txt").write_text("second version", encoding="utf-8")
    result = backups.run(before_copy=lambda: (source / "temp.txt").chmod(0))
    assert result.counts["changed"] == 0
    assert result.counts["skipped"] == 1
    assert any("could not read 1 file(s)" in warning for warning in result.warnings)
    assert backups.restored(result)["temp.txt"] == "first"
    (source / "temp.txt").chmod(0o600)
    assert backups.restored(backups.run())["temp.txt"] == "second version"


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
)
def test_old_version_in_an_rsync_snapshot_is_recognized(source, tmp_path):
    items, _skipped = walk_inventory([source], [])
    snapshot = tmp_path / "snapshot"
    shutil.copytree(source, snapshot / "extra" / "data")
    devices = set(source_devices([source]).values())
    for item in items:
        item.status = "changed"
    assert find_missed(items, snapshot, devices).unreadable == []
    # The rsync of macOS starts with a copy of the last version, and keeps it on an error.
    (snapshot / "extra" / "data" / "temp.txt").write_text("the last version", encoding="utf-8")
    assert find_missed(items, snapshot, devices).unreadable == []
    (source / "temp.txt").chmod(0)
    missed = find_missed(items, snapshot, devices)
    assert [item.relpath for item in missed.unreadable] == ["extra/data/temp.txt"]


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
)
def test_unreadable_file_without_a_last_version_is_not_listed(source, tmp_path, monkeypatch):
    backups = Backups("copy", source, tmp_path, monkeypatch)
    first = backups.run()
    # The snapshot can differ from its manifest if the file changed in between.
    stored = backups.destination.locate(first.backup_id) / "extra" / "data" / "temp.txt"
    stored.write_text("something else", encoding="utf-8")
    (source / "temp.txt").chmod(0)
    os.utime(source / "temp.txt", (1, 1))
    result = backups.run()
    assert any("could not keep the earlier version" in warning for warning in result.warnings)
    assert backups.listed(result) == set(backups.restored(result)) == {"keep.txt"}


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
)
def test_file_that_was_replaced_by_an_unreadable_folder(backups, source):
    backups.run()
    (source / "temp.txt").unlink()
    (source / "temp.txt").mkdir(mode=0)
    result = backups.run()
    # rsync stores the empty folder, and the others keep the last version of the file.
    expected = {"keep.txt"} if backups.kind == "rsync" else {"keep.txt", "temp.txt"}
    assert backups.listed(result) == expected


@pytest.mark.skipif(os.name == "nt", reason="Windows reports a folder as unreadable")
def test_file_that_becomes_a_folder_before_the_comparison_is_deleted(source):
    items, _skipped = walk_inventory([source], [])
    previous = {
        item.relpath: FileRecord(path=item.relpath, size=0, mtime_ns=0, mode=item.mode)
        for item in items
    }
    (source / "temp.txt").unlink()
    (source / "temp.txt").mkdir()
    diff = diff_against_parent(items, previous)
    assert [record.path for record in diff.deleted] == ["extra/data/temp.txt"]
    assert diff.unreadable == diff.kept == []


def test_file_that_comes_back_after_rsync_is_not_listed(source, tmp_path):
    items, _skipped = walk_inventory([source], [])
    snapshot = tmp_path / "snapshot"
    (snapshot / "extra" / "data").mkdir(parents=True)
    (snapshot / "extra" / "data" / "keep.txt").write_text("keep", encoding="utf-8")
    missed = find_missed(items, snapshot, set(source_devices([source]).values()))
    assert [item.relpath for item in missed.gone] == ["extra/data/temp.txt"]
    assert missed.unreadable == []


def test_lost_source_does_not_look_like_deleted_files(backups, source, tmp_path):
    first = backups.run()
    (source / "temp.txt").write_text("second version", encoding="utf-8")
    with pytest.raises(InaccessibleSourceError, match="moved or disconnected during the backup"):
        backups.run(before_copy=lambda: source.rename(tmp_path / "elsewhere"))
    assert [entry.backup_id for entry in backups.destination.list_history()] == [first.backup_id]


def test_problem_with_the_drive_still_stops_the_backup(source, tmp_path, monkeypatch):
    backups = Backups("copy", source, tmp_path, monkeypatch)

    def full_drive(src, dest, **options):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(copy_backend.shutil, "copy2", full_drive)
    with pytest.raises(OSError, match="No space left"):
        backups.run()
    assert backups.destination.list_history() == []


def test_file_that_is_replaced_at_that_moment_is_copied(source, tmp_path, monkeypatch):
    backups = Backups("copy", source, tmp_path, monkeypatch)
    copy2 = shutil.copy2
    missing = [True]

    def copy_during_replacement(src, dest, **options):
        if missing and Path(src).name == "temp.txt":
            missing.clear()
            raise FileNotFoundError(2, "No such file or directory", str(src))
        return copy2(src, dest, **options)

    monkeypatch.setattr(copy_backend.shutil, "copy2", copy_during_replacement)
    assert backups.restored(backups.run()) == {"keep.txt": "keep", "temp.txt": "first"}
