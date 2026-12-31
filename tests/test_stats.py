"""Tests for runner.stats — performance metrics calculation."""

import ast
import math
from dataclasses import fields
from datetime import datetime, timedelta, timezone

import pytest

from runner import stats as stats_module
from runner.stats import (
    STAT_SAMPLE_VALIDITY,
    StatSampleValidity,
    _daily_returns,
    _daily_returns_from_equity_curve,
    _daily_returns_series_from_equity_curve,
    _max_consecutive,
    _max_drawdown_pct_manual,
    _period_risk_free_rate,
    _resolve_backtest_period_bounds,
    _resolve_return_convention,
    _sharpe_manual,
    _sortino_manual,
    compute_stats,
    compute_stats_for_result,
    merge_canonical_stats,
)
from shared.models import (
    BacktestMeta,
    BacktestResult,
    BacktestStats,
    EquityPoint,
    Trade,
    TradeExit,
)

# `compute_stats` publishes `cagr` rounded to six decimal places
# (runner/stats.py: `cagr=round(float(cagr), 6)`), so an exact comparison against
# the unrounded expectation can be off by up to 5e-7. Sit just above that
# rounding floor instead of at it: the tolerance still separates the equity
# window from the trade window (>=1e-5 apart in every CAGR fixture here), which
# the previous 1e-3 tolerance could not.
CAGR_PAYLOAD_TOLERANCE = 1e-6


def _trade(pnl: float, holding_bars: int | None = None) -> Trade:
    """Helper: minimal trade with given PnL."""
    return Trade(
        id=1, symbol="X", direction="LONG",
        entry_time="2021-01-01T00:00:00Z", entry_price=100.0,
        quantity=10,
        exits=[TradeExit(time="2021-01-02T00:00:00Z", price=100 + pnl / 10, quantity=10)],
        pnl=pnl,
        holding_bars=holding_bars,
    )


def _equity_curve_from_returns(
    returns: list[float], initial_capital: float = 100000.0
) -> list[EquityPoint]:
    points = []
    equity = initial_capital
    start = datetime(2021, 1, 1, tzinfo=timezone.utc)
    points.append(EquityPoint(time=start.isoformat(), equity=equity))
    for index, ret in enumerate(returns, start=1):
        equity *= 1 + ret
        points.append(EquityPoint(time=(start + timedelta(days=index)).isoformat(), equity=equity))
    return points


class TestQuantStatsManualParity:
    returns = [0.012, -0.008, 0.004, -0.011, 0.006, 0.002, -0.003, 0.009]

    def test_period_risk_free_rate_uses_compound_conversion(self):
        # Merge resolution: the branch's compound per-period conversion is
        # kept — it is what makes `_sharpe_manual`/`_sortino_manual` bit-identical
        # to quantstats (ADR D5: one definition per metric on both paths), so
        # the symbol is imported at module level again.
        assert _period_risk_free_rate(0.04) == pytest.approx(math.pow(1.04, 1 / 252) - 1)

    def test_manual_sharpe_matches_quantstats_definition(self):
        import pandas as pd

        qs = pytest.importorskip("quantstats.stats")

        series = pd.Series(
            self.returns, index=pd.date_range("2024-01-01", periods=len(self.returns))
        )
        expected = float(qs.sharpe(series, rf=0.04, periods=252))

        assert _sharpe_manual(self.returns, 0.04, periods_per_year=252) == pytest.approx(
            expected, rel=1e-12
        )

    def test_manual_sortino_matches_quantstats_definition(self):
        import pandas as pd

        qs = pytest.importorskip("quantstats.stats")

        series = pd.Series(
            self.returns, index=pd.date_range("2024-01-01", periods=len(self.returns))
        )
        expected = float(qs.sortino(series, rf=0.04, periods=252))

        assert _sortino_manual(self.returns, 0.04, periods_per_year=252) == pytest.approx(
            expected, rel=1e-12
        )


class TestComputeStats:
    def test_empty_trades(self):
        stats = compute_stats([])
        assert stats["total_trades"] == 0
        assert stats["win_rate"] == 0.0
        assert stats["risk_free_rate"] == pytest.approx(0.0)

    def test_empty_trades_emit_supplied_risk_free_rate(self):
        stats = compute_stats([], risk_free_rate=0.0375)
        assert stats["risk_free_rate"] == pytest.approx(0.0375)

    def test_all_winners(self):
        trades = [_trade(100), _trade(200), _trade(50)]
        stats = compute_stats(trades)
        assert stats["total_trades"] == 3
        assert stats["winners"] == 3
        assert stats["losers"] == 0
        assert stats["win_rate"] == 1.0
        assert stats["total_pnl"] == 350.0
        assert stats["profit_factor"] is None  # no losses → inf → None

    def test_mixed_trades(self):
        trades = [_trade(100), _trade(-50), _trade(200), _trade(-30), _trade(-20)]
        stats = compute_stats(trades)
        assert stats["total_trades"] == 5
        assert stats["winners"] == 2
        assert stats["losers"] == 3
        assert abs(stats["win_rate"] - 0.4) < 0.01
        assert stats["total_pnl"] == 200.0
        assert stats["avg_winner"] == 150.0
        assert stats["avg_loser"] == round(-100 / 3, 2)
        # Profit factor: 300 / 100 = 3.0
        assert stats["profit_factor"] == 3.0

    def test_trade_metrics_use_net_pnl_after_fees(self):
        winner = _trade(100)
        winner.fees = 20.0
        winner.net_pnl = 80.0
        loser = _trade(-50)
        loser.fees = 10.0
        loser.net_pnl = -60.0

        stats = compute_stats([winner, loser])

        assert stats["winners"] == 1
        assert stats["losers"] == 1
        assert stats["total_pnl"] == 20.0
        assert stats["avg_winner"] == 80.0
        assert stats["avg_loser"] == -60.0
        assert stats["profit_factor"] == pytest.approx(80.0 / 60.0, rel=1e-4)

    def test_holding_bars(self):
        trades = [_trade(10, holding_bars=5), _trade(-5, holding_bars=3)]
        stats = compute_stats(trades)
        assert stats["avg_holding_bars"] == 4.0

    def test_holding_bars_none_ignored(self):
        trades = [_trade(10, holding_bars=None), _trade(-5, holding_bars=3)]
        stats = compute_stats(trades)
        assert stats["avg_holding_bars"] == 3.0

    def test_with_equity_curve(self):
        trades = [_trade(1000), _trade(-500), _trade(2000)]
        equity = [
            EquityPoint(time="2021-01-01", equity=100000),
            EquityPoint(time="2021-01-02", equity=101000),
            EquityPoint(time="2021-01-03", equity=100500),
            EquityPoint(time="2021-01-04", equity=102500),
        ]
        stats = compute_stats(trades, equity_curve=equity)
        assert stats["max_drawdown_pct"] != 0  # QuantStats returns negative
        assert "sharpe_ratio" in stats
        assert "sortino_ratio" in stats
        assert "calmar_ratio" in stats
        assert "cagr" in stats
        assert "total_return" in stats
        assert "max_drawdown_duration" in stats

    def test_p_value_defaults_to_one_without_equity_returns(self):
        stats = compute_stats([_trade(100), _trade(-25)])
        assert stats["p_value"] == 1.0

    def test_p_value_is_computed_from_daily_returns(self):
        equity = _equity_curve_from_returns(
            [0.010, 0.012, 0.009, 0.014, 0.011, 0.013, 0.008, 0.012, 0.010, 0.011, 0.009, 0.013]
        )
        stats = compute_stats([], equity_curve=equity)
        assert 0.0 <= stats["p_value"] <= 1.0
        assert stats["p_value"] < 0.05

    def test_cagr_uses_elapsed_time_for_sparse_equity_curve(self):
        equity = [
            EquityPoint(time="2023-01-01T00:00:00+00:00", equity=100000.0),
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=110000.0),
        ]

        stats = compute_stats([], equity_curve=equity)

        assert 0.09 <= stats["cagr"] <= 0.11
        assert stats["total_return"] == 0.1

    def test_cagr_annualizes_with_trade_period_bounds(self):
        # #84: calendar-window CAGR — the equity endpoints (2020→2022),
        # not the clustered trade span (2021→2023).
        equity = [
            EquityPoint(time="2020-01-01T00:00:00+00:00", equity=100000.0),
            EquityPoint(time="2022-01-01T00:00:00+00:00", equity=121000.0),
        ]
        trades = [
            Trade(
                id=1,
                symbol="X",
                direction="LONG",
                entry_time="2021-01-01T00:00:00+00:00",
                entry_price=100.0,
                quantity=1,
                exits=[
                    TradeExit(
                        time="2023-01-01T00:00:00+00:00",
                        price=121.0,
                        quantity=1,
                        pnl=21000.0,
                    )
                ],
                pnl=21000.0,
            )
        ]

        stats = compute_stats(trades, equity_curve=equity)

        expected = (121000.0 / 100000.0) ** (365.25 / 731) - 1
        assert math.isclose(stats["cagr"], expected, rel_tol=1e-9, abs_tol=CAGR_PAYLOAD_TOLERANCE)

    def test_cagr_handles_mixed_fractional_curve_timestamps(self):
        # Daily equity curves mix second-resolution inception points with
        # microsecond-resolution closes; without format="mixed" every close
        # coerces to NaT and the CAGR window silently falls back.
        equity = [
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-02T23:59:59.999999+00:00", equity=99_000.0),
            EquityPoint(time="2024-01-03T23:59:59.999999+00:00", equity=101_000.0),
        ]

        stats = compute_stats([], equity_curve=equity)

        expected = (101_000.0 / 100_000.0) ** (365.25 / 3.0) - 1.0
        assert stats["cagr"] == pytest.approx(expected, rel=0, abs=1e-6)

    def test_cagr_uses_equity_period_when_available(self):
        """The equity window, not the 365.75-day trade span, drives CAGR.

        Merge resolution: the other side of the merge asserted a 365-day year
        for this window. 2024 is a leap year, so the equity endpoints are 366
        days apart and the trade span is 365.75 — neither is 365.0, so that
        literal could not describe any window this fixture produces. The 366-day
        expectation is kept, and it still proves the equity period is preferred:
        the trade bounds would give 365.75.
        """
        equity = [
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100000.0),
            EquityPoint(time="2025-01-01T00:00:00+00:00", equity=110000.0),
        ]
        trades = [
            Trade(
                id=1,
                symbol="X",
                direction="LONG",
                entry_time="2024-01-01T12:00:00+00:00",
                entry_price=100.0,
                quantity=1,
                exits=[
                    TradeExit(
                        time="2025-01-01T06:00:00+00:00",
                        price=110.0,
                        quantity=1,
                        pnl=10000.0,
                    )
                ],
                pnl=10000.0,
            )
        ]

        stats = compute_stats(trades, equity_curve=equity)

        expected = (110000.0 / 100000.0) ** (365.25 / 366) - 1
        assert math.isclose(stats["cagr"], expected, rel_tol=1e-9, abs_tol=CAGR_PAYLOAD_TOLERANCE)

    def test_trade_stats_are_net_of_fees(self):
        # #84: gross pnl flatters win-rate/profit-factor/total.
        def _net_trade(gross: float, fees: float) -> Trade:
            trade = _trade(gross)
            trade.fees = fees
            trade.net_pnl = gross - fees
            return trade

        trades = [_net_trade(100, 5), _net_trade(-50, 5), _net_trade(8, 10)]
        stats = compute_stats(trades)
        # Net: +95, -55, -2 → 1 winner, 2 losers, total +38.
        assert stats["winners"] == 1
        assert stats["losers"] == 2
        assert stats["total_pnl"] == 38.0
        assert stats["profit_factor"] == pytest.approx(95.0 / 57.0, abs=1e-3)

    def test_trade_stats_subtract_stored_fees_when_net_pnl_is_absent(self):
        """The gross-minus-fees fallback must subtract, not add, the fee.

        The stored-net path above cannot catch an inverted operator: these
        trades deliberately carry ``net_pnl=None`` so the ledger arithmetic is
        the only thing that decides the winner/loser split.  With a fee of 5 a
        gross -3 trade is a -8 loser; adding the fee would make it a +2 winner
        and flip both the win rate and the total.
        """
        gross_winner = _trade(30.0)
        gross_winner.fees = 10.0
        gross_winner.net_pnl = None
        gross_winner.id = 1
        gross_loser = _trade(-3.0)
        gross_loser.fees = 5.0
        gross_loser.net_pnl = None
        gross_loser.id = 2

        stats = compute_stats([gross_winner, gross_loser])

        # Net: +20, -8 → one winner, one loser, total +12.  With the fee added
        # instead of subtracted the figures would be +40 / +2 (two winners,
        # total +42, profit_factor infinite).
        assert stats["winners"] == 1
        assert stats["losers"] == 1
        assert stats["total_trades"] == 2
        assert stats["total_pnl"] == 12.0
        assert stats["win_rate"] == pytest.approx(0.5)
        assert stats["avg_winner"] == pytest.approx(20.0)
        assert stats["avg_loser"] == pytest.approx(-8.0)
        assert stats["profit_factor"] == pytest.approx(2.5)
        assert stats["max_consecutive_wins"] == 1
        assert stats["max_consecutive_losses"] == 1

    def test_calmar_ratio_zeroed_for_tiny_drawdown(self):
        equity = _equity_curve_from_returns([0.0200, -0.0005, 0.0150, 0.0100])

        stats = compute_stats([], equity_curve=equity)

        assert abs(stats["max_drawdown_pct"]) < 0.001
        assert stats["calmar_ratio"] == 0.0

    def test_intraday_sharpe_uses_daily_returns_not_bar_density(self):
        start = datetime(2024, 1, 1, 9, 30, tzinfo=timezone.utc)
        equity: list[EquityPoint] = []
        value = 100000.0
        for day in range(30):
            for bar in range(24):
                if bar == 23:
                    value *= 1.001
                elif bar % 7 == 0:
                    value *= 0.99995
                else:
                    value *= 1.00002
                equity.append(
                    EquityPoint(
                        time=(start + timedelta(days=day, minutes=bar)).isoformat(),
                        equity=value,
                    )
                )

        stats = compute_stats([], equity_curve=equity, risk_free_rate=0.04)
        daily_returns = _daily_returns_from_equity_curve(equity)

        assert stats["total_return"] > 0
        assert stats["sharpe_ratio"] > 0
        # One return per trading day, INCLUDING the first: the curve's first
        # observation is that day's opening equity, so resampling to the last
        # observation per day must not drop the day it belongs to. The old
        # expectation of 29 pinned exactly that loss.
        assert len(daily_returns) == 30

    def test_emit_supplied_risk_free_rate(self):
        stats = compute_stats([_trade(100)], risk_free_rate=0.0375)
        assert stats["risk_free_rate"] == pytest.approx(0.0375)


