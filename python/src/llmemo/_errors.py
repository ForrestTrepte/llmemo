"""Exceptions raised by llmemo."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

# The codes of spec/format.md §8. Both packages and their tests agree on these.
FORMAT_CODES = frozenset(
    {
        "not-a-cache",
        "unsupported-format",
        "too-large",
        "invalid-json",
        "invalid-value",
        "schema",
        "content-mismatch",
        "key-mismatch",
        "blob-missing",
        "blob-mismatch",
        "blob-invalid",
        "invalid-key",
    }
)


class LlmemoError(Exception):
    """Base class for every error llmemo raises."""


class FormatError(LlmemoError, ValueError):
    """A key or value breaks the format, or the cache is damaged (spec §8).

    `code` is one of the spec's error codes, e.g. `invalid-value` or `key-mismatch`.
    """

    def __init__(self, code: str, message: str) -> None:
        assert code in FORMAT_CODES, code
        super().__init__(f"{code}: {message}")
        self.code = code


class CacheMiss(LlmemoError):
    """A lookup missed in replay mode (M2). The message names the call by label, variant,
    and attempt, never by key hash, since CI logs may be public (K11)."""

    def __init__(
        self,
        label: str | None,
        variant: str | None,
        attempt: int,
        *,
        missing_folder: str | None = None,
    ) -> None:
        parts = [f"label={label!r}"] if label is not None else []
        if variant is not None:
            parts.append(f"variant={variant!r}")
        parts.append(f"attempt={attempt}")
        folder = (
            f" The cache folder {missing_folder} doesn't exist yet. If that path is wrong, fix"
            " it. Otherwise nothing has been recorded there."
            if missing_folder is not None
            else ""
        )
        super().__init__(
            "llmemo cache miss in replay mode: "
            + ", ".join(parts)
            + "."
            + folder
            + " To record it, run with LLMEMO_MODE=record (this calls the backend and may cost"
            " money), then commit the new files in the cache folder."
        )
        self.missing_folder = missing_folder
        self.label = label
        self.variant = variant
        self.attempt = attempt


class SpendLimitExceeded(LlmemoError):
    """The run's spending limit was reached, so the backend wasn't called (M6)."""


class BackendError(LlmemoError):
    """A backend call failed without a reply: a timeout, network or HTTP error, or crash.

    Backends raise this so llmemo can save the failure (E5, spec §5.3). `kind` should be
    one of `timeout`, `network`, `http`, `process`, or `other`. Never put secrets in
    `message` or `details`.
    """

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        http_status: int | None = None,
        exit_code: int | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message
        self.http_status = http_status
        self.exit_code = exit_code
        self.details = details

    def to_json(self) -> dict[str, Any]:
        """The error object of spec §5.3."""
        out: dict[str, Any] = {"kind": self.kind, "message": self.message}
        if self.http_status is not None:
            out["httpStatus"] = self.http_status
        if self.exit_code is not None:
            out["exitCode"] = self.exit_code
        if self.details is not None:
            out["details"] = self.details
        return out

    @classmethod
    def from_json(cls, error: dict[str, Any]) -> BackendError:
        return cls(
            error["kind"],
            error["message"],
            http_status=error.get("httpStatus"),
            exit_code=error.get("exitCode"),
            details=error.get("details"),
        )


class UsageLimitReached(BackendError):
    """The account's usage limit refused the call (kind `usage-limit`, spec §5.3).

    It's about the account, not the request, so it's never saved, whatever `failures` is.
    `resets_at` is when the limit resets (UTC), and `limit_type` names the limit (e.g.
    `five_hour`), when the backend reports them. A harness can stop here and rerun after
    `resets_at`: everything recorded so far replays from the cache.
    """

    def __init__(
        self,
        message: str,
        *,
        resets_at: datetime | None = None,
        limit_type: str | None = None,
        http_status: int | None = None,
        exit_code: int | None = None,
    ) -> None:
        details: dict[str, Any] = {}
        if resets_at is not None:
            details["resetsAt"] = _utc_iso(resets_at)
        if limit_type is not None:
            details["limitType"] = limit_type
        super().__init__(
            "usage-limit",
            message,
            http_status=http_status,
            exit_code=exit_code,
            details=details or None,
        )
        self.resets_at = resets_at
        self.limit_type = limit_type


class InsufficientCredit(BackendError):
    """The account can't pay for the call (kind `insufficient-credit`, spec §5.3), e.g.
    OpenRouter's HTTP 402, or a Claude subscription that doesn't cover the model (#13).

    Like `UsageLimitReached`, it's about the account, not the request, so it's never
    saved, whatever `failures` is. Waiting doesn't help: add credits or switch models,
    then rerun. Everything recorded so far replays from the cache. `message` is the
    provider's message.
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        exit_code: int | None = None,
    ) -> None:
        super().__init__(
            "insufficient-credit", message, http_status=http_status, exit_code=exit_code
        )

    def __str__(self) -> str:
        return (
            f"{self.kind}: {self.message} (llmemo saved nothing for this call. Add credits or"
            " switch models, then rerun.)"
        )


# Failure kinds that are about the account, not the request. A writer never stores them
# (spec §5.3), since a replay would block the call after the account is fixed.
ACCOUNT_KINDS = frozenset({"usage-limit", "insufficient-credit"})


def _utc_iso(t: datetime) -> str:
    """X3: UTC ISO 8601 with milliseconds and Z."""
    t = t.astimezone(UTC)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


class ReplayedError(BackendError):
    """A hit on an error entry (spec §5.3): the stored failure, raised again on purpose."""

    def __init__(self, entry_id: str, error: dict[str, Any]) -> None:
        super().__init__(
            error["kind"],
            error["message"],
            http_status=error.get("httpStatus"),
            exit_code=error.get("exitCode"),
            details=error.get("details"),
        )
        self.entry_id = entry_id
        self.error = error
