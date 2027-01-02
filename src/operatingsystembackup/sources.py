"""Backup source discovery, excludes, and inventory walking."""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import logging
import os
import re
import stat
import unicodedata
from collections import defaultdict
from contextlib import suppress
from itertools import takewhile
from pathlib import Path, PurePosixPath
from typing import Callable

from operatingsystembackup.errors import InaccessibleSourceError
from operatingsystembackup.fsutil import expand_path, is_relative_to, resolve_path
from operatingsystembackup.models import FolderRecord, InventoryItem, MissedFiles, UnreadablePath

log = logging.getLogger("operatingsystembackup")

HOME_PREFIX = "home"
ETC_PREFIX = "etc"
EXTRA_PREFIX = "extra"
METADATA_PREFIX = "metadata"


def means_gone(error: OSError) -> bool:
    """Return whether ``error`` shows that a file was deleted or replaced.

    Other errors mean that it is still there, but that it cannot be read.
    """
    return (
        isinstance(error, (FileNotFoundError, NotADirectoryError, IsADirectoryError))
        or error.errno == errno.ELOOP
    )


def classify_source(path: Path, *, home: Path | None = None) -> tuple[str, Path]:
    home = home or Path.home()
    resolved = resolve_path(path)
    home_r = resolve_path(home)
    etc = Path("/etc")
    try:
        if resolved == home_r or is_relative_to(resolved, home_r):
            return HOME_PREFIX, resolved
    except (OSError, ValueError):
        pass
    try:
        if resolved == resolve_path(etc) or is_relative_to(resolved, etc):
            return ETC_PREFIX, resolved
    except (OSError, ValueError):
        pass
    return f"{EXTRA_PREFIX}/{resolved.name or 'src'}", resolved


def _clash_key(prefix: str) -> str:
    # Windows, macOS and exFAT drives treat "Docs" and "docs" as one folder.
    return unicodedata.normalize("NFC", prefix).casefold()


def _unique_prefix(root: Path) -> str:
    parent = root.parent.name or re.sub(r"\W+", "", root.drive) or "root"
    path_id = hashlib.sha256(os.fsencode(root)).hexdigest()[:8]
    return f"{EXTRA_PREFIX}/{parent}-{path_id}/{root.name or 'src'}"


def source_prefixes(sources: list[Path], *, home: Path | None = None) -> list[str]:
    """Return the archive prefix of each source, in order.

    Sources in home and /etc share a prefix, because their files keep their path
    below it. Other sources use ``extra/<name>``. When different sources have the
    same name, each gets ``extra/<parent>-<id>/<name>``. The id depends only on
    the source path, so reordering the sources cannot swap their files.
    """
    classified = [classify_source(source, home=home) for source in sources]
    roots: dict[str, set[Path]] = defaultdict(set)
    for prefix, root in classified:
        roots[_clash_key(prefix)].add(root)
    return [
        _unique_prefix(root)
        if prefix not in {HOME_PREFIX, ETC_PREFIX} and len(roots[_clash_key(prefix)]) > 1
        else prefix
        for prefix, root in classified
    ]


def source_subdirs(sources: list[Path], *, home: Path | None = None) -> list[str]:
    """Return the snapshot folder that receives each source, as in the manifest.

    This is the folder for the contents of a source folder, or the folder that
    holds a source file.
    """
    subdirs: list[str] = []
    for source, prefix in zip(sources, source_prefixes(sources, home=home)):
        root = resolve_path(source)
        location = PurePosixPath(archive_relpath(root, root, prefix, home=home))
        subdirs.append(str(location.parent if root.is_file() else location))
    return subdirs


def archive_relpath(source_root: Path, file_path: Path, prefix: str, *, home: Path | None = None) -> str:
    home = home or Path.home()
    file_r = Path(file_path)
    root_r = Path(source_root)
    try:
        rel = file_r.relative_to(root_r)
    except ValueError:
        rel = Path(file_r.name)
    rel_s = rel.as_posix()
    if prefix == HOME_PREFIX:
        try:
            rel_home = _resolve_folder(file_r).relative_to(resolve_path(home))
            return f"{HOME_PREFIX}/{rel_home.as_posix()}"
        except ValueError:
            return f"{HOME_PREFIX}/{rel_s}"
    if prefix == ETC_PREFIX:
        try:
            rel_etc = _resolve_folder(file_r).relative_to(resolve_path(Path("/etc")))
            return f"{ETC_PREFIX}/{rel_etc.as_posix()}"
        except ValueError:
            return f"{ETC_PREFIX}/{rel_s}"
    return f"{prefix}/{rel_s}".replace("\\", "/")


