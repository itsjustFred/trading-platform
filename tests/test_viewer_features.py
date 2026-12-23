"""Focused tests for newer viewer data-management features."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from starlette.middleware.gzip import GZipMiddleware
from starlette.websockets import WebSocketDisconnect

import shared.backtest_store as _backtest_store
import shared.tasks_store as _tasks_store
import viewer.core
import viewer.http_helpers
import viewer.routers.backtests
import viewer.routers.data
import viewer.routers.optimizations
import viewer.routers.portfolios
import viewer.routers.services
from runner.job import JobSpec
from shared import ohlcv_store
from shared.models import (
    BacktestMeta,
    BacktestResult,
    EquityPoint,
    IndicatorSeries,
    Trade,
    TradeExit,
)
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame

sys.path.insert(0, str(Path(__file__).parent.parent))


def _wait_for_viewer_task(viewer_app_module, task_id: str, *, timeout: float = 5.0):
    """Join the task's worker thread instead of polling ``DATA_TASKS``."""
    task = viewer.http_helpers.DATA_TASKS[task_id]
    thread = task.get("thread")
    assert isinstance(thread, threading.Thread), f"task {task_id} has no worker thread"
    thread.join(timeout=timeout)
    assert not thread.is_alive(), f"task {task_id} worker did not finish"
    return viewer.http_helpers.DATA_TASKS[task_id]


def _tiny_replay_ohlcv_df() -> pd.DataFrame:
    """Three-bar 1h frame shared by the stubbed signal-replay tests."""
    return pd.DataFrame(
        {
            "timestamp": [
                "2024-01-01T12:00:00+00:00",
                "2024-01-01T13:00:00+00:00",
                "2024-01-01T14:00:00+00:00",
            ],
            "open": [100.0, 101.0, 102.0],
            "high": [101.0, 102.0, 103.0],
            "low": [99.0, 100.0, 101.0],
            "close": [100.5, 101.5, 102.5],
            "volume": [1000, 1100, 1200],
        }
    )


def _write_store_ohlcv(
    data_dir: Path,
    source: str,
    symbol: str,
    timeframe: str,
    frame: pd.DataFrame,
    *,
    asset_class: str = "equity",
    segment: str = "",
) -> Path:
    """Write a fixture dataset in the manifest store layout (#471)."""
    return ohlcv_store.write_frame(
        data_dir,
        source,
        symbol,
        timeframe,
        frame,
        asset_class=asset_class,
        segment=segment,
    )


def _completed_signal_replay_result(result_id: str, source: str) -> BacktestResult:
    """Minimal completed replay result shared by the stubbed-adapter tests."""
    return BacktestResult(
        meta=BacktestMeta(
            id=result_id,
            created_at="2026-03-12T12:00:00Z",
            engine="signal-replay",
            strategies=["Signal Replay"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-02",
            data={"symbols": ["AAPL"], "timeframes": ["1h"], "source": source},
            initial_capital=100000.0,
            tags=["signal-replay"],
            notes="Signal Replay",
        ),
        trades=[],
        equity_curve=[],
    )


class _ImmediateExitProc:
    """Popen double whose child 'exits' immediately so the fill-bar watchdog
    thread terminates instead of blocking pytest shutdown."""

    def __init__(self, lines: list[str]):
        self.stdout = iter(lines)
        self.pid = 4242
        self._killed = False

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        self._killed = True


def test_get_dukascopy_genesis(viewer_client, tmp_path):
    (tmp_path / "dukascopy_genesis.json").write_text(json.dumps({
        "EURUSD": {
            "d1": "1999-01-01",
            "h4": "2003-05-04",
            "s1": "2003-05-04",
            "tick": "2003-05-04",
        },
        "XAUUSD": {
            "d1": "1999-01-01",
            "h4": "2003-05-04",
            "s1": "2003-05-04",
            "tick": "2003-05-04",
        },
    }))

    resp = viewer_client.get("/api/data/dukascopy/genesis?symbols=EURUSD,XAUUSD,GBPUSD&timeframes=d1,sec,4h")

    assert resp.status_code == 200
    data = resp.json()
    assert data["source"] == "dukascopy"
    # The registry's ``start_tick`` floor bounds every timeframe the
    # pipeline can serve, so claims earlier than it clamp up and symbols
    # missing from the file resolve from the registry (#489).
    assert data["coverage"] == {
        "EURUSD": {
            "d1": {"available": True, "start": "2003-05-04"},
            "s1": {"available": True, "start": "2003-05-04"},
            "h4": {"available": True, "start": "2003-05-04"},
        },
        "XAUUSD": {
            "d1": {"available": True, "start": "2003-05-05"},
            "s1": {"available": True, "start": "2003-05-05"},
            "h4": {"available": True, "start": "2003-05-05"},
        },
        "GBPUSD": {
            "d1": {"available": True, "start": "2003-05-04"},
            "s1": {"available": True, "start": "2003-05-04"},
            "h4": {"available": True, "start": "2003-05-04"},
        },
    }


def test_grid_endpoint_counts_a_reused_cell_as_ok(viewer_client, monkeypatch, tmp_path):
    """A resumed matrix showed its reused cells as neither ok nor failed (#872)."""
    rows = [
        {"strategy": "s", "symbol": symbol, "timeframe": "1h", "status": status}
        for symbol, status in (("A", "ok"), ("B", "skipped_existing"), ("C", "failed"), ("D", ["ok"]))
    ]
    overview_path = tmp_path / "matrix-grid-overview.json"
    overview_path.write_text(json.dumps({"rows": rows}), encoding="utf-8")
    monkeypatch.setattr(viewer.routers.backtests, "MATRIX_GRID_OVERVIEW_PATH", overview_path)

    resp = viewer_client.get("/api/grid/all")

    assert resp.status_code == 200
    counts = resp.json()["counts"]
    assert (counts["rows"], counts["ok_rows"], counts["failed_rows"]) == (4, 2, 1)


def test_grid_strategy_endpoint_returns_rows_and_trade_samples(
    viewer_client,
    monkeypatch,
    tmp_path,
):

    overview_path = tmp_path / "matrix-grid-overview.json"
    overview_path.write_text(
        json.dumps(
            {
                "generated_at": "2026-06-23T00:00:00Z",
                "source": "test",
                "counts": {
                    "strategies_done": 1,
                    "strategies_blocked": 0,
                    "rows": 1,
                    "ok_rows": 1,
                    "failed_rows": 0,
                    "symbols": ["SPY"],
                },
                "strategy_summaries": [{"strategy": "example_sma", "ok": 1, "requested": 1}],
                "blocked_strategies": [],
                "rows": [
                    {
                        "strategy": "example_sma",
                        "status": "ok",
                        "symbol": "SPY",
                        "timeframe": "1d",
                        "run_id": "grid_example_sma_spy_1d",
                        "backtest_id": "bt_grid_spy_1d",
                        "total_trades": 1,
                        "sharpe": 1.25,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(viewer.routers.backtests, "MATRIX_GRID_OVERVIEW_PATH", overview_path)

    result = BacktestResult(
        meta=BacktestMeta(
            id="bt_grid_spy_1d",
            created_at="2026-06-23T00:00:00+00:00",
            engine="native",
            strategies=["example_sma"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-05",
            data={"symbols": ["SPY"], "timeframes": ["1d"]},
        ),
        trades=[
            Trade(
                id=1,
                symbol="SPY",
                direction="LONG",
                entry_time="2024-01-02T00:00:00+00:00",
                entry_price=100.0,
                quantity=2.0,
                exits=[
                    TradeExit(
                        time="2024-01-03T00:00:00+00:00",
                        price=105.0,
                        quantity=2.0,
                        pnl=10.0,
                    )
                ],
                pnl=10.0,
            )
        ],
        equity_curve=[],
        stats={},
    )
    monkeypatch.setattr(viewer.http_helpers, "load_backtest_result", lambda backtest_id: result if backtest_id == "bt_grid_spy_1d" else None)

    resp = viewer_client.get("/api/grid/example_sma?trades_limit=2")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["selected_strategy"] == "example_sma"
    assert payload["counts"]["rows"] == 1
    row = payload["rows"][0]
    assert row["backtest_id"] == "bt_grid_spy_1d"
    assert row["backtest_url"] == "/backtests/bt_grid_spy_1d"
    assert row["trades_url"] == "/api/backtest/bt_grid_spy_1d/trades"
    assert row["trade_sample_count"] == 1
    assert row["trades"][0]["symbol"] == "SPY"


def test_grid_strategy_endpoint_returns_404_for_unknown_strategy(
    viewer_client,
    monkeypatch,
    tmp_path,
):

    overview_path = tmp_path / "matrix-grid-overview.json"
    overview_path.write_text(
        json.dumps(
            {
                "generated_at": "2026-06-23T00:00:00Z",
                "source": "test",
                "counts": {"rows": 0, "ok_rows": 0, "failed_rows": 0, "symbols": []},
                "strategy_summaries": [],
                "blocked_strategies": [],
                "rows": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(viewer.routers.backtests, "MATRIX_GRID_OVERVIEW_PATH", overview_path)

    resp = viewer_client.get("/api/grid/missing_strategy")

    assert resp.status_code == 404


def test_get_dukascopy_genesis_returns_missing_timeframes_as_unavailable(
    viewer_client,
    tmp_path,
):
    (tmp_path / "dukascopy_genesis.json").write_text(json.dumps({
        "EURUSD": {
            "d1": "1999-01-01",
            "tick": "2003-05-04",
        },
    }))

    resp = viewer_client.get("/api/data/dukascopy/genesis?symbols=EURUSD&timeframes=tick,4h,m1")
    assert resp.status_code == 200

    coverage = resp.json()["coverage"]["EURUSD"]
    assert coverage["tick"] == {"available": True, "start": "2003-05-04"}
    # h4/m1 are not in the runtime genesis file, but the instrument
    # registry knows the feed floor, so coverage resolves from it (#489).
    assert coverage["h4"] == {"available": True, "start": "2003-05-04"}
    assert coverage["m1"] == {"available": True, "start": "2003-05-04"}


def test_get_dukascopy_genesis_uses_full_instrument_registry(
    viewer_client, tmp_path
):
    """Instruments absent from the genesis file still report coverage from
    the registry's ``start_tick`` floor: the feed serves ~1600 instruments,
    so "Not found" must mean unserved, not merely unlisted (#489)."""
    (tmp_path / "dukascopy_genesis.json").write_text(json.dumps({
        "EURUSD": {"m1": "2003-05-04"},
    }))

    resp = viewer_client.get(
        "/api/data/dukascopy/genesis"
        "?symbols=EURGBP,BTCUSD,NOTASERVEDSYM&timeframes=m1,mn1,w1"
    )
    assert resp.status_code == 200
    coverage = resp.json()["coverage"]

    # EURGBP feed inception is 2003-08-03; BTCUSD's is 2017-05-07 — both
    # come from the registry, not the three-symbol genesis file.
    for timeframe in ("m1", "mn1", "w1"):
        assert coverage["EURGBP"][timeframe] == {
            "available": True,
            "start": "2003-08-03",
        }
        assert coverage["BTCUSD"][timeframe] == {
            "available": True,
            "start": "2017-05-07",
        }
    # A spelling the registry does not serve stays honestly unavailable.
    assert coverage["NOTASERVEDSYM"]["m1"] == {
        "available": False,
        "start": None,
    }


def test_data_check_endpoint_reports_availability_from_catalog(viewer_client, monkeypatch):

    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_catalog_ohlcv_entries",
        lambda: [
            {
                "symbol": "AAPL",
                "timeframe": "1d",
                "start": "2024-01-01",
                "end": "2024-12-31",
                "path": "/tmp/aapl.parquet",
                "source": "test",
                "size_bytes": 1,
            }
        ],
    )

    ok_resp = viewer_client.get(
        "/api/data/check?symbol=AAPL&timeframe=1d&start=2024-03-01&end=2024-06-01"
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"available": True, "missing_range": None}

    missing_resp = viewer_client.get(
        "/api/data/check?symbol=AAPL&timeframe=1d&start=2023-12-01&end=2024-02-01"
    )
    assert missing_resp.status_code == 200
    missing_payload = missing_resp.json()
    assert missing_payload["available"] is False
    assert missing_payload["missing_range"] == {"start": "2023-12-01", "end": "2024-01-01"}

    bad_resp = viewer_client.get("/api/data/check?timeframe=1d")
    assert bad_resp.status_code == 400
    assert bad_resp.json()["detail"] == "symbol is required"


def test_backtest_boundary_gap_tolerance_allows_small_leading_gap():

    allowed, reason = viewer.http_helpers._allow_small_backtest_boundary_gap(
        requested_start="2008-01-01",
        requested_end="2008-01-02",
        available_start="2008-01-02",
        available_end="2008-01-03",
    )

    assert allowed is True
    assert reason == "leading gap of 1 day(s)"


def test_backtest_boundary_gap_tolerance_rejects_large_gap():

    allowed, reason = viewer.http_helpers._allow_small_backtest_boundary_gap(
        requested_start="2008-01-01",
        requested_end="2008-01-02",
        available_start="2008-02-01",
        available_end="2008-02-10",
    )

    assert allowed is False
    assert reason is None


def test_viewer_app_enables_gzip_middleware(viewer_client):
    import viewer.main as viewer_app_module

    assert any(
        middleware.cls is GZipMiddleware and middleware.kwargs.get("minimum_size") == 500
        for middleware in viewer_app_module.app.user_middleware
    )


def test_static_spa_middleware_returns_404_for_missing_js_asset(viewer_client):
    resp = viewer_client.get("/assets/missing-liveviewer-chunk.js")
    assert resp.status_code == 404


def test_static_spa_middleware_reports_missing_frontend_build(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "STATIC_DIR", tmp_path)
    resp = viewer_client.get("/strategies")
    assert resp.status_code == 503
    assert "frontend not built" in resp.text.lower()


def test_get_dukascopy_genesis_unparseable_claim_falls_back_to_registry_floor(
    viewer_client, tmp_path
):
    """A genesis claim that is not a date cannot be ordered against the
    registry floor; keeping it would report garbage as the coverage start.
    The registry ``start_tick`` is the honest answer instead (#489
    pre-mortem)."""
    (tmp_path / "dukascopy_genesis.json").write_text(json.dumps({
        "EURUSD": {"m1": "unknown"},
    }))

    resp = viewer_client.get(
        "/api/data/dukascopy/genesis?symbols=EURUSD&timeframes=m1"
    )
    assert resp.status_code == 200
    assert resp.json()["coverage"]["EURUSD"]["m1"] == {
        "available": True,
        "start": "2003-05-04",
    }


def test_data_download_rejects_dates_before_genesis(viewer_client, tmp_path):
    (tmp_path / "dukascopy_genesis.json").write_text(json.dumps({
        "EURUSD": {
            "d1": "1999-01-01",
            "m1": "2005-01-01",
        },
        "XAUUSD": {
            "d1": "1999-01-01",
            "m1": "2005-01-01",
        },
    }))

    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD,XAUUSD",
            "timeframes": "d1,m1",
            "start": "2000-01-01",
            "end": "2000-01-02",
            "price_type": "bid",
        },
    )

    assert resp.status_code == 400
    payload = resp.json()
    message = payload.get("error") or payload.get("detail", "")
    assert "precedes Dukascopy genesis" in message
    assert "EURUSD/m1 >= 2005-01-01" in message
    assert "XAUUSD/m1 >= 2005-01-01" in message


def test_data_download_rejects_dates_before_genesis_for_alias(viewer_client, tmp_path):
    """Legacy spellings resolve to canonical names before the genesis lookup;
    without that the start-date guard is skipped (#488)."""
    # The file may still carry the legacy spelling; the index normalizes it
    # to the canonical name the pipeline publishes.
    (tmp_path / "dukascopy_genesis.json").write_text(json.dumps({
        "US100": {
            "m1": "2015-01-01",
        },
    }))

    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "US100",
            "timeframes": "m1",
            "start": "2010-01-01",
            "end": "2010-01-02",
        },
    )

    assert resp.status_code == 400
    message = resp.json().get("error") or resp.json().get("detail", "")
    assert "precedes Dukascopy genesis" in message


def test_data_download_genesis_guard_uses_utc_day_for_aware_datetimes(
    viewer_client, tmp_path
):
    """An offset-bearing start must be compared on its UTC day, matching
    ``pipeline._parse_date`` — otherwise the genesis guard and the fetch
    window disagree by a day (#488)."""
    (tmp_path / "dukascopy_genesis.json").write_text(json.dumps({
        "EURUSD": {"m1": "2005-01-01"},
    }))

    # 2005-01-01T00:30+02:00 is 2004-12-31 22:30 UTC — before genesis.
    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD",
            "timeframes": "m1",
            "start": "2005-01-01T00:30:00+02:00",
            "end": "2005-01-02",
        },
    )

    assert resp.status_code == 400
    message = resp.json().get("error") or resp.json().get("detail", "")
    assert "precedes Dukascopy genesis" in message


def test_trade_detail_includes_meta(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()

    df = pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01T09:00:00Z", periods=6, freq="h", tz="UTC"),
        "open": [100, 101, 102, 103, 104, 105],
        "high": [101, 102, 103, 104, 105, 106],
        "low": [99, 100, 101, 102, 103, 104],
        "close": [100.5, 101.5, 102.5, 103.5, 104.5, 105.5],
        "volume": [10, 11, 12, 13, 14, 15],
    })
    _write_store_ohlcv(tmp_path, "test_source", "AAPL", "1h", df)

    result = BacktestResult(
        meta=BacktestMeta(
            id="meta-demo",
            created_at="2026-03-07T15:00:00Z",
            engine="vectorbt",
            strategies=["SMA Crossover"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={
                "timeframes": ["1h"],
                "symbols": ["AAPL"],
                "universe": "",
                "source": "test_source",
            },
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-01T10:00:00+00:00",
                entry_price=101.5,
                quantity=10,
                exits=[
                    TradeExit(
                        time="2024-01-01T12:00:00+00:00",
                        price=103.5,
                        quantity=10,
                        pnl=20.0,
                    )
                ],
                pnl=20.0,
                meta={"SMA_Fast": 150.2, "Signal_Strength": "High"},
            )
        ],
        drawings=[
            {
                "type": "marker",
                "time": "2024-01-01T10:00:00+00:00",
                "position": "belowBar",
                "shape": "arrowUp",
                "color": "#3fb950",
                "text": "SMA Cross",
            },
            {
                "type": "line",
                "start_time": "2024-01-01T10:00:00+00:00",
                "end_time": "2024-01-01T12:00:00+00:00",
                "val1": 101.5,
                "val2": 103.5,
                "color": "#58a6ff",
            },
        ],
    )
    result.save(backtests_dir / "meta-demo.trades.json")

    resp = viewer_client.get("/api/backtest/meta-demo/trade/1")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["trade"]["meta"] == {
        "SMA_Fast": 150.2,
        "Signal_Strength": "High",
    }
    assert len(payload["ohlcv"]) > 0
    assert payload["drawings"][0]["type"] == "marker"
    assert payload["drawings"][0]["time"] == pytest.approx(1704103200.0)
    assert payload["drawings"][1]["type"] == "line"
    assert payload["drawings"][1]["start_time"] == pytest.approx(1704103200.0)


def test_trade_detail_handles_invalid_entry_time(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    df = pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01T09:00:00Z", periods=8, freq="h", tz="UTC"),
        "open": [100, 101, 102, 103, 104, 105, 106, 107],
        "high": [101, 102, 103, 104, 105, 106, 107, 108],
        "low": [99, 100, 101, 102, 103, 104, 105, 106],
        "close": [100.5, 101.5, 102.5, 103.5, 104.5, 105.5, 106.5, 107.5],
        "volume": [10, 11, 12, 13, 14, 15, 16, 17],
    })
    _write_store_ohlcv(tmp_path, "test_source", "AAPL", "1h", df)

    result = BacktestResult(
        meta=BacktestMeta(
            id="invalid-entry-time-demo",
            created_at="2026-03-07T15:00:00Z",
            engine="vectorbt",
            strategies=["Malformed Timestamp Strategy"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"timeframes": ["1h"], "symbols": ["AAPL"], "source": "test_source"},
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="not-a-timestamp",
                entry_price=101.5,
                quantity=1,
                exits=[
                    TradeExit(
                        time="2024-01-01T12:00:00+00:00",
                        price=103.5,
                        quantity=1,
                        pnl=2.0,
                    )
                ],
                pnl=2.0,
            )
        ],
    )
    result.save(backtests_dir / "invalid-entry-time-demo.trades.json")

    resp = viewer_client.get("/api/backtest/invalid-entry-time-demo/trade/1")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["symbol"] == "AAPL"
    assert isinstance(payload["ohlcv"], list)
    assert payload["trade"]["nr"] == 1


def test_backtest_replay_endpoint_returns_full_chart_payload(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    df = pd.DataFrame({
        "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=6, freq="h", tz="UTC"),
        "open": [100, 101, 102, 103, 104, 105],
        "high": [101, 102, 103, 104, 105, 106],
        "low": [99, 100, 101, 102, 103, 104],
        "close": [100.5, 101.5, 102.5, 103.5, 104.5, 105.5],
        "volume": [10, 11, 12, 13, 14, 15],
    })
    _write_store_ohlcv(tmp_path, "test_source", "AAPL", "1h", df)

    result = BacktestResult(
        meta=BacktestMeta(
            id="replay-demo",
            created_at="2026-03-07T15:00:00Z",
            engine="vectorbt",
            strategies=["Replay Demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-02",
            initial_capital=100000.0,
            data={
                "timeframes": ["1h"],
                "symbols": ["AAPL"],
                "universe": "",
                "source": "test_source",
            },
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-01T01:00:00+00:00",
                entry_price=101.5,
                quantity=1,
                exits=[
                    TradeExit(
                        time="2024-01-01T04:00:00+00:00",
                        price=104.5,
                        quantity=1,
                        pnl=3.0,
                    )
                ],
                pnl=3.0,
            )
        ],
        indicators=[
            IndicatorSeries(
                name="supertrend_up",
                type="overlay",
                data=[
                    {"time": "2024-01-01T00:00:00+00:00", "value": None},
                    {"time": "2024-01-01T01:00:00+00:00", "value": 100.8},
                ],
                style={"color": "#22c55e"},
            )
        ],
        drawings=[
            {
                "type": "line_with_breaks",
                "symbol": "AAPL",
                "data": [
                    {"time": "2024-01-01T00:00:00+00:00", "value": None},
                    {"time": "2024-01-01T02:00:00+00:00", "value": 101.2},
                ],
            }
        ],
    )
    result.save(backtests_dir / "replay-demo.trades.json")

    resp = viewer_client.get("/api/backtest/replay-demo/replay")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total_trades"] == 1
    assert payload["primary_symbol"] == "AAPL"
    assert "AAPL" in payload["ohlcv_by_symbol"]
    assert payload["trades"][0]["nr"] == 1
    supertrend = next(ind for ind in payload["indicators"] if ind["name"] == "supertrend_up")
    assert supertrend["data"][0]["value"] is None
    assert payload["drawings"][0]["type"] == "line_with_breaks"


def test_backtest_replay_endpoint_limits_ohlcv_to_trade_windows(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    df = pd.DataFrame({
        "timestamp": pd.date_range("2021-01-01T00:00:00Z", periods=16050, freq="h", tz="UTC"),
        "open": [100 + (idx * 0.01) for idx in range(16050)],
        "high": [101 + (idx * 0.01) for idx in range(16050)],
        "low": [99 + (idx * 0.01) for idx in range(16050)],
        "close": [100.5 + (idx * 0.01) for idx in range(16050)],
        "volume": [1000 + (idx % 100) for idx in range(16050)],
    })
    _write_store_ohlcv(tmp_path, "test_source", "AAPL", "1h", df)

    first_entry = df["timestamp"].iloc[120]
    first_exit = df["timestamp"].iloc[160]
    second_entry = df["timestamp"].iloc[-220]
    second_exit = df["timestamp"].iloc[-180]
    midpoint = df["timestamp"].iloc[len(df) // 2]

    result = BacktestResult(
        meta=BacktestMeta(
            id="replay-window-demo",
            created_at="2026-03-07T15:00:00Z",
            engine="vectorbt",
            strategies=["Replay Window Demo"],
            backtest_start="2021-01-01",
            backtest_end="2024-12-31",
            initial_capital=100000.0,
            data={
                "timeframes": ["1h"],
                "symbols": ["AAPL"],
                "universe": "",
                "source": "test_source",
            },
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time=first_entry.isoformat(),
                entry_price=101.5,
                quantity=1,
                exits=[
                    TradeExit(
                        time=first_exit.isoformat(),
                        price=104.5,
                        quantity=1,
                        pnl=3.0,
                    )
                ],
                pnl=3.0,
            ),
            Trade(
                id=2,
                symbol="AAPL",
                direction="LONG",
                entry_time=second_entry.isoformat(),
                entry_price=201.5,
                quantity=1,
                exits=[
                    TradeExit(
                        time=second_exit.isoformat(),
                        price=204.5,
                        quantity=1,
                        pnl=3.0,
                    )
                ],
                pnl=3.0,
            ),
        ],
        indicators=[
            IndicatorSeries(
                name="window_indicator",
                type="overlay",
                data=[
                    {"time": first_entry.isoformat(), "value": 100.0},
                    {"time": midpoint.isoformat(), "value": 150.0},
                    {"time": second_entry.isoformat(), "value": 200.0},
                ],
                style={"color": "#22c55e"},
            )
        ],
    )
    result.save(backtests_dir / "replay-window-demo.trades.json")

    resp = viewer_client.get("/api/backtest/replay-window-demo/replay")

    assert resp.status_code == 200
    payload = resp.json()
    bars = payload["ohlcv_by_symbol"]["AAPL"]
    bar_times = {round(float(bar["time"]), 6) for bar in bars}
    first_entry_unix = round(pd.Timestamp(first_entry).timestamp(), 6)
    second_entry_unix = round(pd.Timestamp(second_entry).timestamp(), 6)
    midpoint_unix = round(pd.Timestamp(midpoint).timestamp(), 6)

    assert len(bars) < 5000
    assert first_entry_unix in bar_times
    assert second_entry_unix in bar_times
    assert midpoint_unix not in bar_times

    indicator = next(ind for ind in payload["indicators"] if ind["name"] == "window_indicator")
    indicator_times = {round(float(point["time"]), 6) for point in indicator["data"]}
    assert first_entry_unix in indicator_times
    assert second_entry_unix in indicator_times
    assert midpoint_unix not in indicator_times


def test_data_overview_and_category_use_catalog_date_ranges(viewer_client, tmp_path):
    catalog = {
        "ohlcv": [
            {
                "path": str(tmp_path / "ohlcv" / "test_source" / "etf" / "SPY" / "1d.parquet"),
                "symbol": "SPY",
                "timeframe": "1d",
                "source": "test_source",
                "size_bytes": 1024,
                "start": "2024-01-02",
                "end": "2024-02-09",
            }
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    overview_resp = viewer_client.get("/api/data/overview")

    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["ETFs"]["start"] == "2024-01-02"
    assert categories["ETFs"]["end"] == "2024-02-09"

    details_resp = viewer_client.get("/api/data/category/ETFs")

    assert details_resp.status_code == 200
    assert details_resp.json()["symbols"] == [
        {
            "symbol": "SPY",
            "timeframe": "1d",
            "path": str(tmp_path / "ohlcv" / "test_source" / "etf" / "SPY" / "1d.parquet"),
            "size_mb": 0.0,
            "row_count": 0,
            "file_count": 1,
            "files": [str(tmp_path / "ohlcv" / "test_source" / "etf" / "SPY" / "1d.parquet")],
            "sources": ["test_source"],
            "start": "2024-01-02",
            "end": "2024-02-09",
            "source": "test_source",
        }
    ]


def test_data_category_strips_price_payload_fields(viewer_client, tmp_path):
    catalog = {
        "ohlcv": [
            {
                "path": str(tmp_path / "ohlcv" / "test_source" / "equity" / "US" / "AAPL" / "1d.parquet"),
                "symbol": "AAPL",
                "timeframe": "1d",
                "source": "test_source",
                "size_bytes": 1024,
                "start": "2024-03-01",
                "end": "2024-03-03",
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 1234,
            }
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    details_resp = viewer_client.get("/api/data/category/Equities")

    assert details_resp.status_code == 200
    payload = details_resp.json()["symbols"][0]
    assert "open" not in payload
    assert "high" not in payload
    assert "low" not in payload
    assert "close" not in payload
    assert "volume" not in payload
    assert payload["symbol"] == "AAPL"
    assert payload["timeframe"] == "1d"


def test_data_endpoints_read_fast_date_ranges_without_catalog(viewer_client, tmp_path):
    df = pd.DataFrame({
        "timestamp": pd.to_datetime(
            ["2024-03-01T09:30:00Z", "2024-03-02T09:30:00Z", "2024-03-03T09:30:00Z"],
            utc=True,
        ),
        "open": [100.0, 101.0, 102.0],
        "high": [101.0, 102.0, 103.0],
        "low": [99.0, 100.0, 101.0],
        "close": [100.5, 101.5, 102.5],
        "volume": [10, 11, 12],
    })
    parquet_path = _write_store_ohlcv(tmp_path, "test_source", "AAPL", "1d", df)

    overview_resp = viewer_client.get("/api/data/overview")

    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["Equities"]["start"] == "2024-03-01"
    assert categories["Equities"]["end"] == "2024-03-03"

    details_resp = viewer_client.get("/api/data/category/Equities")

    assert details_resp.status_code == 200
    assert details_resp.json()["symbols"] == [
        {
            "symbol": "AAPL",
            "timeframe": "1d",
            "path": str(parquet_path),
            "size_mb": pytest.approx(parquet_path.stat().st_size / (1024 * 1024), rel=0, abs=0.01),
            "row_count": 3,
            "file_count": 1,
            "files": [str(parquet_path)],
            "sources": ["test_source"],
            "asset_class": "equity",
            "asset_classes": ["equity"],
            "columns": ["close", "high", "low", "open", "timestamp", "volume"],
            "start": "2024-03-01",
            "end": "2024-03-03",
            "source": "test_source",
        }
    ]


def test_data_overview_reads_each_manifest_once_without_parquet_opens(
    viewer_client, monkeypatch, tmp_path
):
    """The overview listing must not scale manifest/parquet reads by datasets.

    A few thousand manifest-declared datasets used to cost one full manifest
    re-read (and one parquet footer open) *per file* through
    ``segment_for_path``/``entry_for_path``. The build must read each source
    manifest O(1) times and take rows/first/last from the manifest instead of
    opening every parquet file.
    """
    import pyarrow.parquet as pq


    dataset_count = 1500
    source = "bulk"
    seed_dir = tmp_path / "ohlcv" / source / "SEED"
    seed_dir.mkdir(parents=True)
    seed_path = seed_dir / "SEED_H1.parquet"
    pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=4, freq="h", tz="UTC"),
            "open": [1.0] * 4,
            "high": [1.0] * 4,
            "low": [1.0] * 4,
            "close": [1.0] * 4,
            "volume": [1.0] * 4,
        }
    ).to_parquet(seed_path, index=False)

    manifest: dict[str, dict] = {
        "SEED": {
            "asset_class": "equity",
            "region": "",
            "source_symbol": "SEED",
            "files": {
                "SEED_H1.parquet": {
                    "rows": 4,
                    "first": "2024-01-01 00:00:00+00:00",
                    "last": "2024-01-01 03:00:00+00:00",
                }
            },
        }
    }
    for index in range(dataset_count):
        symbol = f"SYM{index:04d}"
        symbol_dir = tmp_path / "ohlcv" / source / symbol
        symbol_dir.mkdir(parents=True)
        os.link(seed_path, symbol_dir / f"{symbol}_H1.parquet")
        manifest[symbol] = {
            "asset_class": "equity",
            "region": "",
            "source_symbol": symbol,
            "files": {
                f"{symbol}_H1.parquet": {
                    "rows": 4,
                    "first": "2024-01-01 00:00:00+00:00",
                    "last": "2024-01-01 03:00:00+00:00",
                }
            },
        }
    ohlcv_store.write_manifest(tmp_path, source, manifest)

    manifest_calls: list[str] = []
    # ``_manifest_payload`` is new in this change; on main the wrapper is
    # simply not installed and the parquet-open assertion below is what
    # fails — a behavioural signal, not an AttributeError.
    real_manifest_payload = getattr(ohlcv_store, "_manifest_payload", None)

    if real_manifest_payload is not None:

        def counting_manifest_payload(data_root, src):
            manifest_calls.append(str(src))
            return real_manifest_payload(data_root, src)

        monkeypatch.setattr(
            ohlcv_store, "_manifest_payload", counting_manifest_payload
        )

    parquet_opens: list[object] = []
    real_parquet_file = pq.ParquetFile

    class CountingParquetFile(real_parquet_file):
        def __init__(self, *args, **kwargs):
            parquet_opens.append(args[0] if args else kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(pq, "ParquetFile", CountingParquetFile)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", tmp_path)
    payload = viewer.http_helpers._get_data_views()

    assert payload["overview_categories"]
    assert len(manifest_calls) <= 10, (
        f"overview build loaded the manifest payload {len(manifest_calls)} times "
        f"for {dataset_count + 1} datasets in one source"
    )
    assert not parquet_opens, (
        f"overview build opened {len(parquet_opens)} parquet files "
        f"for {dataset_count + 1} manifest-declared datasets"
    )


def test_data_scan_reads_parquet_footer_when_file_is_newer_than_manifest(
    monkeypatch, tmp_path
):
    """Manifest stats are trusted only while the parquet is not newer.

    A parquet rewritten after its manifest was published must be
    re-summarised from the footer — serving the manifest's rows/first/last
    would report stale coverage for the file actually on disk.
    """

    stale = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2024-03-01T09:30:00Z", "2024-03-02T09:30:00Z"], utc=True
            ),
            "open": [100.0, 101.0],
            "high": [101.0, 102.0],
            "low": [99.0, 100.0],
            "close": [100.5, 101.5],
            "volume": [10, 11],
        }
    )
    parquet_path = _write_store_ohlcv(tmp_path, "test_source", "AAPL", "1d", stale)

    fresh = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                [
                    "2025-06-01T09:30:00Z",
                    "2025-06-02T09:30:00Z",
                    "2025-06-03T09:30:00Z",
                    "2025-06-04T09:30:00Z",
                    "2025-06-05T09:30:00Z",
                ],
                utc=True,
            ),
            "open": [200.0] * 5,
            "high": [201.0] * 5,
            "low": [199.0] * 5,
            "close": [200.5] * 5,
            "volume": [20] * 5,
        }
    )
    fresh.to_parquet(parquet_path, index=False)

    # Make the rewrite deterministically newer than the manifest that
    # declared the stale stats.
    manifest_mtime_ns = os.stat(
        ohlcv_store.manifest_path(tmp_path, "test_source")
    ).st_mtime_ns
    file_stat = os.stat(parquet_path)
    os.utime(parquet_path, ns=(file_stat.st_atime_ns, manifest_mtime_ns + 1))

    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", tmp_path)
    entries = viewer.http_helpers._scan_single_file_ohlcv_entries({})

    assert len(entries) == 1
    assert entries[0]["rows"] == 5
    assert entries[0]["start"] == "2025-06-01"
    assert entries[0]["end"] == "2025-06-05"


def test_data_endpoints_reuse_catalog_summary_for_unchanged_files(
    viewer_client, monkeypatch, tmp_path
):

    ohlcv_dir = tmp_path / "ohlcv" / "test_source" / "equity" / "US" / "AAPL"
    ohlcv_dir.mkdir(parents=True)

    df = pd.DataFrame({
        "timestamp": pd.to_datetime(
            ["2024-03-01T09:30:00Z", "2024-03-02T09:30:00Z", "2024-03-03T09:30:00Z"],
            utc=True,
        ),
        "open": [100.0, 101.0, 102.0],
        "high": [101.0, 102.0, 103.0],
        "low": [99.0, 100.0, 101.0],
        "close": [100.5, 101.5, 102.5],
        "volume": [10, 11, 12],
    })
    parquet_path = ohlcv_dir / "1d.parquet"
    df.to_parquet(parquet_path, index=False)

    cached_last_updated = pd.Timestamp.fromtimestamp(
        parquet_path.stat().st_mtime + 60, tz="UTC"
    ).isoformat()
    catalog = {
        "ohlcv": [
            {
                "path": str(parquet_path),
                "symbol": "AAPL",
                "timeframe": "1d",
                "source": "test_source",
                "size_bytes": parquet_path.stat().st_size,
                "rows": 3,
                "start": "2024-03-01",
                "end": "2024-03-03",
                "last_updated": cached_last_updated,
            }
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    def fail_if_parquet_read(_: Path) -> dict[str, object]:
        raise AssertionError("_read_parquet_summary should not be called for unchanged files")

    monkeypatch.setattr(viewer.http_helpers, "_read_parquet_summary", fail_if_parquet_read)

    overview_resp = viewer_client.get("/api/data/overview")

    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["Equities"]["start"] == "2024-03-01"
    assert categories["Equities"]["end"] == "2024-03-03"

    details_resp = viewer_client.get("/api/data/category/Equities")

    assert details_resp.status_code == 200
    assert details_resp.json()["symbols"] == [
        {
            "symbol": "AAPL",
            "timeframe": "1d",
            "path": str(parquet_path),
            "size_mb": pytest.approx(parquet_path.stat().st_size / (1024 * 1024), rel=0, abs=0.01),
            "row_count": 3,
            "file_count": 1,
            "files": [str(parquet_path)],
            "sources": ["test_source"],
            "start": "2024-03-01",
            "end": "2024-03-03",
            "source": "test_source",
            "last_updated": cached_last_updated,
        }
    ]


def test_data_endpoints_group_segmented_catalog_entries(viewer_client, tmp_path):
    catalog = {
        "ohlcv": [
            {
                "path": str(tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "tick_2024_01.parquet"),
                "symbol": "EURUSD",
                "timeframe": "tick",
                "source": "dukascopy",
                "size_bytes": 1024,
                "start": "2024-01-01",
                "end": "2024-01-31",
                "segment_count": 2,
                "segments": [
                    {
                        "path": str(
                            tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "tick_2024_01.parquet"
                        ),
                        "segment": "2024_01",
                        "start": "2024-01-01",
                        "end": "2024-01-31",
                        "rows": 100,
                        "size_bytes": 1024,
                    },
                    {
                        "path": str(
                            tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "tick_2024_02.parquet"
                        ),
                        "segment": "2024_02",
                        "start": "2024-02-01",
                        "end": "2024-02-29",
                        "rows": 120,
                        "size_bytes": 2048,
                    },
                ],
            }
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    overview_resp = viewer_client.get("/api/data/overview")

    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["Forex"]["symbol_count"] == 1
    assert categories["Forex"]["file_count"] == 1
    assert categories["Forex"]["start"] == "2024-01-01"
    assert categories["Forex"]["end"] == "2024-02-29"

    details_resp = viewer_client.get("/api/data/category/Forex")

    assert details_resp.status_code == 200
    symbols = details_resp.json()["symbols"]
    assert len(symbols) == 1
    assert symbols[0]["symbol"] == "EURUSD"
    assert symbols[0]["timeframe"] == "tick"
    assert symbols[0]["start"] == "2024-01-01"
    assert symbols[0]["end"] == "2024-02-29"
    assert symbols[0]["source"] == "dukascopy"
    assert symbols[0]["segment_count"] == 2
    assert [segment["segment"] for segment in symbols[0]["segments"]] == ["2024_01", "2024_02"]


def test_data_endpoints_merge_same_symbol_timeframe_across_sources(viewer_client, tmp_path):
    catalog = {
        "ohlcv": [
            {
                "path": str(tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "tick_2024_01.parquet"),
                "symbol": "EURUSD",
                "timeframe": "tick",
                "source": "dukascopy",
                "asset_class": "forex",
                "size_bytes": 1024,
                "start": "2024-01-01",
                "end": "2024-01-31",
                "segment_count": 1,
                "segments": [
                    {
                        "path": str(
                            tmp_path / "ohlcv" / "dukascopy" / "forex" / "EURUSD" / "tick_2024_01.parquet"
                        ),
                        "segment": "2024_01",
                        "start": "2024-01-01",
                        "end": "2024-01-31",
                        "rows": 100,
                        "size_bytes": 1024,
                    }
                ],
            },
            {
                "path": str(tmp_path / "ohlcv" / "histdata" / "forex" / "EURUSD" / "tick_2024_02.parquet"),
                "symbol": "EURUSD",
                "timeframe": "tick",
                "source": "histdata",
                "asset_class": "forex",
                "size_bytes": 2048,
                "start": "2024-02-01",
                "end": "2024-02-29",
                "segment_count": 1,
                "segments": [
                    {
                        "path": str(
                            tmp_path / "ohlcv" / "histdata" / "forex" / "EURUSD" / "tick_2024_02.parquet"
                        ),
                        "segment": "2024_02",
                        "start": "2024-02-01",
                        "end": "2024-02-29",
                        "rows": 120,
                        "size_bytes": 2048,
                    }
                ],
            },
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    overview_resp = viewer_client.get("/api/data/overview")
    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["Forex"]["symbol_count"] == 1
    assert categories["Forex"]["file_count"] == 1
    assert categories["Forex"]["start"] == "2024-01-01"
    assert categories["Forex"]["end"] == "2024-02-29"

    details_resp = viewer_client.get("/api/data/category/Forex")
    assert details_resp.status_code == 200
    symbols = details_resp.json()["symbols"]
    assert len(symbols) == 1

    merged = symbols[0]
    assert merged["symbol"] == "EURUSD"
    assert merged["timeframe"] == "tick"
    assert merged["source"] == "mixed"
    assert merged["start"] == "2024-01-01"
    assert merged["end"] == "2024-02-29"
    assert merged["segment_count"] == 2
    assert {segment["segment"] for segment in merged["segments"]} == {"2024_01", "2024_02"}


def test_data_endpoints_group_symbol_prefixed_segmented_files(viewer_client, tmp_path):
    jan = pd.DataFrame({
        "timestamp": pd.to_datetime(
            ["2024-01-01T00:00:00Z", "2024-01-31T23:59:59Z"],
            utc=True,
        ),
        "bid": [2000.1, 2010.2],
        "ask": [2000.3, 2010.4],
    })
    feb = pd.DataFrame({
        "timestamp": pd.to_datetime(
            ["2024-02-01T00:00:00Z", "2024-02-29T23:59:59Z"],
            utc=True,
        ),
        "bid": [2020.1, 2030.2],
        "ask": [2020.3, 2030.4],
    })

    for segment, frame in (("2024_01", jan), ("2024_02", feb)):
        path = ohlcv_store.data_path(
            tmp_path, "dukascopy", "XAUUSD", "tick", segment=segment
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
        ohlcv_store.register_file(
            tmp_path,
            "dukascopy",
            "XAUUSD",
            "tick",
            path,
            asset_class="forex",
            segment=segment,
        )

    overview_resp = viewer_client.get("/api/data/overview")
    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["Forex"]["symbol_count"] == 1
    assert categories["Forex"]["file_count"] == 1
    assert categories["Forex"]["start"] == "2024-01-01"
    assert categories["Forex"]["end"] == "2024-02-29"

    details_resp = viewer_client.get("/api/data/category/Forex")
    assert details_resp.status_code == 200
    symbols = details_resp.json()["symbols"]
    assert len(symbols) == 1
    assert symbols[0]["symbol"] == "XAUUSD"
    assert symbols[0]["timeframe"] == "tick"
    assert symbols[0]["source"] == "dukascopy"
    assert symbols[0]["segment_count"] == 2
    assert symbols[0]["start"] == "2024-01-01"
    assert symbols[0]["end"] == "2024-02-29"
    assert [Path(segment["path"]).name for segment in symbols[0]["segments"]] == [
        "XAUUSD_TICK_2024_01.parquet",
        "XAUUSD_TICK_2024_02.parquet",
    ]
    assert [segment["segment"] for segment in symbols[0]["segments"]] == ["2024_01", "2024_02"]


def test_data_category_lists_manifest_two_sided_dukascopy_layout(
    viewer_client, tmp_path
):
    """The Data page payload exposes the pipeline layout: manifest sources,
    asset class, row counts and the two-sided bid_/ask_ columns (#488)."""
    side_cols = [
        f"{side}_{c}"
        for side in ("bid", "ask")
        for c in ("open", "high", "low", "close", "volume")
    ]
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2024-01-02T00:00:00Z", "2024-01-02T00:01:00Z"], utc=True
            ),
            **{col: [1.0, 2.0] for col in side_cols},
        }
    )
    path = ohlcv_store.data_path(tmp_path, "dukascopy", "EURUSD", "1m")
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)
    ohlcv_store.register_file(
        tmp_path, "dukascopy", "EURUSD", "1m", path, asset_class="forex"
    )

    resp = viewer_client.get("/api/data/category/Forex")

    assert resp.status_code == 200
    symbols = resp.json()["symbols"]
    assert len(symbols) == 1
    entry = symbols[0]
    assert entry["symbol"] == "EURUSD"
    assert entry["timeframe"] == "1m"
    assert entry["source"] == "dukascopy"
    assert entry["sources"] == ["dukascopy"]
    assert entry["asset_class"] == "forex"
    assert entry["asset_classes"] == ["forex"]
    assert entry["row_count"] == 2
    assert {"bid_open", "ask_open", "bid_close", "ask_close"} <= set(entry["columns"])


def test_data_category_includes_warning_message_from_catalog(viewer_client, tmp_path):
    catalog = {
        "ohlcv": [
            {
                "path": str(tmp_path / "ohlcv" / "dolthub" / "equity" / "US" / "MSFT" / "1d.parquet"),
                "symbol": "MSFT",
                "timeframe": "1d",
                "source": "dolthub",
                "size_bytes": 2048,
                "start": "2024-04-01",
                "end": "2024-04-02",
                "validation": {
                    "status": "warning",
                    "warnings": ["2 duplicate timestamps"],
                    "gaps": 3,
                },
            }
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    resp = viewer_client.get("/api/data/category/Equities")

    assert resp.status_code == 200
    assert resp.json()["symbols"] == [
        {
            "symbol": "MSFT",
            "timeframe": "1d",
            "path": str(tmp_path / "ohlcv" / "dolthub" / "equity" / "US" / "MSFT" / "1d.parquet"),
            "size_mb": 0.0,
            "row_count": 0,
            "file_count": 1,
            "files": [str(tmp_path / "ohlcv" / "dolthub" / "equity" / "US" / "MSFT" / "1d.parquet")],
            "sources": ["dolthub"],
            "start": "2024-04-01",
            "end": "2024-04-02",
            "source": "dolthub",
            "validation": {
                "status": "warning",
                "warnings": ["2 duplicate timestamps"],
                "gaps": 3,
            },
            "warning_message": "2 duplicate timestamps | 3 data gaps detected",
            "validation_message": "2 duplicate timestamps | 3 data gaps detected",
        }
    ]


def test_dolthub_exports_appear_as_equities(viewer_client, tmp_path):
    df = pd.DataFrame({
        "timestamp": pd.to_datetime(["2024-04-01", "2024-04-02"], utc=True),
        "open": [150.0, 151.0],
        "high": [151.0, 152.0],
        "low": [149.0, 150.0],
        "close": [150.5, 151.5],
        "volume": [1000, 1100],
    })
    parquet_path = _write_store_ohlcv(tmp_path, "dolthub", "MSFT", "1d", df)

    overview_resp = viewer_client.get("/api/data/overview")

    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["Equities"]["symbol_count"] == 1
    assert categories["Equities"]["start"] == "2024-04-01"
    assert categories["Equities"]["end"] == "2024-04-02"

    details_resp = viewer_client.get("/api/data/category/Equities")

    assert details_resp.status_code == 200
    assert details_resp.json()["symbols"] == [
        {
            "symbol": "MSFT",
            "timeframe": "1d",
            "path": str(parquet_path),
            "size_mb": pytest.approx(parquet_path.stat().st_size / (1024 * 1024), rel=0, abs=0.01),
            "row_count": 2,
            "file_count": 1,
            "files": [str(parquet_path)],
            "sources": ["dolthub"],
            "asset_class": "equity",
            "asset_classes": ["equity"],
            "columns": ["close", "high", "low", "open", "timestamp", "volume"],
            "start": "2024-04-01",
            "end": "2024-04-02",
            "source": "dolthub",
        }
    ]


def test_dolthub_repo_entries_are_marked_ok(viewer_client, tmp_path):
    repo_dir = tmp_path / "dolthub" / "stocks"
    repo_dir.mkdir(parents=True)

    resp = viewer_client.get("/api/data/category/Dolthub%20Repos")

    assert resp.status_code == 200
    symbols = resp.json()["symbols"]
    assert len(symbols) == 1
    assert symbols[0]["symbol"] == "stocks"
    assert symbols[0]["timeframe"] == "repo"
    assert symbols[0]["path"] == str(repo_dir)
    assert symbols[0]["size_mb"] == 0.0
    assert symbols[0]["start"] is None
    assert symbols[0]["end"] is None
    assert symbols[0]["source"] == "dolthub"
    assert symbols[0]["repo"] is True
    assert symbols[0]["last_updated"] is not None
    assert symbols[0]["validation"] == {"status": "ok"}
    assert symbols[0]["warning_message"] == ""
    assert symbols[0]["validation_message"] == ""


def test_data_download_routes_dukascopy_through_pipeline(viewer_client, monkeypatch):
    """Manual Dukascopy downloads run the in-repo pipeline without --upload (#488)."""

    captured: dict[str, object] = {}

    def fake_start(task_id: str, cmd: list[str], **kwargs) -> dict:
        captured["task_id"] = task_id
        captured["cmd"] = cmd
        captured.update(kwargs)
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_LEGACY_START_DATA_TASK", fake_start)

    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD",
            "timeframes": "m1,h1,d1",
            "start": "2026-01-01",
            "end": "2026-01-02",
            "price_type": "ask",
            "merge_tick": True,
            "batch_size": 7,
            "pause_ms": 2500,
        },
    )

    assert resp.status_code == 200
    cmd = captured["cmd"]
    assert cmd[cmd.index("-m") + 1] == "data_tools.dukascopy"
    assert "update" in cmd
    assert "--upload" not in cmd
    assert "data_tools.downloaders.jforex_dl" not in cmd
    assert "data_tools.dukascopy.native" not in cmd
    assert cmd[cmd.index("--data-dir") + 1] == str(viewer.http_helpers.DATA_DIR)
    assert cmd[cmd.index("--symbols") + 1] == "EURUSD"
    assert cmd[cmd.index("--start") + 1] == "2026-01-01"
    # The UI end date is inclusive; the pipeline fetch window is exclusive.
    assert cmd[cmd.index("--end") + 1] == "2026-01-03"
    assert "--price-type" not in cmd
    assert captured["source"] == "dukascopy"


def test_data_download_rejects_unsupported_dukascopy_timeframe(viewer_client):
    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD",
            "timeframes": "2h,sec",
        },
    )

    assert resp.status_code == 400
    message = resp.json().get("detail", "")
    assert "Dukascopy pipeline downloads support timeframes" in message
    assert "2h" in message


def test_data_download_accepts_full_dukascopy_timeframe_set(viewer_client, monkeypatch):
    """Every timeframe the pipeline serves — including tick/s1/m30/mn1 — must
    pass request validation and reach the pipeline command (#488 scope
    extension)."""

    captured: dict[str, object] = {}

    def fake_start(task_id: str, cmd: list[str], **kwargs) -> dict:
        captured["cmd"] = cmd
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_LEGACY_START_DATA_TASK", fake_start)

    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD,AAPLUSUSD",
            "timeframes": "tick,s1,m1,m5,m15,m30,h1,h4,d1,w1,mn1",
            "start": "2026-01-01",
            "end": "2026-01-02",
        },
    )

    assert resp.status_code == 200
    cmd = captured["cmd"]
    assert "--timeframes" in cmd
    assert cmd[cmd.index("--timeframes") + 1] == (
        "tick,s1,m1,m5,m15,m30,h1,h4,d1,w1,mn1"
    )
    assert cmd[cmd.index("--symbols") + 1] == "EURUSD,AAPLUSUSD"


def test_data_download_rejects_tick_scope_without_start(viewer_client, monkeypatch):
    """tick/s1 requests must carry an explicit start date: without one the
    pipeline would fetch every hourly tick file since the instrument's
    first tick (#488 review)."""

    monkeypatch.setattr(
        viewer.http_helpers,
        "_LEGACY_START_DATA_TASK",
        lambda task_id, cmd, **kwargs: {"task_id": task_id, "status": "starting"},
    )
    for timeframes in ("tick", "s1", "tick,s1,m1"):
        resp = viewer_client.post(
            "/api/data/download",
            json={
                "source": "dukascopy",
                "symbols": "EURUSD",
                "timeframes": timeframes,
            },
        )
        assert resp.status_code == 400, timeframes
        assert "explicit start date" in resp.json().get("detail", "")

    # Candle scopes keep the incremental default — no start required.
    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD",
            "timeframes": "m1,h1",
        },
    )
    assert resp.status_code == 200


def test_data_download_rejects_unserved_dukascopy_symbol(viewer_client):
    """Symbols the pipeline cannot fetch fail at the API boundary (#488)."""
    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD,NOTASYMBOL",
            "timeframes": "h1",
        },
    )

    assert resp.status_code == 400
    message = resp.json().get("detail", "")
    assert "does not serve symbol(s): NOTASYMBOL" in message


def test_data_download_rejects_malformed_dukascopy_dates(viewer_client):
    """Non-ISO start/end values fail with 400 before reaching the pipeline (#488)."""
    for field, bad in (("start", "not-a-date"), ("end", "2026-13-99")):
        payload = {
            "source": "dukascopy",
            "symbols": "EURUSD",
            "timeframes": "h1",
            field: bad,
        }
        if field == "start":
            payload["end"] = "2026-01-31"
        else:
            payload["start"] = "2026-01-01"
        resp = viewer_client.post("/api/data/download", json=payload)
        assert resp.status_code == 400
        assert field in resp.json().get("detail", "")


def test_dukascopy_pipeline_timeframes_cover_whitelist(viewer_client):
    """Every pipeline-published timeframe must stay requestable through the
    viewer; the whitelist check compares platform tokens, so a new
    TIMEFRAMES entry without a spelling alias would 400 (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline
    from data_tools.dukascopy.convert import platform_timeframe_spelling

    # The spellings the DownloadModal offers must all be servable.
    for modal_spelling in (
        "tick", "s1", "m1", "m5", "m15", "m30", "h1", "h4", "d1", "w1", "mn1"
    ):
        assert platform_timeframe_spelling(modal_spelling) in (
            dukascopy_pipeline.TIMEFRAME_WHITELIST
        )
    for timeframe in dukascopy_pipeline.TIMEFRAME_WHITELIST:
        genesis = viewer.http_helpers._normalize_dukascopy_genesis_timeframe(timeframe)
        # Whatever genesis spelling a request carries must map back to the
        # whitelisted platform token, or the API would refuse a served tf.
        assert platform_timeframe_spelling(genesis) == timeframe


def test_dukascopy_modal_instruments_resolve_to_canonical_symbols():
    """Every spelling the DownloadModal offers must resolve through the
    pipeline's canonical_symbol(), or the API would 400 it (#488)."""
    import re

    from data_tools.dukascopy.convert import canonical_symbol

    modal_path = (
        Path(__file__).resolve().parent.parent
        / "frontend"
        / "src"
        / "components"
        / "DownloadModal.tsx"
    )
    modal_source = modal_path.read_text()
    block = modal_source.split("const DUKASCOPY_INSTRUMENTS = [", 1)[1].split("];", 1)[0]
    spellings = re.findall(r'"([A-Z0-9]+)"', block)
    assert spellings, "DUKASCOPY_INSTRUMENTS array not found in DownloadModal.tsx"
    unresolved = [symbol for symbol in spellings if canonical_symbol(symbol) is None]
    assert unresolved == []


def test_data_download_coalesces_identical_active_request(viewer_client, monkeypatch):

    starts: list[str] = []
    real_thread = threading.Thread

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            self.target = kwargs.get("target")
            intercept = False
            for frame_info in traceback.extract_stack():
                if frame_info.filename.endswith("viewer/core.py") and frame_info.name in {
                    "_start_data_task",
                    "_start_dukascopy_task",
                    "_start_jforex_task",
                }:
                    intercept = True
                    break
            if not intercept:
                self._real = real_thread(*args, **kwargs)

        def start(self) -> None:
            if hasattr(self, "_real"):
                self._real.start()
                return
            starts.append("started")

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)
    payload = {
        "source": "dukascopy",
        "symbols": "EURUSD",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
        "price_type": "bid",
    }

    first = viewer_client.post("/api/data/download", json=payload)
    second = viewer_client.post(
        "/api/data/download",
        json={**payload, "symbols": " eurusd ", "timeframes": "M1"},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(starts) == 1
    assert second.json() == {
        "task_id": first.json()["task_id"],
        "status": "starting",
        "coalesced": True,
    }


def test_data_download_does_not_apply_recovery_metadata_to_coalesced_registration(
    viewer_client, monkeypatch
):

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            self.target = kwargs.get("target")

        def start(self) -> None:
            # Recovery metadata is tested without launching a worker thread.
            pass

    recovery_task_ids: list[str] = []
    monkeypatch.setattr(
        viewer.http_helpers,
        "_apply_recovery_data_metadata",
        lambda task_id, **kwargs: recovery_task_ids.append(task_id),
    )
    payload = {
        "source": "yfinance",
        "symbols": "AAPL",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    first = viewer_client.post("/api/data/download", json=payload)
    second = viewer_client.post("/api/data/download", json=payload)

    assert first.status_code == second.status_code == 200
    assert second.json()["coalesced"] is True
    assert second.json()["task_id"] == first.json()["task_id"]
    assert recovery_task_ids == [first.json()["task_id"]]


def test_data_download_scopes_dukascopy_requests_the_pipeline_serves(
    viewer_client, monkeypatch
):
    """The pipeline honours timeframe/side/merge scope now, so differently
    scoped requests get their own single-flight keys; only pacing options
    the pipeline ignores still coalesce (#488)."""

    starts = 0

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self) -> None:
            nonlocal starts
            starts += 1

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)
    payload = {
        "source": "dukascopy",
        "symbols": "EURUSD",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    first = viewer_client.post("/api/data/download", json=payload)
    scoped = viewer_client.post(
        "/api/data/download",
        json={**payload, "timeframes": "h1,d1", "offer_side": "ask"},
    )
    paced = viewer_client.post(
        "/api/data/download",
        json={**payload, "batch_size": 50, "pause_ms": 250},
    )

    assert first.status_code == scoped.status_code == paced.status_code == 200
    # Different fetch scope -> separate downloads.
    assert scoped.json()["task_id"] != first.json()["task_id"]
    assert "coalesced" not in scoped.json()
    # Pacing-only differences still collapse into the running download.
    assert paced.json()["task_id"] == first.json()["task_id"]
    assert paced.json()["coalesced"] is True
    assert starts == 2


def test_data_download_coalesces_dukascopy_symbol_aliases(viewer_client, monkeypatch):
    """A legacy spelling and its canonical name fetch the same dataset, so
    they must share the single-flight key (#488)."""

    starts = 0

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self) -> None:
            nonlocal starts
            starts += 1

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)
    payload = {
        "source": "dukascopy",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    first = viewer_client.post(
        "/api/data/download", json={**payload, "symbols": "US100"}
    )
    second = viewer_client.post(
        "/api/data/download", json={**payload, "symbols": "NAS100"}
    )

    assert first.status_code == second.status_code == 200
    assert starts == 1
    assert second.json()["task_id"] == first.json()["task_id"]
    assert second.json()["coalesced"] is True


def test_data_download_coalesces_equivalent_timeframe_aliases(
    viewer_client, monkeypatch
):

    starts = 0

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            self.target = kwargs.get("target")

        def start(self) -> None:
            nonlocal starts
            starts += 1

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)
    payload = {
        "source": "yfinance",
        "symbols": "AAPL",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    first = viewer_client.post(
        "/api/data/download", json={**payload, "timeframes": "1m"}
    )
    second = viewer_client.post(
        "/api/data/download", json={**payload, "timeframes": "m1"}
    )

    assert first.status_code == second.status_code == 200
    assert starts == 1
    assert second.json()["task_id"] == first.json()["task_id"]
    assert second.json()["coalesced"] is True


def test_download_registry_coalesces_concurrent_identical_requests(viewer_client):

    request_key = "concurrent-request"
    barrier = threading.Barrier(2)
    results: list[dict | None] = []
    results_lock = threading.Lock()

    def register(index: int) -> None:
        barrier.wait()
        record = {"id": f"task-{index:03d}", "status": "starting"}
        existing = viewer.core._register_download_task(
            record, request_key
        )
        with results_lock:
            results.append(existing)

    workers = [threading.Thread(target=register, args=(index,)) for index in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=2)

    assert all(not worker.is_alive() for worker in workers)
    assert sum(result is None for result in results) == 1
    assert sum(result is not None for result in results) == 1
    assert len(viewer.core.DATA_TASKS) == 1


def test_singleflight_starter_failure_leaves_failed_record_for_coalesced_id(
    viewer_client,
):

    entered = threading.Event()
    release = threading.Event()
    starter_errors: list[BaseException] = []

    def failing_starter(task_id: str) -> dict:
        entered.set()
        assert release.wait(timeout=2)
        raise RuntimeError("worker launch failed")

    def launch() -> None:
        try:
            viewer.core._start_singleflight_download(
                "task-primary", "same-request", failing_starter
            )
        except RuntimeError as exc:  # pragma: no cover - asserted below
            starter_errors.append(exc)

    worker = threading.Thread(target=launch)
    worker.start()
    assert entered.wait(timeout=2)

    coalesced = viewer.core._start_singleflight_download(
        "task-coalesced",
        "same-request",
        lambda _task_id: {"task_id": _task_id, "status": "running"},
    )
    assert coalesced == {
        "task_id": "task-primary",
        "status": "starting",
        "coalesced": True,
    }

    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert [str(error) for error in starter_errors] == ["worker launch failed"]

    failed = viewer.core.DATA_TASKS["task-primary"]
    assert failed["status"] == "failed"
    assert failed["error"] == "worker launch failed"
    assert "download_request_key" not in failed

    retry = viewer.core._start_singleflight_download(
        "task-retry",
        "same-request",
        lambda task_id: {"task_id": task_id, "status": "running"},
    )
    assert retry == {"task_id": "task-retry", "status": "running"}


def test_data_download_does_not_coalesce_different_options_or_finished_task(
    viewer_client, monkeypatch
):

    starts: list[str] = []

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            # This test double intentionally ignores Thread construction arguments.
            pass

        def start(self) -> None:
            starts.append("started")

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)
    payload = {
        "source": "dukascopy",
        "symbols": "EURUSD",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
        "price_type": "bid",
    }

    first = viewer_client.post("/api/data/download", json=payload)
    different = viewer_client.post(
        "/api/data/download", json={**payload, "end": "2026-01-03"}
    )
    viewer.http_helpers._mark_task_finished(
        first.json()["task_id"], status="completed", returncode=0
    )
    retried = viewer_client.post("/api/data/download", json=payload)

    assert first.status_code == different.status_code == retried.status_code == 200
    assert len(starts) == 3
    assert different.json()["task_id"] != first.json()["task_id"]
    assert retried.json()["task_id"] != first.json()["task_id"]
    assert "coalesced" not in different.json()
    assert "coalesced" not in retried.json()


@pytest.mark.parametrize(
    ("source", "irrelevant_options"),
    [
        (
            "yfinance",
            {
                "price_type": "ask",
                "merge_tick": True,
                "batch_size": 23,
                "pause_ms": 4000,
                "query_timeout_seconds": 1200,
            },
        ),
    ],
)
def test_data_download_coalesces_options_irrelevant_to_source(
    viewer_client, monkeypatch, source, irrelevant_options
):

    starts = 0

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            # This test double intentionally ignores Thread construction arguments.
            pass

        def start(self) -> None:
            nonlocal starts
            starts += 1

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)
    payload = {
        "source": source,
        "symbols": "EURUSD",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    first = viewer_client.post("/api/data/download", json=payload)
    second = viewer_client.post(
        "/api/data/download", json={**payload, **irrelevant_options}
    )

    assert first.status_code == second.status_code == 200
    assert starts == 1
    assert second.json()["task_id"] == first.json()["task_id"]
    assert second.json()["coalesced"] is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"batch_size": 23},
        {"pause_ms": 4000},
        {"query_timeout_seconds": 1200},
    ],
)
def test_dukascopy_request_key_ignores_pipeline_irrelevant_options(overrides):
    """The pipeline manages its own pacing, so batch/pause/timeout cannot
    change the outcome and must not split the single-flight key. Fetch
    scope (timeframes, price side, merge flags) is honoured by the pipeline
    and stays in the key (#488)."""

    identity = {
        "source": "dukascopy",
        "symbols": ["EURUSD"],
        "timeframes": ["m1"],
        "start": "2026-01-01",
        "end": "2026-01-02",
        "offer_side": "bid",
        "merge_tick": False,
        "merge_s1": False,
        "batch_size": 10,
        "pause_ms": 1000,
        "query_timeout_seconds": 900,
    }

    baseline_key = viewer.http_helpers._download_request_key_for_source(identity)
    different_key = viewer.http_helpers._download_request_key_for_source(
        {**identity, **overrides}
    )

    assert different_key == baseline_key


def test_dukascopy_request_key_keeps_scope_when_pipeline_supports_it(monkeypatch):
    """If ``update_dataset`` ever honours scoped fetching,
    ``supports_scoped_fetch()`` flips and differently scoped requests must
    not share a single-flight key (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    monkeypatch.setattr(dukascopy_pipeline, "supports_scoped_fetch", lambda: True)
    identity = {
        "source": "dukascopy",
        "symbols": ["EURUSD"],
        "timeframes": ["m1"],
        "start": "2026-01-01",
        "end": "2026-01-02",
        "offer_side": "bid",
        "merge_tick": False,
        "merge_s1": False,
        "batch_size": 10,
        "pause_ms": 1000,
        "options": {},
    }

    baseline = viewer.http_helpers._download_request_key_for_source(identity)
    # ``timeframes`` is real fetch scope and must split the key; the
    # side/merge fields are ignored by ``update_dataset`` (the pipeline
    # always publishes two-sided), so they collapse — keying on them would
    # run redundant identical downloads (#488 review).
    assert (
        viewer.http_helpers._download_request_key_for_source(
            {**identity, "timeframes": ["h1"]}
        )
        != baseline
    )
    for override in (
        {"offer_side": "ask"},
        {"merge_tick": True},
        {"merge_s1": True},
    ):
        assert (
            viewer.http_helpers._download_request_key_for_source(
                {**identity, **override}
            )
            == baseline
        )
    # Pacing and validation-only options are not fetch scope — they stay
    # collapsed even when the pipeline honours SCOPED_FETCH_PARAMS (#488).
    for override in (
        {"batch_size": 25},
        {"pause_ms": 5000},
        {"options": {"foo": "bar"}},
    ):
        assert (
            viewer.http_helpers._download_request_key_for_source(
                {**identity, **override}
            )
            == baseline
        )


def test_dukascopy_request_identity_covers_every_scoped_fetch_param():
    """The single-flight scope is derived from ``SCOPED_FETCH_PARAMS``, so a
    new scoped ``update_dataset`` field joins the key automatically; this
    pins that derivation — a hard-coded field list must fail here (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    identity = viewer.http_helpers._dukascopy_request_identity(
        {
            "source": "dukascopy",
            "symbols": ["EURUSD"],
            "timeframes": ["m1"],
            "price_type": "bid",
            "merge_tick": False,
            "merge_s1": False,
        }
    )
    covered = set(identity["scope"]) | {"timeframes"}
    assert set(dukascopy_pipeline.SCOPED_FETCH_PARAMS) <= covered
    # Ignored compatibility fields must NOT split the key: ``merge_tick``
    # cannot change what ``update_dataset`` fetches or publishes, so two
    # requests differing only in it share one single-flight slot (#488
    # review — keying on them ran redundant identical downloads).
    base = {
        "source": "dukascopy",
        "symbols": ["EURUSD"],
        "timeframes": ["m1"],
        "start": "2026-01-01",
        "end": "2026-01-02",
        "merge_tick": False,
    }
    assert viewer.http_helpers._download_request_key_for_source(
        base
    ) == viewer.http_helpers._download_request_key_for_source(
        {**base, "merge_tick": True}
    )


def test_dukascopy_request_key_normalizes_timeframe_spellings_when_scoped(
    monkeypatch,
):
    """Under scoped fetch the key uses genesis spellings, so a bypass
    caller passing platform spellings cannot split the single-flight key
    (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    monkeypatch.setattr(dukascopy_pipeline, "supports_scoped_fetch", lambda: True)
    base = {
        "source": "dukascopy",
        "symbols": ["EURUSD"],
        "start": "2026-01-01",
        "end": "2026-01-02",
    }
    assert viewer.http_helpers._download_request_key_for_source(
        {**base, "timeframes": ["m1", "h1"]}
    ) == viewer.http_helpers._download_request_key_for_source(
        {**base, "timeframes": ["1m", "1h"]}
    )


def test_dukascopy_request_key_distinguishes_date_ranges():
    """The scope collapse drops timeframe/side/pacing fields only — start
    and end always stay in the single-flight key (#488)."""

    identity = {
        "source": "dukascopy",
        "symbols": ["EURUSD"],
        "timeframes": ["m1"],
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    assert viewer.http_helpers._download_request_key_for_source(
        identity
    ) != viewer.http_helpers._download_request_key_for_source(
        {**identity, "end": "2026-01-03"}
    )
    assert viewer.http_helpers._download_request_key_for_source(
        identity
    ) != viewer.http_helpers._download_request_key_for_source(
        {**identity, "start": "2025-12-01"}
    )


def test_dukascopy_request_key_clamps_end_to_last_complete_day():
    """Ends beyond the last complete UTC day all clamp to the same fetch
    bound in ``_dukascopy_download_command``, so they must share the
    single-flight key instead of running duplicate pipeline updates
    (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    last_complete = dukascopy_pipeline.last_complete_utc_day()
    identity = {
        "source": "dukascopy",
        "symbols": ["EURUSD"],
        "timeframes": ["m1"],
        "start": "2026-01-01",
        "end": last_complete.isoformat(),
    }
    base_key = viewer.http_helpers._download_request_key_for_source(identity)
    for days_ahead in (1, 30):
        end = (last_complete + timedelta(days=days_ahead)).isoformat()
        assert viewer.http_helpers._download_request_key_for_source(
            {**identity, "end": end}
        ) == base_key


def test_download_request_key_collapses_jforex_alias():
    """A "jforex" identity that bypasses _prepare_download_request must still
    share the dukascopy single-flight key (#488)."""

    identity = {
        "source": "dukascopy",
        "symbols": ["EURUSD"],
        "timeframes": ["m1"],
        "start": "2026-01-01",
        "end": "2026-01-02",
    }
    jforex_identity = {**identity, "source": "jforex"}

    assert viewer.http_helpers._download_request_key_for_source(
        jforex_identity
    ) == viewer.http_helpers._download_request_key_for_source(identity)


def test_data_download_coalesces_dolthub_requests_with_unused_fields(
    viewer_client, monkeypatch
):

    starts = 0

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            # This test double intentionally ignores Thread construction arguments.
            pass

        def start(self) -> None:
            nonlocal starts
            starts += 1

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)

    first = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dolthub",
            "symbols": "AAPL",
            "timeframes": "1d",
            "start": "2025-01-01",
            "end": "2025-01-31",
        },
    )
    second = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dolthub",
            "symbols": "MSFT",
            "timeframes": "1h",
            "start": "2026-06-01",
            "end": "2026-06-30",
        },
    )

    assert first.status_code == second.status_code == 200
    assert starts == 1
    assert second.json()["task_id"] == first.json()["task_id"]
    assert second.json()["coalesced"] is True


def test_data_download_thread_start_failure_allows_retry(viewer_client, monkeypatch):

    starts = 0
    real_thread = threading.Thread

    class _FailThenStartThread:
        def __init__(self, *args, **kwargs):
            # Only intercept threads launched by the viewer task machinery; let
            # other libraries (e.g. sentry) create their own real threads.
            intercept = False
            for frame_info in traceback.extract_stack():
                if frame_info.filename.endswith("viewer/core.py") and frame_info.name in {
                    "_start_data_task",
                    "_start_dukascopy_task",
                    "_start_jforex_task",
                }:
                    intercept = True
                    break
            if intercept:
                self._intercepted = True
            else:
                self._intercepted = False
                self._real = real_thread(*args, **kwargs)

        def start(self) -> None:
            nonlocal starts
            if not self._intercepted:
                self._real.start()
                return
            starts += 1
            if starts == 1:
                raise RuntimeError("thread unavailable")

    monkeypatch.setattr(
        viewer.core.threading, "Thread", _FailThenStartThread
    )
    payload = {
        "source": "dukascopy",
        "symbols": "EURUSD",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    with pytest.raises(RuntimeError, match="thread unavailable"):
        viewer_client.post("/api/data/download", json=payload)
    retry = viewer_client.post("/api/data/download", json=payload)

    assert retry.status_code == 200
    assert starts == 2
    assert "coalesced" not in retry.json()


def test_data_download_thread_construction_failure_allows_retry(
    viewer_client, monkeypatch
):

    constructions = 0
    real_thread = threading.Thread

    class _FailThenConstructThread:
        def __init__(self, *args, **kwargs):
            nonlocal constructions
            intercept = False
            for frame_info in traceback.extract_stack():
                if frame_info.filename.endswith("viewer/core.py") and frame_info.name in {
                    "_start_data_task",
                    "_start_dukascopy_task",
                    "_start_jforex_task",
                }:
                    intercept = True
                    break
            if not intercept:
                self._real = real_thread(*args, **kwargs)
                return
            constructions += 1
            if constructions == 1:
                raise ValueError("thread construction unavailable")

        def start(self) -> None:
            # A successful retry only needs to return without launching a real thread.
            if hasattr(self, "_real"):
                self._real.start()

    monkeypatch.setattr(
        viewer.core.threading, "Thread", _FailThenConstructThread
    )
    payload = {
        "source": "yfinance",
        "symbols": "AAPL",
        "timeframes": "1d",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    with pytest.raises(ValueError, match="thread construction unavailable"):
        viewer_client.post("/api/data/download", json=payload)
    retry = viewer_client.post("/api/data/download", json=payload)

    assert retry.status_code == 200
    assert constructions == 2
    assert "coalesced" not in retry.json()


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_data_download_releases_request_key_when_task_finishes(
    viewer_client, monkeypatch, status
):

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            # This test double intentionally ignores Thread construction arguments.
            pass

        def start(self) -> None:
            # The lifecycle transition is driven explicitly by the test.
            pass

    monkeypatch.setattr(viewer.core.threading, "Thread", _NoStartThread)
    payload = {
        "source": "dukascopy",
        "symbols": "EURUSD",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }
    response = viewer_client.post("/api/data/download", json=payload)
    task_id = response.json()["task_id"]

    assert "download_request_key" in viewer.http_helpers.DATA_TASKS[task_id]

    viewer.http_helpers._mark_task_finished(
        task_id,
        status=status,
        returncode=0 if status == "completed" else 1,
    )

    assert "download_request_key" not in viewer.http_helpers.DATA_TASKS[task_id]

    retry = viewer_client.post("/api/data/download", json=payload)

    assert retry.status_code == 200
    assert retry.json()["task_id"] != task_id
    assert "coalesced" not in retry.json()


def test_data_download_discards_persisted_record_for_coalesced_request(
    viewer_client, monkeypatch
):

    persisted: set[str] = set()
    deleted: set[str] = set()

    class _NoStartThread:
        def __init__(self, *args, **kwargs):
            # This test double intentionally ignores Thread construction arguments.
            pass

        def start(self) -> None:
            # Persistence behavior is tested without launching a worker thread.
            pass

    monkeypatch.setattr(
        viewer.http_helpers,
        "_persist_task_snapshot",
        lambda task_id, _task: persisted.add(task_id),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "delete_background_task_record",
        lambda task_id: deleted.add(task_id) or True,
    )
    payload = {
        "source": "dukascopy",
        "symbols": "EURUSD",
        "timeframes": "m1",
        "start": "2026-01-01",
        "end": "2026-01-02",
    }

    first = viewer_client.post("/api/data/download", json=payload)
    second = viewer_client.post("/api/data/download", json=payload)

    first_id = first.json()["task_id"]
    assert second.json()["task_id"] == first_id
    assert persisted == {first_id}
    assert len(deleted) == 1
    assert first_id not in deleted
    assert deleted.isdisjoint(persisted)


def test_coalesced_cleanup_state_updates_are_serialized(tmp_path, monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", tmp_path)
    first_write_started = threading.Event()
    release_first_write = threading.Event()
    write_calls: list[dict] = []
    real_write = viewer.http_helpers._write_coalesced_cleanup_state

    def blocking_write(state):
        write_calls.append(dict(state))
        if len(write_calls) == 1:
            first_write_started.set()
            assert release_first_write.wait(timeout=2)
        real_write(state)

    monkeypatch.setattr(viewer.http_helpers, "_write_coalesced_cleanup_state", blocking_write)

    # Spy on the state lock itself: ``second_attempted`` must fire when the
    # second thread *attempts* the acquire — proving it was actually blocked
    # on the lock while the first writer held it, not merely scheduled late.
    real_lock = viewer_state_module._COALESCED_CLEANUP_STATE_LOCK
    second_attempted = threading.Event()

    class _AcquireSpyLock:
        def acquire(self, *args, **kwargs):
            if threading.current_thread().name == "second-writer":
                second_attempted.set()
            return real_lock.acquire(*args, **kwargs)

        def release(self):
            real_lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *exc):
            self.release()
            return False

    monkeypatch.setattr(
        viewer_state_module, "_COALESCED_CLEANUP_STATE_LOCK", _AcquireSpyLock()
    )

    first = threading.Thread(
        target=viewer.http_helpers._update_coalesced_cleanup_state,
        args=("cleanup-0001",),
        kwargs={"attempts": 1, "exhausted": False},
        name="first-writer",
    )

    def run_second():
        viewer.http_helpers._update_coalesced_cleanup_state(
            "cleanup-0002", attempts=1, exhausted=False
        )

    second = threading.Thread(target=run_second, name="second-writer")
    first.start()
    assert first_write_started.wait(timeout=2)
    second.start()
    assert second_attempted.wait(timeout=2)
    assert len(write_calls) == 1
    release_first_write.set()
    first.join(timeout=2)
    second.join(timeout=2)
    assert not first.is_alive() and not second.is_alive()

    state = viewer.http_helpers._load_coalesced_cleanup_state()
    assert set(state) == {"cleanup-0001", "cleanup-0002"}
    assert set(write_calls[0]) == {"cleanup-0001"}
    assert set(write_calls[1]) == {"cleanup-0001", "cleanup-0002"}


def test_coalesced_cleanup_failure_persists_retryable_marker(
    viewer_client, monkeypatch
):

    persisted_markers: list[dict] = []
    delete_attempts: list[str] = []

    with viewer.http_helpers.DATA_TASKS_LOCK:
        viewer.http_helpers.DATA_TASKS["task-provisional"] = {
            "id": "task-provisional",
            "kind": "data",
            "source": "yfinance",
            "status": "starting",
        }

    def fail_delete(task_id: str) -> bool:
        delete_attempts.append(task_id)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(viewer.http_helpers, "delete_background_task_record", fail_delete)
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **record: persisted_markers.append(record),
    )

    viewer.http_helpers._discard_coalesced_download_registration("task-provisional")

    assert delete_attempts == ["task-provisional"]
    assert "task-provisional" not in viewer.http_helpers.DATA_TASKS
    assert persisted_markers == [
        {
            "task_id": "task-provisional",
            "task_type": "data",
            "status": "cleanup_pending",
            "config_json": {
                "coalesced_cleanup_pending": True,
                "coalesced_cleanup_attempts": 1,
            },
            "progress_message": "Pending cleanup of coalesced provisional task",
            "source": "yfinance",
        }
    ]

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_background_task_records",
        lambda: [
            {
                "id": "task-provisional",
                "type": "data",
                "status": "cleanup_pending",
                "config_json": {"coalesced_cleanup_pending": True},
                "source": "yfinance",
            }
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "delete_background_task_record",
        lambda task_id: delete_attempts.append(task_id) or True,
    )
    with viewer.http_helpers.DATA_TASKS_LOCK:
        viewer.http_helpers.DATA_TASKS["task-provisional"] = {
            "id": "task-provisional",
            "kind": "data",
            "source": "yfinance",
            "status": "running",
        }

    viewer.http_helpers._hydrate_task_cache_once(force=True)

    assert delete_attempts == ["task-provisional", "task-provisional"]
    assert "task-provisional" not in viewer.http_helpers.DATA_TASKS


def test_coalesced_cleanup_marker_failure_retries_from_memory(
    viewer_client, monkeypatch
):
    import viewer.state as viewer_state_module

    task_id = "task-provisional"
    with viewer.http_helpers.DATA_TASKS_LOCK:
        viewer.http_helpers.DATA_TASKS[task_id] = {
            "id": task_id,
            "kind": "data",
            "source": "yfinance",
            "status": "starting",
        }

    delete_attempts: list[str] = []

    def fail_delete(value: str) -> bool:
        delete_attempts.append(value)
        raise RuntimeError("database unavailable")

    def fail_upsert(**_record) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(viewer.http_helpers, "delete_background_task_record", fail_delete)
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        fail_upsert,
    )

    viewer.http_helpers._discard_coalesced_download_registration(task_id)

    assert delete_attempts == [task_id]
    assert task_id not in viewer.http_helpers.DATA_TASKS
    assert task_id in viewer_state_module._COALESCED_CLEANUP_PENDING

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_background_task_records",
        lambda: [
            {
                "id": task_id,
                "type": "data",
                "status": "starting",
                "config_json": {},
                "source": "yfinance",
            }
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "delete_background_task_record",
        lambda value: delete_attempts.append(value) or True,
    )
    viewer_state_module._COALESCED_CLEANUP_PENDING.clear()
    viewer_state_module._COALESCED_CLEANUP_ORDER.clear()
    viewer_state_module._COALESCED_CLEANUP_ATTEMPTS.clear()

    viewer.http_helpers._hydrate_task_cache_once(force=True)

    assert delete_attempts == [task_id, task_id]
    assert task_id not in viewer.http_helpers.DATA_TASKS
    assert task_id not in viewer_state_module._COALESCED_CLEANUP_PENDING


def test_coalesced_cleanup_exhaustion_is_terminal_across_restart(
    viewer_client, monkeypatch
):
    import viewer.state as viewer_state_module

    task_id = "task-exhausted-cleanup"
    delete_attempts: list[str] = []
    persisted: list[dict] = []

    def fail_delete(value: str) -> bool:
        delete_attempts.append(value)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(viewer.http_helpers, "delete_background_task_record", fail_delete)
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **record: persisted.append(record),
    )

    viewer.http_helpers._discard_coalesced_download_registration(task_id)
    for _ in range(viewer_state_module._COALESCED_CLEANUP_MAX_ATTEMPTS - 1):
        viewer.http_helpers._retry_coalesced_cleanup(task_id)

    terminal = [record for record in persisted if record.get("status") == "cleanup_exhausted"]
    assert terminal
    assert terminal[-1]["config_json"]["coalesced_cleanup_exhausted"] is True
    assert task_id in viewer_state_module._COALESCED_CLEANUP_EXHAUSTED

    with viewer.http_helpers.DATA_TASKS_LOCK:
        viewer.http_helpers.DATA_TASKS.clear()
    viewer_state_module._COALESCED_CLEANUP_PENDING.clear()
    viewer_state_module._COALESCED_CLEANUP_ORDER.clear()
    viewer_state_module._COALESCED_CLEANUP_ATTEMPTS.clear()
    viewer_state_module._COALESCED_CLEANUP_EXHAUSTED.clear()
    delete_attempts.clear()
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_background_task_records",
        lambda: [
            {
                "id": task_id,
                "type": "data",
                "status": "cleanup_pending",
                "config_json": {"coalesced_cleanup_pending": True},
            }
        ],
    )

    viewer.http_helpers._hydrate_task_cache_once(force=True)

    assert delete_attempts == []
    assert task_id not in viewer.http_helpers.DATA_TASKS


def test_coalesced_cleanup_exhausted_memory_is_bounded(monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(viewer_state_module, "_COALESCED_CLEANUP_MAX_ENTRIES", 2)
    viewer_state_module._COALESCED_CLEANUP_EXHAUSTED.clear()
    for index in range(3):
        viewer.http_helpers._remember_coalesced_cleanup_exhausted(f"exhausted-{index}")

    assert len(viewer_state_module._COALESCED_CLEANUP_EXHAUSTED) == 2
    viewer_state_module._COALESCED_CLEANUP_EXHAUSTED.clear()


def test_hydrated_cache_retries_pending_coalesced_cleanup(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    task_id = "task-provisional-hydrated"
    deleted: list[str] = []
    with viewer.http_helpers.DATA_TASKS_LOCK:
        viewer.http_helpers.DATA_TASKS[task_id] = {
            "id": task_id,
            "kind": "data",
            "status": "starting",
        }
        viewer_state_module._COALESCED_CLEANUP_PENDING.add(task_id)
    monkeypatch.setattr(viewer_state_module, "_TASK_CACHE_HYDRATED", True)
    monkeypatch.setattr(
        viewer.http_helpers,
        "delete_background_task_record",
        lambda deleted_task_id: deleted.append(deleted_task_id) or True,
    )

    assert viewer.http_helpers._hydrate_task_cache_once() == 0
    assert deleted == [task_id]
    assert task_id not in viewer.http_helpers.DATA_TASKS
    assert task_id not in viewer_state_module._COALESCED_CLEANUP_PENDING


def test_task_lookup_retries_pending_coalesced_cleanup_without_hydrating(
    viewer_client, monkeypatch
):

    cleanup_record = {
        "id": "task-provisional",
        "type": "data",
        "status": "cleanup_pending",
        "config_json": {"coalesced_cleanup_pending": True},
        "source": "yfinance",
    }
    delete_attempts: list[str] = []

    monkeypatch.setattr(
        viewer.http_helpers,
        "get_background_task_record",
        lambda _task_id: cleanup_record,
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "delete_background_task_record",
        lambda task_id: delete_attempts.append(task_id) or True,
    )

    assert viewer.http_helpers._get_task("task-provisional") is None
    assert delete_attempts == ["task-provisional"]
    assert "task-provisional" not in viewer.http_helpers.DATA_TASKS


def test_task_lookup_evicts_cached_task_when_persisted_cleanup_marker_appears(
    viewer_client, monkeypatch
):

    task_id = "task-stale"
    with viewer.http_helpers.DATA_TASKS_LOCK:
        viewer.http_helpers.DATA_TASKS[task_id] = {
            "id": task_id,
            "kind": "data",
            "source": "yfinance",
            "status": "running",
        }

    monkeypatch.setattr(
        viewer.http_helpers,
        "get_background_task_record",
        lambda _task_id: {
            "id": task_id,
            "type": "data",
            "status": "cleanup_pending",
            "config_json": {"coalesced_cleanup_pending": True},
        },
    )
    delete_attempts: list[str] = []
    monkeypatch.setattr(
        viewer.http_helpers,
        "delete_background_task_record",
        lambda value: delete_attempts.append(value) or True,
    )

    assert viewer.http_helpers._get_task(task_id) is None
    assert delete_attempts == [task_id]
    assert task_id not in viewer.http_helpers.DATA_TASKS


def test_task_snapshot_hides_cached_task_when_cleanup_marker_appears(
    viewer_client, monkeypatch
):

    task_id = "task-stale-snapshot"
    with viewer.http_helpers.DATA_TASKS_LOCK:
        viewer.http_helpers.DATA_TASKS[task_id] = {
            "id": task_id,
            "kind": "data",
            "source": "yfinance",
            "status": "running",
        }

    monkeypatch.setattr(
        viewer.http_helpers,
        "get_background_task_record",
        lambda _task_id: {
            "id": task_id,
            "type": "data",
            "status": "cleanup_pending",
            "config_json": {"coalesced_cleanup_pending": True},
        },
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "delete_background_task_record",
        lambda _task_id: True,
    )

    assert viewer.http_helpers._snapshot_task(task_id) is None
    assert task_id not in viewer.http_helpers.DATA_TASKS


def test_data_download_accepts_jforex_source_as_pipeline_alias(viewer_client, monkeypatch):
    """The retired "jforex" source spelling routes to the same pipeline command (#488)."""

    captured: dict[str, object] = {}

    def fake_start(task_id: str, cmd: list[str], **kwargs) -> dict:
        captured["task_id"] = task_id
        captured["cmd"] = cmd
        captured.update(kwargs)
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_LEGACY_START_DATA_TASK", fake_start)

    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "jforex",
            "symbols": "EURUSD",
            "timeframes": "h1",
            "price_type": "bid",
            "query_timeout_seconds": 1200,
        },
    )

    assert resp.status_code == 200
    cmd = captured["cmd"]
    assert cmd[cmd.index("-m") + 1] == "data_tools.dukascopy"
    assert "update" in cmd
    assert "data_tools.downloaders.jforex_dl" not in cmd
    assert captured["source"] == "dukascopy"


def test_data_download_rejects_invalid_query_timeout_for_jforex(viewer_client):
    response = viewer_client.post(
        "/api/data/download",
        json={
            "source": "jforex",
            "symbols": "EURUSD",
            "timeframes": "h1",
            "query_timeout_seconds": 10,
        },
    )
    too_long = viewer_client.post(
        "/api/data/download",
        json={
            "source": "jforex",
            "symbols": "EURUSD",
            "timeframes": "h1",
            "query_timeout_seconds": 7201,
        },
    )
    assert response.status_code == 400
    assert too_long.status_code == 400
    message = response.json().get("detail", "")
    assert "query_timeout_seconds" in message


def test_data_download_dukascopy_and_jforex_alias_share_pipeline_command(
    viewer_client, monkeypatch
):

    captured: list[dict[str, object]] = []

    def fake_start(task_id: str, cmd: list[str], **kwargs) -> dict:
        payload = {"task_id": task_id, "cmd": cmd}
        payload.update(kwargs)
        captured.append(payload)
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_LEGACY_START_DATA_TASK", fake_start)

    dukascopy_resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD",
            "timeframes": "h1",
            "price_type": "bid",
        },
    )
    assert dukascopy_resp.status_code == 200

    jforex_resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "jforex",
            "symbols": "GBPUSD",
            "timeframes": "h1",
            "price_type": "bid",
        },
    )
    assert jforex_resp.status_code == 200

    assert len(captured) == 2
    assert all("data_tools.dukascopy" in str(payload["cmd"]) for payload in captured)
    assert all(
        "data_tools.downloaders.jforex_dl" not in str(payload["cmd"])
        for payload in captured
    )
    assert captured[0]["source"] == "dukascopy"
    assert captured[1]["source"] == "dukascopy"


def test_data_download_builds_yfinance_command_with_timeframes_and_dates(viewer_client, monkeypatch):

    captured: dict[str, object] = {}

    def fake_start(task_id: str, cmd: list[str], **kwargs) -> dict:
        captured["task_id"] = task_id
        captured["cmd"] = cmd
        captured.update(kwargs)
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_start_data_task", fake_start)

    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "yfinance",
            "symbols": "AAPL,MSFT",
            "timeframes": "1h,1d,1w",
            "start": "2026-01-01",
            "end": "2026-02-01",
        },
    )

    assert resp.status_code == 200
    cmd = captured["cmd"]
    assert "data_tools.downloaders.yfinance_dl" in cmd
    assert "--symbols" in cmd
    assert "--timeframes" in cmd
    assert "--start" in cmd
    assert "--end" in cmd
    assert "AAPL,MSFT" in cmd
    assert "1h,1d,1w" in cmd
    assert captured["source"] == "yfinance"
    assert captured["total_items"] == 6


def test_data_download_builds_huggingface_and_alpaca_commands(viewer_client, monkeypatch):

    captured: list[dict[str, object]] = []

    def fake_start(task_id: str, cmd: list[str], **kwargs) -> dict:
        payload = {"task_id": task_id, "cmd": cmd}
        payload.update(kwargs)
        captured.append(payload)
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_start_data_task", fake_start)

    hf_resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "huggingface",
            "symbols": "AAPL",
            "timeframes": "1m",
            "start": "2025-06-01",
            "end": "2025-07-15",
        },
    )
    assert hf_resp.status_code == 200

    alpaca_resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "alpaca",
            "symbols": "AAPL",
            "timeframes": "1h",
            "start": "2025-07-15",
            "end": "2025-08-01",
        },
    )
    assert alpaca_resp.status_code == 200

    assert len(captured) == 2
    hf_cmd = captured[0]["cmd"]
    alpaca_cmd = captured[1]["cmd"]

    assert "data_tools.downloaders.huggingface_dl" in hf_cmd
    assert "--symbols" in hf_cmd
    assert "--timeframes" in hf_cmd
    assert "--start" in hf_cmd
    assert "--end" in hf_cmd
    assert captured[0]["source"] == "huggingface"

    assert "data_tools.downloaders.alpaca_dl" in alpaca_cmd
    assert "--symbols" in alpaca_cmd
    assert "--timeframes" in alpaca_cmd
    assert "--start" in alpaca_cmd
    assert "--end" in alpaca_cmd
    assert captured[1]["source"] == "alpaca"


def test_auto_download_source_prefers_yfinance_for_non_forex_symbols():
    import viewer.main as viewer_app_module
    from data_tools.auto_download import auto_download_source

    assert viewer_app_module._auto_download_source("AAPL", "1d") == "yfinance"
    assert viewer_app_module._auto_download_source("AAPL", "1h") == "huggingface"
    assert viewer_app_module._auto_download_source("SP500", "1m") == "dukascopy"
    assert viewer_app_module._auto_download_source("NAS100", "15m") == "dukascopy"
    assert viewer_app_module._auto_download_source("US100", "15m") == "dukascopy"
    # The registry now covers the full Dukascopy instrument set, so forex
    # crosses and crypto CFDs route to the pipeline too (#488).
    assert viewer_app_module._auto_download_source("BTC/USD", "1h") == "dukascopy"
    assert viewer_app_module._auto_download_source("EURGBP", "1h") == "dukascopy"
    # Symbols outside the registry still fall through to the generic vendors.
    assert viewer_app_module._auto_download_source("SOLUSD", "1h") == "yfinance"
    assert viewer_app_module._auto_download_source("EURUSD", "1h") == "dukascopy"
    assert auto_download_source("AAPL", "1d") == "yfinance"
    assert auto_download_source("AAPL", "1h") == "huggingface"
    assert auto_download_source("SP500", "1m") == "dukascopy"
    assert auto_download_source("NAS100", "15m") == "dukascopy"
    assert auto_download_source("US100", "15m") == "dukascopy"
    assert auto_download_source("BTC/USD", "1h") == "dukascopy"
    assert auto_download_source("EURUSD", "1h") == "dukascopy"


def test_auto_download_source_plan_splits_us_intraday_range(viewer_client):

    split_plan = viewer.http_helpers._auto_download_source_plan(
        symbol="AAPL",
        timeframe="1h",
        start="2025-06-20",
        end="2025-08-05",
    )
    assert split_plan == [
        {"source": "huggingface", "start": "2025-06-20", "end": "2025-07-31"},
        {"source": "alpaca", "start": "2025-07-01", "end": "2025-08-05"},
    ]

    alpaca_only_plan = viewer.http_helpers._auto_download_source_plan(
        symbol="AAPL",
        timeframe="1h",
        start="2025-08-01",
        end="2025-08-15",
    )
    assert alpaca_only_plan == [
        {"source": "alpaca", "start": "2025-08-01", "end": "2025-08-15"}
    ]


def test_download_missing_ohlcv_data_falls_back_to_yfinance_when_alpaca_credentials_missing(
    viewer_client, monkeypatch
):

    calls: list[dict[str, str | None]] = []

    class _FailingAlpacaDownloader:
        def download(self, **_kwargs):
            raise RuntimeError(
                "Missing Alpaca credentials. Set ALPACA_API_KEY/APCA_API_KEY_ID and "
                "ALPACA_SECRET_KEY/APCA_API_SECRET_KEY."
            )

    class _RecordingYFinanceDownloader:
        def download(self, **kwargs):
            calls.append({key: kwargs.get(key) for key in ("symbol", "timeframe", "start", "end")})

    monkeypatch.setitem(
        sys.modules,
        "data_tools.downloaders.alpaca_dl",
        SimpleNamespace(AlpacaDownloader=_FailingAlpacaDownloader),
    )
    monkeypatch.setitem(
        sys.modules,
        "data_tools.downloaders.yfinance_dl",
        SimpleNamespace(YFinanceDownloader=_RecordingYFinanceDownloader),
    )

    viewer.http_helpers._download_missing_ohlcv_data(
        symbol="AAPL",
        timeframe="1m",
        start="2026-03-31",
        end="2026-04-02",
        source="alpaca",
    )

    assert calls == [
        {
            "symbol": "AAPL",
            "timeframe": "1m",
            "start": "2026-03-31",
            "end": "2026-04-02",
        }
    ]


def test_data_cache_invalidate_endpoint_returns_stats(viewer_client, monkeypatch):

    monkeypatch.setattr(
        viewer.http_helpers.cache_manager,
        "invalidate_cache",
        lambda *_args, **_kwargs: 2,
    )
    monkeypatch.setattr(
        viewer.http_helpers.cache_manager,
        "get_cache_stats",
        lambda: {"entries": 0, "invalidations": 2},
    )

    resp = viewer_client.post("/api/data/cache/invalidate?reason=manual")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "ok"
    assert payload["removed_entries"] == 2
    assert payload["reason"] == "manual"
    assert payload["cache_stats"]["entries"] == 0


def test_data_overview_uses_cached_catalog_entries(viewer_client, monkeypatch):

    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_catalog_ohlcv_entries",
        lambda: [
            {
                "path": "/tmp/ohlcv/test_source/etf/SPY/1d.parquet",
                "symbol": "SPY",
                "timeframe": "1d",
                "source": "test_source",
                "size_bytes": 1024,
                "start": "2024-01-02",
                "end": "2024-02-09",
            }
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers.cache_manager,
        "get_overview_metadata",
        lambda *_args, **_kwargs: {"summary": {"total_datasets": 1}},
    )

    response = viewer_client.get("/api/data/overview")
    assert response.status_code == 200
    categories = {item["name"]: item for item in response.json()["categories"]}
    assert categories["ETFs"]["file_count"] == 1
    assert categories["ETFs"]["start"] == "2024-01-02"
    assert categories["ETFs"]["end"] == "2024-02-09"


def test_data_views_normalize_timeframe_aliases_in_catalog(viewer_client, tmp_path):
    catalog = {
        "ohlcv": [
            {
                "path": str(tmp_path / "ohlcv" / "test_source" / "forex" / "EURUSD" / "m1.parquet"),
                "symbol": "EURUSD",
                "timeframe": "m1",
                "source": "test_source",
                "size_bytes": 1000,
                "start": "2024-01-01",
                "end": "2024-01-10",
            },
            {
                "path": str(tmp_path / "ohlcv" / "test_source" / "forex" / "EURUSD" / "1m.parquet"),
                "symbol": "EURUSD",
                "timeframe": "1m",
                "source": "test_source",
                "size_bytes": 1200,
                "start": "2024-01-11",
                "end": "2024-01-20",
            },
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    overview_resp = viewer_client.get("/api/data/overview")
    assert overview_resp.status_code == 200
    categories = {item["name"]: item for item in overview_resp.json()["categories"]}
    assert categories["Forex"]["file_count"] == 1
    assert categories["Forex"]["start"] == "2024-01-01"
    assert categories["Forex"]["end"] == "2024-01-20"

    details_resp = viewer_client.get("/api/data/category/Forex")
    assert details_resp.status_code == 200
    symbols = details_resp.json()["symbols"]
    assert len(symbols) == 1
    assert symbols[0]["symbol"] == "EURUSD"
    assert symbols[0]["timeframe"] == "1m"
    assert symbols[0]["file_count"] == 2


def test_list_symbols_reuses_precomputed_data_views(viewer_client, monkeypatch):

    viewer.http_helpers._invalidate_data_views_cache()

    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_catalog_ohlcv_entries",
        lambda: [
            {
                "path": "/tmp/ohlcv/test_source/equity/US/AAPL/1d.parquet",
                "symbol": "AAPL",
                "timeframe": "1d",
                "source": "test_source",
                "asset_class": "equity",
                "size_bytes": 2048,
                "start": "2024-01-01",
                "end": "2024-02-01",
            },
            {
                "path": "/tmp/ohlcv/test_source/equity/US/AAPL/1h.parquet",
                "symbol": "AAPL",
                "timeframe": "1h",
                "source": "test_source",
                "asset_class": "equity",
                "size_bytes": 1024,
                "start": "2024-01-01",
                "end": "2024-02-01",
            },
        ],
    )

    response_1 = viewer_client.get("/api/symbols")
    assert response_1.status_code == 200
    payload_1 = response_1.json()
    assert payload_1["symbols"] == ["AAPL"]
    assert payload_1["categories"]["equity"] == ["AAPL"]

    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_catalog_ohlcv_entries",
        lambda: (_ for _ in ()).throw(
            AssertionError("_cached_catalog_ohlcv_entries should not run when data views are cached")
        ),
    )

    response_2 = viewer_client.get("/api/symbols")
    assert response_2.status_code == 200
    assert response_2.json() == payload_1


def test_data_tasks_list_and_controls(viewer_client, tmp_path):

    task_id = "controllable-task"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("✅ step complete\n", encoding="utf-8")
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="Download EURUSD tick",
        description="Dukascopy download for EURUSD tick data.",
        kind="data",
        source="dukascopy",
        total_items=1,
        log_file=log_file,
        control_mode="thread",
        supports_control=True,
    )
    viewer.http_helpers._set_task_status(task_id, "running")

    list_resp = viewer_client.get("/api/data/tasks")
    assert list_resp.status_code == 200
    tasks = list_resp.json()["tasks"]
    listed = next(item for item in tasks if item["id"] == task_id)
    assert listed["progress"]["completed"] == 1
    assert listed["can_pause"] is True
    assert listed["category"] == "download"
    assert isinstance(listed["elapsed_seconds"], int)
    assert listed["eta_seconds"] is None

    pause_resp = viewer_client.post(f"/api/data/tasks/{task_id}/pause")
    assert pause_resp.status_code == 200
    assert viewer.http_helpers.DATA_TASKS[task_id]["pause_event"].is_set()
    assert pause_resp.json()["status"] == "paused"

    resume_resp = viewer_client.post(f"/api/data/tasks/{task_id}/resume")
    assert resume_resp.status_code == 200
    assert not viewer.http_helpers.DATA_TASKS[task_id]["pause_event"].is_set()
    assert resume_resp.json()["status"] == "running"

    cancel_resp = viewer_client.post(f"/api/data/tasks/{task_id}/cancel")
    assert cancel_resp.status_code == 200
    assert viewer.http_helpers.DATA_TASKS[task_id]["stop_event"].is_set()
    assert cancel_resp.json()["status"] == "cancelled"


def test_tasks_alias_returns_enriched_fields(viewer_client, tmp_path):

    task_id = "alias-fields-task"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="Optimize SMA window",
        description="Optimization task",
        kind="optimization",
        source="optuna",
        total_items=4,
        log_file=log_file,
        control_mode="thread",
        supports_control=False,
    )
    viewer.http_helpers._set_task_status(task_id, "running")
    viewer.http_helpers._update_task_progress(
        task_id,
        percent=25.0,
        current="Trial 1/4",
        total=4,
    )

    response = viewer_client.get("/api/tasks")
    assert response.status_code == 200
    listed = next(item for item in response.json()["tasks"] if item["id"] == task_id)
    assert "created_at" in listed
    assert "started_at" in listed
    assert "completed_at" in listed
    assert "progress_percent" in listed
    assert "progress_message" in listed
    assert "eta_seconds" in listed
    assert "elapsed_seconds" in listed
    assert "category" in listed
    assert "error_message" in listed
    assert listed["progress_percent"] == 25.0
    assert listed["progress_message"] == "Trial 1/4"
    assert listed["category"] == "optimization"
    assert listed["error_message"] is None


def test_data_tasks_running_eta_is_exposed(viewer_client, tmp_path):

    task_id = "running-eta-task"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="Download GBPUSD h1",
        description="Long-running download.",
        kind="data",
        source="dukascopy",
        total_items=10,
        log_file=log_file,
        control_mode="thread",
        supports_control=True,
    )
    viewer.http_helpers._set_task_status(task_id, "running")
    viewer.http_helpers._update_task_progress(
        task_id,
        percent=40.0,
        current="Downloading chunk 4/10",
        total=10,
    )
    viewer.http_helpers._update_task_fields(
        task_id,
        started_at="2026-03-27T10:00:00+00:00",
    )

    list_resp = viewer_client.get("/api/data/tasks")
    assert list_resp.status_code == 200
    listed = next(item for item in list_resp.json()["tasks"] if item["id"] == task_id)
    assert listed["status"] == "running"
    assert listed["category"] == "download"
    assert listed["elapsed_seconds"] is not None
    assert listed["eta_seconds"] is not None
    assert listed["eta_seconds"] >= 0


def test_failed_task_can_restart(viewer_client, tmp_path):

    task_id = "failed-task"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="Download EURUSD",
        description="Should be retryable.",
        kind="data",
        source="dukascopy",
        total_items=2,
        log_file=log_file,
        control_mode="thread",
        supports_control=True,
    )
    viewer.http_helpers._mark_task_finished(task_id, status="failed", returncode=1, error="network")

    list_resp = viewer_client.get("/api/data/tasks")
    assert list_resp.status_code == 200
    listed = next(item for item in list_resp.json()["tasks"] if item["id"] == task_id)
    assert listed["status"] == "failed"
    assert listed["can_restart"] is True

    restart_resp = viewer_client.post(f"/api/data/tasks/{task_id}/restart")
    assert restart_resp.status_code == 200
    restarted = restart_resp.json()
    assert restarted["status"] == "manual_required"
    assert restarted["can_restart"] is False


def test_failed_jforex_task_restart_marks_interrupted(viewer_client, tmp_path):

    task_id = "failed-jforex"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="JForex download",
        description="Manual restart required.",
        kind="data",
        source="jforex",
        total_items=1,
        log_file=log_file,
        control_mode="thread",
        supports_control=True,
    )
    viewer.http_helpers._update_task_fields(task_id, downloader="jforex")
    viewer.http_helpers._mark_task_finished(
        task_id, status="failed", returncode=1, error="jforex error"
    )

    restart_resp = viewer_client.post(f"/api/data/tasks/{task_id}/restart")
    assert restart_resp.status_code == 200
    payload = restart_resp.json()
    assert payload["status"] == "manual_required"
    assert payload["can_restart"] is False
    assert payload["progress"]["failed"] >= 1


def test_backtest_restart_reads_run_backtest_off_router_module(
    viewer_client, tmp_path, monkeypatch
):
    """The restart path resolves ``run_backtest`` on ``viewer.routers.backtests``
    at call time, so a monkeypatch on the owner module propagates. A
    from-import copy would bind the original at import time and silently keep
    calling it."""
    task_id = "failed-backtest-task"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="Backtest restart",
        description="Restart must observe a patched run_backtest.",
        kind="backtest",
        source="backtest",
        total_items=1,
        log_file=log_file,
        control_mode="thread",
        supports_control=False,
    )
    viewer.http_helpers._mark_task_finished(
        task_id, status="failed", returncode=1, error="boom"
    )

    record = {
        "id": task_id,
        "type": "backtest",
        "status": "failed",
        "config_json": {
            "task_spec": {
                "version": 1,
                "kind": "backtest",
                "operation": "run",
                "parameters": {
                    "strategy": "demo",
                    "engine": "native",
                    "symbols": ["AAPL"],
                    "timeframe": "1d",
                    "capital": 100000,
                },
            }
        },
    }
    monkeypatch.setattr(
        viewer.http_helpers, "get_background_task_record", lambda _task_id: record
    )
    monkeypatch.setattr(
        viewer.http_helpers, "upsert_background_task_record", lambda **_kwargs: None
    )

    def fake_run_backtest(_request):
        return {"task_id": "task-restarted"}

    monkeypatch.setattr(viewer.routers.backtests, "run_backtest", fake_run_backtest)
    captured: list = []
    monkeypatch.setattr(
        viewer.http_helpers,
        "_run_backtest_sync",
        lambda runner, request: captured.append((runner, request))
        or {"task_id": "task-restarted"},
    )

    response = viewer_client.post(f"/api/data/tasks/{task_id}/restart")

    assert response.status_code == 200
    assert captured and captured[0][0] is fake_run_backtest


def test_data_task_delete_removes_finished_task(viewer_client, tmp_path):

    task_id = "finished-task"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("Done.\n")
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="Completed download",
        description="Finished task",
        kind="data",
        source="dukascopy",
        total_items=1,
        log_file=log_file,
        control_mode="thread",
        supports_control=True,
    )
    viewer.http_helpers._set_task_status(task_id, "completed")

    resp = viewer_client.delete(f"/api/data/tasks/{task_id}")

    assert resp.status_code == 200
    assert resp.json() == {"task_id": task_id, "status": "deleted"}
    assert task_id not in viewer.http_helpers.DATA_TASKS


def test_data_task_delete_rejects_active_task(viewer_client, tmp_path):

    task_id = "active-task"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    viewer.http_helpers.DATA_TASKS[task_id] = viewer.http_helpers._create_task_record(
        task_id,
        name="Running download",
        description="Still active",
        kind="data",
        source="dukascopy",
        total_items=1,
        log_file=log_file,
        control_mode="thread",
        supports_control=True,
    )
    viewer.http_helpers._set_task_status(task_id, "running")

    resp = viewer_client.delete(f"/api/data/tasks/{task_id}")

    assert resp.status_code == 409
    message = resp.json().get("error") or resp.json().get("detail", "")
    assert "can be removed" in message
    assert task_id in viewer.http_helpers.DATA_TASKS


def test_data_task_logs_endpoint_returns_empty_logs_when_file_missing(
    viewer_client, tmp_path, monkeypatch
):

    task_id = "missing-log"
    viewer.http_helpers.DATA_TASKS[task_id] = {
        "status": "running",
        "log_file": str(tmp_path / "logs" / "tasks" / f"task_{task_id}.log"),
    }
    monkeypatch.setattr(
        viewer.http_helpers,
        "get_background_task_record",
        lambda _task_id: {"id": task_id, "type": "data", "status": "running", "config_json": {}},
    )

    resp = viewer_client.get(f"/api/data/tasks/{task_id}/logs")

    assert resp.status_code == 200
    assert resp.json() == {"logs": "", "status": "running"}


def test_data_task_logs_endpoint_returns_full_logs(viewer_client, tmp_path, monkeypatch):

    task_id = "completed-log"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("[2026-03-04 10:00:00] Starting download...\nDone.\n")
    viewer.http_helpers.DATA_TASKS[task_id] = {
        "status": "completed",
        "log_file": str(log_file),
    }
    monkeypatch.setattr(
        viewer.http_helpers,
        "get_background_task_record",
        lambda _task_id: {"id": task_id, "type": "data", "status": "completed", "config_json": {}},
    )

    resp = viewer_client.get(f"/api/data/tasks/{task_id}/logs")

    assert resp.status_code == 200
    assert resp.json() == {
        "logs": "[2026-03-04 10:00:00] Starting download...\nDone.\n",
        "status": "completed",
    }


def test_data_task_logs_endpoint_bounds_and_redacts_output(
    viewer_client, tmp_path, monkeypatch
):

    task_id = "bounded-log"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        ("x" * 70000) + "Authorization: Bearer endpoint-secret\n",
        encoding="utf-8",
    )
    viewer.http_helpers.DATA_TASKS[task_id] = {
        "status": "running",
        "log_file": str(log_file),
    }
    monkeypatch.setattr(
        viewer.http_helpers,
        "get_background_task_record",
        lambda _task_id: {"id": task_id, "type": "data", "status": "running", "config_json": {}},
    )

    response = viewer_client.get(f"/api/data/tasks/{task_id}/logs")

    assert response.status_code == 200
    logs = response.json()["logs"]
    assert len(logs.encode("utf-8")) <= 64 * 1024
    assert "endpoint-secret" not in logs
    assert "Bearer [Filtered]" in logs


def test_task_log_writer_redacts_before_persisting():
    from viewer import core

    handle = StringIO()
    core._write_task_log_line(
        handle,
        "task-redact",
        "secret_key=task-secret Authorization: Basic task-auth-secret",
        stream="stdout",
    )

    persisted = handle.getvalue()
    assert "task-secret" not in persisted
    assert "task-auth-secret" not in persisted
    assert "Basic [Filtered]" in persisted


def test_service_payload_redacts_structured_secrets():

    service = SimpleNamespace(
        id="service-redact",
        name="Service",
        type=SimpleNamespace(value="scheduled_job"),
        status=SimpleNamespace(value="running"),
        config={
            "secret_key": "service-secret",
            "app_secret": "service-app-secret",
            "safe": "visible",
        },
        last_activity=None,
        last_attempt_at=None,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    payload = viewer.routers.services._serialize_service_payload(service)

    assert payload["config"]["secret_key"] == "[Filtered]"
    assert payload["config"]["app_secret"] == "[Filtered]"
    assert payload["config"]["safe"] == "visible"


def test_data_task_logs_rejects_syntactically_valid_unknown_task(viewer_client, tmp_path):
    task_id = "unknown-log"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("secret\n")

    response = viewer_client.get(f"/api/data/tasks/{task_id}/logs")

    assert response.status_code == 404
    assert "secret" not in response.text


def test_task_log_websocket_rejects_unknown_task_identity(viewer_client, tmp_path):
    task_id = "unknown-ws-log"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("secret\n")

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with viewer_client.websocket_connect(f"/ws/tasks/{task_id}") as websocket:
            websocket.receive_text()

    assert exc_info.value.code == 1008


def test_start_data_task_writes_task_logs_and_refreshes_catalog(
    viewer_client, monkeypatch, tmp_path
):
    import viewer.main as viewer_app_module

    refresh_calls: list[str] = []
    routed_logs: list[str] = []

    def fake_refresh() -> None:
        refresh_calls.append("refreshed")

    def fake_info(message: str, *args, **kwargs) -> None:
        routed_logs.append(message % args if args else message)

    monkeypatch.setattr(viewer.core, "_refresh_catalog", fake_refresh)
    monkeypatch.setattr(viewer.core.logger, "info", fake_info)

    task_id = "streamed-task"
    viewer.http_helpers._start_data_task(
        task_id,
        [
            sys.executable,
            "-u",
            "-c",
            "import sys; print('stdout line'); print('stderr line', file=sys.stderr)",
        ],
        total_items=1,
    )

    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed"
    assert Path(task["log_file"]).parent == tmp_path / "logs" / "tasks"
    assert task["pause_event"].is_set() is False
    assert task["stop_event"].is_set() is False
    assert task["progress"] == 100.0
    log_text = Path(task["log_file"]).read_text()
    assert "Starting command:" in log_text
    assert "stdout line" in log_text
    assert "stderr line" in log_text
    assert "Refreshing catalog..." in log_text
    assert refresh_calls == ["refreshed"]
    assert any("stdout line" in line for line in routed_logs)
    assert any("stderr line" in line for line in routed_logs)


def test_optimization_run_starts_background_task(viewer_client, monkeypatch, tmp_path):
    import viewer.main as viewer_app_module

    captured: dict[str, object] = {}

    def fake_execute(config, progress_callback=None):
        captured["config"] = config
        output_path = tmp_path / "optimizations" / "opt_base-demo_20260311_100000.json"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "id": "opt_base-demo_20260311_100000",
            "file": output_path.name,
            "created_at": "2026-03-11T10:00:00+00:00",
            "base_backtest_id": config.base_backtest_id,
            "target_metric": config.target_metric,
            "best_params": {"window": 10},
            "effective_best_parameters": {"window": 10, "fixed": 3},
            "train_period": {
                "start": "2024-01-01T00:00:00+00:00",
                "end": "2024-01-07T23:59:59+00:00",
            },
            "test_period": {
                "start": "2024-01-08T00:00:00+00:00",
                "end": "2024-01-10T23:59:59+00:00",
            },
            "train_stats": {"sharpe_ratio": 1.5},
            "test_stats": {"sharpe_ratio": 1.1},
            "top_trials": [],
        }
        output_path.write_text(json.dumps(payload), encoding="utf-8")
        if progress_callback is not None:
            progress_callback(50.0, "✅ Trial 1/2 (sharpe=1.500000) params={'window': 10}")
            progress_callback(100.0, f"Optimization finished: {output_path.name}")
        return payload

    monkeypatch.setattr(viewer.routers.optimizations, "execute_optimization", fake_execute)

    resp = viewer_client.post(
        "/api/optimizations/run",
        json={
            "base_backtest_id": "base-demo",
            "target_metric": "sharpe",
            "n_trials": 2,
            "train_split_pct": 0.7,
            "parameter_ranges": {
                "window": {"type": "int", "min": 5, "max": 10, "step": 1},
            },
        },
    )

    assert resp.status_code == 202
    run_payload = resp.json()
    assert run_payload["task_id"] == run_payload["job_id"]
    job_id = run_payload["job_id"]

    task = _wait_for_viewer_task(viewer_app_module, job_id)
    assert task["status"] == "completed"
    assert task["kind"] == "optimization"
    assert task["optimization_id"] == "opt_base-demo_20260311_100000"
    assert task["optimization_file"] == "opt_base-demo_20260311_100000.json"
    assert task["progress"] == 100.0
    assert captured["config"].base_backtest_id == "base-demo"

    log_text = Path(task["log_file"]).read_text(encoding="utf-8")
    assert "Starting optimization for base-demo" in log_text
    assert "✅ Trial 1/2" in log_text
    assert "Optimization saved to opt_base-demo_20260311_100000.json" in log_text


def test_optimization_run_rejects_train_split_above_max_before_queueing(viewer_client, monkeypatch):

    monkeypatch.setattr(
        viewer.http_helpers.threading,
        "Thread",
        lambda *args, **kwargs: SimpleNamespace(start=lambda: None),
    )

    response = viewer_client.post(
        "/api/optimizations/run",
        json={
            "base_backtest_id": "base-demo",
            "target_metric": "sharpe",
            "n_trials": 2,
            "train_split_pct": 0.96,
            "parameter_ranges": {
                "window": {"type": "int", "min": 5, "max": 10, "step": 1},
            },
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "Invalid optimization payload"
    assert response.json()["detail"]["details"][0]["loc"] == ["train_split_pct"]
    assert viewer.http_helpers.DATA_TASKS == {}


def test_optimization_run_rejects_unsafe_base_backtest_id(viewer_client, monkeypatch):
    """#666: the id lands in the optimization output filename, so a
    traversal-shaped id is a 400 at the API, not a task that fails later."""

    monkeypatch.setattr(
        viewer.http_helpers.threading,
        "Thread",
        lambda *args, **kwargs: SimpleNamespace(start=lambda: None),
    )

    response = viewer_client.post(
        "/api/optimizations/run",
        json={
            "base_backtest_id": "a/b",
            "target_metric": "sharpe",
            "n_trials": 2,
            "parameter_ranges": {
                "window": {"type": "int", "min": 5, "max": 10, "step": 1},
            },
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "Invalid optimization payload"
    assert viewer.http_helpers.DATA_TASKS == {}


def test_backtest_run_registers_task_manager_progress(viewer_client, monkeypatch, tmp_path):
    import viewer.main as viewer_app_module

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    strategy_file = strategies_dir / "demo_strategy.py"
    strategy_file.write_text("class DemoStrategy:\n    pass\n", encoding="utf-8")

    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.core, "STRATEGIES_DIR", viewer.http_helpers.STRATEGIES_DIR)

    expected_output = tmp_path / "backtests" / "demo_20260101_120000.trades.json"
    expected_output.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)
    monkeypatch.setattr(viewer.http_helpers, "_ensure_backtest_data_availability", lambda **kwargs: [])

    def fake_popen(cmd, *args, **kwargs):
        assert cmd[:4] == [sys.executable, "-u", "-m", "runner.cli"]
        assert "--progress-stdout" in cmd
        return _ImmediateExitProc(
            [
                '{"message":"Auto-detected date range: 2024-01-01 to 2024-12-31"}\n',
                "PROGRESS:5.00:Loading market data...\n",
                '{"message":"Running backtest: engine=native, strategy=demo, symbols=[\\"AAPL\\"]"}\n',
                "PROGRESS:25.00:Running strategy: 2500/10000 bars (25%)\n",
                '{"message":"Result: 5 trades, total PnL: $123.45"}\n',
                "PROGRESS:95.00:Saving results...\n",
                json.dumps({"message": f"Saved to: {expected_output}"}) + "\n",
                "PROGRESS:100.00:Completed - 5 trades found\n",
            ]
        )

    monkeypatch.setattr(viewer.http_helpers.subprocess, "Popen", fake_popen)

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy.py",
            "engine": "native",
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "capital": 100000,
            "parameters": {"window": 10},
        },
    )

    assert response.status_code == 202
    payload = response.json()
    assert payload["task_id"] == payload["job_id"]
    assert payload["status"] == "queued"
    task_id = payload["task_id"]

    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["kind"] == "backtest"
    assert task["status"] == "completed"
    assert task["progress"] == 100.0
    assert task["result"]["output_path"] == str(expected_output)
    assert task["result"]["backtest_id"] == expected_output.stem.replace(".trades", "")

    list_resp = viewer_client.get("/api/data/tasks")
    assert list_resp.status_code == 200
    listed_tasks = list_resp.json()["tasks"]
    listed = next(item for item in listed_tasks if item["id"] == task_id)
    assert listed["kind"] == "backtest"
    assert listed["progress"]["percent"] == 100.0
    assert listed["progress"]["current"]

    status_resp = viewer_client.get(f"/api/backtests/run/{task_id}/status")
    assert status_resp.status_code == 200
    status_payload = status_resp.json()
    assert status_payload["task_id"] == task_id
    assert status_payload["job_id"] == task_id
    assert status_payload["status"] == "completed"
    assert status_payload["result"]["output_path"] == str(expected_output)

    log_text = Path(task["log_file"]).read_text(encoding="utf-8")
    assert "Loading market data..." in log_text
    assert "Running backtest... 45%" in log_text
    assert "Running backtest... 58%" in log_text
    assert "Running backtest... " in log_text
    assert "Processing trades..." in log_text
    assert "Saving results..." in log_text
    assert "Completed - " in log_text


def _viewer_backtest_dispatch_setup(
    monkeypatch,
    tmp_path,
    *,
    symbols: list[str],
    spec_sink: list[dict] | None = None,
    spec_paths: list[Path] | None = None,
):
    """Shared fixture for the #556 dispatch tests: a registry strategy, a
    two-sided store for each symbol, and a Popen double capturing the child
    command."""
    data_dir = tmp_path / "data"
    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "demo_strategy"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "demo_strategy.py").write_text(
        "STRATEGY_META = {'name': 'demo_strategy', 'parameters': {}}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.core, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", data_dir)
    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)
    monkeypatch.setattr(
        viewer.http_helpers, "_ensure_backtest_data_availability", lambda **kwargs: []
    )

    two_sided = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=600))
    for symbol in symbols:
        _write_store_ohlcv(data_dir, "viewersrc", symbol, "1h", two_sided)

    captured_cmd: list[str] = []
    saved_line = json.dumps({"message": f"Saved to: {tmp_path}/out.trades.json"}) + "\n"

    def fake_popen(cmd, *args, **kwargs):
        captured_cmd.extend(cmd)
        if spec_sink is not None and "--spec" in cmd:
            spec_path = Path(cmd[cmd.index("--spec") + 1])
            if spec_paths is not None:
                spec_paths.append(spec_path)
            spec_sink.append(json.loads(spec_path.read_text(encoding="utf-8")))
        return _ImmediateExitProc([saved_line, "PROGRESS:100.00:Completed\n"])

    monkeypatch.setattr(viewer.http_helpers.subprocess, "Popen", fake_popen)
    return viewer.http_helpers, captured_cmd


def test_backtest_run_dispatches_spec_expressible_request_to_job_viewer(
    viewer_client, monkeypatch, tmp_path
):
    """#556: a request a ``JobSpec`` can express dispatches to
    ``python -m runner.job_viewer run --spec …``; anything else keeps
    ``runner.cli run``."""
    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch, tmp_path, symbols=["PARITY"]
    )

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 100000,
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert captured_cmd[:4] == [sys.executable, "-u", "-m", "runner.job_viewer"]
    assert "--spec" in captured_cmd
    assert "--progress-stdout" in captured_cmd


def test_backtest_run_spec_payload_covers_every_request_knob(
    viewer_client, monkeypatch, tmp_path
):
    """#556: the ``--spec`` file the viewer writes must carry every request
    knob. Reading it inside the Popen double proves the payload before the
    task's ``finally`` cleanup deletes the temp file."""
    captured_specs: list[dict] = []
    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch, tmp_path, symbols=["PARITY"], spec_sink=captured_specs
    )

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 250000,
            "risk_per_trade_pct": 0.01,
            "max_position_pct": 0.7,
            "max_leverage": 3.0,
            "modeling_resolution": "open_close",
            "parameters": {
                "fast_length": 7,
                "slow_length": 33,
                "fee_rate": 0.001,
            },
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert captured_cmd[:4] == [sys.executable, "-u", "-m", "runner.job_viewer"]
    assert len(captured_specs) == 1

    spec = captured_specs[0]
    assert spec["strategy"] == "demo_strategy"
    assert spec["engine"] == "platform"
    assert spec["symbols"] == ["PARITY"]
    assert spec["timeframes"] == ["1h"]
    assert spec["range"] == {"from": "2024-01-01", "to": "2024-01-20"}
    assert spec["data"]["source"] == "viewersrc"
    assert len(spec["data"]["manifest_sha"]) == 64
    assert spec["fills"] == "bid_ask"
    assert spec["initial_capital"] == 250000
    assert spec["risk_per_trade_pct"] == 0.01
    assert spec["max_position_exposure_pct"] == 0.7
    assert spec["max_leverage"] == 3.0
    assert spec["modeling_resolution"] == "open_close"
    assert spec["params"] == {
        "fast_length": 7,
        "slow_length": 33,
        "fee_rate": 0.001,
    }


def test_backtest_run_cleans_up_temp_spec_file(
    viewer_client, monkeypatch, tmp_path
):
    """#556: the ``delete=False`` temp spec must not outlive the task —
    the ``finally`` in ``_run`` unlinks it once the child exits."""
    captured_specs: list[dict] = []
    spec_paths: list[Path] = []
    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch,
        tmp_path,
        symbols=["PARITY"],
        spec_sink=captured_specs,
        spec_paths=spec_paths,
    )

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 100000,
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert captured_cmd[:4] == [sys.executable, "-u", "-m", "runner.job_viewer"]
    assert len(spec_paths) == 1
    # The unlink runs in the task's ``finally`` right after the status flip;
    # poll briefly so the assertion does not race it.
    deadline = time.monotonic() + 5.0
    while spec_paths[0].exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not spec_paths[0].exists()


def test_backtest_run_spec_gate_runs_after_data_preparation(
    viewer_client, monkeypatch, tmp_path
):
    """#556: dispatch is decided AFTER ``_prepare_backtest_runner_data`` so
    the gate pins the manifest of the store as it stands post-download. A
    dataset that only appears during preparation must still reach
    ``runner.job_viewer`` — deciding earlier would silently keep the
    legacy command for freshly downloaded data."""
    data_dir = tmp_path / "data"
    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch, tmp_path, symbols=[]
    )

    def _download_then_write_store(**kwargs):
        two_sided = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=600))
        _write_store_ohlcv(data_dir, "viewersrc", "PARITY", "1h", two_sided)
        return []

    monkeypatch.setattr(
        viewer.http_helpers,
        "_ensure_backtest_data_availability",
        _download_then_write_store,
    )

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 100000,
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert captured_cmd[:4] == [sys.executable, "-u", "-m", "runner.job_viewer"]
    assert "--spec" in captured_cmd


def test_backtest_run_keeps_cli_fallback_for_intrabar_modeling_resolution(
    viewer_client, monkeypatch, tmp_path
):
    """#556: intrabar modeling needs the legacy path's finer-data download and
    source selection, so the spec gate must decline and keep ``runner.cli``."""
    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch, tmp_path, symbols=["PARITY"]
    )

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 100000,
            "modeling_resolution": "1-lower",
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert captured_cmd[:4] == [sys.executable, "-u", "-m", "runner.cli"]
    assert "--intrabar-resolution" in captured_cmd


def test_backtest_run_keeps_cli_fallback_for_multi_symbol_request(
    viewer_client, monkeypatch, tmp_path
):
    """#556: a spec expands symbols into separate single-symbol jobs, which
    is NOT the shared-capital multi-symbol run the viewer asked for — the
    request must keep ``runner.cli run`` even when data and dates exist."""
    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch, tmp_path, symbols=["PARITY", "OTHER"]
    )

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY", "OTHER"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 100000,
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert captured_cmd[:4] == [sys.executable, "-u", "-m", "runner.cli"]


def _cmd_flag_value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_backtest_run_rejects_data_source(viewer_client, monkeypatch, tmp_path):
    """#556 review: ``data_source`` is accepted by the model but honoured by
    nothing — ``runner.cli run`` has no such flag and data preparation does
    not read it. The API refuses it with 400 instead of queueing a child
    that dies on an unrecognized argument."""
    _viewer_backtest_dispatch_setup(monkeypatch, tmp_path, symbols=["PARITY"])

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "data_source": "duka",
            "start": "2024-01-01",
            "end": "2024-01-20",
        },
    )

    assert response.status_code == 400, response.text
    assert "data_source" in response.json()["detail"]


def test_backtest_run_refuses_full_account_risk_at_the_edge(viewer_client):
    """#556: the API edge keeps the stricter ``risk_per_trade_pct`` bound
    (``lt=1.0``) on purpose — a 100 % risk per trade is refused before the
    handler, so every accepted request is also a valid ``JobSpec``. Pins the
    boundary the public OpenAPI snapshot also carries."""
    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "risk_per_trade_pct": 1.0,
        },
    )

    assert response.status_code == 422, response.text


def test_legacy_command_covers_every_gate_request_field(
    viewer_client, monkeypatch, tmp_path
):
    """#556: the legacy ``runner.cli run`` flag list is the second
    projection of the same request the spec payload projects. Every
    ``ViewerJobSpecRequest`` field must land on a CLI flag, or the two
    dispatch paths silently diverge for that knob. The gate is patched
    to decline so the REAL ``_build_command`` argv is captured."""
    import runner.job_viewer as job_viewer_module
    from runner.job_viewer import ViewerJobSpecRequest

    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch, tmp_path, symbols=["PARITY"]
    )
    monkeypatch.setattr(job_viewer_module, "viewer_job_spec", lambda *a, **k: None)

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 250000,
            "risk_per_trade_pct": 0.01,
            "max_position_pct": 0.7,
            "max_leverage": 3.0,
            "modeling_resolution": "1-lower",
            "parameters": {"fast_length": 7, "slow_length": 33},
            "rules": {"loss_breaker": {}},
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert captured_cmd[:4] == [sys.executable, "-u", "-m", "runner.cli"]

    expected_flags = {
        "strategy_path": "--strategy",
        "engine": "--engine",
        "symbols": "--symbols",
        "timeframe": "--timeframe",
        "start": "--start",
        "end": "--end",
        "capital": "--capital",
        "risk_per_trade_pct": "--risk-pct",
        "max_position_pct": "--max-position-pct",
        "max_leverage": "--max-leverage",
        "modeling_resolution": "--intrabar-resolution",
        "parameters": "--params",
        # #635: the cost fields have no dedicated CLI flag on this path —
        # they are laid into ``--params`` under the engine's cost keys (see
        # ``test_backtest_run_cost_fields_reach_both_dispatch_paths``).
        "fees": "--params",
        "slippage": "--params",
        "slippage_bps": "--params",
        "slippage_default_bps": "--params",
        # #431: the rule set rides ``--rules`` as the validated JSON object.
        "rules": "--rules",
    }
    fields = set(ViewerJobSpecRequest.__dataclass_fields__)
    assert set(expected_flags) == fields, (
        "ViewerJobSpecRequest fields missing from the legacy-flag parity "
        f"map: {sorted(fields - set(expected_flags))}"
    )
    for flag in expected_flags.values():
        assert flag in captured_cmd, f"legacy command dropped {flag}: {captured_cmd}"

    assert _cmd_flag_value(captured_cmd, "--engine") == "native"
    assert _cmd_flag_value(captured_cmd, "--timeframe") == "1h"
    # ``runner.cli run`` has no --data-source flag; the API rejects the
    # field before dispatch, so the legacy command must never carry it.
    assert "--data-source" not in captured_cmd
    assert _cmd_flag_value(captured_cmd, "--start") == "2024-01-01"
    assert _cmd_flag_value(captured_cmd, "--end") == "2024-01-20"
    assert float(_cmd_flag_value(captured_cmd, "--capital")) == 250000
    assert float(_cmd_flag_value(captured_cmd, "--risk-pct")) == 0.01
    assert float(_cmd_flag_value(captured_cmd, "--max-position-pct")) == 0.7
    assert float(_cmd_flag_value(captured_cmd, "--max-leverage")) == 3.0
    assert _cmd_flag_value(captured_cmd, "--intrabar-resolution") == "1-lower"
    assert "PARITY" in captured_cmd[captured_cmd.index("--symbols") + 1 :]
    assert json.loads(_cmd_flag_value(captured_cmd, "--params")) == {
        "fast_length": 7,
        "slow_length": 33,
    }


#: Two complete, engine-valid cost declarations. Between them every cost
#: field is set; one declaration cannot set both ``slippage_bps`` and
#: ``slippage_default_bps`` (the engine refuses the fallback as dead).
_RUN_COST_BODIES = [
    {
        "fees": {"rate": 0.001, "flat_per_trade": 0.5},
        "slippage": "bps",
        "slippage_bps": 5.0,
    },
    {
        "fees": {"rate": 0.001, "flat_per_trade": 0.5},
        "slippage": "spread",
        "slippage_default_bps": 2.0,
    },
]
_COST_FIELDS = ("fees", "slippage", "slippage_bps", "slippage_default_bps")


def _cost_engine_params(body):
    """The ``--params`` keys one cost declaration resolves to."""
    params = {
        "fee_rate": body["fees"]["rate"],
        "fee_flat_per_trade": body["fees"]["flat_per_trade"],
    }
    params.update({key: body[key] for key in _COST_FIELDS[1:] if key in body})
    return params


def _post_cost_run(viewer_client, monkeypatch, tmp_path, *, symbols, body):
    spec_sink: list[dict] = []
    viewer_app_module, captured_cmd = _viewer_backtest_dispatch_setup(
        monkeypatch, tmp_path, symbols=symbols, spec_sink=spec_sink
    )
    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": symbols,
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            "capital": 100000,
            **body,
        },
    )
    assert response.status_code == 202, response.text
    task = _wait_for_viewer_task(viewer_app_module, response.json()["task_id"])
    assert task["status"] == "completed", task.get("error")
    return captured_cmd, spec_sink, viewer_app_module, task


@pytest.mark.parametrize("cost_body", _RUN_COST_BODIES)
def test_backtest_run_cost_fields_reach_both_dispatch_paths(
    viewer_client, monkeypatch, tmp_path, cost_body
):
    """#635: the explicit cost fields land on the job-spec cost fields on
    the ``runner.job_viewer`` path and on the matching ``--params`` keys on
    the legacy ``runner.cli run`` path, and both resolve the same engine
    parameters."""
    from runner import job as job_module
    from runner.engines.base import resolve_strategy_parameters

    # Spec-expressible: one symbol.
    spec_cmd, specs, _app, _task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path / "spec",
        symbols=["PARITY"],
        body={"parameters": {"fast_length": 7}, **cost_body},
    )
    assert spec_cmd[:4] == [sys.executable, "-u", "-m", "runner.job_viewer"]
    spec = specs[0]
    for key in _COST_FIELDS:
        assert spec[key] == cost_body.get(key)
    # Costs ride the dedicated spec fields; ``params`` stays the strategy's.
    assert spec["params"] == {"fast_length": 7}

    # Legacy: two symbols are not spec-expressible.
    legacy_cmd, legacy_specs, _app, _task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path / "legacy",
        symbols=["PARITY", "OTHER"],
        body={"parameters": {"fast_length": 7}, **cost_body},
    )
    assert legacy_cmd[:4] == [sys.executable, "-u", "-m", "runner.cli"]
    assert not legacy_specs
    legacy_params = json.loads(_cmd_flag_value(legacy_cmd, "--params"))
    assert legacy_params == {"fast_length": 7, **_cost_engine_params(cost_body)}

    job = job_module.expand_jobs(JobSpec.model_validate(spec))[0]
    strategy_path = tmp_path / "spec" / "strategies" / "demo_strategy" / "demo_strategy.py"
    assert job_module._engine_parameters(job, strategy_path) == resolve_strategy_parameters(
        strategy_path, legacy_params
    )


def test_backtest_run_without_cost_fields_keeps_params_and_spec_unchanged(
    viewer_client, monkeypatch, tmp_path
):
    """#635 default differential: with the new fields omitted, a cost key in
    ``parameters`` still rides verbatim on both paths and the emitted spec
    carries no cost declaration — byte-identical to the pre-#635 dispatch."""
    params = {"fast_length": 7, "fee_rate": 0.001}
    spec_cmd, specs, _app, _task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path / "spec",
        symbols=["PARITY"],
        body={"parameters": params},
    )
    assert spec_cmd[:4] == [sys.executable, "-u", "-m", "runner.job_viewer"]
    assert specs[0]["params"] == params
    for key in ("fees", "slippage", "slippage_bps", "slippage_default_bps"):
        assert specs[0][key] is None

    legacy_cmd, _specs, _app, _task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path / "legacy",
        symbols=["PARITY", "OTHER"],
        body={"parameters": params},
    )
    assert legacy_cmd[:4] == [sys.executable, "-u", "-m", "runner.cli"]
    assert json.loads(_cmd_flag_value(legacy_cmd, "--params")) == params
    # No cost flags appear on the legacy command when no cost field is set.
    assert not any(flag.startswith(("--fee", "--slippage")) for flag in legacy_cmd)


@pytest.mark.parametrize("cost_body", _RUN_COST_BODIES)
def test_backtest_run_cost_fields_survive_recovery_round_trip(
    viewer_client, monkeypatch, tmp_path, cost_body
):
    """#635: the task's restart config/spec carries the cost fields so a
    restarted or recovered backtest re-runs with the same declaration."""
    from viewer.tasks import recovery

    _cmd, _specs, _app, task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path,
        symbols=["PARITY"],
        body=cost_body,
    )
    stored = viewer.http_helpers.DATA_TASKS[task["id"]]
    for source in (stored["restart_config"], stored["task_spec"]["parameters"]):
        for key in _COST_FIELDS:
            assert source[key] == cost_body.get(key)
    parsed = recovery.parse_recovery_spec(
        {"task_spec": stored["task_spec"]}, "backtest"
    )
    assert parsed is not None
    request = recovery.backtest_request_from_recovery_spec(parsed)
    for key in _COST_FIELDS:
        assert getattr(request, key) == cost_body.get(key)


_RUN_RULES = {"broker_volume": {"mode": "refuse", "min_volume": 1.0, "volume_step": 1.0}}


def test_backtest_run_rules_reach_both_dispatch_paths(viewer_client, monkeypatch, tmp_path):
    """#431: a viewer rule set lands on the job spec's ``rules`` section on the
    ``runner.job_viewer`` path and on ``--rules`` on the legacy ``runner.cli run``
    path, and both read back as the same validated rule set."""
    from runner.engines.rules import BacktestRuleSet, parse_rules_arg

    expected = BacktestRuleSet.model_validate(_RUN_RULES)

    spec_cmd, specs, _app, _task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path / "spec",
        symbols=["PARITY"],
        body={"rules": _RUN_RULES},
    )
    assert spec_cmd[:4] == [sys.executable, "-u", "-m", "runner.job_viewer"]
    assert JobSpec.model_validate(specs[0]).rules == expected
    assert "--rules" not in spec_cmd

    legacy_cmd, legacy_specs, _app, _task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path / "legacy",
        symbols=["PARITY", "OTHER"],
        body={"rules": _RUN_RULES},
    )
    assert legacy_cmd[:4] == [sys.executable, "-u", "-m", "runner.cli"]
    assert not legacy_specs
    assert parse_rules_arg(_cmd_flag_value(legacy_cmd, "--rules")) == expected


@pytest.mark.parametrize("body", [{}, {"rules": None}, {"rules": {}}])
def test_backtest_run_without_rules_dispatches_rule_free(
    viewer_client, monkeypatch, tmp_path, body
):
    """No rule set (or an empty one) keeps both dispatch paths rule-free."""
    _spec_cmd, specs, _app, _task = _post_cost_run(
        viewer_client, monkeypatch, tmp_path / "spec", symbols=["PARITY"], body=body
    )
    assert specs[0].get("rules") is None
    legacy_cmd, _specs, _app, _task = _post_cost_run(
        viewer_client,
        monkeypatch,
        tmp_path / "legacy",
        symbols=["PARITY", "OTHER"],
        body=body,
    )
    assert "--rules" not in legacy_cmd


def test_backtest_run_rules_survive_recovery_round_trip(viewer_client, monkeypatch, tmp_path):
    """#431: a restarted or recovered backtest re-runs with the same rule set."""
    from runner.engines.rules import BacktestRuleSet
    from viewer.tasks import recovery

    _cmd, _specs, _app, task = _post_cost_run(
        viewer_client, monkeypatch, tmp_path, symbols=["PARITY"], body={"rules": _RUN_RULES}
    )
    stored = viewer.http_helpers.DATA_TASKS[task["id"]]
    expected = BacktestRuleSet.model_validate(_RUN_RULES)
    for source in (stored["restart_config"], stored["task_spec"]["parameters"]):
        assert BacktestRuleSet.model_validate(source["rules"]) == expected
    parsed = recovery.parse_recovery_spec({"task_spec": stored["task_spec"]}, "backtest")
    assert parsed is not None
    assert recovery.backtest_request_from_recovery_spec(parsed).rules == expected


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ({"slippage_bps": -1.0}, "slippage_bps"),
        ({"slippage_default_bps": -0.5}, "slippage_default_bps"),
        ({"fees": {"rate": -0.001}}, "fees"),
        ({"fees": {"flat_per_trade": -1.0}}, "fees"),
        ({"fees": {"commission": 1.0}}, "fees"),
        ({"fees": {}}, "fees"),
        ({"fees": "free"}, "fees"),
        ({"fees": 5}, "fees"),
        ({"slippage": "magic"}, "slippage"),
        ({"slippage_bps": True}, "slippage_bps"),
        ({"slippage": "none", "slippage_bps": 5.0}, "slippage"),
        ({"slippage": "zero", "slippage_bps": 5.0}, "slippage"),
        ({"slippage": "auto", "slippage_bps": 5.0}, "slippage"),
    ],
)
def test_backtest_run_refuses_invalid_cost_fields_with_422(
    viewer_client, monkeypatch, tmp_path, body, needle
):
    _viewer_backtest_dispatch_setup(monkeypatch, tmp_path, symbols=["PARITY"])
    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            **body,
        },
    )
    assert response.status_code == 422, response.text
    assert needle in response.text
    assert viewer.http_helpers.DATA_TASKS == {}


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ({"fees": {"rate": 0.001}, "parameters": {"fee_rate": 0.001}}, "fee_rate"),
        ({"fees": "zero", "parameters": {"fees": "zero"}}, "fees"),
        (
            {"fees": {"rate": 0.001}, "parameters": {"fee_flat_per_trade": 1.0}},
            "fee_flat_per_trade",
        ),
        ({"slippage": "bps", "slippage_bps": 5.0, "parameters": {"slippage": "none"}}, "slippage"),
        ({"slippage_bps": 5.0, "parameters": {"slippage_bps": 3.0}}, "slippage_bps"),
        (
            {"slippage_default_bps": 5.0, "parameters": {"slippage_default_bps": 3.0}},
            "slippage_default_bps",
        ),
    ],
)
def test_backtest_run_refuses_cost_field_conflicting_with_parameters(
    viewer_client, monkeypatch, tmp_path, body, key
):
    """#635: a cost declared both as a field and inside ``parameters`` is
    refused (neither silently wins), even when the values are equal."""
    _viewer_backtest_dispatch_setup(monkeypatch, tmp_path, symbols=["PARITY"])
    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy",
            "engine": "native",
            "symbols": ["PARITY"],
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-20",
            **body,
        },
    )
    assert response.status_code == 422, response.text
    assert key in response.text
    assert "already set in parameters" in response.text
    assert viewer.http_helpers.DATA_TASKS == {}


@pytest.mark.parametrize("field", ["slippage_bps", "slippage_default_bps"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_backtest_run_request_refuses_non_finite_cost_fields(field, bad):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        viewer.http_helpers.BacktestRunRequest(
            strategy="demo", symbols=["AAPL"], **{field: bad}
        )


@pytest.mark.parametrize("key", ["rate", "flat_per_trade"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_backtest_run_request_refuses_non_finite_fee_values(key, bad):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        viewer.http_helpers.BacktestRunRequest(
            strategy="demo", symbols=["AAPL"], fees={key: bad}
        )


@pytest.mark.parametrize("key", ["rate", "flat_per_trade"])
def test_backtest_run_request_refuses_boolean_fee_values(key):
    """``float(True)`` is 1.0: a boolean fee must be refused, never coerced."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="boolean"):
        viewer.http_helpers.BacktestRunRequest(
            strategy="demo", symbols=["AAPL"], fees={key: True}
        )


@pytest.mark.parametrize(
    "fields",
    [
        {"slippage": "none", "slippage_default_bps": 5.0},
        {"slippage": "bps", "slippage_bps": 5.0, "slippage_default_bps": 2.0},
        {"slippage_bps": 5.0, "slippage_default_bps": 2.0},
    ],
)
def test_backtest_run_request_refuses_dead_slippage_fallback(fields):
    """A fallback bps the engine would refuse as dead or contradictory is
    refused at the request, not at engine run time."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="slippage_default_bps"):
        viewer.http_helpers.BacktestRunRequest(
            strategy="demo", symbols=["AAPL"], **fields
        )


def test_backtest_run_request_refuses_a_cost_field_the_parameters_make_invalid():
    """A slippage field next to a DIFFERENT slippage key in ``parameters``
    that the engine refuses is a 422 at the request, not a failed run."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="slippage"):
        viewer.http_helpers.BacktestRunRequest(
            strategy="demo",
            symbols=["AAPL"],
            slippage_bps=5.0,
            parameters={"slippage_default_bps": 3.0},
        )


def test_backtest_run_request_accepts_auto_slippage_before_the_asset_class_is_known():
    """``slippage: auto`` resolves per asset class at run time; the request
    check must not refuse it for lacking a class it cannot know yet."""
    request = viewer.http_helpers.BacktestRunRequest(
        strategy="demo", symbols=["AAPL"], slippage="auto"
    )
    assert request.slippage == "auto"


def test_backtest_run_request_cost_fields_default_to_none():
    request = viewer.http_helpers.BacktestRunRequest(strategy="demo", symbols=["AAPL"])
    assert request.fees is None
    assert request.slippage is None
    assert request.slippage_bps is None
    assert request.slippage_default_bps is None


def test_backtest_run_request_refuses_slippage_bps_without_bps():
    """``slippage: "bps"`` without ``slippage_bps`` has no bps to fix ---
    the engine would silently price DEFAULT_SLIPPAGE_BPS, so the request
    edge must refuse it (#635 cost-declaration parity with the engine)."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="slippage_bps"):
        viewer.http_helpers.BacktestRunRequest(
            strategy="demo", symbols=["AAPL"], slippage="bps"
        )


def test_emit_progress_stdout_round_trips_through_runner_stage_parser(capsys):
    """#556: ``runner.job.emit_progress_stdout`` writes the wire format and
    ``viewer.http_helpers._backtest_runner_stage`` parses it — pin the round trip
    so the two sides cannot drift apart silently."""
    from runner.job import emit_progress_stdout

    emit_progress_stdout(42.5, "Loading markets")
    raw = capsys.readouterr().out.strip().splitlines()[-1]
    assert raw == "PROGRESS:42.50:Loading markets"
    parsed = viewer.http_helpers._backtest_runner_log_message(raw)
    stage = viewer.http_helpers._backtest_runner_stage(parsed)
    assert stage is not None
    percent, _message = stage
    assert percent == pytest.approx(45.0 + 42.5 * 0.55)


def test_job_spec_request_covers_every_backtest_run_request_field():
    """#556: ``ViewerJobSpecRequest`` is a hand-copied projection of
    ``BacktestRunRequest`` — a new payload field must be forwarded to the
    gate or named as a decline, never silently dropped."""
    from runner.job_viewer import ViewerJobSpecRequest

    request_fields = set(viewer.http_helpers.BacktestRunRequest.model_fields)
    gate_fields = set(ViewerJobSpecRequest.__dataclass_fields__)
    # ``strategy`` resolves to ``strategy_path`` before the gate;
    # ``data_source`` is a gate kwarg (non-empty declines the spec path);
    # ``intrabar_resolution`` is the legacy alias folded into
    # ``modeling_resolution`` when the request is built.
    documented = {"strategy", "data_source", "intrabar_resolution"}
    assert documented <= request_fields
    missing = request_fields - gate_fields - documented
    assert not missing, (
        "BacktestRunRequest fields missing from ViewerJobSpecRequest: "
        f"{sorted(missing)}"
    )


def test_backtest_run_rejects_native_use_trailing_sl(viewer_client, monkeypatch, tmp_path):
    """Native backtests must refuse ``use_trailing_sl=true`` at the API edge.

    The maintainer decision (2026-11-23) makes the parameter unsupported on
    native; the viewer must return 400 instead of queueing a child run that
    would compute a fixed stop.
    """

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    (strategies_dir / "custom_swings_supertrend.py").write_text(
        "STRATEGY_META = {'name': 'custom_swings_supertrend'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.core, "STRATEGIES_DIR", viewer.http_helpers.STRATEGIES_DIR)
    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "custom_swings_supertrend.py",
            "engine": "native",
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "capital": 100000,
            "parameters": {"use_trailing_sl": True},
        },
    )

    assert response.status_code == 400
    assert "trailing stops are not modelled by the native engine" in str(
        response.json()["detail"]
    )
    assert viewer.http_helpers.DATA_TASKS == {}


def test_backtest_run_signals_registers_task_manager_progress(viewer_client, monkeypatch, tmp_path):
    import viewer.main as viewer_app_module

    replay_query_args: dict[str, object] = {}
    adapter_init_kwargs: dict[str, object] = {}
    adapter_run_kwargs: dict[str, object] = {}

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_live_deployments",
        lambda: [
            SimpleNamespace(
                id="dep-1",
                # A stored discord row: replay-from-archive still reads these.
                signal_source="discord",
                account_id="acct-1",
            )
        ],
    )

    def _fake_replay_query(**kwargs):
        replay_query_args.update(kwargs)
        return [
            {
                "signal_id": "sig-1",
                "deployment_id": "dep-1",
                "symbol": "AAPL",
                "action": "buy",
                "source": "discord",
                "timestamp": datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
                "entry_price": 100.0,
                "stop_loss": 98.0,
                "take_profit": 104.0,
                "timeframe": "1h",
                "metadata": {"source": "discord"},
            }
        ]

    monkeypatch.setattr(viewer.routers.backtests, "list_live_signals_for_replay", _fake_replay_query)
    monkeypatch.setattr(viewer.http_helpers, "_ensure_backtest_data_availability", lambda **_kwargs: [])
    monkeypatch.setattr(viewer.http_helpers, "_upsert_backtest_meta_cache", lambda _backtest_id: None)

    monkeypatch.setattr(
        viewer.core,
        "_load_ohlcv_df",
        lambda symbol, timeframe, **_kwargs: _tiny_replay_ohlcv_df(),
    )

    class _FakeSignalReplayAdapter:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            adapter_init_kwargs.update(kwargs)

        def run(self, **kwargs):
            adapter_run_kwargs.update(kwargs)
            progress_callback = kwargs.get("progress_callback")
            if callable(progress_callback):
                progress_callback(50.0, "halfway")
                progress_callback(100.0, "done")
            return _completed_signal_replay_result("signal-replay-unit", "discord")

    monkeypatch.setattr(viewer.routers.backtests, "SignalReplayAdapter", _FakeSignalReplayAdapter)

    response = viewer_client.post(
        "/api/backtests/run-signals",
        json={
            "signal_source": "discord",
            "signal_processor": "ramjet",
            "account_id": "acct-1",
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "timeframe": "1h",
            "auto_download": False,
            "fees_zero": True,
        },
    )

    assert response.status_code == 202
    payload = response.json()
    assert payload["task_id"] == payload["job_id"]
    assert payload["status"] == "queued"
    task_id = payload["task_id"]

    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["kind"] == "backtest"
    assert task["status"] == "completed"
    assert task["result"]["backtest_id"] == "signal-replay-unit"
    assert task["result"]["trade_count"] == 0
    assert task["progress"] == 100.0

    assert replay_query_args["deployment_ids"] == ["dep-1"]
    assert replay_query_args["source"] == "discord"
    assert replay_query_args["limit"] == 20000
    assert adapter_init_kwargs["signal_processor_name"] == "ramjet"
    # #361: the declared fee params reach the adapter — before the fix the
    # adapter got none and run() died on the #84 fail-closed fee check.
    assert adapter_init_kwargs["fee_params"] == {"fees": "zero"}
    # ...and the cost model is recorded where the saved result and the task
    # record can see it: run() metadata lands in BacktestMeta.parameters,
    # restart_config keeps it for the task lifecycle.
    assert adapter_run_kwargs["metadata"]["fee_params"] == {"fees": "zero"}
    task_record = viewer.http_helpers.DATA_TASKS[task_id]
    assert task_record["restart_config"]["fee_params"] == {"fees": "zero"}


def test_backtest_run_from_signals_csv_forwards_to_replay(viewer_client, monkeypatch, tmp_path):

    csv_path = tmp_path / "ohlcv" / "signals.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(
        "\n".join(
            [
                "Symbol;Signal Price;Datum;Zeit;Signal Type",
                "AAPL;173,79;2026-02-23;09:32:00-05:00;BUY",
                "TSLA;250,10;2026-02-23;10:07:00-05:00;SELL",
            ]
        ),
        encoding="utf-8",
    )
    captured: dict[str, object] = {}

    async def _fake_run_backtest_signals(payload):
        captured["payload"] = payload
        return {"task_id": "sigcsv01", "job_id": "sigcsv01", "status": "queued"}

    monkeypatch.setattr(viewer.routers.backtests, "run_backtest_signals", _fake_run_backtest_signals)

    response = viewer_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "csv",
            "filepath": str(csv_path),
            "signal_processor": "ramjet",
            "start_date": "2026-02-23",
            "end_date": "2026-02-24",
            "auto_download": True,
            "fees_zero": True,
        },
    )

    assert response.status_code == 202
    payload = response.json()
    assert payload["status"] == "queued"
    forwarded = captured["payload"]
    assert forwarded is not None
    assert forwarded.timeframe == "1m"
    assert forwarded.signal_processor == "ramjet"
    assert forwarded.signal_source is None
    assert forwarded.fees_zero is True
    assert len(forwarded.signals) == 2
    assert str(forwarded.signals[0].source).startswith("csv:")


def test_backtest_run_from_signals_csv_date_only_end_is_inclusive(viewer_client, monkeypatch, tmp_path):

    csv_path = tmp_path / "ohlcv" / "signals.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(
        "\n".join(
            [
                "Symbol;Signal Price;Datum;Zeit;Signal Type",
                "AAPL;173,79;2026-02-23;09:32:00-05:00;BUY",
            ]
        ),
        encoding="utf-8",
    )
    captured: dict[str, object] = {}

    async def _fake_run_backtest_signals(payload):
        captured["payload"] = payload
        return {"task_id": "sigcsv02", "job_id": "sigcsv02", "status": "queued"}

    monkeypatch.setattr(viewer.routers.backtests, "run_backtest_signals", _fake_run_backtest_signals)

    response = viewer_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "csv",
            "filepath": str(csv_path),
            "signal_processor": "ramjet",
            "start_date": "2026-02-23",
            "end_date": "2026-02-23",
            "fees_zero": True,
        },
    )

    assert response.status_code == 202
    forwarded = captured["payload"]
    assert forwarded is not None
    assert forwarded.fees_zero is True
    assert len(forwarded.signals) == 1
    assert forwarded.signals[0].symbol == "AAPL"


def test_backtest_run_signals_requires_an_explicit_fee_declaration(viewer_client):
    """#361/#84: without fee fields the request is a 400 at the boundary —
    before the fix the task was accepted and died in the worker on the
    adapter's fail-closed ``resolve_fee_model`` check."""
    response = viewer_client.post(
        "/api/backtests/run-signals",
        json={
            "signals": [
                {
                    "timestamp": "2024-01-01T12:00:00Z",
                    "symbol": "AAPL",
                    "action": "buy",
                    "entry_price": 100.0,
                }
            ],
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
        },
    )

    assert response.status_code == 400
    assert "fee" in str(response.json()["detail"]).lower()


def test_backtest_run_signals_rejects_conflicting_fee_flags(viewer_client):
    response = viewer_client.post(
        "/api/backtests/run-signals",
        json={
            "signals": [
                {
                    "timestamp": "2024-01-01T12:00:00Z",
                    "symbol": "AAPL",
                    "action": "buy",
                    "entry_price": 100.0,
                }
            ],
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "fees_zero": True,
            "fee_rate": 0.001,
        },
    )

    assert response.status_code == 400
    assert "conflict" in str(response.json()["detail"]).lower()


def test_backtest_run_from_signals_requires_an_explicit_fee_declaration(viewer_client):
    """The discord-history branch forwards to run-signals, so the same
    fail-closed fee check applies before any signal gathering."""
    response = viewer_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "discord-history",
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
        },
    )

    assert response.status_code == 400
    assert "fee" in str(response.json()["detail"]).lower()


def test_signal_replay_fee_params_map_cli_style_flags():

    payload = viewer.routers.backtests.BacktestRunSignalsRequest(
        start_date="2024-01-01",
        end_date="2024-01-02",
        fee_rate=0.001,
        fee_flat_per_trade=2.0,
    )
    assert viewer.routers.backtests._validated_signal_replay_fee_params(payload) == {
        "fee_rate": 0.001,
        "fee_flat_per_trade": 2.0,
    }

    payload = viewer.routers.backtests.BacktestRunSignalsRequest(
        start_date="2024-01-01",
        end_date="2024-01-02",
        fee_rate=0.001,
    )
    assert viewer.routers.backtests._validated_signal_replay_fee_params(payload) == {
        "fee_rate": 0.001
    }

    # fee_rate=0.0 is a declared (zero-rate) cost model, not "missing": the
    # `is not None` check must keep it.
    payload = viewer.routers.backtests.BacktestRunSignalsRequest(
        start_date="2024-01-01",
        end_date="2024-01-02",
        fee_rate=0.0,
    )
    assert viewer.routers.backtests._validated_signal_replay_fee_params(payload) == {
        "fee_rate": 0.0
    }


@pytest.mark.parametrize(
    "fee_json",
    [
        '"fee_rate": -0.001',
        '"fee_rate": NaN',
        '"fee_rate": Infinity',
        '"fee_flat_per_trade": -1.0',
        '"fee_flat_per_trade": NaN',
        '"fee_rate": true',
        '"fee_rate": false',
        '"fee_flat_per_trade": true',
        '"fee_flat_per_trade": false',
    ],
)
def test_backtest_run_signals_rejects_negative_or_nonfinite_fee_params(
    viewer_client, fee_json
):
    """#361: negative, NaN, infinite or boolean fee declarations must be a 400 —
    ``NotionalFeeModel``/``resolve_fee_model`` reject them, and the boundary
    mirrors that validation instead of letting a bad request become a
    zero-cost run or non-finite fees. NaN/Infinity are sent as raw JSON:
    httpx's ``json=`` refuses to emit them, but Python's ``json.loads`` (and
    so the API) accepts the literals."""
    body = (
        '{"signals": [{"timestamp": "2024-01-01T12:00:00Z", "symbol": "AAPL",'
        ' "action": "buy", "entry_price": 100.0}],'
        ' "start_date": "2024-01-01", "end_date": "2024-01-02", '
        + fee_json
        + "}"
    )
    response = viewer_client.post(
        "/api/backtests/run-signals",
        content=body,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert "non-negative" in str(response.json()["detail"])


def test_backtest_run_from_signals_discord_forwards_fee_fields(viewer_client, monkeypatch):
    """The discord-history branch forwards the fee declaration to run-signals."""

    captured: dict[str, object] = {}

    async def _fake_run_backtest_signals(payload):
        captured["payload"] = payload
        return {"task_id": "sigdisc1", "job_id": "sigdisc1", "status": "queued"}

    monkeypatch.setattr(viewer.routers.backtests, "run_backtest_signals", _fake_run_backtest_signals)

    response = viewer_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "discord-history",
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "fee_rate": 0.001,
            "fee_flat_per_trade": 2.0,
        },
    )

    assert response.status_code == 202
    forwarded = captured["payload"]
    assert forwarded.fee_rate == 0.001
    assert forwarded.fee_flat_per_trade == 2.0
    assert forwarded.fees_zero is False


def test_backtest_run_from_signals_csv_forwards_fee_rate(viewer_client, monkeypatch, tmp_path):
    """The csv branch forwards fee_rate/fee_flat_per_trade, not only fees_zero."""

    csv_path = tmp_path / "ohlcv" / "signals.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(
        "\n".join(
            [
                "Symbol;Signal Price;Datum;Zeit;Signal Type",
                "AAPL;173,79;2026-02-23;09:32:00-05:00;BUY",
            ]
        ),
        encoding="utf-8",
    )
    captured: dict[str, object] = {}

    async def _fake_run_backtest_signals(payload):
        captured["payload"] = payload
        return {"task_id": "sigcsv03", "job_id": "sigcsv03", "status": "queued"}

    monkeypatch.setattr(viewer.routers.backtests, "run_backtest_signals", _fake_run_backtest_signals)

    response = viewer_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "csv",
            "filepath": str(csv_path),
            "start_date": "2026-02-23",
            "end_date": "2026-02-24",
            "fee_rate": 0.001,
            "fee_flat_per_trade": 1.5,
        },
    )

    assert response.status_code == 202
    forwarded = captured["payload"]
    assert forwarded.fee_rate == 0.001
    assert forwarded.fee_flat_per_trade == 1.5
    assert forwarded.fees_zero is False


def test_backtest_run_from_signals_rejects_conflicting_fee_flags(viewer_client):
    """fees_zero + fee_rate through run-from-signals is the same 400 conflict
    the CLI enforces — the discord branch forwards before any signal gather."""
    response = viewer_client.post(
        "/api/backtests/run-from-signals",
        json={
            "signal_source": "discord-history",
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "fees_zero": True,
            "fee_rate": 0.001,
        },
    )

    assert response.status_code == 400
    assert "conflict" in str(response.json()["detail"]).lower()


def test_backtest_run_signals_real_adapter_records_fees(viewer_client, tmp_path):
    """#361 regression guard with the REAL ``SignalReplayAdapter``: the stubbed
    tests are exactly why the missing fee wiring went unnoticed, so this runs
    a fee_rate replay end to end through the endpoint on a tiny OHLCV fixture
    and asserts the task completes with non-zero fees in the saved result."""

    periods = 72
    base = 100.0
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2024-01-01T00:00:00Z", periods=periods, freq="1h", tz="UTC"
            ),
            "open": [base + i * 0.05 for i in range(periods)],
            "high": [base + 0.4 + i * 0.05 for i in range(periods)],
            "low": [base - 0.4 + i * 0.05 for i in range(periods)],
            "close": [base + 0.2 + i * 0.05 for i in range(periods)],
            "volume": [1000] * periods,
        }
    )
    _write_store_ohlcv(tmp_path, "test_source", "AAPL", "1h", frame)

    response = viewer_client.post(
        "/api/backtests/run-signals",
        json={
            "signals": [
                {
                    "timestamp": "2024-01-01T10:00:00Z",
                    "symbol": "AAPL",
                    "action": "buy",
                    "entry_price": 100.0,
                    "stop_loss": 95.0,
                    "take_profit": 200.0,
                    "timeframe": "1h",
                }
            ],
            "start_date": "2024-01-01",
            "end_date": "2024-01-04",
            "timeframe": "1h",
            "auto_download": False,
            "fee_rate": 0.001,
        },
    )

    assert response.status_code == 202
    task_id = response.json()["task_id"]
    for _ in range(100):
        task = viewer.http_helpers.DATA_TASKS[task_id]
        if task["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)

    task = viewer.http_helpers.DATA_TASKS[task_id]
    assert task["status"] == "completed", task.get("error")
    output_path = Path(task["result"]["output_path"])
    saved = json.loads(output_path.read_text(encoding="utf-8"))
    # The declared cost model is recorded in the saved result's parameters...
    assert saved["meta"]["parameters"]["fee_params"] == {"fee_rate": 0.001}
    # ...and the run actually priced costs: not a silent zero-fee replay.
    assert saved["trades"], "expected the replay to open a trade"
    assert all((t.get("fees") or 0.0) > 0 for t in saved["trades"])


def test_thread_bound_task_log_handler_emits_without_shadowing_handle(viewer_client, tmp_path):

    task_id = "optulog1"
    log_file = tmp_path / "logs" / "tasks" / f"task_{task_id}.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("optuna.test-handler")
    original_handlers = list(logger.handlers)
    original_level = logger.level
    original_propagate = logger.propagate

    with log_file.open("a", encoding="utf-8", buffering=1) as handle:
        handler = viewer.routers.optimizations._ThreadBoundTaskLogHandler(
            task_id=task_id,
            handle=handle,
            source="optimization",
        )
        logger.handlers = []
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            logger.info("optuna logger smoke test")
        finally:
            logger.removeHandler(handler)
            logger.handlers = original_handlers
            logger.setLevel(original_level)
            logger.propagate = original_propagate

    assert "optuna logger smoke test" in log_file.read_text(encoding="utf-8")


def test_signal_processors_endpoint_exposes_registry(viewer_client):
    response = viewer_client.get("/api/signal-processors")
    assert response.status_code == 200
    payload = response.json()
    ids = {item["id"] for item in payload}
    assert ids == {"ramjet", "rocketfuel_longsonly", "rocketfuel_longandshort", "nitro"}


def test_optimizations_list_and_detail_endpoints(viewer_client, tmp_path):
    optimizations_dir = tmp_path / "optimizations"
    optimizations_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": "opt_base-demo_20260311_100000",
        "file": "opt_base-demo_20260311_100000.json",
        "created_at": "2026-03-11T10:00:00+00:00",
        "base_backtest_id": "base-demo",
        "target_metric": "sharpe",
        "n_trials": 25,
        "train_split_pct": 0.7,
        "best_value": 1.2345,
        "best_params": {"window": 10},
        "effective_best_parameters": {"window": 10, "fixed": 3},
        "symbols": ["SPY", "TLT", "GLD"],
        "best_symbols": ["SPY", "TLT"],
        "optimization_mode": "risk_parity_universe",
        "symbol_universes": [["SPY", "TLT"], ["SPY", "GLD"]],
        "train_period": {
            "start": "2024-01-01T00:00:00+00:00",
            "end": "2024-01-07T23:59:59+00:00",
        },
        "test_period": {
            "start": "2024-01-08T00:00:00+00:00",
            "end": "2024-01-10T23:59:59+00:00",
        },
        "train_stats": {"sharpe_ratio": 1.2345},
        "test_stats": {"sharpe_ratio": 0.9876},
        "top_trials": [
            {"number": 0, "value": 1.2345, "params": {"window": 10}, "symbols": ["SPY", "TLT"]}
        ],
    }
    (optimizations_dir / "opt_base-demo_20260311_100000.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )

    list_resp = viewer_client.get("/api/optimizations")
    assert list_resp.status_code == 200
    listed = list_resp.json()
    assert listed == [
        {
            "id": "opt_base-demo_20260311_100000",
            "filename": "opt_base-demo_20260311_100000.json",
            "created_at": "2026-03-11T10:00:00+00:00",
            "base_backtest_id": "base-demo",
            "target_metric": "sharpe",
            "n_trials": 25,
            "train_split_pct": 0.7,
            "best_value": 1.2345,
            "best_params": {"window": 10},
            "effective_best_parameters": {"window": 10, "fixed": 3},
            "symbols": ["SPY", "TLT", "GLD"],
            "best_symbols": ["SPY", "TLT"],
            "optimization_mode": "risk_parity_universe",
            "symbol_universes": [["SPY", "TLT"], ["SPY", "GLD"]],
            "train_period": {
                "start": "2024-01-01T00:00:00+00:00",
                "end": "2024-01-07T23:59:59+00:00",
            },
            "test_period": {
                "start": "2024-01-08T00:00:00+00:00",
                "end": "2024-01-10T23:59:59+00:00",
            },
            "train_stats": {"sharpe_ratio": 1.2345},
            "test_stats": {"sharpe_ratio": 0.9876},
        }
    ]

    detail_resp = viewer_client.get("/api/optimizations/opt_base-demo_20260311_100000")
    assert detail_resp.status_code == 200
    assert detail_resp.json() == payload


def test_optimizations_list_and_detail_with_three_way_split(viewer_client, tmp_path):
    optimizations_dir = tmp_path / "optimizations"
    optimizations_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": "opt_threeway_20260311_100000",
        "file": "opt_threeway_20260311_100000.json",
        "created_at": "2026-03-11T10:00:00+00:00",
        "base_backtest_id": "base-demo",
        "target_metric": "sharpe",
        "n_trials": 25,
        "train_split_pct": 0.6,
        "validation_split_pct": 0.2,
        "test_split_pct": 0.2,
        "best_value": 1.2345,
        "best_params": {"window": 10},
        "effective_best_parameters": {"window": 10, "fixed": 3},
        "symbols": ["SPY", "TLT", "GLD"],
        "best_symbols": ["SPY", "TLT"],
        "optimization_mode": "parameter",
        "symbol_universes": [],
        "train_period": {
            "start": "2024-01-01T00:00:00+00:00",
            "end": "2024-05-31T23:59:59+00:00",
        },
        "test_period": {
            "start": "2024-06-01T00:00:00+00:00",
            "end": "2024-08-31T23:59:59+00:00",
        },
        "validation_period": {
            "start": "2024-06-01T00:00:00+00:00",
            "end": "2024-08-31T23:59:59+00:00",
        },
        "final_test_period": {
            "start": "2024-09-01T00:00:00+00:00",
            "end": "2024-11-30T23:59:59+00:00",
        },
        "train_stats": {"sharpe_ratio": 1.5},
        "test_stats": {"sharpe_ratio": 1.2},
        "validation_stats": {"sharpe_ratio": 1.2},
        "final_test_stats": {"sharpe_ratio": 1.1},
        "three_way": {
            "segments": {
                "train": {"start": "2024-01-01T00:00:00+00:00", "end": "2024-05-31T23:59:59+00:00"},
                "validation": {
                    "start": "2024-06-01T00:00:00+00:00",
                    "end": "2024-08-31T23:59:59+00:00",
                },
                "test": {"start": "2024-09-01T00:00:00+00:00", "end": "2024-11-30T23:59:59+00:00"},
                "embargo_train_val": {
                    "start": "2024-05-31T23:59:59+00:00",
                    "end": "2024-06-01T00:00:00+00:00",
                },
                "embargo_val_test": {
                    "start": "2024-08-31T23:59:59+00:00",
                    "end": "2024-09-01T00:00:00+00:00",
                },
            },
            "winner": {
                "trial_number": 5,
                "train_metrics": {"sharpe_ratio": 1.5},
                "validation_metrics": {"sharpe_ratio": 1.2},
                "test_metrics": {"sharpe_ratio": 1.1},
            },
            "selection": {
                "winner_trial_number": 5,
                "score_source": "validation",
                "target_metric": "sharpe_ratio",
                "study_direction": "maximize",
                "top_fraction": 0.1,
                "top_set_size": 3,
                "n_selectable_trials": 20,
                "n_unselectable_trials": 5,
                "tie_break": "trial_number",
                "ranked_top_set": [
                    {
                        "rank": 1,
                        "trial_number": 5,
                        "validation_score": 1.2,
                        "validation_metric_value": 1.2,
                        "params": {"window": 10},
                        "is_winner": True,
                    }
                ],
            },
            "test_distribution": {
                "count": 3,
                "share_profitable": 0.67,
                "median_target_metric": 1.05,
                "target_metric": "sharpe_ratio",
                "spearman_validation_to_test": 0.5,
                "ranked_by_test": [],
                "note": "test never changes winner",
            },
            "overfitting": {
                "passed": True,
                "checks": {
                    "degradation": {
                        "value": 0.2,
                        "threshold": 0.5,
                        "passed": True,
                        "computable": True,
                    },
                    "deflated_sharpe": {
                        "value": 0.97,
                        "threshold": 0.95,
                        "passed": True,
                        "computable": True,
                    },
                },
                "thresholds": {
                    "max_train_validation_degradation": 0.5,
                    "min_deflated_sharpe": 0.95,
                },
                "reasons": [],
                "degradation": 0.2,
                "deflated_sharpe": 0.97,
                "metric": "sharpe_ratio",
                "train_metric_value": 1.5,
                "validation_metric_value": 1.2,
                "n_selectable_trials": 20,
                "var_sharpe_per_obs": 0.01,
                "note": "",
            },
        },
        "top_trials": [
            {"number": 5, "value": 1.2, "params": {"window": 10}, "symbols": ["SPY", "TLT"]}
        ],
    }
    (optimizations_dir / "opt_threeway_20260311_100000.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )

    list_resp = viewer_client.get("/api/optimizations")
    assert list_resp.status_code == 200
    listed = list_resp.json()
    assert len(listed) == 1
    summary = listed[0]
    # Check new three-way keys are present in summary
    assert summary["validation_split_pct"] == 0.2
    assert summary["test_split_pct"] == 0.2
    assert summary["validation_period"] == payload["validation_period"]
    assert summary["validation_stats"] == payload["validation_stats"]
    assert summary["final_test_period"] == payload["final_test_period"]
    assert summary["final_test_stats"] == payload["final_test_stats"]
    # The list item stays small: the full three-way section is detail-only.
    assert "three_way" not in summary
    # Old keys still present
    assert summary["train_split_pct"] == 0.6
    assert summary["test_period"] == payload["test_period"]
    assert summary["test_stats"] == payload["test_stats"]

    detail_resp = viewer_client.get("/api/optimizations/opt_threeway_20260311_100000")
    assert detail_resp.status_code == 200
    assert detail_resp.json() == payload


def test_optimizations_list_and_detail_without_three_way_is_unchanged(viewer_client, tmp_path):
    optimizations_dir = tmp_path / "optimizations"
    optimizations_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": "opt_twoway_20260311_100000",
        "file": "opt_twoway_20260311_100000.json",
        "created_at": "2026-03-11T10:00:00+00:00",
        "base_backtest_id": "base-demo",
        "target_metric": "sharpe",
        "n_trials": 25,
        "train_split_pct": 0.7,
        "best_value": 1.2345,
        "best_params": {"window": 10},
        "effective_best_parameters": {"window": 10, "fixed": 3},
        "symbols": ["SPY", "TLT", "GLD"],
        "best_symbols": ["SPY", "TLT"],
        "optimization_mode": "risk_parity_universe",
        "symbol_universes": [["SPY", "TLT"], ["SPY", "GLD"]],
        "train_period": {
            "start": "2024-01-01T00:00:00+00:00",
            "end": "2024-01-07T23:59:59+00:00",
        },
        "test_period": {
            "start": "2024-01-08T00:00:00+00:00",
            "end": "2024-01-10T23:59:59+00:00",
        },
        "train_stats": {"sharpe_ratio": 1.2345},
        "test_stats": {"sharpe_ratio": 0.9876},
        "top_trials": [
            {"number": 0, "value": 1.2345, "params": {"window": 10}, "symbols": ["SPY", "TLT"]}
        ],
    }
    (optimizations_dir / "opt_twoway_20260311_100000.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )

    list_resp = viewer_client.get("/api/optimizations")
    assert list_resp.status_code == 200
    listed = list_resp.json()
    assert len(listed) == 1
    summary = listed[0]
    # Old keys present
    assert summary["train_split_pct"] == 0.7
    assert summary["test_period"] == payload["test_period"]
    assert summary["test_stats"] == payload["test_stats"]
    # New three-way keys NOT present
    assert "validation_split_pct" not in summary
    assert "test_split_pct" not in summary
    assert "validation_period" not in summary
    assert "validation_stats" not in summary
    assert "final_test_period" not in summary
    assert "final_test_stats" not in summary
    assert "three_way" not in summary

    detail_resp = viewer_client.get("/api/optimizations/opt_twoway_20260311_100000")
    assert detail_resp.status_code == 200
    assert detail_resp.json() == payload


def _equity_curve_from_returns(
    returns: list[float],
    *,
    initial_capital: float = 100000.0,
    start: str = "2024-01-01T00:00:00+00:00",
) -> list[EquityPoint]:
    start_ts = pd.Timestamp(start)
    points = [EquityPoint(time=start_ts.isoformat(), equity=initial_capital)]
    equity = initial_capital
    for offset, daily_return in enumerate(returns, start=1):
        equity *= 1 + daily_return
        points.append(
            EquityPoint(
                time=(start_ts + pd.Timedelta(days=offset)).isoformat(),
                equity=equity,
            )
        )
    return points


def test_backtest_stats_endpoint_includes_p_value(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    result = BacktestResult(
        meta=BacktestMeta(
            id="pvalue-demo",
            created_at="2026-03-07T15:00:00Z",
            engine="vectorbt",
            strategies=["PValue Demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            duration_days=30,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=_equity_curve_from_returns(
            [0.010, 0.012, 0.009, 0.014, 0.011, 0.013, 0.008, 0.012, 0.010, 0.011, 0.009, 0.013]
        ),
    )
    result.save(backtests_dir / "pvalue-demo.trades.json")

    resp = viewer_client.get("/api/backtest/pvalue-demo/stats")

    assert resp.status_code == 200
    payload = resp.json()
    assert 0.0 <= payload["p_value"] <= 1.0
    assert payload["p_value"] < 0.05


def _close_prices_from_returns(returns: list[float], *, start_price: float = 100.0) -> list[float]:
    closes = [start_price]
    for daily_return in returns:
        closes.append(closes[-1] * (1 + daily_return))
    return closes


def test_backtest_capm_endpoint_returns_regression_payload(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    market_returns = [0.012, -0.008, 0.01, 0.003, -0.004, 0.009, 0.001, -0.002]
    alpha_daily = 0.0002
    beta = 0.8
    strategy_returns = [alpha_daily + beta * value for value in market_returns]

    benchmark_df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=len(market_returns) + 1, freq="D"),
            "open": _close_prices_from_returns(market_returns),
            "high": _close_prices_from_returns(market_returns),
            "low": _close_prices_from_returns(market_returns),
            "close": _close_prices_from_returns(market_returns),
            "volume": [1000] * (len(market_returns) + 1),
        }
    )
    _write_store_ohlcv(tmp_path, "test_source", "SPY", "1d", benchmark_df)

    result = BacktestResult(
        meta=BacktestMeta(
            id="capm-demo",
            created_at="2026-03-18T19:00:00Z",
            engine="vectorbt",
            strategies=["CAPM Demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-09",
            initial_capital=100000.0,
            duration_days=8,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=_equity_curve_from_returns(strategy_returns),
    )
    result.save(backtests_dir / "capm-demo.trades.json")

    resp = viewer_client.get("/api/backtest/capm-demo/capm?benchmark=SPY")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["benchmark_symbol"] == "SPY"
    assert payload["beta"] == pytest.approx(beta, rel=1e-6)
    assert payload["alpha"] == pytest.approx(alpha_daily * 252, rel=1e-6)
    assert payload["r_squared"] == pytest.approx(1.0, rel=1e-6)
    assert payload["p_value"] < 1e-6
    assert len(payload["scatter_data"]) == len(market_returns)
    assert payload["regression_line"]["slope"] == pytest.approx(beta, rel=1e-6)
    assert payload["regression_line"]["intercept"] == pytest.approx(alpha_daily, rel=1e-6)


def test_backtest_capm_endpoint_returns_null_for_unmeasured_metrics(
    viewer_client, tmp_path
):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    # A flat benchmark has zero return variance, so linregress cannot measure
    # beta/alpha/R²/p-value (they come back NaN). The API must report them as
    # null rather than coercing them into 0/0/0/1, which look measured.
    flat_benchmark = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=8, freq="D"),
            "open": [100.0] * 8,
            "high": [100.0] * 8,
            "low": [100.0] * 8,
            "close": [100.0] * 8,
            "volume": [1000] * 8,
        }
    )
    _write_store_ohlcv(tmp_path, "test_source", "FLAT", "1d", flat_benchmark)

    result = BacktestResult(
        meta=BacktestMeta(
            id="capm-unmeasured",
            created_at="2026-03-18T19:00:00Z",
            engine="vectorbt",
            strategies=["CAPM Unmeasured"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-08",
            initial_capital=100000.0,
            duration_days=7,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=_equity_curve_from_returns(
            [0.004, -0.003, 0.002, 0.005, -0.001, 0.003, -0.002]
        ),
    )
    result.save(backtests_dir / "capm-unmeasured.trades.json")

    resp = viewer_client.get("/api/backtest/capm-unmeasured/capm?benchmark=FLAT")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["benchmark_symbol"] == "FLAT"
    assert payload["alpha"] is None
    assert payload["beta"] is None
    assert payload["r_squared"] is None
    assert payload["p_value"] is None
    assert payload["regression_line"] is None
    assert len(payload["scatter_data"]) == 7


def test_backtest_capm_endpoint_uses_first_symbol_when_benchmark_missing(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    market_returns = [0.01, -0.004, 0.006, 0.003, -0.002]
    closes = _close_prices_from_returns(market_returns)
    benchmark_df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01T00:00:00Z", periods=len(closes), freq="D"),
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1000] * len(closes),
        }
    )
    _write_store_ohlcv(tmp_path, "test_source", "SPY", "1d", benchmark_df)

    result = BacktestResult(
        meta=BacktestMeta(
            id="capm-default-benchmark",
            created_at="2026-03-18T19:00:00Z",
            engine="vectorbt",
            strategies=["CAPM Default Benchmark"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-06",
            initial_capital=100000.0,
            duration_days=5,
            data={"symbols": ["SPY"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=_equity_curve_from_returns([0.008, -0.002, 0.004, 0.002, -0.001]),
    )
    result.save(backtests_dir / "capm-default-benchmark.trades.json")

    resp = viewer_client.get("/api/backtest/capm-default-benchmark/capm")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["benchmark_symbol"] == "SPY"
    assert "alpha" in payload
    assert "beta" in payload
    assert "r_squared" in payload
    assert "p_value" in payload


def test_backtests_list_uses_persisted_runner_stats(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "cached-stats-demo",
                "engine": "vectorbt",
                "strategy_name": "Cached Stats Demo",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "start_date": "2024-01-01",
                "end_date": "2024-01-31",
                "total_return": 0.012345,
                "cagr": 0.0345,
                "sharpe_ratio": 7.777,
                "psr": 0.8123,
                "p_value": 0.012345,
                "max_drawdown": -0.2345,
                "trade_count": 0,
                "created_at": "2026-03-07T15:00:00Z",
            }
        ],
    )
    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()

    resp = viewer_client.get("/api/backtests")

    assert resp.status_code == 200
    payload = resp.json()["items"]
    assert len(payload) == 1

    item = payload[0]
    assert item["id"] == "cached-stats-demo"
    assert item["filename"] == "cached-stats-demo.trades.json"
    assert item["title"] == "Cached Stats Demo"
    assert item["strategy"] == "Cached Stats Demo"
    assert item["strategy_slug"] == "Cached Stats Demo"
    assert item["strategy_display_name"] == "Cached Stats Demo"
    assert item["engine"] == "vectorbt"
    assert item["symbols"] == ["AAPL"]
    assert item["timeframes"] == ["1d"]
    assert item["trade_count"] == 0
    assert item["start"] == "2024-01-01"
    assert item["end"] == "2024-01-31"
    assert item["created_at"] == "2026-03-07T15:00:00Z"
    assert item["sharpe"] == 7.777
    assert item["sharpe_ratio"] == 7.777
    assert item["cagr"] == 3.45
    assert item["max_drawdown_pct"] == 23.45
    # The metadata payload never carries total_pnl, so net_profit is
    # honestly null rather than a fabricated 0.0; net_profit_pct still comes
    # from the measured total_return.
    assert item["net_profit"] is None
    assert item["net_profit_pct"] == 1.23
    assert item["psr"] == pytest.approx(0.8123, abs=1e-4)
    assert item["p_value"] == pytest.approx(0.012345, abs=1e-6)
    assert item["equity_mini"] == []


def test_backtests_list_filters_and_sorts_new_stat_fields(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "bt-a",
                "engine": "vectorbt",
                "strategy_name": "A",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "start_date": "2024-01-01",
                "end_date": "2024-12-31",
                "total_return": 0.10,
                "cagr": 0.08,
                "sharpe_ratio": -0.5,
                "psr": 0.40,
                "p_value": 0.20,
                "max_drawdown": -0.10,
                "trade_count": 5,
                "created_at": "2026-03-07T15:00:00Z",
            },
            {
                "id": "bt-b",
                "engine": "vectorbt",
                "strategy_name": "B",
                "symbols": ["MSFT"],
                "timeframe": "1d",
                "start_date": "2024-01-01",
                "end_date": "2024-12-31",
                "total_return": 0.20,
                "cagr": 0.15,
                "sharpe_ratio": 0.2,
                "psr": 0.80,
                "p_value": 0.03,
                "max_drawdown": -0.15,
                "trade_count": 10,
                "created_at": "2026-03-08T15:00:00Z",
            },
        ],
    )
    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()

    resp = viewer_client.get(
        "/api/backtests?sort=psr&order=desc&sharpe_min=-1&sharpe_max=0&psr_min=0.3&p_value_max=0.5"
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] == 1
    assert payload["items"][0]["id"] == "bt-a"


def test_backtests_list_sorts_unmeasured_metrics_last_in_both_directions(
    viewer_client, monkeypatch
):
    """A null sharpe_ratio is 'not measured', not a measured 0: it sorts after
    every measured value ascending AND descending."""
    import viewer.state as viewer_state_module

    def _row(row_id: str, sharpe: float | None) -> dict:
        return {
            "id": row_id,
            "engine": "vectorbt",
            "strategy_name": row_id,
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "start_date": "2024-01-01",
            "end_date": "2024-12-31",
            "total_return": 0.10,
            "cagr": 0.08,
            "sharpe_ratio": sharpe,
            "psr": 0.5,
            "p_value": 0.2,
            "max_drawdown": -0.10,
            "trade_count": 5,
            "created_at": "2026-03-07T15:00:00Z",
        }

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            _row("bt-unknown", None),
            _row("bt-neg", -0.5),
            _row("bt-pos", 0.2),
        ],
    )
    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()

    desc = viewer_client.get("/api/backtests?sort=sharpe_ratio&order=desc")
    assert desc.status_code == 200
    assert [item["id"] for item in desc.json()["items"]] == [
        "bt-pos",
        "bt-neg",
        "bt-unknown",
    ]

    asc = viewer_client.get("/api/backtests?sort=sharpe_ratio&order=asc")
    assert asc.status_code == 200
    assert [item["id"] for item in asc.json()["items"]] == [
        "bt-neg",
        "bt-pos",
        "bt-unknown",
    ]


def test_measured_sort_field_sets_cover_every_numeric_sort_field():
    """A new numeric sort field must join the measured-last sets, or it would
    sort an unmeasured ``None`` as a fabricated 0/string."""

    assert viewer.routers.backtests._BACKTEST_MEASURED_SORT_FIELDS == {
        "trade_count",
        "win_rate",
        "total_return",
        "sharpe_ratio",
        "cagr",
        "psr",
        "p_value",
        "max_drawdown",
    }
    assert viewer.routers.portfolios._PORTFOLIO_MEASURED_SORT_FIELDS == {
        "trade_count",
        "total_return",
        "sharpe_ratio",
        "psr",
        "p_value",
        "cagr",
        "max_drawdown",
        "win_rate",
    }
    # The sort-key branches must treat every measured field numerically: a
    # field added to a set but missed by its key function would fall through
    # to the string branch and mis-classify nulls.
    for field in viewer.routers.backtests._BACKTEST_MEASURED_SORT_FIELDS:
        assert not isinstance(
            viewer.routers.backtests._backtest_sort_key({}, field), str
        ), field
    for field in viewer.routers.portfolios._PORTFOLIO_MEASURED_SORT_FIELDS:
        assert not isinstance(
            viewer.routers.portfolios._portfolio_sort_key({}, field), str
        ), field


def test_measured_sort_fields_match_published_payload_keys():
    """Every measured sort field must be a key its producer actually emits.

    The allow-list pins above guard drift in the sets themselves; this pins
    parity with the payloads the sort reads — a field the producer never
    publishes would sort every row as unmeasured, and a published metric
    missing from the set sorts its nulls as fabricated zeroes.
    """

    portfolio_summary = viewer.http_helpers._portfolio_summary_from_payload(
        {
            "id": "pf-parity",
            "name": "parity",
            "components": [],
            "combined_stats": {},
            "trades": [],
        }
    )
    assert (
        viewer.routers.portfolios._PORTFOLIO_MEASURED_SORT_FIELDS
        <= set(portfolio_summary)
    )

    backtest_row = _backtest_store._backtest_metadata_payload(
        SimpleNamespace(
            id="bt-parity",
            engine="vectorbt",
            strategies=["Parity"],
            notes="",
            tags_json=[],
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
            stats={},
            backtest_start=None,
            backtest_end=None,
            created_at=None,
            equity_curve=[],
        ),
        3,
    )
    assert (
        viewer.routers.backtests._BACKTEST_MEASURED_SORT_FIELDS <= set(backtest_row)
    )


def test_portfolio_list_preserves_unmeasured_metrics_as_null(
    viewer_client, monkeypatch, tmp_path
):
    """combined_stats nulls must reach the list payload as null.

    ``_safe_float(stats.get(key), 0.0)`` used to publish a fabricated 0.0, so
    an unmeasured Sharpe/CAGR sorted as a measured zero instead of last.
    """
    import viewer.state as viewer_state_module

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    with viewer_state_module._PORTFOLIO_META_CACHE_LOCK:
        viewer_state_module._PORTFOLIO_META_CACHE.clear()
        viewer_state_module._PORTFOLIO_META_CACHE_WARMED = False

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "pf-unmeasured.json").write_text(
        json.dumps(
            {
                "id": "pf-unmeasured",
                "name": "Unmeasured",
                "created_at": "2026-03-07T15:00:00Z",
                "account_capital": 100000.0,
                "components": [],
                "trades": [],
                "combined_stats": {
                    "sharpe": None,
                    "sortino": None,
                    "cagr": None,
                    "max_drawdown": None,
                    "net_profit": None,
                    "win_rate": None,
                    "total_return": None,
                    "psr": None,
                    "p_value": None,
                    "undefined_metrics": [
                        "sharpe_ratio",
                        "cagr",
                        "max_drawdown_pct",
                        "total_return",
                        "total_pnl",
                        "win_rate",
                        "psr",
                        "p_value",
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    (portfolios_dir / "pf-measured.json").write_text(
        json.dumps(
            {
                "id": "pf-measured",
                "name": "Measured",
                "created_at": "2026-03-08T15:00:00Z",
                "account_capital": 100000.0,
                "components": [],
                "trades": [],
                "combined_stats": {
                    "sharpe": 0.5,
                    "cagr": 0.1,
                    "max_drawdown": -0.2,
                    "net_profit": 1000.0,
                    "win_rate": 0.6,
                    "total_return": 0.1,
                    "psr": 0.9,
                    "p_value": 0.04,
                },
            }
        ),
        encoding="utf-8",
    )

    desc = viewer_client.get("/api/portfolios?sort=sharpe_ratio&order=desc")
    assert desc.status_code == 200
    rows = desc.json()
    assert [row["id"] for row in rows] == ["pf-measured", "pf-unmeasured"]

    asc = viewer_client.get("/api/portfolios?sort=sharpe_ratio&order=asc")
    assert asc.status_code == 200
    assert [row["id"] for row in asc.json()] == ["pf-measured", "pf-unmeasured"]

    unmeasured = next(row for row in rows if row["id"] == "pf-unmeasured")
    for key in (
        "sharpe_ratio",
        "sharpe",
        "cagr",
        "max_drawdown",
        "max_drawdown_pct",
        "total_return",
        "win_rate",
        "net_profit",
        "net_profit_pct",
        "p_value",
    ):
        assert unmeasured[key] is None, key


def test_backtests_run_returns_400_for_unloadable_strategy_meta(
    viewer_client, monkeypatch, tmp_path
):
    """A strategy whose STRATEGY_META cannot be loaded is a client-fixable
    refusal (400), not a 500 — resolve_strategy_parameters now fails loud."""

    bad_strategy = tmp_path / "bad_meta_strategy.py"
    bad_strategy.write_text("STRATEGY_META = object()\n", encoding="utf-8")
    monkeypatch.setattr(
        viewer.http_helpers, "_strategy_path", lambda _name: bad_strategy
    )

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "bad_meta_strategy.py",
            "engine": "native",
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "parameters": {},
        },
    )
    assert response.status_code == 400
    assert "cannot load strategy metadata" in response.json()["detail"]


def test_backtests_all_returns_cached_metadata_payload(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "bt-old",
                "engine": "vectorbt",
                "strategy_name": "Old Strategy",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "start_date": "2024-01-01",
                "end_date": "2024-06-30",
                "total_return": 0.05,
                "cagr": 0.03,
                "sharpe_ratio": 0.8,
                "psr": 0.6,
                "p_value": 0.2,
                "max_drawdown": -0.1,
                "win_rate": 0.55,
                "trade_count": 14,
                "created_at": "2026-03-01T10:00:00Z",
                "tags": ["baseline"],
            },
            {
                "id": "bt-new",
                "engine": "vectorbt",
                "strategy_name": "New Strategy",
                "symbols": ["MSFT", "NVDA"],
                "timeframe": "4h",
                "start_date": "2024-07-01",
                "end_date": "2024-12-31",
                "total_return": 0.21,
                "cagr": 0.18,
                "sharpe_ratio": 1.45,
                "psr": 0.92,
                "p_value": 0.02,
                "max_drawdown": -0.08,
                "win_rate": 72.5,
                "trade_count": 33,
                "created_at": "2026-03-09T10:00:00Z",
                "tags": ["signal-replay", "source:discord"],
            },
        ],
    )
    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()
    with viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE.clear()

    resp = viewer_client.get("/api/backtests/all")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 2

    assert rows[0]["id"] == "bt-new"
    assert rows[0]["strategy_name"] == "New Strategy"
    assert rows[0]["symbols"] == ["MSFT", "NVDA"]
    assert rows[0]["timeframe"] == "4h"
    assert rows[0]["total_return"] == pytest.approx(0.21)
    assert rows[0]["sharpe_ratio"] == pytest.approx(1.45)
    assert rows[0]["psr"] == pytest.approx(0.92)
    assert rows[0]["p_value"] == pytest.approx(0.02)
    assert rows[0]["cagr"] == pytest.approx(0.18)
    assert rows[0]["max_drawdown"] == pytest.approx(0.08)
    assert rows[0]["win_rate"] == pytest.approx(0.725)
    assert rows[0]["trade_count"] == 33
    assert rows[0]["start_date"] == "2024-07-01"
    assert rows[0]["end_date"] == "2024-12-31"
    assert rows[0]["created_at"] == "2026-03-09T10:00:00Z"
    assert rows[0]["tags"] == ["signal-replay", "source:discord"]


def test_backtests_all_can_include_equity_preview(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "with-preview",
                "engine": "vectorbt",
                "strategy_name": "Preview Strategy",
                "symbols": ["AAPL"],
                "timeframe": "1h",
                "start_date": "2024-01-01",
                "end_date": "2024-01-07",
                "total_return": 0.11,
                "cagr": 0.08,
                "sharpe_ratio": 1.2,
                "psr": 0.9,
                "p_value": 0.03,
                "max_drawdown": -0.05,
                "win_rate": 0.61,
                "trade_count": 12,
                "created_at": "2026-03-12T10:00:00Z",
            }
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "load_backtest_equity_preview_map",
        lambda backtest_ids, limit=50: {"with-preview": [100000.0, 100120.0, 100180.0]},
    )
    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()
    with viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE.clear()

    response = viewer_client.get("/api/backtests/all?include_equity_preview=true&preview_limit=50")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["id"] == "with-preview"
    assert rows[0]["equity_preview"] == [100000.0, 100120.0, 100180.0]


def test_backtests_all_uses_cached_equity_preview_only(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "cache-preview",
                "engine": "vectorbt",
                "strategy_name": "Cache Strategy",
                "symbols": ["AAPL"],
                "timeframe": "1h",
                "start_date": "2024-01-01",
                "end_date": "2024-01-02",
                "total_return": 0.04,
                "cagr": 0.03,
                "sharpe_ratio": 0.9,
                "psr": 0.7,
                "p_value": 0.07,
                "max_drawdown": -0.03,
                "win_rate": 0.52,
                "trade_count": 9,
                "created_at": "2026-03-15T10:00:00Z",
            }
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "load_backtest_equity_preview_map",
        lambda backtest_ids, limit=50: {"cache-preview": [100000.0, 100050.0]},
    )

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("Per-item equity preview DB loader should not be called for /api/backtests/all")

    monkeypatch.setattr(viewer.http_helpers, "load_backtest_equity_preview_points", _fail_if_called)

    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()
    with viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE.clear()

    response = viewer_client.get("/api/backtests/all?include_equity_preview=true&preview_limit=50")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["equity_preview"] == [100000.0, 100050.0]


def test_backtests_all_uses_cached_preview_fallback_limit(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "fallback-preview",
                "engine": "vectorbt",
                "strategy_name": "Fallback Strategy",
                "symbols": ["AAPL"],
                "timeframe": "1h",
                "start_date": "2024-01-01",
                "end_date": "2024-01-02",
                "total_return": 0.04,
                "cagr": 0.03,
                "sharpe_ratio": 0.9,
                "psr": 0.7,
                "p_value": 0.07,
                "max_drawdown": -0.03,
                "win_rate": 0.52,
                "trade_count": 9,
                "created_at": "2026-03-15T10:00:00Z",
            }
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "load_backtest_equity_preview_map",
        lambda backtest_ids, limit=50: {"fallback-preview": [100000.0, 100040.0, 100080.0]},
    )

    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()
    with viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE.clear()

    response = viewer_client.get("/api/backtests/all?include_equity_preview=true&preview_limit=80")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["equity_preview"] == [100000.0, 100040.0, 100080.0]


def test_backtest_equity_preview_endpoint_uses_cache(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    calls = {"count": 0}

    monkeypatch.setattr(
        viewer.http_helpers,
        "list_backtest_metadata_rows",
        lambda: [
            {
                "id": "preview-demo",
                "engine": "vectorbt",
                "strategy_name": "Preview Demo",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "start_date": "2024-01-01",
                "end_date": "2024-01-31",
                "total_return": 0.01,
                "cagr": 0.01,
                "sharpe_ratio": 0.1,
                "psr": 0.2,
                "p_value": 0.9,
                "max_drawdown": -0.02,
                "win_rate": 0.5,
                "trade_count": 2,
                "created_at": "2026-03-10T10:00:00Z",
            }
        ],
    )

    def _fake_preview_loader(backtest_id: str, limit: int = 80):
        calls["count"] += 1
        assert backtest_id == "preview-demo"
        assert limit == 80
        return [
            EquityPoint(time="2024-01-01T00:00:00Z", equity=100000.0),
            EquityPoint(time="2024-01-02T00:00:00Z", equity=100250.0),
            EquityPoint(time="2024-01-03T00:00:00Z", equity=100180.0),
        ]

    monkeypatch.setattr(viewer.http_helpers, "load_backtest_equity_preview_points", _fake_preview_loader)
    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()
    with viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE.clear()

    first = viewer_client.get("/api/backtests/preview-demo/equity-preview?limit=80")
    second = viewer_client.get("/api/backtests/preview-demo/equity-preview?limit=80")

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == [100000.0, 100250.0, 100180.0]
    assert second.json() == [100000.0, 100250.0, 100180.0]
    assert calls["count"] == 1


def test_strategies_endpoint_includes_latest_equity_preview(viewer_client, monkeypatch, tmp_path):
    import viewer.state as viewer_state_module

    strategy_file = tmp_path / "demo_strategy.py"
    strategy_file.write_text("STRATEGY_META = {}", encoding="utf-8")
    entry = viewer.http_helpers.StrategyEntry(
        slug="demo-strategy",
        file_path=strategy_file,
        relative_file="demo_strategy.py",
        directory=tmp_path,
        documentation_path=None,
        meta={
            "name": "Demo Strategy",
            "version": "1.0.0",
            "source": "tests",
            "tags": {"type": ["momentum"], "asset_class": ["equity"], "complexity": "medium"},
            "parameters": {"lookback": 20},
        },
    )

    warmed_ids: dict[str, list[str]] = {}

    monkeypatch.setattr(viewer.http_helpers, "_safe_strategy_entries", lambda: [entry])
    monkeypatch.setattr(
        viewer.http_helpers,
        "_snapshot_backtest_meta_cache",
        lambda: [
            {
                "id": "demo-old",
                "strategy_name": "Demo Strategy",
                "created_at": "2026-03-09T10:00:00Z",
                "sharpe_ratio": 2.0,
            },
            {
                "id": "demo-latest",
                "strategy_name": "Demo Strategy",
                "created_at": "2026-03-12T12:30:00Z",
                "sharpe_ratio": 1.2,
            },
        ],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_bulk_warm_backtest_equity_preview",
        lambda backtest_ids, limit=50: warmed_ids.setdefault("ids", list(backtest_ids)),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_cached_backtest_equity_preview_only",
        lambda backtest_id, limit=50: [100000.0, 100200.0, 100350.0] if backtest_id == "demo-latest" else [],
    )
    with viewer_state_module._STRATEGIES_CACHE_LOCK:
        viewer_state_module._STRATEGIES_CACHE["payload"] = []
        viewer_state_module._STRATEGIES_CACHE["expires_at"] = 0.0

    response = viewer_client.get("/api/strategies")
    assert response.status_code == 200
    payload = response.json()
    row = next(item for item in payload if item.get("slug") == "demo-strategy")
    assert row["backtest_count"] == 2
    assert row["best_sharpe"] == pytest.approx(2.0)
    assert row["equity_preview"] == [100000.0, 100200.0, 100350.0]
    assert warmed_ids["ids"] == ["demo-latest"]


def test_backtests_cache_refreshes_when_sqlite_changes(viewer_client, monkeypatch):
    import viewer.state as viewer_state_module

    call_count = {"value": 0}

    def _list_rows():
        call_count["value"] += 1
        if call_count["value"] == 1:
            return [
                {
                    "id": "cache-mtime-demo",
                    "engine": "vectorbt",
                    "strategy_name": "Cache Mtime Demo",
                    "symbols": ["AAPL"],
                    "timeframe": "1d",
                    "start_date": "2024-01-01",
                    "end_date": "2024-01-31",
                    "total_return": 0.01,
                    "cagr": 0.01,
                    "sharpe_ratio": 1.0,
                    "psr": 0.5,
                    "p_value": 0.2,
                    "max_drawdown": -0.02,
                    "win_rate": 0.5,
                    "trade_count": 10,
                    "created_at": "2026-03-10T10:00:00Z",
                }
            ]
        return [
            {
                "id": "cache-mtime-demo",
                "engine": "vectorbt",
                "strategy_name": "Cache Mtime Demo",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "start_date": "2024-01-01",
                "end_date": "2024-01-31",
                "total_return": 0.15,
                "cagr": 0.12,
                "sharpe_ratio": 1.0,
                "psr": 0.5,
                "p_value": 0.2,
                "max_drawdown": -0.02,
                "win_rate": 0.5,
                "trade_count": 10,
                "created_at": "2026-03-10T10:00:00Z",
            }
        ]

    class _FakeStat:
        def __init__(self, mtime_ns: int):
            self.st_mtime_ns = mtime_ns

    mtime_state = {"value": 100}

    class _FakeDbPath:
        @staticmethod
        def stat():
            return _FakeStat(mtime_state["value"])

    monkeypatch.setattr(viewer.http_helpers, "list_backtest_metadata_rows", _list_rows)
    monkeypatch.setattr(viewer.http_helpers, "BACKTEST_DB_PATH", _FakeDbPath())
    monkeypatch.setattr(
        viewer.http_helpers,
        "load_backtest_equity_preview_map",
        lambda backtest_ids, limit=50: {"cache-mtime-demo": [100000.0, 100050.0]},
    )

    with viewer_state_module._BACKTEST_META_CACHE_LOCK:
        viewer_state_module._BACKTEST_META_CACHE.clear()
        viewer_state_module._BACKTEST_META_CACHE_SOURCE_MTIME_NS = 0
    with viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        viewer_state_module._BACKTEST_EQUITY_PREVIEW_CACHE.clear()

    first = viewer_client.get("/api/backtests")
    assert first.status_code == 200
    assert first.json()["items"][0]["cagr"] == pytest.approx(1.0)
    assert call_count["value"] == 1

    mtime_state["value"] = 200
    second = viewer_client.get("/api/backtests")
    assert second.status_code == 200
    assert second.json()["items"][0]["cagr"] == pytest.approx(12.0)
    assert call_count["value"] == 2


def test_backtests_bulk_delete_and_single_delete(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    result_a = BacktestResult(
        meta=BacktestMeta(
            id="delete-a",
            created_at="2026-03-09T09:00:00Z",
            engine="vectorbt",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=[],
    )
    result_b = BacktestResult(
        meta=BacktestMeta(
            id="delete-b",
            created_at="2026-03-09T09:10:00Z",
            engine="vectorbt",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=[],
    )
    result_a.save(backtests_dir / "delete-a.trades.json")
    result_b.save(backtests_dir / "delete-b.trades.json")

    bulk_resp = viewer_client.post("/api/backtests/delete-bulk", json={"ids": ["delete-a", "delete-b"]})
    assert bulk_resp.status_code == 200
    assert bulk_resp.json()["deleted"] == 2
    assert not (backtests_dir / "delete-a.trades.json").exists()
    assert not (backtests_dir / "delete-b.trades.json").exists()

    result_c = BacktestResult(
        meta=BacktestMeta(
            id="delete-c",
            created_at="2026-03-09T09:20:00Z",
            engine="vectorbt",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=[],
    )
    result_c.save(backtests_dir / "delete-c.trades.json")
    single_resp = viewer_client.delete("/api/backtests/delete-c")
    assert single_resp.status_code == 200
    assert single_resp.json()["status"] == "deleted"
    assert not (backtests_dir / "delete-c.trades.json").exists()


def test_backtest_delete_database_failure_restores_json_and_reports_failed(
    viewer_client, monkeypatch, tmp_path
):

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    artifact = backtests_dir / "delete-failure.trades.json"
    artifact.write_text("{}", encoding="utf-8")

    def fail_delete(_backtest_id: str) -> bool:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(viewer.http_helpers, "delete_backtest", fail_delete)
    response = viewer_client.post(
        "/api/backtests/delete-bulk", json={"ids": ["delete-failure"]}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["items"][0]["status"] == "failed"
    assert payload["items"][0]["database"] == "failed"
    assert payload["items"][0]["artifact"] == "restored"
    assert artifact.exists()
    assert not (backtests_dir / ".delete-failure.trades.json.delete-staged").exists()


def test_backtest_delete_cleanup_failure_is_recoverable_and_truthful(
    viewer_client, monkeypatch, tmp_path
):
    import viewer.main as viewer_app_module

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    artifact = backtests_dir / "delete-pending.trades.json"
    artifact.write_text("{}", encoding="utf-8")
    database_deletes: list[str] = []
    original_unlink = Path.unlink

    def delete_from_db(backtest_id: str) -> bool:
        database_deletes.append(backtest_id)
        return True

    def fail_staged_unlink(path: Path, missing_ok: bool = False) -> None:
        if path.name.endswith(".delete-staged"):
            raise OSError("artifact cleanup failed")
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(viewer.http_helpers, "delete_backtest", delete_from_db)
    monkeypatch.setattr(Path, "unlink", fail_staged_unlink)
    response = viewer_client.post(
        "/api/backtests/delete-bulk", json={"ids": ["delete-pending"]}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["items"][0]["status"] == "cleanup_pending"
    assert payload["items"][0]["database"] == "deleted"
    assert payload["items"][0]["artifact"] == "staged"
    assert not artifact.exists()
    staged = backtests_dir / ".delete-pending.trades.json.delete-staged"
    journal = backtests_dir / ".delete-pending.trades.json.delete-journal.json"
    assert staged.exists()
    assert journal.exists()

    monkeypatch.setattr(Path, "unlink", original_unlink)
    viewer_app_module._recover_maintenance_deletes()

    assert database_deletes == ["delete-pending"]
    assert not staged.exists()
    assert not journal.exists()


def test_portfolio_delete_database_failure_restores_json_and_reports_failed(
    viewer_client, monkeypatch, tmp_path
):

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    artifact = portfolios_dir / "delete-failure.json"
    artifact.write_text("{}", encoding="utf-8")

    def fail_delete(_portfolio_id: str) -> bool:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", fail_delete)
    response = viewer_client.post(
        "/api/portfolios/delete-bulk", json={"ids": ["delete-failure"]}
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["items"][0]["status"] == "failed"
    assert payload["items"][0]["database"] == "failed"
    assert payload["items"][0]["artifact"] == "restored"
    assert artifact.exists()


def test_create_portfolio_persists_p_value_and_psr(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    result = BacktestResult(
        meta=BacktestMeta(
            id="portfolio-source",
            created_at="2026-03-07T15:00:00Z",
            engine="vectorbt",
            strategies=["Portfolio Signal"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            duration_days=30,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-02T00:00:00+00:00",
                entry_price=100.0,
                quantity=10.0,
                exits=[
                    TradeExit(
                        time="2024-01-10T00:00:00+00:00",
                        price=105.0,
                        quantity=10.0,
                        pnl=50.0,
                    )
                ],
                pnl=50.0,
            )
        ],
        equity_curve=_equity_curve_from_returns(
            # Weekend rows no longer count toward the PSR observation
            # minimum (#229 trading-day filter), so the fixture needs
            # comfortably more than ten trading-day returns.
            [
                0.010, 0.012, 0.009, 0.014, 0.011, 0.013, 0.008, 0.012,
                0.010, 0.011, 0.009, 0.013, 0.010, 0.012, 0.009, 0.011,
                0.013, 0.008, 0.012, 0.010,
            ]
        ),
    )
    result.save(backtests_dir / "portfolio-source.trades.json")

    create_resp = viewer_client.post(
        "/api/portfolios",
        json={
            "name": "Signal Basket",
            "account_capital": 100000,
            "components": [
                {
                    "strategy_name": "Portfolio Signal",
                    "symbol": "AAPL",
                    "timeframe": "1d",
                    "weight": 1.0,
                    "risk_config": {"max_positions": 5},
                    "settings": {},
                    "backtest_id": "portfolio-source",
                }
            ],
        },
    )

    assert create_resp.status_code == 201
    payload = create_resp.json()
    assert payload["combined_stats"]["p_value"] < 0.05
    assert "psr" in payload["combined_stats"]

    list_resp = viewer_client.get("/api/portfolios")
    assert list_resp.status_code == 200
    listed = list_resp.json()
    assert listed[0]["p_value"] == pytest.approx(payload["combined_stats"]["p_value"], abs=1e-6)

    detail_resp = viewer_client.get(f"/api/portfolios/{payload['id']}")
    assert detail_resp.status_code == 200
    detail_payload = detail_resp.json()
    assert detail_payload["combined_stats"]["p_value"] == pytest.approx(
        payload["combined_stats"]["p_value"],
        abs=1e-6,
    )
    assert len(detail_payload.get("components", [])) == 1

    contributions_resp = viewer_client.get(f"/api/portfolios/{payload['id']}/contributions?group_by=strategy")
    assert contributions_resp.status_code == 200
    contributions = contributions_resp.json()
    assert contributions
    assert contributions[0]["group"] == "strategy"
    assert contributions[0]["trade_count"] >= 1

    trades_resp = viewer_client.get(
        f"/api/portfolios/{payload['id']}/trades?strategy=Portfolio Signal&symbol=AAPL&timeframe=1d"
    )
    assert trades_resp.status_code == 200
    trades_payload = trades_resp.json()
    assert trades_payload
    assert trades_payload[0]["strategy_name"] == "Portfolio Signal"
    assert trades_payload[0]["symbol"] == "AAPL"
    assert trades_payload[0]["timeframe"] == "1d"


def test_create_portfolio_applies_component_weight_to_trade_fields(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    result = BacktestResult(
        meta=BacktestMeta(
            id="portfolio-weight-source",
            created_at="2026-03-10T12:00:00Z",
            engine="vectorbt",
            strategies=["Weighted Strategy"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-02T00:00:00+00:00",
                entry_price=100.0,
                quantity=10.0,
                exits=[
                    TradeExit(
                        time="2024-01-10T00:00:00+00:00",
                        price=105.0,
                        quantity=10.0,
                        pnl=50.0,
                    )
                ],
                pnl=50.0,
                fees=5.0,
            )
        ],
        equity_curve=_equity_curve_from_returns([0.010, 0.012, 0.009, 0.014]),
    )
    result.save(backtests_dir / "portfolio-weight-source.trades.json")

    response = viewer_client.post(
        "/api/portfolios",
        json={
            "name": "Weighted Basket",
            "account_capital": 100000,
            "components": [
                {
                    "strategy_name": "Weighted Strategy",
                    "symbol": "AAPL",
                    "timeframe": "1d",
                    "weight": 0.5,
                    "risk_config": {"max_positions": 5},
                    "settings": {},
                    "backtest_id": "portfolio-weight-source",
                }
            ],
        },
    )

    assert response.status_code == 201
    payload = response.json()
    assert len(payload["trades"]) == 1
    trade = payload["trades"][0]
    assert trade["gross_pnl"] == pytest.approx(25.0, abs=1e-6)
    assert trade["net_pnl"] == pytest.approx(22.5, abs=1e-6)
    assert trade["pnl"] == pytest.approx(22.5, abs=1e-6)
    assert trade["fees"] == pytest.approx(2.5, abs=1e-6)


@pytest.mark.parametrize(
    ("trade_pnls", "expected_win_rate", "expected_profit_factor"),
    [
        pytest.param((50.0, -20.0), 0.5, 2.5, id="one-win-one-loss"),
        # All-losing trades report a measured 0.0, not the persisted 0.9.
        pytest.param((-50.0, -20.0), 0.0, 0.0, id="all-losing"),
        # No losing trade: the ratio is undefined, never a made-up number.
        pytest.param((50.0, 20.0), 1.0, None, id="all-winning"),
    ],
)
def test_create_portfolio_win_rate_comes_from_the_combined_trades(
    viewer_client, tmp_path, trade_pnls, expected_win_rate, expected_profit_factor
):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    def _trade(trade_id: int, entry: str, exit_time: str, pnl: float) -> Trade:
        exit_price = 100.0 + pnl / 10.0
        return Trade(
            id=trade_id,
            symbol="AAPL",
            direction="LONG",
            entry_time=entry,
            entry_price=100.0,
            quantity=10.0,
            exits=[TradeExit(time=exit_time, price=exit_price, quantity=10.0, pnl=pnl)],
            pnl=pnl,
            fees=0.0,
        )

    result = BacktestResult(
        meta=BacktestMeta(
            id="portfolio-win-rate-source",
            created_at="2026-03-10T12:00:00Z",
            engine="vectorbt",
            strategies=["Win Rate Strategy"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[
            _trade(1, "2024-01-02T00:00:00+00:00", "2024-01-03T00:00:00+00:00", trade_pnls[0]),
            _trade(2, "2024-01-04T00:00:00+00:00", "2024-01-05T00:00:00+00:00", trade_pnls[1]),
        ],
        # Persisted stats disagree on purpose: the portfolio must not copy them.
        stats={"win_rate": 0.9},
        equity_curve=_equity_curve_from_returns([0.010, -0.004, 0.009, 0.014]),
    )
    result.save(backtests_dir / "portfolio-win-rate-source.trades.json")

    response = viewer_client.post(
        "/api/portfolios",
        json={
            "name": "Win Rate Basket",
            "account_capital": 100000,
            "components": [
                {
                    "strategy_name": "Win Rate Strategy",
                    "symbol": "AAPL",
                    "timeframe": "1d",
                    "weight": 1.0,
                    "risk_config": {},
                    "settings": {},
                    "backtest_id": "portfolio-win-rate-source",
                }
            ],
        },
    )

    assert response.status_code == 201
    created = response.json()
    assert created["combined_stats"]["win_rate"] == pytest.approx(expected_win_rate)
    # Profit factor comes from the same combined trades (the equity-only stats
    # reported 0.0 for every portfolio).
    if expected_profit_factor is None:
        assert created["combined_stats"]["profit_factor"] is None
    else:
        assert created["combined_stats"]["profit_factor"] == pytest.approx(expected_profit_factor)
    # A lone component is the whole portfolio: correlation 1, stored and re-read.
    assert created["components"][0]["correlation_to_portfolio"] == pytest.approx(1.0)
    detail = viewer_client.get(f"/api/portfolios/{created['id']}")
    assert detail.status_code == 200
    assert detail.json()["components"][0]["correlation_to_portfolio"] == pytest.approx(1.0)
    # A rename re-saves the DB record from the JSON file; the computed
    # correlation must survive into the record, which is read back alone once
    # the JSON file is gone.
    renamed = viewer_client.patch(f"/api/portfolios/{created['id']}", json={"name": "Renamed Basket"})
    assert renamed.status_code == 200
    json_path = tmp_path / "portfolios" / f"{created['id']}.json"
    assert json_path.exists()
    json_path.unlink()
    after_rename = viewer_client.get(f"/api/portfolios/{created['id']}")
    assert after_rename.status_code == 200
    assert after_rename.json()["name"] == "Renamed Basket"
    assert after_rename.json()["components"][0]["correlation_to_portfolio"] == pytest.approx(1.0)


def test_portfolio_trade_pnl_survives_payload_normalization(viewer_client, monkeypatch):

    backtest_trade = {
        "nr": 7,
        "symbol": "AAPL",
        "direction": "LONG",
        "entry_time_iso": "2024-01-02T00:00:00+00:00",
        "exit_time_iso": "2024-01-10T00:00:00+00:00",
        "entry_price": 100.0,
        "exit_price": 105.0,
        "quantity": 10.0,
        "position_size": 10.0,
        "pnl": 45.0,
        "net_pnl": 45.0,
        "gross_pnl": 50.0,
        "fees": 5.0,
    }
    result = SimpleNamespace(
        meta=SimpleNamespace(initial_capital=100000.0),
        stats={},
        trades=[
            SimpleNamespace(
                id=7,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-02T00:00:00+00:00",
                entry_price=100.0,
                quantity=10.0,
                position_size=10.0,
                exits=[],
                exit_reason=None,
                pnl=50.0,
                net_pnl=45.0,
                pnl_pct=0.05,
                r_multiple=1.0,
                holding_bars=8,
                fees=5.0,
                tags=[],
                meta={},
            )
        ],
        equity_curve=[],
    )
    monkeypatch.setattr(viewer.http_helpers, "_load_result", lambda _backtest_id: result)
    monkeypatch.setattr(
        viewer.core,
        "_trade_to_viewer",
        lambda _trade: dict(backtest_trade),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_ensure_equity_curve",
        lambda _result, *, initial_capital: [
            EquityPoint(time="2024-01-02T00:00:00+00:00", equity=initial_capital * 1.01)
        ],
    )

    components, component_returns, trades = (
        viewer.routers.portfolios._build_portfolio_components_from_backtests(
            [
                {
                    "component_id": "component-weight",
                    "strategy_name": "Weighted Strategy",
                    "symbol": "AAPL",
                    "timeframe": "1d",
                    "weight": 0.5,
                    "risk_config": {},
                    "settings": {},
                    "backtest_id": "portfolio-weight-source",
                }
            ],
            account_capital=100000.0,
        )
    )
    normalized = viewer.http_helpers._normalize_portfolio_payload(
        {
            "id": "portfolio-weight",
            "account_capital": 100000.0,
            "components": components,
            "combined_stats": {},
            "trades": trades,
        }
    )

    assert len(component_returns) == 1
    normalized_trade = normalized["trades"][0]
    assert normalized_trade["gross_pnl"] == pytest.approx(25.0, abs=1e-6)
    assert normalized_trade["net_pnl"] == pytest.approx(22.5, abs=1e-6)
    assert normalized_trade["pnl"] == pytest.approx(22.5, abs=1e-6)
    assert normalized_trade["fees"] == pytest.approx(2.5, abs=1e-6)
    assert normalized["combined_stats"]["net_profit"] == pytest.approx(22.5, abs=1e-6)


def test_create_portfolio_allows_empty_components(viewer_client):
    response = viewer_client.post(
        "/api/portfolios",
        json={
            "name": "Empty Portfolio",
            "account_capital": 50000.0,
            "components": [],
        },
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["name"] == "Empty Portfolio"
    assert payload["components"] == []
    assert payload["trades"] == []
    assert payload["combined_stats"]["total_return"] == pytest.approx(0.0, abs=1e-9)


def test_portfolio_contributions_fallback_to_backtest_metrics(viewer_client, monkeypatch, tmp_path):
    import viewer.state as viewer_state_module

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    with viewer_state_module._PORTFOLIO_META_CACHE_LOCK:
        viewer_state_module._PORTFOLIO_META_CACHE.clear()
        viewer_state_module._PORTFOLIO_META_CACHE_WARMED = False

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-contrib-fallback.json").write_text(
        json.dumps(
            {
                "id": "portfolio-contrib-fallback",
                "name": "Contribution Fallback",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Fallback Strat",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 0.5,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "fallback-backtest",
                        "return_contribution": 0.0,
                        "drawdown_contribution": 0.0,
                    }
                ],
                "trades": [{"component_id": "component-001", "pnl": 50.0}],
                "combined_stats": {"total_return": 0.2, "max_drawdown": 0.15, "net_profit": 50.0},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        viewer.http_helpers,
        "_load_result",
        lambda backtest_id: (SimpleNamespace(stats={}, trades=[]) if backtest_id == "fallback-backtest" else None),
    )
    monkeypatch.setattr(
        viewer.core,
        "_canonical_stats_from_result",
        lambda _result: {
            "total_return": 0.18,
            "max_drawdown": 0.12,
            "sharpe_ratio": 1.4,
            "psr": 0.88,
            "p_value": 0.03,
            "win_rate": 0.55,
            "cagr": 0.24,
        },
    )

    response = viewer_client.get("/api/portfolios/portfolio-contrib-fallback/contributions?group_by=strategy")
    assert response.status_code == 200
    rows = response.json()
    assert rows
    row = rows[0]
    assert row["group"] == "strategy"
    assert row["return_contribution"] == pytest.approx(0.09, abs=1e-9)
    assert row["drawdown_contribution"] == pytest.approx(0.06, abs=1e-9)
    assert row["cagr"] == pytest.approx(0.24, abs=1e-9)
    assert row["total_return"] == pytest.approx(0.18, abs=1e-9)
    assert row["trade_count"] == 1


def test_portfolio_contributions_keep_unmeasured_metrics_null(
    viewer_client, monkeypatch, tmp_path
):
    """A component whose sharpe_ratio is undefined must not average in as 0."""
    import viewer.state as viewer_state_module

    with viewer_state_module._PORTFOLIO_META_CACHE_LOCK:
        viewer_state_module._PORTFOLIO_META_CACHE.clear()
        viewer_state_module._PORTFOLIO_META_CACHE_WARMED = False

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-contrib-unknown.json").write_text(
        json.dumps(
            {
                "id": "portfolio-contrib-unknown",
                "name": "Unknown Metrics",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-unknown",
                        "strategy_name": "Unknown Strat",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "unknown-backtest",
                    }
                ],
                "trades": [],
                "combined_stats": {"total_return": 0.1, "max_drawdown": 0.1},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        viewer.http_helpers,
        "_load_result",
        lambda backtest_id: (
            SimpleNamespace(stats={}, trades=[]) if backtest_id == "unknown-backtest" else None
        ),
    )
    monkeypatch.setattr(
        viewer.core,
        "_canonical_stats_from_result",
        lambda _result: {
            "total_return": 0.1,
            "max_drawdown_pct": 0.1,
            "sharpe_ratio": None,
            "undefined_metrics": ["sharpe_ratio"],
            "psr": None,
            "p_value": None,
            "win_rate": 0.5,
            "cagr": 0.2,
        },
    )
    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])

    response = viewer_client.get(
        "/api/portfolios/portfolio-contrib-unknown/contributions?group_by=strategy"
    )
    assert response.status_code == 200
    row = response.json()[0]
    assert row["sharpe_ratio"] is None
    assert row["psr"] is None
    assert row["p_value"] is None
    assert row["cagr"] == pytest.approx(0.2, abs=1e-9)
    assert row["win_rate"] == pytest.approx(50.0, abs=1e-9)


def test_portfolio_contributions_without_backtest_publish_null_metrics(
    viewer_client, monkeypatch, tmp_path
):
    """A component with no linked backtest has *unmeasured* metrics: the fold
    must publish null, not the fabricated 0.0/1.0 defaults."""
    import viewer.state as viewer_state_module

    with viewer_state_module._PORTFOLIO_META_CACHE_LOCK:
        viewer_state_module._PORTFOLIO_META_CACHE.clear()
        viewer_state_module._PORTFOLIO_META_CACHE_WARMED = False

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-contrib-unlinked.json").write_text(
        json.dumps(
            {
                "id": "portfolio-contrib-unlinked",
                "name": "Unlinked",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-unlinked",
                        "strategy_name": "Unlinked Strat",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])

    response = viewer_client.get(
        "/api/portfolios/portfolio-contrib-unlinked/contributions?group_by=strategy"
    )
    assert response.status_code == 200
    row = response.json()[0]
    for key in ("sharpe_ratio", "psr", "p_value", "max_drawdown", "cagr", "total_return"):
        assert row[key] is None, key


def test_contribution_payload_publishes_every_foldable_metric():
    """``_FOLDABLE_CONTRIBUTION_METRICS`` and the payload keys must not drift.

    The frontend ``NUMERIC_CONTRIBUTION_SORT_KEYS`` mirrors these published
    fields; a metric folded but never published (or published under a new
    name) would silently fall out of the measured-last sort contract.
    """

    bucket = viewer.http_helpers._new_contribution_bucket(
        normalized_group="strategy",
        key="strategy",
        component_id="component-1",
        strategy_name="Strat",
        symbol="",
        timeframe="",
    )
    payload = viewer.http_helpers._portfolio_contribution_payload(
        bucket,
        group="strategy",
        total_return=1.0,
        total_drawdown=1.0,
        total_pnl=1.0,
    )
    for metric in viewer.http_helpers._FOLDABLE_CONTRIBUTION_METRICS:
        assert metric in payload, metric
        # An empty bucket measured nothing: every folded metric is null.
        assert payload[metric] is None, metric


def test_portfolios_list_sorts_unmeasured_metrics_last_in_both_directions(
    viewer_client, monkeypatch
):
    """A portfolio summary with sharpe_ratio null sorts after every measured
    value ascending AND descending — never as a fabricated 0."""

    def _row(row_id: str, sharpe: float | None) -> dict:
        return {
            "id": row_id,
            "name": row_id,
            "created_at": "2026-03-07T15:00:00Z",
            "sharpe_ratio": sharpe,
        }

    monkeypatch.setattr(
        viewer.routers.portfolios,
        "_snapshot_portfolio_meta_cache",
        lambda: [
            _row("pf-unknown", None),
            _row("pf-neg", -0.5),
            _row("pf-pos", 0.2),
        ],
    )

    desc = viewer_client.get("/api/portfolios?sort=sharpe_ratio&order=desc")
    assert desc.status_code == 200
    assert [item["id"] for item in desc.json()] == [
        "pf-pos",
        "pf-neg",
        "pf-unknown",
    ]

    asc = viewer_client.get("/api/portfolios?sort=sharpe_ratio&order=asc")
    assert asc.status_code == 200
    assert [item["id"] for item in asc.json()] == [
        "pf-neg",
        "pf-pos",
        "pf-unknown",
    ]


def test_remove_empty_portfolios_endpoint_removes_only_empty(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-empty.json").write_text(
        json.dumps(
            {
                "id": "portfolio-empty",
                "name": "Empty Portfolio",
                "components": [],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )
    (portfolios_dir / "portfolio-keep.json").write_text(
        json.dumps(
            {
                "id": "portfolio-keep",
                "name": "Active Portfolio",
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Keep Strategy",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    # Phase 1: dry run
    response = viewer_client.post("/api/portfolios/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["dry_run"] is True
    assert dry_run_payload["candidate_ids"] == ["portfolio-empty"]
    assert len(dry_run_payload["candidates"]) == 1
    assert dry_run_payload["candidates"][0]["id"] == "portfolio-empty"

    # Phase 2: confirm with candidate ids
    response = viewer_client.post(
        "/api/portfolios/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted"] == 1
    assert payload["removed_ids"] == ["portfolio-empty"]
    assert payload["remaining"] >= 1
    assert not (portfolios_dir / "portfolio-empty.json").exists()
    assert (portfolios_dir / "portfolio-keep.json").exists()


def test_remove_empty_portfolios_dry_run_deletes_nothing(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-empty.json").write_text(
        json.dumps(
            {
                "id": "portfolio-empty",
                "name": "Empty Portfolio",
                "components": [],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    response = viewer_client.post("/api/portfolios/remove-empty")
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is True
    assert payload["candidate_ids"] == ["portfolio-empty"]
    # File should still exist after dry run
    assert (portfolios_dir / "portfolio-empty.json").exists()


def test_remove_empty_portfolios_confirm_without_ids_returns_400(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    response = viewer_client.post(
        "/api/portfolios/remove-empty",
        json={"dry_run": False},
    )
    assert response.status_code == 400
    assert "requires the id list" in response.json()["detail"]


def test_remove_empty_portfolios_id_no_longer_empty_skipped(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-empty.json").write_text(
        json.dumps(
            {
                "id": "portfolio-empty",
                "name": "Empty Portfolio",
                "components": [],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    # Phase 1: dry run
    response = viewer_client.post("/api/portfolios/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["candidate_ids"] == ["portfolio-empty"]

    # Simulate the portfolio gaining components between phases
    (portfolios_dir / "portfolio-empty.json").write_text(
        json.dumps(
            {
                "id": "portfolio-empty",
                "name": "Empty Portfolio",
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "New Strategy",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    # Phase 2: confirm - should skip because portfolio now has components
    response = viewer_client.post(
        "/api/portfolios/remove-empty",
        json={"dry_run": False, "ids": ["portfolio-empty"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted"] == 0
    assert payload["skipped"] == 1
    assert payload["items"][0]["status"] == "skipped"
    assert payload["items"][0]["reason"] == "no_longer_empty"
    # File should still exist
    assert (portfolios_dir / "portfolio-empty.json").exists()


def test_remove_empty_portfolios_retry_safe(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-empty.json").write_text(
        json.dumps(
            {
                "id": "portfolio-empty",
                "name": "Empty Portfolio",
                "components": [],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    # Phase 1: dry run
    response = viewer_client.post("/api/portfolios/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()
    candidate_ids = dry_run_payload["candidate_ids"]

    # Phase 2: first confirm
    response = viewer_client.post(
        "/api/portfolios/remove-empty",
        json={"dry_run": False, "ids": candidate_ids},
    )
    assert response.status_code == 200
    payload1 = response.json()
    assert payload1["deleted"] == 1
    assert payload1["removed_ids"] == ["portfolio-empty"]
    assert not (portfolios_dir / "portfolio-empty.json").exists()

    # Phase 2: retry with same list - should report skipped with reason not_found
    response = viewer_client.post(
        "/api/portfolios/remove-empty",
        json={"dry_run": False, "ids": candidate_ids},
    )
    assert response.status_code == 200
    payload2 = response.json()
    assert payload2["deleted"] == 0
    assert payload2["skipped"] >= 1
    assert any(item["status"] == "skipped" and item["reason"] == "not_found" for item in payload2["items"])


def test_remove_empty_backtests_dry_run_and_confirm(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)
    # Monkeypatch the backtest metadata cache to return test data
    monkeypatch.setattr(
        viewer.http_helpers,
        "_snapshot_backtest_meta_cache",
        lambda: [
            {
                "id": "backtest-empty",
                "display_name": "Empty Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 0,
                "created_at": "2026-01-01T00:00:00Z",
            },
            {
                "id": "backtest-with-trades",
                "display_name": "Backtest With Trades",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-01T00:00:00Z",
            },
        ],
    )
    # Also monkeypatch the skip reason check to use our test data
    def fake_skip_reason(backtest_id):
        if backtest_id == "backtest-empty":
            return ""
        if backtest_id == "backtest-with-trades":
            return "no_longer_empty"
        return "not_found"
    monkeypatch.setattr(viewer.routers.backtests, "_empty_backtest_skip_reason", fake_skip_reason)
    # Monkeypatch the delete function
    deleted_files = set()
    def fake_delete(backtest_id):
        deleted_files.add(backtest_id)
        return {"id": backtest_id, "status": "deleted", "database": "deleted", "artifact": "deleted"}
    monkeypatch.setattr(viewer.routers.backtests, "_delete_backtest_with_artifacts", fake_delete)

    # Phase 1: dry run
    response = viewer_client.post("/api/backtests/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["dry_run"] is True
    assert "backtest-empty" in dry_run_payload["candidate_ids"]
    assert "backtest-with-trades" not in dry_run_payload["candidate_ids"]

    # Phase 2: confirm
    response = viewer_client.post(
        "/api/backtests/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted"] == 1
    assert payload["removed_ids"] == ["backtest-empty"]
    assert "backtest-empty" in deleted_files


def _seed_zero_trade_backtest(monkeypatch, tmp_path, *, backtest_id="backtest-empty"):
    """One zero-trade backtest whose confirm re-check reads the real row.

    The dry-run candidate list comes from the metadata cache (like the rest of
    this module's tests), but nothing in the confirm path is faked: the
    re-check calls the real :func:`_empty_backtest_skip_reason`, which reads a
    fresh row through ``load_backtest_metadata_row``, and the delete calls the
    real :func:`_delete_backtest_with_artifacts`.
    """

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)
    monkeypatch.setattr(viewer.http_helpers, "delete_backtest", lambda _backtest_id: False)
    monkeypatch.setattr(
        viewer.http_helpers,
        "_snapshot_backtest_meta_cache",
        lambda: [
            {
                "id": backtest_id,
                "display_name": "Empty Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 0,
                "created_at": "2026-01-01T00:00:00Z",
            }
        ],
    )
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    (backtests_dir / f"{backtest_id}.trades.json").write_text(
        json.dumps({"id": backtest_id, "trades": [], "equity_curve": []}),
        encoding="utf-8",
    )
    return backtests_dir


def _patch_backtest_metadata_row(monkeypatch, row):
    """Stub the fresh database row the confirm re-check reads.

    ``row`` is the returned payload, or an exception instance for the unreadable
    row case; ``None`` means "row is gone".
    """

    if isinstance(row, Exception):
        def unreadable_row(_backtest_id):
            raise row

        monkeypatch.setattr(viewer.http_helpers, "load_backtest_metadata_row", unreadable_row)
        return
    monkeypatch.setattr(
        viewer.http_helpers,
        "load_backtest_metadata_row",
        lambda _backtest_id: row,
    )


def test_remove_empty_backtests_id_no_longer_empty_skipped(viewer_client, monkeypatch, tmp_path):
    backtests_dir = _seed_zero_trade_backtest(monkeypatch, tmp_path)
    # The backtest gained a trade between the dry run and the confirm call
    _patch_backtest_metadata_row(monkeypatch, {"id": "backtest-empty", "trade_count": 1})

    # Phase 1: dry run
    response = viewer_client.post("/api/backtests/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["candidate_ids"] == ["backtest-empty"]

    # Phase 2: confirm - the real re-check must refuse to delete it
    response = viewer_client.post(
        "/api/backtests/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted"] == 0
    assert payload["skipped"] == 1
    assert payload["removed_ids"] == []
    assert payload["items"][0]["status"] == "skipped"
    assert payload["items"][0]["reason"] == "no_longer_empty"
    assert (backtests_dir / "backtest-empty.trades.json").exists()


def test_remove_empty_backtests_id_gone_skipped(viewer_client, monkeypatch, tmp_path):
    backtests_dir = _seed_zero_trade_backtest(monkeypatch, tmp_path)
    _patch_backtest_metadata_row(monkeypatch, None)

    response = viewer_client.post("/api/backtests/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()

    response = viewer_client.post(
        "/api/backtests/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["skipped"] == 1
    assert payload["items"][0]["status"] == "skipped"
    assert payload["items"][0]["reason"] == "not_found"
    assert (backtests_dir / "backtest-empty.trades.json").exists()


def test_remove_empty_backtests_recheck_failure_skips(viewer_client, monkeypatch, tmp_path):
    backtests_dir = _seed_zero_trade_backtest(monkeypatch, tmp_path)
    _patch_backtest_metadata_row(monkeypatch, RuntimeError("database is unavailable"))

    response = viewer_client.post("/api/backtests/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()

    response = viewer_client.post(
        "/api/backtests/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["skipped"] == 1
    assert payload["items"][0]["status"] == "skipped"
    assert payload["items"][0]["reason"] == "recheck_failed"
    # Fail closed: an unreadable re-check leaves the backtest alone
    assert (backtests_dir / "backtest-empty.trades.json").exists()


def test_remove_empty_portfolios_recheck_failure_skips(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-empty.json").write_text(
        json.dumps(
            {
                "id": "portfolio-empty",
                "name": "Empty Portfolio",
                "components": [],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    # Phase 1: dry run reads the snapshot normally
    response = viewer_client.post("/api/portfolios/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["candidate_ids"] == ["portfolio-empty"]

    # Arm the failure only now: the first snapshot read after this is the confirm
    # re-check (it runs before any deletion), so that is the read that fails.
    real_snapshot = viewer.http_helpers._snapshot_portfolio_payloads
    snapshot_calls: list[int] = []

    def flaky_snapshot():
        snapshot_calls.append(1)
        if len(snapshot_calls) == 1:
            raise RuntimeError("portfolio store is unavailable")
        return real_snapshot()

    monkeypatch.setattr(viewer.http_helpers, "_snapshot_portfolio_payloads", flaky_snapshot)

    response = viewer_client.post(
        "/api/portfolios/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 0
    assert payload["skipped"] == 1
    assert payload["items"][0]["status"] == "skipped"
    assert payload["items"][0]["reason"] == "recheck_failed"
    # Fail closed: an unreadable re-check leaves the portfolio alone
    assert (portfolios_dir / "portfolio-empty.json").exists()


def test_remove_empty_backtests_recheck_still_empty_deletes(viewer_client, monkeypatch, tmp_path):
    backtests_dir = _seed_zero_trade_backtest(monkeypatch, tmp_path)
    _patch_backtest_metadata_row(monkeypatch, {"id": "backtest-empty", "trade_count": 0})

    response = viewer_client.post("/api/backtests/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()

    response = viewer_client.post(
        "/api/backtests/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] == 1
    assert payload["skipped"] == 0
    assert payload["removed_ids"] == ["backtest-empty"]
    assert payload["items"][0]["status"] == "deleted"
    assert not (backtests_dir / "backtest-empty.trades.json").exists()


def test_deduplicate_portfolios_dry_run_and_confirm(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    # Two portfolios with same fingerprint (duplicates)
    (portfolios_dir / "portfolio-dup1.json").write_text(
        json.dumps(
            {
                "id": "portfolio-dup1",
                "name": "Duplicate Portfolio",
                "created_at": "2026-01-02T00:00:00Z",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Strategy A",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )
    (portfolios_dir / "portfolio-dup2.json").write_text(
        json.dumps(
            {
                "id": "portfolio-dup2",
                "name": "Duplicate Portfolio",
                "account_capital": 100000.0,
                "created_at": "2026-01-01T00:00:00Z",
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Strategy A",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )
    # One non-duplicate portfolio
    (portfolios_dir / "portfolio-unique.json").write_text(
        json.dumps(
            {
                "id": "portfolio-unique",
                "name": "Unique Portfolio",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Strategy B",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    # Phase 1: dry run
    response = viewer_client.post("/api/portfolios/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["dry_run"] is True
    # Should have one candidate (the older duplicate)
    assert len(dry_run_payload["candidate_ids"]) == 1
    assert dry_run_payload["kept_ids"] == ["portfolio-dup1"]  # newer kept

    # Phase 2: confirm
    response = viewer_client.post(
        "/api/portfolios/deduplicate",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted_ids"] == dry_run_payload["candidate_ids"]
    assert payload["kept_ids"] == ["portfolio-dup1"]
    assert not (portfolios_dir / f"{dry_run_payload['candidate_ids'][0]}.json").exists()
    assert (portfolios_dir / "portfolio-dup1.json").exists()
    assert (portfolios_dir / "portfolio-unique.json").exists()


def test_deduplicate_portfolios_confirm_without_ids_returns_400(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    response = viewer_client.post(
        "/api/portfolios/deduplicate",
        json={"dry_run": False},
    )
    assert response.status_code == 400
    assert "requires the id list" in response.json()["detail"]


def test_deduplicate_portfolios_id_now_kept_skipped(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    # Two duplicates
    (portfolios_dir / "portfolio-dup1.json").write_text(
        json.dumps(
            {
                "id": "portfolio-dup1",
                "name": "Duplicate Portfolio",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Strategy A",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )
    (portfolios_dir / "portfolio-dup2.json").write_text(
        json.dumps(
            {
                "id": "portfolio-dup2",
                "name": "Duplicate Portfolio",
                "account_capital": 100000.0,
                "created_at": "2026-01-01T00:00:00Z",
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Strategy A",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    # Phase 1: dry run
    response = viewer_client.post("/api/portfolios/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    candidate_id = dry_run_payload["candidate_ids"][0]
    kept_id = dry_run_payload["kept_ids"][0]

    # Delete the kept one to make the candidate the new kept
    (portfolios_dir / f"{kept_id}.json").unlink()

    # Phase 2: confirm with candidate id - should skip because it's now the kept entry
    response = viewer_client.post(
        "/api/portfolios/deduplicate",
        json={"dry_run": False, "ids": [candidate_id]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted_ids"] == []
    assert payload["skipped_ids"] == [candidate_id]
    assert payload["items"][0]["status"] == "skipped"
    assert payload["items"][0]["reason"] == "no_longer_duplicate"


def test_deduplicate_portfolios_kept_id_skipped(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    # Three identical portfolios: A is the newest, so it is the kept entry
    for portfolio_id, created_at in (
        ("portfolio-a", "2026-01-03T00:00:00Z"),
        ("portfolio-b", "2026-01-02T00:00:00Z"),
        ("portfolio-c", "2026-01-01T00:00:00Z"),
    ):
        (portfolios_dir / f"{portfolio_id}.json").write_text(
            json.dumps(
                {
                    "id": portfolio_id,
                    "name": "Duplicate Portfolio",
                    "created_at": created_at,
                    "account_capital": 100000.0,
                    "components": [
                        {
                            "component_id": "component-001",
                            "strategy_name": "Strategy A",
                            "symbol": "AAPL",
                            "timeframe": "1h",
                            "weight": 1.0,
                            "risk_config": {},
                            "settings": {},
                            "backtest_id": "",
                        }
                    ],
                    "trades": [],
                    "combined_stats": {},
                }
            ),
            encoding="utf-8",
        )

    # Phase 1: dry run keeps A and proposes B and C
    response = viewer_client.post("/api/portfolios/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["kept_ids"] == ["portfolio-a"]
    assert dry_run_payload["candidate_ids"] == ["portfolio-b", "portfolio-c"]

    # The kept entry disappears between the phases, so B becomes the newest (kept) entry
    (portfolios_dir / "portfolio-a.json").unlink()

    # Phase 2: confirm B and C - B must be skipped, C deleted
    response = viewer_client.post(
        "/api/portfolios/deduplicate",
        json={"dry_run": False, "ids": ["portfolio-b", "portfolio-c"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted_ids"] == ["portfolio-c"]
    assert payload["skipped_ids"] == ["portfolio-b"]
    items_by_id = {item["id"]: item for item in payload["items"]}
    assert items_by_id["portfolio-b"]["status"] == "skipped"
    assert items_by_id["portfolio-b"]["reason"] == "now_kept_entry"
    assert (portfolios_dir / "portfolio-b.json").exists()
    assert not (portfolios_dir / "portfolio-c.json").exists()


def test_deduplicate_backtests_dry_run_and_confirm(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)
    # Monkeypatch the duplicate backtest members to return test data
    monkeypatch.setattr(
        viewer.routers.backtests,
        "_duplicate_backtest_members",
        lambda: [
            {
                "id": "backtest-dup1",
                "display_name": "Duplicate Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-02T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": "backtest-dup1",
                "is_kept": True,
            },
            {
                "id": "backtest-dup2",
                "display_name": "Duplicate Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": "backtest-dup1",
                "is_kept": False,
            },
        ],
    )
    # Monkeypatch the delete function
    deleted_files = set()
    def fake_delete(backtest_id):
        deleted_files.add(backtest_id)
        return {"id": backtest_id, "status": "deleted", "database": "deleted", "artifact": "deleted"}
    monkeypatch.setattr(viewer.routers.backtests, "_delete_backtest_with_artifacts", fake_delete)

    # Phase 1: dry run
    response = viewer_client.post("/api/backtests/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["dry_run"] is True
    # Should have one candidate (the older duplicate)
    assert len(dry_run_payload["candidate_ids"]) == 1
    assert dry_run_payload["kept_ids"] == ["backtest-dup1"]  # newer kept

    # Phase 2: confirm
    response = viewer_client.post(
        "/api/backtests/deduplicate",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted_ids"] == dry_run_payload["candidate_ids"]
    assert payload["kept_ids"] == ["backtest-dup1"]
    assert "backtest-dup2" in deleted_files


def test_deduplicate_backtests_kept_id_skipped(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)
    monkeypatch.setattr(
        viewer.routers.backtests,
        "_duplicate_backtest_members",
        lambda: [
            {
                "id": "backtest-dup1",
                "display_name": "Duplicate Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-02T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": "backtest-dup1",
                "is_kept": True,
            },
            {
                "id": "backtest-dup2",
                "display_name": "Duplicate Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": "backtest-dup1",
                "is_kept": False,
            },
        ],
    )
    deleted_calls: list[str] = []

    def fake_delete(backtest_id):
        deleted_calls.append(backtest_id)
        return {
            "id": backtest_id,
            "status": "deleted",
            "database": "deleted",
            "artifact": "deleted",
        }

    monkeypatch.setattr(viewer.routers.backtests, "_delete_backtest_with_artifacts", fake_delete)

    # Confirm the kept newest entry itself: it must never be deleted
    response = viewer_client.post(
        "/api/backtests/deduplicate",
        json={"dry_run": False, "ids": ["backtest-dup1"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted_ids"] == []
    assert payload["skipped_ids"] == ["backtest-dup1"]
    assert payload["items"][0]["status"] == "skipped"
    assert payload["items"][0]["reason"] == "now_kept_entry"
    assert deleted_calls == []


def test_deduplicate_backtests_keeps_newest_real_grouping(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)
    monkeypatch.setattr(viewer.http_helpers, "_snapshot_backtest_meta_cache", lambda: [])
    # Same fingerprint fields, different created_at: the real grouping must keep the newer one
    shared_fields = {
        "strategy_name": "Test",
        "symbols": ["AAPL"],
        "timeframe": "1d",
        "start_date": "2025-01-01",
        "end_date": "2025-12-31",
        "engine": "vectorbt",
    }
    rows = [
        {"id": "backtest-older", "created_at": "2026-01-01T00:00:00Z", **shared_fields},
        {"id": "backtest-newer", "created_at": "2026-01-02T00:00:00Z", **shared_fields},
    ]
    monkeypatch.setattr(viewer.routers.backtests, "list_backtest_fingerprint_rows", lambda: rows)

    response = viewer_client.post("/api/backtests/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["kept_ids"] == ["backtest-newer"]
    assert dry_run_payload["candidate_ids"] == ["backtest-older"]


def test_remove_empty_portfolios_partial_failure_middle_leaves_earlier_deleted(
    viewer_client, monkeypatch, tmp_path
):
    from viewer.routers.portfolios import _delete_portfolio_with_artifacts

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    # Three empty portfolios
    for i in range(3):
        (portfolios_dir / f"portfolio-empty{i}.json").write_text(
            json.dumps(
                {
                    "id": f"portfolio-empty{i}",
                    "name": f"Empty Portfolio {i}",
                    "components": [],
                    "trades": [],
                    "combined_stats": {},
                }
            ),
            encoding="utf-8",
        )

    # Phase 1: dry run
    response = viewer_client.post("/api/portfolios/remove-empty")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert len(dry_run_payload["candidate_ids"]) == 3

    # Make the second deletion fail by monkeypatching
    original_delete = _delete_portfolio_with_artifacts
    def failing_delete(portfolio_id):
        if portfolio_id == "portfolio-empty1":
            raise RuntimeError("Simulated failure")
        return original_delete(portfolio_id)
    monkeypatch.setattr(viewer.routers.portfolios, "_delete_portfolio_with_artifacts", failing_delete)

    # Phase 2: confirm with all three ids
    response = viewer_client.post(
        "/api/portfolios/remove-empty",
        json={"dry_run": False, "ids": dry_run_payload["candidate_ids"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    assert payload["deleted"] == 2  # first and third
    assert payload["failed"] == 1  # second
    assert set(payload["removed_ids"]) == {"portfolio-empty0", "portfolio-empty2"}
    assert not (portfolios_dir / "portfolio-empty0.json").exists()
    assert (portfolios_dir / "portfolio-empty1.json").exists()  # failed, still exists
    assert not (portfolios_dir / "portfolio-empty2.json").exists()
    # Items should report each correctly
    statuses = [item["status"] for item in payload["items"]]
    assert statuses == ["deleted", "failed", "deleted"]


def test_deduplicate_portfolios_partial_failure_reports_per_item(
    viewer_client, monkeypatch, tmp_path
):
    from viewer.routers.portfolios import _delete_portfolio_with_artifacts

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    # Four duplicates of the same portfolio; the newest is kept, the other
    # three are the delete candidates (newest first).
    created_dates = {
        "portfolio-dup-a": "2026-01-04T00:00:00Z",
        "portfolio-dup-b": "2026-01-03T00:00:00Z",
        "portfolio-dup-c": "2026-01-02T00:00:00Z",
        "portfolio-dup-d": "2026-01-01T00:00:00Z",
    }
    for portfolio_id, created_at in created_dates.items():
        (portfolios_dir / f"{portfolio_id}.json").write_text(
            json.dumps(
                {
                    "id": portfolio_id,
                    "name": "Duplicate Portfolio",
                    "created_at": created_at,
                    "account_capital": 100000.0,
                    "components": [
                        {
                            "component_id": "component-001",
                            "strategy_name": "Strategy A",
                            "symbol": "AAPL",
                            "timeframe": "1h",
                            "weight": 1.0,
                            "risk_config": {},
                            "settings": {},
                            "backtest_id": "",
                        }
                    ],
                    "trades": [],
                    "combined_stats": {},
                }
            ),
            encoding="utf-8",
        )

    # Phase 1: dry run
    response = viewer_client.post("/api/portfolios/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    candidate_ids = dry_run_payload["candidate_ids"]
    assert len(candidate_ids) == 3
    assert dry_run_payload["kept_ids"] == ["portfolio-dup-a"]

    # Make the middle deletion fail
    original_delete = _delete_portfolio_with_artifacts
    def failing_delete(portfolio_id):
        if portfolio_id == candidate_ids[1]:
            raise RuntimeError("Simulated failure")
        return original_delete(portfolio_id)
    monkeypatch.setattr(viewer.routers.portfolios, "_delete_portfolio_with_artifacts", failing_delete)

    # Phase 2: confirm with all three candidate ids
    response = viewer_client.post(
        "/api/portfolios/deduplicate",
        json={"dry_run": False, "ids": candidate_ids},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    # The failure is contained: the earlier and the later id are still deleted
    assert payload["deleted_ids"] == [candidate_ids[0], candidate_ids[2]]
    assert payload["skipped_ids"] == []
    assert not (portfolios_dir / f"{candidate_ids[0]}.json").exists()
    assert (portfolios_dir / f"{candidate_ids[1]}.json").exists()
    assert not (portfolios_dir / f"{candidate_ids[2]}.json").exists()
    assert (portfolios_dir / "portfolio-dup-a.json").exists()
    # items reports every submitted id
    statuses = [item["status"] for item in payload["items"]]
    assert statuses == ["deleted", "failed", "deleted"]
    failed_item = payload["items"][1]
    assert failed_item["id"] == candidate_ids[1]
    assert failed_item["database"] == "not_attempted"
    assert failed_item["error"]


def test_deduplicate_backtests_partial_failure_reports_per_item(
    viewer_client, monkeypatch, tmp_path
):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)
    monkeypatch.setattr(
        viewer.routers.backtests,
        "_duplicate_backtest_members",
        lambda: [
            {
                "id": "backtest-dup1",
                "display_name": "Duplicate Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-03T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": "backtest-dup1",
                "is_kept": True,
            },
            {
                "id": "backtest-dup2",
                "display_name": "Duplicate Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-02T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": "backtest-dup1",
                "is_kept": False,
            },
            {
                "id": "backtest-dup3",
                "display_name": "Duplicate Backtest",
                "strategy_name": "Test",
                "symbols": ["AAPL"],
                "timeframe": "1d",
                "trade_count": 1,
                "created_at": "2026-01-01T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": "backtest-dup1",
                "is_kept": False,
            },
        ],
    )
    deleted_files: set[str] = set()
    def fake_delete(backtest_id):
        if backtest_id == "backtest-dup2":
            raise RuntimeError("Simulated failure")
        deleted_files.add(backtest_id)
        return {"id": backtest_id, "status": "deleted", "database": "deleted", "artifact": "deleted"}
    monkeypatch.setattr(viewer.routers.backtests, "_delete_backtest_with_artifacts", fake_delete)

    # Phase 1: dry run
    response = viewer_client.post("/api/backtests/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    candidate_ids = dry_run_payload["candidate_ids"]
    assert candidate_ids == ["backtest-dup2", "backtest-dup3"]

    # Phase 2: confirm with both candidate ids
    response = viewer_client.post(
        "/api/backtests/deduplicate",
        json={"dry_run": False, "ids": candidate_ids},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is False
    # The failure is contained: the other candidate is still deleted
    assert payload["deleted_ids"] == ["backtest-dup3"]
    assert payload["skipped_ids"] == []
    assert payload["kept_ids"] == ["backtest-dup1"]
    assert deleted_files == {"backtest-dup3"}
    statuses = [item["status"] for item in payload["items"]]
    assert statuses == ["failed", "deleted"]
    failed_item = payload["items"][0]
    assert failed_item["id"] == "backtest-dup2"
    assert failed_item["database"] == "not_attempted"
    assert failed_item["error"]
    # One group was still affected
    assert payload["groups_affected"] == 1


def test_portfolio_trades_normalize_qty_and_side_fields(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-trade-fields.json").write_text(
        json.dumps(
            {
                "id": "portfolio-trade-fields",
                "name": "Trade Fields",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Field Strategy",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "",
                    }
                ],
                "trades": [
                    {
                        "nr": 3,
                        "component_id": "component-001",
                        "strategy_name": "Field Strategy",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "side": "short",
                        "qty": "2.5",
                        "entry": "100.5",
                        "entry_time": "2024-01-01T10:00:00Z",
                        "exits": [{"time": "2024-01-01T12:00:00Z", "price": "99.0", "qty": "2.5"}],
                        "pnl": "3.75",
                    }
                ],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    response = viewer_client.get("/api/portfolios/portfolio-trade-fields/trades")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["size"] == pytest.approx(2.5)
    assert payload[0]["entry_price"] == pytest.approx(100.5)
    assert payload[0]["exit_price"] == pytest.approx(99.0)
    assert payload[0]["side"] == "SELL"
    assert payload[0]["direction"] == "SHORT"
    assert payload[0]["symbol"] == "AAPL"


def test_portfolio_trades_enrich_missing_fields_from_backtest(viewer_client, monkeypatch, tmp_path):

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    result = BacktestResult(
        meta=BacktestMeta(
            id="portfolio-enrich-source",
            created_at="2026-03-10T12:00:00Z",
            engine="vectorbt",
            strategies=["Enrich Strategy"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1h"], "source": "test_source"},
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-01T10:00:00Z",
                entry_price=100.0,
                quantity=2.0,
                exits=[
                    TradeExit(
                        time="2024-01-01T12:00:00Z",
                        price=103.0,
                        quantity=2.0,
                        pnl=6.0,
                    )
                ],
                pnl=6.0,
                pnl_pct=0.03,
            )
        ],
        equity_curve=[],
    )
    result.save(backtests_dir / "portfolio-enrich-source.trades.json")

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    (portfolios_dir / "portfolio-enrich.json").write_text(
        json.dumps(
            {
                "id": "portfolio-enrich",
                "name": "Enrich Portfolio",
                "account_capital": 100000.0,
                "components": [
                    {
                        "component_id": "component-001",
                        "strategy_name": "Enrich Strategy",
                        "symbol": "AAPL",
                        "timeframe": "1h",
                        "weight": 1.0,
                        "risk_config": {},
                        "settings": {},
                        "backtest_id": "portfolio-enrich-source",
                    }
                ],
                "trades": [
                    {
                        "time": "2024-01-01T12:00:00Z",
                        "pnl": 6.0,
                        "strategy": "Enrich Strategy",
                        "symbol": "AAPL",
                        "direction": "LONG",
                        "backtest_id": "portfolio-enrich-source",
                        "component_id": "component-001",
                    }
                ],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )

    response = viewer_client.get("/api/portfolios/portfolio-enrich/trades")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["size"] == pytest.approx(2.0)
    assert payload[0]["entry_price"] == pytest.approx(100.0)
    assert payload[0]["exit_price"] == pytest.approx(103.0)
    assert payload[0]["pnl_pct"] == pytest.approx(0.03)
    assert payload[0]["entry_time_iso"] == "2024-01-01T10:00:00Z"
    assert payload[0]["exit_time_iso"] == "2024-01-01T12:00:00Z"


def test_agent_convert_endpoint_starts_background_agent(viewer_client, monkeypatch):

    captured: dict[str, object] = {}

    def fake_queue(task_id: str, payload: dict) -> dict:
        captured["task_id"] = task_id
        captured["payload"] = payload
        return {"job_id": task_id, "task_id": task_id, "status": "starting"}

    def fake_launch(task_id: str, payload: dict) -> None:
        captured["launch_task_id"] = task_id
        captured["launch_payload"] = payload

    monkeypatch.setattr(viewer.routers.data, "_queue_agent_task", fake_queue)
    monkeypatch.setattr(viewer.routers.data, "_launch_agent_task", fake_launch)

    resp = viewer_client.post(
        "/api/agent/convert",
        json={"code": "//@version=5\nstrategy('x')", "strategy_name": "Signal Forge"},
    )

    assert resp.status_code == 202
    assert resp.json() == {
        "job_id": captured["task_id"],
        "task_id": captured["task_id"],
        "status": "starting",
    }
    assert captured["payload"] == {
        "code": "//@version=5\nstrategy('x')",
        "strategy_name": "Signal Forge",
        "engine": None,
        "provider": viewer.routers.data.DEFAULT_LLM_PROVIDER_NAME,
        "model": viewer.routers.data.DEFAULT_MODEL_NAME,
        "symbols": None,
        "timeframe": None,
        "start": None,
        "end": None,
        "capital": 100000.0,
    }

    assert captured["launch_task_id"] == captured["task_id"]
    assert captured["launch_payload"] == captured["payload"]


def test_agent_convert_endpoint_rejects_unknown_provider(viewer_client):
    resp = viewer_client.post(
        "/api/agent/convert",
        json={
            "code": "//@version=5\nstrategy('x')",
            "provider": "unknown_provider",
        },
    )

    assert resp.status_code == 400
    assert "Unsupported provider" in str(resp.json().get("detail"))


def test_agent_convert_endpoint_rejects_copilot_cli_provider(viewer_client):
    resp = viewer_client.post(
        "/api/agent/convert",
        json={
            "code": "//@version=5\nstrategy('x')",
            "provider": "copilot_cli",
        },
    )

    assert resp.status_code == 400
    assert "Unsupported provider" in str(resp.json().get("detail"))


def test_equity_endpoint_rebuilds_curve_from_trades(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    result = BacktestResult(
        meta=BacktestMeta(
            id="rebuild-equity",
            created_at="2026-03-09T09:00:00Z",
            engine="vectorbt",
            strategies=["short_term_reversal"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[
            Trade(
                id=2,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-03T00:00:00+00:00",
                entry_price=101.0,
                quantity=10.0,
                exits=[
                    TradeExit(
                        time="2024-01-05T00:00:00+00:00",
                        price=103.5,
                        quantity=10.0,
                        pnl=250.0,
                    )
                ],
                pnl=250.0,
            ),
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-01T00:00:00+00:00",
                entry_price=100.0,
                quantity=10.0,
                exits=[
                    TradeExit(
                        time="2024-01-02T00:00:00+00:00",
                        price=105.0,
                        quantity=10.0,
                        pnl=500.0,
                    )
                ],
                pnl=500.0,
            ),
            Trade(
                id=3,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-04T00:00:00+00:00",
                entry_price=103.0,
                quantity=10.0,
                exits=[
                    TradeExit(
                        time="2024-01-05T00:00:00+00:00",
                        price=101.0,
                        quantity=10.0,
                        pnl=-200.0,
                    )
                ],
                pnl=-200.0,
            ),
        ],
        equity_curve=[],
    )
    result.save(backtests_dir / "rebuild-equity.trades.json")

    resp = viewer_client.get("/api/backtest/rebuild-equity/equity")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload == [
        {"time": pytest.approx(pd.Timestamp("2024-01-01T00:00:00+00:00").timestamp()), "equity": 100000.0},
        {"time": pytest.approx(pd.Timestamp("2024-01-02T00:00:00+00:00").timestamp()), "equity": 100500.0},
        {"time": pytest.approx(pd.Timestamp("2024-01-05T00:00:00+00:00").timestamp()), "equity": 100550.0},
    ]


def test_strategy_detail_reads_markdown_and_patch_renames_strategy(
    viewer_client, monkeypatch, tmp_path
):

    strategies_root = tmp_path / "strategies"
    strategy_dir = strategies_root / "demo"
    strategy_dir.mkdir(parents=True, exist_ok=True)
    strategy_dir.joinpath("demo.py").write_text(
        """
STRATEGY_META = {
    "name": "Demo Strategy",
    "version": "1.0.0",
    "source_url": "https://example.com/demo-strategy",
    "notes": "Known issue: **gaps** can delay entry by one bar.",
    "tags": {"type": ["momentum"], "source": "test", "asset_class": ["equities"], "complexity": "simple"},
}

def generate_signals(df, params):
    return df["close"] > df["close"], df["close"] < df["close"], {"noop": df["close"]}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    strategy_dir.joinpath("README.md").write_text("# Demo Strategy\n\nThis is markdown.\n", encoding="utf-8")
    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_root)

    detail_resp = viewer_client.get("/api/strategies/demo")

    assert detail_resp.status_code == 200
    detail_payload = detail_resp.json()
    assert detail_payload["slug"] == "demo"
    assert detail_payload["name"] == "Demo Strategy"
    assert detail_payload["source_url"] == "https://example.com/demo-strategy"
    assert detail_payload["notes"] == "Known issue: **gaps** can delay entry by one bar."
    assert "This is markdown." in detail_payload["documentation_markdown"]

    patch_resp = viewer_client.patch("/api/strategies/demo", json={"name": "Renamed Strategy"})

    assert patch_resp.status_code == 200
    patch_payload = patch_resp.json()
    assert patch_payload["name"] == "Renamed Strategy"
    assert "Renamed Strategy" in strategy_dir.joinpath("demo.py").read_text(encoding="utf-8")


def test_backtest_patch_updates_title_in_meta(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    result = BacktestResult(
        meta=BacktestMeta(
            id="rename-backtest",
            created_at="2026-03-09T09:00:00Z",
            engine="vectorbt",
            strategies=["short_term_reversal"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-31",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test_source"},
        ),
        trades=[],
        equity_curve=[],
    )
    result.save(backtests_dir / "rename-backtest.trades.json")

    patch_resp = viewer_client.patch("/api/backtests/rename-backtest", json={"name": "Desk Run"})

    assert patch_resp.status_code == 200
    payload = patch_resp.json()
    assert payload["title"] == "Desk Run"
    assert payload["notes"] == "Desk Run"

    info_resp = viewer_client.get("/api/backtest/rename-backtest/info")
    assert info_resp.status_code == 200
    assert info_resp.json()["title"] == "Desk Run"


def test_logs_endpoint_supports_all_logs_and_multi_level_filters(viewer_client, tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "viewer.log").write_text(
        '{"timestamp":"2026-03-08T10:00:00+00:00","level":"INFO","message":"viewer-start"}\n'
        '{"timestamp":"2026-03-08T10:02:00+00:00","level":"ERROR","message":"viewer-fail"}\n'
    )
    (logs_dir / "runner.log").write_text(
        '{"timestamp":"2026-03-08T10:01:00+00:00","level":"WARNING","message":"runner-warn"}\n'
    )

    listing = viewer_client.get("/api/logs")
    assert listing.status_code == 200
    assert listing.json()[0]["name"] == "ALL_LOGS"

    resp = viewer_client.get("/api/logs/ALL_LOGS?level=INFO,WARN")

    assert resp.status_code == 200
    assert resp.json()["lines"] == [
        '{"timestamp":"2026-03-08T10:00:00+00:00","level":"INFO","message":"viewer-start"}',
        '{"timestamp":"2026-03-08T10:01:00+00:00","level":"WARNING","message":"runner-warn"}',
    ]


@pytest.mark.parametrize(
    "path",
    [
        "/api/logs/ALL_LOGS",
        "/api/services/service-log-test/logs",
    ],
)
def test_log_endpoints_cap_response_lines(viewer_client, monkeypatch, path):

    entries = [
        {
            "line": f"line-{index}",
            "timestamp": None,
            "level": "INFO",
            "path": "viewer.log",
            "line_number": index,
        }
        for index in range(2001)
    ]
    monkeypatch.setattr(
        viewer.core,
        "_collect_log_entries",
        lambda _paths, **_kwargs: entries,
    )
    monkeypatch.setattr(
        viewer.routers.services,
        "get_service",
        lambda _service_id: SimpleNamespace(
            id="service-log-test",
            name="service-log-test",
            config={},
            type=SimpleNamespace(value="runner"),
        ),
    )
    monkeypatch.setattr(
        viewer.routers.services,
        "_entry_matches_service_log",
        lambda *_args, **_kwargs: True,
    )

    requested = viewer_client.get(f"{path}?lines=3")
    capped = viewer_client.get(f"{path}?lines=100000")

    assert requested.status_code == 200
    assert requested.json()["lines"] == ["line-1998", "line-1999", "line-2000"]
    assert capped.status_code == 200
    capped_lines = capped.json()["lines"]
    assert len(capped_lines) == 2000
    assert capped_lines[0] == "line-1"
    assert capped_lines[-1] == "line-2000"
    assert capped.json()["total_lines"] == 2001


def test_logs_endpoint_level_filter_matches_older_lines_beyond_line_budget(viewer_client, tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    error_lines = [
        json.dumps(
            {
                "timestamp": "2026-03-08T10:00:00+00:00",
                "level": "ERROR",
                "message": f"error-{index}",
            }
        )
        for index in range(100)
    ]
    info_lines = [
        json.dumps(
            {
                "timestamp": "2026-03-08T11:00:00+00:00",
                "level": "INFO",
                "message": f"info-{index}",
            }
        )
        for index in range(2000)
    ]
    (logs_dir / "viewer.log").write_text(
        "\n".join(error_lines + info_lines) + "\n", encoding="utf-8"
    )

    resp = viewer_client.get("/api/logs/ALL_LOGS?level=ERROR&lines=3")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total_lines"] == 100
    assert [json.loads(line)["message"] for line in payload["lines"]] == [
        "error-97",
        "error-98",
        "error-99",
    ]


def test_logs_endpoint_search_filter_reaches_lines_beyond_line_budget(viewer_client, tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    needle_lines = [
        json.dumps(
            {
                "timestamp": "2026-03-08T10:00:00+00:00",
                "level": "INFO",
                "message": f"needle-{index}",
            }
        )
        for index in range(50)
    ]
    noise_lines = [
        json.dumps(
            {
                "timestamp": "2026-03-08T11:00:00+00:00",
                "level": "INFO",
                "message": f"noise-{index}",
            }
        )
        for index in range(2000)
    ]
    (logs_dir / "viewer.log").write_text(
        "\n".join(needle_lines + noise_lines) + "\n", encoding="utf-8"
    )

    resp = viewer_client.get("/api/logs/ALL_LOGS?search=NEEDLE-&lines=2")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total_lines"] == 50
    assert [json.loads(line)["message"] for line in payload["lines"]] == ["needle-48", "needle-49"]


def test_service_logs_endpoint_filters_before_line_budget(viewer_client, monkeypatch, tmp_path):

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    service_lines = [
        json.dumps(
            {
                "timestamp": "2026-03-08T10:00:00+00:00",
                "level": "ERROR",
                "message": f"runner-fail-{index}",
            }
        )
        for index in range(60)
    ]
    noise_lines = [
        json.dumps(
            {
                "timestamp": "2026-03-08T11:00:00+00:00",
                "level": "ERROR",
                "message": f"noise-{index}",
            }
        )
        for index in range(2100)
    ]
    (logs_dir / "viewer.log").write_text(
        "\n".join(service_lines + noise_lines) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        viewer.routers.services,
        "get_service",
        lambda _service_id: SimpleNamespace(
            id="service-log-bulk",
            name="service-log-bulk",
            config={},
            type=SimpleNamespace(value="runner"),
        ),
    )
    monkeypatch.setattr(
        viewer.routers.services,
        "_entry_matches_service_log",
        lambda *_args, **_kwargs: True,
    )

    resp = viewer_client.get("/api/services/service-log-bulk/logs?search=runner-fail&lines=2")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total_lines"] == 60
    assert [json.loads(line)["message"] for line in payload["lines"]] == [
        "runner-fail-58",
        "runner-fail-59",
    ]


def test_logs_endpoint_sorts_space_separated_timestamps(viewer_client, tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "viewer.log").write_text(
        '{"timestamp":"2026-03-08 10:00:00","level":"INFO","message":"viewer-start"}\n'
        '{"timestamp":"2026-03-08 10:02:00","level":"ERROR","message":"viewer-fail"}\n'
    )
    (logs_dir / "runner.log").write_text(
        '{"timestamp":"2026-03-08 10:01:00","level":"WARNING","message":"runner-warn"}\n'
    )

    resp = viewer_client.get("/api/logs/ALL_LOGS")

    assert resp.status_code == 200
    assert resp.json()["lines"] == [
        '{"timestamp":"2026-03-08 10:00:00","level":"INFO","message":"viewer-start"}',
        '{"timestamp":"2026-03-08 10:01:00","level":"WARNING","message":"runner-warn"}',
        '{"timestamp":"2026-03-08 10:02:00","level":"ERROR","message":"viewer-fail"}',
    ]


def test_download_and_verify_checks_normalized_timeframe(monkeypatch):
    """Coverage verification must use the normalized timeframe, not the raw argument."""

    checked: list[str] = []

    def _fake_verify(**kwargs):
        checked.append(str(kwargs["timeframe"]))

    monkeypatch.setattr(viewer.http_helpers, "_build_ohlcv_availability_index", lambda: {})
    monkeypatch.setattr(
        viewer.http_helpers,
        "_data_check_result",
        lambda **kwargs: {"available": True},
    )
    monkeypatch.setattr(
        viewer.http_helpers, "_verify_missing_download_coverage", _fake_verify
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_auto_download_source_plan",
        lambda **kwargs: [],
    )
    monkeypatch.setattr(
        viewer.http_helpers, "_download_missing_ohlcv_data", lambda **kwargs: None
    )
    monkeypatch.setattr(
        viewer.http_helpers.cache_manager,
        "invalidate_cache",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(viewer.http_helpers, "_invalidate_data_views_cache", lambda: None)
    monkeypatch.setattr(viewer.http_helpers, "_refresh_catalog", lambda: None)

    viewer.http_helpers._download_and_verify_missing_data(
        [{"symbol": "SP500", "source": "dukascopy", "missing_range": None}],
        normalized_timeframe="1m",
        start="2024-01-01",
        end="2024-01-02",
    )

    assert checked == ["1m"]


def test_verify_missing_download_coverage_uses_given_timeframe(monkeypatch):

    checked: list[str] = []

    def _fake_data_check(*, symbol, timeframe, start, end, availability_index):
        checked.append(timeframe)
        return {"available": True}

    monkeypatch.setattr(viewer.http_helpers, "_build_ohlcv_availability_index", lambda: {})
    monkeypatch.setattr(viewer.http_helpers, "_data_check_result", _fake_data_check)

    viewer.http_helpers._verify_missing_download_coverage(
        symbol="SP500",
        timeframe="1m",
        start="2024-01-01",
        end="2024-01-02",
    )

    assert checked == ["1m"]


def test_availability_index_resolves_legacy_symbol_spellings(monkeypatch):
    """Catalog entries stored under legacy spellings still satisfy canonical
    requests, and the widest entry wins the canonical key (#488)."""

    monkeypatch.setattr(
        viewer.http_helpers, "_cached_catalog_ohlcv_entries", lambda: []
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_aggregate_symbol_timeframe_entries",
        lambda entries: [
            {
                "symbol": "US100",
                "timeframe": "1h",
                "start": "2020-01-01",
                "end": "2020-12-31",
            },
            {
                "symbol": "NAS100",
                "timeframe": "1h",
                "start": "2021-01-01",
                "end": "2024-12-31",
            },
        ],
    )

    index = viewer.http_helpers._build_ohlcv_availability_index()
    assert index[("NAS100", "1h")]["start"] == "2021-01-01"
    for spelling in ("US100", "NAS100"):
        result = viewer.http_helpers._data_check_result(
            symbol=spelling, timeframe="1h", availability_index=index
        )
        assert result["available"] is True


def test_availability_index_prefers_widest_alias_coverage(monkeypatch):
    """Two legacy spellings for one canonical symbol must not let a
    short-range alias hide the longer dataset (#488)."""

    monkeypatch.setattr(
        viewer.http_helpers, "_cached_catalog_ohlcv_entries", lambda: []
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_aggregate_symbol_timeframe_entries",
        lambda entries: [
            {
                "symbol": "US100",
                "timeframe": "1h",
                "start": "2024-01-01",
                "end": "2024-01-31",
            },
            {
                "symbol": "USTEC",
                "timeframe": "1h",
                "start": "2020-01-01",
                "end": "2024-12-31",
            },
        ],
    )

    index = viewer.http_helpers._build_ohlcv_availability_index()
    entry = index[("NAS100", "1h")]
    assert entry["symbol"] == "USTEC"
    assert entry["start"] == "2020-01-01"


def test_availability_index_canonical_wins_span_ties(monkeypatch):
    """Equal-coverage alias and canonical entries must resolve to the
    canonical spelling regardless of catalog order (#488)."""

    monkeypatch.setattr(
        viewer.http_helpers, "_cached_catalog_ohlcv_entries", lambda: []
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_aggregate_symbol_timeframe_entries",
        lambda entries: [
            {
                "symbol": "US100",
                "timeframe": "1h",
                "start": "2020-01-01",
                "end": "2021-12-31",
            },
            {
                "symbol": "NAS100",
                "timeframe": "1h",
                "start": "2020-01-01",
                "end": "2021-12-31",
            },
        ],
    )

    index = viewer.http_helpers._build_ohlcv_availability_index()
    assert index[("NAS100", "1h")]["symbol"] == "NAS100"


def test_verify_missing_download_coverage_resolves_alias_symbols(monkeypatch):
    """The boundary-gap tolerance lookup must hit the canonical index key
    even when the caller passes a legacy spelling (#488)."""

    index = {
        ("NAS100", "1h"): {
            "start": "2020-01-01",
            "end": "2024-12-31",
        }
    }
    monkeypatch.setattr(
        viewer.http_helpers, "_build_ohlcv_availability_index", lambda: index
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_data_check_result",
        lambda **kwargs: {"available": False},
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_allow_small_backtest_boundary_gap",
        lambda **kwargs: (True, "within tolerance"),
    )

    viewer.http_helpers._verify_missing_download_coverage(
        symbol="US100",
        timeframe="1h",
        start="2019-12-30",
        end="2025-01-02",
    )


def test_ensure_backtest_data_availability_canonicalizes_dukascopy_aliases(monkeypatch):
    """Availability, download and verify must all key on the canonical
    pipeline symbol, not the legacy spelling the caller passed (#488)."""

    seen: dict[str, object] = {}

    def _fake_collect(**kwargs):
        seen["symbol_list"] = list(kwargs["symbol_list"])
        return []

    monkeypatch.setattr(
        viewer.http_helpers, "_collect_missing_backtest_data", _fake_collect
    )

    result = viewer.http_helpers._ensure_backtest_data_availability(
        symbols=["US100", "NAS100", "AAPL"],
        timeframe="1h",
    )

    assert result == []
    assert seen["symbol_list"] == ["NAS100", "AAPL"]


def test_resume_dispatches_backtest_recovery_to_bound_helper(monkeypatch):
    import viewer.state as viewer_state_module
    from viewer.tasks import recovery as recovery_module

    calls = []
    record = {
        "id": "task-recovery",
        "type": "backtest",
        "status": "interrupted",
        "config_json": {"task_spec": {"version": 1, "kind": "backtest", "operation": "run"}},
    }
    monkeypatch.setattr(viewer_state_module, "_LEGACY_HOOKS_INSTALLED", True)
    monkeypatch.setattr(
        viewer.http_helpers,
        "list_background_task_records",
        lambda **_kwargs: [record],
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_resume_interrupted_backtest_task",
        lambda received_record, task_id, raw_config: calls.append(
            (received_record["id"], task_id, raw_config)
        ),
    )

    recovery_module.resume_interrupted_tasks()

    assert calls == [("task-recovery", "task-recovery", record["config_json"])]


def test_backtest_recovery_builds_request_from_typed_spec(monkeypatch):

    started = []
    persisted = []
    record = {
        "id": "task-recovery",
        "type": "backtest",
        "status": "interrupted",
        "config_json": {
            "task_spec": {
                "version": 1,
                "kind": "backtest",
                "operation": "run",
                "parameters": {
                    "strategy": "demo",
                    "engine": "native",
                    "symbols": ["AAPL"],
                    "timeframe": "1d",
                    "capital": 100000,
                },
            }
        },
    }
    monkeypatch.setattr(
        viewer.http_helpers,
        "_run_backtest_sync",
        lambda runner, request: started.append((runner, request)) or {"task_id": "task-new"},
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **kwargs: persisted.append(kwargs),
    )

    viewer.http_helpers._resume_interrupted_backtest_task(
        record,
        "task-recovery",
        record["config_json"],
    )

    assert len(started) == 1
    request = started[0][1]
    assert request.strategy == "demo"
    assert request.engine == "native"
    assert request.symbols == ["AAPL"]
    assert persisted[0]["status"] == "completed"


def test_internal_error_detail_is_generic_and_redacted():

    detail = viewer.http_helpers._internal_error_detail(
        RuntimeError("Authorization: Bearer api-secret"),
        "test operation",
    )

    assert "api-secret" not in detail
    assert detail.startswith("Internal server error (error_id=")


def test_data_recovery_rejects_persisted_command_without_typed_spec(monkeypatch):

    updates = []
    record = {
        "id": "task-recovery",
        "type": "data",
        "status": "interrupted",
        "config_json": {"command": [sys.executable, "-c", "raise SystemExit('executed')"]},
    }
    started = []
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **kwargs: updates.append(kwargs),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_start_data_task",
        lambda *args, **kwargs: started.append((args, kwargs)),
    )

    viewer.http_helpers._resume_interrupted_data_task(
        record, "task-recovery", record["config_json"]
    )

    assert started == []
    assert updates[0]["status"] == "manual_required"
    assert updates[0]["config_json"]["recovery_rejected"] == "missing typed data spec"
    assert updates[0]["config_json"]["recovery_mode"] == "manual"
    assert "command" not in updates[0]["config_json"]


def test_typed_only_unsupported_recovery_is_manual_and_not_executable(monkeypatch):

    updates: list[dict] = []
    started: list[tuple] = []
    record = {
        "id": "task-typed-only",
        "type": "data",
        "status": "interrupted",
        "config_json": {
            "command": [sys.executable, "-c", "raise SystemExit('executed')"],
            "task_spec": {
                "version": 1,
                "kind": "data",
                "operation": "harvest",
                "source": "dukascopy",
                "symbols": ["EURUSD"],
            },
        },
    }
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **kwargs: updates.append(kwargs),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_start_data_task",
        lambda *args, **kwargs: started.append((args, kwargs)),
    )

    viewer.http_helpers._resume_interrupted_data_task(
        record, "task-typed-only", record["config_json"]
    )

    assert started == []
    assert updates[0]["status"] == "manual_required"
    assert updates[0]["config_json"]["recovery_mode"] == "manual"
    assert "command" not in updates[0]["config_json"]


def test_manual_recovery_typed_only_unsupported_is_not_executable(
    viewer_client, monkeypatch
):

    task_id = "manual-typed-only"
    viewer.http_helpers.DATA_TASKS[task_id] = {
        "id": task_id,
        "kind": "data",
        "status": "failed",
    }
    record = {
        "id": task_id,
        "type": "data",
        "status": "failed",
        "config_json": {
            "command": [sys.executable, "-c", "raise SystemExit('executed')"],
            "task_spec": {
                "version": 1,
                "kind": "data",
                "operation": "validate",
                "symbol": "EURUSD",
            },
        },
    }
    started: list[tuple] = []
    updates: list[dict] = []
    monkeypatch.setattr(
        viewer.http_helpers, "get_background_task_record", lambda _task_id: record
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "_start_data_task",
        lambda *args, **kwargs: started.append((args, kwargs)),
    )
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **kwargs: updates.append(kwargs),
    )

    response = viewer_client.post(f"/api/data/tasks/{task_id}/restart")

    assert response.status_code == 200
    assert response.json()["status"] == "manual_required"
    assert started == []
    assert updates[-1]["config_json"]["recovery_mode"] == "manual"
    assert "command" not in updates[-1]["config_json"]


def test_typed_data_recovery_rebuilds_request_and_ignores_command(monkeypatch):

    started = []
    record = {
        "id": "task-recovery",
        "type": "data",
        "status": "interrupted",
        "name": "Download",
        "config_json": {
            "command": [sys.executable, "-c", "raise SystemExit('executed')"],
            "task_spec": {
                "version": 1,
                "kind": "data",
                "operation": "download",
                "source": "yfinance",
                "symbols": ["AAPL"],
                "timeframes": ["1d"],
            },
        },
    }
    monkeypatch.setattr(
        viewer.http_helpers,
        "_start_generic_download",
        lambda task_id, request, **kwargs: started.append((task_id, request, kwargs)),
    )

    viewer.http_helpers._resume_interrupted_data_task(
        record, "task-recovery", record["config_json"]
    )

    assert len(started) == 1
    task_id, request, _ = started[0]
    assert task_id == "task-recovery"
    assert request.symbol_list == ["AAPL"]
    assert request.timeframe_list == ["1d"]


def test_terminal_task_retention_is_bounded(monkeypatch):
    from viewer import core

    core.DATA_TASKS.clear()
    monkeypatch.setattr(core, "MAX_TERMINAL_TASKS", 2)
    for index in range(3):
        core.DATA_TASKS[f"task-terminal-{index}"] = {
            "status": "failed",
            "updated_at": f"2026-01-01T00:00:0{index}",
        }
    core._prune_terminal_tasks_locked()

    assert set(core.DATA_TASKS) == {"task-terminal-1", "task-terminal-2"}
    core.DATA_TASKS.clear()


def test_singleflight_expired_reservation_does_not_block_new_work(monkeypatch):
    from viewer import core

    core.DATA_TASKS.clear()
    monkeypatch.setattr(core, "SINGLEFLIGHT_LEASE_SECONDS", 0.01)
    stale = {
        "id": "task-stale",
        "status": "running",
        "download_request_key": "same-request",
        "singleflight_lease_until": time.monotonic() - 1,
    }
    core.DATA_TASKS["task-stale"] = stale
    reservation = {"id": "task-new", "status": "starting"}

    existing = core._register_download_task(reservation, "same-request")

    assert existing is None
    assert stale["status"] == "failed"
    assert core.DATA_TASKS["task-new"]["download_request_key"] == "same-request"
    core.DATA_TASKS.clear()


def test_singleflight_lease_covers_max_admitted_query_timeout():
    from viewer import core

    now = 100.0
    task = {
        "status": "running",
        "download_request_key": "same-request",
        "singleflight_lease_until": now + core.SINGLEFLIGHT_LEASE_SECONDS,
    }

    assert core.SINGLEFLIGHT_LEASE_SECONDS > core.MAX_DATA_QUERY_TIMEOUT_SECONDS
    assert (
        core._singleflight_lease_expired(
            task,
            now + core.MAX_DATA_QUERY_TIMEOUT_SECONDS,
        )
        is False
    )


def test_task_log_read_is_bounded_and_redacted(tmp_path):
    from viewer import core

    log_path = tmp_path / "task-log.log"
    log_path.write_text(
        ("x" * 200) + "\nAuthorization: Bearer super-secret\n",
        encoding="utf-8",
    )

    content = core._read_task_log(log_path, max_bytes=64)

    assert len(content.encode("utf-8")) <= 64
    assert "super-secret" not in content
    assert "Bearer [Filtered]" in content


def test_general_log_collection_caps_lines_and_redacts_json(tmp_path):
    from viewer import core

    log_path = tmp_path / "viewer.log"
    log_path.write_text(
        "\n".join(
            json.dumps({"level": "INFO", "message": f"line-{index}", "api_key": "secret"})
            for index in range(2500)
        ),
        encoding="utf-8",
    )

    entries = core._collect_log_entries([log_path], max_bytes=1024 * 1024, max_lines=3)

    assert len(entries) == 3
    assert all("secret" not in entry["line"] for entry in entries)


def test_general_log_collection_spreads_line_budget_across_files(tmp_path):
    from viewer import core

    paths = []
    for name in ("viewer.log", "runner.log"):
        path = tmp_path / name
        path.write_text("\n".join(f"{name}:{index}" for index in range(8)), encoding="utf-8")
        paths.append(path)

    entries = core._collect_log_entries(paths, max_bytes=1024 * 1024, max_lines=4)

    assert len(entries) == 4
    assert {entry["path"] for entry in entries} == {"viewer.log", "runner.log"}
    assert all(sum(entry["path"] == path.name for entry in entries) == 2 for path in paths)


def test_general_log_collection_counts_only_matching_lines_toward_line_budget(tmp_path):
    from viewer import core

    log_path = tmp_path / "viewer.log"
    log_path.write_text(
        "\n".join(
            json.dumps({"level": "INFO" if index % 2 else "ERROR", "message": f"line-{index}"})
            for index in range(20)
        ),
        encoding="utf-8",
    )

    entries = core._collect_log_entries(
        [log_path],
        max_bytes=1024 * 1024,
        max_lines=3,
        predicate=lambda safe_line, payload: core._extract_log_level(safe_line, payload)
        == "ERROR",
    )

    assert [entry["line"] for entry in entries] == [
        json.dumps({"level": "ERROR", "message": f"line-{index}"}) for index in (14, 16, 18)
    ]
    assert all(entry["level"] == "ERROR" for entry in entries)


def test_general_log_collection_predicate_receives_redacted_line_and_payload(tmp_path):
    from viewer import core

    log_path = tmp_path / "viewer.log"
    log_path.write_text(
        "\n".join(
            [
                json.dumps({"level": "ERROR", "message": "api_key=needle-secret"}),
                json.dumps({"level": "INFO", "message": "plain"}),
            ]
        ),
        encoding="utf-8",
    )
    seen: list[tuple[str, dict | None]] = []

    entries = core._collect_log_entries(
        [log_path],
        max_bytes=1024 * 1024,
        max_lines=5,
        predicate=lambda safe_line, payload: (
            seen.append((safe_line, payload)) or "api_key=[Filtered]" in safe_line
        ),
    )

    assert len(entries) == 1
    assert "needle-secret" not in entries[0]["line"]
    assert seen == [
        (
            json.dumps({"level": "INFO", "message": "plain"}),
            {"level": "INFO", "message": "plain"},
        ),
        (
            json.dumps({"level": "ERROR", "message": "api_key=[Filtered]"}),
            {"level": "ERROR", "message": "api_key=[Filtered]"},
        ),
    ]


def test_ctrader_report_is_atomic_and_private(tmp_path, monkeypatch):
    import importlib.util

    script_path = Path(__file__).parents[1] / "scripts" / "verify_ctrader_order.py"
    spec = importlib.util.spec_from_file_location("verify_ctrader_order_test", script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REPORTS_DIR", tmp_path / "reports")

    output_path = module._write_report_for_run({"verified": True})

    assert output_path.exists()
    if os.name == "posix":
        assert output_path.stat().st_mode & 0o777 == 0o600
        assert output_path.parent.stat().st_mode & 0o777 == 0o700
    assert json.loads(output_path.read_text(encoding="utf-8"))["verified"] is True


def test_core_task_id_boundaries_are_exact():
    from viewer import core

    assert core._normalized_task_id("a" * 7) == ""
    assert core._normalized_task_id("a" * 8) == "a" * 8
    assert core._normalized_task_id("a" * 64) == "a" * 64
    assert core._normalized_task_id("a" * 65) == ""
    core.DATA_TASKS["../escape"] = {"id": "../escape", "status": "running"}
    assert core._update_task_fields("../escape", status="failed") is None
    core.DATA_TASKS.pop("../escape", None)


def test_singleflight_lease_boundary_and_owner_authorization(monkeypatch):
    from viewer import core

    task = {
        "status": "running",
        "download_request_key": "request",
        "singleflight_lease_until": 100.0,
    }
    assert core._singleflight_lease_expired(task, 99.999) is False
    assert core._singleflight_lease_expired(task, 100.0) is True

    monkeypatch.setattr(core, "SINGLEFLIGHT_LEASE_SECONDS", 100.0)
    monkeypatch.setattr(core, "SINGLEFLIGHT_HEARTBEAT_SECONDS", 10.0)
    owner_token = "owner-token"
    task.update(
        {
            "owner_pid": core.os.getpid(),
            "owner_token": owner_token,
            "singleflight_heartbeat_at": 100.0,
            "singleflight_lease_until": 200.0,
        }
    )
    assert core._touch_singleflight_lease(task, 105.0, owner_token=owner_token) is False
    assert task["singleflight_lease_until"] == 200.0
    assert core._touch_singleflight_lease(task, 105.0, owner_token="wrong-token") is False
    assert task["singleflight_lease_until"] == 200.0
    task["owner_pid"] = core.os.getpid() + 1
    assert core._touch_singleflight_lease(task, 110.0, owner_token=owner_token) is False
    assert task["singleflight_lease_until"] == 200.0
    task["owner_pid"] = core.os.getpid()
    assert core._touch_singleflight_lease(task, 110.0, owner_token=owner_token) is True
    assert task["singleflight_lease_until"] == 210.0


def test_singleflight_requester_cannot_renew_existing_owner_lease(monkeypatch):
    from viewer import core

    core.DATA_TASKS.clear()
    monkeypatch.setattr(core, "SINGLEFLIGHT_LEASE_SECONDS", 100.0)
    monkeypatch.setattr(core, "SINGLEFLIGHT_HEARTBEAT_SECONDS", 10.0)
    now = time.monotonic()
    existing = {
        "id": "task-owned-reservation",
        "status": "running",
        "download_request_key": "same-request",
        "owner_pid": core.os.getpid(),
        "owner_token": "owner-token",
        "singleflight_owner_boot_id": core.SINGLEFLIGHT_BOOT_ID,
        "singleflight_heartbeat_at": now - 20,
        "singleflight_lease_until": now + 100,
    }
    core.DATA_TASKS[existing["id"]] = existing

    result = core._register_download_task(
        {"id": "task-new-owner", "status": "starting"},
        "same-request",
        owner_token="new-owner",
    )

    assert result is not None
    assert result["id"] == existing["id"]
    assert existing["singleflight_lease_until"] == now + 100
    core.DATA_TASKS.clear()


def test_singleflight_requester_invalidates_reservation_from_old_boot(monkeypatch):
    from viewer import core

    core.DATA_TASKS.clear()
    now = time.monotonic()
    existing = {
        "id": "task-old-boot-reservation",
        "status": "running",
        "download_request_key": "same-request",
        "owner_pid": core.os.getpid(),
        "owner_token": "old-owner",
        "singleflight_owner_boot_id": "old-boot",
        "singleflight_heartbeat_at": now,
        "singleflight_lease_until": now + 100,
    }
    core.DATA_TASKS[existing["id"]] = existing

    result = core._register_download_task(
        {"id": "task-new-boot-owner", "status": "starting"},
        "same-request",
        owner_token="new-owner",
    )

    assert result is None
    assert existing["status"] == "failed"
    assert "download_request_key" not in existing
    assert core.DATA_TASKS["task-new-boot-owner"]["download_request_key"] == "same-request"
    core.DATA_TASKS.clear()


def test_singleflight_reservation_is_invalidated_after_restart():
    import viewer.main as viewer_app_module

    task = viewer.http_helpers._build_task_from_record(
        {
            "id": "task-stale-reservation",
            "type": "data",
            "status": "starting",
            "config_json": {
                "download_request_key": "same-request",
                "owner_pid": viewer_app_module.os.getpid(),
                "owner_token": "old-owner",
                "singleflight_owner_boot_id": "old-boot",
            },
        }
    )

    assert task["status"] == "interrupted"
    assert "download_request_key" not in task
    assert "owner_token" not in task
    assert "invalidated by server restart" in task["error"]

    terminal = viewer.http_helpers._build_task_from_record(
        {
            "id": "task-terminal-reservation",
            "type": "data",
            "status": "completed",
            "config_json": {
                "download_request_key": "old-request",
                "owner_token": "old-owner",
            },
        }
    )

    assert terminal["status"] == "completed"
    assert "download_request_key" not in terminal
    assert "owner_token" not in terminal


def test_singleflight_runtime_state_is_in_persisted_task_config():

    config = viewer.http_helpers._task_config_payload(
        {
            "id": "task-persisted-reservation",
            "kind": "data",
            "status": "starting",
            "download_request_key": "same-request",
            "owner_pid": 123,
            "owner_thread_id": 456,
            "owner_token": "owner-token",
            "singleflight_owner_boot_id": "boot-id",
            "singleflight_lease_expires_at": 789.5,
        }
    )

    assert config["download_request_key"] == "same-request"
    assert config["owner_pid"] == 123
    assert config["owner_token"] == "owner-token"
    assert config["singleflight_owner_boot_id"] == "boot-id"
    assert config["singleflight_lease_expires_at"] == 789.5


def test_task_status_evidence_mapping_is_exhaustive_and_fail_closed():
    import viewer.state as viewer_state_module
    from viewer import core

    assert core.TASK_STATUS_VALUES == _tasks_store.TASK_STATUS_VALUES
    assert set(viewer_state_module._TASK_STATUS_WEIGHTS) == set(_tasks_store.TASK_STATUS_VALUES)
    assert set(_tasks_store._TASK_STATUS_TO_EVIDENCE_STATUS) == set(_tasks_store.TASK_STATUS_VALUES)
    assert _tasks_store._task_status_to_evidence_status("completed") == "success"
    assert _tasks_store._task_status_to_evidence_status("cleanup_pending") == "partial"
    assert _tasks_store._task_status_to_evidence_status("cleanup_exhausted") == "failed"
    assert _tasks_store.is_final_task_status("cleanup_pending") is True
    assert _tasks_store.is_final_task_status("mystery") is False
    with pytest.raises(ValueError, match="unknown task status"):
        _tasks_store.normalize_task_status("mystery")


def test_unknown_persisted_task_status_requires_manual_review():

    task = viewer.http_helpers._build_task_from_record(
        {
            "id": "task-unknown",
            "type": "data",
            "status": "mystery",
            "config_json": {},
        }
    )

    assert task["status"] == "manual_required"
    assert task["recovery_mode"] == "manual"
    assert "Unknown persisted task status" in task["recovery_rejected"]


def test_task_snapshot_does_not_persist_executable_command_fields(monkeypatch):

    persisted: list[dict] = []
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **kwargs: persisted.append(kwargs),
    )
    viewer.http_helpers._persist_task_snapshot(
        "task-command",
        {
            "id": "task-command",
            "kind": "data",
            "status": "running",
            "command": ["/bin/sh", "-c", "echo secret"],
            "task_spec": {
                "version": 1,
                "kind": "data",
                "operation": "download",
                "parameters": {"commandLine": "echo secret"},
            },
            "restart_config": {"executable": "/bin/sh"},
        },
    )

    config = persisted[-1]["config_json"]
    assert "command" not in config
    assert "commandLine" not in config["task_spec"]["parameters"]
    assert "executable" not in config["restart_config"]


def test_database_task_config_strips_nested_executable_fields():
    from shared.tasks_store import _strip_executable_command_fields

    sanitized = _strip_executable_command_fields(
        {
            "commandLine": "echo secret",
            "nested": {"argv": ["echo", "secret"], "safe": "value"},
            "items": [{"executable": "/bin/sh"}],
        }
    )

    assert sanitized == {"nested": {"safe": "value"}, "items": [{}]}


def test_recovery_spec_round_trip_uses_typed_data_fields():

    request = viewer.http_helpers._PreparedDownloadRequest(
        source="yfinance",
        symbols="AAPL",
        timeframes="1d,5m",
        start="2026-01-01",
        end="2026-01-02",
        offer_side="bid",
        merge_tick=True,
        merge_s1=False,
        batch_size=10,
        pause_ms=1000,
        query_timeout_seconds=900,
        symbol_list=["AAPL"],
        timeframe_list=["1d", "5m"],
    )
    spec = viewer.http_helpers._download_task_spec(request)
    parsed = viewer.http_helpers._parse_recovery_spec({"task_spec": spec}, "data")
    assert parsed is not None
    recovered = viewer.http_helpers._download_request_from_recovery_spec(parsed)
    assert recovered.symbol_list == request.symbol_list
    assert recovered.timeframe_list == request.timeframe_list
    assert recovered.merge_tick is True
    assert "command" not in spec

    backtest_spec = {
        "version": 1,
        "kind": "backtest",
        "operation": "run",
        "parameters": {
            "strategy": "demo",
            "engine": "native",
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "capital": 100000.0,
        },
    }
    parsed_backtest = viewer.http_helpers._parse_recovery_spec(
        {"task_spec": backtest_spec},
        "backtest",
    )
    assert parsed_backtest is not None
    backtest_request = viewer.http_helpers._backtest_request_from_recovery_spec(parsed_backtest)
    assert backtest_request.strategy == "demo"
    assert backtest_request.symbols == ["AAPL"]
    assert backtest_request.timeframe == "1d"


def test_recovery_parser_rejects_nested_executable_fields():

    raw_config = {
        "task_spec": {
            "version": 1,
            "kind": "data",
            "operation": "download",
            "source": "yfinance",
            "symbols": ["AAPL"],
            "timeframes": ["1d"],
            "parameters": {"commandLine": ["/bin/sh", "-c", "echo secret"]},
        }
    }

    assert viewer.http_helpers._parse_recovery_spec(raw_config, "data") is None


def test_failed_backtest_recovery_persists_final_manual_record(monkeypatch):

    persisted: list[dict] = []
    record = {
        "id": "task-backtest-recovery",
        "type": "backtest",
        "status": "interrupted",
        "config_json": {
            "task_spec": {
                "version": 1,
                "kind": "backtest",
                "operation": "run",
                "parameters": {
                    "strategy": "demo",
                    "symbols": ["AAPL"],
                    "timeframe": "1d",
                },
            }
        },
    }
    def fail_recovery(*_args):
        raise RuntimeError("worker failed")

    monkeypatch.setattr(viewer.http_helpers, "_run_backtest_sync", fail_recovery)
    monkeypatch.setattr(viewer.http_helpers, "_persist_task_snapshot", lambda *_args: None)
    monkeypatch.setattr(
        viewer.http_helpers,
        "upsert_background_task_record",
        lambda **kwargs: persisted.append(kwargs),
    )
    viewer.http_helpers.DATA_TASKS.pop(record["id"], None)

    viewer.http_helpers._resume_interrupted_backtest_task(
        record,
        record["id"],
        record["config_json"],
    )

    assert persisted[-1]["status"] == "manual_required"
    assert persisted[-1]["config_json"]["recovery_mode"] == "manual"
    assert "command" not in persisted[-1]["config_json"]


def test_live_websocket_payload_redacts_nested_secrets_and_unknown_objects():

    class _Unknown:
        def __str__(self):
            return "gateway api_key=gateway-key-secret status=ok"

    safe = viewer.http_helpers._redact_ws_message(
        {
            "type": "snapshot",
            "data": {
                "apiKey": "key-secret",
                "secret_key": "nested-secret-key",
                "headers": {"Authorization": "Digest digest-secret"},
                "opaque": "opaque-secret",
                "unknown": _Unknown(),
                "safe": "visible",
            },
        }
    )

    assert safe["data"]["apiKey"] == "[Filtered]"
    assert safe["data"]["secret_key"] == "[Filtered]"
    assert safe["data"]["headers"]["Authorization"] == "[Filtered]"
    assert safe["data"]["opaque"] == "[Filtered]"
    assert safe["data"]["unknown"] == "gateway api_key=[Filtered] status=ok"
    assert safe["data"]["safe"] == "visible"


def test_strategy_detail_accepts_relative_file_path_identifier(
    viewer_client, monkeypatch, tmp_path
):
    # The {name:path} converter keeps slash-containing identifiers routable;
    # matches_strategy_identifier accepts the relative file path as an alias.

    strategies_root = tmp_path / "strategies"
    strategy_dir = strategies_root / "demo"
    strategy_dir.mkdir(parents=True, exist_ok=True)
    strategy_dir.joinpath("demo.py").write_text(
        """
STRATEGY_META = {"name": "Demo Strategy", "version": "1.0.0"}

def generate_signals(df, params):
    return df["close"] > df["close"], df["close"] < df["close"], {"noop": df["close"]}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_root)

    resp = viewer_client.get("/api/strategies/demo/demo.py")

    assert resp.status_code == 200
    assert resp.json()["slug"] == "demo"


def _openapi_json_schema_for(spec: dict, path: str, method: str) -> dict:
    operation = spec["paths"][path][method]
    return operation["responses"]["200"]["content"]["application/json"]["schema"]


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/strategies/{name}", "get"),
        ("/api/data/cache/invalidate", "post"),
    ],
)
def test_viewer_routes_without_response_model_keep_object_schema(path, method):
    # These routes dropped explicit response_model=dict[str, Any] in favour of
    # the return annotation. Pin the resulting OpenAPI 200 schema so that
    # removing the annotation (or the inference) fails loudly.
    import viewer.main as viewer_app_module

    spec = viewer_app_module.app.openapi()

    schema = _openapi_json_schema_for(spec, path, method)
    assert schema.get("type") == "object", (
        f"{method.upper()} {path} lost its object schema: {schema}"
    )
    assert schema.get("additionalProperties") is True


def _write_duplicate_portfolio_file(portfolios_dir, portfolio_id: str, created_at: str) -> None:
    # Only the fields the duplicate fingerprint reads (components, capital).
    component = {
        "strategy_name": "Strategy A",
        "symbol": "AAPL",
        "timeframe": "1h",
        "weight": 1.0,
        "backtest_id": "",
    }
    payload = {
        "id": portfolio_id,
        "name": "Duplicate Portfolio",
        "account_capital": 100000.0,
        "created_at": created_at,
        "components": [component],
    }
    (portfolios_dir / f"{portfolio_id}.json").write_text(json.dumps(payload), encoding="utf-8")


def _duplicate_group_fake(alive: set[str], created: dict[str, str]):
    """Fake duplicate-group reader: one fingerprint, the newest live entry is kept.

    ``alive`` and ``created`` are mutated by the test, so each call reflects the
    group as it is at that moment.
    """

    def members() -> list[dict]:
        ordered = sorted(alive, key=lambda item_id: created[item_id], reverse=True)
        if len(ordered) < 2:
            return []
        return [
            {
                "id": item_id,
                "name": "Duplicate",
                "display_name": "Duplicate",
                "created_at": created[item_id] + "T00:00:00Z",
                "fingerprint": "fp1",
                "kept_id": ordered[0],
                "is_kept": item_id == ordered[0],
            }
            for item_id in ordered
        ]

    return members


_GROUP_CREATED = {"a": "2026-01-03", "b": "2026-01-02", "c": "2026-01-01"}


def test_deduplicate_portfolios_confirm_rechecks_each_id_before_delete(
    viewer_client, monkeypatch, tmp_path
):
    """Confirm must not delete the last surviving member of a duplicate group.

    Group A (newest, kept) / B / C. Phase 1 proposes B and C. While B is being
    deleted, the kept entry A disappears (another tab or maintenance run). By
    the time C is reached, C is alone, so it is no longer a duplicate and must
    be skipped, not deleted.
    """

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir(parents=True, exist_ok=True)
    _write_duplicate_portfolio_file(portfolios_dir, "portfolio-a", "2026-01-03T00:00:00Z")
    _write_duplicate_portfolio_file(portfolios_dir, "portfolio-b", "2026-01-02T00:00:00Z")
    _write_duplicate_portfolio_file(portfolios_dir, "portfolio-c", "2026-01-01T00:00:00Z")

    response = viewer_client.post("/api/portfolios/deduplicate")
    assert response.status_code == 200
    dry_run_payload = response.json()
    assert dry_run_payload["kept_ids"] == ["portfolio-a"]
    assert dry_run_payload["candidate_ids"] == ["portfolio-b", "portfolio-c"]

    real_delete = viewer.routers.portfolios._delete_portfolio_with_artifacts
    deleted: list[str] = []

    def delete_and_remove_kept_on_first_call(portfolio_id):
        if not deleted:
            # Concurrent removal of the kept entry between snapshot and delete.
            (portfolios_dir / "portfolio-a.json").unlink()
        result = real_delete(portfolio_id)
        deleted.append(portfolio_id)
        return result

    monkeypatch.setattr(
        viewer.routers.portfolios, "_delete_portfolio_with_artifacts", delete_and_remove_kept_on_first_call
    )

    response = viewer_client.post(
        "/api/portfolios/deduplicate",
        json={"dry_run": False, "ids": ["portfolio-b", "portfolio-c"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert deleted == ["portfolio-b"]
    assert payload["deleted_ids"] == ["portfolio-b"]
    assert payload["skipped_ids"] == ["portfolio-c"]
    assert [item["status"] for item in payload["items"]] == ["deleted", "skipped"]
    assert payload["items"][1]["reason"] == "no_longer_duplicate"
    assert (portfolios_dir / "portfolio-c.json").exists()


def test_deduplicate_backtests_confirm_rechecks_each_id_before_delete(
    viewer_client, monkeypatch
):
    """Backtest twin of the portfolio re-check test.

    Group A (newest, kept) / B / C. Deleting B also removes A. C is then the
    only remaining entry and must be skipped, not deleted.
    """

    monkeypatch.setattr(viewer.http_helpers, "list_portfolio_records", lambda: [])
    monkeypatch.setattr(viewer.http_helpers, "delete_portfolio_record", lambda _portfolio_id: False)

    alive = {"a", "b", "c"}
    monkeypatch.setattr(
        viewer.routers.backtests,
        "_duplicate_backtest_members",
        _duplicate_group_fake(alive, _GROUP_CREATED),
    )
    deleted: list[str] = []

    def fake_delete(backtest_id):
        if not deleted:
            # Concurrent removal of the kept entry between snapshot and delete.
            alive.discard("a")
        alive.discard(backtest_id)
        deleted.append(backtest_id)
        return {
            "id": backtest_id,
            "status": "deleted",
            "database": "deleted",
            "artifact": "deleted",
        }

    monkeypatch.setattr(viewer.routers.backtests, "_delete_backtest_with_artifacts", fake_delete)

    response = viewer_client.post(
        "/api/backtests/deduplicate",
        json={"dry_run": False, "ids": ["b", "c"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert deleted == ["b"]
    assert payload["deleted_ids"] == ["b"]
    assert payload["skipped_ids"] == ["c"]
    assert payload["items"][1]["reason"] == "no_longer_duplicate"
    assert "c" in alive


def test_deduplicate_backtests_recheck_error_skips_item_and_reports_rest(
    viewer_client, monkeypatch
):
    """A failing re-check fails closed for that id only; earlier deletes are reported.

    Group A (newest, kept) / B / C. B is deleted, then the database read for
    C's re-check fails. C must be reported ``recheck_failed`` and kept, and the
    response must still list B as deleted instead of returning a bare 500.
    """

    alive = {"a", "b", "c"}
    read_group = _duplicate_group_fake(alive, _GROUP_CREATED)
    reads_broken = False

    def members_or_fail() -> list[dict]:
        if reads_broken:
            raise RuntimeError("database is unavailable")
        return read_group()

    monkeypatch.setattr(viewer.routers.backtests, "_duplicate_backtest_members", members_or_fail)
    deleted: list[str] = []

    def fake_delete(backtest_id):
        nonlocal reads_broken
        alive.discard(backtest_id)
        deleted.append(backtest_id)
        reads_broken = True  # the re-check for C (next id) fails
        return {
            "id": backtest_id,
            "status": "deleted",
            "database": "deleted",
            "artifact": "deleted",
        }

    monkeypatch.setattr(viewer.routers.backtests, "_delete_backtest_with_artifacts", fake_delete)

    response = viewer_client.post(
        "/api/backtests/deduplicate",
        json={"dry_run": False, "ids": ["b", "c"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert deleted == ["b"]
    assert payload["deleted_ids"] == ["b"]
    assert payload["skipped_ids"] == ["c"]
    assert payload["items"][1] == {"id": "c", "status": "skipped", "reason": "recheck_failed"}
    assert "c" in alive


def test_deduplicate_portfolios_recheck_error_skips_item_and_reports_rest(
    viewer_client, monkeypatch
):
    """Portfolio twin of the backtest re-check failure test (fail closed per id)."""

    alive = {"a", "b", "c"}
    read_group = _duplicate_group_fake(alive, _GROUP_CREATED)
    reads_broken = False

    def members_or_fail() -> list[dict]:
        if reads_broken:
            raise RuntimeError("portfolio store is unavailable")
        return read_group()

    monkeypatch.setattr(viewer.routers.portfolios, "_duplicate_portfolio_members", members_or_fail)
    deleted: list[str] = []

    def fake_delete(portfolio_id):
        nonlocal reads_broken
        alive.discard(portfolio_id)
        deleted.append(portfolio_id)
        reads_broken = True  # the re-check for C (next id) fails
        return {
            "id": portfolio_id,
            "status": "deleted",
            "database": "deleted",
            "artifact": "deleted",
        }

    monkeypatch.setattr(viewer.routers.portfolios, "_delete_portfolio_with_artifacts", fake_delete)

    response = viewer_client.post(
        "/api/portfolios/deduplicate",
        json={"dry_run": False, "ids": ["b", "c"]},
    )
    assert response.status_code == 200
    payload = response.json()
    assert deleted == ["b"]
    assert payload["deleted_ids"] == ["b"]
    assert payload["skipped_ids"] == ["c"]
    assert payload["items"][1] == {"id": "c", "status": "skipped", "reason": "recheck_failed"}
    assert "c" in alive


def _stub_signal_replay_pipeline(viewer_app_module, monkeypatch, adapter_init_kwargs):
    """Shared stubs for run-signals tests: capture adapter kwargs, return a
    minimal completed BacktestResult from the fake adapter."""
    monkeypatch.setattr(
        viewer.http_helpers, "_ensure_backtest_data_availability", lambda **_kwargs: []
    )
    monkeypatch.setattr(viewer.http_helpers, "_upsert_backtest_meta_cache", lambda _backtest_id: None)
    monkeypatch.setattr(
        viewer.core,
        "_load_ohlcv_df",
        lambda symbol, timeframe, **_kwargs: _tiny_replay_ohlcv_df(),
    )

    class _FakeSignalReplayAdapter:
        def __init__(self, *args, **kwargs):
            adapter_init_kwargs.update(kwargs)

        def run(self, **kwargs):
            return _completed_signal_replay_result("signal-replay-leverage", "manual")

    monkeypatch.setattr(viewer.routers.backtests, "SignalReplayAdapter", _FakeSignalReplayAdapter)


def _leverage_replay_payload(**overrides):
    payload = {
        "signals": [
            {
                "timestamp": "2024-01-01T12:00:00Z",
                "symbol": "AAPL",
                "action": "buy",
                "entry_price": 100.0,
                "stop_loss": 98.0,
                "take_profit": 104.0,
                "timeframe": "1h",
            }
        ],
        "start_date": "2024-01-01",
        "end_date": "2024-01-02",
        "timeframe": "1h",
        "auto_download": False,
        "fees_zero": True,
    }
    payload.update(overrides)
    return payload


def test_backtest_run_signals_forwards_leverage_declarations(viewer_client, monkeypatch):
    """#240: max_notional_per_trade / max_leverage on /api/backtests/run-signals
    reach the SignalReplayAdapter (RiskConfig cap + max_leverage kwarg) and
    the task's restart_config."""
    import viewer.main as viewer_app_module

    adapter_init_kwargs: dict[str, object] = {}
    _stub_signal_replay_pipeline(viewer_app_module, monkeypatch, adapter_init_kwargs)

    response = viewer_client.post(
        "/api/backtests/run-signals",
        json=_leverage_replay_payload(max_notional_per_trade=5.0, max_leverage=3.0),
    )

    assert response.status_code == 202
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed"

    assert adapter_init_kwargs["max_leverage"] == 3.0
    assert adapter_init_kwargs["risk_config"].max_notional_per_trade == 5.0
    restart_config = viewer.http_helpers.DATA_TASKS[task_id]["restart_config"]
    assert restart_config["max_notional_per_trade"] == 5.0
    assert restart_config["max_leverage"] == 3.0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_notional_per_trade", 0.0),
        ("max_notional_per_trade", -1.0),
        ("max_leverage", 0.0),
        ("max_leverage", -2.5),
    ],
)
def test_backtest_run_signals_rejects_nonpositive_leverage_fields(
    viewer_client, field, value
):
    """#240: leverage declarations are validated at the boundary — a
    non-positive or non-finite value is a 400, never a silently ignored
    field."""
    response = viewer_client.post(
        "/api/backtests/run-signals",
        json=_leverage_replay_payload(**{field: value}),
    )
    assert response.status_code == 400, response.text


def test_backtest_run_signals_rejects_nonfinite_leverage_field(viewer_client):
    """#240: a NaN leverage declaration parses as a float but fails the
    finite check — still a 400."""
    body = json.dumps(_leverage_replay_payload(max_leverage=0.0))
    body = body.replace('"max_leverage": 0.0', '"max_leverage": NaN')
    response = viewer_client.post(
        "/api/backtests/run-signals",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400, response.text


def test_backtest_run_accepts_position_pct_above_one(viewer_client, monkeypatch, tmp_path):
    """#240: BacktestRunRequest.max_position_pct > 1 is accepted (the le=1.0
    bound was lifted for leverage) and forwarded to the engine command,
    which bounds it by max_leverage — 1x when unset."""
    import viewer.main as viewer_app_module

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    (strategies_dir / "demo_strategy.py").write_text(
        "class DemoStrategy:\n    pass\n", encoding="utf-8"
    )
    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.core, "STRATEGIES_DIR", viewer.http_helpers.STRATEGIES_DIR)
    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)
    monkeypatch.setattr(
        viewer.http_helpers, "_ensure_backtest_data_availability", lambda **kwargs: []
    )

    captured_cmd: list[str] = []
    saved_line = json.dumps({"message": f"Saved to: {tmp_path}/out.trades.json"}) + "\n"

    def fake_popen(cmd, *args, **kwargs):
        captured_cmd.extend(cmd)
        return _ImmediateExitProc([saved_line, "PROGRESS:100.00:Completed\n"])

    monkeypatch.setattr(viewer.http_helpers.subprocess, "Popen", fake_popen)

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy.py",
            "engine": "native",
            "symbols": ["AAPL"],
            "timeframe": "1d",
            "capital": 100000,
            "max_position_pct": 5.0,
            "max_leverage": 3.0,
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    assert "--max-position-pct" in captured_cmd
    assert "5.0" in captured_cmd[captured_cmd.index("--max-position-pct") + 1]
    assert "--max-leverage" in captured_cmd
    assert "3.0" in captured_cmd[captured_cmd.index("--max-leverage") + 1]


def test_data_download_rejects_start_after_last_complete_day(viewer_client):
    """A Dukascopy start beyond the last complete UTC day can never be
    served; the API refuses it with a clear 400 (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    future_start = (
        dukascopy_pipeline.last_complete_utc_day() + timedelta(days=2)
    ).isoformat()
    resp = viewer_client.post(
        "/api/data/download",
        json={
            "source": "dukascopy",
            "symbols": "EURUSD",
            "timeframes": "h1",
            "start": future_start,
        },
    )

    assert resp.status_code == 400
    message = resp.json().get("detail", "")
    assert "last complete UTC day" in message


def test_data_download_clamps_end_to_last_complete_day(viewer_client, monkeypatch):
    """An end at today or later is clamped to the last complete UTC day in
    the spawned pipeline command instead of failing the run on unpublished
    bars (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    captured: dict[str, object] = {}

    def fake_start(task_id: str, cmd: list[str], **kwargs) -> dict:
        captured["cmd"] = cmd
        return {"task_id": task_id, "status": "starting"}

    monkeypatch.setattr(viewer.http_helpers, "_LEGACY_START_DATA_TASK", fake_start)

    last_complete = dukascopy_pipeline.last_complete_utc_day()
    today = last_complete + timedelta(days=1)
    for end in (today.isoformat(), (today + timedelta(days=30)).isoformat()):
        resp = viewer_client.post(
            "/api/data/download",
            json={
                "source": "dukascopy",
                "symbols": "EURUSD",
                "timeframes": "h1",
                "start": "2026-01-01",
                "end": end,
            },
        )
        assert resp.status_code == 200
        cmd = captured["cmd"]
        # Inclusive last-complete day -> exclusive bound is the next day.
        expected_exclusive = (
            last_complete + timedelta(days=1)
        ).isoformat()
        assert cmd[cmd.index("--end") + 1] == expected_exclusive


def test_collect_dukascopy_genesis_resolves_alias_symbols():
    """``_collect_dukascopy_genesis`` must resolve legacy spellings against
    the canonical-keyed index or coverage silently reports unavailable
    (#488)."""

    genesis_index = {
        "NAS100": {"h1": "2015-01-01", "d1": "2015-01-01"},
        "EURUSD": {"h1": "2003-05-04"},
    }
    coverage = viewer.routers.data._collect_dukascopy_genesis(
        genesis_index, symbols=["US100", "EURUSD"], timeframes=["h1"]
    )

    assert coverage["US100"]["h1"]["available"] is True
    assert coverage["US100"]["h1"]["start"] == "2015-01-01"
    assert coverage["EURUSD"]["h1"]["available"] is True


def test_run_backtest_canonicalizes_alias_symbols(viewer_client, monkeypatch, tmp_path):
    """``/api/backtests/run`` must canonicalize Dukascopy alias spellings so
    ``["US100", "NAS100"]`` runs once on the NAS100 dataset, not twice
    (#488)."""
    import viewer.main as viewer_app_module

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    (strategies_dir / "demo_strategy.py").write_text(
        "class DemoStrategy:\n    pass\n", encoding="utf-8"
    )
    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.core, "STRATEGIES_DIR", viewer.http_helpers.STRATEGIES_DIR)
    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)
    monkeypatch.setattr(
        viewer.http_helpers, "_ensure_backtest_data_availability", lambda **kwargs: []
    )

    captured_cmd: list[str] = []
    saved_line = json.dumps({"message": f"Saved to: {tmp_path}/out.trades.json"}) + "\n"

    def fake_popen(cmd, *args, **kwargs):
        captured_cmd.extend(cmd)
        return _ImmediateExitProc([saved_line, "PROGRESS:100.00:Completed\n"])

    monkeypatch.setattr(viewer.http_helpers.subprocess, "Popen", fake_popen)

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy.py",
            "engine": "native",
            "symbols": ["US100", "NAS100"],
            "timeframe": "1d",
            "capital": 100000,
        },
    )

    assert response.status_code == 202, response.text
    task_id = response.json()["task_id"]
    task = _wait_for_viewer_task(viewer_app_module, task_id)
    assert task["status"] == "completed", task.get("error")
    symbols_idx = captured_cmd.index("--symbols")
    # Everything after --symbols up to the next flag is the symbol list.
    symbol_args = []
    for arg in captured_cmd[symbols_idx + 1 :]:
        if arg.startswith("--"):
            break
        symbol_args.append(arg)
    assert symbol_args == ["NAS100"]


def _multi_source_etf_catalog(tmp_path: Path, *, segment_provenance: bool) -> dict:
    """SPY held as equity by dolthub and etf by yfinance at 1d (#514)."""
    base = tmp_path / "ohlcv"

    def entry(source: str, asset_class: str, start: str, end: str, rows: int) -> dict:
        path = base / source / "SPY" / "SPY_D1.parquet"
        segment = {
            "path": str(path),
            "start": start,
            "end": end,
            "rows": rows,
            "size_bytes": 100,
        }
        if segment_provenance:
            segment["source"] = source
            segment["asset_class"] = asset_class
        return {
            "symbol": "SPY",
            "timeframe": "1d",
            "source": source,
            "asset_class": asset_class,
            "path": str(path),
            "files": [str(path)],
            "start": start,
            "end": end,
            "row_count": rows,
            "size_bytes": 100,
            "segments": [segment],
        }

    return {
        "ohlcv": [
            entry("dolthub", "equity", "2011-01-03", "2026-03-02", 3816),
            entry("yfinance", "etf", "2016-01-04", "2024-12-30", 2263),
        ]
    }


def test_data_multi_source_etf_lands_in_etfs_with_per_source_details(
    viewer_client, tmp_path
):
    """#514: a symbol held as equity by one source and etf by another must
    categorise as an ETF (asset class wins over the merged 'mixed' label)
    and list every source with its own range/rows/path — not 'Mixed'/Other."""
    (tmp_path / "catalog.json").write_text(
        json.dumps(_multi_source_etf_catalog(tmp_path, segment_provenance=True))
    )

    overview_resp = viewer_client.get("/api/data/overview")
    assert overview_resp.status_code == 200
    categories = {
        category["name"]: category
        for category in overview_resp.json()["categories"]
    }
    assert categories["ETFs"]["symbol_count"] == 1
    assert "Equities" not in categories
    assert "Other" not in categories

    details_resp = viewer_client.get("/api/data/category/ETFs")
    assert details_resp.status_code == 200
    symbols = details_resp.json()["symbols"]
    assert len(symbols) == 1
    entry = symbols[0]
    assert entry["symbol"] == "SPY"
    assert entry["asset_class"] == "etf"
    assert entry["asset_classes"] == ["equity", "etf"]
    assert entry["sources"] == ["dolthub", "yfinance"]

    details = {d["source"]: d for d in entry["source_details"]}
    assert set(details) == {"dolthub", "yfinance"}
    assert details["dolthub"]["start"] == "2011-01-03"
    assert details["dolthub"]["end"] == "2026-03-02"
    assert details["dolthub"]["rows"] == 3816
    assert details["dolthub"]["path"].endswith("ohlcv/dolthub/SPY/SPY_D1.parquet")
    assert details["yfinance"]["start"] == "2016-01-04"
    assert details["yfinance"]["end"] == "2024-12-30"
    assert details["yfinance"]["rows"] == 2263
    # Per-source asset class comes from each segment's provenance (#514).
    assert details["dolthub"]["asset_class"] == "equity"
    assert details["yfinance"]["asset_class"] == "etf"


def test_data_multi_source_details_resolve_source_from_store_path(
    viewer_client, tmp_path
):
    """#514: catalogs written before segments carried provenance still get
    per-source details — the store layout ``ohlcv/<source>/...`` supplies
    the source when the segment record does not."""
    (tmp_path / "catalog.json").write_text(
        json.dumps(_multi_source_etf_catalog(tmp_path, segment_provenance=False))
    )

    details_resp = viewer_client.get("/api/data/category/ETFs")
    assert details_resp.status_code == 200
    entry = details_resp.json()["symbols"][0]
    assert entry["asset_class"] == "etf"
    details = {d["source"]: d for d in entry["source_details"]}
    assert set(details) == {"dolthub", "yfinance"}
    assert details["dolthub"]["rows"] == 3816
    assert details["yfinance"]["rows"] == 2263


def test_data_dolthub_repos_category_omits_pending_range(viewer_client, tmp_path):
    """#514: Dolthub Repos carries no bar dates, so the overview must not
    imply a pending range — start/end stay null for the UI to render '—'."""
    (tmp_path / "dolthub" / "stocks").mkdir(parents=True)
    payload = viewer_client.get("/api/data/overview")
    assert payload.status_code == 200
    categories = {
        category["name"]: category
        for category in payload.json()["categories"]
    }
    assert "Dolthub Repos" in categories
    assert categories["Dolthub Repos"]["start"] is None
    assert categories["Dolthub Repos"]["end"] is None


def test_preferred_asset_class_demotes_generic_equity_labels() -> None:
    """#514 pre-mortem: an asset class missing from the preference list still
    beats a generic equity label when a symbol merges across sources. The
    non-generic pick must not just be the alphabetical first — "futures"
    sorts after "equity", so this also pins the demotion itself."""

    assert viewer.http_helpers._preferred_asset_class(["equity", "etf"]) == "etf"  # noqa: SLF001
    assert viewer.http_helpers._preferred_asset_class(["equity", "bond"]) == "bond"  # noqa: SLF001
    assert viewer.http_helpers._preferred_asset_class(["equity", "futures"]) == "futures"  # noqa: SLF001
    assert (
        viewer.http_helpers._preferred_asset_class(["equity", "stock"]) == "equity"  # noqa: SLF001
    )
    assert viewer.http_helpers._preferred_asset_class([]) == ""  # noqa: SLF001


def test_data_merge_sentinel_never_surfaces_in_details_or_classes(
    viewer_client, tmp_path
):
    """#514 mutation gap: a catalog carrying the literal ``"mixed"`` sentinel
    (legacy or hand-edited) must not leak it into ``sources``,
    ``asset_classes`` or ``source_details`` — the sentinel means "several
    values", not a value. The top-level ``source`` field keeps the sentinel
    by contract (the frontend documents it as synthetic)."""
    base = tmp_path / "ohlcv"

    def entry(
        source: str, asset_class: str, seg_source: str, start: str, end: str, rows: int
    ) -> dict:
        path = base / source / "SPY" / "SPY_D1.parquet"
        return {
            "symbol": "SPY",
            "timeframe": "1d",
            "source": "mixed",
            "asset_class": "mixed",
            "asset_classes": ["mixed", asset_class],
            "sources": ["mixed", source],
            "path": str(path),
            "files": [str(path)],
            "start": start,
            "end": end,
            "row_count": rows,
            "size_bytes": 100,
            "segments": [
                {
                    "path": str(path),
                    "source": seg_source,
                    "asset_class": asset_class,
                    "start": start,
                    "end": end,
                    "rows": rows,
                    "size_bytes": 100,
                }
            ],
        }

    catalog = {
        "ohlcv": [
            entry("dolthub", "equity", "dolthub", "2011-01-03", "2026-03-02", 3816),
            # Sentinel on the segment too: the store path must supply
            # "yfinance" via the parse fallback.
            entry("yfinance", "etf", "mixed", "2016-01-04", "2024-12-30", 2263),
        ]
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog))

    details_resp = viewer_client.get("/api/data/category/ETFs")
    assert details_resp.status_code == 200
    symbols = details_resp.json()["symbols"]
    assert len(symbols) == 1
    entry = symbols[0]
    assert entry["asset_class"] == "etf"
    assert entry["asset_classes"] == ["equity", "etf"]
    assert entry["sources"] == ["dolthub", "yfinance"]

    details = {d["source"]: d for d in entry["source_details"]}
    assert set(details) == {"dolthub", "yfinance"}
    for detail in details.values():
        assert detail.get("asset_class") != "mixed"


def test_merge_sentinel_in_asset_classes_never_becomes_the_class() -> None:
    """#514 mutation gap: a legacy or hand-edited catalog can carry the literal
    ``"mixed"`` sentinel inside ``asset_classes``. It must be filtered before
    the preference vote, or ``"mixed"`` itself would surface as the entry's
    asset class (it is neither a preferred nor a generic-equity label, so it
    would win the non-generic fallback)."""

    payload = viewer.http_helpers._aggregate_ohlcv_entry_payload(  # noqa: SLF001
        {
            "symbol": "SPY",
            "timeframe": "1d",
            "source": "mixed",
            "asset_class": "mixed",
            "asset_classes": ["mixed"],
            "path": "/data/ohlcv/dolthub/SPY/SPY_D1.parquet",
        }
    )
    assert payload.get("asset_class") != "mixed"


class TestViewerSummaryIOPattern:
    """The viewer's catalog summary keeps the same cheap rule as the catalog
    builder: statistics first, a boundary row read only when that row group's
    statistic is missing, and omitted bounds (never a crash) when the file's
    timestamps parse to nothing."""

    @staticmethod
    def _multi_group_file(path: Path) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        pq.write_table(
            pa.table(
                {
                    "timestamp": pd.date_range(
                        "2024-01-01", periods=4, freq="D", tz="UTC"
                    ),
                    "close": [1.0, 2.0, 3.0, 4.0],
                }
            ),
            path,
            row_group_size=1,
        )

    def test_complete_statistics_read_no_row_groups(self, tmp_path, monkeypatch):
        import pyarrow.parquet as pq

        from tests.helpers.parquet_probe import (
            NoRowGroupReadsParquetFile,
            patch_parquet_file,
        )

        path = tmp_path / "bars.parquet"
        self._multi_group_file(path)
        real = pq.ParquetFile(str(path))
        assert real.metadata.num_row_groups > 1
        patch_parquet_file(monkeypatch, NoRowGroupReadsParquetFile(real))

        summary = viewer.http_helpers._read_parquet_summary(path)

        assert summary["start"] == "2024-01-01"
        assert summary["end"] == "2024-01-04"

    def test_missing_bounds_are_omitted_not_crashed_on(self, tmp_path):
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "nulls.parquet"
        pq.write_table(
            pa.table(
                {
                    "timestamp": pa.array(
                        [None, None], type=pa.timestamp("us", tz="UTC")
                    ),
                    "close": [1.0, 2.0],
                }
            ),
            path,
            write_statistics=False,
        )

        summary = viewer.http_helpers._read_parquet_summary(path)

        assert summary["rows"] == 2
        assert summary["start"] is None
        assert summary["end"] is None


def test_grid_endpoints_build_their_payload_off_the_event_loop(viewer_client, monkeypatch):
    """The overview check reads every grid artifact (tens of seconds on a real
    matrix); run on the event loop it froze every other API request."""
    import asyncio

    seen: list[bool] = []

    def _in_loop() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def fake_overview() -> dict:
        seen.append(_in_loop())
        return {"rows": [], "strategy_summaries": [], "blocked_strategies": [], "counts": {}}

    def fake_summary() -> dict:
        seen.append(_in_loop())
        return {"runs": []}

    monkeypatch.setattr(viewer.routers.backtests, "_load_matrix_grid_overview_payload", fake_overview)
    monkeypatch.setattr(viewer.routers.backtests, "_matrix_summary_payload", fake_summary)

    assert viewer_client.get("/api/grid/all").status_code == 200
    assert viewer_client.get("/api/backtests/matrix/summary").status_code == 200
    assert seen == [False, False]


def test_stale_grid_findings_reread_an_artifact_only_when_it_changes(monkeypatch, tmp_path):
    artifact = tmp_path / "grid_example_sma_spy_1d.trades.json"
    artifact.write_text('{"meta": {"data": {}}}', encoding="utf-8")
    calls: list[str] = []
    real_read_identity = viewer.routers.backtests.read_identity

    def counting_read_identity(path):
        calls.append(str(path))
        return real_read_identity(path)

    monkeypatch.setattr(viewer.routers.backtests, "read_identity", counting_read_identity)
    rows = [{"strategy": "example_sma", "symbol": "SPY", "timeframe": "1d", "status": "ok", "output": str(artifact)}]

    first = viewer.routers.backtests._stale_grid_findings(rows, source="test")
    second = viewer.routers.backtests._stale_grid_findings(rows, source="test")

    assert first == second
    assert first[0]["reason"] == "artifact carries no grid identity"
    assert len(calls) == 1

    artifact.write_text('{"meta": {"data": {"changed": true}}}', encoding="utf-8")
    viewer.routers.backtests._stale_grid_findings(rows, source="test")

    assert len(calls) == 2
