from __future__ import annotations

import asyncio
import math
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Iterator, Literal
from uuid import UUID

from live_runner.account_order_lock import account_order_placement
from shared.broker_facts import find_broker_facts
from shared.logging import get_logger
from shared.models import LiveSignal, usable_pip_value

if TYPE_CHECKING:
    import pandas as pd

#: Marker in signal metadata (`risk_sizing_mode`) for exit-only flatten
#: orders. Shared constant (pre-mortem PM1): producer (daemon) and consumers
#: (adapters) must never compare divergent spellings again.
EXIT_ONLY_RISK_SIZING_MODE = "exit_only"

#: Metadata key an adapter stamps on an exit-only signal when the exit had to
#: release broker-side protection (bracket legs reserve the position's shares)
#: before it could be submitted (#145). The value records the side and the
#: SL/TP levels the remainder must be re-protected at, so a crash between the
#: release and the re-place is recoverable on the next adapter connect. Only
#: the adapter writes it: producers must not forge it (the daemon pops it from
#: incoming signal metadata like every other adapter-owned key).
EXIT_REPROTECTION_METADATA_KEY = "exit_reprotection"

#: Attribute set on an exception that provably never reached the broker.
_ORDER_NOT_SUBMITTED_ATTR = "_order_not_submitted"


@contextmanager
def order_not_submitted() -> Iterator[None]:
    """Mark exceptions raised inside as raised *before* any order request.

    Adapters wrap the part of ``submit_order`` that runs before the call which
    places the order. Anything raised inside is provably pre-request - local
    validation, a missing client, a volume floor, a failed symbol lookup - and
    nothing can have reached the broker, so a caller may safely retry or release
    its submission lease.

    The exception type and message are preserved; only the marker is added. That
    keeps every existing caller and assertion working, and keeps the failure
    loud in the same way it was before.

    Anything raised *outside* the block - including a failure of the submit call
    itself - is deliberately left unmarked: the broker may have accepted the
    order and only the response was lost.
    """
    try:
        yield
    except BaseException as exc:  # except-kind: money-decision
        try:
            setattr(exc, _ORDER_NOT_SUBMITTED_ATTR, True)
        except Exception:  # pragma: no cover  # except-kind: money-decision  # noqa: S110
            # An exception that refuses attributes (exotic exception types)
            # degrades to "outcome unknown", the safe default for every caller.
            pass
        raise


def is_order_not_submitted(exc: BaseException) -> bool:
    """Whether an adapter proved the failure happened before any broker write."""
    return bool(getattr(exc, _ORDER_NOT_SUBMITTED_ATTR, False))


class BrokerOrderRejectedError(RuntimeError):
    """The broker received the order request and definitively refused it.

    Distinct from a pre-request failure marked by :func:`order_not_submitted`:
    the request DID reach the broker, but the broker's correlated answer was
    a refusal (cTrader ``ProtoOAOrderErrorEvent`` as the response payload),
    not an acceptance - so nothing was opened (entry) or closed (exit) and
    the outcome is as certain as a pre-request refusal. A caller may release
    its submission lease and record the signal as rejected instead of holding
    it for reconciliation.

    Adapters raise this ONLY when the refusal is provably tied to the request
    that was sent: a timeout, a transport failure, or an error event that
    cannot be correlated to this order stays an ordinary exception (unknown
    outcome), never this type.
    """

    def __init__(self, message: str, *, error_code: str = "") -> None:
        self.error_code = str(error_code or "").strip()
        super().__init__(message)


logger = get_logger("live-runner")

#: Decimal places assumed when the broker sends no `moneyDigits` at all.
DEFAULT_MONEY_DIGITS = 2

#: Widest `moneyDigits` this codebase will scale by. Beyond it the field is treated as
#: unreadable rather than trusted, because `10**digits` stops being a sane divisor.
MAX_MONEY_DIGITS = 12


def _money_digits_fallback(reason: str, raw: Any) -> int:
    logger.warning(
        "%s (value=%r); assuming %d decimal places",
        reason,
        raw if isinstance(raw, (int, float, str, bool, type(None))) else type(raw).__name__,
        DEFAULT_MONEY_DIGITS,
    )
    return DEFAULT_MONEY_DIGITS


def money_digits_from_trader(trader: Any) -> int:
    """The broker's decimal-place count for a `ProtoOATrader`, honouring a genuine zero.

    **Why this is not `int(getattr(trader, "moneyDigits", 2) or 2)`.** `moneyDigits` is a
    protobuf `uint32` *with presence*, so an unset field reads back as `0` - the same value a
    broker sends for an account with no minor units. The `or 2` collapse therefore cannot tell

    - "the broker sent no `moneyDigits`", where 2 is the right conventional default, from
    - "the broker sent a genuine 0", where dividing the balance by 100 makes it 100x too small.

    `HasField` distinguishes them, so it is asked first. The range guard below the old line
    already admitted zero, which is what made the collapse a contradiction rather than a
    judgement call: the guard accepted a value the line above it had already replaced.

    **Non-protobuf payloads.** A `SimpleNamespace` double (tests, replay adapters) has no
    `HasField`, and there the attribute being present at all is the only signal available, so
    its value is taken as sent. A *missing* attribute still means "not sent". This is the
    documented fallback, not a second opinion about the wire.

    **Out-of-range values.** Anything outside ``0..MAX_MONEY_DIGITS`` is not a decimal count
    this code can scale by, so it falls back to the default rather than raising: the balance
    path is used by monitoring and refusing to report one is worse than reporting it at the
    conventional scale. Every fallback is logged here at WARNING, so a broker that stops sending
    ``moneyDigits`` (or sends nonsense) is visible rather than silently mis-scaled.
    """
    sentinel = object()
    raw = getattr(trader, "moneyDigits", sentinel)
    if raw is sentinel or raw is None:
        return _money_digits_fallback("moneyDigits is not present", raw)

    has_field = getattr(trader, "HasField", None)
    if has_field is not None:
        try:
            if not bool(has_field("moneyDigits")):
                # The field is not on the wire at all: this is the "not sent" case, and no
                # value read from the attribute is meaningful.
                return _money_digits_fallback("moneyDigits was not sent", raw)
        except (TypeError, ValueError):
            # A payload that cannot answer HasField is treated like one without presence.
            pass

    try:
        digits = int(raw)  # type: ignore[call-overload]  # raw is validated by the surrounding try/except
    except (TypeError, ValueError, OverflowError):
        return _money_digits_fallback("moneyDigits is not an integer", raw)
    if isinstance(raw, bool) or not (0 <= digits <= MAX_MONEY_DIGITS):
        return _money_digits_fallback("moneyDigits is out of range", raw)
    return digits


def money_scale(money_digits: int) -> int:
    """The divisor that converts a broker money field into account currency."""
    return 10**money_digits


def commission_from_signed_cash_flow(signed_cash_flow: float) -> float:
    """``live_executions.commission`` convention: a charge is a POSITIVE cost.

    Net PnL is ``gross - commission`` everywhere (viewer, ``net_pnl``), so every adapter must
    store what the fill cost as a positive number. A broker that reports a signed cash flow
    (cTrader: ``ProtoOADeal.commission`` is negative for a charge) is converted with this
    helper; ``0`` stays ``0.0`` (never ``-0.0``). This is the ONLY sanctioned way to turn a
    broker-signed commission into the stored convention - the result still has to pass the
    ``commission`` write guard (`shared.models.validate_commission_cost`), which refuses a
    negative value, so a broker rebate (a positive cash flow here) cannot be stored.

    Raises ``ValueError`` on a non-finite value: ``0.0`` is a KNOWN zero fee, so garbage must not
    be turned into one. A caller that wants "unknown" handles it before calling (cTrader stores
    ``0.0`` for an unreadable deal commission and filters it itself).
    """
    if not math.isfinite(signed_cash_flow):
        raise ValueError(f"commission must be finite, got {signed_cash_flow!r}")
    if not signed_cash_flow:
        return 0.0
    return -float(signed_cash_flow)