_SEPARATOR = re.compile(r"[/\\]" if os.name == "nt" else "/")
# Only excludes like this mean the same for rsync. For example, it reads a full
# path as a path in the source, "- a" as "a", and "!" as "forget all excludes".
_SAME_FOR_RSYNC = re.compile(r"(?!.*\*\*)[^/\\\[\]?!+#;-][^\\\[\]?]*", re.DOTALL)


def excludes_for_rsync(excludes: list[str]) -> list[str]:
    """Return the excludes that rsync can use. ``walk_inventory`` lists the paths for the others."""
    return [pattern for pattern in excludes if _SAME_FOR_RSYNC.fullmatch(pattern)]


def expand_excludes(excludes: list[str]) -> list[str]:
    return [_expand_exclude(item) for item in excludes]


def _expand_exclude(pattern: str) -> str:
    """Replace ``~`` or ``~user`` at the start of ``pattern`` with the home folder.

    Names can also start with ``~``, for example ``~$*`` for the temporary files
    of Microsoft Office. They stay as they are if there is no such user.
    """
    if not pattern.startswith("~"):
        return pattern
    user = Path(pattern).parts[0]
    if user != "~":
        try:
            if not Path(user).expanduser().is_dir():
                return pattern
        except (OSError, RuntimeError, ValueError):
            return pattern
    return str(Path(pattern).expanduser())


def _resolve_folder(path: Path) -> Path:
    """Resolve the folder of ``path``, but keep its own name if it is a symlink.

    A resolved link has the name of its target, and would then replace the
    target in the backup.
    """
    return path.parent.resolve(strict=False) / path.name


class ExcludeRules:
    """The excludes of a backup, prepared once because every file is compared with them.

    - ``/home/me/docs`` is a path. Everything in it is also excluded.
    - ``docs/private`` is the end of a path in one of the ``sources``.
    - ``*/docs/*`` is a pattern for the full path.
    - ``docs`` or ``*.tmp`` is a name. It only counts below the source, because
      nobody wants to exclude all photos in ``/media/disk/photos`` with ``media``.

    ``place`` is where a file is in its source. It starts with the name of the
    source, and has the names of all folders up to the file.
    """

    def __init__(
        self, excludes: list[str], *, dest: Path | None = None, sources: list[Path] | None = None
    ) -> None:
        # The source that is the deepest in the folder tree comes first.
        self._sources = sorted(sources or [], key=lambda source: -len(source.parts))
        self._paths: set[Path] = set() if dest is None else {resolve_path(dest)}
        self._full: list[re.Pattern[str]] = []
        self._names: list[re.Pattern[str]] = []
        self._inside: list[re.Pattern[str]] = []
        self._rsync: list[re.Pattern[str]] = []
        self._ends: list[_PathEnd] = []
        for raw in excludes:
            if not raw:
                continue
            pattern = _expand_exclude(raw)
            if not any(ch in pattern for ch in "*?[]"):
                with suppress(OSError, ValueError):
                    self._add_path(pattern)
            self._names.append(_compile(pattern))
            if _SAME_FOR_RSYNC.fullmatch(pattern):
                self._rsync.append(self._names[-1])
            if _SEPARATOR.search(pattern) and not Path(pattern).anchor:
                self._ends.append(_PathEnd(pattern))
            if "/" in pattern or "\\" in pattern:
                self._full.append(_compile(pattern))
                self._full.append(_compile(pattern.replace("\\", "/")))
            elif pattern.startswith("*") and any(ch in pattern[1:] for ch in "*?["):
                # "*cache*.db" also excludes such files in a folder like "my-cache".
                self._inside.append(_compile(pattern))

    def _add_path(self, pattern: str) -> None:
        if Path(pattern).anchor:
            self._paths.add(resolve_path(pattern))
            return
        path = resolve_path(Path.cwd() / pattern)
        # Without a full path, it depends on the current folder. This must not
        # exclude a whole source.
        if not any(source.is_relative_to(path) for source in self._sources):
            self._paths.add(path)

    def covers(self, resolved: Path) -> bool:
        """Return whether ``resolved`` or a folder that it is in is excluded with its path."""
        return not self._paths.isdisjoint((resolved, *resolved.parents))

    def match_entry(self, path: Path, resolved: Path, place: tuple[str, ...]) -> bool:
        """Return whether a file or folder is excluded, without a look at its parents."""
        if resolved in self._paths or self._match_name(place[-1]):
            return True
        if self._full:
            text = os.path.normcase(resolved)
            if any(pattern.match(text) for pattern in self._full):
                return True
        if self._inside:
            text = os.path.normcase("/" + "/".join(place[1:]))
            if any(pattern.match(text) for pattern in self._inside):
                return True
        return any(end.match(path, place) for end in self._ends)

    def match(self, path: Path, place: tuple[str, ...]) -> bool:
        """Return whether ``path``, or the file behind it if it is a link, is excluded.

        This does not look at the names of its parents, because the files in an
        excluded folder are not listed.
        """
        resolved = resolve_path(path)
        return (
            self.covers(resolved)
            or self.match_entry(path, resolved, place)
            or (resolved != path and self.match_target(resolved))
        )

    def match_target(self, resolved: Path) -> bool:
        """Return whether the target of a link, or a folder that it is in, is excluded."""
        for source in self._sources:
            if resolved.is_relative_to(source):
                place = (source.name, *resolved.relative_to(source).parts)
                return self.covers(resolved) or any(
                    self.match_entry(folder, folder, place[:end])
                    for end in range(2, len(place) + 1)
                    for folder in [source.joinpath(*place[1:end])]
                )
        # The target is not in a source. ZIP backups store the file behind the link,
        # so its folders count, but not the ones that a source is also in.
        shared = max([1, *(_shared_parts(source, resolved) for source in self._sources)])
        return self.covers(resolved) or any(map(self._match_name, resolved.parts[shared:]))

    def rsync_excludes(self, name: str) -> bool:
        """Return whether rsync excludes each file and folder with this name by itself."""
        name = os.path.normcase(name)
        return any(pattern.match(name) for pattern in self._rsync)

    def _match_name(self, name: str) -> bool:
        name = os.path.normcase(name)
        return any(pattern.match(name) for pattern in self._names)


