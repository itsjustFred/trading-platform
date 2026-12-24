"""The ordered live entry gate (G27): "may this signal become an order now?"

Whether an entry is allowed used to be decided across ~6 modules that the
daemon called one after another, and the *order* of those checks has been
wrong repeatedly (a halt check placed before the broker awaits, an exit
blocked by an entry-only halt, a claim that re-checked nothing). This module
owns that order: every check is a named step invoked in a fixed sequence,
and the daemon calls the gate at exactly the places the checks ran before.

This is a **pure move** - no reordering, no behaviour change. Each step
delegates to the same function the daemon called, with the same arguments,
through ``live_runner.daemon``'s own module attributes: every existing
``monkeypatch.setattr(daemon, ...)`` seam keeps applying, and the reads stay
visible to the dead-patch guard. The import is one-directional at module
level: ``daemon`` reaches this module through function-local imports at its
call sites, while this module reads ``daemon``'s attributes at call time -
neither side binds a name from the other during import.

Phases are deliberately NOT merged. ``check()`` is the ``pre_broker``
phase: it runs the whole ``prepare_order_with_risk`` entry branch in one
ordered pass - the local checks first, then the broker reads and the
checks that depend on them - and produces the sized, validated order.
``check_halt_recheck()`` and ``check_pre_submit_caps()`` are the
``post_broker`` phase: they are the re-checks that must run *after* the
broker awaits (and, on the leased path, after the submission claim) and
before ``adapter.submit_order``. A halt - or any other refusal - written
while the broker was being read must still stop the order, which is only
possible because these stay separate calls at their own await points. The
halt re-check runs once more directly before ``adapter.submit_order``,
after the caps: the caps' own broker reads are a halt window of theirs.

Exits never reach this gate: ``prepare_order_with_risk`` returns early for
exit orders, and every post-broker step is invoked under the same
``is_exit`` conditions as before.

N08 (2026-12-02) added ``_step_unknown_level_keys`` to the pre-broker group:
the one behaviour change since the move, refusing entries whose metadata
carries SL/TP-shaped keys outside the alias allowlist. G05 (2026-12-03)
added ``_step_deployment_quarantine``: a stored row that failed
``validate_deployment`` at daemon load stays managed - snapshot, STOP/PAUSE
enforcement, exits, adapters - and only its entries are refused here, with
the validation reason (``DaemonRuntime.deployment_entry_quarantine``).
"""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ClassVar

from live_runner import daemon
from live_runner.deployment_validation import DeploymentValidationError
from live_runner.pending_entries import (
    PENDING_ENTRY_ENDED_AT_KEY,
    PENDING_ENTRY_LATE_FILL_ALERTED_AT_KEY,
    PENDING_ENTRY_LEVEL_KEY,
    PENDING_ENTRY_METADATA_KEYS,
    PendingEntrySpec,
    superseded_pending_signal_ids,
)
from risk.models import TAKE_PROFIT_POLICY_METADATA_KEY

if TYPE_CHECKING:
    from live_runner.base_adapter import BaseLiveAdapter
    from shared.models import LiveDeploymentConfig, LiveSignal


@dataclass(frozen=True)
class Allow:
    """The gate has no objection; ``qty`` is the quantity to submit.

    ``prepared_signal`` is set only by :meth:`EntryGate.check`, which also
    produces the sized order. The post-broker steps allow with just ``qty``.
    """

    qty: float
    prepared_signal: LiveSignal | None = None


@dataclass(frozen=True)
class Reject:
    """A named gate step refused the order.

    ``reason`` is the step's stable name (e.g. ``"entry_halt"``,
    ``"entry_deviation"``); ``exc`` is the exact exception the pre-refactor
    code raised, re-raised by the caller so logs, alerts and outcome
    classification stay identical.
    """

    reason: str
    exc: BaseException


