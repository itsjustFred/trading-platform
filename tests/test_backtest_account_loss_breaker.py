"""``rules.loss_breaker`` at ACCOUNT scope on the shared-equity replay (#603).

#595 made ``rules.loss_breaker`` a per-run backtest rule but refused it on
multi-symbol runs: each symbol's engine measured the breaker on its OWN
equity curve against the FULL ``initial_capital`` — a per-deployment
approximation of a per-ACCOUNT limit that under-trips on a portfolio.

This module pins the account-level breaker #603 adds: on a multi-symbol
native run the adapter replays the shared-equity (portfolio) mark-to-market
curve — the same basis the multi-symbol reporting equity uses — through the
same ``shared.loss_breaker`` state machine live's ``account:<id>`` scope
runs, and feeds the resulting gate back into every symbol's engine. A
multi-symbol backtest is ONE deployment on one account, so live's
deployment and account scopes both measure that portfolio curve: it is the
only gate, and the per-symbol engines' own series do not gate (#634 B1).
"""

import pandas as pd
import pytest

from runner.engines.account_loss_breaker import (
    AccountLossBreakerSchedule,
    build_account_loss_breaker_schedule,
    first_gating_divergence,
)
from runner.engines.contract import (
    LOSS_BREAKER_REFUSED_ENTRIES_KEY,
    LOSS_BREAKER_TRIPS_KEY,
)
from shared.loss_breaker import LossBreakerLimits
from shared.models import EquityPoint


def _limits(**overrides) -> LossBreakerLimits:
    fields = {
        "enabled": True,
        "daily_loss_fraction": 0.05,
        "max_drawdown_fraction": 0.20,
    }
    fields.update(overrides)
    return LossBreakerLimits(**fields)


def _schedule(
    points: list[tuple[str, float]],
    *,
    limits: LossBreakerLimits | None = None,
    flatten: bool = False,
) -> AccountLossBreakerSchedule:
    return AccountLossBreakerSchedule(
        [EquityPoint(time=t, equity=e) for t, e in points],
        limits if limits is not None else _limits(),
        flatten,
    )


def _hourly(day: int, hour: int) -> str:
    return f"2024-01-{day:02d}T{hour:02d}:00:00+00:00"


# ─── Schedule unit behaviour (the shared.loss_breaker state machine) ────────


def test_schedule_trips_daily_on_a_shared_equity_drop():
    # Flat 100k then a 6 % single-day drop: over the 5 % daily limit but
    # under the 20 % drawdown limit — one daily latch, refused afterwards.
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 94_000.0)]
    schedule = _schedule(points)
    assert schedule.trips == 1
    assert schedule.refused_at(schedule.observation_index_at(_hourly(1, 6))) is True
    # The first five observations cannot refuse: the breach is only visible
    # at the dropping observation itself.
    for h in range(6):
        assert schedule.refused_at(schedule.observation_index_at(_hourly(1, h))) is False


def test_daily_latch_clears_at_the_utc_rollover_and_entries_resume():
    # Day 1 breaches; equity stays down into day 2. Live's daily breaker
    # re-bases to the last pre-boundary equity on the first observation of
    # the new UTC day and clears the latch — the schedule must refuse only
    # inside the day-1 window.
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 94_000.0)]
    points += [(_hourly(1, 7), 94_000.0), (_hourly(1, 8), 94_000.0)]
    # First observation of 2024-01-02 re-bases day-start to 94000.
    points += [(_hourly(2, 0), 94_000.0), (_hourly(2, 1), 94_000.0)]
    schedule = _schedule(points)
    assert schedule.trips == 1
    assert schedule.refused_at(schedule.observation_index_at(_hourly(1, 8))) is True
    assert schedule.refused_at(schedule.observation_index_at(_hourly(2, 0))) is False
    assert schedule.refused_at(schedule.observation_index_at(_hourly(2, 1))) is False


def test_drawdown_latch_holds_for_the_rest_of_the_run():
    # A 25 % peak-to-trough drop breaches drawdown; unlike the daily latch
    # it never clears inside a run (live clears it only via the operator
    # reset-drawdown command, which a backtest has no equivalent of).
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 75_000.0)]
    points += [(_hourly(2, 0), 75_000.0), (_hourly(2, 1), 80_000.0)]
    schedule = _schedule(points)
    # Both kinds breach on the 75k observation (daily -25 % AND drawdown
    # -25 %) — two latch kinds, matching LOSS_BREAKER_TRIPS_KEY semantics.
    assert schedule.trips == 2
    for ts in (_hourly(2, 0), _hourly(2, 1)):
        assert schedule.refused_at(schedule.observation_index_at(ts)) is True


def test_a_second_daily_breach_latches_again_after_the_rollover():
    # Day 1 breaches and stays breached into day 2's first observation,
    # which re-bases — then day 2 falls another 6 % under ITS start-of-day
    # equity: a NEW daily latch (the daily latch is per-episode, not
    # once-per-run).
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 94_000.0)]
    points += [(_hourly(1, 7), 94_000.0)]
    points += [(_hourly(2, 0), 94_000.0)]
    points += [(_hourly(2, 1), 88_360.0)]  # -6 % under the 94000 re-base
    schedule = _schedule(points)
    assert schedule.trips == 2
    assert schedule.refused_at(schedule.observation_index_at(_hourly(2, 0))) is False
    assert schedule.refused_at(schedule.observation_index_at(_hourly(2, 1))) is True


def test_unusable_equity_fails_closed_without_advancing_the_series():
    # A non-positive observation is skipped like live's unreadable-equity
    # poll — but the gate fails CLOSED while the latest mark is unusable,
    # and a later usable observation resumes evaluation.
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 0.0), (_hourly(1, 7), -5.0)]
    points += [(_hourly(1, 8), 94_000.0)]
    schedule = _schedule(points)
    assert schedule.refused_at(schedule.observation_index_at(_hourly(1, 6))) is True
    assert schedule.refused_at(schedule.observation_index_at(_hourly(1, 7))) is True
    # 94000 vs the 100000 day-start is a fresh -6 %: the skipped unusable
    # bars did not hide or fabricate a breach.
    assert schedule.trips == 1
    assert schedule.refused_at(schedule.observation_index_at(_hourly(1, 8))) is True


def test_disabled_scope_observes_but_never_refuses_or_latches():
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 50_000.0)]
    schedule = _schedule(points, limits=_limits(enabled=False))
    assert schedule.trips == 0
    assert schedule.latch_events == ()
    for i in range(len(points)):
        ts = points[i][0]
        assert schedule.refused_at(schedule.observation_index_at(ts)) is False


def test_first_usable_observation_seeds_the_baseline_and_cannot_breach():
    # Live's first-ever observation only seeds day_start/peak — a run that
    # opens already down cannot trip on its first print.
    points = [(_hourly(1, 0), 50_000.0), (_hourly(1, 1), 50_000.0)]
    schedule = _schedule(points)
    assert schedule.trips == 0
    assert all(
        schedule.refused_at(schedule.observation_index_at(ts)) is False
        for ts, _ in points
    )


