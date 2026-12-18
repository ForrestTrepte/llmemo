"""The Cache: look up a key, or call the backend and record its reply."""

from __future__ import annotations

import asyncio
import contextvars
import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cached_property, lru_cache
from typing import Any, Literal

from ._entry import (
    DEFAULT_MAX_BLOB_BYTES,
    DEFAULT_MAX_ENTRY_BYTES,
    Built,
    EntryRef,
    KeyHash,
    Stored,
    build_entry,
    check_error,
    check_key_matches,
    entry_file_name,
    in_prefix_folder,
    key_hash_of,
    logical_content,
    logical_key,
    make_key,
    new_entry_id,
    parse_entry,
)
from ._errors import (
    ACCOUNT_KINDS,
    BackendError,
    CacheMiss,
    FormatError,
    LlmemoError,
    ReplayedError,
)
from ._json import json_file_bytes, parse_json
from ._ledger import Ledger
from ._stats import SpendLimit, Stats
from ._store import FileStore, Store, log
from ._stored import Where, decode_blob, from_stored, refs, sha256_hex, without_hash_only

Mode = Literal["record", "replay"]
Failures = Literal["discard", "save", "replay"]
LogCalls = Literal["all", "misses"]
MODES: tuple[Mode, ...] = ("record", "replay")


@dataclass(frozen=True)
class Usage:
    """Token counts a backend reports (E2). Leave a count None when it isn't reported."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None  # the provider's prompt cache, not llmemo's
    cache_write_tokens: int | None = None

    def to_json(self) -> dict[str, int]:
        names = {
            "inputTokens": self.input_tokens,
            "outputTokens": self.output_tokens,
            "reasoningTokens": self.reasoning_tokens,
            "cacheReadTokens": self.cache_read_tokens,
            "cacheWriteTokens": self.cache_write_tokens,
        }
        return {k: v for k, v in names.items() if v is not None}


@dataclass(frozen=True)
class Reply:
    """What a backend returns: the raw reply (E1), and what it reported about the call.

    A backend may also return a bare JSON value, which is the same as `Reply(value)`.
    Mark embedding arrays in `value` with `Vector` to store them as binary files.
    """

    value: Any
    usage: Usage | None = None
    cost_usd: float | None = None
    served_model: str | None = None
    served_by: str | None = None
    tool_version: str | None = None
    billing: str | None = None
    """`"api"` (money spent) or `"subscription"` (`cost_usd` is an API-equivalent figure)."""
    batch_id: str | None = None
    """The provider's ID for the batch that answered, when the call went through a batch API."""


_PENDING_LIMIT = 64 * 1024


class _Pending:
    """The pending record of the entry being recorded (spec §7.4), for a backend whose
    call outlives its process, such as a batch (#16). Only the holder of the entry's lock
    has one. The Cache removes it once the call ends with a reply or a `BackendError`."""

    def __init__(self, store: Store, key_hash: KeyHash) -> None:
        self._store = store
        self._key_hash = key_hash
        self.used = False

    def read(self) -> dict[str, Any] | None:
        """The record a stopped process left, or None (also when it can't be read)."""
        try:
            data = self._store.read_pending(self._key_hash, _PENDING_LIMIT)
            value = None if data is None else parse_json(data)
        except LlmemoError as e:  # FormatError, or an OSError without its path
            log.warning("llmemo: ignored an unreadable pending record: %s", e)
            return None
        if value is not None:
            self.used = True
        return value if isinstance(value, dict) else None

    def write(self, record: dict[str, Any]) -> None:
        self.used = True
        self._store.write_pending(self._key_hash, json_file_bytes(record))

    def remove(self) -> None:
        if self.used:
            self._store.remove_pending(self._key_hash)


# Set by Cache.call and Cache.acall while their backend runs. A context variable, so the
# Cache's interface doesn't change, and it follows asyncio tasks and asyncio.to_thread.
_current_pending: contextvars.ContextVar[_Pending | None] = contextvars.ContextVar(
    "llmemo_pending", default=None
)


def current_pending() -> _Pending | None:
    """The pending record of the call being recorded, for llmemo's own backends."""
    return _current_pending.get()


