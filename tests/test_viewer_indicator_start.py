"""#892: viewer indicators start at the strategy's first bar, not at the first stored one."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import viewer.http_helpers
from runner import backtest_grid, cli
from runner.engines import native_adapter
from runner.job import JobSpec, manifest_sha256, resolve_strategy_path, run_job
from shared import ohlcv_store
from shared.indicators import presets
from shared.models import BacktestMeta, BacktestResult, Trade, TradeExit
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame
from viewer import core
from viewer.routers import backtests

BARS = 600
PERIOD = 50
STRATEGY_FILE = str(resolve_strategy_path("example_sma"))


def _frame() -> pd.DataFrame:
    """Hourly bars from 2024-01-01 whose trend keeps an EMA's start visible."""
    close = pd.Series(500.0 - np.arange(BARS) * 0.5)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=BARS, freq="h", tz="UTC"),
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 1000.0,
        }
    )


def _result(start: str, data: dict | None = None, *, entry_bar: int = 330) -> BacktestResult:
    entry = _frame()["timestamp"].iloc[entry_bar]
    leg = TradeExit(time=(entry + pd.Timedelta(hours=5)).isoformat(), price=1.0, quantity=1, pnl=0.0)
    return BacktestResult(
        meta=BacktestMeta(
            id="start-demo",
            created_at="2026-01-01T00:00:00Z",
            engine="native",
            strategies=["Demo"],
            backtest_start=start,
            backtest_end="2024-01-25",
            data={"symbols": ["X"], "timeframes": ["1h"], **(data or {})},
        ),
        trades=[
            Trade(
                id=1, symbol="X", direction="LONG", entry_time=entry.isoformat(),
                entry_price=1.0, quantity=1, exits=[leg], pnl=0.0,
            )
        ],
    )


def _warmup(value: str) -> dict:
    return {"risk_config": {"warmup_start": value}}


def _line(view: str, result: BacktestResult, monkeypatch) -> dict[float, float]:
    """The EMA the endpoint returns, by time."""
    monkeypatch.setattr(viewer.http_helpers, "_load_result", lambda _id: result)
    monkeypatch.setattr(backtests, "_load_backtest_ohlcv_df", lambda *_args: _frame())
    spec = {
        "kind": "STRATEGY", "builder": "ema", "preset": "ema_first_seed",
        "args": {"period": PERIOD},
    }
    monkeypatch.setattr(backtests, "_detect_indicators_for_result", lambda _result: [spec])
    payload = (
        backtests._trade_context_payload("start-demo", 1)
        if view == "trade"
        else backtests._replay_payload("start-demo")
    )
    return {
        point["time"]: point["value"] for line in payload["indicators"] for point in line["data"]
    }


@pytest.mark.parametrize("view", ["trade", "replay"])
@pytest.mark.parametrize(
    ("start", "data", "first_bar"),
    [
        pytest.param("2024-01-13", _warmup("2024-01-11"), 240, id="warmup"),
        pytest.param("2024-01-13", _warmup(""), 288, id="no-warmup"),
        pytest.param("2024-01-13", None, 288, id="old-result-without-the-field"),
        pytest.param("2024-01-12T09:30:00+02:00", None, 272, id="datetime-between-bars"),
        pytest.param("2024-01-12 08:00", None, 272, id="naive-is-utc-and-inclusive"),
        pytest.param("", None, 0, id="nothing-recorded"),
        pytest.param("junk", None, 0, id="unreadable-start"),
    ],
)
def test_the_line_is_the_one_of_a_strategy_started_at_its_first_bar(
    monkeypatch, view, start, data, first_bar
):
    line = _line(view, _result(start, data), monkeypatch)

    frame = _frame()
    seen = frame.iloc[first_bar:]
    expected = {
        stamp.timestamp(): value
        for stamp, value in zip(
            seen["timestamp"], presets.ema_first_seed(seen["close"], PERIOD), strict=True
        )
        if pd.notna(value)
    }
    assert line
    # Nothing before the strategy's own line starts, and its values from there on.
    assert set(line) <= set(expected)
    for time, value in line.items():
        assert value == pytest.approx(expected[time], abs=1e-5)


@pytest.mark.parametrize("view", ["trade", "replay"])
def test_no_line_when_the_strategy_saw_none_of_the_stored_bars(monkeypatch, view):
    assert _line(view, _result("2025-01-01"), monkeypatch) == {}


