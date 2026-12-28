"""Local, opt-in file integrity manifest and non-destructive archive operations.

Only explicitly listed, regular files are read. No deletion, overwrite, network
or recursive media discovery. A cancelled or failed copy can leave a partial
file in the chosen destination; it is never reported as verified.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import unicodedata
from contextlib import contextmanager

MAX_FILES = 10000
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
CHUNK = 1024 * 1024
SCHEMA = "mil1n-media-archive-v1"
SHA_RE = re.compile(r"[0-9a-f]{64}\Z")
DEVICE_RE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?\Z", re.I)


class ArchiveError(ValueError):
    """Invalid or unsafe archive selection."""


class ArchiveCancelled(ArchiveError):
    """Operation cancelled; partial output may exist, but no source was changed."""


def _cancel(cancelled):
    if cancelled is not None and cancelled():
        raise ArchiveCancelled("Archive operation cancelled; partial output may remain.")


def _progress(callback, done, total, name):
    if callback is not None:
        callback(done, total, name)


def _relative(value):
    if isinstance(value, PurePosixPath):
        value = value.as_posix()
    elif isinstance(value, Path):
        value = value.as_posix()
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ArchiveError("Invalid relative file name")
    if "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ArchiveError("Unsafe relative file name")
    parts = value.split("/")
    if any(not p or p in (".", "..") or len(p) > 255 or
           p.endswith((".", " ")) or DEVICE_RE.fullmatch(p) or
           any(c in '<>:"|?*' for c in p) for p in parts):
        raise ArchiveError("Unsafe relative file name")
    return value


def _key(value):
    return unicodedata.normalize("NFC", value).casefold()


def _entries(names):
    if isinstance(names, (str, bytes)):
        raise ArchiveError("Select a sequence of relative files")
    seen = set()
    prefixes = {}
    result = []
    for value in names:
        if len(result) >= MAX_FILES:
            raise ArchiveError("Too many files in archive")
        name = _relative(value)
        key = _key(name)
        if key in seen:
            raise ArchiveError("Duplicate or case-colliding file name")
        seen.add(key)
        parts = name.split("/")
        for i in range(1, len(parts)+1):
            prefix = "/".join(parts[:i])
            previous = prefixes.setdefault(_key(prefix), prefix)
            if previous != prefix:
                raise ArchiveError("Case-colliding directory or file name")
        result.append(name)
    if not result:
        raise ArchiveError("Select at least one file")
    for key in seen:
        if any("/".join(key.split("/")[:i]) in seen for i in range(1, len(key.split("/")))):
            raise ArchiveError("File and folder names conflict")
    return result


def _plain(st):
    # Windows junctions, mount points, symbolic links and other reparse points.
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
        raise ArchiveError("Symbolic links and reparse points are not allowed")
    return st


def _absolute(path):
    p = Path(path)
    if ".." in p.parts:
        raise ArchiveError("Parent traversal is not allowed")
    p = p.absolute()
    if str(p).startswith(("\\\\", "//")):
        raise ArchiveError("Network paths are not allowed")
    return p


def _directory(path):
    p = _absolute(path)
    for part in reversed([p, *p.parents]):
        st = _plain(part.lstat())
        if not stat.S_ISDIR(st.st_mode):
            raise ArchiveError("Expected a regular directory")
    return p


# POSIX dirfd traversal anchors every component and refuses links even if a
# concurrently modified directory is substituted. Windows lacks these
# interfaces, so the fallback checks all components and verifies file identity.
_DIRFD = os.open in getattr(os, "supports_dir_fd", set()) and hasattr(os, "O_NOFOLLOW")
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


@contextmanager
def _parent(root, name, create=False):
    """Yield (parent path, anchored descriptor or None, final base name)."""
    components = name.split("/")
    if _DIRFD:
        fd = os.open(root.anchor, _DIR_FLAGS)
        try:
            for part in root.parts[1:]:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nxt
            for part in components[:-1]:
                try:
                    nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        pass
                    nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nxt
            yield root.joinpath(*components[:-1]), fd, components[-1]
        finally:
            os.close(fd)
        return
    parent = root
    for part in components[:-1]:
        parent = parent / part
        if create:
            try: parent.mkdir()
            except FileExistsError: pass
        st = _plain(parent.lstat())
        if not stat.S_ISDIR(st.st_mode):
            raise ArchiveError("Expected a regular directory")
    _directory(parent)
    yield parent, None, components[-1]


def _same_file(before, after):
    return os.path.samestat(before, after) and before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns


@contextmanager
def _reader(root, name):
    with _parent(root, name) as (parent, fd, base):
        path = parent / base
        info = _plain(os.stat(base, dir_fd=fd, follow_symlinks=False) if fd is not None else path.lstat())
        if not stat.S_ISREG(info.st_mode):
            raise ArchiveError("Only regular files are allowed")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        file_fd = os.open(base, flags, dir_fd=fd) if fd is not None else os.open(path, flags)
        with os.fdopen(file_fd, "rb") as file:
            opened = _plain(os.fstat(file.fileno()))
            if not stat.S_ISREG(opened.st_mode) or not _same_file(info, opened):
                raise ArchiveError("File changed before opening")
            yield file, opened
            after = _plain(os.fstat(file.fileno()))
            # Also check the pathname still points to this exact file.
            current = _plain(os.stat(base, dir_fd=fd, follow_symlinks=False) if fd is not None else path.lstat())
            if not _same_file(opened, after) or not _same_file(opened, current):
                raise ArchiveError("File changed while reading")


@contextmanager
def _writer(root, name, create_dirs=False):
    with _parent(root, name, create=create_dirs) as (parent, fd, base):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        path = parent / base
        file_fd = os.open(base, flags, 0o600, dir_fd=fd) if fd is not None else os.open(path, flags, 0o600)
        with os.fdopen(file_fd, "wb") as file:
            st = _plain(os.fstat(file.fileno()))
            if not stat.S_ISREG(st.st_mode):
                raise ArchiveError("Output is not a regular file")
            yield file


def _digest(root, name, cancelled=None, output=None):
    digest = hashlib.sha256()
    size = 0
    with _reader(root, name) as (file, before):
        while True:
            _cancel(cancelled)
            chunk = file.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
            if size > before.st_size:
                raise ArchiveError("File changed while reading")
            if output is not None:
                output.write(chunk)
        if size != before.st_size:
            raise ArchiveError("File changed while reading")
    return {"size": size, "sha256": digest.hexdigest()}


def _bounded_json(manifest):
    try:
        data = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ArchiveError("Invalid manifest data") from exc
    if len(data) > MAX_MANIFEST_BYTES:
        raise ArchiveError("Manifest is too large")
    return data


def validate_manifest(manifest):
    if not isinstance(manifest, dict) or set(manifest) != {"schema", "files"} or manifest["schema"] != SCHEMA:
        raise ArchiveError("Unsupported archive manifest schema")
    rows = manifest["files"]
    if not isinstance(rows, list) or not (1 <= len(rows) <= MAX_FILES):
        raise ArchiveError("Invalid archive file count")
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "size", "sha256"}:
            raise ArchiveError("Invalid file record")
        if not isinstance(row["path"], str) or type(row["size"]) is not int or not 0 <= row["size"] <= (2**63 - 1):
            raise ArchiveError("Invalid file record fields")
        if not isinstance(row["sha256"], str) or not SHA_RE.fullmatch(row["sha256"]):
            raise ArchiveError("Invalid SHA-256 digest")
    _entries(row["path"] for row in rows)
    _bounded_json(manifest)
    return manifest


def build_manifest(root, relative_files, *, progress=None, cancelled=None):
    """Hash the chosen relative files; no directory traversal for discovery."""
    root = _directory(root)
    names = _entries(relative_files)
    rows = []
    for index, name in enumerate(names):
        _cancel(cancelled)
        rows.append({"path": name, **_digest(root, name, cancelled)})
        _progress(progress, index + 1, len(names), name)
    return validate_manifest({"schema": SCHEMA, "files": rows})


def save_manifest(manifest, path):
    """Write JSON only to a new regular file, never overwrite."""
    data = _bounded_json(validate_manifest(manifest))
    path = _absolute(path)
    with _writer(_directory(path.parent), _relative(path.name)) as file:
        file.write(data)
        file.write(b"\n")
    return path


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArchiveError("Duplicate JSON key")
        result[key] = value
    return result


def load_manifest(path):
    path = _absolute(path)
    with _reader(_directory(path.parent), _relative(path.name)) as (file, info):
        if info.st_size > MAX_MANIFEST_BYTES + 1:
            raise ArchiveError("Manifest is too large")
        data = file.read(MAX_MANIFEST_BYTES + 2)
        if len(data) > MAX_MANIFEST_BYTES + 1:
            raise ArchiveError("Manifest is too large")
    try:
        result = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ArchiveError("Invalid manifest JSON") from exc
    return validate_manifest(result)


def _error_message(exc):
    if isinstance(exc, OSError):
        # Exception strings often contain absolute local paths.
        return f"{type(exc).__name__}: {exc.strerror or 'Filesystem error'}"
    return str(exc)


def verify_manifest(root, manifest, *, progress=None, cancelled=None):
    root, manifest = _directory(root), validate_manifest(manifest)
    report = {"same": [], "missing": [], "changed": [], "errors": {}}
    for i, row in enumerate(manifest["files"]):
        name = row["path"]
        _cancel(cancelled)
        try:
            actual = _digest(root, name, cancelled)
            report["same" if actual == {"size": row["size"], "sha256": row["sha256"]} else "changed"].append(name)
        except ArchiveCancelled:
            raise
        except FileNotFoundError:
            report["missing"].append(name)
        except (OSError, ArchiveError) as exc:
            report["errors"][name] = _error_message(exc)
        _progress(progress, i + 1, len(manifest["files"]), name)
    return report


def copy_archive(root, destination, manifest, *, progress=None, cancelled=None):
    root, destination = _directory(root), _directory(destination)
    manifest = validate_manifest(manifest)
    # Case-sensitive lexical checks supplemented by real filesystem identity.
    if destination == root or root in destination.parents or os.path.samefile(root, destination):
        raise ArchiveError("Destination cannot be inside source")
    for ancestor in destination.parents:
        if os.path.samefile(root, ancestor):
            raise ArchiveError("Destination cannot be inside source")
    if any(destination.iterdir()):
        raise ArchiveError("Choose an existing empty destination")
    report = {"copied": [], "errors": {}}
    for i, row in enumerate(manifest["files"]):
        _cancel(cancelled)
        name = row["path"]
        expected = {"size": row["size"], "sha256": row["sha256"]}
        try:
            # Hash before creating output; an already changed source is not copied.
            if _digest(root, name, cancelled) != expected:
                raise ArchiveError("Source differs from manifest")
            with _writer(destination, name, create_dirs=True) as output:
                if _digest(root, name, cancelled, output) != expected:
                    raise ArchiveError("Source changed during copy; partial output retained")
            if _digest(destination, name, cancelled) != expected:
                raise ArchiveError("Copied checksum mismatch; output retained")
            report["copied"].append(name)
        except ArchiveCancelled:
            raise
        except (OSError, ArchiveError) as exc:
            report["errors"][name] = _error_message(exc)
        _progress(progress, i + 1, len(manifest["files"]), name)
    return report
