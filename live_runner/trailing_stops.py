"""Live trailing stops (issue #167).

For every open broker position that was opened by a signal carrying a
``percent`` trailing config, the protective stop is recomputed on each newly
closed bar of the deployment's signal timeframe and the broker-side stop order
is amended.

Design, in the order the guarantees depend on each other:

* **One arithmetic.** The new stop comes from
  ``RiskEngine.apply_trailing_stop`` — the same call the replay backtest makes
  per bar close — so backtest and live trail identically on the same closes
  (up to the broker's price tick, which is rounded away from the market).
* **No trailing state of its own that matters.** The current stop is read from
  the broker on every pass and the trailing config from the persisted entry
  signal (``live_signals.metadata``). A restarted daemon therefore continues
  from the broker's stop, and because the engine only ever moves a stop in the
  favourable direction, no stop can move backwards — before or after a restart.
  What lives in memory (last processed bar, retry backoff) is an optimisation
  and is dropped when the position is gone.
* **The old stop stays until the new one is confirmed.** Only adapters that
  declare ``supports_stop_amendment`` (atomic amend/replace) are trailed. A
  refused or failed amendment is logged, reported to Sentry and retried with
  backoff; the previous broker-side stop is untouched meanwhile.
* **A stop is never sent at or beyond the latest close.** A long's stop sits
  below the last close and a short's above it; at or beyond it the order is not
  a stop but an immediate fill (or a broker refusal). A catch-up replays every
  close it skipped, so a peak the market has since fallen through would trail
  the stop exactly there: the amendment goes to the last trailed level that
  stays clear of the last close, and the closes it stops at stay unprocessed
  (replayed on the next pass) instead of being applied to a stop that would
  cross. A stop the broker already holds on the wrong side of the market is
  left alone.
* **Trigger.** Work happens once per closed bar: an account is visited when a
  bar boundary of its fastest ACTIVE deployment timeframe has passed (or a
  retry is due). Between boundaries the loop only compares timestamps — no
  broker or database I/O.

Scope limits (deliberate, documented in ``docs/live-deploy-runbook.md``):

* Only ACTIVE deployments are trailed. PAUSED leaves orders untouched and
  STOPPED flattens; in both cases the stop stays at its last broker level.
* A position is attributed to the newest *filled entry* signal for its symbol
  among the account's ACTIVE deployments. Exactly one amendable protective
  stop per symbol is required; anything else is reported and left alone.
* A stop that covers more than the position still holds — a bracket stop leg
  left at the entry's quantity by a partially filled take-profit leg — is
  resized to the held quantity first, where the adapter declares
  ``supports_protective_stop_resize`` (Alpaca: cancel and re-place, because a
  quantity replace on a bracket or OCO leg is refused), and trailed from the
  next pass on. Until a resize goes through, the stop is left untrailed (#258).
"""
from __future__ import annotations

import asyncio
import contextlib
import math
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple

import pandas as pd

from live_runner.base_adapter import (
    BaseLiveAdapter,
    ProtectiveStop,
    adapter_implements,
    protective_stop_is_oversized,
)
from live_runner.ledger.store import find_latest_filled_live_entry_signals
from live_runner.shutdown import BrokerMutationGate
from live_runner.signal_sources.execution_timing import timeframe_seconds
from risk import RiskEngine, TradeSignal
from shared.logging import get_logger
from shared.models import LiveDeploymentConfig
from shared.money import is_bool_value
from shared.sentry import capture_exception, capture_message
from shared.trailing import (
    REMOVED_TRAILING_MODES,
    TRAILING_MODE_NONE,
    TRAILING_SL_CONFIG_METADATA_KEY,
    live_supported_trailing_modes,
    live_trailing_timeframes,
    normalize_trailing_mode,
    validate_live_trailing_timeframe,
    validate_trailing_sl_config,
)

logger = get_logger("live-runner")

#: How often the loop wakes to compare timestamps. Not a polling rate for the
#: broker: I/O only happens when a bar boundary has passed or a retry is due.
TRAILING_TICK_SECONDS = 15
#: Bars requested per pass. Bounds how far back a restarted daemon can catch
#: up on missed closes; older peaks are already reflected in the broker stop
#: or are lost conservatively (the stop is then lower, never higher/backwards).
TRAILING_BAR_LOOKBACK = 50
#: Retry backoff after a failed pass or a bar that is not published yet.
TRAILING_RETRY_INITIAL_SECONDS = 15.0
TRAILING_RETRY_MAX_SECONDS = 300.0
#: A failure that keeps repeating for one position (a pyramided bracket, a
#: malformed stored config, an unusable bar, a long data outage) is not
#: transient. Once failures have lasted this long WITHOUT a single success
#: (measured from the first of the consecutive failures, so the pass rate of a
#: fast timeframe does not shorten it) the position is given up on: one CRITICAL
#: alert and no more retries or alerts. The broker-side stop stays in force.
TRAILING_GIVE_UP_AFTER_SECONDS = 40 * 60
#: A given-up position is still probed this often (no alert): the first pass
#: that succeeds resumes trailing and logs INFO. Failures that no retry can fix
#: (an unservable timeframe, a missing capability) are not probed.
TRAILING_GIVEN_UP_PROBE_SECONDS = 15 * 60
#: How long after a bar boundary a not-yet-published bar is treated as "late"
#: and retried with backoff (capped at one bar). Beyond it the feed is closed
#: (night, weekend, holiday), not late: the pass waits for the next boundary
#: instead of hammering the broker every few minutes.
TRAILING_BAR_GRACE_SECONDS = 900
EntrySignalLoader = Callable[[list[str], list[str]], dict[str, dict[str, Any]]]


