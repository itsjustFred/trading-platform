"""Tests for ``runner.job_grid`` — grid cells through ``run_job`` (#556).

The differential tests pin the contract that matters: a cell run through
the job-spec entry point must produce the same trades, stats and cell
payload as the legacy direct ``engine.run`` path on identical inputs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

import runner.job as rjob
import runner.job_grid as job_grid
from runner.engines.registry import get_engine
from runner.job_grid import cell_job_spec, run_cell_job
from runner.run_request import EngineRunRequest, build_backtest_config
from shared import ohlcv_store


def _two_sided_frame(periods: int = 1500) -> pd.DataFrame:
    """Oscillating bid OHLC with ``ask_*`` quotes a fixed spread above."""
    closes: list[float] = []
    price = 100.0
    for _ in range(max(1, periods // 80)):
        for _ in range(30):
            price += 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
        for _ in range(30):
            price -= 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
    closes = closes[:periods]
    timestamps = pd.date_range("2024-01-01", periods=periods, freq="1h", tz="UTC")
    spread = 0.02
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "bid_open": closes,
            "bid_high": [c + 0.25 for c in closes],
            "bid_low": [c - 0.25 for c in closes],
            "bid_close": closes,
            "bid_volume": [1000.0] * periods,
            "ask_open": [c + spread for c in closes],
            "ask_high": [c + 0.25 + spread for c in closes],
            "ask_low": [c - 0.25 + spread for c in closes],
            "ask_close": [c + spread for c in closes],
            "ask_volume": [1000.0] * periods,
        }
    )


def _single_price_frame(periods: int = 800) -> pd.DataFrame:
    frame = _two_sided_frame(periods)
    bid_cols = [c for c in frame.columns if c.startswith("bid_")]
    out = frame[["timestamp"]].copy()
    for column in bid_cols:
        out[column.removeprefix("bid_")] = frame[column]
    return out


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, str]:
    """A tiny two-sided OHLCV store; returns ``(data_root, manifest_sha)``."""
    ohlcv_store.write_frame(
        tmp_path, "testsrc", "PARITY", "1h", _two_sided_frame(),
        asset_class="equities",
    )
    return tmp_path, rjob.manifest_sha256(tmp_path, "testsrc")


@pytest.fixture
def single_price_store(tmp_path: Path) -> Path:
    ohlcv_store.write_frame(
        tmp_path, "testsrc", "PARITY", "1h", _single_price_frame(),
        asset_class="equities",
    )
    return tmp_path


def _cell_kwargs(store_root: Path, **overrides) -> dict:
    kwargs = {
        "engine_name": "native",
        "strategy": "example_sma",
        "symbol": "PARITY",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-06-30",
        "params": {"fees": "zero"},
        "capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "data_root": store_root,
    }
    kwargs.update(overrides)
    return kwargs


# ─── Expressibility gate ─────────────────────────────────────────────────────


def test_cell_job_spec_builds_pinned_single_job_spec(store):
    data_root, sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    assert spec.engine == "platform"
    assert spec.strategy == "example_sma"
    assert spec.symbols == ["PARITY"]
    assert spec.timeframes == ["1h"]
    assert spec.range.start.isoformat() == "2024-01-01"
    assert spec.range.end.isoformat() == "2024-06-30"
    assert spec.data.source == "testsrc"
    assert spec.data.manifest_sha == sha
    assert spec.fills == "bid_ask"
    assert spec.initial_capital == 100_000.0
    assert spec.risk_per_trade_pct == 0.01
    # The grid cell runners' historical default, NOT the JobSpec "open_close".
    assert spec.modeling_resolution == "main_timeframe"
    assert spec.is_single_job


def test_cell_job_spec_accepts_strategy_path_inside_strategies_dir(store):
    data_root, _sha = store
    strategy_path = rjob.resolve_strategy_path("example_sma")
    spec = cell_job_spec(**_cell_kwargs(data_root, strategy=str(strategy_path)))
    assert spec is not None
    assert spec.strategy == "example_sma"


@pytest.mark.parametrize("engine_name", ["lean", "pynecore", "fake_engine", ""])
def test_cell_job_spec_none_for_non_native_engine(store, engine_name):
    data_root, _sha = store
    assert cell_job_spec(**_cell_kwargs(data_root, engine_name=engine_name)) is None


def test_cell_job_spec_none_for_unresolvable_strategy(store):
    data_root, _sha = store
    assert (
        cell_job_spec(**_cell_kwargs(data_root, strategy="no_such_strategy"))
        is None
    )


def test_cell_job_spec_none_for_strategy_path_outside_strategies_dir(
    store, tmp_path
):
    data_root, _sha = store
    stray = tmp_path / "stray.py"
    stray.write_text("STRATEGY_META = {'name': 'stray'}\n", encoding="utf-8")
    assert cell_job_spec(**_cell_kwargs(data_root, strategy=str(stray))) is None


def test_cell_job_spec_none_for_missing_dataset(store):
    data_root, _sha = store
    assert (
        cell_job_spec(**_cell_kwargs(data_root, symbol="NOSUCH")) is None
    )


def test_cell_job_spec_none_for_single_price_store(single_price_store):
    assert cell_job_spec(**_cell_kwargs(single_price_store)) is None


@pytest.mark.parametrize(
    "start,end",
    [("", "2024-06-30"), ("2024-01-01", ""), ("not-a-date", "2024-06-30")],
)
def test_cell_job_spec_none_for_unparseable_window(store, start, end):
    data_root, _sha = store
    assert cell_job_spec(**_cell_kwargs(data_root, start=start, end=end)) is None


# ─── Differential: job path vs legacy engine path ────────────────────────────


def _legacy_cell_run(data_root: Path, strategy_path: Path, kwargs: dict):
    """The pre-#556 cell body: build config, engine.run, raw engine stats."""
    engine = get_engine("native")
    config = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name="example_sma",
            symbols=(kwargs["symbol"],),
            timeframe=kwargs["timeframe"],
            start_date=kwargs["start"],
            end_date=kwargs["end"],
            initial_capital=kwargs["capital"],
            risk_per_trade_pct=kwargs["risk_per_trade_pct"],
            modeling_resolution="main_timeframe",
            data_dir=str(data_root),
            parameters=dict(kwargs["params"]),
        ),
        engine=engine,
    )
    errors = engine.validate_config(config)
    assert not errors
    result = engine.run(config, str(strategy_path))
    return result