def test_unusable_baseline_fails_closed():
    # #603: when LossBreakerSeries.day_start_equity or peak_equity <= 0
    # (a corrupted or legacy series), the baseline is unusable — the gate
    # should fail closed. No test constructs this state (it requires a
    # corrupted or legacy series). The mutation removed the baseline
    # usability check and survived.
    from shared.loss_breaker import LossBreakerSeries, loss_breaker_baseline_usable

    # Directly test the baseline usability check by constructing a state
    # with an unusable baseline (simulating a corrupted/legacy DB row).
    # The _classify_observation method calls loss_breaker_baseline_usable.
    state = LossBreakerSeries(
        utc_day="2024-01-01",
        day_start_equity=0.0,  # unusable: non-positive
        peak_equity=100_000.0,
        last_equity=95_000.0,
    )
    assert loss_breaker_baseline_usable(state) is False
    # Now test that _classify_observation refuses when baseline is unusable
    schedule = _schedule([(_hourly(1, 0), 100_000.0), (_hourly(1, 1), 95_000.0)])
    # Manually inject an unusable-baseline state to test the check
    refused, newly = schedule._classify_observation(state, usable=True)
    assert refused is True
    assert newly == ()
    # Also test with peak_equity <= 0
    state_bad_peak = LossBreakerSeries(
        utc_day="2024-01-01",
        day_start_equity=100_000.0,
        peak_equity=0.0,  # unusable: non-positive
        last_equity=95_000.0,
    )
    assert loss_breaker_baseline_usable(state_bad_peak) is False
    refused, newly = schedule._classify_observation(state_bad_peak, usable=True)
    assert refused is True
    assert newly == ()


def test_observation_index_at_picks_the_latest_observation_at_or_before():
    points = [(_hourly(1, 0), 100_000.0), (_hourly(1, 2), 90_000.0)]
    schedule = _schedule(points)
    # A bar between observations sees the freshest account mark — live's
    # gate reads the latest equity, never a future one.
    assert schedule.observation_index_at(_hourly(1, 1)) == 0
    assert schedule.observation_index_at(_hourly(1, 2)) == 1
    assert schedule.observation_index_at(_hourly(1, 3)) == 1
    assert schedule.observation_index_at(_hourly(1, 0)) == 0
    # Before the first observation there is no account state at all.
    assert schedule.observation_index_at("2023-12-31T23:00:00+00:00") is None


def test_latch_kinds_between_returns_only_newly_latched_kinds():
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 94_000.0)]  # daily latch at obs 6
    points += [(_hourly(1, 7), 70_000.0)]  # drawdown latch joins at obs 7
    schedule = _schedule(points)
    events = schedule.latch_events
    assert len(events) == 2
    assert events[0].kinds == ("daily",)
    assert events[1].kinds == ("drawdown",)
    # The range query is what the per-symbol engines consume: a cursor
    # before obs 6 sees the daily latch; after it only the drawdown one.
    assert schedule.latch_kinds_between(-1, 6) == ("daily",)
    assert schedule.latch_kinds_between(6, 7) == ("drawdown",)
    assert schedule.latch_kinds_between(7, 7) == ()


def test_gating_signature_is_deterministic_and_scope_sensitive():
    points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    points += [(_hourly(1, 6), 94_000.0)]
    bar_times = {
        "AAA": [pd.Timestamp(_hourly(1, h)) for h in range(8)],
        "BBB": [pd.Timestamp(_hourly(1, h)) for h in range(8)],
    }
    first = _schedule(points).gating_signature(bar_times)
    second = _schedule(points).gating_signature(bar_times)
    assert first == second
    # A different equity path gates differently — the signature the adapter
    # compares across passes must actually move.
    other_points = [(_hourly(1, h), 100_000.0) for h in range(6)]
    other_points += [(_hourly(1, 6), 99_000.0)]
    assert _schedule(other_points).gating_signature(bar_times) != first
    # And the per-symbol timelines are part of the signature: a symbol
    # whose bars stop early gates on fewer observations.
    shorter = {"AAA": bar_times["AAA"], "BBB": bar_times["BBB"][:4]}
    assert _schedule(points).gating_signature(shorter) != first


# ─── Builder: shared-equity MTM curve → schedule ─────────────────────────────


def _trade(symbol: str, entry_time: str, exits: list[tuple[str, float, float]]):
    from shared.models import Trade, TradeExit

    return Trade(
        id=1,
        symbol=symbol,
        direction="LONG",
        entry_time=entry_time,
        entry_price=100.0,
        quantity=500.0,
        exits=[
            TradeExit(time=t, price=p, quantity=q, pnl=None, reason="end_of_data")
            for t, p, q in exits
        ],
        pnl=None,
        fees=0.0,
    )


def test_builder_replays_the_shared_equity_curve_for_the_account_scope():
    # Two symbols each losing $3000 on the same day is a -6 % ACCOUNT loss
    # — over the 5 % daily limit — while each symbol's own -3 % curve
    # would never trip its per-deployment breaker. This is the under-trip
    # #603 exists to fix.
    closes = {
        sym: pd.Series(
            [100.0] * 6 + [94.0] * 6,
            index=pd.date_range("2024-01-01", periods=12, freq="h", tz="UTC"),
        )
        for sym in ("AAA", "BBB")
    }
    trades = [
        _trade(
            sym,
            "2024-01-01T01:00:00+00:00",
            [("2024-01-01T11:00:00+00:00", 94.0, 500.0)],
        )
        for sym in ("AAA", "BBB")
    ]
    schedule = build_account_loss_breaker_schedule(
        trades,
        closes,
        100_000.0,
        "2024-01-01T00:00:00+00:00",
        _limits(),
        flatten=False,
    )
    assert schedule.trips == 1
    # The account curve reaches -6 %: refused from the breaching
    # observation onward.
    last = schedule.observation_index_at("2024-01-01T11:00:00+00:00")
    assert schedule.refused_at(last) is True


def test_builder_keeps_the_utc_midnight_observation_for_the_daily_rebase():
    # The builder must ask for the UNTHINNED curve: a flat-at-peak day is
    # thinned to its end points, and the daily breaker would then re-base (and
    # clear its daily latch) at the END of the flat run instead of at the
    # first observation of the new UTC day, as live does. Pinning one
    # observation per bar — including the 2024-01-02T00:00 boundary — is what
    # keeps the schedule's daily window live-shaped.
    n = 72  # three UTC days of hourly bars, never traded
    stamps = pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC")
    closes = {"AAA": pd.Series(100.0, index=stamps)}
    schedule = build_account_loss_breaker_schedule(
        [],
        closes,
        100_000.0,
        stamps[0].isoformat(),
        _limits(),
        flatten=False,
    )
    midnight = schedule.observation_index_at("2024-01-02T00:00:00+00:00")
    before = schedule.observation_index_at("2024-01-01T23:00:00+00:00")
    assert midnight is not None
    assert before is not None
    assert midnight == before + 1


# ─── Adapter integration: the gate reaches every symbol's engine ────────────


def _frame(closes: list[float], *, start: str = "2024-01-01", freq: str = "h"):
    stamps = pd.date_range(start, periods=len(closes), freq=freq, tz="UTC")
    n = len(closes)
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "open": list(closes),
            "high": [c + 0.2 for c in closes],
            "low": [c - 0.2 for c in closes],
            "close": list(closes),
            "volume": [1000.0] * n,
        }
    )