def adapter_live_trailing_modes(
    adapter: BaseLiveAdapter | None,
) -> frozenset[str]:
    """Trailing modes the live path executes through this adapter instance.

    The per-broker table in ``shared.trailing`` AND the adapter's own
    ``supports_stop_amendment`` capability must both allow a mode. ``None``, an
    unknown broker, a missing flag or a flag that is not literally ``True``
    all resolve to mode ``none`` only.
    """
    if adapter is None:
        return live_supported_trailing_modes(None, supports_stop_amendment=False)
    try:
        broker = adapter.broker_name
        can_amend = adapter.supports_stop_amendment is True
    except Exception:  # except-kind: money-decision
        return live_supported_trailing_modes(None, supports_stop_amendment=False)
    return live_supported_trailing_modes(broker, supports_stop_amendment=can_amend)


def adapter_live_trailing_timeframes(
    adapter: BaseLiveAdapter | None,
) -> frozenset[str]:
    """Signal timeframes the live path can trail on through this adapter instance.

    The per-broker table in ``shared.trailing`` AND the adapter's own market-data
    capability must both allow a timeframe; anything unknown resolves to none.
    """
    if adapter is None:
        return frozenset()
    try:
        timeframes = live_trailing_timeframes(adapter.broker_name)
        timeframes = frozenset(
            item
            for item in timeframes
            if adapter.supports_market_data_timeframe(item)
        )
    except Exception:  # except-kind: money-decision
        return frozenset()
    return timeframes


def validate_adapter_trailing_timeframe(
    trailing_cfg: Any, timeframe: Any, *, adapter: Any, context: str
) -> None:
    """#150: refuse an entry whose trailing cannot run on its timeframe (never trade untrailed)."""
    if not isinstance(trailing_cfg, Mapping):
        return
    validate_live_trailing_timeframe(
        trailing_cfg.get("mode"),
        timeframe,
        supported_timeframes=adapter_live_trailing_timeframes(adapter),
        context=context,
    )


@dataclass
class _Outage:
    """A run of consecutive failures and whether it has been given up on."""

    failures: int = 0
    first_failure_at: datetime | None = None
    #: Given up on (see ``TRAILING_GIVE_UP_AFTER_SECONDS``); probed, not retried.
    given_up: bool = False
    #: No retry can fix it: never probed.
    permanent: bool = False
    next_probe_at: datetime | None = None

    def probe_blocked(self, moment: datetime) -> bool:
        if not self.given_up:
            return False
        return self.permanent or self.next_probe_at is None or moment < self.next_probe_at


#: Resizes of an oversized stop for one unchanged position quantity before the
#: trail pauses and reports instead (#258).
_MAX_RESIZES_PER_QTY = 3


class _ClosedBars(NamedTuple):
    """``_new_closed_bars`` result: usable ``(open_time, close)`` bars plus
    the ``(open_time, raw_close)`` pairs skipped as unusable (#601)."""

    bars: list[tuple[datetime, float]]
    unusable: list[tuple[datetime, Any]]


@dataclass
class _Trail:
    """In-memory progress of one trailed position. Safe to lose."""

    signal_id: str
    last_bar_time: datetime | None = None
    outage: _Outage = field(default_factory=_Outage)
    #: Whether the pause on a stop covering more than the position holds was
    #: reported and still lasts (#258). Losing it costs one repeated report at most.
    stop_qty_oversized: bool = False
    #: Position quantity the last resizes were for and how many ran in a row
    #: without the broker then reporting a matching stop.
    resized_for_qty: float | None = None
    resizes_in_a_row: int = 0
    #: Open times of unusable-close bars already reported, so a bad bar that
    #: stays the newest closed bar does not warn on every pass (#601).
    #: Bounded: a stuck trail must not grow it without limit.
    reported_unusable_bars: deque[datetime] = field(
        default_factory=lambda: deque(maxlen=256)
    )

    @property
    def consecutive_failures(self) -> int:
        return self.outage.failures


@dataclass
class _AccountSchedule:
    last_slot: int | None = None
    retry_at: datetime | None = None
    retry_delay: float = TRAILING_RETRY_INITIAL_SECONDS
    #: Failures of the account-wide stop listing, counted once per account.
    stops_outage: _Outage = field(default_factory=_Outage)


class _TrailingFailure(Exception):
    """A pass over one position could not complete; it is surfaced and retried.

    ``permanent`` marks a failure no retry can fix (a configuration the adapter
    can never serve): the position is given up on at once.
    """

    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


def _normalize_symbol(value: object) -> str:
    return str(value or "").strip().upper()


def _signal_timeframe(deployment: LiveDeploymentConfig) -> str:
    """The deployment's own signal timeframe, resolved by the model."""
    return deployment.signal_timeframe


def _position_qty(position: Mapping[str, Any]) -> float:
    if position.get("qty_unparseable"):
        raise _TrailingFailure(
            f"broker position qty is unparseable ({position.get('qty_raw')!r})"
        )
    # (#601) ``float(True)`` is ``1.0`` — a boolean broker quantity used to pass
    # the finite check and size trailing decisions on a fabricated 1.0.
    if is_bool_value(position.get("qty")):
        raise _TrailingFailure(
            f"broker position qty is a boolean ({position.get('qty')!r})"
        )
    try:
        qty = float(position.get("qty") or 0.0)
    except (TypeError, ValueError) as exc:
        raise _TrailingFailure(
            f"broker position qty is unparseable ({position.get('qty')!r})"
        ) from exc
    if not math.isfinite(qty):
        raise _TrailingFailure(f"broker position qty is not finite ({qty!r})")
    return qty


