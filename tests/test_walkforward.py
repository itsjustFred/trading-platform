"""Tests for walk-forward analysis module."""
from __future__ import annotations

import inspect
import json
import math
import statistics
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from runner import walkforward as wf_module
from runner.engines.base import BacktestConfig
from shared.models import BacktestMeta, BacktestResult, EquityPoint


class TestWalkforwardSignature:
    """Tests for function signature and defaults."""

    def test_walkforward_basic_call(self) -> None:
        """Test that walkforward function can be called and returns expected structure."""
        # Verify function signature
        sig = inspect.signature(wf_module.run_walkforward)
        params = list(sig.parameters.keys())
        assert "strategy" in params
        assert "engine" in params
        assert "backtest_ids" in params
        assert "train_months" in params
        assert "test_months" in params
        assert "n_trials" in params

    def test_walkforward_config_defaults(self) -> None:
        """Test walk-forward configuration defaults."""
        sig = inspect.signature(wf_module.run_walkforward)

        train_default = sig.parameters["train_months"].default
        test_default = sig.parameters["test_months"].default
        step_default = sig.parameters["step_months"].default
        trials_default = sig.parameters["n_trials"].default

        assert train_default == 12, "Default train_months should be 12 months"
        assert test_default == 3, "Default test_months should be 3 months"
        assert step_default is None
        assert trials_default == 100, "Default n_trials should be 100"


class TestWalkforwardOutputStructure:
    """Tests for output JSON structure validation."""

    def test_walkforward_output_structure(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test the expected output structure of walkforward with mocked optimizer."""
        # Mock the optimizer to return predictable results
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 1.5,
                "oos_sharpe": 1.2,
                "oos_max_drawdown": 0.15,
                "weights": {"strat1": 0.6, "strat2": 0.4},
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["strat1", "strat2"],
            train_months=12,
            test_months=3,
            n_trials=10,
        )

        assert "backtest_ids" in result
        assert "config" in result
        assert "folds" in result
        assert "summary" in result
        assert "created_at" in result

        # Verify backtest_ids are preserved
        assert result["backtest_ids"] == ["strat1", "strat2"]

        # Verify config is preserved
        assert result["config"]["train_months"] == 12
        assert result["config"]["test_months"] == 3
        assert result["config"]["step_months"] == 3
        assert result["config"]["n_trials"] == 10

        # Verify fold metrics
        assert len(result["folds"]) > 0
        assert "fold" in result["folds"][0]
        assert "is_sharpe" in result["folds"][0]
        assert "oos_sharpe" in result["folds"][0]
        assert "oos_max_drawdown" in result["folds"][0]

    def test_walkforward_output_has_all_required_fields(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test that output has all required fields for summary calculation."""
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 2.0,
                "oos_sharpe": 1.8,
                "oos_max_drawdown": 0.10,
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["test_strat"],
            train_months=6,
            test_months=2,
        )

        # Verify summary structure
        assert "summary" in result
        assert "avg_oos_sharpe" in result["summary"]
        assert "n_profitable_folds" in result["summary"]
        assert "profitable_fold_pct" in result["summary"]


class TestWalkforwardSummaryMetrics:
    """Tests for summary metrics calculation."""

    def test_summary_metrics_profitable_fold(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test summary metrics with a profitable fold (positive OOS Sharpe)."""
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 1.5,
                "oos_sharpe": 1.2,  # Positive Sharpe
                "oos_max_drawdown": 0.15,
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["strat1", "strat2"],
            train_months=12,
            test_months=3,
        )

        # With positive OOS Sharpe, fold should be profitable
        assert result["summary"]["avg_oos_sharpe"] == 1.2
        assert result["summary"]["n_profitable_folds"] == 1
        assert result["summary"]["profitable_fold_pct"] == 100.0

    def test_summary_metrics_unprofitable_fold(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test summary metrics with an unprofitable fold (negative OOS Sharpe)."""
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 1.5,
                "oos_sharpe": -0.5,  # Negative Sharpe
                "oos_max_drawdown": 0.30,
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["strat1", "strat2"],
            train_months=12,
            test_months=3,
        )

        # With negative OOS Sharpe, fold should not be profitable
        assert result["summary"]["avg_oos_sharpe"] == -0.5
        assert result["summary"]["n_profitable_folds"] == 0
        assert result["summary"]["profitable_fold_pct"] == 0.0

    def test_summary_metrics_zero_oos_sharpe(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test summary metrics with zero OOS Sharpe (boundary case)."""
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 1.0,
                "oos_sharpe": 0.0,  # Zero Sharpe - not profitable (need > 0)
                "oos_max_drawdown": 0.20,
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["strat1", "strat2"],
            train_months=12,
            test_months=3,
        )

        # Zero is not > 0, so not profitable
        assert result["summary"]["avg_oos_sharpe"] == 0.0
        assert result["summary"]["n_profitable_folds"] == 0
        assert result["summary"]["profitable_fold_pct"] == 0.0

    def test_summary_metrics_null_oos_sharpe(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test summary metrics when OOS Sharpe is None."""
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 1.5,
                # No OOS metrics returned
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["strat1", "strat2"],
            train_months=12,
            test_months=3,
        )

        # When oos_sharpe is None, it should be handled gracefully
        assert result["summary"]["avg_oos_sharpe"] is None
        assert result["summary"]["n_profitable_folds"] == 0
        assert result["summary"]["profitable_fold_pct"] == 0.0


