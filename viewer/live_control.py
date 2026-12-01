"""Live-deployment control helpers: confirmation gates, audit, serialization.

Moved out of ``viewer/main.py`` (improvement-run proposal S07) as a pure move —
no behaviour change. The public names below are the module's interface;
``viewer.main`` keeps private aliases so existing callers and tests are
unaffected.

Every collaborator that used to be a ``viewer.main`` global is still resolved
on that module at call time (``_main().<name>``), so monkeypatching
``viewer.main`` behaves exactly as it did before the move. ``_main()`` must
only be called inside functions — never at module level, where the lazy
import would hit a partially initialized ``viewer.main``.

The routes call the ``viewer.main._x`` aliases, so patch ``viewer.main._x``,
not ``live_control.x``, to intercept a route.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request
from pydantic import BaseModel

from shared.database import LIVE_SUBMISSION_DRAIN_BUDGET_SECONDS

if TYPE_CHECKING:
    from shared.database import LiveDeploymentSubmissionClaim
    from shared.models import LiveControlConfirmation, LiveDeploymentConfig


def _main() -> Any:
    """The ``viewer.main`` module, resolved lazily to avoid an import cycle.

    Must return the live module on every call — never cache the result or
    resolved collaborators — so monkeypatches on ``viewer.main`` keep
    propagating into this module exactly as they did before the move.
    """
    import viewer.main

    return viewer.main


def live_control_actor(request: Request | None = None) -> str:
    """Who to attribute a live control to.

    There is no authentication on this platform, so this is attribution by
    claim, not proof. It is recorded rather than left blank because an
    unattributed change to a live deployment is worse than a self-declared one:
    "who did this" is answerable, and a wrong answer is visible.
    """
    header = None
    if request is not None:
        try:
            header = request.headers.get("X-Operator")
        except Exception:  # pragma: no cover - defensive
            header = None
    return str(header or "local-operator").strip() or "local-operator"


async def require_live_control_confirmation(
    *,
    action: str,
    deployment_id: str,
    confirmation: LiveControlConfirmation | None,
    request: Request | None,
) -> None:
    """Refuse a state-changing live control that was not explicitly confirmed.

    A confirmation dialog in the UI is not a control. The API is directly
    callable, by a script, a stale tab, or anything that can reach the port - so
    the constraint has to live here, on the server, or it constrains nothing but
    the UI's own politeness.

    Two things are checked, and the second is the one that matters. Presence
    alone is satisfied by a client that always sends the field; echoing the
    deployment id back proves the operator confirmed *this* row, which is the
    mistake that actually happens when several similar deployments are stacked
    in a list and the wrong one is deleted or re-pointed.

    A missing confirmation is reported as 428 Precondition Required rather than
    400, so a caller can tell "you did not confirm this" apart from "your
    payload was malformed" - the first is a deliberate step, not a bug.
    """
    if confirmation is None:
        await _main()._audit_live_control(
            action=action,
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={"reason": "no confirmation supplied"},
        )
        raise HTTPException(
            status_code=428,
            detail=(
                f"'{action}' changes live trading state and must be confirmed. "
                f"Send confirmation.confirmed_deployment_id='{deployment_id}'."
            ),
        )
    confirmed = str(confirmation.confirmed_deployment_id or "").strip()
    if confirmed != str(deployment_id).strip():
        await _main()._audit_live_control(
            action=action,
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={
                "reason": "confirmation named a different deployment",
                "confirmed_deployment_id": confirmed,
            },
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Confirmation does not match this deployment "
                f"(confirmed '{confirmed}', requested '{deployment_id}')."
            ),
        )


async def audit_live_control(
    *,
    action: str,
    target_type: str,
    target_id: str,
    request: Request | None = None,
    succeeded: bool = True,
    detail: dict[str, Any] | None = None,
) -> None:
    """Record one state-changing live control, success or refusal alike.

    A refused attempt is the more interesting half: it is how you find out that
    something was trying to arm a deployment it should not have been able to.

    Never raises. An audit write that could abort the operation it is recording
    would be a worse failure than the missing record, and
    ``record_live_control_audit`` already swallows its own database errors; this
    is the belt to that braces.
    """
    try:
        await asyncio.to_thread(
            _main().record_live_control_audit,
            action=action,
            target_type=target_type,
            target_id=target_id,
            actor=_main()._live_control_actor(request),
            succeeded=succeeded,
            detail=detail or {},
        )
    except Exception as exc:  # pragma: no cover - defensive
        _main().logger.warning("Could not audit a live control: %r", exc)


def log_live_endpoint_request(endpoint: str, **params: Any) -> None:
    _main().logger.debug(
        "Live API request params",
        extra={"data": {"endpoint": endpoint, "params": params}},
    )


def ensure_live_account_for_deployment(account_id: str) -> dict[str, Any]:
    existing_accounts = {
        account.id: account for account in _main().list_live_accounts()
    }
    current = existing_accounts.get(account_id)
    if current is not None:
        return _main()._serialize_live_account_payload(current)

    try:
        discovered_payload = _main()._cached_live_accounts_payload(force_refresh=True)
    except Exception as exc:
        _main().logger.warning(
            "Could not discover broker accounts while creating deployment",
            extra={"data": {"account_id": account_id, "error": str(exc)}},
        )
        discovered_payload = []

    discovered = next(
        (
            item
            for item in discovered_payload
            if str(item.get("id") or "").strip() == account_id
        ),
        None,
    )
    if isinstance(discovered, dict):
        broker = str(discovered.get("broker") or "").strip().lower() or "unknown"
        name = str(discovered.get("name") or "").strip() or account_id
        ctid = str(discovered.get("ctid") or "").strip() or None
        broker_login = (
            str(discovered.get("broker_login") or discovered.get("login") or "").strip() or None
        )
        account = _main().ensure_live_account(
            account_id,
            broker,
            name=name,
            ctid=ctid,
            broker_login=broker_login,
        )
        return _main()._serialize_live_account_payload(account)

    persisted = _main().get_live_account(account_id)
    if persisted is not None:
        return _main()._serialize_live_account_payload(persisted)

    raise HTTPException(
        status_code=400,
        detail=(
            f"Unknown live account '{account_id}'. Select an account from /api/live/accounts."
        ),
    )


def serialize_live_deployment_payload(
    deployment: LiveDeploymentConfig,
    broker_order_conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize one deployment for the API.

    ``broker_order_conflicts`` are this deployment's unresolved broker order id
    conflicts (#126), already grouped for it by the caller, or ``None`` when the
    caller did not read them. A deployment that is not ACTIVE *and* carries a
    conflict is reported as ``halted_for_broker_order_conflict``: that is the
    answer to "why is this paused" for a pause the operator did not set, and it
    is what the operator needs to see before they resume anything. Callers that
    did not read the conflicts pass the rows as an empty list rather than
    ``None`` when they want the key to be decisive.
    """
    # STOPPED is a request, not a fact. The daemon marks
    # `stopped_enforced_at` only after a *complete* cancel-and-flatten sweep, so
    # a STOPPED row without that stamp still has exposure at the broker. The
    # payload says so explicitly; a bare `status: STOPPED` is what let the
    # dashboard report a stop that had only partially happened.
    stopped_enforced_at = deployment.stopped_enforced_at
    exposure_may_be_open = (
        str(deployment.status or "").strip().upper() == "STOPPED"
        and stopped_enforced_at is None
    )
    entries_halt_marker = (deployment.settings or {}).get(
        _main().ENTRIES_HALT_SETTINGS_KEY
    )
    entries_halt_details = (
        entries_halt_marker if isinstance(entries_halt_marker, dict) else {}
    )
    # None means "this response did not read the conflict ledger", which is a different
    # statement from "there is none" - the same distinction that makes
    # `exposure_may_be_open` worth reporting. A create, update or re-point response never
    # reads conflicts, so it must not answer for them.
    read_conflicts = None if broker_order_conflicts is None else list(broker_order_conflicts)
    conflicts = None
    conflicts_truncated = False
    if read_conflicts is not None:
        # An HTTP payload has to be bounded, and a deployment with a pathological
        # conflict backlog must not drag the whole deployments list with it. So the
        # list is cut at the cap the dashboard already uses and the cut is *said*: a
        # silently shortened list would read as "these are all of them" to the operator
        # deciding whether to resolve, and the halt itself is unaffected - it is decided
        # by the presence of any conflict, never by the count.
        max_rows = _main().MAX_BROKER_ORDER_CONFLICT_ROWS
        conflicts = read_conflicts[:max_rows]
        conflicts_truncated = len(read_conflicts) > max_rows
    halted_for_conflict = bool(read_conflicts) and (
        str(deployment.status or "").strip().upper() != "ACTIVE"
    )
    payload = {
        "id": str(deployment.id),
        "strategy_name": deployment.strategy_name,
        "account_id": deployment.account_id,
        "symbols": deployment.symbols,
        "timeframe": deployment.timeframe,
        "status": deployment.status,
        "stopped_enforced_at": (
            stopped_enforced_at.isoformat() if stopped_enforced_at is not None else None
        ),
        "exposure_may_be_open": exposure_may_be_open,
        # (#126) broker order ids recorded as conflicting for this deployment's
        # signals: a broker order may exist that the ledger does not track. None when
        # this response did not read them (see above).
        "broker_order_conflicts": conflicts,
        "broker_order_conflicts_truncated": conflicts_truncated,
        "halted_for_broker_order_conflict": halted_for_conflict,
        "signal_source_type": deployment.signal_source_type,
        "signal_source_id": deployment.signal_source_id,
        "symbol_filter": deployment.symbol_filter,
        "signal_source": deployment.signal_source,
        "signal_config": deployment.signal_config,
        "settings": deployment.settings,
        # The broker-reconciliation entry halt lives in ``settings``; surface
        # it as a first-class flag so a deployment that is ACTIVE-but-not-
        # trading-entries is visible without reading the settings blob (#303).
        "entries_halted": _main().entries_halt_marker_is_halted(entries_halt_marker),
        "entries_halted_at": (
            entries_halt_details.get("at")
            if isinstance(entries_halt_details.get("at"), str)
            else None
        ),
        "entries_halted_by": (
            entries_halt_details.get("by")
            if isinstance(entries_halt_details.get("by"), str)
            else None
        ),
    }
    safe_payload = _main().redact_value(payload)
    return safe_payload if isinstance(safe_payload, dict) else {}


