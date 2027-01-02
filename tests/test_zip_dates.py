"""A ZIP can only store dates from 1980 to 2107, but files can have others."""

from __future__ import annotations

import os
import time
import zipfile
from pathlib import Path

import pytest

from operatingsystembackup.backup_engine import run_backup
from operatingsystembackup.destinations.cloud import CloudDestination, MemoryCloudProvider
from operatingsystembackup.destinations.zip_home import ZipHomeDestination
from operatingsystembackup.models import BackupRequest
from operatingsystembackup.platforms.macos import MacOSAdapter
from operatingsystembackup.restore import restore

NORMAL = 1_700_000_000
OLDEST = (1980, 1, 1, 0, 0, 0)
NEWEST = (2107, 12, 31, 23, 59, 58)  # a ZIP only stores even seconds


def _write(path: Path, stamp: int) -> None:
    path.write_text(path.name, encoding="utf-8")
    try:
        os.utime(path, (stamp, stamp))
    except (OSError, OverflowError):
        pytest.skip("the file system cannot store this date")
    if int(path.stat().st_mtime) != stamp:
        pytest.skip("the file system cannot store this date")


@pytest.mark.parametrize("kind", ["zip-home", "cloud"])
@pytest.mark.parametrize(
    ("stamp", "stored"),
    [(-86_400 * 365, OLDEST), (0, OLDEST), (300_000_000, OLDEST), (4_400_000_000, NEWEST)],
    ids=["1969", "1970", "1979", "2109"],
)
def test_file_with_an_unusual_date_is_backed_up(tmp_path, monkeypatch, kind, stamp, stored):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    source = tmp_path / "data"
    source.mkdir()
    _write(source / "normal.txt", NORMAL)
    _write(source / "unusual.txt", stamp)
    cloud = MemoryCloudProvider()
    if kind == "zip-home":
        destination = ZipHomeDestination(tmp_path / "zips", sources=[source])
    else:
        destination = CloudDestination(cloud, sources=[source])
    request = BackupRequest(
        destination_type=kind,
        destination=None,
        sources=[source],
        excludes=[],
        yes=True,
        incremental=True,
        zip_dir=tmp_path / "zips" if kind == "zip-home" else None,
        platform="macos",
    )

    def run():
        return run_backup(request, {}, adapter=MacOSAdapter(), cloud_provider=cloud)

    first = run()
    restore(destination, first.backup_id, tmp_path / "out")
    for name in ("normal.txt", "unusual.txt"):
        assert (tmp_path / "out" / "extra" / "data" / name).read_text(encoding="utf-8") == name
    records = {record.path: record for record in destination.open_manifest(first.backup_id).files}
    assert records["extra/data/unusual.txt"].mtime_ns == stamp * 1_000_000_000
    if kind == "zip-home":
        with zipfile.ZipFile(first.destination) as archive:
            assert archive.getinfo("extra/data/unusual.txt").date_time == stored
            normal = archive.getinfo("extra/data/normal.txt")
        assert normal.date_time == time.localtime(NORMAL)[:6]
        if os.name != "nt":
            assert normal.external_attr >> 16 == (source / "normal.txt").stat().st_mode
    second = run()
    assert (second.counts["changed"], second.counts["unchanged"]) == (0, 2)