class TestWalkforwardFileOutput:
    """Tests for file output verification."""

    def test_walkforward_creates_output_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test that walkforward creates a JSON output file."""
        # Create a mock output directory
        output_dir = tmp_path / "walkforward_results"

        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 1.0,
                "oos_sharpe": 0.8,
                "oos_max_drawdown": 0.15,
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["test_strat"],
            train_months=6,
            test_months=2,
            output_dir=output_dir,
        )

        # Verify output directory was created
        assert output_dir.exists()

        # Verify JSON file was created
        json_files = list(output_dir.glob("wf_*.json"))
        assert len(json_files) == 1

        # Verify file contents match returned result
        saved_content = json.loads(json_files[0].read_text())
        assert saved_content["backtest_ids"] == result["backtest_ids"]
        assert saved_content["config"] == result["config"]
        assert saved_content["folds"] == result["folds"]
        assert saved_content["summary"] == result["summary"]

    def test_walkforward_file_naming_format(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test that output file uses correct naming format with timestamp."""
        output_dir = tmp_path / "walkforward_results"

        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"sharpe": 1.0, "oos_sharpe": 0.5}

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        wf_module.run_walkforward(
            backtest_ids=["strat1"],
            train_months=12,
            test_months=3,
            output_dir=output_dir,
        )

        json_files = list(output_dir.glob("wf_*.json"))
        assert len(json_files) == 1

        filename = json_files[0].stem
        parts = filename.split("_")
        assert parts[0] == "wf"
        assert len("_".join(parts[1:3])) == 15
        assert len(parts[3]) == 32


