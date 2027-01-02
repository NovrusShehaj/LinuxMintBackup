"""On Linux and macOS, a backslash is a normal character in the name of a file."""

from __future__ import annotations

import contextlib
import os
import shutil
import zipfile
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, copy_backend, sources
from operatingsystembackup.destinations import zip_home
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination, validate_arcname
from operatingsystembackup.errors import ArchiveError
from operatingsystembackup.manifest import SCHEMA_VERSION
from operatingsystembackup.models import BackupRequest, Manifest, MissedFiles
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import extract_zip, restore, safe_extract_path
from operatingsystembackup.rsync_backend import probe

# Older versions stored two files with the same name in a ZIP.
pytestmark = pytest.mark.filterwarnings("ignore:Duplicate name")
not_windows = pytest.mark.skipif(
    os.name == "nt", reason="Windows uses a backslash to separate folders"
)
KINDS = {"zip", "cloud", "copy", "rsync"}
# Both names were "a/b" in the backup, and the other files were in a new folder.
FILES = {
    "a\\b": "one",
    "a/b": "two",
    "a\\\\b": "two backslashes",
    "dev-disk\\x2duuid.swap": "swap",
    "folder\\name/file": "in a folder",
    "end": "x",
    "end\\": "xx",
    "\\start": "xxx",
    "..\\..\\up": "xxxx",
}


def _act_like_an_older_version(monkeypatch) -> None:
    """Replace backslashes like before: always in a ZIP, and in the list only outside home."""
    relpath, location = sources.archive_relpath, sources._location_of

    def old_arcname(name: str) -> str:
        parts = [part for part in name.replace("\\", "/").split("/") if part not in {"", "."}]
        return "/".join(parts)

    def in_list(path: str) -> str:
        return path.replace("\\", "/") if path.startswith("extra/") else path

    monkeypatch.setattr(zip_home, "validate_arcname", old_arcname)
    # Older versions stopped at a file that they could not store, or left it out of the list.
    monkeypatch.setattr(copy_backend, "_is_drive_problem", lambda error, root: True)
    monkeypatch.setattr(
        backup_engine,
        "find_missed",
        lambda items, snapshot: MissedFiles(
            gone=[item for item in items if not (snapshot / item.relpath).is_file()]
        ),
    )
    monkeypatch.setattr(sources, "archive_relpath", lambda *a, **k: in_list(relpath(*a, **k)))
    monkeypatch.setattr(
        sources, "_location_of", lambda *a: lambda name: in_list(location(*a)(name))
    )


class Backup:
    def __init__(self, tmp_path: Path, monkeypatch, kind: str, source: Path) -> None:
        self.kind = kind
        self.source = source
        self.target = tmp_path / "restored"
        self.drive = tmp_path / "drive"
        self.drive.mkdir()
        self.cloud = MemoryCloudProvider()
        monkeypatch.setattr(MacOSAdapter, "default_excludes", lambda self: [])
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: kind == "rsync")

    def run(self):
        types = {"zip": "zip-home", "cloud": "cloud"}
        request = BackupRequest(
            destination_type=types.get(self.kind, "external"),
            destination=self.drive if self.kind in {"copy", "rsync"} else None,
            zip_dir=self.drive if self.kind == "zip" else None,
            sources=[self.source],
            excludes=[],
            platform="macos",
            yes=True,
            incremental=True,
        )
        provider = {"cloud_provider": self.cloud} if self.kind == "cloud" else {}
        return backup_engine.run_backup(request, {}, adapter=MacOSAdapter(), **provider)

    def restore(self, backup_id: str, folder: str) -> dict[str, str]:
        if self.kind == "zip":
            destination = ZipHomeDestination(self.drive)
        elif self.kind == "cloud":
            destination = CloudDestination(provider=self.cloud)
        else:
            destination = LocalDriveDestination(self.drive)
        shutil.rmtree(self.target, ignore_errors=True)
        restore(destination, backup_id, self.target)
        return _content(self.target / folder)


def _content(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
        for path in folder.rglob("*")
        if path.is_file()
    }


