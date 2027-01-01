"""Viewer ``live`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
import gzip
import json
import math
from datetime import (
    datetime,
    timezone,
)
from typing import Any

import pandas as pd
from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    Response,
)
from sqlmodel import SQLModel

from live_runner.accounts_store import (
    list_live_balances,
    read_live_balance_curve,
    upsert_live_accounts,
)
from live_runner.broker_order_conflicts import (
    CONFLICT_SCAN_LIMIT,
    resolve_broker_order_conflicts,
)
from live_runner.broker_reconciliation import load_reconciliation_report
from live_runner.control_state import (
    clear_live_kill_switch,
    list_live_control_audit,
    set_live_kill_switch,
)
from live_runner.ctrader_deployment import build_ctrader_deployment_plan
from live_runner.deployment_settings import refuse_unknown_deployment_settings
from live_runner.deployment_validation import (
    validate_deployment,
    validate_deployment_write,
)
from live_runner.deployments_store import (
    LiveDeploymentChangedError,
    LiveDeploymentInUseError,
    LiveDeploymentSnapshot,
    LiveDeploymentSubmissionClaim,
    UnresolvedOldAccountOrdersError,
    create_live_deployment,
    delete_live_deployment,
    get_live_deployment,
    get_live_deployment_snapshot,
    list_live_deployment_submission_claims,
    pause_active_live_deployment,
    update_live_deployment_account,
    update_live_deployment_status,
)
from live_runner.kill_switch import (
    KillSwitchMode,
    read_kill_switch_state,
)
from live_runner.ledger.store import (
    deployments_with_broker_order_conflicts,
    list_live_signal_rejections,
)
from live_runner.signal_sources.execution_timing import timeframe_seconds
from shared.broker_facts import KNOWN_BROKER_NAMES
from shared.logging import redact_text
from shared.models import (
    LiveAccountConfig,
    LiveControlConfirmation,
    LiveDeploymentAccountUpdateRequest,
    LiveDeploymentCreateRequest,
    LiveDeploymentStatusUpdateRequest,
)
from viewer import http_helpers as _vh
from viewer import (
    live_control,
    live_deployment_stats,
    live_stats,
)
from viewer.http_helpers import logger

accounts_router = APIRouter()

router = APIRouter()


_live_control_actor = live_control.live_control_actor

_require_live_control_confirmation = live_control.require_live_control_confirmation

_audit_live_control = live_control.audit_live_control

_log_live_endpoint_request = live_control.log_live_endpoint_request

_ensure_live_account_for_deployment = live_control.ensure_live_account_for_deployment

_serialize_live_deployment_payload = live_control.serialize_live_deployment_payload

_resolve_live_deployment_signal_source = live_control.resolve_live_deployment_signal_source

_PAUSE_REASON_LIVE = live_control._PAUSE_REASON_LIVE

_PAUSE_REASON_UNKNOWN = live_control._PAUSE_REASON_UNKNOWN

_pause_non_demo_deployments = live_control.pause_non_demo_deployments

_broker_reported_demo_flag = live_control.broker_reported_demo_flag

_promotion_gate_refusal = live_control.promotion_gate_refusal

_require_promotion_gate = live_control.require_promotion_gate

LiveSubmissionDrainOutcome = live_control.LiveSubmissionDrainOutcome

LiveSubmissionDrainResult = live_control.LiveSubmissionDrainResult

_drain_live_deployment_submissions = live_control.drain_live_deployment_submissions

_reverify_account_against_broker = live_control.reverify_account_against_broker

LiveKillSwitchHaltRequest = live_control.LiveKillSwitchHaltRequest

LiveKillSwitchResumeRequest = live_control.LiveKillSwitchResumeRequest

_require_kill_switch_confirmation = live_control.require_kill_switch_confirmation

_kill_switch_details = live_control.kill_switch_details

_live_kill_switch_state_payload = live_control.live_kill_switch_state_payload

class CTraderTopDeployRequest(SQLModel):
    limit: int = 5
    activate: bool = False
    dry_run: bool = True

def _serialize_live_account_payload(account: Any) -> dict[str, Any]:
    broker_login = getattr(account, "broker_login", None)
    ctid = getattr(account, "ctid", None)
    normalized_login = str(broker_login).strip() if broker_login else None
    return {
        "id": account.id,
        "broker": account.broker,
        "name": account.name,
        "broker_login": normalized_login,
        "login": normalized_login,
        "ctid": str(ctid).strip() if ctid else None,
    }

MAX_BROKER_ORDER_CONFLICT_ROWS = 20

def _broker_order_conflict_health(
    grouped: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Fleet-wide unresolved broker order id conflicts (#126), for the dashboard.

    Same read as :func:`live_runner.broker_order_conflicts.check_broker_order_conflicts`,
    kept here because the payload caps how many rows it carries: the daemon loop wants
    every one, a dashboard wants the shape of the problem.

    ``grouped`` is the already-read mapping. The dashboard needs it anyway to annotate
    its ACTIVE rows, and the read is a full scan of the signal table, so a caller that
    has it passes it rather than scanning twice for one response.
    """
    if grouped is None:
        grouped = deployments_with_broker_order_conflicts(limit=CONFLICT_SCAN_LIMIT)
    conflicts = [conflict for rows in grouped.values() for conflict in rows]
    return {
        "status": "error" if conflicts else "ok",
        "deployment_ids": sorted(grouped),
        "conflicts": conflicts[:MAX_BROKER_ORDER_CONFLICT_ROWS],
        "truncated": len(conflicts) > MAX_BROKER_ORDER_CONFLICT_ROWS,
    }

def _accounts_env_values_for_validation() -> dict[str, str]:
    """The ``.accounts.env`` values deployment validation resolves routes with.

    Same fallback the database layer uses: validation still runs and fails
    closed for a route it can no longer resolve, but it is not silent.
    """
    from live_runner.accounts_env import DEFAULT_ACCOUNTS_ENV
    from live_runner.accounts_env import load as load_accounts_env_values

    try:
        return load_accounts_env_values(DEFAULT_ACCOUNTS_ENV)
    except Exception as exc:
        logger.warning(
            "Could not load the accounts env for StockKit route validation: %s", exc
        )
        return {}

@accounts_router.get("/api/live/accounts")
async def get_live_accounts() -> list[dict[str, Any]]:
    _log_live_endpoint_request("/api/live/accounts")
    discovered = await asyncio.to_thread(_vh._cached_live_accounts_payload)
    # Persist what discovery just learned: the guarded account re-point
    # operates on stored account rows, so an account that was only ever seen in
    # a discovery response could not be a deployment target.
    #
    # Only fields discovery actually reported are forwarded. `is_demo` is
    # deliberately not written here: the stored flag is owned by the arming
    # path, and a read that guessed at it would be a write with side effects.
    persisted: list[LiveAccountConfig] = []
    for item in discovered:
        broker = str(item.get("broker") or "").strip().lower()
        account_id = str(item.get("id") or "").strip()
        if broker not in KNOWN_BROKER_NAMES or not account_id:
            continue
        persisted.append(
            LiveAccountConfig(
                id=account_id,
                broker=broker,
                name=str(item.get("name") or account_id),
                broker_login=str(item.get("broker_login") or item.get("login") or "").strip()
                or None,
                ctid=str(item.get("ctid") or "").strip() or None,
            )
        )
    if persisted:
        try:
            await asyncio.to_thread(upsert_live_accounts, persisted)
        except Exception as exc:  # pragma: no cover - defensive
            # Discovery already succeeded; failing to write the rows must not turn
            # the read into a 500. The accounts are still returned, and the next
            # call retries the upsert.
            logger.warning(
                "Could not persist the discovered live accounts",
                extra={"data": {"accounts": len(persisted), "error": repr(exc)}},
            )
    return discovered

@router.get(_vh.LIVE_DEPLOYMENTS_PATH)
async def get_live_deployments() -> list[dict[str, Any]]:
    _log_live_endpoint_request(_vh.LIVE_DEPLOYMENTS_PATH)
    deployments, conflicts_by_deployment = await asyncio.gather(
        asyncio.to_thread(_vh.list_live_deployments),
        # The shared scan limit, not the database default: a deployment halted by a
        # conflict older than the 200-row default would report no conflict and no halt
        # reason, which is the one fact this payload exists to carry.
        asyncio.to_thread(deployments_with_broker_order_conflicts, CONFLICT_SCAN_LIMIT),
    )
    return [
        _serialize_live_deployment_payload(
            # Read, and none: an empty list. `None` means the ledger was not read at
            # all (see the serializer), which is a different answer to give.
            deployment,
            conflicts_by_deployment.get(str(deployment.id), []),
        )
        for deployment in deployments
    ]