class TestWalkforwardEdgeCases:
    """Tests for edge cases and error handling."""

    def test_walkforward_multiple_backtests(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test walkforward with multiple backtest IDs."""
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "sharpe": 1.8,
                "oos_sharpe": 1.4,
                "oos_max_drawdown": 0.12,
            }

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        backtest_ids = ["strat_a", "strat_b", "strat_c", "strat_d"]
        result = wf_module.run_walkforward(
            backtest_ids=backtest_ids,
            train_months=12,
            test_months=3,
            n_trials=50,
            output_dir=tmp_path / "walkforward_results",
        )

        assert result["backtest_ids"] == backtest_ids
        assert len(result["folds"]) == 1  # Current implementation has single fold

    def test_walkforward_custom_parameters(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test walkforward with custom parameters."""
        captured_kwargs: dict[str, Any] = {}

        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            captured_kwargs.update(kwargs)
            return {"sharpe": 1.0, "oos_sharpe": 0.9}

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        wf_module.run_walkforward(
            backtest_ids=["custom_strat"],
            start="2024-01-01",
            end="2026-12-31",
            train_months=24,
            test_months=6,
            step_months=6,
            n_trials=200,
            output_dir=tmp_path / "walkforward_results",
        )

        # Verify parameters are passed correctly to optimizer
        assert captured_kwargs["train_months"] == 24
        assert captured_kwargs["test_months"] == 6
        assert captured_kwargs["n_trials"] == 200

    def test_portfolio_walkforward_passes_purged_boundaries_to_optimizer(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        captured: list[dict[str, Any]] = []

        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            captured.append(kwargs)
            return {"sharpe": 1.0, "oos_sharpe": 0.5}

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        wf_module.run_walkforward(
            backtest_ids=["strat1", "strat2"],
            start="2024-01-01",
            end="2024-12-31",
            train_months=2,
            test_months=1,
            step_months=2,
            purge_days=3,
            embargo_days=2,
            n_trials=1,
            output_dir=tmp_path,
        )

        assert captured
        for call in captured:
            assert call["train_start"] < call["train_end"] < call["test_start"] <= call["test_end"]
            assert call["train_end"] < call["test_start"]

    def test_walkforward_created_at_format(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test that created_at uses ISO format with timezone."""
        def mock_optimize(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"sharpe": 1.0, "oos_sharpe": 0.7}

        monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", mock_optimize)

        result = wf_module.run_walkforward(
            backtest_ids=["strat1"],
            output_dir=tmp_path / "walkforward_results",
        )

        # Verify ISO format with timezone
        created_at = result["created_at"]
        assert isinstance(created_at, str)
        # Should be parseable as ISO format
        parsed_dt = datetime.fromisoformat(created_at)
        assert parsed_dt.tzinfo is not None  # Should have timezone info


def _fake_result(
    config: BacktestConfig,
    strategy_path: str,
    call_index: int,
    equity_curve: list[EquityPoint],
    stats: dict,
) -> BacktestResult:
    """Shared BacktestResult factory for the fake walk-forward engines."""
    return BacktestResult(
        meta=BacktestMeta(
            id=f"{Path(strategy_path).stem}-{call_index}",
            created_at="2026-01-01T00:00:00+00:00",
            engine="fake",
            strategies=[Path(strategy_path).stem],
            backtest_start=config.start_date,
            backtest_end=config.end_date,
            initial_capital=config.initial_capital,
            data={"symbols": config.symbols, "timeframes": [config.timeframe], "source": "test"},
            parameters=config.parameters,
        ),
        trades=[],
        equity_curve=equity_curve,
        stats=stats,
    )


class _FakeEngine:
    name = "fake"
    default_signal_exit_fill = "next_open"

    def __init__(self) -> None:
        self.configs: list[BacktestConfig] = []

    def validate_config(self, config: BacktestConfig) -> list[str]:
        return []

    def run(
        self, config: BacktestConfig, strategy_path: str, progress_callback=None
    ) -> BacktestResult:
        self.configs.append(config)
        is_oos = len(self.configs) % 2 == 0
        sharpe = 0.5 if is_oos else 1.5
        drawdown = -0.08 if is_oos else -0.03
        initial = config.initial_capital
        periods = 24
        returns = [0.004, -0.001, 0.003, 0.002] if is_oos else [0.007, -0.002, 0.005, 0.004]
        timestamps = pd.date_range(config.start_date, config.end_date, periods=periods)
        equity = initial
        equities = []
        for index in range(periods):
            if index > 0:
                equity *= 1.0 + returns[index % len(returns)]
            equities.append(equity)
        equity_points = [
            EquityPoint(time=timestamp.isoformat(), equity=equity)
            for timestamp, equity in zip(timestamps, equities, strict=True)
        ]
        return _fake_result(
            config,
            strategy_path,
            len(self.configs),
            equity_points,
            {
                "sharpe_ratio": sharpe,
                "max_drawdown_pct": drawdown,
                "total_trades": 2,
            },
        )


def test_walkforward_refuses_declared_slippage_on_a_gross_engine(tmp_path: Path) -> None:
    """``_FakeEngine`` declares no slippage support: no fold may run gross
    under a declared model."""
    engine = _FakeEngine()
    with pytest.raises(ValueError, match="does not model slippage"):
        wf_module.run_walkforward(
            strategy="strategies/example.py",
            engine=engine,
            symbols=["SPY"],
            timeframe="1d",
            start="2020-01-01",
            end="2021-10-01",
            train_months=12,
            test_months=3,
            step_months=3,
            output_dir=tmp_path / "walkforward_results",
            params={"slippage_bps": 5.0},
        )
    assert engine.configs == []


def test_walkforward_anchors_embargo_to_unpurged_training_end() -> None:
    windows = wf_module._build_windows(
        start="2024-01-01",
        end="2024-06-30",
        train_months=2,
        test_months=1,
        step_months=1,
        purge_days=2,
        embargo_days=3,
    )
    unpurged_end = pd.Timestamp("2024-02-29T23:59:59.999999+00:00")
    first = windows[0]
    assert pd.Timestamp(first["train_end"]) == unpurged_end - pd.Timedelta(days=2)
    assert pd.Timestamp(first["test_start"]) == (
        unpurged_end + pd.Timedelta(days=3) + pd.Timedelta(microseconds=1)
    )


@pytest.mark.parametrize(
    "extra",
    [
        None,
        {"time": "2024-01-05", "equity": 3.0},
        {"time": 1704412800, "equity": 3.0},
        {"time": "2024-01-05T23:00:00-05:00", "equity": 3.0},
        {"time": "not a time", "equity": 3.0},
        {"time": True, "equity": 3.0},
        {"time": [1], "equity": 3.0},
        {"equity": 3.0},
        {"time": "2024-01-05T10:00:00+00:00", "equity": float("nan")},
        {"time": "2024-01-05T10:00:00+00:00", "equity": None},
        {"time": "2024-01-01T00:00:00+00:00", "equity": 3.0},
    ],
    ids=str,
)
def test_daily_closes_do_not_depend_on_how_the_times_are_read(
    monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any] | None
) -> None:
    curve: list[dict[str, Any]] = [
        {"time": f"2024-01-{day:02d}T{hour:02d}:00:00+00:00", "equity": 100.0 + day * hour}
        for day in (1, 2, 4)
        for hour in range(24)
    ]
    curve[30:30] = [extra] if extra is not None else []
    at_once = wf_module._daily_close_series(curve)
    monkeypatch.setattr(wf_module, "text_order_is_time_order", lambda values: False)

    pd.testing.assert_series_equal(at_once, wf_module._daily_close_series(curve))
    assert len(at_once) >= 3


def test_the_engines_times_are_not_read_one_by_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A year of 5-minute bars would take half a minute."""
    monkeypatch.setattr(wf_module, "_parse_equity_timestamp", None)
    curve = [{"time": f"2024-01-0{day}T12:00:00+00:00", "equity": 1.0} for day in (1, 2)]

    assert len(wf_module._daily_close_series(curve)) == 2


def test_daily_close_series_drops_days_without_observations() -> None:
    series = wf_module._daily_close_series(
        [
            {"time": "2024-01-01T23:00:00+00:00", "equity": 100.0},
            {"time": "2024-01-03T23:00:00+00:00", "equity": 110.0},
        ]
    )

    assert series.index.tolist() == [
        pd.Timestamp("2024-01-01T00:00:00+00:00"),
        pd.Timestamp("2024-01-03T00:00:00+00:00"),
    ]
    assert series.tolist() == [100.0, 110.0]


def test_aggregate_oos_metrics_skips_returns_across_missing_days() -> None:
    curve = [
        {"time": "2024-01-01T23:00:00+00:00", "equity": 100.0},
        {"time": "2024-01-02T23:00:00+00:00", "equity": 110.0},
        {"time": "2024-01-04T23:00:00+00:00", "equity": 120.0},
        {"time": "2024-01-05T23:00:00+00:00", "equity": 132.0},
    ]

    sharpe, drawdown = wf_module._aggregate_oos_metrics(
        [{"oos_equity_curve": curve}]
    )

    assert sharpe is None  # two equal returns: no dispersion, no Sharpe (#282)
    assert drawdown == pytest.approx(0.0)


def test_aggregate_oos_metrics_keeps_returns_across_weekends() -> None:
    curve = [
        {"time": "2024-01-05T23:00:00+00:00", "equity": 100.0},
        {"time": "2024-01-08T23:00:00+00:00", "equity": 110.0},
        {"time": "2024-01-09T23:00:00+00:00", "equity": 121.0},
    ]

    sharpe, drawdown = wf_module._aggregate_oos_metrics(
        [{"oos_equity_curve": curve}]
    )

    assert sharpe is None  # two equal returns: no dispersion, no Sharpe (#282)
    assert drawdown == pytest.approx(0.0)


def test_aggregate_oos_metrics_keeps_returns_across_us_equity_holiday() -> None:
    curve = [
        {"time": "2024-07-02T23:00:00+00:00", "equity": 100.0},
        {"time": "2024-07-03T23:00:00+00:00", "equity": 110.0},
        {"time": "2024-07-05T23:00:00+00:00", "equity": 115.5},
        {"time": "2024-07-08T23:00:00+00:00", "equity": 126.945},
    ]

    sharpe, drawdown = wf_module._aggregate_oos_metrics(
        [{"oos_equity_curve": curve}]
    )

    assert sharpe > 0.0
    assert drawdown == pytest.approx(0.0)


def test_aggregate_oos_metrics_drawdown_resets_between_folds() -> None:
    folds = [
        {
            "oos_equity_curve": [
                {"time": "2024-01-02", "equity": 100.0},
                {"time": "2024-01-03", "equity": 110.0},
                {"time": "2024-01-04", "equity": 99.0},
            ]
        },
        {
            "oos_equity_curve": [
                {"time": "2024-01-08", "equity": 100.0},
                {"time": "2024-01-09", "equity": 100.0},
                {"time": "2024-01-10", "equity": 95.0},
            ]
        },
    ]

    _sharpe, drawdown = wf_module._aggregate_oos_metrics(folds)

    assert drawdown == pytest.approx(0.10)


def test_aggregate_oos_metrics_uses_daily_closes_and_epoch_seconds() -> None:
    curve = [
        {"time": 1_703_980_800, "equity": 100.0},
        {"time": 1_704_067_200, "equity": 100.0},
        {"time": 1_704_067_260, "equity": 110.0},
        {"time": 1_704_153_600, "equity": 120.0},
        {"time": 1_704_240_000, "equity": 121.0},
    ]
    returns = [110.0 / 100.0 - 1.0, 120.0 / 110.0 - 1.0, 121.0 / 120.0 - 1.0]
    mean = sum(returns) / len(returns)
    std = math.sqrt(sum((value - mean) ** 2 for value in returns) / (len(returns) - 1))
    expected = mean / std * math.sqrt(252.0)

    sharpe, drawdown = wf_module._aggregate_oos_metrics(
        [{"oos_equity_curve": curve}]
    )

    assert sharpe == pytest.approx(expected)
    assert drawdown == pytest.approx(0.0)


_AGGREGATE_CURVE = [
    {"time": f"2024-01-{day:02d}T23:00:00+00:00", "equity": equity}
    for day, equity in ((1, 100.0), (2, 102.0), (3, 101.0), (4, 104.0), (5, 103.0))
]


@pytest.mark.parametrize(
    ("fold_periods", "expected_periods"),
    [
        ([365.0, 365.0], 365.0),
        ([252.0, 252.0], 252.0),
        # Folds that disagree or do not say: the conservative factor.
        ([365.0, 252.0], 252.0),
        ([365.0, None], 252.0),
        # Not a usable factor: a finished run must not be lost over it.
        ([-365.0, -365.0], 252.0),
        ([0.0, 0.0], 252.0),
    ],
)
def test_aggregate_oos_sharpe_is_annualised_like_its_folds(fold_periods, expected_periods) -> None:
    """A 24/7 book annualises at 365 days in every fold, so in the aggregate too (#282)."""
    folds = [
        {
            "oos_equity_curve": _AGGREGATE_CURVE,
            "oos_stats": {"equity_return_periods_per_year": periods},
        }
        for periods in fold_periods
    ]
    # As many folds as above: the sample deviation depends on the number of returns.
    without_stats, _ = wf_module._aggregate_oos_metrics(
        [{"oos_equity_curve": _AGGREGATE_CURVE} for _ in folds]
    )

    sharpe, _ = wf_module._aggregate_oos_metrics(folds)

    assert sharpe == pytest.approx(without_stats * math.sqrt(expected_periods / 252.0))


def _fold_without_some_days(periods: float, *, filled: bool) -> dict[str, Any]:
    """Two weeks from Monday 2024-01-08; no bars on the weekend and on Wednesday the 17th."""
    equities = [100.0, 102.0, 101.0, 104.0, 103.0, None, None, 90.0, 95.0, None, 97.0, 96.0]
    curve = []
    last = equities[0]
    for offset, equity in enumerate(equities):
        if equity is None and not filled:
            continue
        last = last if equity is None else equity
        curve.append({"time": f"2024-01-{8 + offset:02d}T23:00:00+00:00", "equity": last})
    return {
        "oos_equity_curve": curve,
        "oos_stats": {"equity_return_periods_per_year": periods},
    }


def test_missing_days_of_a_365_day_book_count_as_flat_days() -> None:
    """Its folds fill them before they annualise at 365, so the aggregate must too (#282).

    Skipping them keeps the variance of the traded days and still scales it by
    365 days: the Sharpe comes out too high, and the move across the gap is lost.
    """
    gaps = wf_module._aggregate_oos_metrics([_fold_without_some_days(365.0, filled=False)])
    filled = wf_module._aggregate_oos_metrics([_fold_without_some_days(365.0, filled=True)])

    assert gaps == pytest.approx(filled)
    # 104 -> 90, the fall over the missing weekend included.
    assert gaps[1] == pytest.approx(14.0 / 104.0)


def test_missing_days_of_a_252_day_book_are_still_skipped() -> None:
    fold = _fold_without_some_days(252.0, filled=False)
    without_stats = {"oos_equity_curve": fold["oos_equity_curve"]}

    assert wf_module._aggregate_oos_metrics([fold]) == wf_module._aggregate_oos_metrics(
        [without_stats]
    )


def test_a_skipped_fold_does_not_decide_the_annualisation() -> None:
    crypto = {
        "oos_equity_curve": _AGGREGATE_CURVE,
        "oos_stats": {"equity_return_periods_per_year": 365.0},
    }
    alone, _ = wf_module._aggregate_oos_metrics([crypto])

    for skipped in (
        {"oos_status": "insufficient_oos_bars", "oos_equity_curve": _AGGREGATE_CURVE},
        {"oos_equity_curve": []},
        # One point gives no return, so its factor has no say either.
        {
            "oos_equity_curve": _AGGREGATE_CURVE[:1],
            "oos_stats": {"equity_return_periods_per_year": 252.0},
        },
    ):
        assert wf_module._aggregate_oos_metrics([crypto, skipped])[0] == pytest.approx(alone)


@pytest.mark.parametrize("periods", [252.0, 365.0])
def test_a_flat_aggregate_curve_has_no_sharpe(periods: float) -> None:
    """No variance means no Sharpe, as in the fold itself (#282); the drawdown is a real 0."""
    fold = {
        "oos_equity_curve": [
            {"time": day, "equity": 100.0} for day in ("2020-01-06", "2020-01-07", "2020-01-08")
        ],
        "oos_stats": {"equity_return_periods_per_year": periods},
    }
    assert wf_module._aggregate_oos_metrics([fold, fold]) == (None, 0.0)


def test_constant_recorded_returns_have_no_aggregate_sharpe() -> None:
    fold = {
        "oos_equity_curve": _AGGREGATE_CURVE,
        "oos_daily_returns": [
            {"time": f"2024-01-{day:02d}", "return": 0.001} for day in range(2, 6)
        ],
        "oos_stats": {"equity_return_periods_per_year": 252.0},
    }
    assert wf_module._aggregate_oos_metrics([fold]) == (None, 0.0)


def _recorded_fold(returns: list[float], **fields: Any) -> dict[str, Any]:
    return {
        "oos_status": "available",
        "oos_sharpe": 1.5,
        "oos_max_drawdown": -0.02,
        "oos_equity_curve": _AGGREGATE_CURVE,
        "oos_daily_returns": [
            {"time": f"2024-01-{day:02d}", "return": value}
            for day, value in enumerate(returns, start=2)
        ],
        "oos_stats": {"equity_return_periods_per_year": 252.0},
        **fields,
    }


@pytest.mark.parametrize(
    "ruin_returns",
    [
        [0.01, -0.5, -1.0],
        [-1.0],  # Ruined on its first day: a single return.
    ],
)
def test_a_ruined_fold_leaves_no_aggregate_sharpe_but_keeps_the_drawdown(
    ruin_returns: list[float],
) -> None:
    """A mean over the surviving folds would hide the ruin (#282)."""
    healthy = _recorded_fold([0.01, -0.005, 0.02])
    ruined = _recorded_fold(
        ruin_returns,
        oos_sharpe=None,
        oos_max_drawdown=-1.0,
        oos_stats={"equity_return_periods_per_year": 252.0, "ruined": True},
    )

    for folds in ([healthy, ruined], [ruined]):
        summary = wf_module._summary_from_folds(folds)

        assert summary["aggregate_oos_sharpe"] is None
        assert summary["avg_oos_sharpe"] is None
        assert summary["aggregate_oos_max_drawdown"] == 1.0
        assert summary["worst_oos_drawdown"] == 1.0


def test_a_walkforward_with_a_ruined_fold_reports_no_sharpe(tmp_path: Path) -> None:
    """The flag comes from the stats a real run stores on its folds."""
    days = pd.bdate_range("2024-01-01T23:00:00", "2024-08-31", tz="UTC", normalize=False)
    ruin = pd.Timestamp("2024-05-15T23:00:00", tz="UTC")
    points = [
        (day, 0.0 if day == ruin else 100_000.0 * (1.002 if index % 2 else 1.0))
        for index, day in enumerate(days)
    ]
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=_CurveEngine(points),
        symbols=["SPY"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-08-31",
        train_months=2,
        test_months=2,
        step_months=2,
        output_dir=tmp_path / "walkforward_results",
    )

    # Out-of-sample windows: March-April, May-June, July-August.
    assert [fold["oos_stats"]["ruined"] for fold in result["folds"]] == [False, True, False]
    summary = result["summary"]
    assert summary["mean_fold_oos_sharpe"] is not None
    assert (summary["aggregate_oos_sharpe"], summary["avg_oos_sharpe"]) == (None, None)
    assert summary["aggregate_oos_max_drawdown"] == 1.0


def test_a_ruined_fold_with_too_few_days_still_withholds_the_aggregate() -> None:
    """An account that is gone after three days is no lack of data (#282)."""
    healthy = _recorded_fold([0.01, -0.005, 0.02])
    ruined = _recorded_fold(
        [-0.5, -1.0],
        oos_status="insufficient_oos_bars",
        oos_sharpe=None,
        oos_max_drawdown=None,
        oos_stats={"ruined": True},
    )

    summary = wf_module._summary_from_folds([healthy, ruined])

    assert summary["avg_oos_sharpe"] is None
    # The undersized fold's own drawdown stays withheld (#133).
    assert summary["aggregate_oos_max_drawdown"] == pytest.approx(0.005)


@pytest.mark.parametrize(("symbol", "periods"), [("BTCUSD", 365.0), ("SPY", 252.0)])
def test_strategy_walkforward_annualises_the_aggregate_by_asset_class(
    tmp_path: Path, symbol: str, periods: float
) -> None:
    """The value a real run stores on its folds is the one the aggregate reads."""
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=_FakeEngine(),
        symbols=[symbol],
        timeframe="1d",
        start="2020-01-01",
        end="2021-10-01",
        train_months=12,
        test_months=3,
        step_months=3,
        output_dir=tmp_path / "walkforward_results",
    )

    folds = result["folds"]
    assert {fold["oos_stats"]["equity_return_periods_per_year"] for fold in folds} == {periods}
    # The engine double has a point every few days. A 365-day book counts every
    # calendar day between them, a 252-day book only its trading days.
    pooled = []
    for fold in folds:
        observed = wf_module._daily_close_series(fold["oos_equity_curve"]).index
        calendar_days = pd.date_range(observed[0], observed[-1], freq="D")
        days = [pd.Timestamp(point["time"]) for point in fold["oos_daily_returns"]]
        if periods == 365.0:
            assert len(days) == len(calendar_days) - 1  # the first point has no return
        else:
            # The last observed day always counts, also on a weekend.
            assert all(day.weekday() < 5 for day in days[:-1])
            weekdays = sum(day.weekday() < 5 for day in calendar_days)
            assert len(observed) < weekdays - 5 <= len(days) <= weekdays + 1
        pooled.extend(point["return"] for point in fold["oos_daily_returns"])
    assert result["summary"]["aggregate_oos_sharpe"] == pytest.approx(
        statistics.mean(pooled) / statistics.stdev(pooled) * math.sqrt(periods), abs=1e-5
    )


class _CurveEngine:
    """Replays the points of a fixed daily curve that fall into the requested window."""

    name = "fake"
    default_signal_exit_fill = "next_open"

    def __init__(self, points: list[tuple[pd.Timestamp, float]]) -> None:
        self._points = points

    def validate_config(self, config: BacktestConfig) -> list[str]:
        return []

    def run(
        self, config: BacktestConfig, strategy_path: str, progress_callback=None
    ) -> BacktestResult:
        start, end = pd.Timestamp(config.start_date), pd.Timestamp(config.end_date)
        curve = [
            EquityPoint(time=time.isoformat(), equity=equity)
            for time, equity in self._points
            if start <= time <= end
        ]
        return _fake_result(config, strategy_path, 1, curve, {})


def _curve_walkforward(
    tmp_path: Path, symbol: str, *, weekdays: set[int], missing_every: int, end: str
) -> dict[str, Any]:
    """Two train months, then two-month folds, over closes at 23:00 on ``weekdays``.

    Every ``missing_every``-th of those days has no point.
    """
    moves = (0.011, -0.006, 0.004, -0.009, 0.013, 0.002, -0.003)
    equity = 100_000.0
    points = []
    days = pd.date_range("2024-01-01T23:00:00", end, freq="D", tz="UTC")
    for index, day in enumerate(day for day in days if day.weekday() in weekdays):
        equity *= 1.0 + moves[index % len(moves)]
        if index % missing_every:
            points.append((day, equity))
    return wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=_CurveEngine(points),
        symbols=[symbol],
        timeframe="1d",
        start="2024-01-01",
        end=end,
        train_months=2,
        test_months=2,
        step_months=2,
        output_dir=tmp_path / "walkforward_results",
    )


_CURVE_BOOKS = pytest.mark.parametrize(
    ("symbol", "weekdays"),
    [
        ("SPY", {0, 1, 2, 3, 4}),
        # An FX week opens on Sunday evening: that point belongs to Monday's return.
        ("EURUSD", {0, 1, 2, 3, 4, 6}),
        ("BTCUSD", {0, 1, 2, 3, 4, 5, 6}),
    ],
)


@_CURVE_BOOKS
def test_the_aggregate_of_one_fold_is_the_sharpe_of_that_fold(
    tmp_path: Path, symbol: str, weekdays: set[int]
) -> None:
    """One fold leaves nothing to aggregate, whatever days its data misses (#282)."""
    result = _curve_walkforward(
        tmp_path, symbol, weekdays=weekdays, missing_every=6, end="2024-04-30"
    )

    (fold,) = result["folds"]
    assert fold["oos_sharpe"]
    assert result["summary"]["aggregate_oos_sharpe"] == pytest.approx(
        fold["oos_sharpe"], abs=1e-4
    )


@_CURVE_BOOKS
def test_the_aggregate_pools_the_daily_returns_the_folds_were_measured_on(
    tmp_path: Path, symbol: str, weekdays: set[int]
) -> None:
    result = _curve_walkforward(
        tmp_path, symbol, weekdays=weekdays, missing_every=6, end="2024-08-31"
    )

    folds = result["folds"]
    assert len(folds) == 3
    pooled = []
    for fold in folds:
        returns = [point["return"] for point in fold["oos_daily_returns"]]
        periods = fold["oos_stats"]["equity_return_periods_per_year"]
        # Each fold's list reproduces the Sharpe published for that fold.
        assert statistics.mean(returns) / statistics.stdev(returns) * math.sqrt(
            periods
        ) == pytest.approx(fold["oos_sharpe"], abs=1e-4)
        pooled.extend(returns)
    assert result["summary"]["aggregate_oos_sharpe"] == pytest.approx(
        statistics.mean(pooled) / statistics.stdev(pooled) * math.sqrt(periods), abs=1e-5
    )


def test_a_missing_weekday_keeps_its_move_in_the_aggregate(tmp_path: Path) -> None:
    """The fall over a day without a bar used to vanish from Sharpe and drawdown."""
    days = pd.bdate_range("2024-01-01T23:00:00", "2024-04-30", tz="UTC", normalize=False)
    gap = pd.Timestamp("2024-04-10T23:00:00", tz="UTC")
    points = [
        # Up a little every other day, and a tenth lower from the missing day on.
        (day, (90_000.0 if day > gap else 100_000.0) * (1.001 if index % 2 else 1.0))
        for index, day in enumerate(days)
        if day != gap
    ]
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=_CurveEngine(points),
        symbols=["SPY"],
        timeframe="1d",
        start="2024-01-01",
        end="2024-04-30",
        train_months=2,
        test_months=2,
        step_months=2,
        output_dir=tmp_path / "walkforward_results",
    )

    summary = result["summary"]
    assert summary["aggregate_oos_max_drawdown"] == pytest.approx(0.1, abs=0.002)
    assert summary["aggregate_oos_sharpe"] < 0


