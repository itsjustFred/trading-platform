"""``rules.loss_breaker`` — the live loss breaker as a backtest rule (#431).

Live parity is one rule set a backtest/optimization run can switch on:
``rules.loss_breaker`` mirrors ``live_runner/loss_breaker.py`` — equity is
mark-to-market (realized + unrealized), the daily breaker measures the drop
from the start-of-day equity (last equity observed before the UTC day
boundary) and re-bases/clears at the UTC rollover, the drawdown breaker
measures from the peak equity ever observed and never resets inside a run,
and a breach refuses NEW entries only — exits and already-resting orders
are never touched. No ``rules`` section reproduces today's results
byte-identically.
"""

import pandas as pd
import pytest
from pydantic import ValidationError

from runner.engine import TradeEngine
from runner.engines.base import BacktestConfig
from runner.engines.contract import (
    LOSS_BREAKER_REFUSED_ENTRIES_KEY,
    LOSS_BREAKER_TRIPS_KEY,
)
from runner.engines.rules import LossBreakerRule


def _frame(
    closes: list[float],
    *,
    start: str = "2024-01-01",
    freq: str = "h",
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> pd.DataFrame:
    stamps = pd.date_range(start, periods=len(closes), freq=freq, tz="UTC")
    n = len(closes)
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "open": list(closes),
            "high": highs if highs is not None else [c + 0.2 for c in closes],
            "low": lows if lows is not None else [c - 0.2 for c in closes],
            "close": list(closes),
            "volume": [1000.0] * n,
        }
    )


def _strategy(entries: set[int], *, direction: str = "LONG", **fields):
    """A ``generate_signals`` firing ``entries`` at the given bar indexes."""

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = direction
        keys = sorted({key for f in fields.values() for key in f})
        for key in keys:
            out[key] = pd.Series(index=df.index, dtype=object)
        for idx in sorted(entries):
            out.loc[idx, "entries"] = True
            for key, spec in fields.items():
                if idx in spec:
                    out.loc[idx, key] = spec[idx]
        return out

    return strategy_fn


