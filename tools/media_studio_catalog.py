"""Read-only inventory and explicit duplicate hashing for MIL1N Media Studio.

Never accesses network APIs, launches files, changes names or removes files. Scans
only the selected local root. Metadata scans never open file contents. Duplicate
hashing is a separate, explicit user action and considers equal sizes first.
"""
from __future__ import annotations

import hashlib
import os
import stat
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

RESERVED_DIR = ".mil1n-media-studio"
CATEGORIES = ("Images", "Videos", "Audio", "Documents", "Other")
MAX_ENTRIES = 100_000
MAX_DEPTH = 128
MAX_ISSUES = 1000
HASH_CHUNK = 1024 * 1024
REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_EXTENSIONS = {
    "Images": "jpg jpeg png gif webp bmp tif tiff svg ico heic heif avif dng raw cr2 nef",
    "Videos": "mp4 mkv mov avi webm m4v mpg mpeg 3gp flv wmv ts m2ts",
    "Audio": "mp3 wav flac ogg opus m4a aac wma aiff aif alac",
    "Documents": "pdf txt md csv tsv json doc docx xls xlsx ppt pptx odt ods odp rtf epub html htm",
}
_CATEGORY = {suffix: category for category, values in _EXTENSIONS.items() for suffix in values.split()}
Cancel = Callable[[], bool]
Progress = Callable[[int], None]
_POSIX_DIRFD = (
    os.name == "posix" and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
    and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    and os.scandir in os.supports_fd
)


@dataclass(frozen=True)
class MediaEntry:
    relative_path: str
    category: str
    size: int
    mtime_ns: int
    month: str
    device: int = 0
    inode: int = 0
    ctime_ns: int = 0

    @property
    def name(self) -> str:
        return self.relative_path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class ScanIssue:
    relative_path: str
    message: str


@dataclass
class ScanResult:
    entries: list[MediaEntry]
    errors: list[ScanIssue]
    skipped: int
    cancelled: bool
    truncated: bool = False


@dataclass(frozen=True)
class DuplicateGroup:
    sha256: str
    size: int
    entries: list[MediaEntry]

    @property
    def distinct_files(self) -> int:
        """Hard-link aliases of a single inode do not imply extra physical copies."""
        return len({(entry.device, entry.inode) for entry in self.entries})


@dataclass
class DuplicateResult:
    groups: list[DuplicateGroup]
    errors: list[ScanIssue]
    hashed: int
    cancelled: bool


class _Cancelled(Exception):
    pass


def _check_cancel(cancel: Cancel | None) -> None:
    if cancel is not None and cancel():
        raise _Cancelled()


def _issue(errors: list[ScanIssue], path: str, message: str) -> None:
    if len(errors) < MAX_ISSUES:
        errors.append(ScanIssue(path, message))
    elif len(errors) == MAX_ISSUES:
        errors.append(ScanIssue("", "Additional errors omitted."))


def _error_message(error: Exception) -> str:
    if isinstance(error, OSError):
        return error.strerror or type(error).__name__
    return str(error)


def classify(name: str) -> str:
    return _CATEGORY.get(Path(name).suffix.lower().lstrip("."), "Other")


def _link_or_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & REPARSE_POINT)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _local_windows_root(path: Path) -> None:
    if os.name != "nt":
        return
    # UNC/device paths and mapped remote drives are excluded before any lstat.
    raw = str(path)
    if raw.startswith(("\\\\", "//")):
        raise ValueError("Choose a local folder, not a network or device path.")
    if not path.drive:
        raise ValueError("Choose an absolute local folder.")
    import ctypes
    get_type = ctypes.windll.kernel32.GetDriveTypeW
    get_type.argtypes = [ctypes.c_wchar_p]
    get_type.restype = ctypes.c_uint
    if get_type(str(path.anchor)) == 4:
        raise ValueError("Network drives are not supported.")


