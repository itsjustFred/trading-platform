"""Regression tests for portfolio-optimizer equity paths.

Covers Cleanup 16-D1 findings:

- F36 — the portfolio "sharpe" must be annualized per the documented
  definition (per-observation mean/std scaled by sqrt(periods per year)),
  not a raw mean/std of per-point returns.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from runner import portfolio_optimizer
from runner.portfolio_optimizer import _portfolio_sharpe_from_weights

# ─── F36: portfolio sharpe is annualized ────────────────────────────────────


class TestPortfolioSharpeAnnualized:
    def test_daily_curve_sharpe_is_annualized(self):
        """252 daily points of constant per-day drift must give sqrt(252) * sr_obs."""
        rng_values = [1 + 0.001 * math.sin(i) + 0.0002 * i for i in range(253)]
        equity = np.array([100_000.0 * v for v in rng_values])
        matrix = equity.reshape(-1, 1)
        weights = np.array([1.0])

        sharpe, _ = _portfolio_sharpe_from_weights(weights, matrix)

        returns = np.diff(equity) / equity[:-1]
        per_obs = float(np.mean(returns) / (np.std(returns) + 1e-10))
        assert sharpe == pytest.approx(per_obs * math.sqrt(252), rel=1e-6), (
            "portfolio sharpe must be annualized (per-observation Sharpe "
            "scaled by sqrt(periods per year)), not the raw per-observation value"
        )

    def test_not_just_equal_to_raw_mean_over_std(self):
        """Guard against regressing to the raw ratio: annualization changes scale."""
        equity = np.array([100_000.0 * (1 + 0.001 * math.sin(i)) for i in range(63)])
        sharpe, _ = _portfolio_sharpe_from_weights(np.array([1.0]), equity.reshape(-1, 1))
        returns = np.diff(equity) / equity[:-1]
        raw = float(np.mean(returns) / (np.std(returns) + 1e-10))
        assert abs(sharpe - raw) > 1e-6


# ─── F39: replay sizing sees unrealized drawdown ────────────────────────────


# ─── Mutation hardening: annualization cadence calibration ─────────────────


class TestAnnualizationCadenceCalibration:
    def test_calendar_daily_measures_calendar_density(self):
        """Calendar-daily cadence annualizes at its measured density (#353).

        The timestamps span Nov 2023 - Jul 2024, touching a leap year, so
        the measured density is ~365.5 observations/year — NOT the old
        fixed 252 mapping and not a flat 365.25.
        """
        times = list(range(1_700_000_000, 1_700_000_000 + 300 * 86_400, 86_400))
        equity = np.array([100_000.0 * (1 + 0.0005 * math.sin(i)) for i in range(300)])
        portfolio_optimizer._record_portfolio_timestamps(
            _curves_from_times(times), times
        )
        try:
            sharpe, _ = _portfolio_sharpe_from_weights(np.array([1.0]), equity.reshape(-1, 1))
            returns = np.diff(equity) / equity[:-1]
            per_obs = float(np.mean(returns) / (np.std(returns) + 1e-10))
            # 299 daily return observations stamped 2023-11-15 .. 2024-09-08:
            # the span touches 2023 (365) and 2024 (366), so the measured
            # density is the mean Gregorian year length, 365.5.
            expected_ppy = 365.5
            assert sharpe == pytest.approx(per_obs * math.sqrt(expected_ppy), rel=1e-6)
        finally:
            portfolio_optimizer._LAST_PORTFOLIO_TIMESTAMPS.clear()

    def test_intraday_cadence_scales_uncapped(self):
        """Hourly cadence scales periods-per-year with no artificial ceiling.

        Kills the ceiling mutant (min(ppy, 252*4) instead of ppy): an hourly
        curve must annualize with its measured hourly density (~8k), not a
        clamped 1008 — the cap understated intraday Sharpe by
        sqrt(8766/1008) ≈ 2.9x relative to the daily-resampled convention.
        """
        times = list(range(1_700_000_000, 1_700_000_000 + 300 * 3600, 3600))
        equity = np.array([100_000.0 * (1 + 0.0005 * math.sin(i)) for i in range(300)])
        portfolio_optimizer._record_portfolio_timestamps(
            _curves_from_times(times), times
        )
        try:
            equity_matrix = equity.reshape(-1, 1)
            periods = portfolio_optimizer._infer_portfolio_periods_per_year(
                equity_matrix
            )
            assert periods == pytest.approx(8760.0, rel=1e-3), (
                "hourly curves must annualize with the measured hourly "
                "observation density — 8760 (365 days x 24h, all timestamps "
                "in common-year 2023); ~8134 was the biased padded-span "
                "value, ~252 means the density was dropped"
            )
        finally:
            portfolio_optimizer._LAST_PORTFOLIO_TIMESTAMPS.clear()


def _curves_from_times(times: list[int]):
    return [
        [
            portfolio_optimizer.StrategyEquityPoint(time=ts, equity=100_000.0)
            for ts in times
        ]
        for _ in range(2)
    ]


class TestCoarserThanDailyCadence:
    """CodeRabbit round: weekly/biweekly cadences scale, they don't map to 252."""

    def test_weekly_cadence_annualizes_with_52(self):
        """A weekly equity curve must annualize with ~52, not 252.

        Pins the CodeRabbit-discussed boundary: mapping anything coarser than
        daily onto 252 would overstate a weekly Sharpe by sqrt(252/52) ≈ 2.2x.
        """
        times = list(range(1_700_000_000, 1_700_000_000 + 300 * 7 * 86_400, 7 * 86_400))
        portfolio_optimizer._record_portfolio_timestamps(
            _curves_from_times(times), times
        )
        try:
            equity = np.array([100_000.0 * (1 + 0.002 * math.sin(i)) for i in range(300)])
            matrix = equity.reshape(-1, 1)
            sharpe, _ = _portfolio_sharpe_from_weights(np.array([1.0]), matrix)
            returns = np.diff(equity) / equity[:-1]
            per_obs = float(np.mean(returns) / (np.std(returns) + 1e-10))
            # Interval-measured weekly density: 298 weekly intervals over
            # ~2086 days touching leap years 2024/2028 -> ~52.18/year.
            # (The old padded-span value 52.3337 was itself biased.)
            assert sharpe == pytest.approx(per_obs * math.sqrt(52.1837), rel=1e-3), (
                "weekly curves must annualize with the measured weekly "
                "observation density (~52), not the daily convention"
            )
        finally:
            portfolio_optimizer._LAST_PORTFOLIO_TIMESTAMPS.clear()


class TestMeasuredDensityAnnualization:
    """#353: the portfolio Sharpe annualises at the measured observation
    density of the combined equity curve's actual timestamps
    (``runner.stats.return_periods_per_year``) — crypto ~365/366 calendar
    days, equities their observed trading-day density — not a fixed 252.
    """

    @staticmethod
    def _times(index: pd.DatetimeIndex) -> list[int]:
        return [int(ts.timestamp()) for ts in index]

    @staticmethod
    def _equity(n: int) -> np.ndarray:
        return np.array(
            [100_000.0 * (1 + 0.0005 * math.sin(i)) for i in range(n)],
            dtype=float,
        )

    @staticmethod
    def _per_obs_sharpe(equity: np.ndarray) -> float:
        returns = np.diff(equity) / equity[:-1]
        return float(np.mean(returns) / (np.std(returns) + 1e-10))

    def test_crypto_only_calendar_daily_uses_measured_calendar_days(self):
        """A 24/7 crypto book measures calendar days: 366 in leap 2024,
        365 in common 2023 — the fixed 252 convention cannot produce either.
        """
        for start, periods, expected_ppy in (
            ("2024-01-01", 366, 366.0),  # leap year
            ("2023-01-01", 365, 365.0),  # common year
        ):
            index = pd.date_range(start, periods=periods, freq="D", tz="UTC")
            times = self._times(index)
            equity = self._equity(periods)
            portfolio_optimizer._record_portfolio_timestamps(
                _curves_from_times(times), times
            )
            try:
                matrix = equity.reshape(-1, 1)
                ppy = portfolio_optimizer._infer_portfolio_periods_per_year(matrix)
                sharpe, _ = _portfolio_sharpe_from_weights(np.array([1.0]), matrix)
            finally:
                portfolio_optimizer._LAST_PORTFOLIO_TIMESTAMPS.clear()
            assert ppy == pytest.approx(expected_ppy, rel=1e-6), (
                f"{start}: crypto calendar-daily density must measure "
                f"{expected_ppy}, got {ppy}"
            )
            assert sharpe == pytest.approx(
                self._per_obs_sharpe(equity) * math.sqrt(expected_ppy), rel=1e-6
            )

    def test_equity_only_uses_measured_trading_day_density(self):
        """A business-day equity book measures its observed trading-day
        density (~261), not the fixed 252 nor the crypto calendar count.
        """
        index = pd.date_range("2024-01-02", periods=262, freq="B", tz="UTC")
        times = self._times(index)
        equity = self._equity(len(times))
        portfolio_optimizer._record_portfolio_timestamps(
            _curves_from_times(times), times
        )
        try:
            matrix = equity.reshape(-1, 1)
            ppy = portfolio_optimizer._infer_portfolio_periods_per_year(matrix)
            sharpe, _ = _portfolio_sharpe_from_weights(np.array([1.0]), matrix)
        finally:
            portfolio_optimizer._LAST_PORTFOLIO_TIMESTAMPS.clear()
        # 261 business-day return observations stamped 2024-01-03 ..
        # 2025-01-01: 260 intervals over a 364-day span touching 2024 (366)
        # and 2025 (365) -> 260 * 365.5 / 364 = 3655/14.
        expected_ppy = 3655.0 / 14.0
        assert ppy == pytest.approx(expected_ppy, rel=1e-9)
        assert sharpe == pytest.approx(
            self._per_obs_sharpe(equity) * math.sqrt(expected_ppy), rel=1e-6
        )

    def test_mixed_book_uses_combined_curve_timestamps(self):
        """A crypto leg (every calendar day) combined with an equity leg
        (weekdays) aligns onto the weekday intersection; the density is
        measured on THOSE combined timestamps — the trading-day density,
        not the crypto calendar count.
        """
        days = pd.date_range("2024-01-01", periods=90, freq="D", tz="UTC")
        all_times = self._times(days)
        weekday_times = [
            t for t, ts in zip(all_times, days, strict=True) if ts.dayofweek < 5
        ]
        crypto_curve = [
            portfolio_optimizer.StrategyEquityPoint(time=t, equity=float(e))
            for t, e in zip(all_times, self._equity(len(all_times)), strict=True)
        ]
        equity_curve = [
            portfolio_optimizer.StrategyEquityPoint(time=t, equity=float(e))
            for t, e in zip(weekday_times, self._equity(len(weekday_times)), strict=True)
        ]
        curves = [crypto_curve, equity_curve]
        common = portfolio_optimizer._common_timestamps(curves, require_overlap=True)
        matrix = portfolio_optimizer._align_equity_curves(curves, require_overlap=True)
        portfolio_optimizer._record_portfolio_timestamps(curves, common)
        try:
            ppy = portfolio_optimizer._infer_portfolio_periods_per_year(matrix)
        finally:
            portfolio_optimizer._LAST_PORTFOLIO_TIMESTAMPS.clear()
        # The combined curve observes only weekdays: ~13 weeks of them.
        assert 240.0 < ppy < 280.0, (
            f"mixed book must measure the combined curve's trading-day "
            f"density, got {ppy}"
        )
