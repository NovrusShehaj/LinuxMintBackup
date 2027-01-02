"""Every source needs its own place in a backup, or sources overwrite each other."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

import pytest

from operatingsystembackup import backup_engine, sources as sources_module
from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.local import LocalDriveDestination
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore
from operatingsystembackup.rsync_backend import RsyncCapabilities, probe, sync_sources
from operatingsystembackup.sources import (
    classify_source,
    source_prefixes,
    source_subdirs,
    walk_inventory,
)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _texts(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in root.rglob("*.txt")
        if path.is_file()
    }


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")


@pytest.fixture(params=["zip", "copy", "rsync"])
def backend(request, monkeypatch):
    use_rsync = request.param == "rsync"
    if use_rsync and (os.name == "nt" or not probe().available):
        pytest.skip("rsync is not available")
    monkeypatch.setattr(backup_engine, "_use_rsync", lambda adapter: use_rsync)
    return request.param


def _backup(backend: str, directory: Path, sources: list[Path]):
    is_zip = backend == "zip"
    directory.mkdir(exist_ok=True)
    request = BackupRequest(
        destination_type="zip-home" if is_zip else "external",
        destination=None if is_zip else directory,
        sources=sources,
        excludes=[],
        yes=True,
        incremental=True,
        zip_dir=directory if is_zip else None,
        platform="macos",
    )
    destination_type = ZipHomeDestination if is_zip else LocalDriveDestination
    result = run_backup(request, {}, adapter=MacOSAdapter())
    return result, destination_type(directory, sources=sources)


def test_unique_source_names_keep_their_prefix(tmp_path):
    home = tmp_path / "home"
    sources = [home, home / "Documents", tmp_path / "one" / "docs", tmp_path / "data"]
    assert source_prefixes(sources, home=home) == ["home", "home", "extra/docs", "extra/data"]
    assert source_subdirs(sources, home=home) == [
        "home",
        "home/Documents",
        "extra/docs",
        "extra/data",
    ]


@pytest.mark.parametrize("other", ["docs", "Docs"])
def test_clashing_source_names_get_their_own_prefix(tmp_path, other):
    first, second = tmp_path / "one" / "docs", tmp_path / "two" / other
    prefixes = source_prefixes([first, second], home=tmp_path / "home")
    assert len({prefix.casefold() for prefix in prefixes}) == 2
    assert [PurePosixPath(prefix).name for prefix in prefixes] == ["docs", other]
    assert prefixes[0].startswith("extra/one-")
    assert prefixes[1].startswith("extra/two-")
    # The order of the sources must not swap their places in the next backup.
    assert source_prefixes([second, first], home=tmp_path / "home") == prefixes[::-1]


def test_same_source_listed_twice_is_not_a_clash(tmp_path):
    source = tmp_path / "docs"
    assert source_prefixes([source, source], home=tmp_path / "home") == ["extra/docs"] * 2


def test_source_reached_through_a_symlink_keeps_its_subfolders(tmp_path):
    _write(tmp_path / "real" / "docs", {"a/same.txt": "a", "b/same.txt": "b"})
    _symlink(tmp_path / "link", tmp_path / "real")
    items, _skipped = walk_inventory(
        [tmp_path / "link" / "docs"], [], home=tmp_path / "home"
    )
    assert [item.relpath for item in items] == [
        "extra/docs/a/same.txt",
        "extra/docs/b/same.txt",
    ]


def test_rsync_never_syncs_two_sources_into_one_folder(tmp_path):
    home = tmp_path / "home"
    sources = [
        home / "Documents",
        home / "Pictures",
        tmp_path / "one" / "docs",
        tmp_path / "two" / "docs",
    ]
    for source in sources:
        source.mkdir(parents=True)
    caps = RsyncCapabilities(
        available=True, binary="/usr/bin/rsync", variant="gnu", delete=True, dry_run=True
    )
    commands = sync_sources(
        sources, tmp_path / "snapshot", [], dry_run=True, caps=caps, home=home
    )
    assert all("--delete" in command for command in commands)
    assert len({command[-1] for command in commands}) == len(sources)
    assert commands[0][-1] == str(tmp_path / "snapshot" / "home" / "Documents")


def test_every_source_is_restored(tmp_path, backend):
    home = Path.home()
    files = {
        home / "Documents": {"same.txt": "documents", "sub/a.txt": "a"},
        home / "Pictures": {"same.txt": "pictures!"},
        tmp_path / "one" / "docs": {"same.txt": "one", "only-one.txt": "only one"},
        tmp_path / "two" / "docs": {"same.txt": "second", "only-two.txt": "only two"},
    }
    for source, content in files.items():
        _write(source, content)
    notes = [tmp_path / name / "notes.txt" for name in ("three", "four")]
    for note in notes:
        _write(note.parent, {note.name: note.parent.name})

    result, destination = _backup(backend, tmp_path / "dest", [*files, *notes])
    manifest = restore(destination, result.backup_id, tmp_path / "restored")
    restored = _texts(tmp_path / "restored")
    expected = [text for content in files.values() for text in content.values()]
    assert sorted(restored.values()) == sorted([*expected, "three", "four"])
    # The manifest must describe the files where they really are.
    assert {str(PurePosixPath(record.path)) for record in manifest.files} == set(restored)


@pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
def test_backups_with_the_old_layout_can_be_continued(tmp_path, backend, monkeypatch):
    sources = [tmp_path / "one" / "docs", tmp_path / "two" / "docs"]
    _write(sources[0], {"same.txt": "one", "old.txt": "old"})
    _write(sources[1], {"same.txt": "second"})
    with monkeypatch.context() as patch:
        # Before the fix, every source simply used the prefix of its own name.
        patch.setattr(
            sources_module,
            "source_prefixes",
            lambda items, home=None: [classify_source(item, home=home)[0] for item in items],
        )
        old, _destination = _backup(backend, tmp_path / "dest", sources)

    (sources[0] / "old.txt").unlink()
    new, destination = _backup(backend, tmp_path / "dest", sources)
    assert new.kind == "incremental"
    assert new.parent_id == old.backup_id
    restore(destination, new.backup_id, tmp_path / "new")
    assert sorted(_texts(tmp_path / "new").values()) == ["one", "second"]
    restore(destination, old.backup_id, tmp_path / "old")
    assert _texts(tmp_path / "old")


@pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
@pytest.mark.parametrize("old_backups", [1, 2, 3])
def test_old_backup_does_not_provide_the_file_of_another_source(
    tmp_path, backend, old_backups, monkeypatch
):
    sources = [tmp_path / "one" / "docs", tmp_path / "two" / "docs"]
    for number, source in enumerate(sources):
        # The files have the same size, so only the time tells them apart.
        _write(source, {"same.txt": f"text {number}"})
        os.utime(source / "same.txt", (1_700_000_000 + number * 60,) * 2)
    with monkeypatch.context() as patch:
        patch.setattr(
            sources_module,
            "source_prefixes",
            lambda items, home=None: [classify_source(item, home=home)[0] for item in items],
        )
        for _ in range(old_backups):
            _backup(backend, tmp_path / "dest", sources)

    # The remaining source has a unique name now, so it uses the old path.
    for number, source in enumerate(sources):
        new, destination = _backup(backend, tmp_path / "dest", [source])
        restore(destination, new.backup_id, tmp_path / f"new-{number}")
        assert _texts(tmp_path / f"new-{number}") == {
            "extra/docs/same.txt": f"text {number}"
        }
