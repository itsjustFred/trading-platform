"""Unit tests for the live pending-entry contract parser (#527/#562).

``live_runner.pending_entries.pending_entry_spec`` is the second line of
defense behind the runner's own pre-checks: a malformed persisted or
hand-written spec must raise ``ValueError`` naming the key, never parse
into a resting order with an impossible contract.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from live_runner.pending_entries import (
    PENDING_ENTRY_BAR_OPEN_KEY,
    PENDING_ENTRY_EXPIRY_BARS_KEY,
    PENDING_ENTRY_EXPIRY_TIME_KEY,
    PENDING_ENTRY_LEVEL_KEY,
    PENDING_ENTRY_MAX_EXPIRY_BARS,
    PENDING_ENTRY_ORDER_TYPE_KEY,
    PENDING_ENTRY_ORDER_TYPES,
    is_pending_entry_signal,
    pending_cancel_targets_by_symbol,
    pending_entry_spec,
)

_BAR_OPEN = "2026-01-05T15:00:00+00:00"


def _meta(**overrides: object) -> dict[str, object]:
    meta: dict[str, object] = {
        PENDING_ENTRY_ORDER_TYPE_KEY: "stop",
        PENDING_ENTRY_LEVEL_KEY: 105.0,
    }
    meta.update(overrides)
    return meta


def test_market_signal_has_no_pending_spec() -> None:
    assert pending_entry_spec({}) is None
    assert pending_entry_spec(None) is None


def test_valid_spec_parses() -> None:
    spec = pending_entry_spec(
        _meta(
            **{
                PENDING_ENTRY_EXPIRY_BARS_KEY: 2,
                PENDING_ENTRY_BAR_OPEN_KEY: _BAR_OPEN,
                PENDING_ENTRY_EXPIRY_TIME_KEY: "2026-01-05T16:00:00+00:00",
            }
        )
    )
    assert spec is not None
    assert spec.order_type == "stop"
    assert spec.level == pytest.approx(105.0)
    assert spec.expiry_bars == 2
    assert spec.bar_open == datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
    assert spec.expiry_time == datetime(2026, 1, 5, 16, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("level", [0.0, -1.0, "0", float("nan"), float("inf"), True])
def test_zero_negative_and_non_finite_levels_are_rejected(level: object) -> None:
    """A resting trigger at or below zero (or non-finite) is not a price:
    sizing would divide by it or the broker would reject it after the
    fact — the parser refuses first."""
    with pytest.raises(ValueError, match=PENDING_ENTRY_LEVEL_KEY):
        pending_entry_spec(_meta(**{PENDING_ENTRY_LEVEL_KEY: level}))


def test_missing_level_is_rejected() -> None:
    meta = _meta()
    meta.pop(PENDING_ENTRY_LEVEL_KEY)
    with pytest.raises(ValueError, match=PENDING_ENTRY_LEVEL_KEY):
        pending_entry_spec(meta)


@pytest.mark.parametrize("bars", [0, 0.0, -1, 1.5, "two", True])
def test_expiry_bars_must_be_a_whole_number_at_least_one(bars: object) -> None:
    """``expiry_bars=0`` would expire the order on its own signal bar —
    the contract is >= 1, and the parser refuses rather than leaving it to
    the runner's position check."""
    with pytest.raises(ValueError, match=PENDING_ENTRY_EXPIRY_BARS_KEY):
        pending_entry_spec(
            _meta(
                **{
                    PENDING_ENTRY_EXPIRY_BARS_KEY: bars,
                    PENDING_ENTRY_BAR_OPEN_KEY: _BAR_OPEN,
                }
            )
        )


def test_expiry_bars_requires_bar_open() -> None:
    """Without ``pending_entry_bar_open`` the bar-count expiry cannot be
    computed at all — the order would rest with no bar-count bound."""
    with pytest.raises(ValueError, match=PENDING_ENTRY_BAR_OPEN_KEY):
        pending_entry_spec(_meta(**{PENDING_ENTRY_EXPIRY_BARS_KEY: 2}))


def test_expiry_time_alone_is_valid() -> None:
    spec = pending_entry_spec(
        _meta(**{PENDING_ENTRY_EXPIRY_TIME_KEY: "2026-01-05T16:00:00+00:00"})
    )
    assert spec is not None
    assert spec.expiry_bars is None
    assert spec.expiry_time == datetime(2026, 1, 5, 16, 0, tzinfo=timezone.utc)


def test_expiry_bars_one_is_accepted() -> None:
    """Mutation guard: ``expiry_bars < 1`` must stay strict — one bar is a
    valid expiry, zero is not."""
    spec = pending_entry_spec(
        {
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_bars": 1,
            "pending_entry_bar_open": "2026-01-05T14:00:00+00:00",
        }
    )
    assert spec is not None
    assert spec.expiry_bars == 1


def test_unknown_order_type_rejected_at_parser() -> None:
    """Mutation guard: the parser's order-type allowlist is the first line
    of defense — the gate's capability check is the second."""
    with pytest.raises(ValueError, match="pending_entry_order_type"):
        pending_entry_spec(
            {
                "pending_entry_order_type": "stop_limit",
                "pending_entry_level": 105.0,
            }
        )


