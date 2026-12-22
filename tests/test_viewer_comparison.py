"""Cleanup 18-C slice 5 — comparison helpers validate their inputs.

`compare_backtests` promised "2+ backtests" but silently blended only the
first two; `pearson_correlation` is public module API without a
length/finiteness guard.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest


def _strategy(name: str, curve: list[list]) -> dict:
    return {
        "name": name,
        "equity_curve": curve,
        "drawdown_curve": [],
        "stats": {},
        "trades": {},
    }


class TestPearsonCorrelation:
    def test_perfect_correlation(self):
        from viewer.comparison import pearson_correlation

        assert pearson_correlation([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]) == pytest.approx(1.0)

    def test_mismatched_lengths_return_zero_not_wrong_value(self):
        from viewer.comparison import pearson_correlation

        assert pearson_correlation([1.0, 2.0, 3.0], [1.0, 2.0]) == 0.0

    def test_non_finite_inputs_return_zero(self):
        from viewer.comparison import pearson_correlation

        assert pearson_correlation([1.0, float("nan"), 3.0], [1.0, 2.0, 3.0]) == 0.0
        assert pearson_correlation([1.0, 2.0, 3.0], [1.0, float("inf"), 3.0]) == 0.0

    def test_empty_inputs_return_zero_without_raising(self):
        from viewer.comparison import pearson_correlation

        assert pearson_correlation([], []) == 0.0

    def test_zero_variance_returns_zero(self):
        from viewer.comparison import pearson_correlation

        assert pearson_correlation([5.0, 5.0, 5.0], [1.0, 2.0, 3.0]) == 0.0


class TestCompareBacktestsArity:
    def test_requires_two_strategies(self):
        from viewer.comparison import compare_backtests

        curve = [["2024-01-01", 100000.0], ["2024-01-02", 101000.0]]
        result = compare_backtests([_strategy("only", curve)])
        assert any("exactly 2" in error.lower() for error in result["combined_view"]["errors"])

    def test_rejects_more_than_two_with_explicit_error(self):
        from viewer.comparison import compare_backtests

        curve = [["2024-01-01", 100000.0], ["2024-01-02", 101000.0]]
        result = compare_backtests(
            [
                _strategy("a", curve),
                _strategy("b", curve),
                _strategy("c", curve),
            ]
        )
        # The third strategy must not be silently dropped.
        assert any(
            "exactly 2" in error.lower() or "3" in error
            for error in result["combined_view"]["errors"]
        )
        # All strategies are still reported for the per-strategy table.
        assert [s["name"] for s in result["strategies"]] == ["a", "b", "c"]

    def test_two_strategies_still_produce_combined_view(self):
        from viewer.comparison import compare_backtests

        curve_a = [["2024-01-01", 100000.0], ["2024-01-02", 101000.0]]
        curve_b = [["2024-01-01", 100000.0], ["2024-01-02", 99000.0]]
        result = compare_backtests(
            [_strategy("a", curve_a), _strategy("b", curve_b)]
        )
        assert len(result["combined_view"]["combined_equity_curve"]) == 2
        assert result["combined_view"]["errors"] == []


def _hourly_curve(symbol_step: float) -> list[list]:
    """20 days of hourly points in Unix seconds, as `_equity_to_viewer` builds them.

    Every third day loses, so the curve has a Sortino ratio.
    """
    start = 1_704_067_200  # 2024-01-01T00:00:00Z, a Monday
    equity = 100_000.0
    curve = []
    for hour in range(20 * 24):
        direction = -1 if hour // 24 % 3 == 2 else 1
        equity *= 1 + direction * symbol_step * (1 if hour % 7 < 4 else -1)
        curve.append([start + hour * 3600, equity])
    return curve


@pytest.mark.parametrize("symbol", ["BTCUSD", "EURUSD"])
def test_combined_ratios_use_the_canonical_daily_definition(symbol):
    """#282: an hourly curve was annualised as if every bar were one day."""
    from runner.stats import compute_stats
    from shared.models import EquityPoint
    from viewer.comparison import compare_backtests

    a = {**_strategy("a", _hourly_curve(0.002)), "symbols": [symbol]}
    b = {**_strategy("b", _hourly_curve(0.001)), "symbols": [symbol]}
    view = compare_backtests([a, b])["combined_view"]

    expected = compute_stats(
        [],
        equity_curve=[
            EquityPoint(
                time=datetime.fromtimestamp(time, tz=timezone.utc).isoformat(), equity=equity
            )
            for time, equity in view["combined_equity_curve"]
        ],
        symbols=[symbol],
    )
    stats = view["combined_stats"]
    assert stats["sharpe"] == round(expected["sharpe_ratio"], 3)
    assert stats["sortino"] == round(expected["sortino_ratio"], 3)
    assert stats["max_drawdown"] == round(expected["max_drawdown_pct"], 4)
    assert stats["max_drawdown"] < 0
    assert stats["sharpe"] > 0


