"""A symlink must be stored under its own name, and never replace its target."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, sources as sources_module
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import probe
from operatingsystembackup.sources import walk_inventory


def _symlink(link: Path, target: Path | str) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available")


@pytest.fixture(params=["zip", "copy", "rsync"])
def backend(request, monkeypatch):
    use_rsync = request.param == "rsync"
    if use_rsync and (os.name == "nt" or not probe().available):
        pytest.skip("rsync is not available")
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: use_rsync)
    return request.param


@pytest.fixture
def home() -> Path:
    """Fill the home folder with a file, a folder and links to both."""
    home = Path.home()
    outside = home.parent / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (home / "Documents").mkdir(parents=True)
    (home / "real.txt").write_text("real", encoding="utf-8")
    (home / "Documents" / "report.txt").write_text("report", encoding="utf-8")
    _symlink(home / "link.txt", "real.txt")
    _symlink(home / "a-link.txt", Path("Documents", "report.txt"))
    _symlink(home / "Documents" / "outside-link.txt", outside)
    return home


def _backup(backend: str, directory: Path, source: Path):
    is_zip = backend == "zip"
    directory.mkdir(exist_ok=True)
    request = BackupRequest(
        destination_type="zip-home" if is_zip else "external",
        destination=None if is_zip else directory,
        sources=[source],
        excludes=[],
        yes=True,
        incremental=True,
        zip_dir=directory if is_zip else None,
        platform="macos",
    )
    destination_type = ZipHomeDestination if is_zip else LocalDriveDestination
    result = run_backup(request, {}, adapter=MacOSAdapter())
    return result.backup_id, destination_type(directory, sources=[source])


def _check_restored(root: Path, backend: str) -> None:
    for name, text in {"real.txt": "real", "Documents/report.txt": "report"}.items():
        assert not (root / name).is_symlink()
        assert (root / name).read_text(encoding="utf-8") == text
    links = {
        "link.txt": "real",
        "a-link.txt": "report",
        "Documents/outside-link.txt": "outside",
    }
    for name, text in links.items():
        assert (root / name).read_text(encoding="utf-8") == text
        # ZIP backups store the content of the target instead of the link.
        assert (root / name).is_symlink() == (backend != "zip")


def test_links_in_home_keep_their_own_path(home):
    items, _skipped = walk_inventory([home], [], home=home)
    assert [(item.relpath, item.is_symlink) for item in items] == [
        ("home/Documents/outside-link.txt", True),
        ("home/Documents/report.txt", False),
        ("home/a-link.txt", True),
        ("home/link.txt", True),
        ("home/real.txt", False),
    ]


def test_link_out_of_home_keeps_its_folder(home):
    items, _skipped = walk_inventory([home / "Documents"], [], home=home)
    assert [item.relpath for item in items] == [
        "home/Documents/outside-link.txt",
        "home/Documents/report.txt",
    ]


def test_link_to_itself_does_not_stop_the_backup(home):
    _symlink(home / "loop.txt", "loop.txt")
    items, _skipped = walk_inventory([home], ["*.cache"], home=home)
    assert "home/loop.txt" in {item.relpath for item in items}


def test_files_and_links_are_restored(tmp_path, backend, home):
    for number in range(3):
        backup_id, destination = _backup(backend, tmp_path / "dest", home)
        restored = tmp_path / f"restored-{number}"
        restore(destination, backup_id, restored)
        _check_restored(restored / "home", backend)


@pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
@pytest.mark.parametrize("old_backups", [1, 2, 3])
def test_damaged_backups_are_not_reused(
    tmp_path, backend, home, old_backups, monkeypatch
):
    with monkeypatch.context() as patch:
        # Before the fix, a link was stored under the name of its target.
        patch.setattr(sources_module, "_resolve_folder", lambda path: path.resolve())
        for _ in range(old_backups):
            _backup(backend, tmp_path / "dest", home)
    backup_id, destination = _backup(backend, tmp_path / "dest", home)
    restore(destination, backup_id, tmp_path / "restored")
    _check_restored(tmp_path / "restored" / "home", backend)
