from __future__ import annotations

import pytest

from operatingsystembackup.rsync_backend import (
    RsyncCapabilities,
    build_command,
    gnu_rsync_available,
    probe,
)


def _gnu_caps() -> RsyncCapabilities:
    return RsyncCapabilities(
        available=True,
        binary="/usr/bin/rsync",
        variant="gnu",
        acls=True,
        xattrs=True,
        numeric_ids=True,
        link_dest=True,
        dry_run=True,
        one_file_system=True,
        hardlinks=True,
        partial=True,
        delay_updates=True,
        delete=True,
    )


def test_omits_link_dest_without_parent(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    destination = tmp_path / "dest"
    cmd = build_command(
        source, destination, ["*.cache"], link_dest=None, caps=_gnu_caps()
    )
    assert cmd[0] == "/usr/bin/rsync"
    assert "-a" in cmd
    assert "--link-dest" not in cmd
    assert "--exclude" in cmd
    assert "*.cache" in cmd
    # Assert argv tokens, not a POSIX-specific substring of joined paths.
    assert cmd[-2] == str(source) + "/"
    assert cmd[-1] == str(destination)


def test_includes_link_dest_with_parent(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    cmd = build_command(
        tmp_path / "source", tmp_path / "dest", [], link_dest=parent, caps=_gnu_caps()
    )
    assert "--link-dest" in cmd
    assert str(parent.resolve()) in cmd


def test_dry_run_flag(tmp_path):
    cmd = build_command(
        tmp_path / "source", tmp_path / "dest", [], dry_run=True, caps=_gnu_caps()
    )
    assert "--dry-run" in cmd


@pytest.mark.gnu_rsync
def test_probe_records_variant():
    caps = probe(force=True)
    assert caps.variant in {"gnu", "openrsync", "unknown", "none"}
    assert gnu_rsync_available() is (caps.available and caps.variant == "gnu")