def test_naive_timestamp_is_pinned_to_utc() -> None:
    """Mutation guard: a naive ISO timestamp must be read as UTC — expiry
    arithmetic downstream compares against tz-aware instants."""
    spec = pending_entry_spec(
        {
            "pending_entry_order_type": "stop",
            "pending_entry_level": 105.0,
            "pending_entry_expiry_time": "2026-01-05T15:00:00",
        }
    )
    assert spec is not None
    assert spec.expiry_time is not None
    assert spec.expiry_time.tzinfo is not None
    assert spec.expiry_time.utcoffset() == timedelta(0)


def test_non_finite_timestamp_is_rejected_as_non_finite() -> None:
    """A ``float('nan')``/``inf`` expiry value must fail with a finite-ness
    error, not be misattributed to the ISO-8601 shape check — the refusal is
    the same either way, but the message names the real defect."""
    for key in (PENDING_ENTRY_EXPIRY_TIME_KEY, PENDING_ENTRY_BAR_OPEN_KEY):
        with pytest.raises(ValueError, match="finite"):
            pending_entry_spec(_meta(**{key: float("nan")}))
        with pytest.raises(ValueError, match="finite"):
            pending_entry_spec(_meta(**{key: float("inf")}))


def _bars_meta(bars: object) -> dict[str, object]:
    return {
        "pending_entry_order_type": "stop",
        "pending_entry_level": 105.0,
        "pending_entry_expiry_bars": bars,
        "pending_entry_bar_open": "2026-01-05T14:00:00+00:00",
    }


def test_expiry_bars_at_the_cap_is_accepted_exactly() -> None:
    """The largest accepted bar count parses to that exact integer."""
    spec = pending_entry_spec(_bars_meta(PENDING_ENTRY_MAX_EXPIRY_BARS))
    assert spec is not None
    assert spec.expiry_bars == PENDING_ENTRY_MAX_EXPIRY_BARS


@pytest.mark.parametrize(
    "bars",
    [
        PENDING_ENTRY_MAX_EXPIRY_BARS + 1,
        # Above 2**53: a ``float()`` round-trip would round it to 2**53, so
        # the refusal must come from the exact integer, not a rounded one.
        9007199254740993,
        "1e400",
    ],
)
def test_expiry_bars_above_the_cap_is_rejected(bars: object) -> None:
    """#562 review BLOCK: an unbounded bar count overflows the runner's
    ``timedelta((expiry_bars + 1) * bar_seconds)`` expiry at submit time; the
    parser refuses it at the gate instead."""
    with pytest.raises(ValueError, match=PENDING_ENTRY_EXPIRY_BARS_KEY):
        pending_entry_spec(_bars_meta(bars))


def test_every_adapter_pending_entry_type_is_in_the_gate_vocabulary() -> None:
    """``adapter.pending_entry_order_types`` must spell types exactly the way
    ``PENDING_ENTRY_ORDER_TYPES`` does: the gate checks the adapter's set
    first, then ``pending_entry_spec`` parses the same string - a divergent
    spelling (``"stop_limit"``) would pass the adapter check and die inside
    the parser. The subset pin keeps the two literal sets from drifting
    apart silently (#562 review)."""
    from live_runner.alpaca_adapter import AlpacaLiveAdapter
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapters = [
        AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True),
        CTraderLiveAdapter(
            app_id="app", app_secret="secret", access_token="token", account_id="1"
        ),
    ]
    for adapter in adapters:
        assert adapter.pending_entry_order_types <= PENDING_ENTRY_ORDER_TYPES


def test_is_pending_entry_signal_routes_pending_not_market() -> None:
    """Mutation guard (#562): the routing marker decides whether a signal is
    read as a resting order at all. A broken marker silently converts every
    pending entry into a MARKET order - the whole resting-order contract
    (expiry, supersede, quote freshness, adapter capability, tick rounding)
    is bypassed, and nothing downstream would name the difference."""
    assert is_pending_entry_signal({PENDING_ENTRY_ORDER_TYPE_KEY: "stop"}) is True
    assert is_pending_entry_signal({PENDING_ENTRY_ORDER_TYPE_KEY: "limit"}) is True
    # A malformed marker is still ROUTED as pending so the parser refuses it
    # loudly; only a missing key is "not pending".
    assert is_pending_entry_signal({PENDING_ENTRY_ORDER_TYPE_KEY: ""}) is True
    assert is_pending_entry_signal({}) is False
    assert is_pending_entry_signal(None) is False


