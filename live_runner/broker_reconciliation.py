"""Periodic broker reconciliation for live deployments (#303).

The ledger is the local truth for what a deployment owns; the broker is the
truth for what is actually open. This module compares, per account (broker
positions and working orders are account-level), the two views on a schedule:

* signed ledger quantity per symbol vs the broker's net position;
* broker order ids the ledger still expects to be working vs the broker's
  working orders (position-protection legs are marked by the adapter and are
  not treated as untracked entries/exits). An expected order missing from the
  working list is confirmed against the broker's own order state first: a
  terminal order (expired DAY/GTC leg, cancelled IOC remainder, operator
  cancel) is not a mismatch, while working or unknown stays fail closed;
* protective stops vs open broker positions, for adapters that can list them;
* on a proven-hedging account, every open ledger lot mapped to exactly one
  open broker position (#422 step 5). This pass is report-only by design: its
  findings alert and mark the report but never feed the mismatch streak or the
  entry halt, and its broker reads are bounded like the per-order ones (a
  lookup cap plus one phase deadline; lots past the budget fail closed).

The per-position pass reads the broker outside the account order-placement
lock. It resolves lots through the adapter's exit-target resolver, whose
symbol/volume maps the same pass's own ``get_positions`` just refreshed and the
live exit path may rewrite concurrently; the maps are never pinning proof there
either. A pass that runs concurrently with a fill can therefore answer from a
slightly newer book and name a healthy position as missing, so a position
finding on a book that fills mid-pass is a lead to verify, never an action.
Its per-pass cost floor is the set of broker reads it issues: the account's
positions, working orders and stops, the account type, and at most
``MAX_POSITION_RESOLVER_LOOKUPS`` opener-resolver lookups for lots whose fills
predate the persisted ``broker_position_id`` (#577).

Unreadable broker state is a mismatch (fail closed), but never flaps: a halt
requires ``consecutive_mismatches`` (default 2) consecutive bad passes, and a
clean pass resets the streak *and* releases the halt. The halt is entry-only:
it sets a persisted flag the dispatch path checks before submitting an entry
and the submission claim re-checks atomically, so exits, in-flight orders and
trailing stops keep working - a PAUSED status would have frozen all of them,
including the exits a mismatch is meant to protect. The halt and its release
are written to the live control audit trail. The latest pass is written to a
JSON report the viewer serves read-only.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from live_runner.base_adapter import (
    ORDER_STATE_FILLED,
    ORDER_STATE_TERMINAL,
    ORDER_STATE_WORKING,
    BaseLiveAdapter,
    BrokerOrderView,
    ProtectiveStop,
    adapter_implements,
    read_adapter_qty_tolerance,
)
from live_runner.control_state import (
    live_deployment_entries_halt_marker,
    record_live_control_audit,
    resume_live_deployment_entries_halt,
    set_live_deployment_entries_halt,
)
from live_runner.deployments_store import (
    ENTRIES_HALT_ACTOR,
    list_live_deployments,
)
from live_runner.exit_signals import DEFAULT_QTY_TOLERANCE, usable_qty_tolerance
from live_runner.ledger.store import (
    get_account_net_filled_qty_by_deployment,
    list_live_account_filled_symbols,
    list_live_account_open_position_lots,
    list_live_account_order_expectations,
    list_live_broker_position_attributions,
    stamp_live_pending_entry_ended,
)
from live_runner.pending_entries import (
    PENDING_ENTRY_ENDED_AT_KEY,
    is_pending_entry_signal,
    pending_entry_spec,
)
from shared import alerts as shared_alerts
from shared import constants as shared_constants
from shared.logging import get_logger
from shared.lot_grid import floor_qty_to_step
from shared.models import LiveDeploymentConfig
from shared.money import is_bool_value

logger = get_logger("live-runner")

DEFAULT_RECONCILIATION_INTERVAL_SECONDS = 300
DEFAULT_CONSECUTIVE_MISMATCHES = 2
MIN_RECONCILIATION_INTERVAL_SECONDS = 30
MAX_RECONCILIATION_INTERVAL_SECONDS = 86_400
MAX_CONSECUTIVE_MISMATCHES = 10
#: Bound on one of the per-position pass's two ledger reads. A broker read
#: has its own request timeout; a database read can block on a lock or a scan
#: of a grown ledger, and an unbounded one here would hang the whole
#: sequential reconcile loop.
POSITION_DB_READ_TIMEOUT_SECONDS = 30.0
RECONCILIATION_REPORT_FILENAME = "broker_reconciliation_report.json"
#: Bounded re-page cadence for a per-position finding set that stays
#: unchanged: a changed set pages immediately, an unchanged one logs a
#: marker-less INFO line, and one page per this many seconds pages again while
#: the set holds, so a set nobody acts on cannot go quiet while the report
#: stays `ok: false`. Wall clock, not passes: an account configured at the
#: 24 hour interval would otherwise re-page once a fortnight. The sink's own
#: 300 s dedup window has always passed by the next page.
POSITION_FINDING_REPAGE_SECONDS = 3600.0
#: Minimum gap between two per-position mismatch pages for one account,
#: independent of the finding-set digest. A CHANGED set inside this window - an
#: oscillating set (the mid-pass fill race, a read that sometimes misses its
#: deadline) that would otherwise present a fresh digest every pass and page at
#: every interval - is logged at INFO with the findings attached instead and
#: its page is owed to the next window edge: the report carries the set, the
#: page is bounded, and at the 30 s minimum reconciliation interval a
#: genuinely new drift still pages within a minute.
#: One page per hour while unchanged stays the cadence for a stable set.
POSITION_MISMATCH_MIN_PAGE_SECONDS = 60.0
#: Consecutive passes a per-position read may stay in flight before the stale
#: task set is dropped and the book re-verified. A worker thread the timeout
#: could not reclaim would otherwise brick the per-position check for that
#: account permanently - a silent failure - so the phase forgets the dead read
#: after this many skips and reads again.
POSITION_READ_IN_FLIGHT_MAX_PASSES = 3
#: Minimum gap between two per-pass marker pages for one account: the skipped-pass
#: warnings (an unreadable account type, an adapter without the resolver) are
#: bounded by the cTrader adapter's own 60 s negative cache, so one page per
#: window is the honest cadence.
POSITION_SKIP_RELOG_SECONDS = 60.0

#: Shortest gap between two pages for a pass that crashed as a whole (#304). While
#: every pass crashes no drift is found, so this must page, but not on each pass.
ITERATION_FAILED_PAGE_GAP_SECONDS = 3600.0
ITERATION_FAILED_ALERT = "broker_reconciliation_iteration_failed"
#: A ``position_without_ledger_lot`` whose broker open time is younger than
#: this is not paged yet (#662): a pass can see a new position before its fill
#: is booked. A one-off follow-up re-checks the account when the grace ends.
FRESH_POSITION_GRACE_SECONDS = 60.0
#: How far in the future a broker open time may lie (broker clock ahead of
#: ours) and still count as fresh. Further out it is not believed.
FRESH_POSITION_CLOCK_SKEW_SECONDS = 5.0
#: Added to a follow-up's due time so it lands past the grace and the page
#: window rather than on their edges.
FRESH_POSITION_RECHECK_MARGIN_SECONDS = 1.0
#: How the per-position pass answered which broker position a ledger lot
#: owns. Persisted: the ``broker_position_id`` its fills recorded (#577),
#: trusted without an order-list cross-check (the #422 step-5 cost rule).
#: Resolver: the adapter's opener resolver, the #382 order-list read. Named
#: constants so a typo cannot split one logical value across findings.
RESOLVED_VIA_PERSISTED = "persisted"
RESOLVED_VIA_RESOLVER = "resolver"
#: The account type that runs the per-position pass, mirroring the values
#: ``BaseLiveAdapter.account_type`` documents (cTrader reports
#: hedged/netted/spread_betting). A named constant so an adapter reporting a
#: further variant shows up as an unknown type rather than as a string typo.
HEDGED_ACCOUNT_TYPE = "hedged"
#: Account types this build knows are NOT hedging: the per-position pass is
#: per-symbol only on those by design, so they stay silent. Anything else an
#: adapter reports is a contract drift the operator should see.
KNOWN_NON_HEDGED_ACCOUNT_TYPES = frozenset({"netted", "spread_betting"})
#: Upper bound on one broker read (positions, working orders, protective
#: stops). A hung call must surface as an unreadable pass, not stall the loop
#: forever with a stale report and no alert.
BROKER_READ_TIMEOUT_SECONDS = 60.0
#: How far back an unfilled signal may still count as an order the ledger
#: expects to be working. A resting pending entry (#527) is the exception, see
#: ``_pending_entry_may_rest``. The other order paths are short-lived - Alpaca
#: market entries fill at the open or are rejected (submitted
#: GTC only so the protective legs outlive the session; Alpaca's aged-order
#: policy cancels any GTC order after 90 days; protective orders inside
#: the lead window are re-placed, and legs or top-level stops already
#: canceled by that policy are healed like expired ones) and
#: cTrader submits
#: IMMEDIATE_OR_CANCEL - so anything
#: older than this is a cancelled/expired/rejected historical order, not a
#: working one, and must not become a permanent ``missing_working_order``.
#: Inside the window a missing expected order is confirmed against the
#: broker's own order state before it becomes a finding.
ORDER_EXPECTATION_MAX_AGE = timedelta(days=7)
#: Cap on per-order broker state lookups in one pass. Each lookup is a broker
#: round-trip; a ledger full of stale expectations must not turn one pass
#: into hundreds of calls. Orders past the cap keep their finding (fail
#: closed).
MAX_ORDER_STATE_LOOKUPS = 10
#: One deadline for the whole per-order state-lookup phase. Each lookup still
#: has its own broker timeout, but ten slow-but-answering brokers must not
#: serialize into a pass that takes minutes to fail closed.
ORDER_STATE_LOOKUP_PHASE_TIMEOUT_SECONDS = 60.0
#: Cap on opener-resolver lookups in one per-position pass (#422 step 5).
#: Every lookup may read a position's order list at the broker, and a legacy
#: book - lots whose entry fills predate ``live_executions.broker_position_id``
#: (#577), the documented fallback population - would otherwise turn one
#: ``reconcile_account`` into an unbounded number of reads and stall every
#: other account's pass, streak and report behind it. The same bound the
#: per-order state-lookup phase already carries. Lots the budget cannot reach
#: fail closed as ``position_attribution_unreadable`` rather than passing
#: silently. Persisted ids cost no lookup, so a #577-onward book is never
#: capped at all.
MAX_POSITION_RESOLVER_LOOKUPS = 10
#: One deadline for the whole resolver phase. Its own literal, not an alias of
#: the per-order phase bound: a future edit tuned for slower brokers there
#: must not silently rebind this one, because accounts reconcile sequentially
#: and other accounts' pass, streak and report would stall behind the larger
#: window.
POSITION_RESOLVER_PHASE_TIMEOUT_SECONDS = 60.0


def _track_read_task(
    awaitable: Awaitable[Any], pending: set[asyncio.Task[Any]] | None
) -> asyncio.Task[Any]:
    """Start a broker read as a tracked task.

    The reads run in ``asyncio.to_thread``: ``wait_for`` cancels the coroutine
    on timeout but cannot reclaim the worker thread, which keeps running
    (possibly forever on a hung socket). Shielding keeps the task - and so the
    pending set - alive until the worker actually finishes; the account's next
    pass then refuses to stack more reads on a starved executor pool.
    """
    task = asyncio.ensure_future(awaitable)
    if pending is not None:
        pending.add(task)

        def _done(done: asyncio.Task[Any]) -> None:
            pending.discard(done)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                # Fires for EVERY failed tracked read - one whose waiter timed
                # out, one a prefetched read whose waiter saw the failure
                # immediately, and one nobody waited for - so the message names
                # the tracked read, not a timeout that may never have happened.
                logger.warning(
                    "Tracked broker/ledger read failed",
                    extra={"data": {"error": str(exc)}},
                )

        task.add_done_callback(_done)
    return task


async def _shielded_read(
    awaitable: Awaitable[Any],
    timeout: float,
    pending: set[asyncio.Task[Any]] | None,
) -> Any:
    """``wait_for`` that leaves the read task running (tracked) on timeout."""
    task = _track_read_task(awaitable, pending)
    return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)


def default_reconciliation_report_path() -> Path:
    """Where the daemon writes the latest read-only reconciliation report."""
    return shared_constants.DATA_DIR / "live" / RECONCILIATION_REPORT_FILENAME


@dataclass(frozen=True, slots=True)
class BrokerReconciliationConfig:
    """Effective per-account reconciliation settings (#303).

    ``qty_tolerance`` of ``None`` means "ask the adapter for the instrument's
    precision" (with the strict default when it cannot say).
    ``qty_tolerance_includes_adapter_default`` records that at least one
    enabled deployment left the tolerance unset, so the adapter/default value
    participates even when another deployment configured a looser explicit
    tolerance. ``interval_seconds`` is the sleep between passes; the loop uses
    the smallest configured interval across accounts so no account waits
    longer than it asked.
    """

    interval_seconds: int = DEFAULT_RECONCILIATION_INTERVAL_SECONDS
    qty_tolerance: float | None = None
    qty_tolerance_includes_adapter_default: bool = False
    consecutive_mismatches: int = DEFAULT_CONSECUTIVE_MISMATCHES
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class ReconciliationFinding:
    """One structured difference between the ledger and the broker."""

    kind: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "detail": dict(self.detail)}


@dataclass(frozen=True, slots=True)
class AccountReconciliationReport:
    """Read-only result for one account's latest pass."""

    account_id: str
    generated_at: datetime
    ok: bool
    unreadable: bool
    findings: tuple[ReconciliationFinding, ...] = ()
    consecutive_mismatches: int = 0
    required_mismatches: int = DEFAULT_CONSECUTIVE_MISMATCHES
    entries_halted_deployment_ids: tuple[str, ...] = ()
    resume_failed_deployment_ids: tuple[str, ...] = ()
    #: Whether the last pass actually VERIFIED this account's book per position
    #: (``True`` also for accounts the per-position pass does not cover:
    #: netted, unproven and Alpaca have nothing to verify). A proven-hedged
    #: account whose per-position pass was skipped - an unreadable account type,
    #: an adapter without the resolver, a read still in flight - is ``False``,
    #: so a skipped pass cannot read identical to a verified-clean one. So is
    #: one whose pass ran but could not attribute a single open lot (#631).
    position_check_verified: bool = True
    #: Per-deployment, per-position findings on proven-hedged accounts (#422
    #: step 5). Report-only by design: they alert and mark the pass not-ok
    #: but never feed ``consecutive_mismatches`` or the entry halt - the
    #: net-per-symbol floor keeps that blast radius.
    position_findings: tuple[ReconciliationFinding, ...] = ()

    @property
    def mismatches(self) -> bool:
        """Whether this pass found ANY drift - served as the report's
        ``mismatches`` flag.

        Deliberately wider than the streak input (``net_drift`` in
        ``reconcile_account``): this flag means "this pass found drift", the
        streak means "the net-per-symbol floor found drift" and is what halts
        entries. Only per-symbol findings move ``consecutive_mismatches`` and
        engage the entry halt; ``position_findings`` (per-position drift on a
        proven-hedged account, #422 step 5) alert and mark the report and stop
        there. A reader must not treat ``mismatches: true`` as "entries are
        being halted" - ``consecutive_mismatches`` and
        ``entries_halted_deployment_ids`` are the halt-bearing fields.
        """
        return (
            self.unreadable
            or bool(self.findings)
            or bool(self.position_findings)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "generated_at": self.generated_at.isoformat(),
            "ok": self.ok,
            "unreadable": self.unreadable,
            "mismatches": self.mismatches,
            "consecutive_mismatches": self.consecutive_mismatches,
            "required_mismatches": self.required_mismatches,
            "entries_halted_deployment_ids": list(self.entries_halted_deployment_ids),
            "resume_failed_deployment_ids": list(self.resume_failed_deployment_ids),
            "position_check_verified": self.position_check_verified,
            "findings": [finding.to_dict() for finding in self.findings],
            "position_findings": [
                finding.to_dict() for finding in self.position_findings
            ],
        }


@dataclass(frozen=True, slots=True)
class BrokerStateSnapshot:
    """One account's broker view, or the reason it could not be read."""

    positions: tuple[dict[str, Any], ...] = ()
    orders: tuple[BrokerOrderView, ...] = ()
    protective_stops: tuple[ProtectiveStop, ...] = ()
    protective_stops_supported: bool = False
    error: str | None = None

    @property
    def readable(self) -> bool:
        return self.error is None


HaltEntries = Callable[[str, Mapping[str, Any]], Awaitable[None]]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_SETTING_TRUE = {"1", "true", "yes", "on"}
_SETTING_FALSE = {"0", "false", "no", "off"}


def _setting_bool(settings: Mapping[str, Any], key: str, *, default: bool) -> bool:
    raw = settings.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in _SETTING_TRUE:
        return True
    if text in _SETTING_FALSE:
        return False
    # Fail closed: an unrecognised value (a typo like "flase") must not
    # silently *disable* reconciliation - fall back to the safe default.
    logger.warning(
        "Ignoring unrecognised broker reconciliation boolean setting",
        extra={"data": {"key": key, "value": raw, "using": default}},
    )
    return default


def _setting_int(
    settings: Mapping[str, Any], key: str, *, default: int, minimum: int, maximum: int
) -> int:
    raw = settings.get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    if not minimum <= value <= maximum:
        value = default
    if value != raw:
        logger.warning(
            "Ignoring unusable broker reconciliation setting",
            extra={"data": {"key": key, "value": raw, "using": value}},
        )
    return value


def reconciliation_config_for_deployment(
    deployment: LiveDeploymentConfig,
) -> BrokerReconciliationConfig:
    """Read one deployment's reconciliation settings, failing closed on bad values."""
    settings = dict(deployment.settings or {})
    interval = _setting_int(
        settings,
        "broker_reconciliation_interval_seconds",
        default=DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
        minimum=MIN_RECONCILIATION_INTERVAL_SECONDS,
        maximum=MAX_RECONCILIATION_INTERVAL_SECONDS,
    )
    raw_tolerance = settings.get("broker_reconciliation_qty_tolerance")
    tolerance: float | None = None
    if raw_tolerance is not None:
        tolerance = usable_qty_tolerance(raw_tolerance)
        if tolerance == DEFAULT_QTY_TOLERANCE and raw_tolerance != DEFAULT_QTY_TOLERANCE:
            # usable_qty_tolerance already failed closed to the strict default;
            # surface that the configured value was not honoured.
            logger.warning(
                "Ignoring unusable broker reconciliation qty tolerance",
                extra={"data": {"deployment_id": str(deployment.id), "value": raw_tolerance}},
            )
    consecutive = _setting_int(
        settings,
        "broker_reconciliation_consecutive_mismatches",
        default=DEFAULT_CONSECUTIVE_MISMATCHES,
        minimum=1,
        maximum=MAX_CONSECUTIVE_MISMATCHES,
    )
    return BrokerReconciliationConfig(
        interval_seconds=interval,
        qty_tolerance=tolerance,
        qty_tolerance_includes_adapter_default=tolerance is None,
        consecutive_mismatches=consecutive,
        enabled=_setting_bool(settings, "broker_reconciliation_enabled", default=True),
    )


def validate_broker_reconciliation_settings(settings: Mapping[str, Any] | None) -> None:
    """Refuse unusable reconciliation settings at deployment creation (#303).

    Runtime parsing fails closed on bad values, but a typo stored in the
    database is still a configuration error the operator should see when they
    write it, not months later in a log line. Mirrors what
    :func:`reconciliation_config_for_deployment` accepts.
    """
    from live_runner.exit_signals import MAX_QTY_TOLERANCE

    values = settings or {}
    for key, _default, minimum, maximum in (
        (
            "broker_reconciliation_interval_seconds",
            DEFAULT_RECONCILIATION_INTERVAL_SECONDS,
            MIN_RECONCILIATION_INTERVAL_SECONDS,
            MAX_RECONCILIATION_INTERVAL_SECONDS,
        ),
        (
            "broker_reconciliation_consecutive_mismatches",
            DEFAULT_CONSECUTIVE_MISMATCHES,
            1,
            MAX_CONSECUTIVE_MISMATCHES,
        ),
    ):
        raw = values.get(key)
        if raw is None:
            continue
        try:
            parsed = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"{key} must be an integer within [{minimum}, {maximum}], got {raw!r}"
            ) from exc
        if isinstance(raw, bool) or not minimum <= parsed <= maximum:
            raise ValueError(
                f"{key} must be an integer within [{minimum}, {maximum}], got {raw!r}"
            )
    raw_enabled = values.get("broker_reconciliation_enabled")
    if raw_enabled is not None and not isinstance(raw_enabled, bool):
        if str(raw_enabled).strip().lower() not in _SETTING_TRUE | _SETTING_FALSE:
            raise ValueError(
                "broker_reconciliation_enabled must be a boolean or one of "
                f"{sorted(_SETTING_TRUE | _SETTING_FALSE)}, got {raw_enabled!r}"
            )
    raw_tolerance = values.get("broker_reconciliation_qty_tolerance")
    if raw_tolerance is not None:
        if (
            isinstance(raw_tolerance, bool)
            or not isinstance(raw_tolerance, (int, float))
            or not math.isfinite(float(raw_tolerance))
            or not 0.0 <= float(raw_tolerance) <= MAX_QTY_TOLERANCE
        ):
            raise ValueError(
                "broker_reconciliation_qty_tolerance must be a finite number "
                f"within [0, {MAX_QTY_TOLERANCE}], got {raw_tolerance!r}"
            )