@router.get("/api/live/reconciliation")
async def get_live_broker_reconciliation() -> dict[str, Any]:
    """Latest periodic broker-reconciliation report (#303), read-only."""
    _log_live_endpoint_request("/api/live/reconciliation")
    return await asyncio.to_thread(load_reconciliation_report)

def _dashboard_account_payloads(
    accounts: list[Any],
    stats_list: list[dict[str, Any]],
    trades_payloads: list[dict[str, Any]],
    account_payloads: list[dict[str, Any]],
    recent_fills: list[dict[str, Any]],
) -> float | None:
    """Build per-account dashboard rows; return the fleet equity total.

    Unknown stays unknown: an account whose equity the stats payload could
    not measure makes the fleet total unknown too, never a smaller sum (G22).
    """
    total_equity: float | None = 0.0
    for account, stats, trades_payload in zip(accounts, stats_list, trades_payloads, strict=True):
        equity = _vh._optional_float(stats.get("current_equity"))
        if equity is None:
            total_equity = None
        elif total_equity is not None:
            total_equity += equity
        account_payloads.append(
            {
                **_serialize_live_account_payload(account),
                "current_equity": equity,
                "current_balance": _vh._optional_float(stats.get("current_balance")),
                # None means "unknown" (an unusable fill price), not zero: pass it through.
                "total_trades": stats["total_trades"] if "total_trades" in stats else 0,
                "total_pnl": stats["total_pnl"] if "total_pnl" in stats else 0.0,
            }
        )
        recent_fills.extend(trades_payload.get("trades", [])[:10])
    return total_equity


@router.get("/api/live/dashboard")
async def get_live_dashboard() -> dict[str, Any]:
    _log_live_endpoint_request("/api/live/dashboard")
    accounts, deployments = await asyncio.gather(
        asyncio.to_thread(_vh.list_live_accounts),
        asyncio.to_thread(_vh.list_live_deployments),
    )
    account_payloads: list[dict[str, Any]] = []
    active_strategies: list[dict[str, Any]] = []
    recent_fills: list[dict[str, Any]] = []
    active_deployments = [
        deployment for deployment in deployments if str(deployment.status).upper() == "ACTIVE"
    ]
    conflicts_by_deployment = await asyncio.to_thread(
        deployments_with_broker_order_conflicts, CONFLICT_SCAN_LIMIT
    )

    # Fetch stats and trades for all accounts concurrently instead of
    # serially awaiting a full stats+trades scan per account.
    stats_list = await asyncio.gather(
        *(
            asyncio.to_thread(live_stats.live_account_stats_payload, account.id)
            for account in accounts
        )
    )
    trades_payloads = await asyncio.gather(
        *(_vh._live_trades_payload(account.id) for account in accounts)
    )
    # Read once for the whole dashboard: the conflict ledger is fleet-wide state, not
    # per-account state (#126), and this response already needs the grouping to
    # annotate its own rows.
    conflict_health = _broker_order_conflict_health(conflicts_by_deployment)

    # Both payload lists come from `asyncio.gather` over the same `accounts`
    # comprehension, so all three are the same length; `strict=True` turns a
    # dropped gather result into an error instead of into another account's
    # trades being shown under this one.
    total_equity = _dashboard_account_payloads(
        accounts, stats_list, trades_payloads, account_payloads, recent_fills
    )

    for deployment in active_deployments:
        account_equity = next(
            (
                item.get("current_equity")
                for item in account_payloads
                if item.get("id") == deployment.account_id
            ),
            None,
        )
        allocation = (
            account_equity / total_equity
            if account_equity is not None
            and total_equity is not None
            and total_equity > 0
            and account_equity > 0
            else None
        )
        active_strategies.append(
            {
                **_serialize_live_deployment_payload(
                    deployment,
                    conflicts_by_deployment.get(str(deployment.id), []),
                ),
                "capital_allocation": (
                    round(allocation, 6) if allocation is not None else None
                ),
                "account_equity": (
                    round(account_equity, 2) if account_equity is not None else None
                ),
            }
        )

    recent_fills.sort(key=lambda item: str(item.get("execution_timestamp") or ""), reverse=True)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "accounts": account_payloads,
        "active_strategies": active_strategies,
        # (#126) Fleet health for the one failure a dashboard of ACTIVE rows cannot
        # show: a deployment halted because a duplicate live signal carried a broker
        # order id the ledger does not track is not in `active_strategies` at all, so
        # the conflict has to be reported on its own or the halt is invisible.
        "broker_order_conflicts": conflict_health,
        "capital": {
            "total_equity": (
                round(total_equity, 2) if total_equity is not None else None
            ),
            "active_account_count": len(account_payloads),
            "active_strategy_count": len(active_strategies),
        },
        "recent_fills": recent_fills[:25],
    }

@router.post(
    "/api/live/deployments/ctrader/top5",
    responses={409: {"description": "A deployment is refused by the promotion gate (#165)"}},
)
async def deploy_top_ctrader_strategies(payload: CTraderTopDeployRequest) -> dict[str, Any]:
    limit = max(1, min(int(payload.limit or 5), 20))
    status = "ACTIVE" if payload.activate else "PAUSED"
    _log_live_endpoint_request(
        "/api/live/deployments/ctrader/top5",
        limit=limit,
        status=status,
        dry_run=payload.dry_run,
    )
    backtests, accounts = await asyncio.gather(
        asyncio.to_thread(_vh.list_backtest_metadata_rows),
        asyncio.to_thread(_vh.list_live_accounts),
    )
    plan = build_ctrader_deployment_plan(
        backtests=backtests,
        accounts=accounts,
        limit=limit,
        status=status,
    )
    if not plan:
        raise HTTPException(
            status_code=400,
            detail="No eligible cTrader account or backtest candidates found",
        )

    # Promotion gate (#165), before the dry-run return on purpose: a plan that
    # could not be deployed must not be presented as deployable. Its verdict does
    # not depend on the status, so the pause below is free to change it afterwards.
    demo_flags: dict[str, bool | None] = {}
    for deployment in plan:
        if deployment.account_id not in demo_flags:
            demo_flags[deployment.account_id] = await _broker_reported_demo_flag(
                deployment.account_id
            )
        _require_promotion_gate(deployment, demo_flag=demo_flags[deployment.account_id])

    # #261, and before the dry-run return on purpose as well: a preview showing
    # ACTIVE rows would advertise a deploy the account cannot have.
    plan, paused_as_real_money = _pause_non_demo_deployments(plan, demo_flags)

    if payload.dry_run:
        return {
            "status": "planned",
            "dry_run": True,
            "deployments": [_serialize_live_deployment_payload(item) for item in plan],
            "paused_as_real_money": paused_as_real_money,
        }

    created: list[dict[str, Any]] = []
    for deployment in plan:
        try:
            # No explicit validate_deployment_write here: create_live_deployment
            # runs the same rule functions inside the DB write path, and the
            # validation matrix test pins the two compositions against drift.
            created_deployment = await asyncio.to_thread(create_live_deployment, deployment)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
        created.append(_serialize_live_deployment_payload(created_deployment))
    return {
        "status": "created",
        "dry_run": False,
        "deployments": created,
        "paused_as_real_money": paused_as_real_money,
    }

