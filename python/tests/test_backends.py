"""The built-in backends (A10), for what real calls can't produce on demand: timeouts,
crashes, network errors, and odd replies. Real calls are in test_live.py.

The Claude CLI is replaced by a small script, and OpenRouter by a local HTTP server.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Literal

import pytest

from llmemo import (
    BackendError,
    Cache,
    ClaudeCli,
    FileStore,
    HashOnly,
    InsufficientCredit,
    Ledger,
    MemoryStore,
    OpenRouter,
    OpenRouterBatch,
    SpendLimit,
    SpendLimitExceeded,
    UsageLimitReached,
    UsageWindow,
)
from llmemo._ledger import check_row, parse_ledger

# Claude CLI ---------------------------------------------------------------------------

SUCCESS = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "hi",
    "session_id": "a5a93708-c9ca-41b6-a5b8-3206c2f00144",
    "credential_expires_at": "2026-12-19T02:26:00.710Z",
    "duration_ms": 1090,
    "total_cost_usd": 0.000196,
    "usage": {
        "input_tokens": 2,
        "cache_creation_input_tokens": 969,
        "cache_read_input_tokens": 0,
        "output_tokens": 4,
        "output_tokens_details": {"thinking_tokens": 0},
    },
    "modelUsage": {"claude-haiku-5-5": {"provider": "firstParty", "costUSD": 0.000196}},
}


def fake_cli(tmp_path: Path, body: str) -> str:
    """An executable that runs `body` as Python, with `args`, `stdin`, and `system` set."""
    script = tmp_path / "claude"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('9.9.9 (Claude Code)'); sys.exit(0)\n"
        "stdin = sys.stdin.read()\n"
        "system = open('system.txt').read()\n" + body
    )
    script.chmod(0o755)
    return str(script)


def request(**extra: Any) -> dict[str, Any]:
    return ClaudeCli.request("claude-haiku-5-5", ["Say ", "hi."], system="Be terse.", **extra)


def test_request_shape() -> None:
    assert request(effort="low", json_schema={"type": "object"}) == {
        "backend": "claude-cli",
        "model": "claude-haiku-5-5",
        "system": "Be terse.",
        "prompt": ["Say ", "hi."],
        "jsonSchema": {"type": "object"},
        "effort": "low",
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"model": "haiku"},  # an alias (K2)
        {"model": "sonnet[1m]"},
        {"temperature": 0},  # the CLI can't set it, so it mustn't split the cache
        {"backend": "openrouter"},
        {"prompt": ["a", 1]},
        {"effort": "extreme"},
    ],
)
def test_request_rejected(tmp_path: Path, bad: dict[str, Any]) -> None:
    cli = ClaudeCli(executable=fake_cli(tmp_path, "raise SystemExit(9)"))
    with pytest.raises(ValueError):
        cli({**request(), **bad})


def test_missing_system_rejected() -> None:
    with pytest.raises(ValueError, match="system"):
        ClaudeCli()({"backend": "claude-cli", "model": "claude-haiku-5-5", "prompt": "hi"})


def test_call_and_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    seen = tmp_path / "seen.json"
    cli = ClaudeCli(
        executable=fake_cli(
            tmp_path,
            f"json.dump(dict(args=args, stdin=stdin, system=system, cwd=os.getcwd(),"
            f" claudecode=os.environ.get('CLAUDECODE')), open({str(seen)!r}, 'w'))\n"
            f"print(json.dumps({SUCCESS!r}))\n",
        )
    )
    reply = cli(request(json_schema={"type": "object"}))
    got = json.loads(seen.read_text())
    assert got["stdin"] == "Say hi." and got["system"] == "Be terse."
    assert got["claudecode"] is None
    assert not got["cwd"].startswith(str(Path.cwd()))
    assert got["args"][:3] == ["-p", "--model", "claude-haiku-5-5"]
    assert got["args"][got["args"].index("--json-schema") + 1] == '{"type": "object"}'
    assert "session_id" not in reply.value and "duration_ms" not in reply.value
    assert reply.value["result"] == "hi"
    assert reply.cost_usd == 0.000196
    assert reply.usage is not None and reply.usage.to_json() == {
        "inputTokens": 2,
        "outputTokens": 4,
        "reasoningTokens": 0,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 969,
    }
    assert (reply.served_model, reply.served_by) == ("claude-haiku-5-5", "firstParty")
    assert reply.tool_version == "9.9.9 (Claude Code)"
    assert reply.billing == "subscription"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    assert cli(request()).billing == "api"


SECRET = "Licensed rules text, not to be published.\n" * 20


def test_hash_only_prompt_parts(tmp_path: Path) -> None:
    """HashOnly strings reach the CLI as text, but no cache file holds them (#14)."""
    body = (
        f"assert stdin == {'Rules: ' + SECRET + 'Now play.'!r}, stdin\n"
        f"assert system == {SECRET!r}, system\n"
        f"print(json.dumps({SUCCESS!r}))\n"
    )
    cli = ClaudeCli(executable=fake_cli(tmp_path, body))
    req = ClaudeCli.request(
        "claude-haiku-5-5", ["Rules: ", HashOnly(SECRET), "Now play."], system=HashOnly(SECRET)
    )
    root = tmp_path / "cache"
    result = Cache(root, mode="record").call(req, cli)
    assert result.reply["result"] == "hi"
    files = [p for p in root.rglob("*") if p.is_file()]
    assert not any(b"Licensed rules" in p.read_bytes() for p in files)
    assert Cache(root, mode="replay").call(req, cli).cached
    assert cli(req).value["result"] == "hi"  # a direct call gets the text too


@pytest.mark.parametrize("bad", [HashOnly(7), [HashOnly(["a"])], [HashOnly("a"), 1]])
def test_hash_only_prompt_must_be_text(bad: Any) -> None:
    with pytest.raises(ValueError, match="HashOnly string"):
        ClaudeCli.request("claude-haiku-5-5", bad, system="s")


def test_async(tmp_path: Path) -> None:
    cli = ClaudeCli(executable=fake_cli(tmp_path, f"print(json.dumps({SUCCESS!r}))\n"))
    cache = Cache(MemoryStore(), mode="record")
    result = asyncio.run(cache.acall(request(), cli.acall))
    assert result.reply["result"] == "hi" and result.meta["toolVersion"] == "9.9.9 (Claude Code)"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_timeout(tmp_path: Path, asynchronous: bool) -> None:
    cli = ClaudeCli(executable=fake_cli(tmp_path, "time.sleep(30)\n"), timeout_s=0.5)
    with pytest.raises(BackendError) as e:
        asyncio.run(cli.acall(request())) if asynchronous else cli(request())
    assert e.value.kind == "timeout"


def test_crash(tmp_path: Path) -> None:
    cli = ClaudeCli(executable=fake_cli(tmp_path, "print('boom', file=sys.stderr); sys.exit(3)\n"))
    with pytest.raises(BackendError) as e:
        cli(request())
    assert e.value.kind == "process" and e.value.exit_code == 3
    assert "boom" in e.value.message


def test_error_without_status(tmp_path: Path) -> None:
    error = {"type": "result", "subtype": "success", "is_error": True, "result": "limit"}
    cli = ClaudeCli(executable=fake_cli(tmp_path, f"print(json.dumps({error!r})); sys.exit(1)\n"))
    with pytest.raises(BackendError) as e:
        cli(request())
    assert (e.value.kind, e.value.message, e.value.exit_code) == ("process", "limit", 1)


# What claude -p 2.1.329 prints when a subscription's usage limit refuses a call. A real
# one can't be produced on demand, so this is a fake.
USAGE_LIMIT = {
    "type": "result",
    "subtype": "success",
    "is_error": True,
    "result": "You've hit your session limit · resets 3pm (UTC)",
    "api_error_status": 429,
    "api_error": "usage_limit_reached",
    "api_error_params": {
        "rate_limit_info": {
            "status": "rejected",
            "rateLimitType": "five_hour",
            "resetsAt": 1795014000,
            "isUsingOverage": False,
        }
    },
}


@pytest.mark.parametrize("failures", ["discard", "save", "replay"])
def test_usage_limit(tmp_path: Path, failures: Literal["discard", "save", "replay"]) -> None:
    """A usage limit has its own error and reset time, and is never saved (spec §5.3)."""
    store = MemoryStore()
    body = f"print(json.dumps({USAGE_LIMIT!r})); sys.exit(1)\n"
    cli = ClaudeCli(executable=fake_cli(tmp_path, body))
    with pytest.raises(UsageLimitReached) as e:
        Cache(store, mode="record", failures=failures).call(request(), cli)
    assert e.value.kind == "usage-limit" and e.value.http_status == 429
    assert e.value.resets_at == datetime(2026, 11, 18, 15, 0, tzinfo=UTC)
    assert e.value.limit_type == "five_hour"
    assert e.value.to_json()["details"] == {
        "resetsAt": "2026-11-18T15:00:00.000Z",
        "limitType": "five_hour",
    }
    assert not store._blobs and not store._entries


def test_usage_limit_without_reset_time(tmp_path: Path) -> None:
    error = {k: v for k, v in USAGE_LIMIT.items() if k != "api_error_params"}
    cli = ClaudeCli(executable=fake_cli(tmp_path, f"print(json.dumps({error!r})); sys.exit(1)\n"))
    with pytest.raises(UsageLimitReached) as e:
        cli(request())
    assert e.value.resets_at is None and e.value.limit_type is None
    assert "details" not in e.value.to_json()


# What claude -p 2.1.332 printed for a model the Pro plan doesn't cover (claude-fable-5-2),
# with its 5-hour window nearly empty (#13). Session IDs, timings, and statistics left out.
NO_CREDITS = {
    "type": "result",
    "subtype": "success",
    "is_error": True,
    "num_turns": 1,
    "total_cost_usd": 0,
    "terminal_reason": "api_error",
    "api_error_status": 429,
    "api_error_code": "credits_required",
    "api_error_type": "rate_limit_error",
    "api_error": "model_requires_usage_credits",
    "result": "You're out of usage credits. Switch to another model, or manage usage credits"
    " at https://claude.ai/settings/usage?from=cc_cli_limit_message, to continue.",
}


@pytest.mark.parametrize("failures", ["discard", "save", "replay"])
def test_out_of_usage_credits(
    tmp_path: Path, failures: Literal["discard", "save", "replay"]
) -> None:
    """A model the subscription doesn't cover is InsufficientCredit, never saved (#13)."""
    store = MemoryStore()
    body = f"print(json.dumps({NO_CREDITS!r})); sys.exit(1)\n"
    cli = ClaudeCli(executable=fake_cli(tmp_path, body))
    with pytest.raises(InsufficientCredit) as e:
        Cache(store, mode="record", failures=failures).call(request(), cli)
    assert (e.value.kind, e.value.http_status, e.value.exit_code) == ("insufficient-credit", 429, 1)
    assert e.value.message == NO_CREDITS["result"]
    assert "Add credits or switch models" in str(e.value)
    assert not store._blobs and not store._entries


@pytest.mark.parametrize("member", ["api_error", "api_error_code"])
def test_out_of_usage_credits_from_either_member(tmp_path: Path, member: str) -> None:
    error = {k: v for k, v in NO_CREDITS.items() if k != member}
    cli = ClaudeCli(executable=fake_cli(tmp_path, f"print(json.dumps({error!r})); sys.exit(1)\n"))
    with pytest.raises(InsufficientCredit):
        cli(request())


# Usage probes (#8, spec/backends.md §1.5) -------------------------------------------------

# The lines `claude -p --output-format stream-json --verbose` printed for a real probe
# (Claude Code 2.1.332), with the session IDs left out.
PROBE_LINES: list[dict[str, Any]] = [
    {"type": "system", "subtype": "init"},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
    {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "resetsAt": 1795992600,
            "rateLimitType": "five_hour",
            "overageStatus": "rejected",
            "overageDisabledReason": "out_of_credits",
            "isUsingOverage": False,
            "unifiedWindows": {
                "five_hour": {"utilization": 0.22, "resetsAt": 1795992600, "status": "allowed"},
                "seven_day": {"utilization": 0.15, "resetsAt": 1796256000, "status": "allowed"},
                # A window the code doesn't know is kept too.
                "seven_day_opus": {"utilization": 0.5, "status": "allowed", "future": [1]},
            },
        },
    },
    {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.0001934},
]


