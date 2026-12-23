"""Live deployment storage: deployment rows, submission claims, validation.

Split out of ``shared/database.py`` by owner (S01).
"""
from __future__ import annotations

from collections.abc import (
    Mapping,
)
from dataclasses import (
    dataclass,
)
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from typing import (
    Any,
    cast,
)

from sqlalchemy import (
    CursorResult,
    delete,
    func,
    text,
)
from sqlalchemy.exc import (
    IntegrityError,
)
from sqlmodel import (
    Session,
    col,
    select,
)

from shared.constants import (
    normalize_symbols,
)
from shared.db.core import (
    _SQLITE_BEGIN_IMMEDIATE,  # noqa: PLC2701
    _utcnow_naive,  # noqa: PLC2701
    get_session,
    init_db,
)
from shared.db.live_models import (
    LiveAccountModel,
    LiveDeploymentModel,
    LiveDeploymentSubmissionClaimModel,
    LiveExecutionModel,
    LiveSignalModel,
)
from shared.deployment_source import (
    resolve_signal_source_columns,
)
from shared.logging import get_logger
from shared.models import (
    LiveDeploymentConfig,
)
from shared.trailing import (
    validate_live_deployment_trailing_mode,
)

logger = get_logger("database")


#: The status a deployment may open a new position from (#126 decision: a pause or a stop
#: blocks entries in every wording of the rule).
LIVE_DISPATCH_ENTRY_STATUSES: tuple[str, ...] = ("ACTIVE",)

#: The statuses a deployment may close a position from. PAUSED is included on purpose
#: (#126 decision): "stop opening new positions" must not also stop a deployment closing
#: what it already holds, or a pause forced by a broker-order-id conflict would leave the
#: known position open until its stop. STOPPED keeps its own cancel-and-flatten
#: enforcement and is absent.
#:
#: One definition for every gate that has to answer it, here and not next to any one of
#: them, because the three callers live in three modules and widening the exit rule in one
#: of them only is how a close silently stops reaching the broker: the daemon's dispatch
#: statuses (:data:`live_runner.daemon.EXIT_DISPATCH_STATUSES`), the atomic submission
#: claim's SQL filter (:func:`claim_live_deployment_submission`) and the halt's
#: "already halted" set (:func:`pause_live_deployment_for_order_conflict`) all derive from
#: this tuple. The values are module constants written here, never caller text, so no
#: request payload can widen them.
LIVE_DISPATCH_EXIT_STATUSES: tuple[str, ...] = ("ACTIVE", "PAUSED")

#: ``settings`` key the broker reconciler uses for its entry-only halt (#303).
#: The value is a small marker dict; only a marker written by the reconciler
#: itself is cleared automatically (see :func:`resume_live_deployment_entries_halt`).
ENTRIES_HALT_SETTINGS_KEY = "broker_reconciliation_entries_halted"

ENTRIES_HALT_ACTOR = "broker_reconciliation"






def _deployment_trailing_timeframe(deployment: Any) -> str:
    """The timeframe a deployment signals on (signal_config override, else its own)."""
    return deployment.signal_timeframe





def list_live_deployments() -> list[LiveDeploymentConfig]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveDeploymentModel).order_by(
                col(LiveDeploymentModel.created_at).desc(),
                col(LiveDeploymentModel.id).desc(),
            )
        ).all()
    return [row.to_live_deployment() for row in rows]





def get_live_deployment(deployment_id: str) -> LiveDeploymentConfig | None:
    init_db()
    with get_session() as session:
        row = session.get(LiveDeploymentModel, deployment_id)
        if row is None:
            return None
    return row.to_live_deployment()





@dataclass(frozen=True)
class LiveDeploymentSnapshot:
    """A deployment as it was read, plus what else a check of it relied on.

    ``updated_at`` catches what the fields cannot: a row stopped and paused again in
    the meantime reads the same, but somebody has decided about it since. The account
    and the unresolved broker order id conflicts live in other tables, so changing
    them leaves the deployment row untouched.
    """

    deployment: LiveDeploymentConfig
    updated_at: datetime
    account_identity: tuple[str | None, ...]
    conflicting_broker_order_ids: tuple[str, ...]


