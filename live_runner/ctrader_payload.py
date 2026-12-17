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
from shared.money import MoneyParseError, is_bool_value


def read_stated_float(value: Any) -> float | None:
    """A payload number the broker sent, ``None`` when it sent nothing, raise when unreadable.

    The one rule for a quantity the live path acts on (#721). ``None`` is "nothing stated" -
    the protobuf default for an unset scalar arrives as ``0``, not ``None``, so a ``None`` here
    is a test double or a replay payload omitting the attribute. A value that IS present but
    cannot be read as a number (garbage text, a list, a boolean) raises ``MoneyParseError``:
    it used to default to ``0.0``, which every caller reads as "nothing filled" or "no
    cumulative cap" - fail-open on the money path.

    A non-finite number is returned as is. It parses, and each caller's ``isfinite`` guard
    already treats it as unusable and moves on to the next source (#611, #693).
    """
    if value is None:
        return None
    if is_bool_value(value):
        raise MoneyParseError(f"unreadable payload number: {value!r}")
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MoneyParseError(f"unreadable payload number: {value!r}") from exc


def read_usable_float(value: Any) -> float | None:
    """``value`` as a finite positive float, ``None`` when absent or unusable.

    Deliberately lenient and only for the fields whose "unusable" answer is already a stated,
    non-fabricating one: a price (``0.0`` plus ``sent_bad``, see ``execution_price_presence``)
    and a timestamp (``0``, which the callers flag as ``UNUSABLE_TIMESTAMP`` or stamp
    explicitly). A boolean is unusable here as everywhere (``is_bool_value``: ``float(True)``
    is 1.0, which is not a price). A quantity must go through ``read_stated_float`` instead.
    """
    try:
        number = None if value is None or is_bool_value(value) else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number is None or not math.isfinite(number) or number <= 0:
        return None
    return number


def resolve_execution_price(*, order: Any | None, deal: Any | None) -> float:
    """The best readable execution price, or 0.0 when none is readable.

    Guarded exactly as ``resolve_filled_volume`` below: finite and positive. It used to test
    truthiness alone, which admitted a negative price and - worse - NaN, because ``if value:``
    is true for NaN. A NaN row makes ``avg(actual_price)`` NaN and makes ``WHERE actual_price >
    x`` silently skip it, so neither was a cosmetic problem.

    0.0 remains the "could not be read" answer rather than an error: refusing the row would
    drop ``filled_qty``, and a fill the database never saw is how a duplicate live order gets
    submitted. What a reader needs is to know that the price is not evidence, and that is
    ``execution_price_presence``, stored in ``actual_price_observed``. An unparseable price is
    the same non-answer (#721): the one money field here that deliberately does not raise.
    """
    if deal is not None:
        price = read_usable_float(getattr(deal, "executionPrice", None))
        if price is not None:
            return price
    if order is not None:
        price = read_usable_float(getattr(order, "executionPrice", None))
        if price is not None:
            return price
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
        if read_usable_float(raw) is not None:
            return PRICE_OBSERVED
        return PRICE_SENT_BAD
    return PRICE_ABSENT


def resolve_filled_volume(*, order: Any | None, deal: Any | None) -> float:
    """The filled volume in broker units, ``0.0`` when no source states a usable one.

    A source that states nothing, zero, a negative or a non-finite number is passed over for
    the next. A source whose value is present but unparseable raises ``MoneyParseError``
    (#721) instead of reading as ``0.0`` ("nothing filled"): a fill the broker reported but
    this process cannot size is not a fill that did not happen. It is also not papered over
    by a later source - the order's cumulative is a different quantity from the deal's slice.
    Callers handle the raise where they already handle unreadable broker data.
    """
    if deal is not None:
        for attribute in ("filledVolume", "volume"):
            value = read_stated_float(getattr(deal, attribute, None))
            if value is not None and math.isfinite(value) and value > 0:
                return value
    if order is not None:
        value = read_stated_float(getattr(order, "executedVolume", None))
        if value is not None and math.isfinite(value) and value > 0:
            return value
    return 0.0


def resolve_execution_timestamp_ms(*, order: Any | None, deal: Any | None) -> int:
    """The execution time in epoch ms, or 0 when no source is readable.

    A non-finite value is unreadable like a missing one (``int(inf)`` would
    raise OverflowError, #611); the next source is tried instead.
    """
    if deal is not None:
        for attribute in ("executionTimestamp", "utcLastUpdateTimestamp"):
            value = read_usable_float(getattr(deal, attribute, None))
            if value is not None:
                return int(value)
    if order is not None:
        value = read_usable_float(getattr(order, "utcLastUpdateTimestamp", None))
        if value is not None:
            return int(value)
    return 0


def resolve_order_cumulative_volume(order: Any | None) -> float:
    """The order's cumulative executed volume, in broker units, or 0.0 when none is stated.

    ``ProtoOAOrder.executedVolume`` is the total filled on the order so far - not this
    event's slice. It is what the persistence cap compares against, and it strictly
    increases per fill, which is why it is also part of the fill's identity when the broker
    sent no per-fill id.

    Absent, zero, negative and non-finite read as ``0.0`` (no cap to apply); a present but
    unparseable value raises ``MoneyParseError`` (#721), because ``0.0`` here would lift the
    persistence cap and let an over-booking through.
    """
    if order is None:
        return 0.0
    value = read_stated_float(getattr(order, "executedVolume", None))
    if value is not None and math.isfinite(value) and value > 0:
        return value
    return 0.0