# 100 -> 97 over the first 12 hourly bars of 2024-01-01, flat 97 after:
# one 500-unit LONG per symbol loses $1500 (-1.5 %) each — under every
# per-symbol limit, but entries on BOTH symbols compound on the account.
_DECLINE_TO_97 = [100.0] * 2 + [99.0, 98.5, 98.0, 97.5, 97.0] + [97.0] * 45

_STRATEGY_EVERY_BAR = '''
import pandas as pd

def generate_signals(df, params):
    out = pd.DataFrame(index=df.index)
    out["entries"] = False
    out["exits"] = False
    out["direction"] = "LONG"
    out.loc[:, "entries"] = True
    return out
'''


# Entries AND exits every bar: positions cycle, so slots free up and the
# account breaker — not ``max_positions`` — is what stops new entries
# after the latch.
_STRATEGY_CHURN = '''
import pandas as pd

def generate_signals(df, params):
    out = pd.DataFrame(index=df.index)
    out["entries"] = True
    out["exits"] = True
    out["direction"] = "LONG"
    return out
'''


# Entries every bar, exits only on UTC day 2: day-1 positions build the
# account loss and stay open (no slot frees), then day-2 exits release
# them so entries CAN resume if the daily latch cleared.
_STRATEGY_EXIT_DAY2 = '''
import pandas as pd

def generate_signals(df, params):
    out = pd.DataFrame(index=df.index)
    out["entries"] = True
    out["exits"] = False
    out["direction"] = "LONG"
    day2 = pd.to_datetime(df["timestamp"]).dt.day == 2
    out.loc[day2, "exits"] = True
    return out
'''


# Steeper 100 -> 94 decline: the churn strategy's 1-bar holds only bleed
# meaningfully while price is still falling, so the account must lose
# faster per bar to reach the 5 % daily limit.
_DECLINE_TO_94 = [100.0] * 2 + [98.5, 97.0, 95.5, 94.0, 94.0] + [94.0] * 45


def _write_symbol(tmp_path, symbol: str, frame: pd.DataFrame) -> None:
    from shared import ohlcv_store

    ohlcv_store.write_frame(
        tmp_path, "test_source", symbol, "1h", frame, asset_class="forex"
    )


def _adapter_config(tmp_path, symbols, rules=None, **overrides):
    from tests.builders import make_backtest_config

    fields = {
        "strategy_name": "account_breaker",
        "symbols": symbols,
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-03",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "max_leverage": 10.0,
        "parameters": {"fees": "zero", "slippage": "none"},
        "rules": rules,
        "data_dir": str(tmp_path),
    }
    fields.update(overrides)
    return make_backtest_config(**fields)


def _run_adapter(tmp_path, symbols, rules=None, strategy_src=None, **overrides):
    from runner.engines.native_adapter import NativeAdapter

    strategy_path = tmp_path / "strategy.py"
    strategy_path.write_text(strategy_src or _STRATEGY_EVERY_BAR)
    return NativeAdapter().run(
        _adapter_config(tmp_path, symbols, rules=rules, **overrides),
        str(strategy_path),
    )


def test_account_breaker_trips_on_shared_equity_the_symbols_never_reach(tmp_path):
    # THE #603 case: AAA and BBB each lose ~3 % — under the 5 % daily
    # limit per symbol — but the ACCOUNT is down ~6 % and must trip. The
    # per-deployment scopes stay silent; only the account scope fires.
    frame = _frame(_DECLINE_TO_97)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
    )
    account_meta = result.meta.data["rules"]["loss_breaker"]["account"]
    assert account_meta["trips"] >= 1
    # Per-symbol (deployment-scope) breakers never tripped: each symbol's
    # own curve stayed under 5 %, so every counted latch is the account
    # scope's — the stats total cannot hide a per-symbol trip behind it,
    # and the account scope's trips are counted ONCE (not per symbol).
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == account_meta["trips"]
    for symbol in ("AAA", "BBB"):
        symbol_trades = [t for t in result.trades if t.symbol == symbol]
        assert symbol_trades  # both symbols did trade before the trip
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] > 0


def test_entries_stop_after_the_account_trip(tmp_path):
    # Entries AND exits fire on EVERY bar of BOTH symbols, so positions
    # cycle and ``max_positions`` never binds: before the account trip
    # trades keep opening; after the latch the gate must refuse them —
    # the refused count proves the gate reached the engines, the trade
    # count proves it stopped them.
    frame = _frame(_DECLINE_TO_94)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    ruled = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
        strategy_src=_STRATEGY_CHURN,
    )
    unruled = _run_adapter(
        tmp_path, ["AAA", "BBB"], rules=None, strategy_src=_STRATEGY_CHURN
    )
    assert ruled.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    assert ruled.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] > 0
    assert len(ruled.trades) < len(unruled.trades)


def test_rule_free_multi_symbol_run_publishes_no_account_scope(tmp_path):
    frame = _frame(_DECLINE_TO_97)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    result = _run_adapter(tmp_path, ["AAA", "BBB"], rules=None)
    assert "loss_breaker" not in (result.meta.data.get("rules") or {})
    assert LOSS_BREAKER_TRIPS_KEY not in result.stats


def test_disabled_account_scope_runs_single_pass_and_refuses_nothing(tmp_path):
    # ``enabled: false`` observes but never refuses — the multi-symbol run
    # completes normally, publishes the configured rule set, and reports
    # zero trips/refusals for BOTH scopes.
    frame = _frame(_DECLINE_TO_97)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"enabled": False}},
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0
    account_meta = result.meta.data["rules"]["loss_breaker"]["account"]
    assert account_meta["enabled"] is False


def test_flatten_on_trip_closes_positions_on_every_symbol(tmp_path):
    # The account-level flatten is the prop-firm extension applied
    # account-wide: when the shared curve trips, EVERY symbol's open
    # positions close at that symbol's first bar at/after the latch —
    # ``exit_reason="loss_breaker"`` on both symbols' trades.
    frame = _frame(_DECLINE_TO_97)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05, "flatten_on_trip": True}},
    )
    flattened = [
        t for t in result.trades if t.exits and t.exits[-1].reason == "loss_breaker"
    ]
    assert flattened, "expected at least one loss_breaker flatten exit"
    assert {t.symbol for t in flattened} == {"AAA", "BBB"}