def get_live_deployment_snapshot(deployment_id: str) -> LiveDeploymentSnapshot | None:
    """Read a deployment for a check whose result a later write depends on."""
    init_db()
    with get_session() as session:
        record = session.get(LiveDeploymentModel, deployment_id)
        return None if record is None else _live_deployment_snapshot(session, record)


def _live_deployment_snapshot(
    session: Session, record: LiveDeploymentModel
) -> LiveDeploymentSnapshot:
    from live_runner.ledger.store import conflicting_broker_order_ids_of_deployment

    account = session.get(LiveAccountModel, record.account_id)
    return LiveDeploymentSnapshot(
        deployment=record.to_live_deployment(),
        updated_at=record.updated_at,
        # The plain columns: a stored row the config model refuses must not turn a
        # comparison into an error.
        account_identity=(
            ()
            if account is None
            else (account.broker, account.name, account.ctid, account.broker_login)
        ),
        conflicting_broker_order_ids=conflicting_broker_order_ids_of_deployment(
            session, record.id
        ),
    )


class LiveDeploymentChangedError(RuntimeError):
    """Raised when a deployment is no longer the row the caller's checks were about."""

    def __init__(self, deployment_id: str, current: LiveDeploymentConfig) -> None:
        super().__init__(
            f"Deployment {deployment_id}, its account or its broker order conflicts "
            f"was changed while its resume was being checked (it is now "
            f"{current.status}); nothing was written. Reload it and resume it again "
            "if that is still intended."
        )
        self.current = current


def _resolve_deployment_signal_source(deployment: LiveDeploymentConfig) -> tuple[str, str]:
    """Validate and normalize the deployment signal source type and source.

    The reconciliation itself is ``shared.deployment_source``'s one normaliser
    (G05); this wrapper only names the deployment for the error path.
    """
    return resolve_signal_source_columns(
        deployment.signal_source, deployment.signal_source_type
    )





def _stockkit_route_env() -> dict[str, str]:
    """Accounts-env values for StockKit route validation, best effort.

    Routing validation still runs (and fails closed for a route it can no
    longer resolve), but an unreadable accounts env must not be silent: it
    changes which account number a route resolves to.
    """
    try:
        from live_runner.accounts_env import DEFAULT_ACCOUNTS_ENV
        from live_runner.accounts_env import load as load_accounts_env_values

        return load_accounts_env_values(DEFAULT_ACCOUNTS_ENV)
    except Exception as exc:  # except-kind: money-decision - falls back to static table, logged
        logger.warning(
            "Could not load the accounts env for StockKit route validation; "
            "falling back to the static route table: %s",
            exc,
        )
        return {}





def _validate_deployment_settings_rules(
    deployment: LiveDeploymentConfig,
    *,
    account_id: str | None = None,
    env_values: Mapping[str, str] | None = None,
) -> None:
    """The deployment-validity rules that need no account row.

    G05: create and account re-point run these before the account lookup,
    exactly where create has always run them - a malformed settings value is
    refused before an unknown account is even looked up.

    ``account_id`` overrides which account's env-scoped limits apply: on a
    re-point the deployment still carries its source ``account_id`` until the
    write lands, but the breaker limits that will govern it are the target's.
    ``env_values`` is the caller's accounts-env view so the loss-breaker
    lookup does not re-read the file the route check already loaded.
    """
    from live_runner.broker_reconciliation import validate_broker_reconciliation_settings
    from live_runner.loss_breaker import deployment_loss_breaker_limits
    from live_runner.pre_submit_caps import validate_pre_submit_cap_settings
    from risk.live import (
        deployment_position_limits,
        entry_gate_settings,
        warn_when_deployment_cap_resolves_to_the_account_cap,
    )

    # Entry-gate settings (#125) are refused at creation, not first at
    # dispatch: a value such as max_entry_deviation_sl_fraction=25 would
    # otherwise sit in the database until the first signal is rejected.
    entry_gate_settings(deployment.settings)
    # Same for the position caps (#422): a malformed max_positions or
    # max_deployment_positions must not sit in the database until the first
    # entry is refused by it.
    deployment_position_limits(deployment.settings)
    warn_when_deployment_cap_resolves_to_the_account_cap(deployment.settings)
    # Same for the broker-reconciliation settings (#303): a typo'd boolean
    # or out-of-range interval is refused here, not silently defaulted later.
    validate_broker_reconciliation_settings(deployment.settings)
    # Same for the pre-submit hard caps (#302): a malformed cap must not sit
    # in the database until the first order is refused by it.
    validate_pre_submit_cap_settings(deployment.settings)
    # Loss breaker settings (#301) get the same treatment: a malformed
    # threshold would otherwise refuse every entry at dispatch.
    deployment_loss_breaker_limits(
        deployment, env_values=env_values, account_id=account_id
    )





