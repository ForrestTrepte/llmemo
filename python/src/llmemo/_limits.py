"""Subscription usage per API-equivalent dollar, from the spending ledgers (#11, M7, M8).

`subscription-usage` rows read each limit window's utilization at points in time, and
`call` rows say what the subscription's calls cost in API-equivalent dollars. Between two
readings, the change in a window over the cost of the calls in between is how much of
the window a dollar uses.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any, Literal

from ._ledger import LedgerFile

Within = Literal["run", "all"]

POINT = 0.01
"""Readings are whole percentage points, so each one is off by less than one point."""


def _time(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _stamp(t: datetime) -> str:
    """A ledger timestamp (spec §5.4), which compares with others as a string."""
    if t.tzinfo is None:
        raise ValueError("since must be timezone-aware")
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


@dataclass(frozen=True)
class UsageRate:
    """How much of one limit window a dollar of API-equivalent subscription calls uses,
    and the latest reading of that window.

    The rate rests on `spans`: pairs of readings with subscription calls between them.
    `percent_per_usd` is the best estimate: their total change over their total cost,
    which is the spans' rates averaged by cost, moved into `percent_per_usd_min` ..
    `percent_per_usd_max` if it falls outside.

    The min and max are bounds on the true rate, not a confidence interval. Each span
    alone puts the rate within its change, plus or minus the readings' one-point
    rounding, over its cost. If the rate is constant and nothing else used the account,
    it lies in all of those intervals, and the bounds are where they overlap. When they
    don't overlap, the spans don't agree on one rate (something else used the account,
    the mix of models changed, or the limits changed), and `consistent` is False, with
    no bounds.

    A window with readings but no span with cost has no rate (`percent_per_usd` is None).
    """

    provider: str
    window: str
    """As the readings name it, e.g. `five_hour` or `seven_day`."""
    percent_per_usd: float | None
    """Percentage points of the window per $1 of API-equivalent subscription calls."""
    percent_per_usd_min: float | None
    """The lowest the true rate can be, from the readings' rounding."""
    percent_per_usd_max: float | None
    """The highest the true rate can be, from the readings' rounding."""
    consistent: bool
    spans: int
    """How many spans the rate rests on: readings with subscription calls between them."""
    cost_usd: float
    """The spans' total cost."""
    change_percent: float
    """The spans' total change in utilization, in percentage points."""
    first_at: datetime | None
    """When the first span began."""
    last_at: datetime | None
    """When the last span ended."""
    resets: int
    """Spans skipped because the window reset between their readings."""
    full: int
    """Spans skipped because the window was full at the later reading, which caps the
    change."""
    unexplained: int
    """Pairs of readings with no subscription calls between them, whose window still rose
    by more than rounding: something unrecorded used the account (another project,
    interactive use, or calls written to a ledger that wasn't read)."""
    concurrent: int
    """Spans with rows from another run between their readings. Their calls are counted
    (by time), but the readings may be in a ledger that wasn't read."""
    utilization: float | None
    """The latest reading's utilization: 0.22 is 22%."""
    resets_at: datetime | None
    """When the window resets, as of the latest reading."""
    read_at: datetime | None
    """When the latest reading was taken."""
    spent_since_usd: float
    """Subscription calls recorded after the latest reading."""

    @property
    def usd_per_window(self) -> float | None:
        """A whole window in API-equivalent dollars."""
        if not self.percent_per_usd:
            return None
        return 100 / self.percent_per_usd

    def left_usd(self, now: datetime | None = None) -> float | None:
        """About how much more can be spent in the window at `now` (default: the current
        time): what the latest reading had left, less the calls recorded since. A whole
        window once `resets_at` has passed. None without a rate or a reading."""
        per_window = self.usd_per_window
        if per_window is None or self.utilization is None:
            return None
        now = now or datetime.now(UTC)
        if self.resets_at is not None and self.resets_at <= now:
            return per_window
        return max(0.0, (1 - self.utilization) * per_window - self.spent_since_usd)


@dataclass
class _Window:
    spans: int = 0
    cost: float = 0.0
    change: float = 0.0
    low: float = 0.0
    high: float = float("inf")
    first_at: str | None = None
    last_at: str | None = None
    resets: int = 0
    full: int = 0
    unexplained: int = 0
    concurrent: int = 0
    latest: tuple[str, dict[str, Any]] | None = None


def _rows(ledgers: Iterable[LedgerFile]) -> list[dict[str, Any]]:
    rows = [row for f in ledgers for row in f.rows]
    rows.sort(key=lambda r: r["at"])  # fixed-width UTC timestamps sort as strings
    return rows


def _readings(
    rows: list[dict[str, Any]], within: Within
) -> dict[tuple[str, str | None], list[dict[str, Any]]]:
    """Readings grouped into sequences whose neighbors are paired: per provider, and per
    run unless `within` is `all`."""
    groups: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for row in rows:
        if row["kind"] != "subscription-usage":
            continue
        run = row.get("run") if within == "run" else None
        if within == "run" and run is None:
            continue  # can't tell which run it belongs to
        groups.setdefault((row["provider"], run), []).append(row)
    return groups


