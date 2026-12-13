"""Live control state: kill switch, loss breaker, pause/halt, audit.

Split out of ``shared/database.py`` by owner (S01).
"""
from __future__ import annotations

import math
import threading
from collections.abc import (
    Callable,
    Mapping,
)
from datetime import (
    datetime,
    timezone,
)
from typing import (
    Any,
    cast,
)
from uuid import (
    uuid4,
)

from sqlalchemy import (
    CursorResult,
    text,
)
from sqlmodel import (
    Session,
    col,
    select,
)

from live_runner.deployments_store import (
    ENTRIES_HALT_ACTOR,
    ENTRIES_HALT_SETTINGS_KEY,
    _apply_live_deployment_status_row,
    get_live_deployment,
)
from shared.db.core import (
    _SQLITE_BEGIN_IMMEDIATE,  # noqa: PLC2701
    _naive_utc,  # noqa: PLC2701
    _utcnow_naive,  # noqa: PLC2701
    get_session,
    init_db,
)
from shared.db.live_models import (
    LiveControlAuditModel,
    LiveDeploymentModel,
    LiveKillSwitchModel,
    LiveLossBreakerStateModel,
)
from shared.logging import get_logger
from shared.loss_breaker import (
    LossBreakerSeries,
    observe_loss_breaker_series,
    utc_day_key,
)
from shared.models import (
    LiveKillSwitchState,
    LiveLossBreakerRecord,
)

logger = get_logger("database")


#: Reserved ``scope`` of the halt that covers every account. Refused as an account
#: id on both sides: the account row cannot be created with it (see
#: :func:`_assert_not_reserved_kill_switch_scope`), and a halt scope spelled that
#: way is the platform-wide halt rather than one account's. An account literally
#: named ``global`` would otherwise be indistinguishable from the halt that covers
#: everything, and halting it would halt the world.
KILL_SWITCH_GLOBAL_SCOPE = "global"


#: The halt modes, least restrictive first.
#:
#: ``entries``  refuse new entries. Working orders and open positions are left
#:              alone, so an operator can stop adding risk without liquidating.
#: ``orders``   also cancel every working order.
#: ``flatten``  also close every open position and sweep the protections the
#:              flatten orphaned.
#:
#: The order is load-bearing: it is the strictness ranking
#: ``live_runner.kill_switch.strictest_kill_switch_mode`` uses to combine a
#: global halt with a per-account one. Defined here, not there, because this is
#: the layer that stores a mode and has to refuse one it cannot interpret.
KILL_SWITCH_MODES: tuple[str, ...] = ("entries", "orders", "flatten")


#: What :func:`_pause_live_deployment_for_conflict` reports about the halt.
#: "PAUSED": this call wrote the pause. "already-halted": the deployment was already
#: PAUSED or STOPPED, so no new halt was needed (a redelivered conflict).
CONFLICT_HALT_PAUSED = "PAUSED"


CONFLICT_HALT_ALREADY_HALTED = "already-halted"


#: The statuses a conflict halt never touches: they are a stronger operator intent (or a
#: row that is already halted), so a re-pause must leave them exactly as they are.
CONFLICT_HALT_EXEMPT_STATUSES: tuple[str, ...] = ("PAUSED", "STOPPED")


def _pause_live_deployment_for_conflict(session: Session, deployment_id: object) -> str:
    """Halt the deployment named by a conflicted signal, in the caller's transaction.

    The pause is *narrow* on purpose: only this deployment stops. Other deployments on
    the same broker account keep trading, and their positions are untouched.

    Writes through the caller's ``session`` rather than :func:`update_live_deployment_status`
    so the halt and the conflict record that justifies it commit together; a second
    session would take its own write lock inside the open transaction and deadlock. The
    row write itself is the shared one (:func:`_apply_live_deployment_status_row`), so
    the stamp and timestamp rules cannot drift between the two writers.

    Refuses (:data:`CONFLICT_HALT_ALREADY_HALTED`) when the row is already PAUSED - a
    redelivered conflict re-halts nothing - and when it is STOPPED, which is a stronger
    operator intent with its own cancel-and-flatten enforcement that this must never
    downgrade. A deleted deployment is left deleted: the conflict record on the signal is
    the evidence that survives.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return CONFLICT_HALT_ALREADY_HALTED
    row = session.get(LiveDeploymentModel, normalized)
    if row is None:
        logger.warning(
            "Broker order id conflict on a signal whose deployment no longer exists "
            "(deployment_id=%s); the conflict stays recorded on the signal",
            normalized,
        )
        return CONFLICT_HALT_ALREADY_HALTED
    current_status = str(row.status or "").strip().upper()
    if current_status in {"PAUSED", "STOPPED"}:
        return CONFLICT_HALT_ALREADY_HALTED
    # The same row write `update_live_deployment_status` performs, in this transaction
    # rather than through a second session: a conflict halt that took its own write lock
    # inside this one would deadlock, and one that committed separately would leave a
    # crash between the two commits with a persisted conflict on a still-ACTIVE row.
    _apply_live_deployment_status_row(row, "PAUSED")
    session.add(row)
    return CONFLICT_HALT_PAUSED


def pause_live_deployment_for_order_conflict(deployment_id: str) -> str:
    """Pause one deployment for an unresolved broker order id conflict, atomically.

    The periodic half of the halt (the detection half is
    :func:`_reconcile_existing_live_signal`, which writes inside its own transaction).
    Same rule, one conditional statement: the ``WHERE`` re-tests the row status, so a
    deployment that became ``STOPPED`` between a caller's decision and this call cannot
    be turned into ``PAUSED`` - a weaker state, whose write clears
    ``stopped_enforced_at`` and would report a stop that never got proved.

    Returns:

    * :data:`CONFLICT_HALT_PAUSED` - this call wrote the pause;
    * :data:`CONFLICT_HALT_ALREADY_HALTED` - nothing to do (already PAUSED or STOPPED,
      already deleted, or no such deployment).
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return CONFLICT_HALT_ALREADY_HALTED
    now = _utcnow_naive()
    init_db()
    # The same shared tuple the daemon's halt set and the claim filter read, so the three
    # copies of "which statuses stop a conflict re-pause" cannot widen apart.
    halt_exempt_list = ", ".join(f"'{status}'" for status in CONFLICT_HALT_EXEMPT_STATUSES)
    with get_session() as session:
        result = session.execute(
            text(
                "UPDATE live_deployments "
                "SET status = 'PAUSED', stopped_enforced_at = NULL, updated_at = :now "
                "WHERE id = :deployment_id "
                f"AND UPPER(status) NOT IN ({halt_exempt_list})"
            ),
            {"now": now, "deployment_id": normalized},
        )
        session.commit()
    halted_now = int(cast(CursorResult[Any], result).rowcount or 0) == 1
    return CONFLICT_HALT_PAUSED if halted_now else CONFLICT_HALT_ALREADY_HALTED