class TestFirstTradingDayReturn:
    """Three trading days must produce three daily returns, the first included.

    The daily equity build writes an inception point at the window start
    (00:00) and a close at 23:59:59.999999 of every day. Resampling to the last
    observation of each day dropped that inception point whenever the same day
    also carried a close, so the first day's return never reached the series: a
    first-day loss vanished, Sharpe and Sortino came out too high, and the size
    of the error depended on whether day one happened to be a loss.
    """

    @staticmethod
    def _curve() -> list[EquityPoint]:
        """The exact layout `build_daily_equity_curve` emits."""
        return [
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-01T23:59:59.999999+00:00", equity=99_000.0),
            EquityPoint(time="2024-01-02T23:59:59.999999+00:00", equity=99_990.0),
            EquityPoint(time="2024-01-03T23:59:59.999999+00:00", equity=100_989.9),
        ]

    @staticmethod
    def _curve_with_a_first_day_loss() -> list[EquityPoint]:
        """-2% on day one, then +3% and -1%: both ratios are well defined."""
        return [
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-01T23:59:59.999999+00:00", equity=98_000.0),
            EquityPoint(time="2024-01-02T23:59:59.999999+00:00", equity=100_940.0),
            EquityPoint(time="2024-01-03T23:59:59.999999+00:00", equity=99_930.6),
        ]

    def test_three_trading_days_produce_three_returns_including_the_first_loss(self):
        series = _daily_returns_series_from_equity_curve(self._curve())

        assert series is not None
        assert len(series) == 3, "the first trading day's return is missing"
        assert series.iloc[0] == pytest.approx(-0.01)
        assert series.iloc[1] == pytest.approx(0.01)
        assert series.iloc[2] == pytest.approx(0.01)

    def test_a_day_with_a_single_observation_gains_no_synthetic_return(self):
        """Only a day that carries an opening AND a close has a return."""
        curve = [
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-02T23:59:59.999999+00:00", equity=101_000.0),
            EquityPoint(time="2024-01-03T23:59:59.999999+00:00", equity=102_000.0),
        ]

        series = _daily_returns_series_from_equity_curve(curve)

        assert series is not None
        assert len(series) == 2
        assert series.iloc[0] == pytest.approx(0.01)

    def test_sharpe_and_sortino_drop_once_the_first_day_is_counted(self):
        """The defect direction: the collapsed series overstates both ratios."""
        series = _daily_returns_series_from_equity_curve(
            self._curve_with_a_first_day_loss()
        )
        assert series is not None
        observed = [float(value) for value in series]
        # What the resample-to-last produced: the two later days only.
        collapsed = [0.03, -0.01]

        assert observed == pytest.approx([-0.02, 0.03, -0.01])
        assert _sharpe_manual(observed, 0.0, periods_per_year=252) < _sharpe_manual(
            collapsed, 0.0, periods_per_year=252
        )
        assert _sortino_manual(observed, 0.0, periods_per_year=252) < _sortino_manual(
            collapsed, 0.0, periods_per_year=252
        )

    def test_compute_stats_reports_the_sharpe_of_all_three_days(self):
        stats = compute_stats([], equity_curve=self._curve(), risk_free_rate=0.0)

        series = _daily_returns_series_from_equity_curve(self._curve())
        assert series is not None
        assert stats["equity_return_frequency"] == "daily"
        # No symbol context: the convention falls back to the non-crypto
        # 252-period annualisation on the Monday–Friday trading-day grid.
        assert stats["equity_return_periods_per_year"] == pytest.approx(252.0)
        assert stats["sharpe_ratio"] == pytest.approx(
            _sharpe_manual(
                [float(value) for value in series], 0.0, periods_per_year=252
            ),
            abs=1e-4,
        )
        assert stats["sortino_ratio"] == pytest.approx(
            _sortino_manual(
                [float(value) for value in series], 0.0, periods_per_year=252
            ),
            abs=1e-4,
        )


