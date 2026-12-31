from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import optuna
import pandas as pd
import pytest
from pydantic import ValidationError

import runner.optimizer as optimizer_module
import shared.backtest_store as backtest_store
from data_tools.auto_download import has_ohlcv_bars_in_range
from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade, TradeExit


@pytest.fixture(autouse=True)
def _isolated_optimizer_db(isolated_db, monkeypatch):
    """Every test here gets a throwaway SQLite DB and artifact tree.

    ``_load_base_backtest`` consults the DB before the artifact, so a row
    another test (or the session-shared sandbox) happens to hold would
    silently win over the artifact a test wrote — results would depend on
    test order. The artifact half is pinned at the sandbox tree for the same
    reason: a test that forgets its own ``BACKTESTS_DIR`` patch must not read
    the checkout's real corpus.
    """
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtest_store.backtests_dir())


def _optimization_config(*, train_split_pct: float) -> optimizer_module.OptimizationConfig:
    return optimizer_module.OptimizationConfig(
        base_backtest_id="base-demo",
        target_metric="sharpe",
        n_trials=1,
        train_split_pct=train_split_pct,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2, "step": 1}},
    )


def test_optimization_config_requires_held_out_test_segment():
    with pytest.raises(ValidationError) as exc_info:
        _optimization_config(train_split_pct=1.0)

    assert exc_info.value.errors()[0]["loc"] == ("train_split_pct",)
    assert exc_info.value.errors()[0]["type"] == "less_than_equal"


@pytest.mark.parametrize("train_split_pct", [0.1, 0.7])
def test_optimization_config_accepts_current_train_test_splits(train_split_pct: float):
    assert _optimization_config(train_split_pct=train_split_pct).train_split_pct == train_split_pct


def test_optimization_config_enforces_inclusive_train_split_upper_bound():
    assert _optimization_config(train_split_pct=0.95).train_split_pct == pytest.approx(0.95)

    with pytest.raises(ValidationError) as exc_info:
        _optimization_config(train_split_pct=0.96)

    assert exc_info.value.errors()[0]["loc"] == ("train_split_pct",)


def test_split_backtest_period_returns_positive_non_overlapping_segments():
    split = optimizer_module._split_backtest_period(
        "2024-01-01",
        "2024-01-10",
        0.6,
        validation_split_pct=0.2,
        test_split_pct=0.2,
    )

    train_start = datetime.fromisoformat(split.train["start"])
    train_end = datetime.fromisoformat(split.train["end"])
    validation_start = datetime.fromisoformat(split.validation["start"])
    validation_end = datetime.fromisoformat(split.validation["end"])
    test_start = datetime.fromisoformat(split.test["start"])
    test_end = datetime.fromisoformat(split.test["end"])

    assert train_start < train_end < validation_start < validation_end < test_start < test_end


def test_split_backtest_period_derives_equal_validation_and_test_shares():
    split = optimizer_module._split_backtest_period("2024-01-01", "2024-01-10", 0.7)

    validation = datetime.fromisoformat(split.validation["end"]) - datetime.fromisoformat(
        split.validation["start"]
    )
    test = datetime.fromisoformat(split.test["end"]) - datetime.fromisoformat(
        split.test["start"]
    )
    assert validation == test


def test_split_backtest_period_rejects_range_too_short_for_all_segments():
    with pytest.raises(ValueError, match="train segment would be empty"):
        optimizer_module._split_backtest_period(
            "2024-01-01T00:00:00+00:00",
            "2024-01-01T00:00:00.000001+00:00",
            0.7,
        )


def _write_base_backtest(
    backtests_dir: Path,
    *,
    symbols: list[str] | None = None,
    data_dir: Path | None = None,
    session: dict[str, str] | None = None,
) -> None:
    data = {
        "symbols": symbols or ["AAPL"],
        "timeframes": ["1d"],
        "source": "test",
    }
    if data_dir is not None:
        data["data_dir"] = str(data_dir)
    if session is not None:
        data["session"] = session
    result = BacktestResult(
        meta=BacktestMeta(
            id="base-demo",
            created_at="2026-03-11T09:00:00+00:00",
            engine="native",
            strategies=["example_sma"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-10",
            initial_capital=100000.0,
            risk_per_trade_pct=0.01,
            data=data,
            parameters={"fixed": 3},
        ),
        trades=[],
        equity_curve=[],
    )
    result.save(backtests_dir / "base-demo.trades.json")


def _write_ohlcv_bars(
    data_dir: Path, symbol: str, timestamps: list[str], *, manifest: bool = True
) -> None:
    """Fixture bars in both layouts.

    ``manifest=True`` writes through ``ohlcv_store.write_frame`` for the
    migrated runner readers and also drops the legacy
    ``ohlcv/<source>/<asset_class>/<symbol>/<tf>.parquet`` file that the
    phase-2 ``auto_download`` coverage gates still scan. ``manifest=False``
    writes only the legacy file — for cases whose timestamps violate the
    store's write contract but that exercise ``auto_download`` directly.
    """
    from shared import ohlcv_store

    frame = pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": [100.0] * len(timestamps),
            "high": [101.0] * len(timestamps),
            "low": [99.0] * len(timestamps),
            "close": [100.5] * len(timestamps),
            "volume": [1000.0] * len(timestamps),
        }
    )
    if manifest:
        ohlcv_store.write_frame(
            data_dir, "test", symbol, "1d", frame, asset_class="equities"
        )
    else:
        # Manifest-declared but written directly so malformed timestamps reach
        # the reader: list_datasets only sees manifest entries, and the legacy
        # shallow path is no longer scanned by auto_download.
        from shared import ohlcv_store as _store

        path = _store.data_path(data_dir, "test", symbol, "1d")
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
        manifest = _store.read_manifest(data_dir, "test")
        meta = manifest.get(symbol, {})
        meta.setdefault("files", {})[path.name] = {"rows": len(frame), "first": "", "last": ""}
        meta["asset_class"] = "equities"
        meta.setdefault("source_symbol", symbol)
        manifest[symbol] = meta
        _store.write_manifest(data_dir, "test", manifest)
    return


def test_has_ohlcv_bars_in_range_uses_exact_valid_utc_timestamps(tmp_path: Path):
    _write_ohlcv_bars(
        tmp_path,
        "AAPL",
        ["invalid", "2024-01-02T00:00:00+00:00", "2024-01-09T00:00:00+00:00"],
        manifest=False,
    )

    assert has_ohlcv_bars_in_range(
        symbol="aapl",
        timeframe="1d",
        start="2024-01-01T00:00:00+00:00",
        end="2024-01-05T00:00:00+00:00",
        data_dir=tmp_path,
    )
    assert has_ohlcv_bars_in_range(
        symbol="AAPL",
        timeframe="1d",
        start="2024-01-08T00:00:00+00:00",
        end="2024-01-10T00:00:00+00:00",
        data_dir=tmp_path,
    )
    assert not has_ohlcv_bars_in_range(
        symbol="AAPL",
        timeframe="1d",
        start="2024-01-03T00:00:00+00:00",
        end="2024-01-08T00:00:00+00:00",
        data_dir=tmp_path,
    )


def test_has_ohlcv_bars_in_range_does_not_treat_glob_metacharacters_as_wildcards(
    tmp_path: Path,
):
    _write_ohlcv_bars(
        tmp_path,
        "AAPL",
        ["2024-01-02T00:00:00+00:00"],
    )

    assert not has_ohlcv_bars_in_range(
        symbol="AA*L",
        timeframe="1d",
        start="2024-01-01T00:00:00+00:00",
        end="2024-01-05T00:00:00+00:00",
        data_dir=tmp_path,
    )


def _forbid_call(message: str, exc_type: type[Exception] = AssertionError):
    """Return a callable that raises if the patched function is invoked."""

    def _forbidden(*args, **kwargs):
        raise exc_type(message)

    return _forbidden


def _allow_bar_coverage_preflight(monkeypatch) -> None:
    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: [])
    monkeypatch.setattr(optimizer_module, "has_sufficient_segment_coverage", lambda **kwargs: True)


