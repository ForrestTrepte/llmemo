"""The `llmemo` command (#11): `llmemo limits`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from llmemo import Ledger
from llmemo._cli import main

FUTURE = "2099-01-01T00:00:00.000Z"
PAST = "2000-01-01T00:00:00.000Z"


def reading(ledger: Ledger, at: str, **windows: tuple[float, str]) -> None:
    ledger.append(
        {
            "kind": "subscription-usage",
            "at": at,
            "by": "ci",
            "provider": "claude-cli",
            "windows": {k: {"utilization": u, "resetsAt": r} for k, (u, r) in windows.items()},
        }
    )


def call(ledger: Ledger, at: str, cost: float) -> None:
    ledger._record_call(
        entry_id="1" * 64, attempt=0, cost_usd=cost, at=at, by="ci", billing="subscription"
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A run whose 5-hour window rose 20 points on $4 (5% per $1, $20 a window) and is at
    30%, and whose weekly window has reset since its last reading."""
    ledger = Ledger(tmp_path, branch="main", developer="dev", run="r")
    reading(ledger, "2026-11-30T20:00:00.000Z", five_hour=(0.10, FUTURE), seven_day=(0.5, PAST))
    call(ledger, "2026-11-30T20:01:00.000Z", 4.0)
    reading(ledger, "2026-11-30T20:02:00.000Z", five_hour=(0.30, FUTURE), seven_day=(0.6, PAST))
    return tmp_path


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = main(["limits", *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_table(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, str(root))
    assert code == 0
    five = next(line for line in out.splitlines() if line.startswith("five_hour"))
    assert "5.00 (4.75-5.25)" in five
    assert "$20.00" in five
    assert "1 spans, $4.00" in five
    assert "30%" in five and "resets Jan 01 00:00 UTC" in five
    assert "~$14.00" in five  # 70% of $20 left
    week = next(line for line in out.splitlines() if line.startswith("seven_day"))
    assert "reset Jan 01 00:00 UTC" in week
    assert "(reset)" in week  # a whole window once it has reset
    assert "About $14.00 of calls left before five_hour is full." in out


def test_json(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--json", str(root))
    assert code == 0
    rates: list[dict[str, Any]] = json.loads(out)
    five = next(r for r in rates if r["window"] == "five_hour")
    assert five["percent_per_usd"] == pytest.approx(5.0)
    assert five["usd_per_window"] == pytest.approx(20.0)
    assert five["left_usd"] == pytest.approx(14.0)
    assert five["read_at"] == "2026-11-30T20:02:00.000Z"


def test_options(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, out, _ = run(capsys, "--since", "2026-11-30T20:01", str(root))
    assert "no span with subscription calls" in out
    _, out, _ = run(capsys, "--provider", "other", str(root))
    assert out.startswith("No subscription-usage readings")
    _, out, _ = run(capsys, "--within", "all", str(root))
    assert "5.00 (4.75-5.25)" in out


def test_notes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = Ledger(tmp_path, branch="main", developer="dev", run="r")
    reading(ledger, "2026-11-30T20:00:00.000Z", five_hour=(0.10, FUTURE))
    reading(ledger, "2026-11-30T20:01:00.000Z", five_hour=(0.15, FUTURE))
    _, out, _ = run(capsys, str(tmp_path))
    assert "five_hour: no span with subscription calls" in out
    assert "five_hour: 1 pair(s) of readings rose with no calls recorded" in out
    assert "About" not in out


def test_no_readings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, str(tmp_path))
    assert code == 0
    assert out.startswith("No subscription-usage readings")


def test_bad_arguments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, str(tmp_path / "missing"))
    assert code == 2 and "no ledger folder" in err
    with pytest.raises(SystemExit):
        main(["limits", "--since", "soon"])
    assert "not an ISO date" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main([])


def test_python_m(root: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "llmemo", "limits", str(root)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "five_hour" in done.stdout
