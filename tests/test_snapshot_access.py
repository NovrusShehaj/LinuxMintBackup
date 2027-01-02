"""Snapshots must stay readable, and links that cannot be read must not stop a backup."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, copy_backend, incremental
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.copy_backend import keep_previous
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import split_packable
from operatingsystembackup.fsutil import allow_reading_all, resolve_path
from operatingsystembackup.incremental import load_parent_chain, reconstruct_inventory
from operatingsystembackup.models import BackupRequest, FileRecord
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import probe, sync_sources
from operatingsystembackup.sources import archive_relpath, walk_inventory

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX permissions and links")
normal_user_only = pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
)
needs_rsync = pytest.mark.skipif(
    os.name == "nt" or not probe().available, reason="needs rsync"
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _open_everything(root: Path) -> None:
    for folder, folders, files in os.walk(root):
        for name in [*folders, *files]:
            path = Path(folder, name)
            if not path.is_symlink():
                path.chmod(0o700)


@pytest.fixture
def cleanup(tmp_path):
    """Let pytest delete the files and folders without permissions."""
    yield
    _open_everything(tmp_path)


class _Drive:
    def __init__(self, tmp_path: Path, monkeypatch, *, use_rsync: bool) -> None:
        self.tmp_path = tmp_path
        self.source = tmp_path / "source"
        (self.source / "folder" / "inner").mkdir(parents=True)
        for name in ("a", "folder/b", "folder/inner/c"):
            (self.source / name).write_text(name, encoding="utf-8")
        self.directory = tmp_path / "drive"
        self.directory.mkdir()
        self.destination = LocalDriveDestination(self.directory, sources=[self.source])
        self.monkeypatch = monkeypatch
        self.use_rsync = use_rsync
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: use_rsync)
        self.files = self.restored(self.run())

    def run(self, during=lambda: None):
        """Make a backup, and call ``during`` after the files were listed."""
        compare = backup_engine.diff_against_parent

        def compare_and_change(*args, **options):
            diff = compare(*args, **options)
            during()
            return diff

        request = BackupRequest(
            destination_type="external",
            destination=self.directory,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=True,
            platform="macos",
        )
        with self.monkeypatch.context() as patch:
            patch.setattr(backup_engine, "diff_against_parent", compare_and_change)
            return run_backup(request, {}, adapter=MacOSAdapter())

    def stored(self, result, name: str) -> Path:
        return self.destination.locate(result.backup_id) / "extra" / "source" / name

    def listed(self, result) -> set[str]:
        chain = load_parent_chain(result.backup_id, self.destination.open_manifest)
        return {path.removeprefix("extra/source/") for path in reconstruct_inventory(chain)}

    def restored(self, result) -> dict[str, str]:
        target = self.tmp_path / f"restored-{result.backup_id}"
        restore(self.destination, result.backup_id, target)
        _open_everything(target)
        root = target / "extra" / "source"
        return {
            path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in root.rglob("*")
            if path.is_file()
        }


@pytest.fixture(params=["copy", pytest.param("rsync", marks=needs_rsync)])
def drive(request, tmp_path, monkeypatch, cleanup) -> _Drive:
    return _Drive(tmp_path, monkeypatch, use_rsync=request.param == "rsync")


@normal_user_only
@pytest.mark.parametrize("moment", ["before", "during"])
@pytest.mark.parametrize("name", ["a", "folder", "folder/b"])
@pytest.mark.parametrize("mode", [0o000, 0o200, 0o300, 0o400])
def test_everything_can_be_restored_without_permission(drive, name, mode, moment):
    path = drive.source / name
    if moment == "before":
        path.chmod(mode)
        results = [drive.run()]
    else:
        results = [drive.run(during=lambda: path.chmod(mode))]
    results.append(drive.run())

    for result in results:
        assert result.counts["deleted"] == 0
        assert drive.listed(result) == set(drive.files)
        assert drive.restored(result) == drive.files


@normal_user_only
def test_unreadable_file_does_not_use_more_space_in_each_backup(drive):
    (drive.source / "a").chmod(0)
    first, second = drive.run(), drive.run()

    assert os.path.samefile(drive.stored(first, "a"), drive.stored(second, "a"))


@posix_only
def test_last_version_is_linked_if_a_file_cannot_be_compared(drive, monkeypatch):
    # This also works for root, who can read a file without permissions.
    unreadable = drive.source / "folder" / "b"
    unreadable.chmod(0o640)
    hash_file = incremental.hash_file

    def refuse(path: Path) -> str:
        if path == unreadable:
            raise PermissionError(13, "Permission denied", str(path))
        return hash_file(path)

    monkeypatch.setattr(incremental, "hash_file", refuse)
    unreadable.write_text("new", encoding="utf-8")
    first, second = drive.run(), drive.run()

    assert any(str(unreadable) in warning for warning in first.warnings)
    assert os.path.samefile(drive.stored(first, "folder/b"), drive.stored(second, "folder/b"))
    assert drive.restored(second) == drive.files


@needs_rsync
def test_last_version_is_kept_if_a_file_comes_back_after_rsync(tmp_path, monkeypatch):
    drive = _Drive(tmp_path, monkeypatch, use_rsync=True)
    (drive.source / "a").write_text("new version", encoding="utf-8")

    def sync_without_file(*args, **options):
        (drive.source / "a").rename(tmp_path / "moved")
        sync_sources(*args, **options)
        (tmp_path / "moved").rename(drive.source / "a")

    with monkeypatch.context() as patch:
        patch.setattr(backup_engine, "sync_sources", sync_without_file)
        result = drive.run()

    assert result.counts["deleted"] == 0
    assert any(str(drive.source / "a") in warning for warning in result.warnings)
    assert drive.restored(result) == drive.files
    assert drive.restored(drive.run()) == {**drive.files, "a": "new version"}


@normal_user_only
def test_unreadable_file_in_a_read_only_folder(drive):
    folder = drive.source / "folder"
    (folder / "b").chmod(0)
    os.utime(folder, (1_500_000_000, 1_500_000_000))
    folder.chmod(0o500)
    result = drive.run()

    stored = drive.stored(result, "folder")
    assert stored.stat().st_mtime == 1_500_000_000
    # Without rsync, the owner can always change the folders of a backup.
    assert _mode(stored) == (0o500 if drive.use_rsync else 0o700)
    assert drive.restored(result) == drive.files


@normal_user_only
def test_backup_of_an_older_version_without_permission(drive):
    """Older versions also stored the missing permissions of a file."""
    first = drive.destination.list_history()[-1].backup_id
    old = drive.destination.locate(first) / "extra" / "source" / "a"
    old.chmod(0)
    assert _mode(drive.stored(drive.run(), "a")) & 0o400
    old.chmod(0)
    (drive.source / "a").chmod(0)
    result = drive.run()

    assert drive.restored(result) == drive.files
    old.chmod(0)
    target = drive.tmp_path / "old"
    restore(drive.destination, first, target)
    assert (target / "extra" / "source" / "a").read_text(encoding="utf-8") == "a"


@normal_user_only
def test_file_that_loses_its_permissions_while_it_is_copied(tmp_path, monkeypatch, cleanup):
    drive = _Drive(tmp_path, monkeypatch, use_rsync=False)
    (drive.source / "a").write_text("new version", encoding="utf-8")
    copy2 = shutil.copy2

    def copy_and_lose(source, target, **options):
        copy2(source, target, **options)
        Path(target).chmod(0)

    with monkeypatch.context() as patch:
        patch.setattr(copy_backend.shutil, "copy2", copy_and_lose)
        result = drive.run()

    assert _mode(drive.stored(result, "a")) & 0o400  # a restore would also add it
    assert drive.restored(result) == {**drive.files, "a": "new version"}


@needs_rsync
def test_rsync_can_leave_out_a_source_that_is_a_file(tmp_path):
    source, snapshot = tmp_path / "file", tmp_path / "snapshot"
    source.write_text("x", encoding="utf-8")
    sync_sources([source], snapshot, [], excluded=[source], home=tmp_path / "home")
    assert [path for path in snapshot.rglob("*") if path.is_file()] == []

    sync_sources([source], snapshot, [], home=tmp_path / "home")
    assert [path.name for path in snapshot.rglob("*") if path.is_file()] == ["file"]


@normal_user_only
def test_allow_reading_only_adds_what_is_missing(tmp_path, cleanup):
    outside = tmp_path / "outside"
    outside.write_text("x", encoding="utf-8")
    outside.chmod(0)
    root = tmp_path / "root"
    (root / "closed" / "inner").mkdir(parents=True)
    modes = {"closed/inner/file": 0o040, "closed/inner": 0o000, "normal": 0o640, "closed": 0o070}
    for name in ("closed/inner/file", "normal"):
        (root / name).write_text("x", encoding="utf-8")
    (root / "link").symlink_to(outside)
    for name, mode in modes.items():
        (root / name).chmod(mode)

    allow_reading_all(root)

    assert _mode(root / "closed") == 0o570
    assert _mode(root / "closed" / "inner") == 0o500
    assert _mode(root / "closed" / "inner" / "file") == 0o440
    assert _mode(root / "normal") == 0o640
    assert _mode(outside) == 0


@posix_only
def test_earlier_version_is_never_stored_behind_a_link(tmp_path):
    parent, snapshot, other = (tmp_path / name for name in ("parent", "snapshot", "other"))
    (parent / "folder").mkdir(parents=True)
    (parent / "folder" / "file").write_text("x", encoding="utf-8")
    snapshot.mkdir()
    other.mkdir()
    (snapshot / "folder").symlink_to(other)
    found = (parent / "folder" / "file").stat()
    record = FileRecord("folder/file", found.st_size, found.st_mtime_ns, found.st_mode)

    assert keep_previous([record], snapshot, parent) == [record]
    assert list(other.iterdir()) == []


@pytest.fixture
def linked(tmp_path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("x", encoding="utf-8")
    (source / "link").symlink_to("file")
    return source


def _fail_to_read(monkeypatch, link: Path, error: type[OSError], *, times: int) -> None:
    """Let ``os.readlink`` fail, as if another program had just replaced ``link``."""
    readlink = os.readlink
    left = [times]

    def fail(path, *args, **options):
        if os.fspath(path) == os.fspath(link) and left[0]:
            left[0] -= 1
            raise error(2, "cannot read the link", os.fspath(path))
        return readlink(path, *args, **options)

    monkeypatch.setattr(os, "readlink", fail)


@posix_only
@pytest.mark.parametrize("times", [1, 1000])
@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError, OSError])
def test_link_that_cannot_be_read(linked, monkeypatch, error, times):
    _fail_to_read(monkeypatch, linked / "link", error, times=times)
    items, skipped = walk_inventory([linked], ["/somewhere/else"], home=linked.parent)
    packable, left_out = split_packable(items)

    assert [item.abs_path.name for item in packable] == ["file", "link"]
    assert (skipped, left_out) == (0, [])


@posix_only
def test_link_that_was_replaced_is_read_again(linked, monkeypatch):
    _fail_to_read(monkeypatch, linked / "link", FileNotFoundError, times=1)
    # Python 3.13 and later ignore the error themselves, and return the link.
    expected = "file" if sys.version_info < (3, 13) else "link"

    assert resolve_path(linked / "link") == linked / expected


@posix_only
def test_path_behind_a_link_that_cannot_be_read(linked, monkeypatch):
    (linked / "folder").symlink_to(linked)
    _fail_to_read(monkeypatch, linked / "folder", PermissionError, times=1000)

    assert resolve_path(linked / "folder" / "a" / "b") == linked / "folder" / "a" / "b"
    path = archive_relpath(linked, linked / "folder" / "file", "home", home=linked)
    assert path == "home/folder/file"


@posix_only
def test_missing_current_folder_is_still_an_error(tmp_path, monkeypatch):
    folder = tmp_path / "gone"
    folder.mkdir()
    monkeypatch.chdir(folder)
    folder.rmdir()

    with pytest.raises(FileNotFoundError):
        resolve_path("file")
