"""The portfolio Sharpe is the Sharpe of a single backtest (#282, option B).

``runner/stats.py`` owns the definition: daily returns on the trading days of
the book, sample deviation, 365 periods for an all-24/7 book and 252 otherwise.
The measured observation density of #353 no longer applies to portfolios.
"""

from __future__ import annotations

import math
from itertools import cycle, islice

import numpy as np
import optuna
import pandas as pd
import pytest

import shared.backtest_store as backtest_store
from runner import portfolio_optimizer, stats
from runner.portfolio_optimizer import _portfolio_sharpe_from_weights
from runner.walkforward import run_walkforward
from shared.models import BacktestMeta, BacktestResult, EquityPoint

_MOVES = (0.011, -0.006, 0.004, -0.009, 0.013, 0.002, -0.003)

# Eight weeks without a US holiday, one point a day at 21:00 UTC.
_DAYS = pd.date_range("2024-04-01T21:00:00", "2024-05-24T21:00:00", freq="D", tz="UTC")
_WEEKDAYS = _DAYS[_DAYS.weekday < 5]
_HOURS = pd.date_range("2024-04-01T00:00:00", "2024-05-24T23:00:00", freq="h", tz="UTC")
_WEEKS = pd.date_range("2023-01-02T21:00:00", periods=60, freq="7D", tz="UTC")


def _equity(count: int) -> list[float]:
    """Equity after each of the repeating moves, starting at 100,000."""
    values = [100_000.0]
    for move in islice(cycle(_MOVES), count - 1):
        values.append(values[-1] * (1.0 + move))
    return values


