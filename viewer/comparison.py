"""
Strategy comparison logic — ported from custom_lean_integration/compare_strategies.py.

Adapted for the Universal Trade Format used by trading-platform.
Computes combined equity curves, drawdown correlation, and side-by-side stats
for 2+ backtests.
"""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from runner.daily_equity import align_to_common_days
from runner.stats import compute_stats
from shared.models import EquityPoint, resolve_defined_stat


def compute_returns(values: list[float]) -> list[float]:
    """Period-over-period returns from an equity series."""
    if len(values) < 2:
        return []
    return [
        (values[i] - values[i - 1]) / values[i - 1] if values[i - 1] != 0 else 0.0
        for i in range(1, len(values))
    ]


def compute_drawdown_pct(values: list[float]) -> list[float]:
    """Drawdown percentage series from equity values."""
    if not values:
        return []
    peak = values[0]
    dd = []
    for v in values:
        if v > peak:
            peak = v
        dd.append((v - peak) / peak if peak > 0 else 0.0)
    return dd


def pearson_correlation(x: list[float], y: list[float]) -> float:
    """Pearson correlation coefficient.

    Guards against mismatched lengths, non-finite values, zero variance and
    empty inputs — all of which would otherwise produce a silently wrong or
    crashing coefficient.
    """
    if len(x) != len(y) or len(x) < 2:
        return 0.0
    if not all(math.isfinite(v) for v in x) or not all(math.isfinite(v) for v in y):
        return 0.0
    n = len(x)
    mean_x = sum(x) / n
    mean_y = sum(y) / n
    cov = sum((x[i] - mean_x) * (y[i] - mean_y) for i in range(n))
    std_x = math.sqrt(sum((xi - mean_x) ** 2 for xi in x))
    std_y = math.sqrt(sum((yi - mean_y) ** 2 for yi in y))
    if std_x == 0 or std_y == 0:
        return 0.0
    return cov / (std_x * std_y)


def _align_series(
    series_a: list[list], series_b: list[list]
) -> tuple[list[str], list[float], list[float]]:
    """Align two [time, value] series to common timestamps.

    The viewer's times are Unix seconds. Curves of which one is daily are
    matched by UTC day, see ``runner/daily_equity.py::align_to_common_days``.
    """
    if all(isinstance(time, (int, float)) for time, _ in [*series_a, *series_b]):
        series_a, series_b = align_to_common_days([series_a, series_b])
    dict_a = dict(series_a)
    dict_b = dict(series_b)
    common = sorted(set(dict_a.keys()) & set(dict_b.keys()))
    return common, [dict_a[d] for d in common], [dict_b[d] for d in common]


def compute_combined_equity(
    dates: list[str],
    vals_a: list[float],
    vals_b: list[float],
    start_capital: float = 100000,
) -> list[list]:
    """50/50 combined equity curve from two aligned series."""
    if not dates:
        return []
    norm_a = [v / vals_a[0] if vals_a[0] > 0 else 1.0 for v in vals_a]
    norm_b = [v / vals_b[0] if vals_b[0] > 0 else 1.0 for v in vals_b]
    return [
        [d, round(start_capital * (0.5 * norm_a[i] + 0.5 * norm_b[i]), 2)]
        for i, d in enumerate(dates)
    ]


def _equity_points(curve: list[list]) -> list[EquityPoint]:
    """``[time, value]`` pairs as equity points; the viewer's times are Unix seconds."""
    return [
        EquityPoint(
            time=(
                pd.Timestamp(time, unit="s", tz="UTC").isoformat()
                if isinstance(time, (int, float))
                else time
            ),
            equity=value,
        )
        for time, value in curve
    ]