def _write(folder: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


@pytest.fixture(params=["zip", "cloud", "copy", "rsync"])
def kind(request) -> str:
    if request.param == "rsync" and (os.name == "nt" or not probe().available):
        pytest.skip("rsync is not available")
    return request.param


@pytest.fixture(params=["home", "extra/units", "extra/back\\slash"])
def place(request, tmp_path) -> tuple[Path, str]:
    """Return a source, and where its files are in the backup."""
    source = Path.home() if request.param == "home" else tmp_path / request.param[6:]
    source.mkdir(exist_ok=True)
    shutil.rmtree(source)
    source.mkdir()
    return source, request.param


@not_windows
def test_names_are_kept(tmp_path, monkeypatch, kind, place):
    source, folder = place
    backup = Backup(tmp_path, monkeypatch, kind, source)
    _write(source, FILES)
    first = backup.run()
    assert first.counts["added"] == len(FILES)
    assert backup.restore(first.backup_id, folder) == FILES

    (source / "a\\b").write_text("changed", encoding="utf-8")
    (source / "dev-disk\\x2duuid.swap").unlink()
    (source / "a/b").unlink()
    second = backup.run()
    assert (second.counts["added"], second.counts["changed"]) == (0, 1)
    assert second.counts["deleted"] == 2
    assert backup.restore(second.backup_id, folder) == _content(source)


@not_windows
def test_name_does_not_lead_to_another_folder(tmp_path, monkeypatch, kind, place):
    source, folder = place
    backup = Backup(tmp_path, monkeypatch, kind, source)
    other = backup.drive / "other"
    other.mkdir()
    (other / "important").write_text("x", encoding="utf-8")
    name = "\\".join([".."] * (len(folder.split("/")) + 2) + ["other"])
    _write(source, {name: "harmless"})
    result = backup.run()
    assert _content(other) == {"important": "x"}
    assert backup.restore(result.backup_id, folder) == {name: "harmless"}


@not_windows
@pytest.mark.parametrize("kind", ["zip", "cloud"])
def test_backup_of_an_older_version_is_restored_with_the_right_names(
    tmp_path, monkeypatch, kind
):
    """Older versions stored ``a/b`` in the ZIP, but the list has the right name."""
    source = Path.home()
    shutil.rmtree(source)
    files = {name: content for name, content in FILES.items() if ".." not in name}
    _write(source, files)
    (source / "a\\b").chmod(0o640)
    backup = Backup(tmp_path, monkeypatch, kind, source)
    with monkeypatch.context() as older:
        _act_like_an_older_version(older)
        first = backup.run()
        (source / "a\\b").write_text("new", encoding="utf-8")
        (source / "a/b").chmod(0o600)  # only in the list of the next backup
        second = backup.run()
    assert backup.restore(first.backup_id, "home") == files
    assert backup.restore(second.backup_id, "home") == _content(source)
    assert (backup.target / "home" / "a\\b").stat().st_mode & 0o777 == 0o640

    _write(source, {"new\\file": "new", "new/file": "old"})
    (source / "a\\b").unlink()
    third = backup.run()
    assert third.kind == "incremental"
    assert (third.counts["added"], third.counts["deleted"]) == (2, 1)
    assert backup.restore(third.backup_id, "home") == _content(source)


@not_windows
def test_files_are_not_mixed_up_if_one_is_missing_in_the_zip(tmp_path):
    """The size shows which of the two files a name in the ZIP belongs to."""

    def extract(stored: dict[str, str], listed: dict[str, int]) -> dict[str, str]:
        archive = tmp_path / "backup.zip"
        with zipfile.ZipFile(archive, "w") as packed:
            for name, content in stored.items():
                packed.writestr(name, content)
        manifest = _manifest(listed)
        shutil.rmtree(tmp_path / "out", ignore_errors=True)
        extract_zip(archive, tmp_path / "out", manifest=manifest)
        return _content(tmp_path / "out")

    listed = {"home/a/b": 5, "home/a\\b": 3}
    # Older versions listed files that were deleted during the backup.
    assert extract({"home/a/b": "one"}, listed) == {"home/a\\b": "one"}
    # This file was changed during the backup, and now both have the same size.
    new = {"home/a/b": "two", "home/a\\b": "one"}
    assert extract(new, listed) == new


def _manifest(sizes: dict[str, int]) -> Manifest:
    data = {
        "schema_version": SCHEMA_VERSION,
        "backup_id": "1",
        "kind": "full",
        "timestamp": "2027-01-02T00:00:00+00:00",
        "files": [
            {"path": path, "size": size, "mtime_ns": 0, "mode": 0o100644, "status": "added"}
            for path, size in sizes.items()
        ],
    }
    return Manifest.from_json(data)


@not_windows
@pytest.mark.parametrize(
    "files, incremental",
    [
        ({"a\\b": "one", "folder\\name/file": "two", "plain": "three"}, KINDS),
        ({"a\\b": "one", "a/b": "two"}, KINDS),
        ({"end": "one", "end\\": "two"}, set()),
        ({"start": "one", "\\start": "two"}, set()),
        ({"a/b": "one", "a\\\\b": "two"}, set()),
        ({"a": "one", ".\\a": "two"}, set()),
        ({"a": "one", "a\\.": "two"}, set()),
        ({"x\\y": "one", "x/y/file": "two"}, {"rsync"}),
        ({"\\": "one", "plain": "two"}, {"rsync"}),
    ],
)
def test_wrong_names_of_an_older_version_are_replaced(
    tmp_path, monkeypatch, kind, files, incremental
):
    """Outside home, the list had the wrong names too. The next backup corrects them.

    It has to be a full backup if two files had the same place in the earlier one,
    unless they are not in its list. rsync kept the right names, so these were missing.
    """
    source = tmp_path / "units"
    backup = Backup(tmp_path, monkeypatch, kind, source)
    _write(source, files)
    with monkeypatch.context() as older:
        _act_like_an_older_version(older)
        with contextlib.suppress(FileExistsError, NotADirectoryError):
            backup.run()
    for _ in range(2):
        result = backup.run()
        assert result.kind == ("incremental" if kind in incremental else "full")
        assert backup.restore(result.backup_id, "extra/units") == files
        incremental = KINDS
    folders = {path for path in (backup.target / "extra/units").rglob("*") if path.is_dir()}
    assert len(folders) == len({path.parent for path in source.rglob("*")} - {source})


@not_windows
def test_folder_does_not_get_the_permissions_of_a_deleted_file(tmp_path, monkeypatch, kind):
    """The file ``docs\\`` had the place ``docs`` before, but the list had ``docs/``."""
    source = tmp_path / "units"
    backup = Backup(tmp_path, monkeypatch, kind, source)
    _write(source, {"docs\\": "a file"})
    with monkeypatch.context() as older:
        _act_like_an_older_version(older)
        backup.run()
    (source / "docs\\").unlink()
    _write(source, {"docs/file": "in a folder"})
    os.utime(source / "docs/file", (1_600_000_000, 1_600_000_000))
    (source / "docs").chmod(0o750)
    result = backup.run()
    assert backup.restore(result.backup_id, "extra/units") == {"docs/file": "in a folder"}
    folder = backup.target / "extra/units/docs"
    assert folder.stat().st_mode & 0o777 == 0o750
    assert (folder / "file").stat().st_mtime == 1_600_000_000


def test_folder_that_replaces_a_file_does_not_need_a_full_backup(tmp_path, monkeypatch, kind):
    source = tmp_path / "units"
    backup = Backup(tmp_path, monkeypatch, kind, source)
    _write(source, {"docs": "a file"})
    backup.run()
    (source / "docs").unlink()
    _write(source, {"docs/file": "in a folder"})
    for _ in range(2):
        result = backup.run()
        assert result.kind == "incremental"
        assert backup.restore(result.backup_id, "extra/units") == {"docs/file": "in a folder"}


def test_source_that_is_a_file_does_not_need_a_full_backup(tmp_path, monkeypatch, kind):
    source = tmp_path / "notes.txt"
    source.write_text("one", encoding="utf-8")
    backup = Backup(tmp_path, monkeypatch, kind, source)
    assert backup.run().kind == "full"
    source.write_text("changed", encoding="utf-8")
    os.utime(source, (1_600_000_000, 1_600_000_000))
    result = backup.run()
    assert (result.kind, result.counts["changed"]) == ("incremental", 1)
    assert backup.restore(result.backup_id, "extra") == {"notes.txt": "changed"}
    assert (backup.target / "extra/notes.txt").stat().st_mtime == 1_600_000_000


def test_a_backslash_only_separates_folders_on_windows(tmp_path):
    if os.name == "nt":
        assert validate_arcname("home\\docs\\a.txt") == "home/docs/a.txt"
        for name in ("..\\evil", "home\\..\\..\\evil", "\\evil", "C:\\evil"):
            with pytest.raises(ArchiveError):
                safe_extract_path(tmp_path, name)
    else:
        for name in ("home/a\\b", "..\\evil", "\\evil"):
            assert validate_arcname(name) == name
            assert safe_extract_path(tmp_path, name) == tmp_path.resolve() / name
    for name in ("../evil", "home/../../evil", "/evil", "C:/evil"):
        with pytest.raises(ArchiveError):
            safe_extract_path(tmp_path, name)
