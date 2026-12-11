"""Configurable backtest rule sets (#431).

A ``rules`` section on the run/job spec declares extra venue/broker rules a
backtest applies on top of ordinary sizing, chosen per run — live parity is
one such rule set, and prop-firm rule sets (daily loss, max drawdown,
minimum-volume grids) are meant to land here later. With no ``rules`` the
engines behave exactly as before: the section is strictly opt-in.

``broker_volume`` is the first rule. It mirrors what the live path does
with a broker volume grid (``live_runner.ctrader_adapter``'s
``_resolve_order_volume`` floors the risk-sized volume onto the symbol's
step grid and REFUSES an entry whose volume is below the broker minimum
instead of upsizing it):

- ``mode: "refuse"`` — live parity. A risk-sized volume that floors below
  the resolved minimum produces no trade and is counted on
  ``result.stats["broker_volume_refusals"]``.
- ``mode: "round_up"`` — the legacy backtest behaviour: a sub-minimum size
  is raised to the minimum (today's ``max(shares, min_lot)``), never
  refused for being small. On the pct-sizing path — which had no minimum
  before — it is a new floor, not a replay of that path's prior
  behaviour.

``min_volume``/``volume_step`` are optional overrides in the engine's
sizing unit (the same unit the ``min_lot``/``lot_step`` strategy
parameters use). Each resolves independently: rule override ->
symbol-typical instrument spec -> strategy ``min_lot``/``lot_step``
parameter -> unresolved. A rule that resolves to no minimum AND no step —
or only one of the two — is a config error, not a silent no-op: live
always has the pair, and a minimum without a step could book off-grid
sizes live would floor.

The instrument spec table is deliberately tiny and MT5-verified only —
values reverse-engineered from the Dukascopy-demo MT5 tester specs in
``scripts/regenerate_mt5_parity_artifacts.py`` (``MT5_MIN_LOTS`` /
``MT5_LOT_STEPS``). There is NO asset-class fallback: an unverified
"typical" grid would fake live parity on exactly the runs the rule
exists to check, so every other symbol must carry explicit
``min_volume``/``volume_step`` overrides (or strategy ``min_lot`` /
``lot_step`` parameters, which are the strategy's own declared grid).

The spec table is also LOT-denominated only: its values are lots under
the MT5 tick convention, which is the engine's sizing unit only on the
fixed-risk branch whose declared ``tick_value``/``tick_size`` pair
produces ``tick_value / tick_size == units_per_lot`` (the contract size
in sizing units — ``100000`` for EURUSD, ``1.0`` for the index CFDs).
The pct path — and any run on the quantity-units bridge
(``tick_size == tick_value == point``, ``tools/mt5_ci/contract_specs``)
— sizes in base units, where a 0.01-lot minimum would enforce nothing
while claiming live parity. The engine therefore consults the table only
for lot-denominated runs; every other run must carry explicit overrides
or strategy lot parameters. On a lot-denominated run the pct-sizing path
still applies the rule, with the grid converted to base units by the
same ``tick_value / tick_size`` factor.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field

from shared.loss_breaker import (
    DEFAULT_DAILY_LOSS_FRACTION,
    DEFAULT_MAX_DRAWDOWN_FRACTION,
    LossBreakerLimits,
    strict_bool,
    strict_fraction,
)

BrokerVolumeMode = Literal["refuse", "round_up"]


class BrokerVolumeRule(BaseModel):
    """The ``rules.broker_volume`` block of a run/job spec."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: ``"refuse"`` is live parity (sub-minimum volume -> no trade, counted);
    #: ``"round_up"`` raises any sub-minimum size to the minimum on every
    #: sizing path (on the pct path that is a new floor, not a replay).
    mode: BrokerVolumeMode = "refuse"
    #: Broker minimum submittable volume, engine sizing units. ``None``
    #: resolves from the symbol-typical spec, then the strategy's
    #: ``min_lot`` parameter.
    min_volume: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    #: Broker volume increment, engine sizing units. Floored with the
    #: shared ``shared.lot_grid.floor_qty_to_step`` — the same
    #: floor-then-check logic live applies (live floors broker volume
    #: units with its own ``_floor_to_volume_step``; the parity is the
    #: rule, not the function). ``None`` resolves like ``min_volume``.
    volume_step: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class LossBreakerRule(BaseModel):
    """The ``rules.loss_breaker`` block of a run/job spec (#431).

    Live parity with ``live_runner/loss_breaker.py``: the engine observes
    its mark-to-market equity once per bar (the same equity the equity
    curve reports — realized P&L plus unrealized, fees included) and
    applies the shared ``shared.loss_breaker`` state machine:

    - ``daily_loss_fraction`` — equity down this fraction of the
      start-of-day equity. "Start of day" is the last equity observed
      before the UTC day boundary; the first observation of the new day
      re-bases to it and clears the daily latch (live default 0.05).
    - ``max_drawdown_fraction`` — equity down this fraction from the peak
      equity ever observed. The latch never resets inside a run — live
      clears it only via the operator ``reset-drawdown`` command, which a
      backtest has no equivalent of (live default 0.20).
    - A breach refuses NEW entries only — exits are never blocked. On a
      NEW latch every working pending entry order still resting is
      cancelled (live now cancels resting pending entries on a breaker
      trip and on PAUSED) while positions stay open. The observation
      runs AFTER the bar's fills
      and fill-bar stop check but BEFORE new entries are decided, so a
      resting order that triggered on the trip bar keeps its fill —
      live's fills likewise precede the poll that trips — and only what
      is still resting is dropped. Entries are gated on the breaker
      state observed through the CURRENT bar's post-fill mark-to-market
      — the entry bar's own close-marked equity is observed before its
      signal is processed, matching live's freshest-equity read at bar
      close. What stays approximate is intrabar: live polls inside the
      bar, so a loss that develops and recovers within one bar is never
      seen — the approximation can be lenient there.
    - ``flatten_on_trip`` is the prop-firm extension live does not have:
      on a NEW breach latch every open position is closed at that bar's
      close (``exit_reason="loss_breaker"``) and resting entry orders are
      cancelled. Default ``False`` keeps live semantics exactly.

    A bare multi-symbol ``TradeEngine`` is refused by its own
    ``_resolve_loss_breaker_rule``: without the adapter there is no
    shared-equity replay, and the engine would measure the breaker on its
    own equity curve against the full capital, which under-trips on a
    portfolio. ``NativeAdapter`` runs the account scope on that replay
    (#603). A ``JobSpec`` with ``symbols_mode: together`` is such a
    multi-symbol adapter run and gets the account scope; an expand-mode
    spec with more than one symbol is refused (its one-symbol jobs would
    each measure against the full capital and under-trip once combined
    into a portfolio).

    ``enabled: false`` observes but never refuses — the stats keys are
    still published so a ruled run always reports its counters.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    #: Fraction of start-of-day equity (live ``daily_loss_fraction``).
    #: The default is ``shared.loss_breaker.DEFAULT_DAILY_LOSS_FRACTION``
    #: — live's own default, not a restated copy of it.
    daily_loss_fraction: float = Field(
        default=DEFAULT_DAILY_LOSS_FRACTION, gt=0, le=1, allow_inf_nan=False
    )
    #: Fraction of peak equity (live ``max_drawdown_fraction``), default
    #: ``shared.loss_breaker.DEFAULT_MAX_DRAWDOWN_FRACTION``.
    max_drawdown_fraction: float = Field(
        default=DEFAULT_MAX_DRAWDOWN_FRACTION, gt=0, le=1, allow_inf_nan=False
    )
    #: Prop-firm option with no live equivalent: close all positions at
    #: the trip bar's close and cancel resting entry orders on a new
    #: breach latch. ``False`` = live semantics (entries blocked only).
    flatten_on_trip: bool = False


#: The ``LossBreakerRule`` fields ``resolve_loss_breaker_rule`` applies.
_LOSS_BREAKER_RESOLVED_FIELDS = frozenset(
    {"enabled", "daily_loss_fraction", "max_drawdown_fraction", "flatten_on_trip"}
)


def resolve_loss_breaker_rule(
    rule: LossBreakerRule,
) -> tuple[LossBreakerLimits, bool]:
    """Parse a configured ``loss_breaker`` rule into limits + flatten flag.

    The pydantic ``LossBreakerRule`` already bounds the fractions to
    (0, 1]; the values are re-parsed through ``shared.loss_breaker``'s
    strict parsers so a config that bypassed validation fails the same
    way live's env/config path does. ONE resolver for every scope that
    applies the rule — a single-symbol ``TradeEngine``'s own breaker and
    ``NativeAdapter``'s account scope on the shared-equity replay (#603)
    — so the two cannot drift on what the same config means.

    Every ``LossBreakerRule`` field must be consumed here: a knob added to
    the model but not wired into this resolver would be silently ignored by
    every scope, so an unconsumed field fails loudly instead.
    """
    unconsumed = set(type(rule).model_fields) - _LOSS_BREAKER_RESOLVED_FIELDS
    if unconsumed:
        raise ValueError(
            "rules.loss_breaker has fields resolve_loss_breaker_rule does not "
            f"apply: {sorted(unconsumed)} — wire them into every scope"
        )
    limits = LossBreakerLimits(
        enabled=strict_bool(
            rule.enabled,
            field_name="rules.loss_breaker.enabled",
        ),
        daily_loss_fraction=strict_fraction(
            rule.daily_loss_fraction,
            field_name="rules.loss_breaker.daily_loss_fraction",
        ),
        max_drawdown_fraction=strict_fraction(
            rule.max_drawdown_fraction,
            field_name="rules.loss_breaker.max_drawdown_fraction",
        ),
    )
    flatten = strict_bool(
        rule.flatten_on_trip,
        field_name="rules.loss_breaker.flatten_on_trip",
    )
    return limits, flatten


class BacktestRuleSet(BaseModel):
    """The ``rules`` section: named rule blocks a run applies.

    ``extra="forbid"`` so an unknown rule name fails loudly at spec load —
    a typo must never silently drop a rule the run meant to apply.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    broker_volume: BrokerVolumeRule | None = None
    loss_breaker: LossBreakerRule | None = None


