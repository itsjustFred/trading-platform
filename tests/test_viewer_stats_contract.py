"""Cleanup 18-C slice 1 — stats payload contract.

The `/api/backtest/{id}/stats` payload must report the real best/worst closed
trade and expose whole-backtest winners/losers counts instead of silently
labeling the average winner/loser as an extreme.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import viewer.http_helpers
import viewer.routers.backtests
import viewer.routers.portfolios
from shared.models import BacktestMeta, BacktestResult, Trade, TradeExit


def _trade(trade_id: int, pnl: float) -> Trade:
    return Trade(
        id=trade_id,
        symbol="X",
        direction="LONG",
        entry_time="2021-01-01T00:00:00Z",
        entry_price=100.0,
        quantity=10,
        exits=[
            TradeExit(
                time="2021-01-02T00:00:00Z",
                price=100 + pnl / 10,
                quantity=10,
                pnl=pnl,
            )
        ],
        pnl=pnl,
    )


def _result(trades: list[Trade]) -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id="stats-demo",
            created_at="2026-01-01T00:00:00Z",
            engine="vectorbt",
            strategies=["Demo"],
            backtest_start="2021-01-01",
            backtest_end="2021-02-01",
            initial_capital=100000.0,
        ),
        trades=trades,
    )


def _trades() -> list[Trade]:
    return [
        _trade(1, 250.0),
        _trade(2, -80.0),
        _trade(3, 40.0),
        _trade(4, -300.0),
        _trade(5, 90.0),
    ]


def test_core_stats_payload_reports_exact_extremes():
    from viewer import core

    payload = core._stats_payload_from_result(_result(_trades()))

    assert payload["best_trade"] == 250.0
    assert payload["worst_trade"] == -300.0
    # Averages must remain available under their own names.
    assert payload["avg_winner"] == round((250.0 + 40.0 + 90.0) / 3, 2)
    assert payload["avg_loser"] == round((-80.0 + -300.0) / 2, 2)


def test_core_stats_payload_exposes_whole_backtest_winners_and_losers():
    from viewer import core

    payload = core._stats_payload_from_result(_result(_trades()))

    assert payload["winners"] == 3
    assert payload["losers"] == 2
    assert payload["total_trades"] == 5


def test_main_stats_endpoint_serves_exact_extremes(viewer_client, tmp_path):
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    _result(_trades()).save(backtests_dir / "stats-demo.trades.json")

    resp = viewer_client.get("/api/backtest/stats-demo/stats")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["best_trade"] == 250.0
    assert payload["worst_trade"] == -300.0
    assert payload["winners"] == 3
    assert payload["losers"] == 2


def test_core_stats_payload_handles_empty_trade_list():
    from viewer import core

    payload = core._stats_payload_from_result(_result([]))

    # No closed trades: the extremes and averages are unmeasured (null),
    # while the win/loss counts are measured zeros (G22).
    assert payload["best_trade"] is None
    assert payload["worst_trade"] is None
    assert payload["avg_winner"] is None
    assert payload["avg_loser"] is None
    assert payload["winners"] == 0
    assert payload["losers"] == 0


def test_stats_payload_percent_scale_matches_frontend_contract():
    """The frontend `PERCENT_METRIC_SCALES` table claims specific units for each
    percent-like key. This pins the backend half of that contract so a producer
    cannot silently flip between fraction (0..1) and percent points (0..100)."""
    from viewer import core

    payload = core._stats_payload_from_result(_result(_trades()))

    # "points"-scaled keys in frontend/src/api/metricScale.ts.
    for key in ("net_profit_pct", "win_rate", "max_drawdown_pct", "cagr"):
        value = payload[key]
        assert value is None or -100.0 <= value <= 100.0, (
            f"{key}={value!r} is not in percent points (-100..100); "
            "update frontend/src/api/metricScale.ts if the unit changed"
        )
    # "fraction"-scaled keys: probabilities and bounded ratios in 0..1.
    for key in ("psr",):
        value = payload[key]
        assert value is None or 0.0 <= value <= 1.0, (
            f"{key}={value!r} is not a fraction (0..1); "
            "update frontend/src/api/metricScale.ts if the unit changed"
        )


def test_stats_payload_uses_net_pnl_when_fees_are_recorded():
    from viewer import core

    trade = Trade(
        id=1,
        symbol="X",
        direction="LONG",
        entry_time="2021-01-01T00:00:00Z",
        entry_price=100.0,
        quantity=10,
        exits=[
            TradeExit(
                time="2021-01-02T00:00:00Z",
                price=110.0,
                quantity=10,
                pnl=100.0,
            )
        ],
        pnl=100.0,
        fees=10.0,
        net_pnl=90.0,
    )

    payload = core._stats_payload_from_result(_result([trade]))

    assert payload["net_profit"] == 90.0
    assert payload["best_trade"] == 90.0
    assert core._equity_curve_from_trades(_result([trade]))[-1]["equity"] == 100090.0


def test_viewer_trade_risk_uses_realized_evidence_only():
    from viewer import core

    policy_trade = Trade(
        id=1,
        symbol="X",
        direction="LONG",
        entry_time="2021-01-01T00:00:00Z",
        entry_price=100.0,
        quantity=1,
        exits=[],
        pnl=0.0,
        risk_amount=100.0,
        risk_percent=0.01,
        meta={"risk_math": {"risk_target_usd": 100.0, "risk_target_pct": 0.01}},
    )
    realized_trade = Trade(
        id=2,
        symbol="X",
        direction="LONG",
        entry_time="2021-01-01T00:00:00Z",
        entry_price=100.0,
        quantity=1,
        exits=[],
        pnl=0.0,
        risk_amount=100.0,
        risk_percent=0.01,
        meta={
            "risk_math": {
                "realized_risk_amount": 75.0,
                "realized_risk_percent": 0.0075,
            }
        },
    )

    assert core._trade_to_viewer(policy_trade)["risk_amount"] is None
    realized = core._trade_to_viewer(realized_trade)
    assert realized["risk_amount"] == 75.0
    assert realized["risk_percent"] == 0.0075


def test_database_risk_fallback_preserves_policy_values():
    from shared.backtest_store import _apply_backtest_trade_risk_fallbacks

    row = SimpleNamespace(
        meta={
            "risk_math": {
                "risk_target_usd": 100.0,
                "risk_target_pct": 0.01,
                "max_position_pct": 0.05,
            }
        }
    )

    assert _apply_backtest_trade_risk_fallbacks(row, 2.0, 100.0, 0.01) == (2.0, 100.0, 0.01)


def test_database_risk_fallback_accepts_explicit_realized_values():
    from shared.backtest_store import _apply_backtest_trade_risk_fallbacks

    row = SimpleNamespace(
        meta={
            "risk_math": {
                "realized_risk_amount": 75.0,
                "equity_at_entry": 10000.0,
            }
        }
    )

    assert _apply_backtest_trade_risk_fallbacks(row, None, None, None) == (
        None,
        75.0,
        0.0075,
    )


def test_core_stats_payload_preserves_zero_net_pnl_for_flat_trade():
    from viewer import core

    trade = Trade(
        id=1,
        symbol="X",
        direction="LONG",
        entry_time="2021-01-01T00:00:00Z",
        entry_price=100.0,
        quantity=10,
        exits=[],
        pnl=100.0,
        fees=100.0,
        net_pnl=0.0,
    )
    result = _result([trade])
    result.stats = {"total_pnl": 999.0}

    payload = core._stats_payload_from_result(result)

    assert payload["net_profit"] == 0.0
    assert payload["net_profit_pct"] == 0.0
    assert payload["total_trades"] == 1
    assert payload["winners"] == 0
    assert payload["losers"] == 0


def test_portfolio_summary_preserves_zero_pnl_trade_count():

    summary = viewer.http_helpers._portfolio_summary_from_payload(
        {
            "account_capital": 100000.0,
            "combined_stats": {},
            "trades": [
                {
                    "entry_time": "2026-01-01T00:00:00Z",
                    "exit_time": "2026-01-02T00:00:00Z",
                    "pnl": 100.0,
                    "fees": 100.0,
                    "net_pnl": 0.0,
                }
            ],
        }
    )

    assert summary["trade_count"] == 1
    assert summary["net_profit"] == 0.0
    assert summary["total_return"] == 0.0
    assert summary["win_rate"] == 0.0


def test_optimization_summary_preserves_zero_oos_baseline():
    from viewer import core

    summary = core._optimization_summary_payload(
        {
            "id": "opt-zero",
            "best_value": 0.0,
            "best_params": {},
            "effective_best_parameters": {},
            "train_stats": {"total_pnl": 0.0},
            "test_stats": {"total_pnl": 0.0},
            "oos_status": "available",
        },
        Path("opt-zero.json"),
    )

    assert summary["best_value"] == 0.0
    assert summary["train_stats"]["total_pnl"] == 0.0
    assert summary["test_stats"]["total_pnl"] == 0.0
    assert summary["oos_status"] == "available"


def test_backtest_summary_keeps_an_undefined_metric_absent():
    """An unmeasurable Sharpe/PSR/p-value must stay null, not become 0.

    `_safe_float(value, 0.0)` turns an undefined PSR into the worst attainable
    value and an undefined p-value into 1.0, so a run with too few daily returns
    is listed as a measured result. The list payload has to carry the absence
    through to the client, which renders it as unavailable.
    """

    summary = viewer.routers.backtests._backtest_summary_from_meta(
        {
            "id": "undef-1",
            "symbols": ["X"],
            "timeframe": "1d",
            "initial_capital": 100000.0,
            "total_pnl": 0.0,
            "total_return": 0.0,
            "sharpe_ratio": None,
            "psr": None,
            "p_value": None,
        }
    )

    assert summary["sharpe"] is None
    assert summary["psr"] is None
    assert summary["p_value"] is None


def test_backtest_summary_keeps_unmeasured_total_pnl_null():
    """An undefined total_pnl must not surface as a measured 0.00 profit.

    ``_safe_float(meta.get("total_pnl"), 0.0)`` used to publish net_profit
    and net_profit_pct as measured zeroes for a run whose PnL was
    unmeasurable; the null convention applies here too. A measured
    ``total_return`` still yields net_profit_pct when pnl is absent.
    """

    unmeasured = viewer.routers.backtests._backtest_summary_from_meta(
        {
            "id": "no-pnl",
            "initial_capital": 100000.0,
            "total_pnl": None,
            "total_return": None,
        }
    )
    assert unmeasured["net_profit"] is None
    assert unmeasured["net_profit_pct"] is None

    return_only = viewer.routers.backtests._backtest_summary_from_meta(
        {
            "id": "ret-only",
            "initial_capital": 100000.0,
            "total_pnl": None,
            "total_return": 0.25,
        }
    )
    assert return_only["net_profit"] is None
    assert return_only["net_profit_pct"] == 25.0


def test_undefined_metrics_are_not_published_as_zero():
    """The database layer must tell "declared undefined" from "computed as 0"."""
    from shared.backtest_store import _stat_number_or_undefined

    assert _stat_number_or_undefined({"undefined_metrics": ["psr"]}, "psr", 0.0) is None
    # A producer that named the metric with a real zero keeps that zero.
    assert _stat_number_or_undefined({"psr": 0.0}, "psr", 0.0) == 0.0
    # And an artifact written before the convention keeps its old default.
    assert _stat_number_or_undefined({}, "psr", 0.0) == 0.0


def test_non_finite_stats_are_not_published_as_measurements():
    """NaN/Infinity in an artifact has no measurable value, so it stays absent.

    These are the same class of lie as the 0.0 default: `float("nan")` serialises
    to a bare `NaN` token that strict JSON clients reject, and `Infinity` reads as
    an impossibly good Sharpe. Both mean "could not compute", so they resolve to
    None like a named undefined metric - not to the caller's default.
    """
    from shared.backtest_store import _stat_number_or_undefined

    for value in (float("nan"), float("inf"), float("-inf"), "n/a"):
        assert _stat_number_or_undefined({"sharpe_ratio": value}, "sharpe_ratio", 0.0) is None

    # A JSON integer outside float64 range is the same unreadable value: float()
    # raises OverflowError on it, which must resolve to undefined like the rest (#256).
    assert _stat_number_or_undefined({"sharpe_ratio": 10**400}, "sharpe_ratio", 0.0) is None

    # A numeric string is a real measurement written by an older producer.
    assert _stat_number_or_undefined({"sharpe_ratio": "1.25"}, "sharpe_ratio", 0.0) == 1.25


def test_the_backtest_info_payload_publishes_the_artifact_provenance():
    """`/api/backtest/{id}/info` must report where the data came from.

    The same rule as the stats: an empty `data_source` is a claim ("no source"),
    not an absence. The payload publishes what the artifact carries so the
    dashboard can show it instead of guessing, and leaves the rest empty rather
    than inventing a value.
    """
    from viewer.core import _backtest_info_payload

    result = _result([_trade(1, 10.0)])
    result.meta.data.update(
        {
            "source": "dukascopy",
            "requested_data_source": "dukascopy",
            "asset_classes": ["forex"],
            "data_files": ["EURUSD.csv"],
        }
    )

    payload = _backtest_info_payload(result)

    assert payload["data_source"] == "dukascopy"
    assert payload["requested_data_source"] == "dukascopy"
    assert payload["asset_classes"] == ["forex"]
    assert payload["data_files"] == ["EURUSD.csv"]


def test_the_backtest_info_payload_publishes_the_rule_set_and_slippage():
    """The run's rule set and slippage model belong to its configuration.

    The detail page shows them next to capital and risk; without them a run
    with a loss breaker looked identical to a rule-free one. Absent stays empty,
    never a default rule.
    """
    from viewer.core import _backtest_info_payload

    result = _result([_trade(1, 10.0)])
    payload = _backtest_info_payload(result)
    assert payload["rules"] == {}
    assert payload["slippage"] == {}

    rules = {"loss_breaker": {"enabled": True, "daily_loss_fraction": 0.03,
                              "max_drawdown_fraction": 0.08, "flatten_on_trip": True}}
    slippage = {"models": {"XAUUSD": {"model": "bar_spread", "default_bps": 2.0}}}
    result.meta.data.update({"rules_config": rules, "slippage": slippage})

    payload = _backtest_info_payload(result)

    assert payload["rules"] == rules
    assert payload["slippage"] == slippage


def test_compare_payload_keeps_an_undefined_metric_absent(monkeypatch):
    """The compare endpoint must not turn an unmeasured metric into a 0.

    `_safe_float(raw.get("sharpe_ratio"), 0.0)` published an undefined Sharpe as
    a measured zero, and an undefined p-value as the worst attainable 1.0. The
    side-by-side view then ranked a run that could not be measured. The payload
    carries null instead, and a real zero survives as zero.
    """

    result = _result([])
    result.stats = {
        "total_pnl": 0.0,
        "total_return": 0.0,
        "cagr": 0.0,
        "max_drawdown_pct": 0.0,
        "win_rate": 0.0,
        "total_trades": 0,
        "sharpe_ratio": None,
        "psr": None,
        "p_value": None,
        "undefined_metrics": ["sharpe_ratio", "psr", "p_value"],
    }
    monkeypatch.setattr(viewer.http_helpers, "_load_result", lambda _id: result)

    payload = viewer.routers.backtests._backtest_compare_payload("undef-compare")

    assert payload["stats"]["sharpe_ratio"] is None
    assert payload["stats"]["psr"] is None
    assert payload["stats"]["p_value"] is None
    # A measured zero is still a measurement, not an absence.
    assert payload["stats"]["total_return"] == 0.0
    assert payload["stats"]["max_drawdown"] == 0.0


def test_compare_delta_is_absent_when_either_side_is_undefined():
    """An unknown side has no delta; 0.0 would invent one."""
    from viewer.routers.backtests import _compare_stat_delta

    left = {"sharpe_ratio": 1.0, "p_value": None}
    right = {"sharpe_ratio": 2.0, "p_value": 0.04}

    assert _compare_stat_delta(left, right, "sharpe_ratio") == 1.0
    assert _compare_stat_delta(left, right, "p_value") is None
    assert _compare_stat_delta({}, right, "sharpe_ratio") is None


def test_detail_stats_payload_keeps_undefined_ratios_absent():
    """The detail card must show an em dash, not grade a failed computation."""
    from viewer import core

    result = _result(_trades())
    result.stats = {
        "total_pnl": 0.0,
        "total_return": 0.0,
        "cagr": None,
        "max_drawdown_pct": 0.0,
        "sharpe_ratio": None,
        "sortino_ratio": None,
        "calmar_ratio": None,
        "psr": None,
        "p_value": None,
        "undefined_metrics": [
            "cagr",
            "sharpe_ratio",
            "sortino_ratio",
            "calmar_ratio",
            "psr",
            "p_value",
        ],
    }

    payload = core._stats_payload_from_result(result)

    assert payload["sharpe"] is None
    assert payload["sortino"] is None
    assert payload["calmar"] is None
    assert payload["cagr"] is None
    assert payload["psr"] is None
    assert payload["p_value"] is None


def test_quick_stats_keep_undefined_ratios_absent():
    """An empty backtest has no return series, so its ratios are not zero."""
    from viewer import core

    payload = core._quick_stats_and_equity([], 100000.0, "2021-01-01", "2021-02-01")

    assert payload["sharpe"] is None
    assert payload["cagr"] is None
    assert payload["p_value"] is None
    assert payload["psr"] is None
    # Zero profit and zero drawdown *are* measured facts.
    assert payload["net_profit"] == 0
    assert payload["max_drawdown_pct"] == 0


def test_quick_stats_zero_capital_keeps_return_unknown():
    """``initial_capital <= 0`` makes the return ratio unmeasurable (G22).

    Dividing by a non-positive capital is not a measured 0% return: both
    ``total_return`` and ``net_profit_pct`` must publish null.
    """
    from viewer import core

    payload = core._quick_stats_and_equity(
        [{"net_pnl": 50.0}], 0.0, "2021-01-01", "2021-02-01"
    )

    assert payload["total_return"] is None
    assert payload["net_profit_pct"] is None


def test_quick_stats_keep_undefined_drawdown_absent():
    """A null ``max_drawdown_pct`` is unmeasured, not a measured 0% drawdown.

    ``_safe_float`` used to fold the persisted null into ``0.0``, so the list
    card showed a flat curve for a run whose drawdown was never computed.
    """
    from viewer import core

    payload = core._quick_stats_and_equity(
        _trades(),
        100000.0,
        "2021-01-01",
        "2021-02-01",
        cached_stats={
            "total_pnl": 100.0,
            "sharpe_ratio": 0.5,
            "cagr": 0.1,
            "max_drawdown_pct": None,
            "psr": 0.9,
            "p_value": 0.03,
            "undefined_metrics": ["max_drawdown_pct"],
        },
    )

    assert payload["max_drawdown_pct"] is None


def test_backtest_all_item_preserves_an_undefined_cagr():
    """The list card must not turn a missing CAGR into a measured 0.00%.

    `_safe_float(meta.get("cagr"), 0.0)` made an empty or too-short run render a
    green "+0.00%" next to Sharpe/PSR/p-value that correctly read "N/A".
    """

    item = viewer.routers.backtests._backtest_all_item_from_meta(
        {
            "id": "undef-cagr",
            "symbols": ["X"],
            "timeframe": "1d",
            "cagr": None,
        }
    )

    assert item["cagr"] is None


def test_backtest_all_item_keeps_unmeasured_return_and_drawdown_null():
    """A ruined run has no measured return or drawdown: it must not read as 0.

    `_safe_float(..., 0.0)` folded a null total_return / max_drawdown into a
    measured-looking 0%, so the list ranked the row as a real result.
    """

    item = viewer.routers.backtests._backtest_all_item_from_meta(
        {
            "id": "ruined-run",
            "symbols": ["X"],
            "timeframe": "1d",
            "total_return": None,
            "max_drawdown": None,
        }
    )

    assert item["total_return"] is None
    assert item["max_drawdown"] is None


def test_backtest_list_items_carry_the_ruined_flag():
    """`/api/backtests` and `/api/backtests/all` must not drop `ruined`.

    `shared/backtest_store` records `ruined` in the meta so list consumers can
    tell a liquidated run from a measured one; both output mappers used to
    drop the field, so a ruined run ranked like a normal result (HR-K11).
    """

    meta = {
        "id": "ruined-list",
        "symbols": ["X"],
        "timeframe": "1d",
        "ruined": True,
        "total_return": None,
        "sharpe_ratio": None,
    }

    summary = viewer.routers.backtests._backtest_summary_from_meta(meta)
    assert summary["ruined"] is True

    item = viewer.routers.backtests._backtest_all_item_from_meta(meta)
    assert item["ruined"] is True

    # A run without the flag (legacy artifact) reads as not ruined — on both
    # mappers, not just the "all" one.
    legacy_meta = {"id": "legacy", "symbols": ["X"], "timeframe": "1d"}
    legacy_summary = viewer.routers.backtests._backtest_summary_from_meta(legacy_meta)
    assert legacy_summary["ruined"] is False
    legacy = viewer.routers.backtests._backtest_all_item_from_meta(legacy_meta)
    assert legacy["ruined"] is False


def test_stats_payload_total_return_present_null_stays_null():
    """A recorded ``total_return: null`` is unmeasured, not a cue to recompute.

    The net/capital fallback exists only for artifacts that never recorded
    the key; a producer that wrote an explicit null (e.g. a ruined run whose
    return is undefined) must keep it null rather than get a computed guess
    published as if it were measured (hist-cubic-2-172).
    """
    from viewer import core

    result = _result(_trades())
    result.stats = {
        "total_pnl": 1000.0,
        "total_return": None,
        # Canonical keys present so the persisted stats are used as-is: the
        # producer recorded an explicit null without naming the metric in
        # ``undefined_metrics``.
        "sharpe_ratio": 0.5,
        "cagr": 0.1,
        "max_drawdown_pct": 0.2,
    }

    payload = core._stats_payload_from_result(result)

    assert payload["total_return"] is None
    # And the null carries its reason: recorded-as-unmeasured, not a bare dash.
    assert payload["missing_reasons"]["total_return"] == "recorded as unmeasured"


def test_stats_payload_missing_reasons_explain_null_stats():
    """Every null stat carries why it is missing (G22 value-or-reason)."""
    from viewer import core

    result = _result(_trades())
    result.stats = {
        "total_pnl": 0.0,
        "total_return": 0.0,
        "cagr": None,
        "max_drawdown_pct": 0.0,
        "sharpe_ratio": None,
        "sortino_ratio": None,
        "calmar_ratio": None,
        "psr": None,
        "p_value": None,
        "undefined_metrics": [
            "cagr",
            "sharpe_ratio",
            "sortino_ratio",
            "calmar_ratio",
            "psr",
            "p_value",
        ],
    }

    payload = core._stats_payload_from_result(result)
    reasons = payload["missing_reasons"]

    for key in ("sharpe", "sortino", "calmar", "cagr", "psr", "p_value"):
        assert reasons[key] == "the engine could not compute this metric"
    # Measured stats get no reason.
    assert "net_profit" not in reasons
    assert "win_rate" not in reasons


def test_stats_payload_missing_reasons_name_the_ruin():
    from viewer import core

    result = _result(_trades())
    result.stats = {
        "total_pnl": 0.0,
        "total_return": None,
        "cagr": None,
        "max_drawdown_pct": 0.0,
        "sharpe_ratio": None,
        "psr": None,
        "ruined": True,
        "undefined_metrics": ["sharpe_ratio", "psr", "total_return"],
    }

    payload = core._stats_payload_from_result(result)
    reasons = payload["missing_reasons"]

    assert "ruined run" in reasons["sharpe"]
    assert "ruined run" in reasons["total_return"]


def test_stats_payload_total_return_falls_back_only_when_key_absent():
    """The net/capital fallback still serves artifacts without the key."""
    from viewer import core

    result = _result([])
    result.stats = {
        "total_pnl": 1000.0,
        "sharpe_ratio": 0.5,
        "cagr": 0.1,
        "max_drawdown_pct": 0.2,
    }
    result.meta.initial_capital = 100000.0

    payload = core._stats_payload_from_result(result)

    assert payload["total_return"] == 0.01


def test_stats_payload_total_return_non_finite_stays_null():
    """A recorded but unreadable total_return is unmeasured, not a guess (G22)."""
    from viewer import core

    for bad in (float("nan"), float("inf"), "not-a-number", True):
        result = _result(_trades())
        result.stats = {
            "total_pnl": 1000.0,
            "total_return": bad,
            "sharpe_ratio": 0.5,
            "cagr": 0.1,
            "max_drawdown_pct": 0.2,
        }
        result.meta.initial_capital = 100000.0

        payload = core._stats_payload_from_result(result)

        assert payload["total_return"] is None, f"{bad!r} must not become a guess"


def test_stats_payload_to_metric_map_is_pinned():
    """Pin the payload->producer spelling map against silent drift (G22).

    ``runner/stats.py`` owns the ``undefined_metrics`` spellings; this map is
    the only link between a null payload key and its reason. Pinning the whole
    dict means an accidental edit fails here instead of degrading every
    reason to "not measured".
    """
    from viewer import core

    assert core._STATS_PAYLOAD_TO_METRIC == {
        "sharpe": "sharpe_ratio",
        "sortino": "sortino_ratio",
        "calmar": "calmar_ratio",
        "cagr": "cagr",
        "max_drawdown_pct": "max_drawdown_pct",
        "psr": "psr",
        "p_value": "p_value",
        "win_rate": "win_rate",
        "profit_factor": "profit_factor",
        "total_return": "total_return",
        "net_profit": "total_pnl",
        "net_profit_pct": "total_pnl",
        "avg_trade_pnl": "total_pnl",
        "expectancy": "total_pnl",
        "best_trade": "total_pnl",
        "worst_trade": "total_pnl",
        "avg_winner": "total_pnl",
        "avg_loser": "total_pnl",
    }

    # Producer-side pin: every mapped spelling must be a canonical
    # ``BacktestStats`` field — a name ``runner/stats.py`` can actually write
    # and name in ``undefined_metrics``. A rename there would otherwise
    # degrade every reason to "not measured" while the dict-equality assert
    # above still passes.
    from dataclasses import fields

    from shared.models import BacktestStats

    canonical = {f.name for f in fields(BacktestStats)}
    assert set(core._STATS_PAYLOAD_TO_METRIC.values()) <= canonical

    # Producer-side pin: every mapped spelling must appear in
    # ``runner/stats.py`` — as an ``undefined_metrics`` literal or a
    # ``BacktestStats`` kwarg — so a rename there fails here instead of
    # silently degrading every reason to "not measured".
    import pathlib
    import re

    stats_source = pathlib.Path("runner/stats.py").read_text(encoding="utf-8")
    for spelling in core._STATS_PAYLOAD_TO_METRIC.values():
        assert re.search(rf"\b{re.escape(spelling)}\b", stats_source), (
            f"{spelling} is not emitted by runner/stats.py"
        )


def test_stats_payload_win_rate_and_profit_factor_stay_unknown():
    """No-trade runs must not publish coerced 0 for unmeasured ratios (G22)."""
    from viewer import core

    result = _result([])
    result.stats = {
        "total_pnl": 0.0,
        "total_return": 0.0,
        # Canonical keys present so the persisted stats are used as-is.
        "sharpe_ratio": None,
        "cagr": None,
        "max_drawdown_pct": None,
        "win_rate": None,
        "profit_factor": None,
        "undefined_metrics": ["win_rate", "profit_factor"],
    }

    payload = core._stats_payload_from_result(result)

    assert payload["win_rate"] is None
    assert payload["profit_factor"] is None
    reasons = payload["missing_reasons"]
    assert reasons["win_rate"] == "the engine could not compute this metric"
    assert reasons["profit_factor"] == "the engine could not compute this metric"


def test_stats_payload_no_trade_run_keeps_ratios_unknown():
    """A real no-trade run must not publish the producer's coerced 0 (G22).

    ``runner/stats.py``'s no-trades branch sets ``win_rate = 0.0`` /
    ``profit_factor = 0.0`` without naming them in ``undefined_metrics``, so
    the payload cannot rely on the producer's refusal list: zero closed
    trades is itself the reason they are unmeasured.
    """
    from viewer import core

    result = _result([])
    result.stats = {
        "total_trades": 0,
        "total_pnl": 0.0,
        "total_return": 0.0,
        # Exactly what compute_stats publishes for a run that never traded.
        "win_rate": 0.0,
        "profit_factor": 0.0,
    }

    payload = core._stats_payload_from_result(result)

    assert payload["win_rate"] is None
    assert payload["profit_factor"] is None
    assert payload["expectancy"] is None
    # Trade extremes and win/loss averages are closed-trade derived too:
    # a no-trade run must not publish the producer's coerced 0 for them.
    for key in ("best_trade", "worst_trade", "avg_winner", "avg_loser"):
        assert payload[key] is None, key
    reasons = payload["missing_reasons"]
    assert reasons["win_rate"] == "no closed trades to measure"
    assert reasons["profit_factor"] == "no closed trades to measure"
    assert reasons["expectancy"] == "no closed trades to measure"
    for key in ("best_trade", "worst_trade", "avg_winner", "avg_loser"):
        assert reasons[key] == "no closed trades to measure", key


def test_stats_payload_all_winners_profit_factor_is_unbounded():
    """Trades but no losers: profit factor is unbounded, not unmeasured (S2)."""
    from viewer import core

    result = _result([_trade(1, 100.0), _trade(2, 50.0)])
    result.stats = {
        "total_trades": 2,
        "total_pnl": 150.0,
        "total_return": 0.0015,
        "sharpe_ratio": 1.0,
        "cagr": 0.1,
        "max_drawdown_pct": -1.0,
    }

    payload = core._stats_payload_from_result(result)

    assert payload["profit_factor"] is None
    assert (
        payload["missing_reasons"]["profit_factor"]
        == "no losing trades: profit factor unbounded"
    )


def test_stats_payload_missing_trade_rows_get_their_own_reason():
    """Producer counted trades but no rows loaded: not "no trades" (S3)."""
    from viewer import core

    result = _result([])
    result.stats = {
        "total_trades": 4,
        "total_pnl": 120.0,
        "total_return": 0.0012,
        "sharpe_ratio": None,
        "cagr": None,
        "max_drawdown_pct": None,
    }

    payload = core._stats_payload_from_result(result)

    assert payload["total_trades"] == 4
    assert payload["win_rate"] is None
    assert payload["profit_factor"] is None
    for key in ("win_rate", "profit_factor", "expectancy", "best_trade"):
        assert payload["missing_reasons"][key] == (
            "closed trades were recorded but their rows are unavailable"
        ), key


def test_backtest_all_item_keeps_measured_return_and_drawdown():

    item = viewer.routers.backtests._backtest_all_item_from_meta(
        {
            "id": "measured-run",
            "symbols": ["X"],
            "timeframe": "1d",
            "total_return": -0.25,
            "max_drawdown": -0.4,
        }
    )

    assert item["total_return"] == -0.25
    assert item["max_drawdown"] == 0.4


def test_portfolio_summary_preserves_an_undefined_p_value():
    """An empty portfolio has no p-value; 1.0 is the worst measured value."""

    summary = viewer.http_helpers._portfolio_summary_from_payload(
        {
            "account_capital": 100000.0,
            "combined_stats": {},
            "trades": [],
        }
    )

    assert summary["p_value"] is None


def test_portfolio_stats_round_trip_preserves_an_undefined_p_value():
    """`from_dict`/`to_dict` must not resurrect the old 1.0 default."""
    from shared.models import PortfolioStats

    stats = PortfolioStats.from_dict({"p_value": None})

    assert stats.p_value is None
    assert stats.to_dict()["p_value"] is None


def test_empty_portfolio_does_not_invent_a_worst_case_psr_or_p_value():
    """No component returns means neither ratio was computed.

    `0.0` for PSR and `1.0` for p-value are the worst attainable readings, not
    neutral defaults; an empty portfolio must publish them as absent.
    """
    from datetime import datetime, timezone


    _correlation, _equity, stats = viewer.routers.portfolios._portfolio_combined_metrics(
        [],
        account_capital=100000.0,
        now=datetime.now(timezone.utc),
    )

    assert stats["psr"] is None
    assert stats["p_value"] is None


def test_the_backtest_info_payload_recovers_a_legacy_runs_rule_set():
    """A run from before ``rules_config`` keeps its rules under ``meta.data["rules"]``.

    "Re-run" prefills from ``info.rules``; reading only ``rules_config`` re-ran
    such a run without its loss breaker and said nothing. The same recovery
    the optimizer uses (``runner/optimizer.py::_configured_rules_from_base_result``)
    applies, and a legacy block it refuses is flagged rather than dropped.
    """
    from viewer.core import _backtest_info_payload

    result = _result([_trade(1, 10.0)])
    payload = _backtest_info_payload(result)
    assert payload["rules_unrecoverable"] is False
    assert payload["rules_rebuilt"] is False

    resolved = {"enabled": True, "daily_loss_fraction": 0.03, "flatten_on_trip": True,
                "sources": {"daily_loss_fraction": "config"}}
    result.meta.data["rules"] = {"loss_breaker": {"EURUSD": resolved}}

    payload = _backtest_info_payload(result)

    assert payload["rules"] == {"loss_breaker": {"enabled": True, "daily_loss_fraction": 0.03,
                                                 "flatten_on_trip": True}}
    assert payload["rules_unrecoverable"] is False
    # Rebuilt from resolved per-symbol values, not the configured rule: flagged.
    assert payload["rules_rebuilt"] is True

    # An empty ``rules_config`` carries no rule, so it is no source either.
    result.meta.data["rules_config"] = {}
    payload = _backtest_info_payload(result)
    assert payload["rules"] == {"loss_breaker": {"enabled": True, "daily_loss_fraction": 0.03,
                                                 "flatten_on_trip": True}}
    assert payload["rules_rebuilt"] is True
    del result.meta.data["rules_config"]

    result.meta.data["rules"] = {"loss_breaker": {"EURUSD": resolved, "GBPUSD": resolved}}

    payload = _backtest_info_payload(result)

    assert payload["rules"] == {}
    assert payload["rules_unrecoverable"] is True
    assert payload["rules_rebuilt"] is False

    result.meta.data["rules_config"] = {"loss_breaker": {"enabled": True}}
    payload = _backtest_info_payload(result)
    assert payload["rules"] == {"loss_breaker": {"enabled": True}}
    assert payload["rules_rebuilt"] is False


def test_an_explicitly_null_rule_set_or_slippage_publishes_empty():
    """A stored ``null`` means "none", the same as an absent key — never ``null``."""
    from viewer.core import _backtest_info_payload

    result = _result([_trade(1, 10.0)])
    result.meta.data.update({"rules_config": None, "slippage": None})

    payload = _backtest_info_payload(result)

    assert payload["rules"] == {}
    assert payload["slippage"] == {}


def test_stats_endpoint_passes_through_nested_rejected_signals(viewer_client, tmp_path):
    # #801: the backtest detail page reads the nested rejected_signals value
    # from /api/backtest/{id}/stats. Pin that the endpoint serves it when the
    # persisted result carries it, and omits it for older results.
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)

    legacy = _result(_trades())
    legacy.meta.id = "legacy-stats-demo"
    legacy.save(backtests_dir / "legacy-stats-demo.trades.json")
    legacy_resp = viewer_client.get("/api/backtest/legacy-stats-demo/stats")
    assert legacy_resp.status_code == 200
    assert "rejected_signals" not in legacy_resp.json()

    rejected = {
        "count": 12,
        "entries": [
            {
                "time": "2021-01-01T00:00:00Z",
                "symbol": "XAUUSD",
                "reason": "stop_equals_entry",
            }
        ],
    }
    result = _result(_trades())
    result.meta.id = "rejected-stats-demo"
    result.stats = {
        "total_pnl": 0.0,
        "sharpe_ratio": 0.0,
        "cagr": 0.0,
        "max_drawdown_pct": 0.0,
        "rejected_signals": rejected,
    }
    result.save(backtests_dir / "rejected-stats-demo.trades.json")

    resp = viewer_client.get("/api/backtest/rejected-stats-demo/stats")

    assert resp.status_code == 200
    assert resp.json()["rejected_signals"] == rejected