def _engine(rules=None, **config_overrides):
    config = {
        "strategy_name": "test",
        "symbols": ["EURUSD"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-03",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        # The default 1.0 leverage caps ~2 positions of this size; the
        # multi-position scenarios need headroom to build a real drawdown.
        "max_leverage": 10.0,
        "parameters": {"fees": "zero", "slippage": "none"},
        "rules": rules,
    }
    config.update(config_overrides)
    return TradeEngine(BacktestConfig(**config), symbol="EURUSD")


# Declining closes shared by the trip scenarios: flat 100 for bars 0-5,
# then 99/98/97/96 and flat 96 afterwards (40 hourly bars from
# 2024-01-01 00:00 UTC — bar 24 is the first bar of 2024-01-02).
_DECLINE = [100.0] * 6 + [99.0, 98.0, 97.0] + [96.0] * 31


def _run_decline(entries: set[int], rules=None, **config_overrides):
    engine = _engine(rules=rules, **config_overrides)
    return engine.run(_frame(_DECLINE), _strategy(entries))


# ─── Rule model / config validation ──────────────────────────────────────────


def test_loss_breaker_rule_defaults_match_live():
    # Live defaults: enabled, 5 % daily, 20 % drawdown
    # (live_runner/loss_breaker.py DEFAULT_*).
    rule = LossBreakerRule()
    assert rule.enabled is True
    assert rule.daily_loss_fraction == pytest.approx(0.05)
    assert rule.max_drawdown_fraction == pytest.approx(0.20)
    assert rule.flatten_on_trip is False


def test_loss_breaker_rule_rejects_out_of_range_fractions():
    with pytest.raises(ValidationError):
        LossBreakerRule(daily_loss_fraction=0.0)
    with pytest.raises(ValidationError):
        LossBreakerRule(daily_loss_fraction=1.5)
    with pytest.raises(ValidationError):
        LossBreakerRule(max_drawdown_fraction=-0.1)


def test_loss_breaker_rule_rejects_unknown_keys():
    with pytest.raises(ValidationError):
        LossBreakerRule(daily_loss_pct=5.0)


def test_loss_breaker_config_rejects_invalid_section():
    with pytest.raises(ValidationError):
        _engine(rules={"loss_breaker": {"daily_loss_fraction": 2.0}})


# ─── Default run unchanged ───────────────────────────────────────────────────


def test_no_rules_publishes_no_loss_breaker_stats():
    result = _run_decline({0})
    assert LOSS_BREAKER_TRIPS_KEY not in result.stats
    assert LOSS_BREAKER_REFUSED_ENTRIES_KEY not in result.stats
    assert "loss_breaker" not in (result.meta.data.get("rules") or {})


def test_empty_rules_section_is_not_a_configured_rule():
    # ``rules: {}`` / ``rules: {"loss_breaker": None}`` configure nothing.
    result = _run_decline({0}, rules={})
    assert LOSS_BREAKER_TRIPS_KEY not in result.stats


# ─── Daily breaker ───────────────────────────────────────────────────────────


def test_daily_breaker_trips_and_halts_entries_until_utc_rollover():
    # Four pre-trip entries (bars 0-3, 500 units each once filled) lose
    # 2000 qty * (96-100) = -8000 by the flat-96 stretch: equity 92000 is
    # 8 % under the 100000 day-start — over the 5 % daily limit. The latch
    # holds through bar 24 (first 2024-01-02 bar: the gate still sees the
    # old day's latch) and the UTC rollover re-bases day-start to the last
    # pre-boundary equity, so entries resume at bar 25.
    entry_bars = {0, 1, 2, 3} | set(range(10, 30))
    result = _run_decline(
        entry_bars,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # Entry signals on bars 10..24 are refused: 15 refused entries.
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 15
    # The four pre-trip positions plus ONE post-reset entry (bar 25 fills
    # at bar 26; later entries hit max_positions=5, not the breaker).
    assert len(result.trades) == 5
    post_reset = [
        t for t in result.trades if t.entry_time >= "2024-01-02"
    ]
    assert len(post_reset) == 1


def test_daily_breaker_refuses_every_entry_while_latched():
    # Three pre-trip entries build the losing position; every entry
    # signal inside the latch window is refused — none may trade.
    entry_bars = {0, 1, 2} | set(range(10, 25))
    result = _run_decline(
        entry_bars,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 15
    assert len(result.trades) == 3


def test_daily_breaker_never_trips_when_loss_stays_under_limit():
    result = _run_decline(
        {0, 10, 20},
        rules={"loss_breaker": {"daily_loss_fraction": 0.20}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0
    assert len(result.trades) == 3


# ─── Drawdown breaker ────────────────────────────────────────────────────────


def test_drawdown_breaker_latches_for_the_rest_of_the_run():
    # Same equity path, but only the drawdown leg trips (daily limit
    # loosened to 50 %). The drawdown latch has no UTC rollover and no
    # operator reset inside a run: EVERY post-trip entry — including all
    # of 2024-01-02 — is refused.
    entry_bars = {0, 1, 2, 3} | set(range(10, 30))
    result = _run_decline(
        entry_bars,
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.50,
                "max_drawdown_fraction": 0.05,
            }
        },
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # Bars 10..29 all refused — the latch survives the UTC rollover.
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 20
    assert len(result.trades) == 4
    assert all(t.entry_time < "2024-01-02" for t in result.trades)


def test_both_breakers_can_trip_on_one_observation():
    # 6-8 % under day-start AND under peak: live latches each kind
    # independently, so one observation can produce two trips.
    result = _run_decline(
        {0, 1, 2, 3, 10},
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "max_drawdown_fraction": 0.05,
            }
        },
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 2
    # The bar-10 entry lands inside the latch: refused, not traded.
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 1
    assert len(result.trades) == 4


# ─── Live parity details ─────────────────────────────────────────────────────


def test_exits_are_never_blocked_by_the_breaker():
    # A position opened before the trip still exits on its signal while
    # the breaker is latched — live PAUSED semantics block entries only.
    closes = [100.0] * 6 + [99.0, 98.0, 97.0] + [96.0] * 31

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        for i in (0, 1, 2, 3):
            out.loc[i, "entries"] = True
        out.loc[15, "exits"] = True
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes), strategy_fn)
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    assert len(result.trades) == 4
    # next_open fill: the bar-15 exit signal fills at the bar-16 open.
    assert all(t.exits[-1].reason == "signal" for t in result.trades)


def test_resting_pending_entry_still_fills_after_the_trip():
    # Live does not cancel orders already at the broker: a stop entry
    # resting when the breaker trips still fills — it is not a NEW entry.
    closes = [100.0] * 6 + [99.0, 98.0, 97.0] + [96.0] * 20 + [100.0] * 13
    highs = [c + 0.2 for c in closes]
    # Bar 26 spikes through the 105 buy stop.
    highs[26] = 107.0
    lows = [c - 0.2 for c in closes]

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        for i in (0, 1, 2):
            out.loc[i, "entries"] = True
        out.loc[3, "entries"] = True
        out.loc[3, "entry_order_type"] = "stop"
        out.loc[3, "entry_price"] = 105.0
        out["entry_order_type"] = out["entry_order_type"].astype(object)
        out["entry_price"] = pd.to_numeric(out["entry_price"], errors="coerce")
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes, highs=highs, lows=lows), strategy_fn)
    # The market entries lose and trip the daily breaker at the bar-9
    # close; the stop order was submitted at bar 3 — BEFORE the trip —
    # and fills on bar 26: live parity, already-working orders are not
    # cancelled.
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    stop_trades = [
        t
        for t in result.trades
        if (t.meta.get("entry_fill") or {}).get("order_type") == "stop"
    ]
    assert len(stop_trades) == 1


