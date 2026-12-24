import asyncio
import math
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from live_runner.base_adapter import BaseLiveAdapter, LiveQuote
from live_runner.daemon import submit_order_with_risk
from risk.config import RiskConfig, coerce_setting_float
from risk.engine import RiskEngine
from risk.models import RiskDecision, SizedOrder, TradeSignal
from shared.models import LiveDeploymentConfig, LiveSignal

#: Every spelling a boolean level can arrive as — all ``float()``-readable
#: as ``1.0``/``0.0`` without the guard.
BOOLEAN_LEVEL_VALUES = [
    True,
    False,
    np.bool_(True),
    np.bool_(False),
    np.array(True),
    pd.array([True], dtype="boolean"),
]


@pytest.mark.parametrize(
    "field_name",
    ["max_risk_per_trade", "max_total_exposure"],
)
@pytest.mark.parametrize("value", [0.0, -0.01, 1.01, math.nan, math.inf])
def test_risk_config_rejects_exposure_outside_fraction_range(field_name, value):
    with pytest.raises(ValueError):
        RiskConfig(**{field_name: value})


@pytest.mark.parametrize("value", [0.0, -0.01, math.nan, math.inf])
def test_risk_config_rejects_non_positive_notional_cap(value):
    with pytest.raises(ValueError):
        RiskConfig(max_notional_per_trade=value)


@pytest.mark.parametrize("value", [0.2, 1.0, 1.01, 50.0])
def test_risk_config_accepts_notional_cap_above_one(value):
    """#240: max_notional_per_trade may exceed 1x — leverage up to the broker
    maximum. The broker bound is applied by each sizing path
    (``effective_max_notional_per_trade``), not by this validation."""
    config = RiskConfig(max_notional_per_trade=value)
    assert config.max_notional_per_trade == value


@pytest.mark.parametrize(
    "field_name",
    ["max_risk_per_trade", "max_total_exposure", "max_notional_per_trade"],
)
def test_risk_config_accepts_upper_fraction_boundary(field_name):
    config = RiskConfig(**{field_name: 1.0})
    assert getattr(config, field_name) == 1.0


@pytest.mark.parametrize(
    ("configured", "broker_max", "expected"),
    [
        (5.0, 3.0, 3.0),    # broker maximum binds below the configured cap
        (5.0, 50.0, 5.0),   # configured cap binds below the broker maximum
        (0.2, 50.0, 0.2),   # sub-1x configs are unchanged by a high broker max
        (5.0, None, 1.0),   # unknown broker maximum fails closed to 1x
        (0.2, None, 0.2),
        (5.0, math.nan, 1.0),
        (5.0, 0.0, 1.0),
        (5.0, -3.0, 1.0),
        (5.0, math.inf, 1.0),
        (5.0, "x", 1.0),
        (5.0, True, 1.0),
    ],
)
def test_effective_max_notional_per_trade(configured, broker_max, expected):
    from risk.config import effective_max_notional_per_trade

    assert effective_max_notional_per_trade(configured, broker_max) == pytest.approx(expected)


def _risk_decision(risk_percent: float) -> RiskDecision:
    return RiskDecision(
        signal_id="signal",
        accepted=True,
        quantity=1.0,
        risk_amount=1.0,
        risk_percent=risk_percent,
        risk_distance=1.0,
        stop_price_used=99.0,
        take_profit_used=None,
    )


@pytest.mark.parametrize("value", [-0.01, 1.01, math.nan, math.inf])
def test_risk_decision_rejects_non_fraction_risk_percent(value: float) -> None:
    with pytest.raises(ValueError, match="risk_percent must"):
        _risk_decision(value)


@pytest.mark.parametrize("value", [0.0, 1.0])
def test_risk_decision_accepts_fraction_boundaries(value: float) -> None:
    assert _risk_decision(value).risk_percent == value


def test_sized_order_rejects_non_fraction_risk_percent() -> None:
    signal = TradeSignal(
        action="buy",
        symbol="X",
        entry_price=100.0,
        stop_loss=99.0,
        take_profit=None,
        timeframe="1d",
        metadata={},
    )
    with pytest.raises(ValueError, match="risk_percent must be between 0 and 1"):
        SizedOrder(
            signal=signal,
            position_size=1.0,
            risk_amount=1.0,
            risk_percent=1.01,
            risk_reward_ratio=None,
        )