@pytest.mark.parametrize(
    ("row_budget", "first_bar"),
    [
        pytest.param(700, 24, id="warmup-fits"),
        # 2024-01-20 minus the seven days shown around a backtest.
        pytest.param(420, 288, id="warmup-too-large-keeps-the-chart"),
    ],
)
def test_a_large_file_is_loaded_from_the_warmup_on(monkeypatch, tmp_path, row_budget, first_bar):
    later = _frame().assign(timestamp=lambda f: f["timestamp"] + pd.Timedelta(hours=BARS))
    frame = pd.concat([_frame(), later], ignore_index=True)
    ohlcv_store.write_frame(tmp_path, "testsrc", "X", "1h", frame, asset_class="equities")
    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(core, "_OHLCV_MAX_ROWS", row_budget)
    core._OHLCV_DF_CACHE.clear()
    result = _result("2024-01-20", _warmup("2024-01-02"))
    result.meta.backtest_end = "2024-01-21"

    loaded = backtests._load_backtest_ohlcv_df("X", "1h", result)

    assert loaded is not None
    assert loaded["timestamp"].iloc[0] == frame["timestamp"].iloc[first_bar]
    core._OHLCV_DF_CACHE.clear()


# ─── The recorded start is the first bar the engine really loaded ───────────


def _run_job(root: Path, out: Path, **overrides) -> Path:
    spec = JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "example_sma",
            "engine": "platform",
            "params": {"fast_length": 5, "slow_length": 20},
            "symbols": ["PARITY"],
            "timeframes": ["H1"],
            "range": {"from": "2024-01-20", "to": "2024-02-20"},
            "data": {"source": "testsrc", "manifest_sha": manifest_sha256(root, "testsrc")},
            "fees": "zero",
            "slippage": "none",
            "risk_per_trade_pct": 0.01,
            **overrides,
        }
    )
    return run_job(spec, out, data_dir=root).result_path


def _run_cli(root: Path, out: Path) -> Path:
    output = out / "cli.trades.json"
    args = cli.build_parser().parse_args(
        [
            "run", "--engine", "native", "--symbols", "PARITY", "--timeframe", "1h",
            "--strategy", STRATEGY_FILE,
            "--start", "2024-01-20", "--end", "2024-02-20", "--risk-pct", "0.01",
            "--fees-zero", "--slippage", "none", "--data-dir", str(root),
            "--output", str(output), "--skip-sqlite",
        ]
    )
    with mock.patch.object(cli, "ensure_backtest_data", return_value=[]):
        cli.cmd_run(args)
    return output


def _run_grid_cell(root: Path, out: Path, *, routed: bool) -> Path:
    probe = backtest_grid._probe_request_spec if routed else lambda *_a, **_k: (None, "legacy")
    with (
        mock.patch.object(backtest_grid, "ensure_backtest_data", return_value=[]),
        mock.patch.object(backtest_grid, "_probe_request_spec", probe),
    ):
        cell = backtest_grid.run_one_backtest(
            strategy=STRATEGY_FILE, symbol="PARITY", timeframe="1h",
            start="2024-01-20", end="2024-02-20", engine="native", capital=100_000.0,
            risk_pct=0.01, max_position_exposure_pct=None, max_leverage=None,
            intrabar_resolution="open_close", params={"fees": "zero", "slippage": "none"},
            output_dir=out, data_dir=str(root), timeout_seconds=0, skip_existing=False,
            use_subprocess=False, save_sqlite=False,
        )
    assert cell["status"] == "ok", cell.get("error")
    path = Path(cell["output"])
    assert ("job_spec" in BacktestResult.load(path).meta.data) is routed
    return path


@pytest.mark.parametrize(
    ("run", "first_bar"),
    [
        pytest.param(_run_job, "2024-01-20", id="job"),
        pytest.param(
            lambda root, out: _run_job(root, out, warmup_start="2024-01-10"),
            "2024-01-10", id="job-warmup",
        ),
        pytest.param(
            lambda root, out: _run_job(
                root, out,
                range={"from": "2024-01-20T07:30:00+00:00", "to": "2024-02-20T00:00:00+00:00"},
            ),
            "2024-01-20 08:00", id="job-datetime-range",
        ),
        pytest.param(_run_cli, "2024-01-20", id="cli"),
        pytest.param(lambda r, o: _run_grid_cell(r, o, routed=True), "2024-01-20", id="grid-routed"),
        pytest.param(lambda r, o: _run_grid_cell(r, o, routed=False), "2024-01-20", id="grid-legacy"),
    ],
)
def test_a_saved_result_names_the_first_bar_the_engine_loaded(monkeypatch, tmp_path, run, first_bar):
    stored = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500))
    ohlcv_store.write_frame(tmp_path, "testsrc", "PARITY", "1h", stored, asset_class="equities")
    received: list[pd.DataFrame] = []
    load = native_adapter.load_ohlcv

    def spy(*args, **kwargs):
        received.append(load(*args, **kwargs))
        return received[-1]

    monkeypatch.setattr(native_adapter, "load_ohlcv", spy)

    path = run(tmp_path, tmp_path / "out")

    result = BacktestResult.load(path)
    stamps = pd.to_datetime(stored["timestamp"], utc=True)
    whole = stored.assign(timestamp=stamps).reset_index(drop=True)
    used = backtests._strategy_bars(whole, result)
    assert used["timestamp"].iloc[0] == received[0]["timestamp"].iloc[0]
    assert used["timestamp"].iloc[0] == pd.Timestamp(first_bar, tz="UTC")
