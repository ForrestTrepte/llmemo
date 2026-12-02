"""The `llmemo` command (T7). Its one command so far is `llmemo limits` (#11)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._errors import FormatError
from ._ledger import LedgerFile, read_ledgers
from ._limits import UsageRate, _stamp, subscription_rates


def _since(text: str) -> datetime:
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO date or time: {text!r}") from None
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="llmemo", description="Tools for llmemo caches.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    limits = commands.add_parser(
        "limits",
        help="how much of each subscription limit a dollar uses, and what's left",
        description=(
            "How much of each subscription limit window a dollar of API-equivalent calls"
            " uses, from the readings and calls in the spending ledgers, and about how much"
            " is left now. Readings come from ClaudeCli.record_usage()."
        ),
    )
    limits.add_argument(
        "roots",
        nargs="*",
        metavar="LEDGER",
        help="ledger folders to read (default: llm-spend/ at the top of the git repository)."
        " Give every folder the account's calls are recorded in, e.g. other projects' too",
    )
    limits.add_argument(
        "--within",
        choices=("run", "all"),
        default="run",
        help="pair readings within each run (default), or every reading with the next one,"
        " for when nothing else used the account between runs",
    )
    limits.add_argument("--provider", help="only this provider's readings, e.g. claude-cli")
    limits.add_argument(
        "--since",
        type=_since,
        metavar="WHEN",
        help="only spans that begin at or after this ISO date or time (UTC unless it says),"
        " e.g. after a change to the plan or its limits",
    )
    limits.add_argument("--json", action="store_true", help="print JSON instead of a table")
    return parser


def _when(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%b %d %H:%M")


def _ago(t: datetime, now: datetime) -> str:
    minutes = int((now - t).total_seconds() // 60)
    if minutes < 60:
        return f"{max(minutes, 0)} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} days ago"


def _rate(r: UsageRate) -> str:
    if r.percent_per_usd is None:
        return "-"
    digits = 2 if r.percent_per_usd >= 1 else 3
    text = f"{r.percent_per_usd:.{digits}f}"
    if r.percent_per_usd_min is not None and r.percent_per_usd_max is not None:
        text += f" ({r.percent_per_usd_min:.{digits}f}-{r.percent_per_usd_max:.{digits}f})"
    elif not r.consistent:
        text += " (inconsistent)"
    return text


def _latest(r: UsageRate, now: datetime) -> str:
    if r.utilization is None or r.read_at is None:
        return "-"
    text = f"{r.utilization:.0%} {_ago(r.read_at, now)}"
    if r.resets_at is not None:
        verb = "reset" if r.resets_at <= now else "resets"
        text += f", {verb} {_when(r.resets_at)} UTC"
    return text


def _left(r: UsageRate, now: datetime) -> str:
    left = r.left_usd(now)
    if left is None:
        return "-"
    text = f"~${left:,.2f}"
    if r.resets_at is not None and r.resets_at <= now:
        text += " (reset)"
    return text


def _table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return [
        "   ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip() for row in rows
    ]


def _notes(r: UsageRate) -> list[str]:
    notes = []
    if r.percent_per_usd is None:
        notes.append("no span with subscription calls between two readings yet, so no rate")
    if not r.consistent:
        notes.append(
            "the spans don't agree on one rate: something else used the account, or the"
            " mix of models or the limits changed (try --since)"
        )
    if r.unexplained:
        notes.append(
            f"{r.unexplained} pair(s) of readings rose with no calls recorded between them:"
            " something else used the account (interactive use, another project, or a"
            " ledger that wasn't read)"
        )
    if r.concurrent:
        notes.append(f"{r.concurrent} span(s) overlap another run, whose calls are counted")
    skipped = []
    if r.resets:
        skipped.append(f"{r.resets} across a reset")
    if r.full:
        skipped.append(f"{r.full} into a full window")
    if skipped:
        notes.append("skipped " + " and ".join(skipped))
    return notes


def _print_limits(rates: list[UsageRate], now: datetime) -> None:
    providers = sorted({r.provider for r in rates})
    for n, provider in enumerate(providers):
        group = [r for r in rates if r.provider == provider]
        if n:
            print()
        print(f"Subscription limits ({provider})")
        print()
        rows = [["window", "% per $1", "$ per window", "based on", "latest reading", "left now"]]
        for r in group:
            per_window = r.usd_per_window
            rows.append(
                [
                    r.window,
                    _rate(r),
                    "-" if per_window is None else f"${per_window:,.2f}",
                    f"{r.spans} spans, ${r.cost_usd:,.2f}" if r.spans else "-",
                    _latest(r, now),
                    _left(r, now),
                ]
            )
        for line in _table(rows):
            print(line)
        lefts = [(left, r.window) for r in group if (left := r.left_usd(now)) is not None]
        if lefts:
            left, window = min(lefts)
            print()
            print(f"About ${left:,.2f} of calls left before {window} is full.")
        notes = [(r.window, note) for r in group for note in _notes(r)]
        if notes:
            print()
            for window, note in notes:
                print(f"{window}: {note}")


def _json(rates: list[UsageRate], now: datetime) -> str:
    def plain(r: UsageRate) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in asdict(r).items():
            out[k] = _stamp(v) if isinstance(v, datetime) else v
        out["usd_per_window"] = r.usd_per_window
        out["left_usd"] = r.left_usd(now)
        return out

    return json.dumps([plain(r) for r in rates], indent=2, ensure_ascii=False)


def _limits(args: argparse.Namespace, now: datetime) -> int:
    ledgers: list[LedgerFile] = []
    try:
        if not args.roots:
            ledgers = read_ledgers()
        for root in args.roots:
            if not Path(root).is_dir():
                print(f"llmemo limits: no ledger folder {root}", file=sys.stderr)
                return 2
            ledgers += read_ledgers(root)
    except (ValueError, FormatError) as e:
        print(f"llmemo limits: {e}", file=sys.stderr)
        return 1
    rates = subscription_rates(
        ledgers, within=args.within, provider=args.provider, since=args.since
    )
    if args.json:
        print(_json(rates, now))
    elif not rates:
        print(
            "No subscription-usage readings in the ledgers. Record some with"
            " ClaudeCli.record_usage() at the start and end of a run."
        )
    else:
        _print_limits(rates, now)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `llmemo` command with `argv` (default: the process's arguments)."""
    args = _parser().parse_args(argv)
    if args.command == "limits":
        return _limits(args, datetime.now(UTC))
    raise AssertionError(args.command)  # argparse rejects other commands
