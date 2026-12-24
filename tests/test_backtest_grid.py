import importlib
import json
import subprocess
import sys

import pytest

import runner.backtest_grid as bg
from runner.backtest_grid import (
    build_cli_command,
    normalize_timeframe_value,
    parse_csv_list,
    run_backtest_grid,
    run_one_backtest,
)
from tests.helpers import write_ohlcv


def test_parse_and_normalize_grid_inputs():
    assert parse_csv_list("xauusd, sp500,NAS100") == ["XAUUSD", "SP500", "NAS100"]
    assert [normalize_timeframe_value(tf) for tf in ["1min", "h1", "h4", "daily"]] == ["1m", "1h", "4h", "1d"]


def test_build_cli_command_keeps_strategy_risk_and_symbol_cell(tmp_path):
    cmd = build_cli_command(
        strategy=str(tmp_path / "trend_following.py"),
        symbol="SP500",
        timeframe="1h",
        start="2025-01-01",
        end="2025-12-31",
        engine="native",
        capital=25000.0,
        risk_pct=0.0075,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params={"fast_sma": 20},
        output_path=tmp_path / "grid_trend_following_sp500_1h.trades.json",
        data_dir="/tmp/data",
        save_sqlite=False,
    )

    joined = " ".join(cmd)
    assert "--skip-sqlite" in cmd
    assert "-m runner.cli run" in joined
    assert "--symbols SP500" in joined
    assert "--timeframe 1h" in joined
    assert "--risk-pct 0.0075" in joined
    assert "--capital 25000.0" in joined
    assert "--params" in joined


def test_run_backtest_grid_runs_all_cells_with_same_risk(monkeypatch, tmp_path):
    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")
    output_dir = tmp_path / "grid_out"
    calls = []

    def fake_run_one(**kwargs):
        calls.append(kwargs)
        return {
            "symbol": kwargs["symbol"],
            "timeframe": kwargs["timeframe"],
            "status": "ok",
            "total_trades": 1,
            "total_pnl": 123.45,
            "net_profit_pct": 1.23,
            "sharpe_ratio": 0.5,
            "cagr": 0.1,
            "max_drawdown_pct": -2.0,
            "win_rate": 1.0,
            "output": str(kwargs["output_dir"] / "fake.trades.json"),
        }

    monkeypatch.setattr("runner.backtest_grid.run_one_backtest", fake_run_one)

    summary = run_backtest_grid(
        strategy=str(strategy),
        symbols=["XAUUSD", "SP500"],
        timeframes=["1h", "4h"],
        start="2025-01-01",
        end="2025-01-31",
        capital=10000.0,
        risk_pct=0.01,
        output_dir=output_dir,
        max_workers=1,
    )

    assert summary["requested"] == 4
    assert summary["ok"] == 4
    assert summary["failed"] == 0
    # Mocked rows carry no routing markers — all unpinned-cell counts
    # are present and zero.
    assert summary["pin_fallback_cells"] == 0
    assert summary["spec_inexpressible_cells"] == 0
    assert summary["subprocess_unpinned_cells"] == 0
    assert [call["risk_pct"] for call in calls] == [0.01, 0.01, 0.01, 0.01]
    assert (output_dir / "grid_matrix.csv").exists()
    assert (output_dir / "grid_summary.json").exists()
    assert json.loads((output_dir / "grid_summary.json").read_text(encoding="utf-8"))["requested"] == 4


def test_grid_summary_counts_unpinned_cell_markers(monkeypatch, tmp_path):
    """``run_backtest_grid`` folds each routing marker on a cell row into
    its summary count — a grid that ran partly unpinned (mid-run pin
    fallback, spec-inexpressible cells) is countable in the summary file,
    not only visible in per-cell logs (mutation survivors: zeroing either
    count survived because every existing assertion checked ``== 0``
    against mocked marker-free rows)."""
    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")

    markers = iter([{"pin_fallback": True}, {"spec_inexpressible": True}])

    def fake_run_one(**kwargs):
        row = {
            "symbol": kwargs["symbol"],
            "timeframe": kwargs["timeframe"],
            "status": "ok",
            "total_trades": 0,
            "total_pnl": 0.0,
            "net_profit_pct": 0.0,
            "sharpe_ratio": 0.0,
            "cagr": 0.0,
            "max_drawdown_pct": 0.0,
            "win_rate": 0.0,
            "output": str(kwargs["output_dir"] / "fake.trades.json"),
        }
        row.update(next(markers))
        return row

    monkeypatch.setattr("runner.backtest_grid.run_one_backtest", fake_run_one)

    summary = run_backtest_grid(
        strategy=str(strategy),
        symbols=["XAUUSD", "SP500"],
        timeframes=["1h"],
        start="2025-01-01",
        end="2025-01-31",
        capital=10000.0,
        risk_pct=0.01,
        output_dir=tmp_path / "grid_out",
        max_workers=1,
    )

    assert summary["pin_fallback_cells"] == 1
    assert summary["spec_inexpressible_cells"] == 1
    assert summary["subprocess_unpinned_cells"] == 0


def test_subprocess_timeout_is_isolated_to_cell(monkeypatch, tmp_path):
    # A hung subprocess cell must be marked failed/timeout, not raise and abort
    # the whole grid run.
    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0] if args else "cmd", timeout=5)

    monkeypatch.setattr("runner.backtest_grid.subprocess.run", fake_run)

    result = run_one_backtest(
        strategy=str(strategy),
        symbol="SP500",
        timeframe="1h",
        start="2025-01-01",
        end="2025-12-31",
        engine="native",
        capital=10000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_dir=tmp_path / "out",
        data_dir="/tmp/data",
        timeout_seconds=5,
        skip_existing=False,
        use_subprocess=True,
    )

    assert result["status"] == "failed"
    assert result["error_class"] == "timeout"
    assert "timed out" in result["error"]


def test_subprocess_child_uses_filtered_environment(monkeypatch, tmp_path):
    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(args=args[0], returncode=1, stdout="failed", stderr="")

    monkeypatch.setattr("runner.backtest_grid.subprocess.run", fake_run)
    monkeypatch.setenv("NIM_API_KEY", "secret-key")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    result = run_one_backtest(
        strategy=str(strategy),
        symbol="SP500",
        timeframe="1h",
        start="2025-01-01",
        end="2025-12-31",
        engine="native",
        capital=10000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_dir=tmp_path / "out",
        data_dir="/tmp/data",
        timeout_seconds=5,
        skip_existing=False,
        use_subprocess=True,
    )

    env = captured["env"]
    assert result["status"] == "failed"
    assert "NIM_API_KEY" not in env
    assert "GITHUB_TOKEN" not in env
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["PYTHONUNBUFFERED"] == "1"


def test_subprocess_launch_failure_is_isolated_to_cell(monkeypatch, tmp_path):
    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")

    def fake_run(*args, **kwargs):
        raise OSError("python executable missing")

    monkeypatch.setattr("runner.backtest_grid.subprocess.run", fake_run)

    result = run_one_backtest(
        strategy=str(strategy),
        symbol="SP500",
        timeframe="1h",
        start="2025-01-01",
        end="2025-12-31",
        engine="native",
        capital=10000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_dir=tmp_path / "out",
        data_dir="/tmp/data",
        timeout_seconds=5,
        skip_existing=False,
        use_subprocess=True,
    )

    assert result["status"] == "failed"
    assert result["error_class"] == "subprocess_error"
    assert "python executable missing" in result["error"]


