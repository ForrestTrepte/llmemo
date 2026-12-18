"""Where entries live: a file store (spec §7) and an in-memory store (S10).

A store holds bytes and knows nothing about the entry format, except the file store's
layout. Everything a reader checks happens in the Cache, so both stores get the same
checks (S8).

Entries, failure records, and locks are named by key hash, which is a fingerprint of the
request (K11). The Cache only ever passes the store an opaque KeyHash, and the store
keeps every name and path it builds from one to itself: no message, warning, or
exception it raises shows one. The file store catches its own OSErrors, whose messages
would include paths. Verify (Cache.verify) builds the paths it reports itself.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import logging
import os
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import ParamSpec, Protocol, TypeVar

from ._entry import LAYOUT_FORMAT, EntryRef, KeyHash, entry_file_name, in_prefix_folder
from ._errors import FormatError, LlmemoError
from ._json import json_file_bytes, parse_json

log = logging.getLogger("llmemo")

GITATTRIBUTES = (
    b"# Written by llmemo. Stored text keeps its exact bytes.\n"
    b"*.txt -text\n"
    b"*.f32 binary\n"
    b"*.f64 binary\n"
    b"*.json text eol=lf\n"
)
GITIGNORE = b"# Written by llmemo.\n*.lock\n*.tmp\n"


class Store(Protocol):
    """The storage interface the Cache uses (spec §7). Only llmemo implements it: use
    FileStore or MemoryStore. It takes types llmemo doesn't export, and may change in any
    release. Implementations must be safe to call from several threads, and must never put a
    key hash, or a name or path made from one, in a message, warning, or exception (K11)."""

    def open(self, create: bool) -> None:
        """Check that this is a cache (`not-a-cache`, `unsupported-format`), or create one."""

    # Entries and failure records

    def read_entry(self, ref: EntryRef, limit: int) -> bytes | None:
        """An entry's bytes, or None if it doesn't exist. Raises FormatError("too-large")."""

    def entry_exists(self, ref: EntryRef) -> bool: ...

    def publish_entry(self, ref: EntryRef, data: bytes) -> bool:
        """Publish an entry or failure record without overwriting. False if it exists (S5)."""

    def replace_entry(self, ref: EntryRef, data: bytes) -> None:
        """Replace an entry atomically: for refresh (M3, S7) with the lock held, and for
        converting old caches."""

    def remove_entry(self, ref: EntryRef) -> bool:
        """Delete an entry or failure record. False if it didn't exist. For an entry, the
        caller holds its lock (§7.2)."""

    def entry_refs(self, failures: bool) -> Iterator[EntryRef]:
        """Every entry, lazily, and every failure record too if `failures`."""

    # Text and vector files, named `<sha256>.<ext>` by their content

    def read_blob(self, name: str, limit: int) -> bytes | None:
        """A file's bytes, or None if it doesn't exist. Raises FormatError("too-large")."""

    def write_blob(self, name: str, data: bytes) -> None:
        """Publish a text or vector file. If it exists already, that's success."""

    def blob_names(self) -> Iterator[str]:
        """The name of every text and vector file, lazily."""

    # Locks (spec §7.3)

    def try_lock(self, key_hash: KeyHash) -> bool:
        """Take the entry's lock without waiting. Takes over an abandoned lock (S6)."""

    def unlock(self, key_hash: KeyHash) -> None: ...

    def read_pending(self, key_hash: KeyHash, limit: int) -> bytes | None:
        """The entry's pending record (spec §7.4), or None."""

    def write_pending(self, key_hash: KeyHash, data: bytes) -> None:
        """Write or replace the entry's pending record, atomically."""

    def remove_pending(self, key_hash: KeyHash) -> None:
        """Remove the entry's pending record, if there is one."""


_BLOB_NAME = re.compile(r"[0-9a-f]{64}\.(?:txt|f64|f32)")


