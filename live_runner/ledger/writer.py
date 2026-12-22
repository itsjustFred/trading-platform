"""One ledger writer shared by the Alpaca and cTrader live adapters (G02).

Both adapters used to carry their own copy of the same four jobs: persist a
fill, book a broker-side close, raise a reconciliation flag, and derive the
dedupe key stored on the row. The database primitives live in
the ledger store; this module owns the adapter-facing policy on top of them
so the two copies cannot drift apart again:

* :func:`record_fill` - the ``save_live_execution`` vs
  ``save_live_execution_up_to_cumulative`` choice and the persisted-quantity
  contract every caller shares.
* :func:`record_broker_close` - the ``record_live_broker_side_close_fill``
  write every broker-close path makes.
* :func:`flag_reconciliation` - the ``flag_live_ledger_reconciliation`` audit
  write, with the cause restricted to :class:`LedgerReconciliationCause`.
* the ``*_dedupe_key`` builders - the exact stored key formats, byte for byte.

The database functions are passed in by the caller rather than imported here:
each adapter's module-level imports are the patch surface the test suite (and
the #493 live-patch guard) relies on, so the adapter hands the writer the very
objects it would have called itself. Everything else - key formats, the
persisted-quantity contract, the flag causes - lives only here.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Callable, Mapping
from uuid import UUID

from shared.fill_keys import canonical_utc_timestamp
from shared.logging import get_logger
from shared.models import LiveExecution

logger = get_logger("live-runner")


class LedgerReconciliationCause(StrEnum):
    """Every ``cause`` string a live adapter has stored on a reconciliation flag.

    The values ARE the stored bytes - audit rows, the durable deal-id set and
    the resolve bookkeeping all key off them, so they must never change.
    ``StrEnum`` keeps ``str()``/f-string interpolation on the stored value, so
    a member can never leak ``LedgerReconciliationCause.X`` into an audit row.
    """

    ALPACA_FLATTEN_FILL = "alpaca_flatten_fill"
    ALPACA_FOREIGN_ORDER_FILL = "alpaca_foreign_order_fill"
    # Legacy: no longer produced since #521 (unknown-UUID fills now store
    # ``alpaca_foreign_order_fill``); kept because stored rows carry it.
    ALPACA_UNATTRIBUTED_ORDER_FILL = "alpaca_unattributed_order_fill"
    ALPACA_REPROTECT_FILL_UNATTRIBUTED = "alpaca_reprotect_fill_unattributed"
    CTRADER_FOREIGN_ORDER_FILL = "ctrader_foreign_order_fill"
    NO_POSITION_ID = "no_position_id"
    NO_OPENING_ORDER = "no_opening_order"
    AMBIGUOUS_PARENT = "ambiguous_parent"
    POSITION_ORDERS_UNREADABLE = "position_orders_unreadable"
    UNUSABLE_FILL = "unusable_fill"
    UNUSABLE_VOLUME = "unusable_volume"
    UNUSABLE_SYMBOL = "unusable_symbol"
    UNUSABLE_TIMESTAMP = "unusable_timestamp"
    RECORD_REFUSED = "record_refused"
    AMBIGUOUS_BROKER_ORDER_ID = "ambiguous_broker_order_id"
    LOT_POSITION_UNRESOLVED = "lot_position_unresolved"


def cause_value(cause: LedgerReconciliationCause | str) -> str:
    """The stored string for ``cause`` - the enum's value, or the string itself.

    New causes belong in :class:`LedgerReconciliationCause` first; a plain
    string is accepted only for causes stored before the enum existed.
    """
    return cause.value if isinstance(cause, LedgerReconciliationCause) else str(cause)


_SaveFill = Callable[[LiveExecution], bool]
_SaveFillCumulative = Callable[..., float]
_RecordCloseFill = Callable[..., float]
_FlagReconciliation = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class FillWriteResult:
    """What one fill write did.

    ``persisted_qty`` is the quantity newly stored (``0.0`` when nothing was).
    ``stored`` is whether the write landed at all - a row inserted, or an
    existing dedupe key amended upward. The two differ only in the plain-save
    path's return contract: ``save_live_execution`` answers a bool, so a
    persisted zero-quantity fill reports ``stored=True`` with
    ``persisted_qty=0.0``.
    """

    persisted_qty: float
    stored: bool

    def __bool__(self) -> bool:
        raise TypeError(
            "FillWriteResult is always truthy as a container; read .stored "
            "or .persisted_qty instead of testing the result itself."
        )


async def record_fill(
    execution: LiveExecution,
    *,
    cumulative_filled_qty: float | None,
    save_live_execution: _SaveFill,
    save_live_execution_up_to_cumulative: _SaveFillCumulative,
    cumulative_avg_price: float | None = None,
    require_cumulative: bool = False,
    account_id: str | None = None,
) -> FillWriteResult:
    """Persist one fill; returns what the write stored.

    ``cumulative_filled_qty`` is the broker's cumulative filled quantity for
    the order the fill belongs to, or ``None`` when the broker stated none.
    ``None`` is the only input that takes the plain insert: it is the "no
    cumulative to cap against" case every adapter has always had. A *stated*
    cumulative that is non-finite or non-positive is broker data we do not
    understand - storing the fill uncapped would be fail-open - so it is
    refused: nothing is written, an ERROR is logged, and the caller carries
    on (the stream and reconcile must keep running for the other fills).

    When the cumulative is a positive finite number, only the slice that
    cumulative still lacks is written
    (``save_live_execution_up_to_cumulative``). ``cumulative_avg_price`` is
    forwarded only when given, matching the callers that derive a remainder
    price.

    ``require_cumulative`` is for the callers that used to invoke the
    cumulative save unconditionally (the Alpaca order-reconcile backfill): the
    cumulative path is taken even when the cumulative is missing, non-positive
    or non-finite, so the plain insert can never store a fill the broker's own
    cumulative says is not there. The cumulative save fails closed on such
    input (``0.0``, nothing stored), which is exactly the old contract - and
    it is checked first, so ``require_cumulative`` stays byte-identical.
    """
    if require_cumulative or (
        cumulative_filled_qty is not None
        and math.isfinite(cumulative_filled_qty)
        and cumulative_filled_qty > 0.0
    ):
        if cumulative_avg_price is None:
            persisted_qty = await asyncio.to_thread(
                save_live_execution_up_to_cumulative,
                execution,
                cumulative_filled_qty,
            )
        else:
            persisted_qty = await asyncio.to_thread(
                save_live_execution_up_to_cumulative,
                execution,
                cumulative_filled_qty,
                cumulative_avg_price=cumulative_avg_price,
            )
        return FillWriteResult(persisted_qty=persisted_qty, stored=persisted_qty > 0.0)
    if cumulative_filled_qty is not None:
        logger.error(
            "Broker cumulative filled quantity is not a usable positive finite "
            "number; refusing to store the fill uncapped",
            extra={
                "data": {
                    "account_id": account_id,
                    "signal_id": str(execution.signal_id),
                    "broker_order_id": execution.broker_order_id,
                    "broker_fill_id": execution.broker_fill_id,
                    "dedupe_key": execution.dedupe_key,
                    "cumulative_filled_qty": cumulative_filled_qty,
                }
            },
        )
        return FillWriteResult(persisted_qty=0.0, stored=False)
    persisted = await asyncio.to_thread(save_live_execution, execution)
    return FillWriteResult(
        persisted_qty=execution.filled_qty if persisted else 0.0,
        stored=bool(persisted),
    )


async def record_broker_close(
    *,
    record_live_broker_side_close_fill: _RecordCloseFill,
    parent_signal_id: str,
    close_reason: str,
    filled_qty: float,
    actual_price: float,
    actual_price_observed: str | None,
    commission: float | None,
    timestamp: datetime,
    broker_order_id: str,
    dedupe_key: str,
    broker_fill_id: int | None = None,
    close_side: str | None = None,
    cumulative_filled_qty: float | None = None,
    cumulative_avg_price: float | None = None,
    order_type: str | None = None,
    requested_qty: float | None = None,
    pip_value: float | None = None,
    execution_id: UUID | None = None,
) -> float:
    """Book one broker-side close against the parent signal's ledger.

    Returns the quantity newly persisted, ``0.0`` when nothing was written (a
    duplicate, a non-positive quantity, or a refusal inside the insert).
    """
    return await asyncio.to_thread(
        record_live_broker_side_close_fill,
        parent_signal_id=parent_signal_id,
        close_reason=close_reason,
        filled_qty=filled_qty,
        actual_price=actual_price,
        actual_price_observed=actual_price_observed,
        commission=commission,
        timestamp=timestamp,
        broker_order_id=broker_order_id,
        dedupe_key=dedupe_key,
        broker_fill_id=broker_fill_id,
        close_side=close_side,
        cumulative_filled_qty=cumulative_filled_qty,
        cumulative_avg_price=cumulative_avg_price,
        order_type=order_type,
        requested_qty=requested_qty,
        pip_value=pip_value,
        execution_id=execution_id,
    )


def flag_reconciliation(
    *,
    account_id: str,
    symbol: str,
    cause: LedgerReconciliationCause | str,
    detail: Mapping[str, Any] | None,
    flag_live_ledger_reconciliation: _FlagReconciliation,
) -> dict[str, Any]:
    """Write the durable ``ledger_reconciliation_required`` audit flag.

    ``cause`` is a :class:`LedgerReconciliationCause` member (or the plain
    stored string); :func:`cause_value` reduces it to the exact bytes the
    audit row has always carried.
    """
    return flag_live_ledger_reconciliation(
        account_id=account_id,
        symbol=symbol,
        cause=cause_value(cause),
        detail=dict(detail) if detail is not None else None,
    )


def alpaca_fill_dedupe_key(
    *,
    execution_id: str,
    broker_order_id: str,
    event: str,
    cumulative_filled_qty: float,
    raw_timestamp: Any,
    filled_qty: float,
) -> str | None:
    """The dedupe key for one Alpaca trade-update fill, or ``None`` when none can be derived.

    In order of preference:

    1. ``alpaca:exec:{execution_id}`` - the broker's own per-fill id.
    2. ``alpaca:order:{id}:{event}:cum:{cumulative}`` - the order's cumulative filled quantity
       strictly increases per fill, so two equal-sized partial fills in the same instant still
       get different keys, and a redelivery (same cumulative) gets the same one.
    3. ``alpaca:order:{id}:{event}:{canonical timestamp}:{qty}`` - only when the update really
       carries a timestamp. Spellings of one instant (naive, aware, offset, ``Z``) collapse; the
       precision is not rounded.

    ``None`` when none of the three exists. The old code substituted ``now()`` for a missing
    timestamp, which made every redelivery a brand-new key and stored it again.
    """
    if execution_id:
        return f"alpaca:exec:{execution_id}"
    if cumulative_filled_qty > 0.0:
        return f"alpaca:order:{broker_order_id}:{event}:cum:{cumulative_filled_qty:.8f}"
    stamp = canonical_utc_timestamp(raw_timestamp)
    if stamp is None:
        return None
    return f"alpaca:order:{broker_order_id}:{event}:{stamp}:{filled_qty}"


def _format_key_quantity(value: float) -> str:
    """A stable text form for a quantity inside a dedupe key.

    `:g` switches to exponent notation at 1e6, so two different volumes could still render
    differently depending on magnitude and a key built yesterday would stop matching one built
    today. Integral volumes are rendered as integers, everything else at full precision.
    """
    numeric = float(value)
    if numeric.is_integer():
        return str(int(numeric))
    return repr(numeric)


def ctrader_fill_dedupe_key(
    deal: Any | None,
    *,
    order_id: int | None,
    timestamp_ms: int,
    filled_volume: float,
    order_cumulative_volume: float = 0.0,
) -> str:
    """A key that separates two fills without ever counting one twice.

    The broker's `dealId` is the only identifier that is unique per fill by construction,
    so it is used whenever it is present. When it is not, identity has to come from
    something else, and the previous fallback - `(order, timestamp, volume)` - collided on
    exactly the fills it existed to separate: two equal-sized fills in the same millisecond
    on one order produced one key, and the second was logged as a duplicate and dropped.
    The position then ends up short with a log line arguing against it.

    Two stronger fallbacks, in order:

    - the order's **cumulative** executed volume, which strictly increases per fill, so two
      distinct fills always differ and a repeat of the same value is a redelivery of the
      same order state;
    - a millisecond timestamp plus the volume, which is adequate but not proof.

    When none of the three is available the key cannot be derived at all, and this raises
    instead of inventing one. The neighbouring checks in `_persist_execution_event` refuse
    the same way for a non-positive volume and an unresolvable symbol; the event is then
    retained for reconciliation, which reads deals that *do* carry ids. Silently colliding
    would lose a real fill, and inventing a per-event unique key would count a redelivery
    twice - both are money errors, so neither is chosen.
    """
    deal_id = int(getattr(deal, "dealId", 0) or 0) if deal is not None else 0
    deal_key = ctrader_deal_dedupe_key(deal_id)
    if deal_key is not None:
        return deal_key
    if order_cumulative_volume > 0:
        cumulative_text = _format_key_quantity(order_cumulative_volume)
        return f"ctrader:order:{order_id or ''}:cum:{cumulative_text}"
    if timestamp_ms > 0:
        return (
            f"ctrader:order:{order_id or ''}:{timestamp_ms}:{_format_key_quantity(filled_volume)}"
        )
    raise ValueError(
        "cTrader fill carries no deal id, no cumulative order volume and no timestamp, so "
        "two distinct fills on this order would be indistinguishable; retaining the event "
        "for reconciliation rather than storing it under a key that may collide."
    )


def ctrader_deal_dedupe_key(deal_id: int | None) -> str | None:
    """``ctrader:deal:{deal_id}`` - the one key every cTrader path derives for one deal.

    ``dealId`` is unique per fill by construction, and it is the SAME key
    :func:`ctrader_fill_dedupe_key` derives for the normal fill path: a deal that
    reaches both paths - booked as a broker-side close, then resolved to a
    signal once the exit's broker order id is persisted - must collide on
    one key, or the ledger is reduced twice. A deal without a usable dealId
    (absent, ``0`` or negative - the protobuf default reads as ``0``) cannot
    be told from its own redelivery, so it is refused (``None``) rather than
    keyed on something that could count it twice.
    """
    if deal_id is None or deal_id <= 0:
        return None
    return f"ctrader:deal:{deal_id}"
