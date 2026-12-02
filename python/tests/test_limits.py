"""Subscription usage per API-equivalent dollar, from the ledgers (#11)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from llmemo import Ledger, UsageRate, read_ledgers, subscription_rates

RESET_5H = "2026-11-30T23:00:00.000Z"
RESET_7D = "2026-12-03T00:00:00.000Z"


def at(minute: int) -> str:
    return f"2026-11-30T{20 + minute // 60:02d}:{minute % 60:02d}:00.000Z"


def window(utilization: float, resets_at: str = RESET_5H, **more: Any) -> dict[str, Any]:
    return {"utilization": utilization, "resetsAt": resets_at, **more}


class Writer:
    def __init__(self, root: Path) -> None:
        self.root = root

    def ledger(self, run: str, developer: str = "dev") -> Ledger:
        return Ledger(self.root, branch="main", developer=developer, run=run)

    def reading(self, run: str, minute: int, **windows: dict[str, Any]) -> None:
        self.ledger(run).append(
            {
                "kind": "subscription-usage",
                "at": at(minute),
                "by": "ci",
                "provider": "claude-cli",
                "windows": windows,
            }
        )

    def call(
        self, run: str, minute: int, cost: float, billing: str = "subscription", **more: Any
    ) -> None:
        self.ledger(run, **more)._record_call(
            entry_id="1" * 64, attempt=0, cost_usd=cost, at=at(minute), by="ci", billing=billing
        )

    def rates(self, **options: Any) -> dict[str, UsageRate]:
        return {r.window: r for r in subscription_rates(read_ledgers(self.root), **options)}


@pytest.fixture
def w(tmp_path: Path) -> Writer:
    return Writer(tmp_path)


def test_rate_is_change_over_cost(w: Writer) -> None:
    w.reading("r", 0, five_hour=window(0.10), seven_day=window(0.30, RESET_7D))
    w.call("r", 1, 2.0)
    w.call("r", 2, 2.0)
    w.reading("r", 3, five_hour=window(0.24), seven_day=window(0.32, RESET_7D))
    rates = w.rates()
    five = rates["five_hour"]
    assert five.percent_per_usd == pytest.approx(3.5)
    assert five.usd_per_window == pytest.approx(100 / 3.5)
    assert five.percent_per_usd_min == pytest.approx(
        13 / 4
    ) and five.percent_per_usd_max == pytest.approx(15 / 4)
    assert (five.spans, five.cost_usd, five.change_percent) == (1, 4.0, 14.0)
    assert five.consistent
    assert rates["seven_day"].percent_per_usd == pytest.approx(0.5)
    assert rates["seven_day"].percent_per_usd_min == pytest.approx(0.25)
    assert five.first_at == datetime(2026, 11, 30, 20, 0, tzinfo=UTC)
    assert five.last_at == datetime(2026, 11, 30, 20, 3, tzinfo=UTC)


def test_only_subscription_calls_between_readings_count(w: Writer) -> None:
    w.call("r", 0, 50.0)  # before the first reading
    w.reading("r", 1, five_hour=window(0.10))
    w.call("r", 2, 2.0)
    w.call("r", 2, 9.0, billing="api")
    w.call("other", 2, 2.0, developer="someone-else")  # another run, another file: counted
    w.reading("r", 3, five_hour=window(0.24))
    w.call("r", 4, 50.0)  # after the last reading
    five = w.rates()["five_hour"]
    assert five.cost_usd == 4.0
    assert five.concurrent == 1
    assert five.spent_since_usd == 50.0


def test_a_reset_skips_that_window_only(w: Writer) -> None:
    w.reading("r", 0, five_hour=window(0.80), seven_day=window(0.30, RESET_7D))
    w.call("r", 1, 2.0)
    w.reading(
        "r", 2, five_hour=window(0.05, "2026-12-01T04:00:00.000Z"), seven_day=window(0.31, RESET_7D)
    )
    rates = w.rates()
    assert rates["five_hour"].spans == 0
    assert rates["five_hour"].resets == 1
    assert rates["five_hour"].percent_per_usd is None
    assert rates["seven_day"].spans == 1


def test_a_drop_in_utilization_is_a_reset(w: Writer) -> None:
    w.reading("r", 0, five_hour=window(0.50))
    w.call("r", 1, 2.0)
    w.reading("r", 2, five_hour=window(0.10))  # same resetsAt, but it went down
    assert w.rates()["five_hour"].resets == 1


def test_a_full_window_is_skipped(w: Writer) -> None:
    w.reading("r", 0, five_hour=window(0.90))
    w.call("r", 1, 5.0)
    w.reading("r", 2, five_hour=window(1.0, status="rejected"))
    five = w.rates()["five_hour"]
    assert (five.spans, five.full) == (0, 1)


def test_within_run_or_all(w: Writer) -> None:
    w.reading("a", 0, five_hour=window(0.10))
    w.call("a", 1, 1.0)
    w.reading("a", 2, five_hour=window(0.14))
    w.reading("b", 10, five_hour=window(0.20))  # 6 points between runs, with no calls
    w.call("b", 11, 1.0)
    w.reading("b", 12, five_hour=window(0.24))
    w.call("c", 20, 1.0)  # a run with no readings, between b and d
    w.reading("d", 30, five_hour=window(0.30))
    by_run = w.rates()["five_hour"]
    assert (by_run.spans, by_run.cost_usd, by_run.unexplained) == (2, 2.0, 0)
    every = w.rates(within="all")["five_hour"]
    assert (every.spans, every.cost_usd, every.unexplained) == (3, 3.0, 1)


def test_pooled_as_a_ratio_of_sums_within_the_overlap(w: Writer) -> None:
    w.reading("a", 0, five_hour=window(0.10))
    w.call("a", 1, 1.0)
    w.reading("a", 2, five_hour=window(0.14))  # 3..5 per $
    w.reading("b", 3, five_hour=window(0.14))
    w.call("b", 4, 9.0)
    w.reading("b", 5, five_hour=window(0.50))  # 35/9..37/9 per $
    five = w.rates()["five_hour"]
    assert five.change_percent == 40.0
    assert five.percent_per_usd == pytest.approx(4.0)
    assert five.percent_per_usd_min == pytest.approx(
        35 / 9
    ) and five.percent_per_usd_max == pytest.approx(37 / 9)


def test_the_rate_is_kept_within_the_overlap(w: Writer) -> None:
    w.reading("a", 0, five_hour=window(0.10))
    w.call("a", 1, 1.0)
    w.reading("a", 2, five_hour=window(0.12))  # 1..3 per $
    w.reading("b", 3, five_hour=window(0.12))
    w.call("b", 4, 1.0)
    w.reading("b", 5, five_hour=window(0.16))  # 3..5 per $; the ratio of sums is 3
    w.reading("c", 6, five_hour=window(0.16))
    w.call("c", 7, 10.0)
    w.reading("c", 8, five_hour=window(0.45))  # 2.8..3.0 per $
    five = w.rates()["five_hour"]
    assert five.change_percent / five.cost_usd < 3.0  # 35 / 12
    assert (
        five.percent_per_usd_min
        == five.percent_per_usd_max
        == five.percent_per_usd
        == pytest.approx(3.0)
    )


def test_spans_that_disagree_are_inconsistent(w: Writer) -> None:
    w.reading("a", 0, five_hour=window(0.10))
    w.call("a", 1, 10.0)
    w.reading("a", 2, five_hour=window(0.20))  # 0.9..1.1 per $
    w.reading("b", 3, five_hour=window(0.20))
    w.call("b", 4, 10.0)
    w.reading("b", 5, five_hour=window(0.50))  # 2.9..3.1 per $
    five = w.rates()["five_hour"]
    assert not five.consistent
    assert five.percent_per_usd_min is None and five.percent_per_usd_max is None
    assert five.percent_per_usd == pytest.approx(2.0)


def test_unknown_windows_are_reported(w: Writer) -> None:
    w.reading("r", 0, seven_day_opus=window(0.10, RESET_7D))
    w.call("r", 1, 1.0)
    w.reading("r", 2, seven_day_opus=window(0.11, RESET_7D))
    assert w.rates()["seven_day_opus"].percent_per_usd == pytest.approx(1.0)


def test_no_readings_or_no_cost(w: Writer) -> None:
    assert w.rates() == {}
    w.call("r", 0, 1.0)
    assert w.rates() == {}
    w.reading("r", 1, five_hour=window(0.10))
    w.reading("r", 2, five_hour=window(0.11))
    five = w.rates()["five_hour"]
    assert five.percent_per_usd is None and five.usd_per_window is None
    assert five.left_usd() is None
    assert five.utilization == 0.11
    assert five.unexplained == 0  # one point is rounding


def test_a_rise_with_no_calls_is_unexplained(w: Writer) -> None:
    w.reading("r", 0, five_hour=window(0.10))
    w.reading("r", 1, five_hour=window(0.13))
    assert w.rates()["five_hour"].unexplained == 1


def test_since(w: Writer) -> None:
    w.reading("a", 0, five_hour=window(0.10))
    w.call("a", 1, 1.0)
    w.reading("a", 2, five_hour=window(0.20))
    w.reading("b", 10, five_hour=window(0.20))
    w.call("b", 11, 1.0)
    w.reading("b", 12, five_hour=window(0.24))
    five = w.rates(since=datetime(2026, 11, 30, 20, 5, tzinfo=UTC))["five_hour"]
    assert (five.spans, five.change_percent) == (1, 4.0)
    with pytest.raises(ValueError, match="timezone"):
        w.rates(since=datetime(2026, 11, 30))


def test_provider(w: Writer) -> None:
    w.reading("r", 0, five_hour=window(0.10))
    assert w.rates(provider="someone-else") == {}
    assert "five_hour" in w.rates(provider="claude-cli")


def test_left_usd(w: Writer) -> None:
    w.reading("r", 0, five_hour=window(0.10))
    w.call("r", 1, 4.0)
    w.reading("r", 2, five_hour=window(0.30))  # 5% per $, $20 per window
    w.call("r", 3, 1.0)  # after the reading
    five = w.rates()["five_hour"]
    before_reset = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)
    assert five.left_usd(before_reset) == pytest.approx(0.7 * 20 - 1)
    assert five.left_usd(datetime(2026, 11, 30, 23, 0, tzinfo=UTC)) == pytest.approx(20)
    assert five.read_at == datetime(2026, 11, 30, 20, 2, tzinfo=UTC)
    assert five.resets_at == datetime(2026, 11, 30, 23, 0, tzinfo=UTC)
