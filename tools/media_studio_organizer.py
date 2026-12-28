"""Reversible local organisation of explicitly selected files.

No file contents are opened, copied or uploaded. Plans are read-only; confirmed
execution uses a same-volume, no-overwrite rename. Other programs must not edit
or rename files/folders during execution. Unsupported filesystems fail closed.
The private journal authenticates records against accidental edits; it is not
a security boundary against an administrator or the account owning the folder.
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from media_catalog import classify

JOURNAL = ".mil1n-media-studio"
DESTINATION = "Organized"
LAYOUTS = ("category-date", "category", "date-category", "date")
MAX_FILES = 1000
MAX_JOURNAL = 4_000_000
ID = re.compile(r"[0-9a-f]{32}\Z")
RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _problem(message):
    raise ValueError(message)


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & REPARSE)


def _dir(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode):
        _problem("Not a real directory: " + str(path))
    return info


def _root(root):
    # abspath normalizes '.', but we never resolve symbolic links.
    if ".." in Path(root).parts:
        _problem("Root path must not use parent traversal.")
    path = Path(os.path.abspath(os.fspath(root)))
    for ancestor in reversed([path, *path.parents]):
        _dir(ancestor)
    return path


def _parts(relative):
    if not isinstance(relative, str) or not relative or len(relative) > 1024:
        _problem("Invalid relative path.")
    if "\\" in relative or relative.startswith("/") or re.search(r'[\x00-\x1f<>:"|?*]', relative):
        _problem("Only safe forward-slash relative paths are accepted.")
    parts = relative.split("/")
    if any(not p or p in (".", "..") or p.endswith((" ", ".")) or RESERVED.match(p) for p in parts):
        _problem("Unsafe path component: " + relative)
    if any(len(p.encode("utf-8")) > 240 for p in parts):
        _problem("Path component too long.")
    return parts


def _source_parts(relative):
    parts = _parts(relative)
    if parts[0].casefold() in (JOURNAL.casefold(), DESTINATION.casefold()):
        _problem("Files already organised or in the journal cannot be selected.")
    return parts


def _path(root, parts, *, missing=False, directory=False):
    """Reject symlink/reparse ancestors and exact-case aliases at every level."""
    current = root
    for i, part in enumerate(parts):
        last = i == len(parts)-1
        # A directory may be missing only for a prospective destination.
        try:
            aliases = [p.name for p in current.iterdir() if p.name.casefold() == part.casefold()]
        except FileNotFoundError:
            if missing:
                return current.joinpath(*parts[i:])
            raise
        if aliases and (part not in aliases or len(aliases) > 1):
            _problem("Ambiguous/case-colliding name: " + str(current / part))
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing:
                return current.joinpath(*parts[i+1:])
            raise
        if _linked(info):
            _problem("Symbolic link or reparse point refused: " + str(current))
        if (not last or directory) and not stat.S_ISDIR(info.st_mode):
            _problem("Not a directory: " + str(current))
    return current


def _meta(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        _problem("Only real regular files can be moved: " + str(path))
    if not info.st_ino or info.st_nlink != 1:
        _problem("Unstable identity or hard-linked file refused: " + str(path))
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "device": info.st_dev, "inode": info.st_ino}


def _identity(path):
    info = _dir(path)
    return {"device": info.st_dev, "inode": info.st_ino}


def _destination_dirs(source, meta, layout):
    category = classify(source)
    month = datetime.fromtimestamp(meta["mtime_ns"]/1e9, timezone.utc).strftime("%Y-%m")
    axes = {"category-date": [category, month], "date-category": [month, category],
            "category": [category], "date": [month]}
    if layout not in axes:
        _problem("Unknown layout.")
    return [DESTINATION, *axes[layout]]


def _occupied(root, dirs):
    destination = _path(root, dirs, missing=True, directory=True)
    try:
        _dir(destination)
        return {p.name.casefold() for p in destination.iterdir()}
    except FileNotFoundError:
        return set()


def _filename(original, occupied):
    if original.casefold() not in occupied:
        return original
    pure = PurePosixPath(original)
    for n in range(2, 10001):
        candidate = f"{pure.stem} ({n}){pure.suffix}"
        _parts(candidate)
        if candidate.casefold() not in occupied:
            return candidate
    _problem("Too many duplicate destination names.")


def plan_moves(root, selected, layout="category-date"):
    """Read-only preview; never opens source bytes, creates dirs or moves files."""
    root = _root(root)
    if layout not in LAYOUTS:
        _problem("Unknown layout.")
    if not isinstance(selected, (list, tuple)) or not 1 <= len(selected) <= MAX_FILES:
        _problem("Select 1–1000 explicit relative file paths.")
    if any(not isinstance(s,str) for s in selected):
        _problem("Selection must contain relative path strings.")
    if len(set(selected)) != len(selected) or len({s.casefold() for s in selected}) != len(selected):
        _problem("Duplicate or case-colliding selection.")
    entries = []
    occupied = {}
    root_id = _identity(root)
    for rel in selected:
        parts = _source_parts(rel)
        source = _path(root, parts)
        meta = _meta(source)
        if meta["device"] != root_id["device"]:
            _problem("Cross-volume selection refused.")
        dirs = _destination_dirs(rel, meta, layout)
        directory = "/".join(dirs)
        if directory not in occupied:
            occupied[directory] = _occupied(root, dirs)
        name = _filename(parts[-1], occupied[directory])
        occupied[directory].add(name.casefold())
        dest = "/".join([*dirs, name])
        entries.append({"source": rel, "destination": dest, "metadata": meta})
    return {"version": 1, "root": str(root), "root_identity": root_id, "layout": layout, "entries": entries}


def _ensure_dirs(root, parts):
    current = root
    for i, part in enumerate(parts):
        target = _path(root, parts[:i+1], missing=True, directory=True)
        try:
            mode=0o700 if part == JOURNAL else 0o755
            if sys.platform.startswith("linux"):
                with _directory_fd(current) as parent_fd:
                    os.mkdir(part,mode=mode,dir_fd=parent_fd)
                    os.fsync(parent_fd)
            else:
                target.mkdir(mode=mode)
                _sync_dir(current)
        except FileExistsError:
            pass
        _path(root, parts[:i+1], directory=True)
        current = target
    return current


def _sync_dir(path):
    # POSIX needs directory fsync to persist creation/rename. Windows does not
    # expose portable directory fsync; journal file buffers are still flushed.
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _open_regular(path, flags, mode=0o600):
    before = None
    try:
        before = path.lstat()
    except FileNotFoundError:
        pass
    if before and (_linked(before) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1):
        _problem("Unsafe journal file.")
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), mode)
    try:
        info = os.fstat(fd)
        after = path.lstat()
        if _linked(after) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_dev, info.st_ino) != (after.st_dev, after.st_ino):
            _problem("Journal file changed during open.")
        if before and (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
            _problem("Journal file changed during open.")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def _locked(root, *, create=False):
    folder = _ensure_dirs(root, [JOURNAL]) if create else _path(root, [JOURNAL], directory=True)
    info = _dir(folder)
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        _problem("Journal directory must be private (mode 0700, owned by this account).")
    fd = _open_regular(folder / "lock", os.O_RDWR | (os.O_CREAT if create else 0))
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        elif os.name == "posix":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            _problem("Unsupported journal locking platform.")
        keyfile = folder / "key"
        if create:
            try:
                kfd = _open_regular(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                with os.fdopen(kfd, "wb") as stream:
                    stream.write(secrets.token_bytes(32)); stream.flush(); os.fsync(stream.fileno())
                _sync_dir(folder)
            except FileExistsError:
                pass
        kfd = _open_regular(keyfile, os.O_RDONLY)
        with os.fdopen(kfd, "rb") as stream:
            key = stream.read(33)
        if len(key) != 32:
            _problem("Invalid journal key.")
        yield folder, key
    finally:
        os.close(fd)  # releases the OS-held lock even after a crash


def _payload(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sign(key, value):
    return hmac.new(key, _payload(value), hashlib.sha256).hexdigest()


def _journal_path(folder, op_id):
    if not isinstance(op_id, str) or not ID.fullmatch(op_id):
        _problem("Invalid operation ID.")
    return folder / (op_id + ".json")


def _write(folder, key, record, *, new=False):
    path = _journal_path(folder, record["operation_id"])
    if not new:
        fd = _open_regular(path, os.O_RDONLY)
        os.close(fd)
    packet = _payload({"record":record, "signature":_sign(key, record)})
    if len(packet) > MAX_JOURNAL:
        _problem("Journal exceeds limit.")
    temp = folder / (".write-" + uuid.uuid4().hex)
    fd = _open_regular(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    with os.fdopen(fd, "wb") as stream:
        stream.write(packet); stream.flush(); os.fsync(stream.fileno())
    # New operations are never overwritten. Existing signed journal only is replaced.
    if new:
        _rename_noreplace(folder, temp.name, folder, path.name)
    else:
        os.replace(temp, path)
    _sync_dir(folder)


def _read(root, folder, key, op_id):
    fd = _open_regular(_journal_path(folder, op_id), os.O_RDONLY)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(MAX_JOURNAL+1)
    if len(raw) > MAX_JOURNAL:
        _problem("Journal exceeds limit.")
    try:
        packet = json.loads(raw)
        record, signature = packet["record"], packet["signature"]
        if not isinstance(signature, str) or not hmac.compare_digest(signature, _sign(key, record)):
            _problem("Journal integrity check failed.")
        if record["operation_id"] != op_id or record["root"] != str(root) or record["root_identity"] != _identity(root) or record["version"] != 1 or record["layout"] not in LAYOUTS:
            _problem("Journal does not match this root.")
        if not 1 <= len(record["entries"]) <= MAX_FILES:
            _problem("Journal entry limit.")
        seen = set(); destinations = set()
        for entry in record["entries"]:
            src = _source_parts(entry["source"])
            dst = _parts(entry["destination"])
            meta = entry["metadata"]
            if set(meta) != {"size","mtime_ns","device","inode"} or any(type(v) is not int for v in meta.values()) or meta["size"] < 0 or meta["inode"] <= 0 or meta["device"] != record["root_identity"]["device"]:
                _problem("Invalid journal metadata.")
            if dst[:-1] != _destination_dirs(entry["source"], meta, record["layout"]):
                _problem("Journal destination outside expected layout.")
            original = PurePosixPath(src[-1])
            if dst[-1] != src[-1] and not re.fullmatch(re.escape(original.stem) + r" \((?:[2-9]|[1-9]\d+)\)" + re.escape(original.suffix), dst[-1]):
                _problem("Unexpected destination filename.")
            if entry["state"] not in ("planned","moving","moved","undoing","undone"):
                _problem("Unknown journal progress state.")
            if entry["source"].casefold() in seen or entry["destination"].casefold() in destinations:
                _problem("Duplicate journal path.")
            seen.add(entry["source"].casefold()); destinations.add(entry["destination"].casefold())
        return record
    except (TypeError, KeyError, json.JSONDecodeError, UnicodeError, OverflowError) as exc:
        raise ValueError("Invalid journal structure.") from exc


@contextmanager
def _directory_fd(path):
    """Open path from the filesystem root with no-follow descriptors on Linux."""
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            nextfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd); fd = nextfd
        yield fd
    finally:
        os.close(fd)


def _rename_noreplace(src_parent, src_name, dst_parent, dst_name, expected=None):
    """Use only atomic no-overwrite renames. No copy/delete fallback."""
    _dir(src_parent); _dir(dst_parent)
    if os.name == "nt":
        # Python's Windows os.rename fails if destination exists.
        if expected is not None and _meta(src_parent / src_name) != expected:
            _problem("Source changed before move.")
        os.rename(src_parent / src_name, dst_parent / dst_name)
    elif sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        rename = getattr(libc, "renameat2", None)
        if rename is None:
            _problem("Atomic no-overwrite rename unavailable on this system.")
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        with _directory_fd(src_parent) as sfd, _directory_fd(dst_parent) as dfd:
            if expected is not None:
                info = os.stat(src_name, dir_fd=sfd, follow_symlinks=False)
                observed = {"size":info.st_size,"mtime_ns":info.st_mtime_ns,"device":info.st_dev,"inode":info.st_ino}
                if observed != expected or _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    _problem("Source changed before move.")
            if rename(sfd, os.fsencode(src_name), dfd, os.fsencode(dst_name), 1) != 0:
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code), str(src_parent / src_name), str(dst_parent / dst_name))
            os.fsync(sfd); os.fsync(dfd)
    else:
        _problem("Atomic no-overwrite rename is supported on Windows and Linux only.")


def _location(root, relative, expected):
    try:
        path = _path(root, _parts(relative))
        return "match" if _meta(path) == expected else "changed"
    except FileNotFoundError:
        return "missing"
    except (ValueError, OSError):
        return "blocked"


def _actual(root, entry):
    source = _location(root, entry["source"], entry["metadata"])
    destination = _location(root, entry["destination"], entry["metadata"])
    return source, destination


def _move(root, source, destination, expected):
    a = _path(root, _parts(source))
    dirs = _parts(destination)
    b = _path(root, dirs, missing=True)
    if _location(root, source, expected) != "match":
        _problem("Source changed or is missing: " + source)
    try:
        b.lstat()
    except FileNotFoundError:
        pass
    else:
        _problem("Destination occupied: " + destination)
    parent = _ensure_dirs(root, dirs[:-1])
    # Re-check all ancestors, exact-case aliases and destination immediately before rename.
    a = _path(root, _parts(source)); b = _path(root, dirs, missing=True)
    if _meta(a) != expected or _dir(parent).st_dev != expected["device"]:
        _problem("Source changed or cross-volume destination.")
    _rename_noreplace(a.parent, a.name, b.parent, b.name, expected)
    if _location(root, destination, expected) != "match" or _location(root, source, expected) != "missing":
        _problem("Move needs manual inspection; no overwrite was attempted.")


def _result(root, record, error=None):
    result = {k:v for k,v in record.items() if k != "entries"}
    entries = []
    for entry in record["entries"]:
        a,b = _actual(root, entry)
        entries.append({**entry, "source_status":a, "destination_status":b})
    result["entries"] = entries
    result["error"] = error
    def consistent(entry):
        pair = entry["source_status"], entry["destination_status"]
        if entry["state"] == "moved":
            return pair == ("missing","match")
        if entry["state"] in ("planned","undone"):
            return pair == ("match","missing")
        return False
    result["status"] = ("needs-attention" if error or not all(map(consistent,entries))
                        else "moved" if all(x["state"]=="moved" for x in entries)
                        else "restored" if all(x["state"] in ("planned","undone") for x in entries)
                        else "partial")
    return result


def execute_plan(root, plan, *, confirmed=False):
    if confirmed is not True:
        _problem("Explicit confirmation required.")
    root = _root(root)
    try:
        selected = [entry["source"] for entry in plan["entries"]]
        fresh = plan_moves(root, selected, plan["layout"])
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid plan.") from exc
    if fresh != plan:
        _problem("Preview changed. Create and confirm a new plan.")
    with _locked(root, create=True) as (folder,key):
        record = {**fresh, "operation_id":uuid.uuid4().hex,
                  "entries":[{**entry,"state":"planned"} for entry in fresh["entries"]]}
        _write(folder,key,record,new=True)
        for entry in record["entries"]:
            try:
                entry["state"]="moving"; _write(folder,key,record)
                _move(root,entry["source"],entry["destination"],entry["metadata"])
                entry["state"]="moved"; _write(folder,key,record)
            except (OSError,ValueError) as exc:
                return _result(root,record,str(exc))
        return _result(root,record)


def list_operations(root):
    root = _root(root)
    try:
        folder = _path(root,[JOURNAL],directory=True)
    except FileNotFoundError:
        return []
    return sorted(p.stem for p in folder.iterdir() if p.suffix==".json" and ID.fullmatch(p.stem) and not _linked(p.lstat()))


def inspect_operation(root, operation_id):
    root = _root(root)
    with _locked(root) as (folder,key):
        return _result(root,_read(root,folder,key,operation_id))


def undo_operation(root, operation_id, *, confirmed=False):
    if confirmed is not True:
        _problem("Explicit confirmation required.")
    root = _root(root)
    with _locked(root) as (folder,key):
        record = _read(root,folder,key,operation_id)
        # Preflight all entries; do not partly undo a known conflict.
        pending=[]
        for entry in reversed(record["entries"]):
            a,b = _actual(root,entry)
            state=entry["state"]
            if state=="planned":
                if (a,b)!=("match","missing"):
                    return _result(root,record,"Unmoved file changed or destination is occupied.")
                continue
            if state=="undone":
                if (a,b)!=("match","missing"):
                    return _result(root,record,"Previously restored file changed.")
                continue
            if state in ("moving","undoing") and (a,b)==("match","missing"):
                # Rename had not started, or completed before recording; only status is reconciled.
                entry["state"]="undone"
                continue
            if (a,b)!=("missing","match"):
                return _result(root,record,"Cannot undo: changed, missing or colliding path.")
            # Never recreate a source folder that was removed since the original move.
            try:
                _path(root,_source_parts(entry["source"])[:-1],directory=True)
            except (OSError,ValueError):
                return _result(root,record,"Original parent directory is missing or unsafe.")
            pending.append(entry)
        _write(folder,key,record)
        for entry in pending:
            try:
                entry["state"]="undoing"; _write(folder,key,record)
                _move(root,entry["destination"],entry["source"],entry["metadata"])
                entry["state"]="undone"; _write(folder,key,record)
            except (OSError,ValueError) as exc:
                return _result(root,record,str(exc))
        return _result(root,record)
