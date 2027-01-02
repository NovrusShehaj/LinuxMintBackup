"""Restoring a drive backup that holds files which cannot be copied."""

from __future__ import annotations

import logging
import os
import shutil
import socket
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, copy_backend
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.copy_backend import copy_tree
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.errors import OSBackupError
from operatingsystembackup.fsutil import short_list
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import probe

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX special files")


@pytest.fixture(autouse=True)
def visible_log(monkeypatch):
    # Other tests configure this logger, and caplog needs the propagation.
    monkeypatch.setattr(logging.getLogger("operatingsystembackup"), "propagate", True)


@pytest.fixture
def tree(tmp_path) -> Path:
    tree = tmp_path / "tree"
    (tree / "folder").mkdir(parents=True)
    (tree / "first.txt").write_text("first", encoding="utf-8")
    (tree / "folder" / "last.txt").write_text("last", encoding="utf-8")
    return tree


def _add_special_files(folder: Path, monkeypatch) -> None:
    os.mkfifo(folder / "pipe")
    # The path of a socket may be too long below tmp_path, so use a relative one.
    with monkeypatch.context() as patch:
        patch.chdir(folder)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind("socket")


def _files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if not path.is_dir()}


@posix_only
def test_special_files_are_skipped_with_a_warning(tree, tmp_path, monkeypatch, caplog):
    _add_special_files(tree / "folder", monkeypatch)
    (tree / "broken-link").symlink_to("gone")
    with caplog.at_level(logging.WARNING, logger="operatingsystembackup"):
        copy_tree(tree, tmp_path / "out")
    (message,) = [record.getMessage() for record in caplog.records]
    assert "skipped 2 socket(s) or other special file(s)" in message
    assert str(tree / "folder" / "pipe") in message
    assert (tmp_path / "out" / "broken-link").is_symlink()
    assert {path.name for path in (tmp_path / "out").rglob("*.txt")} == {"first.txt", "last.txt"}


@posix_only
def test_rsync_backup_with_special_files_can_be_restored(tree, tmp_path, monkeypatch):
    if not probe().available:
        pytest.skip("rsync is not available")
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: True)
    _add_special_files(tree, monkeypatch)
    request = BackupRequest(
        destination_type="external",
        destination=tmp_path / "drive",
        sources=[tree],
        excludes=[],
        yes=True,
        incremental=True,
        platform="macos",
    )
    (tmp_path / "drive").mkdir()
    result = run_backup(request, {}, adapter=MacOSAdapter())
    destination = LocalDriveDestination(tmp_path / "drive", sources=[tree])
    restore(destination, result.backup_id, tmp_path / "out")
    assert _files(tmp_path / "out" / "extra" / "tree") == {"first.txt", "folder/last.txt"}


def test_incomplete_restore_is_a_clear_error(tree, tmp_path, monkeypatch):
    def fail_for_one_file(source, target, **_options):
        raise shutil.Error([(str(source), str(target), "[Errno 13] Permission denied: 'secret'")])

    monkeypatch.setattr(copy_backend.shutil, "copytree", fail_for_one_file)
    with pytest.raises(OSBackupError) as error:
        copy_tree(tree, tmp_path / "out")
    assert "the restore is not complete. 1 file(s) or folder(s)" in str(error.value)
    assert "Permission denied: 'secret'" in str(error.value)


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
)
def test_unreadable_folder_does_not_stop_the_rest(tree, tmp_path):
    private = tree / "a-private"
    private.mkdir()
    (private / "inside.txt").write_text("x", encoding="utf-8")
    private.chmod(0)
    try:
        with pytest.raises(OSBackupError, match="the restore is not complete"):
            copy_tree(tree, tmp_path / "out")
    finally:
        private.chmod(0o700)
        if (tmp_path / "out" / "a-private").exists():
            (tmp_path / "out" / "a-private").chmod(0o700)
    assert _files(tmp_path / "out") == {"first.txt", "folder/last.txt"}


def test_short_list_counts_the_rest():
    assert short_list(["a", "b"]) == "a, b"
    assert short_list(["a", "b", "c"], shown=2) == "a, b and 1 more"
