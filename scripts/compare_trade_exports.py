#!/usr/bin/env python3
"""Compare two normalised trade lists and emit a parity report (#476).

Source-agnostic on purpose: each side is read by a *reader* that normalises
to the shared trade-list schema (the ``trades.parquet`` columns, #541) —
``parquet`` for the native job's output, ``mt5_csv`` for the
``TradeExport.mqh`` deals CSV. PineTS (#543) adds a reader, not a new
script.

Matching is by direction plus entry time within ``--match-tolerance-seconds``
(greedy nearest, ties to the earlier trade id — the same convention
``scripts/analyze_mt5_parity.py`` uses for report-vs-platform matching).
For every matched pair the entry/exit time and price deltas and the PnL
deltas are reported; unmatched trades on each side are listed; the first
divergent trade — the earliest entry that is unmatched or whose deltas exceed
the identity thresholds — is called out; and both sides' stats come from
``runner.trade_stats.compute_trade_list_stats`` so the numbers are produced
by identical code on identical curve shapes.

Output: a Markdown report for a PR comment (``--markdown-out``) plus the full
structured result as JSON (``--json-out``). Stdout gets a short summary.

Run as::

    python -m scripts.compare_trade_exports \\
        --left native/trades.parquet --left-label native \\
        --right mt5/te_trades.csv --right-source mt5_csv --right-label mt5 \\
        --markdown-out parity.md --json-out parity.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.compare_trade_exports
import sys as _sys
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from pathlib import Path as _path
from typing import Any

import pandas as pd

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("compare_trade_exports")
# --- end import-origin guard ---
# The guard module performs `import shared` itself, so this line is no longer read at run time - it
# is the anchor `tests/test_script_import_origin.py` scans for when it builds the roster of scripts
# that must carry the guard. Kept deliberately, and silenced rather than removed: dropping it would
# take this script off the roster and out of the gate that keeps the guard alive.
import shared  # noqa: F401

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from runner.trade_stats import compute_trade_list_stats
from tools.mt5_ci.read_trade_export import (
    read_mt5_trade_export,
    read_trade_list_parquet,
)

#: Stats keys shown in the comparison table, in display order. The JSON
#: output carries the full stats dicts.
_STATS_TABLE_KEYS = (
    "total_trades",
    "win_rate",
    "profit_factor",
    "total_pnl",
    "avg_winner",
    "avg_loser",
    "max_drawdown_pct",
    "sharpe_ratio",
    "sortino_ratio",
    "calmar_ratio",
    "cagr",
    "total_return",
    "max_consecutive_wins",
    "max_consecutive_losses",
)

_SOURCE_READERS = {
    "parquet": lambda path, **kw: read_trade_list_parquet(path),
    "mt5_csv": lambda path, **kw: read_mt5_trade_export(path),
}

_AUTO_SUFFIXES = {".parquet": "parquet", ".csv": "mt5_csv"}


@dataclass
class TradeRecord:
    """One normalised trade with parsed timestamps for matching."""

    trade_id: Any
    symbol: str
    direction: str
    entry_time: pd.Timestamp
    entry_price: float
    quantity: float
    exit_time: pd.Timestamp | None
    exit_price: float | None
    pnl: float | None
    net_pnl: float | None
    exit_reason: str | None
    row: dict[str, Any] = field(repr=False, default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "entry_time": self.entry_time.isoformat(),
            "entry_price": self.entry_price,
            "exit_time": self.exit_time.isoformat() if self.exit_time is not None else None,
            "exit_price": self.exit_price,
            "quantity": self.quantity,
            "pnl": self.pnl,
            "net_pnl": self.net_pnl,
            "exit_reason": self.exit_reason,
        }


def _to_records(rows: list[dict[str, Any]]) -> list[TradeRecord]:
    records: list[TradeRecord] = []
    for index, row in enumerate(rows):
        entry_time = pd.to_datetime(row.get("entry_time"), utc=True, errors="coerce")
        if pd.isna(entry_time):
            raise ValueError(f"trade row {index}: entry_time is not a timestamp")
        exit_time = pd.to_datetime(row.get("exit_time"), utc=True, errors="coerce")
        records.append(
            TradeRecord(
                trade_id=row.get("trade_id", index),
                symbol=str(row.get("symbol") or ""),
                direction=str(row.get("direction", "")).upper(),
                entry_time=pd.Timestamp(entry_time),
                entry_price=_required_float(
                    row.get("entry_price"), field_name="entry_price", index=index
                ),
                quantity=_required_float(
                    row.get("quantity"), field_name="quantity", index=index
                ),
                exit_time=None if pd.isna(exit_time) else pd.Timestamp(exit_time),
                exit_price=_opt_float(row.get("exit_price")),
                pnl=_opt_float(row.get("pnl")),
                net_pnl=_opt_float(row.get("net_pnl")),
                exit_reason=row.get("exit_reason"),
                row=dict(row),
            )
        )
    return records


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if not math.isnan(number) else None


def _required_float(value: Any, *, field_name: str, index: int) -> float:
    """Strict float for schema-required fields: missing or non-finite is a
    malformed trade list, not a zero."""
    if value is None:
        raise ValueError(f"trade row {index}: {field_name} is missing")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"trade row {index}: {field_name} is not a number: {value!r}"
        ) from None
    if not math.isfinite(number):
        raise ValueError(f"trade row {index}: {field_name} is not finite: {value!r}")
    return number


def read_side(
    path: Path,
    source: str,
    *,
    server_offset: str = "",
    contract_size: float | None = None,
) -> list[dict[str, Any]]:
    """Dispatch one side's file to its reader (source-agnostic seam)."""
    kind = source
    if kind == "auto":
        kind = _AUTO_SUFFIXES.get(path.suffix.lower())
        if kind is None:
            raise ValueError(
                f"{path}: cannot auto-detect the trade-list source from the "
                f"suffix; pass --source explicitly (known: "
                f"{', '.join(sorted(_SOURCE_READERS))})"
            )
    if kind == "mt5_csv":
        return read_mt5_trade_export(
            path, server_offset=server_offset, contract_size=contract_size
        )
    if kind == "parquet":
        return read_trade_list_parquet(path)
    raise ValueError(f"unknown trade-list source {source!r}")


