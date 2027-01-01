"""Shared fixtures for OperatingSystemBackup tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from operatingsystembackup.rsync_backend import RsyncCapabilities

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "os-release"


@pytest.fixture
def os_release_dir() -> Path:
    return FIXTURES


@pytest.fixture(autouse=True)
def isolated_backup_environment(tmp_path, monkeypatch):
    """Keep implicit config/home and all backup-engine I/O inside test fixtures."""
    from operatingsystembackup import backup_engine
    from operatingsystembackup.destinations.cloud import MemoryCloudProvider

    home = tmp_path / "isolated-home"
    for directory in (home, home / "config", home / "appdata", home / "local"):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("APPDATA", str(home / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "local"))
    monkeypatch.setattr(
        "operatingsystembackup.config.LEGACY_HOME_CONFIG",
        home / "backup" / "config.json",
    )
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    def require_fixture_path(path):
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_relative_to(tmp_path.resolve()):
            pytest.fail(
                f"backup test attempted I/O outside its fixture directory: {resolved}"
            )

    discover = backup_engine.discover_sources
    destination = backup_engine.get_destination

    def fixture_sources(requested, *, strict=False):
        for source in requested:
            require_fixture_path(source)
        return discover(requested, strict=strict)

    def fixture_destination(kind, **kwargs):
        if kind in {"cloud", "cloud-s3"} and not isinstance(
            kwargs.get("cloud_provider"), MemoryCloudProvider
        ):
            pytest.fail("backup test attempted to create a real cloud destination")
        dest = destination(kind, **kwargs)
        for attribute in ("root", "directory"):
            path = getattr(dest, attribute, None)
            if path is not None:
                require_fixture_path(path)
        return dest

    monkeypatch.setattr(backup_engine, "discover_sources", fixture_sources)
    monkeypatch.setattr(backup_engine, "get_destination", fixture_destination)


@pytest.fixture(autouse=True)
def no_package_tools(monkeypatch):
    monkeypatch.setattr("operatingsystembackup.packages.which", lambda _name: None)
    monkeypatch.setattr(
        "operatingsystembackup.platforms.macos.which", lambda _name: None
    )
    monkeypatch.setattr(
        "operatingsystembackup.platforms.windows.which", lambda _name: None
    )


@pytest.fixture
def force_copy(monkeypatch):
    monkeypatch.setattr(
        "operatingsystembackup.backup_engine._use_rsync",
        lambda adapter: False,
    )
    monkeypatch.setattr(
        "operatingsystembackup.rsync_backend.probe",
        lambda force=False: RsyncCapabilities(available=False),
    )