class TestTradingDaySharpeConvention:
    """#229 maintainer decision (2026-11-22): calendar-filled weekend/holiday
    zero-return rows are dropped before Sharpe/Sortino, which then
    annualise at 252 for equities/FX/CFDs and 365 for 24/7 crypto, with the
    asset class taken from the existing venue-calendar classification.
    """

    @staticmethod
    def _business_day_curve(seed: int = 1, days: int = 500):
        import numpy as np
        import pandas as pd

        rng = np.random.default_rng(seed)
        bdays = pd.bdate_range("2023-01-02", periods=days, tz="UTC")
        returns = rng.normal(0.0008, 0.01, len(bdays))
        equity = 100_000.0 * np.cumprod(1 + returns)
        return [
            EquityPoint(time=ts.isoformat(), equity=float(eq))
            for ts, eq in zip(bdays, equity, strict=True)
        ], returns

    @staticmethod
    def _calendar_filled(curve: list[EquityPoint]) -> list[EquityPoint]:
        """One point per calendar day, flat equity carried across gaps —
        the shape ``attach_daily_equity`` publishes."""
        import pandas as pd

        by_day = {
            pd.Timestamp(point.time).normalize(): point.equity for point in curve
        }
        start, end = min(by_day), max(by_day)
        filled = []
        last = None
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            if day.normalize() in by_day:
                last = by_day[day.normalize()]
            filled.append(EquityPoint(time=day.isoformat(), equity=last))
        return filled

    @staticmethod
    def _series_values(stats_curve: list[EquityPoint], **kwargs) -> list[float]:
        series = _daily_returns_series_from_equity_curve(stats_curve, **kwargs)
        assert series is not None
        return [float(value) for value in series]

    @staticmethod
    def _expected_sharpe(values: list[float], periods: float) -> float:
        mean = sum(values) / len(values)
        std = (sum((value - mean) ** 2 for value in values) / (len(values) - 1)) ** 0.5
        return mean / std * math.sqrt(periods)

    def test_calendar_filled_curve_drops_weekend_rows(self):
        """Weekend/holiday filler rows must not reach Sharpe/Sortino: the
        calendar-filled production shape and the observed-day shape produce
        the same trading-day return series."""
        observed, _returns = self._business_day_curve(seed=7, days=260)
        filled = self._calendar_filled(observed)

        periods, trading_dates = _resolve_return_convention(
            equity_curve=filled,
            symbols=None,
            data_source=None,
            asset_class=None,
            data_dir=None,
        )
        assert periods == pytest.approx(252.0)
        filled_series = _daily_returns_series_from_equity_curve(
            filled, trading_dates=trading_dates
        )
        # The observed curve gets the same filter: resampling to daily
        # forward-fills weekend rows into it just the same, so both shapes
        # must drop non-trading days before the values are compared.
        observed_series = _daily_returns_series_from_equity_curve(
            observed, trading_dates=trading_dates
        )
        assert filled_series is not None and observed_series is not None
        # No Saturday/Sunday survives the filter; the values are identical
        # because the weekend rows were pure zero-return filler.
        assert all(ts.weekday() < 5 for ts in filled_series.index)
        assert list(filled_series.values) == pytest.approx(
            list(observed_series.values), rel=1e-9
        )

    def test_business_day_curve_annualises_at_252(self):
        curve, _returns = self._business_day_curve(seed=1, days=500)
        stats = compute_stats([], equity_curve=curve)

        assert stats["equity_return_periods_per_year"] == pytest.approx(252.0)
        values = self._series_values(
            curve,
            trading_dates=_resolve_return_convention(
                equity_curve=curve,
                symbols=None,
                data_source=None,
                asset_class=None,
                data_dir=None,
            )[1],
        )
        assert stats["sharpe_ratio"] == pytest.approx(
            self._expected_sharpe(values, 252.0), abs=1e-4
        )

    def test_crypto_book_keeps_every_day_and_annualises_at_365(self):
        """A 24/7 crypto book has no closed days: weekend rows are real
        observations and stay, and the annualisation is sqrt(365)."""
        import numpy as np
        import pandas as pd

        rng = np.random.default_rng(3)
        days = pd.date_range("2022-01-01", periods=400, freq="D", tz="UTC")
        returns = rng.normal(0.0005, 0.02, len(days))
        equity = 100_000.0 * np.cumprod(1 + returns)
        curve = [
            EquityPoint(time=ts.isoformat(), equity=float(eq))
            for ts, eq in zip(days, equity, strict=True)
        ]

        stats = compute_stats([], equity_curve=curve, symbols=["BTCUSD"])

        assert stats["equity_return_periods_per_year"] == pytest.approx(365.0)
        periods, trading_dates = _resolve_return_convention(
            equity_curve=curve,
            symbols=["BTCUSD"],
            data_source=None,
            asset_class=None,
            data_dir=None,
        )
        assert periods == pytest.approx(365.0)
        values = self._series_values(curve, trading_dates=trading_dates)
        # Every calendar day survives: 400 daily points -> 399 returns.
        assert len(values) == 399
        assert stats["sharpe_ratio"] == pytest.approx(
            self._expected_sharpe(values, 365.0), abs=1e-4
        )

    def test_us_equity_symbol_drops_exchange_holidays(self):
        """A resolved venue calendar removes holiday rows too, not just
        weekends: NYSE is closed on 2024-07-04."""
        import pandas as pd

        days = pd.date_range("2024-06-28", "2024-07-08", freq="D", tz="UTC")
        curve = [
            EquityPoint(time=ts.isoformat(), equity=100_000.0 * (1.001**i))
            for i, ts in enumerate(days)
        ]

        stats = compute_stats(
            [], equity_curve=curve, symbols=["AAPL"], data_source="yfinance"
        )
        periods, trading_dates = _resolve_return_convention(
            equity_curve=curve,
            symbols=["AAPL"],
            data_source="yfinance",
            asset_class=None,
            data_dir=None,
        )
        assert periods == pytest.approx(252.0)
        assert __import__("datetime").date(2024, 7, 4) not in trading_dates
        series = _daily_returns_series_from_equity_curve(
            curve, trading_dates=trading_dates
        )
        assert series is not None
        assert all(ts.date() != __import__("datetime").date(2024, 7, 4) for ts in series.index)
        assert stats["equity_return_periods_per_year"] == pytest.approx(252.0)

    def test_unresolvable_venue_falls_back_to_weekday_grid(self):
        """Unknown venues are never treated as 24/7: weekends still drop
        and the book annualises at 252."""
        curve, _returns = self._business_day_curve(seed=13, days=120)
        filled = self._calendar_filled(curve)

        stats = compute_stats(
            [], equity_curve=filled, symbols=["NOTASYMBOL"]
        )

        assert stats["equity_return_periods_per_year"] == pytest.approx(252.0)
        series = _daily_returns_series_from_equity_curve(
            filled,
            trading_dates=_resolve_return_convention(
                equity_curve=filled,
                symbols=["NOTASYMBOL"],
                data_source=None,
                asset_class=None,
                data_dir=None,
            )[1],
        )
        assert series is not None
        assert all(ts.weekday() < 5 for ts in series.index)

    def test_mixed_book_annualises_at_252(self):
        """Crypto + non-crypto is not a 24/7 book: the conservative 252
        convention applies."""
        curve, _returns = self._business_day_curve(seed=17, days=120)

        stats = compute_stats(
            [], equity_curve=curve, symbols=["BTCUSD", "EURUSD"]
        )

        assert stats["equity_return_periods_per_year"] == pytest.approx(252.0)

    def test_fx_sunday_session_pnl_folds_into_monday_not_deleted(self):
        """An FX book's Sunday-evening UTC session carries real P&L but is
        not a labelled trading day (FX daily bars are NY-close Mon-Fri).
        Filtering returns would delete it; filtering equity levels folds it
        into the next trading day's return, so the series still compounds
        to the run's total return."""
        # 2024-01-05 is a Friday, 2024-01-07 a Sunday. FX opens Sunday
        # 17:00 ET (= 22:00 UTC in January), so the Sunday-night UTC stamp
        # below is inside the trading week but outside every Mon-Fri bar.
        curve = [
            EquityPoint(time="2024-01-05T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-05T21:00:00+00:00", equity=100_200.0),
            EquityPoint(time="2024-01-07T23:00:00+00:00", equity=100_600.0),
            EquityPoint(time="2024-01-08T21:00:00+00:00", equity=101_200.0),
            EquityPoint(time="2024-01-09T21:00:00+00:00", equity=100_800.0),
        ]

        periods, trading_dates = _resolve_return_convention(
            equity_curve=curve,
            symbols=["EURUSD"],
            data_source=None,
            asset_class="fx",
            data_dir=None,
        )
        assert periods == pytest.approx(252.0)
        series = _daily_returns_series_from_equity_curve(
            curve, trading_dates=trading_dates
        )

        assert series is not None
        assert all(
            ts.date() != __import__("datetime").date(2024, 1, 7)
            for ts in series.index
        )
        assert float(series.iloc[0]) == pytest.approx(0.002)
        # Monday's return spans Friday's close -> Monday's close and so
        # includes the Sunday session's +0.4%.
        assert float(series.iloc[1]) == pytest.approx(
            101_200.0 / 100_200.0 - 1.0
        )
        compounded = math.prod(1.0 + float(value) for value in series) - 1.0
        assert compounded == pytest.approx(100_800.0 / 100_000.0 - 1.0)

    def test_curve_ending_mid_session_keeps_the_final_day(self):
        """A curve whose last bar has not closed yet still carries that
        day's P&L: the venue calendar only labels CLOSED daily bars, so the
        last observed day must be kept explicitly."""
        curve = [
            EquityPoint(time="2024-01-08T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-08T21:00:00+00:00", equity=100_100.0),
            EquityPoint(time="2024-01-09T21:00:00+00:00", equity=100_300.0),
            EquityPoint(time="2024-01-10T12:00:00+00:00", equity=100_450.0),
        ]

        _periods, trading_dates = _resolve_return_convention(
            equity_curve=curve,
            symbols=["EURUSD"],
            data_source=None,
            asset_class="fx",
            data_dir=None,
        )
        # Wednesday 2024-01-10's 17:00 ET bar boundary (22:00 UTC) is after
        # the last stamp, so the calendar does not label the day.
        assert __import__("datetime").date(2024, 1, 10) not in trading_dates

        series = _daily_returns_series_from_equity_curve(
            curve, trading_dates=trading_dates
        )

        assert series is not None
        assert series.index[-1].date() == __import__("datetime").date(2024, 1, 10)
        assert float(series.iloc[-1]) == pytest.approx(
            100_450.0 / 100_300.0 - 1.0
        )
        compounded = math.prod(1.0 + float(value) for value in series) - 1.0
        assert compounded == pytest.approx(100_450.0 / 100_000.0 - 1.0)

    def test_unknown_venue_weekend_pnl_folds_into_monday(self):
        """The Monday-Friday fallback for unresolvable venues must not
        delete real weekend P&L either: it folds into Monday's return."""
        curve = [
            EquityPoint(time="2024-01-05T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-05T23:00:00+00:00", equity=100_100.0),
            EquityPoint(time="2024-01-07T12:00:00+00:00", equity=100_300.0),
            EquityPoint(time="2024-01-08T23:00:00+00:00", equity=100_500.0),
        ]

        periods, trading_dates = _resolve_return_convention(
            equity_curve=curve,
            symbols=["NOTASYMBOL"],
            data_source=None,
            asset_class=None,
            data_dir=None,
        )
        assert periods == pytest.approx(252.0)
        assert __import__("datetime").date(2024, 1, 7) not in trading_dates

        series = _daily_returns_series_from_equity_curve(
            curve, trading_dates=trading_dates
        )

        assert series is not None
        assert float(series.iloc[1]) == pytest.approx(
            100_500.0 / 100_100.0 - 1.0
        )
        compounded = math.prod(1.0 + float(value) for value in series) - 1.0
        assert compounded == pytest.approx(100_500.0 / 100_000.0 - 1.0)

    def test_too_few_returns_publish_undefined_ratios_as_null(self):
        """A metric named in `undefined_metrics` must publish null, not the
        0.0 its local variable initialised to — a fabricated 0.0 reads as
        an honest measurement to ranking and parity checks."""
        curve = [
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-01T12:00:00+00:00", equity=100_100.0),
        ]

        stats = compute_stats([], equity_curve=curve)

        assert stats["sharpe_ratio"] is None
        assert "sharpe_ratio" in stats["undefined_metrics"]

