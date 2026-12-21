"""Direct tests for the pure functions extracted from the cTrader scan (#539).

``live_runner.reconciliation.ctrader_scan`` keeps the broker-close scan's
state-free range math as module-level functions, and the payload field
readers shared with the adapter's stream path live in the leaf module
``live_runner.ctrader_payload``; both take explicit inputs so they can be
exercised with fixed inputs - no adapter, client or database. The mixin
methods are thin wrappers; the characterization tests in
``tests/fakes/test_ctrader_reconcile_scan.py`` and
``tests/test_live_ctrader_broker_close_fills.py`` pin the wired behaviour.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from live_runner import ctrader_payload as payload
from live_runner.reconciliation import ctrader_scan as scan
from shared.money import MoneyParseError

DAY_MS = 24 * 60 * 60 * 1000
WEEK_MS = scan.BROKER_CLOSE_RECONCILE_WINDOW_MS
OVERLAP_MS = scan.BROKER_CLOSE_SCAN_CURSOR_OVERLAP_MS
RETRY_MARGIN_MS = scan.BROKER_CLOSE_FLAGGED_RETRY_MARGIN_MS


def _deal(**fields: Any) -> Any:
    return SimpleNamespace(**fields)


# ─── merge_scan_ranges ────────────────────────────────────────────────────────


def test_merge_scan_ranges_empty_input() -> None:
    assert scan.merge_scan_ranges([]) == []


def test_merge_scan_ranges_drops_invalid_and_merges_overlap() -> None:
    ranges = [
        [30, 40],
        [0, 10],
        [5, 15],  # overlaps [0, 10]
        [20, 20],  # empty: dropped
        [25, 20],  # inverted: dropped
        [40, 50],  # abuts [30, 40]: merges too
    ]
    assert scan.merge_scan_ranges(ranges) == [[0, 15], [30, 50]]


def test_merge_scan_ranges_merges_adjacent_ranges() -> None:
    """``[from, to)`` ranges that abut merge: ``start <= last_end`` is inclusive
    on the shared edge, so a deal exactly on the boundary is covered once."""
    assert scan.merge_scan_ranges([[0, 10], [10, 20]]) == [[0, 20]]


def test_merge_scan_ranges_week_sized_windows_merge_when_adjacent() -> None:
    """Two back-to-back 7-day scan windows collapse into one pending range."""
    assert scan.merge_scan_ranges([[0, WEEK_MS], [WEEK_MS, 2 * WEEK_MS]]) == [
        [0, 2 * WEEK_MS]
    ]


def test_merge_scan_ranges_disjoint_week_windows_stay_separate() -> None:
    gap = 1000
    assert scan.merge_scan_ranges(
        [[0, WEEK_MS], [WEEK_MS + gap, 2 * WEEK_MS + gap]]
    ) == [[0, WEEK_MS], [WEEK_MS + gap, 2 * WEEK_MS + gap]]


def test_merge_scan_ranges_one_ms_gap_stays_separate() -> None:
    """The other side of the adjacency boundary: ``[from, to)`` ranges one
    millisecond apart must NOT merge - only shared-edge abutment does."""
    assert scan.merge_scan_ranges([[0, 10], [11, 20]]) == [[0, 10], [11, 20]]


def test_merge_scan_ranges_nested_range_absorbed() -> None:
    assert scan.merge_scan_ranges([[0, 100], [10, 20], [90, 110]]) == [[0, 110]]


# ─── broker_close_flagged_retry_windows ─────────────────────────────────────


def _flag_entry(detail: Any, created_at: Any = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"detail": detail}
    if created_at is not None:
        entry["created_at"] = created_at
    return entry


def test_flagged_retry_windows_retryable_cause_with_timestamp() -> None:
    ts = 1_700_000_000_000
    windows = scan.broker_close_flagged_retry_windows(
        [
            _flag_entry(
                {
                    "cause": "position_orders_unreadable",
                    "deal_id": 42,
                    "deal_timestamp_ms": ts,
                }
            )
        ]
    )
    assert windows == [(42, [ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS])]


def test_flagged_retry_windows_skips_non_retryable_and_unusable() -> None:
    ts = 1_700_000_000_000
    entries = [
        # deterministic cause: never retried
        _flag_entry({"cause": "ambiguous_parent", "deal_id": 1, "deal_timestamp_ms": ts}),
        # detail not a dict
        _flag_entry("not-a-dict"),
        {"detail": None},
        # retryable cause but no timestamp anywhere
        _flag_entry({"cause": "record_refused", "deal_id": 2}),
        # bad timestamp values
        _flag_entry({"cause": "no_opening_order", "deal_id": 3, "deal_timestamp_ms": "x"}),
    ]
    assert scan.broker_close_flagged_retry_windows(entries) == []


def test_flagged_retry_windows_falls_back_to_created_at() -> None:
    created = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    ts_ms = int(created.timestamp() * 1000)
    windows = scan.broker_close_flagged_retry_windows(
        [
            _flag_entry(
                {"cause": "record_refused", "deal_id": 7},
                created_at=created,
            )
        ]
    )
    assert windows == [(7, [ts_ms - RETRY_MARGIN_MS, ts_ms + RETRY_MARGIN_MS])]


def test_flagged_retry_windows_naive_created_at_is_read_as_utc(
    monkeypatch,
) -> None:
    """``LiveControlAuditModel.created_at`` comes back naive; it must be read
    as UTC, not local time. Run under a non-UTC TZ so dropping the
    ``replace(tzinfo=utc)`` changes the answer."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        created = datetime(2024, 1, 2, 3, 4, 5)  # noqa: DTZ001 - naive, as the audit row returns
        ts_ms = int(created.replace(tzinfo=timezone.utc).timestamp() * 1000)
        windows = scan.broker_close_flagged_retry_windows(
            [
                _flag_entry(
                    {"cause": "record_refused", "deal_id": 7},
                    created_at=created,
                )
            ]
        )
        assert windows == [(7, [ts_ms - RETRY_MARGIN_MS, ts_ms + RETRY_MARGIN_MS])]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_flagged_retry_windows_bad_deal_id_still_windows() -> None:
    ts = 1_700_000_000_000
    windows = scan.broker_close_flagged_retry_windows(
        [
            _flag_entry(
                {"cause": "no_opening_order", "deal_id": "junk", "deal_timestamp_ms": ts}
            )
        ]
    )
    assert windows == [(0, [ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS])]


