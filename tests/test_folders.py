"""Backups keep folders, with their permissions and dates, even if they are empty."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import zipfile
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine
from operatingsystembackup import restore as restore_module
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import INNER_FOLDERS, ZipHomeDestination
from operatingsystembackup.errors import ArchiveError
from operatingsystembackup.models import BackupRequest, FolderRecord
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore, restored_permissions
from operatingsystembackup.rsync_backend import probe

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows has no such permissions")
STAMP = 1_600_000_000


class Backups:
    def __init__(self, kind: str, tmp_path: Path, monkeypatch) -> None:
        self.kind = kind
        self.source = tmp_path / "data"
        self.source.mkdir()
        self.target = tmp_path / "out"
        self.drive = tmp_path / "drive"
        self.drive.mkdir()
        self.type = {"zip": "zip-home", "cloud": "cloud"}.get(kind, "external")
        self.cloud = MemoryCloudProvider()
        if kind == "zip":
            self.destination = ZipHomeDestination(self.drive, sources=[self.source])
        elif kind == "cloud":
            self.destination = CloudDestination(self.cloud, sources=[self.source])
        else:
            self.destination = LocalDriveDestination(self.drive, sources=[self.source])
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: kind == "rsync")

    def add(self, name: str, mode: int = 0o755, *, file: bool = True) -> Path:
        folder = self.source / name
        folder.mkdir(parents=True)
        if file:
            (folder / "file").write_text(name, encoding="utf-8")
        os.utime(folder, (STAMP, STAMP))
        folder.chmod(mode)
        return folder

    def run(self):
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

    def restore(self, result) -> Path:
        restore(self.destination, result.backup_id, self.target)
        return self.target / "extra" / "data"


@pytest.fixture(params=["zip", "cloud", "copy", "rsync"])
def backups(request, tmp_path, monkeypatch) -> Backups:
    if request.param == "rsync" and not probe().available:
        pytest.skip("rsync is not available")
    return Backups(request.param, tmp_path, monkeypatch)


@pytest.fixture
def zips(tmp_path, monkeypatch) -> Backups:
    return Backups("zip", tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def writable_again(tmp_path):
    """Let pytest delete the read-only folders of a test."""
    yield
    for path, folders, _files in os.walk(tmp_path):
        for name in folders:
            if not (Path(path) / name).is_symlink():
                (Path(path) / name).chmod(0o700)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix_only
def test_permissions_of_folders_are_restored(backups):
    modes = {"private": 0o700, "group": 0o750, "normal": 0o755, "sticky": 0o1777}
    for name, mode in modes.items():
        backups.add(name, mode)
    restored = backups.restore(backups.run())
    assert {name: _mode(restored / name) for name in modes} == modes


def test_dates_of_folders_are_restored(backups):
    backups.add("folder")
    backups.add("folder/inner")
    os.utime(backups.source / "folder", (STAMP + 9, STAMP + 9))
    restored = backups.restore(backups.run())
    assert int((restored / "folder").stat().st_mtime) == STAMP + 9
    assert int((restored / "folder" / "inner").stat().st_mtime) == STAMP


def test_empty_folders_are_restored(backups):
    # Git, for example, does not recognize a repository without its empty folders.
    backups.add("repository/refs/heads", file=False)
    backups.add("other")
    restored = backups.restore(backups.run())
    assert (restored / "repository" / "refs" / "heads").is_dir()


@posix_only
def test_change_of_only_a_folder_is_recorded(backups):
    folder = backups.add("folder", 0o755)
    backups.run()
    folder.chmod(0o700)
    assert _mode(backups.restore(backups.run()) / "folder") == 0o700


def test_folder_that_was_deleted_later_is_not_restored(backups):
    backups.add("deleted/inner")
    backups.add("kept")
    first = backups.run()
    shutil.rmtree(backups.source / "deleted")
    second = backups.run()
    own = backups.target / "extra" / "data" / "my-empty-folder"
    own.mkdir(parents=True)
    restored = backups.restore(second)
    assert {path.name for path in restored.iterdir()} == {"kept", "my-empty-folder"}
    shutil.rmtree(backups.target)
    assert (backups.restore(first) / "deleted" / "inner" / "file").is_file()


@posix_only
def test_restoring_twice_into_a_read_only_folder(zips):
    zips.add("folder", 0o555)
    result = zips.run()
    restored = zips.restore(result)
    assert _mode(restored / "folder") == 0o555
    (restored / "folder").chmod(0o700)
    (restored / "folder" / "file").unlink()
    (restored / "folder").chmod(0o555)
    assert (zips.restore(result) / "folder" / "file").is_file()
    assert _mode(restored / "folder") == 0o555


def test_folder_that_was_a_file_in_between(backups):
    folder = backups.add("name")
    backups.run()
    shutil.rmtree(folder)
    folder.write_text("file", encoding="utf-8")
    second = backups.run()
    folder.unlink()
    backups.add("name")
    restored = backups.restore(backups.run())
    assert (restored / "name" / "file").is_file()
    shutil.rmtree(backups.target)
    assert (backups.restore(second) / "name").read_text(encoding="utf-8") == "file"


@posix_only
def test_read_only_empty_folder_is_replaced_by_a_file(zips):
    zips.add("name/inner", 0o555, file=False)
    (zips.source / "name").chmod(0o555)
    first = zips.run()
    (zips.source / "name").chmod(0o755)
    shutil.rmtree(zips.source / "name")
    (zips.source / "name").write_text("file", encoding="utf-8")
    second = zips.run()
    zips.restore(first)
    assert (zips.restore(second) / "name").read_text(encoding="utf-8") == "file"


@posix_only
def test_folder_of_another_user_is_used_as_it_is(zips, monkeypatch):
    zips.add("folder")
    result = zips.run()
    folder = zips.restore(result) / "folder"
    folder.chmod(0o555)
    chmod = Path.chmod

    def refuse(path, mode, **options):
        if path.name == "folder":
            raise PermissionError(1, "Operation not permitted")
        chmod(path, mode, **options)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "chmod", refuse)
        # The folder is read-only, but the file in it can still be written.
        zips.restore(result)
    assert (folder / "file").read_text(encoding="utf-8") == "folder"


@posix_only
def test_folders_are_private_while_they_are_restored(zips, monkeypatch):
    zips.add("folder", 0o755)
    result = zips.run()
    seen: list[int] = []
    copy = shutil.copyfileobj

    def look(src, out, *args):
        seen.append(_mode(Path(out.name).parent))
        copy(src, out, *args)

    monkeypatch.setattr(restore_module.shutil, "copyfileobj", look)
    assert _mode(zips.restore(result) / "folder") == 0o755
    assert set(seen) == {0o700}


@posix_only
def test_old_backup_without_a_folder_list(zips, monkeypatch):
    zips.add("folder", 0o700)
    zips.add("empty", file=False)
    monkeypatch.setattr(backup_engine, "walk_inventory", _without_folders)
    result = zips.run()
    umask = os.umask(0o022)
    try:
        restored = zips.restore(result)
    finally:
        os.umask(umask)
    assert _mode(restored / "folder") == 0o755
    assert not (restored / "empty").exists()


def _without_folders(*args, folders, **options):
    from operatingsystembackup.sources import walk_inventory

    return walk_inventory(*args, **options)


def test_file_in_the_way_of_a_folder_is_only_a_warning(zips, monkeypatch, caplog):
    monkeypatch.setattr(logging.getLogger("operatingsystembackup"), "propagate", True)
    zips.add("empty", file=False)
    zips.add("folder")
    result = zips.run()
    (zips.target / "extra" / "data").mkdir(parents=True)
    (zips.target / "extra" / "data" / "empty").write_text("mine", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="operatingsystembackup"):
        restored = zips.restore(result)
    assert (restored / "empty").read_text(encoding="utf-8") == "mine"
    assert (restored / "folder" / "file").is_file()
    assert "1 file(s) or folder(s): extra/data/empty" in caplog.text


@pytest.mark.parametrize("line", ['{"path":"../up","mode":16877,"mtime_ns":0}', "{broken"])
def test_bad_folder_list_is_rejected(zips, tmp_path, line):
    zips.add("folder")
    result = zips.run()
    with zipfile.ZipFile(result.destination) as archive:
        content = {name: archive.read(name) for name in archive.namelist()}
    content[INNER_FOLDERS] = line.encode()
    with zipfile.ZipFile(result.destination, "w") as archive:
        for name, data in content.items():
            archive.writestr(name, data)
    with pytest.raises(ArchiveError):
        zips.restore(result)
    assert not (tmp_path / "up").exists()


@posix_only
def test_owner_keeps_access_to_a_copy_backup(tmp_path, monkeypatch):
    backups = Backups("copy", tmp_path, monkeypatch)
    backups.add("folder", 0o555)
    result = backups.run()
    assert _mode(result.destination / "extra" / "data" / "folder") == 0o755
    backups.destination.delete_backup(result.backup_id)
    assert not result.destination.exists()


def test_permissions_of_a_folder():
    folder = stat.S_IFDIR
    assert restored_permissions([folder | 0o2750], umask=0o022) == 0o750
    assert restored_permissions([folder | 0o000], umask=0o022) == 0o500
    assert restored_permissions([folder | 0o777], umask=0o022, from_windows=True) == 0o755


def test_folder_record_in_json():
    record = FolderRecord(path="home/a", mode=0o40700, mtime_ns=5)
    assert FolderRecord.from_json(record.to_json()) == record