def probe_cli(tmp_path: Path, lines: list[Any], exit_code: int = 0) -> ClaudeCli:
    """A fake CLI that records its arguments and prints `lines` as stream-json."""
    body = (
        "json.dump(args, open(os.environ['LLMEMO_TEST_ARGS'], 'w'))\n"
        f"for line in {lines!r}:\n"
        "    print(json.dumps(line))\n"
        f"sys.exit({exit_code})\n"
    )
    return ClaudeCli(executable=fake_cli(tmp_path, body))


@pytest.fixture
def args_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "args.json"
    monkeypatch.setenv("LLMEMO_TEST_ARGS", str(path))
    return path


def test_usage_probe_reads_every_window(tmp_path: Path, args_file: Path) -> None:
    reading = probe_cli(tmp_path, PROBE_LINES).usage()
    assert reading is not None
    assert reading.windows == {
        "five_hour": UsageWindow(0.22, datetime(2026, 11, 29, 22, 50, tzinfo=UTC), "allowed"),
        "seven_day": UsageWindow(0.15, datetime(2026, 12, 3, 0, 0, tzinfo=UTC), "allowed"),
        "seven_day_opus": UsageWindow(0.5, None, "allowed"),
    }
    assert (reading.status, reading.limit_type, reading.is_using_overage) == (
        "allowed",
        "five_hour",
        False,
    )
    assert reading.overage_status == "rejected"
    assert reading.overage_disabled_reason == "out_of_credits"
    assert reading.probe_cost_usd == 0.0001934
    args = json.loads(args_file.read_text())
    assert args[args.index("--model") + 1] == "claude-haiku-5-5"
    assert args[args.index("--output-format") + 1] == "stream-json" and "--verbose" in args
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        assert flag in args  # the same isolation as every call (spec/backends.md §1.2)
    assert args[args.index("--tools") + 1] == "" and args[args.index("--setting-sources") + 1] == ""


