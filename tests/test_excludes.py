"""Excludes work in the same way for every type of backup, also if they start with ``~``."""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

import pytest

from operatingsystembackup import backup_engine, rsync_backend
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.errors import OSBackupError
from operatingsystembackup.incremental import load_parent_chain, reconstruct_inventory
from operatingsystembackup.models import BackupRequest, MissedFiles
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import RsyncCapabilities, probe, sync_sources
from operatingsystembackup.sources import expand_excludes, walk_inventory

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows does not allow these names")
FILES = {"Downloads/big", "docs/a.txt", "docs/b.tmp", "docs/~$a.docx", "docs/inner/c.txt", "~t"}


class Backup:
    def __init__(self, tmp_path: Path, monkeypatch, kind: str) -> None:
        self.home = tmp_path / "me"
        self.kind = kind
        self.root = tmp_path / "backups"
        self.target = tmp_path / "out"
        self.root.mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("USERPROFILE", str(self.home))
        monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: kind == "rsync")
        for name in FILES:
            self.add(name)

    def add(self, name: str) -> None:
        (self.home / name).parent.mkdir(parents=True, exist_ok=True)
        (self.home / name).write_text(name, encoding="utf-8")

    def run(self, *excludes: str, dry_run: bool = False):
        is_zip = self.kind == "zip"
        request = BackupRequest(
            destination_type="zip-home" if is_zip else "external",
            destination=None if is_zip else self.root,
            sources=[self.home],
            excludes=[text.replace("{home}", str(self.home)) for text in excludes],
            yes=True,
            incremental=True,
            dry_run=dry_run,
            zip_dir=self.root if is_zip else None,
            platform="macos",
        )
        return run_backup(request, {}, adapter=MacOSAdapter())

    def left_out(self, *excludes: str) -> set[str]:
        """Return what is missing in a new backup, and check that its list is correct."""
        result = self.run(*excludes)
        kind = ZipHomeDestination if self.kind == "zip" else LocalDriveDestination
        destination = kind(self.root, sources=[self.home])
        restore(destination, result.backup_id, self.target)
        home = self.target / "home"
        stored = {path.relative_to(home).as_posix() for path in home.rglob("*") if path.is_file()}
        chain = load_parent_chain(result.backup_id, destination.open_manifest)
        assert {f"home/{name}" for name in stored} == set(reconstruct_inventory(chain))
        files = [path for path in self.home.rglob("*") if path.is_file()]
        return {path.relative_to(self.home).as_posix() for path in files} - stored


@pytest.fixture(params=["zip", "copy", "rsync"])
def backup(tmp_path, monkeypatch, request) -> Backup:
    if request.param == "rsync" and (os.name == "nt" or not probe().available):
        pytest.skip("rsync is not available")
    return Backup(tmp_path, monkeypatch, request.param)


@pytest.fixture
def rsync(tmp_path, monkeypatch) -> Backup:
    if os.name == "nt" or not probe().available:
        pytest.skip("rsync is not available")
    return Backup(tmp_path, monkeypatch, "rsync")


@pytest.mark.parametrize(
    "exclude, expected",
    [
        ("~$*", {"docs/~$a.docx"}),
        ("~t", {"~t"}),
        ("~*", {"docs/~$a.docx", "~t"}),
        ("~/~t", {"~t"}),
        ("~/Downloads", {"Downloads/big"}),
        ("~/Downloads/", {"Downloads/big"}),
        ("~/docs/inner", {"docs/inner/c.txt"}),
        ("~/docs/*.tmp", {"docs/b.tmp"}),
        ("~/docs/~$*", {"docs/~$a.docx"}),
        ("~", FILES),
        ("{home}/Downloads", {"Downloads/big"}),
        ("*/docs/*.t?t", {"docs/a.txt", "docs/inner/c.txt"}),
        ("*.tmp", {"docs/b.tmp"}),
        ("docs/inner", {"docs/inner/c.txt"}),
        ("docs/inner/", {"docs/inner/c.txt"}),
        (os.path.join("docs", "inner"), {"docs/inner/c.txt"}),
        ("inner/", {"docs/inner/c.txt"}),
        ("docs/*.txt", {"docs/a.txt"}),
        ("docs/**/*.txt", {"docs/inner/c.txt"}),
        ("docs/**", {name for name in FILES if name.startswith("docs/")}),
        ("docs/~$*", {"docs/~$a.docx"}),
        ("me/Downloads", {"Downloads/big"}),
        ("me/big", set()),
        ("ocs/inner", set()),
        ("Downloads/big", {"Downloads/big"}),
        ("Downloads/big/", set()),
        ("~t/", set()),
        ("/docs", set()),
        ("/docs/inner", set()),
        ("/Downloads/", set()),
        ("- docs", set()),
        ("d**t", set()),
        ("Down**", {"Downloads/big"}),
    ],
)
def test_exclude_is_left_out_of_the_backup(backup, exclude, expected):
    assert backup.left_out(exclude) == expected