class TestMaxConsecutiveLosses:
    def test_no_losses(self):
        assert _max_consecutive([10, 20, 30], positive=False) == 0

    def test_all_losses(self):
        assert _max_consecutive([-10, -20, -30], positive=False) == 3

    def test_mixed(self):
        assert _max_consecutive([10, -5, -3, 20, -1, -2, -3, 10], positive=False) == 3

    def test_empty(self):
        assert _max_consecutive([], positive=False) == 0

    def test_consecutive_wins(self):
        assert _max_consecutive([10, 20, 30, -5, 10], positive=True) == 3


class TestMaxDrawdown:
    def test_no_drawdown(self):
        assert _max_drawdown_pct_manual([100, 110, 120, 130]) == 0.0

    def test_simple_drawdown(self):
        dd = _max_drawdown_pct_manual([100, 110, 100, 120])
        assert abs(dd - (10 / 110)) < 0.001  # ~0.0909

    def test_single_point(self):
        assert _max_drawdown_pct_manual([100]) == 0.0


class TestDailyReturnsHelper:
    """Pin the raw period-return fallback used when no daily series exists."""

    def test_period_over_period_returns(self):
        assert _daily_returns([100.0, 110.0, 99.0]) == pytest.approx([0.1, -0.1])

    def test_non_positive_previous_equity_is_flat_not_dropped(self):
        assert _daily_returns([0.0, 10.0, 5.0]) == pytest.approx([0.0, -0.5])

    def test_short_series_has_no_returns(self):
        assert _daily_returns([]) == []
        assert _daily_returns([100.0]) == []

    def test_equity_curve_falls_back_when_no_daily_series_exists(self):
        curve = [
            EquityPoint(time="2024-01-01T00:00:00Z", equity=0.0),
            EquityPoint(time="2024-01-02T00:00:00Z", equity=10.0),
        ]

        assert _daily_returns_series_from_equity_curve(curve) is None
        assert _daily_returns_from_equity_curve(curve) == [0.0]


class TestComputeStatsForResult:
    def test_convenience_wrapper(self):
        result = BacktestResult(
            meta=BacktestMeta(
                id="test",
                created_at="2026-01-01T00:00:00Z",
                engine="vectorbt",
                strategies=["test"],
                backtest_start="2021-01-01",
                backtest_end="2021-12-31",
                initial_capital=100000,
            ),
            trades=[_trade(100), _trade(-50)],
            equity_curve=[
                EquityPoint(time="2021-01-01", equity=100000),
                EquityPoint(time="2021-01-02", equity=100100),
                EquityPoint(time="2021-01-03", equity=100050),
            ],
        )
        stats = compute_stats_for_result(result)
        assert stats["total_trades"] == 2
        assert stats["total_pnl"] == 50.0


class TestNativeStatsFractionScale:
    """#318/#672: ``validation/reference.py::FRACTION_SCALE_FRAMEWORKS`` lists
    ``"native"``, so a stored native artifact's stats must be fraction-scale
    (0.01 = 1%), never percent-scale. ``merge_canonical_stats`` is the
    finalisation step every native run goes through
    (``runner/cli.py``, ``runner/job.py``, ``runner/backtest_grid.py``);
    pin that it overwrites percent-scale engine stats with fractions."""

    def test_native_result_stats_are_fractions_after_canonical_merge(self):
        result = BacktestResult(
            meta=BacktestMeta(
                id="native-fraction",
                created_at="2026-01-01T00:00:00Z",
                engine="native",
                strategies=["test"],
                backtest_start="2021-01-01",
                backtest_end="2021-12-31",
                initial_capital=100000,
            ),
            trades=[_trade(100), _trade(-50)],
            stats={"win_rate": 50.0, "total_return": 0.05},  # percent-scale junk
            equity_curve=[
                EquityPoint(time="2021-01-01", equity=100000),
                EquityPoint(time="2021-01-02", equity=100100),
                EquityPoint(time="2021-01-03", equity=100050),
            ],
        )
        merge_canonical_stats(result)
        assert result.stats["win_rate"] == pytest.approx(0.5)
        assert result.stats["total_return"] == pytest.approx(0.0005)


class TestTotalReturnDefinitionConsistency:
    """Mutation hardening (F17): total_return is the equity-endpoint ratio."""

    def test_total_return_uses_equity_endpoints_not_daily_product(self):
        """Intraday dips must not change total_return.

        The daily-resampled product only sees the LAST point per day, so an
        intraday drawdown that recovers (100k → 90k → 111k same day) would
        produce a different number than the documented equity-endpoint
        definition. Pin the endpoint ratio.
        """
        equity = [
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-01T12:00:00+00:00", equity=90_000.0),
            EquityPoint(time="2024-01-01T23:00:00+00:00", equity=111_000.0),
            EquityPoint(time="2024-01-02T00:00:00+00:00", equity=121_000.0),
        ]
        stats = compute_stats([], equity_curve=equity)
        assert stats["total_return"] == pytest.approx(0.21, rel=1e-9), (
            "total_return must be the equity-endpoint ratio (121k/100k - 1), "
            "not the daily-resampled compounded product (0.09)"
        )