@dataclass
class TradeSide:
    """One side of a parity comparison: the normalised rows plus where they
    came from (display label, reader source kind, file path)."""

    rows: list[dict[str, Any]]
    label: str
    source: str
    path: str


@dataclass
class MatchedPair:
    left: TradeRecord
    right: TradeRecord
    entry_time_delta_s: float
    exit_time_delta_s: float | None
    entry_price_delta: float
    exit_price_delta: float | None
    quantity_delta: float
    pnl_delta: float | None
    net_pnl_delta: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "left": self.left.summary(),
            "right": self.right.summary(),
            "entry_time_delta_s": self.entry_time_delta_s,
            "exit_time_delta_s": self.exit_time_delta_s,
            "entry_price_delta": self.entry_price_delta,
            "exit_price_delta": self.exit_price_delta,
            "quantity_delta": self.quantity_delta,
            "pnl_delta": self.pnl_delta,
            "net_pnl_delta": self.net_pnl_delta,
        }


@dataclass
class Divergence:
    """The first trade-level divergence between the two lists."""

    kind: str  # "unmatched_left" | "unmatched_right" | "matched_delta"
    trade: TradeRecord
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "trade": self.trade.summary(),
            "detail": self.detail,
        }


def _match_trades(
    left: list[TradeRecord],
    right: list[TradeRecord],
    *,
    tolerance_seconds: float,
) -> tuple[list[MatchedPair], list[TradeRecord], list[TradeRecord]]:
    """Greedy match on (direction, entry time within tolerance).

    Each side is sorted by entry time; for every left trade the unused right
    trade of the same direction with the smallest |entry-time delta| inside
    the window is taken (ties: earliest entry, then lowest trade id). This is
    the nearest-neighbour form of the exact-key matching
    ``analyze_mt5_parity`` uses, extended to a tolerance because MT5 deal
    times and platform fill times can land on adjacent ticks.
    """
    tolerance = pd.Timedelta(seconds=tolerance_seconds)

    def sort_key(rec: TradeRecord) -> tuple[pd.Timestamp, tuple[int, Any]]:
        return (rec.entry_time, _sort_id(rec.trade_id))

    left_sorted = sorted(left, key=sort_key)
    right_by_dir: dict[str, list[TradeRecord]] = {}
    for rec in right:
        right_by_dir.setdefault(rec.direction, []).append(rec)
    for group in right_by_dir.values():
        group.sort(key=sort_key)
    group_times = {
        direction: [rec.entry_time for rec in group]
        for direction, group in right_by_dir.items()
    }
    used: dict[str, set[int]] = {direction: set() for direction in right_by_dir}

    matched: list[MatchedPair] = []
    unmatched_left: list[TradeRecord] = []

    for lrec in left_sorted:
        group = right_by_dir.get(lrec.direction)
        best_j = (
            _best_unused_index(
                group,
                group_times[lrec.direction],
                used[lrec.direction],
                lrec.entry_time,
                tolerance,
            )
            if group
            else None
        )
        if best_j is None:
            unmatched_left.append(lrec)
            continue
        used[lrec.direction].add(best_j)
        matched.append(_pair(lrec, group[best_j]))

    unmatched_right = [
        rec
        for direction, group in right_by_dir.items()
        for j, rec in enumerate(group)
        if j not in used[direction]
    ]
    return matched, unmatched_left, unmatched_right


