"""
Engine Adapter Interface — abstract base for all backtest engines.

Every engine (native, LEAN, PyneCore, etc.) implements this interface
so the Runner CLI can invoke any of them uniformly.
"""

from __future__ import annotations

import ast
import math
import warnings
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from runner.engines import contract
from runner.engines.rules import BacktestRuleSet
from shared.logging import get_logger
from shared.models import VALID_TIMEFRAMES, BacktestResult
from shared.strategy_registry import (
    load_strategy_meta_strict,
    read_strategy_source,
    strategy_meta_from_source,
)

logger = get_logger("runner.engines.base")

#: Deprecated alias of :attr:`BacktestConfig.max_position_exposure_pct`.
#: Kept so old invocations keep working during the Cleanup 16-E migration.
LEGACY_MAX_POSITION_PCT = "max_position_pct"


def resolve_legacy_max_position_kwarg(
    max_position_exposure_pct: float | None, max_position_pct: float | None, *, caller: str
) -> float | None:
    """Fold the deprecated ``max_position_pct`` keyword into the canonical one.

    Cleanup 16-E keeps old invocations working: the deprecated spelling maps
    onto :attr:`BacktestConfig.max_position_exposure_pct` with identical
    per-position semantics, emitting a ``DeprecationWarning``. Passing both
    spellings at once is rejected.
    """
    if max_position_pct is None:
        return max_position_exposure_pct
    if max_position_exposure_pct is not None:
        raise ValueError(
            "Pass either max_position_exposure_pct or its deprecated alias "
            "max_position_pct, not both."
        )
    warnings.warn(
        f"{caller}(max_position_pct=...) is deprecated; use "
        "max_position_exposure_pct. The alias will be removed in a future "
        "release.",
        DeprecationWarning,
        stacklevel=3,
    )
    return max_position_pct

VALID_RESOLUTIONS = (
    "main_timeframe",
    "open_close",
    "1-lower",
    "s1",
    "1m",
    "5m",
    "15m",
    "30m",
    "1h",
    "4h",
    "1d",
    "1w",
    "tick",
)

ProgressCallback = Callable[[float, str], None]

#: Engines frozen by the engine-consolidation decision (#318,
#: ``docs/adr/0002-native-single-strategy-engine.md``): bug fixes only, no new
#: features, while phase M ports the still-needed behaviour into ``native``.
#: ``lean`` covers the LEAN *run* path only — ``LeanAdapter.import_result``
#: and the QC/LEAN importers stay supported as oracles.
FROZEN_ENGINES: dict[str, str] = {
    "pynecore": "scheduled for deletion in phase L of the #318 consolidation",
    "lean": (
        "the LEAN run path is frozen; LEAN becomes import-only "
        "(LeanAdapter.import_result stays supported)"
    ),
}


def warn_if_engine_frozen(name: str, *, stacklevel: int = 2) -> None:
    """Emit a ``DeprecationWarning`` when ``name`` selects a frozen engine.

    No-op for ``native`` and for names outside :data:`FROZEN_ENGINES`.
    """
    reason = FROZEN_ENGINES.get(str(name or "").strip().lower())
    if reason is None:
        return
    warnings.warn(
        f"Backtest engine {name!r} is frozen: {reason}. Bug fixes only, no "
        "new features (issue #318; docs/adr/0002-native-single-strategy-engine.md).",
        DeprecationWarning,
        stacklevel=stacklevel,
    )


NATIVE_TRAILING_SL_PARAM = "use_trailing_sl"
_TRAILING_SL_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
_TRAILING_SL_FALSE_STRINGS = frozenset({"", "0", "false", "no", "off"})


def _trailing_sl_request(value: Any) -> str:
    """Classify a ``use_trailing_sl`` value as ``"true"``, ``"false"`` or ``"invalid"``.

    Only unambiguous booleans, ``None``, numeric 0/non-zero and the known
    true/false string tokens are accepted. Anything else — including strings
    like ``"maybe"`` that Python's ``bool()`` would silently coerce — is
    ``"invalid"`` so the caller can refuse it rather than guess.
    """
    if value is None or value is False:
        return "false"
    if value is True:
        return "true"
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRAILING_SL_TRUE_STRINGS:
            return "true"
        if token in _TRAILING_SL_FALSE_STRINGS:
            return "false"
        return "invalid"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return "invalid"
        return "true" if value != 0 else "false"
    return "invalid"