def test_strategy_walkforward_builds_rolling_folds_and_summary(tmp_path: Path) -> None:
    engine = _FakeEngine()
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=engine,
        symbols=["SPY"],
        timeframe="1d",
        start="2020-01-01",
        end="2021-10-01",
        train_months=12,
        test_months=3,
        step_months=3,
        output_dir=tmp_path / "walkforward_results",
        params={"window": 10},
    )

    assert result["mode"] == "strategy"
    assert result["summary"]["fold_count"] == 3
    assert result["summary"]["avg_oos_sharpe"] > 0
    assert result["summary"]["worst_oos_drawdown"] >= 0
    assert result["summary"]["profitable_fold_pct"] == 100.0
    assert len(result["folds"]) == 3
    assert len(engine.configs) == 6
    assert engine.configs[0].start_date.startswith("2020-01-01")
    assert engine.configs[1].start_date.startswith("2021-01-01")
    assert result["folds"][0]["train_start"].startswith("2020-01-01")
    assert result["folds"][0]["test_start"].startswith("2021-01-01")
    saved = json.loads(Path(result["output_path"]).read_text(encoding="utf-8"))
    assert saved == result


class _FoldRecordingEngine(_FakeEngine):
    """Like _FakeEngine but returns the caller's stats and no equity curve, so
    the canonical-stats recomputation (F15) has a stale value to override."""

    default_signal_exit_fill = "next_open"

    def __init__(self, *, stats: dict | None = None) -> None:
        super().__init__()
        self.stats = dict(stats or {})

    def run(
        self, config: BacktestConfig, strategy_path: str, progress_callback=None
    ) -> BacktestResult:
        self.configs.append(config)
        return _fake_result(config, strategy_path, len(self.configs), [], dict(self.stats))


