"""Find files that would replace each other on a drive.

FAT and exFAT see no difference between ``Name`` and ``name``, and ignore a dot
at the end of a name.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
import unicodedata
from collections import defaultdict
from collections.abc import Container
from pathlib import Path

from operatingsystembackup.models import FolderRecord, InventoryItem

_IGNORED_END = re.compile(r"[. ]+(?=/|$)")


def find_clashes(
    items: list[InventoryItem],
    folders: list[FolderRecord],
    drive: Path,
    *,
    known: Container[str] = (),
) -> list[InventoryItem]:
    """Return the files that have the same name on ``drive`` as another file or folder.

    One file of each name is not returned. It is one of the ``known`` files of the
    last backup if possible, so that the next backups store the same one.
    """
    files: dict[str, dict[str, InventoryItem]] = defaultdict(dict)
    for item in items:
        files[_similar(item.relpath)][item.relpath] = item
    stored: dict[str, list[str]] = defaultdict(list)
    for folder in folders:
        key = _similar(folder.path)
        if key in files:
            stored[key].append(folder.path)
    groups = {key: group for key, group in files.items() if len(group) > 1 or key in stored}
    if not groups:
        return []
    clashes: list[InventoryItem] = []
    while not drive.is_dir():  # the first backup creates it
        drive = drive.parent
    with _NameTest(drive) as test:
        for key, group in groups.items():
            for path in sorted(group, key=lambda path: (path not in known, path)):
                if any(test.is_same_path(path, other) for other in stored[key]):
                    clashes.append(group[path])
                else:
                    stored[key].append(path)
    return clashes


def _similar(path: str) -> str:
    """Return the same text for all paths that could be the same on a drive."""
    if not path.isascii():
        path = unicodedata.normalize("NFC", path)  # drives of macOS ignore this difference
    return _IGNORED_END.sub("", path.casefold())


class _NameTest:
    """Ask a drive which names are the same, because this depends on its format."""

    def __init__(self, drive: Path) -> None:
        self._folder = tempfile.mkdtemp(prefix=".osbackup-name-test-", dir=drive)
        self._known: dict[tuple[str, str], bool] = {}

    def __enter__(self) -> _NameTest:
        return self

    def __exit__(self, *_error: object) -> None:
        shutil.rmtree(self._folder, ignore_errors=True)

    def is_same_path(self, one: str, two: str) -> bool:
        names = zip(one.split("/"), two.split("/"))
        return one != two and all(a == b or self._is_same_name(a, b) for a, b in names)

    def _is_same_name(self, one: str, two: str) -> bool:
        if (one, two) not in self._known:
            files = [os.path.join(self._folder, name) for name in (one, two)]
            is_same = False
            for file in files:
                try:
                    with open(file, "xb"):
                        pass
                except FileExistsError:
                    is_same = True
                except OSError:
                    break  # the drive does not allow this name at all
            for file in files:
                with contextlib.suppress(OSError):
                    os.unlink(file)
            self._known[one, two] = is_same
        return self._known[one, two]