def _shared_parts(one: Path, two: Path) -> int:
    """Return how many folders at the start of both paths are the same."""
    return len(list(takewhile(lambda pair: pair[0] == pair[1], zip(one.parts, two.parts))))


class _PathEnd:
    """An exclude like ``docs/private``, ``docs/*.tmp`` or ``build/``.

    The rules are the same as in rsync. A wildcard only matches in one name, but
    ``**`` matches one or more names. With a separator at the end, only folders
    are excluded.
    """

    def __init__(self, pattern: str) -> None:
        names = _SEPARATOR.split(pattern)
        self._only_folders = not names[-1]
        self._names = [None if name == "**" else _compile(name) for name in names if name]

    def match(self, path: Path, place: tuple[str, ...]) -> bool:
        if not _ends_with([os.path.normcase(name) for name in place], self._names):
            return False
        return not self._only_folders or (os.path.isdir(path) and not os.path.islink(path))


def _ends_with(place: list[str], names: list[re.Pattern[str] | None]) -> bool:
    if not names:
        return True
    *before, last = names
    if last is None:
        return any(_ends_with(place[:end], before) for end in range(len(place)))
    return bool(place and last.match(place[-1])) and _ends_with(place[:-1], before)


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(fnmatch.translate(os.path.normcase(pattern)))


def discover_sources(
    requested: list[Path | str],
    *,
    strict: bool = False,
) -> tuple[list[Path], list[str]]:
    found: list[Path] = []
    skipped: list[str] = []
    for raw in requested:
        path = expand_path(raw)
        if not path.exists():
            skipped.append(str(path))
            log.warning("skipping missing source %s", path)
            continue
        found.append(path)
    if not found:
        raise InaccessibleSourceError(
            "no usable sources remain "
            + (f"(missing: {', '.join(skipped)})" if skipped else "(empty source list)")
        )
    if strict and skipped:
        raise InaccessibleSourceError(f"strict-sources: missing {', '.join(skipped)}")
    return found, skipped