class MemoryStore:
    """A cache held in memory, for tests and short sessions (S10). Nothing is saved."""

    def __init__(self) -> None:
        self._entries: dict[EntryRef, bytes] = {}
        self._blobs: dict[str, bytes] = {}
        self._locks: set[KeyHash] = set()
        self._pending: dict[KeyHash, bytes] = {}
        self._mutex = threading.Lock()

    def open(self, create: bool) -> None:
        pass

    def read_entry(self, ref: EntryRef, limit: int) -> bytes | None:
        return _within(self._entries.get(ref), limit)

    def entry_exists(self, ref: EntryRef) -> bool:
        return ref in self._entries

    def publish_entry(self, ref: EntryRef, data: bytes) -> bool:
        with self._mutex:
            if ref in self._entries:
                return False
            self._entries[ref] = data
            return True

    def replace_entry(self, ref: EntryRef, data: bytes) -> None:
        with self._mutex:
            self._entries[ref] = data

    def remove_entry(self, ref: EntryRef) -> bool:
        with self._mutex:
            return self._entries.pop(ref, None) is not None

    def entry_refs(self, failures: bool) -> Iterator[EntryRef]:
        with self._mutex:
            refs = [r for r in self._entries if failures or r.failure_id is None]
        yield from refs

    def read_blob(self, name: str, limit: int) -> bytes | None:
        return _within(self._blobs.get(name), limit)

    def write_blob(self, name: str, data: bytes) -> None:
        with self._mutex:
            self._blobs.setdefault(name, data)

    def blob_names(self) -> Iterator[str]:
        with self._mutex:
            names = sorted(self._blobs)
        yield from names

    def try_lock(self, key_hash: KeyHash) -> bool:
        with self._mutex:
            if key_hash in self._locks:
                return False
            self._locks.add(key_hash)
            return True

    def unlock(self, key_hash: KeyHash) -> None:
        with self._mutex:
            self._locks.discard(key_hash)

    def read_pending(self, key_hash: KeyHash, limit: int) -> bytes | None:
        return _within(self._pending.get(key_hash), limit)

    def write_pending(self, key_hash: KeyHash, data: bytes) -> None:
        with self._mutex:
            self._pending[key_hash] = data

    def remove_pending(self, key_hash: KeyHash) -> None:
        with self._mutex:
            self._pending.pop(key_hash, None)


