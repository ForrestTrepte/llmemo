"""The built-in Claude CLI backend (A10): `claude -p` run headless as a subprocess.

The request shape and what is kept from the CLI's output are specified in
spec/backends.md §1, so a TypeScript package can make the same keys.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import subprocess
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._cache import Reply, Usage, default_recorded_by
from ._errors import BackendError, InsufficientCredit, UsageLimitReached, _utc_iso
from ._ledger import Ledger
from ._stats import SpendLimit
from ._stored import HashOnly, without_hash_only

log = logging.getLogger("llmemo")

BACKEND = "claude-cli"
PROBE_MODEL = "claude-haiku-5-5"  # the cheapest model, for usage probes (#8)

# The CLI's model aliases. K2 asks for exact model IDs, since an alias moves to new models.
ALIASES = frozenset({"default", "best", "haiku", "sonnet", "opus", "opusplan"})

# The members of the CLI's JSON output that are stored (spec/backends.md §1.3). The others
# (session IDs, timings, credential expiry) describe the session rather than the reply, and
# an allowlist keeps whatever a future CLI version adds out of committed files (E4).
KEPT = (
    "type",
    "subtype",
    "is_error",
    "result",
    "structured_output",
    "stop_reason",
    "terminal_reason",
    "num_turns",
    "usage",
    "modelUsage",
    "permission_denials",
    "api_error_status",
    "errors",
)

_REQUEST_MEMBERS = frozenset({"backend", "model", "system", "prompt", "jsonSchema", "effort"})
_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
_MESSAGE_CHARS = 500


def _text(value: object, name: str) -> str:
    """A string, or a list of strings that are concatenated with nothing between them."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        return "".join(value)
    raise ValueError(f"claude-cli request: {name} must be a string or a list of strings")


def _text_part(value: object) -> bool:
    """A string, or a HashOnly string (#14). One read back from the cache has no value to
    check, and can't be sent anyway."""
    if isinstance(value, HashOnly):
        return not value.has_value or isinstance(value.value, str)
    return isinstance(value, str)


def _check(request: object) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise ValueError("a claude-cli request must be an object (see ClaudeCli.request)")
    unknown = set(request) - _REQUEST_MEMBERS
    if unknown:
        # A member the backend ignored would still be hashed, so it would split the cache
        # without changing the call.
        raise ValueError(f"claude-cli request: unknown members {sorted(unknown)}")
    if request.get("backend") != BACKEND:
        raise ValueError(f"claude-cli request: backend must be {BACKEND!r}")
    model = request.get("model")
    if not isinstance(model, str) or not model:
        raise ValueError("claude-cli request: model must be a model ID")
    if model in ALIASES or model.split("[", 1)[0] in ALIASES:
        raise ValueError(f"claude-cli request: {model!r} is an alias; use a full model ID (K2)")
    for name in ("system", "prompt"):
        if name not in request:
            raise ValueError(f"claude-cli request: {name} is required")
        value = request[name]
        if not (_text_part(value) or (isinstance(value, list) and all(map(_text_part, value)))):
            raise ValueError(
                f"claude-cli request: {name} must be a string or a list of strings, where"
                " any of them may be a HashOnly string"
            )
    if "jsonSchema" in request and not isinstance(request["jsonSchema"], dict):
        raise ValueError("claude-cli request: jsonSchema must be an object")
    if "effort" in request and request["effort"] not in _EFFORTS:
        raise ValueError(f"claude-cli request: effort must be one of {sorted(_EFFORTS)}")
    return request


def _usage(usage: Mapping[str, Any]) -> Usage:
    def count(value: object) -> int | None:
        return value if type(value) is int else None

    details = usage.get("output_tokens_details")
    return Usage(
        input_tokens=count(usage.get("input_tokens")),
        output_tokens=count(usage.get("output_tokens")),
        reasoning_tokens=count(details.get("thinking_tokens"))
        if isinstance(details, dict)
        else None,
        cache_read_tokens=count(usage.get("cache_read_input_tokens")),
        cache_write_tokens=count(usage.get("cache_creation_input_tokens")),
    )


