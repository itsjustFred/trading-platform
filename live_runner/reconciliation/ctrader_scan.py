"""The cTrader broker-side close/deal reconciliation scan (#144).

This module is the ``# ─── broker-side position closes (#144) ───`` section of
``live_runner.ctrader_adapter`` moved out: the methods below are mixed into
:class:`live_runner.ctrader_adapter.CTraderLiveAdapter` through
:class:`CTraderBrokerCloseScan`, so ``self`` is the adapter and every
``self._…`` reference resolves exactly as it did before the move.

Name resolution after the move falls into three groups:

* scan-owned constants (the ``BROKER_CLOSE_*`` / ``POSITION_ORDERS_*`` /
  ``_LEDGER_FLAG_*`` block) are defined in this module;
* names with their own home - ``shared.database`` functions,
  ``live_runner.ledger.writer``, stdlib - are imported directly;
* names owned by ``ctrader_adapter`` itself (module helpers, exception
  classes, ``CTraderLiveAdapter``) and the handful of database functions
  tests monkeypatch on ``live_runner.ctrader_adapter`` are referenced as
  ``_ctrader_adapter.<name>``. The import sits at the bottom of this file
  because ``ctrader_adapter`` imports this module for the mixin; binding the
  partially-initialised module object is safe because every access happens
  at call time, and it keeps ``monkeypatch`` targets on the adapter module
  working unchanged.

Caveat: a few ``shared.database`` names are imported directly by BOTH this
module and ``ctrader_adapter`` - ``get_live_signal_account_id``,
``is_exit_only_signal_metadata`` and ``list_live_account_open_position_lots``.
Each module binds its own reference, so ``monkeypatch.setattr`` on
``live_runner.ctrader_adapter.<name>`` does NOT reach the scan code; patch
``live_runner.reconciliation.ctrader_scan.<name>`` (or the
``shared.database`` attribute) instead. The payload readers (#539) keep a
single dispatch point: the scan calls ``self._resolve_*`` like it always
did, ``CTraderLiveAdapter``'s staticmethods delegate to the module functions
below, and patching ``CTraderLiveAdapter._resolve_*`` steers BOTH the
adapter's own paths and the scan. For these five readers the live patch
targets are ``CTraderLiveAdapter._resolve_*`` /
``live_runner.ctrader_adapter.<name>`` - patching
``ctrader_scan.resolve_*`` directly is a dead target, because the adapter
wrappers bind their own module-level names.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import UUID

from live_runner.ledger import writer as ledger_writer
from live_runner.ledger.writer import LedgerReconciliationCause, cause_value
from shared.database import (
    BROKER_CLOSE_REASON_CTRADER_POSITION_CLOSE,
    broker_close_signal_id,
    flag_live_ledger_reconciliation,
    get_live_signal_account_id,
    is_exit_only_signal_metadata,
    list_live_account_open_position_lots,
    list_live_ledger_reconciliation_deal_ids,
    list_live_ledger_reconciliation_flag_entries,
    list_outstanding_ledger_flag_details,
    live_execution_dedupe_key_exists,
    live_execution_dedupe_keys_present,
    record_live_broker_side_close_fill,
    resolve_ledger_reconciliation_flag,
)
from shared.logging import get_logger
from shared.models import PRICE_ABSENT, PRICE_OBSERVED, PRICE_SENT_BAD

# The moved code logs through the adapter's logger so record metadata
# (``name``) is unchanged by the extraction.
logger = get_logger("live-runner")

if TYPE_CHECKING:
    # Signature types the host-provided member declarations below copy from
    # the adapter; type-checking-only because ``ctrader_adapter`` imports
    # this module for the mixin at runtime.
    from live_runner.ctrader_adapter import CTraderApiError, SymbolScale

#: Per-request span of the broker-close deal-list pass (#144): the pass pages
#: backwards in windows of this size from ``now`` down to its floor (see
#: ``_reconcile_broker_side_closes``). A window that still reports ``hasMore``
#: is re-fetched halved, down to ``BROKER_CLOSE_RECONCILE_MIN_WINDOW_MS``
#: before the truncation is only logged.
BROKER_CLOSE_RECONCILE_WINDOW_MS = 7 * 24 * 60 * 60 * 1000
BROKER_CLOSE_RECONCILE_MAX_ROWS = 1000
#: Smallest deal-list window the pass will subdivide to before accepting the
#: broker's ``hasMore`` truncation as a loud warning instead of paging further.
BROKER_CLOSE_RECONCILE_MIN_WINDOW_MS = 60 * 60 * 1000
#: How far back the paged pass may reach at all. A close older than this - or
#: one the deal list cannot attribute - stays with the ledger-mismatch halt
#: and operator reconciliation; the pass bounds its connect-time cost rather
#: than brute-forcing years of account deal history.
BROKER_CLOSE_RECONCILE_MAX_LOOKBACK_MS = 400 * 24 * 60 * 60 * 1000
#: Slack subtracted from the oldest open exposure's timestamp: an opening
#: deal cannot precede its signal by more than broker/local clock skew and
#: order lead time, but the margin keeps a skewed clock from hiding a close.
BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS = 24 * 60 * 60 * 1000
#: Hard cap on ``ProtoOADealListReq`` calls in one reconcile pass. cTrader
#: allows 5 historical requests/second/connection; at the pacing interval
#: below this budget is ~18s of broker reads worst case, and the pass scans
#: newest-first so a cap can only drop the oldest windows (which are logged).
BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS = 72
#: Deepest ``hasMore`` subdivision the pass will try before recording the
#: unpaged range; the request budget above is the real bound.
BROKER_CLOSE_RECONCILE_MAX_SUBDIVISION_DEPTH = 4
#: ``live_adapter_state`` key holding the per-account broker-close scan
#: cursor: which deal-time ranges are still uncovered, so a request-capped
#: pass resumes where it stopped instead of restarting at ``now`` every
#: pass and starving the oldest windows forever.
BROKER_CLOSE_SCAN_STATE_KEY = "ctrader_broker_close_scan"
#: Slack around a flagged deal's timestamp when its window is re-queued for
#: a booking retry: deal-list ``from/to`` bounds are half-open, and clock
#: skew between the event timestamp and the deal row must not drop it.
BROKER_CLOSE_FLAGGED_RETRY_MARGIN_MS = 5 * 60 * 1000
#: Flag cause for a position-close fill whose order list could not be read.
#: One constant for the producer (``_resolve_position_parent_signal``), the
#: flag writer and the budget-free-park consumer so a rename cannot split
#: them (#519 pre-mortem).
POSITION_ORDERS_UNREADABLE_CAUSE = LedgerReconciliationCause.POSITION_ORDERS_UNREADABLE
#: Flag causes worth retrying on later passes. These are the transient
#: ones: the order list was unreadable, the record was refused, or the
#: opener was not found inside the lookup window. Deterministic causes
#: (``no_position_id``, ``ambiguous_parent``, ``unusable_*``) cannot
#: resolve by retrying, so their windows are not re-scanned.
BROKER_CLOSE_FLAGGED_RETRYABLE_CAUSES = frozenset(
    cause_value(cause)
    for cause in (
        LedgerReconciliationCause.POSITION_ORDERS_UNREADABLE,
        LedgerReconciliationCause.RECORD_REFUSED,
        LedgerReconciliationCause.NO_OPENING_ORDER,
    )
)
#: Consecutive deal-window failures that end the pass's scan early: a
#: flapping broker must not turn one reconcile into a timeout per pending
#: range inside the connect lock.
BROKER_CLOSE_SCAN_MAX_CONSECUTIVE_FAILURES = 3
#: How far below the last covered top the fresh scan gap starts. A deal the
#: deal list had not yet shown at the previous pass's ``now`` - broker-side
#: visibility lag, or local clock ahead of broker time - lands below the old
#: top and would be skipped forever; deal-id dedupe makes re-reading it free.
BROKER_CLOSE_SCAN_CURSOR_OVERLAP_MS = 60 * 60 * 1000
#: Flag causes no later pass can clear: the flagged deal names no bookable
#: record or its attribution failed permanently, so they keep the
#: ``account:symbol`` target unresolved until an operator resolves it.
#: ``no_opening_order`` is deliberately absent - it is transient: a later
#: scan that attributes the position's opener books the same deal and the
#: flag resolves itself.
_LEDGER_FLAG_UNRESOLVABLE_CAUSES = frozenset(
    {"ambiguous_parent", "no_position_id"}
)

#: ``ProtoOAOrderStatus`` member names for orders that can never have
#: opened volume. Resolved through the enum at call time - never a magic
#: number - so a proto revision renaming a member fails closed (the name
#: simply drops out of the set) rather than silently skipping the wrong
#: status (#538).
_TERMINAL_ORDER_STATUS_NAMES = frozenset(
    {
        "ORDER_STATUS_REJECTED",
        "ORDER_STATUS_EXPIRED",
        "ORDER_STATUS_CANCELLED",
    }
)


# ─── pure functions (#539) ─────────────────────────────────────────────────────
#
# The pieces of the scan with no adapter state, broker client or database
# access live here as module-level functions taking explicit inputs, so they
# can be tested directly. ``CTraderLiveAdapter``'s ``_resolve_*`` staticmethods
# delegate to the payload readers below; the scan keeps calling
# ``self._resolve_*`` so the adapter member stays the single dispatch point
# for both the stream and reconcile paths (#539 pre-mortem).


def resolve_execution_price(*, order: Any | None, deal: Any | None) -> float:
    """The best readable execution price, or 0.0 when none is readable.

    Guarded exactly as ``resolve_filled_volume`` below: finite and positive. It used to test
    truthiness alone, which admitted a negative price and - worse - NaN, because ``if value:``
    is true for NaN. A NaN row makes ``avg(actual_price)`` NaN and makes ``WHERE actual_price >
    x`` silently skip it, so neither was a cosmetic problem.

    0.0 remains the "could not be read" answer rather than an error: refusing the row would
    drop ``filled_qty``, and a fill the database never saw is how a duplicate live order gets
    submitted. What a reader needs is to know that the price is not evidence, and that is
    ``execution_price_presence``, stored in ``actual_price_observed``.
    """
    if deal is not None:
        value = _ctrader_adapter._to_float(getattr(deal, "executionPrice", 0.0))
        if math.isfinite(value) and value > 0:
            return value
    if order is not None:
        value = _ctrader_adapter._to_float(getattr(order, "executionPrice", 0.0))
        if math.isfinite(value) and value > 0:
            return value
    return 0.0


def execution_price_presence(*, order: Any | None, deal: Any | None) -> str:
    """Whether a price was observed, sent-but-unusable, or never sent at all.

    Three states, not two, and the third is why this exists. ``resolve_execution_price``
    returns ``0.0`` for two different situations and a reader of the stored row cannot tell
    them apart:

        observed   a finite, positive price was read from the deal or the order
        sent_bad   the broker sent a price and it is unusable (zero, negative, non-finite)
        absent     no price was sent at all, on either payload

    ``0.0`` is therefore never ``observed``. A price of exactly zero is ``sent_bad``, which is the
    point: it looks like a price and is not one.

    The deal is checked before the order because that is the resolver's own precedence - a
    deal price is the executed one, an order price a fallback.

    Read-only and side-effect free: it logs nothing, so a caller may ask without a second
    copy of whatever ``resolve_execution_price`` already said.
    """
    for payload in (deal, order):
        if payload is None:
            continue
        raw = getattr(payload, "executionPrice", None)
        if raw is None:
            continue
        # ``executionPrice`` is an ``optional double``, so presence separates a sent zero from an
        # omitted field. A payload without ``HasField`` (a test double, a replay adapter) has
        # only the attribute being present at all, which is the same fallback the resolver
        # uses - the value test below still decides.
        has_field = getattr(payload, "HasField", None)
        if has_field is not None:
            try:
                if not bool(has_field("executionPrice")):
                    continue
            except (TypeError, ValueError):
                continue
        value = _ctrader_adapter._to_float(raw)
        if math.isfinite(value) and value > 0:
            return PRICE_OBSERVED
        return PRICE_SENT_BAD
    return PRICE_ABSENT


def resolve_filled_volume(*, order: Any | None, deal: Any | None) -> float:
    if deal is not None:
        for attribute in ("filledVolume", "volume"):
            value = _ctrader_adapter._to_float(getattr(deal, attribute, 0.0))
            if math.isfinite(value) and value > 0:
                return value
    if order is not None:
        value = _ctrader_adapter._to_float(getattr(order, "executedVolume", 0.0))
        if math.isfinite(value) and value > 0:
            return value
    return 0.0


def resolve_execution_timestamp_ms(*, order: Any | None, deal: Any | None) -> int:
    if deal is not None:
        for attribute in ("executionTimestamp", "utcLastUpdateTimestamp"):
            value = _ctrader_adapter._to_float(
                getattr(deal, attribute, 0.0), default=0.0
            )
            if value > 0:
                return int(value)
    if order is not None:
        value = _ctrader_adapter._to_float(
            getattr(order, "utcLastUpdateTimestamp", 0.0), default=0.0
        )
        if value > 0:
            return int(value)
    return 0


def resolve_order_cumulative_volume(order: Any | None) -> float:
    """The order's cumulative executed volume, in broker units, or 0.0 when unreadable.

    ``ProtoOAOrder.executedVolume`` is the total filled on the order so far - not this
    event's slice. It is what the persistence cap compares against, and it strictly
    increases per fill, which is why it is also part of the fill's identity when the broker
    sent no per-fill id.
    """
    if order is None:
        return 0.0
    value = _ctrader_adapter._to_float(getattr(order, "executedVolume", 0.0))
    if math.isfinite(value) and value > 0:
        return value
    return 0.0


def merge_scan_ranges(ranges: list[list[int]]) -> list[list[int]]:
    """Sort ``[from, to)`` deal-time ranges and merge overlapping ones.

    Invalid or empty ranges are dropped; the result is sorted by ``from``.
    """
    ordered = sorted(
        (int(start), int(end))
        for start, end in ranges
        if int(end) > int(start)
    )
    merged: list[list[int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def broker_close_flagged_retry_windows(
    flag_entries: list[dict[str, Any]],
) -> list[tuple[int, list[int]]]:
    """``(deal_id, [from, to))`` retry windows for transiently-flagged deals.

    ``flag_entries`` rows are the ``{"detail", "created_at"}`` dicts
    ``list_live_ledger_reconciliation_flag_entries`` returns; a row without
    a dict ``detail`` is skipped. Only causes in
    ``BROKER_CLOSE_FLAGGED_RETRYABLE_CAUSES`` re-queue; a flag
    without a usable timestamp falls back to its own ``created_at`` (legacy
    flags predate ``deal_timestamp_ms``), and one with neither is skipped.
    """
    flagged_windows: list[tuple[int, list[int]]] = []
    for entry in flag_entries:
        detail = entry.get("detail")
        if not isinstance(detail, dict):
            continue
        if (
            str(detail.get("cause") or "")
            not in BROKER_CLOSE_FLAGGED_RETRYABLE_CAUSES
        ):
            continue
        try:
            flag_deal_id = int(detail.get("deal_id") or 0)
        except (TypeError, ValueError):
            flag_deal_id = 0
        try:
            deal_ts_ms = int(detail.get("deal_timestamp_ms") or 0)
        except (TypeError, ValueError):
            deal_ts_ms = 0
        if deal_ts_ms <= 0:
            # Legacy flags predate ``deal_timestamp_ms``: the flag's own
            # audit timestamp is the only clock left, and for a stream
            # flag it is the close's arrival time.
            created_at = entry.get("created_at")
            if isinstance(created_at, datetime):
                deal_ts_ms = int(
                    created_at.replace(tzinfo=timezone.utc).timestamp() * 1000
                )
        if deal_ts_ms <= 0:
            continue
        flagged_windows.append(
            (
                flag_deal_id,
                [
                    deal_ts_ms - BROKER_CLOSE_FLAGGED_RETRY_MARGIN_MS,
                    deal_ts_ms + BROKER_CLOSE_FLAGGED_RETRY_MARGIN_MS,
                ],
            )
        )
    return flagged_windows


def broker_close_scan_pending_ranges(
    state: Mapping[str, Any] | None,
    flagged_windows: list[tuple[int, list[int]]],
    booked_deal_ids: set[int],
    *,
    floor_ms: int,
    now_ms: int,
) -> list[list[int]]:
    """The deal-time ranges a scan pass still has to cover, newest first.

    Pure half of ``CTraderBrokerCloseScan._broker_close_scan_pending_ranges``:
    ``state`` is the persisted scan cursor (``{}`` when absent),
    ``flagged_windows`` the retry windows from
    ``broker_close_flagged_retry_windows``, and ``booked_deal_ids`` the
    flagged deal ids the ledger already holds - their windows are stale
    bookkeeping and are not re-queued.
    """
    state = state or {}
    covered_top = state.get("top_ms")
    covered_floor = state.get("floor_ms")
    try:
        covered_top_ms = int(covered_top) if covered_top is not None else 0
    except (TypeError, ValueError):
        covered_top_ms = 0
    try:
        covered_floor_ms = (
            int(covered_floor) if covered_floor is not None else 0
        )
    except (TypeError, ValueError):
        covered_floor_ms = 0
    pending: list[list[int]] = []
    if covered_top_ms <= 0:
        # No completed pass on record: the whole floor..now band is open.
        pending.append([floor_ms, now_ms])
    else:
        if covered_floor_ms > floor_ms:
            # The floor moved older: the band between them was never
            # scanned and is now inside the lookback again.
            pending.append([floor_ms, covered_floor_ms])
        elif covered_floor_ms <= 0:
            # A cursor without a floor claim proves nothing below its
            # top: rescan the band rather than trust it.
            pending.append([floor_ms, covered_top_ms])
        if covered_top_ms < now_ms:
            # The overlap re-reads a sliver below the last covered top:
            # a deal the deal list had not yet shown, or one stamped
            # before it by broker/local clock skew, still gets fetched.
            pending.append(
                [
                    covered_top_ms - BROKER_CLOSE_SCAN_CURSOR_OVERLAP_MS,
                    now_ms,
                ]
            )
    for deal_id, window in flagged_windows:
        if deal_id > 0 and deal_id in booked_deal_ids:
            continue
        pending.append(window)
    stored_pending = state.get("pending")
    range_pairs: list[list[int]] = []
    if isinstance(stored_pending, list):
        for item in stored_pending:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            try:
                range_pairs.append(
                    [
                        max(int(item[0]), floor_ms),
                        min(int(item[1]), now_ms),
                    ]
                )
            except (TypeError, ValueError):
                continue
    for start, end in pending:
        range_pairs.append([max(int(start), floor_ms), min(int(end), now_ms)])
    clamped = merge_scan_ranges(range_pairs)
    # Newest coverage first: recent closes book before older backlog.
    clamped.sort(key=lambda pair: pair[1], reverse=True)
    return clamped


def broker_close_deal_retry_ranges(
    deal_subset: list[Any],
    deal_scan_ranges: dict[int, list[int]],
    resolve_timestamp_ms: Callable[[Any], int],
    *,
    floor_ms: int,
    now_ms: int,
) -> list[list[int]]:
    """``[from, to)`` windows re-queued for deals whose processing failed.

    A deal with a readable timestamp gets the same narrow window a
    transient flag retry uses; one without falls back to the scan window
    that returned it (a superset, at most one extra deal-list request),
    and finally to the whole scanned band rather than being lost.
    ``resolve_timestamp_ms`` is the caller's deal-timestamp reader - the
    mixin passes ``self._resolve_execution_timestamp_ms`` so the adapter
    member stays the single dispatch point (#539 pre-mortem).

    ``deal_scan_ranges`` is keyed by ``id(deal)``, so every deal in
    ``deal_subset`` must still be alive when this runs - the reconcile
    pass's ``deals`` list guarantees that; a caller that does not would
    silently widen every fallback to the full ``[floor_ms, now_ms]`` band.
    The caller also owns clamping the returned windows to
    ``[floor_ms, now_ms]`` - the reconcile pass does it when it merges
    them into the persisted cursor.
    """
    ranges: list[list[int]] = []
    for deal in deal_subset:
        timestamp_ms = resolve_timestamp_ms(deal)
        if timestamp_ms > 0:
            ranges.append(
                [
                    timestamp_ms - BROKER_CLOSE_FLAGGED_RETRY_MARGIN_MS,
                    timestamp_ms + BROKER_CLOSE_FLAGGED_RETRY_MARGIN_MS,
                ]
            )
            continue
        scanned = deal_scan_ranges.get(id(deal))
        if scanned is not None:
            ranges.append(list(scanned))
        else:
            ranges.append([int(floor_ms), int(now_ms)])
    return ranges


class CTraderBrokerCloseScan:
    """Mixin carrying the broker-side close/deal reconciliation scan.

    Every method was lifted from ``CTraderLiveAdapter``; ``self`` is the
    adapter instance, so adapter attributes, helpers and the ``_ProtoOA*``
    request/response classes resolve unchanged. The host-provided members
    the moved code reads (adapter ``__init__`` state and shared helpers) are
    declared below with the adapter's own types so mypy checks the accesses
    instead of trusting ``Any``; at runtime ``CTraderLiveAdapter``'s own
    definitions always win the MRO.
    """

    # ─── host-provided members (declared for typing; defined by the adapter) ──────────────

    # Adapter ``__init__`` state, types copied verbatim.
    account_config_id: str
    ctid_trader_account_id: int
    _flagged_broker_close_deals: set[int]
    _broker_close_coverage_alert_sent: bool
    _broker_close_deal_list_min_interval_seconds: float
    _position_volumes: dict[int, int]
    _position_orders_cache: dict[
        int, tuple[float, Any, int | None, int | None]
    ]
    _order_id_to_signal_id: dict[int, str]
    _order_id_to_symbol: dict[int, str]
    # Dynamically loaded proto classes; the adapter annotates them ``Any``.
    _ProtoOADealListReq: Any
    _ProtoOADealListRes: Any
    _ProtoOADealStatus: Any
    _ProtoOAOrderDetailsReq: Any
    _ProtoOAOrderDetailsRes: Any
    _ProtoOAOrderListByPositionIdReq: Any
    _ProtoOAOrderListByPositionIdRes: Any
    _ProtoOAOrderStatus: Any
    _ProtoOATradeSide: Any

    # Adapter helpers shared with the non-scan code paths. Signatures copied
    # verbatim; bodies never run because the adapter's own definitions take
    # precedence in the MRO.
    def _raise_terminal_auth_from_api_error(self, exc: CTraderApiError) -> None:
        raise NotImplementedError

    async def _send_request_with_refresh_retry(
        self, request: Any, *, timeout_seconds: int = 10, _depth: int = 0
    ) -> Any:
        raise NotImplementedError

    def _scale_for(self, symbol: str) -> SymbolScale:
        raise NotImplementedError

    def _symbol_name_for_id(self, symbol_id: int) -> str:
        raise NotImplementedError

    def _pending_close_position_active(self, position_id: int) -> bool:
        raise NotImplementedError

    @staticmethod
    def _oldest_open_exposure_ms(open_lots: list[dict[str, Any]]) -> int | None:
        raise NotImplementedError

    @staticmethod
    def _positive_int(value: Any) -> int | None:
        raise NotImplementedError

    @staticmethod
    def _resolve_execution_price(*, order: Any | None, deal: Any | None) -> float:
        raise NotImplementedError

    @staticmethod
    def _execution_price_presence(*, order: Any | None, deal: Any | None) -> str:
        raise NotImplementedError

    @staticmethod
    def _resolve_filled_volume(*, order: Any | None, deal: Any | None) -> float:
        raise NotImplementedError

    @staticmethod
    def _resolve_execution_timestamp_ms(*, order: Any | None, deal: Any | None) -> int:
        raise NotImplementedError

    @staticmethod
    def _resolve_order_cumulative_volume(order: Any | None) -> float:
        raise NotImplementedError

    # ─── broker-side position closes (#144) ────────────────────────────────────────────────

    @staticmethod
    def _has_proto_field(payload: Any, name: str) -> bool:
        """``HasField`` when the payload is a real protobuf, attribute presence otherwise."""
        has_field = getattr(payload, "HasField", None)
        if callable(has_field):
            try:
                return bool(has_field(name))
            except (TypeError, ValueError):
                return False
        return getattr(payload, name, None) is not None

    @staticmethod
    def _event_is_position_close(order: Any | None, deal: Any | None) -> bool:
        """Whether this execution event reduces an existing position.

        ``closePositionDetail`` is set on a deal that closed position volume -
        an SL/TP trigger, a flatten, a manual close, and this platform's own
        ``ClosePositionReq`` exits all carry it. ``closingOrder`` on the order
        is the same fact from the order side. Our own exits are kept off this
        path: their fills resolve to the exit signal through the persisted
        broker order id (``_ctrader_adapter.find_live_signal_id_by_broker_order_id`` feeding
        ``_exit_signal_uuid_for_order_id``), and a fill whose order id proves
        the resolved signal owns it stays on that signal through the
        order-identity check in ``_persist_execution_event``.
        """
        if deal is not None and _ctrader_adapter.CTraderLiveAdapter._has_proto_field(
            deal, "closePositionDetail"
        ):
            return True
        return order is not None and bool(getattr(order, "closingOrder", False))

    def _position_id_from_payload(self, order: Any | None, deal: Any | None) -> int | None:
        """The position a close deal/order belongs to, deal first."""
        for payload in (deal, order):
            if payload is None:
                continue
            position_id = self._positive_int(getattr(payload, "positionId", 0))
            if position_id is not None:
                return position_id
        return None

    #: How long a position's order list may be reused by the exit-target
    #: resolver. The TTL alone cannot prove a netted position's opener set is
    #: unchanged - a second opening order can appear at any time - so a cache
    #: hit is only honoured while the position's broker volume still equals
    #: the volume recorded at fetch time (``_position_volumes``, refreshed by
    #: ``get_positions``). Any fill moves the volume and forces a refetch;
    #: a cached list may therefore never be the stale proof that pins a lot
    #: to a shared position (#382 maintainer decision).
    _POSITION_ORDERS_CACHE_TTL_SECONDS = 300.0
    _POSITION_ORDERS_CACHE_MAX = 512

    async def _position_orders_for_exit_target(
        self,
        position_id: int,
        *,
        order_window: tuple[int, int] | None = None,
    ) -> Any | None:
        """``_fetch_position_orders`` with a bounded, volume-checked cache (#382).

        Only successful reads are cached; an unreadable list stays a fresh
        failure every call so a transient broker error cannot pin a stale
        answer. The cache is keyed on the broker position id, which is never
        reused for a different position, and an entry is only reused while
        both the TTL holds and the position's volume - as last reported by
        ``get_positions`` - still matches the volume seen at fetch time.

        ``order_window`` is the explicit ``(from, to)`` ms bound the caller
        resolved for this position (the scoped STOPPED sweep builds it from
        the position's own ``tradeData.openTimestamp``): a cached read taken
        under a different ``from`` bound is never reused, because a narrower
        window can miss the opening order - the oldest row, exactly what a
        truncated read drops. Only ``from`` is part of the cache key: ``to``
        is always "now" per call today, and must stay that way - giving it an
        explicit bound would require keying the cache on the full tuple.
        """
        key = int(position_id)
        window_from = order_window[0] if order_window is not None else None
        cached = self._position_orders_cache.get(key)
        if cached is not None:
            fetched_at, orders, volume_at_fetch, cached_from = cached
            if (
                time.monotonic() - fetched_at
                < self._POSITION_ORDERS_CACHE_TTL_SECONDS
                and self._position_volumes.get(key) == volume_at_fetch
                and cached_from == window_from
            ):
                return orders
            del self._position_orders_cache[key]
        orders = await self._fetch_position_orders(
            position_id,
            from_timestamp_ms=window_from,
            to_timestamp_ms=(
                order_window[1] if order_window is not None else None
            ),
        )
        if orders is not None:
            if len(self._position_orders_cache) >= self._POSITION_ORDERS_CACHE_MAX:
                self._position_orders_cache.clear()
            self._position_orders_cache[key] = (
                time.monotonic(),
                orders,
                self._position_volumes.get(key),
                window_from,
            )
        return orders

    async def _fetch_position_orders(
        self,
        position_id: int,
        *,
        from_timestamp_ms: int | None = None,
        to_timestamp_ms: int | None = None,
        pace: dict[str, Any] | None = None,
    ) -> Any | None:
        """Every order the broker ties to one position, opening and closing.

        ``ProtoOAOrderListByPositionIdReq`` accepts the same optional
        ``fromTimestamp``/``toTimestamp`` bounds as the account order list. The
        reconcile pass passes the open-exposure window explicitly: an opening
        order can be months older than a default "recent" lookup, and a missed
        opener reads as ``no_opening_order`` (a false ledger flag) instead of an
        attribution. ``pace`` is the reconcile pass's shared request pacer;
        the stream path leaves it ``None``.
        """
        if (
            self._ProtoOAOrderListByPositionIdReq is None
            or self._ProtoOAOrderListByPositionIdRes is None
        ):
            return None
        if pace is not None:
            await self._pace_broker_read(pace)
        request = self._ProtoOAOrderListByPositionIdReq()
        request.ctidTraderAccountId = self.ctid_trader_account_id
        request.positionId = int(position_id)
        if from_timestamp_ms is not None:
            request.fromTimestamp = int(from_timestamp_ms)
        if to_timestamp_ms is not None:
            request.toTimestamp = int(to_timestamp_ms)
        response = await self._send_request_with_refresh_retry(request, timeout_seconds=15)
        if not isinstance(response, self._ProtoOAOrderListByPositionIdRes):
            logger.warning(
                "Unexpected order-list-by-position response during broker-close attribution",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "position_id": position_id,
                        "response_type": type(response).__name__,
                    }
                },
            )
            return None
        if getattr(response, "hasMore", False):
            # The response is sorted newest-first, so the opening order - the
            # oldest row - is exactly the one a ``hasMore`` cut would drop.
            # The window bounds keep this rare; make it loud when it happens.
            logger.warning(
                "cTrader order list by position reports hasMore; the oldest "
                "orders (possibly the opener) may be missing",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "position_id": position_id,
                        "from_timestamp_ms": from_timestamp_ms,
                        "to_timestamp_ms": to_timestamp_ms,
                    }
                },
            )
        return response

    async def _signal_id_for_position_order(self, order: Any) -> str | None:
        """The persisted signal one position order belongs to, or ``None``.

        The opening order carries our ``clientOrderId`` (the signal id) or, after
        a restart where the in-memory maps are empty, an order id the database
        can resolve. A ``clientOrderId`` only counts when it names a signal on
        THIS account: it is a bare UUID, and booking a close against another
        account's deployment would corrupt that ledger. A NON-empty
        ``clientOrderId`` that fails to resolve - unparseable, or naming a
        signal on another account - never falls back to the broker-order-id
        lookup: the order-side cancel rule treats a foreign ``clientOrderId``
        as proof the order is not ours, and the position side must agree -
        otherwise a repointed account could re-attribute a sibling's opener
        through its broker order id.
        """
        client_order_id = str(getattr(order, "clientOrderId", "") or "").strip()
        candidate = ""
        if client_order_id:
            try:
                candidate = str(UUID(client_order_id))
            except (ValueError, AttributeError, TypeError):
                candidate = ""
            if candidate:
                account_id = await asyncio.to_thread(
                    get_live_signal_account_id, candidate
                )
                if account_id is None or str(account_id) != str(
                    self.account_config_id
                ):
                    candidate = ""
        if not client_order_id:
            order_id = self._positive_int(getattr(order, "orderId", 0))
            if order_id is not None:
                resolved = self._order_id_to_signal_id.get(order_id)
                if resolved is None:
                    resolved = await asyncio.to_thread(
                        _ctrader_adapter.find_live_signal_id_by_broker_order_id,
                        self.account_config_id,
                        str(order_id),
                    )
                candidate = str(resolved) if resolved else ""
        if not candidate:
            return None
        # An exit signal is itself a close, never the position's opener: if the
        # broker did not flag its order ``closingOrder`` it must still not be
        # booked as the parent, or the close would reduce the wrong ledger side.
        metadata = await asyncio.to_thread(_ctrader_adapter.get_live_signal_metadata, candidate)
        if is_exit_only_signal_metadata(metadata or {}):
            return None
        return candidate

    def _terminal_order_status_values(self) -> frozenset[int]:
        """The ``ProtoOAOrderStatus`` ints named by ``_TERMINAL_ORDER_STATUS_NAMES``.

        Empty when the enum class failed to load or a member is absent -
        both fail closed: nothing is skipped and every order stays a
        candidate, the pre-#538 behaviour.
        """
        status_enum = self._ProtoOAOrderStatus
        if status_enum is None:
            return frozenset()
        return frozenset(
            int(getattr(status_enum, name))
            for name in _TERMINAL_ORDER_STATUS_NAMES
            if getattr(status_enum, name, None) is not None
        )

    @staticmethod
    def _position_order_never_filled(
        order: Any, terminal_statuses: frozenset[int]
    ) -> bool:
        """Whether ``order`` provably executed nothing, so it cannot be the
        position's opener (#538).

        Only a terminal status - ``ORDER_STATUS_REJECTED``,
        ``ORDER_STATUS_EXPIRED`` or ``ORDER_STATUS_CANCELLED`` - combined
        with ``executedVolume`` of zero proves it: a partially filled order
        that was later cancelled or expired DID open volume, and a
        non-terminal ``ACCEPTED``/``FILLED`` order is never skipped even at
        zero volume.

        ``executedVolume`` is proto2-optional: an unset field reads as 0,
        which is exactly what an unfilled order's payload looks like when
        the broker omits zero fields - so a terminal order with the field
        absent IS skipped, deliberately. A status that cannot be parsed,
        or a volume that is not numeric, fails closed to "possible opener"
        so the close is flagged rather than mis-attributed.
        """
        if not terminal_statuses:
            return False
        try:
            status = int(getattr(order, "orderStatus", 0) or 0)
        except (TypeError, ValueError):
            return False
        if status not in terminal_statuses:
            return False
        try:
            executed_volume = int(getattr(order, "executedVolume", 0) or 0)
        except (TypeError, ValueError):
            return False
        return executed_volume == 0

    async def _resolve_position_parent_signal(
        self,
        position_id: int,
        *,
        order_window: tuple[int, int] | None = None,
        pace: dict[str, Any] | None = None,
    ) -> tuple[str | None, str]:
        """``(parent_signal_id, cause)`` for the position's opening order(s).

        Exactly one distinct persisted signal may open the position for the
        close to be attributable. Zero (a manual position, or orders this
        platform never submitted) and several (a netted book several
        deployments share) are both refusals - the caller flags the ledger
        rather than guessing which shares the close took.

        Known limitation, kept deliberately fail-closed: several opening
        orders that all resolve to signals of ONE deployment on ONE side are
        still flagged ``ambiguous_parent``. The ledger is per deployment, so
        attribution would be exact there - but whether a scaled-in position's
        close belongs to that deployment alone is a maintainer decision
        (#277), and until it lands the flag is the honest answer.
        """
        from_timestamp_ms = order_window[0] if order_window is not None else None
        to_timestamp_ms = order_window[1] if order_window is not None else None
        orders = await self._fetch_position_orders(
            position_id,
            from_timestamp_ms=from_timestamp_ms,
            to_timestamp_ms=to_timestamp_ms,
            pace=pace,
        )
        if orders is None:
            return None, POSITION_ORDERS_UNREADABLE_CAUSE
        candidates: set[str] = set()
        terminal_statuses = self._terminal_order_status_values()
        for order in getattr(orders, "order", []) or []:
            if bool(getattr(order, "closingOrder", False)):
                continue
            if self._position_order_never_filled(order, terminal_statuses):
                continue
            signal_id = await self._signal_id_for_position_order(order)
            if signal_id:
                candidates.add(signal_id)
        if len(candidates) == 1:
            return next(iter(candidates)), "ok"
        if not candidates:
            return None, LedgerReconciliationCause.NO_OPENING_ORDER
        return None, LedgerReconciliationCause.AMBIGUOUS_PARENT

    def _close_side_from_payload(self, order: Any | None, deal: Any | None) -> str | None:
        """``buy``/``sell`` of the closing deal, for the insert's side cross-check."""
        trade_side = None
        for payload in (deal, order):
            if payload is None:
                continue
            value = getattr(payload, "tradeSide", None)
            if value:
                trade_side = value
                break
        if trade_side is None or self._ProtoOATradeSide is None:
            return None
        try:
            side_value = int(trade_side)
        except (TypeError, ValueError):
            return None
        if side_value == int(self._ProtoOATradeSide.BUY):
            return "buy"
        if side_value == int(self._ProtoOATradeSide.SELL):
            return "sell"
        return None

    def _fill_symbol_name(
        self, *, order_id: int | None, order: Any | None, deal: Any | None
    ) -> str | None:
        """The upper symbol name a close fill trades, or ``None`` when unreadable.

        Same precedence as the normal fill path - deal ``symbolId``, then the
        order's, then the submit-time order map - but non-raising: the caller
        flags the ledger instead of dropping the event silently.
        """
        for payload in (deal, order):
            if payload is None:
                continue
            symbol_id = int(getattr(payload, "symbolId", 0) or 0)
            if symbol_id:
                try:
                    return self._symbol_name_for_id(symbol_id)
                except ValueError:
                    return None
        if order_id is not None:
            return self._order_id_to_symbol.get(int(order_id))
        return None

    async def _persist_position_close_fill(
        self,
        *,
        parent_signal_id: str,
        order: Any | None,
        deal: Any | None,
        order_id: int | None,
        dedupe_key: str,
    ) -> tuple[float, LedgerReconciliationCause | None]:
        """Book one broker-side close against the parent's ledger (#144).

        Returns ``(persisted_qty, failure_cause)``. ``failure_cause`` is ``None``
        both when quantity was persisted and when the fill was already recorded
        (a redelivery or a slice reconciliation booked first) - the caller only
        flags on a real ``failure_cause``. The closing order's cumulative
        executed volume caps the booking per broker order inside the insert,
        exactly like the Alpaca leg path; the deal's own ``filledVolume`` is the
        slice this fill contributes.
        """
        filled_volume = self._resolve_filled_volume(order=order, deal=deal)
        if filled_volume <= 0:
            return 0.0, LedgerReconciliationCause.UNUSABLE_VOLUME
        symbol = self._fill_symbol_name(order_id=order_id, order=order, deal=deal)
        if symbol is None:
            return 0.0, LedgerReconciliationCause.UNUSABLE_SYMBOL
        scale = self._scale_for(symbol)
        filled_qty = _ctrader_adapter._broker_volume_to_qty(filled_volume, scale.volume_per_qty)
        timestamp_ms = self._resolve_execution_timestamp_ms(order=order, deal=deal)
        if timestamp_ms <= 0:
            # The ledger is ordered by fill time; an invented epoch stamp could
            # not be corrected later, so the fill is refused and flagged.
            return 0.0, LedgerReconciliationCause.UNUSABLE_TIMESTAMP
        cumulative_volume = self._resolve_order_cumulative_volume(order)
        cumulative_qty = (
            _ctrader_adapter._broker_volume_to_qty(cumulative_volume, scale.volume_per_qty)
            if cumulative_volume > 0
            else None
        )
        persisted_qty = await ledger_writer.record_broker_close(
            record_live_broker_side_close_fill=record_live_broker_side_close_fill,
            parent_signal_id=parent_signal_id,
            close_reason=BROKER_CLOSE_REASON_CTRADER_POSITION_CLOSE,
            filled_qty=filled_qty,
            actual_price=self._resolve_execution_price(order=order, deal=deal),
            actual_price_observed=self._execution_price_presence(order=order, deal=deal),
            commission=_ctrader_adapter._deal_commission(deal),
            timestamp=_ctrader_adapter._to_datetime_from_ms(timestamp_ms),
            broker_order_id=str(order_id or ""),
            dedupe_key=dedupe_key,
            broker_fill_id=_ctrader_adapter._deal_id_or_none(deal),
            close_side=self._close_side_from_payload(order, deal),
            cumulative_filled_qty=cumulative_qty,
        )
        if persisted_qty > 0.0:
            return persisted_qty, None
        if await asyncio.to_thread(live_execution_dedupe_key_exists, dedupe_key):
            # A redelivery, or a slice the reconcile pass already booked: the
            # fill is handled, just not by this call.
            return 0.0, None
        return 0.0, LedgerReconciliationCause.RECORD_REFUSED

    def _flag_ledger_reconciliation(
        self,
        symbol: str,
        cause: LedgerReconciliationCause | str,
        detail: Mapping[str, Any],
        *,
        flagged_ids: set[int] | None = None,
    ) -> None:
        """Surface an unattributable close: durable audit flag + ERROR alert.

        The fill is NOT guessed into a ledger (the #144 maintainer decision for
        flatten/manual closes). The audit row is what an operator and the
        periodic broker reconciliation (#330) can act on; the ERROR record is
        the alert channel.

        One flag per deal per process: the reconcile pass and the stream's
        retain-for-reconciliation retries see the same unattributable deal
        again and again, and each repeat would otherwise add another audit row
        and another ERROR alert. A deal with no id cannot be deduplicated and
        is flagged every time. ``flagged_ids`` lets the reconcile pass pass
        the durable set it already loaded instead of re-querying per flag.
        """
        cause_stored = ledger_writer.cause_value(cause)
        deal_id = detail.get("deal_id")
        if isinstance(deal_id, int) and deal_id > 0:
            if deal_id in self._flagged_broker_close_deals:
                logger.info(
                    "cTrader broker-side close already flagged for reconciliation; "
                    "not flagging the same deal again",
                    extra={
                        "data": {
                            "account_id": self.account_config_id,
                            "symbol": symbol,
                            "cause": cause_stored,
                            "deal_id": deal_id,
                        }
                    },
                )
                return
            known_flagged = (
                flagged_ids
                if flagged_ids is not None
                else list_live_ledger_reconciliation_deal_ids(
                    self.account_config_id
                )
            )
            if deal_id in known_flagged:
                self._flagged_broker_close_deals.add(deal_id)
                logger.info(
                    "cTrader broker-side close was already flagged for "
                    "reconciliation before this process started; not flagging "
                    "the same deal again",
                    extra={
                        "data": {
                            "account_id": self.account_config_id,
                            "symbol": symbol,
                            "cause": cause_stored,
                            "deal_id": deal_id,
                        }
                    },
                )
                return
            self._flagged_broker_close_deals.add(deal_id)
        ledger_writer.flag_reconciliation(
            account_id=self.account_config_id,
            symbol=symbol,
            cause=cause,
            detail=detail,
            flag_live_ledger_reconciliation=flag_live_ledger_reconciliation,
        )
        logger.error(
            "ALERT: cTrader broker-side position close could not be attributed "
            "to one deployment; the account ledger needs reconciliation",
            extra={
                "data": {
                    "alert": "ledger_reconciliation_required",
                    "account_id": self.account_config_id,
                    "symbol": symbol,
                    "cause": cause_stored,
                    **dict(detail),
                }
            },
        )

    async def _broker_close_order_window(self) -> tuple[int, int]:
        """The ``(from, to)`` ms window for opening-order lookups on a close.

        Same window the reconcile pass computes: the oldest open ledger lot
        minus ``BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS`` through ``now`` - an
        opener can be months older than any default "recent" order lookup,
        and a missed opener reads as a false ``no_opening_order`` flag. With
        no open exposure the window is the flat recent week, matching the
        reconcile floor.
        """
        now_ms = int(time.time() * 1000)
        open_lots = await asyncio.to_thread(
            list_live_account_open_position_lots, self.account_config_id
        )
        oldest_ms = self._oldest_open_exposure_ms(open_lots)
        from_ms = (
            int(oldest_ms) - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
            if oldest_ms is not None
            else now_ms - BROKER_CLOSE_RECONCILE_WINDOW_MS
        )
        return (max(0, int(from_ms)), now_ms)

    async def _try_record_position_close(
        self,
        *,
        order: Any | None,
        deal: Any | None,
        order_id: int | None,
        execution_type: int,
    ) -> bool:
        """Book an unmapped position-close fill, or flag why it cannot be.

        ``True`` means the event is handled (booked or already recorded) and may
        be acknowledged; ``False`` leaves the caller's retain-for-reconciliation
        path in charge. A ``position_orders_unreadable`` cause raises
        ``_ctrader_adapter._PositionOrdersUnreadableRetentionError`` instead: it is transient
        and the reconcile pass already retries it, so the listener parks the
        event budget-free rather than spending ``EXECUTION_RETRY_LIMIT`` on a
        flapping broker read (#519 review).
        """
        if not self._event_is_position_close(order, deal):
            return False
        position_id = self._position_id_from_payload(order, deal)
        symbol = (
            self._fill_symbol_name(order_id=order_id, order=order, deal=deal) or ""
        )
        base_detail: dict[str, Any] = {
            "order_id": str(order_id or ""),
            "deal_id": _ctrader_adapter._deal_id_or_none(deal),
            "execution_type": execution_type,
            "deal_timestamp_ms": self._resolve_execution_timestamp_ms(
                order=order, deal=deal
            ),
        }
        if position_id is None:
            self._flag_ledger_reconciliation(
                symbol, LedgerReconciliationCause.NO_POSITION_ID, base_detail
            )
            return False
        order_window = await self._broker_close_order_window()
        try:
            parent_signal_id, cause = await self._resolve_position_parent_signal(
                position_id, order_window=order_window
            )
        except (
            _ctrader_adapter.CTraderAuthTerminalError,
            _ctrader_adapter.CTraderConnectionLostError,
        ):
            # Session teardown and terminal auth belong to the listener's
            # reconnect/auth handling, not to the unreadable-retry path.
            raise
        except Exception as exc:  # except-kind: money-decision
            # ONLY a failed broker read is the transient unreadable cause -
            # the same classification the deal-list fetch uses. Anything
            # else (a defect in the attribution code itself, a foreign-account
            # refusal, a DB error) must fail loudly through the budgeted
            # retain path, not park forever disguised as a flapping read.
            is_timeout, _ = _ctrader_adapter._classify_deferred_response_timeout(exc, str(exc))
            if not (
                isinstance(
                    exc,
                    (
                        _ctrader_adapter.CTraderApiError,
                        TimeoutError,
                        ConnectionError,
                        OSError,
                    ),
                )
                or is_timeout
            ):
                raise
            # A FAILED order-list read (timeout, transport error, broker
            # refusal) is the same transient cause as an unreadable one:
            # flag it and park the fill budget-free instead of spending
            # EXECUTION_RETRY_LIMIT on a flapping broker read (#519 review).
            if isinstance(exc, _ctrader_adapter.CTraderApiError):
                self._raise_terminal_auth_from_api_error(exc)
            self._flag_ledger_reconciliation(
                symbol,
                POSITION_ORDERS_UNREADABLE_CAUSE,
                {
                    **base_detail,
                    "position_id": position_id,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            raise _ctrader_adapter._PositionOrdersUnreadableRetentionError(
                "cTrader position-close fill retained while the position's "
                "order list could not be read; parked for reconciliation."
            ) from exc
        if parent_signal_id is None:
            self._flag_ledger_reconciliation(
                symbol, cause, {**base_detail, "position_id": position_id}
            )
            if cause == POSITION_ORDERS_UNREADABLE_CAUSE:
                raise _ctrader_adapter._PositionOrdersUnreadableRetentionError(
                    "cTrader position-close fill retained while the position's "
                    "order list is unreadable; parked for reconciliation."
                )
            return False
        dedupe_key = ledger_writer.ctrader_deal_dedupe_key(_ctrader_adapter._deal_id_or_none(deal))
        if dedupe_key is None:
            self._flag_ledger_reconciliation(
                symbol,
                LedgerReconciliationCause.UNUSABLE_FILL,
                {**base_detail, "position_id": position_id, "missing": "deal_id"},
            )
            return False
        persisted_qty, failure = await self._persist_position_close_fill(
            parent_signal_id=parent_signal_id,
            order=order,
            deal=deal,
            order_id=order_id,
            dedupe_key=dedupe_key,
        )
        if failure is not None:
            self._flag_ledger_reconciliation(
                symbol,
                failure,
                {
                    **base_detail,
                    "position_id": position_id,
                    "parent_signal_id": parent_signal_id,
                },
            )
            return False
        logger.info(
            (
                "Persisted cTrader broker-side position close fill"
                if persisted_qty > 0.0
                else "Skipped cTrader broker-side position close fill "
                "(already recorded)"
            ),
            extra={
                "data": {
                    "account_id": self.account_config_id,
                    "parent_signal_id": parent_signal_id,
                    "close_signal_id": broker_close_signal_id(parent_signal_id),
                    "position_id": position_id,
                    "order_id": str(order_id or ""),
                    "deal_id": _ctrader_adapter._deal_id_or_none(deal),
                    "filled_qty": persisted_qty,
                }
            },
        )
        return True

    async def _fetch_order_details(
        self, order_id: int, *, pace: dict[str, Any] | None = None
    ) -> Any | None:
        """One order's details for the reconcile pass's cumulative cap."""
        if (
            self._ProtoOAOrderDetailsReq is None
            or self._ProtoOAOrderDetailsRes is None
        ):
            return None
        if pace is not None:
            await self._pace_broker_read(pace)
        request = self._ProtoOAOrderDetailsReq()
        request.ctidTraderAccountId = self.ctid_trader_account_id
        request.orderId = int(order_id)
        try:
            response = await self._send_request_with_refresh_retry(
                request, timeout_seconds=15
            )
        except _ctrader_adapter.CTraderApiError as exc:
            self._raise_terminal_auth_from_api_error(exc)
            logger.info(
                "cTrader order-details fetch failed during broker-close reconcile",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "order_id": order_id,
                        "error": str(exc),
                    }
                },
            )
            return None
        if not isinstance(response, self._ProtoOAOrderDetailsRes):
            return None
        order = getattr(response, "order", None)
        if isinstance(order, (list, tuple)):
            order = order[0] if order else None
        return order

    async def _reconcile_position_close_deal(
        self,
        deal: Any,
        *,
        parent_cache: dict[int, tuple[str | None, str]],
        order_cache: dict[int, Any | None],
        own_order_cache: dict[int, bool],
        flagged_deal_ids: set[int],
        order_window: tuple[int, int] | None = None,
        pace: dict[str, Any] | None = None,
        deferred_close_deals: list[Any],
    ) -> int:
        """Book one deal-list close the stream missed, or flag it (#144).

        ``flagged_deal_ids`` suppresses RE-FLAGGING only: a deal an earlier
        process already surfaced is still retried here, because a transient
        cause (unreadable order list, refused record, a too-narrow opener
        window) can resolve on a later pass. Booking it then supersedes the
        flag with a ``ledger_reconciliation_resolved`` audit row.

        ``deferred_close_deals`` collects deals skipped because their
        position's own close submit is still marked pending: the caller puts
        their windows back on the scan cursor so a later pass books them
        once the submit's broker order id is known.
        """
        if not self._event_is_position_close(None, deal):
            return 0
        deal_status = int(getattr(deal, "dealStatus", 0) or 0)
        if deal_status not in {
            self._ProtoOADealStatus.FILLED,
            self._ProtoOADealStatus.PARTIALLY_FILLED,
        }:
            return 0
        position_id = self._position_id_from_payload(None, deal)
        if position_id is None:
            return 0
        if self._resolve_filled_volume(order=None, deal=deal) <= 0:
            return 0
        deal_id = _ctrader_adapter._deal_id_or_none(deal)
        if deal_id is None:
            return 0
        dedupe_key = ledger_writer.ctrader_deal_dedupe_key(deal_id)
        if dedupe_key is not None and await asyncio.to_thread(
            live_execution_dedupe_key_exists, dedupe_key
        ):
            # Already booked by the stream or an earlier pass: skip before the
            # position-order/order-detail broker reads, not after them. A
            # still-flagged deal is handled now, so its flag is stale - the
            # resolve itself only fires when every outstanding flag on the
            # target names an already-booked deal.
            if deal_id in flagged_deal_ids:
                await self._resolve_booked_ledger_flag(
                    self._fill_symbol_name(order_id=None, order=None, deal=deal)
                    or "",
                    deal_id,
                    parent_signal_id="",
                    persisted_qty=0.0,
                )
            return 0
        order_id = self._positive_int(getattr(deal, "orderId", 0))
        if order_id is not None:
            # A deal our own order made is the per-signal reconcile's job, not
            # this pass's: booking it here too would close the ledger twice.
            if order_id not in own_order_cache:
                own_order_cache[order_id] = (
                    self._order_id_to_signal_id.get(order_id) is not None
                )
                if not own_order_cache[order_id]:
                    owner_ids = await asyncio.to_thread(
                        _ctrader_adapter.find_live_signal_ids_by_broker_order_id,
                        self.account_config_id,
                        str(order_id),
                    )
                    if len(owner_ids) > 1:
                        # Ambiguous ownership - broker_order_id is indexed,
                        # not unique, so recovered duplicates can share one.
                        # The deal may be ours or a broker-side close and
                        # booking either way risks the wrong ledger side:
                        # flag it for an operator instead of guessing.
                        self._flag_ledger_reconciliation(
                            self._fill_symbol_name(
                                order_id=order_id, order=None, deal=deal
                            )
                            or "",
                            LedgerReconciliationCause.AMBIGUOUS_BROKER_ORDER_ID,
                            {
                                "position_id": position_id,
                                "deal_id": deal_id,
                                "order_id": str(order_id),
                                "owner_signal_ids": owner_ids,
                                "deal_timestamp_ms": (
                                    self._resolve_execution_timestamp_ms(
                                        order=None, deal=deal
                                    )
                                ),
                                "source": "reconcile",
                            },
                            flagged_ids=flagged_deal_ids,
                        )
                        own_order_cache[order_id] = True
                        return 0
                    own_order_cache[order_id] = bool(owner_ids)
            if own_order_cache[order_id]:
                return 0
        if self._pending_close_position_active(position_id):
            # A ClosePositionReq submit for this position is still in flight
            # (or its outcome is unknown): this deal may be OUR close, whose
            # broker order id is not yet attributable - booking it here
            # would mis-book our own exit as a broker-side close, the exact
            # bug the pending mark exists to prevent. Defer the deal's
            # window instead of booking or flagging it.
            deferred_close_deals.append(deal)
            return 0
        if position_id not in parent_cache:
            parent_cache[position_id] = await self._resolve_position_parent_signal(
                position_id, order_window=order_window, pace=pace
            )
        parent_signal_id, cause = parent_cache[position_id]
        symbol = ""
        if parent_signal_id is None:
            symbol = (
                self._fill_symbol_name(order_id=order_id, order=None, deal=deal) or ""
            )
            self._flag_ledger_reconciliation(
                symbol,
                cause,
                {
                    "position_id": position_id,
                    "deal_id": deal_id,
                    "order_id": str(order_id or ""),
                    "deal_timestamp_ms": self._resolve_execution_timestamp_ms(
                        order=None, deal=deal
                    ),
                    "source": "reconcile",
                },
                flagged_ids=flagged_deal_ids,
            )
            return 0
        order = None
        if order_id is not None:
            if order_id not in order_cache:
                order_cache[order_id] = await self._fetch_order_details(
                    order_id, pace=pace
                )
            order = order_cache[order_id]
        if dedupe_key is None:
            return 0
        persisted_qty, failure = await self._persist_position_close_fill(
            parent_signal_id=parent_signal_id,
            order=order,
            deal=deal,
            order_id=order_id,
            dedupe_key=dedupe_key,
        )
        if failure is not None:
            symbol = (
                self._fill_symbol_name(order_id=order_id, order=order, deal=deal) or ""
            )
            self._flag_ledger_reconciliation(
                symbol,
                failure,
                {
                    "position_id": position_id,
                    "deal_id": deal_id,
                    "order_id": str(order_id or ""),
                    "deal_timestamp_ms": self._resolve_execution_timestamp_ms(
                        order=None, deal=deal
                    ),
                    "parent_signal_id": parent_signal_id,
                    "source": "reconcile",
                },
                flagged_ids=flagged_deal_ids,
            )
            return 0
        if deal_id in flagged_deal_ids:
            # The booking attempt succeeded for a deal an earlier process
            # flagged: supersede the flag as resolved-by-booking so the
            # account:symbol stops counting as unreconciled - but only when
            # every other outstanding flag on the target is booked too.
            await self._resolve_booked_ledger_flag(
                self._fill_symbol_name(order_id=order_id, order=order, deal=deal)
                or "",
                deal_id,
                parent_signal_id=parent_signal_id,
                persisted_qty=persisted_qty,
            )
        if persisted_qty > 0.0:
            logger.info(
                "Reconciled missed cTrader broker-side position close fill",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "parent_signal_id": parent_signal_id,
                        "close_signal_id": broker_close_signal_id(parent_signal_id),
                        "position_id": position_id,
                        "order_id": str(order_id or ""),
                        "deal_id": deal_id,
                        "filled_qty": persisted_qty,
                    }
                },
            )
            return 1
        return 0

    async def _resolve_booked_ledger_flag(
        self,
        symbol: str,
        deal_id: int,
        *,
        parent_signal_id: str,
        persisted_qty: float,
    ) -> None:
        """Supersede ``ledger_reconciliation_required`` flags as resolved-by-booking.

        The flag's audit row is never touched (the trail is append-only); a
        ``ledger_reconciliation_resolved`` row for the same ``account:symbol``
        target is what stops the flag counting as unresolved. Resolution is
        per account+symbol, NOT per deal, so it is only written when it is
        both needed and safe: every flag still outstanding on the target must
        name a deal the ledger has already booked, with a cause a booking can
        clear. One unattributable sibling, one deterministic flag
        (``ambiguous_parent``, ``no_position_id``, ``unusable_*``) or one
        flag without a deal id keeps the whole target unresolved - resolving
        anyway would silently clear flags this booking says nothing about
        and lift the loss-breaker halt with the ledger still wrong.
        """
        if not symbol or not self.account_config_id:
            return
        outstanding = await asyncio.to_thread(
            list_outstanding_ledger_flag_details,
            self.account_config_id,
            symbol,
        )
        if not outstanding:
            # Already resolved (or never flagged): writing another resolution
            # row would only grow the audit trail and re-supersede nothing.
            return
        required_keys: set[str] = set()
        for detail in outstanding:
            cause = str(detail.get("cause") or "")
            if cause in _LEDGER_FLAG_UNRESOLVABLE_CAUSES or cause.startswith(
                "unusable_"
            ):
                return
            try:
                flagged_deal_id = int(detail.get("deal_id") or 0)
            except (TypeError, ValueError):
                return
            if flagged_deal_id <= 0:
                return
            deal_key = ledger_writer.ctrader_deal_dedupe_key(flagged_deal_id)
            # ``flagged_deal_id > 0`` above guarantees a key; the ``None``
            # branch only narrows the Optional return for the type checker.
            if deal_key is not None:
                required_keys.add(deal_key)
        present = await asyncio.to_thread(
            live_execution_dedupe_keys_present, required_keys
        )
        if required_keys - present:
            return
        outcome = (
            f"booked {persisted_qty}"
            if persisted_qty > 0.0
            else "already recorded"
        )
        parent = f" under parent {parent_signal_id}" if parent_signal_id else ""
        booked_ids = ", ".join(sorted(required_keys))
        await asyncio.to_thread(
            resolve_ledger_reconciliation_flag,
            account_id=self.account_config_id,
            symbol=symbol,
            actor="live-runner",
            note=(
                f"cTrader broker-close deal {deal_id}{parent} {outcome} "
                f"by the broker-close reconcile; clears booked flags {booked_ids}"
            ),
        )

    async def _pace_broker_read(self, pacer: dict[str, Any]) -> None:
        """Space one broker read below the documented 5/s historical limit.

        ``pacer`` is a per-pass dict carrying ``last_request_at``; deal-list,
        order-list-by-position and order-details reads during a reconcile
        pass all share it, so the combined rate stays under the cap.
        """
        interval = float(self._broker_close_deal_list_min_interval_seconds or 0.0)
        if interval <= 0:
            return
        now = time.monotonic()
        last = float(pacer.get("last_request_at") or 0.0)
        earliest = last + interval if last > 0 else now
        if now < earliest:
            await asyncio.sleep(earliest - now)
        pacer["last_request_at"] = time.monotonic()

    async def _acquire_broker_close_deal_list_request(
        self, budget: dict[str, Any]
    ) -> bool:
        """Take one deal-list request slot and pace it below the broker limit."""
        if budget["exhausted"]:
            return False
        remaining = int(budget["remaining"])
        if remaining <= 0:
            budget["exhausted"] = True
            return False
        budget["remaining"] = remaining - 1
        await self._pace_broker_read(budget)
        return True

    async def _fetch_broker_close_deal_window(
        self,
        start_ms: int,
        end_ms: int,
        *,
        budget: dict[str, Any],
        depth: int = 0,
    ) -> list[Any] | None:
        """One deal-list window, halved while the broker reports ``hasMore``.

        ``None`` means this range could not be covered - the fetch failed or
        the request budget was already spent - and the caller keeps the range
        pending for a later pass. ``budget`` is the per-pass request
        cap/pacer, and ``depth`` bounds ``hasMore`` subdivision so a
        pathological account cannot turn one window into a request storm.
        """
        if not await self._acquire_broker_close_deal_list_request(budget):
            return None
        request = self._ProtoOADealListReq()
        request.ctidTraderAccountId = self.ctid_trader_account_id
        request.fromTimestamp = int(start_ms)
        request.toTimestamp = int(end_ms)
        request.maxRows = BROKER_CLOSE_RECONCILE_MAX_ROWS
        try:
            response = await self._send_request_with_refresh_retry(
                request, timeout_seconds=20
            )
        except _ctrader_adapter.CTraderApiError as exc:
            self._raise_terminal_auth_from_api_error(exc)
            logger.info(
                "cTrader deal-list fetch failed during broker-close reconcile",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "from_ms": start_ms,
                        "to_ms": end_ms,
                        "error": str(exc),
                    }
                },
            )
            return None
        except Exception as exc:  # except-kind: money-decision
            is_timeout, _ = _ctrader_adapter._classify_deferred_response_timeout(exc, str(exc))
            if not (
                is_timeout
                or isinstance(exc, (TimeoutError, ConnectionError, OSError))
            ):
                raise
            logger.info(
                "cTrader deal-list fetch failed during broker-close reconcile",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "from_ms": start_ms,
                        "to_ms": end_ms,
                        "error": str(exc),
                    }
                },
            )
            return None
        if not isinstance(response, self._ProtoOADealListRes):
            logger.warning(
                "Unexpected deal-list response during broker-close reconcile",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "from_ms": start_ms,
                        "to_ms": end_ms,
                        "response_type": type(response).__name__,
                    }
                },
            )
            return None
        deals = list(getattr(response, "deal", []) or [])
        if getattr(response, "hasMore", False):
            can_subdivide = (
                end_ms - start_ms > BROKER_CLOSE_RECONCILE_MIN_WINDOW_MS
                and depth < BROKER_CLOSE_RECONCILE_MAX_SUBDIVISION_DEPTH
                and not budget["exhausted"]
            )
            if can_subdivide:
                # maxRows truncated the window: page deeper instead of
                # accepting the miss. Halving keeps every sub-window under
                # the row cap where the account's deal rate allows it.
                mid_ms = start_ms + (end_ms - start_ms) // 2
                first = await self._fetch_broker_close_deal_window(
                    start_ms, mid_ms, budget=budget, depth=depth + 1
                )
                second = await self._fetch_broker_close_deal_window(
                    mid_ms, end_ms, budget=budget, depth=depth + 1
                )
                if first is None or second is None:
                    # A sub-range could not be fetched (timeout or the request
                    # budget ran out mid-subdivision). The parent's rows are
                    # still real coverage - keep them plus whichever half
                    # succeeded, and record each missing half as UNCOVERED so
                    # the scan cursor re-queues it next pass: a failed fetch
                    # is transient, and losing the range here would strand a
                    # close the old flat-window rescan used to heal.
                    gathered = list(deals)
                    if first is not None:
                        gathered.extend(first)
                    if second is not None:
                        gathered.extend(second)
                    if first is None:
                        budget["failed_ranges"].append(
                            (int(start_ms), int(mid_ms))
                        )
                    if second is None:
                        budget["failed_ranges"].append(
                            (int(mid_ms), int(end_ms))
                        )
                    return gathered
                return first + second
            # The window still reports more rows than one response can carry
            # and subdivision is exhausted. A spent request budget is
            # transient - the range goes back on the cursor. A depth or width
            # cap cannot be fixed by rescanning, so it is recorded as
            # unpageable for the pass-level warning/alert instead.
            if budget["exhausted"]:
                budget["failed_ranges"].append((int(start_ms), int(end_ms)))
            else:
                budget["truncated_ranges"].append((int(start_ms), int(end_ms)))
        return deals

    @staticmethod
    def _merge_scan_ranges(ranges: list[list[int]]) -> list[list[int]]:
        """Sort ``[from, to)`` deal-time ranges and merge overlapping ones.

        Invalid or empty ranges are dropped; the result is sorted by ``from``.
        """
        return merge_scan_ranges(ranges)

    async def _broker_close_scan_pending_ranges(
        self, *, floor_ms: int, now_ms: int
    ) -> list[list[int]]:
        """The deal-time ranges this pass still has to cover, newest first.

        The persisted cursor says which ``[from, to)`` ranges earlier passes
        left uncovered; this pass adds the fresh gap since the last covered
        top (overlapped by ``BROKER_CLOSE_SCAN_CURSOR_OVERLAP_MS`` so a deal
        the deal list had not yet shown is not skipped forever), any band a
        moved floor reopened, and a small window around every
        transiently-flagged deal whose fill is not already booked, so its
        booking attempt is retried even when its original window is already
        covered. Ranges are clamped to ``[floor_ms, now_ms]`` and merged
        before scanning.
        """
        try:
            state = (
                await asyncio.to_thread(
                    _ctrader_adapter.get_live_adapter_state,
                    self.account_config_id,
                    BROKER_CLOSE_SCAN_STATE_KEY,
                )
                or {}
            )
        except Exception as exc:  # except-kind: money-decision
            # A state read failure must not abort the pass: degrade to the
            # full floor..now scan, which is what a missing cursor means.
            logger.warning(
                "cTrader broker-close scan cursor unreadable; scanning the "
                "full range this pass",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "error": str(exc),
                    }
                },
            )
            state = {}
        try:
            flag_entries = await asyncio.to_thread(
                list_live_ledger_reconciliation_flag_entries,
                self.account_config_id,
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "cTrader broker-close flag retry lookup failed; flagged "
                "deals are not re-queued this pass",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "error": str(exc),
                    }
                },
            )
            flag_entries = []
        flagged_windows = broker_close_flagged_retry_windows(flag_entries)
        retry_deal_ids = {deal_id for deal_id, _ in flagged_windows if deal_id > 0}
        booked_deal_ids: set[int] = set()
        if retry_deal_ids:
            # A deal the ledger already booked needs no retry window: its
            # flag is stale bookkeeping, and re-fetching it on every pass
            # (and every reconnect) is what used to rewrite resolution rows.
            # The deal id is kept next to its key rather than parsed back out
            # of the stored string, so a key-format change cannot misread it.
            retry_keys = {
                deal_id: key
                for deal_id in retry_deal_ids
                if (key := ledger_writer.ctrader_deal_dedupe_key(deal_id))
                is not None
            }
            booked_keys = await asyncio.to_thread(
                live_execution_dedupe_keys_present, set(retry_keys.values())
            )
            booked_deal_ids = {
                deal_id for deal_id, key in retry_keys.items() if key in booked_keys
            }
        return broker_close_scan_pending_ranges(
            state,
            flagged_windows,
            booked_deal_ids,
            floor_ms=floor_ms,
            now_ms=now_ms,
        )

    async def _reconcile_broker_side_closes(
        self,
        *,
        not_before_ms: int | None = None,
        open_lots: list[dict[str, Any]] | None = None,
    ) -> int:
        """Backfill position closes the stream never delivered (#144).

        The per-signal pass above only re-reads orders this platform submitted;
        a broker-side close has no signal, so it is invisible there. The account
        deal list is the only place it shows up.

        The scan pages BACKWARDS in ``BROKER_CLOSE_RECONCILE_WINDOW_MS`` windows
        over the deal-time ranges that are not yet covered, from ``now``
        towards a floor: the oldest ledger lot still holding quantity minus
        ``BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS`` - a close can only belong to
        a position the ledger still holds - and never below ``now -
        BROKER_CLOSE_RECONCILE_MAX_LOOKBACK_MS``. Coverage is tracked per
        account in ``live_adapter_state``: a pass that the request budget or
        a failure cuts short leaves the uncovered ranges pending, so the next
        pass resumes further back instead of rescanning the newest windows
        and starving the oldest ones. Newest-first ordering means recent
        closes are still covered before older ranges, and deals flagged for
        a transient cause get their windows re-queued every pass. Deal-list,
        order-list and order-details requests are capped and paced per pass;
        ``hasMore`` subdivision is depth-bounded. Anything older than the
        floor, truncated by ``hasMore``/budget, or unattributable is still
        left to the ledger-mismatch alert and operator reconciliation rather
        than booked from a stale snapshot.
        """
        if (
            self._ProtoOADealListReq is None
            or self._ProtoOADealListRes is None
            or self._ProtoOADealStatus is None
        ):
            return 0
        now_ms = int(time.time() * 1000)
        floor_ms = now_ms - BROKER_CLOSE_RECONCILE_WINDOW_MS
        order_window_from_ms: int | None = floor_ms
        # Oldest deal timestamp that could still be an open lot's close; the
        # coverage alert fires only when an uncovered range reaches it.
        exposure_from_ms = floor_ms
        if not_before_ms is not None:
            signal_floor_ms = int(not_before_ms) - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
            lookback_floor_ms = now_ms - BROKER_CLOSE_RECONCILE_MAX_LOOKBACK_MS
            floor_ms = max(lookback_floor_ms, min(floor_ms, signal_floor_ms))
            exposure_from_ms = signal_floor_ms
            # Attribution needs the opening order even when the open lot is
            # older than the deal-list lookback cap: the order-by-position
            # window follows the lot, not the truncated scan floor.
            order_window_from_ms = max(0, signal_floor_ms)
            if signal_floor_ms < lookback_floor_ms:
                affected_lots = [
                    lot
                    for lot in (open_lots or [])
                    if (_ctrader_adapter._lot_timestamp_ms(lot) or 0)
                    - BROKER_CLOSE_RECONCILE_OPEN_MARGIN_MS
                    < lookback_floor_ms
                ]
                logger.warning(
                    "cTrader broker-close reconcile floor truncated by the "
                    "maximum lookback; older closes are not reconciled this pass",
                    extra={
                        "data": {
                            "account_id": self.account_config_id,
                            "max_lookback_ms": BROKER_CLOSE_RECONCILE_MAX_LOOKBACK_MS,
                            "oldest_open_exposure_ms": int(not_before_ms),
                            "symbols": sorted(
                                {
                                    str(lot.get("symbol") or "").strip().upper()
                                    for lot in affected_lots
                                    if str(lot.get("symbol") or "").strip()
                                }
                            )[:10],
                            "signal_ids": sorted(
                                {
                                    str(lot.get("signal_id") or "")
                                    for lot in affected_lots
                                    if str(lot.get("signal_id") or "")
                                }
                            )[:10],
                        }
                    },
                )
        order_window = (
            (int(order_window_from_ms), now_ms)
            if order_window_from_ms is not None
            else None
        )
        budget: dict[str, Any] = {
            "remaining": BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS,
            "last_request_at": 0.0,
            "exhausted": False,
            "truncated_ranges": [],
            "failed_ranges": [],
        }
        pending = await self._broker_close_scan_pending_ranges(
            floor_ms=floor_ms, now_ms=now_ms
        )
        deals: list[Any] = []
        # id(deal) -> the top-level ``[from, to)`` window that returned it:
        # the fallback retry window for a deal whose own timestamp is
        # unreadable when its processing fails. ``id`` keys are safe only
        # because ``deals`` keeps every deal object alive for the whole pass.
        deal_scan_ranges: dict[int, list[int]] = {}
        remaining_pending: list[list[int]] = []
        consecutive_failures = 0
        stop_scan = False
        for pending_range in pending:
            if stop_scan:
                remaining_pending.append(list(pending_range))
                continue
            range_start = int(pending_range[0])
            range_end = int(pending_range[1])
            window_end = range_end
            while window_end > range_start:
                window_start = max(
                    range_start, window_end - BROKER_CLOSE_RECONCILE_WINDOW_MS
                )
                window_deals = await self._fetch_broker_close_deal_window(
                    window_start, window_end, budget=budget
                )
                if window_deals is None:
                    consecutive_failures += 1
                    remaining_pending.append([range_start, window_end])
                    if (
                        consecutive_failures
                        >= BROKER_CLOSE_SCAN_MAX_CONSECUTIVE_FAILURES
                        or budget["exhausted"]
                    ):
                        stop_scan = True
                    break
                consecutive_failures = 0
                deals.extend(window_deals)
                for fetched in window_deals:
                    deal_scan_ranges[id(fetched)] = [
                        int(window_start),
                        int(window_end),
                    ]
                window_end = window_start
                if budget["exhausted"]:
                    remaining_pending.append([range_start, window_end])
                    stop_scan = True
                    break
        # ``failed_ranges`` are sub-windows a failed or budget-cut fetch left
        # uncovered: they go back on the cursor with the scan leftovers.
        # ``truncated_ranges`` are ``hasMore`` ranges no rescan can page
        # (depth/width caps): alert-only, never persisted.
        uncovered_pending = self._merge_scan_ranges(
            [
                [max(int(start), floor_ms), min(int(end), now_ms)]
                for start, end in (
                    list(remaining_pending) + list(budget["failed_ranges"])
                )
            ]
        )
        truncated_ranges = [
            (int(start), int(end)) for start, end in budget["truncated_ranges"]
        ]
        requests_used = (
            BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS - int(budget["remaining"])
        )
        if truncated_ranges or budget["failed_ranges"]:
            logger.warning(
                "cTrader broker-close reconcile hasMore truncation left deal "
                "ranges uncovered this pass",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "floor_ms": floor_ms,
                        "requests_used": requests_used,
                        "max_requests": BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS,
                        "truncated_count": len(truncated_ranges),
                        "truncated_ranges": truncated_ranges[:10],
                        "failed_count": len(budget["failed_ranges"]),
                        "failed_ranges": [
                            (int(start), int(end))
                            for start, end in budget["failed_ranges"]
                        ][:10],
                    }
                },
            )
        # Process chronologically even though the scan covered windows
        # newest-first: booking order stays deterministic for partial closes.
        deals.sort(
            key=lambda deal: self._resolve_execution_timestamp_ms(
                order=None, deal=deal
            )
        )
        recovered = 0
        parent_cache: dict[int, tuple[str | None, str]] = {}
        order_cache: dict[int, Any | None] = {}
        own_order_cache: dict[int, bool] = {}
        seen_deal_ids: set[int] = set()
        try:
            flagged_deal_ids = (
                await asyncio.to_thread(
                    list_live_ledger_reconciliation_deal_ids,
                    self.account_config_id,
                )
                if deals
                else set()
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "cTrader broker-close flagged-deal lookup failed; flags are "
                "not deduplicated this pass",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "error": str(exc),
                    }
                },
            )
            flagged_deal_ids = set()
        deal_retry_pending: list[list[int]] = []
        # Deals deferred because their position's close submit is still
        # marked pending: never booked, never flagged - their windows go
        # back on the cursor so a later pass retries them.
        deferred_close_deals: list[Any] = []
        try:
            for index, deal in enumerate(deals):
                # Windows abut and subdivided halves can both return a boundary
                # deal; the per-deal work (broker reads + dedupe checks) runs once.
                deal_id = _ctrader_adapter._deal_id_or_none(deal)
                if deal_id is not None:
                    if deal_id in seen_deal_ids:
                        continue
                    seen_deal_ids.add(deal_id)
                try:
                    recovered += await self._reconcile_position_close_deal(
                        deal,
                        parent_cache=parent_cache,
                        order_cache=order_cache,
                        own_order_cache=own_order_cache,
                        flagged_deal_ids=flagged_deal_ids,
                        order_window=order_window,
                        pace=budget,
                        deferred_close_deals=deferred_close_deals,
                    )
                except _ctrader_adapter.CTraderApiError:
                    # This deal and every deal not yet reached stay
                    # unprocessed: their windows go back on the cursor so a
                    # later pass retries them instead of losing the booking.
                    deal_retry_pending.extend(
                        self._broker_close_deal_retry_ranges(
                            deals[index:],
                            deal_scan_ranges,
                            floor_ms=floor_ms,
                            now_ms=now_ms,
                        )
                    )
                    raise
                except Exception as exc:  # except-kind: money-decision
                    deal_retry_pending.extend(
                        self._broker_close_deal_retry_ranges(
                            [deal],
                            deal_scan_ranges,
                            floor_ms=floor_ms,
                            now_ms=now_ms,
                        )
                    )
                    logger.warning(
                        "cTrader broker-close reconcile skipped an unreadable deal",
                        extra={
                            "data": {
                                "account_id": self.account_config_id,
                                "deal_id": deal_id,
                                "error": str(exc),
                            }
                        },
                    )
                except BaseException:  # except-kind: money-decision
                    # ``asyncio.CancelledError`` and ``KeyboardInterrupt``
                    # bypass ``except Exception``: this deal and every deal
                    # not yet reached stay unprocessed, so their windows go
                    # back on the cursor before the interrupt propagates -
                    # the ``finally`` below must never persist a cursor that
                    # marks them covered.
                    deal_retry_pending.extend(
                        self._broker_close_deal_retry_ranges(
                            deals[index:],
                            deal_scan_ranges,
                            floor_ms=floor_ms,
                            now_ms=now_ms,
                        )
                    )
                    raise
        finally:
            # Deferred deals' windows re-join the pending set exactly like
            # failed ones: the cursor may not advance past a deal that was
            # deliberately not booked this pass.
            deal_retry_pending.extend(
                self._broker_close_deal_retry_ranges(
                    deferred_close_deals,
                    deal_scan_ranges,
                    floor_ms=floor_ms,
                    now_ms=now_ms,
                )
            )
            # The cursor advances only now - after every gathered deal was
            # processed or re-queued - so a transient read error can never
            # mark a deal's range covered without booking it.
            final_pending = self._merge_scan_ranges(
                [
                    [max(int(start), floor_ms), min(int(end), now_ms)]
                    for start, end in uncovered_pending + deal_retry_pending
                ]
            )
            await self._persist_broker_close_scan_state(
                final_pending, floor_ms=floor_ms, now_ms=now_ms
            )
        exposure_pending = [
            pair for pair in final_pending if pair[1] > exposure_from_ms
        ]
        unpageable_pending = [
            [int(start), int(end)]
            for start, end in truncated_ranges
            if int(end) > exposure_from_ms
        ]
        if final_pending:
            logger.warning(
                "cTrader broker-close reconcile left deal-time ranges "
                "uncovered; the scan cursor resumes there next pass",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "floor_ms": floor_ms,
                        "pending_count": len(final_pending),
                        "pending_ranges": final_pending[:10],
                        "requests_used": requests_used,
                        "max_requests": BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS,
                    }
                },
            )
        if (exposure_pending or unpageable_pending) and (
            not self._broker_close_coverage_alert_sent
        ):
            logger.error(
                "ALERT: cTrader broker-close reconcile has incomplete deal "
                "coverage; an open lot's close may be hidden in the "
                "uncovered ranges",
                extra={
                    "data": {
                        "alert": "broker_close_coverage_incomplete",
                        "account_id": self.account_config_id,
                        "floor_ms": floor_ms,
                        "exposure_from_ms": exposure_from_ms,
                        "pending_count": len(final_pending),
                        "pending_ranges": final_pending[:10],
                        "unpageable_count": len(unpageable_pending),
                        "requests_used": requests_used,
                        "max_requests": BROKER_CLOSE_RECONCILE_MAX_DEAL_LIST_REQUESTS,
                    }
                },
            )
            self._broker_close_coverage_alert_sent = True
        elif not exposure_pending and not unpageable_pending:
            self._broker_close_coverage_alert_sent = False
        return recovered

    def _broker_close_deal_retry_ranges(
        self,
        deal_subset: list[Any],
        deal_scan_ranges: dict[int, list[int]],
        *,
        floor_ms: int,
        now_ms: int,
    ) -> list[list[int]]:
        """``[from, to)`` windows re-queued for deals whose processing failed.

        A deal with a readable timestamp gets the same narrow window a
        transient flag retry uses; one without falls back to the scan window
        that returned it (a superset, at most one extra deal-list request),
        and finally to the whole scanned band rather than being lost.
        """
        return broker_close_deal_retry_ranges(
            deal_subset,
            deal_scan_ranges,
            lambda deal: self._resolve_execution_timestamp_ms(
                order=None, deal=deal
            ),
            floor_ms=floor_ms,
            now_ms=now_ms,
        )

    async def _persist_broker_close_scan_state(
        self, pending: list[list[int]], *, floor_ms: int, now_ms: int
    ) -> None:
        """Write the scan cursor off the event loop; a DB failure is loud but never fatal.

        ``_ctrader_adapter.set_live_adapter_state`` takes ``BEGIN IMMEDIATE`` with the shared
        30 s busy timeout: run inline it would stall every cTrader connection's
        reactor heartbeats while another writer holds the lock, so it goes
        through ``asyncio.to_thread`` like every other DB call in the pass.
        """
        try:
            await asyncio.to_thread(
                _ctrader_adapter.set_live_adapter_state,
                self.account_config_id,
                BROKER_CLOSE_SCAN_STATE_KEY,
                {
                    "pending": pending,
                    "floor_ms": int(floor_ms),
                    "top_ms": int(now_ms),
                },
            )
        except Exception as exc:  # except-kind: money-decision
            logger.error(
                "cTrader broker-close scan cursor could not be persisted; "
                "the next pass rescans from the previous cursor",
                extra={
                    "data": {
                        "account_id": self.account_config_id,
                        "error": str(exc),
                    }
                },
            )



# ``ctrader_adapter`` imports this module for the mixin, so the import has to
# come last: by the time the moved code runs, the adapter module is fully
# loaded and every ``_ctrader_adapter.<name>`` resolves.
import live_runner.ctrader_adapter as _ctrader_adapter  # noqa: E402