def test_in_process_reports_missing_sqlite_row_without_failing(monkeypatch, tmp_path):
    """A locked SQLite must not fail a grid cell whose artifact landed.

    ``backtest_store.save`` writes the artifact first, so a failing row
    write raises ``BacktestSqlitePersistError`` with the JSON already on
    disk. The cell keeps its ``ok`` status (the pre-S04 best-effort rule)
    but reports ``sqlite_persisted=False``, so the grid summary can surface
    a row that is missing without the cell looking like a failure.
    """
    from shared.models import BacktestMeta, BacktestResult

    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")

    monkeypatch.setattr(bg, "detect_strategy_type", lambda p: bg.StrategyType.MARKET_DATA)
    monkeypatch.setattr(bg, "resolve_strategy_parameters", lambda s, p: dict(p or {}))
    monkeypatch.setattr(bg, "_detect_date_range", lambda *a, **k: ("2024-01-01", "2024-02-01"))
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **k: [])
    monkeypatch.setattr(bg, "attach_daily_equity", lambda r, **k: r)
    monkeypatch.setattr(bg, "merge_canonical_stats", lambda r: None)

    class FakeEngine:
        default_signal_exit_fill = "next_open"

        def validate_config(self, config):
            return []

        def run(self, config, strategy):
            return BacktestResult(
                meta=BacktestMeta(
                    id="grid-cell-demo",
                    created_at="2024-01-01T00:00:00+00:00",
                    engine="native",
                    strategies=["trend_following"],
                    backtest_start="2024-01-01",
                    backtest_end="2024-02-01",
                    data={"symbols": ["SP500"], "timeframes": ["1h"]},
                ),
                trades=[],
                equity_curve=[],
                stats={},
            )

    monkeypatch.setattr(bg, "get_engine", lambda e: FakeEngine())
    monkeypatch.setattr(bg, "read_backtest_stats", lambda _path: {})

    real_save = bg.backtest_store.save

    def save_without_sqlite(result, **kwargs):
        kwargs["sqlite"] = False
        real_save(result, **kwargs)
        raise bg.backtest_store.BacktestSqlitePersistError("database is locked")

    monkeypatch.setattr(bg.backtest_store, "save", save_without_sqlite)

    result = bg.run_one_backtest_in_process(
        bg.CellRequest(
            strategy=str(strategy),
            symbol="SP500",
            timeframe="1h",
            start="",
            end="",
            engine="native",
            capital=10000.0,
            risk_pct=0.01,
            max_position_pct=None,
            max_leverage=None,
            intrabar_resolution="open_close",
            params=None,
            output_dir=tmp_path / "out",
            data_dir="/tmp/data",
            skip_existing=False,
            save_sqlite=True,
        )
    )

    assert result["status"] == "ok"
    assert result["sqlite_persisted"] is False
    expected_run_id = bg.build_run_id(str(strategy), "SP500", "1h")
    assert (tmp_path / "out" / f"{expected_run_id}.trades.json").is_file()


def test_in_process_uses_resolved_dates_for_daily_equity(monkeypatch, tmp_path):
    # Regression: attach_daily_equity must receive the resolved date range, not
    # the original (empty) start/end.
    from shared.models import BacktestMeta, BacktestResult

    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")

    monkeypatch.setattr(bg, "detect_strategy_type", lambda p: bg.StrategyType.MARKET_DATA)
    monkeypatch.setattr(bg, "resolve_strategy_parameters", lambda s, p: dict(p or {}))
    monkeypatch.setattr(bg, "_detect_date_range", lambda *a, **k: ("2024-01-01", "2024-02-01"))
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **k: [])
    monkeypatch.setattr(bg, "merge_canonical_stats", lambda r: None)

    captured: dict[str, str | None] = {}

    def fake_attach(result, *, start=None, end=None):
        captured["start_date"] = start
        captured["end_date"] = end
        return result

    monkeypatch.setattr(bg, "attach_daily_equity", fake_attach)

    class FakeEngine:
        default_signal_exit_fill = "next_open"

        def validate_config(self, config):
            return []

        def run(self, config, strategy):
            return BacktestResult(
                meta=BacktestMeta(
                    id="x",
                    created_at="2024-01-01T00:00:00+00:00",
                    engine="native",
                    strategies=["trend_following"],
                    backtest_start="2024-01-01",
                    backtest_end="2024-02-01",
                    data={"symbols": ["SP500"], "timeframes": ["1h"]},
                ),
                trades=[],
                equity_curve=[],
                stats={},
            )

    monkeypatch.setattr(bg, "get_engine", lambda e: FakeEngine())

    result = bg.run_one_backtest_in_process(
        bg.CellRequest(
            strategy=str(strategy),
            symbol="SP500",
            timeframe="1h",
            start="",
            end="",
            engine="native",
            capital=10000.0,
            risk_pct=0.01,
            max_position_pct=None,
            max_leverage=None,
            intrabar_resolution="open_close",
            params=None,
            output_dir=tmp_path / "out",
            data_dir="/tmp/data",
            skip_existing=False,
            save_sqlite=False,
        )
    )

    assert captured["start_date"] == "2024-01-01"
    assert captured["end_date"] == "2024-02-01"
    assert result["start"] == "2024-01-01"
    assert result["end"] == "2024-02-01"


def test_native_grid_refuses_use_trailing_sl_before_running_cells(monkeypatch, tmp_path):
    """A native grid whose params request trailing stops must fail fast.

    The maintainer decision (2026-11-23) makes ``use_trailing_sl=true`` an
    unsupported native configuration; the grid must refuse it up front instead
    of dispatching cells that would each compute a fixed stop.
    """
    strategy = tmp_path / "custom_swings_supertrend.py"
    strategy.write_text(
        "STRATEGY_META = {'name': 'custom_swings_supertrend'}\n"
        "def generate_signals(df, params):\n"
        "    import pandas as pd\n"
        "    return pd.Series(False, index=df.index), pd.Series(False, index=df.index), {}, []\n",
        encoding="utf-8",
    )

    def fail_if_cell_runs(**kwargs):
        raise AssertionError("grid cells must not run for a refused config")

    monkeypatch.setattr(bg, "run_one_backtest", fail_if_cell_runs)

    with pytest.raises(ValueError, match="trailing stops are not modelled by the native engine"):
        run_backtest_grid(
            strategy=str(strategy),
            symbols=["AAPL"],
            timeframes=["1d"],
            start="2024-01-01",
            end="2024-01-31",
            engine="native",
            params={"use_trailing_sl": True},
            output_dir=tmp_path / "out",
            save_sqlite=False,
        )