def _served(model: str, model_usage: object) -> tuple[str | None, str | None]:
    """The model that answered and its provider, from `modelUsage`."""
    if not isinstance(model_usage, dict) or not model_usage:
        return None, None
    if model in model_usage:
        name = model
    elif len(model_usage) == 1:
        name = next(iter(model_usage))
    else:
        return None, None
    info = model_usage[name]
    provider = info.get("provider") if isinstance(info, dict) else None
    return name, provider if isinstance(provider, str) else None


def _usage_limit(
    out: Mapping[str, Any], text: str, status: int | None, code: int
) -> UsageLimitReached:
    """spec/backends.md §1.3: the subscription's limit refused the call."""
    params = out.get("api_error_params")
    info = params.get("rate_limit_info") if isinstance(params, dict) else None
    info = info if isinstance(info, dict) else {}
    resets_at = _unix_time(info.get("resetsAt"))  # Unix seconds
    kind = info.get("rateLimitType")
    return UsageLimitReached(
        text,
        resets_at=resets_at,
        limit_type=kind if isinstance(kind, str) else None,
        http_status=status,
        exit_code=code,
    )


def _unix_time(v: object) -> datetime | None:
    if isinstance(v, int | float) and not isinstance(v, bool) and 0 < v < 1e11:
        return datetime.fromtimestamp(v, UTC)
    return None


def _string(v: object) -> str | None:
    return v if isinstance(v, str) else None


def _nonneg(v: object) -> float | None:
    """A finite, non-negative number, or None."""
    if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) and v >= 0:
        return float(v)
    return None


@dataclass(frozen=True)
class UsageWindow:
    """One limit window of a subscription (e.g. `five_hour`), as the CLI reports it."""

    utilization: float | None = None
    """The share of the window used: 0.22 is 22%. The CLI reports whole percentage points."""
    resets_at: datetime | None = None
    status: str | None = None


@dataclass(frozen=True)
class UsageReading:
    """How much of the subscription's usage limits the account had used, at `at` (#8).

    `windows` has every window the CLI reported, by its name. When the probe was refused
    at a usage limit, it's usually empty, and `status`, `limit_type`, and `resets_at` say
    which limit and when it resets. The reading covers the whole account, including
    anything else using it at the same time.
    """

    at: datetime
    windows: dict[str, UsageWindow] = field(default_factory=dict)
    status: str | None = None
    limit_type: str | None = None
    resets_at: datetime | None = None
    is_using_overage: bool | None = None
    overage_status: str | None = None
    overage_disabled_reason: str | None = None
    probe_cost_usd: float | None = None
    """What the probe call cost, API-equivalent on a subscription (M6)."""

    def to_row(self, *, source: str | None = None, by: str | None = None) -> dict[str, Any]:
        """A `subscription-usage` ledger row (spec/format.md §10.2), without the members
        Ledger.append adds."""
        windows: dict[str, Any] = {}
        for name, w in self.windows.items():
            members = {
                "utilization": w.utilization,
                "resetsAt": _utc_iso(w.resets_at) if w.resets_at else None,
                "status": w.status,
            }
            windows[name] = {k: v for k, v in members.items() if v is not None}
        row: dict[str, Any] = {
            "kind": "subscription-usage",
            "at": _utc_iso(self.at),
            "by": by or default_recorded_by(),
            "provider": BACKEND,
            "windows": windows,
        }
        optional = {
            "status": self.status,
            "limitType": self.limit_type,
            "resetsAt": _utc_iso(self.resets_at) if self.resets_at else None,
            "isUsingOverage": self.is_using_overage,
            "overageStatus": self.overage_status,
            "overageDisabledReason": self.overage_disabled_reason,
            "probeCostUsd": self.probe_cost_usd,
            "source": source,
        }
        row.update({k: v for k, v in optional.items() if v is not None})
        return row


