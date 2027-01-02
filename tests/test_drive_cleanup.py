"""Old drive backups are deleted completely, or they are not in the list anymore."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations import local
from operatingsystembackup.destinations.local import DELETING_PREFIX, LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.errors import OSBackupError
from operatingsystembackup.incremental import children_first
from operatingsystembackup.models import BackupRequest, ManifestSummary
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import probe

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows has no such permissions")
normal_user = pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can delete everything"
)
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Drive:
    def __init__(self, tmp_path: Path, monkeypatch, *, rsync: bool) -> None:
        self.source = tmp_path / "data"
        self.source.mkdir()
        self.root = tmp_path / "drive"
        self.root.mkdir()
        self.target = tmp_path / "out"
        self.runs = 0
        self.patch = monkeypatch
        self.destination = LocalDriveDestination(self.root, sources=[self.source])
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: rsync)

    def run(self, *, keep: int = 14, incremental: bool = False):
        self.runs += 1
        request = BackupRequest(
            destination_type="external",
            destination=self.root,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=incremental,
            platform="macos",
        )
        cfg = {"incremental": {"retention_max_backups": keep}}
        self.patch.setattr(backup_engine, "utc_now", lambda: START + timedelta(hours=self.runs))
        return run_backup(request, cfg, adapter=MacOSAdapter())

    def listed(self) -> list[str]:
        return [item.backup_id for item in self.destination.list_history()]

    def stored(self) -> set[str]:
        return {
            path.name
            for path in self.destination.container.iterdir()
            if path.is_dir() and not path.is_symlink()
        }

    def add(self, name: str, text: str = "text", mode: int = 0o644) -> Path:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path


@pytest.fixture(params=["copy", "rsync"])
def drive(request, tmp_path, monkeypatch) -> Drive:
    if request.param == "rsync" and not probe().available:
        pytest.skip("rsync is not available")
    return Drive(tmp_path, monkeypatch, rsync=request.param == "rsync")


@pytest.fixture
def copies(tmp_path, monkeypatch) -> Drive:
    return Drive(tmp_path, monkeypatch, rsync=False)


@pytest.fixture(autouse=True)
def writable_again(tmp_path):
    """Let pytest delete the read-only files and folders of a test."""
    yield
    tmp_path.chmod(0o700)
    for path, folders, files in os.walk(tmp_path):
        for name in (*folders, *files):
            if not (Path(path) / name).is_symlink():
                (Path(path) / name).chmod(0o700)


@pytest.fixture
def warnings(monkeypatch, caplog):
    monkeypatch.setattr(logging.getLogger("operatingsystembackup"), "propagate", True)
    caplog.set_level(logging.WARNING, logger="operatingsystembackup")
    return caplog


def _read_only(path: Path) -> bool:
    return not path.stat().st_mode & stat.S_IWRITE


@posix_only
@pytest.mark.parametrize("mode", [0o555, 0o500, 0o000])
def test_backup_with_a_read_only_folder_is_deleted(drive, mode):
    drive.add("module/inner/file")
    for name in ("module/inner", "module"):
        (drive.source / name).chmod(0o555)
    first = drive.run()
    # A folder that nobody can open is stored by rsync, but without its content.
    (first.destination / "extra" / "data" / "module" / "inner").chmod(mode)
    second = drive.run(keep=1)
    assert drive.listed() == [second.backup_id]
    assert drive.stored() == {second.destination.name}


def test_read_only_files_of_newer_backups_do_not_change(drive):
    # Git makes all of its object files read-only, and Windows does not delete such files.
    drive.add("objects/shared", mode=0o444)
    drive.add("objects/only-old", mode=0o444)
    old = drive.run()
    (drive.source / "objects" / "only-old").chmod(0o644)
    (drive.source / "objects" / "only-old").unlink()
    new = drive.run(incremental=True)
    shared = new.destination / "extra" / "data" / "objects" / "shared"
    assert shared.stat().st_nlink == 2
    drive.destination.delete_backup(old.backup_id)
    assert drive.stored() == {new.destination.name}
    assert shared.stat().st_nlink == 1
    assert _read_only(shared)
    restore(drive.destination, new.backup_id, drive.target)
    restored = drive.target / "extra" / "data" / "objects" / "shared"
    assert restored.read_text(encoding="utf-8") == "text"
    assert _read_only(restored)


def test_deleting_a_read_only_file_keeps_its_hardlink_read_only(tmp_path):
    """Windows needs this function, and it works the same way on other systems."""
    tree, newer = tmp_path / "old", tmp_path / "newer"
    for folder in (tree / "inner", newer / "inner"):
        folder.mkdir(parents=True)
    for name in ("shared", "alone", "writable"):
        (tree / "inner" / name).write_text("text", encoding="utf-8")
    os.link(tree / "inner" / "shared", newer / "inner" / "shared")
    (newer / "inner" / "alone").write_text("other file", encoding="utf-8")
    for name in ("shared", "alone"):
        (tree / "inner" / name).chmod(0o444)
    local._delete_read_only_files(tree, [tmp_path / "missing", newer])
    assert [path.name for path in (tree / "inner").iterdir()] == ["writable"]
    assert _read_only(newer / "inner" / "shared")
    assert not _read_only(newer / "inner" / "alone")


@posix_only
def test_shared_files_keep_their_permissions(drive):
    drive.add("folder/secret", mode=0o400)
    (drive.source / "folder").chmod(0o500)
    old = drive.run()
    new = drive.run(incremental=True)
    drive.destination.delete_backup(old.backup_id)
    shared = new.destination / "extra" / "data" / "folder" / "secret"
    assert stat.S_IMODE(shared.stat().st_mode) == 0o400
    assert drive.stored() == {new.destination.name}


@pytest.mark.skipif(sys.platform != "darwin", reason="access lists of macOS")
def test_folder_with_an_access_list_is_deleted(copies):
    copies.add("Documents/file")
    backup = copies.run()
    folder = backup.destination / "extra" / "data" / "Documents"
    subprocess.run(["/bin/chmod", "+a", "group:everyone deny delete", str(folder)], check=True)
    with pytest.raises(PermissionError):
        shutil.rmtree(folder)
    copies.destination.delete_backup(backup.backup_id)
    assert copies.stored() == set()


def test_interrupted_deletion_is_finished_by_the_next_backup(drive, monkeypatch):
    for number in range(5):
        drive.add(f"file{number}")
    drive.run()

    def interrupt(tree, *args, **options):
        next(path for path in Path(tree).rglob("file*") if path.is_file()).unlink()
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(local.shutil, "rmtree", interrupt)
        with pytest.raises(KeyboardInterrupt):
            drive.run(keep=1)
    (second,) = drive.listed()
    assert len([name for name in drive.stored() if name.startswith(DELETING_PREFIX)]) == 1
    third = drive.run()
    assert drive.listed() == [second, third.backup_id]
    assert len(drive.stored()) == 2


def test_folder_that_cannot_be_deleted_does_not_stop_the_cleanup(copies, monkeypatch, warnings):
    copies.add("file")
    first = copies.run()
    copies.run()
    rmtree = shutil.rmtree

    def refuse(tree, *args, **options):
        if Path(tree).name.endswith(first.backup_id):
            raise PermissionError(13, "Permission denied")
        rmtree(tree, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(local.shutil, "rmtree", refuse)
        third = copies.run(keep=1)
    assert copies.listed() == [third.backup_id]
    assert copies.stored() == {
        third.destination.name,
        DELETING_PREFIX + first.destination.name,
    }
    assert "could not delete an old backup completely" in warnings.text
    copies.run()
    assert DELETING_PREFIX + first.destination.name not in copies.stored()


def test_backup_that_cannot_be_renamed_stays_complete(copies, monkeypatch, warnings):
    copies.add("file")
    first = copies.run()
    second = copies.run()
    rename = os.rename

    def refuse(source, target):
        if Path(source).name.endswith(first.backup_id):
            raise PermissionError(13, "Permission denied")
        rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(local.os, "rename", refuse)
        third = copies.run(keep=1)
    assert copies.listed() == [first.backup_id, third.backup_id]
    assert second.destination.name not in copies.stored()
    assert f"could not delete the old backup {first.backup_id}" in warnings.text
    restore(copies.destination, first.backup_id, copies.target)
    assert (copies.target / "extra" / "data" / "file").is_file()


def test_incremental_backups_are_deleted_before_their_parent(tmp_path, monkeypatch):
    drive = Drive(tmp_path, monkeypatch, rsync=False)
    drive.add("file")
    chain = [drive.run(incremental=number > 0).backup_id for number in range(3)]
    deleted: list[str] = []
    delete = LocalDriveDestination.delete_backup

    def note(self, backup_id):
        deleted.append(backup_id)
        delete(self, backup_id)

    monkeypatch.setattr(LocalDriveDestination, "delete_backup", note)
    drive.run(keep=1)
    assert deleted == chain[::-1]


def test_parent_is_deleted_last_if_the_clock_was_set_back():
    def item(backup_id, timestamp, parent_id):
        kind = "incremental" if parent_id else "full"
        return ManifestSummary(backup_id, timestamp, kind, parent_id, "complete", "external", "/x")

    chain = [item("full", "03", None), item("first", "01", "full"), item("second", "02", "first")]
    assert [entry.backup_id for entry in children_first(chain)] == ["second", "first", "full"]
    unusual = [item("a", "01", "b"), item("b", "02", "a")]
    assert len(children_first(unusual)) == 2


def test_leftovers_are_deleted_before_the_free_space_is_checked(copies, monkeypatch):
    copies.add("file")
    copies.run()
    leftover = copies.destination.container / f"{DELETING_PREFIX}old"
    (leftover / "folder").mkdir(parents=True)
    monkeypatch.setattr(
        backup_engine, "free_bytes", lambda path: 0 if leftover.exists() else 10**12
    )
    copies.run()
    assert not leftover.exists()
    assert len(copies.listed()) == 2


@normal_user
def test_unfinished_backup_with_a_read_only_folder_is_deleted(copies, monkeypatch):
    def fail(items, staging, **options):
        (staging / "folder" / "inner").mkdir(parents=True)
        (staging / "folder").chmod(0o555)
        raise OSError(28, "No space left on device")

    copies.add("file")
    monkeypatch.setattr(backup_engine, "copy_materialize", fail)
    with pytest.raises(OSError, match="No space left"):
        copies.run()
    assert copies.stored() == set()


def test_missing_files_of_a_backup_are_reported(drive):
    """An older version deleted a part of the backup, and it is still in the list."""
    for name in ("one", "two", "three"):
        drive.add(name)
    drive.add("caf\u00e9")
    drive.run()
    backup = drive.run(incremental=True)
    data = backup.destination / "extra" / "data"
    (data / "one").unlink()
    with pytest.raises(OSBackupError, match=r"not complete\. 1 file\(s\).*extra/data/one") as caught:
        restore(drive.destination, backup.backup_id, drive.target)
    assert "Everything else was restored" in str(caught.value)
    assert {path.name for path in (drive.target / "extra" / "data").iterdir()} >= {"two", "three"}
    with pytest.raises(OSBackupError, match="not complete"):
        restore(drive.destination, backup.backup_id, drive.target, dry_run=True)
    (data / "one").write_text("text", encoding="utf-8")
    # A drive of macOS stores an accent as its own character.
    (data / "caf\u00e9").rename(data / "cafe\u0301")
    restore(drive.destination, backup.backup_id, drive.target)


@pytest.mark.skipif(sys.platform in {"win32", "darwin"}, reason="needs a Linux file system")
def test_two_names_that_look_the_same_are_two_files(copies):
    names = ("caf\u00e9", "cafe\u0301")
    for name in names:
        copies.add(name, name)
    backup = copies.run()
    data = backup.destination / "extra" / "data"
    restore(copies.destination, backup.backup_id, copies.target)
    for name in names:
        content = (data / name).read_bytes()
        (data / name).unlink()
        with pytest.raises(OSBackupError, match=r"1 file\(s\)"):
            restore(copies.destination, backup.backup_id, copies.target)
        (data / name).write_bytes(content)


def test_incomplete_folder_of_an_older_version_is_mentioned(copies):
    copies.add("file")
    backup = copies.run()
    assert not any("not complete" in text for text in copies.destination.validate().warnings)
    (backup.destination / "manifest.json").unlink()
    (copies.destination.container / "my-own-folder").mkdir()
    (text,) = [text for text in copies.destination.validate().warnings if "not complete" in text]
    assert backup.destination.name in text
    assert "my-own-folder" not in text
    copies.run(keep=1)
    assert backup.destination.is_dir()


def test_old_zip_backups_are_still_deleted(tmp_path, monkeypatch):
    drive = Drive(tmp_path, monkeypatch, rsync=False)
    drive.add("file")
    request = BackupRequest(
        destination_type="zip-home",
        destination=None,
        sources=[drive.source],
        excludes=[],
        yes=True,
        incremental=False,
        zip_dir=drive.root,
        platform="macos",
    )
    for _number in range(3):
        result = run_backup(
            request, {"incremental": {"retention_max_backups": 1}}, adapter=MacOSAdapter()
        )
    history = ZipHomeDestination(drive.root, sources=[drive.source]).list_history()
    assert [item.backup_id for item in history] == [result.backup_id]
