"""Tests for portfolio optimizer OOS (Out-of-Sample) validation feature."""

import warnings

import numpy as np
import optuna
import pytest

import shared.backtest_store as _backtest_store
from runner.portfolio_optimizer import (
    OOS_RISK_METRIC_KEYS,
    StrategyEquityPoint,
    _align_equity_curves,
    _build_objective,
    _build_optimization_result,
    _compute_correlation_matrix,
    _compute_oos_metrics,
    _equity_points_from_result,
    _is_date_only_end,
    _normalize_equity_matrix,
    _normalize_weights,
    _optimize_portfolio_curves,
    _parse_time_to_ts,
    _period_percentage_returns,
    _persist_optimization_result,
    _point_time_iso,
    _portfolio_sharpe_from_weights,
    _split_equity_curves_by_boundaries,
    _split_equity_curves_by_time,
    _validate_portfolio_optimizer_arguments,
    _weighted_correlation_penalty,
    daily_observation_count,
    optimize_portfolio_allocation,
    short_sample_metrics,
    withhold_oos_risk_metrics,
)
from runner.stats import compute_stats
from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade, TradeExit


def test_normalize_equity_matrix_uses_each_strategy_baseline() -> None:
    matrix = np.array([[100.0, 1000.0], [110.0, 1000.0]])

    normalized = _normalize_equity_matrix(matrix)

    assert normalized == pytest.approx(np.array([[1.0, 1.0], [1.1, 1.0]]))


def test_normalize_weights_sums_to_one() -> None:
    """Every optimized allocation must be a distribution, not a raw score vector.

    The weights are the persisted allocation a promotion decision is read
    against, so a vector that does not sum to 1.0 would silently restate the
    exposure the artifact claims.
    """
    weights = _normalize_weights(np.array([2.0, 1.0, 1.0]))

    assert weights == pytest.approx(np.array([0.5, 0.25, 0.25]))
    assert float(weights.sum()) == pytest.approx(1.0)

    single = _normalize_weights(np.array([7.0]))

    assert single == pytest.approx(np.array([1.0]))


def test_normalize_weights_prunes_degenerate_trials_instead_of_equal_weighting() -> None:
    """Zero / non-finite sums raise; they are never promoted to equal-weight.

    A degenerate trial used to fall back to equal-weight, which let a trial
    carrying no allocation information win the optimisation (#87).
    """
    for degenerate in (
        np.zeros(3),
        np.array([0.0, 0.0]),
        np.array([np.nan, 1.0, 1.0]),
        np.array([np.inf, 1.0]),
        np.array([-1.0, -2.0]),
    ):
        with pytest.raises(ValueError, match=r"[Dd]egenerate|Non-finite"):
            _normalize_weights(degenerate)


def test_strategy_equity_point_creation() -> None:
    """Test basic equity point creation."""
    pt = StrategyEquityPoint(time=1700000000, equity=100000.0)
    assert pt.time == 1700000000
    assert pt.equity == 100000.0


def test_parse_time_to_ts_unix() -> None:
    """Test parsing Unix timestamp."""
    ts = _parse_time_to_ts(1700000000)
    assert ts == 1700000000.0


def test_parse_time_to_ts_iso() -> None:
    """Test parsing ISO format datetime."""
    ts = _parse_time_to_ts("2024-01-01T00:00:00Z")
    # Should be around Jan 1 2024 (inclusive check)
    assert 1704067200 <= ts <= 1704153600


def test_split_equity_curves_no_test_period() -> None:
    """Test that None test_months returns original curves."""
    curves = [
        [StrategyEquityPoint(time=1, equity=100.0)],
        [StrategyEquityPoint(time=1, equity=100.0)],
    ]
    train, test = _split_equity_curves_by_time(curves, train_months=12, test_months=None)
    assert len(train) == 2
    assert len(test) == 0


def test_split_equity_curves_basic() -> None:
    """Test basic time-based split."""
    # Create curves spanning 18 months
    # Test period: last 3 months (months 15-18)
    # Train period: first 15 months (months 1-15)
    seconds_per_month = 30 * 24 * 60 * 60

    # Create timestamps 1-18 months apart
    all_times = [1000 + i * seconds_per_month for i in range(18)]

    curves = [
        [StrategyEquityPoint(time=t, equity=100.0 + idx) for idx, t in enumerate(all_times)],
    ]

    train_curves, test_curves = _split_equity_curves_by_time(
        curves, train_months=12, test_months=3
    )

    # Test period = last 3 months from end (max - 3 months = month 14)
    # train_end_ts = min + 12 months = month 12
    # With 18 points (months 0-17):
    #   train gets months 0-11 = 12 points (ts < month 12)
    #   gap: months 12-13 = 2 points (excluded)
    #   test gets months 14-17 = 4 points (ts >= month 14)
    assert len(test_curves[0]) == 4  # Last 4 points (month 14-17)
    assert len(train_curves[0]) == 12  # First 12 points (month 0-11)


def test_split_equity_curves_explicit_boundaries_preserve_purged_windows() -> None:
    curves = [
        [
            StrategyEquityPoint(time=1704067200, equity=100.0),
            StrategyEquityPoint(time=1704153600, equity=101.0),
            StrategyEquityPoint(time=1704240000, equity=102.0),
            StrategyEquityPoint(time=1704326400, equity=103.0),
        ],
        [
            StrategyEquityPoint(time=1704067200, equity=200.0),
            StrategyEquityPoint(time=1704153600, equity=201.0),
            StrategyEquityPoint(time=1704240000, equity=202.0),
            StrategyEquityPoint(time=1704326400, equity=203.0),
        ],
    ]

    train, test = _split_equity_curves_by_boundaries(
        curves,
        train_start="2024-01-01",
        train_end="2024-01-02",
        test_start="2024-01-03",
        test_end="2024-01-04",
    )

    assert [point.time for point in train[0]] == [1704067200, 1704153600]
    assert [point.time for point in test[0]] == [1704240000, 1704326400]
    assert [point.time for point in train[1]] == [1704067200, 1704153600]
    assert [point.time for point in test[1]] == [1704240000, 1704326400]


def test_split_equity_curves_rejects_unordered_explicit_boundaries() -> None:
    with pytest.raises(ValueError, match="ordered"):
        _split_equity_curves_by_boundaries(
            [[StrategyEquityPoint(time=1704067200, equity=100.0)]],
            train_start="2024-01-03",
            train_end="2024-01-01",
            test_start="2024-01-02",
            test_end="2024-01-04",
        )


def test_period_percentage_returns_uses_equity_ratios() -> None:
    returns = _period_percentage_returns(
        np.array([[100.0, 50.0], [110.0, 55.0], [121.0, 60.5]])
    )

    assert np.allclose(returns, [[0.1, 0.1], [0.1, 0.1]])


def test_split_equity_curves_empty() -> None:
    """Test handling of empty curves."""
    train, test = _split_equity_curves_by_time([], train_months=12, test_months=3)
    assert train == []
    assert test == []