def merge_source_lists(
    adapter_defaults: list[Path],
    config_sources: list[str] | None,
    cli_sources: list[Path] | None,
) -> list[Path]:
    if cli_sources:
        return [expand_path(p) for p in cli_sources]
    if config_sources:
        return [expand_path(p) for p in config_sources]
    return list(adapter_defaults)


def merge_excludes(
    adapter_defaults: list[str],
    config_excludes: list[str] | None,
    cli_excludes: list[str] | None,
) -> list[str]:
    merged: list[str] = []
    for group in (adapter_defaults, config_excludes or [], cli_excludes or []):
        for item in group:
            if item not in merged:
                merged.append(item)
    return expand_excludes(merged)


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def walk_inventory(
    sources: list[Path],
    excludes: list[str],
    *,
    dest: Path | None = None,
    home: Path | None = None,
    unreadable: list[UnreadablePath] | None = None,
    mounted: list[Path] | None = None,
    folders: list[FolderRecord] | None = None,
    excluded: list[Path] | None = None,
    emptied: list[Path] | None = None,
) -> tuple[list[InventoryItem], int]:
    """List the files of all sources, and count what had to be skipped.

    Files and folders that cannot be read are added to ``unreadable``. With
    ``mounted``, folders on another file system than their source are added to it
    and are not listed, because rsync does not enter them. All folders of the
    sources are added to ``folders``. Files and folders that rsync would not
    exclude by itself are added to ``excluded``. If the excludes leave out all
    files of a source, it is added to ``emptied``.
    """
    home = home or Path.home()
    roots = [resolve_path(source) for source in sources]
    rules = ExcludeRules(excludes, dest=dest, sources=roots)
    items: list[InventoryItem] = []
    skipped = 0
    has_excluded = False

    def add_folder(path: Path, relpath: str) -> None:
        if folders is None:
            return
        try:
            found = path.lstat()
        except OSError:
            return  # os.walk reports it
        if stat.S_ISDIR(found.st_mode):
            relpath = str(PurePosixPath(relpath))
            folders.append(FolderRecord(relpath, found.st_mode, found.st_mtime_ns))

    def exclude(path: Path) -> None:
        nonlocal has_excluded
        has_excluded = True
        if excluded is not None and not rules.rsync_excludes(path.name):
            excluded.append(path)

    def skip(path: Path, root: Path, prefix: str, error: OSError) -> None:
        nonlocal skipped
        skipped += 1
        log.debug("skip unreadable %s: %s", path, error)
        if unreadable is not None and not means_gone(error):
            relpath = archive_relpath(root, path, prefix, home=home)
            unreadable.append(UnreadablePath(path, relpath))

    for source, prefix in zip(sources, source_prefixes(sources, home=home)):
        root = resolve_path(source)
        log.debug("source %s is stored under %s", source, prefix)
        try:
            walk_root = root if root.is_dir() else root.parent
        except OSError as exc:
            skip(root, root, prefix, exc)
            continue
        if root.is_file() or root.is_symlink():
            try:
                relpath = archive_relpath(root, root, prefix, home=home)
                items.append(_item_for(root, relpath, root.lstat()))
            except OSError as exc:
                skip(root, root, prefix, exc)
            continue

        def skip_folder(error: OSError, root: Path = root, prefix: str = prefix) -> None:
            # os.walk ignores folders that it cannot open, unless it gets a handler.
            skip(Path(error.filename or root), root, prefix, error)

        try:
            device = _device_of(root)
        except OSError:
            device = None  # os.walk reports it
        add_folder(root, archive_relpath(root, root, prefix, home=home))
        before = len(items) + skipped
        has_excluded = False
        for dirpath, dirnames, filenames in os.walk(root, onerror=skip_folder, followlinks=False):
            current = Path(dirpath)
            # Only Windows enters folders behind a link, if it is a junction.
            resolved = resolve_path(current) if os.name == "nt" else current
            # Only links in such a folder can lead to a place that is not excluded.
            folder_excluded = rules.covers(resolved) or (
                resolved != current and rules.match_target(resolved)
            )
            place = (root.name, *current.relative_to(root).parts)
            left_out = {name for name in dirnames if rules.match(current / name, (*place, name))}
            for name in left_out:
                exclude(current / name)
            dirnames[:] = [name for name in dirnames if name not in left_out]
            if mounted is not None and device is not None:
                elsewhere = [name for name in dirnames if _is_mounted(current / name, device)]
                mounted.extend(current / name for name in elsewhere)
                dirnames[:] = [name for name in dirnames if name not in elsewhere]
            location = _location_of(current, root, prefix, home)
            for name in dirnames:
                add_folder(current / name, location(name))
            for name in filenames:
                path = current / name
                try:
                    found = path.lstat()
                except OSError as exc:
                    if rules.match(path, (*place, name)):
                        exclude(path)
                    else:
                        skip(path, root, prefix, exc)
                    continue
                if stat.S_ISLNK(found.st_mode):
                    is_excluded = rules.match(path, (*place, name))
                else:
                    is_excluded = folder_excluded or rules.match_entry(
                        path, resolved / name, (*place, name)
                    )
                if is_excluded:
                    exclude(path)
                    continue
                items.append(_item_for(path, location(name), found))
        if emptied is not None and has_excluded and before == len(items) + skipped:
            emptied.append(root)
    items.sort(key=lambda item: item.relpath)
    return items, skipped