# ─── broker_close_scan_pending_ranges ────────────────────────────────────────

FLOOR = 1_000_000
NOW = FLOOR + 10 * DAY_MS


def test_pending_ranges_no_cursor_scans_whole_band() -> None:
    assert scan.broker_close_scan_pending_ranges(
        None, [], set(), floor_ms=FLOOR, now_ms=NOW
    ) == [[FLOOR, NOW]]
    assert scan.broker_close_scan_pending_ranges(
        {}, [], set(), floor_ms=FLOOR, now_ms=NOW
    ) == [[FLOOR, NOW]]


def test_pending_ranges_cursor_at_now_leaves_nothing() -> None:
    """A cursor whose top is ``now`` and whose floor is not below the scan
    floor has nothing left to cover."""
    state = {"top_ms": NOW, "floor_ms": FLOOR, "pending": []}
    assert (
        scan.broker_close_scan_pending_ranges(
            state, [], set(), floor_ms=FLOOR, now_ms=NOW
        )
        == []
    )


def test_pending_ranges_fresh_gap_overlaps_below_covered_top() -> None:
    top = NOW - DAY_MS
    state = {"top_ms": top, "floor_ms": FLOOR, "pending": []}
    ranges = scan.broker_close_scan_pending_ranges(
        state, [], set(), floor_ms=FLOOR, now_ms=NOW
    )
    assert ranges == [[top - OVERLAP_MS, NOW]]


def test_pending_ranges_moved_floor_reopens_band() -> None:
    top = NOW - DAY_MS
    old_floor = FLOOR + 2 * DAY_MS
    state = {"top_ms": top, "floor_ms": old_floor, "pending": []}
    ranges = scan.broker_close_scan_pending_ranges(
        state, [], set(), floor_ms=FLOOR, now_ms=NOW
    )
    # newest first: the fresh gap sorts ahead of the reopened floor band
    assert ranges == [
        [top - OVERLAP_MS, NOW],
        [FLOOR, old_floor],
    ]