def test_native_grid_cell_refuses_use_trailing_sl(monkeypatch, tmp_path):
    """A direct in-process native cell carries the same refusal."""
    strategy = tmp_path / "custom_swings_supertrend.py"
    strategy.write_text(
        "STRATEGY_META = {'name': 'custom_swings_supertrend'}\n"
        "def generate_signals(df, params):\n"
        "    import pandas as pd\n"
        "    return pd.Series(False, index=df.index), pd.Series(False, index=df.index), {}, []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: [])

    result = bg.run_one_backtest_in_process(
        bg.CellRequest(
            strategy=str(strategy),
            symbol="AAPL",
            timeframe="1d",
            start="2024-01-01",
            end="2024-01-31",
            engine="native",
            capital=10_000.0,
            risk_pct=0.01,
            params={"use_trailing_sl": True},
            output_dir=tmp_path / "out",
            data_dir=str(tmp_path / "data"),
            skip_existing=False,
            save_sqlite=False,
        )
    )

    assert result["status"] == "failed"
    assert "trailing stops are not modelled by the native engine" in result["error"]


def test_subprocess_command_does_not_pass_grid_only_flags(tmp_path):
    """Regression (F3): runner.cli run has no --keep-indicators flag."""
    cmd = build_cli_command(
        strategy=str(tmp_path / "trend_following.py"),
        symbol="SP500",
        timeframe="1h",
        start="2025-01-01",
        end="2025-12-31",
        engine="native",
        capital=10000.0,
        risk_pct=0.01,
        max_position_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_path=tmp_path / "out.trades.json",
        data_dir="/tmp/data",
        save_sqlite=False,
    )

    assert "--keep-indicators" not in cmd
    assert "--skip-sqlite" in cmd


def test_subprocess_command_forwards_keep_indicators(tmp_path):
    """F3 residue: with keep_indicators=True the subprocess cell must pass the
    flag explicitly (runner.cli run accepts it) instead of silently dropping
    the knob in subprocess mode."""
    cmd = build_cli_command(
        strategy=str(tmp_path / "trend_following.py"),
        symbol="SP500",
        timeframe="1h",
        start="2025-01-01",
        end="2025-12-31",
        engine="native",
        capital=10000.0,
        risk_pct=0.01,
        max_position_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_path=tmp_path / "out.trades.json",
        data_dir="/tmp/data",
        save_sqlite=False,
        keep_indicators=True,
    )

    assert "--keep-indicators" in cmd


def test_no_date_range_is_fabricated_when_data_missing(tmp_path):
    """Regression (F19): missing data must fail loudly, not invent 2023..2025."""
    with pytest.raises(ValueError, match="No OHLCV data"):
        bg._detect_date_range("NOSUCHSYMBOL", "1h", str(tmp_path / "data"))


def test_read_backtest_stats_exposes_canonical_keys(tmp_path):
    """Regression (F40): canonical keys only; net_profit_pct is derived from
    total_return (never read from the stats dict) and the sharpe alias is gone."""
    path = tmp_path / "run.trades.json"
    path.write_text(
        json.dumps(
            {
                "meta": {"id": "run-1"},
                "trades": [{}],
                "stats": {"total_return": 0.05, "sharpe_ratio": 1.5},
            }
        ),
        encoding="utf-8",
    )
    stats = bg.read_backtest_stats(path)
    assert stats["total_return"] == 0.05
    assert stats["net_profit_pct"] == pytest.approx(5.0)
    assert stats["sharpe_ratio"] == 1.5
    # The non-canonical alias must not reappear in grid rows.
    assert "sharpe" not in stats
    # A stale/foreign net_profit_pct in the stats dict cannot leak through.
    poisoned = tmp_path / "poisoned.trades.json"
    poisoned.write_text(
        json.dumps(
            {
                "meta": {"id": "run-2"},
                "trades": [{}],
                "stats": {"net_profit_pct": 999.0},
            }
        ),
        encoding="utf-8",
    )
    poisoned_stats = bg.read_backtest_stats(poisoned)
    assert poisoned_stats["net_profit_pct"] is None


def test_read_backtest_stats_units_match_the_matrix_grid_contract(tmp_path):
    """Pin the units the frontend's ``matrix_grid`` payload declares (G22).

    ``frontend/src/api/metricScale.ts`` declares ``net_profit_pct`` "points"
    and ``win_rate``/``cagr``/``max_drawdown_pct``/``psr`` "fraction" for the
    matrix-grid artifact, and ``scripts/generate_matrix_grid_overview.py``
    passes these values through unscaled. If the producer's units drift, the
    strategy-selection grid prints 100x-off percents as measured values with
    no error — this is the producer half of that pin.
    """
    path = tmp_path / "run.trades.json"
    path.write_text(
        json.dumps(
            {
                "meta": {"id": "run-units"},
                "trades": [{}],
                "stats": {
                    "total_return": 0.05,
                    "win_rate": 0.6,
                    "cagr": 0.1,
                    "max_drawdown_pct": 0.2,
                },
            }
        ),
        encoding="utf-8",
    )
    stats = bg.read_backtest_stats(path)
    # total_return stays a fraction; net_profit_pct is derived as points.
    assert stats["total_return"] == pytest.approx(0.05)
    assert stats["net_profit_pct"] == pytest.approx(5.0)
    # The rest pass through as the canonical fractions the frontend declares.
    assert stats["win_rate"] == pytest.approx(0.6)
    assert stats["cagr"] == pytest.approx(0.1)
    assert stats["max_drawdown_pct"] == pytest.approx(0.2)


def test_missing_data_fails_only_that_cell(monkeypatch, tmp_path):
    """CodeRabbit (cycle 2, critical): a cell whose data cannot be resolved must
    produce a failed cell record — not raise out of run_one_backtest and abort
    the whole grid run."""
    result = run_one_backtest(
        strategy=str(tmp_path / "trend_following.py"),
        symbol="NOSUCHSYMBOL",
        timeframe="1h",
        start="",
        end="",
        engine="native",
        capital=10000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_dir=tmp_path / "out",
        data_dir=str(tmp_path / "data"),
        timeout_seconds=5,
        skip_existing=False,
        use_subprocess=False,
    )

    assert result["status"] == "failed"
    assert result["error_class"] == "no_data"
    assert "refusing to fabricate" in result["error"]
    assert result["finished_at"]


def test_detect_date_range_handles_case_insensitive_timestamp_column(tmp_path):
    """CodeRabbit (cycle 2, minor): a parquet whose timestamp column is cased
    differently must still contribute its range; a manifest-declared file
    without readable timestamp bounds fails loudly instead of being projected
    into a KeyError."""
    import pandas as pd

    from shared import ohlcv_store

    data_dir = tmp_path / "data"
    stamps = pd.date_range("2024-01-01", periods=5, freq="D", tz="UTC")
    closes = [1.0] * 5
    ohlcv_store.write_frame(
        data_dir,
        "test",
        "AAA",
        "1d",
        pd.DataFrame(
            {
                "Timestamp": stamps,
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
            }
        ),
        asset_class="equities",
    )

    start, end = bg._detect_date_range("AAA", "1d", str(data_dir))
    assert (start, end) == ("2024-01-01", "2024-01-05")

    # A manifest-declared file whose timestamps cannot be bounded at all:
    # detection must refuse loudly, not crash or fabricate a range.
    bbb_path = (
        ohlcv_store.source_dir(data_dir, "test") / "BBB" / "BBB_D1.parquet"
    )
    bbb_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"px": [1.0, 2.0]}).to_parquet(bbb_path, index=False)
    manifest = ohlcv_store.read_manifest(data_dir, "test")
    manifest.setdefault("BBB", {"files": {}})["files"]["BBB_D1.parquet"] = {
        "rows": 2
    }
    ohlcv_store.write_manifest(data_dir, "test", manifest)

    with pytest.raises(ValueError, match="valid timestamps"):
        bg._detect_date_range("BBB", "1d", str(data_dir))