def resolve_live_deployment_signal_source(
    *,
    strategy_name: str,
    symbols: list[str],
    signal_config_payload: dict[str, Any],
) -> tuple[str, list[str], str, list[str], dict[str, Any]]:
    """Validate/normalize the signal-source inputs for a live deployment.

    Only ``internal`` remains: Discord signal ingestion was removed
    (maintainer decision 2026-11-26) and the endpoint refuses ``discord``
    before this runs. ``signal_source_id`` and ``symbol_filter`` come back
    empty: they belonged to the retired Discord routing inputs.
    """
    if not strategy_name:
        raise HTTPException(
            status_code=400,
            detail="strategy_name is required for internal signal source",
        )
    if not symbols:
        raise HTTPException(status_code=400, detail="At least one symbol is required")
    return "", [], strategy_name, symbols, signal_config_payload


#: Why a top-N deployment was created PAUSED instead of ACTIVE (#261). Two texts
#: because they ask different things of the operator: a broker-reported live
#: account is a decision to accept, an unanswered question is a check to make.
_PAUSE_REASON_LIVE = "the broker reports this account as live (non-demo)"
_PAUSE_REASON_UNKNOWN = "the broker could not assert that this account is demo"


def pause_non_demo_deployments(
    plan: Sequence[LiveDeploymentConfig],
    demo_flags: Mapping[str, bool | None],
) -> tuple[list[LiveDeploymentConfig], list[dict[str, Any]]]:
    """Create the non-demo rows of a top-N plan PAUSED instead of ACTIVE (#261).

    A bulk deploy is a one-shot action: it arms what it creates without the fresh
    broker re-verification the single-deployment activate path performs, so
    `activate` used to be the only route that could put an armed deployment on an
    account the broker does not report as demo. Only the daemon's demo-only block
    then stood between those rows and real money, and a single safeguard must not
    be what protects a live account. A maintainer activates the rows by hand
    instead, through the status endpoint, which re-verifies the account first.

    The account classification is the shared one: :func:`is_real_money` over the
    broker-reported flag, the same verdict the daemon's demo-only guard reaches
    for its adapter. An account the broker did not assert as demo - including one
    it could not answer for - is real money here too, so it fails closed. Demo
    accounts keep the ACTIVE status they were given, and a row that was requested
    PAUSED is never touched.

    Returns the plan as it will be created, and one entry per deployment paused
    here naming it and the reason, for the response and the log below.
    """
    deployments: list[LiveDeploymentConfig] = []
    paused: list[dict[str, Any]] = []
    labels: list[str] = []
    for deployment in plan:
        demo_flag = demo_flags.get(deployment.account_id)
        if deployment.status == "ACTIVE" and _main().is_real_money(demo_flag):
            reason = (
                _main()._PAUSE_REASON_LIVE
                if demo_flag is False
                else _main()._PAUSE_REASON_UNKNOWN
            )
            strategy_name = deployment.strategy_name
            account_id = str(deployment.account_id)
            paused.append(
                {
                    "strategy_name": strategy_name,
                    "account_id": account_id,
                    "reason": reason,
                }
            )
            labels.append(f"'{strategy_name}' on account '{account_id}' ({reason})")
            deployment = deployment.model_copy(update={"status": "PAUSED"})
        deployments.append(deployment)
    if paused:
        _main().logger.warning(
            "cTrader top-N deploy created %d deployment(s) PAUSED instead of "
            "ACTIVE, because a non-demo account is never armed by a bulk deploy "
            "(#261): %s. Activate them by hand once reviewed.",
            len(paused),
            "; ".join(labels),
            extra={"data": {"paused": paused}},
        )
    return deployments, paused