def validate_root(root: str | os.PathLike) -> Path:
    """Return a lexical absolute selected directory after rejecting link ancestors."""
    if not isinstance(root, (str, os.PathLike)) or not os.fspath(root):
        raise ValueError("Choose a concrete local folder.")
    path = Path(os.path.abspath(os.fspath(root)))
    _local_windows_root(path)
    for ancestor in reversed([path, *path.parents]):
        info = os.lstat(ancestor)
        if _link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("Root or ancestor is not a real local directory.")
    return path


def _parts(relative_path: str) -> tuple[str, ...]:
    if not isinstance(relative_path, str) or not relative_path or "\\" in relative_path or "\0" in relative_path:
        raise ValueError("Invalid relative file path.")
    parts = tuple(relative_path.split("/"))
    if any(part in {"", ".", ".."} or ":" in part or part.casefold() == RESERVED_DIR for part in parts):
        raise ValueError("Unsafe or reserved path component.")
    if len(parts) > MAX_DEPTH + 1:
        raise ValueError("Path exceeds the scan depth limit.")
    return parts


def _path_text(parts: tuple[str, ...]) -> str:
    return "/".join(parts)


def _check_dir(info: os.stat_result, root_info: os.stat_result) -> None:
    if _link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("Directory is a link, reparse point or no longer a directory.")
    if info.st_dev != root_info.st_dev:
        raise ValueError("Nested mounted volume skipped.")


def _check_root(path: Path, root_info: os.stat_result) -> None:
    # Validate ancestors again; neither path resolution nor link following.
    current = validate_root(path)
    if _identity(os.lstat(current)) != _identity(root_info):
        raise ValueError("Selected root changed during scan.")


def _open_dir(root: Path, root_info: os.stat_result, parts: tuple[str, ...]) -> int:
    """POSIX directory-FD traversal, avoiding symlink races in each child."""
    _check_root(root, root_info)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if _identity(os.fstat(fd)) != _identity(root_info):
            raise ValueError("Selected root changed during scan.")
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                _check_dir(os.fstat(child), root_info)
            except Exception:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        return fd
    except Exception:
        os.close(fd)
        raise


def _checked_path(root: Path, root_info: os.stat_result, parts: tuple[str, ...], *, directory: bool = False) -> tuple[Path, os.stat_result]:
    """Fallback path check on platforms without POSIX directory descriptors."""
    _check_root(root, root_info)
    target = root
    info = root_info
    for index, part in enumerate(parts):
        target = target / part
        info = os.lstat(target)
        if index < len(parts) - 1 or directory:
            _check_dir(info, root_info)
        elif _link_or_reparse(info):
            raise ValueError("File is a link or reparse point.")
        elif info.st_dev != root_info.st_dev:
            raise ValueError("Nested mounted volume skipped.")
    return target, info


def _stable_metadata_time(info: os.stat_result) -> int:
    # CPython on Windows can report creation time via lstat but change time
    # via fstat. Compare birth time consistently on 3.12+; on older Python
    # Windows ctime was creation time in both interfaces. POSIX uses ctime.
    # See https://github.com/python/cpython/issues/157671
    if os.name == "nt":
        return getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return info.st_ctime_ns