@router.post(
    _vh.LIVE_DEPLOYMENTS_PATH,
    status_code=201,
    responses={
        400: {
            "description": "The payload is refused (retired source, bad fields or config)"
        },
        409: {"description": "The deployment is refused by the promotion gate (#165)"},
    },
)
async def create_live_deployment_endpoint(
    payload: LiveDeploymentCreateRequest,
) -> dict[str, Any]:
    signal_source_type = str(
        payload.signal_source_type or payload.signal_source or "internal"
    ).strip().lower()
    _log_live_endpoint_request(
        _vh.LIVE_DEPLOYMENTS_PATH,
        strategy_name=payload.strategy_name,
        account_id=payload.account_id,
        symbols=payload.symbols,
        timeframe=payload.timeframe,
        signal_source_type=signal_source_type,
        signal_source_id=payload.signal_source_id,
        symbol_filter=payload.symbol_filter,
    )
    if signal_source_type == "discord":
        raise HTTPException(
            status_code=400,
            detail="signal_source 'discord' is retired: Discord signal ingestion was removed",
        )
    if signal_source_type != "internal":
        raise HTTPException(status_code=400, detail="signal_source_type must be 'internal'")

    account_payload = await asyncio.to_thread(_ensure_live_account_for_deployment, payload.account_id)
    inferred_broker = str(account_payload.get("broker", "")).strip().lower()
    if inferred_broker not in KNOWN_BROKER_NAMES:
        raise HTTPException(status_code=400, detail="Unknown broker for account")

    strategy_name = str(payload.strategy_name or "").strip()
    symbols = [
        str(symbol).strip().upper()
        for symbol in (payload.symbols or [])
        if str(symbol).strip()
    ]
    symbol_filter = [
        str(symbol).strip().upper()
        for symbol in (payload.symbol_filter or [])
        if str(symbol).strip()
    ]
    signal_source_id = str(payload.signal_source_id or "").strip()
    signal_config_payload = dict(payload.signal_config or {})
    signal_processor_name = str(signal_config_payload.get("signal_processor") or "").strip().lower()
    if signal_processor_name:
        try:
            _vh.get_signal_processor(signal_processor_name, {})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
        signal_config_payload["signal_processor"] = signal_processor_name

    (
        signal_source_id,
        symbol_filter,
        strategy_name,
        symbols,
        signal_config_payload,
    ) = _resolve_live_deployment_signal_source(
        strategy_name=strategy_name,
        symbols=symbols,
        signal_config_payload=signal_config_payload,
    )

    try:
        deployment = _vh.LiveDeploymentConfig(
            strategy_name=strategy_name,
            account_id=payload.account_id,
            symbols=symbols,
            timeframe=payload.timeframe,
            status="ACTIVE",
            signal_source_type=signal_source_type,
            signal_source_id=signal_source_id or None,
            symbol_filter=symbol_filter,
            signal_source=signal_source_type,
            signal_config=signal_config_payload,
            settings=payload.settings or {},
        )
    except ValueError as exc:
        # Model-level config rejections (e.g. #150 trailing override) are
        # client errors, not a 500.
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    # G05: the create entry point validates through the one deployment
    # validator - entry-gate/cap/breaker/reconciliation settings, the StockKit
    # route and the per-broker trailing mode included - instead of each check
    # being spelled out here. The account is the one
    # ``_ensure_live_account_for_deployment`` just verified (persisted or
    # freshly discovered), so validation sees the same identity the rest of
    # the endpoint does. Model-level config rejections and invalid settings
    # are client errors, not a 500.
    try:
        account_config = LiveAccountConfig(
            id=str(account_payload.get("id") or payload.account_id),
            broker=str(account_payload.get("broker") or ""),
            name=str(account_payload.get("name") or ""),
            broker_login=(
                account_payload.get("broker_login") or account_payload.get("login")
            ),
            ctid=account_payload.get("ctid"),
        )
        validate_deployment_write(
            deployment,
            account_config,
            accounts_env_values=_accounts_env_values_for_validation(),
        )
        # #755: a mistyped limit must not be stored as if it applied. Last, so a
        # rule that refuses a key for its own reason reports that reason.
        refuse_unknown_deployment_settings(deployment.settings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    # Promotion gate (#165). A deployment is created ACTIVE, so this is a
    # deploy action in its own right, not only a record being written.
    _require_promotion_gate(
        deployment, demo_flag=await _broker_reported_demo_flag(deployment.account_id)
    )
    try:
        created = await asyncio.to_thread(create_live_deployment, deployment)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    return _serialize_live_deployment_payload(created)

@router.put(
    "/api/live/deployments/{deployment_id}/status",
    responses={
        400: {
            "description": (
                "Activation is refused because the stored deployment failed "
                "validation"
            )
        },
        409: {
            "description": (
                "Activation is refused because the deployment is STOPPED, cannot "
                "trade or was changed during the checks, by the promotion gate "
                "(#165) or by an unresolved broker order id conflict (#126)"
            )
        },
    },
)
async def update_live_deployment_status_endpoint(
    deployment_id: str,
    payload: LiveDeploymentStatusUpdateRequest,
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    _log_live_endpoint_request(
        "/api/live/deployments/{deployment_id}/status",
        deployment_id=deployment_id,
        status=payload.status,
    )
    requested_status = str(payload.status or "").strip().upper()
    pending_claims: list[LiveDeploymentSubmissionClaim] = []
    checked: LiveDeploymentSnapshot | None = None

    await _require_live_control_confirmation(
        action="deployment.status",
        deployment_id=deployment_id,
        confirmation=payload.confirmation,
        request=request,
    )

    if requested_status == "ACTIVE":
        checked = await asyncio.to_thread(get_live_deployment_snapshot, deployment_id)
        if checked is None:
            raise HTTPException(status_code=404, detail="Live deployment not found")
        deployment = checked.deployment

        # Only a paused deployment resumes. A stop cancels orders and flattens in the
        # daemon's next passes, and re-arming would call that off half-way.
        if deployment.status == "STOPPED":
            stopped_reason = (
                "This deployment is STOPPED and cannot be resumed; only a PAUSED "
                "deployment can. Create a new deployment to trade it again."
            )
            await _audit_live_control(
                action="deployment.status",
                target_type="live_deployment",
                target_id=deployment_id,
                request=request,
                succeeded=False,
                detail={
                    "requested_status": requested_status,
                    "reason": stopped_reason,
                    "account_id": str(deployment.account_id or ""),
                },
            )
            raise HTTPException(status_code=409, detail=stopped_reason)

        # Fail closed (#126): a deployment that still carries a broker order id conflict is
        # halted, and this endpoint is the documented way back - so it must not be the way
        # *out*. Writing ACTIVE here re-opens ENTRY_DISPATCH_STATUSES and the submission
        # claim immediately, while `enforce_broker_order_conflict_halts` only re-pauses it
        # on the next service-sync tick: an entry accepted inside that window is a live
        # order on a deployment whose broker exposure the ledger cannot explain. One extra
        # read per operator action, on a path that is about to spend broker round-trips.
        recorded_conflicts = await asyncio.to_thread(
            deployments_with_broker_order_conflicts, CONFLICT_SCAN_LIMIT
        )
        conflicting_ids = sorted(
            {
                str(conflicting_id)
                for conflict in recorded_conflicts.get(deployment_id, [])
                for conflicting_id in conflict["conflicting_broker_order_ids"]
            }
        )
        if conflicting_ids:
            await _audit_live_control(
                action="deployment.status",
                target_type="live_deployment",
                target_id=deployment_id,
                request=request,
                succeeded=False,
                detail={
                    "requested_status": requested_status,
                    "reason": "unresolved broker order id conflict",
                    "account_id": str(deployment.account_id or ""),
                    "conflicting_broker_order_ids": conflicting_ids,
                },
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "This deployment is halted for an unresolved broker order id "
                    f"conflict (conflicting ids: {', '.join(conflicting_ids)}). An "
                    "untracked broker order may exist, so it cannot be activated. "
                    "Reconcile the conflicting id with the broker, then clear it with "
                    f"POST /api/live/deployments/{deployment_id}/broker-order-conflicts/resolve"
                    " before resuming."
                ),
            )

        # Check what can actually trade before spending a broker round-trip on
        # it. An internal-source deployment is traded by the internal strategy
        # runner only when it opted in and its strategy resolves; ask the
        # runner's own predicate against the ACTIVE row this write would create
        # (#785). A 409 naming that reason is far more actionable than a broker
        # error, and the account/promotion gates below still apply to the rows
        # the runner can trade.
        if "internal" in (deployment.signal_source_type, deployment.signal_source):
            from live_runner.internal_strategy_runner import (
                internal_runner_untradeable_reason,
            )

            internal_reason = internal_runner_untradeable_reason(
                deployment.model_copy(update={"status": "ACTIVE"})
            )
            if internal_reason is not None:
                await _audit_live_control(
                    action="deployment.status",
                    target_type="live_deployment",
                    target_id=deployment_id,
                    request=request,
                    succeeded=False,
                    detail={
                        "requested_status": requested_status,
                        "reason": internal_reason,
                        "account_id": str(deployment.account_id or ""),
                    },
                )
                raise HTTPException(
                    status_code=409,
                    detail=internal_reason,
                )

        # A retired source (discord) can never produce a signal either; refuse
        # it with the policy's own reason instead of spending broker
        # round-trips on a deployment that is recognised but inert.
        from live_runner.deployment_policy import (
            RETIRED_DISCORD_SIGNAL_SOURCE,
            normalize_signal_source,
            untradeable_signal_source_reason,
        )

        untradeable_reason = untradeable_signal_source_reason(deployment.signal_source)
        if (
            untradeable_reason is not None
            and normalize_signal_source(deployment.signal_source)
            == RETIRED_DISCORD_SIGNAL_SOURCE
        ):
            await _audit_live_control(
                action="deployment.status",
                target_type="live_deployment",
                target_id=deployment_id,
                request=request,
                succeeded=False,
                detail={
                    "requested_status": requested_status,
                    "reason": untradeable_reason,
                    "account_id": str(deployment.account_id or ""),
                },
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "This deployment cannot trade: "
                    f"{untradeable_reason} Arming it would report it as trading "
                    "while it never can."
                ),
            )

        # G05: resuming is a deployment activation like create, so the stored
        # row re-runs the one deployment validator against its current account
        # before any broker round-trip. A row create would refuse cannot be
        # armed through resume either - except for the write-only
        # processor-config rule (#800), which must not strand a stored row.
        account_config = await asyncio.to_thread(
            _vh.get_live_account, deployment.account_id
        )
        try:
            validate_deployment(
                deployment,
                account_config,
                accounts_env_values=_accounts_env_values_for_validation(),
            )
        except ValueError as exc:
            reason = _vh._public_value_error_detail(exc)
            await _audit_live_control(
                action="deployment.status",
                target_type="live_deployment",
                target_id=deployment_id,
                request=request,
                succeeded=False,
                detail={
                    "requested_status": requested_status,
                    "reason": reason,
                    "account_id": str(deployment.account_id or ""),
                },
            )
            raise HTTPException(status_code=400, detail=reason) from exc

        # Re-verify the account against the broker immediately before arming so
        # a stale identity can never be reused to arm a deployment.
        demo_confirmed = await _reverify_account_against_broker(deployment.account_id)
        # Promotion gate (#165), on the verdict of that same fresh broker
        # answer. It is an additional layer: the demo-only block below still
        # refuses every account the broker did not confirm as demo, promoted or
        # not, and a refusal names both reasons.
        promotion_refusal = _promotion_gate_refusal(
            deployment, demo_flag=True if demo_confirmed else None
        )
        if not demo_confirmed:
            await _audit_live_control(
                action="deployment.status",
                target_type="live_deployment",
                target_id=deployment_id,
                request=request,
                succeeded=False,
                detail={
                    "requested_status": requested_status,
                    "reason": "broker could not confirm a demo account",
                    "account_id": str(deployment.account_id or ""),
                    "promotion_gate": promotion_refusal or "promoted",
                },
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "Broker could not confirm the account is a demo account; "
                    "refusing to activate"
                    + (f". {promotion_refusal}" if promotion_refusal else "")
                ),
            )
        if promotion_refusal is not None:
            # Unreachable while the demo-only block above stands (a confirmed
            # demo account always passes the gate). Kept so that lifting that
            # block cannot silently lift the promotion gate with it.
            await _audit_live_control(
                action="deployment.status",
                target_type="live_deployment",
                target_id=deployment_id,
                request=request,
                succeeded=False,
                detail={
                    "requested_status": requested_status,
                    "reason": "promotion gate refused the deployment",
                    "account_id": str(deployment.account_id or ""),
                    "promotion_gate": promotion_refusal,
                },
            )
            raise HTTPException(status_code=409, detail=promotion_refusal)

    # Inventory the leases to account for *before* the write, so a lease that is
    # reaped in the window between the commit and the drain's first poll is still
    # part of the ledger and cannot be mistaken for "nothing was in flight".
    if requested_status != "ACTIVE":
        pending_claims = await asyncio.to_thread(
            list_live_deployment_submission_claims, deployment_id
        )

    try:
        updated = await asyncio.to_thread(
            update_live_deployment_status,
            deployment_id,
            payload.status,
            expected=checked,
        )
    except LiveDeploymentChangedError as exc:
        # The checks above waited for the broker and describe the row as it was
        # read. Whatever was confirmed to an operator meanwhile stays in force.
        await _audit_live_control(
            action="deployment.status",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={
                "requested_status": requested_status,
                "reason": str(exc),
                "account_id": str(exc.current.account_id or ""),
            },
        )
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Live deployment not found")
    # The applied change, not only the refused one: "what is armed, and who armed
    # it" has to be answerable after the fact.
    await _audit_live_control(
        action="deployment.status",
        target_type="live_deployment",
        target_id=deployment_id,
        # The refusal path above forwards this; the applied change has to as well,
        # or the audit records who was stopped but never who acted.
        request=request,
        detail={
            "requested_status": requested_status,
            "applied_status": str(updated.status or ""),
            "account_id": str(updated.account_id or ""),
        },
    )
    payload = _serialize_live_deployment_payload(updated)
    if updated.status != "ACTIVE":
        # The status write above has already committed, and it is what stops new
        # claims: `claim_live_deployment_submission` only inserts while the row
        # reads ACTIVE. The pause therefore *has* taken effect by the time we get
        # here, and the drain is an observation of orders that were already at
        # the broker, not a precondition for the change. Reporting a failure
        # here would tell an operator that a stop which succeeded did not happen,
        # and their obvious response - clicking ACTIVE - re-arms the bot through
        # a fresh broker verification. So the response states what is true: the
        # new status is in effect, plus an explicit, non-clean outcome for the
        # submissions that were already in flight.
        drain = await _drain_live_deployment_submissions(
            deployment_id, initial_claims=pending_claims
        )
        payload["submission_drain_outcome"] = drain.outcome.value
        payload["submission_drain_complete"] = drain.complete
        payload["in_flight_submissions"] = drain.in_flight
        payload["expired_unreleased_submissions"] = drain.expired_unreleased
        payload["status_change_applied"] = True
        if drain.outcome is LiveSubmissionDrainOutcome.IN_FLIGHT:
            payload["warning"] = (
                f"Status is now {updated.status}, but {drain.in_flight} "
                "submission(s) were already in flight when the change was applied. "
                "The new status blocks any further orders; the in-flight "
                "submission(s) may still reach the broker. Verify the broker "
                "before resuming."
            )
        elif drain.outcome is LiveSubmissionDrainOutcome.INDETERMINATE:
            payload["warning"] = (
                f"Status is now {updated.status}, but {drain.expired_unreleased} "
                "submission lease(s) expired without being released, so whether "
                "those orders reached the broker is unknown. Verify the broker "
                "before resuming."
            )
        if not drain.complete:
            logger.error(
                "Live deployment status persisted; submission drain did not "
                "complete cleanly",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "status": updated.status,
                        "submission_drain_outcome": drain.outcome.value,
                        "in_flight_submissions": drain.in_flight,
                        "expired_unreleased_submissions": drain.expired_unreleased,
                    }
                },
            )
    return payload