def _literal_default(node: ast.AST | None) -> Any:
    if node is None:
        return None
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def _generate_signals_defaults(tree: ast.AST) -> dict[str, ast.AST]:
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != "generate_signals":
            continue
        args = node.args
        positional = list(args.posonlyargs) + list(args.args)
        defaults: list[ast.AST | None] = [None] * (
            len(positional) - len(args.defaults)
        ) + list(args.defaults)
        found: dict[str, ast.AST] = {}
        for arg, default in zip(positional, defaults, strict=True):
            if default is not None:
                found[arg.arg] = default
        for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
            if default is not None:
                found[arg.arg] = default
        return found
    return {}


def strategy_parameter_default(strategy_path: str | Path, name: str) -> Any:
    """Return a literal ``generate_signals`` default without executing the file.

    Returns ``None`` when the parameter has no literal default; the adapter's
    imported-signature check remains the authority for non-literal defaults.
    """
    resolved = Path(strategy_path).resolve()
    source = read_strategy_source(resolved, resolved.parent)
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
        return None
    return _literal_default(_generate_signals_defaults(tree).get(name))


def native_parameter_errors(parameters: dict[str, Any] | None) -> list[str]:
    """Return errors for strategy parameters the native engine cannot model.

    Maintainer decision (2026-11-23): until the strategies are rebuilt, native
    must refuse ``use_trailing_sl=true`` rather than compute a fixed stop and
    call it a trailing stop. Values that are not an unambiguous boolean or a
    known true/false token are refused as invalid — never silently coerced.
    """
    parameters = parameters or {}
    state = _trailing_sl_request(parameters.get(NATIVE_TRAILING_SL_PARAM))
    if state == "true":
        return [
            "parameters.use_trailing_sl=true requests a trailing stop, but "
            "trailing stops are not modelled by the native engine; set "
            "use_trailing_sl=false or choose a path that models trailing stops"
        ]
    if state == "invalid":
        return [
            f"parameters.use_trailing_sl={parameters.get(NATIVE_TRAILING_SL_PARAM)!r} "
            "is not a recognised boolean or true/false token; use a boolean or "
            "one of 'true'/'1'/'yes'/'on' or 'false'/'0'/'no'/'off'"
        ]
    return []