def test_detect_date_range_uses_the_dataset_the_engines_would_load(tmp_path):
    """Grid date detection must resolve the same dataset ``find_dataset``
    picks, not the alphabetically-first source (see
    ``tests.test_runner_cli.test_detect_date_range_uses_the_dataset_the_engines_would_load``).
    This test fails on the pre-fix code (``min(entries, key=path)``)."""
    from shared import ohlcv_store
    from tests.helpers import write_two_source_dataset

    data_dir = tmp_path / "data"
    write_two_source_dataset(
        data_dir, "SPY", {"alpaca": ("2020-01-01", 250), "dukascopy": ("2022-01-01", 250)}
    )

    entry = ohlcv_store.find_dataset(data_dir, "SPY", "1d")
    assert entry is not None
    assert entry.source == "dukascopy"
    assert bg._detect_date_range("SPY", "1d", str(data_dir)) == (
        "2022-01-01",
        "2022-09-07",
    )


def test_grid_tasks_carry_keep_indicators(tmp_path, monkeypatch):
    """CodeRabbit (cycle 2, major): run_backtest_grid must forward
    keep_indicators into each cell request instead of silently dropping it."""
    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")
    captured: list[dict] = []

    def fake_run_one(**kwargs):
        captured.append(kwargs)
        return {"symbol": kwargs["symbol"], "timeframe": kwargs["timeframe"], "status": "failed",
                "finished_at": "2026-09-03T00:00:00+00:00"}

    monkeypatch.setattr("runner.backtest_grid.run_one_backtest", fake_run_one)

    run_backtest_grid(
        strategy=str(strategy), symbols=["XAUUSD"], timeframes=["1h"],
        start="2025-01-01", end="2025-01-31", output_dir=tmp_path / "out",
        max_workers=1, keep_indicators=True,
    )

    assert captured
    assert all(cell["keep_indicators"] is True for cell in captured)


# ─── grid cell identity: a stale artifact is refused, never reused ───────────


def _write_frame(data_dir, source: str = "yfinance", *, periods: int = 5):
    """One AAPL/1d dataset under ``data_dir`` via the shared fixture helper."""
    import pandas as pd

    closes = [float(index + 1) for index in range(periods)]
    return write_ohlcv(
        data_dir,
        "AAPL",
        pd.DataFrame(
            {
                "timestamp": pd.date_range(
                    "2024-01-01", periods=periods, freq="D", tz="UTC"
                ),
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1.0] * periods,
            }
        ),
        timeframe="1d",
        source=source,
        asset_class="equity",
    )


_DEMO_SOURCE = "STRATEGY_META = {'name': 'demo'}\n"


def _identity_fixture(
    tmp_path,
    *,
    periods: int = 5,
    stamp: bool = True,
    source: str = _DEMO_SOURCE,
):
    """A data dir, a strategy file and a persisted cell artifact for one cell.

    Returns ``(request, artifact, data_dir)``. When ``stamp`` is set the artifact
    carries the identity a real run would have written, so the reuse decision
    has something legitimate to accept.
    """
    from shared.models import BacktestMeta, BacktestResult

    data_dir = tmp_path / "data"
    _write_frame(data_dir, periods=periods)
    output_dir = tmp_path / "out"
    output_dir.mkdir(parents=True, exist_ok=True)
    strategy = tmp_path / "demo.py"
    strategy.write_text(source, encoding="utf-8")

    request = bg.CellRequest(
        strategy=str(strategy),
        symbol="AAPL",
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-05",
        engine="native",
        capital=10_000.0,
        risk_pct=0.01,
        params=None,
        output_dir=output_dir,
        data_dir=str(data_dir),
        skip_existing=True,
        save_sqlite=False,
    )
    result = BacktestResult(
        meta=BacktestMeta(
            id=bg.build_run_id(str(strategy), "AAPL", "1d"),
            created_at="2024-01-06T00:00:00+00:00",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-05",
            initial_capital=10_000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        ),
        trades=[],
        equity_curve=[],
        stats={},
    )
    if stamp:
        identity = bg._cell_identity(request, "2024-01-01", "2024-01-05")
        result.meta.data = {**result.meta.data, "grid_identity": identity}
    artifact = output_dir / f"{bg.build_run_id(str(strategy), 'AAPL', '1d')}.trades.json"
    result.save(artifact)
    return request, artifact, data_dir


def _cell_record(request) -> dict:
    record = bg._init_cell_result(request)
    return record


def test_resume_recomputes_when_the_underlying_frame_changed(tmp_path):
    """A re-downloaded parquet is the defect this identity exists for.

    Every field the artifact records -- engine, symbol, window, capital, params
    -- is unchanged by a re-download, so the artifact metadata check passes and
    the data fingerprint is the only thing that can catch it. Reusing here
    reports numbers from five bars as the answer for nine.
    """
    request, _artifact, data_dir = _identity_fixture(tmp_path)
    # A different length, so this is not a mere mtime touch.
    _write_frame(data_dir, periods=9)

    record = _cell_record(request)

    assert record["status"] == "pending", (
        "the cell must recompute: the data it was computed from no longer exists"
    )


def test_resume_recomputes_when_the_strategy_source_changed(tmp_path):
    request, _artifact, _parquet = _identity_fixture(tmp_path)
    strategy_path = bg.Path(request.strategy)
    strategy_path.write_text(
        "STRATEGY_META = {'name': 'demo'}\n# edited after the run\n",
        encoding="utf-8",
    )

    assert _cell_record(request)["status"] == "pending"


def test_resume_recomputes_when_a_risk_knob_changed(tmp_path):
    """risk_per_trade_pct/max_leverage are not in the artifact schema.

    The identity carries them, so changing one invalidates the cell instead of
    silently returning a run sized with the old knob.
    """
    from dataclasses import replace

    request, _artifact, _parquet = _identity_fixture(tmp_path)

    assert _cell_record(replace(request, risk_pct=0.05))["status"] == "pending"
    assert _cell_record(replace(request, max_leverage=3.0))["status"] == "pending"


def test_resume_refuses_the_artifact_of_another_strategy_with_the_same_source(tmp_path):
    """The folder name in the identity decides, not the name in the result."""
    from dataclasses import replace

    request, artifact, _parquet = _identity_fixture(tmp_path)
    copy = tmp_path / "copy.py"
    copy.write_bytes(bg.Path(request.strategy).read_bytes())
    artifact.rename(artifact.with_name(f"{bg.build_run_id(str(copy), 'AAPL', '1d')}.trades.json"))

    assert _cell_record(replace(request, strategy=str(copy)))["status"] == "pending"