def _trade_signature(result) -> list[tuple]:
    rows = []
    for trade in result.trades:
        rows.append(
            (
                trade.id,
                trade.symbol,
                trade.direction,
                str(trade.entry_time),
                float(trade.entry_price),
                float(trade.quantity),
                str(trade.last_exit_time),
                round(float(trade.pnl), 8),
                round(float(trade.net_pnl), 8),
                round(float(trade.fees), 8),
                trade.exit_reason or (trade.exits[-1].reason if trade.exits else ""),
            )
        )
    return rows


def test_job_cell_matches_legacy_engine_run(store, tmp_path):
    """The money-path differential: identical trades and stats.

    Runs the SAME cell through the legacy direct ``engine.run`` path and
    through ``cell_job_spec`` + ``run_job`` on a synthetic two-sided store,
    then compares every trade leg and the canonical stats the callers
    consume.
    """
    data_root, _sha = store
    strategy_path = rjob.resolve_strategy_path("example_sma")
    kwargs = _cell_kwargs(data_root)

    legacy = _legacy_cell_run(data_root, strategy_path, kwargs)

    spec = cell_job_spec(**kwargs)
    assert spec is not None
    job_result = rjob.run_job(spec, tmp_path / "jobs", data_dir=data_root)
    job_stats = json.loads(job_result.stats_path.read_text())
    job_backtest = rjob.BacktestResult.load(job_result.result_path)

    # Trades: every leg identical.
    assert _trade_signature(legacy) == _trade_signature(job_backtest)
    assert len(legacy.trades) == job_result.trade_count

    # Stats: canonical stats agree on every shared key; the job path adds
    # the canonical metrics the engine itself never populated (grid cells
    # previously read raw engine stats, which carry no performance keys).
    for key, value in legacy.stats.items():
        assert job_stats.get(key) == value, key
    for key in (
        "total_trades",
        "total_pnl",
        "total_return",
        "win_rate",
        "max_drawdown_pct",
        "sharpe_ratio",
    ):
        assert key in job_stats


def test_cell_from_job_result_matches_grid_tester_payload(store):
    """``_cell_from_stats`` on job stats yields the grid cell payload."""
    from runner.grid_tester import _cell_from_stats

    data_root, _sha = store
    spec = cell_job_spec(**_cell_kwargs(data_root))
    assert spec is not None
    job_result = run_cell_job(spec, data_dir=data_root)
    cell = _cell_from_stats(
        job_result.stats,
        has_trades=job_result.trade_count > 0,
        trade_count=job_result.trade_count,
    )
    assert cell["status"] == "success"
    assert cell["total_trades"] == job_result.trade_count
    assert cell["sharpe_ratio"] == job_result.stats["sharpe_ratio"]


# ─── run_strategy_grid routing ────────────────────────────────────────────────


def _write_data_dir_store(symbol: str = "JGRID") -> None:
    """A two-sided store inside the session DATA_DIR for run_strategy_grid."""
    from shared.constants import DATA_DIR

    ohlcv_store.write_frame(
        DATA_DIR, "jobgrid_src", symbol, "1h", _two_sided_frame(900),
        asset_class="equities",
    )


