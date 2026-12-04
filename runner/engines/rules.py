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

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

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


class BacktestRuleSet(BaseModel):
    """The ``rules`` section: named rule blocks a run applies.

    ``extra="forbid"`` so an unknown rule name fails loudly at spec load —
    a typo must never silently drop a rule the run meant to apply.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    broker_volume: BrokerVolumeRule | None = None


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