def _write_risk_parity_base_backtest(backtests_dir: Path, *, data_dir: Path | None = None) -> None:
    trades: list[Trade] = []
    for index, symbol in enumerate(["SPY", "TLT", "GLD"], start=1):
        for day in range(1, 6):
            pnl = float((6 - day) * (10 if symbol != "GLD" else 3))
            trades.append(
                Trade(
                    id=len(trades) + 1,
                    symbol=symbol,
                    direction="LONG",
                    entry_time=f"2024-01-0{day}T00:00:00+00:00",
                    entry_price=100.0 + index,
                    quantity=1.0,
                    exits=[
                        TradeExit(
                            time=f"2024-01-0{day}T01:00:00+00:00",
                            price=101.0,
                            quantity=1.0,
                            pnl=pnl,
                        )
                    ],
                    pnl=pnl,
                )
            )
    result = BacktestResult(
        meta=BacktestMeta(
            id="rp-base",
            created_at="2026-03-11T09:00:00+00:00",
            engine="native",
            strategies=["risk_parity"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-10",
            initial_capital=100000.0,
            risk_per_trade_pct=0.01,
            data={
                "symbols": ["SPY", "TLT", "GLD"],
                "timeframes": ["1d"],
                "source": "test",
                **({"data_dir": str(data_dir)} if data_dir is not None else {}),
            },
            parameters={"rebalance_period": 21},
        ),
        trades=trades,
        equity_curve=[],
    )
    result.save(backtests_dir / "rp-base.trades.json")


def _trial_result(config, *, metric: float, trade_count: int) -> BacktestResult:
    trades = []
    if trade_count > 0:
        trades = [
            Trade(
                id=1,
                symbol=config.symbols[0],
                direction="LONG",
                entry_time=config.start_date,
                entry_price=100.0,
                quantity=1.0,
                exits=[
                    TradeExit(
                        time=config.end_date,
                        price=100.0 + metric,
                        quantity=1.0,
                        pnl=round(metric * 1000, 2),
                    )
                ],
                pnl=round(metric * 1000, 2),
            )
        ]

    stats = {
        "sharpe_ratio": metric,
        "sortino_ratio": round(metric * 0.9, 4),
        "calmar_ratio": round(metric * 0.5, 4),
        "total_pnl": round(metric * 1000, 2),
        "cagr": round(metric * 0.1, 6),
        "win_rate": 1.0 if trade_count > 0 else 0.0,
        "profit_factor": 2.0 if trade_count > 0 else 0.0,
        "psr": 0.7 if trade_count > 0 else None,
        "p_value": 0.05,
        "total_return": round(metric * 0.05, 6),
        "max_drawdown_pct": -0.1 if trade_count > 0 else 0.0,
    }
    # #133: the OOS holdout needs >=20 distinct DAILY observations before its
    # statistics are trusted; the mock curve carries 25 daily points.
    equity_curve = [
        EquityPoint(
            time=f"2024-02-{day:02d}T00:00:00+00:00",
            equity=100_000.0 + day,
        )
        for day in range(1, 26)
    ]
    return BacktestResult(
        meta=BacktestMeta(
            id="trial-demo",
            created_at="2026-03-11T09:00:00+00:00",
            engine="native",
            strategies=[config.strategy_name],
            backtest_start=config.start_date,
            backtest_end=config.end_date,
            initial_capital=config.initial_capital,
            data={"symbols": config.symbols, "timeframes": [config.timeframe], "source": "test"},
            parameters=config.parameters,
        ),
        trades=trades,
        equity_curve=equity_curve,
        stats=stats,
    )


def test_run_optimization_rejects_empty_test_bar_segment_before_study(
    monkeypatch,
    tmp_path: Path,
):
    backtests_dir = tmp_path / "backtests"
    data_dir = tmp_path / "market-data"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_base_backtest(backtests_dir, data_dir=data_dir)
    # #86: dense TRAIN and VALIDATION coverage so their gates pass and the
    # TEST gate is the one that fails. #133: weekend-dated stamps are surplus
    # under the venue calendar, so validation's Jan-08 boundary bar must be a
    # real weekday stamp.
    _write_ohlcv_bars(
        data_dir,
        "AAPL",
        [f"2024-01-{d:02d}T00:00:00+00:00" for d in range(1, 9)],
    )

    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "example_sma.py",
            slug="example_sma",
        ),
    )
    ensure_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        optimizer_module,
        "ensure_backtest_data",
        lambda **kwargs: ensure_calls.append(kwargs),
    )
    study_calls: list[dict[str, object]] = []

    def forbidden_create_study(**kwargs):
        study_calls.append(kwargs)
        raise AssertionError("Optuna study started before exact bar coverage validation")

    monkeypatch.setattr(optimizer_module.optuna, "create_study", forbidden_create_study)
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        _forbid_call("Backtest started before exact bar coverage validation"),
    )

    # 60/20/20 puts train on 01-01..01-04, validation on 01-06..01-07 and the
    # empty test holdout on 01-09..01-10.
    config = _optimization_config(train_split_pct=0.6)
    with pytest.raises(ValueError, match=r"test.*AAPL 1d"):
        optimizer_module.run_optimization(config)

    assert study_calls == []
    assert len(ensure_calls) == 1
    assert ensure_calls[0]["symbols"] == ["AAPL"]
    assert ensure_calls[0]["start"] == "2024-01-01"
    assert ensure_calls[0]["end"] == "2024-01-10"


def test_run_optimization_rejects_empty_train_bar_segment_before_study(
    monkeypatch,
    tmp_path: Path,
):
    backtests_dir = tmp_path / "backtests"
    data_dir = tmp_path / "market-data"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_base_backtest(backtests_dir, data_dir=data_dir)
    _write_ohlcv_bars(data_dir, "AAPL", ["2024-01-09T00:00:00+00:00"])

    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "example_sma.py",
            slug="example_sma",
        ),
    )
    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: [])
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        _forbid_call("Optuna study started before train coverage validation"),
    )

    config = _optimization_config(train_split_pct=0.7)
    with pytest.raises(ValueError, match=r"train.*AAPL 1d"):
        optimizer_module.run_optimization(config)


def test_run_optimization_checks_every_candidate_universe_symbol_before_study(
    monkeypatch,
    tmp_path: Path,
):
    backtests_dir = tmp_path / "backtests"
    data_dir = tmp_path / "market-data"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_base_backtest(backtests_dir, data_dir=data_dir)
    # #86: AAPL dense across the full window (passes every gate);
    # MSFT dense in train and validation only (01-01..01-07) so the TEST gate
    # names MSFT.
    _write_ohlcv_bars(
        data_dir,
        "AAPL",
        [f"2024-01-{d:02d}T00:00:00+00:00" for d in range(1, 11)],
    )
    _write_ohlcv_bars(
        data_dir, "MSFT", [f"2024-01-{d:02d}T00:00:00+00:00" for d in range(1, 9)]
    )

    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "example_sma.py",
            slug="example_sma",
        ),
    )
    ensure_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        optimizer_module,
        "ensure_backtest_data",
        lambda **kwargs: ensure_calls.append(kwargs),
    )
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        _forbid_call("Optuna study started before candidate coverage validation"),
    )

    config = optimizer_module.OptimizationConfig(
        base_backtest_id="base-demo",
        target_metric="sharpe",
        n_trials=1,
        train_split_pct=0.6,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
        symbol_universes=[["AAPL", "MSFT"]],
    )
    with pytest.raises(ValueError, match=r"test.*MSFT 1d"):
        optimizer_module.run_optimization(config)

    assert len(ensure_calls) == 1
    assert ensure_calls[0]["symbols"] == ["AAPL", "MSFT"]


def test_run_optimization_saves_best_params_and_oos_stats(monkeypatch, tmp_path: Path):
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2, 3, 4], pass_through_stats=True)

    calls = []

    def fake_run_backtest(config, strategy_path):
        calls.append(
            (
                config.start_date,
                config.end_date,
                dict(config.parameters),
                Path(strategy_path),
            )
        )
        window = int(config.parameters["window"])
        is_train = config.start_date.startswith("2024-01-01T00:00:00")
        train_metrics = {1: 0.0, 2: 1.0, 3: 2.5, 4: 1.8}
        test_metrics = {1: 0.0, 2: 0.5, 3: 1.7, 4: 1.2}
        metric = train_metrics[window] if is_train else test_metrics[window]
        trade_count = 0 if window == 1 else 1
        return _trial_result(config, metric=metric, trade_count=trade_count)

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    progress_updates: list[tuple[float, str]] = []
    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="sharpe",
            n_trials=4,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 4, "step": 1}},
        ),
        progress_callback=lambda percent, message: progress_updates.append((percent, message)),
    )

    assert payload["engine"] == "native"
    assert payload["best_params"] == {"window": 3}
    assert payload["effective_best_parameters"] == {"fixed": 3, "window": 3}
    assert payload["train_stats"]["sharpe_ratio"] == 2.5
    assert payload["test_stats"]["sharpe_ratio"] == 1.7
    assert payload["best_metric_key"] == "sharpe_ratio"
    assert payload["best_raw_value"] == 2.5
    assert payload["oos_comparison"] == {
        "metric_key": "sharpe_ratio",
        "in_sample_value": 2.5,
        "compatible": True,
    }
    assert payload["oos_status"] == "available"
    assert len(payload["top_trials"]) == 4
    assert payload["top_trials"][0]["params"] == {"window": 3}
    assert any(trial["penalty_applied"] for trial in payload["top_trials"])
    # 4 train runs + 4 validation runs + 1 test run for the top-set winner
    # (10% of 4 trials rounds up to one).
    assert len(calls) == 9
    assert progress_updates[0] == (0.0, "Starting Optuna optimization.")
    assert any("✅ Trial" in message for _, message in progress_updates)
    assert progress_updates[-1][0] == 100.0
    assert progress_updates[-1][1].startswith("Optimization finished:")

    saved_files = list((tmp_path / "optimizations").glob("opt_base-demo_*.json"))
    assert len(saved_files) == 1
    saved_payload = json.loads(saved_files[0].read_text(encoding="utf-8"))
    assert saved_payload["best_params"] == {"window": 3}
    assert saved_payload["test_stats"]["sharpe_ratio"] == 1.7


