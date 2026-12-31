"""The four statistics ``runner.stats`` needs, without the packages around them.

Importing ``quantstats`` loads matplotlib, seaborn, IPython and yfinance, and
``scipy.stats`` loads every distribution it has. Together that was most of the
start-up time of a backtest, for two ratios, one t-test and one normal CDF.

Each function repeats the float operations of its original in the same order,
so its result is bit-identical. ``tests/test_ratio_kernels.py`` compares every
one with the installed original and fails when a dependency update changes it.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
from scipy.special import ndtr, stdtr


def _excess_returns(returns: pd.Series, rf: float, periods: float) -> pd.Series:
    """``quantstats.utils._prepare_returns`` for a returns series."""
    if returns.dropna().empty:
        raise ValueError("returns contain no values")
    data = returns.copy()
    if data.min() >= 0 and data.max() > 1:
        # quantstats reads such a series as prices.
        data = data.pct_change(fill_method=None)
    data = data.replace([np.inf, -np.inf], float("NaN")).fillna(0)
    if rf > 0:
        data = data - (np.power(1 + float(rf), 1.0 / periods) - 1.0)
    return data


def sharpe(returns: pd.Series, rf: float, periods: float) -> float:
    """``quantstats.stats.sharpe``."""
    excess = _excess_returns(returns, rf, periods)
    return excess.mean() / excess.std(ddof=1) * np.sqrt(periods)


def sortino(returns: pd.Series, rf: float, periods: float) -> float:
    """``quantstats.stats.sortino``; NaN without a losing day."""
    excess = _excess_returns(returns, rf, periods)
    downside = np.sqrt((excess[excess < 0] ** 2).sum() / len(excess))
    if downside == 0:
        return math.nan
    return excess.mean() / downside * np.sqrt(periods)


def mean_above_zero_p_value(values: list[float]) -> float:
    """p-value of ``scipy.stats.ttest_1samp(values, 0.0, alternative="greater")``."""
    sample = np.asarray(values, dtype=float)
    n = len(sample)
    if n < 2:
        return math.nan
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        mean = np.mean(sample)
        variance = np.mean((sample - mean) ** 2) * (n / (n - 1))
        t = np.divide(mean, np.sqrt(variance / n))
    return float(stdtr(n - 1, -t))


def normal_cdf(z: float) -> float:
    """``scipy.stats.norm.cdf(z)``."""
    return float(ndtr(z))
