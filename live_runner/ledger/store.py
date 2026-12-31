"""Live signal/execution ledger storage.

Split out of ``shared/database.py`` by owner (S01): everything that records
or reads what the live deployments actually did - signals, executions,
broker-side closes, reconciliation flags and positions.
Engine/session/migrations stay in ``shared.db.core``; table models stay in
``shared.db.live_models``.
"""
from __future__ import annotations

import hashlib
import marshal
import math
import sys
import threading
from collections import OrderedDict
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from datetime import (
    datetime,
    timezone,
)
from typing import (
    Any,
    cast,
)
from uuid import (
    NAMESPACE_URL,
    UUID,
    uuid5,
)

from sqlalchemy import (
    ColumnElement,
    Integer,
    String,
    and_,
    case,
    func,
    literal,
    literal_column,
    or_,
    tuple_,
    type_coerce,
)
from sqlalchemy import (
    Select as SaSelect,
)
from sqlalchemy import (
    inspect as sa_inspect,
)
from sqlalchemy import (
    select as sa_select,
)
from sqlalchemy.exc import (
    IntegrityError,
)
from sqlmodel import (
    Session,
    col,
    select,
    update,
)
from sqlmodel.sql.expression import (
    Select,
)

from live_runner.control_state import (
    _pause_live_deployment_for_conflict,
    record_live_control_audit,
)
from live_runner.fill_deviation import report_fill_deviation
from live_runner.pending_entries import pending_entry_spec
from shared.alpaca_symbols import (
    crypto_pair_key,
)
from shared.db.core import (
    _SQLITE_BEGIN_IMMEDIATE,  # noqa: PLC2701
    _lift_optional_datetime,  # noqa: PLC2701
    _lift_optional_float,  # noqa: PLC2701
    _naive_utc,  # noqa: PLC2701
    _normalize_optional_id,  # noqa: PLC2701
    get_session,
    init_db,
)
from shared.db.live_models import (
    BROKER_ORDER_CONFLICTS_KEY,
    LiveBalanceModel,
    LiveControlAuditModel,
    LiveDeploymentModel,
    LiveExecutionModel,
    LiveSignalModel,
    LiveSignalRejectionModel,
    _live_signal_quote_snapshot_fields,  # noqa: PLC2701
)
from shared.fill_keys import (
    canonical_utc_timestamp,
)
from shared.logging import get_logger
from shared.models import (
    PRICE_DERIVED,
    PRICE_DERIVED_UNAVAILABLE,
    LiveExecution,
    LiveSignal,
    execution_price_is_usable,
    usable_pip_value,
)
from shared.money import is_bool_value, known_commission

logger = get_logger("database")


def _find_existing_live_signal(
    session: Session, deployment_id: str, discord_msg_id: str
) -> LiveSignalModel | None:
    """Find a persisted signal for one (deployment, discord_message_id) pair."""
    return session.exec(
        select(LiveSignalModel)
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(LiveSignalModel.discord_message_id == discord_msg_id)
        .limit(1)
    ).first()


def _find_existing_live_signal_by_idempotency_key(
    session: Session, deployment_id: str, idempotency_key: str
) -> LiveSignalModel | None:
    """Find a persisted signal for one (deployment, idempotency_key) pair."""
    return session.exec(
        select(LiveSignalModel)
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(LiveSignalModel.idempotency_key == idempotency_key)
        .limit(1)
    ).first()


def _conflicting_broker_order_ids(metadata: Mapping[str, Any]) -> list[str]:
    """Return the recorded conflicting ids, tolerating any malformed stored shape."""
    raw = metadata.get(BROKER_ORDER_CONFLICTS_KEY)
    if raw is None:
        return []
    if not isinstance(raw, list):
        logger.warning(
            "Ignoring malformed %s on live signal metadata (type=%s)",
            BROKER_ORDER_CONFLICTS_KEY,
            type(raw).__name__,
        )
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _log_duplicate_live_signal_skipped(record: LiveSignalModel) -> None:
    """Log the one duplicate shape that needs no ledger change (shared by both skip paths)."""
    logger.info(
        "Skipping duplicate live signal (discord_message_id=%s)", record.discord_message_id
    )


def _reconcile_existing_live_signal(
    session: Session, existing: LiveSignalModel, record: LiveSignalModel
) -> None:
    """Reconcile a duplicate delivery onto the stored signal and commit.

    Backfills ``broker_order_id`` when the stored row lacks one, and records a different
    broker order id carried by the duplicate in the conflict list
    (``conflicting_broker_order_ids``) instead of replacing the tracked id.
    """
    new_broker_id = (record.broker_order_id or "").strip()
    existing_broker_id = (existing.broker_order_id or "").strip()
    if not new_broker_id or new_broker_id == existing_broker_id:
        _log_duplicate_live_signal_skipped(record)
        return
    # Either a backfill (the stored row has no id) or a conflict (it has a different one). Both
    # are read-modify-writes on state this session may have loaded before a concurrent duplicate
    # committed, so take the write lock and re-read before deciding. Without it two redeliveries
    # with different ids on an empty tracked id would both backfill from a stale empty copy and
    # the loser's id would land nowhere: a live broker order the ledger never tracks.
    session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
    session.refresh(existing)
    existing_broker_id = (existing.broker_order_id or "").strip()
    if not existing_broker_id:
        existing.broker_order_id = new_broker_id
        # Also update metadata_json for consistency
        metadata = dict(existing.metadata_json or {})
        metadata["broker_order_id"] = new_broker_id
        existing.metadata_json = metadata
        session.add(existing)
        session.commit()
        logger.info(
            "Updated existing live signal with broker_order_id (discord_message_id=%s)",
            record.discord_message_id,
        )
        return
    if new_broker_id == existing_broker_id:
        # A concurrent duplicate already stored this very id; ends the lock taken above.
        session.commit()
        _log_duplicate_live_signal_skipped(record)
        return
    # A second, different broker order id for one logical signal: either a second broker
    # order was placed or the ids were mapped wrongly. Either way a broker order may exist
    # that the ledger does not track. The stored id is kept (never overwritten), but the
    # conflicting id is persisted on the signal so operators and reconciliation can find
    # and resolve it instead of it living only in a log line (issue #126).
    metadata = dict(existing.metadata_json or {})
    conflicts = _conflicting_broker_order_ids(metadata)
    if new_broker_id not in conflicts:
        conflicts.append(new_broker_id)
        metadata[BROKER_ORDER_CONFLICTS_KEY] = conflicts
        existing.metadata_json = metadata
        session.add(existing)
    # Fail closed (#126): the halt and the conflict record share one transaction. A warning
    # alone leaves the deployment trading while a broker order it does not track may hold
    # a position, so the affected deployment is paused here and cannot place further
    # entries. Committing the pause separately would leave a crash between the two commits
    # with a persisted conflict on a still-ACTIVE deployment.
    halt_now = _pause_live_deployment_for_conflict(session, existing.deployment_id)
    # Ends the write transaction opened above; a no-op commit when nothing changed.
    session.commit()
    logger.error(
        "ALERT: conflicting broker_order_id for duplicate live signal: an untracked "
        "broker order may exist and the deployment was halted. Resolve the conflict "
        "with the broker before reactivating the deployment "
        "(signal_id=%s, deployment_id=%s, tracked=%s, conflicting=%s, halt=%s)",
        existing.id,
        existing.deployment_id,
        existing_broker_id,
        new_broker_id,
        halt_now,
        extra={
            "data": {
                "alert": "live_broker_order_id_conflict",
                "signal_id": str(existing.id),
                "deployment_id": str(existing.deployment_id),
                "tracked_broker_order_id": existing_broker_id,
                "conflicting_broker_order_id": new_broker_id,
                "conflicting_broker_order_ids": list(conflicts),
                # What this call did to the halt: "PAUSED" when it wrote the pause, and
                # "already-halted" when the deployment was already PAUSED/STOPPED, so a
                # redelivery is not reported as a fresh halt.
                "deployment_halt": halt_now,
            }
        },
    )


def save_live_signal(signal: LiveSignal) -> tuple[str, bool]:
    """Persist a signal and return ``(canonical_signal_id, created)``.

    Discord redeliveries can carry a new in-memory UUID. Returning the canonical
    persisted id lets callers fail closed before submitting another broker order.
    """
    init_db()
    with get_session() as session:
        record = LiveSignalModel.from_live_signal(signal)
        # Deduplicate redeliveries within one deployment while allowing an
        # intentional Discord fan-out to independent deployments.
        discord_msg_id = record.discord_message_id
        deployment_id = record.deployment_id
        if discord_msg_id:
            existing = _find_existing_live_signal(session, deployment_id, discord_msg_id)
            if existing is not None:
                _reconcile_existing_live_signal(session, existing, record)
                return str(existing.id), False
        # C1: non-Discord signals (internal/replay) dedup on the producer-
        # stable idempotency key instead of minting a second broker order.
        if record.idempotency_key:
            existing = _find_existing_live_signal_by_idempotency_key(
                session, deployment_id, record.idempotency_key
            )
            legacy_key = _normalize_optional_id(
                (record.metadata_json or {}).get("legacy_idempotency_key")
            )
            if existing is None and legacy_key and legacy_key != record.idempotency_key:
                # #127: rows written before the timestamp canonicalisation carry the key of the
                # verbatim spelling; a replay across the upgrade must still dedupe against them.
                existing = _find_existing_live_signal_by_idempotency_key(
                    session, deployment_id, legacy_key
                )
            if existing is not None:
                # An identical producer event (same key) is treated as a redelivery. A genuine
                # re-entry byte-identical to an earlier signal cannot be told apart, and
                # trading it again on a guess is the worse failure, so it is swallowed - but
                # never silently: an operator can see which key swallowed which signal.
                logger.warning(
                    "Skipping duplicate live signal: idempotency_key=%s already persisted as "
                    "signal %s (deployment_id=%s, symbol=%s, action=%s); a genuine re-entry "
                    "with identical producer fields is indistinguishable from a redelivery",
                    record.idempotency_key,
                    existing.id,
                    deployment_id,
                    record.symbol,
                    record.action,
                )
                _reconcile_existing_live_signal(session, existing, record)
                return str(existing.id), False
        record_id = str(record.id)
        session.add(record)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            # Concurrent duplicate: re-query by whichever identity lost the
            # race (discord id or idempotency key) instead of surfacing the
            # constraint as a second broker order.
            existing = None
            if discord_msg_id:
                existing = _find_existing_live_signal(session, deployment_id, discord_msg_id)
            if existing is None and record.idempotency_key:
                existing = _find_existing_live_signal_by_idempotency_key(
                    session, deployment_id, record.idempotency_key
                )
            if existing is None:
                raise
            logger.info(
                "Skipping concurrent duplicate live signal (discord_message_id=%s)",
                discord_msg_id,
            )
            # The loser may carry a broker id the winner lacks or contradicts; record it the
            # same way as a sequential duplicate instead of dropping it.
            _reconcile_existing_live_signal(session, existing, record)
            return str(existing.id), False
    return record_id, True