def test_pending_ranges_floorless_cursor_rescans_below_top() -> None:
    top = NOW - DAY_MS
    state = {"top_ms": top, "pending": []}
    ranges = scan.broker_close_scan_pending_ranges(
        state, [], set(), floor_ms=FLOOR, now_ms=NOW
    )
    # the rescan band [floor, top] and the overlapped fresh gap
    # [top - OVERLAP, now] overlap, so they merge into the full band
    assert ranges == [[FLOOR, NOW]]


def test_pending_ranges_unparseable_cursor_falls_back_to_full_scan() -> None:
    state = {"top_ms": "junk", "floor_ms": object(), "pending": []}
    assert scan.broker_close_scan_pending_ranges(
        state, [], set(), floor_ms=FLOOR, now_ms=NOW
    ) == [[FLOOR, NOW]]


def test_pending_ranges_stored_pending_clamped_and_merged() -> None:
    state = {
        "top_ms": NOW,
        "floor_ms": FLOOR,
        "pending": [
            [FLOOR - 5000, NOW + 5000],  # clamped to [floor, now]
            ["junk", 1],  # dropped
            [NOW - 100, "bad"],  # dropped
            [10, 20, 30],  # wrong length: dropped
            "not-a-list",
        ],
    }
    ranges = scan.broker_close_scan_pending_ranges(
        state, [], set(), floor_ms=FLOOR, now_ms=NOW
    )
    assert ranges == [[FLOOR, NOW]]


def test_pending_ranges_flagged_windows_booked_deal_skipped() -> None:
    ts = NOW - DAY_MS
    flagged = [(555, [ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS])]
    state = {"top_ms": NOW, "floor_ms": FLOOR, "pending": []}
    # booked: the retry window is stale bookkeeping, not re-queued
    assert (
        scan.broker_close_scan_pending_ranges(
            state, flagged, {555}, floor_ms=FLOOR, now_ms=NOW
        )
        == []
    )
    # unbooked: re-queued even though the cursor says covered
    assert scan.broker_close_scan_pending_ranges(
        state, flagged, set(), floor_ms=FLOOR, now_ms=NOW
    ) == [[ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS]]


def test_pending_ranges_flagged_window_without_deal_id_always_requeued() -> None:
    ts = NOW - DAY_MS
    flagged = [(0, [ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS])]
    state = {"top_ms": NOW, "floor_ms": FLOOR, "pending": []}
    ranges = scan.broker_close_scan_pending_ranges(
        state, flagged, {0}, floor_ms=FLOOR, now_ms=NOW
    )
    assert ranges == [[ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS]]


def test_pending_ranges_result_sorted_newest_first() -> None:
    state = {
        "top_ms": NOW - 5 * DAY_MS,
        "floor_ms": FLOOR,
        "pending": [[FLOOR, FLOOR + DAY_MS]],
    }
    ranges = scan.broker_close_scan_pending_ranges(
        state, [], set(), floor_ms=FLOOR, now_ms=NOW
    )
    ends = [pair[1] for pair in ranges]
    assert ends == sorted(ends, reverse=True)
    # the stored pending range merged with nothing else stays, sorted last
    assert [FLOOR, FLOOR + DAY_MS] in ranges


# ─── broker_close_deal_retry_ranges ──────────────────────────────────────────

def _ts(deal: Any) -> int:
    return payload.resolve_execution_timestamp_ms(order=None, deal=deal)


def test_deal_retry_ranges_timestamped_deal_gets_margin_window() -> None:
    ts = 1_700_000_000_000
    deal = _deal(executionTimestamp=ts, utcLastUpdateTimestamp=0)
    assert scan.broker_close_deal_retry_ranges(
        [deal], {}, _ts, floor_ms=FLOOR, now_ms=NOW
    ) == [[ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS]]