def test_default_excludes_are_left_out(backup, monkeypatch):
    """The cache and the trash are full paths, which rsync did not exclude before."""
    for name in (".cache/a", ".local/share/Trash/b", ".local/share/c"):
        backup.add(name)
    defaults = [str(backup.home / ".cache"), str(backup.home / ".local" / "share" / "Trash")]
    monkeypatch.setattr(MacOSAdapter, "default_excludes", lambda self: defaults)
    assert backup.left_out() == {".cache/a", ".local/share/Trash/b"}


def test_new_exclude_is_not_kept_from_the_last_backup(backup):
    assert backup.left_out() == set()
    if backup.target.exists():
        backup.target.rename(backup.target.with_name("first"))
    assert backup.left_out("~/Downloads", "~$*") == {"Downloads/big", "docs/~$a.docx"}


@pytest.mark.skipif(os.name == "nt", reason="links need special rights on Windows")
def test_link_into_an_excluded_folder_is_left_out(rsync):
    os.symlink(rsync.home / "Downloads" / "big", rsync.home / "docs" / "link")
    result = rsync.run("~/Downloads")
    assert not os.path.lexists(result.destination / "home" / "docs" / "link")
    assert (result.destination / "home" / "docs" / "a.txt").is_file()


@posix_only
@pytest.mark.parametrize("name", ["!", "+ docs", "- docs", "#recycle", ";a", "-d", "[", "a**b"])
def test_name_that_is_a_command_for_rsync(backup, name):
    """These names have another meaning for rsync, which also changed the other excludes."""
    backup.add(name)
    backup.add(f"inner/{name}/file")
    assert backup.left_out("Downloads", name) == {"Downloads/big", name, f"inner/{name}/file"}


def _find_missed_of_an_older_version(items, snapshot: Path) -> MissedFiles:
    return MissedFiles(gone=[item for item in items if not (snapshot / item.relpath).exists()])


def test_file_that_was_missing_is_added_to_the_next_backup(rsync, monkeypatch):
    """Earlier versions left out ``Downloads`` in the source for this exclude."""
    with monkeypatch.context() as patch:
        patch.setattr(backup_engine, "excludes_for_rsync", list)
        patch.setattr(backup_engine, "find_missed", _find_missed_of_an_older_version)
        first = rsync.run("/Downloads")
    assert not (first.destination / "home" / "Downloads" / "big").exists()
    second = rsync.run("/Downloads")
    assert second.kind == "incremental"
    assert second.counts["added"] == 1
    assert (second.destination / "home" / "Downloads" / "big").is_file()


def test_end_of_a_path_is_excluded_in_every_folder(backup):
    for name in ("a/docs/inner/one", "b/c/docs/inner/two", "b/inner/three", "docs-inner/four"):
        backup.add(name)
    expected = {"docs/inner/c.txt", "a/docs/inner/one", "b/c/docs/inner/two"}
    assert backup.left_out("docs/inner") == expected


def test_two_stars_match_several_folders(backup):
    for name in ("a/one/file", "a/one/two/file", "a/one/two/three/file", "a/file", "b/one/file"):
        backup.add(name)
    expected = {"a/one/file", "a/one/two/file", "a/one/two/three/file"}
    assert backup.left_out("a/**/file") == expected


def test_full_path_is_not_the_end_of_a_path(tmp_path):
    (tmp_path / "me" / "docs" / "inner").mkdir(parents=True)
    (tmp_path / "me" / "docs" / "inner" / "file").write_text("x", encoding="utf-8")
    items, _skipped = walk_inventory([tmp_path / "me"], ["/docs/inner", "/inner/"])
    assert [item.abs_path.name for item in items] == ["file"]


