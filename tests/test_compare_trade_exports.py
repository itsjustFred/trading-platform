"""Tests for scripts/compare_trade_exports.py (#476).

Synthetic trade lists only — the matching edge cases the issue calls out:
same-minute entries, partial mismatch, and an empty side. The stats halves
are covered by tests/test_trade_stats.py; here they are pinned only for
presence and equality on identical inputs.
"""

from __future__ import annotations

import json

import pytest

from scripts.compare_trade_exports import (
    _match_trades,
    _to_records,
    compare,
    render_markdown,
)


def _row(
    trade_id: int,
    direction: str = "LONG",
    entry: str = "2026-01-05 10:00",
    exit_: str = "2026-01-05 12:00",
    entry_price: float = 100.0,
    exit_price: float = 101.0,
    quantity: float = 1.0,
    pnl: float = 100.0,
    net_pnl: float | None = 90.0,
    fees: float = 10.0,
) -> dict:
    return {
        "trade_id": trade_id,
        "symbol": "EURUSD",
        "direction": direction,
        "entry_time": entry,
        "entry_price": entry_price,
        "quantity": quantity,
        "exit_time": exit_,
        "exit_price": exit_price,
        "exit_count": 1,
        "pnl": pnl,
        "net_pnl": net_pnl,
        "fees": fees,
        "exit_reason": "signal",
        "holding_bars": 4,
    }


def _compare(left: list[dict], right: list[dict], **kwargs):
    defaults = dict(
        left_label="native",
        right_label="mt5",
        left_source="parquet",
        right_source="mt5_csv",
        left_path="l.parquet",
        right_path="r.csv",
        match_tolerance_seconds=60.0,
        price_tolerance=0.0,
        pnl_tolerance=0.0,
        initial_capital=100_000.0,
        venue={"symbols": ["EURUSD"]},
        max_pairs=50,
    )
    defaults.update(kwargs)
    return compare(left, right, **defaults)


def test_identical_lists_match_cleanly() -> None:
    rows = [_row(1), _row(2, entry="2026-01-06 09:30", exit_="2026-01-06 11:00",
                 pnl=-20.0, net_pnl=-30.0)]
    report = _compare(rows, list(rows))
    match = report["match"]
    assert match["matched_count"] == 2
    assert match["unmatched_left"] == []
    assert match["unmatched_right"] == []
    assert match["first_divergence"] is None
    pair = match["pairs"][0]
    assert pair["entry_time_delta_s"] == pytest.approx(0.0)
    assert pair["entry_price_delta"] == pytest.approx(0.0)
    assert pair["pnl_delta"] == pytest.approx(0.0)
    # Both sides' stats are computed by the same code -> identical dicts.
    assert report["left"]["stats"] == report["right"]["stats"]


def test_same_minute_entries_pair_by_id() -> None:
    """Two same-direction trades inside one minute on both sides must pair
    deterministically, not cross-match."""
    left = [
        _row(1, entry="2026-01-05 10:00", pnl=10.0, net_pnl=10.0, fees=0.0),
        _row(2, entry="2026-01-05 10:00", pnl=20.0, net_pnl=20.0, fees=0.0),
    ]
    right = [
        _row(7, entry="2026-01-05 10:00", pnl=10.0, net_pnl=10.0, fees=0.0),
        _row(8, entry="2026-01-05 10:00", pnl=20.0, net_pnl=20.0, fees=0.0),
    ]
    matched, unmatched_left, unmatched_right = _match_trades(
        _to_records(left), _to_records(right), tolerance_seconds=60.0
    )
    assert len(matched) == 2
    assert unmatched_left == [] and unmatched_right == []
    assert matched[0].left.trade_id == 1 and matched[0].right.trade_id == 7
    assert matched[1].left.trade_id == 2 and matched[1].right.trade_id == 8


def test_partial_mismatch_reports_both_sides() -> None:
    left = [_row(1), _row(2, entry="2026-01-06 09:00", exit_="2026-01-06 10:00"),
            _row(3, entry="2026-01-07 09:00", exit_="2026-01-07 10:00")]
    right = [_row(11, entry="2026-01-05 10:00"),
             _row(12, entry="2026-01-08 09:00", exit_="2026-01-08 10:00")]
    report = _compare(left, right)
    match = report["match"]
    assert match["matched_count"] == 1
    assert [t["trade_id"] for t in match["unmatched_left"]] == [2, 3]
    assert [t["trade_id"] for t in match["unmatched_right"]] == [12]
    # Earliest divergence: left trade 2 at 2026-01-06 (unmatched_left).
    div = match["first_divergence"]
    assert div["kind"] == "unmatched_left"
    assert div["trade"]["trade_id"] == 2


def test_empty_side() -> None:
    rows = [_row(1), _row(2, entry="2026-01-06 09:00", exit_="2026-01-06 10:00")]
    report = _compare(rows, [])
    match = report["match"]
    assert match["matched_count"] == 0
    assert len(match["unmatched_left"]) == 2
    assert match["unmatched_right"] == []
    assert match["first_divergence"]["kind"] == "unmatched_left"
    # The empty side still gets a stats dict (empty stats, not a crash).
    assert report["right"]["stats"]["total_trades"] == 0


def test_direction_must_match() -> None:
    left = [_row(1, direction="LONG", entry="2026-01-05 10:00")]
    right = [_row(2, direction="SHORT", entry="2026-01-05 10:00")]
    matched, unmatched_left, unmatched_right = _match_trades(
        _to_records(left), _to_records(right), tolerance_seconds=60.0
    )
    assert matched == []
    assert len(unmatched_left) == 1 and len(unmatched_right) == 1


def test_entry_outside_tolerance_is_unmatched() -> None:
    left = [_row(1, entry="2026-01-05 10:00")]
    right = [_row(2, entry="2026-01-05 10:05")]
    matched, unmatched_left, unmatched_right = _match_trades(
        _to_records(left), _to_records(right), tolerance_seconds=60.0
    )
    assert matched == []
    assert len(unmatched_left) == 1 and len(unmatched_right) == 1


def test_price_delta_flags_matched_divergence() -> None:
    left = [_row(1, entry_price=100.0, exit_price=101.0)]
    right = [_row(2, entry_price=100.5, exit_price=101.0)]
    report = _compare(left, right)
    match = report["match"]
    assert match["matched_count"] == 1
    div = match["first_divergence"]
    assert div["kind"] == "matched_delta"
    assert "entry_price_delta" in div["detail"]
    pair = match["pairs"][0]
    assert pair["entry_price_delta"] == pytest.approx(-0.5)


def test_pnl_tolerance_can_absorb_small_deltas() -> None:
    left = [_row(1, pnl=100.0, net_pnl=90.0)]
    right = [_row(2, pnl=100.004, net_pnl=90.004)]
    report = _compare(left, right, pnl_tolerance=0.01)
    assert report["match"]["first_divergence"] is None


def test_markdown_and_json_render() -> None:
    left = [_row(1), _row(2, entry="2026-01-06 09:00", exit_="2026-01-06 10:00")]
    right = [_row(11)]
    report = _compare(left, right)
    markdown = render_markdown(report)
    assert "Trade parity: native vs mt5" in markdown
    assert "### Stats" in markdown
    assert "### First divergence" in markdown
    assert "unmatched_left" in markdown
    # JSON-serialisable as emitted.
    json.dumps(report)
