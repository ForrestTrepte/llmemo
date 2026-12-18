"""llmemo: a record-and-replay cache for LLM calls, stored as plain files committed to git.

    from llmemo import Cache, Reply

    cache = Cache("sim/cache", mode="record")  # or "replay"; LLMEMO_MODE overrides
    result = cache.call({"model": "...", "prompt": "Say hi."}, my_backend, label="greeting")
    result.reply, result.cached, result.meta

A backend is any `request -> Reply | JSON value` callable. Two are built in: ClaudeCli
(`claude -p`) and OpenRouter.

The format is specified in spec/format.md at the repository root.
"""

from ._cache import (
    Cache,
    CallInfo,
    Entry,
    Failures,
    LogCalls,
    Mode,
    Problem,
    Reply,
    Result,
    Usage,
    git_code_version,
)
from ._claude_cli import ClaudeCli, UsageReading, UsageWindow
from ._errors import (
    BackendError,
    CacheMiss,
    FormatError,
    InsufficientCredit,
    LlmemoError,
    ReplayedError,
    SpendLimitExceeded,
    UsageLimitReached,
)
from ._ledger import Ledger, LedgerFile, Spending, read_ledgers, summarize_spending
from ._limits import UsageRate, Within, subscription_rates
from ._openrouter import OpenRouter
from ._openrouter_batch import OpenRouterBatch
from ._stats import SpendLimit, Stats, Totals
from ._store import FileStore, MemoryStore, Store
from ._stored import HashOnly, Vector

__all__ = [
    "BackendError",
    "Cache",
    "CacheMiss",
    "CallInfo",
    "ClaudeCli",
    "Entry",
    "Failures",
    "FileStore",
    "FormatError",
    "HashOnly",
    "InsufficientCredit",
    "Ledger",
    "LedgerFile",
    "LlmemoError",
    "LogCalls",
    "MemoryStore",
    "Mode",
    "OpenRouter",
    "OpenRouterBatch",
    "Problem",
    "ReplayedError",
    "Reply",
    "Result",
    "SpendLimit",
    "SpendLimitExceeded",
    "Spending",
    "Stats",
    "Store",
    "Totals",
    "Usage",
    "UsageLimitReached",
    "UsageRate",
    "UsageReading",
    "UsageWindow",
    "Vector",
    "Within",
    "git_code_version",
    "read_ledgers",
    "subscription_rates",
    "summarize_spending",
]
