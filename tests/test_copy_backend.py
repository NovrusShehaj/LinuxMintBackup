"""The copy backend may only reuse a file that the parent snapshot really holds."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from operatingsystembackup.copy_backend import materialize
from operatingsystembackup.models import DiffResult
from operatingsystembackup.sources import walk_inventory

STAMP = 1_700_000_000


def _snapshot(tmp_path: Path, name: str) -> Path:
    """Build a snapshot in which the only source file is unchanged."""
    items, _skipped = walk_inventory([tmp_path / "source"], [], home=tmp_path / "home")
    diff = DiffResult(added=[], changed=[], deleted=[], unchanged=items)
    materialize(
        items,
        tmp_path / name,
        diff=diff,
        parent_root=tmp_path / "parent",
        kind="incremental",
    )
    return tmp_path / name / "extra" / "source" / "file.txt"


@pytest.fixture
def parent_file(tmp_path) -> Path:
    source = tmp_path / "source" / "file.txt"
    parent = tmp_path / "parent" / "extra" / "source" / "file.txt"
    for path in (source, parent):
        path.parent.mkdir(parents=True)
    source.write_text("right", encoding="utf-8")
    os.utime(source, (STAMP, STAMP))
    return parent


def test_matching_file_is_reused(tmp_path, parent_file):
    parent_file.write_text("right", encoding="utf-8")
    os.utime(parent_file, (STAMP + 1, STAMP + 1))  # FAT rounds the time
    assert _snapshot(tmp_path, "new").samefile(parent_file)


def test_other_file_with_the_same_size_is_not_reused(tmp_path, parent_file):
    parent_file.write_text("wrong", encoding="utf-8")
    os.utime(parent_file, (STAMP + 60, STAMP + 60))
    assert _snapshot(tmp_path, "new").read_text(encoding="utf-8") == "right"


def test_symlink_in_place_of_the_file_is_not_reused(tmp_path, parent_file):
    try:
        parent_file.symlink_to("file.txt")
    except OSError:
        pytest.skip("symlinks are not available")
    restored = _snapshot(tmp_path, "new")
    assert not restored.is_symlink()
    assert restored.read_text(encoding="utf-8") == "right"