@dataclass(frozen=True)
class LiveQuote:
    """A broker top-of-book quote, in price units of the symbol.

    An entry-gate quote (#125) only decides whether a signal may still be
    submitted and is never a sizing input. A *conversion* quote (#146), carried
    in :class:`LivePipValue`, is the one sizing input: it converts the quote
    currency into the account currency. Adapters return what the broker sent;
    the daemon validates it (finite, positive, not crossed) and fails closed on
    anything else.

    ``timestamp`` must be timezone-aware. The daemon rejects a quote whose time
    is missing, invalid, in the future or older than the deployment's
    ``max_entry_quote_age_seconds``. ``timestamp_source`` says where the time
    came from: ``"broker"`` (the quote's own time, the default) or
    ``"receive"`` (the local time the adapter received it, for brokers whose
    stream does not send a time). Adapters never substitute ``now()`` for a
    broker time that should have been there. ``source`` names the feed so a
    persisted quote can be traced back (#134).
    """

    bid: float
    ask: float
    timestamp: datetime | None = None
    source: str = ""
    timestamp_source: str = "broker"


def validate_live_quote_prices(
    quote: object, *, symbol: str, label: str = "Broker quote"
) -> tuple[float, float]:
    """Validated ``(bid, ask)`` of a broker quote, failing closed (#125, #146).

    One implementation for every layer that turns a broker quote into a number
    it is willing to gate or size on: the daemon's entry-deviation gate and
    cTrader's quote->account conversion chain both size real orders from such a
    quote, and both must refuse the same shapes - a payload that is not a
    :class:`LiveQuote`, a missing side, a non-numeric side, a non-finite or
    non-positive side, or a crossed book. Two copies of a safety-value parser
    drift: one layer gets a fix the other does not, and a quote that sizes an
    entry is accepted by one and rejected by the other.

    ``label`` names the layer so the refusal still says which one refused.
    """
    if not isinstance(quote, LiveQuote):
        raise ValueError(
            f"{label} for {symbol}: no usable quote ({type(quote).__name__}); "
            "refusing to trade on a number the broker did not send."
        )
    sides: list[float] = []
    for name, value in (("bid", quote.bid), ("ask", quote.ask)):
        if value is None or isinstance(value, bool):
            raise ValueError(f"{label} for {symbol} is unusable: missing {name} side ({value!r})")
        try:
            price = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"{label} for {symbol} is unusable: {name} is not numeric ({value!r})"
            ) from exc
        if not math.isfinite(price) or price <= 0:
            raise ValueError(
                f"{label} for {symbol} is unusable: {name} is not positive and finite ({value!r})"
            )
        sides.append(price)
    bid, ask = sides
    if bid > ask:
        raise ValueError(f"{label} for {symbol} is crossed: bid={bid!r} > ask={ask!r}")
    return bid, ask


#: How far a quote time may lie in the future before it is treated as a clock
#: or feed fault rather than skew between our clock and the broker's (#125).
LIVE_QUOTE_FUTURE_SKEW_SECONDS = 2.0

#: Freshness verdicts of :func:`live_quote_time_rule`.
QUOTE_TIME_RULE_MISSING = "quote_time_missing"
QUOTE_TIME_RULE_INVALID = "quote_time_invalid"
QUOTE_TIME_RULE_IN_FUTURE = "quote_time_in_future"
QUOTE_TIME_RULE_STALE = "quote_stale"


def live_quote_time_rule(
    timestamp: object, *, now: datetime, max_age_seconds: float
) -> tuple[str | None, float | None]:
    """Freshness verdict and age in seconds for a quote time (#125).

    Fails closed: a missing time, anything but a timezone-aware datetime, a
    time beyond :data:`LIVE_QUOTE_FUTURE_SKEW_SECONDS` in the future, or a
    quote older than ``max_age_seconds`` all reject. One implementation for
    every layer that gates or sizes on a broker quote — the entry-deviation
    gate, the pip-value conversion check and the pre-submit caps (#302) must
    agree on what "current" means.
    """
    if timestamp is None:
        return QUOTE_TIME_RULE_MISSING, None
    if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
        return QUOTE_TIME_RULE_INVALID, None
    age = (now - timestamp).total_seconds()
    if -age > LIVE_QUOTE_FUTURE_SKEW_SECONDS:
        return QUOTE_TIME_RULE_IN_FUTURE, age
    if age > max_age_seconds:
        return QUOTE_TIME_RULE_STALE, age
    return None, age


@dataclass(frozen=True)
class LivePipValue:
    """What one qty unit of a symbol gains or loses per 1.0 price move (#146).

    ``value`` is the ``pip_value`` the risk engine sizes with: account-currency
    P&L of ONE adapter qty unit when the price moves by 1.0 (one whole price
    unit, not one pip), so ``qty = risk_amount / (stop_distance * value)`` and
    the position's notional is ``qty * price * value``. It is
    ``units_per_qty * conversion_rate``:

    * ``units_per_qty``: base-asset units one qty unit stands for (cTrader:
      0.01 lot, e.g. 1,000 EUR for EURUSD; Alpaca: one share).
    * ``conversion_rate``: account-currency value of one unit of the symbol's
      quote currency (1.0 when they are the same).

    ``conversion_quotes`` are the live quotes the rate was derived from, one
    per conversion hop. The daemon checks each one against the deployment's
    quote-age limit and refuses the entry when one is stale, so a broker that
    converts must return them. ``source`` names where the figures came from so
    a persisted signal can be traced back.
    """

    value: float
    units_per_qty: float
    conversion_rate: float
    quote_asset: str
    account_asset: str
    source: str
    conversion_symbols: tuple[str, ...] = ()
    conversion_quotes: tuple[LiveQuote, ...] = ()


#: Operator-facing noun for each :class:`ControlOutcome` bucket in
#: :meth:`ControlOutcome.describe`. A bucket without an entry is humanized
#: from its field name, so a future bucket still appears in the sweep summary
#: instead of vanishing.
_CONTROL_OUTCOME_DESCRIBE_LABELS = {
    "unidentified": "unidentifiable",
    "failed": "refused",
    "pending_cancel": "pending cancel",
    "unknown": "unknown",
    "unmatched": "matched nothing",
    "executed": "executed (not fill-less)",
}

#: ``ControlOutcome`` fields that never count against ``complete``: the
#: success count itself and the tolerated ``pending_cancel`` bucket. Named
#: once so a future outcome bucket is classified deliberately - a new field
#: defaults to blocking ``complete``, never to tolerated.
_COMPLETE_NEUTRAL_FIELDS = frozenset(
    {"completed", "pending_cancel", "unmatched", "executed"}
)


