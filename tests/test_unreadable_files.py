"""Files that cannot be read must not stop a backup, and must not count as deleted."""

from __future__ import annotations

import os
import shutil
import socket
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, incremental
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.incremental import diff_against_parent
from operatingsystembackup.models import BackupRequest, FileRecord
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import probe
from operatingsystembackup.sources import walk_inventory

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX special files")
normal_user_only = pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
)


class _Backups:
    def __init__(self, backend: str, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.source = tmp_path / "source"
        self.source.mkdir()
        self.directory = tmp_path / "backups"
        self.directory.mkdir()
        self.provider = MemoryCloudProvider()
        self.kind = backend if backend in {"zip-home", "cloud"} else "external"
        if self.kind == "cloud":
            self.destination = CloudDestination(self.provider, sources=[self.source])
        elif self.kind == "zip-home":
            self.destination = ZipHomeDestination(self.directory, sources=[self.source])
        else:
            self.destination = LocalDriveDestination(self.directory, sources=[self.source])

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def run(self, **options):
        request = BackupRequest(
            destination_type=self.kind,
            destination=self.directory if self.kind == "external" else None,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=True,
            zip_dir=self.directory if self.kind == "zip-home" else None,
            platform="macos",
            **options,
        )
        return run_backup(
            request, {}, adapter=MacOSAdapter(), cloud_provider=self.provider
        )

    def restored(self, result) -> dict[str, str]:
        target = self.tmp_path / f"restored-{result.backup_id}"
        restore(self.destination, result.backup_id, target)
        root = target / "extra" / "source"
        return {
            path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in root.rglob("*")
            if path.is_file()
        }


@pytest.fixture(params=["zip-home", "cloud", "copy"])
def backups(request, tmp_path, monkeypatch) -> _Backups:
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: False)
    return _Backups(request.param, tmp_path)


class _Simulated:
    """Refuse access inside Python, so that the tests also work for root and on Windows."""

    def __init__(self, monkeypatch) -> None:
        self.paths: set[str] = set()
        hash_file, scandir = incremental.hash_file, os.scandir
        monkeypatch.setattr(incremental, "hash_file", self._guard(hash_file))
        monkeypatch.setattr(os, "scandir", self._guard(scandir))

    def _guard(self, function):
        def guarded(path="."):
            # shutil.rmtree calls os.scandir with a file descriptor.
            if not isinstance(path, int) and os.fspath(path) in self.paths:
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return function(path)

        return guarded

    def deny(self, path: Path) -> None:
        self.paths.add(os.fspath(path))

    def allow(self, path: Path) -> None:
        self.paths.discard(os.fspath(path))


class _Chmod:
    """Really take the permissions away."""

    def __init__(self) -> None:
        self.modes: dict[Path, int] = {}

    def deny(self, path: Path) -> None:
        self.modes[path] = path.stat().st_mode
        path.chmod(0)

    def allow(self, path: Path) -> None:
        path.chmod(self.modes.pop(path))


@pytest.fixture(
    params=["simulated", pytest.param("chmod", marks=normal_user_only)]
)
def access(request, monkeypatch):
    if request.param == "simulated":
        yield _Simulated(monkeypatch)
        return
    access = _Chmod()
    yield access
    for path in list(access.modes):
        access.allow(path)


def _unreadable_warnings(result) -> list[str]:
    return [warning for warning in result.warnings if "could not read" in warning]


def test_unreadable_file_and_folder_are_skipped(backups, access):
    backups.write({"file.txt": "content", "secret.txt": "x", "private/inside.txt": "y"})
    secret, private = backups.source / "secret.txt", backups.source / "private"
    access.deny(secret)
    access.deny(private)
    result = backups.run()
    (warning,) = _unreadable_warnings(result)
    assert "could not read 2 " in warning
    assert str(secret) in warning
    assert str(private) in warning
    assert result.counts["added"] == 1
    assert result.counts["skipped"] == 2
    manifest = backups.destination.open_manifest(result.backup_id)
    assert [record.path for record in manifest.files] == ["extra/source/file.txt"]
    assert backups.restored(result) == {"file.txt": "content"}


def test_dry_run_warns_about_an_unreadable_file(backups, access):
    backups.write({"file.txt": "content", "secret.txt": "x"})
    access.deny(backups.source / "secret.txt")
    result = backups.run(dry_run=True)
    assert len(_unreadable_warnings(result)) == 1
    assert result.counts["added"] == 1


def test_last_readable_version_is_kept(backups, access):
    first = {"file.txt": "1", "secret.txt": "1", "private/a/inside.txt": "1", "gone.txt": "1"}
    backups.write(first)
    assert backups.restored(backups.run()) == first

    secret, private = backups.source / "secret.txt", backups.source / "private"
    newer = {"file.txt": "22", "secret.txt": "22", "private/a/inside.txt": "22"}
    backups.write(newer)
    (backups.source / "gone.txt").unlink()
    access.deny(secret)
    access.deny(private)
    kept = {"file.txt": "22", "secret.txt": "1", "private/a/inside.txt": "1"}
    for _ in range(2):
        result = backups.run()
        assert result.kind == "incremental"
        assert len(_unreadable_warnings(result)) == 1
        assert backups.restored(result) == kept

    access.allow(secret)
    access.allow(private)
    result = backups.run()
    assert not _unreadable_warnings(result)
    assert backups.restored(result) == newer

    shutil.rmtree(private)
    secret.unlink()
    assert backups.restored(backups.run()) == {"file.txt": "22"}