@dataclass(frozen=True)
class CallInfo:
    """Identifies a call, for hooks (A5) and results."""

    request: Any
    label: str | None
    variant: str | None
    attempt: int
    tags: Mapping[str, str]
    extra: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Result:
    """The answer to a call (A4). `reply` is the logical reply, exactly as a later replay
    returns it (e.g. a float `1.0` comes back as `1`). `cached` is False when this call
    paid for the backend. `meta` is the entry's metadata (spec §5.4)."""

    reply: Any
    cached: bool
    entry_id: str
    """The entry's random ID (K11, spec §5.5). It says nothing about the request."""
    meta: dict[str, Any]
    info: CallInfo = field(repr=False)
    error: dict[str, Any] | None = field(default=None, repr=False)
    """The stored error, only for a hit on an error entry (seen by on_entry_used)."""


@dataclass(frozen=True)
class Problem:
    """One problem `Cache.verify()` found.

    `path` is the file's path relative to the cache root, e.g. `3fa/3fa….json`. `code` is
    one of the spec's error codes (§8), or `leftover-lock`, `leftover-temp`, or
    `unexpected-file`.
    """

    path: str
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.code}: {self.message}"


def _problem(path: str, e: FormatError) -> Problem:
    return Problem(path, e.code, str(e).split(": ", 1)[-1])


_VERIFY = "Cache.verify() finds the damaged file"


class Entry:
    """One entry in a cache, as `Cache.entries()` and `Cache.find()` return it. Don't
    construct one: its constructor takes private types that may change in any release.

    The entry file has been read and checked (spec §8 steps 2-5) when it's listed. `key`,
    `reply`, and `error` read their text and vector files when first used, so listing
    entries by their metadata reads no other files.
    """

    def __init__(self, ref: EntryRef, stored: Stored, load: Callable[[str], bytes]) -> None:
        self.entry_id: str = stored.entry_id
        """The entry's ID (K11, spec §5.5)."""
        self.meta: dict[str, Any] = stored.meta
        self.is_error: bool = stored.content_name == "error"
        self.failure_id: str | None = ref.failure_id
        """For a failure record (spec §5.3), its failure ID. None for an entry."""
        self._ref = ref
        self._stored = stored
        self._load = load

    def __repr__(self) -> str:
        kind = "failure record" if self.failure_id else "error entry" if self.is_error else "entry"
        return f"<llmemo {kind} {self.entry_id[:12]}>"

    @cached_property
    def key(self) -> dict[str, Any]:
        """The key envelope: `request`, `attempt`, and `label` and `variant` if given."""
        key = logical_key(self._stored, self._load)
        if key_hash_of(key) != self._ref.key_hash:
            e = FormatError("key-mismatch", "the stored key doesn't hash to its file name")
            e.add_note(f"llmemo: {_VERIFY}")
            raise e
        return key

    @property
    def request(self) -> Any:
        return self.key["request"]

    @property
    def label(self) -> str | None:
        return self.key.get("label")

    @property
    def variant(self) -> str | None:
        return self.key.get("variant")

    @property
    def attempt(self) -> int:
        attempt: int = self.key["attempt"]
        return attempt

    @cached_property
    def reply(self) -> Any:
        """The logical reply, as a hit returns it. None for an error entry."""
        return None if self.is_error else logical_content(self._stored, self._load)

    @cached_property
    def error(self) -> dict[str, Any] | None:
        """The stored error object (spec §5.3) of an error entry or failure record."""
        if not self.is_error:
            return None
        error: dict[str, Any] = logical_content(self._stored, self._load)
        return error


def default_recorded_by() -> str:
    """E2: `LLMEMO_RECORDED_BY` if set, else `ci`, `claude` (in Claude Code), or `developer`."""
    if os.environ.get("LLMEMO_RECORDED_BY"):
        return os.environ["LLMEMO_RECORDED_BY"]
    if os.environ.get("CI"):
        return "ci"
    if os.environ.get("CLAUDECODE") == "1":
        return "claude"
    return "developer"


