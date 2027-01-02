"""Backups with many files or many earlier backups are fast, and nothing else changes."""

from __future__ import annotations

import fnmatch
import os
import sys
from pathlib import Path

import pytest

from operatingsystembackup import sources as sources_module
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations import zip_home
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.fsutil import is_relative_to, resolve_path
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.sources import ExcludeRules, walk_inventory


def _is_excluded(path: Path, home: Path, excludes: list[str], dest: Path | None) -> bool:
    """The rules for excludes, written in a simple and slow way."""
    resolved = resolve_path(path)
    if dest is not None and is_relative_to(resolved, dest):
        return True
    for raw in filter(None, excludes):
        pattern = str(Path(raw).expanduser()) if raw.startswith("~") else raw
        inside = path.relative_to(home)
        if any(fnmatch.fnmatch(name, pattern) for name in inside.parts):
            return True
        if "/" not in pattern and "\\" not in pattern:
            if pattern.startswith("*") and fnmatch.fnmatch(f"/{inside.as_posix()}", pattern):
                return True
            continue
        if not any(ch in pattern for ch in "*?[]") and is_relative_to(resolved, Path(pattern)):
            return True
        if fnmatch.fnmatch(str(resolved), pattern):
            return True
        if fnmatch.fnmatch(resolved.as_posix(), pattern.replace("\\", "/")):
            return True
        ends = pattern.split("/")
        if len(ends) > 1 and not Path(pattern).anchor:
            if all(map(fnmatch.fnmatch, resolved.parts[-len(ends) :], ends)):
                return True
    return False


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    for name in (
        "docs/a.txt",
        "docs/b.TMP",
        "docs/inner/c.tmp",
        "docs/inner/node_modules/d",
        "Cache/e",
        "project/node_modules/f/g.txt",
        "project/[br]/h",
        "project/caf\u00e9/i",
        "j",
    ):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(name, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(home / "docs")
    return home


EXCLUDES = [
    [],
    [""],
    ["*.tmp"],
    ["*.txt", "j"],
    ["node_modules"],
    ["*/node_modules/*"],
    ["*/inner"],
    ["cache"],
    ["C*"],
    ["?"],
    ["[ab].*"],
    ["[br]"],
    ["["],
    ["caf?"],
    ["caf\u00e9"],
    ["docs"],
    ["docs/*"],
    ["docs/inner"],
    ["project/?af*"],
    ["inner"],
    ["~/docs/inner"],
    ["~/docs/inner/"],
    ["~"],
    ["*"],
    ["home"],
    ["*hom*"],
    ["*hom*.txt"],
    ["*o*.t?t"],
    ["[!a]*"],
    ["{home}/project"],
    ["{home}/project/"],
    ["{home}/proj"],
    ["{home}/*/inner/*"],
    ["{home}\\docs\\a.txt"],
    ["*\\inner\\*"],
]


@pytest.mark.parametrize("excludes", EXCLUDES, ids=repr)
@pytest.mark.parametrize("dest", [None, "project", "docs/inner", "elsewhere"])
def test_excludes_have_not_changed(home, excludes, dest):
    excludes = [pattern.replace("{home}", str(home)) for pattern in excludes]
    target = home / dest if dest else None
    items, _skipped = walk_inventory([home], excludes, dest=target)

    def listed(path: Path) -> bool:
        # A folder that is excluded is not entered.
        below_home = [path, *path.relative_to(home).parents]
        return not any(_is_excluded(home / part, home, excludes, target) for part in below_home[:-1])

    expected = {path for path in home.rglob("*") if path.is_file() and listed(path)}
    assert {item.abs_path for item in items} == {resolve_path(path) for path in expected}
    rules = ExcludeRules(excludes, dest=target)
    for path in home.rglob("*"):
        if path.parent != home and not listed(path.parent):
            continue  # files in an excluded folder are not checked
        place = path.relative_to(home.parent).parts
        assert rules.match(path, place) == _is_excluded(path, home, excludes, target), path


@pytest.mark.skipif(os.name == "nt", reason="links need special rights on Windows")
def test_link_is_excluded_if_its_target_is(home):
    os.symlink(home / "docs" / "a.txt", home / "project" / "to-docs")
    os.symlink(home / "j", home / "docs" / "to-j")
    os.symlink(home / "docs" / "inner", home / "project" / "to-inner")

    def links(*excludes: str) -> set[str]:
        items, _skipped = walk_inventory([home], list(excludes))
        return {item.abs_path.name for item in items if item.is_symlink}

    assert links() == {"to-docs", "to-j"}
    assert links(str(home / "docs")) == set()
    assert links(str(home / "j")) == {"to-docs"}
    assert links("a.txt") == {"to-j"}
    assert links("to-*") == set()
    # The source itself is in an excluded folder, and only this link leads out of it.
    items, _skipped = walk_inventory([home / "docs"], [str(home / "docs")])
    assert [item.abs_path.name for item in items] == ["to-j"]


@pytest.mark.skipif(sys.platform != "win32", reason="junctions only exist on Windows")
def test_junction_to_an_excluded_folder(home):
    import _winapi

    _winapi.CreateJunction(str(home / "docs" / "inner"), str(home / "project" / "junction"))
    items, _skipped = walk_inventory([home], [str(home / "docs" / "inner")])
    assert not [item.relpath for item in items if "junction" in item.relpath]


def test_paths_are_not_resolved_for_every_file(home, monkeypatch):
    for number in range(300):
        (home / "docs" / f"file-{number}").write_text("x", encoding="utf-8")
    calls: list[object] = []
    resolve = resolve_path

    def count(path):
        calls.append(path)
        return resolve(path)

    monkeypatch.setattr(sources_module, "resolve_path", count)
    items, _skipped = walk_inventory([home], ["*.bak", "~/nothing", str(home / "other")])
    assert len(items) == 309
    assert len(calls) < 100


class Zips:
    def __init__(self, tmp_path: Path, home: Path) -> None:
        self.source = home / "docs"
        self.folder = tmp_path / "zips"
        self.destination = ZipHomeDestination(self.folder, sources=[self.source])

    def run(self):
        request = BackupRequest(
            destination_type="zip-home",
            destination=None,
            sources=[self.source],
            excludes=[],
            yes=True,
            incremental=True,
            zip_dir=self.folder,
            platform="macos",
        )
        return run_backup(request, {}, adapter=MacOSAdapter())


def test_only_the_wanted_zip_is_read(tmp_path, home, monkeypatch):
    zips = Zips(tmp_path, home)
    results = [zips.run() for _number in range(4)]
    read: list[Path] = []
    original = zip_home.read_zip_manifest

    def note(archive):
        read.append(archive)
        return original(archive)

    monkeypatch.setattr(zip_home, "read_zip_manifest", note)
    for result in results:
        manifest = zips.destination.open_manifest(result.backup_id)
        assert manifest.backup_id == result.backup_id
        assert zips.destination.locate(result.backup_id) == result.destination
    assert read == [result.destination for result in results for _call in range(2)]


def test_renamed_zip_is_found(tmp_path, home):
    zips = Zips(tmp_path, home)
    first, second = zips.run(), zips.run()
    swapped = zips.folder / f"my-{second.backup_id}.zip"
    first.destination.rename(swapped)
    second.destination.rename(zips.folder / "renamed.zip")
    assert zips.destination.locate(first.backup_id) == swapped
    assert zips.destination.locate(second.backup_id) == zips.folder / "renamed.zip"
    assert zips.destination.locate("00000000") is None