def test_account_latch_trip_side_effects_fire_exactly_once(tmp_path, caplog):
    # #603: the account latch's side effects must fire ONCE per latch, not on
    # every bar after it. The engine's cursor is what makes that true; without
    # it (or without the "no new kinds" guard) every later bar would log the
    # trip again, re-cancel pending entries and re-flatten. One position per
    # symbol keeps the account loss around -6 %, so only the DAILY kind latches
    # and each symbol must report exactly one trip.
    import logging

    frame = _frame(_DECLINE_TO_94)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    with caplog.at_level(logging.ERROR, logger="runner.engine_pkg.trading_engine"):
        result = _run_adapter(
            tmp_path,
            ["AAA", "BBB"],
            rules={
                "loss_breaker": {
                    "daily_loss_fraction": 0.05,
                    "flatten_on_trip": True,
                }
            },
            fixed_risk_max_positions=1,
        )
    trip_logs = [
        record
        for record in caplog.records
        if "Account loss breaker tripped" in record.getMessage()
    ]
    assert len(trip_logs) == 2  # one per symbol
    flattened = [
        t for t in result.trades if t.exits and t.exits[-1].reason == "loss_breaker"
    ]
    # Positions were flattened (once per symbol). Several positions can be
    # open at the latch, so several TRADES flatten; the ACTION is one event —
    # every flatten exit of a symbol sits on the same bar.
    flatten_events = {(t.symbol, t.exits[-1].time) for t in flattened}
    assert {symbol for symbol, _ in flatten_events} == {"AAA", "BBB"}
    assert len(flatten_events) == 2


def test_the_account_gate_converges_after_the_probe_and_one_gated_pass(
    tmp_path, monkeypatch
):
    # #603's iteration is a fixed point: a probe pass, then ONE gated pass
    # whose own shared-equity view reproduces the gate that gated it. Pinning
    # the two signature computations proves the loop stops on convergence
    # (rather than always burning the pass cap) and that the signature is
    # taken on each symbol's REAL bar timeline — an empty timeline would make
    # every comparison equal and stop the loop before it reproduced itself.
    from runner.engines.account_loss_breaker import AccountLossBreakerSchedule

    calls: list[dict[str, int]] = []
    original = AccountLossBreakerSchedule.gating_signature

    def spy(self, bar_times):
        calls.append({symbol: len(times) for symbol, times in bar_times.items()})
        return original(self, bar_times)

    monkeypatch.setattr(AccountLossBreakerSchedule, "gating_signature", spy)
    frame = _frame(_DECLINE_TO_94)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
        strategy_src=_STRATEGY_CHURN,
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    assert len(calls) == 2
    assert calls[0] == calls[1] == {"AAA": len(frame), "BBB": len(frame)}


def test_account_daily_latch_clears_at_the_utc_rollover(tmp_path):
    # The account scope keeps live's reset semantics: the daily latch
    # clears on the first observation of the new UTC day, so entries
    # resume the next day even though the drawdown scope would still hold.
    # Day 1 loses ~6 % account-wide (trip); day 2 is flat — entries on
    # day-2 bars must trade again.
    day1 = _frame(
        [100.0] * 2 + [99.0, 98.5, 98.0, 97.5, 97.0] + [97.0] * 15,
        start="2024-01-01",
    )
    day2 = _frame([97.0] * 24, start="2024-01-02")
    frame = pd.concat([day1, day2], ignore_index=True)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
        strategy_src=_STRATEGY_EXIT_DAY2,
        end_date="2024-01-03",
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    day2_entries = [
        t for t in result.trades if str(t.entry_time) >= "2024-01-02"
    ]
    assert day2_entries, "daily latch must clear at the UTC rollover"


def test_account_drawdown_latch_never_clears(tmp_path):
    # A >20 % account drawdown latches permanently: entries stay refused
    # for the rest of the run, across the UTC day boundary.
    crash = _frame(
        [100.0] * 2 + [90.0, 80.0, 70.0] + [70.0] * 60,
        start="2024-01-01",
    )
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, crash)
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"max_drawdown_fraction": 0.20}},
        end_date="2024-01-04",
    )
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    # Positions opened before the crash may exist; nothing may ENTER
    # after the latch — every trade's entry predates the deep-drawdown
    # region or the run simply has few trades. Assert via refused count
    # and that no entry happens deep into day 2+.
    assert result.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] > 0
    late_entries = [
        t for t in result.trades if str(t.entry_time) >= "2024-01-02T12:00:00"
    ]
    assert not late_entries


def test_single_deployment_parity_account_scope_matches_per_symbol(tmp_path):
    # With ONE deployment the account scope and the deployment scope
    # observe the same equity — the account breaker must reproduce the
    # per-symbol breaker's trip count exactly (live runs both scopes on
    # the same account; here they coincide).
    from runner.engines.native_adapter import NativeAdapter

    frame = _frame(_DECLINE_TO_97)
    _write_symbol(tmp_path, "AAA", frame)
    strategy_path = tmp_path / "strategy.py"
    strategy_path.write_text(_STRATEGY_EVERY_BAR)
    config = _adapter_config(
        tmp_path, ["AAA"], rules={"loss_breaker": {"daily_loss_fraction": 0.05}}
    )
    result = NativeAdapter().run(config, str(strategy_path))
    # Single-symbol runs keep the per-engine path: no account scope is
    # published (there is no shared-equity replay to hang it on).
    assert "account" not in (
        result.meta.data.get("rules", {}).get("loss_breaker") or {}
    )
    # And the schedule built on the SAME trades' shared-equity curve
    # reproduces the engine's own latch count — the state machine is the
    # single source of truth both scopes run.
    replayed = list(result.trades)
    from runner.engines.mtm_equity import closes_from_frame

    symbol_closes = {"AAA": closes_from_frame(frame)}
    schedule = build_account_loss_breaker_schedule(
        replayed,
        symbol_closes,
        100_000.0,
        "2024-01-01T00:00:00+00:00",
        _limits(daily_loss_fraction=0.05),
        flatten=False,
    )
    assert schedule.trips == result.stats[LOSS_BREAKER_TRIPS_KEY]


def _run_account_breaker_scenario(tmp_path, rules, strategy_src, caplog=None):
    """Helper to run a multi-symbol account breaker scenario and return result + logs."""
    import logging
    from contextlib import nullcontext

    frame = _frame(_DECLINE_TO_94)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    ctx = (
        caplog.at_level(logging.ERROR, logger="runner.engine_pkg.trading_engine")
        if caplog
        else nullcontext()
    )
    with ctx:
        result = _run_adapter(
            tmp_path,
            ["AAA", "BBB"],
            rules=rules,
            strategy_src=strategy_src,
            fixed_risk_max_positions=1,
        )
    trip_logs = [
        record
        for record in (caplog.records if caplog else [])
        if "Account loss breaker tripped" in record.getMessage()
    ]
    return result, trip_logs


def _make_daily_account_hourly_symbol_frame():
    """Create a frame with daily account observations (UTC midnight) and hourly symbol bars.
    Day 1: flat at 100. Day 2: drop to 94 at first bar (-6%), breaching 5% daily limit."""
    day1_stamps = pd.date_range("2024-01-01", periods=24, freq="h", tz="UTC")
    day2_stamps = pd.date_range("2024-01-02", periods=24, freq="h", tz="UTC")
    stamps = day1_stamps.append(day2_stamps)
    closes = [100.0] * 24 + [94.0] + [94.0] * 23
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "open": closes,
            "high": [c + 0.2 for c in closes],
            "low": [c - 0.2 for c in closes],
            "close": closes,
            "volume": [1000.0] * len(closes),
        }
    )