def entries_halt_marker_is_halted(value: object) -> bool:
    """Whether a settings value counts as an entries halt.

    This mirrors the atomic claim predicate in
    :func:`claim_live_deployment_submission`: missing/null/false/0/"" are not
    halted, while every other JSON value - including an empty object or array -
    fails closed as halted.
    """
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value != ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Truthiness, not a float compare: 0/0.0 clear, NaN and every other
        # number halt (fail closed), matching SQLite's ``IN (0, '')``.
        return bool(value)
    return True


def set_live_deployment_entries_halt(
    deployment_id: str, detail: Mapping[str, Any] | None
) -> bool:
    """Set (``detail``) or clear (``None``) the entry-only halt flag.

    Persisted in ``settings`` so the halt survives a daemon restart without a
    schema change. Returns ``False`` when the deployment does not exist.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, normalized)
        if record is None:
            return False
        settings = dict(record.settings_json or {})
        if detail is None:
            settings.pop(ENTRIES_HALT_SETTINGS_KEY, None)
        else:
            settings[ENTRIES_HALT_SETTINGS_KEY] = dict(detail)
        record.settings_json = settings
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()
    return True


def live_deployment_entries_halted(deployment_id: str) -> bool:
    """Fresh read of the entry-halt flag; a read failure counts as halted.

    Entries are the dangerous direction, so an unreadable deployment row must
    fail closed here - the caller blocks the entry rather than trading on a
    stale answer. A missing row reads as *not* halted: the ACTIVE-status gate
    upstream already refuses dispatch for a deployment that is gone, and this
    flag can only exist on a row that does.
    """
    try:
        deployment = get_live_deployment(str(deployment_id or "").strip())
    except Exception:  # except-kind: money-decision - read failure fails closed as halted
        return True
    if deployment is None:
        return False
    return entries_halt_marker_is_halted(
        (deployment.settings or {}).get(ENTRIES_HALT_SETTINGS_KEY)
    )


def live_deployment_entries_halt_marker(deployment_id: str) -> Mapping[str, Any] | None:
    """The persisted entries-halt marker dict, or ``None`` when absent/unreadable.

    Unlike :func:`live_deployment_entries_halted` this distinguishes *who* set
    the halt, which the reconciler needs to write and audit only on the
    transition into a halt it owns.
    """
    try:
        deployment = get_live_deployment(str(deployment_id or "").strip())
    except Exception:  # except-kind: money-decision - unreadable marker reads as absent
        return None
    if deployment is None:
        return None
    marker = (deployment.settings or {}).get(ENTRIES_HALT_SETTINGS_KEY)
    return dict(marker) if isinstance(marker, dict) else None


def resume_live_deployment_entries_halt(deployment_id: str) -> bool:
    """Clear the halt only when the broker reconciler set it.

    Returns ``True`` when a reconciler-owned halt was actually removed, so the
    caller can audit the resume. An operator-set or unmarked value is left
    alone.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, normalized)
        if record is None:
            return False
        settings = dict(record.settings_json or {})
        halt = settings.get(ENTRIES_HALT_SETTINGS_KEY)
        if not isinstance(halt, dict) or halt.get("by") != ENTRIES_HALT_ACTOR:
            return False
        settings.pop(ENTRIES_HALT_SETTINGS_KEY, None)
        record.settings_json = settings
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()
    return True


