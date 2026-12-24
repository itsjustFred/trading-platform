from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import re
import time
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import pandas as pd
from alpaca.trading.enums import OrderClass
from alpaca.trading.requests import ReplaceOrderRequest, StopLossRequest, TakeProfitRequest

from live_runner.account_order_lock import (
    AccountOrderLockTimeoutError,
    account_order_placement,
)
from live_runner.accounts_env import resolve_env_value
from live_runner.accounts_store import (
    get_live_adapter_state,
    set_live_adapter_state,
    update_live_adapter_state,
)
from live_runner.alpaca_fees import (
    ACTIVITY_WINDOW_OVERLAP,
    CFEE_LOOKBACK_MARGIN,
    COMMISSION_BACKFILL_LOOKBACK,
    CRYPTO_FILL_SCAN_UNKNOWN,
    cfee_created_at,
    earliest_crypto_fill_at,
    fee_fill_window_start,
    fetch_account_activities,
    has_earlier_account_activity,
    plan_commission_backfill,
    select_activity_window,
)
from live_runner.base_adapter import (
    EXIT_ONLY_RISK_SIZING_MODE,
    EXIT_REPROTECTION_METADATA_KEY,
    ORDER_STATE_FILLED,
    ORDER_STATE_TERMINAL,
    ORDER_STATE_WORKING,
    BaseLiveAdapter,
    BrokerOrderView,
    ControlOutcome,
    InstrumentSpec,
    LivePipValue,
    LiveQuote,
    ProtectiveStop,
    coerce_positive_live_qty,
    live_quote_time_rule,
    order_not_submitted,
    protective_stop_is_oversized,
    round_pending_level_to_tick,
    validate_live_quote_prices,
)
from live_runner.brokers.alpaca import (
    ACCOUNT_BLOCK_RE,
    ACCOUNT_ID_ENV,
    ACCOUNT_NUMBER_ENV,
    API_KEY_ENV,
    BROKER_LOGIN_ENV,
    ENDPOINT_ENV,
    PAPER_ENV,
    SECRET_KEY_ENV,
)
from live_runner.control_state import (
    list_live_control_audit,
    record_live_control_audit,
)
from live_runner.exit_signals import floor_exit_qty_to_step
from live_runner.late_pending_fills import report_late_pending_fill
from live_runner.ledger import writer as ledger_writer
from live_runner.ledger.store import (
    BROKER_CLOSE_REASON_ALPACA_LEG,
    BROKER_CLOSE_REASON_ALPACA_REPROTECT_CLOSE,
    BROKER_CLOSE_REASON_ALPACA_STOP_LEG,
    BROKER_CLOSE_REASON_ALPACA_TARGET_LEG,
    apply_live_execution_commissions,
    broker_close_signal_id,
    clear_live_signal_metadata_key,
    clear_superseded_exit_reprotection_markers,
    earliest_live_open_lot_entry_timestamp,
    earliest_live_signal_timestamp,
    find_latest_filled_live_entry_signals,
    flag_live_ledger_reconciliation,
    get_account_net_filled_qty_by_deployment,
    get_live_signal_account_id,
    get_live_signal_broker_order_id,
    get_live_signal_filled_qty,
    get_live_signal_filled_qty_for_broker_order,
    get_live_signal_metadata,
    get_live_signal_reconciliation_cursor,
    list_live_account_open_position_lots,
    list_live_executions_for_broker_orders,
    list_live_executions_missing_commission,
    list_live_signal_ids_for_reconciliation,
    list_pending_exit_reprotections,
    record_live_broker_side_close_fill,
    save_live_execution,
    save_live_execution_up_to_cumulative,
    save_live_signal,
    set_live_signal_broker_order_id,
    update_exit_reprotection_marker,
)
from live_runner.ledger.writer import LedgerReconciliationCause
from live_runner.pending_entries import pending_entry_spec
from live_runner.refused_stops import (
    DEFERRED_RESTORE_KEY,
    EXIT_SHORTFALL_COUNTED_KEY,
    MARKET_CLOSE_KEY,
    REFUSED_STOPS_KEY,
    RefusedStop,
    StopPlacementFailure,
    add_refused_stop,
    exit_shortfall,
    marker_levels_are_single,
    parse_refused_stops,
    reduce_closed_stops,
    refusal_says_through_market,
    refused_stop_from_levels,
    refused_stop_rows,
    stop_is_through_market,
)
from live_runner.symbol_class import (
    UnclassifiableSymbolError,
    canonical_crypto_symbol,
    classify_symbol,
)
from risk.models import is_unbounded_tp
from risk.signal_levels import (
    SL_METADATA_KEYS,
    TP_METADATA_KEYS,
    resolve_signal_level,
)
from shared import venue_calendar
from shared.alpaca_symbols import (
    classify_alpaca_symbol,
    crypto_pair_key,
    split_crypto_pair,
)
from shared.booleans import parse_bool_env
from shared.constants import DATA_DIR
from shared.fill_keys import canonical_utc_timestamp
from shared.logging import get_logger
from shared.lot_grid import floor_qty_to_step
from shared.models import (
    PRICE_ABSENT,
    PRICE_DERIVED,
    PRICE_OBSERVED,
    PRICE_SENT_BAD,
    LiveExecution,
    LiveSignal,
)
from shared.money import MoneyParseError, parse_money, parse_optional

logger = get_logger("live-runner")

#: Overnight Reg T ceiling for marginable stocks: Alpaca's ``multiplier`` = 4
#: is intraday buying power only, so positions that may be held overnight are
#: capped at 2x equity. No platform order is marked intraday-only.
_ALPACA_OVERNIGHT_MAX_LEVERAGE = 2.0

#: Newest orders requested per lookup of held bracket stop legs (Alpaca's maximum is 500).
_ALPACA_HELD_LEG_LOOKUP_LIMIT = 500
#: ``status=all`` listings paginate backwards with ``until``; this caps the
#: total orders scanned so a pathological account fails closed instead of
#: looping forever (25 pages = 12,500 orders).
_ALPACA_ORDER_LOOKUP_MAX_PAGES = 25
#: Safety margin subtracted from ledger-derived ``after`` bounds so broker
#: clock skew or a slow signal-to-submit path can never exclude the very
#: order the bound was computed from (#350 review).
_ORDER_SCAN_AFTER_MARGIN = timedelta(minutes=5)
#: ``live_adapter_state`` key holding the re-protect reconcile ``after`` bound.
_REPROTECT_RECONCILE_STATE_KEY = "alpaca_reprotect_reconcile_after"
#: ``live_adapter_state`` key holding the stop restores a flatten could not
#: complete yet (#686), so a daemon restart does not forget a naked position.
_PENDING_STOP_RESTORE_STATE_KEY = "alpaca_pending_stop_restores"
#: Bound on remembered ``close_position`` order ids used to classify flatten
#: fills (#350 review); flattens are rare events, so this only guards leaks.
_FLATTEN_ORDER_ID_LIMIT = 500
#: Bound on remembered unsettled entry-parent cancels (#649). A stuck cancel
#: is rare, so this only guards leaks.
_UNSETTLED_ENTRY_CANCEL_LIMIT = 500
#: Tries the #649 follow-up gives a re-protection that placed nothing before
#: it gives up with a CRITICAL (#699 re-check).
_REPROTECT_FOLLOW_UP_ATTEMPTS = 3
#: How long a ``close_position`` submit counts as "in flight" for fill
#: attribution: the stream can deliver the fill before the HTTP response
#: hands back the broker order id to remember (#350 review).
_FLATTEN_IN_FLIGHT_TTL_SECONDS = 120.0
#: Connect-time marker replay attempts when the account order-placement lock
#: stays busy past its bound, and the pause between them. After the last
#: attempt the markers wait for the next connect (#350 review).
_RECOVERY_LOCK_ATTEMPTS = 3
_RECOVERY_LOCK_RETRY_SECONDS = 30.0
#: Bounded re-reads of the exit order after a partial exit's re-place, to
#: spend the ``exit_reprotection`` marker once the exit proves terminal and
#: fully filled (#350 review S-A). Two 0.5 s sleeps total ~1 s - the caller
#: holds the account order lock, so the wait stays well under ~1.5 s.
_EXIT_MARKER_REREAD_ATTEMPTS = 3
_EXIT_MARKER_REREAD_INTERVAL_SECONDS = 0.5
#: Minimum seconds between protective-stop maintenance scans on the periodic
#: path; the connect-time recovery always scans. The scan is a paged
#: ``status=all`` history read, so it is throttled rather than run on every
#: daemon tick.
_EXPIRED_STOP_HEAL_INTERVAL_SECONDS = 300.0
#: Bound on the account order-placement lock wait for the periodic heal: a
#: busy account skips the pass (the next one retries) rather than stalling
#: the maintenance loop.
_EXPIRED_STOP_HEAL_LOCK_TIMEOUT_SECONDS = 30.0
#: Audit action for the protective-stop self-heal.
_EXPIRED_STOP_HEAL_AUDIT_ACTION = "alpaca_expired_entry_stop_heal"
#: Audit action written when the heal cancels a working stop ahead of its
#: aged-order expiry. The row is the durable proof - surviving a restart -
#: that a later ``canceled`` order was canceled BY US for replacement, so the
#: next process heals it instead of reading an unproven operator cancel.
_EXPIRED_STOP_REPLACE_CANCEL_ACTION = "alpaca_expired_stop_replace_cancel"
#: Why ``_replace_expiring_stop`` cancels and re-places a working stop: the
#: maintenance pass replaces one nearing Alpaca's aged cancel, the trailing
#: loop resizes one that covers more than the position holds (#258).
_REPLACE_PURPOSE_AGED = "aged_replace"
_REPLACE_PURPOSE_RESIZE = "resize"
#: The stop is already gone: Alpaca cancels it when its take-profit fills in part (#920).
_REPLACE_PURPOSE_PARTIAL_TARGET = "partial_take_profit"
_REPLACE_PURPOSES = frozenset(
    {_REPLACE_PURPOSE_AGED, _REPLACE_PURPOSE_RESIZE, _REPLACE_PURPOSE_PARTIAL_TARGET}
)
#: How long a replace-cancel intent stays heal-eligible proof. The cancel
#: and the replacement are seconds apart, but the intent must outlive any
#: plausible restart gap - a week covers outages and long weekends. It
#: cannot bless a different order: broker order ids are unique, and the
#: order it names is already terminal, so it cannot be canceled twice.
_EXPIRED_STOP_REPLACE_CANCEL_INTENT_TTL = timedelta(days=7)
#: Alpaca's aged-order policy cancels a GTC order ~90 days after creation;
#: ``expires_at`` is the broker's own schedule when it reports one.
_PROTECTIVE_ORDER_AGED_TTL = timedelta(days=90)
#: Re-place a working protective order this far before its aged cancel. Five
#: calendar days covers any three-session gap, holiday weekends included -
#: the safe lead window the maintainer asked for.
_PROTECTIVE_ORDER_REPLACE_LEAD = timedelta(days=5)
#: A ``canceled`` protective order counts as the aged-policy cancel only when
#: ``canceled_at`` lands this close to the scheduled expiry (the policy
#: submits its cancel at ~16:15 ET on the expiry day). An operator or our own
#: cancel at any other time is NOT proven: alert, never heal.
_AGED_CANCEL_PROOF_BEFORE = timedelta(hours=12)
_AGED_CANCEL_PROOF_AFTER = timedelta(hours=36)
#: Quote freshness bound for the through-market close decision: the quote
#: must be this recent or the heal refuses to guess and stays fail-closed.
_HEAL_QUOTE_MAX_AGE_SECONDS = 60.0
#: Attempts to resolve a lost close submit by ``client_order_id`` before
#: alerting: a just-accepted order can read absent for a moment while the
#: broker's index catches up, and a false ``heal_close_place_failed`` on a
#: live market close is a misleading ERROR.
_HEAL_CLOSE_LOOKUP_ATTEMPTS = 3
_HEAL_CLOSE_LOOKUP_RETRY_SECONDS = 0.5
#: How long the market close of a refused stop (#770) may work before one alert says
#: its fill is still unproven. A market order in an open session fills in seconds.
_CLOSE_UNPROVEN_ALERT_SECONDS = 60.0
#: How long a cancel that outlasted the exit's wait may keep listing the order as working
#: before the order counts as protection that stayed. ``pending_cancel`` never does.
_DEFERRED_RESTORE_SETTLE_SECONDS = 900.0

#: Terminal states in which an order left the book without executing. Only these let a
#: refuse-cancel be excused: a ``filled``/``partially_filled`` order executed (a stop that
#: fills on a position that is already flat opens a short), a ``done_for_day`` order is only
#: out for the session and resumes with the next one, and a row nobody could read proves
#: nothing. alpaca-py 0.44.0's ``OrderStatus`` defines no "done" - its end-of-day state is
#: ``done_for_day`` - so there is nothing here for a shorter spelling to match. Verified on
#: paper 2026-11-20: the leg Alpaca removes as the OCO sibling of a cancelled take profit
#: is still readable by id, as ``canceled``.
_GONE_WITHOUT_EXECUTING = frozenset({"canceled", "expired", "rejected"})

#: Alpaca rejects sub-penny prices: two decimals at or above $1, four below
#: ("sub-penny increment does not fulfill minimum pricing criteria", HTTP 422).
_ALPACA_TICK_AT_OR_ABOVE_ONE = Decimal("0.01")
_ALPACA_TICK_BELOW_ONE = Decimal("0.0001")


def _alpaca_tick(price: float | Decimal) -> Decimal:
    """Alpaca's price increment at ``price``."""
    return _ALPACA_TICK_AT_OR_ABOVE_ONE if price >= 1 else _ALPACA_TICK_BELOW_ONE

#: ``AlpacaLiveAdapter._earliest_crypto_fill_at`` before its one-time FILL-history scan ran.
_CRYPTO_FILL_SCAN_PENDING = object()

_EXTENDED_HOURS_BRACKET_MESSAGE = (
    "Extended-hours entry with mandatory SL/TP is not supported: "
    "the broker rejects bracket orders with extended_hours enabled "
    "(signal_id={signal_id}, symbol={symbol})."
)

#: Order statuses that account for an expected order without proving it is
#: still working (#303 reconciliation lookups). "Terminal" here means "not a
#: missing-order mismatch", not necessarily final at the broker: done_for_day,
#: stopped and suspended orders are accounted for but can reappear, while an
#: unrecognised status stays "unknown" and fails closed.
_ALPACA_ACCOUNTED_ORDER_STATUSES = frozenset(
    {
        "filled",
        "canceled",
        "expired",
        "rejected",
        "done_for_day",
        "stopped",
        "suspended",
        "replaced",
    }
)
_ALPACA_WORKING_ORDER_STATUSES = frozenset(
    {
        "new",
        "partially_filled",
        "pending_cancel",
        "pending_replace",
        "pending_new",
        "pending_review",
        "accepted",
        "accepted_for_bidding",
        "held",
    }
)

#: Default per-request HTTP timeout for the alpaca-py REST session. alpaca-py
#: exposes no timeout knob; without one a hung socket keeps its executor
#: thread forever, which is how a reconciliation read used to leak workers.
ALPACA_HTTP_TIMEOUT_SECONDS = 30.0


def _install_http_timeout(client: Any, timeout_seconds: float) -> None:
    """Give the alpaca-py REST session a default per-request timeout.

    ``RESTClient`` has no timeout parameter and ``requests.Session`` has no
    session-level default, so the session's ``request`` entry point is wrapped
    once. A hung socket then fails the call instead of pinning an executor
    thread forever.
    """
    session = getattr(client, "_session", None)
    if session is None or getattr(session, "_tp_timeout_installed", False):
        return
    original_request = getattr(session, "request", None)
    if not callable(original_request):
        return

    def _request_with_timeout(method: str, url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", timeout_seconds)
        return original_request(method, url, **kwargs)

    session.request = _request_with_timeout
    session._tp_timeout_installed = True


def _round_bracket_price_toward_entry(price: float, *, entry_price: float) -> float:
    """Round a bracket leg price onto Alpaca's tick, toward the entry.

    Toward the entry, because sizing divided the risk budget by the unrounded
    stop distance: a stop rounded away from the entry would lose more than the
    budget. The take profit uses the same direction so it is never placed
    beyond the level the signal asked for.
    """
    value = Decimal(repr(float(price)))
    tick = _alpaca_tick(value)
    rounding = ROUND_CEILING if float(price) < float(entry_price) else ROUND_FLOOR
    return float(value.quantize(tick, rounding=rounding))


def _round_bracket_levels_in_place(
    metadata: dict[str, Any], *, entry_price: float, signal: LiveSignal
) -> None:
    """Rewrite every SL/TP alias in *metadata* onto Alpaca's tick, toward the entry.

    A level on the wrong side of the entry is refused here, before persistence,
    mirroring the cTrader adapter's ``stop_outward``/``take_outward`` guard: a
    buy's take profit below the entry is an instantly marketable sell limit that
    would flatten the position at once, and sizing only checks the stop side.
    """
    if signal.action not in {"buy", "sell"}:
        raise ValueError(
            f"Unsupported action {signal.action!r} for a bracket entry "
            f"(signal_id={signal.id})."
        )
    buy = signal.action == "buy"
    # Resolve, validate and round BOTH levels before touching metadata: this
    # function rewrites the dict the signal row is persisted from, so a
    # refusal on the second level must not leave the first already rounded.
    rounded_levels: list[tuple[str, tuple[str, ...], float]] = []
    for canonical_key, keys in (
        ("stop_loss", SL_METADATA_KEYS),
        ("take_profit", TP_METADATA_KEYS),
    ):
        level = resolve_signal_level(metadata, keys).price
        if level is None or not math.isfinite(level) or level <= 0:
            # Missing/invalid levels are refused by _resolve_broker_sl_tp.
            continue
        is_stop = canonical_key == "stop_loss"
        # Distance from the entry in the direction the leg must lie: below the
        # entry for a buy's stop and a sell's take profit, above otherwise.
        outward = (entry_price - level) if (buy == is_stop) else (level - entry_price)
        if outward <= 0:
            raise ValueError(
                f"{canonical_key} {level!r} for a {signal.action} of {signal.symbol} is "
                f"on the wrong side of the entry {entry_price!r}; refusing to submit "
                f"(signal_id={signal.id})."
            )
        rounded = _round_bracket_price_toward_entry(level, entry_price=entry_price)
        if (rounded - entry_price) * (level - entry_price) <= 0:
            raise ValueError(
                f"{canonical_key} {level!r} for {signal.symbol} is within one tick "
                f"of the entry {entry_price!r}; refusing to submit "
                f"(signal_id={signal.id})."
            )
        rounded_levels.append((canonical_key, keys, rounded))
    for canonical_key, keys, rounded in rounded_levels:
        for key in keys:
            if key in metadata:
                metadata[key] = rounded
        metadata[canonical_key] = rounded


def _floor_to_whole_shares(qty: float) -> float:
    """Alpaca accepts fractional quantities only for simple orders.

    A bracket/OTO entry with a fractional qty is rejected ("fractional orders
    must have order_class=simple", HTTP 422). Floor, never round up: rounding
    up would exceed the risk-sized quantity. The shared lot-grid floor's
    decimal noise band (1e-6 of a step) can return a value a hair ABOVE a
    real fraction that close to the next whole share -- at most 1e-6 of a
    share, below Alpaca's quantity resolution (#278).
    """
    return floor_qty_to_step(qty, 1.0)


def _normalize_broker_order_id(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    normalized = str(value).strip()
    if not normalized or normalized.lower() in {"none", "null", "false"}:
        return None
    try:
        uuid_value = UUID(normalized)
    except (AttributeError, TypeError, ValueError):
        return None
    if uuid_value.int == 0:
        return None
    return str(uuid_value)


def _control_order_id(value: Any) -> str | None:
    """An order id usable for a control call, without assuming a UUID shape.

    `_normalize_broker_order_id` is deliberately strict because it guards the
    submission path against junk. Control calls only need to name an order the
    broker just returned, and a fake client (or a broker that changes its id
    format) must not be reported as "unidentifiable" for that reason.
    """
    if value is None or isinstance(value, bool):
        return None
    normalized = str(value).strip()
    if not normalized or normalized.lower() in {"none", "null", "false"}:
        return None
    return normalized


def _order_attr(order: Any, name: str, default: Any = None) -> Any:
    if isinstance(order, Mapping):
        return order.get(name, default)
    return getattr(order, name, default)


def _order_legs(order: Any) -> list[Any]:
    legs = _order_attr(order, "legs", None)
    return list(legs) if isinstance(legs, (list, tuple)) else []


def _enum_text(raw: Any) -> str:
    """Lower-case text of an alpaca-py enum or plain string, without any ``Enum.`` prefix."""
    text = str(getattr(raw, "value", raw) or "").strip().lower()
    return text.rsplit(".", 1)[-1]


def _order_status(order: Any) -> str:
    return _enum_text(_order_attr(order, "status", ""))


def _order_symbol(order: Any) -> str:
    return str(_order_attr(order, "symbol", "") or "").strip().upper()


def _order_side(order: Any) -> str:
    """The order's side as ``buy``/``sell``, whether it arrives as an enum or a string."""
    return _enum_text(_order_attr(order, "side", ""))


def _stop_side_text(order: Any) -> str | None:
    """``"buy"``/``"sell"`` from an order's side, or ``None`` when unreadable."""
    side = _order_side(order).strip().lower()
    return side if side in ("buy", "sell") else None


def _order_lookup_symbols(symbol: str) -> set[str]:
    """Every spelling *symbol* can carry in an order listing or held-leg scan.

    ``GetOrdersRequest(symbols=...)`` filters on the spelling the broker
    uses, and the held-leg scan's signal bound reads the spelling the store
    uses - crypto orders say ``BTC/USD`` while a position or a pair key says
    ``BTCUSD`` - so the lookup asks for every form rather than whichever one
    the caller happens to hold.
    """
    spellings = {str(symbol or "").strip().upper()}
    pair = split_crypto_pair(symbol)
    if pair is not None:
        spellings.update({f"{pair[0]}/{pair[1]}", pair[0] + pair[1]})
    spellings.discard("")
    return spellings


def _book_symbol_matches(order_symbol: str, wanted_key: str) -> bool:
    """Whether an order's symbol is the wanted pair-key symbol.

    The comparison runs on ``crypto_pair_key``: Alpaca spells crypto orders
    ``BTC/USD`` while positions and the flatten's symbol set say ``BTCUSD``.
    An empty symbol is a held leg placed through its parent - the readers
    that call this treat it as the wanted symbol's order, never another's.
    """
    return not order_symbol or crypto_pair_key(order_symbol) == wanted_key


def _order_type(order: Any) -> str:
    """The order's type (``stop``, ``limit``, ...), from an enum or a string."""
    raw = _order_attr(order, "order_type", None)
    if raw is None or raw == "":
        raw = _order_attr(order, "type", "")
    text = str(getattr(raw, "value", raw) or "").strip().lower()
    return text.rsplit(".", 1)[-1]


def _late_fill_position_note(order: Any) -> str:
    """What the entry order itself proves about its position's protection (#580)."""
    legs = _order_legs(order)
    if any((_order_filled_qty(leg) or 0.0) > 0.0 for leg in legs):
        return (
            "A protective leg of the order has filled since, so the position may "
            "already be closed."
        )
    if _order_status(order) != "filled":
        return (
            "The entry is only partly filled and the position is kept. Alpaca "
            "activates the order's stop only once it fills completely, so check "
            "the protection."
        )
    if any(
        "stop" in _order_type(leg) and _order_status(leg) in _ALPACA_WORKING_ORDER_STATUSES
        for leg in legs
    ):
        return "The position is kept with its stop."
    return (
        "There is no working stop on the entry order; if the position is still "
        "open, check its protection."
    )


def _flatten_marker_key(symbol: str) -> str:
    """Canonical ``_flatten_in_flight`` key for a symbol in any Alpaca form.

    The marker is written under the position symbol (Alpaca reports crypto
    positions as ``BTCUSD``) but looked up under the order symbol (orders say
    ``BTC/USD``): both normalise to the same canonical crypto form so a crypto
    flatten fill is still attributed (#350 review). Non-crypto symbols pass
    through unchanged, and an unclassifiable one keeps its raw form - the
    lookup then simply misses, which is the fail-closed direction.
    """
    normalized = str(symbol or "").strip().upper()
    try:
        return canonical_crypto_symbol(normalized)
    except UnclassifiableSymbolError:
        return normalized


def _order_submitted_at_utc(order: Any) -> Any:
    """``submitted_at`` normalised to aware UTC.

    alpaca-py can hand back a naive datetime; comparing it against the aware
    ``until``/``after`` bounds raises TypeError mid-pagination (#350 review).
    """
    submitted = _order_attr(order, "submitted_at")
    if isinstance(submitted, datetime) and submitted.tzinfo is None:
        return submitted.replace(tzinfo=timezone.utc)
    return submitted


def _scan_orders_page(
    result: Any, seen: set[str], collected: list[Any]
) -> tuple[Any, int]:
    """Append a ``status=all`` page's unseen orders; return (oldest, new count).

    ``seen`` dedupes ids across pages because ``until`` is inclusive and a
    page boundary can repeat orders. The oldest normalised ``submitted_at``
    is what the next page's ``until`` bound steps past.
    """
    new_on_page = 0
    oldest: Any = None
    for order in result:
        order_id = _control_order_id(_order_attr(order, "id"))
        if order_id is not None:
            if order_id in seen:
                continue
            seen.add(order_id)
        new_on_page += 1
        collected.append(order)
        submitted = _order_submitted_at_utc(order)
        if submitted is not None and (oldest is None or submitted < oldest):
            oldest = submitted
    return oldest, new_on_page


def _order_class_text(order: Any) -> str:
    """The order's class (``bracket``, ``oco``, ...), from an enum or a string."""
    return _enum_text(_order_attr(order, "order_class", ""))


#: Order statuses that order-state readers treat as ended for the current
#: session. ``done_for_day`` belongs here for those readers - it is out for the
#: session - but it resumes with the next one, and ``stopped``/``suspended``
#: are accounted for rather than working yet can reappear, so they stay out.
#: The rest - ``new``, ``accepted``, ``partially_filled``, ``held``,
#: ``pending_*`` - still counts as live for protection purposes (a
#: ``pending_cancel`` order can still fill in a cancel/fill race). This set
#: drives the ancestor walk, the bounded re-reads of an exit or a cancelled
#: entry, and the trailing path's amendable-stop boundary
#: (``_protective_stop_of``); it is NOT the resting boundary
#: (``_SWEEP_GONE_LEG_STATUSES`` below), which the sweeps, the exit plan
#: (``_add_exit_protection_candidate``, #632), its post-cancel re-read
#: (``_working_ids_for_symbol``), ``_iter_working_items`` and the exit markers
#: use. The readers are pinned against their set in
#: ``tests/test_alpaca_adapter.py``.
_TERMINAL_ORDER_STATUSES = frozenset(
    {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"}
)

#: Statuses the flatten verify, orphan sweep and exits may treat as gone. This is a
#: separate denylist, not a reuse of ``_TERMINAL_ORDER_STATUSES``:
#: ``done_for_day`` resumes with the next session, so a leg in that state can
#: still fill and must keep resting here (#606 review). Anything else -
#: ``new``, ``accepted``, ``partially_filled``, ``held``, ``pending_*``, an
#: unreadable ``""`` - still counts as live, so a status nobody has seen yet
#: rests: paper lists an accepted cancel's leg as ``new`` until the cancel
#: settles (#322), and the cost of the conservative reading is a sweep that
#: waits out a window, not a position closed over a leg that can still fill.
#: ``_parents_with_resting_legs`` and ``_list_resting_legs`` keep every leg
#: whose status is *not* here, the exit's post-cancel re-read
#: (``_working_ids_for_symbol``) counts such an item as still working, and
#: ``tests/test_alpaca_adapter.py`` pins the boundary status by status.
_SWEEP_GONE_LEG_STATUSES = frozenset(
    {"filled", "canceled", "expired", "rejected", "replaced"}
)

#: Order classes whose parent is an *entry*, not protection: their legs belong
#: to a pending or just-filled entry and are handled through the filled-parent
#: path, never as standalone reducing orders.
_ENTRY_ORDER_CLASSES = frozenset({"bracket", "oto", "mleg"})


def _distinct_levels(levels: list[float | None]) -> list[float]:
    """The distinct readable prices in ``levels`` (1e-6 absolute tolerance)."""
    distinct: list[float] = []
    for level in levels:
        if level is None:
            continue
        if not any(
            math.isclose(level, kept, rel_tol=0.0, abs_tol=1e-6) for kept in distinct
        ):
            distinct.append(level)
    return distinct


def _single_level(levels: list[float | None]) -> float | None:
    """The one level shared by ``levels``, or ``None`` when absent or ambiguous."""
    distinct = _distinct_levels(levels)
    return distinct[0] if len(distinct) == 1 else None


def _terminal_parent_has_fills(order: Any) -> bool:
    """A canceled/expired entry parent that filled in part protects a real position."""
    if _order_status(order) not in {"canceled", "expired"}:
        return False
    try:
        filled = parse_optional(_order_attr(order, "filled_qty", None))
    except MoneyParseError:
        return True
    return filled is not None and filled > 0


def _nested_order_by_id_filter() -> Any:
    """``GetOrderByIdRequest(nested=True)`` when alpaca-py has it, else ``None``."""
    try:
        from alpaca.trading.requests import GetOrderByIdRequest
    except ImportError:
        # ``ImportError``, not ``ModuleNotFoundError``: a missing NAME inside
        # an importable module raises the former, and the fallback must fire.
        return None
    return GetOrderByIdRequest(nested=True)


def _exit_protection_kind(candidate: Mapping[str, Any]) -> str | None:
    """``stop``/``tp`` for a working reducing order, ``None`` when unrecognised."""
    order_type = str(candidate.get("order_type") or "")
    if "stop" in order_type:
        return "stop"
    if order_type == "limit":
        return "tp"
    return None


class _IdUnionFind:
    """Tiny union-find over string ids, for coverage-unit grouping."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, node: str) -> str:
        parent = self._parent
        parent.setdefault(node, node)
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    def union(self, a: str, b: str) -> None:
        root_a, root_b = self.find(a), self.find(b)
        if root_a != root_b:
            self._parent[root_b] = root_a


def _coverage_unit_ids(candidate: Mapping[str, Any]) -> list[str]:
    """The order ids tying ``candidate`` to the orders covering its shares.

    ``coverage_ids`` links legs that share a (possibly terminal) parent -
    e.g. a filled bracket's TP leg listed top-level and its held SL leg
    reached through ``status=all``. ``cancel_ids`` cannot do this: it
    deliberately skips terminal ancestors, and a top-level leg carries no
    ancestors at all (#350 review: the two legs of one filled bracket used
    to count as 2N covered shares). Candidates built without
    ``coverage_ids`` fall back to the cancel chain plus the order id.
    """
    coverage_ids = candidate.get("coverage_ids")
    fallback_ids = [
        *(candidate.get("cancel_ids") or ()),
        candidate.get("order_id"),
    ]
    return [
        str(item)
        for item in (coverage_ids if coverage_ids is not None else fallback_ids)
        if str(item or "")
    ]


def _covered_exit_protection_qty(candidates: Sequence[Mapping[str, Any]]) -> float:
    """Shares ``candidates`` protect, counting each broker order once.

    An OCO parent and its stop leg are two candidates for the same shares;
    their ``cancel_ids`` chains overlap, so candidates sharing an id form one
    unit and the unit protects the largest quantity among its orders.
    Distinct units (pyramided tranches, or a stop and a take profit placed as
    separate orders) sum. Used to tell "protected, maybe at a moved price"
    apart from "the exit under-filled and shares are naked" (#350 review).
    """
    units = _IdUnionFind()
    keys: list[str] = []
    for candidate in candidates:
        ids = _coverage_unit_ids(candidate)
        key = ids[0] if ids else ""
        keys.append(key)
        for other in ids[1:]:
            units.union(key, other)
    covered: dict[str, float] = {}
    for candidate, key in zip(candidates, keys, strict=True):
        if not key:
            continue
        qty = candidate.get("qty")
        value = (
            float(qty)
            if isinstance(qty, (int, float)) and math.isfinite(qty)
            else 0.0
        )
        root = units.find(key)
        covered[root] = max(covered.get(root, 0.0), value)
    return sum(covered.values())


def _exit_protection_signature(
    candidates: list[dict[str, Any]],
) -> tuple[list[str], float | None, float | None, float | None]:
    """What an exit release depends on: cancel ids and the re-place levels.

    Compared again inside ``_order_book_lock`` so a stop trailing moved (or a
    leg replaced) between planning and release refuses the exit instead of
    cancelling an order the plan no longer describes.
    """
    stops = [c for c in candidates if _exit_protection_kind(c) == "stop"]
    take_profits = [c for c in candidates if _exit_protection_kind(c) == "tp"]
    return (
        sorted({cid for c in candidates for cid in c["cancel_ids"]}),
        _single_level([c["stop_price"] for c in stops]),
        _single_level([c["limit_price"] for c in stops if c["limit_price"] is not None]),
        _single_level([c["limit_price"] for c in take_profits]),
    )


def _ancestor_order_ids(
    order_id: str, ancestors: tuple[Any, ...], *, include_terminal: bool
) -> set[str]:
    """``order_id`` plus its ancestors' ids; terminal ones only if asked."""
    ids = {order_id}
    for ancestor in ancestors:
        if not include_terminal and _order_status(ancestor) in _TERMINAL_ORDER_STATUSES:
            continue
        ancestor_id = _control_order_id(_order_attr(ancestor, "id"))
        if ancestor_id is not None:
            ids.add(ancestor_id)
    return ids


def _ancestor_ids_including_terminal(
    order_id: str, ancestors: tuple[Any, ...]
) -> set[str]:
    return _ancestor_order_ids(order_id, ancestors, include_terminal=True)


def _ancestor_ids_excluding_terminal(
    order_id: str, ancestors: tuple[Any, ...]
) -> set[str]:
    return _ancestor_order_ids(order_id, ancestors, include_terminal=False)


class _ExitProtectionCancelPendingError(RuntimeError):
    """Protection orders still reserve shares after a bounded cancel wait.

    Raised instead of a plain ``RuntimeError`` so the release path knows NOT
    to re-place protection: the orders that refused to cancel still reserve
    the quantity, and restoring would double-reserve it. The persisted
    marker stays and a CRITICAL alert asks for operator action (#350 review).
    """


async def _clear_exit_reprotection_marker(
    signal_id: str, symbol: str, reason: str
) -> None:
    """Best-effort ``exit_reprotection`` marker clear; failure only means replay re-verifies."""
    try:
        await asyncio.to_thread(
            clear_live_signal_metadata_key,
            signal_id,
            EXIT_REPROTECTION_METADATA_KEY,
        )
    except Exception as exc:  # except-kind: money-decision
        logger.debug(
            "Alpaca exit re-protection marker for %s could not be cleared (%s): %r",
            symbol,
            reason,
            exc,
        )


async def _reread_exit_order_until_terminal(
    get_order: Any, order_id: str, *, sleep: Any
) -> tuple[Any, bool]:
    """Re-read ``order_id`` until it reads terminal, bounded.

    Up to ``_EXIT_MARKER_REREAD_ATTEMPTS`` reads
    ``_EXIT_MARKER_REREAD_INTERVAL_SECONDS`` apart, only while the status is
    non-terminal; a terminal status or a failed read ends the loop early.
    Returns ``(fresh, terminal)`` - ``terminal`` is True only when the last
    read proved a terminal status, so a still-working order, an exhausted
    retry budget and an unknown outcome are all indistinguishable to the
    caller: the marker stays.
    """
    fresh: Any = None
    for attempt in range(_EXIT_MARKER_REREAD_ATTEMPTS):
        try:
            fresh = await asyncio.to_thread(get_order, order_id)
        except Exception as exc:  # except-kind: money-decision
            logger.info(
                "Alpaca exit order %s could not be re-read after "
                "re-protect; the marker stays pending: %r",
                order_id,
                exc,
            )
            return fresh, False
        if _order_status(fresh) in _TERMINAL_ORDER_STATUSES:
            return fresh, True
        if attempt + 1 < _EXIT_MARKER_REREAD_ATTEMPTS:
            await sleep(_EXIT_MARKER_REREAD_INTERVAL_SECONDS)
    return fresh, False


def _is_reducing_stop(candidate: Any, wanted_key: str, wanted_side: str) -> bool:
    """Whether *candidate* is a stop on *wanted_side* of the *wanted_key* book.

    The per-order test of ``AlpacaLiveAdapter._has_working_stop``: an empty
    symbol on a held leg is the caller's symbol, so it matches.
    """
    if not _book_symbol_matches(_order_symbol(candidate), wanted_key):
        return False
    order_type = str(_order_attr(candidate, "order_type", "") or "").lower()
    return "stop" in order_type and _order_side(candidate) == wanted_side


async def _reread_book_until_clear(
    read: Any,
    still_listed: Any,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[list[Any], bool]:
    """Re-read a broker listing until ``still_listed`` clears or the bound ends.

    ``read`` returns one listing - the working book or the positions,
    however the caller scopes it - and raises on an unreadable book; the
    exception propagates so the caller keeps its fail-closed verify failure.
    Up to ``_CANCEL_VERIFY_ATTEMPTS`` reads ``_CANCEL_VERIFY_INTERVAL_SECONDS``
    apart: Alpaca paper keeps an accepted cancel listed for ~0.5-1.0 s
    (#569) and an accepted close's fill unlisted for ~3 s (#591), so the
    first re-read alone still shows what the sweep just acted on. Returns
    ``(orders, cleared)`` - the last listing either way, and whether
    ``still_listed`` came back empty inside the window. ``sleep`` is
    injected so a test can record the waits without patching
    ``asyncio.sleep`` process-wide - ``_maybe_clear_exit_marker_on_full_fill``
    also takes its own ``sleep`` parameter. Its default is
    resolved at import, so a patch applied to ``asyncio.sleep`` later does
    not reach this window - the recorder is the supported way to observe
    it. In tests that means WRONG ``with patch("asyncio.sleep", rec)``, which
    measures nothing here and leaves the real window in place, and RIGHT
    ``await _reread_book_until_clear(read, predicate, sleep=rec)``, which
    records every interval. The import-time binding is deliberate for that
    same reason: a test able to patch the shared module would be able to
    change how long a live flatten holds the account order lock.
    """
    orders: list[Any] = []
    for attempt in range(_CANCEL_VERIFY_ATTEMPTS):
        orders = await read()
        if not still_listed(orders):
            return orders, True
        if attempt + 1 < _CANCEL_VERIFY_ATTEMPTS:
            await sleep(_CANCEL_VERIFY_INTERVAL_SECONDS)
    return orders, False


def _order_has_executed_qty(order: Any) -> bool:
    """Whether ``order`` states executed quantity, failing closed.

    A positive ``filled_qty`` - or one that cannot be read - means the order
    executed at least partly, so a cancel of it is not a fill-less
    retirement (#562, Opus bundle 131 D1/D2). An absent value reads as
    nothing executed, the same as an explicit zero.
    """
    raw_filled = _order_attr(order, "filled_qty", None)
    try:
        filled = parse_optional(raw_filled)
    except MoneyParseError:
        return True
    if filled is None:
        return False
    return not math.isfinite(filled) or filled > 0


def _is_definite_broker_rejection(exc: BaseException) -> bool:
    """Whether ``exc`` proves the broker answered and refused the order.

    alpaca-py raises ``APIError`` for an HTTP response; a timeout or connection
    error leaves the outcome unknown - the order may be working at the broker.
    """
    try:
        from alpaca.common.exceptions import APIError
    except ImportError:
        return False
    return isinstance(exc, APIError)


def _broker_refused_order(exc: BaseException) -> bool:
    """Whether ``exc`` proves no order exists: a 4xx answer that is not a timeout.

    Stricter than ``_is_definite_broker_rejection``, which also counts a gateway error
    (5xx) - there the order can still have reached the broker.
    """
    if not _is_definite_broker_rejection(exc):
        return False
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and 400 <= status < 500 and status != 408


def _requested_order_qty(order: Any) -> float | None:
    """The order's requested quantity as the broker stated it (#134).

    ``qty`` on an Alpaca order is the total ordered quantity in the same
    share/coin units the fill's ``filled_qty`` uses. ``None`` when the payload
    does not state a usable one - never an invented quantity.
    """
    return _positive_finite(_order_attr(order, "qty", None))

def _order_remaining_qty(order: Any) -> float | None:
    """Remaining working quantity for a broker order, when both fields are readable.

    ``None`` means "unknown" — an absent field or one that does not parse —
    and is never read as zero. ``parse_optional`` raises ``MoneyParseError``
    on a present-but-garbage field; it is caught here so one malformed order
    reports an unknown qty instead of failing the whole working-orders read.
    """
    try:
        qty = parse_optional(_order_attr(order, "qty", None))
        filled = parse_optional(_order_attr(order, "filled_qty", None))
    except MoneyParseError:
        return None
    if qty is None or filled is None:
        return None
    remaining = qty - filled
    # The order is still on the broker's working list, so a non-positive
    # remainder means "filled but not yet off the book": report 0 remaining,
    # not the full qty — the field only feeds finding detail.
    return remaining if remaining > 0 else 0.0


def _usable_stop_price(order: Any) -> float | None:
    """An order's ``stop_price`` when it parses, else ``None`` — never raises.

    The flatten reads this only to *restore* a protection if the close fails;
    one malformed leg must not abort the flatten for every remaining symbol,
    so an unreadable price is logged and treated as "no usable stop here".
    """
    try:
        return parse_optional(_order_attr(order, "stop_price", None))
    except ValueError:
        logger.warning(
            "Skipping an order with an unreadable stop_price",
            extra={
                "data": {
                    "order_id": _control_order_id(_order_attr(order, "id")),
                    "symbol": _order_symbol(order),
                    "stop_price_raw": _order_attr(order, "stop_price", None),
                }
            },
        )
        return None


def _bracket_leg_key(value: Any) -> str | None:
    """A bracket leg's order id as a map key, with or without a UUID shape.

    Alpaca order ids are UUIDs and `_normalize_broker_order_id` proves that. The looser text
    form keeps the registration side (submit response, nested reconcile legs, a trailed
    stop's replacement id) from silently dropping the mapping for a broker - or a fake
    client - that answers with another id shape. The stream path still requires the strict
    UUID form before it consults the map, so a non-UUID leg id is learned but its fill is
    refused as unattributable rather than recorded - the one direction that cannot lose
    money.
    """
    normalized = _normalize_broker_order_id(value)
    if normalized is not None:
        return normalized
    text_value = str(value or "").strip()
    if not text_value or text_value.lower() in {"none", "null", "false"}:
        return None
    return text_value


#: Event label a bracket leg's fill is keyed by. One label for BOTH paths that record a leg fill
#: (the trade-update stream and the reconciliation backfill): the dedupe key must be derivable
#: identically from either, or the same leg fill could be stored twice.
_LEG_FILL_EVENT_LABEL = "leg"


#: Marker the re-placed exit protection's ``client_order_id`` carries (#350):
#: ``{entry_signal_id}-reprotect-{exit_signal_id}`` and its shorter forms.
#: Never a signal UUID, so a fill naming it is attributed through the embedded
#: entry id - verified against the signal row, never trusted blindly.
_REPROTECT_CLIENT_ORDER_MARKER = "-reprotect"

#: Log labels for ``_working_stop_protection_kind``'s answers, in the words
#: ``_verify_heal_context`` has always used for each clause.
_WORKING_STOP_PROTECTION_LABELS = {
    "reprotect": "already protected by re-protect order",
    "entry_attributed": "already protected by entry-attributed stop",
    "position_covering": "already protected by position-covering stop",
}


#: Alpaca's documented ``client_order_id`` length cap.
_ALPACA_CLIENT_ORDER_ID_MAX = 128


#: Ends the client order id of a repeated protective order: the plain id is used up.
_REPROTECT_ATTEMPT_SUFFIX = re.compile(r"-try-[0-9a-f]{8}$")


def _with_attempt_suffix(client_order_id: str) -> str:
    """``client_order_id`` made unique; only its tail is cut to fit Alpaca's cap."""
    suffix = f"-try-{uuid4().hex[:8]}"
    return client_order_id[: _ALPACA_CLIENT_ORDER_ID_MAX - len(suffix)] + suffix


def _is_duplicate_client_order_id(exc: BaseException) -> bool:
    """Alpaca's 422 for an id any earlier order carries, a canceled one included (#814)."""
    return _is_definite_broker_rejection(exc) and "client_order_id must be unique" in str(exc)


def _reprotect_entry_candidate(client_order_id: str) -> str | None:
    """The UUID a ``-reprotect`` client order id leads with, or ``None``.

    ``{entry}-reprotect-{exit}``, ``{entry}-reprotect`` and ``{exit}-reprotect``
    all lead with a UUID; whether it names the *entry* is for the caller to
    verify - the bare form is ambiguous by construction.
    """
    candidate = client_order_id.split(_REPROTECT_CLIENT_ORDER_MARKER, 1)[0].strip()
    try:
        UUID(candidate)
    except (AttributeError, TypeError, ValueError):
        return None
    return candidate


def _heal_close_client_order_id(entry_signal_id: str, tag: str) -> str:
    """``{entry}-reprotect-close-{nonce}-{tag}`` within Alpaca's id cap.

    Only the trailing ``tag`` is ever truncated: the entry prefix, the
    ``-reprotect`` marker and the per-attempt nonce always survive intact,
    so two close attempts can never share a client order id and a
    ``[:128]`` slice can never cut the nonce the way truncating the whole
    string could for an over-long entry id. An entry id so long the prefix
    alone cannot fit is refused outright - silently re-keying a money-path
    order id is never the right failure mode.
    """
    prefix = (
        f"{entry_signal_id}{_REPROTECT_CLIENT_ORDER_MARKER}"
        f"-close-{uuid4().hex[:12]}-"
    )
    if len(prefix) >= _ALPACA_CLIENT_ORDER_ID_MAX:
        raise ValueError(
            "heal close client order id prefix exceeds "
            f"{_ALPACA_CLIENT_ORDER_ID_MAX} characters"
        )
    return prefix + tag[: _ALPACA_CLIENT_ORDER_ID_MAX - len(prefix)]



def _bracket_leg_close_reason(leg: Any) -> str:
    """Which kind of bracket leg this is, for the close signal's audit metadata."""
    order_type = _order_type(leg)
    if order_type in ("stop", "stop_limit"):
        return BROKER_CLOSE_REASON_ALPACA_STOP_LEG
    if order_type == "limit":
        return BROKER_CLOSE_REASON_ALPACA_TARGET_LEG
    coid = str(_order_attr(leg, "client_order_id", "") or "")
    if _REPROTECT_CLIENT_ORDER_MARKER in coid:
        # A ``-reprotect`` order that is not a stop/limit leg is the heal's
        # market close: label it as the heal's, not as a bracket leg it
        # never was.
        return BROKER_CLOSE_REASON_ALPACA_REPROTECT_CLOSE
    return BROKER_CLOSE_REASON_ALPACA_LEG


def _order_datetime_attr(order: Any, name: str) -> datetime | None:
    """A broker order timestamp (``created_at``/``expires_at``/``canceled_at``).

    Aware UTC, or ``None`` when the field is absent or unreadable - an
    unreadable timestamp proves nothing about the aged-order policy.
    """
    raw = _order_attr(order, name, None)
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


def _protective_order_expiry(order: Any) -> datetime | None:
    """When Alpaca's aged-order policy will cancel this GTC protective order.

    ``expires_at`` is the broker's own schedule when present; otherwise the
    policy's 90-days-after-creation rule applied to ``created_at`` (with
    ``submitted_at`` as the closest readable stand-in). ``None`` when no
    timestamp is readable: the order cannot be proven inside the lead window
    and is left alone.
    """
    expires = _order_datetime_attr(order, "expires_at")
    if expires is not None:
        return expires
    created = _order_datetime_attr(order, "created_at")
    if created is None:
        created = _order_submitted_at_utc(order)
    if created is None:
        return None
    return created + _PROTECTIVE_ORDER_AGED_TTL


def _partly_filled_target(parent: Any | None, stop: Any) -> Any | None:
    """The still-working take-profit whose partial fill cancelled ``stop``, or ``None``.

    Alpaca cancels the stop leg of a bracket the moment the take-profit fills
    in part (paper, 2026-12-24, #920). A stop that filled itself, or whose
    sibling did not fill, was cancelled for another reason.
    """
    if parent is None or (_order_filled_qty(stop) or 0.0) > 0.0:
        return None
    side = _order_side(stop) or _order_side(parent)
    for member in (parent, *_order_legs(parent)):
        if member is parent and _order_class_text(parent) != "oco":
            continue
        if (
            "stop" not in _order_type(member)
            and _order_side(member) == side
            and _order_status(member) not in _SWEEP_GONE_LEG_STATUSES
            and (_order_filled_qty(member) or 0.0) > 0.0
        ):
            return member
    return None


def _positive_limit_price(order: Any) -> float | None:
    """The order's limit price, or ``None`` when it has none anybody can read."""
    try:
        price = parse_optional(_order_attr(order, "limit_price", None))
    except MoneyParseError:
        return None
    return price if price is not None and price > 0 else None


def _is_aged_policy_cancel(order: Any) -> bool:
    """Whether ``canceled`` provably means Alpaca's aged-order policy fired.

    The policy submits its cancel at ~16:15 ET on the order's expiry, so the
    proof is ``canceled_at`` landing within a bounded window around the
    effective expiry. An operator cancel, one of our own cancels, and any row
    with unreadable timestamps are all NOT proven - the caller alerts and
    does not heal.
    """
    if _order_status(order) != "canceled":
        return False
    expiry = _protective_order_expiry(order)
    canceled_at = _order_datetime_attr(order, "canceled_at")
    if expiry is None or canceled_at is None:
        return False
    delta = canceled_at - expiry
    return -_AGED_CANCEL_PROOF_BEFORE <= delta <= _AGED_CANCEL_PROOF_AFTER


def _protective_order_needs_replace(order: Any, now: datetime) -> bool:
    """A still-working protective order inside the lead window before its aged cancel."""
    expiry = _protective_order_expiry(order)
    return expiry is not None and now >= expiry - _PROTECTIVE_ORDER_REPLACE_LEAD


def _stop_candidates(order: Any) -> Iterator[Any]:
    """Orders that may be a position's working stop: the order, and a filled parent's held legs.

    A leg of a parent that has not filled belongs to a pending entry and protects nothing
    that is open yet; amending it would leave the position unprotected while the log says
    the stop was trailed. A dead (cancelled/filled/expired) leg is not a protection either.
    The exception is a working OCO parent (#145): its legs *are* the position's
    exit protection (the pair an exit re-places after a partial close), so its
    live legs count like a filled bracket's held ones.
    """
    yield order
    status = _order_status(order)
    if status == "filled":
        for leg in _order_legs(order):
            if _order_status(leg) == "held":
                yield leg
        return
    if _order_class_text(order) == "oco":
        for leg in _order_legs(order):
            if _order_status(leg) not in _TERMINAL_ORDER_STATUSES:
                yield leg


def _protective_stop_of(
    candidate: Any,
    parent: Any,
    reducing_sides: Mapping[str, str],
    unreadable_symbols: set[str] | None = None,
) -> ProtectiveStop | None:
    if _order_status(candidate) in _TERMINAL_ORDER_STATUSES:
        return None
    symbol = _order_symbol(candidate) or _order_symbol(parent)
    if not symbol or reducing_sides.get(symbol) != _order_side(candidate):
        return None
    if _order_type(candidate) != "stop":
        return None
    order_id = _control_order_id(_order_attr(candidate, "id"))
    try:
        stop_price = parse_optional(_order_attr(candidate, "stop_price", None))
    except ValueError:
        # One malformed candidate must not take down the whole account's
        # protective-stop listing, but it must not be silently ignored either:
        # the caller drops every stop on the symbol so the trailing path sees
        # zero listed stops and refuses to amend — fail closed per symbol.
        if unreadable_symbols is not None:
            unreadable_symbols.add(symbol)
        logger.warning(
            "Skipping a protective-stop candidate with an unreadable stop_price",
            extra={
                "data": {
                    "order_id": order_id,
                    "symbol": symbol,
                    "stop_price_raw": _order_attr(candidate, "stop_price", None),
                }
            },
        )
        return None
    if order_id is None or stop_price is None or stop_price <= 0:
        return None
    try:
        qty = parse_optional(_order_attr(candidate, "qty", None))
    except ValueError:
        # Informational only: an unreadable quantity must not hide the stop.
        logger.warning(
            "Protective stop has an unreadable qty; reporting it as unknown",
            extra={
                "data": {
                    "order_id": order_id,
                    "symbol": symbol,
                    "qty_raw": _order_attr(candidate, "qty", None),
                }
            },
        )
        qty = None
    return ProtectiveStop(
        order_id=order_id,
        symbol=symbol,
        side=_order_side(candidate),
        stop_price=stop_price,
        qty=qty if qty is not None and qty > 0 else None,
        client_order_id=str(
            _order_attr(candidate, "client_order_id", "") or ""
        ),
    )


def _alpaca_timeframe(value: str):
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    normalized = str(value or "").strip().lower()
    units = {
        "1m": (1, TimeFrameUnit.Minute),
        "5m": (5, TimeFrameUnit.Minute),
        "15m": (15, TimeFrameUnit.Minute),
        "30m": (30, TimeFrameUnit.Minute),
        "1h": (1, TimeFrameUnit.Hour),
        "1d": (1, TimeFrameUnit.Day),
    }
    if normalized not in units:
        raise ValueError(f"Unsupported Alpaca market-data timeframe: {value!r}")
    amount, unit = units[normalized]
    return TimeFrame(amount=amount, unit=unit), normalized


#: Nominal bar spacing per supported market-data timeframe, for the
#: session-aware staleness limit in ``_raise_if_market_data_stale``.
_ALPACA_TIMEFRAME_STEP_MINUTES = {
    "1m": 1.0,
    "5m": 5.0,
    "15m": 15.0,
    "30m": 30.0,
    "1h": 60.0,
    "1d": 1440.0,
}


# Markets are closed for most of the calendar. A US equity session is 6.5 hours
# on five days a week, so one calendar day buys ~27% of a trading day and a week
# buys ~5/7 of the sessions. Sizing an intraday lookback by the bare bar duration
# therefore under-requests by ~5.2x: 200 30-minute bars need ~6000 trading
# minutes, which is ~21 calendar days, not the 220 hours (9 days) a `*2.2`
# multiplier buys. The old value returned a short history, and the `tail()` then
# shipped it - silently changing every lookback-dependent indicator relative to
# the backtest. 6.5 covers the session fraction, weekends and a holiday week;
# the widening retry below covers sparse IEX data on top of it.
_CALENDAR_TO_TRADING_SLACK = 6.5
_DAILY_CALENDAR_TO_TRADING_SLACK = 1.6


def _alpaca_market_data_start(
    timeframe: str,
    limit: int,
    *,
    slack_multiplier: float = 1.0,
) -> datetime:
    normalized = str(timeframe or "").strip().lower()
    bars = max(int(limit), 1) * max(float(slack_multiplier), 1.0)
    if normalized.endswith("m"):
        # The bar duration is part of the request: `limit` bars of 30 minutes is
        # 6000 trading minutes, not 200. Omitting it was the other half of the
        # short-history bug, on top of the calendar/trading slack.
        try:
            bar_minutes = float(normalized[:-1])
        except ValueError:
            bar_minutes = 1.0
        return datetime.now(timezone.utc) - timedelta(
            minutes=bars * bar_minutes * _CALENDAR_TO_TRADING_SLACK
        )
    if normalized.endswith("h"):
        try:
            bar_hours = float(normalized[:-1])
        except ValueError:
            bar_hours = 1.0
        return datetime.now(timezone.utc) - timedelta(
            hours=bars * bar_hours * _CALENDAR_TO_TRADING_SLACK
        )
    return datetime.now(timezone.utc) - timedelta(
        days=bars * _DAILY_CALENDAR_TO_TRADING_SLACK
    )


def _display_float(value: Any) -> float:
    """Best-effort float for display-only payload fields.

    Money fields that feed risk decisions must use ``shared.money.parse_money``
    so an unreadable value raises. This coercion exists only so one unreadable
    display field cannot take down a whole position listing; callers that need
    to know the value was unreadable check the ``*_unparseable`` marker the
    row carries alongside it (#271).
    """
    try:
        return parse_money(value)
    except ValueError:
        return 0.0


def _optional_display_money(value: Any, entry: dict[str, Any], field: str) -> float | None:
    """Display-only optional money: absent stays ``None``; garbage is marked, not raised.

    ``current_price``/``unrealized_pl`` are ``Optional[str]`` on the Alpaca
    position model — null is a legitimate broker answer — and no risk path
    reads them, so one malformed row must not take down ``get_positions``
    (and with it the flatten and exit-sizing paths).
    """
    if value is None:
        return None
    try:
        return parse_money(value)
    except ValueError:
        entry[f"{field}_unparseable"] = True
        entry[f"{field}_raw"] = value
        return None


def _positive_finite(value: Any) -> float | None:
    """``value`` as a finite, positive float, or ``None`` when it is missing or unusable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(Decimal(str(value).strip()))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0.0:
        return None
    return number


def _is_sent(raw: Any) -> bool:
    return raw is not None and not (isinstance(raw, str) and not raw.strip())


def _resolve_fill_price(
    event_prices: tuple[Any, ...],
    *,
    order_avg_price: Any,
    event_qty: Any,
    cumulative_qty: float,
) -> tuple[float, str]:
    """This fill's price and its ``actual_price_observed`` verdict.

    The event's own prices come first; the first finite positive one is ``observed``.

    The order's ``filled_avg_price`` is the average over EVERY fill of the order, so it is this
    fill's price only when this fill is the whole order: the event states its own quantity and that
    equals the order's cumulative quantity. Then it is used, labelled ``derived`` - never
    ``observed``. Otherwise it is not this fill's price at all (fills of 1@100 and 1@104 average to
    102, which is neither), and borrowing it would hand `_derive_remainder_price` a fake leg
    (review of #143).

    Without a usable price the stored price is ``0.0`` with ``sent_bad`` (a price was sent and is
    unusable) or ``absent`` (none was sent), as the cTrader adapter records it.
    """
    sent = False
    for raw in event_prices:
        if not _is_sent(raw):
            continue
        sent = True
        price = _positive_finite(raw)
        if price is not None:
            return price, PRICE_OBSERVED
    own_qty = _positive_finite(event_qty)
    single_fill = (
        own_qty is not None
        and cumulative_qty > 0.0
        and math.isclose(own_qty, cumulative_qty, rel_tol=1e-9, abs_tol=1e-12)
    )
    if single_fill and _is_sent(order_avg_price):
        sent = True
        average = _positive_finite(order_avg_price)
        if average is not None:
            return average, PRICE_DERIVED
    return 0.0, PRICE_SENT_BAD if sent else PRICE_ABSENT


def _known_commission(order: Any) -> float | None:
    """``0.0`` for an equity order (commission-free on Alpaca), ``None`` (unknown) otherwise.

    Alpaca reports no commission on the order or the trade update. Crypto fees appear only as
    ``CFEE`` account activities, posted in batches well after the fill (a ~51 h posting delay was
    observed), and are priced later by `AlpacaLiveAdapter.backfill_commissions`; options and an
    unreadable asset class are unknown too. Maintainer decision on #124: ``0.0`` only for a known
    zero, NULL for everything else.
    """
    raw = _order_attr(order, "asset_class", None)
    asset_class = _enum_text(raw)
    return 0.0 if asset_class == "us_equity" else None


def _is_parseable_qty(value: Any) -> bool:
    """Whether ``value`` yields a finite float quantity."""
    try:
        return math.isfinite(float(Decimal(str(value))))
    except (InvalidOperation, TypeError, ValueError):
        return False


def _position_qty(position: Mapping[str, Any]) -> float:
    """The broker position's signed quantity, refusing to guess on a bad value.

    The display coercion in :func:`get_positions` maps an *unparseable* ``qty``
    onto "flat" for ordinary consumers, which would let a position with a
    malformed quantity be silently skipped as "no position" — the flatten would
    then report success and a STOPPED deployment would be stamped enforced
    while real exposure stayed open.

    :func:`get_positions` marks such a row with ``qty_unparseable`` (the
    displayed ``qty`` is still the coerced ``0.0`` so ordinary consumers keep
    working). This helper is the risk-path reader: it raises on that marker, and
    on a non-finite quantity, rather than returning a misleading zero.
    """
    if position.get("qty_unparseable"):
        raise ValueError(
            f"broker position for {position.get('symbol')!r} has an unparseable "
            f"qty ({position.get('qty_raw')!r}); refusing to treat it as flat"
        )
    if "qty" not in position:
        return 0.0
    value = position.get("qty")
    if value is None:
        return 0.0
    try:
        qty = float(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(
            f"broker position for {position.get('symbol')!r} has an unparseable "
            f"qty ({value!r}); refusing to treat it as flat"
        ) from exc
    if not math.isfinite(qty):
        raise ValueError(
            f"broker position for {position.get('symbol')!r} has a non-finite "
            f"qty ({value!r}); refusing to treat it as flat"
        )
    return qty


def _order_filled_qty(order: Any) -> float | None:
    """What the broker reports an order as filled, or ``None`` when it cannot be read.

    A terminal state is not proof of "left without executing" on its own: a sell stop
    that partly fills and is then cancelled is ``canceled`` *with* a quantity. So an
    excusal needs this number, and a number nobody could read answers "unknown" -
    the same fail-closed answer the rest of this file gives a row it cannot read.
    """
    try:
        return parse_optional(_order_attr(order, "filled_qty", None))
    except MoneyParseError:
        return None


class _RestingLeg(NamedTuple):
    """A bracket leg that still rests, and the filled parent it rests under.

    The parent travels with the leg because a leg can arrive without its own
    ``symbol``: this file's other order readers fall back to the parent's
    (``_protective_stop_of``, ``_best_stop_price`` and ``_has_working_stop`` all
    accept an empty leg symbol), and a symbol nobody could read is not "no
    position" - it is a position the sweep cannot place.
    """

    leg: Any
    parent: Any


class _UnsettledEntryCancel(NamedTuple):
    """An accepted entry-parent cancel that did not settle inside the bound (#649).

    ``order`` is the pre-cancel listing (it carries the bracket legs the
    re-protection reads its levels from), ``refs`` the cancel refs that named
    it - so the follow-up can report them ``executed`` instead of letting a
    retried sweep read the vanished order as "already gone".
    """

    symbol: str
    order: Any
    refs: frozenset[str]
    #: Re-protections of its fill already tried and failed (#699 re-check).
    reprotect_attempts: int = 0


class _LivePosition(NamedTuple):
    """The broker's current position on a symbol.

    ``flat`` is True only for a readable zero (or no row at all): a listing that
    failed, or a quantity that cannot be read, leaves the position unknown - with
    ``stop_qty``/``stop_side`` unset - so a caller can neither skip a position it
    cannot see nor size an order from a quantity it could not read. The two stop
    fields are the quantity and side of the stop that protects the position: the
    *reducing* side's, so a long position's stop is a sell.
    """

    flat: bool
    stop_qty: float | None = None
    stop_side: str | None = None


class _MarketCloseSubmit(NamedTuple):
    """Outcome of one attributed market close; ``order`` is ``None`` when unproven.

    ``failure`` is ``place_failed`` when the broker provably has no such order and
    ``outcome_unknown`` otherwise, with what the lookup said in ``detail``.
    """

    order: Any | None
    recovered: bool = False
    failure: str | None = None
    detail: Mapping[str, Any] = {}


class _PendingStopRestore(NamedTuple):
    """A stop a flatten cancelled and could not put back yet (#621, #686).

    ``stop_side`` is the reducing side of the position the stop was cut from
    (``"sell"`` for a long), or ``None`` when that position could not be read.
    A carried level is only valid for a position on the same side: the symbol
    can have been closed and reopened the other way in between.
    """

    stop_price: float | None
    settling: frozenset[str]
    stop_side: str | None = None


def _merge_carried_restore(
    symbol: str,
    carried: _PendingStopRestore | None,
    stop_price: float | None,
    cancelled: frozenset[str],
) -> tuple[float | None, frozenset[str], float | None]:
    """Fold a carried restore into this flatten's: ``(stop_price, settling, unsided_level)``.

    The carried ids stay settling. A carried level fills in only when this
    flatten read none. A level carried without a side came from a position
    nobody could read, so nothing can tell whether it belongs to the position
    now open - a long's level on a short is a buy stop below the market. It is
    returned as ``unsided_level`` (kept, never placed) instead.
    """
    if carried is None:
        return stop_price, cancelled, None
    settling = cancelled | carried.settling
    if carried.stop_side is not None or carried.stop_price is None:
        return (
            stop_price if stop_price is not None else carried.stop_price,
            settling,
            None,
        )
    if stop_price is None:
        logger.critical(
            "Not placing a carried stop level: the side is unknown, so it may belong "
            "to a position on the other side; the position is unprotected until a "
            "stop is placed",
            extra={"data": {"symbol": symbol, "carried_stop_price": carried.stop_price}},
        )
    return stop_price, settling, carried.stop_price


def _pending_stop_restore_row(restore: _PendingStopRestore) -> dict[str, Any]:
    """The stored JSON shape of one pending restore."""
    return {
        "stop_price": restore.stop_price,
        "settling": sorted(restore.settling),
        "stop_side": restore.stop_side,
    }


def _parse_pending_stop_restore(raw: Any) -> _PendingStopRestore | None:
    """A stored pending restore, or ``None`` when the row is not one."""
    if not isinstance(raw, dict):
        return None
    price = raw.get("stop_price")
    settling = raw.get("settling")
    side = raw.get("stop_side")
    if price is not None:
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            return None
        try:
            # A JSON integer can be larger than any float: float() raises then,
            # and so would math.isfinite on the int itself.
            price = float(price)
        except OverflowError:
            return None
        if not math.isfinite(price) or price <= 0:
            return None
    if not isinstance(settling, list) or not all(isinstance(i, str) for i in settling):
        return None
    if side not in (None, "buy", "sell"):
        return None
    return _PendingStopRestore(price, frozenset(settling), side)


def _is_flat(qty: float) -> bool:
    """Whether a broker quantity means "no position".

    Comparing a quantity to ``0.0`` with ``==`` is a float-equality bug (Sonar
    S1244): a position left with a sub-unit residue would read as open forever,
    and a quantity a hair above zero would never be treated as closed. The
    tolerance is absolute and far below any tradable unit (brokers quote to at
    most 1e-9), so a real position cannot be mistaken for flat.

    Non-finite values are not flat - ``_position_qty`` already refuses them, and
    a NaN that slipped through must not read as "nothing open".
    """
    return math.isclose(qty, 0.0, rel_tol=0.0, abs_tol=1e-12)


_DATE_TIME_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}")


def _broker_fill_timestamp(*candidates: Any) -> datetime | None:
    """The first usable broker timestamp among ``candidates``, as an aware UTC datetime.

    The caller lists them most to least specific (the fill event's own stamp, then the order's
    ``filled_at``, then its ``updated_at``). ``None`` when none parses: a missing or malformed
    stamp is never replaced with the wall clock, because the execution ledger orders and windows
    PnL by this column and a fabricated time would be stored with nothing to correct it later.
    """
    for candidate in candidates:
        # A string must carry a time of day: ``fromisoformat`` also reads a bare date as midnight,
        # which would be an invented instant. Alpaca always sends full RFC 3339.
        if isinstance(candidate, str) and _DATE_TIME_PREFIX.match(candidate.strip()) is None:
            continue
        stamp = canonical_utc_timestamp(candidate)
        if stamp is not None:
            return datetime.fromisoformat(stamp)
    return None


def default_alpaca_credentials(values: Mapping[str, str]) -> tuple[str, str, bool] | None:
    api_key = str(values.get(API_KEY_ENV, "")).strip()
    secret_key = str(values.get(SECRET_KEY_ENV, "")).strip()
    if api_key and secret_key:
        raw_paper = values.get(PAPER_ENV)
        paper = parse_bool_env(
            PAPER_ENV,
            str(raw_paper).strip() if raw_paper is not None else None,
            default=True,
        )
        return api_key, secret_key, paper
    return None


def alpaca_acc_indexes(values: Mapping[str, str]) -> list[int]:
    return sorted(
        {
            int(match.group("index"))
            for key in values
            if (match := ACCOUNT_BLOCK_RE.match(str(key)))
        }
    )


def alpaca_credential_block(
    values: Mapping[str, str],
    idx: int,
) -> dict[str, str | bool] | None:
    """Parse one ACC{idx} credential block.

    Returns None when the block has no complete key/secret pair; raises
    ValueError when its paper flag fails the strict parse.
    """
    api_key = str(values.get(f"{API_KEY_ENV}_ACC{idx}", "")).strip()
    secret_key = str(values.get(f"{SECRET_KEY_ENV}_ACC{idx}", "")).strip()
    if not api_key or not secret_key:
        return None

    endpoint = str(values.get(f"{ENDPOINT_ENV}_ACC{idx}", "")).strip().lower()
    if endpoint:
        paper = "paper" in endpoint
    else:
        raw_paper = values.get(f"{PAPER_ENV}_ACC{idx}")
        paper = parse_bool_env(
            f"{PAPER_ENV}_ACC{idx}",
            str(raw_paper).strip() if raw_paper is not None else None,
            default=True,
        )
    return {
        "source_index": f"ACC{idx}",
        "api_key": api_key,
        "secret_key": secret_key,
        "paper": paper,
        "account_id_hint": str(values.get(f"{ACCOUNT_ID_ENV}_ACC{idx}", "")).strip(),
        "login_hint": (
            str(values.get(f"{BROKER_LOGIN_ENV}_ACC{idx}", "")).strip()
            or str(values.get(f"{ACCOUNT_NUMBER_ENV}_ACC{idx}", "")).strip()
        ),
    }


def alpaca_credential_blocks(
    values: Mapping[str, str],
    indexes: list[int],
) -> list[dict[str, str | bool]]:
    blocks: list[dict[str, str | bool]] = []
    for idx in indexes:
        block = alpaca_credential_block(values, idx)
        if block is not None:
            blocks.append(block)
    return blocks


def _alpaca_block_credentials(block: dict[str, str | bool]) -> tuple[str, str, bool]:
    return (
        str(block["api_key"]),
        str(block["secret_key"]),
        bool(block["paper"]),
    )


def _matching_alpaca_block(
    blocks: list[dict[str, str | bool]],
    normalized_account_id: str,
    normalized_login: str,
) -> tuple[str, str, bool] | None:
    for block in blocks:
        account_id_hint = str(block.get("account_id_hint", "")).strip().lower()
        if account_id_hint and account_id_hint == normalized_account_id:
            return _alpaca_block_credentials(block)
        login_hint = str(block.get("login_hint", "")).strip().lower()
        if login_hint and normalized_login and login_hint == normalized_login:
            return _alpaca_block_credentials(block)
    return None


def _alpaca_blocks_have_hints(blocks: list[dict[str, str | bool]]) -> bool:
    return any(
        str(block.get("account_id_hint", "")).strip() or str(block.get("login_hint", "")).strip()
        for block in blocks
    )


def resolve_alpaca_credentials(
    *,
    account_id: str = "",
    broker_login: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str, bool] | None:
    """Resolve Alpaca credentials from env (default or ACC{N} blocks)."""
    values = dict(env) if env is not None else dict(os.environ)

    indexes = alpaca_acc_indexes(values)
    blocks: list[dict[str, str | bool]] = []
    if indexes:
        blocks = alpaca_credential_blocks(values, indexes)

    normalized_account_id = str(account_id or "").strip().lower()
    normalized_login = str(broker_login or "").strip().lower()
    if blocks:
        matched = _matching_alpaca_block(blocks, normalized_account_id, normalized_login)
        if matched is not None:
            return matched
        if (normalized_account_id or normalized_login) and _alpaca_blocks_have_hints(
            blocks
        ):
            logger.warning(
                "No exact Alpaca credential block match; refusing ambiguous fallback",
                extra={
                    "data": {
                        "account_id": account_id,
                        "broker_login": broker_login,
                    }
                },
            )
            return None

    # Default pair applies only when the mapping is still unique: the legacy
    # single-account setup (no ACC{N} blocks, or exactly one block that the
    # account did not identify itself against). With two or more credential
    # blocks there is no unique mapping, so an unmatched account must never
    # silently route through another account's keys.
    if len(blocks) > 1:
        logger.warning(
            "No unique Alpaca credential block mapping; refusing ambiguous fallback",
            extra={
                "data": {
                    "account_id": account_id,
                    "broker_login": broker_login,
                    "candidate_blocks": len(blocks),
                    "hints_present": _alpaca_blocks_have_hints(blocks),
                }
            },
        )
        return None

    default_credentials = default_alpaca_credentials(values)
    if default_credentials is not None:
        return default_credentials

    if not blocks:
        return None
    # Single remaining block with an unidentified account: the legacy
    # single-account setup. Keep it working, but make it visible — this is
    # the one path where an account can trade through keys it did not map to.
    logger.warning(
        "Unidentified account using the only configured Alpaca credential block",
        extra={
            "data": {
                "account_id": account_id,
                "broker_login": broker_login,
                "block_source_index": str(blocks[0].get("source_index", "")),
            }
        },
    )
    return _alpaca_block_credentials(blocks[0])


#: Crypto quote currencies Alpaca lists besides USD. A slash-less symbol
#: ending in one of these (``ETHBTC``) is a non-USD pair (#146).
_NON_USD_CRYPTO_QUOTES = ("USDT", "USDC", "BTC", "ETH")


def _alpaca_quote_asset(symbol: str) -> str:
    """Quote currency of an Alpaca symbol: USD for equities and ``*/USD``."""
    if "/" in symbol:
        return symbol.rsplit("/", 1)[1] or "unknown"
    for quote in _NON_USD_CRYPTO_QUOTES:
        if len(symbol) > len(quote) + 1 and symbol.endswith(quote):
            return quote
    return "USD"


#: Bounded wait for an asynchronous Alpaca cancel to leave the working book.
_CANCEL_CONFIRM_ATTEMPTS = 20
_CANCEL_CONFIRM_INTERVAL_SECONDS = 0.5

#: Bounded re-reads of the working book after a flatten's or orphan sweep's
#: cancels, to outlast Alpaca paper's window in which an accepted cancel
#: stays listed as ``new`` - ~0.5-1.0 s on the 2026-12-03 paper run (#569,
#: #322). Seven reads half a second apart cover ~3 s: past the observed
#: window, and short enough that ``_order_book_lock`` is not held anywhere
#: near the exit path's 10 s confirm budget.
_CANCEL_VERIFY_ATTEMPTS = 7
_CANCEL_VERIFY_INTERVAL_SECONDS = 0.5


class AlpacaLiveAdapter(BaseLiveAdapter):
    """Live adapter for Alpaca trading + trade update streaming.

    ``account_id`` is mandatory for fill attribution (#429): it must be the
    ``live_accounts.id`` this adapter trades for. The ``""`` default exists for
    broker-mechanics tests that never stream fills; an empty value fails closed
    (every fill is foreign and unbooked) rather than guessing an account.
    """

    broker_name = "alpaca"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        paper: bool | None = None,
        account_id: str = "",
        env_values: Mapping[str, str] | None = None,
    ):
        # C1: file-first credential precedence — explicit args win, then
        # .accounts.env via accounts_env, then os.environ for ABSENT keys.
        # A present-but-empty file value stays empty (never shadowed).
        self.api_key = api_key or resolve_env_value(env_values, API_KEY_ENV)
        self.secret_key = secret_key or resolve_env_value(env_values, SECRET_KEY_ENV)
        if not api_key or not secret_key:
            logger.warning(
                "Alpaca adapter falling back to resolved-env credentials",
                extra={"data": {"account_id": account_id}},
            )
        self.paper = (
            parse_bool_env(
                PAPER_ENV,
                resolve_env_value(env_values, PAPER_ENV) or None,
                default=True,
            )
            if paper is None
            else paper
        )
        self.account_id = account_id
        self._trading_client: Any | None = None
        self._trading_stream: Any | None = None
        self._historical_data_client: Any | None = None
        self._crypto_data_client: Any | None = None
        # #78: subscribe exactly once per stream instance. Re-subscribing
        # the same (or a reconnected) stream duplicates callbacks. The
        # subscribed stream object itself is tracked (not its id(): CPython
        # reuses addresses after GC, so a stale id could skip subscribing a
        # NEW stream — a silent mute after disconnect/reconnect).
        self._subscribed_stream: Any | None = None
        self._connected = False
        # #167: serialises stop amendments with the sweeps that cancel orders
        # (see `_order_book_lock`). Bound to the loop that first uses it.
        self._order_book_lock_state: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        # #144: bracket leg order id -> the id of the signal whose position the leg closes.
        # A leg is a broker-side child order: Alpaca gives it its own order id, so a fill of it
        # names no signal of ours and would otherwise be dropped (`client_order_id` is not a
        # signal), leaving the broker position smaller than every ledger on the account and
        # #142's guard alerting on every later exit for that symbol.
        # Learned from the parent order's nested legs whenever one is seen: at submit, on
        # every reconciliation pass - which is the adapter's only one and runs on connect,
        # before the trading stream consumes events, so a restart re-learns the mapping -
        # and at once in `amend_protective_stop`, because a trailed stop's replacement is
        # a NEW leg order id that would otherwise stay unattributable until the next pass.
        # #350: the same map also carries the re-placed exit protection of a partial
        # exit - its OCO legs, or the lone stop/take-profit order id itself - keyed to
        # the ENTRY signal id embedded in its ``-reprotect`` client order id.
        self._bracket_leg_order_id_to_signal_id: dict[str, str] = {}
        # Fill flag keys already written to ``ledger_reconciliation_required``
        # this process (dedupe across flatten/reprotect/foreign causes, like
        # cTrader's). One flag per key: a redelivery must not re-flag the same
        # order under a different cause.
        self._reconciliation_flagged_ids: set[str] = set()
        # Exit re-protection watchdog driven by the trade stream (#350 review,
        # maintainer decision 2026-11-22): a terminal update on an exit order
        # whose marker is pending raises an ERROR alert - the stream never
        # places orders. Re-placement happens only in the connect-time
        # recovery task, which takes the account order-placement lock and
        # then ``_order_book_lock``. ``_seen`` dedupes the alert per
        # (signal, order) for the process lifetime.
        self._reprotect_exit_alert_seen: set[str] = set()
        # #770: a marker holds a stop that could not go back. While set, every
        # maintenance tick retries it instead of every heal interval; the
        # marker itself is in the database, so a restart loses only the pace.
        self._refused_stops_pending = False
        self._refused_stop_alerted: set[str] = set()
        # The tracked connect-time recovery task (scheduled by ``connect``,
        # cancelled by ``disconnect``). It is the ONLY path that replays
        # ``exit_reprotection`` markers into broker writes.
        self._exit_reprotection_recovery_task: asyncio.Task[None] | None = None
        # Broker order ids of ``close_position`` orders this process submitted
        # (kill-switch / STOPPED flattens), remembered under ``_order_book_lock``
        # so their fills are classified as flatten fills instead of raising the
        # unattributed-fill ERROR (#350 review). Insertion-ordered for a bound.
        self._flatten_order_ids: dict[str, None] = {}
        # ``close_position`` submits still inside their fill-attribution
        # window: symbol -> (monotonic mark, reducing side or None). The
        # stream runs on its own loop and can process the fill BEFORE the
        # main loop remembers the order id, so the unattributed-fill path
        # consults this marker first (#350 review). Written/read across
        # threads; dict ops are atomic under the GIL.
        self._flatten_in_flight: dict[str, tuple[float, str | None]] = {}
        # Stops a flatten cancelled and could not put back yet (#621):
        # flatten-marker key -> _PendingStopRestore. The next flatten's book no
        # longer lists the cancelled stop once its cancel has settled, so
        # without this the retry would neither know a protection was removed
        # nor at which level to restore it, and the naked position would go
        # unreported. Kept until a restore succeeds or the position is closed,
        # flat or on the other side. Written through to ``live_adapter_state``
        # and read back on first use, so a daemon restart keeps it (#686).
        self._pending_stop_restores: dict[str, _PendingStopRestore] = {}
        self._pending_stop_restores_loaded = False
        # The earliest crypto fill is fixed history once found: the FILL-history scan behind
        # ``backfill_commissions`` runs once and later passes answer from this cache
        # instead of re-paging up to ``MAX_ACTIVITY_PAGES`` requests every pass. Only a found
        # datetime (or CRYPTO_FILL_SCAN_UNKNOWN, which fails closed either way) is cached -
        # ``None`` ("no crypto fill up to the scan's ``until``") is not, because fills posted
        # after the scan can still predate ``fill_start`` on a later pass.
        self._earliest_crypto_fill_at: Any = _CRYPTO_FILL_SCAN_PENDING
        # Protective-stop maintenance (2026-11-25 paper soak: a DAY
        # bracket/OTO stop leg expires at the close and leaves the filled
        # position naked; Alpaca's aged-order policy still cancels GTC
        # orders ~90 days on). ``_expired_stop_heal_last_run`` throttles the
        # periodic scan driven by ``maintain_protective_stops``;
        # ``_expired_stop_heal_alerted`` dedupes its alerts per process, and
        # ``_heal_replaced_order_ids`` remembers stops this pass canceled
        # for aged-order replacement so their terminal ``canceled`` state
        # reads as heal-eligible, never as an operator cancel.
        # ``-inf``, not ``0.0``: ``time.monotonic()`` counts from an arbitrary
        # boot-relative origin, so on a machine up less than the interval a
        # literal ``0.0`` would read as "just ran" and throttle the first
        # periodic pass forever.
        self._expired_stop_heal_last_run = float("-inf")
        #: Symbols whose take-profit filled in part and that may have no stop
        #: (#920): while any is here, every maintenance tick runs in full. A pass
        #: takes them out before it works, so a fill during the pass stays.
        self._partial_target_pending: set[str] = set()
        # Entry-parent cancels the broker accepted but that had not settled
        # when ``cancel_orders`` returned (still listed, or unreadable). The
        # parent can still fill partly and then settle ``canceled``, which
        # cascades onto its bracket legs; the next ``cancel_orders`` on the
        # symbol reads each one by id again and re-protects such a fill
        # (#649). In memory only: after a restart the protective-stop
        # maintenance scan's canceled-leg alert is the backstop.
        self._unsettled_entry_cancels: dict[str, _UnsettledEntryCancel] = {}
        # Entry parents whose fill was re-protected (insertion-ordered, bounded
        # by ``_UNSETTLED_ENTRY_CANCEL_LIMIT``): see ``_entry_already_reprotected``.
        self._reprotected_entry_parents: dict[str, None] = {}
        # A persistent scan failure (for example an order history that
        # outgrows the page budget) would otherwise log an ERROR every tick;
        # the ERROR is throttled to one per heal interval, repeats log at
        # WARNING so the condition stays visible without flooding.
        self._expired_stop_heal_scan_error_last_log = float("-inf")
        self._expired_stop_heal_alerted: set[str] = set()
        self._heal_replaced_order_ids: set[str] = set()
        # Orders whose proactive-replace deferral was already logged at
        # WARNING for a STRUCTURAL quote gap (crypto: ``get_quote`` is
        # stock-only): the condition repeats every pass until the aged
        # cancel, so it warns once per order and stays INFO after.
        self._heal_replace_quote_warned: set[str] = set()
        # One maintenance pass at a time per adapter: the connect-time
        # recovery and the daemon loop can overlap, and the dedupe/replaced
        # sets are not safe to mutate from two interleaved passes. A forced
        # call that lands mid-pass queues one follow-up pass rather than
        # silently dropping the connect-time guarantee.
        self._protective_maintenance_running = False
        self._protective_maintenance_rerun = False

        if not self.api_key or not self.secret_key:
            raise ValueError(
                f"Missing Alpaca credentials. Set {API_KEY_ENV} and {SECRET_KEY_ENV}."
            )

    async def connect(self) -> None:
        """Initialize REST and websocket clients, and verify account access."""
        try:
            from alpaca.data.historical import StockHistoricalDataClient
            from alpaca.trading.client import TradingClient
            from alpaca.trading.stream import TradingStream
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "alpaca-py is required for AlpacaLiveAdapter. Install package 'alpaca-py'."
            ) from exc
        self._trading_client = TradingClient(self.api_key, self.secret_key, paper=self.paper)
        _install_http_timeout(self._trading_client, ALPACA_HTTP_TIMEOUT_SECONDS)
        self._trading_stream = TradingStream(self.api_key, self.secret_key, paper=self.paper)
        self._historical_data_client = StockHistoricalDataClient(
            self.api_key, self.secret_key
        )
        try:
            self._trading_client.get_account()
        except Exception:  # except-kind: money-decision
            await self.disconnect()
            raise
        self._connected = True
        logger.info(
            "Connected Alpaca live adapter",
            extra={"data": {"account_id": self.account_id, "paper": self.paper}},
        )
        # This is the ONLY reconciliation trigger on this adapter: Alpaca has no periodic pass
        # and no `_reconciliation_required` retry queue the way cTrader does
        # (`ctrader_adapter._run_pending_reconciliation`). Every refusal to store a fill that
        # lacks a usable timestamp therefore recovers at the next connect, so the warnings
        # must say so rather than promise a pass.
        try:
            await self.reconcile_executions()
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca execution reconciliation failed; fills may be missing until retry",
                extra={"data": {"account_id": self.account_id, "error": str(exc)}},
            )
        # #145 + maintainer decision (2026-11-22): a crash between an exit's
        # protection release and its re-place leaves a persisted marker;
        # replay it as a tracked task AFTER connect returns. The recovery
        # places orders, so it must take the account order-placement lock and
        # then ``_order_book_lock`` - neither can be taken inline here:
        # ``connect`` itself runs inside both (the daemon's submit section,
        # and ``cancel_orders``' book lock), the account lock is not
        # re-entrant, and ``_order_book_lock`` has no timeout.
        try:
            self._schedule_exit_reprotection_recovery()
        except Exception as exc:  # pragma: no cover - defensive  # except-kind: money-decision
            logger.warning(
                "Alpaca exit re-protection recovery could not be scheduled; "
                "markers stay pending for the next connect",
                extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
            )

    def _schedule_exit_reprotection_recovery(self) -> None:
        """Start the connect-time marker replay as a tracked task.

        Called from ``connect`` (which may itself run inside the account
        order-placement lock and ``_order_book_lock``), so the locks the
        replay needs are taken HERE, inside the task, never on the connect
        path. One task at a time: a second ``connect`` while a replay is
        still queued or running does not stack another.
        """
        task = self._exit_reprotection_recovery_task
        if task is not None and not task.done():
            return
        self._exit_reprotection_recovery_task = asyncio.create_task(
            self._run_exit_reprotection_recovery(),
            name="alpaca-exit-reprotection-recovery",
        )

    async def _run_exit_reprotection_recovery(self) -> None:
        """Replay persisted ``exit_reprotection`` markers under both locks.

        Lock order is fixed and shared with every Alpaca order-placing path:
        the account order-placement lock first, then ``_order_book_lock``.
        ``connect`` is called from inside both (the daemon's submit section,
        ``cancel_orders``' book lock), which is why the replay runs as this
        separate task rather than inline - the account lock is not
        re-entrant and the book lock has no timeout. A lock wait that times
        out is retried a bounded number of times; every other failure leaves
        all markers pending for the next connect, and per-symbol errors are
        already handled inside ``_recover_exit_reprotections``.
        """
        for attempt in range(1, _RECOVERY_LOCK_ATTEMPTS + 1):
            try:
                async with self.order_placement_lock(), self._order_book_lock():
                    await self._recover_exit_reprotections()
                break
            except asyncio.CancelledError:
                raise
            except AccountOrderLockTimeoutError as exc:
                if attempt == _RECOVERY_LOCK_ATTEMPTS:
                    logger.exception(
                        "ALERT: Alpaca exit re-protection recovery could not "
                        "take the account order-placement lock after %d "
                        "attempts; markers stay pending until the next "
                        "connect - restart or reconnect to replay them",
                        _RECOVERY_LOCK_ATTEMPTS,
                        extra={
                            "data": {
                                "account_id": self.account_id,
                                "alert": "exit_reprotection_recovery_lock_timeout",
                                "error": repr(exc),
                            }
                        },
                    )
                    break
                logger.warning(
                    "Alpaca exit re-protection recovery waited out the "
                    "account order-placement lock; retrying in %.0fs "
                    "(attempt %d of %d)",
                    _RECOVERY_LOCK_RETRY_SECONDS,
                    attempt,
                    _RECOVERY_LOCK_ATTEMPTS,
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "error": repr(exc),
                        }
                    },
                )
                await asyncio.sleep(_RECOVERY_LOCK_RETRY_SECONDS)
            except Exception as exc:  # except-kind: money-decision
                logger.exception(
                    "Alpaca exit re-protection recovery failed before/while "
                    "replaying markers; markers stay pending for the next connect",
                    extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
                )
                break
        # Protective-stop maintenance runs after the unbounded recovery
        # lock is released, and regardless of the replay outcome: it takes
        # the account order-placement lock per symbol with a bounded wait,
        # so a busy submit section skips the write rather than stalling
        # connect, and a marker-replay failure must not also skip the heal.
        # Positions whose protective order was lost - an expired DAY leg,
        # an aged-policy cancel - are re-protected here at connect, not
        # only on the periodic loop.
        try:
            await self.maintain_protective_stops(force=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: money-decision
            logger.exception(
                "Alpaca protective-stop maintenance failed at connect",
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "error": repr(exc),
                    }
                },
            )

    async def _cancel_exit_reprotection_recovery(self) -> None:
        """Cancel a queued/running marker replay on disconnect."""
        task = self._exit_reprotection_recovery_task
        self._exit_reprotection_recovery_task = None
        # ``connect`` may fail while the recovery task itself is inside it
        # (via ``get_positions`` on a dropped connection): ``disconnect`` then
        # runs ON the recovery task, and awaiting it would be a self-await.
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # ``await task`` also raises CancelledError when THIS coroutine
            # is cancelled while waiting; only the inner task's own cancel
            # may be swallowed here.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca exit re-protection recovery task ended with an error "
                "during disconnect",
                extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
            )

    async def _fetch_reconciliation_page(
        self,
        before: tuple[datetime, str] | None,
        max_signals: int,
    ) -> list[str]:
        if before is None:
            return await asyncio.to_thread(
                list_live_signal_ids_for_reconciliation,
                self.account_id,
                max_signals,
            )
        return await asyncio.to_thread(
            list_live_signal_ids_for_reconciliation,
            self.account_id,
            max_signals,
            before=before,
        )

    def _register_bracket_legs(self, parent_signal_id: str, order: Any) -> int:
        """Learn which bracket leg order ids belong to this parent signal (#144).

        The broker reports a parent order's legs nested in it, and a leg carries only its own
        order id: nothing else connects a leg's fill to the signal whose position it closes.
        Returns how many leg ids were learned.
        """
        registered = 0
        for leg in _order_legs(order):
            leg_key = _bracket_leg_key(_order_attr(leg, "id"))
            if leg_key is None:
                continue
            self._bracket_leg_order_id_to_signal_id[leg_key] = str(parent_signal_id)
            registered += 1
        return registered

    async def _fetch_parent_order_with_legs(self, signal_id: str) -> Any:
        """Fetch the parent order for a signal, with its bracket legs nested in it.

        ``get_order_by_client_id`` takes no ``nested`` argument in alpaca-py 0.44.0, and the
        runbook records that a bracket's legs are only reported back nested in the parent
        (``docs/live-deploy-runbook.md``): fetching by client id alone therefore returns no
        legs, and the leg-order-id -> signal map this adapter depends on would never be
        re-learned after a restart - the #144 defect itself, since the stream drops a leg
        fill whose client order id names no signal. The persisted broker order id is used
        with ``GetOrderByIdRequest(nested=True)`` first; only a signal submitted before that
        id was persisted falls back to the client-id fetch, and an alpaca-py without the
        nested filter degrades to the flat ``get_order_by_id``.
        """
        trading_client = self._trading_client
        if trading_client is None:
            raise RuntimeError("Alpaca adapter is not connected; cannot fetch the parent order")
        stored_order_id = await asyncio.to_thread(get_live_signal_broker_order_id, signal_id)
        if stored_order_id:
            try:
                from alpaca.trading.requests import GetOrderByIdRequest
            except ImportError:
                # An alpaca-py without the nested filter request: the flat fetch below
                # still carries the parent's own fill. `ImportError`, not
                # `ModuleNotFoundError`: a missing NAME inside an importable
                # module raises the former, and the fallback must still fire.
                GetOrderByIdRequest = None  # type: ignore[assignment,misc]
            if GetOrderByIdRequest is not None:
                try:
                    return await asyncio.to_thread(
                        trading_client.get_order_by_id,
                        stored_order_id,
                        GetOrderByIdRequest(nested=True),
                    )
                except TypeError:
                    # An alpaca-py whose get_order_by_id takes no filter: ask for the
                    # flat order instead.
                    pass
            return await asyncio.to_thread(
                trading_client.get_order_by_id, stored_order_id
            )
        return await asyncio.to_thread(trading_client.get_order_by_client_id, signal_id)

    def _parent_signal_id_for_broker_order(self, broker_order_id: str | None) -> str | None:
        """The signal whose bracket leg this broker order id names, or ``None``."""
        if not broker_order_id:
            return None
        return self._bracket_leg_order_id_to_signal_id.get(str(broker_order_id))

    async def _verified_reprotect_entry(self, candidate: str | None) -> str | None:
        """The entry signal a ``-reprotect`` client order id attributes to.

        The leading UUID is trusted only when the signal row exists and is not
        itself exit-only or a broker-close bookkeeping row: the bare
        ``{exit}-reprotect`` form leads with the *exit* signal's id, and
        booking a close against it would sign the fill by the wrong action.
        Anything unverifiable attributes to nobody - the caller flags it.
        """
        if not candidate:
            return None
        try:
            UUID(candidate)
        except (AttributeError, TypeError, ValueError):
            return None
        try:
            metadata = await asyncio.to_thread(get_live_signal_metadata, candidate)
        except Exception as exc:  # except-kind: money-decision
            logger.debug(
                "Alpaca re-protect entry lookup failed for %s: %r", candidate, exc
            )
            return None
        if not isinstance(metadata, dict):
            return None
        if metadata.get("exit_only") or metadata.get("broker_side_close"):
            return None
        if (
            str(metadata.get("risk_sizing_mode") or "").strip().lower()
            == EXIT_ONLY_RISK_SIZING_MODE
        ):
            return None
        return candidate

    def _flag_reprotect_fill_unattributed(
        self,
        order: Any,
        client_order_id: Any,
        broker_order_id: str,
        *,
        cause: LedgerReconciliationCause = (
            LedgerReconciliationCause.ALPACA_REPROTECT_FILL_UNATTRIBUTED
        ),
    ) -> None:
        """Flag a fill that names no entry signal (#350 on #277).

        Same surface as cTrader's unattributable closes: the durable
        ``ledger_reconciliation_required`` audit row plus an ERROR alert; the
        fill is never guessed into a ledger. Once per broker order id per
        process - redeliveries and the reconcile scan see the same order again.
        ``flag_live_ledger_reconciliation`` never raises, so a failed audit
        write is indistinguishable from a successful one and does not re-arm
        the alert within the process.
        """
        if broker_order_id in self._reconciliation_flagged_ids:
            return
        symbol = _order_symbol(order)
        cause_stored = ledger_writer.cause_value(cause)
        ledger_writer.flag_reconciliation(
            account_id=self.account_id,
            symbol=symbol,
            cause=cause,
            detail={
                "client_order_id": str(client_order_id or ""),
                "broker_order_id": broker_order_id,
                "order_type": _order_type(order),
            },
            flag_live_ledger_reconciliation=flag_live_ledger_reconciliation,
        )
        self._reconciliation_flagged_ids.add(broker_order_id)
        logger.error(
            "ALERT: Alpaca fill could not be attributed to an entry signal; "
            "the account ledger needs reconciliation",
            extra={
                "data": {
                    "alert": "ledger_reconciliation_required",
                    "account_id": self.account_id,
                    "symbol": symbol,
                    "cause": cause_stored,
                    "client_order_id": str(client_order_id or ""),
                    "broker_order_id": broker_order_id,
                }
            },
        )

    def _alert_foreign_order_fill(
        self,
        order: Any,
        *,
        client_order_id: Any,
        broker_order_id: str,
    ) -> None:
        """#429: a fill whose client order id names no signal on THIS account.

        A second process trading the same broker account - or a client order
        id persisted under another account's deployment - produces fills this
        daemon must never book: the ``live_executions`` foreign key used to be
        the only thing stopping the unknown case, and nothing stopped the
        other-account one. The stream cannot tell that apart from an own fill
        whose registration was lost, so this keeps the unattributed ERROR
        severity (#350 S1): the fill is not inserted, the account is flagged
        for reconciliation (the broker position no ledger explains), and one
        ERROR per broker order id per process carries a stable alert key.
        """
        if broker_order_id in self._reconciliation_flagged_ids:
            return
        symbol = _order_symbol(order)
        ledger_writer.flag_reconciliation(
            account_id=self.account_id,
            symbol=symbol,
            cause=LedgerReconciliationCause.ALPACA_FOREIGN_ORDER_FILL,
            detail={
                "client_order_id": str(client_order_id or ""),
                "broker_order_id": broker_order_id,
                "order_type": _order_type(order),
            },
            flag_live_ledger_reconciliation=flag_live_ledger_reconciliation,
        )
        self._reconciliation_flagged_ids.add(broker_order_id)
        logger.error(
            "fill for a signal not owned by this account (foreign or "
            "unattributed order), not booked",
            extra={
                "data": {
                    "account_id": self.account_id,
                    "symbol": symbol,
                    "broker_order_id": broker_order_id,
                    "client_order_id": str(client_order_id or ""),
                    "alert": "foreign_order_fill_not_booked",
                    "alert_key": f"foreign-fill:{self.account_id}:{broker_order_id}",
                }
            },
        )

    async def _handle_reprotect_trade_update(
        self,
        data: Any,
        order: Any,
        client_order_id: Any,
        *,
        broker_order_id: str,
        event: str,
    ) -> bool:
        """Book or flag a fill of re-placed exit protection; ``True`` when handled.

        Reached only when the leg map missed and ``client_order_id`` is not a
        signal UUID - the ``-reprotect`` forms of #350. A verified entry id
        books the fill against that signal's ledger and learns the order id
        for the next event; anything else is flagged, never dropped.
        """
        coid_text = str(client_order_id or "")
        if _REPROTECT_CLIENT_ORDER_MARKER not in coid_text:
            return False
        entry_signal_id = await self._verified_reprotect_entry(
            _reprotect_entry_candidate(coid_text)
        )
        if entry_signal_id is None:
            self._flag_reprotect_fill_unattributed(
                order, client_order_id, broker_order_id
            )
            return True
        self._bracket_leg_order_id_to_signal_id[broker_order_id] = entry_signal_id
        await self._record_bracket_leg_fill(
            entry_signal_id,
            data,
            order,
            broker_order_id=broker_order_id,
            event=event,
        )
        return True

    async def _register_reprotect_attribution(
        self,
        client: Any,
        plan: Mapping[str, Any],
        order: Any,
        *,
        nested_lookup: bool,
    ) -> None:
        """Attribute a re-placed protection order's fills to the entry signal.

        Every fillable order id is learned like a bracket leg's: an OCO
        parent's own id (it IS the take-profit - its fill is a separate fill
        from the stop leg's, never a container echo), each leg's id, and a
        lone stop/take-profit's own id.
        """
        entry_signal_id = str(plan.get("entry_signal_id") or "").strip()
        if not entry_signal_id:
            return
        order_key = _bracket_leg_key(_order_attr(order, "id"))
        if order_key is not None:
            self._bracket_leg_order_id_to_signal_id[order_key] = entry_signal_id
        self._register_bracket_legs(entry_signal_id, order)
        if _order_legs(order) or not nested_lookup:
            return
        # An OCO submit response may not nest its legs; re-read the order
        # with ``nested=True`` so the leg ids are learned now rather than
        # at the next connect. Until they are, a leg fill whose id was not
        # learned attributes through its own client order id or is flagged
        # for reconciliation - never guessed into a ledger.
        broker_order_id = _normalize_broker_order_id(_order_attr(order, "id"))
        if broker_order_id is None:
            return
        try:
            from alpaca.trading.requests import GetOrderByIdRequest
        except ImportError:
            return
        try:
            fetched = await asyncio.to_thread(
                client.get_order_by_id,
                broker_order_id,
                GetOrderByIdRequest(nested=True),
            )
        except Exception as exc:  # except-kind: money-decision
            # A leg fill whose id was never learned attributes through its own
            # client order id or raises the unattributed-fill alert - a silent
            # return here would hide a money-path lookup failure.
            logger.warning(
                "Alpaca re-protect attribution re-read failed for order %s "
                "(entry signal %s); leg fills may be unattributed: %r",
                broker_order_id,
                entry_signal_id,
                exc,
            )
            return
        if fetched is None:
            return
        fetched_key = _bracket_leg_key(_order_attr(fetched, "id"))
        if fetched_key is not None:
            self._bracket_leg_order_id_to_signal_id[fetched_key] = entry_signal_id
        self._register_bracket_legs(entry_signal_id, fetched)

    async def _reconcile_bracket_leg_fill(
        self, parent_signal_id: str, leg: Any, *, any_status: bool = False
    ) -> bool:
        """Backfill one bracket leg's missed fill against the parent signal's ledger (#144).

        The leg's own broker cumulative is the authority. Only the slice still missing for that
        leg order is persisted, so a leg the stream already saw in full - or in part - is not
        counted twice, and a second pass adds nothing. ``any_status`` also books what an
        order filled before it was cancelled (#770).
        """
        leg_order_id = _bracket_leg_key(_order_attr(leg, "id"))
        if leg_order_id is None:
            return False
        if not any_status and _order_status(leg) not in {"filled", "partially_filled"}:
            return False
        # Absent reads as nothing filled; a present but unreadable quantity raises
        # MoneyParseError (#280), which the reconciliation pass skips per signal;
        # the parent fill booked earlier in the same call is kept.
        parsed_leg_qty = parse_optional(_order_attr(leg, "filled_qty", None))
        leg_cumulative_qty = 0.0 if parsed_leg_qty is None else parsed_leg_qty
        if leg_cumulative_qty <= 0.0:
            return False
        close_signal_id = broker_close_signal_id(parent_signal_id)
        recorded_qty = await asyncio.to_thread(
            get_live_signal_filled_qty_for_broker_order, close_signal_id, leg_order_id
        )
        missing_qty = leg_cumulative_qty - recorded_qty
        if missing_qty <= 0.0:
            return False
        fill_ts = _broker_fill_timestamp(
            _order_attr(leg, "filled_at", None), _order_attr(leg, "updated_at", None)
        )
        if fill_ts is None:
            logger.warning(
                "Alpaca bracket leg has filled quantity but neither a usable filled_at nor "
                "updated_at; not persisting the missed close with an invented time. reconciliation "
                "runs only when the adapter connects, so the next adapter connect retries it",
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "parent_signal_id": parent_signal_id,
                        "leg_order_id": leg_order_id,
                        "leg_filled_qty": leg_cumulative_qty,
                        "leg_recorded_qty": recorded_qty,
                    }
                },
            )
            return False
        actual_price, price_observed = _resolve_fill_price(
            (None, None),
            order_avg_price=_order_attr(leg, "filled_avg_price", None),
            event_qty=missing_qty,
            cumulative_qty=leg_cumulative_qty,
        )
        persisted_qty = await ledger_writer.record_broker_close(
            record_live_broker_side_close_fill=record_live_broker_side_close_fill,
            parent_signal_id=parent_signal_id,
            close_reason=_bracket_leg_close_reason(leg),
            filled_qty=missing_qty,
            actual_price=actual_price,
            actual_price_observed=price_observed,
            commission=_known_commission(leg),
            timestamp=fill_ts,
            broker_order_id=leg_order_id,
            # The leg's own cumulative and average let the insert cap the booking at
            # what the leg has actually filled and derive the missing slice's price
            # when this backfill covers only part of it.
            cumulative_filled_qty=leg_cumulative_qty,
            cumulative_avg_price=_positive_finite(
                _order_attr(leg, "filled_avg_price", None)
            ),
            dedupe_key=ledger_writer.alpaca_fill_dedupe_key(
                execution_id="",
                broker_order_id=leg_order_id,
                event=_LEG_FILL_EVENT_LABEL,
                cumulative_filled_qty=leg_cumulative_qty,
                raw_timestamp=None,
                filled_qty=missing_qty,
            )
            or "",
            close_side=_order_side(leg),
            order_type=_order_type(leg) or None,
            requested_qty=_requested_order_qty(leg),
        )
        if persisted_qty <= 0.0:
            return False
        logger.info(
            "Reconciled missed Alpaca bracket leg close fill",
            extra={
                "data": {
                    "parent_signal_id": parent_signal_id,
                    "close_signal_id": broker_close_signal_id(parent_signal_id),
                    "leg_order_id": leg_order_id,
                    "close_reason": _bracket_leg_close_reason(leg),
                    "filled_qty": persisted_qty,
                    "leg_cumulative_qty": leg_cumulative_qty,
                    "leg_recorded_qty": recorded_qty,
                }
            },
        )
        return True

    async def _reconcile_signal_fill(self, signal_id: str) -> int:
        """Backfill this signal's missed fills; returns how many fills were recovered.

        The order's own fill first, then - since #144 - the fills of the bracket legs that hang
        off it: both are recovered from one fetch of the parent order.
        """
        try:
            order = await self._fetch_parent_order_with_legs(signal_id)
        except Exception:  # except-kind: money-decision
            # Unknown to this account or not found.
            return 0
        recovered = 0
        # #144: the parent order carries its nested legs, so a restart (or a rebuild after a
        # reconnect) re-learns which leg orders close this signal's position - even for a parent
        # whose own fill is already recorded, which returns below without fetching anything else.
        self._register_bracket_legs(signal_id, order)
        # A present but unreadable (or non-finite) quantity raises inside parse_optional
        # (#280); an order that reports none has no parent fill to reconcile, but its
        # legs still do, so absence reads as 0 here rather than ending the reconcile.
        parsed_filled_qty = parse_optional(getattr(order, "filled_qty", None))
        broker_filled_qty = 0.0 if parsed_filled_qty is None else parsed_filled_qty
        local_filled_qty = await asyncio.to_thread(
            get_live_signal_filled_qty, signal_id
        )
        missing_filled_qty = broker_filled_qty - local_filled_qty
        broker_order_id = _normalize_broker_order_id(getattr(order, "id", None))
        # `filled_avg_price` is the broker's average over the order's WHOLE cumulative quantity.
        # Without it there is no price to record, and a fill at 0.0 is not a fill (#124): persist
        # nothing, and the next reconciliation pass retries.
        cumulative_avg_price = (
            _positive_finite(getattr(order, "filled_avg_price", None))
            if missing_filled_qty > 0
            else None
        )
        fill_ts = (
            _broker_fill_timestamp(
                getattr(order, "filled_at", None), getattr(order, "updated_at", None)
            )
            if missing_filled_qty > 0
            else None
        )
        # #144: the order's own fill is booked FIRST and a leg's close only after it,
        # because a leg closes the position that fill opened: booking a leg against a
        # parent whose own fill could not be recovered drives the deployment's ledger
        # below zero (the close insert refuses it outright, but the leg would then stay
        # unbooked until the next connect - this function used to return early on exactly
        # that, leaving an already-booked leg behind).
        parent_fill_pending = missing_filled_qty > 0
        parent_fill_unrecoverable = parent_fill_pending and (
            cumulative_avg_price is None or fill_ts is None or broker_order_id is None
        )
        if parent_fill_pending and broker_order_id is not None:
            if cumulative_avg_price is None:
                logger.warning(
                    "Alpaca order has filled quantity but no usable filled_avg_price; not "
                    "persisting the missed fill, the next reconciliation pass retries",
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "signal_id": signal_id,
                            "broker_order_id": broker_order_id,
                            "filled_avg_price": str(getattr(order, "filled_avg_price", None)),
                            "missing_filled_qty": missing_filled_qty,
                        }
                    },
                )
            elif fill_ts is None:
                logger.warning(
                    "Alpaca order has filled quantity but neither a usable filled_at nor "
                    "updated_at; not persisting the missed fill with an invented time. "
                    "reconciliation runs only when the adapter connects, so the next "
                    "adapter connect retries it",
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "signal_id": signal_id,
                            "broker_order_id": broker_order_id,
                            "filled_at": str(getattr(order, "filled_at", None)),
                            "updated_at": str(getattr(order, "updated_at", None)),
                            "missing_filled_qty": missing_filled_qty,
                        }
                    },
                )
            else:
                execution = LiveExecution(
                    signal_id=UUID(signal_id),
                    # Placeholder: the save derives the remainder's own price from the
                    # cumulative average inside its transaction, because part of the order
                    # may already be recorded at a different price, and sets the verdict
                    # (`derived`, or `derived_unavailable` with the quantity still
                    # recorded at 0.0).
                    actual_price=cumulative_avg_price,
                    actual_price_observed=PRICE_DERIVED,
                    filled_qty=missing_filled_qty,
                    commission=_known_commission(order),
                    timestamp=fill_ts,
                    broker_order_id=broker_order_id,
                    dedupe_key=(
                        f"alpaca:order:{broker_order_id}:reconciled:{broker_filled_qty}"
                    ),
                    order_type=_order_type(order) or None,
                    requested_qty=_requested_order_qty(order),
                )
                persisted_qty = (
                    await ledger_writer.record_fill(
                        execution,
                        cumulative_filled_qty=broker_filled_qty,
                        save_live_execution=save_live_execution,
                        save_live_execution_up_to_cumulative=(
                            save_live_execution_up_to_cumulative
                        ),
                        cumulative_avg_price=cumulative_avg_price,
                        # This site always used the cumulative save: a missing
                        # or non-finite broker cumulative must fail closed,
                        # never fall through to a plain insert.
                        require_cumulative=True,
                        account_id=self.account_id,
                    )
                ).persisted_qty
                if persisted_qty > 0.0:
                    logger.info(
                        "Reconciled missed Alpaca fill",
                        extra={
                            "data": {
                                "signal_id": signal_id,
                                "broker_order_id": broker_order_id,
                                "filled_qty": persisted_qty,
                                "broker_cumulative_filled_qty": broker_filled_qty,
                                "local_cumulative_filled_qty": local_filled_qty,
                            }
                        },
                    )
                    recovered += 1
        if self.reports_late_pending_fills and broker_filled_qty > 0:
            await report_late_pending_fill(
                signal_id,
                fill_unbooked=parent_fill_unrecoverable,
                filled_at=_broker_fill_timestamp(getattr(order, "filled_at", None)),
                updated_at=_broker_fill_timestamp(getattr(order, "updated_at", None)),
                position_note=_late_fill_position_note(order),
            )
        if not parent_fill_unrecoverable:
            for leg in _order_legs(order):
                if await self._reconcile_bracket_leg_fill(signal_id, leg):
                    recovered += 1
        return recovered

    async def reconcile_executions(self, *, max_signals: int = 200) -> int:
        """Backfill missing fill quantity for recent signals in this Alpaca account.

        Recovers fills that completed while the daemon was down or crashed between
        broker submit and stream-event persistence. Uses the client_order_id == signal.id
        convention. Broker order quantities are cumulative, while local executions are
        stored as event deltas, so only the positive cumulative difference is persisted.

        Since #144 one pass also recovers the fills of a bracket's stop/target legs, which
        close the signal's position without any order of ours. Returns the number of signals
        with at least one recovered fill - a signal counted once however many fills it needed,
        because a leg's fill and the order's own are backfilled from the same fetch.
        """
        if self._trading_client is None:
            return 0
        recovered = 0
        before: tuple[datetime, str] | None = None
        while True:
            signal_ids = await self._fetch_reconciliation_page(before, max_signals)
            if not signal_ids:
                break
            for signal_id in signal_ids:
                try:
                    if await self._reconcile_signal_fill(signal_id):
                        recovered += 1
                except MoneyParseError as exc:
                    # An unreadable money field raises inside the parse; one
                    # malformed order must not stop the rest of the pass, and
                    # nothing is persisted for it. The next pass retries. Only
                    # parse failures are skipped — a programming error or a
                    # database ValueError must surface, not read as "unreadable
                    # order data".
                    logger.warning(
                        "Alpaca reconciliation skipped a signal with unreadable "
                        "order data",
                        extra={
                            "data": {
                                "account_id": self.account_id,
                                "signal_id": signal_id,
                                "error": str(exc),
                            }
                        },
                    )
            if len(signal_ids) < max_signals:
                break
            next_before = await asyncio.to_thread(
                get_live_signal_reconciliation_cursor, signal_ids[-1]
            )
            if next_before is None or next_before == before:
                break
            before = next_before
        try:
            await self._reconcile_reprotect_orders()
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca re-protect order reconciliation failed; leg fills may be "
                "missing until the next connect",
                extra={"data": {"account_id": self.account_id, "error": str(exc)}},
            )
        return recovered

    async def _reconcile_reprotect_orders(self) -> int:
        """Re-learn and backfill fills of re-placed exit protection (#350 on #277).

        The ``-reprotect`` orders are not signals, so the per-signal pass never
        sees them: this scan finds them by client order id on the ``status=all``
        nested listing - bounded like ``_list_filled_parents_with_held_legs`` -
        attributes their legs (or the lone order itself) to the verified entry
        signal, and backfills each filled slice once. Fills that verify no
        entry are flagged ``ledger_reconciliation_required``, never dropped.
        """
        client = self._trading_client
        if client is None:
            return 0
        get_orders = getattr(client, "get_orders", None)
        if not callable(get_orders):
            return 0
        # ``status=all`` is paged backwards from a persisted watermark: only
        # orders submitted after the earliest still-working ``-reprotect``
        # order seen last pass (or the last pass itself when none worked)
        # can still produce fills this pass needs. Terminal orders were
        # reconciled when they went terminal, and a working order's own
        # ``submitted_at`` bounds every fill it can still report - so older
        # history cannot hold an unbooked fill. Without the bound a
        # minute-bar account passes the 12,500-order page cap within weeks
        # and every connect's reconcile raises (#350 review). The cap stays
        # the fail-closed backstop; a failed pass never moves the watermark.
        pass_started = datetime.now(timezone.utc)
        after = await self._reprotect_reconcile_after()
        result = await self._list_orders_status_all(client, after=after)
        oldest_working: datetime | None = None
        recovered = 0
        for order in result:
            client_order_id = _order_attr(order, "client_order_id")
            coid_text = str(client_order_id or "")
            if _REPROTECT_CLIENT_ORDER_MARKER not in coid_text:
                continue
            submitted_candidates = [
                _order_attr(item, "submitted_at")
                for item in [order, *_order_legs(order)]
            ]
            statuses = [
                _order_status(item) for item in [order, *_order_legs(order)]
            ]
            # A ``done_for_day`` order can still fill next session, so it holds
            # the watermark like a working one (#632).
            if any(status not in _SWEEP_GONE_LEG_STATUSES for status in statuses):
                working_times = [
                    value
                    for value in submitted_candidates
                    if isinstance(value, datetime)
                ]
                if working_times:
                    candidate = min(working_times)
                    if oldest_working is None or candidate < oldest_working:
                        oldest_working = candidate
            entry_signal_id = await self._verified_reprotect_entry(
                _reprotect_entry_candidate(coid_text)
            )
            legs = _order_legs(order)
            if _order_class_text(order) == "oco":
                # Alpaca's OCO parent IS the take-profit order; the stop is
                # its only leg. Both are fillable orders with their own fills,
                # so both are reconciled - a filled parent is a real close,
                # not a container echo of its leg.
                targets = [order, *legs]
            else:
                targets = legs if legs else [order]
            if entry_signal_id is None:
                for item in targets:
                    item_status = _order_status(item)
                    if item_status not in {"filled", "partially_filled"}:
                        continue
                    try:
                        item_filled = parse_optional(
                            _order_attr(item, "filled_qty", None)
                        )
                    except MoneyParseError:
                        # A fill-status order whose quantity cannot be read is a fill we
                        # cannot size, not an unfilled one: flag it like any other
                        # unattributed fill instead of reading it as 0.0 and moving on
                        # (#721). The flag is once per broker order id.
                        item_filled = math.inf
                    if item_filled is not None and item_filled > 0.0:
                        flag_key = (
                            _bracket_leg_key(_order_attr(item, "id"))
                            or _control_order_id(_order_attr(item, "id"))
                            or coid_text
                        )
                        self._flag_reprotect_fill_unattributed(
                            item, client_order_id, flag_key
                        )
                continue
            for item in targets:
                leg_key = _bracket_leg_key(_order_attr(item, "id"))
                if leg_key is not None:
                    self._bracket_leg_order_id_to_signal_id[leg_key] = entry_signal_id
                if await self._reconcile_bracket_leg_fill(entry_signal_id, item):
                    recovered += 1
        await self._persist_reprotect_reconcile_watermark(
            oldest_working=oldest_working, pass_started=pass_started
        )
        return recovered

    async def _reprotect_reconcile_after(self) -> datetime | None:
        """The persisted ``after`` bound for the re-protect reconcile scan."""
        try:
            state = await asyncio.to_thread(
                get_live_adapter_state,
                self.account_id,
                _REPROTECT_RECONCILE_STATE_KEY,
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca re-protect reconcile watermark unreadable; scanning "
                "unbounded this pass: %r",
                exc,
            )
            return None
        raw = state.get("after") if isinstance(state, dict) else None
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(str(raw))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    async def _persist_reprotect_reconcile_watermark(
        self, *, oldest_working: datetime | None, pass_started: datetime
    ) -> None:
        """Advance the reconcile ``after`` bound after a complete pass.

        The bound is the earliest ``submitted_at`` among ``-reprotect``
        orders still working (they alone can report fills later), or the
        pass start when none worked. Minus the shared margin so a same-second
        submission or broker clock skew cannot fall below the bound.
        Best-effort: a failed write only means the next pass rescans more.
        """
        bound = oldest_working if oldest_working is not None else pass_started
        if bound.tzinfo is None:
            bound = bound.replace(tzinfo=timezone.utc)
        bound = bound - _ORDER_SCAN_AFTER_MARGIN
        try:
            await asyncio.to_thread(
                set_live_adapter_state,
                self.account_id,
                _REPROTECT_RECONCILE_STATE_KEY,
                {"after": bound.isoformat()},
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca re-protect reconcile watermark could not be persisted "
                "(%r); the next pass rescans from the older bound",
                exc,
            )

    async def backfill_commissions(self, *, now: datetime | None = None) -> int:
        """Price this account's still-unknown crypto commissions from posted ``CFEE`` activities.

        Crypto fees are posted in batches some time after the fills, so fills are stored with a
        NULL commission and this pass - run periodically by the daemon - fills them in once the
        batch covering them exists and while they are inside
        ``COMMISSION_BACKFILL_LOOKBACK``. It reads ``CFEE`` activities first (``CFEE.date`` is the
        posting date, not the trade date), works out which ``FILL`` window the relevant batches
        cover, then reads ``FILL`` and ``FEE`` activities over REST (alpaca-py has no activities
        method), allocates each (pair, batch)'s fee as documented in `live_runner.alpaca_fees`,
        and writes a group's priced side all or nothing. Every group that cannot be priced honestly
        keeps NULL and is logged; nothing is ever written as ``0.0``.

        Returns the number of executions whose commission was set. Never raises for broker data or
        a failed request: those are logged and retried on the next pass.
        """
        client = self._trading_client
        if client is None:
            return 0
        now = now or datetime.now(timezone.utc)
        rows = await asyncio.to_thread(
            list_live_executions_missing_commission,
            self.account_id,
            since=now - COMMISSION_BACKFILL_LOOKBACK,
            until=now,
        )
        candidates: list[dict[str, Any]] = []
        skipped: dict[str, list[str]] = {}
        for row in rows:
            kind = classify_alpaca_symbol(row["symbol"])
            if kind != "crypto":
                reason = (
                    f"not a crypto pair (symbol {row['symbol']!r} classifies as {kind}); no CFEE "
                    "applies and nothing else prices it"
                )
                skipped.setdefault(reason, []).append(str(row["execution_id"]))
            else:
                candidates.append(row)
        for reason, execution_ids in skipped.items():
            logger.info(
                "Alpaca commission backfill: skipping %s execution(s) with unknown commission: "
                "%s: %s",
                len(execution_ids),
                reason,
                ", ".join(execution_ids),
                extra={"data": {"account_id": self.account_id, "execution_ids": execution_ids}},
            )
        if not candidates:
            return 0

        candidate_times = []
        for row in candidates:
            timestamp = row.get("timestamp")
            if timestamp is None:
                timestamp = now - COMMISSION_BACKFILL_LOOKBACK
            elif timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            candidate_times.append(timestamp)

        # CFEE first: its batches decide which fills can be priced at all, and how far back the
        # FILL listing must reach to cover every relevant batch window. CFEE/FEE filter by New
        # York calendar day (#149), so the listing is widened by a day on both sides and
        # re-filtered here on the real timestamps.
        cfee_after = min(candidate_times) - CFEE_LOOKBACK_MARGIN
        try:
            raw_cfees = await asyncio.to_thread(
                fetch_account_activities,
                client,
                "CFEE",
                after=cfee_after - ACTIVITY_WINDOW_OVERLAP,
                until=now + ACTIVITY_WINDOW_OVERLAP,
            )
            cfees = select_activity_window(
                raw_cfees, after=cfee_after, until=now, field="created_at"
            )
            fill_start = fee_fill_window_start(candidate_times, cfees)
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca commission backfill: reading CFEE activities failed; commissions stay "
                "unknown until the next pass",
                extra={"data": {"account_id": self.account_id, "error": str(exc)}},
            )
            return 0
        if fill_start is None:
            logger.info(
                "Alpaca commission backfill: no posted CFEE batch can cover %s execution(s); "
                "their fee batch is not posted yet - retried on a later pass: %s",
                len(candidates),
                ", ".join(str(row["execution_id"]) for row in candidates),
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "execution_ids": [str(row["execution_id"]) for row in candidates],
                    }
                },
            )
            return 0

        # Does an earlier CFEE batch exist before the first fetched one? If so its coverage
        # window is truncated and it must fail closed when relevant. With no predecessor it is
        # the account's first batch ever - then it is complete only if no *crypto* fills exist
        # before the FILL fetch bound either (equity fills cannot sit in a crypto CFEE batch's
        # coverage, so they must not open the window). The CFEE probe is a single request; the
        # crypto-fill scan pages FILL ascending for the account's earliest crypto fill. A found
        # instant never changes, so it is cached; an unfinished scan is cached as
        # CRYPTO_FILL_SCAN_UNKNOWN and fails closed on every later pass exactly as re-scanning
        # would; a ``None`` ("no crypto fill up to the scan's ``until``") is deliberately NOT
        # cached - a fill posted after the scan can still predate ``fill_start`` later, so the
        # next pass rescans. ``None`` with crypto candidates present is an anomaly, so the
        # rescan is rare.
        first_batch_open = False
        try:
            if cfees:
                first_cfee_at = min(cfee_created_at(raw) for raw in cfees)
                first_batch_open = await asyncio.to_thread(
                    has_earlier_account_activity,
                    client,
                    "CFEE",
                    before=first_cfee_at,
                    field="created_at",
                )
            if not first_batch_open:
                earliest = self._earliest_crypto_fill_at
                if earliest is _CRYPTO_FILL_SCAN_PENDING:
                    earliest = await asyncio.to_thread(
                        earliest_crypto_fill_at,
                        client,
                        until=now + ACTIVITY_WINDOW_OVERLAP,
                    )
                    if earliest is not None:
                        self._earliest_crypto_fill_at = earliest
                if earliest is None:
                    # Candidates are crypto-only (filtered above), so a completed scan that
                    # found no crypto fill at all while crypto executions await a commission
                    # means the broker account or symbol mapping is likely wrong. ``None`` is
                    # deliberately not cached, so every pass re-pages the history until a fill
                    # appears - warn so the anomaly is visible instead of silent request spend.
                    logger.warning(
                        "Alpaca commission backfill: the FILL-history scan found no crypto "
                        "fills, yet %s crypto execution(s) await a commission; each pass "
                        "rescans the history - check the account and symbol mapping",
                        len(candidates),
                        extra={"data": {"account_id": self.account_id}},
                    )
                # ``<=``: the FILL listing is ``(fill_start, now]``, exclusive of the bound,
                # so a crypto fill exactly at ``fill_start`` is never fetched - it opens the
                # window like any earlier one.
                first_batch_open = earliest is CRYPTO_FILL_SCAN_UNKNOWN or (
                    earliest is not None and earliest <= fill_start
                )
            fills = await asyncio.to_thread(
                fetch_account_activities, client, "FILL", after=fill_start, until=now
            )
            raw_fees = await asyncio.to_thread(
                fetch_account_activities,
                client,
                "FEE",
                after=cfee_after - ACTIVITY_WINDOW_OVERLAP,
                until=now + ACTIVITY_WINDOW_OVERLAP,
            )
            usd_fees = select_activity_window(
                raw_fees, after=cfee_after, until=now, field="created_at"
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca commission backfill: reading account activities failed; commissions stay "
                "unknown until the next pass",
                extra={"data": {"account_id": self.account_id, "error": str(exc)}},
            )
            return 0

        candidate_pairs = {crypto_pair_key(row["symbol"]) for row in candidates}
        order_ids = sorted(
            {
                str(item.get("order_id") or "").strip()
                for item in fills
                if crypto_pair_key(item.get("symbol")) in candidate_pairs
            }
            - {""}
        )
        local_rows = await asyncio.to_thread(
            list_live_executions_for_broker_orders, self.account_id, order_ids
        )
        plans, unplaced, pending = plan_commission_backfill(
            candidates=candidates,
            fill_activities=fills,
            cfee_activities=cfees,
            fee_activities=usd_fees,
            local_rows=local_rows,
            now=now,
            first_batch_open=first_batch_open,
        )
        for message in unplaced:
            logger.warning(
                "Alpaca commission backfill: leaving commission unknown (CFEE not attributable): "
                "%s",
                message,
                extra={"data": {"account_id": self.account_id}},
            )
        for message in pending:
            logger.info(
                "Alpaca commission backfill: %s",
                message,
                extra={"data": {"account_id": self.account_id}},
            )
        updated = 0
        for plan in plans:
            if plan.commissions:
                applied = await asyncio.to_thread(
                    apply_live_execution_commissions, self.account_id, plan.commissions
                )
                updated += applied
                logger.info(
                    "Alpaca commission backfill: priced %s execution(s) of %s on %s from CFEE",
                    applied,
                    plan.pair,
                    plan.end.isoformat(),
                    extra={
                        "data": {"account_id": self.account_id, "commissions": plan.commissions}
                    },
                )
            if plan.problem is not None:
                logger.warning(
                    "Alpaca commission backfill: leaving part of the CFEE of %s on %s "
                    "unallocated, those commissions stay unknown: %s",
                    plan.pair,
                    plan.end.isoformat(),
                    plan.problem,
                    extra={"data": {"account_id": self.account_id}},
                )
            for warning in plan.warnings:
                logger.warning(
                    "Alpaca commission backfill: %s on %s posted %s",
                    warning,
                    plan.pair,
                    plan.end.isoformat(),
                    extra={"data": {"account_id": self.account_id}},
                )
        return updated

    async def disconnect(self) -> None:
        # Stop the marker replay first: it places orders and must not race
        # the client teardown below. Markers it did not reach stay pending
        # for the next connect.
        await self._cancel_exit_reprotection_recovery()
        stream = self._trading_stream
        self._trading_stream = None
        self._subscribed_stream = None
        self._trading_client = None
        self._historical_data_client = None
        self._crypto_data_client = None
        self._connected = False
        if stream is None:
            return

        stop_ws = getattr(stream, "stop_ws", None)
        stop = getattr(stream, "stop", None)
        try:
            if callable(stop_ws):
                result = stop_ws()
                if inspect.isawaitable(result):
                    await result
            elif callable(stop):
                result = stop()
                if inspect.isawaitable(result):
                    await result
        except Exception as exc:  # except-kind: loop-survival
            logger.warning(
                "Failed to stop Alpaca stream cleanly",
                extra={"data": {"account_id": self.account_id, "error": str(exc)}},
            )

    def _load_alpaca_order_types(
        self,
    ) -> tuple[Any, Any, Any]:
        try:
            from alpaca.trading.enums import OrderSide, TimeInForce
            from alpaca.trading.requests import MarketOrderRequest
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "alpaca-py is required for AlpacaLiveAdapter. Install package 'alpaca-py'."
            ) from exc
        return OrderSide, TimeInForce, MarketOrderRequest

    async def _recover_existing_signal_order(
        self,
        trading_client: Any,
        canonical_signal_id: str,
    ) -> str:
        raw_existing_order_id = await asyncio.to_thread(
            get_live_signal_broker_order_id, canonical_signal_id
        )
        if raw_existing_order_id:
            existing_order_id = _normalize_broker_order_id(raw_existing_order_id)
            if existing_order_id is None:
                raise RuntimeError(
                    "Alpaca persisted broker order id is invalid; refusing duplicate submission."
                )
            return existing_order_id

        try:
            recovered_order = await asyncio.to_thread(
                trading_client.get_order_by_client_id,
                canonical_signal_id,
            )
        except Exception as exc:  # except-kind: money-decision
            raise RuntimeError(
                "Alpaca canonical signal already exists and broker recovery failed; "
                "refusing possible duplicate submission."
            ) from exc
        recovered_order_id = _normalize_broker_order_id(getattr(recovered_order, "id", None))
        if recovered_order_id is None:
            raise RuntimeError(
                "Alpaca canonical signal already exists without a recoverable broker "
                "order id; refusing possible duplicate submission."
            )
        persisted = await asyncio.to_thread(
            set_live_signal_broker_order_id,
            canonical_signal_id,
            recovered_order_id,
        )
        if not persisted:
            raise RuntimeError("Failed to persist recovered Alpaca broker order id.")
        logger.info(
            "Recovered accepted Alpaca order without resubmitting",
            extra={
                "data": {
                    "signal_id": canonical_signal_id,
                    "broker_order_id": recovered_order_id,
                }
            },
        )
        return recovered_order_id

    def _resolve_broker_sl_tp(self, signal: LiveSignal) -> tuple[float, float]:
        """Resolve absolute SL/TP prices from signal metadata.

        Fail closed: sizing divided the risk budget by the stop distance, so an
        order without SL/TP would open an unbounded position. Exit-only orders
        (risk_sizing_mode == 'exit_only') close an existing position, reduce
        exposure and legitimately carry no SL/TP — the guard applies to
        opening orders only.
        """
        metadata = signal.metadata or {}
        exit_only = (
            str(metadata.get("risk_sizing_mode") or "") == EXIT_ONLY_RISK_SIZING_MODE
        )
        if exit_only:
            # Exit-only orders are SIMPLE market closes: ``_build_order_request``
            # passes ``stop_loss=None``/``take_profit=None``, so the resolved
            # prices are never used and level parsing must not refuse the exit.
            # The daemon strips every SL/TP alias before an exit reaches the
            # adapter today; returning early keeps that true even if a stray
            # or boolean level survives into the payload.
            return float("nan"), float("nan")
        # One allowlist and one resolver for both levels (G19). Money parsing
        # is the only mode (maintainer decision 2026-11-29): a boolean level
        # refuses here instead of reaching the broker as the price 1.0, and a
        # non-finite or non-positive level is still refused below, after the
        # missing-level guard.
        stop_loss = resolve_signal_level(metadata, SL_METADATA_KEYS).price
        take_profit = resolve_signal_level(metadata, TP_METADATA_KEYS).price
        # C1: explicit unbounded-take-profit policy (processor-declared) —
        # stop-only order, never an invented bracket.
        unbounded_tp = take_profit is None and is_unbounded_tp(metadata)
        missing = [
            name
            for name, value in (("stop_loss", stop_loss), ("take_profit", take_profit))
            if value is None
        ]
        if missing and not (unbounded_tp and missing == ["take_profit"]):
            raise ValueError(
                "Refusing to submit Alpaca order without "
                f"{' and '.join(missing)} (signal_id={signal.id}, "
                f"symbol={signal.symbol}); opening an unbounded position is not allowed."
            )
        if missing:
            if unbounded_tp and stop_loss is not None:
                # CodeRabbit round: the early return must not bypass the
                # finite/positive validation below — an invalid stop would
                # reach StopLossRequest unchecked.
                if math.isnan(stop_loss) or math.isinf(stop_loss) or stop_loss <= 0:
                    raise ValueError(
                        f"Invalid stop_loss price for {signal.symbol}: {stop_loss!r}; "
                        "refusing to submit."
                    )
                return float(stop_loss), float("nan")
            return float("nan"), float("nan")
        # `missing` handled every None above: it either raised or returned, so
        # both are prices here. Re-stated as a check rather than a suppression:
        # mypy cannot correlate the `missing` scan with the loop below or with
        # the return, and an explicit refusal keeps the invariant visible (and
        # fails closed with a message instead of a TypeError) if the control
        # flow above is ever reordered.
        if stop_loss is None or take_profit is None:
            raise ValueError(
                "Refusing to submit Alpaca order with a missing level "
                f"(signal_id={signal.id}, symbol={signal.symbol}); "
                "opening an unbounded position is not allowed."
            )
        # parse_money enforces readability and finiteness, not positivity:
        # a zero or negative level still resolves as a "price" and must be
        # refused here before it reaches the bracket request.
        for name, value in (("stop_loss", stop_loss), ("take_profit", take_profit)):
            if math.isnan(value) or math.isinf(value) or value <= 0:
                raise ValueError(
                    f"Invalid {name} price for {signal.symbol}: {value!r}; "
                    "refusing to submit."
                )
        return float(stop_loss), float(take_profit)

    def _normalize_bracket_entry(self, signal: LiveSignal, qty: float) -> tuple[LiveSignal, float]:
        """Bring an entry onto the grid Alpaca accepts for bracket/OTO orders.

        Runs before the signal row is persisted (B-8), so a refusal here never
        leaves a persisted signal without a broker order. The persisted
        metadata carries exactly the qty and SL/TP that are submitted.
        Exit-only orders are simple orders: only their qty is stamped, because
        ``_require_exit_position`` may have capped or floored it and a row
        asking for more than was sent reads as unfilled forever (#578).
        """
        metadata = dict(signal.metadata or {})
        if str(metadata.get("risk_sizing_mode") or "") == EXIT_ONLY_RISK_SIZING_MODE:
            metadata["qty"] = qty
            metadata["explicit_qty"] = qty
            return signal.model_copy(update={"metadata": metadata}), qty
        kind = classify_alpaca_symbol(signal.symbol)
        if kind == "crypto":
            raise ValueError(
                f"Alpaca does not support bracket/OTO orders for crypto ({signal.symbol}); "
                f"refusing to submit before persistence (signal_id={signal.id})."
            )
        if kind != "us_equity":
            # Fail closed: an unclassifiable symbol (a pair outside CRYPTO_QUOTES such as
            # BTC-EUR, an option, a malformed symbol) could be a crypto/non-equity that Alpaca
            # rejects only after the row is persisted (B-8).
            raise ValueError(
                f"Cannot verify {signal.symbol} is a US equity; Alpaca bracket/OTO orders are "
                f"only supported for US equities, refusing to submit before persistence "
                f"(signal_id={signal.id})."
            )
        if metadata.get("extended_hours"):
            raise ValueError(
                _EXTENDED_HOURS_BRACKET_MESSAGE.format(
                    signal_id=signal.id, symbol=signal.symbol
                )
            )
        whole_qty = _floor_to_whole_shares(qty)
        if whole_qty < 1:
            raise ValueError(
                f"Risk-sized qty {qty!r} for {signal.symbol} is below one whole share; "
                "Alpaca bracket orders require whole shares, and rounding up would "
                f"exceed the risk budget (signal_id={signal.id})."
            )
        if whole_qty != qty:
            logger.info(
                "Floored Alpaca bracket entry qty to whole shares",
                extra={
                    "data": {
                        "signal_id": str(signal.id),
                        "symbol": signal.symbol,
                        "risk_sized_qty": qty,
                        "submitted_qty": whole_qty,
                    }
                },
            )
        metadata["qty"] = whole_qty
        metadata["explicit_qty"] = whole_qty
        # The legs are rounded toward the price the ORDER rests or fills at:
        # for a resting pending entry that is its ROUNDED trigger
        # (``pending_entry_level``), not the strategy's resolved level the
        # gate deliberately keeps in ``theoretical_price`` as the sizing
        # reference. A sub-tick trigger (100.004 on a cent grid, resting at
        # 100.00) whose stop is rounded against the unrounded level can land
        # the stop exactly on the resting trigger, so the fill stops out at
        # once - and the gate's own SL/TP guard cannot see it, because it
        # compares the pre-rounding stop against the rounded level.
        pending = pending_entry_spec(signal.metadata)
        if pending is not None and math.isfinite(pending.level) and pending.level > 0:
            entry_price = float(pending.level)
        else:
            entry_price = float(signal.theoretical_price)
        if not math.isfinite(entry_price) or entry_price <= 0:
            raise ValueError(
                f"Invalid reference price for {signal.symbol}: "
                f"{signal.theoretical_price!r}; refusing to submit."
            )
        _round_bracket_levels_in_place(metadata, entry_price=entry_price, signal=signal)
        normalized = signal.model_copy(update={"metadata": metadata})
        # Missing/NaN/inf/non-positive levels are refused here, not after
        # persistence, so a refusal never leaves a signal row without an order.
        self._resolve_broker_sl_tp(normalized)
        return normalized, whole_qty

    def _build_order_request(
        self,
        signal: LiveSignal,
        *,
        qty: float,
        order_side: Any,
        time_in_force: Any,
        market_request_cls: Any,
        client_order_id: str,
    ) -> Any:
        qty = coerce_positive_live_qty(qty, field_name="Alpaca order qty")
        if signal.action not in {"buy", "sell"}:
            # Fail closed: an unmapped action must never fall through to SELL.
            raise ValueError(f"Unsupported signal action: {signal.action}")
        stop_loss_price, take_profit_price = self._resolve_broker_sl_tp(signal)
        extended_hours = bool((signal.metadata or {}).get("extended_hours"))
        if signal.action == "buy":
            side = order_side.BUY
        else:
            side = order_side.SELL
        exit_only = (
            str((signal.metadata or {}).get("risk_sizing_mode") or "")
            == EXIT_ONLY_RISK_SIZING_MODE
        )
        if extended_hours and not exit_only:
            # The broker rejects bracket orders with extended_hours enabled
            # ("bracket order has non-zero extended_hours value", HTTP 422), and
            # OTO bracket legs cannot execute outside regular hours anyway.
            # Fail closed rather than silently dropping the SL/TP the risk
            # sizing assumed: the caller must choose bounded-hours bracket or
            # naked extended-hours — and naked entries are not allowed.
            raise ValueError(
                _EXTENDED_HOURS_BRACKET_MESSAGE.format(
                    signal_id=signal.id, symbol=signal.symbol
                )
            )
        # C1: explicit unbounded policy rides as OTO (entry + stop leg,
        # no take-profit leg) instead of an invented bracket.
        unbounded_tp = (
            not exit_only
            and isinstance(take_profit_price, float)
            and math.isnan(take_profit_price)
            and is_unbounded_tp(signal.metadata)
        )
        if unbounded_tp:
            order_class = OrderClass.OTO
            take_profit_leg = None
        else:
            order_class = OrderClass.SIMPLE if exit_only else OrderClass.BRACKET
            take_profit_leg = (
                None if exit_only else TakeProfitRequest(limit_price=take_profit_price)
            )
        # Entries ride GTC so the SL/TP legs survive the session close: a DAY
        # bracket/OTO's stop leg expires at 4pm ET and leaves the filled
        # position naked overnight (paper soak 2026-11-25). Alpaca accepts
        # ``gtc`` on bracket/OTO parents, market parent included (its order
        # docs restrict advanced-order TIF to day/gtc and allow gtc on market
        # orders); ``extended_hours`` stays False. A bare exit-only market
        # order keeps DAY: it carries no resting leg to protect, it is meant
        # to fill in the session it was submitted, and a DAY expiry surfaces
        # an unfilled exit through the terminal-order reconciliation rather
        # than silently carrying a stale exit into a later session.
        entry_time_in_force = (
            time_in_force.DAY if exit_only else time_in_force.GTC
        )
        # #527: a pending entry rests at its level instead of filling now.
        # Alpaca's bracket/OTO classes accept only market or limit parents,
        # so a "stop" pending is refused loudly rather than submitted
        # unprotected; a "limit" parent keeps the same BRACKET/OTO legs. The
        # us-equity check repeats _normalize_bracket_entry's #241 boundary so
        # a direct builder call cannot slip a crypto parent through.
        pending = pending_entry_spec(signal.metadata)
        if pending is not None:
            if exit_only:
                raise ValueError(
                    "Alpaca pending-entry metadata on an exit-only order "
                    f"(signal_id={signal.id}, symbol={signal.symbol}); "
                    "refusing to submit."
                )
            if pending.order_type != "limit":
                raise ValueError(
                    f"Alpaca cannot carry protective SL/TP on a "
                    f"{pending.order_type} pending entry "
                    f"(signal_id={signal.id}, symbol={signal.symbol}); "
                    "only 'limit' parents are accepted by the bracket/OTO "
                    "order classes. Refusing to submit."
                )
            if classify_alpaca_symbol(signal.symbol) != "us_equity":
                raise ValueError(
                    f"Alpaca pending entries require a US-equity symbol "
                    f"({signal.symbol}); refusing to submit "
                    f"(signal_id={signal.id})."
                )
            # #562 pre-mortem: a bracket/OTO parent rides GTC and carries no
            # broker-side wall-clock expiry (unlike cTrader's GOOD_TILL_DATE,
            # which the request builder refuses already-expired), so an
            # absolute expiry the runner's clock already passed would rest
            # here until the next pass's sweep and could fill on a level
            # nobody re-validated. Refuse at the wire, same as cTrader.
            if pending.expiry_time is not None and pending.expiry_time <= (
                datetime.now(timezone.utc)
            ):
                raise ValueError(
                    f"Alpaca pending entry for {signal.symbol} expired at "
                    f"{pending.expiry_time.isoformat()} - at or before the "
                    "order was built; refusing instead of resting an "
                    "already-expired order."
                )
            from alpaca.trading.requests import LimitOrderRequest

            return LimitOrderRequest(
                time_in_force=entry_time_in_force,
                extended_hours=False,
                order_class=order_class,
                take_profit=take_profit_leg,
                stop_loss=StopLossRequest(stop_price=stop_loss_price),
                symbol=signal.symbol,
                qty=qty,
                side=side,
                limit_price=pending.level,
                client_order_id=client_order_id,
            )
        return market_request_cls(
            time_in_force=entry_time_in_force,
            extended_hours=False,
            order_class=order_class,
            take_profit=take_profit_leg,
            stop_loss=None if exit_only else StopLossRequest(stop_price=stop_loss_price),
            symbol=signal.symbol,
            qty=qty,
            side=side,
            client_order_id=client_order_id,
        )

    async def _persist_submitted_order_id(
        self,
        canonical_signal_id: str,
        broker_order_id: str,
        *,
        submitted_at: datetime | None = None,
        acknowledged_at: datetime | None = None,
    ) -> None:
        normalized_order_id = _normalize_broker_order_id(broker_order_id)
        if normalized_order_id is None:
            raise RuntimeError("Alpaca order response has no valid broker order id.")
        persisted = await asyncio.to_thread(
            set_live_signal_broker_order_id,
            canonical_signal_id,
            normalized_order_id,
            submitted_at=submitted_at,
            acknowledged_at=acknowledged_at,
        )
        if not persisted:
            raise RuntimeError("Failed to persist Alpaca broker order id.")

    async def _require_exit_position(self, signal: LiveSignal, qty: float) -> float:
        """Fail closed unless an exit-only order provably reduces a live position.

        Alpaca closes a position with an ordinary opposing market order, so an
        exit-only order whose position has already gone would silently OPEN one -
        and because the exit-only path drops the mandatory SL/TP legs it would
        open it unbounded. The same is true of an order larger than the position:
        the excess becomes a new naked position on the other side.

        Returns the quantity to submit, capped at the broker's current position
        and rounded down to the quantity step (#121 review).
        Capping rather than refusing is deliberate: the order's intent is to
        close what exists, and refusing would leave the exposure in place. The
        cap is logged because a size mismatch means the daemon's book moved
        under us.
        """
        if not (
            str((signal.metadata or {}).get("risk_sizing_mode") or "")
            == EXIT_ONLY_RISK_SIZING_MODE
        ):
            return qty
        symbol = str(signal.symbol or "").strip().upper()
        quantities = [
            quantity
            for position in await self.get_positions()
            if str(position.get("symbol") or "").strip().upper() == symbol
            and not _is_flat(quantity := _position_qty(position))
        ]
        if not quantities:
            raise ValueError(
                "Refusing Alpaca exit-only order for "
                f"{symbol} (action={signal.action}, signal_id={signal.id}): "
                "no live broker position to close. An exit-only order without a "
                "position would OPEN one, and without its mandatory SL/TP."
            )
        if any(quantity > 0 for quantity in quantities) and any(
            quantity < 0 for quantity in quantities
        ):
            raise ValueError(
                f"Refusing Alpaca exit-only order for {symbol}: the broker book "
                "holds mixed long and short positions, so no single close is "
                "unambiguous."
            )
        close_action = "sell" if quantities[0] > 0 else "buy"
        if signal.action != close_action:
            position_side = "long" if close_action == "sell" else "short"
            raise ValueError(
                f"Refusing Alpaca exit-only order for {symbol}: a {signal.action} "
                f"does not close a {position_side} position (its close side is "
                f"{close_action!r}); it would open or extend exposure instead of "
                "reducing it."
            )
        position_qty = abs(quantities[0])
        if qty > position_qty:
            logger.warning(
                "Capping Alpaca exit-only order to the broker position; the "
                "requested quantity exceeded it and the excess would open a new "
                "naked position",
                extra={
                    "data": {
                        "signal_id": str(signal.id),
                        "symbol": symbol,
                        "requested_qty": qty,
                        "broker_position_qty": position_qty,
                    }
                },
            )
            qty = position_qty
        # A partial of a fractional position (1/3 of 0.5 = 0.1666...) has more
        # decimals than Alpaca accepts.
        return floor_exit_qty_to_step(symbol, qty=qty, step=self.exit_qty_step(symbol))

    # ── Exit on a protected position (#145) ─────────────────────────────────
    #
    # Every Alpaca entry is a bracket, and its stop/take-profit legs reserve the
    # position's shares: a separate exit order is refused with "insufficient
    # qty". An exit-only order therefore has to release the protection first.
    # The ordering is the fail-closed part:
    #
    # * Before the exit submit, any failure restores the protection for the
    #   *current* position and refuses the exit - the account never ends up
    #   with less protection than it had.
    # * After the submit, the remainder is re-protected at the levels the
    #   cancelled orders carried: the original SL/TP, or the current trailing
    #   level when trailing amended the broker stop (maintainer decision on
    #   #145). A failed re-place is a CRITICAL alert plus the persisted
    #   ``exit_reprotection`` marker, which ``connect`` replays.

    async def _symbol_position_qty(self, symbol: str) -> float | None:
        """The signed broker quantity for ``symbol``, ``None`` when flat."""
        for position in await self.get_positions():
            if str(position.get("symbol") or "").strip().upper() != symbol:
                continue
            qty = _position_qty(position)
            return None if _is_flat(qty) else qty
        return None

    def _collect_exit_protection(
        self,
        order: Any,
        *,
        symbol: str,
        side: str,
        found: dict[str, dict[str, Any]],
        ancestors: tuple[Any, ...] = (),
    ) -> None:
        """Record ``order`` (and its live legs) as exit protection, when it is.

        Only working orders on the reducing ``side`` of ``symbol`` count.
        Market orders are skipped: a working market sell/buy is an exit in
        flight, not bracket protection - it frees shares itself and must never
        be cancelled for one. Entry parents (``bracket``/``oto``/``mleg``) are
        skipped with their legs while they work: a pending entry protects
        nothing that is open yet. Legs are collected only under a *filled*
        parent (the held stop leg of a filled bracket) or a working ``oco``
        parent (the re-placed protection of an earlier partial exit, #145).
        Alpaca's OCO parent IS the take-profit order - the ``oco`` class marks
        the pair, the parent carries the limit price and the stop is its only
        leg - so the parent is a candidate like any other working order, and
        cancelling it cancels the pair.

        The leg heuristic is deliberately loose: an entry-class order listed
        top-level WITHOUT legs (``is_leg`` via ``not legs``) is treated as a
        candidate, so a future *limit or stop* entry would be collected and
        cancelled as protection - fail-closed, since leaving real protection
        uncancelled is the worse error. What keeps a leg-less pending entry
        safe today is the market-type filter in ``_add_exit_protection_candidate``:
        pending entries are market orders and never qualify (#350 review).
        """
        order_class = _order_class_text(order)
        legs = _order_legs(order)
        # Alpaca stamps a bracket's LEGS with the parent's class too
        # (order_class='bracket' on the take-profit limit and the stop), so
        # the class alone cannot tell an entry parent from its leg: a leg is
        # reached through a parent (``ancestors``) or, in the open listing of
        # a filled bracket, appears top-level without legs of its own.
        is_leg = bool(ancestors) or not legs
        if order_class not in _ENTRY_ORDER_CLASSES or is_leg:
            self._add_exit_protection_candidate(
                order,
                symbol=symbol,
                side=side,
                found=found,
                ancestors=ancestors,
            )
        status = _order_status(order)
        if status != "filled" and order_class != "oco":
            return
        for leg in legs:
            self._collect_exit_protection(
                leg,
                symbol=symbol,
                side=side,
                found=found,
                ancestors=(*ancestors, order),
            )

    @staticmethod
    def _add_exit_protection_candidate(
        order: Any,
        *,
        symbol: str,
        side: str,
        found: dict[str, dict[str, Any]],
        ancestors: tuple[Any, ...] = (),
    ) -> None:
        parent = ancestors[-1] if ancestors else None
        item_symbol = _order_symbol(order)
        if not item_symbol and parent is not None:
            item_symbol = _order_symbol(parent)
        if item_symbol != symbol:
            return
        item_side = _order_side(order)
        if not item_side and parent is not None:
            item_side = _order_side(parent)
        if item_side != side:
            return
        # ``done_for_day`` stays in: the order resumes with the next session, so
        # an exit that left it alone would leave it larger than the remainder
        # (#632, maintainer decision 2026-12-22).
        if _order_status(order) in _SWEEP_GONE_LEG_STATUSES:
            return
        order_type = _order_type(order)
        if "market" in order_type:
            return
        order_id = _control_order_id(_order_attr(order, "id"))
        if order_id is None:
            return
        # Coverage identity is the order plus EVERY ancestor id, terminal or
        # not: a filled bracket parent is terminal yet is exactly the key
        # that links its TP leg (seen top-level) to its held SL leg (seen
        # through ``status=all``). ``cancel_ids`` keeps its own semantics -
        # only still-working ancestors are cancelled.
        coverage_ids = _ancestor_ids_including_terminal(order_id, ancestors)
        if order_id in found:
            # The same order reached twice (top-level AND nested under its
            # filled parent): keep the FIRST record's levels but merge the
            # coverage ids so both sightings count as one protection unit.
            existing = found[order_id]
            existing_ids = set(existing.get("coverage_ids") or ())
            existing["coverage_ids"] = existing_ids | coverage_ids
            return
        # A leg is cancelled through its own id; a still-working ancestor (the
        # OCO container an exit re-places, #145) goes too, while a terminal one
        # (a filled bracket parent) cannot be cancelled and is skipped.
        cancel_ids = _ancestor_ids_excluding_terminal(order_id, ancestors)
        found[order_id] = {
            "order_id": order_id,
            "cancel_ids": cancel_ids,
            "coverage_ids": coverage_ids,
            "order_type": order_type,
            "stop_price": _positive_finite(_order_attr(order, "stop_price", None)),
            "limit_price": _positive_finite(_order_attr(order, "limit_price", None)),
            # ``None`` is "unreadable" (absent, unparseable, non-finite or non-positive): the
            # re-protect path alerts and keeps its marker pending rather than counting it as
            # covered or as zero (#350, #721).
            "qty": _positive_finite(_order_attr(order, "qty", None)),
        }

    async def _exit_protection_candidates(
        self, client: Any, symbol: str, side: str
    ) -> list[dict[str, Any]]:
        """Every resting order protecting ``symbol``'s position on ``side``.

        The ``status=open`` listing sees top-level orders (a filled bracket's
        take-profit leg, a working OCO parent); the ``status=all`` listing of
        filled parents sees the ``held`` stop leg that no open listing returns
        (#174). Both are needed: missing one leaves quantity reserved and the
        exit rejected, or protection uncancelled and later orphaned.
        """
        orders = await self._listed_working_orders(client, {symbol})
        return self._exit_protection_candidates_from_orders(
            orders, symbol=symbol, side=side
        )

    def _exit_protection_candidates_from_orders(
        self, orders: list[Any], *, symbol: str, side: str
    ) -> list[dict[str, Any]]:
        """``_exit_protection_candidates`` over an already-fetched listing.

        Lets a caller reconcile candidates and the working book against one
        snapshot of the order book instead of two listings taken at
        different moments (#367 review).
        """
        found: dict[str, dict[str, Any]] = {}
        for order in orders:
            self._collect_exit_protection(
                order, symbol=symbol, side=side, found=found
            )
        return list(found.values())

    async def _exit_protection_plan(
        self, signal: LiveSignal, qty: float
    ) -> dict[str, Any] | None:
        """The protection an exit-only order must release, or ``None``.

        ``None`` means "submit exactly as before": the signal is not
        exit-only, there is no live position, or nothing reserves its
        quantity. A *partial* exit on protected quantity must be able to name
        the levels to re-place, so several distinct stop or take-profit prices
        - protection that cannot be attributed to one tranche - refuse the
        exit here, inside ``order_not_submitted``, before any broker write.
        """
        metadata = signal.metadata or {}
        if str(metadata.get("risk_sizing_mode") or "") != EXIT_ONLY_RISK_SIZING_MODE:
            return None
        symbol = str(signal.symbol or "").strip().upper()
        client = self._trading_client
        if client is None:
            return None
        position_qty = await self._symbol_position_qty(symbol)
        if position_qty is None:
            return None
        side = "sell" if position_qty > 0 else "buy"
        candidates = await self._exit_protection_candidates(client, symbol, side)
        if not candidates:
            return None
        entry_signal_id = await self._entry_signal_for_position(signal, symbol)
        plan: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "position_qty": abs(position_qty),
            "exit_qty": qty,
            "entry_signal_id": entry_signal_id,
            "reprotect_qty": max(abs(position_qty) - qty, 0.0),
            "order_ids": sorted(
                {cid for c in candidates for cid in c["cancel_ids"]}
            ),
            "stop_price": None,
            "stop_limit_price": None,
            "take_profit_price": None,
            # Every candidate verbatim: when the levels are ambiguous the
            # scalar fields above stay ``None``, but the recovery marker and
            # the restore path still know exactly which orders protected the
            # position and at which levels/quantities (#350 review).
            "protection": [
                {
                    "kind": _exit_protection_kind(c),
                    "order_type": c["order_type"],
                    "stop_price": c["stop_price"],
                    "limit_price": c["limit_price"],
                    "qty": c["qty"],
                }
                for c in candidates
            ],
        }
        stops = [c for c in candidates if _exit_protection_kind(c) == "stop"]
        take_profits = [c for c in candidates if _exit_protection_kind(c) == "tp"]
        unclassified = [
            c for c in candidates if _exit_protection_kind(c) is None
        ]
        if _is_flat(plan["reprotect_qty"]):
            # The exit covers the whole broker position: nothing is re-placed,
            # so ambiguous levels cannot hurt - but the recovery marker still
            # gets the one unambiguous level, never a guess. ``stop_limit_price``
            # is set here too: the in-lock signature always derives it from the
            # candidates, and leaving it ``None`` refused every full exit over
            # a stop-limit protection as "the working protection changed".
            plan["stop_price"] = _single_level([c["stop_price"] for c in stops])
            plan["stop_limit_price"] = _single_level(
                [c["limit_price"] for c in stops if c["limit_price"] is not None]
            )
            plan["take_profit_price"] = _single_level(
                [c["limit_price"] for c in take_profits]
            )
            return plan
        problems: list[str] = []
        if unclassified:
            problems.append(
                "unrecognised order type(s) "
                + ",".join(sorted({c["order_type"] or "?" for c in unclassified}))
            )
        for name, group, key in (
            ("stop_loss", stops, "stop_price"),
            ("take_profit", take_profits, "limit_price"),
        ):
            levels = [c[key] for c in group]
            if any(level is None for level in levels):
                problems.append(f"{name} level unreadable")
            distinct = _distinct_levels(levels)
            if len(distinct) > 1:
                problems.append(f"ambiguous {name} levels {sorted(distinct)}")
        if problems:
            raise ValueError(
                f"Refusing Alpaca partial exit for {symbol} "
                f"(signal_id={signal.id}): the working protection cannot be "
                "re-placed unambiguously ("
                + "; ".join(problems)
                + "). Nothing was cancelled and the exit was not submitted."
            )
        plan["stop_price"] = _single_level([c["stop_price"] for c in stops])
        plan["take_profit_price"] = _single_level(
            [c["limit_price"] for c in take_profits]
        )
        plan["stop_limit_price"] = _single_level(
            [c["limit_price"] for c in stops if c["limit_price"] is not None]
        )
        # The re-placed OCO/GTC legs reject fractional quantities, and entries
        # are whole shares: floor the exit so the remainder stays a whole-share
        # position the protection can cover. Refuse before any broker write
        # when flooring leaves less than one share to exit, or when the broker
        # position itself is fractional so no whole-share exit leaves a whole
        # remainder (#350 review).
        exit_qty = _floor_to_whole_shares(plan["exit_qty"])
        if exit_qty < 1.0:
            raise ValueError(
                f"Refusing Alpaca partial exit for {symbol} "
                f"(signal_id={signal.id}): the requested qty {qty:g} floors "
                "below one whole share, and the remainder could not be "
                "re-protected. Nothing was cancelled and the exit was not "
                "submitted."
            )
        remainder = plan["position_qty"] - exit_qty
        nearest = round(remainder)
        if not _is_flat(remainder) and (
            abs(remainder - nearest) > self.position_qty_tolerance(symbol)
            or nearest < 1.0
        ):
            raise ValueError(
                f"Refusing Alpaca partial exit for {symbol} "
                f"(signal_id={signal.id}): position {plan['position_qty']:g} "
                f"minus the whole-share exit {exit_qty:g} leaves a fractional "
                f"remainder {remainder:g} that Alpaca OCO/GTC orders cannot "
                "protect. Nothing was cancelled and the exit was not "
                "submitted."
            )
        plan["exit_qty"] = exit_qty
        plan["reprotect_qty"] = max(remainder, 0.0)
        return plan

    async def _entry_signal_for_position(
        self, signal: LiveSignal, symbol: str
    ) -> str | None:
        """The entry signal whose position this exit reduces, best effort.

        The re-protect OCO's ``client_order_id`` embeds it so a later broker-side
        close of the remainder can be booked against the parent entry's ledger
        (#277's ``record_live_broker_side_close_fill``) instead of becoming an
        unattributable fill. ``None`` when no filled entry signal is known -
        attribution is then simply absent, never guessed.

        For a position scaled in by several entries this picks the *latest*
        filled entry of the deployment: the deployment ledger is the same
        either way (fills are summed per deployment+symbol), but the signal id
        embedded in the client order id - and therefore the ``parent_signal_id``
        a broker-side close is booked against - is an arbitrary one of them.
        """
        deployment_id = str(getattr(signal, "deployment_id", "") or "").strip()
        if not deployment_id:
            return None
        try:
            found = await asyncio.to_thread(
                find_latest_filled_live_entry_signals, [deployment_id], [symbol]
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca exit re-protection: entry-signal lookup failed for %s: %r",
                symbol,
                exc,
            )
            return None
        entry = found.get(symbol)
        return str(entry.get("signal_id")) if entry else None

    async def _listed_working_orders(
        self, client: Any, symbols: set[str]
    ) -> list[Any]:
        """Both working-order listings as one snapshot, for ``symbols``.

        The ``status=open`` page sees top-level orders and OCO legs; the
        ``status=all`` page of filled parents sees a held bracket stop leg
        that no open listing returns (#174). Any order that is, or has a leg,
        ``done_for_day`` - a lone stop, or the ``oco`` an earlier exit placed -
        is taken from that page too: whether the open listing shows it is not
        documented (#632). An order listed twice is harmless to every caller.
        Callers that reconcile the position against the book share this one
        listing pair so the two views cannot come from different moments
        (#367 review).
        """
        orders = await self._list_open_orders(client, nested=True)
        history = await self._held_leg_history(client, symbols)
        orders.extend(self._parents_with_resting_legs(history))
        orders.extend(
            order
            for order in history
            if any(
                _order_status(item) == "done_for_day"
                for item in (order, *_order_legs(order))
            )
        )
        return orders

    @staticmethod
    def _iter_working_items(
        orders: list[Any], symbol: str
    ) -> Iterator[tuple[Any, Any]]:
        """``(parent, item)`` for every working order and leg on ``symbol``.

        Orders that are gone and items naming another symbol are excluded; a
        ``done_for_day`` one can still fill and stays (#632). A leg with no
        symbol of its own counts under its parent's. The parent is yielded
        alongside so callers can weigh its class and client order id.
        """
        for order in orders:
            for item in (order, *_order_legs(order)):
                item_symbol = _order_symbol(item) or _order_symbol(order)
                if item_symbol != symbol:
                    continue
                if _order_status(item) in _SWEEP_GONE_LEG_STATUSES:
                    continue
                yield order, item

    async def _working_ids_for_symbol(self, client: Any, symbol: str) -> set[str]:
        """Ids of every working order and leg on ``symbol`` (post-cancel re-read).

        Both listings are needed: the ``status=open`` page sees top-level orders
        and OCO legs, the ``status=all`` page of filled parents sees a held
        bracket stop leg that no open listing returns (#174).

        "Working" here is the sweeps' boundary, ``_SWEEP_GONE_LEG_STATUSES``:
        a settled ``canceled``/``filled``/``expired``/``rejected``/``replaced``
        sibling drops out, but a ``done_for_day`` item stays working, because it
        resumes with the next session. The result is intersected with the ids
        the exit plan cancelled. A planned leg whose cancel was refused or never
        settled and that still reads ``done_for_day`` must hold the exit, or it
        sells part of the position and leaves a full-size leg to resume over the
        remainder (#606 review). The orphan sweeps do not run after a routine
        strategy exit, so nothing else would catch that leg.

        The listing itself is account-wide (``_list_open_orders`` carries no
        symbol); the caller's intersection with the plan is what keeps another
        symbol's orders from holding this exit open.
        """
        orders = await self._listed_working_orders(client, {symbol})
        ids: set[str] = set()
        for order in orders:
            for item in (order, *_order_legs(order)):
                if _order_status(item) in _SWEEP_GONE_LEG_STATUSES:
                    continue
                order_id = _control_order_id(_order_attr(item, "id"))
                if order_id is not None:
                    ids.add(order_id)
        return ids

    def _load_exit_order_types(self) -> tuple[Any, Any, Any, Any, Any]:
        try:
            from alpaca.trading.enums import OrderSide, TimeInForce
            from alpaca.trading.requests import (
                LimitOrderRequest,
                StopLimitOrderRequest,
                StopOrderRequest,
            )
        except ImportError as exc:
            raise RuntimeError(
                "alpaca-py is required for AlpacaLiveAdapter. Install package 'alpaca-py'."
            ) from exc
        return (
            OrderSide,
            TimeInForce,
            LimitOrderRequest,
            StopOrderRequest,
            StopLimitOrderRequest,
        )

    def _exit_protection_request(
        self,
        plan: Mapping[str, Any],
        qty: float,
        *,
        signal_id: str | None,
        repeated: bool = False,
    ) -> Any | None:
        """The order re-protecting ``qty`` shares at the plan's recorded levels.

        SL+TP together go as ONE ``oco`` order: it is Alpaca's order class for
        an exit pair on an existing position, so the two legs share the quantity
        reservation exactly like the bracket they replace - two standalone
        orders would each reserve ``qty`` and be refused. A lone stop or take
        profit (the protection that existed had only that leg) goes as a plain
        order. ``GTC`` keeps the protection working past the session, never
        less protected than the bracket it replaces.
        """
        order_side, time_in_force, limit_request_cls, stop_request_cls, stop_limit_request_cls = (
            self._load_exit_order_types()
        )
        side = order_side.SELL if plan["side"] == "sell" else order_side.BUY
        stop_price = plan.get("stop_price")
        take_profit_price = plan.get("take_profit_price")
        # ``{entry_signal_id}-reprotect-{exit_signal_id}`` is the attribution
        # contract for broker-side closes of the remainder: whichever side
        # merges second (#350 vs #277) parses the entry id out of the
        # client_order_id and books the leg fill against that parent signal's
        # ledger instead of dropping it as unattributable. The exit id keeps
        # the key unique across repeated partial exits of one position.
        entry_signal_id = plan.get("entry_signal_id")
        if signal_id and entry_signal_id:
            client_order_id = f"{entry_signal_id}{_REPROTECT_CLIENT_ORDER_MARKER}-{signal_id}"
        elif signal_id:
            client_order_id = f"{signal_id}{_REPROTECT_CLIENT_ORDER_MARKER}"
        elif entry_signal_id:
            client_order_id = f"{entry_signal_id}{_REPROTECT_CLIENT_ORDER_MARKER}"
        else:
            client_order_id = None
        if repeated and client_order_id is not None:
            client_order_id = _with_attempt_suffix(client_order_id)
        if stop_price is not None and take_profit_price is not None:
            stop_loss_kwargs: dict[str, Any] = {"stop_price": stop_price}
            if plan.get("stop_limit_price") is not None:
                stop_loss_kwargs["limit_price"] = plan["stop_limit_price"]
            # For OCO the exit limit price lives on take_profit.limit_price;
            # the request-level limit_price is optional and left unset.
            return limit_request_cls(
                symbol=plan["symbol"],
                qty=qty,
                side=side,
                time_in_force=time_in_force.GTC,
                order_class=OrderClass.OCO,
                take_profit=TakeProfitRequest(limit_price=take_profit_price),
                stop_loss=StopLossRequest(**stop_loss_kwargs),
                client_order_id=client_order_id,
            )
        if stop_price is not None:
            stop_kwargs: dict[str, Any] = {
                "symbol": plan["symbol"],
                "qty": qty,
                "side": side,
                "time_in_force": time_in_force.GTC,
                "stop_price": stop_price,
                "client_order_id": client_order_id,
            }
            if plan.get("stop_limit_price") is not None:
                # A lone stop-limit leg goes back as a stop-limit, not a plain
                # stop: re-placing it as a stop would widen the trigger into a
                # market order the original protection never was.
                return stop_limit_request_cls(
                    **stop_kwargs, limit_price=plan["stop_limit_price"]
                )
            return stop_request_cls(**stop_kwargs)
        if take_profit_price is not None:
            return limit_request_cls(
                symbol=plan["symbol"],
                qty=qty,
                side=side,
                time_in_force=time_in_force.GTC,
                order_class=OrderClass.SIMPLE,
                limit_price=take_profit_price,
                client_order_id=client_order_id,
            )
        return None

    @staticmethod
    def _note_stop_failure(
        failures: list[StopPlacementFailure] | None,
        plan: Mapping[str, Any],
        qty: float,
        *,
        error: BaseException | None = None,
    ) -> None:
        """Record a stop that did not go back; no ``error`` means dead on arrival."""
        stop = refused_stop_from_levels(plan, qty)
        if failures is None or stop is None:
            return
        definite = error is None or _broker_refused_order(error)
        failures.append(
            StopPlacementFailure(
                stop=stop,
                definite=definite,
                says_through=error is not None
                and definite
                and refusal_says_through_market(error, str(plan.get("side") or "")),
            )
        )

    async def _place_exit_protection(
        self,
        client: Any,
        plan: Mapping[str, Any],
        *,
        qty: float,
        signal_id: str | None,
        reason: str,
        failures: list[StopPlacementFailure] | None = None,
        quiet: bool = False,
        repeated: bool = False,
    ) -> bool:
        """Place the recorded SL/TP for ``qty`` shares; ``True`` when complete.

        A missing stop is CRITICAL - live unprotected exposure, the same
        severity ``_restore_stop`` uses. A missing take profit alone is ERROR:
        the position keeps its stop, but the exit the strategy chose no longer
        has its target. Either way the persisted marker stays, so the next
        ``connect`` recovery retries what is still missing.

        A stop that did not go back is appended to ``failures`` (#770).
        ``quiet`` logs a failure at WARNING: a repeated try of a stop whose
        loss was already alerted must not page again.
        ``repeated`` marks a further order for the same exit: the first one has
        used up the plain client order id, and Alpaca refuses it again (#832).
        """
        critical = logger.warning if quiet else logger.critical
        if _is_flat(qty):
            return True
        request = self._exit_protection_request(
            plan, qty, signal_id=signal_id, repeated=repeated
        )
        if request is None:
            logger.error(
                "Alpaca exit re-protection for %s has no recorded levels "
                "(%s); the remainder's protection cannot be restored",
                plan["symbol"],
                reason,
                extra={"data": {"symbol": plan["symbol"], "qty": qty, "reason": reason}},
            )
            return False
        try:
            order = await self._submit_protective_order(client, request)
        except Exception as exc:  # except-kind: money-decision
            self._note_stop_failure(failures, plan, qty, error=exc)
            if plan.get("stop_price") is not None:
                critical(
                    "Alpaca exit re-protection failed for %s; the remaining "
                    "position is UNPROTECTED (%s)",
                    plan["symbol"],
                    reason,
                    extra={
                        "data": {
                            "symbol": plan["symbol"],
                            "qty": qty,
                            "stop_price": plan.get("stop_price"),
                            "take_profit_price": plan.get("take_profit_price"),
                            "error": repr(exc),
                        }
                    },
                )
            else:
                logger.exception(
                    "Alpaca exit re-protection failed for %s; the remaining "
                    "position keeps no take-profit leg (%s)",
                    plan["symbol"],
                    reason,
                    extra={
                        "data": {
                            "symbol": plan["symbol"],
                            "qty": qty,
                            "error": repr(exc),
                        }
                    },
                )
            return False
        # The broker can accept the HTTP call and still answer with a terminal
        # order (rejected/canceled on arrival): that is a failed placement,
        # not protection - verify the submitted order is actually working.
        status = _order_status(order)
        # ``done_for_day`` counts as placed (#763): the order rests until the
        # next session, and nothing may be sold or placed beside it.
        if status in {"rejected", "canceled", "expired", "replaced"}:
            self._note_stop_failure(failures, plan, qty)
            if plan.get("stop_price") is not None:
                critical(
                    "Alpaca exit re-protection for %s was %s on submission; "
                    "the remaining position is UNPROTECTED (%s)",
                    plan["symbol"],
                    status,
                    reason,
                    extra={
                        "data": {
                            "symbol": plan["symbol"],
                            "qty": qty,
                            "stop_price": plan.get("stop_price"),
                            "take_profit_price": plan.get("take_profit_price"),
                            "order_status": status,
                        }
                    },
                )
            else:
                logger.error(
                    "Alpaca exit re-protection for %s was %s on submission; "
                    "the remaining position keeps no take-profit leg (%s)",
                    plan["symbol"],
                    status,
                    reason,
                    extra={
                        "data": {
                            "symbol": plan["symbol"],
                            "qty": qty,
                            "order_status": status,
                        }
                    },
                )
            return False
        # #350 on #277: the re-placed protection's fills are broker-side closes
        # of the remainder - learn their order ids now so a leg fill reaching
        # the stream before the next connect is booked against the entry's
        # ledger instead of dropped as unattributable.
        await self._register_reprotect_attribution(
            client,
            plan,
            order,
            nested_lookup=(
                getattr(request, "take_profit", None) is not None
                and getattr(request, "stop_loss", None) is not None
            ),
        )
        logger.info(
            "Re-placed Alpaca exit protection",
            extra={
                "data": {
                    "symbol": plan["symbol"],
                    "side": plan["side"],
                    "qty": qty,
                    "stop_price": plan.get("stop_price"),
                    "take_profit_price": plan.get("take_profit_price"),
                    "reason": reason,
                }
            },
        )
        return True

    async def _restore_exit_protection(
        self,
        client: Any,
        plan: Mapping[str, Any],
        *,
        reason: str,
        signal_id: str,
        exit_may_work: bool = False,
    ) -> bool:
        """Put the recorded protection back on the *current* position.

        Used when the exit was refused after its protection was already
        cancelled: the position is still whole, so the stop and take profit are
        re-placed for whatever quantity the broker reports now. A stop that
        cannot go back is recorded for the retry and, when the market is
        already through it, closed at market (#770) - not while
        ``exit_may_work``, because the exit itself could still fill.
        """
        try:
            current_qty = await self._symbol_position_qty(str(plan["symbol"]))
        except Exception as exc:  # pragma: no cover - defensive  # except-kind: money-decision
            logger.critical(
                "Alpaca exit %s: could not re-read the position to restore its "
                "protection; the position may be unprotected",
                reason,
                extra={"data": {"symbol": plan.get("symbol"), "error": repr(exc)}},
            )
            await self._defer_exit_restore(signal_id, [])
            return False
        if current_qty is None:
            logger.warning(
                "Alpaca exit %s: the position is already flat; nothing to restore",
                reason,
                extra={"data": {"symbol": plan.get("symbol")}},
            )
            return True
        failures: list[StopPlacementFailure] = []
        if plan.get("protection"):
            placed = await self._restore_recorded_candidates(
                client,
                plan,
                position_qty=abs(current_qty),
                reason=reason,
                signal_id=signal_id,
                failures=failures,
            )
        else:
            placed = await self._place_exit_protection(
                client,
                plan,
                qty=abs(current_qty),
                signal_id=signal_id,
                reason=reason,
                failures=failures,
            )
        if failures:
            try:
                await self._after_refused_stops(
                    client, signal_id, failures, may_close=not exit_may_work
                )
            except Exception as exc:  # except-kind: money-decision
                # The refused exit is what the caller has to report; the
                # maintenance tick and the next connect retry the stop.
                self._refused_stops_pending = True
                logger.exception(
                    "Alpaca exit %s: handling the refused stop of %s failed; the "
                    "position is unprotected until the next maintenance pass",
                    reason,
                    plan.get("symbol"),
                    extra={"data": {"symbol": plan.get("symbol"), "error": repr(exc)}},
                )
        return placed

    async def _restore_recorded_candidates(
        self,
        client: Any,
        plan: Mapping[str, Any],
        *,
        position_qty: float,
        reason: str,
        signal_id: str | None,
        failures: list[StopPlacementFailure] | None = None,
    ) -> bool:
        """Re-place every recorded protection candidate on the current position.

        Used when the plan's scalar levels are ambiguous (pyramided entries
        working several stops or take-profits): each candidate goes back at
        its own level and tranche quantity. A stop and a take-profit covering
        the same shares must share ONE order's quantity reservation - two
        standalone orders would each reserve the full tranche and the second
        would be refused - so candidates are paired by quantity into ``oco``
        orders; an unpaired candidate goes back as a lone order while the
        position's reservation budget lasts. A stop that cannot be rebuilt is
        CRITICAL: the position would otherwise sit unprotected, and it is
        appended to ``failures`` with the shares it was to cover (#770).
        """
        symbol = str(plan["symbol"])
        side = str(plan["side"])
        budget = abs(position_qty)
        placed = True

        def _entry_qty(entry: Mapping[str, Any], partner: Mapping[str, Any] | None) -> float | None:
            for source in (entry, partner):
                if source is None:
                    continue
                qty = source.get("qty")
                if isinstance(qty, (int, float)) and math.isfinite(qty) and qty > 0:
                    return float(qty)
            return None

        entries = [
            dict(item)
            for item in (plan.get("protection") or [])
            if isinstance(item, Mapping)
        ]
        stops = [e for e in entries if e.get("kind") == "stop"]
        take_profits = [e for e in entries if e.get("kind") == "tp"]
        # Greedy quantity pairing: each stop claims the unused take-profit
        # closest to its own tranche size, so equal-size pyramided tranches
        # rebuild as the OCO pairs they were.
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        lone_tps: list[Mapping[str, Any]] = []
        for stop in stops:
            best_index = None
            best_diff = math.inf
            stop_qty = _entry_qty(stop, None)
            for index, tp in enumerate(take_profits):
                if tp.get("_paired"):
                    continue
                tp_qty = _entry_qty(tp, None)
                if stop_qty is None or tp_qty is None:
                    diff = 0.0
                else:
                    diff = abs(stop_qty - tp_qty)
                if diff < best_diff:
                    best_diff = diff
                    best_index = index
            if best_index is None:
                continue
            tp = take_profits[best_index]
            tp["_paired"] = True
            pairs.append((stop, tp))
        lone_tps = [tp for tp in take_profits if not tp.get("_paired")]

        async def _submit_one(
            sub_plan: dict[str, Any], qty: float, *, index: int, has_stop: bool
        ) -> bool:
            nonlocal budget
            # Each restored order needs its own client order id: the
            # ``-reprotect`` suffix still leads with the entry UUID, so
            # attribution survives the index.
            tag = f"{signal_id}-{index}" if signal_id else f"restore-{index}"
            request = self._exit_protection_request(
                sub_plan, qty, signal_id=tag
            )
            if request is None:
                (logger.critical if has_stop else logger.error)(
                    "Alpaca exit %s: recorded protection for %s cannot be "
                    "rebuilt (no usable level); the position may be unprotected",
                    reason,
                    symbol,
                    extra={
                        "data": {
                            "symbol": symbol,
                            "qty": qty,
                            "plan": dict(sub_plan),
                        }
                    },
                )
                return False
            try:
                order = await asyncio.to_thread(client.submit_order, order_data=request)
            except Exception as exc:  # except-kind: money-decision
                self._note_stop_failure(failures, sub_plan, qty, error=exc)
                (logger.critical if has_stop else logger.error)(
                    "Alpaca exit %s: restoring recorded protection for %s "
                    "failed (%r); the position may be unprotected",
                    reason,
                    symbol,
                    exc,
                    extra={
                        "data": {
                            "symbol": symbol,
                            "qty": qty,
                            "stop_price": sub_plan.get("stop_price"),
                            "take_profit_price": sub_plan.get("take_profit_price"),
                        }
                    },
                )
                return False
            # Accepted and dead on arrival is a refusal too, as in
            # ``_place_exit_protection``.
            status = _order_status(order)
            if status in {"rejected", "canceled", "expired", "replaced"}:
                self._note_stop_failure(failures, sub_plan, qty)
                (logger.critical if has_stop else logger.error)(
                    "Alpaca exit %s: restored protection for %s was %s on "
                    "submission; the position may be unprotected",
                    reason,
                    symbol,
                    status,
                    extra={
                        "data": {
                            "symbol": symbol,
                            "qty": qty,
                            "stop_price": sub_plan.get("stop_price"),
                            "take_profit_price": sub_plan.get("take_profit_price"),
                            "order_status": status,
                        }
                    },
                )
                return False
            await self._register_reprotect_attribution(
                client,
                sub_plan,
                order,
                nested_lookup=(
                    getattr(request, "take_profit", None) is not None
                    and getattr(request, "stop_loss", None) is not None
                ),
            )
            budget = max(budget - qty, 0.0)
            return True

        index = 0
        for stop, tp in pairs:
            stop_qty = _entry_qty(stop, tp)
            tp_qty = _entry_qty(tp, stop)
            qtys = [q for q in (stop_qty, tp_qty) if q is not None]
            # The tranche's recorded size is capped by what the position's
            # reservation budget still holds: the position may have shrunk
            # since the candidates were recorded.
            qty = min(min(qtys) if qtys else budget, budget)
            if qty <= 0:
                logger.critical(
                    "ALERT: Alpaca exit %s: recorded protection tranche for %s "
                    "has no reservation budget left; it is NOT restored",
                    reason,
                    symbol,
                    extra={"data": {"symbol": symbol, "budget": budget}},
                )
                placed = False
                continue
            sub_plan = {
                "symbol": symbol,
                "side": side,
                "stop_price": stop.get("stop_price"),
                "stop_limit_price": (
                    stop.get("limit_price")
                    if "stop" in str(stop.get("order_type") or "")
                    else None
                ),
                "take_profit_price": tp.get("limit_price"),
                "entry_signal_id": plan.get("entry_signal_id"),
            }
            index += 1
            if not await _submit_one(sub_plan, qty, index=index, has_stop=True):
                placed = False
        lone_stops = [
            e
            for e in entries
            if e.get("kind") == "stop"
            and all(e is not s for s, _tp in pairs)
        ]
        for entry, has_stop in [(e, True) for e in lone_stops] + [
            (e, False) for e in lone_tps
        ]:
            entry_qty = _entry_qty(entry, None)
            qty = min(entry_qty if entry_qty is not None else budget, budget)
            if qty <= 0:
                (logger.critical if has_stop else logger.error)(
                    "ALERT: Alpaca exit %s: recorded %s protection for %s "
                    "has no reservation budget left; it is NOT restored",
                    reason,
                    "stop" if has_stop else "take-profit",
                    symbol,
                    extra={"data": {"symbol": symbol, "budget": budget}},
                )
                placed = False
                continue
            if entry.get("kind") == "stop":
                sub_plan = {
                    "symbol": symbol,
                    "side": side,
                    "stop_price": entry.get("stop_price"),
                    "stop_limit_price": entry.get("limit_price"),
                    "take_profit_price": None,
                    "entry_signal_id": plan.get("entry_signal_id"),
                }
            else:
                sub_plan = {
                    "symbol": symbol,
                    "side": side,
                    "stop_price": None,
                    "stop_limit_price": None,
                    "take_profit_price": entry.get("limit_price"),
                    "entry_signal_id": plan.get("entry_signal_id"),
                }
            index += 1
            if not await _submit_one(sub_plan, qty, index=index, has_stop=has_stop):
                placed = False
        for entry in entries:
            if entry.get("kind") not in {"stop", "tp"}:
                logger.error(
                    "Alpaca exit %s: recorded protection candidate for %s has "
                    "unrecognised kind %r; it cannot be rebuilt",
                    reason,
                    symbol,
                    entry.get("kind"),
                    extra={"data": {"symbol": symbol, "entry": dict(entry)}},
                )
                placed = False
        return placed

    async def _submit_exit_releasing_protection(
        self,
        client: Any,
        request: Any,
        plan: dict[str, Any],
        *,
        signal_id: str,
    ) -> Any:
        """Cancel the protection, submit the exit, re-protect the remainder.

        Runs under ``_order_book_lock`` so a flatten or orphan sweep cannot
        interleave with the release. The account order-placement lock is NOT
        taken here: it is not re-entrant, so every caller must already hold
        it (the daemon's submit section, kill-switch and STOPPED flattens)
        before calling ``submit_order``. Every failure before the exit submit
        restores the protection for the current position and re-raises (the
        exit is then refused, never half-done); a failure to re-place after a
        successful submit alerts CRITICAL and leaves the persisted marker for
        the maintenance tick (#770) and the next ``connect``.

        The in-lock position re-read and ``submit_order`` are still two
        separate broker calls: a fill landing between them (a working entry
        filling, a leg racing a cancel) is the residual #362 race and cannot
        be serialized away without broker-side atomicity. It is bounded on
        purpose - refusals happen before any broker write, the persisted
        marker replays on the next connect or terminal stream update, and
        ``_maybe_clear_exit_marker_on_full_fill`` re-verifies the position
        against the working book before spending that marker.
        """
        symbol = plan["symbol"]
        async with self._order_book_lock():
            # The plan was computed before the signal row was persisted, outside
            # this lock: trailing may have replaced the stop, or a leg changed,
            # since. Re-collect inside the lock and refuse BEFORE the first
            # cancel when the book no longer matches the plan - cancelling an
            # order the plan does not describe could leave the position with
            # less protection than the restore path knows how to rebuild.
            fresh_candidates = await self._exit_protection_candidates(
                client, symbol, plan["side"]
            )
            fresh_signature = _exit_protection_signature(fresh_candidates)
            planned_signature = (
                list(plan["order_ids"]),
                plan.get("stop_price"),
                plan.get("stop_limit_price"),
                plan.get("take_profit_price"),
            )
            if fresh_signature != planned_signature:
                raise RuntimeError(
                    f"Alpaca exit for {symbol}: the working protection changed "
                    "while the exit was being prepared "
                    f"(planned {planned_signature}, now {fresh_signature}); "
                    "refusing the exit order before any cancel."
                )
            try:
                cancel_errors: list[str] = []
                for order_id in plan["order_ids"]:
                    try:
                        await self._cancel_one(client, order_id)
                    except Exception as exc:  # except-kind: money-decision
                        # A parent cancel can cascade onto legs already gone;
                        # the re-read below - not this error - decides whether
                        # anything still reserves the quantity.
                        cancel_errors.append(f"{order_id}:{exc}")
                # Alpaca acknowledges a cancel asynchronously: the order sits
                # in pending_cancel (still "working") for a moment, so one
                # immediate re-read refuses a cancel that is about to land.
                # Re-read with a short bounded wait before giving up.
                still_working = sorted(
                    set(plan["order_ids"])
                    & await self._working_ids_for_symbol(client, symbol)
                )
                for _ in range(_CANCEL_CONFIRM_ATTEMPTS):
                    if not still_working:
                        break
                    await asyncio.sleep(_CANCEL_CONFIRM_INTERVAL_SECONDS)
                    still_working = sorted(
                        set(plan["order_ids"])
                        & await self._working_ids_for_symbol(client, symbol)
                    )
                if still_working:
                    # The orders still reserve the shares: restoring
                    # protection now would double-reserve them. Keep the
                    # persisted marker, alert for operator action, and let
                    # the exit be refused - the book is re-read until the
                    # orders reach a terminal state or a human intervenes.
                    logger.critical(
                        "ALERT: Alpaca exit for %s refused - protection "
                        "orders %s are still working after the bounded "
                        "cancel wait and still reserve the quantity; "
                        "protection was NOT restored (it would "
                        "double-reserve). The exit_reprotection marker "
                        "stays pending - cancel the orders manually or let "
                        "them settle, then reconcile (cancel errors: %s)",
                        symbol,
                        still_working,
                        cancel_errors or "none",
                        extra={
                            "data": {
                                "symbol": symbol,
                                "signal_id": signal_id,
                                "still_working": still_working,
                            }
                        },
                    )
                    await self._defer_exit_restore(signal_id, still_working)
                    raise _ExitProtectionCancelPendingError(
                        f"Alpaca exit for {symbol}: protection orders still "
                        f"working after cancel: {still_working} "
                        f"(cancel errors: {cancel_errors or 'none'})"
                    )
                current_qty = await self._symbol_position_qty(symbol)
                same_side = current_qty is not None and (
                    (current_qty > 0) == (plan["side"] == "sell")
                )
                if (
                    current_qty is None
                    or not same_side
                    or abs(abs(current_qty) - plan["position_qty"])
                    > self.position_qty_tolerance(symbol)
                ):
                    raise RuntimeError(
                        f"Alpaca exit for {symbol}: the position changed while "
                        "its protection was being released "
                        f"(was {plan['position_qty']:g}, now "
                        f"{current_qty!r}); refusing the exit order."
                    )
            except _ExitProtectionCancelPendingError:
                # Still-working orders already reserve the shares; a restore
                # here would double-reserve them. Marker stays, CRITICAL was
                # logged above.
                raise
            except Exception as exc:  # except-kind: money-decision
                await self._restore_exit_protection(
                    client, plan, reason=f"release failed: {exc}", signal_id=signal_id
                )
                raise
            try:
                order = await asyncio.to_thread(
                    client.submit_order, order_data=request
                )
            except Exception as exc:  # except-kind: money-decision
                # An HTTP rejection proves the broker never took the order; a
                # timeout or connection error does not - the exit may be
                # working. The restore protects whatever position remains
                # either way, but the log must not claim a clean refusal when
                # the outcome is unknown.
                reason = f"exit submit failed: {exc}"
                if not _is_definite_broker_rejection(exc):
                    reason = (
                        "exit submit outcome UNKNOWN - the broker may have "
                        f"accepted the order ({exc})"
                    )
                    logger.warning(
                        "Alpaca exit submit outcome is unknown for %s "
                        "(signal_id=%s); restoring protection for the current "
                        "position and surfacing the ambiguity",
                        symbol,
                        signal_id,
                        extra={"data": {"symbol": symbol, "error": repr(exc)}},
                    )
                await self._restore_exit_protection(
                    client,
                    plan,
                    reason=reason,
                    signal_id=signal_id,
                    exit_may_work=not _broker_refused_order(exc),
                )
                raise
            status = _order_status(order)
            if status in {"rejected", "canceled", "expired", "done_for_day", "replaced"}:
                await self._restore_exit_protection(
                    client,
                    plan,
                    reason=f"exit order {status} on submission",
                    signal_id=signal_id,
                    exit_may_work=status == "done_for_day",
                )
                raise RuntimeError(
                    f"Alpaca exit order for {symbol} was {status} on submission "
                    f"(signal_id={signal_id})."
                )
            failures: list[StopPlacementFailure] = []
            placed = await self._place_exit_protection(
                client,
                plan,
                qty=plan["reprotect_qty"],
                signal_id=signal_id,
                reason="partial exit",
                failures=failures,
            )
            if failures:
                # The exit was just accepted and may still be filling: only
                # record the stop, the maintenance tick settles it (#770). The
                # exit order stands either way, so nothing here may raise.
                try:
                    await self._after_refused_stops(
                        client, signal_id, failures, may_close=False
                    )
                except Exception as exc:  # except-kind: money-decision
                    logger.exception(
                        "Alpaca partial exit: the refused stop of %s could not be "
                        "recorded; the remainder is unprotected until the next "
                        "connect",
                        symbol,
                        extra={"data": {"symbol": symbol, "error": repr(exc)}},
                    )
            # The marker is deliberately NOT cleared here just because the
            # re-place succeeded: it doubles as the under-fill watchdog. But
            # when the exit order is already proven terminal AND filled for
            # the full requested quantity there is nothing left to watch -
            # clear it now instead of leaving it for the next connect or
            # stream update (#350 review). Otherwise it stays: if the exit
            # later expires or fills short, the replayed marker is the only
            # record that the uncovered shares need protection, and
            # ``_recover_exit_reprotection`` clears it once the exit order is
            # terminal and coverage is verified. A FAILED re-place keeps the
            # marker too - the remainder is unprotected and only the replay
            # can restore it.
            if placed:
                await self._maybe_clear_exit_marker_on_full_fill(
                    client, order, plan, signal_id=signal_id
                )
            return order

    async def _exit_marker_clear_is_safe(
        self, client: Any, plan: Mapping[str, Any]
    ) -> bool:
        """Whether the ``exit_reprotection`` marker may be spent right now (#362).

        A terminal+full exit order proves the exit finished, but the position
        and the book it was planned against are stale the moment they were
        read: a fill landing between the exit's fill and the marker clear -
        a working entry adding shares, another exit still working - can
        leave a position the spent marker was the only record for. The
        marker is cleared only when every working order on the symbol is
        reducing-side protection the plan accounts for AND the broker
        position - re-read after the book listings - still matches the
        planned remainder with that protection actually covering it.
        Anything unreadable or unexpected keeps the marker: the connect
        replay and the stream watchdog re-verify later, which is the safe
        direction.
        """
        symbol = str(plan.get("symbol") or "")
        side = str(plan.get("side") or "")
        if side not in {"buy", "sell"}:
            return False
        expected = plan.get("reprotect_qty")
        expected_qty = (
            float(expected)
            if isinstance(expected, (int, float))
            and math.isfinite(float(expected))
            else None
        )
        if expected_qty is None or expected_qty < 0:
            return False
        tolerance = self.position_qty_tolerance(symbol)
        # The book is reconciled FIRST and the position re-read LAST (#367
        # review): reading the position before the listings left a window in
        # which a working entry could fill, leave the book, and still match
        # the stale plan. With the listings ahead of the position read, a
        # fill landing anywhere in the check is reflected in ``current``;
        # only a fill after that last read remains, which no client-side
        # ordering can close without broker-side atomicity.
        orders = await self._listed_working_orders(client, {symbol})
        candidates = self._exit_protection_candidates_from_orders(
            orders, symbol=symbol, side=side
        )
        protected_ids = {
            str(order_id)
            for candidate in candidates
            for order_id in (candidate.get("cancel_ids") or ())
            if str(order_id or "")
        }
        for _parent, item in self._iter_working_items(orders, symbol):
            item_id = _control_order_id(_order_attr(item, "id"))
            if item_id is None or item_id not in protected_ids:
                return False
        current = await self._symbol_position_qty(symbol)
        if _is_flat(expected_qty):
            # A full exit leaves nothing: any position still open - or one
            # that reopened since - means the marker is not spent yet. And a
            # flat plan accounts for NO protection, so any working order on
            # the symbol at all keeps the marker: a reducing-side order left
            # working on the flat book can still fire and open the opposite
            # position with its only record already spent (#367 review).
            if current is not None:
                return False
            if next(self._iter_working_items(orders, symbol), None) is not None:
                return False
        else:
            if current is None:
                return False
            if (current > 0) != (side == "sell"):
                return False
            if abs(abs(current) - expected_qty) > tolerance:
                return False
            # The remainder must actually be protected before the marker is
            # spent (#367 review): ``_place_exit_protection`` returns True on
            # submit without re-reading the book, so an OCO the broker
            # accepted and then dropped would leave the remainder naked with
            # its only record already spent. Candidates cover the remainder
            # when the largest reservation reaches it - OCO parents and
            # their legs reserve the same shares, so quantities are never
            # summed; a split protection under-covers and keeps the marker,
            # which the next replay re-verifies. This deliberately uses the
            # stricter single-candidate max rather than
            # ``_covered_exit_protection_qty``'s per-unit sum: for spending a
            # marker, under-counting coverage only ever keeps a marker that
            # recovery then resolves.
            covered = max(
                (
                    qty
                    for candidate in candidates
                    if isinstance((qty := candidate.get("qty")), (int, float))
                    and math.isfinite(float(qty))
                ),
                default=0.0,
            )
            if covered + tolerance < expected_qty:
                return False
        return True

    async def _maybe_clear_exit_marker_on_full_fill(
        self,
        client: Any,
        order: Any,
        plan: Mapping[str, Any],
        *,
        signal_id: str,
        sleep: Any = asyncio.sleep,
    ) -> None:
        """Spend the ``exit_reprotection`` marker when nothing is left to watch.

        Only a *proven* outcome clears: the exit order re-read by id must be
        terminal and its ``filled_qty`` must cover the requested exit
        quantity. The re-read is a short bounded retry - a market exit is
        usually still ``new`` on the first read right after the re-place, so
        a single read would strand the marker until the next connect. The
        retry loop lives in ``_reread_exit_order_until_terminal``: up to
        ``_EXIT_MARKER_REREAD_ATTEMPTS`` reads
        ``_EXIT_MARKER_REREAD_INTERVAL_SECONDS`` apart, only while the
        status is non-terminal; a terminal status or a failed read ends it.
        The caller holds the account order lock AND ``_order_book_lock``
        (inside ``_submit_exit_releasing_protection``), so the ~1 s of
        sleeps also blocks flatten sweeps and trailing replaces on this
        adapter. The clear check adds broker reads under the same locks - a
        ``status=open`` listing, a ``status=all`` filled-parents listing
        (bounded pages per ``_list_filled_parents_with_held_legs``) and a
        position read, all scoped to the one symbol - so the budget is the
        ~1.5 s of sleeps plus a handful of per-symbol round-trips, not the
        sleeps alone. A still-working order, a short fill, an unknown status
        or a failed re-read all keep the marker - the connect replay is the
        backstop; the stream only alerts (#350 review).
        """
        order_id = _control_order_id(_order_attr(order, "id"))
        get_order = getattr(client, "get_order_by_id", None)
        if order_id is None or not callable(get_order):
            return
        fresh, terminal = await _reread_exit_order_until_terminal(
            get_order, order_id, sleep=sleep
        )
        if not terminal or fresh is None:
            return
        exit_qty = plan.get("exit_qty")
        if (
            not isinstance(exit_qty, (int, float))
            or not math.isfinite(float(exit_qty))
        ):
            return
        try:
            filled_qty = parse_money(_order_attr(fresh, "filled_qty", None))
        except MoneyParseError as exc:
            # Neither a full nor a short fill is proven: the marker stays for the connect
            # replay, and the log says the quantity was unreadable rather than letting it
            # pass as an under-fill of 0.0 (#721).
            logger.warning(
                "Alpaca exit marker for %s stays pending: the exit order's "
                "filled_qty is unreadable: %r",
                plan.get("symbol"),
                exc,
            )
            return
        if filled_qty + self.position_qty_tolerance(str(plan.get("symbol") or "")) < float(
            exit_qty
        ):
            return
        # #362: terminal+full is proven, but a fill can still land between
        # the exit's fill and this clear. Spend the marker only when the
        # position still matches the planned remainder and no working order
        # outside the just-placed protection can move it; anything else
        # keeps the marker for the connect replay / stream watchdog.
        try:
            settled = await self._exit_marker_clear_is_safe(client, plan)
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca exit marker clear check failed for %s; the marker "
                "stays pending: %r",
                plan.get("symbol"),
                exc,
            )
            return
        if not settled:
            logger.info(
                "Alpaca exit marker for %s stays pending: the position or "
                "the working book changed since the exit filled",
                plan.get("symbol"),
            )
            return
        await _clear_exit_reprotection_marker(
            signal_id,
            str(plan.get("symbol") or "?"),
            "exit order terminal and fully filled",
        )

    async def _working_item_is_markers_own(
        self,
        parent: Any,
        item: Any,
        *,
        row: Mapping[str, Any],
        marker: Mapping[str, Any],
    ) -> bool:
        """Whether a working ``(parent, item)`` pair belongs to this marker.

        Marker-owned means: the exit order behind the marker (``broker_order_id``)
        or one of its legs, an order id the marker recorded as protection, or
        an order attributed to the marker's ``entry_signal_id`` - directly by
        client order id, through the verified ``-reprotect`` attribution, or
        through the learned bracket-leg map. Anything else is another signal's
        order and must not keep this marker pending (#367 review).
        """
        item_id = _control_order_id(_order_attr(item, "id"))
        parent_id = _control_order_id(_order_attr(parent, "id"))
        exit_id = str(row.get("broker_order_id") or "").strip()
        if exit_id and exit_id in {item_id, parent_id}:
            return True
        recorded_ids: set[str] = set()
        for recorded in marker.get("protection") or []:
            if not isinstance(recorded, Mapping):
                continue
            recorded_ids.add(str(recorded.get("order_id") or ""))
            recorded_ids.update(
                str(order_id) for order_id in (recorded.get("cancel_ids") or ())
            )
        recorded_ids.discard("")
        if item_id in recorded_ids or parent_id in recorded_ids:
            return True
        entry_id = str(marker.get("entry_signal_id") or "").strip()
        if not entry_id:
            return False
        for order_obj in (item, parent):
            client_order_id = str(
                _order_attr(order_obj, "client_order_id") or ""
            ).strip()
            if client_order_id == entry_id:
                return True
            candidate = _reprotect_entry_candidate(client_order_id)
            if (
                candidate is not None
                and await self._verified_reprotect_entry(candidate) == entry_id
            ):
                return True
        return any(
            self._bracket_leg_order_id_to_signal_id.get(order_key) == entry_id
            for order_key in (item_id, parent_id)
            if order_key is not None
        )

    async def _recover_exit_reprotection(
        self, row: Mapping[str, Any], *, quiet: bool = False
    ) -> str:
        """Replay one persisted ``exit_reprotection`` marker, if still needed.

        Returns a verdict for the caller's superseded-marker cleanup:
        ``"resolved"`` - the marker is gone and the outcome was verified
        (flat position, verified coverage, or protection re-placed);
        ``"pending"`` - the marker stays for a later replay/alert;
        ``"unverified"`` - the marker was cleared WITHOUT a coverage check
        (unusable record, side mismatch, unplaceable levels), so older
        markers for the symbol must NOT be spent on its say-so.

        A marker that names refused stops is settled first (#770): the stop
        goes back, or the shares are closed at market. ``quiet`` is for the
        maintenance tick, which repeats a try that was already alerted.
        """
        signal_id = str(row.get("signal_id") or "")
        symbol = str(row.get("symbol") or "").strip().upper()
        marker = row.get("marker") or {}
        side = str(marker.get("side") or "")
        if not symbol or side not in {"buy", "sell"}:
            logger.error(
                "Alpaca exit re-protection marker is unusable; clearing it - "
                "it can never be replayed",
                extra={"data": {"signal_id": signal_id, "symbol": symbol}},
            )
            await _clear_exit_reprotection_marker(
                signal_id, symbol or "?", "unusable marker"
            )
            return "unverified"
        client = self._trading_client
        if client is not None:
            if await self._deferred_restore_is_settling(client, row):
                return "pending"
            settled = await self._settle_refused_stops(client, row, quiet=quiet)
            if settled is not None:
                return settled
        # The book is listed BEFORE the position is read (#367 review): a
        # fill landing between a position-first read and the listing would
        # leave the book quiet and the position stale-flat, spending the
        # marker over a position that just reopened. Reading the position
        # last reflects every fill up to that moment; only a fill after it
        # remains, which no client-side ordering can close.
        orders: list[Any] = []
        if client is not None:
            orders = await self._listed_working_orders(client, {symbol})
        position_qty = await self._symbol_position_qty(symbol)
        if position_qty is None:
            # Flat: the exit completed and nothing is left to protect - but
            # the position read and the marker clear are not atomic (#362):
            # a fill landing in between can reopen the position with its
            # marker already spent. Only orders that belong to THIS marker
            # keep it pending (#367 review): its exit order and legs, the
            # protection it recorded, and orders attributed to its entry
            # signal (including re-placed ``-reprotect`` protection). An
            # unrelated order working on the symbol - a new signal's entry -
            # must not keep a stale marker alive: when it fills, the new
            # position belongs to its own signal, and this marker replaying
            # later could otherwise re-place the OLD stop/TP on it. With a
            # flat book of marker-owned orders every one counts, protection
            # included - a reduce-side order that fires on a flat book opens
            # the opposite position.
            if client is None:
                raise RuntimeError("Alpaca trading client is unavailable")
            moving = [
                (parent, item)
                for parent, item in self._iter_working_items(orders, symbol)
                if await self._working_item_is_markers_own(
                    parent, item, row=row, marker=marker
                )
            ]
            if moving:
                logger.info(
                    "Alpaca exit re-protection marker for %s reads flat but "
                    "%d of its own order(s) still work; keeping the "
                    "marker - a fill landing before the clear could reopen "
                    "the position",
                    symbol,
                    len(moving),
                    extra={
                        "data": {
                            "signal_id": signal_id,
                            "symbol": symbol,
                            "working_orders": len(moving),
                        }
                    },
                )
                return "pending"
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "position flat"
            )
            return "resolved"
        reducing_side = "sell" if position_qty > 0 else "buy"
        if reducing_side != side:
            logger.error(
                "ALERT: Alpaca exit re-protection marker for %s names side %s "
                "but the open position is on the other side; the marker is "
                "stale and cleared - reconcile manually if a remainder exists",
                symbol,
                side,
                extra={"data": {"signal_id": signal_id, "symbol": symbol}},
            )
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "side mismatch"
            )
            return "unverified"
        if client is None:
            raise RuntimeError("Alpaca trading client is unavailable")
        exit_terminal = await self._reprotect_exit_terminal(row, client)
        if exit_terminal is False:
            # The exit order is still working (a resting DAY order, say): the
            # remainder's re-placement is correct for now. The marker stays so
            # a later connect re-checks once the order reaches a terminal
            # state - an exit that expires or is only partially filled would
            # otherwise leave the uncovered shares naked forever (#350 review).
            return "pending"
        candidates = await self._exit_protection_candidates(client, symbol, side)
        if any(candidate.get("qty") is None for candidate in candidates):
            # An unreadable quantity can be neither counted as covered nor
            # safely excluded from the top-up: treating it as 0 inflates
            # ``uncovered`` and over-protects shares already covered. Fail
            # closed - alert and keep the marker pending (#350 review).
            logger.error(
                "ALERT: Alpaca exit re-protection for %s found working "
                "protection whose quantity is unreadable; coverage can be "
                "neither verified nor safely topped up - the marker stays "
                "pending. Reconcile manually",
                symbol,
                extra={
                    "data": {
                        "signal_id": signal_id,
                        "symbol": symbol,
                        "marker": dict(marker),
                    }
                },
            )
            return "pending"
        kinds = {_exit_protection_kind(c) for c in candidates}
        uncovered = abs(position_qty) - _covered_exit_protection_qty(candidates)
        if candidates and uncovered > self.position_qty_tolerance(symbol):
            return await self._top_up_exit_protection(
                client,
                row,
                marker,
                symbol=symbol,
                side=side,
                uncovered=uncovered,
                exit_terminal=exit_terminal,
                signal_id=signal_id,
            )
        recorded = [
            dict(item)
            for item in (marker.get("protection") or [])
            if isinstance(item, Mapping)
        ]
        if recorded:
            # The marker kept every candidate verbatim (ambiguous levels):
            # recovery works at kind granularity like the scalar path - a
            # working kind counts however its price moved (trailing), and a
            # partially present book is alerted, never guessed at.
            needed = {
                str(item.get("kind"))
                for item in recorded
                if item.get("kind") in {"stop", "tp"}
            }
            if not needed:
                logger.error(
                    "ALERT: Alpaca exit re-protection marker for %s recorded "
                    "protection candidates with no recognisable kind; the "
                    "position's protection cannot be verified or rebuilt - "
                    "reconcile manually. The marker is cleared",
                    symbol,
                    extra={
                        "data": {
                            "signal_id": signal_id,
                            "symbol": symbol,
                            "marker": dict(marker),
                        }
                    },
                )
                await _clear_exit_reprotection_marker(
                    signal_id, symbol, "unrecognised recorded protection"
                )
                return "unverified"
            missing = needed - kinds
            if not missing:
                await _clear_exit_reprotection_marker(
                    signal_id, symbol, "protection already present"
                )
                return "resolved"
            if needed & kinds:
                logger.error(
                    "ALERT: Alpaca exit re-protection for %s is incomplete at "
                    "restart (missing %s while sibling protection works); "
                    "the remainder is partially protected - reconcile manually",
                    symbol,
                    ",".join(sorted(missing)),
                    extra={
                        "data": {
                            "signal_id": signal_id,
                            "symbol": symbol,
                            "marker": dict(marker),
                        }
                    },
                )
                return "pending"
            plan = {
                "symbol": symbol,
                "side": side,
                "entry_signal_id": marker.get("entry_signal_id"),
                "protection": recorded,
            }
            failures: list[StopPlacementFailure] = []
            placed = await self._restore_recorded_candidates(
                client,
                plan,
                position_qty=abs(position_qty),
                reason="restart recovery",
                signal_id=signal_id,
                failures=failures,
            )
            if placed:
                await _clear_exit_reprotection_marker(
                    signal_id, symbol, "recovery re-placed protection"
                )
                return "resolved"
            return await self._after_refused_stops(
                client, signal_id, failures, may_close=True
            )
        missing_stop = (
            marker.get("stop_price") is not None and "stop" not in kinds
        )
        missing_tp = (
            marker.get("take_profit_price") is not None and "tp" not in kinds
        )
        if not missing_stop and not missing_tp:
            if not kinds and (
                marker.get("stop_price") is None
                and marker.get("take_profit_price") is None
            ):
                # The marker never recorded levels (an ambiguous full exit)
                # and nothing protects the position now: there is nothing
                # this recovery can place, so alert and leave it for review.
                logger.error(
                    "ALERT: Alpaca exit re-protection marker for %s recorded "
                    "no levels and the position has no working protection; "
                    "reconcile manually. The marker is cleared - it can never "
                    "place anything and would otherwise pile up ahead of "
                    "recoverable markers",
                    symbol,
                    extra={
                        "data": {
                            "signal_id": signal_id,
                            "symbol": symbol,
                            "marker": dict(marker),
                        }
                    },
                )
                await _clear_exit_reprotection_marker(
                    signal_id, symbol, "no recorded levels"
                )
                return "unverified"
            # Whatever protection exists satisfies the marker: a stop at a
            # different price (trailing moved it) still counts - recovery
            # never moves a live stop back to a recorded level.
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "protection already present"
            )
            return "resolved"
        if (missing_stop or missing_tp) and ("stop" in kinds or "tp" in kinds):
            # Exactly one leg is missing while its sibling works: adding it as
            # a standalone order would double-reserve the quantity, and
            # replacing the sibling to rebuild an OCO would open a protection
            # gap. Alert instead of guessing; the operator decides.
            logger.error(
                "ALERT: Alpaca exit re-protection for %s is incomplete at "
                "restart (missing %s while the sibling leg works); the "
                "remainder is partially protected - reconcile manually",
                symbol,
                "stop" if missing_stop else "take-profit",
                extra={
                    "data": {
                        "signal_id": signal_id,
                        "symbol": symbol,
                        "marker": dict(marker),
                    }
                },
            )
            return "pending"
        plan = {
            "symbol": symbol,
            "side": side,
            "stop_price": marker.get("stop_price"),
            "stop_limit_price": marker.get("stop_limit_price"),
            "take_profit_price": marker.get("take_profit_price"),
            "entry_signal_id": marker.get("entry_signal_id"),
        }
        scalar_failures: list[StopPlacementFailure] = []
        placed = await self._place_exit_protection(
            client,
            plan,
            qty=abs(position_qty),
            signal_id=signal_id,
            reason="restart recovery",
            failures=scalar_failures,
        )
        if placed:
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "recovery re-placed protection"
            )
            return "resolved"
        return await self._after_refused_stops(
            client, signal_id, scalar_failures, may_close=True
        )

    # ── Recorded stops that could not go back (#770) ──────────────────────────
    #
    # The exit re-protection marker carries what is still owed, so the state
    # survives a restart: ``refused_stops`` (levels and shares), and once a
    # close is decided ``market_close`` with its client order id - written
    # BEFORE the submit. Every pass first resolves that order by id; a second
    # one is only ever sent when the broker has none under the recorded id
    # (and then under the SAME id, which Alpaca accepts once) or reports it
    # dead. All of it runs under the account order lock and the book lock.

    async def _refused_stop_alert(
        self,
        row: Mapping[str, Any],
        reason: str,
        message: str,
        *,
        level: int = logging.CRITICAL,
        **detail: Any,
    ) -> None:
        """One alert per marker and reason for the life of the process."""
        key = f"{row.get('signal_id')}:{reason}"
        if key in self._refused_stop_alerted:
            return
        if len(self._refused_stop_alerted) > 500:
            self._refused_stop_alerted.clear()
        self._refused_stop_alerted.add(key)
        logger.log(
            level,
            "ALERT: Alpaca %s: %s",
            row.get("symbol"),
            message,
            extra={
                "data": {
                    "alert": "stop_through_market_close",
                    "reason": reason,
                    "account_id": self.account_id,
                    "signal_id": row.get("signal_id"),
                    "symbol": row.get("symbol"),
                    **detail,
                }
            },
        )

    async def _pending_marker_row(self, signal_id: str) -> dict[str, Any] | None:
        """The signal's marker row, when it is its symbol's newest."""
        rows = await asyncio.to_thread(list_pending_exit_reprotections, self.account_id)
        return next((row for row in rows if str(row.get("signal_id")) == signal_id), None)

    async def _defer_exit_restore(self, signal_id: str, order_ids: Sequence[str]) -> None:
        """Remember a restore nobody could try yet; the maintenance tick replays it.

        ``order_ids`` are the cancelled orders that still worked: until they
        leave the book they reserve the shares, so nothing is placed or sold.
        """
        self._refused_stops_pending = True
        try:
            await asyncio.to_thread(
                update_exit_reprotection_marker,
                signal_id,
                {
                    DEFERRED_RESTORE_KEY: {
                        "order_ids": list(order_ids),
                        "since": datetime.now(timezone.utc).isoformat(),
                    }
                },
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca could not record a deferred protection restore; only the "
                "next connect retries it",
                extra={"data": {"signal_id": signal_id, "error": repr(exc)}},
            )

    async def _deferred_restore_is_settling(
        self, client: Any, row: Mapping[str, Any]
    ) -> bool:
        """Whether the exit's own cancels may still take the protection away.

        Such an order reads as working protection, and replaying the marker
        now would spend it right before the cancel lands. An order that is
        not ``pending_cancel`` and still rests after the settle time kept its
        place: the cancel was lost and the normal replay judges it.
        """
        deferred = (row.get("marker") or {}).get(DEFERRED_RESTORE_KEY)
        if not isinstance(deferred, Mapping):
            return False
        wanted = {str(order_id) for order_id in deferred.get("order_ids") or ()}
        if not wanted:
            return False
        try:
            since = datetime.fromisoformat(str(deferred.get("since")))
            settling = (
                datetime.now(timezone.utc) - since
            ).total_seconds() < _DEFERRED_RESTORE_SETTLE_SECONDS
        except (TypeError, ValueError):
            settling = False
        symbol = str(row.get("symbol") or "").strip().upper()
        for order in await self._listed_working_orders(client, {symbol}):
            for item in (order, *_order_legs(order)):
                if _control_order_id(_order_attr(item, "id")) not in wanted:
                    continue
                status = _order_status(item)
                if status == "pending_cancel" or (
                    settling and status not in _SWEEP_GONE_LEG_STATUSES
                ):
                    self._refused_stops_pending = True
                    return True
        return False

    async def _after_refused_stops(
        self,
        client: Any,
        signal_id: str,
        failures: Sequence[StopPlacementFailure],
        *,
        may_close: bool,
    ) -> str:
        """Record the stops that did not go back and close what is provably through.

        A placement whose outcome is unknown forbids the close in this pass:
        that stop may be working. Returns ``_recover_exit_reprotection``'s
        verdict vocabulary.
        """
        if not failures:
            return "pending"
        self._refused_stops_pending = True
        marker = await asyncio.to_thread(
            update_exit_reprotection_marker,
            signal_id,
            {
                REFUSED_STOPS_KEY: refused_stop_rows([f.stop for f in failures]),
                DEFERRED_RESTORE_KEY: None,
            },
        )
        if marker is None or not may_close or not all(f.definite for f in failures):
            return "pending"
        row = await self._pending_marker_row(signal_id)
        if row is None:
            return "pending"
        return (
            await self._settle_refused_stops(client, row, just_refused=failures)
            or "pending"
        )

    async def _retry_refused_stops(self, *, full_pass: bool) -> None:
        """Retry every marker whose protection could not go back.

        Driven by the maintenance loop: each tick while the market is open,
        each heal interval otherwise. Only markers that name such a stop are
        touched; all others stay with the connect-time replay.
        """
        try:
            rows = await asyncio.to_thread(
                list_pending_exit_reprotections, self.account_id
            )
            due = [
                row
                for row in rows
                if parse_refused_stops(row["marker"])
                or DEFERRED_RESTORE_KEY in row["marker"]
            ]
            self._refused_stops_pending = bool(due)
            client = await self._require_trading_client() if due else None
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca could not list the stops still to be restored; the next "
                "maintenance pass retries",
                extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
            )
            return
        for listed in due:
            symbol = str(listed["symbol"])
            if not full_pass and self._heal_market_state(symbol) != "open":
                continue
            try:
                async with account_order_placement(
                    self.order_placement_account_id,
                    timeout=_EXPIRED_STOP_HEAL_LOCK_TIMEOUT_SECONDS,
                ), self._order_book_lock():
                    row = await self._pending_marker_row(str(listed["signal_id"]))
                    if row is None:
                        continue
                    verdict = await self._recover_exit_reprotection(row, quiet=True)
                    if verdict == "resolved":
                        await self._clear_superseded_markers_after_resolution(symbol, row)
                    elif DEFERRED_RESTORE_KEY in row[
                        "marker"
                    ] and not await self._deferred_restore_is_settling(client, row):
                        # The replay ran once; what it left is a refused stop
                        # or was alerted for an operator. Not again per tick.
                        await asyncio.to_thread(
                            update_exit_reprotection_marker,
                            str(row["signal_id"]),
                            {DEFERRED_RESTORE_KEY: None},
                        )
            except AccountOrderLockTimeoutError as exc:
                logger.warning(
                    "Alpaca refused-stop retry skipped %s: the account "
                    "order-placement lock stayed busy",
                    symbol,
                    extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
                )
            except Exception as exc:  # except-kind: money-decision
                await self._refused_stop_alert(
                    listed,
                    "retry_failed",
                    "restoring or closing an unprotected position failed; every "
                    "maintenance pass retries",
                    error=repr(exc),
                )

    async def _marker_exit_outcome(
        self, client: Any, row: Mapping[str, Any]
    ) -> tuple[bool | None, float]:
        """Whether the exit behind the marker can no longer fill, and what it filled.

        ``None`` when unknown.

        A refused exit never got an order id, so it is looked up by the client
        order id it would carry - the signal id. A provable miss means the
        broker never took it.
        """
        order_id = str(row.get("broker_order_id") or "").strip()
        if not order_id:
            order, state = await self._find_order_by_client_id(
                client, str(row.get("signal_id") or "")
            )
            if state == "absent":
                return True, 0.0
            if order is None:
                return None, 0.0
        else:
            try:
                order = await asyncio.to_thread(client.get_order_by_id, order_id)
            except Exception as exc:  # except-kind: money-decision
                logger.debug("Alpaca exit order %s could not be read: %r", order_id, exc)
                return None, 0.0
        # An unreadable fill counts as none: the live position still bounds
        # every quantity derived from it.
        return _order_status(order) in _SWEEP_GONE_LEG_STATUSES, _order_filled_qty(order) or 0.0

    async def _count_exit_shortfall(
        self,
        row: Mapping[str, Any],
        stops: list[RefusedStop],
        *,
        exit_filled: float,
        unassigned: float,
    ) -> list[RefusedStop] | None:
        """``stops`` plus the shares a partial exit planned to sell and did not.

        The refused stop was sized for the planned remainder. An exit that
        died short leaves more shares, which lost their stop too. They are
        added once per marker, and only up to what the released protection
        covered: other uncovered shares on the symbol are not this marker's.
        ``None`` when the larger quantity could not be recorded.
        """
        marker = row["marker"]
        if marker.get(EXIT_SHORTFALL_COUNTED_KEY) is True:
            return stops
        shortfall = min(unassigned, exit_shortfall(marker, stops, exit_filled=exit_filled))
        if shortfall <= self.position_qty_tolerance(str(row["symbol"])):
            return stops
        extra = refused_stop_from_levels(marker, shortfall)
        if extra is None:
            await self._refused_stop_alert(
                row,
                "exit_shortfall_without_level",
                "the exit sold fewer shares than planned and no single stop level "
                "is recorded for the rest; those shares are UNPROTECTED - "
                "reconcile manually",
                uncovered_qty=shortfall,
            )
            return stops
        combined = add_refused_stop(stops, extra)
        stored = await asyncio.to_thread(
            update_exit_reprotection_marker,
            str(row["signal_id"]),
            {
                REFUSED_STOPS_KEY: refused_stop_rows(combined),
                EXIT_SHORTFALL_COUNTED_KEY: True,
            },
        )
        return combined if stored is not None else None

    def _reducing_order_in_flight(
        self, orders: list[Any], symbol: str, side: str, protection_ids: set[str]
    ) -> str | None:
        """A working order that would reduce the position and is not its protection.

        Legs count only once their parent filled (or is an ``oco``): the legs
        of a pending entry reduce nothing yet.
        """
        for order in orders:
            legs = (
                _order_legs(order)
                if _order_status(order) == "filled" or _order_class_text(order) == "oco"
                else []
            )
            for item in (order, *legs):
                if (_order_symbol(item) or _order_symbol(order)) != symbol:
                    continue
                if (_order_side(item) or _order_side(order)) != side:
                    continue
                if _order_status(item) in _SWEEP_GONE_LEG_STATUSES:
                    continue
                order_id = _control_order_id(_order_attr(item, "id"))
                if order_id is None or order_id not in protection_ids:
                    return order_id or "?"
        return None

    async def _refused_stop_owner(
        self, row: Mapping[str, Any], side: str, covered: float
    ) -> tuple[str | None, float]:
        """The entry signal a close books against and the shares it may take.

        At most what the marker's own deployment holds in the ledger, less
        what working protection already covers: on a shared symbol that can
        be a sibling's, and selling too little is retried while selling a
        sibling's shares is not undone.
        """
        symbol = str(row["symbol"])
        deployment_id = str(row.get("deployment_id") or "")
        ledgers = await asyncio.to_thread(
            get_account_net_filled_qty_by_deployment, self.account_id, symbol
        )
        net = float(ledgers.get(deployment_id, 0.0))
        held = net if side == "sell" else -net
        entry = str((row.get("marker") or {}).get("entry_signal_id") or "")
        if not entry:
            found = await asyncio.to_thread(
                find_latest_filled_live_entry_signals, [deployment_id], [symbol]
            )
            entry = str((found.get(symbol) or {}).get("signal_id") or "")
        return await self._verified_reprotect_entry(entry), max(held - covered, 0.0)

    async def _settle_refused_stops(
        self,
        client: Any,
        row: Mapping[str, Any],
        *,
        just_refused: Sequence[StopPlacementFailure] = (),
        quiet: bool = False,
    ) -> str | None:
        """Put a refused stop back, or close its shares when the market is through it.

        ``None`` hands the marker to the normal replay: it names no refused
        stop, or the position is gone or on the other side. ``just_refused``
        are the refusals of this very pass: those stops are not tried again,
        and the broker's stated reason stands in for a missing quote. A
        usable quote always decides over it.
        """
        signal_id = str(row.get("signal_id") or "")
        symbol = str(row.get("symbol") or "").strip().upper()
        marker = row.get("marker") or {}
        side = str(marker.get("side") or "")
        stops = parse_refused_stops(marker)
        if not stops:
            return None
        self._refused_stops_pending = True
        close = marker.get(MARKET_CLOSE_KEY)
        close_id = str(close.get("client_order_id") or "") if isinstance(close, Mapping) else ""
        if close_id:
            order, state = await self._find_order_by_client_id(client, close_id)
            if order is not None:
                return await self._resolve_refused_stop_close(client, row, order)
            if state != "absent":
                await self._refused_stop_alert(
                    row,
                    "close_outcome_unknown",
                    "the broker could not say whether the market close was taken; "
                    "nothing else is sent until it does",
                    client_order_id=close_id,
                )
                return "pending"
        exit_settled, exit_filled = await self._marker_exit_outcome(client, row)
        bid, ask, quote_problem = await self._heal_usable_quote(symbol)
        # The book before the position, as in the replay: a fill in between is
        # then in the position that sizes the close.
        orders = await self._listed_working_orders(client, {symbol})
        position_qty = await self._symbol_position_qty(symbol)
        if position_qty is None or ("sell" if position_qty > 0 else "buy") != side:
            return None
        candidates = self._exit_protection_candidates_from_orders(
            orders, symbol=symbol, side=side
        )
        blocker = self._reducing_order_in_flight(
            orders,
            symbol,
            side,
            {
                str(order_id)
                for candidate in candidates
                for order_id in (candidate["order_id"], *candidate["cancel_ids"])
            },
        )
        if exit_settled is not True or blocker is not None:
            logger.info(
                "Alpaca %s: an exit may still work (%s); the refused stop waits",
                symbol,
                blocker or "exit order not settled",
                extra={"data": {"signal_id": signal_id, "symbol": symbol}},
            )
            if exit_settled is True:
                # Not this marker's exit: a resting stop entry can stay for days.
                await self._refused_stop_alert(
                    row,
                    "blocked_by_other_order",
                    "another working order on the reducing side holds back the "
                    "refused stop; the position is UNPROTECTED until that order is "
                    "filled or cancelled",
                    level=logging.ERROR,
                    broker_order_id=blocker,
                )
            return "pending"
        if any(candidate.get("qty") is None for candidate in candidates):
            await self._refused_stop_alert(
                row,
                "protection_unreadable",
                "working protection has an unreadable quantity; the refused stop is "
                "neither re-placed nor closed - reconcile manually",
            )
            return "pending"
        tolerance = self.position_qty_tolerance(symbol)
        covered = _covered_exit_protection_qty(candidates)
        budget = abs(position_qty) - covered
        if budget <= tolerance:
            if any(_exit_protection_kind(c) == "stop" for c in candidates):
                await _clear_exit_reprotection_marker(
                    signal_id, symbol, "protection already present"
                )
                return "resolved"
            await self._refused_stop_alert(
                row,
                "stop_missing_beside_target",
                "a take-profit reserves the shares but no stop works; reconcile manually",
            )
            return "pending"

        counted = await self._count_exit_shortfall(
            row,
            stops,
            exit_filled=exit_filled,
            unassigned=budget - sum(stop.qty for stop in stops),
        )
        if counted is None:
            await self._refused_stop_alert(
                row,
                "exit_shortfall_not_recorded",
                "the shares an exit left unsold could not be recorded; the position "
                "is UNPROTECTED and every pass retries",
            )
            return "pending"
        stops = counted

        to_place: list[RefusedStop] = []
        to_close: list[RefusedStop] = []
        for stop in stops:
            qty = min(stop.qty, budget)
            if qty <= tolerance:
                continue
            budget -= qty
            stop = stop._replace(qty=qty, closing=False)
            if quote_problem is None:
                through = stop_is_through_market(side, stop.stop_price, bid=bid, ask=ask)
            else:
                through = any(
                    f.says_through and f.stop.stop_price == stop.stop_price
                    for f in just_refused
                )
            (to_close if through else to_place).append(stop)
        owed: list[RefusedStop] = []
        ambiguous = False
        for stop in to_place:
            if just_refused:
                owed.append(stop)
                continue
            failures: list[StopPlacementFailure] = []
            placed = await self._place_exit_protection(
                client,
                {
                    "symbol": symbol,
                    "side": side,
                    "stop_price": stop.stop_price,
                    "stop_limit_price": stop.stop_limit_price,
                    "take_profit_price": stop.take_profit_price,
                    "entry_signal_id": marker.get("entry_signal_id"),
                },
                qty=stop.qty,
                signal_id=signal_id,
                repeated=True,
                reason="refused stop retry",
                failures=failures,
                quiet=quiet,
            )
            if placed:
                covered += stop.qty
                continue
            ambiguous = ambiguous or not all(f.definite for f in failures)
            if quote_problem is not None and any(f.says_through for f in failures):
                to_close.append(stop)
            else:
                owed.append(stop)
        if not to_close and not owed:
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "refused stops re-placed"
            )
            return "resolved"

        # ``market_close`` is dropped with nothing left to close: its id is
        # unknown to the broker, and a stop may have just gone back.
        changes: dict[str, Any] = {REFUSED_STOPS_KEY: refused_stop_rows([*owed, *to_close])}
        if not to_close:
            changes[MARKET_CLOSE_KEY] = None
        await asyncio.to_thread(update_exit_reprotection_marker, signal_id, changes)
        if not to_close or ambiguous:
            return "pending"
        stop_prices = [stop.stop_price for stop in to_close]
        quote: dict[str, Any] = {
            "bid": bid if quote_problem is None else None,
            "ask": ask if quote_problem is None else None,
        }
        session = self._heal_market_state(symbol)
        if session != "open":
            await self._refused_stop_alert(
                row,
                "waiting_for_session",
                "the market is through the recorded stop and the position is "
                "UNPROTECTED; it is closed at market once the regular session is "
                "open and that still holds",
                level=logging.ERROR,
                session_state=session,
                stop_prices=stop_prices,
                **quote,
            )
            return "pending"
        entry_signal_id, own_qty = await self._refused_stop_owner(row, side, covered)
        qty = min(sum(stop.qty for stop in to_close), own_qty)
        if entry_signal_id is None or qty <= tolerance:
            await self._refused_stop_alert(
                row,
                "close_not_attributable",
                "the market is through the recorded stop, but the ledger does not "
                "show the unprotected shares as this deployment's; nothing is sold - "
                "reconcile manually",
                stop_prices=stop_prices,
                ledger_qty=own_qty,
                broker_qty=position_qty,
            )
            return "pending"
        qty = floor_exit_qty_to_step(symbol, qty=qty, step=self.exit_qty_step(symbol))
        if not close_id:
            close_id = _heal_close_client_order_id(entry_signal_id, signal_id)
        stored = await asyncio.to_thread(
            update_exit_reprotection_marker,
            signal_id,
            {
                REFUSED_STOPS_KEY: refused_stop_rows(
                    [*owed, *(stop._replace(closing=True) for stop in to_close)]
                ),
                MARKET_CLOSE_KEY: {
                    "client_order_id": close_id,
                    "entry_signal_id": entry_signal_id,
                    "qty": qty,
                    "stop_prices": stop_prices,
                    **quote,
                    "submitted_at": datetime.now(timezone.utc).isoformat(),
                    "announced": False,
                },
            },
        )
        if stored is None:
            # Without the recorded id a restart could send a second close.
            await self._refused_stop_alert(
                row,
                "close_not_recorded",
                "the market close could not be recorded and was not sent",
            )
            return "pending"
        submit = await self._submit_market_close(
            client, symbol=symbol, side=side, qty=qty, client_order_id=close_id
        )
        if submit.order is None:
            refused = submit.failure == "place_failed"
            await self._refused_stop_alert(
                row,
                "close_refused" if refused else "close_outcome_unknown",
                "the market is through the recorded stop, and the market close "
                + (
                    "was refused; the position is UNPROTECTED and every pass retries"
                    if refused
                    else "has an unknown outcome; it is looked up before anything else "
                    "is sent"
                ),
                qty=qty,
                stop_prices=stop_prices,
                client_order_id=close_id,
                **quote,
                **submit.detail,
            )
            return "pending"
        return await self._resolve_refused_stop_close(
            client, {**row, "marker": stored}, submit.order
        )

    async def _resolve_refused_stop_close(
        self, client: Any, row: Mapping[str, Any], order: Any
    ) -> str:
        """Follow the submitted market close until the broker proves its outcome.

        The marker is spent only by a ``filled`` close that covered every
        stop it was sent for. A close that died gives its unfilled shares
        back to ``refused_stops`` and the next pass decides again.
        """
        signal_id = str(row.get("signal_id") or "")
        symbol = str(row.get("symbol") or "").strip().upper()
        marker = row["marker"]
        close = marker[MARKET_CLOSE_KEY]
        entry_signal_id = str(close.get("entry_signal_id") or "")
        order_id = _control_order_id(_order_attr(order, "id"))
        if order_id is None or (_order_side(order) or marker["side"]) != marker["side"]:
            await self._refused_stop_alert(
                row,
                "close_outcome_unknown",
                "the recorded market close names an order that is not this close; "
                "reconcile manually",
                broker_order_id=order_id,
            )
            return "pending"
        await self._register_reprotect_attribution(
            client,
            {"entry_signal_id": entry_signal_id, "symbol": symbol, "side": marker["side"]},
            order,
            nested_lookup=False,
        )
        # The submit response carries no fill and a flat status; the row the
        # broker answers with by id does. A failed read keeps the last answer.
        fresh, _terminal = await _reread_exit_order_until_terminal(
            client.get_order_by_id, order_id, sleep=asyncio.sleep
        )
        order = fresh if fresh is not None else order
        status = _order_status(order)
        filled = _order_filled_qty(order) or 0.0
        dead = status in _SWEEP_GONE_LEG_STATUSES and status != "filled"
        detail = {
            "qty": close.get("qty"),
            "stop_prices": close.get("stop_prices"),
            "bid": close.get("bid"),
            "ask": close.get("ask"),
            "client_order_id": close.get("client_order_id"),
            "broker_order_id": order_id,
            "filled_qty": filled,
            "order_status": status,
        }
        if not close.get("announced") and (not dead or filled > 0.0):
            await self._refused_stop_alert(
                row,
                "closing_at_market",
                "the recorded stop could not go back because the market is through "
                "it; the unprotected shares are closed at market",
                **detail,
            )
            close = {**close, "announced": True}
            await asyncio.to_thread(
                update_exit_reprotection_marker, signal_id, {MARKET_CLOSE_KEY: close}
            )
            await asyncio.to_thread(
                record_live_control_audit,
                action=_EXPIRED_STOP_HEAL_AUDIT_ACTION,
                target_type="account_symbol",
                target_id=f"{self.account_id}:{symbol}",
                actor="live-runner",
                succeeded=True,
                detail={
                    "account_id": self.account_id,
                    "symbol": symbol,
                    "outcome": "refused_stop_closed_at_market",
                    "entry_signal_id": entry_signal_id,
                    "exit_signal_id": signal_id,
                    "side": marker["side"],
                    **detail,
                },
            )
        if status != "filled" and not dead:
            try:
                age = (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(str(close.get("submitted_at")))
                ).total_seconds()
            except (TypeError, ValueError):
                age = math.inf
            if age > _CLOSE_UNPROVEN_ALERT_SECONDS:
                await self._refused_stop_alert(
                    row,
                    "close_unproven",
                    "the market close is at the broker but not filled; the position "
                    "is UNPROTECTED until it is",
                    **detail,
                )
            return "pending"
        if filled > 0.0:
            await self._book_refused_stop_close(row, entry_signal_id, order)
        if status == "filled" and filled <= 0.0:
            # The shares are gone, but without a fill there is nothing to book.
            filled = float(close.get("qty") or 0.0)
            await self._refused_stop_alert(
                row,
                "close_not_booked",
                "the market close filled but the broker names no filled quantity, so "
                "it is not in the ledger; the next connect reconciles it",
                **detail,
            )
        owed = reduce_closed_stops(parse_refused_stops(marker), filled)
        if status == "filled" and not owed:
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "refused stop closed at market"
            )
            return "resolved"
        await asyncio.to_thread(
            update_exit_reprotection_marker,
            signal_id,
            {REFUSED_STOPS_KEY: refused_stop_rows(owed), MARKET_CLOSE_KEY: None},
        )
        if dead:
            await self._refused_stop_alert(
                row,
                "close_failed",
                "the market close died before it filled; the rest of the position is "
                "UNPROTECTED and the next pass decides again",
                **detail,
            )
        return "pending"

    async def _book_refused_stop_close(
        self, row: Mapping[str, Any], entry_signal_id: str, order: Any
    ) -> None:
        """Book the close's fill against its entry, unless the stream already did.

        The insert is capped at the order's cumulative fill, so the two never
        add up. A failure does not keep the marker: the close is proven, and
        the connect-time reconcile finds the order by its ``-reprotect`` id.
        """
        try:
            await self._reconcile_bracket_leg_fill(
                entry_signal_id, order, any_status=True
            )
            booked = await asyncio.to_thread(
                get_live_signal_filled_qty_for_broker_order,
                broker_close_signal_id(entry_signal_id),
                _bracket_leg_key(_order_attr(order, "id")) or "",
            )
            error = None
        except Exception as exc:  # except-kind: money-decision
            booked, error = 0.0, repr(exc)
        filled = _order_filled_qty(order) or 0.0
        if booked + self.position_qty_tolerance(str(row["symbol"])) < filled:
            await self._refused_stop_alert(
                row,
                "close_not_booked",
                "the market close filled but its fill is not in the ledger yet; the "
                "next connect reconciles it",
                filled_qty=filled,
                booked_qty=booked,
                error=error,
            )

    async def _reprotect_exit_terminal(
        self, row: Mapping[str, Any], client: Any
    ) -> bool | None:
        """Whether the exit order behind ``row``'s marker has finished.

        ``True``/``False`` from the broker's order status; ``None`` when the
        outcome cannot be determined (no persisted order id or a failed
        lookup). ``None`` never counts as finished: protection is only topped
        up on a proven-terminal exit, never against one that may still work. A
        ``done_for_day`` exit still works: it sells its open shares next
        session, and a stop topped up over them would then be too large (#632).
        """
        order_id = str(row.get("broker_order_id") or "").strip()
        if not order_id:
            return None
        get_order = getattr(client, "get_order_by_id", None)
        if not callable(get_order):
            return None
        try:
            order = await asyncio.to_thread(get_order, order_id)
        except Exception as exc:  # except-kind: money-decision
            logger.debug(
                "Alpaca could not re-read exit order %s for re-protection "
                "recovery: %r",
                order_id,
                exc,
                extra={
                    "data": {
                        "signal_id": row.get("signal_id"),
                        "symbol": row.get("symbol"),
                    }
                },
            )
            return None
        return _order_status(order) in _SWEEP_GONE_LEG_STATUSES

    async def _top_up_exit_protection(
        self,
        client: Any,
        row: Mapping[str, Any],
        marker: Mapping[str, Any],
        *,
        symbol: str,
        side: str,
        uncovered: float,
        exit_terminal: bool | None,
        signal_id: str,
    ) -> str:
        """Close a protection quantity gap left by an under-filled exit.

        Every marker a real exit writes lists its protection per candidate;
        its scalar levels are the ones all candidates share. They are used
        when they name every recorded kind and the exit explains the gap.

        The re-place after a partial exit covers only the planned remainder;
        if the exit then expires or fills short, the difference is naked.
        With a proven-terminal exit the gap is topped up at the recorded
        levels; with an unproven outcome or ambiguous recorded levels the
        marker stays and a CRITICAL alert asks for manual reconciliation -
        never a guess at levels, never a reservation against a still-working
        exit (#350 review). Returns the same verdict vocabulary as
        ``_recover_exit_reprotection``.
        """
        if exit_terminal is not True:
            logger.error(
                "ALERT: Alpaca exit re-protection for %s leaves %.8g shares "
                "unprotected and the exit order's outcome cannot be "
                "confirmed; the marker stays pending - reconcile manually",
                symbol,
                uncovered,
                extra={
                    "data": {
                        "signal_id": signal_id,
                        "symbol": symbol,
                        "uncovered_qty": uncovered,
                        "marker": dict(marker),
                    }
                },
            )
            return "pending"
        recorded_items = [
            dict(item)
            for item in (marker.get("protection") or [])
            if isinstance(item, Mapping)
        ]
        problem = ""
        if recorded_items and not marker_levels_are_single(marker):
            problem = "the recorded protection is per-candidate (ambiguous levels)"
        elif recorded_items:
            settled, exit_filled = await self._marker_exit_outcome(client, row)
            unsold = float(marker.get("exit_qty") or 0.0) - exit_filled
            if settled is not True:
                problem = "the exit's fill could not be read again"
            elif uncovered - unsold > self.position_qty_tolerance(symbol):
                # Bare shares the exit does not explain can be a sibling's.
                problem = f"the exit left only {max(unsold, 0.0):.8g} shares unsold"
        if problem:
            logger.error(
                "ALERT: Alpaca exit re-protection for %s under-filled and "
                "%s; %.8g shares are unprotected - reconcile manually. "
                "The marker stays pending",
                symbol,
                problem,
                uncovered,
                extra={
                    "data": {
                        "signal_id": signal_id,
                        "symbol": symbol,
                        "uncovered_qty": uncovered,
                        "marker": dict(marker),
                    }
                },
            )
            return "pending"
        plan = {
            "symbol": symbol,
            "side": side,
            "stop_price": marker.get("stop_price"),
            "stop_limit_price": marker.get("stop_limit_price"),
            "take_profit_price": marker.get("take_profit_price"),
            "entry_signal_id": marker.get("entry_signal_id"),
        }
        if plan["stop_price"] is None and plan["take_profit_price"] is None:
            # No levels were ever recorded: nothing can be placed. Same
            # verdict as the kind-check path - alert and spend the marker,
            # which would otherwise pile up ahead of recoverable markers.
            logger.error(
                "ALERT: Alpaca exit re-protection marker for %s recorded no "
                "levels and %.8g shares are unprotected; reconcile manually. "
                "The marker is cleared - it can never place anything",
                symbol,
                uncovered,
                extra={
                    "data": {
                        "signal_id": signal_id,
                        "symbol": symbol,
                        "uncovered_qty": uncovered,
                    }
                },
            )
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "no recorded levels"
            )
            return "unverified"
        failures: list[StopPlacementFailure] = []
        placed = await self._place_exit_protection(
            client,
            plan,
            qty=uncovered,
            signal_id=signal_id,
            reason="exit under-fill top-up",
            failures=failures,
            repeated=True,
        )
        if placed:
            await _clear_exit_reprotection_marker(
                signal_id, symbol, "under-fill topped up"
            )
            return "resolved"
        return await self._after_refused_stops(
            client, signal_id, failures, may_close=True
        )

    async def _recover_exit_reprotections(self) -> None:
        """Replay persisted exit re-protection markers after a restart (#145).

        A crash between an exit's protection release and its re-place leaves a
        remainder that may be unprotected; the marker stamped before the first
        broker write records the levels to restore. Only the newest marker per
        symbol is replayed, protection is only ever *added* (a live stop at a
        different price - e.g. moved by trailing - is never moved back), and a
        marker whose position is flat is spent.
        """
        try:
            rows = await asyncio.to_thread(
                list_pending_exit_reprotections, self.account_id
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca exit re-protection recovery could not list markers; "
                "they stay pending for the next connect",
                extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
            )
            return
        by_symbol: dict[str, Mapping[str, Any]] = {}
        for listed in rows:
            symbol = str(listed.get("symbol") or "").strip().upper()
            if symbol:
                by_symbol.setdefault(symbol, listed)
        for symbol, marker_row in by_symbol.items():
            try:
                verdict = await self._recover_exit_reprotection(marker_row)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # except-kind: money-decision
                logger.critical(
                    "Alpaca exit re-protection recovery failed for %s; the "
                    "remainder may be unprotected",
                    symbol,
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "signal_id": marker_row.get("signal_id"),
                            "symbol": symbol,
                            "error": repr(exc),
                        }
                    },
                )
                continue
            # Only the newest marker per symbol is ever replayed, so once it
            # resolves the symbol's older markers are spent weight that would
            # otherwise linger forever - and, before the SQL per-symbol
            # selection, could pile up ahead of other symbols' markers
            # (#350 review). The clear runs only on a "resolved" verdict: a
            # "pending" marker still needs its superseded siblings kept as
            # history, and an "unverified" clear (unusable record, side
            # mismatch, unplaceable levels) proved nothing about coverage.
            if verdict == "resolved":
                await self._clear_superseded_markers_after_resolution(
                    symbol, marker_row
                )

    async def _clear_superseded_markers_after_resolution(
        self, symbol: str, marker_row: Mapping[str, Any]
    ) -> None:
        """Spend a resolved marker's superseded siblings, when it is gone.

        The newest marker must already be cleared from the signal's metadata
        (the recovery path clears it on success); if it is still recorded the
        symbol's markers are left alone entirely.
        """
        signal_id = str(marker_row.get("signal_id") or "")
        try:
            metadata = await asyncio.to_thread(
                get_live_signal_metadata, signal_id
            )
        except Exception:  # except-kind: money-decision
            metadata = None
        if not (
            signal_id
            and isinstance(metadata, dict)
            and EXIT_REPROTECTION_METADATA_KEY not in metadata
        ):
            return
        try:
            await asyncio.to_thread(
                clear_superseded_exit_reprotection_markers,
                self.account_id,
                symbol,
                keep_signal_id=signal_id,
            )
        except Exception as exc:  # except-kind: money-decision
            logger.debug(
                "Alpaca superseded exit re-protection markers for %s "
                "could not be cleared: %r",
                symbol,
                exc,
            )

    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        # Everything up to and including the request build is provably before
        # the broker sees an order, so a failure here is marked and the caller
        # can safely retry instead of treating the outcome as unknown. The
        # `trading_client.submit_order` call below is deliberately outside.
        with order_not_submitted():
            if not self._connected or self._trading_client is None:
                await self.connect()
            trading_client = self._trading_client
            if trading_client is None:
                raise RuntimeError("Alpaca trading client is unavailable after connect.")

            # B-8: validate the cheap in-memory facts BEFORE the first persistence.
            # A signal row persisted without a broker order wedges every redelivery
            # on the duplicate-persisted recovery path.
            if signal.action not in {"buy", "sell"}:
                raise ValueError(f"Unsupported action '{signal.action}'")

            # C1/B2: size exactly once upstream (deployment RiskConfig); the
            # incoming qty is binding. No default-config sizing here — sizing
            # with defaults silently diverged from the deployment policy, and
            # max(float(qty), 0.0) let NaN through to MarketOrderRequest.
            if qty is None:
                raise ValueError(
                    "Alpaca submit_order requires an explicit risk-sized qty; "
                    "size exactly once upstream and pass it as binding "
                    f"(signal_id={signal.id}, symbol={signal.symbol})."
                )
            try:
                qty_value = coerce_positive_live_qty(qty, field_name="Alpaca order qty")
            except ValueError as exc:
                raise ValueError(
                    "Alpaca order qty must be finite and positive, "
                    f"got {qty!r} (signal_id={signal.id}, symbol={signal.symbol})."
                ) from exc
            qty = qty_value

            # Must precede save_live_signal: an exit-only order with no position to
            # close is refused before the signal row is persisted, and an oversized
            # one is capped so it cannot open a new naked position.
            qty = await self._require_exit_position(signal, qty)

            # #145: bracket legs reserve the position's shares, so an exit on a
            # protected position is rejected with "insufficient qty". Discover
            # the protection now (read-only) and stamp the recovery marker into
            # the persisted metadata BEFORE any broker write: a crash between
            # the release and the re-place is then replayable on connect.
            exit_plan = await self._exit_protection_plan(signal, qty)
            if exit_plan is not None:
                planned_exit_qty = exit_plan.get("exit_qty")
                if planned_exit_qty is not None and planned_exit_qty != qty:
                    # The plan floored the exit to whole shares so the
                    # remainder stays re-protectable; the submitted qty, the
                    # persisted metadata and the marker all carry the floored
                    # value, exactly like a bracket entry's normalized qty.
                    logger.info(
                        "Floored Alpaca exit qty to whole shares so the "
                        "remainder stays protectable",
                        extra={
                            "data": {
                                "signal_id": str(signal.id),
                                "symbol": signal.symbol,
                                "requested_qty": qty,
                                "submitted_qty": planned_exit_qty,
                            }
                        },
                    )
                    qty = float(planned_exit_qty)
                metadata = dict(signal.metadata or {})
                metadata[EXIT_REPROTECTION_METADATA_KEY] = {
                    key: exit_plan[key]
                    for key in (
                        "side",
                        "stop_price",
                        "stop_limit_price",
                        "take_profit_price",
                        "position_qty",
                        "exit_qty",
                        "reprotect_qty",
                        "entry_signal_id",
                        "protection",
                    )
                }
                signal = signal.model_copy(update={"metadata": metadata})

            order_side, time_in_force, market_request_cls = (
                self._load_alpaca_order_types()
            )

            signal, qty = self._normalize_bracket_entry(signal, qty)

            canonical_signal_id, created = await asyncio.to_thread(
                save_live_signal, signal
            )
            if not created:
                return await self._recover_existing_signal_order(
                    trading_client, canonical_signal_id
                )

            request = self._build_order_request(
                signal,
                qty=qty,
                order_side=order_side,
                time_in_force=time_in_force,
                market_request_cls=market_request_cls,
                client_order_id=canonical_signal_id,
            )
        # #134: bracket the broker call with the order-timing stamps. The
        # values are captured here, in memory, and persisted with the order id
        # once the broker answers - never written speculatively before the
        # request, so a lost response cannot fabricate a submission record.
        submitted_at = datetime.now(timezone.utc)
        if exit_plan is None:
            order = await asyncio.to_thread(trading_client.submit_order, order_data=request)
        else:
            order = await self._submit_exit_releasing_protection(
                trading_client, request, exit_plan, signal_id=canonical_signal_id
            )
        acknowledged_at = datetime.now(timezone.utc)
        # #144: a bracket's legs are child orders with their own broker order ids, and Alpaca
        # reports them nested in the parent it just created. Learning them here means a leg's
        # fill is attributed to this signal even if it arrives before the first reconciliation
        # pass (which runs on connect).
        self._register_bracket_legs(canonical_signal_id, order)
        broker_order_id = _normalize_broker_order_id(getattr(order, "id", None))
        if broker_order_id is None:
            raise RuntimeError(
                "Alpaca order response carried no valid positive broker order id "
                f"(signal_id={signal.id}, symbol={signal.symbol})."
            )
        await self._persist_submitted_order_id(
            canonical_signal_id,
            broker_order_id,
            submitted_at=submitted_at,
            acknowledged_at=acknowledged_at,
        )
        logger.info(
            "Submitted Alpaca live order",
            extra={
                "data": {
                    "signal_id": canonical_signal_id,
                    "broker_order_id": broker_order_id,
                    "symbol": signal.symbol,
                    "action": signal.action,
                    "qty": qty,
                }
            },
        )
        return broker_order_id

    async def get_balance(self) -> tuple[float, float]:
        if not self._connected or self._trading_client is None:
            await self.connect()
        # Re-read after the await: `connect()` is what establishes the client, and
        # mypy drops member narrowing across it, so without this a failed connect
        # would raise AttributeError instead of saying the adapter is not ready.
        trading_client = self._trading_client
        if trading_client is None:
            raise RuntimeError(
                "Alpaca adapter must be connected before requesting the account"
            )
        account = await asyncio.to_thread(trading_client.get_account)
        balance = parse_money(getattr(account, "cash", None))
        equity = parse_optional(getattr(account, "equity", None))
        return balance, balance if equity is None else equity

    async def get_max_leverage(self, symbol: str) -> float | None:
        """The account's overnight leverage ceiling — Alpaca's Reg T bound.

        ``account.multiplier`` (1, 2 or 4) is the margin multiplier the broker
        grants the account, but the 4x tier is intraday buying power: Reg T
        caps overnight marginable-stock positions at 2x equity, and nothing
        marks a platform order intraday-only, so the conservative ceiling the
        pre-submit caps clamp against (#240) is ``min(multiplier, 2)``. Alpaca
        offers no crypto margin, so crypto symbols stay at the 1x fail-closed
        default (``None``). An unreadable or nonpositive multiplier is
        ``None`` too — never a guess.
        """
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol or classify_symbol(normalized_symbol) == "crypto":
            return None
        if not self._connected or self._trading_client is None:
            await self.connect()
        # Re-read after the await: `connect()` is what establishes the client, and
        # mypy drops member narrowing across it (same pattern as get_balance).
        trading_client = self._trading_client
        if trading_client is None:
            raise RuntimeError(
                "Alpaca adapter must be connected before requesting the account"
            )
        account = await asyncio.to_thread(trading_client.get_account)
        multiplier = parse_optional(getattr(account, "multiplier", None))
        if multiplier is None or multiplier <= 0:
            return None
        return min(multiplier, _ALPACA_OVERNIGHT_MAX_LEVERAGE)

    async def get_used_margin(self) -> float | None:
        """Margin held against open positions, in USD (#359).

        Primary source is the broker's own ``account.initial_margin`` — it
        already prices marginable vs non-marginable and crypto positions
        correctly, which a notional/multiplier approximation would not. When
        the account does not report it, falls back to Σ |market value| /
        effective leverage per position — 1x for crypto and non-marginable
        assets, ``min(multiplier, 2)`` otherwise (the same overnight Reg T
        ceiling :meth:`get_max_leverage` applies; an unreadable multiplier
        degrades to 1x, the conservative direction). ``None`` when neither
        figure can be determined — the pre-submit caps fail closed on it.

        ``asset_marginable is not True`` maps to 1x: only an explicit broker
        ``True`` earns the overnight leverage, so a missing flag is treated
        like non-marginable. Shorts' higher maintenance requirement is not
        modelled — it only matters when ``initial_margin`` is absent, since
        the broker's own figure already prices it correctly.
        """
        if not self._connected or self._trading_client is None:
            await self.connect()
        trading_client = self._trading_client
        if trading_client is None:
            raise RuntimeError(
                "Alpaca adapter must be connected before requesting the account"
            )
        account = await asyncio.to_thread(trading_client.get_account)
        # A present-but-unreadable ``initial_margin`` raises ``MoneyParseError``
        # (the caps then refuse); only an absent field falls back to the
        # notional/leverage approximation.
        initial_margin = parse_optional(getattr(account, "initial_margin", None))
        if initial_margin is not None:
            return initial_margin

        multiplier = parse_optional(getattr(account, "multiplier", None))
        overnight_leverage = (
            min(multiplier, _ALPACA_OVERNIGHT_MAX_LEVERAGE)
            if multiplier is not None and multiplier > 0
            else 1.0
        )
        try:
            rows = await asyncio.to_thread(trading_client.get_all_positions)
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca positions lookup for used margin failed",
                extra={"data": {"error": repr(exc)}},
            )
            return None
        total = 0.0
        for row in rows:
            # ``parse_money`` raises on a missing or garbage market value: a
            # partial sum would understate used margin and overstate free
            # margin, the unsafe direction.
            notional = abs(parse_money(getattr(row, "market_value", None)))
            if _is_flat(notional):
                continue
            symbol = str(getattr(row, "symbol", "") or "").strip().upper()
            asset_class = str(getattr(row, "asset_class", "") or "").strip().lower()
            marginable = getattr(row, "asset_marginable", None)
            leverage = overnight_leverage
            if (
                asset_class == "crypto"
                or classify_symbol(symbol) == "crypto"
                or marginable is not True
            ):
                leverage = 1.0
            total += notional / leverage
        return total

    async def get_pip_value(self, symbol: str) -> LivePipValue:
        """One share (or coin) moves the USD account by 1.0 per 1.0 USD move (#146).

        Alpaca qty is in shares/coins and every supported symbol is quoted in
        USD, so the value is 1.0 once the account itself is in USD. Refuses
        (the daemon then refuses the entry) when the account currency is not
        USD, or the symbol is a pair quoted in anything else (``ETH/BTC``,
        ``BTC/USDT``): those would need a conversion this adapter does not do.
        """
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise ValueError("symbol is required for an Alpaca pip value")
        quote_asset = _alpaca_quote_asset(normalized_symbol)
        if quote_asset != "USD":
            raise ValueError(
                f"Alpaca symbol {normalized_symbol} is quoted in {quote_asset}, not USD; "
                "refusing to size it without a conversion rate."
            )
        if not self._connected or self._trading_client is None:
            await self.connect()
        trading_client = self._trading_client
        if trading_client is None:
            raise RuntimeError(
                "Alpaca adapter must be connected before requesting the account"
            )
        account = await asyncio.to_thread(trading_client.get_account)
        currency = str(getattr(account, "currency", "") or "").strip().upper()
        if currency != "USD":
            raise ValueError(
                f"Alpaca account currency is {currency or 'unknown'!r}, not USD; "
                "refusing to size with a 1.0 USD pip value."
            )
        return LivePipValue(
            value=1.0,
            units_per_qty=1.0,
            conversion_rate=1.0,
            quote_asset="USD",
            account_asset="USD",
            source="alpaca_usd_unit",
        )

    async def get_market_data(
        self,
        symbol: str,
        *,
        timeframe: str,
        limit: int = 200,
    ) -> pd.DataFrame:
        """Recent bars, refusing to return a shorter history than requested.

        A short history is not cosmetic: indicators would be computed over fewer
        bars than the backtest used, so the live strategy would quietly behave
        differently from the one that was validated.
        """
        from alpaca.common.enums import Sort
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest

        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise ValueError("symbol is required for Alpaca market data")
        # Raises UnclassifiableSymbolError (a ValueError) rather than guessing the feed.
        is_crypto = classify_symbol(normalized_symbol) == "crypto"
        if is_crypto:
            normalized_symbol = canonical_crypto_symbol(normalized_symbol)
        resolved_timeframe, _normalized = _alpaca_timeframe(timeframe)
        bounded_limit = max(1, min(int(limit), 1000))
        if not self._connected or self._historical_data_client is None:
            raise RuntimeError(
                "Alpaca adapter must be connected before requesting market data"
            )
        # Bound after the guard and used by the closures below: mypy does not
        # carry a member narrowing into a nested function, so reaching through
        # `self` there would need a suppression (and would read the attribute
        # twice, which a concurrent disconnect could turn into None).
        historical_client = self._historical_data_client

        def _fetch_crypto(slack_multiplier: float) -> pd.DataFrame:
            from alpaca.data.historical import CryptoHistoricalDataClient
            from alpaca.data.requests import CryptoBarsRequest

            crypto_client = self._crypto_data_client
            if crypto_client is None:
                crypto_client = CryptoHistoricalDataClient(
                    self.api_key, self.secret_key
                )
                self._crypto_data_client = crypto_client
            request = CryptoBarsRequest(
                symbol_or_symbols=[normalized_symbol],
                timeframe=resolved_timeframe,
                start=_alpaca_market_data_start(
                    timeframe, bounded_limit, slack_multiplier=slack_multiplier
                ),
                limit=1000,
                sort=Sort.DESC,
            )
            # `get_crypto_bars` is declared `BarSet | RawData`: the RawData
            # branch only happens when the client was built with
            # `use_raw_data=True`, which this adapter never does (see the
            # construction above), so the answer is the BarSet and `.df` is on
            # it. Stated because mypy cannot see that construction flag.
            return crypto_client.get_crypto_bars(request).df  # type: ignore[union-attr]

        def _fetch(slack_multiplier: float) -> pd.DataFrame:
            if is_crypto:
                return _fetch_crypto(slack_multiplier)
            request = StockBarsRequest(
                symbol_or_symbols=[normalized_symbol],
                timeframe=resolved_timeframe,
                start=_alpaca_market_data_start(
                    timeframe, bounded_limit, slack_multiplier=slack_multiplier
                ),
                limit=1000,
                # alpaca-py's own enum members, not the wire strings: the
                # request model declares these fields as `Adjustment`/`DataFeed`,
                # so a misspelled or deleted member is a type error instead of a
                # runtime validation failure buried in a broker call. Both are
                # `str` enums, so the serialised request is byte-identical.
                adjustment=Adjustment.RAW,
                feed=DataFeed.IEX,
                # Newest first. The response is capped at `limit`, so an
                # ascending request over a widened window would return the
                # oldest bars in it. Sorted back to ascending below.
                sort=Sort.DESC,
            )
            return historical_client.get_stock_bars(request).df

        frame = await asyncio.to_thread(_fetch, 1.0)
        if frame is not None and len(frame.index) < bounded_limit:
            widened = await asyncio.to_thread(_fetch, 4.0)
            if widened is not None and len(widened.index) > len(frame.index):
                frame = widened
        if frame is not None and 0 < len(frame.index) < bounded_limit:
            raise ValueError(
                f"Alpaca returned only {len(frame.index)} of {bounded_limit} requested "
                f"{timeframe} bars for {normalized_symbol}; refusing to compute "
                "indicators on a shorter history than requested"
            )
        if frame is None or frame.empty:
            raise ValueError(
                f"Alpaca returned no {timeframe} market data for {normalized_symbol}"
            )
        frame = frame.reset_index()
        frame.columns = [str(column).strip().lower() for column in frame.columns]
        required = {"open", "high", "low", "close"}
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError(
                "Alpaca market data is missing columns: " + ", ".join(sorted(missing))
            )
        if "timestamp" not in frame.columns:
            raise ValueError("Alpaca market data is missing timestamp")
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
        frame = frame.dropna(subset=["timestamp"]).sort_values("timestamp")
        frame = frame.tail(bounded_limit).reset_index(drop=True)
        if frame.empty:
            raise ValueError(
                f"Alpaca returned no usable {timeframe} bars for {normalized_symbol}"
            )
        newest = pd.Timestamp(frame["timestamp"].iloc[-1])
        now = pd.Timestamp.now(tz="UTC")
        self._raise_if_market_data_stale(
            normalized_symbol, timeframe, is_crypto, newest, now
        )
        return frame

    @staticmethod
    def _raise_if_market_data_stale(
        symbol: str,
        timeframe: str,
        is_crypto: bool,
        newest: pd.Timestamp,
        now: pd.Timestamp,
    ) -> None:
        """Closed-vs-stale check driven by the venue calendar (#133).

        A bar gap while the market is CLOSED is expected, not stale; the same
        gap while a session is OPEN means the feed stopped. When the venue
        cannot be resolved the legacy flat-age rule applies as a fallback.
        """
        max_age = (
            timedelta(days=7)
            if str(timeframe).strip().lower() == "1d"
            else timedelta(days=5)
        )
        try:
            calendar = venue_calendar.resolve_venue_calendar(
                symbol=symbol,
                timeframe=timeframe,
                asset_class="crypto" if is_crypto else "equity",
                source="alpaca",
                data_dir=str(DATA_DIR),
            )
        except Exception:  # except-kind: loop-survival
            logger.warning(
                "Venue calendar resolution failed for %s; using flat staleness age",
                symbol,
                exc_info=True,
            )
            calendar = None
        if calendar is None:
            if newest < now - max_age:
                raise ValueError(
                    f"Alpaca market data is stale for {symbol}: "
                    f"newest bar {newest.isoformat()} exceeds {max_age}"
                )
            return
        state = calendar.session_state(now)
        if state == "unknown":
            # The calendar cannot speak for ``now`` (e.g. an exchange-session
            # cache whose fetched range does not reach it): same flat-age
            # fallback as an unresolved venue — never assume closed.
            if newest < now - max_age:
                raise ValueError(
                    f"Alpaca market data is stale for {symbol}: "
                    f"newest bar {newest.isoformat()} exceeds {max_age}"
                )
            return
        if state == "closed":
            # Legitimate closures (weekends, holidays) can stack to several
            # days; beyond that the feed itself is presumed dead.
            if newest < now - timedelta(days=10):
                raise ValueError(
                    f"Alpaca market data is stale for {symbol}: "
                    f"newest bar {newest.isoformat()} is over 10 days old "
                    "while the venue reports closed"
                )
            return
        step_minutes = _ALPACA_TIMEFRAME_STEP_MINUTES.get(
            str(timeframe).strip().lower(), 60.0
        )
        # While a session is open the newest bar should be at most ~one
        # trading day behind; three bar-steps floor keeps tiny timeframes
        # from tripping on ordinary bar jitter. The 780-minute floor is
        # roughly two NYSE sessions — 1440 trading minutes would let a dead
        # equity feed go unnoticed for nearly four sessions.
        limit_minutes = max(3.0 * step_minutes, 780.0)
        trading_age = calendar.trading_minutes_between(newest, now)
        if trading_age > limit_minutes:
            raise ValueError(
                f"Alpaca market data is stale for {symbol}: "
                f"newest bar {newest.isoformat()} is {trading_age:.0f} "
                f"trading minutes old while the venue is open "
                f"(limit {limit_minutes:.0f})"
            )

    async def get_quote(self, symbol: str) -> LiveQuote:
        """Latest top-of-book quote for the #125 entry-deviation gate.

        Same IEX feed as :meth:`get_market_data`. A missing quote or a missing
        or non-numeric side raises instead of returning an invented price; the
        daemon additionally rejects zero, non-finite and crossed quotes.
        """
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestQuoteRequest

        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise ValueError("symbol is required for an Alpaca quote")
        if not self._connected or self._historical_data_client is None:
            raise RuntimeError("Alpaca adapter must be connected before requesting a quote")
        request = StockLatestQuoteRequest(
            symbol_or_symbols=[normalized_symbol],
            # The alpaca-py `DataFeed` member, not the wire string, for the same
            # reason as `get_market_data` above; `DataFeed` is a `str` enum, so
            # the request this sends is unchanged.
            feed=DataFeed.IEX,
        )
        response = await asyncio.to_thread(
            self._historical_data_client.get_stock_latest_quote, request
        )
        quote = response.get(normalized_symbol) if isinstance(response, Mapping) else None
        if quote is None:
            raise ValueError(f"Alpaca returned no quote for {normalized_symbol}")
        prices: dict[str, float] = {}
        for side in ("bid_price", "ask_price"):
            raw = getattr(quote, side, None)
            try:
                if raw is None or isinstance(raw, bool):
                    raise TypeError(side)
                prices[side] = float(raw)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    f"Alpaca quote for {normalized_symbol} has no usable {side}: {raw!r}"
                ) from exc
        # The quote's own time, never now(): an after-hours "latest" quote can
        # be hours old, and the daemon's freshness rule must see that.
        timestamp = getattr(quote, "timestamp", None)
        return LiveQuote(
            bid=prices["bid_price"],
            ask=prices["ask_price"],
            timestamp=timestamp if isinstance(timestamp, datetime) else None,
            source="alpaca_iex_latest_quote",
            timestamp_source="broker",
        )

    # ── Operator safety controls ──────────────────────────────────────────────────────────────
    #
    # Ordering matters more than the calls themselves. `cancel_open_orders` must never cancel
    # the SL/TP legs attached to a live position: the flatten runs after it, and if the
    # flatten fails the position would survive with every risk control removed. Alpaca has no
    # single "cancel detached orders" endpoint, so this classifies each working order by what
    # it would do to the *current* book:
    #
    #   * an order on a flat symbol cannot protect anything - cancel it (it is either an
    #     entry, or a protection orphaned by an earlier close);
    #   * an order on an open position whose side reduces that position is a protection -
    #     leave it;
    #   * anything else would open or extend exposure - cancel it.
    #
    # The flatten cannot follow that rule to the letter: Alpaca reserves the quantity of a
    # reducing-side order, so a working SL/TP makes `close_position` fail with "insufficient
    # qty available". `close_all_positions` therefore cancels each symbol's protections itself,
    # confirms the cancellation by re-read, closes, and restores a stop if the close is
    # refused - see `_flatten_symbol`.
    #
    # After the flatten, every symbol is flat, so `cancel_orphaned_protections` removes the
    # legs that outlived their position.

    @property
    def supports_cancel_orders(self) -> bool:
        return True

    @property
    def supports_flatten(self) -> bool:
        return True

    @property
    def pending_entry_order_types(self) -> frozenset[str]:
        # Alpaca's bracket/OTO classes reject stop parents, so only a LIMIT
        # parent can carry the protective SL/TP legs a pending entry needs —
        # and only for US equities (crypto stays on the #241 refusal).
        return frozenset({"limit"})

    def round_pending_entry_level(
        self,
        *,
        symbol: str,
        order_type: str,
        action: str,
        level: float,
    ) -> float:
        """Round a pending level onto Alpaca's tick, non-aggressively (#527).

        Same tick grid the bracket legs use (``_alpaca_tick``).
        """
        return round_pending_level_to_tick(
            level, _alpaca_tick, order_type=order_type, action=action
        )

    async def _require_trading_client(self) -> Any:
        if not self._connected or self._trading_client is None:
            await self.connect()
        client = self._trading_client
        if client is None:
            raise RuntimeError("Alpaca trading client is unavailable after connect.")
        return client

    def _order_book_lock(self) -> asyncio.Lock:
        """Lock held while this adapter replaces or cancels protective orders (#167).

        A trailing-stop replace gives the stop a new order id. Without the lock it could land
        between a sweep's order listing and its cancels: the sweep would then try to cancel the
        replaced id and miss the new one, which could survive a flatten as an orphaned stop
        (an orphaned sell stop opens a short). Holding one lock for the replace and for every
        sweep makes each sweep see either the old stop or the new one, never a half-state.

        Hold time is bounded but not trivial: a flatten or orphan sweep holds it
        through the cancel-verify re-reads (``_CANCEL_VERIFY_ATTEMPTS`` x
        ``_CANCEL_VERIFY_INTERVAL_SECONDS``, ~3 s worst case, #569) while it
        waits for Alpaca to settle accepted cancels, on top of its order
        reads and cancels. Replaces and trailing amendments queued behind a
        sweep wait that long out.

        The worst case scales with the number of symbols: a kill-switch
        FLATTEN or STOPPED enforcement holds the *account* order-placement
        lock - which every one of those per-symbol sweeps runs inside - for
        the whole pass, so N stuck symbols means N verify windows back to
        back - ~3 s of sleeps each, plus the reads and cancels that also run
        under the lock - so at least 24 stuck symbols already reaches
        the bound other waiters face. They time out at
        ``ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS`` (120 s), refuse rather than
        size or submit on a stale read, and are retried next tick (#574).
        That count assumes an uncontended database: an abandoned flatten also
        writes its pending stop restore durably under this lock (#686, #692),
        and a contended SQLite write waits up to its 30 s busy timeout, so a
        few symbols whose writes contend already reach the bound.
        """
        loop = asyncio.get_running_loop()
        state = getattr(self, "_order_book_lock_state", None)
        if state is None or state[0] is not loop:
            state = (loop, asyncio.Lock())
            self._order_book_lock_state = state
        return state[1]

    #: Alpaca's maximum page size for the orders listing (its default is 50).
    _OPEN_ORDERS_LIMIT = 500

    async def _list_open_orders(self, client: Any, *, nested: bool = False) -> list[Any]:
        """Every working order, or a hard failure - never a silent empty list.

        Asks for the maximum page (the default of 50 would silently drop orders on
        a busy account) and fails when the page comes back full, since orders may
        then be missing. ``nested`` returns bracket legs under their parent.
        """
        orders = await self._list_open_orders_page(client, nested=nested)
        if len(orders) >= self._OPEN_ORDERS_LIMIT:
            raise RuntimeError(
                f"Alpaca returned {len(orders)} open orders, the page limit; "
                "refusing to treat the list as complete"
            )
        return orders

    async def _list_open_orders_page(self, client: Any, *, nested: bool) -> list[Any]:
        get_orders = getattr(client, "get_orders", None)
        if not callable(get_orders):
            raise RuntimeError(
                "Alpaca client cannot list orders; refusing to report a clean sweep"
            )
        try:
            from alpaca.trading.enums import QueryOrderStatus
            from alpaca.trading.requests import GetOrdersRequest

            request = GetOrdersRequest(
                status=QueryOrderStatus.OPEN,
                limit=self._OPEN_ORDERS_LIMIT,
                nested=nested,
            )
            result = await asyncio.to_thread(get_orders, filter=request)
        except ModuleNotFoundError:
            result = await asyncio.to_thread(get_orders)
        except TypeError:
            # A client double (or an older alpaca-py) without the `filter`
            # keyword. Only retried here; an error raised *inside* get_orders is
            # not a TypeError from the call shape and propagates.
            result = await asyncio.to_thread(get_orders)
        if result is None:
            raise RuntimeError("Alpaca returned no order list; refusing to report a clean sweep")
        if isinstance(result, (list, tuple)):
            return list(result)
        for key in ("orders", "order"):
            value = _order_attr(result, key, None)
            if isinstance(value, (list, tuple)):
                return list(value)
        raise RuntimeError(
            f"Alpaca order list has an unrecognised shape ({type(result).__name__}); "
            "refusing to report a clean sweep"
        )

    async def working_order_ids(self) -> set[str]:
        """Ids of every working (open) order: broker ids and client order ids.

        Used before sizing an exit, to tell whether an earlier exit is still
        working (#121). The client order id is the canonical signal id, which
        names an order whose broker id was never persisted. Nested legs are
        included. Fails rather than returning an empty set it cannot vouch for.
        """
        client = await self._require_trading_client()
        ids: set[str] = set()
        for order in await self._list_open_orders(client, nested=True):
            for item in (order, *_order_legs(order)):
                for name in ("id", "client_order_id"):
                    order_id = _control_order_id(_order_attr(item, name))
                    if order_id is not None:
                        ids.add(order_id)
        return ids

    async def list_reconciliation_orders(self) -> list[BrokerOrderView]:
        """Working orders with client ids and position-protection marks (#303)."""
        client = await self._require_trading_client()
        orders = await self._list_open_orders(client, nested=True)
        protection_sides = await self._protection_sides_by_symbol()
        protected_ids = self._reconciliation_protection_ids(orders, protection_sides)
        views: list[BrokerOrderView] = []
        seen: set[str] = set()
        for order in orders:
            for item in (order, *_order_legs(order)):
                order_id = _control_order_id(_order_attr(item, "id"))
                client_order_id = _control_order_id(_order_attr(item, "client_order_id"))
                if order_id is None and client_order_id is None:
                    continue
                key = order_id or client_order_id or ""
                if not key or key in seen:
                    continue
                seen.add(key)
                views.append(
                    BrokerOrderView(
                        order_id=key,
                        client_order_id=str(client_order_id or ""),
                        symbol=_order_symbol(item),
                        side=_order_side(item),
                        qty=_order_remaining_qty(item),
                        order_type=_order_type(item),
                        protection=key in protected_ids,
                    )
                )
        return views

    async def get_order_state(self, order_id: str, *, client_order_id: str = "") -> str | None:
        """Working/terminal state of one order for reconciliation (#303).

        Tries the broker order id first, then the client order id (the
        persisted signal id). ``None`` - an error, a 404 or an unrecognised
        status - always fails closed: the reconciler keeps its finding.
        """
        client = await self._require_trading_client()
        candidates: list[str] = []
        for value in (order_id, client_order_id):
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)
        states = [
            await self._alpaca_order_state(client, candidate)
            for candidate in candidates
        ]
        if ORDER_STATE_WORKING in states:
            return ORDER_STATE_WORKING
        if ORDER_STATE_FILLED in states:
            return ORDER_STATE_FILLED
        if ORDER_STATE_TERMINAL in states:
            return ORDER_STATE_TERMINAL
        return None

    async def _alpaca_order_state(self, client: Any, order_id: str) -> str | None:
        order = None
        get_by_id = getattr(client, "get_order_by_id", None)
        if callable(get_by_id):
            try:
                order = await asyncio.to_thread(get_by_id, order_id)
            except Exception:  # except-kind: money-decision
                order = None
        if order is None:
            get_by_client = getattr(client, "get_order_by_client_id", None)
            if callable(get_by_client):
                try:
                    order = await asyncio.to_thread(get_by_client, order_id)
                except Exception:  # except-kind: money-decision
                    order = None
        if order is None:
            return None
        status = _order_status(order)
        if status == "filled":
            # The base contract distinguishes a fill from a dead order: a
            # filled close is not a terminal failure a caller may resubmit.
            return ORDER_STATE_FILLED
        if status in _ALPACA_ACCOUNTED_ORDER_STATUSES:
            return ORDER_STATE_TERMINAL
        if status in _ALPACA_WORKING_ORDER_STATUSES:
            return ORDER_STATE_WORKING
        return None

    def instrument_spec(self, symbol: str) -> InstrumentSpec:
        """Alpaca's grid: 9-decimal fractional shares; no known price tick
        or minimum quantity, so those fields stay ``None``."""
        return InstrumentSpec(
            qty_step=self.exit_qty_step(symbol),
            qty_tolerance=self.position_qty_tolerance(symbol),
        )

    def exit_qty_step(self, symbol: str) -> float:
        """Alpaca's smallest quantity step (9 decimals): what an exit is floored to."""
        return 1e-9

    def position_qty_tolerance(self, symbol: str) -> float:
        """Half of Alpaca's smallest quantity step (9 decimals, fractional shares).

        Ledger sums and the broker position agree to that step or not at all;
        half a step absorbs float summation noise without hiding a real share.
        """
        return 0.5e-9

    @staticmethod
    def _reconciliation_protection_ids(
        orders: list[Any], protection_side_by_symbol: dict[str, str]
    ) -> set[str]:
        """Ids of working orders that are position protection, not ledger orders.

        Deliberately narrower than the cancel sweep's ``_protection_order_ids``:
        the sweep spares *any* reduce-side order because a flatten follows it,
        but reconciliation must still match the orders the ledger expects -
        and this adapter's exits are market orders, so "reduces a position" alone
        cannot mean protection here. Protection is a bracket leg nested under a
        working parent, or a resting (non-market) reduce-side order such as an
        orphaned take-profit/stop leg. A working market exit stays matchable.
        """
        protected: set[str] = set()
        for order in orders:
            for leg in _order_legs(order):
                for attr in ("id", "client_order_id"):
                    leg_id = _control_order_id(_order_attr(leg, attr))
                    if leg_id is not None:
                        protected.add(leg_id)
            symbol = _order_symbol(order)
            expected_side = protection_side_by_symbol.get(symbol)
            raw_side = _order_attr(order, "side", "")
            side = str(getattr(raw_side, "value", raw_side) or "").strip().lower()
            if (
                expected_side
                and side == expected_side
                and _order_type(order) != "market"
            ):
                for attr in ("id", "client_order_id"):
                    order_id = _control_order_id(_order_attr(order, attr))
                    if order_id is not None:
                        protected.add(order_id)
        return protected

    @staticmethod
    def _protection_order_ids(
        orders: list[Any], protection_side_by_symbol: dict[str, str]
    ) -> set[str]:
        """Ids of orders that must survive the entry-cancel sweep.

        Two shapes mean "protection": a leg nested under a working parent, and
        an order whose side reduces an open position. The second covers the case
        where the parent has already filled and only the legs are returned.
        """
        protected: set[str] = set()
        for order in orders:
            for leg in _order_legs(order):
                leg_id = _control_order_id(_order_attr(leg, "id"))
                if leg_id is not None:
                    protected.add(leg_id)
            symbol = _order_symbol(order)
            expected_side = protection_side_by_symbol.get(symbol)
            raw_side = _order_attr(order, "side", "")
            side = str(getattr(raw_side, "value", raw_side) or "").strip().lower()
            if expected_side and side == expected_side:
                order_id = _control_order_id(_order_attr(order, "id"))
                if order_id is not None:
                    protected.add(order_id)
        return protected

    async def _protection_sides_by_symbol(self) -> dict[str, str]:
        """The side that would *reduce* each open position."""
        sides: dict[str, str] = {}
        for position in await self.get_positions():
            symbol = str(position.get("symbol") or "").strip().upper()
            qty = _position_qty(position)
            if not symbol or _is_flat(qty):
                continue
            sides[symbol] = "sell" if qty > 0 else "buy"
        return sides

    async def _cancel_one(self, client: Any, order_id: str) -> None:
        cancel = getattr(client, "cancel_order_by_id", None)
        if not callable(cancel):
            cancel = getattr(client, "cancel_order", None)
        if not callable(cancel):
            raise RuntimeError("Alpaca client cannot cancel an order by id")
        await asyncio.to_thread(cancel, order_id)

    async def cancel_open_orders(self) -> ControlOutcome:
        """Cancel exposure-opening orders; see :meth:`_cancel_open_orders_locked`."""
        async with self._order_book_lock():
            return await self._cancel_open_orders_locked()

    async def _cancel_open_orders_locked(self) -> ControlOutcome:
        """Cancel working orders that could open or extend exposure.

        SL/TP legs on a live position are deliberately left alone: the flatten
        that follows is the step that removes the position, and a failure there
        must not leave it naked. A refused cancel does not stop the rest, and
        every refusal/unreadable id is reported so a partial sweep cannot be
        mistaken for a complete one.
        """
        client = await self._require_trading_client()
        orders = await self._list_open_orders(client)
        protected = self._protection_order_ids(
            orders, await self._protection_sides_by_symbol()
        )
        completed = 0
        unidentified: list[str] = []
        failed: list[str] = []
        cancel_accepted: set[str] = set()
        for order in orders:
            order_id = _control_order_id(_order_attr(order, "id"))
            if order_id is None:
                unidentified.append(f"order:{_order_attr(order, 'id', None)!r}")
                continue
            if order_id in protected:
                continue
            # An order an earlier pass already cancelled is still pending_cancel. The
            # repeat cancel is kept (it costs nothing and may nudge a stuck cancel),
            # but a refusal of it is not a dropped cancel: the order is already on its
            # way out. The re-read below still decides - a settled order is gone, one
            # still pending_cancel is reported as such, anything else is a failure.
            was_pending_cancel = _order_status(order) == "pending_cancel"
            try:
                await self._cancel_one(client, order_id)
                cancel_accepted.add(order_id)
            except Exception as exc:  # except-kind: money-decision
                if was_pending_cancel:
                    cancel_accepted.add(order_id)
                    logger.info(
                        "Alpaca refused a repeat cancel of pending_cancel order %s: %s. "
                        "Verifying on re-read.",
                        order_id,
                        exc,
                    )
                    continue
                failed.append(f"{order_id}:{exc}")
                logger.warning(
                    "Alpaca refused to cancel order %s: %s. Continuing the sweep.",
                    order_id,
                    exc,
                )
                continue
            completed += 1

        # A cancel the broker accepted must actually disappear from the working
        # book. Re-reading also catches an order whose cancel was silently
        # dropped, which a count alone would report as done. Alpaca paper keeps
        # an accepted cancel listed as ``new`` for ~0.5-1.0 s (#569, #622), so the
        # book is re-read inside the shared settle bound
        # (``_reread_book_until_clear``) while any accepted cancel is still
        # listed under a status other than ``pending_cancel``, the same window
        # the flatten and ``cancel_orders`` verifies use. An order still listed
        # as ``new`` after the bound is a dropped cancel and stays ``failed``.
        def _unsettled(listing: list[Any]) -> list[Any]:
            return [
                order
                for order in listing
                if _control_order_id(_order_attr(order, "id")) in cancel_accepted
                and _order_status(order) != "pending_cancel"
            ]

        async def _read() -> list[Any]:
            return list(await self._list_open_orders(client))

        try:
            remaining, _settled = await _reread_book_until_clear(_read, _unsettled)
        except Exception as exc:  # except-kind: money-decision
            return ControlOutcome(
                completed=completed,
                unidentified=tuple(unidentified),
                failed=(*failed, f"verify:{exc}"),
            )
        # Alpaca keeps listing a cancel it accepted as ``pending_cancel`` until the
        # cancel settles, so that status on an id this sweep cancelled without error
        # is treated as an accepted request, not a dropped cancel. It is NOT proof
        # the order can no longer fill: a pending_cancel order may still execute in
        # a cancel/fill race. Those ids are returned in ``pending_cancel`` and the
        # daemon refuses to stamp a STOPPED deployment enforced while any remain
        # (fail closed); it retries until the re-read shows them cancelled or filled,
        # and the flatten handles a fill. Only ids this sweep cancelled count; an
        # order that was never ours to cancel and sits in ``pending_cancel`` is not
        # vouched for.
        def accepted_pending_cancel(order_id: str | None, order: Any) -> bool:
            return order_id in cancel_accepted and _order_status(order) == "pending_cancel"

        # `_control_order_id` returns ``str | None``, so the None case is filtered
        # in the comprehension (as in `pending_cancel` below) instead of being
        # discarded from the finished set, which the checker cannot model.
        still_working = {
            order_id
            for order in remaining
            if (order_id := _control_order_id(_order_attr(order, "id"))) is not None
            and order_id not in protected
            and not accepted_pending_cancel(order_id, order)
        }
        failed.extend(sorted(still_working))
        pending_cancel = sorted(
            {
                order_id
                for order in remaining
                if (order_id := _control_order_id(_order_attr(order, "id")))
                is not None
                and order_id not in protected
                and accepted_pending_cancel(order_id, order)
            }
        )
        return ControlOutcome(
            completed=completed,
            unidentified=tuple(unidentified),
            failed=tuple(failed),
            pending_cancel=tuple(pending_cancel),
        )

    async def cancel_orders(
        self, order_refs: Collection[str], *, symbol: str
    ) -> ControlOutcome:
        """Cancel the working orders ``order_refs`` names on ``symbol`` (#382).

        Matches a working order on its broker ``id`` or ``client_order_id``
        (the persisted signal id) and only when the order's symbol is
        ``symbol`` (in any of its spellings). A ref naming a working order on
        another symbol is reported ``unidentified``, never cancelled and never
        skipped silently (#642). Only top-level orders are considered - never nested
        bracket legs, which are position protection, not entries. The order
        book lock is held so the read and the cancels see one snapshot.
        """
        wanted_symbol = str(symbol or "").strip().upper()
        refs = {str(ref).strip() for ref in order_refs if str(ref or "").strip()}
        if not refs or not wanted_symbol:
            return ControlOutcome()
        # Compared on ``crypto_pair_key`` like every other book reader here
        # (``_book_symbol_matches``): crypto orders are listed as ``BTC/USD``
        # while the store says ``BTCUSD``, and an order listed without a
        # symbol is this symbol's, never "another" one.
        wanted_key = crypto_pair_key(wanted_symbol)
        async with self._order_book_lock():
            client = await self._require_trading_client()
            (
                named,
                executed,
                followed_up,
                failed,
            ) = await self._follow_up_unsettled_entry_cancels(
                client, wanted_symbol, refs
            )
            orders = await self._list_open_orders(client)
            completed = 0
            unidentified: list[str] = []
            cancel_accepted: set[str] = set()
            refs_by_order: dict[str, set[str]] = {}
            listed_by_id: dict[str, Any] = {}
            planned: set[str] = set()
            # Accepted cancels proven settled (cancelled, expired or filled);
            # the rest are followed up on the next call (#649).
            settled_ids: set[str] = set()
            # Entry parents whose fill this pass tried to re-protect and
            # placed nothing: handed to the follow-up's bounded retry.
            reprotect_failed: set[str] = set()
            for order in orders:
                order_id = _control_order_id(_order_attr(order, "id"))
                client_order_id = _control_order_id(
                    _order_attr(order, "client_order_id")
                )
                matched = (order_id is not None and order_id in refs) or (
                    client_order_id is not None and client_order_id in refs
                )
                if not matched:
                    continue
                if not _book_symbol_matches(_order_symbol(order), wanted_key):
                    # A ref naming a working order on ANOTHER symbol is a
                    # cross-symbol collision: it cannot be proven this
                    # cancel's to act on, and skipping it silently would let
                    # a still-working order rest while the outcome reads
                    # complete. Reported like cTrader's
                    # ``cancel_orders_by_symbol`` does (#642); its refs stay
                    # ``unmatched`` since they named nothing on ``symbol``.
                    unidentified.append(f"order:{order_id or client_order_id}")
                    continue
                order_refs = {
                    ref for ref in (order_id, client_order_id) if ref in refs
                }
                named |= order_refs
                if order_id is None:
                    unidentified.append(
                        f"order:{client_order_id or _order_attr(order, 'id', None)!r}"
                    )
                    continue
                if order_id in followed_up:
                    # Read terminal by id a moment ago and followed up there;
                    # the listing lags that read (#569). Planning it again
                    # would re-protect the same fill twice (#699 re-check).
                    continue
                refs_by_order[order_id] = order_refs
                listed_by_id[order_id] = order
                if _order_has_executed_qty(order):
                    # Partially filled before the cancel: acted on, but not a
                    # fill-less retirement (Opus bundle 131 D1).
                    executed |= order_refs
                reprotect_plan = await self._pending_partial_fill_plan(
                    client, order, wanted_symbol
                )
                try:
                    await self._cancel_one(client, order_id)
                except Exception as exc:  # except-kind: money-decision
                    failed.append(f"{order_id}:{exc}")
                    logger.warning(
                        "Alpaca refused to cancel named order %s: %s.",
                        order_id,
                        exc,
                    )
                    continue
                completed += 1
                cancel_accepted.add(order_id)
                if reprotect_plan is not None:
                    planned.add(order_id)
                    settled_plan = await self._settled_pending_fill_plan(
                        client, order, reprotect_plan, wanted_symbol
                    )
                    if settled_plan is not None and not (
                        self._entry_already_reprotected(order_id)
                    ):
                        if await self._place_pending_fill_protection(
                            client, settled_plan
                        ):
                            self._record_entry_reprotect(order_id)
                        else:
                            reprotect_failed.add(order_id)
            pending_cancel: list[str] = []
            if cancel_accepted:
                # Alpaca keeps an accepted cancel listed until it settles -
                # ``new`` on paper for ~0.5-1.0 s (#569), ``pending_cancel``
                # elsewhere - and such an order can still fill. Callers read a
                # ref that is neither outstanding nor ``unmatched`` as a
                # proven retirement, so the cancels are re-read inside the
                # shared settle bound (``_reread_book_until_clear``), and one
                # still listed afterwards is reported: ``pending_cancel`` when
                # it says so, otherwise ``failed`` (#562, Opus bundle 130 C3).
                def _still_listed(listing: list[Any]) -> list[Any]:
                    return [
                        item
                        for item in listing
                        if _control_order_id(_order_attr(item, "id"))
                        in cancel_accepted
                    ]

                async def _read() -> list[Any]:
                    return list(await self._list_open_orders(client))

                try:
                    remaining, _cleared = await _reread_book_until_clear(
                        _read, _still_listed
                    )
                except Exception as exc:  # except-kind: money-decision
                    failed.append(f"verify:{exc}")
                else:
                    listed: set[str] = set()
                    for item in _still_listed(remaining):
                        item_id = str(_control_order_id(_order_attr(item, "id")))
                        listed.add(item_id)
                        if _order_status(item) == "pending_cancel":
                            pending_cancel.append(item_id)
                        else:
                            failed.append(item_id)
                    # An order that left the listing either settled cancelled
                    # or FILLED instead - an accepted cancel can lose that
                    # race, and both vanish alike. Each is read by id (Opus
                    # bundle 131 D2, bundle 132 E2/E3):
                    #   * any executed quantity (``filled``, or a cancel that
                    #     settled after a partial fill) -> ``executed``;
                    #   * ``canceled``/``expired`` with nothing filled -> a
                    #     fill-less retirement;
                    #   * anything else with nothing filled may still be live
                    #     or was replaced -> ``pending_cancel`` when it says
                    #     so, otherwise ``failed``; an unreadable read too.
                    # Orders still listed are already reported above, so only
                    # the ones that left the listing are read by id.
                    for cleared_id in sorted(cancel_accepted - listed):
                        try:
                            settled = await asyncio.to_thread(
                                client.get_order_by_id, cleared_id
                            )
                        except Exception as exc:  # except-kind: money-decision
                            failed.append(f"verify:{cleared_id}:{exc}")
                            continue
                        settled_status = _order_status(settled)
                        if _order_has_executed_qty(settled) or (
                            settled_status == "filled"
                        ):
                            settled_ids.add(cleared_id)
                            executed |= refs_by_order.get(cleared_id, set())
                            if (
                                settled_status in {"canceled", "expired"}
                                and cleared_id not in planned
                                and not self._entry_already_reprotected(cleared_id)
                            ):
                                # It filled partly while the cancel was in
                                # flight and the cascade cancelled its legs:
                                # no pre-cancel plan covered it (Opus bundle
                                # 132 E2).
                                if await self._reprotect_fill_during_cancel(
                                    client,
                                    listed_by_id.get(cleared_id, settled),
                                    wanted_symbol,
                                ):
                                    self._record_entry_reprotect(cleared_id)
                                elif (
                                    _order_class_text(listed_by_id.get(cleared_id))
                                    in _ENTRY_ORDER_CLASSES
                                ):
                                    reprotect_failed.add(cleared_id)
                            continue
                        if settled_status in {"canceled", "expired"}:
                            settled_ids.add(cleared_id)
                            continue
                        if settled_status == "pending_cancel":
                            pending_cancel.append(cleared_id)
                        else:
                            failed.append(f"verify:{cleared_id}:{settled_status}")
            # Read before ``_remember_unsettled_entry_cancels`` drops every
            # handled id: a retry keeps counting toward the bound.
            prior_attempts = {
                order_id: entry.reprotect_attempts
                for order_id, entry in self._unsettled_entry_cancels.items()
                if order_id in reprotect_failed
            }
            self._remember_unsettled_entry_cancels(
                wanted_symbol,
                {
                    order_id: (listed_by_id[order_id], refs_by_order[order_id])
                    for order_id in sorted(cancel_accepted - settled_ids - planned)
                },
                handled=cancel_accepted,
            )
            for order_id in sorted(reprotect_failed):
                # A re-protection on the pre-cancel plan or the in-flight
                # route that placed nothing gets the same bounded retry and
                # outstanding report as the follow-up's own (#699 re-check).
                listed = listed_by_id[order_id]
                if (
                    order_id not in self._unsettled_entry_cancels
                    and len(self._unsettled_entry_cancels)
                    >= _UNSETTLED_ENTRY_CANCEL_LIMIT
                ):
                    logger.critical(
                        "ALERT: Alpaca re-protection of entry %s on %s placed "
                        "nothing, and %d entry cancels are already being "
                        "followed up; this one is not retried - the filled "
                        "shares may be unprotected",
                        order_id,
                        wanted_symbol,
                        len(self._unsettled_entry_cancels),
                        extra={
                            "data": {
                                "account_id": self.account_id,
                                "symbol": wanted_symbol,
                                "order_id": order_id,
                                "filled_qty": _order_attr(listed, "filled_qty", None),
                            }
                        },
                    )
                    continue
                attempts = prior_attempts.get(order_id, 0) + 1
                if attempts >= _REPROTECT_FOLLOW_UP_ATTEMPTS:
                    self._unsettled_entry_cancels.pop(order_id, None)
                    logger.critical(
                        "ALERT: Alpaca entry %s on %s filled during its cancel "
                        "and %d re-protection attempts placed nothing; giving "
                        "up - the filled shares may be unprotected",
                        order_id,
                        wanted_symbol,
                        attempts,
                        extra={
                            "data": {
                                "account_id": self.account_id,
                                "symbol": wanted_symbol,
                                "order_id": order_id,
                                "filled_qty": _order_attr(listed, "filled_qty", None),
                            }
                        },
                    )
                    continue
                self._unsettled_entry_cancels[order_id] = _UnsettledEntryCancel(
                    symbol=wanted_symbol,
                    order=listed,
                    refs=frozenset(refs_by_order[order_id]),
                    reprotect_attempts=attempts,
                )
                failed.append(f"reprotect:{order_id}")
                logger.warning(
                    "Alpaca re-protection of entry %s on %s placed nothing "
                    "(attempt %d of %d); retried on the next cancel pass",
                    order_id,
                    wanted_symbol,
                    attempts,
                    _REPROTECT_FOLLOW_UP_ATTEMPTS,
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "symbol": wanted_symbol,
                            "order_id": order_id,
                            "filled_qty": _order_attr(listed, "filled_qty", None),
                        }
                    },
                )
        return ControlOutcome(
            completed=completed,
            unidentified=tuple(unidentified),
            failed=tuple(failed),
            pending_cancel=tuple(sorted(pending_cancel)),
            unmatched=tuple(sorted(refs - named)),
            executed=tuple(sorted(executed)),
        )

    def _remember_unsettled_entry_cancels(
        self,
        symbol: str,
        unsettled: Mapping[str, tuple[Any, set[str]]],
        *,
        handled: Collection[str],
    ) -> None:
        """Remember accepted entry-parent cancels that have not settled (#649).

        Only bracket/OTO parents: their cancel cascades onto the legs that
        protect a fill, so a partial fill that lands after the settle bound
        is unprotected. A parent with a pre-cancel re-protection plan is
        left to that plan's own stuck-parent alert; one whose re-protection
        (on any route) placed nothing is remembered by ``cancel_orders``
        itself for the follow-up's bounded retry.

        ``handled`` is every order this pass cancelled again. Each one is
        dropped from memory first: this pass already settled it, re-protected
        it or planned for it. Only the ones in ``unsettled`` are put back, so
        a later pass never follows up (and re-protects) a fill twice (#699
        verify F1). A newly stuck cancel is named at ERROR so an operator can
        tie a later bare position to it. A repeat on a later pass logs at
        WARNING, so the per-tick retry does not bury the alert channel.
        """
        previously = {
            order_id
            for order_id in handled
            if self._unsettled_entry_cancels.pop(order_id, None) is not None
        }
        for order_id, (order, order_refs) in unsettled.items():
            if _order_class_text(order) not in _ENTRY_ORDER_CLASSES:
                continue
            if (
                order_id not in previously
                and len(self._unsettled_entry_cancels)
                >= _UNSETTLED_ENTRY_CANCEL_LIMIT
            ):
                # Leak guard only: a stuck cancel is rare. Past the cap the
                # cancel is still reported outstanding to its caller, which
                # retries it, but it is no longer followed up by id.
                logger.error(
                    "Alpaca entry cancel %s on %s did not settle, and %d "
                    "unsettled entry cancels are already being followed up; "
                    "this one is not - check its position's stop by hand",
                    order_id,
                    symbol,
                    len(self._unsettled_entry_cancels),
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "symbol": symbol,
                            "order_id": order_id,
                        }
                    },
                )
                continue
            self._unsettled_entry_cancels[order_id] = _UnsettledEntryCancel(
                symbol=symbol, order=order, refs=frozenset(order_refs)
            )
            logger.log(
                logging.WARNING if order_id in previously else logging.ERROR,
                "Alpaca entry cancel %s on %s did not settle inside the verify "
                "bound; a fill that lands before it settles loses its bracket "
                "stop. The next cancel pass on %s re-reads it and re-protects "
                "such a fill",
                order_id,
                symbol,
                symbol,
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "symbol": symbol,
                        "order_id": order_id,
                    }
                },
            )

    def _entry_already_reprotected(self, order_id: str) -> bool:
        """Whether entry parent ``order_id``'s fill was already re-protected.

        A parent's fill gets at most one completed re-protection per process.
        The follow-up, the pre-cancel plan and the in-flight branch can each
        see the same settled parent, because the open listing lags the by-id
        read (#569). A second full-size OCO over one fill would be refused
        for reserved quantity, or would over-reduce (#699 re-check). Only a
        COMPLETED placement is recorded (``_record_entry_reprotect``). An
        attempt that placed nothing leaves the parent open to the next
        route or pass.
        """
        if order_id not in self._reprotected_entry_parents:
            return False
        logger.warning(
            "Alpaca entry %s was already re-protected; not placing a "
            "second OCO over the same fill",
            order_id,
            extra={"data": {"account_id": self.account_id, "order_id": order_id}},
        )
        return True

    def _record_entry_reprotect(self, order_id: str) -> None:
        """Record a completed re-protection of ``order_id`` (bounded, oldest out)."""
        self._reprotected_entry_parents[order_id] = None
        while len(self._reprotected_entry_parents) > _UNSETTLED_ENTRY_CANCEL_LIMIT:
            del self._reprotected_entry_parents[
                next(iter(self._reprotected_entry_parents))
            ]

    async def _follow_up_unsettled_entry_cancels(
        self, client: Any, symbol: str, refs: set[str]
    ) -> tuple[set[str], set[str], set[str], list[str]]:
        """Settle the remembered entry cancels on ``symbol``.

        Returns ``(named, executed, followed_up, failed)``. ``followed_up``
        holds the ids this follow-up owns: the rest of the pass must not
        handle them again, even while the open listing still shows them.
        ``failed`` names a re-protection that placed nothing. That parent stays
        remembered and is retried on the next pass, up to
        ``_REPROTECT_FOLLOW_UP_ATTEMPTS`` tries, so the caller's outcome stays
        outstanding instead of reading complete over a bare fill.

        Each remembered parent is read by id. One still working stays
        remembered. One that settled ``canceled``/``expired`` with executed
        quantity filled in the race and its legs were cancelled with it: it
        is re-protected through ``_reprotect_fill_during_cancel`` (which
        alerts CRITICAL when it cannot be). ``filled`` kept its live bracket
        legs, and fill-less ``canceled``/``expired`` is a plain retirement.
        The refs of a settled parent that this call was handed are returned
        as named - and as executed when it filled - so a retry reports them
        the way the first call would have, never as "already gone". Any
        other terminal status (``replaced``, ``rejected``, ``done_for_day``)
        cannot be followed and is an ERROR; its refs stay unmatched.
        """
        named: set[str] = set()
        executed: set[str] = set()
        followed_up: set[str] = set()
        failed: list[str] = []
        for order_id, pending in list(self._unsettled_entry_cancels.items()):
            if pending.symbol != symbol:
                continue
            try:
                settled = await asyncio.to_thread(client.get_order_by_id, order_id)
            except Exception as exc:  # except-kind: money-decision
                logger.warning(
                    "Alpaca unsettled entry cancel %s on %s is still "
                    "unreadable (%s); retried on the next cancel pass",
                    order_id,
                    symbol,
                    exc,
                )
                continue
            status = _order_status(settled)
            if status not in _TERMINAL_ORDER_STATUSES:
                continue
            del self._unsettled_entry_cancels[order_id]
            order_refs = set(pending.refs & refs)
            if status in {"filled", "canceled", "expired"}:
                # Followed up here: the rest of the pass must not handle it
                # again. An unfollowable status is left to the pass, which
                # re-cancels and reports it if it is still listed.
                followed_up.add(order_id)
            if status == "filled":
                named |= order_refs
                executed |= order_refs
                continue
            if status in {"canceled", "expired"}:
                named |= order_refs
                if not _order_has_executed_qty(settled):
                    continue
                executed |= order_refs
                if self._entry_already_reprotected(order_id):
                    continue
                if await self._reprotect_fill_during_cancel(
                    client, pending.order, symbol
                ):
                    self._record_entry_reprotect(order_id)
                    continue
                attempts = pending.reprotect_attempts + 1
                if attempts < _REPROTECT_FOLLOW_UP_ATTEMPTS:
                    # Placed nothing (a failed position read, a refused
                    # submit): retried on the next pass, and reported so the
                    # caller keeps retrying (#699 re-check).
                    self._unsettled_entry_cancels[order_id] = pending._replace(
                        reprotect_attempts=attempts
                    )
                    failed.append(f"reprotect:{order_id}")
                    logger.warning(
                        "Alpaca re-protection of entry %s on %s placed nothing "
                        "(attempt %d of %d); retried on the next cancel pass",
                        order_id,
                        symbol,
                        attempts,
                        _REPROTECT_FOLLOW_UP_ATTEMPTS,
                        extra={
                            "data": {
                                "account_id": self.account_id,
                                "symbol": symbol,
                                "order_id": order_id,
                                "filled_qty": _order_attr(settled, "filled_qty", None),
                            }
                        },
                    )
                    continue
                logger.critical(
                    "ALERT: Alpaca entry %s on %s filled during its cancel and "
                    "%d re-protection attempts placed nothing; giving up - "
                    "the filled shares may be unprotected",
                    order_id,
                    symbol,
                    attempts,
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "symbol": symbol,
                            "order_id": order_id,
                            "filled_qty": _order_attr(settled, "filled_qty", None),
                        }
                    },
                )
                continue
            logger.error(
                "Alpaca unsettled entry cancel %s on %s settled %s; whether "
                "its shares are protected cannot be followed up - check the "
                "position's stop",
                order_id,
                symbol,
                status,
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "symbol": symbol,
                        "order_id": order_id,
                        "status": status,
                    }
                },
            )
        return named, executed, followed_up, failed

    @staticmethod
    def _partial_entry_filled_qty(order: Any, symbol: str) -> float | None:
        """The whole-share quantity a partial entry fill protects, or ``None``.

        ``None`` covers every "nothing to re-protect" case: not a readable
        positive ``filled_qty``, or a fill below one whole share (OCO/GTC
        legs reject fractional quantities). An unreadable ``filled_qty`` only
        warns - the protective-stop scan still alerts on the canceled leg.
        """
        raw_filled = _order_attr(order, "filled_qty", None)
        try:
            filled = parse_optional(raw_filled)
        except MoneyParseError:
            logger.warning(
                "Alpaca named-order cancel: filled_qty of order %s is "
                "unreadable; re-protection for its partial fill cannot be "
                "sized",
                _control_order_id(_order_attr(order, "id")),
                extra={"data": {"symbol": symbol, "filled_qty": raw_filled}},
            )
            return None
        if filled is None or filled <= 0:
            return None
        qty = _floor_to_whole_shares(filled)
        if qty < 1.0:
            logger.critical(
                "ALERT: Alpaca pending entry on %s filled %s shares - below "
                "one whole share, so the cancel's re-protection cannot be "
                "sized; the position may be unprotected",
                symbol,
                filled,
                extra={
                    "data": {
                        "symbol": symbol,
                        "order_id": _control_order_id(_order_attr(order, "id")),
                        "filled_qty": filled,
                    }
                },
            )
            return None
        return qty

    @staticmethod
    def _entry_signal_id_from_client_order_id(client_order_id: str | None) -> str | None:
        """The client order id when it is a signal UUID, else ``None``."""
        if client_order_id is None:
            return None
        try:
            UUID(client_order_id)
        except (AttributeError, TypeError, ValueError):
            return None
        return client_order_id

    async def _pending_partial_fill_plan(
        self, client: Any, order: Any, symbol: str
    ) -> dict[str, Any] | None:
        """The re-protection plan for a partially filled entry parent, or ``None``.

        Alpaca cascades a bracket/OTO parent cancel onto its legs, so a
        pending LIMIT entry cancelled after a partial fill leaves the filled
        shares with no stop or take-profit (#562). The plan carries exactly
        the filled quantity and the leg levels recorded on the parent, and is
        built BEFORE the cancel so the nested leg fetch still sees the order.
        ``None`` for every order that is not a partially filled entry parent:
        an unfilled pending protects no shares and must place nothing.
        """
        if _order_class_text(order) not in _ENTRY_ORDER_CLASSES:
            return None
        qty = self._partial_entry_filled_qty(order, symbol)
        if qty is None:
            return None
        parent_side = _order_side(order)
        if parent_side not in {"buy", "sell"}:
            return None
        detail = await self._order_with_nested_legs(client, order)
        stop_levels: list[float | None] = []
        stop_limit_levels: list[float | None] = []
        take_profit_levels: list[float | None] = []
        for leg in _order_legs(detail):
            leg_type = _order_type(leg)
            if "stop" in leg_type:
                stop_levels.append(
                    _positive_finite(_order_attr(leg, "stop_price", None))
                )
                if "limit" in leg_type:
                    stop_limit_levels.append(
                        _positive_finite(_order_attr(leg, "limit_price", None))
                    )
            elif leg_type == "limit":
                take_profit_levels.append(
                    _positive_finite(_order_attr(leg, "limit_price", None))
                )
        plan: dict[str, Any] = {
            "symbol": symbol,
            "side": "sell" if parent_side == "buy" else "buy",
            "qty": qty,
            "stop_price": _single_level(stop_levels),
            "stop_limit_price": _single_level(stop_limit_levels),
            "take_profit_price": _single_level(take_profit_levels),
            "entry_signal_id": self._entry_signal_id_from_client_order_id(
                _control_order_id(_order_attr(order, "client_order_id"))
            ),
        }
        if plan["stop_price"] is None:
            logger.critical(
                "ALERT: Alpaca pending entry on %s cannot be re-protected - "
                "no readable stop level on its bracket legs; the filled "
                "shares may be left without a stop",
                symbol,
                extra={
                    "data": {
                        "symbol": symbol,
                        "order_id": _control_order_id(_order_attr(order, "id")),
                        "filled_qty": _order_attr(order, "filled_qty", None),
                    }
                },
            )
        return plan

    async def _reprotect_fill_during_cancel(
        self, client: Any, order: Any, symbol: str
    ) -> bool:
        """Re-protect a parent that filled partly WHILE its cancel was in flight.

        The pre-cancel listing showed it fill-less, so ``cancel_orders`` built
        no plan; the cancel then cascaded onto its bracket legs and the shares
        filled in the race are unprotected (Opus bundle 132 E2). The plan is
        built from the settled parent read by id - the legs stay readable on a
        terminal order - and placed through the same settle-and-size path as a
        pre-cancel plan. A plan that cannot be built is a CRITICAL alert.
        ``True`` when an OCO was placed in full or no matching position is
        left to protect (``_place_pending_fill_protection``).
        """
        settled_source = await self._settled_parent_order(
            client, _control_order_id(_order_attr(order, "id"))
        )
        plan = (
            await self._pending_partial_fill_plan(client, settled_source, symbol)
            if settled_source is not None
            else None
        )
        if plan is None:
            if _order_class_text(order) not in _ENTRY_ORDER_CLASSES:
                return False
            logger.critical(
                "ALERT: Alpaca pending entry on %s filled partly while its "
                "cancel was in flight and cannot be re-protected; the filled "
                "shares may be unprotected",
                symbol,
                extra={
                    "data": {
                        "symbol": symbol,
                        "order_id": _control_order_id(_order_attr(order, "id")),
                    }
                },
            )
            return False
        settled_plan = await self._settled_pending_fill_plan(
            client, order, plan, symbol
        )
        if settled_plan is None:
            return False
        return await self._place_pending_fill_protection(client, settled_plan)

    async def _settled_parent_order(self, client: Any, order_id: Any) -> Any | None:
        """The cancelled parent re-read by id once it reads terminal.

        Up to ``_CANCEL_VERIFY_ATTEMPTS`` reads
        ``_CANCEL_VERIFY_INTERVAL_SECONDS`` apart - the same settle budget
        the working-book re-read uses (#569). ``None`` when the id or the
        client read is unavailable, every read fails, or no read ever
        reaches a terminal status.
        """
        get_by_id = getattr(client, "get_order_by_id", None)
        if order_id is None or not callable(get_by_id):
            return None
        for attempt in range(_CANCEL_VERIFY_ATTEMPTS):
            try:
                fresh = await asyncio.to_thread(get_by_id, order_id)
            except Exception as exc:  # except-kind: money-decision
                logger.info(
                    "Alpaca pending-entry re-protection: order %s re-read "
                    "failed while waiting for its cancel to settle: %r",
                    order_id,
                    exc,
                )
            else:
                if _order_status(fresh) in _TERMINAL_ORDER_STATUSES:
                    return fresh
            if attempt + 1 < _CANCEL_VERIFY_ATTEMPTS:
                await asyncio.sleep(_CANCEL_VERIFY_INTERVAL_SECONDS)
        return None

    async def _settled_pending_fill_plan(
        self,
        client: Any,
        order: Any,
        plan: dict[str, Any],
        symbol: str,
    ) -> dict[str, Any] | None:
        """``plan`` resized to the cancelled parent's FINAL filled quantity.

        The plan's quantity was read from the ``status=open`` listing BEFORE
        the cancel, and Alpaca's cancel is asynchronous: a resting LIMIT that
        is already partially filling can fill further while ``pending_cancel``
        is in flight. The parent is re-read by id until it reads terminal -
        up to ``_CANCEL_VERIFY_ATTEMPTS`` reads
        ``_CANCEL_VERIFY_INTERVAL_SECONDS`` apart, the same settle budget the
        working-book re-read uses (#569) - and the OCO is sized from the final
        ``filled_qty``. A parent that never reads terminal, or whose final
        fill cannot be read, is a CRITICAL alert and NO order is placed:
        guessing a size would leave the difference silently naked (#562
        review). ``None`` also covers a settled parent that reports no fills.
        """
        order_id = _control_order_id(_order_attr(order, "id"))
        fresh = await self._settled_parent_order(client, order_id)
        if fresh is None:
            logger.critical(
                "ALERT: Alpaca pending entry on %s was cancelled but its "
                "final fill could not be confirmed - the cancel never "
                "settled to a terminal status; the filled shares may be "
                "unprotected",
                symbol,
                extra={"data": {"symbol": symbol, "order_id": order_id}},
            )
            return None
        settled_status = _order_status(fresh)
        if settled_status == "filled":
            # The cancel lost the race to a full fill: a parent that settles
            # ``filled`` keeps its bracket legs, which activate and protect the
            # whole position. Re-protecting on top would place a second
            # full-size reducing OCO (#562 review).
            logger.info(
                "Alpaca pending-entry re-protection skipped for %s: the parent "
                "settled filled, so its bracket legs stay in force",
                symbol,
                extra={"data": {"symbol": symbol, "order_id": order_id}},
            )
            return None
        if settled_status not in {"canceled", "expired"}:
            # Any other terminal status after our cancel is unexpected; the
            # legs' state is unknown, so neither guess a re-protection nor
            # stay quiet.
            logger.critical(
                "ALERT: Alpaca pending entry on %s settled %s after its cancel; "
                "the bracket legs' state is unknown and the filled shares may "
                "be unprotected",
                symbol,
                settled_status,
                extra={
                    "data": {
                        "symbol": symbol,
                        "order_id": order_id,
                        "status": settled_status,
                    }
                },
            )
            return None
        try:
            filled = parse_optional(_order_attr(fresh, "filled_qty", None))
        except MoneyParseError:
            filled = None
        if filled is None:
            logger.critical(
                "ALERT: Alpaca pending entry on %s was cancelled but its "
                "final filled_qty could not be read; the filled shares may "
                "be unprotected",
                symbol,
                extra={
                    "data": {
                        "symbol": symbol,
                        "order_id": order_id,
                        "filled_qty": _order_attr(fresh, "filled_qty", None),
                    }
                },
            )
            return None
        if filled <= 0:
            logger.info(
                "Alpaca pending-entry re-protection skipped for %s: the "
                "settled parent reports no fills",
                symbol,
                extra={"data": {"symbol": symbol, "order_id": order_id}},
            )
            return None
        qty = _floor_to_whole_shares(filled)
        if qty < 1.0:
            logger.critical(
                "ALERT: Alpaca pending entry on %s settled with a final fill "
                "of %s shares - below one whole share, so no re-protection "
                "can be sized; the position may be unprotected",
                symbol,
                filled,
                extra={
                    "data": {
                        "symbol": symbol,
                        "order_id": order_id,
                        "filled_qty": filled,
                    }
                },
            )
            return None
        if not await self._settled_pending_legs(client, fresh, order_id, symbol):
            return None
        return {**plan, "qty": qty}

    async def _settled_pending_legs(
        self, client: Any, parent: Any, order_id: Any, symbol: str
    ) -> bool:
        """Whether every bracket leg of the settled parent reads gone.

        The parent's cancel cascades onto its legs asynchronously, so a
        parent that already reads ``canceled`` can still list ``held`` or
        ``pending_cancel`` legs - and a leg that can still work can still
        fill, which would overlap the re-protection OCO. The parent is
        re-read nested, up to the same ``_CANCEL_VERIFY_ATTEMPTS`` /
        ``_CANCEL_VERIFY_INTERVAL_SECONDS`` settle budget
        ``_settled_parent_order`` uses. ``False`` - after a CRITICAL alert -
        when the legs never all read terminal or cannot be read at all: the
        caller then places nothing rather than guess at protection that may
        still be live (#562 review).

        "Gone" is the sweeps' boundary, ``_SWEEP_GONE_LEG_STATUSES``, not
        ``_TERMINAL_ORDER_STATUSES``: a ``done_for_day`` leg resumes with the
        next session and would sit beside the re-protection OCO as a second
        reducing stop over the same shares (#606, Opus bundle 129 B3).
        """
        for attempt in range(_CANCEL_VERIFY_ATTEMPTS):
            detail = await self._order_with_nested_legs(client, parent)
            legs = _order_legs(detail)
            if legs and all(
                _order_status(leg) in _SWEEP_GONE_LEG_STATUSES for leg in legs
            ):
                return True
            if attempt + 1 < _CANCEL_VERIFY_ATTEMPTS:
                await asyncio.sleep(_CANCEL_VERIFY_INTERVAL_SECONDS)
        logger.critical(
            "ALERT: Alpaca pending entry on %s was cancelled but its bracket "
            "legs never read terminal; the filled shares may be unprotected",
            symbol,
            extra={"data": {"symbol": symbol, "order_id": order_id}},
        )
        return False

    async def _order_with_nested_legs(self, client: Any, order: Any) -> Any:
        """``order`` re-read with its legs nested, or ``order`` itself.

        The open-orders listing ``cancel_orders`` matches against does not
        carry a working parent's legs, so the SL/TP levels are re-read by id
        with ``GetOrderByIdRequest(nested=True)`` - the same fetch shape
        ``_fetch_parent_order_with_legs`` uses. Any failure degrades to the
        listed order: its own attributes still carry what the listing saw.
        """
        order_id = _control_order_id(_order_attr(order, "id"))
        get_by_id = getattr(client, "get_order_by_id", None)
        if order_id is None or not callable(get_by_id):
            return order
        nested_filter = _nested_order_by_id_filter()
        if nested_filter is not None:
            try:
                return await asyncio.to_thread(
                    client.get_order_by_id,
                    order_id,
                    nested_filter,
                )
            except TypeError:
                # A client double (or older alpaca-py) without the filter:
                # the flat fetch below still answers.
                pass
            except Exception as exc:  # except-kind: money-decision
                logger.warning(
                    "Alpaca nested order re-read failed for %s; re-protection "
                    "levels fall back to the listed order: %r",
                    order_id,
                    exc,
                )
                return order
        try:
            return await asyncio.to_thread(client.get_order_by_id, order_id)
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca order re-read failed for %s; re-protection levels "
                "fall back to the listed order: %r",
                order_id,
                exc,
            )
            return order

    async def _place_pending_fill_protection(
        self, client: Any, plan: Mapping[str, Any]
    ) -> bool:
        """Place the recorded SL/TP for a cancelled pending entry's fills.

        Runs after the parent cancel has been accepted: the filled quantity
        becomes one ``oco`` order at the bracket's own levels through the
        same ``_place_exit_protection`` path a partial exit uses, so the
        ``-reprotect`` client order id attributes its fills to the entry
        signal exactly like the bracket legs did. The broker position is
        re-read first - a fill already closed out protects nothing. A
        failure is a CRITICAL alert inside ``_place_exit_protection``; the
        position is left for the flatten/kill-switch path, never silently
        unprotected. ``True`` when the OCO was placed in full, or when no
        matching position is left to protect.
        """
        symbol = str(plan["symbol"])
        side = str(plan["side"])
        try:
            position_qty = await self._symbol_position_qty(symbol)
        except Exception as exc:  # except-kind: money-decision
            logger.critical(
                "ALERT: Alpaca pending-entry re-protection for %s could not "
                "re-read the position; the filled shares may be unprotected",
                symbol,
                extra={"data": {"symbol": symbol, "error": repr(exc)}},
            )
            return False
        if position_qty is None or (position_qty > 0) != (side == "sell"):
            logger.warning(
                "Alpaca pending-entry re-protection skipped for %s: the "
                "broker reports no matching open position for the %s filled "
                "shares",
                symbol,
                plan.get("qty"),
                extra={
                    "data": {
                        "symbol": symbol,
                        "position_qty": position_qty,
                        "filled_qty": plan.get("qty"),
                    }
                },
            )
            # Nothing left open to protect: done, not a failure to retry.
            return True
        # The settled fill can exceed the position the broker reports now
        # (a partial close landed while the cancel settled): never size the
        # OCO past what is actually open, or it would sell into a short.
        qty = _floor_to_whole_shares(min(float(plan["qty"]), abs(position_qty)))
        if qty < 1.0:
            logger.critical(
                "ALERT: Alpaca pending-entry re-protection for %s cannot be "
                "sized - the open position is below one whole share; the "
                "filled shares may be unprotected",
                symbol,
                extra={
                    "data": {
                        "symbol": symbol,
                        "position_qty": position_qty,
                        "filled_qty": plan["qty"],
                    }
                },
            )
            return False
        return await self._place_exit_protection(
            client,
            plan,
            qty=qty,
            signal_id=None,
            reason="pending entry partial-fill cancel",
        )

    @staticmethod
    def _best_stop_price(orders: list[Any], symbol: str) -> float | None:
        """The stop price to restore if a close is refused; see ``_best_stop``."""
        return AlpacaLiveAdapter._best_stop(orders, symbol)[0]

    @staticmethod
    def _best_stop(orders: list[Any], symbol: str) -> tuple[float | None, str | None]:
        """The stop to restore if a close is refused: ``(price, side)``.

        ``price`` is the first usable stop price in the book, protective or
        not (the long-standing ``_best_stop_price`` choice).

        ``side`` is the side of the position the book's stops protect (a sell
        stop protects a long), for when that position cannot be read (#692).
        It is only a gate on a carried level - the restore itself is sided from
        the live position - so it is reported only when it is unambiguous:
        every usable stop in the book agrees on one side, and none of them is
        an entry parent's own trigger (a stop-entry bracket/OTO, which opens
        exposure on the other side). Anything else is ``None``, and the level
        stays unsided, loud and never placed.

        A nested ``stop_loss`` on an entry bracket/OTO parent reduces the
        parent's fill, so its side is the opposite of the parent's. On any
        other parent (an exit OCO) it is the parent's side.

        A nested stop leg is checked too, because a bracket's stop is sometimes
        only visible there. The book is already scoped to *symbol* by the
        caller, and a held leg placed on it through its parent carries no
        symbol of its own - so an empty top-level symbol is this symbol's
        order, not another symbol's. The comparison runs on
        ``crypto_pair_key``: the book spells a crypto order ``BTC/USD`` while
        *symbol* is the pair key ``BTCUSD``, and a raw-name compare would skip
        the very stop this reads.
        """
        wanted_key = crypto_pair_key(symbol)
        first_price: float | None = None
        sides: set[str | None] = set()
        for order in orders:
            if not _book_symbol_matches(_order_symbol(order), wanted_key):
                continue
            for candidate in (order, *_order_legs(order)):
                candidate_symbol = _order_symbol(candidate)
                if not _book_symbol_matches(candidate_symbol, wanted_key):
                    continue
                is_entry_parent = (
                    candidate is order
                    and _order_class_text(order) in _ENTRY_ORDER_CLASSES
                )
                price = _usable_stop_price(candidate)
                if price is not None and price > 0:
                    if first_price is None:
                        first_price = price
                    # An entry parent's own stop is a trigger, not protection.
                    sides.add(None if is_entry_parent else _stop_side_text(candidate))
                    continue
                nested = _order_attr(candidate, "stop_loss", None)
                nested_price = _usable_stop_price(nested)
                if nested_price is not None and nested_price > 0:
                    if first_price is None:
                        first_price = nested_price
                    parent_side = _stop_side_text(candidate)
                    if parent_side is not None and is_entry_parent:
                        parent_side = {"buy": "sell", "sell": "buy"}[parent_side]
                    sides.add(parent_side)
        side = next(iter(sides)) if len(sides) == 1 else None
        return first_price, side

    def _load_stop_order_types(self) -> tuple[Any, Any, Any]:
        try:
            from alpaca.trading.enums import OrderSide, TimeInForce
            from alpaca.trading.requests import StopOrderRequest
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "alpaca-py is required for AlpacaLiveAdapter. Install package 'alpaca-py'."
            ) from exc
        return OrderSide, TimeInForce, StopOrderRequest

    @staticmethod
    def _has_working_stop(
        orders: list[Any],
        symbol: str,
        side: str,
        *,
        ignore: Collection[str] = (),
    ) -> bool:
        """Whether a stop that actually protects this position is still working.

        The side matters. A buy stop on a long is an entry for a different intent,
        not a protection: treating it as one after the position's own sell stop was
        cancelled reports the position as protected while it is naked. Only a stop
        on the reducing side counts, and a bracket's leg counts only if that leg
        itself is on the reducing side. The book is already scoped to *symbol*
        by the caller, and a held leg placed on it through its parent carries no
        symbol of its own - so an empty top-level symbol is this symbol's order,
        not another symbol's. The comparison runs on ``crypto_pair_key``, the
        same spelling reconciliation ``_working_book_on_symbol`` applies.

        ``ignore`` names orders whose cancel was already accepted (#621): such
        an order can still be listed while the cancel settles, but it is on its
        way out and protects nothing. A leg counts as ignored when its own id
        or its parent's id is named, because cancelling a bracket's parent
        takes its legs with it.
        """
        wanted = "buy" if str(side).strip().lower() == "buy" else "sell"
        wanted_key = crypto_pair_key(symbol)
        ignored = set(ignore)
        for order in orders:
            if not _book_symbol_matches(_order_symbol(order), wanted_key):
                continue
            if _control_order_id(_order_attr(order, "id")) in ignored:
                continue
            for candidate in (order, *_order_legs(order)):
                if _control_order_id(
                    _order_attr(candidate, "id")
                ) not in ignored and _is_reducing_stop(candidate, wanted_key, wanted):
                    return True
        return False

    async def _live_position(self, symbol: str) -> _LivePosition:
        """The broker's position on *symbol* as it stands right now.

        Only a *readable, zero* quantity counts as flat, and only a readable,
        non-zero one counts as a position to size a stop from. A listing that
        cannot be read, or a row whose quantity cannot be read, says "unknown"
        and is reported as such (logged, and neither flat nor sized): a restore
        that skipped on evidence it does not have would leave a live position
        naked, and one that guessed a quantity would sell a position that is no
        longer there.
        """
        try:
            positions = await self.get_positions()
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Could not re-read positions before restoring a stop; the restore "
                "is not sized from a position nobody could read",
                extra={"data": {"symbol": symbol, "error": repr(exc)}},
            )
            return _LivePosition(flat=False)
        for position in positions:
            if str(position.get("symbol") or "").strip().upper() != symbol:
                continue
            if position.get("qty_unparseable"):
                return _LivePosition(flat=False)
            qty = _position_qty(position)
            if _is_flat(qty):
                return _LivePosition(flat=True)
            return _LivePosition(
                flat=False, stop_qty=abs(qty), stop_side="sell" if qty > 0 else "buy"
            )
        return _LivePosition(flat=True)

    async def _restore_stop(
        self,
        client: Any,
        symbol: str,
        stop_price: float | None,
        *,
        settling: Collection[str] = (),
    ) -> bool:
        """Put a stop back on a position whose close was refused.

        The protections were cancelled to unblock the close, so a refusal would
        otherwise leave the position naked. Restoring the stop the strategy had
        is the only acceptable outcome short of a fill; failing to do so is
        logged at CRITICAL because it means live unprotected exposure.

        Returns whether the position is protected afterwards, which is also true
        when a stop still works at the broker or the position is already flat.
        Re-submitting next to a working stop would leave two stops on one
        position, and the second becomes an orphan the moment the first fills -
        an orphaned sell-stop opens a short. The same rule covers a working book
        nobody could re-read: it cannot show that no stop works, so the restore is
        refused rather than guessed, and the position is unprotected until the
        next enforcement retry.

        The stop is sized and sided from the position as the broker reports it
        *now*, not from the snapshot the flatten started from: the leg that was
        cancelled to unblock the close can have filled on its way out, and a stop
        sized from the old quantity oversells what is left - into a short when it
        triggers. A position the broker will not report is not sized either: the
        restore refuses and says so rather than placing an order for a quantity
        nobody read.

        ``settling`` names the orders the caller just cancelled (#621). Alpaca
        keeps an accepted cancel listed as ``new``/``pending_cancel`` until it
        settles, so such a stop can still look like it works. It is not
        counted as protection: the restore returns False so the caller reports
        ``NO-STOP-RESTORED``. It does not place a second stop next to it
        either, because the cancel can still lose a race with a fill and two
        stops on one position leave an orphan. The next enforcement retry
        restores the stop once the cancel has settled.
        """
        live = await self._live_position(symbol)
        # The position may already be flat: the stop that was cancelled to unblock the
        # close can have been the thing that closed it (a cancel accepted and then the
        # stop filling, or a race with the fill). Restoring a stop onto a flat position
        # then creates the orphan this file's sweeps exist to remove - a triggered
        # sell-stop with nothing to sell opens a short.
        if live.flat:
            logger.warning(
                "Not restoring a stop: the broker reports the position flat",
                extra={"data": {"symbol": symbol}},
            )
            return True
        if live.stop_qty is None or live.stop_side is None:
            logger.critical(
                "Cannot restore a stop: the broker's live position could not be read, "
                "so the position is unprotected until the next retry",
                extra={"data": {"symbol": symbol}},
            )
            return False
        try:
            working = await self._working_book_on_symbol(client, symbol)
        except Exception as exc:  # except-kind: money-decision
            # Not restoring is the bounded failure. The re-read is what proves no stop
            # still works, and a book nobody could read proves nothing - the held-leg
            # lookup inside it is paged, so it is also the part that can fail. Restoring
            # anyway would place a second stop beside whatever the broker kept: two
            # stops reduce a position twice, and the extra one is an orphan the moment
            # the first fills. The position is then unprotected until the next
            # enforcement retry, which is the same state every other refusal below
            # reports - and the sweep takes no unbounded risk.
            logger.critical(
                "Not restoring a stop: the working book could not be re-read, so it "
                "cannot be shown that no stop still works",
                extra={"data": {"symbol": symbol, "error": repr(exc)}},
            )
            return False
        if self._has_working_stop(working, symbol, live.stop_side, ignore=settling):
            logger.warning(
                "Not restoring a stop: one still works at the broker",
                extra={"data": {"symbol": symbol}},
            )
            return True
        if settling and self._has_working_stop(working, symbol, live.stop_side):
            logger.critical(
                "Not restoring a stop yet: the only stop still listed is one this "
                "flatten cancelled and its cancel has not settled, so the position "
                "may be unprotected; the restore is retried on the next flatten",
                extra={"data": {"symbol": symbol, "settling": sorted(settling)}},
            )
            return False
        if stop_price is None:
            logger.critical(
                "Cannot restore a stop: the cancelled orders carried no stop price, "
                "so the position is unprotected until the next retry",
                extra={"data": {"symbol": symbol, "qty": live.stop_qty}},
            )
            return False
        try:
            order_side, time_in_force, stop_request_cls = self._load_stop_order_types()
            request = stop_request_cls(
                symbol=symbol,
                qty=live.stop_qty,
                side=order_side.SELL
                if live.stop_side == "sell"
                else order_side.BUY,
                # GTC: a DAY stop expires at the close and the refused close
                # would leave the position naked overnight (2026-11-25 soak).
                time_in_force=time_in_force.GTC,
                stop_price=stop_price,
            )
            await asyncio.to_thread(client.submit_order, order_data=request)
        except Exception as exc:  # except-kind: money-decision
            logger.critical(
                "Failed to restore a stop on a position whose close was refused; "
                "the position is unprotected",
                extra={
                    "data": {
                        "symbol": symbol,
                        "qty": live.stop_qty,
                        "stop_price": stop_price,
                        "error": repr(exc),
                    }
                },
            )
            return False
        logger.warning(
            "Restored a stop after the broker refused to close the position",
            extra={
                "data": {
                    "symbol": symbol,
                    "qty": live.stop_qty,
                    "stop_price": stop_price,
                }
            },
        )
        return True

    async def _abandon_flatten(
        self,
        client: Any,
        symbol: str,
        stop_price: float | None,
        reason: str,
        *,
        cancelled: Collection[str],
        stop_side: str | None = None,
    ) -> str:
        """Report why a flatten stopped, restoring the stop if one was removed.

        Once a protection has been cancelled the position is unprotected, so
        every early exit after that point has to put a stop back before the
        failure is reported. ``cancelled`` names the orders this flatten
        cancelled; any of them still listed is not counted as a working stop.

        A restore that is refused is remembered (``_pending_stop_restores``)
        with the stop price and the cancelled ids, and every later abandoned
        flatten of the symbol retries it (#621): by then the cancelled stop has
        usually left the book, so this attempt would otherwise see nothing it
        removed and nothing to restore at.

        The entry is stored durably (#686) with the side of the position the
        stop was cut from. It is dropped when the position is now on the other
        side, and a level stored without a side is never placed - it is
        reported ``NO-STOP-RESTORED`` with a CRITICAL. ``stop_side`` is the
        side of the stop this flatten cancelled: when the position cannot be
        read, it still says which position the level protected, so the entry
        is stored sided (#692). Only a level with neither is stored unsided.
        """
        await self._load_pending_stop_restores()
        key = _flatten_marker_key(symbol)
        carried = self._pending_stop_restores.get(key)
        if not cancelled and carried is None:
            return reason
        carried, live_side = await self._side_checked_carry(symbol, key, carried)
        if not cancelled and carried is None:
            return reason
        stop_price, settling, unsided_level = _merge_carried_restore(
            symbol, carried, stop_price, frozenset(cancelled)
        )
        if await self._restore_stop(client, symbol, stop_price, settling=settling):
            await self._drop_pending_stop_restore(key)
            return reason
        if stop_price is None and unsided_level is not None:
            # Still only the unsided level: store it unsided again, so no later
            # attempt takes the side of whatever position is open then.
            restore = _PendingStopRestore(unsided_level, settling, None)
        else:
            if live_side is None and carried is not None:
                live_side = carried.stop_side
            if live_side is None:
                live_side = (await self._live_position(symbol)).stop_side
            if live_side is None and stop_price is not None:
                # The position is unreadable, but the stop this flatten
                # cancelled names the side it protected (#692).
                live_side = stop_side
            restore = _PendingStopRestore(stop_price, settling, live_side)
        self._pending_stop_restores[key] = restore
        await self._persist_pending_stop_restores(put=(key,))
        return f"{reason};NO-STOP-RESTORED"

    async def _side_checked_carry(
        self, symbol: str, key: str, carried: _PendingStopRestore | None
    ) -> tuple[_PendingStopRestore | None, str | None]:
        """The carried restore if it still belongs to the open position, and the live side read.

        A sided entry whose position is now on the other side was closed and
        reopened since the stop was cut: its level would sit on the wrong side
        of the market and fill at once, so the entry is dropped. An unsided or
        missing entry is returned as is, with no position read.
        """
        if carried is None or carried.stop_side is None:
            return carried, None
        live_side = (await self._live_position(symbol)).stop_side
        if live_side is None or live_side == carried.stop_side:
            return carried, live_side
        logger.warning(
            "Dropping a pending stop restore: the position is now on the other side",
            extra={
                "data": {
                    "symbol": symbol,
                    "carried_stop_side": carried.stop_side,
                    "live_stop_side": live_side,
                }
            },
        )
        await self._drop_pending_stop_restore(key)
        return None, live_side

    async def _load_pending_stop_restores(self) -> None:
        """Read the durable pending restores back once per adapter (#686).

        An unreadable store is logged and retried on the next call. A write
        before then is still safe: ``_persist_pending_stop_restores`` merges
        only its own keys into the stored row, so it can never overwrite
        entries an earlier process stored (#692).
        """
        if self._pending_stop_restores_loaded:
            return
        if not self.account_id:
            # No account id, no durable row to name: in-memory only.
            self._pending_stop_restores_loaded = True
            return
        try:
            state = await asyncio.to_thread(
                get_live_adapter_state,
                self.account_id,
                _PENDING_STOP_RESTORE_STATE_KEY,
            )
        except Exception as exc:  # except-kind: money-decision
            logger.critical(
                "Pending stop restores could not be read back; a stop a flatten "
                "removed before a restart is not restored until they can be",
                extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
            )
            return
        raw_restores = state.get("restores") if isinstance(state, dict) else None
        if raw_restores is not None and not isinstance(raw_restores, dict):
            # Not the shape this file writes. Raising here would escape into
            # close_all_positions and leave the account unflattenable for as long
            # as the row stays corrupt; ignoring it loudly keeps flattens working.
            logger.critical(
                "Ignoring an unreadable pending stop restore row; a stop a flatten "
                "removed before a restart may not be restored",
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "type": type(raw_restores).__name__,
                    }
                },
            )
            raw_restores = None
        for key, raw in (raw_restores or {}).items():
            restore = _parse_pending_stop_restore(raw)
            if restore is None:
                logger.critical(
                    "Ignoring an unreadable pending stop restore; the position may "
                    "be unprotected",
                    extra={"data": {"account_id": self.account_id, "key": key}},
                )
                continue
            # An entry this process already made is newer than the stored one.
            self._pending_stop_restores.setdefault(str(key), restore)
        self._pending_stop_restores_loaded = True

    async def _persist_pending_stop_restores(
        self,
        *,
        put: Collection[str] = (),
        drop: Mapping[str, _PendingStopRestore] | None = None,
    ) -> bool:
        """Merge this adapter's changes into ``live_adapter_state`` (#686, #692).

        Only the named keys are touched, inside one ``BEGIN IMMEDIATE``
        transaction (``update_live_adapter_state``); every other stored entry is
        kept as read there. So an adapter rebuilt beside this one, an old daemon
        draining while a new one starts, or the stale sweep running outside
        ``_order_book_lock`` can no longer drop each other's entries, and a
        stale in-memory copy of an entry another writer dropped is never
        written back.

        * ``put`` writes the key's in-memory entry. In-memory wins over a
          different stored value (the issue's rule), but the overwrite is
          logged: it replaces another writer's protection level.
        * ``drop`` maps each key to the entry this adapter is dropping, and the
          key is deleted only while the row still holds that entry
          (compare-and-delete): a fresh entry another adapter stored for the
          same key in the meantime survives, and is learned instead.

        Entries the row holds that this adapter did not know are learned from
        the written value. Returns whether the write landed.

        Runs on the caller's lock (``_order_book_lock``, and for a kill-switch
        flatten also ``account_order_placement``): the SQLite write lock waits
        up to its 30 s busy timeout under contention, which then extends that
        lock's hold beyond the verify window ``_order_book_lock`` budgets.
        """
        if not self.account_id:
            return True
        puts = {
            key: _pending_stop_restore_row(restore)
            for key in put
            if (restore := self._pending_stop_restores.get(key)) is not None
        }
        drops = {key: value for key, value in (drop or {}).items() if key not in puts}
        if not puts and not drops:
            return True
        overwritten: list[str] = []

        def _merge(current: dict[str, Any] | None) -> dict[str, Any]:
            overwritten.clear()
            stored = current.get("restores") if isinstance(current, dict) else None
            # A row this file did not write (not a dict) was already reported
            # by the load and is replaced rather than merged into.
            merged = dict(stored) if isinstance(stored, dict) else {}
            for key, expected in drops.items():
                if key in merged and _parse_pending_stop_restore(merged[key]) == expected:
                    merged.pop(key)
            for key, row in puts.items():
                if key in merged and merged[key] != row:
                    overwritten.append(key)
            merged.update(puts)
            return {**(current or {}), "restores": merged}

        try:
            written = await asyncio.to_thread(
                update_live_adapter_state,
                self.account_id,
                _PENDING_STOP_RESTORE_STATE_KEY,
                _merge,
            )
        except Exception as exc:  # except-kind: money-decision
            logger.critical(
                "Pending stop restores could not be persisted; a daemon restart "
                "now forgets a position whose stop was not put back",
                extra={"data": {"account_id": self.account_id, "error": repr(exc)}},
            )
            return False
        if overwritten:
            logger.warning(
                "Pending stop restore replaced a different stored entry for the "
                "same symbol (another adapter wrote it); this adapter's level wins",
                extra={"data": {"account_id": self.account_id, "keys": sorted(overwritten)}},
            )
        for key, raw in (written.get("restores") or {}).items():
            if key in self._pending_stop_restores:
                continue
            restore = _parse_pending_stop_restore(raw)
            if restore is not None:
                self._pending_stop_restores[str(key)] = restore
        return True

    async def _drop_pending_stop_restore(self, key: str) -> None:
        """Forget the pending restore for *key*, durably."""
        await self._drop_pending_stop_restores((key,))

    async def _drop_pending_stop_restores(self, keys: Collection[str]) -> None:
        """Forget the pending restores for *keys* with one durable write.

        A failed write puts the entries back in memory, so memory never claims
        a drop the durable row did not take.
        """
        await self._load_pending_stop_restores()
        dropped = {
            key: restore
            for key in keys
            if (restore := self._pending_stop_restores.pop(key, None)) is not None
        }
        if dropped and not await self._persist_pending_stop_restores(drop=dropped):
            for key, restore in dropped.items():
                self._pending_stop_restores.setdefault(key, restore)

    async def _flatten_symbol(
        self,
        client: Any,
        symbol: str,
        *,
        position_qty: float | None = None,
        skip_close: bool = False,
    ) -> str | None:
        """Flatten one symbol; see :meth:`_flatten_symbol_locked`."""
        async with self._order_book_lock():
            return await self._flatten_symbol_locked(
                client, symbol, position_qty=position_qty, skip_close=skip_close
            )

    async def _disarm_symbol_orders(
        self, client: Any, symbol: str
    ) -> tuple[str | None, float | None, frozenset[str], str | None]:
        """Cancel this symbol's working orders, confirm the book is clear.

        Returns ``(problem, stop_price, cancelled, stop_side)``; ``stop_side``
        is the side of the stop ``stop_price`` was read from (#692). ``problem`` is
        ``None`` when nothing rests on the symbol afterwards and a short
        reason when it does; ``stop_price`` is the best stop the cancelled
        book had, so the caller can restore it if its close fails; and
        ``cancelled`` names the orders whose cancel was accepted. A non-empty
        set says a protection was cancelled, which is what
        makes restoring it the caller's job - an unprotected position must
        never be left behind by a sweep that failed next.

        The cancel is not optional. Alpaca reserves the quantity of every
        reducing-side order - a bracket's stop leg included, even though only the
        filled parent lists it - so `close_position` is refused with "insufficient
        qty available" while the SL/TP legs are still working. That is the one
        place where "keep the protections until the flatten succeeds" cannot
        hold - the protections are exactly what blocks the flatten.

        Nothing here is sized from the position the flatten was handed: every
        decision - which orders still rest, and the quantity and side a restored
        stop needs - is read back from the broker, because the leg that fills on
        its way out is exactly the case this sweep has to survive.
        """
        on_symbol = await self._working_book_on_symbol(client, symbol)
        stop_price, stop_side = self._best_stop(on_symbol, symbol)

        cancelled: set[str] = set()
        for order in on_symbol:
            order_id = _control_order_id(_order_attr(order, "id"))
            if order_id is None:
                return (
                    f"unreadable-order:{_order_attr(order, 'id', None)!r}",
                    stop_price,
                    frozenset(cancelled),
                    stop_side,
                )
            try:
                await self._cancel_one(client, order_id)
            except Exception as exc:  # except-kind: money-decision
                # The broker's OCO may already have removed this leg with the
                # sibling just cancelled. A refused cancel of an order that is no
                # longer resting is not a dropped cancel; treating it as one
                # would fail - and restore a stop on - every bracket flatten.
                if await self._cancel_already_gone(client, order_id):
                    cancelled.add(order_id)
                    continue
                return (
                    f"cancel:{order_id}:{exc}",
                    stop_price,
                    frozenset(cancelled),
                    stop_side,
                )
            cancelled.add(order_id)

        # A cancel the broker accepted but did not apply still reserves the
        # quantity, and the close would then be refused. Confirm by re-read,
        # held legs included: a stop leg the broker kept listing is exactly what
        # must stop this flatten from closing a position it did not dis-arm.
        # Alpaca paper keeps an accepted cancel listed for ~0.5-1.0 s (#569),
        # so the book is re-read within a bounded window before the flatten
        # gives up; only what still rests after it abandons the flatten.
        try:
            remaining_orders, _cleared = await _reread_book_until_clear(
                lambda: self._working_book_on_symbol(client, symbol),
                lambda orders: bool(orders),
            )
        except Exception as exc:  # except-kind: money-decision
            return f"verify:{exc}", stop_price, frozenset(cancelled), stop_side
        still_working = [
            _control_order_id(_order_attr(order, "id"))
            for order in remaining_orders
        ]
        if still_working:
            return (
                "orders-still-working:"
                + ",".join(str(order_id) for order_id in still_working),
                stop_price,
                frozenset(cancelled),
                stop_side,
            )
        return None, stop_price, frozenset(cancelled), stop_side

    async def _flatten_symbol_locked(
        self,
        client: Any,
        symbol: str,
        *,
        position_qty: float | None = None,
        skip_close: bool = False,
    ) -> str | None:
        """Close this symbol's position once :meth:`_disarm_symbol_orders` cleared it.

        Returns ``None`` on success, or the reason the flatten was abandoned -
        which is also the reason a stopped stop is restored: the disarm disarms
        the flatten's blocking legs and nothing else, and the position it was
        protecting is about to be closed. ``skip_close`` stops before the close
        for a symbol the caller verified has no position: the sweep's job was
        the order cancel alone, and ``close_position`` on a flat symbol would
        only report a failure that can never resolve.
        """
        problem, stop_price, cancelled, stop_side = await self._disarm_symbol_orders(
            client, symbol
        )
        if problem is not None:
            return await self._abandon_flatten(
                client,
                symbol,
                stop_price,
                problem,
                cancelled=cancelled,
                stop_side=stop_side,
            )

        # ``skip_close`` is the flat-symbol half of ``flatten_symbols``: the
        # caller verified no position is open, so the sweep's job was the
        # order cancel alone - ``close_position`` on a flat symbol would
        # only report a failure that can never resolve. A position that
        # opens in the read-to-cancel window is still caught by
        # ``flatten_symbols``' closing re-read.
        if skip_close:
            # The caller verified the symbol flat: nothing is left to protect.
            await self._drop_pending_stop_restore(_flatten_marker_key(symbol))
            return None

        # Mark the flatten in flight BEFORE the submit: the stream runs on
        # its own loop and can deliver this order's fill before the HTTP
        # response hands back the broker order id ``_remember_flatten_order``
        # needs, and the unattributed-fill path consults this marker (#350
        # review). The reducing side is recorded so an unrelated same-symbol
        # fill cannot borrow the attribution.
        reducing_side = None
        if position_qty is not None and not _is_flat(position_qty):
            reducing_side = "sell" if position_qty > 0 else "buy"
        self._flatten_in_flight[_flatten_marker_key(symbol)] = (
            time.monotonic(),
            reducing_side,
        )
        try:
            close_order = await asyncio.to_thread(client.close_position, symbol)
        except Exception as exc:  # except-kind: money-decision
            return await self._abandon_flatten(
                client,
                symbol,
                stop_price,
                f"close:{exc}",
                cancelled=cancelled,
                stop_side=stop_side,
            )
        self._remember_flatten_order(close_order, symbol=symbol)
        # The close was accepted: the position is on its way out, and a stop
        # restored next to it would be an orphan once the close fills.
        await self._drop_pending_stop_restore(_flatten_marker_key(symbol))
        # The marker is deliberately NOT popped here: the stream may have
        # checked ``_flatten_order_ids`` (miss) and be about to consult the
        # marker on its own thread; it expires by TTL instead.
        return None

    def _remember_flatten_order(self, order: Any, *, symbol: str) -> None:
        """Remember a ``close_position`` order's broker id for fill attribution.

        alpaca-py's ``close_position`` accepts no client order id, so the
        fill arrives with a broker-generated UUID that names no signal and
        would raise the unattributed-fill ERROR. Remembering the returned
        order's id under ``_order_book_lock`` lets ``_on_trade_update``
        classify the fill as a flatten instead (#350 review). Bounded: the
        oldest ids are evicted past ``_FLATTEN_ORDER_ID_LIMIT``.
        """
        order_id = _control_order_id(_order_attr(order, "id"))
        if order_id is None:
            logger.warning(
                "Alpaca flatten of %s returned no readable order id; its "
                "fill will alert as unattributed",
                symbol,
                extra={"data": {"account_id": self.account_id, "symbol": symbol}},
            )
            return
        self._flatten_order_ids.pop(order_id, None)
        self._flatten_order_ids[order_id] = None
        while len(self._flatten_order_ids) > _FLATTEN_ORDER_ID_LIMIT:
            self._flatten_order_ids.pop(next(iter(self._flatten_order_ids)))

    async def close_all_positions(self) -> ControlOutcome:
        """Flatten every open position, one symbol at a time.

        `close_all_positions(cancel_orders=False)` cannot do this job: it does
        not cancel the reducing-side legs, Alpaca reserves their quantity, and
        the close is refused - so a stopped deployment with a working SL/TP
        would never actually flatten. Each symbol is therefore handled on its
        own: cancel its working orders, confirm by bounded re-read (Alpaca
        paper lists an accepted cancel for ~0.5-1.0 s, #569), close, and
        restore a stop if the close is refused. The account is then verified
        flat by the same bounded re-read: an accepted close's market order has
        not filled yet on the first position read (#591).
        """
        client = await self._require_trading_client()
        positions = [
            position
            for position in await self.get_positions()
            if not _is_flat(_position_qty(position))
        ]
        # A pending restore (#621) belongs to the position it was carried for.
        # A symbol the broker now reports flat - the settling stop can itself
        # have filled and closed it - has nothing left to protect, and keeping
        # the entry would put its old stop level on a later, unrelated position.
        open_keys = {
            _flatten_marker_key(str(position.get("symbol") or ""))
            for position in positions
        }
        await self._load_pending_stop_restores()
        await self._drop_pending_stop_restores(
            [key for key in self._pending_stop_restores if key not in open_keys]
        )
        if not positions:
            return ControlOutcome(completed=0)

        failed: list[str] = []
        for position in positions:
            symbol = str(position.get("symbol") or "").strip().upper()
            qty = _position_qty(position)
            if not symbol or _is_flat(qty):
                continue
            problem = await self._flatten_symbol(client, symbol, position_qty=qty)
            if problem is not None:
                failed.append(f"{symbol}:{problem}")

        # The broker's acknowledgement is not proof the account is flat - and
        # neither is one immediate re-read: the market close Alpaca accepts
        # has not filled yet when it runs, so the just-closed symbol is still
        # listed for ~3 s (#591, same window as the cancel verifies, #569).
        # Re-read within that bounded window before reporting a symbol as
        # remaining; a position still open after it keeps the deployment
        # unenforced.
        async def _read_positions() -> list[Any]:
            return await self.get_positions()

        def _position_still_open(positions: list[Any]) -> bool:
            return any(
                not _is_flat(_position_qty(position)) for position in positions
            )

        remaining_positions, _cleared = await _reread_book_until_clear(
            _read_positions, _position_still_open
        )
        remaining = [
            position
            for position in remaining_positions
            if not _is_flat(_position_qty(position))
        ]
        for position in remaining:
            symbol = str(position.get("symbol") or "?")
            if not any(item.startswith(f"{symbol}:") for item in failed):
                failed.append(symbol)
        return ControlOutcome(
            completed=len(positions) - len(remaining),
            failed=tuple(failed),
        )

    async def flatten_symbols(self, symbols: Collection[str]) -> ControlOutcome:
        """Flatten only the named symbols; see :meth:`BaseLiveAdapter.flatten_symbols`.

        Each wanted symbol gets the same cancel-then-close treatment
        :meth:`close_all_positions` gives every symbol, scoped by name: a
        symbol with an open position runs :meth:`_flatten_symbol` (whose
        cancel-then-close-then-restore dance the bracket legs require), and
        a verified-flat symbol runs it with ``skip_close`` so its resting
        orders - including orphaned protections - are still cancelled
        without a ``close_position`` call that could only fail. The broker's
        acknowledgement is not proof: a wanted symbol still holding a
        position or a working order after the pass is reported ``failed``.
        """
        client = await self._require_trading_client()
        # ``crypto_pair_key`` form throughout: a caller naming the stored
        # signal spelling ``BTC/USD`` must reach the broker spelling
        # ``BTCUSD`` the book and the working orders are read by, or the
        # disarm reads an empty book and cancels nothing while the sweep
        # still reports complete.
        wanted = {
            crypto_pair_key(symbol)
            for symbol in symbols
            if str(symbol or "").strip()
        }
        if not wanted:
            return ControlOutcome()

        qty_by_key = await self._position_qty_on_symbols(wanted)

        failed: list[str] = []
        flattened_symbols = 0
        for symbol in sorted(wanted):
            problem = await self._flatten_symbol(
                client,
                symbol,
                position_qty=qty_by_key.get(symbol),
                skip_close=symbol not in qty_by_key,
            )
            if problem is not None:
                failed.append(f"{symbol}:{problem}")
            else:
                flattened_symbols += 1

        # The broker's acknowledgement is not proof the symbols are flat or
        # clear: the re-read reports a wanted symbol still holding a position
        # or a working order, which keeps the deployment unenforced.
        failed.extend(await self._still_holding_symbols(client, wanted, failed))
        return ControlOutcome(
            completed=flattened_symbols,
            failed=tuple(failed),
        )

    async def _position_qty_on_symbols(
        self, wanted: Collection[str]
    ) -> dict[str, float]:
        """The non-flat position quantity per wanted symbol, or no entry.

        Read once before any cancel: the per-symbol flatten sizes its close
        from the quantity it is handed, so a read taken mid-sweep is a
        quantity that no longer exists. A symbol with no open position is
        absent from the result, which is how ``flatten_symbols`` knows to skip
        the close on it. ``_is_flat`` and not the presence of the row decides:
        a broker that reports a zero-quantity position is flat, and closing
        it would only report a failure that can never resolve.
        """
        # ``crypto_pair_key`` on both sides: a stored signal spells a crypto
        # pair ``BTC/USD`` while the broker reports ``BTCUSD``, so comparing
        # the raw names would miss the very position the sweep must close -
        # and a missed position is one whose close is skipped.
        wanted_keys = {crypto_pair_key(symbol) for symbol in wanted}
        qty_by_key: dict[str, float] = {}
        for position in await self.get_positions():
            symbol = str(position.get("symbol") or "").strip().upper()
            key = crypto_pair_key(symbol)
            qty = _position_qty(position)
            if key in wanted_keys and not _is_flat(qty):
                qty_by_key[key] = qty
        return qty_by_key

    async def _still_holding_symbols(
        self, client: Any, wanted: Collection[str], failed: Collection[str]
    ) -> list[str]:
        """Wanted symbols still holding a position or a working order.

        The broker's acknowledgement of a cancel or a close is not proof
        either landed, so re-read the positions and each wanted symbol's
        working book (held legs included, exactly as the per-symbol flatten
        resolves them) and name every symbol still holding either. Alpaca
        paper keeps an accepted cancel listed for ~0.5-1.0 s (#569), which is
        why an order that can still trigger is caught here rather than
        stamped over. A symbol this pass already reported a problem for is
        skipped, so one symbol is never reported twice.

        The position read is the same bounded re-read the order verifies
        use: an accepted close's market order has not filled when the first
        position read runs, so a just-closed symbol is still listed for ~3 s
        on paper (#591) - one immediate read reports ``still-open`` on every
        pass and the stamp waits a whole extra tick.
        """
        still_holding: list[str] = []
        # Same ``crypto_pair_key`` comparison ``_position_qty_on_symbols``
        # reads positions with: a held position the sweep did not close must
        # be reported even when the broker spells its symbol differently from
        # the signal that opened it.
        wanted_keys = {crypto_pair_key(symbol) for symbol in wanted}

        async def _read_positions() -> list[Any]:
            return await self.get_positions()

        def _wanted_position_still_open(positions: list[Any]) -> bool:
            return any(
                crypto_pair_key(str(position.get("symbol") or "")) in wanted_keys
                and not _is_flat(_position_qty(position))
                for position in positions
            )

        position_rows, _cleared = await _reread_book_until_clear(
            _read_positions, _wanted_position_still_open
        )
        remaining_keys = {
            crypto_pair_key(str(position.get("symbol") or ""))
            for position in position_rows
            if crypto_pair_key(str(position.get("symbol") or "")) in wanted_keys
            and not _is_flat(_position_qty(position))
        }
        for symbol in sorted(wanted):
            if any(item.startswith(f"{symbol}:") for item in failed):
                continue
            if crypto_pair_key(symbol) in remaining_keys:
                still_holding.append(symbol)
                continue
            try:
                still_working = await self._working_book_on_symbol(client, symbol)
            except Exception as exc:  # except-kind: money-decision
                still_holding.append(f"{symbol}:verify-orders:{exc}")
                continue
            if still_working:
                still_holding.append(f"{symbol}:orders-still-working")
        return still_holding

    async def cancel_orphaned_protections(self) -> ControlOutcome:
        """Cancel orders on flat symbols; see :meth:`_cancel_orphaned_protections_locked`."""
        async with self._order_book_lock():
            return await self._cancel_orphaned_protections_locked()

    async def _cancel_orphaned_protections_locked(self) -> ControlOutcome:
        """Cancel working orders left on symbols with no open position.

        Called after a successful flatten, when every symbol is flat: what
        remains are the SL/TP legs detached from the positions they protected.
        An order on a symbol that still has a position is never touched, so this
        cannot disarm a live position - and a leg's symbol is read from the
        parent it rests under when the leg itself carries none, because an empty
        symbol would read as "no position" and cancel a live position's stop.
        An order whose symbol neither it nor its parent names is never
        cancelled: it is reported ``unidentified``
        (``leg:``/``order:<id>:unresolved-symbol``) and the sweep stays
        incomplete (#633). A bracket's held stop leg is in scope
        (#245): it is absent from every ``status=open`` listing, so a sweep that
        only read those would leave exactly the leg that can still trigger - and
        a triggered sell-stop with nothing to sell opens a short.

        The legs are looked up account-wide. A bracket's take profit names the symbol a
        `held` stop leg rests on, but an OTO entry - which the adapter submits for an
        unbounded take profit - has a stop leg and no take-profit sibling, so the symbols
        the open listing names are not enough. The lookup's 20-page budget bounds the
        history it reads, and it is the one caller that passes ``symbols=None``: these
        helpers have no default scope, so no caller can reach one by omission.

        The cancels are then verified by re-reading the book, as the flatten verifies
        its own - within the same bounded window, because Alpaca paper keeps an
        accepted cancel listed for ~0.5-1.0 s (#569). The broker's acknowledgement
        is not proof the leg is gone either way: Alpaca
        keeps a cancel it accepted listed as ``pending_cancel`` until it settles - a leg
        that can still fill. Everything this sweep cancelled that is still resting is
        reported as a failure, so the sweep is incomplete and the daemon keeps the
        deployment unenforced instead of stamping it stopped over a leg that can still
        open a short.
        """
        client = await self._require_trading_client()
        open_orders = await self._list_open_orders(client)
        # Both sides are read on ``crypto_pair_key``: the broker spells a
        # crypto order ``BTC/USD`` while the position is ``BTCUSD``, so a
        # raw-name compare would read the order as orphaned and cancel the
        # stop protecting a live position.
        open_symbol_keys = {
            crypto_pair_key(str(position.get("symbol") or "").strip().upper())
            for position in await self.get_positions()
            if not _is_flat(_position_qty(position))
        }
        legs = await self._list_resting_legs(client, symbols=None)
        # A bracket leg can arrive without its own symbol, and an empty one reads as
        # "no position on this symbol": the sweep would then cancel the stop leg of a
        # live position, which is the one thing this sweep promises never to do. The
        # parent the leg rests under is what names the symbol, so the leg's symbol is
        # resolved from it before anything is cancelled.
        leg_symbols = {
            leg_id: _order_symbol(resting.leg) or _order_symbol(resting.parent)
            for resting in legs
            if (leg_id := _control_order_id(_order_attr(resting.leg, "id"))) is not None
        }
        orders = self._merge_held_legs(open_orders, legs)
        completed = 0
        unidentified: list[str] = []
        failed: list[str] = []
        cancelled: list[str] = []
        cancelled_symbols: dict[str, str] = {}
        for order in orders:
            order_id = _control_order_id(_order_attr(order, "id"))
            if order_id is None:
                unidentified.append(f"order:{_order_attr(order, 'id', None)!r}")
                continue
            symbol = _order_symbol(order) or leg_symbols.get(order_id, "")
            if not symbol:
                # Neither the order nor the parent it rests under names a
                # symbol, so nothing proves it is not a live position's stop -
                # and since #590 this account-wide sweep runs while other
                # deployments hold positions. Fail closed: leave it resting
                # and keep the sweep incomplete (#633).
                kind = "leg" if order_id in leg_symbols else "order"
                unidentified.append(f"{kind}:{order_id}:unresolved-symbol")
                continue
            if crypto_pair_key(symbol) in open_symbol_keys:
                continue
            try:
                await self._cancel_one(client, order_id)
            except Exception as exc:  # except-kind: money-decision
                # The broker's OCO may already have removed this leg with the
                # sibling just cancelled; a refusal for an order that is no
                # longer resting is not a failure the daemon must retry forever.
                if await self._cancel_already_gone(client, order_id):
                    continue
                failed.append(f"{order_id}:{exc}")
                continue
            cancelled.append(order_id)
            cancelled_symbols[order_id] = symbol
            completed += 1
        if cancelled:
            # A held leg is only ever visible under its filled parent, so the
            # verification has to read the whole working book, not the open
            # listing: the one order this sweep exists to remove is the one the
            # open listing cannot show.
            #
            # Scoped to the symbols this sweep actually cancelled rather than read
            # account-wide a second time: the daemon runs this sweep every sync tick
            # and retries while it is incomplete, so two 20-page account-wide scans
            # per pass is what turns a long history into a rate limit, and a rate
            # limit fails the sweep closed - the retry then pays the same price. A
            # leg is found under the filled parent of its own symbol, so those
            # symbols are enough. Every cancelled id has one: an order whose
            # symbol could not be resolved is never cancelled (#633).
            #
            # The bound is the symbols, not the count of cancels: one symbol can
            # carry several cancels - both legs of an orphaned bracket, or two
            # brackets on one symbol - and counting ids instead of the symbols they
            # sit on would widen the scope on exactly the ordinary bracket sweep.
            verify_symbols: set[str] | None = set(cancelled_symbols.values())
            cancelled_ids = set(cancelled)

            def _cancelled_still_resting(orders: list[Any]) -> bool:
                resting_ids = {
                    _control_order_id(_order_attr(order, "id")) for order in orders
                }
                resting_ids.discard(None)
                return bool(resting_ids & cancelled_ids)

            # Same bounded re-read as the flatten's verify: an accepted cancel
            # stays listed on Alpaca paper for ~0.5-1.0 s (#569), so one
            # immediate re-read reports legs that are already on their way out.
            try:
                remaining, cleared = await _reread_book_until_clear(
                    lambda: self._list_working_book(client, symbols=verify_symbols),
                    _cancelled_still_resting,
                )
            except Exception as exc:  # except-kind: money-decision
                failed.append(f"verify:{exc}")
            else:
                if not cleared:
                    still_resting = {
                        _control_order_id(_order_attr(order, "id"))
                        for order in remaining
                    }
                    still_resting.discard(None)
                    failed.extend(
                        f"{order_id}:still-working"
                        for order_id in cancelled
                        if order_id in still_resting
                    )
        return ControlOutcome(
            completed=completed,
            unidentified=tuple(unidentified),
            failed=tuple(failed),
        )

    # ── Stop amendment (live trailing stops, issue #167) ──────────────────────────────────────
    #
    # Alpaca's order replace (PATCH /v2/orders/{id}) is atomic from the position's point of
    # view: the original order keeps working until the replacement is accepted, and stays in
    # force when the replace is refused. That is what makes the capability safe to declare -
    # the stop is never cancelled by this adapter in order to move it. The replace holds
    # `_order_book_lock`, like every sweep that cancels orders, so a flatten never races it.

    @property
    def supports_stop_amendment(self) -> bool:
        return True

    @property
    def supports_protective_stop_resize(self) -> bool:
        return True

    def supports_market_data_timeframe(self, timeframe: str) -> bool:
        """Whether :meth:`get_market_data` can serve ``timeframe`` (no retry can change that)."""
        try:
            _alpaca_timeframe(timeframe)
        except ValueError:
            return False
        return True

    # ── Protective-stop maintenance ─────────────────────────────────────────
    #
    # A DAY bracket/OTO entry's stop leg expired at the session close and left
    # the filled position naked overnight (paper soak 2026-11-25). Entries now
    # submit GTC, but Alpaca's aged-order policy still cancels any GTC order
    # ~90 days after creation, and positions opened before the fix still carry
    # expired legs. ``maintain_protective_stops`` is the single pass that
    # re-protects: the paged ``status=all`` history scan runs BEFORE any lock,
    # and the account order-placement lock plus ``_order_book_lock`` are taken
    # per symbol only for the re-verify and the broker writes, so a busy
    # account skips the write, never the read. It runs once at connect (from
    # the exit re-protection recovery) and on the daemon's protective-stop
    # maintenance loop - never inside ``list_protective_stops``, a read path
    # the reconciler and the trailing loop call on every tick.
    #
    # Three loss shapes share the pass: an ``expired`` leg or top-level stop,
    # a ``canceled`` order provably killed by the aged-order policy (or one
    # this pass itself canceled for replacement), and a still-working stop
    # inside the lead window before its aged cancel. Every heal event alerts
    # once per process and writes an audit row; every ambiguity fails closed
    # to an alert and places nothing.

    async def _expired_stop_heal_alert(
        self, symbol: str, reason: str, detail: Mapping[str, Any]
    ) -> None:
        """One deduped ERROR alert plus an audit row for a heal decision.

        The expired leg stays in the broker's history forever, so without
        dedupe every periodic pass would re-alert the same finding. The key
        carries the reason and the leg ids: a NEW expired leg on the same
        symbol alerts again. The audit write is a synchronous database call,
        so it runs in a thread rather than on the event loop.
        """
        leg_ids = detail.get("leg_order_ids") or ()
        key = f"{symbol}:{reason}:{','.join(str(item) for item in leg_ids)}"
        if key in self._expired_stop_heal_alerted:
            return
        # Cap the dedupe set: clearing only risks a re-alert for a still-bad
        # symbol, never a missed one, and the key shape (symbol:reason:leg
        # ids) is what lets a NEW leg on the same symbol alert again.
        if len(self._expired_stop_heal_alerted) > 500:
            self._expired_stop_heal_alerted.clear()
        self._expired_stop_heal_alerted.add(key)
        await asyncio.to_thread(
            record_live_control_audit,
            action=_EXPIRED_STOP_HEAL_AUDIT_ACTION,
            target_type="account_symbol",
            target_id=f"{self.account_id}:{symbol}",
            actor="live-runner",
            succeeded=False,
            detail={
                "account_id": self.account_id,
                "symbol": symbol,
                "reason": reason,
                **dict(detail),
            },
        )
        logger.error(
            "ALERT: Alpaca protective-stop maintenance on %s needs attention "
            "(%s); no protective order was placed by the heal",
            symbol,
            reason,
            extra={
                "data": {
                    "alert": "expired_entry_stop_heal",
                    "account_id": self.account_id,
                    "symbol": symbol,
                    "reason": reason,
                    **dict(detail),
                }
            },
        )

    @staticmethod
    def _classify_protective_item(
        item: Any,
        *,
        parent: Any | None,
        parent_filled: bool,
        book: Mapping[str, tuple[float, str]],
        now: datetime,
        replaced_ids: frozenset[str],
        scan: dict[str, dict[str, list]],
    ) -> None:
        """Bucket one order or leg for the maintenance scan, or ignore it.

        ``book`` maps each open symbol to ``(signed qty, reducing side)``. A
        stop-type order counts only on the position's reducing side, and a
        leg counts only under a ``filled`` parent - a leg of a pending entry
        protects nothing yet and is surfaced as ``skipped`` rather than
        collected. ``lost`` holds expired orders, proven aged-policy cancels
        and stops this pass itself canceled for replacement; ``expiring``
        still-working stops inside the replace lead window; ``canceled``
        every other canceled stop (alert-only, never healed); ``skipped``
        expired stops that failed a readability proof, so a silent skip can
        never hide a naked position again; ``done_for_day`` stops that resume
        with the next session (#763); ``partial_target`` stops Alpaca
        cancelled because their take-profit filled in part (#920).
        """
        if "stop" not in _order_type(item):
            return
        symbol = (
            _order_symbol(item)
            or (_order_symbol(parent) if parent is not None else "")
            or ""
        ).strip().upper()
        position = book.get(symbol)
        if position is None:
            return
        side = _order_side(item) or (
            _order_side(parent) if parent is not None else ""
        )
        if side != position[1]:
            return
        status = _order_status(item)
        buckets = scan.setdefault(
            symbol,
            {
                "lost": [],
                "expiring": [],
                "canceled": [],
                "skipped": [],
                "done_for_day": [],
                "partial_target": [],
            },
        )
        if parent is not None and not parent_filled:
            if status == "expired":
                buckets["skipped"].append((parent, item, "parent_unfilled"))
            return
        if status == "canceled" and _partly_filled_target(parent, item) is not None:
            # Before ``lost``: the rest of the target still reserves the shares, so
            # a stop alone would be refused, whoever cancelled the old one.
            buckets["partial_target"].append((parent, item))
            return
        lost = status == "expired" or _is_aged_policy_cancel(item)
        if not lost and status == "canceled":
            order_id = _control_order_id(_order_attr(item, "id"))
            lost = order_id is not None and order_id in replaced_ids
        if lost:
            # Strict readability: a quantity or price nobody can read cannot
            # prove the order never fired, so it is surfaced, never healed.
            try:
                filled = parse_optional(_order_attr(item, "filled_qty", None))
            except MoneyParseError:
                buckets["skipped"].append((parent, item, "unreadable_filled_qty"))
                return
            if filled is not None and filled > 0:
                buckets["skipped"].append((parent, item, "partially_filled"))
                return
            if _usable_stop_price(item) is None:
                buckets["skipped"].append((parent, item, "unusable_stop_price"))
                return
            buckets["lost"].append((parent, item))
        elif status == "canceled":
            buckets["canceled"].append((parent, item))
        elif status == "done_for_day" or (
            # The leg of an ``oco`` whose parent is out for the day: no open
            # listing shows it then, whatever its own status says.
            parent is not None
            and status not in _SWEEP_GONE_LEG_STATUSES
            and _order_class_text(parent) == "oco"
            and _order_status(parent) == "done_for_day"
        ):
            buckets["done_for_day"].append((parent, item))
        elif status not in _TERMINAL_ORDER_STATUSES and _protective_order_needs_replace(
            item, now
        ):
            buckets["expiring"].append((parent, item))

    async def _scan_protective_maintenance(self, client: Any) -> dict[str, dict[str, list]]:
        """Read-only history scan: every protective-order loss on open symbols.

        Runs before any lock so the periodic loop never holds the account
        order-placement lock across a paged ``status=all`` listing. A failure
        to list the history propagates - an incomplete book must never read
        as clean.
        """
        positions = await self.get_positions()
        book: dict[str, tuple[float, str]] = {}
        for position in positions:
            symbol = str(position.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            if position.get("qty_unparseable"):
                await self._expired_stop_heal_alert(
                    symbol, "position_qty_unreadable", {}
                )
                continue
            try:
                qty = _position_qty(position)
            except ValueError:
                await self._expired_stop_heal_alert(
                    symbol, "position_qty_unreadable", {}
                )
                continue
            if _is_flat(qty):
                continue
            book[symbol] = (qty, "sell" if qty > 0 else "buy")
        scan: dict[str, dict[str, list]] = {}
        if not book:
            return scan
        symbols = set(book)
        orders = await self._list_orders_status_all(
            client,
            symbols=symbols,
            after=await self._held_leg_scan_after(symbols),
        )
        now = datetime.now(timezone.utc)
        replaced_ids = frozenset(self._heal_replaced_order_ids) | (
            await self._persisted_replace_cancel_ids()
        )
        # A leg reachable both nested under its parent and as its own
        # top-level row must classify once, under the parent - the parent
        # linkage is what proves it is an entry's protection.
        leg_ids = {
            order_id
            for order in orders
            for leg in _order_legs(order)
            if (order_id := _control_order_id(_order_attr(leg, "id"))) is not None
        }
        for order in orders:
            # A leg protects a live position under a FILLED entry parent - or
            # under a working ``oco`` parent, which is not an entry at all but
            # the re-placed protection pair itself (#350): its stop leg is
            # live protection from the moment it rests, whatever the parent's
            # own status says.
            parent_filled = (
                _order_status(order) == "filled"
                or _order_class_text(order) == "oco"
                or _terminal_parent_has_fills(order)
            )
            for leg in _order_legs(order):
                self._classify_protective_item(
                    leg,
                    parent=order,
                    parent_filled=parent_filled,
                    book=book,
                    now=now,
                    replaced_ids=replaced_ids,
                    scan=scan,
                )
            order_id = _control_order_id(_order_attr(order, "id"))
            if order_id is not None and order_id in leg_ids:
                continue
            self._classify_protective_item(
                order,
                parent=None,
                parent_filled=True,
                book=book,
                now=now,
                replaced_ids=replaced_ids,
                scan=scan,
            )
        return scan

    async def _persisted_replace_cancel_ids(self) -> set[str]:
        """Order ids this adapter canceled for aged replacement in a past process.

        ``_heal_replaced_order_ids`` is in-memory only: a crash between the
        cancel and the replacement placement would leave the ``canceled``
        order's ``canceled_at`` far from the expiry proof window, so it would
        read as an unproven operator cancel - alerted, never healed. The
        cancel writes a ``_EXPIRED_STOP_REPLACE_CANCEL_ACTION`` audit row
        first, so the intent survives the restart. The read pages through
        the intent TTL window: ``list_live_control_audit`` caps each page at
        1000 rows, and paging keeps that cap from silently dropping
        in-window intents under audit-table growth. A read failure returns
        an empty set: unproven cancels still alert rather than heal.
        """
        cutoff = (
            datetime.now(timezone.utc)
            - _EXPIRED_STOP_REPLACE_CANCEL_INTENT_TTL
        )
        rows: list[dict[str, Any]] = []
        try:
            offset = 0
            while True:
                page = await asyncio.to_thread(
                    list_live_control_audit,
                    action=_EXPIRED_STOP_REPLACE_CANCEL_ACTION,
                    created_after=cutoff,
                    limit=1000,
                    offset=offset,
                )
                rows.extend(page)
                if len(page) < 1000:
                    break
                offset += 1000
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Alpaca protective-stop maintenance could not read replace "
                "cancel intents",
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "error": repr(exc),
                    }
                },
            )
            return set()
        ids: set[str] = set()
        for row in rows:
            if not row.get("succeeded"):
                continue
            created_raw = row.get("created_at")
            try:
                created = datetime.fromisoformat(str(created_raw))
            except (TypeError, ValueError):
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created < cutoff:
                continue
            # The audit read is account-agnostic; only THIS account's
            # intents may mark its orders as our own cancels. The write
            # site always records ``detail.account_id``, so anything else
            # - missing or foreign - is not ours.
            detail = row.get("detail") or {}
            if detail.get("account_id") != self.account_id:
                continue
            target_id = str(row.get("target_id") or "").strip()
            if target_id:
                ids.add(target_id)
        return ids

    async def maintain_protective_stops(self, *, force: bool = False) -> None:
        """One throttled protective-stop maintenance pass.

        The connect-time recovery and the daemon's maintenance loop both
        land here. The history scan runs unlocked; per symbol the account
        order-placement lock (bounded wait) and ``_order_book_lock`` guard
        only the re-verify and the broker writes. The throttle timestamp is
        taken only AFTER the lock is held, so a lock-timeout skip never
        consumes the interval and the next tick retries. A second call while
        a pass is in flight returns immediately; a forced call also queues
        one follow-up pass so the connect-time guarantee is not dropped.
        """
        if self._protective_maintenance_running:
            if force:
                self._protective_maintenance_rerun = True
            return
        self._protective_maintenance_running = True
        try:
            await self._maintain_protective_stops_pass(force=force)
        finally:
            self._protective_maintenance_running = False
            if self._protective_maintenance_rerun:
                self._protective_maintenance_rerun = False
                await self.maintain_protective_stops(force=True)

    async def _maintain_protective_stops_pass(self, *, force: bool) -> None:
        now = time.monotonic()
        due = (
            force
            or bool(self._partial_target_pending)
            or now - self._expired_stop_heal_last_run
            >= _EXPIRED_STOP_HEAL_INTERVAL_SECONDS
        )
        if due or self._refused_stops_pending:
            await self._retry_refused_stops(full_pass=due)
        if not due:
            return
        partial_targets = self._partial_target_pending
        self._partial_target_pending = set()
        try:
            client = await self._require_trading_client()
            scan = await self._scan_protective_maintenance(client)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: money-decision
            self._partial_target_pending |= partial_targets
            if (
                now - self._expired_stop_heal_scan_error_last_log
                >= _EXPIRED_STOP_HEAL_INTERVAL_SECONDS
            ):
                self._expired_stop_heal_scan_error_last_log = now
                logger.error(
                    "ALERT: Alpaca protective-stop maintenance scan failed",
                    extra={
                        "data": {
                            "alert": "expired_entry_stop_heal_failed",
                            "account_id": self.account_id,
                            "error": repr(exc),
                        }
                    },
                )
            else:
                logger.warning(
                    "Alpaca protective-stop maintenance scan failed again "
                    "within the alert interval",
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "error": repr(exc),
                        }
                    },
                )
            return
        work = {
            symbol: parts
            for symbol, parts in scan.items()
            if any(
                parts.get(bucket)
                for bucket in ("lost", "expiring", "canceled", "skipped", "partial_target")
            )
        }
        if not work:
            self._expired_stop_heal_last_run = time.monotonic()
            return
        lock_timed_out = False
        heal_failed = False
        for symbol in sorted(work):
            parts = work[symbol]
            try:
                async with account_order_placement(
                    self.order_placement_account_id,
                    timeout=_EXPIRED_STOP_HEAL_LOCK_TIMEOUT_SECONDS,
                ), self._order_book_lock():
                    qty = await self._symbol_position_qty(symbol)
                    if qty is None or _is_flat(qty):
                        continue
                    position = (qty, "sell" if qty > 0 else "buy")
                    await self._act_on_maintenance_symbol(
                        client, symbol, position, parts
                    )
            except AccountOrderLockTimeoutError as exc:
                lock_timed_out = True
                if symbol in partial_targets or parts.get("partial_target"):
                    self._partial_target_pending.add(symbol)
                logger.warning(
                    "Alpaca protective-stop maintenance skipped %s: the "
                    "account order-placement lock stayed busy",
                    symbol,
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "symbol": symbol,
                            "error": repr(exc),
                        }
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # except-kind: money-decision
                heal_failed = True
                if symbol in partial_targets or parts.get("partial_target"):
                    self._partial_target_pending.add(symbol)
                await self._expired_stop_heal_alert(
                    symbol, "heal_error", {"error": repr(exc)}
                )
        # Stamp once per pass, after every symbol was attempted - and not at
        # all when a symbol was skipped on a busy lock or raised, so that
        # symbol's retry is not held back by the interval.
        if not lock_timed_out and not heal_failed:
            self._expired_stop_heal_last_run = time.monotonic()

    async def _act_on_maintenance_symbol(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        parts: Mapping[str, list],
    ) -> None:
        """Act on one symbol's scan buckets; locks are already held."""
        for _parent, item, cause in parts.get("skipped", []):
            await self._expired_stop_heal_alert(
                symbol,
                "expired_leg_skipped",
                {
                    "leg_order_ids": [
                        str(
                            _control_order_id(_order_attr(item, "id"))
                            or _control_order_id(_order_attr(item, "client_order_id"))
                            or "?"
                        )
                    ],
                    "cause": cause,
                },
            )
        lost = parts.get("lost", [])
        resumes = any(
            self._working_stop_protection_kind(item, symbol, position[0]) is not None
            for _parent, item in parts.get("done_for_day", [])
        )
        partial_target = parts.get("partial_target", [])
        # An older lost stop of the same position waits: the rest of the target
        # still reserves the shares, and the step below covers them all.
        if partial_target and not parts.get("done_for_day"):
            lost = []
        else:
            lost = [*lost, *partial_target]
            partial_target = []
        if lost and resumes:
            # #763: such a stop resumes with the next session and still
            # reserves the shares, but no open listing has to show it. A
            # second stop beside it would cover the position twice.
            logger.info(
                "Alpaca protective-stop maintenance: the stop on %s is done for "
                "the day and resumes with the next session; no second one is placed",
                symbol,
                extra={"data": {"account_id": self.account_id, "symbol": symbol}},
            )
            if parts.get("partial_target"):
                await self._alert_uncovered_remainder(
                    client,
                    symbol,
                    position,
                    [str(_control_order_id(_order_attr(i, "id")) or "?") for _p, i in lost],
                )
        elif lost and parts.get("done_for_day"):
            # Too small, or of an unreadable quantity: it does not protect the
            # position, but it resumes too, and a full-size stop beside it would
            # sell more than is held. Same answer as for a working stop that is
            # not ours (``_verify_heal_context``): alert, place nothing.
            await self._expired_stop_heal_alert(
                symbol,
                "stop_already_working",
                {
                    "leg_order_ids": [
                        str(_control_order_id(_order_attr(item, "id")) or "?")
                        for _parent, item in lost
                    ],
                    "done_for_day_order_ids": [
                        str(_control_order_id(_order_attr(item, "id")) or "?")
                        for _parent, item in parts["done_for_day"]
                    ],
                },
            )
        elif lost:
            await self._heal_lost_stop(client, symbol, position, lost)
        if partial_target and not await self._replace_expiring_stop(
            client,
            symbol,
            position,
            partial_target,
            purpose=_REPLACE_PURPOSE_PARTIAL_TARGET,
        ):
            # Until the replacement stands, every tick looks again.
            self._partial_target_pending.add(symbol)
        expiring = parts.get("expiring", [])
        if expiring:
            await self._replace_expiring_stop(client, symbol, position, expiring)
        canceled = parts.get("canceled", [])
        # The position is not bare while such a stop rests: the canceled one is
        # what an exit replaced with it (#632).
        if canceled and not resumes:
            await self._alert_unproven_canceled_stop(
                client, symbol, position, canceled
            )

    @staticmethod
    def _find_working_stop_order(
        orders: list[Any],
        symbol: str,
        side: str,
        *,
        ignore_ids: frozenset[str] = frozenset(),
    ) -> Any | None:
        """The working stop on the position's reducing side, or ``None``.

        Same matching rule as ``_has_working_stop`` - a held leg placed by
        its parent carries no symbol of its own, so an empty top-level symbol
        is this symbol's order - but returns the order so the caller can
        inspect its client order id. ``ignore_ids`` excludes orders the
        caller is itself about to replace.
        """
        wanted = "buy" if str(side).strip().lower() == "buy" else "sell"
        for order in orders:
            if _order_symbol(order) not in {"", symbol}:
                continue
            for candidate in (order, *_order_legs(order)):
                candidate_symbol = _order_symbol(candidate)
                if candidate_symbol not in {"", symbol}:
                    continue
                order_id = _control_order_id(_order_attr(candidate, "id"))
                if order_id is not None and order_id in ignore_ids:
                    continue
                order_type = str(
                    _order_attr(candidate, "order_type", "") or ""
                ).lower()
                if "stop" not in order_type:
                    continue
                if _order_side(candidate) == wanted:
                    return candidate
        return None

    @staticmethod
    def _find_exit_in_flight_order(
        orders: list[Any], symbol: str, side: str
    ) -> Any | None:
        """A working order that would reduce the position outside protection.

        Bracket/OCO machinery is protection, not an exit: a take-profit leg
        or an OCO parent carries one of these order classes and never
        counts. Everything else non-stop on the reducing side - an exit
        market order queued for the open, a simple limit exit - means an
        exit is already in flight and the heal must not race it.
        """
        wanted = "buy" if str(side).strip().lower() == "buy" else "sell"
        protection_classes = {"bracket", "oto", "mleg", "oco"}
        for order in orders:
            if _order_symbol(order) not in {"", symbol}:
                continue
            for candidate in (order, *_order_legs(order)):
                candidate_symbol = _order_symbol(candidate)
                if candidate_symbol not in {"", symbol}:
                    continue
                order_type = str(
                    _order_attr(candidate, "order_type", "") or ""
                ).lower()
                if "stop" in order_type:
                    continue
                if _order_side(candidate) != wanted:
                    continue
                if _order_class_text(candidate) in protection_classes:
                    continue
                return candidate
        return None

    async def _heal_ledger_context(
        self,
        symbol: str,
        qty: float,
        *,
        leg_order_ids: Sequence[str] = (),
    ) -> tuple[str, dict[str, Any] | None]:
        """Prove the broker position is one deployment's open ledger lot.

        SF4: heal only when exactly one deployment holds a non-zero ledger
        for the symbol, it is the deployment the entry belongs to, the open
        lots name the entry, and the ledger net matches the broker quantity.
        Every failure alerts and returns ``blocked``. ``leg_order_ids`` names
        the lost leg the check ran for so the alert dedupes per incident.
        """
        tolerance = self.position_qty_tolerance(symbol)
        leg_ids = list(leg_order_ids)
        try:
            lots = await asyncio.to_thread(
                list_live_account_open_position_lots, self.account_id
            )
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "open_lots_unreadable",
                {"error": repr(exc), "leg_order_ids": leg_ids},
            )
            return "blocked", None
        symbol_lots = [
            lot
            for lot in lots
            if str(lot.get("symbol") or "").strip().upper() == symbol
            and abs(float(lot.get("qty") or 0.0)) > tolerance
        ]
        deployments = {
            str(lot.get("deployment_id") or "") for lot in symbol_lots
        }
        try:
            ledgers = await asyncio.to_thread(
                get_account_net_filled_qty_by_deployment, self.account_id, symbol
            )
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "ledger_unreadable",
                {"error": repr(exc), "leg_order_ids": leg_ids},
            )
            return "blocked", None
        nonzero = {
            str(deployment): float(net)
            for deployment, net in ledgers.items()
            if abs(float(net)) > tolerance
        }
        if len(nonzero) != 1:
            await self._expired_stop_heal_alert(
                symbol,
                "ledger_multi_deployment",
                {
                    "broker_qty": qty,
                    "leg_order_ids": leg_ids,
                    "ledger_by_deployment": {
                        str(deployment): float(net)
                        for deployment, net in ledgers.items()
                    },
                },
            )
            return "blocked", None
        deployment_id = next(iter(nonzero))
        ledger_net = nonzero[deployment_id]
        if abs(ledger_net - qty) > tolerance:
            await self._expired_stop_heal_alert(
                symbol,
                "ledger_mismatch",
                {
                    "broker_qty": qty,
                    "ledger_qty": ledger_net,
                    "leg_order_ids": leg_ids,
                },
            )
            return "blocked", None
        if deployment_id not in deployments:
            await self._expired_stop_heal_alert(
                symbol,
                "ledger_deployment_unmatched",
                {
                    "deployment_id": deployment_id,
                    "broker_qty": qty,
                    "leg_order_ids": leg_ids,
                },
            )
            return "blocked", None
        entry_candidates = {
            str(lot.get("signal_id"))
            for lot in symbol_lots
            if str(lot.get("deployment_id")) == deployment_id
            and lot.get("signal_id")
        }
        if not entry_candidates:
            await self._expired_stop_heal_alert(
                symbol,
                "entry_not_open_lot",
                {
                    "deployment_id": deployment_id,
                    "broker_qty": qty,
                    "leg_order_ids": leg_ids,
                },
            )
            return "blocked", None
        return "ok", {
            "deployment_id": deployment_id,
            "entry_candidates": entry_candidates,
            "ledger_net": ledger_net,
        }

    async def _pending_exit_reprotection(
        self, symbol: str, *, leg_order_ids: Sequence[str] = ()
    ) -> bool | None:
        """Whether an exit re-protection marker is pending for ``symbol``.

        ``None`` when the marker store could not be read - the caller fails
        closed either way, but an unreadable store is not proof of a marker.
        ``leg_order_ids`` names the lost leg so the alert dedupes per
        incident rather than per symbol for the process lifetime.
        """
        try:
            pending = await asyncio.to_thread(
                list_pending_exit_reprotections, self.account_id
            )
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "exit_markers_unreadable",
                {"error": repr(exc), "leg_order_ids": list(leg_order_ids)},
            )
            return None
        return any(
            str(marker.get("symbol") or "").strip().upper() == symbol
            for marker in pending
        )

    async def _verify_heal_context(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        *,
        parent: Any | None,
        item: Any,
        ignore_working_ids: frozenset[str] = frozenset(),
    ) -> tuple[str, dict[str, Any] | None]:
        """Every check a heal must pass before it may write, under the locks.

        Returns ``("ok", ctx)``, ``("protected", None)`` when the position is
        already covered by our own re-protect order (informational - no
        ERROR, no audit row), or ``("blocked", None)`` after alerting.
        """
        qty, side = position
        leg_ids = [
            str(
                _control_order_id(_order_attr(item, "id"))
                or _control_order_id(_order_attr(item, "client_order_id"))
                or "?"
            )
        ]
        try:
            working = await self._working_book_on_symbol(client, symbol)
            oco_legs = await self._resting_oco_legs(client, symbol)
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "working_book_unreadable",
                {"leg_order_ids": leg_ids, "error": repr(exc)},
            )
            return "blocked", None
        working_stop = self._find_working_stop_order(
            [*working, *oco_legs], symbol, side, ignore_ids=ignore_working_ids
        )
        if working_stop is not None:
            protection = self._working_stop_protection_kind(
                working_stop, symbol, qty
            )
            if protection is not None:
                # Our own earlier heal already covers the position, a stop
                # the trailing loop amended off a healed order keeps it
                # covered through the leg-order-id map, and a stop covering
                # the whole position is protection whatever placed it:
                # nothing to do and nothing wrong - informational only. An
                # ERROR here would re-alert on every pass for as long as the
                # position lives.
                logger.info(
                    "Alpaca protective-stop maintenance: %s is %s %s",
                    symbol,
                    _WORKING_STOP_PROTECTION_LABELS[protection],
                    _control_order_id(_order_attr(working_stop, "id")),
                )
                return "protected", None
            await self._expired_stop_heal_alert(
                symbol,
                "stop_already_working",
                {"leg_order_ids": leg_ids},
            )
            return "blocked", None
        exit_order = self._find_exit_in_flight_order(working, symbol, side)
        if exit_order is not None:
            await self._expired_stop_heal_alert(
                symbol,
                "exit_in_flight",
                {
                    "leg_order_ids": leg_ids,
                    "exit_order_id": _control_order_id(
                        _order_attr(exit_order, "id")
                    ),
                },
            )
            return "blocked", None
        pending_marker = await self._pending_exit_reprotection(
            symbol, leg_order_ids=leg_ids
        )
        if pending_marker is not False:
            if pending_marker is None:
                return "blocked", None
            await self._expired_stop_heal_alert(
                symbol,
                "exit_reprotection_pending",
                {"leg_order_ids": leg_ids},
            )
            return "blocked", None
        status, ctx = await self._heal_ledger_context(
            symbol, qty, leg_order_ids=leg_ids
        )
        if status != "ok" or ctx is None:
            # ``_heal_ledger_context`` already alerted the specific reason.
            return "blocked", None
        raw_coid = str(
            _order_attr(
                parent if parent is not None else item, "client_order_id", ""
            )
            or ""
        )
        verified = await self._verified_reprotect_entry(
            _reprotect_entry_candidate(raw_coid)
        )
        entry_candidates = ctx["entry_candidates"]
        if verified is not None:
            if verified not in entry_candidates:
                await self._expired_stop_heal_alert(
                    symbol,
                    "entry_not_open_lot",
                    {
                        "leg_order_ids": leg_ids,
                        "entry_signal_id": verified,
                    },
                )
                return "blocked", None
            entry_signal_id = verified
        elif len(entry_candidates) == 1:
            entry_signal_id = next(iter(entry_candidates))
        else:
            await self._expired_stop_heal_alert(
                symbol,
                "entry_ambiguous",
                {
                    "leg_order_ids": leg_ids,
                    "entry_candidates": sorted(entry_candidates),
                },
            )
            return "blocked", None
        ctx["entry_signal_id"] = entry_signal_id
        ctx["working"] = working
        return "ok", ctx

    async def _build_reprotect_request(
        self,
        symbol: str,
        qty: float,
        side: str,
        leg: Any,
        *,
        leg_key: str,
        entry_signal_id: str,
    ) -> Any | None:
        """The GTC order reproducing ``leg``'s recorded level, or ``None``.

        ``{entry}-reprotect-{leg}`` keeps the leading UUID attributable to
        the verified entry (``_reprotect_entry_candidate`` stops at the
        first marker) and the leg id unique across repeated heals. A
        stop-limit keeps its recorded limit price; any type or price the
        heal cannot reproduce alerts and returns ``None``.
        """
        order_type = _order_type(leg)
        stop_price = _usable_stop_price(leg)
        (
            order_side,
            time_in_force,
            _limit_request_cls,
            stop_request_cls,
            stop_limit_request_cls,
        ) = self._load_exit_order_types()
        request_side = order_side.SELL if side == "sell" else order_side.BUY
        request_qty = abs(qty)
        client_order_id = f"{entry_signal_id}{_REPROTECT_CLIENT_ORDER_MARKER}-{leg_key}"[:128]
        if order_type == "stop_limit":
            try:
                limit_price = parse_optional(_order_attr(leg, "limit_price", None))
            except MoneyParseError:
                limit_price = None
            if stop_price is None or limit_price is None:
                await self._expired_stop_heal_alert(
                    symbol,
                    "unusable_stop_level",
                    {"order_type": order_type},
                )
                return None
            return stop_limit_request_cls(
                symbol=symbol,
                qty=request_qty,
                side=request_side,
                time_in_force=time_in_force.GTC,
                stop_price=stop_price,
                limit_price=limit_price,
                client_order_id=client_order_id,
            )
        if order_type == "stop":
            if stop_price is None:
                await self._expired_stop_heal_alert(
                    symbol,
                    "unusable_stop_level",
                    {"order_type": order_type},
                )
                return None
            return stop_request_cls(
                symbol=symbol,
                qty=request_qty,
                side=request_side,
                time_in_force=time_in_force.GTC,
                stop_price=stop_price,
                client_order_id=client_order_id,
            )
        await self._expired_stop_heal_alert(
            symbol,
            "unhandled_leg_type",
            {"order_type": order_type},
        )
        return None

    async def _submit_protective_order(self, client: Any, request: Any) -> Any:
        """Submit ``request``, with a fresh id when its own is used up (#814).

        The plain id names what the order protects, so a second heal or a
        replayed marker sends it again. It is replaced only when the broker
        shows the earlier order dead: a live or filled one means an earlier
        response was lost, and a second stop would double it.
        """
        try:
            return await asyncio.to_thread(client.submit_order, order_data=request)
        except Exception as exc:  # except-kind: money-decision
            if not _is_duplicate_client_order_id(exc):
                raise
            try:
                earlier = await asyncio.to_thread(
                    client.get_order_by_client_id, request.client_order_id
                )
            except Exception:  # except-kind: money-decision
                raise exc from None
            if _order_status(earlier) not in {"canceled", "expired", "rejected", "replaced"}:
                raise
        fresh = request.model_copy(
            update={"client_order_id": _with_attempt_suffix(request.client_order_id)}
        )
        return await asyncio.to_thread(client.submit_order, order_data=fresh)

    async def _submit_reprotect_stop(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        entry_signal_id: str,
        leg_ids: list[str],
        request: Any,
        stop_price: float | None,
        *,
        outcome: str,
        take_profit_price: float | None = None,
        nested_lookup: bool = False,
        routine: bool = False,
    ) -> bool:
        """Submit the re-protect order, attribute it, audit and alert once.

        ``routine`` marks a replacement nobody needs to act on (the #258
        resize of an oversized stop): it is audited the same way but logged
        at INFO rather than raised as an ALERT.
        """
        _qty, side = position
        try:
            order = await self._submit_protective_order(client, request)
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "place_failed",
                {
                    "leg_order_ids": leg_ids,
                    "entry_signal_id": entry_signal_id,
                    "stop_price": stop_price,
                    "take_profit_price": take_profit_price,
                    "error": repr(exc),
                },
            )
            return False
        # The broker can accept the call and still answer with a terminal
        # order (rejected/canceled on arrival): that is no protection, so it
        # is a failed placement and the caller puts a stop back.
        # ``done_for_day`` is not in this set: the order rests and resumes
        # with the next session (#763), so putting a second stop back would
        # double-reserve the position.
        status = _order_status(order)
        if status in {"rejected", "canceled", "expired", "replaced"}:
            await self._expired_stop_heal_alert(
                symbol,
                "place_failed",
                {
                    "leg_order_ids": leg_ids,
                    "entry_signal_id": entry_signal_id,
                    "stop_price": stop_price,
                    "take_profit_price": take_profit_price,
                    "order_status": status,
                },
            )
            return False
        await self._register_reprotect_attribution(
            client,
            {"entry_signal_id": entry_signal_id, "symbol": symbol, "side": side},
            order,
            nested_lookup=nested_lookup,
        )
        await asyncio.to_thread(
            record_live_control_audit,
            action=_EXPIRED_STOP_HEAL_AUDIT_ACTION,
            target_type="account_symbol",
            target_id=f"{self.account_id}:{symbol}",
            actor="live-runner",
            succeeded=True,
            detail={
                "account_id": self.account_id,
                "symbol": symbol,
                "outcome": outcome,
                "entry_signal_id": entry_signal_id,
                "expired_leg_order_ids": leg_ids,
                "broker_order_id": _control_order_id(_order_attr(order, "id")),
                "qty": abs(_qty),
                "side": side,
                "stop_price": stop_price,
                "take_profit_price": take_profit_price,
            },
        )
        (logger.info if routine else logger.error)(
            "Alpaca position %s protective order %s was resized to the "
            "position; replacement outcome: %s"
            if routine
            else "ALERT: Alpaca position %s protective order %s was lost or "
            "expiring; replacement outcome: %s",
            symbol,
            leg_ids,
            outcome,
            extra={
                "data": {
                    # ``shared/alerts.py`` routes a record carrying the ``alert``
                    # marker past its level floor: a routine resize is no page.
                    **({} if routine else {"alert": "expired_entry_stop_reprotect"}),
                    "account_id": self.account_id,
                    "symbol": symbol,
                    "entry_signal_id": entry_signal_id,
                    "expired_leg_order_ids": leg_ids,
                    "broker_order_id": _control_order_id(_order_attr(order, "id")),
                    "qty": abs(_qty),
                    "side": side,
                    "stop_price": stop_price,
                    "take_profit_price": take_profit_price,
                }
            },
        )
        return True

    def _heal_market_state(self, symbol: str) -> str:
        """``open``/``closed``/``unknown`` for the symbol's venue calendar."""
        try:
            asset = "crypto" if classify_symbol(symbol) == "crypto" else "equity"
        except Exception:  # except-kind: money-decision
            asset = None
        try:
            calendar = venue_calendar.resolve_venue_calendar(
                symbol=symbol,
                asset_class=asset,
                source="alpaca",
                data_dir=str(DATA_DIR),
            )
        except Exception:  # except-kind: money-decision
            return "unknown"
        if calendar is None:
            return "unknown"
        return calendar.session_state(pd.Timestamp.now(tz="UTC"))

    async def _heal_usable_quote(
        self, symbol: str
    ) -> tuple[float, float, str | None]:
        """``(bid, ask, unusable_reason)`` for the heal's quote checks.

        The reason is ``None`` when the quote is fresh and valid; otherwise
        it names why it cannot be trusted (the exception text or the failing
        time rule) so each caller logs it at the severity its decision
        deserves. ``get_quote`` is stock-only (IEX): a crypto symbol raises
        inside it, so a crypto heal always lands on the unusable-quote path.
        """
        try:
            quote = await self.get_quote(symbol)
            bid, ask = validate_live_quote_prices(
                quote, symbol=symbol, label="Protective-stop heal quote"
            )
        except Exception as exc:  # except-kind: money-decision
            return 0.0, 0.0, repr(exc)
        rule, _age = live_quote_time_rule(
            getattr(quote, "timestamp", None),
            now=datetime.now(timezone.utc),
            max_age_seconds=_HEAL_QUOTE_MAX_AGE_SECONDS,
        )
        if rule is not None:
            return bid, ask, f"quote_time_rule:{rule}"
        return bid, ask, None

    @staticmethod
    def _heal_quote_gap_is_structural(symbol: str) -> bool:
        """Whether NO quote can ever feed this symbol's heal checks.

        ``get_quote`` is stock-only (IEX): a crypto symbol raises inside it
        on every call, so its unusable-quote deferral is structural - a
        later pass cannot fix it - not a feed outage. Anything
        unclassifiable reads as transient: the WARNING is for the known
        permanent gap only.
        """
        try:
            return classify_symbol(symbol) == "crypto"
        except Exception:  # except-kind: money-decision
            return False

    async def _heal_price_decision(
        self,
        symbol: str,
        side: str,
        stop_price: float,
        *,
        leg_order_ids: Sequence[str] = (),
    ) -> str | None:
        """``place`` a stop, ``close`` at market, or ``None`` after alerting.

        A recorded stop already through the market cannot be re-placed - the
        broker would fill it instantly anyway - so the position closes at
        market through the same attributed ``-reprotect`` order id. The
        through-market CLOSE decision needs a fresh, valid quote and an open
        venue session; any unreadable input there fails closed to an alert
        and no close. ``leg_order_ids`` names the lost leg so the alert
        dedupes per incident.

        An unusable quote does NOT block the protective placement itself
        (maintainer decision): the (re-)placed stop goes in at its recorded
        price even outside RTH or on a stale feed - a stop that turns out to
        be through the market is rejected by the broker (alerted, retried
        next pass) or triggers like the resting order would have. Only the
        close decision is quote-gated, so a naked position is never left
        unprotected because a quote feed is down.
        """
        bid, ask, quote_unusable = await self._heal_usable_quote(symbol)
        if quote_unusable is not None:
            logger.warning(
                "Alpaca protective-stop heal for %s has no usable quote "
                "(%s); placing the recorded stop without the through-market "
                "check - only the market-close decision is quote-gated",
                symbol,
                quote_unusable,
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "symbol": symbol,
                        "stop_price": stop_price,
                        "quote_error": quote_unusable,
                    }
                },
            )
            return "place"
        if not stop_is_through_market(side, stop_price, bid=bid, ask=ask):
            return "place"
        state = self._heal_market_state(symbol)
        if state != "open":
            await self._expired_stop_heal_alert(
                symbol,
                "heal_market_closed",
                {
                    "session_state": state,
                    "stop_price": stop_price,
                    "leg_order_ids": list(leg_order_ids),
                },
            )
            return None
        return "close"

    async def _heal_close_at_market(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        entry_signal_id: str,
        stop_price: float | None,
        tag: str,
        *,
        leg_order_ids: Sequence[str] = (),
    ) -> None:
        """Close the position at market, attributed to the entry signal.

        Every working order on the symbol is canceled first - they reserve
        the quantity the close needs - then a DAY market order on the
        reducing side carries ``{entry}-reprotect-close-{nonce}-{tag}`` so
        its fill books against the entry exactly like a re-placed stop's
        would. The nonce makes every attempt's client order id unique: a
        reused id can answer the post-failure lookup with an earlier,
        already-dead order instead of this close.

        This is deliberately NOT ``_flatten_symbol``/``close_position``:
        that path accepts no client order id, so its fill can only book as
        an unattributed flatten reconciliation - never against the entry's
        deployment ledger, which is the attribution decision 2 requires.
        ``_submit_exit_releasing_protection`` is the signal-exit path: it
        needs a persisted exit signal and re-protects a remainder, neither
        of which a heal close has. The bespoke market order below is the
        same cancel-all-then-close shape with the coid the ledger needs.

        Failure paths never re-place a stop at ``stop_price``: that level
        was just proven through the market, so a restored stop there is
        rejected by the broker or triggers at once - either way it is not
        protection. Every failure alerts and returns; the next pass
        re-decides (a working close reads as ``exit_in_flight``, a naked
        position re-enters this same decision). A close submit whose
        response was lost is resolved by ``client_order_id`` lookup before
        anything else - the order may be working at the broker - and the
        answer is adopted only when it IS this close (live market order,
        reducing side, the position's quantity); anything else is
        ``heal_close_outcome_unknown``.
        """
        qty, side = position
        leg_ids = list(leg_order_ids)
        # The client order id is built BEFORE anything else: its refusal
        # (an entry id too long for the 128-char cap) must not fire after
        # the cancel-all below already dropped the symbol's working orders.
        try:
            client_order_id = _heal_close_client_order_id(entry_signal_id, tag)
        except ValueError as exc:
            await self._expired_stop_heal_alert(
                symbol,
                "heal_close_place_failed",
                {
                    "leg_order_ids": leg_ids,
                    "entry_signal_id": entry_signal_id,
                    "error": repr(exc),
                },
            )
            return
        try:
            working = await self._working_book_on_symbol(client, symbol)
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "heal_close_book_unreadable",
                {"error": repr(exc), "leg_order_ids": leg_ids},
            )
            return
        seen: set[str] = set()
        cancelled_orders: list[dict[str, Any]] = []
        for order in working:
            order_id = _control_order_id(_order_attr(order, "id"))
            if order_id is None or order_id in seen:
                continue
            seen.add(order_id)
            try:
                await self._cancel_one(client, order_id)
            except Exception as exc:  # except-kind: money-decision
                if await self._cancel_already_gone(client, order_id):
                    continue
                await self._expired_stop_heal_alert(
                    symbol,
                    "heal_close_cancel_failed",
                    {
                        "order_id": order_id,
                        "error": repr(exc),
                        "leg_order_ids": leg_ids,
                        "cancelled_orders": cancelled_orders,
                    },
                )
                return
            cancelled_orders.append(
                {
                    "order_id": order_id,
                    "side": _order_side(order),
                    "client_order_id": str(
                        _order_attr(order, "client_order_id", "") or ""
                    ),
                }
            )
        try:
            remaining = await self._working_book_on_symbol(client, symbol)
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "heal_close_book_unreadable",
                {"error": repr(exc), "leg_order_ids": leg_ids},
            )
            return
        if remaining:
            await self._expired_stop_heal_alert(
                symbol,
                "heal_close_cancel_pending",
                {
                    "remaining_order_ids": sorted(
                        {
                            str(_control_order_id(_order_attr(order, "id")) or "?")
                            for order in remaining
                        }
                    ),
                    "leg_order_ids": leg_ids,
                    "cancelled_orders": cancelled_orders,
                },
            )
            return
        submit = await self._submit_market_close(
            client, symbol=symbol, side=side, qty=qty, client_order_id=client_order_id
        )
        order, recovered_submit = submit.order, submit.recovered
        if order is None:
            await self._expired_stop_heal_alert(
                symbol,
                f"heal_close_{submit.failure}",
                {
                    "leg_order_ids": leg_ids,
                    "entry_signal_id": entry_signal_id,
                    "client_order_id": client_order_id,
                    **submit.detail,
                },
            )
            return
        await self._register_reprotect_attribution(
            client,
            {"entry_signal_id": entry_signal_id, "symbol": symbol, "side": side},
            order,
            nested_lookup=False,
        )
        await asyncio.to_thread(
            record_live_control_audit,
            action=_EXPIRED_STOP_HEAL_AUDIT_ACTION,
            target_type="account_symbol",
            target_id=f"{self.account_id}:{symbol}",
            actor="live-runner",
            succeeded=True,
            detail={
                "account_id": self.account_id,
                "symbol": symbol,
                "outcome": "closed_at_market",
                "entry_signal_id": entry_signal_id,
                "leg_order_ids": leg_ids,
                "broker_order_id": _control_order_id(_order_attr(order, "id")),
                "qty": abs(qty),
                "side": side,
                "stop_price": stop_price,
                "submit_recovered": recovered_submit,
                "cancelled_orders": cancelled_orders,
            },
        )
        logger.error(
            "ALERT: Alpaca position %s was unprotected and its recorded stop "
            "%s was already through the market; closed at market",
            symbol,
            stop_price,
            extra={
                "data": {
                    "alert": "expired_entry_stop_reprotect",
                    "account_id": self.account_id,
                    "symbol": symbol,
                    "entry_signal_id": entry_signal_id,
                    "leg_order_ids": leg_ids,
                    "broker_order_id": _control_order_id(_order_attr(order, "id")),
                    "qty": abs(qty),
                    "side": side,
                    "stop_price": stop_price,
                    "cancelled_orders": cancelled_orders,
                }
            },
        )

    async def _submit_market_close(
        self,
        client: Any,
        *,
        symbol: str,
        side: str,
        qty: float,
        client_order_id: str,
    ) -> _MarketCloseSubmit:
        """Send one DAY market close and resolve a lost response by lookup.

        Shared by the lost-stop heal and the close of a refused stop (#770).
        """
        order_side, time_in_force, market_request_cls = (
            self._load_alpaca_order_types()
        )
        request = market_request_cls(
            symbol=symbol,
            qty=abs(qty),
            side=order_side.SELL if side == "sell" else order_side.BUY,
            time_in_force=time_in_force.DAY,
            extended_hours=False,
            client_order_id=client_order_id,
        )
        try:
            return _MarketCloseSubmit(
                await asyncio.to_thread(client.submit_order, order_data=request)
            )
        except Exception as exc:  # except-kind: money-decision
            submit_error = exc
        # A submit that raised may still have been accepted (lost response):
        # resolve the outcome by client order id BEFORE any other action -
        # re-submitting or restoring beside a live close would double-sell
        # the position.
        found = None
        lookup_state = "unknown"
        for attempt in range(_HEAL_CLOSE_LOOKUP_ATTEMPTS):
            found, lookup_state = await self._find_order_by_client_id(
                client, client_order_id
            )
            if lookup_state == "found":
                break
            if attempt + 1 < _HEAL_CLOSE_LOOKUP_ATTEMPTS:
                await asyncio.sleep(_HEAL_CLOSE_LOOKUP_RETRY_SECONDS)
        detail: dict[str, Any] = {
            "submit_error": repr(submit_error),
            "lookup_state": lookup_state,
        }
        if lookup_state == "found" and found is not None:
            if self._heal_close_order_matches(found, symbol=symbol, side=side, qty=qty):
                return _MarketCloseSubmit(found, recovered=True)
            # The id answered, but with an order that is NOT this close - a
            # dead earlier attempt the broker canceled, or a foreign order
            # under a reused id. That is no proof the close landed.
            detail["looked_up_order_id"] = _control_order_id(_order_attr(found, "id"))
        return _MarketCloseSubmit(
            None,
            failure="place_failed" if lookup_state == "absent" else "outcome_unknown",
            detail=detail,
        )

    def _heal_close_order_matches(
        self,
        order: Any,
        *,
        symbol: str,
        side: str,
        qty: float,
    ) -> bool:
        """Whether a ``client_order_id`` lookup answer IS this market close.

        A broker that reuses or mis-keys a client order id can answer the
        post-failure lookup with an order that is not the close at all -
        the earlier attempt it already canceled, a re-placed stop that used
        to share the id. Only a live market order on the reducing side for
        the position's quantity counts as the close; ``canceled``,
        ``expired`` and ``rejected`` answers never do, and anything else
        ambiguous is ``heal_close_outcome_unknown``, never an adoption.
        """
        if _order_status(order) in {"canceled", "expired", "rejected"}:
            return False
        if "market" not in _order_type(order):
            return False
        if _order_symbol(order) not in {"", symbol}:
            return False
        wanted = "sell" if side == "sell" else "buy"
        if _order_side(order) != wanted:
            return False
        try:
            order_qty = parse_optional(_order_attr(order, "qty", None))
        except MoneyParseError:
            return False
        if order_qty is None:
            return False
        return math.isclose(
            abs(order_qty),
            abs(qty),
            abs_tol=self.position_qty_tolerance(symbol),
        )

    async def _find_order_by_client_id(
        self, client: Any, client_order_id: str
    ) -> tuple[Any | None, str]:
        """Resolve a possibly-lost submit by its client order id.

        Returns ``(order, "found")`` when the broker knows the id,
        ``(None, "absent")`` when it provably does not (a 404 or an empty
        answer), and ``(None, "unknown")`` when the lookup itself failed -
        the caller alerts either way and never guesses.
        """
        get_by_client = getattr(client, "get_order_by_client_id", None)
        if not callable(get_by_client):
            return None, "unknown"
        try:
            found = await asyncio.to_thread(get_by_client, client_order_id)
        except Exception as exc:  # except-kind: money-decision
            try:
                from alpaca.common.exceptions import APIError

                is_404 = isinstance(exc, APIError) and getattr(
                    exc, "status_code", None
                ) == 404
            except ImportError:
                is_404 = False
            if is_404:
                return None, "absent"
            return None, "unknown"
        if found is None:
            return None, "absent"
        return found, "found"

    @staticmethod
    def _heal_candidate_order_id(item: Any) -> str:
        """The broker id a lost candidate is known by, for supersede checks."""
        return str(
            _control_order_id(_order_attr(item, "id"))
            or _control_order_id(_order_attr(item, "client_order_id"))
            or ""
        )

    @staticmethod
    def _heal_candidate_coid(parent: Any, item: Any) -> str:
        """The client order id of the order that carried ``item``.

        A heal re-place is always a top-level submit, so a leg's carrier is
        its parent order; a top-level candidate carries its own id.
        """
        carrier = parent if parent is not None else item
        return str(_order_attr(carrier, "client_order_id", "") or "")

    @staticmethod
    def _heal_reprotect_leg_tag(client_order_id: str) -> str | None:
        """The ``{leg}`` a ``{entry}-reprotect-{leg}`` id was placed to replace.

        ``None`` for ids without the marker or without a parseable entry
        UUID - the same proof ``_reprotect_entry_candidate`` demands, so a
        foreign coid that merely contains ``-reprotect`` cannot supersede.
        """
        if _reprotect_entry_candidate(client_order_id) is None:
            return None
        _head, _sep, tail = client_order_id.partition(
            _REPROTECT_CLIENT_ORDER_MARKER
        )
        tag = _REPROTECT_ATTEMPT_SUFFIX.sub("", tail).lstrip("-").strip()
        return tag or None

    def _collapse_superseded_heal_candidates(
        self, found: list[tuple[Any, Any]]
    ) -> list[tuple[Any, Any]]:
        """Drop lost candidates a newer re-protect order already replaced.

        Every heal re-place carries ``{entry}-reprotect-{leg}`` naming the
        order it replaced. When THAT order is itself lost later - an aged
        cancel, a failed replace - the history listing still holds the
        whole chain: the original leg, the first re-place, and so on. The
        newest link is the only one worth healing; keeping the stale ones
        would either re-place a stop the chain already moved past or
        refuse the heal as ``ambiguous`` forever on a chain this pass
        itself created.
        """
        if len(found) < 2:
            return found
        carried: dict[str, set[int]] = {}
        for index, (parent, item) in enumerate(found):
            tag = self._heal_reprotect_leg_tag(
                self._heal_candidate_coid(parent, item)
            )
            if tag is not None:
                carried.setdefault(tag, set()).add(index)
        if not carried:
            return found
        kept = [
            candidate
            for index, candidate in enumerate(found)
            if not any(
                other != index
                for other in carried.get(
                    self._heal_candidate_order_id(candidate[1]), ()
                )
            )
        ]
        # A supersede cycle cannot arise from real client order ids (each
        # re-place names an older order), but if one ever did, refusing as
        # ambiguous is the fail-closed answer - never collapse to nothing.
        return kept or found

    def _working_stop_protection_kind(
        self, working_stop: Any, symbol: str, qty: float
    ) -> str | None:
        """Why ``working_stop`` already protects a ``qty`` position, or ``None``.

        The three clauses shared by ``_verify_heal_context``'s informational
        "protected" answers and ``_heal_working_stop_covers``' ambiguous-
        candidate pre-check: our own ``-reprotect`` client order id (the
        leading-UUID proof keeps a foreign order that merely contains
        ``-reprotect`` from reading as ours), an entry-attributed leg id (a
        stop the trailing loop amended off a healed order loses the
        ``-reprotect`` id but stays attributed through the leg-order-id
        map), or a stop covering the whole position - protection whatever
        placed it. One owner for the clauses so the two callers cannot
        drift apart.
        """
        coid = str(_order_attr(working_stop, "client_order_id", "") or "")
        if (
            _REPROTECT_CLIENT_ORDER_MARKER in coid
            and _reprotect_entry_candidate(coid) is not None
        ):
            return "reprotect"
        stop_id = _control_order_id(_order_attr(working_stop, "id"))
        leg_key = _bracket_leg_key(stop_id)
        if leg_key is not None and (
            leg_key in self._bracket_leg_order_id_to_signal_id
        ):
            return "entry_attributed"
        try:
            stop_qty = parse_optional(_order_attr(working_stop, "qty", None))
        except MoneyParseError:
            stop_qty = None
        if (
            stop_qty is not None
            and stop_qty > 0
            and stop_qty >= abs(qty) - self.position_qty_tolerance(symbol)
        ):
            return "position_covering"
        return None

    async def _heal_working_stop_covers(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
    ) -> bool:
        """Whether a working stop already protects ``position``.

        The read-only half of ``_verify_heal_context``'s protected check,
        for callers that must answer it BEFORE picking a single candidate:
        our own re-protect client order id, an entry-attributed leg id, or
        a stop covering the whole position all count.
        """
        qty, side = position
        try:
            working = await self._working_book_on_symbol(client, symbol)
            oco_legs = await self._resting_oco_legs(client, symbol)
        except Exception:  # except-kind: money-decision
            return False
        working_stop = self._find_working_stop_order(
            [*working, *oco_legs], symbol, side
        )
        if working_stop is None:
            return False
        return (
            self._working_stop_protection_kind(working_stop, symbol, qty)
            is not None
        )

    async def _heal_lost_stop(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        found: list[tuple[Any, Any]],
    ) -> None:
        """Re-place one symbol's lost protective stop, or close at market.

        Every ambiguity fails closed to an alert: more than one candidate
        that no newer re-protect order supersedes, a working stop that is
        not ours, an exit already in flight, a pending re-protection
        marker, or a ledger that does not prove a single open deployment
        lot. Only a single, provably ours, unprotected, ledger-matching
        lost stop gets a GTC replacement at its recorded level - or a
        market close when that level is already through the market.
        """
        qty, side = position
        found = self._collapse_superseded_heal_candidates(found)
        leg_ids = sorted(
            {
                str(
                    _control_order_id(_order_attr(leg, "id"))
                    or _control_order_id(_order_attr(leg, "client_order_id"))
                    or "?"
                )
                for _parent, leg in found
            }
        )
        if len(found) != 1:
            if await self._heal_working_stop_covers(client, symbol, position):
                logger.info(
                    "Alpaca protective-stop maintenance: %s is already "
                    "protected; %d lost candidates need no heal",
                    symbol,
                    len(found),
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "symbol": symbol,
                            "leg_order_ids": leg_ids,
                        }
                    },
                )
                return
            await self._expired_stop_heal_alert(
                symbol,
                "ambiguous_lost_stop_orders",
                {"leg_order_ids": leg_ids, "candidate_count": len(found)},
            )
            return
        parent, leg = found[0]
        status, ctx = await self._verify_heal_context(
            client, symbol, position, parent=parent, item=leg
        )
        if status != "ok" or ctx is None:
            return
        entry_signal_id = ctx["entry_signal_id"]
        leg_key = (
            _control_order_id(_order_attr(leg, "id"))
            or _control_order_id(_order_attr(leg, "client_order_id"))
            or "unknown"
        )
        stop_price = _usable_stop_price(leg)
        if stop_price is not None:
            decision = await self._heal_price_decision(
                symbol, side, stop_price, leg_order_ids=leg_ids
            )
            if decision == "close":
                await self._heal_close_at_market(
                    client,
                    symbol,
                    position,
                    entry_signal_id,
                    stop_price,
                    leg_key,
                    leg_order_ids=leg_ids,
                )
                return
            if decision is None:
                return
        request = await self._build_reprotect_request(
            symbol,
            qty,
            side,
            leg,
            leg_key=leg_key,
            entry_signal_id=entry_signal_id,
        )
        if request is None:
            return
        await self._submit_reprotect_stop(
            client,
            symbol,
            position,
            entry_signal_id,
            leg_ids,
            request,
            stop_price,
            outcome="stop_replaced",
        )
        for take_profit_price in self._canceled_take_profit_prices(parent, leg, side):
            await self._expired_stop_heal_alert(
                symbol,
                "take_profit_dropped",
                {
                    "leg_order_ids": leg_ids,
                    "entry_signal_id": entry_signal_id,
                    "take_profit_price": take_profit_price,
                },
            )

    @staticmethod
    def _protection_group_members(parent: Any, order: Any) -> list[Any]:
        """Every order the broker cancels together with ``order``.

        Alpaca cancels the remaining open orders in an OCO group when any
        one of them is canceled, so a bracket/OCO stop leg never leaves
        alone: its siblings - and an ``oco`` parent, which IS the
        take-profit order - go with it. ``parent`` is ``None`` for a
        standalone protective order, whose group is itself.
        """
        members = [order]
        if parent is None:
            return members
        members.extend(_order_legs(parent))
        if _order_class_text(parent) == "oco":
            members.append(parent)
        return members

    @staticmethod
    def _group_take_profit_prices(
        members: list[Any],
        order: Any,
        side: str,
        working_ids: set[str],
    ) -> list[float]:
        """Recorded take-profit prices of the group's still-resting siblings.

        A sibling counts only when it is a non-stop order on the position's
        reducing side, still working in the fresh book (a sibling that
        already left needs no re-place), and carries a readable limit
        price. More than one candidate is ambiguous - the caller alerts
        rather than guess which exit target to restore.
        """
        prices: set[float] = set()
        for member in members:
            if member is order or "stop" in _order_type(member):
                continue
            if _order_side(member) != side:
                continue
            member_id = _control_order_id(_order_attr(member, "id"))
            if member_id is None or member_id not in working_ids:
                continue
            if _order_status(member) in _TERMINAL_ORDER_STATUSES:
                continue
            try:
                price = parse_optional(_order_attr(member, "limit_price", None))
            except MoneyParseError:
                continue
            if price is not None:
                prices.add(price)
        return sorted(prices)

    async def _resting_oco_legs(self, client: Any, symbol: str) -> list[Any]:
        """The legs of every listed ``oco`` on ``symbol`` that can still fill.

        ``_working_book_on_symbol`` cannot show them (see ``_oco_leg_rests``),
        so a heal that read only that book would call a position whose stop is
        an ``oco`` leg unprotected and place a second stop over it.
        """
        orders = await self._list_open_orders(client, nested=True)
        wanted_key = crypto_pair_key(symbol)
        return [
            leg
            for order in orders
            if _order_class_text(order) == "oco"
            for leg in _order_legs(order)
            if crypto_pair_key(_order_symbol(leg) or _order_symbol(order)) == wanted_key
            and _order_status(leg) not in _SWEEP_GONE_LEG_STATUSES
        ]

    async def _oco_leg_rests(
        self, client: Any, symbol: str, parent: Any, order_id: str
    ) -> bool:
        """Whether ``order_id`` still rests as a leg of a working ``oco``.

        The stop leg of a working OCO is ``held`` under its take-profit parent.
        ``_working_book_on_symbol`` cannot show it: the flat open listing
        carries no legs, and the leg lookup covers filled parents only. The
        nested open listing is where the callers found the leg, so it is read
        again there.
        """
        if parent is None or _order_class_text(parent) != "oco":
            return False
        orders = await self._list_open_orders(client, nested=True)
        return any(
            item is not order
            and _control_order_id(_order_attr(item, "id")) == order_id
            for order, item in self._iter_working_items(orders, symbol)
        )

    @classmethod
    def _canceled_take_profit_prices(cls, parent: Any, leg: Any, side: str) -> list[float]:
        """Take-profits that went with ``leg`` when this adapter canceled it.

        Only for a leg canceled for a replacement that never got placed (a
        crash, or a cancel that outlasted the wait): the heal re-places the
        stop alone, so the position keeps running without its exit target.
        """
        if _order_status(leg) != "canceled" or _is_aged_policy_cancel(leg):
            return []
        prices: set[float] = set()
        for member in cls._protection_group_members(parent, leg):
            if (
                "stop" in _order_type(member)
                or _order_side(member) != side
                or _order_status(member) != "canceled"
            ):
                continue
            try:
                price = parse_optional(_order_attr(member, "limit_price", None))
            except MoneyParseError:
                continue
            if price is not None:
                prices.add(price)
        return sorted(prices)

    async def _alert_uncovered_remainder(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        leg_ids: list[str],
    ) -> None:
        """ERROR when the working stops cover less than the position (#920).

        Another bracket's stop reads as protection of the whole symbol, so a
        partly filled target beside it would leave its shares bare unseen.
        """
        qty, side = position
        candidates = await self._exit_protection_candidates(client, symbol, side)
        stops = [c for c in candidates if _exit_protection_kind(c) == "stop"]
        uncovered = abs(qty) - _covered_exit_protection_qty(stops)
        if uncovered > self.position_qty_tolerance(symbol):
            await self._expired_stop_heal_alert(
                symbol,
                "partial_target_uncovered",
                {"leg_order_ids": leg_ids, "uncovered_qty": uncovered, "broker_qty": qty},
            )

    async def _replace_expiring_stop(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        found: list[tuple[Any, Any]],
        *,
        purpose: str = _REPLACE_PURPOSE_AGED,
    ) -> bool:
        """Cancel-then-replace a working stop inside the aged-cancel window.

        The replacement is placed only after the old order provably left the
        book: two same-quantity stops would each reserve the position and the
        second becomes an orphan the moment the first fills. The canceled id
        is remembered so a failed replacement is itself heal-eligible on the
        next pass rather than reading as an operator cancel. Any failure
        alerts; once the cancel has landed, a failed replacement restores a
        stop at the recorded level - and if THAT restore fails too, the
        position really is naked, which is why every step alerts.

        ``purpose`` names why the stop is replaced. The aged replace (the
        maintenance pass) and the resize of a stop that covers more than the
        position holds (#258, ``resize_protective_stop``) share every step:
        the replacement always covers the position re-read after the cancel,
        so the same cancel-then-place is a resize when the old stop was
        oversized. Only the audit outcome and the log level of a successful
        placement differ - a resize is routine, not a lost order. Returns
        whether the replacement was placed.

        For a partly filled take-profit (#920) the stop is already gone and
        the rest of the target holds the shares: the target is what gets
        cancelled, and the position is bare, so the price is judged as for a
        lost stop - placed without a usable quote, closed at market when the
        stop is already through it.
        """
        if purpose not in _REPLACE_PURPOSES:
            # An unknown purpose must not silently inherit either log level:
            # the aged replace is an ALERT, the resize is routine.
            raise ValueError(f"unknown protective-stop replace purpose {purpose!r}")
        leg_ids = sorted(
            {
                str(
                    _control_order_id(_order_attr(item, "id"))
                    or _control_order_id(_order_attr(item, "client_order_id"))
                    or "?"
                )
                for _parent, item in found
            }
        )
        if len(found) != 1:
            await self._expired_stop_heal_alert(
                symbol,
                "ambiguous_expiring_stop_orders",
                {"leg_order_ids": leg_ids, "candidate_count": len(found)},
            )
            return False
        parent, order = found[0]
        order_id = _control_order_id(_order_attr(order, "id"))
        if order_id is None:
            await self._expired_stop_heal_alert(
                symbol,
                "unreadable_order_id",
                {"leg_order_ids": leg_ids},
            )
            return False
        status, ctx = await self._verify_heal_context(
            client,
            symbol,
            position,
            parent=parent,
            item=order,
            ignore_working_ids=frozenset({order_id}),
        )
        partial_target = purpose == _REPLACE_PURPOSE_PARTIAL_TARGET
        if partial_target and status == "protected":
            await self._alert_uncovered_remainder(client, symbol, position, leg_ids)
        if status != "ok" or ctx is None:
            return False
        cancel_id = order_id
        target: Any | None = None
        target_rests_for_day = False
        if partial_target:
            target = _partly_filled_target(parent, order)
            target_id = _control_order_id(_order_attr(target, "id"))
            if target_id is None or _usable_stop_price(order) is None:
                await self._expired_stop_heal_alert(
                    symbol, "partial_target_unreadable", {"leg_order_ids": leg_ids}
                )
                return False
            cancel_id = target_id
            # No open listing has to show an order that is done for the day.
            target_rests_for_day = _order_status(target) == "done_for_day"
        # The candidate itself must still be resting in the fresh book.
        still_working = target_rests_for_day or any(
            _control_order_id(_order_attr(candidate, "id")) == cancel_id
            for book_order in ctx["working"]
            for candidate in (book_order, *_order_legs(book_order))
        )
        if not still_working and not partial_target:
            try:
                still_working = await self._oco_leg_rests(
                    client, symbol, parent, order_id
                )
            except Exception as exc:  # except-kind: money-decision
                await self._expired_stop_heal_alert(
                    symbol,
                    "working_book_unreadable",
                    {"leg_order_ids": leg_ids, "error": repr(exc)},
                )
                return False
        if not still_working:
            logger.info(
                "Alpaca protective stop %s on %s left the working book before "
                "its %s replacement; nothing was cancelled",
                order_id,
                symbol,
                purpose,
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "symbol": symbol,
                        "order_id": order_id,
                    }
                },
            )
            return False
        # B1: the stop may be one leg of a bracket/OCO protection group.
        # Canceling it cancels EVERY remaining order in the group at the
        # broker - including the take-profit - so the replacement must
        # re-place the whole pair as one ``oco`` order, and the departure
        # wait below must cover every group member, not just the stop: a
        # still-``pending_cancel`` sibling keeps reserving the quantity and
        # would get the replacement (and the restore) rejected.
        members = self._protection_group_members(parent, order)
        group_ids = {
            member_id
            for member in members
            if (member_id := _control_order_id(_order_attr(member, "id")))
            is not None
        }
        working_ids = {
            book_id
            for book_order in ctx["working"]
            for candidate in (book_order, *_order_legs(book_order))
            if (book_id := _control_order_id(_order_attr(candidate, "id")))
            is not None
        }
        tp_candidates = self._group_take_profit_prices(
            members, order, position[1], working_ids
        )
        if len(tp_candidates) > 1:
            await self._expired_stop_heal_alert(
                symbol,
                "ambiguous_protection_group",
                {"leg_order_ids": leg_ids},
            )
            return False
        take_profit_price = tp_candidates[0] if tp_candidates else None
        if target_rests_for_day:
            # Not in the working book, so not among the candidates above.
            take_profit_price = _positive_limit_price(target)
        # B2: never cancel a working stop into a through-market print, a
        # closed session, or on a quote we cannot trust. The replacement at
        # the same level would be rejected - or fill at once - where the
        # resting order would simply have triggered at the open. Unlike the
        # lost-stop path there is no naked position to protect here, so an
        # unusable quote defers too - INFO, or WARNING once per order when
        # the gap is structural (crypto): the place-anyway rule in
        # ``_heal_price_decision`` is for naked positions only, and there are
        # days of lead left before the aged cancel - a later pass re-decides.
        stop_price = _usable_stop_price(order)
        if stop_price is None:
            return False
        close_at_market = False
        if partial_target:
            decision = await self._heal_price_decision(
                symbol, position[1], stop_price, leg_order_ids=leg_ids
            )
            if decision is None:
                return False
            close_at_market = decision == "close"
        defer_reason: str | None = None
        quote_unusable: str | None = None
        if not partial_target:
            bid, ask, quote_unusable = await self._heal_usable_quote(symbol)
            if quote_unusable is not None:
                defer_reason = f"no usable quote ({quote_unusable})"
            elif stop_is_through_market(position[1], stop_price, bid=bid, ask=ask):
                defer_reason = "recorded stop is through the market"
            elif self._heal_market_state(symbol) != "open":
                defer_reason = "venue session is not open"
        if defer_reason is not None:
            extra_data = {
                "account_id": self.account_id,
                "symbol": symbol,
                "order_id": order_id,
                "defer_reason": defer_reason,
            }
            # A quote that is STRUCTURALLY unavailable - crypto, where
            # ``get_quote`` is stock-only - can never feed this symbol's
            # checks, so the deferral repeats every pass until Alpaca's
            # aged cancel, after which the lost-stop heal re-places at the
            # recorded level: up to one maintenance interval with no
            # working stop. That gap is designed, but it must not stay
            # silent: WARNING once per order, INFO after.
            # The resize keeps its own dedupe key: its warning says something
            # different (no aged-cancel fallback is coming soon), so an aged
            # warning for the same order must not swallow it.
            warned_key = (
                f"resize:{order_id}" if purpose == _REPLACE_PURPOSE_RESIZE else order_id
            )
            warn_structural = (
                quote_unusable is not None
                and self._heal_quote_gap_is_structural(symbol)
                and warned_key not in self._heal_replace_quote_warned
            )
            if purpose == _REPLACE_PURPOSE_RESIZE:
                # The resize has no aged cancel to fall back on: the oversized
                # stop stays in force and untrailed, and the trailing loop
                # asks again on its next bar. A structural quote gap (crypto)
                # means it never runs, so an operator has to resize by hand.
                if warn_structural:
                    self._heal_replace_quote_warned.add(warned_key)
                    logger.warning(
                        "Alpaca protective-stop resize of %s on %s deferred "
                        "(%s); the quote feed is structurally unavailable for "
                        "this asset class, so the resize can never run - the "
                        "oversized stop stays in force and untrailed until it "
                        "is resized by hand (or Alpaca's ~90-day aged cancel "
                        "lets the lost-stop heal re-place it over the held "
                        "quantity)",
                        order_id,
                        symbol,
                        defer_reason,
                        extra={"data": extra_data},
                    )
                else:
                    logger.info(
                        "Alpaca protective-stop resize of %s on %s deferred "
                        "(%s); the stop stays in force and the trailing loop "
                        "retries on its next bar",
                        order_id,
                        symbol,
                        defer_reason,
                        extra={"data": extra_data},
                    )
                return False
            if warn_structural:
                self._heal_replace_quote_warned.add(order_id)
                logger.warning(
                    "Alpaca protective-stop maintenance: deferring "
                    "replacement of working stop %s on %s (%s); the quote "
                    "feed is structurally unavailable for this asset "
                    "class, so the replace can never run - the stop is "
                    "re-placed only after Alpaca's aged cancel through "
                    "the lost-stop heal, a gap of up to one maintenance "
                    "interval",
                    order_id,
                    symbol,
                    defer_reason,
                    extra={"data": extra_data},
                )
            else:
                logger.info(
                    "Alpaca protective-stop maintenance: deferring "
                    "replacement of working stop %s on %s (%s); the "
                    "aged-cancel lead leaves days",
                    order_id,
                    symbol,
                    defer_reason,
                    extra={"data": extra_data},
                )
            return False
        # Durable intent BEFORE the cancel: ``_heal_replaced_order_ids`` is
        # in-memory, so a crash while the cancel call is in flight (cancel
        # applied, response never processed) would otherwise leave the
        # canceled order reading as an unproven operator cancel on the next
        # process - alerted forever, never healed. An intent for a cancel
        # that never happened is harmless: the order still works, and the
        # intent only matters once that order id reads ``canceled``.
        await asyncio.to_thread(
            record_live_control_audit,
            action=_EXPIRED_STOP_REPLACE_CANCEL_ACTION,
            target_type="alpaca_order",
            target_id=order_id,
            actor="live-runner",
            succeeded=True,
            detail={
                "account_id": self.account_id,
                "symbol": symbol,
                "leg_order_ids": leg_ids,
            },
        )
        try:
            await self._cancel_one(client, cancel_id)
        except Exception as exc:  # except-kind: money-decision
            if await self._cancel_already_gone(client, cancel_id):
                return False
            await self._expired_stop_heal_alert(
                symbol,
                "replace_cancel_failed",
                {"leg_order_ids": leg_ids, "error": repr(exc)},
            )
            return False
        # Every id the broker canceled with the group is ours: a canceled
        # sibling stop leg must read as our replace cancel on the next scan,
        # never as an unproven operator cancel.
        self._heal_replaced_order_ids.update(group_ids)
        # The exit path's budget: giving up here leaves the position without its
        # stop until the next maintenance pass, which cannot bring the
        # take-profit back.
        for _attempt in range(_CANCEL_CONFIRM_ATTEMPTS):
            try:
                remaining = await self._working_book_on_symbol(client, symbol)
                leg_rests = await self._oco_leg_rests(
                    client, symbol, parent, order_id
                )
            except Exception as exc:  # except-kind: money-decision
                await self._expired_stop_heal_alert(
                    symbol,
                    "replace_cancel_pending",
                    {"leg_order_ids": leg_ids, "error": repr(exc)},
                )
                return False
            still_grouped = {
                book_id
                for book_order in remaining
                for candidate in (book_order, *_order_legs(book_order))
                if (
                    book_id := _control_order_id(
                        _order_attr(candidate, "id")
                    )
                )
                is not None
            } & group_ids
            if not still_grouped and not leg_rests:
                break
            await asyncio.sleep(_CANCEL_CONFIRM_INTERVAL_SECONDS)
        else:
            await self._expired_stop_heal_alert(
                symbol,
                "replace_cancel_pending",
                {"leg_order_ids": leg_ids},
            )
            return False
        # The position may have moved while the cancel settled; re-read it.
        # The old stop is already gone, so an unreadable quantity is a
        # possibly-naked position - alert, never return silently.
        try:
            qty = await self._symbol_position_qty(symbol)
        except Exception as exc:  # except-kind: money-decision
            await self._expired_stop_heal_alert(
                symbol,
                "replace_position_unreadable",
                {"leg_order_ids": leg_ids, "error": repr(exc)},
            )
            return False
        if qty is None or _is_flat(qty):
            return False
        if ("sell" if qty > 0 else "buy") != position[1]:
            # The position flipped while the cancel settled. The recorded level
            # was checked against the other side: placed here it would sit
            # through the market and fill at once.
            await self._expired_stop_heal_alert(
                symbol,
                "replace_position_flipped",
                {"leg_order_ids": leg_ids, "stop_price": stop_price},
            )
            return False
        position = (qty, "sell" if qty > 0 else "buy")
        if close_at_market:
            # The target has left the book and the position is fresh. Should the
            # close fail, the intent above lets the next pass decide again.
            await self._heal_close_at_market(
                client,
                symbol,
                position,
                ctx["entry_signal_id"],
                stop_price,
                order_id,
                leg_order_ids=leg_ids,
            )
            return False
        nested_lookup = False
        if take_profit_price is not None:
            # Stop AND take-profit go back as ONE ``oco`` order through the
            # #350 builder: two standalone orders would each reserve the
            # position and the second would be refused - and a lone stop
            # would silently drop the exit target the bracket carried.
            stop_limit_price = None
            if _order_type(order) == "stop_limit":
                try:
                    stop_limit_price = parse_optional(
                        _order_attr(order, "limit_price", None)
                    )
                except MoneyParseError:
                    stop_limit_price = None
            request = self._exit_protection_request(
                {
                    "symbol": symbol,
                    "side": position[1],
                    "stop_price": stop_price,
                    "stop_limit_price": stop_limit_price,
                    "take_profit_price": take_profit_price,
                    "entry_signal_id": ctx["entry_signal_id"],
                },
                abs(qty),
                signal_id=order_id,
            )
            outcome = {
                _REPLACE_PURPOSE_RESIZE: "oco_resized_to_position",
                _REPLACE_PURPOSE_PARTIAL_TARGET: "oco_replaced_after_partial_take_profit",
            }.get(purpose, "oco_replaced_before_aged_cancel")
            nested_lookup = True
        else:
            request = await self._build_reprotect_request(
                symbol,
                qty,
                position[1],
                order,
                leg_key=order_id,
                entry_signal_id=ctx["entry_signal_id"],
            )
            outcome = (
                "stop_resized_to_position"
                if purpose == _REPLACE_PURPOSE_RESIZE
                else "stop_replaced_before_aged_cancel"
            )
        if request is None:
            # The old order is already canceled and the builder alerted why
            # no replacement can be built: put *some* stop back rather than
            # leave the position naked.
            if stop_price is not None:
                await self._restore_stop(client, symbol, stop_price)
            return False
        placed = await self._submit_reprotect_stop(
            client,
            symbol,
            position,
            ctx["entry_signal_id"],
            leg_ids,
            request,
            stop_price,
            outcome=outcome,
            take_profit_price=take_profit_price,
            nested_lookup=nested_lookup,
            routine=purpose == _REPLACE_PURPOSE_RESIZE,
        )
        if not placed:
            if take_profit_price is not None:
                # ``_restore_stop`` puts only the stop back: the bracket's
                # exit target is gone for good and gets its own reason.
                await self._expired_stop_heal_alert(
                    symbol,
                    "take_profit_dropped",
                    {
                        "leg_order_ids": leg_ids,
                        "entry_signal_id": ctx["entry_signal_id"],
                        "take_profit_price": take_profit_price,
                    },
                )
            if stop_price is not None:
                # The old order is already canceled; put *some* stop back at
                # the recorded level rather than leaving the position naked.
                await self._restore_stop(client, symbol, stop_price)
        return placed

    async def _alert_unproven_canceled_stop(
        self,
        client: Any,
        symbol: str,
        position: tuple[float, str],
        found: list[tuple[Any, Any]],
    ) -> None:
        """Alert on a canceled protective order that is not provably aged-out.

        Never heals: an operator cancel and one of our own cancels look
        identical in the listing, so the only safe action is one deduped
        alert - and only when the position is otherwise bare (no working
        stop, no exit in flight, no pending re-protection marker) and the
        ledger still proves the position is an open deployment lot. A cancel
        the exit flow or a sibling fill explains stays silent.
        """
        _qty, side = position
        leg_ids = sorted(
            {
                str(
                    _control_order_id(_order_attr(item, "id"))
                    or _control_order_id(_order_attr(item, "client_order_id"))
                    or "?"
                )
                for _parent, item in found
            }
        )
        try:
            working = await self._working_book_on_symbol(client, symbol)
            oco_legs = await self._resting_oco_legs(client, symbol)
        except Exception:  # except-kind: money-decision
            return
        if (
            self._find_working_stop_order([*working, *oco_legs], symbol, side)
            is not None
        ):
            return
        if self._find_exit_in_flight_order(working, symbol, side) is not None:
            return
        pending_marker = await self._pending_exit_reprotection(
            symbol, leg_order_ids=leg_ids
        )
        if pending_marker is not False:
            return
        status, ctx = await self._heal_ledger_context(
            symbol, position[0], leg_order_ids=leg_ids
        )
        if status != "ok" or ctx is None:
            return
        raw_coid = ""
        for parent, item in found:
            raw_coid = str(
                _order_attr(
                    parent if parent is not None else item,
                    "client_order_id",
                    "",
                )
                or ""
            )
            if raw_coid:
                break
        verified = await self._verified_reprotect_entry(
            _reprotect_entry_candidate(raw_coid)
        )
        entry_candidates = ctx["entry_candidates"]
        if verified is not None and verified in entry_candidates:
            entry_signal_id = verified
        elif len(entry_candidates) == 1:
            entry_signal_id = next(iter(entry_candidates))
        else:
            return
        await self._expired_stop_heal_alert(
            symbol,
            "canceled_stop_unproven",
            {
                "leg_order_ids": leg_ids,
                "entry_signal_id": entry_signal_id,
            },
        )

    async def list_protective_stops(self) -> list[ProtectiveStop]:
        """Working plain stop orders on the reducing side of each open position.

        Only ``stop`` orders count. A stop-limit or a broker-native trailing stop is not
        something a ``stop_price`` replace can move safely, so it is not offered for
        amendment; the caller then reports the position as having no amendable stop.
        """
        client = await self._require_trading_client()
        reducing_sides = await self._protection_sides_by_symbol()
        if not reducing_sides:
            return []
        orders = await self._list_open_orders(client, nested=True)
        orders.extend(await self._list_filled_parents_with_held_legs(client, set(reducing_sides)))
        stops: dict[str, ProtectiveStop] = {}
        unreadable_symbols: set[str] = set()
        for order in orders:
            for candidate in _stop_candidates(order):
                stop = _protective_stop_of(
                    candidate, order, reducing_sides, unreadable_symbols
                )
                if stop is not None:
                    stops[stop.order_id] = stop
        # A symbol with an unreadable stop candidate is ambiguous: listing its
        # readable stops would let trailing amend one while the malformed one
        # stays put. Zero listed stops is the fail-closed answer.
        result = [
            stop for stop in stops.values() if stop.symbol not in unreadable_symbols
        ]
        return result

    async def _list_filled_parents_with_held_legs(
        self, client: Any, symbols: set[str] | None
    ) -> list[Any]:
        """Filled bracket parents that still have a bracket leg resting at the broker.

        Observed on Alpaca paper (2026-11-16): once a bracket entry fills, the stop leg
        stays ``held`` and is absent from every ``status=open`` listing, nested or flat.
        It is only reachable as a leg of the filled parent in a ``status=all`` listing,
        and it can be replaced like any working stop. ``symbols`` scopes the lookup (the
        positions being acted on); ``None`` looks account-wide, which only the orphan sweep
        may ask for: its whole job is symbols that no longer have a position, and an OTO
        entry's stop leg has no take-profit sibling that ``status=open`` would name. The
        page budget bounds even the account-wide history, and there is no default
        scope, so no caller reaches an account-wide scan by omission.

        The listing is newest-first and capped at 500 rows, so one call is only the
        newest 500 orders of the account's whole history - a mature account fills that
        page with terminal orders. A full page therefore pages back over the history
        until a page comes back not full (the end of the history) rather than failing:
        an account that trades a bracket per day reaches 500 orders within two years,
        and a flatten that then failed would leave the position open. The page
        budget is the end of that, and a history of exactly one budget's worth of
        orders cannot be told apart from a longer one, and either way
        the pages past it hold orders this lookup cannot vouch for. A failure to list
        is not swallowed either way: a missing stop would be reported as "no stop" for
        a position that does have one.
        """
        return self._parents_with_resting_legs(
            await self._held_leg_history(client, symbols)
        )

    async def _held_leg_history(
        self, client: Any, symbols: set[str] | None
    ) -> list[Any]:
        """The ``status=all`` page behind ``_list_filled_parents_with_held_legs``."""
        get_orders = getattr(client, "get_orders", None)
        if not callable(get_orders):
            return []
        if symbols is not None and not symbols:
            return []
        after = await self._held_leg_scan_after(symbols)
        return await self._list_orders_status_all(
            client, symbols=symbols, after=after
        )

    async def _held_leg_scan_after(self, symbols: set[str] | None) -> datetime | None:
        """Lower ``submitted_at`` bound for the held-leg ``status=all`` scan.

        Only orders submitted after the symbols' open lots' first entry can
        still be relevant: the held legs belong to entry brackets of
        positions that are open now. The open-lot bound ADVANCES as rounds
        close (an account-wide all-signals bound never did - #350 review),
        and the all-signals bound remains the fail-closed fallback when no
        open lot can be named. The bound is computed PER SYMBOL and the
        scan takes the minimum: a symbol whose ledger shows no open lot -
        an entry fill not yet booked, or ledger/broker drift - keeps its
        own all-signals fallback window instead of inheriting a sibling's
        newer open-lot bound and losing its older held legs (#350 review).
        A symbol with neither bound leaves the scan unbounded
        (``after=None``), and the page cap remains the backstop either way.
        ``symbols=None`` is the account-wide orphan sweep: unbounded by
        design, since its job is symbols that no longer have a position.
        """
        if symbols is None:
            return None
        scoped = {
            str(symbol or "").strip().upper() for symbol in symbols
        }
        scoped.discard("")
        if not scoped:
            return None
        bounds: list[datetime] = []
        for symbol in sorted(scoped):
            bound = await asyncio.to_thread(
                earliest_live_open_lot_entry_timestamp,
                self.account_id,
                {symbol},
            )
            if bound is None:
                bound = await asyncio.to_thread(
                    earliest_live_signal_timestamp,
                    self.account_id,
                    {symbol},
                )
            if bound is None:
                return None
            bounds.append(bound)
        # Margin for clock skew and the signal-to-submit delay: the bound
        # must stay at or before the entry order's own ``submitted_at``.
        return min(bounds) - _ORDER_SCAN_AFTER_MARGIN

    @staticmethod
    def _parents_with_resting_legs(orders: Any) -> list[Any]:
        """Filled bracket parents that still have a leg the sweeps cannot call gone."""
        return [
            order
            for order in orders
            if _order_status(order) == "filled"
            and any(
                _order_status(leg) not in _SWEEP_GONE_LEG_STATUSES
                for leg in _order_legs(order)
            )
        ]

    async def _list_orders_status_all(
        self,
        client: Any,
        *,
        symbols: set[str] | None = None,
        after: datetime | None = None,
    ) -> list[Any]:
        """Every ``status=all`` order, paged backwards with ``until``.

        ``get_orders`` returns at most ``limit`` orders per call and offers no
        page token, so history longer than one page is walked back explicitly:
        each full page moves ``until`` to its oldest ``submitted_at`` plus one
        microsecond and ids already seen are skipped (``until`` is inclusive,
        so a page boundary can repeat orders; the +1µs keeps an order whose
        ``submitted_at`` equals the boundary from being skipped outright if
        Alpaca ever treats the bound as exclusive - the dedupe absorbs the
        overlap either way). A page that cannot advance - a missing
        timestamp, or a full page of already-seen ids - raises, as does
        exceeding ``_ALPACA_ORDER_LOOKUP_MAX_PAGES``: a silently truncated
        ``status=all`` listing is the #174/#350 failure mode - a held stop
        leg or a ``-reprotect`` order read as absent. ``after`` is an
        optional lower bound (orders submitted at/after it) so callers that
        only need recent history do not walk the whole account (#350 review).
        Both callers already return ``[]``/``0`` when the client has no
        ``get_orders`` at all (main's behaviour); the raise below is the
        unreachable fail-closed backstop for a client that loses the method
        between the guard and the call.
        """
        get_orders = getattr(client, "get_orders", None)
        if not callable(get_orders):
            raise RuntimeError("Alpaca client cannot list orders")
        from alpaca.common.enums import Sort
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        collected: list[Any] = []
        seen: set[str] = set()
        until: Any = None
        for _ in range(_ALPACA_ORDER_LOOKUP_MAX_PAGES):
            request = GetOrdersRequest(
                status=QueryOrderStatus.ALL,
                symbols=sorted(symbols) if symbols else None,
                nested=True,
                limit=_ALPACA_HELD_LEG_LOOKUP_LIMIT,
                until=until,
                after=after,
                direction=Sort.DESC,
            )
            result = await asyncio.to_thread(get_orders, filter=request)
            if not isinstance(result, (list, tuple)):
                raise RuntimeError(
                    f"Alpaca order list has an unrecognised shape ({type(result).__name__}); "
                    "refusing to treat it as complete"
                )
            oldest, new_on_page = _scan_orders_page(result, seen, collected)
            if len(result) < _ALPACA_HELD_LEG_LOOKUP_LIMIT:
                return collected
            if (
                oldest is None
                or new_on_page == 0
                or (until is not None and oldest >= until)
            ):
                raise RuntimeError(
                    "Alpaca order pagination cannot advance past "
                    f"{len(collected)} orders; refusing to treat the list "
                    "as complete"
                )
            # ``until`` is inclusive: step one microsecond past the page's
            # oldest timestamp so a boundary order can never fall into the
            # gap between pages; the ``seen`` dedupe absorbs the repeat.
            until = (
                oldest + timedelta(microseconds=1)
                if isinstance(oldest, datetime)
                else oldest
            )
        raise RuntimeError(
            f"Alpaca order history exceeds {_ALPACA_ORDER_LOOKUP_MAX_PAGES} "
            f"pages ({len(collected)} orders); refusing to treat the list "
            "as complete"
        )

    async def _list_resting_legs(
        self, client: Any, *, symbols: set[str] | None
    ) -> list[_RestingLeg]:
        """The bracket legs themselves, the ones no ``status=open`` listing shows (#245).

        A leg in ``pending_cancel`` still rests: its cancel has not settled and it can
        still fill, so a sweep that dropped it would report a clean book while the leg
        was still reserving quantity (#198). Paper keeps an accepted cancel's leg
        listed as ``new`` until it settles (#322), and a leg can read ``new`` in the
        nested listing after reading ``held`` in the open one - a single poll is not
        atomic (#574) - so every status outside ``_SWEEP_GONE_LEG_STATUSES``
        counts as resting, ``done_for_day`` and an unreadable ``""`` included,
        and only a sweep-gone leg is dropped. Each leg comes back with the
        parent it rests under, so a caller can resolve a symbol the leg itself
        does not carry.
        """
        parents = await self._list_filled_parents_with_held_legs(client, symbols)
        return [
            _RestingLeg(leg=leg, parent=parent)
            for parent in parents
            for leg in _order_legs(parent)
            if _order_status(leg) not in _SWEEP_GONE_LEG_STATUSES
        ]

    async def _list_working_book(
        self, client: Any, *, symbols: set[str] | None
    ) -> list[Any]:
        """Every order still resting at the broker, or a hard failure - never a partial book.

        ``status=open`` is not the book on a bracketed position: the stop leg stays
        ``held`` and is absent from every open listing, so a sweep built on it alone
        cannot see the leg - the one order that can still trigger on the position. That
        is the probe's ``orders-still-working``/``NO-STOP-RESTORED`` result: ``held``
        legs of filled parents are added here. The open listing itself is account-wide;
        ``symbols`` scopes the held-leg lookup, and every caller filters the result it
        gets back.
        """
        orders = await self._list_open_orders(client)
        legs = await self._list_resting_legs(client, symbols=symbols)
        return self._merge_held_legs(orders, legs)

    async def _working_book_on_symbol(self, client: Any, symbol: str) -> list[Any]:
        """The working book filtered to *symbol*, held legs placed by their parent.

        A held leg can arrive without a symbol of its own, and the parent it rests
        under is what names the symbol, exactly as the orphan sweep resolves it:
        filtered by the leg's own symbol such a leg reads as "another symbol",
        survives the cancel, its stop goes on reserving the position's quantity,
        and the close is then refused for that reservation - a flatten that cannot
        finish. The leg lookup is scoped to *symbol* already, so a leg without a
        symbol of its own belongs to this flatten; one whose parent names another
        symbol is still left out. A leg is placed by object identity as well as
        by id: the lookup above was scoped to this symbol's parents, so a leg it
        returns belongs here even when its id cannot be read - and dropping it
        would let the flatten close over a protection nobody verified.

        Both comparisons run on ``crypto_pair_key``: the book spells a crypto
        order ``BTC/USD`` while *symbol* is the pair key ``BTCUSD``, so a
        raw-name compare reads an empty book - the protective stop is never
        cancelled and the close is refused for the quantity it still reserves.
        """
        wanted_key = crypto_pair_key(symbol)
        open_orders = await self._list_open_orders(client)
        legs = await self._list_resting_legs(
            client, symbols=_order_lookup_symbols(symbol)
        )
        orders = self._merge_held_legs(open_orders, legs)
        leg_symbols = {
            leg_id: _order_symbol(resting.leg) or _order_symbol(resting.parent)
            for resting in legs
            if (leg_id := _control_order_id(_order_attr(resting.leg, "id"))) is not None
        }
        leg_symbols_by_object = {
            id(resting.leg): _order_symbol(resting.leg) or _order_symbol(resting.parent)
            for resting in legs
        }
        on_symbol = []
        for order in orders:
            order_id = _control_order_id(_order_attr(order, "id"))
            resolved = (
                _order_symbol(order)
                or leg_symbols_by_object.get(id(order))
                or leg_symbols.get(order_id or "", "")
            )
            if crypto_pair_key(resolved) == wanted_key:
                on_symbol.append(order)
        return on_symbol

    @staticmethod
    def _merge_held_legs(
        open_orders: list[Any], legs: Iterable[_RestingLeg]
    ) -> list[Any]:
        """One entry per resting order: the open listing plus the legs it cannot show.

        A broker can list the same leg both ways, and an entry listed twice would hide
        which orders actually remain. An unreadable id cannot be matched, so it is always
        kept - the sweep still has to report it rather than silently drop it.
        """
        orders = list(open_orders)
        listed = {
            order_id
            for order_id in (
                _control_order_id(_order_attr(order, "id")) for order in orders
            )
            if order_id is not None
        }
        for resting in legs:
            leg = resting.leg
            leg_id = _control_order_id(_order_attr(leg, "id"))
            if leg_id is None or leg_id not in listed:
                orders.append(leg)
                if leg_id is not None:
                    listed.add(leg_id)
        return orders

    async def _cancel_already_gone(self, client: Any, order_id: str) -> bool:
        """Whether a refused cancel was for an order that is no longer resting.

        A bracket is an OCO pair: cancelling one leg cancels the other at the broker,
        so the second cancel of the pair is refused for an order the broker has already
        removed (paper probe 2026-11-20: the sibling the take profit took with it reads
        back by id as ``canceled``). That refusal is not a dropped cancel - the read
        below is the proof - and a sweep that reported it as one would fail, and in the
        flatten restore a stop on, every real bracket.

        "Not resting" is not itself the proof: an order also leaves the book by executing,
        and a stop that fills on a position that is already flat opens a short. So the id
        is read back and only an order that left *without executing* counts - in a
        terminal state, and with nothing of its own filled. A broker that cannot find the
        order, a row nobody could read or a quantity nobody could read proves nothing,
        and answers "not gone" so the refusal stands.

        The read is by id, not a fresh listing: a terminal state already proves the order
        is not resting, and the book a re-list would fetch is the page-limited nested
        history - up to 20 requests of 500 rows - which on a mature account is what turns
        one refused bracket cancel into a rate limit, and a rate limit fails the sweep
        closed. A sweep with several refusals must not pay that price per refusal.
        """
        get_order = getattr(client, "get_order_by_id", None)
        if not callable(get_order):
            return False
        # Fail closed: a read that raises proves nothing.
        try:
            order = await asyncio.to_thread(get_order, order_id)
        except Exception:  # except-kind: money-decision
            return False
        if _order_status(order) not in _GONE_WITHOUT_EXECUTING:
            return False
        filled_qty = _order_filled_qty(order)
        return filled_qty is not None and filled_qty <= 0.0

    def round_stop_price(self, stop: ProtectiveStop, price: float) -> float:
        value = float(price)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(
                f"Invalid stop price for {stop.symbol}: {price!r}; refusing to amend."
            )
        tick = _alpaca_tick(value)
        # Away from the market: never tighter than the computed stop.
        rounding = ROUND_FLOOR if stop.side == "sell" else ROUND_CEILING
        # Float noise is removed first (101.96999999999998 is 101.97): flooring
        # the raw float would otherwise give away a whole tick to a rounding
        # artefact of the stop arithmetic.
        rounded = float(Decimal(repr(round(value, 8))).quantize(tick, rounding=rounding))
        if rounded <= 0:
            raise ValueError(
                f"Stop price for {stop.symbol} rounds to {rounded!r}; refusing to amend."
            )
        return rounded

    async def amend_protective_stop(
        self, stop: ProtectiveStop, new_stop_price: float
    ) -> ProtectiveStop:
        price = self.round_stop_price(stop, new_stop_price)
        client = await self._require_trading_client()
        replace = getattr(client, "replace_order_by_id", None)
        if not callable(replace):
            raise RuntimeError("Alpaca client cannot replace an order by id")
        async with self._order_book_lock():
            replaced = await asyncio.to_thread(
                replace,
                stop.order_id,
                # Carry the original client order id through the replace: a
                # fresh one would drop the ``-reprotect`` attribution marker
                # and every later pass would read our own stop as foreign.
                order_data=ReplaceOrderRequest(
                    stop_price=price,
                    client_order_id=stop.client_order_id or None,
                ),
            )
        new_order_id = _control_order_id(_order_attr(replaced, "id"))
        confirmed_price = parse_optional(_order_attr(replaced, "stop_price", None))
        if (
            new_order_id is None
            or confirmed_price is None
            or not math.isclose(confirmed_price, price, rel_tol=0.0, abs_tol=1e-9)
        ):
            # Not a confirmed amendment. The broker's own state decides what is in force; the
            # caller re-reads it on its next pass instead of trusting this response.
            raise RuntimeError(
                f"Alpaca did not confirm the stop replacement for {stop.symbol} "
                f"(order_id={new_order_id!r}, stop_price={confirmed_price!r}, "
                f"requested={price!r})"
            )
        # #144: replacing an order gives it a NEW broker order id, so the leg-order-id ->
        # signal map this adapter learned for the old id is stale from this moment on. The
        # replaced order here is the bracket's stop leg whenever the pre-replacement id was
        # learned as a leg, so its fill is re-learned against the same parent signal here
        # rather than waiting for the next adapter connect (the only other pass).
        previous_leg_key = _bracket_leg_key(stop.order_id)
        new_leg_key = _bracket_leg_key(new_order_id)
        parent_signal_id = (
            self._bracket_leg_order_id_to_signal_id.pop(previous_leg_key, None)
            if previous_leg_key is not None
            else None
        )
        if parent_signal_id is not None and new_leg_key is not None:
            self._bracket_leg_order_id_to_signal_id[new_leg_key] = parent_signal_id
            logger.info(
                "Amended Alpaca stop leg re-registered against its parent signal",
                extra={
                    "data": {
                        "parent_signal_id": parent_signal_id,
                        "previous_leg_order_id": str(stop.order_id),
                        "leg_order_id": str(new_order_id),
                        "symbol": stop.symbol,
                    }
                },
            )
        return ProtectiveStop(
            order_id=new_order_id,
            symbol=stop.symbol,
            side=stop.side,
            stop_price=confirmed_price,
            qty=stop.qty,
            client_order_id=str(
                _order_attr(replaced, "client_order_id", "")
                or stop.client_order_id
                or ""
            ),
        )

    async def resize_protective_stop(self, stop: ProtectiveStop) -> bool:
        """Resize a stop that covers more than the position holds (#258).

        Alpaca refuses a quantity change on a bracket or OCO leg (paper probe
        2026-12-14: ``42210000 qty cannot be changed for advanced orders``),
        so the resize is the maintenance pass's aged-stop replacement run on
        this one stop: every safety check of the heal (working book, exit in
        flight, pending exit marker, ledger proof, entry attribution, quote,
        session, through-market), a durable cancel intent, the cancel, a wait
        for the whole protection group to leave the book, a re-read of the
        position and one replacement - an ``oco`` when a take-profit sibling
        still rests - over the quantity actually held. A crash after the
        cancel leaves a cancel the next maintenance pass heals as its own;
        a refused placement puts a stop back at the recorded level.

        Takes the account order-placement lock (bounded wait) and then
        ``_order_book_lock``, the order every Alpaca order-placing path uses.
        """
        symbol = str(stop.symbol or "").strip().upper()
        client = await self._require_trading_client()
        try:
            async with account_order_placement(
                self.order_placement_account_id,
                timeout=_EXPIRED_STOP_HEAL_LOCK_TIMEOUT_SECONDS,
            ), self._order_book_lock():
                qty = await self._symbol_position_qty(symbol)
                if qty is None or _is_flat(qty):
                    return False
                position = (qty, "sell" if qty > 0 else "buy")
                if position[1] != stop.side:
                    return False
                if abs(abs(qty) - round(abs(qty))) > self.position_qty_tolerance(symbol):
                    # The replacement is a GTC or OCO order, which Alpaca
                    # refuses for a fraction: after the cancel neither it nor
                    # the restore could be placed.
                    logger.warning(
                        "Alpaca protective-stop resize of %s on %s skipped: the "
                        "position is fractional and no replacement could cover it",
                        stop.order_id,
                        symbol,
                        extra={
                            "data": {
                                "account_id": self.account_id,
                                "symbol": symbol,
                                "order_id": stop.order_id,
                            }
                        },
                    )
                    return False
                found = self._resize_candidate(
                    await self._listed_working_orders(client, {symbol}),
                    symbol,
                    stop.order_id,
                )
                if found is None:
                    return False
                parent, item = found
                try:
                    stop_qty = parse_optional(_order_attr(item, "qty", None))
                except MoneyParseError:
                    # A present-but-unreadable quantity is not "no
                    # over-coverage": refuse the resize, but leave a trace -
                    # the caller only sees False and the trailing loop's
                    # pause would not say why.
                    logger.warning(
                        "Alpaca protective-stop resize of %s on %s skipped: "
                        "the stop's quantity is unreadable",
                        stop.order_id,
                        symbol,
                        extra={
                            "data": {
                                "account_id": self.account_id,
                                "symbol": symbol,
                                "order_id": stop.order_id,
                                "qty_raw": _order_attr(item, "qty", None),
                            }
                        },
                    )
                    return False
                if not protective_stop_is_oversized(stop_qty, qty):
                    # Nothing to resize any more (a leg filled, or the stop was
                    # resized elsewhere since the caller read it).
                    return False
                return await self._replace_expiring_stop(
                    client,
                    symbol,
                    position,
                    [(parent, item)],
                    purpose=_REPLACE_PURPOSE_RESIZE,
                )
        except AccountOrderLockTimeoutError:
            logger.warning(
                "Alpaca protective-stop resize skipped: the account "
                "order-placement lock stayed busy; the caller retries",
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "symbol": symbol,
                        "stop_order_id": stop.order_id,
                    }
                },
            )
            return False

    @staticmethod
    def _resize_candidate(
        orders: list[Any], symbol: str, order_id: str
    ) -> tuple[Any | None, Any] | None:
        """``(parent, stop)`` for the working stop ``order_id`` on ``symbol``.

        ``parent`` is the order the stop is a leg of (a filled bracket, or an
        ``oco`` whose parent is the take-profit) and ``None`` for a
        standalone stop - the protection group ``_replace_expiring_stop``
        cancels and re-places together.
        """
        for parent, item in AlpacaLiveAdapter._iter_working_items(orders, symbol):
            if _control_order_id(_order_attr(item, "id")) != order_id:
                continue
            if _order_type(item) not in {"stop", "stop_limit"}:
                return None
            return (None if item is parent else parent), item
        return None

    async def get_positions(self) -> list[dict[str, Any]]:
        """Return open positions with pricing and unrealized PnL."""
        if not self._connected or self._trading_client is None:
            await self.connect()
        # Re-read after the await, for the same reason as `get_balance`: a
        # `connect()` that left the client unset must raise, not AttributeError.
        trading_client = self._trading_client
        if trading_client is None:
            raise RuntimeError(
                "Alpaca adapter must be connected before listing positions"
            )
        rows = await asyncio.to_thread(trading_client.get_all_positions)
        payload: list[dict[str, Any]] = []
        for row in rows:
            raw_qty = getattr(row, "qty", None)
            entry: dict[str, Any] = {
                "symbol": str(getattr(row, "symbol", "")).strip().upper(),
                "qty": _display_float(raw_qty),
                "entry_price": parse_money(getattr(row, "avg_entry_price", None)),
            }
            entry["current_price"] = _optional_display_money(
                getattr(row, "current_price", None), entry, "current_price"
            )
            entry["unrealized_pnl"] = _optional_display_money(
                getattr(row, "unrealized_pl", None), entry, "unrealized_pnl"
            )
            if raw_qty is None or not _is_parseable_qty(raw_qty):
                # Keep the coercion for display consumers, but remember that the
                # broker's value could not be read: the risk paths that decide
                # whether an account is flat must fail closed rather than treat
                # it as a zero position.
                entry["qty_unparseable"] = True
                entry["qty_raw"] = raw_qty
            payload.append(entry)
        return payload

    def _trade_update_fill_order(self, data: Any) -> tuple[str, Any, Any] | None:
        """The ``(event, order, client_order_id_text)`` of a fill event, or ``None``.

        Split from the signal resolution below because a bracket leg's fill is a fill event whose
        client order id names no signal of ours (#144): the order id decides that case, so the
        event has to be readable before any client order id is interpreted.
        """
        event = str(getattr(data, "event", "")).lower()
        if event not in {"fill", "partial_fill"}:
            return None

        order = getattr(data, "order", None)
        if order is None:
            logger.warning("Trade update without order payload")
            return None

        client_order_id = getattr(order, "client_order_id", "")
        if not client_order_id:
            logger.warning("Trade update missing client_order_id")
            return None
        return event, order, client_order_id

    async def _record_bracket_leg_fill(
        self,
        parent_signal_id: str,
        data: Any,
        order: Any,
        *,
        broker_order_id: str,
        event: str,
    ) -> None:
        """Book one bracket leg fill against the parent signal's deployment ledger (#144).

        The dedupe key is derived from the leg's own broker order id and its cumulative filled
        quantity - the ONE derivation this path and the reconciliation pass below share, so a fill
        the stream stored is a skip there rather than a second row, whichever of the two sees the
        fill first. Alpaca's per-fill ``execution_id`` is deliberately NOT used for a leg: the
        reconciliation pass reads the leg off the parent order, where no execution id exists, and
        two derivations for one fill would let the same fill be stored twice.
        """
        skip, filled_qty_value = self._resolve_trade_update_qty(
            data,
            order,
            event=event,
            client_order_id=_order_attr(order, "client_order_id"),
        )
        if skip:
            return
        cumulative_filled_qty = parse_optional(getattr(order, "filled_qty", None))
        broker_cumulative_filled_qty = (
            0.0 if cumulative_filled_qty is None else cumulative_filled_qty
        )
        # The event's OWN quantity, not the cumulative fallback `_resolve_trade_update_qty` may
        # have substituted: only that proves this fill is the whole leg.
        event_qty = getattr(data, "qty", None)
        if event_qty is None:
            event_qty = getattr(data, "filled_qty", None)
        actual_price, price_observed = _resolve_fill_price(
            (getattr(data, "fill_price", None), getattr(data, "price", None)),
            order_avg_price=getattr(order, "filled_avg_price", None),
            event_qty=event_qty,
            cumulative_qty=broker_cumulative_filled_qty,
        )
        event_filled_qty = parse_optional(filled_qty_value)
        filled_qty = 0.0 if event_filled_qty is None else event_filled_qty
        raw_fill_ts = getattr(data, "timestamp", None)
        fill_ts = _broker_fill_timestamp(
            raw_fill_ts, getattr(order, "filled_at", None), getattr(order, "updated_at", None)
        )
        execution_id = str(getattr(data, "execution_id", "") or "")
        dedupe_key = ledger_writer.alpaca_fill_dedupe_key(
            # Empty on purpose: see the docstring - the leg's id and cumulative quantity are the
            # identity a reconciliation pass can reproduce without an execution id.
            execution_id="",
            broker_order_id=broker_order_id,
            event=_LEG_FILL_EVENT_LABEL,
            cumulative_filled_qty=broker_cumulative_filled_qty,
            raw_timestamp=raw_fill_ts,
            filled_qty=filled_qty,
        )
        if dedupe_key is None:
            logger.warning(
                "Alpaca bracket leg fill carries no execution id, no cumulative leg quantity and "
                "no usable timestamp; refusing to derive a dedupe key that could count it twice "
                "or drop a sibling. reconcile_executions backfills it from the parent order",
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "parent_signal_id": parent_signal_id,
                        "leg_order_id": broker_order_id,
                        "event": event,
                    }
                },
            )
            return
        if fill_ts is None:
            logger.warning(
                "Alpaca bracket leg fill carries no usable timestamp on the event or its order; "
                "no execution row was stored (never an invented time), so the deployment's "
                "ledger still counts the closed shares until the next adapter connect runs "
                "reconciliation and the leg reports a fill time",
                extra={
                    "data": {
                        "account_id": self.account_id,
                        "parent_signal_id": parent_signal_id,
                        "leg_order_id": broker_order_id,
                        "event": event,
                        "execution_id": execution_id,
                        "filled_qty": filled_qty,
                    }
                },
            )
            return
        persisted_qty = await ledger_writer.record_broker_close(
            record_live_broker_side_close_fill=record_live_broker_side_close_fill,
            parent_signal_id=parent_signal_id,
            close_reason=_bracket_leg_close_reason(order),
            filled_qty=filled_qty,
            actual_price=actual_price,
            actual_price_observed=price_observed,
            commission=_known_commission(order),
            timestamp=fill_ts,
            broker_order_id=broker_order_id,
            # The leg's broker cumulative caps the booking inside the insert: a
            # delayed event whose slice a reconcile pass already covered is skipped
            # there rather than double-counted here.
            cumulative_filled_qty=(
                broker_cumulative_filled_qty
                if broker_cumulative_filled_qty > 0.0
                else None
            ),
            cumulative_avg_price=_positive_finite(
                getattr(order, "filled_avg_price", None)
            ),
            dedupe_key=dedupe_key,
            # The leg's own side, cross-checked against the side the parent's action implies: a
            # leg that would extend the position is refused, not recorded.
            close_side=_order_side(order),
            order_type=_order_type(order) or None,
            requested_qty=_requested_order_qty(order),
        )
        logger.info(
            (
                "Persisted Alpaca bracket leg close fill"
                if persisted_qty > 0.0
                else "No new Alpaca bracket leg close fill persisted "
                "(duplicate or refused; the reason is logged by the insert path)"
            ),
            extra={
                "data": {
                    "parent_signal_id": parent_signal_id,
                    "close_signal_id": broker_close_signal_id(parent_signal_id),
                    "leg_order_id": broker_order_id,
                    "close_reason": _bracket_leg_close_reason(order),
                    "event": event,
                    "filled_qty": filled_qty,
                    "persisted_qty": persisted_qty,
                    "actual_price": actual_price,
                    "actual_price_observed": price_observed,
                    "broker_cumulative_filled_qty": broker_cumulative_filled_qty,
                }
            },
        )

    def _resolve_trade_update_qty(
        self,
        data: Any,
        order: Any,
        *,
        event: str,
        client_order_id: Any,
    ) -> tuple[bool, Any]:
        filled_qty_value = getattr(data, "qty", None)
        if filled_qty_value is None:
            filled_qty_value = getattr(data, "filled_qty", None)
        if filled_qty_value is None:
            # Per-event quantity. `order.filled_qty` is CUMULATIVE in alpaca-py and
            # must not be persisted per partial-fill event (double counting).
            if event == "partial_fill":
                logger.warning(
                    "Partial fill without per-event qty; skipping to avoid "
                    "double-counting cumulative order.filled_qty",
                    extra={"data": {"client_order_id": str(client_order_id)}},
                )
                return True, None
            filled_qty_value = getattr(order, "filled_qty", None)
        return False, filled_qty_value

    async def _persist_execution_fill(
        self,
        execution: LiveExecution,
        cumulative_filled_qty: float | None,
    ) -> float:
        # ``cumulative_filled_qty`` is the broker's stated order cumulative,
        # ``None`` when the order carried none: only absence takes the plain
        # insert; a stated non-finite or non-positive cumulative is refused
        # inside ``record_fill`` (fail closed, logged at ERROR).
        return (
            await ledger_writer.record_fill(
                execution,
                cumulative_filled_qty=cumulative_filled_qty,
                save_live_execution=save_live_execution,
                save_live_execution_up_to_cumulative=(
                    save_live_execution_up_to_cumulative
                ),
                account_id=self.account_id,
            )
        ).persisted_qty

    async def _watchdog_signal_owned_by_this_account(self, signal_uuid: UUID) -> bool:
        """Whether ``signal_uuid`` belongs to a deployment on this account (#524).

        The stream watchdog's marker alert is account-scoped: a terminal
        update can name a UUID that belongs to another account's deployment
        (the same cross-account gap #429 closed for fills). An unresolvable
        account fails closed - no alert - matching the metadata read's own
        failure handling below.
        """
        try:
            signal_account_id = await asyncio.to_thread(
                get_live_signal_account_id, str(signal_uuid)
            )
        except Exception as exc:  # except-kind: money-decision
            logger.debug(
                "Alpaca exit re-protection watchdog could not resolve the "
                "account of signal %s: %r",
                signal_uuid,
                exc,
            )
            return False
        return signal_account_id is not None and str(signal_account_id) == str(
            self.account_id
        )

    async def _maybe_watchdog_exit_reprotection(self, data: Any) -> None:
        """Alert on a terminal update of an exit order whose marker pends.

        Maintainer decision (2026-11-22): the stream watchdog ALERTS ONLY -
        order placement was removed from this path because replaying the
        marker here raced the exit path's own cancel/submit/re-place under
        ``_order_book_lock``. Re-placement happens exclusively in the
        connect-time recovery task (``_run_exit_reprotection_recovery``),
        which takes the account order-placement lock and then
        ``_order_book_lock``. A terminal update that is not ``filled`` - or
        a ``filled`` update short of the recorded exit quantity - is the
        expiry/under-fill case this alert exists for; a fully filled exit
        leaves the marker for the connect replay to verify coverage and
        spend. Deduped per (signal, order) for the process lifetime: a
        replay that cannot run stays alerted, not silent.
        """
        order = getattr(data, "order", None)
        if order is None:
            return
        status = _order_status(order)
        if status not in _TERMINAL_ORDER_STATUSES:
            return
        client_order_id = getattr(order, "client_order_id", "")
        try:
            signal_uuid = UUID(str(client_order_id))
        except (TypeError, ValueError, AttributeError):
            return
        # #524: the marker alert is account-scoped. A terminal update can name
        # a UUID that belongs to another account's deployment (the same
        # cross-account gap #429 closed for fills); resolve the signal's
        # account before reading its re-protection metadata or alerting.
        if not await self._watchdog_signal_owned_by_this_account(signal_uuid):
            return
        try:
            metadata = await asyncio.to_thread(
                get_live_signal_metadata, str(signal_uuid)
            )
        except Exception as exc:  # except-kind: money-decision
            logger.debug(
                "Alpaca exit re-protection watchdog could not read signal "
                "%s metadata: %r",
                signal_uuid,
                exc,
            )
            return
        if not isinstance(metadata, dict):
            return
        marker = metadata.get(EXIT_REPROTECTION_METADATA_KEY)
        if not isinstance(marker, dict):
            return
        if (
            str(metadata.get("risk_sizing_mode") or "")
            != EXIT_ONLY_RISK_SIZING_MODE
        ):
            return
        broker_order_id = _control_order_id(_order_attr(order, "id")) or ""
        dedupe_key = f"{signal_uuid}:{broker_order_id}"
        if dedupe_key in self._reprotect_exit_alert_seen:
            return
        self._reprotect_exit_alert_seen.add(dedupe_key)
        symbol = _order_symbol(order)
        # A "filled" status is only quiet when the fill provably covers the
        # recorded exit quantity; anything less - or any other terminal
        # status - means shares may be naked until the next connect's
        # replay (or an operator) acts.
        exit_qty = marker.get("exit_qty")
        filled_qty: float | None
        try:
            filled_qty = parse_money(_order_attr(order, "filled_qty", None))
        except MoneyParseError:
            # Unreadable is not "filled 0.0" and not "filled in full": it is never quiet
            # (``fully_filled`` needs a number) and the alert reports it as unknown (#721).
            filled_qty = None
        tolerance = (
            self.position_qty_tolerance(symbol) if symbol else 0.0
        )
        fully_filled = (
            status == "filled"
            and filled_qty is not None
            and isinstance(exit_qty, (int, float))
            and math.isfinite(float(exit_qty))
            and filled_qty + tolerance >= float(exit_qty)
        )
        if fully_filled:
            # Nothing to alert: the marker stays for the connect replay,
            # which verifies coverage and spends it.
            return
        logger.error(
            "ALERT: Alpaca exit order for %s reached terminal status %r "
            "(filled_qty=%s) while its re-protection marker is pending; "
            "protection is NOT re-placed from the stream - the connect-time "
            "recovery replays the marker under the account order lock. "
            "Reconcile manually if the remainder is unprotected",
            symbol or "?",
            status,
            filled_qty,
            extra={
                "data": {
                    "account_id": self.account_id,
                    "alert": "exit_reprotection_pending",
                    "signal_id": str(signal_uuid),
                    "symbol": symbol,
                    "broker_order_id": broker_order_id,
                    "status": status,
                    "filled_qty": filled_qty,
                    "exit_qty": exit_qty,
                }
            },
        )

    def _flatten_in_flight_match(self, order: Any) -> bool:
        """Whether ``order``'s fill can only be an in-flight flatten's.

        ``close_position`` accepts no client order id, so its fill arrives
        with a broker UUID that names no signal; the broker order id is only
        remembered after the HTTP response, and the stream - on its own loop -
        can process the fill first. A market order on the recorded reducing
        side of a symbol whose flatten is still inside the attribution
        window is that flatten's fill (#350 review). Anything else - a
        resting order type, the wrong side, a stale marker - falls through
        to the normal attribution paths.
        """
        key = _flatten_marker_key(_order_symbol(order))
        entry = self._flatten_in_flight.get(key)
        if entry is None:
            return False
        marked_at, reducing_side = entry
        if time.monotonic() - marked_at > _FLATTEN_IN_FLIGHT_TTL_SECONDS:
            self._flatten_in_flight.pop(key, None)
            return False
        if _order_type(order) != "market":
            return False
        if reducing_side is not None and _order_side(order) != reducing_side:
            return False
        return True

    def _record_flatten_fill(
        self,
        order: Any,
        *,
        broker_order_id: str,
        client_order_id: Any,
        event: str,
    ) -> None:
        """Classify a fill of a flatten order this adapter submitted (#350).

        ``close_position`` orders carry a broker-generated
        ``client_order_id`` that names no signal, so without this path every
        routine kill-switch / STOPPED flatten fill raised the ERROR
        unattributed-fill alert. The broker order id was remembered under
        ``_order_book_lock`` when the flatten ran - or the fill matched the
        in-flight marker when it arrived first - so the fill is attributed
        to the flatten: the ``ledger_reconciliation_required`` audit row is
        still written - a flatten IS a reconciliation event (#144) - once
        per broker order id at WARNING, never the ERROR unattributed
        alert. In-memory only: a flatten fill delivered after a restart
        still alerts (fail-closed).
        """
        # Once per flag key across every reconciliation cause: an order already
        # flagged foreign/unattributed/flatten must not be re-flagged under a
        # different cause on a redelivery.
        if broker_order_id in self._reconciliation_flagged_ids:
            return
        symbol = _order_symbol(order)
        ledger_writer.flag_reconciliation(
            account_id=self.account_id,
            symbol=symbol,
            cause=LedgerReconciliationCause.ALPACA_FLATTEN_FILL,
            detail={
                "client_order_id": str(client_order_id or ""),
                "broker_order_id": broker_order_id,
                "order_type": _order_type(order),
                "event": event,
            },
            flag_live_ledger_reconciliation=flag_live_ledger_reconciliation,
        )
        self._reconciliation_flagged_ids.add(broker_order_id)
        logger.warning(
            "Alpaca flatten fill for %s (order %s) classified for ledger "
            "reconciliation; the broker position is flat",
            symbol or "?",
            broker_order_id,
            extra={
                "data": {
                    "account_id": self.account_id,
                    "symbol": symbol,
                    "broker_order_id": broker_order_id,
                }
            },
        )

    async def _on_trade_update(self, data: Any) -> None:
        try:
            await self._maybe_watchdog_exit_reprotection(data)
            fill = self._trade_update_fill_order(data)
            if fill is None:
                return
            event, order, client_order_id = fill
            raw_broker_order_id = getattr(order, "id", None)
            broker_order_id = _normalize_broker_order_id(raw_broker_order_id)
            if broker_order_id is None:
                logger.warning(
                    "Trade update missing valid broker order id",
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "client_order_id": str(client_order_id),
                            "broker_order_id": str(raw_broker_order_id or ""),
                        }
                    },
                )
                return

            # A flatten (kill-switch / STOPPED) order's fill is attributed by
            # the broker order id remembered at submit time - its
            # client_order_id names no signal and must not reach the
            # unattributed-fill ERROR (#350 review).
            if broker_order_id in self._flatten_order_ids:
                self._record_flatten_fill(
                    order,
                    broker_order_id=broker_order_id,
                    client_order_id=client_order_id,
                    event=event,
                )
                return

            # #144: a bracket leg's fill closes this signal's position. Booked BEFORE the
            # client_order_id path below, because a leg may carry the parent's client order id -
            # and booking that against the parent signal would ADD the leg's quantity to the
            # long side (the ledger signs by the parent signal's action) instead of reducing
            # it, leaving the ledger further from the broker position than before.
            parent_signal_id = self._parent_signal_id_for_broker_order(broker_order_id)
            if parent_signal_id is not None:
                await self._record_bracket_leg_fill(
                    parent_signal_id,
                    data,
                    order,
                    broker_order_id=broker_order_id,
                    event=event,
                )
                if event == "partial_fill" and "stop" not in _order_type(order):
                    # Alpaca just cancelled this position's stop (#920): the next
                    # maintenance tick acts instead of the next heal interval.
                    self._partial_target_pending.add(_order_symbol(order))
                return

            try:
                signal_uuid = UUID(str(client_order_id))
            except ValueError:
                if await self._handle_reprotect_trade_update(
                    data,
                    order,
                    client_order_id,
                    broker_order_id=broker_order_id,
                    event=event,
                ):
                    return
                logger.warning(
                    "Trade update client_order_id is not a UUID",
                    extra={"data": {"client_order_id": str(client_order_id)}},
                )
                return

            # #429: a fill is booked only against a signal that exists AND
            # belongs to a deployment on this account. Alpaca gives each OCO
            # leg its own UUID-shaped client order id, so a re-placed stop leg
            # whose id registration was lost - or a foreign process's order on
            # the same account - arrives here naming a signal that is unknown
            # or another account's. Persisting it would write an execution
            # against a signal this account does not own; flag the account for
            # reconciliation instead (#277's never-guess rule).
            signal_account_id = await asyncio.to_thread(
                get_live_signal_account_id, str(signal_uuid)
            )
            if signal_account_id is None or str(signal_account_id) != str(self.account_id):
                # Only a fill whose client order id names NO signal can be the
                # flatten fill that outran its remembered broker order id; a
                # signal that exists on another account is foreign and keeps
                # the ERROR even when the marker's symbol/side match (#429).
                if signal_account_id is None and self._flatten_in_flight_match(order):
                    self._record_flatten_fill(
                        order,
                        broker_order_id=broker_order_id,
                        client_order_id=client_order_id,
                        event=event,
                    )
                    return
                self._alert_foreign_order_fill(
                    order,
                    client_order_id=client_order_id,
                    broker_order_id=broker_order_id,
                )
                return

            skip, filled_qty_value = self._resolve_trade_update_qty(
                data, order, event=event, client_order_id=client_order_id
            )
            if skip:
                return

            cumulative_filled_qty = parse_optional(getattr(order, "filled_qty", None))
            broker_cumulative_filled_qty = (
                0.0 if cumulative_filled_qty is None else cumulative_filled_qty
            )
            # The event's OWN quantity, not the cumulative fallback `_resolve_trade_update_qty`
            # may have substituted: only that proves this fill is the whole order.
            event_qty = getattr(data, "qty", None)
            if event_qty is None:
                event_qty = getattr(data, "filled_qty", None)
            # The quantity is still recorded when no price is usable - a fill the database never
            # saw is how a duplicate order gets submitted - but at 0.0 with a verdict that says so.
            actual_price, price_observed = _resolve_fill_price(
                (getattr(data, "fill_price", None), getattr(data, "price", None)),
                order_avg_price=getattr(order, "filled_avg_price", None),
                event_qty=event_qty,
                cumulative_qty=broker_cumulative_filled_qty,
            )

            event_filled_qty = parse_optional(filled_qty_value)
            filled_qty = 0.0 if event_filled_qty is None else event_filled_qty
            # alpaca-py has no commission field on TradeUpdate or Order; a crypto fee is only
            # known once its ``CFEE`` activity posts (in delayed batches) and is backfilled,
            # so here it is unknown unless it is a known zero (#124).
            commission = _known_commission(order)
            raw_fill_ts = getattr(data, "timestamp", None)
            fill_ts = _broker_fill_timestamp(
                raw_fill_ts, getattr(order, "filled_at", None), getattr(order, "updated_at", None)
            )

            execution_id = str(getattr(data, "execution_id", "") or "")
            dedupe_key = ledger_writer.alpaca_fill_dedupe_key(
                execution_id=execution_id,
                broker_order_id=broker_order_id,
                event=event,
                cumulative_filled_qty=broker_cumulative_filled_qty,
                raw_timestamp=raw_fill_ts,
                filled_qty=filled_qty,
            )
            if dedupe_key is None:
                logger.warning(
                    "Alpaca fill carries no execution id, no cumulative order quantity and no "
                    "usable timestamp; refusing to derive a dedupe key that could count it "
                    "twice or drop a sibling. reconcile_executions backfills it from the order",
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "client_order_id": str(client_order_id),
                            "broker_order_id": broker_order_id,
                            "event": event,
                        }
                    },
                )
                return

            if fill_ts is None:
                logger.warning(
                    "Alpaca fill carries no usable timestamp on the event or its order; no "
                    "execution row was stored (never an invented time), so the local filled "
                    "quantity understates the broker's until the next adapter connect runs "
                    "reconciliation and the order reports a fill time",
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "client_order_id": str(client_order_id),
                            "broker_order_id": broker_order_id,
                            "event": event,
                            "execution_id": execution_id,
                            "filled_qty": filled_qty,
                            "broker_cumulative_filled_qty": broker_cumulative_filled_qty,
                        }
                    },
                )
                return

            execution = LiveExecution(
                signal_id=signal_uuid,
                actual_price=actual_price,
                actual_price_observed=price_observed,
                filled_qty=filled_qty,
                commission=commission,
                timestamp=fill_ts,
                broker_order_id=broker_order_id,
                dedupe_key=dedupe_key,
                order_type=_order_type(order) or None,
                requested_qty=_requested_order_qty(order),
            )
            persisted_qty = await self._persist_execution_fill(
                execution, cumulative_filled_qty
            )
            logger.info(
                (
                    "Persisted Alpaca execution fill"
                    if persisted_qty > 0.0
                    else "Skipped duplicate Alpaca execution fill"
                ),
                extra={
                    "data": {
                        "signal_id": str(execution.signal_id),
                        "execution_id": str(execution.id),
                        "event": event,
                        "actual_price": actual_price,
                        "actual_price_observed": price_observed,
                        "commission": commission,
                        "filled_qty": filled_qty,
                        "persisted_qty": persisted_qty,
                        "broker_cumulative_filled_qty": broker_cumulative_filled_qty,
                        "broker_order_id": broker_order_id,
                    }
                }
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Failed to process trade update",
                extra={"data": {"account_id": self.account_id, "error": str(exc)}},
            )

    async def listen_executions(self) -> None:
        if not self._connected or self._trading_stream is None:
            await self.connect()

        backoff_seconds = 2
        while True:
            try:
                if self._trading_stream is None:
                    from alpaca.trading.stream import TradingStream

                    self._trading_stream = TradingStream(
                        self.api_key, self.secret_key, paper=self.paper
                    )
                # #78: subscribe exactly once per stream instance —
                # re-subscribing on every reconnect fires duplicate fill
                # callbacks (double-counted PnL/exposure).
                if self._subscribed_stream is not self._trading_stream:
                    self._trading_stream.subscribe_trade_updates(self._on_trade_update)
                    self._subscribed_stream = self._trading_stream
                # NOTE: TradingStream.run is blocking sync; it occupies one
                # executor thread for the stream lifetime (no asyncio-native
                # alternative in alpaca-py). The thread is released when run
                # returns/raises; on error the stream is stopped below before
                # discard so a healthy stream never leaks a thread per retry.
                # Bound above in the `is None` branch and re-assigned on
                # reconnect, so mypy still sees `Any | None` here even though the
                # `is None` check just established it.
                await asyncio.to_thread(self._trading_stream.run)  # type: ignore[union-attr]
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # except-kind: loop-survival
                logger.warning(
                    "Alpaca trade stream disconnected, retrying",
                    extra={
                        "data": {
                            "account_id": self.account_id,
                            "error": str(exc),
                            "retry_in_seconds": backoff_seconds,
                        }
                    },
                )
                stream = self._trading_stream
                self._trading_stream = None
                if self._subscribed_stream is stream:
                    self._subscribed_stream = None
                if stream is not None:
                    stop_ws = getattr(stream, "stop_ws", None)
                    stop = getattr(stream, "stop", None)
                    try:
                        if callable(stop_ws):
                            result = stop_ws()
                            if inspect.isawaitable(result):
                                await result
                        elif callable(stop):
                            result = stop()
                            if inspect.isawaitable(result):
                                await result
                    except Exception as exc:  # except-kind: loop-survival
                        logger.warning(
                            "Alpaca trading stream stop failed during disconnect",
                            extra={"data": {"error": str(exc)}},
                        )
                await asyncio.sleep(backoff_seconds)
                backoff_seconds = min(backoff_seconds * 2, 30)
            else:
                # #78: a clean run() return must not spin — back off before
                # re-subscribing (reconnect storm) and reset the backoff.
                await asyncio.sleep(backoff_seconds)
                backoff_seconds = 2