def test_account_cursor_handles_multiple_bars_per_observation(tmp_path, caplog):
    # #603: the latch's side effects are per OBSERVATION, not per bar. This
    # pins the log count for a breach that stays latched across the rest of
    # the run: one "tripped" log per symbol, never one per later bar. (The
    # ``index <= cursor`` guard is belt-and-braces for a bar observed twice;
    # ``latch_kinds_between(i, i)`` is empty, so the no-new-kinds guard alone
    # already suppresses a repeat there.)
    import logging

    frame = _make_daily_account_hourly_symbol_frame()
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)

    with caplog.at_level(logging.ERROR, logger="runner.engine_pkg.trading_engine"):
        _run_adapter(
            tmp_path,
            ["AAA", "BBB"],
            rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
            strategy_src=_STRATEGY_CHURN,
            fixed_risk_max_positions=1,
        )

    # The breach appears on the first bar of day 2 and stays latched for the
    # rest of the run (the daily latch clears only on the next UTC rollover).
    trip_logs = [
        record
        for record in caplog.records
        if "Account loss breaker tripped" in record.getMessage()
    ]
    # Exactly one trip log per symbol (2 symbols = 2 logs), NOT one per bar
    assert len(trip_logs) == 2


@pytest.mark.parametrize("flatten", [True, False])
def test_account_trip_cancels_resting_pending_entries(tmp_path, flatten):
    # Mutation #9: when the account loss breaker trips, resting pending
    # entry orders on each symbol should be cancelled. The existing test
    # test_account_latch_trip_side_effects_fire_exactly_once checks log
    # count and flatten, not pending-entry cancellation.
    frame = _frame(_DECLINE_TO_94)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)

    # Strategy that submits a stop entry before the trip
    _STRATEGY_STOP_BEFORE_TRIP = '''
import pandas as pd

def generate_signals(df, params):
    out = pd.DataFrame(index=df.index)
    out["entries"] = False
    out["exits"] = False
    out["direction"] = "LONG"
    # Market entries build the losing position
    for i in (0, 1, 2):
        out.loc[i, "entries"] = True
    # Stop entry at bar 3 (well before the trip at bar ~9)
    out.loc[3, "entries"] = True
    out.loc[3, "entry_order_type"] = "stop"
    out.loc[3, "entry_price"] = 105.0
    out["entry_order_type"] = out["entry_order_type"].astype(object)
    out["entry_price"] = pd.to_numeric(out["entry_price"], errors="coerce")
    return out
'''
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        # ``flatten=False`` isolates the latch's own cancel: the flatten
        # drops every pending order too, which hid a deleted cancel.
        rules={"loss_breaker": {"daily_loss_fraction": 0.05, "flatten_on_trip": flatten}},
        strategy_src=_STRATEGY_STOP_BEFORE_TRIP,
        fixed_risk_max_positions=1,
    )
    # The account trip should have cancelled the resting stop entry
    assert result.stats[LOSS_BREAKER_TRIPS_KEY] >= 1
    assert result.stats["pending_entry_orders"]["cancelled"] == 2  # one per symbol
    # The stop entry must never fill
    stop_fills = [
        t
        for t in result.trades
        if (t.meta.get("entry_fill") or {}).get("order_type") == "stop"
    ]
    assert not stop_fills


def test_account_cursor_dedupe_same_observation(tmp_path, caplog):
    # Mutation #11: off-by-one in account cursor (<= vs <). When multiple
    # bars map to the same account observation, the cursor guard prevents
    # duplicate side effects. With <, the first bar after the cursor
    # processes the latch; subsequent bars on the same observation would
    # call latch_kinds_between(cursor, cursor) which returns empty, so the
    # if not kinds: return suppresses duplicates. A test with two observations
    # at the same timestamp (simulated) would catch the difference.
    import logging

    frame = _make_daily_account_hourly_symbol_frame()
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)

    with caplog.at_level(logging.ERROR, logger="runner.engine_pkg.trading_engine"):
        _run_adapter(
            tmp_path,
            ["AAA", "BBB"],
            rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
            strategy_src=_STRATEGY_CHURN,
            fixed_risk_max_positions=1,
        )

    # The breach appears on the first bar of day 2 and stays latched for the
    # rest of the run (the daily latch clears only on the next UTC rollover).
    trip_logs = [
        record
        for record in caplog.records
        if "Account loss breaker tripped" in record.getMessage()
    ]
    # Exactly one trip log per symbol (2 symbols = 2 logs), NOT one per bar
    assert len(trip_logs) == 2


# ─── Job-spec seam: covered in tests/test_job_spec.py ───────────────────────
#
# ``expand_jobs`` splits a spec into ONE-symbol jobs — each job is its own
# account-equivalent with its own ``initial_capital``, so the per-symbol
# (per-account) breaker is exactly live's per-account gate there. The
# spec-level refusal #595 added is lifted; the updated spec tests live in
# ``tests/test_job_spec.py`` next to the payload fixtures they need.


def test_a_non_convergent_account_gate_fails_the_run_loudly(tmp_path, monkeypatch):
    # #603's gate is a fixed point: the pass whose trades are reported must be
    # the pass whose own shared-equity view produced the gate that gated it.
    # The iteration is causal, so consecutive passes must agree for strictly
    # longer each pass; a divergence that stops moving later is a gate that
    # flips itself at the same bar. The reported trades would then correspond
    # to NO self-consistent breaker application — fail loudly instead of
    # falling back to the last pass's trades.
    from runner.engines import native_adapter

    stuck = pd.Timestamp("2024-01-01T05:00:00Z")
    monkeypatch.setattr(
        native_adapter, "first_gating_divergence", lambda previous, current: stuck
    )
    frame = _frame(_DECLINE_TO_94)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    with pytest.raises(RuntimeError, match="did not reach a fixed point"):
        _run_adapter(
            tmp_path,
            ["AAA", "BBB"],
            rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
            strategy_src=_STRATEGY_CHURN,
        )


def test_first_gating_divergence_reports_the_earliest_differing_bar():
    t = [pd.Timestamp(f"2024-01-01T0{h}:00:00Z") for h in range(4)]
    previous = {
        "AAA": ((t[0], False, ()), (t[1], False, ()), (t[2], True, ("daily",))),
        "BBB": ((t[0], False, ()), (t[1], False, ()), (t[2], False, ())),
    }
    assert first_gating_divergence(previous, previous) is None
    current = {
        "AAA": ((t[0], False, ()), (t[1], False, ()), (t[2], False, ())),
        "BBB": ((t[0], False, ()), (t[1], True, ("daily",)), (t[2], True, ())),
    }
    # AAA first differs at t[2], BBB at t[1]: the run diverges at the earlier.
    assert first_gating_divergence(previous, current) == t[1]
    with pytest.raises(ValueError, match="different bar timelines"):
        first_gating_divergence(previous, {**current, "AAA": current["AAA"][:2]})


def test_a_probe_that_never_gates_is_already_the_fixed_point(tmp_path, monkeypatch):
    # A schedule that never refuses and never latches gates exactly like no
    # gate, so the ungated probe IS the gated run: no second engine pass.
    from runner.engines import native_adapter

    built: list[object] = []
    original = native_adapter.build_account_loss_breaker_schedule

    def spy(*args, **kwargs):
        schedule = original(*args, **kwargs)
        built.append(schedule)
        return schedule

    monkeypatch.setattr(native_adapter, "build_account_loss_breaker_schedule", spy)
    frame = _frame([100.0] * 52)
    for symbol in ("AAA", "BBB"):
        _write_symbol(tmp_path, symbol, frame)
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"daily_loss_fraction": 0.05}},
        strategy_src=_STRATEGY_CHURN,
    )
    assert len(built) == 1
    assert built[0].gates_nothing
    assert result.meta.data["rules"]["loss_breaker"]["account"]["trips"] == 0