def test_progress_counts_trials_without_copying_the_study(monkeypatch, tmp_path: Path):
    """``study.trials`` deep-copies every earlier trial: once per trial is quadratic."""
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2, 3, 4], pass_through_stats=True)
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        lambda config, strategy_path: _trial_result(config, metric=1.0, trade_count=1),
    )
    copies: list[int] = []
    real_get_trials = optuna.study.Study._get_trials

    def get_trials(self, deepcopy=True, *args, **kwargs):
        copies.append(1) if deepcopy else None
        return real_get_trials(self, deepcopy, *args, **kwargs)

    monkeypatch.setattr(optuna.study.Study, "_get_trials", get_trials)
    seen: list[tuple[str, int]] = []
    optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="sharpe",
            n_trials=4,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 4, "step": 1}},
        ),
        progress_callback=lambda percent, message: seen.append((message, len(copies))),
    )

    trials = [(message, count) for message, count in seen if "✅ Trial" in message]
    assert [message.split(" (")[0] for message, _ in trials] == [
        f"✅ Trial {number}/4" for number in (1, 2, 3, 4)
    ]
    assert [count for _, count in trials] == [0, 0, 0, 0]


def test_run_optimization_persists_raw_metric_for_risk_adjusted_objective(
    monkeypatch, tmp_path: Path
):
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[2], pass_through_stats=True)

    def fake_run_backtest(config, strategy_path):
        metric = 2.0 if config.start_date.startswith("2024-01-01T00:00:00") else 1.0
        return _trial_result(config, metric=metric, trade_count=1)

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)
    monkeypatch.setattr(
        optimizer_module,
        "compute_stats_for_result",
        lambda result: {**result.stats, "total_trades": len(result.trades)},
    )

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="total_pnl",
            n_trials=1,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
            risk_adjust_objective=True,
            min_trades_for_full_credit=30,
            drawdown_penalty_weight=1.0,
        )
    )

    assert payload["best_value"] == pytest.approx(60.0)
    assert payload["best_raw_value"] == pytest.approx(2000.0)
    assert payload["best_value_is_risk_adjusted"] is True
    assert payload["oos_comparison"] == {
        "metric_key": "total_pnl",
        "in_sample_value": pytest.approx(2000.0),
        "compatible": True,
    }
    assert payload["top_trials"][0]["raw_metric_value"] == pytest.approx(2000.0)


def test_run_optimization_rejects_legacy_base_before_study(monkeypatch, tmp_path: Path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = BacktestResult(
        meta=BacktestMeta(
            id="legacy-demo",
            created_at="2024-01-01T00:00:00+00:00",
            engine="native",
            strategies=["example_sma"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-10",
            initial_capital=100_000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        ),
        trades=[],
    )
    result.save(backtests_dir / "legacy-demo.trades.json")
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        _forbid_call("study must not be created for a legacy artifact"),
    )

    with pytest.raises(ValueError, match=r"legacy artifact.*risk_per_trade_pct"):
        optimizer_module.run_optimization(
            optimizer_module.OptimizationConfig(
                base_backtest_id="legacy-demo",
                target_metric="sharpe",
                n_trials=1,
                parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
            )
        )


def test_run_optimization_propagates_explicit_base_risk_to_real_config(
    monkeypatch, tmp_path: Path
):
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[2], pass_through_stats=True)
    propagated: list[float | None] = []

    def fake_run_backtest(config, strategy_path):
        propagated.append(config.risk_per_trade_pct)
        return _trial_result(config, metric=1.0, trade_count=1)

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="sharpe",
            n_trials=1,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
        )
    )

    assert propagated and all(value == pytest.approx(0.01) for value in propagated)


def test_run_optimization_passes_explicit_session_to_coverage_gate(
    monkeypatch, tmp_path: Path
):
    session = {"start": "14:30", "end": "19:30"}
    _patch_optimizer_env(
        monkeypatch,
        tmp_path,
        grid_choices=[2],
        pass_through_stats=True,
        session=session,
    )
    coverage_calls: list[dict[str, object]] = []

    def fake_coverage(**kwargs):
        coverage_calls.append(kwargs)
        return True

    monkeypatch.setattr(optimizer_module, "has_sufficient_segment_coverage", fake_coverage)
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        lambda config, strategy_path: _trial_result(config, metric=1.0, trade_count=1),
    )

    optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="sharpe",
            n_trials=1,
            parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
        )
    )

    assert coverage_calls
    assert all(call["session"] == session for call in coverage_calls)


def test_run_optimization_propagates_backtest_errors(monkeypatch, tmp_path: Path):
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[2])
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        _forbid_call("strategy blew up", RuntimeError),
    )

    config = optimizer_module.OptimizationConfig(
        base_backtest_id="base-demo",
        target_metric="sharpe",
        n_trials=1,
        train_split_pct=0.7,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2, "step": 1}},
    )
    with pytest.raises(RuntimeError) as exc_info:
        optimizer_module.run_optimization(config)
    assert "No optimization trial completed successfully" in str(exc_info.value)
    assert "strategy blew up" in str(exc_info.value.__cause__)


def test_run_risk_parity_covariance_optimization_saves_weights(monkeypatch, tmp_path: Path):
    backtests_dir = tmp_path / "backtests"
    optimizations_dir = tmp_path / "optimizations"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_risk_parity_base_backtest(backtests_dir, data_dir=backtests_dir)

    # Cleanup 16-D1 (F30): covariance returns come from market data first.
    # Seed tradable bars for the universe so the market-data path succeeds
    # without network access.
    for symbol in ("SPY", "TLT", "GLD"):
        _write_ohlcv_bars(
            backtests_dir,
            symbol,
            [f"2024-01-{day:02d}T00:00:00+00:00" for day in range(1, 11)],
        )
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", optimizations_dir)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "risk_parity.py",
            slug="risk_parity",
        ),
    )
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        lambda config, strategy_path: _trial_result(config, metric=1.25, trade_count=1),
    )
    monkeypatch.setattr(
        optimizer_module,
        "compute_stats_for_result",
        lambda result: dict(result.stats),
    )

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="rp-base",
            target_metric="sharpe",
            n_trials=5,
            train_split_pct=0.7,
            optimization_mode="risk_parity_covariance",
            symbol_universes=[["SPY", "TLT"], ["SPY", "GLD"], ["SPY", "TLT", "GLD"]],
        )
    )

    assert payload["engine"] == "native"
    assert payload["optimization_mode"] == "risk_parity_covariance"
    assert payload["target_metric"] == "risk_parity_score"
    assert payload["oos_status"] == "available"
    assert set(payload["best_symbols"]) <= {"SPY", "TLT", "GLD"}
    assert payload["effective_best_parameters"]["risk_parity_weights"]
    weights = payload["effective_best_parameters"]["risk_parity_weights"].values()
    assert sum(weights) == pytest.approx(1.0)
    assert payload["risk_parity"]["evaluated_universes"]
    # #129 H8: market-data frames carry timestamps, so Sharpe is daily-annualised.
    assert payload["train_stats"]["risk_parity_score_basis"] == "sharpe_and_structure"
    assert payload["train_stats"]["risk_parity_sharpe"] is not None
    saved_files = list(optimizations_dir.glob("rp_cov_rp-base_*.json"))
    assert len(saved_files) == 1
    saved_payload = json.loads(saved_files[0].read_text(encoding="utf-8"))
    assert saved_payload["engine"] == "native"


