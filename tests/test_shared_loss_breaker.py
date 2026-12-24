"""``shared/loss_breaker.py`` — the live/backtest shared breaker semantics (#431).

The live control plane (``live_runner/loss_breaker.py`` and the persisted
rows in ``live_runner/control_state.py``) and the backtest ``rules.loss_breaker`` rule
both run this one module, so every threshold, parser and day-key decision
here is a live-money decision: the same inputs must give the same breach
on both sides.

The live side pins most of this end-to-end (``tests/live_runner/
test_loss_breaker.py``); this file pins the pure module directly for the
inputs those tests do not reach — non-finite equity, non-positive
baselines, non-UTC timestamps and the strict parsers' refusal set.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from shared.loss_breaker import (
    DEFAULT_DAILY_LOSS_FRACTION,
    DEFAULT_MAX_DRAWDOWN_FRACTION,
    LossBreakerLimits,
    LossBreakerSeries,
    loss_breaker_baseline_usable,
    loss_breaker_breached_kinds,
    observe_loss_breaker_series,
    run_used_loss_breaker,
    strict_bool,
    strict_fraction,
    utc_day_key,
)

DAY1 = datetime(2026, 11, 20, 22, 30, tzinfo=timezone.utc)
DAY2 = datetime(2026, 11, 21, 2, 30, tzinfo=timezone.utc)

#: A 10 M $ equity series crossing the UTC midnight boundary between DAY1
#: and DAY2, with a peak never above the open.
_DAY1_OPEN = 100_000.0
_DAY1_CLOSE = 97_000.0
_DAY2_CLOSE = 96_000.0


def _limits(
    *, daily: float = 0.05, drawdown: float = 0.20, enabled: bool = True
) -> LossBreakerLimits:
    return LossBreakerLimits(
        enabled=enabled,
        daily_loss_fraction=daily,
        max_drawdown_fraction=drawdown,
    )


def _series(*, day_start: float, peak: float, last: float | None) -> LossBreakerSeries:
    return LossBreakerSeries(
        utc_day="2026-11-20",
        day_start_equity=day_start,
        peak_equity=peak,
        last_equity=last,
    )


# ─── Thresholds ──────────────────────────────────────────────────────────────


def test_defaults_are_the_maintainer_thresholds():
    # 5 % daily, 20 % drawdown: the values live's env/settings resolution
    # falls back to, and the values ``rules.loss_breaker`` must reproduce.
    assert DEFAULT_DAILY_LOSS_FRACTION == 0.05
    assert DEFAULT_MAX_DRAWDOWN_FRACTION == 0.20


def test_breach_at_the_threshold_counts():
    # Live's ``>=``: a loss of exactly the fraction is a breach, not the
    # last surviving observation. A boundary off-by-one here would let a
    # run that loses exactly its limit keep trading.
    state = _series(day_start=100_000.0, peak=100_000.0, last=95_000.0)
    assert loss_breaker_breached_kinds(state, _limits()) == ["daily"]
    assert loss_breaker_breached_kinds(state, _limits(daily=0.05, drawdown=0.05)) == [
        "daily",
        "drawdown",
    ]


def test_just_under_the_threshold_does_not_breach():
    state = _series(day_start=100_000.0, peak=100_000.0, last=95_000.01)
    assert loss_breaker_breached_kinds(state, _limits()) == []


def test_a_latched_kind_stays_breached_after_equity_recovered():
    # The latch is the point of the breaker: equity climbing back over the
    # baseline must not re-open entries until the kind's own reset.
    state = _series(
        day_start=100_000.0, peak=100_000.0, last=110_000.0
    )
    state.daily_breached = True
    assert loss_breaker_breached_kinds(state, _limits()) == ["daily"]
    state.daily_breached = False
    assert loss_breaker_breached_kinds(state, _limits()) == []


def test_kinds_latch_independently():
    state = _series(day_start=100_000.0, peak=100_000.0, last=94_000.0)
    assert loss_breaker_breached_kinds(state, _limits()) == ["daily"]
    state.drawdown_breached = True
    assert loss_breaker_breached_kinds(state, _limits()) == ["daily", "drawdown"]


# ─── Fail-closed guards ──────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_observe_refuses_non_finite_equity(bad):
    # A NaN observation would silently poison every later breach test
    # (NaN makes every comparison False), so the observation must refuse.
    with pytest.raises(ValueError, match="must be finite"):
        observe_loss_breaker_series(None, bad, DAY1)


def test_first_observation_seeds_its_own_baselines():
    state = observe_loss_breaker_series(None, 100_000.0, DAY1)
    assert state.utc_day == "2026-11-20"
    assert state.day_start_equity == 100_000.0
    assert state.peak_equity == 100_000.0
    assert state.last_equity == 100_000.0
    assert state.daily_breached is False
    assert state.drawdown_breached is False
    # A seeded baseline cannot itself be a breach — live's first poll never
    # trips a brand-new scope.
    assert loss_breaker_breached_kinds(state, _limits()) == []


def test_utc_rollover_re_bases_to_the_last_pre_boundary_equity():
    # The new day's baseline is the equity last seen BEFORE midnight: an
    # overnight gap is a loss of the new day, not its starting capital.
    state = observe_loss_breaker_series(None, _DAY1_OPEN, DAY1)
    state = observe_loss_breaker_series(state, _DAY1_CLOSE, DAY1 + timedelta(hours=1))
    assert state.utc_day == "2026-11-20"
    assert state.day_start_equity == _DAY1_OPEN

    # Both kinds latched on the last day-1 bar: the daily latch clears at the
    # boundary, the drawdown latch survives it (only the operator's explicit
    # ``reset-drawdown`` clears that one, which a backtest never performs).
    state.daily_breached = True
    state.drawdown_breached = True
    state = observe_loss_breaker_series(state, _DAY2_CLOSE, DAY2)
    assert state.utc_day == "2026-11-21"
    assert state.day_start_equity == _DAY1_CLOSE
    assert state.peak_equity == _DAY1_OPEN
    assert state.last_equity == _DAY2_CLOSE
    assert state.daily_breached is False
    assert state.drawdown_breached is True
    # A further observation inside the new day clears nothing: the latch a
    # kind earned on day 1 is gone, one it never earned does not appear.
    state = observe_loss_breaker_series(state, _DAY2_CLOSE, DAY2 + timedelta(hours=1))
    assert state.daily_breached is False
    assert state.drawdown_breached is True


def test_peak_equity_only_rises():
    state = observe_loss_breaker_series(None, 100_000.0, DAY1)
    state = observe_loss_breaker_series(state, 120_000.0, DAY1 + timedelta(hours=1))
    state = observe_loss_breaker_series(state, 80_000.0, DAY1 + timedelta(hours=2))
    assert state.peak_equity == 120_000.0
    assert state.last_equity == 80_000.0


def test_baseline_usable_rejects_a_non_positive_baseline():
    # Live treats a non-positive baseline as an unreadable state and refuses
    # entries; reading it as usable would divide by zero (or by a negative
    # baseline, which turns a loss into a "gain").
    assert loss_breaker_baseline_usable(
        _series(day_start=100_000.0, peak=100_000.0, last=100_000.0)
    )
    assert not loss_breaker_baseline_usable(
        _series(day_start=0.0, peak=100_000.0, last=100_000.0)
    )
    assert not loss_breaker_baseline_usable(
        _series(day_start=100_000.0, peak=0.0, last=100_000.0)
    )
    assert not loss_breaker_baseline_usable(
        _series(day_start=-1.0, peak=-1.0, last=100_000.0)
    )


@pytest.mark.parametrize(
    "last_equity",
    [None, float("nan"), float("inf")],
    ids=["unset", "nan", "inf"],
)
def test_breached_kinds_fails_closed_when_last_equity_is_unreadable(last_equity):
    # ``observe`` always writes a finite ``last_equity``, so every case here
    # is unreachable through live and backtest — pin that each reads as a
    # TOTAL loss (both kinds breached), never as "no loss", so a hand-built
    # or legacy series cannot silently disarm the breaker. NaN matters most:
    # ``NaN >= limit`` is False, so the naive comparison would allow every
    # entry through a breaker whose equity could not be read.
    state = _series(day_start=100_000.0, peak=100_000.0, last=last_equity)
    assert loss_breaker_breached_kinds(state, _limits()) == ["daily", "drawdown"]


# ─── Day key ─────────────────────────────────────────────────────────────────


def test_utc_day_key_reads_the_utc_day_of_an_aware_timestamp():
    # 23:00 on the US East coast is already the next UTC day: the daily
    # breaker's reset boundary follows UTC, not the broker's wall clock.
    eastern = timezone(timedelta(hours=-5))
    assert utc_day_key(datetime(2026, 11, 20, 23, 0, tzinfo=eastern)) == "2026-11-21"
    assert utc_day_key(datetime(2026, 11, 20, 18, 0, tzinfo=eastern)) == "2026-11-20"
    assert utc_day_key(datetime(2026, 11, 21, 2, 30, tzinfo=timezone.utc)) == "2026-11-21"


def test_utc_day_key_treats_a_naive_timestamp_as_utc():
    # SQLite and the persisted breaker rows store naive UTC wall time; a
    # naive observation must map to its own date, never to local time.
    assert utc_day_key(datetime(2026, 11, 20, 23, 30)) == "2026-11-20"  # noqa: DTZ001
    assert utc_day_key(datetime(2026, 11, 21, 0, 5)) == "2026-11-21"  # noqa: DTZ001


# ─── Config parsers ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [0.05, "0.05", " 0.05 ", 5e-2])
def test_strict_fraction_accepts_a_fraction_of_equity(value):
    assert strict_fraction(value, field_name="daily_loss_fraction") == pytest.approx(
        0.05
    )


@pytest.mark.parametrize("value", [1, "1", 1.0, "1.0"])
def test_strict_fraction_accepts_the_closed_upper_bound(value):
    # (0, 1]: 1.0 is a legal "lose everything" limit and must not be refused.
    assert strict_fraction(value, field_name="daily_loss_fraction") == 1.0


@pytest.mark.parametrize(
    "value",
    [0, "0", 0.0, -0.1, "-0.1", 1.5, "1.5", 2, "nan", "inf", "-inf", "abc", "", None],
)
def test_strict_fraction_refuses_anything_outside_the_open_unit_interval(value):
    # A refused threshold is a refused trade, never a silently defaulted one:
    # ``0`` in particular would disable the breaker without saying so, and a
    # percent-denominated ``5`` would be a 100x error.
    with pytest.raises(ValueError, match=r"daily_loss_fraction must be"):
        strict_fraction(value, field_name="daily_loss_fraction")


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("true", True),
        ("false", False),
        ("TRUE", True),
        ("False", False),
    ],
)
def test_strict_bool_accepts_only_an_explicit_boolean(value, expected):
    assert strict_bool(value, field_name="loss_breaker_enabled") is expected


@pytest.mark.parametrize(
    "value",
    [
        2,
        -1,
        "1",
        "0",
        "yes",
        "no",
        "on",
        "off",
        "y",
        "n",
        "maybe",
        "",
        None,
        1.0,
    ],
)
def test_strict_bool_refuses_env_style_and_loose_tokens(value):
    # Deployment ``settings`` go through the STRICT parser: unlike the
    # ``LOSS_BREAKER_*`` env overlay (which accepts ``yes``/``on``), a
    # hand-written setting must spell ``true``/``false`` or be refused —
    # a token this module invents an interpretation for is how a breaker
    # gets silently disarmed.
    with pytest.raises(ValueError, match="must be boolean"):
        strict_bool(value, field_name="loss_breaker_enabled")


def test_observe_series_is_in_place_and_returns_the_same_state():
    # Both callers rely on the returned state being the mutated one: live
    # re-reads it as the row, the backtest stores it as ``self``'s series.
    state = LossBreakerSeries(
        utc_day="2026-11-20",
        day_start_equity=100_000.0,
        peak_equity=100_000.0,
    )
    returned = observe_loss_breaker_series(state, 99_000.0, DAY1)
    assert returned is state
    assert state.peak_equity == 100_000.0
    assert math.isfinite(state.last_equity)


@pytest.mark.parametrize(
    ("meta_data", "used"),
    [
        ({}, False),
        ({"rules": None, "rules_config": {}}, False),
        ({"rules": {"loss_breaker": {}}, "rules_config": {"loss_breaker": None}}, False),
        ({"rules_config": {"loss_breaker": {"enabled": False}}}, False),
        # The configured block's default is on, so an empty one ran the breaker.
        ({"rules_config": {"loss_breaker": {}}}, True),
        ({"rules": {"loss_breaker": {"A": {"enabled": False}, "account": {"enabled": True}}}}, True),
        # One enabled entry settles it, whatever else is broken.
        ({"rules": "garbage", "rules_config": {"loss_breaker": {"enabled": True}}}, True),
    ],
)
def test_run_used_loss_breaker_reads_both_rule_blocks(meta_data, used) -> None:
    assert run_used_loss_breaker(meta_data) is used


@pytest.mark.parametrize(
    "meta_data",
    [
        None,
        {"rules": "garbage"},
        {"rules_config": []},
        {"rules": {"loss_breaker": ["A"]}},
        {"rules": {"loss_breaker": {"A": 1}}},
        {"rules_config": {"loss_breaker": {"enabled": "maybe"}}},
        {"rules": "garbage", "rules_config": {"loss_breaker": {"enabled": False}}},
    ],
)
def test_run_used_loss_breaker_refuses_to_guess(meta_data) -> None:
    with pytest.raises(ValueError, match="must be"):
        run_used_loss_breaker(meta_data)