def _validate_deployment_write_rules(
    deployment: LiveDeploymentConfig,
    account: LiveAccountModel,
    route_env: Mapping[str, str],
) -> None:
    """The deployment-validity rules that need the account row.

    G05: create and account re-point run this after
    :func:`_validate_deployment_settings_rules`, in the same order, so a
    deployment that one write path accepts the other cannot refuse for.
    ``live_runner.deployment_validation.validate_deployment`` composes the
    same rule functions for the non-DB entry points (YAML load, daemon load,
    the viewer endpoints); this layer cannot import it (``shared`` must not
    depend on ``live_runner``), so the rule *functions* are the shared
    vocabulary and these two helpers are their DB-write composition.
    """
    from live_runner.stockkit_routing import validate_stockkit_deployment_route

    # Validate routing against the account's broker-reported identity, not
    # the local account id, which is a different identifier space. The
    # accounts-env is supplied so route resolution follows the configured
    # account labels rather than a hardcoded table.
    validate_stockkit_deployment_route(
        deployment,
        account_broker_login=account.broker_login or account.ctid or "",
        accounts_env_values=route_env,
    )
    # #150/#167 fail closed: live trailing support is per broker, and this
    # is where the deployment's broker is first known. Both the mode the
    # deployment sets explicitly and the one its signal processor emits by
    # default are checked (the bot's own config is where #150's defect came
    # from), so a deployment that could never run its trail is refused here
    # instead of signal by signal.
    validate_live_deployment_trailing_mode(
        deployment,
        context=f"live deployment '{deployment.strategy_name}'",
        broker=account.broker,
        timeframe=_deployment_trailing_timeframe(deployment),
    )
    # Defensive only: ``LiveDeploymentConfig.status`` is a ``Literal`` the
    # model already enforces, so this cannot fire for a model-validated row.
    # It stays as the single copy at the write boundary - the last check
    # before a status is persisted (G05 review N1).
    deployment_status = str(deployment.status or "ACTIVE").upper()
    if deployment_status not in {"ACTIVE", "PAUSED", "STOPPED"}:
        raise ValueError(f"Invalid deployment status '{deployment.status}'")
    if not normalize_symbols(deployment.symbols):
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no symbols configured"
        )
    if not str(deployment.timeframe or "").strip():
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no timeframe configured"
        )





def create_live_deployment(deployment: LiveDeploymentConfig) -> LiveDeploymentConfig:
    # One accounts-env read feeds both rule layers: the loss-breaker env
    # lookup and the StockKit route resolution see the same values.
    route_env = _stockkit_route_env()
    _validate_deployment_settings_rules(deployment, env_values=route_env)
    init_db()
    with get_session() as session:
        account = session.get(LiveAccountModel, deployment.account_id)
        if account is None:
            raise ValueError(f"Unknown live account '{deployment.account_id}'")
        _validate_deployment_write_rules(deployment, account, route_env)
        deployment_status = str(deployment.status or "ACTIVE").upper()
        signal_source_type, signal_source = _resolve_deployment_signal_source(deployment)
        signal_source_id = str(deployment.signal_source_id or "").strip()
        symbol_filter = normalize_symbols(deployment.symbol_filter)
        record = LiveDeploymentModel.from_live_deployment(deployment)
        record.status = deployment_status
        record.signal_source = signal_source
        record.signal_source_type = signal_source_type
        record.signal_source_id = signal_source_id
        record.symbol_filter_json = symbol_filter
        session.add(record)
        session.commit()
        session.refresh(record)
    return record.to_live_deployment()