def effective_reconciliation_config(
    deployments: Iterable[LiveDeploymentConfig], account_id: str
) -> BrokerReconciliationConfig | None:
    """The strictest account-level config across its deployments, or None when disabled.

    Broker state is account-level, so one deployment's looser setting must not
    widen another's. The account reconciles unless *every* deployment on it
    opted out; a single opted-in deployment keeps the account under watch.
    """
    configs = [
        reconciliation_config_for_deployment(deployment)
        for deployment in deployments
        if str(deployment.account_id) == str(account_id)
    ]
    if not configs or all(not config.enabled for config in configs):
        return None
    enabled_configs = [config for config in configs if config.enabled]
    tolerances = [
        config.qty_tolerance
        for config in enabled_configs
        if config.qty_tolerance is not None
    ]
    return BrokerReconciliationConfig(
        interval_seconds=min(config.interval_seconds for config in enabled_configs),
        qty_tolerance=min(tolerances) if tolerances else None,
        qty_tolerance_includes_adapter_default=any(
            config.qty_tolerance is None for config in enabled_configs
        ),
        consecutive_mismatches=min(config.consecutive_mismatches for config in enabled_configs),
        enabled=True,
    )


def _positive_qty_metadata_value(raw: Any) -> float | None:
    # ``is_bool_value`` not ``isinstance(bool)``: ``float(np.True_)`` is
    # ``1.0``, which would read a malformed persisted qty as a real 1.0
    # expectation during reconciliation (code-review on #601).
    if raw is None or is_bool_value(raw):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _requested_qty(metadata: Mapping[str, Any]) -> float | None:
    """The qty the broker was asked for, from persisted signal metadata.

    Adapters persist the normalized submitted qty under both ``qty`` and
    ``explicit_qty`` (they are kept equal at write time - cTrader's
    volume-grid floor, Alpaca's whole-share bracket floor). ``explicit_qty``
    wins the lookup order for legacy rows that carry only one key; a row
    whose two keys disagree is adapter corruption, so it is logged and the
    expectation is kept (``None``) rather than reconciled around a guessed
    base - a missing working order is loud, a silently wrong remainder is
    not. The keys are written as the same float, so the agreement check is
    exact equality on purpose (pinned by
    ``test_disagreeing_qty_keys_keep_the_expectation``): it must never be
    relaxed to a tolerance.
    """
    explicit = _positive_qty_metadata_value(metadata.get("explicit_qty"))
    qty = _positive_qty_metadata_value(metadata.get("qty"))
    if explicit is not None and qty is not None and explicit != qty:
        logger.warning(
            "broker reconciliation: signal metadata qty keys disagree "
            "(explicit_qty=%r, qty=%r); keeping the working-order expectation",
            explicit,
            qty,
        )
        return None
    for key in ("explicit_qty", "qty", "requested_qty"):
        value = _positive_qty_metadata_value(metadata.get(key))
        if value is not None:
            return value
    return None


def _position_qty_tolerance(
    adapter: BaseLiveAdapter,
    symbol: str,
    configured: float | None,
    *,
    include_adapter_default: bool = False,
) -> float:
    read = read_adapter_qty_tolerance(adapter, symbol)
    precision: float | None = None
    if read.status == "reported":
        precision = usable_qty_tolerance(read.raw)
    elif read.status == "error":
        logger.warning(
            "Adapter could not report quantity precision; using strict default",
            extra={"data": {"symbol": symbol, "error": str(read.error)}},
        )
    if configured is not None:
        configured_tolerance = usable_qty_tolerance(configured)
        # An explicit tolerance may tighten the check but must never loosen it
        # past the precision the adapter can actually represent. When another
        # deployment on the account left the tolerance unset, the strict
        # default is the floor for the cases where the adapter cannot say.
        if precision is not None:
            return min(configured_tolerance, precision)
        if include_adapter_default:
            return min(configured_tolerance, usable_qty_tolerance(DEFAULT_QTY_TOLERANCE))
        return configured_tolerance
    if precision is not None:
        return precision
    return usable_qty_tolerance(DEFAULT_QTY_TOLERANCE)


def _position_qty_tolerance_for(
    adapter: BaseLiveAdapter, symbol: str, config: BrokerReconciliationConfig
) -> float:
    """``_position_qty_tolerance`` bound to one account's effective config.

    The per-symbol check and the per-position pass must drift on the same
    number, so both read it through this one binding instead of each closing
    over the config themselves.
    """
    return _position_qty_tolerance(
        adapter,
        symbol,
        config.qty_tolerance,
        include_adapter_default=config.qty_tolerance_includes_adapter_default,
    )


def _lot_side_sign(lot_qty: float | None, action: str) -> float | None:
    """The signed ledger quantity one lot must match at the broker.

    ``None`` when the side cannot be derived - an unparseable quantity, or an
    action outside ``buy``/``sell`` - which is the fail-closed answer: the
    comparison cannot be made, so the lot is reported, never silently matched.
    """
    if lot_qty is None:
        return None
    if action == "buy":
        return lot_qty
    if action == "sell":
        return -lot_qty
    return None


def _resolver_budget_cause(*, seconds_left: float, reads_pending: bool) -> str:
    """WHICH resolver bound tripped, for a budget-exhausted finding's detail.

    The three bounds have different lifetimes and an operator must be able to
    tell them apart, so the precedence is fixed here rather than inside the
    caller's ``budget_cause=`` expression: a read of THIS pass's own phase
    still running first (a wedged read keeps tripping the budget until it
    lands, so it is the bound with a lifetime an operator can act on), then the
    phase deadline, and the lookup cap last. Called only once the caller has
    established that at least one bound did, so the lookup cap is the
    fallback.
    """
    if reads_pending:
        return "read_in_flight"
    if seconds_left <= 0:
        return "phase_deadline"
    return "lookup_cap"


#: Detail keys left out of the finding-set signature - the values that move
#: between two structurally identical passes:
#: * ``error`` carries exception text, which can vary even for the same failure
#:   (an elapsed time, a timestamp, a correlation id);
#: * ``broker_qty`` / ``ledger_qty`` / ``lot_qty`` are quantities that drift by
#:   a dust amount on a partial fill, and ``qty_tolerance`` is configuration -
#:   hashing those would make an unchanged finding set read as CHANGED on every
#:   pass (immediate re-page, and a fresh digest that bypasses the sink's dedup
#:   window entirely);
#: * ``budget_cause`` names WHICH resolver bound tripped, and which one trips
#:   first is a per-pass accident: with the same lots unresolved, one pass runs
#:   out of lookups, the next hits the phase deadline, and a third waits on a
#:   read that has not landed.
#: The signature is the set's IDENTITY: kind plus ids, symbol and reason. Any
#: future detail key whose value can vary between two identical passes belongs
#: here.
_FINDING_SIGNATURE_EXCLUDED_DETAIL_KEYS = frozenset(
    {
        "error",
        "broker_qty",
        "ledger_qty",
        "lot_qty",
        "qty_tolerance",
        "budget_cause",
        # Decides only whether the page waits, never which set this is.
        "open_ms",
    }
)


def _finding_signature(findings: list[ReconciliationFinding]) -> str:
    """A stable digest of one pass's finding set - identity fields only.

    Drive the change detection and the alert digest from this, never from the
    raw finding dicts: a per-pass-varying value would flip the signature every
    pass, page the alert at every interval and defeat the bounded cadence.
    """
    return json.dumps(
        [
            {
                "kind": finding.kind,
                "detail": {
                    key: value
                    for key, value in finding.detail.items()
                    if key not in _FINDING_SIGNATURE_EXCLUDED_DETAIL_KEYS
                },
            }
            for finding in findings
        ],
        sort_keys=True,
        default=str,
    )


#: Position-finding classes that never count as drift for the streak: the
#: ambiguity and unreadable classes and the degraded-mode reasons. They are
#: named explicitly, because ``reason`` is also DESCRIPTIVE on a genuinely
#: drifted finding - ``position_lot_missing`` names a persisted id that points
#: at another symbol's position, which is real attribution drift, not a degraded
#: mode, and "has a reason" is not the filter.
_NOT_DRIFT_KINDS = frozenset(
    {"position_attribution_ambiguous", "position_attribution_unreadable"}
)
_NOT_DRIFT_REASONS = frozenset(
    {
        "resolver_budget_exhausted",
        "resolver_no_match",
        "resolver_unreadable",
        "unverified_attribution",
        "read_in_flight",
        "position_row_unreadable",
    }
)


def _confirmed_position_drift(
    findings: list[ReconciliationFinding],
    position_findings: list[ReconciliationFinding],
) -> bool:
    """The FILTERED entry point the advertised policy change must use.

    ``_net_drift`` is the streak's only input and per-position findings are
    report-only; when the maintainer decides that sustained per-position drift
    should halt entries too, it is this predicate the streak reads - and the
    ambiguity, budget and unreadable classes are dropped here on purpose: a
    healthy legacy book past the resolver cap, or a wedged read, is a degraded
    mode, not drift, and must never refuse entries while the net floor is clean.
    An inline ``or`` at the call site would skip exactly that filter.

    The remaining classes are the drift classes, and they include the mid-pass
    fill race this module's docstring calls "a lead to verify, never an
    action": a lot whose resolver read answered from a slightly newer book can
    read as missing. Whoever folds this into the streak must first mark those
    findings (a ``reason``) or require the identical set for
    ``consecutive_mismatches`` passes, so a book that is merely filling cannot
    refuse entries.
    """
    drift_classes = [
        finding
        for finding in position_findings
        if finding.kind not in _NOT_DRIFT_KINDS
        and finding.detail.get("reason") not in _NOT_DRIFT_REASONS
    ]
    return bool(findings) or bool(drift_classes)