def test_calls_still_use_json(tmp_path: Path, args_file: Path) -> None:
    body = (
        "json.dump(args, open(os.environ['LLMEMO_TEST_ARGS'], 'w'))\n"
        f"print(json.dumps({SUCCESS!r}))\n"
    )
    ClaudeCli(executable=fake_cli(tmp_path, body))(request())
    args = json.loads(args_file.read_text())
    assert args[args.index("--output-format") + 1] == "json" and "--verbose" not in args


# A missing or malformed event, or a failed CLI, can't be produced on demand.
@pytest.mark.parametrize(
    ("lines", "exit_code"),
    [
        ([line for line in PROBE_LINES if line["type"] != "rate_limit_event"], 0),
        ([{"type": "rate_limit_event", "rate_limit_info": "allowed"}, PROBE_LINES[-1]], 0),
        (
            [{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": [1]}}],
            0,
        ),
        ([], 3),
    ],
    ids=["no-event", "info-not-object", "windows-not-object", "cli-failed"],
)
def test_usage_probe_without_a_reading(
    tmp_path: Path,
    args_file: Path,
    caplog: pytest.LogCaptureFixture,
    lines: list[Any],
    exit_code: int,
) -> None:
    ledger = Ledger(tmp_path / "spend", branch="main", developer="dev")
    with caplog.at_level(logging.WARNING, "llmemo"):
        assert probe_cli(tmp_path, lines, exit_code).record_usage(ledger) is None
    assert caplog.messages
    assert not ledger.path.exists()  # nothing written


def test_usage_probe_refused_at_the_limit(tmp_path: Path, args_file: Path) -> None:
    reading = probe_cli(tmp_path, [USAGE_LIMIT], exit_code=1).usage()
    assert reading is not None and reading.windows == {}
    assert (reading.status, reading.limit_type) == ("rejected", "five_hour")
    assert reading.resets_at == datetime(2026, 11, 18, 15, 0, tzinfo=UTC)


def test_record_usage_writes_a_row(tmp_path: Path, args_file: Path) -> None:
    ledger = Ledger(tmp_path / "spend", branch="main", developer="dev", session="s")
    reading = probe_cli(tmp_path, PROBE_LINES).record_usage(ledger, source="run r start")
    assert reading is not None
    [row] = parse_ledger(ledger.path.read_bytes())
    assert check_row(row)
    assert row["kind"] == "subscription-usage" and row["provider"] == "claude-cli"
    assert row["source"] == "run r start" and row["probeCostUsd"] == 0.0001934
    assert row["windows"]["five_hour"] == {
        "utilization": 0.22,
        "resetsAt": "2026-11-29T22:50:00.000Z",
        "status": "allowed",
    }
    assert row["windows"]["seven_day_opus"] == {"utilization": 0.5, "status": "allowed"}
    assert row["overageDisabledReason"] == "out_of_credits" and row["isUsingOverage"] is False


def test_usage_probe_charges_the_spend_limit(tmp_path: Path, args_file: Path) -> None:
    """M6: a probe counts against the limit it's given, and doesn't run past it."""
    cli = probe_cli(tmp_path, PROBE_LINES)
    limit = SpendLimit(0.0002)
    assert cli.usage(spend_limit=limit) is not None
    assert limit.spent_usd == 0.0001934
    cli.usage(spend_limit=limit)  # still under the limit before this call
    args_file.unlink()
    with pytest.raises(SpendLimitExceeded):
        cli.usage(spend_limit=limit)
    assert not args_file.exists()  # the CLI wasn't run
    with pytest.raises(TypeError, match="SpendLimit"):
        cli.usage(spend_limit=1.0)  # type: ignore[arg-type]


def test_failure_saved(tmp_path: Path) -> None:
    """E5: with failures="save", a crash is kept for diagnosis."""
    store = MemoryStore()
    cli = ClaudeCli(executable=fake_cli(tmp_path, "sys.exit(3)\n"))
    with pytest.raises(BackendError):
        Cache(store, mode="record", failures="save").call(request(), cli)
    assert any(ref.failure_id for ref in store._entries)


# OpenRouter ----------------------------------------------------------------------------

FAKE_KEY = "sk-or-v1-llmemo-test-key"


class Server:
    """A local HTTP server that answers every request with `status` and `body`."""

    def __init__(self) -> None:
        self.status = 200
        self.body: Any = {}
        self.seen: list[tuple[str, str, Any, str | None]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                outer.seen.append((self.command, self.path, body, self.headers["Authorization"]))
                data = json.dumps(outer.body).encode()
                self.send_response(outer.status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _answer

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/api/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    s = Server()
    yield s
    s.httpd.shutdown()


def chat() -> dict[str, Any]:
    return OpenRouter.chat_request({"model": "x/y", "messages": []})


def test_openrouter_sends_body_and_key(server: Server) -> None:
    server.body = {
        "choices": [],
        "model": "x/y",
        "provider": "P",
        "usage": {
            "prompt_tokens": 3,
            "completion_tokens": 1,
            "cost": 1e-6,
            "prompt_tokens_details": {"cached_tokens": 2},
        },
    }
    reply = OpenRouter(base_url=server.url)(chat())
    assert server.seen == [
        ("POST", "/api/v1/chat/completions", {"model": "x/y", "messages": []}, f"Bearer {FAKE_KEY}")
    ]
    assert (reply.cost_usd, reply.served_model, reply.served_by) == (1e-6, "x/y", "P")
    assert reply.usage is not None
    assert reply.usage.to_json() == {"inputTokens": 3, "outputTokens": 1, "cacheReadTokens": 2}


def test_openrouter_embeddings_f32(server: Server) -> None:
    server.body = {"data": [{"embedding": [0.1, 0.2]}, {"embedding": "AAAA"}]}
    request = OpenRouter.embeddings_request({"model": "x/e", "input": ["a", "b"]})
    store = MemoryStore()
    result = Cache(store, mode="record").call(
        request, OpenRouter(base_url=server.url, embeddings_dtype="f32")
    )
    assert any(name.endswith(".f32") for name in store._blobs)
    assert result.reply["data"][0]["embedding"] == pytest.approx([0.1, 0.2], rel=1e-7)
    assert result.reply["data"][1]["embedding"] == "AAAA"


def test_openrouter_rejects_unknown_dtype() -> None:
    with pytest.raises(ValueError, match="embeddings_dtype"):
        OpenRouter(embeddings_dtype="f16")  # type: ignore[arg-type]


@pytest.mark.parametrize("status", [401, 200])
def test_openrouter_error_hides_key_and_user(server: Server, status: int) -> None:
    server.status = status
    server.body = {
        "error": {"message": f"bad key {FAKE_KEY}", "code": 401},
        "user_id": "user_123",
    }
    with pytest.raises(BackendError) as e:
        OpenRouter(base_url=server.url)(chat())
    assert e.value.kind == "http" and e.value.http_status == 401
    assert FAKE_KEY not in str(e.value) and "user_123" not in str(e.value)
    assert "[key]" in e.value.message


@pytest.mark.parametrize("status", [402, 200])
def test_openrouter_out_of_credit(server: Server, status: int) -> None:
    """HTTP 402 is InsufficientCredit, and nothing is saved even with failures="replay"."""
    server.status = status
    server.body = {
        "error": {
            "message": "This request requires more credits, or fewer max_tokens.",
            "code": 402,
        }
    }
    store = MemoryStore()
    with pytest.raises(InsufficientCredit) as e:
        Cache(store, mode="record", failures="replay").call(chat(), OpenRouter(base_url=server.url))
    assert (e.value.kind, e.value.http_status) == ("insufficient-credit", 402)
    assert "requires more credits" in e.value.message
    assert not store._blobs and not store._entries


def test_openrouter_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens here once it closes
    with pytest.raises(BackendError) as e:
        OpenRouter(base_url=f"http://127.0.0.1:{port}")(chat())
    assert e.value.kind == "network"


def test_openrouter_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()  # accepts the connection but never answers
        url = f"http://127.0.0.1:{s.getsockname()[1]}"
        with pytest.raises(BackendError) as e:
            OpenRouter(base_url=url, timeout_s=0.3)(chat())
    assert e.value.kind == "timeout"


def test_openrouter_needs_key_only_to_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    backend = OpenRouter()  # constructing it, and replaying, need no key
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
        backend(chat())


def test_openrouter_request_rejected() -> None:
    with pytest.raises(ValueError):
        OpenRouter()({**chat(), "temperature": 0})
    with pytest.raises(ValueError):
        OpenRouter()({**chat(), "endpoint": "completions"})


def test_openrouter_key_total(server: Server, tmp_path: Path) -> None:
    from llmemo import Ledger

    server.body = {"data": {"usage": 1.5, "limit": None, "label": "sk-or-v1-2e4...49f"}}
    ledger = Ledger(tmp_path, branch="main", developer="dev")
    assert OpenRouter(base_url=server.url).record_key_total(ledger, source="test") == 1.5
    row = json.loads(ledger.path.read_text())
    assert (row["kind"], row["provider"], row["usageUsd"]) == ("key-total", "openrouter", 1.5)
    assert "limitUsd" not in row and row["source"] == "test"
    assert server.seen[0][:2] == ("GET", "/api/v1/key")


# OpenRouter Batch API (#16) ------------------------------------------------------------


class BatchServer:
    """A fake Batch API. `answers` maps (method, path) to a list of (status, body) replies,
    used in turn; the last one repeats. A body may be a function of the submitted batch."""

    def __init__(self) -> None:
        self.answers: dict[tuple[str, str], list[tuple[int, Any]]] = {}
        self.seen: list[tuple[str, str, Any]] = []
        self.submitted: Any = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                outer.seen.append((self.command, self.path, body))
                if self.command == "POST" and self.path.endswith("/batches"):
                    outer.submitted = body
                queue = outer.answers[(self.command, self.path.removeprefix("/api/v1"))]
                status, answer = queue.pop(0) if len(queue) > 1 else queue[0]
                if callable(answer):
                    answer = answer(outer.submitted)
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _answer

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/api/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def backend(self) -> OpenRouterBatch:
        return OpenRouterBatch(base_url=self.url, poll_s=0.01, retry_s=0.01)

    def custom_id(self) -> str:
        return str(self.submitted["requests"][0]["custom_id"])


@pytest.fixture
def batch_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[BatchServer]:
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_KEY)
    s = BatchServer()
    yield s
    s.httpd.shutdown()


CHAT_BODY = {
    "choices": [{"message": {"content": "hi"}}],
    "model": "x/y",
    "provider": "P",
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "cost": 2e-6},
}


def batch(status: str, batch_id: str = "batch_1", **extra: Any) -> dict[str, Any]:
    """A batch object as GET /batches/{id} returns it, with error null as OpenRouter sends."""
    return {"id": batch_id, "object": "batch", "status": status, "error": None, **extra}


def completed(
    body: Any = CHAT_BODY, code: int = 200, cost: float | None = 1e-6
) -> Callable[[Any], Any]:
    def answer(submitted: Any) -> Any:
        row = {"custom_id": submitted["requests"][0]["custom_id"]}
        row["response"] = {"status_code": code, "body": body}
        usage = {"cost": cost} if cost is not None else None
        return batch("completed", results=[row], usage=usage)

    return answer


def answer_batch(server: BatchServer, *polls: tuple[int, Any]) -> None:
    server.answers[("POST", "/batches")] = [(202, batch("validating"))]
    server.answers[("GET", "/batches/batch_1")] = list(polls)


def test_batch_of_one(batch_server: BatchServer, tmp_path: Path) -> None:
    """A call submits a batch of one, polls until it's done, and records the reply with the
    batch's charge as its cost and the batch ID in the entry and the ledger."""
    answer_batch(batch_server, (200, batch("in_progress")), (200, completed()))
    ledger = Ledger(tmp_path, branch="main", developer="dev")
    cache = Cache(MemoryStore(), mode="record", ledger=ledger)
    request = OpenRouter.chat_request(
        {"model": "x/y", "messages": [], "provider": {"only": ["p"], "allow_fallbacks": False}}
    )
    result = cache.call(request, batch_server.backend())
    submitted = batch_server.submitted
    assert list(submitted) == ["endpoint", "model", "provider", "requests"]  # requests last
    assert submitted["endpoint"] == "/v1/chat/completions" and submitted["model"] == "x/y"
    assert submitted["provider"] == {"only": ["p"], "allow_fallbacks": False}
    assert submitted["requests"][0]["body"] == {"model": "x/y", "messages": []}
    assert len(batch_server.custom_id()) == 16  # random, not the key hash (K11)
    assert result.reply == CHAT_BODY
    meta = result.meta
    assert (meta["costUsd"], meta["batchId"], meta["billing"]) == (1e-6, "batch_1", "api")
    assert (meta["servedModel"], meta["servedBy"]) == ("x/y", "P")
    (row,) = parse_ledger(ledger.path.read_bytes())
    check_row(row)
    assert (row["batchId"], row["costUsd"]) == ("batch_1", 1e-6)


def test_batch_shares_entries_with_openrouter(batch_server: BatchServer) -> None:
    """A batched reply and a normal one make the same key, so either replays the other."""
    answer_batch(batch_server, (200, completed()))
    store = MemoryStore()
    recorded = Cache(store, mode="record").call(chat(), batch_server.backend())
    replayed = Cache(store, mode="replay").call(chat(), OpenRouter())
    assert replayed.cached and replayed.entry_id == recorded.entry_id


def test_batch_cost_from_row_when_batch_has_none(batch_server: BatchServer) -> None:
    answer_batch(batch_server, (200, completed(cost=None)))
    assert batch_server.backend()(chat()).cost_usd == 2e-6


def test_batch_results_paged(batch_server: BatchServer) -> None:
    """With no inline results, rows come from /results, page by page, in any order."""
    answer_batch(batch_server, (200, batch("completed", results=None)))

    def page(cursor: str | None, rows: list[Any], more: bool) -> Any:
        return {"object": "list", "data": rows, "has_more": more, "next_cursor": cursor}

    other = {"custom_id": "other", "response": {"status_code": 200, "body": {}}}
    batch_server.answers[("GET", "/batches/batch_1/results")] = [
        (200, lambda s: page("c/2", [other], True))
    ]
    batch_server.answers[("GET", "/batches/batch_1/results?cursor=c%2F2")] = [
        (
            200,
            lambda s: page(
                None,
                [
                    {
                        "custom_id": s["requests"][0]["custom_id"],
                        "response": {"status_code": 200, "body": CHAT_BODY},
                    }
                ],
                False,
            ),
        )
    ]
    reply = batch_server.backend()(chat())
    assert reply.value == CHAT_BODY and reply.batch_id == "batch_1"


def test_batch_row_error(batch_server: BatchServer) -> None:
    def answer(submitted: Any) -> Any:
        row = {
            "custom_id": submitted["requests"][0]["custom_id"],
            "response": None,
            "error": {"type": "invalid_request_error", "message": f"bad {FAKE_KEY}"},
        }
        return batch("completed", results=[row])

    answer_batch(batch_server, (200, answer))
    store = MemoryStore()
    with pytest.raises(BackendError) as e:
        Cache(store, mode="record").call(chat(), batch_server.backend())
    assert e.value.kind == "http" and "bad [key]" in e.value.message
    assert FAKE_KEY not in str(e.value)
    assert not store._entries  # nothing arrived, so nothing is saved by default (E5)


def test_batch_row_http_error(batch_server: BatchServer) -> None:
    answer_batch(batch_server, (200, completed({"error": {"message": "no such model"}}, 400)))
    with pytest.raises(BackendError) as e:
        batch_server.backend()(chat())
    assert (e.value.kind, e.value.http_status) == ("http", 400)
    assert "no such model" in e.value.message


@pytest.mark.parametrize("status", ["failed", "expired", "cancelled"])
def test_batch_did_not_complete(batch_server: BatchServer, status: str) -> None:
    answer_batch(batch_server, (200, {**batch(status), "error": {"message": "provider said no"}}))
    with pytest.raises(BackendError) as e:
        batch_server.backend()(chat())
    assert e.value.kind == "other"
    assert status in e.value.message and "provider said no" in e.value.message


def test_batch_out_of_credit(batch_server: BatchServer) -> None:
    batch_server.answers[("POST", "/batches")] = [
        (402, {"error": {"message": "Insufficient credits", "code": 402}})
    ]
    store = MemoryStore()
    with pytest.raises(InsufficientCredit):
        Cache(store, mode="record", failures="replay").call(chat(), batch_server.backend())
    assert not store._entries


def test_batch_too_large(batch_server: BatchServer) -> None:
    batch_server.answers[("POST", "/batches")] = [(413, {"error": {"message": "too large"}})]
    with pytest.raises(BackendError) as e:
        batch_server.backend()(chat())
    assert e.value.http_status == 413


def test_batch_rate_limited_then_submitted(
    batch_server: BatchServer, caplog: pytest.LogCaptureFixture
) -> None:
    """429 at submit waits and submits again; a failed poll (503) counts as still running."""
    batch_server.answers[("POST", "/batches")] = [
        (429, {"error": {"message": "too many batches"}}),
        (202, batch("validating")),
    ]
    batch_server.answers[("GET", "/batches/batch_1")] = [
        (503, {"error": {"message": "busy"}}),
        (200, completed()),
    ]
    with caplog.at_level(logging.WARNING, logger="llmemo"):
        assert batch_server.backend()(chat()).value == CHAT_BODY
    posts = [s for s in batch_server.seen if s[0] == "POST"]
    assert len(posts) == 2
    assert "rate limits" in caplog.text


def test_batch_async(batch_server: BatchServer) -> None:
    answer_batch(batch_server, (200, batch("in_progress")), (200, completed()))
    result = asyncio.run(
        Cache(MemoryStore(), mode="record").acall(chat(), batch_server.backend().acall)
    )
    assert result.meta["batchId"] == "batch_1"


def test_batch_embeddings(batch_server: BatchServer) -> None:
    answer_batch(batch_server, (200, completed({"data": [{"embedding": [0.5, 0.25]}]})))
    request = OpenRouter.embeddings_request({"model": "x/e", "input": ["a"]})
    result = Cache(MemoryStore(), mode="record").call(request, batch_server.backend())
    assert batch_server.submitted["endpoint"] == "/v1/embeddings"
    assert result.reply["data"][0]["embedding"] == [0.5, 0.25]


@pytest.mark.parametrize(
    ("body", "endpoint", "match"),
    [
        ({"stream": True}, "chat/completions", "stream"),
        ({"model": "x/y:online"}, "chat/completions", "online"),
        ({"plugins": [{"id": "web"}]}, "chat/completions", "web plugin"),
        ({"provider": {"order": ["a"]}}, "chat/completions", "order"),
        ({"provider": {"only": ["a"]}}, "embeddings", "embeddings"),
        (
            {
                "messages": [
                    {
                        "content": [
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}
                        ]
                    }
                ]
            },
            "chat/completions",
            "base64",
        ),
        (
            {"messages": [{"content": [{"type": "input_audio", "input_audio": {"data": "AA"}}]}]},
            "chat/completions",
            "base64",
        ),
    ],
)
def test_batch_rejects_unsupported(
    batch_server: BatchServer, body: dict[str, Any], endpoint: str, match: str
) -> None:
    request = {"backend": "openrouter", "endpoint": endpoint, "body": {"model": "x/y", **body}}
    with pytest.raises(ValueError, match=match):
        batch_server.backend()(request)
    assert batch_server.seen == []  # refused before anything was sent


def test_batch_hash_only_data_url_rejected(batch_server: BatchServer) -> None:
    """A HashOnly picture is a data URL too, which the Batch API won't take."""
    url = HashOnly("data:image/png;base64,AA")
    request = OpenRouter.chat_request(
        {"model": "x/y", "messages": [{"content": [{"image_url": {"url": url}}]}]}
    )
    with pytest.raises(ValueError, match="base64"):
        Cache(MemoryStore(), mode="record").call(request, batch_server.backend())


def test_batch_options_checked() -> None:
    with pytest.raises(ValueError):
        OpenRouterBatch(poll_s=0)


class Stop(Exception):
    """Stands for the process stopping while a batch runs."""


class StopsWhilePolling(OpenRouterBatch):
    def _poll(self, call: Any) -> Any:
        raise Stop


def pending_files(root: Path) -> list[Path]:
    return sorted(root.glob("*/*.pending.lock"))


def stop_mid_batch(batch_server: BatchServer, root: Path) -> None:
    """Submit a batch through a FileStore cache, then stop before it finishes."""
    with pytest.raises(Stop):
        Cache(root, mode="record").call(
            chat(), StopsWhilePolling(base_url=batch_server.url, poll_s=0.01, retry_s=0.01)
        )
    (record,) = pending_files(root)
    data = json.loads(record.read_text())
    assert data["backend"] == "openrouter-batch" and data["batchId"] == "batch_1"
    assert data["customId"] == batch_server.custom_id()
    assert not list(root.glob("*/*[0-9a-f].lock"))  # the entry's lock was released


def test_batch_resumes_after_stop(batch_server: BatchServer, tmp_path: Path) -> None:
    """#16: a rerun polls the batch a stopped process submitted, instead of paying again."""
    answer_batch(batch_server, (200, completed()))
    stop_mid_batch(batch_server, tmp_path)
    cache = Cache(tmp_path, mode="record")
    assert cache.verify() == []  # a pending record isn't a problem
    assert FileStore(tmp_path).cleanup(older_than_s=0) == 0  # nor something to clean up
    result = cache.call(chat(), batch_server.backend())
    assert result.meta["batchId"] == "batch_1" and result.reply == CHAT_BODY
    assert [s[0] for s in batch_server.seen].count("POST") == 1
    assert pending_files(tmp_path) == []


def test_batch_resume_async(batch_server: BatchServer, tmp_path: Path) -> None:
    answer_batch(batch_server, (200, completed()))
    stop_mid_batch(batch_server, tmp_path)
    cache = Cache(tmp_path, mode="record")
    result = asyncio.run(cache.acall(chat(), batch_server.backend().acall))
    assert result.meta["batchId"] == "batch_1"
    assert [s[0] for s in batch_server.seen].count("POST") == 1
    assert pending_files(tmp_path) == []


@pytest.mark.parametrize("status", [404, 410])
def test_batch_resume_gone(batch_server: BatchServer, tmp_path: Path, status: int) -> None:
    """A resumed batch that's gone (e.g. results expired) is submitted again."""
    answer_batch(batch_server, (status, {"error": {"message": "gone"}}))
    stop_mid_batch(batch_server, tmp_path)
    batch_server.answers[("POST", "/batches")] = [(202, batch("validating", "batch_2"))]
    batch_server.answers[("GET", "/batches/batch_2")] = [(200, completed())]
    result = Cache(tmp_path, mode="record").call(chat(), batch_server.backend())
    assert result.meta["batchId"] == "batch_2"
    assert pending_files(tmp_path) == []


def test_batch_resume_too_old(batch_server: BatchServer, tmp_path: Path) -> None:
    """After 30 days OpenRouter no longer has the results, so the call is submitted again."""
    answer_batch(batch_server, (200, completed()))
    stop_mid_batch(batch_server, tmp_path)
    (record,) = pending_files(tmp_path)
    data = json.loads(record.read_text())
    record.write_text(json.dumps({**data, "submittedAt": "2026-01-01T00:00:00.000Z"}))
    batch_server.answers[("POST", "/batches")] = [(202, batch("validating", "batch_2"))]
    batch_server.answers[("GET", "/batches/batch_2")] = [(200, completed())]
    result = Cache(tmp_path, mode="record").call(chat(), batch_server.backend())
    assert result.meta["batchId"] == "batch_2"


@pytest.mark.parametrize(
    "record",
    [
        b"not json",
        b"[]",
        b'{"backend": "other"}',
        b'{"backend": "openrouter-batch", "batchId": "batch_1", "customId": "c",'
        b' "submittedAt": "2026-12-18T00:00:00"}',
    ],
)
def test_batch_unusable_record_ignored(
    batch_server: BatchServer, tmp_path: Path, record: bytes
) -> None:
    answer_batch(batch_server, (200, completed()))
    stop_mid_batch(batch_server, tmp_path)
    pending_files(tmp_path)[0].write_bytes(record)
    batch_server.answers[("POST", "/batches")] = [(202, batch("validating", "batch_2"))]
    batch_server.answers[("GET", "/batches/batch_2")] = [(200, completed())]
    result = Cache(tmp_path, mode="record").call(chat(), batch_server.backend())
    assert result.meta["batchId"] == "batch_2"
    assert pending_files(tmp_path) == []


def test_batch_record_removed_after_failure(batch_server: BatchServer, tmp_path: Path) -> None:
    """A batch that ended in an error is done, so a rerun submits the call again."""
    answer_batch(batch_server, (200, batch("expired")))
    with pytest.raises(BackendError):
        Cache(tmp_path, mode="record").call(chat(), batch_server.backend())
    assert pending_files(tmp_path) == []


def test_batch_without_cache_writes_no_record(batch_server: BatchServer) -> None:
    """Called directly, there's no cache to keep a record in."""
    answer_batch(batch_server, (200, completed()))
    assert batch_server.backend()(chat()).batch_id == "batch_1"