def _apply_live_deployment_status_row(row: LiveDeploymentModel, status: str) -> None:
    """Write a deployment's status (and the fields that go with it) on a loaded row.

    One definition for every writer of `live_deployments.status`, in-session and
    session-of-its-own alike, so the two rules that travel with a status change cannot
    drift apart between them. Those rules are what makes a status readable afterwards:
    an unchanged `updated_at` hides the write, and a `stopped_enforced_at` left on a
    non-STOPPED row makes the next skip of the stop enforcement look proven (see the
    STOPPED -> PAUSED -> STOPPED cycle below).
    """
    row.status = status
    if status != "STOPPED":
        # Clear the enforcement stamp in the *same* transaction as the status change.
        # Without this a STOPPED -> PAUSED -> STOPPED cycle keeps the old stamp, and the
        # second stop is skipped as "already enforced" while its positions are still
        # open. Doing it in one commit matters: a crash between the two writes must not
        # leave a non-STOPPED deployment carrying a stamp that disables the next
        # enforcement.
        row.stopped_enforced_at = None
    row.updated_at = _utcnow_naive()





def update_live_deployment_status(
    deployment_id: str,
    status: str,
    *,
    release_entries_halt: bool = True,
    expected: LiveDeploymentSnapshot | None = None,
) -> LiveDeploymentConfig | None:
    """Write a deployment's status; ``None`` when the deployment does not exist.

    With ``expected`` the write happens only while the row is still the one that was
    read: resuming waits for the broker between its checks and this write, and a stop,
    re-point or entry halt that lands in between must win
    (:class:`LiveDeploymentChangedError`).
    """
    next_status = str(status or "").upper()
    if next_status not in {"ACTIVE", "PAUSED", "STOPPED"}:
        raise ValueError(f"Invalid live deployment status '{status}'")
    init_db()
    with get_session() as session:
        if expected is not None:
            # Take the write lock before the comparison, so no other writer can get
            # between it and the commit. Leaving the session rolls it back.
            session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveDeploymentModel, deployment_id)
        if record is None:
            return None
        if expected is not None and _live_deployment_snapshot(session, record) != expected:
            raise LiveDeploymentChangedError(deployment_id, record.to_live_deployment())
        if next_status == "ACTIVE" and release_entries_halt:
            # Resuming is the operator's explicit "trade again": it also
            # releases a broker-reconciliation entry halt. A still-mismatched
            # account is re-halted on the next pass, so this cannot hide a
            # live divergence - it only ends the halt early by decision.
            # ``release_entries_halt=False`` is for internal status writes
            # that merely restore a previous state (the delete endpoint's
            # rollback): they are not an operator resume and must not clear
            # a halt the operator never lifted.
            settings = dict(record.settings_json or {})
            if ENTRIES_HALT_SETTINGS_KEY in settings:
                settings.pop(ENTRIES_HALT_SETTINGS_KEY, None)
                record.settings_json = settings
        _apply_live_deployment_status_row(record, next_status)
        session.add(record)
        session.commit()
        session.refresh(record)
    return record.to_live_deployment()





def pause_active_live_deployment(deployment_id: str) -> LiveDeploymentSnapshot | None:
    """Pause a deployment only if it is ACTIVE, and return the row as this left it.

    ``None`` means nothing was written. For a caller that borrows the pause and may
    have to undo it (the delete endpoint): handing the snapshot back as ``expected``
    restores ACTIVE only while nobody has decided about the deployment since. Check,
    write and snapshot share one write lock, so no other writer's change can slip in
    unnoticed. An entry halt stays in place.
    """
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveDeploymentModel, deployment_id)
        if record is None or str(record.status or "").strip().upper() != "ACTIVE":
            return None
        _apply_live_deployment_status_row(record, "PAUSED")
        session.add(record)
        session.flush()
        snapshot = _live_deployment_snapshot(session, record)
        session.commit()
    return snapshot





#: How long one submission lease is valid. Short enough that a crashed
#: dispatcher does not wedge a deployment for long, long enough that a normal
#: broker call finishes well inside it. A slow call renews its lease (see
#: :func:`renew_live_deployment_submission`), so this is not a hard cap on
#: submission duration.
LIVE_SUBMISSION_CLAIM_TTL_SECONDS = 30.0




#: How long an operator's PAUSE/DELETE may wait for in-flight submissions to
#: drain. Derived from the claim TTL rather than written independently: a drain
#: budget shorter than one lease would report a merely slow submission as "still
#: in flight". Two TTLs cover a full remaining lease plus one more lease window.
LIVE_SUBMISSION_DRAIN_BUDGET_SECONDS = LIVE_SUBMISSION_CLAIM_TTL_SECONDS * 2.0