async def broker_reported_demo_flag(account_id: str) -> bool | None:
    """What broker discovery says about ``account_id``: demo, not demo, or unknown.

    The promotion gate's real-money verdict for deployment create and the
    cTrader top-N deploy (#165), and the account classification that decides
    whether that deploy may arm its rows (#261). It asks broker discovery
    directly, bypassing the 30 s discovery cache, so a broker that reclassifies
    the account is seen at once, as activation's re-verification sees it. It never
    reads the stored account row. ``None`` means discovery failed, did not return
    the account, or did not assert the flag; the gate treats that as real money.
    """
    try:
        discovered = await asyncio.to_thread(
            _main()._cached_live_accounts_payload, force_refresh=True
        )
    except Exception as exc:
        _main().logger.warning(
            "Broker discovery failed; the promotion gate treats the account as real money",
            extra={"data": {"account_id": account_id, "error": repr(exc)}},
        )
        return None
    for account in discovered:
        if str(account.get("id") or "") != str(account_id):
            continue
        if account.get("is_demo_asserted") is not True:
            return None
        return account.get("is_demo") is True
    return None


def promotion_gate_refusal(
    deployment: LiveDeploymentConfig, *, demo_flag: bool | None
) -> str | None:
    """The promotion gate's refusal for ``deployment``, or None when it passes.

    The single viewer-side call into :func:`enforce_promotion_gate`; create,
    activate and the cTrader top-N deploy all go through here.
    """
    try:
        _main().enforce_promotion_gate(
            deployment, real_money=_main().is_real_money(demo_flag)
        )
    except _main().StrategyNotPromotedError as exc:
        return str(exc)
    return None