def test_unreadable_equity_fails_closed():
    # Equity at or below zero is not a usable breaker observation — live
    # refuses entries (state_unreadable); the run must refuse too.
    closes = [100.0] * 3 + [-300.0] * 10 + [100.0] * 5

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        out.loc[0, "entries"] = True
        out.loc[5, "entries"] = True
        out.loc[10, "entries"] = True
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes), strategy_fn)
    # Entries after the equity went unusable are refused; the count is
    # published like any other refusal. The breaker itself never trips —
    # an unusable equity is "cannot measure", not a breach.
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 2


def test_disabled_rule_observes_but_never_refuses():
    entry_bars = {0, 1, 2, 3} | set(range(10, 30))
    result = _run_decline(
        entry_bars,
        rules={"loss_breaker": {"enabled": False}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0


# ─── flatten_on_trip (prop-firm option) ─────────────────────────────────────


DECLINE_TO_90 = (
    [100.0] * 6
    + [99.0, 98.0, 97.0, 96.0, 95.0, 94.0, 93.0, 92.0, 91.0, 90.0]
    + [90.0] * 10
)


def test_flatten_on_trip_closes_positions_at_the_trip_bar_close():
    # One 500-unit position: equity reaches exactly 95000 (5 % daily) at
    # the bar-15 close of 90. flatten_on_trip closes it there — the exit
    # reason marks the flatten and no position rides into the halt.
    closes = DECLINE_TO_90

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        out.loc[0, "entries"] = True
        return out

    result = _engine(
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        }
    ).run(_frame(closes), strategy_fn)
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exits[-1].reason == "loss_breaker"
    # Flattened at the trip bar's close (90), not held to end_of_data.
    assert trade.exits[-1].price == pytest.approx(90.0)


def test_no_flatten_keeps_live_semantics_positions_stay_open():
    closes = DECLINE_TO_90

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        out.loc[0, "entries"] = True
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes), strategy_fn)
    assert len(result.trades) == 1
    assert result.trades[0].exits[-1].reason == "end_of_data"


# ─── Result meta / stats publication ─────────────────────────────────────────


def test_resolved_rule_and_stats_reach_result_meta():
    result = _run_decline(
        {0},
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.07,
                "max_drawdown_fraction": 0.25,
                "flatten_on_trip": True,
            }
        },
    )
    entry = result.meta.data["rules"]["loss_breaker"]["EURUSD"]
    assert entry["enabled"] is True
    assert entry["daily_loss_fraction"] == pytest.approx(0.07)
    assert entry["max_drawdown_fraction"] == pytest.approx(0.25)
    assert entry["flatten_on_trip"] is True
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0


def test_stats_published_even_when_rule_never_trips():
    result = _run_decline({0}, rules={"loss_breaker": {}})
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0


# ─── Engine that cannot apply rules ──────────────────────────────────────────


def test_frozen_engine_refuses_a_loss_breaker_rule_set():
    # ``build_backtest_config`` refuses a configured rule the engine does
    # not implement — a declared breaker must never be silently ignored.
    from runner.engines.lean_adapter import LeanAdapter
    from runner.run_request import EngineRunRequest, build_backtest_config

    request = EngineRunRequest(
        engine_name="lean",
        strategy_name="t",
        symbols=("EURUSD",),
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        rules={"loss_breaker": {}},
    )
    with pytest.raises(ValueError, match="does not apply backtest rules"):
        build_backtest_config(request, engine=LeanAdapter())