def test_optimize_portfolio_allocation_returns_oos_sharpe_with_test_months(
    monkeypatch,
    tmp_path,
) -> None:
    """OOS metrics are returned when test_months is provided."""
    # Create mock equity curves spanning 18 months for each strategy.
    # #133: OOS needs >=20 distinct DAILY observations, so points are
    # daily-spaced (540 points ~= 18 months).
    seconds_per_day = 24 * 60 * 60
    base_ts = 1700000000  # Starting timestamp

    # Strategy 1: Steady growth (for train period) with different growth in test period
    strategy1_points = []
    for i in range(540):
        ts = base_ts + i * seconds_per_day
        equity = 100000.0 + i * 10  # Steady growth
        strategy1_points.append(StrategyEquityPoint(time=ts, equity=equity))

    # Strategy 2: Opposite pattern (for diversification)
    strategy2_points = []
    for i in range(540):
        ts = base_ts + i * seconds_per_day
        equity = 100000.0 + i * 5  # Slower growth
        strategy2_points.append(StrategyEquityPoint(time=ts, equity=equity))

    # Mock the _load_strategy_equity function to return our mock curves
    call_count = [0]

    def mock_load(backtest_id: str) -> list[StrategyEquityPoint]:
        call_count[0] += 1
        if call_count[0] == 1:
            return strategy1_points
        return strategy2_points

    import runner.portfolio_optimizer as po_module

    monkeypatch.setattr(po_module, "_load_strategy_equity", mock_load)

    # Monkeypatch the output directory to use tmp_path
    monkeypatch.setattr(po_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")

    # Call optimize_portfolio_allocation with test_months to trigger OOS split
    result = optimize_portfolio_allocation(
        backtest_ids=["strat1", "strat2"],
        target_sharpe=1.5,
        n_trials=10,  # Small number for fast test
        test_months=3,  # Last 3 months for OOS testing
    )

    # Verify result structure
    assert "status" not in result or result.get("status") != "error", (
        f"Optimization failed: {result}"
    )
    assert "weights" in result
    assert "sharpe" in result
    assert len(result["weights"]) == 2

    # Verify OOS metrics are present when test_months is provided
    assert "oos_sharpe" in result, "oos_sharpe should be present when test_months is provided"
    assert "oos_max_drawdown" in result, (
        "oos_max_drawdown should be present when test_months is provided"
    )
    assert "oos_split" in result
    assert result["oos_split"]["train_months"] is None  # train_months was None
    assert result["oos_split"]["test_months"] == 3

    # Verify oos_sharpe is a valid number
    assert isinstance(result["oos_sharpe"], (int, float))
    assert not np.isnan(result["oos_sharpe"])


def test_optimize_portfolio_allocation_no_oos_without_test_months(monkeypatch, tmp_path) -> None:
    """Test that optimize_portfolio_allocation does NOT return oos_sharpe without test_months."""
    seconds_per_month = 30 * 24 * 60 * 60
    base_ts = 1700000000

    strategy1_points = [
        StrategyEquityPoint(time=base_ts + i * seconds_per_month, equity=100000.0 + i * 1000)
        for i in range(12)
    ]
    strategy2_points = [
        StrategyEquityPoint(time=base_ts + i * seconds_per_month, equity=100000.0 + i * 500)
        for i in range(12)
    ]

    call_count = [0]

    def mock_load(backtest_id: str) -> list[StrategyEquityPoint]:
        call_count[0] += 1
        return strategy1_points if call_count[0] == 1 else strategy2_points

    import runner.portfolio_optimizer as po_module

    monkeypatch.setattr(po_module, "_load_strategy_equity", mock_load)
    monkeypatch.setattr(po_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")

    result = optimize_portfolio_allocation(
        backtest_ids=["strat1", "strat2"],
        target_sharpe=1.5,
        n_trials=10,
        test_months=None,  # No OOS split
    )

    # Verify basic structure still works
    assert "status" not in result or result.get("status") != "error"
    assert "weights" in result
    assert "sharpe" in result

    # Verify OOS metrics are NOT present when test_months is None
    assert "oos_sharpe" not in result, "oos_sharpe should NOT be present when test_months is None"
    assert "oos_max_drawdown" not in result
    assert "oos_split" not in result


def test_split_equity_curves_with_train_months() -> None:
    """Test that train_months correctly limits training period from start.

    The function accepts train_months only when a test period creates an OOS
    split. This test documents that current behavior.
    """
    seconds_per_month = 30 * 24 * 60 * 60
    base_ts = 1700000000

    # Create 18 months of data
    all_times = [base_ts + i * seconds_per_month for i in range(18)]

    curves = [
        [StrategyEquityPoint(time=t, equity=100.0 + idx) for idx, t in enumerate(all_times)],
    ]

    train_curves, test_curves = _split_equity_curves_by_time(
        curves, train_months=12, test_months=6
    )

    # Current behavior: train_months is reserved but not yet implemented
    # Split is done by test_months only: last ~6 months go to test (boundary inclusive)
    # With 18 points and 6 months per point, the split at max - 6months includes boundary
    # So we expect 11 train and 7 test points
    assert len(test_curves[0]) == 7  # Last ~7 points (boundary inclusive)
    assert len(train_curves[0]) == 11  # First 11 points (train_months currently ignored)
    # TODO: When implementing train_months, the split should be: 12 train, 3 gap, 3 test


def test_split_equity_curves_single_curve() -> None:
    """Test splitting a single strategy curve."""
    seconds_per_month = 30 * 24 * 60 * 60
    base_ts = 1700000000

    curve = [StrategyEquityPoint(time=base_ts + i * seconds_per_month, equity=100.0 + i)
             for i in range(12)]

    _train_curves, test_curves = _split_equity_curves_by_time(
        [curve], train_months=None, test_months=3
    )

    # With test_months=3, last ~3 months should be in test
    assert len(test_curves) == 1
    assert len(test_curves[0]) > 0  # Some points in test period


def test_split_equity_curves_zero_test_months() -> None:
    """Test that zero test_months returns empty test curves."""
    curves = [
        [StrategyEquityPoint(time=1, equity=100.0)],
        [StrategyEquityPoint(time=2, equity=100.0)],
    ]
    _train, test = _split_equity_curves_by_time(curves, train_months=12, test_months=0)
    assert len(test) == 0


def test_align_equity_curves_empty() -> None:
    """Test aligning empty equity curves."""
    result = _align_equity_curves([])
    assert result.shape == (0, 0)


def test_align_equity_curves_single_strategy() -> None:
    """Test aligning a single strategy equity curve."""
    curves = [
        [StrategyEquityPoint(time=1, equity=100.0),
         StrategyEquityPoint(time=2, equity=101.0),
         StrategyEquityPoint(time=3, equity=102.0)],
    ]
    result = _align_equity_curves(curves)
    assert result.shape == (3, 1)
    assert result[0, 0] == 100.0
    assert result[1, 0] == 101.0
    assert result[2, 0] == 102.0


def test_align_equity_curves_multiple_strategies() -> None:
    """Alignment is restricted to the common overlap window of all strategies."""
    curves = [
        [StrategyEquityPoint(time=1, equity=100.0),
         StrategyEquityPoint(time=2, equity=101.0)],
        [StrategyEquityPoint(time=1, equity=50.0),
         StrategyEquityPoint(time=2, equity=55.0),
         StrategyEquityPoint(time=3, equity=60.0)],  # Extends past strategy 0
    ]
    result = _align_equity_curves(curves)
    # Overlap window is [1, 2]; time=3 (only strategy 1 has it) is excluded so no
    # synthetic flat is invented for strategy 0.
    assert result.shape == (2, 2)
    assert result[0, 0] == 100.0
    assert result[1, 0] == 101.0
    assert result[0, 1] == 50.0
    assert result[1, 1] == 55.0


def test_align_equity_curves_no_synthetic_pre_inception() -> None:
    """A late-starting strategy must not get synthetic pre-inception flats."""
    curves = [
        [StrategyEquityPoint(time=1, equity=100.0),
         StrategyEquityPoint(time=2, equity=110.0),
         StrategyEquityPoint(time=3, equity=120.0)],
        # Starts at time=2, so the common window is [2, 3].
        [StrategyEquityPoint(time=2, equity=50.0),
         StrategyEquityPoint(time=3, equity=55.0)],
    ]
    result = _align_equity_curves(curves)
    assert result.shape == (2, 2)
    # No row for time=1 where strategy 1 had no data (would have been a flat 50.0).
    assert result[0, 1] == 50.0
    assert result[1, 1] == 55.0


def test_align_equity_curves_no_overlap_returns_empty() -> None:
    """Strategies that never overlap in time yield an empty alignment."""
    curves = [
        [StrategyEquityPoint(time=1, equity=100.0),
         StrategyEquityPoint(time=2, equity=101.0)],
        [StrategyEquityPoint(time=10, equity=50.0),
         StrategyEquityPoint(time=11, equity=55.0)],
    ]
    result = _align_equity_curves(curves)
    assert result.size == 0


def test_build_optimization_result_rejects_an_unweighted_backtest() -> None:
    """A backtest with no weight must fail here, not inherit the next one's.

    The persisted artifact pairs ids and weights by ``strict=True``: dropping the
    strictness truncated the zip, publishing a mapping that quietly omits a
    backtest while the ids still line up with the other numbers.
    """
    with pytest.raises(ValueError, match=r"shorter"):
        _build_optimization_result(
            backtest_ids=["bt-a", "bt-b"],
            best_weights=np.array([0.5]),
            sharpe=1.0,
            max_drawdown=0.1,
            correlation_matrix=np.eye(2),
            n_trials=2,
            train_months=3,
            test_months=1,
            oos_metrics=(1.0, 0.01),
        )


def test_normalize_weights_normal_case() -> None:
    from runner.portfolio_optimizer import _normalize_weights

    weights = _normalize_weights(np.array([1.0, 3.0]))
    assert np.allclose(weights, [0.25, 0.75])


def test_objective_penalizes_positive_correlation() -> None:
    """Highly correlated strategies must score worse than diversified ones.

    Regression guard for the production objective: positive correlation is
    penalized through the weight-dependent diversification term.
    """

    seconds_per_day = 24 * 60 * 60
    base = 1700000000
    n = 40

    # Identical-Sharpe building block (steady up-drift with small noise).
    def make_curve(start: float, signs: list[int]) -> list[StrategyEquityPoint]:
        pts = []
        eq = start
        for i in range(n):
            eq += 100.0 + signs[i % len(signs)]
            pts.append(StrategyEquityPoint(time=base + i * seconds_per_day, equity=eq))
        return pts

    pos_a = make_curve(100000.0, [10, -10])
    pos_b = make_curve(100000.0, [10, -10])  # perfectly correlated with pos_a
    neg_a = make_curve(100000.0, [10, -10])
    neg_b = make_curve(100000.0, [-10, 10])  # anti-correlated with neg_a

    weights = np.array([0.5, 0.5])

    def score(c1, c2):
        matrix = _align_equity_curves([c1, c2])
        returns = _period_percentage_returns(matrix)
        sharpe, max_dd = _portfolio_sharpe_from_weights(weights, matrix)
        corr = _compute_correlation_matrix(returns)
        return sharpe - (5.0 * _weighted_correlation_penalty(weights, corr)) - (
            3.0 * max(0.0, max_dd - 0.3)
        )

    assert score(neg_a, neg_b) > score(pos_a, pos_b)


def test_compute_correlation_matrix_single_strategy() -> None:
    """Test correlation matrix for single strategy returns identity matrix."""
    returns = np.array([[0.01], [0.02], [0.01]])
    corr = _compute_correlation_matrix(returns)
    assert corr.shape == (1, 1)
    assert corr[0, 0] == 1.0


def test_compute_correlation_matrix_multiple_strategies() -> None:
    """Test correlation matrix for multiple strategies."""
    returns = np.array([[0.01, 0.02], [0.02, 0.01], [0.01, 0.03]])
    corr = _compute_correlation_matrix(returns)
    assert corr.shape == (2, 2)
    # Diagonal should be 1.0 (use np.isclose for floating point)
    assert np.isclose(corr[0, 0], 1.0)
    assert np.isclose(corr[1, 1], 1.0)


def test_a_flat_component_correlates_with_itself_and_with_nothing_else() -> None:
    """A component without a trade has no defined correlation; its own diagonal is still 1."""
    returns = np.array([[0.0, 0.02, 0.01], [0.0, 0.01, 0.02], [0.0, 0.03, 0.01]])

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        corr = _compute_correlation_matrix(returns)

    assert np.array_equal(np.diag(corr), np.ones(3))
    assert corr[0, 1] == corr[0, 2] == corr[1, 0] == corr[2, 0] == 0.0
    assert corr[1, 2] == pytest.approx(np.corrcoef(returns[:, 1], returns[:, 2])[0, 1])


def test_the_weight_search_gives_a_flat_component_no_bonus() -> None:
    """Holding a component that never traded must not outrank a profitable one."""
    moves = [0.010, -0.006, 0.004, -0.007] * 10
    winner = 100_000.0 * np.cumprod([1.0, *(1.0 + move for move in moves)])
    matrix = np.column_stack([np.full(len(winner), 100_000.0), winner])
    objective = _build_objective(["flat", "winner"], matrix, _period_percentage_returns(matrix))

    def score(flat: float, traded: float) -> float:
        trial = optuna.trial.FixedTrial({"weight_0": flat, "weight_1": traded})
        return -objective(trial)

    assert score(1.0, 0.0) == 0.0
    assert score(0.0, 1.0) > 0.0


def test_portfolio_sharpe_from_weights_empty() -> None:
    """Test Sharpe calculation with empty equity matrix."""
    sharpe, max_dd = _portfolio_sharpe_from_weights(np.array([]), np.array([]).reshape(0, 0))
    assert sharpe == 0.0
    assert max_dd == 1.0  # Default drawdown


def test_portfolio_sharpe_from_weights_single_row_is_neutral() -> None:
    """A single equity observation cannot produce a finite return series."""
    sharpe, max_dd = _portfolio_sharpe_from_weights(
        np.array([0.5, 0.5]),
        np.array([[100.0, 50.0]]),
    )

    assert sharpe == 0.0
    assert max_dd == 1.0


def test_compute_oos_metrics_rejects_single_timestamp() -> None:
    """OOS metrics require at least two common timestamps."""
    test_curves = [
        [StrategyEquityPoint(time=1, equity=100.0)],
        [StrategyEquityPoint(time=1, equity=50.0)],
    ]

    assert _compute_oos_metrics(test_curves, np.array([0.5, 0.5])) == (None, None)


def test_portfolio_sharpe_from_weights_positive() -> None:
    """Test Sharpe calculation with positive returns."""
    # Create equity curve with steady positive growth
    equity_matrix = np.array([[100.0, 50.0], [105.0, 52.0], [110.0, 55.0], [115.0, 60.0]])
    weights = np.array([0.5, 0.5])

    sharpe, max_dd = _portfolio_sharpe_from_weights(weights, equity_matrix)

    # Should have positive Sharpe for positive trend
    assert isinstance(sharpe, float)
    assert isinstance(max_dd, float)
    assert max_dd >= 0.0


def test_portfolio_sharpe_from_weights_unequal_weights() -> None:
    """Test Sharpe calculation with unequal weights biases toward higher strategy."""
    # Strategy 1 grows faster
    equity_matrix = np.array([[100.0, 50.0], [110.0, 52.0], [121.0, 53.0]])
    weights_high = np.array([0.9, 0.1])
    weights_low = np.array([0.1, 0.9])

    sharpe_high, _ = _portfolio_sharpe_from_weights(weights_high, equity_matrix)
    sharpe_low, _ = _portfolio_sharpe_from_weights(weights_low, equity_matrix)

    # Higher weight on faster-growing strategy should yield higher Sharpe
    assert sharpe_high > sharpe_low


def test_optimize_portfolio_allocation_handles_all_failed_trials(
    monkeypatch,
) -> None:
    """All failed Optuna trials produce a structured error instead of raising."""
    points = [
        StrategyEquityPoint(time=index, equity=100.0 + index)
        for index in range(10)
    ]

    import runner.portfolio_optimizer as po_module

    class FailedTrial:
        state = po_module.optuna.trial.TrialState.FAIL

    class FailedStudy:
        trials = [FailedTrial()]

        def get_trials(self, *, states=None, **_kwargs):
            if states is None:
                return self.trials
            return [trial for trial in self.trials if trial.state in states]

    monkeypatch.setattr(po_module, "_load_strategy_equity", lambda _backtest_id: points)
    monkeypatch.setattr(
        po_module,
        "_run_optimization",
        lambda _objective, _n_trials, _progress_callback: FailedStudy(),
    )

    result = optimize_portfolio_allocation(
        backtest_ids=["strategy_1", "strategy_2"],
        n_trials=1,
    )

    assert result == {
        "status": "error",
        "message": "No optimization trial completed successfully",
        "backtest_ids": ["strategy_1", "strategy_2"],
    }


def test_persist_optimization_result_rejects_path_outside_directory(
    monkeypatch,
    tmp_path,
) -> None:
    """Persistence refuses paths outside the configured optimization directory."""
    import runner.portfolio_optimizer as po_module

    monkeypatch.setattr(po_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")

    with np.testing.assert_raises(ValueError):
        _persist_optimization_result({}, tmp_path / "outside.json")

    assert not (tmp_path / "outside.json").exists()


def test_portfolio_optimizer_with_train_months_oos_split(monkeypatch, tmp_path) -> None:
    """Test that train_months creates proper IS/OOS split for walk-forward validation.

    This test demonstrates the intended walk-forward workflow where:
    - Training (IS) uses first N months
    - Testing (OOS) uses last M months
    - This prevents overfitting and validates strategy robustness.
    """
    # #133: daily-spaced points so the OOS holdout clears the 20-daily-
    # observation minimum (720 points ~= 24 months).
    seconds_per_day = 24 * 60 * 60
    base_ts = 1700000000

    # Create 24 months of data (2 years)
    strategy1_points = [
        StrategyEquityPoint(time=base_ts + i * seconds_per_day, equity=100000.0 + i * 10)
        for i in range(720)
    ]
    strategy2_points = [
        StrategyEquityPoint(time=base_ts + i * seconds_per_day, equity=100000.0 + i * 6)
        for i in range(720)
    ]

    # Mock load function
    call_count = [0]

    def mock_load(backtest_id: str) -> list[StrategyEquityPoint]:
        call_count[0] += 1
        return strategy1_points if call_count[0] == 1 else strategy2_points

    import runner.portfolio_optimizer as po_module

    monkeypatch.setattr(po_module, "_load_strategy_equity", mock_load)
    monkeypatch.setattr(po_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")

    # Run optimizer with OOS split: 18 months train, 6 months test
    result = optimize_portfolio_allocation(
        backtest_ids=["strategy_1", "strategy_2"],
        n_trials=5,
        test_months=6,
    )

    # Verify OOS metrics are captured
    assert "oos_sharpe" in result
    assert "oos_split" in result
    assert result["oos_split"]["test_months"] == 6
    # Verify both IS and OOS curves were processed
    assert "sharpe" in result  # In-sample Sharpe


def test_load_strategy_equity_reads_sqlite_first(isolated_db_sandbox) -> None:
    """Portfolio optimizer should read canonical SQLite backtest results."""
    import runner.portfolio_optimizer as po_module

    _database_module, _engine, _data_dir = isolated_db_sandbox

    _backtest_store.save_result_to_sqlite(
        BacktestResult(
            meta=BacktestMeta(
                id="sqlite_equity_source",
                created_at="2026-06-23T00:00:00+00:00",
                engine="native",
                strategies=["sqlite_strategy"],
                backtest_start="2024-01-01",
                backtest_end="2024-01-03",
                data={"symbols": ["SPY"], "timeframes": ["1d"]},
            ),
            trades=[],
            equity_curve=[
                EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100000.0),
                EquityPoint(time="2024-01-02T00:00:00+00:00", equity=101000.0),
            ],
            stats={},
        )
    )

    points = po_module._load_strategy_equity("sqlite_equity_source")

    assert [point.equity for point in points] == [100000.0, 101000.0]
    assert points[0].time == 1704067200


@pytest.mark.parametrize("window", [{}, {"start_date": "2024-01-05"}])
@pytest.mark.parametrize(
    "gated_meta",
    [
        {"rules": {"loss_breaker": {"SYM": {"enabled": True, "daily_loss_fraction": 0.05}}}},
        {"rules_config": {"loss_breaker": {"daily_loss_fraction": 0.05}}},
    ],
    ids=["resolved-rule", "configured-rule"],
)
def test_optimize_portfolio_allocation_refuses_a_stored_loss_breaker_run(
    isolated_db_sandbox, gated_meta, window
) -> None:
    """#658: the stored curve was gated on its own, the combined account never is."""
    import runner.portfolio_optimizer as po_module

    for backtest_id, rules_meta in (
        ("plain", {"rules": {"broker_volume": {"SYM": {}}}, "rules_config": {"broker_volume": {}}}),
        ("gated", gated_meta),
    ):
        _backtest_store.save_result_to_sqlite(
            BacktestResult(
                meta=BacktestMeta(
                    id=backtest_id,
                    created_at="2026-01-01T00:00:00+00:00",
                    engine="native",
                    strategies=[backtest_id],
                    backtest_start="2024-01-01",
                    backtest_end="2024-01-28",
                    data={"symbols": ["SYM"], "timeframes": ["1d"], **rules_meta},
                ),
                trades=[],
                equity_curve=[
                    EquityPoint(time=f"2024-01-{day:02d}T00:00:00+00:00", equity=1000.0 + day)
                    for day in range(1, 29)
                ],
            )
        )

    assert po_module._load_strategy_equity("plain")
    with pytest.raises(ValueError, match=r"'gated' ran with rules\.loss_breaker"):
        po_module.optimize_portfolio_allocation(["plain", "gated"], n_trials=1, **window)


@pytest.mark.parametrize(
    ("rules_meta", "refusal"),
    [
        ({"rules_config": {"loss_breaker": {"enabled": False}}}, None),
        ({"rules": "garbage"}, r"Cannot tell whether backtest 'run' ran with rules\.loss_breaker"),
    ],
    ids=["disabled", "unreadable"],
)
def test_load_strategy_equity_reads_whether_the_loss_breaker_was_active(
    isolated_db_sandbox, rules_meta, refusal
) -> None:
    """#901: a disabled breaker gated nothing; unreadable rules are not "no breaker"."""
    import runner.portfolio_optimizer as po_module

    _backtest_store.save_result_to_sqlite(
        BacktestResult(
            meta=BacktestMeta(
                id="run",
                created_at="2026-01-01T00:00:00+00:00",
                engine="native",
                strategies=["run"],
                data={"symbols": ["SYM"], "timeframes": ["1d"], **rules_meta},
            ),
            trades=[],
            equity_curve=[EquityPoint(time="2024-01-01T00:00:00+00:00", equity=1000.0)],
        )
    )

    if refusal is None:
        assert po_module._load_strategy_equity("run")
    else:
        with pytest.raises(ValueError, match=refusal):
            po_module._load_strategy_equity("run")


def _job_spec(index: int):
    from runner.job import JobSpec

    return JobSpec.model_validate(
        {
            "version": 1,
            "strategy": f"strategy_{index}",
            "symbols": [f"SYM{index}"],
            "timeframes": ["1d"],
            "range": {"from": "2024-01-01", "to": "2024-02-01"},
            "data": {"source": "testsrc", "manifest_sha": "0" * 64},
            "fills": "bid_ask",
        }
    )


def _save_equity_result(path, *, strategy: str, start_equity: float) -> None:
    points = [
        EquityPoint(
            time=f"2024-01-{day:02d}T00:00:00+00:00",
            equity=start_equity + day,
        )
        for day in range(1, 29)
    ]
    BacktestResult(
        meta=BacktestMeta(
            id=strategy,
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=[strategy],
            backtest_start="2024-01-01",
            backtest_end="2024-01-28",
            data={"symbols": ["SYM"], "timeframes": ["1d"]},
        ),
        trades=[],
        equity_curve=points,
    ).save(path)


def test_optimize_portfolio_job_specs_runs_specs_and_uses_job_equity(
    monkeypatch, tmp_path
) -> None:
    """A portfolio job set is the spec/run_job path, not DB backtest ids."""
    from types import SimpleNamespace

    import runner.portfolio_optimizer as po_module

    result_a = tmp_path / "job_a" / "result.json"
    result_b = tmp_path / "job_b" / "result.json"
    result_a.parent.mkdir(parents=True)
    result_b.parent.mkdir(parents=True)
    _save_equity_result(result_a, strategy="strategy_a", start_equity=100000.0)
    _save_equity_result(result_b, strategy="strategy_b", start_equity=50000.0)

    run_calls = {}

    def fake_run_jobs(specs, out_dir, *, data_dir="", strategies_dir=None, max_workers=1):
        run_calls["specs"] = list(specs)
        run_calls["out_dir"] = out_dir
        run_calls["data_dir"] = data_dir
        run_calls["strategies_dir"] = strategies_dir
        return [
            SimpleNamespace(directory=tmp_path / "job_a", result_path=result_a),
            SimpleNamespace(directory=tmp_path / "job_b", result_path=result_b),
        ]

    class CompletedTrial:
        state = po_module.optuna.trial.TrialState.COMPLETE
        value = 0.0

    class FixedStudy:
        trials = [CompletedTrial()]
        best_trial = SimpleNamespace(params={"weight_0": 0.7, "weight_1": 0.3})

        def get_trials(self, *, states=None, **_kwargs):
            if states is None:
                return self.trials
            return [trial for trial in self.trials if trial.state in states]

    monkeypatch.setattr(po_module, "run_jobs", fake_run_jobs)
    monkeypatch.setattr(
        po_module, "_run_optimization", lambda *_args, **_kwargs: FixedStudy()
    )
    monkeypatch.setattr(po_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")

    spec_a = _job_spec(1)
    spec_b = _job_spec(2)
    result = po_module.optimize_portfolio_job_specs(
        [spec_a, spec_b],
        out_dir=tmp_path / "jobs",
        data_dir=tmp_path / "data",
        strategies_dir=tmp_path / "strategies",
        n_trials=1,
    )

    assert run_calls["specs"] == [spec_a, spec_b]
    assert run_calls["out_dir"] == tmp_path / "jobs"
    assert run_calls["data_dir"] == tmp_path / "data"
    assert run_calls["strategies_dir"] == tmp_path / "strategies"
    assert result["backtest_ids"] == ["job_a", "job_b"]
    assert result["weights"] == {"job_a": 0.7, "job_b": 0.3}
    assert result["job_out_dir"] == str(tmp_path / "jobs")


class TestIssue87Guards:
    """#87: per-trial penalty differentiates weights; OOS status persists."""

    def test_weighted_penalty_differentiates_concentration(self) -> None:
        from runner.portfolio_optimizer import _weighted_correlation_penalty

        corr = np.array([[1.0, 0.9], [0.9, 1.0]])
        concentrated = _weighted_correlation_penalty(np.array([1.0, 0.0]), corr)
        diversified = _weighted_correlation_penalty(np.array([0.5, 0.5]), corr)
        # Concentrated on one leg: no off-diagonal mass. Split across two
        # highly correlated legs: positive penalty.
        assert concentrated == 0.0
        assert diversified > 0.0

    def test_oos_status_present_without_request(self, tmp_path, monkeypatch) -> None:
        import runner.portfolio_optimizer as module

        curves = {
            "a": [StrategyEquityPoint(time=t, equity=100000.0 + t * 10.0) for t in range(20)],
            "b": [StrategyEquityPoint(time=t, equity=100000.0 + t * 5.0) for t in range(20)],
        }
        monkeypatch.setattr(module, "_load_strategy_equity", lambda bt_id: curves[bt_id])
        monkeypatch.setattr(module, "OPTIMIZATIONS_DIR", tmp_path)
        result = module.optimize_portfolio_allocation(["a", "b"], n_trials=2)
        assert result["oos_status"] == "no_oos_requested"
        assert "oos_sharpe" not in result


def test_optimization_result_records_actual_equity_window(monkeypatch, tmp_path) -> None:
    """The persisted result records the equity window the weight search
    actually used: ``train_months``/``test_months`` are relative to the
    curve's own span, so the artifact carries the measured first/last
    timestamps instead of only the requested months."""
    from datetime import datetime, timezone

    import runner.portfolio_optimizer as po_module

    seconds_per_day = 86_400
    base_ts = 1_700_000_000

    def _curve(slope: float) -> list[StrategyEquityPoint]:
        return [
            StrategyEquityPoint(
                time=base_ts + i * seconds_per_day,
                equity=100_000.0 + i * slope,
            )
            for i in range(400)
        ]

    curves = {"a": _curve(10.0), "b": _curve(5.0)}
    monkeypatch.setattr(
        po_module, "_load_strategy_equity", lambda bt_id: curves[bt_id]
    )
    monkeypatch.setattr(po_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")

    result = optimize_portfolio_allocation(["a", "b"], n_trials=2, test_months=3)

    def _iso(ts: int) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

    window = result["equity_window"]
    # 400 daily points; test_months=3 claims the last ~90 days, so the fit
    # window ends where the OOS window begins.
    assert window["fit_first"] == _iso(base_ts)
    assert window["fit_last"] == _iso(base_ts + 308 * seconds_per_day)
    assert window["oos_first"] == _iso(base_ts + 309 * seconds_per_day)
    assert window["oos_last"] == _iso(base_ts + 399 * seconds_per_day)


def test_equity_points_from_result_numeric_end_date_is_not_day_nudged() -> None:
    """A numeric-string ``end_date`` is a Unix timestamp, not a date-only
    ISO string — it must not get the inclusive-day nudge that would pull
    the following day's equity points into the window."""
    result = BacktestResult(
        meta=BacktestMeta(
            id="numeric_end",
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["s"],
        ),
        trades=[],
        equity_curve=[
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=1.0),
            EquityPoint(time="2024-01-01T12:00:00+00:00", equity=2.0),
        ],
    )
    # 1704067200 == 2024-01-01T00:00:00Z: the cutoff is exact, so the
    # noon point is out. With the bug the cutoff becomes ~2024-01-02 and
    # both points pass.
    points = _equity_points_from_result(result, end_date="1704067200")
    assert [point.equity for point in points] == [1.0]


def test_equity_points_from_result_date_only_end_includes_the_whole_day() -> None:
    """A date-only ``end_date`` is inclusive: every point on that day stays,
    the next day's first point does not."""
    result = BacktestResult(
        meta=BacktestMeta(
            id="date_only_end",
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["s"],
        ),
        trades=[],
        equity_curve=[
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=1.0),
            EquityPoint(time="2024-01-01T23:59:00+00:00", equity=2.0),
            EquityPoint(time="2024-01-02T00:00:00+00:00", equity=3.0),
        ],
    )
    points = _equity_points_from_result(result, end_date="2024-01-01")
    assert [point.equity for point in points] == [1.0, 2.0]


def test_equity_points_from_result_rejects_unparseable_boundary() -> None:
    """An unparseable ``start_date``/``end_date`` must raise, not silently
    become epoch (0.0) and filter the wrong side of the equity curve."""
    result = BacktestResult(
        meta=BacktestMeta(
            id="bad_boundary",
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["s"],
        ),
        trades=[],
        equity_curve=[
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=1.0),
        ],
    )
    with pytest.raises(ValueError, match="start_date"):
        _equity_points_from_result(result, start_date="not-a-date")
    with pytest.raises(ValueError, match="end_date"):
        _equity_points_from_result(result, end_date="2024-13-99")


def test_equity_points_from_result_rejects_unparseable_point_time() -> None:
    """A corrupt equity-point timestamp must raise, not silently become
    epoch (0.0) and enter the curve as a 1970 point."""
    result = BacktestResult(
        meta=BacktestMeta(
            id="bad_point",
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["s"],
        ),
        trades=[],
        equity_curve=[
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=1.0),
            EquityPoint(time="not-a-time", equity=2.0),
        ],
    )
    with pytest.raises(ValueError, match="unparseable"):
        _equity_points_from_result(result)


def test_point_time_iso_rejects_unparseable_timestamp() -> None:
    """``equity_window`` must never silently render epoch for a timestamp
    the parser could not read."""
    with pytest.raises(ValueError, match="unparseable"):
        _point_time_iso("not-a-timestamp")
    assert _point_time_iso(1704067200) == "2024-01-01T00:00:00+00:00"


def test_load_job_result_equity_surfaces_load_errors(tmp_path) -> None:
    """A job artifact that cannot be loaded must raise with the job label
    attached — decaying into ``[]`` would silently drop that strategy from
    the portfolio instead of failing the optimization."""
    from types import SimpleNamespace

    import runner.portfolio_optimizer as po_module

    job = SimpleNamespace(
        directory=tmp_path / "job_missing_artifact",
        result_path=tmp_path / "missing" / "result.json",
    )
    with pytest.raises(ValueError, match="job_missing_artifact"):
        po_module._load_job_result_equity(job)


def test_optimize_portfolio_job_specs_rejects_empty_spec_list(
    monkeypatch, tmp_path
) -> None:
    """An empty spec list has no portfolio to optimize: fail fast with a
    clear error instead of handing ``run_jobs`` nothing and reporting a
    degenerate result later."""
    import runner.portfolio_optimizer as po_module

    def _no_run_jobs(*_args, **_kwargs):
        raise AssertionError("run_jobs must not run for an empty spec list")

    monkeypatch.setattr(po_module, "run_jobs", _no_run_jobs)
    with pytest.raises(ValueError, match="requires at least one spec"):
        po_module.optimize_portfolio_job_specs([], out_dir=tmp_path)


_LOSS_BREAKER = {"loss_breaker": {"daily_loss_fraction": 0.05}}


@pytest.mark.parametrize(
    "spec_updates",
    [
        [{"rules": _LOSS_BREAKER}, {"rules": _LOSS_BREAKER, "symbols": ["OTHER"]}],
        [{}, {"rules": _LOSS_BREAKER, "symbols": ["OTHER"]}],
        [{"rules": _LOSS_BREAKER, "timeframes": ["1h", "4h"]}],
        [{"rules": _LOSS_BREAKER, "params": [{"seed": 1}, {"seed": 2}]}],
    ],
    ids=["every-spec", "one-spec", "timeframes", "param-sets"],
)
def test_optimize_portfolio_job_specs_refuses_a_loss_breaker_per_job(
    monkeypatch, tmp_path, spec_updates
) -> None:
    """#658: three symbols each down 2 % are a 6 % account loss no job sees."""
    import runner.portfolio_optimizer as po_module
    from runner.job import JobSpec

    def _no_run_jobs(*_args, **_kwargs):
        raise AssertionError("no job may run before the refusal")

    monkeypatch.setattr(po_module, "run_jobs", _no_run_jobs)
    base = _job_spec(1).model_dump(exclude_unset=True)
    specs = [JobSpec.model_validate({**base, **updates}) for updates in spec_updates]
    with pytest.raises(ValueError, match="portfolio of more than one job"):
        po_module.optimize_portfolio_job_specs(specs, out_dir=tmp_path)


@pytest.mark.parametrize(
    ("updates", "copies"),
    [
        ({}, 1),
        ({"symbols": ["SYM1", "OTHER"], "symbols_mode": "together"}, 1),
        ({}, 2),
    ],
    ids=["one-symbol", "together-basket", "same-spec-twice"],
)
def test_optimize_portfolio_job_specs_runs_a_single_loss_breaker_job(
    monkeypatch, tmp_path, updates, copies
) -> None:
    """One job is the whole account, so its own breaker is the account's."""
    import runner.portfolio_optimizer as po_module
    from runner.job import JobSpec

    class Ran(Exception):
        pass

    def _run_jobs(*_args, **_kwargs):
        raise Ran

    monkeypatch.setattr(po_module, "run_jobs", _run_jobs)
    base = _job_spec(1).model_dump(exclude_unset=True)
    spec = JobSpec.model_validate({**base, "rules": _LOSS_BREAKER, **updates})
    with pytest.raises(Ran):
        po_module.optimize_portfolio_job_specs([spec] * copies, out_dir=tmp_path)


def test_optimize_portfolio_job_specs_propagates_run_jobs_failure(
    monkeypatch, tmp_path
) -> None:
    """A failing job in the set must propagate — the optimizer never runs
    over a partial job set."""
    import runner.portfolio_optimizer as po_module

    spec = _job_spec(0)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("job exploded")

    def _no_optimize(*_args, **_kwargs):
        raise AssertionError("optimizer ran on a partial job set")

    monkeypatch.setattr(po_module, "run_jobs", _boom)
    monkeypatch.setattr(po_module, "_optimize_portfolio_curves", _no_optimize)
    with pytest.raises(RuntimeError, match="job exploded"):
        po_module.optimize_portfolio_job_specs([spec, spec], out_dir=tmp_path)


def test_load_strategy_equity_surfaces_load_errors(monkeypatch) -> None:
    """C3: load errors surface with the id instead of decaying to []."""
    import runner.portfolio_optimizer as po_module

    def _boom(_backtest_id: str):
        raise RuntimeError("db gone")

    monkeypatch.setattr(_backtest_store, "load_backtest_result", _boom)
    with pytest.raises(ValueError, match="no-such-id"):
        po_module._load_strategy_equity("no-such-id")

    monkeypatch.setattr(_backtest_store, "load_backtest_result", lambda _bid: None)
    with pytest.raises(ValueError, match="no-such-id"):
        po_module._load_strategy_equity("no-such-id")


class TestMinOosDailyObservations:
    """#133: OOS statistics require >=20 distinct daily observations."""

    @staticmethod
    def _daily_curves(days: int, step_seconds: int = 86400):
        base = 1700000000
        return {
            "a": [
                StrategyEquityPoint(time=base + i * step_seconds, equity=100000.0 + i)
                for i in range(days)
            ],
            "b": [
                StrategyEquityPoint(time=base + i * step_seconds, equity=100000.0 + i * 2)
                for i in range(days)
            ],
        }

    @staticmethod
    def _run(monkeypatch, tmp_path, curves, **kwargs):
        import runner.portfolio_optimizer as po_module

        monkeypatch.setattr(po_module, "_load_strategy_equity", lambda bt_id: curves[bt_id])
        monkeypatch.setattr(po_module, "OPTIMIZATIONS_DIR", tmp_path)
        return optimize_portfolio_allocation(
            ["a", "b"], n_trials=2, test_months=1, **kwargs
        )

    def test_sparse_oos_window_is_insufficient(self, monkeypatch, tmp_path) -> None:
        """A 1-month OOS window with points every 3 days has <20 daily obs."""
        curves = self._daily_curves(days=40, step_seconds=3 * 86400)
        result = self._run(monkeypatch, tmp_path, curves)
        assert result["oos_status"] == "insufficient_oos_bars"
        assert result["oos_daily_observations"] < 20
        assert result["min_oos_daily_observations"] == 20
        assert "oos_sharpe" not in result
        assert "oos_max_drawdown" not in result
        assert "oos_split" not in result
        assert "oos_equity_curve" not in result

    def test_one_bar_oos_window_is_rejected(self, monkeypatch, tmp_path) -> None:
        """A single OOS observation can never be 'available'."""
        base = 1700000000
        # 39 daily IS points, then one lone point ~61 days later so the
        # 1-month OOS tail contains exactly one daily observation.
        times = [base + i * 86400 for i in range(39)] + [base + 100 * 86400]
        curves = {
            "a": [
                StrategyEquityPoint(time=t, equity=100000.0 + i)
                for i, t in enumerate(times)
            ],
            "b": [
                StrategyEquityPoint(time=t, equity=100000.0 + i * 2)
                for i, t in enumerate(times)
            ],
        }
        result = self._run(monkeypatch, tmp_path, curves)
        assert result["oos_status"] == "insufficient_oos_bars"
        assert result["oos_daily_observations"] == 1
        assert "oos_sharpe" not in result

    def test_minimum_is_configurable(self, monkeypatch, tmp_path) -> None:
        """Lowering the configured minimum admits the sparse window."""
        curves = self._daily_curves(days=40, step_seconds=3 * 86400)
        result = self._run(
            monkeypatch, tmp_path, curves, min_oos_daily_observations=5
        )
        assert result["oos_status"] == "available"
        assert result["min_oos_daily_observations"] == 5
        assert "oos_sharpe" in result

    def test_minimum_must_be_positive_int(self, monkeypatch, tmp_path) -> None:
        curves = self._daily_curves(days=40)
        for bad in (0, -1, 1.5, True):
            with pytest.raises(ValueError, match="min_oos_daily_observations"):
                self._run(monkeypatch, tmp_path, curves, min_oos_daily_observations=bad)

    def test_intraday_points_on_one_day_count_once(self) -> None:
        """Multiple bars on the same UTC day are ONE daily observation."""
        times = [
            "2024-01-02T09:30:00+00:00",
            "2024-01-02T10:30:00+00:00",
            "2024-01-02T15:30:00+00:00",
            "2024-01-03T09:30:00+00:00",
        ]
        assert daily_observation_count(times) == 2

    def test_compute_oos_metrics_rejects_below_minimum(self) -> None:
        """_compute_oos_metrics returns (None, None) under the daily minimum."""
        curves = [
            [
                StrategyEquityPoint(time=1700000000 + i * 86400, equity=100000.0 + i)
                for i in range(10)
            ],
            [
                StrategyEquityPoint(time=1700000000 + i * 86400, equity=100000.0 + i * 2)
                for i in range(10)
            ],
        ]
        weights = np.array([0.5, 0.5])
        assert _compute_oos_metrics(curves, weights, min_daily_observations=20) == (None, None)
        # Same window passes once the minimum is lowered.
        sharpe, _dd = _compute_oos_metrics(curves, weights, min_daily_observations=5)
        assert sharpe is not None

    def test_exactly_minimum_daily_observations_pass(self) -> None:
        """The daily-observation minimum is inclusive: exactly ``min`` distinct
        days computes OOS metrics, ``min - 1`` does not."""
        curves = [
            [
                StrategyEquityPoint(time=1700000000 + i * 86400, equity=100000.0 + i)
                for i in range(5)
            ],
            [
                StrategyEquityPoint(time=1700000000 + i * 86400, equity=100000.0 + i * 2)
                for i in range(5)
            ],
        ]
        weights = np.array([0.5, 0.5])
        sharpe, _dd = _compute_oos_metrics(curves, weights, min_daily_observations=5)
        assert sharpe is not None
        assert _compute_oos_metrics(curves, weights, min_daily_observations=6) == (
            None,
            None,
        )


class TestOosStatusLabels:
    """#133: no-overlap is not the same failure as too-few-daily-bars."""

    def _build(self, *, oos_daily_observations: int, min_obs: int = 20):
        from runner.portfolio_optimizer import _build_optimization_result

        return _build_optimization_result(
            backtest_ids=["a", "b"],
            best_weights=np.array([0.5, 0.5]),
            sharpe=1.0,
            max_drawdown=0.1,
            correlation_matrix=np.eye(2),
            n_trials=2,
            train_months=None,
            test_months=1,
            oos_metrics=(None, None),
            oos_daily_observations=oos_daily_observations,
            min_oos_daily_observations=min_obs,
        )[0]

    def test_zero_overlap_reports_insufficient_overlap(self) -> None:
        result = self._build(oos_daily_observations=0)
        assert result["oos_status"] == "insufficient_overlap"

    def test_few_daily_observations_reports_insufficient_oos_bars(self) -> None:
        result = self._build(oos_daily_observations=5)
        assert result["oos_status"] == "insufficient_oos_bars"

    def test_enough_observations_but_no_metrics_is_insufficient_overlap(
        self,
    ) -> None:
        result = self._build(oos_daily_observations=25)
        assert result["oos_status"] == "insufficient_overlap"


# ─── Mutation-survivor coverage: guards the job-spec path relies on ──────────


def test_normalize_equity_matrix_rejects_non_positive_baseline() -> None:
    """A zero (or negative) first observation cannot normalise a curve —
    the ratio would be inf/negative and poison every later weight trial."""
    with pytest.raises(ValueError, match="positive first observation"):
        _normalize_equity_matrix(np.array([[0.0, 100.0], [1.0, 101.0]]))


def test_period_percentage_returns_empty_on_single_row() -> None:
    """One observation has no period return; the column count is preserved."""
    returns = _period_percentage_returns(np.array([[1.0, 2.0, 3.0]]))
    assert returns.shape == (0, 3)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2024-01-01", True),
        # Compact ISO date: parsed as 2024-01-31 by the time parser, so it
        # is a bare date and keeps its inclusive end-of-day (#650 item 8).
        ("20240131", True),
        # Padded or fractional compact forms parse as Unix time, so they
        # must not get the date nudge (#678 review).
        (" 20240131 ", False),
        ("20240131.0", False),
        ("20241301", False),
        ("2024-01-01T00:00:00Z", False),
        ("2024-01-01 00:00:00", False),
        ("1704067200", False),
        ("1704067200.0", False),
        ("-1704067200", False),
    ],
)
def test_is_date_only_end_classifies_bare_dates(value, expected) -> None:
    """Only a bare date gets the inclusive end-of-day nudge. Every numeric
    string is a timestamp — including a negative (pre-1970) one, which a
    digit-only check used to misread as a date and nudge a day forward."""
    assert _is_date_only_end(value) is expected


def test_optimizer_rejects_boolean_target_sharpe() -> None:
    """``True`` is an int in Python; coercing it to 1.0 would silently
    install a target the caller never asked for."""
    with pytest.raises(ValueError, match="target_sharpe must be numeric"):
        _validate_portfolio_optimizer_arguments(True, 1)


def test_optimizer_rejects_partial_explicit_boundaries() -> None:
    """A partial explicit window (here train_start only) must refuse: the
    time-based split would otherwise silently run a different window."""
    curves = [
        [
            StrategyEquityPoint(time=1700000000 + index * 86_400, equity=100.0 + index)
            for index in range(20)
        ]
        for _ in range(2)
    ]
    with pytest.raises(
        ValueError, match="All explicit portfolio train/test boundaries are required"
    ):
        _optimize_portfolio_curves(
            ["a", "b"],
            [lambda: curves[0], lambda: curves[1]],
            target_sharpe=0.0,
            n_trials=1,
            progress_callback=None,
            train_months=None,
            test_months=None,
            train_start="2024-01-01",
            train_end=None,
            test_start=None,
            test_end=None,
            min_oos_daily_observations=1,
        )


def test_objective_applies_weighted_correlation_penalty() -> None:
    """The production objective — not a re-implementation of it — must score
    a correlated pair worse when the weight is spread across both legs.
    With identical curves the Sharpe and drawdown terms are weight-invariant,
    so only the weighted correlation penalty can separate the two trials."""
    seconds_per_day = 24 * 60 * 60
    base = 1700000000

    def make_curve() -> list[StrategyEquityPoint]:
        return [
            StrategyEquityPoint(
                time=base + index * seconds_per_day, equity=100_000.0 + 100.0 * index
            )
            for index in range(40)
        ]

    matrix = _normalize_equity_matrix(_align_equity_curves([make_curve(), make_curve()]))
    returns = _period_percentage_returns(matrix)
    objective = _build_objective(["a", "b"], matrix, returns)

    class _FixedTrial:
        number = 0

        def __init__(self, weights: list[float]) -> None:
            self._weights = weights

        def suggest_float(self, name: str, low: float, high: float) -> float:
            return self._weights[int(name.rsplit("_", 1)[1])]

        def report(self, value: float, step: int) -> None:
            pass

    concentrated = objective(_FixedTrial([1.0, 0.0]))
    diversified = objective(_FixedTrial([0.5, 0.5]))
    # The objective returns -score: a larger value means a worse trial.
    assert diversified > concentrated