#: The ``rules`` input shape every entry point accepts (grid, matrix,
#: walk-forward, ``EngineRunRequest``, ``cell_identity``): a validated rule
#: set, a plain mapping in the spec's ``rules`` shape, or ``None``.
RuleSetInput = BacktestRuleSet | Mapping[str, Any] | None


def coerce_rule_set(rules: RuleSetInput) -> BacktestRuleSet | None:
    """Validate a mapping into :class:`BacktestRuleSet`; pass a model/``None`` through.

    An unknown rule name or field fails here, like it does at spec load.
    """
    if isinstance(rules, Mapping):
        return BacktestRuleSet.model_validate(rules)
    return rules


def configured_rule_names(rules: RuleSetInput) -> frozenset[str]:
    """The rule blocks ``rules`` actually configures (non-``None`` fields)."""
    rule_set = coerce_rule_set(rules)
    if rule_set is None:
        return frozenset()
    return frozenset(
        name
        for name in type(rule_set).model_fields
        if getattr(rule_set, name) is not None
    )


def normalize_rule_set(rules: RuleSetInput) -> BacktestRuleSet | None:
    """The validated rule set, or ``None`` when it configures no rule.

    The entry points that grew a ``rules`` knob after #576 (grid, matrix,
    walk-forward, ``runner.cli``) normalise through here so an empty
    section (``{}``) is the same run as no section at all — byte-identical
    results, the same ``cell_identity`` and no ``rules`` key on the job spec.
    """
    rule_set = coerce_rule_set(rules)
    if rule_set is None:
        return None
    return rule_set if configured_rule_names(rule_set) else None


