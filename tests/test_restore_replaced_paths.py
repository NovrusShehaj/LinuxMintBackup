"""A restore must follow every change between backups, also when a path changes its type."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.errors import ArchiveError
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore


def _texts(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in root.rglob("*")
        if path.is_file()
    }


class _Backups:
    def __init__(self, kind: str, tmp_path: Path) -> None:
        self.kind = kind
        self.tmp_path = tmp_path
        self.source = tmp_path / "source"
        self.source.mkdir()
        self.directory = tmp_path / "backups"
        self.directory.mkdir()
        self.provider = MemoryCloudProvider()
        if kind == "cloud":
            self.destination = CloudDestination(self.provider, sources=[self.source])
        elif kind == "zip-home":
            self.destination = ZipHomeDestination(self.directory, sources=[self.source])
        else:
            self.destination = LocalDriveDestination(self.directory, sources=[self.source])

    def run(self) -> tuple[str, dict[str, str]]:
        """Make a backup, and return its id and the files it must restore."""
        request = BackupRequest(
            destination_type=self.kind,
            destination=self.directory if self.kind == "external" else None,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=True,
            zip_dir=self.directory if self.kind == "zip-home" else None,
            platform="macos",
        )
        result = run_backup(
            request, {}, adapter=MacOSAdapter(), cloud_provider=self.provider
        )
        return result.backup_id, _texts(self.source)

    def restored(self, backup_id: str, target: Path | None = None) -> dict[str, str]:
        target = target or self.tmp_path / f"restored-{backup_id}"
        restore(self.destination, backup_id, target)
        return _texts(target / "extra" / "source")


@pytest.fixture(params=["zip-home", "cloud", "external"])
def backups(request, tmp_path, force_copy) -> _Backups:
    return _Backups(request.param, tmp_path)


def test_file_and_folder_replace_each_other(backups):
    notes = backups.source / "notes"
    notes.write_text("one file", encoding="utf-8")
    history = [backups.run()]

    notes.unlink()
    (notes / "old" / "2026").mkdir(parents=True)
    (notes / "today").write_text("in a folder", encoding="utf-8")
    (notes / "old" / "2026" / "may").write_text("deeper", encoding="utf-8")
    history.append(backups.run())

    shutil.rmtree(notes)
    notes.write_text("one file again", encoding="utf-8")
    history.append(backups.run())

    for backup_id, expected in history:
        assert backups.restored(backup_id) == expected


def test_rename_that_only_changes_the_case(backups):
    # Windows and macOS treat both names as the same file.
    (backups.source / "Notes.txt").write_text("content", encoding="utf-8")
    backups.run()
    (backups.source / "Notes.txt").rename(backups.source / "notes.txt")
    backup_id, _expected = backups.run()
    restored = backups.restored(backup_id)
    assert {name.lower(): text for name, text in restored.items()} == {
        "notes.txt": "content"
    }


@pytest.mark.parametrize("kind", ["zip-home", "cloud"])
def test_restore_keeps_a_folder_with_other_files(tmp_path, kind):
    backups = _Backups(kind, tmp_path)
    (backups.source / "notes").write_text("from the backup", encoding="utf-8")
    backup_id, _expected = backups.run()
    target = tmp_path / "used"
    mine = target / "extra" / "source" / "notes" / "mine.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine", encoding="utf-8")
    with pytest.raises(ArchiveError, match="contains other files"):
        backups.restored(backup_id, target)
    assert mine.read_text(encoding="utf-8") == "mine"
