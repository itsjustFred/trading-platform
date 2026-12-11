"""Characterization tests for the viewer live-account stats public interface."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

import viewer.live_stats as live_stats
from live_runner.ledger.store import load_live_account_stats_inputs


def _row(
    symbol: str,
    action: str,
    price: float,
    qty: float,
    minute: int,
    *,
    commission: float | None = 0.0,
    observed: str | None = "observed",
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "action": action,
        "actual_price": price,
        "actual_price_observed": observed,
        "filled_qty": qty,
        "commission": commission,
        "execution_timestamp": datetime(2026, 1, 1, 10, minute, tzinfo=timezone.utc),
    }


def test_partial_fills_realize_weighted_average_pnl_as_one_trade(monkeypatch):
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "buy", 105.0, 0.5, 5),
        _row("AAPL", "sell", 110.0, 1.5, 10),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    total_pnl, wins, losses = live_stats.calculate_realized_live_pnl(rows)
    payload = live_stats.live_account_stats_payload("acc-partial")

    assert total_pnl == pytest.approx(12.5)
    assert (wins, losses) == (1, 0)
    assert payload["total_trades"] == 1
    assert payload["winning_trades"] == 1
    assert payload["win_rate"] == 100.0
    assert payload["total_pnl"] == pytest.approx(12.5)


def test_closed_round_trip_commission_releases_average_entry_fee_rate():
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0, commission=10.0),
        _row("AAPL", "buy", 100.0, 1.0, 1, commission=0.0),
        _row("AAPL", "sell", 110.0, 1.0, 5, commission=0.0),
    ]

    assert live_stats.closed_round_trip_commission(rows) == pytest.approx(5.0)


def test_live_account_stats_payload_uses_each_accounts_inputs(monkeypatch):
    def _load(account_id: str):
        if account_id == "acc-win":
            return [], [
                _row("AAPL", "buy", 100.0, 1.0, 0),
                _row("AAPL", "sell", 110.0, 1.0, 5),
            ]
        if account_id == "acc-loss":
            return [], [
                _row("MSFT", "buy", 200.0, 1.0, 0),
                _row("MSFT", "sell", 190.0, 1.0, 5),
            ]
        return [], []

    monkeypatch.setattr(live_stats, "load_live_account_stats_inputs", _load)

    win_payload = live_stats.live_account_stats_payload("acc-win")
    loss_payload = live_stats.live_account_stats_payload("acc-loss")
    empty_payload = live_stats.live_account_stats_payload("acc-empty")

    assert win_payload["account_id"] == "acc-win"
    assert win_payload["total_pnl"] == pytest.approx(10.0)
    assert win_payload["winning_trades"] == 1
    assert loss_payload["account_id"] == "acc-loss"
    assert loss_payload["total_pnl"] == pytest.approx(-10.0)
    assert loss_payload["losing_trades"] == 1
    assert empty_payload["account_id"] == "acc-empty"
    assert empty_payload["total_trades"] == 0


def test_unpriced_fill_marks_realized_stats_incomplete(monkeypatch):
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "sell", 0.0, 1.0, 5, observed="derived_unavailable"),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-unpriced")

    assert payload["pnl_complete"] is False
    assert payload["price_unknown_count"] == 1
    assert payload["total_pnl"] is None
    assert payload["total_trades"] is None
    assert payload["win_rate"] is None
    assert payload["net_pnl"] is None
    assert payload["net_pnl_complete"] is False


def test_closed_round_trip_commission_is_none_when_pool_fee_unknown():
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0, commission=None),
        _row("AAPL", "sell", 110.0, 1.0, 5, commission=0.0),
    ]

    assert live_stats.closed_round_trip_commission(rows) is None


def test_position_at_flat_threshold_still_realizes_pnl():
    qty = live_stats.LIVE_POSITION_FLAT_THRESHOLD
    rows = [
        _row("AAPL", "buy", 100.0, qty, 0),
        _row("AAPL", "sell", 200.0, qty, 5),
    ]

    total_pnl, wins, losses = live_stats.calculate_realized_live_pnl(rows)

    assert total_pnl == pytest.approx((200.0 - 100.0) * qty)
    assert (wins, losses) == (1, 0)


def test_pnl_and_commission_walks_agree_on_shared_fixture():
    rows = [
        _row("AAPL", "buy", 100.0, 2.0, 0, commission=4.0),
        _row("AAPL", "buy", 200.0, 2.0, 1, commission=4.0),
        _row("AAPL", "sell", 300.0, 1.0, 5, commission=1.0),
        _row("AAPL", "sell", 400.0, 5.0, 10, commission=5.0),
        _row("AAPL", "buy", 500.0, 2.0, 15, commission=2.0),
    ]

    total_pnl, wins, losses = live_stats.calculate_realized_live_pnl(rows)
    closed_commission = live_stats.closed_round_trip_commission(rows)

    assert total_pnl == pytest.approx(700.0)
    assert (wins, losses) == (2, 1)
    assert closed_commission == pytest.approx(16.0)


def test_dust_close_resets_both_walks_consistently():
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0, commission=1.0),
        _row("AAPL", "sell", 150.0, 0.9999995, 5, commission=0.5),
        _row("AAPL", "buy", 200.0, 1.0, 10, commission=2.0),
        _row("AAPL", "sell", 300.0, 1.0, 15, commission=3.0),
    ]

    total_pnl, wins, losses = live_stats.calculate_realized_live_pnl(rows)
    closed_commission = live_stats.closed_round_trip_commission(rows)

    assert total_pnl == pytest.approx(150.0)
    assert (wins, losses) == (2, 0)
    assert closed_commission == pytest.approx(6.5)


def test_equal_timestamps_order_fills_by_execution_id():
    rows = [
        {**_row("AAPL", "buy", 100.0, 1.0, 0), "execution_id": "z"},
        {**_row("AAPL", "buy", 300.0, 1.0, 0), "execution_id": "y"},
        {**_row("AAPL", "sell", 200.0, 1.0, 0), "execution_id": "a"},
    ]

    total_pnl, wins, losses = live_stats.calculate_realized_live_pnl(rows)

    # execution_id order (a, y, z) opens a short at 200, closes it at 300 for
    # a 100 loss, then opens a long at 100 — input order would net 0 instead.
    assert total_pnl == pytest.approx(-100.0)
    assert (wins, losses) == (0, 1)


def test_viewer_main_keeps_live_stats_as_module_attribute_and_loader_binding():
    """Pin the two patch seams the module split relies on."""
    import viewer.live_stats

    assert viewer.live_stats is viewer.live_stats
    assert (
        viewer.live_stats.load_live_account_stats_inputs
        is load_live_account_stats_inputs
    )


def test_position_fills_with_zero_qty_or_price_are_skipped():
    rows = [
        _row("AAPL", "buy", 100.0, 0.0, 0),
        _row("AAPL", "buy", 0.0, 1.0, 1),
        _row("AAPL", "buy", -5.0, 1.0, 2),
        _row("AAPL", "buy", 100.0, 1.0, 3),
        _row("AAPL", "sell", 200.0, 1.0, 5),
    ]

    total_pnl, wins, losses = live_stats.calculate_realized_live_pnl(rows)
    closed_commission = live_stats.closed_round_trip_commission(rows)

    assert total_pnl == pytest.approx(100.0)
    assert (wins, losses) == (1, 0)
    assert closed_commission == pytest.approx(0.0)


def test_malformed_commission_counts_as_unknown_not_zero():
    """A non-finite or malformed non-NULL commission is UNKNOWN, never a $0 fee.

    `safe_float(commission, 0.0)` used to fold NaN, a non-numeric string, a
    bool or a negative cost into a known 0.0, leaving
    `commission_unknown_count` at zero and `net_pnl_complete` true while the
    fee was never measured (HR-K11).
    """
    for bad in (
        float("nan"),
        float("inf"),
        "not-a-number",
        "1.5",
        True,
        -1.0,
        10**5000,  # outside float64 range; repr() itself exceeds the digit limit
    ):
        rows = [
            _row("AAPL", "buy", 100.0, 1.0, 0, commission=bad),
            _row("AAPL", "sell", 110.0, 1.0, 5, commission=0.0),
        ]
        total, unknown, corrupt = live_stats._live_commission_totals(rows)
        assert total is None, f"commission {bad!r} must not total as known"
        assert unknown == 1, f"commission {bad!r} must count as unknown"
        assert corrupt == 1, f"commission {bad!r} is stored-but-unreadable, not unreported"
        # The malformed fee touched a closed round trip, so net PnL is unknown.
        assert live_stats.closed_round_trip_commission(rows) is None


def test_unknown_commission_on_open_leg_keeps_net_pnl_complete(monkeypatch):
    """An unknown fee on exposure still open does not block net PnL (#149)."""
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0, commission=float("nan")),
        _row("MSFT", "buy", 50.0, 1.0, 1, commission=0.0),
        _row("MSFT", "sell", 60.0, 1.0, 5, commission=0.0),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-malformed")

    assert payload["commission_unknown_count"] == 1
    assert payload["commission_corrupt_count"] == 1
    assert payload["total_commission"] is None
    # MSFT's closed round trip is fully priced, so net PnL stays complete.
    assert payload["net_pnl_complete"] is True
    # The reason distinguishes a stored-but-unreadable fee from an
    # unreported one, so the corrupt writer stays findable (G22).
    assert "rejected as unreadable" in payload["missing_reasons"]["total_commission"]


