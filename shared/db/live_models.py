"""SQLModel table definitions for live-trading state.

These models are shared schema: importing this module registers their tables
on ``SQLModel.metadata`` so ``create_all`` sees them regardless of which
store module is imported first. Split out of ``shared/database.py`` (S01).
"""
from __future__ import annotations

from collections.abc import (
    Mapping,
)
from datetime import (
    datetime,
    timezone,
)
from typing import (
    Any,
)
from uuid import (
    uuid4,
)

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlmodel import (
    Field,
    SQLModel,
)

from shared.constants import (
    normalize_symbols,
)
from shared.db.core import (
    _lift_optional_datetime,
    _lift_optional_float,
    _lift_optional_text,
    _normalize_optional_id,
    _utcnow_naive,
)
from shared.deployment_source import (
    resolve_signal_source_columns,
)
from shared.logging import get_logger
from shared.models import (
    STORED_ROW_CONTEXT,
    LiveAccountConfig,
    LiveBalanceRecord,
    LiveDeploymentConfig,
    LiveExecution,
    LiveKillSwitchState,
    LiveLossBreakerRecord,
    LiveSignal,
    usable_pip_value,
    validate_commission_cost,
)

logger = get_logger("database")


#: Metadata keys projected into the ``live_signals`` quote-snapshot columns
#: (#134). The #125 entry-deviation gate writes all of them on accepted
#: entries; exits and pre-gate refusals leave them absent, which the columns
#: record as NULL.
_LIVE_SIGNAL_QUOTE_FLOAT_METADATA_KEYS = (
    "entry_quote_bid",
    "entry_quote_ask",
    "entry_quote_price",
)

_LIVE_SIGNAL_QUOTE_TEXT_METADATA_KEYS = (
    "entry_quote_side",
    "entry_quote_source",
    "entry_quote_time_source",
)


#: Metadata keys projected into the ``live_signals`` timing columns (#134).
#: ``received_at`` is the producer-stated time (Discord message ``created_at``);
#: ``signal_timestamp`` is the fallback producer stamp internal/replay signals
#: carry. ``received_at_local`` is stamped by the Discord source when this
#: process handled the message. ``timestamp`` is deliberately NOT a fallback:
#: it is ambiguous producer-vs-processing time.
_LIVE_SIGNAL_PRODUCER_AT_METADATA_KEYS = ("received_at", "signal_timestamp")

_LIVE_SIGNAL_TIMING_METADATA_KEYS = {
    "producer_at": _LIVE_SIGNAL_PRODUCER_AT_METADATA_KEYS,
    "message_received_at": ("received_at_local",),
}


def _live_signal_quote_snapshot_fields(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Column values for the #134 quote snapshot, lifted from signal metadata.

    Analytics only: this projection runs inside the order path, so it must
    never raise - a malformed producer value degrades the whole snapshot to
    NULLs with a warning rather than vetoing the trade.
    """
    field_names = (
        list(_LIVE_SIGNAL_QUOTE_FLOAT_METADATA_KEYS)
        + list(_LIVE_SIGNAL_QUOTE_TEXT_METADATA_KEYS)
        + ["entry_quote_time"]
        + list(_LIVE_SIGNAL_TIMING_METADATA_KEYS)
    )
    fields: dict[str, Any] = {name: None for name in field_names}
    try:
        for key in _LIVE_SIGNAL_QUOTE_FLOAT_METADATA_KEYS:
            fields[key] = _lift_optional_float(metadata.get(key))
        for key in _LIVE_SIGNAL_QUOTE_TEXT_METADATA_KEYS:
            fields[key] = _lift_optional_text(metadata.get(key))
        fields["entry_quote_time"] = _lift_optional_datetime(
            metadata.get("entry_quote_time")
        )
        for column, keys in _LIVE_SIGNAL_TIMING_METADATA_KEYS.items():
            value = None
            for key in keys:
                value = _lift_optional_datetime(metadata.get(key))
                if value is not None:
                    break
            fields[column] = value
    except Exception:
        logger.warning(
            "Live signal quote snapshot projection failed; storing NULLs",
            extra={"data": {"error": "projection_failed"}},
            exc_info=True,
        )
        return {name: None for name in field_names}
    return fields


# metadata_json key holding broker order ids that conflicted with a signal's tracked id.
# Reserved for the conflict ledger: producer-supplied values under this key are dropped.
BROKER_ORDER_CONFLICTS_KEY = "conflicting_broker_order_ids"


class LiveSignalModel(SQLModel, table=True):
    __tablename__ = "live_signals"

    id: str = Field(primary_key=True, default_factory=lambda: str(uuid4()))
    # Declared here, not only by `_migrate_schema`. A schema built by `create_all` used to have no
    # foreign key on this column at all, so whether an orphan signal was even possible depended on
    # which path created the database - and two test fixtures were relying on the difference. The
    # migration still exists because SQLite cannot add a foreign key to an existing table; it now
    # only has work to do on databases that predate this declaration.
    deployment_id: str = Field(foreign_key="live_deployments.id", index=True)
    symbol: str = Field(index=True)
    action: str = Field(index=True)
    theoretical_price: float = Field(default=0.0)
    timestamp: datetime = Field(index=True)
    # Production stores DEFAULT 'internal' on this column; the model declared only the Python-side
    # default, so a fresh install produced a NOT NULL column with no database default. `index` moves
    # onto the Column because SQLAlchemy rejects it on Field when `sa_column` is given.
    source: str = Field(
        default="internal",
        sa_column=Column("source", String, nullable=False, index=True,
                         server_default=text("'internal'")),
    )
    broker_order_id: str = Field(
        default="",
        sa_column=Column("broker_order_id", String, nullable=False, index=True,
                         server_default=text("''")),
    )
    discord_message_id: str | None = Field(
        default=None,
        sa_column=Column("discord_message_id", String, nullable=True, index=True),
    )
    # C1: idempotency key for non-Discord signals (internal/replay). Discord
    # redeliveries dedup on (deployment_id, discord_message_id); everything
    # else carries a producer-stable key here so a redelivery returns the
    # canonical row instead of opening a second broker order.
    idempotency_key: str | None = Field(
        default=None,
        sa_column=Column("idempotency_key", String, nullable=True, index=True),
    )
    # ── Quote snapshot and timing (#134) ──────────────────────────────────────
    #
    # The #125 entry-deviation gate already writes the broker quote it judged
    # into signal metadata (`entry_quote_*`). These columns project the same
    # values so the slippage decomposition can join on them without parsing
    # JSON, and so a fill whose signal carries no snapshot is visibly flagged
    # rather than silently zero. All nullable: exits never see the gate, and
    # rows written before this change have no snapshot - "no snapshot" must
    # stay distinguishable from "snapshot at zero".
    entry_quote_bid: float | None = Field(default=None, nullable=True)
    entry_quote_ask: float | None = Field(default=None, nullable=True)
    entry_quote_side: str | None = Field(default=None, nullable=True)
    entry_quote_price: float | None = Field(default=None, nullable=True)
    entry_quote_time: datetime | None = Field(default=None, nullable=True)
    entry_quote_source: str | None = Field(default=None, nullable=True)
    entry_quote_time_source: str | None = Field(default=None, nullable=True)
    # Timing chain for one order: when the producer stamped the signal
    # (Discord message ``created_at``), when this process received it, when the
    # order request was sent to the broker and when the broker answered. The
    # last two are written by ``set_live_signal_broker_order_id`` after the
    # submit call returns; a signal whose order outcome is unknown keeps them
    # NULL, which is exactly the flag a later audit needs.
    producer_at: datetime | None = Field(default=None, nullable=True)
    message_received_at: datetime | None = Field(default=None, nullable=True)
    order_submitted_at: datetime | None = Field(default=None, nullable=True)
    broker_ack_at: datetime | None = Field(default=None, nullable=True)
    metadata_json: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column("metadata", JSON, nullable=False)
    )

    @classmethod
    def from_live_signal(cls, signal: LiveSignal) -> "LiveSignalModel":
        discord_msg_id = _normalize_optional_id(signal.metadata.get("discord_message_id"))
        broker_order_id = _normalize_optional_id(signal.metadata.get("broker_order_id")) or ""
        idempotency_key = _normalize_optional_id(signal.metadata.get("idempotency_key"))
        metadata = dict(signal.metadata)
        if BROKER_ORDER_CONFLICTS_KEY in metadata:
            # The conflict ledger is the only writer of this key; a producer must not be able
            # to pre-seed or forge the list of untracked broker orders.
            logger.warning(
                "Dropping producer-supplied %s from live signal metadata (signal_id=%s)",
                BROKER_ORDER_CONFLICTS_KEY,
                signal.id,
            )
            del metadata[BROKER_ORDER_CONFLICTS_KEY]

        return cls(
            id=str(signal.id),
            deployment_id=signal.deployment_id,
            symbol=signal.symbol,
            action=signal.action,
            theoretical_price=signal.theoretical_price,
            timestamp=(
                signal.timestamp.replace(tzinfo=timezone.utc)
                if signal.timestamp.tzinfo is None
                else signal.timestamp.astimezone(timezone.utc)
            ),
            source=str(signal.metadata.get("source", "internal")),
            broker_order_id=broker_order_id or "",
            discord_message_id=discord_msg_id,
            idempotency_key=idempotency_key,
            **_live_signal_quote_snapshot_fields(signal.metadata),
            metadata_json=metadata,
        )

    def to_live_signal(self) -> LiveSignal:
        return LiveSignal(
            id=self.id,
            deployment_id=self.deployment_id,
            symbol=self.symbol,
            action=self.action,
            theoretical_price=self.theoretical_price,
            timestamp=self.timestamp,
            metadata={
                **(self.metadata_json or {}),
                "source": self.source or "internal",
                **(
                    {"discord_message_id": self.discord_message_id}
                    if self.discord_message_id
                    else {}
                ),
            },
        )


class LiveExecutionModel(SQLModel, table=True):
    __tablename__ = "live_executions"

    id: str = Field(primary_key=True)
    signal_id: str = Field(foreign_key="live_signals.id", index=True)
    actual_price: float = Field(default=0.0)
    filled_qty: float = Field(default=0.0)
    # NULL is "fee not known yet" and 0.0 a known zero (#124). Nullable with no default, for the
    # same reason as `actual_price_observed`: a default would fabricate a fee nobody stated.
    # `_make_live_executions_commission_nullable` relaxes the NOT NULL a legacy table carries.
    commission: float | None = Field(default=None, nullable=True)
    timestamp: datetime = Field(index=True)
    broker_order_id: str = Field(index=True)
    dedupe_key: str | None = Field(
        default=None,
        sa_column=Column("dedupe_key", String, nullable=True, unique=True, index=True),
    )
    # The broker's own per-fill id. Nullable and unindexed on purpose: it is *evidence*, not a
    # uniqueness constraint - `dedupe_key` is what enforces uniqueness, and indexing this would
    # invite reading it as one. Adapters with no such id leave it NULL.
    broker_fill_id: int | None = Field(default=None, nullable=True)
    # The broker's per-position id the fill belongs to (cTrader `deal.positionId`, #422).
    # Same contract as `broker_fill_id`: evidence, not a constraint - nullable, unindexed,
    # and NULL both for adapters with no such id and for rows written before the column.
    broker_position_id: int | None = Field(default=None, nullable=True)
    # Whether `actual_price` is a price the broker stated: `observed`, `sent_bad`,
    # `absent`, or - for a reconcile remainder - `derived` / `derived_unavailable`.
    # Nullable and with no database default: a row written before this column existed has no
    # verdict, and "no verdict" must not be fabricated into "observed".
    actual_price_observed: str | None = Field(default=None, nullable=True)
    # Order context for the slippage decomposition (#134): the broker's own
    # order-type label and the quantity the order requested, in the same qty
    # units as `filled_qty`. Both stay NULL when the broker payload does not
    # state them - never an invented value.
    order_type: str | None = Field(default=None, nullable=True)
    requested_qty: float | None = Field(default=None, nullable=True)
    # Account-currency value of one `filled_qty` unit per 1.0 price move (#784).
    # Same contract as the evidence columns above: nullable with no default -
    # NULL is "no trusted value" (pre-#784 rows, failed best-effort lookup),
    # never an implied 1.0 on a broker whose qty unit is not one.
    pip_value: float | None = Field(default=None, nullable=True)

    @classmethod
    def from_live_execution(cls, execution: LiveExecution) -> "LiveExecutionModel":
        return cls(
            id=str(execution.id),
            signal_id=str(execution.signal_id),
            actual_price=execution.actual_price,
            filled_qty=execution.filled_qty,
            # The write guard again at the persistence boundary (#285): `LiveExecution`
            # already validates, but `model_construct` or a future caller could bypass
            # it, and a wrong-sign commission silently flips `gross - commission` PnL.
            # SQLModel table models do not run pydantic validators, so the check is
            # explicit here - the funnel every save path (plain and cumulative) uses.
            commission=validate_commission_cost(execution.commission),
            timestamp=execution.timestamp,
            broker_order_id=execution.broker_order_id,
            dedupe_key=(str(execution.dedupe_key).strip() or None)
            if execution.dedupe_key is not None
            else None,
            broker_fill_id=execution.broker_fill_id,
            broker_position_id=execution.broker_position_id,
            actual_price_observed=execution.actual_price_observed,
            order_type=_lift_optional_text(execution.order_type),
            requested_qty=(
                _lift_optional_float(execution.requested_qty)
                if execution.requested_qty is not None
                else None
            ),
            pip_value=usable_pip_value(execution.pip_value),
        )

    def to_live_execution(self) -> LiveExecution:
        """Rehydrate the domain model — the ``commission`` guard runs again on read.

        ``LiveExecution`` validates ``commission`` (#285), so a row stored before the
        guard existed (or written around it, e.g. via ``session.add``) with a negative
        cost raises ``ValidationError`` here instead of silently flipping
        ``gross - commission`` net PnL. ``init_db``'s one-time
        ``_migrate_ctrader_commission_to_cost`` ``abs``-converted legacy negatives on
        resolved cTrader accounts — orphan rows whose broker cannot be determined are
        skipped — so this fires on corrupt data or such orphans.
        """
        return LiveExecution(
            id=self.id,
            signal_id=self.signal_id,
            actual_price=self.actual_price,
            filled_qty=self.filled_qty,
            commission=self.commission,
            timestamp=self.timestamp,
            broker_order_id=self.broker_order_id,
            dedupe_key=self.dedupe_key,
            broker_fill_id=self.broker_fill_id,
            broker_position_id=self.broker_position_id,
            actual_price_observed=self.actual_price_observed,
            order_type=self.order_type,
            requested_qty=self.requested_qty,
            # A corrupt stored scale reads as unknown: unlike commission it
            # only drives display money, so it must not block rehydration.
            pip_value=usable_pip_value(self.pip_value),
        )


class LiveSignalRejectionModel(SQLModel, table=True):
    """A live signal refused before its order reached the broker (#134).

    Rejections are part of the cost picture a later slippage model needs: a
    signal the entry-deviation gate refused still carries the quote it was
    judged against, and a signal refused earlier still carries its provenance
    and timing. These rows deliberately live OUTSIDE ``live_signals``: a
    ``live_signals`` row asserts "an order may exist for this signal", which
    dedupe, reconciliation and recovery all rely on. A rejection has no order,
    so it gets its own table rather than a status column that every one of
    those readers would have to learn to ignore.

    The quote/timing columns mirror the ``live_signals`` #134 projection so a
    rejection and an accepted signal answer the same questions. All nullable:
    a refusal before the gate ran has no quote, and "no quote" must stay
    distinguishable from "quote at zero".
    """

    __tablename__ = "live_signal_rejections"

    id: str = Field(primary_key=True, default_factory=lambda: str(uuid4()))
    deployment_id: str = Field(foreign_key="live_deployments.id", index=True)
    # The in-memory ``LiveSignal.id`` that was refused. Not a foreign key:
    # refused signals never get a ``live_signals`` row.
    signal_id: str = Field(index=True)
    symbol: str = Field(index=True)
    action: str
    theoretical_price: float = Field(default=0.0)
    # When the daemon evaluated the signal (``LiveSignal.timestamp``).
    timestamp: datetime = Field(index=True)
    # Where the refusal happened (e.g. ``prepare``, ``prepare_exit``) and why
    # (``str(exc)``). ``gate_rejection_rule`` carries the entry-deviation
    # gate's rule name when the refusal came from it.
    stage: str
    reason: str = Field(sa_column=Column("reason", Text, nullable=False))
    gate_rejection_rule: str | None = Field(default=None, nullable=True)
    source: str = Field(default="internal")
    discord_message_id: str | None = Field(default=None, nullable=True)
    idempotency_key: str | None = Field(default=None, nullable=True)
    producer_at: datetime | None = Field(default=None, nullable=True)
    message_received_at: datetime | None = Field(default=None, nullable=True)
    entry_quote_bid: float | None = Field(default=None, nullable=True)
    entry_quote_ask: float | None = Field(default=None, nullable=True)
    entry_quote_side: str | None = Field(default=None, nullable=True)
    entry_quote_price: float | None = Field(default=None, nullable=True)
    entry_quote_time: datetime | None = Field(default=None, nullable=True)
    entry_quote_source: str | None = Field(default=None, nullable=True)
    entry_quote_time_source: str | None = Field(default=None, nullable=True)
    # Content hash making a redelivery of the same refused signal a no-op
    # instead of a second row (same contract as ``live_signals`` dedupe).
    dedupe_key: str | None = Field(
        default=None,
        sa_column=Column("dedupe_key", String, nullable=True, unique=True, index=True),
    )
    metadata_json: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column("metadata", JSON, nullable=False)
    )


class LiveBalanceModel(SQLModel, table=True):
    __tablename__ = "live_balances"
    # Every history read filters on the account and orders by (timestamp, id).
    # Also created on existing databases by
    # ``shared.db.core._add_live_balances_history_index``.
    __table_args__ = (
        Index("ix_live_balances_account_timestamp", "account_id", "timestamp", "id"),
    )

    id: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    timestamp: datetime = Field(index=True)
    balance: float = Field(default=0.0)
    equity: float = Field(default=0.0)

    @classmethod
    def from_live_balance(cls, record: LiveBalanceRecord) -> "LiveBalanceModel":
        return cls(
            id=str(record.id),
            account_id=record.account_id,
            timestamp=record.timestamp,
            balance=record.balance,
            equity=record.equity,
        )

    def to_live_balance(self) -> LiveBalanceRecord:
        return LiveBalanceRecord(
            id=self.id,
            account_id=self.account_id,
            timestamp=self.timestamp,
            balance=self.balance,
            equity=self.equity,
        )


class LiveLossBreakerStateModel(SQLModel, table=True):
    """One loss circuit-breaker row per scope (#301); see LiveLossBreakerRecord."""

    __tablename__ = "live_loss_breaker_state"

    scope: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    utc_day: str
    day_start_equity: float
    peak_equity: float
    daily_breached: bool = Field(default=False)
    drawdown_breached: bool = Field(default=False)
    last_equity: float | None = Field(default=None)
    last_observed_at: datetime | None = Field(default=None)
    # Deployment scopes only: the anchored base the synthetic equity is
    # measured from (``equity = equity_anchor + own trading P&L``). NULL on
    # account scopes and on deployment rows not yet anchored; the first
    # anchored observation fills it and it is never rewritten by ``observe``.
    equity_anchor: float | None = Field(default=None)
    breach_detail_json: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    updated_at: datetime = Field(default_factory=_utcnow_naive)

    @classmethod
    def from_record(cls, record: LiveLossBreakerRecord) -> "LiveLossBreakerStateModel":
        return cls(
            scope=record.scope,
            account_id=record.account_id,
            utc_day=record.utc_day,
            day_start_equity=record.day_start_equity,
            peak_equity=record.peak_equity,
            daily_breached=record.daily_breached,
            drawdown_breached=record.drawdown_breached,
            last_equity=record.last_equity,
            last_observed_at=record.last_observed_at,
            equity_anchor=record.equity_anchor,
            breach_detail_json=record.breach_detail,
        )

    def to_record(self) -> LiveLossBreakerRecord:
        return LiveLossBreakerRecord(
            scope=self.scope,
            account_id=self.account_id,
            utc_day=self.utc_day,
            day_start_equity=self.day_start_equity,
            peak_equity=self.peak_equity,
            daily_breached=bool(self.daily_breached),
            drawdown_breached=bool(self.drawdown_breached),
            last_equity=self.last_equity,
            last_observed_at=self.last_observed_at,
            equity_anchor=self.equity_anchor,
            breach_detail=self.breach_detail_json,
        )


class LiveAccountModel(SQLModel, table=True):
    __tablename__ = "live_accounts"

    id: str = Field(primary_key=True)
    broker: str = Field(index=True)
    name: str = Field(default="", index=True)
    ctid: str | None = Field(default=None, index=True)
    broker_login: str | None = Field(default=None, index=True)
    is_demo: bool = Field(
        default=False,
        sa_column=Column("is_demo", Boolean, nullable=False, index=True, server_default=text("0")),
    )

    @classmethod
    def from_live_account(cls, account: LiveAccountConfig) -> "LiveAccountModel":
        return cls(
            id=account.id,
            broker=account.broker,
            name=account.name,
            ctid=account.ctid,
            broker_login=account.broker_login,
        )

    def to_live_account(self) -> LiveAccountConfig:
        return LiveAccountConfig(
            id=self.id,
            broker=self.broker,
            name=self.name,
            ctid=self.ctid or "",
            broker_login=self.broker_login or "",
        )


class LiveAdapterStateModel(SQLModel, table=True):
    """Small persisted key/value store for adapter runtime state.

    Adapters need a durable place for pass-to-pass bookkeeping that is not a
    signal, an execution or an account attribute - e.g. the Alpaca
    re-protect reconciliation watermark (#350 review). ``id`` is
    ``"{account_id}|{key}"`` so one account can hold several keys; neither
    part may contain ``|`` (rejected by the accessors), which keeps the
    concatenation unambiguous - ``("a|b", "c")`` and ``("a", "b|c")`` can
    never alias one row. ``account_id`` is the same id the account
    order-placement lock uses (``order_placement_account_id`` /
    ``live_accounts.id`` for Alpaca), so two spellings of one account cannot
    split its state across rows. #415 (cTrader) adopts this definition
    verbatim: keep the id format and the account-id convention stable once
    rows exist - there is no migration framework, the table comes from
    ``create_all``.
    """

    __tablename__ = "live_adapter_state"

    id: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    key: str = Field(index=True)
    value_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("value", JSON, nullable=False),
    )
    updated_at: datetime = Field(default_factory=_utcnow_naive)


class LiveControlAuditModel(SQLModel, table=True):
    """Durable record of every state-changing live control.

    Arming, stopping, re-pointing and deleting a live deployment are the
    operations with real consequences, and until now nothing recorded that they
    happened. The request log is a debug line: it is not queryable, it does not
    survive a log rotation, and it cannot answer "what changed, and when".

    ``actor`` is attribution by claim, not authentication - this platform has no
    auth, so the value comes from an operator-supplied header and is only as
    trustworthy as the operator. It is recorded rather than inferred because an
    unattributed change is worse than a self-declared one.
    """

    __tablename__ = "live_control_audit"

    id: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    actor: str = Field(default="unknown", index=True)
    action: str = Field(index=True)
    target_type: str = Field(index=True)
    target_id: str = Field(index=True)
    succeeded: bool = Field(default=True, index=True)
    detail_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("detail", JSON, nullable=False),
    )


class LiveKillSwitchModel(SQLModel, table=True):
    """Durable operator halt (kill switch), one row per scope.

    ``scope`` is either :data:`KILL_SWITCH_GLOBAL_SCOPE` or a live account id.
    The daemon reads it before every entry and on every tick, so it has to
    survive a restart: an in-process flag would leave a halted account trading
    again the moment the daemon was redeployed, which is exactly the window an
    operator uses the halt for.

    Clearing writes ``cleared_at`` instead of deleting the row, so the audit
    question "was this account halted during the incident, and by whom" is
    still answerable. Only rows with ``cleared_at IS NULL`` are read as active.
    """

    __tablename__ = "live_kill_switch"

    scope: str = Field(primary_key=True)
    mode: str = Field(default="")
    halted_at: datetime | None = Field(default=None)
    halted_by: str = Field(default="unknown")
    reason: str = Field(default="")
    cleared_at: datetime | None = Field(default=None)
    cleared_by: str | None = Field(default=None)

    def to_state(self) -> LiveKillSwitchState:
        return LiveKillSwitchState(
            scope=self.scope,
            mode=self.mode,
            halted_at=self.halted_at,
            halted_by=self.halted_by,
            reason=self.reason,
            cleared_at=self.cleared_at,
            cleared_by=self.cleared_by,
        )


class LiveDeploymentModel(SQLModel, table=True):
    __tablename__ = "live_deployments"

    id: str = Field(primary_key=True)
    strategy_name: str = Field(index=True)
    account_id: str = Field(foreign_key="live_accounts.id", index=True)
    symbols_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("symbols", JSON, nullable=False),
    )
    timeframe: str = Field(index=True)
    status: str = Field(default="ACTIVE", index=True)
    stopped_enforced_at: datetime | None = Field(default=None, index=True)
    signal_source: str = Field(
        default="internal",
        sa_column=Column(
            "signal_source", String, nullable=False, index=True, server_default=text("'internal'")
        ),
    )
    signal_source_type: str = Field(
        default="internal",
        sa_column=Column(
            "signal_source_type",
            String,
            nullable=False,
            index=True,
            server_default=text("'internal'"),
        ),
    )
    signal_source_id: str = Field(
        default="",
        sa_column=Column(
            "signal_source_id", String, nullable=False, index=True, server_default=text("''")
        ),
    )
    symbol_filter_json: list[str] = Field(
        default_factory=list,
        sa_column=Column("symbol_filter", JSON, nullable=False, server_default=text("'[]'")),
    )
    signal_config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("signal_config", JSON, nullable=False, server_default=text("'{}'")),
    )
    settings_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("settings", JSON, nullable=False, server_default=text("'{}'")),
    )
    created_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    updated_at: datetime = Field(default_factory=_utcnow_naive, index=True)

    @classmethod
    def from_live_deployment(cls, deployment: LiveDeploymentConfig) -> "LiveDeploymentModel":
        now = _utcnow_naive()
        source_type, source_name = resolve_signal_source_columns(
            deployment.signal_source, deployment.signal_source_type
        )
        source_id = str(deployment.signal_source_id or "").strip()
        symbol_filter = normalize_symbols(deployment.symbol_filter)
        return cls(
            id=str(deployment.id),
            strategy_name=deployment.strategy_name,
            account_id=deployment.account_id,
            symbols_json=deployment.symbols,
            timeframe=deployment.timeframe,
            status=deployment.status,
            # Preserved across a status write so stamping enforcement does not
            # reset it. A transition out of STOPPED clears it explicitly in
            # `update_live_deployment_status`.
            stopped_enforced_at=deployment.stopped_enforced_at,
            signal_source=source_name,
            signal_source_type=source_type,
            signal_source_id=source_id,
            symbol_filter_json=symbol_filter,
            signal_config_json=deployment.signal_config or {},
            settings_json=deployment.settings or {},
            created_at=now,
            updated_at=now,
        )

    def to_live_deployment(self) -> LiveDeploymentConfig:
        # The same reconciliation the write path applies, so a stored row reads
        # back exactly as a rewrite of it would persist (G05: one normaliser).
        source_type, source_name = resolve_signal_source_columns(
            self.signal_source, self.signal_source_type
        )
        # Rehydrating a stored row must not raise on the write-path trailing
        # check: one bad row would otherwise break every deployment listing.
        # See STORED_ROW_CONTEXT in shared/models.py.
        return LiveDeploymentConfig.model_validate(
            {
                "id": self.id,
                "strategy_name": self.strategy_name,
                "account_id": self.account_id,
                "symbols": self.symbols_json or [],
                "timeframe": self.timeframe,
                "status": self.status,
                "stopped_enforced_at": self.stopped_enforced_at,
                "signal_source_type": source_type,
                "signal_source_id": str(self.signal_source_id or "").strip() or None,
                "symbol_filter": normalize_symbols(self.symbol_filter_json),
                "signal_source": source_name,
                "signal_config": self.signal_config_json or {},
                "settings": self.settings_json or {},
            },
            context={STORED_ROW_CONTEXT: True},
        )


class LiveDeploymentSubmissionClaimModel(SQLModel, table=True):
    """One in-flight submission lease per deployment.

    The claim turns "still ACTIVE" from a snapshot taken earlier in the dispatch
    into a single atomic database fact read immediately before the broker call.
    A PAUSE either wins the race (the claim fails and nothing is sent) or is
    already in effect while the claimed order finishes.

    ``UNIQUE(deployment_id)`` is the point: with a non-unique index a second
    dispatcher could claim the same ACTIVE deployment and both submit. Expired
    leases are reaped by :func:`claim_live_deployment_submission`, and a live
    submission renews its lease, so a slow broker call cannot silently lose it.
    """

    __tablename__ = "live_deployment_submission_claims"
    __table_args__ = (
        UniqueConstraint(
            "deployment_id", name="uq_live_deployment_submission_claims_deployment"
        ),
    )

    token: str = Field(primary_key=True)
    deployment_id: str = Field(index=True)
    claimed_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    expires_at: datetime = Field(index=True)