def mark_live_deployment_stopped_enforced(deployment_id: str) -> bool:
    """Record that STOPPED enforcement completed for this deployment.

    Only called when the adapter's cancel/flatten sweeps were *complete*; a
    partial sweep must stay unmarked so the next tick retries it.

    The stamp is written by a single conditional ``UPDATE`` and refused (returns
    ``False``, nothing written) unless, at that instant,

    * the deployment is still ``STOPPED`` - a resume between the sweep and the
      write must not leave a stamp on a live deployment, because the stamp is
      what disables the next enforcement; and
    * no submission lease exists for it, live *or* expired-but-unreleased. A
      lease means a submit may still be in flight at the broker and can fill
      after the flatten, and an expired lease means an outcome was never
      observed. Persisting the stamp then would stop the daemon retrying the
      flatten for exactly the fill it has not seen yet. New leases cannot be
      taken once the deployment is ``STOPPED`` (the claim is status-gated), so
      checking here, atomically with the write, is sufficient.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    now = _utcnow_naive()
    with get_session() as session:
        result = session.execute(
            text(
                "UPDATE live_deployments "
                "SET stopped_enforced_at = :now, updated_at = :now "
                "WHERE id = :deployment_id AND UPPER(status) = 'STOPPED' "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM live_deployment_submission_claims "
                "  WHERE deployment_id = :deployment_id)"
            ),
            {"now": now, "deployment_id": normalized},
        )
        session.commit()
        return int(cast(CursorResult[Any], result).rowcount or 0) == 1


def clear_live_deployment_stopped_enforced(deployment_id: str) -> bool:
    """Forget the enforcement stamp so a later STOPPED transition re-enforces.

    The status transition clears it transactionally; this helper exists for the
    daemon's cleanup path, which may observe a deployment that left STOPPED
    without a status write it performed itself.
    """
    normalized = str(deployment_id or "").strip()
    if not normalized:
        return False
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, normalized)
        if record is None:
            return False
        record.stopped_enforced_at = None
        record.updated_at = _utcnow_naive()
        session.add(record)
        session.commit()
    return True


def _normalize_kill_switch_scope(scope: object) -> str:
    """Normalize and validate one halt scope, or refuse it.

    The reserved global scope is only accepted in its exact spelling: a padded
    or differently-cased ``Global`` would be read back as an *account* scope, so
    the halt would silently cover one account named "Global" instead of every
    account.
    """
    normalized = str(scope or "").strip()
    if not normalized:
        raise ValueError("kill switch scope must not be empty")
    if normalized.upper() == KILL_SWITCH_GLOBAL_SCOPE.upper():
        if normalized != KILL_SWITCH_GLOBAL_SCOPE:
            raise ValueError(
                f"'{normalized}' looks like the reserved global halt scope; "
                f"write it exactly as '{KILL_SWITCH_GLOBAL_SCOPE}'"
            )
        return KILL_SWITCH_GLOBAL_SCOPE
    return normalized


def _assert_not_reserved_kill_switch_scope(account_id: object) -> None:
    """Refuse an account id that would collide with the reserved halt scope.

    The kill switch's global scope and an account scope are one column, so an
    account literally named ``global`` could not be halted as an account: writing
    a halt for it would halt every account instead of that one. Refused at
    creation rather than at halt time, so the ambiguity never exists to be
    resolved under pressure.
    """
    normalized = str(account_id or "").strip()
    if normalized.upper() == KILL_SWITCH_GLOBAL_SCOPE.upper():
        raise ValueError(
            f"'{account_id}' is the reserved kill switch scope and cannot be a "
            f"live account id; halting that account would halt every account"
        )


def _kill_switch_scope_is_unknown_account(scope: str) -> bool:
    """Whether ``live_accounts`` *proves* this scope names no account.

    ``True`` only for a lookup that answered. A lookup that failed cannot prove
    the scope is a typo, and refusing the halt on that basis would make a broken
    read the reason trading kept running - the opposite of what a kill switch is
    for.
    """
    # Lazy: accounts_store reaches back into this module for the scope rules,
    # so the import stays function-local like its counterpart there.
    import live_runner.accounts_store as accounts_store

    try:
        known = {str(account.id) for account in accounts_store.list_live_accounts()}
    except Exception as exc:  # except-kind: money-decision - halt written; read must not disarm
        logger.warning(
            "Could not verify the kill switch account scope %s; writing the halt anyway",
            scope,
            extra={"data": {"scope": scope, "error": repr(exc)}},
        )
        return False
    return scope not in known


def set_live_kill_switch(
    scope: object,
    mode: object,
    *,
    actor: str = "unknown",
    reason: str = "",
) -> LiveKillSwitchState:
    """Halt ``scope`` in ``mode``, and return the stored state.

    ``mode`` must be one of the modes ``live_runner.kill_switch`` defines. It is
    normalized (case, padding) here so every reader sees the same spelling, and
    an unrecognized mode is refused rather than stored for a later reader to
    interpret - a misspelling that reached the table would either halt nothing
    while reporting a halt, or be read as the strictest mode.

    Re-setting an already halted scope escalates in place: the mode is replaced
    but ``halted_at``, ``halted_by`` and ``reason`` are not, because the account
    has been halted continuously since the first write and that instant - and
    whoever set it - is what an incident review asks for. The escalation itself is
    attributed in ``live_control_audit``, which records the actor of every write.
    Escalating never needs a restart to take effect either - the daemon keys its
    re-sweep on the mode, so a change re-sweeps immediately.

    A *weaker* mode on a standing halt is refused. The halt is an operator
    emergency control, and a step-down from ``flatten`` to ``entries`` would stop
    the sweeps while the row still reads as halted - silently weakening the one
    control that must not weaken by accident (a stale tab, a mistyped mode, a
    half-finished script). Lifting is ``clear_live_kill_switch``, which states
    what it did and attributes it; weakening is not a quiet edit.

    Re-arming a *cleared* scope is a new episode, not an escalation: one row per
    scope has nowhere else to keep the earlier episode's instant, and reporting
    that one would claim the account had been halted continuously since then -
    which is precisely what the clear denied.

    An account scope that matches no live account is refused: a typo'd id writes
    a halt that covers nothing while the operator reads it as armed. The check
    is skipped only when the accounts cannot be read at all (see
    :func:`_kill_switch_scope_is_unknown_account`).
    """
    normalized_scope = _normalize_kill_switch_scope(scope)
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in KILL_SWITCH_MODES:
        raise ValueError(
            f"Unknown kill switch mode {mode!r}; expected one of "
            f"{', '.join(sorted(KILL_SWITCH_MODES))}"
        )
    if (
        normalized_scope != KILL_SWITCH_GLOBAL_SCOPE
        and _kill_switch_scope_is_unknown_account(normalized_scope)
    ):
        raise ValueError(
            f"Refusing to write a kill switch halt for unknown live account "
            f"'{normalized_scope}'; a typo'd scope would halt nothing while "
            f"reporting a halt"
        )
    actor_name = str(actor or "unknown").strip() or "unknown"
    init_db()
    with get_session() as session:
        # Take the write lock before the weaken check, not after it: the check
        # and the write must be one atomic fact, or two concurrent halts (a CLI
        # 'flatten' and a viewer 'orders', say) both pass on the same snapshot
        # and the last commit silently steps the halt down. BEGIN IMMEDIATE
        # serialises the check against every other writer, the same way the
        # submission-claim and re-point paths do.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveKillSwitchModel, normalized_scope)
            now = _utcnow_naive()
            if (
                record is not None
                and record.cleared_at is None
                and str(record.mode) in KILL_SWITCH_MODES
                and KILL_SWITCH_MODES.index(normalized_mode)
                < KILL_SWITCH_MODES.index(str(record.mode))
            ):
                raise ValueError(
                    f"Refusing to weaken a standing kill switch halt on "
                    f"'{normalized_scope}' from '{record.mode}' to '{normalized_mode}'; "
                    "lift the halt instead (clear_live_kill_switch)"
                )
            if record is None:
                record = LiveKillSwitchModel(
                    scope=normalized_scope,
                    mode=normalized_mode,
                    halted_at=now,
                    halted_by=actor_name,
                    reason=str(reason or ""),
                )
                session.add(record)
            else:
                record.mode = normalized_mode
                if record.cleared_at is not None or record.halted_at is None:
                    # A new episode (the row was cleared) or a row that never carried
                    # an instant gets one now, and it is attributed to whoever armed
                    # it. An escalation of a standing halt keeps the original actor,
                    # reason and instant, because the account has been halted since
                    # then and by them.
                    record.halted_at = now
                    record.halted_by = actor_name
                    record.reason = str(reason or "")
                # A row that was cleared is un-cleared by this write: the halt is
                # live again, and a stale cleared_at would read it back as lifted.
                record.cleared_at = None
                record.cleared_by = None
            session.commit()
            session.refresh(record)
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise
        return record.to_state()


def clear_live_kill_switch(
    scope: object,
    *,
    actor: str = "unknown",
) -> bool:
    """Lift the halt on ``scope``. ``False`` when it was not halted.

    The row is kept and stamped rather than deleted, so the history above stays
    readable. Clearing a scope that is already clear is reported as a no-op
    instead of rewriting a second clear over the first one's attribution.
    """
    normalized_scope = _normalize_kill_switch_scope(scope)
    actor_name = str(actor or "unknown").strip() or "unknown"
    init_db()
    with get_session() as session:
        # Same write lock as set_live_kill_switch: a resume racing a halt must
        # serialise, not interleave a stale read into a lost update.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveKillSwitchModel, normalized_scope)
            if record is None or record.cleared_at is not None:
                return False
            record.cleared_at = _utcnow_naive()
            record.cleared_by = actor_name
            session.add(record)
            session.commit()
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise
    return True


def get_live_kill_switch_state(scope: object) -> LiveKillSwitchState | None:
    """One scope's stored state, cleared or active, or ``None`` if never halted."""
    normalized_scope = _normalize_kill_switch_scope(scope)
    init_db()
    with get_session() as session:
        record = session.get(LiveKillSwitchModel, normalized_scope)
        return None if record is None else record.to_state()


