"""Behavior of the Cache, with fake backends.

The backends here are fakes on purpose: they produce what a real call can't on demand
(exact replies to compare, failures, slow calls, races). Live calls are in test_live.py.
"""

from __future__ import annotations

import asyncio
import datetime
import decimal
import enum
import errno
import json
import logging
import multiprocessing
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from llmemo import (
    BackendError,
    Cache,
    CacheMiss,
    FileStore,
    FormatError,
    LlmemoError,
    MemoryStore,
    ReplayedError,
    Reply,
    Result,
    SpendLimit,
    SpendLimitExceeded,
    Stats,
    Usage,
    Vector,
)
from llmemo._entry import EntryRef, KeyHash, key_hash_of, make_key
from llmemo._stored import sha256_hex


@pytest.fixture(autouse=True)
def _no_env_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLMEMO_MODE", raising=False)


class Counter:
    """A fake backend that counts its calls and echoes the request."""

    def __init__(self, delay: float = 0.0, cost: float | None = 0.01) -> None:
        self.calls = 0
        self.delay = delay
        self.cost = cost
        self._mutex = threading.Lock()

    def __call__(self, request: Any) -> Reply:
        with self._mutex:
            self.calls += 1
        time.sleep(self.delay)
        return Reply(
            {"echo": request},
            usage=Usage(input_tokens=10, output_tokens=2),
            cost_usd=self.cost,
            served_model="fake-1",
        )


REQUEST = {"model": "fake-1", "prompt": "Say hi."}


def get_key_hash_of_request(
    request: object, *, label: str | None = None, variant: str | None = None, attempt: int = 0
) -> str:
    """An entry's file name stem, so a test can find, damage, or lock its files."""
    h = key_hash_of(make_key(request, attempt=attempt, label=label, variant=variant))
    return h.reveal_key_hash()  # key-hash-ok: tests find entry files on disk


# Values that aren't JSON (spec §1, the Python list in spec/vectors/README.md) ------------


class Color(enum.Enum):
    RED = "red"


class Shade(enum.StrEnum):
    DARK = "dark"


@pytest.mark.parametrize(
    "bad",
    [
        (1, 2),
        {1, 2},
        b"bytes",
        decimal.Decimal("1.5"),
        datetime.datetime(2026, 11, 20, tzinfo=datetime.UTC),
        Color.RED,
        Shade.DARK,
        {1: "non-string member name"},
        float("nan"),
        float("inf"),
        -0.0,
        2**53,
        1e16,
    ],
    ids=repr,
)
def test_python_values_rejected(bad: object) -> None:
    with pytest.raises(FormatError) as e:
        make_key({"x": [bad]})
    assert e.value.code == "invalid-value"


def test_bool_attempt_rejected() -> None:
    with pytest.raises(FormatError) as e:
        make_key({}, attempt=True)
    assert e.value.code == "invalid-key"


def test_integral_float_attempt_is_an_integer() -> None:
    assert make_key({}, attempt=2.0) == make_key({}, attempt=2)


# Modes (M1, M2, M5) ----------------------------------------------------------------------


def test_record_then_replay(tmp_path: Path) -> None:
    backend = Counter()
    rec = Cache(tmp_path / "c", mode="record")
    first = rec.call(REQUEST, backend, label="greet", tags={"run": "a"}, extra={"timeoutS": 5})
    assert not first.cached
    assert first.reply == {"echo": REQUEST}
    assert first.meta["usage"] == {"inputTokens": 10, "outputTokens": 2}
    assert first.meta["tags"] == {"run": "a"}
    assert first.meta["extra"] == {"timeoutS": 5}
    assert first.meta["servedModel"] == "fake-1"
    second = rec.call(REQUEST, backend, label="greet")
    assert second.cached and second.reply == first.reply
    assert second.meta == first.meta
    rep = Cache(tmp_path / "c", mode="replay").call(REQUEST, backend, label="greet")
    assert rep.cached and rep.reply == first.reply
    assert backend.calls == 1
    assert (tmp_path / "c" / "llmemo.json").is_file()


def test_record_returns_what_replay_returns() -> None:
    """A recorded reply is returned as it reads back, so record and replay runs agree."""
    store = MemoryStore()
    rec = Cache(store, mode="record").call({}, lambda r: {"x": 1.0, "v": Vector([0.1], "f32")})
    rep = Cache(store, mode="replay").call({}, lambda r: None)
    assert rec.reply == rep.reply == {"x": 1, "v": [0.10000000149011612]}
    assert type(rec.reply["x"]) is int


def test_miss_in_replay_names_the_key(tmp_path: Path) -> None:
    Cache(tmp_path / "c", mode="record")  # opening lazily: nothing created yet
    store = MemoryStore()
    with pytest.raises(CacheMiss) as e:
        Cache(store, mode="replay").call(
            REQUEST, Counter(), label="greet", variant="t-1", attempt=2
        )
    msg = str(e.value)
    for part in (
        "label='greet'",
        "variant='t-1'",
        "attempt=2",
        "LLMEMO_MODE=record",
    ):
        assert part in msg
    assert get_key_hash_of_request(REQUEST, label="greet") not in msg  # K11