@dataclass(frozen=True)
class ControlOutcome:
    """What a cancel or flatten sweep actually achieved, including what it did not.

    A bare count cannot answer the only question the caller has - "is the account flat and
    disarmed?" - because `completed > 0` is equally true of a sweep that closed one of three
    positions. Reporting that as success is how a stopped deployment ends up with open exposure
    and a dashboard that says `stopped`.

    So the outcome carries the three ways a sweep can fall short of complete:

    ``completed``     items the broker accepted (orders cancelled, positions closed)
    ``unidentified``  items the adapter could see but could not address - no id, no volume, an
                      unreadable status. Not an error to retry blindly; the payload is the
                      problem, so it is named rather than skipped.
    ``failed``        items the broker refused, or where the request raised
    ``pending_cancel`` ids whose cancel the broker accepted but which were still listed as
                      cancelling on the verification re-read. They do not make the sweep
                      incomplete (the cancel was accepted), but such an order may still
                      fill in a cancel/fill race, so a STOPPED deployment must not be
                      stamped enforced while any remain. Empty for brokers with no such state.
    ``unknown``       items whose outcome could not be classified - the request may or
                      may not have landed (e.g. a response whose type this client cannot
                      name). Its own bucket, deliberately not ``failed``: the broker did
                      not refuse anything, it answered in a way that cannot be read. The
                      item is retried like a failure but an operator can tell "the broker
                      said no" from "we do not know".
    ``unmatched``     refs a named cancel (``cancel_orders`` / ``cancel_orders_by_symbol``)
                      was handed that named no listed working order this cancel could act
                      on, on their symbol (attached position protections excluded). Not
                      outstanding - nothing was found to rest - so it neither makes the
                      sweep incomplete nor blocks a stamp. It exists so a caller can tell
                      "cancelled" from "already gone": a ref that matched nothing may have
                      FILLED just before the cancel, so it does not prove a retirement
                      (#562, Opus bundle 129 B2). A row's refs carry both its signal id and
                      its broker id, so one ref of a cancelled order is often unmatched.
    ``executed``      refs naming an order this named cancel acted on that carried executed
                      quantity - partially filled before the cancel, or filled instead of
                      cancelling. Neutral like ``unmatched`` (the lot exists and is a
                      position now), but not a fill-less retirement: the runner never
                      frees such a row's cap slot (#562, Opus bundle 131 D1/D2).

    ``complete`` is the contract: a caller may only treat the account as stopped/flat when the
    sweep was complete. A partial sweep must be retried or escalated, never recorded as enforced.
    An empty sweep is complete (there was nothing to do), which is why the flag is not
    ``completed > 0``.

    Every field except ``completed`` is a ``tuple[str, ...]`` outcome bucket;
    ``_merge_control_outcomes`` folds them by field name, so a new bucket must
    keep that shape to merge correctly. Outcomes must be exactly
    ``ControlOutcome``, not a subclass: the scoped merge rejects subclasses
    because a subclass bucket would be silently dropped from the fold the
    stamp gate reads.
    """

    completed: int = 0
    unidentified: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    pending_cancel: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()
    unmatched: tuple[str, ...] = ()
    executed: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        """Whether every item the adapter could see was acted on successfully.

        Deliberately tolerates ``pending_cancel``; callers that must know
        whether anything can still fill or rest should use ``outstanding``.
        Field-driven so a future outcome bucket cannot report complete while
        carrying outstanding items the stamp gate never sees.
        """
        return all(
            not getattr(self, field_info.name)
            for field_info in fields(self)
            if field_info.name not in _COMPLETE_NEUTRAL_FIELDS
        )

    @property
    def outstanding(self) -> bool:
        """``not complete`` plus ``pending_cancel``: anything that may still fill."""
        return not self.complete or bool(self.pending_cancel)

    def describe(self) -> str:
        """A one-line summary for logs and operator messages.

        Field-driven like :attr:`complete`: every non-``completed`` bucket is
        named from ``dataclasses.fields`` so a future bucket cannot be
        invisible in the stamp log while ``complete`` still sees it.
        """
        if not self.outstanding:
            return f"{self.completed} completed, nothing outstanding"
        parts = []
        for field_info in fields(self):
            if field_info.name == "completed":
                continue
            items = getattr(self, field_info.name)
            if not items:
                continue
            label = _CONTROL_OUTCOME_DESCRIBE_LABELS.get(
                field_info.name, field_info.name.replace("_", " ")
            )
            parts.append(f"{len(items)} {label} {sorted(items)}")
        return f"{self.completed} completed, " + ", ".join(parts)


def coerce_positive_live_qty(value: Any, *, field_name: str = "qty") -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be numeric") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{field_name} must be finite and positive")
    return parsed


#: Values :meth:`BaseLiveAdapter.get_order_state` may return. ``None`` means
#: "unknown" and always fails closed in the reconciler. ``ORDER_STATE_FILLED``
#: distinguishes a fully executed order from other terminal outcomes so
#: fill-aware workflows can tell "filled" from "died unfilled" without a
#: second broker call.
ORDER_STATE_WORKING = "working"
ORDER_STATE_TERMINAL = "terminal"
ORDER_STATE_FILLED = "filled"


@dataclass(frozen=True)
class BrokerOrderView:
    """One working broker order, normalized for reconciliation (#303).

    ``protection`` marks position-protection orders (bracket legs, attached
    stop/target orders) so the reconciler does not mistake them for untracked
    entry or exit orders.
    """

    order_id: str
    client_order_id: str = ""
    symbol: str = ""
    side: str = ""
    qty: float | None = None
    order_type: str = ""
    protection: bool = False


@dataclass(frozen=True)
class InstrumentSpec:
    """The broker's trading grid for one symbol, to the extent known.

    Every field is optional: ``None`` means "the adapter cannot say", never
    a guessed value — a value read from the adapter's declared fallback
    table still counts as known. ``qty_step`` is the smallest workable
    quantity increment an exit is floored to, ``qty_tolerance`` the
    precision ledger sums and broker positions agree to, ``price_tick``
    the smallest absolute price increment (not the relative-distance
    grid) and ``min_qty`` the smallest submittable quantity — all in the
    adapter's own qty and price units.
    """

    qty_step: float | None = None
    qty_tolerance: float | None = None
    price_tick: float | None = None
    min_qty: float | None = None


#: ``OwnedPositionsResolution`` buckets that never block the stamp - both are
#: fully accounted for. Every other field must be a known blocking bucket;
#: ``__post_init__`` rejects a field that is in neither set so a future bucket
#: cannot be silently ignored OR silently tolerated.
_OWNED_RESOLUTION_NEUTRAL_FIELDS = frozenset(
    {"owned_position_ids", "foreign_position_ids"}
)
_OWNED_RESOLUTION_BLOCKING_FIELDS = frozenset({"unresolved"})


@dataclass(frozen=True)
class OwnedPositionsResolution:
    """Attribution of the account's open positions to a set of entry signals (#422).

    ``owned_position_ids`` are the positions whose opening orders all resolve
    into the caller's entry-signal set - exclusively the caller's, so closing
    them cannot touch a sibling deployment's exposure. ``unresolved`` names
    positions that could not be proven foreign-or-owned: an unreadable order
    list, an opener no persisted signal claims (alone or alongside resolved
    ones), an owned opener mixed with anything else, or no opening order at
    all. Only positions whose openers ALL resolve to signals outside the
    owned set are provably not ours - they land in ``foreign_position_ids``
    so the sweep can account for every open position, not silently skip them.
    """

    owned_position_ids: tuple[int, ...]
    unresolved: tuple[str, ...]
    foreign_position_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        unclassified = {
            field_info.name
            for field_info in fields(self)
        } - _OWNED_RESOLUTION_NEUTRAL_FIELDS - _OWNED_RESOLUTION_BLOCKING_FIELDS
        if unclassified:
            raise ValueError(
                "OwnedPositionsResolution field(s) not classified for the "
                f"stamp gate: {sorted(unclassified)}; add new buckets to "
                "_OWNED_RESOLUTION_NEUTRAL_FIELDS (provably not ours) or "
                "_OWNED_RESOLUTION_BLOCKING_FIELDS (outstanding)"
            )

    @property
    def blocks_stamp(self) -> bool:
        """Whether any non-owned, non-foreign bucket is non-empty.

        Field-driven so a future resolution bucket cannot be silently ignored
        by the stamp gate: anything this build could not classify blocks
        enforcement until it is resolved. ``owned_position_ids`` and
        ``foreign_position_ids`` are the only buckets excluded today - both
        are fully accounted for - and a future bucket must be classified the
        same way: provably-not-ours buckets excluded explicitly, anything
        unresolved left in.
        """
        return any(
            bool(getattr(self, field_info.name))
            for field_info in fields(self)
            if field_info.name not in _OWNED_RESOLUTION_NEUTRAL_FIELDS
        )