class TestCalmarAndQsFallback:
    """Mutation hardening (F17): Calmar definition + QS-without-daily-series."""

    def test_calmar_uses_cagr_not_observation_annualized_return(self):
        """Calmar must divide elapsed-time CAGR by max drawdown.

        Kills the mutant that swaps CAGR for an observation-count annualized
        total return — the two diverge whenever the equity curve's cadence
        differs from 252 points/year.
        """
        # 2 years with a genuine drawdown (peak → -20% trough → recovery → pump)
        equity = [
            EquityPoint(time="2022-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2022-07-01T00:00:00+00:00", equity=80_000.0),
            EquityPoint(time="2023-01-01T00:00:00+00:00", equity=100_000.0),
            EquityPoint(time="2024-01-01T00:00:00+00:00", equity=150_000.0),
        ]
        stats = compute_stats([], equity_curve=equity)
        assert stats["max_drawdown_pct"] != 0, "fixture must contain a drawdown"
        expected_calmar = stats["cagr"] / abs(stats["max_drawdown_pct"])
        # Output values are rounded (calmar 4dp, cagr 6dp); allow the
        # recomputed ratio to differ by the rounding slack.
        assert stats["calmar_ratio"] == pytest.approx(expected_calmar, abs=2e-4), (
            "calmar_ratio must equal cagr / |max_drawdown_pct| (elapsed-time "
            "definition, shared by both code paths)"
        )

    def test_qs_installed_but_unparseable_times_declare_the_ratios_undefined(self):
        """Unparseable timestamps must not publish an annualised ratio.

        **Why this test was rewritten (it pinned wrong behaviour).** The earlier
        version asserted that the unparseable curve published the SAME
        sqrt(252)-annualised Sharpe as the daily one (ADR D5 parity). That
        parity is only true if the bars happen to be daily, which is exactly
        what an unreadable clock makes unknowable: hourly bars annualised with
        252 periods per year overstate Sharpe by ~sqrt(6.5), weekly bars
        understate it. A number that looks measured but rests on a guessed
        period is worse than no number, so the ratios are now declared
        undefined and published as null, not a fabricated 0.0 (#349 review).

        The p-value is a t-test on the raw observation returns and does not
        depend on the period, so it stays defined and equal to the daily one.
        """
        returns = [
            0.012, -0.008, 0.004, -0.011, 0.006, 0.002,
            -0.003, 0.009, 0.001, -0.002, 0.005, -0.001,
        ]

        def _equities():
            values = [100_000.0]
            for value in returns:
                values.append(values[-1] * (1 + value))
            return values

        start = datetime(2021, 1, 1, tzinfo=timezone.utc)
        unparseable = [
            EquityPoint(time=f"not-a-timestamp-{index}", equity=equity)
            for index, equity in enumerate(_equities())
        ]
        daily = [
            EquityPoint(
                time=(start + timedelta(days=index)).isoformat(), equity=equity
            )
            for index, equity in enumerate(_equities())
        ]

        # A crypto symbol keeps every calendar day (24/7 venue) and
        # annualises at 365, so the daily series still carries all twelve
        # returns and the p-values stay comparable.
        unknown = compute_stats(
            [], equity_curve=unparseable, risk_free_rate=0.04, symbols=["BTCUSD"]
        )
        daily_stats = compute_stats(
            [], equity_curve=daily, risk_free_rate=0.04, symbols=["BTCUSD"]
        )

        assert daily_stats["equity_return_frequency"] == "daily"
        assert daily_stats["equity_return_periods_per_year"] == pytest.approx(365.0)
        assert unknown["equity_return_frequency"].startswith("unknown")
        daily_series = _daily_returns_series_from_equity_curve(daily)
        assert daily_series is not None
        assert daily_stats["sharpe_ratio"] == pytest.approx(
            _sharpe_manual(returns, 0.04, periods_per_year=365.0), abs=1e-4
        )
        assert "sharpe_ratio" not in daily_stats["undefined_metrics"]
        for metric in ("sharpe_ratio", "sortino_ratio", "psr"):
            assert metric in unknown["undefined_metrics"], metric
        assert unknown["sharpe_ratio"] is None
        assert unknown["sortino_ratio"] is None
        assert "p_value" not in unknown["undefined_metrics"]
        assert unknown["p_value"] == pytest.approx(daily_stats["p_value"], abs=1e-6)

    def test_unknown_frequency_states_why_the_period_assumption_is_unverified(self):
        """`equity_return_frequency` must name the reason, not just "unknown"."""
        unparseable = [
            EquityPoint(time=f"not-a-timestamp-{index}", equity=100_000.0 * (1.001**index))
            for index in range(40)
        ]

        stats = compute_stats([], equity_curve=unparseable, risk_free_rate=0.04)

        assert stats["equity_return_frequency"] == (
            "unknown:unparseable_equity_timestamps"
        ), (
            "the payload must say the equity curve had no readable clock, so a "
            "consumer can see the annualisation was a stated assumption rather "
            "than a fact read off the data"
        )
        # A known frequency stays a bare token, so existing consumers keep
        # matching on it.
        assert stats["undefined_metrics"] is not None
        known = _equity_curve_from_returns([0.01, -0.005, 0.004] * 4)
        assert compute_stats([], equity_curve=known)["equity_return_frequency"] == "daily"

    def test_describe_return_frequency_is_a_no_op_without_a_reason(self):
        from runner.stats import (
            UNKNOWN_RETURN_FREQUENCY,
            _describe_return_frequency,
        )

        assert _describe_return_frequency("daily", None) == "daily"
        assert _describe_return_frequency("none", None) == "none"
        assert _describe_return_frequency(UNKNOWN_RETURN_FREQUENCY, "why") == "unknown:why"

    def test_sharpe_manual_requires_the_annualisation_periods(self):
        """#229: the annualisation density is a required input, not a default.

        The old fixed sqrt(252) understated business-day Sharpes by
        sqrt(252/365); ``periods_per_year`` must be supplied explicitly so a
        caller cannot silently reintroduce a guessed period. The ratio still
        has no ``annualization_factor`` knob — the per-period variant that
        published a raw mean/std under the name "Sharpe" stays unreachable.
        """
        import inspect

        from runner.stats import _sortino_manual

        for helper in (_sharpe_manual, _sortino_manual):
            parameters = inspect.signature(helper).parameters
            assert "annualization_factor" not in parameters
            assert parameters["periods_per_year"].kind is inspect.Parameter.KEYWORD_ONLY
            assert parameters["periods_per_year"].default is inspect.Parameter.empty

        # The density scales the annualized ratio by exactly sqrt(density).
        returns = [0.012, -0.008, 0.004, -0.011, 0.006, 0.002]
        daily = _sharpe_manual(returns, 0.0, periods_per_year=365.25)
        business = _sharpe_manual(returns, 0.0, periods_per_year=252.0)
        assert daily == pytest.approx(business * math.sqrt(365.25 / 252.0))
        assert daily != pytest.approx(daily / math.sqrt(365.25))


class TestWithoutQuantStats:
    """The fallback path a bare install runs.

    `runner.stats` branches on `HAS_QUANTSTATS`; with quantstats installed the
    manual branch is dead code in this environment, so a regression there would
    only surface on a machine that lacks the optional dependency. These tests
    force the flag off and pin the same parity contract as the QS path.
    """

    @staticmethod
    def _compute_without_quantstats(monkeypatch, **kwargs):
        import runner.stats as stats_module

        monkeypatch.setattr(stats_module, "HAS_QUANTSTATS", False)
        return stats_module.compute_stats(**kwargs)

    def test_fallback_matches_the_quantstats_definition_for_a_daily_curve(self, monkeypatch):
        """No optional dependency must not mean a different Sharpe.

        Both branches are documented to publish the same daily-resampled,
        asset-class-annualized ratio. Force the flag off and compare against
        the manual helpers directly: a fallback that silently returned the
        default 0.0 would pass any "is a number" assertion but not this one.
        A crypto symbol keeps every calendar day so the eight returns all
        survive the trading-day filter.
        """
        returns = [0.012, -0.008, 0.004, -0.011, 0.006, 0.002, -0.003, 0.009]
        curve = _equity_curve_from_returns(returns)

        stats = self._compute_without_quantstats(
            monkeypatch,
            trades=[],
            equity_curve=curve,
            risk_free_rate=0.04,
            symbols=["BTCUSD"],
        )

        assert stats["equity_return_frequency"] == "daily"
        series = _daily_returns_series_from_equity_curve(curve)
        assert series is not None
        periods = 365.0
        # The payload rounds `sharpe_ratio` to four decimals (stats.py),
        # so the tolerance is that rounding floor, not the float equality.
        assert stats["sharpe_ratio"] == pytest.approx(
            _sharpe_manual(returns, 0.04, periods_per_year=periods), abs=1e-4
        )
        assert stats["sortino_ratio"] == pytest.approx(
            _sortino_manual(returns, 0.04, periods_per_year=periods), abs=1e-4
        )
        assert "sharpe_ratio" not in stats["undefined_metrics"]

    @pytest.mark.parametrize(
        "returns",
        [
            [0.004, 0.012, 0.006, 0.002, 0.003, 0.009, 0.001, 0.002, 0.005, 0.007, 0.011],
            [0.001] * 11,
            [0.0] * 11,
        ],
        ids=["no_losing_day", "constant_growth", "flat"],
    )
    def test_fallback_leaves_the_same_ratios_undefined_as_quantstats(self, monkeypatch, returns):
        """A ratio without a denominator is undefined, not 0 and not 1e14.

        Runs on a bare install too: there both calls take the fallback path.
        """
        kwargs = {
            "trades": [],
            "equity_curve": _equity_curve_from_returns(returns),
            "risk_free_rate": 0.0,
            "symbols": ["BTCUSD"],
        }

        default = compute_stats(**kwargs)
        fallback = self._compute_without_quantstats(monkeypatch, **kwargs)

        for stats in (default, fallback):
            assert stats["sortino_ratio"] is None
            assert "sortino_ratio" in stats["undefined_metrics"]
            if len(set(returns)) == 1:
                assert stats["sharpe_ratio"] is None
                assert "sharpe_ratio" in stats["undefined_metrics"]
        assert fallback["sharpe_ratio"] == default["sharpe_ratio"]
        assert fallback["undefined_metrics"] == default["undefined_metrics"]

    def test_fallback_publishes_the_same_risk_metrics_as_quantstats(self, monkeypatch):
        """One definition per metric (#282), also for the skew-sensitive PSR."""
        pytest.importorskip("quantstats.stats")
        returns = [0.012, -0.008, 0.004, -0.031, 0.006, 0.002, -0.003, 0.009, 0.001, -0.002, 0.005]
        kwargs = {
            "trades": [],
            "equity_curve": _equity_curve_from_returns(returns),
            "risk_free_rate": 0.04,
            "symbols": ["BTCUSD"],
        }

        with_quantstats = compute_stats(**kwargs)
        fallback = self._compute_without_quantstats(monkeypatch, **kwargs)

        assert fallback["psr"] is not None
        for metric in (
            "sharpe_ratio",
            "sortino_ratio",
            "calmar_ratio",
            "max_drawdown_pct",
            "psr",
            "p_value",
        ):
            assert fallback[metric] == with_quantstats[metric], metric

    def test_fallback_declares_the_ratios_undefined_when_the_clock_is_unparseable(
        self, monkeypatch
    ):
        """The no-quantstats path must agree with the quantstats path.

        Same contract as the quantstats-installed test above, on the branch a
        bare install executes: no period can be read, so no annualised ratio is
        published (it used to be sqrt(252)-annualised on the raw bars, wrong for
        any non-daily spacing).
        """
        returns = [
            0.012, -0.008, 0.004, -0.011, 0.006, 0.002,
            -0.003, 0.009, 0.001, -0.002, 0.005, -0.001,
        ]
        values = [100_000.0]
        for value in returns:
            values.append(values[-1] * (1 + value))
        unparseable = [
            EquityPoint(time=f"not-a-timestamp-{index}", equity=equity)
            for index, equity in enumerate(values)
        ]

        stats = self._compute_without_quantstats(
            monkeypatch, trades=[], equity_curve=unparseable, risk_free_rate=0.04
        )

        assert stats["equity_return_frequency"] == (
            "unknown:unparseable_equity_timestamps"
        )
        for metric in ("sharpe_ratio", "sortino_ratio", "psr"):
            assert metric in stats["undefined_metrics"], metric
        assert stats["sharpe_ratio"] is None
        assert stats["sortino_ratio"] is None
        assert "p_value" not in stats["undefined_metrics"]

    def test_fallback_declares_metrics_undefined_for_a_one_point_curve(self, monkeypatch):
        """One observation cannot produce a ratio; the payload must say so.

        `undefined_metrics` is the machine-readable half of the contract, so an
        empty set here would let a consumer read the default 0.0 as a real
        measurement.
        """
        curve = [EquityPoint(time="2021-01-01T00:00:00+00:00", equity=100_000.0)]

        stats = self._compute_without_quantstats(
            monkeypatch, trades=[], equity_curve=curve, risk_free_rate=0.04
        )

        assert stats["undefined_metrics"] is not None
        for metric in ("sharpe_ratio", "sortino_ratio", "psr", "p_value"):
            assert metric in stats["undefined_metrics"]

    def test_fallback_without_a_curve_marks_the_whole_metric_set_undefined(self, monkeypatch):
        """No equity curve at all is the extreme case of "cannot be computed"."""
        stats = self._compute_without_quantstats(monkeypatch, trades=[], equity_curve=[])

        assert stats["equity_return_frequency"] == "none"
        assert stats["undefined_metrics"] is not None
        for metric in (
            "max_drawdown_pct",
            "sharpe_ratio",
            "sortino_ratio",
            "calmar_ratio",
            "cagr",
            "total_return",
            "psr",
            "p_value",
        ):
            assert metric in stats["undefined_metrics"]