def test_calculate_position_size_normal_case():
    engine = RiskEngine(
        RiskConfig(
            max_risk_per_trade=0.01,
            max_total_exposure=0.05,
            max_positions=5,
            default_sl_atr_multiplier=2.0,
            max_notional_per_trade=0.2,
        )
    )
    signal = TradeSignal(
        action="buy",
        symbol="EURUSD",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit=104.0,
        timeframe="1h",
        metadata={"current_positions": 1},
    )

    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )

    assert sized.risk_percent == 0.01
    assert sized.risk_amount == 100.0
    # Notional cap: 50 shares * 100 = 5000 > 0.2 * 10000 -> capped at 20 shares.
    assert sized.position_size == 20.0  # explicit max_notional_per_trade=0.2
    assert sized.decision.metadata["capped_by_notional"] is True
    assert sized.risk_reward_ratio == 2.0
    assert sized.decision is not None
    assert sized.decision.accepted is True
    assert sized.decision.signal_id.startswith("legacy:EURUSD:1h:buy:")
    assert sized.decision.quantity == pytest.approx(20.0)
    assert sized.decision.risk_distance == pytest.approx(2.0)
    assert sized.decision.stop_price_used == pytest.approx(98.0)
    assert sized.decision.take_profit_used == pytest.approx(104.0)
    assert sized.decision.rejection_reason is None
    assert sized.decision.metadata["stop_source"] == "signal"


def _override_signal(**metadata) -> TradeSignal:
    return TradeSignal(
        action="buy",
        symbol="EURUSD",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit=None,
        timeframe="1h",
        metadata=metadata,
    )


def test_calculate_position_size_risk_amount_override_sizes_absolute_dollars():
    """#279: the override IS the per-trade risk — max_risk_per_trade does not
    apply, and the quantity derives from the declared amount, not the pct."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
        risk_amount_override=500.0,
    )

    # 500 / |100 - 98| = 250 units; the 1% pct target would have been 50.
    assert sized.position_size == pytest.approx(250.0)
    assert sized.risk_amount == pytest.approx(500.0)
    assert sized.risk_percent == pytest.approx(0.005)
    assert sized.decision.accepted is True


def test_calculate_position_size_risk_amount_override_clamps_to_exposure_budget():
    """The aggregate ceiling still binds: the override is clamped to the
    remaining exposure budget, like the pct path clamps risk_percent."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(),
        account_balance=100_000.0,
        pip_value=1.0,
        # 4% already used → only 1% (1,000) of risk budget remains.
        current_exposure=0.04,
        max_notional_per_trade=math.inf,
        risk_amount_override=5_000.0,
    )

    assert sized.risk_amount == pytest.approx(1_000.0)
    assert sized.position_size == pytest.approx(500.0)


def test_calculate_position_size_risk_amount_override_above_balance_saturates_percent():
    """#279: a declared amount larger than the balance is legitimate — only
    equity <= 0 raises (the margin/leverage clamp applies after sizing, and
    main sizes it too). ``risk_percent`` is a fraction of balance and the
    order model caps it at 1.0, so the reported figure saturates while
    ``risk_amount`` keeps the declared dollars exact and the size is
    unchanged."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(),
        account_balance=2_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
        risk_amount_override=3_000.0,
        max_total_exposure=math.inf,
    )

    # |100 - 98| = 2 → 3,000 / 2 = 1,500 units; the 1% pct target would be 20.
    assert sized.position_size == pytest.approx(1_500.0)
    assert sized.risk_amount == pytest.approx(3_000.0)
    assert sized.risk_percent == pytest.approx(1.0)
    assert sized.decision is not None
    assert sized.decision.risk_percent == pytest.approx(1.0)
    assert sized.decision.accepted is True


def test_calculate_position_size_risk_amount_override_rejects_at_exposure_limit():
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.05,
        max_notional_per_trade=math.inf,
        risk_amount_override=500.0,
    )

    assert sized.position_size == 0.0
    assert sized.decision.accepted is False
    assert sized.decision.rejection_reason == "max_total_exposure"


def test_calculate_position_size_risk_amount_override_respects_max_positions():
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=2)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(current_positions=2),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
        risk_amount_override=500.0,
    )

    assert sized.position_size == 0.0
    assert sized.decision.rejection_reason == "max_positions"


@pytest.mark.parametrize("value", [0.0, -1.0, math.nan, math.inf])
def test_calculate_position_size_risk_amount_override_rejects_bad_values(value):
    with pytest.raises(ValueError, match="risk_amount_override"):
        RiskEngine().calculate_position_size(
            signal=_override_signal(),
            account_balance=10_000.0,
            pip_value=1.0,
            current_exposure=0.0,
            risk_amount_override=value,
        )


def test_calculate_position_size_stop_distance_override_replaces_derived_distance():
    """#279: the strategy's explicit stop distance (e.g. ATR-based) sizes the
    position instead of |entry - stop_loss| — the MT5-parity protocol."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
        risk_amount_override=500.0,
        stop_distance_override=5.0,
    )

    # |100 - 98| = 2 would give 250; the 5.0 override distance gives 100.
    assert sized.position_size == pytest.approx(100.0)
    assert sized.decision.risk_distance == pytest.approx(5.0)


@pytest.mark.parametrize("value", [0.0, -1.0, math.nan, math.inf])
def test_calculate_position_size_stop_distance_override_rejects_bad_values(value):
    with pytest.raises(ValueError, match="stop_distance_override"):
        RiskEngine().calculate_position_size(
            signal=_override_signal(),
            account_balance=10_000.0,
            pip_value=1.0,
            current_exposure=0.0,
            risk_amount_override=500.0,
            stop_distance_override=value,
        )