@pytest.fixture
def photos(tmp_path, monkeypatch) -> Path:
    photos = tmp_path / "media" / "disk" / "photos"
    for name in ("2026/a.jpg", "b.jpg", "media/c.jpg", "my-disk/d.jpg"):
        (photos / name).parent.mkdir(parents=True, exist_ok=True)
        (photos / name).write_text(name, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "me"))
    return photos


def _listed(source: Path, *excludes: str) -> tuple[set[str], bool]:
    """Return the listed files, and whether the excludes leave out the whole source."""
    emptied: list[Path] = []
    items, _skipped = walk_inventory([source], list(excludes), emptied=emptied)
    assert emptied in ([], [source])
    return {item.abs_path.relative_to(source).as_posix() for item in items}, bool(emptied)


PHOTOS = {"2026/a.jpg", "b.jpg", "media/c.jpg", "my-disk/d.jpg"}


@pytest.mark.parametrize(
    "exclude, expected",
    [
        ("media", {"media/c.jpg"}),
        ("m?dia", {"media/c.jpg"}),
        ("disk", set()),
        ("photos", set()),
        ("*disk*", {"my-disk/d.jpg"}),
        ("*disk*.jpg", {"my-disk/d.jpg"}),
        ("*photo*.jpg", set()),
        ("[!2]*", PHOTOS),
        ("[!b]*", PHOTOS - {"b.jpg"}),
    ],
)
@pytest.mark.parametrize("folder", ["", "media", "media/disk", "media/disk/photos"])
def test_name_only_counts_below_the_source(photos, tmp_path, monkeypatch, folder, exclude, expected):
    """The result also does not depend on the folder in which the program was started."""
    monkeypatch.chdir(tmp_path / folder)
    assert _listed(photos, exclude) == (PHOTOS - expected, expected == PHOTOS)


def test_relative_path_does_not_exclude_the_source(photos, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert _listed(photos, "media/disk") == (PHOTOS, False)
    assert _listed(photos, "media/disk/photos") == (PHOTOS, False)
    assert _listed(photos, "media/disk/photos/2026") == (PHOTOS - {"2026/a.jpg"}, False)


@pytest.mark.parametrize("exclude", ["{media}", "{media}/*", "{media}/disk/photos", "*/media/*", "*"])
def test_source_that_is_covered_is_reported(photos, tmp_path, exclude):
    exclude = exclude.replace("{media}", str(tmp_path / "media"))
    assert _listed(photos, exclude) == (set(), True)


def test_only_excluded_sources_are_reported(photos, tmp_path):
    empty = tmp_path / "empty"
    other = tmp_path / "other"
    for folder in (empty, other):
        folder.mkdir()
    (other / "file").write_text("x", encoding="utf-8")
    emptied: list[Path] = []
    excludes = [str(photos.parent), "nothing"]
    walk_inventory([other, photos, empty], excludes, emptied=emptied)
    assert emptied == [photos]


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="only a normal user can be locked out"
)
def test_unreadable_folder_is_not_reported_as_excluded(tmp_path):
    source = tmp_path / "data"
    (source / "locked").mkdir(parents=True)
    (source / "file.tmp").write_text("x", encoding="utf-8")
    (source / "locked").chmod(0)
    try:
        assert _listed(source, "*.tmp") == (set(), False)
    finally:
        (source / "locked").chmod(0o755)
    assert _listed(source, "*.tmp") == (set(), True)


def test_warning_if_a_whole_source_is_left_out(backup):
    """Without the warning, the backup looks fine, but all files are deleted in it."""
    assert not [text for text in backup.run("Downloads", "me").warnings if "exclude" in text]
    result = backup.run("~")
    (warning,) = [text for text in result.warnings if "exclude" in text]
    assert "all files of 1 source(s) are left out" in warning
    assert str(backup.home) in warning
    assert result.counts["deleted"] == len(FILES) - 1


@pytest.mark.skipif(os.name == "nt", reason="links need special rights on Windows")
def test_link_to_another_place(photos, tmp_path):
    """The names in the path of a target only count if they are not a part of the source path.

    The file behind a link is stored in ZIP backups, so an excluded folder like
    ``private`` must still leave the link out.
    """
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "file").write_text("x", encoding="utf-8")
    os.symlink(tmp_path / "private" / "file", photos / "outside")
    os.symlink(photos / "media" / "c.jpg", photos / "inside")
    os.symlink(photos, photos / "2026" / "self")
    assert _listed(photos, "media")[0] == {"2026/a.jpg", "b.jpg", "my-disk/d.jpg", "outside"}
    assert _listed(photos, "private")[0] == PHOTOS | {"inside"}
    assert _listed(photos, "photos")[0] == PHOTOS | {"inside", "outside"}
    assert _listed(photos, "?")[0] == PHOTOS | {"inside", "outside"}
    assert _listed(photos, tmp_path.name)[0] == PHOTOS | {"inside", "outside"}
    assert _listed(photos, str(tmp_path / "private"))[0] == PHOTOS | {"inside"}
    # The folder "media" in the source is also excluded with a pattern for the full path.
    assert _listed(photos, "*/media")[0] == PHOTOS - {"media/c.jpg"} | {"outside"}