@router.post(
    "/api/live/deployments/{deployment_id}/broker-order-conflicts/resolve",
    responses={
        400: {"description": "The resolution carries no reason"},
        428: {"description": "The control was not confirmed"},
        404: {"description": "Live deployment not found"},
    },
)
async def resolve_live_deployment_broker_order_conflicts_endpoint(
    deployment_id: str,
    payload: LiveControlConfirmation | None = None,
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """Record that a deployment's broker order id conflicts were reconciled (#126).

    The way out of a conflict halt. While a conflict is recorded the daemon keeps
    the deployment paused, so a resolution cannot be a status write and nothing
    else: this clears the recorded ids and reports what it cleared, and the
    operator then resumes the deployment through the status endpoint (which does
    its own broker re-verification).

    The confirmation and the reason are required on purpose. Clearing one of these
    says "there is no untracked broker order any more", which is a statement about
    the broker, not about the UI; the reason is the evidence of the reconciliation
    and it goes into the audit trail next to who made it.
    """
    _log_live_endpoint_request(
        "/api/live/deployments/{deployment_id}/broker-order-conflicts/resolve",
        deployment_id=deployment_id,
    )
    await _require_live_control_confirmation(
        action="deployment.broker_order_conflict.resolve",
        deployment_id=deployment_id,
        confirmation=payload,
        request=request,
    )
    reason = str(payload.reason or "").strip()
    if not reason:
        await _audit_live_control(
            action="deployment.broker_order_conflict.resolve",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={"reason": "no resolution reason supplied"},
        )
        raise HTTPException(
            status_code=400,
            detail=(
                "Record what you reconciled at the broker in confirmation.reason; "
                "resolving a conflict says there is no untracked broker order, "
                "and that has to be attributable."
            ),
        )
    deployment = await asyncio.to_thread(get_live_deployment, deployment_id)
    if deployment is None:
        await _audit_live_control(
            action="deployment.broker_order_conflict.resolve",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={"reason": "deployment not found", "resolution_reason": reason},
        )
        raise HTTPException(status_code=404, detail="Live deployment not found")

    # Inventory the leases before clearing anything: an exit already in flight was
    # sized against a ledger that has not seen its fill yet, so the operator has to
    # hear about it while deciding to resume.
    pending_claims = await asyncio.to_thread(
        list_live_deployment_submission_claims, deployment_id
    )
    drain = await _drain_live_deployment_submissions(
        deployment_id, initial_claims=pending_claims
    )
    resolved = await asyncio.to_thread(resolve_broker_order_conflicts, deployment_id)

    await _audit_live_control(
        action="deployment.broker_order_conflict.resolve",
        target_type="live_deployment",
        target_id=deployment_id,
        request=request,
        detail={
            "resolution_reason": reason,
            "account_id": str(deployment.account_id or ""),
            "resolved": resolved,
            "submission_drain_outcome": drain.outcome.value,
            "in_flight_submissions": drain.in_flight,
            "expired_unreleased_submissions": drain.expired_unreleased,
        },
    )
    if not drain.complete:
        logger.error(
            "Broker order id conflict resolved while submissions were still "
            "unaccounted for; verify the broker before resuming the deployment",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "submission_drain_outcome": drain.outcome.value,
                    "in_flight_submissions": drain.in_flight,
                    "expired_unreleased_submissions": drain.expired_unreleased,
                }
            },
        )

    response: dict[str, Any] = {
        "deployment_id": deployment_id,
        "resolved": resolved,
        "resolved_count": len(resolved),
        "submission_drain_outcome": drain.outcome.value,
        "submission_drain_complete": drain.complete,
        "in_flight_submissions": drain.in_flight,
        "expired_unreleased_submissions": drain.expired_unreleased,
    }
    # Both warnings are kept, in one message: the drain outcome and the resolution are
    # different facts about the same call, and the second used to overwrite the first -
    # dropping "verify the broker" for exactly the operator who most needs it.
    warnings: list[str] = []
    if not drain.complete:
        warnings.append(
            "The conflicts are resolved, but submissions were still unaccounted "
            "for at the broker. Verify the broker before resuming the deployment."
        )
    if not resolved:
        warnings.append(
            "This deployment had no recorded broker order id conflict."
        )
    if warnings:
        response["warning"] = " ".join(warnings)
    return response