def test_deal_retry_ranges_falls_back_to_scan_window_then_band() -> None:
    scan_window = [FLOOR + 100, FLOOR + 200]
    untimestamped = _deal(executionTimestamp=0, utcLastUpdateTimestamp=0)
    unknown = _deal()
    ranges = scan.broker_close_deal_retry_ranges(
        [untimestamped, unknown],
        {id(untimestamped): scan_window},
        _ts,
        floor_ms=FLOOR,
        now_ms=NOW,
    )
    # the scanned range is copied, not aliased
    assert ranges == [scan_window, [FLOOR, NOW]]
    assert ranges[0] is not scan_window


def test_deal_retry_ranges_empty_subset() -> None:
    assert (
        scan.broker_close_deal_retry_ranges([], {}, _ts, floor_ms=FLOOR, now_ms=NOW)
        == []
    )


# ─── payload field resolution ────────────────────────────────────────────────


def test_resolve_execution_price_deal_wins_over_order() -> None:
    order = _deal(executionPrice=9.0)
    deal = _deal(executionPrice=1.5)
    assert payload.resolve_execution_price(order=order, deal=deal) == 1.5
    assert payload.resolve_execution_price(order=order, deal=None) == 9.0
    assert payload.resolve_execution_price(order=None, deal=None) == 0.0


def test_resolve_execution_price_rejects_non_positive_and_nan() -> None:
    for bad in (0.0, -1.0, math.nan, math.inf, "junk"):
        deal = _deal(executionPrice=bad)
        assert payload.resolve_execution_price(order=None, deal=deal) == 0.0
        assert payload.resolve_execution_price(order=_deal(executionPrice=bad), deal=None) == 0.0
    # a bad deal price falls through to a good order price
    deal = _deal(executionPrice=0.0)
    order = _deal(executionPrice=2.5)
    assert payload.resolve_execution_price(order=order, deal=deal) == 2.5


def test_execution_price_presence_three_states() -> None:
    assert payload.execution_price_presence(order=None, deal=None) == "absent"
    assert (
        payload.execution_price_presence(order=None, deal=_deal(executionPrice=1.0))
        == "observed"
    )
    assert (
        payload.execution_price_presence(order=None, deal=_deal(executionPrice=0.0))
        == "sent_bad"
    )
    assert (
        payload.execution_price_presence(order=None, deal=_deal(executionPrice=-3.0))
        == "sent_bad"
    )
    assert (
        payload.execution_price_presence(order=None, deal=_deal(executionPrice=math.nan))
        == "sent_bad"
    )
    # deal checked before order: a bad deal price is sent_bad even when the
    # order carries a good one
    deal = _deal(executionPrice=0.0)
    order = _deal(executionPrice=2.0)
    assert payload.execution_price_presence(order=order, deal=deal) == "sent_bad"


def test_execution_price_presence_hasfield_false_is_absent() -> None:
    class _Payload:
        executionPrice = 0.0

        def HasField(self, name: str) -> bool:
            return False

    assert payload.execution_price_presence(order=None, deal=_Payload()) == "absent"

    class _RaisingHasField:
        executionPrice = 1.0

        def HasField(self, name: str) -> bool:
            raise ValueError("no such field")

    assert payload.execution_price_presence(order=None, deal=_RaisingHasField()) == "absent"


def test_resolve_filled_volume_deal_attributes_then_order() -> None:
    assert payload.resolve_filled_volume(order=None, deal=None) == 0.0
    assert (
        payload.resolve_filled_volume(order=None, deal=_deal(filledVolume=100.0)) == 100.0
    )
    # ``volume`` is the fallback attribute on a deal
    assert payload.resolve_filled_volume(order=None, deal=_deal(volume=50.0)) == 50.0
    # filledVolume wins over volume when both are present and positive
    deal = _deal(filledVolume=0.0, volume=50.0)
    assert payload.resolve_filled_volume(order=None, deal=deal) == 50.0
    # order.executedVolume is the last resort
    order = _deal(executedVolume=7.0)
    assert payload.resolve_filled_volume(order=order, deal=None) == 7.0
    assert payload.resolve_filled_volume(order=order, deal=_deal()) == 7.0
    # non-positive and NaN volumes are unreadable, not evidence
    assert payload.resolve_filled_volume(order=None, deal=_deal(filledVolume=-1.0)) == 0.0
    assert payload.resolve_filled_volume(order=None, deal=_deal(filledVolume=math.nan)) == 0.0