def test_source_can_be_in_an_excluded_folder(tmp_path):
    """``docs/private`` is not backed up with ``me``, but its folder ``work`` is its own source."""
    home = tmp_path / "me"
    work = home / "docs" / "private" / "work"
    work.mkdir(parents=True)
    for folder in (home, work, work.parent):
        (folder / "file").write_text("x", encoding="utf-8")
    items, _skipped = walk_inventory([home, work], ["docs/private"], home=home)
    assert {item.abs_path for item in items} == {home / "file", work / "file"}
    if os.name != "nt":
        os.symlink("file", work / "link")
        items, _skipped = walk_inventory([home, work], ["docs/private"], home=home)
        assert work / "link" in {item.abs_path for item in items}


@pytest.mark.skipif(os.name == "nt", reason="links need special rights on Windows")
def test_links_and_the_end_of_a_path(tmp_path):
    home = tmp_path / "me"
    for name in ("docs/private/deep/file", "other/file"):
        (home / name).parent.mkdir(parents=True)
        (home / name).write_text("x", encoding="utf-8")
    os.symlink(home / "docs" / "private" / "deep" / "file", home / "into")
    os.symlink(home / "other" / "file", home / "docs" / "link")
    os.symlink("missing", home / "docs" / "broken")

    def links(*excludes: str) -> set[str]:
        items, _skipped = walk_inventory([home], list(excludes), home=home)
        return {item.abs_path.name for item in items if item.is_symlink}

    assert links() == {"into", "link", "broken"}
    assert links("docs/private") == {"link", "broken"}
    assert links("private/") == {"link", "broken"}
    assert links("docs/link", "docs/broken") == {"into"}
    assert links("link/", "broken/", "deep/file/") == {"into", "link", "broken"}
    assert links("other/file") == {"into", "broken"}


@pytest.mark.skipif(os.name == "nt", reason="links need special rights on Windows")
def test_link_to_a_folder_is_not_a_folder(rsync):
    (rsync.home / "other").mkdir()
    link = rsync.home / "docs" / "link"
    os.symlink(rsync.home / "other", link)
    assert os.path.lexists(rsync.run("docs/link/").destination / "home" / "docs" / "link")
    assert not os.path.lexists(rsync.run("docs/link").destination / "home" / "docs" / "link")


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="only a normal user can be locked out"
)
def test_folder_that_cannot_be_searched_does_not_stop_the_backup(tmp_path):
    home = tmp_path / "me"
    (home / "locked" / "build").mkdir(parents=True)
    (home / "locked" / "file").write_text("x", encoding="utf-8")
    (home / "locked").chmod(0o444)
    try:
        items, skipped = walk_inventory([home], ["build/", "locked/file/"], home=home)
    finally:
        (home / "locked").chmod(0o755)
    assert items == []
    assert skipped > 0


def test_relative_destination_is_not_a_pattern(backup, tmp_path, monkeypatch):
    """Only the destination is left out, and not each folder with the same name."""
    backup.add("docs/backups/file")
    monkeypatch.chdir(tmp_path)
    backup.root = Path("backups")
    assert backup.left_out() == set()


@posix_only
@pytest.mark.parametrize(
    "name, similar",
    [
        ("[ab]", "a"),
        ("x*y", "x-y"),
        ("what?", "whats"),
        ("back\\slash", "backslash"),
        ("back\\sl*sh", "back\\slash"),
        ("# comment", "comment"),
        ("- minus", "minus"),
        ("two\nlines", "two"),
        ("end ", "end"),
        ("***", "star"),
        ("caf\u00e9", "cafe"),
    ],
)
def test_only_the_exact_path_is_left_out(rsync, tmp_path, name, similar):
    source = tmp_path / "data"
    for folder in (name, similar, f"below/{name}", f"below/{similar}"):
        (source / folder).mkdir(parents=True)
        (source / folder / "file").write_text("x", encoding="utf-8")
    snapshot = tmp_path / "snapshot"
    sync_sources([source], snapshot, [], excluded=[source / name, source / "below" / name / "file"])
    stored = snapshot / "extra" / "data"
    files = {path.parent.relative_to(stored).as_posix() for path in stored.rglob("file")}
    assert files == {similar, f"below/{similar}"}