def _within(data: bytes | None, limit: int) -> bytes | None:
    if data is not None and len(data) > limit:
        raise FormatError("too-large", f"a file is over its size limit of {limit} bytes")
    return data


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _no_paths(what: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """For FileStore methods: re-raise an OSError without the path its message holds,
    which may be a key hash (K11). `from None` keeps the original out of the traceback."""

    def wrap(f: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(f)
        def inner(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            try:
                return f(*args, **kwargs)
            except OSError as e:
                store = args[0]
                assert isinstance(store, FileStore)
                raise _os_error(what, store.root, e) from None

        return inner

    return wrap


def _os_error(what: str, root: Path, e: OSError) -> LlmemoError:
    reason = e.strerror or type(e).__name__
    return LlmemoError(f"llmemo couldn't {what} in the cache {root}: {reason}")


class FileStore:
    """A cache in a folder, laid out as in spec §7: `<root>/<3 hex>/<hash>.<ext>`.

    `lock_refresh_s` and `lock_stale_s` are §7.3's 10 and 60 seconds. `poll_s` is how
    often a process waiting for another's lock checks again. With `memory=True`, files
    read or written are also kept in memory, which is faster for a cache read many times
    in one process but holds every file used.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        lock_refresh_s: float = 10.0,
        lock_stale_s: float = 60.0,
        poll_s: float = 0.2,
        memory: bool = False,
    ) -> None:
        if lock_stale_s < 3 * lock_refresh_s:
            raise ValueError("lock_stale_s must be several times lock_refresh_s (spec §7.3)")
        self._root = Path(root)
        self._lock_refresh_s = lock_refresh_s
        self._lock_stale_s = lock_stale_s
        self._poll_s = poll_s
        self._memory: dict[str, bytes] | None = {} if memory else None
        self._held: dict[KeyHash, str] = {}  # -> the token in our lock file
        self._mutex = threading.Lock()
        self._wake = threading.Condition(self._mutex)
        self._refresher: threading.Thread | None = None

    @property
    def root(self) -> Path:
        return self._root

    def __repr__(self) -> str:
        return f"FileStore({str(self._root)!r})"

    def _path(self, name: str) -> Path:
        return self._root / in_prefix_folder(name)

    # Opening ----------------------------------------------------------------------------

    @_no_paths("open")
    def open(self, create: bool) -> None:
        marker = self._root / "llmemo.json"
        if not marker.exists() and create:
            # Files another process may have written while creating this cache at the same
            # time. Every step below succeeds if its file exists, so finishing is safe.
            others = [p.name for p in self._root.iterdir()] if self._root.exists() else []
            if any(not _creating.fullmatch(name) for name in others):
                raise FormatError(
                    "not-a-cache",
                    f"{self._root} isn't empty and has no llmemo.json, so llmemo won't write there",
                )
            self._root.mkdir(parents=True, exist_ok=True)
            for name, data in ((".gitattributes", GITATTRIBUTES), (".gitignore", GITIGNORE)):
                with contextlib.suppress(FileExistsError):
                    _write_new(self._root / name, data)
            # The marker goes last, so a cache with a marker is complete.
            self._link_new(
                self._root, "llmemo.json", json_file_bytes({"layoutFormat": LAYOUT_FORMAT})
            )
        if not create and not self._root.exists():
            return  # spec §7.1: before the first recording, every lookup is a miss
        if not marker.is_file():
            raise FormatError("not-a-cache", f"{self._root} has no llmemo.json")
        info = parse_json(_read_limited(marker, 64 * 1024))
        if not isinstance(info, dict) or type(info.get("layoutFormat")) is not int:
            raise FormatError("schema", f"{marker} has no layoutFormat")
        if info["layoutFormat"] != LAYOUT_FORMAT:
            raise FormatError("unsupported-format", f"layoutFormat {info['layoutFormat']}")

    # Entries and failure records --------------------------------------------------------

    @_no_paths("read an entry")
    def read_entry(self, ref: EntryRef, limit: int) -> bytes | None:
        hex_ = ref.key_hash.reveal_key_hash()  # key-hash-ok: entry files are named by it (§7.1)
        name = entry_file_name(hex_, ref.failure_id)
        return self._read(name, limit)

    @_no_paths("check for an entry")
    def entry_exists(self, ref: EntryRef) -> bool:
        hex_ = ref.key_hash.reveal_key_hash()  # key-hash-ok: entry files are named by it (§7.1)
        name = entry_file_name(hex_, ref.failure_id)
        return (self._memory is not None and name in self._memory) or self._path(name).is_file()

    @_no_paths("write an entry")
    def publish_entry(self, ref: EntryRef, data: bytes) -> bool:
        hex_ = ref.key_hash.reveal_key_hash()  # key-hash-ok: entry files are named by it (§7.1)
        name = entry_file_name(hex_, ref.failure_id)
        published = self._link_new(self._path(name).parent, name, data)
        if published:
            self._remember(name, data)
        return published

    @_no_paths("replace an entry")
    def replace_entry(self, ref: EntryRef, data: bytes) -> None:
        hex_ = ref.key_hash.reveal_key_hash()  # key-hash-ok: entry files are named by it (§7.1)
        name = entry_file_name(hex_, ref.failure_id)
        path = self._path(name)
        tmp = self._write_tmp(path.parent, name, data)
        os.replace(tmp, path)  # §7.2: refresh is the one place a file is replaced
        self._remember(name, data)

    @_no_paths("remove an entry")
    def remove_entry(self, ref: EntryRef) -> bool:
        hex_ = ref.key_hash.reveal_key_hash()  # key-hash-ok: entry files are named by it (§7.1)
        name = entry_file_name(hex_, ref.failure_id)
        if self._memory is not None:
            self._memory.pop(name, None)
        try:
            self._path(name).unlink()
        except FileNotFoundError:
            return False
        return True

    def entry_refs(self, failures: bool) -> Iterator[EntryRef]:
        """Lists the prefix folders one at a time, so nothing holds the whole cache (S9)."""
        try:
            for name in self._listed():
                match = _entry.fullmatch(name)
                if match and (failures or match[2] is None):
                    yield EntryRef(KeyHash(match[1]), match[2])
        except OSError as e:
            raise _os_error("list the entries", self._root, e) from None

    # Text and vector files ---------------------------------------------------------------

    @_no_paths("read a text or vector file")
    def read_blob(self, name: str, limit: int) -> bytes | None:
        return self._read(name, limit)

    @_no_paths("write a text or vector file")
    def write_blob(self, name: str, data: bytes) -> None:
        path = self._path(name)
        if not path.exists():
            self._link_new(path.parent, name, data)
        self._remember(name, data)

    def blob_names(self) -> Iterator[str]:
        try:
            for name in self._listed():
                if _BLOB_NAME.fullmatch(name):
                    yield name
        except OSError as e:
            raise _os_error("list the text and vector files", self._root, e) from None

    # Files --------------------------------------------------------------------------------

    def _listed(self) -> Iterator[str]:
        """The names in each prefix folder that belong there, sorted, one folder at a time."""
        if not self._root.is_dir():
            return
        for folder in sorted(p for p in self._root.iterdir() if _prefix.fullmatch(p.name)):
            with contextlib.suppress(FileNotFoundError):
                names = sorted(p.name for p in folder.iterdir() if p.name.startswith(folder.name))
                yield from names

    def _read(self, name: str, limit: int) -> bytes | None:
        if self._memory is not None and name in self._memory:
            return _within(self._memory[name], limit)
        try:
            data = _read_limited(self._path(name), limit)
        except FileNotFoundError:
            return None
        if self._memory is not None:
            self._memory[name] = data
        return data

    def _remember(self, name: str, data: bytes) -> None:
        if self._memory is not None:
            self._memory[name] = data

    def _write_tmp(self, folder: Path, name: str, data: bytes) -> Path:
        folder.mkdir(exist_ok=True)
        stem = name.split(".", 1)[0]
        tmp = folder / f"{stem}.{secrets.token_hex(8)}.tmp"
        _write_new(tmp, data, sync=True)
        return tmp

    def _link_new(self, folder: Path, name: str, data: bytes) -> bool:
        """§7.2: write a temp file, hard-link it into place, remove the temp file."""
        tmp = self._write_tmp(folder, name, data)
        try:
            os.link(tmp, folder / name)
            return True
        except FileExistsError:
            return False
        except OSError as e:
            if e.errno in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):
                raise LlmemoError(
                    f"llmemo needs hard links to publish files safely, and the cache {self._root}"
                    f" is on a file system that doesn't support them ({e.strerror}). Put the"
                    " cache on a local disk (spec §7.2)."
                ) from None
            raise
        finally:
            tmp.unlink(missing_ok=True)

    # Locks (spec §7.3) ------------------------------------------------------------------

    @_no_paths("take a lock")
    def try_lock(self, key_hash: KeyHash) -> bool:
        hex_ = key_hash.reveal_key_hash()  # key-hash-ok: lock files are named by it (§7.3)
        path = self._path(f"{hex_}.lock")
        token = secrets.token_hex(8)
        content = {
            "acquiredAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "token": token,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):  # a second try after taking over an abandoned lock
            try:
                _write_new(path, json_file_bytes(content))
            except FileExistsError:
                if self._take_over(path):
                    continue
                return False
            with self._mutex:
                self._held[key_hash] = token
                self._start_refresher()
            return True
        return False

    def _take_over(self, path: Path) -> bool:
        """Remove an abandoned lock. True if this process removed it."""
        try:
            if time.time() - path.stat().st_mtime <= self._lock_stale_s:
                return False
        except FileNotFoundError:
            return True  # released meanwhile, so try again
        tmp = path.with_name(f"{path.name.split('.')[0]}.{secrets.token_hex(8)}.tmp")
        try:
            os.rename(path, tmp)  # only one process's rename succeeds
        except FileNotFoundError:
            return True
        try:
            if time.time() - tmp.stat().st_mtime <= self._lock_stale_s:
                # Another process took the lock over between our check and our rename.
                # Put its fresh lock back; if that fails, it was replaced again anyway.
                with contextlib.suppress(OSError):
                    os.link(tmp, path)
                return False
            log.warning("llmemo: took over an abandoned lock in the cache %s", self._root)
            return True
        finally:
            tmp.unlink(missing_ok=True)

    @_no_paths("release a lock")
    def unlock(self, key_hash: KeyHash) -> None:
        with self._mutex:
            token = self._held.pop(key_hash, None)
        if token is None:
            return
        hex_ = key_hash.reveal_key_hash()  # key-hash-ok: lock files are named by it (§7.3)
        path = self._path(f"{hex_}.lock")
        try:
            ours = token in path.read_text()
        except FileNotFoundError:
            ours = False
        if ours:
            path.unlink(missing_ok=True)
        else:
            log.warning(
                "llmemo: lost a lock in the cache %s while holding it; was it taken over?",
                self._root,
            )

    def _start_refresher(self) -> None:
        if self._refresher is None or not self._refresher.is_alive():
            self._refresher = threading.Thread(
                target=self._refresh_locks, name="llmemo-lock-refresh", daemon=True
            )
            self._refresher.start()

    def _refresh_locks(self) -> None:
        """Touch every held lock every lock_refresh_s, while backend calls run (§7.3)."""
        with self._mutex:
            while self._held:
                self._wake.wait(self._lock_refresh_s)
                for key_hash in self._held:
                    hex_ = key_hash.reveal_key_hash()  # key-hash-ok: lock files are named by it
                    # Any OSError's message would hold the lock's path, and an uncaught
                    # one in a thread is printed. A lock that can't be touched is taken
                    # over in time, which the holder notices when it unlocks.
                    with contextlib.suppress(OSError):
                        os.utime(self._path(f"{hex_}.lock"))
            self._refresher = None

    # Pending records (spec §7.4) --------------------------------------------------------

    def _pending_name(self, key_hash: KeyHash) -> str:
        hex_ = key_hash.reveal_key_hash()  # key-hash-ok: pending records are named by it (§7.4)
        return f"{hex_}.pending.lock"

    @_no_paths("read a pending record")
    def read_pending(self, key_hash: KeyHash, limit: int) -> bytes | None:
        try:
            return _read_limited(self._path(self._pending_name(key_hash)), limit)
        except FileNotFoundError:
            return None

    @_no_paths("write a pending record")
    def write_pending(self, key_hash: KeyHash, data: bytes) -> None:
        name = self._pending_name(key_hash)
        path = self._path(name)
        # Only the holder of the entry's lock writes it, so replacing is safe (§7.4).
        tmp = self._write_tmp(path.parent, name, data)
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    @_no_paths("remove a pending record")
    def remove_pending(self, key_hash: KeyHash) -> None:
        self._path(self._pending_name(key_hash)).unlink(missing_ok=True)

    # Maintenance ------------------------------------------------------------------------

    def _unlisted_files(self) -> list[tuple[str, str, str]]:
        """For Cache.verify (T5), which reports paths: files that aren't entries, failure
        records, or text and vector files, as (path relative to the root, code, message).
        Locks, temporary files, and files llmemo doesn't write."""
        out: list[tuple[str, str, str]] = []
        if not self._root.is_dir():
            return out
        for path in sorted(self._root.iterdir()):
            if not (path.is_dir() and _prefix.fullmatch(path.name)):
                if _root_temp.fullmatch(path.name):
                    out.append((path.name, "leftover-temp", "left by a writer creating the cache"))
                elif path.name not in _ROOT_FILES:
                    out.append((path.name, "unexpected-file", "not a file llmemo writes"))
                continue
            for file in sorted(path.iterdir()):
                rel = f"{path.name}/{file.name}"
                if not file.name.startswith(path.name):
                    out.append((rel, "unexpected-file", "in the wrong prefix folder"))
                elif _pending.fullmatch(file.name):
                    continue  # a call that was sent and not yet answered (§7.4)
                elif _lock.fullmatch(file.name):
                    out.append((rel, "leftover-lock", "a lock; is something recording now?"))
                elif _temp.fullmatch(file.name):
                    out.append((rel, "leftover-temp", "a temporary file left by a writer"))
                elif not (_entry.fullmatch(file.name) or _BLOB_NAME.fullmatch(file.name)):
                    out.append((rel, "unexpected-file", "not a file llmemo writes"))
        return out

    @_no_paths("clean up")
    def cleanup(self, older_than_s: float = 3600.0) -> int:
        """Delete temp files older than an hour, and abandoned locks (§7.3). Returns a count.

        This lists every prefix folder, so it isn't run automatically (S9).
        """
        removed = 0
        now = time.time()
        for path in self._root.glob("[0-9a-f][0-9a-f][0-9a-f]/*"):
            if path.suffix not in (".tmp", ".lock") or _pending.fullmatch(path.name):
                continue  # a pending record outlives the process that wrote it (§7.4)
            limit = older_than_s if path.suffix == ".tmp" else self._lock_stale_s
            with contextlib.suppress(FileNotFoundError):
                if now - path.stat().st_mtime > limit:
                    path.unlink()
                    removed += 1
        return removed


_prefix = re.compile(r"[0-9a-f]{3}")
_entry = re.compile(r"([0-9a-f]{64})(?:\.(\d{8}T\d{9}Z-[0-9a-f]{8})\.failure)?\.json")
_lock = re.compile(r"[0-9a-f]{64}\.lock")
_pending = re.compile(r"[0-9a-f]{64}\.pending\.lock")
_temp = re.compile(r"[0-9a-f]{64}\.[0-9a-f]{16}\.tmp")
_root_temp = re.compile(r"llmemo\.[0-9a-f]{16}\.tmp")
_ROOT_FILES = frozenset({"llmemo.json", ".gitattributes", ".gitignore"})
_creating = re.compile(r"\.gitattributes|\.gitignore|llmemo\.json|llmemo\.[0-9a-f]{16}\.tmp")


def _read_limited(path: Path, limit: int) -> bytes:
    """Read a file, refusing more than `limit` bytes without reading them all (S8)."""
    with open(path, "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise FormatError("too-large", f"a file is over its size limit of {limit} bytes")
    return data


def _write_new(path: Path, data: bytes, sync: bool = False) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        if sync:
            f.flush()
            os.fsync(f.fileno())
