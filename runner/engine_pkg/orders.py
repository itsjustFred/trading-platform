"""Order and position dataclasses plus the native order-type enum."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import pandas as pd

from runner.engines.rules import BrokerVolumeGrid
from shared.models import TradeExit


class OrderType(Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


@dataclass(kw_only=True)
class Order:
    symbol: str
    direction: str
    order_type: OrderType
    created_index: int
    created_time: str
    quantity: float
    limit_price: float | None = None
    stop_price: float | None = None
    # Pending-entry lifecycle (#525): the order may fill on bars
    # ``created_index < i <= expires_index`` and on bars whose timestamp is
    # before ``expires_time``; either bound expiring drops the order.
    expires_index: int | None = None
    expires_time: pd.Timestamp | None = None
    stop_loss: float | None = None
    stop_distance: float | None = None
    take_profit: float | None = None
    take_profit_levels: list[dict[str, Any]] = field(default_factory=list)
    # #528: for a pending entry filled mid-bar, the intrabar timestamp of
    # the sub-bar that triggered the fill (the bar open for a gap/open
    # fill); ``None`` until the fill resolves it. A real field — not a
    # private attribute — so copy/reconstruction cannot silently drop it
    # and degrade the fill-bar SL/TP check to the whole-bar fallback.
    entry_trigger_time: pd.Timestamp | None = None
    # #533: which price a pending entry's fill was formed from — ``"open"``
    # (gap-through / better-than-level open fill, in the execution model's
    # own spelling), ``"stop"`` (the stop level) or ``"limit"`` (the limit
    # level); ``None`` for MARKET orders, which always fill at the open. A
    # real field for the same copy/reconstruction reason as
    # ``entry_trigger_time``.
    entry_price_side: str | None = None
    # #431: the broker-volume grid the order's last sizing call applied
    # (``None`` when no rule bound — e.g. a pending order's creation-time
    # estimate, which the fill re-size replaces). The fill publishes it
    # on the position's ``meta["broker_volume"]`` so the shared-equity
    # replay can re-floor the re-scaled volume. A real field — not a
    # private attribute — so copy/reconstruction cannot silently drop it
    # and leave the replay publishing an off-grid volume (same
    # convention as ``entry_trigger_time`` above).
    applied_volume_grid: BrokerVolumeGrid | None = None
    # #746/#806: the size the last sizing call computed before it floored to
    # the ``broker_volume`` step or the strategy's ``lot_step`` (``None``
    # without a step). The shared-equity
    # replay re-scales this one: flooring an already floored size again would
    # cost a whole step for any small loss of equity.
    unfloored_quantity: float | None = None

    def __post_init__(self) -> None:
        # The engine compares ``order.order_type`` against OrderType members;
        # coerce the string spelling (tests, replayed orders) so a bare
        # "market" cannot silently miss every ``== OrderType.MARKET`` check.
        if not isinstance(self.order_type, OrderType):
            # ``strip()`` matches the engine's ``_entry_order_type``
            # spelling rule so " Stop " coerces the same way it parses.
            self.order_type = OrderType(str(self.order_type).strip().lower())


_PENDING_ENTRY_TYPES = frozenset(
    {OrderType.LIMIT, OrderType.STOP, OrderType.STOP_LIMIT}
)

# Every OrderType member must be classified: a new member fails here at
# import time instead of silently falling outside the pending-entry stats
# and cancellation scope. A raise, not an assert — ``python -O`` strips
# asserts and this guard must survive optimization. Adding a member also
# requires teaching the engine's fill paths (``_ENTRY_ORDER_TYPES``,
# ``_fill_pending_orders``) and ``_PENDING_ENTRY_TYPES`` together — this
# guard only proves the enum is classified, not that fills exist.
if _PENDING_ENTRY_TYPES | {OrderType.MARKET} != set(OrderType):
    raise RuntimeError(
        "OrderType members must be classified as MARKET or a pending "
        f"entry type; unclassified: {set(OrderType) - _PENDING_ENTRY_TYPES - {OrderType.MARKET}}"
    )


def is_pending_entry(order: Order) -> bool:
    """True for resting entry orders (LIMIT/STOP/STOP_LIMIT), False for MARKET.

    The single predicate behind ``stats["pending_entry_orders"]`` — every
    filled/expired/cancelled/skipped count goes through here so the stat
    scope cannot drift between call sites. The resting types are enumerated
    explicitly: a future ``OrderType`` member is NOT a pending entry until
    it is added here on purpose.
    """
    return order.order_type in _PENDING_ENTRY_TYPES


@dataclass
class Position:
    symbol: str
    direction: str
    entry_index: int
    entry_time: str
    entry_price: float
    order_type: str
    quantity: float
    remaining_qty: float
    stop_loss: float | None = None
    take_profit_levels: list[dict[str, Any]] = field(default_factory=list)
    exits: list[TradeExit] = field(default_factory=list)
    mae: float = 0.0
    mfe: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)
    # Set once ``_finalize_position`` has booked the trade: the parked
    # signal-exit remainder path finalizes inside ``_close_at_open_for_signal``
    # and the caller's shared finalize must not book it a second time.
    finalized: bool = False
    # #528: for a pending (stop/limit) entry that filled mid-bar, the
    # intrabar timestamp of the sub-bar that triggered the order (the bar
    # open for a gap/better-than-level open fill). ``None`` for MARKET
    # fills and for pending fills the intrabar data could not place — the
    # fill-bar SL/TP re-check treats ``None`` as the pessimistic
    # whole-bar fallback.
    entry_trigger_time: pd.Timestamp | None = None
    # #533: the order's ``entry_price_side`` (``None`` for MARKET fills).
    entry_price_side: str | None = None
    # #533: bar index whose MAE/MFE was already recorded over the post-trigger
    # sub-bars only; ``_update_equity``'s whole-bar excursion must not widen it
    # again on that bar.
    excursion_scoped_index: int | None = None
