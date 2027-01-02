"""The newest backups up to the limit are kept, and older ones are deleted."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, manifest as manifest_module
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.incremental import (
    apply_retention,
    load_parent_chain,
    reconstruct_inventory,
)
from operatingsystembackup.models import BackupRequest, ManifestSummary
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import probe

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Backups:
    def __init__(self, kind: str, tmp_path: Path, monkeypatch) -> None:
        self.source = tmp_path / "data"
        self.source.mkdir()
        self.target = tmp_path / "out"
        self.drive = tmp_path / "drive"
        self.drive.mkdir()
        self.type = {"zip": "zip-home", "cloud": "cloud"}.get(kind, "external")
        self.cloud = MemoryCloudProvider()
        self.hours = 0
        self.contents: dict[str, dict[str, str]] = {}
        if kind == "zip":
            self.destination = ZipHomeDestination(self.drive, sources=[self.source])
        elif kind == "cloud":
            self.destination = CloudDestination(self.cloud, sources=[self.source])
        else:
            self.destination = LocalDriveDestination(self.drive, sources=[self.source])
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: kind == "rsync")
        monkeypatch.setattr(backup_engine, "utc_now", lambda: START + timedelta(hours=self.hours))

    def run(self, *, keep: int = 3, days: int | None = None, full=False, dry_run=False) -> str:
        """Change some files, make a backup, and return its id."""
        self.hours += 1
        number = self.hours
        (self.source / "changed").write_text("x" * number, encoding="utf-8")
        (self.source / f"only-{number}").write_text("new", encoding="utf-8")
        (self.source / f"only-{number - 1}").unlink(missing_ok=True)
        (self.source / "same").touch() if number == 1 else None
        request = BackupRequest(
            destination_type=self.type,
            destination=self.drive if self.type == "external" else None,
            sources=[self.source],
            excludes=[],
            yes=True,
            dry_run=dry_run,
            incremental=not full,
            zip_dir=self.drive if self.type == "zip-home" else None,
            platform="macos",
        )
        cfg = {"incremental": {"retention_max_backups": keep, "retention_max_days": days}}
        result = run_backup(request, cfg, adapter=MacOSAdapter(), cloud_provider=self.cloud)
        self.contents[result.backup_id] = _content(self.source)
        return result.backup_id

    def listed(self) -> list[str]:
        history = sorted(self.destination.list_history(), key=lambda item: item.timestamp)
        return [item.backup_id for item in history]

    def check(self) -> None:
        """Every backup in the history can be restored, and its list is correct."""
        for backup_id in self.listed():
            target = self.target / f"{self.hours}-{backup_id}"
            restore(self.destination, backup_id, target)
            assert _content(target / "extra" / "data") == self.contents[backup_id]
            records = reconstruct_inventory(
                load_parent_chain(backup_id, self.destination.open_manifest)
            )
            assert {Path(path).name for path in records} == set(self.contents[backup_id])


def _content(folder: Path) -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in folder.iterdir()}


@pytest.fixture(params=["copy", "rsync"])
def drive(request, tmp_path, monkeypatch) -> Backups:
    if request.param == "rsync" and not probe().available:
        pytest.skip("rsync is not available")
    return Backups(request.param, tmp_path, monkeypatch)


@pytest.fixture(params=["zip", "cloud"])
def archives(request, tmp_path, monkeypatch) -> Backups:
    return Backups(request.param, tmp_path, monkeypatch)


@pytest.fixture
def copies(tmp_path, monkeypatch) -> Backups:
    return Backups("copy", tmp_path, monkeypatch)


@pytest.fixture
def messages(monkeypatch, caplog):
    monkeypatch.setattr(logging.getLogger("operatingsystembackup"), "propagate", True)
    caplog.set_level(logging.INFO, logger="operatingsystembackup")
    return caplog


def test_incremental_drive_backups_are_deleted_one_by_one(drive):
    made = []
    for _number in range(7):
        made.append(drive.run(keep=3))
        assert drive.listed() == made[-3:]
        drive.check()
    kinds = {item.backup_id: item.kind for item in drive.destination.list_history()}
    # The backups stay connected, so unchanged files do not need more space.
    assert [kinds[backup_id] for backup_id in made[-3:]] == ["full", "incremental", "incremental"]
    same = drive.destination.locate(made[-1]) / "extra" / "data" / "same"
    assert same.stat().st_nlink == 3


def test_full_drive_backup_does_not_delete_all_others(drive):
    made = [drive.run(keep=3) for _number in range(4)]
    made.append(drive.run(keep=3, full=True))
    assert drive.listed() == made[-3:]
    drive.check()


def test_many_old_drive_backups_are_deleted_at_once(drive):
    made = [drive.run(keep=99) for _number in range(8)]
    made.append(drive.run(keep=2))
    assert drive.listed() == made[-2:]
    drive.check()
    made.append(drive.run(keep=2))
    assert drive.listed() == made[-2:]
    drive.check()


def test_chain_is_kept_until_there_are_enough_newer_backups(archives):
    old = [archives.run(keep=3) for _number in range(5)]
    assert archives.listed() == old
    new = [archives.run(keep=3, full=True)]
    assert archives.listed() == old + new
    new.append(archives.run(keep=3))
    assert archives.listed() == old + new
    archives.check()
    new.append(archives.run(keep=3))
    assert archives.listed() == new
    archives.check()


def test_message_if_a_chain_is_longer_than_the_limit(tmp_path, monkeypatch, messages):
    archives = Backups("zip", tmp_path, monkeypatch)
    for _number in range(3):
        archives.run(keep=3)
    assert "--full" not in messages.text
    archives.run(keep=3)
    assert "4 backups are kept, which is more than the limit of 3" in messages.text
    assert "start again with --full" in messages.text


def test_days_also_work_for_incremental_drive_backups(drive):
    made = [drive.run(keep=99, days=2) for _number in range(3)]
    drive.hours += 47
    made.append(drive.run(keep=99, days=2))
    assert drive.listed() == made[2:]
    drive.check()
    drive.hours += 1000
    newest = drive.run(keep=99, days=2)
    assert drive.listed() == [newest]
    drive.check()


def test_dry_run_only_shows_what_would_be_deleted(copies, messages):
    made = [copies.run(keep=99) for _number in range(4)]
    copies.run(keep=2, dry_run=True)
    assert "old backups to delete: 3, backups to keep: 2 (the limit is 2)" in messages.text
    assert copies.listed() == made


@pytest.mark.parametrize("full", [False, True])
def test_new_backup_is_kept_if_the_clock_was_set_back(drive, full):
    drive.hours = 100
    for _number in range(3):
        drive.run(keep=2)
    last = drive.listed()[-1]
    drive.hours = 50
    (drive.source / "only-103").unlink()
    new = drive.run(keep=2, full=full)
    assert {new, last} <= set(drive.listed())
    drive.check()


@pytest.mark.parametrize("step", ["write_json", "delete_backup"])
def test_interruption_keeps_all_lists_correct(copies, monkeypatch, step):
    for _number in range(4):
        copies.run(keep=99)

    def interrupt(*args, **options):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if step == "write_json":
            independent = LocalDriveDestination.prepare_deletion

            def prepare(self, doomed):
                with monkeypatch.context() as inner:
                    inner.setattr(manifest_module, "write_json", interrupt)
                    independent(self, doomed)

            patch.setattr(LocalDriveDestination, "prepare_deletion", prepare)
        else:
            patch.setattr(LocalDriveDestination, "delete_backup", interrupt)
        with pytest.raises(KeyboardInterrupt):
            copies.run(keep=2)
    copies.contents[copies.listed()[-1]] = _content(copies.source)
    assert len(copies.listed()) == 5
    copies.check()
    copies.run(keep=2)
    assert len(copies.listed()) == 2
    copies.check()


def test_nothing_is_deleted_if_the_list_cannot_be_written(copies, monkeypatch, messages):
    for _number in range(3):
        copies.run(keep=99)

    def refuse(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(LocalDriveDestination, "prepare_deletion", refuse)
    copies.run(keep=2)
    assert len(copies.listed()) == 4
    assert "retention skipped: [Errno 28] No space left on device" in messages.text
    copies.check()


def _summary(number: int, parent: int | None = None) -> ManifestSummary:
    kind = "full" if parent is None else "incremental"
    moment = (START + timedelta(days=number)).isoformat()
    parent_id = None if parent is None else str(parent)
    return ManifestSummary(str(number), moment, kind, parent_id, "complete", "external", "/x")


def test_which_backups_are_deleted():
    def deleted(history, **options):
        now = START + timedelta(days=10)
        groups = apply_retention(history, now=now, **options)
        return sorted(item.backup_id for group in groups for item in group)

    chains = [_summary(0), _summary(1, 0), _summary(2, 1), _summary(3), _summary(4, 3)]
    assert deleted([], max_backups=1) == []
    assert deleted(chains, max_backups=3) == []
    assert deleted(chains, max_backups=2) == ["0", "1", "2"]
    assert deleted(chains, max_backups=3, independent=True) == ["0", "1"]
    assert deleted(chains, max_backups=1, independent=True) == ["0", "1", "2", "3"]
    assert deleted(chains, max_backups=9, max_days=7) == ["0", "1", "2"]
    assert deleted(chains, max_backups=9, max_days=8) == []
    assert deleted(chains, max_backups=9, max_days=8, independent=True) == ["0", "1"]
    assert deleted(chains, max_backups=9, max_days=1) == ["0", "1", "2"]
    assert deleted(chains, max_backups=9, max_days=1, independent=True) == ["0", "1", "2", "3"]