class TestPeriodBounds:
    """The annualization window must cover the whole configured end day."""

    def test_date_only_end_is_extended_to_end_of_day(self):
        start_dt, end_dt = _resolve_backtest_period_bounds(
            equity_curve=[],
            trades=[],
            backtest_start="2024-01-01",
            backtest_end="2024-12-31",
        )

        assert start_dt.isoformat() == "2024-01-01T00:00:00+00:00"
        assert end_dt.isoformat() == "2024-12-31T23:59:59.999999+00:00"

    def test_explicit_end_instant_is_not_extended(self):
        _, end_dt = _resolve_backtest_period_bounds(
            equity_curve=[],
            trades=[],
            backtest_start="2024-01-01",
            backtest_end="2024-12-31T12:00:00+00:00",
        )

        assert end_dt.isoformat() == "2024-12-31T12:00:00+00:00"


def _moments_curve(daily_equities: list[float]) -> list:
    import pandas as pd

    from shared.models import EquityPoint

    days = pd.date_range("2024-01-01", periods=len(daily_equities), freq="D", tz="UTC")
    return [
        EquityPoint(time=day.isoformat(), equity=value)
        for day, value in zip(days, daily_equities, strict=True)
    ]


def test_daily_returns_moments_match_a_hand_built_series():
    """Issue #164: the moments feed the deflated Sharpe ratio."""
    from runner.stats import _daily_returns_series_from_equity_curve, daily_returns_moments

    curve = _moments_curve([100.0, 101.0, 100.5, 102.0, 101.0, 103.5, 103.0, 105.0])
    returns = _daily_returns_series_from_equity_curve(curve)
    values = [float(v) for v in returns]
    n = len(values)
    mean = sum(values) / n
    sample_std = (sum((v - mean) ** 2 for v in values) / (n - 1)) ** 0.5

    moments = daily_returns_moments(curve)

    assert moments["count"] == n
    assert moments["sharpe_per_obs"] == pytest.approx(mean / sample_std)
    assert moments["skew"] == pytest.approx(float(returns.skew()))
    assert moments["kurtosis"] == pytest.approx(float(returns.kurtosis()) + 3.0)
    # Not annualised: far below the sqrt(252)-scaled figure.
    assert abs(moments["sharpe_per_obs"]) < abs(mean / sample_std) * 252**0.5


def test_daily_returns_moments_agree_with_the_reported_psr():
    """One trial, no selection: DSR from these moments equals the stats PSR."""
    from runner.optimization_diagnostics import deflated_sharpe_ratio
    from runner.stats import (
        _daily_returns_series_from_equity_curve,
        _probabilistic_sharpe,
        daily_returns_moments,
    )

    equities = [100.0]
    for step in [0.4, -0.2, 0.7, 0.1, -0.5, 0.9, 0.3, -0.1, 0.6, 0.2, -0.3, 0.8]:
        equities.append(equities[-1] * (1 + step / 100))
    curve = _moments_curve(equities)
    moments = daily_returns_moments(curve)
    dsr = deflated_sharpe_ratio(
        sr=moments["sharpe_per_obs"],
        t=moments["count"],
        skew=moments["skew"],
        kurt=moments["kurtosis"],
        n=1,
        var_sr=0.0,
    )
    psr = _probabilistic_sharpe(_daily_returns_series_from_equity_curve(curve))
    assert psr is not None
    assert dsr == pytest.approx(psr)


def test_daily_returns_moments_undefined_cases_return_none():
    from runner.stats import daily_returns_moments

    assert daily_returns_moments([]) is None
    assert daily_returns_moments(_moments_curve([100.0])) is None
    assert daily_returns_moments(_moments_curve([100.0, 100.0, 100.0, 100.0, 100.0])) is None


def test_daily_returns_moments_need_four_observations_for_kurtosis():
    """Sample skew needs 3 and sample kurtosis 4 daily returns: fewer are undefined.

    Pins the documented minimum so a two- or three-return curve is reported as
    uncomputable rather than getting NaN moments.
    """
    from runner.stats import daily_returns_moments
    from shared.models import EquityPoint

    def curve(values):
        return [
            EquityPoint(time=f"2024-01-{day:02d}T00:00:00+00:00", equity=value)
            for day, value in enumerate(values, start=1)
        ]

    assert daily_returns_moments(curve([100.0, 101.0, 100.5])) is None  # 2 returns
    assert daily_returns_moments(curve([100.0, 101.0, 100.5, 102.0])) is None  # 3
    four = daily_returns_moments(curve([100.0, 101.0, 100.5, 102.0, 101.0]))
    assert four is not None and four["count"] == 4


def test_one_sided_p_value_failure_is_logged_with_traceback(caplog):
    """A p-value failure degrades to the conservative 1.0 but must not be silent."""
    import logging

    import runner.stats as stats_module

    with caplog.at_level(logging.DEBUG, logger="runner.stats"):
        result = stats_module._one_sided_p_value([object()])  # float(object()) raises
    assert result == 1.0
    record = next(r for r in caplog.records if "p-value" in r.getMessage())
    assert record.exc_info is not None


def test_safe_qs_failure_is_logged_with_traceback(caplog):
    """A QuantStats failure is unknown (None), not a measured 0.0."""
    import logging

    import pandas as pd

    import runner.stats as stats_module

    def boom(returns, **kwargs):
        raise RuntimeError("qs exploded")

    undefined: set[str] = set()
    with caplog.at_level(logging.DEBUG, logger="runner.stats"):
        assert (
            stats_module._safe_qs(
                boom,
                pd.Series([0.01, -0.02]),
                undefined_metrics=undefined,
                metric_name="sharpe_ratio",
            )
            is None
        )
    assert "sharpe_ratio" in undefined
    record = next(r for r in caplog.records if "QuantStats" in r.getMessage())
    assert record.exc_info is not None


def test_safe_qs_non_finite_result_is_unknown_not_zero():
    """A NaN/inf QuantStats return is unknown (None + named), never 0.0."""
    import pandas as pd

    import runner.stats as stats_module

    for bad in (float("nan"), float("inf"), float("-inf")):
        undefined: set[str] = set()
        result = stats_module._safe_qs(
            lambda returns, _bad=bad, **kwargs: _bad,
            pd.Series([0.01, -0.02]),
            undefined_metrics=undefined,
            metric_name="sharpe_ratio",
        )
        assert result is None
        assert "sharpe_ratio" in undefined


