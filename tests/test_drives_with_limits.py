"""FAT and exFAT refuse some files. This must not stop a backup or lose a file silently."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, copy_backend, drive_names, rsync_backend
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.copy_backend import store
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.drive_names import find_clashes
from operatingsystembackup.incremental import load_parent_chain, reconstruct_inventory
from operatingsystembackup.models import BackupRequest, FolderRecord, InventoryItem, MissedFiles
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import find_missed, probe, run_rsync

needs_links = pytest.mark.skipif(os.name == "nt", reason="links need special rights on Windows")
needs_rsync = pytest.mark.skipif(
    os.name == "nt" or not probe().available, reason="needs rsync"
)


class _Drive:
    """A drive that does not allow symlinks and names with ``!``, like FAT with ``?``."""

    def __init__(self, tmp_path: Path, monkeypatch, *, use_rsync: bool) -> None:
        self.source = tmp_path / "source"
        self.source.mkdir()
        self.root = tmp_path / "drive"
        self.root.mkdir()
        self.restored_to = tmp_path / "restored"
        self.destination = LocalDriveDestination(self.root, sources=[self.source])
        self.write("plain", "plain")
        self.copies: list[str] = []
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: use_rsync)
        copy2, mkdir, symlink_to = shutil.copy2, Path.mkdir, Path.symlink_to
        sync_sources = backup_engine.sync_sources

        def check(path: Path) -> None:
            if self.root in path.parents and "!" in str(path.relative_to(self.root)):
                raise OSError(errno.EINVAL, "Invalid argument", str(path))

        def checked_copy(source, target, **options):
            check(Path(target))
            self.copies.append(Path(source).name)
            return copy2(source, target, **options)

        def checked_mkdir(path, *args, **options):
            check(path)
            return mkdir(path, *args, **options)

        def checked_link(path, *args, **options):
            if self.root in path.parents:
                raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
            return symlink_to(path, *args, **options)

        def checked_sync(sources, snapshot, *args, **options):
            commands = sync_sources(sources, snapshot, *args, **options)
            for path in list(snapshot.rglob("*")):
                if path.is_dir() and not path.is_symlink():
                    if "!" in path.name:
                        shutil.rmtree(path)
                elif path.is_symlink() or "!" in path.name:
                    path.unlink(missing_ok=True)
            return commands

        monkeypatch.setattr(shutil, "copy2", checked_copy)
        monkeypatch.setattr(Path, "mkdir", checked_mkdir)
        monkeypatch.setattr(Path, "symlink_to", checked_link)
        monkeypatch.setattr(backup_engine, "sync_sources", checked_sync)

    def write(self, name: str, text: str) -> Path:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run(self, **options):
        request = BackupRequest(
            destination_type="external",
            destination=self.root,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=True,
            platform="macos",
            **options,
        )
        return run_backup(request, {}, adapter=MacOSAdapter())

    def listed(self, result) -> set[str]:
        chain = load_parent_chain(result.backup_id, self.destination.open_manifest)
        return {path.removeprefix("extra/source/") for path in reconstruct_inventory(chain)}

    def restored(self, result) -> dict[str, str]:
        target = self.restored_to / result.backup_id
        restore(self.destination, result.backup_id, target)
        root = target / "extra" / "source"
        return {
            path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in root.rglob("*")
            if path.is_file()
        }


@pytest.fixture(params=["copy", pytest.param("rsync", marks=needs_rsync)])
def drive(request, tmp_path, monkeypatch) -> _Drive:
    return _Drive(tmp_path, monkeypatch, use_rsync=request.param == "rsync")


def _warnings(result, text: str) -> list[str]:
    return [warning for warning in result.warnings if text in warning]


def test_names_that_the_drive_does_not_allow(drive):
    refused = [drive.write(name, "x") for name in ("what!", "folder!/file", "folder!/in/file")]
    drive.write("folder/file", "stored")
    for _ in range(2):
        result = drive.run()
        (warning,) = _warnings(result, "this drive cannot store 3 file(s)")
        assert all(str(path) in warning for path in refused)
        assert drive.restored(result) == {"plain": "plain", "folder/file": "stored"}
        assert drive.listed(result) == {"plain", "folder/file"}
        assert result.counts["deleted"] == 0


def test_empty_folder_that_the_drive_does_not_allow(drive):
    (drive.source / "empty!" / "inner").mkdir(parents=True)
    (drive.source / "empty").mkdir()
    result = drive.run()

    (warning,) = _warnings(result, "this drive cannot store")
    assert "extra/source/empty!" in warning
    assert (result.destination / "extra" / "source" / "empty").is_dir()


@needs_links
def test_links_on_a_drive_without_links(drive, monkeypatch):
    tests: list[Path] = []
    is_writable_dir = copy_backend.is_writable_dir
    monkeypatch.setattr(
        copy_backend, "is_writable_dir", lambda path: tests.append(path) or is_writable_dir(path)
    )
    for number in range(20):
        os.symlink("plain", drive.source / f"link{number}")
    result = drive.run()

    assert _warnings(result, "this drive cannot store 20 file(s)")
    assert drive.restored(result) == {"plain": "plain"}
    assert len(tests) == 1  # a test for each link would take long on a slow drive


def test_last_version_is_kept_if_a_file_gets_too_large(tmp_path, monkeypatch):
    drive = _Drive(tmp_path, monkeypatch, use_rsync=False)
    large = drive.write("large", "small version")
    drive.run()
    large.write_text("this version is too large", encoding="utf-8")
    attempts: list[Path] = []

    def too_large(source, target, **options):
        attempts.append(target)
        Path(target).write_text("this vers", encoding="utf-8")
        raise OSError(errno.EFBIG, "File too large", str(target))

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", too_large)
        patch.setattr(copy_backend, "hardlink_or_copy", os.link)
        result = drive.run()

    assert len(attempts) == 1  # the same copy would take long again
    assert _warnings(result, "this drive cannot store 1 file(s)")
    assert drive.restored(result) == {"plain": "plain", "large": "small version"}
    assert drive.restored(drive.run())["large"] == "this version is too large"


def _item(source: Path, name: str) -> InventoryItem:
    found = (source / name).lstat()
    return InventoryItem(name, source / name, found.st_size, found.st_mtime_ns, found.st_mode)


@pytest.mark.parametrize("problem", ["full", "broken", "read-only", "gone"])
def test_problem_with_the_whole_drive_is_still_an_error(tmp_path, monkeypatch, problem):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    code = {"full": errno.ENOSPC, "broken": errno.EIO}.get(problem, errno.EINVAL)

    def fail(source, target, **options):
        if problem == "gone":
            shutil.rmtree(snapshot, ignore_errors=True)
        raise OSError(code, "problem", str(target))

    monkeypatch.setattr(shutil, "copy2", fail)
    if problem == "read-only":
        monkeypatch.setattr(copy_backend, "is_writable_dir", lambda path: False)
    missed = MissedFiles()
    with pytest.raises(OSError, match="problem"):
        store(_item(tmp_path, "file"), snapshot, missed)
    assert missed == MissedFiles()


def test_unchanged_file_is_copied_if_the_last_version_is_not_usable(tmp_path, monkeypatch):
    drive = _Drive(tmp_path, monkeypatch, use_rsync=False)
    drive.run()

    def fail(source, target):
        raise OSError(errno.EEXIST, "File exists", str(target))

    monkeypatch.setattr(copy_backend, "hardlink_or_copy", fail)
    drive.copies.clear()
    assert drive.restored(drive.run()) == {"plain": "plain"}
    assert "plain" in drive.copies


def _items(*names: str) -> list[InventoryItem]:
    return [InventoryItem(name, Path("/source", name), 1, 1, stat.S_IFREG) for name in names]


def _folders(*names: str) -> list[FolderRecord]:
    return [FolderRecord(name, stat.S_IFDIR, 1) for name in names]


@pytest.fixture
def same_names(monkeypatch):
    """Let all drives see no difference between ``Name`` and ``name``, like exFAT."""
    tested: list[tuple[str, str]] = []

    def is_same_name(_test, one: str, two: str) -> bool:
        tested.append((one, two))
        one, two = (unicodedata.normalize("NFC", name).casefold() for name in (one, two))
        return one.rstrip(".") == two.rstrip(".")

    monkeypatch.setattr(drive_names._NameTest, "_is_same_name", is_same_name)
    return tested


@pytest.mark.parametrize(
    "files, folders, known, clashes",
    [
        (["Name", "name", "NAME", "other"], [], [], ["Name", "name"]),
        (["Name", "name", "NAME"], [], ["name"], ["NAME", "Name"]),
        (["Docs/a", "docs/a", "docs/b"], ["Docs", "docs"], [], ["docs/a"]),
        (["end", "end.", "end.."], [], [], ["end.", "end.."]),
        (["docs", "Docs/a"], ["Docs"], ["docs"], ["docs"]),
        (["a/name", "b/Name"], ["a", "b"], [], []),
        (["\u00c4", "\u00e4"], [], [], ["\u00e4"]),
        (["a\u0308", "\u00e4"], [], [], ["\u00e4"]),
        (["same", "same"], ["same"], [], []),
    ],
)
def test_one_file_of_each_name_is_stored(tmp_path, same_names, files, folders, known, clashes):
    found = find_clashes(_items(*files), _folders(*folders), tmp_path, known=known)

    assert [item.relpath for item in found] == clashes
    assert list(tmp_path.glob(".osbackup*")) == []  # the test files are gone


def test_the_drive_decides_which_names_are_the_same(tmp_path):
    (tmp_path / "test").touch()
    sees_no_difference = (tmp_path / "TEST").exists()
    (tmp_path / "test").unlink()
    found = find_clashes(_items("Name", "name", "a/x", "A/y"), [], tmp_path / "new" / "folder")

    assert [item.relpath for item in found] == (["name"] if sees_no_difference else [])
    assert list(tmp_path.glob(".osbackup*")) == []  # the test files are gone


def test_drive_is_only_asked_about_similar_names(tmp_path, same_names):
    def fail(drive: Path):
        raise AssertionError("no test needed")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(drive_names, "_NameTest", fail)
        assert find_clashes(_items("one", "two", "a/one"), _folders("a"), tmp_path) == []
    many = [f"{folder}/{number}" for folder in ("Docs", "docs") for number in range(50)]
    assert len(find_clashes(_items(*many), [], tmp_path)) == 50


@pytest.mark.skipif(sys.platform != "linux", reason="needs names that only differ in their case")
def test_second_file_with_the_same_name_is_reported(drive, same_names):
    drive.write("Name", "first")
    second = drive.write("name", "second")
    for dry_run in (True, False, False):
        result = drive.run(dry_run=dry_run)
        (warning,) = _warnings(result, "left out 1 file(s)")
        assert str(second) in warning
    assert drive.restored(result) == {"plain": "plain", "Name": "first"}
    assert drive.listed(result) == {"plain", "Name"}


@pytest.fixture
def snapshot(tmp_path) -> Path:
    (tmp_path / "snapshot").mkdir()
    return tmp_path / "snapshot"


def test_name_that_rsync_and_the_drive_cannot_even_look_up(tmp_path, monkeypatch, snapshot):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    item = _item(tmp_path, "file")
    lstat = Path.lstat

    def refuse(path: Path):
        if path == snapshot / "file":
            raise OSError(errno.EILSEQ, "Invalid character", str(path))
        return lstat(path)

    def refuse_copy(source, target, **options):
        raise OSError(errno.EILSEQ, "Invalid character", str(target))

    monkeypatch.setattr(Path, "lstat", refuse)
    monkeypatch.setattr(shutil, "copy2", refuse_copy)
    assert find_missed([item], snapshot).unstorable == [item]


@needs_links
def test_missed_file_is_never_stored_behind_a_link(tmp_path, snapshot):
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "file").write_text("x", encoding="utf-8")
    (tmp_path / "other").mkdir()
    (snapshot / "folder").symlink_to(tmp_path / "other")
    item = _item(tmp_path, "folder/file")

    assert find_missed([item], snapshot) == MissedFiles(gone=[item])
    assert list((tmp_path / "other").iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="needs the permissions of folders")
def test_missed_file_is_stored_in_a_folder_without_write_permission(tmp_path, snapshot):
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "file").write_text("x", encoding="utf-8")
    (snapshot / "folder").mkdir()
    (snapshot / "folder").chmod(0o555)

    assert find_missed([_item(tmp_path, "folder/file")], snapshot) == MissedFiles()
    assert (snapshot / "folder" / "file").read_text(encoding="utf-8") == "x"
    assert stat.S_IMODE((snapshot / "folder").stat().st_mode) == 0o555


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_missed_pipe_is_not_opened(tmp_path, snapshot):
    os.mkfifo(tmp_path / "pipe")
    item = _item(tmp_path, "pipe")

    assert find_missed([item], snapshot) == MissedFiles(unstorable=[item])


def test_long_messages_of_rsync_are_shortened(monkeypatch, caplog):
    messages = "\n".join(f"rsync: symlink number {number} failed" for number in range(1000))
    result = subprocess.CompletedProcess(["rsync"], 23, stdout="", stderr=messages)
    monkeypatch.setattr(rsync_backend, "run", lambda cmd, **options: result)
    with caplog.at_level(logging.WARNING, logger="operatingsystembackup"):
        run_rsync(["rsync"])

    assert "number 0 failed" in caplog.text
    assert "997 more" in caplog.text
    assert "number 500" not in caplog.text


@pytest.fixture(params=["ExFAT", "MS-DOS FAT32"])
def real_drive(request, tmp_path):
    """Mount a new disk image. Only macOS can do this without special rights."""
    image, folder = tmp_path / "image.dmg", tmp_path / "mounted"
    folder.mkdir()
    create = ["hdiutil", "create", "-size", "64m", "-fs", request.param, "-volname", "TEST"]
    subprocess.run([*create, str(image)], check=True, capture_output=True)
    attach = ["hdiutil", "attach", "-nobrowse", "-mountpoint", str(folder), str(image)]
    subprocess.run(attach, check=True, capture_output=True)
    yield folder
    subprocess.run(["hdiutil", "detach", "-force", str(folder)], check=True, capture_output=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs hdiutil")
@pytest.mark.parametrize("use_rsync", [False, True])
def test_real_drive(tmp_path, monkeypatch, real_drive, use_rsync):
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: use_rsync)
    source = tmp_path / "source"
    for name in ("plain", "what?", "a:b/file", 'quote"', "star*", "end.", "folder/file"):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(name, encoding="utf-8")
    (source / "link").symlink_to("plain")
    destination = LocalDriveDestination(real_drive, sources=[source])
    request = BackupRequest(
        destination_type="external",
        destination=real_drive,
        sources=[source],
        excludes=[],
        yes=True,
        incremental=True,
        platform="macos",
    )
    for number in range(2):
        result = run_backup(request, {}, adapter=MacOSAdapter())
        target = tmp_path / f"restored{number}"
        restore(destination, result.backup_id, target)
        for path in source.rglob("*"):
            if path.is_file():
                stored = target / "extra" / "source" / path.relative_to(source)
                # Some systems only store the name without the dot.
                names = (stored, stored.with_name(stored.name.rstrip(".")))
                is_right = any(x.is_file() and x.read_bytes() == path.read_bytes() for x in names)
                assert is_right or any(str(path) in warning for warning in result.warnings), path
        assert (target / "extra" / "source" / "folder" / "file").is_file()
