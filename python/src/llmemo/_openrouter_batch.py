"""OpenRouter's Batch API as a backend (#16): the same requests as `OpenRouter`, billed at
about half price, with replies that come back within hours instead of seconds.

Specified in spec/backends.md §3. A batched call and a normal call for the same request
make the same key, so they share an entry and replay alike.
"""

from __future__ import annotations

import asyncio
import secrets
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from ._cache import Reply, _now, _Pending, current_pending
from ._errors import BackendError
from ._openrouter import DEFAULT_BASE_URL, OpenRouter, _check
from ._store import log
from ._stored import without_hash_only

# spec/backends.md §3.2: the request's endpoint, as the Batch API names it.
BATCH_ENDPOINTS = {"chat/completions": "/v1/chat/completions", "embeddings": "/v1/embeddings"}
FINAL_STATUSES = frozenset({"completed", "failed", "expired", "cancelled"})
PROVIDER_MEMBERS = frozenset({"only", "allow_fallbacks"})
PENDING_BACKEND = "openrouter-batch"
RESULTS_KEPT = timedelta(days=30)  # OpenRouter keeps a batch's results this long
_GONE: dict[str, Any] = {}  # _poll's answer when a resumed batch no longer exists


def _has_inline_data(value: object) -> bool:
    """A `data:` URL or an `input_audio` part anywhere in the body (spec §3.1)."""
    if isinstance(value, str):
        return value.startswith("data:")
    if isinstance(value, dict):
        if value.get("type") == "input_audio":
            return True
        return any(_has_inline_data(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_inline_data(v) for v in value)
    return False


def _check_batchable(request: dict[str, Any]) -> None:
    """spec §3.1: refuse at once what the Batch API would refuse, rather than after the
    batch is paid for and fails."""
    body = request["body"]
    problems: list[str] = []
    if body.get("stream"):
        problems.append("stream")
    model = body["model"]
    if model.endswith(":online"):
        problems.append("an :online model (web search)")
    plugins = body.get("plugins")
    if isinstance(plugins, list) and any(
        isinstance(p, dict) and p.get("id") == "web" for p in plugins
    ):
        problems.append("the web plugin")
    provider = body.get("provider")
    if provider is not None:
        if request["endpoint"] == "embeddings":
            problems.append("provider routing for embeddings")
        elif not isinstance(provider, dict):
            problems.append("a provider that isn't an object")
        elif set(provider) - PROVIDER_MEMBERS:
            unknown = sorted(set(provider) - PROVIDER_MEMBERS)
            problems.append(f"provider members other than only and allow_fallbacks: {unknown}")
    if _has_inline_data(body):
        problems.append("inline (base64) images, files, or audio; use public URLs")
    if problems:
        raise ValueError("OpenRouter's Batch API doesn't support " + "; ".join(problems))


def _submit_body(request: dict[str, Any], custom_id: str) -> dict[str, Any]:
    """The `POST /batches` body (spec §3.2). OpenRouter reads it as a stream and wants
    `requests` last. A body's `provider` doesn't pin a batch, so it moves to the top."""
    body = dict(request["body"])
    out: dict[str, Any] = {
        "endpoint": BATCH_ENDPOINTS[request["endpoint"]],
        "model": body["model"],
    }
    provider = body.pop("provider", None)
    if provider is not None:
        out["provider"] = provider
    out["requests"] = [{"custom_id": custom_id, "body": body}]
    return out


class _Call:
    """One call's progress: its batch, and whether it was resumed from a pending record."""

    def __init__(self, request: dict[str, Any], pending: _Pending | None) -> None:
        self.request = request
        self.pending = pending
        self.batch_id: str | None = None
        self.custom_id = ""
        self.resumed = False

    def submit_body(self) -> dict[str, Any]:
        return _submit_body(self.request, self.custom_id)


def _resumable(record: dict[str, Any]) -> tuple[str, str] | None:
    """The batch ID and custom ID of a pending record (spec §3.5) that can still be
    polled, or None."""
    batch_id, custom_id = record.get("batchId"), record.get("customId")
    submitted = record.get("submittedAt")
    if (
        record.get("backend") != PENDING_BACKEND
        or not isinstance(batch_id, str)
        or not isinstance(custom_id, str)
        or not isinstance(submitted, str)
    ):
        return None
    try:
        when = datetime.fromisoformat(submitted)
    except ValueError:
        return None
    if when.tzinfo is None:
        return None  # timestamps are UTC with Z (X3)
    age = datetime.now(UTC) - when
    if age > RESULTS_KEPT:
        log.info("llmemo: OpenRouter batch %s is too old to resume", batch_id)
        return None
    return batch_id, custom_id


def _number(value: object) -> float | None:
    return value if type(value) in (int, float) else None  # type: ignore[return-value]


class OpenRouterBatch(OpenRouter):
    """Sends `OpenRouter` requests through OpenRouter's Batch API (#16), which bills about
    half the normal price per token. Replies take minutes, or up to 24 hours (96 on Google
    Vertex), so use it for runs nobody waits on, e.g. evaluations.

        batch = OpenRouterBatch()
        request = OpenRouter.chat_request({"model": "...", "messages": [...]})
        result = await cache.acall(request, batch.acall)   # or: cache.call(request, batch)

    Requests are the same as `OpenRouter`'s, and so are their keys: a batched reply and a
    normal reply share an entry. The entry's `meta.batchId` says it was batched.

    Each call is its own batch of one request, so its cost is exactly what OpenRouter
    charged, and the spending limit works as it does for `OpenRouter`. Use `acall` to run
    many at once: it waits without holding a thread. A call polls every `poll_s` seconds.
    When OpenRouter refuses a submission for its rate limits (HTTP 429), the call waits
    `retry_s` and submits again, as often as it takes.

    A stopped process doesn't stop its batches, which finish and are paid for. Through a
    `Cache`, each call leaves a pending record in the cache folder (gitignored) while its
    batch runs, so a rerun picks up the same batch instead of paying for another. That
    works while OpenRouter keeps the results, 30 days.

    Requests the Batch API won't take raise `ValueError` before anything is sent: `stream`,
    base64 images, files, or audio, provider routing other than `only` and
    `allow_fallbacks` (or any for embeddings), and web search.
    """

    def __init__(
        self,
        *,
        api_key_env: str = "OPENROUTER_API_KEY",
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 120,
        embeddings_dtype: Literal["f64", "f32"] = "f64",
        poll_s: float = 30,
        retry_s: float = 60,
    ) -> None:
        super().__init__(
            api_key_env=api_key_env,
            base_url=base_url,
            timeout_s=timeout_s,
            embeddings_dtype=embeddings_dtype,
        )
        if poll_s <= 0 or retry_s <= 0:
            raise ValueError("poll_s and retry_s must be positive")
        self._poll_s = poll_s
        self._retry_s = retry_s

    def __repr__(self) -> str:
        return f"OpenRouterBatch(base_url={self._base_url!r})"

    # Calling ----------------------------------------------------------------------------

    def __call__(self, request: Any) -> Reply:
        call = self._start(request)
        while True:
            while call.batch_id is None and not self._submit(call):
                time.sleep(self._retry_s)
            while (batch := self._poll(call)) is None:
                time.sleep(self._poll_s)
            if batch is not _GONE:
                return self._reply(call, batch)

    async def acall(self, request: Any) -> Reply:
        """The async form, for `Cache.acall`. Each HTTP request runs in a worker thread,
        and the waits between them don't hold one."""
        call = self._start(request)
        while True:
            while call.batch_id is None and not await asyncio.to_thread(self._submit, call):
                await asyncio.sleep(self._retry_s)
            while (batch := await asyncio.to_thread(self._poll, call)) is None:
                await asyncio.sleep(self._poll_s)
            if batch is not _GONE:
                return await asyncio.to_thread(self._reply, call, batch)

    # Steps ------------------------------------------------------------------------------

    def _start(self, request: Any) -> _Call:
        request = without_hash_only(request)  # called directly, not through a Cache (#14)
        _check(request)
        _check_batchable(request)
        call = _Call(request, current_pending())
        if call.pending is not None and (record := call.pending.read()) is not None:
            resumed = _resumable(record)
            if resumed is not None:
                call.batch_id, call.custom_id = resumed
                call.resumed = True
                log.info("llmemo: resuming OpenRouter batch %s", call.batch_id)
        return call

    def _submit(self, call: _Call) -> bool:
        """Submit the call's batch. False when OpenRouter's rate limits refused it (429)."""
        call.custom_id = secrets.token_hex(8)  # random, never the key hash (K11)
        try:
            out = self._send("POST", "batches", call.submit_body(), error_member=False)
        except BackendError as e:
            if e.http_status == 429:
                log.warning(
                    "llmemo: OpenRouter's Batch API refused a batch for its rate limits;"
                    " submitting again in %s s",
                    self._retry_s,
                )
                return False
            raise
        batch_id = out.get("id")
        if not isinstance(batch_id, str) or not batch_id:
            raise BackendError("other", "OpenRouter's Batch API returned no batch ID")
        log.info("llmemo: submitted OpenRouter batch %s", batch_id)
        call.batch_id = batch_id
        if call.pending is not None:
            # spec §3.5: so a rerun after the process stops polls this batch.
            call.pending.write(
                {
                    "backend": PENDING_BACKEND,
                    "batchId": batch_id,
                    "customId": call.custom_id,
                    "submittedAt": _now(),
                }
            )
        return True

    def _poll(self, call: _Call) -> dict[str, Any] | None:
        """The batch once it has a final status, or None while it's running. Errors that
        may pass (network, timeout, 429, 5xx) count as still running, since the batch is
        paid for and resubmitting would pay again. `_GONE` when a resumed batch is no
        longer there, so the call is submitted again."""
        batch_id = call.batch_id
        assert batch_id is not None
        try:
            batch = self._send("GET", f"batches/{batch_id}", None, error_member=False)
        except BackendError as e:
            if call.resumed and e.http_status in (404, 410):
                log.warning(
                    "llmemo: OpenRouter batch %s is gone (HTTP %s), so the call is submitted again",
                    batch_id,
                    e.http_status,
                )
                call.batch_id, call.resumed = None, False
                return _GONE
            if e.kind in ("network", "timeout") or e.http_status in (429, 500, 502, 503, 504):
                log.warning("llmemo: checking OpenRouter batch %s failed: %s", batch_id, e)
                return None
            raise
        status = batch.get("status")
        if status not in FINAL_STATUSES:
            return None
        log.info("llmemo: OpenRouter batch %s is %s", batch_id, status)
        return batch

    def _results(self, batch_id: str) -> list[Any]:
        """Every result row from `GET /batches/{id}/results`, page by page."""
        rows: list[Any] = []
        cursor: str | None = None
        while True:
            query = f"?cursor={urllib.parse.quote(cursor, safe='')}" if cursor else ""
            path = f"batches/{batch_id}/results{query}"
            page = self._send("GET", path, None)
            data = page.get("data")
            if isinstance(data, list):
                rows += data
            cursor = page.get("next_cursor")
            if not page.get("has_more") or not isinstance(cursor, str) or not cursor:
                return rows

    def _reply(self, call: _Call, batch: dict[str, Any]) -> Reply:
        """spec §3.3: the reply from the batch's one result row."""
        request, batch_id, custom_id = call.request, call.batch_id, call.custom_id
        assert batch_id is not None
        key = self._key()
        status = batch["status"]
        if status != "completed":
            message = self._error_message(batch, key)
            detail = f": {message}" if message else ""
            raise BackendError("other", f"OpenRouter batch {batch_id} {status}{detail}")
        results = batch.get("results")
        if not isinstance(results, list):
            results = self._results(batch_id)
        row = next(
            (r for r in results if isinstance(r, dict) and r.get("custom_id") == custom_id),
            None,
        )
        if row is None:
            raise BackendError("other", f"OpenRouter batch {batch_id} has no result for the call")
        response = row.get("response")
        if not isinstance(response, dict):
            detail = self._error_message(row, key) or "no response"
            raise BackendError("http", f"OpenRouter batch {batch_id}: {detail}")
        code = response.get("status_code")
        body = response.get("body")
        if code != 200 or not isinstance(body, dict):
            message = self._error_message(body, key)
            detail = f": {message}" if message else ""
            status_code = code if type(code) is int else None
            raise BackendError(
                "http",
                f"HTTP {status_code} in OpenRouter batch {batch_id}{detail}",
                http_status=status_code,
            )
        if request["endpoint"] == "embeddings":
            reply = self._embeddings_reply(body)
        else:
            reply = self._chat_reply(body)
        # A batch of one: what OpenRouter charged for the batch is the call's cost.
        usage = batch.get("usage")
        charged = _number(usage.get("cost")) if isinstance(usage, dict) else None
        return Reply(
            reply.value,
            usage=reply.usage,
            cost_usd=charged if charged is not None else reply.cost_usd,
            served_model=reply.served_model,
            served_by=reply.served_by,
            billing="api",
            batch_id=batch_id,
        )
