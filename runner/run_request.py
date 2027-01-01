"""One definition of "run request -> engine + ``BacktestConfig``" (#556).

Every platform backtest entry point — ``runner.job.run_job``,
``runner.cli cmd_run``, the grid/matrix/walk-forward/optimizer cell runners —
used to hand-assemble a ``BacktestConfig`` inline, which is how the same
knob came to mean different things in different places. This module is the
single builder they all share; ``run_job`` builds its config through it too,
so the spec path and every legacy path resolve identical engine configs for
identical inputs.

``EngineRunRequest`` is deliberately a flat bag of already-resolved values:
parameter resolution (``resolve_strategy_parameters`` plus the declared
cost model) stays with each caller because the merge order differs (the CLI
lays fee/slippage params over strategy defaults; a job spec does the same
through ``runner.job._engine_parameters``). What is shared is everything
downstream of that: engine selection, the ``signal_exit_fill`` default, and
the ``BacktestConfig`` field mapping.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from runner.engines.base import BacktestConfig, EngineAdapter
from runner.engines.contract import normalize_signal_exit_fill
from runner.engines.registry import get_engine
from runner.engines.rules import (
    BacktestRuleSet,
    coerce_rule_set,
    configured_rule_names,
)


@dataclass(frozen=True)
class EngineRunRequest:
    """Everything needed to build one engine ``BacktestConfig``.

    ``modeling_resolution`` defaults to the ``BacktestConfig`` default
    (``"main_timeframe"``) so callers that historically omitted the field —
    ``runner.grid_tester`` and ``runner.backtest_matrix`` — keep their exact
    semantics when they adopt the builder. ``signal_exit_fill=None`` means
    "the engine's declared default" — resolved from the adapter's
    ``default_signal_exit_fill`` declaration; an adapter that declares none
    is refused instead of silently inheriting the native engine's
    ``next_open`` (#318 pre-mortem).
    """

    engine_name: str = "native"
    #: ``BacktestConfig.strategy_name`` — the display/meta name, which is NOT
    #: always the same string as the strategy file path handed to
    #: ``engine.run`` (slug vs file stem vs ``--name`` override).
    strategy_name: str = ""
    symbols: tuple[str, ...] = ()
    timeframe: str = ""
    start_date: str = ""
    end_date: str = ""
    initial_capital: float = 100_000.0
    risk_per_trade_pct: float | None = None
    max_position_exposure_pct: float | None = None
    max_leverage: float | None = None
    modeling_resolution: str = "main_timeframe"
    signal_exit_fill: str | None = None
    allow_fallback_stop: bool = True
    reject_missing_stop: bool = False
    require_explicit_column_roles: bool = False
    fixed_risk_max_total_exposure: float | None = None
    fixed_risk_max_positions: int | None = None
    warmup_start: str = ""
    data_dir: str = ""
    data_source: str = ""
    parameters: Mapping[str, Any] = field(default_factory=dict)
    #: #431 rule set (``rules.broker_volume`` today). ``None`` is the
    #: default and reproduces legacy behaviour exactly; a plain mapping is
    #: validated into :class:`BacktestRuleSet` like ``BacktestConfig`` does.
    rules: BacktestRuleSet | Mapping[str, Any] | None = None
    #: ``BacktestConfig.keep_indicators``: return the indicator series too.
    keep_indicators: bool = False


def check_engine_applies_rules(
    engine: EngineAdapter,
    rules: BacktestRuleSet | Mapping[str, Any] | None,
    *,
    engine_label: str = "",
) -> None:
    """Raise ``ValueError`` unless ``engine`` applies every configured rule.

    #431: a declared rule set must never be silently ignored — an engine that
    cannot apply it would book results the run did not ask for. Only the
    native engine supports rules today. :func:`build_backtest_config` calls
    this for every config; the grid, matrix and walk-forward entry points
    call it up front too, so an unsupported engine refuses the whole run
    instead of failing every cell.
    """
    configured_rules = configured_rule_names(rules)
    if not configured_rules:
        return
    label = engine_label or str(getattr(engine, "name", "") or "")
    if not getattr(engine, "supports_rules", False):
        raise ValueError(
            f"engine {label!r} does not apply backtest rules "
            f"({', '.join(sorted(configured_rules))}); only 'native' does"
        )
    # The coarse flag alone is not enough: ``BacktestRuleSet`` grows sibling
    # rules (``loss_breaker`` today, drawdown and others later) before every
    # engine implements them, and a configured-but-unimplemented rule would
    # pass the gate above while touching no sizing or exit path. Each
    # configured rule must be one the engine declares it applies.
    unsupported = configured_rules - set(getattr(engine, "supported_rule_names", ()))
    if unsupported:
        raise ValueError(
            f"engine {label!r} does not implement backtest rule(s) "
            f"{', '.join(sorted(unsupported))} — refusing a run whose "
            "declared rules would be silently ignored"
        )


def build_backtest_config(
    request: EngineRunRequest, *, engine: EngineAdapter | None = None
) -> BacktestConfig:
    """Build the ``BacktestConfig`` for ``request``.

    ``engine`` may be supplied when the caller already resolved it (the grid
    and walk-forward runners hold the adapter); otherwise it is looked up by
    ``request.engine_name``.
    """
    if engine is None:
        engine = get_engine(request.engine_name)
    # The adapter's declared name labels the run in refusals and persisted
    # meta; test doubles and exotic adapters may not expose ``.name``, so
    # fall back to the requested engine name — the same
    # ``getattr(engine, "name", "")`` tolerance the grid/matrix cell runners
    # had inline.
    engine_label = str(getattr(engine, "name", "") or request.engine_name or "")
    rules = coerce_rule_set(request.rules)
    check_engine_applies_rules(engine, rules, engine_label=engine_label)
    if request.signal_exit_fill is None:
        # Resolve the declaration from the concrete adapter's OWN class
        # body, not ``getattr``: attribute lookup would also see a value a
        # subclass inherits from its parent adapter (a ``NativeAdapter``
        # subclass silently picking up ``next_open`` for fills it never
        # simulated). Each adapter must state its own fill semantics —
        # inheriting the declaration is refused like declaring none.
        declared = type(engine).__dict__.get("default_signal_exit_fill")
        if declared is None:
            # #318/pre-mortem: the per-engine resolver is gone; a fill
            # default is an adapter-declared property now. Refusing a
            # ``None`` request for an adapter that declares none keeps a
            # future engine from silently inheriting the native engine's
            # ``next_open`` — it would persist fill meta for fills the
            # adapter never simulated.
            raise ValueError(
                f"engine {engine_label!r} must declare "
                "default_signal_exit_fill or an explicit signal_exit_fill — "
                "'next_open' is the native engine's default, not a portable "
                "one"
            )
        signal_exit_fill = normalize_signal_exit_fill(str(declared))
    else:
        # Only ``None`` means "the engine's declared default": a blank or
        # non-string value must fail loudly (the optimizer's snapshot guard
        # does the same), not silently resolve to the default (#566).
        signal_exit_fill = normalize_signal_exit_fill(request.signal_exit_fill)
    if len(request.symbols) > 1 and (
        request.fixed_risk_max_total_exposure is not None
        or request.fixed_risk_max_positions is not None
    ):
        # #556 maintainer decision: a multi-symbol run — ``runner.cli run
        # --symbols A B`` or a ``symbols_mode: together`` job — gives every
        # symbol its own ``RiskEngine`` (the native engine instantiates one
        # per symbol), and the shared-equity replay re-scales quantities
        # without re-imposing an aggregate cap, so a declared fixed-risk
        # ceiling would bind per symbol, never to the basket. ``JobSpec``
        # refuses the same combination at spec validation; this seam refuses
        # it for every other caller (defence in depth).
        raise ValueError(
            "fixed_risk_max_total_exposure/fixed_risk_max_positions cannot "
            "be set on a multi-symbol run: each symbol is sized by its own "
            "RiskEngine, and the shared-equity replay re-scales "
            "quantities without re-imposing an aggregate cap — the declared "
            "ceiling would apply per symbol, not to the basket. Run one "
            "symbol per backtest or drop the fixed-risk caps until an "
            "account-level cap exists (#556)."
        )
    return BacktestConfig(
        strategy_name=request.strategy_name,
        symbols=list(request.symbols),
        timeframe=request.timeframe,
        start_date=request.start_date,
        end_date=request.end_date,
        initial_capital=request.initial_capital,
        risk_per_trade_pct=request.risk_per_trade_pct,
        max_position_exposure_pct=request.max_position_exposure_pct,
        max_leverage=request.max_leverage,
        modeling_resolution=request.modeling_resolution,
        signal_exit_fill=signal_exit_fill,
        allow_fallback_stop=request.allow_fallback_stop,
        reject_missing_stop=request.reject_missing_stop,
        require_explicit_column_roles=request.require_explicit_column_roles,
        fixed_risk_max_total_exposure=request.fixed_risk_max_total_exposure,
        fixed_risk_max_positions=request.fixed_risk_max_positions,
        warmup_start=request.warmup_start,
        data_dir=request.data_dir,
        data_source=request.data_source,
        parameters=dict(request.parameters),
        rules=rules,
        keep_indicators=request.keep_indicators,
    )


def build_engine_run(
    request: EngineRunRequest,
) -> tuple[EngineAdapter, BacktestConfig]:
    """Resolve the engine adapter and build its ``BacktestConfig``."""
    engine = get_engine(request.engine_name)
    return engine, build_backtest_config(request, engine=engine)