def _reading(info: object, cost: object, at: datetime) -> UsageReading | None:
    """spec/backends.md §1.5: a reading from `rate_limit_info`, or None if it's malformed."""
    if not isinstance(info, dict):
        return None
    raw_windows = info.get("unifiedWindows", {})
    if not isinstance(raw_windows, dict):
        return None
    windows = {}
    for name, w in raw_windows.items():
        if not isinstance(w, dict):
            return None
        windows[name] = UsageWindow(
            _nonneg(w.get("utilization")), _unix_time(w.get("resetsAt")), _string(w.get("status"))
        )
    overage = info.get("isUsingOverage")
    return UsageReading(
        at,
        windows,
        status=_string(info.get("status")),
        limit_type=_string(info.get("rateLimitType")),
        resets_at=_unix_time(info.get("resetsAt")),
        is_using_overage=overage if isinstance(overage, bool) else None,
        overage_status=_string(info.get("overageStatus")),
        overage_disabled_reason=_string(info.get("overageDisabledReason")),
        probe_cost_usd=_nonneg(cost),
    )


def _parse_usage(stdout: bytes, code: int, at: datetime) -> UsageReading | None:
    event: object = None
    result: dict[str, Any] = {}
    for line in stdout.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "rate_limit_event":
            event = obj
        elif isinstance(obj, dict) and obj.get("type") == "result":
            result = obj
    cost = result.get("total_cost_usd")
    if isinstance(event, dict):
        reading = _reading(event.get("rate_limit_info"), cost, at)
        if reading is None:
            log.warning("llmemo: claude -p's rate_limit_event wasn't in the expected form")
        return reading
    if result.get("is_error") is True and result.get("api_error") == "usage_limit_reached":
        params = result.get("api_error_params")
        reading = _reading(
            params.get("rate_limit_info") if isinstance(params, dict) else None, cost, at
        )
        if reading is not None:
            return reading
    log.warning(
        "llmemo: the usage probe got no reading from claude -p (exit code %d); is the CLI"
        " logged in to a subscription?",
        code,
    )
    return None


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _MESSAGE_CHARS else text[:_MESSAGE_CHARS] + "…"