#: Slack allowed when comparing a protective stop's quantity with the position's
#: (#258). Alpaca reports fractional quantities as floats (0.000143382 and
#: friends) on a 9-decimal quantity step, and its declared position tolerance
#: is half a step, so the slack is half a step too: a stop one full step over
#: the held quantity is a real over-coverage, not broker float noise. The
#: trailing loop (which asks for a resize) and the adapter (which re-checks
#: before it cancels) share this one number, so they cannot disagree about
#: what "oversized" means.
PROTECTIVE_STOP_QTY_TOLERANCE = 5e-10


def protective_stop_is_oversized(stop_qty: float | None, held: float) -> bool:
    """Whether a stop covering ``stop_qty`` covers more than ``held`` (#258).

    A stop the broker reports no quantity for is not oversized - nothing is
    known to be wrong with it.
    """
    return stop_qty is not None and stop_qty > abs(held) + PROTECTIVE_STOP_QTY_TOLERANCE


@dataclass(frozen=True)
class ProtectiveStop:
    """One working broker-side stop order that protects an open position.

    ``side`` is the *order* side: a ``sell`` stop protects a long, a ``buy``
    stop protects a short. ``order_id`` names the order for an amendment and
    changes when the broker replaces the order.
    """

    order_id: str
    symbol: str
    side: str
    stop_price: float
    #: Quantity the stop order covers, when the broker reports it. Informational
    #: (excluded from equality): an amendment moves the price only, so the caller
    #: compares it with the position and, when the stop covers more than is held,
    #: asks ``resize_protective_stop`` to correct it before trailing (#258).
    qty: float | None = field(default=None, compare=False)
    #: The order's client order id as the broker knows it, so an amendment can
    #: carry it through a replace instead of losing its attribution marker.
    #: Informational (excluded from equality), like ``qty``.
    client_order_id: str = field(default="", compare=False)