def require_promotion_gate(
    deployment: LiveDeploymentConfig, *, demo_flag: bool | None
) -> None:
    refusal = _main()._promotion_gate_refusal(deployment, demo_flag=demo_flag)
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)


def validate_live_deployment_route(
    deployment: LiveDeploymentConfig, account_payload: dict[str, Any]
) -> None:
    """Run the shared routing check, mapping its refusal onto a 400.

    The accounts-env values are loaded here rather than left to the shared
    resolver's ``os.environ`` fallback: ``.accounts.env`` is never installed into
    the environment, so without them the per-route account number resolves empty
    and the check cannot run at all. ``account_broker_login`` is the
    *broker-reported* number, not the local account id - they are different
    identifier spaces, and comparing the local id would reject every correctly
    routed deployment.
    """
    from live_runner.accounts_env import DEFAULT_ACCOUNTS_ENV
    from live_runner.accounts_env import load as load_accounts_env_values

    try:
        accounts_env_values = load_accounts_env_values(DEFAULT_ACCOUNTS_ENV)
    except Exception as exc:
        # Same fallback the database layer uses: validation still runs and fails
        # closed for a route it can no longer resolve, but it is not silent.
        _main().logger.warning(
            "Could not load the accounts env for StockKit route validation: %s", exc
        )
        accounts_env_values = {}
    try:
        _main().validate_stockkit_deployment_route(
            deployment,
            account_broker_login=str(
                account_payload.get("broker_login") or account_payload.get("ctid") or ""
            ),
            accounts_env_values=accounts_env_values,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=_main()._public_value_error_detail(exc)
        ) from exc