def test_resolve_execution_timestamp_ms_precedence() -> None:
    assert payload.resolve_execution_timestamp_ms(order=None, deal=None) == 0
    deal = _deal(executionTimestamp=111.0, utcLastUpdateTimestamp=222.0)
    assert payload.resolve_execution_timestamp_ms(order=None, deal=deal) == 111
    deal = _deal(executionTimestamp=0.0, utcLastUpdateTimestamp=222.0)
    assert payload.resolve_execution_timestamp_ms(order=None, deal=deal) == 222
    order = _deal(utcLastUpdateTimestamp=333.0)
    assert payload.resolve_execution_timestamp_ms(order=order, deal=_deal()) == 333
    assert payload.resolve_execution_timestamp_ms(order=order, deal=None) == 333


def test_resolve_execution_timestamp_ms_skips_a_non_finite_timestamp() -> None:
    """#611: ``int(inf)`` raises OverflowError. A non-finite timestamp is
    unreadable like a missing one: the next source is tried, else 0."""
    deal = _deal(executionTimestamp=math.inf, utcLastUpdateTimestamp=222.0)
    assert payload.resolve_execution_timestamp_ms(order=None, deal=deal) == 222
    deal = _deal(executionTimestamp=math.inf, utcLastUpdateTimestamp=math.inf)
    assert payload.resolve_execution_timestamp_ms(order=None, deal=deal) == 0
    order = _deal(utcLastUpdateTimestamp=math.inf)
    assert payload.resolve_execution_timestamp_ms(order=order, deal=None) == 0
    deal = _deal(executionTimestamp=math.nan, utcLastUpdateTimestamp=222.0)
    assert payload.resolve_execution_timestamp_ms(order=None, deal=deal) == 222


def test_resolve_order_cumulative_volume() -> None:
    assert payload.resolve_order_cumulative_volume(None) == 0.0
    assert payload.resolve_order_cumulative_volume(_deal()) == 0.0
    assert payload.resolve_order_cumulative_volume(_deal(executedVolume=12.5)) == 12.5
    assert payload.resolve_order_cumulative_volume(_deal(executedVolume=0.0)) == 0.0
    assert payload.resolve_order_cumulative_volume(_deal(executedVolume=-2.0)) == 0.0
    assert payload.resolve_order_cumulative_volume(_deal(executedVolume=math.nan)) == 0.0


# ─── an unreadable volume is an error, not "nothing filled" (#721) ───────────
#
# ``_to_float(..., default=0.0)`` mapped a present-but-unparseable volume onto 0.0, which every
# caller reads as "no fill" / "no cumulative cap". Absence keeps its documented meaning (the
# protobuf default, ``0``); only a value the broker *sent* and we cannot read raises.


@pytest.mark.parametrize("bad", ["junk", "", [1.0], object(), True])
def test_resolve_filled_volume_raises_on_an_unparseable_deal_volume(bad: Any) -> None:
    with pytest.raises(MoneyParseError):
        payload.resolve_filled_volume(order=None, deal=_deal(filledVolume=bad))
    # ``volume`` is read when ``filledVolume`` is not positive: garbage there raises too,
    with pytest.raises(MoneyParseError):
        payload.resolve_filled_volume(order=None, deal=_deal(filledVolume=0.0, volume=bad))


def test_resolve_filled_volume_does_not_fall_through_a_garbage_source() -> None:
    """A garbage deal volume must not be papered over by the order's executedVolume: the
    deal's own slice is unknown, and the order's cumulative is a different quantity."""
    with pytest.raises(MoneyParseError):
        payload.resolve_filled_volume(
            order=_deal(executedVolume=7.0), deal=_deal(filledVolume="junk")
        )


def test_resolve_filled_volume_raises_on_an_unparseable_order_executed_volume() -> None:
    with pytest.raises(MoneyParseError):
        payload.resolve_filled_volume(order=_deal(executedVolume="junk"), deal=None)


