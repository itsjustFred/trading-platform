"""Live pending (resting stop/limit) entry contract — issue #527.

The native backtest engine's pending-entry keys (#525,
``docs/cross-engine-backtest-contract.md`` §1) are resolved by the internal
strategy runner into a small set of ``live_signals`` metadata keys. This
module owns that contract end to end:

* the runner stamps it when ``TradeEngine._entry_order_spec`` returns a
  non-MARKET order,
* the entry gate validates it and checks the adapter's declared capability,
* the adapters translate it into broker resting orders,
* the runner's expiry sweep and supersede rules read it back from the
  persisted signal rows.

Key names are deliberately NOT the engine's raw signal keys: ``entry_stop``
is SL/TP-shaped and would trip the N08 ``unknown_level_keys`` refusal, and
``entry_price`` already means "the resolved entry" everywhere downstream.
The pending *level* is therefore carried twice on purpose — as the resolved
entry (``theoretical_price`` / ``metadata["entry_price"]`` after the gate
assembles the order) and as ``pending_entry_level`` so the adapter never has
to guess which price the order rests at. The gate enforces
``math.isclose(spec.level, entry_price, abs_tol=1e-9)`` and refuses the
order on any mismatch — the duplication is a cross-check that catches
metadata tampering between sizing and submission, not a redundancy.

Metadata shape (all keys optional except the first two, which appear
together):

``pending_entry_order_type``   ``"stop"`` or ``"limit"`` — required marker.
``pending_entry_level``        finite float > 0 — the resting trigger price.
``pending_entry_expiry_bars``  int in [1, 10_000] — die after N closed bars following
                               the signal bar (``pending_entry_bar_open``
                               names that bar).
``pending_entry_expiry_time``  ISO-8601 timestamp — die at that instant.
``pending_entry_bar_open``     ISO-8601 timestamp of the signal bar's open,
                               required when ``pending_entry_expiry_bars``
                               is present.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

PENDING_ENTRY_ORDER_TYPE_KEY = "pending_entry_order_type"
PENDING_ENTRY_LEVEL_KEY = "pending_entry_level"
PENDING_ENTRY_EXPIRY_BARS_KEY = "pending_entry_expiry_bars"
PENDING_ENTRY_EXPIRY_TIME_KEY = "pending_entry_expiry_time"
PENDING_ENTRY_BAR_OPEN_KEY = "pending_entry_bar_open"

PENDING_ENTRY_ORDER_TYPES = frozenset({"stop", "limit"})

#: The largest accepted ``pending_entry_expiry_bars``. The runner turns the
#: bar count into ``bar_open + (expiry_bars + 1) * bar_seconds``; an unbounded
#: count overflows that ``pd.Timedelta``/``pd.Timestamp`` (#562 review). The
#: binding range is pandas' (``Timestamp.max`` is in 2262), and the largest
#: execution timeframe is ``1w``: 10_001 weeks from today lands around 2218.
#: ``tests/live_runner/test_pending_entries.py`` pins that headroom.
PENDING_ENTRY_MAX_EXPIRY_BARS = 10_000

#: The signal ids of the counted, fill-less resting pendings an entry signal
#: supersedes (#562 decision (k)(a)). The internal runner stamps it; the
#: entry gate subtracts exactly those of the submitting deployment's own
#: working pendings from the account and deployment position counts, so a
#: cancel/replace at the cap is not refused (engine parity). Deliberately
#: NOT in ``PENDING_ENTRY_METADATA_KEYS``: a market entry supersedes
#: opposite-side pendings too, and a crossed stop substituted by a market
#: entry still retires its same-side pending (decision d).
PENDING_ENTRY_SUPERSEDES_KEY = "pending_entry_supersedes"

#: ISO-8601 instant at which reconciliation first saw the broker report this
#: pending entry as over (cancelled, expired, rejected or filled), written by
#: ``live_runner/ledger/store.py::stamp_live_pending_entry_ended``. A move to
#: another account that the operator acknowledged writes it too (#835). Such a
#: row is never expected to be working again (#579).
PENDING_ENTRY_ENDED_AT_KEY = "pending_entry_ended_at"

#: ISO-8601 instant at which the daemon alerted that this entry filled after its
#: expiry, or at an unknown time (#580). It keeps the alert to one per order
#: across restarts; ``live_runner/late_pending_fills.py`` is its only writer.
PENDING_ENTRY_LATE_FILL_ALERTED_AT_KEY = "pending_entry_late_fill_alerted_at"

#: Every metadata key the pending-entry contract owns. The entry gate pops
#: all of them when a crossed stop is substituted by a market entry (#527
#: decision d): the persisted row must read as the market order it became,
#: not as a resting order that never was.
PENDING_ENTRY_METADATA_KEYS = (
    PENDING_ENTRY_ORDER_TYPE_KEY,
    PENDING_ENTRY_LEVEL_KEY,
    PENDING_ENTRY_EXPIRY_BARS_KEY,
    PENDING_ENTRY_EXPIRY_TIME_KEY,
    PENDING_ENTRY_BAR_OPEN_KEY,
)


@dataclass(frozen=True)
class PendingEntrySpec:
    """A validated pending-entry instruction read from signal metadata."""

    order_type: str  # "stop" | "limit"
    level: float
    expiry_bars: int | None = None
    expiry_time: datetime | None = None
    bar_open: datetime | None = None


def _parse_iso_timestamp(raw: Any, *, key: str) -> datetime:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{key} must be an ISO-8601 timestamp, got {raw!r}")
    if isinstance(raw, (int, float)) and not math.isfinite(raw):
        raise ValueError(f"{key} must be finite, got {raw!r}")
    if isinstance(raw, datetime):
        parsed = raw
    else:
        try:
            parsed = datetime.fromisoformat(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{key} must be an ISO-8601 timestamp, got {raw!r}"
            ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_level(raw: Any) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{PENDING_ENTRY_LEVEL_KEY} must be a price, got {raw!r}")
    try:
        level = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"{PENDING_ENTRY_LEVEL_KEY} must be a price, got {raw!r}"
        ) from exc
    if not math.isfinite(level) or level <= 0:
        raise ValueError(
            f"{PENDING_ENTRY_LEVEL_KEY} must be a finite price > 0, got {raw!r}"
        )
    return level


def pending_entry_spec(metadata: Mapping[str, Any] | None) -> PendingEntrySpec | None:
    """Parse the pending-entry contract from signal metadata.

    Returns ``None`` when the signal carries no ``pending_entry_order_type``
    (a market entry). Raises ``ValueError`` naming the offending key on any
    malformed value — callers on the money path fail closed on it.
    """
    meta = metadata or {}
    raw_type = meta.get(PENDING_ENTRY_ORDER_TYPE_KEY)
    if raw_type is None:
        return None
    order_type = str(raw_type).strip().lower()
    if order_type not in PENDING_ENTRY_ORDER_TYPES:
        raise ValueError(
            f"{PENDING_ENTRY_ORDER_TYPE_KEY} must be 'stop' or 'limit', "
            f"got {raw_type!r}"
        )
    level = _parse_level(meta.get(PENDING_ENTRY_LEVEL_KEY))

    expiry_bars: int | None = None
    raw_bars = meta.get(PENDING_ENTRY_EXPIRY_BARS_KEY)
    if raw_bars is not None:
        if isinstance(raw_bars, bool):
            raise ValueError(
                f"{PENDING_ENTRY_EXPIRY_BARS_KEY} must be a whole number >= 1, "
                f"got {raw_bars!r}"
            )
        # Exact integer parse via Decimal: ``float()`` would silently
        # truncate whole numbers above 2**53, quietly shortening the expiry.
        try:
            bars_decimal = Decimal(str(raw_bars))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(
                f"{PENDING_ENTRY_EXPIRY_BARS_KEY} must be a whole number >= 1, "
                f"got {raw_bars!r}"
            ) from exc
        if (
            not bars_decimal.is_finite()
            or bars_decimal != bars_decimal.to_integral_value()
            or bars_decimal < 1
        ):
            raise ValueError(
                f"{PENDING_ENTRY_EXPIRY_BARS_KEY} must be a whole number >= 1, "
                f"got {raw_bars!r}"
            )
        if bars_decimal > PENDING_ENTRY_MAX_EXPIRY_BARS:
            raise ValueError(
                f"{PENDING_ENTRY_EXPIRY_BARS_KEY} must be at most "
                f"{PENDING_ENTRY_MAX_EXPIRY_BARS}, got {raw_bars!r}"
            )
        expiry_bars = int(bars_decimal)

    expiry_time: datetime | None = None
    raw_time = meta.get(PENDING_ENTRY_EXPIRY_TIME_KEY)
    if raw_time is not None:
        expiry_time = _parse_iso_timestamp(raw_time, key=PENDING_ENTRY_EXPIRY_TIME_KEY)

    bar_open: datetime | None = None
    raw_bar_open = meta.get(PENDING_ENTRY_BAR_OPEN_KEY)
    if raw_bar_open is not None:
        bar_open = _parse_iso_timestamp(raw_bar_open, key=PENDING_ENTRY_BAR_OPEN_KEY)
    if expiry_bars is not None and bar_open is None:
        raise ValueError(
            f"{PENDING_ENTRY_EXPIRY_BARS_KEY} requires {PENDING_ENTRY_BAR_OPEN_KEY}"
        )

    return PendingEntrySpec(
        order_type=order_type,
        level=level,
        expiry_bars=expiry_bars,
        expiry_time=expiry_time,
        bar_open=bar_open,
    )


def is_pending_entry_signal(metadata: Mapping[str, Any] | None) -> bool:
    """Whether the signal asks for a resting order (cheap marker check).

    Unlike :func:`pending_entry_spec` this never raises: a malformed spec is
    still "pending" for routing purposes — the gate refuses it loudly. A
    missing key is the only ``False``; any other value, ``""`` included, is
    "pending" so the signal is routed to the parser that names the problem
    rather than silently traded as a market entry.
    """
    return (metadata or {}).get(PENDING_ENTRY_ORDER_TYPE_KEY) is not None


def _non_empty_refs(order: Any) -> set[str]:
    """The non-empty ids a pending row can be matched by (#562).

    An adapter whose working-order listing emits ``""`` would otherwise make
    every row without a broker id match the working set - each sweep then
    re-cancels a dead row every pass, and the caps that count resting
    pendings over-count on phantom exposure.
    """
    return {
        ref
        for ref in (str(order.signal_id), str(order.broker_order_id or ""))
        if ref
    }


def pending_cancel_targets_by_symbol(
    orders: Iterable[Any], working: set[str] | None
) -> dict[str, set[str]]:
    """Group a pending-entry listing into per-symbol cancel ref sets.

    Shared by every sweep that retires resting pendings by name — the
    kill-switch ``entries`` halt, the tripped-loss-breaker poll and the
    runner's supersede/expiry paths (#527 review). ``working`` is the
    broker's working-order id set when provable: an order is targeted only
    when one of its refs (signal id — the broker's client order id — or
    broker order id) is still working. ``working=None`` means the working
    list is unprovable, so only rows that provably reached the broker are
    targeted — a dead ref would fail every sweep.

    The match set is built from non-empty ids in BOTH branches: an adapter
    whose working-order listing emits ``""`` would otherwise make every
    acked row match the working set, so a dead row counts as resting
    against the caps and every sweep re-cancels it forever.
    """
    if working is not None:
        targets = [
            order
            for order in orders
            if _non_empty_refs(order) & working
        ]
    else:
        targets = [order for order in orders if order.broker_order_id]
    by_symbol: dict[str, set[str]] = {}
    for order in targets:
        refs = {str(order.signal_id)}
        if order.broker_order_id:
            refs.add(str(order.broker_order_id))
        by_symbol.setdefault(str(order.symbol).upper(), set()).update(refs)
    return by_symbol


def superseded_pending_signal_ids(
    metadata: Mapping[str, Any] | None,
) -> frozenset[str]:
    """The ``pending_entry_supersedes`` stamp as signal ids, or empty.

    Anything that is not a list/tuple of non-empty strings yields an empty
    set: a malformed stamp frees no cap slot, so the caps fail closed.
    """
    raw = (metadata or {}).get(PENDING_ENTRY_SUPERSEDES_KEY)
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    if not all(isinstance(item, str) and item.strip() for item in raw):
        return frozenset()
    return frozenset(item.strip() for item in raw)