def _net_drift(findings: list[ReconciliationFinding]) -> bool:
    """Whether this pass found NET-per-symbol drift - the streak's only input.

    Per-position findings (#422 step 5) are report-only and deliberately absent
    here; folding them in is the PR's advertised one-line policy change and a
    deliberate, reviewable edit of THIS function - as a FILTERED helper
    (``_confirmed_position_drift``, dropping the ambiguity, budget and unreadable
    classes) with its own test, never an inline ``or`` that would halt a healthy
    legacy book past the resolver cap, and never an edit of only one of the two
    call sites that read this value.
    """
    return bool(findings)


def _position_age_seconds(open_ms: Any, now: datetime) -> float | None:
    """Seconds since the broker opened the position; ``None`` when unusable."""
    if open_ms is None or is_bool_value(open_ms):
        return None
    try:
        opened = float(open_ms) / 1000.0
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(opened) or opened <= 0:
        return None
    return now.timestamp() - opened


def _unclaimed_position_id(finding: ReconciliationFinding) -> int | None:
    """The broker position a ``position_without_ledger_lot`` finding names."""
    if finding.kind != "position_without_ledger_lot":
        return None
    return finding.detail.get("broker_position_id")


def _parse_positions(rows: Iterable[Mapping[str, Any]]) -> tuple[dict[str, float], str | None]:
    """Net signed qty per symbol, or an unreadable reason."""
    net: dict[str, float] = {}
    for row in rows:
        if row.get("qty_unparseable"):
            return {}, f"position {row.get('symbol')!r} has an unparseable qty"
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol:
            return {}, "position row has no symbol"
        raw_qty = row.get("qty")
        if raw_qty is None or is_bool_value(raw_qty):
            return {}, f"position {symbol} has no readable qty"
        try:
            qty = float(raw_qty)
        except (TypeError, ValueError):
            return {}, f"position {symbol} has an unparseable qty"
        if not math.isfinite(qty):
            return {}, f"position {symbol} has a non-finite qty"
        net[symbol] = net.get(symbol, 0.0) + qty
    return {symbol: qty for symbol, qty in net.items() if abs(qty) > 0}, None


async def _broker_state(
    adapter: BaseLiveAdapter, *, pending: set[asyncio.Task[Any]] | None = None
) -> BrokerStateSnapshot:
    """Read positions, working orders and protective stops; any failure is unreadable."""
    try:
        positions = tuple(
            await _shielded_read(
                adapter.get_positions(),
                BROKER_READ_TIMEOUT_SECONDS,
                pending,
            )
        )
    except NotImplementedError:
        return BrokerStateSnapshot(
            error="positions unreadable: adapter cannot report positions"
        )
    except TimeoutError:
        return BrokerStateSnapshot(
            error=f"positions unreadable: timed out after {BROKER_READ_TIMEOUT_SECONDS}s"
        )
    except Exception as exc:  # except-kind: money-decision
        return BrokerStateSnapshot(error=f"positions unreadable: {exc}")
    try:
        orders = tuple(
            await _shielded_read(
                adapter.list_reconciliation_orders(),
                BROKER_READ_TIMEOUT_SECONDS,
                pending,
            )
        )
    except NotImplementedError as exc:
        return BrokerStateSnapshot(error=f"working orders unreadable: {exc}")
    except TimeoutError:
        return BrokerStateSnapshot(
            error=(
                f"working orders unreadable: timed out after "
                f"{BROKER_READ_TIMEOUT_SECONDS}s"
            )
        )
    except Exception as exc:  # except-kind: money-decision
        return BrokerStateSnapshot(error=f"working orders unreadable: {exc}")

    stops: tuple[ProtectiveStop, ...] = ()
    stops_supported = False
    # Only adapters that declare stop-amendment capability feed the
    # reconciler's protective-stop view: cTrader declares no
    # ``supports_stop_amendment``, so every cTrader account reconciles exactly
    # as before (#168 review: no silent capability leak).
    if adapter.supports_stop_amendment is True:
        try:
            stops = tuple(
                await _shielded_read(
                    adapter.list_protective_stops(),
                    BROKER_READ_TIMEOUT_SECONDS,
                    pending,
                )
            )
            stops_supported = True
        except NotImplementedError:
            stops_supported = False
        except TimeoutError:
            return BrokerStateSnapshot(
                positions=positions,
                orders=orders,
                error=(
                    f"protective stops unreadable: timed out after "
                    f"{BROKER_READ_TIMEOUT_SECONDS}s"
                ),
            )
        except Exception as exc:  # except-kind: money-decision
            return BrokerStateSnapshot(
                positions=positions,
                orders=orders,
                error=f"protective stops unreadable: {exc}",
            )
    return BrokerStateSnapshot(
        positions=positions,
        orders=orders,
        protective_stops=stops,
        protective_stops_supported=stops_supported,
    )


def _instrument_qty_step(adapter: BaseLiveAdapter, symbol: str) -> float | None:
    """The broker's smallest workable quantity increment for ``symbol``.

    Both adapters expose it as ``exit_qty_step`` - the step is a property of
    the instrument, not of the order side (the same convention
    ``pre_submit_caps`` uses). A remainder below it can never rest as a
    working order. ``None`` when the adapter cannot say: the expectation then
    stays, because an unknown grid must never hide a real remainder.
    """
    if not adapter_implements(adapter, BaseLiveAdapter.exit_qty_step):
        return None
    try:
        step = float(adapter.exit_qty_step(symbol))
    except Exception as exc:  # except-kind: money-decision - keeps the expectation (fail closed)
        # One misbehaving adapter/symbol must not abort the whole account
        # pass: an unusable step keeps the expectation (fail closed).
        # (asyncio.CancelledError is BaseException and still propagates.)
        logger.warning(
            "broker reconciliation: unusable qty step for %s on %s: %r",
            symbol,
            type(adapter).__name__,
            exc,
        )
        return None
    return step if math.isfinite(step) and step > 0 else None


def _row_timestamp(row: Mapping[str, Any]) -> datetime | None:
    """The row's signal time in UTC, ``None`` when it carries none."""
    timestamp = row.get("timestamp")
    if not isinstance(timestamp, datetime):
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp


def _newest_pending_entries(
    rows: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str], datetime]:
    """Newest submitted pending entry per ``(deployment, symbol)`` (#579)."""
    newest: dict[tuple[str, str], datetime] = {}
    for row in rows:
        timestamp = _row_timestamp(row)
        if (
            timestamp is None
            or not str(row.get("broker_order_id") or "").strip()
            or not is_pending_entry_signal(row.get("metadata"))
        ):
            continue
        key = _pending_entry_key(row)
        newest[key] = max(timestamp, newest.get(key, timestamp))
    return newest


def _pending_entry_key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (
        str(row.get("deployment_id") or "").strip(),
        str(row.get("symbol") or "").strip().upper(),
    )


def _pending_entry_may_rest(
    row: Mapping[str, Any],
    timestamp: datetime,
    *,
    newest: Mapping[tuple[str, str], datetime],
    now: datetime,
) -> bool:
    """Whether a row past ``ORDER_EXPECTATION_MAX_AGE`` may still rest (#579).

    True for a pending entry until its persisted expiry, and without limit when
    it has none or the expiry is unreadable (fail closed). Only the newest one
    per deployment and symbol qualifies: the runner submits a new pending entry
    only after the older ones are proven retired, so an older row is dead and
    would otherwise use up ``MAX_ORDER_STATE_LOOKUPS`` on every pass.
    """
    metadata = row.get("metadata") or {}
    if not is_pending_entry_signal(metadata):
        return False
    if timestamp < newest.get(_pending_entry_key(row), timestamp):
        return False
    try:
        spec = pending_entry_spec(metadata)
    except ValueError:
        return True
    return spec is None or spec.expiry_time is None or now < spec.expiry_time


