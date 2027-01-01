"""The native TradeEngine: bar-by-bar order lifecycle and position accounting.

Responsibilities kept here (single class, single responsibility axis: the
bar simulation loop):
- pending-order creation/fill (market/limit/stop/stop-limit)
- stop and take-profit monitoring incl. intrabar first-trigger resolution
- position sizing via the risk engine
- partial closes, trade finalization, equity accounting

Presentation (indicator series, result payload assembly) lives in
``runner/engine_pkg/result.py``; execution-model documentation in
``runner/engine_pkg/execution_model.py``; dataclasses in
``runner/engine_pkg/orders.py``.
"""

from __future__ import annotations

import logging
import math
import re
import warnings
from functools import lru_cache
from typing import Any, Callable, ClassVar

import numpy as np
import pandas as pd

from risk.config import DEFAULT_MAX_NOTIONAL_PER_TRADE, RiskConfig
from risk.engine import RiskEngine
from risk.models import SizedOrder, TradeSignal
from runner.engine_pkg._bar_row import BarRow, BarRowSource, UnsupportedFrameError
from runner.engine_pkg._quiet_bars import QuietBars
from runner.engine_pkg._time import to_iso_utc
from runner.engine_pkg.execution_model import ExecutionModelSettings
from runner.engine_pkg.orders import (
    Order,
    OrderType,
    Position,
    is_pending_entry,
)
from runner.engine_pkg.result import build_indicator_series, build_result
from runner.engines import contract
from runner.engines._shared import (
    ASK_COLUMNS,
    _row_value,
    bar_price,
    bar_spread_units,
    frame_has_ask_side,
    has_ask_side,
    intrabar_price,
    resolve_ask_high_low,
    resolve_ask_price,
    resolve_bar_spread,
)
from runner.engines.account_loss_breaker import AccountLossBreakerSchedule
from runner.engines.base import BacktestConfig
from runner.engines.contract import (
    EXIT_LEVEL_GAPPED,
    EXIT_LEVEL_UNREACHABLE,
    EXIT_ORDER_TYPE_LEVEL,
    SIGNAL_EXIT_FILL_NEXT_OPEN,
    exit_level_disposition,
    exit_order_type_is_present,
    flag_missing_intrabar,
    level_gapped_at_open,
    normalize_exit_order_type,
    resolve_same_bar_exit,
    usable_exit_price,
)
from runner.engines.rules import (
    BrokerVolumeGrid,
    BrokerVolumeRule,
    InstrumentVolumeSpec,
    instrument_volume_spec,
    resolve_loss_breaker_rule,
)
from runner.fees import resolve_fee_model
from runner.slippage import EXTERNAL_SPREAD_PARAMS, resolve_slippage_model
from shared.loss_breaker import (
    LossBreakerLimits,
    LossBreakerSeries,
    loss_breaker_baseline_usable,
    loss_breaker_breached_kinds,
    observe_loss_breaker_series,
)
from shared.lot_grid import floor_qty_to_step
from shared.models import (
    BacktestResult,
    EquityPoint,
    IndicatorSeries,
    Trade,
    TradeExit,
    normalize_direction_value,
)
from shared.money import (
    is_bool_value,
    parse_optional_distance,
    parse_optional_distance_absence,
)
from shared.strategy_registry import engine_dead_signal_keys
from shared.trading_start import TRADING_START_ATTR

logger = logging.getLogger(__name__)

#: Engine-level concurrent-position policy for the native engine
#: (Cleanup 16-D1, F22). Deliberately a module constant, not a strategy
#: parameter: strategy ``parameters`` must not rewrite engine risk policy.
TRADE_ENGINE_MAX_POSITIONS = 5

#: The native backtest engine's ``RiskConfig`` notional fallback, as a
#: fraction of balance — shared with the live default via
#: ``DEFAULT_MAX_NOTIONAL_PER_TRADE`` so the two cannot drift again
#: (improvement-run G03 / #431 / #318 resolved by N01). It is dormant for
#: the engine's own sizing calls — they always pass an explicit caller
#: ceiling, the ``max_position_exposure_pct`` value or ``math.inf`` when
#: unset, because an unset cap means "bounded by ``max_leverage``" on this
#: engine (maintainer decision 2026-11-29, N01 follow-up), with the leverage
#: / margin policy applied afterwards on free margin (#347). It stays live
#: as the engine ``RiskConfig``'s default so the constant remains shared —
#: only a direct ``RiskEngine`` caller omitting the caller ceiling would
#: see it bind.
BACKTEST_MAX_NOTIONAL_PER_TRADE = DEFAULT_MAX_NOTIONAL_PER_TRADE


def _floor_to_lot_grid(size: float, lot_step: float) -> float:
    """Largest multiple of ``lot_step`` at or below ``size``, up to the snap band (#151, #278).

    Delegates to ``shared.lot_grid.floor_qty_to_step`` -- the one lot-grid
    floor the live exit/entry paths use (#278) -- so a capped backtest size
    and the live order built from the same quantity cannot disagree by one
    step at the edge (``0.3`` on a ``0.1`` grid). The snap band is a fixed
    1e-6 of a step in exact decimal arithmetic, replacing the relative
    1e-9-of-quotient band this function used to carry; the new band is
    wider than the old one below ~1000 steps and narrower above, and the
    decimal product is returned instead of ``k * lot_step`` re-evaluated in
    float (``0.3``, not ``0.30000000000000004``).
    The MT5 parity divergence this changes is documented in
    ``scripts/regenerate_mt5_parity_artifacts._round_mt5_lots``.
    """
    return floor_qty_to_step(size, lot_step)


def _configured_risk_amount(parameters: dict[str, Any]) -> float:
    """Resolve (and thereby validate) the declared ``fixed_risk_amount`` (#170).

    Shared by the sizing path and by ``_create_order``, which needs the same
    answer to decide whether an order may be re-scaled by the shared-equity
    replay. Both keys (camelCase MT5 spelling) mean the same setting, and
    ``None`` -- an absent key -- means "not configured". The resolution -- and
    with it the validation -- always runs on the value, never after a gate
    selected a branch for it: ``nan > 0`` and a negative amount compare False,
    so a value checked inside a ``> 0`` gate had already selected the
    percentage branch before anybody looked at it.
    """
    raw = parameters.get("fixed_risk_amount")
    if raw is None:
        raw = parameters.get("Fixed_Risk_Amount")
    return _sizing_value("fixed_risk_amount", raw, 0.0)


def _declared_contract_value(parameters: dict[str, Any]) -> float | None:
    """``tick_value / tick_size`` when fixed-risk sizing declares the pair.

    This ratio is the engine's unit contract: the account-currency value
    of a 1.0 price move per sizing unit (the ``pip_value`` the sizing
    calls consume), while the pct path pins ``pip_value = 1.0`` — so it
    is exactly the factor converting a grid denominated in fixed-risk
    units (lots under the MT5 convention, i.e. the spec's
    ``units_per_lot``) into the pct path's base units. ``None`` when the
    run cannot size through the fixed-risk branch (no positive
    ``fixed_risk_amount``, or the pair undeclared), in which case both
    paths share the base-unit contract and no conversion applies. An
    unusable raw value yields ``None`` too — the sizing path itself
    refuses it later with the proper ``_sizing_value`` diagnostic.
    """
    if _configured_risk_amount(parameters) <= 0:
        return None
    tick_value = parameters.get("tick_value")
    tick_size = parameters.get("tick_size")
    if tick_value is None or tick_size is None:
        return None
    try:
        denominator = float(tick_size)
        if not denominator:
            return None
        return float(tick_value) / denominator
    except (TypeError, ValueError, OverflowError):
        return None


def _require_finite(name: str, value: float) -> float:
    """Refuse a non-finite fixed-risk sizing parameter (#151).

    ``inf`` is refused outright by the lot-grid floor's decimal finiteness
    check (and would leak into the order quantity), and ``nan`` defeats
    every guard on the sizing path
    (``nan`` compares false), so a strategy passing either is a config error,
    not a silent no-op. Mirrors the finite-config rule of the sibling
    validator in ``validation/risk/fixed_risk.py``.
    """
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value}")
    return value


def _sizing_value(name: str, raw: Any, default: float, *, positive: bool = False) -> float:
    """Resolve a fixed-risk sizing parameter, refusing an unusable value (#151, #170).

    ``None`` -- and an absent key -- means "not configured" and yields
    ``default``. Anything else is a configured value and has to be usable: a
    non-numeric raw value, a non-finite one and a negative one are all config
    errors, never the ``or <default>`` substitution the lot metadata used
    before. ``tick_value: 0`` read as ``0 or 1.0`` became ``1.0``, which
    silently erased the tick-value conversion and sized an order on a
    0.01-tick instrument ~100x too large; a negative ``lot_step``/``min_lot``/
    ``max_lot`` was dropped by the ``> 0`` gates, so the broker grid and the
    minimum never applied. Both now raise instead of defaulting.

    With ``positive`` a zero is refused too, for the parameters that divide
    by the value (``tick_value``, ``tick_size``); without it, zero is the
    "no grid / no limit" setting the downstream ``> 0`` gates read it as.
    Zero keeps that meaning -- only the *configured and unusable* values
    raise, which is the same None-versus-value split the sibling validator in
    ``validation/risk/fixed_risk.py`` makes. A boolean is refused like a
    non-number (``float(True) == 1.0`` would otherwise read ``True`` as a
    risk amount and ``False`` as a disabled grid), and an oversized value
    (``float(10**400)`` raises ``OverflowError``) is refused by name rather
    than escaping as a bare ``OverflowError`` -- both mirror
    ``BacktestConfig``'s finite-number validator.
    """
    if raw is None:
        return default
    if is_bool_value(raw):
        raise ValueError(f"{name} must be a number, got {raw!r}")
    try:
        value = float(raw)
    except OverflowError as exc:
        # `float(10**400)`: name the parameter instead of letting the bare
        # OverflowError escape (BacktestConfig catches it alongside the
        # other conversion errors and reports the field name too).
        raise ValueError(
            f"{name} is too large to size with, got a {len(str(raw))}-digit value"
        ) from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    _require_finite(name, value)
    if value < 0 or (positive and value == 0):
        bound = "> 0" if positive else ">= 0"
        raise ValueError(f"{name} must be {bound}, got {value}")
    return value


def _tp_sort_key(item: tuple[str, float]) -> tuple[int, int, str]:
    """Order TP candidates: plain ``tp`` first, then ``tpN`` by numeric N (#154)."""
    name = item[0]
    if name == "tp":
        return (0, 0, name)
    return (1, int(name[2:]), name)


def _armable_take_profit(value: Any) -> float | None:
    """A take-profit price the engine may arm, else ``None``.

    ``risk.live.resolve_live_levels`` refuses a present-but-unusable level
    (non-numeric, non-finite or ``<= 0``) instead of trading it, so the backtest
    must never arm one either: a LONG take-profit of ``0`` is reached by every
    bar (``bar_high >= 0``) and would close the whole position at price ``0``,
    while a non-finite level can never be reached at all. An unusable *numeric*
    reading returns ``None`` — for the alias pair it lets the fallback
    spelling (#237) supply the price, the conservative reading of a row no
    committed strategy emits. A *boolean* is different and raises: ``None``
    would read the malformed level as "no level" and, on the live internal
    path, mint an unbounded-take-profit order.
    """
    # A boolean is never a price (maintainer decision 2026-11-29): ``float(True)``
    # is ``1.0``, which would arm a take profit the row never asked for. Refuse
    # loudly like an unparseable stop does — returning None here would read the
    # malformed level as "no level" and, on the live internal path, mint an
    # unbounded-take-profit order. The bool check runs BEFORE ``pd.isna``,
    # which cannot take the truth value of an array-valued cell.
    if is_bool_value(value):
        raise ValueError(f"take-profit level must be a price, got boolean {value!r}")
    if pd.isna(value):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return price


_FULL_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@lru_cache(maxsize=256)
def _dated_expiry_time(text: str) -> Any:
    return pd.to_datetime(text, utc=True)


def _expiry_time(raw: Any) -> Any:
    """``pd.to_datetime(raw, utc=True)``, read once per text.

    A strategy that re-places its order names the same expiry on many bars.
    Only text that starts with a full date is remembered: ``"now"`` or
    ``"16:00"`` means another instant each time it is read.
    """
    if type(raw) is str and _FULL_DATE.match(raw):
        return _dated_expiry_time(raw)
    return pd.to_datetime(raw, utc=True)


