"""#123: every engine/importer rejects an unknown per-entry direction instead of trading LONG."""

from __future__ import annotations

import math
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import shared.backtest_store
import viewer.http_helpers
import viewer.routers.backtests
from runner.engine import TradeEngine
from runner.engines.pynecore_adapter import _csv_trade_direction
from shared.backtest_store import _build_backtest_trades
from shared.models import (
    BacktestMeta,
    BacktestResult,
    backtest_duration_days,
    normalize_direction_value,
)
from tests.builders import make_backtest_config
from tests.helpers import with_zero_fees


def _engine(tmp_path) -> TradeEngine:
    cfg = make_backtest_config(
        **with_zero_fees(
            {
                "strategy_name": "probe",
                "symbols": ["P"],
                "timeframe": "1h",
                "start_date": "2024-01-01",
                "end_date": "2024-12-31",
                "initial_capital": 100_000,
                "risk_per_trade_pct": 0.01,
                "modeling_resolution": "main_timeframe",
                "data_dir": str(tmp_path),
                "parameters": {},
            }
        )
    )
    return TradeEngine(cfg, symbol="P")


@pytest.mark.parametrize("value", ["LONG", "long", 1, 1.0, np.int64(1)])
def test_shared_long(value) -> None:
    assert normalize_direction_value(value) == "LONG"


@pytest.mark.parametrize("value", ["SHORT", "short", -1, -1.0, np.int64(-1)])
def test_shared_short(value) -> None:
    assert normalize_direction_value(value) == "SHORT"


@pytest.mark.parametrize(
    "value",
    [math.nan, None, pd.NA, 0, "", "BUY", "SELL", "Long ", True, False, np.True_, np.False_],
)
def test_shared_raises_valueerror(value) -> None:
    with pytest.raises(ValueError, match="direction"):
        normalize_direction_value(value)


@pytest.mark.parametrize("value", ["SHORT", "short", -1])
def test_native_short(tmp_path, value) -> None:
    assert _engine(tmp_path)._resolve_direction(pd.Series({"direction": value})) == "SHORT"


@pytest.mark.parametrize("value", [math.nan, None, 0, "BUY", "sell", ""])
def test_native_unknown_raises(tmp_path, value) -> None:
    with pytest.raises(ValueError, match="direction"):
        _engine(tmp_path)._resolve_direction(pd.Series({"direction": value}))


def test_native_without_direction_column_is_long_only(tmp_path) -> None:
    assert _engine(tmp_path)._resolve_direction(pd.Series({"close": 1.0})) == "LONG"


def test_native_rejects_unknown_direction_values(tmp_path) -> None:
    for value in [math.nan, 0, "BUY"]:
        with pytest.raises(ValueError):
            _engine(tmp_path)._resolve_direction(pd.Series({"direction": value}))


def test_pynecore_csv_direction() -> None:
    assert _csv_trade_direction("entry long") == "LONG"
    assert _csv_trade_direction("entry short") == "SHORT"
    for bad in ["entry", "entry flat", "entry long short"]:
        with pytest.raises(ValueError, match="direction"):
            _csv_trade_direction(bad)


def test_stored_legacy_row_with_bad_direction_raises_valueerror() -> None:
    row = SimpleNamespace(
        trade_nr=1,
        symbol="AAPL",
        direction="long",
        entry_time="2024-01-01T00:00:00+00:00",
        entry_price=1.0,
        quantity=1.0,
        exits=[],
        pnl=0.0,
        position_size=None,
        risk_amount=None,
        risk_percent=None,
        exit_reason=None,
        pnl_pct=None,
        fees=None,
        net_pnl=None,
        r_multiple=None,
        mae=None,
        mfe=None,
        holding_bars=None,
        tags=[],
        meta={},
    )
    with pytest.raises(ValueError, match="direction"):
        _build_backtest_trades([(row,)])


def test_viewer_treats_contract_violating_stored_result_as_unavailable(monkeypatch) -> None:
    from shared.models import TradeContractError

    def boom(_id):
        raise TradeContractError("direction must be one of ('LONG', 'SHORT'), got 'long'")

    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", boom)
    assert viewer.routers.backtests._load_stored_result("legacy") is None


def test_viewer_does_not_hide_unrelated_value_errors(monkeypatch) -> None:
    """Only the Trade-contract error is treated as unavailable; others propagate."""

    def boom(_id):
        raise ValueError("corrupt stored metadata")

    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", boom)
    with pytest.raises(ValueError, match="corrupt stored metadata"):
        viewer.routers.backtests._load_stored_result("broken")
    with pytest.raises(ValueError, match="corrupt stored metadata"):
        viewer.http_helpers._load_result("broken")


def test_contract_violating_row_never_falls_back_to_json_rewrite(
    isolated_db, monkeypatch, tmp_path
) -> None:
    """A row that exists but breaks the contract must not trigger the JSON fallback,
    which would rewrite the stored rows during a read.

    Asserted on the stored row itself: the fallback would re-save the artifact
    over it, so a marker stat the artifact does not carry must survive the
    read. A spy on a module binding cannot see a caller that imported
    ``save_result_to_sqlite`` directly, which is how the old fallback was
    wired — the row content is the observable state.
    """
    from shared.models import TradeContractError

    stored = BacktestResult(
        meta=BacktestMeta(
            id="legacy",
            created_at="2026-01-01T00:00:00Z",
            engine="native",
            strategies=["legacy"],
        ),
        trades=[],
        stats={"marker_stat": 7.5},
    )
    shared.backtest_store.save_result_to_sqlite(stored)

    artifact = BacktestResult(
        meta=BacktestMeta(
            id="legacy",
            created_at="2026-01-01T00:00:00Z",
            engine="native",
            strategies=["legacy"],
        ),
        trades=[],
        stats={"marker_stat": 1.0},
    )
    artifact.save(tmp_path / "legacy.trades.json")
    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", tmp_path)

    def boom(_id):
        raise TradeContractError("direction must be one of ('LONG', 'SHORT'), got 'long'")

    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", boom)

    assert viewer.http_helpers._load_result("legacy") is None
    # The stored row survived untouched: a fallback re-save would have
    # overwritten the marker stat with the artifact's (1.0).
    stored_again = shared.backtest_store.load_backtest_result("legacy")
    assert stored_again is not None
    assert stored_again.stats["marker_stat"] == 7.5


def test_trade_direction_violation_is_a_trade_contract_error() -> None:
    from shared.models import Trade, TradeContractError

    with pytest.raises(TradeContractError):
        Trade(id=1, symbol="X", direction="long", entry_time="2024-01-01T00:00:00Z",
              entry_price=1.0, quantity=1.0, exits=[], pnl=0.0)


def test_backtest_duration_days_measures_span_and_never_goes_negative() -> None:
    """Whole days between the bounds; a malformed or inverted pair is 0.

    Sub-day job-spec bounds (#556) carry an ISO datetime and measure their
    real span; inverted bounds are a misconfiguration, not a negative
    duration, and both adapters stamp this value into ``BacktestMeta``.
    """
    assert backtest_duration_days("2024-01-01", "2024-01-31") == 30
    assert backtest_duration_days("2024-01-01T13:30:00Z", "2024-01-03T13:30:00Z") == 2
    assert backtest_duration_days("2024-01-31", "2024-01-01") == 0
    assert backtest_duration_days("not-a-date", "2024-01-31") == 0