def test_backup_has_no_files_of_its_own(rsync, monkeypatch):
    """The folder for temporary files can be a part of the source."""
    temporary = rsync.home / "tmp"
    temporary.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temporary))
    result = rsync.run("~/Downloads")
    stored = result.destination / "home"
    files = {path.relative_to(stored).as_posix() for path in stored.rglob("*") if path.is_file()}
    assert files == FILES - {"Downloads/big"}
    assert list(temporary.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="rsync is only used on Linux and macOS")
def test_list_is_used_again_without_extended_attributes(tmp_path, monkeypatch):
    """rsync runs a second time if it cannot store extended attributes."""
    calls: list[tuple[bool, bytes | None]] = []

    def run_rsync(cmd, *, allow_partial=True, stdin=None):
        calls.append(("-X" in cmd and "--exclude-from=-" in cmd, stdin))
        if "-X" in cmd:
            raise OSBackupError("no extended attributes")
        assert "--exclude-from=-" in cmd

    monkeypatch.setattr(rsync_backend, "run_rsync", run_rsync)
    caps = RsyncCapabilities(available=True, binary="rsync", xattrs=True)
    sync_sources([tmp_path], tmp_path / "snapshot", [], caps=caps, excluded=[tmp_path / "a"])
    assert calls == [(True, b"/a\0"), (False, b"/a\0")]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="macOS only allows UTF-8 names")
def test_name_that_is_not_text_is_left_out(rsync, tmp_path):
    source = tmp_path / "data"
    for name in (b"old-\xe9", b"old-\xe8"):
        folder = source / os.fsdecode(name)
        folder.mkdir(parents=True)
        (folder / "file").write_text("x", encoding="utf-8")
    sync_sources(
        [source], tmp_path / "snapshot", [], excluded=[source / os.fsdecode(b"old-\xe9")]
    )
    stored = os.listdir(os.fsencode(tmp_path / "snapshot" / "extra" / "data"))
    assert stored == [b"old-\xe8"]


def test_rsync_only_gets_the_paths_that_it_needs(rsync):
    """A list with thousands of temporary files would make rsync slow."""

    def listed(*excludes: str) -> set[str]:
        excluded: list[Path] = []
        walk_inventory([rsync.home], expand_excludes(list(excludes)), excluded=excluded)
        return {path.relative_to(rsync.home).as_posix() for path in excluded}

    assert listed("*.tmp", "inner", "~$*") == set()
    assert listed("*.tmp", "~/Downloads") == {"Downloads"}
    assert listed("?t") == {"~t"}


def test_dry_run_shows_the_exact_paths(rsync, monkeypatch):
    messages: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append(record.getMessage())
    logger = logging.getLogger("operatingsystembackup")
    monkeypatch.setattr(logger, "handlers", [handler])
    level = logger.level
    logger.setLevel(logging.INFO)
    try:
        rsync.run("~/Downloads", dry_run=True)
    finally:
        logger.setLevel(level)
    (message,) = [text for text in messages if "would also exclude" in text]
    assert re.search(r"1 path\(s\) exactly: \S+Downloads$", message)
    (command,) = [text for text in messages if "would run" in text]
    assert "Downloads" not in command


def test_home_of_another_user(tmp_path, monkeypatch):
    folders = {"~": tmp_path / "me", "~other": tmp_path / "other", "~gone": tmp_path / "gone"}
    (tmp_path / "other").mkdir()

    def expanduser(path: Path) -> Path:
        first, *rest = path.parts
        if first.startswith("~") and first not in folders:
            raise RuntimeError("Could not determine home directory.")
        return folders.get(first, Path(first)).joinpath(*rest)

    monkeypatch.setattr(Path, "expanduser", expanduser)
    assert expand_excludes(["~/a", "~other/a", "~gone/a", "~nobody/a", "~$*", "a~"]) == [
        str(tmp_path / "me" / "a"),
        str(tmp_path / "other" / "a"),
        "~gone/a",
        "~nobody/a",
        "~$*",
        "a~",
    ]