def test_walkforward_passes_correct_kwargs_to_attach_daily_equity(tmp_path, monkeypatch):
    """Regression (F14): attach_daily_equity must be called with start=/end=."""
    captured: dict = {}

    def fake_attach(result, *, start=None, end=None):
        captured["start"] = start
        captured["end"] = end
        return result

    monkeypatch.setattr(wf_module, "attach_daily_equity", fake_attach)
    engine = _FoldRecordingEngine(stats={"sharpe_ratio": 1.0})
    wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=engine,
        symbols=["SPY"],
        timeframe="1d",
        start="2020-01-01",
        end="2021-01-31",
        train_months=12,
        test_months=1,
        step_months=12,
        output_dir=tmp_path / "wf_out",
    )
    assert len(engine.configs) == 2
    assert captured["start"] == "2021-01-01T00:00:00+00:00"
    assert captured["end"] == "2021-01-31T23:59:59.999999+00:00"


def test_walkforward_prefers_freshly_computed_stats(tmp_path):
    """Regression (F15): canonical stats must not be overridden by stale engine stats."""
    engine = _FoldRecordingEngine(stats={"total_trades": 99})
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=engine,
        symbols=["SPY"],
        timeframe="1d",
        start="2020-01-01",
        end="2021-01-31",
        train_months=12,
        test_months=1,
        step_months=12,
        output_dir=tmp_path / "wf_out",
    )
    # The engine fabricates total_trades=99 but returns no trades; the canonical
    # computation must win over the stale engine-provided value.
    assert result["folds"][0]["is_stats"]["total_trades"] == 0
    assert result["folds"][0]["oos_stats"]["total_trades"] == 0
    assert "sharpe_ratio" in result["folds"][0]["is_stats"]
