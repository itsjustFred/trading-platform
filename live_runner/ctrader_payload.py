"""Payload-field readers shared by the cTrader adapter and the scan (#539).

Leaf module: it imports nothing from ``ctrader_adapter`` or
``reconciliation``, so both sides can depend on it without a cycle. The five
readers below are the single rule for "what did this order/deal payload
actually say" - the adapter's stream path and the broker-close scan both
reach them through ``CTraderLiveAdapter._resolve_*``, which delegate here.

Patch target: ``live_runner.ctrader_payload.<name>``. The adapter wrappers
call through the module object (``_payload.<name>``) at call time, so a
``monkeypatch.setattr`` on this module steers every path at once; patching
``CTraderLiveAdapter._resolve_*`` steers them too, one level up.
"""

from __future__ import annotations

import math
from typing import Any

from shared.models import PRICE_ABSENT, PRICE_OBSERVED, PRICE_SENT_BAD


def _to_float(value: Any, *, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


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
        value = _to_float(getattr(deal, "executionPrice", 0.0))
        if math.isfinite(value) and value > 0:
            return value
    if order is not None:
        value = _to_float(getattr(order, "executionPrice", 0.0))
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
        value = _to_float(raw)
        if math.isfinite(value) and value > 0:
            return PRICE_OBSERVED
        return PRICE_SENT_BAD
    return PRICE_ABSENT


def resolve_filled_volume(*, order: Any | None, deal: Any | None) -> float:
    if deal is not None:
        for attribute in ("filledVolume", "volume"):
            value = _to_float(getattr(deal, attribute, 0.0))
            if math.isfinite(value) and value > 0:
                return value
    if order is not None:
        value = _to_float(getattr(order, "executedVolume", 0.0))
        if math.isfinite(value) and value > 0:
            return value
    return 0.0


def resolve_execution_timestamp_ms(*, order: Any | None, deal: Any | None) -> int:
    """The execution time in epoch ms, or 0 when no source is readable.

    A non-finite value is unreadable like a missing one (``int(inf)`` would
    raise OverflowError, #611); the next source is tried instead.
    """
    if deal is not None:
        for attribute in ("executionTimestamp", "utcLastUpdateTimestamp"):
            value = _to_float(
                getattr(deal, attribute, 0.0), default=0.0
            )
            if math.isfinite(value) and value > 0:
                return int(value)
    if order is not None:
        value = _to_float(
            getattr(order, "utcLastUpdateTimestamp", 0.0), default=0.0
        )
        if math.isfinite(value) and value > 0:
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
    value = _to_float(getattr(order, "executedVolume", 0.0))
    if math.isfinite(value) and value > 0:
        return value
    return 0.0