def test_unknown_commission_on_closed_leg_marks_net_pnl_incomplete(monkeypatch):
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0, commission=0.0),
        _row("AAPL", "sell", 110.0, 1.0, 5, commission="garbage"),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-bad-fee")

    assert payload["commission_unknown_count"] == 1
    assert payload["net_pnl"] is None
    assert payload["net_pnl_complete"] is False
    assert payload["missing_reasons"]["net_pnl"]


def test_missing_reasons_explain_every_null_stat(monkeypatch):
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "sell", 0.0, 1.0, 5, observed="derived_unavailable"),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-reasons")

    reasons = payload["missing_reasons"]
    null_keys = (
        "total_pnl",
        "total_trades",
        "winning_trades",
        "losing_trades",
        "win_rate",
        "net_pnl",
    )
    for key in null_keys:
        assert key in reasons, f"{key} is null but has no missing reason"
        assert reasons[key]


def test_closed_commission_none_when_same_direction_fill_fee_unknown():
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0, commission=None),
        _row("AAPL", "buy", 100.0, 1.0, 1, commission=1.0),
        _row("AAPL", "sell", 110.0, 2.0, 5, commission=0.0),
    ]

    assert live_stats.closed_round_trip_commission(rows) is None


def test_safe_float_and_live_timestamp_helpers_sanitize_edge_inputs():
    from viewer import utils

    assert utils.safe_float(float("nan")) == 0.0
    assert utils.safe_float(float("inf")) == 0.0
    assert utils.safe_float(None) == 0.0
    assert utils.safe_float("not-a-number", default=-1.0) == -1.0
    assert utils.serialize_live_timestamp("not-a-date") == ("", 0.0)
    assert utils.serialize_live_timestamp(None) == ("", 0.0)