@router.get("/api/live/kill-switch")
async def get_live_kill_switch() -> dict[str, Any]:
    """The halt state. Read-only: it touches no trading state."""
    _log_live_endpoint_request("/api/live/kill-switch")
    return await _live_kill_switch_state_payload()

@router.post(
    "/api/live/kill-switch/halt",
    responses={
        400: {"description": "Unknown scope, or a mode this build cannot interpret"},
        428: {"description": "A money-moving mode was not confirmed"},
        409: {"description": "The confirmation named a different scope"},
    },
)
async def halt_live_kill_switch(
    payload: LiveKillSwitchHaltRequest,
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """Halt one scope. The daemon enforces it on its next tick.

    The scope must name a real account: the database refuses one that does not,
    because a halt that covers nothing while the dashboard reads it as armed is
    worse than no halt at all. That refusal is a 400 and it is audited.
    """
    scope = str(payload.scope or "").strip()
    mode = str(payload.mode or "").strip().lower()
    _log_live_endpoint_request("/api/live/kill-switch/halt", scope=scope, mode=mode)
    if KillSwitchMode.parse(mode) is None:
        await _audit_live_control(
            action="kill_switch.halt",
            target_type="live_kill_switch",
            target_id=scope,
            request=request,
            succeeded=False,
            detail={"reason": "unknown mode", "mode": mode},
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown kill switch mode '{payload.mode}'; expected one of "
                f"{', '.join(item.value for item in KillSwitchMode)}"
            ),
        )
    if mode != KillSwitchMode.ENTRIES.value:
        await _require_kill_switch_confirmation(
            action="kill_switch.halt",
            scope=scope,
            confirmed_scope=payload.confirmed_scope,
            request=request,
            why=(
                f"in '{mode}' mode cancels working orders"
                + (
                    " and closes positions"
                    if mode == KillSwitchMode.FLATTEN.value
                    else ""
                )
                + ", so it must be confirmed."
            ),
        )
    try:
        halted = await asyncio.to_thread(
            set_live_kill_switch,
            scope,
            mode,
            actor=_live_control_actor(request),
            reason=str(payload.reason or ""),
        )
    except ValueError as exc:
        await _audit_live_control(
            action="kill_switch.halt",
            target_type="live_kill_switch",
            target_id=scope,
            request=request,
            succeeded=False,
            detail={"reason": str(exc), "mode": mode},
        )
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    except Exception as exc:
        # A database failure is not a client error, but the attempt still
        # belongs in the audit trail: an operator asking "did anyone try to
        # halt this" must not get silence because the write 500'd. The original
        # failure is logged first so an audit problem can never be the
        # exception the caller sees instead of it.
        logger.exception("Kill switch halt write failed")
        await _audit_live_control(
            action="kill_switch.halt",
            target_type="live_kill_switch",
            target_id=scope,
            request=request,
            succeeded=False,
            detail={"reason": f"{type(exc).__name__}: {exc}", "mode": mode},
        )
        raise
    await _audit_live_control(
        action="kill_switch.halt",
        target_type="live_kill_switch",
        target_id=halted.scope,
        request=request,
        succeeded=True,
        detail={"mode": halted.mode, "reason": halted.reason},
    )
    logger.warning(
        "Kill switch halt written by the viewer",
        extra={
            "data": {
                "scope": halted.scope,
                "mode": halted.mode,
                "actor": _live_control_actor(request),
                "reason": halted.reason,
            }
        },
    )
    return {
        "halted": True,
        "scope": halted.scope,
        "mode": halted.mode,
        "halted_at": halted.halted_at,
        "halted_by": halted.halted_by,
        "reason": halted.reason,
        # Read back rather than echoed: what the daemon enforces is the combined
        # state (a global halt covers this account too), and a caller that
        # echoed its own write would report a weaker halt than the one in force.
        "state": await _live_kill_switch_state_payload(),
    }