def _order_expectations(
    rows: Iterable[Mapping[str, Any]],
    tolerance_for: Callable[[str], float],
    *,
    step_for: Callable[[str], float | None],
    expected_deployment_ids: set[str],
    now: datetime,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Signals the ledger still expects to be working, and tracked broker ids.

    Every persisted id stays *tracked* (a working broker order the ledger knows
    is never "untracked"), but only rows that can still be working count as
    *expected*: the deployment must be one reconciliation is watching
    (ACTIVE/PAUSED - a STOPPED or deleted deployment's leftovers were already
    enforced away) and the signal must be younger than
    ``ORDER_EXPECTATION_MAX_AGE``, or a pending entry that may still rest
    (``_pending_entry_may_rest``) and was not yet seen to have ended. The other
    order paths expire fast (Alpaca market entries, cTrader IOC), so an older
    unfilled row is a cancelled, expired or rejected historical order -
    expecting it forever would pause a healthy account on every pass. Inside
    the window the broker's own order state decides: a terminal order is not a
    mismatch.
    """
    expected: list[dict[str, Any]] = []
    tracked_ids: set[str] = set()
    cutoff = now - ORDER_EXPECTATION_MAX_AGE
    rows = list(rows)
    newest_pending = _newest_pending_entries(rows)
    for row in rows:
        signal_id = str(row.get("signal_id") or "").strip()
        broker_order_id = str(row.get("broker_order_id") or "").strip()
        if signal_id:
            tracked_ids.add(signal_id)
        if broker_order_id:
            tracked_ids.add(broker_order_id)
        deployment_id = str(row.get("deployment_id") or "").strip()
        if deployment_id not in expected_deployment_ids:
            continue
        is_pending_entry = is_pending_entry_signal(row.get("metadata"))
        if is_pending_entry and (row.get("metadata") or {}).get(
            PENDING_ENTRY_ENDED_AT_KEY
        ):
            continue
        timestamp = _row_timestamp(row)
        if (
            timestamp is not None
            and timestamp < cutoff
            and not _pending_entry_may_rest(
                row, timestamp, newest=newest_pending, now=now
            )
        ):
            continue
        if not broker_order_id:
            continue
        requested = _requested_qty(row.get("metadata") or {})
        filled = float(row.get("filled_qty") or 0.0)
        symbol = str(row.get("symbol") or "").strip().upper()
        tolerance = tolerance_for(symbol) if symbol else DEFAULT_QTY_TOLERANCE
        remaining = None if requested is None else requested - filled
        if remaining is not None and remaining <= tolerance:
            continue
        if remaining is not None and remaining > 0.0 and math.isfinite(remaining):
            try:
                step = step_for(symbol) if symbol else None
            except Exception as exc:  # except-kind: money-decision
                # The step lookup must never abort the account pass, whoever
                # supplies ``step_for``: an unusable step keeps the expectation.
                # (asyncio.CancelledError is BaseException and still propagates.)
                logger.warning(
                    "broker reconciliation: step lookup failed for %s: %r",
                    symbol,
                    exc,
                )
                step = None
            if (
                step is not None
                and math.isfinite(step)
                and step > 0
                and floor_qty_to_step(remaining, step) <= 0.0
            ):
                # A remainder below one broker volume step can never be a
                # working order: the broker cannot represent it. Rows
                # persisted before the adapters stamped the normalized
                # submitted qty still carry the unrounded risk-sized qty, so
                # their sub-step dust (e.g. a cTrader entry sized 1174.9875
                # and filled 1174) must not expect an order forever. A
                # remainder of one step or more still expects one.
                continue
        expected.append(
            {
                "signal_id": signal_id,
                "deployment_id": str(row.get("deployment_id") or ""),
                "symbol": symbol,
                "action": str(row.get("action") or "").lower(),
                "broker_order_id": broker_order_id,
                "requested_qty": requested,
                "filled_qty": filled,
                "remaining_qty": remaining,
                "pending_entry": is_pending_entry,
            }
        )
    return expected, sorted(tracked_ids)


def open_pending_entries(
    rows: Iterable[Mapping[str, Any]], deployment_id: str, *, now: datetime
) -> list[dict[str, Any]]:
    """The deployment's pending entries reconciliation still expects to rest.

    A caller that moves the deployment has no adapter, so any unfilled remainder
    above ``DEFAULT_QTY_TOLERANCE`` counts as resting.
    """
    expected, _tracked = _order_expectations(
        rows,
        lambda _symbol: DEFAULT_QTY_TOLERANCE,
        step_for=lambda _symbol: None,
        expected_deployment_ids={deployment_id},
        now=now,
    )
    return [entry for entry in expected if entry["pending_entry"]]


def _finding(kind: str, **detail: Any) -> ReconciliationFinding:
    return ReconciliationFinding(kind=kind, detail=detail)


def compare_account_state(
    *,
    account_id: str,
    snapshot: BrokerStateSnapshot,
    deployments: Iterable[LiveDeploymentConfig],
    config: BrokerReconciliationConfig,
    adapter: BaseLiveAdapter,
) -> tuple[list[ReconciliationFinding], dict[str, Any]]:
    """Diff one account's ledger against its broker snapshot."""
    if not snapshot.readable:
        return [
            _finding("broker_state_unreadable", account_id=account_id, error=snapshot.error)
        ], {}

    broker_positions, position_error = _parse_positions(snapshot.positions)
    if position_error is not None:
        return [
            _finding("broker_state_unreadable", account_id=account_id, error=position_error)
        ], {}

    findings: list[ReconciliationFinding] = []
    summary: dict[str, Any] = {"broker_positions": broker_positions}

    filled_symbols = set(list_live_account_filled_symbols(account_id))
    order_rows = list_live_account_order_expectations(account_id)
    symbols = set(broker_positions) | filled_symbols | {
        str(row.get("symbol") or "").strip().upper()
        for row in order_rows
        if str(row.get("symbol") or "").strip()
    }

    def tolerance_for(symbol: str) -> float:
        return _position_qty_tolerance_for(adapter, symbol, config)

    def step_for(symbol: str) -> float | None:
        return _instrument_qty_step(adapter, symbol)

    expected_orders, tracked_ids = _order_expectations(
        order_rows,
        tolerance_for,
        step_for=step_for,
        expected_deployment_ids={str(deployment.id) for deployment in deployments},
        now=_utcnow(),
    )
    summary["expected_working_orders"] = expected_orders

    for symbol in sorted(symbols):
        broker_qty = broker_positions.get(symbol, 0.0)
        ledgers = get_account_net_filled_qty_by_deployment(account_id, symbol)
        ledger_total = math.fsum(float(qty) for qty in ledgers.values())
        tolerance = tolerance_for(symbol)
        if abs(broker_qty - ledger_total) > tolerance:
            findings.append(
                _finding(
                    "position_qty_mismatch",
                    account_id=account_id,
                    symbol=symbol,
                    broker_qty=broker_qty,
                    ledger_qty_total=ledger_total,
                    ledger_qty_by_deployment=ledgers,
                    qty_tolerance=tolerance,
                )
            )

    broker_order_ids: set[str] = set()
    broker_non_protection_ids: set[str] = set()
    for order in snapshot.orders:
        ids = {str(order.order_id or "").strip(), str(order.client_order_id or "").strip()}
        ids.discard("")
        broker_order_ids.update(ids)
        if not order.protection:
            broker_non_protection_ids.update(ids)
    tracked_set = set(tracked_ids)
    # ``protection`` only suppresses the *untracked* finding: an order the
    # ledger expects may legitimately be flagged protection (a reduce-side
    # exit can look like one to the adapter), so expectations match against
    # every broker id, protection marks included.

    for order in snapshot.orders:
        if order.protection:
            continue
        ids = {str(order.order_id or "").strip(), str(order.client_order_id or "").strip()}
        ids.discard("")
        if not ids or not (ids & tracked_set):
            findings.append(
                _finding(
                    "untracked_working_order",
                    account_id=account_id,
                    order_id=order.order_id,
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    qty=order.qty,
                    order_type=order.order_type,
                )
            )

    for expected in expected_orders:
        ids = {expected["broker_order_id"], expected["signal_id"]}
        ids.discard("")
        if not (ids & broker_order_ids):
            findings.append(
                _finding(
                    "missing_working_order",
                    account_id=account_id,
                    signal_id=expected["signal_id"],
                    deployment_id=expected["deployment_id"],
                    symbol=expected["symbol"],
                    broker_order_id=expected["broker_order_id"],
                    requested_qty=expected["requested_qty"],
                    filled_qty=expected["filled_qty"],
                )
            )

    if snapshot.protective_stops_supported:
        position_symbols = {
            symbol for symbol, qty in broker_positions.items() if abs(qty) > 0
        }
        stop_symbols = {
            str(stop.symbol or "").strip().upper()
            for stop in snapshot.protective_stops
            if str(stop.symbol or "").strip()
        }
        findings.extend(
            _finding(
                "position_without_protective_stop",
                account_id=account_id,
                symbol=symbol,
                broker_qty=broker_positions[symbol],
            )
            for symbol in sorted(position_symbols - stop_symbols)
        )
        findings.extend(
            _finding(
                "orphaned_protective_stop",
                account_id=account_id,
                symbol=symbol,
            )
            for symbol in sorted(stop_symbols - position_symbols)
        )

    return findings, summary


async def _default_halt_entries(deployment_id: str, detail: Mapping[str, Any]) -> None:
    await asyncio.to_thread(set_live_deployment_entries_halt, deployment_id, detail)


async def _audit_entries_halt(
    action: str, deployment_id: str, account_id: str, **detail: Any
) -> None:
    await asyncio.to_thread(
        record_live_control_audit,
        action=action,
        target_type="live_deployment",
        target_id=deployment_id,
        actor=ENTRIES_HALT_ACTOR,
        detail={"account_id": account_id, **detail},
    )


@dataclass(frozen=True, slots=True)
class _LotClaimPass:
    """What ``_resolve_lot_claims`` hands back to ``_position_findings``.

    A return value rather than a context the helper mutates: the caller owns
    the finding order and the later cross-claim / orphan stages read ``claims``
    and ``unverified_lots`` from here. The lists and dict are the helper's own
    fresh objects, handed over (``frozen`` only blocks rebinding); the caller
    reads them and must not mutate them. The one input the helper does mutate
    on purpose is the caller's ``pending`` set. The counters feed only the
    pass's shape log line.
    """

    findings: list[ReconciliationFinding]
    claims: dict[int, list[dict[str, Any]]]
    unverified_lots: list[dict[str, Any]]
    #: Lots with several recorded position ids. Not in ``unverified_lots``: the
    #: finding names their positions, so none of them needs a possible owner.
    ambiguous_lots: int
    resolver_lookups: int
    claims_via_persisted: int
    claims_via_resolver: int


class _PositionPass(NamedTuple):
    """What ``_position_findings`` hands back for one pass."""

    findings: list[ReconciliationFinding]
    #: The pass ran to its end, or had nothing to check: ``findings`` is the
    #: account's complete current set and may replace what an earlier pass held.
    completed: bool
    #: Served as ``position_check_verified``: ``completed``, and not a book of
    #: which the pass could not attribute a single lot (#631).
    verified: bool


class BrokerReconciliationManager:
    """Holds consecutive-mismatch streaks and the latest report per account."""

    def __init__(
        self,
        *,
        report_path: Path | None = None,
        halt_entries: HaltEntries | None = None,
        clock: Callable[[], datetime] = _utcnow,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._streaks: dict[str, int] = {}
        self._reports: dict[str, AccountReconciliationReport] = {}
        self._report_path = report_path or default_reconciliation_report_path()
        self._halt_entries = halt_entries or _default_halt_entries
        # Broker read tasks still running past their timeout, per account. A
        # non-empty set means a worker thread is still alive: the next pass
        # for that account is unreadable instead of stacking more threads.
        self._pending_reads: dict[str, set[asyncio.Task[Any]]] = {}
        # The per-account position-finding signature last alerted on: the
        # report-only pass alerts on CHANGE, not on every pass.
        self._position_finding_signatures: dict[str, str] = {}
        # Consecutive passes this account's position-finding set went
        # unchanged, and the monotonic instant that streak started: a set
        # nobody acts on re-pages on a bounded wall-clock cadence instead of
        # going quiet after one page.
        self._position_finding_repeats: dict[str, int] = {}
        self._position_finding_unchanged_since: dict[str, float] = {}
        # Last monotonic instant each (alert marker, account) pair paged. The
        # marker bypasses the alert sink's level floor, so every marker-bearing
        # warning on a per-pass schedule needs its own gate: one page per
        # window per account, or a per-pass marker is a flood.
        # marker -> account -> the monotonic instant that account last paged on
        # it, so any of them can be pruned per account whatever else the
        # account did.
        self._alert_paged_at: dict[str, dict[str, float]] = {}
        # Consecutive passes this account's per-position phase was skipped for a
        # read still in flight; see POSITION_READ_IN_FLIGHT_MAX_PASSES.
        self._position_in_flight_passes: dict[str, int] = {}
        # Last monotonic instant each account's per-position mismatch page
        # went out, and whether the last pass verified that account at all
        # (a wedged read makes it unverified, which is a distinct operator
        # story from drift).
        # account -> 16-char finding-set digest -> the instant that set last
        # paged. The GATE is per account (one page per
        # POSITION_MISMATCH_MIN_PAGE_SECONDS whatever the set does), so the
        # map only needs the digests still inside the window: entries older
        # than it can never rate-limit again and are pruned on every pass,
        # which keeps the map bounded however many distinct sets a book
        # produces - keyed by digest, not the full signature, so one entry
        # is 16 chars rather than a multi-KB JSON blob.
        self._position_mismatch_paged_at: dict[str, dict[str, float]] = {}
        # Accounts holding a deferred per-position page: a changed (or
        # re-page) event inside the page window logs INFO and owes the page
        # to the next window edge, so an oscillating set cannot page every
        # pass but the drift is never left un-paged either.
        self._position_mismatch_page_owed: set[str] = set()
        # The report-only per-position phase's in-flight reads, kept apart from
        # ``_pending_reads`` on purpose: a hung order-list read there must not
        # make the NET pass unreadable and count a streak that halts entries
        # on a book that reconciled clean. It keeps the same anti-stacking job
        # (a still-running resolver read skips the rest of that phase and
        # fails closed per lot) and is pruned with the other per-account
        # state.
        self._position_pending_reads: dict[str, set[asyncio.Task[Any]]] = {}
        # The last account-type verdict the per-position phase proved, so
        # ``reconcile_account`` knows whether the ledger-read prefetch is even
        # worth issuing: only an account ALREADY proven hedged pays for it
        # (the first pass, an unknown type and every non-hedged account read
        # inside the phase instead, where the account-type check runs first).
        self._position_account_hedged: dict[str, bool] = {}
        # #662, per account and broker position id: the monotonic instant a
        # fresh position stops being fresh (set once, so later passes cannot
        # restart the grace), and the findings whose page waits for it.
        self._fresh_position_due: dict[str, dict[int, float]] = {}
        self._held_position_findings: dict[
            str, dict[int, ReconciliationFinding]
        ] = {}

    @property
    def report_path(self) -> Path:
        return self._report_path

    def latest_report(self) -> dict[str, Any]:
        return {
            "generated_at": _utcnow().isoformat(),
            "accounts": {
                account_id: report.to_dict() for account_id, report in self._reports.items()
            },
        }

    def write_report(self) -> None:
        path = self._report_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        # ``default=str`` so a finding detail a future read cannot serialise
        # (a Decimal, a UUID) cannot raise here: ``reconcile_once`` has already
        # alerted, and a failed write would freeze the served report behind a
        # WARNING the sink level floor drops.
        tmp.write_text(
            json.dumps(
                self.latest_report(), indent=2, sort_keys=True, default=str
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)

    @staticmethod
    def _active_deployments(
        deployments: Iterable[LiveDeploymentConfig],
    ) -> list[LiveDeploymentConfig]:
        return [
            deployment
            for deployment in deployments
            if str(deployment.status or "").upper() == "ACTIVE"
        ]

    async def _lookup_order_state(
        self,
        lookup: Callable[..., Awaitable[Any]],
        order_id: str,
        client_order_id: str,
        pending: set[asyncio.Task[Any]],
        *,
        timeout: float = BROKER_READ_TIMEOUT_SECONDS,
    ) -> str | None:
        """One shielded broker order-state lookup; ``None`` on any failure."""
        primary = order_id or client_order_id
        if not primary:
            return None
        try:
            state = await _shielded_read(
                lookup(primary, client_order_id=client_order_id or primary),
                timeout,
                pending,
            )
        except Exception:  # except-kind: money-decision
            return None
        return (
            state
            if state in (ORDER_STATE_WORKING, ORDER_STATE_TERMINAL, ORDER_STATE_FILLED)
            else None
        )

    @staticmethod
    async def _remember_ended_pending_entry(account_id: str, signal_id: str) -> None:
        """Persist that a pending entry's order is over; a failure only logs.

        Without the stamp the next pass asks the broker again, so nothing is
        lost but the lookup.
        """
        try:
            await asyncio.to_thread(
                stamp_live_pending_entry_ended, signal_id, _utcnow()
            )
        except Exception as exc:  # except-kind: loop-survival
            logger.warning(
                "Broker reconciliation could not record an ended pending entry",
                extra={
                    "data": {
                        "account_id": account_id,
                        "signal_id": signal_id,
                        "error": str(exc),
                    }
                },
            )

    async def _resolve_terminal_missing_orders(
        self,
        account_id: str,
        adapter: BaseLiveAdapter,
        findings: list[ReconciliationFinding],
        summary: dict[str, Any],
        pending: set[asyncio.Task[Any]],
    ) -> list[ReconciliationFinding]:
        """Drop ``missing_working_order`` findings the broker proves terminal.

        An order ``_order_expectations`` still expects but which is absent from
        the working list should be working - but Alpaca
        DAY limits expire at the close, cTrader IOC remainders are cancelled
        within milliseconds, and operators can cancel. When the adapter can
        classify the order, a terminal state is not a mismatch (an unbooked
        fill already surfaces as ``position_qty_mismatch``); working or
        unknown keeps the finding. Lookups share the pass's pending-read set:
        a still-running earlier read skips the rest, and a hung lookup leaves
        its task tracked so the next pass fails closed instead of stacking
        threads. An ended pending entry is stamped in the ledger: it has no age
        limit, and the broker may no longer know the order months later (#579).
        """
        if not any(f.kind == "missing_working_order" for f in findings):
            return findings
        lookup = adapter.get_order_state
        if not adapter_implements(adapter, BaseLiveAdapter.get_order_state):
            return findings
        kept: list[ReconciliationFinding] = []
        terminal_ids: list[str] = []
        pending_entry_ids = {
            expected["signal_id"]
            for expected in summary.get("expected_working_orders", ())
            if expected.get("pending_entry")
        }
        lookups = 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ORDER_STATE_LOOKUP_PHASE_TIMEOUT_SECONDS
        for finding in findings:
            if finding.kind != "missing_working_order":
                kept.append(finding)
                continue
            detail = dict(finding.detail)
            remaining = deadline - loop.time()
            if (
                lookups >= MAX_ORDER_STATE_LOOKUPS
                or remaining <= 0
                or any(not task.done() for task in pending)
            ):
                kept.append(finding)
                continue
            lookups += 1
            order_id = str(detail.get("broker_order_id") or "").strip()
            signal_id = str(detail.get("signal_id") or "").strip()
            state = await self._lookup_order_state(
                lookup,
                order_id,
                signal_id,
                pending,
                timeout=min(remaining, BROKER_READ_TIMEOUT_SECONDS),
            )
            detail["broker_order_state"] = state or "unknown"
            if state in (ORDER_STATE_TERMINAL, ORDER_STATE_FILLED):
                terminal_ids.append(order_id or signal_id)
                if signal_id in pending_entry_ids:
                    await self._remember_ended_pending_entry(account_id, signal_id)
                continue
            kept.append(ReconciliationFinding(kind=finding.kind, detail=detail))
        if terminal_ids:
            summary["expected_orders_terminal_at_broker"] = terminal_ids
            logger.info(
                "Broker reconciliation: expected orders are terminal at the broker",
                extra={
                    "data": {
                        "account_id": account_id,
                        "order_ids": terminal_ids,
                    }
                },
            )
        return kept

    @staticmethod
    def _position_row_qty(row: Mapping[str, Any]) -> float | None:
        raw = row.get("qty")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            qty = float(raw)
        except (TypeError, ValueError):
            return None
        return qty if math.isfinite(qty) else None

    @staticmethod
    def _position_row_id(row: Mapping[str, Any]) -> int | None:
        """The broker's per-position id from one ``get_positions`` row.

        Part of the adapter's position-row contract this pass consumes by key
        name: a cTrader row carries ``position_id`` (set only when positive,
        so a row without it is anonymous) and the signed ``qty`` that
        ``_position_row_qty`` reads. Renaming either key in the adapter turns
        every position anonymous - loud ``position_without_ledger_lot`` /
        ``position_lot_missing`` findings on the first pass - rather than
        silently mis-attributing lots.
        """
        raw = row.get("position_id")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            position_id = int(raw)
        except (TypeError, ValueError):
            return None
        return position_id if position_id > 0 else None

    def _stale_position_read_finding(
        self,
        *,
        account_id: str,
        pending: set[asyncio.Task[Any]],
        prefetched: set[asyncio.Task[Any]],
    ) -> ReconciliationFinding | None:
        """The ``read_in_flight`` finding while a tracked phase read runs.

        Returns ``None`` when the phase may issue reads: either nothing is in
        flight, or the stall outlived ``POSITION_READ_IN_FLIGHT_MAX_PASSES``
        consecutive skips and the stale tasks were dropped so the book is
        re-verified from scratch (the reads are bounded, a permanently
        unverified account is a silent failure, and a dropped task cannot
        strand a NEW read).
        """
        if not any(not task.done() for task in pending if task not in prefetched):
            return None
        in_flight = self._position_in_flight_passes.get(account_id, 0) + 1
        self._position_in_flight_passes[account_id] = in_flight
        if in_flight > POSITION_READ_IN_FLIGHT_MAX_PASSES:
            pending.clear()
            self._position_in_flight_passes.pop(account_id, None)
            logger.info(
                "Broker reconciliation dropped a stalled per-position read",
                extra={
                    "data": {
                        "account_id": account_id,
                        "in_flight_passes": in_flight,
                    }
                },
            )
            return None
        logger.info(
            "Broker reconciliation per-position pass could not verify",
            extra={
                "data": {
                    "account_id": account_id,
                    "verified": False,
                    "reason": "read_in_flight",
                    "in_flight_passes": in_flight,
                }
            },
        )
        return _finding(
            "position_attribution_unreadable",
            account_id=account_id,
            error=(
                "a read of this account's per-position phase is still "
                "in flight; the check is unverified"
            ),
            reason="read_in_flight",
        )

    async def _resolve_lot_claims(
        self,
        *,
        account_id: str,
        adapter: BaseLiveAdapter,
        lots: Sequence[Mapping[str, Any]],
        persisted_by_signal: Mapping[str, set[int]],
        positions_by_id: Mapping[int, Mapping[str, Any]],
        open_position_symbols: set[str],
        pending: set[asyncio.Task[Any]],
        resolver_deadline: float,
        tolerance_for: Callable[[str], float],
    ) -> _LotClaimPass:
        """Map every open ledger lot to the broker position it claims (#422).

        The resolver/claim half of ``_position_findings``: per lot (in a fixed
        symbol / deployment / signal order, so the finding list is stable
        between passes) it takes the persisted ``broker_position_id`` (#577)
        or, absent one, spends the resolver budget on the adapter's opener
        resolver, then records the claim and compares the quantities. It owns
        the resolver budget (the lookup cap, ``resolver_deadline`` and the
        in-flight ``pending`` reads), the ``unverified_lots`` accounting and the
        degraded reasons ``resolver_budget_exhausted``, ``resolver_unreadable``
        and ``resolver_no_match``.

        ``resolver_deadline`` is the SAME absolute loop time the account-type
        and ledger reads spent from, never a fresh window. The helper appends
        to its own findings and leaves the caller's untouched, so the caller
        decides where in the finding order they land; cross-claims and orphans
        are derived from the returned claims by the caller.
        """
        loop_now = asyncio.get_running_loop().time
        findings: list[ReconciliationFinding] = []
        claims: dict[int, list[dict[str, Any]]] = {}
        ambiguous_lots = 0
        resolver_lookups = 0
        claims_via_persisted = 0
        claims_via_resolver = 0
        # Lots the pass could not verify - the budget could not reach them,
        # or the resolver answered ``None`` on a symbol that still shows open
        # positions - with the signed quantity and the degraded reason the
        # pass would have compared: their broker positions must not read as
        # phantom orphans an operator would close.
        unverified_lots: list[dict[str, Any]] = []
        ordered_lots = sorted(
            lots,
            key=lambda lot: (
                str(lot.get("symbol") or "").strip().upper(),
                str(lot.get("deployment_id") or ""),
                str(lot.get("signal_id") or ""),
            ),
        )
        for lot in ordered_lots:
            symbol = str(lot.get("symbol") or "").strip().upper()
            deployment_id = str(lot.get("deployment_id") or "")
            signal_id = str(lot.get("signal_id") or "")
            action = str(lot.get("action") or "").strip().lower()
            # ``None`` on an unparseable or non-finite quantity: a NaN/Inf
            # residual must fail the comparison below (NaN compares False to
            # everything) and must stay JSON-safe in the served report, so it
            # is reported instead of parsed into a float.
            lot_qty = self._position_row_qty(lot)
            base_detail: dict[str, Any] = {
                "account_id": account_id,
                "deployment_id": deployment_id,
                "symbol": symbol,
                "signal_id": signal_id,
                "lot_qty": lot_qty,
            }
            persisted = sorted(persisted_by_signal.get(signal_id, ()))
            position_id: int | None = None
            resolved_via = RESOLVED_VIA_PERSISTED
            if len(persisted) > 1:
                ambiguous_lots += 1
                findings.append(
                    _finding(
                        "position_attribution_ambiguous",
                        **base_detail,
                        broker_position_ids=persisted,
                    )
                )
                continue
            if persisted:
                position_id = persisted[0]
            else:
                resolved_via = RESOLVED_VIA_RESOLVER
                resolver_budget_left = resolver_deadline - loop_now()
                # Read once: the check, the reported cause and the later
                # shielded read must all see the same in-flight set.
                resolver_reads_pending = any(not task.done() for task in pending)
                if (
                    resolver_lookups >= MAX_POSITION_RESOLVER_LOOKUPS
                    or resolver_budget_left <= 0
                    or resolver_reads_pending
                ):
                    findings.append(
                        _finding(
                            "position_attribution_unreadable",
                            **base_detail,
                            error=(
                                f"resolver budget exhausted for {symbol} lot "
                                f"{signal_id}: at most "
                                f"{MAX_POSITION_RESOLVER_LOOKUPS} opener "
                                "resolver lookups or "
                                f"{POSITION_RESOLVER_PHASE_TIMEOUT_SECONDS:g}s "
                                "per pass; this lot stays unverified"
                            ),
                            reason="resolver_budget_exhausted",
                            budget_cause=_resolver_budget_cause(
                                seconds_left=resolver_budget_left,
                                reads_pending=resolver_reads_pending,
                            ),
                        )
                    )
                    unverified_lots.append(
                        {
                            "symbol": symbol,
                            "expected_signed_qty": _lot_side_sign(lot_qty, action),
                            "signal_id": signal_id,
                            "reason": "resolver_budget_exhausted",
                        }
                    )
                    continue
                resolver_lookups += 1
                # The resolver answers from the adapter's symbol/volume book
                # maps, which THIS pass's own ``get_positions`` read just wrote
                # and which the live path may rewrite concurrently. An answer
                # naming a position that left this pass's own snapshot is a
                # missing position, never a match on the newer book.
                try:
                    resolved = await _shielded_read(
                        adapter.resolve_exit_position_target(symbol, signal_id),
                        min(resolver_budget_left, BROKER_READ_TIMEOUT_SECONDS),
                        pending,
                    )
                except Exception as exc:  # except-kind: money-decision
                    # A resolver read that failed or timed out degrades the
                    # lot exactly like a ``None`` on a symbol with open
                    # positions: it stays unverified and the matching orphan
                    # names it as a possible owner, never an unqualified
                    # "missing" plus a phantom orphan an operator would close.
                    findings.append(
                        _finding(
                            "position_attribution_unreadable",
                            **base_detail,
                            error=f"{exc!r}",
                            reason="resolver_unreadable",
                        )
                    )
                    unverified_lots.append(
                        {
                            "symbol": symbol,
                            "expected_signed_qty": _lot_side_sign(lot_qty, action),
                            "signal_id": signal_id,
                            "reason": "resolver_unreadable",
                        }
                    )
                    continue
                resolved_position_id: int | None = None
                if resolved is not None:
                    try:
                        resolved_position_id = int(resolved)
                    except (TypeError, ValueError):
                        resolved_position_id = 0
                if resolved_position_id is None or resolved_position_id <= 0:
                    if symbol in open_position_symbols:
                        # The resolver's ``None`` is a refusal, not proof: on a
                        # symbol that still shows open positions the lot's
                        # position may simply be one whose opener the
                        # broker-default order window truncated (a legacy lot
                        # is exactly the oldest position on the book). Report
                        # the lot as unverified and let the matching orphan
                        # name it as a possible owner, like a budget-skipped
                        # lot - never an unqualified "missing" plus a phantom
                        # orphan an operator would close.
                        findings.append(
                            _finding(
                                "position_attribution_unreadable",
                                **base_detail,
                                broker_position_id=None,
                                resolved_via=resolved_via,
                                error=(
                                    f"opener resolver found no position for "
                                    f"{symbol} lot {signal_id} while the "
                                    "symbol still shows open positions; the "
                                    "lot stays unverified"
                                ),
                                reason="resolver_no_match",
                            )
                        )
                        unverified_lots.append(
                            {
                                "symbol": symbol,
                                "expected_signed_qty": _lot_side_sign(
                                    lot_qty, action
                                ),
                                "signal_id": signal_id,
                                "reason": "resolver_no_match",
                            }
                        )
                    else:
                        findings.append(
                            _finding(
                                "position_lot_missing",
                                **base_detail,
                                broker_position_id=None,
                                resolved_via=resolved_via,
                            )
                        )
                    continue
                position_id = resolved_position_id
            position_row = positions_by_id.get(position_id)
            if position_row is None:
                findings.append(
                    _finding(
                        "position_lot_missing",
                        **base_detail,
                        broker_position_id=position_id,
                        resolved_via=resolved_via,
                    )
                )
                continue
            position_symbol = (
                str(position_row.get("symbol") or "").strip().upper()
            )
            if position_symbol != symbol:
                # A lot may only ever claim a position of its own symbol. The
                # persisted ``broker_position_id`` is the one answer that is
                # not scoped by symbol (#577 records what the fill's deal
                # carried), so a recording bug or swapped sibling ids would
                # otherwise claim another symbol's position whenever the
                # quantities happen to match - the exact attribution error
                # this pass exists to surface, and the exit path would pin its
                # close to the same wrong id.
                findings.append(
                    _finding(
                        "position_lot_missing",
                        **base_detail,
                        broker_position_id=position_id,
                        resolved_via=resolved_via,
                        reason=(
                            f"recorded position {position_id} is open on "
                            f"{position_symbol or 'an unknown symbol'}, not "
                            f"{symbol}"
                        ),
                    )
                )
                continue
            # Same-symbol swap limit: two lots of one deployment whose recorded
            # ids name each other's positions produce identical symbol and equal
            # qty, so neither this claim nor the tolerance comparison fires -
            # the cost rule's documented blind spot (runbook); only the opener
            # resolver's exclusivity check could prove one.
            claims.setdefault(position_id, []).append(
                {
                    "deployment_id": deployment_id,
                    "signal_id": signal_id,
                    "resolved_via": resolved_via,
                }
            )
            if resolved_via == RESOLVED_VIA_PERSISTED:
                claims_via_persisted += 1
            else:
                claims_via_resolver += 1
            broker_qty = self._position_row_qty(position_row)
            expected_qty = _lot_side_sign(lot_qty, action)
            tolerance = tolerance_for(symbol)
            if (
                expected_qty is None
                or broker_qty is None
                or abs(broker_qty - expected_qty) > tolerance
            ):
                findings.append(
                    _finding(
                        "position_lot_qty_mismatch",
                        **base_detail,
                        broker_position_id=position_id,
                        broker_qty=broker_qty,
                        ledger_qty=expected_qty,
                        qty_tolerance=tolerance,
                        # How the lot claimed the position, so an operator can
                        # see whether the match is only the persisted
                        # ``broker_position_id`` (trusted without an order-list
                        # cross-check by design, #422 step 5 scope) or a proven
                        # opener read. A persisted match that is simply wrong
                        # is not cross-checked: the cost rule keeps the cheap
                        # answer.
                        resolved_via=resolved_via,
                    )
                )

        return _LotClaimPass(
            findings=findings,
            claims=claims,
            unverified_lots=unverified_lots,
            ambiguous_lots=ambiguous_lots,
            resolver_lookups=resolver_lookups,
            claims_via_persisted=claims_via_persisted,
            claims_via_resolver=claims_via_resolver,
        )

    async def _position_findings(
        self,
        *,
        account_id: str,
        adapter: BaseLiveAdapter,
        snapshot: BrokerStateSnapshot,
        config: BrokerReconciliationConfig,
        pending: set[asyncio.Task[Any]],
        ledger_reads: tuple[asyncio.Task[Any], asyncio.Task[Any]] | None = None,
    ) -> _PositionPass:
        """Per-deployment, per-position check on proven-hedged accounts (#422).

        The net-per-symbol floor cannot see a same-side position attributed
        to the wrong deployment, a lot whose position vanished under an
        equal-sized replacement, or volume drift another position
        compensates. On a hedged book every entry is its own broker
        position, so each open ledger lot must map to exactly one open
        position: via the ``broker_position_id`` its fills persisted (#577),
        else the adapter's opener resolver (the #382 order-list path, served
        by its bounded cache). Findings alert and mark the report but never
        feed the entry-halt streak - the floor keeps that blast radius.
        Netted accounts, unreadable account types and adapters without the
        resolver keep the per-symbol check only.

        Returns the findings AND whether THIS pass actually verified the book: a
        local value, never a cross-pass cache, so an account whose check did not
        run cannot read verified-clean off the previous pass. ``True`` also means
        "nothing to verify" (netted, unproven, Alpaca); ``False`` covers every
        path that ran but could not verify - an unreadable snapshot or account
        type, an unknown type, an adapter without the resolver, a read that
        failed or is still in flight, or a book of which not one lot could be
        attributed. Only that last one is still ``completed``: its findings are the
        whole current set.
        """
        # One deadline for the WHOLE phase - the account-type read and both
        # ledger reads share it - because accounts reconcile sequentially in
        # `reconcile_once`: three sequential bounds could sum to two minutes on
        # one account and delay every later account's pass, streak, report and
        # entry-halt decision behind it.
        phase_deadline = asyncio.get_running_loop().time() + (
            POSITION_RESOLVER_PHASE_TIMEOUT_SECONDS
        )
        phase_started = asyncio.get_running_loop().time()
        loop_now = asyncio.get_running_loop().time

        def remaining_phase_seconds(default: float) -> float:
            """The read's own timeout, clamped to what the phase still has."""
            return max(0.0, min(default, phase_deadline - loop_now()))

        # THIS pass's own prefetched ledger reads are expected to still be in
        # flight here - they were issued right after the broker snapshot, ahead
        # of the slow phases, and are awaited (with their own bound) below.
        # Only a task this pass did NOT issue blocks the check.
        prefetched = set(ledger_reads or ())
        # FIRST, ahead of every read this phase issues: a read that outlived
        # its timeout leaves its task in ``pending``, and without a guard at
        # the top one more read would be issued per pass, stacking threads on
        # the shared executor until the read's own internal timeout lands and
        # delaying every later account's net pass.
        #
        # The guard is skipped for an account the cached verdict already calls
        # non-hedged: its phase issues nothing past the account-type read, so
        # a stale read there (its own account-type read, or a leftover from
        # before a type change) must not turn into a per-position finding -
        # the account-type read below re-decides the scope every pass, and
        # the guard runs again before the ledger reads for an account that
        # turns out hedged after all.
        if self._position_account_hedged.get(account_id) is not False:
            in_flight = self._stale_position_read_finding(
                account_id=account_id, pending=pending, prefetched=prefetched
            )
            if in_flight is not None:
                return _PositionPass([in_flight], completed=False, verified=False)

        if not snapshot.readable:
            # The whole account is unreadable, so nothing was verified.
            return _PositionPass([], completed=False, verified=False)
        try:
            # A broker read like any other: bounded by its own timeout and
            # tracked in the report-only phase's in-flight set. An unshielded
            # hang here would not just skip the per-position check, it would
            # never return from ``reconcile_account`` - and the loop catches
            # exceptions, not a hang - so every later account's pass, streak
            # and report would stall behind this one with no log naming it.
            account_type = await _shielded_read(
                adapter.account_type(),
                remaining_phase_seconds(BROKER_READ_TIMEOUT_SECONDS),
                pending,
            )
        except Exception:  # except-kind: money-decision
            account_type = None
        if account_type is None and adapter_implements(
            adapter, BaseLiveAdapter.account_type
        ):
            # "Not proven hedged" skips the pass by design (the same shape as
            # the per-order phase's silent `adapter_implements` return in
            # `_resolve_terminal_missing_orders`, which has nothing to log
            # because it only ever declines an optional capability), but here
            # the adapter CAN say the type and said nothing: a silently
            # skipped check would let cross-attribution and volume drift go
            # unreported for the adapter's whole negative-cache window with no
            # trace. Alpaca and every adapter without the concept of an account
            # type stay silent - they are not in a degraded mode.
            if self._page_due(
                "broker_reconciliation_account_type_unreadable",
                account_id,
                POSITION_SKIP_RELOG_SECONDS,
            ):
                logger.warning(
                    "Broker reconciliation could not read the account type; "
                    "per-position check skipped",
                    extra={
                        "data": {
                            "alert": (
                                "broker_reconciliation_account_type_unreadable"
                            ),
                            "account_id": account_id,
                        }
                    },
                )
            return _PositionPass([], completed=False, verified=False)
        # The verdict ``reconcile_account`` gates the ledger-read prefetch on:
        # only an account ALREADY proven hedged pays for the two reads ahead of
        # the slow phases. An unreadable read (``None`` above, which returned
        # early) leaves the previous verdict standing - the phase re-decides
        # the scope every pass anyway.
        self._position_account_hedged[account_id] = (
            account_type == HEDGED_ACCOUNT_TYPE
        )
        if account_type != HEDGED_ACCOUNT_TYPE:
            if (
                account_type is not None
                and account_type not in KNOWN_NON_HEDGED_ACCOUNT_TYPES
            ):
                # netted/spread_betting are documented scope (per-symbol
                # only). A type this build does not know means the contract
                # drifted - an adapter edit, a new broker variant - and the
                # pass would silently stop running on accounts it should
                # cover, so the observed value is logged instead.
                if self._page_due(
                    "broker_reconciliation_account_type_unknown",
                    account_id,
                    POSITION_SKIP_RELOG_SECONDS,
                ):
                    logger.warning(
                        "Broker reconciliation saw an unknown account type "
                        f"{account_type!r}; per-position check skipped",
                    extra={
                        "data": {
                            "alert": (
                                "broker_reconciliation_account_type_unknown"
                            ),
                            "account_id": account_id,
                            "account_type": account_type,
                        }
                    },
                )
                return _PositionPass([], completed=False, verified=False)
            elif account_type is not None:
                # netted / spread_betting: documented per-symbol-only scope, so
                # nothing to verify and THIS pass verified.
                ...
            elif not adapter_implements(adapter, BaseLiveAdapter.account_type):
                # Alpaca and every adapter without the concept of an account
                # type cannot tell us it is hedging, so nothing to verify and
                # THIS pass verified.
                ...
            # The remaining case - an adapter that CAN report the type and
            # returned None - returned unverified above, which is exactly the
            # overwrite that once served a verified-clean report for a skipped
            # pass.
            return _PositionPass([], completed=True, verified=True)
        if not adapter_implements(
            adapter, BaseLiveAdapter.resolve_exit_position_target
        ):
            # A proven-hedging account whose adapter cannot name a lot's
            # position gets the per-symbol check only. Same rule as the
            # account-type skip above: the skip is the fail-closed choice for
            # an adapter that cannot answer, but the report must not stay
            # silently green - cross-attribution and volume drift would go
            # unreported on that account with no trace at all. Only cTrader
            # reaches this today; it implements the resolver.
            if self._page_due(
                "broker_reconciliation_position_check_unsupported",
                account_id,
                POSITION_SKIP_RELOG_SECONDS,
            ):
                logger.warning(
                    "Broker reconciliation adapter cannot resolve exit position "
                    "targets; per-position check skipped",
                extra={
                    "data": {
                        "alert": (
                            "broker_reconciliation_position_check_unsupported"
                        ),
                        "account_id": account_id,
                    }
                },
            )
            return _PositionPass([], completed=False, verified=False)
        # The in-flight guard runs again now that the account is proven
        # hedged: an account the cached verdict called non-hedged skipped the
        # guard at the top of the phase, and a stale read must still stop the
        # ledger reads this pass is about to issue.
        in_flight = self._stale_position_read_finding(
            account_id=account_id, pending=pending, prefetched=prefetched
        )
        if in_flight is not None:
            return _PositionPass([in_flight], completed=False, verified=False)
        try:
            # Database reads, bounded like the broker ones: a blocked
            # query (lock contention, a scan on a grown ledger) must not hang
            # ``reconcile_account`` - the loop catches exceptions, not a hang,
            # and every later account's pass would stall behind this one with
            # no log naming the account. A read that outlives its timeout
            # leaves its task tracked in the report-only phase's own set, and
            # the NEXT pass refuses to re-issue it while that task is alive:
            # without the guard each pass would pile another thread onto the
            # shared executor until the net path's own unbounded read queues.
            # Each read is STARTED only when its turn comes. ``asyncio.to_thread``
            # builds a coroutine object, and one that is never awaited is not
            # simply dropped: a garbage collection reports it as "coroutine
            # 'to_thread' was never awaited". Creating both up front therefore
            # leaks one whenever the FIRST read fails or times out, so the
            # second is built lazily - the prefetched tasks are already started
            # (see ``reconcile_account``), so for them the factory has nothing
            # to build.
            def lots_read() -> Awaitable[Any]:
                return (
                    ledger_reads[0]
                    if ledger_reads is not None
                    else asyncio.to_thread(
                        list_live_account_open_position_lots, account_id
                    )
                )

            def attributions_read() -> Awaitable[Any]:
                # Issued right after the broker snapshot: the ledger state this
                # pass compares against is from the same moment as the
                # snapshot, so a fill or close landing during compare /
                # terminal-order / halt work cannot read as phantom drift.
                # The task is already tracked in ``pending``; awaiting it keeps
                # the same bound.
                return (
                    ledger_reads[1]
                    if ledger_reads is not None
                    else asyncio.to_thread(
                        list_live_broker_position_attributions, account_id
                    )
                )

            lots = await _shielded_read(
                lots_read(),
                remaining_phase_seconds(POSITION_DB_READ_TIMEOUT_SECONDS),
                pending,
            )
            attributions = await _shielded_read(
                attributions_read(),
                remaining_phase_seconds(POSITION_DB_READ_TIMEOUT_SECONDS),
                pending,
            )
        except Exception as exc:  # except-kind: money-decision
            # A read that failed mapped no lot, so nothing was verified.
            return _PositionPass(
                [
                    _finding(
                        "position_attribution_unreadable",
                        account_id=account_id,
                        error=f"ledger read failed: {exc!r}",
                    )
                ],
                completed=False,
                verified=False,
            )

        persisted_by_signal: dict[str, set[int]] = {}
        deployments_by_position: dict[int, set[str]] = {}
        unparseable_attribution_rows = 0
        for row in attributions:
            try:
                attr_position_id = int(row.get("broker_position_id") or 0)
            except (TypeError, ValueError):
                # The DB helper filters non-positive and non-integer ids, so
                # this branch is live only if that filter is ever relaxed; a
                # row that fails to parse here means the ledger itself
                # disagrees about what a fill recorded. Dropping it silently
                # would send that lot down the resolver path instead of
                # reading as ambiguous, so it is counted and surfaced in the
                # pass's shape line.
                unparseable_attribution_rows += 1
                continue
            if attr_position_id <= 0:
                continue
            persisted_by_signal.setdefault(str(row.get("signal_id") or ""), set()).add(
                attr_position_id
            )
            deployments_by_position.setdefault(attr_position_id, set()).add(
                str(row.get("deployment_id") or "")
            )

        positions_by_id: dict[int, Mapping[str, Any]] = {}
        anonymous_rows: list[Mapping[str, Any]] = []
        duplicated_position_ids: list[int] = []
        zero_volume_position_ids: list[int] = []
        unreadable_rows: list[Any] = []
        for row in snapshot.positions:
            if not isinstance(row, Mapping):
                # A row shape this build cannot read (an adapter edit returning
                # objects instead of dicts) is reported, not silently dropped:
                # dropping it would serve verified-clean on a book the pass
                # never examined.
                unreadable_rows.append(row)
                continue
            row_position_id = self._position_row_id(row)
            if row_position_id is None:
                anonymous_rows.append(row)
            elif row_position_id in positions_by_id:
                # Two rows for one position id (aggregate plus detail, a doubled
                # adapter read): keeping either would drop a whole position
                # from the pass silently, so the duplication is reported
                # instead of being overwritten.
                duplicated_position_ids.append(row_position_id)
            elif (
                (row_qty := self._position_row_qty(row)) is not None
                and abs(row_qty) <= 0.0
            ):
                # A position the broker reports with no volume has nothing to
                # reconcile. The net view drops zero-net symbols the same way
                # (``_parse_positions``); keeping it here would leave a
                # permanent unclaimed-position finding that only an operator's
                # dust close clears. An UNPARSEABLE qty is not "no volume": a
                # row that cannot be read stays in the map and fails the claim
                # loudly. Counted, so the shape line still shows the skips.
                zero_volume_position_ids.append(row_position_id)
            else:
                positions_by_id[row_position_id] = row

        def tolerance_for(symbol: str) -> float:
            return _position_qty_tolerance_for(adapter, symbol, config)

        findings: list[ReconciliationFinding] = []
        # Symbols with at least one open broker position this pass: a
        # resolver ``None`` on one of them is not proof the lot's position is
        # gone (the broker-default order window can miss a months-old
        # opener), so it degrades to unreadable rather than reading as
        # missing.
        open_position_symbols = {
            str(row.get("symbol") or "").strip().upper()
            for row in (*positions_by_id.values(), *anonymous_rows)
        }
        if unreadable_rows:
            findings.append(
                _finding(
                    "position_attribution_unreadable",
                    account_id=account_id,
                    error=(
                        f"{len(unreadable_rows)} broker position row(s) could "
                        "not be read; the pass cannot map lots to them"
                    ),
                    reason="position_row_unreadable",
                )
            )
        if unparseable_attribution_rows:
            findings.append(
                _finding(
                    "position_attribution_unreadable",
                    account_id=account_id,
                    error=(
                        f"{unparseable_attribution_rows} recorded attribution "
                        "row(s) could not be parsed and were dropped; their "
                        "lots take the resolver path"
                    ),
                )
            )

        findings.extend(
            _finding(
                "position_attribution_unreadable",
                account_id=account_id,
                symbol=str(positions_by_id[duplicate_id].get("symbol") or "")
                .strip()
                .upper(),
                broker_position_id=duplicate_id,
                error=(
                    "the broker reported more than one row for position "
                    f"{duplicate_id}; attribution is ambiguous"
                ),
            )
            for duplicate_id in sorted(set(duplicated_position_ids))
        )
        # The resolver may read a position's order list at the broker, so the
        # pass carries the same bounded-read contract as the per-order
        # state-lookup phase: a lookup cap, one phase deadline, shielded reads
        # tracked in ``pending`` (a still-running read skips the rest, a hung
        # one fails the NEXT pass closed instead of stacking threads). A lot
        # the budget cannot reach is unverified, never silently resolved.
        # The SAME deadline the account-type and ledger reads spent from: a
        # second, independent window here would let one account spend twice the
        # bound, and accounts reconcile sequentially.
        lot_pass = await self._resolve_lot_claims(
            account_id=account_id,
            adapter=adapter,
            lots=lots,
            persisted_by_signal=persisted_by_signal,
            positions_by_id=positions_by_id,
            open_position_symbols=open_position_symbols,
            pending=pending,
            resolver_deadline=phase_deadline,
            tolerance_for=tolerance_for,
        )
        findings.extend(lot_pass.findings)
        claims = lot_pass.claims
        unverified_lots = lot_pass.unverified_lots

        cross_claimed: dict[int, dict[str, Any]] = {}
        for position_id, claimants in claims.items():
            claimant_deployments = {
                str(claimant["deployment_id"]) for claimant in claimants
            }
            persisted_deployments = deployments_by_position.get(position_id, set())
            reasons: list[str] = []
            if len(claimants) > 1:
                reasons.append("multiple_lots")
            if persisted_deployments - claimant_deployments:
                reasons.append("persisted_other_deployment")
            if len(persisted_deployments) > 1:
                reasons.append("persisted_multiple_deployments")
            if not reasons:
                continue
            position_row = positions_by_id.get(position_id)
            cross_claimed[position_id] = {
                "symbol": str(position_row.get("symbol") or "").strip().upper()
                if position_row is not None
                else "",
                "deployment_ids": sorted(
                    claimant_deployments | persisted_deployments
                ),
                "signal_ids": sorted(
                    str(claimant["signal_id"]) for claimant in claimants
                ),
                "reasons": reasons,
                "broker_qty": (
                    self._position_row_qty(position_row)
                    if position_row is not None
                    else None
                ),
            }
        for position_id in sorted(cross_claimed):
            info = cross_claimed[position_id]
            findings.append(
                _finding(
                    "position_cross_attribution",
                    account_id=account_id,
                    symbol=info["symbol"],
                    broker_position_id=position_id,
                    deployment_ids=info["deployment_ids"],
                    signal_ids=info["signal_ids"],
                    reasons=info["reasons"],
                    broker_qty=info["broker_qty"],
                )
            )

        claimed_ids = set(claims)
        for position_id in sorted(positions_by_id):
            if position_id in claimed_ids:
                continue
            position_row = positions_by_id[position_id]
            position_symbol = str(position_row.get("symbol") or "").strip().upper()
            broker_qty = self._position_row_qty(position_row)
            # A lot the pass never verified could be this position's
            # owner: reporting it as an unclaimed orphan unattributed to any
            # deployment is how an operator closes a position the platform
            # still tracks, so the unverified candidates name the possibility.
            owner_candidates = [
                skipped
                for skipped in unverified_lots
                if skipped["symbol"] == position_symbol
                and skipped["expected_signed_qty"] is not None
                and broker_qty is not None
                # Tolerance-aware: a dust difference must still match the
                # candidate (a fractional volume_per_qty reconversion), while a
                # genuinely different quantity means the position is NOT the
                # skipped lot's and a plain orphan is the honest answer.
                and abs(
                    skipped["expected_signed_qty"] - broker_qty
                )
                <= tolerance_for(position_symbol)
            ]
            detail: dict[str, Any] = {}
            if owner_candidates:
                owner_reasons = sorted(
                    {str(candidate["reason"]) for candidate in owner_candidates}
                )
                detail = {
                    "reason": (
                        owner_reasons[0]
                        if len(owner_reasons) == 1
                        else "unverified_attribution"
                    ),
                    "possible_owner_signal_ids": sorted(
                        str(candidate["signal_id"])
                        for candidate in owner_candidates
                    ),
                }
            if "open_ms" in position_row:
                detail["open_ms"] = position_row["open_ms"]
            findings.append(
                _finding(
                    "position_without_ledger_lot",
                    account_id=account_id,
                    symbol=position_symbol,
                    broker_position_id=position_id,
                    broker_qty=broker_qty,
                    attributed_deployment_ids=sorted(
                        deployments_by_position.get(position_id, ())
                    ),
                    **detail,
                )
            )
        findings.extend(
            _finding(
                "position_without_ledger_lot",
                account_id=account_id,
                symbol=str(row.get("symbol") or "").strip().upper(),
                broker_position_id=None,
                broker_qty=self._position_row_qty(row),
                attributed_deployment_ids=[],
            )
            # Sorted like every other collection this pass reports: the broker's
            # snapshot order is not stable between passes, and an unsorted
            # finding list flips the signature every pass, defeating the
            # unchanged/re-page path.
            for row in sorted(
                anonymous_rows,
                key=lambda row: (
                    str(row.get("symbol") or "").strip().upper(),
                    repr(self._position_row_qty(row)),
                ),
            )
        )
        # A lot whose position is missing was attributed: that is an answer.
        unattributed_lots = len(unverified_lots) + lot_pass.ambiguous_lots
        verified = not lots or unattributed_lots < len(lots)
        # The per-pass shape of the check, so a long-lived ledger that grows
        # the query and the pass with it is visible in the log rather than
        # silently delaying every other account's pass.
        logger.info(
            "Broker reconciliation per-position pass complete",
            extra={
                "data": {
                    "account_id": account_id,
                    "open_lots": len(lots),
                    "attribution_rows": len(attributions),
                    "attribution_rows_unparseable": unparseable_attribution_rows,
                    "zero_volume_position_rows": len(zero_volume_position_ids),
                    "unreadable_position_rows": len(unreadable_rows),
                    "resolver_lookups": lot_pass.resolver_lookups,
                    "claims_via_persisted_id": lot_pass.claims_via_persisted,
                    "claims_via_opener_resolver": lot_pass.claims_via_resolver,
                    "position_findings": len(findings),
                    "phase_seconds": round(
                        asyncio.get_running_loop().time() - phase_started, 3
                    ),
                    "verified": verified,
                }
            },
        )
        self._position_in_flight_passes.pop(account_id, None)
        return _PositionPass(findings, completed=True, verified=verified)

    async def reconcile_account(
        self,
        *,
        account_id: str,
        deployments: list[LiveDeploymentConfig],
        adapter: BaseLiveAdapter | None,
        config: BrokerReconciliationConfig,
    ) -> AccountReconciliationReport:
        generated_at = _utcnow()
        resume_failures: list[str] = []
        if adapter is None:
            findings = [
                _finding("broker_state_unreadable", account_id=account_id, error="no adapter")
            ]
            summary: dict[str, Any] = {}
        else:
            pending = self._pending_reads.setdefault(account_id, set())
            for done_task in [task for task in pending if task.done()]:
                pending.discard(done_task)
            position_pending = self._position_pending_reads.setdefault(
                account_id, set()
            )
            for done_task in [task for task in position_pending if task.done()]:
                position_pending.discard(done_task)
            if pending:
                # A previous read's worker thread is still alive (a hung broker
                # call the timeout could not reclaim). Starting another pass
                # would stack more threads on the same executor pool, so this
                # pass is unreadable instead - which fails closed into the
                # streak and, eventually, the entry halt.
                snapshot = BrokerStateSnapshot(
                    error="a previous broker read for this account is still in flight"
                )
            else:
                snapshot = await _broker_state(adapter, pending=pending)
            # The per-position phase's two ledger reads start NOW, ahead of
            # compare / terminal-order lookups / the halt machine: the phase
            # compares this snapshot against ledger state from the same
            # moment, so a fill or close landing during the slow phases can no
            # longer read as phantom drift. The prefetch is issued only for
            # an account the phase ALREADY proved hedged on an earlier pass -
            # the first pass, an unknown type and every non-hedged account read
            # inside the phase instead, where the account-type check runs
            # first, so a netted account never pays for (or waits on) reads it
            # cannot consume - and only while no earlier phase read is still in
            # flight: a wedged read would otherwise get a fresh pair of threads
            # stacked behind it on every pass. On every other account the
            # tasks still run to completion inside the phase, tracked like any
            # phase read.
            ledger_reads = None
            if (
                snapshot.readable
                and adapter_implements(
                    adapter, BaseLiveAdapter.resolve_exit_position_target
                )
                and self._position_account_hedged.get(account_id) is True
                and not any(not task.done() for task in position_pending)
            ):
                ledger_reads = (
                    _track_read_task(
                        asyncio.to_thread(
                            list_live_account_open_position_lots, account_id
                        ),
                        position_pending,
                    ),
                    _track_read_task(
                        asyncio.to_thread(
                            list_live_broker_position_attributions, account_id
                        ),
                        position_pending,
                    ),
                )
            try:
                findings, summary = await asyncio.to_thread(
                    compare_account_state,
                    account_id=account_id,
                    snapshot=snapshot,
                    deployments=deployments,
                    config=config,
                    adapter=adapter,
                )
            except Exception as exc:  # except-kind: money-decision
                # A comparison failure (DB error, malformed stored row) is
                # unreadable broker-vs-ledger state: it must count as a
                # mismatch pass, not escape the loop and silently skip the
                # streak, the report and the alert.
                logger.warning(
                    "Broker reconciliation comparison failed",
                    extra={
                        "data": {
                            "alert": "broker_reconciliation_compare_failed",
                            "account_id": account_id,
                            "error": str(exc),
                        }
                    },
                )
                findings = [
                    _finding(
                        "broker_state_unreadable",
                        account_id=account_id,
                        error=f"comparison failed: {exc}",
                    )
                ]
                summary = {}
            findings = await self._resolve_terminal_missing_orders(
                account_id, adapter, findings, summary, pending
            )
        # ``net_drift`` is the ONE drift-derived value the whole halt state
        # machine reads: the streak counts it, ``should_halt`` carries the term
        # itself and the release is its negation, and the net / symbol findings
        # are its ONLY input - never an edit of one predicate only, or halt and
        # release stop moving together.
        #
        # ``_confirmed_position_drift`` is the FILTERED predicate the
        # advertised policy change swaps in at this line: it exists and is
        # tested, but NOTHING reads it yet. Per-position findings are
        # report-only on purpose (#422 step 5) and never enter ``net_drift``
        # here; whoever folds them in must use that helper - never an inline
        # ``or`` - because it drops the budget and unreadable classes, or a
        # healthy legacy book past the resolver cap halts entries.
        #
        # That placement is deliberate in both directions. Editing ONLY the
        # halt predicate (or only the release) could flap halt/resume every
        # pass and then refuse entries with a release that never comes, so a
        # change of the drift source edits this line and moves halt and release
        # together; and the term in ``should_halt`` keeps a threshold of 0 from
        # halting a clean book with a release branch that can never be reached.
        net_drift = _net_drift(findings)
        streak = self._streaks.get(account_id, 0) + 1 if net_drift else 0
        self._streaks[account_id] = streak

        halted: list[str] = []
        active = self._active_deployments(deployments)
        should_halt = (
            net_drift and streak >= config.consecutive_mismatches and bool(active)
        )
        if should_halt:
            for deployment in active:
                deployment_id = str(deployment.id)
                try:
                    marker = await asyncio.to_thread(
                        live_deployment_entries_halt_marker, deployment_id
                    )
                    if isinstance(marker, Mapping) and marker.get("by") == ENTRIES_HALT_ACTOR:
                        # The halt is already in force. Rewriting the marker
                        # and auditing on every drifted pass would spam the
                        # control trail and keep bumping ``at``; the report
                        # and the mismatch log still carry the live streak.
                        halted.append(deployment_id)
                        continue
                    await self._halt_entries(
                        deployment_id,
                        {
                            "by": ENTRIES_HALT_ACTOR,
                            "at": _utcnow().isoformat(),
                            "account_id": account_id,
                            "consecutive_mismatches": streak,
                        },
                    )
                    halted.append(deployment_id)
                    await _audit_entries_halt(
                        "broker_reconciliation_entries_halt",
                        deployment_id,
                        account_id,
                        consecutive_mismatches=streak,
                    )
                except Exception as exc:  # except-kind: money-decision
                    logger.error(
                        "Broker reconciliation could not halt deployment entries",
                        extra={
                            "data": {
                                "alert": "broker_reconciliation_halt_failed",
                                "account_id": account_id,
                                "deployment_id": deployment_id,
                                "error": str(exc),
                            }
                        },
                    )
                    findings.append(
                        _finding(
                            "halt_failed",
                            account_id=account_id,
                            deployment_id=deployment_id,
                            error=str(exc),
                        )
                    )
        elif not net_drift:
            # A clean pass releases a halt the reconciler itself set. The
            # helper only clears a marker it owns, so an operator's own flag
            # (or a halt on a deployment that left ACTIVE/PAUSED) is untouched.
            for deployment in deployments:
                deployment_id = str(deployment.id)
                try:
                    if await asyncio.to_thread(
                        resume_live_deployment_entries_halt, deployment_id
                    ):
                        await _audit_entries_halt(
                            "broker_reconciliation_entries_resume",
                            deployment_id,
                            account_id,
                        )
                except Exception as exc:  # except-kind: money-decision
                    resume_failures.append(deployment_id)
                    logger.error(
                        "Broker reconciliation could not release an entry halt; "
                        "entries stay halted on a clean account",
                        extra={
                            "data": {
                                "alert": "broker_reconciliation_resume_failed",
                                "account_id": account_id,
                                "deployment_id": deployment_id,
                                "error": str(exc),
                            }
                        },
                    )

        if net_drift:
            # Emitted BEFORE the per-position phase: the net floor's alert must
            # not wait behind up to a minute of report-only work.
            log = logger.error if streak >= config.consecutive_mismatches else logger.warning
            log(
                "Broker reconciliation found a mismatch"
                if streak >= config.consecutive_mismatches
                else "Broker reconciliation mismatch below pause threshold",
                extra={
                    "data": {
                        "alert": "broker_reconciliation_mismatch",
                        "account_id": account_id,
                        "consecutive_mismatches": streak,
                        "required_mismatches": config.consecutive_mismatches,
                        "entries_halted_deployment_ids": halted,
                        "summary": summary,
                        "findings": [finding.to_dict() for finding in findings],
                    }
                },
            )
        elif streak == 0 and account_id in self._reports:
            # The net floor's OWN recovery signal, on the net streak alone:
            # the report-only per-position findings below cannot gate it, or
            # an uncleared per-position finding would silence a net floor
            # that recovered (and an operator watching for the recovery of the
            # entry halt would never see it).
            logger.info(
                "Broker reconciliation recovered",
                extra={"data": {"account_id": account_id}},
            )

        # The report-only per-position phase runs AFTER the halt machine it can
        # never gate: a legacy book spending the phase's full minute must not delay
        # a net-drifting account's entry halt (and its audit trail), and with
        # accounts reconciled sequentially every later account's halt decision waits
        # behind this one.

        if adapter is None or any(
            f.kind == "broker_state_unreadable" for f in findings
        ):
            # No adapter, or the whole account was unreadable: the per-position
            # phase never ran, so nothing was verified this pass.
            # Local to THIS pass: the served flag is never read off a previous one.
            position_pass = _PositionPass([], completed=False, verified=False)
        else:
            try:
                position_pass = await self._position_findings(
                    account_id=account_id,
                    adapter=adapter,
                    snapshot=snapshot,
                    config=config,
                    pending=position_pending,
                    ledger_reads=ledger_reads,
                )
            except Exception as exc:  # except-kind: money-decision
                if self._page_due(
                    "broker_reconciliation_position_check_failed",
                    account_id,
                    POSITION_SKIP_RELOG_SECONDS,
                ):
                    logger.warning(
                        "Broker reconciliation per-position check failed",
                    extra={
                        "data": {
                            "alert": "broker_reconciliation_position_check_failed",
                            "account_id": account_id,
                            "error": str(exc),
                        }
                    },
                )
                # The check raised, so nothing was verified this pass.
                position_pass = _PositionPass(
                    [
                        _finding(
                            "position_attribution_unreadable",
                            account_id=account_id,
                            error=f"position check failed: {exc}",
                        )
                    ],
                    completed=False,
                    verified=False,
                )

        self._alert_position_findings(
            account_id,
            self._hold_fresh_positions(
                account_id, position_pass.findings, position_pass.completed
            ),
        )

        report = AccountReconciliationReport(
            account_id=account_id,
            generated_at=generated_at,
            position_check_verified=position_pass.verified,
            # `ok`'s semantics are the PR's own: per-position FINDINGS mark it,
            # a skipped per-position pass leaves it reporting the net floor.
            # The skip is served as `position_check_verified: false` and paged
            # as `broker_reconciliation_account_type_unreadable` /
            # ..._position_check_unsupported; folding the flag into `ok` is a
            # maintainer decision (it widens the served contract), not one a
            # verification pass makes against the PR's pinned scope.
            ok=(
                not net_drift
                and not position_pass.findings
                and not resume_failures
            ),
            unreadable=any(f.kind == "broker_state_unreadable" for f in findings),
            findings=tuple(findings),
            consecutive_mismatches=streak,
            required_mismatches=config.consecutive_mismatches,
            entries_halted_deployment_ids=tuple(halted),
            resume_failed_deployment_ids=tuple(resume_failures),
            position_findings=tuple(position_pass.findings),
        )
        self._reports[account_id] = report
        return report

    def _hold_fresh_positions(
        self,
        account_id: str,
        findings: list[ReconciliationFinding],
        completed: bool,
    ) -> list[ReconciliationFinding]:
        """``findings`` minus the ones whose page waits for a follow-up (#662).

        Only a ``position_without_ledger_lot`` with a believable broker open
        time younger than ``FRESH_POSITION_GRACE_SECONDS`` waits; anything
        unreadable pages now. The served report keeps every finding. A
        ``completed`` pass replaces the account's held set, so a position that
        was booked or closed is forgotten.
        """
        now = self._clock()
        mono = self._monotonic()
        due_by_id = self._fresh_position_due.setdefault(account_id, {})
        held: dict[int, ReconciliationFinding] = {}
        seen: set[int] = set()
        pageable: list[ReconciliationFinding] = []
        for finding in findings:
            position_id = _unclaimed_position_id(finding)
            if position_id is None:
                pageable.append(finding)
                continue
            seen.add(position_id)
            age = _position_age_seconds(finding.detail.get("open_ms"), now)
            if age is None or not (
                -FRESH_POSITION_CLOCK_SKEW_SECONDS
                <= age
                < FRESH_POSITION_GRACE_SECONDS
            ):
                pageable.append(finding)
                continue
            due = due_by_id.setdefault(
                position_id,
                mono
                + FRESH_POSITION_GRACE_SECONDS
                - max(age, 0.0)
                + FRESH_POSITION_RECHECK_MARGIN_SECONDS,
            )
            if mono >= due:
                pageable.append(finding)
            else:
                held[position_id] = finding
        if completed:
            for position_id in set(due_by_id) - seen:
                del due_by_id[position_id]
            self._held_position_findings[account_id] = held
        if held:
            logger.info(
                "Broker reconciliation saw a newly opened position without a "
                "ledger lot; re-checking before paging",
                extra={
                    "data": {
                        "account_id": account_id,
                        "findings": [finding.to_dict() for finding in held.values()],
                    }
                },
            )
        return pageable

    def _forget_fresh_positions(self, account_id: str) -> None:
        self._fresh_position_due.pop(account_id, None)
        self._held_position_findings.pop(account_id, None)

    def _alert_position_findings(
        self, account_id: str, position_findings: list[ReconciliationFinding]
    ) -> None:
        """Page, defer or log one account's per-position finding set."""
        if position_findings:
            # Per-position drift on a hedged book (#422): reported like a
            # mismatch but deliberately outside the streak/halt path - the
            # net-per-symbol floor alone decides entry halts. The alerting
            # cadence has three states: a CHANGED set pages - bounded to one
            # page per account per POSITION_MISMATCH_MIN_PAGE_SECONDS, so a
            # changed set inside the window (an oscillating set, the mid-pass
            # fill race) logs INFO and its page is owed to the next window
            # edge; an unchanged set
            # logs a marker-less INFO (a marker would page every pass, the
            # fatigue this shape exists to avoid) on a bounded cadence - one
            # page per POSITION_FINDING_REPAGE_SECONDS of unchanged set - so a
            # set nobody acts on cannot go quiet forever; and a clean pass
            # clears the memory so the same drift alerting again is a change.
            # The report carries the set itself on every pass.
            # The dedupe key carries only the findings' stable identity
            # fields (kind, symbol, signal/deployment/position ids, reason).
            # A per-pass-varying value - a broker price, a generated timestamp,
            # a jittering float - would flip "changed" every pass and re-fire
            # the alert at every interval, which is the fatigue this shape is
            # here to avoid; keep such values out of the finding details.
            signature = _finding_signature(position_findings)
            changed = self._position_finding_signatures.get(account_id) != signature
            self._position_finding_signatures[account_id] = signature
            loop_now = self._monotonic()
            unchanged_passes = 0 if changed else (
                self._position_finding_repeats.get(account_id, 0) + 1
            )
            self._position_finding_repeats[account_id] = unchanged_passes
            if changed:
                self._position_finding_unchanged_since[account_id] = loop_now
            re_page = (
                not changed
                and loop_now
                - self._position_finding_unchanged_since.get(account_id, loop_now)
                >= POSITION_FINDING_REPAGE_SECONDS
            )
            if re_page:
                self._position_finding_unchanged_since[account_id] = loop_now
            page_now = self._monotonic()
            paged = self._position_mismatch_paged_at.setdefault(account_id, {})
            # Entries older than the window can never rate-limit again, so
            # they are dropped on every pass: the map holds only the digests
            # paged inside the window and stays bounded however many distinct
            # sets the book produces.
            for stale_digest in [
                digest
                for digest, paged_at in paged.items()
                if page_now - paged_at >= POSITION_MISMATCH_MIN_PAGE_SECONDS
            ]:
                del paged[stale_digest]
            last_page = max(paged.values(), default=None)
            page_window_open = (
                last_page is None
                or page_now - last_page >= POSITION_MISMATCH_MIN_PAGE_SECONDS
            )
            page_owed = account_id in self._position_mismatch_page_owed
            digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]
            if (changed or re_page or page_owed) and page_window_open:
                self._position_mismatch_page_owed.discard(account_id)
                paged[digest] = page_now
                logger.error(
                    "Broker reconciliation found per-position mismatches",
                    extra={
                        "data": {
                            "alert": "broker_reconciliation_position_mismatch",
                            "account_id": account_id,
                            # The sink folds only top-level scope keys into an
                            # alert's dedup key, and a nested finding list is
                            # not one: without a digest at this level, a SECOND
                            # deployment's drift on the same account inside the
                            # sink's dedup window would be suppressed as a
                            # repeat of the first. The digest is stable (the
                            # finding set itself), so a changed set is a
                            # different key and an unchanged one is the same.
                            # The scope key under the sink's OWN constant, so a
                            # rename of ``alerts.FINDINGS_DIGEST_KEY`` cannot
                            # leave this site writing a key the sink no longer
                            # reads (the digest would stop folding into the dedup
                            # key and a second deployment's drift would be
                            # suppressed as a repeat of the first).
                            shared_alerts.FINDINGS_DIGEST_KEY: digest,
                            "findings": [
                                finding.to_dict() for finding in position_findings
                            ],
                            "findings_changed": changed,
                            "unchanged_passes": unchanged_passes,
                        }
                    },
                )
            elif changed or page_owed:
                # A new set (or a still-owed page) inside the window: the
                # report and this INFO line carry it, and the page is owed
                # to the next window edge - the per-account bound that stops
                # an oscillating set from paging every pass.
                self._position_mismatch_page_owed.add(account_id)
                logger.info(
                    "Broker reconciliation per-position findings changed "
                    "within the alert page window",
                    extra={
                        "data": {
                            "account_id": account_id,
                            "findings": [
                                finding.to_dict()
                                for finding in position_findings
                            ],
                            "findings_changed": changed,
                            "unchanged_passes": unchanged_passes,
                            "page_owed": True,
                        }
                    },
                )
            else:
                # No ``alert`` marker here, deliberately: a marker bypasses the
                # alert sink's level floor (``AlertLogHandler.emit`` drops
                # only marker-less records below the minimum level), so an
                # unchanged set carrying it would page the ops channel once
                # per pass forever - exactly the fatigue the change-detection
                # exists to prevent. The finding set stays in the served
                # report and in this INFO line.
                logger.info(
                    "Broker reconciliation per-position findings unchanged",
                    extra={
                        "data": {
                            "account_id": account_id,
                            "findings": [
                                finding.to_dict() for finding in position_findings
                            ],
                            "findings_changed": False,
                        }
                    },
                )
        else:
            # A clean pass forgets the finding memory (so the same drift pages
            # again) but NOT the verification flag: it records what the LAST
            # pass did, and a clean pass that verified the book is exactly the
            # state a reader wants to see. An account that leaves the
            # reconciliation scope forgets it with the rest. The page gate also
            # stays: clearing it here would make every per-pass marker warning
            # page on every pass, and a book that flaps (drift, clean, drift)
            # during active trading would page at every interval - exactly the
            # flood the gate stops. The signature pop already makes a
            # re-appearing set read as CHANGED. A page owed for a set that
            # resolved before the window edge is dropped with it: there is
            # nothing left to page, and a returning set re-owes on its own.
            self._position_finding_signatures.pop(account_id, None)
            self._position_finding_repeats.pop(account_id, None)
            self._position_finding_unchanged_since.pop(account_id, None)
            self._position_in_flight_passes.pop(account_id, None)
            self._position_mismatch_page_owed.discard(account_id)

    def _recheck_at(self, account_id: str) -> float:
        """When this account's held findings can be re-checked and paged."""
        due = min(
            self._fresh_position_due[account_id][position_id]
            for position_id in self._held_position_findings[account_id]
        )
        paged = self._position_mismatch_paged_at.get(account_id)
        if not paged:
            return due
        # A page that just went out would push this one to the next regular
        # pass, so the follow-up waits for the window edge instead.
        return max(
            due,
            max(paged.values())
            + POSITION_MISMATCH_MIN_PAGE_SECONDS
            + FRESH_POSITION_RECHECK_MARGIN_SECONDS,
        )

    def next_recheck_delay(self) -> float | None:
        """Seconds until the next follow-up is due, or ``None`` without one."""
        due = [
            self._recheck_at(account_id)
            for account_id, held in self._held_position_findings.items()
            if held
        ]
        return max(0.0, min(due) - self._monotonic()) if due else None

    async def recheck_fresh_positions(
        self,
        deployments: Iterable[LiveDeploymentConfig],
        adapters: Mapping[str, BaseLiveAdapter],
    ) -> None:
        """The one-off follow-up for held positions that are now due (#662).

        It reads positions and runs the per-position check only: the mismatch
        streak, the entry halt and its release, and the served report belong to
        the regular passes. It pages when a held position is still unclaimed,
        or when the check cannot verify that it is not.
        """
        deployment_list = [
            deployment
            for deployment in deployments
            if str(deployment.status or "").upper() in {"ACTIVE", "PAUSED"}
        ]
        for account_id in sorted(self._held_position_findings):
            held = self._held_position_findings.get(account_id)
            # The slack absorbs a timer that wakes a hair early.
            if not held or self._recheck_at(account_id) > self._monotonic() + 0.01:
                continue
            due_by_id = self._fresh_position_due[account_id]
            matured = {
                position_id: held.pop(position_id)
                for position_id in list(held)
                if due_by_id[position_id] <= self._monotonic() + 0.01
            }
            account_deployments = [
                deployment
                for deployment in deployment_list
                if str(deployment.account_id) == account_id
            ]
            config = effective_reconciliation_config(account_deployments, account_id)
            if config is None:
                self._forget_fresh_positions(account_id)
                continue
            findings: list[ReconciliationFinding] = []
            completed = False
            adapter = adapters.get(account_id)
            if adapter is not None:
                pending = self._position_pending_reads.setdefault(account_id, set())
                try:
                    positions = await _shielded_read(
                        adapter.get_positions(), BROKER_READ_TIMEOUT_SECONDS, pending
                    )
                    findings, completed, _ = await self._position_findings(
                        account_id=account_id,
                        adapter=adapter,
                        snapshot=BrokerStateSnapshot(positions=tuple(positions)),
                        config=config,
                        pending=pending,
                    )
                except Exception as exc:  # except-kind: money-decision
                    logger.warning(
                        "Broker reconciliation follow-up check failed",
                        extra={"data": {"account_id": account_id, "error": str(exc)}},
                    )
            if not completed:
                findings = [*matured.values(), *findings]
            pageable = self._hold_fresh_positions(account_id, findings, completed)
            # Not only the ``matured`` ones: a position held beside them can come
            # due during the read, and a row without an id cannot be matched.
            # An older set that already paged is not a change and stays quiet.
            if completed and not any(
                finding.kind == "position_without_ledger_lot" for finding in pageable
            ):
                logger.info(
                    "Broker reconciliation follow-up found no page to send",
                    extra={"data": {"account_id": account_id}},
                )
                continue
            self._alert_position_findings(account_id, pageable)

    async def wait_for_next_pass(
        self,
        interval: float,
        current_deployments: Callable[[], Iterable[LiveDeploymentConfig]],
        adapters: Mapping[str, BaseLiveAdapter],
    ) -> None:
        """Sleep until the next regular pass, running due follow-ups on the way."""
        next_pass_at = self._monotonic() + interval
        while True:
            delay = self.next_recheck_delay()
            if delay is None or self._monotonic() + delay >= next_pass_at:
                break
            await self._sleep(delay)
            try:
                await self.recheck_fresh_positions(
                    list(current_deployments()), adapters
                )
            except Exception as exc:  # except-kind: loop-survival
                logger.warning(
                    "Broker reconciliation follow-up iteration failed",
                    extra={"data": {"error": str(exc)}},
                )
                break
        await self._sleep(max(0.0, next_pass_at - self._monotonic()))

    async def reconcile_once(
        self,
        deployments: Iterable[LiveDeploymentConfig],
        adapters: Mapping[str, BaseLiveAdapter],
    ) -> dict[str, AccountReconciliationReport]:
        deployment_list = list(deployments)
        by_account: dict[str, list[LiveDeploymentConfig]] = {}
        for deployment in deployment_list:
            status = str(deployment.status or "").upper()
            if status not in {"ACTIVE", "PAUSED"}:
                continue
            by_account.setdefault(str(deployment.account_id), []).append(deployment)

        reports: dict[str, AccountReconciliationReport] = {}
        for account_id in sorted(by_account):
            account_deployments = by_account[account_id]
            config = effective_reconciliation_config(account_deployments, account_id)
            if config is None:
                # Every deployment on the account opted out of reconciliation:
                # the streak and the served report go, and so does the alert
                # memory, or re-enabling the setting later would compare the
                # first drifted pass of the fresh configuration against a stale
                # signature and log a marker-less INFO instead of paging.
                self._streaks.pop(account_id, None)
                self._reports.pop(account_id, None)
                self._position_finding_signatures.pop(account_id, None)
                self._position_finding_repeats.pop(account_id, None)
                self._position_finding_unchanged_since.pop(account_id, None)
                for seen in self._alert_paged_at.values():
                    seen.pop(account_id, None)
                self._position_mismatch_paged_at.pop(account_id, None)
                self._position_mismatch_page_owed.discard(account_id)
                self._position_in_flight_passes.pop(account_id, None)
                self._position_account_hedged.pop(account_id, None)
                self._forget_fresh_positions(account_id)
                for reads in (self._pending_reads, self._position_pending_reads):
                    if all(task.done() for task in reads.get(account_id, ())):
                        reads.pop(account_id, None)
                continue
            report = await self.reconcile_account(
                account_id=account_id,
                deployments=account_deployments,
                adapter=adapters.get(account_id),
                config=config,
            )
            reports[account_id] = report
        # Accounts no longer reconciled (deployments deleted, stopped, or moved)
        # must not keep a streak or a served report: a recreated deployment
        # would otherwise inherit the old account's mismatch count. The
        # in-flight read sets follow only once their reads have finished - a
        # set holding a still-running read is the anti-stacking guard for that
        # account's executor pool, and dropping it while a hung read is alive
        # would let a recreated deployment stack another pass onto the same
        # starved pool. An emptied set (reads finished, tasks discarded
        # themselves) is popped on this same pass.
        for account_id in [a for a in self._streaks if a not in by_account]:
            self._streaks.pop(account_id, None)
        for account_id in [a for a in self._reports if a not in by_account]:
            self._reports.pop(account_id, None)
        for account_id in [a for a in self._fresh_position_due if a not in by_account]:
            self._forget_fresh_positions(account_id)
        for reads in (self._pending_reads, self._position_pending_reads):
            for account_id in [
                a
                for a in reads
                if a not in by_account and all(task.done() for task in reads[a])
            ]:
                reads.pop(account_id, None)
        for account_id in [
            a
            for a in self._position_finding_signatures
            if a not in by_account
        ]:
            # A recreated deployment on the same account id must not inherit
            # the remembering set: the first drifted pass of a fresh account
            # has to read as a CHANGE, or its ERROR alert would never fire.
            self._position_finding_signatures.pop(account_id, None)
            self._position_finding_repeats.pop(account_id, None)
            self._position_finding_unchanged_since.pop(account_id, None)
            # Whatever the account's last event was - a drift page, a skip
            # warning, nothing at all - its page-gate entries leave with it, so
            # a recreated deployment on the same id cannot inherit a muted
            # first warning, and the gate cannot grow with account churn.
            for seen in self._alert_paged_at.values():
                seen.pop(account_id, None)
            self._position_mismatch_paged_at.pop(account_id, None)
            self._position_mismatch_page_owed.discard(account_id)
            self._position_in_flight_passes.pop(account_id, None)
            self._position_account_hedged.pop(account_id, None)
        self.write_report()
        return reports

    def _page_due(
        self, marker: str, account_id: str, min_gap_seconds: float
    ) -> bool:
        """Whether a marker-bearing warning may page for this account now.

        An ``alert`` marker bypasses the alert sink's level floor
        (``AlertLogHandler.emit``), so a per-pass marker is a flood unless the
        caller gates it: this records the page and answers whether the marker's
        minimum gap (the negative-cache window it reports) has passed.
        """
        by_account = self._alert_paged_at.setdefault(marker, {})
        now = self._monotonic()
        last = by_account.get(account_id)
        if last is not None and now - last < min_gap_seconds:
            return False
        by_account[account_id] = now
        return True

    def next_interval_seconds(self, deployments: Iterable[LiveDeploymentConfig]) -> int:
        deployment_list = list(deployments)
        intervals = [
            config.interval_seconds
            for deployment in deployment_list
            if str(deployment.status or "").upper() in {"ACTIVE", "PAUSED"}
            for config in [reconciliation_config_for_deployment(deployment)]
            if config.enabled
        ]
        if not intervals:
            return DEFAULT_RECONCILIATION_INTERVAL_SECONDS
        return min(intervals)


async def run_broker_reconciliation_loop(
    active_adapters: Mapping[str, BaseLiveAdapter],
    current_deployments: Callable[[], Iterable[LiveDeploymentConfig]],
    *,
    manager: BrokerReconciliationManager | None = None,
    deployments_ready: asyncio.Event | None = None,
) -> None:
    """Scheduled pass driver; interval comes from deployment settings (#303).

    ``deployments_ready`` gates the first pass on the daemon's initial
    deployment sync: reconciling an empty snapshot would write an empty report
    and wait a full interval before the real accounts are ever checked.
    """
    manager = manager or BrokerReconciliationManager()
    if deployments_ready is not None:
        await deployments_ready.wait()
    while True:
        try:
            deployments = list(current_deployments())
            await manager.reconcile_once(deployments, active_adapters)
            interval = manager.next_interval_seconds(deployments)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: loop-survival
            data = {"error": str(exc)}
            # Not tied to one account: the pass died before or between them.
            if manager._page_due(ITERATION_FAILED_ALERT, "", ITERATION_FAILED_PAGE_GAP_SECONDS):
                data["alert"] = ITERATION_FAILED_ALERT
            logger.warning("Broker reconciliation iteration failed", extra={"data": data})
            interval = DEFAULT_RECONCILIATION_INTERVAL_SECONDS
        await manager.wait_for_next_pass(
            interval, current_deployments, active_adapters
        )


def load_reconciliation_report(path: Path | None = None) -> dict[str, Any]:
    """Read the latest report for the read-only API; absent file is an empty report."""
    report_path = path or default_reconciliation_report_path()
    try:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"generated_at": None, "accounts": {}}
    except (OSError, json.JSONDecodeError) as exc:
        return {"generated_at": None, "accounts": {}, "error": str(exc)}
    return payload if isinstance(payload, dict) else {"generated_at": None, "accounts": {}}


def refresh_deployments_from_db() -> list[LiveDeploymentConfig]:
    """Helper for tests/tools that need the same deployment list the daemon uses."""
    return list_live_deployments()