class TestWindowBuilderGuards:
    """Mutation hardening: fold-builder guards and canonical metric keys."""

    def test_empty_window_set_raises(self):
        """A range too short for a single fold must fail loudly.

        Kills the mutant that removed the empty-windows guard: an empty fold
        list would silently produce a payload with fold_count 0.
        """
        from runner.walkforward import _build_windows

        with pytest.raises(ValueError, match="No walk-forward folds"):
            _build_windows(
                start="2024-01-01",
                end="2024-02-01",
                train_months=12,
                test_months=3,
                step_months=1,
            )

    def test_overlapping_oos_steps_are_rejected(self):
        from runner.walkforward import _build_windows

        with pytest.raises(ValueError, match="overlapping OOS folds"):
            _build_windows(
                start="2024-01-01",
                end="2026-01-01",
                train_months=1,
                test_months=2,
                step_months=1,
            )

    def test_is_sharpe_reads_canonical_sharpe_ratio_key(self):
        """Fold metrics must read the canonical sharpe_ratio first.

        Kills the mutant that reads the non-canonical 'sharpe' alias first:
        when a stats dict carries both, the canonical key must win (F15
        merge-order semantics at the metric level).
        """
        from runner.walkforward import _metric

        stats = {"sharpe_ratio": 1.5, "sharpe": 99.0}
        assert _metric(stats, "sharpe_ratio", "sharpe") == 1.5


class _SparseOosEngine(_FakeEngine):
    """Engine whose OOS runs emit only 5 daily equity observations (#133)."""

    default_signal_exit_fill = "next_open"

    def run(
        self, config: BacktestConfig, strategy_path: str, progress_callback=None
    ) -> BacktestResult:
        self.configs.append(config)
        is_oos = len(self.configs) % 2 == 0
        points = 5 if is_oos else 30
        timestamps = pd.date_range(config.start_date, config.end_date, periods=points)
        equity = config.initial_capital
        equities = []
        for index in range(points):
            if index > 0:
                equity *= 1.001 if is_oos else 1.005
            equities.append(equity)
        curve = [
            EquityPoint(time=timestamp.isoformat(), equity=value)
            for timestamp, value in zip(timestamps, equities, strict=True)
        ]
        return _fake_result(
            config,
            strategy_path,
            len(self.configs),
            curve,
            {
                "sharpe_ratio": 0.4 if is_oos else 1.4,
                "max_drawdown_pct": -0.05,
                "total_trades": 1,
            },
        )


def test_walkforward_marks_short_oos_window_insufficient(tmp_path: Path) -> None:
    """#133: OOS folds below 20 daily observations are flagged, not scored."""
    engine = _SparseOosEngine()
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=engine,
        symbols=["SPY"],
        timeframe="1d",
        start="2020-01-01",
        end="2021-06-30",
        train_months=12,
        test_months=1,
        step_months=6,
        output_dir=tmp_path / "walkforward_results",
    )

    assert result["oos_status"] == "insufficient_oos_bars"
    assert result["config"]["min_oos_daily_observations"] == 20
    for fold in result["folds"]:
        assert fold["oos_status"] == "insufficient_oos_bars"
        assert fold["oos_daily_observations"] == 5
        assert fold["oos_sharpe"] is None
        assert fold["oos_max_drawdown"] is None
    # Insufficient folds contribute nothing to the aggregate.
    assert result["summary"]["avg_oos_sharpe"] is None
    assert result["summary"]["aggregate_oos_sharpe"] is None
    assert result["summary"]["n_profitable_folds"] == 0


#: Spelled out rather than imported, so dropping a key from the production set fails here.
_WITHHELD_OOS_KEYS = {
    "sharpe_ratio",
    "sharpe",
    "sortino_ratio",
    "sortino",
    "calmar_ratio",
    "calmar",
    "max_drawdown_pct",
    "max_drawdown",
    "psr",
}


class _SparseOosEngineWithRiskMetrics(_SparseOosEngine):
    """Sparse OOS engine whose stats carry every risk metric that must be withheld."""

    default_signal_exit_fill = "next_open"

    def run(
        self, config: BacktestConfig, strategy_path: str, progress_callback=None
    ) -> BacktestResult:
        result = super().run(config, strategy_path, progress_callback)
        result.stats = {**result.stats, **dict.fromkeys(_WITHHELD_OOS_KEYS, 0.9)}
        return result


def test_walkforward_withholds_every_risk_metric_the_optimizer_withholds(
    tmp_path: Path,
) -> None:
    """#133: an undersized OOS fold must not leak PSR/DSR through ``oos_stats``.

    The walk-forward fold and the optimizer's final holdout drop the same
    risk-adjusted ratios: a PSR measured on five daily observations reads as a
    measured verdict while it is noise.
    """
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=_SparseOosEngineWithRiskMetrics(),
        symbols=["SPY"],
        timeframe="1d",
        start="2020-01-01",
        end="2021-06-30",
        train_months=12,
        test_months=1,
        step_months=6,
        output_dir=tmp_path / "walkforward_results",
    )

    for fold in result["folds"]:
        assert fold["oos_status"] == "insufficient_oos_bars"
        assert not _WITHHELD_OOS_KEYS & fold["oos_stats"].keys()
        assert "total_trades" in fold["oos_stats"]


_FLAGGED_OOS_KEYS = [
    "cagr",
    "max_drawdown_duration",
    "max_drawdown_realized_pct",
    "p_value",
]


@pytest.mark.parametrize("minimum,expected", [(20, _FLAGGED_OOS_KEYS), (5, [])])
def test_walkforward_names_the_unreliable_stats_of_a_short_oos_fold(
    tmp_path: Path, minimum: int, expected: list[str]
) -> None:
    """#695: the values stay readable; the fold says which ones not to trust."""
    result = wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=_SparseOosEngine(),
        symbols=["SPY"],
        timeframe="1d",
        start="2020-01-01",
        end="2021-06-30",
        train_months=12,
        test_months=1,
        step_months=6,
        min_oos_daily_observations=minimum,
        output_dir=tmp_path / "walkforward_results",
    )

    assert result["folds"]
    for fold in result["folds"]:
        assert fold["oos_short_sample_metrics"] == expected
        assert fold["oos_stats"].keys() >= set(_FLAGGED_OOS_KEYS)


# ─── #431: per-run rule sets ────────────────────────────────────────────────

_WF_RULES = {"loss_breaker": {"daily_loss_fraction": 0.03}}


class _RuledFakeEngine(_FakeEngine):
    supports_rules = True
    supported_rule_names = frozenset({"broker_volume", "loss_breaker"})
    default_signal_exit_fill = "next_open"


def _ruled_walkforward(tmp_path: Path, engine: Any, rules: Any) -> dict:
    return wf_module.run_walkforward(
        strategy="strategies/example.py",
        engine=engine,
        engine_name="native",
        symbols=["SPY"],
        timeframe="1d",
        start="2020-01-01",
        end="2021-10-01",
        train_months=12,
        test_months=3,
        step_months=3,
        output_dir=tmp_path / "walkforward_results",
        rules=rules,
    )


def test_every_train_and_test_fold_applies_the_rule_set(tmp_path: Path) -> None:
    from runner.engines.rules import canonical_rule_set

    engine = _RuledFakeEngine()
    result = _ruled_walkforward(tmp_path, engine, _WF_RULES)

    assert len(engine.configs) == 6
    for config in engine.configs:
        assert config.rules is not None
        assert config.rules.loss_breaker.daily_loss_fraction == 0.03
    assert result["config"]["rules"] == canonical_rule_set(_WF_RULES)


@pytest.mark.parametrize("rules", [None, {}])
def test_a_rule_free_walkforward_is_unchanged(tmp_path: Path, rules: Any) -> None:
    engine = _RuledFakeEngine()
    result = _ruled_walkforward(tmp_path, engine, rules)

    assert all(config.rules is None for config in engine.configs)
    assert "rules" not in result["config"]


def test_walkforward_refuses_rules_its_engine_cannot_apply(
    tmp_path: Path, monkeypatch
) -> None:
    """Refused up front: not a single fold is even routed.

    Spying on the router (not only on the engine) pins the up-front check
    itself — the per-fold builder would also raise, but only after a fold
    started, and a later change making fold failures non-fatal would turn
    that into silent rule-free folds.
    """
    routed: list = []
    monkeypatch.setattr(
        wf_module,
        "route_window_config",
        lambda *args, **kwargs: routed.append(kwargs) or pytest.fail("a fold was routed"),
    )
    engine = _FakeEngine()  # no ``supports_rules``
    with pytest.raises(ValueError, match="does not apply backtest rules"):
        _ruled_walkforward(tmp_path, engine, _WF_RULES)
    assert routed == [], "no fold may be routed under a refused rule set"
    assert engine.configs == [], "no fold may run rule-free under a ruled request"


def test_portfolio_walkforward_refuses_a_rule_set(tmp_path: Path, monkeypatch) -> None:
    """It re-weights stored backtests; it has no engine run to apply rules to."""

    def fail_if_called(**_kwargs):
        raise AssertionError("portfolio optimisation must not run under refused rules")

    monkeypatch.setattr(wf_module, "optimize_portfolio_allocation", fail_if_called)
    with pytest.raises(ValueError, match="cannot apply backtest rules"):
        wf_module.run_walkforward(
            backtest_ids=["bt-1", "bt-2"],
            output_dir=tmp_path / "walkforward_results",
            rules=_WF_RULES,
        )
