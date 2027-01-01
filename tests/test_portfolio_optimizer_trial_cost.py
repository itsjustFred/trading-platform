"""The portfolio weight search does its timestamp work once, with the same numbers."""

from __future__ import annotations

import datetime as dt

import numpy as np
import optuna
import pandas as pd
import pytest

from runner import portfolio_optimizer, stats
from runner.portfolio_optimizer import ReturnBasis, _build_objective, _return_basis
from shared.models import EquityPoint


def _utc(*stamps: str) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(pd.to_datetime(list(stamps), utc=True, format="ISO8601"))


#: 2024-01-05 is a Friday.
INDEXES = {
    "hourly": pd.date_range("2024-01-01", periods=2000, freq="h", tz="UTC"),
    "hourly from mid-day": pd.date_range("2024-01-05 13:00", periods=500, freq="h", tz="UTC"),
    "starts on a weekend": pd.date_range("2024-01-06 05:00", periods=300, freq="h", tz="UTC"),
    "ends on a weekend": pd.date_range("2024-01-02", "2024-01-07 09:00", freq="h", tz="UTC"),
    "daily": pd.date_range("2024-01-01", periods=400, freq="D", tz="UTC"),
    "daily from a weekend": pd.date_range("2024-01-06", periods=40, freq="D", tz="UTC"),
    "opening point and daily closes": _utc(
        "2024-01-01T00:00:00",
        "2024-01-01T23:59:59.999999",
        "2024-01-02T23:59:59.999999",
        "2024-01-03T23:59:59.999999",
    ),
    "one point on the first day": _utc(
        "2024-01-01T23:00:00", "2024-01-02T01:00:00", "2024-01-02T09:00:00"
    ),
    "gaps of days": _utc(
        "2024-01-01T10:00:00",
        "2024-01-01T11:00:00",
        "2024-01-04T10:00:00",
        "2024-01-12T10:00:00",
        "2024-01-13T10:00:00",
    ),
    "one day": pd.date_range("2024-01-01", periods=5, freq="h", tz="UTC"),
    "one weekend day": pd.date_range("2024-01-06", periods=5, freq="h", tz="UTC"),
    "one point": _utc("2024-01-01T10:00:00"),
}


def _weekdays(index: pd.DatetimeIndex) -> set[dt.date]:
    days = pd.date_range(index[0].normalize(), index[-1].normalize(), freq="D")
    return {day.date() for day in days if day.weekday() < 5}


@pytest.mark.parametrize("weekdays_only", [True, False])
@pytest.mark.parametrize("name", INDEXES)
def test_daily_return_values_equal_the_pandas_returns(name: str, weekdays_only: bool) -> None:
    index = INDEXES[name]
    dates = _weekdays(index) if weekdays_only else None
    basis = ReturnBasis(index=index, periods_per_year=252.0, trading_dates=dates)
    rng = np.random.default_rng(len(index))
    for _ in range(20):
        equity = 1000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.01, len(index))))
        assert basis.daily_return_values(equity) == basis.daily_returns(equity).tolist()


def _search(objective, trials: int) -> list[float | None]:
    optuna.logging.set_verbosity(optuna.logging.ERROR)
    study = optuna.create_study(sampler=optuna.samplers.RandomSampler(seed=3))
    study.optimize(objective, n_trials=trials)
    return [trial.value for trial in study.trials]


def _book(rows: int = 1500, components: int = 4) -> np.ndarray:
    rng = np.random.default_rng(5)
    return 100_000.0 * np.exp(np.cumsum(rng.normal(1e-5, 1e-3, (rows, components)), axis=0))


def test_a_search_prepares_dates_and_matrix_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"dates": 0, "matrix": 0}
    normalize = portfolio_optimizer._normalize_equity_matrix

    def counted_normalize(matrix: np.ndarray) -> np.ndarray:
        calls["matrix"] += 1
        return normalize(matrix)

    resample = pd.Series.resample

    def counted_resample(self, *args, **kwargs):
        calls["dates"] += 1
        return resample(self, *args, **kwargs)

    matrix = _book()
    index = INDEXES["hourly"][: len(matrix)]
    basis = ReturnBasis(index=index, periods_per_year=252.0, trading_dates=_weekdays(index))
    returns = portfolio_optimizer._period_percentage_returns(matrix)
    objective = _build_objective(["a", "b", "c", "d"], matrix, returns, basis=basis)
    monkeypatch.setattr(portfolio_optimizer, "_normalize_equity_matrix", counted_normalize)
    monkeypatch.setattr(pd.Series, "resample", counted_resample)

    _search(objective, 12)

    assert calls == {"dates": 1, "matrix": 1}


def test_trial_scores_equal_the_ones_measured_with_pandas(monkeypatch: pytest.MonkeyPatch) -> None:
    matrix = _book()
    index = INDEXES["hourly"][: len(matrix)]
    returns = portfolio_optimizer._period_percentage_returns(matrix)

    def scores() -> list[float | None]:
        basis = ReturnBasis(index=index, periods_per_year=252.0, trading_dates=_weekdays(index))
        objective = _build_objective(["a", "b", "c", "d"], matrix, returns, 0.5, basis=basis)
        return _search(objective, 25)

    fast = scores()
    monkeypatch.setattr(
        ReturnBasis,
        "daily_return_values",
        lambda self, equity: self.daily_returns(equity).tolist(),
    )
    assert fast == scores()