def test_resolve_filled_volume_treats_an_absent_attribute_as_nothing_stated() -> None:
    assert payload.resolve_filled_volume(order=_deal(executedVolume=None), deal=_deal()) == 0.0
    assert payload.resolve_filled_volume(order=_deal(), deal=_deal(filledVolume=None)) == 0.0


@pytest.mark.parametrize("bad", ["junk", "", [1.0], True])
def test_resolve_order_cumulative_volume_raises_on_an_unparseable_value(bad: Any) -> None:
    with pytest.raises(MoneyParseError):
        payload.resolve_order_cumulative_volume(_deal(executedVolume=bad))


def test_resolve_order_cumulative_volume_treats_none_as_nothing_stated() -> None:
    assert payload.resolve_order_cumulative_volume(_deal(executedVolume=None)) == 0.0


def test_unparseable_execution_price_is_sent_bad_never_observed() -> None:
    """Price keeps the documented three-state answer rather than raising: 0.0 plus
    ``sent_bad`` says "the broker sent a price we cannot use", and refusing the row would
    drop ``filled_qty`` (a fill the database never saw is how a duplicate order gets
    submitted). It is never ``observed``."""
    for bad in ("junk", "", [1.0], object()):
        deal = _deal(executionPrice=bad)
        assert payload.resolve_execution_price(order=None, deal=deal) == 0.0
        assert payload.execution_price_presence(order=None, deal=deal) == "sent_bad"
    # a garbage deal price still falls through to a readable order price, flagged sent_bad
    deal = _deal(executionPrice="junk")
    order = _deal(executionPrice=2.5)
    assert payload.resolve_execution_price(order=order, deal=deal) == 2.5
    assert payload.execution_price_presence(order=order, deal=deal) == "sent_bad"


@pytest.mark.parametrize("flag", [True, False])
def test_a_boolean_is_never_a_price_or_a_timestamp(flag: bool) -> None:
    """``float(True)`` is 1.0, which read as an ``observed`` price of 1.0 and a 1 ms
    timestamp. The repo's one boolean rule (``shared.money.is_bool_value``) applies here too."""
    deal = _deal(executionPrice=flag, executionTimestamp=flag, utcLastUpdateTimestamp=222.0)
    assert payload.resolve_execution_price(order=None, deal=deal) == 0.0
    assert payload.execution_price_presence(order=None, deal=deal) == "sent_bad"
    assert payload.resolve_execution_timestamp_ms(order=None, deal=deal) == 222
    assert payload.read_usable_float(flag) is None


def test_unparseable_timestamp_is_unreadable_like_a_missing_one() -> None:
    deal = _deal(executionTimestamp="junk", utcLastUpdateTimestamp=222.0)
    assert payload.resolve_execution_timestamp_ms(order=None, deal=deal) == 222
    unreadable = _deal(executionTimestamp="x")
    assert payload.resolve_execution_timestamp_ms(order=None, deal=unreadable) == 0


# ─── single entry point (#539 pre-mortem) ────────────────────────────────────


def test_adapter_entry_points_resolve_identically_to_the_module_functions() -> None:
    """The adapter's ``_resolve_*`` staticmethods delegate to
    ``ctrader_payload`` and BOTH the stream path and the scan dispatch
    through them (``self._resolve_*``), so pin that the public entry point
    and the module function can never drift into two rules for the same
    payload."""
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    payloads: list[tuple[Any | None, Any | None]] = [
        (None, None),
        (_deal(executionPrice=1.5), _deal(filledVolume=10.0, executionTimestamp=100.0)),
        (_deal(executionPrice=0.0), _deal(filledVolume=0.0, volume=5.0)),
        (_deal(executionPrice=-1.0, executedVolume=3.0, utcLastUpdateTimestamp=200.0), None),
        (_deal(executionPrice=math.nan), _deal(executionTimestamp=math.nan)),
        (None, _deal(filledVolume=math.nan, executionTimestamp=0.0)),
    ]
    for order, deal in payloads:
        assert CTraderLiveAdapter._resolve_execution_price(
            order=order, deal=deal
        ) == payload.resolve_execution_price(order=order, deal=deal)
        assert CTraderLiveAdapter._execution_price_presence(
            order=order, deal=deal
        ) == payload.execution_price_presence(order=order, deal=deal)
        assert CTraderLiveAdapter._resolve_filled_volume(
            order=order, deal=deal
        ) == payload.resolve_filled_volume(order=order, deal=deal)
        assert CTraderLiveAdapter._resolve_execution_timestamp_ms(
            order=order, deal=deal
        ) == payload.resolve_execution_timestamp_ms(order=order, deal=deal)
        assert CTraderLiveAdapter._resolve_order_cumulative_volume(
            order
        ) == payload.resolve_order_cumulative_volume(order)