def _rounded(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def compute_combined_stats(
    dates: list[str],
    vals_a: list[float],
    vals_b: list[float],
    combined_equity: list[list],
    *,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    """Stats for the combined 50/50 portfolio.

    Sharpe, Sortino and drawdown come from ``runner/stats.py::compute_stats``,
    the same definition the single backtests report: daily returns, whatever
    the bar size of the curves, annualised for the asset class of ``symbols``.
    A ratio that is not defined for the curve is ``None``, and so are Sharpe
    and Sortino without ``symbols``: the annualisation would be a guess.
    """
    combined_vals = [v for _, v in combined_equity]
    if not combined_vals:
        return {"errors": ["No overlapping dates"]}

    canonical = compute_stats([], equity_curve=_equity_points(combined_equity), symbols=symbols)
    sharpe = resolve_defined_stat(canonical, "sharpe_ratio") if symbols else None
    sortino = resolve_defined_stat(canonical, "sortino_ratio") if symbols else None
    max_dd = resolve_defined_stat(canonical, "max_drawdown_pct")

    dd_a = compute_drawdown_pct(vals_a)
    dd_b = compute_drawdown_pct(vals_b)
    dd_corr = pearson_correlation(dd_a, dd_b)

    returns_a = compute_returns(vals_a)
    returns_b = compute_returns(vals_b)
    return_corr = pearson_correlation(returns_a, returns_b)

    net_return = (combined_vals[-1] - combined_vals[0]) / combined_vals[0] if combined_vals else 0.0

    return {
        "sharpe": _rounded(sharpe, 3),
        "sortino": _rounded(sortino, 3),
        "max_drawdown": _rounded(max_dd, 4),
        "net_return_pct": round(net_return * 100, 3),
        "correlation_drawdown": round(dd_corr, 4),
        "correlation_returns": round(return_corr, 4),
        "overlapping_days": len(dates),
        "start_date": dates[0] if dates else None,
        "end_date": dates[-1] if dates else None,
    }


def _fill_combined_view(
    strategies: list[dict[str, Any]], combined_view: dict[str, Any]
) -> None:
    """Populate the 50/50 combined view for an already arity-checked pair."""
    eq_a = strategies[0].get("equity_curve", [])
    eq_b = strategies[1].get("equity_curve", [])

    if not eq_a:
        combined_view["errors"].append(
            f"No equity curve for {strategies[0].get('name', 'Strategy A')}"
        )
    if not eq_b:
        combined_view["errors"].append(
            f"No equity curve for {strategies[1].get('name', 'Strategy B')}"
        )
    if not eq_a or not eq_b:
        return

    dates, vals_a, vals_b = _align_series(eq_a, eq_b)
    if not dates:
        combined_view["errors"].append("No overlapping dates between strategies")
        return

    combined_eq = compute_combined_equity(dates, vals_a, vals_b)
    # One backtest without symbols leaves the asset class of the pair unknown.
    known = all(s.get("symbols") for s in strategies)
    symbols = [symbol for s in strategies for symbol in s["symbols"]] if known else None
    combined_stats = compute_combined_stats(
        dates, vals_a, vals_b, combined_eq, symbols=symbols
    )
    combined_view["combined_equity_curve"] = combined_eq
    combined_view["combined_stats"] = combined_stats


def compare_backtests(strategies: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Compare exactly two backtest results.

    Parameters
    ----------
    strategies : list of dicts, each with keys:
        - name: str
        - equity_curve: [[time_str, value], ...]
        - drawdown_curve: [[time_str, dd_pct], ...]  (optional, computed if missing)
        - stats: dict
        - trades: dict (summary)
        - symbols: list of str (optional; picks the annualisation convention)

    Returns
    -------
    Structured comparison result with combined view. The combined 50/50 view
    is defined for exactly two strategies; any other count is reported as an
    explicit error instead of silently blending the first two.
    """
    combined_view: dict[str, Any] = {
        "combined_equity_curve": [],
        "combined_stats": {},
        "errors": [],
    }

    if len(strategies) != 2:
        combined_view["errors"].append(
            f"compare_backtests requires exactly 2 strategies, got {len(strategies)}"
        )
        # No combined 50/50 blend when the arity is wrong: silently blending
        # the first two is exactly the behavior this guard replaces.
        return {
            "strategies": [
                {
                    "name": s.get("name", "Unknown"),
                    "equity_curve": s.get("equity_curve", []),
                    "drawdown_curve": s.get("drawdown_curve", []),
                    "stats": s.get("stats", {}),
                    "trades": s.get("trades", {}),
                }
                for s in strategies
            ],
            "combined_view": combined_view,
        }

    if len(strategies) >= 2:
        _fill_combined_view(strategies, combined_view)

    return {
        "strategies": [
            {
                "name": s.get("name", "Unknown"),
                "equity_curve": s.get("equity_curve", []),
                "drawdown_curve": s.get("drawdown_curve", []),
                "stats": s.get("stats", {}),
                "trades": s.get("trades", {}),
            }
            for s in strategies
        ],
        "combined_view": combined_view,
    }