def test_asset_returns_frame_uses_the_dataset_the_engines_would_load(
    monkeypatch, tmp_path: Path
):
    """Risk-parity covariance inputs must come from the dataset
    ``find_dataset`` picks, not the alphabetically-first source.

    Both symbols are stored under ``alpaca`` (sorts first by path) and
    ``dukascopy`` (what ``selection_rank`` — and the engines — pick). The
    pre-fix code built returns from the alpaca bars, so a multi-source
    symbol's covariance inputs disagreed with the bars the engine traded.
    This test fails on the pre-fix code (``min(entries, key=path)``).
    """
    from tests.helpers import write_two_source_dataset

    data_dir = tmp_path / "data"
    windows = {"alpaca": ("2024-01-01", 3), "dukascopy": ("2024-01-01", 3)}
    write_two_source_dataset(
        data_dir, "SPY", windows,
        {"alpaca": [1.0, 2.0, 3.0], "dukascopy": [10.0, 20.0, 25.0]},
    )
    write_two_source_dataset(
        data_dir, "TLT", windows,
        {"alpaca": [1.0, 2.0, 3.0], "dukascopy": [10.0, 15.0, 25.0]},
    )

    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: None)

    returns = optimizer_module._asset_returns_frame_from_market_data(
        symbols=["SPY", "TLT"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-31",
        data_dir=str(data_dir),
    )

    # dukascopy closes 10,20,25 -> returns 1.0 then 0.25; alpaca (1,2,3)
    # would give 1.0 then 0.5.
    assert list(returns.index) == [
        pd.Timestamp("2024-01-02", tz="UTC"),
        pd.Timestamp("2024-01-03", tz="UTC"),
    ]
    assert returns["SPY"].tolist() == pytest.approx([1.0, 0.25])
    assert returns["TLT"].tolist() == pytest.approx([0.5, 2.0 / 3.0])


def test_asset_returns_frame_skips_a_symbol_without_stored_data(
    monkeypatch, tmp_path: Path
):
    """A missing symbol is skipped, not crashed on: the returns frame covers
    the symbols that do have data (a one-symbol frame is empty, so this uses
    two present symbols plus one absent)."""
    from tests.helpers import write_two_source_dataset

    data_dir = tmp_path / "data"
    windows = {"alpaca": ("2024-01-01", 3), "dukascopy": ("2024-01-01", 3)}
    for symbol, dukascopy_closes in (
        ("SPY", [10.0, 20.0, 25.0]),
        ("TLT", [10.0, 15.0, 25.0]),
    ):
        write_two_source_dataset(
            data_dir, symbol, windows,
            {"alpaca": [1.0, 2.0, 3.0], "dukascopy": dukascopy_closes},
        )

    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: None)

    returns = optimizer_module._asset_returns_frame_from_market_data(
        symbols=["SPY", "TLT", "NOSTORE"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-31",
        data_dir=str(data_dir),
    )

    assert list(returns.columns) == ["SPY", "TLT"]


def test_asset_returns_frame_keeps_the_end_bound_bar(tmp_path: Path, monkeypatch):
    """The end bound is inclusive: a bar stored exactly on ``end`` belongs to
    the window (an exclusive bound silently drops the last bar from
    covariance inputs)."""
    from tests.helpers import write_two_source_dataset

    data_dir = tmp_path / "data"
    windows = {"alpaca": ("2024-01-01", 3), "dukascopy": ("2024-01-01", 3)}
    for symbol, closes in (("SPY", [10.0, 20.0, 25.0]), ("TLT", [10.0, 15.0, 25.0])):
        write_two_source_dataset(
            data_dir, symbol, windows,
            {"alpaca": [1.0, 2.0, 3.0], "dukascopy": closes},
        )

    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: None)

    returns = optimizer_module._asset_returns_frame_from_market_data(
        symbols=["SPY", "TLT"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-01-03",
        data_dir=str(data_dir),
    )

    # Three bars, first dropped by pct_change: the 01-03 bar must survive.
    assert returns.index[-1] == pd.Timestamp("2024-01-03", tz="UTC")


def test_no_trade_trials_lose_against_honest_negative_trials(monkeypatch, tmp_path: Path):
    """A no-trade trial must not return penalty 0.0 and beat honest negatives."""
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2], pass_through_stats=True)

    def fake_run_backtest(config, strategy_path):
        window = int(config.parameters["window"])
        # window=1 -> no trades (honest metric would be very negative)
        # window=2 -> trades with a small but real loss
        if window == 1:
            return _trial_result(config, metric=-50.0, trade_count=0)
        return _trial_result(config, metric=-0.5, trade_count=1)

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="sharpe",
            n_trials=2,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 2, "step": 1}},
        ),
    )

    assert payload["best_params"] == {"window": 2}
    assert payload["best_value"] == -0.5
    penalties = {
        trial["params"]["window"]: trial["penalty_applied"]
        for trial in payload["top_trials"]
    }
    assert penalties == {1: True, 2: False}
    no_trade_trial = next(t for t in payload["top_trials"] if t["params"]["window"] == 1)
    assert no_trade_trial["value"] is None or no_trade_trial["value"] < -0.5


def test_undefined_target_metric_trial_never_wins_the_study(monkeypatch, tmp_path: Path):
    """#132: a ruined trial publishes sharpe_ratio=None; it is unrankable, not 0.0.

    0.0 would beat the honest losing trial (-0.5), so the ruined parameter set
    would be selected as "best".
    """
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2], pass_through_stats=True)
    studies = []
    create_study = optimizer_module.optuna.create_study

    def capturing_create_study(*args, **kwargs):
        study = create_study(*args, **kwargs)
        studies.append(study)
        return study

    monkeypatch.setattr(optimizer_module.optuna, "create_study", capturing_create_study)

    def fake_run_backtest(config, strategy_path):
        window = int(config.parameters["window"])
        result = _trial_result(config, metric=-0.5, trade_count=1)
        if window == 1:
            result.stats["sharpe_ratio"] = None
            result.stats["ruined"] = True
            result.stats["undefined_metrics"] = ["sharpe_ratio"]
        return result

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="sharpe",
            n_trials=2,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 2, "step": 1}},
        ),
    )

    assert payload["best_params"] == {"window": 2}
    assert payload["best_value"] == -0.5
    penalties = {
        trial["params"]["window"]: trial["penalty_applied"]
        for trial in payload["top_trials"]
    }
    assert penalties == {1: True, 2: False}
    recorded = {t.params["window"]: t.user_attrs["metric_value"] for t in studies[0].trials}
    assert recorded[1] == optimizer_module._no_trade_penalty_value([-0.5], direction="maximize")
    assert recorded[1] != 0.0


def test_zero_target_metric_trial_is_rankable(monkeypatch, tmp_path: Path):
    """A measured 0.0 is a metric value, not an undefined one: it can win."""
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2], pass_through_stats=True)

    def fake_run_backtest(config, strategy_path):
        window = int(config.parameters["window"])
        return _trial_result(config, metric=0.0 if window == 1 else -0.5, trade_count=1)

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="sharpe",
            n_trials=2,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 2, "step": 1}},
        ),
    )

    assert payload["best_params"] == {"window": 1}
    assert payload["best_value"] == 0.0
    assert {t["params"]["window"]: t["penalty_applied"] for t in payload["top_trials"]} == {
        1: False,
        2: False,
    }


def test_ruined_cagr_target_trial_never_wins_the_study(monkeypatch, tmp_path: Path):
    """#132: a ruined trial's CAGR is undefined (None), so it cannot beat an honest loser."""
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2], pass_through_stats=True)

    def fake_run_backtest(config, strategy_path):
        window = int(config.parameters["window"])
        result = _trial_result(config, metric=-0.5, trade_count=1)
        result.stats["cagr"] = None if window == 1 else -0.5
        result.stats["ruined"] = window == 1
        return result

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="cagr",
            n_trials=2,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 2, "step": 1}},
        ),
    )

    assert payload["best_params"] == {"window": 2}
    assert {t["params"]["window"]: t["penalty_applied"] for t in payload["top_trials"]} == {
        1: True,
        2: False,
    }


def test_degenerate_curve_total_return_target_never_wins_the_study(monkeypatch, tmp_path: Path):
    """A published 0.0 that `undefined_metrics` names is unrankable, not a score."""
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2], pass_through_stats=True)

    def fake_run_backtest(config, strategy_path):
        window = int(config.parameters["window"])
        result = _trial_result(config, metric=-0.5, trade_count=1)
        if window == 1:
            result.stats["total_return"] = 0.0
            result.stats["undefined_metrics"] = ["total_return"]
        return result

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="total_return",
            n_trials=2,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 2, "step": 1}},
        ),
    )

    assert payload["best_params"] == {"window": 2}
    assert {t["params"]["window"]: t["penalty_applied"] for t in payload["top_trials"]} == {
        1: True,
        2: False,
    }