@normal_user_only
def test_link_to_an_unreadable_file(backups, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    outside.chmod(0)
    backups.write({"file.txt": "content"})
    (backups.source / "link.txt").symlink_to(outside)
    result = backups.run()
    stores_content = backups.kind != "external"
    assert len(_unreadable_warnings(result)) == stores_content
    outside.chmod(0o600)
    expected = {"file.txt": "content"}
    if not stores_content:
        expected["link.txt"] = "outside"
    assert backups.restored(result) == expected


@normal_user_only
def test_link_into_a_folder_that_becomes_unreadable(backups, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("old.txt", "new.txt"):
        (outside / name).write_text(name, encoding="utf-8")
    backups.write({"file.txt": "content"})
    (backups.source / "old-link.txt").symlink_to(outside / "old.txt")
    backups.run()
    (backups.source / "new-link.txt").symlink_to(outside / "new.txt")
    outside.chmod(0)
    try:
        result = backups.run()
    finally:
        outside.chmod(0o700)
    expected = {"file.txt": "content", "old-link.txt": "old.txt"}
    if backups.kind == "external":
        expected["new-link.txt"] = "new.txt"
    else:
        (warning,) = _unreadable_warnings(result)
        assert "new-link.txt" in warning
    assert result.counts["deleted"] == 0
    assert backups.restored(result) == expected


@normal_user_only
def test_rsync_backup_reports_unreadable_files(tmp_path, monkeypatch):
    if not probe().available:
        pytest.skip("rsync is not available")
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: True)
    backups = _Backups("rsync", tmp_path)
    backups.write({"file.txt": "1", "secret.txt": "1"})
    backups.run()
    backups.write({"file.txt": "22", "secret.txt": "22"})
    (backups.source / "secret.txt").chmod(0)
    result = backups.run()
    assert len(_unreadable_warnings(result)) == 1
    assert backups.restored(result) == {"file.txt": "22", "secret.txt": "1"}


@posix_only
@pytest.mark.parametrize("use_rsync", [False, True])
def test_drive_backup_never_opens_a_pipe_or_socket(tmp_path, monkeypatch, use_rsync):
    if use_rsync and not probe().available:
        pytest.skip("rsync is not available")
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: use_rsync)
    backups = _Backups("drive", tmp_path)
    backups.write({"file.txt": "content"})
    os.mkfifo(backups.source / "pipe")
    # The path of a socket may be too long below tmp_path, so use a relative one.
    monkeypatch.chdir(backups.source)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind("socket")
    opened: list[str] = []
    hash_file = incremental.hash_file

    def record(path: Path) -> str:
        opened.append(path.name)
        # Opening the pipe would wait forever.
        return "" if path.name in {"pipe", "socket"} else hash_file(path)

    monkeypatch.setattr(incremental, "hash_file", record)
    result = backups.run()
    assert opened == ["file.txt"]
    snapshot = backups.destination.locate(result.backup_id)
    assert (snapshot / "extra" / "source" / "file.txt").is_file()
    if not use_rsync:
        assert any("skipped 2 socket(s)" in warning for warning in result.warnings)
        assert backups.restored(result) == {"file.txt": "content"}


def test_file_replaced_by_a_link_is_stored_again(backups):
    backups.write({"note.txt": "old", "other.txt": "new content"})
    backups.run()
    (backups.source / "note.txt").unlink()
    try:
        (backups.source / "note.txt").symlink_to("other.txt")
    except OSError:
        pytest.skip("symlinks are not available")
    assert backups.restored(backups.run()) == {
        "note.txt": "new content",
        "other.txt": "new content",
    }


def test_file_that_disappears_during_the_backup_counts_as_deleted(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("old.txt", "new.txt"):
        (source / name).write_text(name, encoding="utf-8")
    items, _skipped = walk_inventory([source], [], home=tmp_path / "home")
    for name in ("old.txt", "new.txt"):
        (source / name).unlink()
    old = FileRecord(path="extra/source/old.txt", size=1, mtime_ns=1, mode=1, sha256="0")
    diff = diff_against_parent(items, {old.path: old})
    assert [record.path for record in diff.deleted] == [old.path]
    assert not (diff.added or diff.changed or diff.kept or diff.unreadable)


@pytest.mark.skipif(os.name != "nt", reason="needs the file locks of Windows")
def test_file_that_is_locked_by_another_program(backups):
    import msvcrt

    # Windows always locks NTUSER.DAT in the home folder of the current user.
    backups.write({"file.txt": "content", "NTUSER.DAT": "registry"})
    with (backups.source / "NTUSER.DAT").open("r+b") as handle:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 8)
        try:
            result = backups.run()
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 8)
    assert len(_unreadable_warnings(result)) == 1
    assert backups.restored(result) == {"file.txt": "content"}