def claim_live_deployment_submission(
    deployment_id: str,
    token: str,
    *,
    ttl_seconds: float = LIVE_SUBMISSION_CLAIM_TTL_SECONDS,
    allow_paused: bool = False,
    refuse_entries_halt: bool = False,
) -> bool:
    """Take the single submission lease for one deployment, or refuse.

    Three independent facts have to hold, and the first two are decided by the database
    rather than by a status snapshot taken earlier in the dispatch:

    * the deployment is in a dispatchable status (the ``INSERT ... SELECT`` reads
      the live row, so a PAUSE that committed first wins the race) - ``ACTIVE``
      always, and ``PAUSED`` only when ``allow_paused`` is set;
    * no other process holds a lease for it (``UNIQUE(deployment_id)``).

    ``allow_paused`` is for exits only (the #126 decision): a PAUSED deployment closes
    what it holds but opens nothing. The caller is the daemon's claim site, which knows
    the signal kind; leaving it at the default keeps a plain status gate for entries.

    ``refuse_entries_halt`` adds a third fact for *entry* submissions only:
    the broker-reconciliation entries halt is checked inside the same
    statement, so a halt committed while the dispatcher was sizing the order
    still wins the race. Exits pass ``False`` - the halt is entry-only and
    must never freeze them.

    An expired lease is deleted first, in its own committed transaction, so a
    claimer that died mid-submission cannot wedge the deployment forever. The
    cleanup is committed separately on purpose: it must survive a refused
    claim, otherwise a permanently-busy deployment would also stop reaping its
    own dead leases.
    """
    normalized_id = str(deployment_id or "").strip()
    normalized_token = str(token or "").strip()
    if not normalized_id or not normalized_token:
        return False
    init_db()
    now = _utcnow_naive()
    expires_at = now + timedelta(seconds=max(float(ttl_seconds), 0.01))
    halt_predicate = ""
    if refuse_entries_halt:
        # json_extract mirrors live_deployment_entries_halted's truthiness for
        # every JSON type: missing/null/false/0/"" read as not halted, anything
        # else (the reconciler always stores a non-empty marker dict) blocks.
        halt_predicate = (
            "AND COALESCE(json_extract(settings, "
            f"'$.{ENTRIES_HALT_SETTINGS_KEY}'), 0) IN (0, '')"
        )
    # Built from the shared status tuple, never from caller text, so the set cannot be
    # widened by anything but this flag - and so the daemon's dispatch statuses and this
    # filter cannot drift apart.
    allowed = LIVE_DISPATCH_EXIT_STATUSES if allow_paused else LIVE_DISPATCH_ENTRY_STATUSES
    status_list = ", ".join(f"'{status}'" for status in allowed)
    status_filter = f"UPPER(status) IN ({status_list})"
    with get_session() as session:
        session.exec(
            delete(LiveDeploymentSubmissionClaimModel).where(
                (col(LiveDeploymentSubmissionClaimModel.deployment_id) == normalized_id)
                & (LiveDeploymentSubmissionClaimModel.expires_at <= now)
            )
        )
        session.commit()
    with get_session() as session:
        try:
            result = session.execute(
                text(
                    "INSERT INTO live_deployment_submission_claims "
                    "(token, deployment_id, claimed_at, expires_at) "
                    "SELECT :token, id, :claimed_at, :expires_at FROM live_deployments "
                    f"WHERE id = :deployment_id AND {status_filter} "
                    f"{halt_predicate}"
                ),
                {
                    "token": normalized_token,
                    "claimed_at": now,
                    "expires_at": expires_at,
                    "deployment_id": normalized_id,
                },
            )
            session.commit()
            return int(cast(CursorResult[Any], result).rowcount or 0) == 1
        except IntegrityError:
            # The UNIQUE(deployment_id) lease is held: another dispatcher is
            # already submitting for this deployment. Refusing is the point.
            session.rollback()
            logger.warning(
                "Live deployment submission already claimed by another "
                "dispatcher; refusing the second claim",
                extra={"data": {"deployment_id": normalized_id, "token": normalized_token}},
            )
            return False
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise





def renew_live_deployment_submission(
    token: str,
    *,
    ttl_seconds: float = LIVE_SUBMISSION_CLAIM_TTL_SECONDS,
) -> bool:
    """Extend a held lease so a slow broker call does not lose it.

    The claim has a TTL, and a submission that outlives it used to become
    reclaimable while it was still at the broker: a second dispatcher would then
    take the lease and submit a duplicate order. Renewal is only valid for the
    token that still owns the row, so a lease that was already reaped or taken
    over cannot be revived.
    """
    normalized_token = str(token or "").strip()
    if not normalized_token:
        return False
    init_db()
    now = _utcnow_naive()
    expires_at = now + timedelta(seconds=max(float(ttl_seconds), 0.01))
    with get_session() as session:
        result = session.execute(
            text(
                "UPDATE live_deployment_submission_claims "
                "SET expires_at = :expires_at WHERE token = :token"
            ),
            {"expires_at": expires_at, "token": normalized_token},
        )
        session.commit()
        return int(cast(CursorResult[Any], result).rowcount or 0) == 1





def release_live_deployment_submission(token: str) -> bool:
    """Release a lease whose submission outcome is known.

    Never called when the outcome is unknown: a broker may have accepted an
    order whose response was lost, and releasing the lease would let the next
    signal submit a duplicate before anyone reconciled.
    """
    normalized_token = str(token or "").strip()
    if not normalized_token:
        return False
    init_db()
    with get_session() as session:
        result = session.exec(
            delete(LiveDeploymentSubmissionClaimModel).where(
                col(LiveDeploymentSubmissionClaimModel.token) == normalized_token
            )
        )
        session.commit()
        return int(cast(CursorResult[Any], result).rowcount or 0) > 0





@dataclass(frozen=True)
class LiveDeploymentSubmissionClaim:
    """One observed submission lease, and whether it is still within its TTL."""

    token: str
    expires_at: datetime
    expired: bool





def list_live_deployment_submission_claims(
    deployment_id: str,
) -> list[LiveDeploymentSubmissionClaim]:
    """Read-only inventory of the submission leases held for ``deployment_id``.

    This never deletes anything. An expired-but-never-released claim is
    *evidence that an outcome was never observed*, and must not read as "nothing
    was in flight".
    """
    normalized_id = str(deployment_id or "").strip()
    if not normalized_id:
        return []
    init_db()
    now = _utcnow_naive()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveDeploymentSubmissionClaimModel.token,
                LiveDeploymentSubmissionClaimModel.expires_at,
            ).where(LiveDeploymentSubmissionClaimModel.deployment_id == normalized_id)
        ).all()
    return [
        LiveDeploymentSubmissionClaim(
            token=str(row[0]),
            expires_at=row[1],
            expired=row[1] <= now,
        )
        for row in rows
    ]





class LiveDeploymentInUseError(RuntimeError):
    """Raised when a deployment cannot be deleted because records still reference it.

    A typed error instead of the driver's ``IntegrityError`` escaping through the ORM: the caller
    has to make a decision - refuse, archive, or delete the history deliberately first - and a
    ``sqlite3.IntegrityError`` cannot carry that. Nothing is deleted when this is raised, and the
    check happens before the delete rather than relying on the foreign key, so the behaviour is the
    same on a database whose ``live_signals.deployment_id`` key was never migrated in.
    """

    def __init__(
        self,
        deployment_id: str,
        *,
        signal_count: int | None = None,
        execution_count: int | None = None,
    ) -> None:
        detail = ""
        if signal_count is not None and execution_count is not None:
            detail = f" ({signal_count} signal(s), {execution_count} execution(s))"
        super().__init__(
            f"Deployment {deployment_id} still has records referencing it{detail}; nothing was "
            f"deleted. Resolve or remove those records explicitly if the history is expendable."
        )
        self.deployment_id = deployment_id
        self.signal_count = signal_count
        self.execution_count = execution_count





class UnresolvedOldAccountOrdersError(ValueError):
    """A move is refused because orders may still exist at the old account.

    The operator acknowledges exactly what this message lists, so a caller must
    pass it on in full (the viewer cuts other errors short).
    """


def _open_pending_entries(
    session: Session, record: LiveDeploymentModel
) -> list[dict[str, Any]]:
    from live_runner.broker_reconciliation import open_pending_entries
    from live_runner.ledger.store import live_account_order_expectation_rows

    return open_pending_entries(
        live_account_order_expectation_rows(session, record.account_id),
        record.id,
        now=datetime.now(timezone.utc),
    )