def test_run_strategy_grid_routes_expressible_cell_through_run_job(
    monkeypatch, tmp_path
):
    """An expressible cell (native + registered slug + pinned two-sided
    data) goes through ``run_job``; the aggregate still reports the cell
    error the fee-less spec produces — identical to the legacy outcome."""
    import runner.grid_tester as grid_tester_module

    _write_data_dir_store()
    calls: list[rjob.JobSpec] = []
    real_run_cell_job = job_grid.run_cell_job

    def _spy(spec, **kwargs):
        calls.append(spec)
        return real_run_cell_job(spec, **kwargs)

    monkeypatch.setattr(grid_tester_module, "run_cell_job", _spy)
    monkeypatch.setattr(grid_tester_module, "GRID_RESULTS_DIR", tmp_path / "grid_results")

    result = grid_tester_module.run_strategy_grid(
        strategy_slug="example_sma",
        symbols=["JGRID"],
        timeframes=["1h"],
        start="2024-01-01",
        end="2024-03-31",
        engine_name="native",
    )

    # The cell was expressed as a spec and run through run_job. With no fee
    # declaration the engine refuses the run — the same all-error outcome
    # the legacy path produced, now surfaced through the job entry point.
    assert len(calls) == 1
    assert calls[0].strategy == "example_sma"
    assert calls[0].data.source == "jobgrid_src"
    assert result["status"] == "error"
    assert "All 1 grid cells failed" in result["message"]


def test_run_strategy_grid_keeps_legacy_path_for_other_engines(
    monkeypatch, tmp_path
):
    """Non-native engines are not spec-expressible: ``run_job`` is never
    called and the injected engine still receives the cell."""
    import runner.grid_tester as grid_tester_module
    from types import SimpleNamespace

    _write_data_dir_store("JGRID2")

    class FakeEngine:
        name = "fake_engine"

        def __init__(self):
            self.calls = 0

        def run(self, config, strategy_path, progress_callback=None):
            self.calls += 1
            raise RuntimeError("fake engine marker")

    engine = FakeEngine()
    strategy_file = tmp_path / "strategies" / "example_sma.py"
    strategy_file.parent.mkdir(parents=True, exist_ok=True)
    strategy_file.write_text("STRATEGY_META = {'name': 'example_sma'}\n")

    monkeypatch.setattr(
        grid_tester_module,
        "find_strategy_entry",
        lambda slug: SimpleNamespace(slug=slug, file_path=strategy_file),
    )
    monkeypatch.setattr(grid_tester_module, "get_engine", lambda name: engine)
    monkeypatch.setattr(grid_tester_module, "GRID_RESULTS_DIR", tmp_path / "grid_results")

    def _no_run_cell_job(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("run_cell_job must not run for a non-native engine")

    monkeypatch.setattr(grid_tester_module, "run_cell_job", _no_run_cell_job)

    result = grid_tester_module.run_strategy_grid(
        strategy_slug="example_sma",
        symbols=["JGRID2"],
        timeframes=["1h"],
        start="2024-01-01",
        end="2024-03-31",
        engine_name="fake_engine",
    )

    assert engine.calls == 1
    assert result["status"] == "error"


# ─── backtest_grid in-process cell routing ────────────────────────────────────


def test_backtest_grid_cell_routes_through_run_job(store, tmp_path, monkeypatch):
    """``run_one_backtest_in_process`` expresses an eligible cell as a spec
    and runs it through ``run_job``, then re-persists the SAME
    BacktestResult at the grid's ``{run_id}.trades.json`` contract path
    with the grid-identity stamp — the artifact ``--resume`` and the
    viewer parse is unchanged."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    out_dir = tmp_path / "cells"
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    calls: list[rjob.JobSpec] = []
    real_run_job = bg.run_job

    def _spy(spec, out, **kwargs):
        calls.append(spec)
        return real_run_job(spec, out, **kwargs)

    monkeypatch.setattr(bg, "run_job", _spy)

    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="native",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=out_dir,
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "ok", record.get("error")
    assert len(calls) == 1
    assert calls[0].data.source == "testsrc"

    artifact = Path(record["output"])
    assert artifact.name == f"{record['run_id']}.trades.json"
    assert artifact.is_file()
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert payload["meta"]["id"] == record["run_id"]
    assert payload["meta"]["data"]["grid_identity"]["fingerprint"] == record[
        "grid_identity"
    ]
    # The cell record surfaces the canonical stats read back from the
    # persisted artifact, exactly like the legacy path.
    assert record["total_trades"] == len(payload.get("trades", []))


def test_backtest_grid_cell_falls_back_for_non_native_engine(
    store, tmp_path, monkeypatch
):
    """A cell the spec cannot express (non-native engine) never reaches
    ``run_job`` — the legacy engine path still owns it."""
    import runner.backtest_grid as bg

    data_root, _sha = store
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: {})

    def _no_run_job(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("run_job must not run for a non-native engine")

    monkeypatch.setattr(bg, "run_job", _no_run_job)

    class FakeEngine:
        name = "fake_engine"

        def validate_config(self, config):
            return []

        def run(self, config, strategy):
            raise RuntimeError("fake engine marker")

    monkeypatch.setattr(bg, "get_engine", lambda engine: FakeEngine())

    strategy_path = str(rjob.resolve_strategy_path("example_sma"))
    request = bg.CellRequest(
        strategy=strategy_path,
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-06-30",
        engine="fake_engine",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero"},
        output_dir=tmp_path / "cells",
        data_dir=str(data_root),
        save_sqlite=False,
    )
    record = bg.run_one_backtest_in_process(request)

    assert record["status"] == "failed"
    assert "fake engine marker" in record["error"]