@router.post(
    "/api/live/kill-switch/resume",
    responses={
        428: {"description": "The resume was not confirmed"},
        409: {"description": "The confirmation named a different scope"},
    },
)
async def resume_live_kill_switch(
    payload: LiveKillSwitchResumeRequest,
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """Lift the halt on one scope, so the daemon may trade it again.

    Idempotent: resuming a scope that is not halted reports ``lifted: false``
    rather than failing, because the state the caller wants is the state that
    results. Confirmed anyway - it is the action that re-enables trading.
    """
    scope = str(payload.scope or "").strip()
    _log_live_endpoint_request("/api/live/kill-switch/resume", scope=scope)
    await _require_kill_switch_confirmation(
        action="kill_switch.resume",
        scope=scope,
        confirmed_scope=payload.confirmed_scope,
        request=request,
        why="re-enables trading on this scope, so it must be confirmed.",
    )
    try:
        lifted = await asyncio.to_thread(
            clear_live_kill_switch, scope, actor=_live_control_actor(request)
        )
    except ValueError as exc:
        # An empty or mis-cased scope is a client error, not a server one, and
        # the refusal is the event worth recording.
        await _audit_live_control(
            action="kill_switch.resume",
            target_type="live_kill_switch",
            target_id=scope,
            request=request,
            succeeded=False,
            detail={"reason": str(exc)},
        )
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    except Exception as exc:
        # Same rule as the halt route: a failed write is still an attempt, and
        # the audit trail is where an operator looks for it. The original
        # failure is logged first so an audit problem can never be the
        # exception the caller sees instead of it.
        logger.exception("Kill switch resume write failed")
        await _audit_live_control(
            action="kill_switch.resume",
            target_type="live_kill_switch",
            target_id=scope,
            request=request,
            succeeded=False,
            detail={"reason": f"{type(exc).__name__}: {exc}"},
        )
        raise
    await _audit_live_control(
        action="kill_switch.resume",
        target_type="live_kill_switch",
        target_id=scope,
        request=request,
        succeeded=lifted,
        detail={"lifted": lifted},
    )
    if not lifted:
        logger.info(
            "Kill switch resume found no halt in force",
            extra={"data": {"scope": scope}},
        )
    else:
        logger.warning(
            "Kill switch halt lifted by the viewer",
            extra={
                "data": {
                    "scope": scope,
                    "actor": _live_control_actor(request),
                }
            },
        )
    # ``halted`` answers "is this scope still covered by a halt", not "was this
    # scope's own row lifted": a global halt still covers the account after its
    # own halt is resumed, and reporting ``halted: false`` there would tell the
    # operator trading may resume when it may not. Read once, after the clear,
    # so the answer and the embedded state describe the same observation.
    state = await asyncio.to_thread(read_kill_switch_state)
    return {
        "halted": state.mode_for_account(scope) is not None,
        "lifted": lifted,
        "scope": scope,
        "state": await _live_kill_switch_state_payload(state),
    }

@router.put(
    "/api/live/deployments/{deployment_id}/account",
    responses={
        400: {
            "description": (
                "Unknown target account, deployment failed validation, or "
                "confirmation missing/incorrect"
            )
        },
    },
)
async def update_live_deployment_account_endpoint(
    deployment_id: str,
    payload: LiveDeploymentAccountUpdateRequest,
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """Re-point a deployment at a different broker account.

    Guarded on the DB side: the target must be a known account, the deployment
    must not be ACTIVE, no submission lease may leave an order in flight or an
    outcome unknown, and no pending entry may still rest at the old account. The
    target is re-verified against the broker here, the same check arming performs.
    """
    _log_live_endpoint_request(
        "/api/live/deployments/{deployment_id}/account",
        deployment_id=deployment_id,
    )
    # Re-pointing changes which broker account real orders reach, so it carries
    # the same confirmation requirement as arming and deleting.
    await _require_live_control_confirmation(
        action="deployment.account",
        deployment_id=deployment_id,
        confirmation=payload.confirmation,
        request=request,
    )

    deployment = await asyncio.to_thread(get_live_deployment, deployment_id)
    if deployment is None:
        raise HTTPException(status_code=404, detail="Live deployment not found")

    # An ACTIVE deployment's listener still holds the old account until the next
    # sync. Moving the row underneath it would report the new account while real
    # orders keep reaching the previous one, so pausing is a precondition.
    if str(deployment.status or "").strip().upper() == "ACTIVE":
        reason = "deployment is ACTIVE; pause it before re-pointing"
        await _audit_live_control(
            action="deployment.account",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={"reason": reason, "account_id": str(payload.account_id or "")},
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Refusing to re-point an ACTIVE deployment; pause it first so the "
                "running listener cannot keep trading the old account"
            ),
        )

    # A stored row is not evidence that the broker still reports the account.
    # Re-pointing moves real orders, so it gets the same demo re-verification as
    # arming, immediately before the write.
    target_account = await asyncio.to_thread(_vh.get_live_account, payload.account_id)
    if target_account is None:
        reason = f"Refusing to re-point at unknown account '{payload.account_id}'"
        await _audit_live_control(
            action="deployment.account",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={"reason": reason, "account_id": str(payload.account_id or "")},
        )
        raise HTTPException(status_code=400, detail=reason)

    # G05: re-pointing is a deployment write, so the deployment is re-validated
    # against the *target* account through the one validator - the StockKit
    # route, the settings rules and the per-broker trailing mode included.
    # Before G05 only the trailing check ran (inside the DB write), so a
    # deployment create would refuse could still be moved onto another account.
    try:
        validate_deployment_write(
            deployment,
            target_account,
            accounts_env_values=_accounts_env_values_for_validation(),
            context=f"live deployment '{deployment.strategy_name}' re-point",
        )
    except ValueError as exc:
        reason = _vh._public_value_error_detail(exc)
        await _audit_live_control(
            action="deployment.account",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={"reason": reason, "account_id": str(payload.account_id or "")},
        )
        raise HTTPException(status_code=400, detail=reason) from exc

    if not await _reverify_account_against_broker(payload.account_id):
        await _audit_live_control(
            action="deployment.account",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={
                "reason": "broker could not confirm a demo account",
                "account_id": str(payload.account_id or ""),
            },
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Broker could not confirm the target account is a demo account; "
                "refusing to re-point"
            ),
        )

    # A lease that expired without a release is evidence that an order's outcome
    # was never observed. The DB guard refuses it unless the caller acknowledged
    # it; the count goes on the success audit so the accepted risk stays visible.
    pending_leases = await asyncio.to_thread(
        list_live_deployment_submission_claims, deployment_id
    )
    # Only an expired lease carries an unknown outcome the operator acknowledged;
    # a live lease would have refused the re-point, so counting every claim
    # overstates the accepted risk in the audit.
    acknowledged_leases = sum(1 for lease in pending_leases if lease.expired)
    ended_pending_orders: list[str] = []

    try:
        updated = await asyncio.to_thread(
            update_live_deployment_account,
            deployment_id,
            payload.account_id,
            acknowledge_unreconciled=bool(
                payload.acknowledge_unreconciled_submissions
            ),
            ended_pending_orders=ended_pending_orders,
        )
    except ValueError as exc:
        reason = (
            redact_text(str(exc))
            if isinstance(exc, UnresolvedOldAccountOrdersError)
            else _vh._public_value_error_detail(exc)
        )
        # A refused re-point is a live control that did not happen, and the audit
        # contract covers refusals too: without this entry the only trace of an
        # attempt to move a deployment to another account is the 400 the caller
        # saw.
        await _audit_live_control(
            action="deployment.account",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={"reason": reason},
        )
        raise HTTPException(status_code=400, detail=reason) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Live deployment not found")
    await _audit_live_control(
        action="deployment.account",
        target_type="live_deployment",
        target_id=deployment_id,
        request=request,
        detail={
            "account_id": str(updated.account_id or ""),
            "unreconciled_submissions_acknowledged": acknowledged_leases,
            "pending_orders_recorded_as_ended": ended_pending_orders,
        },
    )
    return _serialize_live_deployment_payload(updated)