def _best_unused_index(
    group: list[TradeRecord],
    times: list[pd.Timestamp],
    taken: set[int],
    entry_time: pd.Timestamp,
    tolerance: pd.Timedelta,
) -> int | None:
    """Index of the unused same-direction trade nearest ``entry_time`` inside
    the tolerance window (ties: earliest entry, then lowest trade id), or
    ``None``. Candidates live in ``[entry - tol, entry + tol]``; the scan
    covers exactly that window — ``bisect_right`` on the upper bound so
    duplicates sitting on the boundary are all visible.
    """
    lo = bisect_left(times, entry_time - tolerance)
    hi = bisect_right(times, entry_time + tolerance)
    best_j: int | None = None
    best_key: tuple[pd.Timedelta, tuple[int, Any]] | None = None
    for j in range(lo, hi):
        if j in taken:
            continue
        delta = abs(group[j].entry_time - entry_time)
        if delta > tolerance:
            continue
        key = (delta, _sort_id(group[j].trade_id))
        if best_key is None or key < best_key:
            best_key = key
            best_j = j
    return best_j


def _sort_id(trade_id: Any) -> tuple[int, Any]:
    """Deterministic ordering key for arbitrary trade ids."""
    if isinstance(trade_id, int):
        return (0, trade_id)
    try:
        return (0, int(trade_id))
    except (TypeError, ValueError):
        return (1, str(trade_id))


def _pair(left: TradeRecord, right: TradeRecord) -> MatchedPair:
    exit_delta = (
        (left.exit_time - right.exit_time).total_seconds()
        if left.exit_time is not None and right.exit_time is not None
        else None
    )
    return MatchedPair(
        left=left,
        right=right,
        entry_time_delta_s=(left.entry_time - right.entry_time).total_seconds(),
        exit_time_delta_s=exit_delta,
        entry_price_delta=left.entry_price - right.entry_price,
        exit_price_delta=(
            left.exit_price - right.exit_price
            if left.exit_price is not None and right.exit_price is not None
            else None
        ),
        quantity_delta=left.quantity - right.quantity,
        pnl_delta=(
            left.pnl - right.pnl if left.pnl is not None and right.pnl is not None else None
        ),
        net_pnl_delta=(
            left.net_pnl - right.net_pnl
            if left.net_pnl is not None and right.net_pnl is not None
            else None
        ),
    )