@pytest.mark.parametrize("known", [[], ["BTCUSD"]])
def test_ratios_are_null_when_a_compared_backtest_names_no_symbols(known):
    """The asset class sets the annualisation, so it is not guessed."""
    from viewer.comparison import compare_backtests

    a = {**_strategy("a", _hourly_curve(0.002)), "symbols": known}
    stats = compare_backtests([a, _strategy("b", _hourly_curve(0.001))])["combined_view"][
        "combined_stats"
    ]

    assert stats["sharpe"] is None
    assert stats["sortino"] is None
    assert stats["max_drawdown"] < 0


def test_an_undefined_combined_ratio_is_null_not_zero():
    from viewer.comparison import compare_backtests

    curve = [["2024-01-01", 100000.0], ["2024-01-02", 101000.0]]
    a, b = ({**_strategy(name, curve), "symbols": ["EURUSD"]} for name in ("a", "b"))
    stats = compare_backtests([a, b])["combined_view"]["combined_stats"]

    assert stats["sharpe"] is None
    assert stats["net_return_pct"] == pytest.approx(1.0)


def test_the_compare_endpoint_annualises_for_the_compared_symbols(monkeypatch):
    """The endpoint drops a backtest it cannot read, so pin the whole payload."""
    import viewer.http_helpers as helpers
    from runner.stats import compute_stats
    from shared.models import BacktestMeta, BacktestResult, EquityPoint
    from viewer.routers.backtests import _compare_backtests_payload

    def _result(backtest_id: str, step: float) -> BacktestResult:
        return BacktestResult(
            meta=BacktestMeta(
                id=backtest_id,
                created_at="2024-02-01T00:00:00+00:00",
                engine="native",
                strategies=[backtest_id],
                data={"symbols": ["BTCUSD"], "timeframes": ["1h"], "source": "alpaca"},
            ),
            trades=[],
            equity_curve=[
                EquityPoint(
                    time=datetime.fromtimestamp(time, tz=timezone.utc).isoformat(), equity=equity
                )
                for time, equity in _hourly_curve(step)
            ],
        )

    results = {"a": _result("a", 0.002), "b": _result("b", 0.001)}
    monkeypatch.setattr(helpers, "_load_result", results.get)

    payload = _compare_backtests_payload("a,b")

    assert [s["name"] for s in payload["strategies"]] == ["a (native)", "b (native)"]
    view = payload["combined_view"]
    assert view["errors"] == []
    expected = compute_stats(
        [],
        equity_curve=[
            EquityPoint(
                time=datetime.fromtimestamp(time, tz=timezone.utc).isoformat(), equity=equity
            )
            for time, equity in view["combined_equity_curve"]
        ],
        symbols=["BTCUSD"],
    )
    assert view["combined_stats"]["sharpe"] == pytest.approx(expected["sharpe_ratio"], abs=1e-3)