def test_ruined_negative_equity_trial_with_raw_target_is_penalised_not_failed(
    monkeypatch, tmp_path: Path
):
    """A ruined run can report max_drawdown_pct beyond 1.0; it must not crash the trial."""
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[1, 2], pass_through_stats=True)

    def fake_run_backtest(config, strategy_path):
        window = int(config.parameters["window"])
        result = _trial_result(config, metric=-0.5, trade_count=1)
        if window == 1:
            result.stats["ruined"] = True
            result.stats["win_rate"] = 0.9
            result.stats["max_drawdown_pct"] = -1.5
        return result

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="base-demo",
            target_metric="win_rate",
            n_trials=2,
            train_split_pct=0.7,
            parameter_ranges={"window": {"type": "int", "min": 1, "max": 2, "step": 1}},
        ),
    )

    assert payload["best_params"] == {"window": 2}
    assert {t["params"]["window"]: t["penalty_applied"] for t in payload["top_trials"]} == {
        1: True,
        2: False,
    }


def _patch_grid_sampler(monkeypatch, choices: list[int]) -> None:
    """Pin optuna.create_study to a deterministic GridSampler over choices."""
    original_create_study = optuna.create_study
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        lambda direction="maximize": original_create_study(
            direction=direction,
            sampler=optuna.samplers.GridSampler({"window": choices}),
        ),
    )