class LiveSubmissionDrainOutcome(str, Enum):
    """What a PAUSE can honestly claim about orders that were already at the broker."""

    #: Every lease held when the status changed was released before its TTL.
    DRAINED = "DRAINED"
    #: A dispatcher still holds a live lease, so an order may still be in flight.
    IN_FLIGHT = "IN_FLIGHT"
    #: A lease expired without being released, so whether its order landed is
    #: unknown. Never reported as a clean drain.
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class LiveSubmissionDrainResult:
    outcome: LiveSubmissionDrainOutcome
    in_flight: int
    expired_unreleased: int

    @property
    def complete(self) -> bool:
        return self.outcome is LiveSubmissionDrainOutcome.DRAINED


async def drain_live_deployment_submissions(
    deployment_id: str,
    *,
    timeout_seconds: float = LIVE_SUBMISSION_DRAIN_BUDGET_SECONDS,
    initial_claims: Sequence[LiveDeploymentSubmissionClaim] | None = None,
) -> LiveSubmissionDrainResult:
    """Wait out the submission leases held when a status change was applied.

    The budget defaults to :data:`LIVE_SUBMISSION_DRAIN_BUDGET_SECONDS`, which is
    derived from the claim TTL so the drain can always outlast the lease it is
    waiting on. A drain that gave up before the lease expired would report "in
    flight" for perfectly healthy submissions.

    ``initial_claims`` is the inventory taken *before* the status write and seeds
    the ledger. Without it there is a window in which a lease could expire and be
    reaped by a later claim attempt before the first poll ever saw it, and the
    drain would then report a clean stop for a submission nobody observed. Seeds
    and observations together cover every lease: a lease taken after the snapshot
    is seen by the poll loop, and one that existed at the snapshot is accounted
    for by the ledger.

    The verdict is deliberately one-directional. ``DRAINED`` is returned only
    when every lease seen during the drain was still within its TTL at the
    moment it disappeared, i.e. it was released by a live claimor. A lease that
    was ever observed expired, or that vanished only after its TTL had passed, is
    reported as ``INDETERMINATE`` instead: the row disappearing proves nothing,
    because the reaper in ``claim_live_deployment_submission`` deletes exactly the
    same rows. Under-reporting progress is safe here; under-reporting the doubt
    is not, so an ambiguous end state can never be reported as a clean stop.
    Exactly one lease can exist per deployment (``UNIQUE(deployment_id)`` on the
    claim table), so a lease that is still live is the only thing worth waiting
    for.
    """
    deadline = asyncio.get_running_loop().time() + max(float(timeout_seconds), 0.0)
    expired_seen: set[str] = set()
    leases: dict[str, datetime] = {}
    for claim in initial_claims or ():
        leases[claim.token] = claim.expires_at
        if claim.expired:
            expired_seen.add(claim.token)
    drain_outcome = _main().LiveSubmissionDrainOutcome
    drain_result = _main().LiveSubmissionDrainResult
    while True:
        observed = await asyncio.to_thread(
            _main().list_live_deployment_submission_claims, deployment_id
        )
        present: dict[str, datetime] = {}
        for claim in observed:
            present[claim.token] = claim.expires_at
            if claim.expired:
                expired_seen.add(claim.token)
        # A lease that vanished after its own TTL lapsed was either reaped or
        # released too late to tell apart, so it can no longer vouch for a stop.
        for token, expires_at in leases.items():
            if token not in present and _main().utcnow_naive() >= expires_at:
                expired_seen.add(token)
        leases = present

        if not present:
            if expired_seen:
                return drain_result(
                    outcome=drain_outcome.INDETERMINATE,
                    in_flight=0,
                    expired_unreleased=len(expired_seen),
                )
            return drain_result(
                outcome=drain_outcome.DRAINED,
                in_flight=0,
                expired_unreleased=0,
            )
        # A lease that has already outlived its TTL settles the verdict on its
        # own: waiting cannot help, because a claimor that releases it later is
        # still indistinguishable from the reaper deleting it. Say so now rather
        # than holding the operator's request open for the whole budget.
        if all(token in expired_seen for token in present):
            return drain_result(
                outcome=drain_outcome.INDETERMINATE,
                in_flight=0,
                expired_unreleased=len(expired_seen),
            )
        if asyncio.get_running_loop().time() >= deadline:
            if expired_seen:
                return drain_result(
                    outcome=drain_outcome.INDETERMINATE,
                    in_flight=len([t for t in present if t not in expired_seen]),
                    expired_unreleased=len(expired_seen),
                )
            return drain_result(
                outcome=drain_outcome.IN_FLIGHT,
                in_flight=len(present),
                expired_unreleased=0,
            )
        await asyncio.sleep(0.05)


