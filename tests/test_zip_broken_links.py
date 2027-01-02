"""Symlinks in ZIP and cloud backups: broken links are skipped, and content is kept current."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from operatingsystembackup import incremental
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations import zip_home
from operatingsystembackup.destinations.zip_home import ZipHomeDestination, can_pack
from operatingsystembackup.models import BackupRequest, FileRecord
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX special files")


def _symlink(link: Path, target: Path | str) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available")


@pytest.fixture
def source(tmp_path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_text("content", encoding="utf-8")
    _symlink(source / "broken.txt", "gone.txt")
    return source


class _Backups:
    def __init__(self, kind: str, source: Path, directory: Path) -> None:
        self.source = source
        self.provider = MemoryCloudProvider() if kind == "cloud" else None
        self.directory = directory
        self.kind = kind
        self.destination = (
            CloudDestination(self.provider, sources=[source])
            if self.provider
            else ZipHomeDestination(directory / "archives", sources=[source])
        )

    def run(self, **options):
        request = BackupRequest(
            destination_type=self.kind,
            destination=None,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=True,
            zip_dir=None if self.provider else self.directory / "archives",
            platform="macos",
            **options,
        )
        return run_backup(request, {}, adapter=MacOSAdapter(), cloud_provider=self.provider)

    def restored(self, backup_id: str) -> dict[str, str]:
        target = self.directory / f"restored-{backup_id}"
        restore(self.destination, backup_id, target)
        root = target / "extra" / "source"
        return {path.name: path.read_text(encoding="utf-8") for path in root.iterdir()}


@pytest.fixture(params=["zip-home", "cloud"])
def backups(request, source, tmp_path) -> _Backups:
    return _Backups(request.param, source, tmp_path)


def _file_warnings(result) -> list[str]:
    return [warning for warning in result.warnings if "a ZIP cannot store" in warning]


def test_broken_link_is_skipped_with_a_warning(backups, source):
    result = backups.run()
    (warning,) = _file_warnings(result)
    assert "skipped 1 " in warning
    assert str(source / "broken.txt") in warning
    assert result.counts["added"] == 1
    assert result.counts["skipped"] == 1
    manifest = backups.destination.open_manifest(result.backup_id)
    assert [record.path for record in manifest.files] == ["extra/source/file.txt"]
    assert backups.restored(result.backup_id) == {"file.txt": "content"}


def test_dry_run_warns_about_a_broken_link(backups):
    result = backups.run(dry_run=True)
    assert len(_file_warnings(result)) == 1
    assert result.counts["added"] == 1


def test_link_that_breaks_and_is_repaired_between_backups(backups, source):
    target = source / "gone.txt"
    target.write_text("first", encoding="utf-8")
    both = {"file.txt": "content", "gone.txt": "first", "broken.txt": "first"}
    first = backups.run()
    assert not _file_warnings(first)
    assert backups.restored(first.backup_id) == both

    target.unlink()
    second = backups.run()
    assert second.kind == "incremental"
    assert backups.restored(second.backup_id) == {"file.txt": "content"}

    target.write_text("first", encoding="utf-8")
    third = backups.run()
    assert third.kind == "incremental"
    assert not _file_warnings(third)
    assert backups.restored(third.backup_id) == both


def test_warning_stays_short_for_many_broken_links(backups, source):
    for number in range(20):
        _symlink(source / f"broken-{number:02}.txt", "gone.txt")
    (warning,) = _file_warnings(backups.run())
    assert "skipped 21 " in warning
    assert warning.endswith(" and 13 more")


def test_can_pack_files_and_working_links(source):
    _symlink(source / "link.txt", "file.txt")
    _symlink(source / "folder", ".")
    assert can_pack(source / "file.txt")
    assert can_pack(source / "link.txt")
    assert not can_pack(source / "broken.txt")
    assert not can_pack(source / "folder")


@posix_only
def test_can_pack_special_files(source, tmp_path, monkeypatch):
    os.mkfifo(source / "pipe")
    # The path of a socket may be too long below tmp_path, so use a relative one.
    monkeypatch.chdir(source)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind("socket")
    _symlink(source / "pipe-link", "pipe")
    _symlink(source / "socket-link", "socket")
    _symlink(source / "zero-link", "/dev/zero")
    _symlink(source / "loop", "loop")
    for name in ("pipe", "socket", "pipe-link", "socket-link", "zero-link", "loop"):
        assert not can_pack(source / name), name


@posix_only
def test_disabled_systemd_unit_is_still_stored(backups, source):
    _symlink(source / "masked.service", "/dev/null")
    result = backups.run()
    assert backups.restored(result.backup_id) == {
        "file.txt": "content",
        "masked.service": "",
    }
    assert backups.run().counts["changed"] == 0


STAMP = 1_700_000_000


def _write(path: Path, text: str, stamp: int = STAMP) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, (stamp, stamp))


@pytest.fixture
def linked(source, tmp_path) -> Path:
    """Add a link that leads to ``real.txt`` through another link."""
    outside = tmp_path / "outside"
    outside.mkdir()
    _write(outside / "real.txt", "text 1")
    _write(outside / "twin.txt", "text 2")
    _symlink(outside / "current.txt", "real.txt")
    _symlink(source / "link.txt", outside / "current.txt")
    return outside


def _edit(outside: Path) -> str:
    _write(outside / "real.txt", "a longer text", STAMP + 60)
    return "a longer text"


def _replace_with_an_older_file(outside: Path) -> str:
    _write(outside / "real.txt", "text 0", STAMP - 60)
    return "text 0"


def _point_to_another_file(outside: Path) -> str:
    # Both files have the same size and time, so only the path tells them apart.
    (outside / "current.txt").unlink()
    _symlink(outside / "current.txt", "twin.txt")
    return "text 2"


@pytest.mark.parametrize(
    "change", [_edit, _replace_with_an_older_file, _point_to_another_file]
)
def test_changed_content_behind_a_link_is_stored_again(backups, linked, change):
    first = backups.run()
    assert backups.restored(first.backup_id)["link.txt"] == "text 1"
    expected = change(linked)
    second = backups.run()
    assert second.kind == "incremental"
    assert second.counts["changed"] == 1
    assert backups.restored(second.backup_id)["link.txt"] == expected
    assert backups.restored(first.backup_id)["link.txt"] == "text 1"


def test_unchanged_link_is_not_read_again(backups, linked, monkeypatch):
    backups.run()
    opened: list[str] = []
    monkeypatch.setattr(incremental, "hash_file", lambda path: opened.append(path.name))
    result = backups.run()
    assert opened == []
    assert result.counts["unchanged"] == 2


def test_outdated_content_in_an_old_backup_is_replaced(backups, linked, monkeypatch):
    with monkeypatch.context() as patch:
        # Before the fix, a backup only recorded the link and not its target.
        patch.setattr(zip_home, "_describe_target", lambda item: None)
        backups.run()
        expected = _edit(linked)
        old = backups.run()
        assert backups.restored(old.backup_id)["link.txt"] == "text 1"
    new = backups.run()
    assert new.kind == "incremental"
    assert backups.restored(new.backup_id)["link.txt"] == expected
    assert backups.run().counts["changed"] == 0


def test_record_keeps_the_target_of_a_link():
    record = FileRecord(path="a", size=1, mtime_ns=2, mode=3, target="/other/file")
    assert FileRecord.from_json(record.to_json()) == record
    assert "target" not in FileRecord(path="a", size=1, mtime_ns=2, mode=3).to_json()