def test_pending_cancel_targets_include_the_broker_order_id() -> None:
    """Mutation guard (#562): when the broker's working list is provable, a
    pending is targeted on EITHER ref. Dropping the broker order id from the
    match leaves a pending whose signal id was lost resting through every
    sweep (kill switch, loss breaker, runner) - the broker-side id is the
    only handle the adapter still has."""
    from live_runner.ledger.store import LivePendingEntryOrder

    order = LivePendingEntryOrder(
        signal_id="sig-1",
        broker_order_id="broker-123",
        action="buy",
        symbol="AAPL",
        metadata={},
        filled_qty=0.0,
    )

    # Matched on the broker order id alone (the signal id is gone).
    assert pending_cancel_targets_by_symbol([order], {"broker-123"}) == {
        "AAPL": {"sig-1", "broker-123"}
    }
    # Matched on the signal id alone.
    assert pending_cancel_targets_by_symbol([order], {"sig-1"}) == {
        "AAPL": {"sig-1", "broker-123"}
    }
    # ...and not matched at all when neither ref is working.
    assert pending_cancel_targets_by_symbol([order], {"someone-else"}) == {}
    # Without a provable working list only rows that reached the broker are
    # targeted, by both refs.
    assert pending_cancel_targets_by_symbol([order], None) == {
        "AAPL": {"sig-1", "broker-123"}
    }


def test_pending_cancel_targets_never_match_on_an_empty_working_id() -> None:
    """Mutation guard (#562): the working-order match is built from non-empty
    ids in BOTH branches.

    An adapter whose ``working_order_ids()`` emits ``""`` would otherwise
    make every row without a broker id match the working set - each sweep
    then re-cancels a dead row every pass, and the cap that counts resting
    pendings over-counts on phantom exposure. The unacknowledged row (the
    broker ack was lost) is the shape that proves it, and it still matches on
    its signal id alone.
    """
    from live_runner.ledger.store import LivePendingEntryOrder

    order = LivePendingEntryOrder(
        signal_id="sig-1",
        broker_order_id="",
        action="buy",
        symbol="AAPL",
        metadata={},
        filled_qty=0.0,
    )

    assert pending_cancel_targets_by_symbol([order], {""}) == {}
    assert pending_cancel_targets_by_symbol([order], {"sig-1"}) == {
        "AAPL": {"sig-1"}
    }
    # A row the broker acked matches on either ref, never on the empty one.
    acked = LivePendingEntryOrder(
        signal_id="sig-1",
        broker_order_id="broker-1",
        action="buy",
        symbol="AAPL",
        metadata={},
        filled_qty=0.0,
    )
    assert pending_cancel_targets_by_symbol([acked], {"", "broker-1"}) == {
        "AAPL": {"sig-1", "broker-1"}
    }


def test_the_base_adapter_declares_no_pending_capability_by_default() -> None:
    """Mutation guard (#562, mutate #20): the empty capability default is the
    fail-closed refusal for any adapter that does not override it.

    A resting order needs the protective SL/TP a market entry gets, so an
    adapter that cannot prove that must declare nothing - which refuses
    every pending entry loudly at the gate. A permissive default (say
    ``{"stop", "limit"}``) would let a new adapter - or a shared test double -
    carry unprotected resting orders, and nothing downstream would name the
    difference. ``FakeLiveAdapter`` is the double every live test builds on,
    so it is the one that must stay empty unless a test opts in."""
    from live_runner.base_adapter import BaseLiveAdapter
    from tests.helpers.adapter import FakeLiveAdapter

    class _BareAdapter(BaseLiveAdapter):
        """A new adapter that has not thought about pending entries yet."""

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

        async def submit_order(self, signal, *, qty=None) -> str:
            return "no-op"

        async def listen_executions(self) -> None:
            return None

        async def get_balance(self) -> tuple[float, float]:
            return (0.0, 0.0)

    assert BaseLiveAdapter.pending_entry_order_types.fget(_BareAdapter()) == (
        frozenset()
    )
    assert FakeLiveAdapter().pending_entry_order_types == frozenset()
    # The two brokers name their capability explicitly, never by default.
    from live_runner.alpaca_adapter import AlpacaLiveAdapter
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    assert AlpacaLiveAdapter(
        api_key="key", secret_key="secret", paper=True
    ).pending_entry_order_types == frozenset({"limit"})
    assert CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="1"
    ).pending_entry_order_types == frozenset({"stop", "limit"})


def test_the_expiry_cap_fits_pandas_range_on_every_execution_timeframe() -> None:
    """The cap's headroom: ``(cap + 1)`` bars of the longest execution
    timeframe from a current bar open stay inside ``pd.Timestamp``'s range,
    so a longer timeframe added to the vocabulary trips this test rather than
    the runner's absolute expiry."""
    import pandas as pd

    from live_runner.signal_sources.execution_timing import timeframe_seconds
    from shared.constants import VALID_TIMEFRAMES

    durations = [timeframe_seconds(tf) for tf in VALID_TIMEFRAMES]
    longest = max(seconds for seconds in durations if seconds is not None)
    bar_open = pd.Timestamp("2026-01-05T14:00:00", tz="UTC")
    expiry = bar_open + pd.Timedelta(
        seconds=(PENDING_ENTRY_MAX_EXPIRY_BARS + 1) * longest
    )
    assert expiry < pd.Timestamp.max.tz_localize("UTC")