def _record_pending_entries_ended(
    session: Session, entries: list[dict[str, Any]]
) -> None:
    """Stop expecting ``entries`` to rest, on the operator's word (#835)."""
    from live_runner.pending_entries import PENDING_ENTRY_ENDED_AT_KEY

    ended_at = datetime.now(timezone.utc).isoformat()
    for entry in entries:
        signal = session.get(LiveSignalModel, entry["signal_id"])
        if signal is not None:
            signal.metadata_json = {
                **(signal.metadata_json or {}),
                PENDING_ENTRY_ENDED_AT_KEY: ended_at,
            }
            session.add(signal)


def update_live_deployment_account(
    deployment_id: str,
    account_id: str,
    *,
    acknowledge_unreconciled: bool = False,
    ended_pending_orders: list[str] | None = None,
) -> LiveDeploymentConfig | None:
    """Re-point a deployment at a different broker account.

    This is a safety-critical operation, so it is deliberately narrow:

    * the target account must exist;
    * an ACTIVE deployment is never re-pointed, because the running listener and
      its adapter still hold the old account until the next sync - the caller has
      to pause it first;
    * a live submission lease blocks the write, since the order would land on the
      *old* account after the re-point;
    * a lease that expired without being released blocks it too: the broker
      outcome was never observed, so whether that order reached the old account is
      unknown. The operator can verify the old account and retry with
      ``acknowledge_unreconciled=True``; the acknowledgement is audited by the
      caller;
    * a pending entry that may still rest at the old broker blocks it as well
      (#835): its signal moves along, so reconciliation would look for the order
      at the new broker and halt entries there. The same acknowledgement moves
      the deployment and records the entry as ended. It covers both cases, so
      one refusal names both.

    ``ended_pending_orders`` receives the broker order ids this move recorded as
    ended, for the caller's audit.

    Returns None when the deployment does not exist.

    The target account is re-verified against the broker by the viewer endpoint
    immediately before this call, the same check arming performs. The stronger
    daemon-side ``demo_verified_at`` fingerprint is not part of this slice.
    """
    normalized_deployment = str(deployment_id or "").strip()
    normalized_account = str(account_id or "").strip()
    if not normalized_deployment or not normalized_account:
        raise ValueError("deployment_id and account_id are required")
    init_db()
    with get_session() as session:
        # Take the write lock before the in-flight check, not after it. A deferred
        # transaction only reads here, so a dispatcher could insert a claim between
        # the count and the commit: the re-point would then succeed with a
        # submission already on its way to the *old* account, which is the exact
        # thing the check exists to prevent. BEGIN IMMEDIATE serialises the check
        # against claim insertion, the same way save_live_execution does.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveDeploymentModel, normalized_deployment)
            if record is None:
                session.rollback()
                return None

            account = session.get(LiveAccountModel, normalized_account)
            if account is None:
                raise ValueError(
                    f"Refusing to re-point at unknown account '{account_id}'"
                )

            # G05: a re-point is a deployment write like any other, so it runs
            # the same rule set create does — the StockKit route check, the
            # settings validators, the intrinsic field checks and the per-broker
            # trailing mode (#150/#167: the new account's broker may not be able
            # to execute the mode, whether it comes from the deployment's own
            # override or the bot config its processor runs with). Before G05
            # only the trailing check ran here, so a deployment that create
            # would refuse could still be moved onto another account.
            re_pointed = record.to_live_deployment()
            route_env = _stockkit_route_env()
            # ``re_pointed.account_id`` is still the source account until the
            # write below lands, so the account-scoped env limits are resolved
            # against the target explicitly.
            _validate_deployment_settings_rules(
                re_pointed, account_id=normalized_account, env_values=route_env
            )
            _validate_deployment_write_rules(re_pointed, account, route_env)

            current_status = str(record.status or "").strip().upper()
            if current_status == "ACTIVE":
                raise ValueError(
                    "Refusing to re-point an ACTIVE deployment; pause it first so "
                    "the running listener cannot keep trading the old account"
                )

            # A live lease means a submission may be on its way to the old
            # account. A lease whose TTL elapsed without a release is worse, not
            # better: the outcome was never observed, so whether the order
            # reached the broker is unknown. Neither may be dropped silently by
            # a re-point.
            now = _utcnow_naive()
            leases = session.exec(
                select(LiveDeploymentSubmissionClaimModel.expires_at).where(
                    LiveDeploymentSubmissionClaimModel.deployment_id
                    == normalized_deployment
                )
            ).all()
            in_flight = sum(1 for expires_at in leases if expires_at > now)
            expired = len(leases) - in_flight
            if in_flight > 0:
                raise ValueError(
                    "Refusing to re-point a deployment with in-flight submissions; "
                    "drain them first"
                )
            open_entries = (
                _open_pending_entries(session, record)
                if normalized_account != record.account_id
                else []
            )
            open_orders = [entry["broker_order_id"] for entry in open_entries]
            unresolved = []
            if expired > 0:
                unresolved.append(
                    f"{expired} submission lease(s) expired without being released, "
                    "so whether those orders reached the old account is unknown"
                )
            if open_orders:
                unresolved.append(
                    f"{len(open_orders)} pending entry order(s) may still rest at "
                    f"the old account ({', '.join(open_orders)})"
                )
            if unresolved and not acknowledge_unreconciled:
                raise UnresolvedOldAccountOrdersError(
                    "Refusing to re-point: orders may still exist at the old "
                    "account. Cancel what still rests and close what filled there, "
                    "then retry with acknowledge_unreconciled_submissions=true. "
                    f"Unresolved: {'; '.join(unresolved)}"
                )
            if expired > 0:
                # The operator confirmed the old account was checked, so the
                # stale lease has served its purpose as evidence. Keeping it
                # would make every later control read the outcome as unknown.
                session.exec(
                    delete(LiveDeploymentSubmissionClaimModel).where(
                        (
                            col(LiveDeploymentSubmissionClaimModel.deployment_id)
                            == normalized_deployment
                        )
                        & (LiveDeploymentSubmissionClaimModel.expires_at <= now)
                    )
                )

            _record_pending_entries_ended(session, open_entries)

            record.account_id = normalized_account
            record.updated_at = _utcnow_naive()
            session.add(record)
            session.commit()
            session.refresh(record)
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise
    if ended_pending_orders is not None:
        ended_pending_orders.extend(open_orders)
    return record.to_live_deployment()