def _patch_optimizer_env(
    monkeypatch,
    tmp_path: Path,
    *,
    grid_choices: list[int],
    pass_through_stats: bool = False,
    session: dict[str, str] | None = None,
) -> None:
    """Shared optimizer test environment: base backtest on disk, redirected
    output dirs, bar-coverage preflight allowed, strategy entry resolved to
    the tmp strategy, and a deterministic GridSampler."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_base_backtest(backtests_dir, session=session)
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")
    _allow_bar_coverage_preflight(monkeypatch)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "example_sma.py",
            slug="example_sma",
        ),
    )
    if pass_through_stats:
        monkeypatch.setattr(
            optimizer_module,
            "compute_stats_for_result",
            lambda result: dict(result.stats),
        )
    _patch_grid_sampler(monkeypatch, grid_choices)


def test_metric_reaching_no_trade_penalty_floor_fails_loudly(monkeypatch, tmp_path: Path):
    """Pre-mortem hardening: the floor only steers correctly while honest metric
    values rank above it; a metric that reaches it must raise instead of
    silently inverting the no-trade steering."""
    _patch_optimizer_env(monkeypatch, tmp_path, grid_choices=[2], pass_through_stats=True)
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        lambda config, strategy_path: _trial_result(
            config, metric=optimizer_module.NO_TRADE_PENALTY - 1.0, trade_count=1
        ),
    )

    config = optimizer_module.OptimizationConfig(
        base_backtest_id="base-demo",
        target_metric="sharpe",
        n_trials=1,
        train_split_pct=0.7,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2, "step": 1}},
    )
    with pytest.raises(
        RuntimeError, match="No optimization trial completed successfully"
    ) as exc_info:
        optimizer_module.run_optimization(config)
    # The floor violation is preserved as the trial's failure reason through
    # the all-failed guard, instead of silently steering the study.
    assert "at or below the no-trade penalty floor" in str(exc_info.value)


def test_all_trials_failing_raises_informative_error(monkeypatch, tmp_path: Path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_base_backtest(backtests_dir)

    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")
    _allow_bar_coverage_preflight(monkeypatch)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "example_sma.py",
            slug="example_sma",
        ),
    )
    original_create_study = optuna.create_study
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        lambda direction="maximize": original_create_study(
            direction=direction,
            sampler=optuna.samplers.GridSampler({"window": [2]}),
        ),
    )
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        _forbid_call("strategy blew up", RuntimeError),
    )

    config = optimizer_module.OptimizationConfig(
        base_backtest_id="base-demo",
        target_metric="sharpe",
        n_trials=1,
        train_split_pct=0.7,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2, "step": 1}},
    )
    with pytest.raises(RuntimeError, match="No optimization trial completed successfully"):
        optimizer_module.run_optimization(config)


class TestRiskAdjustedObjective:
    """C3: raw targets carry mandatory trade-count/drawdown haircuts."""

    def test_lucky_sparse_run_loses_to_robust_run(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        lucky, _ = _risk_adjusted_metric_value(
            5000.0,
            {"total_trades": 3, "max_drawdown_pct": -0.40},
            metric_key="total_pnl",
            direction="maximize",
        )
        robust, _ = _risk_adjusted_metric_value(
            3000.0,
            {"total_trades": 120, "max_drawdown_pct": -0.05},
            metric_key="total_pnl",
            direction="maximize",
        )
        assert robust > lucky

    def test_sparsity_credit_is_clamped_to_unit_interval(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        _value, terms = _risk_adjusted_metric_value(
            100.0,
            {"total_trades": -10, "max_drawdown_pct": 0.0},
            metric_key="total_pnl",
            direction="maximize",
        )
        assert terms["sparsity_factor"] == 0.0

        _value, terms = _risk_adjusted_metric_value(
            100.0,
            {"total_trades": 300, "max_drawdown_pct": 0.0},
            metric_key="total_pnl",
            direction="maximize",
        )
        assert terms["sparsity_factor"] == 1.0

    def test_full_credit_leaves_value_untouched(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        value, terms = _risk_adjusted_metric_value(
            100.0,
            {"total_trades": 30, "max_drawdown_pct": 0.0},
            metric_key="win_rate",
            direction="maximize",
        )
        assert value == 100.0
        assert terms == {"sparsity_factor": 1.0, "drawdown_factor": 1.0}

    def test_losing_value_passes_through_raw(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        # A multiplicative haircut would compress losers toward zero and let
        # them outrank small winners — losers keep their raw value.
        value, _ = _risk_adjusted_metric_value(
            -50.0,
            {"total_trades": 5, "max_drawdown_pct": -0.5},
            metric_key="total_pnl",
            direction="maximize",
        )
        assert value == -50.0

    def test_risk_adjusted_metrics_pass_through(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        for key in ("sharpe_ratio", "sortino_ratio", "calmar_ratio", "cagr"):
            value, _ = _risk_adjusted_metric_value(
                1.5,
                {"total_trades": 2, "max_drawdown_pct": -0.9},
                metric_key=key,
                direction="maximize",
            )
            assert value == 1.5

    def test_unmeasurable_drawdown_gets_worst_case_haircut(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        # #286: since #250 a run whose equity is unreadable stores
        # max_drawdown_pct=None (and names it in undefined_metrics). Reading it
        # with `or 0.0` gave such a run FULL drawdown credit; an unmeasurable
        # drawdown must instead take the worst-case haircut.
        for stats in (
            {"total_trades": 30, "max_drawdown_pct": None},
            {
                "total_trades": 30,
                "max_drawdown_pct": 0.0,
                "undefined_metrics": ["max_drawdown_pct"],
            },
            {"total_trades": 30, "max_drawdown_pct": float("nan")},
            {"total_trades": 30, "max_drawdown_pct": float("inf")},
        ):
            value, terms = _risk_adjusted_metric_value(
                100.0,
                stats,
                metric_key="total_pnl",
                direction="maximize",
            )
            assert terms["drawdown_factor"] == 0.0
            assert value == 0.0

    def test_unparseable_drawdown_is_unmeasurable(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        # #320: a value that does not parse is as unmeasurable as None.
        value, terms = _risk_adjusted_metric_value(
            100.0,
            {"total_trades": 30, "max_drawdown_pct": "abc"},
            metric_key="total_pnl",
            direction="maximize",
        )
        assert terms["drawdown_factor"] == 0.0
        assert value == 0.0

    def test_absent_drawdown_key_is_unmeasurable(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        # #320: "unmeasurable" is broader than corrupt artifacts - a stats
        # dict with no max_drawdown_pct key at all takes the same worst-case
        # haircut. (runner/stats.py itself never omits the key: a run whose
        # equity curve has fewer than two points publishes the 0.0 placeholder
        # and names the metric in `undefined_metrics` - covered above.)
        value, terms = _risk_adjusted_metric_value(
            100.0,
            {"total_trades": 30},
            metric_key="total_pnl",
            direction="maximize",
        )
        assert terms["drawdown_factor"] == 0.0
        assert value == 0.0

    def test_drawdown_unmeasurable_classifier(self) -> None:
        from runner.optimizer import _drawdown_unmeasurable

        assert _drawdown_unmeasurable({"max_drawdown_pct": -0.25}) is False
        assert _drawdown_unmeasurable({"max_drawdown_pct": "0.1"}) is False
        assert _drawdown_unmeasurable({"max_drawdown_pct": "abc"}) is True
        assert _drawdown_unmeasurable({"max_drawdown_pct": float("nan")}) is True
        assert _drawdown_unmeasurable({"max_drawdown_pct": None}) is True
        assert _drawdown_unmeasurable({}) is True
        assert (
            _drawdown_unmeasurable(
                {"max_drawdown_pct": 0.0, "undefined_metrics": ["max_drawdown_pct"]}
            )
            is True
        )
        # Percent-scale stays "measurable" so the scale guard still raises.
        assert _drawdown_unmeasurable({"max_drawdown_pct": -40.0}) is False

    def test_measured_drawdown_still_haircuts(self) -> None:
        from runner.optimizer import _risk_adjusted_metric_value

        value, terms = _risk_adjusted_metric_value(
            100.0,
            {"total_trades": 30, "max_drawdown_pct": -0.25},
            metric_key="total_pnl",
            direction="maximize",
        )
        assert terms["drawdown_factor"] == 0.75
        assert value == 75.0

    def test_percent_scaled_drawdown_fails_loud(self) -> None:
        import pytest

        from runner.optimizer import _risk_adjusted_metric_value

        # Pre-mortem T3: percent-scale drawdown must raise, not silently
        # zero the trial via the fraction clamp.
        with pytest.raises(ValueError, match="percent-scaled"):
            _risk_adjusted_metric_value(
                100.0,
                {"total_trades": 30, "max_drawdown_pct": -40.0},
                metric_key="total_pnl",
                direction="maximize",
            )

    def test_embargo_separates_train_and_validation(self) -> None:
        from datetime import datetime

        split = optimizer_module._split_backtest_period(
            "2024-01-01", "2024-01-10", 0.6, embargo_days=1
        )
        validation_start = datetime.fromisoformat(split.validation["start"])
        train_end = datetime.fromisoformat(split.train["end"])
        assert (validation_start - train_end).days >= 1

    def test_zero_embargo_keeps_adjacent_segments(self) -> None:
        split = optimizer_module._split_backtest_period(
            "2024-01-01", "2024-01-10", 0.6, embargo_days=0
        )
        assert split.train["end"] < split.validation["start"]
        assert split.validation["end"] < split.test["start"]


class TestGridHardening:
    """C3: validated fan-out width + stale-cell invalidation helpers."""

    def test_max_workers_validation(self) -> None:
        from runner.backtest_grid import _validate_max_workers

        assert _validate_max_workers(4) == 4
        assert _validate_max_workers(None) == 1
        with pytest.raises(ValueError, match=">= 1"):
            _validate_max_workers(0)
        with pytest.raises(ValueError, match="integer"):
            _validate_max_workers("many")
        assert _validate_max_workers(1000) == 64

    def test_stale_cell_mismatch_recomputes(self, tmp_path: Path) -> None:
        from runner.backtest_grid import (
            CellRequest,
            _existing_cell_matches_request,
        )
        from shared.models import BacktestMeta, BacktestResult

        meta = BacktestMeta(
            id="cell-1",
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["sma"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-10",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
            parameters={"fast": 2},
        )
        result = BacktestResult(meta=meta, trades=[], equity_curve=[])
        request = CellRequest(
            strategy="sma",
            symbol="AAPL",
            timeframe="1d",
            start="2024-01-01",
            end="2024-01-10",
            engine="native",
            capital=100000.0,
            risk_pct=0.01,
            params={"fast": 2},
            output_dir=tmp_path,
        )
        assert _existing_cell_matches_request(result, request, "2024-01-01", "2024-01-10") is True
        stale = CellRequest(
            strategy="sma",
            symbol="AAPL",
            timeframe="1d",
            start="2024-01-01",
            end="2024-01-10",
            engine="native",
            capital=100000.0,
            risk_pct=0.01,
            params={"fast": 3},
            output_dir=tmp_path,
        )
        assert _existing_cell_matches_request(result, stale, "2024-01-01", "2024-01-10") is False


class TestMatrixOverviewContracts:
    """C3: no cross-capital aggregation in the strategy overview."""

    def test_overview_has_no_sums_or_means(self) -> None:
        from runner.backtest_matrix import build_strategy_overview

        rows = [
            {
                "strategy": "s",
                "strategy_name": "s",
                "status": "ok",
                "symbol": "A",
                "timeframe": "1d",
                "run_id": "r1",
                "sharpe_ratio": 1.0,
                "net_profit_pct": 5.0,
                "total_trades": 10,
                "total_pnl": 100.0,
            },
            {
                "strategy": "s",
                "strategy_name": "s",
                "status": "ok",
                "symbol": "B",
                "timeframe": "1d",
                "run_id": "r2",
                "sharpe_ratio": 2.0,
                "net_profit_pct": 7.0,
                "total_trades": 20,
                "total_pnl": 200.0,
            },
        ]
        (entry,) = build_strategy_overview(rows)
        assert "total_pnl" not in entry
        assert "avg_sharpe" not in entry
        assert entry["best_sharpe"] == 2.0
        assert entry["total_trades"] == 30


def test_risk_parity_withholds_test_stats_below_oos_minimum(
    monkeypatch, tmp_path: Path
):
    """#133: with no overfitting verdict to carry the failure, the risk-parity
    path withholds OOS statistics instead of publishing them as evidence."""
    backtests_dir = tmp_path / "backtests"
    optimizations_dir = tmp_path / "optimizations"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_risk_parity_base_backtest(backtests_dir, data_dir=backtests_dir)
    for symbol in ("SPY", "TLT", "GLD"):
        _write_ohlcv_bars(
            backtests_dir,
            symbol,
            [f"2024-01-{day:02d}T00:00:00+00:00" for day in range(1, 11)],
        )
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", optimizations_dir)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "risk_parity.py",
            slug="risk_parity",
        ),
    )
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        lambda config, strategy_path: _trial_result(config, metric=1.25, trade_count=1),
    )
    monkeypatch.setattr(
        optimizer_module,
        "compute_stats_for_result",
        lambda result: dict(result.stats),
    )
    monkeypatch.setattr(
        optimizer_module, "daily_observation_count", lambda *args, **kwargs: 3
    )

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="rp-base",
            target_metric="sharpe",
            n_trials=5,
            train_split_pct=0.7,
            optimization_mode="risk_parity_covariance",
            symbol_universes=[["SPY", "TLT"], ["SPY", "GLD"], ["SPY", "TLT", "GLD"]],
        )
    )

    assert payload["oos_status"] == "insufficient_oos_bars"
    assert payload["oos_daily_observations"] == 3
    assert payload["min_oos_daily_observations"] == 20
    # Risk-adjusted ratios are withheld; factual fields remain for diagnostics.
    assert "sharpe_ratio" not in payload["test_stats"]
    assert "max_drawdown_pct" not in payload["test_stats"]
    assert payload["test_stats"]["total_pnl"] is not None


@pytest.mark.parametrize(
    "observations,expected_status",
    [(19, "insufficient_oos_bars"), (20, "available")],
)
def test_risk_parity_oos_daily_observation_boundary(
    monkeypatch, tmp_path: Path, observations: int, expected_status: str
):
    """The risk-parity OOS minimum is inclusive: exactly 20 daily observations
    is available, 19 is insufficient. Pins the ``>=`` against ``>`` mutants."""
    backtests_dir = tmp_path / "backtests"
    optimizations_dir = tmp_path / "optimizations"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _write_risk_parity_base_backtest(backtests_dir, data_dir=backtests_dir)
    for symbol in ("SPY", "TLT", "GLD"):
        _write_ohlcv_bars(
            backtests_dir,
            symbol,
            [f"2024-01-{day:02d}T00:00:00+00:00" for day in range(1, 11)],
        )
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", optimizations_dir)
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "risk_parity.py",
            slug="risk_parity",
        ),
    )
    monkeypatch.setattr(
        optimizer_module,
        "_run_native_backtest",
        lambda config, strategy_path: _trial_result(config, metric=1.25, trade_count=1),
    )
    monkeypatch.setattr(
        optimizer_module,
        "compute_stats_for_result",
        lambda result: dict(result.stats),
    )
    monkeypatch.setattr(
        optimizer_module, "daily_observation_count", lambda *args, **kwargs: observations
    )

    payload = optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="rp-base",
            target_metric="sharpe",
            n_trials=5,
            train_split_pct=0.7,
            optimization_mode="risk_parity_covariance",
            symbol_universes=[["SPY", "TLT"], ["SPY", "GLD"], ["SPY", "TLT", "GLD"]],
        )
    )

    assert payload["oos_status"] == expected_status
    assert payload["oos_daily_observations"] == observations
    if expected_status == "available":
        assert "sharpe_ratio" in payload["test_stats"]
        assert payload["oos_short_sample_metrics"] == []
    else:
        assert "sharpe_ratio" not in payload["test_stats"]
        assert payload["oos_short_sample_metrics"] == ["cagr", "p_value"]
        assert payload["test_stats"].keys() >= {"cagr", "p_value"}
        assert payload["test_stats"]["total_pnl"] is not None


@pytest.mark.parametrize("engine", ["pynecore", "lean", "vectorbt"])
def test_run_optimization_rejects_non_native_base_engine(
    monkeypatch, tmp_path: Path, engine: str
):
    """#484: optimization is native-only; a stored lean/pynecore/vectorbt
    base must refuse before a study is created."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = BacktestResult(
        meta=BacktestMeta(
            id=f"{engine}-demo",
            created_at="2024-01-01T00:00:00+00:00",
            engine=engine,
            strategies=["example_sma"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-10",
            initial_capital=100_000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        ),
        trades=[],
    )
    result.save(backtests_dir / f"{engine}-demo.trades.json")
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        _forbid_call("study must not be created for a non-native base"),
    )

    with pytest.raises(ValueError, match="native base backtests only"):
        optimizer_module.run_optimization(
            optimizer_module.OptimizationConfig(
                base_backtest_id=f"{engine}-demo",
                target_metric="sharpe",
                n_trials=1,
                parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
            )
        )


