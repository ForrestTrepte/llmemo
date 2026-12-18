"""The built-in OpenRouter backend (A10): chat completions and embeddings over HTTP.

The request shape and the metadata taken from replies are specified in
spec/backends.md §2, so a TypeScript package can make the same keys.
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any, Literal

from ._cache import Reply, Usage
from ._errors import BackendError, InsufficientCredit
from ._ledger import Ledger
from ._stored import Vector, without_hash_only

BACKEND = "openrouter"
ENDPOINTS = frozenset({"chat/completions", "embeddings"})
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
_MESSAGE_CHARS = 300


def _check(request: object) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise ValueError("an openrouter request must be an object (see OpenRouter.chat_request)")
    unknown = set(request) - {"backend", "endpoint", "body"}
    if unknown:
        raise ValueError(f"openrouter request: unknown members {sorted(unknown)}")
    if request.get("backend") != BACKEND:
        raise ValueError(f"openrouter request: backend must be {BACKEND!r}")
    if request.get("endpoint") not in ENDPOINTS:
        raise ValueError(f"openrouter request: endpoint must be one of {sorted(ENDPOINTS)}")
    body = request.get("body")
    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
        raise ValueError("openrouter request: body must be an object with a model")
    return request


def _http_error(message: str, status: int | None) -> BackendError:
    """spec/backends.md §2.2: 402 means the account's credit doesn't cover the call (#13)."""
    if status == 402:
        return InsufficientCredit(message, http_status=status)
    return BackendError("http", message, http_status=status)


def _count(value: object) -> int | None:
    return value if type(value) is int else None


def _usage(usage: Mapping[str, Any]) -> Usage:
    prompt = usage.get("prompt_tokens_details")
    prompt = prompt if isinstance(prompt, dict) else {}
    completion = usage.get("completion_tokens_details")
    completion = completion if isinstance(completion, dict) else {}
    return Usage(
        input_tokens=_count(usage.get("prompt_tokens")),
        output_tokens=_count(usage.get("completion_tokens")),
        reasoning_tokens=_count(completion.get("reasoning_tokens")),
        cache_read_tokens=_count(prompt.get("cached_tokens")),
        cache_write_tokens=_count(prompt.get("cache_write_tokens")),
    )


class OpenRouter:
    """Calls OpenRouter's HTTP API (A10). The API key is read from the environment
    variable `api_key_env` when a call is made, so replaying needs no key.

        openrouter = OpenRouter()
        request = OpenRouter.chat_request({"model": "...", "messages": [...]})
        result = cache.call(request, openrouter)          # or: cache.acall(request, openrouter.acall)
        result.reply["choices"][0]["message"]["content"]

    The body is sent as given and the reply body is stored unchanged (E1). In embedding
    replies, each `embedding` array is stored as a binary vector file (S12): float64 by
    default, or float32 with `embeddings_dtype="f32"`. The key never reaches a file: it is
    sent only in a header, and error messages are taken from the reply body with the key
    removed (E4).

    When the account's credit is too low, a call raises `InsufficientCredit` and nothing
    is saved. OpenRouter reserves credit for every request in flight, at the output price
    times `max_tokens`, or the model's longest possible reply if `max_tokens` isn't set.
    So set `max_tokens` when running several requests at once on a small balance.
    """

    def __init__(
        self,
        *,
        api_key_env: str = "OPENROUTER_API_KEY",
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 120,
        embeddings_dtype: Literal["f64", "f32"] = "f64",
    ) -> None:
        if embeddings_dtype not in ("f64", "f32"):
            raise ValueError(f"embeddings_dtype must be 'f64' or 'f32', not {embeddings_dtype!r}")
        self._api_key_env = api_key_env
        self._base_url: str = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._embeddings_dtype: Literal["f64", "f32"] = embeddings_dtype

    @property
    def embeddings_dtype(self) -> Literal["f64", "f32"]:
        """How embedding vectors are stored (S12): `f64` (exact) or `f32` (half the size)."""
        return self._embeddings_dtype

    def __repr__(self) -> str:
        return f"OpenRouter(base_url={self._base_url!r})"

    @staticmethod
    def chat_request(body: Mapping[str, Any]) -> dict[str, Any]:
        """A request for `POST /chat/completions` with this body (spec/backends.md §2.1)."""
        return _check({"backend": BACKEND, "endpoint": "chat/completions", "body": dict(body)})

    @staticmethod
    def embeddings_request(body: Mapping[str, Any]) -> dict[str, Any]:
        """A request for `POST /embeddings` with this body (spec/backends.md §2.1)."""
        return _check({"backend": BACKEND, "endpoint": "embeddings", "body": dict(body)})

    # Calling ----------------------------------------------------------------------------

    def __call__(self, request: Any) -> Reply:
        request = without_hash_only(request)  # called directly, not through a Cache (#14)
        _check(request)
        body = self._send("POST", request["endpoint"], request["body"])
        if request["endpoint"] == "embeddings":
            return self._embeddings_reply(body)
        return self._chat_reply(body)

    async def acall(self, request: Any) -> Reply:
        """The async form, for `Cache.acall`. It runs the call in a worker thread."""
        return await asyncio.to_thread(self, request)

    def key_total(self) -> tuple[float, float | None]:
        """The key's total spending so far and its limit, from `GET /key`, in US dollars."""
        data = self._send("GET", "key", None).get("data")
        data = data if isinstance(data, dict) else {}
        usage, limit = data.get("usage"), data.get("limit")
        if not isinstance(usage, (int, float)) or isinstance(usage, bool):
            raise BackendError("other", "OpenRouter's /key reply has no usage")
        if not isinstance(limit, (int, float)) or isinstance(limit, bool):
            return float(usage), None
        return float(usage), float(limit)

    def record_key_total(self, ledger: Ledger, *, source: str | None = None) -> float:
        """Append a `key-total` row (spec §10.2) to `ledger`, e.g. at the start of a
        recording run, so reports can show spending the call rows don't see. Returns the
        key's total."""
        usage, limit = self.key_total()
        ledger.record_key_total(BACKEND, usage, limit_usd=limit, source=source)
        return usage

    # Steps ------------------------------------------------------------------------------

    def _key(self) -> str:
        key = os.environ.get(self._api_key_env)
        if not key:
            raise RuntimeError(f"OpenRouter needs an API key in the {self._api_key_env} variable")
        return key

    def _send(
        self, method: str, path: str, body: object, *, error_member: bool = True
    ) -> dict[str, Any]:
        """The reply's JSON object. With `error_member`, a 200 reply that holds only an
        `error` is a failure (spec §2.2); the Batch API's objects always have one."""
        key = self._key()
        req = urllib.request.Request(
            f"{self._base_url}/{path}",
            method=method,
            data=None if body is None else json.dumps(body, ensure_ascii=False).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                data = resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                detail = self._error_message(json.loads(e.read()), key)
            except (OSError, ValueError):
                detail = None
            message = f"HTTP {status} from OpenRouter" + (f": {detail}" if detail else "")
            raise _http_error(message, status) from None
        except TimeoutError:
            raise BackendError("timeout", f"OpenRouter took over {self._timeout_s} s") from None
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                raise BackendError("timeout", f"OpenRouter took over {self._timeout_s} s") from None
            raise BackendError(
                "network", f"can't reach OpenRouter: {type(e.reason).__name__}"
            ) from None
        try:
            out = json.loads(data)
        except ValueError:
            raise BackendError("other", "OpenRouter's reply isn't JSON") from None
        if not isinstance(out, dict):
            raise BackendError("other", "OpenRouter's reply isn't a JSON object")
        if (
            error_member
            and out.get("error") is not None
            and "choices" not in out
            and "data" not in out
        ):
            # An error reported with status 200, e.g. when the provider fails.
            error = out["error"]
            code = error.get("code") if isinstance(error, dict) else None
            detail = self._error_message(out, key) or "unknown error"
            raise _http_error(
                f"OpenRouter reported an error: {detail}", code if type(code) is int else None
            )
        return out

    @staticmethod
    def _error_message(body: object, key: str) -> str | None:
        """Only `error.message`, shortened and with the key removed. The rest of an error
        body (e.g. the account's user ID) isn't kept."""
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        if not isinstance(message, str):
            return None
        message = message.replace(key, "[key]").strip()
        return message if len(message) <= _MESSAGE_CHARS else message[:_MESSAGE_CHARS] + "…"

    def _chat_reply(self, body: dict[str, Any]) -> Reply:
        usage = body.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        cost = usage.get("cost")
        model = body.get("model")
        provider = body.get("provider")
        return Reply(
            body,
            usage=_usage(usage),
            cost_usd=cost if type(cost) in (int, float) else None,
            served_model=model if isinstance(model, str) else None,
            served_by=provider if isinstance(provider, str) else None,
            billing="api",
        )

    def _embeddings_reply(self, body: dict[str, Any]) -> Reply:
        data = body.get("data")
        if isinstance(data, list):
            for item in data:
                # A base64 embedding (encoding_format "base64") is a string, kept as is.
                if isinstance(item, dict) and isinstance(item.get("embedding"), list):
                    item["embedding"] = Vector(item["embedding"], self._embeddings_dtype)
        return self._chat_reply(body)