class EntryGate:
    """Runs the entry checks in the order ``prepare_order_with_risk`` ran them.

    One instance per signal, used once: the steps carry pipeline state
    (the working metadata dict, broker reads, sizing results) between each
    other exactly the way the locals of the old function body did.
    ``check()`` is not idempotent - a second call on the same instance
    would resume on stale state. The post-broker methods
    (``check_halt_recheck``/``check_pre_submit_caps``) run on gate
    instances that never ran ``check()`` and must not read that state.

    Which step owns which member matters for that rule: only
    ``_step_broker_exposure`` sets ``_open_positions_count``,
    ``_deployment_positions_count`` and ``_deployment_positions_basis`` (the
    two position counts and how the deployment one was measured) -
    ``__init__`` initialises all three to ``None`` so a reader never sees an
    unset attribute, and ``_step_sizing`` is the only reader -
    so a step or a post-broker re-check that wants the position counts has to
    be a step after ``_step_broker_exposure``, never a fresh instance's helper.
    """

    # The ordered entry checks, exactly as ``prepare_order_with_risk`` ran
    # them on main: the local checks first (no broker state read), then the
    # broker reads and the checks that depend on them. ``check()`` iterates
    # this list; a ``_step_*`` method that is not listed here is dead code,
    # and a test pins that every ``_step_*`` method appears exactly once.
    _STEP_NAMES: ClassVar[tuple[str, ...]] = (
        "_step_entry_halt",
        "_step_deployment_quarantine",
        "_step_unknown_level_keys",
        "_step_trailing_config",
        "_step_trailing_timeframe",
        "_step_promotion_gate",
        "_step_broker_exposure",
        "_step_account_balance",
        "_step_loss_breaker_limits",
        "_step_loss_breaker_equity",
        "_step_loss_breaker_pnl",
        "_step_loss_breaker_gate",
        "_step_pip_value",
        "_step_broker_max_leverage",
        "_step_sizing",
        "_step_levels",
        "_step_pending_entry",
        "_step_stop_loss_take_profit_guard",
        "_step_entry_deviation",
        "_step_assemble_order",
    )

    def __init__(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        signal: LiveSignal,
        *,
        current_exposure: float = 0.0,
        account_balance: float | None = None,
        pip_value: float | None = None,
    ) -> None:
        self.adapter = adapter
        self.deployment = deployment
        self.signal = signal
        self.current_exposure = current_exposure
        self.account_balance = account_balance
        self.pip_value = pip_value
        self._metadata: dict[str, Any] = dict(signal.metadata or {})
        self._pending_market_substitution: dict[str, Any] | None = None
        self._quote_metadata: dict[str, Any] = {}
        # #527: ``_step_pending_entry`` parses the spec once and remembers
        # it with the tick-rounded resting level settled in; the deviation
        # step reuses it so the quote record persists the level actually
        # sent — one source of truth, no stale unrounded copy.
        self._pending_spec: PendingEntrySpec | None = None
        self._open_positions_count: int | None = None
        self._deployment_positions_count: int | None = None
        self._deployment_positions_basis: str | None = None

    # ── check(): the pre_broker phase ────────────────────────────────────────
    #
    # Every step below ran inside ``prepare_order_with_risk`` in this exact
    # order, with the same awaits. Steps are named after the check they own;
    # a step raises the same exception the old code raised and ``_guard``
    # turns it into ``Reject(reason=<step name>, exc=<original>)``.

    async def check(self) -> Allow | Reject:
        """Size and gate one ENTRY signal; return the order to submit.

        Exits must be routed to ``prepare_exit_intent_order`` by the caller
        first - this gate is entry-only by design.
        """
        # ``_STEP_NAMES`` is the single source of order. The halt check is
        # deliberately FIRST and BEFORE the broker awaits: a halted account
        # costs no round-trip, and an unreadable halt state refuses the
        # entry rather than trading on a guess. It is re-run after the
        # awaits (``check_halt_recheck``) - that second call is the
        # ``post_broker`` phase, not a duplicate to merge. The awaits inside
        # the broker-read steps are the reason ``check_halt_recheck``
        # exists: a halt written while this pass awaited the broker is
        # invisible to the first ``_step_entry_halt`` and must be caught
        # after it returns.
        for name in self._STEP_NAMES:
            decision = await self._guard(getattr(self, name))
            if decision is not None:
                return decision
        return Allow(
            qty=self._prepared_qty, prepared_signal=self._prepared_signal
        )

    async def _guard(
        self, step: Callable[[], Awaitable[None] | None]
    ) -> Reject | None:
        """Run one named step; convert its refusal into ``Reject``."""
        try:
            result = step()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # except-kind: money-decision
            return Reject(reason=step.__name__.removeprefix("_step_"), exc=exc)
        return None

    # ── pre_broker steps (no broker state read) ──────────────────────────────

    async def _step_entry_halt(self) -> None:
        # Kill switch (#300). Checked after the exit branch in the caller and
        # before any broker state is read: closing a position must never be
        # blocked by a halt, and a halted account costs no round-trip.
        await daemon.refuse_entry_while_halted(
            self.deployment.account_id,
            deployment_id=str(self.deployment.id),
            symbol=self.signal.symbol,
        )

    def _step_deployment_quarantine(self) -> None:
        # G05 quarantine (review B1): a stored row that failed
        # ``validate_deployment`` at daemon load stays managed - snapshot,
        # STOP/PAUSE enforcement, exits, adapters, reconciliation - and only
        # its entries are refused, here, with the validation reason. The
        # lookup is a dict read on state the sync loop rebuilt this tick, so
        # it costs no broker round-trip and runs before every other check.
        # Exits never reach this gate.
        reason = daemon.deployment_entry_quarantine_reason(self.deployment.id)
        if reason is None:
            return
        raise DeploymentValidationError(
            f"live deployment '{self.deployment.strategy_name}' "
            f"({self.deployment.id}) failed validation and is quarantined "
            f"for entries: {reason}"
        )

    def _step_unknown_level_keys(self) -> None:
        # N08 (maintainer decision 2026-12-02): an SL/TP-shaped metadata key
        # outside the alias allowlist is silently ignored by the level
        # resolver — the publisher's stop is replaced by the fallback stop
        # (sizing and risk run on the wrong distance), a missing TP is
        # refused later by the SL/TP guard, and a second spelling beside an
        # allowlisted key is dropped. Refuse it here - before any broker
        # read - and alert at ERROR; the daemon records the refusal like
        # every other pre-submission one. Exits never reach this gate.
        unknown = daemon.unknown_level_keys(self._metadata)
        if not unknown:
            return
        daemon.logger.error(
            "ALERT: entry signal carries SL/TP-shaped metadata keys outside "
            "the alias allowlist; refusing the entry",
            extra={
                "data": {
                    "alert": "unknown_signal_level_keys",
                    "account_id": self.deployment.account_id,
                    "deployment_id": str(self.deployment.id),
                    "signal_id": str(self.signal.id),
                    "symbol": self.signal.symbol,
                    "unknown_level_keys": list(unknown),
                }
            },
        )
        raise daemon.UnknownSignalLevelKeysError(unknown)

    def _step_trailing_config(self) -> None:
        # #150 fail closed: an entry signal carrying a trailing config this
        # adapter cannot execute is refused, never submitted untrailed.
        daemon.validate_trailing_sl_config(
            self._metadata.get(daemon.TRAILING_SL_CONFIG_METADATA_KEY),
            supported=daemon.adapter_live_trailing_modes(self.adapter),
            context=(
                f"live deployment '{self.deployment.strategy_name}' "
                f"({self.deployment.id}) order submission"
            ),
        )

    def _step_trailing_timeframe(self) -> None:
        daemon.validate_adapter_trailing_timeframe(
            self._metadata.get(daemon.TRAILING_SL_CONFIG_METADATA_KEY),
            daemon._deployment_signal_timeframe(self.deployment),
            adapter=self.adapter,
            context=(
                f"live deployment '{self.deployment.strategy_name}' "
                f"({self.deployment.id}) order submission"
            ),
        )

    def _step_promotion_gate(self) -> None:
        # Promotion gate (#165): the verdict comes from the adapter - an
        # adapter that is not provably demo/paper is real money.
        daemon.enforce_promotion_gate(
            self.deployment,
            real_money=daemon.is_real_money(
                daemon._adapter_is_demo(self.adapter)
            ),
            # This process runs the code it is about to trade (#736).
            check_loaded_code=True,
        )

    # ── broker-read steps (reads + dependent checks, original order) ────────

    def _without_superseded_pendings(
        self, pending_entries: dict[str, list[Any]]
    ) -> dict[str, list[Any]]:
        """``pending_entries`` minus the own pendings this signal supersedes.

        #562 decision (k)(a): the internal runner stamps the counted,
        fill-less resting pendings the signal's pre-submit supersede retires
        (``PENDING_ENTRY_SUPERSEDES_KEY``). Those slots are freed for the
        account and deployment counts - engine parity for a cancel/replace
        at the cap. Only THIS deployment's working pendings are subtracted,
        and only ones the read actually counted, so a stamp naming a
        sibling's order or a dead one frees nothing. Safe because the
        pre-submit hook refuses the entry unless the supersede cancel is
        proven (nothing outstanding, no target unmatched): a freed slot can
        never hide a fill.
        """
        superseded = superseded_pending_signal_ids(self._metadata)
        own_id = str(self.deployment.id)
        own = pending_entries.get(own_id)
        if not superseded or not own:
            return pending_entries
        kept = [order for order in own if str(order.signal_id) not in superseded]
        if len(kept) == len(own):
            return pending_entries
        daemon.logger.info(
            "Entry gate frees the cap slots of the pendings this signal "
            "supersedes",
            extra={
                "data": {
                    "deployment_id": own_id,
                    "signal_symbol": self.signal.symbol,
                    "superseded_signal_ids": sorted(
                        str(order.signal_id)
                        for order in own
                        if str(order.signal_id) in superseded
                    ),
                }
            },
        )
        return {**pending_entries, own_id: kept}

    def _refuse_unmeasurable_position_caps(self) -> None:
        # #610 fail closed: an adapter without ``get_positions`` yields no
        # position count, so a configured cap would never bind. A read that
        # fails needs no check here: it raises and refuses on its own.
        if daemon.adapter_implements(
            self.adapter, daemon.BaseLiveAdapter.get_positions
        ):
            return
        caps = daemon.configured_position_caps(self.deployment.settings)
        if not caps:
            return
        reason = (
            f"Refusing live entry for {self.signal.symbol!r}: "
            f"{type(self.adapter).__name__} cannot report positions, so the "
            f"configured position cap(s) {', '.join(caps)} cannot be checked "
            f"(account '{self.deployment.account_id}', deployment "
            f"'{self.deployment.id}')"
        )
        daemon.logger.error(
            "ALERT: the broker adapter cannot report positions; refusing the "
            "entry signal because a configured position cap cannot be checked",
            extra={
                "data": {
                    "alert": "entry_refused_positions_unmeasurable",
                    "account_id": self.deployment.account_id,
                    "deployment_id": str(self.deployment.id),
                    "signal_symbol": self.signal.symbol,
                    "position_caps": caps,
                    "reason": reason,
                }
            },
        )
        raise daemon.UnmeasurablePositionsError(reason)

    async def _step_broker_exposure(self) -> None:
        # Feed broker truth into sizing so max_positions / max_total_exposure
        # actually bind. An unreadable broker position quantity fails closed
        # (#263): the entry is refused rather than sized as if flat.
        self._refuse_unmeasurable_position_caps()
        try:
            # #562: the account's working pending entries are read ONCE,
            # before any position read, and shared with the deployment count
            # below - one ``working_order_ids()`` round-trip per entry, and
            # the read order that keeps a broker-side fill landing between
            # the reads from ever counting zero. Skipped entirely when the
            # adapter cannot report positions: the estimate then returns
            # ``(None, 0.0)`` without touching the pending read, exactly as
            # before.
            pending_entries = (
                await daemon._account_working_pending_entries(
                    self.adapter, self.deployment
                )
                if daemon.adapter_implements(
                    self.adapter, daemon.BaseLiveAdapter.get_positions
                )
                else None
            )
            if pending_entries is not None:
                pending_entries = self._without_superseded_pendings(
                    pending_entries
                )
            (
                self._open_positions_count,
                self._broker_exposure,
            ) = await daemon._broker_exposure_estimate(
                self.adapter,
                self.deployment,
                pending_entries=pending_entries,
            )
        except daemon.UnreadableBrokerPositionQtyError as exc:
            daemon.logger.error(
                "ALERT: broker position quantity is unreadable; refusing the entry "
                "signal because the open-position count cannot be trusted",
                extra={
                    "data": {
                        "alert": "broker_position_qty_unreadable",
                        "account_id": self.deployment.account_id,
                        "deployment_id": str(self.deployment.id),
                        "signal_symbol": self.signal.symbol,
                        "reason": str(exc),
                        **exc.log_data(),
                    }
                },
            )
            raise
        except daemon.UnreadableWorkingOrdersError as exc:
            # #562: the working pending-entry count feeds the same caps; an
            # unprovable read refuses the entry exactly like an unreadable
            # position quantity.
            daemon.logger.error(
                "ALERT: working pending-entry orders are unreadable; refusing "
                "the entry signal because resting pendings cannot be told "
                "from dead ones",
                extra={
                    "data": {
                        "alert": "working_pending_entries_unreadable",
                        "account_id": self.deployment.account_id,
                        "deployment_id": str(self.deployment.id),
                        "signal_symbol": self.signal.symbol,
                        "reason": str(exc),
                    }
                },
            )
            raise
        # #422: the per-deployment share of the open book, for
        # ``max_deployment_positions`` - see
        # ``daemon._deployment_open_positions_count`` for the attribution
        # rules and for the order-placement lock its ``resolve_owned_positions``
        # call requires (this step runs inside the lock the leased submission
        # path holds). Bounded like the other broker read above: attribution
        # costs one broker round-trip per open position, so a large book must
        # not stretch the account's order-placement section - it would refuse
        # this account's exits, not just its entries. A timeout fails closed
        # through the same DeploymentAttributionError path as an unreadable
        # read rather than sizing on a guess. It fails closed like the
        # unreadable-quantity case above either way.
        try:
            try:
                (
                    self._deployment_positions_count,
                    self._deployment_positions_basis,
                ) = await asyncio.wait_for(
                    daemon._deployment_open_positions_count(
                        self.adapter,
                        self.deployment,
                        account_positions_count=self._open_positions_count,
                        own_pending_entries=(
                            None
                            if pending_entries is None
                            else pending_entries.get(str(self.deployment.id))
                        ),
                    ),
                    timeout=daemon.ATTRIBUTION_FETCH_TIMEOUT_SECONDS,
                )
            except TimeoutError as exc:
                # ``wait_for``'s own timeout, not an attribution failure - and a
                # sibling handler of the same ``try`` would NOT see the
                # exception this raises. It is re-raised as a
                # DeploymentAttributionError inside an inner ``try`` so the
                # documented fail-closed alert below still fires, instead of
                # the operator getting an anonymous refusal with an empty
                # reason.
                raise daemon.DeploymentAttributionError(
                    f"Reading this deployment's share of the open book on "
                    f"account '{self.deployment.account_id}' exceeded "
                    f"{daemon.ATTRIBUTION_FETCH_TIMEOUT_SECONDS:g}s; the "
                    "per-deployment position cap cannot be measured."
                ) from exc
        except daemon.DeploymentAttributionError as exc:
            daemon.logger.error(
                "ALERT: per-deployment position attribution is unreadable; "
                "refusing the entry signal because the deployment's share of "
                "the open-position cap cannot be trusted",
                extra={
                    "data": {
                        "alert": "deployment_position_attribution_unreadable",
                        "account_id": self.deployment.account_id,
                        "deployment_id": str(self.deployment.id),
                        "signal_symbol": self.signal.symbol,
                        "reason": str(exc),
                    }
                },
            )
            raise
        except daemon.UnreadableWorkingOrdersError as exc:
            # #562 x #588: this deployment's own working pendings feed the
            # deployment cap on the attributed path; an unprovable read
            # refuses the entry like an unclassifiable position does.
            daemon.logger.error(
                "ALERT: working pending-entry orders are unreadable; "
                "refusing the entry signal because this deployment's share "
                "of the open-position cap cannot be trusted",
                extra={
                    "data": {
                        "alert": "working_pending_entries_unreadable",
                        "account_id": self.deployment.account_id,
                        "deployment_id": str(self.deployment.id),
                        "signal_symbol": self.signal.symbol,
                        "reason": str(exc),
                    }
                },
            )
            raise

    async def _step_account_balance(self) -> None:
        self._resolved_balance = await daemon._resolve_account_balance(
            self.adapter, self.account_balance
        )

    def _step_loss_breaker_limits(self) -> None:
        # Loss circuit breaker (#301): limits resolve FIRST - with both scopes
        # disabled the breaker measures nothing, so no equity read and no
        # deployment-P&L lookup happens at all. A malformed setting is a
        # configuration error, not a breach: still call the gate so it raises
        # the distinct "configuration invalid" refusal.
        self._breaker_equity: float | None = None
        self._deployment_pnls: dict[str, float] | None = None
        self._breaker_config_invalid = False
        self._deployment_breaker_enabled = False
        try:
            # Both limits resolve eagerly: ``or`` would short-circuit and a
            # malformed deployment setting would slip through as a raw
            # ValueError instead of the gate's distinct config refusal.
            account_breaker_enabled = daemon.account_loss_breaker_limits(
                self.deployment.account_id
            ).enabled
            self._deployment_breaker_enabled = (
                daemon.deployment_loss_breaker_limits(
                    self.deployment
                ).enabled
            )
            self._breaker_scopes_enabled = (
                account_breaker_enabled or self._deployment_breaker_enabled
            )
        except ValueError:
            self._breaker_scopes_enabled = True
            self._breaker_config_invalid = True

    async def _step_loss_breaker_equity(self) -> None:
        # The breaker observes BROKER equity through ``get_equity`` (sizing
        # stays on ``get_balance`` semantics, #267); an adapter without it
        # falls back to the balance tuple's equity slot. A failed equity read
        # refuses the entry: unreadable equity is never "no loss".
        if not (
            self._breaker_scopes_enabled and not self._breaker_config_invalid
        ):
            return
        try:
            self._breaker_equity = float(await self.adapter.get_equity())
        except Exception as exc:  # except-kind: money-decision
            raise daemon.LossBreakerBreachError(
                f"Refusing a live entry: account equity for "
                f"'{self.deployment.account_id}' could not be read ({exc!r}); the "
                "loss breaker cannot measure a loss without it.",
                scope=daemon.account_loss_breaker_scope(
                    self.deployment.account_id
                ),
                account_id=self.deployment.account_id,
                deployment_id=str(self.deployment.id),
                state_unreadable=True,
            ) from exc

    async def _step_loss_breaker_pnl(self) -> None:
        # The deployment scope measures the deployment's own P&L: the gate
        # anchors the scope's synthetic equity so unattributed equity changes
        # cannot move it. ``None`` (unmeasurable) fails closed inside the gate.
        # Runs under the same condition the old nested block did: never when
        # the breaker config itself is invalid.
        if not (
            self._breaker_scopes_enabled
            and not self._breaker_config_invalid
            and self._deployment_breaker_enabled
        ):
            return
        self._deployment_pnls = (
            await daemon.account_deployment_trading_pnls(
                self.adapter, self.deployment.account_id
            )
        )

    async def _step_loss_breaker_gate(self) -> None:
        if not self._breaker_scopes_enabled:
            return
        await asyncio.to_thread(
            daemon.refuse_entry_if_loss_breaker_tripped,
            self.deployment,
            equity=(
                self._breaker_equity if self._breaker_equity is not None else 0.0
            ),
            deployment_pnls=self._deployment_pnls,
            symbol=self.signal.symbol,
        )

    async def _step_pip_value(self) -> None:
        # #146: a trusted per-symbol pip value; an entry whose pip value
        # cannot be determined is refused. A pip_value in signal metadata is
        # never read.
        if self.pip_value is None:
            (
                self._resolved_pip,
                self._pip_metadata,
            ) = await daemon._resolve_live_pip_value(
                self.adapter, self.deployment, self.signal
            )
        else:
            self._resolved_pip = daemon.coerce_setting_float(
                self.pip_value, field_name="pip_value", minimum=0.0
            )
            self._pip_metadata = daemon._pip_value_record(
                self._resolved_pip, source="caller"
            )
            # The override bypasses the broker lookup and its freshness
            # checks; make every use visible in the logs.
            daemon.logger.warning(
                "Caller-supplied pip_value override in use; the broker pip value is NOT consulted",
                extra={
                    "data": {
                        "deployment_id": str(self.deployment.id),
                        "account_id": self.deployment.account_id,
                        "symbol": self.signal.symbol,
                        "pip_value": self._resolved_pip,
                    }
                },
            )

    async def _step_broker_max_leverage(self) -> None:
        # #240: the broker maximum leverage bounds max_notional_per_trade
        # above 1x. Fail-closed read, bounded like the pre-submit one: a hung
        # broker call must not stall the entry; timeout degrades to None ->
        # 1x. Deliberately a second round-trip - the caps re-read moments
        # later and need a fresh figure at submit time.
        try:
            self._broker_max_leverage = await asyncio.wait_for(
                daemon.safe_max_leverage(self.adapter, self.signal.symbol),
                timeout=daemon.PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            self._broker_max_leverage = None

    def _step_sizing(self) -> None:
        self._sized_signal = daemon.size_live_signal_for_submission(
            self.signal,
            self.deployment,
            account_balance=self._resolved_balance,
            current_exposure=max(
                float(self.current_exposure), self._broker_exposure
            ),
            pip_value=self._resolved_pip,
            broker_max_leverage=self._broker_max_leverage,
            current_positions=self._open_positions_count,
            deployment_positions=self._deployment_positions_count,
            deployment_positions_basis=self._deployment_positions_basis,
        )
        try:
            self._sized_qty = daemon.coerce_positive_live_qty(
                (self._sized_signal.metadata or {}).get("qty"),
                field_name="live entry qty",
            )
        except ValueError as exc:
            raise ValueError(
                "Live entry quantity must be finite and positive; refusing "
                "to submit a zero-size order."
            ) from exc
        self._sized_signal = self._sized_signal.model_copy(
            update={
                "metadata": {
                    **(self._sized_signal.metadata or {}),
                    "qty": self._sized_qty,
                    "explicit_qty": self._sized_qty,
                }
            }
        )
        self._sized_metadata = dict(self._sized_signal.metadata or {})

    def _step_levels(self) -> None:
        # One resolver for sizing and submission (#125): the broker order
        # carries exactly the entry/SL/TP precedence the size was computed
        # from. Sizing may have resolved a fallback stop; that is the only
        # level it may add.
        (
            self._entry_price,
            self._stop_loss,
            self._take_profit,
        ) = daemon.resolve_live_levels(self.signal)
        sized_stop_raw = self._sized_metadata.get("resolved_stop_loss")
        sized_stop = (
            None
            if sized_stop_raw is None
            else daemon.coerce_setting_float(
                sized_stop_raw, field_name="resolved_stop_loss"
            )
        )
        if self._stop_loss is None:
            self._stop_loss = sized_stop
        elif sized_stop is not None and not math.isclose(
            sized_stop, self._stop_loss, rel_tol=0.0, abs_tol=1e-12
        ):
            raise ValueError(
                f"Sized stop {sized_stop!r} differs from the resolved signal "
                f"stop {self._stop_loss!r} (deployment_id={self.deployment.id}, "
                f"symbol={self.signal.symbol}); refusing to submit a bracket "
                "the size was not computed for."
            )

    def _step_pending_entry(self) -> None:
        # #527: validate the resting-order contract and the adapter's
        # declared capability. Runs after ``_step_levels`` so the resolved
        # entry is known: a pending level that disagrees with it means the
        # metadata was altered between sizing and assembly. An adapter that
        # cannot carry protective SL/TP on the order type is refused loudly
        # here — the same refusal the runner and the adapter apply.
        spec = daemon.pending_entry_spec(self._metadata)
        if spec is None:
            return
        # The level and the resolved entry are the SAME price on two sides of
        # the gate, so the comparison is absolute: a price's scale spans
        # 1e-5 (FX) to 1e5 (index) and a relative tolerance would either miss
        # a real edit on the small side or excuse one on the large.
        if not math.isclose(
            spec.level, float(self._entry_price), rel_tol=0.0, abs_tol=1e-9
        ):
            raise ValueError(
                f"Pending entry level {spec.level!r} disagrees with the "
                f"resolved entry {self._entry_price!r} "
                f"(deployment_id={self.deployment.id}, "
                f"symbol={self.signal.symbol}); refusing to submit."
            )
        if spec.order_type not in self.adapter.pending_entry_order_types:
            raise ValueError(
                f"Adapter {type(self.adapter).__name__} cannot carry "
                f"protective SL/TP on a {spec.order_type} pending entry "
                f"(deployment_id={self.deployment.id}, "
                f"symbol={self.signal.symbol}); refusing to submit."
            )
        # #527 review: the resting trigger is rounded onto the instrument's
        # tick, non-aggressively (buy stop up, buy limit down, sell stop
        # down, sell limit up — see BaseLiveAdapter.round_pending_entry_level).
        # The rounded level is what persists and what the adapter submits;
        # ``entry_price``/``theoretical_price`` keep the strategy's resolved
        # level as the sizing reference.
        rounded_level = self.adapter.round_pending_entry_level(
            symbol=self.signal.symbol,
            order_type=spec.order_type,
            action=self.signal.action,
            level=spec.level,
        )
        # #562 code-review: a non-finite rounded trigger slips past a ``<= 0``
        # comparison (``nan <= 0`` is False), so finiteness is checked on its
        # own — an order that can never fire honestly is refused before it
        # persists.
        if not math.isfinite(rounded_level):
            raise ValueError(
                f"Refusing to rest {spec.order_type} pending at non-finite "
                f"rounded level {rounded_level} "
                f"(deployment_id={self.deployment.id}, "
                f"symbol={self.signal.symbol}); the trigger must be finite."
            )
        if rounded_level <= 0:
            # #562 review: a resting trigger at or below zero can never
            # fire (and brokers reject it) — refuse before it persists.
            raise ValueError(
                f"Refusing to rest {spec.order_type} pending at "
                f"non-positive rounded level {rounded_level} "
                f"(deployment_id={self.deployment.id}, "
                f"symbol={self.signal.symbol}); the trigger must be > 0."
            )
        if rounded_level != spec.level:
            self._metadata[PENDING_ENTRY_LEVEL_KEY] = rounded_level
        # The stored spec carries the rounded level: it is the single
        # source of truth for the resting trigger downstream. No step after
        # ``_step_stop_loss_take_profit_guard`` may move it again — that guard
        # is the ONLY check that a resting order's SL/TP sit on the correct
        # side of its level (pendings skip the deviation gate's side check),
        # so a post-guard level change would rest a bracket that fills into an
        # immediate stop-out (#562 pre-mortem).
        self._pending_spec = replace(spec, level=rounded_level)

    def _step_stop_loss_take_profit_guard(self) -> None:
        # Fail closed: sizing divides the risk budget by the stop distance,
        # so an order without SL/TP would be sized on an invented distance.
        # The ONLY exception is an explicit unbounded-take-profit policy flag
        # set by the originating processor (C1 owner decision).
        self._unbounded_tp = daemon.is_unbounded_tp(self._metadata)
        missing: list[str] = []
        if self._stop_loss is None:
            missing.append("stop loss")
        if self._take_profit is None and not self._unbounded_tp:
            missing.append("take profit")
        if missing or self._stop_loss is None:
            raise ValueError(
                "Refusing to submit live order without "
                f"{' and '.join(missing)} (deployment_id={self.deployment.id}, "
                f"symbol={self.signal.symbol}); opening an unbounded position is "
                "not allowed."
            )
        pending = self._pending_spec
        if pending is not None:
            # #562 pre-mortem: for a resting entry the fill price IS the
            # tick-rounded level, so the bracket must sit on the correct
            # side of it — a buy needs SL below / TP above the level (sell
            # mirrored). A wrong-side bracket would rest and fill into an
            # immediate stop-out/target the size never priced. Market
            # entries get the same guarantee from the deviation gate's
            # side check; pendings skip that gate, so it is enforced here.
            level = pending.level
            buy = str(self.signal.action or "").strip().lower() == "buy"
            stop_loss = self._stop_loss
            if stop_loss is not None and (
                (buy and stop_loss >= level) or (not buy and stop_loss <= level)
            ):
                raise ValueError(
                    f"Refusing to rest {self.signal.action} pending at "
                    f"{level} with stop loss {stop_loss} on the wrong side "
                    f"of the level (deployment_id={self.deployment.id}, "
                    f"symbol={self.signal.symbol}); the bracket must sit on "
                    "the correct side of the resting price."
                )
            if self._take_profit is not None and (
                (buy and self._take_profit <= level)
                or (not buy and self._take_profit >= level)
            ):
                raise ValueError(
                    f"Refusing to rest {self.signal.action} pending at "
                    f"{level} with take profit {self._take_profit} on the "
                    f"wrong side of the level (deployment_id={self.deployment.id}, "
                    f"symbol={self.signal.symbol}); the bracket must sit on "
                    "the correct side of the resting price."
                )

    async def _step_entry_deviation(self) -> None:
        # Entry-deviation gate (#125) against the live broker quote. Runs
        # last, after every local refusal, so a bad signal never costs a
        # quote request.
        stop_loss = self._stop_loss
        assert stop_loss is not None  # the SL/TP guard refused without it
        pending = self._pending_spec
        if pending is not None:
            # #527: the deviation-vs-entry rule is meaningless for a
            # resting level — the trigger is meant to sit away from the
            # market. The freshness-checked quote still proves the feed
            # the order will fill against is live. The quote record carries
            # the TICK-ROUNDED level ``_step_pending_entry`` settled on —
            # the one the adapter submits — not the strategy's raw level.
            level = pending.level
            self._quote_metadata = await daemon._check_pending_entry_quote(
                self.adapter,
                self.deployment,
                self.signal,
                pending_level=level,
            )
            self._maybe_mark_pending_market_substitution(pending, level)
            if self._pending_market_substitution is None:
                return
            # A crossed stop becomes a MARKET entry (decision d): it must
            # face the same deviation gate every market entry does — the
            # freshness check above already proved the quote is live, and
            # ``_check_entry_deviation`` reuses it.
        self._quote_metadata = await daemon._check_entry_deviation(
            self.adapter,
            self.deployment,
            self.signal,
            entry_price=self._entry_price,
            stop_loss=stop_loss,
            take_profit=self._take_profit,
        )

    def _maybe_mark_pending_market_substitution(
        self, pending: PendingEntrySpec, level: float
    ) -> None:
        """#527 review (decision d): a stop already crossed at placement.

        A buy stop at or below the current ask — or a sell stop at or above
        the current bid — would trigger immediately: the resting order is
        really a market entry. The signal is submitted as the market order
        it became (pending keys stripped at assembly) and the substitution
        is recorded, matching how the engine treats an already-crossed
        level. A marketable LIMIT is left alone — it simply fills.

        Accepted race (#605): the decision reads one quote and is not
        repeated, so the price can move before the order reaches the broker.
        Substituted, then the price moves back: the entry fills at market
        beside a level that is no longer crossed; the deviation gate that
        runs next bounds that quote against the entry, and the order carries
        its SL/TP. Not substituted, then the price crosses: the broker gets a
        stop beyond the market and triggers or rejects it. A re-check would
        only shorten the window, never close it.
        """
        if pending.order_type != "stop":
            return
        bid = self._quote_metadata.get("entry_quote_bid")
        ask = self._quote_metadata.get("entry_quote_ask")
        if bid is None or ask is None:
            return
        try:
            bid_f = float(bid)
            ask_f = float(ask)
        except (TypeError, ValueError):
            return
        buy = str(self.signal.action or "").strip().lower() == "buy"
        crossed = level <= ask_f if buy else level >= bid_f
        if not crossed:
            return
        self._pending_market_substitution = {
            "pending_entry_substitution": "stop_level_already_crossed",
            "pending_entry_substituted_order_type": pending.order_type,
            "pending_entry_substituted_level": level,
        }
        daemon.logger.warning(
            "Pending stop entry level already crossed at placement; "
            "submitting as a market entry",
            extra={
                "data": {
                    "deployment_id": str(self.deployment.id),
                    "symbol": self.signal.symbol,
                    "action": self.signal.action,
                    "pending_level": level,
                    "entry_quote_bid": bid_f,
                    "entry_quote_ask": ask_f,
                }
            },
        )

    def _step_assemble_order(self) -> None:
        if self._take_profit is None and self._unbounded_tp:
            daemon.logger.warning(
                "Submitting live order with explicitly unbounded take profit "
                "(exit on opposite signal)",
                extra={
                    "data": {
                        "deployment_id": str(self.deployment.id),
                        "symbol": self.signal.symbol,
                        TAKE_PROFIT_POLICY_METADATA_KEY: self._metadata.get(
                            TAKE_PROFIT_POLICY_METADATA_KEY
                        ),
                    }
                },
            )
        stop_loss = self._stop_loss
        assert stop_loss is not None  # the SL/TP guard refused without it
        self._metadata["entry_price"] = float(self._entry_price)
        self._metadata["stop_loss"] = float(stop_loss)
        self._metadata["resolved_stop_loss"] = float(stop_loss)
        # No surviving trailing mode owns its own take-profit exits; any
        # future mode that manages partial exits itself must restore the
        # conditional strip keyed to a per-mode flag.
        if self._take_profit is not None:
            self._metadata["take_profit"] = float(self._take_profit)
        else:
            self._metadata.pop("take_profit", None)
        for key in (
            *daemon._ENTRY_QUOTE_METADATA_KEYS,
            *daemon._PIP_VALUE_METADATA_KEYS,
        ):
            self._metadata.pop(key, None)
        # Overlay the resolved SL/TP onto the SIZED metadata. The sized
        # values for qty/explicit_qty/risk_* must win: letting incoming
        # metadata re-override them would let a signal's self-declared qty
        # bypass the risk sizing entirely.
        sizing_keys = frozenset({
            "qty",
            "explicit_qty",
            "risk_amount",
            "risk_percent",
            "risk_reward_ratio",
            "risk_timeframe",
            "current_positions",
            # Raw broker-unit overrides from the (untrusted) payload: on
            # entries the risk-sized 'qty' must reach the adapter unshadowed
            # (#79).
            "volume",
            "ctrader_volume",
        })
        preserved_metadata = {
            key: value
            for key, value in self._metadata.items()
            if key not in sizing_keys
        }
        # An entry never carries the exit markers to the adapter: a payload
        # ``exit_only``/``risk_sizing_mode`` would flip it to a reduce-only
        # order without SL/TP legs. Real exits return early via
        # ``prepare_exit_intent_order``, which stamps the markers itself.
        final_metadata = {
            key: value
            for key, value in {
                **self._sized_metadata,
                **preserved_metadata,
            }.items()
            if key not in daemon._ENTRY_STRIPPED_METADATA_KEYS
        }
        # The gate's and the pip value's figures are written last: a payload
        # value under one of these keys can neither shadow nor survive them.
        final_metadata.update(self._quote_metadata)
        final_metadata.update(self._pip_metadata)
        # ``exit_reprotection`` is adapter-owned crash-recovery state stamped
        # only on exits (#145): a payload value on an entry must never reach
        # persistence (#350 review).
        final_metadata.pop(daemon.EXIT_REPROTECTION_METADATA_KEY, None)
        # Likewise the stamp that ends a pending entry's expectation: only the
        # broker's proof (#579) or an operator's acknowledgement (#835) sets it.
        final_metadata.pop(PENDING_ENTRY_ENDED_AT_KEY, None)
        # And the late-fill alert's own mark: forged, it would silence it (#580).
        final_metadata.pop(PENDING_ENTRY_LATE_FILL_ALERTED_AT_KEY, None)
        substitution = self._pending_market_substitution
        if substitution is not None:
            # The order goes out as the market entry it already is: strip
            # every pending-contract key (including the quote record's
            # ``pending_entry_level``) so the persisted row and the adapter
            # both see a plain entry, and record why it was substituted.
            for key in PENDING_ENTRY_METADATA_KEYS:
                final_metadata.pop(key, None)
            final_metadata.update(substitution)
        # theoretical_price carries the resolved entry so an adapter that
        # places SL/TP as distances from it (cTrader) uses the distance that
        # was sized.
        self._prepared_signal = self._sized_signal.model_copy(
            update={
                "metadata": final_metadata,
                "theoretical_price": float(self._entry_price),
            }
        )
        # C1/B2: the risk-sized qty is binding — pass it explicitly so the
        # adapter sizes exactly zero times.
        self._prepared_qty = float(self._prepared_signal.metadata["qty"])

    # ── post_broker phase: re-checks after the broker awaits ─────────────────
    #
    # These are the same checks re-run at the points they ran before: after
    # ``check()`` returns (the broker reads inside it are the awaits a halt
    # can be written during), on the leased path again after the submission
    # claim, and once more after the pre-submit caps directly before
    # ``adapter.submit_order`` (the caps await broker reads of their own).
    # They are separate calls on purpose - merging them into ``check()``
    # would move the re-checks ahead of the awaits and reopen the TOCTOU
    # windows they exist to close.

    async def check_halt_recheck(self, account_id: str) -> Reject | None:
        """Re-run the entry-only halt check after broker awaits / the claim / caps.

        Entries only: the caller skips this for exits, because a halt must
        never trap an open position. Returns ``Reject`` carrying the
        ``LiveHaltError`` the old code raised; ``None`` means proceed.

        Post-broker steps must stay stateless with respect to the
        ``check()`` pipeline: this gate instance never ran ``check()``, so
        ``_resolved_balance``/``_sized_signal``/etc. are unset here.
        """
        try:
            await daemon.refuse_entry_while_halted(
                account_id,
                deployment_id=str(self.deployment.id),
                symbol=self.signal.symbol,
            )
        except daemon.LiveHaltError as exc:
            return Reject(reason="entry_halt_recheck", exc=exc)
        return None

    async def check_pre_submit_caps(
        self,
        prepared_signal: LiveSignal,
        prepared_qty: float,
        *,
        risk_config: Any,
    ) -> Allow | Reject:
        """The cap check immediately before the broker sees the order (#302).

        Independent of the sizing code that produced the order. The caller
        wraps this in ``order_not_submitted()`` so a refusal is provably
        pre-request, exactly as before. The caller runs the entry-only halt
        re-check right after this method, still before
        ``adapter.submit_order``. Like ``check_halt_recheck`` this runs on a
        gate that never ran ``check()`` - do not read the pre-broker pipeline
        attributes here.
        """
        try:
            qty = await daemon.enforce_pre_submit_caps(
                self.adapter,
                self.deployment,
                prepared_signal,
                qty=prepared_qty,
                risk_config=risk_config,
            )
        except Exception as exc:  # except-kind: money-decision
            return Reject(reason="pre_submit_caps", exc=exc)
        return Allow(qty=qty)