def subscription_rates(
    ledgers: Iterable[LedgerFile],
    *,
    within: Within = "run",
    provider: str | None = None,
    since: datetime | None = None,
) -> list[UsageRate]:
    """Each limit window's usage per API-equivalent dollar, from the ledgers' readings and
    subscription calls (#11). Sorted by provider and window.

    Readings are paired with the next reading of the same run (`within="run"`, the
    default), or with the next reading at all (`within="all"`). A run is the rows
    written through one `Ledger` (see "Runs" in `Ledger`'s docstring). Between runs, a
    window also moves with interactive use and anything else that writes no ledger rows,
    so pair across runs only when nothing else used the account. A pair's cost is every
    `billing: subscription` call row between the two readings, whichever run wrote it.

    A window is skipped for a pair when the window reset in between (its `resetsAt`
    changed, or its utilization went down), or when it was full at the later reading.
    `provider` keeps only that provider's readings, and `since` only pairs that begin at
    or after it, e.g. after a known change to the plan or its limits.

    Ledgers on branches that aren't checked out aren't read. Read every ledger the account's
    calls go to (e.g. other projects' too) to see all of its spending.
    """
    rows = _rows(ledgers)
    calls = [
        (r["at"], r["costUsd"], r.get("run"))
        for r in rows
        if r["kind"] == "call" and r.get("billing") == "subscription"
    ]
    runs_at = [(r["at"], r.get("run")) for r in rows]
    since_s = _stamp(since) if since is not None else None

    windows: dict[tuple[str, str], _Window] = {}
    for row in rows:  # every reading, paired or not, for the latest
        if row["kind"] == "subscription-usage" and provider in (None, row["provider"]):
            for name, wr in row["windows"].items():
                windows.setdefault((row["provider"], name), _Window()).latest = (row["at"], wr)
    for (prov, _run), readings in _readings(rows, within).items():
        if provider is not None and prov != provider:
            continue
        for a, b in pairwise(readings):
            if since_s is not None and a["at"] < since_s:
                continue
            between = [c for c in calls if a["at"] < c[0] <= b["at"]]
            cost = sum(c[1] for c in between)
            others = any(
                run is not None and run != a.get("run")
                for at, run in runs_at
                if a["at"] < at < b["at"]
            )
            for name, wa in a["windows"].items():
                wb = b["windows"].get(name)
                if wb is None or "utilization" not in wa or "utilization" not in wb:
                    continue
                w = windows.setdefault((prov, name), _Window())
                # Rounded, so 0.44 - 0.26 is 18 points, not 17.999999999999996.
                change = round((wb["utilization"] - wa["utilization"]) / POINT, 6)
                if wa.get("resetsAt") != wb.get("resetsAt") or change < 0:
                    w.resets += 1
                    continue
                if wb["utilization"] >= 1 or wb.get("status") == "rejected":
                    w.full += 1
                    continue
                if cost <= 0:
                    if change > 1:
                        w.unexplained += 1
                    continue
                w.spans += 1
                w.cost += cost
                w.change += change
                w.low = max(w.low, (change - 1) / cost)
                w.high = min(w.high, (change + 1) / cost)
                w.first_at = min(w.first_at or a["at"], a["at"])
                w.last_at = max(w.last_at or b["at"], b["at"])
                w.concurrent += others

    out = []
    for (prov, name), w in sorted(windows.items()):
        rate: float | None = None
        low: float | None = None
        high: float | None = None
        consistent = True
        if w.spans:
            rate = w.change / w.cost
            if w.low <= w.high:
                low, high = w.low, w.high
                rate = min(max(rate, low), high)
            else:
                consistent = False
        utilization = resets_at = read_at = None
        spent_since = 0.0
        if w.latest is not None:
            at, latest = w.latest
            read_at = _time(at)
            utilization = latest.get("utilization")
            resets_at = _time(latest["resetsAt"]) if "resetsAt" in latest else None
            spent_since = sum((c[1] for c in calls if c[0] > at), 0.0)
        out.append(
            UsageRate(
                provider=prov,
                window=name,
                percent_per_usd=rate,
                percent_per_usd_min=low,
                percent_per_usd_max=high,
                consistent=consistent,
                spans=w.spans,
                cost_usd=w.cost,
                change_percent=w.change,
                first_at=_time(w.first_at) if w.first_at else None,
                last_at=_time(w.last_at) if w.last_at else None,
                resets=w.resets,
                full=w.full,
                unexplained=w.unexplained,
                concurrent=w.concurrent,
                utilization=utilization,
                resets_at=resets_at,
                read_at=read_at,
                spent_since_usd=spent_since,
            )
        )
    return out