class BacktestConfig(BaseModel):
    """Configuration passed to any engine adapter."""

    model_config = ConfigDict(frozen=False)

    strategy_name: str
    symbols: list[str] = Field(min_length=1)
    timeframe: str  # e.g. "1h", "5m", "1d"
    start_date: str  # "2021-01-01"
    end_date: str  # "2025-06-30"
    initial_capital: float = Field(100_000.0, gt=0)
    # Maximum loss per trade, as a fraction of equity (Cleanup 16-E Decision
    # Record: "risk_per_trade_pct means maximum loss per trade").
    risk_per_trade_pct: float | None = Field(None, ge=0.0, le=1.0)
    allow_fallback_stop: bool = True
    reject_missing_stop: bool = False
    require_explicit_column_roles: bool = False
    # Position-size semantics (Cleanup 16-E Decision Record): maximum notional
    # exposure of a single position as a fraction of equity (0.05 = 5%).
    # Not an aggregate-portfolio limit and not a loss budget — those are
    # ``max_total_exposure`` (RiskConfig) and ``risk_per_trade_pct``.
    # Values above 1 are leverage (#240): the broker maximum
    # (``max_leverage``, 1x when unset) bounds the notional at sizing time —
    # the native engine's MT5-style free-margin clamp (#347) — so the config
    # itself carries no upper bound.
    # Unset means "bounded by ``max_leverage``" on the native engine — the
    # maintainer-decided semantics (improvement-run N01 follow-up): every
    # strategy may take as much as it needs, even above 100% with leverage.
    # The frozen vectorbt/pynecore adapters resolve unset to
    # ``risk.config.DEFAULT_MAX_NOTIONAL_PER_TRADE`` (1.0) instead.
    max_position_exposure_pct: float | None = Field(None, gt=0.0)
    max_leverage: float | None = Field(None, gt=0.0)
    # Fixed-risk (``fixed_risk_amount``) sizing policy (#279). The fixed-risk
    # protocol routes through RiskEngine like the pct path; these fields opt
    # the aggregate open-risk ceiling and the concurrent-position limit back
    # in for that protocol only. ``None`` means UNCAPPED — the settled
    # parity-safe default: the MT5 EA the protocol mirrors applies neither
    # cap (parity-first per #262). Set a field to reproduce a reference
    # that does enforce it, or to tighten a fixed-risk run.
    fixed_risk_max_total_exposure: float | None = Field(None, gt=0.0, le=1.0)
    fixed_risk_max_positions: int | None = Field(None, ge=1)
    modeling_resolution: str = "main_timeframe"
    # Fill convention for signal-driven exits in bar engines. Owner decision
    # 2026-11-13 (supersedes D4 / A-M1 "Fill-zum-Trigger-Close"): a signal exit
    # produced on bar N fills at bar N+1's OPEN, exactly like market entries
    # ("next_open", default). A signal on the LAST bar has no next bar: the
    # position is closed by the end-of-data forced close at that bar's close and
    # the trade is flagged (meta["signal_exit_deferred_to_end_of_data"]).
    # "close" remains an explicit legacy opt-in that fills on the SIGNAL
    # bar itself (its close); the former "open" mode was removed (issue #153)
    # because an exit computed from bar N cannot fill at bar N's open without
    # lookahead — MT5 clock exits raise their signal one bar early instead.
    # Stop/take-profit fills are independent of
    # this switch: a level fills at the level, or at the bar's open when the
    # bar gaps through it.
    signal_exit_fill: str = "next_open"
    # Indicator warmup. When set (date
    # string), market data is loaded from this earlier date so indicators
    # needing history (e.g. daily ATR) are already warmed up at start_date.
    # No orders are created and no signal exits fire before start_date; the
    # equity curve starts at start_date. Empty (default) = legacy behavior.
    warmup_start: str = ""
    data_dir: str = ""
    data_source: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    # #431: configurable per-run rule set (``rules.broker_volume`` today —
    # live-parity minimum volume / lot step, or the legacy round-up). None
    # is the default and reproduces legacy behaviour exactly; only the
    # native engine applies rules so far.
    rules: BacktestRuleSet | None = None

    def __init__(self, **data: Any) -> None:
        # Fold the deprecated max_position_pct spelling through the same shared
        # resolver the batch entry points use (conflict check + warning).
        resolved = resolve_legacy_max_position_kwarg(
            data.get("max_position_exposure_pct"),
            data.get(LEGACY_MAX_POSITION_PCT),
            caller="BacktestConfig",
        )
        data.pop(LEGACY_MAX_POSITION_PCT, None)
        if resolved is not None or data.get("max_position_exposure_pct") is not None:
            data["max_position_exposure_pct"] = resolved
        super().__init__(**data)

    @property
    def max_position_pct(self) -> float | None:
        """Deprecated alias of :attr:`max_position_exposure_pct` (read-only)."""
        warnings.warn(
            "BacktestConfig.max_position_pct is deprecated; read "
            "max_position_exposure_pct instead. The alias will be removed in a "
            "future release.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.max_position_exposure_pct

    @field_validator(
        "initial_capital",
        "risk_per_trade_pct",
        "max_position_exposure_pct",
        "max_leverage",
        "fixed_risk_max_total_exposure",
        mode="before",
    )
    @classmethod
    def _validate_finite_numbers(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be numeric")
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{info.field_name} must be numeric") from exc
        if not math.isfinite(parsed):
            raise ValueError(f"{info.field_name} must be finite")
        return parsed

    @field_validator(
        "allow_fallback_stop",
        "reject_missing_stop",
        "require_explicit_column_roles",
        mode="before",
    )
    @classmethod
    def _validate_policy_flags(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("policy flags must be boolean")
        return value

    @field_validator("signal_exit_fill")
    @classmethod
    def _validate_signal_exit_fill(cls, v: str) -> str:
        # D4: the fill convention switch is load-bearing across all three
        # bar engines — a typo ("clos", "OPEN ") silently fell through to
        # close-fill everywhere (every reader tests `== "open"`). Normalize
        # case/whitespace so "Close"/"OPEN" keep working, reject the rest.
        # Issue #153: the lookahead-prone "open" mode is removed; the shared
        # gate raises a migration message for it.
        return contract.normalize_signal_exit_fill(v)

    @field_validator("timeframe")
    @classmethod
    def _validate_timeframe(cls, v: str) -> str:
        if v not in VALID_TIMEFRAMES:
            raise ValueError(f"Invalid timeframe '{v}', must be one of {VALID_TIMEFRAMES}")
        return v

    @field_validator("modeling_resolution")
    @classmethod
    def _validate_resolution(cls, v: str) -> str:
        # Conformance (Cleanup 16-A, F8): the shared intrabar-spelling table in
        # contract.py is the single authority on what a spelling means. Alias
        # spellings it resolves to a concrete timeframe ("m1" → "1m") are
        # accepted and canonicalized HERE so no adapter can ever receive a
        # spelling it might interpret differently; the documented values
        # (main_timeframe, open_close, 1-lower, named granularities) pass
        # through unchanged.
        if v in VALID_RESOLUTIONS:
            return v
        normalized = contract.normalize_intrabar_resolution(v)
        if normalized in VALID_TIMEFRAMES:
            return normalized
        raise ValueError(
            f"Invalid modeling_resolution '{v}', must be one of {VALID_RESOLUTIONS}"
        )


def resolve_strategy_parameters(
    strategy_path: str | Path,
    overrides: dict[str, Any] | None,
    *,
    source_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Merge STRATEGY_META.parameters defaults with explicit overrides.

    Pass ``source_bytes`` (``approval_gate.strategy_source_bytes``) once the
    strategy is loaded: the defaults then belong to the code that was checked,
    whatever happened to the file since. Without it the file is read.
    """
    resolved = Path(strategy_path).resolve()
    try:
        # The run already trusts this explicit path (it is about to be imported
        # by load_strategy_module), so the strict loader's containment check is
        # satisfied vacuously by pinning it to the file's own directory — the
        # same convention read_strategy_source documents. Metadata that cannot
        # be loaded is a hard failure: running on overrides alone would
        # silently drop every STRATEGY_META.parameters default.
        meta = (
            load_strategy_meta_strict(resolved, resolved.parent)
            if source_bytes is None
            else strategy_meta_from_source(source_bytes, resolved)
        )
    except ValueError:
        # Already names the strategy path and the cause; wrapping it again
        # would only duplicate both ("cannot resolve ...: cannot load ...").
        raise
    except Exception as exc:  # except-kind: propagate - re-raised as a named strategy error
        raise ValueError(
            f"cannot resolve strategy parameters for {resolved}: {exc}"
        ) from exc

    defaults = meta.get("parameters", {}) if isinstance(meta, dict) else {}
    if not isinstance(defaults, dict):
        defaults = {}

    merged = dict(defaults)
    merged.update(overrides or {})
    return merged


def native_strategy_parameter_errors(
    strategy_path: str | Path,
    parameters: dict[str, Any] | None,
) -> list[str]:
    """Native parameter errors for a strategy path plus explicit parameters.

    Merges ``STRATEGY_META.parameters`` defaults and a literal
    ``generate_signals`` default so callers can fail before queueing work or
    downloading market data. Non-literal signature defaults remain the native
    adapter's imported-signature check.
    """
    effective = dict(resolve_strategy_parameters(strategy_path, parameters))
    if NATIVE_TRAILING_SL_PARAM not in effective:
        default = strategy_parameter_default(strategy_path, NATIVE_TRAILING_SL_PARAM)
        if default is not None:
            effective[NATIVE_TRAILING_SL_PARAM] = default
    return native_parameter_errors(effective)


class EngineAdapter(ABC):
    """Abstract base class for backtest engine adapters."""

    #: Whether the adapter applies ``BacktestConfig.rules`` (#431).
    #: Only the native engine does today; ``build_backtest_config`` refuses
    #: a ruled request on an engine that cannot honour it, so a declared
    #: broker rule can never be silently ignored into wrong results.
    supports_rules: bool = False
    #: The ``BacktestRuleSet`` field names this adapter actually implements
    #: (#431). ``build_backtest_config`` refuses a rule set carrying a
    #: configured rule outside this set — a sibling rule (``loss_breaker``
    #: today, others later) must fail loudly on engines that do not apply it
    #: rather than pass the coarse ``supports_rules`` gate untouched.
    supported_rule_names: frozenset[str] = frozenset()

    @property
    @abstractmethod
    def name(self) -> str:
        """Short engine identifier, e.g. 'native', 'lean'."""
        ...

    @abstractmethod
    def run(
        self,
        config: BacktestConfig,
        strategy_path: str,
        progress_callback: ProgressCallback | None = None,
    ) -> BacktestResult:
        """
        Execute a backtest and return the result in universal format.

        Args:
            config: Backtest parameters (symbols, dates, capital, etc.)
            strategy_path: Path to the strategy file/module
            progress_callback: Optional callback receiving (percent, message)

        Returns:
            BacktestResult with trades, meta, and optional equity curve
        """
        ...

    def validate_config(self, config: BacktestConfig) -> list[str]:
        """
        Optional validation. Returns list of error messages (empty = valid).
        Default implementation checks basic fields.
        """
        errors = []
        if not config.symbols:
            errors.append("No symbols specified")
        if not config.timeframe:
            errors.append("No timeframe specified")
        # start/end dates are now optional — auto-detected from data if missing
        return errors