def test_compact_date_end_includes_its_whole_day() -> None:
    """``20240131`` as an end bound keeps the points on 31 January (#650)."""
    from runner.portfolio_optimizer import _equity_window_bounds

    compact = _equity_window_bounds("20240101", "20240131")
    dashed = _equity_window_bounds("2024-01-01", "2024-01-31")

    assert compact == dashed


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
@pytest.mark.parametrize("label", ["start_date", "end_date"])
def test_non_finite_equity_window_bound_is_refused(bad, label) -> None:
    from runner.portfolio_optimizer import _equity_window_bounds

    bounds = {"start_date": None, "end_date": None, label: bad}
    with pytest.raises(ValueError, match=f"Invalid portfolio {label}"):
        _equity_window_bounds(bounds["start_date"], bounds["end_date"])


@pytest.mark.parametrize("bad", ["nan", "inf"])
def test_non_finite_explicit_boundary_is_refused(bad) -> None:
    from runner.portfolio_optimizer import _explicit_boundary

    with pytest.raises(ValueError, match="Invalid portfolio boundary"):
        _explicit_boundary(bad)


@pytest.mark.parametrize(
    "dates",
    [
        {"start_date": "not-a-date"},
        {"end_date": "nan"},
        {"train_start": "2024-01-01", "train_end": "garbage",
         "test_start": "2024-03-01", "test_end": "2024-04-01"},
        {"train_start": "2024-01-01", "train_end": "2024-02-01"},
        {"train_start": "2024-03-01", "train_end": "2024-02-01",
         "test_start": "2024-04-01", "test_end": "2024-05-01"},
    ],
    ids=["start", "end", "explicit", "partial", "unordered"],
)
def test_job_spec_portfolio_refuses_bad_dates_before_running_jobs(
    monkeypatch, tmp_path, dates
) -> None:
    """A bad date is refused before any job runs, not after the whole set."""
    import runner.portfolio_optimizer as po_module

    def _no_run_jobs(*_args, **_kwargs):
        raise AssertionError("run_jobs must not run with an invalid date")

    monkeypatch.setattr(po_module, "run_jobs", _no_run_jobs)
    with pytest.raises(ValueError, match=r"Invalid portfolio|[Ee]xplicit portfolio"):
        po_module.optimize_portfolio_job_specs(
            [_job_spec(1)], out_dir=tmp_path, **dates
        )