def _first_divergence(
    matched: list[MatchedPair],
    unmatched_left: list[TradeRecord],
    unmatched_right: list[TradeRecord],
    *,
    price_tolerance: float,
    pnl_tolerance: float,
) -> Divergence | None:
    """Earliest divergent trade: unmatched on either side, or a matched pair
    whose price/PnL deltas exceed the identity thresholds."""
    events: list[tuple[pd.Timestamp, Divergence]] = [
        (rec.entry_time, Divergence("unmatched_left", rec, "no right-side match"))
        for rec in unmatched_left
    ]
    events += [
        (rec.entry_time, Divergence("unmatched_right", rec, "no left-side match"))
        for rec in unmatched_right
    ]
    for pair in matched:
        reasons = []
        if abs(pair.entry_price_delta) > price_tolerance:
            reasons.append(f"entry_price_delta={pair.entry_price_delta:.6g}")
        if pair.exit_price_delta is not None and abs(pair.exit_price_delta) > price_tolerance:
            reasons.append(f"exit_price_delta={pair.exit_price_delta:.6g}")
        if pair.pnl_delta is not None and abs(pair.pnl_delta) > pnl_tolerance:
            reasons.append(f"pnl_delta={pair.pnl_delta:.6g}")
        if pair.net_pnl_delta is not None and abs(pair.net_pnl_delta) > pnl_tolerance:
            reasons.append(f"net_pnl_delta={pair.net_pnl_delta:.6g}")
        if reasons:
            events.append(
                (
                    pair.left.entry_time,
                    Divergence("matched_delta", pair.left, "; ".join(reasons)),
                )
            )
    if not events:
        return None
    events.sort(key=lambda item: item[0])
    return events[0][1]


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _stats_row(stats: dict[str, Any], key: str) -> str:
    value = stats.get(key)
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def render_markdown(report: dict[str, Any]) -> str:
    left = report["left"]
    right = report["right"]
    match = report["match"]
    lines = [
        f"## Trade parity: {left['label']} vs {right['label']}",
        "",
        f"Sources: `{left['source']}` (`{left['path']}`) vs "
        f"`{right['source']}` (`{right['path']}`). "
        f"Match tolerance: {match['tolerance_seconds']}s on entry time + direction.",
        "",
        "### Stats (shared `runner.trade_stats`)",
        "",
        f"| metric | {left['label']} | {right['label']} |",
        "|---|---|---|",
    ]
    lines.extend(
        f"| {key} | {_stats_row(left['stats'], key)} | {_stats_row(right['stats'], key)} |"
        for key in _STATS_TABLE_KEYS
    )

    lines += [
        "",
        "### Match summary",
        "",
        f"- matched pairs: {match['matched_count']}",
        f"- unmatched {left['label']}: {len(match['unmatched_left'])}",
        f"- unmatched {right['label']}: {len(match['unmatched_right'])}",
    ]

    divergence = match.get("first_divergence")
    lines += ["", "### First divergence", ""]
    if divergence is None:
        lines.append("None — every trade matched within tolerance.")
    else:
        trade = divergence["trade"]
        lines.append(
            f"**{divergence['kind']}** at {trade['entry_time']} "
            f"({trade['direction']} {trade['symbol']}, id={trade['trade_id']}): "
            f"{divergence['detail']}"
        )

    pairs = match["pairs"]
    cap = match.get("pairs_truncated", 0)
    lines += [
        "",
        f"### Matched pairs ({len(pairs)} shown"
        + (f", {cap} truncated — see JSON" if cap else "")
        + ")",
        "",
        "| # | entry (L / R) | dir | vol Δ | entry px Δ | exit px Δ | pnl Δ | net Δ |",
        "|---|---|---|---|---|---|---|---|",
    ]
    lines.extend(
        f"| {i} | {pair['left']['entry_time']} / {pair['right']['entry_time']} "
        f"| {pair['left']['direction']} | {_fmt(pair['quantity_delta'])} "
        f"| {_fmt(pair['entry_price_delta'], 6)} "
        f"| {_fmt(pair['exit_price_delta'], 6)} "
        f"| {_fmt(pair['pnl_delta'], 2)} | {_fmt(pair['net_pnl_delta'], 2)} |"
        for i, pair in enumerate(pairs, 1)
    )

    for side_key, side_label in (
        ("unmatched_left", left["label"]),
        ("unmatched_right", right["label"]),
    ):
        unmatched = match[side_key]
        lines += ["", f"### Unmatched {side_label} ({len(unmatched)})", ""]
        if not unmatched:
            lines.append("None.")
        else:
            lines += [
                "| entry_time | dir | symbol | entry_price | exit_price | pnl | id |",
                "|---|---|---|---|---|---|---|",
            ]
            for rec in unmatched:
                lines.append(
                    f"| {rec['entry_time']} | {rec['direction']} | {rec['symbol']} "
                    f"| {_fmt(rec['entry_price'], 6)} | {_fmt(rec['exit_price'], 6)} "
                    f"| {_fmt(rec['pnl'], 2)} | {rec['trade_id']} |"
                )
    lines.append("")
    return "\n".join(lines)