def test_resume_refuses_a_cell_whose_strategy_source_was_not_identified(tmp_path):
    """A bare strategy name gives no source hash: unknown is not unchanged."""
    from dataclasses import replace

    request, artifact, _parquet = _identity_fixture(tmp_path)
    by_name = replace(request, strategy="demo")
    result = bg.BacktestResult.load(artifact)
    identity = bg._cell_identity(by_name, "2024-01-01", "2024-01-05")
    result.meta.data = {**result.meta.data, "grid_identity": identity}
    result.save(artifact)

    assert identity["config"]["strategy_sha256"] is None
    assert _cell_record(by_name)["status"] == "pending"


@pytest.fixture
def helper848(tmp_path, monkeypatch):
    """A repository module of a throwaway repository that a strategy can import."""
    from shared import loaded_code

    monkeypatch.setattr(loaded_code, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    helper = tmp_path / "helper848.py"
    helper.write_text("LIMIT = 1\n", encoding="utf-8")
    yield helper
    sys.modules.pop("helper848", None)


_IMPORTS_HELPER848 = "import helper848\nSTRATEGY_META = {'name': 'demo'}\n"


def test_resume_recomputes_when_an_imported_module_changed(tmp_path, helper848):
    """#848: the strategy file is unchanged, the shared helper it runs is not."""
    request, _artifact, _parquet = _identity_fixture(tmp_path, source=_IMPORTS_HELPER848)
    assert _cell_record(request)["status"] == "skipped_existing"

    helper848.write_text("LIMIT = 2\n", encoding="utf-8")

    assert _cell_record(request)["status"] == "pending"


def test_resume_refuses_an_artifact_that_never_carried_an_identity(tmp_path):
    """A legacy artifact promises nothing about what it was computed from.

    Refusing it costs one recompute; serving it is how a stale artifact gets
    reported as current.
    """
    request, _artifact, _parquet = _identity_fixture(tmp_path, stamp=False)

    assert _cell_record(request)["status"] == "pending"


def test_resume_reuses_an_artifact_whose_identity_still_holds(tmp_path):
    """The gate has to accept a genuinely current cell, or --resume is useless."""
    request, _artifact, _parquet = _identity_fixture(tmp_path)

    record = _cell_record(request)

    assert record["status"] == "skipped_existing"
    assert record["grid_identity"], "a reused cell must report the identity it matched"


def test_resume_row_carries_unpinned_markers_from_the_artifact(tmp_path):
    """``--resume`` must not launder an unpinned run into a pinned one.

    The artifact's ``pin_fallback``/``spec_inexpressible`` stamps are the
    only surviving record that the cell ran without a manifest pin; the
    reused row has to carry them or the summary reports zero unpinned
    cells for a grid that ran entirely unpinned.
    """
    from shared.models import BacktestResult

    request, artifact, _parquet = _identity_fixture(tmp_path)
    result = BacktestResult.load(artifact)
    result.meta.data = {
        **result.meta.data,
        "pin_fallback": True,
        "spec_inexpressible": True,
        "subprocess_unpinned": True,
    }
    result.save(artifact)

    record = _cell_record(request)

    assert record["status"] == "skipped_existing"
    assert record["pin_fallback"] is True
    assert record["spec_inexpressible"] is True
    assert record["subprocess_unpinned"] is True


def test_resume_counts_a_markerless_legacy_artifact_as_unpinned(tmp_path):
    """A pre-routing artifact carries NO routing marker and NO ``job_spec``
    provenance — ``--resume`` must not launder it into a pinned cell: the
    reused row has to carry ``reused_unpinned`` and the artifact keeps the
    stamp so the NEXT resume still counts it."""
    from shared.models import BacktestResult

    request, artifact, _parquet = _identity_fixture(tmp_path)

    record = _cell_record(request)

    assert record["status"] == "skipped_existing"
    assert record["reused_unpinned"] is True
    persisted = BacktestResult.load(artifact)
    assert persisted.meta.data["reused_unpinned"] is True


def test_grid_summary_counts_reused_unpinned_cells(tmp_path, monkeypatch):
    """The row marker must reach ``grid_summary.json``: a resumed grid
    whose only cell is a pre-routing artifact reports
    ``reused_unpinned_cells=1``, not zero unpinned cells."""
    request, _artifact, _parquet = _identity_fixture(tmp_path)
    monkeypatch.setattr(bg, "require_generated_strategy_approval", lambda s: None)

    summary = run_backtest_grid(
        strategy=request.strategy,
        symbols=["AAPL"],
        timeframes=["1d"],
        start="2024-01-01",
        end="2024-01-05",
        engine="native",
        capital=10_000.0,
        risk_pct=0.01,
        output_dir=bg.Path(request.output_dir),
        data_dir=request.data_dir,
        skip_existing=True,
        save_sqlite=False,
    )

    assert summary["reused_unpinned_cells"] == 1
    assert summary["runs"][0]["reused_unpinned"] is True
    # A marker-carrying or routed artifact must NOT be double-counted.
    assert summary["pin_fallback_cells"] == 0
    assert summary["spec_inexpressible_cells"] == 0
    assert summary["subprocess_unpinned_cells"] == 0


def test_subprocess_cell_is_marked_unpinned(monkeypatch, tmp_path):
    """The subprocess path never attempts ``cell_job_spec`` — every such
    cell ran without a manifest pin BY REQUESTED MODE, so its row AND its
    artifact carry ``subprocess_unpinned`` (kept distinct from
    ``spec_inexpressible`` so --subprocess grids cannot mask genuinely
    inexpressible cells)."""
    from shared.models import BacktestMeta, BacktestResult

    request, artifact, _parquet = _identity_fixture(tmp_path, stamp=False)
    artifact.unlink()
    output_dir = bg.Path(request.output_dir)

    def fake_run(cmd, **kwargs):
        BacktestResult(
            meta=BacktestMeta(
                id=bg.build_run_id(request.strategy, "AAPL", "1d"),
                created_at="2024-01-06T00:00:00+00:00",
                engine="native",
                strategies=["demo"],
                backtest_start="2024-01-01",
                backtest_end="2024-01-05",
                initial_capital=10_000.0,
                data={"symbols": ["AAPL"], "timeframes": ["1d"]},
            ),
            trades=[],
            equity_curve=[],
            stats={},
        ).save(artifact)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok")

    monkeypatch.setattr("runner.backtest_grid.subprocess.run", fake_run)
    monkeypatch.setattr(bg, "require_generated_strategy_approval", lambda s: None)

    result = bg.run_one_backtest(
        strategy=request.strategy,
        symbol=request.symbol,
        timeframe=request.timeframe,
        start=request.start,
        end=request.end,
        engine=request.engine,
        capital=request.capital,
        risk_pct=request.risk_pct,
        max_position_exposure_pct=request.max_position_exposure_pct,
        max_leverage=request.max_leverage,
        intrabar_resolution=request.intrabar_resolution,
        params=request.params,
        output_dir=output_dir,
        data_dir=request.data_dir,
        timeout_seconds=30,
        skip_existing=False,
        use_subprocess=True,
        save_sqlite=False,
    )

    assert result["status"] == "ok", result.get("error")
    assert result["subprocess_unpinned"] is True
    assert "spec_inexpressible" not in result
    persisted = BacktestResult.load(artifact)
    assert persisted.meta.data["subprocess_unpinned"] is True
    assert persisted.meta.data["grid_identity"]


def _run_in_process_with_fake_engine(
    monkeypatch,
    tmp_path,
    *,
    requested: str,
    reported: str,
    source: str = _DEMO_SOURCE,
    during_run=lambda: None,
):
    """Run one in-process cell against a fake engine that returns an empty result.

    ``requested`` is the engine spelling on the request, ``reported`` the engine
    the result names. Returns ``(request, artifact, result)``.
    """
    from dataclasses import replace

    from shared.models import BacktestMeta, BacktestResult

    request, artifact, _parquet = _identity_fixture(tmp_path, stamp=False, source=source)
    request = replace(request, engine=requested)
    artifact.unlink()
    monkeypatch.setattr(bg, "require_generated_strategy_approval", lambda strategy: None)
    monkeypatch.setattr(bg, "detect_strategy_type", lambda path: bg.StrategyType.MARKET_DATA)
    monkeypatch.setattr(
        bg, "resolve_strategy_parameters", lambda strategy, params: dict(params or {})
    )
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: [])
    monkeypatch.setattr(bg, "attach_daily_equity", lambda result, **kwargs: result)
    monkeypatch.setattr(bg, "merge_canonical_stats", lambda result: None)

    class FakeEngine:
        default_signal_exit_fill = "next_open"

        def validate_config(self, config):
            return []

        def run(self, config, strategy):
            during_run()
            return BacktestResult(
                meta=BacktestMeta(
                    id=bg.build_run_id(strategy, "AAPL", "1d"),
                    created_at="2024-01-06T00:00:00+00:00",
                    engine=reported,
                    strategies=["demo"],
                    backtest_start="2024-01-01",
                    backtest_end="2024-01-05",
                    initial_capital=10_000.0,
                    data={"symbols": ["AAPL"], "timeframes": ["1d"]},
                ),
                trades=[],
                equity_curve=[],
                stats={},
            )

    monkeypatch.setattr(bg, "get_engine", lambda engine: FakeEngine())
    return request, artifact, bg.run_one_backtest_in_process(request)