class TradeEngine:
    def __init__(
        self,
        config: BacktestConfig,
        *,
        symbol: str,
        intrabar_data: pd.DataFrame | None = None,
        progress_callback: Callable[[float, str], None] | None = None,
        progress_start: float = 10.0,
        progress_end: float = 90.0,
        asset_class: str = "",
        account_loss_breaker: AccountLossBreakerSchedule | None = None,
        loss_breaker_account_scope_only: bool = False,
        warn_rejected_signals: bool = True,
    ):
        self.config = config
        self.symbol = symbol
        self._warn_rejected_signals = warn_rejected_signals
        # #130: fill-price slippage model, resolved once per engine. The
        # adapter supplies the instrument's asset class (from the OHLCV
        # path); direct engine use leaves it "" and the auto resolution
        # refuses unless the run declares slippage explicitly — never a
        # silent gross default.
        self._slippage_asset_class = str(asset_class or "")
        self.slippage_model = resolve_slippage_model(
            config.parameters, asset_class=self._slippage_asset_class
        )
        if (config.parameters or {}).get("ask_ohlc"):
            warnings.warn(
                "The 'ask_ohlc' strategy parameter is deprecated: ask-side "
                "fills and triggers are the default on two-sided data (#472), "
                "so the parameter changes nothing.",
                DeprecationWarning,
                stacklevel=2,
            )
        self.equity = config.initial_capital
        self.positions: list[Position] = []
        self.pending_orders: list[Order] = []
        self.closed_trades: list[Trade] = []
        self.equity_curve: list[EquityPoint] = []
        # The last finite close the engine has seen: the mark an open
        # position keeps on an unpriced bar (``_mark_close``).
        self._last_valid_close: float | None = None
        self.drawings: list[dict[str, Any]] = []
        self._indicator_series: list[IndicatorSeries] = []
        self._execution_model = ExecutionModelSettings.from_config(config)
        self._realized_pnl = 0.0
        # Sizing capital (Cleanup 16-D1, F21 / decision record D2; #262):
        # position sizing draws on REALIZED CASH only — ``initial_capital``
        # plus the net PnL of closed trades. The mark-to-market
        # ``self.equity`` stays the *reporting* equity (it feeds the equity
        # curve) and must never reach a sizing decision: an open position's
        # paper profit is not spendable, and an unrealized drawdown is not a
        # realized loss. The basis is decided by D2; the references are
        # consistent with it but cannot distinguish the two, because none of
        # them ever sizes while a position is open — MT5 risks a fixed cash
        # amount and reads no account value at all (the repo's MT5 sizing
        # fallback starts at the capital and is credited only when a trade
        # closes), and the removed engines (#318) never sized against an open
        # mark — they credited realized PnL only at the close. Realized cash
        # equals mark-to-market there.
        self._sizing_equity = float(config.initial_capital)
        self._trade_counter = 0
        self._signals_frame: pd.DataFrame | None = None
        self._warned_exit_order_keys: set[str] = set()
        # Pending-entry lifecycle counters (#525): published on
        # ``result.stats["pending_entry_orders"]`` so expired and cancelled
        # orders are visible in the run's stats, not just silently dropped.
        self._pending_entry_stats = dict.fromkeys(
            contract.PENDING_ENTRY_STAT_KEYS, 0
        )
        # #801: entries refused because the sizing stop equals the entry
        # price (zero risk distance). Recorded with time/symbol/reason and
        # published on ``result.stats["rejected_signals"]`` only when at
        # least one refusal happened, so runs without one stay byte-identical.
        # The count is always full; the entries list is capped so a 1m run
        # cannot bloat the stored stats.
        self._rejected_signals: list[dict[str, str]] = []
        self._rejected_signals_count = 0
        self._last_sizing_refusal_reason: str | None = None
        # #528: pending-entry trades whose fill-bar SL/TP check ran on the
        # pessimistic whole-bar fallback because no intrabar chronology was
        # available. Published as
        # ``result.stats["pending_entry_fill_bar_fallback"]``.
        self._pending_entry_fill_bar_fallbacks = 0
        # #748: entry signals run() ignored on warm-up bars.
        self._warmup_entries_dropped = 0
        # Owner decision 2026-11-13: signal exits fill at the NEXT bar's open
        # (``signal_exit_fill="next_open"``, default). The exit signal of bar N
        # is parked here and executed at the open of bar N+1, before that bar's
        # intrabar stop/target walk (the open precedes everything else in the
        # bar) and before pending entry orders fill (so a reversal's exit leg
        # closes the OLD position, never the position the same open creates).
        self._pending_signal_exit = False
        # Test/diagnostic hook (#210): when True the run loop takes the eager
        # path on EVERY bar — the merged signal row is built unconditionally,
        # ``next_time`` comes from ``frame.iloc[i + 1]``, and entries/exits are
        # read with ``.iloc`` — so equivalence tests can diff lazy vs eager
        # dumps and isolate each optimisation. Never set outside tests — it
        # only costs performance, never changes results.
        self._eager_signal_rows = False
        # Per-bar cell access of the current run; ``None`` means the loop
        # reads ``frame.iloc`` (the eager hook, or a frame ``BarRow`` refuses).
        self._bar_row_source: BarRowSource | None = None
        # Fail loudly even if the config bypassed pydantic validation (#153).
        self._signal_exit_next_open = (
            contract.normalize_signal_exit_fill(
                getattr(config, "signal_exit_fill", SIGNAL_EXIT_FILL_NEXT_OPEN)
            )
            == SIGNAL_EXIT_FILL_NEXT_OPEN
        )
        self._intrabar = self._prepare_intrabar(intrabar_data)
        # Sorted-timestamp index backing the O(log n) window lookup in
        # ``_intrabar_window_since``. Built lazily on first use and keyed on
        # the frame object so a caller that swaps ``self._intrabar`` directly
        # (reassignment, or a different length) never reads a stale index;
        # ``None`` means "use the exact boolean-mask path".
        self._intrabar_ts: pd.DatetimeIndex | None = None
        self._intrabar_ts_frame: pd.DataFrame | None = None
        self._intrabar_ts_len = -1
        self._progress_callback = progress_callback
        self._progress_start = float(progress_start)
        self._progress_end = float(progress_end)
        configured_risk_pct = float(self.config.risk_per_trade_pct or 0.0)
        self._risk_enabled = configured_risk_pct > 0
        # B4 (16-E remainder): BacktestConfig folds the deprecated alias
        # into max_position_exposure_pct at construction (with warning), so
        # only the canonical field is read here. Unset stays None — the
        # per-position notional ceiling is then bounded by ``max_leverage``
        # on free margin (#347), the maintainer-decided backtest semantics
        # (improvement-run N01 follow-up): every strategy may take as much
        # as it needs, even above 100% with leverage. An explicit value
        # always wins.
        _position_cap = self.config.max_position_exposure_pct
        self._max_position_exposure_pct = (
            float(_position_cap) if _position_cap is not None else None
        )
        max_total_exposure = RiskConfig().max_total_exposure
        max_leverage = float(self.config.max_leverage or 1.0)
        self._max_leverage = max_leverage

        def risk_config(
            *, total_exposure: float, max_positions: int
        ) -> RiskConfig:
            # Risk-policy provenance (Cleanup 16-D1, F22): the engine-level risk
            # policy is engine configuration only. It is intentionally NOT read
            # from ``config.parameters`` — strategy parameters must not silently
            # rewrite engine risk policy (undocumented cross-talk). Set
            # ``risk_per_trade_pct`` / ``max_position_pct`` on the config instead.
            return RiskConfig(
                max_risk_per_trade=configured_risk_pct if configured_risk_pct > 0 else 0.01,
                max_total_exposure=total_exposure,
                max_positions=max_positions,
                default_sl_atr_multiplier=2.0,
                max_notional_per_trade=BACKTEST_MAX_NOTIONAL_PER_TRADE,
                allow_fallback_stop=bool(self.config.allow_fallback_stop),
                reject_missing_stop=bool(self.config.reject_missing_stop),
            )

        self._risk_engine = RiskEngine(
            risk_config(
                total_exposure=max_total_exposure,
                max_positions=TRADE_ENGINE_MAX_POSITIONS,
            )
        )
        # #279: the fixed-risk protocol gets its own engine instance. Its
        # config limits only apply when the corresponding
        # ``fixed_risk_max_*`` field is set; ``None`` is expressed per call
        # as ``math.inf`` (uncapped — the settled MT5-parity default), so
        # the config values below are just the documented fallback.
        self._fixed_risk_engine = RiskEngine(
            risk_config(
                total_exposure=(
                    float(self.config.fixed_risk_max_total_exposure)
                    if self.config.fixed_risk_max_total_exposure is not None
                    else max_total_exposure
                ),
                max_positions=(
                    int(self.config.fixed_risk_max_positions)
                    if self.config.fixed_risk_max_positions is not None
                    else TRADE_ENGINE_MAX_POSITIONS
                ),
            )
        )
        # The SizedOrder from the most recent ``_calculate_position_size``
        # engine call (None when no engine sized it). Callers read it
        # immediately - it carries the realized (possibly clamped) risk
        # amount and the rejection reason that would otherwise be discarded.
        self._last_sizing: SizedOrder | None = None
        # #431: the ``broker_volume`` rule set resolves once per engine —
        # ``None`` keeps every sizing path byte-identical to the pre-rule
        # behaviour. ``_broker_volume_refusals`` counts entries the rule
        # refused (mode ``"refuse"``) and is published on
        # ``result.stats["broker_volume_refusals"]``.
        self._broker_volume_pct_grid: BrokerVolumeGrid | None = None
        self._broker_volume_unit_ambiguous = False
        self._broker_volume = self._resolve_broker_volume_rule()
        self._broker_volume_refusals = 0
        # The grid the most recent ``_calculate_position_size`` applied, in
        # that call's quantity unit (``_broker_volume`` on the fixed-risk
        # branch, ``_broker_volume_pct_grid`` on the pct path, ``None`` when no
        # rule bound or the size was refused/rejected). Order creators copy
        # it onto ``order.applied_volume_grid`` so the fill-time quantity —
        # not a later sizing call — decides the stamped grid.
        self._last_volume_grid: BrokerVolumeGrid | None = None
        # #746: that call's size before the strategy ``lot_step`` floor, after
        # the caps. ``None`` when no ``lot_step`` bound. Travels the same way,
        # as ``order.unfloored_quantity``.
        self._last_unfloored_size: float | None = None
        # #431: the ``loss_breaker`` rule keeps the same equity-series state
        # machine live runs (``shared.loss_breaker``), observed once per bar
        # at the close on the reporting (mark-to-market) equity. ``None``
        # limits (no rule configured) leave every path byte-identical to
        # before the rule existed. A configured rule observes the series
        # even with ``enabled=False`` — live always observes its account
        # scope — but only evaluates, gates entries and flattens when
        # enabled. Counters publish on ``result.stats`` only when the rule
        # is configured.
        self._loss_breaker_limits: LossBreakerLimits | None = None
        self._loss_breaker_flatten = False
        resolved_loss_breaker = self._resolve_loss_breaker_rule()
        if resolved_loss_breaker is not None:
            self._loss_breaker_limits, self._loss_breaker_flatten = (
                resolved_loss_breaker
            )
        self._loss_breaker_series: LossBreakerSeries | None = None
        self._loss_breaker_trips = 0
        self._loss_breaker_refused_entries = 0
        # #603: the ACCOUNT scope of ``rules.loss_breaker`` on a
        # multi-symbol run. ``NativeAdapter`` precomputes the schedule
        # from the shared-equity replay and injects it here; ``None``
        # (single-symbol runs, rule-free runs, direct engine use) leaves
        # every path byte-identical. The cursor is the last account
        # observation index this engine processed — latch side effects
        # (cancel resting pending entries, ``flatten_on_trip``) fire once
        # per latch on THIS symbol's bar timeline.
        self._account_loss_breaker = account_loss_breaker
        self._account_loss_breaker_cursor = -1
        # #634 B1: on a multi-symbol ``NativeAdapter`` run the backtest is
        # ONE deployment across all its symbols, so live's deployment scope
        # is the portfolio curve — exactly what the account schedule above
        # evaluates. This engine's own per-symbol series would measure one
        # symbol's P&L against the full capital (over-tripping a symbol
        # whose loss another symbol offsets), so it neither observes,
        # gates, latches, cancels nor flattens; only the account schedule
        # does. The probe pass (schedule ``None``) is therefore ungated.
        self._loss_breaker_account_scope_only = loss_breaker_account_scope_only

    def _resolve_loss_breaker_rule(
        self,
    ) -> tuple[LossBreakerLimits, bool] | None:
        """Resolve ``rules.loss_breaker`` into shared limits + flatten flag.

        The pydantic ``LossBreakerRule`` already bounds the fractions to
        (0, 1]; the values are re-parsed through ``shared.loss_breaker``'s
        strict parsers so a config that bypassed validation fails the same
        way live's env/config path does. ``None`` (no rule configured)
        leaves every path untouched; ``enabled=False`` still resolves —
        the series is observed but never evaluated.

        The rule's fields are read DIRECTLY, not through ``getattr`` with a
        default: the frozen pydantic model guarantees every field exists,
        so a future rename is a loud ``AttributeError`` here instead of a
        breaker silently running at live's default thresholds (the
        optimistic direction for a prop-firm limit).
        """
        rules = getattr(self.config, "rules", None)
        rule = getattr(rules, "loss_breaker", None)
        if rule is None:
            return None
        # The same single-symbol refusal the four outer seams raise, at the
        # one place that can still be handed a multi-symbol config: this
        # engine is constructed directly by ``internal_strategy_runner`` and
        # by the equivalence script, neither of which passes through the
        # adapter. Two symbols here would each measure their own curve
        # against the FULL capital (the portfolio under-trip #431/#603
        # tracks), and no seam below this one could refuse it.
        if len(self.config.symbols) != 1:
            raise ValueError(contract.LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE)
        limits, flatten = resolve_loss_breaker_rule(rule)
        logger.info(
            "rules.loss_breaker resolved for %s: enabled=%s "
            "daily_loss_fraction=%s max_drawdown_fraction=%s "
            "flatten_on_trip=%s",
            self.symbol,
            limits.enabled,
            limits.daily_loss_fraction,
            limits.max_drawdown_fraction,
            flatten,
        )
        return limits, flatten

    def _emit_progress(self, percent: float, message: str) -> None:
        if self._progress_callback is None:
            return
        bounded = max(0.0, min(100.0, float(percent)))
        self._progress_callback(round(bounded, 2), message)

    @staticmethod
    def _prepare_intrabar(intrabar_data: pd.DataFrame | None) -> pd.DataFrame | None:
        if intrabar_data is None or intrabar_data.empty:
            return None
        frame = intrabar_data.copy()
        frame.columns = [str(col).lower() for col in frame.columns]
        if "timestamp" not in frame.columns:
            return None
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
        frame = frame.dropna(subset=["timestamp"]).sort_values("timestamp")
        return frame

    @staticmethod
    def _coerce_bool_series(series: Any, index: pd.Index) -> pd.Series:
        if isinstance(series, pd.Series):
            coerced = series.reindex(index).fillna(False)
        else:
            coerced = pd.Series(series, index=index)
            coerced = coerced.reindex(index).fillna(False)
        return coerced.astype(bool)

    @staticmethod
    def _coerce_float_series(series: Any, index: pd.Index) -> pd.Series:
        if isinstance(series, pd.Series):
            values = pd.to_numeric(series.reindex(index), errors="coerce")
        else:
            values = pd.to_numeric(pd.Series(series, index=index), errors="coerce")
            values = values.reindex(index)
        return values

    @staticmethod
    def _uses_kwargs_style(func: Callable[..., Any]) -> bool:
        try:
            import inspect

            sig = inspect.signature(func)
            params = list(sig.parameters.values())
        except (ValueError, TypeError):
            return False

        if len(params) < 2:
            return False
        if params[1].name == "params":
            return False
        return any(p.default is not p.empty for p in params[1:])

    def _call_strategy(self, strategy_fn: Callable[..., Any], data: pd.DataFrame) -> Any:
        if self._uses_kwargs_style(strategy_fn):
            import inspect

            sig = inspect.signature(strategy_fn)
            accepted = {p.name for p in list(sig.parameters.values())[1:]}
            kwargs = {k: v for k, v in self.config.parameters.items() if k in accepted}
            return strategy_fn(data, **kwargs)
        return strategy_fn(data, self.config.parameters)

    def _extract_levels(self, row: pd.Series) -> tuple[float | None, list[dict[str, Any]]]:
        stop_loss = row.get("stop_loss")
        # A boolean is never a price (maintainer decision 2026-11-29):
        # ``float(True)`` is ``1.0``, which the live internal path would submit
        # as a real stop. Refuse like any other unreadable level — and check
        # BEFORE ``pd.isna``, which cannot take the truth value of an
        # array-valued cell.
        if is_bool_value(stop_loss):
            raise ValueError(f"stop_loss must be a price, got boolean {stop_loss!r}")
        if pd.isna(stop_loss):
            stop_loss = row.get("sl_price")
            if is_bool_value(stop_loss):
                raise ValueError(f"stop_loss must be a price, got boolean {stop_loss!r}")
        stop_loss = float(stop_loss) if pd.notna(stop_loss) else None

        tp_levels: list[dict[str, Any]] = []
        tp_candidates: list[tuple[str, float]] = []
        # "take_profit" and "tp_price" are two spellings of the SAME plain
        # take-profit level (#237), so a row carrying both must produce a
        # single "tp" candidate. The canonical spelling wins — the alias order
        # every other level resolver uses (``risk.signal_levels.TP_METADATA_KEYS``,
        # comparison/extraction helpers) — and the winner must not depend on
        # the signal frame's column order. Appending one candidate per column
        # made two levels named "tp" for the one intended level, so the row's
        # single take-profit filled as two legs (each at the price its own
        # spelling carried, both sharing the "tp_pct" fraction) and the
        # phantom candidate also took a share of the default 1/n split.
        # A lone level still closes the whole position: the last pending level
        # takes the remaining quantity (see ``_check_stops``), which is the
        # live bracket convention — a fraction below 1 does not leave a rest.
        # (rank, price): 0 = canonical take_profit, 1 = tp_price alias.
        plain_tp: tuple[int, float] | None = None
        for key in row.index:
            lower = str(key).lower()
            if lower in {"take_profit", "tp_price"}:
                alias_value = _armable_take_profit(row.get(key))
                if alias_value is None:
                    continue
                rank = 0 if lower == "take_profit" else 1
                if plain_tp is None or rank < plain_tp[0]:
                    plain_tp = (rank, alias_value)
                continue
            if lower.startswith("tp") and lower[2:].isdecimal():
                numbered_value = _armable_take_profit(row.get(key))
                if numbered_value is None:
                    continue
                tp_candidates.append((lower, numbered_value))
        if plain_tp is not None:
            tp_candidates.append(("tp", plain_tp[1]))

        # Plain "tp" (take_profit / tp_price) first, then numbered levels by
        # their numeric suffix so tp10 follows tp9, not tp1.
        tp_candidates.sort(key=_tp_sort_key)
        if tp_candidates:
            default_fraction = 1.0 / len(tp_candidates)
            for name, price in tp_candidates:
                fraction_key = f"{name}_pct"
                fraction = row.get(fraction_key)
                # A boolean is never a share (N03): ``float(True)`` is ``1.0``,
                # which would size that leg to the whole position. It reads as
                # absent, like the sizing hints above — deliberately NOT a
                # refusal: a missing bracket level is unsafe, but an optional
                # share hint degrading to the equal split is the conservative
                # reading (pinned by
                # test_native_engine_boolean_take_profit_fraction_reads_as_absent).
                fraction_val = (
                    float(fraction)
                    if not is_bool_value(fraction) and pd.notna(fraction)
                    else default_fraction
                )
                tp_levels.append(
                    {
                        "name": name,
                        "price": float(price),
                        "fraction": max(0.0, min(1.0, fraction_val)),
                        "filled": False,
                    }
                )

        return stop_loss, tp_levels

    def _resolve_direction(self, row: pd.Series) -> str:
        # No direction column => long-only strategy. A present-but-unknown
        # value (NaN, 0, "BUY", ...) raises rather than silently trading LONG.
        if "direction" not in row.index:
            return "LONG"
        return normalize_direction_value(row["direction"])

    def _refresh_sizing_equity(self) -> None:
        """Recompute the spendable sizing cash from the realized ledger.

        ``_close_partial`` books exit legs gross and ``_finalize_position``
        backs the whole round-trip fee out only when the last leg closes, so a
        position's realized cash is not fully spendable until it is finalized.
        What is held back is exactly the cost the fee model has ALREADY
        incurred for every still-open position, and nothing it has not:

        - the ENTRY leg on the position's original quantity (plus the
          per-trade surcharge, owed from the moment the position was
          opened) — which is why a position with no exit yet holds its entry
          fee back too, and
        - the EXIT fee of every leg that has already closed, priced at that
          leg's own fill price.

        The exit leg of the still-open remainder is a FUTURE cost and is
        deliberately not held back: sizing may not be reduced by a fee the
        position has not incurred (and may never incur at that price). At
        finalization the ledger charges ``fee_for_trade``, which is exactly
        the entry leg plus every exit leg, so the held-back estimate and the
        charged figure meet there.
        """
        owed = 0.0
        fee_model = None
        for position in self.positions:
            # A finalized position's fees are already in ``_realized_pnl``;
            # an open one (with or without exits) still owes its entry leg.
            if position.remaining_qty <= 1e-9:
                continue
            if fee_model is None:
                fee_model = resolve_fee_model(self.config.parameters)
            owed += fee_model.entry_fee(
                float(position.entry_price), float(position.quantity)
            )
            for item in position.exits:
                owed += fee_model.exit_fee(
                    float(item.price or 0.0), float(item.quantity or 0.0)
                )
        self._sizing_equity = self.config.initial_capital + self._realized_pnl - owed

    def _current_risk_exposure(
        self,
        reference_price: float,
        exclude_order: Order | None = None,
        *,
        pip: float = 1.0,
    ) -> float:
        # F21 (D2): the aggregate-risk denominator is the same realized cash
        # the sizing call uses — never the mark-to-market reporting equity.
        # ``pip`` is the caller's ``pip_value`` contract (account-currency P&L
        # of one unit per 1.0 price move): open risk is measured in account
        # currency, so a position's ``|entry - stop| * qty`` must be scaled by
        # it — the fixed-risk path passes ``tick_value / tick_size`` (e.g.
        # 1e5 for FX), the pct path keeps the share convention 1.0. A position
        # sized by the fixed-risk protocol carries ``sizing_risk_per_unit``
        # (the declared distance x pip, so an ATR ``stop_distance`` is not
        # re-measured against ``|entry - stop|``) and is summed directly.
        if self._sizing_equity <= 0:
            return 0.0

        risk_exposure = 0.0

        for position in self.positions:
            per_unit = (position.meta or {}).get("sizing_risk_per_unit")
            if per_unit is not None:
                declared_per_unit = float(per_unit)
                current_per_unit = declared_per_unit
                # A trailing stop moves real open risk below the declared
                # distance (breakeven or locked profit): once the stop has
                # moved off its sizing value, count the smaller of the
                # declared per-unit risk and the current ``|entry - stop|``
                # measured in the same account-currency units (the
                # fixed-risk pip factor). An unmoved stop keeps the declared
                # value — re-measuring ``|entry - stop|`` there is exactly
                # the drift the declared figure exists to prevent (#279 B1).
                sizing_stop = (position.meta or {}).get("sizing_stop_loss")
                current_stop = position.stop_loss
                if (
                    current_stop is not None
                    and sizing_stop is not None
                    and float(current_stop) != float(sizing_stop)
                ):
                    # Same validated resolution the sizing branches use —
                    # two parsers of one field can drift.
                    pip_factor = _sizing_value(
                        "tick_value",
                        self.config.parameters.get("tick_value"),
                        1.0,
                        positive=True,
                    ) / _sizing_value(
                        "tick_size",
                        self.config.parameters.get("tick_size"),
                        1.0,
                        positive=True,
                    )
                    current_per_unit = min(
                        declared_per_unit,
                        abs(
                            float(position.entry_price) - float(current_stop)
                        )
                        * pip_factor,
                    )
                risk_exposure += (
                    float(position.remaining_qty) * current_per_unit
                ) / float(self._sizing_equity)
                continue
            stop_loss = position.stop_loss
            if stop_loss is None:
                stop_loss = position.meta.get("sizing_stop_loss")
            if stop_loss is None:
                raise ValueError(
                    "Cannot compute exposure for a stopless open position"
                )
            risk_distance = abs(float(position.entry_price) - float(stop_loss))
            risk_exposure += (
                risk_distance * float(position.remaining_qty) * pip
            ) / float(self._sizing_equity)

        for order in self.pending_orders:
            if exclude_order is not None and order is exclude_order:
                continue
            per_unit = getattr(order, "_sizing_risk_per_unit", None)
            if per_unit is not None:
                risk_exposure += (
                    float(order.quantity) * float(per_unit)
                ) / float(self._sizing_equity)
                continue
            stop_loss = order.stop_loss
            if stop_loss is None:
                stop_loss = getattr(order, "_sizing_stop_loss", None)
            if stop_loss is None:
                trigger_price = (
                    order.limit_price
                    if order.order_type == OrderType.LIMIT
                    else order.stop_price
                )
                if trigger_price is not None:
                    # Deliberately not ``RiskEngine.fallback_stop``: this is an
                    # exposure ESTIMATE from the order's own trigger level, not
                    # a protective stop. The percent rule only applies when the
                    # trigger sits at the reference price (kept as its own
                    # behaviour; see improvement-run G03).
                    direction_sign = 1.0 if order.direction == "LONG" else -1.0
                    risk_distance = abs(float(reference_price) - float(trigger_price))
                    if risk_distance <= 0:
                        risk_distance = (
                            float(reference_price)
                            * self._risk_engine.config.fallback_stop_pct
                        )
                    stop_loss = float(reference_price) - direction_sign * risk_distance
            if stop_loss is None:
                raise ValueError(
                    "Cannot compute exposure for a stopless pending order"
                )
            risk_distance = abs(float(reference_price) - float(stop_loss))
            risk_exposure += (
                risk_distance * float(order.quantity) * pip
            ) / float(self._sizing_equity)

        return max(0.0, risk_exposure)

    def _free_margin(self, mark_price: float) -> float:
        """MT5-style free margin: equity − used margin, marked at ``mark_price``.

        ``equity`` is mark-to-market — deliberately NOT the realized-cash
        sizing basis: D2 governs what may be *risked*, while the margin
        check governs what the broker would *accept* (#347, decisions on
        #267/#240/#329). The balance leg is ``_sizing_equity`` — realized
        cash net of every fee already incurred, including the entry leg of
        still-open positions, which is what MT5 has already charged — plus
        the floating PnL at ``mark_price``. Used margin is each open
        position's notional at the same mark divided by the
        account/asset maximum leverage (``_max_leverage`` — 1x when the
        broker maximum is unknown); pending orders hold no margin, as on
        MT5.
        """
        if not math.isfinite(mark_price) or mark_price <= 0:
            return 0.0
        leverage = self._max_leverage
        equity = float(self._sizing_equity)
        used_margin = 0.0
        for position in self.positions:
            qty = float(position.remaining_qty or 0.0)
            if qty <= 1e-9:
                continue
            entry = float(position.entry_price)
            if position.direction == "LONG":
                equity += (mark_price - entry) * qty
            else:
                equity += (entry - mark_price) * qty
            used_margin += qty * mark_price / leverage
        return equity - used_margin

    def _free_margin_quantity_cap(self, entry_price: float) -> float:
        """Largest quantity the free-margin leverage rule affords (unfloored).

        A broker accepts an order whose margin (notional / max leverage)
        fits in free margin, i.e. ``notional <= free_margin * max_leverage``.
        """
        free_margin = self._free_margin(entry_price)
        # Fail closed: a NaN free margin (e.g. a NaN mark on an open position)
        # must not silently lift the leverage ceiling — ``nan <= 0`` is False
        # and ``min(qty, nan)`` returns ``qty``.
        if not math.isfinite(free_margin) or free_margin <= 0:
            return 0.0
        return free_margin * self._max_leverage / entry_price

    def _apply_notional_caps(
        self,
        shares: float,
        *,
        entry_price: float,
        exposure_limit: float | None,
        lot_step: float,
        cap_by_leverage: bool = True,
    ) -> float:
        """Apply the two notional ceilings to a sized quantity (#347).

        The per-position exposure cap stays a sizing rule on realized cash
        (D2). The leverage/margin check is MT5-style free margin: when it is
        the binding constraint the quantity is clamped down and floored to
        ``lot_step`` — to zero when no free margin remains, in which case
        the order is skipped (logged), never refused.
        ``cap_by_leverage=False`` is the
        fixed-risk ``cap_fixed_risk_by_leverage=false`` opt-out.
        """
        exposure_qty_cap = (
            self._sizing_equity * exposure_limit / float(entry_price)
            if exposure_limit is not None
            else math.inf
        )
        shares = min(shares, exposure_qty_cap)
        if cap_by_leverage:
            leverage_cap = self._free_margin_quantity_cap(float(entry_price))
            if lot_step > 0 and 0 < leverage_cap < shares:
                # The shared grid floor (#365/#278), not a private
                # ``floor(x / step + 1e-12)``: the risk-engine path never
                # re-floors its result, so an off-grid float or a one-step-low
                # size would reach the order.
                leverage_cap = _floor_to_lot_grid(leverage_cap, lot_step)
            shares = min(shares, leverage_cap)
        return max(shares, 0.0)


    def _fixed_risk_terms(
        self,
        *,
        entry_price: float,
        stop_loss_price: float | None,
        stop_distance: float | None,
    ) -> tuple[float, float, float, float] | None:
        """``(declared_risk, risk_distance, tick_value, tick_size)`` when the
        fixed-risk branch sizes this call, else ``None``.

        Mirrors the branch guard in ``_calculate_position_size`` exactly —
        ``fixed_risk_amount`` configured, a sizing stop present, and a
        positive declared amount and distance — so callers never attribute
        fixed-risk metadata (per-unit declared risk, exposure-clamp
        proportionality) to an order the pct path actually sized.
        """
        params = self.config.parameters
        if stop_loss_price is None:
            return None
        # Resolve through the same helper the sizing branch uses so the
        # metadata gate can never disagree with the branch gate: ``0.0`` --
        # and an absent key -- is the documented "off" idiom (#170) and
        # falls through to pct sizing; an unusable configured amount is
        # already refused by ``_configured_risk_amount``.
        risk_amount = _configured_risk_amount(params)
        if risk_amount <= 0:
            return None
        # MT5 parity: an explicit stop distance (e.g. ATR-based) sizes from
        # it directly; otherwise the distance derives from |entry - stop|.
        if stop_distance is not None and stop_distance > 0:
            risk_distance = float(stop_distance)
        else:
            risk_distance = abs(float(entry_price) - float(stop_loss_price))
        if not (risk_amount > 0 and risk_distance > 0):
            return None
        tick_value = _sizing_value(
            "tick_value", params.get("tick_value"), 1.0, positive=True
        )
        tick_size = _sizing_value(
            "tick_size", params.get("tick_size"), 1.0, positive=True
        )
        return risk_amount, risk_distance, tick_value, tick_size

    def _record_fixed_risk_sizing(
        self,
        order: Order,
        *,
        entry_price: float,
        stop_loss_price: float | None,
        stop_distance: float | None,
    ) -> None:
        """Stamp the fixed-risk sizing facts onto ``order`` after a size > 0.

        ``_sizing_risk_per_unit`` is the declared risk per unit quantity in
        account currency (``risk_distance * tick_value / tick_size``) — the
        aggregate-exposure sum uses it instead of re-measuring
        ``|entry - stop|``, which drifts from the declared distance when the
        strategy sized on ``stop_distance``. ``_equity_proportional`` stays
        False only while the declared amount fits the exposure budget
        unclamped; a clamp-bound quantity is a function of the sizing equity
        and must be re-scaled by the shared-equity replay.
        """
        terms = self._fixed_risk_terms(
            entry_price=entry_price,
            stop_loss_price=stop_loss_price,
            stop_distance=stop_distance,
        )
        if terms is None:
            order._equity_proportional = True
            order._sizing_risk_per_unit = None
            return
        declared, risk_distance, tick_value, tick_size = terms
        order._sizing_risk_per_unit = risk_distance * (tick_value / tick_size)
        sized = self._last_sizing
        # Clamped (``risk_amount`` below the declared amount) means the
        # quantity is a function of the sizing equity - proportional.
        order._equity_proportional = bool(
            sized is not None and sized.risk_amount < declared
        )

    def _resolve_broker_volume_rule(self) -> BrokerVolumeGrid | None:
        """Resolve ``rules.broker_volume`` into a concrete grid for this run.

        #431: per field the precedence is rule override -> symbol-typical
        instrument spec -> the strategy's ``min_lot``/``lot_step`` sizing
        parameter (the last only reached for symbols no spec covers). The
        spec binds only on lot-denominated runs — it is suppressed below
        otherwise. A rule that resolves to no minimum AND no step is a
        config error — it would claim a broker grid it cannot name.
        ``None`` (no rule configured) leaves every sizing path untouched.
        """
        rules = getattr(self.config, "rules", None)
        rule = getattr(rules, "broker_volume", None)
        if rule is None:
            return None
        params = self.config.parameters or {}
        spec = instrument_volume_spec(self.symbol)
        spec_units_per_lot = spec.units_per_lot if spec is not None else None
        # The spec table is denominated in MT5 LOTS. It binds only when the
        # run's fixed-risk sizing actually produces lots — a declared
        # ``tick_value``/``tick_size`` pair whose ``tick_value / tick_size``
        # equals the symbol's ``units_per_lot`` (the MT5 tick convention).
        # The quantity-units bridge (``tick_size == tick_value == point``,
        # ``tools/mt5_ci/contract_specs``) declares the same keys but sizes
        # in base units — ``pip_value == 1.0`` there — so the table fails
        # closed for it exactly like the pct path and the undeclared
        # default pair.
        pip_value = _declared_contract_value(params)
        spec_suppressed = False
        if spec is not None and not (
            pip_value is not None
            and math.isclose(pip_value, spec.units_per_lot, rel_tol=1e-9)
        ):
            logger.warning(
                "rules.broker_volume: MT5 spec table suppressed for %s "
                "— declared contract value %s does not match the spec's "
                "units_per_lot %s, so the run is not lot-denominated; "
                "explicit min_volume/volume_step overrides or strategy "
                "lot params are required",
                self.symbol,
                pip_value,
                spec.units_per_lot,
            )
            spec = None
            spec_suppressed = True
        sources: list[str] = []
        field_sources: dict[str, str] = {}
        min_volume, volume_step = self._broker_volume_fields(
            rule, params, spec, sources, field_sources
        )
        self._validate_broker_volume_grid(
            rule,
            min_volume,
            volume_step,
            spec_suppressed=spec_suppressed,
            params=params,
        )
        # Provenance is part of the contract: two ruled runs must be
        # comparable, so the resolved grid and where each field came from
        # is logged for every ruled engine.
        logger.info(
            "rules.broker_volume resolved for %s: mode=%s min_volume=%.6g "
            "volume_step=%.6g (%s)",
            self.symbol,
            rule.mode,
            min_volume,
            volume_step,
            ", ".join(sources),
        )
        grid = BrokerVolumeGrid(
            mode=rule.mode,
            min_volume=min_volume,
            volume_step=volume_step,
            sources=field_sources,
        )
        # The pct-sizing path works in base units (``pip_value = 1.0``)
        # while the fixed-risk branch works in the declared tick
        # convention — ``pip_value`` base units per grid unit. The rule
        # grid is denominated in the fixed-risk unit, so the pct path
        # applies the ``pip_value``-converted copy; with no declared pair
        # (or the 1.0/1.0 units bridge) the factor is 1 and both grids
        # coincide.
        conv = (
            pip_value
            if pip_value is not None
            and math.isfinite(pip_value)
            and pip_value > 0
            else 1.0
        )
        unit_ambiguous = math.isclose(
            conv, 1.0, rel_tol=1e-12, abs_tol=1e-12
        ) and (
            spec_units_per_lot is None
            or not math.isclose(spec_units_per_lot, 1.0, rel_tol=1e-12)
        )
        if unit_ambiguous:
            # ``conv`` is 1, so the resolved grid — whatever its source —
            # applies verbatim in BASE units on every sizing path. On a
            # symbol whose lot differs from one base unit (every spec
            # symbol but the 1.0-unit index CFDs, and every unlisted
            # symbol whose convention is unknown), overrides or
            # ``min_lot``/``lot_step`` params written in the lot
            # convention (0.01) then enforce ~lot-size× too little while
            # the result still claims the broker grid. Warn: the values
            # may be intentional base units, but the ambiguity must be
            # visible. ``units_per_lot == 1`` symbols are exempt — lot
            # and base unit coincide there, so nothing is ambiguous.
            logger.warning(
                "rules.broker_volume: %s is not lot-denominated — the "
                "resolved grid (min_volume=%.6g, volume_step=%.6g) "
                "applies VERBATIM in base units on every sizing path; "
                "values written in the lot convention (e.g. 0.01) are "
                "interpreted as base units here and enforce far less "
                "than the broker minimum. Express the grid in base "
                "units or declare tick_value/tick_size so the lot "
                "grid converts",
                self.symbol,
                min_volume,
                volume_step,
            )
        # Published into ``meta.data["rules"]`` below so a consumer of
        # ``result.json`` — not only the log — can see the applied grid
        # may be lot-convention values enforced verbatim in base units.
        self._broker_volume_unit_ambiguous = unit_ambiguous
        self._broker_volume_pct_grid = (
            BrokerVolumeGrid(
                mode=grid.mode,
                min_volume=grid.min_volume * conv,
                volume_step=grid.volume_step * conv,
                sources=dict(grid.sources),
            )
            if not math.isclose(conv, 1.0, rel_tol=1e-12, abs_tol=1e-12)
            else grid
        )
        return grid

    def _broker_volume_fields(
        self,
        rule: BrokerVolumeRule,
        params: dict[str, Any],
        spec: InstrumentVolumeSpec | None,
        sources: list[str],
        field_sources: dict[str, str],
    ) -> tuple[float, float]:
        """Resolve ``(min_volume, volume_step)`` for ``rule`` (#431).

        Per field the precedence is rule override -> symbol-typical
        instrument spec -> the strategy's ``min_lot``/``lot_step`` sizing
        parameter (the last only reached for symbols no spec covers);
        ``spec`` arrives already suppressed when the run is not
        lot-denominated. Provenance is appended to ``sources`` and
        recorded per field in ``field_sources``.
        """
        values: list[float] = []
        for field_name, override, spec_value, param_name in (
            (
                "min_volume",
                rule.min_volume,
                spec.min_volume if spec is not None else None,
                "min_lot",
            ),
            (
                "volume_step",
                rule.volume_step,
                spec.volume_step if spec is not None else None,
                "lot_step",
            ),
        ):
            values.append(
                self._broker_volume_field(
                    override=override,
                    spec_value=spec_value,
                    param_name=param_name,
                    field_name=field_name,
                    params=params,
                    sources=sources,
                    field_sources=field_sources,
                )
            )
        return values[0], values[1]

    def _broker_volume_field(
        self,
        *,
        override: float | None,
        spec_value: float | None,
        param_name: str,
        field_name: str,
        params: dict[str, Any],
        sources: list[str],
        field_sources: dict[str, str],
    ) -> float:
        """One ``broker_volume`` grid field under the precedence chain."""
        if override is not None:
            sources.append(f"{field_name}=override")
            field_sources[field_name] = "override"
            return float(override)
        if spec_value is not None:
            shadowed = ""
            if params.get(param_name) is not None:
                # The spec outranks the strategy's own declared grid —
                # surface it in the warning AND the resolution log: a
                # silent shadow would size the run on a grid the
                # strategy's broker does not use. The shadowed value is
                # display-only — the spec wins, so a malformed
                # ``min_lot``/``lot_step`` must not be validated (and
                # crash a run that never uses it) just to be logged.
                shadowed_raw = params.get(param_name)
                try:
                    shadowed_text = f"{float(shadowed_raw):.6g}"
                except (TypeError, ValueError):
                    shadowed_text = repr(shadowed_raw)
                logger.warning(
                    "rules.broker_volume: the MT5 spec table overrides "
                    "the strategy's declared %s=%s for %s",
                    param_name,
                    shadowed_text,
                    self.symbol,
                )
                shadowed = f"(shadows {param_name}={shadowed_text})"
            sources.append(f"{field_name}=spec{shadowed}")
            field_sources[field_name] = "spec"
            return float(spec_value)
        sources.append(f"{field_name}=param:{param_name}")
        field_sources[field_name] = f"param:{param_name}"
        return _sizing_value(param_name, params.get(param_name), 0.0)

    def _validate_broker_volume_grid(
        self,
        rule: BrokerVolumeRule,
        min_volume: float,
        volume_step: float,
        *,
        spec_suppressed: bool,
        params: dict[str, Any],
    ) -> None:
        """Fail-closed checks on a resolved ``broker_volume`` grid (#431)."""
        if min_volume <= 0 or volume_step <= 0:
            hint = (
                "set min_volume/volume_step on the rule or the strategy's "
                "min_lot/lot_step parameters"
            )
            if spec_suppressed:
                hint += (
                    " — the MT5 spec table only applies to lot-denominated "
                    "sizing (fixed_risk_amount with declared "
                    "tick_value/tick_size)"
                )
            else:
                hint += (
                    ", or run an MT5-verified symbol "
                    "(EURUSD, USATECH.IDX, USA500.IDX)"
                )
            raise ValueError(
                "rules.broker_volume resolves an incomplete broker volume "
                f"grid for {self.symbol!r}: got min_volume={min_volume}, "
                f"volume_step={volume_step} — {hint}"
            )
        if rule.mode == "round_up":
            # ``round_up`` books ``min_volume`` itself as a quantity, so it
            # must sit on the step grid — a minimum that is not a whole
            # multiple of the step (e.g. 0.15 on 0.1) would publish a
            # volume the broker's own grid cannot express. ``refuse``
            # never books the minimum (it only compares ``volume < min``)
            # and is exempt.
            grid_ratio = min_volume / volume_step
            if not math.isclose(
                grid_ratio, round(grid_ratio), rel_tol=1e-9, abs_tol=1e-9
            ):
                raise ValueError(
                    "rules.broker_volume mode='round_up' requires "
                    f"min_volume to be a whole multiple of volume_step "
                    f"for {self.symbol!r}: got min_volume={min_volume}, "
                    f"volume_step={volume_step}"
                )
        # A strategy ``max_lot`` below the broker step floors to 0 on the
        # rule's grid on the fixed-risk path, which zeroes every sized
        # entry there — warn at resolution rather than let the
        # contradictory config surface as all-skips.
        max_lot = _sizing_value("max_lot", params.get("max_lot"), 0.0)
        if 0 < max_lot < volume_step:
            logger.warning(
                "rules.broker_volume: strategy max_lot %.6g is below the "
                "broker volume_step %.6g for %s — only the fixed-risk "
                "path reads max_lot, where it floors to 0 on the rule's "
                "grid and every sized entry will be skipped",
                max_lot,
                volume_step,
                self.symbol,
            )

    def _broker_volume_refuse(
        self, shares: float, direction: str, *, min_volume: float | None = None
    ) -> float:
        """Count and log a ``broker_volume`` refusal, returning size 0 (#431).

        Live parity (``mode: "refuse"``): a post-cap volume below the
        broker minimum produces no trade — never an upscale beyond the
        risk budget. The count lands on
        ``result.stats["broker_volume_refusals"]``. ``min_volume`` lets
        the pct path name its base-unit minimum; the fixed-risk path
        defaults to the resolved grid's.
        """
        if self._broker_volume is None:
            # ``assert`` would be compiled out under ``python -O`` — this
            # is the last line of defense for a refusal path that must
            # never run without a resolved grid.
            raise RuntimeError(
                "broker_volume refusal counted with no resolved rule"
            )
        self._broker_volume_refusals += 1
        effective_min = (
            self._broker_volume.min_volume
            if min_volume is None
            else min_volume
        )
        logger.warning(
            "Refusing %s %s entry: final (post-cap) volume %.6g is below "
            "the broker minimum %.6g (rules.broker_volume mode=refuse)",
            self.symbol,
            direction,
            shares,
            effective_min,
        )
        return 0.0

    @staticmethod
    def _prices_equal(left: float | None, right: float | None) -> bool:
        """Exact equality of two usable prices (finite and > 0).

        Used for the #801 flat-stop guard: only an exact zero risk distance
        is the case ``RiskEngine`` refuses with its ValueError; invalid
        prices still fail through the risk engine as before.
        """
        if left is None or right is None:
            return False
        try:
            left_value = float(left)
            right_value = float(right)
        except (TypeError, ValueError):
            return False
        return (
            math.isfinite(left_value)
            and left_value > 0
            and right_value == left_value
        )

    def _record_rejected_signal(self, timestamp: Any) -> None:
        """Record a refused entry (#801) for the stored result."""
        self._rejected_signals_count += 1
        if len(self._rejected_signals) >= contract.REJECTED_SIGNALS_MAX_ENTRIES:
            return
        self._rejected_signals.append(
            {
                "time": self._to_iso(timestamp),
                "symbol": self.symbol,
                "reason": contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY,
            }
        )

    def _calculate_position_size(
        self,
        *,
        entry_price: float,
        stop_loss_price: float | None,
        direction: str,
        take_profit_price: float | None = None,
        stop_distance: float | None = None,
        exclude_order: Order | None = None,
        creation_estimate: bool = False,
        refuse_equal_stop: bool = False,
    ) -> float:
        self._last_sizing = None
        self._last_sizing_refusal_reason = None
        # #347: two different denominators now. The per-position exposure cap
        # stays a sizing rule on realized cash (D2); the leverage/margin
        # check is MT5-style and judges the order against FREE MARGIN
        # (equity − used margin), clamping to the broker maximum instead of
        # refusing. ``self._max_leverage`` is the broker maximum for the
        # account/asset; unknown → 1x.
        exposure_limit = self._max_position_exposure_pct

        pending_positions = sum(
            order is not exclude_order for order in self.pending_orders
        )
        signal = TradeSignal(
            action="buy" if str(direction).upper() == "LONG" else "sell",
            symbol=self.symbol,
            entry_price=float(entry_price),
            stop_loss=stop_loss_price,
            take_profit=take_profit_price,
            timeframe=self.config.timeframe,
            metadata={
                # C2: pending orders count toward max_positions — a
                # pending order is committed intent, not free capacity.
                "current_positions": len(self.positions) + pending_positions,
                "pending_positions": pending_positions,
            },
        )

        # #170: resolve -- and thereby validate -- the declared risk amount
        # here, BEFORE any stop-dependent branch. `nan > 0`, `-inf > 0` and a
        # negative amount all compare False, so a value checked after a gate is
        # checked too late: at the merge base (`risk_amount =
        # float(fixed_risk_amount)` inside
        # `if fixed_risk_amount is not None and stop_loss_price is not None`,
        # then only `if risk_amount > 0 and risk_distance > 0`), an unusable
        # amount fell through to `risk_per_trade_pct` on two paths -- with a
        # usable stop distance, and with no stop at all -- a size computed
        # under a different risk rule than the config declares, with no error
        # at all. (The third case, a stop exactly at the entry, already
        # raised, but from `RiskEngine`: "entry_price and stop_loss must
        # differ" -- it names the distance, never the amount.) Resolving
        # first refuses the amount on all three, and keeps the right
        # diagnosis. `0.0` -- and an absent key -- is the documented "off"
        # idiom and keeps falling through unchanged.
        risk_amount = _configured_risk_amount(self.config.parameters)

        # #431: the ``broker_volume`` rule does not apply to an order's
        # creation-time estimate — EVERY order type (MARKET included) is
        # re-sized at the fill price, and the rule binds there, so
        # flooring/raising/counting on the estimate would diverge from
        # live, which sizes once at the fill. The pct path applies the
        # base-unit copy of the grid (converted by ``pip_value`` at
        # resolution); the fixed-risk branch applies the grid in its own
        # sizing unit.
        volume_rule = None if creation_estimate else self._broker_volume
        pct_rule = None if creation_estimate else self._broker_volume_pct_grid
        self._last_volume_grid = None
        self._last_unfloored_size = None

        if risk_amount > 0 and stop_loss_price is not None:
            # #170: the tick pair and the broker grid only apply to the
            # fixed-risk conversion, so they stay with their branch -- but
            # they are resolved -- and thereby validated -- above the
            # risk-distance gate below. An unusable stop distance is refused
            # further down either way (no risk distance = no size); what
            # resolving here buys is that a configured `tick_value: 0` (or a
            # negative grid value) is reported as the config error it is,
            # whatever the bar data does, instead of being reached only when
            # the distances happen to be usable.
            tick_value = _sizing_value(
                "tick_value", self.config.parameters.get("tick_value"), 1.0, positive=True
            )
            tick_size = _sizing_value(
                "tick_size", self.config.parameters.get("tick_size"), 1.0, positive=True
            )
            max_lot = _sizing_value("max_lot", self.config.parameters.get("max_lot"), 0.0)
            # #431 ``broker_volume`` rule: the resolved broker grid replaces
            # the strategy lot metadata for the volume floor and minimum on
            # this run (`max_lot` is untouched — the rule sets no ceiling).
            # ``refuse`` mode never raises a sub-minimum size — the
            # entry is refused below, like live; ``round_up`` keeps the
            # legacy raise-to-minimum. When the rule binds, ``min_lot``/
            # ``lot_step`` are never read — resolving them through
            # ``_sizing_value`` anyway would validate (and could crash on)
            # a shadowed value the run does not use. The same holds for a
            # creation-time ESTIMATE under a configured rule: the estimate
            # is raw (unfloored, unraised, unrefused) — the fill re-size
            # applies the grid — so it must not read the shadowed strategy
            # params either, or a strategy grid coarser than the rule's
            # would floor the estimate to zero and silently skip order
            # creation.
            if volume_rule is not None:
                lot_step = volume_rule.volume_step
                min_lot = volume_rule.min_volume
            elif creation_estimate and self._broker_volume is not None:
                lot_step = 0.0
                min_lot = 0.0
            else:
                lot_step = _sizing_value("lot_step", self.config.parameters.get("lot_step"), 0.0)
                min_lot = _sizing_value("min_lot", self.config.parameters.get("min_lot"), 0.0)
            refuse_volume = (
                volume_rule is not None and volume_rule.mode == "refuse"
            )
            # #801: a sizing stop exactly at the entry price is a zero risk
            # distance and the risk engine refuses it. In a backtest run
            # refuse only this entry and let the rest of the run continue.
            # An explicit positive ``stop_distance`` (ATR sizing) gives the
            # risk engine a usable distance, so that case still sizes as
            # before. The check sits after the fixed-risk parameter
            # validation above so an unusable tick pair / lot grid still
            # fails as a config error.
            if (
                refuse_equal_stop
                and stop_loss_price is not None
                and not (stop_distance is not None and stop_distance > 0)
                and self._prices_equal(entry_price, stop_loss_price)
            ):
                self._last_sizing_refusal_reason = (
                    contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY
                )
                return 0.0
            # MT5 parity: when the strategy provides an explicit stop distance
            # (e.g. ATR-based, as the MT5 EA computes lots from the ATR
            # distance at order time), size from it directly instead of
            # deriving it from |entry - stop|. The derived form inherits
            # fill-price noise (bid/ask, next-open gaps) that MT5 lots never
            # see. Falls back to the derived form when no distance is given.
            if stop_distance is not None and stop_distance > 0:
                risk_distance = float(stop_distance)
            else:
                risk_distance = abs(float(entry_price) - float(stop_loss_price))
            if risk_distance > 0:
                # #279: the fixed-risk branch routes through
                # ``_fixed_risk_engine`` via ``risk_amount_override`` on its
                # own configurable exposure/position limits; ``pip_value =
                # tick_value / tick_size`` is the engine's unit contract
                # (account-currency P&L of one size unit per 1.0 price move).
                # The accepted size is then recomputed in the MT5
                # ``(risk / distance) * (tick_size / tick_value)`` order -
                # bit-identical to the legacy/MT5 formula the parity
                # protocol pins. ``_last_sizing`` keeps the decision (and
                # any rejection reason) for the caller's skip log.
                pip_factor = tick_value / tick_size
                sized_order = self._fixed_risk_engine.calculate_position_size(
                    signal=signal,
                    # F21 (D2): realized cash, same basis as the pct path.
                    account_balance=float(self._sizing_equity),
                    pip_value=pip_factor,
                    # Open risk is measured in account currency, so the
                    # exposure sum scales |entry - stop| * qty by the same
                    # pip factor.
                    current_exposure=self._current_risk_exposure(
                        float(entry_price),
                        exclude_order=exclude_order,
                        pip=pip_factor,
                    ),
                    # The per-position notional ceiling stays in
                    # ``_apply_notional_caps`` below: the engine's notional
                    # unit (qty * price * pip - true contract notional for
                    # lot-denominated symbols) differs from the native cap's
                    # qty * price convention. ``inf`` is the documented
                    # uncapped value.
                    max_notional_per_trade=math.inf,
                    risk_amount_override=risk_amount,
                    stop_distance_override=(
                        float(stop_distance)
                        if stop_distance is not None and stop_distance > 0
                        else None
                    ),
                    # #279 Q1 (settled: caps off by default): ``None`` on the
                    # BacktestConfig fields means UNCAPPED here - setting a
                    # field opts that one cap back in.
                    max_positions=(
                        int(self.config.fixed_risk_max_positions)
                        if self.config.fixed_risk_max_positions is not None
                        else math.inf
                    ),
                    max_total_exposure=(
                        float(self.config.fixed_risk_max_total_exposure)
                        if self.config.fixed_risk_max_total_exposure is not None
                        else math.inf
                    ),
                )
                self._last_sizing = sized_order
                if (
                    sized_order.decision is None
                    or not sized_order.decision.accepted
                    or sized_order.position_size <= 0
                ):
                    # Engine rejection (max_positions / max_total_exposure)
                    # or a non-positive size - the same zero the leverage
                    # clamp produces.
                    return 0.0
                # ``sized_order.risk_amount`` is the accepted (possibly
                # exposure-clamped) risk; unclamped it can carry the
                # engine's own float reassociation, so ``min`` keeps the
                # exact configured amount whenever the engine did not
                # reduce it - the MT5-order recompute below must see the
                # declared value bit-for-bit.
                accepted_risk = min(risk_amount, float(sized_order.risk_amount))
                shares = (accepted_risk / risk_distance) * (
                    tick_size / tick_value
                )
                raw_shares = shares
                if lot_step > 0:
                    shares = _floor_to_lot_grid(shares, lot_step)
                # #431 refusal attribution: a positive risk-accepted size
                # the broker grid floored to 0 IS a broker-volume refusal;
                # a zero produced later by ``max_lot`` or the
                # leverage/exposure caps is a ceiling/margin rejection —
                # live never reaches its volume check for those.
                grid_zeroed = raw_shares > 0 and shares <= 0
                # #431: ``refuse`` mode skips the raise — a sub-minimum size
                # flows to the post-cap check, which refuses and counts it.
                if min_lot > 0 and not refuse_volume:
                    shares = max(shares, min_lot)
                # Size the two skip WARNINGs below report as "before caps":
                # the raw conversion, floored to the grid and raised to
                # `min_lot`. `uncapped_shares` (below) is the size the
                # leverage/exposure cap may reduce -- it is captured AFTER
                # `max_lot`, because max_lot is a broker limit, not a cap the
                # re-normalisation guard compares against.
                pre_cap_shares = shares
                if max_lot > 0:
                    # Issue #151: max_lot is a broker limit too. Floor it once
                    # to the grid so the cap is a grid value and needs no
                    # re-normalisation of its own.
                    max_lot_grid = (
                        _floor_to_lot_grid(max_lot, lot_step) if lot_step > 0 else max_lot
                    )
                    shares = min(shares, max_lot_grid)
                uncapped_shares = shares
                # #347: the exposure cap (realized cash) and the free-margin
                # leverage clamp live in `_apply_notional_caps`; the opt-out
                # `cap_fixed_risk_by_leverage=false` skips only the margin clamp.
                cap_by_leverage = bool(
                    self.config.parameters.get("cap_fixed_risk_by_leverage", True)
                )
                shares = self._apply_notional_caps(
                    shares,
                    entry_price=float(entry_price),
                    exposure_limit=exposure_limit,
                    lot_step=lot_step,
                    cap_by_leverage=cap_by_leverage,
                )
                if lot_step > 0:
                    # Under a ``broker_volume`` rule the replay applies the
                    # minimum itself, so it needs the size before the raise.
                    unfloored = (
                        max(raw_shares, min_lot) if volume_rule is None else raw_shares
                    )
                    if max_lot > 0:
                        unfloored = min(unfloored, max_lot_grid)
                    self._last_unfloored_size = self._apply_notional_caps(
                        unfloored,
                        entry_price=float(entry_price),
                        exposure_limit=exposure_limit,
                        lot_step=0.0,
                        cap_by_leverage=cap_by_leverage,
                    )
                # Issue #151: the leverage/exposure cap is a raw
                # equity/price ratio, so it can leave a size off the
                # `lot_step` grid -- a size the broker would reject. Only a
                # size the cap actually reduced is re-floored: an uncapped
                # size may legitimately sit off-grid (e.g. raised to an
                # off-grid `min_lot`) and must stay untouched.
                if shares < uncapped_shares and lot_step > 0:
                    shares = _floor_to_lot_grid(shares, lot_step)
                # A size below `min_lot` after the caps is SKIPPED (size 0),
                # never raised back up: the caps make it unaffordable at the
                # minimum, and a max_lot below min_lot admits no valid size.
                # One exception, and only with a grid (`lot_step > 0`): the
                # grid floor returns exact decimal products, so `shares` can
                # only land below `min_lot` inside the snap band when
                # `min_lot` itself is OFF the grid a hair above a grid
                # multiple (`min_lot = 0.9000000005` vs floor 0.9). The
                # broker accepts that size as `min_lot`, so within a small
                # relative tolerance snap it up to `min_lot` and take the
                # trade instead of skipping it. Without a grid there is no
                # floored product to sit an ulp low: a capped raw ratio within
                # the band below `min_lot` is a cap the configured minimum
                # exceeds, and raising it to `min_lot` would push the size
                # above the cap that just reduced it -- skip it instead.
                if min_lot > 0 and shares < min_lot:
                    # #431 ``refuse`` compares exactly like live
                    # (``volume < min_volume``): no snap band — a cap-
                    # reduced volume an ulp below the minimum is refused,
                    # not traded at the minimum above the cap.
                    if (
                        lot_step > 0
                        and not refuse_volume
                        and math.isclose(shares, min_lot, rel_tol=1e-9)
                    ):
                        shares = min_lot
                    elif refuse_volume:
                        # #431 live parity: the final (post-cap) volume is
                        # below the broker minimum — refuse and count it,
                        # but only a real sub-minimum volume: a positive
                        # post-cap size, or a positive risk-accepted size
                        # the broker grid itself floored to 0
                        # (``grid_zeroed``). A zero the leverage/exposure
                        # caps or a sub-step ``max_lot`` produced is a
                        # margin/ceiling rejection — live never reaches its
                        # volume check for those — so it is NOT counted and
                        # falls through to the zero-size warning below.
                        if shares > 0 or grid_zeroed:
                            return self._broker_volume_refuse(shares, direction)
                    else:
                        logger.warning(
                            "Skipping order: fixed-risk size %.6g is below min_lot %.6g after caps "
                            "(size before caps %.6g, before the leverage/exposure cap %.6g, "
                            "max_lot %.6g)",
                            shares,
                            min_lot,
                            pre_cap_shares,
                            uncapped_shares,
                            max_lot,
                        )
                        return 0.0
                if shares <= 0.0:
                    # The caps can floor a size to zero outright: with
                    # `0 < max_lot < lot_step` the grid floor of the cap is
                    # 0 (and `min_lot == 0` leaves no lower bound to catch
                    # it above). The trade is dropped either way -- say so
                    # with the same WARNING the min_lot skip above logs,
                    # instead of returning the zero silently.
                    logger.warning(
                        "Skipping order: fixed-risk size is zero after caps "
                        "(size before caps %.6g, before the leverage/exposure cap %.6g, "
                        "min_lot %.6g, max_lot %.6g, lot_step %.6g)",
                        pre_cap_shares,
                        uncapped_shares,
                        min_lot,
                        max_lot,
                        lot_step,
                    )
                    return 0.0
                self._last_volume_grid = volume_rule
                return max(shares, 0.0)

        if self._risk_enabled:
            # #801: same flat-stop refusal on the percentage branch (no
            # fixed_risk_amount configured). Only exact equality is caught;
            # every other risk-engine sizing error still raises.
            if (
                refuse_equal_stop
                and stop_loss_price is not None
                and self._prices_equal(entry_price, stop_loss_price)
            ):
                self._last_sizing_refusal_reason = (
                    contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY
                )
                return 0.0
            # #279: a ``stop_distance``-only fixed-risk order has no stop at
            # creation, so its creation-time estimate lands on this pct path
            # even though the fill-time re-size applies the fixed-risk
            # branch. The fixed-risk aggregate/position caps are OFF by
            # default; the pct engine's own defaults (5% exposure,
            # TRADE_ENGINE_MAX_POSITIONS) must not veto the estimate — pass
            # the same per-call overrides the fixed-risk branch uses, so an
            # opted-in ``fixed_risk_max_*`` still binds here exactly as it
            # will at the fill. The estimate only needs to not spuriously
            # reject: the fill sets the final size.
            fixed_risk_estimate = (
                risk_amount > 0
                and stop_distance is not None
                and stop_distance > 0
            )
            if fixed_risk_estimate:
                estimate_max_positions: int | float | None = (
                    int(self.config.fixed_risk_max_positions)
                    if self.config.fixed_risk_max_positions is not None
                    else math.inf
                )
                estimate_max_exposure: float | None = (
                    float(self.config.fixed_risk_max_total_exposure)
                    if self.config.fixed_risk_max_total_exposure is not None
                    else math.inf
                )
            else:
                estimate_max_positions = None
                estimate_max_exposure = None
            sized_order = self._risk_engine.calculate_position_size(
                signal=signal,
                # F21 (D2): realized cash, NOT the mark-to-market
                # ``self.equity`` — an open position's paper PnL must not
                # change the size of the next entry.
                account_balance=float(self._sizing_equity),
                pip_value=1.0,
                current_exposure=self._current_risk_exposure(
                    float(entry_price), exclude_order=exclude_order
                ),
                # #347: only the realized-cash exposure cap goes into the
                # risk engine; the leverage/margin ceiling is applied
                # afterwards on free margin. With no exposure cap there is
                # no engine-level ceiling — math.inf is the documented
                # "uncapped" value (the post-cap is the real leverage bound).
                # N01 follow-up: unset means bounded by ``max_leverage``,
                # restored deliberately — the maintainer wants every
                # strategy to size up to its declared leverage.
                max_notional_per_trade=(
                    exposure_limit if exposure_limit is not None else math.inf
                ),
                max_positions=estimate_max_positions,
                max_total_exposure=estimate_max_exposure,
            )
            self._last_sizing = sized_order
            if (
                sized_order.decision is None
                or not sized_order.decision.accepted
                or sized_order.position_size <= 0
            ):
                # Same gate as the fixed-risk branch: a RiskEngine
                # rejection (missing_stop, max_positions, …) or a
                # non-positive size returns 0 BEFORE the broker-volume
                # rule — otherwise ``round_up`` would resurrect a rejected
                # entry at the broker minimum and ``refuse`` would count a
                # rejection as a volume refusal, neither of which live
                # does (live refuses on the risk reason first).
                return 0.0
            shares = float(sized_order.position_size)
        else:
            # C1 (owner decision): HARD ERROR without explicit sizing —
            # no silent full-equity default. Without config there is no trade.
            raise ValueError(
                "Risk sizing is not configured (risk_per_trade_pct unset and "
                "no fixed_risk_amount); refusing the full-equity default. "
                "Set risk_per_trade_pct or fixed_risk_amount explicitly."
            )

        # F21 (D2): the per-position notional cap stays denominated in
        # realized sizing cash; #347: the leverage/margin cap is free margin.
        # The grid is resolved -- and thereby validated (#170) -- here for the
        # risk-engine path; the fixed-risk branch resolved it above. When
        # the ``broker_volume`` rule binds, the strategy ``lot_step`` is
        # shadowed and never read — skip its validation like the
        # fixed-risk branch does for ``min_lot``/``lot_step``. A
        # creation-time estimate under a configured rule likewise stays
        # raw: it must not read the shadowed ``lot_step`` (a strategy grid
        # coarser than the rule's would floor the estimate to zero and
        # silently skip order creation before the fill re-size runs).
        if pct_rule is not None:
            # #431 ``broker_volume`` rule on the pct path: the resolved
            # broker grid — expressed in base units via ``pip_value`` —
            # replaces the strategy lot_step for the notional caps' grid
            # flooring. ``round_up`` raises a sub-minimum size BEFORE the
            # caps so they still bind — the same order the fixed-risk
            # branch applies; ``refuse`` is checked AFTER them on the
            # final volume, like live's submitted-volume check.
            lot_step = pct_rule.volume_step
            if pct_rule.volume_step > 0:
                self._last_unfloored_size = self._apply_notional_caps(
                    shares,
                    entry_price=float(entry_price),
                    exposure_limit=exposure_limit,
                    lot_step=0.0,
                )
                shares = _floor_to_lot_grid(shares, pct_rule.volume_step)
            if pct_rule.mode == "round_up" and pct_rule.min_volume > 0:
                shares = max(shares, pct_rule.min_volume)
        elif creation_estimate and self._broker_volume is not None:
            # Creation estimate under a configured rule: raw, unfloored —
            # the fill re-size applies the grid; never read the shadowed
            # strategy ``lot_step``.
            lot_step = 0.0
        else:
            lot_step = _sizing_value("lot_step", self.config.parameters.get("lot_step"), 0.0)
            # #746: MT5 floors percent-risk lots to ``SYMBOL_VOLUME_STEP``
            # (``MathFloor(lot/step)*step``) — a broker would reject an
            # off-grid size, so the pct path floors to the strategy's
            # declared grid exactly like the fixed-risk branch above. With
            # no ``lot_step`` (``0.0``) there is no grid and the size is
            # untouched. The creation-time estimate stays raw, as it does
            # under a ``broker_volume`` rule: every fill re-sizes, and an
            # estimate floored to zero would drop an order whose fill-time
            # size is at least one step — including a ``stop_distance``-only
            # fixed-risk order, which is only *estimated* on this path.
            if creation_estimate:
                lot_step = 0.0
            if lot_step > 0:
                self._last_unfloored_size = self._apply_notional_caps(
                    shares,
                    entry_price=float(entry_price),
                    exposure_limit=exposure_limit,
                    lot_step=0.0,
                )
                shares = _floor_to_lot_grid(shares, lot_step)
        capped = self._apply_notional_caps(
            shares,
            entry_price=float(entry_price),
            exposure_limit=exposure_limit,
            lot_step=lot_step,
        )
        # Post-cap the size can sit off the grid again (a cap that bound is a
        # raw equity/price ratio): re-floor a cap-reduced size only — an
        # uncapped size may legitimately sit off-grid (e.g. ``round_up``
        # raised it to an off-grid minimum) and must stay untouched.
        if capped < shares and lot_step > 0:
            capped = _floor_to_lot_grid(capped, lot_step)
        if pct_rule is not None:
            # The minimum applies to the final volume — ``refuse`` counts and
            # skips it, ``round_up`` skips rather than raise above the cap.
            if pct_rule.min_volume > 0 and capped < pct_rule.min_volume:
                if (
                    lot_step > 0
                    and pct_rule.mode != "refuse"
                    and math.isclose(
                        capped, pct_rule.min_volume, rel_tol=1e-9
                    )
                ):
                    capped = pct_rule.min_volume
                elif pct_rule.mode == "refuse":
                    # Count only a real sub-minimum volume: a positive
                    # post-cap size below the minimum, or a positive
                    # risk-accepted size the broker grid floored to 0
                    # (``shares <= 0`` pre-cap). A zero the
                    # leverage/exposure caps produced is a margin
                    # rejection — live never reaches its volume check —
                    # so it is skipped without a refusal count.
                    if capped > 0 or shares <= 0:
                        return self._broker_volume_refuse(
                            capped, direction, min_volume=pct_rule.min_volume
                        )
                    return 0.0
                else:
                    logger.warning(
                        "Skipping order: size %.6g is below the broker "
                        "minimum %.6g after caps",
                        capped,
                        pct_rule.min_volume,
                    )
                    return 0.0
        self._last_volume_grid = pct_rule
        return capped

    @staticmethod
    def _to_iso(value: Any) -> str:
        return to_iso_utc(value)

    @staticmethod
    def _row_iso(row: Any) -> str:
        """``_to_iso`` of the row's timestamp, formatted once per run and bar."""
        if type(row) is BarRow:
            return row.iso_timestamp()
        return to_iso_utc(row["timestamp"])

    def _bar_spread(self, row: pd.Series) -> float:
        """Legacy ``spread_price_col`` spread in price units, for one-sided frames.

        #472: a row that carries usable ``ask_*`` values states the ask
        exactly, so the configured spread column is not consulted for it
        (and cannot be charged on top of the ask — ``run`` also
        re-resolves the slippage model without it on frames with usable
        ask columns). On a row/frame WITHOUT usable ask values the rule is:
        ``ask = bid + spread_price_col`` when the column is configured,
        else ``ask = bid`` — and the same fill/trigger table applies on
        that derived ask (buys on it, sells on the bid, SHORT SL/TP trigger
        on it). This is a deliberate semantics change on
        ``spread_price_col`` frames: previously a SHORT stop triggered on
        the bid and filled at level + spread.
        """
        if has_ask_side(row):
            return 0.0
        return resolve_bar_spread(row, self.config.parameters.get("spread_price_col"))

    def _equity_proportional_for_stop(self, stop_loss_price: float | None) -> bool:
        """A-M4 (D5): may the shared-equity replay re-scale an order sized from this stop?

        Fixed-amount (`fixed_risk_amount`) sizing is absolute-$ and must NOT be
        re-scaled by the multi-symbol replay; percentage sizing must be. The
        test is the branch gate of `_calculate_position_size` itself
        (`risk_amount > 0 and stop_loss_price is not None`), so the flag can
        never describe a rule the final quantity was not sized by -- at order
        creation and again at the fill-time re-size, which can select the
        OTHER branch: a strategy that emits only `stop_distance` has no stop
        at creation, so its order is percentage-sized there, while the stop
        synthesized from `stop_distance` at fill sizes the same order by the
        fixed-amount branch.

        #170: `fixed_risk_amount: 0.0` is the documented "off" idiom, so such
        an order is percentage-sized and the replay must re-scale it exactly
        like an absent key; a multi-symbol run must not silently stop
        re-scaling a percentage-sized position because that key was spelled
        out. Asking the resolver the sizing path uses keeps the two in step
        and makes an unusable value raise here too.
        """
        risk_amount = _configured_risk_amount(self.config.parameters)
        return not (risk_amount > 0 and stop_loss_price is not None)

    def _atr_sizing_distance(self, row: pd.Series) -> float | None:
        """ATR sizing distance for a bar with no finite stop (#484 follow-up).

        Parity with the removed vectorbt adapter's ``_resolve_stop_distance``:
        the first published ``atr*``-prefixed signal supplies the risk
        distance verbatim — ``stop_distance = ATR``, multiplier 1.0 (a
        strategy's own ``atr_stop_mult`` only shaped the protective level it
        emitted, never this sizing distance). "First" means the first
        ``atr*`` column in ``_signals_frame`` column order — for tuple
        output that is indicator publication order, the same selection the
        adapter's ``_find_indicator_series`` made; pinned by
        ``test_native_atr_first_published_column_wins``. A NaN value on the
        first ``atr*`` column means no distance, exactly like vectorbt; an
        uninterpretable or non-positive value is a loud error there too.
        """
        frame = self._signals_frame
        if frame is None:
            return None
        key = next(
            (
                column
                for column in frame.columns
                if str(column).lower().startswith("atr")
            ),
            None,
        )
        if key is None:
            return None
        value = row.get(key)
        # A boolean is never a distance (#601): ``float(True)`` is ``1.0``,
        # checked before ``pd.isna`` like every sibling level parser.
        if is_bool_value(value):
            raise ValueError("ATR value must be numeric")
        if pd.isna(value):
            return None
        try:
            atr_value = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("ATR value must be numeric") from exc
        if not math.isfinite(atr_value) or atr_value <= 0:
            raise ValueError("ATR value must be finite and > 0")
        return atr_value

    @staticmethod
    def _order_atr_sizing_stop(order: Order, entry_price: float) -> float | None:
        """Synthetic sizing stop for an ATR-distance order at fill time.

        The distance is exact — ``|fill - (fill -/+ d)| == d`` — and the
        price exists only inside the sizing call: ``order.stop_loss`` stays
        unset, so no protective stop is armed (vectorbt recorded the level
        on the trade but never executed it).
        """
        distance = getattr(order, "_atr_sizing_distance", None)
        if distance is None:
            return None
        return (
            float(entry_price) - float(distance)
            if order.direction == "LONG"
            else float(entry_price) + float(distance)
        )

    _ENTRY_ORDER_TYPES: ClassVar[dict[str, OrderType]] = {
        "market": OrderType.MARKET,
        "stop": OrderType.STOP,
        "limit": OrderType.LIMIT,
    }

    @staticmethod
    def _entry_signal_raw(row: pd.Series, key: str) -> Any:
        try:
            value = row.get(key)
        except (AttributeError, KeyError):
            return None
        if value is None:
            return None
        try:
            if bool(pd.isna(value)):
                return None
        except (TypeError, ValueError):
            # Array-like or otherwise uninspectable: hand it to the typed
            # parsers below, which fail loudly on what they cannot use.
            pass
        return value

    @classmethod
    def _entry_signal_price(cls, row: pd.Series, key: str) -> float | None:
        """A usable pending-entry price level, or ``None`` when absent.

        Mirrors the level discipline of ``_extract_levels``: a boolean is
        never a price, NaN means "no level on this bar", and anything else
        unreadable fails loudly rather than silently degrading the order.

        The absent marker differs from ``parse_optional_distance`` on purpose:
        a *price* is strictly positive, so ``<= 0`` is invalid data and
        refuses, while a *distance* legitimately bottoms out at ``0.0``
        (zero-ATR bars) and ``<= 0`` is the documented "no distance" idiom
        — see ``_entry_signal_distance`` and ``shared.money`` (#601).
        """
        value = cls._entry_signal_raw(row, key)
        if value is None:
            return None
        if is_bool_value(value):
            raise ValueError(f"{key} must be a price, got boolean {value!r}")
        try:
            level = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{key} must be a price, got {value!r}") from exc
        if not math.isfinite(level) or level <= 0:
            raise ValueError(f"{key} must be a finite price > 0, got {value!r}")
        return level

    @classmethod
    def _entry_signal_distance(cls, row: pd.Series, key: str) -> float | None:
        """A usable ``stop_distance``-style distance, or ``None`` when absent.

        The absent-vs-refuse rule itself lives in
        ``shared.money.parse_optional_distance`` — the same helper the risk
        engine's ``fallback_stop`` uses, so live sizing and the native
        backtest cannot drift on the same signal's distance (#601). NaN
        means "no distance on this bar"; ``0.0`` — which shipped strategies
        legitimately emit on zero-ATR bars — is the documented "no
        distance" idiom, not a guessed stop and not a run abort. Callers
        that also need cell *absence* (the ATR fallback gate) use the
        two-verdict ``parse_optional_distance_absence`` from the same module —
        never the parsed ``None``, which conflates absent with
        present-non-positive.
        """
        value = cls._entry_signal_raw(row, key)
        return parse_optional_distance(value, field=key)

    def _entry_order_spec(
        self, row: pd.Series, i: int
    ) -> tuple[OrderType, float | None, int | None, Any]:
        """Resolve the pending-entry contract keys on one signal bar (#525).

        Returns ``(order_type, level, expires_index, expires_time)``:

        - ``entry_order_type`` in ``{"market", "stop", "limit"}`` (case
          insensitive, default ``market``). An explicit ``entry_stop`` level
          with no explicit type implies ``stop`` — the vectorbt mapping.
        - ``entry_price`` is the pending level for ``stop``/``limit``;
          ``entry_stop`` is the stop-only legacy alias (``entry_price`` wins
          when both are usable). A pending type without a level refuses.
        - ``entry_expiry_bars`` (integer >= 1) bounds the fill window to the
          next N bars; ``entry_expiry_time`` (ISO 8601) expires the order at
          the first bar whose timestamp reaches it. Either bound may be
          given; both apply (earliest wins). Market orders ignore expiry.
        """
        entry_price_level = self._entry_signal_price(row, "entry_price")
        entry_stop_level = self._entry_signal_price(row, "entry_stop")
        order_type = self._entry_order_type(row, entry_stop_level)
        level = self._entry_pending_level(
            order_type, entry_price_level, entry_stop_level
        )
        expires_index, expires_time = self._entry_expiry_bounds(row, i, order_type)
        return order_type, level, expires_index, expires_time

    def _entry_order_type(
        self, row: pd.Series, entry_stop_level: float | None
    ) -> OrderType:
        raw_type = self._entry_signal_raw(row, "entry_order_type")
        if raw_type is None:
            return OrderType.STOP if entry_stop_level is not None else OrderType.MARKET
        if is_bool_value(raw_type):
            raise ValueError(
                f"entry_order_type must be 'market', 'stop' or 'limit', "
                f"got boolean {raw_type!r}"
            )
        spelling = str(raw_type).strip().lower()
        if spelling not in self._ENTRY_ORDER_TYPES:
            raise ValueError(
                f"entry_order_type must be 'market', 'stop' or 'limit', "
                f"got {raw_type!r}"
            )
        return self._ENTRY_ORDER_TYPES[spelling]

    @staticmethod
    def _entry_pending_level(
        order_type: OrderType,
        entry_price_level: float | None,
        entry_stop_level: float | None,
    ) -> float | None:
        if order_type == OrderType.STOP:
            level = (
                entry_price_level
                if entry_price_level is not None
                else entry_stop_level
            )
            if level is None:
                raise ValueError(
                    "entry_order_type='stop' requires a level via 'entry_price' "
                    "or 'entry_stop'"
                )
            return level
        if order_type == OrderType.LIMIT:
            if entry_price_level is None:
                raise ValueError(
                    "entry_order_type='limit' requires a level via 'entry_price'"
                )
            return entry_price_level
        return None

    def _entry_expiry_bounds(
        self, row: pd.Series, i: int, order_type: OrderType
    ) -> tuple[int | None, Any]:
        if order_type == OrderType.MARKET:
            return None, None
        expires_index: int | None = None
        expires_time: Any = None
        expiry_bars_raw = self._entry_signal_raw(row, "entry_expiry_bars")
        if expiry_bars_raw is not None:
            if is_bool_value(expiry_bars_raw):
                raise ValueError(
                    f"entry_expiry_bars must be a whole number >= 1, "
                    f"got boolean {expiry_bars_raw!r}"
                )
            try:
                expiry_bars = float(expiry_bars_raw)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    f"entry_expiry_bars must be a whole number >= 1, "
                    f"got {expiry_bars_raw!r}"
                ) from exc
            if (
                not math.isfinite(expiry_bars)
                or expiry_bars < 1
                or not expiry_bars.is_integer()
            ):
                raise ValueError(
                    f"entry_expiry_bars must be a whole number >= 1, "
                    f"got {expiry_bars_raw!r}"
                )
            expires_index = i + int(expiry_bars)

        expiry_time_raw = self._entry_signal_raw(row, "entry_expiry_time")
        if expiry_time_raw is not None:
            try:
                expires_time = _expiry_time(expiry_time_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"entry_expiry_time must be an ISO 8601 timestamp, "
                    f"got {expiry_time_raw!r}"
                ) from exc
            if pd.isna(expires_time):
                raise ValueError(
                    f"entry_expiry_time must be an ISO 8601 timestamp, "
                    f"got {expiry_time_raw!r}"
                )
        return expires_index, expires_time

    def _retire_superseded_pending_entries(
        self, direction: str, *, replace_same_side: bool
    ) -> None:
        """Cancel pending entry orders a new entry signal supersedes (#525).

        An entry signal in the opposite direction cancels every resting
        pending entry (``replace_same_side=False`` still drops the other
        side). A new *pending* order additionally replaces same-side resting
        orders, keeping at most one pending entry per symbol and side.
        MARKET orders never replace a same-side pending order — they are not
        "a new pending order" in the contract's sense.
        """
        if not self.pending_orders:
            return
        keep: list[Order] = []
        for order in self.pending_orders:
            # ``is_pending_entry`` (not ``== OrderType.MARKET``): an order
            # whose type escaped coercion must be KEPT, not cancelled —
            # misclassifying it as pending would drop a live MARKET fill.
            if not is_pending_entry(order):
                keep.append(order)
                continue
            superseded = order.direction != direction or (
                replace_same_side and order.direction == direction
            )
            if superseded:
                self._pending_entry_stats["cancelled"] += 1
            else:
                keep.append(order)
        # In-place: a caller holding a reference to the list must not keep
        # seeing cancelled orders as still resting.
        self.pending_orders[:] = keep

    def _cancel_resting_pending_entries(self, *, before_index: int) -> None:
        """Cancel pending entry orders an ``exits`` signal retires (#528).

        An exits signal means the strategy is done with this symbol: every
        resting pending entry counts ``cancelled``. Orders created on THIS
        bar (``created_index == before_index``) are not "resting" yet — the
        live path cancels working orders before submitting the bar's entry
        intent, so a same-bar entry+exit keeps its entry (parity).
        """
        if not self.pending_orders:
            return
        keep: list[Order] = []
        for order in self.pending_orders:
            if is_pending_entry(order) and order.created_index < before_index:
                self._pending_entry_stats["cancelled"] += 1
            else:
                keep.append(order)
        self.pending_orders[:] = keep

    @staticmethod
    def _nominal_next_time(
        timestamps: list, i: int
    ) -> pd.Timestamp | None:
        """Estimated end of bar ``i`` when it is the LAST bar (#528).

        ``next_time`` is ``None`` on the final bar, but the pending-entry
        expiry clip needs a boundary to tell "expires inside this bar"
        from "expires after the data ends". The spacing between the last
        two bar opens is the bar duration for regular timeframe data; on
        session-gap boundaries it overestimates, which only makes the
        expiry clip more conservative (a bar is excluded, never filled
        past expiry).
        """
        if i <= 0 or len(timestamps) < 2:
            return None
        return timestamps[i] + (timestamps[i] - timestamps[i - 1])

    @staticmethod
    def _pending_entry_expired(order: Order, bar_time: pd.Timestamp, i: int) -> bool:
        if order.expires_index is not None and i > order.expires_index:
            return True
        if order.expires_time is not None and bar_time >= order.expires_time:
            return True
        return False

    def _create_order(self, row: pd.Series, i: int, direction: str) -> None:
        # #431 INVARIANT: every entry order is created here, so the breaker
        # gate below sees every one of them. A new entry path in this area
        # (a scale-in, a re-entry, a bracket child) that appends an order
        # without passing through here would fill while the breaker is
        # latched — the refusal failing open. Today ``pending_orders.append``
        # has exactly one caller, the tail of this method.
        # (#601) ``float(True)`` is ``1.0`` — a boolean bar close used to price
        # the order at 1.0 (it survives every downstream finite/>0 check as a
        # perfectly valid price). Refuse like the level parsers do; NaN and
        # non-finite still refuse inside ``TradeSignal``. This runs BEFORE the
        # breaker gate so a malformed bar refuses the same way with and
        # without the rule: a latched breaker must not swallow it into a
        # silent "no order and no error".
        raw_close = row["close"]
        if is_bool_value(raw_close):
            raise ValueError(f"close must be a price, got boolean {raw_close!r}")
        entry_price = float(raw_close)
        if self._loss_breaker_refuses_entry(row):
            self._loss_breaker_refused_entries += 1
            logger.info(
                "Loss breaker refuses %s %s entry at %s (rules.loss_breaker)",
                self.symbol,
                direction,
                self._row_iso(row),
            )
            return
        order_type, pending_level, expires_index, expires_time = (
            self._entry_order_spec(row, i)
        )
        stop_loss, tp_levels = self._extract_levels(row)
        # A-M3: sizing-only protective levels (e.g. mean_reversion_rsi_bb
        # ``sizing_sl_price``) size the position but must NEVER become a live
        # intrabar stop — exit detection only honors real stop_loss/sl_price.
        sizing_only_stop: float | None = None
        for sizing_key in ("sizing_sl_price", "sizing_stop", "sizing_sl"):
            # A boolean is never a price (maintainer decision 2026-11-29):
            # refuse like a bool ``stop_loss`` does. Skipping to the next
            # alias would let a malformed first spelling silently size on a
            # lower-precedence one — the same rule ``_parse_present_level``
            # applies to SL/TP aliases. ``_entry_signal_price`` applies the
            # full discipline: absent/NaN cell -> try the next alias, any
            # other unusable spelling raises instead of degrading to "no
            # hint" and sizing on the fallback stop (#601).
            candidate = self._entry_signal_price(row, sizing_key)
            if candidate is None:
                continue
            sizing_only_stop = candidate
            break
        stop_distance_raw = self._entry_signal_raw(row, "stop_distance")
        # One parse yields both verdicts (``parse_optional_distance_absence``):
        # the ATR fallback arms only when the cell is truly absent —
        # missing, or a spelling that parses to NaN ("nan", Decimal("NaN")) —
        # exactly the set the pre-#601 ``stop_distance is None`` gate armed
        # on. A *present* ``<= 0`` distance is the documented "no distance"
        # idiom: it suppresses the fallback, never arms it — deriving
        # absence from the parsed value would conflate the two and re-arm
        # it (pre-mortem on #601, three times).
        stop_distance, stop_distance_cell_absent = parse_optional_distance_absence(
            stop_distance_raw, field="stop_distance"
        )
        take_profit = float(tp_levels[0]["price"]) if tp_levels else None
        # #525: a pending order's creation-time size is only an estimate —
        # the fill re-sizes from the actual fill price — but the estimate
        # must be computed against the level the order will most likely
        # fill at, not the signal close (which can sit on the wrong side of
        # the protective stop and produce a zero/negative risk distance).
        sizing_entry_price = (
            pending_level if pending_level is not None else entry_price
        )
        size_from_stop = stop_loss if stop_loss is not None else sizing_only_stop
        # vectorbt parity (#484 follow-up): with no finite stop level and no
        # explicit ``stop_distance`` on the bar, the first published ``atr*``
        # signal supplies the sizing distance verbatim (``stop_distance =
        # ATR``, multiplier 1.0). The distance is sizing-only — it never
        # becomes ``order.stop_loss``, so no protective stop is armed.
        atr_distance = None
        # Gate on the CELL-absence verdict, never on the parsed value:
        # ``stop_distance is None`` is also true for a present ``<= 0``
        # cell, which must suppress — not arm — the fallback (pre-mortem
        # on #601).
        if size_from_stop is None and stop_distance_cell_absent:
            atr_distance = self._atr_sizing_distance(row)
        sizing_stop_price = size_from_stop
        if sizing_stop_price is None and atr_distance is not None:
            sizing_stop_price = (
                sizing_entry_price - atr_distance
                if direction == "LONG"
                else sizing_entry_price + atr_distance
            )
        exposure_stop = size_from_stop
        if exposure_stop is None and self._risk_enabled and self.config.allow_fallback_stop:
            # One fallback-stop computation for the whole engine path (G03).
            exposure_stop = self._risk_engine.fallback_stop(
                action=direction,
                entry_price=sizing_entry_price,
                stop_distance=(
                    stop_distance if stop_distance is not None else atr_distance
                ),
            )
        qty = self._calculate_position_size(
            entry_price=sizing_entry_price,
            stop_loss_price=sizing_stop_price,
            direction=direction,
            take_profit_price=take_profit,
            stop_distance=stop_distance,
            # Every creation-time size is an estimate — MARKET and pending
            # orders are ALL re-sized at the fill price, where
            # ``rules.broker_volume`` binds (and counts refusals). The rule
            # must not bind or count on the estimate: a signal-close size
            # below the minimum can clear it at the fill price, and live
            # never sees the estimate at all.
            creation_estimate=True,
            refuse_equal_stop=True,
        )
        if (
            self._last_sizing_refusal_reason
            == contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY
        ):
            # #801: stop equals the sizing entry — refuse only this entry;
            # the run continues and the refusal is recorded on the result.
            self._record_rejected_signal(row["timestamp"])
            return
        if qty <= 0:
            # #347: a zero size is usually the free-margin leverage clamp
            # (no free margin remains); an engine rejection names its reason
            # (max_positions / max_total_exposure) — log the skip like the
            # fill-time skips instead of dropping the order silently.
            rejection = (
                self._last_sizing.decision.rejection_reason
                if self._last_sizing is not None
                and self._last_sizing.decision is not None
                else None
            )
            logger.warning(
                "Skipping %s %s order at %s: sized quantity %.6g <= 0%s",
                self.symbol,
                direction,
                self._row_iso(row),
                qty,
                f" ({rejection})" if rejection else "",
            )
            return

        created_time = self._row_iso(row)
        order = Order(
            symbol=self.symbol,
            direction=direction,
            order_type=order_type,
            created_index=i,
            created_time=created_time,
            quantity=qty,
            limit_price=(
                pending_level if order_type == OrderType.LIMIT else None
            ),
            stop_price=(
                pending_level if order_type == OrderType.STOP else None
            ),
            expires_index=expires_index,
            expires_time=expires_time,
            stop_loss=stop_loss,
            stop_distance=stop_distance,
            take_profit_levels=tp_levels,
        )
        order._sizing_stop_loss = exposure_stop
        order._sizing_only_stop = stop_loss is None and sizing_only_stop is not None
        order._atr_sizing_distance = atr_distance
        order.applied_volume_grid = self._last_volume_grid
        # A-M4 (D5): fixed-amount sizing is absolute-$ (not equity
        # proportional) only while the declared amount fits the exposure
        # budget unclamped — a clamp-bound quantity is a function of the
        # sizing equity, so the shared-equity replay must re-scale it. The
        # declared per-unit risk rides along for the aggregate-exposure sum.
        self._record_fixed_risk_sizing(
            order,
            entry_price=sizing_entry_price,
            stop_loss_price=sizing_stop_price,
            stop_distance=stop_distance,
        )
        # F21 (D2): the realized-cash basis this quantity was computed from. It
        # travels with the order because the quantity that survives to the fill
        # is recomputed there from the fill price — the fill re-size records
        # the basis it actually used, so this creation-time value is only the
        # estimate's provenance until then.
        order._sizing_equity = float(self._sizing_equity)
        # #525: an entry signal supersedes resting pendings only once the
        # new order is actually created — a signal that fails validation or
        # sizing must not silently cancel orders it never replaced.
        # Opposite-direction signals retire every pending entry; a new
        # pending order additionally replaces same-side ones, keeping at
        # most one pending entry per symbol and side. MARKET orders never
        # replace a same-side pending order — they are not pending-order
        # replacements.
        self._retire_superseded_pending_entries(
            direction, replace_same_side=order_type != OrderType.MARKET
        )
        self.pending_orders.append(order)

    @staticmethod
    def _entry_requested_price(order: Order) -> float | None:
        """The pending level an entry order asked for (#525), if any."""
        if order.order_type == OrderType.LIMIT:
            return order.limit_price
        if order.order_type in {OrderType.STOP, OrderType.STOP_LIMIT}:
            return order.stop_price
        return None

    def _open_position(self, order: Order, fill_price: float, fill_time: str, i: int) -> None:
        # A-M4 (D5): record the equity basis at fill time so the adapter-level
        # shared-equity replay can rescale multi-symbol trades onto one
        # running portfolio equity (position size is linear in equity, so the
        # per-unit coefficient quantity/equity_at_entry replays exactly).
        position_meta = dict(getattr(order, "meta", None) or {})
        # #525: report the requested level next to the fill so a gap-through
        # or better-than-level fill is auditable (requested vs filled).
        requested_price = self._entry_requested_price(order)
        if requested_price is not None:
            position_meta["entry_requested_price"] = float(requested_price)
        # The basis is the equity the order was SIZED from (realized cash,
        # F21/D2), not the mark-to-market reporting equity: the multi-symbol
        # replay recovers the per-unit coefficient quantity / equity_at_entry
        # from it, and ``replay_shared_equity`` accumulates realized PnL only.
        # It is the basis of the quantity that actually survived to this fill —
        # the fill-time ledger when the order was re-sized at fill, the
        # creation-time one when a fallback-sized MARKET order kept its
        # creation-time quantity (D4).
        position_meta["equity_at_entry"] = round(
            float(getattr(order, "_sizing_equity", self._sizing_equity)), 2
        )
        sizing_stop = getattr(order, "_sizing_stop_loss", None)
        if sizing_stop is not None:
            position_meta["sizing_stop_loss"] = float(sizing_stop)
        sizing_risk_per_unit = getattr(order, "_sizing_risk_per_unit", None)
        if sizing_risk_per_unit is not None:
            # The declared per-unit risk (account currency) the fixed-risk
            # protocol sized this position with; the aggregate-exposure sum
            # prefers it over re-measuring |entry - stop|.
            position_meta["sizing_risk_per_unit"] = float(sizing_risk_per_unit)
        # #431: stamp the broker-volume grid the surviving quantity was
        # sized against, in the quantity's own unit, so the multi-symbol
        # shared-equity replay can re-floor the re-scaled volume instead of
        # publishing an off-grid size. Recorded on the order at each
        # sizing call — the last one wins, matching the quantity that
        # actually reached the fill.
        applied_volume_grid = order.applied_volume_grid
        if self._broker_volume is not None and applied_volume_grid is None:
            # Every fill re-sizes through ``_calculate_position_size``,
            # which stamps the applied grid on the order — a ruled
            # position reaching here without one means a sizing/fill path
            # bypassed the stamp, and the shared-equity replay could not
            # re-floor its volume. Fail loudly instead.
            raise RuntimeError(
                f"{self.symbol}: ruled engine opened a position without "
                "an applied_volume_grid stamp — a sizing path bypassed "
                "the broker_volume grid recording"
            )
        if applied_volume_grid is not None:
            position_meta["broker_volume"] = {
                "mode": applied_volume_grid.mode,
                "min_volume": applied_volume_grid.min_volume,
                "volume_step": applied_volume_grid.volume_step,
            }
            # The replay refuses a grid without this size (#806).
            position_meta["unfloored_quantity"] = order.unfloored_quantity
        elif self._broker_volume is None:
            # #746: the same for the strategy's own ``lot_step`` grid.
            lot_step = _sizing_value(
                "lot_step", self.config.parameters.get("lot_step"), 0.0
            )
            if lot_step > 0:
                position_meta["lot_step"] = lot_step
                # The replay refuses a step without this size.
                position_meta["unfloored_quantity"] = order.unfloored_quantity
        # A-M4 (D5): transient proportionality flag from _create_order
        # (fixed-amount sizing must not be re-scaled by the shared replay).
        position_meta["equity_proportional_sizing"] = bool(
            getattr(order, "_equity_proportional", True)
        )
        self.positions.append(
            Position(
                symbol=order.symbol,
                direction=order.direction,
                entry_index=i,
                entry_time=fill_time,
                entry_price=float(fill_price),
                order_type=order.order_type.value,
                quantity=float(order.quantity),
                remaining_qty=float(order.quantity),
                stop_loss=order.stop_loss,
                take_profit_levels=[dict(level) for level in order.take_profit_levels],
                meta=position_meta,
                entry_trigger_time=order.entry_trigger_time,
                entry_price_side=order.entry_price_side,
            )
        )
        # F21 (D2): the position's entry leg is owed from this fill, so the
        # spendable cash drops now — a run with no exit yet must still hold it
        # back from the next entry.
        self._refresh_sizing_equity()

    def _slip(
        self,
        price: float,
        side: str,
        bar: pd.Series | None,
        *,
        fill_side: str | None = None,
    ) -> float:
        """Adverse slippage adjustment on one fill price (#130).

        ``bar`` is the bar the fill is priced on. It has no default: without
        it a spread model silently charges its fallback bps (#884).

        ``side`` is the trader's side of the fill: entries buy on LONG /
        sell on SHORT; exits are the mirror. Applied to every fill the
        engine produces — market, stop, take-profit and signal exits — so
        the recorded fill price, the PnL and the equity path all carry the
        same cost. Limit-price clamping is NOT modeled (a slipped limit
        buy could fill above its limit); the engine only submits market
        orders today, so no live path reaches it.

        #472: every BUY fill the engine produces is already ask-denominated
        (the ask open, the ask level, or the ask of a two-sided bar), so the
        bar-spread model must not charge the quoted spread a second time on
        it — ``fill_side="ask"`` says exactly that. Sells stay on the bid,
        where the bar-spread model has nothing to add either. The fixed-bps
        models still apply in full, which is the documented cost for frames
        that carry no spread information.
        """
        if fill_side is None and side == "buy":
            fill_side = "ask"
        return float(
            self.slippage_model.slip_price(
                float(price), side, bar, fill_side=fill_side
            )
        )

    @staticmethod
    def _pending_stop_fill_price(
        direction: str,
        stop_price: float,
        trigger_open: float,
    ) -> float:
        """Fill price for a pending stop-market order on one bar.

        Owner decision 2026-11-13 (gap -> open): a LONG buy-stop that gaps up
        fills at the open above the stop; a SHORT sell-stop that gaps down
        fills at the open below it. An intrabar touch keeps the stop price.

        #472: ``trigger_open`` is the open on the side the order trades on —
        the ASK open for a buy stop, the bid open for a sell stop — so a gap
        fill is the price actually available on that side, and the intrabar
        level fill is the level itself (ask-denominated for a buy), never the
        level plus the spread again. ``max``/``min`` are kept so a NaN open
        still propagates NaN into the fail-closed unpriced-fill check instead
        of filling at the stop.
        """
        if direction == "LONG":
            return max(float(trigger_open), float(stop_price))
        return min(float(trigger_open), float(stop_price))

    @staticmethod
    def _pending_stop_limit_fill_price(
        direction: str,
        stop_price: float,
        limit_price: float,
        trigger_open: float,
    ) -> float:
        """Fill price for a pending stop-limit order on one bar.

        When the bar opens through the stop, the stop leg fires at the open;
        if that makes the limit marketable at the open, the fill is the open.
        Otherwise the resting limit keeps its limit price.

        #472: ``trigger_open`` is the open on the order's own side (ask for a
        buy, bid for a sell), so the open fill is the price that side actually
        traded at — no extra spread on top. LONG marketability is judged on
        that ask: a buy limit must never fill above its limit, so when the ask
        open exceeds the limit the order rests at the limit price instead of
        filling through it. SHORT is symmetric on the bid.
        """
        if direction == "LONG":
            gapped_through_stop = trigger_open >= stop_price
            limit_marketable_at_open = trigger_open <= limit_price
        else:
            gapped_through_stop = trigger_open <= stop_price
            limit_marketable_at_open = trigger_open >= limit_price
        if gapped_through_stop and limit_marketable_at_open:
            return float(trigger_open)
        return float(limit_price)

    @staticmethod
    def _pending_entry_fills_at_open(order: Order, trigger_open: float) -> bool:
        """Whether a pending entry fills at ``trigger_open`` rather than a level (#533).

        ``trigger_open`` is the open on the order's own side (bar or sub-bar).
        The same open-vs-level decision ``_pending_stop_fill_price``,
        ``_pending_stop_limit_fill_price`` and the LIMIT branch make when they
        price the fill: a stop gapped through (``>=`` / ``<=`` the level), a
        limit opened at or better than its level, a stop-limit gapped through
        its stop while the limit is marketable there. A comparison against a
        NaN open is False, so an unpriced open reads as a level fill. That is
        also what happens to the price: STOP and LIMIT propagate the NaN into
        the fail-closed unpriced-fill check, which refuses the fill, and a
        STOP_LIMIT prices it at its limit, which the ``"limit"`` label then
        describes correctly. This is the only open-vs-level rule;
        ``_fill_pending_orders`` calls it for every pending fill path.
        """
        long_ = order.direction == "LONG"
        if order.order_type == OrderType.LIMIT and order.limit_price is not None:
            return (
                trigger_open <= order.limit_price
                if long_
                else trigger_open >= order.limit_price
            )
        if order.order_type == OrderType.STOP and order.stop_price is not None:
            return (
                trigger_open >= order.stop_price
                if long_
                else trigger_open <= order.stop_price
            )
        if (
            order.order_type == OrderType.STOP_LIMIT
            and order.stop_price is not None
            and order.limit_price is not None
        ):
            if long_:
                return order.stop_price <= trigger_open <= order.limit_price
            return order.limit_price <= trigger_open <= order.stop_price
        return False

    @staticmethod
    def _pending_entry_level_side(order: Order) -> str:
        """``entry_fill.price_side`` of a pending entry filled at its level (#533).

        A STOP fills at its stop price; a LIMIT and a STOP_LIMIT (which rests
        at its limit once the stop leg has fired) fill at their limit price.
        """
        return "stop" if order.order_type == OrderType.STOP else "limit"

    def _pending_order_triggered(self, order: Order, sub_row: pd.Series) -> bool:
        """Whether one intrabar row triggers ``order`` (#528).

        Mirrors the side logic of ``_fill_pending_orders`` exactly: buys
        trigger on the ask side (``_ask_bar`` high/low), sells on the bid.
        Used for the mid-bar ``entry_expiry_time`` clip and the fill-bar
        trigger-time resolution.
        """
        sub_high = intrabar_price(sub_row, "high")
        sub_low = intrabar_price(sub_row, "low")
        ask_high, ask_low = self._ask_bar(sub_row)
        buy_high = ask_high if ask_high is not None else sub_high
        buy_low = ask_low if ask_low is not None else sub_low
        # LONG entries trade the ask book; SHORT entries the canonical bid
        # series. ``up``/``down`` are the sides each order type watches.
        if order.direction == "LONG":
            up, down = buy_high, buy_low
        else:
            up, down = sub_high, sub_low
        # An unpriced side degrades to NaN — its comparisons stay False,
        # exactly like the earlier float(nan) read — while the side the
        # order type actually watches still decides the trigger.
        up = math.nan if up is None else up
        down = math.nan if down is None else down
        if order.order_type == OrderType.LIMIT:
            if order.limit_price is None:
                return False
            if order.direction == "LONG":
                return down <= order.limit_price
            return up >= order.limit_price
        if order.order_type == OrderType.STOP:
            if order.stop_price is None:
                return False
            if order.direction == "LONG":
                return up >= order.stop_price
            return down <= order.stop_price
        if order.order_type == OrderType.STOP_LIMIT:
            if order.stop_price is None or order.limit_price is None:
                return False
            if order.direction == "LONG":
                return up >= order.stop_price and down <= order.limit_price
            return down <= order.stop_price and up >= order.limit_price
        return False

    def _pending_entry_trigger_time(
        self,
        order: Order,
        *,
        bar_time: pd.Timestamp,
        next_time: pd.Timestamp | None,
        filled_at_open: bool,
    ) -> pd.Timestamp | None:
        """Intrabar timestamp of the sub-bar that triggered a pending fill.

        Returns ``bar_time`` for a gap-through / better-than-level open fill
        (the position exists from the open — no intrabar needed to place
        it), the first triggering sub-bar's timestamp for an intrabar fill,
        and ``None`` when no intrabar window or no triggering sub-bar can
        place the entry — the fill-bar SL/TP re-check then uses the
        documented pessimistic whole-bar fallback.

        ``filled_at_open`` is computed by the caller from the order's
        levels and the side open — never inferred from ``fill_price``
        equality, which a level fill coincidentally equal to the open
        would fool.
        """
        if filled_at_open:
            return bar_time
        window = self._intrabar_window(bar_time, next_time)
        if window is None or window.empty:
            return None
        for _, sub_row in window.iterrows():
            if self._pending_order_triggered(order, sub_row):
                return pd.Timestamp(sub_row["timestamp"])
        return None

    @staticmethod
    def _expiry_inside_bar(
        order: Order, bar_time: pd.Timestamp, next_time: pd.Timestamp | None
    ) -> bool:
        """True when ``expires_time`` falls inside this bar's span.

        #528: the order dies AT ``expires_time``, so the bar containing it
        # may only fill on its pre-expiry part. ``next_time`` is the next
        bar's open — the engine's bar boundary everywhere else.
        """
        if order.expires_time is None or next_time is None:
            return False
        return bool(bar_time <= order.expires_time < next_time)

    def _expiry_trigger_row(
        self,
        order: Order,
        bar_time: pd.Timestamp,
        next_time: pd.Timestamp | None,
    ) -> pd.Series | None:
        """First intrabar row before ``expires_time`` that triggers ``order``.

        Returns ``None`` when there is no intrabar window or no pre-expiry
        trigger — the caller then expires the order without a fill.
        """
        window = self._intrabar_window(bar_time, next_time)
        if window is None or window.empty or order.expires_time is None:
            return None
        eligible = window[window["timestamp"] < order.expires_time]
        if eligible.empty:
            return None
        for _, sub_row in eligible.iterrows():
            if self._pending_order_triggered(order, sub_row):
                return sub_row
        return None

    def _fill_pending_orders(
        self,
        row: pd.Series,
        i: int,
        next_time: pd.Timestamp | None = None,
    ) -> None:
        if not self.pending_orders:
            return

        remaining: list[Order] = []
        bar_open = bar_price(row, "open")
        bar_high = bar_price(row, "high")
        bar_low = bar_price(row, "low")
        # #472: the side each order trades on. A buy trades on the ask book,
        # a sell on the bid book; on a one-sided frame both are the canonical
        # series (ask == bid), so the values are identical there.
        ask_high, ask_low = self._ask_bar(row)
        buy_high = ask_high if ask_high is not None else bar_high
        buy_low = ask_low if ask_low is not None else bar_low
        buy_open = self._buy_open(row)
        fill_time = self._row_iso(row)
        bar_time = pd.Timestamp(row["timestamp"])
        if bar_time.tzinfo is None:
            bar_time = bar_time.tz_localize("UTC")
        else:
            bar_time = bar_time.tz_convert("UTC")

        for order in self.pending_orders:
            # #525: an expired pending entry is dropped before its fill is
            # even evaluated — expiry is a property of the bar, not of the
            # order's level.
            if self._pending_entry_expired(order, bar_time, i):
                self._pending_entry_stats["expired"] += 1
                continue
            filled = False
            fill_price = bar_open
            fill_at_open = False
            expiry_row: pd.Series | None = None

            if (
                i > order.created_index
                and order.order_type != OrderType.MARKET
                and self._expiry_inside_bar(order, bar_time, next_time)
            ):
                # #528: ``expires_time`` falls inside this bar, so only the
                # pre-expiry part may fill. With intrabar data the first
                # pre-expiry triggering sub-bar fills under the same
                # open/level rules evaluated at sub-bar granularity; without
                # it the bar is excluded entirely — the pre-expiry part of
                # the bar cannot be isolated — and the order expires.
                expiry_row = self._expiry_trigger_row(order, bar_time, next_time)
                if expiry_row is None:
                    self._pending_entry_stats["expired"] += 1
                    continue
                filled = True
                sub_open = (
                    self._buy_open(expiry_row)
                    if order.direction == "LONG"
                    else bar_price(expiry_row, "open")
                )
                # ``_pending_order_triggered`` only fires when the levels the
                # order type needs are present.
                if order.order_type == OrderType.LIMIT:
                    assert order.limit_price is not None
                    fill_price = (
                        min(sub_open, order.limit_price)
                        if order.direction == "LONG"
                        else max(sub_open, order.limit_price)
                    )
                elif order.order_type == OrderType.STOP:
                    assert order.stop_price is not None
                    fill_price = self._pending_stop_fill_price(
                        order.direction, order.stop_price, sub_open
                    )
                elif order.order_type == OrderType.STOP_LIMIT:
                    assert order.stop_price is not None
                    assert order.limit_price is not None
                    fill_price = self._pending_stop_limit_fill_price(
                        order.direction,
                        order.stop_price,
                        order.limit_price,
                        sub_open,
                    )
            elif order.order_type == OrderType.MARKET:
                filled = i > order.created_index
                # Spread-aware market fill: LONGs lift the ask, SHORTs hit the
                # bid. On a two-sided frame the fill is the bar's own ask open
                # (#472); on a one-sided frame the ask is the bid open plus the
                # configured spread_price_col (or the bid open itself).
                if order.direction == "LONG":
                    fill_price = buy_open
                else:
                    fill_price = bar_open
            elif order.order_type == OrderType.LIMIT:
                # #288: like MARKET, a pending order may never fill on its
                # creation bar — the signal is computed from that bar's
                # close, so spending its range would be lookahead.
                # #525: a limit fills at its level, or at the bar's open on
                # the order's side when the open is BETTER than the level
                # (a buy limit marketable below its price, a sell limit
                # above) — the same gap-through-open rule stops already use.
                # ``min``/``max`` keep a NaN open propagating into the
                # fail-closed unpriced-fill check.
                if order.direction == "LONG" and order.limit_price is not None:
                    filled = i > order.created_index and buy_low <= order.limit_price
                    if filled:
                        fill_price = min(buy_open, order.limit_price)
                elif order.direction == "SHORT" and order.limit_price is not None:
                    filled = i > order.created_index and bar_high >= order.limit_price
                    if filled:
                        fill_price = max(bar_open, order.limit_price)
            elif order.order_type == OrderType.STOP:
                if order.direction == "LONG" and order.stop_price is not None:
                    filled = i > order.created_index and buy_high >= order.stop_price
                    if filled:
                        fill_price = self._pending_stop_fill_price(
                            order.direction,
                            order.stop_price,
                            buy_open,
                        )
                elif order.direction == "SHORT" and order.stop_price is not None:
                    filled = i > order.created_index and bar_low <= order.stop_price
                    if filled:
                        fill_price = self._pending_stop_fill_price(
                            order.direction,
                            order.stop_price,
                            bar_open,
                        )
            elif order.order_type == OrderType.STOP_LIMIT:
                # The trigger is evaluated per bar, not latched: trigger and
                # limit must both be reached on the same bar. Whether #339
                # needs a latched trigger is #339's contract decision.
                trigger = i > order.created_index
                if order.direction == "LONG" and order.stop_price is not None:
                    trigger = trigger and buy_high >= order.stop_price
                    filled = (
                        trigger
                        and order.limit_price is not None
                        and buy_low <= order.limit_price
                    )
                    if filled and order.limit_price is not None:
                        fill_price = self._pending_stop_limit_fill_price(
                            order.direction,
                            order.stop_price,
                            order.limit_price,
                            buy_open,
                        )
                elif order.direction == "SHORT" and order.stop_price is not None:
                    trigger = trigger and bar_low <= order.stop_price
                    filled = (
                        trigger
                        and order.limit_price is not None
                        and bar_high >= order.limit_price
                    )
                    if filled and order.limit_price is not None:
                        fill_price = self._pending_stop_limit_fill_price(
                            order.direction,
                            order.stop_price,
                            order.limit_price,
                            bar_open,
                        )

            if filled and order.order_type != OrderType.MARKET:
                # #533: one open-vs-level rule for every pending fill path,
                # evaluated on the open the fill price above was formed from
                # (the triggering sub-bar's for an expiry-clipped fill).
                if expiry_row is not None:
                    side_open = sub_open
                else:
                    side_open = buy_open if order.direction == "LONG" else bar_open
                fill_at_open = self._pending_entry_fills_at_open(order, side_open)

            if filled:
                # Fail closed on an unpriced fill bar (e.g. an all-NaN OHLC
                # row): a non-finite fill would open a position at
                # entry_price=NaN and poison every later pnl/equity value
                # (or, with an explicit stop, crash deep in the risk engine).
                # The contract does not define a fill on unusable data, so
                # refuse it loudly.
                if not math.isfinite(float(fill_price)) or float(fill_price) <= 0:
                    raise ValueError(
                        f"Cannot fill {order.symbol} {order.direction} "
                        f"{order.order_type.value} order created at "
                        f"{order.created_time} on bar {fill_time}: fill price "
                        f"{fill_price!r} is not finite and > 0 (unpriced bar)."
                    )
                if order.order_type != OrderType.MARKET:
                    # #533: label the price the fill was formed from. Pure
                    # metadata — the fill price above is already final.
                    order.entry_price_side = (
                        self._execution_model.entry_price_side
                        if fill_at_open
                        else self._pending_entry_level_side(order)
                    )
                    # #528: record WHERE in the fill bar the entry triggered
                    # so the scoped SL/TP re-check only sees post-entry
                    # prices. An expiry-clipped fill triggers on its
                    # sub-bar; a normal fill resolves through the same
                    # intrabar scan (bar_time for gap/better-than-level
                    # open fills, first triggering sub-bar otherwise, None
                    # when unresolvable -> pessimistic fallback).
                    if expiry_row is not None:
                        order.entry_trigger_time = pd.Timestamp(
                            expiry_row["timestamp"]
                        )
                    else:
                        order.entry_trigger_time = (
                            self._pending_entry_trigger_time(
                                order,
                                bar_time=bar_time,
                                next_time=next_time,
                                filled_at_open=fill_at_open,
                            )
                        )
                # #130: slippage shifts the fill price adversely BEFORE any
                # re-sizing, stop-side checks or position accounting, so the
                # slipped price is the single price every consumer sees.
                fill_price = self._slip(
                    fill_price,
                    "buy" if order.direction == "LONG" else "sell",
                    row,
                )
                # A fallback sizing stop (no explicit stop, no sizing-only
                # stop) is a distance from the ENTRY, i.e. the fill. The
                # value stored at order creation was derived from the signal
                # bar's close, so re-derive it here from the actual fill
                # (contract §4: "2% of entry").
                if order.stop_loss is None and not getattr(order, "_sizing_only_stop", False):
                    # Same fallback arithmetic as the creation-time estimate
                    # and the sizing engine (G03), re-derived from the fill.
                    order._sizing_stop_loss = self._risk_engine.fallback_stop(
                        action=order.direction,
                        entry_price=float(fill_price),
                        stop_distance=(
                            order.stop_distance
                            if order.stop_distance is not None
                            else getattr(order, "_atr_sizing_distance", None)
                        ),
                    )
                if (
                    order.stop_distance is not None
                    and order.stop_distance > 0
                    and not getattr(order, "_sizing_only_stop", False)
                ):
                    distance = float(order.stop_distance)
                    order.stop_loss = (
                        float(fill_price) - distance
                        if order.direction == "LONG"
                        else float(fill_price) + distance
                    )
                if (
                    order.order_type in {OrderType.LIMIT, OrderType.STOP, OrderType.STOP_LIMIT}
                ):
                    # LIMIT/STOP/STOP_LIMIT orders fill at their level (or at
                    # the bar open when a stop gaps through), so they are
                    # re-sized from that fill price instead of keeping the
                    # creation-price estimate (the creation-price
                    # sizing on the signal bar is only the pending-order
                    # estimate; market orders fill at the next bar's open and
                    # are re-sized there).
                    # A-H5 parity: forward the strategy's explicit stop_distance
                    # (e.g. ATR-based) so trigger fills size from the same
                    # distance as MARKET fills instead of |fill - stop|.
                    if order.stop_loss is not None:
                        sizing_stop_price = order.stop_loss
                    elif getattr(order, "_sizing_only_stop", False):
                        sizing_stop_price = getattr(order, "_sizing_stop_loss", None)
                    else:
                        sizing_stop_price = self._order_atr_sizing_stop(
                            order, float(fill_price)
                        )
                    # #525: a better-than-level or gap-through fill can land
                    # on — or beyond — the protective stop, leaving a zero or
                    # inverted risk distance the sizing engine would refuse
                    # with an exception. Same guard as the MARKET fill path:
                    # skip the fill loudly instead of opening an unsizeable
                    # position.
                    if sizing_stop_price is not None:
                        try:
                            stop_value = float(sizing_stop_price)
                        except (TypeError, ValueError):
                            stop_value = math.nan
                        wrong_side = (
                            order.direction == "LONG"
                            and stop_value >= float(fill_price)
                        ) or (
                            order.direction != "LONG"
                            and stop_value <= float(fill_price)
                        )
                        stop_equals_entry = (
                            math.isfinite(stop_value)
                            and math.isclose(
                                stop_value, float(fill_price), abs_tol=1e-12
                            )
                        )
                        if (
                            not math.isfinite(stop_value)
                            or stop_equals_entry
                            or wrong_side
                        ):
                            if stop_equals_entry:
                                self._record_rejected_signal(fill_time)
                            else:
                                logger.warning(
                                    "Skipping %s %s %s fill at %s on %s: sizing "
                                    "stop %r is not on the protective side of "
                                    "the fill price",
                                    order.symbol,
                                    order.direction,
                                    order.order_type.value,
                                    fill_price,
                                    fill_time,
                                    sizing_stop_price,
                                )
                            self._pending_entry_stats["skipped"] += 1
                            continue
                    order.quantity = self._calculate_position_size(
                        entry_price=float(fill_price),
                        stop_loss_price=sizing_stop_price,
                        direction=order.direction,
                        take_profit_price=(
                            float(order.take_profit_levels[0]["price"])
                            if order.take_profit_levels
                            else None
                        ),
                        stop_distance=order.stop_distance,
                        exclude_order=order,
                        refuse_equal_stop=True,
                    )
                    order.applied_volume_grid = self._last_volume_grid
                    order.unfloored_quantity = self._last_unfloored_size
                    # F21 (D2): the quantity was just recomputed from the
                    # fill-time ledger, so that is now the basis to record.
                    order._sizing_equity = float(self._sizing_equity)
                    if (
                        self._last_sizing_refusal_reason
                        == contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY
                    ):
                        self._record_rejected_signal(fill_time)
                        self._pending_entry_stats["skipped"] += 1
                        continue
                    if order.quantity <= 0:
                        # Usually the free-margin leverage clamp (no free
                        # margin remains) — log like the creation skip
                        # instead of dropping the fill silently.
                        rejection = (
                            self._last_sizing.decision.rejection_reason
                            if self._last_sizing is not None
                            and self._last_sizing.decision is not None
                            else None
                        )
                        logger.warning(
                            "Skipping %s %s order at %s: fill-time sized "
                            "quantity %.6g <= 0%s",
                            order.symbol,
                            order.direction,
                            fill_time,
                            order.quantity,
                            f" ({rejection})" if rejection else "",
                        )
                        self._pending_entry_stats["skipped"] += 1
                        continue
                    self._record_fixed_risk_sizing(
                        order,
                        entry_price=float(fill_price),
                        stop_loss_price=order.stop_loss,
                        stop_distance=order.stop_distance,
                    )
                if order.order_type == OrderType.MARKET:
                    sizing_stop = order.stop_loss
                    if sizing_stop is None and getattr(order, "_sizing_only_stop", False):
                        sizing_stop = getattr(order, "_sizing_stop_loss", None)
                    if sizing_stop is not None:
                        try:
                            sizing_stop_value = float(sizing_stop)
                        except (TypeError, ValueError) as exc:
                            logger.warning(
                                "Skipping market order with invalid sizing stop at fill: %s",
                                exc,
                            )
                            continue
                        wrong_side = (
                            order.direction == "LONG"
                            and sizing_stop_value >= float(fill_price)
                        ) or (
                            order.direction != "LONG"
                            and sizing_stop_value <= float(fill_price)
                        )
                        stop_equals_entry = (
                            math.isfinite(sizing_stop_value)
                            and math.isclose(
                                sizing_stop_value,
                                float(fill_price),
                                abs_tol=1e-12,
                            )
                        )
                        if (
                            not math.isfinite(sizing_stop_value)
                            or stop_equals_entry
                            or wrong_side
                        ):
                            if stop_equals_entry:
                                self._record_rejected_signal(fill_time)
                            else:
                                logger.warning(
                                    "Skipping market order with invalid sizing stop at fill"
                                )
                            continue
                        take_profit = (
                            float(order.take_profit_levels[0]["price"])
                            if order.take_profit_levels
                            else None
                        )
                        order.quantity = self._calculate_position_size(
                            entry_price=float(fill_price),
                            stop_loss_price=sizing_stop_value,
                            direction=order.direction,
                            take_profit_price=take_profit,
                            stop_distance=order.stop_distance,
                            exclude_order=order,
                            refuse_equal_stop=True,
                        )
                        order.applied_volume_grid = self._last_volume_grid
                        order.unfloored_quantity = self._last_unfloored_size
                        # F21 (D2): same as the LIMIT/STOP re-size above — the
                        # surviving quantity is the fill-time one, so the
                        # fill-time basis is the one to record.
                        order._sizing_equity = float(self._sizing_equity)
                        if (
                            self._last_sizing_refusal_reason
                            == contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY
                        ):
                            self._record_rejected_signal(fill_time)
                            continue
                        if order.quantity <= 0:
                            # Usually the free-margin leverage clamp (no free
                            # margin remains) — log like the creation skip
                            # instead of dropping the fill silently.
                            rejection = (
                                self._last_sizing.decision.rejection_reason
                                if self._last_sizing is not None
                                and self._last_sizing.decision is not None
                                else None
                            )
                            logger.warning(
                                "Skipping %s %s order at %s: fill-time sized "
                                "quantity %.6g <= 0%s",
                                order.symbol,
                                order.direction,
                                fill_time,
                                order.quantity,
                                f" ({rejection})" if rejection else "",
                            )
                            continue
                        self._record_fixed_risk_sizing(
                            order,
                            entry_price=float(fill_price),
                            stop_loss_price=sizing_stop_value,
                            stop_distance=order.stop_distance,
                        )
                    else:
                        # No explicit and no sizing-only stop: the order was
                        # sized at creation from the SIGNAL bar's close with
                        # the fallback stop. Re-size on the fill price, like
                        # every other sizing path here (contract §4 sizes from
                        # the entry). Without this, a gap between signal close
                        # and next open mis-sizes the risk and can breach the
                        # max_leverage / position notional cap (the cap is
                        # applied as equity * limit / entry_price).
                        order.quantity = self._calculate_position_size(
                            entry_price=float(fill_price),
                            stop_loss_price=self._order_atr_sizing_stop(
                                order, float(fill_price)
                            ),
                            direction=order.direction,
                            take_profit_price=(
                                float(order.take_profit_levels[0]["price"])
                                if order.take_profit_levels
                                else None
                            ),
                            stop_distance=order.stop_distance,
                            exclude_order=order,
                            refuse_equal_stop=True,
                        )
                        order.applied_volume_grid = self._last_volume_grid
                        order.unfloored_quantity = self._last_unfloored_size
                        # F21 (D2): same as the re-size paths above — the
                        # surviving quantity is the fill-time one, so the
                        # fill-time basis is the one to record.
                        order._sizing_equity = float(self._sizing_equity)
                        if (
                            self._last_sizing_refusal_reason
                            == contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY
                        ):
                            self._record_rejected_signal(fill_time)
                            continue
                        if order.quantity <= 0:
                            # Usually the free-margin leverage clamp (no free
                            # margin remains) — log like the creation skip
                            # instead of dropping the fill silently. MARKET
                            # orders are not pending entries, so this drop is
                            # logged but NOT counted in
                            # pending_entry_orders stats (every non-MARKET
                            # fill-time drop is counted at its own guard).
                            logger.warning(
                                "Skipping %s %s order at %s: fill-time sized "
                                "quantity %.6g <= 0",
                                order.symbol,
                                order.direction,
                                fill_time,
                                order.quantity,
                            )
                            continue
                        order._equity_proportional = self._equity_proportional_for_stop(None)
                # A-C2 inverted-stop guard: a stop
                # on the wrong side of the entry (LONG stop >= entry, SHORT
                # stop <= entry) would produce an instantly-triggered,
                # sign-flipped fantasy exit. Skip the trade loudly instead of
                # compounding garbage into equity. Checked against the final
                # fill price.
                if order.stop_loss is not None:
                    inverted = (
                        order.direction == "LONG"
                        and float(order.stop_loss) >= float(fill_price)
                    ) or (
                        order.direction != "LONG"
                        and float(order.stop_loss) <= float(fill_price)
                    )
                    if inverted:
                        logger.warning(
                            "Skipping %s %s order created at %s: %s stop %.6f is on "
                            "the wrong side of fill %.6f",
                            order.symbol,
                            order.order_type.value,
                            order.created_time,
                            order.direction,
                            float(order.stop_loss),
                            float(fill_price),
                        )
                        if is_pending_entry(order):
                            self._pending_entry_stats["skipped"] += 1
                        continue
                self._open_position(order, float(fill_price), fill_time, i)
                if is_pending_entry(order):
                    self._pending_entry_stats["filled"] += 1
            else:
                remaining.append(order)

        self.pending_orders[:] = remaining

    def _close_partial(
        self,
        position: Position,
        price: float,
        qty: float,
        time_iso: str,
        reason: str,
        bar: pd.Series | None,
        *,
        fill_side: str | None = None,
    ) -> None:
        qty = max(0.0, min(qty, position.remaining_qty))
        if qty <= 0:
            return

        # #647: every exit leg passes here, so this is where an unpriced exit
        # bar (e.g. a parked signal exit landing on an all-NaN OHLC row) is
        # refused. A NaN fill would book pnl=NaN and poison realized P&L and
        # every later equity point. Mirrors the entry fill's fail-closed check.
        if not math.isfinite(float(price)) or float(price) <= 0:
            raise ValueError(
                f"Cannot exit {position.symbol} {position.direction} "
                f"({reason}) at {time_iso}: fill price {price!r} is not "
                "finite and > 0 (unpriced bar)."
            )

        # #130: exit fills slip adversely (a LONG exit sells, a SHORT exit
        # buys) at the single choke point every exit leg passes through.
        price = self._slip(
            price,
            "sell" if position.direction == "LONG" else "buy",
            bar,
            fill_side=fill_side,
        )
        if position.direction == "LONG":
            pnl = (price - position.entry_price) * qty
        else:
            pnl = (position.entry_price - price) * qty

        position.exits.append(
            TradeExit(
                time=time_iso,
                price=float(price),
                quantity=float(qty),
                pnl=float(pnl),
                reason=reason,
            )
        )
        position.remaining_qty -= qty
        # #84: exit legs accumulate gross; ``_finalize_position`` backs the
        # fees out, so this running realized figure is net (F21/D2).
        self._realized_pnl += pnl
        # F21 (D2): cash becomes spendable the moment it is realized, net of
        # the round-trip fees the still-open position will owe.
        self._refresh_sizing_equity()

    def _finalize_position(self, position: Position, exit_index: int) -> None:
        if position.remaining_qty > 1e-9:
            return
        if not position.exits:
            return
        if position.finalized:
            return
        position.finalized = True

        self._trade_counter += 1
        pnl = sum(float(item.pnl or 0.0) for item in position.exits)
        # #84: explicit pluggable fee model — missing fee/slippage config is
        # a hard error, never silent gross. Partial exits are priced at the
        # quantity-weighted average exit price (exact for the notional
        # model, one call for any model).
        fee_model = resolve_fee_model(self.config.parameters)
        total_exit_qty = sum(float(item.quantity or 0.0) for item in position.exits)
        exit_notional = sum(
            float(item.price or 0.0) * float(item.quantity or 0.0)
            for item in position.exits
        )
        avg_exit_price = exit_notional / total_exit_qty if total_exit_qty > 0 else 0.0
        fees = fee_model.fee_for_trade(
            float(position.entry_price), avg_exit_price, float(position.quantity)
        )
        net_pnl = pnl - fees
        # #84: exit legs accumulated gross into _realized_pnl — back the
        # costs out here so the equity path is net.
        self._realized_pnl -= fees
        # F21 (D2): the spendable sizing cash follows the NET realized figure
        # (the fee model is part of the realized path), so it is refreshed
        # here as well as at every partial close.
        self._refresh_sizing_equity()
        take_profit = None
        if position.take_profit_levels:
            first_level = position.take_profit_levels[0]
            if first_level.get("price") is not None:
                take_profit = float(first_level["price"])

        sizing_stop = position.meta.get("sizing_stop_loss")
        risk_reference = position.stop_loss or sizing_stop or position.entry_price * 0.98
        risk_per_share = abs(position.entry_price - float(risk_reference))
        risk_amount = risk_per_share * position.quantity
        r_multiple = (net_pnl / risk_amount) if risk_amount > 0 else None

        last_exit = position.exits[-1]
        pnl_pct = (
            (net_pnl / (position.entry_price * position.quantity)) * 100
            if position.quantity > 0
            else 0.0
        )

        # #525: the requested pending level rides into entry_fill next to the
        # actual fill so gap-through / better-than-level fills stay auditable.
        position_meta = dict(getattr(position, "meta", {}) or {})
        requested_price = position_meta.pop("entry_requested_price", None)
        entry_fill: dict[str, Any] = {
            "order_type": position.order_type,
            # #533: a pending fill at its stop/limit level says so; MARKET
            # and open fills keep the execution model's entry price side.
            "price_side": position.entry_price_side
            or self._execution_model.entry_price_side,
            "timestamp": position.entry_time,
            "price": position.entry_price,
        }
        if requested_price is not None:
            entry_fill["requested_price"] = float(requested_price)
        if position.entry_trigger_time is not None:
            # #528: where inside the fill bar a pending entry triggered —
            # the fill-bar SL/TP re-check only saw prices at/after it.
            entry_fill["trigger_time"] = self._to_iso(position.entry_trigger_time)

        trade = Trade(
            id=self._trade_counter,
            symbol=position.symbol,
            direction=position.direction,
            entry_time=position.entry_time,
            entry_price=position.entry_price,
            quantity=position.quantity,
            exits=position.exits,
            pnl=float(pnl),
            pnl_pct=float(pnl_pct),
            fees=fees,
            net_pnl=float(net_pnl),
            stop_loss=position.stop_loss,
            take_profit=take_profit,
            r_multiple=float(r_multiple) if r_multiple is not None else None,
            mae=float(position.mae),
            mfe=float(position.mfe),
            holding_bars=max(0, int(exit_index - position.entry_index)),
            meta={
                "exit_reason": last_exit.reason or "signal",
                "execution_model": self._execution_model.to_dict(),
                "entry_fill": entry_fill,
                **position_meta,
            },
            tags=["native"],
        )
        self.closed_trades.append(trade)

    def _warn_exit_order_once(self, key: str, message: str, *args: Any) -> None:
        if key in self._warned_exit_order_keys:
            return
        self._warned_exit_order_keys.add(key)
        logger.warning(message, *args)

    def _close_position(
        self,
        row: pd.Series,
        i: int,
        reason: str,
        *,
        exit_order_type: Any = None,
        exit_price: Any = None,
    ) -> None:
        if not self.positions:
            return

        # Explicit exit order type (#243): "level" fills the signal exit at the
        # strategy's exit_price instead of the convention price; "market" and
        # an unspecified value keep the legacy market fill (native never read
        # exit_price before this contract existed).
        order_type = normalize_exit_order_type(exit_order_type)
        if order_type is None and exit_order_type_is_present(exit_order_type):
            self._warn_exit_order_once(
                "exit_order_type_invalid",
                "%s: unrecognized exit_order_type value %r; expected 'market' "
                "or 'level'. Falling back to the market fill.",
                self.symbol,
                exit_order_type,
            )
        level_exit_price: float | None = None
        level_missing_price = False
        if order_type == EXIT_ORDER_TYPE_LEVEL:
            level_exit_price = usable_exit_price(exit_price)
            if level_exit_price is None:
                level_missing_price = True
                self._warn_exit_order_once(
                    "exit_level_missing_price",
                    "%s: exit_order_type='level' but no usable exit_price on "
                    "the exit bar; falling back to the market fill.",
                    self.symbol,
                )

        # Under the default ``signal_exit_fill="next_open"`` market signal
        # exits are parked in ``_pending_signal_exit`` and filled at the next
        # bar's open by ``_check_stops``; this method serves the forced
        # ``end_of_data`` close and the explicit legacy ``"close"`` opt-in —
        # both fill at the bar's close. The former ``"open"`` mode (the
        # signal bar's own open) was removed (issue #153):
        # ``contract.normalize_signal_exit_fill`` rejects it, and MT5 clock
        # exits are served by raising the signal one bar early instead.
        # #472: a market BUY fills at the ask, a market SELL at the bid — so a
        # SHORT's close exit is the ask close on a two-sided frame, a LONG's is
        # the bid close (unchanged).
        base_exit = bar_price(row, "close")
        base_exit_short = self._buy_close(row)
        time_iso = self._row_iso(row)
        next_positions: list[Position] = []
        ask_high, ask_low = self._ask_bar(row)

        for position in self.positions:
            position_level = level_exit_price
            level_unreachable = False
            level_gapped = False
            if position_level is not None:
                # A-H4/A-L5: a SHORT exit buys the ask, so reachability is
                # judged on the ask range when ask-side data is enabled —
                # the same side _check_stops and _update_equity use.
                # The bid cells go through ``bar_price`` like every other
                # high/low read of the bar (#682): a boolean/inf/unparseable
                # cell refuses instead of classifying the level against a
                # fabricated range, NaN stays "unpriced" and fails closed to
                # ``unreachable`` in ``exit_level_disposition``. Read only the
                # side the exit trades on, so a SHORT whose ask range is
                # stated never touches the bid cell.
                short_side = position.direction != "LONG"
                bar_high = (
                    ask_high
                    if short_side and ask_high is not None
                    else bar_price(row, "high")
                )
                bar_low = (
                    ask_low
                    if short_side and ask_low is not None
                    else bar_price(row, "low")
                )
                disposition = exit_level_disposition(
                    direction=position.direction,
                    level=position_level,
                    high=bar_high,
                    low=bar_low,
                )
                if disposition == EXIT_LEVEL_UNREACHABLE:
                    # A level the exit bar never traded through could not
                    # have filled — fall back to the market fill rather
                    # than book a fantasy price.
                    position_level = None
                    level_unreachable = True
                    self._warn_exit_order_once(
                        "exit_level_unreachable",
                        "%s: exit_order_type='level' price %.6f is outside the "
                        "exit bar's traded range; falling back to the market fill.",
                        self.symbol,
                        level_exit_price,
                    )
                elif disposition == EXIT_LEVEL_GAPPED:
                    # The level sat beyond the bar on the marketable side:
                    # the resting order was marketable at the open, so it
                    # fills at the bar's open (gap-through-level), never at
                    # the level itself.
                    position_level = None
                    level_gapped = True
                    self._warn_exit_order_once(
                        "exit_level_gapped",
                        "%s: exit_order_type='level' price %.6f gapped the "
                        "exit bar's open; filling at the open instead of the "
                        "level.",
                        self.symbol,
                        level_exit_price,
                    )
            if position_level is not None:
                # A level fill trades at the level itself — no spread, like
                # the stop/TP legs.
                fill_price = position_level
            elif level_gapped:
                # Gap-through-level: marketable at the open, on the side the
                # exit trades on (ask for a SHORT buy, bid for a LONG sell).
                # A missing/non-finite open degrades to the close, never to a
                # NaN fill.
                trigger_open = self._trigger_open(position, row)
                fill_price = trigger_open if math.isfinite(trigger_open) else base_exit
            else:
                fill_price = (
                    base_exit_short if position.direction != "LONG" else base_exit
                )
            if level_missing_price:
                position.meta["exit_level_missing_price"] = True
            if level_unreachable:
                position.meta["exit_level_unreachable"] = True
            if level_gapped:
                position.meta["exit_level_gapped"] = True
            if order_type is not None:
                position.meta["exit_order_type"] = order_type
            self._close_partial(
                position,
                price=fill_price,
                qty=position.remaining_qty,
                time_iso=time_iso,
                reason=reason,
                bar=row,
            )
            self._finalize_position(position, i)
            if position.remaining_qty > 1e-9:
                next_positions.append(position)

        self.positions = next_positions

    def _flag_same_bar_fallback(
        self,
        position: Position,
        bar_time: pd.Timestamp,
        next_time: pd.Timestamp | None,
    ) -> None:
        """Record the stop-first fallback flag on the position's future trade.

        Decision Record (Cleanup 16-A): when intrabar data was requested but
        could not order the two same-bar events, the stop-first tie-break is
        used and the result must be flagged. The flag lands in
        ``trade.meta["same_bar_priority"]`` via ``_finalize_position``; when
        the intrabar walk DID resolve the chronology the chronological event
        already won and no flag is recorded.

        The caller only reaches this method when the intrabar walk produced no
        ordered event, so a fallback ALWAYS applies here; the reason records
        whether sub-bars existed at all.
        """
        window = self._intrabar_window(bar_time, next_time)
        has_sub_bars = window is not None and not window.empty
        flag = flag_missing_intrabar(
            intrabar_resolution=self._execution_model.intrabar_resolution,
            intrabar_coverage=has_sub_bars,
            reason="intrabar_data_missing" if not has_sub_bars else "intrabar_unresolved",
        )
        if flag is not None:
            position.meta["same_bar_priority"] = flag

    def _intrabar_window(
        self, bar_time: pd.Timestamp, next_time: pd.Timestamp | None
    ) -> pd.DataFrame | None:
        return self._intrabar_window_since(bar_time, next_time)

    def _intrabar_window_since(
        self, start: pd.Timestamp, next_time: pd.Timestamp | None
    ) -> pd.DataFrame | None:
        """Sub-bars in ``[start, next_time)`` — ``_intrabar_window`` generalized
        to an arbitrary window start (#528: the pending-entry trigger time)."""
        frame = self._intrabar
        if frame is None or frame.empty:
            return None
        if (
            self._intrabar_ts_frame is not frame
            or self._intrabar_ts_len != len(frame)
        ):
            self._intrabar_ts_frame = frame
            self._intrabar_ts_len = len(frame)
            self._intrabar_ts = self._sorted_intrabar_ts(frame["timestamp"])
        ts = self._intrabar_ts
        if ts is not None and isinstance(start, pd.Timestamp) and (
            next_time is None or isinstance(next_time, pd.Timestamp)
        ):
            # ``_prepare_intrabar`` sorts ascending, so the window is the
            # positional slice [first >= start, first >= next_time). Searching
            # by position is O(log n + window) instead of building a full-length
            # boolean mask over every intrabar row, and it keeps exactly the
            # rows the mask would: duplicates of ``start`` are kept, duplicates
            # of ``next_time`` are dropped, ``next_time <= start`` is empty.
            # The slice is a view; no caller writes into the window
            # (verified at the three call sites), so no copy is needed.
            try:
                lo = int(ts.searchsorted(start, "left"))
                hi = len(ts) if next_time is None else int(ts.searchsorted(next_time, "left"))
            except ValueError:
                pass  # a bound finer than the column's unit: pandas only compares those
            else:
                return frame.iloc[lo:max(lo, hi)]
        # Foreign frames assigned to ``self._intrabar`` directly, unsorted
        # data, NaT rows, or non-Timestamp / incompatible-zone / finer bounds
        # fall through here; the mask reproduces the old comparison semantics
        # exactly, exceptions included.
        if next_time is None:
            return frame[frame["timestamp"] >= start]
        return frame[
            (frame["timestamp"] >= start) & (frame["timestamp"] < next_time)
        ]

    @staticmethod
    def _sorted_intrabar_ts(col: pd.Series) -> pd.DatetimeIndex | None:
        """Sorted timestamp index for ``_intrabar_window_since``, or ``None``.

        Only a datetime column without NaT that is already sorted ascending
        qualifies — anything else keeps the exact boolean-mask semantics
        (foreign frames assigned to ``self._intrabar`` directly, unsorted
        data, NaT rows).
        """
        if not isinstance(col, pd.Series):
            return None
        if not pd.api.types.is_datetime64_any_dtype(col.dtype):
            return None
        if col.isna().any():
            return None
        try:
            idx = pd.DatetimeIndex(col)
        except (TypeError, ValueError):
            return None
        return idx if idx.is_monotonic_increasing else None

    def _intrabar_first_trigger(
        self,
        position: Position,
        stop_price: float | None,
        tp_price: float | None,
        bar_time: pd.Timestamp,
        next_time: pd.Timestamp | None,
    ) -> str | None:
        window = self._intrabar_window(bar_time, next_time)
        if window is None or window.empty:
            return None
        return self._intrabar_first_trigger_in_window(
            position, stop_price, tp_price, window
        )

    def _intrabar_first_trigger_in_window(
        self,
        position: Position,
        stop_price: float | None,
        tp_price: float | None,
        window: pd.DataFrame,
    ) -> str | None:
        if stop_price is None and tp_price is None:
            return None

        for _, row in window.iterrows():
            event = self._intrabar_step_event(
                position, row, stop_price, tp_price
            )
            if event is not None:
                return event

        return None

    def _intrabar_step_event(
        self,
        position: Position,
        row: pd.Series,
        stop_price: float | None,
        tp_price: float | None,
    ) -> str | None:
        sub_high = intrabar_price(row, "high")
        sub_low = intrabar_price(row, "low")
        if position.direction == "SHORT":
            sub_ask_high, sub_ask_low = self._ask_bar(row)
            if sub_ask_high is not None:
                sub_high = sub_ask_high
            if sub_ask_low is not None:
                sub_low = sub_ask_low

        # Conformance (Cleanup 16-A, F8): with intrabar data available the
        # actual chronological event wins — the shared helper classifies
        # each intrabar step in time order, so the first event seen is the
        # first event that happened, not the stop-first tie-break. An
        # unpriced side stays NaN here exactly like the earlier float()
        # read: its comparisons are False, so the other side can still
        # order the event while a fully unpriced step resolves to None.
        return resolve_same_bar_exit(
            direction=position.direction,
            high=math.nan if sub_high is None else sub_high,
            low=math.nan if sub_low is None else sub_low,
            stop_price=stop_price,
            take_profit_price=tp_price,
        )

    def _ask_bar(self, row: pd.Series) -> tuple[float | None, float | None]:
        """Per-bar ask-side high/low in price units.

        #472: MT5 (and a real book) triggers SHORT stops/TPs on the ASK, so
        the ask side is used whenever the frame can state it — explicit
        ``ask_high``/``ask_low`` columns on a two-sided feed. On a frame
        without ask columns the ask is DERIVED, not absent: ``ask = bid +
        spread_price_col`` when that column is configured, else ask == bid
        (``(None, None)`` — the callers keep the canonical bid series).
        Either way the same table applies: the derived ask is the side
        buys and SHORT exits trade on.
        """
        spread = self._bar_spread(row)
        if not has_ask_side(row) and spread <= 0.0:
            return None, None
        if spread <= 0.0:
            # Two-sided row with a partial ask side (e.g. only ask_open):
            # price the missing high/low off the spread the row itself
            # quotes, not off the bid.
            if _row_value(row, "ask_high") is None or _row_value(row, "ask_low") is None:
                spread = bar_spread_units(row) or 0.0
        return resolve_ask_high_low(row, spread)

    def _ask_open(self, row: pd.Series) -> float | None:
        """Ask-side open of the bar, or ``None`` when ask == bid.

        Explicit ``ask_open`` wins; on a two-sided feed without it the row's
        own quoted spread is used; on a one-sided frame the configured
        ``spread_price_col`` is. ``None`` means the bid open IS the ask open.
        """
        return resolve_ask_price(row, "open", self._bar_spread(row))

    def _ask_close(self, row: pd.Series) -> float | None:
        """Ask-side close of the bar, or ``None`` when ask == bid."""
        return resolve_ask_price(row, "close", self._bar_spread(row))

    def _buy_open(self, row: pd.Series) -> float:
        """Open price a market BUY fills at: the ask open (#472).

        Falls back to the bid open on a one-sided frame, where ask == bid.
        """
        ask = self._ask_open(row)
        return bar_price(row, "open") if ask is None else ask

    def _buy_close(self, row: pd.Series) -> float:
        """Close price a market BUY fills at: the ask close (#472)."""
        ask = self._ask_close(row)
        return bar_price(row, "close") if ask is None else ask

    def _record_bar_excursion(
        self,
        position: Position,
        row: pd.Series,
        *,
        favorable_cap: float | None = None,
        adverse_cap: float | None = None,
        post_entry_range: tuple[float, float] | None = None,
    ) -> None:
        """Record this bar's maximum favourable and adverse excursion.

        `post_entry_range` is the ``(high, low)`` of the sub-bars from a mid-bar
        pending entry's trigger onward (#533), already on the side the position
        trades (the same extremes the fill-bar stop check uses). It replaces
        the whole bar's high/low: prices printed before the entry never
        belonged to the position. ``None`` keeps the whole bar.

        `favorable_cap` and `adverse_cap` bound one side each. They are supplied
        only for stop and take-profit exits, because those fills are levels
        *inside* the bar: movement past the level never belonged to the position, and
        crediting it overstates MFE on a take-profit and MAE on a stop - on exactly
        the trades where the exit determined the outcome.

        **Capping both sides at once is worse than not capping at all**, and the
        first version of this fix did exactly that by clamping the bar symmetrically
        to the fill. Measured on a LONG whose bar ran 90 to 115 with entry near 100:

            take-profit at 110: MFE correctly capped at +5000, but MAE reported
                -500 when the bar's low alone is -5000
            stop at 95:         MAE correctly capped at -1000, but MFE reported
                +200 when the bar's high alone is +3000

        Every stop-out then reports a near-zero MFE and every take-profit a near-zero
        MAE, so each trade looks like a monotone excursion and the two metrics stop
        carrying independent information - the bias traded places instead of going
        away. The bar's other side is real: under the engine's own intrabar model
        the position traded there before the exit level was reached, and discarding
        that is the same error pointed the other way.

        Two caps can be in force at once, and both are correct: a bar can fill
        several take-profit levels and then stop out the remainder. The caller
        passes the *furthest level it actually reached* as the favourable cap and
        the stop as the adverse cap; anything past either never belonged to the
        position.

        A signal or time exit is deliberately not clamped at all. It fills at the
        bar's close under Fill-zum-Trigger-Close, so the position existed for the
        whole bar and the bar's range genuinely is its excursion;
        `test_trade_engine_mae_includes_signal_exit_bar_excursion` pins that, and it
        is a decision rather than an oversight. The cap follows the engine's own exit
        model: the price passed in is the same fill the close uses, spread
        convention included, so excursion and exit cannot disagree.
        """
        qty = float(position.remaining_qty)
        if qty <= 0:
            return
        if position.direction == "LONG":
            if post_entry_range is not None:
                high, low = post_entry_range
            else:
                high = bar_price(row, "high")
                low = bar_price(row, "low")
            if favorable_cap is not None:
                high = min(high, favorable_cap)
            if adverse_cap is not None:
                low = max(low, adverse_cap)
            favorable = (high - position.entry_price) * qty
            adverse = (low - position.entry_price) * qty
        else:
            if post_entry_range is not None:
                ref_high, ref_low = post_entry_range
            else:
                ask_high, ask_low = self._ask_bar(row)
                ref_high = ask_high if ask_high is not None else bar_price(row, "high")
                ref_low = ask_low if ask_low is not None else bar_price(row, "low")
            if favorable_cap is not None:
                ref_low = max(ref_low, favorable_cap)
            if adverse_cap is not None:
                ref_high = min(ref_high, adverse_cap)
            favorable = (position.entry_price - ref_low) * qty
            adverse = (position.entry_price - ref_high) * qty
        position.mfe = max(position.mfe, favorable)
        position.mae = min(position.mae, adverse)

    def _trigger_open(self, position: Position, row: pd.Series) -> float:
        """The bar open on the side the position's exits trigger on.

        #472: LONG exits trigger and fill on the bid (the bar's own open);
        SHORT exits trigger and fill on the ask, which is the explicit ask
        open on a two-sided feed, else the bid open plus ``spread_price_col``,
        else the bid open itself.
        """
        if position.direction != "LONG":
            ask = self._ask_open(row)
            if ask is not None:
                return ask
        return bar_price(row, "open")

    def _level_fill_price(
        self,
        position: Position,
        row: pd.Series,
        *,
        kind: str,
        level: float,
        allow_gap: bool,
    ) -> float:
        """Fill price of a protective level on this bar.

        Owner decision 2026-11-13 (supersedes the old "stop/TP always fill at
        the level" rule): a bar that OPENS beyond the level fills at its open
        - the price actually available - instead of the level the market
        skipped. Intrabar touches (the bar opens on the safe side) keep filling
        at the level. ``allow_gap`` is False on the entry bar: the position was
        opened at that very open, so it cannot have been gapped through.

        #472: the level is already denominated on the side the position exits
        on — a LONG sells the bid at the level, a SHORT buys the ask at the
        level — so no spread is added on top; the gap fill is the open on that
        same side (``_trigger_open``). The spread is therefore paid exactly
        once per side, through the fill price itself.
        """
        trigger_open = self._trigger_open(position, row)
        if allow_gap and level_gapped_at_open(
            direction=position.direction,
            kind=kind,
            level=float(level),
            bar_open=trigger_open,
        ):
            return trigger_open
        return float(level)

    def _close_at_open_for_signal(
        self, position: Position, row: pd.Series, time_iso: str, i: int
    ) -> None:
        """Execute a parked signal exit at this bar's open (next-open fill).

        #472: a SHORT exit buys, so it fills at the ask open; a LONG exit
        sells at the bid open. The slippage model needs the bar to see that
        the fill already carries the spread; without it, it charges its
        one-sided fallback bps on top (#884).
        """
        fill = self._buy_open(row) if position.direction != "LONG" else bar_price(row, "open")
        # The position is out at the open: nothing later in the bar belongs to it.
        self._record_bar_excursion(position, row, favorable_cap=fill, adverse_cap=fill)
        self._close_partial(
            position,
            price=fill,
            qty=position.remaining_qty,
            time_iso=time_iso,
            reason="signal",
            bar=row,
        )
        self._finalize_position(position, i)

    def _check_stops(
        self,
        row: pd.Series,
        i: int,
        next_time: pd.Timestamp | None,
        *,
        only_entry_index: int | None = None,
    ) -> None:
        if not self.positions:
            return

        bar_high = bar_price(row, "high")
        bar_low = bar_price(row, "low")
        bar_time = pd.Timestamp(row["timestamp"])
        if bar_time.tzinfo is None:
            bar_time = bar_time.tz_localize("UTC")
        else:
            bar_time = bar_time.tz_convert("UTC")
        time_iso = self._row_iso(row)

        remaining_positions: list[Position] = []
        ask_high, ask_low = self._ask_bar(row)
        # The entry-bar re-check (``only_entry_index``) covers positions opened
        # at this bar's open: they can neither gap through their own fresh levels
        # nor receive a signal exit parked before they existed.
        allow_gap = only_entry_index is None
        signal_pending = self._pending_signal_exit and allow_gap
        for position in self.positions:
            if only_entry_index is not None and position.entry_index != only_entry_index:
                remaining_positions.append(position)
                continue
            if position.direction == "LONG":
                stop_hit = position.stop_loss is not None and bar_low <= float(position.stop_loss)
            else:
                short_high = ask_high if ask_high is not None else bar_high
                stop_hit = position.stop_loss is not None and short_high >= float(
                    position.stop_loss
                )

            pending_tp = [
                level for level in position.take_profit_levels if not bool(level.get("filled"))
            ]
            if position.direction == "LONG":
                tp_hit = any(bar_high >= float(level["price"]) for level in pending_tp)
            else:
                short_low = ask_low if ask_low is not None else bar_low
                tp_hit = any(short_low <= float(level["price"]) for level in pending_tp)

            first_tp_price = float(pending_tp[0]["price"]) if pending_tp else None

            # Owner decision 2026-11-13 (A): a bar that OPENS beyond a protective
            # level gaps through it. The open is the first event of the bar, so
            # the gap exit wins over anything later in the bar (no same-bar
            # ambiguity, no intrabar data needed) and fills at the OPEN. Not on
            # the entry bar itself: that position was opened at this very open.
            trigger_open = self._trigger_open(position, row)
            gap_stop = (
                allow_gap
                and position.stop_loss is not None
                and level_gapped_at_open(
                    direction=position.direction,
                    kind="stop",
                    level=float(position.stop_loss),
                    bar_open=trigger_open,
                )
            )
            gap_tp_levels = [
                level
                for level in pending_tp
                if allow_gap
                and level_gapped_at_open(
                    direction=position.direction,
                    kind="tp",
                    level=float(level["price"]),
                    bar_open=trigger_open,
                )
            ]
            if gap_stop:
                stop_hit = True
            if gap_tp_levels:
                tp_hit = True

            # B: a parked signal exit fills at this open - unless the open
            # already gapped through a protective level (that exit is the same
            # price but keeps its stop/target reason).
            if signal_pending and not gap_stop and not gap_tp_levels:
                self._close_at_open_for_signal(position, row, time_iso, i)
                if position.remaining_qty > 1e-9:
                    remaining_positions.append(position)
                continue

            # #528: a pending (stop/limit) entry can fill MID-BAR, so the
            # fill-bar re-check must only see prices AFTER the entry
            # trigger. With intrabar chronology the eligible sub-bars start
            # at ``position.entry_trigger_time``; without it the whole-bar
            # check below is the documented pessimistic fallback and the
            # trade is counted. MARKET fills open at the bar open and keep
            # the existing whole-bar semantics.
            entry_window: pd.DataFrame | None = None
            eff_high = eff_low = 0.0
            if (
                only_entry_index is not None
                # ``strip().lower()`` tolerates ``.name``/padded spellings a
                # future writer might store; the engine writes ``.value``.
                and OrderType(str(position.order_type).strip().lower())
                is not OrderType.MARKET
            ):
                if (
                    self._execution_model.intrabar_resolution is not None
                    and position.entry_trigger_time is not None
                ):
                    entry_window = self._intrabar_window_since(
                        position.entry_trigger_time, next_time
                    )
                    if entry_window is not None and entry_window.empty:
                        entry_window = None
                if entry_window is None:
                    self._pending_entry_fill_bar_fallbacks += 1
                    if stop_hit or tp_hit:
                        self._flag_same_bar_fallback(
                            position, bar_time, next_time
                        )
            if entry_window is not None:
                # Recompute the hit flags on the eligible sub-bars only —
                # prices before the entry trigger never belonged to the
                # position. The per-side substitution mirrors
                # ``_intrabar_first_trigger_in_window`` (SHORT exits watch
                # the ask side).
                eff_high = float("-inf")
                eff_low = float("inf")
                for _, sub_row in entry_window.iterrows():
                    sub_high = intrabar_price(sub_row, "high")
                    sub_low = intrabar_price(sub_row, "low")
                    if position.direction != "LONG":
                        sub_ask_high, sub_ask_low = self._ask_bar(sub_row)
                        if sub_ask_high is not None:
                            sub_high = sub_ask_high
                        if sub_ask_low is not None:
                            sub_low = sub_ask_low
                    # The ask-side fallback can hand back NaN (a NaN bid
                    # cell is unpriced, not corrupt) — skip it explicitly
                    # rather than leaning on ``max(x, nan)`` returning the
                    # first argument (bundle32 nit 2).
                    if sub_high is not None and math.isfinite(sub_high):
                        eff_high = max(eff_high, sub_high)
                    if sub_low is not None and math.isfinite(sub_low):
                        eff_low = min(eff_low, sub_low)
                if not (math.isfinite(eff_high) and math.isfinite(eff_low)):
                    # Every eligible sub-bar was unpriced on at least one
                    # side — the window cannot order anything, so take the
                    # documented pessimistic whole-bar fallback instead of
                    # silently skipping the fill-bar exit check.
                    entry_window = None
                    self._pending_entry_fill_bar_fallbacks += 1
                    if stop_hit or tp_hit:
                        self._flag_same_bar_fallback(
                            position, bar_time, next_time
                        )
            if entry_window is not None:
                if position.direction == "LONG":
                    stop_hit = (
                        position.stop_loss is not None
                        and eff_low <= float(position.stop_loss)
                    )
                    tp_hit = any(
                        eff_high >= float(level["price"])
                        for level in pending_tp
                    )
                else:
                    stop_hit = (
                        position.stop_loss is not None
                        and eff_high >= float(position.stop_loss)
                    )
                    tp_hit = any(
                        eff_low <= float(level["price"])
                        for level in pending_tp
                    )

            # TP-level reach checks (excursion cap + ladder fills) must use
            # the same eligible range the hit flags were computed on: the
            # post-entry sub-bars for a mid-bar pending fill, the whole bar
            # otherwise.
            tp_ref_high = eff_high if entry_window is not None else bar_high
            if entry_window is not None:
                tp_ref_low = eff_low
            elif ask_low is not None:
                tp_ref_low = ask_low
            else:
                tp_ref_low = bar_low

            first_event = None
            if entry_window is not None:
                if stop_hit and tp_hit:
                    first_event = self._intrabar_first_trigger_in_window(
                        position,
                        position.stop_loss,
                        first_tp_price,
                        entry_window,
                    )
                    if first_event is None:
                        # Both extremes were touched inside the eligible
                        # window, so the walk must have found the first
                        # event; stop-first is the documented tie-break.
                        first_event = "stop"
                elif stop_hit:
                    first_event = "stop"
                elif tp_hit:
                    first_event = "tp"
            elif gap_stop:
                first_event = "stop"
            elif gap_tp_levels:
                first_event = "tp"
            elif stop_hit and tp_hit:
                if self._execution_model.intrabar_resolution is not None:
                    first_event = self._intrabar_first_trigger(
                        position,
                        position.stop_loss,
                        first_tp_price,
                        bar_time,
                        next_time,
                    )
                if first_event is None:
                    # Conformance (Cleanup 16-A, F8): intrabar data was
                    # requested but could not order the two events — fall
                    # back to the stop-first tie-break and flag the trade so
                    # the ambiguity is visible downstream.
                    first_event = "stop"
                    self._flag_same_bar_fallback(position, bar_time, next_time)
            elif stop_hit:
                first_event = "stop"
            elif tp_hit:
                first_event = "tp"

            # The excursion for this bar is recorded once the exit event is known, so
            # a stop or take-profit exit is credited only as far as it actually got.
            # A position that stays open (first_event is None) keeps full-bar
            # recording.
            #
            # One cap per side, because a bar can do both: fill several take-profit
            # levels and then stop out whatever is left. The favourable cap is the
            # *furthest level actually reached*, not the first pending one - a
            # two-level ladder at 105 and 115 that fills both is credited with 115,
            # and using the first level understated MFE five-fold on exactly the
            # trades the cap exists to describe correctly. The adverse cap is the
            # stop, but only when a stop actually fires for the remainder.
            excursion_favorable_cap: float | None = None
            excursion_adverse_cap: float | None = None
            if first_event == "stop" and position.stop_loss is not None:
                excursion_adverse_cap = self._level_fill_price(
                    position,
                    row,
                    kind="stop",
                    level=float(position.stop_loss),
                    allow_gap=allow_gap,
                )
                if gap_stop:
                    # Exit at the open: the rest of the bar never belonged to
                    # the position, on either side.
                    excursion_favorable_cap = excursion_adverse_cap
            elif first_event == "tp":
                reached = [
                    self._level_fill_price(
                        position,
                        row,
                        kind="tp",
                        level=float(level["price"]),
                        allow_gap=allow_gap,
                    )
                    for level in pending_tp
                    if (
                        tp_ref_high >= float(level["price"])
                        if position.direction == "LONG"
                        else tp_ref_low <= float(level["price"])
                    )
                ]
                if reached:
                    furthest = (
                        max(reached) if position.direction == "LONG" else min(reached)
                    )
                    excursion_favorable_cap = furthest
                # A ladder that does not close the whole position leaves a
                # remainder, and the loop below stops it out. That part of the
                # position exited at the stop, so the adverse side is capped too.
                # Gated on a stop actually existing, unlike the favourable cap -
                # gating the whole block on one made a take-profit with no stop
                # configured record the full bar.
                if stop_hit and position.stop_loss is not None:
                    excursion_adverse_cap = self._level_fill_price(
                        position,
                        row,
                        kind="stop",
                        level=float(position.stop_loss),
                        allow_gap=allow_gap,
                    )
            # #533: a pending entry that triggered MID-bar only owns the prices
            # from its trigger sub-bar on, so with an eligible intrabar window
            # the excursion is measured over exactly that window. A fill at
            # the bar's open (gap / better-than-level) owns the whole bar, and
            # without a usable window the whole-bar excursion stays (the
            # documented fallback, no pre-trigger prices can be excluded).
            # A level fill (``entry_price_side`` "stop"/"limit") is scoped even
            # when it triggered on the bar's first sub-bar, so its excursion
            # uses the same sub-bar extremes as the SL/TP re-check above. An
            # open-side fill is scoped only when expiry clipping made it
            # trigger after the bar's open.
            post_entry_range: tuple[float, float] | None = None
            if (
                entry_window is not None
                and position.entry_trigger_time is not None
                and (
                    position.entry_trigger_time > bar_time
                    or position.entry_price_side in ("stop", "limit")
                )
            ):
                post_entry_range = (eff_high, eff_low)
                position.excursion_scoped_index = i
            self._record_bar_excursion(
                position,
                row,
                favorable_cap=excursion_favorable_cap,
                adverse_cap=excursion_adverse_cap,
                post_entry_range=post_entry_range,
            )

            # A-L5/A-H7/#472: a SHORT's protective levels are ask-denominated —
            # the trigger compared the ask side, so the exit fill is that same
            # ask-side price and the slippage model must not pay the quoted
            # spread a second time.
            exit_fill_side = (
                "ask"
                if position.direction != "LONG"
                and (ask_high is not None or ask_low is not None)
                else None
            )
            if first_event == "stop" and position.stop_loss is not None:
                # Intrabar touches fill at the LEVEL (the stop distance is the
                # sizing risk unit); a bar that opens beyond the level fills at
                # its OPEN (owner decision 2026-11-13, see _level_fill_price).
                # A-H7: SHORT stop fills buy the ask, so they carry the spread
                # like entries and signal exits do; LONG stops sell the bid.
                stop_fill = self._level_fill_price(
                    position,
                    row,
                    kind="stop",
                    level=float(position.stop_loss),
                    allow_gap=allow_gap,
                )
                self._close_partial(
                    position,
                    price=stop_fill,
                    qty=position.remaining_qty,
                    time_iso=time_iso,
                    reason="stop_loss",
                    bar=row,
                    fill_side=exit_fill_side,
                )
            elif first_event == "tp":
                # A-H7: SHORT TP fills buy the ask (level + spread), LONG TP
                # fills sell the bid (level as-is) — same side convention as
                # stop fills, entries and signal exits.
                for level in pending_tp:
                    trigger_price = float(level["price"])
                    if position.direction == "LONG":
                        reached = tp_ref_high >= trigger_price
                    else:
                        # #472: the SHORT target is on the ask side — the same
                        # series the trigger above was evaluated on. Checking
                        # the bid low here left an ask-only touch unfilled.
                        reached = tp_ref_low <= trigger_price
                    if not reached:
                        continue

                    fraction = float(level.get("fraction", 0.0))
                    qty = position.quantity * fraction
                    if level is pending_tp[-1]:
                        # The last pending level takes whatever is left, so a
                        # ladder closes the position instead of leaving a dust
                        # remainder (and a lone level closes the whole
                        # position, the way a live bracket order does). A
                        # strategy that wants to keep part of the position
                        # open past its last level needs a later signal exit;
                        # honouring a lone level's fraction instead is left to
                        # a maintainer decision (see #276).
                        qty = position.remaining_qty

                    self._close_partial(
                        position,
                        price=self._level_fill_price(
                            position,
                            row,
                            kind="tp",
                            level=trigger_price,
                            allow_gap=allow_gap,
                        ),
                        qty=qty,
                        time_iso=time_iso,
                        reason=str(level.get("name") or "take_profit"),
                        bar=row,
                        fill_side=exit_fill_side,
                    )
                    level["filled"] = True

                    if position.remaining_qty <= 1e-9:
                        break

                if position.remaining_qty > 1e-9 and stop_hit and position.stop_loss is not None:
                    trailing_fill = self._level_fill_price(
                        position,
                        row,
                        kind="stop",
                        level=float(position.stop_loss),
                        allow_gap=allow_gap,
                    )
                    self._close_partial(
                        position,
                        price=trailing_fill,
                        qty=position.remaining_qty,
                        time_iso=time_iso,
                        reason="stop_loss",
                        bar=row,
                        fill_side=exit_fill_side,
                    )
                if position.remaining_qty > 1e-9 and signal_pending:
                    # A gapped target left a remainder and the parked signal exit
                    # claims it at the same open.
                    self._close_at_open_for_signal(position, row, time_iso, i)

            self._finalize_position(position, i)
            if position.remaining_qty > 1e-9:
                remaining_positions.append(position)

        self.positions = remaining_positions

    def _mark_close(self, row: pd.Series) -> float | None:
        """The close the open positions are marked at on ``row``.

        A NaN close is not an observation (cross-engine contract §4b, the
        same rule ``runner/engines/mtm_equity.py::build_mark_to_market_curve``
        applies): the last valid close stays the mark, so an unpriced bar
        (the missing-bar convention, see ``bar_price``) carries the previous
        mark instead of recording a NaN equity point that would poison
        Sharpe, drawdown and the daily curve. ``None`` means no close has
        been seen yet; ``_unrealized_pnl`` then marks at entry (zero), as the
        reporting curve does. Both mark readers go through here so the curve
        and the breaker's pre-entry mark can never disagree (#704).
        """
        close = bar_price(row, "close")
        if math.isfinite(close):
            self._last_valid_close = close
        return self._last_valid_close

    def _unrealized_pnl(self, close_price: float | None) -> float:
        """Unrealized P&L of the open positions marked at ``close_price``.

        ONE basis for both the equity curve (``_update_equity``) and the
        breaker's pre-entry mark (``_mark_to_market_equity``). The breaker
        gates entries on the equity the curve reports, so a position-type
        or sign change that lands on one side only would refuse or clear
        an entry the curve contradicts — the shared helper is the seam
        that keeps them the same. ``close_price`` comes from
        ``_mark_close`` and is never NaN; ``None`` (no valid close yet)
        marks every position at its entry price.
        """
        if close_price is None:
            return 0.0
        total = 0.0
        for position in self.positions:
            if position.direction == "LONG":
                total += (
                    close_price - position.entry_price
                ) * position.remaining_qty
            else:
                total += (
                    position.entry_price - close_price
                ) * position.remaining_qty
        return total

    def _record_whole_bar_excursion(self, position: Position, row: pd.Series) -> None:
        """Widen ``position``'s MAE/MFE by this bar's whole high/low range."""
        if position.direction == "LONG":
            high_pnl = (bar_price(row, "high") - position.entry_price) * position.remaining_qty
            low_pnl = (bar_price(row, "low") - position.entry_price) * position.remaining_qty
        else:
            # A-L5/#472: SHORT exits trigger on the ASK whenever the
            # frame carries ask data — MAE/MFE must be measured on the
            # same side the position would actually trade, not on bid
            # high/low.
            ask_high, ask_low = self._ask_bar(row)
            ref_high = ask_high if ask_high is not None else bar_price(row, "high")
            ref_low = ask_low if ask_low is not None else bar_price(row, "low")
            high_pnl = (position.entry_price - ref_low) * position.remaining_qty
            low_pnl = (position.entry_price - ref_high) * position.remaining_qty

        position.mfe = max(position.mfe, high_pnl)
        position.mae = min(position.mae, low_pnl)

    def _update_equity(self, row: pd.Series, i: int) -> None:
        close_price = self._mark_close(row)

        for position in self.positions:
            # #533: on a scoped fill bar the excursion was already recorded
            # over the post-trigger sub-bars by the fill-bar check; the whole
            # bar would re-count prices from before the entry. Only the
            # excursion update is skipped.
            if position.excursion_scoped_index != i:
                self._record_whole_bar_excursion(position, row)

        self.equity = (
            self.config.initial_capital
            + self._realized_pnl
            + self._unrealized_pnl(close_price)
        )
        # NOTE (Cleanup 16-D1, F21 / decision record D2): ``self.equity`` is the
        # mark-to-market REPORTING equity (it feeds the equity curve); it
        # deliberately does NOT feed position sizing. Sizing draws on
        # ``self._sizing_equity`` (realized cash only), so an unrealized
        # drawdown cannot deflate new sizes and unrealized profit cannot
        # compound into them either.
        self.equity_curve.append(
            EquityPoint(time=self._row_iso(row), equity=round(float(self.equity), 2))
        )
        self._observe_loss_breaker(row, i, curve_point_appended=True)

    def _mark_to_market_equity(self, row: pd.Series) -> float:
        """Mark-to-market equity at ``row``'s close.

        The same basis ``_update_equity`` reports (realized + unrealized
        at the close, through the shared ``_unrealized_pnl``) without its
        mfe/mae bookkeeping or equity-curve append — used for the
        pre-entry breaker observation.
        """
        return (
            self.config.initial_capital
            + self._realized_pnl
            + self._unrealized_pnl(self._mark_close(row))
        )

    def _observe_loss_breaker_mark(self, row: pd.Series, i: int) -> None:
        """Post-fill, pre-entry mark-to-market observation for the breaker.

        Runs after this bar's pending-order fills and the fill-bar stop
        check but before new entries are decided: live's fills happen
        before the poll that trips the breaker, so the close mark — and
        any latch it fires — already includes this bar's fills, and a
        resting order that triggered on the trip bar keeps its fill.
        Live's entry gate reads the freshest broker equity; observing
        the current bar's mark-to-market here makes the gate at least as
        strict as live at bar close — an entry signal on the bar where
        equity first breaches is refused, not just entries from the next
        bar. ``self.equity`` is updated to the same mark so the gate's
        fail-closed read sees the freshest equity like live's;
        ``_update_equity`` recomputes it (and appends the curve point) at
        end of bar as before.
        """
        if self._loss_breaker_limits is None:
            return
        self.equity = self._mark_to_market_equity(row)
        self._observe_loss_breaker(row, i, curve_point_appended=False)

    def _loss_breaker_refuses_entry(self, row: pd.Series) -> bool:
        """Whether ``rules.loss_breaker`` refuses a NEW entry right now.

        Live's entry gate observes the freshest equity then evaluates; the
        backtest evaluates the series observed through the current bar's
        post-fill mark-to-market — the entry bar's own close IS observed
        before its signal is processed. What stays approximate is
        intrabar: live polls inside the bar, so a loss that develops and
        recovers within one bar is never seen (the approximation can be
        lenient there). A latched kind refuses even after equity
        recovered: the daily latch holds until the UTC rollover
        observation, the drawdown latch for the rest of the run. An
        unusable equity or baseline fails closed, exactly like live's
        ``state_unreadable``.

        #603: on a multi-symbol run only the account schedule
        ``NativeAdapter`` built from the shared-equity replay gates: the
        run is one deployment on one account, so live's deployment and
        account scopes both measure that portfolio curve, and this
        engine's own per-symbol series does not gate (#634 B1).
        """
        account = self._account_loss_breaker
        if account is not None:
            index = account.observation_index_at(row["timestamp"])
            if index is not None and account.refused_at(index):
                return True
        if self._loss_breaker_account_scope_only:
            return False
        limits = self._loss_breaker_limits
        if limits is None or not limits.enabled:
            return False
        equity = float(self.equity)
        if not math.isfinite(equity) or equity <= 0:
            return True
        state = self._loss_breaker_series
        if state is None:
            # No observation yet — live's first-ever observation only seeds
            # the baseline and cannot breach.
            return False
        if not loss_breaker_baseline_usable(state):
            return True
        return bool(loss_breaker_breached_kinds(state, limits))

    def _observe_loss_breaker(
        self, row: pd.Series, i: int, *, curve_point_appended: bool
    ) -> None:
        """Advance the ``rules.loss_breaker`` series on this bar's close.

        Live observes the breaker on every balance poll and latches inside
        the entry gate's evaluation; the backtest observes once per bar on
        the same mark-to-market equity the curve reports. Evaluation runs
        here — not only at entry gates — so a breach latches and counts
        even when no entry signal follows, the poll-side behaviour live
        has. ``enabled=False`` still observes (live always observes its
        account scope) but never evaluates.
        """
        self._observe_account_loss_breaker(
            row, i, curve_point_appended=curve_point_appended
        )
        if self._loss_breaker_account_scope_only:
            return
        limits = self._loss_breaker_limits
        if limits is None:
            return
        equity = float(self.equity)
        if not math.isfinite(equity) or equity <= 0:
            # Live skips the observation on unusable equity; the entry
            # gate's own fail-closed read of ``self.equity`` — the same
            # value — already refuses until a usable bar clears it.
            return
        self._loss_breaker_series = observe_loss_breaker_series(
            self._loss_breaker_series,
            equity,
            pd.Timestamp(row["timestamp"]).to_pydatetime(),
        )
        if not limits.enabled:
            return
        state = self._loss_breaker_series
        if not loss_breaker_baseline_usable(state):
            return
        breached = loss_breaker_breached_kinds(state, limits)
        newly_latched = [
            kind
            for kind in breached
            if not (
                state.daily_breached
                if kind == "daily"
                else state.drawdown_breached
            )
        ]
        if not newly_latched:
            return
        for kind in newly_latched:
            if kind == "daily":
                state.daily_breached = True
            else:
                state.drawdown_breached = True
        self._loss_breaker_trips += len(newly_latched)
        logger.error(
            "Loss circuit breaker tripped: %s scope backtest:%s - new "
            "entries are blocked, exits stay allowed",
            "+".join(newly_latched),
            self.symbol,
        )
        # Live now cancels the deployment's resting pending entries when
        # a breaker trips (``_cancel_pending_entries_for_tripped_loss_
        # breakers``) and on PAUSED — a resting order left working
        # would open the exposure the trip just froze. Positions are
        # untouched; only ``flatten_on_trip`` closes them.
        self._cancel_working_pending_entries()
        if self._loss_breaker_flatten:
            self._flatten_for_loss_breaker(row, i)
            # The flatten books exit costs (fees, a SHORT's ask spread)
            # into realized P&L. On the post-fill observation this bar's
            # curve point is still to come, so ``_update_equity`` appends
            # the post-flatten mark itself and the refresh below no-ops
            # (its last point is the previous bar's). It matters for an
            # end-of-bar latch, whose point is already appended and would
            # otherwise keep the pre-flatten mark — and on the run's last
            # bar the terminal equity and every curve-derived stat in
            # ``stats.json`` with it.
            self._refresh_loss_breaker_curve_point(
                row, curve_point_appended=curve_point_appended
            )

    def _observe_account_loss_breaker(
        self, row: pd.Series, i: int, *, curve_point_appended: bool
    ) -> None:
        """Advance the ACCOUNT scope of ``rules.loss_breaker`` (#603).

        ``NativeAdapter`` precomputes an
        ``AccountLossBreakerSchedule`` from the shared-equity (portfolio)
        mark-to-market replay — the same ``shared.loss_breaker`` state
        machine live's ``account:<id>`` scope runs — and injects it here.
        This engine does not re-observe equity: it maps each bar to the
        freshest account observation at or before it (live's gate reads
        the latest equity, never a future one) and acts on the latches it
        has not processed yet: cancel this symbol's resting pending
        entries and, under ``flatten_on_trip``, close its positions — the
        same side effects a per-symbol latch fires, on THIS symbol's own
        bar timeline so every deployment flattens at its first bar
        at/after the account latch.

        The side effects run from the end-of-bar observation only, after
        the bar's own exits, so a flatten closes only what those exits
        left open. The cursor makes them fire exactly once per latch no
        matter how many bars map to the same account observation. Account
        trips are NOT added to ``_loss_breaker_trips`` here: the scope is account-wide, so the
        adapter publishes the schedule's own count once — counting it per
        engine would multiply it by the symbol count. Refused ENTRIES do
        count per engine: each refusal is a distinct entry attempt.
        """
        schedule = self._account_loss_breaker
        if schedule is None or not curve_point_appended:
            # Account latches act at the END of the bar only (#634 NB2):
            # a flatten from the pre-entry observation would pre-empt this
            # bar's own close/level exits — exits the schedule already
            # counted in the observation that latched — and flip that
            # latch in the next pass. The entry gate still reads the
            # latch at this bar (``_loss_breaker_refuses_entry``); orders
            # it would have cancelled fill at the next bar at the earliest.
            return
        index = schedule.observation_index_at(row["timestamp"])
        if index is None or index <= self._account_loss_breaker_cursor:
            return
        kinds = schedule.latch_kinds_between(
            self._account_loss_breaker_cursor, index
        )
        self._account_loss_breaker_cursor = index
        if not kinds:
            return
        logger.error(
            "Account loss breaker tripped: %s scope backtest:account - "
            "new entries are blocked on every symbol, exits stay allowed",
            "+".join(kinds),
        )
        self._cancel_working_pending_entries()
        if schedule.flatten:
            self._flatten_for_loss_breaker(row, i)
            # Same post-flatten curve refresh the per-symbol latch needs:
            # a flatten books exit costs into realized P&L after this
            # bar's mark was taken.
            self._refresh_loss_breaker_curve_point(row, curve_point_appended=True)

    def _refresh_loss_breaker_curve_point(
        self, row: pd.Series, *, curve_point_appended: bool
    ) -> None:
        """Re-mark this bar's equity point after a flatten closed positions.

        ``curve_point_appended`` says which observation ran: ``True`` for
        the end-of-bar one, where this bar's point is already in the curve
        and MUST be the last one (a miss is a broken invariant, so it is
        an ERROR); ``False`` for the post-fill pre-entry one, where the
        point is still to come and the last point is legitimately the
        previous bar's (INFO — ``_update_equity`` appends the post-flatten
        point itself).
        """
        bar_time = self._row_iso(row)
        if not self.equity_curve:
            # An empty curve is the NORMAL post-fill state (``_update_equity``
            # is still to append the post-flatten point), so it is INFO there;
            # ERROR is kept for the end-of-bar case, where the missing point
            # is a broken one-point-per-bar invariant.
            if curve_point_appended:
                logger.error(
                    "Loss breaker flatten on %s at %s has no equity point "
                    "to refresh — the curve keeps the pre-flatten mark",
                    self.symbol,
                    bar_time,
                )
            else:
                logger.info(
                    "Loss breaker flatten on %s at %s precedes its equity "
                    "point — _update_equity appends the post-flatten mark "
                    "below",
                    self.symbol,
                    bar_time,
                )
            return
        point = self.equity_curve[-1]
        if point.time != bar_time:
            if curve_point_appended:
                logger.error(
                    "Loss breaker flatten on %s at %s cannot refresh curve "
                    "point %s — expected one point per bar with a unique "
                    "bar timestamp; the curve keeps the pre-flatten mark",
                    self.symbol,
                    bar_time,
                    point.time,
                )
            else:
                logger.info(
                    "Loss breaker flatten on %s at %s precedes its equity "
                    "point — _update_equity appends the post-flatten mark "
                    "below",
                    self.symbol,
                    bar_time,
                )
            return
        self.equity = self._mark_to_market_equity(row)
        point.equity = round(float(self.equity), 2)

    def _cancel_working_pending_entries(self) -> None:
        """Drop every resting pending entry order, counted as ``cancelled``.

        Called on a NEW breaker latch: live's trip handler cancels working
        pending entries (#562), so orders still resting — including ones
        created on the latch bar itself — must not fill afterwards. The
        observation runs AFTER this bar's fills, so an order that already
        triggered on the trip bar keeps its fill (live's fills likewise
        precede the poll that trips); only what is still resting is
        dropped. MARKET orders are
        not pending entries and stay: like live's already-filled
        orders they become positions the latch does not close (only
        ``flatten_on_trip`` does). Live's submit path acks a MARKET order
        to the broker immediately, so a MARKET order resting across the
        latch bar still opens the position the next bar's open the way
        live would fill it; ``flatten_on_trip`` — the prop-firm extension
        that removes exposure rather than mirroring live — drops unfilled
        MARKET orders too (see ``_flatten_for_loss_breaker``).
        """
        if not self.pending_orders:
            return
        keep = [
            order for order in self.pending_orders if not is_pending_entry(order)
        ]
        cancelled = len(self.pending_orders) - len(keep)
        if cancelled:
            self._pending_entry_stats["cancelled"] += cancelled
            logger.info(
                "Loss breaker cancelled %d resting pending entr%s on %s",
                cancelled,
                "y" if cancelled == 1 else "ies",
                self.symbol,
            )
        self.pending_orders[:] = keep

    def _flatten_for_loss_breaker(self, row: pd.Series, i: int) -> None:
        """Prop-firm flatten: close every position, drop every entry order.

        ``flatten_on_trip`` is the documented extension live does not
        have. Positions close at this bar's close with reason
        ``loss_breaker``; pending entry orders of EVERY type are dropped —
        a flatten that leaves a working order would re-open the exposure
        it just removed. Resting entries count under the pending-entry
        stats; MARKET orders created this bar have no fill yet and are
        dropped with a log line, like the end-of-data path.
        """
        if self.positions:
            self._close_position(row, i, reason="loss_breaker")
        if self.pending_orders:
            # ``_cancel_working_pending_entries`` has already run on the
            # latch that got us here, so every RESTING entry order is gone
            # and this sum counts zero today; it stays so the count cannot
            # silently double if a future caller flattens without the
            # preceding cancel.
            self._pending_entry_stats["cancelled"] += sum(
                1 for order in self.pending_orders if is_pending_entry(order)
            )
            dropped_market = sum(
                1
                for order in self.pending_orders
                if order.order_type == OrderType.MARKET
            )
            if dropped_market:
                logger.info(
                    "Loss breaker flatten dropped %d unfilled MARKET "
                    "entr%s on %s",
                    dropped_market,
                    "y" if dropped_market == 1 else "ies",
                    self.symbol,
                )
            self.pending_orders.clear()

    def _normalize_strategy_output(
        self, output: Any, data: pd.DataFrame
    ) -> tuple[pd.Series, pd.Series, dict[str, Any], list[dict[str, Any]]]:
        index = data.index

        if isinstance(output, pd.DataFrame):
            if "entries" not in output.columns or "exits" not in output.columns:
                raise ValueError("DataFrame strategy output requires 'entries' and 'exits' columns")
            self._signals_frame = output.copy()
            entries = self._coerce_bool_series(output["entries"], index)
            exits = self._coerce_bool_series(output["exits"], index)
            return entries, exits, {}, []

        if not isinstance(output, (tuple, list)):
            raise TypeError("Strategy output must be DataFrame or tuple/list")

        if len(output) == 4:
            entries, exits, indicators, drawings = output
        elif len(output) == 3:
            entries, exits, indicators = output
            drawings = []
        elif len(output) == 2:
            entries, exits = output
            indicators = {}
            drawings = []
        else:
            raise ValueError(
                "Strategy tuple output must be (entries, exits[, indicators, drawings])"
            )

        self._signals_frame = pd.DataFrame(index=index)
        self._signals_frame["entries"] = self._coerce_bool_series(entries, index)
        self._signals_frame["exits"] = self._coerce_bool_series(exits, index)

        if isinstance(indicators, dict):
            for key, value in indicators.items():
                if isinstance(value, pd.Series) and len(value) == len(index):
                    self._signals_frame[key] = value.values

        return (
            self._signals_frame["entries"],
            self._signals_frame["exits"],
            indicators if isinstance(indicators, dict) else {},
            drawings if isinstance(drawings, list) else [],
        )

    def _dead_signal_key_has_values(
        self,
        dead_key: str,
        indicators: dict[str, Any],
    ) -> bool:
        """Whether a dead signal key carries executable (non-NaN) values.

        Key presence alone is not enough: an all-NaN dead column
        executes nothing, so it is inert like any other unused series. The
        check inspects the values ``generate_signals`` actually published —
        the signals frame for Series output, the indicators dict for
        non-Series entries. Anything that cannot be proven empty refuses.
        """
        frame = self._signals_frame
        if frame is not None:
            for column in frame.columns:
                if str(column).lower() != dead_key:
                    continue
                try:
                    return bool(frame[column].notna().any())
                except Exception:  # except-kind: money-decision - uninspectable values refuse
                    return True
        for key, value in indicators.items():
            if str(key).lower() != dead_key:
                continue
            try:
                return bool(pd.Series(value).notna().any())
            except Exception:  # except-kind: money-decision - uninspectable values refuse
                return True
        return True

    def _build_bar_row_source(self, frame: pd.DataFrame) -> BarRowSource | None:
        """Fast per-bar rows for ``frame``, ``None`` when it needs ``iloc``."""
        if frame.empty:
            return None
        signals = self._signals_frame
        try:
            source = BarRowSource(
                frame,
                ask_columns=ASK_COLUMNS,
                signals_unique=signals is None or signals.columns.is_unique,
            )
            if signals is not None:
                source.attach_signals(signals)
            return source
        except UnsupportedFrameError as exc:
            logger.debug("%s: per-bar pandas rows (%s)", self.symbol, exc)
            return None

    def _build_quiet_bars(
        self, frame: pd.DataFrame, fired: np.ndarray, trade_from: pd.Timestamp | None
    ) -> QuietBars | None:
        """Index of the bars the loop may pass in one step, ``None`` for none.

        A configured loss breaker observes equity on every bar, and a
        ``spread_price_col`` prices SHORT exits off another side per bar, so
        both keep the full walk, like the ``_eager_signal_rows`` test hook.
        So does an engine whose bar steps were replaced or overridden: only
        the steps of this class are known to do nothing on a quiet bar.
        """
        own_steps = all(
            getattr(getattr(self, step), "__func__", None) is getattr(TradeEngine, step)
            for step in ("_check_stops", "_fill_pending_orders", "_update_equity")
        )
        if (
            not own_steps
            or self._bar_row_source is None
            or self._loss_breaker_limits is not None
            or self._account_loss_breaker is not None
            or (self.config.parameters or {}).get("spread_price_col")
        ):
            return None
        warmup = (
            None if trade_from is None else (frame["timestamp"] < trade_from).to_numpy()
        )
        return QuietBars.build(frame, self._bar_row_source.iso_times, fired, warmup)

    def _pass_quiet_bars(self, quiet: QuietBars, start: int, end: int) -> None:
        """Do for bars ``[start, end)`` what the loop does on a quiet bar."""
        if self.positions:
            quiet.widen_excursions(start, end, self.positions)
        points = quiet.equity_points(
            start, end, self.config.initial_capital + self._realized_pnl, self.positions
        )
        self.equity_curve.extend(points)
        self._last_valid_close = quiet.mark_after(end, self._last_valid_close)

    def _refuse_dead_signal_keys(self, indicators: dict[str, Any]) -> None:
        """Refuse published signal keys no supported engine executes (#484).

        Runtime backstop for the static scan in ``NativeAdapter.run``: it
        sees the keys ``generate_signals`` actually published, including
        ones built dynamically that the AST scan cannot detect. Called from
        ``run`` — the backtest entry point — never from
        ``_normalize_strategy_output``, which the live internal runner also
        calls: this refusal is a backtest gate, not a live-trading one.
        """
        frame = self._signals_frame
        columns = (
            [column for column in frame.columns if column not in ("entries", "exits")]
            if frame is not None
            else []
        )
        candidates = set(columns) | set(indicators)
        dead_keys = engine_dead_signal_keys(candidates)
        if not dead_keys:
            return
        violating = sorted(
            key
            for key in dead_keys
            if self._dead_signal_key_has_values(key, indicators)
        )
        if not violating:
            return
        raise ValueError(
            f"Strategy {self.config.strategy_name} publishes signal keys no "
            "engine executes: "
            + ", ".join(violating)
            + " — no supported engine honours them"
        )

    def _build_indicator_series(
        self, indicators: dict[str, Any], data: pd.DataFrame
    ) -> list[IndicatorSeries]:
        return build_indicator_series(indicators, data)

    def _log_rejected_signals(self) -> None:
        """Log one WARNING per run when entries were refused (#801)."""
        if not self._warn_rejected_signals or not self._rejected_signals_count:
            return
        logger.warning(
            "Refused %d entry signal(s) whose stop_loss equals the entry "
            "price used for sizing; see result.stats[%r]",
            self._rejected_signals_count,
            contract.REJECTED_SIGNALS_KEY,
        )

    def _build_result(self) -> BacktestResult:
        result = build_result(
            config=self.config,
            symbol=self.symbol,
            closed_trades=self.closed_trades,
            equity_curve=self.equity_curve,
            indicator_series=self._indicator_series,
            drawings=self.drawings,
        )
        # #525: pending-entry stats exist on every path, including the
        # empty-data early return in run().
        result.stats[contract.PENDING_ENTRY_ORDERS_KEY] = dict(
            self._pending_entry_stats
        )
        # #528: pending-entry trades whose fill-bar SL/TP check ran on the
        # pessimistic whole-bar fallback (no intrabar chronology available).
        result.stats[contract.PENDING_ENTRY_FILL_BAR_FALLBACK_KEY] = (
            self._pending_entry_fill_bar_fallbacks
        )
        # #801: entries refused because the sizing stop equals the entry
        # price. Published only when at least one refusal happened so runs
        # without one keep byte-identical stats (golden fixtures pin that).
        if self._rejected_signals_count:
            result.stats[contract.REJECTED_SIGNALS_KEY] = {
                "count": self._rejected_signals_count,
                "entries": list(self._rejected_signals),
            }
        # #431: entries the ``broker_volume`` rule refused (mode
        # ``"refuse"``). Published only when the rule is configured so a
        # rule-free run's stats stay byte-identical to before the field
        # existed (golden fixtures pin that).
        if self._broker_volume is not None:
            result.stats[contract.BROKER_VOLUME_REFUSALS_KEY] = (
                self._broker_volume_refusals
            )
            # #431/S-6: the resolved grid and its per-field provenance
            # belong to the result, not only the log — two ruled runs are
            # comparable from ``meta.data["rules"]`` alone. Keyed by
            # symbol so the multi-symbol adapter can merge per-engine
            # entries; published only under a configured rule, keeping
            # rule-free results byte-identical.
            entry = {
                "mode": self._broker_volume.mode,
                "min_volume": self._broker_volume.min_volume,
                "volume_step": self._broker_volume.volume_step,
                "sources": dict(self._broker_volume.sources),
            }
            if self._broker_volume_pct_grid is not self._broker_volume:
                # Lot-denominated run: the pct-sizing path applies the
                # pip_value-converted copy of the same grid — publish it
                # so the result states both units' grids.
                entry["pct_min_volume"] = self._broker_volume_pct_grid.min_volume
                entry["pct_volume_step"] = (
                    self._broker_volume_pct_grid.volume_step
                )
            if self._broker_volume_unit_ambiguous:
                entry["unit_ambiguous"] = True
            result.meta.data.setdefault("rules", {})["broker_volume"] = {
                self.symbol: entry
            }
        # #431: loss-breaker trips and refused entries, published only when
        # the rule is configured — same byte-identical-defaults contract as
        # ``broker_volume``. The resolved limits and the flatten flag belong
        # to the result: two ruled runs are comparable from
        # ``meta.data["rules"]`` alone.
        if self._loss_breaker_limits is not None:
            limits = self._loss_breaker_limits
            result.stats[contract.LOSS_BREAKER_TRIPS_KEY] = (
                self._loss_breaker_trips
            )
            result.stats[contract.LOSS_BREAKER_REFUSED_ENTRIES_KEY] = (
                self._loss_breaker_refused_entries
            )
            symbol_entry: dict[str, Any] = {
                "enabled": limits.enabled,
                "daily_loss_fraction": limits.daily_loss_fraction,
                "max_drawdown_fraction": limits.max_drawdown_fraction,
                "flatten_on_trip": self._loss_breaker_flatten,
            }
            if self._loss_breaker_account_scope_only:
                # Provenance: this symbol's limits are evaluated only on
                # the account curve (``["account"]``), never on its own.
                symbol_entry["scope"] = "account"
            result.meta.data.setdefault("rules", {})["loss_breaker"] = {
                self.symbol: symbol_entry
            }
        # The CONFIGURED rule set, verbatim: ``meta.data["rules"]`` above
        # carries engine-resolved grids with provenance keys (``sources``,
        # ``pct_*``) that the rule models forbid, so it cannot round-trip
        # through ``BacktestRuleSet`` — the optimizer crashed re-validating
        # it. ``rules_config`` is what a consumer rebuilds trials from.
        # Published only when a rule is configured, keeping rule-free
        # results byte-identical (golden fixtures pin that).
        if self.config.rules is not None:
            rules_config = self.config.rules.model_dump(exclude_none=True)
            if rules_config:
                result.meta.data["rules_config"] = rules_config
        if self._warmup_entries_dropped:
            result.stats[contract.WARMUP_ENTRIES_DROPPED_KEY] = (
                self._warmup_entries_dropped
            )
        return result

    def _resolve_two_sided_slippage(self, frame: pd.DataFrame) -> None:
        """#472: ``spread_price_col`` is ignored on a two-sided frame.

        The usable ``ask_*`` values state the ask exactly, so the legacy
        spread column must not ALSO degrade the slippage model to fixed
        bps — that would charge the spread on top of the ask-denominated
        fills. (A frame whose ask columns are entirely NaN carries no
        two-sided information and keeps the one-sided resolution — the
        same ``frame_has_ask_side`` predicate ``price_basis`` reports.)
        The model is resolved in ``__init__`` before the data is known, so
        on a frame that carries usable ``ask_*`` values it is re-resolved
        here with the external-spread params stripped. An explicit
        ``slippage_model`` object is the caller's own and is left
        untouched, and stripping can never introduce a resolution error
        the ``__init__`` pass did not already raise.
        """
        params = self.config.parameters or {}
        if params.get("slippage_model") is not None:
            return
        if not frame_has_ask_side(frame):
            return
        if not any(params.get(key) for key in EXTERNAL_SPREAD_PARAMS):
            return
        stripped = {
            key: value
            for key, value in params.items()
            if key not in EXTERNAL_SPREAD_PARAMS
        }
        self.slippage_model = resolve_slippage_model(
            stripped, asset_class=self._slippage_asset_class
        )

    def run(self, data: pd.DataFrame, strategy_fn: Callable[..., Any]) -> BacktestResult:
        if data is None or data.empty:
            self._log_rejected_signals()
            return self._build_result()

        frame = data.copy()
        frame.columns = [str(col).lower() for col in frame.columns]
        # A wholly-absent or wholly-NA OHLC column is a broken dataset, not
        # a gap: ``shared/ohlcv_store.py::read_frame`` fills a column the
        # dataset lacks with ``pd.NA``, and under ``bar_price``'s
        # NaN-as-unpriced convention the run would otherwise complete
        # silently with no intrabar stop/TP and NaN MFE/MAE (main aborted
        # on ``float(pd.NA)`` the moment a position opened). Refuse it up
        # front, naming the column (Opus re-check blocker A). Gapped data —
        # some NaN cells in a present column — stays tolerated (the
        # missing-bar convention, see ``bar_price``).
        broken_columns = [
            column
            for column in ("open", "high", "low", "close")
            if column not in frame.columns or bool(frame[column].isna().all())
        ]
        if broken_columns:
            raise ValueError(
                "OHLCV frame has no usable prices for required column(s) "
                f"(absent or entirely NaN): {', '.join(broken_columns)}"
            )
        self._resolve_two_sided_slippage(frame)
        if "timestamp" not in frame.columns:
            if isinstance(frame.index, pd.DatetimeIndex):
                frame = frame.reset_index().rename(columns={"index": "timestamp"})
            else:
                raise ValueError("DataFrame must include a timestamp column")

        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
        frame = frame.dropna(subset=["timestamp"]).reset_index(drop=True)

        # Indicator warmup gate. When
        # config.warmup_start is set, bars before start_date feed the
        # indicators only — no orders, no exits, no equity points.
        # A-M11: a warmup window without a parseable start_date must fail
        # loudly — silently trading the warmup bars (trade_from=None) is
        # worse than refusing the run.
        trade_from = None
        if str(getattr(self.config, "warmup_start", "") or "").strip():
            trade_from = pd.to_datetime(
                getattr(self.config, "start_date", ""), utc=True, errors="coerce"
            )
            if pd.isna(trade_from):
                raise ValueError(
                    "warmup_start is set but start_date "
                    f"({getattr(self.config, 'start_date', '')!r}) is empty or "
                    "unparseable — the warmup gate cannot derive trade_from"
                )
        # #748: tell the strategy, so its own position state ignores warm-up
        # bars. None (no attr) means no restriction.
        if trade_from is None:
            frame.attrs.pop(TRADING_START_ATTR, None)
        else:
            frame.attrs[TRADING_START_ATTR] = trade_from.isoformat()

        signal_output = self._call_strategy(strategy_fn, frame)
        entries, exits, indicators, drawings = self._normalize_strategy_output(signal_output, frame)
        self._refuse_dead_signal_keys(indicators if isinstance(indicators, dict) else {})
        self._indicator_series = self._build_indicator_series(indicators, frame)
        self.drawings = drawings

        total_bars = len(frame)
        progress_span = max(0.0, self._progress_end - self._progress_start)
        # Avoid noisy per-bar callbacks: at most once per 2% and at least every 1000 bars.
        by_percent = max(1, total_bars // 50)
        step_bars = max(1000, by_percent)
        next_emit = 0

        # Perf: one boxed Timestamp list instead of a second frame.iloc[i + 1]
        # row construction per bar (same Timestamp objects row["timestamp"] yields).
        timestamps = list(frame["timestamp"])
        entries_arr = entries.to_numpy(dtype=bool)
        exits_arr = exits.to_numpy(dtype=bool)

        # #748 safety net: the loop below skips warm-up bars, so an entry there
        # never becomes an order. Say so once.
        if trade_from is not None:
            warmup_mask = (frame["timestamp"] < trade_from).to_numpy()
            self._warmup_entries_dropped = int(entries_arr[warmup_mask].sum())
            if self._warmup_entries_dropped:
                logger.warning(
                    "%s: dropped %d entry signal(s) on warm-up bars before the "
                    "trading start %s. A strategy with its own position state "
                    "must skip those bars (shared.trading_start).",
                    self.symbol,
                    self._warmup_entries_dropped,
                    trade_from.isoformat(),
                )

        self._bar_row_source = (
            None if self._eager_signal_rows else self._build_bar_row_source(frame)
        )
        bar_rows = self._bar_row_source

        quiet_bars = self._build_quiet_bars(frame, entries_arr | exits_arr, trade_from)

        i = -1
        while (i := i + 1) < total_bars:
            if quiet_bars is not None and not self.pending_orders and not self._pending_signal_exit:
                # The last bar and every progress bar run through the loop.
                end = quiet_bars.stretch_end(
                    i, min(next_emit, total_bars - 1), self.positions
                )
                if end > i:
                    self._pass_quiet_bars(quiet_bars, i, end)
                    i = end
            row: Any = frame.iloc[i] if bar_rows is None else bar_rows.row(i)
            if trade_from is not None and pd.to_datetime(
                row["timestamp"], utc=True
            ) < trade_from:
                continue  # warmup bar: indicators only, no trading
            if i + 1 == total_bars:
                next_time = self._nominal_next_time(timestamps, i)
            elif self._eager_signal_rows:
                next_time = frame.iloc[i + 1]["timestamp"]
            else:
                next_time = timestamps[i + 1]
            self._check_stops(row, i, next_time)
            # The parked signal exit (if any) was consumed at this bar's open.
            self._pending_signal_exit = False
            self._fill_pending_orders(row, i, next_time)
            # A-H1: the fill bar itself can trade through the fresh stop/TP.
            # Positions opened above fill at this bar's open and were never
            # stop-checked on it (the pre-fill _check_stops only saw older
            # positions). Re-run the check scoped to just-opened positions so
            # fill-bar breakouts exit on the fill bar instead of leaking a
            # full extra bar of phantom exposure.
            # D4 (A-M1): this scoped re-check reuses _check_stops detection
            # + pricing, so fill-bar exits follow the same convention with no
            # special case here.
            self._check_stops(row, i, next_time, only_entry_index=i)
            # #431: observe this bar's mark-to-market AFTER its fills and
            # the fill-bar stop check but BEFORE new entries are decided —
            # live's fills happen before the poll that trips the breaker,
            # so a resting order that triggers on the trip bar FILLS (the
            # just-filled positions are inside the close mark) and only
            # orders still resting are cancelled. Observing before the
            # fills was look-ahead: the bar's close vetoed a fill that
            # happened earlier in the same bar.
            self._observe_loss_breaker_mark(row, i)

            if self._eager_signal_rows:
                entry_fired = bool(entries.iloc[i])
                exit_fired = bool(exits.iloc[i])
            else:
                entry_fired = entries_arr[i]
                exit_fired = exits_arr[i]

            if self._eager_signal_rows or entry_fired or exit_fired:
                # F20: overlay the signal values onto the OHLCV row ELEMENT-WISE
                # (aligned by label). The previous ``pd.concat([row, signal_row])``
                # stacked the two Series vertically, producing a row of length
                # len(row) + len(signal_row) with duplicated labels — OHLCV lookups
                # became ambiguous and colliding signal names ("close", "high", …)
                # silently corrupted or crashed entry extraction.
                # Perf: the merged row is only consumed by order creation and
                # by the exit branch's exit_order_type/exit_price lookup, so it
                # is built lazily on signal bars only (combine_first is pure —
                # no observable difference from building it on every bar, ~85%
                # of the old per-bar cost).
                merged_row = None if bar_rows is None else bar_rows.signal_row(i)
                if merged_row is None:
                    signal_row = (
                        self._signals_frame.iloc[i]
                        if self._signals_frame is not None
                        else pd.Series()
                    )
                    merged_row = row.combine_first(signal_row)

            if entry_fired:
                direction = self._resolve_direction(merged_row)
                self._create_order(merged_row, i, direction)

            if exit_fired:
                exit_order_type = merged_row.get("exit_order_type")
                if self._signal_exit_next_open and normalize_exit_order_type(
                    exit_order_type
                ) != EXIT_ORDER_TYPE_LEVEL:
                    # Market signal exit: fills at the NEXT bar's open (see
                    # _check_stops). An explicit exit_order_type="level" is a
                    # resting-price order, not a market exit - it keeps the
                    # signal-bar level fill (#243/#339). On the last bar there
                    # is no next bar: the end-of-data close below takes the
                    # position and flags the trade.
                    self._pending_signal_exit = True
                else:
                    self._close_position(
                        row,
                        i,
                        reason="signal",
                        exit_order_type=exit_order_type,
                        exit_price=merged_row.get("exit_price"),
                    )
                # #528: an exits signal also retires pending entries that
                # were already resting — a stop/limit order left behind
                # would open a position the strategy just exited.
                self._cancel_resting_pending_entries(before_index=i)

            self._update_equity(row, i)

            if i >= next_emit or i == total_bars - 1:
                completed = i + 1
                bar_percent = int((completed / total_bars) * 100)
                mapped = self._progress_start + progress_span * (completed / total_bars)
                self._emit_progress(
                    mapped,
                    f"Running strategy: {completed}/{total_bars} bars ({bar_percent}%)",
                )
                next_emit = i + step_bars

        # #525: pending entries still resting at end of data expire with the
        # run — count them so the stats show every order's fate. MARKET
        # orders are not pending entries, but one created on the final bar(s)
        # has no next open to fill at: log the drop instead of silently
        # discarding it.
        if self.pending_orders:
            self._pending_entry_stats["expired"] += sum(
                1 for order in self.pending_orders if is_pending_entry(order)
            )
            unfilled_market = [
                order
                for order in self.pending_orders
                if order.order_type == OrderType.MARKET
            ]
            if unfilled_market:
                logger.warning(
                    "End of data: %d MARKET order(s) never filled (created on "
                    "the final bar(s)) and are dropped: %s",
                    len(unfilled_market),
                    [
                        f"{order.symbol} {order.direction} @ {order.created_time}"
                        for order in unfilled_market
                    ],
                )
            self.pending_orders.clear()

        if self.positions:
            last_row = frame.iloc[-1]
            if self._pending_signal_exit:
                # A signal exit on the last bar cannot fill at a next open that
                # does not exist. Documented behaviour: the forced end-of-data
                # close (at the last close) takes the position and the trade is
                # flagged so the deferred signal stays auditable.
                for position in self.positions:
                    position.meta["signal_exit_deferred_to_end_of_data"] = True
            self._close_position(last_row, total_bars - 1, reason="end_of_data")
            self._update_equity(last_row, total_bars - 1)

        self._log_rejected_signals()
        return self._build_result()