def test_unparseable_equity_point_error_names_the_backtest() -> None:
    result = BacktestResult(
        meta=BacktestMeta(
            id="bt-bad-point",
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["s"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-02",
        ),
        trades=[],
        equity_curve=[EquityPoint(time="not-a-time", equity=1.0)],
    )

    with pytest.raises(ValueError, match="bt-bad-point"):
        _equity_points_from_result(result)


def test_withheld_oos_keys_are_exactly_the_decided_ones() -> None:
    """Spelled out, not derived: changing what an undersized holdout hides is a decision (#695)."""
    assert OOS_RISK_METRIC_KEYS == {
        "sharpe_ratio",
        "sortino_ratio",
        "calmar_ratio",
        "max_drawdown_pct",
        "psr",
        "sharpe",
        "sortino",
        "calmar",
        "max_drawdown",
    }


def test_withholding_keeps_every_other_computed_stat_unchanged() -> None:
    trade = Trade(
        id=1,
        symbol="X",
        direction="LONG",
        entry_time="2024-01-02T00:00:00Z",
        entry_price=100.0,
        quantity=10,
        exits=[TradeExit(time="2024-01-04T00:00:00Z", price=95.0, quantity=10)],
        pnl=-50.0,
        holding_bars=2,
    )
    # Eleven daily returns: ``compute_stats`` leaves ``psr`` out below ten.
    days = (2, 3, 4, 5, 8, 9, 10, 11, 12, 16, 17, 18)
    steps = (0, 200, -50, 100, -100, 300, 250, 400, 150, 350, 300, 450)
    curve = [
        EquityPoint(time=f"2024-01-{day:02d}T00:00:00Z", equity=100_000.0 + step)
        for day, step in zip(days, steps, strict=True)
    ]
    stats = compute_stats([trade], equity_curve=curve)

    kept = withhold_oos_risk_metrics(stats)

    assert stats.keys() - kept.keys() == {
        "sharpe_ratio",
        "sortino_ratio",
        "calmar_ratio",
        "max_drawdown_pct",
        "psr",
    }
    assert kept == {key: stats[key] for key in kept}
    # What stays but depends on the sample size is named, not hidden (#695).
    assert short_sample_metrics(kept, undersized=True) == [
        "cagr",
        "max_drawdown_duration",
        "max_drawdown_realized_pct",
        "p_value",
    ]
    assert short_sample_metrics(stats, undersized=False) == []


def test_only_published_stats_are_named_as_short_sample() -> None:
    assert short_sample_metrics({"cagr": 0.4, "total_pnl": 5.0}, undersized=True) == [
        "cagr"
    ]