def _location_of(
    folder: Path, source_root: Path, prefix: str, home: Path
) -> Callable[[str], str]:
    """Return a function that gives the path in the backup for each name in ``folder``.

    This is the same as ``archive_relpath``, but the folder is only resolved once.
    """
    start = archive_relpath(source_root, folder / "x", prefix, home=home)[:-1]
    if prefix in {HOME_PREFIX, ETC_PREFIX}:
        return lambda name: start + name
    return lambda name: start + name.replace("\\", "/")


def _item_for(path: Path, relpath: str, found: os.stat_result) -> InventoryItem:
    return InventoryItem(
        relpath=relpath,
        abs_path=path,
        size=int(found.st_size),
        mtime_ns=int(getattr(found, "st_mtime_ns", int(found.st_mtime * 1_000_000_000))),
        mode=int(found.st_mode),
        is_symlink=stat.S_ISLNK(found.st_mode),
    )


def note_missed(item: InventoryItem, missed: MissedFiles) -> bool:
    """Add ``item`` to ``missed`` if its source is the reason that it was not stored.

    Files can be deleted, replaced or locked while a backup is running. Return
    ``False`` if the source is fine.
    """
    try:
        # With a target, the backup stores the file behind the link.
        found = os.stat(item.abs_path, follow_symlinks=item.target is not None)
        if stat.S_IFMT(found.st_mode) != stat.S_IFMT(item.mode):
            missed.gone.append(item)
            return True
        if stat.S_ISREG(found.st_mode):
            with item.abs_path.open("rb"):
                pass
    except OSError as exc:
        (missed.gone if means_gone(exc) else missed.unreadable).append(item)
        return True
    return False


def _device_of(folder: Path) -> int | None:
    """Return the device that holds ``folder``, or ``None`` if the folder is gone."""
    try:
        # The final dot makes sure that an automatic mount is active.
        return os.stat(os.path.join(folder, os.curdir)).st_dev
    except (FileNotFoundError, NotADirectoryError):
        return None


def _is_mounted(folder: Path, device: int) -> bool:
    """Return whether ``folder`` is on another file system than ``device``."""
    try:
        return folder.lstat().st_dev != device
    except OSError:
        return False  # os.walk reports it


def source_devices(sources: list[Path]) -> dict[Path, int | None]:
    """Remember where the source folders are, for ``require_same_devices``."""
    devices: dict[Path, int | None] = {}
    for source in sources:
        try:
            folder = source if source.is_dir() else source.parent
            devices[folder] = _device_of(folder)
        except OSError as exc:
            log.debug("cannot check %s: %s", source, exc)  # the inventory reports it
    return devices


def require_same_devices(devices: dict[Path, int | None]) -> None:
    """Raise ``InaccessibleSourceError`` if a source was moved or disconnected.

    All of its files would look deleted otherwise.
    """
    for folder, device in devices.items():
        try:
            if _device_of(folder) == device:
                continue
        except OSError as exc:
            log.debug("cannot check %s: %s", folder, exc)
            continue
        raise InaccessibleSourceError(
            f"{folder} was moved or disconnected during the backup, so this backup was not saved"
        )


def estimate_bytes(items: list[InventoryItem]) -> int:
    return sum(item.size for item in items if not item.is_symlink)