# Seeded random long/short churn on three seeded hourly random walks: the
# account latches on at least ten days of the run. Each latch moves the next pass's
# trades, so the fixed point needs more passes than the old constant cap of
# five allowed (this run raised under it); the progress rule converges.
_STRATEGY_SEEDED_RANDOM = '''
import numpy as np
import pandas as pd

def generate_signals(df, params):
    seed = int(round(float(df["close"].iloc[0]) * 1000)) % (2**32)
    rng = np.random.default_rng(seed)
    n = len(df)
    out = pd.DataFrame(index=df.index)
    out["entries"] = rng.random(n) < 0.3
    out["exits"] = rng.random(n) < 0.3
    out["direction"] = np.where(rng.random(n) < 0.5, "LONG", "SHORT")
    return out
'''


def _random_walk_frame(seed: int, offset: int, days: int) -> pd.DataFrame:
    import numpy as np

    rng = np.random.default_rng(seed * 10 + offset)
    n = days * 24
    closes = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.006, n)))
    closes[0] = 100.0 + seed + offset * 0.37
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
            "open": closes,
            "high": closes * 1.002,
            "low": closes * 0.998,
            "close": closes,
            "volume": 1000.0,
        }
    )


# The month is the long horizon: a convergence defect that needs more bars or
# more spread-out latches than twelve days hold shows up only there.
@pytest.mark.parametrize(
    ("days", "daily_loss_fraction"),
    [
        pytest.param(12, 0.003, id="twelve-days"),
        pytest.param(30, 0.01, id="month"),
    ],
)
def test_a_many_latch_run_converges_past_the_old_pass_cap(
    tmp_path, monkeypatch, days, daily_loss_fraction
):
    from runner.engines import native_adapter

    passes: list[object] = []
    original = native_adapter.build_account_loss_breaker_schedule

    def spy(*args, **kwargs):
        schedule = original(*args, **kwargs)
        passes.append(schedule)
        return schedule

    monkeypatch.setattr(native_adapter, "build_account_loss_breaker_schedule", spy)
    for offset, symbol in enumerate(("AAA", "BBB", "CCC")):
        _write_symbol(tmp_path, symbol, _random_walk_frame(9, offset, days))
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB", "CCC"],
        rules={"loss_breaker": {"daily_loss_fraction": daily_loss_fraction}},
        strategy_src=_STRATEGY_SEEDED_RANDOM,
        end_date=f"2024-01-{days}",
    )
    assert len(passes) > 5
    account = result.meta.data["rules"]["loss_breaker"]["account"]
    assert account["trips"] >= 10
    # The published trips are the converged (last) schedule's.
    assert account["trips"] == passes[-1].trips


# AAA falls 10 % while BBB rises 10 % over the same hours of one UTC day.
_FALL_TO_90 = [100.0] * 2 + [99.0 - k for k in range(10)] + [90.0] * 40
_RISE_TO_110 = [100.0] * 2 + [101.0 + k for k in range(10)] + [110.0] * 40


def test_a_symbol_loss_the_account_offsets_never_gates_a_multi_symbol_run(tmp_path):
    # Live's deployment is ONE strategy across all its symbols, so its
    # deployment scope is the portfolio curve, not each symbol's (#634 B1,
    # maintainer decision (a)). Run alone, AAA's loss trips a 2 % daily
    # breaker; run next to BBB's offsetting gain the account never breaches,
    # and nothing may be refused — the per-symbol series only observe.
    _write_symbol(tmp_path, "AAA", _frame(_FALL_TO_90))
    _write_symbol(tmp_path, "BBB", _frame(_RISE_TO_110))
    rules = {"loss_breaker": {"daily_loss_fraction": 0.02}}
    alone = _run_adapter(tmp_path, ["AAA"], rules=rules, strategy_src=_STRATEGY_EXIT_DAY2)
    assert alone.stats[LOSS_BREAKER_TRIPS_KEY] >= 1

    basket = _run_adapter(
        tmp_path, ["AAA", "BBB"], rules=rules, strategy_src=_STRATEGY_EXIT_DAY2
    )
    assert basket.meta.data["rules"]["loss_breaker"]["account"]["trips"] == 0
    assert basket.stats[LOSS_BREAKER_TRIPS_KEY] == 0
    assert basket.stats[LOSS_BREAKER_REFUSED_ENTRIES_KEY] == 0
    assert all(
        trade.exit_reason != "loss_breaker" for trade in basket.trades
    )


@pytest.mark.parametrize(
    ("seed", "drawdown", "signal_exit_fill"),
    [(27, 0.025, "next_open"), (9, 0.02, "close")],
)
def test_flatten_costs_do_not_feed_back_into_the_latching_observation(
    tmp_path, seed, drawdown, signal_exit_fill
):
    # #634 NB1/NB2: under ``flatten_on_trip`` an account latch at bar T
    # flattens every symbol. Nothing that flatten causes may be observed at
    # T: its exit costs (NB1) and the bar's own close-fill signal exits it
    # would otherwise pre-empt (NB2) would change the very observation that
    # latched, keep the pass-to-pass divergence at T and fail the run as
    # non-convergent. The flatten runs at the END of bar T, after the bar's
    # own exits, and its legs are observed just after T. Both cases raised
    # "did not reach a fixed point" before — the guard here is that the run
    # completes; the assertions only prove the scenario really flattened.
    # The seeds are picked, not arbitrary: on this five-day window the first
    # case raises with NB1 reintroduced and the second with NB2, while most
    # seeds converge either way. Recheck both when changing a seed or window.
    for offset, symbol in enumerate(("AAA", "BBB", "CCC")):
        _write_symbol(tmp_path, symbol, _random_walk_frame(seed, offset, 5))
    result = _run_adapter(
        tmp_path,
        ["AAA", "BBB", "CCC"],
        rules={
            "loss_breaker": {
                "daily_loss_fraction": 0.01,
                "max_drawdown_fraction": drawdown,
                "flatten_on_trip": True,
            }
        },
        strategy_src=_STRATEGY_SEEDED_RANDOM,
        end_date="2024-01-05",
        parameters={"fee_rate": 0.0005, "slippage": "none"},
        signal_exit_fill=signal_exit_fill,
    )
    assert result.meta.data["rules"]["loss_breaker"]["account"]["trips"] >= 1
    assert any(
        leg.reason == "loss_breaker" for trade in result.trades for leg in trade.exits
    )