async def reverify_account_against_broker(account_id: str) -> bool:
    """Ask the broker whether ``account_id`` is still a demo account.

    Returns True only when discovery positively reports the account as demo and
    the fresh verification is persisted. Any error, missing account, or non-demo
    answer returns False so the caller fails closed.
    """
    try:
        discovered = await asyncio.to_thread(_main()._discover_live_accounts_payload)
    except Exception as exc:
        _main().logger.error(
            "Broker re-verification failed; refusing activation",
            extra={"data": {"account_id": account_id, "error": repr(exc)}},
        )
        return False

    for account in discovered:
        if str(account.get("id") or "") != str(account_id):
            continue
        if not bool(account.get("is_demo")):
            _main().logger.error(
                "Broker reports account is not a demo account; refusing activation",
                extra={"data": {"account_id": account_id}},
            )
            return False
        return True

    _main().logger.error(
        "Broker discovery did not return the account; refusing activation",
        extra={"data": {"account_id": account_id}},
    )
    return False


# ── Kill switch (#300) ───────────────────────────────────────────────────────
#
# The viewer's half of the operator halt. What it writes is the same row the CLI
# writes and the daemon reads before every entry and on every tick, so a halt
# from the dashboard holds across a restart exactly like one from a shell.


class LiveKillSwitchHaltRequest(BaseModel):
    """Halt one scope. ``scope`` is 'global' or a live account id."""

    scope: str
    #: One of the modes `live_runner.kill_switch` defines. Validated here rather
    #: than left to the database, so a typo is a 400 the UI can show instead of a
    #: refusal from a layer the caller cannot see.
    mode: str
    reason: str = ""
    #: Required only for the modes that move money: `orders` cancels working
    #: orders and `flatten` closes positions. A plain `entries` halt refuses new
    #: entries and can cost nothing, so it must stay one click in an incident -
    #: a confirmation gate on the emergency control would be the wrong trade.
    confirmed_scope: str | None = None


