"""Restored files keep their permissions and dates."""

from __future__ import annotations

import logging
import os
import shutil
import stat
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, incremental
from operatingsystembackup import restore as restore_module
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore, restored_permissions
from operatingsystembackup.rsync_backend import probe, store_new_permissions
from operatingsystembackup.sources import walk_inventory

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows only has a read-only flag")
STAMP = 1_600_000_000


def _write(path: Path, mode: int = 0o644, stamp: int = STAMP) -> None:
    path.write_text(path.name, encoding="utf-8")
    os.utime(path, (stamp, stamp))
    path.chmod(mode)


def _details(folder: Path) -> dict[str, tuple[int, int]]:
    return {
        path.name: (stat.S_IMODE(path.stat().st_mode), int(path.stat().st_mtime))
        for path in folder.iterdir()
    }


class Backups:
    def __init__(self, kind: str, tmp_path: Path, monkeypatch) -> None:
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


def test_permissions_and_dates_are_restored(backups):
    for name, mode in (("key", 0o600), ("script", 0o755), ("shared", 0o664), ("fixed", 0o444)):
        _write(backups.source / name, mode, STAMP + mode)
    assert _details(backups.restore(backups.run())) == _details(backups.source)


def test_change_of_only_the_details_is_recorded(backups, monkeypatch):
    for name in ("key", "script", "dated", "same"):
        _write(backups.source / name)
    before = _details(backups.source)
    first = backups.run()
    (backups.source / "key").chmod(0o600)
    (backups.source / "script").chmod(0o755)
    os.utime(backups.source / "dated", (STAMP + 99, STAMP + 99))
    second = backups.run()
    assert (second.counts["changed"], second.counts["unchanged"]) == (0, 4)
    assert _details(backups.restore(second)) == _details(backups.source)
    # The new details are known now, so the next backup does not read the files again.
    monkeypatch.setattr(incremental, "hash_file", lambda path: pytest.fail(f"read {path}"))
    third = backups.run()
    assert third.counts["unchanged"] == 4
    shutil.rmtree(backups.target)
    assert _details(backups.restore(third)) == _details(backups.source)
    shutil.rmtree(backups.target)
    assert _details(backups.restore(first)) == before


@posix_only
def test_hardlink_with_old_permissions_is_replaced(tmp_path):
    if not probe().available:
        pytest.skip("rsync is not available")
    source = tmp_path / "data"
    source.mkdir()
    _write(source / "key", 0o600)
    _write(source / "same", 0o644)
    items, _skipped = walk_inventory([source], [])
    older, newer = (tmp_path / name / "extra" / "data" for name in ("older", "newer"))
    for folder in (older, newer):
        folder.mkdir(parents=True)
    # This is what the rsync of macOS does if only the permissions changed.
    for name in ("key", "same"):
        _write(older / name, 0o644)
        os.link(older / name, newer / name)
    store_new_permissions(items, tmp_path / "newer")
    assert _details(newer) == _details(source)
    assert _details(older)["key"][0] == 0o644
    assert (newer / "same").stat().st_ino == (older / "same").stat().st_ino


def test_restoring_twice_replaces_a_read_only_file(zips):
    _write(zips.source / "fixed", 0o444)
    result = zips.run()
    restored = zips.restore(result)
    (restored / "fixed").chmod(0o600)
    (restored / "fixed").write_text("something else", encoding="utf-8")
    (restored / "fixed").chmod(0o444)
    assert (zips.restore(result) / "fixed").read_text(encoding="utf-8") == "fixed"
    assert _details(restored) == _details(zips.source)


def test_other_files_in_the_target_are_not_changed(zips):
    _write(zips.source / "file")
    result = zips.run()
    (zips.target / "extra" / "data").mkdir(parents=True)
    _write(zips.target / "extra" / "data" / "other", 0o444, STAMP + 5)
    before = _details(zips.target / "extra" / "data")
    assert _details(zips.restore(result))["other"] == before["other"]


@posix_only
def test_files_are_private_while_they_are_restored(zips, monkeypatch):
    _write(zips.source / "key", 0o600)
    result = zips.run()
    seen: list[int] = []
    copy = shutil.copyfileobj

    def look(src, out, *args):
        seen.append(stat.S_IMODE(os.fstat(out.fileno()).st_mode))
        copy(src, out, *args)

    monkeypatch.setattr(restore_module.shutil, "copyfileobj", look)
    zips.restore(result)
    assert set(seen) == {0o600}


@posix_only
def test_link_in_an_old_backup_uses_the_mode_in_the_zip(zips, tmp_path, monkeypatch):
    _write(tmp_path / "secret", 0o600)
    (zips.source / "link").symlink_to(tmp_path / "secret")
    with monkeypatch.context() as patch:
        # Old versions only recorded the link, and not the file behind it.
        patch.setattr(
            "operatingsystembackup.destinations.zip_home._describe_target", lambda item: None
        )
        result = zips.run()
    assert _details(zips.restore(result))["link"][0] == 0o600


def test_problem_with_the_details_is_only_a_warning(zips, monkeypatch, caplog):
    monkeypatch.setattr(logging.getLogger("operatingsystembackup"), "propagate", True)
    _write(zips.source / "file")
    result = zips.run()

    def refuse(*args, **options):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(restore_module.os, "utime", refuse)
    with caplog.at_level(logging.WARNING, logger="operatingsystembackup"):
        restored = zips.restore(result)
    assert (restored / "file").read_text(encoding="utf-8") == "file"
    assert "could not restore the date or the permissions of 1 file(s)" in caplog.text


def test_restored_permissions():
    regular = stat.S_IFREG
    assert restored_permissions([regular | 0o640], umask=0o077) == 0o640
    # No owner is stored, so these bits could give a program the rights of root.
    assert restored_permissions([regular | 0o6755], umask=0o022) == 0o755
    # A file from Windows would be writable for everybody.
    assert restored_permissions([regular | 0o666], umask=0o022, from_windows=True) == 0o644
    assert restored_permissions([stat.S_IFLNK | 0o777, regular | 0o600], umask=0o022) == 0o600
    assert restored_permissions([0], umask=0o022) == 0o644