@router.delete("/api/live/deployments/{deployment_id}")
async def delete_live_deployment_endpoint(
    deployment_id: str,
    request: Request = None,  # type: ignore[assignment]
    confirm_deployment_id: str | None = Query(
        default=None,
        description=(
            "Must equal deployment_id, so a stray or replayed delete request "
            "cannot remove a row the operator did not name."
        ),
    ),
) -> dict[str, Any]:
    _log_live_endpoint_request(
        "/api/live/deployments/{deployment_id}",
        deployment_id=deployment_id,
    )
    # Taken from the query string, not a body: DELETE carries no body by
    # convention in most HTTP clients, so requiring one would make the control
    # callable only from a hand-rolled request.
    await _require_live_control_confirmation(
        action="deployment.delete",
        deployment_id=deployment_id,
        confirmation=(
            LiveControlConfirmation(confirmed_deployment_id=confirm_deployment_id)
            if confirm_deployment_id is not None
            else None
        ),
        request=request,
    )
    # Drain before the delete, not after. PAUSE and STOP snapshot the leases, apply
    # the change, drain, and report a verdict; DELETE did none of that - it removed
    # every claim and the row, and answered `{"status": "deleted"}`. An operator who
    # deleted an ACTIVE deployment with a live lease was told it was deleted while
    # the dispatcher still held its order at the broker, and the reap that later
    # removed the claim row meant no code path could ever classify the outcome.
    # That is the ambiguity the drain verdict exists to make observable, and this
    # was the one state-changing live control that skipped it.
    #
    # The drain has to come first because `delete_live_deployment` deletes the claim
    # rows as part of the delete: draining afterwards would find nothing left to
    # account for and report a clean stop for submissions it never observed.
    pending_claims = await asyncio.to_thread(
        list_live_deployment_submission_claims, deployment_id
    )

    # Remember the status we found, because the gate below overwrites it. If the
    # delete is refused for having history, the deployment must be left as it was
    # rather than stuck PAUSED by a request that changed nothing.
    existing = await asyncio.to_thread(get_live_deployment, deployment_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Live deployment not found")
    original_status = str(existing.status or "").strip().upper()

    # Close the claim gate *before* draining, not just delete afterwards.
    # `claim_live_deployment_submission` only inserts a lease while the row reads
    # ACTIVE, and DELETE never changed the status - so the gate was open for the
    # whole drain. A dispatcher could claim, submit and release inside it, and the
    # response then read DRAINED, complete, in_flight 0, with no warning key at all.
    # That is the exact false assurance this drain was added to remove.
    #
    # PAUSE and STOP get this right by committing the status write first and
    # draining second. Deleting straight from ACTIVE skipped that step, so the same
    # ordering is reproduced here: snapshot, write a non-ACTIVE status, drain, then
    # delete. The intermediate PAUSED is transient - the row is about to go - and it
    # is the same status the status endpoint writes before its own drain.
    #
    # Only an ACTIVE row needs the write. The claim gate is already closed for any
    # other status, and rewriting it would be a real side effect on a row the
    # request may still fail to delete: a STOPPED deployment carries the P3
    # `stopped_enforced_at` stamp, and moving it to PAUSED clears that stamp, so a
    # refused delete would silently turn a proven stop back into an unproven one.
    #
    # The write itself checks for ACTIVE again, so a stop that landed since the read
    # above is left alone.
    gate: LiveDeploymentSnapshot | None = None
    if original_status == "ACTIVE":
        gate = await asyncio.to_thread(pause_active_live_deployment, deployment_id)

    drain = await _drain_live_deployment_submissions(
        deployment_id, initial_claims=pending_claims
    )

    try:
        deleted = await asyncio.to_thread(delete_live_deployment, deployment_id)
    except LiveDeploymentInUseError as exc:
        # A deployment with signals or executions cannot be deleted without
        # destroying the record of real trades, so the database refuses. That
        # refusal used to escape as an `IntegrityError` and become a 500 - after
        # the gate above had already written PAUSED - leaving the operator with an
        # error and a deployment silently disarmed. The refusal is now a typed
        # answer with the counts that explain it, and the status is put back so a
        # failed delete has no side effects at all.
        #
        # Only a gate write is undone, and only while it is still the last word: a
        # stop or pause an operator sent during the drain was confirmed to them, so
        # arming the row again would silently call it off (#833). Restoring a
        # status that was never changed would itself be a write: for a STOPPED row
        # it re-runs the transition that clears `stopped_enforced_at`, so the
        # "restore" would erase the stamp the refused delete was supposed to leave
        # alone.
        restored_to: str | None = None
        message = str(exc)
        if gate is not None:
            try:
                # release_entries_halt=False: this write only restores the
                # status the refused delete borrowed. It is not an operator
                # resume, so it must not clear a broker-reconciliation entry
                # halt - entries would otherwise reopen on a known-mismatched
                # account until the next pass.
                await asyncio.to_thread(
                    update_live_deployment_status,
                    deployment_id,
                    original_status,
                    release_entries_halt=False,
                    expected=gate,
                )
                restored_to = original_status
            except LiveDeploymentChangedError as changed:
                message += (
                    " The deployment, its account or its broker order conflicts "
                    "changed during the delete, so its previous status "
                    f"{original_status} was not restored; it is now "
                    f"{changed.current.status}."
                )
            except Exception as restore_exc:  # pragma: no cover - defensive
                logger.error(
                    "Delete was refused and the previous status could not be restored",
                    extra={
                        "data": {
                            "deployment_id": deployment_id,
                            "previous_status": original_status,
                            "error": repr(restore_exc),
                        }
                    },
                )
        current = await asyncio.to_thread(get_live_deployment, deployment_id)
        current_status = None if current is None else str(current.status or "")
        await _audit_live_control(
            action="deployment.delete",
            target_type="live_deployment",
            target_id=deployment_id,
            request=request,
            succeeded=False,
            detail={
                "reason": "deployment still has records",
                "signal_count": exc.signal_count,
                "execution_count": exc.execution_count,
                "status_restored": restored_to,
                "current_status": current_status,
                "submission_drain_outcome": drain.outcome.value,
            },
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": "deployment_in_use",
                "message": message,
                "deployment_id": deployment_id,
                "signal_count": exc.signal_count,
                "execution_count": exc.execution_count,
                "status_restored": restored_to,
                "current_status": current_status,
            },
        ) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Live deployment not found")
    await _audit_live_control(
        action="deployment.delete",
        target_type="live_deployment",
        target_id=deployment_id,
        request=request,
        detail={
            "submission_drain_outcome": drain.outcome.value,
            "in_flight_submissions": drain.in_flight,
            "expired_unreleased_submissions": drain.expired_unreleased,
        },
    )
    result: dict[str, Any] = {
        "status": "deleted",
        "id": deployment_id,
        "submission_drain_outcome": drain.outcome.value,
        "submission_drain_complete": drain.complete,
        "in_flight_submissions": drain.in_flight,
        "expired_unreleased_submissions": drain.expired_unreleased,
    }
    if drain.outcome is LiveSubmissionDrainOutcome.IN_FLIGHT:
        result["warning"] = (
            f"Deployment deleted, but {drain.in_flight} submission(s) were in "
            "flight when it was removed and may still reach the broker. Verify "
            "the broker account."
        )
    elif drain.outcome is LiveSubmissionDrainOutcome.INDETERMINATE:
        result["warning"] = (
            f"Deployment deleted, but {drain.expired_unreleased} submission "
            "lease(s) expired without being released, so whether those orders "
            "reached the broker is unknown. Verify the broker account."
        )
    if not drain.complete:
        logger.error(
            "Live deployment deleted; submission drain did not complete cleanly",
            extra={
                "data": {
                    "deployment_id": deployment_id,
                    "submission_drain_outcome": drain.outcome.value,
                    "in_flight_submissions": drain.in_flight,
                    "expired_unreleased_submissions": drain.expired_unreleased,
                }
            },
        )
    return result