def test_load_base_backtest_finds_cli_named_artifact_by_meta_id(
    monkeypatch, tmp_path: Path, isolated_db
):
    """#655: a viewer/CLI-named base backtest is refused on main.

    ``runner.cli run`` and the job-spec viewer write
    ``{strategy}_{ts}.trades.json`` while ``meta.id`` is
    ``native-{strategy}-{ts}``, so ``artifact_path(meta.id)`` never resolves
    the file. The SQLite row *is* keyed on ``meta.id``, so the optimizer must
    read DB-first and only then fall back to the artifact.
    """
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = BacktestResult(
        meta=BacktestMeta(
            id="native-demo-20240101-000000",
            created_at="2024-01-01T00:00:00+00:00",
            engine="native",
            strategies=["example_sma"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-10",
            initial_capital=100000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        ),
        trades=[],
    )
    # The CLI/viewer filename contract: {strategy}_{ts}, not {meta.id}.
    result.save(backtests_dir / "demo_20240101-000000.trades.json")
    assert backtest_store.import_artifact(result) is True
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    loaded = optimizer_module._load_base_backtest("native-demo-20240101-000000")

    assert loaded.meta.id == "native-demo-20240101-000000"


def _base_backtest_result(backtest_id: str, **meta_overrides) -> BacktestResult:
    meta_kwargs = {
        "id": backtest_id,
        "created_at": "2024-01-01T00:00:00+00:00",
        "engine": "native",
        "strategies": ["example_sma"],
        "backtest_start": "2024-01-01",
        "backtest_end": "2024-01-10",
        "initial_capital": 100000.0,
        "risk_per_trade_pct": 0.01,
        "data": {"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test"},
    }
    meta_kwargs.update(meta_overrides)
    return BacktestResult(meta=BacktestMeta(**meta_kwargs), trades=[])


def test_optimization_config_rejects_unsafe_base_backtest_id():
    with pytest.raises(ValidationError) as exc_info:
        optimizer_module.OptimizationConfig(
            base_backtest_id="a/b",
            target_metric="sharpe",
            n_trials=1,
            parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
        )

    assert exc_info.value.errors()[0]["loc"] == ("base_backtest_id",)
    # Pin the message: the caller needs to know the allowed charset.
    assert "[A-Za-z0-9._-]" in str(exc_info.value)


def test_optimization_config_rejects_overlong_base_backtest_id():
    """The id becomes part of the output filename — a >NAME_MAX stem would
    let the study run for hours and then fail at the final write. Refuse it
    at config validation, before any compute."""
    long_id = "a" * (optimizer_module.MAX_BASE_BACKTEST_ID_LENGTH + 1)

    with pytest.raises(ValidationError) as exc_info:
        optimizer_module.OptimizationConfig(
            base_backtest_id=long_id,
            target_metric="sharpe",
            n_trials=1,
            parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
        )

    assert exc_info.value.errors()[0]["loc"] == ("base_backtest_id",)

    # The boundary itself stays acceptable.
    boundary_id = "a" * optimizer_module.MAX_BASE_BACKTEST_ID_LENGTH
    config = optimizer_module.OptimizationConfig(
        base_backtest_id=boundary_id,
        target_metric="sharpe",
        n_trials=1,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
    )
    assert config.base_backtest_id == boundary_id


def test_optimization_config_normalizes_padded_base_backtest_id():
    """The validator RETURNS the safe segment, so the config, the DB lookup,
    the artifact lookup, the payload and the output stem share one spelling —
    and the name-length budget is measured on the form actually written."""
    config = optimizer_module.OptimizationConfig(
        base_backtest_id="  base-demo  ",
        target_metric="sharpe",
        n_trials=1,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 2}},
    )

    assert config.base_backtest_id == "base-demo"


def test_max_base_backtest_id_length_fits_the_filename_budget():
    """Pin the constant's value: it is a NAME_MAX budget, not a preference.

    The longest prefix, a max-length id and ``write_text_atomically``'s
    staged suffix must all fit in one 255-byte filename component. A silent
    change to 64 rejects valid ids; 256 lets the multi-hour study fail at its
    only persistence step.
    """
    assert optimizer_module.MAX_BASE_BACKTEST_ID_LENGTH == 128

    now = datetime(2026, 3, 11, 10, 0, 0, tzinfo=timezone.utc)
    longest_id = "a" * optimizer_module.MAX_BASE_BACKTEST_ID_LENGTH
    stem = optimizer_module._output_run_id("rp_cov", longest_id, now)
    # The staged temp name is "<name>.tmp-<pid>-<uuid8>"; Linux pid_max is 7
    # digits, so 21 bytes is the worst case.
    assert len(f"{stem}.json".encode()) + len(".tmp-1234567-12345678") <= 255


def test_output_run_id_refuses_an_over_budget_stem():
    """The interpolation site enforces the length half as well as the charset
    half: a config that never met ``OptimizationConfig`` (``model_construct``,
    or a future unvalidated caller) must fail before the study runs, not at
    its only persistence step."""
    now = datetime(2026, 3, 11, 10, 0, 0, tzinfo=timezone.utc)
    overlong_id = "a" * 300

    with pytest.raises(ValueError, match="too long"):
        optimizer_module._output_run_id("rp_cov", overlong_id, now)

    # The configured maximum is still accepted at the site.
    accepted = optimizer_module._output_run_id(
        "rp_cov", "a" * optimizer_module.MAX_BASE_BACKTEST_ID_LENGTH, now
    )
    assert accepted.startswith("rp_cov_")


def test_load_base_backtest_refuses_unsafe_id_even_with_db_row():
    """#666 review: the SQLite lookup is a primary-key read with no charset
    check, so the safe-segment refusal must run before it — the id is
    interpolated into the optimization output filename."""
    result = _base_backtest_result("a/b")
    assert backtest_store.save_result_to_sqlite(result) is True

    with pytest.raises(FileNotFoundError, match="is not a valid artifact id"):
        optimizer_module._load_base_backtest("a/b")