def _entry(relative_path: str, info: os.stat_result) -> MediaEntry:
    if not stat.S_ISREG(info.st_mode) or _link_or_reparse(info) or info.st_size < 0:
        raise ValueError("Not a regular local file.")
    date = datetime.fromtimestamp(info.st_mtime_ns // 1_000_000_000, timezone.utc)
    return MediaEntry(
        relative_path, classify(relative_path), info.st_size, info.st_mtime_ns,
        f"{date.year:04d}-{date.month:02d}", info.st_dev, info.st_ino, _stable_metadata_time(info),
    )


def scan_catalog(
    root: str | os.PathLike,
    *,
    recursive: bool = True,
    cancel: Cancel | None = None,
    progress: Progress | None = None,
) -> ScanResult:
    """Scan selected root metadata, optionally recursively; files are never opened."""
    base = validate_root(root)
    root_info = os.lstat(base)
    result = ScanResult([], [], 0, False)
    pending = [()]
    processed = 0
    try:
        while pending:
            _check_cancel(cancel)
            parts = pending.pop()
            fd = None
            entry_start, pending_start = len(result.entries), len(pending)
            try:
                if _POSIX_DIRFD:
                    fd = _open_dir(base, root_info, parts)
                    target = fd
                else:
                    target, directory_info = _checked_path(base, root_info, parts, directory=True)
                with os.scandir(target) as iterator:
                    for child in iterator:
                        _check_cancel(cancel)
                        if processed >= MAX_ENTRIES:
                            result.truncated = True
                            _issue(result.errors, "", f"Scan stopped at the {MAX_ENTRIES}-entry safety limit.")
                            pending.clear()
                            break
                        processed += 1
                        if progress:
                            progress(processed)
                        relative = _path_text(parts + (child.name,))
                        if child.name.casefold() == RESERVED_DIR:
                            result.skipped += 1
                            continue
                        try:
                            relative_parts = _parts(relative)
                            if fd is not None:
                                info = os.stat(child.name, dir_fd=fd, follow_symlinks=False)
                            else:
                                # os.DirEntry.stat may omit device/inode fields on Windows.
                                # Revalidate ancestors before lstat, then use full lstat.
                                _checked_path(base, root_info, parts, directory=True)
                                info = os.lstat(base.joinpath(*relative_parts))
                            if _link_or_reparse(info) or info.st_dev != root_info.st_dev:
                                result.skipped += 1
                            elif stat.S_ISDIR(info.st_mode):
                                if recursive:
                                    if len(relative_parts) >= MAX_DEPTH:
                                        result.skipped += 1
                                        result.truncated = True
                                        _issue(result.errors, relative, "Directory depth limit reached.")
                                    else:
                                        pending.append(relative_parts)
                            elif stat.S_ISREG(info.st_mode):
                                result.entries.append(_entry(relative, info))
                            else:
                                result.skipped += 1
                        except (OSError, ValueError, OverflowError) as error:
                            _issue(result.errors, relative, _error_message(error))
                # Verify the enumerated directory is still the selected path.
                if fd is not None:
                    current_fd = _open_dir(base, root_info, parts)
                    try:
                        stable = _identity(os.fstat(fd)) == _identity(os.fstat(current_fd))
                    finally:
                        os.close(current_fd)
                else:
                    _, after = _checked_path(base, root_info, parts, directory=True)
                    stable = _identity(directory_info) == _identity(after)
                if not stable:
                    raise ValueError("Directory changed during enumeration.")
            except _Cancelled:
                del result.entries[entry_start:]
                del pending[pending_start:]
                raise
            except (OSError, ValueError, OverflowError) as error:
                # Do not publish rows from an enumeration whose scope could
                # no longer be confirmed, and do not descend its child paths.
                del result.entries[entry_start:]
                del pending[pending_start:]
                _issue(result.errors, _path_text(parts), _error_message(error))
            finally:
                if fd is not None:
                    os.close(fd)
    except _Cancelled:
        result.cancelled = True
    result.entries.sort(key=lambda e: (e.relative_path.casefold(), e.relative_path))
    return result


def filter_entries(
    entries: Iterable[MediaEntry], query: str = "", category: str | None = None, month: str | None = None,
) -> list[MediaEntry]:
    query = query.strip().casefold()
    return [
        e for e in entries
        if (not query or query in e.relative_path.casefold())
        and (not category or category == "All" or e.category == category)
        and (not month or month == "All" or e.month == month)
    ]


def _verify_file(info: os.stat_result, entry: MediaEntry, root_info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or _link_or_reparse(info) or info.st_dev != root_info.st_dev:
        raise ValueError("Not a regular file in the selected volume.")
    if not entry.inode or not info.st_ino:
        raise ValueError("Stable file identity unavailable; hashing skipped.")
    if (info.st_dev, info.st_ino) != (entry.device, entry.inode):
        raise ValueError("File identity changed; rescan the catalogue.")
    if (info.st_size, info.st_mtime_ns) != (entry.size, entry.mtime_ns):
        raise ValueError("File size or time changed; rescan the catalogue.")
    if entry.ctime_ns and _stable_metadata_time(info) != entry.ctime_ns:
        raise ValueError("File metadata changed; rescan the catalogue.")


def _hash_file(root: Path, root_info: os.stat_result, entry: MediaEntry, cancel: Cancel | None) -> str:
    parts = _parts(entry.relative_path)
    parent_fd = file_fd = None
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        if _POSIX_DIRFD:
            parent_fd = _open_dir(root, root_info, parts[:-1])
            before = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            _verify_file(before, entry, root_info)
            file_fd = os.open(parts[-1], flags, dir_fd=parent_fd)
        else:
            target, before = _checked_path(root, root_info, parts)
            _verify_file(before, entry, root_info)
            file_fd = os.open(target, flags)
        # Verify the opened file BEFORE reading any contents, even where an
        # atomic no-follow flag is unavailable.
        opened = os.fstat(file_fd)
        _verify_file(opened, entry, root_info)
        hasher = hashlib.sha256()
        bytes_read = 0
        while True:
            _check_cancel(cancel)
            data = os.read(file_fd, HASH_CHUNK)
            if not data:
                break
            bytes_read += len(data)
            if bytes_read > entry.size:
                raise ValueError("File grew during hashing; rescan the catalogue.")
            hasher.update(data)
        finished = os.fstat(file_fd)
        _verify_file(finished, entry, root_info)
        if opened.st_ctime_ns != finished.st_ctime_ns:
            raise ValueError("File metadata changed during hashing; rescan the catalogue.")
        if bytes_read != entry.size:
            raise ValueError("File changed during hashing; rescan the catalogue.")
        # Verify that the current name still refers to the same stable file.
        if _POSIX_DIRFD:
            current_parent = _open_dir(root, root_info, parts[:-1])
            try:
                after = os.stat(parts[-1], dir_fd=current_parent, follow_symlinks=False)
            finally:
                os.close(current_parent)
        else:
            _, after = _checked_path(root, root_info, parts)
        _verify_file(after, entry, root_info)
        return hasher.hexdigest()
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if parent_fd is not None:
            os.close(parent_fd)


def find_duplicates(
    root: str | os.PathLike,
    entries: Iterable[MediaEntry],
    *,
    cancel: Cancel | None = None,
    progress: Progress | None = None,
) -> DuplicateResult:
    """Explicit content read; hash only files in size groups with >=2 members."""
    base = validate_root(root)
    root_info = os.lstat(base)
    result = DuplicateResult([], [], 0, False)
    sizes: dict[int, list[MediaEntry]] = defaultdict(list)
    paths: set[str] = set()
    hashes: dict[tuple[int, str], list[MediaEntry]] = defaultdict(list)
    processed = 0
    try:
        for index, entry in enumerate(entries):
            _check_cancel(cancel)
            if index >= MAX_ENTRIES:
                _issue(result.errors, "", "Duplicate input exceeds the safety limit.")
                break
            if not isinstance(entry, MediaEntry):
                _issue(result.errors, "", "Invalid catalogue entry.")
                continue
            try:
                _parts(entry.relative_path)
                if type(entry.size) is not int or entry.size < 0:
                    raise ValueError("Invalid file size.")
                key = entry.relative_path.casefold() if os.name == "nt" else entry.relative_path
                if key not in paths:
                    paths.add(key)
                    sizes[entry.size].append(entry)
            except (ValueError, TypeError) as error:
                _issue(result.errors, str(entry.relative_path), _error_message(error))
        for size in sorted(sizes):
            group = sizes[size]
            if len(group) < 2:
                continue
            for entry in group:
                _check_cancel(cancel)
                try:
                    digest = _hash_file(base, root_info, entry, cancel)
                    hashes[(size, digest)].append(entry)
                    result.hashed += 1
                except (OSError, ValueError) as error:
                    _issue(result.errors, entry.relative_path, _error_message(error))
                processed += 1
                if progress:
                    progress(processed)
    except _Cancelled:
        result.cancelled = True
    for (size, digest), group in hashes.items():
        if len(group) >= 2:
            sorted_group = sorted(group, key=lambda e: (e.relative_path.casefold(), e.relative_path))
            result.groups.append(DuplicateGroup(digest, size, sorted_group))
    result.groups.sort(key=lambda g: (-g.size, g.sha256))
    return result