def _hourly(dip: float = 0.01) -> list[float]:
    """The daily equities as 23:00 closes; every other hour is ``dip`` below that."""
    closes = _equity(len(_DAYS))
    return [
        closes[number // 24] * (1.0 if number == 0 or number % 24 == 23 else 1.0 - dip)
        for number in range(len(_HOURS))
    ]


def _values(index: pd.DatetimeIndex) -> list[float]:
    return _hourly() if index is _HOURS else _equity(len(index))


def _backtest(name: str, index: pd.DatetimeIndex, values: list[float], symbol: str):
    return BacktestResult(
        meta=BacktestMeta(
            id=name,
            created_at="2024-06-01T00:00:00+00:00",
            engine="native",
            initial_capital=values[0],
            strategies=["s"],
            backtest_start=index[0].isoformat(),
            backtest_end=index[-1].isoformat(),
            data={"symbols": [symbol], "timeframes": ["1d"]},
        ),
        trades=[],
        equity_curve=[
            EquityPoint(time=time.isoformat(), equity=value)
            for time, value in zip(index, values, strict=True)
        ],
    )


@pytest.fixture
def stored(monkeypatch, tmp_path):
    """Stored backtests the optimizer loads by id."""
    results: dict[str, BacktestResult] = {}
    monkeypatch.setattr(backtest_store, "load_backtest_result", results.get)
    monkeypatch.setattr(portfolio_optimizer, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")
    return results


# Two components with the same equity on the common days: the portfolio curve,
# and so the expected number, does not depend on the weights the search picks.
# Expected values: mean / sample deviation of the daily returns, times sqrt(252
# or 365), worked out from the moves above without any project code.
_BOOKS = pytest.mark.parametrize(
    ("symbols", "index", "periods", "expected"),
    [
        pytest.param(("AAPL", "MSFT"), _WEEKDAYS, 252.0, 3.111099, id="stock-daily"),
        pytest.param(("BTCUSD", "ETHUSD"), _DAYS, 365.0, 3.876373, id="crypto-daily"),
        pytest.param(("BTCUSD", "ETHUSD"), _HOURS, 365.0, 3.839505, id="crypto-hourly"),
        # Common days are weekdays only, but the calendar of the book has the
        # weekend: two flat days, exactly as for one backtest over both symbols.
        pytest.param(("BTCUSD", "AAPL"), _WEEKDAYS, 252.0, 2.664177, id="mixed"),
    ],
)


@_BOOKS
def test_portfolio_sharpe_has_the_definition_of_a_single_backtest(
    stored, symbols, index, periods, expected
) -> None:
    values = _values(index)
    for name, symbol in zip(("a", "b"), symbols, strict=True):
        stored[name] = _backtest(name, index, values, symbol)

    result = portfolio_optimizer.optimize_portfolio_allocation(["a", "b"], n_trials=3)

    assert result["sharpe"] == pytest.approx(expected, abs=1e-4)
    assert result["equity_return_periods_per_year"] == periods
    assert result["stats_convention_version"] == stats.STATS_CONVENTION_VERSION


@pytest.mark.parametrize(
    ("symbols", "index"),
    [
        (("AAPL", "MSFT"), _WEEKDAYS),
        (("EURUSD", "GBPUSD"), _HOURS),
        (("BTCUSD", "ETHUSD"), _HOURS),
        (("BTCUSD", "AAPL"), _DAYS),
        (("BTCUSD", "ETHUSD"), _WEEKS),
        (("AAPL", "MSFT"), _WEEKS),
    ],
)
def test_portfolio_sharpe_equals_the_stats_of_the_same_curve(stored, symbols, index) -> None:
    """One backtest over both symbols with this equity curve reports the same Sharpe."""
    values = _values(index)
    for name, symbol in zip(("a", "b"), symbols, strict=True):
        stored[name] = _backtest(name, index, values, symbol)
    result = portfolio_optimizer.optimize_portfolio_allocation(["a", "b"], n_trials=3)

    single = stats.compute_stats(
        [], values[0], stored["a"].equity_curve, symbols=list(symbols)
    )

    assert result["sharpe"] == pytest.approx(single["sharpe_ratio"], abs=1e-4)
    assert (
        result["equity_return_periods_per_year"] == single["equity_return_periods_per_year"]
    )


@pytest.mark.parametrize(
    ("symbols", "index", "expected"),
    [
        pytest.param(("AAPL", "MSFT"), _WEEKDAYS, 1.539325, id="stock-daily"),
        pytest.param(("BTCUSD", "ETHUSD"), _HOURS, 4.139779, id="crypto-hourly"),
    ],
)
def test_the_aggregate_of_one_portfolio_fold_is_the_sharpe_of_that_fold(
    stored, tmp_path, symbols, index, expected
) -> None:
    values = _values(index)
    for name, symbol in zip(("a", "b"), symbols, strict=True):
        stored[name] = _backtest(name, index, values, symbol)

    result = run_walkforward(
        backtest_ids=["a", "b"],
        start="2024-04-01",
        end="2024-05-31",
        train_months=1,
        test_months=1,
        n_trials=3,
        min_oos_daily_observations=5,
        output_dir=tmp_path / "walkforward_results",
    )

    (fold,) = result["folds"]
    assert fold["oos_sharpe"] == pytest.approx(expected, abs=1e-4)
    assert result["summary"]["aggregate_oos_sharpe"] == pytest.approx(expected, abs=1e-4)
    assert result["stats_convention_version"] == stats.STATS_CONVENTION_VERSION


def test_a_portfolio_fold_without_dispersion_has_no_sharpe_but_a_drawdown(
    stored, tmp_path
) -> None:
    values = _equity(len(_WEEKDAYS))
    flat = [value if day < pd.Timestamp("2024-05-01", tz="UTC") else values[0]
            for day, value in zip(_WEEKDAYS, values, strict=True)]
    for name in ("a", "b"):
        stored[name] = _backtest(name, _WEEKDAYS, flat, "AAPL")

    result = run_walkforward(
        backtest_ids=["a", "b"],
        start="2024-04-01",
        end="2024-05-31",
        train_months=1,
        test_months=1,
        n_trials=3,
        min_oos_daily_observations=5,
        output_dir=tmp_path / "walkforward_results",
    )

    (fold,) = result["folds"]
    assert (fold["oos_status"], fold["oos_sharpe"], fold["oos_max_drawdown"]) == (
        "available", None, 0.0,
    )
    assert result["summary"]["avg_oos_sharpe"] is None


def test_a_portfolio_without_a_sharpe_does_not_meet_its_target(stored) -> None:
    for name in ("a", "b"):
        stored[name] = _backtest(name, _WEEKDAYS, [100.0] * len(_WEEKDAYS), "AAPL")

    result = portfolio_optimizer.optimize_portfolio_allocation(
        ["a", "b"], n_trials=3, target_sharpe=1.5
    )

    assert result["sharpe"] is None
    assert result["target_met"] is False
    assert result["target_shortfall"] == 1.5


def test_the_search_ranks_weights_by_the_daily_sharpe() -> None:
    """Intraday noise that is gone by the close must not decide the weights."""
    basis = portfolio_optimizer._return_basis(
        [int(hour.timestamp()) for hour in _HOURS], [{"symbols": ["BTCUSD"]}]
    )
    matrix = np.array([_hourly(dip=0.0), _hourly(dip=0.02)]).T

    calm, _ = _portfolio_sharpe_from_weights(np.array([1.0, 0.0]), matrix, basis)
    noisy, _ = _portfolio_sharpe_from_weights(np.array([0.0, 1.0]), matrix, basis)

    assert calm > 0
    assert noisy == pytest.approx(calm)


def test_the_search_ranks_a_book_without_a_sharpe_as_zero() -> None:
    """An undefined Sharpe ranks below a winning book and above a losing one."""
    winner = _equity(20)
    loser = [100_000.0 * 0.999**day * (1.001 if day % 2 else 1.0) for day in range(20)]
    matrix = np.array([[100_000.0] * 20, winner, loser]).T
    # One return row gives the identity as correlation: no penalty, only the Sharpe counts.
    objective = portfolio_optimizer._build_objective(
        ["flat", "winner", "loser"], matrix, np.zeros((1, 3))
    )

    def score(*weights: float) -> float:
        return -objective(
            optuna.trial.FixedTrial({f"weight_{i}": weight for i, weight in enumerate(weights)})
        )

    winning, _ = _portfolio_sharpe_from_weights(np.array([0.0, 1.0, 0.0]), matrix)
    assert score(1.0, 0.0, 0.0) == 0.0
    assert score(0.0, 1.0, 0.0) == pytest.approx(winning)
    assert score(0.0, 1.0, 0.0) > 0.0 > score(0.0, 0.0, 1.0)


def test_without_timestamps_every_row_is_one_day_at_252() -> None:
    # Returns +2 %, -1 %, +2 %, -1 %: mean 0.005, sample deviation sqrt(0.0003).
    equity = np.cumprod([100.0, 1.02, 0.99, 1.02, 0.99]).reshape(-1, 1)

    sharpe, drawdown = _portfolio_sharpe_from_weights(np.array([1.0]), equity)

    assert sharpe == pytest.approx(0.005 / math.sqrt(0.0003) * math.sqrt(252.0))
    assert drawdown == pytest.approx(0.01)