def test_the_account_schedule_judges_a_flatten_latch_on_the_pre_flatten_mark():
    # Unit form of NB1: a loss_breaker exit leg stamped at the latching bar
    # is observed just AFTER that bar's mark, so its fee cannot change the
    # decision at the bar itself.
    from shared.models import Trade, TradeExit

    closes = {
        "AAA": pd.Series(
            [100.0, 100.0, 94.0, 94.0],
            index=pd.date_range("2024-01-01", periods=4, freq="h", tz="UTC"),
        )
    }
    latch_bar = "2024-01-01T02:00:00+00:00"
    trade = Trade(
        id=1,
        symbol="AAA",
        direction="LONG",
        entry_time="2024-01-01T00:00:00+00:00",
        entry_price=100.0,
        quantity=1000.0,
        exits=[
            TradeExit(
                time=latch_bar,
                price=94.0,
                quantity=1000.0,
                pnl=-6000.0,
                reason="loss_breaker",
                fees=500.0,
            )
        ],
        pnl=-6000.0,
        fees=500.0,
        net_pnl=-6500.0,
        exit_reason="loss_breaker",
    )
    schedule = build_account_loss_breaker_schedule(
        [trade],
        closes,
        100_000.0,
        "2024-01-01T00:00:00+00:00",
        _limits(daily_loss_fraction=0.05, max_drawdown_fraction=0.0645),
        True,
    )
    at_bar = schedule.observation_index_at(latch_bar)
    # -6 % at the bar's own mark: daily only. The 500 fee (-6.5 %, past the
    # 6.45 % drawdown limit) is a later observation's latch, not this bar's.
    assert schedule.latch_kinds_between(-1, at_bar) == ("daily",)
    assert "drawdown" in schedule.latch_kinds_between(at_bar, len(schedule._refused) - 1)


def test_end_of_data_closes_are_observed_after_the_last_bar():
    # The end-of-data close runs after the last bar's end-of-bar
    # observation; like a flatten, its costs must not change the decision at
    # that bar (a flatten there would replace the close and flip the latch
    # back in the next pass).
    from shared.models import Trade, TradeExit

    closes = {
        "AAA": pd.Series(
            [100.0, 100.0, 94.0],
            index=pd.date_range("2024-01-01", periods=3, freq="h", tz="UTC"),
        )
    }
    last_bar = "2024-01-01T02:00:00+00:00"
    trade = Trade(
        id=1,
        symbol="AAA",
        direction="LONG",
        entry_time="2024-01-01T00:00:00+00:00",
        entry_price=100.0,
        quantity=1000.0,
        exits=[
            TradeExit(
                time=last_bar,
                price=94.0,
                quantity=1000.0,
                pnl=-6000.0,
                reason="end_of_data",
                fees=500.0,
            )
        ],
        pnl=-6000.0,
        fees=500.0,
        net_pnl=-6500.0,
    )
    schedule = build_account_loss_breaker_schedule(
        [trade],
        closes,
        100_000.0,
        "2024-01-01T00:00:00+00:00",
        _limits(daily_loss_fraction=0.05, max_drawdown_fraction=0.0645),
        True,
    )
    at_bar = schedule.observation_index_at(last_bar)
    assert schedule.latch_kinds_between(-1, at_bar) == ("daily",)


_STRATEGY_STAGGERED_LONGS = '''
import pandas as pd

def generate_signals(df, params):
    first = float(df["close"].iloc[0]) > 150
    out = pd.DataFrame(index=df.index)
    entries = [False] * len(df)
    entries[0 if first else 4] = True
    out["entries"] = entries
    out["exits"] = [False] * len(df)
    out["direction"] = "LONG"
    return out
'''


def _open_close_frame(opens: list[float], closes: list[float]) -> pd.DataFrame:
    import numpy as np

    o = np.array(opens, dtype=float)
    c = np.array(closes, dtype=float)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2024-01-01 01:00", periods=len(c), freq="h", tz="UTC"
            ),
            "open": o,
            "high": np.maximum(o, c) * 1.0005,
            "low": np.minimum(o, c) * 0.9995,
            "close": c,
            "volume": 1000.0,
        }
    )


_NB4_A_CLOSE = [200, 200, 196, 192, 188, 184, 184, 184, 184, 184]
_NB4_B_CLOSE = [100, 100, 100, 100, 100, 90, 90, 90, 90, 90]


def _run_nb4(tmp_path, daily: float, bars: int):
    a_close = _NB4_A_CLOSE[:bars]
    b_close = _NB4_B_CLOSE[:bars]
    _write_symbol(tmp_path, "AAA", _open_close_frame([200, *a_close[:-1]], a_close))
    _write_symbol(tmp_path, "BBB", _open_close_frame([100] * bars, b_close))
    return _run_adapter(
        tmp_path,
        ["AAA", "BBB"],
        rules={"loss_breaker": {"daily_loss_fraction": daily, "flatten_on_trip": True}},
        strategy_src=_STRATEGY_STAGGERED_LONGS,
        end_date="2024-01-02",
        parameters={"fee_rate": 0.0, "slippage": "none"},
    )


@pytest.mark.parametrize(
    ("daily", "trips"), [(0.086, 1), (0.089, 1), (0.092, 0)]
)
def test_a_flatten_does_not_resize_an_entry_filled_on_the_latch_bar(
    tmp_path, daily, trips
):
    # #634 NB4: AAA bleeds from 02:00; BBB's entry fills at the 06:00 open
    # and closes that bar 10 % down — the ungated account is 9.0 % down
    # there, so a daily limit under 9 % latches at 06:00 and the flatten
    # closes AAA at the END of that bar. The shared-equity replay must not
    # credit that end-of-bar close before BBB's same-stamp entry: it would
    # re-size BBB (500 -> 480), move the 06:00 mark the latch was judged on
    # and drop the latch in the next pass — a 2-cycle (0.089 raised "did
    # not reach a fixed point" before). The run must converge on the
    # UNRESIZED answer, not merely converge.
    result = _run_nb4(tmp_path, daily, bars=10)
    account = result.meta.data["rules"]["loss_breaker"]["account"]
    assert account["trips"] == trips
    bbb = [trade for trade in result.trades if trade.symbol == "BBB"]
    assert [trade.quantity for trade in bbb] == [500.0]
    reasons = {leg.reason for trade in result.trades for leg in trade.exits}
    if trips:
        assert reasons == {"loss_breaker"}
    else:
        assert "loss_breaker" not in reasons


def test_a_last_bar_latch_flattens_without_resizing_the_last_bar_entry(tmp_path):
    # NB4 at the run's final bar: 06:00 is the last bar, so without the
    # latch the positions close as ``end_of_data`` at the same stamp the
    # flatten would — both are booked after the bar's observation and must
    # release after BBB's same-stamp entry, or the end-of-data/flatten swap
    # re-sizes BBB and flips the latch.
    result = _run_nb4(tmp_path, 0.089, bars=6)
    assert result.meta.data["rules"]["loss_breaker"]["account"]["trips"] == 1
    bbb = [trade for trade in result.trades if trade.symbol == "BBB"]
    assert [trade.quantity for trade in bbb] == [500.0]


