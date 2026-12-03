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
  refused for being small.

``min_volume``/``volume_step`` are optional overrides in the engine's
sizing unit (the same unit the ``min_lot``/``lot_step`` strategy
parameters use — lots under the MT5 tick convention). Each resolves
independently: rule override -> symbol-typical instrument spec ->
strategy ``min_lot``/``lot_step`` parameter -> unresolved. A rule that
resolves to no minimum AND no step — or only one of the two — is a
config error, not a silent no-op: live always has the pair, and a
minimum without a step could book off-grid sizes live would floor.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

BrokerVolumeMode = Literal["refuse", "round_up"]


class BrokerVolumeRule(BaseModel):
    """The ``rules.broker_volume`` block of a run/job spec."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: ``"refuse"`` is live parity (sub-minimum volume -> no trade, counted);
    #: ``"round_up"`` keeps the legacy raise-to-minimum behaviour.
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
    """Symbol-typical broker volume grid, in engine sizing units.

    NOT broker-authoritative: live reads the broker's own symbol props
    (``live_runner`` ``SymbolScale``); these are documented typicals used
    only when a ``broker_volume`` rule does not override them, so exotic
    instruments can always be pinned explicitly per run.
    """

    min_volume: float
    volume_step: float


#: Symbol-typical grids for the instruments the platform's backtests
#: actually trade. Values follow the MT5 parity tables
#: (``scripts/regenerate_mt5_parity_artifacts.py`` — Dukascopy-demo MT5
#: tester specs, in MT5 "lots" = the engine's sizing unit under the MT5
#: tick convention) where they exist; everything else falls back to the
#: per-asset-class typicals below.
_INSTRUMENT_VOLUME_SPECS: dict[str, InstrumentVolumeSpec] = {
    "EURUSD": InstrumentVolumeSpec(min_volume=0.01, volume_step=0.01),
    "NAS100": InstrumentVolumeSpec(min_volume=1.0, volume_step=1.0),
    "SP500": InstrumentVolumeSpec(min_volume=1.0, volume_step=1.0),
}

#: Asset-class typicals for symbols without an exact entry. Only classes
#: with a defensible retail-broker typical are listed: crypto and equity
#: grids vary too much per broker, so they stay unresolved and a
#: ``broker_volume`` rule on them must carry explicit overrides (the
#: engine fails closed otherwise).
_CLASS_VOLUME_SPECS: dict[str, InstrumentVolumeSpec] = {
    "forex": InstrumentVolumeSpec(min_volume=0.01, volume_step=0.01),
    "metals": InstrumentVolumeSpec(min_volume=0.01, volume_step=0.01),
    "indices": InstrumentVolumeSpec(min_volume=1.0, volume_step=1.0),
    "energy": InstrumentVolumeSpec(min_volume=0.01, volume_step=0.01),
    "commodity": InstrumentVolumeSpec(min_volume=0.01, volume_step=0.01),
}


def instrument_volume_spec(
    symbol: str, asset_class: str = ""
) -> InstrumentVolumeSpec | None:
    """The symbol-typical volume grid for ``symbol``, or ``None``.

    Exact symbol match first, then the manifest asset class. ``None``
    means "no typical known" — callers fail closed rather than guess a
    broker minimum.
    """
    key = str(symbol or "").strip().upper()
    spec = _INSTRUMENT_VOLUME_SPECS.get(key)
    if spec is not None:
        return spec
    return _CLASS_VOLUME_SPECS.get(str(asset_class or "").strip().lower())


@dataclass(frozen=True)
class BrokerVolumeGrid:
    """The fully-resolved ``broker_volume`` rule for one engine run."""

    mode: BrokerVolumeMode
    min_volume: float
    volume_step: float