def delete_live_deployment(deployment_id: str) -> bool:
    """Delete a deployment, refusing while signals or executions still reference it.

    It used to attempt the delete unconditionally, so any deployment with history raised a raw
    ``sqlite3.IntegrityError`` out of the ORM - the viewer turned that into a 500 after having
    already set the deployment PAUSED, leaving it stuck there. Deleting the signals as a cascade
    would have "worked", but it silently destroys the execution record of real trades, which is the
    one thing this database exists to keep.

    So the refusal is explicit and typed, the counts come with it, and the caller decides. Returns
    True when the row was deleted and False when it was already absent.
    """
    normalized_id = str(deployment_id or "").strip()
    if not normalized_id:
        return False
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = session.get(LiveDeploymentModel, normalized_id)
            if record is None:
                session.rollback()
                return False
            signal_count = int(
                session.exec(
                    select(func.count(col(LiveSignalModel.id))).where(
                        LiveSignalModel.deployment_id == normalized_id
                    )
                ).one()
                or 0
            )
            execution_count = int(
                session.exec(
                    select(func.count(col(LiveExecutionModel.id)))
                    .join(
                        LiveSignalModel,
                        col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id),
                    )
                    .where(LiveSignalModel.deployment_id == normalized_id)
                ).one()
                or 0
            )
            if signal_count or execution_count:
                session.rollback()
                raise LiveDeploymentInUseError(
                    normalized_id,
                    signal_count=signal_count,
                    execution_count=execution_count,
                )
            session.delete(record)
            session.commit()
        except LiveDeploymentInUseError:
            raise
        except IntegrityError as exc:
            # A signal inserted between the count and the delete. The foreign key caught it, and the
            # caller gets the same typed refusal rather than a driver exception.
            session.rollback()
            raise LiveDeploymentInUseError(normalized_id) from exc
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise
    return True





def list_live_deployments_for_account(account_id: str) -> list[LiveDeploymentConfig]:
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveDeploymentModel)
            .where(LiveDeploymentModel.account_id == account_id)
            .order_by(
                col(LiveDeploymentModel.created_at).desc(),
                col(LiveDeploymentModel.id).desc(),
            )
        ).all()
    return [row.to_live_deployment() for row in rows]