@router.get("/api/live/audit")
async def get_live_control_audit(
    limit: int = Query(default=100, ge=1, le=1000),
    target_id: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    """Read-only history of state-changing live controls, newest first.

    Refused attempts are included: a gate that stopped something is exactly the
    event worth seeing. There is no write, update or delete route on purpose --
    an audit trail that can be edited is not one.
    """
    return await asyncio.to_thread(
        list_live_control_audit, limit=limit, target_id=target_id
    )

# Longer than the 300 characters of other error texts: the entry deviation gate's
# reason ends with the prices it compared, past character 300.
_REJECTION_REASON_MAX_CHARS = 1000
# The stored text has no limit. A payload cut here is no longer JSON and is dropped whole.
_REJECTION_REASON_MAX_INPUT_CHARS = 20_000

_BROKER_PAYLOAD_PLACEHOLDER = "[broker payload]"


def _without_broker_payloads(text: str) -> str:
    """``text`` with each embedded JSON object reduced to its ``message``.

    A refusal quotes the exception behind it, and alpaca-py's ``APIError`` is the raw
    response body (buying power, cost basis). A brace that does not start valid JSON
    has no knowable end, so the rest of the text goes.
    """
    decoder = json.JSONDecoder()
    parts: list[str] = []
    position = 0
    while (start := text.find("{", position)) != -1:
        parts.append(text[position:start])
        try:
            payload, position = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            parts.append(_BROKER_PAYLOAD_PLACEHOLDER)
            return "".join(parts)
        message = payload.get("message")
        parts.append(message if isinstance(message, str) else _BROKER_PAYLOAD_PLACEHOLDER)
    parts.append(text[position:])
    return "".join(parts)


def _public_rejection_reason(reason: object) -> str:
    stored = str(reason or "")[:_REJECTION_REASON_MAX_INPUT_CHARS]
    text = redact_text(_without_broker_payloads(stored))
    return text[:_REJECTION_REASON_MAX_CHARS]


@router.get("/api/live/rejections")
async def get_live_signal_rejections(
    account_id: str | None = Query(default=None),
    deployment_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict[str, Any]:
    """Read-only list of refused live signals, newest first.

    Each row is one refused attempt that placed no order, so it is not in the signal
    log, the trades or the stats. An earlier delivery of the same signal may still
    have an order. Unknown ids give an empty list.
    """
    _log_live_endpoint_request(
        "/api/live/rejections",
        account_id=account_id,
        deployment_id=deployment_id,
        limit=limit,
    )
    rows = await asyncio.to_thread(
        list_live_signal_rejections,
        account_id=account_id,
        deployment_id=deployment_id,
        limit=limit,
    )
    rejections: list[dict[str, Any]] = []
    for row in rows:
        iso_ts, unix_ts = _vh._serialize_live_timestamp(row["timestamp"])
        rejections.append(
            {
                **row,
                "reason": _public_rejection_reason(row["reason"]),
                "timestamp": iso_ts,
                "time": unix_ts,
            }
        )
    return {"rejections": rejections}


@router.get("/api/live/balances/{account_id}")
async def get_live_balances(
    account_id: str,
    max_points: int | None = Query(
        None,
        ge=2,
        le=20_000,
        description=(
            "Reduce the history to at most this many rows (per-bucket min/max "
            "equity plus the first and last row). Omit for every row."
        ),
    ),
) -> dict[str, Any]:
    _log_live_endpoint_request(
        "/api/live/balances/{account_id}",
        account_id=account_id,
    )
    records = await asyncio.to_thread(list_live_balances, account_id, max_points=max_points)
    series: list[dict[str, Any]] = []
    for record in records:
        iso_ts, unix_ts = _vh._serialize_live_timestamp(record.timestamp)
        series.append(
            {
                "id": str(record.id),
                "account_id": record.account_id,
                "timestamp": iso_ts,
                "time": unix_ts,
                "balance": float(record.balance),
                "equity": float(record.equity),
            }
        )
    return {"account_id": account_id, "series": series}

def _live_balance_curve_body(account_id: str, after: str | None, *, compress: bool) -> bytes:
    curve = read_live_balance_curve(account_id, after)
    seconds, balances, equities = (
        list(zip(*curve.rows, strict=True))[:3] if curve.rows else ((), (), ())
    )
    body = json.dumps(
        {
            "account_id": account_id,
            "continues": curve.continues,
            "cursor": curve.cursor,
            "time": seconds,
            "balance": balances,
            "equity": equities,
        },
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    # Level 4: a third of the time of level 9 for 3 % more bytes.
    return gzip.compress(body, 4) if compress else body


@router.get("/api/live/balances/{account_id}/curve")
async def get_live_balance_curve(
    request: Request,
    account_id: str,
    after: str | None = Query(
        None,
        max_length=200,
        description=(
            "The `cursor` of an earlier answer: return only newer snapshots. "
            "`continues` is false when the answer is the whole history again."
        ),
    ),
) -> Response:
    """Every balance snapshot as columns, built and compressed outside the event loop."""
    _log_live_endpoint_request(
        "/api/live/balances/{account_id}/curve",
        account_id=account_id,
    )
    compress = "gzip" in request.headers.get("accept-encoding", "")
    body = await asyncio.to_thread(_live_balance_curve_body, account_id, after, compress=compress)
    headers = {"Vary": "Accept-Encoding"} | ({"Content-Encoding": "gzip"} if compress else {})
    return Response(body, media_type="application/json", headers=headers)


@router.get("/api/live/trades/{account_id}")
async def get_live_trades(account_id: str) -> dict[str, Any]:
    _log_live_endpoint_request(
        "/api/live/trades/{account_id}",
        account_id=account_id,
    )
    return await _vh._live_trades_payload(account_id)

@router.get("/api/live/signals/{account_id}")
async def get_live_signals(account_id: str, limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
    _log_live_endpoint_request(
        "/api/live/signals/{account_id}",
        account_id=account_id,
        limit=limit,
    )
    return await _vh._live_signals_payload(account_id, limit=limit)

@router.get("/api/live/stats/{account_id}")
async def get_live_stats(account_id: str) -> dict[str, Any]:
    _log_live_endpoint_request(
        "/api/live/stats/{account_id}",
        account_id=account_id,
    )
    return await asyncio.to_thread(live_stats.live_account_stats_payload, account_id)

@router.get("/api/live/deployment-stats/{account_id}")
async def get_live_deployment_stats(account_id: str) -> dict[str, Any]:
    """Realized figures and last signal of each deployment of one account, read-only."""
    _log_live_endpoint_request(
        "/api/live/deployment-stats/{account_id}",
        account_id=account_id,
    )
    return await asyncio.to_thread(
        live_deployment_stats.live_deployment_stats_payload, account_id
    )

def _fallback_live_quote_payload(symbol: str, *, limit: int = 500) -> dict[str, Any] | None:
    normalized_symbol = _vh._normalize_symbol_key(symbol)
    raw_symbol = str(symbol or "").strip().upper()
    symbol_candidates = [candidate for candidate in [normalized_symbol, raw_symbol] if candidate]
    if not symbol_candidates:
        return None

    timeframe_candidates = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"]
    for candidate_symbol in symbol_candidates:
        for timeframe in timeframe_candidates:
            df = _vh.legacy_viewer._load_ohlcv_df(candidate_symbol, timeframe)
            if df is None or len(df) == 0:
                continue
            bars_df = df.tail(max(1, min(int(limit or 500), 2000)))
            bars: list[dict[str, Any]] = []
            for row in bars_df.itertuples():
                timestamp = pd.to_datetime(getattr(row, "timestamp", None), utc=True, errors="coerce")
                if pd.isna(timestamp):
                    continue
                prices = {
                    field: _vh._safe_float(getattr(row, field, None), math.nan)
                    for field in ("open", "high", "low", "close")
                }
                if any(math.isnan(price) for price in prices.values()):
                    # A gap in the stored series is not a quote of 0.0.
                    continue
                bars.append(
                    {
                        "symbol": candidate_symbol,
                        "timestamp": pd.Timestamp(timestamp).isoformat(),
                        "time": float(pd.Timestamp(timestamp).timestamp()),
                        **prices,
                        "volume": _vh._safe_float(getattr(row, "volume", None), 0.0),
                    }
                )
            if bars:
                return {
                    "symbol": candidate_symbol,
                    "timeframe": timeframe,
                    "latest": bars[-1],
                    "bars": bars,
                }
    return None

# The broker stream only delivers minute bars (`live_runner/market_data_stream.py`).
_STREAM_BAR_TIMEFRAME = "1m"
_STALE_AFTER_BARS = 3
_MIN_STALE_SECONDS = 15 * 60


def _quote_is_stale(bar_open: float, timeframe: str, *, now: datetime) -> bool:
    """Whether the newest bar closed more than three bars (at least 15 minutes) ago.

    Only the age is judged: over a weekend the last bar is stale although
    nothing is broken, so clients should state the age, not report a fault.
    """
    bar_seconds = timeframe_seconds(timeframe) or 0
    age = now.timestamp() - (bar_open + bar_seconds)
    return age > max(_MIN_STALE_SECONDS, _STALE_AFTER_BARS * bar_seconds)


@router.get("/api/live/quotes/{symbol}")
async def get_live_quotes(symbol: str) -> dict[str, Any]:
    """Newest bars of a symbol, from the broker stream or else from stored OHLCV.

    ``source`` is ``live_stream`` or ``stored``, ``last_bar_at`` the open time
    of the newest bar, and ``stale`` whether that bar is old for its
    ``timeframe``, which is also true while the market is closed.
    """
    _log_live_endpoint_request(
        "/api/live/quotes/{symbol}",
        symbol=symbol,
    )
    payload = await _vh._live_market_data_service.get_quote_payload(symbol)
    if not payload.get("latest"):
        fallback_payload = await asyncio.to_thread(_fallback_live_quote_payload, symbol, limit=500)
        if fallback_payload is None:
            raise HTTPException(status_code=404, detail=f"No live quote bars available for {symbol.upper()}")
        payload = {**fallback_payload, "source": "stored"}
    else:
        payload = {**payload, "source": "live_stream", "timeframe": _STREAM_BAR_TIMEFRAME}
    latest = payload["latest"]
    payload["last_bar_at"] = latest["timestamp"]
    payload["stale"] = _quote_is_stale(
        latest["time"], payload["timeframe"], now=datetime.now(timezone.utc)
    )
    return payload

@router.get("/api/live/positions/{account_id}")
async def get_live_positions(account_id: str) -> dict[str, Any]:
    _log_live_endpoint_request(
        "/api/live/positions/{account_id}",
        account_id=account_id,
    )
    return await _vh._live_positions_payload(account_id)

