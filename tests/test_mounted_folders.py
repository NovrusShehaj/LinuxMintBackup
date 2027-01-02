"""Folders inside a source where another drive or a network share is mounted."""

from __future__ import annotations

from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, sources
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.incremental import load_parent_chain, reconstruct_inventory
from operatingsystembackup.models import BackupRequest, MissedFiles
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.rsync_backend import probe
from operatingsystembackup.sources import walk_inventory

WARNING = "on another drive or file system"


@pytest.fixture
def source(tmp_path) -> Path:
    """A source with a folder ``usb``. The tests treat it as a mounted drive."""
    source = tmp_path / "data"
    (source / "usb" / "folder").mkdir(parents=True)
    for name in ("file.txt", "usb/one.txt", "usb/folder/two.txt"):
        (source / name).write_text(name, encoding="utf-8")
    return source


@pytest.fixture
def mount(monkeypatch):
    def is_usb(folder: Path, device: int) -> bool:
        return folder.name == "usb"

    monkeypatch.setattr(sources, "_is_mounted", is_usb)


@pytest.fixture
def backup(tmp_path, monkeypatch):
    drive = tmp_path / "drive"
    drive.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))

    def run(*paths: Path, **options):
        request = BackupRequest(
            destination_type="external",
            destination=drive,
            sources=list(paths),
            excludes=options.pop("excludes", []),
            yes=True,
            incremental=True,
            platform="macos",
            **options,
        )
        result = run_backup(request, {}, adapter=MacOSAdapter())
        if result.dry_run:
            return result, set()
        destination = LocalDriveDestination(drive, sources=list(paths))
        chain = load_parent_chain(result.backup_id, destination.open_manifest)
        return result, set(reconstruct_inventory(chain))

    return run


@pytest.fixture
def rsync(monkeypatch):
    """Use rsync, and let it skip what is below ``usb`` like a mounted drive."""
    if not (probe().available and probe().one_file_system):
        pytest.skip("rsync is not available")
    sync_sources = backup_engine.sync_sources

    def sync_without_mount(paths, snapshot, excludes, **options):
        return sync_sources(paths, snapshot, [*excludes, "/usb/*"], **options)

    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: True)
    monkeypatch.setattr(backup_engine, "sync_sources", sync_without_mount)


def _mount_warnings(result) -> list[str]:
    return [warning for warning in result.warnings if WARNING in warning]


def test_inventory_does_not_enter_a_mounted_folder(source, mount):
    mounted: list[Path] = []
    items, _skipped = walk_inventory([source], [], mounted=mounted)
    assert [item.relpath for item in items] == ["extra/data/file.txt"]
    assert [folder.name for folder in mounted] == ["usb"]


def test_inventory_enters_it_for_other_destinations(source, mount):
    items, _skipped = walk_inventory([source], [])
    assert len(items) == 3


def test_excluded_mount_is_not_reported(source, mount):
    mounted: list[Path] = []
    walk_inventory([source], ["usb"], mounted=mounted)
    assert mounted == []


@pytest.mark.skipif(not Path("/proc/self").exists(), reason="needs a mounted /proc")
def test_real_mount_is_recognized(tmp_path):
    root_device = Path("/").stat().st_dev
    assert sources._is_mounted(Path("/proc"), root_device)
    assert not sources._is_mounted(tmp_path, tmp_path.stat().st_dev)
    assert not sources._is_mounted(tmp_path / "missing", root_device)


def test_rsync_backup_warns_and_does_not_list_the_files(source, mount, rsync, backup):
    for _ in range(2):
        result, listed = backup(source)
        assert listed == {"extra/data/file.txt"}
        (warning,) = _mount_warnings(result)
        assert str(source / "usb") in warning
        assert result.counts["skipped"] == 1


def test_dry_run_shows_the_warning(source, mount, rsync, backup):
    result, _listed = backup(source, dry_run=True)
    assert len(_mount_warnings(result)) == 1


def test_mounted_folder_as_its_own_source(source, mount, rsync, backup):
    result, listed = backup(source, source / "usb")
    assert _mount_warnings(result) == []
    assert listed == {
        "extra/data/file.txt",
        "extra/usb/one.txt",
        "extra/usb/folder/two.txt",
    }
    assert result.counts["added"] == 3


def test_wrong_list_of_an_old_backup_is_corrected(source, mount, rsync, backup, monkeypatch):
    with monkeypatch.context() as patch:
        # Before the fix, the files were listed although rsync did not store them.
        patch.setattr(sources, "_is_mounted", lambda folder, device: False)
        patch.setattr(backup_engine, "find_missed", lambda items, snapshot: MissedFiles())
        _result, listed = backup(source)
        assert len(listed) == 3
    result, listed = backup(source)
    assert result.kind == "incremental"
    assert result.counts["deleted"] == 2
    assert listed == {"extra/data/file.txt"}


def test_copy_backup_includes_the_mounted_folder(source, mount, backup, monkeypatch):
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: False)
    result, listed = backup(source)
    assert _mount_warnings(result) == []
    assert len(listed) == 3