def test_load_base_backtest_not_found_message_names_row_and_artifact(
    monkeypatch, tmp_path: Path
):
    """The not-found error must say BOTH lookups ran — the DB first, then the
    ``{id}.trades.json`` artifact — and point at the CLI-named-artifact gap."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    with pytest.raises(FileNotFoundError) as exc_info:
        optimizer_module._load_base_backtest("missing-base")

    message = str(exc_info.value)
    assert "no SQLite row" in message
    assert "missing-base.trades.json" in message
    assert str(backtests_dir) in message
    # The CLI/viewer filename template is displayed literally (not as an
    # f-string with doubled braces that a later edit could break).
    assert "{strategy}_{ts}.trades.json" in message
    assert "migrate_json_to_sqlite" in message


def test_load_base_backtest_not_found_message_names_a_refused_candidate(
    monkeypatch, tmp_path: Path
):
    """``artifact_path`` also refuses a symlinked candidate (#230); the
    message must still name the intended file and say the candidate was
    refused, not leave the path out."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    outside = tmp_path / "outside.trades.json"
    outside.write_text("{}")
    (backtests_dir / "symlink-base.trades.json").symlink_to(outside)
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    with pytest.raises(FileNotFoundError) as exc_info:
        optimizer_module._load_base_backtest("symlink-base")

    message = str(exc_info.value)
    assert "symlink-base.trades.json" in message
    assert "candidate missing, symlinked or uncontained" in message


def test_db_and_artifact_loads_agree_on_optimizer_runtime_config(
    monkeypatch, tmp_path: Path
):
    """#666 review: the SQLite row must rebuild every runtime field the
    optimizer reads. A dropped key (e.g. ``signal_exit_fill`` falling back to
    the legacy fill model) would silently change every trial's fills."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = _base_backtest_result(
        "equiv-base",
        currency="EUR",
        duration_days=69,
        total_bars=500,
        max_position_exposure_pct=0.05,
        max_leverage=3.0,
        modeling_resolution="open_close",
        signal_exit_fill="next_open",
        allow_fallback_stop=False,
        reject_missing_stop=True,
        require_explicit_column_roles=True,
        parameters={"window": 10},
        data={
            "symbols": ["AAPL"],
            "timeframes": ["1d"],
            "source": "test",
            "session": {"start": "09:30", "end": "16:00"},
            "execution_context": {"data_source": "dukascopy"},
            "rules_config": {"lot_sizing": {"mode": "fixed", "volume": 0.01}},
        },
    )
    backtest_store.save(result, backtests_dir=backtests_dir)
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    db_loaded = backtest_store.load_backtest_result("equiv-base")
    artifact_loaded = backtest_store.load("equiv-base", backtests_dir=backtests_dir)
    assert db_loaded is not None
    assert artifact_loaded is not None

    expected = optimizer_module._runtime_config_from_base_result(artifact_loaded)
    assert optimizer_module._runtime_config_from_base_result(db_loaded) == expected
    assert (
        optimizer_module._runtime_config_from_base_result(
            optimizer_module._load_base_backtest("equiv-base")
        )
        == expected
    )
    # The agreement above is vacuous if the runtime config dropped the field
    # for BOTH loads — pin the values the optimizer must actually see.
    assert expected["signal_exit_fill"] == "next_open"
    assert expected["rules"]["lot_sizing"]["mode"] == "fixed"


def test_load_base_backtest_raises_on_corrupt_row_despite_valid_artifact(
    monkeypatch, tmp_path: Path
):
    """A row that exists but fails to load must raise — the artifact is never
    substituted for a corrupt row."""
    from sqlmodel import select

    from shared.db.core import get_session
    from shared.db.models import TradeRecord

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = _base_backtest_result("corrupt-base")
    result.trades = [
        Trade(
            id=1,
            symbol="AAPL",
            direction="LONG",
            entry_time="2024-01-02T00:00:00+00:00",
            entry_price=100.0,
            quantity=1.0,
            exits=[
                TradeExit(
                    time="2024-01-03T00:00:00+00:00",
                    price=101.0,
                    quantity=1.0,
                    pnl=1.0,
                )
            ],
            pnl=1.0,
        )
    ]
    # Artifact AND row, both valid — then corrupt only the row.
    backtest_store.save(result, backtests_dir=backtests_dir)
    with get_session() as session:
        trade_row = session.exec(
            select(TradeRecord).where(TradeRecord.backtest_id == "corrupt-base")
        ).first()
        assert trade_row is not None
        trade_row.direction = "SIDEWAYS"
        session.add(trade_row)
        session.commit()
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    with pytest.raises(ValueError, match="direction must be one of"):
        optimizer_module._load_base_backtest("corrupt-base")


def test_load_base_backtest_legacy_row_without_runtime_snapshot_raises(
    monkeypatch, tmp_path: Path
):
    """A row written before the ``_backtest_config`` snapshot (#104) must not
    silently serve restore defaults: ``risk_per_trade_pct`` has no safe
    default, so the optimizer refuses it exactly as it refuses the artifact of
    that era — no divergence, no defaulted sizing model."""
    from shared.db.core import get_session
    from shared.db.models import BacktestRecord

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = _base_backtest_result("legacy-base", risk_per_trade_pct=None)
    backtest_store.save(result, backtests_dir=backtests_dir)
    # Strip only the runtime snapshot, leaving the pre-#104 row shape.
    with get_session() as session:
        row = session.get(BacktestRecord, "legacy-base")
        assert row is not None
        data = dict(row.data or {})
        assert "_backtest_config" in data
        data.pop("_backtest_config")
        row.data = data
        session.add(row)
        session.commit()
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    # `_load_base_backtest` returns the row; the runtime config — built for
    # every trial — is what refuses the missing snapshot. The artifact of the
    # same era is refused identically, so neither store silently defaults a
    # sizing model.
    row_loaded = optimizer_module._load_base_backtest("legacy-base")
    with pytest.raises(ValueError, match="risk_per_trade_pct"):
        optimizer_module._runtime_config_from_base_result(row_loaded)

    artifact_loaded = backtest_store.load("legacy-base", backtests_dir=backtests_dir)
    assert artifact_loaded is not None
    with pytest.raises(ValueError, match="risk_per_trade_pct"):
        optimizer_module._runtime_config_from_base_result(artifact_loaded)


def test_load_base_backtest_loads_row_without_artifact(monkeypatch, tmp_path: Path):
    """A SQLite row with no ``{id}.trades.json`` artifact still loads — the
    row is authoritative once it exists."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = _base_backtest_result("row-only-base")
    assert backtest_store.save_result_to_sqlite(result) is True
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    loaded = optimizer_module._load_base_backtest("row-only-base")

    assert loaded.meta.id == "row-only-base"


def test_load_base_backtest_falls_back_to_artifact_without_row(
    monkeypatch, tmp_path: Path
):
    """An artifact with no SQLite row (isolated DB) still loads via the
    artifact fallback."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = _base_backtest_result("artifact-only-base")
    result.save(backtests_dir / "artifact-only-base.trades.json")
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    loaded = optimizer_module._load_base_backtest("artifact-only-base")

    assert loaded.meta.id == "artifact-only-base"


def test_load_base_backtest_prefers_db_row_over_artifact(
    monkeypatch, tmp_path: Path
):
    """When a row AND an artifact exist, the SQLite row is served — DB-first
    is the #655 contract, so overwriting only the artifact must not change
    what the optimizer optimizes against."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    row_result = _base_backtest_result("precedence-base", parameters={"window": 10})
    backtest_store.save(row_result, backtests_dir=backtests_dir)
    # Overwrite ONLY the artifact file with a divergent copy — the row keeps
    # the snapshot the store of record holds.
    artifact_copy = _base_backtest_result("precedence-base", parameters={"window": 99})
    artifact_copy.save(backtests_dir / "precedence-base.trades.json")
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    loaded = optimizer_module._load_base_backtest("precedence-base")

    assert loaded.meta.parameters == {"window": 10}


def test_runtime_config_rejects_blank_signal_exit_fill():
    """A recorded-but-blank ``signal_exit_fill`` is corrupt: the shared
    builder would silently resolve it to the engine default, changing every
    trial's exit fills vs. the base. It must be refused, not defaulted."""
    result = _base_backtest_result("blank-fill-base", signal_exit_fill="")

    with pytest.raises(ValueError, match="signal_exit_fill"):
        optimizer_module._runtime_config_from_base_result(result)


def test_load_base_backtest_artifact_fallback_normalizes_padded_id(
    monkeypatch, tmp_path: Path
):
    """The artifact branch must use the SAME normalized id as the DB lookup:
    a padded id with no row still has to resolve ``{id}.trades.json``."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    _base_backtest_result("padded-artifact").save(backtests_dir / "padded-artifact.trades.json")
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    loaded = optimizer_module._load_base_backtest(" padded-artifact ")

    assert loaded.meta.id == "padded-artifact"


def test_load_base_backtest_normalizes_padded_id_for_db_lookup(
    monkeypatch, tmp_path: Path
):
    """``safe_path_segment`` strips, and the artifact branch resolves ids
    through it — so the DB lookup must use the same normalized spelling, or
    a row keyed on the stripped id is invisible to a caller that passed an
    unstripped one (the CLI's ``--result-id`` is not validated)."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    result = _base_backtest_result("padded-base")
    assert backtest_store.save_result_to_sqlite(result) is True
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)

    loaded = optimizer_module._load_base_backtest(" padded-base ")

    assert loaded.meta.id == "padded-base"


def test_output_run_id_never_carries_separators():
    """The optimization output file stem is built from the base id — the
    normalization must happen AT the interpolation site too, so even a
    config that bypassed the field validators (``model_construct``) cannot
    move the write outside ``OPTIMIZATIONS_DIR`` by construction."""
    now = datetime(2026, 3, 11, 10, 0, 0, tzinfo=timezone.utc)

    safe_id = optimizer_module._output_run_id("opt", "base-demo", now)
    assert safe_id.startswith("opt_base-demo_20260311_100000_")

    traversal_id = optimizer_module._output_run_id("opt", "a/b", now)
    assert "/" not in traversal_id
    # A refused id is marked, not silently collapsed to ``opt__…``.
    assert traversal_id.startswith("opt_invalid_20260311_100000_")
