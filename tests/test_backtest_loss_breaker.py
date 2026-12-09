"""``rules.loss_breaker`` — the live loss breaker as a backtest rule (#431).

Live parity is one rule set a backtest/optimization run can switch on:
``rules.loss_breaker`` mirrors ``live_runner/loss_breaker.py`` — equity is
mark-to-market (realized + unrealized), the daily breaker measures the drop
from the start-of-day equity (last equity observed before the UTC day
boundary) and re-bases/clears at the UTC rollover, the drawdown breaker
measures from the peak equity ever observed and never resets inside a run,
a breach refuses NEW entries only — exits are never blocked, and a NEW
latch cancels working pending entry orders (live's #562 semantics) while
positions stay open unless ``flatten_on_trip`` is set. No ``rules``
section reproduces today's results byte-identically.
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
    # holds through bar 23; the pre-entry observation on bar 24 (the first
    # 2024-01-02 bar) re-bases day-start to the last pre-boundary equity
    # and clears the daily latch BEFORE that bar's entry is decided, so
    # entries resume at bar 24 — live's rollover poll would clear the
    # latch before the same entry too.
    entry_bars = {0, 1, 2, 3} | set(range(10, 30))
    result = _run_decline(
        entry_bars,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # Entry signals on bars 10..23 are refused: 14 refused entries.
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 14
    # The four pre-trip positions plus ONE post-reset entry (bar 24 fills
    # at bar 25; later entries hit max_positions=5, not the breaker).
    assert len(result.trades) == 5
    post_reset = [
        t for t in result.trades if t.entry_time >= "2024-01-02"
    ]
    assert len(post_reset) == 1


def test_daily_breaker_refuses_every_entry_while_latched():
    # Three pre-trip entries build the losing position; every entry
    # signal inside the latch window is refused — none may trade. The
    # UTC rollover clears the daily latch on bar 24's pre-entry
    # observation, so bars 24+ are outside the window.
    entry_bars = {0, 1, 2} | set(range(10, 25))
    result = _run_decline(
        entry_bars,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 14
    assert len(result.trades) == 4


def test_entry_on_the_trip_bar_itself_is_refused():
    # The breaker observes the current bar's mark-to-market BEFORE entry
    # processing: an entry signal on the bar where equity first breaches
    # is refused, not just entries from the next bar. Live's gate reads
    # the freshest equity — the old previous-bar-close gate let one more
    # entry through than live would on exactly this bar.
    #
    # Bar 9's close (96) is the first bar under the 5 % daily limit
    # (equity 94000 vs 100000 day-start); its entry signal must refuse.
    result = _run_decline(
        {0, 1, 2, 9},
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 1
    # Only the three pre-trip entries traded.
    assert len(result.trades) == 3


def test_a_boolean_close_refuses_the_same_way_under_a_latched_breaker():
    # (#601) A boolean close prices an order at 1.0 and must raise. The gate
    # used to run first, so a LATCHED breaker swallowed the malformed bar
    # into "no order and no error" while the rule-free run raised — the two
    # configurations disagreed about a malformed signal. The malformed-close
    # parse now runs before the gate.
    from shared.loss_breaker import LossBreakerSeries

    engine = _engine(rules={"loss_breaker": {"daily_loss_fraction": 0.05}})
    # A latched breaker: without the reordering the gate would refuse this
    # entry silently.
    engine._loss_breaker_series = LossBreakerSeries(
        utc_day="2024-01-01",
        day_start_equity=10_000.0,
        peak_equity=10_000.0,
        last_equity=9_000.0,
        daily_breached=True,
    )
    engine.equity = 9_000.0
    row = pd.Series(
        {
            "timestamp": pd.Timestamp("2024-01-01T00:00:00Z"),
            "open": 100.0,
            "high": 100.2,
            "low": 99.8,
            "close": True,
            "volume": 1_000.0,
        },
        dtype=object,
    )
    assert engine._loss_breaker_refuses_entry(row) is True
    with pytest.raises(ValueError, match="close must be a price"):
        engine._create_order(row, 0, "LONG")
    # The refusal counter did not move: the malformed bar never reached the
    # gate, it is an error, not a breaker refusal.
    assert engine._loss_breaker_refused_entries == 0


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


def test_resting_pending_entry_is_cancelled_on_the_trip():
    # Live cancels the deployment's working pending entries when a breaker
    # trips (#562 ``_cancel_pending_entries_for_tripped_loss_breakers``)
    # and on PAUSED: a stop entry resting when the breaker trips must NOT
    # fill afterwards — it would open the exposure the trip froze. The
    # cancellation counts under ``pending_entry_orders.cancelled``; the
    # already-open positions stay (no flatten).
    closes = [100.0] * 6 + [99.0, 98.0, 97.0] + [96.0] * 20 + [100.0] * 13
    highs = [c + 0.2 for c in closes]
    # Bar 26 would spike through the 105 buy stop — if the order were
    # still resting it would fill there.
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
    # and is cancelled by the latch, so the bar-26 spike never fills it.
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    assert result.stats["pending_entry_orders"]["cancelled"] == 1
    assert not [
        t
        for t in result.trades
        if (t.meta.get("entry_fill") or {}).get("order_type") == "stop"
    ]
    # The three pre-trip positions are untouched: they exit at end of data.
    assert len(result.trades) == 3
    assert all(t.exits[-1].reason == "end_of_data" for t in result.trades)


def test_the_post_fill_observation_includes_realized_pnl():
    # ``_mark_to_market_equity`` is the equity-curve basis the gate reads
    # AFTER the bar's fills but BEFORE entry processing, so a loss
    # already BANKED must count: exits are never blocked, but the equity
    # the next entry is gated on has to carry the realized loss or the
    # gate clears an entry live refuses.
    # Here four positions gap through their stops on bar 6: the loss is
    # realized at bar 6's open, and bar 6's own entry must be refused on
    # the post-fill observation — the previous bar's close saw no loss.
    closes = [100.0] * 6 + [92.0] + [92.0] * 33

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        for i in (0, 1, 2, 3):
            out.loc[i, "entries"] = True
            out.loc[i, "stop_loss"] = 97.0
        out.loc[6, "entries"] = True
        out["stop_loss"] = pd.to_numeric(out["stop_loss"], errors="coerce")
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes), strategy_fn)
    # 4 x 8 x 333.33 = 10667 realized on bar 6: equity 89333 is ~10.7 %
    # under the day-start, so the daily breaker latches inside bar 6.
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # The bar-6 entry is refused on the post-fill observation; the four
    # stop-outs themselves are exits and are never blocked.
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 1
    assert len(result.trades) == 4
    assert all(t.exits[-1].reason == "stop_loss" for t in result.trades)


def test_a_market_entry_in_flight_when_the_latch_fires_still_opens():
    # Documented live-parity divergence, pinned: live's submit path acks a
    # MARKET order to the broker immediately and its trip handler only
    # cancels RESTING (limit/stop) entries (#562), so a market order in
    # flight when the latch fires still opens its position. The engine
    # fills market orders at the next bar's open — BEFORE that bar's
    # close is observed — so the bar-7 entry below is already a position
    # when bar 8's post-fill observation latches, and the latch does not
    # close it (only ``flatten_on_trip`` does). ``flatten_on_trip``
    # closes it at the trip bar's close like every other position.
    closes = list(_DECLINE)

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        for i in (0, 1, 2, 3):
            out.loc[i, "entries"] = True
        # Bar 8's post-fill observation is the first breach: the bar-7
        # market order fills at bar 8's open before it is observed.
        out.loc[7, "entries"] = True
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes), strategy_fn)
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # The in-flight market order is not a resting pending entry, so it is
    # neither cancelled nor counted as a refused entry.
    assert result.stats["pending_entry_orders"]["cancelled"] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0
    # It opens on the trip bar's open and exits at end of data with the
    # rest of the book.
    assert len(result.trades) == 5
    assert result.trades[-1].entry_time == "2024-01-01T08:00:00+00:00"
    assert all(t.exits[-1].reason == "end_of_data" for t in result.trades)


def test_a_pending_entry_that_triggers_on_the_trip_bar_fills():
    # Bar i's fills run BEFORE bar i's close is observed — live cannot
    # know the close when an order fills, so a resting order that
    # triggers on the trip bar FILLS; the latch is only seen afterwards
    # and cancels what is still resting (pinned by
    # ``test_resting_pending_entry_is_cancelled_on_the_trip`` — two
    # resting entries on opposite sides cannot coexist, since a new
    # opposite-direction signal retires the resting one). (The pre-fill
    # observation this replaces was look-ahead: the trip bar's close
    # vetoed a fill that happened earlier in the same bar.)
    closes = [100.0] * 6 + [99.0, 98.0, 93.0] + [93.0] * 31

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        for i in (0, 1):
            out.loc[i, "entries"] = True
        out.loc[4, "entries"] = True
        out.loc[4, "direction"] = "SHORT"
        out.loc[4, "entry_order_type"] = "stop"
        out.loc[4, "entry_price"] = 96.9
        out["entry_order_type"] = out["entry_order_type"].astype(object)
        out["entry_price"] = pd.to_numeric(out["entry_price"], errors="coerce")
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes), strategy_fn)
    # The two market entries are ~7 % down at bar 8's close (93), so the
    # latch trips on bar 8's post-fill observation — AFTER the sell-stop
    # already filled on the bar's low (92.8 <= 96.9).
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    assert result.stats["pending_entry_orders"]["filled"] == 1
    assert result.stats["pending_entry_orders"]["cancelled"] == 0
    stop_trades = [
        t
        for t in result.trades
        if (t.meta.get("entry_fill") or {}).get("order_type") == "stop"
    ]
    assert len(stop_trades) == 1
    assert stop_trades[0].direction == "SHORT"
    # Two market entries plus the filled sell-stop; the latch does not
    # close it (no flatten).
    assert len(result.trades) == 3
    assert all(t.exits[-1].reason == "end_of_data" for t in result.trades)


def test_a_market_order_from_the_previous_bar_fills_on_the_trip_bar():
    # ``flatten_on_trip`` drops only orders still UNFILLED when the latch
    # is observed: a MARKET entry created on bar i-1 fills at bar i's
    # open before bar i's close is observed, so on the trip bar it is
    # already a position and the flatten closes it at the close — the
    # same thing live does, where the acked order is a position by the
    # time the breaker trips. (Pre-fill observation dropped it as an
    # unfilled order instead — the same look-ahead as the resting-order
    # case.)
    closes = list(_DECLINE)

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        for i in (0, 1, 2, 3):
            out.loc[i, "entries"] = True
        # Bar 8's post-fill observation is the first breach; the bar-7
        # market order fills at bar 8's open before it is observed.
        out.loc[7, "entries"] = True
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
    assert len(result.trades) == 5
    assert all(t.exits[-1].reason == "loss_breaker" for t in result.trades)
    # The in-flight market order filled at the trip bar's open (97) and
    # was flattened at the same bar's close — a real trade, not a drop.
    in_flight = [
        t for t in result.trades if t.entry_time == "2024-01-01T08:00:00+00:00"
    ]
    assert len(in_flight) == 1
    assert in_flight[0].entry_price == pytest.approx(97.0)
    assert in_flight[0].exits[-1].price == pytest.approx(97.0)


def test_the_observation_runs_after_the_fill_bar_stop_check():
    # Placement pin for ``_observe_loss_breaker_mark``: it must run AFTER
    # this bar's fills AND the fill-bar ``_check_stops`` re-check. A
    # position that filled this bar and stopped out inside it is CLOSED
    # by the time the close mark is observed — observing while it is
    # still open would mark it at the close, far beyond its stop, latch
    # the breaker on a loss that was never realized, refuse this bar's
    # entry signal and move ``peak_equity``. ``_check_stops`` never
    # consults the breaker, so the pin is on WHICH equity the
    # observation sees, not on stop behaviour.
    #
    # Bar 2's entry fills at bar 3's open (100) with ``stop_loss=99``;
    # bar 3 trades down to 89.8 and the fill-bar stop check books the
    # exit at 99 — a ~1 % realized loss on the ~1000-unit position, far
    # under the 5 % daily limit. Observed after the stop check the mark
    # is ~99000 (no trip); observed before it the still-open position
    # marks at the 90 close (~10 % loss, trip + refused entry).
    closes = [100.0, 100.0, 100.0, 90.0] + [90.0] * 10
    opens = list(closes)
    opens[3] = 100.0
    highs = [max(o, c) + 0.2 for o, c in zip(opens, closes, strict=True)]
    lows = [min(o, c) - 0.2 for o, c in zip(opens, closes, strict=True)]
    frame = _frame(closes, highs=highs, lows=lows)
    frame["open"] = opens

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        out.loc[2, "entries"] = True
        out.loc[2, "stop_loss"] = 99.0
        out.loc[3, "entries"] = True
        out["stop_loss"] = pd.to_numeric(out["stop_loss"], errors="coerce")
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(frame, strategy_fn)
    # The fill-bar stop check closed the position at 99 BEFORE the close
    # mark was observed: the realized ~1 % loss never trips the breaker.
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0
    stopped = [
        t for t in result.trades if t.exits[-1].reason == "stop_loss"
    ]
    assert len(stopped) == 1
    assert stopped[0].entry_price == pytest.approx(100.0)
    assert stopped[0].exits[-1].price == pytest.approx(99.0)
    # Bar 3's own entry signal is decided AFTER the observation and is
    # NOT refused: its market order fills at bar 4's open.
    assert len(result.trades) == 2
    assert result.trades[1].entry_time == "2024-01-01T04:00:00+00:00"
    assert result.trades[1].exits[-1].reason == "end_of_data"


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


def test_published_limits_equal_the_configured_rule():
    # The resolver reads the rule's fields directly, so the limits meta
    # reports must equal what the config asked for — a resolver that
    # silently fell back to live's defaults (a renamed field, a
    # duck-typed rule) would gate entries at thresholds the operator
    # never set, and meta is the only place that shows up.
    configured = {
        "enabled": True,
        "daily_loss_fraction": 0.03,
        "max_drawdown_fraction": 0.11,
        "flatten_on_trip": False,
    }
    result = _run_decline({0}, rules={"loss_breaker": configured})
    entry = result.meta.data["rules"]["loss_breaker"]["EURUSD"]
    assert entry == configured


def test_stats_published_even_when_rule_never_trips():
    result = _run_decline({0}, rules={"loss_breaker": {}})
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0


def test_configured_rule_set_is_published_verbatim_for_round_trip():
    # ``meta.data["rules_config"]`` carries the CONFIGURED rule set so a
    # consumer (the optimizer's trial runtime) can rebuild it through
    # ``BacktestRuleSet`` — the resolved ``rules`` grids carry provenance
    # keys the models forbid. Published only when a rule is configured.
    result = _run_decline(
        {0},
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.07,
                "flatten_on_trip": True,
            }
        },
    )
    assert result.meta.data["rules_config"] == {
        "loss_breaker": {
            "enabled": True,
            "daily_loss_fraction": pytest.approx(0.07),
            "max_drawdown_fraction": pytest.approx(0.20),
            "flatten_on_trip": True,
        }
    }
    # A rule-free run — and an empty ``rules`` section — publish nothing.
    assert "rules_config" not in _run_decline({0}).meta.data
    assert "rules_config" not in _run_decline({0}, rules={}).meta.data


def test_drawdown_then_daily_latches_count_one_trip_each():
    # ``loss_breaker_trips`` counts NEW latches, not breached kinds: once
    # the drawdown latch is set, every later observation still reports
    # the drawdown kind as breached, so a later daily latch must add
    # exactly one — counting ``breached`` instead of ``newly_latched``
    # would count the held drawdown latch a second time.
    day = 24
    closes = [100.0] * day
    # A ~1.4/day bleed for 29 days: each day's loss stays far under the
    # 5 % daily limit while the cumulative drop passes 20 % drawdown
    # (one 500-unit LONG from bar 0: equity ≈ 500·close + 50000).
    for d in range(1, 30):
        closes += [100.0 - 1.4 * d] * day
    # The last day gaps down ~15: a >5 % daily loss landing on top of
    # the already-latched drawdown.
    for k in range(day):
        closes.append(59.4 - 15.0 * (k + 1) / day)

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
                "max_drawdown_fraction": 0.20,
            }
        }
    ).run(_frame(closes), strategy_fn)
    # Drawdown latches mid-bleed (day 29), daily latches on the final
    # day's breach — two NEW latches total, not three.
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 2


def test_validate_config_accepts_a_ruled_multi_symbol_run():
    # #603: ``rules.loss_breaker`` on a multi-symbol run is no longer a
    # config error — ``NativeAdapter`` evaluates the ACCOUNT scope on the
    # shared-equity replay (each engine keeps its per-symbol scope too,
    # like live gating account then deployment). ``validate_config`` must
    # not report the old single-symbol refusal; the account-level
    # behaviour itself is pinned in
    # ``tests/test_backtest_account_loss_breaker.py``.
    from runner.engines.native_adapter import NativeAdapter
    from tests.builders import make_backtest_config

    config = make_backtest_config(
        strategy_name="two_symbol_decline",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    assert NativeAdapter().validate_config(config) == []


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


def test_an_engine_that_claims_rules_but_forgets_one_is_refused():
    # The coarse ``supports_rules`` flag is not enough: an engine that claims
    # rules and lists only part of the rule set would apply nothing for the
    # rule it forgot, silently. The per-rule gate refuses it — pinned here
    # with an engine that passes the coarse flag and declares nothing, so
    # the two gates cannot collapse into one again.
    from runner.engines.base import EngineAdapter
    from runner.run_request import EngineRunRequest, build_backtest_config

    class _HalfDeclaredAdapter(EngineAdapter):
        @property
        def name(self) -> str:
            return "half_declared"

        # Must never run: the gate below refuses the config first.
        def run(self, config, strategy_path, progress_callback=None):
            raise AssertionError("a half-declared engine must never run")

        supports_rules = True
        supported_rule_names = frozenset()

    request = EngineRunRequest(
        engine_name="half_declared",
        strategy_name="t",
        symbols=("EURUSD",),
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-02",
        rules={"loss_breaker": {}},
    )
    # The adapter is built outside the assertion block: only the config
    # build may raise here, so a failure constructing the stub cannot pass
    # as the gate.
    engine = _HalfDeclaredAdapter()
    with pytest.raises(ValueError, match="does not implement backtest rule"):
        build_backtest_config(request, engine=engine)


# ─── Hardening: equity recovery, flatten's cancelled orders, aggregation ────


def test_unusable_equity_clears_on_the_next_usable_bar():
    # Live's entry gate fails closed on an unusable equity read and clears
    # on the next usable poll; the backtest must not latch the failure
    # forever (a permanently refused run would be a silent stop).
    closes = [100.0] * 3 + [-300.0] * 2 + [100.0] * 6

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        for i in (0, 4, 6):
            out.loc[i, "entries"] = True
        return out

    result = _engine(
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    ).run(_frame(closes), strategy_fn)
    # Bar 0 trades; bar 4 is refused (the bar-3/4 equity is unusable);
    # bar 6 trades again once a usable bar has been observed.
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 1
    assert len(result.trades) == 2


def test_an_unusable_baseline_never_latches_and_the_gate_fails_closed():
    # A baseline that can no longer measure a loss (``day_start_equity`` or
    # ``peak_equity`` <= 0 — a corrupt or legacy row) must neither latch a
    # breach nor divide by zero on it, and the entry gate must read it as
    # "all clear is impossible": it refuses. ``run`` cannot build such a
    # series (``_observe_loss_breaker`` skips non-positive equity, so every
    # real baseline is positive), so the guards are pinned directly — the
    # same unreadable-state contract live enforces by raising.
    from shared.loss_breaker import LossBreakerSeries

    engine = _engine(rules={"loss_breaker": {"daily_loss_fraction": 0.05}})
    row = _frame([100.0] * 4).iloc[0]
    engine._loss_breaker_series = LossBreakerSeries(
        utc_day="2024-01-01",
        day_start_equity=0.0,
        peak_equity=0.0,
        last_equity=100.0,
    )
    engine._observe_loss_breaker(row, 0, curve_point_appended=False)
    assert engine._loss_breaker_series.daily_breached is False
    assert engine._loss_breaker_series.drawdown_breached is False
    assert engine._loss_breaker_trips == 0
    assert engine._loss_breaker_refuses_entry(row) is True


def test_a_post_fill_flatten_before_the_first_curve_point_logs_info(caplog):
    # The first traded bar's post-fill flatten has no curve point to refresh
    # yet (``_update_equity`` appends the post-flatten point below), so the
    # empty-curve branch is the NORMAL case there and must not log ERROR: a
    # real missed re-mark has to be distinguishable from the benign one.
    import logging

    from shared.loss_breaker import LossBreakerSeries

    engine = _engine(
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        }
    )
    row = _frame([100.0] * 4).iloc[0]
    engine._loss_breaker_series = LossBreakerSeries(
        utc_day="2024-01-01",
        day_start_equity=10_000.0,
        peak_equity=10_000.0,
        last_equity=100.0,
    )
    with caplog.at_level(logging.INFO, logger="runner.engine_pkg.trading_engine"):
        engine._refresh_loss_breaker_curve_point(row, curve_point_appended=False)
    assert "precedes its equity point" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_flatten_drops_resting_entry_orders():
    # A flatten that left a working stop entry would re-open the exposure
    # the prop-firm rule just removed: every pending entry order is dropped
    # and counted, and the order never fills later in the run.
    closes = DECLINE_TO_90
    highs = [c + 0.2 for c in closes]
    lows = [c - 0.2 for c in closes]

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        # Three market entries build the losing position that trips the
        # breaker; the stop entry below rests long before the trip bar.
        for i in (0, 1, 2):
            out.loc[i, "entries"] = True
        out.loc[3, "entries"] = True
        out.loc[3, "entry_order_type"] = "stop"
        out.loc[3, "entry_price"] = 105.0
        out["entry_order_type"] = out["entry_order_type"].astype(object)
        out["entry_price"] = pd.to_numeric(out["entry_price"], errors="coerce")
        return out

    result = _engine(
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        }
    ).run(_frame(closes, highs=highs, lows=lows), strategy_fn)
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # Every open position closed at the trip bar's close by the flatten.
    assert len(result.trades) == 3
    assert all(t.exits[-1].reason == "loss_breaker" for t in result.trades)
    # The resting stop was dropped, not filled: it cannot open a position
    # after the flatten.
    assert result.stats["pending_entry_orders"]["cancelled"] == 1
    assert not [
        t
        for t in result.trades
        if (t.meta.get("entry_fill") or {}).get("order_type") == "stop"
    ]


def test_flatten_books_its_exit_costs_into_the_trip_bar_equity_point():
    # ``flatten_on_trip`` closes positions inside the post-fill
    # observation, which runs BEFORE ``_update_equity`` appends that
    # bar's curve point — so the flatten's exit costs (here a 5.00 flat
    # fee per exit) must land in the point ``_update_equity`` appends,
    # and on the LAST bar in the terminal equity and every
    # curve-derived stat in ``stats.json``, silently if missed. The
    # point must report the post-flatten equity so the curve and the
    # trades' net P&L agree.
    closes = [100.0] * 39 + [98.0]
    highs = [c + 0.2 for c in closes]
    lows = [c - 0.2 for c in closes]
    # Bar 39's spike fills the resting buy stop at 120 BEFORE the
    # post-fill observation, so the loss the daily breaker measures
    # already includes the just-filled position: the latch fires on
    # that observation and the flatten closes both positions.
    highs[39] = 130.0

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        out.loc[0, "entries"] = True
        out.loc[3, "entries"] = True
        out.loc[3, "entry_order_type"] = "stop"
        out.loc[3, "entry_price"] = 120.0
        out["entry_order_type"] = out["entry_order_type"].astype(object)
        out["entry_price"] = pd.to_numeric(out["entry_price"], errors="coerce")
        return out

    result = _engine(
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        },
        parameters={"fees": "zero", "fee_flat_per_trade": 5.0, "slippage": "none"},
    ).run(_frame(closes, highs=highs, lows=lows), strategy_fn)
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    assert len(result.trades) == 2
    assert all(t.exits[-1].reason == "loss_breaker" for t in result.trades)
    # The curve's terminal point is the post-flatten equity: the initial
    # capital plus the closed trades' net P&L, exit fees included.
    assert result.equity_curve[-1].equity == pytest.approx(
        100_000.0 + sum(t.net_pnl for t in result.trades), abs=0.01
    )


def test_flatten_on_the_post_fill_observation_leaves_the_curve_correct():
    # The other half of the curve contract: when the latch fires on the
    # bar's post-fill, pre-entry observation (the four market entries
    # below breach at bar 39's close, and nothing fills on bar 39), the
    # flatten runs before ``_update_equity`` appends the point, the
    # refresh no-ops (its last point is bar 38's) and the appended point
    # is the post-flatten equity all the same — so the curve agrees with
    # the trades' net P&L.
    closes = [100.0] * 39 + [80.0]

    result = _engine(
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        },
        parameters={
            "fees": "zero",
            "fee_flat_per_trade": 5.0,
            "slippage": "none",
        },
    ).run(_frame(closes), _strategy({0, 1, 2, 3}))
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 2
    assert len(result.trades) == 4
    assert all(t.exits[-1].reason == "loss_breaker" for t in result.trades)
    assert result.equity_curve[-1].equity == pytest.approx(
        100_000.0 + sum(t.net_pnl for t in result.trades), abs=0.01
    )


def test_an_end_of_bar_latch_drops_the_same_bars_market_order():
    # ``_flatten_for_loss_breaker``'s ``pending_orders.clear()`` has work
    # to do ONLY on an end-of-bar latch: the post-fill observation runs
    # after this bar's fills, so by then last bar's MARKET orders have
    # filled and the latch's own cancel has dropped the resting entries.
    # The remaining case is a MARKET order created on the latch bar
    # itself — an entry signal and an exit signal on the same bar, where
    # the exit's fees (booked at ``_update_equity``, AFTER the post-fill
    # observation already passed) push equity over the limit. Without the
    # clear the order survives and fills at the next bar's open —
    # re-opening the exposure the flatten just removed.
    #
    # Bar 0's entry fills at bar 1's open (100) and bar 5 carries both
    # signals: the entry creates a MARKET order, the ``"close"`` signal
    # exit books the position's round-trip fee (6000 flat — 6 % of the
    # 100000 day-start) at bar 5's close. The post-fill observation on
    # bar 5 saw equity 100000 (no breach); the end-of-bar one sees 94000
    # and latches.
    closes = [100.0] * 10

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        out.loc[0, "entries"] = True
        out.loc[5, "entries"] = True
        out.loc[5, "exits"] = True
        return out

    result = _engine(
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        },
        parameters={
            "fees": "zero",
            "fee_flat_per_trade": 6000.0,
            "slippage": "none",
        },
        # ``"close"`` fills the signal exit on bar 5 itself so its fees
        # land inside bar 5's end-of-bar observation (the default
        # ``"next_open"`` would book them on bar 6, after the latch).
        signal_exit_fill="close",
    ).run(_frame(closes), strategy_fn)
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # Only the bar-0 position traded: it exited on bar 5's signal. The
    # bar-5 MARKET entry was dropped unfilled — it must NOT open a
    # position at bar 6's open.
    assert len(result.trades) == 1
    assert result.trades[0].entry_time == "2024-01-01T01:00:00+00:00"
    assert result.trades[0].exits[-1].reason == "signal"
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0


_SINGLE_SYMBOL_ENTRY_STRATEGY = '''
import pandas as pd

def generate_signals(df, params):
    out = pd.DataFrame(index=df.index)
    out["entries"] = False
    out["exits"] = False
    out["direction"] = "LONG"
    for i in (0, 1, 2, 3, 20):
        out.loc[i, "entries"] = True
    return out
'''


def test_the_engine_itself_refuses_a_ruled_multi_symbol_config():
    # The four outer seams are not the whole story: ``TradeEngine`` is also
    # constructed directly (``internal_strategy_runner``, the equivalence
    # script), so the resolver carries the same refusal. Without it the next
    # edit forwarding ``rules`` into one of those callers would give each
    # symbol its own breaker against the FULL capital with no seam left to
    # refuse it.
    from tests.builders import make_backtest_config

    base = dict(
        strategy_name="two_symbol_decline",
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"slippage": "none"},
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    with pytest.raises(ValueError, match=r"loss_breaker.*single-symbol"):
        TradeEngine(make_backtest_config(symbols=["AAA", "BBB"], **base), symbol="AAA")
    # Scoped to the CONFIGURED rule and to multi-symbol configs: neither a
    # rule-free multi-symbol run nor a single-symbol ruled one raises here.
    TradeEngine(
        make_backtest_config(symbols=["AAA", "BBB"], **{**base, "rules": None}),
        symbol="AAA",
    )
    TradeEngine(make_backtest_config(symbols=["AAA"], **base), symbol="AAA")


def test_multi_symbol_loss_breaker_rule_runs_the_account_scope(tmp_path):
    # #603: the ruled multi-symbol run is no longer refused — the adapter
    # evaluates the ACCOUNT scope on the shared-equity replay (covered
    # end-to-end in ``tests/test_backtest_account_loss_breaker.py``). What
    # this pins is the seam itself: ``run()`` gets PAST config validation
    # and fails only on the missing data fixture, never on the old
    # single-symbol refusal.
    from runner.engines.contract import LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE
    from runner.engines.native_adapter import NativeAdapter
    from tests.builders import make_backtest_config

    strategy_path = tmp_path / "strategy.py"
    strategy_path.write_text(
        "import pandas as pd\n\n"
        "def generate_signals(df, params):\n"
        "    out = pd.DataFrame(index=df.index)\n"
        "    out['entries'] = False\n"
        "    out['exits'] = False\n"
        "    out['direction'] = 'LONG'\n"
        "    return out\n"
    )
    config = make_backtest_config(
        strategy_name="two_symbol_decline",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
        data_dir=str(tmp_path),
    )
    adapter = NativeAdapter()
    with pytest.raises(Exception) as run_error:
        adapter.run(config, str(strategy_path))
    assert LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE not in str(run_error.value)


def test_multi_symbol_run_with_a_disabled_loss_breaker_also_runs(tmp_path):
    # ``enabled: false`` observes without gating — the account scope is
    # still built and published (see the disabled-scope test in
    # ``tests/test_backtest_account_loss_breaker.py``), so the run is
    # accepted exactly like the armed one.
    from runner.engines.contract import LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE
    from runner.engines.native_adapter import NativeAdapter
    from tests.builders import make_backtest_config

    strategy_path = tmp_path / "strategy.py"
    strategy_path.write_text(
        "import pandas as pd\n\n"
        "def generate_signals(df, params):\n"
        "    out = pd.DataFrame(index=df.index)\n"
        "    out['entries'] = False\n"
        "    out['exits'] = False\n"
        "    out['direction'] = 'LONG'\n"
        "    return out\n"
    )
    config = make_backtest_config(
        strategy_name="two_symbol_decline",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        rules={"loss_breaker": {"enabled": False}},
        data_dir=str(tmp_path),
    )
    adapter = NativeAdapter()
    with pytest.raises(Exception) as run_error:
        adapter.run(config, str(strategy_path))
    assert LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE not in str(run_error.value)


def test_multi_symbol_run_without_loss_breaker_still_runs(tmp_path):
    # The refusal is scoped to ``rules.loss_breaker``: a multi-symbol run
    # with no rules (or only ``broker_volume``) keeps working — the
    # per-symbol engines are correct there because no account-level limit
    # is being approximated.
    from runner.engines.native_adapter import NativeAdapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    frame = _frame(DECLINE_TO_90)
    for symbol in ("AAA", "BBB"):
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h", frame, asset_class="forex"
        )
    strategy_path = tmp_path / "two_symbol_flat.py"
    strategy_path.write_text(
        "import pandas as pd\n\n"
        "def generate_signals(df, params):\n"
        "    out = pd.DataFrame(index=df.index)\n"
        "    out['entries'] = False\n"
        "    out['exits'] = False\n"
        "    out['direction'] = 'LONG'\n"
        "    out.loc[0, 'entries'] = True\n"
        "    return out\n"
    )
    config = make_backtest_config(
        strategy_name="two_symbol_flat",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        max_leverage=10.0,
        parameters={"fees": "zero", "slippage": "none"},
        data_dir=str(tmp_path),
    )
    result = NativeAdapter().run(config, str(strategy_path))
    assert len(result.trades) == 2


def test_adapter_publishes_the_configured_rule_set_verbatim(tmp_path):
    # ``meta.data["rules_config"]`` on the ADAPTER result is what the
    # optimizer's base artifact carries — the per-symbol ``rules`` grids
    # hold resolved provenance keys that cannot round-trip through
    # ``BacktestRuleSet``, so the configured set must be published
    # separately, verbatim, only when a rule is configured.
    from runner.engines.native_adapter import NativeAdapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    frame = _frame(DECLINE_TO_90)
    ohlcv_store.write_frame(
        tmp_path, "test_source", "AAA", "1h", frame, asset_class="forex"
    )
    strategy_path = tmp_path / "one_symbol_entry.py"
    strategy_path.write_text(_SINGLE_SYMBOL_ENTRY_STRATEGY)
    config = make_backtest_config(
        strategy_name="one_symbol_entry",
        symbols=["AAA"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        max_leverage=10.0,
        parameters={"fees": "zero", "slippage": "none"},
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        },
        data_dir=str(tmp_path),
    )
    result = NativeAdapter().run(config, str(strategy_path))
    assert result.meta.data["rules_config"] == {
        "loss_breaker": {
            "enabled": True,
            "daily_loss_fraction": pytest.approx(0.05),
            "max_drawdown_fraction": pytest.approx(0.20),
            "flatten_on_trip": True,
        }
    }
    # The resolved per-symbol grid is still published alongside it.
    assert "loss_breaker" in result.meta.data["rules"]
    # An empty ``rules`` section is not a configured rule either: the key
    # stays absent, so no artifact grows a ``"rules_config": {}`` block.
    empty = make_backtest_config(
        strategy_name="one_symbol_entry",
        symbols=["AAA"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        max_leverage=10.0,
        parameters={"fees": "zero", "slippage": "none"},
        rules={},
        data_dir=str(tmp_path),
    )
    assert "rules_config" not in NativeAdapter().run(
        empty, str(strategy_path)
    ).meta.data


def test_adapter_refuses_a_ruled_run_whose_engine_did_not_publish_counters(
    tmp_path, monkeypatch
):
    # A run whose engines silently skipped the breaker must not be reported
    # as rule-clean: the adapter refuses to publish a zeroed counter.
    from types import SimpleNamespace

    import runner.engines.native_adapter as native_adapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    frame_stamps = pd.date_range("2024-01-01", periods=40, freq="h", tz="UTC")
    frame = pd.DataFrame(
        {
            "timestamp": frame_stamps,
            "open": [100.0] * 40,
            "high": [100.2] * 40,
            "low": [99.8] * 40,
            "close": [100.0] * 40,
            "volume": [1000.0] * 40,
        }
    )
    ohlcv_store.write_frame(
        tmp_path, "test_source", "AAA", "1h", frame, asset_class="forex"
    )
    strategy_path = tmp_path / "one_symbol_entry.py"
    strategy_path.write_text(_SINGLE_SYMBOL_ENTRY_STRATEGY)

    class _StubEngine:
        def __init__(self, *args, **kwargs):
            self.slippage_model = SimpleNamespace(describe=lambda: {})

        def run(self, data, strategy_fn):
            # ``meta`` publishes the rule, ``stats`` does not: the adapter's
            # ruled-run guard must catch the missing counters.
            return SimpleNamespace(
                stats={"total_trades": 0},
                meta=SimpleNamespace(
                    data={
                        "rules": {
                            "loss_breaker": {
                                "AAA": {
                                    "enabled": True,
                                    "daily_loss_fraction": 0.05,
                                    "max_drawdown_fraction": 0.20,
                                    "flatten_on_trip": False,
                                }
                            }
                        }
                    }
                ),
                trades=[],
                drawings=[],
            )

    monkeypatch.setattr(native_adapter, "TradeEngine", _StubEngine)
    config = make_backtest_config(
        strategy_name="one_symbol_entry",
        symbols=["AAA"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
        rules={"loss_breaker": {"daily_loss_fraction": 0.20}},
        data_dir=str(tmp_path),
    )
    # Built outside the assertion block: only the run itself may raise here,
    # so a failure in the adapter's construction cannot pass as the guard.
    adapter = native_adapter.NativeAdapter()
    with pytest.raises(RuntimeError, match="loss_breaker"):
        adapter.run(config, str(strategy_path))


def test_adapter_refuses_a_ruled_run_that_publishes_only_some_counters(
    tmp_path, monkeypatch
):
    # HALF the counter set is as unusable as none of it: a run that reports
    # ``loss_breaker_trips`` but never ``loss_breaker_refused_entries``
    # reads as a breaker that never refused an entry, so the guard keys off
    # the whole declared table, not off "did anything arrive".
    from types import SimpleNamespace

    import runner.engines.native_adapter as native_adapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    frame_stamps = pd.date_range("2024-01-01", periods=40, freq="h", tz="UTC")
    frame = pd.DataFrame(
        {
            "timestamp": frame_stamps,
            "open": [100.0] * 40,
            "high": [100.2] * 40,
            "low": [99.8] * 40,
            "close": [100.0] * 40,
            "volume": [1000.0] * 40,
        }
    )
    ohlcv_store.write_frame(
        tmp_path, "test_source", "AAA", "1h", frame, asset_class="forex"
    )
    strategy_path = tmp_path / "one_symbol_entry.py"
    strategy_path.write_text(_SINGLE_SYMBOL_ENTRY_STRATEGY)

    class _HalfPublishingEngine:
        def __init__(self, *args, **kwargs):
            self.slippage_model = SimpleNamespace(describe=lambda: {})

        def run(self, data, strategy_fn):
            return SimpleNamespace(
                stats={"total_trades": 0, "loss_breaker_trips": 3},
                meta=SimpleNamespace(
                    data={
                        "rules": {
                            "loss_breaker": {
                                "AAA": {
                                    "enabled": True,
                                    "daily_loss_fraction": 0.05,
                                    "max_drawdown_fraction": 0.20,
                                    "flatten_on_trip": False,
                                }
                            }
                        }
                    }
                ),
                trades=[],
                drawings=[],
            )

    monkeypatch.setattr(native_adapter, "TradeEngine", _HalfPublishingEngine)
    config = make_backtest_config(
        strategy_name="one_symbol_entry",
        symbols=["AAA"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-03",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
        rules={"loss_breaker": {"daily_loss_fraction": 0.20}},
        data_dir=str(tmp_path),
    )
    # Built outside the assertion block: only the run itself may raise here,
    # so a failure in the adapter's construction cannot pass as the guard.
    adapter = native_adapter.NativeAdapter()
    with pytest.raises(RuntimeError, match="loss_breaker"):
        adapter.run(config, str(strategy_path))


def test_flatten_refreshes_curve_point_on_end_of_bar_latch():
    # Mutation #13: removed _refresh_loss_breaker_curve_point after
    # per-symbol flatten. On an end-of-bar latch, the curve point is
    # already appended pre-flatten; without the refresh it keeps the
    # pre-flatten equity. The existing tests only check terminal equity
    # (appended by _update_equity post-observation).
    # Trigger a latch on the end-of-bar observation (via fees on a close
    # exit), verify the curve point for that bar equals post-flatten equity.
    closes = [100.0] * 10

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = "LONG"
        out.loc[0, "entries"] = True
        out.loc[5, "entries"] = True
        out.loc[5, "exits"] = True
        return out

    result = _engine(
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.05,
                "flatten_on_trip": True,
            }
        },
        parameters={
            "fees": "zero",
            "fee_flat_per_trade": 6000.0,
            "slippage": "none",
        },
        # "close" fills the signal exit on bar 5 itself so its fees
        # land inside bar 5's end-of-bar observation (the default
        # "next_open" would book them on bar 6, after the latch).
        signal_exit_fill="close",
    ).run(_frame(closes), strategy_fn)
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 1
    # Only the bar-0 position traded: it exited on bar 5's signal. The
    # bar-5 MARKET entry was dropped unfilled — it must NOT open a
    # position at bar 6's open.
    assert len(result.trades) == 1
    assert result.trades[0].entry_time == "2024-01-01T01:00:00+00:00"
    assert result.trades[0].exits[-1].reason == "signal"
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0
    # The curve point for bar 5 must equal the post-flatten equity
    bar5_time = pd.Timestamp("2024-01-01T06:00:00+00:00")
    bar5_point = next(p for p in result.equity_curve if pd.Timestamp(p.time) == bar5_time)
    expected_equity = 100_000.0 + result.trades[0].net_pnl
    assert bar5_point.equity == pytest.approx(expected_equity, abs=0.01)


@pytest.mark.parametrize(
    "field, bad_value, expected_msg",
    [
        (
            "daily_loss_fraction",
            1.5,
            r"daily_loss_fraction.*must be in \(0, 1\]",
        ),
        ("enabled", "yes", "enabled must be boolean"),
    ],
)
def test_resolve_loss_breaker_rule_strict_parsers_reject_invalid(field, bad_value, expected_msg):
    # Mutations #24/#25: removed strict_fraction/strict_bool for
    # daily_loss_fraction/enabled. The resolver re-parses through
    # shared.loss_breaker's strict parsers as defense-in-depth against
    # configs that bypass pydantic validation. Pydantic already bounds
    # the fields, so a valid config never exercises the strict parsers.
    # Test with a LossBreakerRule constructed bypassing pydantic (via
    # model_construct) carrying an invalid value.
    from runner.engines.rules import LossBreakerRule, resolve_loss_breaker_rule

    kwargs = {
        "enabled": True,
        "daily_loss_fraction": 0.05,
        "max_drawdown_fraction": 0.20,
        "flatten_on_trip": False,
    }
    kwargs[field] = bad_value
    rule = LossBreakerRule.model_construct(**kwargs)
    with pytest.raises(ValueError, match=expected_msg):
        resolve_loss_breaker_rule(rule)


def test_resolve_loss_breaker_rule_refuses_an_unwired_rule_field(monkeypatch):
    # Pre-mortem on #634: one resolver feeds every scope (single-symbol
    # engine, account schedule). A knob added to ``LossBreakerRule`` but not
    # applied here would be silently ignored on every scope — it must fail
    # loudly instead. Today's model is fully consumed.
    from runner.engines import rules as rules_module
    from runner.engines.rules import LossBreakerRule, resolve_loss_breaker_rule

    rule = LossBreakerRule(daily_loss_fraction=0.05)
    resolve_loss_breaker_rule(rule)
    monkeypatch.setattr(
        rules_module,
        "_LOSS_BREAKER_RESOLVED_FIELDS",
        rules_module._LOSS_BREAKER_RESOLVED_FIELDS - {"flatten_on_trip"},
    )
    with pytest.raises(ValueError, match="flatten_on_trip"):
        resolve_loss_breaker_rule(rule)