def test_in_process_cell_stamps_its_identity(monkeypatch, tmp_path):
    """A finished cell must be resumable: no stamp, no reuse next time."""
    request, artifact, result = _run_in_process_with_fake_engine(
        monkeypatch, tmp_path, requested="native", reported="native"
    )

    assert result["status"] == "ok"
    stamped = json.loads(artifact.read_text(encoding="utf-8"))["meta"]["data"]["grid_identity"]
    assert stamped["fingerprint"] == result["grid_identity"]
    assert stamped["data"] is not None, "the stamp must record the data it read"
    # The point of the stamp: the very next resume accepts it.
    assert _cell_record(request)["status"] == "skipped_existing"


@pytest.mark.parametrize("edited", [False, True])
def test_in_process_cell_is_not_stamped_with_code_it_did_not_run(
    monkeypatch, tmp_path, helper848, edited
):
    """#848: an imported module stays loaded, so an edit during a grid has no effect.

    Stamping the new file would make the next resume report old numbers as current.
    """
    from shared import loaded_code

    loaded_code.install()

    def during_run():
        importlib.import_module("helper848")
        if edited:
            helper848.write_text("LIMIT = 2\n", encoding="utf-8")

    request, _artifact, result = _run_in_process_with_fake_engine(
        monkeypatch,
        tmp_path,
        requested="native",
        reported="native",
        source=_IMPORTS_HELPER848,
        during_run=during_run,
    )

    assert result["status"] == "ok"
    assert _cell_record(request)["status"] == ("pending" if edited else "skipped_existing")


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("route", ["in_process", "subprocess"])
def test_a_cell_whose_strategy_was_edited_during_the_run_is_not_reused(
    monkeypatch, tmp_path, route, edited
):
    """#911: the numbers come from the old file, the identity named the new one."""
    strategy_files = []

    def during_run():
        [strategy] = tmp_path.rglob("demo.py")
        strategy_files.append(strategy)
        if edited:
            strategy.write_text(f"{_DEMO_SOURCE}# edited\n", encoding="utf-8")

    if route == "in_process":
        request, artifact, result = _run_in_process_with_fake_engine(
            monkeypatch,
            tmp_path,
            requested="native",
            reported="native",
            during_run=during_run,
        )
    else:
        request, artifact, result = _run_subprocess_cell(
            monkeypatch, tmp_path, source=_DEMO_SOURCE, during_run=during_run
        )

    assert strategy_files == [bg.Path(request.strategy)]
    assert result["status"] == "ok"
    config = json.loads(artifact.read_text(encoding="utf-8"))["meta"]["data"]["grid_identity"][
        "config"
    ]
    assert (config["strategy_sha256"] is None) is edited
    assert _cell_record(request)["status"] == ("pending" if edited else "skipped_existing")


def test_a_grid_records_loaded_code_before_its_first_cell(monkeypatch, tmp_path):
    """#848: without the record an imported module cannot be proven current."""
    from shared import loaded_code

    calls = []
    monkeypatch.setattr(loaded_code, "install", lambda: calls.append("install"))
    monkeypatch.setattr(
        bg, "run_one_backtest", lambda **task: calls.append("cell") or {"status": "failed"}
    )

    run_backtest_grid(
        strategy="demo.py", symbols=["AAPL"], timeframes=["1d"], output_dir=tmp_path
    )

    assert calls == ["install", "cell"]


def test_in_process_out_of_scope_engine_stamps_not_modeled_slippage(monkeypatch, tmp_path):
    """#130: an in-process out-of-scope-engine cell must record the explicit 'not
    modeled' slippage note on its artifact — never silence. Guards the
    ``meta.data['slippage']`` setdefault in ``_run_backtest_in_process_body``."""
    _request, artifact, result = _run_in_process_with_fake_engine(
        monkeypatch, tmp_path, requested="stub_engine", reported="stub_engine"
    )

    assert result["status"] == "ok"
    slippage = json.loads(artifact.read_text(encoding="utf-8"))["meta"]["data"]["slippage"]
    assert slippage["models"] == {}
    assert "does not apply a slippage model" in slippage["note"]


def test_in_process_mixed_case_native_engine_is_slippage_capable(monkeypatch, tmp_path):
    """#318: ``get_engine`` resolves ``NATIVE`` to the native adapter, so the
    cell's slippage bookkeeping must resolve the same engine — a mixed-case
    spelling is not an out-of-scope engine and must not stamp the
    'not modeled' note."""
    _request, artifact, result = _run_in_process_with_fake_engine(
        monkeypatch, tmp_path, requested="NATIVE", reported="native"
    )

    assert result["status"] == "ok"
    meta_data = json.loads(artifact.read_text(encoding="utf-8"))["meta"]["data"]
    assert "does not apply a slippage model" not in json.dumps(meta_data)


