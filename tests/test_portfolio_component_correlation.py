"""Per-component correlation to the combined portfolio and the trade win rate.

The frontend shows each component's correlation to the whole portfolio. The
pairwise ``correlation_matrix`` alone cannot give it (it lacks the component
volatilities), so the backend computes it from the same daily return streams
the combined equity is built from.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

import viewer.http_helpers as http_helpers
import viewer.routers.portfolios as portfolios


def _series(name: str, values: list[float]) -> pd.Series:
    index = pd.date_range("2024-01-01", periods=len(values), freq="D", tz="UTC")
    return pd.Series(values, index=index, name=name)


def test_component_correlation_uses_the_combined_return_stream():
    # Different volatilities: a matrix-only formula assuming equal vols gives
    # the same answer for both components; the real correlation does not.
    calm = _series("calm", [0.001, -0.001, 0.002, -0.002, 0.001, 0.0])
    wild = _series("wild", [0.05, 0.02, -0.04, 0.03, -0.06, 0.01])

    result = portfolios._component_correlations_to_portfolio([calm, wild])

    combined = pd.concat([calm, wild], axis=1).sum(axis=1)
    assert math.isclose(result["calm"], calm.corr(combined), abs_tol=1e-4)
    assert math.isclose(result["wild"], wild.corr(combined), abs_tol=1e-4)
    assert result["wild"] > result["calm"]


def test_a_component_without_a_bar_contributes_a_zero_return_that_day():
    # The combined equity counts a component without a bar as 0 that day, so
    # the correlation is against that same stream, not an overlap-only one.
    early = _series("early", [0.02, -0.01, 0.03, -0.02])
    late_index = pd.date_range("2024-01-03", periods=4, freq="D", tz="UTC")
    late = pd.Series([0.01, 0.04, -0.03, 0.02], index=late_index, name="late")

    result = portfolios._component_correlations_to_portfolio([early, late])

    aligned = pd.concat([early, late], axis=1).fillna(0.0)
    portfolio = aligned.sum(axis=1)
    assert math.isclose(result["early"], aligned["early"].corr(portfolio), abs_tol=1e-4)
    assert math.isclose(result["late"], aligned["late"].corr(portfolio), abs_tol=1e-4)
    overlap_only = early.corr(portfolio.loc[early.index])
    assert not math.isclose(result["early"], overlap_only, abs_tol=1e-3)


def test_single_component_correlates_perfectly_and_flat_is_unknown():
    moving = _series("a", [0.01, -0.02, 0.03, 0.0])
    assert math.isclose(portfolios._component_correlations_to_portfolio([moving])["a"], 1.0)

    flat = _series("flat", [0.0, 0.0, 0.0, 0.0])
    result = portfolios._component_correlations_to_portfolio([moving, flat])
    # A flat stream has no variance: its correlation is undefined, never 0.
    assert result["flat"] is None


def test_no_components_gives_no_correlations():
    assert portfolios._component_correlations_to_portfolio([]) == {}


def test_portfolio_win_rate_comes_from_the_combined_trades():
    trades = [{"pnl": 10.0}, {"pnl": -5.0}, {"pnl": 3.0}, {"pnl": 0.0}]
    assert portfolios._portfolio_trade_win_rate(trades) == 0.5


def test_portfolio_win_rate_keeps_four_decimals():
    trades = [{"pnl": 10.0}, {"pnl": -5.0}, {"pnl": -3.0}]
    assert portfolios._portfolio_trade_win_rate(trades) == 0.3333


def test_portfolio_win_rate_without_trades_is_unknown():
    assert portfolios._portfolio_trade_win_rate([]) is None


def test_normalized_payload_keeps_the_correlation_and_leaves_old_ones_unknown():
    import viewer.http_helpers as vh

    components = vh._build_portfolio_components(
        [
            {"strategy_name": "a", "symbol": "EURUSD", "correlation_to_portfolio": 0.42},
            {"strategy_name": "b", "symbol": "XAUUSD", "settings": {"correlation_to_portfolio": -0.1}},
            {"strategy_name": "c", "symbol": "NAS100"},
        ]
    )

    assert [c["correlation_to_portfolio"] for c in components] == [0.42, -0.1, None]


def test_a_non_numeric_stored_correlation_is_unknown_not_zero():
    import viewer.http_helpers as vh

    components = vh._build_portfolio_components(
        [{"strategy_name": "a", "symbol": "EURUSD", "correlation_to_portfolio": "stale"}]
    )

    assert components[0]["correlation_to_portfolio"] is None


def test_the_stored_correlation_wins_over_a_settings_copy():
    import viewer.http_helpers as vh

    components = vh._build_portfolio_components(
        [
            {
                "strategy_name": "a",
                "symbol": "EURUSD",
                "correlation_to_portfolio": 0.42,
                "settings": {"correlation_to_portfolio": -0.1},
            }
        ]
    )
    assert components[0]["correlation_to_portfolio"] == 0.42


def test_re_saving_a_portfolio_record_keeps_the_correlation():
    # Rename re-saves the DB record through this builder; a portfolio with no
    # JSON file is read back from that record alone.
    model = portfolios._portfolio_payload_to_model(
        {
            "id": "p1",
            "name": "Basket",
            "components": [
                {"strategy_name": "a", "symbol": "EURUSD", "correlation_to_portfolio": 0.42}
            ],
        }
    )

    assert model.components[0].settings["correlation_to_portfolio"] == 0.42


def test_a_stored_portfolio_reads_win_rate_and_profit_factor_from_its_trades():
    """Portfolios created before the trade-based combined stats stored a measured
    0.0 for both; reading one back must not show those as real values."""
    from viewer import http_helpers

    payload = {
        "id": "old-portfolio",
        "name": "Old",
        "account_capital": 100000.0,
        "components": [
            {"component_id": "component-001", "strategy_name": "s", "symbol": "EURUSD", "timeframe": "1d", "weight": 1.0}
        ],
        "combined_stats": {"sharpe": 0.4, "win_rate": 0.0, "profit_factor": 0.0, "net_profit": 30.0},
        "trades": [
            {"component_id": "component-001", "symbol": "EURUSD", "pnl": 50.0, "entry_time_iso": "2024-01-02T00:00:00+00:00", "exit_time_iso": "2024-01-03T00:00:00+00:00"},
            {"component_id": "component-001", "symbol": "EURUSD", "pnl": -20.0, "entry_time_iso": "2024-01-04T00:00:00+00:00", "exit_time_iso": "2024-01-05T00:00:00+00:00"},
        ],
    }

    stats = http_helpers._normalize_portfolio_payload(payload)["combined_stats"]

    assert stats["win_rate"] == 0.5
    assert stats["profit_factor"] == 2.5
    assert stats["sharpe"] == 0.4


@pytest.mark.parametrize("unknown", [{}, {"pnl": None}, {"pnl": "n/a"}, {"pnl": float("nan")}])
def test_a_trade_without_a_pnl_makes_the_trade_rates_unknown_not_zero(unknown):
    """A legacy row without a P&L is not a losing or flat trade: counting it as
    0.0 lowered the win rate and could turn it into a measured 0."""
    trades = [{"pnl": 10.0}, {"pnl": -5.0}, unknown]

    assert portfolios._portfolio_trade_win_rate(trades) is None
    assert http_helpers._portfolio_trade_profit_factor(trades) is None


def test_a_stored_portfolio_with_a_pnl_less_trade_reads_unknown_rates():
    payload = {
        "id": "legacy",
        "name": "Legacy",
        "account_capital": 100000.0,
        "components": [
            {"component_id": "c1", "strategy_name": "s", "symbol": "EURUSD", "timeframe": "1d", "weight": 1.0}
        ],
        "combined_stats": {"sharpe": 0.4, "win_rate": 0.0, "profit_factor": 0.0, "net_profit": 30.0},
        "trades": [
            {"component_id": "c1", "symbol": "EURUSD", "entry_time_iso": "2024-01-02T00:00:00+00:00"},
        ],
    }

    stats = http_helpers._normalize_portfolio_payload(payload)["combined_stats"]

    assert stats["win_rate"] is None
    assert stats["profit_factor"] is None