def test_quantstats_metric_failure_publishes_undefined_not_zero(monkeypatch):
    """A failed QS metric must be named undefined so consumers render n/a."""
    import runner.stats as stats_module

    def boom(returns, **kwargs):
        raise RuntimeError("qs exploded")

    monkeypatch.setattr(stats_module.qs.stats, "sharpe", boom)
    curve = _equity_curve_from_returns([0.01, -0.02, 0.03, -0.01, 0.02])

    stats = compute_stats([], equity_curve=curve)

    assert stats["sharpe_ratio"] is None
    assert "sharpe_ratio" in stats["undefined_metrics"]
    assert stats["sortino_ratio"] is not None
    assert "sortino_ratio" not in stats["undefined_metrics"]


def test_non_finite_manual_ratio_is_named_undefined(monkeypatch):
    """A NaN from the manual fallback is undefined, not a published NaN."""
    import runner.stats as stats_module

    monkeypatch.setattr(stats_module, "HAS_QUANTSTATS", False)
    monkeypatch.setattr(
        stats_module, "_sharpe_manual", lambda *a, **k: float("nan")
    )
    curve = _equity_curve_from_returns([0.01, -0.02, 0.03, -0.01, 0.02])

    stats = compute_stats([], equity_curve=curve)

    assert stats["sharpe_ratio"] is None
    assert "sharpe_ratio" in stats["undefined_metrics"]


def test_calmar_ratio_non_finite_cagr_is_undefined_not_zero(monkeypatch):
    """A non-finite CAGR must not let the tiny-drawdown shortcut publish 0.0.

    ``_safe_calmar_ratio`` returns 0.0 for drawdown below
    ``MIN_CALMAR_DRAWDOWN`` before looking at the numerator; without a
    finiteness guard a NaN/inf CAGR would surface as a *measured* 0.0 Calmar
    while ``cagr`` itself is named undefined.
    """
    import runner.stats as stats_module

    monkeypatch.setattr(
        stats_module, "_cagr_from_backtest_period", lambda **kwargs: float("nan")
    )
    # Drawdown stays under MIN_CALMAR_DRAWDOWN so the shortcut is reached.
    curve = _equity_curve_from_returns([0.0001, -0.00005, 0.0001, 0.00005])

    stats = compute_stats([], equity_curve=curve)

    assert stats["cagr"] is None
    assert "cagr" in stats["undefined_metrics"]
    assert stats["calmar_ratio"] is None
    assert "calmar_ratio" in stats["undefined_metrics"]


def _safe_qs_calls(tree: ast.Module) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "_safe_qs")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "_safe_qs")
        )
    ]