class LiveKillSwitchResumeRequest(BaseModel):
    """Lift the halt on one scope. Confirmed, because it re-enables trading."""

    scope: str
    confirmed_scope: str | None = None


async def require_kill_switch_confirmation(
    *,
    action: str,
    scope: str,
    confirmed_scope: str | None,
    request: Request | None,
    why: str,
) -> None:
    """Refuse a money-moving kill-switch control that was not confirmed.

    The scope is echoed back, for the same reason the deployment confirmation
    echoes the deployment id: naming the scope proves the operator confirmed
    *this* account, which is the mistake that happens when several accounts are
    stacked in a list. 428 rather than 400, so a caller can tell "you did not
    confirm this" from "your payload was malformed".
    """
    if confirmed_scope is None:
        await _main()._audit_live_control(
            action=action,
            target_type="live_kill_switch",
            target_id=scope,
            request=request,
            succeeded=False,
            detail={"reason": "no confirmation supplied"},
        )
        raise HTTPException(
            status_code=428,
            detail=f"'{action}' {why} Send confirmed_scope='{scope}'.",
        )
    if str(confirmed_scope).strip() != scope:
        await _main()._audit_live_control(
            action=action,
            target_type="live_kill_switch",
            target_id=scope,
            request=request,
            succeeded=False,
            detail={
                "reason": "confirmation named a different scope",
                "confirmed_scope": str(confirmed_scope),
            },
        )
        raise HTTPException(
            status_code=409,
            detail=(
                f"Confirmation does not match this scope (confirmed "
                f"'{confirmed_scope}', requested '{scope}')."
            ),
        )


async def kill_switch_details(state: Any) -> list[dict[str, Any]]:
    """Every halted scope with the history its row carries, for the payload.

    The mode is the one the state read already captured, so the payload's two
    views cannot describe two different observations of a halt someone escalated
    in between. A history read that fails is marked as such rather than allowed to
    fail the whole response: the state above it is the answer the caller asked
    for, and "history unavailable" is distinguishable from "no history".
    """
    details: list[dict[str, Any]] = []
    for scope in state.halted_scopes():
        mode = state.halts[scope].value
        try:
            record = await asyncio.to_thread(_main().get_live_kill_switch_state, scope)
        except Exception as exc:
            _main().logger.warning(
                "Could not read the halt history for scope %s",
                scope,
                extra={"data": {"scope": scope, "error": repr(exc)}},
            )
            details.append(
                {
                    "scope": scope,
                    "mode": mode,
                    "halted_at": None,
                    "halted_by": "unknown",
                    "reason": "",
                    "history_available": False,
                }
            )
            continue
        details.append(
            {
                "scope": scope,
                "mode": mode,
                "halted_at": record.halted_at if record is not None else None,
                "halted_by": record.halted_by if record is not None else "unknown",
                "reason": record.reason if record is not None else "",
                "history_available": True,
            }
        )
    return details


async def live_kill_switch_state_payload(state: Any = None) -> dict[str, Any]:
    """The halt state as the daemon enforces it, plus each scope's history.

    An already-read ``state`` is reused so a caller can answer from the same
    observation it just acted on rather than racing a second read.
    """
    resolved = (
        state
        if state is not None
        else await asyncio.to_thread(_main().read_kill_switch_state)
    )
    return {
        **_main().kill_switch_payload(resolved),
        "halt_details": await _main()._kill_switch_details(resolved),
    }