def test_an_invalid_matrix_fails_every_trial() -> None:
    matrix = np.array([[0.0, 100.0], [1.0, 101.0], [2.0, 102.0]])
    objective = _build_objective(["a", "b"], matrix, np.zeros((2, 2)))
    study = optuna.create_study()
    for _ in range(2):
        with pytest.raises(ValueError, match="positive first observation"):
            study.optimize(objective, n_trials=1)


@pytest.mark.parametrize(
    "venues",
    [
        [],
        [{"symbols": ["EURUSD"], "asset_class": "forex"}],
        [{"symbols": ["BTCUSD"], "asset_class": "crypto"}],
        [
            {"symbols": ["BTCUSD"], "asset_class": "crypto"},
            {"symbols": ["AAPL"], "asset_class": "equity"},
        ],
    ],
)
def test_the_return_basis_equals_the_convention_of_the_whole_curve(venues: list[dict]) -> None:
    index = INDEXES["hourly from mid-day"]
    timestamps = [int(stamp.timestamp()) for stamp in index]
    basis = _return_basis(timestamps, venues)
    whole = stats.portfolio_return_convention(
        [EquityPoint(time=stamp.isoformat(), equity=1.0) for stamp in index],
        [{**portfolio_optimizer._UNKNOWN_VENUE, **venue} for venue in venues or [{}]],
    )
    assert (basis.periods_per_year, basis.trading_dates) == whole


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0.0),
        (-5, -5.0),
        (1704067200, 1704067200.0),
        (True, 1.0),
        (1.5, 1.5),
        ("1704067200", 1704067200.0),
        ("2024-01-01T00:00:00Z", 1704067200.0),
        ("2024-01-01T00:00:00", 1704067200.0),
        ("", None),
        (None, None),
        ("soon", None),
    ],
)
def test_times_are_read_as_before(value, expected: float | None) -> None:
    parsed = portfolio_optimizer._try_parse_time_to_ts(value)
    assert parsed == expected
    assert parsed is None or type(parsed) is float


def test_a_single_row_matrix_scores_as_a_book_without_a_curve() -> None:
    """A one-row book has no curve and keeps the degenerate ``(0.0, 1.0)`` of
    :func:`_portfolio_sharpe_from_weights`; the reused normalized matrix must
    not let it through as a book with no drawdown."""
    matrix = np.array([[100.0, 100.0]])
    weights = np.array([0.5, 0.5])
    assert portfolio_optimizer._portfolio_sharpe_from_weights(weights, matrix) == (0.0, 1.0)
    objective = _build_objective(["a", "b"], matrix, np.zeros((0, 2)))
    trial = optuna.trial.FixedTrial({"weight_0": 0.5, "weight_1": 0.5})
    # sharpe 0.0, no diversification penalty (weights are 0.5/0.5 of eye(2)) and
    # the #87 drawdown penalty 3 * (1.0 - 0.3); the objective returns -score.
    assert objective(trial) == pytest.approx(2.1)


def test_a_book_without_a_sharpe_ranks_as_one_of_zero() -> None:
    """One day has no Sharpe, but the search needs a number to rank the trial."""
    basis = ReturnBasis(index=INDEXES["one day"], periods_per_year=252.0, trading_dates=None)
    matrix = np.array([[100.0, 100.0], [101.0, 101.0], [50.0, 50.0], [60.0, 60.0], [70.0, 70.0]])
    weights = np.array([0.5, 0.5])
    sharpe, drawdown = portfolio_optimizer._portfolio_sharpe_from_weights(weights, matrix, basis)
    assert sharpe is None
    assert drawdown == pytest.approx(51 / 101)
    objective = _build_objective(["a", "b"], matrix, np.zeros((0, 2)), basis=basis)
    trial = optuna.trial.FixedTrial({"weight_0": 0.5, "weight_1": 0.5})
    assert objective(trial) == pytest.approx(3.0 * (51 / 101 - 0.3))


@pytest.mark.parametrize("periods_per_year", [252.0, 365.0])
def test_the_sharpe_is_annualised_with_the_periods_of_the_book(periods_per_year: float) -> None:
    index = INDEXES["hourly"]
    matrix = _book(len(index), 2)
    basis = ReturnBasis(index=index, periods_per_year=periods_per_year, trading_dates=None)
    weights = np.array([0.5, 0.5])
    sharpe, _ = portfolio_optimizer._portfolio_sharpe_from_weights(weights, matrix, basis)
    daily = basis.daily_returns((matrix / matrix[0]) @ weights).tolist()
    expected = stats._sharpe_manual(
        daily, stats.DEFAULT_RISK_FREE_RATE, periods_per_year=periods_per_year
    )
    assert sharpe == pytest.approx(expected)


def test_a_book_that_meets_its_target_exactly_is_reported_as_meeting_it() -> None:
    result, _ = portfolio_optimizer._build_optimization_result(
        ["a", "b"],
        np.array([0.5, 0.5]),
        1.25,
        0.1,
        np.eye(2),
        10,
        None,
        None,
        (None, None),
        target_sharpe=1.25,
    )
    assert result["target_shortfall"] == 0.0
    assert result["target_met"] is True