def _run_subprocess_cell(monkeypatch, tmp_path, *, source: str, during_run=lambda: None):
    """Run one ``--subprocess`` cell whose child writes a plain artifact."""
    from shared.models import BacktestMeta, BacktestResult

    request, artifact, _parquet = _identity_fixture(tmp_path, stamp=False, source=source)
    artifact.unlink()
    monkeypatch.setattr(bg, "require_generated_strategy_approval", lambda strategy: None)

    def fake_run(cmd, **kwargs):
        during_run()
        BacktestResult(
            meta=BacktestMeta(
                id="grid_demo_aapl_1d",
                created_at="2024-01-06T00:00:00+00:00",
                engine="native",
                strategies=["demo"],
                backtest_start="2024-01-01",
                backtest_end="2024-01-05",
                initial_capital=10_000.0,
                data={"symbols": ["AAPL"], "timeframes": ["1d"]},
            ),
            trades=[],
            equity_curve=[],
            stats={},
        ).save(artifact)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok")

    monkeypatch.setattr(bg.subprocess, "run", fake_run)

    result = run_one_backtest(
        strategy=request.strategy,
        symbol="AAPL",
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-05",
        engine="native",
        capital=10_000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_dir=request.output_dir,
        data_dir=request.data_dir,
        timeout_seconds=10,
        skip_existing=True,
        use_subprocess=True,
        save_sqlite=False,
    )
    return request, artifact, result


def test_subprocess_cell_stamps_its_identity(monkeypatch, tmp_path):
    """`runner.cli` knows nothing about grid identity, so the parent writes it.

    An unstamped artifact is one the next --resume must refuse, so a cell that
    could not be stamped is a failed cell rather than a slower one.
    """
    request, artifact, result = _run_subprocess_cell(
        monkeypatch, tmp_path, source=_DEMO_SOURCE
    )

    assert result["status"] == "ok"
    assert json.loads(artifact.read_text(encoding="utf-8"))["meta"]["data"]["grid_identity"]

    assert _cell_record(request)["status"] == "skipped_existing"


@pytest.mark.parametrize("edited", [False, True])
def test_subprocess_cell_edited_during_the_run_is_not_reused(
    monkeypatch, tmp_path, helper848, edited
):
    """#848: which version of the module the child imported is unknown."""

    def during_run():
        if edited:
            helper848.write_text("LIMIT = 2\n", encoding="utf-8")

    request, artifact, result = _run_subprocess_cell(
        monkeypatch, tmp_path, source=_IMPORTS_HELPER848, during_run=during_run
    )

    assert result["status"] == "ok"
    stamped = json.loads(artifact.read_text(encoding="utf-8"))["meta"]["data"]["grid_identity"]
    assert ("imported_modules_unresolved" in stamped["config"]) is edited
    assert _cell_record(request)["status"] == ("pending" if edited else "skipped_existing")