class ClaudeCli:
    """Calls `claude -p` headless, with no tools, MCP servers, settings, slash commands, or
    saved session, so the reply depends only on the request (A10).

        claude = ClaudeCli()
        request = ClaudeCli.request("claude-haiku-5-5", "Say hi.", system="You are terse.")
        result = cache.call(request, claude)              # or: await cache.acall(request, claude.acall)
        result.reply["result"]                             # the reply text

    Each call runs in a new empty temporary folder, so no project files or CLAUDE.md are
    read. `CLAUDECODE` is removed from the CLI's environment so it runs inside Claude Code
    too. Calls use the Claude subscription the CLI is logged in to, and `billing` is
    `subscription`, unless `ANTHROPIC_API_KEY` is set, which the CLI then uses instead
    (`billing` is `api`). Pass `billing` to say otherwise.

    The CLI's version is stored as `toolVersion` metadata, outside the key (K6).
    """

    def __init__(
        self,
        *,
        executable: str = "claude",
        timeout_s: float | None = 600,
        billing: str | None = None,
    ) -> None:
        self._executable = executable
        self._timeout_s = timeout_s
        self._billing = billing
        self._version: str | None = None
        self._version_lock = threading.Lock()

    def __repr__(self) -> str:
        return f"ClaudeCli(executable={self._executable!r})"

    @staticmethod
    def request(
        model: str,
        prompt: str | HashOnly | Sequence[str | HashOnly],
        *,
        system: str | HashOnly | Sequence[str | HashOnly],
        json_schema: Mapping[str, Any] | None = None,
        effort: str | None = None,
    ) -> dict[str, Any]:
        """A request (spec/backends.md §1.1). `model` is a full model ID such as
        `claude-haiku-5-5`. `system` replaces Claude Code's system prompt. `prompt` and
        `system` may be lists of strings, which are concatenated, so that long parts shared
        by many calls are stored once (S4). `json_schema` asks for structured output, which
        the reply holds in `structured_output`.

        Any of these strings may be wrapped in `HashOnly`, e.g. a licensed document that
        mustn't be published: the CLI gets the text, and the cache keeps only its hash (#14).
        """
        out: dict[str, Any] = {
            "backend": BACKEND,
            "model": model,
            "system": system if isinstance(system, str | HashOnly) else list(system),
            "prompt": prompt if isinstance(prompt, str | HashOnly) else list(prompt),
        }
        if json_schema is not None:
            out["jsonSchema"] = dict(json_schema)
        if effort is not None:
            out["effort"] = effort
        return _check(out)

    # Calling ----------------------------------------------------------------------------

    def __call__(self, request: Any) -> Reply:
        request = without_hash_only(request)  # called directly, not through a Cache
        args, stdin = self._prepare(request)
        with tempfile.TemporaryDirectory(prefix="llmemo-claude-") as cwd:
            self._write_system(cwd, request)
            try:
                done = subprocess.run(
                    args,
                    input=stdin,
                    capture_output=True,
                    cwd=cwd,
                    env=self._env(),
                    timeout=self._timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise BackendError("timeout", f"claude -p took over {self._timeout_s} s") from None
        return self._parse(request, done.returncode, done.stdout, done.stderr)

    async def acall(self, request: Any) -> Reply:
        """The async form, for `Cache.acall`."""
        request = without_hash_only(request)
        args, stdin = self._prepare(request)
        with tempfile.TemporaryDirectory(prefix="llmemo-claude-") as cwd:
            self._write_system(cwd, request)
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=self._env(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(stdin), self._timeout_s)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise BackendError("timeout", f"claude -p took over {self._timeout_s} s") from None
            except BaseException:
                proc.kill()
                await proc.wait()
                raise
        assert proc.returncode is not None
        return self._parse(request, proc.returncode, stdout, stderr)

    # Usage probes (#8, spec/backends.md §1.5) ----------------------------------------------

    def usage(
        self, *, model: str = PROBE_MODEL, spend_limit: SpendLimit | None = None
    ) -> UsageReading | None:
        """Make one small call, outside any cache, and return how much of the
        subscription's usage limits the account has used. None, with a warning, if the
        CLI gave no reading.

        It costs about $0.0002 API-equivalent and a sliver of the limits, and takes a few
        seconds. Probe only when recording: a replay makes no calls. To count the probe
        against a run's spending limit (M6), pass that `SpendLimit`, e.g. a cache's
        `spend_limit`: a probe past the limit raises `SpendLimitExceeded` without calling,
        as a cache does. Otherwise it raises only when `claude` can't be run at all.
        """
        if spend_limit is not None:
            if not isinstance(spend_limit, SpendLimit):
                raise TypeError("spend_limit must be a SpendLimit, such as a cache's spend_limit")
            spend_limit._check()
        request = ClaudeCli.request(model, "Reply with: ok", system="Reply with one word.")
        args, stdin = self._prepare(request, output_format="stream-json")
        at = datetime.now(UTC)
        with tempfile.TemporaryDirectory(prefix="llmemo-claude-") as cwd:
            self._write_system(cwd, request)
            try:
                done = subprocess.run(
                    args,
                    input=stdin,
                    capture_output=True,
                    cwd=cwd,
                    env=self._env(),
                    timeout=self._timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                log.warning("llmemo: the usage probe took over %s s", self._timeout_s)
                return None
        reading = _parse_usage(done.stdout, done.returncode, at)
        if spend_limit is not None and reading is not None:
            spend_limit._charge(reading.probe_cost_usd)
        return reading

    def record_usage(
        self,
        ledger: Ledger,
        *,
        source: str | None = None,
        model: str = PROBE_MODEL,
        spend_limit: SpendLimit | None = None,
    ) -> UsageReading | None:
        """Take a reading with `usage()` and append it to the ledger as a
        `subscription-usage` row (spec/format.md §10.2). Writes nothing if there's no
        reading. Call it before a run's first call and again in a `finally`, with a
        `source` such as `"run my-run start"`, and compare each window's utilization.
        `spend_limit` is as for `usage()`."""
        reading = self.usage(model=model, spend_limit=spend_limit)
        if reading is not None:
            ledger.append(reading.to_row(source=source))
        return reading

    def version(self) -> str | None:
        """`claude --version`, run once per ClaudeCli. None if it fails."""
        with self._version_lock:
            if self._version is None:
                try:
                    out = subprocess.run(
                        [self._executable, "--version"],
                        capture_output=True,
                        text=True,
                        env=self._env(),
                        timeout=60,
                        check=True,
                    ).stdout.strip()
                except (OSError, subprocess.SubprocessError):
                    out = ""
                self._version = out
            return self._version or None

    # Steps ------------------------------------------------------------------------------

    def _prepare(self, request: Any, output_format: str = "json") -> tuple[list[str], bytes]:
        _check(request)
        args = [
            self._executable,
            "-p",
            "--model",
            request["model"],
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--system-prompt-file",
            "system.txt",
            "--output-format",
            output_format,
        ]
        if output_format == "stream-json":
            args.append("--verbose")  # the CLI requires it with -p and stream-json
        if "jsonSchema" in request:
            args += ["--json-schema", json.dumps(request["jsonSchema"], ensure_ascii=False)]
        if "effort" in request:
            args += ["--effort", request["effort"]]
        # The prompt goes on stdin, so its length isn't limited by the command line.
        return args, _text(request["prompt"], "prompt").encode()

    def _write_system(self, cwd: str, request: Mapping[str, Any]) -> None:
        # A file, so a long system prompt isn't limited by the command line either.
        Path(cwd, "system.txt").write_bytes(_text(request["system"], "system").encode())

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("CLAUDECODE", None)  # the CLI refuses to start inside another session
        return env

    def _parse(self, request: Mapping[str, Any], code: int, stdout: bytes, stderr: bytes) -> Reply:
        try:
            out = json.loads(stdout)
        except ValueError:
            out = None
        if not isinstance(out, dict) or out.get("type") != "result":
            last = stderr.decode(errors="replace").strip().splitlines()
            raise BackendError(
                "process",
                f"claude -p exited with code {code} and no result"
                + (f": {_short(last[-1])}" if last else ""),
                exit_code=code,
            )
        if out.get("is_error") is True:
            # E5: no reply arrived, e.g. an unknown model, an API error, a usage limit, or
            # a model the subscription doesn't cover.
            message = out.get("result")
            text = _short(message) if isinstance(message, str) else "claude -p reported an error"
            status = out.get("api_error_status")
            if out.get("api_error") == "usage_limit_reached":
                raise _usage_limit(out, text, status if type(status) is int else None, code)
            if (
                out.get("api_error") == "model_requires_usage_credits"
                or out.get("api_error_code") == "credits_required"
            ):
                raise InsufficientCredit(
                    text, http_status=status if type(status) is int else None, exit_code=code
                )
            if type(status) is int:
                raise BackendError("http", text, http_status=status, exit_code=code)
            raise BackendError("process", text, exit_code=code)
        reply = {k: out[k] for k in KEPT if k in out}
        usage = out.get("usage")
        cost = out.get("total_cost_usd")
        served_model, served_by = _served(request["model"], out.get("modelUsage"))
        billing = self._billing
        if billing is None:
            billing = "api" if self._env().get("ANTHROPIC_API_KEY") else "subscription"
        return Reply(
            reply,
            usage=_usage(usage) if isinstance(usage, dict) else None,
            cost_usd=cost if type(cost) in (int, float) else None,
            served_model=served_model,
            served_by=served_by,
            tool_version=self.version(),
            billing=billing,
        )