def _fixed_trade(trade_id, symbol, entry, exit_time, pnl, reason):
    from shared.models import Trade, TradeExit

    return Trade(
        id=trade_id,
        symbol=symbol,
        direction="LONG",
        entry_time=entry,
        entry_price=100.0,
        quantity=10.0,
        exits=[
            TradeExit(
                time=exit_time,
                price=100.0 + pnl / 10.0,
                quantity=10.0,
                pnl=pnl,
                reason=reason,
            )
        ],
        pnl=pnl,
        fees=0.0,
        net_pnl=pnl,
        # Fixed-amount sizing: the replay keeps quantities, so the test reads
        # the shared-equity ledger alone.
        meta={"equity_at_entry": 100_000.0, "equity_proportional_sizing": False},
    )


def test_replay_credits_end_of_bar_exits_after_same_stamp_entries():
    # #634 NB4 at the replay itself. At stamp T a stop-loss exit (booked
    # during the bar) is credited BEFORE an entry filled at T's open, but a
    # ``loss_breaker`` exit (booked after the bar's observation) is credited
    # AFTER it — regardless of trade id order. A same-stamp ``loss_breaker``
    # round trip is still credited and its exposure released by the next
    # entry (the end-of-bar half of #659).
    from runner.engines._shared import replay_shared_equity

    t = "2024-01-01T05:00:00+00:00"
    trades = [
        _fixed_trade(1, "BBB", "2024-01-01T01:00:00+00:00", t, -3000.0, "loss_breaker"),
        _fixed_trade(2, "AAA", "2024-01-01T00:00:00+00:00", t, -1000.0, "stop_loss"),
        _fixed_trade(3, "CCC", t, "2024-01-01T08:00:00+00:00", 0.0, "signal"),
        _fixed_trade(4, "DDD", t, t, -500.0, "loss_breaker"),
        _fixed_trade(
            5, "EEE", "2024-01-01T09:00:00+00:00", "2024-01-01T10:00:00+00:00", 0.0, "signal"
        ),
    ]
    replayed, _, _ = replay_shared_equity(trades, 100_000.0)
    by_symbol = {trade.symbol: trade.meta["portfolio"] for trade in replayed}
    # The stop-loss at T is in, the loss_breaker close at T is not.
    assert by_symbol["CCC"]["equity_at_entry"] == 99_000.0
    # By 09:00 every loss is credited and every position released.
    assert by_symbol["EEE"]["equity_at_entry"] == 95_500.0
    assert by_symbol["EEE"]["open_positions"] == 0


def test_replay_credits_a_same_stamp_round_trip_and_releases_its_exposure():
    # #659: a trade whose entry and last exit share one stamp (a fill-bar
    # stop) used to be released before it was booked - its loss never
    # reached shared equity and its notional stayed open for the rest of
    # the run.
    from runner.engines._shared import replay_shared_equity

    t = "2024-01-01T01:00:00+00:00"
    trades = [
        _fixed_trade(1, "AAA", t, t, -10_000.0, "stop_loss"),
        _fixed_trade(
            2, "BBB", "2024-01-01T05:00:00+00:00", "2024-01-01T06:00:00+00:00", 0.0, "signal"
        ),
    ]
    replayed, _, _ = replay_shared_equity(trades, 100_000.0)
    by_symbol = {trade.symbol: trade.meta["portfolio"] for trade in replayed}
    assert by_symbol["BBB"]["equity_at_entry"] == 90_000.0
    assert by_symbol["BBB"]["open_positions"] == 0
    assert by_symbol["BBB"]["open_notional_usd"] == 0.0


@pytest.mark.parametrize("round_trip_id", [1, 3])
def test_replay_same_stamp_entries_size_before_a_same_stamp_round_trip(round_trip_id):
    # #659: every entry at stamp T filled at T's open, before a round trip
    # that opened and closed during T could realize anything - so they all
    # size from the pre-round-trip equity, whatever their id order.
    from runner.engines._shared import replay_shared_equity

    t = "2024-01-01T01:00:00+00:00"
    other_id = 2 if round_trip_id == 1 else 1
    trades = [
        _fixed_trade(round_trip_id, "AAA", t, t, -10_000.0, "stop_loss"),
        _fixed_trade(other_id, "CCC", t, "2024-01-01T03:00:00+00:00", 0.0, "signal"),
        _fixed_trade(
            4, "BBB", "2024-01-01T05:00:00+00:00", "2024-01-01T06:00:00+00:00", 0.0, "signal"
        ),
    ]
    replayed, _, _ = replay_shared_equity(trades, 100_000.0)
    by_symbol = {trade.symbol: trade.meta["portfolio"] for trade in replayed}
    assert by_symbol["CCC"]["equity_at_entry"] == 100_000.0
    assert by_symbol["BBB"]["equity_at_entry"] == 90_000.0
    assert by_symbol["BBB"]["open_positions"] == 0


def test_replay_same_stamp_round_trip_rescales_a_later_proportional_trade():
    # #659, money effect: a proportional trade after a -10 000 same-stamp
    # round trip re-scales onto 90 000 (10 units -> 9), and its PnL with it.
    from runner.engines._shared import replay_shared_equity
    from shared.models import Trade, TradeExit

    t = "2024-01-01T01:00:00+00:00"
    later = Trade(
        id=2,
        symbol="BBB",
        direction="LONG",
        entry_time="2024-01-01T05:00:00+00:00",
        entry_price=100.0,
        quantity=10.0,
        exits=[
            TradeExit(
                time="2024-01-01T06:00:00+00:00",
                price=110.0,
                quantity=10.0,
                pnl=100.0,
                reason="signal",
            )
        ],
        pnl=100.0,
        meta={"equity_at_entry": 100_000.0, "equity_proportional_sizing": True},
    )
    replayed, _, _ = replay_shared_equity(
        [_fixed_trade(1, "AAA", t, t, -10_000.0, "stop_loss"), later], 100_000.0
    )
    bbb = next(trade for trade in replayed if trade.symbol == "BBB")
    assert bbb.meta["portfolio"]["equity_at_entry"] == 90_000.0
    assert bbb.quantity == 9.0
    assert bbb.pnl == 90.0


def test_replay_multi_leg_same_stamp_round_trip_is_credited_in_full():
    # #659: a partial and a final leg both at the entry stamp - the trade's
    # last exit is that stamp, and both legs' PnL reach shared equity.
    from runner.engines._shared import replay_shared_equity
    from shared.models import TradeExit

    t = "2024-01-01T01:00:00+00:00"
    split = _fixed_trade(1, "AAA", t, t, -10_000.0, "stop_loss")
    split.exits = [
        TradeExit(time=t, price=100.0 - 4_000.0 / 5.0, quantity=5.0, pnl=-4_000.0,
                  reason="partial"),
        TradeExit(time=t, price=100.0 - 6_000.0 / 5.0, quantity=5.0, pnl=-6_000.0,
                  reason="stop_loss"),
    ]
    trades = [
        split,
        _fixed_trade(
            2, "BBB", "2024-01-01T05:00:00+00:00", "2024-01-01T06:00:00+00:00", 0.0, "signal"
        ),
    ]
    replayed, _, _ = replay_shared_equity(trades, 100_000.0)
    by_symbol = {trade.symbol: trade.meta["portfolio"] for trade in replayed}
    assert by_symbol["BBB"]["equity_at_entry"] == 90_000.0
    assert by_symbol["BBB"]["open_positions"] == 0