def canonical_rule_set(rules: RuleSetInput) -> dict[str, Any] | None:
    """A JSON-ready, defaults-resolved form of ``rules``, ``None`` when empty.

    Two spellings of the same rules (``{"broker_volume": {}}`` and
    ``{"broker_volume": {"mode": "refuse"}}``) canonicalise identically, so
    ``runner.grid_identity.cell_identity`` treats them as one run and the
    ``runner.cli run --rules`` child receives exactly what the parent
    validated.
    """
    rule_set = normalize_rule_set(rules)
    if rule_set is None:
        return None
    return {
        name: getattr(rule_set, name).model_dump(mode="json")
        for name in sorted(configured_rule_names(rule_set))
    }


#: ``--help`` text shared by every CLI that takes ``--rules``.
RULES_ARG_HELP = (
    "Backtest rule set (#431) as a JSON object, e.g. "
    '\'{"broker_volume": {"mode": "refuse"}}\' or \'{"loss_breaker": {}}\'. '
    "Default: no rules. See docs/backtest_job_spec.md 'Rule sets'."
)


def parse_rules_arg(raw: str | None) -> BacktestRuleSet | None:
    """Parse a ``--rules`` CLI value (a JSON object) into a rule set.

    Blank means "no rules". Anything that is not a JSON object, or that
    names an unknown rule/field, raises ``ValueError`` — a typo must never
    run the backtest rule-free.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--rules must be a JSON object: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("--rules must decode to a JSON object")
    return normalize_rule_set(BacktestRuleSet.model_validate(payload))


@dataclass(frozen=True)
class InstrumentVolumeSpec:
    """Symbol-typical broker volume grid, in LOTS (the MT5 tick convention).

    NOT broker-authoritative: live reads the broker's own symbol props
    (``live_runner`` ``SymbolScale``); these are MT5-verified typicals
    used only when a ``broker_volume`` rule does not override them, and
    only on runs whose sizing unit is lots — the engine suppresses the
    table everywhere else rather than enforce a lot grid on a
    base-unit quantity.

    ``units_per_lot`` is the symbol's contract size expressed through the
    tick convention: the ``tick_value / tick_size`` ratio a lot-denominated
    run must declare for the table to apply (``100000`` for EURUSD — one
    lot is 100k EUR — ``1.0`` for the index CFDs whose lot IS one unit).
    It is what lets the engine tell the MT5 lot convention apart from the
    quantity-units bridge (``tick_size == tick_value == point``, see
    ``tools/mt5_ci/contract_specs.py``), which declares the same keys but
    sizes in base units.
    """

    min_volume: float
    volume_step: float
    units_per_lot: float


#: Symbol-typical grids for the instruments whose specs are verified
#: against the MT5 tester (``MT5_MIN_LOTS``/``MT5_LOT_STEPS`` in
#: ``scripts/regenerate_mt5_parity_artifacts.py`` — Dukascopy-demo,
#: min == step on all three; ``units_per_lot`` mirrors
#: ``MT5_CONTRACT_SIZES``). Every other symbol fails closed: a
#: ``broker_volume`` rule on it must carry explicit overrides.
_INSTRUMENT_VOLUME_SPECS: dict[str, InstrumentVolumeSpec] = {
    "EURUSD": InstrumentVolumeSpec(
        min_volume=0.01, volume_step=0.01, units_per_lot=100_000.0
    ),
    "USATECH.IDX": InstrumentVolumeSpec(
        min_volume=1.0, volume_step=1.0, units_per_lot=1.0
    ),
    "USA500.IDX": InstrumentVolumeSpec(
        min_volume=1.0, volume_step=1.0, units_per_lot=1.0
    ),
}


def instrument_volume_spec(symbol: str) -> InstrumentVolumeSpec | None:
    """The MT5-verified volume grid for ``symbol``, or ``None``.

    Exact symbol match only — ``None`` means "no verified typical", and
    callers fail closed rather than guess a broker minimum.
    """
    key = str(symbol or "").strip().upper()
    return _INSTRUMENT_VOLUME_SPECS.get(key)


@dataclass(frozen=True)
class BrokerVolumeGrid:
    """The fully-resolved ``broker_volume`` rule for one engine run."""

    mode: BrokerVolumeMode
    min_volume: float
    volume_step: float
    #: Per-field provenance — ``"override"``, ``"spec"`` or
    #: ``"param:<name>"`` — recorded into ``result.meta.data["rules"]`` so
    #: two ruled runs' grids are comparable from the result alone (#431).
    sources: dict[str, str] = field(default_factory=dict)