def test_calculate_position_size_max_positions_override_uncapped():
    """``max_positions=math.inf`` is the documented uncapped value: a
    protocol whose reference applies no position cap (the MT5-parity
    fixed-risk path, #279) routes through the engine without the cap
    binding, and the decision records ``"uncapped"``."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=1)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(current_positions=99),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
        risk_amount_override=500.0,
        max_positions=math.inf,
    )

    assert sized.position_size == pytest.approx(250.0)
    assert sized.decision.accepted is True
    assert sized.decision.metadata["max_positions"] == "uncapped"


def test_calculate_position_size_max_positions_override_finite_binds():
    """A finite caller cap replaces the config one — stricter OR looser —
    and is what the rejection/metadata reports."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(current_positions=3),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
        risk_amount_override=500.0,
        max_positions=3,
    )

    assert sized.position_size == 0.0
    assert sized.decision.rejection_reason == "max_positions"
    assert sized.decision.metadata["max_positions"] == 3


@pytest.mark.parametrize("value", [0, -1, 1.5, math.nan, math.inf * -1])
def test_calculate_position_size_max_positions_override_rejects_bad_values(value):
    with pytest.raises(ValueError, match="max_positions"):
        RiskEngine().calculate_position_size(
            signal=_override_signal(),
            account_balance=10_000.0,
            pip_value=1.0,
            current_exposure=0.0,
            max_positions=value,
        )


def test_calculate_position_size_max_total_exposure_override_uncapped():
    """``max_total_exposure=math.inf`` lifts the aggregate ceiling for the
    call — the override path then sizes the full declared amount however
    much risk is already open."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.90,
        max_notional_per_trade=math.inf,
        risk_amount_override=500.0,
        max_total_exposure=math.inf,
    )

    assert sized.risk_amount == pytest.approx(500.0)
    assert sized.position_size == pytest.approx(250.0)
    assert sized.decision.metadata["max_total_exposure"] == "uncapped"


def test_calculate_position_size_max_total_exposure_override_finite_binds():
    """A finite caller ceiling replaces the config one — here stricter than
    the 5% config, it clamps the declared override to the remaining budget."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05, max_positions=5)
    )
    sized = engine.calculate_position_size(
        signal=_override_signal(),
        account_balance=100_000.0,
        pip_value=1.0,
        current_exposure=0.01,
        max_notional_per_trade=math.inf,
        risk_amount_override=5_000.0,
        max_total_exposure=0.02,
    )

    # Budget: 2% - 1% = 1% of 100k = $1,000 of the declared $5,000.
    assert sized.risk_amount == pytest.approx(1_000.0)
    assert sized.position_size == pytest.approx(500.0)
    assert sized.decision.metadata["max_total_exposure"] == 0.02


@pytest.mark.parametrize("value", [0.0, -0.5, math.nan, math.inf * -1])
def test_calculate_position_size_max_total_exposure_override_rejects_bad_values(value):
    with pytest.raises(ValueError, match="max_total_exposure"):
        RiskEngine().calculate_position_size(
            signal=_override_signal(),
            account_balance=10_000.0,
            pip_value=1.0,
            current_exposure=0.0,
            max_total_exposure=value,
        )


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("account_balance", math.nan),
        ("pip_value", math.nan),
        ("current_exposure", math.nan),
    ],
)
def test_calculate_position_size_rejects_non_finite_inputs(
    field_name: str, value: float
) -> None:
    sizing_inputs = {
        "account_balance": 10_000.0,
        "pip_value": 1.0,
        "current_exposure": 0.0,
    }
    sizing_inputs[field_name] = value
    signal = TradeSignal(
        action="buy",
        symbol="EURUSD",
        entry_price=100.0,
        stop_loss=98.0,
        take_profit=None,
        timeframe="1h",
    )

    with pytest.raises(ValueError, match=f"{field_name} must be finite"):
        RiskEngine().calculate_position_size(signal=signal, **sizing_inputs)


def test_calculate_position_size_notional_cap_respects_entry_price():
    """The cap converts notional into quantity at the signal's own entry price."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05,
                   max_notional_per_trade=0.2)
    )
    sized_high = engine.calculate_position_size(
        signal=TradeSignal(
            action="buy", symbol="HIGH", entry_price=1000.0, stop_loss=980.0,
            take_profit=None, timeframe="1h", metadata={},
        ),
        account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    )
    sized_low = engine.calculate_position_size(
        signal=TradeSignal(
            action="buy", symbol="LOW", entry_price=100.0, stop_loss=98.0,
            take_profit=None, timeframe="1h", metadata={},
        ),
        account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    )

    # Same notional ceiling (explicit 0.2 * 10k = 2000) in each asset's units.
    assert sized_high.position_size == pytest.approx(2.0)
    assert sized_low.position_size == pytest.approx(20.0)
    assert sized_high.position_size * 1000.0 == pytest.approx(
        sized_low.position_size * 100.0
    )


def test_calculate_position_size_notional_cap_converts_at_sub_unit_entry_price():
    """Sub-1.0 entry prices must not shortcut the notional conversion: the cap
    divides by the signal's own entry price, whatever its magnitude."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05,
                   max_notional_per_trade=0.5)
    )
    signal = TradeSignal(
        action="buy", symbol="PENNY", entry_price=0.5, stop_loss=0.4999,
        take_profit=None, timeframe="1h", metadata={},
    )

    sized = engine.calculate_position_size(
        signal=signal, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    )

    # Ceiling 0.5 * 10k = 5000 notional -> 5000 / 0.5 entry = 10000 units.
    assert sized.position_size == pytest.approx(10_000.0)
    assert sized.position_size * 0.5 == pytest.approx(5000.0)
    assert sized.decision.metadata["capped_by_notional"] is True