def git_code_version(cwd: str | os.PathLike[str] | None = None) -> str | None:
    """E2: the current commit's short hash, plus `-dirty` if there are uncommitted changes.

    None if `cwd` isn't in a git work tree. Pass the result to `Cache(code_version=...)`.
    """

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout.strip()

    try:
        commit = git("rev-parse", "--short", "HEAD")
        dirty = git("status", "--porcelain", "--untracked-files=no") != ""
    except (OSError, subprocess.CalledProcessError):
        return None
    return commit + ("-dirty" if dirty else "")


def _now() -> str:
    t = datetime.now(UTC)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"  # X3


def _failure_id() -> str:
    t = datetime.now(UTC)
    return t.strftime("%Y%m%dT%H%M%S") + f"{t.microsecond // 1000:03d}Z-{secrets.token_hex(4)}"


class Cache:
    """A record-and-replay cache for LLM calls.

    `store` is a folder path (a FileStore) or a Store such as MemoryStore. `mode` must be
    given: `"record"` calls the backend on a miss and records the reply (M1), and
    `"replay"` raises CacheMiss instead (M2). The environment variable `LLMEMO_MODE`
    overrides it when set (M5).

    Options:
    - `failures`: what to do when the backend raises BackendError (no reply arrived, E5).
      `"discard"` saves nothing; `"save"` writes a failure record for diagnosis;
      `"replay"` writes an error entry, so later lookups raise the same error.
    - `spend_limit`: a number of US dollars, or a SpendLimit shared between caches (M6).
    - `tags`: added to the tags of every call this cache records.
    - `before_record`, `after_record`, `on_entry_used`: hooks (A5). `on_entry_used` sees
      every entry a call returns, hit or recorded, so it can collect entry IDs for pruning.
    - `ledger`: a Ledger that gets one row per backend call that reports a cost (M7).
    - `log_calls`: `"all"` (or True) prints one line per call to stderr, hits included;
      `"misses"` prints only calls that reached the backend (`recorded` and `failed`),
      which keeps a replayed run quiet; a callable gets every line instead (A7).
      Otherwise llmemo is quiet, apart from warnings.
    """

    def __init__(
        self,
        store: str | os.PathLike[str] | Store,
        *,
        mode: Mode,
        failures: Failures = "discard",
        spend_limit: float | SpendLimit | None = None,
        tags: Mapping[str, str] | None = None,
        recorded_by: str | None = None,
        code_version: str | None = None,
        before_record: Callable[[CallInfo], None] | None = None,
        after_record: Callable[[Result], None] | None = None,
        on_entry_used: Callable[[Result], None] | None = None,
        ledger: Ledger | None = None,
        log_calls: bool | LogCalls | Callable[[str], None] = False,
        max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> None:
        env_mode = os.environ.get("LLMEMO_MODE")
        if env_mode:
            if env_mode not in MODES:
                raise ValueError(f"LLMEMO_MODE must be 'record' or 'replay', not {env_mode!r}")
            mode = env_mode
        if mode not in MODES:
            raise ValueError(f"mode must be 'record' or 'replay', not {mode!r}")
        if failures not in ("discard", "save", "replay"):
            raise ValueError(f"failures must be 'discard', 'save', or 'replay', not {failures!r}")
        self._store: Store = (
            store if not isinstance(store, (str, os.PathLike)) else FileStore(store)
        )
        self._mode: Mode = mode
        self._failures: Failures = failures
        self._spend_limit: SpendLimit | None = (
            SpendLimit(spend_limit) if isinstance(spend_limit, (int, float)) else spend_limit
        )
        self._tags: dict[str, str] = dict(tags or {})
        self._recorded_by: str = recorded_by if recorded_by is not None else default_recorded_by()
        self._code_version = code_version
        self._before_record = before_record
        self._after_record = after_record
        self._on_entry_used = on_entry_used
        self._ledger = ledger
        self._max_entry_bytes = max_entry_bytes
        self._max_blob_bytes = max_blob_bytes
        self._stats = Stats()
        if log_calls is True or log_calls in ("all", "misses"):
            self._log: Callable[[str], None] | None = lambda line: print(line, file=sys.stderr)
        elif isinstance(log_calls, str):
            raise ValueError(f"log_calls must be 'all' or 'misses', not {log_calls!r}")
        else:
            self._log = log_calls or None
        self._log_hits = log_calls != "misses"
        self._mutex = threading.Lock()
        self._opened = False
        self._inflight: dict[KeyHash, Future[None]] = {}
        self._refreshed: set[KeyHash] = set()
        self._warned_refresh = False

    def __repr__(self) -> str:
        return f"Cache({self._store!r}, mode={self._mode!r})"

    # Public API -------------------------------------------------------------------------

    @property
    def mode(self) -> Mode:
        """The mode this cache runs in: `LLMEMO_MODE` if it's set (M5), else the `mode`
        argument."""
        return self._mode

    @property
    def spend_limit(self) -> SpendLimit | None:
        return self._spend_limit

    @property
    def stats(self) -> Stats:
        """A snapshot of the running totals (A4). Later calls don't change it. To start
        counting again, call `reset_stats()`."""
        return Stats() + self._stats

    def reset_stats(self) -> None:
        """Set the running totals back to zero."""
        self._stats.reset()

    def call(
        self,
        request: object,
        fn: Callable[[Any], object],
        *,
        label: str | None = None,
        variant: str | None = None,
        attempt: int = 0,
        tags: Mapping[str, str] | None = None,
        extra: Mapping[str, Any] | None = None,
        refresh: bool = False,
    ) -> Result:
        """Return the cached reply for this key, or call `fn(request)` and record it (A2).

        The key is `request` (any JSON value: every input that affects the reply, K2),
        with `label`, `variant`, and `attempt` (K3-K5). `tags` and `extra` are stored as
        metadata only (K6). `fn` returns a Reply or a bare JSON value; to have a failure
        saved, it raises BackendError. A value wrapped in `HashOnly` is stored by its hash
        only, and `fn` gets the value itself (#14).

        `refresh=True` calls the backend again and replaces the entry (M3, S7), at most
        once per key per Cache, so later calls in the same run hit the new entry. It's
        ignored in replay mode.
        """
        info, key, h = self._prepare(request, label, variant, attempt, tags, extra)
        while True:
            fresh = self._wants_refresh(h, refresh)
            if not fresh and (hit := self._hit(info, key, h)) is not None:
                return hit
            waiting = self._claim(h)
            if waiting is not None:
                waiting.result()  # another thread is recording it; look again when it's done
                continue
            try:
                while not self._store.try_lock(h):
                    if not fresh and (hit := self._hit(info, key, h)) is not None:
                        return hit
                    time.sleep(self._poll_s())
                try:
                    fresh = self._wants_refresh(h, refresh)
                    if not fresh and (hit := self._hit(info, key, h)) is not None:
                        return hit
                    started = self._before_call(info)
                    pending = _Pending(self._store, h)
                    token = _current_pending.set(pending)
                    try:
                        out = fn(without_hash_only(info.request))  # #14
                    except BackendError as e:
                        pending.remove()
                        self._save_failure(info, key, h, e, started, replace=fresh)
                        raise
                    finally:
                        _current_pending.reset(token)
                    try:
                        return self._finish(info, key, h, out, started, replace=fresh)
                    finally:
                        pending.remove()
                finally:
                    self._store.unlock(h)
            finally:
                self._release(h)

    async def acall(
        self,
        request: object,
        fn: Callable[[Any], Awaitable[object]],
        *,
        label: str | None = None,
        variant: str | None = None,
        attempt: int = 0,
        tags: Mapping[str, str] | None = None,
        extra: Mapping[str, Any] | None = None,
        refresh: bool = False,
    ) -> Result:
        """The async form of `call`, for an async backend. Coroutines and threads that need
        the same missing entry wait for one recorder (S6)."""
        info, key, h = self._prepare(request, label, variant, attempt, tags, extra)
        while True:
            fresh = self._wants_refresh(h, refresh)
            if not fresh and (hit := self._hit(info, key, h)) is not None:
                return hit
            waiting = self._claim(h)
            if waiting is not None:
                await asyncio.wrap_future(waiting)
                continue
            try:
                while not self._store.try_lock(h):
                    if not fresh and (hit := self._hit(info, key, h)) is not None:
                        return hit
                    await asyncio.sleep(self._poll_s())
                try:
                    fresh = self._wants_refresh(h, refresh)
                    if not fresh and (hit := self._hit(info, key, h)) is not None:
                        return hit
                    started = self._before_call(info)
                    pending = _Pending(self._store, h)
                    token = _current_pending.set(pending)
                    try:
                        out = await fn(without_hash_only(info.request))
                    except BackendError as e:
                        pending.remove()
                        self._save_failure(info, key, h, e, started, replace=fresh)
                        raise
                    finally:
                        _current_pending.reset(token)
                    try:
                        return self._finish(info, key, h, out, started, replace=fresh)
                    finally:
                        pending.remove()
                finally:
                    self._store.unlock(h)
            finally:
                self._release(h)

    def contains(
        self,
        request: object,
        *,
        label: str | None = None,
        variant: str | None = None,
        attempt: int = 0,
    ) -> bool:
        """Whether an entry exists for this key, without reading it, calling the backend,
        or changing the stats (A9)."""
        env = make_key(request, attempt=attempt, label=label, variant=variant)
        self._open()
        return self._store.entry_exists(EntryRef(key_hash_of(env)))

    def entries(self, *, failures: bool = False) -> Iterator[Entry]:
        """Every entry in the cache, lazily (#5). With `failures=True`, failure records
        (spec §5.3) are included too.

        Nothing is filtered here: there's no index, so check `meta`, `label`, and so on
        yourself. A damaged entry file raises FormatError, as a lookup would, and
        `verify()` finds it. The stats and hooks aren't affected.
        """
        self._open()
        for ref in self._store.entry_refs(failures):
            try:
                data = self._store.read_entry(ref, self._max_entry_bytes)
                if data is None:
                    continue  # removed meanwhile
                stored = parse_entry(data)
            except FormatError as e:
                e.add_note(f"llmemo: a damaged entry file in {self._store!r}; {_VERIFY}")
                raise
            yield Entry(ref, stored, self._load_blob)

    def remove(self, entries: Iterable[Entry]) -> int:
        """Delete these entries, error entries, and failure records, chosen from
        `entries()` or `find()`, and return how many were deleted (T10).

        Choose them by whatever you like, e.g. every saved failure with HTTP status 402:

            cache.remove(
                e for e in cache.entries(failures=True)
                if e.error is not None and e.error.get("httpStatus") == 402
            )

        A removed key misses, so the next call in record mode calls the backend again.
        Each file is read again first and deleted only if it still holds the same entry
        (by entry ID), so an entry refreshed since it was listed is kept. An entry whose
        key is being recorded or refreshed right now is skipped, with a warning. The text
        and vector files it used stay, since other entries may use them. The stats and
        hooks aren't affected.

        In a git repository, the deletions show as removed files to commit.
        """
        self._open()
        removed = 0
        for entry in list(entries):  # listing reads the files this deletes
            ref = entry._ref
            if ref.failure_id is not None:
                # A failure record has its own name and is never replaced (§5.3).
                removed += self._remove_if_same(ref, entry.entry_id)
                continue
            if not self._store.try_lock(ref.key_hash):
                log.warning(
                    "llmemo: entry %s is being recorded, so it wasn't removed", entry.entry_id
                )
                continue
            try:
                removed += self._remove_if_same(ref, entry.entry_id)
            finally:
                self._store.unlock(ref.key_hash)
        return removed

    def _remove_if_same(self, ref: EntryRef, entry_id: str) -> bool:
        data = self._store.read_entry(ref, self._max_entry_bytes)
        if data is None or parse_entry(data).entry_id != entry_id:
            return False  # already removed, or refreshed since it was listed
        return self._store.remove_entry(ref)

    def verify(self) -> list[Problem]:
        """Check every file in the cache (T5) and return the problems found, each with
        its path. An empty list means the cache is sound.

        It runs the reading checks of spec §8 on every entry and failure record, checks
        that each stored key hashes to its file's name and that every text and vector
        file is intact, and reports locks, temporary files, and files llmemo doesn't
        write. It changes nothing.

        The paths are hashes, so this is the one place llmemo shows them (K11). Use the
        result to fix the cache, and don't publish it for a private cache.
        """
        self._store.open(create=False)  # verify never creates a cache
        problems: list[Problem] = []

        # Text and vector files, each checked once.
        present = set(self._store.blob_names())
        good: set[str] = set()
        for name in sorted(present):
            try:
                decode_blob(self._load_blob(name), name.rsplit(".", 1)[1])
            except FormatError as e:
                problems.append(_problem(in_prefix_folder(name), e))
            else:
                good.add(name)

        # Entries and failure records. A text used by many keys is read once.
        load = lru_cache(maxsize=256)(self._load_blob)
        for ref in self._store.entry_refs(failures=True):
            try:
                data = self._store.read_entry(ref, self._max_entry_bytes)
                if data is None:
                    continue  # removed meanwhile
                stored = parse_entry(data)
                parts: tuple[tuple[Where, Any], ...] = (
                    ("key", stored.key),
                    (stored.content_name, stored.content),
                )
                for where, value in parts:
                    for name in refs(value, where):
                        path = in_prefix_folder(name)
                        if name not in present:
                            raise FormatError(
                                "blob-missing", f"it refers to {path}, which is missing"
                            )
                        if name not in good:
                            raise FormatError(
                                "blob-invalid", f"it refers to {path}, which is damaged"
                            )
                if key_hash_of(logical_key(stored, load)) != ref.key_hash:
                    raise FormatError(
                        "key-mismatch", "the stored key doesn't hash to the file's name"
                    )
                if stored.content_name == "error":
                    check_error(from_stored(stored.content, "error", load))
            except FormatError as e:
                hex_ = ref.key_hash.reveal_key_hash()  # key-hash-ok: verify shows paths (T5)
                name = entry_file_name(hex_, ref.failure_id)
                problems.append(_problem(in_prefix_folder(name), e))

        if isinstance(self._store, FileStore):
            problems += [Problem(*p) for p in self._store._unlisted_files()]
        return sorted(problems, key=lambda p: (p.path, p.code))

    def find(self, entry_id: str) -> Entry | None:
        """The entry (or failure record) with this entry ID (spec §5.5), or None. An ID
        from before a refresh finds nothing, since its reply was replaced. There's no
        index, so this reads entry files until it finds it."""
        for entry in self.entries(failures=True):
            if entry.entry_id == entry_id:
                return entry
        return None

    # Steps ------------------------------------------------------------------------------

    def _prepare(
        self,
        request: object,
        label: str | None,
        variant: str | None,
        attempt: int,
        tags: Mapping[str, str] | None,
        extra: Mapping[str, Any] | None,
    ) -> tuple[CallInfo, dict[str, Any], KeyHash]:
        key = make_key(request, attempt=attempt, label=label, variant=variant)
        merged = {**self._tags, **(tags or {})}
        for name, value in merged.items():
            if type(name) is not str or type(value) is not str:
                raise TypeError(f"tags must map strings to strings, not {name!r}: {value!r}")
        self._open()
        info = CallInfo(request, label, variant, key["attempt"], merged, extra)
        return info, key, key_hash_of(key)

    def _open(self) -> None:
        if self._opened:
            return
        with self._mutex:
            if not self._opened:
                self._store.open(create=self._mode == "record")
                self._opened = True

    def _poll_s(self) -> float:
        return getattr(self._store, "poll_s", 0.05)

    def _wants_refresh(self, h: KeyHash, refresh: bool) -> bool:
        """M3: replace this entry, unless this Cache already did, or it's in replay mode."""
        if not refresh:
            return False
        with self._mutex:
            if self._mode != "record":
                if not self._warned_refresh:
                    self._warned_refresh = True
                    log.warning("llmemo: refresh is ignored in replay mode")
                return False
            return h not in self._refreshed

    def _claim(self, h: KeyHash) -> Future[None] | None:
        """Claim an entry within this process. Returns another recorder's Future to wait
        on, or None if this caller now records it."""
        with self._mutex:
            if h in self._inflight:
                return self._inflight[h]
            self._inflight[h] = Future()
            return None

    def _release(self, h: KeyHash) -> None:
        with self._mutex:
            self._inflight.pop(h).set_result(None)

    def _load_blob(self, name: str) -> bytes:
        data = self._store.read_blob(name, self._max_blob_bytes)
        if data is None:
            raise FormatError("blob-missing", "a text or vector file it refers to is missing")
        if sha256_hex(data) != name.split(".", 1)[0]:
            raise FormatError("blob-mismatch", "a text or vector file doesn't match its name")
        return data

    def _hit(self, info: CallInfo, key: dict[str, Any], h: KeyHash) -> Result | None:
        """Look the key up (spec §8). None on a miss; raises CacheMiss in replay mode."""
        data = self._store.read_entry(EntryRef(h), self._max_entry_bytes)
        if data is None:
            if self._mode == "replay":
                missing = None
                if isinstance(self._store, FileStore) and not self._store.root.exists():
                    missing = str(self._store.root)  # spec §7.1: nothing recorded yet
                raise CacheMiss(info.label, info.variant, info.attempt, missing_folder=missing)
            return None
        try:
            stored = parse_entry(data)
            check_key_matches(stored, key, self._load_blob)
            content = logical_content(stored, self._load_blob)
        except FormatError as e:
            e.add_note(f"llmemo: the entry for {_describe(info)} in {self._store!r}; {_VERIFY}")
            raise
        if stored.content_name == "error":
            result = Result(None, True, stored.entry_id, stored.meta, info, content)
        else:
            result = Result(content, True, stored.entry_id, stored.meta, info)
        self._stats._add(info.label, stored.meta, cached=True)
        if self._log_hits:
            self._log_line("hit", result)
        if self._on_entry_used:
            self._on_entry_used(result)
        if result.error is not None:
            raise ReplayedError(stored.entry_id, result.error)
        return result

    def _before_call(self, info: CallInfo) -> float:
        if self._spend_limit is not None:
            self._spend_limit._check()
        if self._before_record:
            self._before_record(info)
        return time.monotonic()

    def _meta(self, info: CallInfo, started: float, reply: Reply | None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "recordedAt": _now(),
            "recordedBy": self._recorded_by,
            "latencyMs": round((time.monotonic() - started) * 1000),
        }
        if reply is not None:
            usage = reply.usage.to_json() if reply.usage else {}
            optional = {
                "usage": usage or None,
                "costUsd": reply.cost_usd,
                "servedModel": reply.served_model,
                "servedBy": reply.served_by,
                "toolVersion": reply.tool_version,
                "billing": reply.billing,
                "batchId": reply.batch_id,
            }
            meta.update({k: v for k, v in optional.items() if v is not None})
        if self._code_version is not None:
            meta["codeVersion"] = self._code_version
        if info.tags:
            meta["tags"] = dict(info.tags)
        if info.extra:
            meta["extra"] = dict(info.extra)
        return meta

    def _write(self, built: Built, replace: bool) -> bool:
        """Write the blobs, then the entry (spec §7.2). False if another writer won."""
        for name, data in built.blobs.items():
            self._store.write_blob(name, data)
        ref = EntryRef(built.key_hash)
        if replace:
            self._store.replace_entry(ref, built.data)
            return True
        return self._store.publish_entry(ref, built.data)

    def _finish(
        self,
        info: CallInfo,
        key: dict[str, Any],
        h: KeyHash,
        out: object,
        started: float,
        replace: bool,
    ) -> Result:
        reply = out if isinstance(out, Reply) else Reply(out)
        meta = self._meta(info, started, reply)
        limit = self._spend_limit
        if (
            limit is not None
            and not limit._charge(reply.cost_usd)
            and not limit._warned_unknown_cost
        ):
            limit._warned_unknown_cost = True
            log.warning("llmemo: a backend reported no cost, so the spending limit can't count it")
        entry_id = new_entry_id()  # spec §5.5
        winner: Stored | None = None
        duplicate = False
        try:
            try:
                built = build_entry(
                    key,
                    meta,
                    entry_id=entry_id,
                    reply=reply.value,
                )
            except FormatError as e:
                e.add_note("The backend's reply or metadata isn't valid, so it wasn't recorded.")
                raise
            if not self._write(built, replace):
                # Another writer recorded it first (S5). The ledger row names its entry.
                duplicate = True
                data = self._store.read_entry(EntryRef(h), self._max_entry_bytes)
                winner = parse_entry(data or b"")
                check_key_matches(winner, key, self._load_blob)
                entry_id = winner.entry_id
        finally:
            # M7: the call was paid for, whether or not its reply could be recorded.
            self._ledger_row(info, meta, entry_id, duplicate)
        if winner is not None:
            log.warning(
                "llmemo: entry %s was recorded by another writer first; this call's reply was"
                " discarded and the backend was paid twice (S5)",
                entry_id,
            )
            stored = winner
            load: Callable[[str], bytes] = self._load_blob
        else:
            stored = parse_entry(built.data)  # what a replay will return, e.g. 1.0 -> 1
            load = built.blobs.__getitem__
            if replace:
                with self._mutex:
                    self._refreshed.add(h)
        content = logical_content(stored, load)
        if stored.content_name == "error":
            raise ReplayedError(stored.entry_id, content)
        result = Result(content, False, stored.entry_id, stored.meta, info)
        self._stats._add(info.label, meta, cached=False)
        self._log_line("recorded", result)
        if self._after_record:
            self._after_record(result)
        if self._on_entry_used:
            self._on_entry_used(result)
        return result

    def _ledger_row(
        self, info: CallInfo, meta: dict[str, Any], entry_id: str, duplicate: bool
    ) -> None:
        cost = meta.get("costUsd")
        if self._ledger is None or not isinstance(cost, (int, float)):
            return
        self._ledger._record_call(
            entry_id=entry_id,
            attempt=info.attempt,
            cost_usd=cost,
            at=meta["recordedAt"],
            by=meta["recordedBy"],
            label=info.label,
            variant=info.variant,
            model=meta.get("servedModel"),
            billing=meta.get("billing"),
            code_version=meta.get("codeVersion"),
            duplicate=duplicate,
            batch_id=meta.get("batchId"),
        )

    def _save_failure(
        self,
        info: CallInfo,
        key: dict[str, Any],
        h: KeyHash,
        error: BackendError,
        started: float,
        replace: bool,
    ) -> None:
        """E5: no reply arrived. Save it only if asked to."""
        if self._failures == "discard" or error.kind in ACCOUNT_KINDS:
            # A usage limit or missing credit is about the account, not the request
            # (spec §5.3, #13). With
            # nothing saved there's no entry ID, and the key hash is never logged (K11).
            self._log_line_info("failed", info, error.kind, None)
            return
        built = build_entry(
            key,
            self._meta(info, started, None),
            entry_id=new_entry_id(),
            error=error.to_json(),
        )
        self._log_line_info("failed", info, error.kind, built.entry_id)
        if self._failures == "save":
            for name, data in built.blobs.items():
                self._store.write_blob(name, data)
            self._store.publish_entry(EntryRef(h, _failure_id()), built.data)
        elif not self._write(built, replace):
            log.warning(
                "llmemo: an entry for %s already exists, so the error entry wasn't written",
                _describe(info),
            )

    def _log_line(self, what: str, result: Result) -> None:
        if self._log:
            cost = result.meta.get("costUsd")
            detail = f"${cost:.6f}" if cost is not None else ""
            self._log_line_info(what, result.info, detail, result.entry_id)

    def _log_line_info(self, what: str, info: CallInfo, detail: str, entry_id: str | None) -> None:
        if self._log:
            parts = [f"llmemo {what}"] + ([entry_id[:12]] if entry_id else [])
            parts += [
                f"{n}={v}" for n, v in (("label", info.label), ("variant", info.variant)) if v
            ]
            if info.attempt:
                parts.append(f"attempt={info.attempt}")
            if detail:
                parts.append(detail)
            self._log(" ".join(parts))


def _describe(info: CallInfo) -> str:
    """A call, for messages, without its key hash (K11)."""
    parts = [f"label={info.label!r}"] if info.label is not None else []
    if info.variant is not None:
        parts.append(f"variant={info.variant!r}")
    return ", ".join([*parts, f"attempt={info.attempt}"])