def compare(
    left: TradeSide,
    right: TradeSide,
    *,
    match_tolerance_seconds: float,
    price_tolerance: float,
    pnl_tolerance: float,
    initial_capital: float,
    venue: dict[str, Any],
    max_pairs: int,
) -> dict[str, Any]:
    left_records = _to_records(left.rows)
    right_records = _to_records(right.rows)

    matched, unmatched_left, unmatched_right = _match_trades(
        left_records, right_records, tolerance_seconds=match_tolerance_seconds
    )

    pair_dicts = [pair.to_dict() for pair in matched]
    truncated = 0
    shown_pairs = pair_dicts
    if len(pair_dicts) > max_pairs:
        # Keep both ends: the head shows the run start, the tail the run end.
        head = max_pairs // 2
        shown_pairs = pair_dicts[:head] + pair_dicts[-(max_pairs - head) :]
        truncated = len(pair_dicts) - len(shown_pairs)

    left_stats = compute_trade_list_stats(
        left.rows, initial_capital=initial_capital, **venue
    )
    right_stats = compute_trade_list_stats(
        right.rows, initial_capital=initial_capital, **venue
    )

    divergence = _first_divergence(
        matched,
        unmatched_left,
        unmatched_right,
        price_tolerance=price_tolerance,
        pnl_tolerance=pnl_tolerance,
    )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "left": {
            "label": left.label,
            "source": left.source,
            "path": left.path,
            "stats": left_stats,
        },
        "right": {
            "label": right.label,
            "source": right.source,
            "path": right.path,
            "stats": right_stats,
        },
        "match": {
            "tolerance_seconds": match_tolerance_seconds,
            "price_tolerance": price_tolerance,
            "pnl_tolerance": pnl_tolerance,
            "matched_count": len(matched),
            "pairs": shown_pairs,
            "pairs_truncated": truncated,
            # The Markdown caps the pair table; the JSON keeps every pair so
            # the "see JSON" hint in the report resolves to real data.
            **({"all_pairs": pair_dicts} if truncated else {}),
            "unmatched_left": [rec.summary() for rec in unmatched_left],
            "unmatched_right": [rec.summary() for rec in unmatched_right],
            "first_divergence": divergence.to_dict() if divergence else None,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--left", required=True, type=Path)
    parser.add_argument("--right", required=True, type=Path)
    parser.add_argument("--left-source", default="auto", choices=["auto", "parquet", "mt5_csv"])
    parser.add_argument("--right-source", default="auto", choices=["auto", "parquet", "mt5_csv"])
    parser.add_argument("--left-label", default="left")
    parser.add_argument("--right-label", default="right")
    parser.add_argument("--match-tolerance-seconds", type=float, default=60.0)
    parser.add_argument(
        "--price-tolerance",
        type=float,
        default=0.0,
        help="absolute entry/exit price delta still counted identical "
        "(default 0.0 = exact match; MT5-vs-platform fills will almost "
        "always exceed it — set a small epsilon to absorb fill noise)",
    )
    parser.add_argument(
        "--pnl-tolerance",
        type=float,
        default=0.0,
        help="absolute pnl/net_pnl delta still counted identical "
        "(default 0.0 = exact match; MT5-vs-platform fills will almost "
        "always exceed it — set a small epsilon to absorb fill noise)",
    )
    parser.add_argument("--initial-capital", type=float, default=100_000.0)
    parser.add_argument(
        "--symbol",
        default="",
        help="traded symbol for venue-calendar resolution (repeatable via comma list)",
    )
    parser.add_argument("--data-source", default=None)
    parser.add_argument("--asset-class", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--server-offset", default="", help="mt5_csv reader: +HH:MM server->UTC")
    parser.add_argument(
        "--contract-size",
        type=float,
        default=None,
        help="mt5_csv reader: override the exported contract_size column "
        "(explicit input; default uses SYMBOL_TRADE_CONTRACT_SIZE)",
    )
    parser.add_argument("--max-pairs", type=int, default=50)
    parser.add_argument("--markdown-out", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    venue = {
        "symbols": [s for s in args.symbol.split(",") if s] or None,
        "data_source": args.data_source,
        "asset_class": args.asset_class,
        "data_dir": args.data_dir,
    }
    report = compare(
        TradeSide(
            rows=read_side(
                args.left,
                args.left_source,
                server_offset=args.server_offset,
                contract_size=args.contract_size,
            ),
            label=args.left_label,
            source=args.left_source,
            path=str(args.left),
        ),
        TradeSide(
            rows=read_side(
                args.right,
                args.right_source,
                server_offset=args.server_offset,
                contract_size=args.contract_size,
            ),
            label=args.right_label,
            source=args.right_source,
            path=str(args.right),
        ),
        match_tolerance_seconds=args.match_tolerance_seconds,
        price_tolerance=args.price_tolerance,
        pnl_tolerance=args.pnl_tolerance,
        initial_capital=args.initial_capital,
        venue=venue,
        max_pairs=args.max_pairs,
    )

    markdown = render_markdown(report)
    if args.markdown_out:
        # Local CLI tool: output paths are explicit operator input.
        args.markdown_out.write_text(markdown, encoding="utf-8")  # NOSONAR
    if args.json_out:
        args.json_out.write_text(  # NOSONAR - local CLI tool
            json.dumps(report, indent=2, sort_keys=False) + "\n", encoding="utf-8"
        )

    match = report["match"]
    print(
        f"matched={match['matched_count']} "
        f"unmatched_{args.left_label}={len(match['unmatched_left'])} "
        f"unmatched_{args.right_label}={len(match['unmatched_right'])}"
    )
    div = match["first_divergence"]
    print(f"first_divergence: {div['kind']} {div['detail']}" if div else "first_divergence: none")
    if args.markdown_out is None and args.json_out is None:
        print(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