def read_live_kill_switch_scopes() -> dict[str, str]:
    """``{scope: mode}`` for every scope halted right now.

    One query, and it is the only read the daemon's hot paths make: the entry
    gate runs it before every entry and the tick enforcement once per tick. A
    scope cleared (or never halted) is simply absent.

    Raises on a database failure rather than returning ``{}``: an empty result
    is indistinguishable from "nothing is halted", which is the one answer that
    must never be produced by an unreadable database.
    """
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveKillSwitchModel.scope, LiveKillSwitchModel.mode).where(
                col(LiveKillSwitchModel.cleared_at).is_(None)
            )
        ).all()
    return {str(scope): str(mode) for scope, mode in rows}


def list_stopped_enforced_deployment_ids() -> set[str]:
    """Deployment ids whose STOPPED enforcement already completed.

    Read once at daemon startup to rebuild the in-memory ledger, so a restart
    does not repeat cancel/flatten work that is already done.
    """
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveDeploymentModel.id).where(
                col(LiveDeploymentModel.stopped_enforced_at).is_not(None)
            )
        ).all()
    return {str(row) for row in rows}


def record_live_control_audit(
    *,
    action: str,
    target_type: str,
    target_id: str,
    actor: str = "unknown",
    succeeded: bool = True,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one state-changing live control to the audit trail.

    Written on the failure path as well as the success path, and deliberately
    never raises: an audit write that could abort the operation it is recording
    would be a worse failure than the missing record, so a failure here is logged
    and the caller carries on.
    """
    payload = {
        "id": str(uuid4()),
        "actor": str(actor or "unknown").strip() or "unknown",
        "action": str(action or "").strip(),
        "target_type": str(target_type or "").strip(),
        "target_id": str(target_id or "").strip(),
        "succeeded": bool(succeeded),
        "detail": dict(detail or {}),
    }
    try:
        init_db()
        with get_session() as session:
            session.add(
                LiveControlAuditModel(
                    id=payload["id"],
                    actor=payload["actor"],
                    action=payload["action"],
                    target_type=payload["target_type"],
                    target_id=payload["target_id"],
                    succeeded=payload["succeeded"],
                    detail_json=payload["detail"],
                )
            )
            session.commit()
    except Exception as exc:  # pragma: no cover - defensive  # except-kind: money-decision
        # Audit persistence failure is logged; the audited change already committed and stands.
        logger.error(
            "Could not write the live control audit record; the change itself stands",
            extra={"data": {"action": payload["action"], "error": repr(exc)}},
        )
    return payload


def list_live_control_audit(
    *,
    limit: int = 100,
    target_id: str | None = None,
    action: str | None = None,
    created_after: datetime | None = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Most recent first. Read-only; there is no delete path on purpose.

    ``limit`` is capped at 1000 rows per page; callers needing a complete
    window must bound it with ``created_after`` and page with ``offset`` -
    the cap silently drops the oldest rows otherwise.
    """
    bounded = max(1, min(int(limit or 100), 1000))
    bounded_offset = max(0, int(offset or 0))
    init_db()
    with get_session() as session:
        statement = select(LiveControlAuditModel)
        if target_id:
            statement = statement.where(
                LiveControlAuditModel.target_id == str(target_id).strip()
            )
        if action is not None:
            statement = statement.where(
                LiveControlAuditModel.action == str(action).strip()
            )
        if created_after is not None:
            # ``created_at`` is stored naive UTC (``_utcnow_naive``).
            if created_after.tzinfo is not None:
                created_after = created_after.astimezone(timezone.utc).replace(
                    tzinfo=None
                )
            statement = statement.where(
                LiveControlAuditModel.created_at >= created_after
            )
        rows = session.exec(
            statement.order_by(
                col(LiveControlAuditModel.created_at).desc(),
                col(LiveControlAuditModel.id).desc(),
            )
            .offset(bounded_offset)
            .limit(bounded)
        ).all()
    return [
        {
            "id": row.id,
            "created_at": row.created_at.isoformat(),
            "actor": row.actor,
            "action": row.action,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "succeeded": row.succeeded,
            "detail": row.detail_json or {},
        }
        for row in rows
    ]


# ─── Loss circuit breaker (#301) ─────────────────────────────────────────────
#
# One row per scope in ``live_loss_breaker_state``. The observe/latch/reset
# helpers are deliberately dumb storage: threshold evaluation lives in
# ``live_runner.loss_breaker`` so this layer never decides whether trading is
# allowed. ``observe`` is the only writer of the equity series; its
# read-modify-write runs under a per-scope ``threading.Lock`` so the balance
# poll and an entry check observing the same scope from different worker
# threads cannot lose each other's update (a lost ``peak_equity`` update would
# understate drawdown; two first observations at once would raise
# ``IntegrityError`` on the primary key).

_OBSERVE_LOCKS_GUARD = threading.Lock()


_OBSERVE_LOCKS: dict[str, threading.Lock] = {}


def _loss_breaker_observe_lock(scope: str) -> threading.Lock:
    with _OBSERVE_LOCKS_GUARD:
        lock = _OBSERVE_LOCKS.get(scope)
        if lock is None:
            lock = threading.Lock()
            _OBSERVE_LOCKS[scope] = lock
        return lock


def _loss_breaker_utc_day(observed_at: datetime) -> str:
    """The UTC calendar day ``observed_at`` falls on, as ``YYYY-MM-DD``."""
    return utc_day_key(observed_at)


def get_live_loss_breaker_state(scope: str) -> LiveLossBreakerRecord | None:
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        return None
    init_db()
    with get_session() as session:
        row = session.get(LiveLossBreakerStateModel, normalized_scope)
    return row.to_record() if row is not None else None


def list_live_loss_breaker_states(
    account_id: str | None = None,
) -> list[LiveLossBreakerRecord]:
    init_db()
    with get_session() as session:
        statement = select(LiveLossBreakerStateModel).order_by(
            col(LiveLossBreakerStateModel.scope).asc()
        )
        if account_id is not None:
            statement = statement.where(
                LiveLossBreakerStateModel.account_id == str(account_id)
            )
        rows = session.exec(statement).all()
    return [row.to_record() for row in rows]


def _apply_loss_breaker_observation(
    row: LiveLossBreakerStateModel,
    *,
    equity_value: float,
    observed_naive: datetime,
    anchor_value: float | None,
) -> None:
    """Apply one equity observation to an existing breaker ``row``.

    The series math itself lives in ``shared.loss_breaker``
    (:func:`observe_loss_breaker_series`) — the same state machine the
    backtest ``rules.loss_breaker`` rule runs (#431). UTC day boundary:
    the daily breaker resets automatically. The new day's baseline is the
    equity last seen before the boundary, not this observation - a gap
    across midnight is a loss of the new day, not its starting capital.
    ``equity_anchor`` is write-once: it is filled only while the row's
    anchor is NULL, so the scope's equity series moves only with the
    deployment's own P&L afterwards.
    """
    prior = LossBreakerSeries(
        utc_day=row.utc_day,
        day_start_equity=float(row.day_start_equity),
        peak_equity=float(row.peak_equity),
        daily_breached=bool(row.daily_breached),
        drawdown_breached=bool(row.drawdown_breached),
        last_equity=(
            float(row.last_equity) if row.last_equity is not None else None
        ),
    )
    nxt = observe_loss_breaker_series(prior, equity_value, observed_naive)
    row.utc_day = nxt.utc_day
    row.day_start_equity = nxt.day_start_equity
    row.daily_breached = nxt.daily_breached
    row.drawdown_breached = nxt.drawdown_breached
    row.peak_equity = nxt.peak_equity
    row.last_equity = nxt.last_equity
    if row.equity_anchor is None and anchor_value is not None:
        row.equity_anchor = anchor_value
    row.last_observed_at = observed_naive
    row.updated_at = observed_naive


def _validate_loss_breaker_series(
    normalized_scope: str,
    equity_value: float,
    anchor_value: float | None,
    *,
    equity_raw: object,
    anchor_raw: object,
) -> None:
    """Refuse a non-finite equity/anchor or an anchor on an account scope."""
    if not math.isfinite(equity_value):
        raise ValueError(f"loss breaker equity must be finite, got {equity_raw!r}")
    if anchor_value is not None and not math.isfinite(anchor_value):
        raise ValueError(
            f"loss breaker equity anchor must be finite, got {anchor_raw!r}"
        )
    if anchor_value is not None and normalized_scope.startswith("account:"):
        raise ValueError(
            "account scopes never carry an equity anchor; "
            f"got one for {normalized_scope!r}"
        )


def _observe_live_loss_breaker_row(
    normalized_scope: str,
    normalized_account: str,
    observed_at: datetime,
    resolve_series: Callable[
        [LiveLossBreakerRecord | None], tuple[float, float | None]
    ],
) -> LiveLossBreakerRecord:
    """One atomic equity-series write for ``normalized_scope``.

    ``resolve_series`` is invoked INSIDE the write transaction with the
    scope's current record (``None`` when it has no row yet) and returns
    ``(equity, equity_anchor_to_persist)``. Because the row read, the series
    computation and the write share one ``BEGIN IMMEDIATE`` transaction, a
    concurrent writer (the ``re-anchor`` CLI in another process) cannot land
    between the anchor read and the series write - the deployment scope's
    equity is always computed from the anchor that is actually stored.
    """
    observed_naive = _naive_utc(observed_at)
    utc_day = _loss_breaker_utc_day(observed_at)

    init_db()
    with _loss_breaker_observe_lock(normalized_scope), get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            row = session.get(LiveLossBreakerStateModel, normalized_scope)
            prior = row.to_record() if row is not None else None
            equity_raw, anchor_raw = resolve_series(prior)
            equity_value = float(equity_raw)
            anchor_value = (
                float(anchor_raw) if anchor_raw is not None else None
            )
            _validate_loss_breaker_series(
                normalized_scope,
                equity_value,
                anchor_value,
                equity_raw=equity_raw,
                anchor_raw=anchor_raw,
            )
            if row is None:
                row = LiveLossBreakerStateModel(
                    scope=normalized_scope,
                    account_id=normalized_account,
                    utc_day=utc_day,
                    day_start_equity=equity_value,
                    peak_equity=equity_value,
                    daily_breached=False,
                    drawdown_breached=False,
                    last_equity=equity_value,
                    last_observed_at=observed_naive,
                    equity_anchor=anchor_value,
                    breach_detail_json=None,
                    updated_at=observed_naive,
                )
                session.add(row)
            else:
                if (
                    normalized_scope.startswith("deployment:")
                    and row.account_id != normalized_account
                ):
                    # The deployment was re-pointed at another account: the
                    # row follows it, so the old account's scope list (and
                    # its re-anchor P&L total) stops counting a deployment
                    # that no longer trades there.
                    row.account_id = normalized_account
                _apply_loss_breaker_observation(
                    row,
                    equity_value=equity_value,
                    observed_naive=observed_naive,
                    anchor_value=anchor_value,
                )
            session.add(row)
            session.commit()
            session.refresh(row)
            return row.to_record()
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise


def observe_live_loss_breaker_series(
    scope: str,
    account_id: str,
    observed_at: datetime,
    resolve_series: Callable[
        [LiveLossBreakerRecord | None], tuple[float, float | None]
    ],
) -> LiveLossBreakerRecord:
    """Observe ``scope`` with its equity computed inside the write transaction.

    ``resolve_series`` receives the scope's current record (``None`` when it
    has no row yet) and returns ``(equity, equity_anchor_to_persist)``; it
    runs after ``BEGIN IMMEDIATE``, so the anchor it reads and the series it
    writes are one atomic step. Deployment scopes use this: their equity is
    ``equity_anchor + own P&L``, and computing it from a separately-read
    anchor would let a concurrent ``re-anchor`` overwrite the series with a
    stale-anchor value.
    """
    normalized_scope = str(scope or "").strip()
    normalized_account = str(account_id or "").strip()
    if not normalized_scope or not normalized_account:
        raise ValueError(
            "observe_live_loss_breaker_series requires a scope and an account_id"
        )
    return _observe_live_loss_breaker_row(
        normalized_scope, normalized_account, observed_at, resolve_series
    )


def observe_live_loss_breaker(
    scope: str,
    account_id: str,
    equity: float,
    observed_at: datetime,
    *,
    equity_anchor: float | None = None,
) -> LiveLossBreakerRecord:
    """Record one equity observation for ``scope`` and return the new state.

    First observation of a UTC day re-bases ``day_start_equity`` to the last
    equity observed before the boundary (the closest available estimate of
    start-of-day equity - it also captures an overnight gap a fresh baseline
    would hide) and clears the daily latch; with no earlier observation the
    current equity is the baseline. ``peak_equity`` only ever rises here - it
    is re-based solely by ``reset_live_loss_breaker_drawdown``. Breach flags
    are not evaluated here; ``latch_live_loss_breaker_breach`` owns them.

    A scope's first-ever observation always seeds ``day_start_equity`` and
    ``peak_equity`` from THAT observation - never from another scope's
    baseline. A deployment scope observes a synthetic equity on a different
    basis than the account scope, so inheriting the account row's baseline
    would trip a brand-new deployment instantly (or hide its first-day
    losses).

    ``equity_anchor`` is the deployment scope's anchored base (the scope's
    equity with its own P&L removed; see ``LiveLossBreakerRecord``). It is
    written only while the row's anchor is NULL - the first anchored
    observation fixes it and ``observe`` never rewrites it, so the scope's
    equity series moves only with the deployment's own P&L afterwards.
    ``reset_live_loss_breaker_drawdown`` is the only other writer.

    Scopes whose equity must be computed from the stored row (deployment
    scopes: ``anchor + own P&L``) must use
    :func:`observe_live_loss_breaker_series` instead, so the anchor read and
    the series write stay inside one transaction.
    """
    normalized_scope = str(scope or "").strip()
    normalized_account = str(account_id or "").strip()
    if not normalized_scope or not normalized_account:
        raise ValueError("observe_live_loss_breaker requires a scope and an account_id")
    equity_value = float(equity)
    if not math.isfinite(equity_value):
        raise ValueError(f"loss breaker equity must be finite, got {equity!r}")
    anchor_value = (
        float(equity_anchor) if equity_anchor is not None else None
    )
    if anchor_value is not None and not math.isfinite(anchor_value):
        raise ValueError(
            f"loss breaker equity anchor must be finite, got {equity_anchor!r}"
        )
    if anchor_value is not None and normalized_scope.startswith("account:"):
        raise ValueError(
            "account scopes never carry an equity anchor; "
            f"got one for {normalized_scope!r}"
        )
    return _observe_live_loss_breaker_row(
        normalized_scope,
        normalized_account,
        observed_at,
        lambda _record: (equity_value, anchor_value),
    )


def latch_live_loss_breaker_breach(
    scope: str,
    kind: str,
    detail: dict[str, Any],
    latched_at: datetime,
) -> bool:
    """Set the ``daily``/``drawdown`` latch on ``scope``; True when it transitions.

    The return value is what the caller alerts on: a scope already latched for
    that kind reports False so a standing breach alerts once per episode, not
    once per observation.
    """
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        raise ValueError("latch_live_loss_breaker_breach requires a scope")
    if kind not in {"daily", "drawdown"}:
        raise ValueError(f"unknown loss breaker breach kind {kind!r}")
    latched_naive = _naive_utc(latched_at)

    init_db()
    with get_session() as session:
        row = session.get(LiveLossBreakerStateModel, normalized_scope)
        if row is None:
            raise KeyError(f"no loss breaker state for scope {normalized_scope!r}")
        flag = "daily_breached" if kind == "daily" else "drawdown_breached"
        already = bool(getattr(row, flag))
        setattr(row, flag, True)
        row.breach_detail_json = dict(detail)
        row.updated_at = latched_naive
        session.add(row)
        session.commit()
        return not already


def reset_live_loss_breaker_drawdown(
    scope: str,
    equity: float,
    reset_at: datetime,
) -> LiveLossBreakerRecord | None:
    """Operator reset of the drawdown breaker: clear the latch, re-base the peak.

    ``peak_equity`` is set to the current equity, not kept: the drawdown
    breaker measures from the peak, so a reset that kept the old high-water
    mark would re-trip on the very next observation. Returns ``None`` when the
    scope has no state row.

    A deployment scope's ``equity_anchor`` shifts by the same delta so the
    synthetic equity series (``equity_anchor + own P&L``) continues from the
    re-based equity instead of jumping back to the pre-reset anchor. Account
    scopes never carry an anchor, so this is a no-op for them.
    """
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        raise ValueError("reset_live_loss_breaker_drawdown requires a scope")
    equity_value = float(equity)
    if not math.isfinite(equity_value):
        raise ValueError(f"loss breaker equity must be finite, got {equity!r}")
    reset_naive = _naive_utc(reset_at)

    init_db()
    with get_session() as session:
        row = session.get(LiveLossBreakerStateModel, normalized_scope)
        if row is None:
            return None
        previous_equity = (
            float(row.last_equity) if row.last_equity is not None else None
        )
        row.drawdown_breached = False
        row.peak_equity = equity_value
        row.last_equity = equity_value
        if row.equity_anchor is not None and previous_equity is not None:
            row.equity_anchor = float(row.equity_anchor) + (
                equity_value - previous_equity
            )
        row.last_observed_at = reset_naive
        row.updated_at = reset_naive
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.to_record()


def reanchor_live_loss_breaker_deployment(
    scope: str,
    *,
    equity_anchor: float,
    reanchored_at: datetime,
    account_id: str,
) -> LiveLossBreakerRecord | None:
    """Operator re-anchor of a deployment scope's ``equity_anchor``.

    Sets ``equity_anchor`` to ``equity_anchor`` (the CURRENT residual -
    account equity minus the sum of all deployment P&L on the account) and
    moves ``last_equity`` to ``equity_anchor + own P&L``, where own P&L is
    ``last_equity - old equity_anchor`` read from the SAME row inside the
    write transaction when the row is already on ``account_id`` (a re-pointed
    row that has not been observed on the new account contributes 0 - its
    stored P&L belongs to the old account's residual basis), shifting
    ``day_start_equity`` and ``peak_equity`` by the same delta so no breaker
    fraction jumps. Existing breach latches are kept: re-anchoring fixes the
    measurement basis (after e.g. a large
    deposit/withdrawal or an account repoint); it does not clear a trip.
    ``account_id`` is the deployment's CURRENT account: the row's
    ``account_id`` is rewritten to it, so a re-pointed deployment's scope
    list and re-anchor P&L total follow the account it actually trades on.

    Deployment scopes only - account scopes never carry an anchor, so they
    are refused. ``last_observed_at`` is left alone: a re-anchor is not a
    market observation. Returns ``None`` when the scope has no state row.
    """
    normalized_scope = str(scope or "").strip()
    if not normalized_scope:
        raise ValueError("reanchor_live_loss_breaker_deployment requires a scope")
    kind, _, _ = normalized_scope.partition(":")
    if kind != "deployment":
        raise ValueError(
            "re-anchor applies to deployment scopes only, got "
            f"{normalized_scope!r}"
        )
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        raise ValueError(
            "reanchor_live_loss_breaker_deployment requires the deployment's "
            "current account_id"
        )
    anchor_value = float(equity_anchor)
    if not math.isfinite(anchor_value):
        raise ValueError(
            f"loss breaker equity anchor must be finite, got {equity_anchor!r}"
        )
    reanchored_naive = _naive_utc(reanchored_at)

    init_db()
    with _loss_breaker_observe_lock(normalized_scope), get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            row = session.get(LiveLossBreakerStateModel, normalized_scope)
            if row is None:
                return None
            if row.last_equity is None:
                raise ValueError(
                    f"loss breaker scope {normalized_scope!r} has no last "
                    "observed equity; there is no series to re-anchor"
                )
            own_pnl = (
                float(row.last_equity) - float(row.equity_anchor)
                if (
                    row.account_id == normalized_account
                    and row.equity_anchor is not None
                )
                else 0.0
            )
            equity_value = anchor_value + own_pnl
            if not math.isfinite(equity_value):
                raise ValueError(
                    "loss breaker scope equity must be finite, got "
                    f"{equity_value!r}"
                )
            delta = equity_value - float(row.last_equity)
            row.equity_anchor = anchor_value
            row.account_id = normalized_account
            row.day_start_equity = float(row.day_start_equity) + delta
            row.peak_equity = float(row.peak_equity) + delta
            row.last_equity = equity_value
            row.updated_at = reanchored_naive
            session.add(row)
            session.commit()
            session.refresh(row)
            return row.to_record()
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise


