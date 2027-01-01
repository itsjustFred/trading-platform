"""
Shared data models for the universal trade format.

Defines the canonical JSON schema:
- StrategyMeta: Pydantic model for strategy metadata (validated)
- TradeExit: A single (partial) exit from a position (dataclass)
- Trade: One position from entry to full close (dataclass)
- BacktestMeta: Metadata about a backtest run (dataclass)
- BacktestResult: Complete backtest output (meta + trades + equity + stats)
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from shared import constants as _tf_constants
from shared.atomic_io import write_text_atomically
from shared.paths import PathContainmentError, safe_join
from shared.trailing import (
    validate_live_deployment_trailing_override,
    validate_no_removed_flip_opt_in,
)

#: Validation-context flag set when a deployment is rehydrated from the DB.
STORED_ROW_CONTEXT = "stored_row"

logger = logging.getLogger(__name__)


# ─── Strategy metadata ──────────────────────────────────────────────────────


class StrategyMeta(BaseModel):
    """Metadaten für eine Strategie (unabhängig vom Backtest)."""

    model_config = ConfigDict(frozen=False)

    name: str
    version: str = "1.0.0"
    parameters: dict[str, Any] = Field(default_factory=dict)
    tags: dict[str, Any] = Field(default_factory=dict)
    source_url: str = ""
    notes: str = ""
    # Tags structure:
    # {
    #     "type": ["mean-reversion", "momentum", "breakout"],
    #     "source": "zenomtrader-discord",
    #     "link": "https://...",
    #     "asset_class": ["equities", "forex"],
    #     "complexity": "simple" | "medium" | "complex"
    # }

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name, "version": self.version}
        if self.parameters:
            d["parameters"] = self.parameters
        if self.tags:
            d["tags"] = self.tags
        if self.source_url:
            d["source_url"] = self.source_url
        if self.notes:
            d["notes"] = self.notes
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StrategyMeta:
        return cls(
            name=d["name"],
            version=d.get("version", "1.0.0"),
            parameters=d.get("parameters", {}),
            tags=d.get("tags", {}),
            source_url=d.get("source_url", ""),
            notes=d.get("notes", ""),
        )


class StrategyType(str, Enum):
    MARKET_DATA = "market_data"
    SIGNAL_PROCESSOR = "signal_processor"


# ─── Live trading models ─────────────────────────────────────────────────────


class ServiceType(str, Enum):
    DISCORD_BOT = "discord_bot"
    SCHEDULED_JOB = "scheduled_job"


class ServiceStatus(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    FAILED = "failed"
    STOPPED = "stopped"


class Service(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    name: str
    type: ServiceType
    status: ServiceStatus
    config: dict[str, Any] = Field(default_factory=dict)
    last_activity: datetime | None = None
    # When the service was last *tried*, successfully or not.
    #
    # `last_activity` only advances on a successful read, so a service that has
    # been failing for three days keeps showing the last time it worked - which
    # reads as "the process is not trying" when it is. Anyone triaging a failed
    # service from `last_activity` alone draws the wrong conclusion.
    last_attempt_at: datetime | None = None
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None)
    )


class VerificationEvidenceStatus(str, Enum):
    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL = "partial"
    SKIPPED = "skipped"


class VerificationEvidenceRecord(BaseModel):
    id: str
    run_id: str
    component: str
    flow_name: str
    category: str
    status: VerificationEvidenceStatus
    started_at: str = ""
    finished_at: str = ""
    duration_seconds: float | None = None
    git_sha: str = ""
    environment: str = ""
    mode: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    error_summary: str | None = None
    evidence_ref: str | None = None
    manual_validation_required: bool = False
    source: str = ""
    created_at: str = ""
    updated_at: str = ""


class VerificationEvidenceSummary(BaseModel):
    component: str
    flow_name: str
    category: str
    run_count: int
    success_count: int
    failed_count: int
    partial_count: int
    skipped_count: int
    last_status: VerificationEvidenceStatus
    last_run_at: str
    last_success_at: str = ""
    last_error: str = ""
    latest_git_sha: str = ""
    latest_environment: str = ""
    latest_mode: str = ""
    manual_validation_required: bool = False


class LiveAccountConfig(BaseModel):
    """Live account configuration stored in DB and used by API payloads."""

    id: str
    broker: Literal["alpaca", "ctrader"]
    name: str = ""
    broker_login: str | None = None
    ctid: str | None = None


class LiveAccount(BaseModel):
    """Discovered broker account payload exposed to the frontend."""

    id: str
    name: str
    broker: Literal["alpaca", "ctrader"]
    balance: float = 0.0
    is_demo: bool = False
    broker_login: str | None = None
    ctid: str | None = None


@dataclass(frozen=True)
class LiveKillSwitchState:
    """One halt scope as stored, with the history of its latest episode."""

    scope: str
    mode: str
    halted_at: datetime | None = None
    halted_by: str = "unknown"
    reason: str = ""
    cleared_at: datetime | None = None
    cleared_by: str | None = None

    @property
    def active(self) -> bool:
        """Whether this scope is halted right now.

        A cleared row is kept rather than deleted, so "who halted this account,
        when, and who lifted it" stays answerable after the fact.
        """
        return self.cleared_at is None



class LiveDeploymentConfig(BaseModel):
    """Live deployment record (strategy + account + market + runtime status)."""

    id: UUID = Field(default_factory=uuid4)
    strategy_name: str
    account_id: str
    symbols: list[str]
    timeframe: str
    status: Literal["ACTIVE", "PAUSED", "STOPPED"] = "ACTIVE"
    # When STOPPED enforcement (cancel entries, flatten, sweep orphaned
    # protections) last completed for this deployment. The daemon seeds its
    # in-memory ledger from this, so a restart does not repeat work that is
    # already done - and it is cleared on every transition out of STOPPED, so a
    # second stop enforces again instead of being skipped as "already done".
    stopped_enforced_at: datetime | None = None
    signal_source_type: Literal["internal", "discord"] = "internal"
    signal_source_id: str | None = None
    symbol_filter: list[str] = Field(default_factory=list)
    signal_source: Literal["internal", "discord"] = "internal"
    signal_config: dict[str, Any] = Field(default_factory=dict)
    settings: dict[str, Any] = Field(default_factory=dict)

    @property
    def signal_timeframe(self) -> str:
        """The timeframe this deployment signals on, trimmed, with a fallback.

        ``signal_config.timeframe`` when it is not blank, else the deployment's
        own timeframe. One definition, on the model: deployment validation, the
        daemon's load path, the trailing loop and the signal-time gates all gate
        a trailing mode on the timeframe, and three of them used to read a
        whitespace-only override as "" while the daemon read it as the
        deployment timeframe — so the same configuration was refused by one
        stage and accepted by another.
        """
        configured = (self.signal_config or {}).get("timeframe")
        override = str(configured or "").strip()
        if override:
            return override
        return str(self.timeframe or "").strip()

    @property
    def signal_processor_name(self) -> str:
        """Registered signal-processor id of this deployment, ``""`` when none.

        One definition, on the model: the daemon's signal-processor gate and the
        deployment-validation stages (``create_live_deployment``, the YAML
        parser) resolve the id from the same place, so a processor that cannot
        be built, or whose own default trailing mode the deployment's broker
        cannot execute (#150), is caught at deployment validation instead of
        per signal. The promotion gate hashes this id and is not a trailing
        gate; it reads the same value through ``runner.promotion_enforcement``.
        """
        configured = self.signal_config or {}
        settings = self.settings or {}
        return str(
            configured.get("signal_processor") or settings.get("signal_processor") or ""
        ).strip().lower()

    @model_validator(mode="after")
    def _validate_trailing_mode_override(self, info: ValidationInfo) -> "LiveDeploymentConfig":
        # Issue #150 fail closed, first stage: only the account id is known
        # here, not its broker, so this rejects a trailing mode that NO live
        # broker executes (unknown or removed modes). Live support is
        # per broker (#167): the broker-aware stage runs where the account is
        # resolved (`create_live_deployment`, `update_live_deployment_account`,
        # `parse_live_deployments_config`) and again at signal time against
        # the adapter. Deployments without the override inherit the
        # processor's own (constructor-validated) default.
        #
        # Stored rows are the exception: they are rehydrated on every DB read,
        # so a row written before/outside this check must not make the whole
        # deployment list raise. The DB read path sets STORED_ROW_CONTEXT and
        # the daemon refuses such signals at signal time (gates 1 and 2) and
        # logs the row at load.
        if isinstance(info.context, dict) and info.context.get(STORED_ROW_CONTEXT):
            return self
        # Discord signal ingestion was removed (maintainer decision 2026-11-26):
        # a NEW deployment cannot ask for it. Stored rows still carry the value
        # and load through STORED_ROW_CONTEXT above - they stay listed and are
        # skipped by the daemon, never an error here.
        for source_field in (self.signal_source, self.signal_source_type):
            if str(source_field or "").strip().lower() == "discord":
                raise ValueError(
                    f"Live deployment '{self.strategy_name}' uses signal source "
                    "'discord', which was removed; Discord signal ingestion no "
                    "longer exists. Use signal source 'internal' or retire the "
                    "deployment."
                )
        validate_no_removed_flip_opt_in(
            self.settings,
            context=f"live deployment '{self.strategy_name}'",
        )
        validate_live_deployment_trailing_override(
            self.signal_config,
            context=f"live deployment '{self.strategy_name}'",
        )
        return self


class LiveDeploymentCreateRequest(BaseModel):
    """Payload for creating a live deployment via API."""

    strategy_name: str = ""
    account_id: str
    symbols: list[str]
    timeframe: str
    signal_source_type: Literal["internal", "discord"] | None = None
    signal_source_id: str | None = None
    symbol_filter: list[str] = Field(default_factory=list)
    signal_source: Literal["internal", "discord"] = "internal"
    signal_config: dict[str, Any] = Field(default_factory=dict)
    settings: dict[str, Any] = Field(default_factory=dict)


class LiveControlConfirmation(BaseModel):
    """Explicit acknowledgement attached to a state-changing live control.

    A client-side dialog is not a control: the API is directly callable, so a
    dialog constrains the UI and nothing else. This field is the server-side
    half, and it is required rather than advisory for the operations that can
    move real money or destroy state - arming, re-pointing and deleting.

    ``deployment_id`` is echoed back deliberately. Typing a fixed phrase proves
    only that the operator was present; naming the deployment proves they
    confirmed *this* one, which is the mistake that actually happens when
    several similar rows are stacked in a list.
    """

    confirmed_deployment_id: str
    reason: str = ""


class LiveDeploymentStatusUpdateRequest(BaseModel):
    """Payload for updating a deployment runtime status via API."""

    status: Literal["ACTIVE", "PAUSED", "STOPPED"]
    # Required for the transitions that can start trading or end it. PAUSE is
    # included: it drains in-flight submissions, so it is not a free action
    # either. Absent, the endpoint refuses rather than defaulting to false.
    confirmation: LiveControlConfirmation | None = None


class LiveDeploymentAccountUpdateRequest(BaseModel):
    """Payload for re-pointing a deployment at a different broker account."""

    account_id: str
    # Re-pointing is refused while the deployment is ACTIVE: the running
    # listener and its adapter still hold the old account, so the row would move
    # while real orders keep reaching the previous one. Pause first.
    #
    # A lease that expired without a release means the broker outcome was never
    # observed. That is not "nothing was in flight", so the re-point is refused
    # unless the operator confirms they checked the old account. The same goes
    # for a pending entry that may still rest there (#835).
    acknowledge_unreconciled_submissions: bool = False
    # Re-pointing moves which account real orders reach. Required.
    confirmation: LiveControlConfirmation | None = None


class LiveSignal(BaseModel):
    """Intent emitted by strategy logic before broker execution."""

    id: UUID = Field(default_factory=uuid4)
    deployment_id: str
    symbol: str
    action: Literal["buy", "sell"]
    theoretical_price: float
    timestamp: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)


#: Verdicts for `LiveExecution.actual_price_observed`.
#:
#: `observed`             a finite, positive price was read for THIS fill from the broker payload.
#: `derived`              a finite, positive price computed from broker-stated prices rather than
#:                        stated for this fill: Alpaca's order-level `filled_avg_price` on a
#:                        single-fill order, or a reconciled remainder derived from it (#124).
#:                        Usable, but it is arithmetic, not a quote - hence its own label.
#: `sent_bad`             the broker stated a price and it is unusable (zero, negative, non-finite).
#: `absent`               the broker stated no price at all on any field the resolver reads.
#: `derived_unavailable`  the broker stated the order's average, but this fill's own price could
#:                        not be derived honestly (an unpriced sibling leg, or an implausible
#:                        result). The QUANTITY is real and recorded; the stored price is 0.0.
PRICE_OBSERVED = "observed"
PRICE_DERIVED = "derived"
PRICE_SENT_BAD = "sent_bad"
PRICE_ABSENT = "absent"
PRICE_DERIVED_UNAVAILABLE = "derived_unavailable"

#: Verdicts that vouch for the stored price. `None` is a row written before the column existed.
#: Anything else - a typo, a verdict added later without updating the readers - is not a price.
USABLE_PRICE_VERDICTS = frozenset({PRICE_OBSERVED, PRICE_DERIVED})


def execution_price_is_usable(price: Any, verdict: Any) -> bool:
    """Whether a stored execution price may be used as a price.

    Allowlist: only no verdict (legacy row), `observed` and `derived` qualify, so `sent_bad`,
    `absent`, `derived_unavailable` and any unknown or misspelled verdict fail closed.
    Also False for a missing, non-finite or non-positive number whatever its verdict - a legacy row
    (no verdict) stored at 0.0 is no more a price than a `sent_bad` one.
    """
    if verdict is not None and (
        not isinstance(verdict, str) or verdict not in USABLE_PRICE_VERDICTS
    ):
        return False
    if price is None or isinstance(price, bool):
        return False
    try:
        number = float(price)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0.0


def _commission_input_repr(value: object) -> str:
    """``repr`` that cannot itself fail: a huge int exceeds the int->str digit limit."""
    try:
        return repr(value)
    except Exception:
        return f"<{type(value).__name__}>"


def validate_commission_cost(value: float | None) -> float | None:
    """The ``live_executions.commission`` write guard (#285): a charge is a positive cost.

    ``None`` is "fee not known yet" (#124) and ``0.0`` a known zero; both pass through. A
    negative or non-finite value is refused because net PnL is ``gross - commission``
    everywhere, so a wrong sign silently flips it. Broker-signed cash flows are converted
    with ``live_runner.base_adapter.commission_from_signed_cash_flow`` before they get
    here - that helper decides the sign, this guard decides what may be stored. A broker
    rebate therefore cannot be stored as a negative cost: the cTrader adapter maps it to
    ``None`` (fee unknown) before it reaches this guard.

    Runs in ``mode="before"`` on the field, so ``True`` and numeric strings like ``"1.5"``
    are refused here instead of being silently coerced to ``1.0``/``1.5`` first.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(
            f"commission must be a finite number, got {_commission_input_repr(value)}"
        )
    try:
        finite = math.isfinite(value)
    except (TypeError, OverflowError):
        # TypeError: not a number at all (e.g. a string). OverflowError: a huge int
        # too large to convert to float - still not a storable commission.
        raise ValueError(
            f"commission must be a finite number, got {_commission_input_repr(value)}"
        ) from None
    if not finite:
        raise ValueError(f"commission must be finite, got {value!r}")
    if value < 0:
        raise ValueError(f"commission must be a non-negative cost, got {value!r}")
    return value


def usable_pip_value(value: object) -> float | None:
    """``value`` as a finite positive money scale, or None (#784)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0 else None


class LiveExecution(BaseModel):
    """Execution fill received from broker for a previously emitted signal."""

    id: UUID = Field(default_factory=uuid4)
    signal_id: UUID
    actual_price: float
    filled_qty: float
    # The fill's fee in account currency (USD), or ``None`` when it is not known (#124).
    #
    # ``0.0`` is a *known* zero (Alpaca equities are commission-free) and ``None`` is "the broker
    # has not told us yet": Alpaca reports crypto fees only as ``CFEE`` account activities
    # posted in batches after the fill, so at fill time the fee is unknown and a later
    # backfill fills it in. The field is required on
    # purpose - an adapter must decide which of the two it has, rather than inherit a default
    # zero that silently overstates net PnL. Readers treat ``None`` as "net PnL incomplete".
    #
    # Non-negative by construction (#285): a charge is stored as a positive cost and a wrong
    # sign would silently flip ``gross - commission`` net PnL, so the field validator refuses
    # a negative or non-finite value instead of storing it.
    commission: float | None
    timestamp: datetime
    broker_order_id: str
    dedupe_key: str | None = None

    # The broker's own per-fill identifier, where it has one. cTrader calls it `dealId`; Alpaca's
    # equivalent is not populated yet.
    #
    # Stored because the dedupe key alone cannot answer the question it was built to answer. The key
    # is a string our own code assembled, so "were these two rows the same broker fill?" cannot be
    # answered afterwards without parsing it back out of that string - and when two equal-sized
    # fills on one order collide, that parse is the only evidence there is. Measured: one stored
    # signal produced two execution rows 2 ms apart at an identical price, and `live_executions`
    # carried nothing that could distinguish two real partial fills from one fill counted twice.
    #
    # Recording it decides nothing and changes no behaviour. It makes the decision *possible*.
    broker_fill_id: int | None = None

    # The broker's per-position identifier the fill belongs to, where the broker has one
    # (cTrader `deal.positionId`; Alpaca leaves it unset). On a hedging book every entry opens
    # its own position, so this is the cheapest exact record of which position an entry opened -
    # the exit resolver prefers it over re-deriving the mapping with an order-list read (#422).
    #
    # Same contract as `broker_fill_id`: recorded evidence, not a constraint - nullable,
    # unindexed, and rows written before the column existed carry no verdict and fall back to
    # the resolver.
    broker_position_id: int | None = None

    # Whether `actual_price` is a price the broker actually stated: `observed`, `sent_bad`,
    # `absent`, and for prices computed from broker data `derived` / `derived_unavailable` (#124,
    # see the verdict constants above).
    #
    # `actual_price` cannot carry that distinction. A resolver that returns `0.0` for "could not
    # be read" produces the same stored value whether the broker omitted `executionPrice` or
    # explicitly sent zero, and a reader of the row cannot tell either from a genuine price that
    # happens to be zero. Any PnL derived from such a row is meaningless, and until this column
    # existed nothing said which rows those were.
    #
    # `0.0` is never `observed`: a non-positive or non-finite price is `sent_bad`, and a missing
    # one is `absent`. Nullable because rows written before this column existed carry no verdict -
    # which is different from a verdict of `observed`. Both cTrader and Alpaca (#124) classify.
    actual_price_observed: str | None = None

    # Order context for the slippage decomposition (#134). `order_type` is the
    # broker's own type label for the order this fill belongs to (e.g.
    # "market", "MARKET", "LIMIT"); `requested_qty` is the quantity the order
    # asked for, in the same qty units as `filled_qty`, so a row can show
    # requested vs filled without joining back to the order. Both are read
    # from the broker payload when it states them and stay ``None`` when it
    # does not - a fill is never given an invented order type or quantity.
    order_type: str | None = None
    requested_qty: float | None = None

    # The account-currency value of ONE `filled_qty` unit per 1.0 price move
    # (#784) - the same quantity `LivePipValue.value` carries for sizing
    # (`live_runner/base_adapter.py::LivePipValue`). cTrader `filled_qty` is in
    # 0.01-lot units, so `(price - avg) * qty` is not account currency until it
    # is multiplied by this; Alpaca's is 1.0 (one share/coin, USD account).
    #
    # Written best-effort where the fill is booked: ``None`` means "no trusted
    # value was available" (every row predating the column, or a failed lookup),
    # which readers must treat as UNKNOWN money - never a wrong number and
    # never an implied 1.0 on a broker whose unit is not one.
    pip_value: float | None = None

    @field_validator("commission", mode="before")
    @classmethod
    def _commission_is_a_non_negative_cost(cls, value: float | None) -> float | None:
        return validate_commission_cost(value)

    @field_validator("pip_value", mode="before")
    @classmethod
    def _pip_value_is_a_positive_number(cls, value: float | None) -> float | None:
        """Same fail-closed rule as ``commission``: a scale that is not a
        finite positive number would silently corrupt every PnL derived from
        the row, so it is refused at construction instead of stored."""
        if value is not None and usable_pip_value(value) is None:
            raise ValueError(f"pip_value must be a finite positive number, got {value!r}")
        return value


class LiveBalanceRecord(BaseModel):
    """Periodic balance/equity snapshot for a live broker account."""

    id: UUID = Field(default_factory=uuid4)
    account_id: str
    timestamp: datetime
    balance: float
    equity: float


class LiveLossBreakerRecord(BaseModel):
    """Persisted loss circuit-breaker state for one scope (#301).

    One row per scope: ``account:<account_id>`` covers every deployment on the
    account and observes the broker account's equity; ``deployment:<id>``
    covers that deployment alone and observes a synthetic equity anchored at
    first observation - ``equity_anchor + own trading P&L`` - so the scope
    moves only with its own deployment's P&L and is immune to P&L no
    deployment owns, deposits/withdrawals and other deployments' P&L.
    ``day_start_equity``/``peak_equity``/``last_equity`` are always in the
    scope's own equity units.

    ``equity_anchor`` is the deployment scope's anchored base: the scope's
    equity with its own P&L removed (``scope_equity - own_pnl``), captured on
    the first anchored observation and shifted by ``reset_live_loss_breaker_drawdown``
    so an operator reset re-bases the series. It is ``None`` for account
    scopes and for deployment rows written before the anchor existed; such a
    row anchors on its next observation, continuing from its last observed
    equity so migration itself cannot trip the breaker.

    ``utc_day`` is the UTC day ``day_start_equity`` belongs to; the daily
    breaker re-bases automatically when it changes. ``peak_equity`` is the
    high-water mark the drawdown breaker measures from: it rises with every
    observation and is re-based only by the explicit operator reset
    (``reset_live_loss_breaker_drawdown``). ``*_breached`` flags latch: the
    daily one clears on the day rollover, the drawdown one until
    ``reset_live_loss_breaker_drawdown``.
    """

    scope: str
    account_id: str
    utc_day: str
    day_start_equity: float
    peak_equity: float
    daily_breached: bool = False
    drawdown_breached: bool = False
    last_equity: float | None = None
    last_observed_at: datetime | None = None
    # Deployment scopes only: the anchored base the synthetic equity is
    # measured from (``last_equity = equity_anchor + own trading P&L`` at the
    # anchoring observation). ``None`` on account scopes and on deployment
    # rows that have not anchored yet.
    equity_anchor: float | None = None
    # JSON detail of the most recent breach latch (kind, equity, threshold,
    # observed loss/drawdown fraction, UTC instant) for `status` output.
    breach_detail: dict[str, Any] | None = None


# ─── Portfolio models ──────────────────────────────────────────────────────────


class PortfolioComponent(BaseModel):
    """A weighted strategy component inside a multi-strategy portfolio."""

    strategy_name: str = ""
    symbol: str = ""
    timeframe: str = "1h"
    weight: float = 1.0
    risk_config: dict[str, Any] = Field(default_factory=dict)
    settings: dict[str, Any] = Field(default_factory=dict)
    backtest_id: str | None = None


class Portfolio(BaseModel):
    """Persisted portfolio payload shared across API and storage layers."""

    id: str
    name: str = "Untitled"
    created_at: str = ""
    account_capital: float = 100_000.0
    components: list[PortfolioComponent] = Field(default_factory=list)
    combined_stats: dict[str, Any] = Field(default_factory=dict)
    combined_equity: list[dict[str, Any]] = Field(default_factory=list)
    strategy_contributions: list[dict[str, Any]] = Field(default_factory=list)
    component_contributions: list[dict[str, Any]] = Field(default_factory=list)
    trades: list[dict[str, Any]] = Field(default_factory=list)


# ─── Timeframe constants ────────────────────────────────────────────────────

# The timeframe vocabulary is defined once in ``shared.constants`` and
# re-exported here so execution-path modules keep importing
# ``shared.models.VALID_TIMEFRAMES``: monthly data is downloadable and
# analysable but refused on the execution paths. This is the import
# execution-path code must use - ``shared.constants.STORE_TIMEFRAMES``
# still contains the variable-duration tokens. Derived from the store set
# so the two cannot silently drift; a test pins the exclusion (#514).
STORE_TIMEFRAMES = _tf_constants.STORE_TIMEFRAMES
VALID_TIMEFRAMES = _tf_constants.VALID_TIMEFRAMES
VARIABLE_DURATION_TIMEFRAMES = _tf_constants.VARIABLE_DURATION_TIMEFRAMES
_VARIABLE_DURATION_TIMEFRAMES = _tf_constants.VARIABLE_DURATION_TIMEFRAMES
_FIXED_DURATION_TIMEFRAMES = _tf_constants.FIXED_DURATION_TIMEFRAMES

VALID_DIRECTIONS = ("LONG", "SHORT")


class TradeContractError(ValueError):
    """A ``Trade`` violates its contract (direction outside ``VALID_DIRECTIONS``).

    A ``ValueError`` subclass so existing callers keep working; readers of
    stored results can catch exactly this instead of every ``ValueError``.
    """

# Spellings a strategy may use for a per-entry direction. Wider than
# VALID_DIRECTIONS because signal frames commonly carry lower-case or +1/-1.
_LONG_DIRECTION_SPELLINGS = ("LONG", "long", 1)
_SHORT_DIRECTION_SPELLINGS = ("SHORT", "short", -1)


def normalize_direction_value(value: Any) -> str:
    """Map a strategy's per-entry direction value to LONG/SHORT, or raise (#123).

    Anything outside the explicit spellings (NaN/None/``pd.NA`` at an entry
    bar, ``0``, booleans incl. ``np.bool_``, ``"BUY"``, a typo) raises
    ``ValueError`` instead of silently becoming LONG.
    """
    if isinstance(value, bool) or type(value).__name__ in ("bool", "bool_"):
        raise ValueError(f"unknown trade direction value {value!r} at an entry bar")
    try:
        if value in _SHORT_DIRECTION_SPELLINGS:
            return "SHORT"
        if value in _LONG_DIRECTION_SPELLINGS:
            return "LONG"
    except (TypeError, ValueError):  # e.g. pd.NA has no truth value
        pass
    raise ValueError(f"unknown trade direction value {value!r} at an entry bar")


# ─── Exit ────────────────────────────────────────────────────────────────────


@dataclass
class TradeExit:
    """A single (partial) exit from a position."""

    time: str  # ISO 8601 UTC
    price: float
    quantity: float
    pnl: float | None = None  # PnL for this partial exit
    reason: str | None = None  # e.g. "stop_loss", "tp1", "trailing_stop"
    fees: float | None = None
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"time": self.time, "price": self.price, "quantity": self.quantity}
        if self.pnl is not None:
            d["pnl"] = self.pnl
        if self.reason is not None:
            d["reason"] = self.reason
        if self.fees is not None:
            d["fees"] = self.fees
        if self.tags:
            d["tags"] = self.tags
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TradeExit:
        return cls(
            time=d["time"],
            price=d["price"],
            quantity=d["quantity"],
            pnl=d.get("pnl"),
            reason=d.get("reason"),
            fees=d.get("fees"),
            tags=d.get("tags", []),
        )


# ─── Trade ───────────────────────────────────────────────────────────────────


@dataclass
class Trade:
    """One position from entry to full close. Supports partial exits."""

    id: int
    symbol: str
    direction: str  # "LONG" or "SHORT"
    entry_time: str  # ISO 8601 UTC
    entry_price: float
    quantity: float  # total quantity at entry
    exits: list[TradeExit]  # at least 1 element
    pnl: float  # gross PnL (sum over all exits)

    # Optional fields
    position_size: float | None = None
    risk_amount: float | None = None
    risk_percent: float | None = None
    exit_reason: str | None = None
    pnl_pct: float | None = None
    # Total fees over entry and all exits. A positive cost:
    # net_pnl == pnl - fees, so a rebate (a net swap credit) is negative.
    fees: float | None = None
    net_pnl: float | None = None
    r_multiple: float | None = None
    mae: float | None = None  # Max Adverse Excursion
    mfe: float | None = None  # Max Favorable Excursion
    holding_bars: int | None = None  # entry to last exit
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    stop_loss: float | None = None
    take_profit: float | None = None

    def __post_init__(self) -> None:
        # #123: no case normalisation and no guessing. Anything outside
        # VALID_DIRECTIONS used to read as SHORT through ``direction_sign``
        # (and as LONG through several engine comparisons), flipping PnL sign.
        if self.direction not in VALID_DIRECTIONS:
            raise TradeContractError(
                f"direction must be one of {VALID_DIRECTIONS}, got {self.direction!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "symbol": self.symbol,
            "direction": self.direction,
            "entry_time": self.entry_time,
            "entry_price": self.entry_price,
            "quantity": self.quantity,
            "exits": [e.to_dict() for e in self.exits],
            "pnl": self.pnl,
        }
        # Only include optional fields if set
        for fld in (
            "position_size",
            "risk_amount",
            "risk_percent",
            "exit_reason",
            "pnl_pct",
            "fees",
            "net_pnl",
            "r_multiple",
            "mae",
            "mfe",
            "holding_bars",
            "stop_loss",
            "take_profit",
        ):
            val = getattr(self, fld)
            if val is not None:
                d[fld] = val
        if self.tags:
            d["tags"] = self.tags
        if self.meta:
            d["meta"] = self.meta
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Trade:
        return cls(
            id=d["id"],
            symbol=d["symbol"],
            direction=d["direction"],
            entry_time=d["entry_time"],
            entry_price=d["entry_price"],
            quantity=d["quantity"],
            exits=[TradeExit.from_dict(e) for e in d["exits"]],
            pnl=d["pnl"],
            position_size=d.get("position_size"),
            risk_amount=d.get("risk_amount"),
            risk_percent=d.get("risk_percent"),
            exit_reason=d.get("exit_reason"),
            pnl_pct=d.get("pnl_pct"),
            fees=d.get("fees"),
            net_pnl=d.get("net_pnl"),
            r_multiple=d.get("r_multiple"),
            mae=d.get("mae"),
            mfe=d.get("mfe"),
            holding_bars=d.get("holding_bars"),
            tags=d.get("tags", []),
            meta=d.get("meta", {}),
            stop_loss=d.get("stop_loss"),
            take_profit=d.get("take_profit"),
        )

    @property
    def is_winner(self) -> bool:
        return self.pnl > 0

    @property
    def last_exit_time(self) -> str:
        """Time of the final exit.

        Raises ValueError for a trade without exits (#123): an open or
        malformed trade has no exit time, and the old fallback to
        ``entry_time`` made it look like a zero-duration closed trade.
        """
        if not self.exits:
            raise ValueError(f"trade {self.id} has no exits; last_exit_time is undefined")
        return self.exits[-1].time

    @property
    def direction_sign(self) -> int:
        # #123: exhaustive and strict - never default to SHORT for a value
        # that is not in VALID_DIRECTIONS (including after a field mutation).
        if self.direction == "LONG":
            return 1
        if self.direction == "SHORT":
            return -1
        raise TradeContractError(
            f"direction must be one of {VALID_DIRECTIONS}, got {self.direction!r}"
        )


# ─── Equity point ────────────────────────────────────────────────────────────


@dataclass
class EquityPoint:
    time: str
    equity: float

    def to_dict(self) -> dict[str, Any]:
        return {"time": self.time, "equity": self.equity}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EquityPoint:
        return cls(time=d["time"], equity=d["equity"])


# ─── Backtest metadata ──────────────────────────────────────────────────────


#: ``signal_exit_fill`` of a persisted record that does not carry the key.
#: Every reader (``BacktestMeta.from_dict``, the SQLite record loader, the
#: optimizer's base-runtime reconstruction) must use this one value: before
#: the 2026-11-13 next-open decision the default was ``"close"`` and
#: ``to_dict`` omitted the key when it held that default, so a missing key
#: means the record was produced with signal exits filled at the signal
#: bar's close. Reading it as ``"next_open"`` would re-run (e.g. re-optimise)
#: a legacy result under a different exit model than its stored stats.
LEGACY_SIGNAL_EXIT_FILL = "close"


def backtest_duration_days(start_date: str, end_date: str) -> int:
    """Whole days between two configured bounds; 0 on any parse failure.

    Shared by the engine adapters that stamp ``BacktestMeta.duration_days`` —
    a malformed configured date must degrade to 0, never fail the run (RUN-D03).

    Both bounds accept either a whole date (``YYYY-MM-DD``) or an ISO-8601 UTC
    datetime: the elapsed span is measured, so a date-only end keeps its exact
    historical meaning (a whole-day difference, as a date subtraction gives)
    while a sub-day job-spec range (#556) measures its real duration instead of
    degrading to 0. Naive datetimes are read as UTC, offsets are normalised
    first, and the span is truncated to whole days.
    """
    try:
        start = datetime.fromisoformat(str(start_date).strip().replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(end_date).strip().replace("Z", "+00:00"))
    except Exception as exc:  # except-kind: best-effort - bad dates yield duration_days=0
        # The degradation is deliberate (RUN-D03: a bad date must never fail a
        # run) but it is not invisible: the stored ``duration_days: 0`` is
        # otherwise indistinguishable from a real zero-length window, and the
        # viewer reports it.
        logger.warning(
            "Unparseable backtest bound(s) %r/%r; duration_days degrades to 0 (%s)",
            start_date,
            end_date,
            exc,
        )
        return 0
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    else:
        start = start.astimezone(timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    else:
        end = end.astimezone(timezone.utc)
    # No guard around the subtraction: both operands are timezone-aware
    # datetimes at this point, so ``end - start`` cannot raise. The parse
    # failures this function must degrade from were caught above.
    span = (end - start).days
    # Inverted bounds are a configuration error, not a negative duration:
    # ``duration_days`` is reported in the viewer and read by consumers that
    # treat it as a measured span, so it never goes negative. RUN-D03 forbids
    # failing the run over a bad date, so this degrades too - but it is not
    # silent: a real window and a typo would otherwise both read 0.
    if span < 0:
        logger.warning(
            "Inverted backtest bounds %r/%r; duration_days reports 0 instead of %d",
            start_date,
            end_date,
            span,
        )
    return max(span, 0)


@dataclass
class BacktestMeta:
    """Metadata about a backtest run."""

    id: str  # unique id, e.g. "mr-rsi2-sp500-20260224-143022"
    created_at: str  # ISO 8601 UTC
    engine: str  # "native" (stored artifacts may carry removed engine names)

    # Strategie(n) — kann eine oder mehrere sein
    strategies: list[str] = field(default_factory=list)  # Namen der Strategien

    # Backtest-Zeitraum
    backtest_start: str = ""  # "2021-01-01"
    backtest_end: str = ""  # "2025-06-30"
    duration_days: int = 0
    total_bars: int = 0

    # Daten-Info
    data: dict = field(default_factory=dict)
    # {
    #     "timeframes": ["1h"],         # oder ["1h", "1d"] für Multi-TF
    #     "symbols": ["AAPL", "MSFT"],
    #     "universe": "sp500" | "forex-majors" | "custom" | "",
    #     "source": "yfinance" | "dukascopy" | "huggingface" | "alpaca",
    # }

    # Capital
    initial_capital: float = 100_000.0
    currency: str = "USD"
    risk_per_trade_pct: float | None = None
    max_position_exposure_pct: float | None = None
    max_leverage: float | None = None
    modeling_resolution: str = "main_timeframe"
    # Fill convention for signal-driven exits, as simulated by the engine that
    # produced the record. ``None`` means "not modelled by this platform" —
    # imported/external results (LEAN, StockKit, QC/validation imports, demo
    # seeds) whose exit fills come from the source system, not from a platform
    # engine, must NOT inherit the native ``next_open`` default. Engines that
    # simulate the fills record the mode explicitly; ``BacktestMeta.to_dict``
    # always writes the key (``null`` when unset) so a missing key keeps its
    # legacy ``"close"`` meaning for pre-2026-11-13 records.
    signal_exit_fill: str | None = None
    allow_fallback_stop: bool = True
    reject_missing_stop: bool = False
    require_explicit_column_roles: bool = False

    # Parameter (strategie-spezifisch)
    parameters: dict = field(default_factory=dict)

    # Tags für den Backtest selbst (nicht Strategie)
    tags: list[str] = field(default_factory=list)
    # z.B. ["paper-test", "optimized", "walk-forward", "multi-strategy"]

    # Notizen
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "created_at": self.created_at,
            "engine": self.engine,
            "strategies": self.strategies,
            "backtest_start": self.backtest_start,
            "backtest_end": self.backtest_end,
            "initial_capital": self.initial_capital,
        }
        if self.duration_days:
            d["duration_days"] = self.duration_days
        if self.total_bars:
            d["total_bars"] = self.total_bars
        if self.data:
            d["data"] = self.data
        if self.currency != "USD":
            d["currency"] = self.currency
        for name in (
            "risk_per_trade_pct",
            "max_position_exposure_pct",
            "max_leverage",
        ):
            value = getattr(self, name)
            if value is not None:
                d[name] = value
        if self.modeling_resolution != "main_timeframe":
            d["modeling_resolution"] = self.modeling_resolution
        d["signal_exit_fill"] = self.signal_exit_fill
        if not self.allow_fallback_stop:
            d["allow_fallback_stop"] = False
        if self.reject_missing_stop:
            d["reject_missing_stop"] = True
        if self.require_explicit_column_roles:
            d["require_explicit_column_roles"] = True
        if self.parameters:
            d["parameters"] = self.parameters
        if self.tags:
            d["tags"] = self.tags
        if self.notes:
            d["notes"] = self.notes
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BacktestMeta:
        return cls(
            id=d["id"],
            created_at=d["created_at"],
            engine=d["engine"],
            strategies=d.get("strategies", []),
            backtest_start=d.get("backtest_start", ""),
            backtest_end=d.get("backtest_end", ""),
            duration_days=d.get("duration_days", 0),
            total_bars=d.get("total_bars", 0),
            data=d.get("data", {}),
            initial_capital=d.get("initial_capital", 100_000.0),
            currency=d.get("currency", "USD"),
            risk_per_trade_pct=d.get("risk_per_trade_pct"),
            max_position_exposure_pct=d.get("max_position_exposure_pct"),
            max_leverage=d.get("max_leverage"),
            modeling_resolution=d.get("modeling_resolution", "main_timeframe"),
            # Missing key = record from before the 2026-11-13 next-open decision.
            signal_exit_fill=d.get("signal_exit_fill", LEGACY_SIGNAL_EXIT_FILL),
            allow_fallback_stop=d.get("allow_fallback_stop", True),
            reject_missing_stop=d.get("reject_missing_stop", False),
            require_explicit_column_roles=d.get("require_explicit_column_roles", False),
            parameters=d.get("parameters", {}),
            tags=d.get("tags", []),
            notes=d.get("notes", ""),
        )


# ─── Indicator series (optional, for viewer overlays) ─────────────────────────


@dataclass
class IndicatorSeries:
    """Time-series indicator data for viewer display.

    - type "overlay": drawn on the main price chart (EMA, SMA, SuperTrend, …)
    - type "panel":   separate sub-panel below chart (RSI, MACD, …) — Phase 3 rendering

    ``style`` is a dict with optional keys:
        color  (str)  — CSS color, e.g. "#58a6ff"
        width  (int)  — line width in px, default 1
        dash   (str)  — "solid" | "dashed" | "dotted", default "solid"
    """

    name: str
    type: str  # "overlay" | "panel"
    data: list[dict[str, Any]]  # [{"time": "ISO8601", "value": float}, ...]
    style: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type, "data": self.data, "style": self.style}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> IndicatorSeries:
        return cls(name=d["name"], type=d["type"], data=d.get("data", []), style=d.get("style", {}))


@dataclass
class BacktestStats:
    """Canonical backtest statistics shared across runner and viewer layers."""

    total_trades: int = 0
    winners: int = 0
    losers: int = 0
    win_rate: float = 0.0
    profit_factor: float | None = None
    # `total_pnl`/`total_return`/`max_drawdown_pct` are null when the curve's
    # endpoint is not a finite number (ruin by an unreadable/NaN/inf point): the
    # figure is unmeasurable, and each is named in `undefined_metrics` then.
    total_pnl: float | None = 0.0
    avg_winner: float = 0.0
    avg_loser: float = 0.0
    max_consecutive_wins: int = 0
    max_consecutive_losses: int = 0
    avg_holding_bars: float | None = None
    max_drawdown_pct: float | None = 0.0
    max_drawdown_duration: int = 0
    sharpe_ratio: float | None = 0.0
    sortino_ratio: float | None = 0.0
    calmar_ratio: float | None = 0.0
    cagr: float | None = 0.0
    total_return: float | None = 0.0
    psr: float | None = None
    p_value: float | None = 1.0
    extras: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "total_trades": self.total_trades,
            "winners": self.winners,
            "losers": self.losers,
            "win_rate": self.win_rate,
            "profit_factor": self.profit_factor,
            "total_pnl": self.total_pnl,
            "avg_winner": self.avg_winner,
            "avg_loser": self.avg_loser,
            "max_consecutive_wins": self.max_consecutive_wins,
            "max_consecutive_losses": self.max_consecutive_losses,
            "max_drawdown_pct": self.max_drawdown_pct,
            "max_drawdown_duration": self.max_drawdown_duration,
            "sharpe_ratio": self.sharpe_ratio,
            "sortino_ratio": self.sortino_ratio,
            "calmar_ratio": self.calmar_ratio,
            "cagr": self.cagr,
            "total_return": self.total_return,
            "p_value": self.p_value,
        }
        if self.avg_holding_bars is not None:
            data["avg_holding_bars"] = self.avg_holding_bars
        # PSR is omitted when never computed. A ruined run (#132) publishes it
        # as an explicit null instead, so the payload says "undefined by ruin"
        # rather than looking like an artifact that never carried the metric.
        if self.psr is not None or self.extras.get("ruined") is True:
            data["psr"] = self.psr
        data.update(self.extras)
        return data

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BacktestStats":
        field_names = {item.name for item in dataclass_fields(cls) if item.name != "extras"}
        payload = {key: value for key, value in d.items() if key in field_names}
        payload["extras"] = {key: value for key, value in d.items() if key not in field_names}
        return cls(**payload)


def resolve_defined_stat(
    stats: dict[str, Any] | None,
    key: str,
    default: float | None = None,
) -> float | None:
    """Resolve a stat, honouring the producer's ``undefined_metrics`` list.

    The convention is that a quantity which could not be computed is *named* in
    ``undefined_metrics`` and its value omitted, so an absent number is never
    readable as a real one. ``dict.get(key, 0)`` silently undoes that: it cannot
    tell "computed as zero" from "never computed" and returns 0 for the omitted
    key.

    It lives here rather than in the database or viewer layer because the
    convention belongs to the data model and every consumer has to apply it the
    same way. It has already bitten twice - once for PSR, where the default was
    the *worst* attainable value, and once for the portfolio combined stats -
    each time because the default was applied somewhere new.
    """
    if not isinstance(stats, dict):
        return default
    undefined = stats.get("undefined_metrics")
    if isinstance(undefined, (list, tuple, set)) and key in undefined:
        return None
    value = stats.get(key, default)
    return default if value is None else value


@dataclass
class PortfolioStats:
    """Canonical portfolio statistics for persisted combined portfolio metrics."""

    sharpe: float = 0.0
    sortino: float = 0.0
    cagr: float = 0.0
    max_drawdown: float = 0.0
    net_profit: float = 0.0
    win_rate: float = 0.0
    profit_factor: float | None = None
    calmar: float = 0.0
    total_return: float = 0.0
    max_drawdown_duration: int = 0
    psr: float | None = None
    # `1.0` is the worst attainable p-value, not a neutral default: a portfolio
    # whose p-value was never computed must stay absent instead of reading as a
    # measured result.
    p_value: float | None = None
    correlation_matrix: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "sharpe": self.sharpe,
            "sortino": self.sortino,
            "cagr": self.cagr,
            "max_drawdown": self.max_drawdown,
            "net_profit": self.net_profit,
            "win_rate": self.win_rate,
            "profit_factor": self.profit_factor,
            "calmar": self.calmar,
            "total_return": self.total_return,
            "max_drawdown_duration": self.max_drawdown_duration,
            "p_value": self.p_value,
            "correlation_matrix": self.correlation_matrix,
        }
        if self.psr is not None:
            data["psr"] = self.psr
        data.update(self.extras)
        return data

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PortfolioStats":
        field_names = {item.name for item in dataclass_fields(cls) if item.name != "extras"}
        payload = {key: value for key, value in d.items() if key in field_names}
        payload["extras"] = {key: value for key, value in d.items() if key not in field_names}
        return cls(**payload)


# ─── Complete backtest result ────────────────────────────────────────────────


#: ``meta.data`` key set when a stored equity curve was compacted for storage.
#: ``result.stats`` were computed from the full curve, which is gone: they must
#: not be recomputed from what is left.
EQUITY_STORAGE_META_KEY = "equity_storage"


@dataclass
class BacktestResult:
    """Complete backtest output: meta + trades + optional equity_curve + stats."""

    meta: BacktestMeta
    trades: list[Trade]
    equity_curve: list[EquityPoint] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    indicators: list[IndicatorSeries] = field(default_factory=list)
    drawings: list[dict[str, Any]] = field(default_factory=list)
    equity_evidence_status: Literal["unknown", "available", "missing"] = "unknown"

    def _derived_equity_evidence_status(self) -> Literal["unknown", "available", "missing"]:
        """Equity evidence status derived from the curve currently attached.

        The status is derived in ``__post_init__``, but the curve can be attached
        afterwards (the daily-equity builder does exactly that).  Reading the raw
        attribute at serialization time then produced artifacts that contradicted
        their own curve, and reloading such a file reported ``available`` while the
        writer had written nothing at all.
        """
        if self.equity_curve and self.equity_evidence_status == "unknown":
            return "available"
        if not self.equity_curve and self.equity_evidence_status == "available":
            # The curve that made the status "available" was detached again
            # (an empty fallback curve): the claim no longer has evidence.
            return "unknown"
        return self.equity_evidence_status

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name == "equity_curve":
            # Keep the in-memory attribute in step with what ``to_dict`` will
            # write. The daily-equity builder attaches the curve after
            # construction, and readers of the attribute (the validation
            # reports) used to see "unknown" next to a result that serialized as
            # "available".
            super().__setattr__("equity_evidence_status", self._derived_equity_evidence_status())

    def __post_init__(self) -> None:
        if self.equity_evidence_status == "available" and not self.equity_curve:
            raise ValueError("equity_evidence_status=available requires an equity curve")
        self.equity_evidence_status = self._derived_equity_evidence_status()

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "meta": self.meta.to_dict(),
            "trades": [t.to_dict() for t in self.trades],
        }
        if self.equity_curve:
            d["equity_curve"] = [e.to_dict() for e in self.equity_curve]
        if self.stats:
            d["stats"] = self.stats
        if self.indicators:
            d["indicators"] = [i.to_dict() for i in self.indicators]
        if self.drawings:
            d["drawings"] = self.drawings
        # In-place edits of the curve (append/clear) bypass ``__setattr__``, so
        # the attribute is re-synchronised with the value written here.
        evidence_status = self._derived_equity_evidence_status()
        self.equity_evidence_status = evidence_status
        if evidence_status != "unknown":
            d["equity_evidence_status"] = evidence_status
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BacktestResult:
        return cls(
            meta=BacktestMeta.from_dict(d["meta"]),
            trades=[Trade.from_dict(t) for t in d.get("trades", [])],
            equity_curve=[EquityPoint.from_dict(e) for e in d.get("equity_curve", [])],
            stats=d.get("stats", {}),
            indicators=[IndicatorSeries.from_dict(i) for i in d.get("indicators", [])],
            drawings=d.get("drawings", []),
            equity_evidence_status=d.get("equity_evidence_status", "unknown"),
        )

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> BacktestResult:
        return cls.from_dict(json.loads(text))

    def save(self, path: str | Path) -> Path:
        """Save to JSON file. Returns the path written to."""
        p = Path(path).resolve()
        write_text_atomically(p, self.to_json())
        logger.info("Saved backtest result to %s", p)
        return p

    @classmethod
    def load(cls, path: str | Path, *, root: str | Path | None = None) -> BacktestResult:
        """Load from JSON file.

        ``root`` optionally confines the read: the resolved path must stay
        inside the resolved root, so a caller that builds ``path`` from an
        identifier cannot be walked out of its data directory (#230). Without
        ``root`` the path is taken as given, which is what the CLI callers
        need.
        """
        p = Path(path)
        if root is not None:
            # S8707: the unconfined branch is intentional — CLI callers pass
            # operator-chosen paths, and only viewer id-derived paths pass
            # root= to confine the read to their data directory (#230).
            # Resolved first so a relative path keeps its old meaning (cwd-
            # relative), then checked with the shared containment helper. The
            # root itself is allowed here because the is_file() check below
            # answers a directory with FileNotFoundError, as before.
            resolved = p.resolve()
            try:
                p = safe_join(root, resolved, allow_absolute=True, allow_base=True)
            except PathContainmentError as exc:
                raise ValueError(f"Backtest result path escapes root {root}: {path}") from exc
        if not p.is_file():
            raise FileNotFoundError(f"Backtest result file not found: {path}")
        return cls.from_json(p.read_text(encoding="utf-8"))

    @property
    def filename(self) -> str:
        """Generate filename: {strategy}_{engine}_{YYYYMMDD-HHmmss}.json"""
        try:
            dt = datetime.fromisoformat(self.meta.created_at.replace("Z", "+00:00"))
            ts = dt.strftime("%Y%m%d-%H%M%S")
        except (ValueError, AttributeError):
            ts = "unknown"
        strategy_name = self.meta.strategies[0] if self.meta.strategies else "unknown"
        return f"{strategy_name}_{self.meta.engine}_{ts}.json"