def test_scan_retry_ranges_dispatch_through_the_adapter_member() -> None:
    """Patching ``adapter._resolve_execution_timestamp_ms`` must steer the
    scan's retry windows - the single dispatch point the extraction kept."""
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    ts = 1_700_000_000_000

    def _fixed_ts(**_kwargs: Any) -> int:
        return ts

    adapter._resolve_execution_timestamp_ms = _fixed_ts
    deal = _deal()  # no readable timestamp of its own; the member supplies it
    ranges = adapter._broker_close_deal_retry_ranges(
        [deal], {}, floor_ms=FLOOR, now_ms=NOW
    )
    assert ranges == [[ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS]]


def test_payload_module_patch_reaches_adapter_staticmethod_and_scan(
    monkeypatch,
) -> None:
    """Patching ``ctrader_payload.resolve_filled_volume`` must steer both
    entry points at once: the adapter staticmethod delegates through the
    module object, and the scan's ``self._resolve_filled_volume`` resolves
    (MRO) to that same staticmethod."""
    from live_runner import ctrader_payload
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    sentinel = 4321.5
    monkeypatch.setattr(
        ctrader_payload, "resolve_filled_volume", lambda **_kw: sentinel
    )
    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    assert (
        CTraderLiveAdapter._resolve_filled_volume(order=None, deal=None)
        == sentinel
    )
    # ``self._resolve_filled_volume`` inside the mixin resolves to this member.
    assert adapter._resolve_filled_volume(order=None, deal=None) == sentinel


def test_payload_module_patch_reaches_the_scan_retry_path(
    monkeypatch,
) -> None:
    """End-to-end: a ``ctrader_payload`` patch flows through
    ``self._resolve_execution_timestamp_ms`` into the scan's retry windows."""
    from live_runner import ctrader_payload
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    ts = 1_700_000_000_000
    monkeypatch.setattr(
        ctrader_payload,
        "resolve_execution_timestamp_ms",
        lambda **_kw: ts,
    )
    adapter = CTraderLiveAdapter.__new__(CTraderLiveAdapter)
    deal = _deal()  # no readable timestamp of its own
    ranges = adapter._broker_close_deal_retry_ranges(
        [deal], {}, floor_ms=FLOOR, now_ms=NOW
    )
    assert ranges == [[ts - RETRY_MARGIN_MS, ts + RETRY_MARGIN_MS]]


def test_mixin_never_calls_the_module_readers_directly() -> None:
    """Static guard for the single dispatch point: inside
    ``CTraderBrokerCloseScan`` the five payload readers (which live in
    ``ctrader_payload``) may only be reached as ``self._resolve_*`` /
    ``self._execution_price_presence`` - a direct module-function call would
    let the adapter-member patch idiom silently stop steering the scan."""
    import ast
    from pathlib import Path

    source = Path(scan.__file__).read_text()
    tree = ast.parse(source)
    mixin = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "CTraderBrokerCloseScan"
    )
    readers = {
        "resolve_execution_price",
        "execution_price_presence",
        "resolve_filled_volume",
        "resolve_execution_timestamp_ms",
        "resolve_order_cumulative_volume",
    }
    offenders = [
        node.lineno
        for node in ast.walk(mixin)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in readers
    ]
    assert offenders == [], (
        f"direct module-reader calls inside the mixin at lines {offenders}; "
        "dispatch must go through self._resolve_*"
    )
