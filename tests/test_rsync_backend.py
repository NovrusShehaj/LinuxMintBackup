from __future__ import annotations

from pathlib import Path, PureWindowsPath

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


def _path_token(token: str) -> Path:
    """Compare rsync argv path tokens without POSIX-only string matching.

    ``build_command`` stringifies ``Path`` values with the host separator and
    appends a trailing ``/`` to directory sources. Tests must compare Path
    objects (and native ``str(path)`` tokens), not a joined argv substring
    such as ``'/tmp/dest'``.
    """
    return Path(token.rstrip("/"))


def _expected_source_token(source: Path) -> str:
    src = str(source)
    if source.is_dir() and not src.endswith("/"):
        src += "/"
    return src


def test_posix_joined_substring_is_not_portable():
    """Windows Path('/tmp/dest') is '\\tmp\\dest'; '/tmp/dest' is not in joined argv."""
    windows_dest = str(PureWindowsPath("/tmp/dest"))
    joined = " ".join(["/usr/bin/rsync", "-a", windows_dest])
    assert "/tmp/dest" not in joined
    assert windows_dest in joined.split()


def test_omits_link_dest_without_parent(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    dest = tmp_path / "dest"
    cmd = build_command(source, dest, ["*.cache"], link_dest=None, caps=_gnu_caps())
    assert cmd[0] == "/usr/bin/rsync"
    assert "-a" in cmd
    assert "--link-dest" not in cmd
    assert "--exclude" in cmd
    assert cmd[cmd.index("--exclude") + 1] == "*.cache"
    assert cmd[-1] == str(dest)
    assert _path_token(cmd[-1]) == dest
    assert cmd[-2] == _expected_source_token(source)
    assert _path_token(cmd[-2]) == source


def test_includes_link_dest_with_parent(tmp_path):
    parent = tmp_path / "parent"
    parent.mkdir()
    source = tmp_path / "src"
    dest = tmp_path / "dest"
    cmd = build_command(source, dest, [], link_dest=parent, caps=_gnu_caps())
    assert "--link-dest" in cmd
    idx = cmd.index("--link-dest")
    assert cmd[idx + 1] == str(parent.resolve())
    assert _path_token(cmd[idx + 1]) == parent.resolve()
    assert cmd[-1] == str(dest)
    assert _path_token(cmd[-1]) == dest


def test_literal_posix_paths_compare_as_native_tokens():
    """The historical Windows failure used Path('/tmp/...') and a POSIX substring."""
    source = Path("/tmp/src")
    dest = Path("/tmp/dest")
    cmd = build_command(source, dest, ["*.cache"], link_dest=None, caps=_gnu_caps())
    assert "--link-dest" not in cmd
    assert cmd[-1] == str(dest)
    assert _path_token(cmd[-1]) == dest
    assert cmd[-2] == _expected_source_token(source)


def test_dry_run_flag(tmp_path):
    cmd = build_command(
        tmp_path / "src", tmp_path / "dest", [], dry_run=True, caps=_gnu_caps()
    )
    assert "--dry-run" in cmd


@pytest.mark.gnu_rsync
def test_probe_records_variant():
    caps = probe(force=True)
    assert caps.variant in {"gnu", "openrsync", "unknown", "none"}
    assert gnu_rsync_available() is (caps.available and caps.variant == "gnu")