_RETRY_MESSAGE = (
    "Live trailing stop could not be updated; the previous broker-side stop stays in "
    "force and the update is retried"
)


class LiveTrailingStopManager:
    """Trails broker-side stops for the open positions of the given adapters."""

    def __init__(
        self,
        *,
        load_entry_signals: EntrySignalLoader = find_latest_filled_live_entry_signals,
        risk_engine: RiskEngine | None = None,
        mutation_gate: BrokerMutationGate | None = None,
    ) -> None:
        self._load_entry_signals = load_entry_signals
        self._risk_engine = risk_engine or RiskEngine()
        self._mutation_gate = mutation_gate
        self._trails: dict[tuple[str, str], _Trail] = {}
        self._schedules: dict[str, _AccountSchedule] = {}

    # ── introspection (tests, diagnostics) ───────────────────────────────

    def tracked_positions(self) -> set[tuple[str, str]]:
        """``(account_id, SYMBOL)`` pairs with in-memory trailing progress."""
        return set(self._trails)

    # ── scheduling ───────────────────────────────────────────────────────

    async def run_once(
        self,
        adapters: Mapping[str, BaseLiveAdapter],
        deployments: Iterable[LiveDeploymentConfig],
        *,
        now: datetime | None = None,
    ) -> None:
        """Visit every account whose next closed bar (or retry) is due.

        ``adapters`` must already be filtered to adapters that are allowed to
        trade (connected, demo/paper); this method additionally requires the
        stop-amendment capability.
        """
        moment = now or datetime.now(timezone.utc)
        active_by_account: dict[str, list[LiveDeploymentConfig]] = {}
        for deployment in deployments:
            if str(deployment.status or "").strip().upper() == "ACTIVE":
                active_by_account.setdefault(deployment.account_id, []).append(deployment)

        eligible = {
            account_id: adapter
            for account_id, adapter in adapters.items()
            if account_id in active_by_account
            and adapter.supports_stop_amendment is True
        }
        # Accounts that left the eligible set keep no state: their positions
        # are no longer ours to trail, and a later return starts from the
        # broker's stop anyway.
        for account_id in set(self._schedules) - set(eligible):
            self._forget_account(account_id)

        for account_id, adapter in eligible.items():
            account_deployments = active_by_account[account_id]
            schedule = self._schedules.setdefault(account_id, _AccountSchedule())
            if not self._is_due(schedule, account_deployments, moment):
                continue
            try:
                needs_retry = await self._trail_account(
                    account_id, adapter, account_deployments, moment
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # except-kind: money-decision
                self._surface(
                    "Live trailing-stop pass failed for account; broker-side stops are unchanged",
                    exc,
                    {"account_id": account_id, "adapter": type(adapter).__name__},
                )
                needs_retry = True
            self._schedule_retry(schedule, needs_retry, moment)

    @staticmethod
    def _schedule_retry(schedule: _AccountSchedule, needs_retry: bool, moment: datetime) -> None:
        if needs_retry:
            schedule.retry_at = moment + timedelta(seconds=schedule.retry_delay)
            schedule.retry_delay = min(schedule.retry_delay * 2.0, TRAILING_RETRY_MAX_SECONDS)
        else:
            schedule.retry_at = None
            schedule.retry_delay = TRAILING_RETRY_INITIAL_SECONDS

    @staticmethod
    def _is_due(
        schedule: _AccountSchedule,
        deployments: list[LiveDeploymentConfig],
        moment: datetime,
    ) -> bool:
        seconds = []
        for item in deployments:
            try:
                value = timeframe_seconds(_signal_timeframe(item))
            except ValueError:
                # Unrecognised or variable-duration timeframe: it
                # contributes no bar length here, and the per-position
                # pass reports it as a permanent failure rather than
                # letting the ``<n><unit>`` grammar size the schedule on
                # a fabricated bar (#488).
                continue
            if value:
                seconds.append(value)
        # A deployment without a usable timeframe still has to be visited so
        # the problem is reported per position; a minute is the fallback pace.
        slot_seconds = min(seconds) if seconds else 60
        slot = int(moment.timestamp() // slot_seconds)
        due = schedule.last_slot != slot or (
            schedule.retry_at is not None and moment >= schedule.retry_at
        )
        if due:
            schedule.last_slot = slot
        return due

    def _forget_account(self, account_id: str) -> None:
        self._schedules.pop(account_id, None)
        for key in [key for key in self._trails if key[0] == account_id]:
            del self._trails[key]

    # ── one account ──────────────────────────────────────────────────────

    async def _trail_account(
        self,
        account_id: str,
        adapter: BaseLiveAdapter,
        deployments: list[LiveDeploymentConfig],
        moment: datetime,
    ) -> bool:
        positions = await self._read_positions(adapter)

        # Cleanup: a position that is gone (stop/TP hit, exit signal, manual
        # close) has nothing left to trail.
        for key in [k for k in self._trails if k[0] == account_id and k[1] not in positions]:
            del self._trails[key]
        if not positions:
            return False

        deployments_by_id = {str(item.id): item for item in deployments}
        entry_signals = await asyncio.to_thread(
            self._load_entry_signals, sorted(deployments_by_id), sorted(positions)
        )

        needs_retry = False
        stops: list[ProtectiveStop] | None = None
        stops_unavailable = False
        for symbol, position in positions.items():
            key = (account_id, symbol)
            entry = entry_signals.get(symbol)
            if self._is_given_up(key, entry, moment):
                continue
            context = {
                "account_id": account_id,
                "symbol": symbol,
                "adapter": type(adapter).__name__,
                "signal_id": (entry or {}).get("signal_id"),
                "deployment_id": (entry or {}).get("deployment_id"),
            }
            try:
                trailing_cfg = self._trailing_config(adapter, entry, position, context)
                if trailing_cfg is None or entry is None:
                    self._trails.pop(key, None)
                    continue
                if stops is None and not stops_unavailable:
                    # One account-wide read shared by every position: a failure
                    # is one failure of the account, not one per position.
                    stops, wants_retry = await self._read_stops(
                        account_id, adapter, moment, context
                    )
                    stops_unavailable = stops is None
                    needs_retry |= wants_retry
                if stops is None:
                    continue
                needs_retry |= await self._trail_position(
                    key=key,
                    adapter=adapter,
                    deployment=deployments_by_id[entry["deployment_id"]],
                    entry=entry,
                    trailing_cfg=trailing_cfg,
                    position=position,
                    stops=stops,
                    moment=moment,
                    context=context,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # except-kind: money-decision
                needs_retry |= self._record_failure(key, entry, exc, context, moment)
        return needs_retry

    async def _amend_stop(
        self, adapter: BaseLiveAdapter, current: ProtectiveStop, target: float
    ) -> ProtectiveStop | None:
        """Amend the broker-side stop under the shutdown drain guard.

        ``None`` means the daemon refused to start this mutation because it is
        shutting down; the caller then leaves the bars unprocessed. An amendment
        that was allowed to start is registered on the shutdown ledger, so the
        shutdown drain waits for it rather than cancelling a request whose
        broker outcome is unknown.
        """
        if self._mutation_gate is None:
            return await adapter.amend_protective_stop(current, target)
        async with self._mutation_gate() as may_mutate:
            if not may_mutate:
                return None
            return await adapter.amend_protective_stop(current, target)

    @staticmethod
    async def _read_positions(adapter: BaseLiveAdapter) -> dict[str, Mapping[str, Any]]:
        try:
            rows = await adapter.get_positions()
        except NotImplementedError:
            raise _TrailingFailure(
                f"{type(adapter).__name__} cannot report positions to trail"
            ) from None
        positions: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            symbol = _normalize_symbol(row.get("symbol"))
            if symbol:
                positions[symbol] = row
        return positions

    def _is_given_up(
        self, key: tuple[str, str], entry: Mapping[str, Any] | None, moment: datetime
    ) -> bool:
        """Whether this pass leaves a given-up position alone (no probe due)."""
        trail = self._trails.get(key)
        return (
            trail is not None
            and entry is not None
            and trail.signal_id == str(entry["signal_id"])
            and trail.outage.probe_blocked(moment)
        )

    async def _read_stops(
        self,
        account_id: str,
        adapter: BaseLiveAdapter,
        moment: datetime,
        context: Mapping[str, Any],
    ) -> tuple[list[ProtectiveStop] | None, bool]:
        """The account's protective stops, or ``None`` when unavailable this pass."""
        outage = self._schedules[account_id].stops_outage
        if outage.probe_blocked(moment):
            return None, False
        account_context = {
            "account_id": account_id,
            "adapter": type(adapter).__name__,
            "scope": "account protective-stop listing",
        }
        try:
            stops = list(await adapter.list_protective_stops())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: money-decision
            return None, self._record_outage(outage, exc, account_context, moment)
        self._resume(outage, account_context)
        return stops, False

    @staticmethod
    def _resume(outage: _Outage, context: Mapping[str, Any]) -> None:
        """A pass succeeded: end the failure run; say so if it had been given up on."""
        if outage.given_up:
            logger.info(
                "Live trailing stop resumed after a given-up failure recovered",
                extra={"data": dict(context)},
            )
        outage.failures = 0
        outage.first_failure_at = None
        outage.given_up = False
        outage.permanent = False
        outage.next_probe_at = None

    def _record_outage(
        self,
        outage: _Outage,
        exc: BaseException,
        context: dict[str, Any],
        moment: datetime,
        *,
        permanent: bool = False,
    ) -> bool:
        """Count one failed pass; returns whether an early retry is wanted.

        Give-up is based on the time since the first of the consecutive failures,
        never on the number of passes: a 1m deployment visits every minute and
        would otherwise give up in a fraction of the outage the limit is meant to
        ride out. A given-up outage is probed at a low rate and stays quiet.
        """
        if outage.given_up:
            outage.next_probe_at = moment + timedelta(seconds=TRAILING_GIVEN_UP_PROBE_SECONDS)
            logger.warning(
                "Live trailing stop probe still failing; staying given up",
                extra={"data": {**context, "error": repr(exc)}},
            )
            return False
        if outage.first_failure_at is None:
            outage.first_failure_at = moment
        outage.failures += 1
        context["consecutive_failures"] = outage.failures
        elapsed = (moment - outage.first_failure_at).total_seconds()
        if permanent or elapsed >= TRAILING_GIVE_UP_AFTER_SECONDS:
            outage.given_up = True
            outage.permanent = permanent
            outage.next_probe_at = moment + timedelta(seconds=TRAILING_GIVEN_UP_PROBE_SECONDS)
            self._surface(
                "Live trailing stop given up on for this position; the broker-side stop "
                "stays at its last level and is no longer amended"
                + (
                    " or retried until the position or its entry signal changes"
                    if permanent
                    else f" until a probe (every {TRAILING_GIVEN_UP_PROBE_SECONDS // 60} min) "
                    "succeeds or the position or its entry signal changes"
                ),
                exc,
                context,
                critical=True,
            )
            return False
        self._surface(_RETRY_MESSAGE, exc, context)
        return True

    def _record_failure(
        self,
        key: tuple[str, str],
        entry: Mapping[str, Any] | None,
        exc: BaseException,
        context: dict[str, Any],
        moment: datetime,
    ) -> bool:
        """Surface one failed pass; returns whether an early retry is wanted."""
        trail = self._trails.get(key)
        if entry is not None and (trail is None or trail.signal_id != str(entry["signal_id"])):
            trail = _Trail(signal_id=str(entry["signal_id"]))
            self._trails[key] = trail
        if trail is None:
            self._surface(_RETRY_MESSAGE, exc, context)
            return True
        permanent = isinstance(exc, _TrailingFailure) and exc.permanent
        return self._record_outage(trail.outage, exc, context, moment, permanent=permanent)

    def _trailing_config(
        self,
        adapter: BaseLiveAdapter,
        entry: Mapping[str, Any] | None,
        position: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """The trailing config to execute for this position, or ``None``.

        ``None`` means "nothing to trail": no platform entry signal, an entry
        that asked for no trailing, a flat row, or a position on the other
        side than the entry (not the position this signal opened).
        """
        if entry is None:
            return None
        trailing_cfg = (entry.get("metadata") or {}).get(TRAILING_SL_CONFIG_METADATA_KEY)
        # A persisted entry signal can still name a removed mode (e.g. a
        # position opened before the workflow was deleted): the order is
        # already at the broker, so there is nothing left to refuse — the
        # position simply has no trailing, exactly as the removed
        # ``supertrend_flip`` skip did on main. New signals naming a removed
        # mode are still refused at submission and validation.
        if isinstance(trailing_cfg, Mapping) and normalize_trailing_mode(
            trailing_cfg.get("mode")
        ) in REMOVED_TRAILING_MODES:
            return None
        # A persisted signal whose mode this adapter cannot execute should
        # have been refused at submission; if one exists it is reported, never
        # silently skipped.
        mode = validate_trailing_sl_config(
            trailing_cfg,
            supported=adapter_live_trailing_modes(adapter),
            context=f"live trailing for {context.get('symbol')} (signal {entry.get('signal_id')})",
        )
        if mode is None or mode == TRAILING_MODE_NONE:
            return None
        qty = _position_qty(position)
        if math.isclose(qty, 0.0, rel_tol=0.0, abs_tol=1e-12):
            return None
        action = entry.get("action")
        if action not in ("buy", "sell"):
            raise _TrailingFailure(
                f"entry signal action {action!r} is neither 'buy' nor 'sell'; "
                "cannot tell which side to trail"
            )
        if (action == "buy") != (qty > 0):
            return None
        # ``validate_trailing_sl_config`` returns ``None`` for a ``None`` config
        # and raises for anything that is not a mapping, so reaching here means
        # ``trailing_cfg`` is a validated dict; mypy cannot follow that guard.
        return dict(trailing_cfg)  # type: ignore[arg-type]

    # ── one position ─────────────────────────────────────────────────────

    async def _trail_position(
        self,
        *,
        key: tuple[str, str],
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        entry: Mapping[str, Any],
        trailing_cfg: dict[str, Any],
        position: Mapping[str, Any],
        stops: list[ProtectiveStop],
        moment: datetime,
        context: dict[str, Any],
    ) -> bool:
        """Trail one position. Returns whether an early retry is wanted."""
        symbol = key[1]
        signal_id = str(entry["signal_id"])
        trail = self._trails.get(key)
        if trail is None or trail.signal_id != signal_id:
            trail = _Trail(signal_id=signal_id)
            self._trails[key] = trail

        timeframe = _signal_timeframe(deployment)
        try:
            bar_seconds = timeframe_seconds(timeframe)
        except ValueError as exc:
            raise _TrailingFailure(
                f"deployment timeframe {timeframe!r} is not a recognised "
                "execution timeframe",
                permanent=True,
            ) from exc
        if not bar_seconds:
            raise _TrailingFailure(
                f"deployment timeframe {timeframe!r} has no bar length to trail on",
                permanent=True,
            )

        action = "buy" if entry.get("action") == "buy" else "sell"
        reducing_side = "sell" if action == "buy" else "buy"
        current = self._single_stop(stops, symbol, reducing_side)
        context["stop_order_id"] = current.order_id
        context["current_stop"] = current.stop_price
        if self._stop_is_oversized(current, position):
            # #258: the stop covers more than the position holds. Its price is
            # never moved as it is: the trail would keep amending a stop that
            # cannot sell the position it protects. An adapter that can resize
            # it does so first (Alpaca: cancel and re-place over the held
            # quantity - a qty replace is refused on advanced orders); a
            # resize that went through asks for an early retry, which trails
            # the resized stop. Otherwise the stop is left as the broker has
            # it and the trail pauses. No bar is consumed either way, so the
            # trail catches up on every close it skipped once the stop matches
            # the position. The pass itself did work - the broker's positions
            # and stops were read - so it ends a failure run like any other
            # successful pass. Skipping that would let a run recorded before
            # the pause survive into the resumed trail, where the first
            # failure after the resize is measured against a first failure
            # from hours earlier and gives the position up on the spot (and a
            # given-up outage would stay given up through a pause).
            held = abs(_position_qty(position))
            if trail.resized_for_qty != held:
                trail.resized_for_qty = held
                trail.resizes_in_a_row = 0
            # Every resize is a cancel and a moment without a stop. One that
            # keeps "succeeding" while the broker still reports the stop as
            # oversized must end in the reported pause, not in a loop.
            resized: bool | None = False
            if trail.resizes_in_a_row < _MAX_RESIZES_PER_QTY:
                resized = await self._resize_stop(adapter, current)
            if resized is None:
                # Shutting down: the resize was refused before it started.
                logger.warning(
                    "Protective-stop resize refused during shutdown; the "
                    "broker-side stop stays as it is and the resize is retried",
                    extra={"data": dict(context)},
                )
                return True
            if resized:
                logger.info(
                    "Resized an oversized live protective stop to the quantity "
                    "held; the trail continues on the resized stop",
                    extra={
                        "data": {
                            **context,
                            "stop_qty": current.qty,
                            "position_qty": abs(_position_qty(position)),
                        }
                    },
                )
                trail.resizes_in_a_row += 1
                trail.stop_qty_oversized = False
                self._resume(trail.outage, context)
                return True
            self._report_oversized_transition(trail, current, position, context)
            self._resume(trail.outage, context)
            return False
        trail.stop_qty_oversized = False
        trail.resized_for_qty = None

        get_market_data = self._market_data_source(adapter, timeframe)
        frame = await get_market_data(symbol, timeframe=timeframe, limit=TRAILING_BAR_LOOKBACK)
        closed = self._new_closed_bars(
            frame,
            bar_length=timedelta(seconds=bar_seconds),
            moment=moment,
            entered_at=entry["timestamp"],
            after=trail.last_bar_time,
        )
        bars = closed.bars
        for bar_open_time, raw_close in closed.unusable:
            if bar_open_time in trail.reported_unusable_bars:
                continue
            trail.reported_unusable_bars.append(bar_open_time)
            logger.warning(
                "Live trailing stop skipping a bar with an unusable close; "
                "the trail continues on the remaining bars",
                extra={
                    "data": {
                        **context,
                        "bar_open": bar_open_time.isoformat(),
                        "close_raw": repr(raw_close),
                    }
                },
            )
        if closed.unusable and (
            not bars or closed.unusable[-1][0] > bars[-1][0]
        ):
            # The NEWEST closed bar is unusable: trailing on the older bars
            # would gate the "never amend at or beyond the last close"
            # check with a stale close the broker can refuse or fill at
            # market — fail the pass so the outage path counts it and the
            # next tick retries with fresh data (pre-mortem on #601).
            raise _TrailingFailure(
                f"{len(closed.unusable)} closed bar(s) had unusable closes"
            )
        newest_seen = bars[-1][0] if bars else trail.last_bar_time
        awaiting_bar = self._is_awaiting_bar(newest_seen, moment, bar_seconds)
        if not bars:
            # The data was served: a failure run (and a give-up) is over.
            self._resume(trail.outage, context)
            return awaiting_bar

        levels = self._trail_levels(
            adapter=adapter,
            action=action,
            symbol=symbol,
            timeframe=timeframe,
            trailing_cfg=trailing_cfg,
            position=position,
            current=current,
            bars=bars,
        )
        # The catch-up after a pause replays every close it skipped, so the
        # trail can reach a level the market has already traded through: a peak
        # earlier in the pause and a fall since leaves the trailed stop above the
        # last close for a long (below for a short). Such a stop is not a stop -
        # the broker refuses it (and the retry loop would end in give-up) or it
        # fills at the market on the spot - so an amendment is never sent at or
        # beyond the last close. ``_amendable_level`` picks the last level that
        # stays clear of it; the bars after it are left unprocessed rather than
        # applied to a stop that would cross.
        target, applied = self._amendable_level(
            levels, last_close=bars[-1][1], reducing_side=reducing_side
        )
        if target is None:
            context["last_close"] = bars[-1][1]
            logger.warning(
                "Live trailing stop would sit at or beyond the latest close; "
                "no amendment is sent and the bars stay unprocessed",
                extra={"data": {**context, "unprocessed_bars": len(bars)}},
            )
            self._resume(trail.outage, context)
            return awaiting_bar
        improves = (
            target > current.stop_price if reducing_side == "sell" else target < current.stop_price
        )
        if improves:
            context["target_stop"] = target
            amended = await self._amend_stop(adapter, current, target)
            if amended is None:
                # The daemon is shutting down and refused to start a broker
                # mutation: leave these bars unprocessed so the next pass
                # recomputes the same target instead of skipping it, and come
                # back early rather than recording progress that did not
                # happen. The broker-side stop stays at the previous level, so
                # say so: an operator reading the shutdown log has to know the
                # stop was not moved.
                logger.warning(
                    "Trailing-stop amendment refused during shutdown; the "
                    "broker-side stop stays at its previous level and the bars "
                    "are retried",
                    extra={"data": dict(context)},
                )
                return True
            logger.info(
                "Trailed live stop",
                extra={
                    "data": {
                        **context,
                        "new_stop": amended.stop_price,
                        "new_stop_order_id": amended.order_id,
                        "bar_time": bars[applied - 1][0].isoformat(),
                        "bars_applied": applied,
                        "bars_left_unprocessed": len(bars) - applied,
                    }
                },
            )
        # Only reached when the broker confirmed the amendment (or none was
        # needed): a failed amendment leaves these bars unprocessed, so the
        # retry recomputes the same target. The same holds for the bars the
        # last clear level stops at: they are replayed, not dropped.
        trail.last_bar_time = bars[applied - 1][0]
        self._resume(trail.outage, context)
        return awaiting_bar

    @staticmethod
    def _market_data_source(adapter: BaseLiveAdapter, timeframe: str) -> Callable[..., Any]:
        get_market_data = adapter.get_market_data
        if not adapter_implements(adapter, BaseLiveAdapter.get_market_data):
            raise _TrailingFailure(
                f"{type(adapter).__name__} provides no market data to trail on",
                permanent=True,
            )
        if (not adapter.supports_market_data_timeframe(timeframe)) or str(
            timeframe
        ).strip().lower() not in adapter_live_trailing_timeframes(adapter):
            # No retry can make the broker serve this timeframe.
            raise _TrailingFailure(
                f"{type(adapter).__name__} cannot serve {timeframe!r} market data, so a "
                "percent trail on this timeframe can never run",
                permanent=True,
            )
        return get_market_data

    @staticmethod
    def _is_awaiting_bar(
        newest_seen: datetime | None, moment: datetime, bar_seconds: int
    ) -> bool:
        """Whether the bar that closed at the last boundary is missing but may still arrive.

        If it is not published yet the pass is retried with backoff instead of waiting a
        whole bar, but only while that is plausibly feed delay: past the grace window the
        market is closed, and the next boundary visit tries again.
        """
        last_close = datetime.fromtimestamp(
            (moment.timestamp() // bar_seconds) * bar_seconds, tz=timezone.utc
        )
        expected_open = last_close - timedelta(seconds=bar_seconds)
        within_grace = (moment - last_close).total_seconds() < min(
            bar_seconds, TRAILING_BAR_GRACE_SECONDS
        )
        return (newest_seen is None or newest_seen < expected_open) and within_grace

    def _trail_levels(
        self,
        *,
        adapter: BaseLiveAdapter,
        action: str,
        symbol: str,
        timeframe: str,
        trailing_cfg: dict[str, Any],
        position: Mapping[str, Any],
        current: ProtectiveStop,
        bars: list[tuple[datetime, float]],
    ) -> list[tuple[datetime, float]]:
        """The broker-tick-rounded stop after one engine call per new bar close.

        Same arithmetic as the replay adapter, starting from the stop the broker holds, in
        bar order: entry ``i`` is the stop the engine holds once the first ``i + 1`` closes
        have been applied. The percent arithmetic does not read the entry price; the model
        only requires a positive one, so a broker row without it falls back to the first
        bar close rather than blocking the trail.
        """
        raw_entry_price = position.get("entry_price")
        try:
            # (#601) a boolean is not a price — ``float(True)`` is ``1.0``. It
            # takes the same "no usable entry price" fallback as a missing
            # one (the percent arithmetic never reads it; the model only
            # requires a positive placeholder).
            entry_price = (
                0.0
                if is_bool_value(raw_entry_price)
                else float(raw_entry_price or 0.0)
            )
        except (TypeError, ValueError):
            entry_price = 0.0
        if not math.isfinite(entry_price) or entry_price <= 0:
            entry_price = bars[0][1]
        signal = TradeSignal(
            action=action,  # type: ignore[arg-type]  # restricted to buy/sell by the guard above
            symbol=symbol,
            entry_price=entry_price,
            stop_loss=current.stop_price,
            take_profit=None,
            timeframe=timeframe,
            metadata={TRAILING_SL_CONFIG_METADATA_KEY: dict(trailing_cfg)},
        )
        levels: list[tuple[datetime, float]] = []
        for bar_time, close in bars:
            self._risk_engine.apply_trailing_stop(signal, market_price=close)
            if signal.stop_loss is None:
                raise _TrailingFailure("trailing produced no stop")
            levels.append(
                (bar_time, adapter.round_stop_price(current, float(signal.stop_loss)))
            )
        return levels

    @staticmethod
    def _amendable_level(
        levels: list[tuple[datetime, float]], *, last_close: float, reducing_side: str
    ) -> tuple[float | None, int]:
        """The last trailed level that stays clear of the last close, and how many bars it covers.

        A long's stop has to sit *below* the last close and a short's *above* it: at or
        beyond it the order is not a stop, it is an immediate fill (or a broker refusal).
        The engine only ever moves a stop in the favourable direction, so once a level
        reaches the wrong side of the last close every later level has too — the answer is
        the prefix of levels that stay clear, and the bars after that prefix are left
        unprocessed (they are replayed on the next pass, never applied to a stop that
        would cross). ``None`` means even the first level is already on the wrong side,
        which is what a stop the market has fallen through since the bar closed looks
        like: nothing is amended and the broker's stop stays in force.
        """
        applied = 0
        target: float | None = None
        for _bar_time, level in levels:
            clear = level < last_close if reducing_side == "sell" else level > last_close
            if not clear:
                break
            target = level
            applied += 1
        return target, applied

    @staticmethod
    def _single_stop(
        stops: list[ProtectiveStop], symbol: str, reducing_side: str
    ) -> ProtectiveStop:
        symbol_stops = [
            stop for stop in stops if stop.symbol == symbol and stop.side == reducing_side
        ]
        if len(symbol_stops) != 1:
            raise _TrailingFailure(
                f"expected exactly one amendable protective stop for {symbol}, "
                f"found {len(symbol_stops)}; not amending any of them"
            )
        return symbol_stops[0]

    @staticmethod
    def _stop_is_oversized(stop: ProtectiveStop, position: Mapping[str, Any]) -> bool:
        """Whether the stop covers more than the position holds (#258).

        A stop the broker reports no quantity for is trailed - nothing is known
        to be wrong with it.
        """
        return protective_stop_is_oversized(stop.qty, _position_qty(position))

    async def _resize_stop(
        self, adapter: BaseLiveAdapter, stop: ProtectiveStop
    ) -> bool | None:
        """Resize an oversized stop under the shutdown drain guard (#258).

        ``False`` when the adapter cannot resize or nothing was resized this
        time, ``None`` when the daemon refused to start the broker mutation
        because it is shutting down. A failure raises and is recorded like any
        other failed pass.
        """
        if adapter.supports_protective_stop_resize is not True:
            return False
        if self._mutation_gate is None:
            return await adapter.resize_protective_stop(stop)
        async with self._mutation_gate() as may_mutate:
            if not may_mutate:
                return None
            return await adapter.resize_protective_stop(stop)

    def _report_oversized_transition(
        self,
        trail: _Trail,
        stop: ProtectiveStop,
        position: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> None:
        """Report a stop left untrailed because it covers more than is held.

        Reached when the adapter cannot resize the stop or the resize did not
        go through this pass (deferred to an open session, refused by a safety
        check - the adapter does not log every refusal). What the broker does when
        such a stop triggers (cap, oversell, reject) has never been observed,
        so the stop is left exactly as the broker has it: the price is not
        moved either.

        The report is raised on every transition into the mismatch (a second
        partial exit after a resize is reported again) rather than once per
        position. The pause can outlast every automatic retry, and a WARNING
        nobody reads would leave a live position untrailed indefinitely, so the
        transition is an ERROR (which Sentry captures); a repeat while the
        mismatch lasts is silent, because the state has not changed and one
        report per transition is the alert.
        """
        if trail.stop_qty_oversized:
            return
        trail.stop_qty_oversized = True
        self._surface_message(
            "Protective stop quantity exceeds the open position; the stop is left "
            "untrailed until it is resized to the quantity held",
            {
                **context,
                "stop_qty": stop.qty,
                "position_qty": abs(_position_qty(position)),
            },
        )

    @staticmethod
    def _new_closed_bars(
        frame: Any,
        *,
        bar_length: timedelta,
        moment: datetime,
        entered_at: datetime,
        after: datetime | None,
    ) -> _ClosedBars:
        """Closed bars to trail on, oldest first, as ``(open_time, close)``.

        Returns a :class:`_ClosedBars`: a bar with an unusable close is
        skipped into ``unusable`` and reported to the caller rather than
        failing the whole walk — one corrupt bar must not stop the trail
        for every later bar, and must not re-fail every pass while it
        stays the newest closed bar (#601).

        A bar counts once it has fully closed (``open + length <= now``) and
        only if it closed after the entry signal; bars at or before ``after``
        were already applied.
        """
        if not isinstance(frame, pd.DataFrame) or frame.empty:
            raise _TrailingFailure("market data returned no bars")
        if "timestamp" not in frame.columns or "close" not in frame.columns:
            raise _TrailingFailure("market data has no timestamp/close columns")
        bars: list[tuple[datetime, float]] = []
        unusable: list[tuple[datetime, Any]] = []
        ordered = frame.sort_values("timestamp")
        # Both are columns of the same sorted frame, so the two are the same
        # length by construction: ``strict=True`` turns them getting out of step
        # into an error instead of pairing a close with the wrong time.
        for raw_time, raw_close in zip(ordered["timestamp"], ordered["close"], strict=True):
            opened = pd.Timestamp(raw_time)
            if opened.tzinfo is None:
                opened = opened.tz_localize("UTC")
            else:
                opened = opened.tz_convert("UTC")
            open_time = opened.to_pydatetime()
            close_time = open_time + bar_length
            if close_time > moment or close_time <= entered_at:
                continue
            if after is not None and open_time <= after:
                continue
            # (#601) ``float(True)`` is ``1.0`` and an unparseable close used to
            # escape as a bare ValueError — both are the same unusable bar,
            # skipped rather than failing the whole walk.
            try:
                close = float(raw_close)
            except (TypeError, ValueError, OverflowError):
                close = math.nan
            if (
                is_bool_value(raw_close)
                or not math.isfinite(close)
                or close <= 0
            ):
                unusable.append((open_time, raw_close))
                continue
            bars.append((open_time, close))
        return _ClosedBars(bars=bars, unusable=unusable)

    # ── failure surfacing ────────────────────────────────────────────────

    @staticmethod
    def _surface(
        message: str,
        exc: BaseException,
        context: Mapping[str, Any],
        *,
        critical: bool = False,
    ) -> None:
        (logger.critical if critical else logger.error)(
            message,
            extra={"data": {**context, "error": repr(exc)}},
        )
        with contextlib.suppress(Exception):  # except-kind: loop-survival - telemetry
            capture_exception(
                exc,
                service_name="live-runner",
                context={"component": "live_trailing_stops", **context},
            )

    @staticmethod
    def _surface_message(message: str, context: Mapping[str, Any]) -> None:
        """Report a state an operator has to act on: an ERROR (which Sentry captures)."""
        logger.error(message, extra={"data": dict(context)})
        with contextlib.suppress(Exception):  # except-kind: loop-survival - telemetry
            capture_message(
                message,
                service_name="live-runner",
                context={"component": "live_trailing_stops", **context},
            )


async def run_trailing_stops_loop(
    manager: LiveTrailingStopManager,
    *,
    eligible_adapters: Callable[[], Mapping[str, BaseLiveAdapter]],
    current_deployments: Callable[[], Iterable[LiveDeploymentConfig]],
    interval_seconds: float = TRAILING_TICK_SECONDS,
) -> None:
    """Drive ``manager`` forever. One failed tick never ends the loop.

    Both callables are in-memory reads (the daemon's adapter map and the
    deployment snapshot its sync loop already maintains), so a tick that finds
    nothing due costs no broker or database I/O.
    """
    while True:
        try:
            await manager.run_once(eligible_adapters(), current_deployments())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: loop-survival
            LiveTrailingStopManager._surface(
                "Live trailing-stop tick failed", exc, {"phase": "tick"}
            )
        await asyncio.sleep(interval_seconds)