def test_calculate_position_size_reports_realized_risk_when_capped():
    """risk_amount/risk_percent stay the policy figures; the realized stop-loss
    amount of the capped position is reported via metadata."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05,
                   max_notional_per_trade=0.2)
    )
    signal = TradeSignal(
        action="buy", symbol="CAPPED", entry_price=100.0, stop_loss=98.0,
        take_profit=None, timeframe="1h", metadata={},
    )

    sized = engine.calculate_position_size(
        signal=signal, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    )

    md = sized.decision.metadata
    assert md["capped_by_notional"] is True
    assert sized.risk_amount == pytest.approx(100.0)  # policy figure
    # Realized: 20 shares * 2.0 distance * 1.0 pip = 40 account currency.
    assert md["realized_risk_amount"] == pytest.approx(40.0)


def test_calculate_position_size_notional_cap_edge_is_inclusive():
    """A position exactly at the ceiling is accepted unchanged (>= would
    spuriously re-write the same quantity and flag the cap)."""
    engine = RiskEngine(
        RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05,
                   max_notional_per_trade=1.0)
    )
    signal = TradeSignal(
        action="buy", symbol="EDGE", entry_price=100.0, stop_loss=99.0,
        take_profit=None, timeframe="1h", metadata={},
    )

    sized = engine.calculate_position_size(
        signal=signal, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    )

    # Uncapped risk sizing: 100 / 1 = 100 shares, exactly at the 10_000
    # notional ceiling (max_notional_per_trade=1.0) but not beyond it.
    assert sized.position_size == pytest.approx(100.0)
    assert sized.decision.metadata["capped_by_notional"] is False


def test_calculate_position_size_math_inf_notional_is_documented_uncapped():
    """#347: engines that apply their own post-size caps pass math.inf as the
    caller ceiling — no engine-level cap binds and the decision metadata
    records the JSON-safe "uncapped" sentinel, never 1.8e308."""
    engine = RiskEngine(RiskConfig(max_risk_per_trade=0.01, max_total_exposure=0.05))
    signal = TradeSignal(
        action="buy", symbol="INF", entry_price=100.0, stop_loss=99.0,
        take_profit=None, timeframe="1h", metadata={},
    )

    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
    )

    # Risk sizing alone: 100 / 1 = 100 shares; nothing caps it.
    assert sized.position_size == pytest.approx(100.0)
    assert sized.decision.metadata["capped_by_notional"] is False
    assert sized.decision.metadata["max_notional_per_trade"] == "uncapped"

    for bad in (math.nan, math.inf * -1, 0.0, -1.0, True, False):
        with pytest.raises(ValueError, match="max_notional_per_trade"):
            engine.calculate_position_size(
                signal=signal,
                account_balance=10_000.0,
                pip_value=1.0,
                current_exposure=0.0,
                max_notional_per_trade=bad,
            )


def test_calculate_position_size_exposure_limit_hit():
    engine = RiskEngine(
        RiskConfig(
            max_risk_per_trade=0.01,
            max_total_exposure=0.05,
            max_positions=5,
            default_sl_atr_multiplier=2.0,
        )
    )
    signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=95.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={"current_positions": 1},
    )

    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10000.0,
        pip_value=1.0,
        current_exposure=0.05,
    )

    assert sized.position_size == 0.0
    assert sized.risk_amount == 0.0
    assert sized.risk_percent == 0.0
    assert sized.risk_reward_ratio is None
    assert sized.decision is not None
    assert sized.decision.accepted is False
    assert sized.decision.rejection_reason == "max_total_exposure"


def test_calculate_position_size_blocks_stop_on_wrong_side():
    engine = RiskEngine(
        RiskConfig(
            max_risk_per_trade=0.01,
            max_total_exposure=0.05,
            max_positions=5,
            default_sl_atr_multiplier=2.0,
        )
    )
    signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=102.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={"current_positions": 0, "enforce_stop_direction": True},
    )

    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )

    assert sized.position_size == 0.0
    assert sized.risk_amount == 0.0
    assert sized.risk_percent == 0.0
    assert sized.decision is not None
    assert sized.decision.accepted is False
    assert sized.decision.rejection_reason == "bad_stop_direction"
    assert sized.decision.stop_price_used == pytest.approx(102.0)


def test_calculate_position_size_zero_distance_wrong_side_returns_rejection():
    signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=100.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={"current_positions": 0, "enforce_stop_direction": True},
    )

    sized = RiskEngine().calculate_position_size(
        signal=signal,
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )

    assert sized.position_size == 0.0
    assert sized.decision is not None
    assert sized.decision.accepted is False
    assert sized.decision.rejection_reason == "bad_stop_direction"
    assert sized.decision.risk_distance is None


def test_wrong_side_stop_reports_the_absolute_risk_distance():
    """A rejected wrong-side stop still reports the distance, as an absolute.

    The rejection is sized from ``abs(entry - stop)``: a buy at 100 with a stop
    at 105 is 5.0 away, not -105.0, so the diagnostic a reviewer reads against a
    rejected order names the real separation rather than a signed difference.
    """
    signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=105.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={"current_positions": 0, "enforce_stop_direction": True},
    )

    sized = RiskEngine().calculate_position_size(
        signal=signal,
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )

    assert sized.position_size == 0.0
    assert sized.decision is not None
    assert sized.decision.accepted is False
    assert sized.decision.rejection_reason == "bad_stop_direction"
    assert sized.decision.risk_distance == pytest.approx(5.0)


def test_a_non_finite_entry_price_is_refused_at_the_model():
    """The signal model refuses a non-finite entry at construction.

    Together with the engine's stop re-validation below, this is what makes the
    wrong-side branch's ``math.isfinite`` guard defence in depth: neither price
    can be non-finite once sizing starts, so no reachable outcome depends on it.
    """
    with pytest.raises(ValueError, match="entry_price must be finite"):
        TradeSignal(
            action="buy",
            symbol="AAPL",
            entry_price=math.inf,
            stop_loss=105.0,
            take_profit=110.0,
            timeframe="1h",
            metadata={"current_positions": 0, "enforce_stop_direction": True},
        )


@pytest.mark.parametrize("field", ["entry_price", "stop_loss", "take_profit"])
@pytest.mark.parametrize("value", BOOLEAN_LEVEL_VALUES)
def test_a_boolean_price_field_is_refused_at_the_model(field, value):
    """A boolean is never a price (maintainer decision 2026-11-29, N03).

    ``float(True)`` is ``1.0``: without the guard a ``stop_loss=True`` signal
    would size and submit a bracket whose stop sits at price 1.0 — a level the
    signal never asked for. The model refuses it at construction, before the
    daemon copies the field into order metadata.
    """
    kwargs = {
        "action": "buy",
        "symbol": "AAPL",
        "entry_price": 100.0,
        "stop_loss": 95.0,
        "take_profit": 105.0,
        "timeframe": "1h",
        "metadata": {},
    }
    kwargs[field] = value
    with pytest.raises(ValueError, match=f"{field} must be numeric"):
        TradeSignal(**kwargs)


@pytest.mark.parametrize("value", [np.bool_(True), np.bool_(False), np.array(True)])
def test_risk_config_refuses_numpy_boolean_settings(value):
    """``is_bool_value`` covers every bool spelling, not just ``bool`` (N03).

    ``isinstance(np.bool_(True), bool)`` is False and ``float(np.True_)`` is
    ``1.0``, so a numpy boolean lifted out of a pandas cell used to pass the
    config guards as the number 1.0 — a 100 % risk-per-trade setting. The
    same guard ``parse_money`` uses now refuses it at every coercion.
    """
    with pytest.raises(ValueError, match="max_risk_per_trade must be numeric"):
        RiskConfig(max_risk_per_trade=value)
    with pytest.raises(ValueError, match="Invalid max_positions"):
        RiskConfig.from_settings({"max_positions": value})
    with pytest.raises(ValueError, match="Invalid pip_value"):
        coerce_setting_float(value, field_name="pip_value", minimum=0.0)


@pytest.mark.parametrize("field_name", ["entry_price", "stop_loss", "take_profit"])
def test_a_zero_price_is_refused_at_the_model(field_name):
    """Zero is no price: a 0.0 stop would size the trade on the full entry price."""
    prices = {"entry_price": 100.0, "stop_loss": 95.0, "take_profit": 110.0}
    prices[field_name] = 0.0

    with pytest.raises(ValueError, match=f"{field_name} must be > 0"):
        TradeSignal(action="buy", symbol="AAPL", timeframe="1h", **prices)


def test_a_non_finite_stop_is_refused_before_the_distance_is_computed():
    """A stop the fallback path rewrote to a non-finite value never gets sized.

    A caller (or a bug) may still put a non-finite stop on the signal after
    construction, so pin that the engine re-validates the price before the
    wrong-side distance maths rather than reporting an ``inf`` risk distance.
    """
    signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=105.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={"current_positions": 0, "enforce_stop_direction": True},
    )
    signal.stop_loss = math.inf

    with pytest.raises(ValueError, match="stop_loss must be finite"):
        RiskEngine().calculate_position_size(
            signal=signal,
            account_balance=10_000.0,
            pip_value=1.0,
            current_exposure=0.0,
        )


def test_calculate_position_size_missing_stop_loss_uses_fallback():
    engine = RiskEngine(
        RiskConfig(
            max_risk_per_trade=0.01,
            max_total_exposure=0.05,
            max_positions=5,
            default_sl_atr_multiplier=2.0,
        )
    )
    signal = TradeSignal(
        action="buy",
        symbol="BTCUSD",
        entry_price=100.0,
        stop_loss=None,
        take_profit=105.0,
        timeframe="1h",
        metadata={"current_positions": 1, "atr": 1.5},
    )

    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )

    assert sized.resolved_stop_loss == pytest.approx(signal.entry_price - 1.5 * 2.0)
    # The engine returns the resolved stop; it does not write it back.
    assert signal.stop_loss is None
    assert "resolved_stop_loss" not in signal.metadata
    assert sized.position_size > 0.0
    assert sized.risk_amount == 100.0
    assert sized.decision is not None
    assert sized.decision.accepted is True
    assert sized.decision.stop_price_used == sized.resolved_stop_loss
    assert sized.decision.metadata["stop_source"] == "fallback_atr"
    assert ":none:" in sized.decision.signal_id


def test_calculate_position_size_rejects_missing_stop_when_fallback_disabled():
    engine = RiskEngine(RiskConfig(reject_missing_stop=True))
    signal = TradeSignal(
        action="buy",
        symbol="BTCUSD",
        entry_price=100.0,
        stop_loss=None,
        take_profit=105.0,
        timeframe="1h",
    )

    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )

    assert sized.position_size == 0.0
    assert sized.decision is not None
    assert sized.decision.accepted is False
    assert sized.decision.rejection_reason == "missing_stop"
    assert sized.decision.metadata["fallback_stop_allowed"] is False


def test_legacy_signal_ids_are_unique_and_stable_per_signal():
    engine = RiskEngine()
    first = TradeSignal(
        action="buy", symbol="X", entry_price=100.0, stop_loss=99.0,
        take_profit=None, timeframe="1h",
    )
    second = TradeSignal(
        action="buy", symbol="X", entry_price=100.0, stop_loss=99.0,
        take_profit=None, timeframe="1h",
    )

    first_id = engine.calculate_position_size(
        signal=first, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    ).decision.signal_id
    first_id_again = engine.calculate_position_size(
        signal=first, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    ).decision.signal_id
    second_id = engine.calculate_position_size(
        signal=second, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    ).decision.signal_id

    assert first_id == first_id_again
    assert first_id != second_id

    fallback = TradeSignal(
        action="buy", symbol="X", entry_price=100.0, stop_loss=None,
        take_profit=None, timeframe="1h",
    )
    fallback_id = engine.calculate_position_size(
        signal=fallback, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    ).decision.signal_id
    fallback_id_again = engine.calculate_position_size(
        signal=fallback, account_balance=10_000.0, pip_value=1.0, current_exposure=0.0,
    ).decision.signal_id
    assert fallback_id == fallback_id_again


def test_calculate_position_size_uses_explicit_signal_id() -> None:
    engine = RiskEngine()
    signal = TradeSignal(
        action="sell",
        symbol="ES",
        entry_price=5000.0,
        stop_loss=5010.0,
        take_profit=None,
        timeframe="1m",
        metadata={"signal_id": "intraday-es-001"},
    )

    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )

    assert sized.decision is not None
    assert sized.decision.signal_id == "intraday-es-001"


def test_risk_decision_rejects_malformed_wire_values():
    with pytest.raises(ValueError, match="signal_id"):
        RiskDecision(
            signal_id="",
            accepted=True,
            quantity=0.0,
            risk_amount=0.0,
            risk_percent=0.0,
            risk_distance=None,
            stop_price_used=None,
            take_profit_used=None,
        )

    with pytest.raises(ValueError, match="accepted"):
        RiskDecision(
            signal_id="risk-1",
            accepted="maybe",  # type: ignore[arg-type]
            quantity=0.0,
            risk_amount=0.0,
            risk_percent=0.0,
            risk_distance=None,
            stop_price_used=None,
            take_profit_used=None,
        )

    with pytest.raises(ValueError, match="quantity"):
        RiskDecision(
            signal_id="risk-1",
            accepted=True,
            quantity=math.inf,
            risk_amount=0.0,
            risk_percent=0.0,
            risk_distance=None,
            stop_price_used=None,
            take_profit_used=None,
        )


def _decision_with_accepted(**overrides: object) -> RiskDecision:
    fields: dict[str, object] = {
        "signal_id": "risk-1",
        "accepted": True,
        "quantity": 0.0,
        "risk_amount": 0.0,
        "risk_percent": 0.0,
        "risk_distance": None,
        "stop_price_used": None,
        "take_profit_used": None,
    }
    fields.update(overrides)
    return RiskDecision(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, True),
        (False, False),
        ("true", True),
        ("TRUE", True),
        (" true ", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("0", False),
        ("no", False),
        (1, True),
        (0, False),
    ],
)
def test_risk_decision_accepted_parses_its_own_wire_tokens(value, expected) -> None:
    """``risk.models._parse_bool`` is NOT the env parser (G08).

    It reads a decision payload that may already be a bool or an int, accepts
    neither ``y``/``n`` nor ``on``/``off``, and answers a different error text.
    Pinned here so a later merge attempt starts from the current behaviour.
    """

    assert _decision_with_accepted(accepted=value).accepted is expected


@pytest.mark.parametrize(
    "value",
    [None, "", "ture", "y", "n", "on", "off", "maybe", 2, 1.5],
)
def test_risk_decision_rejects_a_value_its_bool_parser_does_not_know(value) -> None:
    with pytest.raises(ValueError, match="accepted must be a boolean"):
        _decision_with_accepted(accepted=value)


@dataclass(slots=True)
class _DummyAdapter(BaseLiveAdapter):

    async def disconnect(self) -> None:
        return None
    submitted_signal: LiveSignal | None = None
    # A double has to prove it is a demo account (`_adapter_is_demo`); without
    # the flag it is real money and the promotion gate (#165) refuses entries.
    demo: bool = True

    async def connect(self) -> None:
        return None

    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        self.submitted_signal = signal
        self.submitted_qty = qty
        return "risk-sized-order"

    async def listen_executions(self) -> None:
        return None

    async def get_balance(self) -> tuple[float, float]:
        return 100_000.0, 100_000.0

    async def get_used_margin(self) -> float | None:
        return 0.0

    async def get_pip_value(self, symbol):
        # #146: a USD-quoted share in a USD account moves 1.0 per 1.0.
        from live_runner.base_adapter import LivePipValue

        return LivePipValue(
            value=1.0, units_per_qty=1.0, conversion_rate=1.0,
            quote_asset="USD", account_asset="USD", source="test",
        )

    async def get_quote(self, symbol: str) -> LiveQuote:
        # #125 entry-deviation gate: a quote at the signal entry passes.
        return LiveQuote(bid=100.0, ask=100.0, timestamp=datetime.now(timezone.utc), source="test")


def test_submit_order_with_risk_applies_qty_before_submit():
    adapter = _DummyAdapter()
    deployment = LiveDeploymentConfig(
        id="11111111-1111-1111-1111-111111111111",
        strategy_name="demo",
        account_id="acc-1",
        symbols=["EURUSD"],
        timeframe="1h",
        status="ACTIVE",
        signal_source="internal",
        signal_config={},
        settings={"risk_per_trade_pct": 0.01, "max_total_exposure": 0.05},
    )
    signal = LiveSignal(
        deployment_id="11111111-1111-1111-1111-111111111111",
        symbol="EURUSD",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 95.0, "take_profit": 110.0},
    )

    order_id = asyncio.run(submit_order_with_risk(adapter, deployment, signal))

    assert order_id == "risk-sized-order"
    assert adapter.submitted_signal is not None
    assert adapter.submitted_signal.metadata["qty"] == 200.0
    assert adapter.submitted_signal.metadata["explicit_qty"] == 200.0


class TestIssueC1FallbackGuards:
    """C1: no silent healing of bad ATR; #150: unsupported trailing rejects."""

    def _engine(self) -> RiskEngine:
        return RiskEngine(
            RiskConfig(
                max_risk_per_trade=0.01,
                max_total_exposure=0.05,
                max_positions=5,
                default_sl_atr_multiplier=2.0,
            )
        )

    def _signal(self, **metadata) -> TradeSignal:
        return TradeSignal(
            action="buy",
            symbol="EURUSD",
            entry_price=100.0,
            stop_loss=None,
            take_profit=105.0,
            timeframe="1h",
            metadata={"current_positions": 1, **metadata},
        )

    @pytest.mark.parametrize("bad_atr", [float("nan"), float("inf"), -1.5, 0.0, "nonsense"])
    def test_non_finite_atr_rejected(self, bad_atr) -> None:
        with pytest.raises(ValueError, match=r"[Aa][Tt][Rr]"):
            self._engine().calculate_position_size(
                signal=self._signal(atr=bad_atr),
                account_balance=10000.0,
                pip_value=1.0,
                current_exposure=0.0,
            )

    @pytest.mark.parametrize("bad_distance", [float("nan"), float("inf"), 0.0, -1.0])
    def test_fallback_stop_loss_rejects_bad_distance(
        self, monkeypatch, bad_distance: float
    ) -> None:
        """Defense in depth: a non-finite/non-positive distance is refused."""
        engine = self._engine()
        monkeypatch.setattr(
            RiskEngine,
            "_fallback_stop_distance",
            lambda self, **kwargs: bad_distance,
        )
        with pytest.raises(ValueError, match="not finite and positive"):
            engine._fallback_stop_loss(self._signal())

    def test_removed_trailing_mode_rejected(self) -> None:
        """#150 (decided behaviour change): the old warned no-op is gone.

        supertrend_flip was removed; the engine refuses it — naming the
        removed mode — instead of trading the signal untrailed.
        """
        signal = self._signal(trailing_sl_config={"mode": "supertrend_flip"})
        signal.stop_loss = 98.0
        engine = self._engine()
        with pytest.raises(ValueError, match="supertrend_flip"):
            engine.apply_trailing_stop(signal, market_price=101.0)

    def test_unknown_trailing_mode_rejected(self) -> None:
        signal = self._signal(trailing_sl_config={"mode": "martingale_trail"})
        signal.stop_loss = 98.0
        engine = self._engine()
        with pytest.raises(ValueError, match="Unknown trailing stop mode"):
            engine.apply_trailing_stop(signal, market_price=101.0)

    def test_none_trailing_mode_keeps_initial_stop(self) -> None:
        """#150: mode 'none' means initial stop only — no trailing, no error."""
        signal = self._signal(trailing_sl_config={"mode": "none"})
        signal.stop_loss = 98.0
        result = self._engine().apply_trailing_stop(signal, market_price=101.0)
        assert result == pytest.approx(98.0)
        assert signal.stop_loss == pytest.approx(98.0)

    @pytest.mark.parametrize("percent", [float("nan"), float("inf"), 0.0, 1.0, None])
    def test_percent_trailing_mode_rejects_non_finite_or_out_of_range_percent(
        self, percent
    ) -> None:
        """A NaN percent passed the old range check and left the stop untrailed."""
        signal = self._signal(trailing_sl_config={"mode": "percent", "percent": percent})
        signal.stop_loss = 98.0
        engine = self._engine()
        with pytest.raises(ValueError, match="percent"):
            engine.apply_trailing_stop(signal, market_price=101.0)
        assert signal.stop_loss == pytest.approx(98.0)

    @pytest.mark.parametrize("malformed", [{}, "", [], "percent"])
    def test_malformed_trailing_sl_config_rejected(self, malformed) -> None:
        """Survivor: a falsy/malformed config must not fall back to 'no trailing'."""
        signal = self._signal(trailing_sl_config=malformed)
        signal.stop_loss = 98.0
        engine = self._engine()
        with pytest.raises(ValueError, match="trailing_sl_config"):
            engine.apply_trailing_stop(signal, market_price=101.0)

    def test_percent_trailing_mode_still_trails(self) -> None:
        signal = self._signal(trailing_sl_config={"mode": "percent", "percent": 0.02})
        signal.stop_loss = 98.0
        result = self._engine().apply_trailing_stop(signal, market_price=101.0)
        assert result == pytest.approx(101.0 * 0.98)

    def test_trailing_mode_outside_the_engines_own_set_is_refused(
        self, monkeypatch
    ) -> None:
        """#766: the engine gates on its OWN executable set, not on every
        known mode. Both sets are equal today, so the test narrows this one."""
        monkeypatch.setattr(
            "risk.engine.RISK_ENGINE_SUPPORTED_TRAILING_MODES", frozenset({"none"})
        )
        signal = self._signal(trailing_sl_config={"mode": "percent", "percent": 0.02})
        signal.stop_loss = 90.0
        with pytest.raises(ValueError, match="not supported by risk engine trailing"):
            self._engine().apply_trailing_stop(signal, market_price=101.0)
        assert signal.stop_loss == pytest.approx(90.0)

    @pytest.mark.parametrize(
        ("action", "market_price", "stop", "expected"),
        [
            ("buy", 100.0, 97.0, 98.0),  # tightens
            ("buy", 100.0, 99.0, 99.0),  # never loosens
            ("sell", 100.0, 103.0, 102.0),
            ("sell", 100.0, 101.0, 101.0),
        ],
    )
    def test_percent_trailing_only_ever_tightens(
        self, action: str, market_price: float, stop: float, expected: float
    ) -> None:
        signal = self._signal(trailing_sl_config={"mode": "percent", "percent": 0.02})
        signal.action = action
        signal.stop_loss = stop
        result = self._engine().apply_trailing_stop(signal, market_price=market_price)
        assert result == pytest.approx(expected)
        assert signal.stop_loss == pytest.approx(expected)

    @pytest.mark.parametrize(("action", "level"), [("buy", "98.0"), ("sell", "102.0")])
    def test_percent_trailing_leaves_an_equal_stop_alone(
        self, action: str, level: str
    ) -> None:
        """#766: the ratchet is strict. The value cannot show that, so the
        test checks that the original stop object is still in place."""
        stop = float(level)
        signal = self._signal(trailing_sl_config={"mode": "percent", "percent": 0.02})
        signal.action = action
        signal.stop_loss = stop
        result = self._engine().apply_trailing_stop(signal, market_price=100.0)
        assert result == stop
        assert signal.stop_loss is stop