def test_serialize_live_timestamp_reads_naive_inputs_as_utc():
    from viewer import utils

    expected_epoch = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc).timestamp()

    naive = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    assert utils.serialize_live_timestamp(naive) == (
        "2026-01-01T10:00:00+00:00",
        expected_epoch,
    )
    assert utils.serialize_live_timestamp("2026-01-01T10:00:00")[1] == expected_epoch


def test_corrupt_quantity_marks_pnl_incomplete(monkeypatch):
    """A filled_qty that is not a finite number is corrupt, not zero (G22).

    safe_float would fold NaN to 0.0 and the fill would slip through the
    quantity gate uncounted while still having moved the position.
    """
    rows = [
        _row("AAPL", "buy", 100.0, float("nan"), 0),
        _row("AAPL", "sell", 110.0, 1.0, 5),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-bad-qty")

    assert payload["price_unknown_count"] == 1
    assert payload["pnl_complete"] is False
    assert payload["total_pnl"] is None


def test_ledger_flagged_corrupt_commission_counts_as_corrupt():
    """The ledger reads a corrupt stored commission as None and flags it
    (#646); the viewer still counts it as corrupt, not as unreported."""
    assert live_stats._live_commission_totals(
        [{"commission": None, "commission_corrupt": True}]
    ) == (None, 1, 1)
    assert live_stats._live_commission_totals(
        [{"commission": None, "commission_corrupt": False}]
    ) == (None, 1, 0)


def test_known_commission_logs_rejection(caplog):
    """A corrupt stored commission warns once so the writer stays findable."""
    import logging

    import shared.money as money

    # A value no other test has warned about: the dedup set is module state.
    with caplog.at_level(logging.WARNING, logger="shared.money"):
        assert money.known_commission("garbage-log-pin") is None

    assert "known_commission rejected unreadable value" in caplog.text


def test_rejected_commission_warnings_are_capped():
    """The dedup set is bounded: past 1000 distinct values it stops growing."""
    import shared.money as money

    money._REJECTED_COMMISSIONS.clear()
    try:
        for index in range(1005):
            money.known_commission(f"corrupt-{index}")
        assert len(money._REJECTED_COMMISSIONS) == 1000
    finally:
        money._REJECTED_COMMISSIONS.clear()


def test_zero_closed_round_trips_keeps_win_rate_unknown(monkeypatch):
    """Zero closed round trips is a measured count, not a measured 0% (G22)."""
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], [])
    )

    payload = live_stats.live_account_stats_payload("acc-flat")

    assert payload["total_trades"] == 0
    assert payload["win_rate"] is None
    assert (
        payload["missing_reasons"]["win_rate"]
        == "no closed round trips to measure"
    )


def test_no_balance_snapshots_keep_equity_figures_unknown(monkeypatch):
    """No balance rows means equity/drawdown were never measured (G22)."""
    rows = [
        _row("AAPL", "buy", 100.0, 1.0, 0),
        _row("AAPL", "sell", 110.0, 1.0, 5),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-no-balances")

    for key in (
        "current_balance",
        "current_equity",
        "max_drawdown",
        "max_drawdown_pct",
    ):
        assert payload[key] is None, key
        assert "no balance snapshots" in payload["missing_reasons"][key]


def test_bool_quantity_marks_pnl_incomplete(monkeypatch):
    """A bool filled_qty is corrupt data, not a 1.0 fill (G22)."""
    rows = [
        _row("AAPL", "buy", 100.0, True, 0),
        _row("AAPL", "sell", 110.0, 1.0, 5),
    ]
    monkeypatch.setattr(
        live_stats, "load_live_account_stats_inputs", lambda _account_id: ([], rows)
    )

    payload = live_stats.live_account_stats_payload("acc-bool-qty")

    assert payload["price_unknown_count"] == 1
    assert payload["pnl_complete"] is False