def _live_signal_rejection_dedupe_key(
    signal: LiveSignal,
    *,
    stage: str,
    metadata: Mapping[str, Any],
) -> str | None:
    """Stable identity for one refused signal, or ``None`` when there is none.

    Same contract as the signal dedupe: a Discord redelivery or an internal
    replay of the same refused signal must not multiply rows. The category is
    the refusal *kind* (the gate's rule name, else the stage) - two refusals
    of the same signal for different reasons are different data points, while
    the quote snapshot inside each row is what actually differs per attempt.
    """
    identity = _normalize_optional_id(metadata.get("discord_message_id")) or (
        _normalize_optional_id(metadata.get("idempotency_key"))
    )
    if identity is None:
        producer_stamp = None
        for key in ("signal_timestamp", "received_at"):
            producer_stamp = canonical_utc_timestamp(metadata.get(key))
            if producer_stamp is not None:
                break
        if producer_stamp is None:
            # No stable identity: every refusal is recorded (NULL dedupe keys
            # never collide), which is the honest answer for a signal nothing
            # can tell apart from its redelivery.
            return None
        identity = producer_stamp
    category = _normalize_optional_id(metadata.get("entry_gate_rejection_rule")) or stage
    material = "|".join(
        [
            str(signal.deployment_id),
            identity,
            str(signal.symbol or "").upper(),
            str(signal.action or "").lower(),
            str(stage or ""),
            str(category or ""),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def save_live_signal_rejection(
    signal: LiveSignal,
    *,
    stage: str,
    reason: str,
    extra_metadata: Mapping[str, Any] | None = None,
) -> bool:
    """Persist a live signal refused before its order reached the broker (#134).

    Rejections are part of the cost picture: the entry-deviation gate's refusal
    still carries the quote the signal was judged against (passed via
    ``extra_metadata`` - the gate attaches its record to the exception it
    raises), and earlier refusals still carry provenance and timing. The row
    lands in ``live_signal_rejections``, never ``live_signals``: a signal row
    asserts an order may exist, which dedupe, reconciliation and recovery all
    rely on, and a refusal has no order.

    Returns True when the row was written, False when the same refusal was
    already recorded. Never raises for a duplicate; any other failure
    propagates to the caller, which must treat persistence as best-effort and
    never let it reach the order path.
    """
    init_db()
    metadata = dict(signal.metadata or {})
    if extra_metadata:
        # The refusal-stage record wins over payload values under the same
        # keys, the same rule the accepted path applies to the gate's figures.
        metadata.update(dict(extra_metadata))
    timestamp = (
        signal.timestamp.replace(tzinfo=timezone.utc)
        if signal.timestamp.tzinfo is None
        else signal.timestamp.astimezone(timezone.utc)
    )
    record = LiveSignalRejectionModel(
        deployment_id=str(signal.deployment_id),
        signal_id=str(signal.id),
        symbol=str(signal.symbol or ""),
        action=str(signal.action or ""),
        theoretical_price=(
            _lift_optional_float(signal.theoretical_price) or 0.0
        ),
        timestamp=timestamp,
        stage=str(stage or ""),
        reason=str(reason or ""),
        gate_rejection_rule=_normalize_optional_id(
            metadata.get("entry_gate_rejection_rule")
        ),
        source=str(metadata.get("source", "internal")),
        discord_message_id=_normalize_optional_id(metadata.get("discord_message_id")),
        idempotency_key=_normalize_optional_id(metadata.get("idempotency_key")),
        dedupe_key=_live_signal_rejection_dedupe_key(
            signal, stage=str(stage or ""), metadata=metadata
        ),
        metadata_json=metadata,
        **_live_signal_quote_snapshot_fields(metadata),
    )
    with get_session() as session:
        session.add(record)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            # The only unique constraint on this table is dedupe_key: a
            # conflict is a redelivery of an already-recorded refusal. Any
            # other integrity failure (e.g. a dangling deployment_id) is a
            # real error and must not masquerade as a skip.
            if record.dedupe_key is None:
                raise
            raced = session.exec(
                select(LiveSignalRejectionModel)
                .where(LiveSignalRejectionModel.dedupe_key == record.dedupe_key)
                .limit(1)
            ).first()
            if raced is None:
                raise
            logger.info(
                "Skipping duplicate live signal rejection (dedupe_key=%s)",
                record.dedupe_key,
            )
            return False
    return True


def list_live_signal_rejections(
    *,
    account_id: str | None = None,
    deployment_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Refused live signals, newest first, at most 1000 rows.

    Read-only. ``account_id`` is the deployment's current account, as for the signal
    log; the rejection row itself names only the deployment. ``reason`` is the raw
    exception text and can quote the broker: a caller serving clients must sanitize it.
    """
    bounded_limit = _bounded_query_limit(limit, default=100, maximum=1000)
    # Columns, not models: the metadata JSON of every row would be parsed for nothing.
    statement: SaSelect[Any] = sa_select(
        col(LiveSignalRejectionModel.id),
        col(LiveSignalRejectionModel.signal_id),
        col(LiveSignalRejectionModel.deployment_id),
        col(LiveDeploymentModel.account_id),
        col(LiveSignalRejectionModel.symbol),
        col(LiveSignalRejectionModel.action),
        col(LiveSignalRejectionModel.stage),
        col(LiveSignalRejectionModel.gate_rejection_rule).label("rule"),
        col(LiveSignalRejectionModel.reason),
        col(LiveSignalRejectionModel.timestamp),
    ).join(
        LiveDeploymentModel,
        col(LiveDeploymentModel.id) == col(LiveSignalRejectionModel.deployment_id),
        isouter=True,
    )
    if account_id:
        statement = statement.where(col(LiveDeploymentModel.account_id) == account_id)
    if deployment_id:
        statement = statement.where(
            col(LiveSignalRejectionModel.deployment_id) == deployment_id
        )
    init_db()
    with get_session() as session:
        rows = session.execute(
            statement.order_by(
                col(LiveSignalRejectionModel.timestamp).desc(),
                col(LiveSignalRejectionModel.id).desc(),
            ).limit(bounded_limit)
        ).all()
    return [dict(row._mapping) for row in rows]


def _auto_execution_dedupe_key(execution: LiveExecution) -> str:
    """Deterministic dedupe key for a fill whose caller supplied none (C1, #127).

    In order of preference:

    1. **The broker's own fill id** (``broker_fill_id``), scoped by signal and order. It is
       unique per fill by construction, so two genuine partial fills with equal price, quantity
       and timestamp stay two fills, and a redelivery stays one whatever timestamp precision or
       zone it arrives with.
    2. **Fill content**: signal, price, quantity, canonical UTC timestamp and order. A redelivery
       carries identical content, so the key is stable. The timestamp goes through
       :func:`shared.fill_keys.canonical_utc_timestamp` - naive/aware/offset spellings of one
       instant collapse, but precision is never rounded, so fills a microsecond apart differ.

    The content form cannot tell two genuinely distinct fills that agree on every field from one
    fill delivered twice; only a broker id can. Adapters therefore pass a native key themselves
    (``ctrader:deal:...``, ``alpaca:exec:...``) and this is the net underneath them.
    """
    fill_id = execution.broker_fill_id
    if fill_id is not None and int(fill_id) > 0:
        return f"auto:{execution.signal_id}:fill:{execution.broker_order_id}:{int(fill_id)}"
    stamp = canonical_utc_timestamp(execution.timestamp)
    if stamp is None:
        stamp = str(execution.timestamp)
    return (
        f"auto:{execution.signal_id}:{float(execution.actual_price or 0.0):.8f}:"
        f"{float(execution.filled_qty or 0.0):.8f}:{stamp}:{execution.broker_order_id}"
    )


def _log_dedupe_key_owned_by_other_signal(
    existing: LiveExecutionModel, incoming_signal_id: str, dedupe_key: str | None
) -> None:
    """Shout when a dedupe key already belongs to a different signal (#127, C2).

    The key is unique across the whole table, so a repeat under another signal is not a
    redelivery of that fill: it is a fill that is about to be dropped (or, worse, merged into
    someone else's row). Nothing is stored either way; this makes the loss visible.
    """
    logger.error(
        "Dedupe key collision across signals: dedupe_key=%s is already stored for signal %s, "
        "refusing to treat the fill for signal %s as a redelivery of it; the fill is NOT stored",
        dedupe_key,
        existing.signal_id,
        incoming_signal_id,
    )


def _report_booked_fill_deviation(
    *, signal_id: str, actual_price: float | None, price_verdict: str | None
) -> None:
    """Compare a stored fill with its expected price and page on a large gap (#304).

    The fill is committed by now. Nothing here may raise, or the caller would
    take a stored fill for a failed write. It reads through its own session, so a
    failed read cannot leave the caller's session in a broken transaction.
    """
    try:
        with get_session() as session:
            signal = session.get(LiveSignalModel, signal_id)
        if signal is None:
            return
        # A resting entry's level is rounded onto the broker's tick before it is
        # submitted; the signal's own price is not.
        pending = pending_entry_spec(signal.metadata_json)
        expected_price = signal.theoretical_price if pending is None else pending.level
        report_fill_deviation(
            deployment_id=str(signal.deployment_id),
            symbol=str(signal.symbol or ""),
            action=str(signal.action or ""),
            signal_id=signal_id,
            expected_price=expected_price,
            actual_price=actual_price,
            price_verdict=price_verdict,
        )
    except Exception as exc:  # except-kind: loop-survival - fill is stored, only the alert is lost
        logger.error(
            "Fill deviation check failed for signal %s: %s", signal_id, exc, exc_info=True
        )


def _insert_live_execution_locked(session: Session, record: LiveExecutionModel) -> bool:
    """Insert-or-skip one execution under a write lock (C1: single path).

    Both plain and cumulative callers funnel through here so the
    select-check-insert sequence cannot interleave.
    """
    existing = session.exec(
        select(LiveExecutionModel)
        .where(LiveExecutionModel.dedupe_key == record.dedupe_key)
        .limit(1)
    ).first()
    if existing is not None:
        if str(existing.signal_id) != str(record.signal_id):
            _log_dedupe_key_owned_by_other_signal(
                existing, str(record.signal_id), record.dedupe_key
            )
            return False
        logger.info(
            "Skipping duplicate live execution (dedupe_key=%s)", record.dedupe_key
        )
        return False
    # Read before the commit expires the row's attributes.
    signal_id = str(record.signal_id)
    actual_price = record.actual_price
    price_verdict = record.actual_price_observed
    session.add(record)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        # CodeRabbit round: the conflict is only a duplicate when the
        # dedupe_key row actually exists — anything else (FK, NOT NULL,
        # CHECK) must propagate instead of masquerading as a skip.
        raced = session.exec(
            select(LiveExecutionModel)
            .where(LiveExecutionModel.dedupe_key == record.dedupe_key)
            .limit(1)
        ).first()
        if raced is None:
            raise
        if str(raced.signal_id) != str(record.signal_id):
            _log_dedupe_key_owned_by_other_signal(raced, str(record.signal_id), record.dedupe_key)
            return False
        logger.info(
            "Skipping duplicate live execution on unique constraint (dedupe_key=%s)",
            record.dedupe_key,
        )
        return False
    _report_booked_fill_deviation(
        signal_id=signal_id, actual_price=actual_price, price_verdict=price_verdict
    )
    return True


def save_live_execution(execution: LiveExecution) -> bool:
    """Persist a fill. Returns False when a duplicate (same dedupe_key) was skipped."""
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = LiveExecutionModel.from_live_execution(execution)
            if not record.dedupe_key:
                # C1: a missing key must not bypass the partial unique index
                # via NULL — derive it deterministically from the fill.
                record.dedupe_key = _auto_execution_dedupe_key(execution)
            return _insert_live_execution_locked(session, record)
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise


def save_live_execution_up_to_cumulative(
    execution: LiveExecution,
    broker_cumulative_filled_qty: float,
    *,
    cumulative_avg_price: float | None = None,
) -> float:
    """Atomically persist only the quantity still missing up to a broker cumulative fill.

    ``cumulative_avg_price`` is for a caller that knows the broker's average over the WHOLE
    cumulative quantity but not the price of the missing part - Alpaca's ``filled_avg_price`` on a
    reconciled order (#124). The missing part's price is then derived here, inside the same
    transaction that reads the local quantity, so a stream fill landing between the caller's read
    and this write cannot skew it::

        remainder price = (avg * cumulative - sum(local price * qty)) / missing qty

    The derived price is stored as ``derived``. When it cannot be derived honestly - a local leg
    has no usable price (the formula would silently move that leg's cost onto the remainder), the
    result is not a finite positive price, or it lies outside ``REMAINDER_PRICE_MAX_REL_DEVIATION``
    of the average - the QUANTITY is still persisted, at price 0.0 with ``derived_unavailable``
    (logged): the ledger needs the quantity, and only PnL becomes incomplete. An amendment of an
    existing key is refused (its stored price would need re-deriving too). Without
    ``cumulative_avg_price`` the caller's ``actual_price`` and verdict are stored as-is.
    """
    normalized_signal_id = str(execution.signal_id or "").strip()
    cumulative_qty = float(broker_cumulative_filled_qty or 0.0)
    requested_qty = float(execution.filled_qty or 0.0)
    if not (math.isfinite(cumulative_qty) and math.isfinite(requested_qty)):
        # SQLite stores NaN as NULL, so a non-finite quantity can only fail or corrupt the sum.
        logger.warning(
            "Refusing to persist live execution for signal %s: non-finite quantity "
            "(filled_qty=%r, broker cumulative=%r)",
            normalized_signal_id,
            execution.filled_qty,
            broker_cumulative_filled_qty,
        )
        return 0.0
    if not normalized_signal_id or cumulative_qty <= 0.0 or requested_qty <= 0.0:
        return 0.0
    if cumulative_avg_price is not None:
        cumulative_avg_price = float(cumulative_avg_price)
        if not (math.isfinite(cumulative_avg_price) and cumulative_avg_price > 0.0):
            raise ValueError(
                f"cumulative_avg_price must be finite and positive, got {cumulative_avg_price!r}"
            )

    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            record = LiveExecutionModel.from_live_execution(execution)
            if not record.dedupe_key:
                record.dedupe_key = _auto_execution_dedupe_key(execution)
            existing = session.exec(
                select(LiveExecutionModel)
                .where(LiveExecutionModel.dedupe_key == record.dedupe_key)
                .limit(1)
            ).first()
            local_filled_qty = float(
                session.exec(
                    select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                        LiveExecutionModel.signal_id == normalized_signal_id
                    )
                ).one()
                or 0.0
            )
            if existing is not None and str(existing.signal_id) != normalized_signal_id:
                # The key belongs to ANOTHER signal. The amendment below would grow that signal's
                # row using this signal's cumulative, so it must not run (#127, C2).
                session.rollback()
                _log_dedupe_key_owned_by_other_signal(
                    existing, normalized_signal_id, record.dedupe_key
                )
                return 0.0
            if existing is not None and cumulative_avg_price is not None:
                session.rollback()
                logger.warning(
                    "Refusing to amend live execution %s (dedupe key %s) from a cumulative "
                    "average price: the stored row's own price would need re-deriving",
                    existing.id,
                    existing.dedupe_key,
                )
                return 0.0
            if existing is not None:
                # Same dedupe key. Two very different situations share this branch, and conflating
                # them loses fills:
                #
                #   redelivery   the broker sent the same deal again, unchanged. Dropping it is
                #                right - this is the duplicate the key exists to catch.
                #   amendment    the broker sent the same dealId with a LARGER quantity, because
                #                `ProtoOADeal` carries `filledVolume` and the deal grew. Dropping it
                #                freezes the stored quantity at its first-seen value and the rest of
                #                the fill is never recorded.
                #
                # cTrader exposes no fill-level identifier - a deal entry has dealId, orderId,
                # positionId and symbolId and nothing finer - so an order split into several fills
                # arrives as several deals with distinct dealIds, each stored. That case is already
                # correct. The remaining risk is amendment, and it is handled here: only an increase
                # amends, and a decrease is treated as redelivery rather than shrinking a fill that
                # already happened.
                #
                # The increase is capped by what the broker still says is missing for the whole
                # signal, exactly as the insert path below is. Without the cap a redelivery of a
                # deal whose first insert was itself capped - because the broker's cumulative was
                # lower than the deal claimed - would grow the stored total past the broker's own
                # number, which is the same over-count the dedupe key exists to prevent.
                prior_qty = float(existing.filled_qty or 0.0)
                delta = min(requested_qty - prior_qty, cumulative_qty - local_filled_qty)
                if delta <= 0.0:
                    session.rollback()
                    return 0.0
                existing.filled_qty = prior_qty + delta
                if existing.commission is None or record.commission is None:
                    # A known fee plus an unknown one is unknown (#124): keeping the known part
                    # would read as the whole fee and overstate net PnL.
                    existing.commission = None
                elif record.commission:
                    # Commission was recorded against the first-seen quantity, so only the
                    # incremental slice needs adding. A deal that reports commission per unit is
                    # handled by the caller scaling it, same as the partial-persist path below.
                    existing.commission = float(existing.commission) + float(
                        record.commission
                    ) * (delta / requested_qty)
                if record.actual_price and not existing.actual_price:
                    existing.actual_price = float(record.actual_price)
                    # The verdict describes the stored price, so it travels with it.
                    existing.actual_price_observed = record.actual_price_observed
                if existing.broker_position_id is None and record.broker_position_id is not None:
                    # Only a GROWING amendment reaches this line (delta > 0 above): a fill
                    # first stored before the column existed (or by a build that did not
                    # record it) gains the id its amendment carries; an unchanged
                    # redelivery returns early and backfills nothing (#422).
                    existing.broker_position_id = record.broker_position_id
                session.add(existing)
                session.commit()
                logger.info(
                    "Amended live execution %s: dedupe key %s repeated with a larger quantity, "
                    "filled_qty %s -> %s",
                    existing.id,
                    existing.dedupe_key,
                    prior_qty,
                    existing.filled_qty,
                )
                return delta

            missing_qty = cumulative_qty - local_filled_qty
            persisted_qty = min(requested_qty, missing_qty)
            if persisted_qty <= 0.0:
                session.rollback()
                return 0.0

            if cumulative_avg_price is not None:
                remainder_price = _derive_remainder_price(
                    session,
                    normalized_signal_id,
                    cumulative_avg_price=cumulative_avg_price,
                    cumulative_qty=cumulative_qty,
                    missing_qty=missing_qty,
                )
                # The QUANTITY is recorded either way: exit sizing and duplicate-order protection
                # read filled quantity, and a fill dropped here would be dropped on every pass,
                # because the legs that block the price do not change (review of #143).
                if remainder_price is None:
                    record.actual_price = 0.0
                    record.actual_price_observed = PRICE_DERIVED_UNAVAILABLE
                else:
                    record.actual_price = remainder_price
                    record.actual_price_observed = PRICE_DERIVED

            record.filled_qty = persisted_qty
            if requested_qty != persisted_qty and record.commission:
                record.commission *= persisted_qty / requested_qty
            if not _insert_live_execution_locked(session, record):
                session.rollback()
                return 0.0
            return persisted_qty
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise


def fill_missing_live_execution_pip_values(
    execution_ids: Sequence[str], pip_value: float
) -> int:
    """Set ``pip_value`` on those of ``execution_ids`` that have none (#784).

    Never overwrites a value. Returns how many rows were filled.
    """
    value = usable_pip_value(pip_value)
    if value is None:
        raise ValueError(f"pip_value must be a finite positive number, got {pip_value!r}")
    init_db()
    with get_session() as session:
        result = session.exec(
            update(LiveExecutionModel)
            .where(
                col(LiveExecutionModel.id).in_(list(execution_ids)),
                col(LiveExecutionModel.pip_value).is_(None),
            )
            .values(pip_value=value)
        )
        session.commit()
        return int(result.rowcount)


#: A derived remainder price must lie within this fraction of the order's own ``filled_avg_price``
#: (review of #143). The average is a quantity-weighted mean of every fill of the ONE order, and
#: the orders this platform submits (market and bracket entries) fill within seconds, so a real
#: fill more than 10% away from its own order's average is implausible. The remainder price is
#: also an amplifier: any error in a local leg's price or quantity is divided by the (often small)
#: missing quantity. A result outside the band therefore says a local leg is inconsistent, not that
#: the market moved - and the cost of a false rejection is bounded: the quantity is still recorded
#: (`derived_unavailable`), only PnL is reported incomplete.
REMAINDER_PRICE_MAX_REL_DEVIATION = 0.10


def _derive_remainder_price(
    session: Session,
    signal_id: str,
    *,
    cumulative_avg_price: float,
    cumulative_qty: float,
    missing_qty: float,
    broker_order_id: str | None = None,
) -> float | None:
    """The price of the quantity a signal is still missing, from the broker's cumulative average.

    ``broker_order_id`` scopes the local legs to one broker order's fills: a broker-close
    signal carries one leg's fills next to its siblings', and only the same leg's earlier
    slices belong in this leg's notional. ``None`` (logged) when it cannot be derived
    honestly: a local leg has no usable price (an unusable verdict, or a non-positive or
    non-finite price - `derived` legs are usable), or the result is not finite and positive,
    or it lies outside ``REMAINDER_PRICE_MAX_REL_DEVIATION`` of the average. See
    `save_live_execution_up_to_cumulative`.
    """
    legs_query = select(
        LiveExecutionModel.id,
        LiveExecutionModel.actual_price,
        LiveExecutionModel.filled_qty,
        LiveExecutionModel.actual_price_observed,
    ).where(LiveExecutionModel.signal_id == signal_id)
    if broker_order_id is not None:
        legs_query = legs_query.where(
            LiveExecutionModel.broker_order_id == broker_order_id
        )
    legs = session.exec(legs_query).all()
    local_notional = 0.0
    for leg_id, price, qty, observed in legs:
        if not execution_price_is_usable(price, observed):
            logger.warning(
                "Reconciled remainder for signal %s gets no price: local execution %s has no "
                "usable price (actual_price=%r, actual_price_observed=%r), so the remainder price "
                "cannot be derived from the broker's cumulative average; its quantity is still "
                "recorded",
                signal_id,
                leg_id,
                price,
                observed,
            )
            return None
        local_notional += float(price) * float(qty or 0.0)
    remainder_price = (cumulative_avg_price * cumulative_qty - local_notional) / missing_qty
    if not (math.isfinite(remainder_price) and remainder_price > 0.0):
        problem = "is not a finite positive price"
    elif (
        abs(remainder_price - cumulative_avg_price)
        > REMAINDER_PRICE_MAX_REL_DEVIATION * cumulative_avg_price
    ):
        problem = (
            f"is more than {REMAINDER_PRICE_MAX_REL_DEVIATION:.0%} away from the order's own "
            "average, which says a local leg is inconsistent"
        )
    else:
        return remainder_price
    logger.warning(
        "Reconciled remainder for signal %s gets no price: derived remainder price %r %s "
        "(broker average %r over %r, local notional %r, missing %r); its quantity is still "
        "recorded",
        signal_id,
        remainder_price,
        problem,
        cumulative_avg_price,
        cumulative_qty,
        local_notional,
        missing_qty,
    )
    return None


def _account_execution_rows_query(
    account_id: str,
) -> Select[tuple[LiveExecutionModel, LiveSignalModel]]:
    return (
        select(LiveExecutionModel, LiveSignalModel)
        .join(LiveSignalModel, col(LiveSignalModel.id) == col(LiveExecutionModel.signal_id))
        .join(
            LiveDeploymentModel,
            col(LiveDeploymentModel.id) == col(LiveSignalModel.deployment_id),
        )
        .where(LiveDeploymentModel.account_id == account_id)
    )


def _commission_backfill_row(execution: LiveExecutionModel, signal: LiveSignalModel) -> dict:
    timestamp = execution.timestamp
    if timestamp is not None and timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return {
        "execution_id": str(execution.id),
        "signal_id": str(execution.signal_id),
        "deployment_id": str(signal.deployment_id),
        "symbol": str(signal.symbol or ""),
        "action": str(signal.action or "").strip().lower(),
        "actual_price": float(execution.actual_price or 0.0),
        "filled_qty": float(execution.filled_qty or 0.0),
        **_commission_fields(execution),
        "timestamp": timestamp,
        "broker_order_id": str(execution.broker_order_id or ""),
    }


def list_live_executions_missing_commission(
    account_id: str, *, since: datetime, until: datetime
) -> list[dict[str, Any]]:
    """The account's executions whose commission is still unknown (NULL), in ``[since, until)``.

    Scoped through the signal's deployment to ``account_id``, so it spans every deployment of the
    account - a broker fee is charged per account, not per deployment (#124).
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            _account_execution_rows_query(normalized_account_id)
            .where(col(LiveExecutionModel.commission).is_(None))
            .where(LiveExecutionModel.timestamp >= _naive_utc(since))
            .where(LiveExecutionModel.timestamp < _naive_utc(until))
            .order_by(col(LiveExecutionModel.timestamp).asc(), col(LiveExecutionModel.id).asc())
        ).all()
    return [_commission_backfill_row(execution, signal) for execution, signal in rows]


def list_live_executions_for_broker_orders(
    account_id: str, broker_order_ids: list[str]
) -> list[dict[str, Any]]:
    """Every execution of ``account_id`` recorded against one of ``broker_order_ids``.

    Includes rows whose commission is already known, so a caller can tell a group it may price
    from one that is partly priced already, and an order this account never recorded from one it
    did.
    """
    normalized_account_id = str(account_id or "").strip()
    order_ids = sorted({str(item).strip() for item in broker_order_ids if str(item).strip()})
    if not normalized_account_id or not order_ids:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            _account_execution_rows_query(normalized_account_id)
            .where(col(LiveExecutionModel.broker_order_id).in_(order_ids))
            .order_by(col(LiveExecutionModel.timestamp).asc(), col(LiveExecutionModel.id).asc())
        ).all()
    return [_commission_backfill_row(execution, signal) for execution, signal in rows]


def apply_live_execution_commissions(account_id: str, commissions: Mapping[str, float]) -> int:
    """Set the commission of still-unknown executions of one account, all or nothing.

    Every id must belong to ``account_id`` and still have a NULL commission; otherwise nothing is
    written and 0 is returned (logged). That makes the backfill safe against a concurrent writer and
    against a stale read: a fee allocated across a group is either applied to the whole group or
    not at all, and a fee that is already known is never overwritten. Returns the rows updated.

    Raises ValueError on a non-finite or negative commission - a caller bug, not broker data.
    """
    normalized_account_id = str(account_id or "").strip()
    updates: dict[str, float] = {}
    for execution_id, value in commissions.items():
        number = float(value)
        if not (math.isfinite(number) and number >= 0.0):
            raise ValueError(
                f"commission for execution {execution_id!r} must be finite and non-negative, "
                f"got {value!r}"
            )
        updates[str(execution_id)] = number
    if not normalized_account_id or not updates:
        return 0
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            rows = session.exec(
                _account_execution_rows_query(normalized_account_id)
                .where(col(LiveExecutionModel.id).in_(sorted(updates)))
                .where(col(LiveExecutionModel.commission).is_(None))
            ).all()
            if len(rows) != len(updates):
                session.rollback()
                logger.warning(
                    "Not applying backfilled commissions for account %s: %s of %s execution(s) "
                    "are no longer unknown or do not belong to the account",
                    normalized_account_id,
                    len(updates) - len(rows),
                    len(updates),
                )
                return 0
            for execution, _signal in rows:
                execution.commission = updates[str(execution.id)]
                session.add(execution)
            session.commit()
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise
    return len(updates)


def get_live_signal_filled_qty(signal_id: str) -> float:
    """Return the cumulative quantity persisted across execution events for a signal."""
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return 0.0
    init_db()
    with get_session() as session:
        filled_qty = session.exec(
            select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                LiveExecutionModel.signal_id == normalized_signal_id
            )
        ).one()
    return float(filled_qty or 0.0)


# ─── broker-side closes (#144) ────────────────────────────────────────────────────────────────────

#: Metadata key marking a signal this platform created to carry a broker-side close (#144): a
#: bracket's stop/target leg fill, or a broker-side SL/TP close. It belongs to the same
#: deployment as the signal whose position it closed, so the deployment's ledger nets it, but it
#: is neither an entry nor an exit order of ours - nothing dispatches it to a broker.
BROKER_SIDE_CLOSE_KEY = "broker_side_close"


#: Metadata key: which kind of broker-side close the signal carries (see the callers).
BROKER_CLOSE_REASON_KEY = "broker_close_reason"


#: Metadata key: the signal whose position the close reduced.
BROKER_CLOSE_PARENT_SIGNAL_KEY = "parent_signal_id"


#: `source` of a broker-close signal. Deliberately neither `internal` nor `discord*`: it is not
#: a signal the platform would act on, and a close that already happened at the broker must
#: never be re-submitted as a new order.
BROKER_CLOSE_SIGNAL_SOURCE = "broker_close"


#: Namespace for the deterministic ids of broker-close signals.
_BROKER_CLOSE_NAMESPACE = uuid5(NAMESPACE_URL, "trading-platform/live/broker-side-close")


#: Close reasons an adapter passes to :func:`record_live_broker_side_close_fill`.
BROKER_CLOSE_REASON_ALPACA_STOP_LEG = "alpaca_bracket_stop"


BROKER_CLOSE_REASON_ALPACA_TARGET_LEG = "alpaca_bracket_target"


BROKER_CLOSE_REASON_ALPACA_LEG = "alpaca_bracket_leg"


#: The protective-stop heal's market close (#435): a ``-reprotect`` order that
#: is not a bracket leg at all, so it must not book as ``alpaca_bracket_leg``.
BROKER_CLOSE_REASON_ALPACA_REPROTECT_CLOSE = "alpaca_reprotect_close"


#: A cTrader position close the platform did not submit (SL/TP, flatten, manual).
#: cTrader does not say WHICH of those fired, so one reason covers them all; the
#: deal -> position -> opening-order -> clientOrderId chain is what makes the
#: attribution exact rather than guessed.
BROKER_CLOSE_REASON_CTRADER_POSITION_CLOSE = "ctrader_position_close"


def broker_close_signal_id(parent_signal_id: str) -> str:
    """The stable id of the close signal carrying one parent signal's broker-side closes (#144).

    Keyed on the parent signal alone, never on the close reason: every close of one entry - a
    stop leg, a target leg, a broker-side SL/TP deal - reduces the same quantity, so they must
    share one close signal or the same fill would be counted once per reason. The reason stays
    an audit field in the signal's metadata.
    """
    return str(uuid5(_BROKER_CLOSE_NAMESPACE, str(parent_signal_id or "")))


def get_live_signal_account_id(signal_id: str) -> str | None:
    """The account id of the deployment a live signal belongs to, or ``None``.

    A broker-side close resolved through a position's opening order must prove
    the signal it names lives on THIS account before its ledger may be reduced:
    a ``clientOrderId`` is only a UUID, and a UUID persisted under another
    account's deployment would otherwise receive the close (#144).
    """
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        account_id = session.exec(
            select(LiveDeploymentModel.account_id)
            .join(
                LiveSignalModel,
                col(LiveSignalModel.deployment_id) == col(LiveDeploymentModel.id),
            )
            .where(LiveSignalModel.id == normalized_signal_id)
        ).first()
    return str(account_id) if account_id is not None else None


def live_execution_dedupe_key_exists(dedupe_key: str) -> bool:
    """Whether an execution row already carries this dedupe key (#144).

    ``record_live_broker_side_close_fill`` returns ``0.0`` both for a duplicate
    and for a refusal, and the caller must tell them apart: a duplicate is a
    handled fill, a refusal is a ledger gap that has to be flagged. The key is
    the broker-native identity both the stream and the reconcile pass derive,
    so its presence is the honest answer.
    """
    normalized_key = str(dedupe_key or "").strip()
    if not normalized_key:
        return False
    init_db()
    with get_session() as session:
        row = session.exec(
            select(LiveExecutionModel.id)
            .where(LiveExecutionModel.dedupe_key == normalized_key)
            .limit(1)
        ).first()
    return row is not None


def list_live_execution_broker_position_ids(signal_id: str) -> list[int]:
    """The distinct broker position ids recorded on one signal's fills (#422).

    The cTrader exit resolver prefers this persisted ``deal.positionId`` over
    re-deriving the entry->position mapping with an order-list read. Returns
    only positive ids; an empty list means the signal predates the column (or
    its broker never stated one) and the caller falls back to the resolver.
    """
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel.broker_position_id)
            .where(LiveExecutionModel.signal_id == normalized_signal_id)
            .where(col(LiveExecutionModel.broker_position_id).is_not(None))
            .distinct()
        ).all()
    return sorted(
        {int(value) for value in rows if value is not None and int(value) > 0}
    )


def list_live_broker_position_attributions(account_id: str) -> list[dict[str, Any]]:
    """Every ``(signal_id, deployment_id, broker_position_id)`` the ledger recorded (#422).

    Distinct triples from ``live_executions.broker_position_id`` joined through
    the signal to its deployment on ``account_id`` - entry fills and closing
    fills alike, whatever the deployment's status (a stopped deployment's
    recorded positions are still broker truth). The per-position
    reconciler uses it two ways: signal -> position ids (the persisted answer
    that beats an order-list read) and position id -> deployment ids
    (cross-attribution evidence: one position named by two deployments' fills
    cannot belong cleanly to either).
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        raise ValueError("An account id is required for broker position attribution")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                LiveSignalModel.deployment_id,
                LiveExecutionModel.broker_position_id,
            )
            .join(LiveSignalModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .join(
                LiveDeploymentModel,
                col(LiveSignalModel.deployment_id) == col(LiveDeploymentModel.id),
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .where(col(LiveExecutionModel.broker_position_id).is_not(None))
            .distinct()
        ).all()
    return [
        {
            "signal_id": str(signal_id),
            "deployment_id": str(deployment_id),
            "broker_position_id": int(position_id),
        }
        for signal_id, deployment_id, position_id in rows
        if position_id is not None and int(position_id) > 0
    ]


def live_execution_dedupe_keys_present(dedupe_keys: Iterable[str]) -> set[str]:
    """The subset of ``dedupe_keys`` an execution row already carries.

    Bulk form of :func:`live_execution_dedupe_key_exists` for callers that
    must classify many flagged deals in one pass (the broker-close reconcile
    skips re-queueing windows for deals the ledger already booked).
    """
    normalized_keys = {
        str(key).strip() for key in dedupe_keys if str(key or "").strip()
    }
    if not normalized_keys:
        return set()
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveExecutionModel.dedupe_key).where(
                col(LiveExecutionModel.dedupe_key).in_(normalized_keys)
            )
        ).all()
    return {str(row) for row in rows}


def get_live_signal_filled_qty_for_broker_order(signal_id: str, broker_order_id: str) -> float:
    """The quantity already recorded for one signal and one broker order (a leg's own id).

    A reconciliation pass reads the leg's broker-side cumulative, which covers every partial fill
    of that leg, so only the slice still missing may be persisted. Summing per (signal, broker
    order) keeps a sibling leg's fills out of that arithmetic (#144).
    """
    normalized_signal_id = str(signal_id or "").strip()
    normalized_order_id = str(broker_order_id or "").strip()
    if not normalized_signal_id or not normalized_order_id:
        return 0.0
    init_db()
    with get_session() as session:
        filled_qty = session.exec(
            select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                LiveExecutionModel.signal_id == normalized_signal_id
            )
            .where(LiveExecutionModel.broker_order_id == normalized_order_id)
        ).one()
    return float(filled_qty or 0.0)


def record_live_broker_side_close_fill(
    *,
    parent_signal_id: str,
    close_reason: str,
    filled_qty: float,
    actual_price: float,
    actual_price_observed: str | None,
    commission: float | None,
    timestamp: datetime,
    broker_order_id: str,
    dedupe_key: str,
    broker_fill_id: int | None = None,
    close_side: str | None = None,
    cumulative_filled_qty: float | None = None,
    cumulative_avg_price: float | None = None,
    order_type: str | None = None,
    requested_qty: float | None = None,
    pip_value: float | None = None,
    execution_id: UUID | None = None,
) -> float:
    """Record a broker-side close against the parent signal's deployment ledger (#144).

    A broker-side close - an Alpaca bracket's stop/target leg, and (once that path lands) a
    cTrader position's SL/TP close - is an order the platform never submitted, so its fill arrives
    with no signal of ours to attribute it to. Left unrecorded it shrinks the broker position
    while every ledger still counts the shares, and #142's guard then reports a mismatch on every
    later exit for that account and symbol: the exit is capped at the broker position, which on a
    netted account can be another deployment's share.

    The close is carried by a signal of the parent's own deployment whose action is the
    *reducing* side (a sell for a buy entry), so the deployment's signed net filled quantity
    falls by exactly what the broker closed - the same ledger every exit is sized against, whose
    signs come from the parent signal's action. The signal id is derived from the parent signal
    alone, so a redelivered fill, a reconnect and a second partial fill of the same leg all reuse
    one close signal; only the fills differ, and they go through the same single locked insert
    path as every other fill (:func:`save_live_execution`) with the caller's broker-native
    dedupe key, so a redelivery is a skip rather than a second row. The row is written here
    rather than through :func:`save_live_signal` because a broker close is no producer event:
    neither that function's discord nor its idempotency dedupe describes it, and a second call
    for the same parent would collide on the primary key rather than reuse the row.

    Returns the quantity newly persisted, ``0.0`` when nothing was written (a duplicate, a
    non-positive quantity, or a refusal below). Refusals never write and are logged: they are
    broker facts this function cannot honestly attribute, and an invented attribution is the
    failure mode it exists to prevent.

    Refuses - returning ``0.0`` - when the parent signal is unknown, its action is neither
    ``buy`` nor ``sell``, ``close_side`` contradicts the reducing side the parent's action
    implies (a fill that would *extend* the position must never be recorded as a close), the
    quantity is not finite and positive, or the caller supplied no timestamp.

    Two caps keep the ledger honest inside the same ``BEGIN IMMEDIATE``: a fill is never
    booked past the broker order's own cumulative filled quantity (``cumulative_filled_qty``,
    scoped to this ``broker_order_id`` so a sibling leg's fills do not count), and never past
    the parent signal's filled quantity minus what its close signal already carries - so a
    double-booked fill (two dedupe keys for one broker fill) cannot drive the ledger below
    zero. When ``cumulative_avg_price`` is supplied and the caller's price is unusable, the
    missing slice's price is derived from the broker's cumulative average exactly the way
    :func:`save_live_execution_up_to_cumulative` does (``derived``, or
    ``derived_unavailable`` with the quantity still recorded).

    ``order_type`` and ``requested_qty`` carry the closing order's own context onto the fill
    row (#134) when the caller's broker payload states them; both stay ``None`` otherwise.
    """
    normalized_parent = str(parent_signal_id or "").strip()
    normalized_reason = str(close_reason or "").strip()
    if not normalized_parent or not normalized_reason:
        logger.warning(
            "Broker-side close fill carries no parent signal or no close reason; "
            "refusing to attribute it",
            extra={
                "data": {
                    "parent_signal_id": str(parent_signal_id or ""),
                    "close_reason": str(close_reason or ""),
                    "broker_order_id": str(broker_order_id or ""),
                }
            },
        )
        return 0.0
    quantity = float(filled_qty or 0.0)
    if not math.isfinite(quantity) or quantity <= 0.0:
        # SQLite stores NaN as NULL, so a non-finite quantity can only fail or corrupt the sum.
        logger.warning(
            "Refusing to record a broker-side close fill with a non-positive or non-finite "
            "quantity (parent_signal_id=%s, close_reason=%s, filled_qty=%r)",
            normalized_parent,
            normalized_reason,
            filled_qty,
        )
        return 0.0
    stamp = timestamp if isinstance(timestamp, datetime) else None
    if stamp is None:
        logger.warning(
            "Refusing to record a broker-side close fill without a timestamp: the execution "
            "ledger is ordered by it and a fabricated time could not be corrected later "
            "(parent_signal_id=%s, close_reason=%s)",
            normalized_parent,
            normalized_reason,
        )
        return 0.0
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if cumulative_filled_qty is not None:
        cumulative_filled_qty = float(cumulative_filled_qty)
        if not (math.isfinite(cumulative_filled_qty) and cumulative_filled_qty > 0.0):
            raise ValueError(
                "cumulative_filled_qty must be finite and positive, got "
                f"{cumulative_filled_qty!r}"
            )

    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        try:
            parent = session.get(LiveSignalModel, normalized_parent)
            if parent is None:
                session.rollback()
                logger.warning(
                    "Broker-side close fill names no persisted parent signal; refusing to "
                    "attribute it (parent_signal_id=%s, close_reason=%s, broker_order_id=%s)",
                    normalized_parent,
                    normalized_reason,
                    str(broker_order_id or ""),
                )
                return 0.0
            parent_action = str(parent.action or "").strip().lower()
            if parent_action not in {"buy", "sell"}:
                session.rollback()
                logger.warning(
                    "Refusing to record a broker-side close for a parent signal whose action "
                    "has no position sign (parent_signal_id=%s, action=%r, close_reason=%s)",
                    normalized_parent,
                    parent.action,
                    normalized_reason,
                )
                return 0.0
            reducing_side = "sell" if parent_action == "buy" else "buy"
            requested_side = str(close_side or "").strip().lower()
            if requested_side and requested_side != reducing_side:
                session.rollback()
                logger.warning(
                    "Refusing to record a broker-side close on the extending side: the parent "
                    "signal is a %s, so only a %s reduces it (parent_signal_id=%s, "
                    "close_reason=%s, side=%r)",
                    parent_action,
                    reducing_side,
                    normalized_parent,
                    normalized_reason,
                    close_side,
                )
                return 0.0

            close_signal_id = broker_close_signal_id(normalized_parent)
            close_signal = session.get(LiveSignalModel, close_signal_id)
            if close_signal is None:
                close_signal = LiveSignalModel(
                    id=close_signal_id,
                    deployment_id=str(parent.deployment_id),
                    # The parent's symbol, upper-cased the way the ledger and the exit sizing
                    # compare it (`func.upper(...) == symbol.upper()`).
                    symbol=str(parent.symbol or "").upper(),
                    action=reducing_side,
                    # No price of ours belongs to a close the broker made: the fill's own price
                    # is recorded on the execution, which is what PnL reads.
                    theoretical_price=0.0,
                    timestamp=stamp,
                    source=BROKER_CLOSE_SIGNAL_SOURCE,
                    broker_order_id="",
                    discord_message_id=None,
                    idempotency_key=None,
                    metadata_json={
                        BROKER_SIDE_CLOSE_KEY: True,
                        BROKER_CLOSE_REASON_KEY: normalized_reason,
                        BROKER_CLOSE_PARENT_SIGNAL_KEY: normalized_parent,
                    },
                )
                session.add(close_signal)
                try:
                    # ``flush`` and not ``commit``: the whole function runs inside one
                    # ``BEGIN IMMEDIATE``, and committing here would end it - the execution
                    # insert below would then run without the write lock this function holds
                    # (the PR body's "one transaction" claim depends on this). A flush is
                    # enough to make the close signal's primary key real for the insert below.
                    session.flush()
                except IntegrityError:
                    # A concurrent close of the same parent: the row is there, which is all this
                    # path needs (no broker order is ever dispatched for it).
                    session.rollback()
                    close_signal = session.get(LiveSignalModel, close_signal_id)
                    if close_signal is None:
                        raise

            # #144: two caps, both read inside this BEGIN IMMEDIATE so a concurrent fill
            # cannot slip between the check and the insert. First the broker order's own
            # cumulative, scoped to THIS leg's broker_order_id so a sibling leg's fills on
            # the same close signal do not count against it; then the parent's filled
            # quantity minus what the close signal already carries, so no double-booked
            # fill (two dedupe keys for one broker fill) can drive the ledger below zero.
            broker_key = str(broker_order_id or "")
            recorded_for_order = 0.0
            if broker_key:
                recorded_for_order = float(
                    session.exec(
                        select(
                            func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)
                        ).where(
                            LiveExecutionModel.signal_id == close_signal_id,
                            LiveExecutionModel.broker_order_id == broker_key,
                        )
                    ).one()
                    or 0.0
                )
            if cumulative_filled_qty is not None:
                order_remaining = float(cumulative_filled_qty) - recorded_for_order
                if order_remaining <= 0.0:
                    # The leg's broker cumulative is already fully booked: a delayed
                    # stream event after a reconcile pass, or a redelivery under a new key.
                    session.rollback()
                    return 0.0
                quantity = min(quantity, order_remaining)
            parent_filled_qty = float(
                session.exec(
                    select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                        LiveExecutionModel.signal_id == normalized_parent
                    )
                ).one()
                or 0.0
            )
            already_closed_qty = float(
                session.exec(
                    select(func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0)).where(
                        LiveExecutionModel.signal_id == close_signal_id
                    )
                ).one()
                or 0.0
            )
            unclosed_qty = parent_filled_qty - already_closed_qty
            if unclosed_qty <= 0.0:
                session.rollback()
                logger.warning(
                    "Refusing to record a broker-side close beyond the parent signal's "
                    "filled quantity: %s of %s is already closed (parent_signal_id=%s, "
                    "close_reason=%s, broker_order_id=%s)",
                    already_closed_qty,
                    parent_filled_qty,
                    normalized_parent,
                    normalized_reason,
                    broker_key,
                )
                return 0.0
            quantity = min(quantity, unclosed_qty)

            actual_price = float(actual_price or 0.0)
            price_observed = actual_price_observed
            if (
                cumulative_avg_price is not None
                and cumulative_filled_qty is not None
                and not execution_price_is_usable(actual_price, price_observed)
            ):
                # The caller knows the broker's average over this leg's WHOLE cumulative
                # but not the missing slice's price (a partial backfill): derive it the
                # way `save_live_execution_up_to_cumulative` does, scoped to this leg's
                # own earlier fills so a sibling leg's notional stays out.
                cumulative_avg_price = float(cumulative_avg_price)
                if not (math.isfinite(cumulative_avg_price) and cumulative_avg_price > 0.0):
                    raise ValueError(
                        "cumulative_avg_price must be finite and positive, got "
                        f"{cumulative_avg_price!r}"
                    )
                remainder_price = _derive_remainder_price(
                    session,
                    close_signal_id,
                    cumulative_avg_price=cumulative_avg_price,
                    cumulative_qty=float(cumulative_filled_qty),
                    missing_qty=float(cumulative_filled_qty) - recorded_for_order,
                    broker_order_id=broker_key or None,
                )
                if remainder_price is None:
                    actual_price = 0.0
                    price_observed = PRICE_DERIVED_UNAVAILABLE
                else:
                    actual_price = remainder_price
                    price_observed = PRICE_DERIVED

            execution = LiveExecution(
                signal_id=UUID(close_signal_id),
                actual_price=actual_price,
                actual_price_observed=price_observed,
                filled_qty=quantity,
                commission=commission,
                timestamp=stamp,
                broker_order_id=str(broker_order_id or ""),
                broker_fill_id=broker_fill_id,
                dedupe_key=dedupe_key,
                order_type=order_type,
                requested_qty=requested_qty,
                pip_value=pip_value,
            )
            if execution_id is not None:
                execution.id = execution_id
            record = LiveExecutionModel.from_live_execution(execution)
            if not record.dedupe_key:
                # A caller that supplied no key still gets the auto-derived one (C1/#127)
                # rather than a NULL that bypasses the unique index.
                record.dedupe_key = _auto_execution_dedupe_key(execution)
            if not _insert_live_execution_locked(session, record):
                session.rollback()
                return 0.0
            session.commit()
        except Exception:  # except-kind: propagate - rollback then re-raise; nothing is swallowed
            session.rollback()
            raise
    return quantity


#: ``live_control_audit.action`` written when a close the ledgers never saw could
#: not be attributed to one deployment (#144 maintainer decision). The audit row
#: is the durable flag; periodic broker reconciliation (#330) acts on the
#: ledger-vs-broker mismatch it computes itself, and this record is what tells an
#: operator the gap was already detected rather than discovered at the next exit.
LEDGER_RECONCILIATION_AUDIT_ACTION = "ledger_reconciliation_required"


def flag_live_ledger_reconciliation(
    *,
    account_id: str,
    symbol: str,
    cause: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Flag that an account+symbol ledger no longer explains the broker position.

    Written when a broker-side close cannot be attributed to exactly one
    deployment's parent signal - a flatten, a manual close, or a position whose
    opening orders name several signals (a netted book). The fill is NOT
    guessed into a ledger: the flag plus the caller's ERROR alert is the surface
    (#144 decision), and the next exit's ``LedgerMismatchError`` or the periodic
    broker reconciliation is what acts on it. Never raises - an audit write that
    could abort fill handling would be a worse failure than the missing flag.
    """
    return record_live_control_audit(
        action=LEDGER_RECONCILIATION_AUDIT_ACTION,
        target_type="account_symbol",
        target_id=f"{str(account_id or '').strip()}:{str(symbol or '').strip().upper()}",
        actor="live-runner",
        detail={
            "account_id": str(account_id or ""),
            "symbol": str(symbol or "").strip().upper(),
            "cause": str(cause or ""),
            **dict(detail or {}),
        },
    )


def list_live_ledger_reconciliation_deal_ids(account_id: str) -> set[int]:
    """Deal ids already carrying a ``ledger_reconciliation_required`` flag.

    The flag rows are the durable "already surfaced" set: a restart must not
    write a second flag (and re-break an operator resolution) for the same
    unattributable broker close. The set suppresses RE-FLAGGING only - it is
    NOT a reason to skip the booking attempt. A deal flagged for a transient
    cause is retried by later reconcile passes and, once booked, supersedes
    the flag with a ``ledger_reconciliation_resolved`` row. Resolved flags
    still count here: resolution means the operator handled that deal, not
    that the scan may flag it again.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return set()
    like_pattern = _ledger_flag_account_like(normalized_account)
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveControlAuditModel.detail_json)
            .where(LiveControlAuditModel.action == LEDGER_RECONCILIATION_AUDIT_ACTION)
            .where(col(LiveControlAuditModel.target_id).like(like_pattern, escape="\\"))
        ).all()
    deal_ids: set[int] = set()
    for detail in rows:
        if not isinstance(detail, dict):
            continue
        try:
            deal_id = int(detail.get("deal_id") or 0)
        except (TypeError, ValueError):
            continue
        if deal_id > 0:
            deal_ids.add(deal_id)
    return deal_ids


def list_live_ledger_reconciliation_flag_entries(
    account_id: str,
) -> list[dict[str, Any]]:
    """``{"target_id", "detail", "created_at"}`` per flag row on an account.

    Same rows :func:`list_live_ledger_reconciliation_flag_details` returns,
    plus the audit timestamp: flags written before ``deal_timestamp_ms``
    existed have no deal time of their own, so the reconcile pass derives
    their retry window from when the flag itself was raised.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return []
    like_pattern = _ledger_flag_account_like(normalized_account)
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveControlAuditModel.target_id,
                LiveControlAuditModel.detail_json,
                LiveControlAuditModel.created_at,
            )
            .where(LiveControlAuditModel.action == LEDGER_RECONCILIATION_AUDIT_ACTION)
            .where(col(LiveControlAuditModel.target_id).like(like_pattern, escape="\\"))
        ).all()
    return [
        {
            "target_id": str(target_id),
            "detail": dict(detail),
            "created_at": created_at,
        }
        for target_id, detail, created_at in rows
        if isinstance(detail, dict)
    ]


def list_live_ledger_reconciliation_flag_details(account_id: str) -> list[dict[str, Any]]:
    """The ``detail`` payloads of every ledger-reconciliation flag on an account.

    The reconcile pass uses these to re-queue the deal windows of flags whose
    cause was transient (an unreadable order list, a refused record): the
    durable flag set suppresses re-flagging, but the booking attempt itself
    must be retried. Resolved flags are included - flag resolution never
    books the fill, so a still-transient deal stays worth retrying.
    """
    return [
        entry["detail"]
        for entry in list_live_ledger_reconciliation_flag_entries(account_id)
    ]


def get_live_deployment_net_filled_qty(deployment_id: str, symbol: str) -> float:
    """The deployment's own signed net filled quantity for ``symbol`` (#121).

    This is the ledger an exit signal closes against: buy fills count positive,
    sell fills negative, summed over every signal *this* deployment persisted for
    the symbol. Another deployment's fills on the same (netted) broker position
    are not included, so an exit closes only this deployment's share.

    Only fills attributed to one of the deployment's own signals are counted. A
    broker-side close that was never persisted (a bracket leg fill no adapter
    path has booked yet, for example) is not in the ledger; callers cap the
    result at the broker position for that reason.

    Fails closed on a stored action other than buy/sell rather than guessing its
    sign.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_deployment_id or not normalized_symbol:
        raise ValueError("A deployment id and a symbol are required for the ledger quantity")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveSignalModel.action,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveExecutionModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveSignalModel.action)
        ).all()
    net = 0.0
    for action, filled in rows:
        normalized_action = str(action or "").strip().lower()
        quantity = float(filled or 0.0)
        if normalized_action == "buy":
            net += quantity
        elif normalized_action == "sell":
            net -= quantity
        else:
            raise ValueError(
                f"Live signal action {action!r} for deployment {normalized_deployment_id} "
                f"({normalized_symbol}) has no known position sign; refusing to size an exit."
            )
    return net


def _unfilled_entry_signal_rows(
    normalized_deployment_id: str, normalized_symbol: str
) -> tuple[list[Any], dict[str, float]]:
    """Entry-signal rows and their filled quantities for one deployment.

    Shared by :func:`list_live_deployment_unfilled_entry_order_refs` and
    :func:`list_live_deployment_pending_entry_orders` (#360/#527): the same
    "unfilled entry" query — entry signals for one deployment/symbol with
    their persisted fill quantities — feeding each caller's own row filter.
    """
    init_db()
    with get_session() as session:
        statement = select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
            col(LiveSignalModel.id),
            col(LiveSignalModel.symbol),
            col(LiveSignalModel.broker_order_id),
            col(LiveSignalModel.action),
            col(LiveSignalModel.source),
            col(LiveSignalModel.metadata_json),
        ).where(col(LiveSignalModel.deployment_id) == normalized_deployment_id)
        if normalized_symbol:
            statement = statement.where(
                func.upper(LiveSignalModel.symbol) == normalized_symbol
            )
        signal_rows = session.exec(statement).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {
        str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows
    }
    return signal_rows, filled_by_signal


def _requested_signal_qty(metadata: Mapping[str, Any]) -> float | None:
    """The quantity an entry or exit signal asked for, or ``None`` when unreadable.

    ``explicit_qty`` wins over the sizing stamp's ``qty``. Non-finite and
    unparseable values are ``None`` — callers decide whether that fails open or
    closed.

    Both adapters overwrite the two keys with the quantity they put on the wire
    (after the leverage clamp and the broker's quantity grid) *before* the row
    is saved and the request sent (#578), so an ambiguous submit or a crash in
    between leaves the right figure on a row that still has nothing filled.
    """
    raw = metadata.get("explicit_qty", metadata.get("qty"))
    if is_bool_value(raw):
        # ``float(True)`` is 1.0: a malformed row would read as one unit (#605).
        return None
    try:
        requested = abs(float(raw))
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a JSON integer too large for a float (#605). Raising
        # here would hide every other row of the deployment from its caller.
        return None
    return requested if math.isfinite(requested) else None


def _unfilled_entry_row_metadata(
    signal_id: Any,
    symbol: Any,
    source: Any,
    metadata: Any,
    filled_by_signal: Mapping[str, float],
) -> dict[str, Any] | None:
    """Normalized metadata for an unfilled, non-close entry row, else ``None``.

    The shared row filter behind
    :func:`list_live_deployment_unfilled_entry_order_refs` and
    :func:`list_live_deployment_pending_entry_orders`: the symbol must be
    present, the row must not be exit-only or a broker-side close, and its
    outstanding quantity must remain.

    A plain entry counts while its persisted fill quantity is at most
    ``_EXIT_FILL_TOLERANCE`` — a partially filled market/IOC order's
    remainder is dead at the broker and must not look working. A *pending*
    entry (``pending_entry_order_type`` set, #527) is different: a LIMIT can
    partially fill and the unfilled remainder keeps resting at the broker
    (GTC), so it stays listed until the persisted fills reach the requested
    quantity. An unreadable requested quantity fails closed — the row is
    still listed, because it cannot be shown to be done.
    """
    from live_runner.pending_entries import PENDING_ENTRY_ORDER_TYPE_KEY

    if not str(symbol or "").strip():
        return None
    metadata_dict = metadata if isinstance(metadata, dict) else {}
    is_close = (
        is_exit_only_signal_metadata(metadata_dict)
        or str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE
    )
    if is_close:
        return None
    filled_qty = filled_by_signal.get(str(signal_id), 0.0)
    if metadata_dict.get(PENDING_ENTRY_ORDER_TYPE_KEY) is not None:
        requested_qty = _requested_signal_qty(metadata_dict)
        if requested_qty is None or filled_qty < requested_qty - _EXIT_FILL_TOLERANCE:
            return metadata_dict
        return None
    if filled_qty > _EXIT_FILL_TOLERANCE:
        return None
    return metadata_dict


@dataclass(frozen=True)
class LiveUnfilledEntryOrder:
    """One unfilled entry row with the order refs that name it (#562).

    A resting pending entry is one order the ledger can name twice: its signal
    id (the broker's canonical client order id) and the broker order id the
    placement persisted - and the broker lists a working order under both.
    Callers that COUNT orders need the grouping kept; the flat ref set
    :func:`list_live_deployment_unfilled_entry_order_refs` returns is for
    callers that MATCH refs, where a second name for the same order is free.
    """

    signal_id: str
    symbol: str
    refs: tuple[str, ...]


def list_live_deployment_unfilled_entry_orders(
    deployment_id: str, symbol: str | None = None
) -> list[LiveUnfilledEntryOrder]:
    """One :class:`LiveUnfilledEntryOrder` per unfilled entry of a deployment (#562).

    Same row filter as :func:`list_live_deployment_unfilled_entry_order_refs`
    (entry signals whose persisted fill quantity leaves quantity outstanding:
    at most ``_EXIT_FILL_TOLERANCE`` for a plain entry, below the requested
    quantity for a pending entry whose unfilled remainder still rests at the
    broker, #527), kept grouped per entry so a caller counting committed
    exposure charges one order once.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the unfilled entry refs")
    normalized_symbol = str(symbol or "").strip().upper()
    signal_rows, filled_by_signal = _unfilled_entry_signal_rows(
        normalized_deployment_id, normalized_symbol
    )

    orders: list[LiveUnfilledEntryOrder] = []
    for signal_id, row_symbol, broker_order_id, _action, source, metadata in signal_rows:
        if (
            _unfilled_entry_row_metadata(
                signal_id, row_symbol, source, metadata, filled_by_signal
            )
            is None
        ):
            continue
        normalized_signal_id = str(signal_id)
        refs = [normalized_signal_id]
        if broker_order_id:
            refs.append(str(broker_order_id))
        orders.append(
            LiveUnfilledEntryOrder(
                signal_id=normalized_signal_id,
                symbol=str(row_symbol or "").strip().upper(),
                refs=tuple(refs),
            )
        )
    return orders


def list_live_deployment_unfilled_entry_order_refs(
    deployment_id: str, symbol: str | None = None
) -> set[str]:
    """Order references of this deployment's entries that still have quantity outstanding (#360).

    The flat ref set of :func:`list_live_deployment_unfilled_entry_orders`:
    every broker order id *and* signal id (the broker's client order
    id is the canonical signal id) carried by entry signals whose persisted
    fill quantity leaves quantity outstanding. ``symbol`` narrows
    the refs to one symbol's entries (#382: a strategy exit retires only that
    symbol's still-working entries).

    One order can appear under two refs, so ``len()`` of this set is NOT an
    order count - #562's cap count uses the grouped form for that reason.
    """
    refs: set[str] = set()
    for order in list_live_deployment_unfilled_entry_orders(deployment_id, symbol):
        refs.update(order.refs)
    return refs


@dataclass(frozen=True)
class LivePendingEntryOrder:
    """One persisted, still-unfilled pending (resting) entry order (#527).

    ``metadata`` is the stored signal metadata verbatim — the caller parses
    the ``pending_entry_*`` contract keys itself so a malformed row surfaces
    as data, not a hidden default. ``filled_qty`` is the persisted fill
    quantity: a partially filled pending's filled part is a real position,
    so cap accounting must not treat it as a bare resting order.
    """

    signal_id: str
    broker_order_id: str
    action: str
    symbol: str
    metadata: dict[str, Any]
    filled_qty: float

    @property
    def has_booked_fills(self) -> bool:
        """Whether persisted fills exceed ``_EXIT_FILL_TOLERANCE``.

        A partially filled pending's filled part is a real open position;
        only a fill-less row is a bare resting order the cap can exclude
        when a signal supersedes it.
        """
        return self.filled_qty > _EXIT_FILL_TOLERANCE

    @property
    def quantity_unreadable(self) -> bool:
        """Whether the row's requested quantity cannot be read (#605).

        Fills can never prove such a row done, so it stays listed on every
        pass (fail closed) until its stored quantity is repaired.
        """
        return _requested_signal_qty(self.metadata) is None


def list_live_deployment_pending_entry_orders(
    deployment_id: str, symbol: str | None = None
) -> list[LivePendingEntryOrder]:
    """This deployment's persisted pending entries with quantity outstanding (#527).

    Same "unfilled entry" definition as
    :func:`list_live_deployment_unfilled_entry_order_refs` — entry signals
    (not exit-only, not broker-side closes) whose persisted fills leave the
    requested quantity outstanding (a partially filled LIMIT's remainder
    still rests at the broker) — narrowed to rows whose metadata carries
    ``pending_entry_order_type``. The broker's working-order list, not this
    query, decides whether such an order still rests.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the pending entry orders")
    from live_runner.pending_entries import PENDING_ENTRY_ORDER_TYPE_KEY

    normalized_symbol = str(symbol or "").strip().upper()
    signal_rows, filled_by_signal = _unfilled_entry_signal_rows(
        normalized_deployment_id, normalized_symbol
    )

    orders: list[LivePendingEntryOrder] = []
    for signal_id, row_symbol, broker_order_id, action, source, metadata in signal_rows:
        metadata_dict = _unfilled_entry_row_metadata(
            signal_id, row_symbol, source, metadata, filled_by_signal
        )
        if metadata_dict is None:
            continue
        if metadata_dict.get(PENDING_ENTRY_ORDER_TYPE_KEY) is None:
            continue
        orders.append(
            LivePendingEntryOrder(
                signal_id=str(signal_id),
                broker_order_id=str(broker_order_id or ""),
                action=str(action or ""),
                symbol=str(row_symbol),
                metadata=metadata_dict,
                filled_qty=filled_by_signal.get(str(signal_id), 0.0),
            )
        )
    return orders


def list_live_deployment_order_refs_by_symbol(
    deployment_id: str,
) -> tuple[dict[str, set[str]], set[str]]:
    """Every cancel ref the deployment ever persisted, grouped by symbol (#422).

    One query for the whole scoped STOPPED sweep: each persisted signal
    contributes its id and its ``broker_order_id`` under its upper-cased
    symbol, exactly the union the per-symbol entry/exit ref queries produced -
    partially and fully filled entries are kept (only the broker's
    working-order list decides what can still be cancelled, so a resting
    remainder must still be named), and exit signals' refs are kept for the
    same reason. ``broker_close`` rows that are not exit signals contribute
    nothing: they are synthetic ledger records of closes that already
    happened, so their ``broker_order_id`` names an already-filled closing
    order, never a working one - and after an account repoint a stale
    numeric id could otherwise collide with a sibling's live order.

    Returns ``(refs_by_symbol, unattributed_refs)``: a row whose symbol is
    blank cannot be grouped, so its refs come back separately. The caller
    MUST surface them (e.g. as ``unknown`` in the cancel outcome) rather
    than drop them - a ref that vanishes here is a still-working order the
    stamp gate never sees.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the order refs")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
                col(LiveSignalModel.id),
                col(LiveSignalModel.symbol),
                col(LiveSignalModel.broker_order_id),
                col(LiveSignalModel.source),
                col(LiveSignalModel.metadata_json),
            ).where(col(LiveSignalModel.deployment_id) == normalized_deployment_id)
        ).all()
    refs_by_symbol: dict[str, set[str]] = {}
    unattributed_refs: set[str] = set()
    for signal_id, symbol, broker_order_id, source, metadata in signal_rows:
        normalized_symbol = str(symbol or "").strip().upper()
        metadata_dict = metadata if isinstance(metadata, dict) else {}
        if not is_exit_only_signal_metadata(
            metadata_dict
        ) and str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE:
            continue
        refs = {str(signal_id)}
        if broker_order_id:
            refs.add(str(broker_order_id))
        if not normalized_symbol:
            unattributed_refs.update(refs)
            continue
        refs_by_symbol.setdefault(normalized_symbol, set()).update(refs)
    return refs_by_symbol, unattributed_refs


def list_live_deployment_signal_symbols(
    deployment_ids: Collection[str],
) -> tuple[dict[str, set[str]], set[str]]:
    """Distinct signal symbols per deployment, plus unattributed deployments.

    One grouped query for the netted shared-account STOPPED sweep (#422):
    the stopped deployment's own symbols are "every symbol it ever
    signalled", and each trading sibling's signal symbols union with its
    configured ``symbols`` to decide which of those are shared. A signal
    row whose symbol is blank cannot be grouped, so its deployment id comes
    back in the second set - the caller MUST fail closed on it rather than
    let an unnamed symbol through as "exclusive".

    Returns ``({deployment_id: {SYMBOL, ...}}, {deployment_id with a
    blank-symbol signal row})``. Deployment ids with no signals are absent
    from the first map.

    Every symbol comes back in ``crypto_pair_key`` form - one comparable key
    per crypto pair (``BTC/USD`` and ``BTCUSD`` are the same key), and an
    unchanged ``BRK.B``/``EURUSD`` for everything else. Stored signal symbols
    and broker symbols spell crypto differently, so the netted shared-account
    sweep that reads these sets has to compare like
    ``open_live_entry_counts`` does, at the source rather than in each caller.
    """
    normalized_ids = sorted(
        {str(deployment_id).strip() for deployment_id in deployment_ids}
        - {""}
    )
    if not normalized_ids:
        return {}, set()
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveSignalModel.deployment_id, LiveSignalModel.symbol).where(
                col(LiveSignalModel.deployment_id).in_(normalized_ids)
            )
        ).all()
    symbols_by_deployment: dict[str, set[str]] = {}
    unattributed: set[str] = set()
    for deployment_id, symbol in rows:
        # The id as the query was issued with, stripped: a map keyed by the
        # raw stored id would not be found by a caller holding the
        # deployment's own normalised id.
        normalized_deployment_id = str(deployment_id).strip()
        # The pair key, not ``str().strip().upper()``: a blank symbol stays
        # blank (the key of ``""`` is ``""``), so the unattributed bucket
        # below still sees it.
        normalized_symbol = crypto_pair_key(symbol)
        if not normalized_symbol:
            unattributed.add(normalized_deployment_id)
            continue
        symbols_by_deployment.setdefault(normalized_deployment_id, set()).add(
            normalized_symbol
        )
    return symbols_by_deployment, unattributed


def list_live_deployment_entry_signal_ids(deployment_id: str) -> set[str]:
    """Every entry signal id the deployment ever persisted (#422).

    The set a hedged position's opening orders can resolve into: exits
    (``exit_only`` metadata) and broker-side closes are excluded with the
    same predicate :func:`list_live_deployment_unfilled_entry_order_refs`
    uses. Filled-and-closed entries are included on purpose - a position the
    ledger thinks is flat can still be open at the broker, and its opener is
    still this deployment's.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the entry signal ids")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(
                LiveSignalModel.id,
                LiveSignalModel.source,
                LiveSignalModel.metadata_json,
            ).where(LiveSignalModel.deployment_id == normalized_deployment_id)
        ).all()
    ids: set[str] = set()
    for signal_id, source, metadata in signal_rows:
        metadata_dict = metadata if isinstance(metadata, dict) else {}
        if (
            is_exit_only_signal_metadata(metadata_dict)
            or str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE
        ):
            continue
        ids.add(str(signal_id))
    return ids


def list_live_deployment_open_entry_counts_by_symbol(
    deployment_id: str,
    working_order_ids: Collection[str] | None = None,
    broker_held_symbols: Collection[str] | None = None,
) -> dict[str, int]:
    """Open entry count per symbol for one deployment (#360 maintainer decision).

    An *open entry* is a persisted entry signal — not exit-only and not a
    broker-side close — that still holds quantity: its filled quantity minus
    the reducing fills credited to it, is above ``_EXIT_FILL_TOLERANCE``. A
    reducing fill is credited to the entry it names first —
    ``exit_target_signal_id`` on a targeted exit, ``parent_signal_id`` on a
    broker-side close — and only unattributed reductions (deployment-level
    exits, closes with no recorded parent) are allocated oldest-first. This
    is the same attribution :func:`list_live_deployment_open_position_lots`
    uses, so the lots always sum to this count; FIFO remains the fallback
    for reductions no entry was named for, conservative in the direction
    that matters: a partially closed oldest entry keeps counting until its
    own residual reaches zero.

    An entry with no fills yet counts as one open position **only while the
    broker still lists its order as working** — a DAY entry that expired
    unfilled or an order cancelled after acceptance must not lock the symbol
    forever (#360 review). ``working_order_ids`` is the adapter's
    ``working_order_ids()`` result: broker order ids and client order ids
    (the canonical signal id). An entry matches on either its persisted
    ``broker_order_id`` or its signal id. When ``working_order_ids`` is
    ``None`` the working status cannot be proven, so every unfilled entry
    that carries a broker order id still counts — the fail-closed direction.

    A *filled* order is not working either, so the working list alone cannot
    tell "dead unfilled" from "filled but its fill is not yet booked" (the
    trade-update stream is down, the post-restart reconcile has not run, or
    persistence lags a bar). ``broker_held_symbols`` is the adapter's
    non-zero-position symbol set for the account: a not-working unfilled
    entry that carries a broker order id counts as open while its symbol is
    held — over-counting when another deployment holds the symbol only
    blocks entries, the fail-closed direction. ``broker_held_symbols=None``
    means the position state could not be proven, so such an entry still
    counts — again fail-closed. Entries with neither fills nor any order
    reference never reached the broker and do not count.

    A *resting pending entry* (``pending_entry_order_type`` metadata, #527)
    counts like any other unfilled entry: while it works it is committed
    intent, and the runner subtracts only the working pendings the incoming
    signal's supersede will retire. A filled-but-unbooked pending keeps the
    #360 held-symbol protection — it is no longer working, so no supersede
    can reach it and it must keep counting.

    Returns ``{SYMBOL: open entry count}`` for symbols with at least one
    open entry; flat symbols are absent.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    if not normalized_deployment_id:
        raise ValueError("A deployment id is required for the open entry counts")
    working = (
        {str(order_id) for order_id in working_order_ids}
        if working_order_ids is not None
        else None
    )
    # Broker position symbols and stored signal symbols spell the same pair
    # differently (Alpaca reports crypto as ``BTCUSD`` while a signal may say
    # ``BTC/USD``): compare on ``crypto_pair_key``, which collapses every
    # crypto spelling and leaves equities (``BRK.B``, ``BF-B``) untouched.
    held_symbols = (
        {crypto_pair_key(symbol) for symbol in broker_held_symbols}
        if broker_held_symbols is not None
        else None
    )
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
                col(LiveSignalModel.id),
                col(LiveSignalModel.symbol),
                col(LiveSignalModel.timestamp),
                col(LiveSignalModel.action),
                col(LiveSignalModel.broker_order_id),
                col(LiveSignalModel.source),
                col(LiveSignalModel.metadata_json),
            ).where(col(LiveSignalModel.deployment_id) == normalized_deployment_id)
        ).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows}

    by_symbol: dict[str, list[tuple[Any, ...]]] = {}
    for row in signal_rows:
        normalized_symbol = str(row[1] or "").strip().upper()
        if not normalized_symbol:
            continue
        by_symbol.setdefault(normalized_symbol, []).append(row)

    counts: dict[str, int] = {}
    for symbol, rows in by_symbol.items():
        open_count = 0
        for entry in _position_lot_entries(rows, filled_by_signal):
            entry_qty = max(0.0, entry["filled_qty"])
            if entry_qty <= _EXIT_FILL_TOLERANCE:
                if working is None:
                    still_open = bool(entry["broker_order_id"])
                else:
                    still_open = (
                        entry["broker_order_id"] in working
                        or entry["signal_id"] in working
                    )
                    if not still_open and entry["broker_order_id"]:
                        # Not working: a filled-but-unbooked entry looks the
                        # same as a dead unfilled one. The broker's non-zero
                        # position is the proof it is still open; an
                        # unreadable position set fails closed.
                        still_open = (
                            held_symbols is None
                            or crypto_pair_key(symbol) in held_symbols
                        )
                if still_open:
                    open_count += 1
                continue
            if entry["residual_qty"] > _EXIT_FILL_TOLERANCE:
                open_count += 1
        if open_count:
            counts[symbol] = open_count
    return counts


def _reduction_target_signal_id(metadata: Mapping[str, Any]) -> str:
    """The entry signal a reducing fill names, or ``""`` when it names none.

    A targeted per-lot exit carries ``exit_target_signal_id`` (#382); a
    broker-side close carries ``parent_signal_id`` — the entry whose position
    the broker closed (#144). Both are exact attributions: on a hedging book
    each lot is its own position and broker-side closes happen in any order,
    so FIFO would mis-size every later per-lot exit.
    """
    for key in ("exit_target_signal_id", BROKER_CLOSE_PARENT_SIGNAL_KEY):
        target = str(metadata.get(key) or "").strip()
        if target:
            return target
    return ""


def _position_lot_entries(
    signal_rows: Iterable[tuple[Any, ...]],
    filled_by_signal: dict[str, float],
) -> list[dict[str, Any]]:
    """FIFO-ordered entry lots with per-lot residual quantities.

    Every row is either an entry or a reducing fill. A reducing fill is
    credited to the entry it names (``exit_target_signal_id`` for a targeted
    exit, ``parent_signal_id`` for a broker-side close) before anything else;
    only unattributed reductions — deployment-level exits and closes no
    parent was recorded for — are consumed oldest-first across the entries'
    residuals. Each returned entry carries ``residual_qty``: its filled
    quantity minus its attributed reductions minus its share of the
    unattributed pool, floored at zero. Entries are sorted oldest-first.
    """
    unattributed_reducing_qty = 0.0
    attributed_reducing_qty: dict[str, float] = {}
    entries: list[dict[str, Any]] = []
    for signal_id, sig_symbol, timestamp, action, broker_order_id, source, metadata in signal_rows:
        metadata_dict = metadata if isinstance(metadata, dict) else {}
        is_close = (
            is_exit_only_signal_metadata(metadata_dict)
            or str(source or "") == BROKER_CLOSE_SIGNAL_SOURCE
        )
        if is_close:
            qty = max(0.0, filled_by_signal.get(str(signal_id), 0.0))
            target = _reduction_target_signal_id(metadata_dict)
            if target:
                attributed_reducing_qty[target] = (
                    attributed_reducing_qty.get(target, 0.0) + qty
                )
            else:
                unattributed_reducing_qty += qty
        else:
            entries.append(
                {
                    "signal_id": str(signal_id),
                    "symbol": str(sig_symbol or "").strip().upper(),
                    "timestamp": timestamp,
                    "action": str(action or "").strip().lower(),
                    "broker_order_id": str(broker_order_id or ""),
                    "filled_qty": max(0.0, filled_by_signal.get(str(signal_id), 0.0)),
                }
            )
    entries.sort(
        key=lambda item: (
            item["timestamp"] is None,
            item["timestamp"] or datetime.min.replace(tzinfo=timezone.utc),
            item["signal_id"],
        )
    )
    remaining_reduction = unattributed_reducing_qty
    for entry in entries:
        entry_qty = entry["filled_qty"]
        # The named lot's own closes come off first; an attribution that
        # overshoots its entry (a ledger inconsistency) floors at zero rather
        # than lending its excess to a sibling lot.
        residual = max(
            0.0,
            entry_qty - attributed_reducing_qty.get(entry["signal_id"], 0.0),
        )
        closed = min(residual, remaining_reduction)
        remaining_reduction -= closed
        entry["residual_qty"] = residual - closed
    return entries


def list_live_deployment_open_position_lots(
    deployment_id: str,
    symbol: str,
) -> list[dict[str, Any]]:
    """The deployment's open position lots for ``symbol`` (#382).

    One lot is one persisted *entry* signal whose residual filled quantity —
    its fills minus the reducing fills credited to it — is still above
    ``_EXIT_FILL_TOLERANCE``. A reducing fill is credited to the entry it
    names first (``exit_target_signal_id`` on a targeted exit,
    ``parent_signal_id`` on a broker-side close); only unattributed
    reductions are allocated oldest-first. That is the same attribution
    :func:`list_live_deployment_open_entry_counts_by_symbol` uses, so the
    lots returned here always sum to the count that function reports for
    the symbol.

    Only *filled* residuals are returned: an unfilled entry is a working
    order, not a position, and there is nothing for an exit to close. Each
    row carries ``signal_id`` (the entry's stable identity — also the broker
    client order id), ``symbol``, ``action`` (``buy``/``sell``, the side the
    lot opens), ``qty`` (the residual quantity, always positive) and
    ``timestamp``. Flat symbols return an empty list.
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_deployment_id or not normalized_symbol:
        raise ValueError("A deployment id and a symbol are required for position lots")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
                col(LiveSignalModel.id),
                col(LiveSignalModel.symbol),
                col(LiveSignalModel.timestamp),
                col(LiveSignalModel.action),
                col(LiveSignalModel.broker_order_id),
                col(LiveSignalModel.source),
                col(LiveSignalModel.metadata_json),
            ).where(col(LiveSignalModel.deployment_id) == normalized_deployment_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
        ).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .where(LiveSignalModel.deployment_id == normalized_deployment_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows}

    entries = _position_lot_entries(signal_rows, filled_by_signal)
    lots: list[dict[str, Any]] = []
    for entry in entries:
        residual = entry["residual_qty"]
        if residual > _EXIT_FILL_TOLERANCE:
            lots.append(
                {
                    "signal_id": entry["signal_id"],
                    "symbol": entry["symbol"],
                    "action": entry["action"],
                    "qty": residual,
                    "timestamp": entry["timestamp"],
                    "broker_order_id": entry["broker_order_id"],
                }
            )
    return lots


def list_live_account_open_position_lots(account_id: str) -> list[dict[str, Any]]:
    """Open position lots across every deployment on one account.

    Same residual attribution as :func:`list_live_deployment_open_position_lots`,
    grouped per ``(deployment_id, symbol)`` because each deployment keeps its own
    ledger even when deployments share a netted broker symbol. The cTrader
    broker-close scan uses the oldest lot timestamp as its floor: a close can
    only belong to a position the ledger still holds, so flat history must not
    widen the scan.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        raise ValueError("An account id is required for open position lots")
    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
                col(LiveSignalModel.deployment_id),
                col(LiveSignalModel.id),
                col(LiveSignalModel.symbol),
                col(LiveSignalModel.timestamp),
                col(LiveSignalModel.action),
                col(LiveSignalModel.broker_order_id),
                col(LiveSignalModel.source),
                col(LiveSignalModel.metadata_json),
            )
            .join(
                LiveDeploymentModel,
                LiveSignalModel.deployment_id == LiveDeploymentModel.id,
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
        ).all()
        fill_rows = session.exec(
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .join(
                LiveDeploymentModel,
                col(LiveSignalModel.deployment_id) == col(LiveDeploymentModel.id),
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .group_by(LiveExecutionModel.signal_id)
        ).all()
    filled_by_signal = {str(signal_id): float(filled or 0.0) for signal_id, filled in fill_rows}

    rows_by_lot_key: dict[tuple[str, str], list[tuple[Any, ...]]] = {}
    for (
        deployment_id,
        signal_id,
        symbol,
        timestamp,
        action,
        broker_order_id,
        source,
        metadata,
    ) in signal_rows:
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            continue
        rows_by_lot_key.setdefault((str(deployment_id), normalized_symbol), []).append(
            (signal_id, normalized_symbol, timestamp, action, broker_order_id, source, metadata)
        )

    lots: list[dict[str, Any]] = []
    for (deployment_id, symbol), rows in rows_by_lot_key.items():
        for entry in _position_lot_entries(rows, filled_by_signal):
            residual = entry["residual_qty"]
            if residual > _EXIT_FILL_TOLERANCE:
                lots.append(
                    {
                        "deployment_id": deployment_id,
                        "symbol": symbol,
                        "signal_id": entry["signal_id"],
                        "action": entry["action"],
                        "qty": residual,
                        "timestamp": entry["timestamp"],
                        "broker_order_id": entry["broker_order_id"],
                    }
                )
    lots.sort(
        key=lambda item: (
            item["timestamp"] is None,
            item["timestamp"] or datetime.min.replace(tzinfo=timezone.utc),
            item["signal_id"],
        )
    )
    return lots


def get_account_net_filled_qty_by_deployment(account_id: str, symbol: str) -> dict[str, float]:
    """Every deployment's signed net filled quantity for ``symbol`` on one account.

    The ledger of each deployment whose ``account_id`` is ``account_id``, whatever
    its status (a stopped deployment's holdings are still at the broker), as in
    :func:`get_live_deployment_net_filled_qty`. Deployments without fills for the
    symbol are absent. An exit compares the sum with the broker position before
    trusting any one deployment's share of it (#121).

    Fails closed on a stored action other than buy/sell.
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account_id or not normalized_symbol:
        raise ValueError("An account id and a symbol are required for the account ledger")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(
                LiveSignalModel.deployment_id,
                LiveSignalModel.action,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveExecutionModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .join(
                LiveDeploymentModel,
                col(LiveDeploymentModel.id) == col(LiveSignalModel.deployment_id),
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveSignalModel.deployment_id, LiveSignalModel.action)
        ).all()
    ledgers: dict[str, float] = {}
    for deployment_id, action, filled in rows:
        normalized_action = str(action or "").strip().lower()
        quantity = float(filled or 0.0)
        if normalized_action == "buy":
            signed = quantity
        elif normalized_action == "sell":
            signed = -quantity
        else:
            raise ValueError(
                f"Live signal action {action!r} for deployment {deployment_id} "
                f"({normalized_symbol}) has no known position sign; refusing to size an exit."
            )
        key = str(deployment_id)
        ledgers[key] = ledgers.get(key, 0.0) + signed
    return ledgers


def list_live_account_filled_symbols(account_id: str) -> list[str]:
    """Symbols with at least one persisted fill on one account.

    Reconciliation compares every symbol the ledger can hold a position in, not
    only symbols that still have an unfilled order (#303).
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        raise ValueError("An account id is required for the filled-symbol ledger")
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(func.distinct(func.upper(LiveSignalModel.symbol)))
            .join(LiveExecutionModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .join(
                LiveDeploymentModel,
                col(LiveDeploymentModel.id) == col(LiveSignalModel.deployment_id),
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
        ).all()
    return sorted({str(symbol).strip().upper() for symbol in rows if str(symbol or "").strip()})


def list_live_account_order_expectations(account_id: str) -> list[dict[str, Any]]:
    """Persisted signals on one account with their broker id and fill total.

    Reconciliation uses these rows to know which broker orders the ledger still
    expects to be working and which client order ids name a signal (#303). The
    requested quantity is read from signal metadata by the caller; this function
    only returns the persisted facts.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        raise ValueError("An account id is required for order expectations")
    init_db()
    with get_session() as session:
        return live_account_order_expectation_rows(session, normalized_account_id)


def live_account_order_expectation_rows(
    session: Session, account_id: str
) -> list[dict[str, Any]]:
    """``list_live_account_order_expectations`` inside the caller's transaction."""
    rows = session.exec(
        select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
            col(LiveSignalModel.id),
            col(LiveSignalModel.deployment_id),
            col(LiveSignalModel.symbol),
            col(LiveSignalModel.action),
            col(LiveSignalModel.broker_order_id),
            col(LiveSignalModel.metadata_json),
            col(LiveSignalModel.timestamp),
            func.coalesce(func.sum(col(LiveExecutionModel.filled_qty)), 0.0),
        )
        .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
        .outerjoin(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
        .where(LiveDeploymentModel.account_id == account_id)
        .group_by(
            LiveSignalModel.id,
            LiveSignalModel.deployment_id,
            LiveSignalModel.symbol,
            LiveSignalModel.action,
            LiveSignalModel.broker_order_id,
            LiveSignalModel.metadata_json,
            LiveSignalModel.timestamp,
        )
    ).all()
    return [
        {
            "signal_id": str(signal_id),
            "deployment_id": str(deployment_id),
            "symbol": str(symbol or "").strip().upper(),
            "action": str(action or "").strip().lower(),
            "broker_order_id": str(broker_order_id or "").strip(),
            # A stored non-object metadata value must not raise here: the
            # reconciliation loop treats a comparison failure as an
            # unreadable pass, and an unreadable *requested qty* already
            # fails closed (the order stays expected). Normalise instead.
            "metadata": dict(metadata_json) if isinstance(metadata_json, dict) else {},
            "timestamp": timestamp,
            "filled_qty": float(filled_qty or 0.0),
        }
        for (
            signal_id,
            deployment_id,
            symbol,
            action,
            broker_order_id,
            metadata_json,
            timestamp,
            filled_qty,
        ) in rows
    ]


#: A filled quantity this close to the requested one counts as fully filled.
_EXIT_FILL_TOLERANCE = 1e-9


def list_live_deployment_unfilled_exit_orders(
    deployment_id: str, symbol: str
) -> list[dict[str, Any]]:
    """This deployment's exit orders for ``symbol`` not known to be fully filled.

    An exit order is a persisted signal whose metadata carries
    ``risk_sizing_mode == "exit_only"``. It is listed unless its persisted fills
    reach the quantity it asked for; one without a readable requested quantity
    is listed too, because it cannot be shown to be done. Whether a listed order
    is still *working* is the broker's to say - a cancelled or rejected one is
    listed here as well (#121).

    Each row: ``signal_id``, ``deployment_id``, ``broker_order_id`` (may be
    empty), ``requested_qty`` (``None`` when unreadable), ``filled_qty`` and
    ``action`` (``buy``/``sell``, the side the order closes).
    """
    normalized_deployment_id = str(deployment_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_deployment_id or not normalized_symbol:
        raise ValueError("A deployment id and a symbol are required for pending exits")
    return _list_unfilled_exit_orders(
        normalized_symbol, deployment_id=normalized_deployment_id
    )


def list_account_unfilled_exit_orders(
    account_id: str, symbol: str, *, exclude_deployment_id: str | None = None
) -> list[dict[str, Any]]:
    """Exit orders for ``symbol`` of every deployment on one account not known to be filled.

    Same rows and meaning as :func:`list_live_deployment_unfilled_exit_orders`,
    across all deployments whose ``account_id`` is ``account_id`` (whatever their
    status), optionally leaving out one deployment. Deployments on one account
    share a netted broker position, so an exit of one is in flight for all of
    them (#121).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account_id or not normalized_symbol:
        raise ValueError("An account id and a symbol are required for pending exits")
    return _list_unfilled_exit_orders(
        normalized_symbol,
        account_id=normalized_account_id,
        exclude_deployment_id=str(exclude_deployment_id or "").strip() or None,
    )


def _list_unfilled_exit_orders(
    normalized_symbol: str,
    *,
    deployment_id: str | None = None,
    account_id: str | None = None,
    exclude_deployment_id: str | None = None,
) -> list[dict[str, Any]]:
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_ONLY_RISK_SIZING_MODE

    init_db()
    with get_session() as session:
        # Two queries rather than one grouped join: grouping by a JSON column is
        # not portable across database dialects.
        signal_query = (
            select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
                col(LiveSignalModel.id),
                col(LiveSignalModel.deployment_id),
                col(LiveSignalModel.broker_order_id),
                col(LiveSignalModel.metadata_json),
                col(LiveSignalModel.action),
            )
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
        )
        fill_query = (
            select(
                LiveExecutionModel.signal_id,
                func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
            )
            .join(LiveSignalModel, col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id))
            .where(func.upper(LiveSignalModel.symbol) == normalized_symbol)
            .group_by(LiveExecutionModel.signal_id)
        )
        if deployment_id is not None:
            signal_query = signal_query.where(LiveSignalModel.deployment_id == deployment_id)
            fill_query = fill_query.where(LiveSignalModel.deployment_id == deployment_id)
        if account_id is not None:
            signal_query = signal_query.join(
                LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id
            ).where(LiveDeploymentModel.account_id == account_id)
            fill_query = fill_query.join(
                LiveDeploymentModel,
                col(LiveDeploymentModel.id) == col(LiveSignalModel.deployment_id),
            ).where(LiveDeploymentModel.account_id == account_id)
        if exclude_deployment_id is not None:
            signal_query = signal_query.where(
                LiveSignalModel.deployment_id != exclude_deployment_id
            )
            fill_query = fill_query.where(LiveSignalModel.deployment_id != exclude_deployment_id)
        signals = session.exec(signal_query).all()
        fills = dict(session.exec(fill_query).all())
    pending: list[dict[str, Any]] = []
    for signal_id, signal_deployment_id, broker_order_id, metadata, action in signals:
        metadata = metadata if isinstance(metadata, dict) else {}
        if str(metadata.get("risk_sizing_mode") or "") != EXIT_ONLY_RISK_SIZING_MODE:
            continue
        filled_qty = float(fills.get(signal_id) or 0.0)
        requested_qty = _requested_signal_qty(metadata)
        if requested_qty is not None and filled_qty >= requested_qty - _EXIT_FILL_TOLERANCE:
            continue
        pending.append(
            {
                "signal_id": str(signal_id),
                "deployment_id": str(signal_deployment_id),
                "broker_order_id": str(broker_order_id or ""),
                "requested_qty": requested_qty,
                "filled_qty": filled_qty,
                "action": str(action or "").strip().lower(),
                # ``exit_target_signal_id`` (#382) lets the in-flight guard
                # tell a per-lot exit of one position from a close of another.
                "metadata": metadata,
            }
        )
    return pending


def _exit_reprotection_qualifying_statement(
    account_id: str,
    *,
    symbol: str | None = None,
    exclude_signal_id: str | None = None,
):
    """SELECT of qualifying ``exit_reprotection`` marker rows (shared filters).

    A row qualifies when it is an exit-only, exit-intent signal of the account
    whose metadata carries an ``exit_reprotection`` object - the same rules the
    Python post-filter applies, expressed in SQL so per-symbol newest-row
    selection and superseded-marker clearing cannot be starved by a page of
    newer markers on one symbol (#350 review).
    """
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import (
        EXIT_ONLY_RISK_SIZING_MODE,
        EXIT_REPROTECTION_METADATA_KEY,
    )
    from live_runner.exit_signals import SIGNAL_INTENT_EXIT, SIGNAL_INTENT_KEY

    marker_path = f"$.{EXIT_REPROTECTION_METADATA_KEY}"
    statement = (
        select(LiveSignalModel)
        .join(
            LiveDeploymentModel,
            col(LiveDeploymentModel.id) == col(LiveSignalModel.deployment_id),
        )
        .where(LiveDeploymentModel.account_id == account_id)
        .where(
            func.json_extract(
                LiveSignalModel.metadata_json, marker_path
            ).is_not(None)
        )
        .where(
            func.json_type(LiveSignalModel.metadata_json, marker_path) == "object"
        )
        .where(
            func.json_extract(
                LiveSignalModel.metadata_json, "$.risk_sizing_mode"
            )
            == EXIT_ONLY_RISK_SIZING_MODE
        )
        .where(
            func.json_extract(
                LiveSignalModel.metadata_json, f"$.{SIGNAL_INTENT_KEY}"
            )
            == SIGNAL_INTENT_EXIT
        )
    )
    if symbol is not None:
        statement = statement.where(
            func.upper(func.trim(LiveSignalModel.symbol)) == symbol.strip().upper()
        )
    if exclude_signal_id is not None:
        statement = statement.where(LiveSignalModel.id != exclude_signal_id)
    return statement


def list_pending_exit_reprotections(
    account_id: str, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """Newest ``exit_reprotection`` marker per symbol for an account.

    The marker is written by the Alpaca adapter when an exit had to release
    bracket protection before submitting (#145): if the process died between
    the release and the re-place, the remainder may be unprotected and the
    marker records the levels to restore. Only signals that are themselves
    exit-only qualify - a forged marker on an entry signal is inert.

    Selection is newest-per-symbol in SQL (``ROW_NUMBER`` over
    ``timestamp DESC, id DESC``), not a global page: a symbol with many
    partial exits can no longer push every other symbol's crash-recovery
    marker off the result (#350 review). Each row carries ``signal_id``,
    ``symbol``, ``deployment_id``, ``timestamp``, ``broker_order_id`` and
    ``marker`` (the recorded dict), newest first.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return []
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_REPROTECTION_METADATA_KEY

    init_db()
    qualifying = _exit_reprotection_qualifying_statement(normalized_account_id).subquery()
    ranked = (
        select(
            qualifying.c.id.label("row_id"),
            func.row_number()
            .over(
                partition_by=func.upper(func.trim(qualifying.c.symbol)),
                order_by=[
                    qualifying.c.timestamp.desc(),
                    qualifying.c.id.desc(),
                ],
            )
            .label("symbol_rank"),
        )
        .select_from(qualifying)
        .subquery()
    )
    statement = (
        select(LiveSignalModel)
        .where(
            col(LiveSignalModel.id).in_(
                select(ranked.c.row_id).where(ranked.c.symbol_rank == 1)
            )
        )
        .order_by(col(LiveSignalModel.timestamp).desc(), col(LiveSignalModel.id).desc())
    )
    with get_session() as session:
        rows = session.exec(statement).all()
    pending: list[dict[str, Any]] = []
    for row in rows:
        metadata = dict(row.metadata_json or {})
        recorded = metadata.get(EXIT_REPROTECTION_METADATA_KEY)
        if not isinstance(recorded, dict):
            continue
        pending.append(
            {
                "signal_id": str(row.id),
                "symbol": str(row.symbol or "").strip().upper(),
                "deployment_id": str(row.deployment_id),
                "timestamp": row.timestamp,
                "broker_order_id": str(row.broker_order_id or ""),
                "marker": dict(recorded),
            }
        )
    if limit is not None:
        pending = pending[: max(int(limit), 1)]
    return pending


def clear_superseded_exit_reprotection_markers(
    account_id: str, symbol: str, *, keep_signal_id: str
) -> int:
    """Clear ``exit_reprotection`` markers on a symbol's older exit rows.

    ``list_pending_exit_reprotections`` replays only the newest marker per
    symbol, so markers an older exit left behind are never replayed; once the
    newest marker for the symbol is resolved they are spent weight that would
    otherwise linger forever (#350 review). Returns the number cleared.
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_keep = str(keep_signal_id or "").strip()
    if not normalized_account_id or not normalized_symbol or not normalized_keep:
        return 0
    init_db()
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_REPROTECTION_METADATA_KEY

    statement = _exit_reprotection_qualifying_statement(
        normalized_account_id,
        symbol=normalized_symbol,
        exclude_signal_id=normalized_keep,
    )
    with get_session() as session:
        rows = session.exec(statement).all()
        signal_ids = [str(row.id) for row in rows]
    cleared = 0
    for signal_id in signal_ids:
        if clear_live_signal_metadata_key(signal_id, EXIT_REPROTECTION_METADATA_KEY):
            cleared += 1
    return cleared


def earliest_live_signal_timestamp(
    account_id: str, symbols: set[str] | list[str] | tuple[str, ...]
) -> datetime | None:
    """Earliest signal timestamp for ``symbols`` on ``account_id``.

    Used as the ``after`` lower bound for ``status=all`` order scans: every
    order the scan could still need was submitted at or after the first
    signal that could have produced it, so history older than that cannot
    hold a relevant order (#350 review). ``None`` when the account has no
    signals for those symbols (the caller then scans unbounded, still under
    the page cap).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbols = {
        str(symbol or "").strip().upper() for symbol in (symbols or ())
    }
    normalized_symbols.discard("")
    if not normalized_account_id or not normalized_symbols:
        return None
    init_db()
    statement = (
        select(func.min(LiveSignalModel.timestamp))
        .join(
            LiveDeploymentModel,
            col(LiveDeploymentModel.id) == col(LiveSignalModel.deployment_id),
        )
        .where(LiveDeploymentModel.account_id == normalized_account_id)
        .where(
            func.upper(func.trim(LiveSignalModel.symbol)).in_(normalized_symbols)
        )
    )
    with get_session() as session:
        earliest = session.exec(statement).one()
    if earliest is not None and earliest.tzinfo is None:
        earliest = earliest.replace(tzinfo=timezone.utc)
    return earliest


def _open_lot_earliest_entry_for_deployment(
    session: Any,
    deployment_id: str,
    normalized_symbols: set[str],
) -> datetime | None:
    """Earliest open-lot entry timestamp for one deployment's ``symbols``.

    Same lot attribution as :func:`list_live_deployment_open_position_lots`;
    see :func:`earliest_live_open_lot_entry_timestamp` for the contract.
    """
    signal_rows = session.exec(
        select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
            col(LiveSignalModel.id),
            col(LiveSignalModel.symbol),
            col(LiveSignalModel.timestamp),
            col(LiveSignalModel.action),
            col(LiveSignalModel.broker_order_id),
            col(LiveSignalModel.source),
            col(LiveSignalModel.metadata_json),
        )
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(
            func.upper(func.trim(LiveSignalModel.symbol)).in_(normalized_symbols)
        )
    ).all()
    if not signal_rows:
        return None
    fill_rows = session.exec(
        select(
            LiveExecutionModel.signal_id,
            func.coalesce(func.sum(LiveExecutionModel.filled_qty), 0.0),
        )
        .join(
            LiveSignalModel,
            col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id),
        )
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(
            func.upper(func.trim(LiveSignalModel.symbol)).in_(normalized_symbols)
        )
        .group_by(LiveExecutionModel.signal_id)
    ).all()
    filled_by_signal = {
        str(signal_id): float(filled or 0.0)
        for signal_id, filled in fill_rows
    }
    by_symbol: dict[str, list[tuple[Any, ...]]] = {}
    for row in signal_rows:
        symbol_key = str(row[1] or "").strip().upper()
        if symbol_key in normalized_symbols:
            by_symbol.setdefault(symbol_key, []).append(row)
    earliest: datetime | None = None
    for symbol_rows in by_symbol.values():
        for entry in _position_lot_entries(symbol_rows, filled_by_signal):
            if entry["residual_qty"] <= _EXIT_FILL_TOLERANCE:
                continue
            timestamp = entry["timestamp"]
            if timestamp is None:
                continue
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            if earliest is None or timestamp < earliest:
                earliest = timestamp
    return earliest


def earliest_live_open_lot_entry_timestamp(
    account_id: str, symbols: set[str] | list[str] | tuple[str, ...]
) -> datetime | None:
    """Earliest entry timestamp among the account's still-open position lots.

    The ``after`` bound for ``status=all`` held-leg scans (#350 review): a
    held bracket leg can only belong to an entry whose residual filled
    quantity is still open, so history older than the oldest such entry
    cannot hold a relevant order - and unlike
    :func:`earliest_live_signal_timestamp` the bound ADVANCES as rounds
    close. Uses the same lot attribution as
    :func:`list_live_deployment_open_position_lots`, so the bound can never
    exclude a lot that function would still report open. ``None`` when no
    deployment on the account holds an open lot for ``symbols`` (the caller
    falls back to the all-signals bound, the fail-closed direction).
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_symbols = {
        str(symbol or "").strip().upper() for symbol in (symbols or ())
    }
    normalized_symbols.discard("")
    if not normalized_account_id or not normalized_symbols:
        return None
    init_db()
    earliest: datetime | None = None
    with get_session() as session:
        deployment_ids = [
            str(row)
            for row in session.exec(
                select(LiveDeploymentModel.id).where(
                    LiveDeploymentModel.account_id == normalized_account_id
                )
            ).all()
        ]
        for deployment_id in deployment_ids:
            candidate = _open_lot_earliest_entry_for_deployment(
                session, deployment_id, normalized_symbols
            )
            if candidate is not None and (earliest is None or candidate < earliest):
                earliest = candidate
    return earliest


def clear_live_signal_metadata_key(signal_id: str, key: str) -> bool:
    """Remove one key from a signal's persisted metadata (best-effort cleanup)."""
    normalized_signal_id = str(signal_id or "").strip()
    normalized_key = str(key or "").strip()
    if not normalized_signal_id or not normalized_key:
        return False
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return False
        metadata = dict(record.metadata_json or {})
        if normalized_key not in metadata:
            return True
        del metadata[normalized_key]
        record.metadata_json = metadata
        session.add(record)
        session.commit()
    return True


def update_exit_reprotection_marker(
    signal_id: str, changes: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Merge ``changes`` into a signal's ``exit_reprotection`` marker (#770).

    A ``None`` value removes its key. Returns the stored marker, or ``None`` when the
    signal carries no marker (any more): a spent marker is never brought back.
    """
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_REPROTECTION_METADATA_KEY

    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        metadata = dict(record.metadata_json or {})
        stored = metadata.get(EXIT_REPROTECTION_METADATA_KEY)
        if not isinstance(stored, dict):
            return None
        marker = {key: value for key, value in stored.items() if key not in changes}
        marker.update({key: value for key, value in changes.items() if value is not None})
        metadata[EXIT_REPROTECTION_METADATA_KEY] = marker
        record.metadata_json = metadata
        session.add(record)
        session.commit()
    return marker


def stamp_live_pending_entry_ended(signal_id: str, ended_at: datetime) -> bool:
    """Record that the broker reported a pending entry's order as over (#579).

    The first stamp wins. Returns whether the row carries one afterwards.
    """
    from live_runner.pending_entries import PENDING_ENTRY_ENDED_AT_KEY

    return _stamp_live_signal_metadata_once(
        signal_id, PENDING_ENTRY_ENDED_AT_KEY, ended_at
    )


def stamp_live_pending_entry_late_fill_alerted(
    signal_id: str, alerted_at: datetime
) -> bool:
    """Record that a pending entry's late fill was alerted (#580); first stamp wins."""
    from live_runner.pending_entries import PENDING_ENTRY_LATE_FILL_ALERTED_AT_KEY

    return _stamp_live_signal_metadata_once(
        signal_id, PENDING_ENTRY_LATE_FILL_ALERTED_AT_KEY, alerted_at
    )


def _stamp_live_signal_metadata_once(signal_id: str, key: str, moment: datetime) -> bool:
    """Write ``moment`` under ``key`` unless the row has one. ``False``: no such row."""
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, str(signal_id or "").strip())
        if record is None:
            return False
        metadata = dict(record.metadata_json or {})
        if key not in metadata:
            metadata[key] = moment.isoformat()
            record.metadata_json = metadata
            session.add(record)
            session.commit()
    return True


@dataclass(frozen=True)
class LiveReconciledEntryFill:
    """A signal and the latest of its fills that Alpaca reconciliation booked (#580).

    ``last_reconciled_fill_at`` is ``None`` when every booked fill came from the
    trade stream. The broker states no time per recovered fill, so it is the
    order's fill time, or its last change when it had none.
    """

    deployment_id: str
    symbol: str
    metadata: dict[str, Any]
    last_reconciled_fill_at: datetime | None


def get_live_reconciled_entry_fill(signal_id: str) -> LiveReconciledEntryFill | None:
    """The signal's :class:`LiveReconciledEntryFill`, or ``None`` when unknown."""
    normalized_signal_id = str(signal_id or "").strip()
    init_db()
    with get_session() as session:
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        # The key ``AlpacaLiveAdapter._reconcile_signal_fill`` books under.
        booked_at = session.exec(
            select(func.max(LiveExecutionModel.timestamp))
            .where(LiveExecutionModel.signal_id == normalized_signal_id)
            .where(col(LiveExecutionModel.dedupe_key).like("alpaca:order:%:reconciled:%"))
        ).one()
        entry = LiveReconciledEntryFill(
            deployment_id=str(record.deployment_id),
            symbol=str(record.symbol),
            metadata=dict(record.metadata_json or {}),
            last_reconciled_fill_at=(
                booked_at.replace(tzinfo=timezone.utc)
                if booked_at is not None and booked_at.tzinfo is None
                else booked_at
            ),
        )
    return entry


def set_live_signal_broker_order_id(
    signal_id: str,
    broker_order_id: str,
    *,
    submitted_at: datetime | None = None,
    acknowledged_at: datetime | None = None,
) -> bool:
    """Persist the broker order id on a signal right after submission (crash recovery).

    ``submitted_at``/``acknowledged_at`` are the #134 order-timing stamps: the
    adapters capture them around the broker submit call and pass them here so
    the signal row records when the request left and when the broker answered,
    in the same write that records the order id. ``None`` leaves the stored
    value alone, so a recovery re-persist never erases a known time.
    """
    normalized_signal_id = str(signal_id or "").strip()
    normalized_order_id = str(broker_order_id or "").strip()
    if not normalized_signal_id or not normalized_order_id:
        return False
    submitted_utc = _lift_optional_datetime(submitted_at) if submitted_at is not None else None
    ack_utc = _lift_optional_datetime(acknowledged_at) if acknowledged_at is not None else None
    init_db()
    with get_session() as session:
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return False
        existing_order_id = str(record.broker_order_id or "").strip()
        if existing_order_id and existing_order_id != normalized_order_id:
            return False
        if existing_order_id == normalized_order_id and submitted_utc is None and ack_utc is None:
            return True
        record.broker_order_id = normalized_order_id
        metadata = dict(record.metadata_json or {})
        metadata["broker_order_id"] = normalized_order_id
        if submitted_utc is not None:
            record.order_submitted_at = submitted_utc
            metadata["order_submitted_at"] = submitted_utc.isoformat()
        if ack_utc is not None:
            record.broker_ack_at = ack_utc
            metadata["broker_ack_at"] = ack_utc.isoformat()
        record.metadata_json = metadata
        session.add(record)
        session.commit()
    return True


def get_live_signal_broker_order_id(signal_id: str) -> str | None:
    """Return the persisted broker order id for a signal, if any (crash recovery)."""
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        broker_order_id = str(record.broker_order_id or "").strip()
    return broker_order_id or None


def get_live_signal_metadata(signal_id: str) -> dict[str, Any] | None:
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        metadata = dict(record.metadata_json or {})
    return metadata


#: Page size for the newest-first scan in
#: :func:`find_latest_filled_live_entry_signals`. The entry signal of an open
#: position is normally the newest or second-newest filled signal of its symbol.
_ENTRY_SIGNAL_SCAN_PAGE_SIZE = 25


def is_exit_only_signal_metadata(metadata: Mapping[str, Any]) -> bool:
    """Whether signal metadata marks a ledger-reducing (exit-only) signal.

    This is THE exit predicate: ``_position_lot_entries`` and the open-entry
    counts treat exactly these signals as closes, so any other consumer that
    needs "would the ledger count this fill as reducing" - the cTrader
    close-fill attribution and the close-attribution repair script - must use
    this same test or the two sides can disagree about which side of the
    ledger a fill lands on.
    """
    # Lazy: keeps shared/ free of an import-time dependency on live_runner.
    from live_runner.base_adapter import EXIT_ONLY_RISK_SIZING_MODE

    exit_only = metadata.get("exit_only")
    if isinstance(exit_only, str):
        # JSON metadata can carry "false" as a string, which bool() would
        # count as an exit; normalise against the same truthy tokens the
        # rest of the codebase accepts for boolean config.
        exit_only = exit_only.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(exit_only) or (
        # EXIT_ONLY_RISK_SIZING_MODE is the single source of this literal:
        # every caller shares this predicate, so the constant's value is the
        # contract - renaming it is a deliberate, repo-wide change.
        str(metadata.get("risk_sizing_mode") or "").strip().lower()
        == EXIT_ONLY_RISK_SIZING_MODE
    )


def find_latest_filled_live_entry_signals(
    deployment_ids: list[str],
    symbols: list[str],
) -> dict[str, dict[str, Any]]:
    """Newest filled *entry* signal per symbol among the given deployments.

    This is the persisted half of live trailing-stop state (issue #167): the
    signal that opened a broker position carries the trailing config
    (``metadata["trailing_sl_config"]``) the position must be trailed with, so
    a restarted daemon recovers it from here instead of from process memory.

    - Only signals with at least one persisted fill count: a later signal that
      was refused or never filled must not displace the one whose position is
      actually open.
    - Exit-only signals are skipped: a partial close must not end the trail of
      the remaining position. Whether a position is still open is the broker's
      truth and is checked by the caller.

    Returns ``{SYMBOL: {signal_id, deployment_id, symbol, action, timestamp,
    metadata}}`` (symbol upper-cased, timestamp tz-aware UTC). Symbols without
    a filled entry signal are absent.
    """
    normalized_ids = sorted({str(item).strip() for item in deployment_ids if str(item).strip()})
    normalized_symbols = sorted(
        {str(item).strip().upper() for item in symbols if str(item).strip()}
    )
    if not normalized_ids or not normalized_symbols:
        return {}

    init_db()
    found: dict[str, dict[str, Any]] = {}
    with get_session() as session:
        for symbol in normalized_symbols:
            entry = _newest_filled_entry_signal(session, normalized_ids, symbol)
            if entry is not None:
                found[symbol] = entry
    return found


def _newest_filled_entry_signal(
    session: Any, deployment_ids: list[str], symbol: str
) -> dict[str, Any] | None:
    has_fill = (
        select(LiveExecutionModel.id)
        .where(LiveExecutionModel.signal_id == LiveSignalModel.id)
        .where(LiveExecutionModel.filled_qty > 0)
        .exists()
    )
    statement = (
        select(LiveSignalModel)
        .where(col(LiveSignalModel.deployment_id).in_(deployment_ids))
        .where(func.upper(LiveSignalModel.symbol) == symbol)
        .where(has_fill)
        # #144: a broker-side close is a bookkeeping row for the parent entry, not an entry.
        # It carries the newest fill on the symbol, so without this a trailing stop would read
        # it as the entry and see a sell against a long, dropping the trail for the symbol.
        .where(
            or_(
                col(LiveSignalModel.source).is_(None),
                col(LiveSignalModel.source) != BROKER_CLOSE_SIGNAL_SOURCE,
            )
        )
        .order_by(col(LiveSignalModel.timestamp).desc(), col(LiveSignalModel.id).desc())
    )
    offset = 0
    while True:
        rows = session.exec(statement.offset(offset).limit(_ENTRY_SIGNAL_SCAN_PAGE_SIZE)).all()
        for row in rows:
            metadata = dict(row.metadata_json or {})
            if is_exit_only_signal_metadata(metadata):
                continue
            timestamp = row.timestamp
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return {
                "signal_id": str(row.id),
                "deployment_id": str(row.deployment_id),
                "symbol": symbol,
                "action": str(row.action or "").strip().lower(),
                "timestamp": timestamp.astimezone(timezone.utc),
                "metadata": metadata,
            }
        if not rows:
            return None
        offset += len(rows)


def list_live_signal_broker_order_conflicts(limit: int | None = 200) -> list[dict[str, Any]]:
    """Signals whose duplicate delivery carried a different broker order id.

    Each row is a potentially untracked broker order: ``conflicting_broker_order_ids``
    should be checked against the broker's open orders and positions.

    ``limit=None`` reads every conflicted signal. It is for the reads that must not
    silently truncate the truth - the halt enforcement and the health read - and it
    costs no extra work: the scan behind this is a full table scan either way, so the
    cap only bounds the rows that come back, not the query.
    """
    init_db()
    # Filter and cap in SQL so only conflicted rows are returned (the scan itself is still a
    # full table scan; there is no index on the JSON key). The two-argument form of
    # json_array_length reads the key inside the stored document: it is 0 for any non-array
    # value (a string, number or object under the key) and NULL when the key is absent, so
    # only signals holding a non-empty list pass. Unwrapping the value first with
    # json_extract would hand a stored string to json_array_length as JSON text and raise
    # "malformed JSON" for the whole query.
    conflict_count = func.json_array_length(
        LiveSignalModel.metadata_json, f"$.{BROKER_ORDER_CONFLICTS_KEY}"
    )
    statement = (
        select(LiveSignalModel)
        .where(conflict_count > 0)
        .order_by(col(LiveSignalModel.timestamp).desc())
    )
    if limit is not None:
        statement = statement.limit(max(1, int(limit)))
    with get_session() as session:
        rows = session.exec(statement).all()
    conflicts: list[dict[str, Any]] = []
    for row in rows:
        ids = _conflicting_broker_order_ids(row.metadata_json or {})
        if not ids:
            continue
        conflicts.append(
            {
                "signal_id": str(row.id),
                "deployment_id": str(row.deployment_id),
                "symbol": row.symbol,
                "broker_order_id": row.broker_order_id,
                "conflicting_broker_order_ids": ids,
            }
        )
    return conflicts


def conflicting_broker_order_ids_of_deployment(
    session: Session, deployment_id: str
) -> tuple[str, ...]:
    """One deployment's unresolved conflicting broker order ids, sorted.

    Reads in the caller's transaction, so a write that depends on the answer can hold
    the write lock around both.
    """
    metadata_rows = session.exec(
        select(LiveSignalModel.metadata_json)
        .where(LiveSignalModel.deployment_id == deployment_id)
        .where(
            func.json_array_length(
                LiveSignalModel.metadata_json, f"$.{BROKER_ORDER_CONFLICTS_KEY}"
            )
            > 0
        )
    ).all()
    return tuple(
        sorted(
            {
                conflicting_id
                for metadata in metadata_rows
                for conflicting_id in _conflicting_broker_order_ids(metadata or {})
            }
        )
    )


def resolve_live_signal_broker_order_conflicts(signal_id: str) -> list[str]:
    """Clear the recorded conflicting broker order ids for one signal.

    The way out of a conflict halt (#126): while a conflict stays recorded the daemon
    keeps the deployment paused, so a resolution cannot be a status write and nothing
    else. This removes the key from the signal's metadata and returns the ids it
    removed. A malformed value stored under the key (not a list) is removed too: it
    keeps the signal in every conflict listing, and nothing can be reconciled against
    a spelling the ledger refuses to read.

    The caller is an explicit operator action - the viewer's resolve endpoint, which
    requires a confirmation naming the deployment and audits the call. It is not
    reachable from a signal payload: :meth:`LiveSignalModel.from_live_signal` drops a
    producer-supplied conflict list, and nothing else writes this key.

    Returns ``[]`` for an unknown signal or one with no recorded conflict, so a caller
    can tell "nothing to resolve" from "resolved" without reading the row.

    A duplicate that lands *after* this commit still re-records the conflict, and the
    daemon re-pauses the deployment at the next tick. That is the fail-closed direction
    and the operator sees it in the same health read; a duplicate that commits *before*
    this read is the one the write lock covers, because it has to be seen rather than
    clobbered.
    """
    normalized = str(signal_id or "").strip()
    if not normalized:
        return []
    init_db()
    with get_session() as session:
        # Take the write lock before reading, exactly like the conflict ledger's own
        # read-modify-write does. Without it a duplicate committing between this read
        # and this write would be clobbered by a stale copy of the metadata: the operator
        # would be told the conflict was resolved and the recording that replaced it
        # would have vanished with no record anywhere.
        session.connection().exec_driver_sql(_SQLITE_BEGIN_IMMEDIATE)
        record = session.get(LiveSignalModel, normalized)
        if record is None:
            return []
        metadata = dict(record.metadata_json or {})
        removed = _conflicting_broker_order_ids(metadata)
        if not removed and BROKER_ORDER_CONFLICTS_KEY not in metadata:
            return []
        metadata.pop(BROKER_ORDER_CONFLICTS_KEY, None)
        record.metadata_json = metadata
        session.add(record)
        session.commit()
    return removed


def deployments_with_broker_order_conflicts(
    limit: int | None = 200,
) -> dict[str, list[dict[str, Any]]]:
    """Unresolved broker order id conflicts, grouped by deployment id.

    The read behind the halt: the daemon's conflict enforcement re-pauses every
    deployment that still carries an unresolved conflict, and the viewer reports them
    to operators. One query for the whole fleet, so neither side scans signals per
    deployment. Both callers are periodic (a 60 s service-sync tick and an HTTP
    request), so the cost to remember is the one already documented on
    ``list_live_signal_broker_order_conflicts``: the scan behind this has no index for
    the JSON key.

    ``limit=None`` reads the whole ledger. The enforcement uses it on purpose: a cap
    that silently dropped an older conflict would leave a deployment the resolution
    cannot clear and the halt never re-asserts, and that truncation would be invisible
    in the response. Bounded callers (an HTTP payload) keep an explicit limit and say
    so, rather than inheriting a default nobody asked for.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for conflict in list_live_signal_broker_order_conflicts(limit=limit):
        grouped.setdefault(str(conflict["deployment_id"]), []).append(conflict)
    return grouped


def get_live_signal_timestamp(signal_id: str) -> datetime | None:
    """Return the persisted signal timestamp used for bounded broker recovery."""
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        record = session.get(LiveSignalModel, normalized_signal_id)
        if record is None:
            return None
        timestamp = record.timestamp
    if timestamp is None:
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def find_live_signal_ids_by_broker_order_id(
    account_id: str, broker_order_id: str
) -> list[str]:
    """All signal ids owning this broker order id on the account, newest first.

    ``broker_order_id`` is indexed but not unique, so several rows on one
    account can share an id (a recovered duplicate, a broker-side id reuse).
    Callers that must distinguish "one owner" from "ambiguous" need the raw
    matches - the list is deliberately uncapped so a three-way share cannot
    truncate into a false single-owner answer;
    :func:`find_live_signal_id_by_broker_order_id` is the fail-closed
    single-owner projection of this list.
    """
    normalized_account_id = str(account_id or "").strip()
    normalized_order_id = str(broker_order_id or "").strip()
    if not normalized_account_id or not normalized_order_id:
        return []
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(LiveSignalModel)
            .join(
                LiveDeploymentModel,
                col(LiveSignalModel.deployment_id) == col(LiveDeploymentModel.id),
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .where(LiveSignalModel.broker_order_id == normalized_order_id)
            .order_by(col(LiveSignalModel.timestamp).desc())
        ).all()
    return [str(row.id) for row in rows]


def find_live_signal_id_by_broker_order_id(
    account_id: str, broker_order_id: str
) -> str | None:
    """The signal owning this broker order id, or ``None`` when unknown.

    Picking the newest of several matches would attribute a fill to a
    possibly-wrong signal, so an ambiguous match fails closed to ``None`` -
    callers then take their unresolved/flagged path instead of mis-booking
    the fill.
    """
    owner_ids = find_live_signal_ids_by_broker_order_id(account_id, broker_order_id)
    return owner_ids[0] if len(owner_ids) == 1 else None


def get_live_signal_reconciliation_cursor(signal_id: str) -> tuple[datetime, str] | None:
    normalized_signal_id = str(signal_id or "").strip()
    if not normalized_signal_id:
        return None
    init_db()
    with get_session() as session:
        row = session.get(LiveSignalModel, normalized_signal_id)
    if row is None:
        return None
    return row.timestamp, str(row.id)


def list_live_signal_ids_for_reconciliation(
    account_id: str,
    limit: int = 200,
    *,
    before: tuple[datetime, str] | None = None,
) -> list[str]:
    """Persisted account signals in stable pages for fill reconciliation.

    Includes partially executed signals so broker deals missed during a disconnect
    can be backfilled. ``save_live_execution`` provides deal-level idempotency.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return []
    try:
        bounded_limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        bounded_limit = 200
    init_db()
    with get_session() as session:
        statement = (
            select(LiveSignalModel)
            .join(
                LiveDeploymentModel,
                col(LiveSignalModel.deployment_id) == col(LiveDeploymentModel.id),
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            # #144: a broker-close signal is a ledger row, not a live order: it has no broker
            # order of ours, so reconciling it is a wasted fetch of a nonexistent order.
            .where(
                or_(
                    col(LiveSignalModel.source).is_(None),
                    col(LiveSignalModel.source) != BROKER_CLOSE_SIGNAL_SOURCE,
                )
            )
        )
        if before is not None:
            cursor_timestamp, cursor_id = before
            statement = statement.where(
                or_(
                    col(LiveSignalModel.timestamp) < cursor_timestamp,
                    (
                        (col(LiveSignalModel.timestamp) == cursor_timestamp)
                        & (LiveSignalModel.id < str(cursor_id))
                    ),
                )
            )
        rows = session.exec(
            statement.order_by(
                col(LiveSignalModel.timestamp).desc(), col(LiveSignalModel.id).desc()
            ).limit(bounded_limit)
        ).all()
    return [str(row.id) for row in rows]


def list_fully_filled_live_signal_ids(account_id: str) -> set[str]:
    """Signals of the account whose own broker order is already booked in full.

    An order cannot fill beyond its requested volume, so the broker has no further deal for
    these. A signal is left out as soon as anything is unknown: no broker order id, a fill
    without a usable ``requested_qty``, or fills booked under another order id.
    """
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return set()
    init_db()
    requested = col(LiveExecutionModel.requested_qty)
    with get_session() as session:
        rows = session.exec(
            select(LiveSignalModel.id)
            .join(
                LiveDeploymentModel,
                col(LiveSignalModel.deployment_id) == col(LiveDeploymentModel.id),
            )
            .join(
                LiveExecutionModel,
                and_(
                    col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id),
                    col(LiveExecutionModel.broker_order_id)
                    == col(LiveSignalModel.broker_order_id),
                ),
            )
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .group_by(col(LiveSignalModel.id))
            .having(
                func.count(requested) == func.count(),
                func.min(requested) > 0.0,
                func.sum(col(LiveExecutionModel.filled_qty))
                >= func.max(requested) - _EXIT_FILL_TOLERANCE,
            )
        ).all()
    return {str(row) for row in rows}


def list_live_signal_ids_missing_executions(limit: int = 200) -> list[str]:
    """Signals persisted before broker submit that never received a fill record.

    Used by adapter reconciliation after a crash/restart to backfill lost fills.
    """
    try:
        bounded_limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        bounded_limit = 200
    init_db()
    with get_session() as session:
        executed_ids = select(LiveExecutionModel.signal_id)
        rows = session.exec(
            select(LiveSignalModel)
            .where(col(LiveSignalModel.id).notin_(executed_ids))
            .order_by(col(LiveSignalModel.timestamp).desc(), col(LiveSignalModel.id).desc())
            .limit(bounded_limit)
        ).all()
    return [str(row.id) for row in rows]


# ─── Deployment trading flows (loss breaker, #301) ────────────────────────────
#
# The deployment loss-breaker scope cannot read a "deployment equity" from the
# broker: positions on a netted account belong to the account, not to a
# deployment. What the platform does have is the persisted fill ledger - every
# execution knows its deployment, symbol, side, quantity, price and commission.
# From it a deployment's trading P&L (realized AND unrealized, in account
# currency once marked with the current quote and pip value) is computable:
#
#     pnl = pip_value * (cash + net_qty * price_now) - commission
#
# where ``cash`` is net cash paid (negative) or received (positive) in
# qty x price units and ``net_qty`` the signed open quantity. This section only
# aggregates the ledger; marking to market and the breaker math live in
# ``live_runner.loss_breaker``.

#: ``actual_price_observed`` verdicts a fill's price may be trusted for P&L.
#: ``derived`` is the reconcile remainder's estimate - the best available and
#: excluding it would make every deployment that ever needed a reconcile
#: unmeasurable. ``sent_bad``/``absent``/``derived_unavailable`` and a
#: non-positive price are not a price. A NULL verdict is a row written before
#: the column existed; its ``actual_price`` was still recorded, so it counts
#: when positive.
_TRUSTED_FILL_PRICE_OBSERVED = ("observed", "derived")


def get_account_deployment_trading_flows(
    account_id: str,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Per-deployment, per-symbol trading flows for one account's breaker scopes.

    Returns ``{deployment_id: {symbol: flow}}`` where ``flow`` holds:

    * ``net_qty`` - signed filled quantity (buy ``+``, sell ``-``);
    * ``cash`` - ``-sum(sign * qty * actual_price)`` in qty x price units:
      net cash paid (negative) or received (positive);
    * ``commission`` - summed per-fill commission in account currency.
      KNOWN APPROXIMATION: a NULL commission is summed as 0. Alpaca crypto
      fees stay NULL until the CFEE backfill lands (about two days), so a
      crypto deployment's P&L is overstated by those fees until then.
      Failing closed instead would stop crypto deployments for days after
      each fill, so the runbook documents this as accepted;
    * ``corrupt_commissions`` - fills whose stored commission is not NULL and
      not a finite non-negative number (the write guard
      ``shared.models.validate_commission_cost`` refuses those, so the row is
      corrupt: negative, infinite, or text that SQLite's ``sum()`` would read
      as 0). Any non-zero count makes the deployment's P&L unmeasurable, like
      ``unpriced_fills`` (#676);
    * ``unpriced_fills`` - fills whose ``actual_price`` cannot be trusted
      (see ``_TRUSTED_FILL_PRICE_OBSERVED``). Any non-zero count means the
      deployment's P&L cannot be computed exactly and the caller must fail
      closed rather than mark to market on a partial ledger.

    Every deployment on the account is covered whatever its status - a stopped
    deployment's ledger still describes positions at the broker. Deployments
    without fills are absent (their P&L is 0). Fails closed on a stored action
    other than buy/sell, like the quantity ledger.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        raise ValueError("An account id is required for deployment trading flows")
    trusted = or_(
        col(LiveExecutionModel.actual_price_observed).is_(None),
        col(LiveExecutionModel.actual_price_observed).in_(_TRUSTED_FILL_PRICE_OBSERVED),
    )
    priced = and_(
        col(LiveExecutionModel.actual_price) > 0,
        trusted,
    )
    unpriced = ~priced
    # SQLite orders text above every number, so the upper bound also catches
    # a text value; NaN is stored as NULL and reads as unknown.
    stored_commission = col(LiveExecutionModel.commission)
    corrupt_commission = or_(
        stored_commission < 0,
        stored_commission > sys.float_info.max,
    )
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
                col(LiveSignalModel.deployment_id),
                func.upper(col(LiveSignalModel.symbol)),
                col(LiveSignalModel.action),
                func.sum(col(LiveExecutionModel.filled_qty)),
                func.sum(col(LiveExecutionModel.filled_qty) * col(LiveExecutionModel.actual_price)),
                func.sum(func.coalesce(col(LiveExecutionModel.commission), 0.0)),
                func.sum(case((unpriced, 1), else_=0)),
                func.sum(case((corrupt_commission, 1), else_=0)),
            )
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
            .where(LiveDeploymentModel.account_id == normalized_account)
            .group_by(
                LiveSignalModel.deployment_id,
                func.upper(LiveSignalModel.symbol),
                LiveSignalModel.action,
            )
        ).all()
    flows: dict[str, dict[str, dict[str, Any]]] = {}
    for (
        deployment_id,
        symbol,
        action,
        qty,
        qty_price,
        commission,
        unpriced_count,
        corrupt_count,
    ) in rows:
        normalized_action = str(action or "").strip().lower()
        quantity = float(qty or 0.0)
        qty_at_price = float(qty_price or 0.0)
        if normalized_action == "buy":
            sign = 1.0
        elif normalized_action == "sell":
            sign = -1.0
        else:
            raise ValueError(
                f"Live signal action {action!r} for deployment {deployment_id} "
                f"({symbol}) has no known position sign; the deployment loss "
                "breaker cannot compute its P&L."
            )
        dep = flows.setdefault(str(deployment_id), {})
        flow = dep.setdefault(
            str(symbol),
            {
                "net_qty": 0.0,
                "cash": 0.0,
                "commission": 0.0,
                "unpriced_fills": 0,
                "corrupt_commissions": 0,
            },
        )
        flow["net_qty"] += sign * quantity
        flow["cash"] += -sign * qty_at_price
        flow["unpriced_fills"] += int(unpriced_count or 0)
        flow["corrupt_commissions"] += int(corrupt_count or 0)
        if flow["corrupt_commissions"]:
            # The sum is meaningless (and float() of a text sum may raise);
            # the caller fails closed on the count, never on this value.
            continue
        flow["commission"] += float(commission or 0.0)
    return flows


#: ``live_control_audit.action`` written by the operator resolution path
#: (``scripts.live_loss_breaker resolve-ledger-flag``): an operator has
#: reconciled the flagged ``account:symbol`` by hand. A flag counts as
#: UNRESOLVED only while it is newer than the latest resolution for the same
#: ``account:symbol`` - audit rows are append-only, so "resolved" can never
#: delete the flag, only supersede it.
LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION = "ledger_reconciliation_resolved"


def _ledger_flag_account_like(account_id: str) -> str:
    """The LIKE pattern matching ``<account_id>:*`` audit target ids.

    The trailing colon keeps ``acc-1`` from matching ``acc-10:SYM``.
    """
    escaped_account = (
        str(account_id).replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"{escaped_account}:%"


def _latest_audit_timestamps_by_target(
    session: Session, action: str, like_pattern: str
) -> dict[str, Any]:
    """``{target_id: max(created_at)}`` for one audit action on an account."""
    rows = session.exec(
        select(
            LiveControlAuditModel.target_id,
            func.max(LiveControlAuditModel.created_at),
        )
        .where(LiveControlAuditModel.action == action)
        .where(col(LiveControlAuditModel.target_id).like(like_pattern, escape="\\"))
        .group_by(LiveControlAuditModel.target_id)
    ).all()
    return {str(target_id): created_at for target_id, created_at in rows}


def list_unresolved_ledger_reconciliation_flags(account_id: str) -> list[str]:
    """The ``<account_id>:<SYMBOL>`` targets with an UNRESOLVED flag.

    ``flag_live_ledger_reconciliation`` (#277) writes one audit row per
    ``account:symbol`` whose broker position the persisted fill ledger cannot
    explain. A flag is unresolved while it is newer than the latest
    ``ledger_reconciliation_resolved`` row for the SAME target: the operator
    resolution command writes those, and a NEW flag after a resolution flags
    the target again. ``target_id`` is ``<account_id>:<SYMBOL>``; the LIKE
    pattern's trailing colon keeps ``acc-1`` from matching ``acc-10:SYM``.
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return []
    like_pattern = _ledger_flag_account_like(normalized_account)
    init_db()
    with get_session() as session:
        flagged = _latest_audit_timestamps_by_target(
            session, LEDGER_RECONCILIATION_AUDIT_ACTION, like_pattern
        )
        if not flagged:
            return []
        resolved = _latest_audit_timestamps_by_target(
            session, LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION, like_pattern
        )
    return sorted(
        target_id
        for target_id, flagged_at in flagged.items()
        if target_id not in resolved
        or flagged_at is None
        or resolved[target_id] is None
        or flagged_at > resolved[target_id]
    )


def account_has_ledger_reconciliation_flags(account_id: str) -> bool:
    """Whether ``account_id`` has any UNRESOLVED ledger-reconciliation flag.

    See :func:`list_unresolved_ledger_reconciliation_flags`: ANY unresolved
    row means the ledger may be missing fills and deployment P&L derived from
    it is not trustworthy.
    """
    return bool(list_unresolved_ledger_reconciliation_flags(account_id))


def list_outstanding_ledger_flag_details(
    account_id: str, symbol: str
) -> list[dict[str, Any]]:
    """``detail`` payloads of the flag rows still outstanding on one target.

    "Outstanding" means newer than the latest
    ``ledger_reconciliation_resolved`` row for the SAME ``account:symbol`` -
    exactly the set :func:`list_unresolved_ledger_reconciliation_flags`
    counts as live, but with the per-flag payloads the bot needs to decide
    whether a booking may supersede them. Empty means the target is already
    resolved (or was never flagged).
    """
    normalized_account = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account or not normalized_symbol:
        return []
    target_id = f"{normalized_account}:{normalized_symbol}"
    init_db()
    with get_session() as session:
        resolved_at = session.exec(
            select(func.max(LiveControlAuditModel.created_at)).where(
                LiveControlAuditModel.action
                == LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION,
                LiveControlAuditModel.target_id == target_id,
            )
        ).first()
        query = select(LiveControlAuditModel.detail_json).where(
            LiveControlAuditModel.action == LEDGER_RECONCILIATION_AUDIT_ACTION,
            LiveControlAuditModel.target_id == target_id,
        )
        if resolved_at is not None:
            query = query.where(LiveControlAuditModel.created_at > resolved_at)
        rows = session.exec(query).all()
    return [dict(detail) for detail in rows if isinstance(detail, dict)]


def resolve_ledger_reconciliation_flag(
    *,
    account_id: str,
    symbol: str,
    actor: str = "operator",
    note: str = "",
) -> dict[str, Any]:
    """Record the operator resolution of one ``account:symbol`` flag.

    Writes a ``ledger_reconciliation_resolved`` audit row against the same
    ``account:symbol`` target the flag used, so the flag stops counting as
    unresolved (it is newer-than-resolution that keeps it live - see
    :func:`list_unresolved_ledger_reconciliation_flags`). The flag row itself
    is never touched: the audit trail stays append-only. Never raises - the
    audit writer logs and returns its payload either way.
    """
    normalized_account = str(account_id or "").strip()
    normalized_symbol = str(symbol or "").strip().upper()
    if not normalized_account or not normalized_symbol:
        raise ValueError("resolve_ledger_reconciliation_flag requires account and symbol")
    return record_live_control_audit(
        action=LEDGER_RECONCILIATION_RESOLVED_AUDIT_ACTION,
        target_type="account_symbol",
        target_id=f"{normalized_account}:{normalized_symbol}",
        actor=actor,
        detail={
            "account_id": normalized_account,
            "symbol": normalized_symbol,
            "note": str(note or ""),
        },
    )


def list_untrusted_fill_references(
    account_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Identities of the account's fills whose price cannot be trusted.

    The counterpart of ``unpriced_fills`` in
    :func:`get_account_deployment_trading_flows` for alerting: the aggregate
    only counts them, this names them so an operator can find and repair the
    rows. Same trust rule (``_TRUSTED_FILL_PRICE_OBSERVED`` + positive price).
    """
    normalized_account = str(account_id or "").strip()
    if not normalized_account:
        return []
    trusted = or_(
        col(LiveExecutionModel.actual_price_observed).is_(None),
        col(LiveExecutionModel.actual_price_observed).in_(_TRUSTED_FILL_PRICE_OBSERVED),
    )
    priced = and_(
        col(LiveExecutionModel.actual_price) > 0,
        trusted,
    )
    init_db()
    with get_session() as session:
        rows = session.exec(
            select(  # type: ignore[call-overload]  # sqlmodel types select() up to 4 columns
                col(LiveSignalModel.deployment_id),
                col(LiveExecutionModel.id),
                func.upper(col(LiveSignalModel.symbol)),
                col(LiveSignalModel.action),
                col(LiveExecutionModel.filled_qty),
                col(LiveExecutionModel.actual_price),
                col(LiveExecutionModel.actual_price_observed),
                col(LiveExecutionModel.broker_order_id),
                col(LiveExecutionModel.timestamp),
            )
            .join(LiveExecutionModel, LiveExecutionModel.signal_id == LiveSignalModel.id)
            .join(LiveDeploymentModel, LiveDeploymentModel.id == LiveSignalModel.deployment_id)
            .where(LiveDeploymentModel.account_id == normalized_account)
            .where(~priced)
            .order_by(col(LiveExecutionModel.timestamp).desc())
            .limit(max(1, int(limit)))
        ).all()
    return [
        {
            "execution_id": str(row[1]),
            "deployment_id": str(row[0]),
            "symbol": str(row[2]),
            "action": str(row[3] or ""),
            "filled_qty": float(row[4] or 0.0),
            "actual_price": float(row[5] or 0.0),
            "actual_price_observed": row[6],
            "broker_order_id": str(row[7] or ""),
            "timestamp": row[8].isoformat() if row[8] else None,
        }
        for row in rows
    ]


class LedgerRows(list[dict[str, Any]]):
    """Fills as stored, shared by every reader while the ledger holds the same rows.

    Nobody may change the list or a row of it. ``remember`` keeps what was worked out from
    exactly these rows; it goes away with them.
    """

    def __init__(self, rows: Iterable[dict[str, Any]]) -> None:
        super().__init__(rows)
        self._results: dict[object, Any] = {}
        self._lock = threading.RLock()

    def remember[T](self, key: object, build: Callable[[], T]) -> T:
        # The lock makes requests that arrive together share one calculation.
        with self._lock:
            if key not in self._results:
                self._results[key] = build()
            return cast("T", self._results[key])


#: Sets of fills kept: per account one for the statistics and one for the lists of fills.
_KEPT_LEDGER_ROWS = 8
_LEDGER_ROWS: OrderedDict[tuple[str, bool, tuple[str, ...]], tuple[bytes, LedgerRows]] = (
    OrderedDict()
)
_LEDGER_ROWS_LOCK = threading.Lock()


def _signal_execution_rows(
    session: Session, deployment_ids: Sequence[str], *, newest_first: bool
) -> LedgerRows:
    """The fills of ``deployment_ids`` with their signals, by execution time and id.

    Every call reads all columns of the rows from the ledger. Only when one of them differs from
    the previous call are they turned into objects and serialized again, which takes most of
    the time.
    """
    order = (
        (col(LiveExecutionModel.timestamp).desc(), col(LiveExecutionModel.id).desc())
        if newest_first
        else (col(LiveExecutionModel.timestamp).asc(), col(LiveExecutionModel.id).asc())
    )
    joined = col(LiveExecutionModel.signal_id) == col(LiveSignalModel.id)
    wanted = col(LiveSignalModel.deployment_id).in_(deployment_ids)
    columns = [
        # As text: no value is parsed only to be compared.
        type_coerce(column, String).label(f"c{index}")
        for index, column in enumerate(
            (*sa_inspect(LiveSignalModel).columns, *sa_inspect(LiveExecutionModel).columns)
        )
    ]
    stored = (
        sa_select(*columns)
        .join_from(LiveSignalModel, LiveExecutionModel, joined)
        .where(wanted)
        .order_by(*order)
    )

    def read_digest() -> bytes:
        digest = hashlib.blake2b(digest_size=32)
        for part in session.execute(stored).partitions(1000):
            # Version 2 writes equal values as equal bytes, floats exactly.
            digest.update(marshal.dumps([tuple(row) for row in part], 2))
        return digest.digest()

    digest = read_digest()
    key = (str(session.connection().engine.url), newest_first, tuple(deployment_ids))
    with _LEDGER_ROWS_LOCK:
        kept = _LEDGER_ROWS.get(key)
        if kept is not None and kept[0] == digest:
            _LEDGER_ROWS.move_to_end(key)
            return kept[1]
    rows = LedgerRows(
        _serialize_live_signal_execution_rows(
            session.exec(
                select(LiveSignalModel, LiveExecutionModel)
                .join(LiveExecutionModel, joined)
                .where(wanted)
                .order_by(*order)
            ).all()
        )
    )
    if read_digest() != digest:
        # Written to in between: these rows are current, but not the ones of this digest.
        return rows
    with _LEDGER_ROWS_LOCK:
        _LEDGER_ROWS[key] = (digest, rows)
        _LEDGER_ROWS.move_to_end(key)
        while len(_LEDGER_ROWS) > _KEPT_LEDGER_ROWS:
            _LEDGER_ROWS.popitem(last=False)
    return rows


def list_live_signal_executions_for_deployments(
    deployment_ids: list[str],
) -> list[dict[str, Any]]:
    normalized_ids = sorted({item.strip() for item in deployment_ids if item and item.strip()})
    if not normalized_ids:
        return []

    init_db()
    with get_session() as session:
        return _signal_execution_rows(session, normalized_ids, newest_first=True)


def _bounded_query_limit(
    raw_limit: Any, *, default: int, maximum: int
) -> int:
    try:
        return max(1, min(int(raw_limit), maximum))
    except (TypeError, ValueError):
        return default


def _latest_executions_by_signal(
    execution_rows: Sequence[LiveExecutionModel],
) -> dict[str, LiveExecutionModel]:
    latest_execution_by_signal: dict[str, LiveExecutionModel] = {}
    for execution in execution_rows:
        signal_id = str(execution.signal_id)
        if signal_id not in latest_execution_by_signal:
            latest_execution_by_signal[signal_id] = execution
    return latest_execution_by_signal


def _live_signal_deployment_base_fields(
    signal: LiveSignalModel,
) -> dict[str, Any]:
    return {
        "signal_id": str(signal.id),
        "deployment_id": str(signal.deployment_id),
        "symbol": str(signal.symbol or ""),
        "action": str(signal.action or ""),
        "source": str(signal.source or "internal"),
        "theoretical_price": float(signal.theoretical_price or 0.0),
        "signal_timestamp": signal.timestamp,
        "signal_metadata": signal.metadata_json or {},
    }


def _live_signal_deployment_execution_fields(
    execution: LiveExecutionModel | None,
) -> dict[str, Any]:
    return {
        "execution_id": str(execution.id) if execution is not None else None,
        "execution_timestamp": (
            execution.timestamp if execution is not None else None
        ),
        "actual_price": _optional_execution_price(execution),
        "actual_price_observed": (
            execution.actual_price_observed if execution is not None else None
        ),
        "filled_qty": (
            float(execution.filled_qty or 0.0) if execution is not None else None
        ),
        # NULL stays None: an unknown fee is not a zero fee (#124).
        **_commission_fields(execution),
        "broker_order_id": (
            str(execution.broker_order_id or "") if execution is not None else None
        ),
    }


def _live_signal_deployment_payload(
    signal_rows: Sequence[LiveSignalModel],
    latest_execution_by_signal: dict[str, LiveExecutionModel],
) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for signal in signal_rows:
        execution = latest_execution_by_signal.get(str(signal.id))
        entry = _live_signal_deployment_base_fields(signal)
        entry.update(_live_signal_deployment_execution_fields(execution))
        payload.append(entry)
    return payload


def list_live_signals_for_deployments(
    deployment_ids: list[str],
    *,
    limit: int = 200,
) -> list[dict[str, Any]]:
    normalized_ids = sorted({item.strip() for item in deployment_ids if item and item.strip()})
    if not normalized_ids:
        return []

    bounded_limit = _bounded_query_limit(limit, default=200, maximum=1000)

    init_db()
    with get_session() as session:
        signal_rows = session.exec(
            select(LiveSignalModel)
            .where(col(LiveSignalModel.deployment_id).in_(normalized_ids))
            .order_by(col(LiveSignalModel.timestamp).desc(), col(LiveSignalModel.id).desc())
            .limit(bounded_limit)
        ).all()
        if not signal_rows:
            return []

        signal_ids = [str(row.id) for row in signal_rows]
        execution_rows = session.exec(
            select(LiveExecutionModel)
            .where(col(LiveExecutionModel.signal_id).in_(signal_ids))
            .order_by(col(LiveExecutionModel.timestamp).desc(), col(LiveExecutionModel.id).desc())
        ).all()

    latest_execution_by_signal = _latest_executions_by_signal(execution_rows)
    return _live_signal_deployment_payload(signal_rows, latest_execution_by_signal)


def _optional_execution_price(execution: LiveExecutionModel | None) -> float | None:
    """A row's price, or None when it is not a price (see `execution_price_is_usable`)."""
    if execution is None or not execution_price_is_usable(
        execution.actual_price, execution.actual_price_observed
    ):
        return None
    return float(execution.actual_price)


def _commission_fields(execution: LiveExecutionModel | None) -> dict[str, Any]:
    """A row's ``commission`` and ``commission_corrupt`` read fields (#124, #646).

    ``commission`` keeps NULL ("not known yet", #124) distinct from a known
    0.0. A stored value that is not a finite non-negative number - the write
    guard would refuse it, so it is corrupt - reads as ``None`` too, via
    `shared/money.py::known_commission` (the viewer's rule), instead of
    raising or being published as a fee. ``commission_corrupt`` marks that
    case, so a consumer can tell corrupt data from a fee the broker has not
    reported: the viewer counts it, and the commission back-fill refuses the
    order rather than trying to price around it.
    """
    raw = None if execution is None else execution.commission
    commission = known_commission(raw)
    return {
        "commission": commission,
        "commission_corrupt": raw is not None and commission is None,
    }


def _usable_quote_price(value: Any) -> float | None:
    """A quote-snapshot price as a usable number, or None (#134).

    Same rule as ``execution_price_is_usable`` applied to a quote side: only a
    finite, positive number counts. A missing or malformed snapshot value must
    read as "no snapshot", never as a quote at zero.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0.0 else None


def _live_slippage_decomposition(
    signal: LiveSignalModel,
    *,
    theoretical: float,
    actual: float | None,
) -> dict[str, Any]:
    """Split one fill's cost into signal delay, execution slippage and spread (#134).

    The legacy ``slippage``/``slippage_bps`` (``actual - theoretical``) mixes
    two different things: the market moving between the signal price and the
    quote at submit time (delay), and the fill landing away from that quote
    (execution). The spread is inside both. This decomposition separates them
    using the #125 quote snapshot persisted on the signal:

    * ``signal_delay_bps``: the same-side quote at submit vs the signal's
      theoretical price, in basis points of the theoretical price.
    * ``execution_slippage_bps``: the fill price vs that same-side quote.
    * ``spread_bps``: ``(ask - bid) / mid`` at submit - the quote width, a
      separate measure that is *not* additive to the other two.

    All three are **adverse-positive**: a positive value is a cost, for buys
    and sells alike (for a sell the direction is applied). Only
    ``signal_delay_bps + execution_slippage_bps`` reconstructs the
    adverse-positive total cost - ``slippage_bps`` for a buy,
    ``-slippage_bps`` for a sell under the legacy signed
    ``actual - theoretical`` convention. The spread sits *inside* both terms,
    so adding ``spread_bps`` would double-count it.
    Each is ``None`` independently when its inputs are missing -
    an unusable fill price hides only ``execution_slippage_bps``, and a signal
    with no quote snapshot hides all three and sets ``quote_snapshot_missing``.
    Exits never pass the entry quote gate, so a missing snapshot on an exit is
    expected rather than a gap: ``quote_snapshot_missing`` is ``None`` there.
    """
    bid = _usable_quote_price(signal.entry_quote_bid)
    ask = _usable_quote_price(signal.entry_quote_ask)
    quote_price = _usable_quote_price(signal.entry_quote_price)
    has_snapshot = bid is not None and ask is not None and quote_price is not None
    metadata = signal.metadata_json or {}
    is_exit = is_exit_only_signal_metadata(metadata) or str(
        metadata.get("signal_intent") or ""
    ) == "exit"
    result: dict[str, Any] = {
        "signal_delay_bps": None,
        "execution_slippage_bps": None,
        "spread_bps": None,
        "quote_snapshot_missing": (
            False if has_snapshot else (None if is_exit else True)
        ),
        "quote_bid": bid,
        "quote_ask": ask,
        "quote_price": quote_price,
        "quote_time": signal.entry_quote_time,
        "quote_source": signal.entry_quote_source,
    }
    if bid is None or ask is None or quote_price is None:
        return result
    if ask < bid:
        # A crossed book is not a snapshot a model can decompose against; the
        # gate refuses these, so a persisted one is corrupt data, not a quote.
        result["quote_snapshot_missing"] = True
        result.update(
            {"quote_bid": None, "quote_ask": None, "quote_price": None}
        )
        return result
    mid = (bid + ask) / 2.0
    if mid > 0:
        result["spread_bps"] = ((ask - bid) / mid) * 10000.0
    if theoretical and math.isfinite(theoretical) and theoretical > 0:
        direction = 1.0 if str(signal.action or "").lower() == "buy" else -1.0
        result["signal_delay_bps"] = (
            direction * (quote_price - theoretical) / theoretical * 10000.0
        )
        if actual is not None:
            result["execution_slippage_bps"] = (
                direction * (actual - quote_price) / theoretical * 10000.0
            )
    return result


def _serialize_live_signal_execution_rows(rows: Iterable[Any]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for signal, execution in rows:
        theoretical = float(signal.theoretical_price or 0.0)
        # An unusable price (#124, review of #143) is None, not 0.0: a 0.0 here would read as a
        # fill at zero and a slippage of -100%.
        actual = _optional_execution_price(execution)
        # #144: a broker-side close has no theoretical price of ours (the broker
        # decided the exit), so `actual - theoretical` is not a slippage - it would
        # read as the whole fill price. Report no slippage, never a fabricated one.
        broker_close = str(signal.source or "") == BROKER_CLOSE_SIGNAL_SOURCE
        slippage = (
            actual - theoretical
            if actual is not None and not broker_close
            else None
        )
        if slippage is None:
            slippage_bps = None
        else:
            slippage_bps = 0.0 if theoretical == 0 else (slippage / theoretical) * 10000.0
        payload.append(
            {
                "signal_id": signal.id,
                "execution_id": execution.id,
                "deployment_id": signal.deployment_id,
                "symbol": signal.symbol,
                "action": signal.action,
                "source": signal.source,
                "theoretical_price": theoretical,
                "actual_price": actual,
                "slippage": slippage,
                "slippage_bps": slippage_bps,
                **_live_slippage_decomposition(
                    signal, theoretical=theoretical, actual=actual
                ),
                "actual_price_observed": execution.actual_price_observed,
                "filled_qty": float(execution.filled_qty or 0.0),
                "requested_qty": (
                    float(execution.requested_qty)
                    if execution.requested_qty is not None
                    else None
                ),
                "order_type": execution.order_type,
                "pip_value": usable_pip_value(execution.pip_value),
                **_commission_fields(execution),
                "signal_timestamp": signal.timestamp,
                "execution_timestamp": execution.timestamp,
                "producer_at": signal.producer_at,
                "message_received_at": signal.message_received_at,
                "order_submitted_at": signal.order_submitted_at,
                "broker_ack_at": signal.broker_ack_at,
                "broker_order_id": execution.broker_order_id,
                "broker_position_id": execution.broker_position_id,
                "signal_metadata": signal.metadata_json or {},
            }
        )
    return payload


@dataclass(frozen=True)
class LiveBalanceSummary:
    """An account's newest balance snapshot and the drawdown over its whole history."""

    balance: float
    equity: float
    #: Largest fall below the running peak, in account currency and in percent points.
    max_drawdown: float
    max_drawdown_pct: float


@dataclass(frozen=True)
class _BalanceWalk:
    """The drawdown over an account's history up to and including one snapshot."""

    #: Number and content of the snapshots walked, and the newest of them. The walk is still
    #: valid while the rows at or before that snapshot have the same number and content.
    rows: int
    content: int
    timestamp: datetime
    id: str
    #: Highest balance so far; at or below zero there is no peak to fall from.
    peak: float
    max_drawdown: float
    max_drawdown_pct: float


#: A number per snapshot from its row, time and balance. Their sum tells a late, a removed, a
#: corrected and a moved snapshot apart, also when the number of rows stays the same. Times the
#: row, so that two snapshots cannot swap their values unnoticed.
_BALANCE_CONTENT: ColumnElement[int] = literal_column(
    "(live_balances.rowid % 65521 + 1) * ("
    "(CAST(live_balances.balance * 1000000 AS INTEGER)"
    " + CAST(julianday(live_balances.timestamp) * 86400000 AS INTEGER) * 1009)"
    " % 2147483647) % 2147483647",
    Integer,
)

#: ``(database, account) -> walk`` of the latest read, so the next one only walks new snapshots.
_BALANCE_WALKS: dict[tuple[str, str], _BalanceWalk] = {}


def _walk_balances(
    session: Session, account_id: str, upto: tuple[datetime, str], after: _BalanceWalk | None
) -> _BalanceWalk:
    """Extend ``after`` (``None``: start at the first snapshot) to the snapshot ``upto``.

    Computed by SQLite: it then runs outside the interpreter lock. Fetching a history of well
    over 100k rows takes the lock once per row, so one busy thread stretched a one-second read
    to minutes, and the reads slowed every other request down (#786).
    """
    balance = col(LiveBalanceModel.balance)
    position = tuple_(col(LiveBalanceModel.timestamp), col(LiveBalanceModel.id))
    running = func.max(balance).over(
        order_by=(col(LiveBalanceModel.timestamp).asc(), col(LiveBalanceModel.id).asc()),
        rows=(None, 0),
    )
    rows: SaSelect[Any] = (
        sa_select(
            balance.label("balance"),
            # SQLite's two-argument max is the larger of the two values.
            (running if after is None else func.max(running, after.peak)).label("peak"),
            _BALANCE_CONTENT.label("content"),
        )
        .where(col(LiveBalanceModel.account_id) == account_id)
        .where(position <= tuple_(literal(upto[0]), literal(upto[1])))
    )
    if after is not None:
        rows = rows.where(position > tuple_(literal(after.timestamp), literal(after.id)))
    walk = rows.subquery()
    drop = case((walk.c.peak > 0.0, walk.c.peak - walk.c.balance))
    count, content, peak, max_drawdown, max_drawdown_pct = session.execute(
        sa_select(
            func.count(),
            func.coalesce(func.sum(walk.c.content), 0),
            func.max(walk.c.peak),
            func.max(drop),
            func.max(drop / walk.c.peak * 100.0),
        ).select_from(walk)
    ).one()
    if after is None:
        return _BalanceWalk(
            count, content, *upto, peak, float(max_drawdown or 0.0), float(max_drawdown_pct or 0.0)
        )
    return _BalanceWalk(
        after.rows + count,
        after.content + content,
        *upto,
        after.peak if peak is None else peak,
        max(after.max_drawdown, float(max_drawdown or 0.0)),
        max(after.max_drawdown_pct, float(max_drawdown_pct or 0.0)),
    )


def _live_balance_summary(session: Session, account_id: str) -> LiveBalanceSummary | None:
    """The account's balance summary, ``None`` without a snapshot.

    The newest snapshot is read on every call. The drawdown continues from the previous call and
    starts over when a snapshot was added, removed or changed before the point that call had
    reached.
    """
    timestamp, row_id = col(LiveBalanceModel.timestamp), col(LiveBalanceModel.id)
    latest = session.execute(
        sa_select(timestamp, row_id, col(LiveBalanceModel.balance), col(LiveBalanceModel.equity))
        .where(col(LiveBalanceModel.account_id) == account_id)
        .order_by(timestamp.desc(), row_id.desc())
        .limit(1)
    ).first()
    if latest is None:
        return None
    key = (str(session.get_bind().engine.url), account_id)
    known = _BALANCE_WALKS.get(key)
    if known is not None:
        walked = session.execute(
            sa_select(func.count(), func.coalesce(func.sum(_BALANCE_CONTENT), 0))
            .select_from(LiveBalanceModel)
            .where(col(LiveBalanceModel.account_id) == account_id)
            .where(
                tuple_(timestamp, row_id) <= tuple_(literal(known.timestamp), literal(known.id))
            )
        ).one()
        if tuple(walked) != (known.rows, known.content):
            known = None
    walk = _walk_balances(session, account_id, (latest.timestamp, latest.id), known)
    _BALANCE_WALKS[key] = walk
    return LiveBalanceSummary(
        balance=float(latest.balance),
        equity=float(latest.equity),
        max_drawdown=walk.max_drawdown,
        max_drawdown_pct=walk.max_drawdown_pct,
    )


def load_live_account_stats_inputs(
    account_id: str,
) -> tuple[LiveBalanceSummary | None, list[dict[str, Any]]]:
    """The account's balance summary (``None`` without snapshots) and its executions."""
    normalized_account_id = str(account_id or "").strip()
    if not normalized_account_id:
        return None, []

    init_db()
    with get_session() as session:
        balance_summary = _live_balance_summary(session, normalized_account_id)

        deployment_rows = session.exec(
            select(LiveDeploymentModel)
            .where(LiveDeploymentModel.account_id == normalized_account_id)
            .order_by(col(LiveDeploymentModel.created_at).asc(), col(LiveDeploymentModel.id).asc())
        ).all()

        deployment_ids = {normalized_account_id}
        for deployment in deployment_rows:
            deployment_ids.add(str(deployment.id))
            strategy_name = str(deployment.strategy_name or "").strip()
            if strategy_name:
                deployment_ids.add(strategy_name)

        execution_rows = _signal_execution_rows(
            session, sorted(deployment_ids), newest_first=False
        )

    return balance_summary, execution_rows


def latest_live_signal_times(
    deployment_ids: Iterable[str],
) -> dict[str, tuple[datetime, bool]]:
    """``deployment id -> (time, refused)`` of the newest signal of each deployment.

    Read-only. Refused signals count: they are stored apart from ``live_signals``, and a
    deployment whose signals are all refused still signals. A broker-side close does
    not: its row stands for the broker's action, not for a signal of the strategy.
    """
    ids = sorted({str(item) for item in deployment_ids if item})
    if not ids:
        return {}
    init_db()
    with get_session() as session:
        accepted = session.execute(
            sa_select(col(LiveSignalModel.deployment_id), func.max(col(LiveSignalModel.timestamp)))
            .where(
                col(LiveSignalModel.deployment_id).in_(ids),
                or_(
                    col(LiveSignalModel.source).is_(None),
                    col(LiveSignalModel.source) != BROKER_CLOSE_SIGNAL_SOURCE,
                ),
            )
            .group_by(col(LiveSignalModel.deployment_id))
        ).all()
        refused = session.execute(
            sa_select(
                col(LiveSignalRejectionModel.deployment_id),
                func.max(col(LiveSignalRejectionModel.timestamp)),
            )
            .where(col(LiveSignalRejectionModel.deployment_id).in_(ids))
            .group_by(col(LiveSignalRejectionModel.deployment_id))
        ).all()
    latest = {str(deployment_id): (when, False) for deployment_id, when in accepted}
    for deployment_id, when in refused:
        known = latest.get(str(deployment_id))
        if known is None or when > known[0]:
            latest[str(deployment_id)] = (when, True)
    return latest