class BaseLiveAdapter(ABC):
    """Abstract broker adapter for live order routing and fill streaming.

    Capability contract: every optional member is declared on this class so
    callers never probe with ``getattr``/``hasattr`` and mypy sees the whole
    surface. The not-supported rule is uniform — a method that cannot be
    provided raises ``NotImplementedError``, a query returns its documented
    "cannot say" value, and ``supports_*`` properties return ``False``.
    Implementations must never let ``NotImplementedError`` escape for any
    other reason: a genuine failure raises a different exception, which
    callers treat as unreadable rather than unsupported.
    """

    #: Broker key as used by ``LiveAccountConfig.broker`` and by the per-broker
    #: trailing-mode table in ``shared.trailing``. Blank means "unknown", which
    #: every per-broker lookup treats as the fail-closed baseline.
    broker_name: str = ""

    #: Connection/readiness state the daemon's readiness probe reads. ``None``
    #: means "the adapter never reported it" and counts as ready - only a
    #: literal ``False`` blocks (Alpaca has no ``_authenticated`` at all).
    _connected: bool | None = None
    _authenticated: bool | None = None

    #: Whether connecting reports pending entries that filled after their expiry
    #: (#580). Only the daemon sets it. Preflight and the smoke scripts connect
    #: too, but have no alert channel, so they must not use up the one alert.
    reports_late_pending_fills: bool = False

    @property
    def order_placement_account_id(self) -> str:
        """The ``live_accounts.id`` whose broker book this adapter mutates.

        Adapters name the broker account differently (Alpaca stores the live
        account id directly; cTrader stores the cTrader trader id separately
        from the configured account id), but the shared order-placement lock
        must key on the same account the daemon's deployments use.
        """
        for attr in ("account_id", "account_config_id"):
            value = getattr(self, attr, None)
            if value:
                return str(value)
        return ""

    def order_placement_lock(self) -> AbstractAsyncContextManager[None]:
        """The shared per-account critical section for adapter-internal paths.

        Adapter code that reads broker position/order state and then writes -
        outside the daemon's submit chokepoints - takes this same lock so it
        serialises with signal submissions and STOPPED/kill-switch flattens
        (#362). It is not re-entrant: a path already inside the daemon's
        ``submit_order`` call must not take it again.
        """
        return account_order_placement(self.order_placement_account_id)

    @abstractmethod
    async def connect(self) -> None:
        """Initialize broker REST/stream clients and validate connectivity."""

    @abstractmethod
    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        """Submit an order for the given signal and return broker order id.

        ``qty`` is the trusted quantity channel: callers that have already run
        risk sizing (the daemon's ``submit_order_with_risk``) pass the sized
        quantity explicitly so adapters never have to trust signal metadata.
        Live submissions must provide a finite, positive quantity.
        """

    @abstractmethod
    async def listen_executions(self) -> None:
        """Block and listen for execution updates, persisting fills to storage."""

    @abstractmethod
    async def get_balance(self) -> tuple[float, float]:
        """Return current account (balance, equity)."""

    async def get_equity(self) -> float:
        """Account equity including unrealized P&L, for the loss breaker (#301).

        Defaults to ``get_balance()[1]``: adapters whose balance tuple already
        carries true equity (Alpaca's ``account.equity``) need no override.
        Adapters whose ``get_balance`` equity slot is really balance (cTrader,
        per the #267 decision that sizing stays on realized balance) override
        this so ONLY the breaker sees equity-with-unrealized-P&L. Sizing must
        keep reading ``get_balance`` - this method exists so the breaker never
        changes what sizing sees.
        """
        _, equity = await self.get_balance()
        return float(equity)

    async def get_quote(self, symbol: str) -> LiveQuote:
        """Return the current broker bid/ask for ``symbol``.

        Raises NotImplementedError when the broker cannot provide one. The daemon treats that
        (and any other failure) as "no quote", which rejects the entry: the deviation gate
        fails closed rather than submitting an order it could not check.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot provide a live quote")

    async def get_pip_value(self, symbol: str) -> LivePipValue:
        """Return the account-currency value of one qty unit per 1.0 price move.

        The risk engine divides the risk budget by ``stop_distance * value``,
        so a wrong value scales the size by the same factor (#146: an implicit
        1.0 oversized cTrader FX entries ~1000x). It must come from the broker
        or trusted configuration, never from signal metadata. Raises
        NotImplementedError when the adapter cannot provide it; the daemon
        treats that (and any other failure) as "unknown" and refuses the entry.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot provide a pip value")

    # ── ledger pip value (#784) ──────────────────────────────────────────────
    #
    # ``live_executions.pip_value`` stores the account-currency value of one
    # ``filled_qty`` unit per 1.0 price move - the same ``LivePipValue.value``
    # sizing uses. The booking path must NEVER wait on the broker for it, so
    # the value lives in a per-adapter cache that every ``get_pip_value``
    # caller warms. A miss returns None - the row stores NULL and the viewer
    # reports the money as unknown - and starts a background lookup.
    #
    # The quote->account rate moves, so an old value also starts a lookup, but
    # the fill being booked still takes the last one: the stored value can lag
    # by the time since this symbol's last lookup.
    #
    # A row booked on a cold cache is remembered and filled once a lookup for
    # its symbol succeeds. Only rows this process inserted: an older NULL row's
    # rate is unknown. The rate written can therefore be younger than the fill -
    # hours for a deal recovered after downtime - which is accepted.
    #
    # Only cTrader stamps its fills: it is the broker that declares
    # ``fills_need_pip_value`` (``shared/broker_facts.py``).

    #: A cached value older than this is looked up again in the background.
    _LEDGER_PIP_VALUE_REFRESH_SECONDS = 300.0
    #: Minimum seconds between the lookups the booking path starts for one
    #: symbol, so an unresolvable symbol cannot turn every fill into a call.
    _LEDGER_PIP_VALUE_RETRY_SECONDS = 60.0
    #: Remembered unvalued rows per symbol; the oldest are dropped beyond it.
    _LEDGER_PIP_VALUE_MAX_PENDING = 1000

    def _note_pip_value_for_ledger(self, symbol: str, value: float) -> None:
        """Cache ``value`` as ``symbol``'s ledger pip value (#784).

        Called by ``get_pip_value`` on success. Non-finite or
        non-positive values are refused: they would corrupt every PnL derived
        from the rows.
        """
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            return
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return
        if usable_pip_value(number) is None:
            return
        cache = getattr(self, "_ledger_pip_value_cache", None)
        if cache is None:
            cache = {}
            self._ledger_pip_value_cache: dict[str, tuple[float, float]] = cache
        cache[normalized] = (number, time.monotonic())
        self._schedule_ledger_pip_value_backfill(normalized)

    def _remember_unvalued_ledger_row(self, symbol: str, execution_id: UUID) -> None:
        """Note an execution this process just booked with ``pip_value`` NULL.

        Never raises: this runs inside fill booking. An id that was not inserted
        (a redelivery or an amendment) matches no row and changes nothing.
        """
        try:
            normalized = str(symbol or "").strip().upper()
            pending = getattr(self, "_ledger_pip_value_pending_rows", None)
            if pending is None:
                pending = {}
                self._ledger_pip_value_pending_rows: dict[str, dict[str, None]] = pending
            rows = pending.setdefault(normalized, {})
            rows[str(execution_id)] = None
            while len(rows) > self._LEDGER_PIP_VALUE_MAX_PENDING:
                dropped = next(iter(rows))
                del rows[dropped]
                logger.warning(
                    "Too many unvalued fills; this one keeps pip_value NULL",
                    extra={"data": {"symbol": normalized, "execution_id": dropped}},
                )
            # The lookup may have finished while the row was being written.
            if normalized in getattr(self, "_ledger_pip_value_cache", {}):
                self._schedule_ledger_pip_value_backfill(normalized)
        except Exception:  # except-kind: loop-survival
            logger.exception(
                "Could not remember an unvalued fill", extra={"data": {"symbol": symbol}}
            )

    def _schedule_ledger_pip_value_backfill(self, symbol: str) -> None:
        """Start at most one background write of ``symbol``'s remembered rows."""
        if not getattr(self, "_ledger_pip_value_pending_rows", {}).get(symbol):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        tasks = getattr(self, "_ledger_pip_value_backfills", None)
        if tasks is None:
            tasks = {}
            self._ledger_pip_value_backfills: dict[str, asyncio.Task[None]] = tasks
        running = tasks.get(symbol)
        if running is None or running.done():
            tasks[symbol] = loop.create_task(self._backfill_ledger_pip_value(symbol))

    async def _backfill_ledger_pip_value(self, symbol: str) -> None:
        """Write the cached value into the remembered rows; keep them on failure."""
        from live_runner.ledger import store as ledger_store

        rows = self._ledger_pip_value_pending_rows[symbol]
        try:
            while rows:
                batch = list(rows)
                value, _noted_at = self._ledger_pip_value_cache[symbol]
                await asyncio.to_thread(
                    ledger_store.fill_missing_live_execution_pip_values, batch, value
                )
                for execution_id in batch:
                    rows.pop(execution_id, None)
        except Exception as exc:  # except-kind: loop-survival
            # The next successful lookup of this symbol tries again.
            logger.warning(
                "Could not write pip values into unvalued fills",
                extra={"data": {"symbol": symbol, "error": str(exc)}},
            )

    def _ledger_pip_value_for_fill(self, symbol: str) -> float | None:
        """The cached ledger pip value for ``symbol``, or None (#784).

        Synchronous, non-blocking and never raising by contract: this runs
        inside fill booking, where an exception would drop the fill.
        """
        try:
            normalized = str(symbol or "").strip().upper()
            if not normalized:
                return None
            cached = getattr(self, "_ledger_pip_value_cache", {}).get(normalized)
            if cached is None:
                self._schedule_ledger_pip_value_refresh(normalized)
                return None
            value, noted_at = cached
            if time.monotonic() - noted_at >= self._LEDGER_PIP_VALUE_REFRESH_SECONDS:
                self._schedule_ledger_pip_value_refresh(normalized)
            return value
        except Exception:  # except-kind: loop-survival
            logger.exception(
                "Ledger pip value read failed", extra={"data": {"symbol": symbol}}
            )
            return None

    def _schedule_ledger_pip_value_refresh(self, symbol: str) -> None:
        """Start at most one background ``get_pip_value`` per symbol per interval."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # A synchronous caller: nothing to schedule on; a later fill retries.
            return
        tasks = getattr(self, "_ledger_pip_value_tasks", None)
        if tasks is None:
            tasks = {}
            # Held here so a running lookup is not garbage-collected.
            self._ledger_pip_value_tasks: dict[str, asyncio.Task[None]] = tasks
        running = tasks.get(symbol)
        if running is not None and not running.done():
            return
        next_attempts = getattr(self, "_ledger_pip_value_next_attempt", None)
        if next_attempts is None:
            next_attempts = {}
            self._ledger_pip_value_next_attempt: dict[str, float] = next_attempts
        now = time.monotonic()
        if now < next_attempts.get(symbol, 0.0):
            return
        next_attempts[symbol] = now + self._LEDGER_PIP_VALUE_RETRY_SECONDS
        tasks[symbol] = loop.create_task(self._refresh_ledger_pip_value(symbol))

    def _cancel_ledger_pip_value_tasks(self) -> None:
        """Stop background work; a stamping adapter's ``disconnect`` calls this.

        A write already on its thread completes, as other ledger writes do.
        Remembered rows stay for a later lookup on this adapter.
        """
        for name in ("_ledger_pip_value_tasks", "_ledger_pip_value_backfills"):
            tasks = getattr(self, name, {})
            for task in tasks.values():
                if not task.done() and not task.get_loop().is_closed():
                    task.cancel()
            tasks.clear()
        # A cancelled lookup never answered: a reconnect may ask again at once.
        getattr(self, "_ledger_pip_value_next_attempt", {}).clear()

    async def _refresh_ledger_pip_value(self, symbol: str) -> None:
        """Best-effort ``get_pip_value`` for the ledger cache (#784).

        The task is detached, so a failure is logged once per symbol and the
        cache keeps what it has.
        """
        try:
            # A disconnected or unauthenticated adapter's get_pip_value would
            # open a session as a side effect of bookkeeping.
            if getattr(self, "_connected", None) is not True:
                return
            if getattr(self, "_authenticated", None) is False:
                return
            resolved = await self.get_pip_value(symbol)
            self._note_pip_value_for_ledger(symbol, float(resolved.value))
        except Exception as exc:  # except-kind: loop-survival
            warned = getattr(self, "_ledger_pip_value_warned", None)
            if warned is None:
                warned = set()
                self._ledger_pip_value_warned: set[str] = warned
            if symbol not in warned:
                warned.add(symbol)
                logger.warning(
                    "Ledger pip value lookup failed; fills keep the last value, "
                    "or book pip_value NULL if there is none",
                    extra={"data": {"symbol": symbol, "error": str(exc)}},
                )

    async def resolve_exit_position_target(
        self, symbol: str, entry_signal_id: str
    ) -> int | None:
        """The broker position id that ``entry_signal_id``'s order opened (#382).

        Per-lot exits name the entry signal they close; on a hedging broker
        each entry is its own position, so the close must be pinned to that
        position rather than sized off an ambiguous book. Adapters whose
        positions carry no addressable id (netting books) return ``None`` and
        the caller sizes the close off the single symbol position as before.
        Implementations must return ``None`` only when no open position
        resolves - never guess - and may raise when the lookup itself is
        unreadable, which fails the exit closed.
        """
        return None

    async def get_max_leverage(self, symbol: str) -> float | None:
        """The broker's maximum leverage for this account and ``symbol``.

        ``None`` means the broker maximum cannot be determined; callers must
        treat that as 1x (fail safe), never guess a higher ceiling (#240).
        """
        return None

    async def get_used_margin(self) -> float | None:
        """Margin the broker already holds against open positions, account ccy.

        The pre-submit leverage ceiling is MT5-style free margin — account
        equity minus this figure, times the maximum leverage (#359, the live
        half of the #347 backtest rule). ``None`` means it cannot be
        determined; callers must treat that as unverifiable and refuse the
        order (fail closed), never guess a lower figure — an understated used
        margin would overstate free margin.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot report used margin"
        )

    # ── Capability surface probed by callers ────────────────────────────────────────────────
    #
    # The daemon, trailing stops, the internal strategy runner, pre-submit caps and
    # reconciliation used to discover these members with ``getattr``/``callable``
    # probes, each treating a missing one differently. They are declared here so
    # mypy sees the whole contract. The not-supported rule is uniform: a method
    # that cannot be provided raises ``NotImplementedError`` (the convention
    # ``get_quote``/``list_protective_stops`` already use), a query returns its
    # documented "cannot say" value, and ``supports_market_data_timeframe``
    # returns ``False``.
    #
    # ``NotImplementedError`` therefore means exactly one thing: "this adapter
    # does not provide the capability". An implementation must never let
    # ``NotImplementedError`` escape for any other reason — a genuine failure
    # raises a different exception, which callers treat as unreadable rather
    # than unsupported.

    @abstractmethod
    async def disconnect(self) -> None:
        """Release broker clients and streams.

        Required lifecycle surface, like ``connect``: every adapter must
        implement it. The daemon's disconnect phase counts a session that
        did not close as a failed phase, and
        ``live_runner.daemon_supervisor.disconnect_adapter`` treats an
        adapter without the method as a FAILED disconnect - never a clean
        one. An implementation that raises ``NotImplementedError`` is a
        contract violation and counts as a failed disconnect too.

        A correct implementation releases everything the session opened:
        stop websocket/data streams, drop REST and websocket client
        references, clear cached broker state (symbol properties, order
        mappings), and mark the adapter disconnected/authenticated flags
        accordingly — the daemon's disconnect phase is the last chance to
        close the broker session before the process exits.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot disconnect")

    async def get_positions(self) -> list[dict[str, Any]]:
        """Open positions as broker rows (``symbol``/``qty``/side fields).

        Raises NotImplementedError when the broker cannot report positions;
        every caller fails closed on that rather than reading the account as
        flat.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot report positions")

    async def working_order_ids(self) -> set[str]:
        """Ids of every working order: broker order ids and client order ids.

        Used to prove a previous exit finished before sizing the next one.
        Raises NotImplementedError when the broker cannot list them; callers
        fail closed rather than guess which orders are still working.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot list working orders"
        )

    @property
    def is_demo(self) -> bool:
        """Whether this adapter provably routes to a demo/paper account.

        The flag's attribute name comes from the broker registry
        (``shared.broker_facts.BrokerFacts.preflight_demo_field``): Alpaca
        fills ``paper``, cTrader fills ``demo`` — the same field preflight
        resolves, not a second copy of that knowledge. Fails closed on every
        uncertainty: an unknown broker, a missing flag or a flag that is not
        literally ``True`` all read as "not demo". An adapter whose broker is
        not in the registry keeps the old probe's fallback: a literal ``True``
        on either documented flag is the only proof accepted.
        """
        facts = find_broker_facts(self.broker_name)
        if facts is not None:
            return getattr(self, facts.preflight_demo_field, None) is True
        return (
            getattr(self, "demo", None) is True
            or getattr(self, "paper", None) is True
        )

    def instrument_spec(self, symbol: str) -> InstrumentSpec:
        """The instrument's quantity/price grid for ``symbol``.

        Raises NotImplementedError when the adapter cannot describe the
        instrument; callers fail closed rather than guess a grid. Fields the
        adapter does not know stay ``None`` — never an invented tick.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot describe instrument {symbol!r}"
        )

    def exit_qty_step(self, symbol: str) -> float:
        """The instrument's smallest workable quantity step in qty units.

        A property of the instrument, not of the order side: exit quantities
        are floored to it before submission. Raises NotImplementedError when
        the adapter cannot say; callers then leave the conversion to the
        adapter's own submit path.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot report a quantity step"
        )

    def position_qty_tolerance(self, symbol: str) -> float:
        """The quantity precision ledger sums and broker positions agree to.

        Half of the instrument's smallest quantity step. Raises
        NotImplementedError when the adapter cannot say; callers then use the
        strict default, which never widens a match.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot report quantity precision"
        )

    async def get_market_data(
        self,
        symbol: str,
        *,
        timeframe: str,
        limit: int = 200,
    ) -> pd.DataFrame:
        """Recent closed bars for ``symbol`` on ``timeframe`` as an OHLCV frame.

        Raises NotImplementedError when the broker cannot serve market data;
        callers fail closed rather than evaluate a strategy on guessed bars.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot serve market data"
        )

    def supports_market_data_timeframe(self, timeframe: str) -> bool:
        """Whether :meth:`get_market_data` can serve ``timeframe``.

        ``False`` means no retry can make the broker serve it, so callers
        refuse the timeframe instead of polling a feed that cannot answer. It
        is also the default: an adapter that overrides ``get_market_data`` has
        to declare the timeframes its feed provides here as well (#765).
        """
        return False

    async def account_type(self) -> str | None:
        """The account's proven type (``hedged``/``netted``/...) or ``None``.

        ``None`` means "not proven" and is the fail-closed answer: only
        adapters whose broker exposes the account type override this.
        Implementations may negatively cache an unreadable read for a short
        bounded window so an outage does not cost a broker request on every
        call; a proven read may be cached permanently.
        """
        return None

    # ── Stop amendment (live trailing stops, issue #167) ──────────────────────────────────────
    #
    # A trailing stop is executed live by moving the broker-side protective stop. An adapter
    # may only declare the capability when its amendment can never leave the position without
    # a stop: either the broker amends in place, or it replaces atomically (the previous stop
    # keeps working until the replacement is accepted, and stays if it is refused). An adapter
    # that would have to cancel and re-submit must NOT declare it. Without the capability the
    # live path refuses every trailing mode except "none" for that adapter.

    @property
    def supports_stop_amendment(self) -> bool:
        """Whether this adapter can safely amend a broker-side protective stop."""
        return False

    async def list_protective_stops(self) -> list[ProtectiveStop]:
        """Working stop orders on the reducing side of each open position.

        Read from the broker on every call: this is the source of truth a trail continues
        from, including after a daemon restart.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot list protective stops")

    async def list_reconciliation_orders(self) -> list[BrokerOrderView]:
        """Every working order on the account, normalized for reconciliation.

        Unlike :meth:`working_order_ids`, this view keeps the client order id and
        marks position-protection orders so the reconciler can tell an untracked
        entry/exit from a bracket leg or attached stop/target (#303).
        """
        raise NotImplementedError(f"{type(self).__name__} cannot list reconciliation orders")

    async def get_order_state(self, order_id: str, *, client_order_id: str = "") -> str | None:
        """Classify one order the ledger expects, by broker or client order id.

        Returns ``"working"`` when the broker still has it open,
        ``"terminal"`` when it reached a final state other than filled
        (cancelled, expired, rejected), ``"filled"`` when it executed,
        and ``None`` when the state cannot be determined - an unknown answer
        must never suppress a reconciliation finding (#303).
        """
        raise NotImplementedError(f"{type(self).__name__} cannot look up order state")

    def round_stop_price(self, stop: ProtectiveStop, price: float) -> float:
        """Round a computed stop to a price the broker accepts.

        Rounds away from the market (down for a sell stop, up for a buy stop), so the rounded
        stop is never tighter than the computed one.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot round stop prices")

    async def amend_protective_stop(
        self, stop: ProtectiveStop, new_stop_price: float
    ) -> ProtectiveStop:
        """Move one protective stop to ``new_stop_price`` and return the stop now working.

        Must raise when the broker refuses or the outcome is not confirmed; in that case the
        previous stop must still be in force. Never cancels before the replacement is
        confirmed.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot amend protective stops")

    @property
    def supports_protective_stop_resize(self) -> bool:
        """Whether :meth:`resize_protective_stop` is implemented for this broker (#258)."""
        return False

    async def resize_protective_stop(self, stop: ProtectiveStop) -> bool:
        """Resize a stop that covers more than the position holds to the held quantity.

        ``True`` when the broker now holds protection sized to the position;
        ``False`` when nothing was resized this time (the stop no longer
        covers more than is held, it left the book, or a safety check deferred
        or refused the resize). Not every ``False`` is logged, so a caller must
        not rely on the implementation to report a stop that stays oversized;
        the trailing loop reports it itself
        (``LiveTrailingStopManager._report_oversized_transition``).

        Unlike :meth:`amend_protective_stop` this may cancel before it places:
        a broker that cannot change an order's quantity in place can only
        resize by cancel and re-place, and the implementation then owns
        putting protection back when the placement fails.

        An implementation that cancels first must re-establish, under its own
        order locks and before the cancel: a fresh read of the working book
        and the position, that the stop is still working and still oversized
        (``protective_stop_is_oversized``), that nothing else (an exit in
        flight, a pending re-protection) is moving the position, and that the
        replacement can be placed now (open session, stop not through the
        market). The cancel must be recoverable after a crash, and a failed
        placement must put protection back.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot resize protective stops")

    # ── Operator safety controls ──────────────────────────────────────────────────────────────
    #
    # Status semantics built on top of these:
    #   PAUSED  -> stop opening new positions; orders and positions are left untouched, and the
    #              deployment can be resumed. The one exception is resting pending entries
    #              (#527/#562): the internal strategy runner cancels them on PAUSED, on
    #              opt-out, and on every skip branch (unusable config, unloadable strategy,
    #              adapter without bars) because nothing would manage a later fill — each
    #              cancelled pending is logged at WARNING with its reason.
    #   STOPPED -> stop opening new positions, cancel every open order, then flatten every open
    #              position. Deliberately not implicit in PAUSED, so pausing never liquidates.
    #
    # Adapters that cannot honour a control leave it unsupported so the caller fails loudly
    # instead of reading a silent no-op as "nothing was open".

    @property
    def supports_cancel_orders(self) -> bool:
        """Whether :meth:`cancel_open_orders` is implemented for this broker."""
        return False

    @property
    def supports_flatten(self) -> bool:
        """Whether :meth:`close_all_positions` is implemented for this broker."""
        return False

    @property
    def pending_entry_order_types(self) -> frozenset[str]:
        """Resting entry order types this adapter can submit with protection (#527).

        The values are the ``pending_entry_order_type`` spellings
        (``"stop"``, ``"limit"``). An adapter declares a type only when the
        resting order can carry the same protective SL/TP a market entry
        gets — cTrader attaches relative SL/TP to STOP/LIMIT orders
        directly; Alpaca can only do so for ``"limit"`` parents (its
        bracket/OTO classes reject stop parents, so a stop entry would open
        unprotected — the #241 split is the tracked follow-up). The empty
        default refuses every pending entry loudly.
        """
        return frozenset()

    def round_pending_entry_level(
        self,
        *,
        symbol: str,
        order_type: str,
        action: str,
        level: float,
    ) -> float:
        """Round a pending-entry trigger price onto the instrument's tick (#527).

        Non-aggressive, so rounding can never make the order fill earlier or
        on better terms than the strategy asked: a buy stop rounds UP (it
        triggers later, never sooner), a buy limit rounds DOWN (it never
        pays more than the level), a sell stop rounds DOWN and a sell limit
        rounds UP. The identity default leaves the level untouched — an
        adapter that cannot prove the instrument's tick must not guess one.
        """
        return float(level)

    async def cancel_open_orders(self) -> ControlOutcome:
        """Cancel every working order for this account.

        Raises NotImplementedError when the broker cannot do this, so a caller cannot mistake a
        silent no-op for "nothing was open".
        """
        raise NotImplementedError(f"{type(self).__name__} cannot cancel open orders")

    async def cancel_orders(
        self, order_refs: Collection[str], *, symbol: str
    ) -> ControlOutcome:
        """Cancel the working orders ``order_refs`` names on ``symbol``.

        ``order_refs`` carries broker order ids and client order ids (the
        persisted signal id) of orders the caller owns - the internal
        strategy runner uses it to retire one deployment's still-working
        entry orders before a strategy exit (#382). The adapter cancels
        exactly the working orders it can match on either id, on the named
        symbol, and nothing else: other deployments' orders and position
        protections are never touched. Raises NotImplementedError when the
        broker cannot cancel a named subset, so a caller cannot mistake a
        silent no-op for "the orders are gone".

        An implementation MUST report every ref that named no listed working
        order it could act on in ``ControlOutcome.unmatched``, an accepted
        cancel still listed as cancelling in ``pending_cancel``, and every
        ref of an order it acted on that carried executed quantity (before
        or instead of the cancel) in ``executed``. The
        internal strategy runner treats a ref that is neither unmatched nor
        outstanding as a proven retirement (#562, Opus bundle 130), so an
        adapter that leaves ``unmatched`` empty fails open there.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot cancel named orders"
        )

    async def cancel_orders_by_symbol(
        self, order_refs_by_symbol: Mapping[str, Collection[str]]
    ) -> ControlOutcome:
        """Cancel named working orders across several symbols in one sweep (#422).

        The scoped-STOPPED counterpart of :meth:`cancel_orders`: the caller
        hands over ``{symbol: refs}`` for every symbol the stopped deployment
        ever signalled, and the adapter matches them against ONE account
        snapshot - a per-symbol sweep would pay one broker reconcile per
        symbol inside the account order lock. Matching rules are identical:
        a working order is cancelled only when a ref names its broker
        ``orderId`` or its ``clientOrderId`` on its own symbol, and position
        protections are never touched. Raises NotImplementedError when the
        broker cannot cancel a named subset in one pass.

        An adapter whose per-symbol :meth:`cancel_orders` delegates here may
        do so safely: this method's NotImplementedError propagates through
        the delegate unchanged, so the caller's per-symbol fallback re-raises
        it instead of recursing. An implementation serving the grouped form
        must still raise - never return a partial outcome - when it cannot
        match every symbol in one snapshot.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot cancel named orders by symbol"
        )

    async def close_all_positions(self) -> ControlOutcome:
        """Flatten every open position for this account.

        Raises NotImplementedError when the broker cannot do this.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot close positions")

    async def flatten_symbols(self, symbols: Collection[str]) -> ControlOutcome:
        """Cancel every working order on ``symbols`` and close their positions.

        The netted shared-account counterpart of :meth:`close_all_positions`
        (#422): on an account that cannot prove per-position ownership a
        stopped deployment may only touch the symbols no other deployment
        trades, so the sweep is scoped by symbol - every working order on a
        named symbol is cancelled (position protections included, exactly as
        the account-wide flatten's per-symbol pass does) and the symbol's
        net position is closed. Every other symbol on the account is
        untouched. A symbol that still has a working order or an open
        position afterwards is reported in the outcome, so the caller can
        refuse the enforcement stamp. Raises NotImplementedError when the
        broker cannot scope a flatten to named symbols.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot flatten named symbols"
        )

    async def resolve_owned_positions(
        self, owned_entry_signal_ids: Collection[str]
    ) -> OwnedPositionsResolution:
        """Attribute every open position to ``owned_entry_signal_ids`` or not (#422).

        The scoped-STOPPED counterpart of :meth:`resolve_exit_position_target`:
        instead of pinning one lot it classifies the whole book, so a stopped
        deployment on a shared hedging account can close exactly its own
        positions. A position is owned only when every opening order resolves
        into the given signal set - the same exclusive-opener rule the exit
        resolver applies, never "by symbol". Raises NotImplementedError when
        the broker cannot attribute positions to entry signals.

        Passing a SUBSET of a deployment's entry signals widens
        ``foreign_position_ids``: the deployment's other positions classify
        as foreign. Such a resolution answers only "is this position opened
        by one of these signals" (#593) and must not be used to count or
        close a deployment's positions. Position ids are ``int``.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot attribute positions to signals"
        )

    async def close_positions(self, position_ids: Collection[int]) -> ControlOutcome:
        """Close exactly the named open positions at market.

        The scoped counterpart of :meth:`close_all_positions`: every other
        position on the account is untouched. A requested id that is not an
        open position in the fresh read is reported ``unknown`` - it may have
        been this deployment's position that closed in the sub-second window
        since resolution, and "not seen" must never read as "already flat"
        while a stamp could still land. An id that is not a usable positive
        integer is reported ``unidentified`` instead (``bool`` included - it
        is an ``int`` subclass, not a position id). Raises
        NotImplementedError when the broker cannot close a named subset.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot close named positions"
        )

    async def cancel_orphaned_protections(self) -> ControlOutcome:
        """Cancel position-protection orders whose position no longer exists.

        A cleanliness control, not a safety one: an orphaned protection cannot fill, it only
        holds an order slot and misleads an operator reading the account. Adapters raise
        NotImplementedError when they cannot tell an orphan from a live position's stop, so the
        caller reports the account as unswept instead of claiming a clean zero.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot identify orphaned protections"
        )

    async def backfill_commissions(self) -> int:
        """Fill in commissions the broker reports only after the fill. Returns the rows updated.

        A no-op by default: a broker that states its fee on the fill has nothing to backfill.
        Alpaca reports crypto fees only as ``CFEE`` activities posted in batches after the
        fill, and overrides this (#124).
        """
        return 0


def adapter_implements(
    adapter: BaseLiveAdapter, member: Callable[..., Any]
) -> bool:
    """Whether ``adapter`` provides its own callable ``member``.

    ``member`` must be the ``BaseLiveAdapter`` attribute being probed (e.g.
    ``BaseLiveAdapter.get_market_data``): passing the base function means
    mypy checks the name, so a typo is a type error instead of a silently
    ``False`` probe.

    ``False`` covers every case the old ``getattr`` + ``callable`` probes
    treated as "not supported": the attribute is missing, is not callable,
    or is still the ``BaseLiveAdapter`` default — detected by comparing the
    bound method's ``__func__`` against the base function, so plain
    overrides, mixin overrides, decorated overrides and ``unittest.mock``
    doubles all classify correctly. A ``super()``-delegating override counts
    as implemented; the call then raises ``NotImplementedError`` and the
    caller's fail-closed branch applies anyway. ``member`` must be a
    function — passing a data attribute or property raises ``TypeError``.
    """
    if not callable(member):
        raise TypeError(
            f"adapter_implements expects a BaseLiveAdapter method, got {member!r}"
        )
    name = member.__name__
    try:
        bound = attrgetter(name)(adapter)
    except AttributeError:
        return False
    if not callable(bound):
        return False
    return getattr(bound, "__func__", bound) is not member


@dataclass(frozen=True)
class QtyToleranceRead:
    """The outcome of one ``position_qty_tolerance`` adapter read.

    ``status`` is ``"reported"`` (``raw`` holds what the adapter returned),
    ``"unsupported"`` (the documented ``NotImplementedError`` default) or
    ``"error"`` (``error`` holds any other exception). The three stay
    distinct so each caller keeps its own fail-closed policy and logging.
    """

    status: Literal["reported", "unsupported", "error"]
    raw: object = None
    error: Exception | None = None


def read_adapter_qty_tolerance(
    adapter: BaseLiveAdapter, symbol: str
) -> QtyToleranceRead:
    """Ask ``adapter`` for its quantity precision, classified once.

    The daemon's exit sizing and the broker reconciler each carried a copy
    of this read with a different fail-closed policy; the read itself —
    including which exceptions mean "cannot say" — lives here so the two
    cannot drift.
    """
    try:
        return QtyToleranceRead("reported", adapter.position_qty_tolerance(symbol))
    except NotImplementedError:
        return QtyToleranceRead("unsupported")
    except Exception as exc:  # except-kind: money-decision
        return QtyToleranceRead("error", error=exc)


async def read_account_type(adapter: BaseLiveAdapter) -> str | None:
    """The adapter's reported account type, or ``None`` when unreadable.

    ``None`` covers every non-answer: the adapter has no ``account_type``,
    the read raised, or it returned nothing usable. Any caching of an
    unreadable read is the adapter's own responsibility
    (``CTraderLiveAdapter`` negatively caches for ``_ACCOUNT_TYPE_RETRY_SECONDS``);
    this probe calls ``account_type()`` on every pass and does not cache
    itself. Unreadable is never hedging: callers compare against ``"hedged"``.
    """
    if not adapter_implements(adapter, BaseLiveAdapter.account_type):
        return None
    try:
        account_type = await adapter.account_type()
    except NotImplementedError:
        return None
    except Exception as exc:  # except-kind: money-decision
        # WARNING, not ERROR: this probe runs on every caller (exit sizing
        # included), so during a broker outage the ERROR channel would fill
        # with retries of one transient read. The scoped-STOPPED path still
        # emits its own once-per-episode ERROR via the refusal alert.
        logger.warning(
            "account_type() raised during the hedged-account check; treating "
            "the account as unproven",
            extra={"data": {"adapter": type(adapter).__name__, "error": repr(exc)}},
        )
        return None
    normalized = str(account_type or "").strip()
    return normalized or None


def round_pending_level_to_tick(
    level: float,
    tick_at: Callable[[Decimal], Decimal],
    *,
    order_type: str,
    action: str,
) -> float:
    """``level`` on the broker's tick grid, rounded non-aggressively (#527).

    ``tick_at`` gives the price increment at a (finite) price.

    A buy stop and a sell limit round UP, a buy limit and a sell stop DOWN, so
    rounding never makes the resting order fill earlier or on better terms than
    the strategy asked. A non-finite level fails closed with a ``ValueError``:
    ``Decimal`` would raise ``InvalidOperation`` on NaN/inf, an unhandled decimal
    error rather than a named refusal, and a resting trigger that is not a real
    price can never fire honestly (#562 code-review).
    """
    if not math.isfinite(level):
        raise ValueError(
            f"pending entry level must be finite to round onto the tick, "
            f"got {level!r}"
        )
    value = Decimal(repr(float(level)))
    buy = str(action).strip().lower() == "buy"
    is_stop = str(order_type).strip().lower() == "stop"
    rounding = ROUND_CEILING if buy == is_stop else ROUND_FLOOR
    return float(value.quantize(tick_at(value), rounding=rounding))