def test_replay_before_the_first_recording_misses(tmp_path: Path) -> None:
    """Spec §7.1: a cache folder that doesn't exist yet is empty, and the miss says so."""
    folder = tmp_path / "sim" / "cache"
    cache = Cache(folder, mode="replay")
    assert not cache.contains(REQUEST)
    with pytest.raises(CacheMiss) as e:
        cache.call(REQUEST, Counter())
    assert e.value.missing_folder == str(folder)
    assert f"The cache folder {folder} doesn't exist yet" in str(e.value)
    assert not folder.exists()  # replay never creates it
    Cache(folder, mode="record").call(REQUEST, Counter())
    with pytest.raises(CacheMiss) as e:
        cache.call(REQUEST, Counter(), variant="other")
    assert e.value.missing_folder is None


def test_replay_wont_read_a_folder_that_isnt_a_cache(tmp_path: Path) -> None:
    with pytest.raises(FormatError) as e:
        Cache(tmp_path, mode="replay").call(REQUEST, Counter())
    assert e.value.code == "not-a-cache"


def test_record_wont_take_over_a_folder_that_isnt_a_cache(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("mine")
    with pytest.raises(FormatError) as e:
        Cache(tmp_path, mode="record").call(REQUEST, Counter())
    assert e.value.code == "not-a-cache"


def test_record_finishes_a_cache_another_process_is_creating(tmp_path: Path) -> None:
    """A race seen in CI: another process has written .gitattributes but not llmemo.json."""
    (tmp_path / ".gitattributes").write_bytes(b"# partly created\n")
    (tmp_path / "llmemo.0123456789abcdef.tmp").write_bytes(b"")
    assert Cache(tmp_path, mode="record").call(REQUEST, lambda r: "ok").reply == "ok"
    assert (tmp_path / "llmemo.json").is_file()


def test_mode_is_required_and_checked() -> None:
    with pytest.raises(TypeError):
        Cache(MemoryStore())  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        Cache(MemoryStore(), mode="read-write")  # type: ignore[arg-type]


def test_env_overrides_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLMEMO_MODE", "replay")
    assert Cache(MemoryStore(), mode="record").mode == "replay"
    monkeypatch.setenv("LLMEMO_MODE", "sometimes")
    with pytest.raises(ValueError):
        Cache(MemoryStore(), mode="record")


def test_key_parts_separate_entries() -> None:
    backend = Counter()
    cache = Cache(MemoryStore(), mode="record")
    ids = {
        cache.call(REQUEST, backend).entry_id,
        cache.call(REQUEST, backend, variant="t-2").entry_id,
        cache.call(REQUEST, backend, attempt=1).entry_id,
        cache.call(REQUEST, backend, label="x").entry_id,
        cache.call({**REQUEST, "temperature": None}, backend).entry_id,  # null isn't absent
    }
    assert len(ids) == backend.calls == 5
    # Metadata isn't part of the key (K6).
    assert cache.call(REQUEST, backend, tags={"t": "1"}, extra={"timeoutS": 1}).cached


def test_contains_changes_nothing() -> None:
    cache = Cache(MemoryStore(), mode="record")
    assert not cache.contains(REQUEST, label="greet")
    cache.call(REQUEST, Counter(), label="greet")
    assert cache.contains(REQUEST, label="greet")
    assert not cache.contains(REQUEST)
    assert cache.stats.total.calls == 1


def test_bare_values_and_large_text(tmp_path: Path) -> None:
    long = "line\n" * 300
    cache = Cache(tmp_path / "c", mode="record")
    result = cache.call({"system": long, "prompt": "hi"}, lambda r: long + "reply")
    assert result.reply == long + "reply"
    texts = list((tmp_path / "c").rglob("*.txt"))
    assert len(texts) == 2  # the system prompt and the reply, each stored once (S4)
    again = Cache(tmp_path / "c", mode="replay").call({"system": long, "prompt": "hi"}, no_call)
    assert again.reply == long + "reply"


def no_call(request: Any) -> Any:
    raise AssertionError("must not call the backend")


def test_invalid_reply_isnt_recorded() -> None:
    cache = Cache(MemoryStore(), mode="record")
    with pytest.raises(FormatError) as e:
        cache.call({}, lambda r: {"when": datetime.date(2026, 1, 1)})
    assert e.value.code == "invalid-value"
    assert not cache.contains({})


def test_damaged_entry_is_an_error_not_a_miss(tmp_path: Path) -> None:
    cache = Cache(tmp_path / "c", mode="record")
    cache.call(REQUEST, lambda r: "fixed")
    eid = get_key_hash_of_request(REQUEST)
    path = tmp_path / "c" / eid[:3] / f"{eid}.json"
    path.write_text(path.read_text().replace('"Say hi."', '"Say bye."'))
    with pytest.raises(FormatError) as e:
        Cache(tmp_path / "c", mode="record").call(REQUEST, no_call)
    assert e.value.code == "key-mismatch"


# Refresh (M3, S7) ------------------------------------------------------------------------


def test_refresh_replaces_selected_entries_once(tmp_path: Path) -> None:
    replies = iter(["old", "new", "unused"])
    first = Cache(tmp_path / "c", mode="record")
    first.call(REQUEST, lambda r: next(replies), label="a")
    first.call(REQUEST, lambda r: "b-old", label="b")

    cache = Cache(tmp_path / "c", mode="record")
    refreshed = cache.call(REQUEST, lambda r: next(replies), label="a", refresh=True)
    assert refreshed.reply == "new" and not refreshed.cached
    again = cache.call(REQUEST, lambda r: next(replies), label="a", refresh=True)
    assert again.reply == "new" and again.cached  # once per Cache
    assert cache.call(REQUEST, no_call, label="b").reply == "b-old"  # not asked to refresh
    assert Cache(tmp_path / "c", mode="replay").call(REQUEST, no_call, label="a").reply == "new"
    assert not list((tmp_path / "c").rglob("*.tmp"))
    fresh = cache.call({"n": "new"}, lambda r: "first", refresh=True)  # nothing to replace
    assert fresh.reply == "first" and not fresh.cached


def test_refresh_is_ignored_in_replay(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    Cache(tmp_path / "c", mode="record").call(REQUEST, lambda r: "kept")
    replay = Cache(tmp_path / "c", mode="replay")
    with caplog.at_level(logging.WARNING, "llmemo"):
        for _ in range(2):
            assert replay.call(REQUEST, no_call, refresh=True).reply == "kept"
    assert sum("ignored in replay" in m for m in caplog.messages) == 1


# Failures (E5) ---------------------------------------------------------------------------


def failing(request: Any) -> Any:
    raise BackendError("http", "503 Service Unavailable\nupstream", http_status=503)


def test_failure_discarded_by_default() -> None:
    store = MemoryStore()
    with pytest.raises(BackendError):
        Cache(store, mode="record").call(REQUEST, failing)
    assert not store._blobs and not store._entries


def test_failure_saved_for_diagnosis(tmp_path: Path) -> None:
    cache = Cache(tmp_path / "c", mode="record", failures="save")
    for _ in range(2):
        with pytest.raises(BackendError):
            cache.call(REQUEST, failing)
    records = list((tmp_path / "c").rglob("*.failure.json"))
    assert len(records) == 2
    assert not cache.contains(REQUEST)  # failure records don't affect lookups
    assert cache.call(REQUEST, lambda r: "ok").reply == "ok"


def test_failure_replayed_on_purpose() -> None:
    store = MemoryStore()
    with pytest.raises(BackendError):
        Cache(store, mode="record", failures="replay").call(REQUEST, failing)
    used: list[Result] = []
    with pytest.raises(ReplayedError) as e:
        Cache(store, mode="replay", on_entry_used=used.append).call(REQUEST, no_call)
    assert e.value.http_status == 503 and e.value.kind == "http"
    assert e.value.message == "503 Service Unavailable\nupstream"
    assert len(used) == 1 and used[0].error is not None


def test_other_exceptions_arent_saved() -> None:
    store = MemoryStore()

    def buggy(request: Any) -> Any:
        raise KeyError("bug")

    with pytest.raises(KeyError):
        Cache(store, mode="record", failures="save").call(REQUEST, buggy)
    assert not store._blobs and not store._entries


# Stats, hooks, and the spending limit (A4, A5, M6) ---------------------------------------


def test_stats() -> None:
    store = MemoryStore()
    cache = Cache(store, mode="record")
    cache.call(REQUEST, Counter(cost=0.25), label="a")
    cache.call(REQUEST, Counter(cost=0.25), label="a")
    cache.call(REQUEST, Counter(cost=0.5), label="b")
    t = cache.stats.total
    assert (t.hits, t.misses) == (1, 2)
    assert t.uncached_cost_usd == 0.75 and t.cached_cost_usd == 0.25
    assert t.cost_without_cache_usd == 1.0
    assert t.uncached_tokens == {"inputTokens": 20, "outputTokens": 4}
    by_label = cache.stats.by_label()
    assert by_label["a"].hits == 1 and by_label["b"].misses == 1
    assert cache.stats.by_model()["fake-1"].calls == 3
    combined = Stats.from_json(cache.stats.to_json()) + cache.stats
    assert combined.total.calls == 6
    snapshot = cache.stats
    cache.call(REQUEST, Counter(cost=0.5), label="b")
    assert snapshot.total.calls == 3 and cache.stats.total.calls == 4  # a snapshot
    cache.reset_stats()
    assert cache.stats.total.calls == 0


def test_hooks_order() -> None:
    events: list[str] = []
    cache = Cache(
        MemoryStore(),
        mode="record",
        before_record=lambda info: events.append(f"before {info.label}"),
        after_record=lambda r: events.append(f"after {r.cached}"),
        on_entry_used=lambda r: events.append(f"used {r.cached}"),
    )
    cache.call(REQUEST, Counter(), label="a")
    cache.call(REQUEST, Counter(), label="a")
    assert events == ["before a", "after False", "used False", "used True"]


def test_spend_limit_stops_calls() -> None:
    limit = SpendLimit(0.02)
    a = Cache(MemoryStore(), mode="record", spend_limit=limit)
    b = Cache(MemoryStore(), mode="record", spend_limit=limit)
    a.call({"n": 1}, Counter(cost=0.01))
    b.call({"n": 2}, Counter(cost=0.01))
    with pytest.raises(SpendLimitExceeded):
        a.call({"n": 3}, Counter(cost=0.01))
    assert a.call({"n": 1}, no_call).cached  # hits are free
    assert limit.spent_usd == pytest.approx(0.02)


def test_unknown_cost_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    cache = Cache(MemoryStore(), mode="record", spend_limit=1.0)
    with caplog.at_level(logging.WARNING, "llmemo"):
        cache.call({"n": 1}, lambda r: "free?")
        cache.call({"n": 2}, lambda r: "free?")
    assert sum("reported no cost" in m for m in caplog.messages) == 1


def test_log_lines() -> None:
    lines: list[str] = []
    cache = Cache(MemoryStore(), mode="record", log_calls=lines.append)
    cache.call(REQUEST, Counter(), label="greet")
    cache.call(REQUEST, Counter(), label="greet")
    assert [line.split()[1] for line in lines] == ["recorded", "hit"]
    assert all("label=greet" in line for line in lines)


def test_log_misses_only(capsys: pytest.CaptureFixture[str]) -> None:
    """#6: "misses" prints calls that reached the backend, not hits."""
    cache = Cache(MemoryStore(), mode="record", log_calls="misses")
    cache.call(REQUEST, Counter(), label="greet")
    cache.call(REQUEST, Counter(), label="greet")

    def fail(request: Any) -> str:
        raise BackendError("timeout", "too slow")

    with pytest.raises(BackendError):
        cache.call({"n": 2}, fail)
    lines = capsys.readouterr().err.splitlines()
    assert [line.split()[1] for line in lines] == ["recorded", "failed"]


def test_log_calls_checked() -> None:
    with pytest.raises(ValueError, match="log_calls"):
        Cache(MemoryStore(), mode="record", log_calls="hits")  # type: ignore[arg-type]


# Parallel recording (S5, S6) -------------------------------------------------------------


def test_threads_pay_once(tmp_path: Path) -> None:
    backend = Counter(delay=0.2)
    cache = Cache(tmp_path / "c", mode="record")
    results: list[Result] = []
    threads = [
        threading.Thread(target=lambda: results.append(cache.call(REQUEST, backend)))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert backend.calls == 1
    assert sum(not r.cached for r in results) == 1
    assert not list((tmp_path / "c").rglob("*.lock"))


def test_coroutines_pay_once() -> None:
    calls = 0

    async def backend(request: Any) -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.1)
        return "hi"

    async def main() -> list[Result]:
        cache = Cache(MemoryStore(), mode="record")
        return await asyncio.gather(*(cache.acall(REQUEST, backend) for _ in range(8)))

    results = asyncio.run(main())
    assert calls == 1 and [r.reply for r in results] == ["hi"] * 8


def test_sync_call_inside_a_running_loop() -> None:
    """A3: the sync API works where an event loop is already running, as in Jupyter."""

    async def main() -> Result:
        return Cache(MemoryStore(), mode="record").call(REQUEST, Counter())

    assert asyncio.run(main()).reply == {"echo": REQUEST}


def _record_in_process(root: str, log_path: str) -> None:
    def backend(request: Any) -> str:
        with open(log_path, "a") as f:
            f.write("called\n")
        time.sleep(0.5)
        return "hi"

    store = FileStore(root, poll_s=0.05)
    assert Cache(store, mode="record").call(REQUEST, backend).reply == "hi"


def test_processes_pay_once(tmp_path: Path) -> None:
    root, log_path = str(tmp_path / "c"), str(tmp_path / "calls.log")
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_record_in_process, args=(root, log_path)) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
    assert [p.exitcode for p in procs] == [0] * 4
    assert Path(log_path).read_text() == "called\n"
    assert not list(Path(root).rglob("*.lock")) and not list(Path(root).rglob("*.tmp"))


def test_lost_race_warns_and_returns_the_winner(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "c"

    def backend(request: Any) -> str:
        # Another writer that ignores the lock publishes the same entry meanwhile.
        winner = Cache(FileStore(root), mode="record")
        info, key, h = winner._prepare(REQUEST, None, None, 0, None, None)
        winner._finish(info, key, h, "winner", time.monotonic(), replace=False)
        return "loser"

    with caplog.at_level(logging.WARNING, "llmemo"):
        result = Cache(FileStore(root), mode="record").call(REQUEST, backend)
    assert result.reply == "winner" and not result.cached
    assert any("paid twice" in m for m in caplog.messages)


# Locks (spec §7.3) -----------------------------------------------------------------------


def test_lock_is_refreshed_during_a_long_call(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "c", lock_refresh_s=0.1, lock_stale_s=0.5)
    cache = Cache(store, mode="record")
    eid = get_key_hash_of_request(REQUEST)
    lock = store.root / eid[:3] / f"{eid}.lock"
    mtimes: list[float] = []

    def slow(request: Any) -> str:
        for _ in range(4):
            mtimes.append(lock.stat().st_mtime)
            time.sleep(0.15)
        return "done"

    cache.call(REQUEST, slow)
    assert mtimes[-1] > mtimes[0]
    assert not lock.exists()


def test_abandoned_lock_is_taken_over(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = FileStore(tmp_path / "c", lock_refresh_s=0.1, lock_stale_s=0.5, poll_s=0.05)
    cache = Cache(store, mode="record")
    cache._open()
    eid = get_key_hash_of_request(REQUEST)
    lock = store.root / eid[:3] / f"{eid}.lock"
    lock.parent.mkdir(exist_ok=True)
    lock.write_text("{}")  # a crashed process's lock
    old = time.time() - 10
    os.utime(lock, (old, old))
    with caplog.at_level(logging.WARNING, "llmemo"):
        assert cache.call(REQUEST, lambda r: "ok").reply == "ok"
    assert not lock.exists()
    assert any("abandoned lock" in m for m in caplog.messages)
    assert not any(eid in m for m in caplog.messages)  # K11


def test_waits_for_a_live_lock(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "c", poll_s=0.05)
    holder = Cache(store, mode="record")
    eid = get_key_hash_of_request(REQUEST)
    holder._open()
    assert store.try_lock(KeyHash(eid))  # as if another process were recording it

    def finish() -> None:
        time.sleep(0.3)
        info, key, h = holder._prepare(REQUEST, None, None, 0, None, None)
        holder._finish(info, key, h, "from the holder", time.monotonic(), replace=False)
        store.unlock(h)

    t = threading.Thread(target=finish)
    t.start()
    waiter = Cache(FileStore(tmp_path / "c", poll_s=0.05), mode="record")
    result = waiter.call(REQUEST, no_call)
    t.join()
    assert result.reply == "from the holder" and result.cached


def test_cleanup_removes_old_temp_files(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "c")
    Cache(store, mode="record").call(REQUEST, Counter())
    folder = next(p for p in (tmp_path / "c").iterdir() if p.is_dir())
    old_tmp, new_tmp = folder / "a.0000000000000000.tmp", folder / "b.0000000000000000.tmp"
    old_tmp.write_text("")
    new_tmp.write_text("")
    old = time.time() - 7200
    os.utime(old_tmp, (old, old))
    assert store.cleanup() == 1
    assert new_tmp.exists() and not old_tmp.exists()


def test_memory_layer(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "c", memory=True)
    cache = Cache(store, mode="record")
    cache.call(REQUEST, Counter())
    for p in (tmp_path / "c").rglob("*.json"):
        if p.name != "llmemo.json":
            p.unlink()
    assert cache.call(REQUEST, no_call).cached


def test_stale_must_exceed_refresh() -> None:
    with pytest.raises(ValueError):
        FileStore("x", lock_refresh_s=10, lock_stale_s=15)


# Listing entries (#5) --------------------------------------------------------------------


def test_entries_lists_every_entry(tmp_path: Path) -> None:
    cache = Cache(tmp_path / "c", mode="record", failures="save")
    cache.call(REQUEST, Counter(), label="greet", tags={"game": "g1"})
    cache.call({"n": 2}, Counter(), variant="trial-2", attempt=1, tags={"game": "g2"})
    with pytest.raises(BackendError):
        cache.call({"n": 3}, failing)
    folder = next(p for p in (tmp_path / "c").iterdir() if p.is_dir())
    (folder / f"{folder.name}x.0000000000000000.tmp").write_text("")  # never listed

    entries = list(Cache(tmp_path / "c", mode="replay").entries())
    assert len(entries) == 2
    g1 = next(e for e in entries if e.meta["tags"]["game"] == "g1")
    assert (g1.label, g1.variant, g1.attempt, g1.request) == ("greet", None, 0, REQUEST)
    assert g1.reply == {"echo": REQUEST} and not g1.is_error and g1.error is None
    assert g1.entry_id != get_key_hash_of_request(REQUEST, label="greet")
    g2 = next(e for e in entries if e.meta["tags"]["game"] == "g2")
    assert (g2.variant, g2.attempt) == ("trial-2", 1)

    with_failures = list(cache.entries(failures=True))
    [record] = [e for e in with_failures if e.failure_id]
    assert record.is_error and record.reply is None and record.error is not None
    assert record.error["httpStatus"] == 503 and record.request == {"n": 3}


def test_entries_in_memory_and_before_recording(tmp_path: Path) -> None:
    store = MemoryStore()
    Cache(store, mode="record").call(REQUEST, Counter())
    assert [e.request for e in Cache(store, mode="replay").entries()] == [REQUEST]
    assert list(Cache(tmp_path / "none", mode="replay").entries()) == []


def test_entries_read_text_only_when_used() -> None:
    store = MemoryStore()
    long_reply = "line 1\nline 2"
    Cache(store, mode="record").call(REQUEST, lambda r: long_reply, tags={"t": "x"})
    for name in [n for n in store._blobs if n.endswith(".txt")]:
        del store._blobs[name]
    [entry] = Cache(store, mode="replay").entries()
    assert entry.meta["tags"] == {"t": "x"}  # listing needs no text file
    with pytest.raises(FormatError) as e:
        _ = entry.reply
    assert e.value.code == "blob-missing"


def test_entries_check_files(tmp_path: Path) -> None:
    cache = Cache(tmp_path / "c", mode="record")
    cache.call(REQUEST, Counter())
    [path] = [p for p in (tmp_path / "c").rglob("*.json") if p.name != "llmemo.json"]
    other = "0" * 64
    renamed = tmp_path / "c" / "000" / f"{other}.json"
    renamed.parent.mkdir()
    path.rename(renamed)
    [entry] = cache.entries()
    with pytest.raises(FormatError) as e:
        _ = entry.key
    assert e.value.code == "key-mismatch"
    renamed.write_text(renamed.read_text().replace("Say hi.", "Say bye."))
    with pytest.raises(FormatError) as e:
        list(cache.entries())
    assert e.value.code == "content-mismatch"


# Removing entries -----------------------------------------------------------------------


def test_remove_saved_failures(tmp_path: Path) -> None:
    """Saved failures stop replaying once removed, and the call is made again."""
    root = tmp_path / "c"
    saving = Cache(root, mode="record", failures="save")
    with pytest.raises(BackendError):
        saving.call({"n": 1}, failing)
    with pytest.raises(BackendError):
        Cache(root, mode="record", failures="replay").call(REQUEST, failing)
    saving.call({"n": 2}, Counter())
    cache = Cache(root, mode="record", failures="replay")
    with pytest.raises(ReplayedError):
        cache.call(REQUEST, no_call)

    removed = cache.remove(
        e
        for e in cache.entries(failures=True)
        if e.error is not None and e.error.get("httpStatus") == 503
    )
    assert removed == 2  # the failure record and the error entry
    assert [e.request for e in cache.entries(failures=True)] == [{"n": 2}]
    assert cache.call(REQUEST, lambda r: "ok").reply == "ok"
    assert cache.verify() == []


def test_remove_any_entry() -> None:
    store = MemoryStore()
    cache = Cache(store, mode="record")
    cache.call(REQUEST, Counter(), label="a")
    cache.call(REQUEST, Counter(), label="b")
    assert cache.remove(e for e in cache.entries() if e.label == "a") == 1
    assert [e.label for e in cache.entries()] == ["b"]
    assert not cache.contains(REQUEST, label="a")


def test_remove_twice_removes_nothing(tmp_path: Path) -> None:
    cache = Cache(FileStore(tmp_path / "c", memory=True), mode="record")
    cache.call(REQUEST, Counter())
    entries = list(cache.entries())
    assert cache.remove(entries) == 1
    assert cache.remove(entries) == 0
    assert not cache.contains(REQUEST)
    with pytest.raises(CacheMiss):  # the memory layer forgot it too
        Cache(cache._store, mode="replay").call(REQUEST, no_call)


def test_remove_keeps_an_entry_refreshed_since_it_was_listed() -> None:
    store = MemoryStore()
    cache = Cache(store, mode="record")
    cache.call(REQUEST, lambda r: "old")
    listed = list(cache.entries())
    cache.call(REQUEST, lambda r: "new", refresh=True)
    assert cache.remove(listed) == 0
    assert [e.reply for e in cache.entries()] == ["new"]


def test_remove_skips_an_entry_being_recorded(caplog: pytest.LogCaptureFixture) -> None:
    store = MemoryStore()
    cache = Cache(store, mode="record")
    cache.call(REQUEST, Counter())
    [entry] = cache.entries()
    assert store.try_lock(key_hash_of(make_key(REQUEST)))
    with caplog.at_level(logging.WARNING, "llmemo"):
        assert cache.remove([entry]) == 0
    assert any("being recorded" in m and entry.entry_id in m for m in caplog.messages)
    assert cache.contains(REQUEST)


# Hash-only request values (#14) ----------------------------------------------------------

PICTURE = "data:image/png;base64," + "iVBORw0KGgo" * 100  # stands in for private bytes


def embedding_request(url: object) -> dict[str, Any]:
    return {"model": "fake-embed", "input": [{"image_url": {"url": url}}]}


def test_hash_only_value_never_reaches_a_file(tmp_path: Path) -> None:
    from llmemo import HashOnly, Ledger

    seen: list[Any] = []

    def backend(request: Any) -> Reply:
        seen.append(request)
        return Reply({"embedding": Vector([0.5, 0.25])}, cost_usd=0.001)

    def failing_once(request: Any) -> Any:
        seen.append(request)
        raise BackendError("http", "503", http_status=503)

    root, spend = tmp_path / "c", tmp_path / "spend"
    ledger = Ledger(spend, branch="main", developer="dev")
    cache = Cache(root, mode="record", failures="save", ledger=ledger)
    with pytest.raises(BackendError):
        cache.call(embedding_request(HashOnly(PICTURE)), failing_once, label="icon")
    result = cache.call(embedding_request(HashOnly(PICTURE)), backend, label="icon")
    assert not result.cached
    assert seen == [embedding_request(PICTURE)] * 2  # backends get the value itself

    files = [p for p in [*root.rglob("*"), *spend.rglob("*")] if p.is_file()]
    assert len([p for p in files if p.name.endswith(".failure.json")]) == 1
    assert not any(b"iVBORw0KGgo" in p.read_bytes() for p in files)
    assert not list(root.rglob("*.txt"))  # a long string, but no text file
    [entry_file] = [p for p in root.rglob("*.json") if len(p.stem) == 64]
    assert json.loads(entry_file.read_text())["entryFormat"] == 3

    replay = Cache(root, mode="replay")
    hit = replay.call(embedding_request(HashOnly(PICTURE)), no_call, label="icon")
    assert hit.cached and hit.entry_id == result.entry_id
    with pytest.raises(CacheMiss):
        replay.call(embedding_request(HashOnly(PICTURE + "A")), no_call, label="icon")
    with pytest.raises(CacheMiss):  # hashing the value isn't the same as sending it
        replay.call(embedding_request(PICTURE), no_call, label="icon")
    assert replay.verify() == []


def test_hash_only_value_reads_back_as_its_hash() -> None:
    from llmemo import HashOnly

    store = MemoryStore()
    marked = HashOnly({"pages": ["one", "two"]})
    Cache(store, mode="record").call({"doc": marked}, lambda r: "summary")
    [entry] = Cache(store, mode="replay").entries()
    read = entry.request["doc"]
    assert isinstance(read, HashOnly) and not read.has_value
    assert read == marked and read.sha256 == marked.sha256
    assert read.sha256 == sha256_hex(b'{"pages":["one","two"]}')  # canonical JSON
    with pytest.raises(ValueError):
        _ = read.value
    assert "hidden" in repr(read) and read.sha256 not in repr(read)
    assert marked.sha256 not in repr(marked) and marked.value == {"pages": ["one", "two"]}

    # A key read back still finds its entry, but can't be sent to a backend.
    replay = Cache(store, mode="replay")
    assert replay.call(entry.request, no_call).reply == "summary"
    with pytest.raises(ValueError):
        Cache(store, mode="record").call(entry.request, no_call, variant="new")


def test_hash_only_is_only_for_plain_values_in_keys() -> None:
    from llmemo import HashOnly

    with pytest.raises(FormatError) as e:
        HashOnly({"a": HashOnly(1)})
    assert e.value.code == "invalid-value"
    with pytest.raises(FormatError):
        HashOnly(datetime.date(2026, 1, 1))
    cache = Cache(MemoryStore(), mode="record")
    with pytest.raises(FormatError) as e:
        cache.call({}, lambda r: {"x": HashOnly("reply")})
    assert e.value.code == "invalid-value"


# Entry IDs (K11, spec §5.5) --------------------------------------------------------------


def test_entry_ids_are_random_and_used_everywhere(tmp_path: Path) -> None:
    from llmemo import Ledger

    lines: list[str] = []
    used: list[Result] = []
    ledger = Ledger(tmp_path / "spend", branch="main", developer="dev")
    cache = Cache(
        tmp_path / "c", mode="record", ledger=ledger, log_calls=lines.append,
        on_entry_used=used.append,
    )  # fmt: skip
    first = cache.call(REQUEST, Counter(), label="greet")
    h = get_key_hash_of_request(REQUEST, label="greet")
    assert len(first.entry_id) == 64 and first.entry_id != h
    assert (tmp_path / "c" / h[:3] / f"{h}.json").is_file()  # files use the hash
    again = cache.call(REQUEST, no_call, label="greet")
    assert again.cached and again.entry_id == first.entry_id
    assert [r.entry_id for r in used] == [first.entry_id] * 2
    row = json.loads((ledger.path).read_text())
    assert row["entryId"] == first.entry_id
    assert all(first.entry_id[:12] in line and h[:12] not in line for line in lines)
    other = Cache(MemoryStore(), mode="record").call(REQUEST, Counter(), label="greet")
    assert other.entry_id != first.entry_id  # two caches, two IDs


def test_failures_get_ids_and_log_no_key_hash(tmp_path: Path) -> None:
    lines: list[str] = []
    cache = Cache(tmp_path / "c", mode="record", failures="save", log_calls=lines.append)
    with pytest.raises(BackendError):
        cache.call(REQUEST, failing)
    [record] = cache.entries(failures=True)
    assert record.failure_id and len(record.entry_id) == 64
    assert record.entry_id[:12] in lines[0]
    assert cache.find(record.entry_id) is not None

    lines.clear()
    discard = Cache(MemoryStore(), mode="record", log_calls=lines.append)
    with pytest.raises(BackendError):
        discard.call(REQUEST, failing, label="x")
    assert lines == ["llmemo failed label=x http"]  # nothing saved, so no ID at all

    replayed = Cache(MemoryStore(), mode="record", failures="replay")
    with pytest.raises(BackendError):
        replayed.call(REQUEST, failing)
    with pytest.raises(ReplayedError) as e:
        replayed.call(REQUEST, no_call)
    [entry] = replayed.entries()
    assert e.value.entry_id == entry.entry_id != get_key_hash_of_request(REQUEST)


def test_refresh_gives_a_new_id_and_forgets_the_old(tmp_path: Path) -> None:
    """Spec §5.5: an ID from before a refresh would only find a different reply."""
    ids: list[str] = []
    replies = iter(["one", "two"])
    for _ in range(2):
        cache = Cache(tmp_path / "c", mode="record")
        ids.append(cache.call(REQUEST, lambda r: next(replies), refresh=True).entry_id)
    assert ids[0] != ids[1]
    found = cache.find(ids[1])
    assert found is not None and found.reply == "two"
    assert cache.find(ids[0]) is None and cache.find("0" * 64) is None


def _shown(e: FormatError) -> str:
    return str(e) + "".join(getattr(e, "__notes__", []))


def test_damaged_files_are_never_named(tmp_path: Path) -> None:
    """K11: messages point to verify instead of naming a file or its prefix folder."""
    cache = Cache(tmp_path / "c", mode="record")
    cache.call(REQUEST, Counter())
    h = get_key_hash_of_request(REQUEST)
    (tmp_path / "c" / h[:3] / f"{h}.json").write_text("{")
    for damaged in (lambda: list(cache.entries()), lambda: cache.call(REQUEST, no_call)):
        with pytest.raises(FormatError) as e:
            damaged()
        assert "Cache.verify()" in _shown(e.value)
        assert h[:3] not in _shown(e.value).replace(str(tmp_path), "")


def _as_format_1(path: Path) -> None:
    """Rewrite a format 2 entry file the way llmemo 0.2 wrote it."""
    entry = json.loads(path.read_text())
    entry["entryFormat"] = 1
    del entry["entryId"]
    path.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n")


def test_format_1_is_refused_with_a_hint(tmp_path: Path) -> None:
    """§5.5: readers refuse entryFormat 1, and the error says how to convert it."""
    root = tmp_path / "c"
    Cache(root, mode="record").call(REQUEST, lambda r: "line 1\nline 2", label="greet")
    for path in root.glob("*/*.json"):
        _as_format_1(path)
    with pytest.raises(FormatError) as e:
        Cache(root, mode="replay").call(REQUEST, no_call, label="greet")
    assert e.value.code == "unsupported-format" and "llmemo 0.3's convert_format_1" in str(e.value)


def test_missing_text_file_isnt_named() -> None:
    store = MemoryStore()
    Cache(store, mode="record").call(REQUEST, lambda r: "line 1\nline 2")
    [text] = [n for n in store._blobs if n.endswith(".txt")]
    del store._blobs[text]
    with pytest.raises(FormatError) as e:
        Cache(store, mode="replay").call(REQUEST, no_call)
    assert e.value.code == "blob-missing" and "Cache.verify()" in _shown(e.value)
    assert text[:3] not in _shown(e.value)  # K11


# Verify (T5) -----------------------------------------------------------------------------


def _codes(cache: Cache) -> dict[str, str]:
    return {p.path: p.code for p in cache.verify()}


def test_verify_a_sound_cache(tmp_path: Path) -> None:
    cache = Cache(tmp_path / "c", mode="record", failures="save")
    cache.call(REQUEST, lambda r: {"text": "line 1\nline 2", "v": Vector([0.5, 1.5])})
    with pytest.raises(BackendError):
        cache.call({"n": 2}, failing)
    assert cache.verify() == []
    assert Cache(MemoryStore(), mode="record").verify() == []
    missing = Cache(tmp_path / "none", mode="record")
    assert missing.verify() == [] and not (tmp_path / "none").exists()  # creates nothing


@pytest.mark.parametrize("folder", ["tests/cache", "examples/cache"])
def test_verify_committed_caches(folder: str) -> None:
    assert Cache(Path(__file__).parent.parent / folder, mode="replay").verify() == []


def test_verify_reports_each_damaged_file(tmp_path: Path) -> None:
    root = tmp_path / "c"
    cache = Cache(root, mode="record")
    cache.call({"n": 1}, lambda r: "reply 1")
    cache.call({"n": 2}, lambda r: "two\nlines")
    cache.call({"n": 3}, lambda r: "reply 3")
    h1, h2, h3 = (get_key_hash_of_request({"n": n}) for n in (1, 2, 3))

    def entry(h: str) -> Path:
        return root / h[:3] / f"{h}.json"

    entry(h1).write_text(entry(h1).read_text().replace("reply 1", "edited"))
    text = sha256_hex(b"two\nlines")
    (root / text[:3] / f"{text}.txt").write_bytes(b"two\nLINES")
    moved = root / "000" / f"{'0' * 64}.json"
    moved.parent.mkdir(exist_ok=True)
    entry(h3).rename(moved)
    (root / h1[:3] / f"{h1}.lock").write_text("{}")
    (root / h1[:3] / f"{h1}.0123456789abcdef.tmp").write_text("")
    (root / "notes.txt").write_text("hi")
    (root / h1[:3] / "stray.json").write_text("{}")

    codes = _codes(cache)
    assert (
        codes
        == {
            f"{h1[:3]}/{h1}.json": "content-mismatch",
            f"{text[:3]}/{text}.txt": "blob-mismatch",
            f"{h2[:3]}/{h2}.json": "blob-invalid",  # it refers to the damaged text
            f"000/{'0' * 64}.json": "key-mismatch",
            f"{h1[:3]}/{h1}.lock": "leftover-lock",
            f"{h1[:3]}/{h1}.0123456789abcdef.tmp": "leftover-temp",
            "notes.txt": "unexpected-file",
            f"{h1[:3]}/stray.json": "unexpected-file",
        }
    )
    (root / text[:3] / f"{text}.txt").unlink()
    assert _codes(cache)[f"{h2[:3]}/{h2}.json"] == "blob-missing"


READ_ERRORS = sorted((Path(__file__).parents[2] / "spec" / "vectors" / "read-errors").iterdir())


@pytest.mark.parametrize("folder", READ_ERRORS, ids=[p.name for p in READ_ERRORS])
def test_verify_finds_every_read_error(folder: Path) -> None:
    case = json.loads((folder / "case.json").read_text())
    limits = case.get("limits", {})
    cache = Cache(
        folder / "cache",
        mode="replay",
        max_entry_bytes=limits.get("entryBytes", 1024 * 1024),
        max_blob_bytes=limits.get("blobBytes", 16 * 1024 * 1024),
    )
    try:
        problems = cache.verify()
    except FormatError as e:  # the folder itself isn't a cache it can read
        assert e.code == case["expectedErrorCode"] in ("not-a-cache", "unsupported-format")
        return
    assert case["expectedErrorCode"] in {p.code for p in problems}, problems


# Key hashes stay hidden (K11) ------------------------------------------------------------


def test_key_hash_never_prints() -> None:
    h = key_hash_of(make_key(REQUEST))
    hex_ = h.reveal_key_hash()  # key-hash-ok: the test checks that nothing else shows it
    logged = "%s" % h  # noqa: UP031 - how log messages format their arguments
    shown = [str(h), repr(h), f"{h}", f"{h!r}", logged, repr(EntryRef(h, None))]
    assert all(hex_[:8] not in text for text in shown)
    assert h == KeyHash(hex_) and len({h, KeyHash(hex_)}) == 1


def test_os_errors_lose_their_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A disk-full error can't be produced on demand, so it's faked here."""
    cache = Cache(tmp_path / "c", mode="record")
    cache.call({"n": 1}, lambda r: "first")  # creates the cache

    def full(src: object, dst: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device", str(dst))

    monkeypatch.setattr(os, "link", full)
    with pytest.raises(LlmemoError) as e:
        cache.call(REQUEST, lambda r: "second")
    message = str(e.value)
    assert "No space left on device" in message and str(tmp_path / "c") in message
    assert get_key_hash_of_request(REQUEST)[:3] not in message.replace(str(tmp_path), "")
    assert e.value.__suppress_context__ and e.value.__cause__ is None