def test_subprocess_cell_that_cannot_be_stamped_is_a_failed_cell(monkeypatch, tmp_path):
    """The subprocess exits 0 but leaves an artifact that cannot carry an identity.

    Reporting that cell as finished would hand the operator numbers from a
    result the next --resume is obliged to throw away.
    """
    request, artifact, _parquet = _identity_fixture(tmp_path, stamp=False)
    monkeypatch.setattr(bg, "require_generated_strategy_approval", lambda strategy: None)

    def fake_run(cmd, **kwargs):
        artifact.write_text("{not json", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok")

    monkeypatch.setattr(bg.subprocess, "run", fake_run)

    result = run_one_backtest(
        strategy=request.strategy,
        symbol="AAPL",
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-05",
        engine="native",
        capital=10_000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_dir=request.output_dir,
        data_dir=request.data_dir,
        timeout_seconds=10,
        skip_existing=True,
        use_subprocess=True,
        save_sqlite=False,
    )

    assert result["status"] == "failed", (
        "an unstamped cell would be reported as a finished result that the next "
        "resume is obliged to throw away"
    )
    assert "identity" in result["error"]


def test_compute_stats_publishes_the_fractional_units_the_grid_declares():
    """Pin the ENGINE's units, not a passthrough fixture's (G22).

    ``metricScale.ts`` declares ``matrix_grid`` cells ``max_drawdown_pct``,
    ``cagr`` and ``win_rate`` as fractions because ``runner/stats.py`` emits
    fractions (``runner/stats.py`` docstring: "positive fraction (0.05 =
    5%)"). A unit change in the engine must fail here — the artifact-side
    pin feeds a hand-written fixture and cannot see it.
    """
    from runner.stats import compute_stats
    from shared.models import EquityPoint, Trade, TradeExit

    def trade(trade_id: int, day: str, pnl: float) -> Trade:
        return Trade(
            id=trade_id,
            symbol="EURUSD",
            direction="LONG",
            entry_time=f"{day}T08:00:00Z",
            entry_price=1.1,
            quantity=1.0,
            exits=[
                TradeExit(
                    time=f"{day}T16:00:00Z",
                    price=1.1,
                    quantity=1.0,
                    pnl=pnl,
                )
            ],
            pnl=pnl,
            net_pnl=pnl,
        )

    trades = [
        trade(1, "2024-01-02", 100.0),
        trade(2, "2024-01-03", -50.0),
        trade(3, "2024-01-04", 25.0),
    ]
    equity_curve = [
        EquityPoint(time="2024-01-02T00:00:00Z", equity=100_000.0),
        EquityPoint(time="2024-01-03T00:00:00Z", equity=100_100.0),
        EquityPoint(time="2024-01-04T00:00:00Z", equity=100_050.0),
        EquityPoint(time="2024-01-05T00:00:00Z", equity=100_075.0),
    ]

    stats = compute_stats(
        trades, initial_capital=100_000.0, equity_curve=equity_curve
    )

    # Fractions, not percent points: a points convention would publish 50.0,
    # ~0.075 and a CAGR near 4 for this curve.
    assert stats["win_rate"] == pytest.approx(2 / 3, abs=1e-3)
    # max_drawdown_pct is a signed fraction (peak 100100 -> trough 100050).
    assert stats["max_drawdown_pct"] == pytest.approx(-0.0005, abs=1e-3)
    assert stats["total_return"] == pytest.approx(0.00075, abs=1e-6)
    assert stats["cagr"] is not None
    assert abs(stats["cagr"]) < 1


# ─── #431: per-run rule sets reach every grid route ─────────────────────────

_GRID_RULES = {"broker_volume": {"mode": "refuse", "min_volume": 1.0, "volume_step": 1.0}}


def test_subprocess_command_forwards_the_canonical_rule_set(tmp_path):
    """The child runs exactly the rules the parent stamps into the identity."""
    from runner.engines.rules import canonical_rule_set

    common = dict(
        strategy=str(tmp_path / "trend_following.py"),
        symbol="SP500",
        timeframe="1h",
        start="2025-01-01",
        end="2025-12-31",
        engine="native",
        capital=10000.0,
        risk_pct=0.01,
        output_path=tmp_path / "out.trades.json",
    )
    ruled = build_cli_command(**common, rules={"broker_volume": {"volume_step": 1.0}})
    rules_arg = json.loads(ruled[ruled.index("--rules") + 1])
    assert rules_arg == canonical_rule_set({"broker_volume": {"volume_step": 1.0}})
    assert rules_arg["broker_volume"]["mode"] == "refuse", "defaults are resolved"

    for rule_free in (None, {}):
        assert "--rules" not in build_cli_command(**common, rules=rule_free)


def test_resume_recomputes_when_the_rule_set_changed(tmp_path):
    """A rule-free artifact must never answer a ruled request, and vice versa."""
    from dataclasses import replace

    from runner.engines.rules import BacktestRuleSet

    request, _artifact, _parquet = _identity_fixture(tmp_path)
    ruled = replace(request, rules=BacktestRuleSet.model_validate(_GRID_RULES))

    assert _cell_record(request)["status"] == "skipped_existing"
    assert _cell_record(ruled)["status"] == "pending"


def test_resume_reuses_a_ruled_artifact_only_under_the_same_rules(tmp_path):
    from dataclasses import replace

    from runner.engines.rules import BacktestRuleSet

    rules = BacktestRuleSet.model_validate(_GRID_RULES)
    rule_free, artifact, _parquet = _identity_fixture(tmp_path)
    ruled = replace(rule_free, rules=rules)
    # Re-stamp the artifact as a ruled run would have written it.
    bg._stamp_cell_identity(artifact, bg._cell_identity(ruled, "2024-01-01", "2024-01-05"))

    assert _cell_record(ruled)["status"] == "skipped_existing"
    assert _cell_record(rule_free)["status"] == "pending"
    other_rules = BacktestRuleSet.model_validate(
        {"broker_volume": {**_GRID_RULES["broker_volume"], "mode": "round_up"}}
    )
    assert _cell_record(replace(rule_free, rules=other_rules))["status"] == "pending"


def _demo_cell_result(strategy: str):
    """The minimal AAPL/1d artifact the fake engine or child writes."""
    from shared.models import BacktestMeta, BacktestResult

    return BacktestResult(
        meta=BacktestMeta(
            id=bg.build_run_id(strategy, "AAPL", "1d"),
            created_at="2024-01-06T00:00:00+00:00",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-05",
            initial_capital=10_000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        ),
        trades=[],
        equity_curve=[],
        stats={},
    )


def _run_ruled_cell(request, *, use_subprocess: bool) -> dict:
    """One ``run_one_backtest`` call for the identity fixture's cell, ruled."""
    return run_one_backtest(
        strategy=request.strategy,
        symbol="AAPL",
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-05",
        engine="native",
        capital=10_000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        intrabar_resolution="open_close",
        params=None,
        output_dir=request.output_dir,
        data_dir=request.data_dir,
        timeout_seconds=10,
        skip_existing=False,
        use_subprocess=use_subprocess,
        save_sqlite=False,
        rules=_GRID_RULES,
    )


@pytest.mark.parametrize("use_subprocess", [False, True])
def test_a_ruled_cell_applies_and_stamps_its_rules_on_every_route(
    monkeypatch, tmp_path, use_subprocess
):
    """Legacy direct route: the engine config carries the rules. Subprocess
    route: the child gets ``--rules``. Both stamp them into the identity."""
    request, artifact, _parquet = _identity_fixture(tmp_path, stamp=False)
    artifact.unlink()
    monkeypatch.setattr(bg, "require_generated_strategy_approval", lambda strategy: None)
    seen = {}

    if use_subprocess:

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            _demo_cell_result(request.strategy).save(artifact)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok")

        monkeypatch.setattr(bg.subprocess, "run", fake_run)
    else:
        monkeypatch.setattr(
            bg, "detect_strategy_type", lambda path: bg.StrategyType.MARKET_DATA
        )
        monkeypatch.setattr(
            bg, "resolve_strategy_parameters", lambda strategy, params: dict(params or {})
        )
        monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: [])
        monkeypatch.setattr(bg, "attach_daily_equity", lambda result, **kwargs: result)
        monkeypatch.setattr(bg, "merge_canonical_stats", lambda result: None)

        class RuledEngine:
            name = "native"
            default_signal_exit_fill = "next_open"
            supports_rules = True
            supported_rule_names = frozenset({"broker_volume", "loss_breaker"})

            def validate_config(self, config):
                return []

            def run(self, config, strategy):
                seen["rules"] = config.rules
                return _demo_cell_result(strategy)

        monkeypatch.setattr(bg, "get_engine", lambda engine: RuledEngine())

    result = _run_ruled_cell(request, use_subprocess=use_subprocess)

    assert result["status"] == "ok", result.get("error")
    if use_subprocess:
        assert "--rules" in seen["cmd"]
    else:
        assert seen["rules"] is not None
        assert seen["rules"].broker_volume.volume_step == 1.0
    stamped = json.loads(artifact.read_text(encoding="utf-8"))["meta"]["data"]["grid_identity"]
    assert "rules" in stamped["config"]


def test_grid_refuses_rules_its_engine_cannot_apply_before_running_cells(
    monkeypatch, tmp_path
):
    """Refuse, don't ignore: no cell may run rule-free under a ruled request."""
    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")

    class RuleFreeEngine:
        name = "rule_free_engine"

    def fail_if_cell_runs(**kwargs):
        raise AssertionError("grid cells must not run for a refused rule set")

    monkeypatch.setattr(bg, "run_one_backtest", fail_if_cell_runs)
    monkeypatch.setattr(bg, "get_engine", lambda engine: RuleFreeEngine())

    with pytest.raises(ValueError, match="does not apply backtest rules"):
        run_backtest_grid(
            strategy=str(strategy),
            symbols=["AAPL"],
            timeframes=["1d"],
            start="2024-01-01",
            end="2024-01-31",
            engine="rule_free_engine",
            output_dir=tmp_path / "out",
            save_sqlite=False,
            rules=_GRID_RULES,
        )


def test_grid_tasks_and_summary_carry_the_rule_set(monkeypatch, tmp_path):
    from runner.engines.rules import BacktestRuleSet, canonical_rule_set

    strategy = tmp_path / "trend_following.py"
    strategy.write_text("STRATEGY_META = {'name': 'trend_following'}\n", encoding="utf-8")
    seen: list = []

    def fake_cell(**kwargs):
        seen.append(kwargs["rules"])
        return {"symbol": kwargs["symbol"], "timeframe": kwargs["timeframe"], "status": "ok"}

    monkeypatch.setattr(bg, "run_one_backtest", fake_cell)

    ruled = run_backtest_grid(
        strategy=str(strategy),
        symbols=["AAPL", "MSFT"],
        timeframes=["1d"],
        output_dir=tmp_path / "ruled",
        save_sqlite=False,
        rules=_GRID_RULES,
    )
    assert seen == [BacktestRuleSet.model_validate(_GRID_RULES)] * 2
    assert ruled["rules"] == canonical_rule_set(_GRID_RULES)

    seen.clear()
    rule_free = run_backtest_grid(
        strategy=str(strategy),
        symbols=["AAPL"],
        timeframes=["1d"],
        output_dir=tmp_path / "free",
        save_sqlite=False,
        rules={},
    )
    assert seen == [None], "an empty section is the rule-free run"
    assert "rules" not in rule_free