def _undefined_metric_names(tree: ast.Module) -> set[str]:
    """Every literal metric name ``compute_stats`` can place in
    ``undefined_metrics`` — ``add("x")``, ``update({...})`` and
    ``"x" in undefined_metrics`` all count as naming the metric."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "undefined_metrics"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.add(node.args[0].value)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "update"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "undefined_metrics"
        ):
            for arg in node.args:
                if isinstance(arg, (ast.Set, ast.List, ast.Tuple)):
                    names.update(
                        element.value
                        for element in arg.elts
                        if isinstance(element, ast.Constant)
                        and isinstance(element.value, str)
                    )
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.In)
            and isinstance(node.comparators[0], ast.Name)
            and node.comparators[0].id == "undefined_metrics"
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
        ):
            names.add(node.left.value)
    return names


def test_safe_qs_call_sites_pass_metric_naming_kwargs():
    """Every ``_safe_qs`` call must pass ``undefined_metrics``/``metric_name``.

    Both are keyword-only without defaults: a call site that omits them
    raises ``TypeError`` mid-backtest instead of naming the metric
    undefined. This pins the contract at every call site in stats.py —
    bare name or module attribute — and requires ``metric_name`` to be a
    string literal that ``compute_stats`` can actually place in
    ``undefined_metrics``, so a typo cannot publish an unnamed null that
    ``resolve_defined_stat`` reads as a measured default.
    """
    from pathlib import Path

    stats_path = Path(__file__).resolve().parents[1] / "runner" / "stats.py"
    tree = ast.parse(stats_path.read_text(encoding="utf-8"))
    calls = _safe_qs_calls(tree)
    assert calls, "expected at least one _safe_qs call site"
    nameable = _undefined_metric_names(tree)
    for call in calls:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        assert {"undefined_metrics", "metric_name"} <= set(keywords), (
            f"_safe_qs call at runner/stats.py:{call.lineno} must pass "
            "undefined_metrics and metric_name"
        )
        metric_name = keywords["metric_name"]
        assert isinstance(metric_name, ast.Constant) and isinstance(
            metric_name.value, str
        ), f"_safe_qs call at runner/stats.py:{call.lineno} must pass a literal metric_name"
        assert metric_name.value in nameable, (
            f"_safe_qs metric_name {metric_name.value!r} at "
            f"runner/stats.py:{call.lineno} is never named in undefined_metrics"
        )


def test_every_float_stat_has_a_finiteness_disposition():
    """Every float ``BacktestStats`` field must be finiteness-guarded or
    deliberately exempt — a new ``float | None`` metric that joins neither
    list would publish a NaN/inf as a measured number.

    Guarded: the ``compute_stats`` finiteness tuple, the explicit
    ``p_value`` check, and the ``_finite_or_undefined`` pair. Exempt: fields
    bounded or derived from finite trade aggregates by construction.
    """
    import dataclasses

    from shared.models import BacktestStats

    guarded = {
        "sharpe_ratio",
        "sortino_ratio",
        "psr",
        "cagr",
        "calmar_ratio",
        "max_drawdown_pct",
        "p_value",
        "total_pnl",
        "total_return",
    }
    exempt = {
        "win_rate",
        "profit_factor",
        "avg_winner",
        "avg_loser",
        "avg_holding_bars",
    }
    float_fields = {
        field.name
        for field in dataclasses.fields(BacktestStats)
        if field.name != "extras" and "float" in str(field.type)
    }
    unaccounted = float_fields - guarded - exempt
    assert not unaccounted, (
        f"new float stats {sorted(unaccounted)} need a finiteness guard in "
        "compute_stats or a deliberate exemption here"
    )


def test_psr_formula_rejects_non_finite_inputs():
    """NaN skew/kurtosis must yield None, not a published NaN PSR."""
    import math

    from runner.stats import psr_formula

    assert psr_formula(0.5, 0.0, 100, math.nan, 3.0) is None
    assert psr_formula(0.5, 0.0, 100, 0.0, math.inf) is None
    assert psr_formula(math.nan, 0.0, 100, 0.0, 3.0) is None
    assert psr_formula(0.5, 0.0, 100, 0.0, 3.0) is not None


def test_psr_formula_rejects_non_finite_inputs_at_entry():
    """inf skew AND kurt must yield None at the entry guard.

    Every non-finite input also propagates into ``denom_inner``/``z``, so the
    downstream checks happen to reject the same cases today — the entry check
    is the contract that keeps that true if the formula is ever rearranged.
    """
    import math

    from runner.stats import psr_formula

    assert psr_formula(0.0, 0.0, 100, math.inf, math.inf) is None
    assert psr_formula(math.inf, 0.0, 100, 0.0, 3.0) is None


def test_one_sided_p_value_empty_input_is_conservative_one():
    """The pinned 1.0 fallback: empty input is 'no evidence', never 0."""
    from runner.stats import _one_sided_p_value

    assert _one_sided_p_value([]) == 1.0


def test_psr_helper_none_result_is_named_undefined(monkeypatch):
    """A PSR helper returning None must name 'psr' in undefined_metrics.

    An unnamed null resolves to the consumer's default via
    ``resolve_defined_stat``, which reads as a measured value — the same
    failure the ``_safe_qs`` naming exists to prevent.
    """
    import runner.stats as stats_module

    monkeypatch.setattr(stats_module, "_probabilistic_sharpe", lambda *a, **k: None)
    curve = _equity_curve_from_returns([0.01, -0.02, 0.03, -0.01, 0.02])

    stats = compute_stats([], equity_curve=curve)

    # to_dict omits a null psr unless the run was ruined; the undefined name
    # is what consumers key on, and .get() reads the absent key as null.
    assert stats.get("psr") is None
    assert "psr" in stats["undefined_metrics"]


def test_merge_canonical_stats_overrides_what_the_engine_reported():
    """A stale engine figure must never be published under a canonical name."""
    result = BacktestResult(
        meta=BacktestMeta(id="x", created_at="2021-02-01T00:00:00Z", engine="native"),
        trades=[],
        equity_curve=_equity_curve_from_returns([0.012, -0.008, 0.004, -0.011, 0.006]),
    )
    canonical = compute_stats_for_result(result)
    stale = dict.fromkeys(("sharpe_ratio", "total_return", "max_drawdown_pct"), 123.45)
    result.stats = {**stale, "engine_only": 7}

    merge_canonical_stats(result)

    assert {key: result.stats[key] for key in stale} == {key: canonical[key] for key in stale}
    assert result.stats["engine_only"] == 7


@pytest.mark.parametrize(("count", "defined"), [(9, False), (10, True)])
def test_psr_needs_ten_returns(count, defined):
    import pandas as pd

    from runner.stats import _probabilistic_sharpe

    returns = pd.Series([0.01, -0.004, 0.006, -0.002, 0.003] * 2)[:count]

    assert (_probabilistic_sharpe(returns) is not None) is defined


@pytest.mark.parametrize("daily_return", [0.001, -0.001, 0.1])
def test_psr_of_a_constant_return_series_is_undefined(daily_return):
    """Rounding leaves a constant series a standard deviation around 1e-17, not 0.

    Divided by that, the Sharpe ratio is astronomic and the PSR reads as a
    measured certainty (or impossibility) for a series without any dispersion.
    """
    import pandas as pd

    from runner.stats import _probabilistic_sharpe

    returns = pd.Series([daily_return] * 12)
    assert 0.0 < float(returns.std()) < 1e-15  # the case an exact zero check misses
    assert _probabilistic_sharpe(returns) is None


def test_moments_of_a_constant_growth_curve_are_undefined():
    """The deflated Sharpe reads these moments and must agree with the PSR."""
    from runner.stats import daily_returns_moments

    curve = [
        EquityPoint(time=f"2024-01-{day:02d}T00:00:00+00:00", equity=10_000 * 1.001**day)
        for day in range(1, 25)
    ]
    assert daily_returns_moments(curve) is None


def _recorded_convention(datasets, **context):
    """Periods and trading dates of January 2024 for a book with these datasets."""
    meta = {
        "symbols": list(datasets),
        "source": "ohlcv",
        "datasets": {
            symbol: {"source": source, "asset_class": asset_class}
            for symbol, (source, asset_class) in datasets.items()
        },
        "execution_context": context,
    }
    curve = [
        EquityPoint(time=f"2024-01-{day:02d}T23:00:00+00:00", equity=10_000.0 + day)
        for day in range(1, 32)
    ]
    return _resolve_return_convention(
        equity_curve=curve, **stats_module.venue_context(meta)
    )


@pytest.mark.parametrize(
    ("datasets", "context", "periods", "holiday_trades", "saturday_trades"),
    [
        ({"A": ("yfinance", "equity")}, {}, 252, False, False),
        # Two US sources and classes in one book are still one US calendar.
        ({"A": ("yfinance", "etf"), "B": ("dolthub", "equity")}, {}, 252, False, False),
        # A venue that is not on US sessions keeps the US holiday a trading day.
        ({"A": ("yfinance", "equity"), "B": ("dukascopy", "equity")}, {}, 252, True, False),
        ({"A": ("dukascopy", "equity"), "B": ("other", "equity")}, {}, 252, True, False),
        ({"A": ("s1", "crypto"), "B": ("s2", "crypto")}, {}, 365, True, True),
        ({"A": ("s1", "crypto"), "B": ("yfinance", "equity")}, {}, 252, True, True),
        # A source the run named explicitly wins over the record.
        ({"A": ("yfinance", "equity")}, {"data_source": "dukascopy"}, 252, True, False),
        # An unclassified dataset is unknown, never the placeholder "ohlcv".
        ({"A": ("", "")}, {}, 252, True, False),
    ],
)
def test_every_symbol_keeps_the_calendar_of_its_recorded_dataset(
    datasets, context, periods, holiday_trades, saturday_trades
):
    resolved_periods, dates = _recorded_convention(datasets, **context)

    assert resolved_periods == periods
    assert (datetime(2024, 1, 15, tzinfo=timezone.utc).date() in dates) is holiday_trades  # MLK Day
    assert (datetime(2024, 1, 13, tzinfo=timezone.utc).date() in dates) is saturday_trades


@pytest.mark.parametrize("record", [None, "yfinance", ["yfinance"], 42])
def test_an_unreadable_dataset_record_is_unknown(record):
    meta = {"symbols": ["A"], "source": "ohlcv", "datasets": {"A": record}}

    context = stats_module.venue_context(meta)

    assert context["symbol_venues"] == {"A": (None, None)}
    assert context["data_source"] is None


def test_an_artifact_without_a_record_keeps_the_old_lookup():
    context = stats_module.venue_context({"symbols": ["A"], "source": "yfinance"})

    assert context["data_source"] == "yfinance"
    assert context["symbol_venues"] == {}


def _result_with_curve(points: list[tuple[str, float]], symbol: str = "SPY") -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id="x",
            created_at="2024-01-01T00:00:00+00:00",
            engine="native",
            initial_capital=100.0,
            data={"symbols": [symbol]},
        ),
        trades=[],
        equity_curve=[EquityPoint(time=time, equity=equity) for time, equity in points],
        stats={},
    )


def test_daily_returns_for_result_are_the_returns_behind_its_sharpe():
    """Tuesday has no point and Sunday is no SPY session (#282)."""
    from runner.stats import daily_returns_for_result

    returns = daily_returns_for_result(
        _result_with_curve(
            [
                ("2024-01-05T21:00:00+00:00", 100.0),
                ("2024-01-07T21:00:00+00:00", 101.0),
                ("2024-01-08T21:00:00+00:00", 102.0),
                ("2024-01-10T21:00:00+00:00", 51.0),
            ]
        )
    )

    assert returns is not None
    assert [day.date().isoformat() for day in returns.index] == [
        "2024-01-08",
        "2024-01-09",
        "2024-01-10",
    ]
    assert returns.tolist() == pytest.approx([0.02, 0.0, -0.5])


def test_daily_returns_for_result_end_at_ruin():
    from runner.stats import daily_returns_for_result

    returns = daily_returns_for_result(
        _result_with_curve(
            [
                ("2024-01-08T21:00:00+00:00", 100.0),
                ("2024-01-09T21:00:00+00:00", 0.0),
                ("2024-01-10T21:00:00+00:00", 80.0),
            ]
        )
    )

    assert returns is not None
    assert returns.tolist() == [-1.0]


@pytest.mark.parametrize(
    "points",
    [
        [],
        [("2024-01-08T21:00:00+00:00", 100.0)],
        [("bar-1", 100.0), ("bar-2", 101.0), ("bar-3", 99.0)],
    ],
    ids=["empty", "one_point", "no_clock"],
)
def test_a_result_without_dated_returns_has_none(points):
    from runner.stats import daily_returns_for_result

    assert daily_returns_for_result(_result_with_curve(points)) is None


# ─── #695: every published metric declares whether a short sample can carry it ───

#: Three weeks of returns, so that ``psr`` (ten or more) is measured.
_CURVE = _equity_curve_from_returns([0.012, -0.008, 0.004, -0.011, 0.006, 0.002, -0.003] * 3)

#: One input per branch of ``compute_stats``: a key published on one path only
#: still has to be declared.
_CLASSIFICATION_INPUTS = {
    "empty": {"trades": []},
    "trades_and_curve": {
        "trades": [_trade(100, holding_bars=3), _trade(-50, holding_bars=2)],
        "equity_curve": _CURVE,
    },
    "trades_only": {"trades": [_trade(100), _trade(-50)]},
    "curve_only": {"trades": [], "equity_curve": _CURVE},
    "one_point_curve": {"trades": [], "equity_curve": _CURVE[:1]},
    "ruined": {
        "trades": [_trade(-100_000)],
        "equity_curve": _equity_curve_from_returns([0.01, -1.0]),
    },
    "no_readable_clock": {
        "trades": [],
        "equity_curve": [
            EquityPoint(time=f"bar-{index}", equity=point.equity)
            for index, point in enumerate(_CURVE)
        ],
    },
}


@pytest.mark.parametrize("name", _CLASSIFICATION_INPUTS)
def test_every_emitted_stat_declares_its_sample_validity(name):
    emitted = set(compute_stats(**_CLASSIFICATION_INPUTS[name]))

    assert emitted - STAT_SAMPLE_VALIDITY.keys() == set(), (
        "compute_stats publishes keys without a declared sample validity; add "
        "them to runner/stats.py::STAT_SAMPLE_VALIDITY and decide whether an "
        "undersized out-of-sample holdout may show them"
    )


def test_every_backtest_stats_field_declares_its_sample_validity():
    """Also covers a field ``to_dict`` publishes only conditionally."""
    names = {field.name for field in fields(BacktestStats)} - {"extras"}

    assert names - STAT_SAMPLE_VALIDITY.keys() == set()


def test_no_sample_validity_is_declared_for_a_stat_nobody_emits():
    emitted = set().union(
        *(compute_stats(**kwargs) for kwargs in _CLASSIFICATION_INPUTS.values())
    )

    assert STAT_SAMPLE_VALIDITY.keys() - emitted == set()


def test_the_flagged_stats_are_exactly_the_decided_ones():
    """#695: sample-size dependent, published with a warning."""
    flagged = {
        key
        for key, validity in STAT_SAMPLE_VALIDITY.items()
        if validity is StatSampleValidity.SAMPLE_SIZE_DEPENDENT_FLAGGED
    }

    assert flagged == {
        "p_value",
        "max_drawdown_realized_pct",
        "cagr",
        "max_drawdown_duration",
    }


def test_compute_stats_works_out_the_daily_returns_once(monkeypatch):
    """The p-value and the Sharpe family use the same daily return series."""
    curve = _moments_curve([100_000.0, 101_000.0, 100_500.0, 102_000.0, 101_000.0])
    calls = []
    real = stats_module._daily_returns_series_from_equity_curve

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(stats_module, "_daily_returns_series_from_equity_curve", counted)
    compute_stats([], equity_curve=curve)
    assert len(calls) == 1


def test_daily_return_values_skips_a_missing_value_in_the_series():
    """The helper filters NA instead of handing ``float(nan)`` to the p-value."""
    import numpy as np
    import pandas as pd

    curve = _moments_curve([100_000.0, 101_000.0, 102_000.0])
    series = pd.Series(
        [0.01, np.nan, 0.02], index=pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC")
    )
    assert stats_module._daily_return_values(series, curve) == [0.01, 0.02]
