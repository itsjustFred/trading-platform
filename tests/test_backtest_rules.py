"""``rules.broker_volume`` — the configurable broker volume grid (#431).

Live parity is one rule set a backtest/optimization run can switch on:
``mode: "refuse"`` mirrors the live path, which floors the risk-sized
volume onto the broker step grid and REFUSES an entry below the broker
minimum instead of upsizing it; ``mode: "round_up"`` keeps the legacy
``max(shares, min_lot)`` behaviour. No ``rules`` section at all reproduces
today's results exactly.
"""

import pandas as pd
import pytest

from runner.engine import TradeEngine
from runner.engine_pkg.trading_engine import _floor_to_lot_grid
from runner.engines.base import BacktestConfig
from runner.engines.contract import (
    BROKER_VOLUME_REFUSALS_KEY,
    PENDING_ENTRY_ORDERS_KEY,
)
from runner.engines.rules import BrokerVolumeRule, instrument_volume_spec
from shared.lot_grid import floor_qty_to_step


def _engine(params=None, rules=None, **config_overrides):
    # #84: explicit no-cost declaration for engine fixtures.
    merged_params = {"fees": "zero", "slippage": "none"}
    merged_params.update(params or {})
    config = {
        "strategy_name": "test",
        "symbols": ["EURUSD"],
        "timeframe": "1m",
        "start_date": "2024-01-01",
        "end_date": "2024-01-02",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": merged_params,
        "rules": rules,
    }
    config.update(config_overrides)
    return TradeEngine(BacktestConfig(**config), symbol="EURUSD")


def _refusals(engine: TradeEngine) -> int:
    return engine._build_result().stats[BROKER_VOLUME_REFUSALS_KEY]


def test_refusals_key_present_when_rule_configured():
    # Even with zero refusals, a configured rule publishes the counter so
    # results always report it under a ruled run.
    engine = _engine(
        {
            "fixed_risk_amount": 50.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={"broker_volume": {"mode": "round_up"}},
    )
    assert _refusals(engine) == 0


# ─── Instrument spec table ───────────────────────────────────────────────────


def test_instrument_volume_spec_exact_mt5_verified_symbols():
    # The table is MT5-verified only (MT5_MIN_LOTS/MT5_LOT_STEPS in the
    # parity-artifact script): forex 0.01/0.01, indices 1.0/1.0.
    spec = instrument_volume_spec("EURUSD")
    assert spec is not None
    assert (spec.min_volume, spec.volume_step) == (0.01, 0.01)
    for symbol in ("USATECH.IDX", "USA500.IDX"):
        spec = instrument_volume_spec(symbol)
        assert spec is not None
        assert (spec.min_volume, spec.volume_step) == (1.0, 1.0)


def test_instrument_volume_spec_has_no_asset_class_fallback():
    # Deliberately exact-match only: an unverified "typical" grid would
    # fake live parity, so GBPUSD/forex and friends resolve to None and
    # the rule must carry explicit overrides instead.
    assert instrument_volume_spec("GBPUSD") is None
    assert instrument_volume_spec("NAS100") is None
    assert instrument_volume_spec("BTCUSD") is None
    assert instrument_volume_spec("") is None


# ─── Rule resolution ─────────────────────────────────────────────────────────


def test_broker_volume_rule_resolves_from_symbol_spec():
    engine = _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    rule = engine._broker_volume
    assert rule is not None
    assert rule.mode == "refuse"
    assert (rule.min_volume, rule.volume_step) == (0.01, 0.01)


def test_broker_volume_rule_overrides_beat_spec():
    engine = _engine(
        {"fixed_risk_amount": 500.0},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.05,
                "volume_step": 0.02,
            }
        },
    )
    rule = engine._broker_volume
    assert rule is not None
    assert (rule.min_volume, rule.volume_step) == (0.05, 0.02)


def test_min_volume_override_keeps_the_spec_step():
    # Overrides are per-field both ways: a minimum-only override keeps
    # the spec's volume step. The spec table is lot-denominated, so the
    # run must size in lots (fixed-risk + declared tick pair) to use it.
    engine = _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
        },
        rules={"broker_volume": {"mode": "refuse", "min_volume": 0.05}},
    )
    rule = engine._broker_volume
    assert rule is not None
    assert (rule.min_volume, rule.volume_step) == (0.05, 0.01)


def test_broker_volume_rule_falls_back_to_strategy_lot_params():
    # A symbol with no spec and no overrides still resolves through the
    # strategy's own min_lot/lot_step sizing parameters.
    engine = TradeEngine(
        BacktestConfig(
            strategy_name="test",
            symbols=["BTCUSD"],
            timeframe="1m",
            start_date="2024-01-01",
            end_date="2024-01-02",
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            parameters={
                "fees": "zero",
                "slippage": "none",
                "min_lot": 0.001,
                "lot_step": 0.0005,
            },
            rules={"broker_volume": {"mode": "refuse"}},
        ),
        symbol="BTCUSD",
    )
    rule = engine._broker_volume
    assert rule is not None
    assert (rule.min_volume, rule.volume_step) == (0.001, 0.0005)


def test_default_mode_is_refuse():
    # Omitting ``mode`` selects live parity — the safe default for a rule
    # named after broker behaviour.
    assert BrokerVolumeRule(min_volume=0.5, volume_step=0.1).mode == "refuse"


def test_broker_volume_rule_with_no_grid_is_a_config_error():
    with pytest.raises(ValueError, match="incomplete broker volume grid"):
        TradeEngine(
            BacktestConfig(
                strategy_name="test",
                symbols=["BTCUSD"],
                timeframe="1m",
                start_date="2024-01-01",
                end_date="2024-01-02",
                initial_capital=100_000.0,
                risk_per_trade_pct=0.01,
                parameters={"fees": "zero", "slippage": "none"},
                rules={"broker_volume": {"mode": "refuse"}},
            ),
            symbol="BTCUSD",
        )


def test_broker_volume_rule_with_half_a_grid_is_a_config_error():
    # A minimum without a step (or vice versa) is refused too: live
    # always has the pair, and a lone minimum could book off-grid sizes.
    with pytest.raises(ValueError, match="incomplete broker volume grid"):
        TradeEngine(
            BacktestConfig(
                strategy_name="test",
                symbols=["BTCUSD"],
                timeframe="1m",
                start_date="2024-01-01",
                end_date="2024-01-02",
                initial_capital=100_000.0,
                risk_per_trade_pct=0.01,
                parameters={
                    "fees": "zero",
                    "slippage": "none",
                    "min_lot": 0.001,
                },
                rules={"broker_volume": {"mode": "refuse"}},
            ),
            symbol="BTCUSD",
        )


def test_no_rules_means_no_rule_resolution():
    engine = _engine({"fixed_risk_amount": 500.0})
    assert engine._broker_volume is None
    assert engine._broker_volume_refusals == 0
    # The stat key is only published when the rule is configured, keeping
    # rule-free stats byte-identical (golden fixtures pin that).
    assert BROKER_VOLUME_REFUSALS_KEY not in engine._build_result().stats


# ─── Refuse mode (live parity) ───────────────────────────────────────────────


def test_refuse_mode_skips_sub_minimum_size_and_counts():
    # fixed_risk 1.0 over a 5.0 distance at the MT5 tick pair 1e-5/1.0
    # sizes 2e-6 lots — below the EURUSD spec minimum 0.01. Live refuses;
    # the backtest must skip the entry and count the refusal, never trade
    # the sub-minimum size or round up.
    engine = _engine(
        {
            "fixed_risk_amount": 1.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )

    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )

    assert quantity == 0.0
    assert engine._broker_volume_refusals == 1
    assert _refusals(engine) == 1


def test_refuse_mode_counts_every_refusal():
    engine = _engine(
        {
            "fixed_risk_amount": 1.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    for _ in range(3):
        engine._calculate_position_size(
            entry_price=100.0, stop_loss_price=95.0, direction="LONG"
        )
    assert engine._broker_volume_refusals == 3


def test_no_rule_trades_the_same_sub_minimum_size_as_today():
    # The default (no rules) is today's behaviour EXACTLY: with no
    # min_lot parameter the tiny risk-sized volume trades as-is.
    engine = _engine(
        {
            "fixed_risk_amount": 1.0,
            "tick_size": 0.01,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        }
    )

    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )

    assert quantity == pytest.approx(0.002)
    assert engine._broker_volume_refusals == 0


def test_refuse_mode_still_takes_sizes_at_or_above_the_minimum():
    engine = _engine(
        {
            "fixed_risk_amount": 50_000.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )

    # (50000 / 5) * 1e-5 = 0.1 lots — on the 0.01 grid and above the
    # 0.01 minimum.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )

    assert quantity == pytest.approx(0.1)
    assert engine._broker_volume_refusals == 0


def test_refuse_mode_floors_to_the_rule_volume_step():
    # volume_step 0.05: a raw 0.13 floors to 0.10 through the same shared
    # floor live uses (floor_qty_to_step), then clears the 0.05 minimum.
    engine = _engine(
        {
            "fixed_risk_amount": 65.0,
            "tick_size": 0.01,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.05,
                "volume_step": 0.05,
            }
        },
    )

    # (65 / 5) * 0.01 = 0.13 raw.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )

    assert quantity == floor_qty_to_step(0.13, 0.05) == 0.10
    assert engine._broker_volume_refusals == 0


def test_refuse_mode_override_minimum_binds():
    engine = _engine(
        {
            "fixed_risk_amount": 50_000.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {"mode": "refuse", "min_volume": 0.5}
        },
    )

    # 0.1 lots clears the EURUSD spec minimum but not the 0.5 override.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )

    assert quantity == 0.0
    assert engine._broker_volume_refusals == 1


def test_refuse_mode_applies_to_pct_sized_runs_too():
    # risk_per_trade_pct sizing has no lot metadata of its own; the rule
    # still guards the final volume (live refuses regardless of how the
    # size was computed). The pct unit is base units, so the lot-denominated
    # spec table does not apply — the grid comes from explicit overrides.
    engine = _engine(
        {},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
        risk_per_trade_pct=1e-6,
    )

    # risk = 100_000 * 1e-6 = 0.1; distance 99 -> size ~0.001 < 0.01.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=1.0, direction="LONG"
    )

    assert quantity == 0.0
    assert engine._broker_volume_refusals == 1


def test_pct_path_floors_to_the_rule_volume_step():
    # risk = 100_000 * 6.5e-6 = 0.65; distance 5 -> raw 0.13, floored to
    # the 0.05 step -> 0.10, above the 0.01 minimum.
    engine = _engine(
        {"tick_size": 0.01, "tick_value": 1.0},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.05,
            }
        },
        risk_per_trade_pct=6.5e-6,
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == pytest.approx(0.10)
    assert engine._broker_volume_refusals == 0


def test_pct_path_round_up_raises_before_the_caps():
    # Same sub-minimum pct size as the refuse test, but round_up raises
    # it to the broker minimum BEFORE the caps — the raise is what the
    # caps then bind, mirroring the fixed-risk branch's order. Explicit
    # overrides: the pct unit is base units, not lots.
    engine = _engine(
        {"tick_size": 0.01, "tick_value": 1.0},
        rules={
            "broker_volume": {
                "mode": "round_up",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
        risk_per_trade_pct=1e-6,
    )
    # risk = 0.1; distance 99 -> raw ~1e-5 -> raised to the 0.01 minimum.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=1.0, direction="LONG"
    )
    assert quantity == pytest.approx(0.01)
    assert engine._broker_volume_refusals == 0


def test_pct_path_refloors_a_cap_reduced_size_to_the_grid():
    # Pre-cap the size floors to 0.10 on the 0.05 step; the exposure cap
    # then pulls it to a raw 0.08 — the post-cap re-floor lands 0.05,
    # still above the 0.01 minimum, so the trade proceeds on-grid.
    engine = _engine(
        {"tick_size": 0.01, "tick_value": 1.0},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.05,
            }
        },
        risk_per_trade_pct=6.5e-6,
        max_position_exposure_pct=0.00008,
    )
    # risk 0.65 -> raw 0.13 -> floor 0.10; exposure cap = 100_000 * 8e-5 /
    # 100 = 0.08 -> re-floor -> 0.05.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == pytest.approx(0.05)
    assert engine._broker_volume_refusals == 0


def test_pct_path_refuse_counts_a_cap_reduced_sub_minimum():
    # risk = 100_000 * 2.5e-5 = 2.5; distance 5 -> raw 0.5 on the 0.01
    # step; the exposure cap then pulls the final volume to 0.4 < 0.5 —
    # refuse mode counts and skips it like live's submitted-volume check.
    engine = _engine(
        {"tick_size": 0.01, "tick_value": 1.0},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.5,
                "volume_step": 0.01,
            }
        },
        risk_per_trade_pct=2.5e-5,
        max_position_exposure_pct=0.0004,
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == 0.0
    assert engine._broker_volume_refusals == 1


def test_pct_path_round_up_skips_a_cap_reduced_sub_minimum():
    # Same geometry in round_up: the pre-cap raise lands on 0.5, the cap
    # pulls it to 0.4 — round_up skips rather than raise above the cap,
    # and nothing is counted as a refusal.
    engine = _engine(
        {"tick_size": 0.01, "tick_value": 1.0},
        rules={
            "broker_volume": {
                "mode": "round_up",
                "min_volume": 0.5,
                "volume_step": 0.01,
            }
        },
        risk_per_trade_pct=2.5e-5,
        max_position_exposure_pct=0.0004,
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == 0.0
    assert engine._broker_volume_refusals == 0


# ─── Round-up mode (legacy behaviour) ────────────────────────────────────────


def test_round_up_mode_reproduces_the_legacy_min_lot_raise():
    params = {
        "fixed_risk_amount": 1.0,
        "tick_size": 0.00001,
        "tick_value": 1.0,
        "cap_fixed_risk_by_leverage": False,
    }
    ruled = _engine(
        params, rules={"broker_volume": {"mode": "round_up"}}
    )
    legacy = _engine({**params, "min_lot": 0.01, "lot_step": 0.01})

    kwargs = dict(entry_price=100.0, stop_loss_price=95.0, direction="LONG")
    assert ruled._calculate_position_size(**kwargs) == pytest.approx(0.01)
    assert (
        ruled._calculate_position_size(**kwargs)
        == legacy._calculate_position_size(**kwargs)
        == pytest.approx(0.01)
    )
    assert ruled._broker_volume_refusals == 0


def test_round_up_mode_and_no_rule_agree_above_the_minimum():
    params = {
        "fixed_risk_amount": 50_000.0,
        "tick_size": 0.00001,
        "tick_value": 1.0,
        "cap_fixed_risk_by_leverage": False,
    }
    ruled = _engine(params, rules={"broker_volume": {"mode": "round_up"}})
    plain = _engine(params)

    kwargs = dict(entry_price=100.0, stop_loss_price=95.0, direction="LONG")
    assert ruled._calculate_position_size(**kwargs) == pytest.approx(0.1)
    assert plain._calculate_position_size(**kwargs) == pytest.approx(0.1)


def test_volume_step_override_resolves_minimum_from_spec():
    # Overrides are per-field: a step-only override keeps the spec
    # minimum, and the grid floor still applies.
    engine = _engine(
        {
            "fixed_risk_amount": 65_000.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={"broker_volume": {"mode": "refuse", "volume_step": 0.05}},
    )
    rule = engine._broker_volume
    assert rule is not None
    assert (rule.min_volume, rule.volume_step) == (0.01, 0.05)

    # raw 0.13 -> floor to the 0.05 step -> 0.10, above the 0.01 minimum.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == pytest.approx(0.10)
    assert engine._broker_volume_refusals == 0


def test_unlisted_symbol_without_overrides_fails_closed():
    # GBPUSD has no MT5-verified spec entry and the rule declares no
    # overrides — construction must fail rather than guess a grid, even
    # though the engine knows the manifest asset class.
    with pytest.raises(ValueError, match="incomplete broker volume grid"):
        TradeEngine(
            BacktestConfig(
                strategy_name="test",
                symbols=["GBPUSD"],
                timeframe="1m",
                start_date="2024-01-01",
                end_date="2024-01-02",
                initial_capital=100_000.0,
                risk_per_trade_pct=0.01,
                parameters={"fees": "zero", "slippage": "none"},
                rules={"broker_volume": {"mode": "refuse"}},
            ),
            symbol="GBPUSD",
            asset_class="forex",
        )


def test_round_up_mode_skips_a_size_a_cap_pulled_below_the_minimum():
    # round_up raises BEFORE the caps (like the fixed-risk branch), so a
    # notional cap that binds afterwards can still land below the broker
    # minimum — the engine skips rather than trade under the minimum.
    engine = _engine(
        {
            "fixed_risk_amount": 50_000.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {"mode": "round_up", "min_volume": 0.5}
        },
        max_position_exposure_pct=0.0004,
    )

    # Pre-cap raise: 0.1 -> 0.5; exposure cap = 100_000 * 0.0004 / 100 =
    # 0.4 notional-share units -> post-cap 0.4 < 0.5 -> skip, no refusal.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )

    assert quantity == 0.0
    assert engine._broker_volume_refusals == 0


def test_rule_grid_floor_matches_shared_lot_grid():
    # The engine's floor IS shared.lot_grid.floor_qty_to_step (live's
    # floor): spot-check a non-dyadic step through the engine path.
    engine = _engine(
        {
            "fixed_risk_amount": 65.0,
            "tick_size": 0.01,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.05,
                "volume_step": 0.03,
            }
        },
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == _floor_to_lot_grid(0.13, 0.03) == floor_qty_to_step(
        0.13, 0.03
    )


# ─── Spec table is lot-denominated only ─────────────────────────────────────


def test_pct_sized_run_cannot_use_the_lot_spec_table():
    # EURUSD + pct sizing: the engine's unit is base units, so the MT5 lot
    # table (0.01 lots) would enforce nothing while claiming live parity —
    # the rule must fail closed and ask for explicit overrides.
    with pytest.raises(ValueError, match="incomplete broker volume grid"):
        _engine({}, rules={"broker_volume": {"mode": "refuse"}})


def test_fixed_risk_without_declared_tick_pair_cannot_use_the_spec_table():
    # ``fixed_risk_amount`` alone does not make the unit lots: the default
    # ``tick_value``/``tick_size`` (1.0/1.0) leaves the quantity in base
    # units, so the spec table is suppressed here too.
    with pytest.raises(ValueError, match="incomplete broker volume grid"):
        _engine(
            {"fixed_risk_amount": 500.0},
            rules={"broker_volume": {"mode": "refuse"}},
        )


def test_pct_run_with_explicit_overrides_still_resolves():
    # Explicit overrides are in engine units — the user's own declared
    # grid — so a pct run may use them even though the spec table is out.
    engine = _engine(
        {},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 100.0,
                "volume_step": 50.0,
            }
        },
    )
    rule = engine._broker_volume
    assert rule is not None
    assert (rule.min_volume, rule.volume_step) == (100.0, 50.0)
    assert rule.sources == {
        "min_volume": "override",
        "volume_step": "override",
    }


def test_quantity_units_bridge_cannot_use_the_lot_spec_table():
    # The MT5 CI contract specs declare ``tick_size == tick_value ==
    # point`` so the engine sizes in quantity units, not lots — the
    # declared pair alone must NOT qualify for the lot table (pip_value
    # is 1.0, not the symbol's units_per_lot). Fail closed like the pct
    # path.
    with pytest.raises(ValueError, match="incomplete broker volume grid"):
        _engine(
            {
                "fixed_risk_amount": 500.0,
                "tick_size": 0.00001,
                "tick_value": 0.00001,
            },
            rules={"broker_volume": {"mode": "refuse"}},
        )


def test_units_bridge_run_needs_no_pct_grid_conversion():
    # Same bridge ticks with explicit overrides: pip_value is 1.0, so the
    # pct path's grid is the resolved grid verbatim — no conversion.
    engine = _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_size": 0.00001,
            "tick_value": 0.00001,
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 100.0,
                "volume_step": 50.0,
            }
        },
    )
    assert engine._broker_volume_pct_grid is engine._broker_volume
    assert engine._broker_volume_pct_grid.min_volume == pytest.approx(100.0)


def test_pct_path_applies_the_grid_in_base_units_on_lot_runs():
    # A lot-denominated run resolves the grid in lots; the pct path
    # converts it by pip_value — on EURUSD one lot is 100_000 base
    # units, so the spec's 0.01/0.01 becomes 1000/1000 for pct-sized
    # entries, and both grids are published in result meta.
    engine = _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    units = engine._broker_volume_pct_grid
    assert units is not engine._broker_volume
    assert units.min_volume == pytest.approx(1000.0)
    assert units.volume_step == pytest.approx(1000.0)

    grid = engine._build_result().meta.data["rules"]["broker_volume"]["EURUSD"]
    assert grid["min_volume"] == pytest.approx(0.01)
    assert grid["pct_min_volume"] == pytest.approx(1000.0)
    assert grid["pct_volume_step"] == pytest.approx(1000.0)

    # A pct-sized entry (no stop -> fallback-stop pct sizing) is floored
    # to the 1000-unit step and refused below the 1000-unit minimum.
    quantity = engine._calculate_position_size(
        entry_price=100.0,
        stop_loss_price=None,
        direction="LONG",
        stop_distance=5.0,
    )
    assert quantity == 0.0
    assert engine._broker_volume_refusals == 1


def test_spec_table_warns_when_it_shadows_strategy_lot_params(caplog):
    # The spec outranks the strategy's declared min_lot/lot_step — warn
    # rather than silently size on a grid the strategy did not declare.
    _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
            "min_lot": 0.02,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    assert "overrides the strategy's declared min_lot" in caplog.text


def test_round_up_requires_min_volume_on_the_volume_step_grid():
    # round_up books min_volume itself as a quantity, so an off-grid
    # minimum (0.15 on a 0.1 step) is a config error; refuse only
    # compares volume < min and stays exempt.
    with pytest.raises(ValueError, match="whole multiple"):
        _engine(
            {},
            rules={
                "broker_volume": {
                    "mode": "round_up",
                    "min_volume": 0.15,
                    "volume_step": 0.1,
                }
            },
        )
    engine = _engine(
        {},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.15,
                "volume_step": 0.1,
            }
        },
    )
    assert engine._broker_volume.min_volume == pytest.approx(0.15)


def test_spec_table_matches_the_mt5_parity_constants():
    # The table claims MT5-verified values — pin it to the constants it
    # cites so an unverified edit cannot drift silently.
    from runner.engines.rules import _INSTRUMENT_VOLUME_SPECS
    from scripts.regenerate_mt5_parity_artifacts import (
        MT5_CONTRACT_SIZES,
        MT5_LOT_STEPS,
        MT5_MIN_LOTS,
        MT5_SYMBOL_NAS100,
        MT5_SYMBOL_SP500,
    )

    # The table may only contain symbols with MT5 parity constants — a
    # guessed fourth entry would fail here instead of shipping an
    # unverified "live parity" grid.
    mt5_symbols = {
        "EURUSD": "EURUSD",
        "USATECH.IDX": MT5_SYMBOL_NAS100,
        "USA500.IDX": MT5_SYMBOL_SP500,
    }
    assert set(_INSTRUMENT_VOLUME_SPECS) == set(mt5_symbols)
    assert {mt5_symbols[s] for s in _INSTRUMENT_VOLUME_SPECS} == set(
        MT5_MIN_LOTS
    )
    for symbol, mt5_symbol in mt5_symbols.items():
        spec = instrument_volume_spec(symbol)
        assert spec is not None
        assert spec.min_volume == pytest.approx(MT5_MIN_LOTS[mt5_symbol])
        assert spec.volume_step == pytest.approx(MT5_LOT_STEPS[mt5_symbol])
        assert spec.units_per_lot == pytest.approx(
            MT5_CONTRACT_SIZES[mt5_symbol]
        )


def test_max_lot_below_the_volume_step_warns(caplog):
    # A strategy max_lot under the broker step floors every fixed-risk
    # entry to 0 on the rule's grid — the resolution-time WARNING is the
    # only signal, so pin it.
    _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
            "max_lot": 0.005,
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    )
    assert "below the broker volume_step" in caplog.text


# ─── Resolved grid provenance reaches result meta ────────────────────────────


def test_resolved_grid_and_provenance_reach_result_meta():
    # S-6: ``meta.data["rules"]`` carries the resolved grid and where each
    # field came from, keyed by symbol, so ruled runs are comparable
    # from the result alone.
    engine = _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    grid = engine._build_result().meta.data["rules"]["broker_volume"]["EURUSD"]
    assert grid["mode"] == "refuse"
    assert grid["min_volume"] == pytest.approx(0.01)
    assert grid["volume_step"] == pytest.approx(0.01)
    assert grid["sources"] == {"min_volume": "spec", "volume_step": "spec"}


def test_no_rules_leaves_result_meta_unchanged():
    engine = _engine({"fixed_risk_amount": 500.0})
    assert "rules" not in engine._build_result().meta.data


# ─── B-1: a RiskEngine rejection is not a broker-volume event ────────────────


def _flat_bars(count: int, price: float = 100.0) -> list[tuple[float, float, float, float]]:
    return [(price, price + 0.2, price - 0.2, price) for _ in range(count)]


def _ohlcv_frame(bars: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    stamps = pd.date_range("2024-01-01", periods=len(bars), freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "open": [bar[0] for bar in bars],
            "high": [bar[1] for bar in bars],
            "low": [bar[2] for bar in bars],
            "close": [bar[3] for bar in bars],
            "volume": [1000.0] * len(bars),
        }
    )


def _run_entries(
    data: pd.DataFrame,
    entries: dict[int, dict],
    *,
    direction: str = "LONG",
    **config_overrides,
):
    """``engine.run`` on a signals frame: ``entries`` at the given bars."""

    def strategy_fn(df: pd.DataFrame, params: dict):
        out = pd.DataFrame(index=df.index)
        out["entries"] = False
        out["exits"] = False
        out["direction"] = direction
        keys = sorted({key for fields in entries.values() for key in fields})
        for key in keys:
            out[key] = pd.Series(index=df.index, dtype=object)
        for idx, fields in entries.items():
            out.loc[idx, "entries"] = True
            for key, value in fields.items():
                out.loc[idx, key] = value
        return out

    config = {
        "strategy_name": "test",
        "symbols": ["EURUSD"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-10",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": {"fees": "zero", "slippage": "none"},
    }
    config.update(config_overrides)
    engine = TradeEngine(BacktestConfig(**config), symbol="EURUSD")
    return engine.run(data, strategy_fn)


def test_round_up_does_not_resurrect_a_missing_stop_rejection():
    # B-1: a RiskEngine ``missing_stop`` rejection returns position_size
    # 0 — ``round_up`` must NOT raise that zero to the broker minimum and
    # book a trade live would never take. NOTE: ``engine.run`` exercises
    # only the creation-time ESTIMATE here, where the rule is skipped by
    # design — this pins the observable contract (no trade, no refusal
    # count) but cannot detect removal of the RiskEngine gate itself;
    # the rule-active (fill-time) gate is pinned by
    # ``test_fill_time_risk_rejection_is_not_resurrected_or_counted``.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {}},
        reject_missing_stop=True,
        allow_fallback_stop=False,
        rules={
            "broker_volume": {
                "mode": "round_up",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    )
    assert result.trades == []
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_round_up_does_not_resurrect_a_max_positions_rejection():
    # B-1: the 6th entry hits ``max_positions`` (5 open); ``round_up``
    # must not raise the rejected zero to the minimum either. Like the
    # missing-stop case above this runs through ``engine.run``'s
    # creation-time estimate, where the rule is skipped — the
    # rule-active gate is pinned by
    # ``test_fill_time_risk_rejection_is_not_resurrected_or_counted``.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(10)),
        {i: {"sl_price": 90.0} for i in range(6)},
        rules={
            "broker_volume": {
                "mode": "round_up",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    )
    assert len(result.trades) == 5
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_refuse_does_not_count_a_missing_stop_rejection():
    # B-1: live refuses a missing stop on the RISK reason before any
    # volume check — the rejection is not a broker-volume refusal and
    # must not be counted as one. ``engine.run`` exercises the
    # creation-time estimate only (the rule is skipped there); the
    # rule-active refusal-count gate is pinned by
    # ``test_fill_time_risk_rejection_is_not_resurrected_or_counted``.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {}},
        reject_missing_stop=True,
        allow_fallback_stop=False,
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    )
    assert result.trades == []
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_refuse_does_not_count_a_cap_zeroed_size():
    # B-1: a zero produced by the leverage/free-margin clamp is a margin
    # rejection — live never reaches its volume check — so it is skipped
    # WITHOUT a broker_volume_refusals count.
    engine = _engine(
        {},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
        max_leverage=1e-9,
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == 0.0
    assert engine._broker_volume_refusals == 0


# ─── Pending-entry estimates and fill-time refusals ─────────────────────────


def test_pending_estimate_skips_the_rule_until_the_fill():
    # S-2: a pending order's creation-time size is only an estimate — the
    # rule binds at the fill re-size, not on the estimate. The pct-path
    # estimate (fallback stop ~2% of entry) lands below the 600 minimum
    # while the fill-time size (stop_distance 0.5) clears it: the order
    # must be created and filled with no refusal counted.
    bars = [
        *_flat_bars(1),
        # bar 1 trades through the 100.5 buy stop; low stays above the
        # 100.0 protective stop the fill synthesizes.
        (100.2, 101.0, 100.2, 100.8),
        *_flat_bars(4),
    ]
    result = _run_entries(
        _ohlcv_frame(bars),
        {
            0: {
                "entry_order_type": "stop",
                "entry_price": 100.5,
                "stop_distance": 0.5,
            }
        },
        max_leverage=5.0,
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 600.0,
                "volume_step": 1.0,
            }
        },
    )
    assert len(result.trades) == 1
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_pending_fill_refusal_counts_in_both_stats():
    # S-4: a pending order whose fill-time re-size lands below the broker
    # minimum is refused once — counted in broker_volume_refusals AND in
    # pending_entry_orders.skipped (the fill produced no trade).
    bars = [
        *_flat_bars(1),
        # bar 1 gaps through the 105 buy stop and fills at the 106 open;
        # the re-size against sl_price 100 gives distance 6 -> ~166.7,
        # below the 180 minimum.
        (106.0, 107.0, 105.5, 106.5),
        *_flat_bars(3),
    ]
    result = _run_entries(
        _ohlcv_frame(bars),
        {
            0: {
                "entry_order_type": "stop",
                "entry_price": 105.0,
                "sl_price": 100.0,
            }
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 180.0,
                "volume_step": 1.0,
            }
        },
    )
    assert result.trades == []
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 1
    pending = result.stats[PENDING_ENTRY_ORDERS_KEY]
    assert pending["skipped"] == 1
    assert pending["filled"] == 0


_TWO_SYMBOL_STRATEGY = '''
import pandas as pd

def generate_signals(df, params):
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[1] = True
    indicators = {"direction": pd.Series("LONG", index=df.index)}
    return entries, exits, indicators, []
'''


def test_native_adapter_sums_broker_volume_refusals_across_symbols(tmp_path):
    # S-3: the adapter sums per-symbol refusal counts and publishes the
    # key once for the run — a 2-symbol ruled run reports the total.
    from runner.engines.native_adapter import NativeAdapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    frame = _ohlcv_frame(_flat_bars(40))
    for symbol in ("AAA", "BBB"):
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h", frame, asset_class="forex"
        )
    strategy_path = tmp_path / "two_symbol_entry.py"
    strategy_path.write_text(_TWO_SYMBOL_STRATEGY)

    config = make_backtest_config(
        strategy_name="two_symbol_entry",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-10",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 10_000_000.0,
                "volume_step": 1.0,
            }
        },
        data_dir=str(tmp_path),
    )
    result = NativeAdapter().run(config, str(strategy_path))

    assert result.trades == []
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 2
    # S-6: both symbols' resolved grids and provenance reach result meta.
    grids = result.meta.data["rules"]["broker_volume"]
    assert set(grids) == {"AAA", "BBB"}
    assert grids["AAA"]["min_volume"] == pytest.approx(10_000_000.0)


# ─── Shared-equity replay grid (#431) ────────────────────────────────────────


def _replay_trade(
    trade_id: int,
    symbol: str,
    quantity: float,
    entry_time: str,
    exit_time: str,
    *,
    exit_price: float,
    grid: dict | None = None,
):
    from shared.models import Trade, TradeExit

    # LONG mark-to-market PnL the replay will re-derive from the legs:
    # (exit - entry) * qty. ``net_pnl`` left None so the replay's own
    # re-pricing is what reaches the shared-equity ledger.
    pnl = (exit_price - 100.0) * quantity
    meta = {
        "equity_at_entry": 100_000.0,
        "equity_proportional_sizing": True,
    }
    if grid is not None:
        meta["broker_volume"] = grid
        meta["unfloored_quantity"] = quantity
    return Trade(
        id=trade_id,
        symbol=symbol,
        direction="LONG",
        entry_time=entry_time,
        entry_price=100.0,
        quantity=quantity,
        exits=[
            TradeExit(
                time=exit_time,
                price=exit_price,
                quantity=quantity,
                pnl=pnl,
            )
        ],
        pnl=pnl,
        meta=meta,
    )


def _replay_pair(grid: dict, *, first_pnl: float):
    """A losing first trade then a ruled second trade sized at 100k equity.

    The first trade exits at ``100 + first_pnl / 1000`` on 1000 units so
    its realized PnL is exactly ``first_pnl``; the replay then re-scales
    the second trade's 2000 units by the shared equity that remains.
    """
    from runner.engines._shared import replay_shared_equity

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00",
        exit_price=100.0 + first_pnl / 1000.0,
    )
    second = _replay_trade(
        2, "BBB", 2000.0, "2024-01-03T00:00:00+00:00",
        "2024-01-04T00:00:00+00:00", exit_price=100.25, grid=grid,
    )
    return replay_shared_equity([first, second], 100_000.0)


def test_replay_refloor_keeps_the_rescaled_volume_on_the_broker_grid():
    # #431 (pre-mortem): the shared-equity re-scale is a raw equity ratio —
    # without a re-floor it publishes a volume off the broker grid. A
    # 2000-unit trade re-scaled to 1800 on a 1000-step grid lands on 1000.
    trades, _, summary = _replay_pair(
        {"mode": "refuse", "min_volume": 1000.0, "volume_step": 1000.0},
        first_pnl=-10_000.0,
    )
    assert len(trades) == 2
    assert trades[1].quantity == pytest.approx(1000.0)
    assert trades[1].exits[0].quantity == pytest.approx(1000.0)
    assert summary["broker_volume_dropped"] == 0


def test_replay_refuse_drops_a_trade_rescaled_below_the_minimum():
    # Same re-scale to 800 units — below the 1000 minimum. ``refuse`` is
    # live parity: the broker never books it, so the replay drops the
    # trade (and its PnL) instead of publishing a rejected volume.
    trades, _, summary = _replay_pair(
        {"mode": "refuse", "min_volume": 1000.0, "volume_step": 1000.0},
        first_pnl=-60_000.0,
    )
    assert [t.id for t in trades] == [1]
    assert summary["broker_volume_dropped"] == 1


def test_replay_round_up_lifts_a_rescaled_sub_minimum_to_the_minimum():
    # ``round_up`` mirrors the sizing path's pre-cap raise: a re-scaled
    # sub-minimum volume is lifted to the (grid-aligned) minimum.
    trades, _, summary = _replay_pair(
        {"mode": "round_up", "min_volume": 1000.0, "volume_step": 1000.0},
        first_pnl=-60_000.0,
    )
    assert len(trades) == 2
    assert trades[1].quantity == pytest.approx(1000.0)
    assert summary["broker_volume_dropped"] == 0


@pytest.mark.parametrize(("first_pnl", "expected"), [(150_000.0, 1000.0), (350_000.0, 2000.0)])
def test_replay_rescales_a_raised_trade_from_its_risk_sized_volume(first_pnl, expected):
    # Sized at 500 units and raised to the 1000 minimum at the fill. The raise
    # was the broker's, not the risk model's, so grown equity scales the 500:
    # 2.5x gives 1250 -> 1000 (not 2500 -> 2000), 4.5x gives 2250 -> 2000.
    from runner.engines._shared import replay_shared_equity

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00",
        exit_price=100.0 + first_pnl / 1000.0,
    )
    second = _replay_trade(
        2, "BBB", 1000.0, "2024-01-03T00:00:00+00:00",
        "2024-01-04T00:00:00+00:00", exit_price=100.25,
        grid={"mode": "round_up", "min_volume": 1000.0, "volume_step": 1000.0},
    )
    second.meta["unfloored_quantity"] = 500.0

    trades, _, _ = replay_shared_equity([first, second], 100_000.0)

    assert trades[1].quantity == pytest.approx(expected)


def test_ruled_trade_meta_stamps_the_applied_grid():
    # The replay can only re-floor a quantity whose grid it knows — every
    # ruled position carries the applied grid (mode/min/step, in the
    # quantity's own unit) on ``meta["broker_volume"]``.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"sl_price": 99.0}},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 500.0,
                "volume_step": 100.0,
            }
        },
    )
    assert result.trades
    stamp = result.trades[0].meta["broker_volume"]
    assert stamp == {
        "mode": "refuse",
        "min_volume": 500.0,
        "volume_step": 100.0,
    }


def test_unruled_trade_meta_carries_no_broker_volume_stamp():
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"sl_price": 99.0}},
    )
    assert result.trades
    assert "broker_volume" not in result.trades[0].meta


# ─── Mutation-testing gaps (surviving mutants on d248ac32) ───────────────────


def test_refuse_does_not_count_fixed_risk_cap_zeroed_size():
    # The fixed-risk branch distinguishes broker-grid-zeroed (count) from
    # cap-zeroed (don't count): a leverage clamp that floors a positive
    # grid size to 0 is a margin rejection, not a broker-volume refusal.
    engine = _engine(
        {
            "fixed_risk_amount": 50_000.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
        },
        rules={"broker_volume": {"mode": "refuse"}},
        max_leverage=1e-9,
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == 0.0
    assert engine._broker_volume_refusals == 0


def test_pct_path_post_cap_volume_is_refloored_to_the_grid():
    # The pct path's leverage clamp can cut the pre-cap grid size to a raw
    # equity/price ratio off the broker grid; the post-cap re-floor must
    # land the published volume back on it (1450 -> 1400 on a 100 step).
    engine = _engine(
        {},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 500.0,
                "volume_step": 100.0,
            }
        },
        risk_per_trade_pct=0.02,
        max_leverage=1.45,
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=99.0, direction="LONG"
    )
    assert quantity == pytest.approx(1400.0)
    assert engine._broker_volume_refusals == 0


def test_refuse_mode_rejects_a_snap_band_below_minimum():
    # ``round_up`` snaps a grid size an ulp below ``min_volume`` up to the
    # minimum; ``refuse`` compares exactly like live (``volume < min``) —
    # the same size is refused and counted, never traded at the minimum.
    engine = _engine(
        {
            "fixed_risk_amount": 5_000.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                # Off-grid minimum an ulp above the 0.01 grid multiple —
                # ``refuse`` is exempt from the whole-multiple rule.
                "min_volume": 0.010000000005,
                "volume_step": 0.01,
            }
        },
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == 0.0
    assert engine._broker_volume_refusals == 1


def test_replay_malformed_volume_stamp_raises_instead_of_nooping():
    # A stamp missing volume_step (or renamed) must fail loudly — a silent
    # no-op would publish off-grid volumes while reporting zero drops.
    from runner.engines._shared import replay_shared_equity

    trade = _replay_trade(
        1, "AAA", 2000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=100.25,
        grid={"mode": "refuse", "min_volume": 1000.0},
    )
    with pytest.raises(ValueError, match="broker_volume"):
        replay_shared_equity([trade], 100_000.0)


def test_replay_refuses_a_volume_grid_without_the_unfloored_size():
    """#806: re-scaling the floored fill would silently cost a step."""
    from runner.engines._shared import replay_shared_equity

    trade = _replay_trade(
        1, "AAA", 2000.0, "2024-01-01T00:00:00+00:00", "2024-01-02T00:00:00+00:00",
        exit_price=100.25,
        grid={"mode": "refuse", "min_volume": 1000.0, "volume_step": 1000.0},
    )
    del trade.meta["unfloored_quantity"]
    with pytest.raises(ValueError, match="unfloored_quantity"):
        replay_shared_equity([trade], 100_000.0)


def test_replay_refuse_still_drops_a_size_below_the_minimum_before_the_floor():
    """#806: 1,100 units filled 1,000. At 90 % equity they are 990, below it."""
    from runner.engines._shared import replay_shared_equity

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00", "2024-01-02T00:00:00+00:00",
        exit_price=90.0,
    )
    second = _replay_trade(
        2, "BBB", 1000.0, "2024-01-03T00:00:00+00:00", "2024-01-04T00:00:00+00:00",
        exit_price=100.25,
        grid={"mode": "refuse", "min_volume": 1000.0, "volume_step": 1000.0},
    )
    second.meta["unfloored_quantity"] = 1100.0
    trades, _, summary = replay_shared_equity([first, second], 100_000.0)

    assert [t.id for t in trades] == [1]
    assert summary["broker_volume_dropped"] == 1


def test_replay_drops_a_ruled_trade_on_negative_shared_equity():
    # Shared equity below zero makes the re-scaled volume negative —
    # floor_qty_to_step refuses negatives, so the replay drops the trade
    # instead of crashing the whole run.
    trades, _, summary = _replay_pair(
        {"mode": "refuse", "min_volume": 1000.0, "volume_step": 1000.0},
        first_pnl=-150_000.0,
    )
    assert [t.id for t in trades] == [1]
    assert summary["broker_volume_dropped"] == 1


# ─── Pre-mortem hardening on bf849970 ────────────────────────────────────────


def test_spec_table_suppression_logs_the_reason(caplog):
    # A suppressed spec table must say WHY — a silent suppression would
    # leave a fail-closed run unexplained.
    import logging

    with caplog.at_level(logging.INFO):
        with pytest.raises(ValueError, match="incomplete broker volume grid"):
            _engine({}, rules={"broker_volume": {"mode": "refuse"}})
    assert "spec table suppressed" in caplog.text
    assert "EURUSD" in caplog.text


def _run_stub_adapter(
    tmp_path, monkeypatch, *, stats, meta_data, symbols=("AAA",)
):
    """``NativeAdapter.run`` against a stub engine returning fixed output."""
    from types import SimpleNamespace

    import runner.engines.native_adapter as native_adapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    frame = _ohlcv_frame(_flat_bars(40))
    for symbol in symbols:
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h", frame, asset_class="forex"
        )
    strategy_path = tmp_path / "two_symbol_entry.py"
    strategy_path.write_text(_TWO_SYMBOL_STRATEGY)

    class _StubEngine:
        def __init__(self, *args, **kwargs):
            self.slippage_model = SimpleNamespace(describe=lambda: {})

        def run(self, data, strategy_fn):
            return SimpleNamespace(
                stats=stats,
                meta=SimpleNamespace(data=meta_data),
                trades=[],
                drawings=[],
            )

    monkeypatch.setattr(native_adapter, "TradeEngine", _StubEngine)

    config = make_backtest_config(
        strategy_name="two_symbol_entry",
        symbols=list(symbols),
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-10",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 1.0,
                "volume_step": 1.0,
            }
        },
        data_dir=str(tmp_path),
    )
    return native_adapter.NativeAdapter().run(config, str(strategy_path))


def test_adapter_requires_the_refusals_key_when_rule_configured(
    tmp_path, monkeypatch
):
    # Pre-mortem: a publish-guard regression that drops
    # BROKER_VOLUME_REFUSALS_KEY must not read as zero refusals — the
    # adapter raises instead of summing a missing key as 0.
    with pytest.raises(RuntimeError, match="broker_volume_refusals"):
        _run_stub_adapter(
            tmp_path,
            monkeypatch,
            stats={},
            meta_data={"rules": {"broker_volume": {"AAA": {}}}},
        )


def test_adapter_requires_published_rule_provenance(tmp_path, monkeypatch):
    # Pre-mortem: a configured rule the engine never resolved/published
    # must fail loudly — an absent ``meta.data["rules"]`` entry would
    # otherwise read as a rule-clean run.
    with pytest.raises(RuntimeError, match="did not publish"):
        _run_stub_adapter(
            tmp_path,
            monkeypatch,
            stats={BROKER_VOLUME_REFUSALS_KEY: 0},
            meta_data={},
        )


def test_adapter_refuses_a_non_integer_refusals_stat(tmp_path, monkeypatch):
    # Code-review: a corrupted (non-int) refusal counter must not be
    # warned-and-zeroed — result integrity is fail-closed.
    with pytest.raises(RuntimeError, match="not an int"):
        _run_stub_adapter(
            tmp_path,
            monkeypatch,
            stats={BROKER_VOLUME_REFUSALS_KEY: "many"},
            meta_data={"rules": {"broker_volume": {"AAA": {}}}},
        )


def test_adapter_publishes_dropped_key_only_for_multi_symbol(
    tmp_path, monkeypatch
):
    # The replay drop counter exists only when the shared-equity replay
    # runs (``len(symbols) > 1``) — pin the presence asymmetry so a
    # consumer knows to ``.get()`` it.
    from runner.engines.contract import BROKER_VOLUME_DROPPED_KEY

    meta_rules = {
        "rules": {"broker_volume": {symbol: {} for symbol in ("AAA", "BBB")}}
    }
    stats = {BROKER_VOLUME_REFUSALS_KEY: 0}
    multi = _run_stub_adapter(
        tmp_path / "multi",
        monkeypatch,
        stats=dict(stats),
        meta_data=meta_rules,
        symbols=("AAA", "BBB"),
    )
    assert multi.stats[BROKER_VOLUME_DROPPED_KEY] == 0

    single = _run_stub_adapter(
        tmp_path / "single",
        monkeypatch,
        stats=dict(stats),
        meta_data={"rules": {"broker_volume": {"AAA": {}}}},
    )
    assert BROKER_VOLUME_DROPPED_KEY not in single.stats


def test_replay_fine_volume_step_survives_the_quantity_rounding():
    # Pre-mortem: ``round(quantity, 4)`` would push a broker step finer
    # than 1e-4 back off the grid the replay just enforced. A 0.00003
    # step must keep its full precision: 0.123457 re-floors to
    # 4115 * 0.00003 = 0.12345, which round(..., 4) would publish as
    # 0.1235 — off the broker grid.
    from runner.engines._shared import replay_shared_equity

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=100.0,
    )
    second = _replay_trade(
        2, "BBB", 0.123457, "2024-01-03T00:00:00+00:00",
        "2024-01-04T00:00:00+00:00", exit_price=100.25,
        grid={
            "mode": "refuse",
            "min_volume": 0.00003,
            "volume_step": 0.00003,
        },
    )
    trades, _, summary = replay_shared_equity([first, second], 100_000.0)
    assert len(trades) == 2
    quantity = trades[1].quantity
    assert quantity == pytest.approx(0.12345)
    steps = quantity / 0.00003
    assert steps == pytest.approx(round(steps))
    assert summary["broker_volume_dropped"] == 0


def test_refuse_mode_trades_a_size_exactly_on_the_minimum():
    # Live parity is ``volume < min`` — a size landing exactly on the
    # broker minimum trades; only a strictly-below size is refused.
    # (Mutation gap: ``<=`` would refuse the boundary size.)
    engine = _engine(
        {
            "fixed_risk_amount": 5_000.0,
            "tick_size": 0.00001,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    )
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )
    assert quantity == pytest.approx(0.01)
    assert engine._broker_volume_refusals == 0


def test_market_order_binds_the_rule_at_the_fill_not_the_estimate():
    # Code-review BLOCKER: a MARKET order's creation-time size is an
    # estimate priced at the signal bar's close — the fill re-sizes at
    # the next open. A gap that shrinks the stop distance must let an
    # estimate-below-minimum order fill: the rule binds only at the
    # fill price, exactly like live sizing once at submission.
    # Estimate: close 100, sl 90 -> distance 10 -> ~100 units < 600.
    # Fill: open 91.5, sl 90 -> distance 1.5 -> ~666 units >= 600.
    bars = [
        *_flat_bars(1),
        (91.5, 92.0, 91.2, 91.7),
        *_flat_bars(4),
    ]
    result = _run_entries(
        _ohlcv_frame(bars),
        {0: {"sl_price": 90.0}},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 600.0,
                "volume_step": 1.0,
            }
        },
    )
    assert len(result.trades) == 1
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_broker_volume_rule_model_rejects_non_positive_fields():
    # Mutation gap: the pydantic ``gt=0`` constraints reject a
    # non-positive grid at spec load, before any engine runs.
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        BrokerVolumeRule(mode="refuse", min_volume=0.0)
    with pytest.raises(ValidationError):
        BrokerVolumeRule(mode="refuse", volume_step=-0.01)


def test_replay_rejects_an_unknown_stamp_mode():
    # Mutation gap: a stamp whose mode is neither refuse nor round_up
    # must fail loudly like any other malformed stamp.
    from runner.engines._shared import replay_shared_equity

    trade = _replay_trade(
        1, "AAA", 2000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=100.25,
        grid={"mode": "clamp", "min_volume": 1000.0, "volume_step": 1000.0},
    )
    with pytest.raises(ValueError, match="broker_volume"):
        replay_shared_equity([trade], 100_000.0)


def test_non_lot_run_on_a_spec_symbol_warns_about_base_unit_grid(caplog):
    # Pre-mortem: on a spec-table symbol that is NOT lot-denominated, the
    # resolved grid applies verbatim in base units — lot-convention
    # overrides (0.01) would enforce ~units_per_lot× too little while the
    # result still claims the broker grid. The resolution must warn.
    import logging

    with caplog.at_level(logging.WARNING):
        _engine(
            {},
            rules={
                "broker_volume": {
                    "mode": "refuse",
                    "min_volume": 0.01,
                    "volume_step": 0.01,
                }
            },
        )
    assert "applies VERBATIM in base units" in caplog.text


def test_lot_run_on_a_spec_symbol_does_not_warn_about_base_units(caplog):
    # The same warning must NOT fire when the run IS lot-denominated —
    # the pct path then applies the converted copy, not verbatim units.
    import logging

    with caplog.at_level(logging.WARNING):
        _engine(
            {
                "fixed_risk_amount": 500.0,
                "tick_value": 1.0,
                "tick_size": 0.00001,
            },
            rules={"broker_volume": {"mode": "refuse"}},
        )
    assert "applies VERBATIM in base units" not in caplog.text


def test_unlisted_symbol_non_lot_run_warns_about_base_unit_grid(caplog):
    # Pre-mortem: the base-unit warning must not depend on a spec-table
    # entry — an unlisted symbol (GBPUSD) has no verified lot convention,
    # so lot-style overrides on a non-lot run are just as ambiguous.
    import logging

    config = {
        "strategy_name": "test",
        "symbols": ["GBPUSD"],
        "timeframe": "1m",
        "start_date": "2024-01-01",
        "end_date": "2024-01-02",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": {"fees": "zero", "slippage": "none"},
        "rules": {
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    }
    with caplog.at_level(logging.WARNING):
        TradeEngine(BacktestConfig(**config), symbol="GBPUSD")
    assert "applies VERBATIM in base units" in caplog.text


def test_fill_time_risk_rejection_is_not_resurrected_or_counted():
    """The pct-path RiskEngine gate must hold on the fill-time call.

    ``creation_estimate=False`` is the fill-time signature — the rule is
    active there, but a RiskEngine rejection must return 0 BEFORE the
    rule block: ``round_up`` must not resurrect the rejected size at the
    broker minimum and ``refuse`` must not count it as a volume refusal
    (mutation survivors on ``d8f6c49f``: removing the gate either way
    survived the suite because every existing rejection test exercises
    only the creation-time estimate, where the rule is already skipped).
    """
    from runner.engine_pkg.orders import Position
    from runner.engine_pkg.trading_engine import TRADE_ENGINE_MAX_POSITIONS

    for mode in ("round_up", "refuse"):
        engine = _engine(
            {},
            rules={
                "broker_volume": {
                    "mode": mode,
                    "min_volume": 500.0,
                    "volume_step": 100.0,
                }
            },
        )
        # Fill-time state: the book is full, so RiskEngine rejects the
        # sizing decision on ``max_positions`` — exactly what a fill-time
        # re-size sees when positions opened between creation and fill.
        for i in range(TRADE_ENGINE_MAX_POSITIONS):
            engine.positions.append(
                Position(
                    symbol="EURUSD",
                    direction="LONG",
                    entry_index=i,
                    entry_time="2024-01-01T00:00:00+00:00",
                    entry_price=100.0,
                    order_type="market",
                    quantity=1.0,
                    remaining_qty=1.0,
                    stop_loss=90.0,
                )
            )
        quantity = engine._calculate_position_size(
            entry_price=100.0, stop_loss_price=99.0, direction="LONG"
        )
        assert quantity == 0.0, mode
        assert engine._broker_volume_refusals == 0, mode


def test_unit_ambiguous_grid_is_flagged_in_result_meta():
    """The warn-only unit ambiguity must also reach ``result.json``.

    A consumer of ``meta.data["rules"]`` — not only the WARNING log —
    needs to see that the applied grid may be lot-convention values
    enforced verbatim in base units (pre-mortem on ``d8f6c49f``).
    """
    ambiguous = _engine(
        {},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    )
    entry = ambiguous._build_result().meta.data["rules"]["broker_volume"][
        "EURUSD"
    ]
    assert entry["unit_ambiguous"] is True

    # Lot-denominated: fixed-risk sizing with the declared MT5 tick pair
    # converts the grid (``pip_value == units_per_lot``), so the applied
    # unit is unambiguous and the flag stays absent.
    lot = _engine(
        {
            "fixed_risk_amount": 500.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
            }
        },
    )
    entry = lot._build_result().meta.data["rules"]["broker_volume"]["EURUSD"]
    assert "unit_ambiguous" not in entry


def test_shadowed_lot_params_are_never_validated_when_the_rule_binds():
    """Code-review BLOCKER on ``5955f978``: validate-then-shadow.

    The spec-shadow warning resolved the strategy's ``min_lot``/
    ``lot_step`` through ``_sizing_value`` even though the spec table
    wins — a malformed-but-unused value crashed engine construction,
    and the sizing paths validated the same shadowed params before
    overwriting them with the rule grid. A ruled run must size on the
    resolved grid without ever reading the shadowed values.
    """
    # Fixed-risk path: spec table binds (declared MT5 tick pair), the
    # strategy's lot params are malformed and shadowed.
    engine = _engine(
        {
            "fixed_risk_amount": 5000.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
            "min_lot": "not-a-number",
            "lot_step": -1,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    grid = engine._broker_volume
    assert grid.min_volume == pytest.approx(0.01)
    assert grid.volume_step == pytest.approx(0.01)
    assert grid.sources["min_volume"].startswith("spec")
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=99.0, direction="LONG"
    )
    assert quantity == pytest.approx(0.05)

    # Pct path: the rule grid shadows ``lot_step`` the same way.
    pct_engine = _engine(
        {"lot_step": "junk"},
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 500.0,
                "volume_step": 100.0,
            }
        },
    )
    assert pct_engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=99.0, direction="LONG"
    ) == pytest.approx(1000.0)


def test_replay_exit_legs_scale_with_the_floored_position():
    """Exit legs are bookkeeping: they scale with the position, not the grid.

    Flooring each leg independently can zero a sub-step partial leg —
    erasing its PnL — and break ``sum(legs) == quantity`` (pre-mortem on
    ``dda27fa9``). Legs keep the legacy 4-decimal round; the invariant
    is that they track the floored position quantity and preserve PnL.
    """
    from runner.engines._shared import replay_shared_equity
    from shared.models import TradeExit

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=100.0,
    )
    second = _replay_trade(
        2, "BBB", 0.146, "2024-01-03T00:00:00+00:00",
        "2024-01-04T00:00:00+00:00", exit_price=100.25,
        grid={
            "mode": "refuse",
            "min_volume": 0.01,
            "volume_step": 0.01,
        },
    )
    # Split into a sub-step partial leg (0.005 < the 0.01 broker step —
    # flooring it independently would publish quantity 0 and erase its
    # PnL) plus the final leg; quantities sum to the position.
    second.exits = [
        TradeExit(
            time="2024-01-04T00:00:00+00:00",
            price=100.1,
            quantity=0.005,
            pnl=0.0,
        ),
        TradeExit(
            time="2024-01-04T12:00:00+00:00",
            price=100.25,
            quantity=0.141,
            pnl=0.0,
        ),
    ]
    trades, _, _ = replay_shared_equity([first, second], 100_000.0)
    assert len(trades) == 2
    replayed = trades[1]
    leg_sum = sum(float(leg.quantity or 0.0) for leg in replayed.exits)
    # Both legs survive the re-scale (neither floors to zero) and track
    # the floored position quantity within the 4-decimal round.
    assert all(float(leg.quantity or 0.0) > 0 for leg in replayed.exits)
    assert leg_sum == pytest.approx(replayed.quantity, abs=1e-3)
    # PnL is re-derived from the scaled legs, not erased with a leg.
    assert replayed.pnl == pytest.approx(
        sum(float(leg.pnl or 0.0) for leg in replayed.exits), abs=0.02
    )


def test_replay_nan_shared_equity_drops_the_ruled_trade():
    """Code-review SHOULD-FIX on ``cb21d6a7``: NaN must not crash replay.

    A NaN leg PnL propagates into ``shared`` equity; the next ruled
    proportional trade's re-scale is then NaN, which ``new_qty <= 0``
    cannot catch (NaN comparisons are False) and ``floor_qty_to_step``
    would reject with ``ValueError`` — failing the whole multi-symbol
    run. The trade must drop like a non-positive re-scale instead.
    """
    from runner.engines._shared import replay_shared_equity

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=float("nan"),
    )
    second = _replay_trade(
        2, "BBB", 2000.0, "2024-01-03T00:00:00+00:00",
        "2024-01-04T00:00:00+00:00", exit_price=100.25,
        grid={
            "mode": "refuse",
            "min_volume": 0.01,
            "volume_step": 0.01,
        },
    )
    trades, _, summary = replay_shared_equity([first, second], 100_000.0)
    assert len(trades) == 1
    assert trades[0].id == 1
    assert summary["broker_volume_dropped"] == 1


def test_broker_volume_refuse_guard_raises_without_a_rule():
    """Mutation gap on ``dda27fa9``: the refusal guard must fail closed.

    ``_broker_volume_refuse`` is only reachable with a resolved rule
    today, but if a future path bypassed that check a ``return 0.0``
    mutant would silently swallow the refusal — the RuntimeError is
    the last line of defense and must actually raise.
    """
    engine = _engine({})
    with pytest.raises(RuntimeError, match="no resolved rule"):
        engine._broker_volume_refuse(1.0, "LONG")


def test_replay_refloor_uses_the_step_not_the_minimum():
    """Mutation gap on ``dda27fa9``: floor to ``volume_step``, not min.

    All MT5-verified grids have ``min_volume == volume_step``, which
    masks a swap of the two arguments to ``floor_qty_to_step``. A
    broker grid with distinct values (min 0.05, step 0.01) re-scales
    0.146 -> 0.073 and must floor to 0.07 — flooring by the minimum
    would publish 0.05, a volume the step grid cannot express.
    """
    from runner.engines._shared import replay_shared_equity

    trade = _replay_trade(
        1, "AAA", 0.146, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=100.25,
        grid={
            "mode": "refuse",
            "min_volume": 0.05,
            "volume_step": 0.01,
        },
    )
    # Shared equity is half the recorded basis, so the re-scale halves
    # the quantity: 0.146 -> 0.073 -> floor(0.01) = 0.07.
    trade.meta["equity_at_entry"] = 200_000.0
    trades, _, summary = replay_shared_equity([trade], 100_000.0)
    assert len(trades) == 1
    assert trades[0].quantity == pytest.approx(0.07)
    assert summary["broker_volume_dropped"] == 0


# ─── B-2: the creation estimate never reads shadowed strategy lot params ─────


def test_shadowed_lot_step_does_not_zero_the_creation_estimate():
    # B-2 (failing-first): under a configured rule the creation-time
    # estimate must not read the strategy's shadowed ``lot_step`` — a
    # strategy grid coarser than the rule's floored the raw 0.05 estimate
    # to 0, so ``_create_order`` never saw the order: 0 trades AND 0
    # refusals, while live would submit 0.05 lots. EURUSD is
    # lot-denominated (spec grid 0.01/0.01), fixed-risk sizing with a
    # 1.0 stop distance sizes 5000 / 1.0 * 1e-5 = 0.05.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"sl_price": 99.0}},
        parameters={
            "fees": "zero",
            "slippage": "none",
            "fixed_risk_amount": 5000.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
            "cap_fixed_risk_by_leverage": False,
            "lot_step": 1.0,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    assert len(result.trades) == 1
    assert result.trades[0].quantity == pytest.approx(0.05)
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_shadowed_min_lot_does_not_crash_the_creation_estimate():
    # B-2 (failing-first): same shadowing on ``min_lot`` — a malformed
    # value the rule shadows must not be validated on the fixed-risk
    # creation estimate (``ValueError: min_lot must be a number``
    # aborted the whole run before the fix).
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"sl_price": 99.0}},
        parameters={
            "fees": "zero",
            "slippage": "none",
            "fixed_risk_amount": 5000.0,
            "tick_value": 1.0,
            "tick_size": 0.00001,
            "cap_fixed_risk_by_leverage": False,
            "min_lot": "not-a-number",
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )
    assert len(result.trades) == 1
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_shadowed_lot_step_does_not_crash_the_pct_creation_estimate():
    # B-2 (failing-first): the pct path has the same pattern — a junk
    # ``lot_step`` shadowed by explicit rule overrides (the pct path
    # cannot use the lot-denominated spec table) must not be read on the
    # creation estimate either.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"sl_price": 99.0}},
        parameters={
            "fees": "zero",
            "slippage": "none",
            "lot_step": "junk",
        },
        rules={
            "broker_volume": {
                "mode": "refuse",
                "min_volume": 500.0,
                "volume_step": 100.0,
            }
        },
    )
    assert len(result.trades) == 1
    assert result.stats[BROKER_VOLUME_REFUSALS_KEY] == 0


def test_rule_free_replay_summary_keeps_the_pre_rule_key_set():
    # S-B: ``broker_volume_dropped`` is published only when a trade
    # carried the ``meta["broker_volume"]`` stamp — a rule-free
    # multi-symbol replay keeps the pre-#431 ``shared_equity`` summary
    # key set so ``result.json`` stays byte-identical.
    from runner.engines._shared import replay_shared_equity

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=100.0,
    )
    second = _replay_trade(
        2, "BBB", 2000.0, "2024-01-03T00:00:00+00:00",
        "2024-01-04T00:00:00+00:00", exit_price=100.25,
    )
    trades, _, summary = replay_shared_equity([first, second], 100_000.0)
    assert len(trades) == 2
    assert set(summary) == {
        "shared_equity",
        "symbols_traded",
        "peak_open_notional_usd",
        "peak_exposure_pct",
    }


def test_every_declared_rule_lists_its_stats_keys():
    # #431: ``NativeAdapter`` enforces a configured rule's stats keys from
    # ``contract.RULE_STAT_KEYS`` by INDEX, so a rule declared in
    # ``supported_rule_names`` but missing from the table would raise at
    # run time. This pins the two sets as equal, so adding a rule fails
    # here instead of on the first ruled run.
    from runner.engines.contract import RULE_STAT_KEYS
    from runner.engines.native_adapter import NativeAdapter

    assert set(NativeAdapter.supported_rule_names) == set(RULE_STAT_KEYS)


# ─── #431: shared rule-set helpers for the entry points ─────────────────────


def test_normalize_rule_set_treats_an_empty_section_as_no_rules():
    from runner.engines.rules import BacktestRuleSet, normalize_rule_set

    assert normalize_rule_set(None) is None
    assert normalize_rule_set({}) is None
    assert normalize_rule_set(BacktestRuleSet()) is None
    ruled = normalize_rule_set({"loss_breaker": {}})
    assert isinstance(ruled, BacktestRuleSet)
    assert ruled.loss_breaker is not None


def test_canonical_rule_set_resolves_defaults_and_drops_unset_rules():
    from runner.engines.rules import canonical_rule_set

    assert canonical_rule_set({}) is None
    canonical = canonical_rule_set({"broker_volume": {"volume_step": 0.01}})
    assert canonical == {
        "broker_volume": {"mode": "refuse", "min_volume": None, "volume_step": 0.01}
    }
    spelled_out = {"broker_volume": {"mode": "refuse", "volume_step": 0.01}}
    assert canonical_rule_set(spelled_out) == canonical


@pytest.mark.parametrize("raw", ["", "   ", None, "{}"])
def test_parse_rules_arg_blank_or_empty_is_rule_free(raw):
    from runner.engines.rules import parse_rules_arg

    assert parse_rules_arg(raw) is None


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ("{not json", "--rules must be a JSON object"),
        ('["broker_volume"]', "--rules must decode to a JSON object"),
        ('{"broker_volum": {}}', "broker_volum"),
        ('{"broker_volume": {"mode": "upscale"}}', "mode"),
    ],
)
def test_parse_rules_arg_refuses_anything_it_cannot_apply(raw, match):
    from runner.engines.rules import parse_rules_arg

    with pytest.raises(ValueError, match=match):
        parse_rules_arg(raw)


def test_parse_rules_arg_round_trips_the_canonical_form():
    import json

    from runner.engines.rules import canonical_rule_set, parse_rules_arg

    rules = {"loss_breaker": {"daily_loss_fraction": 0.02, "flatten_on_trip": True}}
    canonical = canonical_rule_set(rules)
    assert canonical_rule_set(parse_rules_arg(json.dumps(canonical))) == canonical


# ─── #746: the strategy's own ``lot_step`` grid from order to replay ─────────


def test_lot_step_does_not_drop_a_fixed_risk_order_at_its_estimate():
    # A ``stop_distance``-only fixed-risk order is estimated on the pct path
    # (0.5% of 100k / 2% fallback stop = below one 1000 step) and sized by
    # the fixed-risk branch at the fill: 2000 / 1.0 = 2000 units.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"stop_distance": 1.0}},
        parameters={
            "fees": "zero",
            "slippage": "none",
            "fixed_risk_amount": 2000.0,
            "cap_fixed_risk_by_leverage": False,
            "lot_step": 1000.0,
        },
        risk_per_trade_pct=0.005,
    )
    assert [t.quantity for t in result.trades] == [pytest.approx(2000.0)]


def test_a_fixed_risk_order_records_its_size_from_before_the_floor():
    # 2900 / 1.0 = 2900 units, floored to two steps of 1000. The shared-equity
    # replay re-scales the size from before the floor.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"stop_distance": 1.0}},
        parameters={
            "fees": "zero",
            "slippage": "none",
            "fixed_risk_amount": 2900.0,
            "cap_fixed_risk_by_leverage": False,
            "lot_step": 1000.0,
        },
        risk_per_trade_pct=0.005,
    )
    assert [t.quantity for t in result.trades] == [pytest.approx(2000.0)]
    assert result.trades[0].meta["unfloored_quantity"] == pytest.approx(2900.0)


def test_a_round_up_order_records_its_size_from_before_the_minimum():
    # 500 / 1.0 = 500 units, raised to the broker minimum of 1000. The replay
    # applies the minimum itself, so it needs the 500.
    result = _run_entries(
        _ohlcv_frame(_flat_bars(8)),
        {0: {"stop_distance": 1.0}},
        parameters={
            "fees": "zero",
            "slippage": "none",
            "fixed_risk_amount": 500.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {
                "mode": "round_up", "min_volume": 1000.0, "volume_step": 1000.0,
            }
        },
    )
    assert [t.quantity for t in result.trades] == [pytest.approx(1000.0)]
    assert result.trades[0].meta["unfloored_quantity"] == pytest.approx(500.0)


def test_lot_step_binds_a_percent_risk_order_at_the_fill_not_the_estimate():
    # The signal bar closes at 100.1 (1% / 1.1 = 909 units, below one step);
    # the next open is 99.9 (1111 units), so the broker takes 1000.
    bars = _flat_bars(8)
    frame = _ohlcv_frame(bars)
    frame.loc[0, "close"] = 100.1
    frame.loc[1, "open"] = 99.9
    result = _run_entries(
        frame,
        {0: {"sl_price": 99.0}},
        parameters={"fees": "zero", "slippage": "none", "lot_step": 1000.0},
        max_leverage=10.0,
    )
    assert [t.quantity for t in result.trades] == [pytest.approx(1000.0)]
    assert result.trades[0].meta["lot_step"] == 1000.0


def _replay_lot_step_pair(
    first_pnl: float, *, stamp: object = 1000.0, unfloored: object = 2000.0
):
    from runner.engines._shared import replay_shared_equity

    first = _replay_trade(
        1, "AAA", 1000.0, "2024-01-01T00:00:00+00:00",
        "2024-01-02T00:00:00+00:00", exit_price=100.0 + first_pnl / 1000.0,
    )
    second = _replay_trade(
        2, "BBB", 2000.0, "2024-01-03T00:00:00+00:00",
        "2024-01-04T00:00:00+00:00", exit_price=100.25,
    )
    for trade, size in ((first, 1000.0), (second, unfloored)):
        trade.meta["lot_step"] = stamp
        trade.meta["unfloored_quantity"] = size
    return replay_shared_equity([first, second], 100_000.0)


def test_replay_refloors_a_rescaled_size_onto_the_lot_step():
    trades, _, summary = _replay_lot_step_pair(-10_000.0)
    assert [t.quantity for t in trades] == [1000.0, 1000.0]  # 1800 re-scaled
    assert trades[1].pnl == pytest.approx(250.0)
    assert summary["lot_step_dropped"] == 0


@pytest.mark.parametrize("first_pnl", [-60_000.0, -100_000.0, -110_000.0])
def test_replay_drops_a_trade_rescaled_below_one_lot_step(first_pnl):
    trades, _, summary = _replay_lot_step_pair(first_pnl)
    assert [t.id for t in trades] == [1]
    assert summary["lot_step_dropped"] == 1


@pytest.mark.parametrize("stamp", ["junk", 0.0, float("nan")])
def test_replay_refuses_a_malformed_lot_step_stamp(stamp):
    with pytest.raises(ValueError, match="lot_step"):
        _replay_lot_step_pair(0.0, stamp=stamp)


def test_replay_floors_the_size_from_before_the_fill_time_floor():
    # 2,900 units were floored to 2,000 at the fill. With 90 % of the equity
    # they are 2,610, which still pays for two steps.
    trades, _, summary = _replay_lot_step_pair(-10_000.0, unfloored=2900.0)
    assert [t.quantity for t in trades] == [1000.0, 2000.0]
    assert summary["lot_step_dropped"] == 0


@pytest.mark.parametrize("unfloored", [None, "junk", 0.0, float("nan"), True])
def test_replay_refuses_a_lot_step_stamp_without_the_unfloored_size(unfloored):
    with pytest.raises(ValueError, match="unfloored_quantity"):
        _replay_lot_step_pair(0.0, unfloored=unfloored)


_LOSS_THEN_ENTRY_STRATEGY = """
import pandas as pd

def generate_signals(df, params):
    first = df["close"].iloc[2] != 100.0
    entries = pd.Series(False, index=df.index)
    exits = pd.Series(False, index=df.index)
    entries.iloc[1 if first else 10] = True
    exits.iloc[4 if first else 20] = True
    indicators = {"direction": pd.Series("LONG", index=df.index)}
    return entries, exits, indicators, []
"""


@pytest.mark.parametrize(
    ("lot_step", "loss", "expected"),
    [(300.0, 30.0, 300.0), (200.0, 40.0, 400.0), (100.0, 50.0, 400.0)],
)
def test_a_small_shared_loss_does_not_cost_a_whole_lot_step(
    tmp_path, lot_step, loss, expected
):
    """From the order to the replay: BBB is sized 500 units before the floor.

    After AAA's loss it is 499.75 to 499.85, which still pays for ``expected``.
    """
    from runner.engines.contract import LOT_STEP_DROPPED_KEY
    from runner.engines.native_adapter import NativeAdapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    first_qty = {300.0: 300.0, 200.0: 400.0, 100.0: 500.0}[lot_step]
    low = 100.0 - loss / first_qty
    falling = [(100.0, 100.2, low, low if i == 2 else 100.0) for i in range(3)]
    falling += [(low, low + 0.2, low - 0.2, low)] * 37
    for symbol, bars in (("AAA", falling), ("BBB", _flat_bars(40))):
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h", _ohlcv_frame(bars), asset_class="forex"
        )
    strategy_path = tmp_path / "loss_then_entry.py"
    strategy_path.write_text(_LOSS_THEN_ENTRY_STRATEGY)
    config = make_backtest_config(
        strategy_name="loss_then_entry",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-10",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none", "lot_step": lot_step},
        data_dir=str(tmp_path),
    )

    result = NativeAdapter().run(config, str(strategy_path))

    by_symbol = {t.symbol: t for t in result.trades}
    assert by_symbol["AAA"].pnl == pytest.approx(-loss, abs=0.01)
    assert by_symbol["BBB"].quantity == expected
    assert result.stats[LOT_STEP_DROPPED_KEY] == 0


@pytest.mark.parametrize(
    ("mode", "step", "filled"),
    [("refuse", 300.0, 300.0), ("refuse", 200.0, 400.0), ("round_up", 200.0, 400.0)],
)
@pytest.mark.parametrize(
    "sizing", [{}, {"fixed_risk_amount": 1000.0, "cap_fixed_risk_by_leverage": True}]
)
def test_a_small_shared_loss_does_not_cost_a_whole_broker_volume_step(
    tmp_path, mode, step, filled, sizing
):
    """#806: like the ``lot_step`` case above, for the ``broker_volume`` rule.

    BBB is sized 500 units before the floor. After AAA's loss of 30 or 40 it is
    499.8 units, which still pays for what it filled.
    """
    from runner.engines.native_adapter import NativeAdapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    falling = [(100.0, 100.2, 99.9, 99.9 if i == 2 else 100.0) for i in range(3)]
    falling += [(99.9, 100.1, 99.7, 99.9)] * 37
    for symbol, bars in (("AAA", falling), ("BBB", _flat_bars(40))):
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h", _ohlcv_frame(bars), asset_class="forex"
        )
    strategy_path = tmp_path / "loss_then_entry.py"
    strategy_path.write_text(_LOSS_THEN_ENTRY_STRATEGY)
    config = make_backtest_config(
        strategy_name="loss_then_entry",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-10",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none", **sizing},
        data_dir=str(tmp_path),
        rules={"broker_volume": {"mode": mode, "min_volume": step, "volume_step": step}},
    )

    result = NativeAdapter().run(config, str(strategy_path))

    by_symbol = {t.symbol: t for t in result.trades}
    assert by_symbol["AAA"].pnl == pytest.approx(-0.1 * filled, abs=0.01)
    assert by_symbol["BBB"].quantity == filled
    assert by_symbol["BBB"].meta["unfloored_quantity"] == pytest.approx(500.0)
    assert result.stats["broker_volume_dropped"] == 0


@pytest.mark.parametrize("symbols", [("AAA",), ("AAA", "BBB")])
def test_a_stopless_market_order_is_floored_and_the_drop_count_published(
    tmp_path, symbols
):
    # No stop at all: the fill re-sizes from the 2% fallback stop
    # (1000 / 2 = 500 units), so the 300 step binds there too.
    from runner.engines.contract import LOT_STEP_DROPPED_KEY
    from runner.engines.native_adapter import NativeAdapter
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    for symbol in symbols:
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h",
            _ohlcv_frame(_flat_bars(40)), asset_class="forex",
        )
    strategy_path = tmp_path / "two_symbol_entry.py"
    strategy_path.write_text(_TWO_SYMBOL_STRATEGY)
    config = make_backtest_config(
        strategy_name="two_symbol_entry",
        symbols=list(symbols),
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-10",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none", "lot_step": 300.0},
        data_dir=str(tmp_path),
    )

    result = NativeAdapter().run(config, str(strategy_path))

    assert [t.quantity for t in result.trades] == [300.0] * len(symbols)
    if len(symbols) > 1:
        assert result.stats[LOT_STEP_DROPPED_KEY] == 0
    else:
        assert LOT_STEP_DROPPED_KEY not in result.stats


def test_adapter_sums_rejected_signal_counts_and_caps_merged_entries(
    tmp_path, monkeypatch, caplog
):
    # #801: merging symbols must sum each engine's full count (not
    # len(entries)) and keep at most 1000 entries in total.
    import logging
    from types import SimpleNamespace

    import runner.engines.native_adapter as native_adapter
    from runner.engines import contract
    from shared import ohlcv_store
    from tests.builders import make_backtest_config

    frame = _ohlcv_frame(_flat_bars(40))
    for symbol in ("AAA", "BBB"):
        ohlcv_store.write_frame(
            tmp_path, "test_source", symbol, "1h", frame, asset_class="forex"
        )
    strategy_path = tmp_path / "two_symbol_entry.py"
    strategy_path.write_text(_TWO_SYMBOL_STRATEGY)

    def rejected_entries(symbol: str, count: int) -> list[dict[str, str]]:
        return [
            {
                "time": f"2024-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00",
                "symbol": symbol,
                "reason": contract.REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY,
            }
            for index in range(count)
        ]

    entries_by_symbol = {
        "AAA": rejected_entries("AAA", 600),
        "BBB": rejected_entries("BBB", 600),
    }
    stats_by_symbol = {
        "AAA": {
            contract.REJECTED_SIGNALS_KEY: {
                "count": 600,
                "entries": entries_by_symbol["AAA"],
            }
        },
        "BBB": {
            contract.REJECTED_SIGNALS_KEY: {
                "count": 1200,
                "entries": entries_by_symbol["BBB"],
            }
        },
    }

    class _StubEngine:
        def __init__(self, *args, symbol=None, **kwargs):
            self.symbol = symbol
            self.slippage_model = SimpleNamespace(describe=lambda: {})

        def run(self, data, strategy_fn):
            return SimpleNamespace(
                stats=stats_by_symbol[self.symbol],
                meta=SimpleNamespace(data={}),
                trades=[],
                drawings=[],
            )

    monkeypatch.setattr(native_adapter, "TradeEngine", _StubEngine)
    config = make_backtest_config(
        strategy_name="two_symbol_entry",
        symbols=["AAA", "BBB"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-10",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
        data_dir=str(tmp_path),
    )
    with caplog.at_level(logging.WARNING, logger="runner.engines.native_adapter"):
        result = native_adapter.NativeAdapter().run(config, str(strategy_path))

    rejected = result.stats[contract.REJECTED_SIGNALS_KEY]
    assert rejected["count"] == 1800
    assert len(rejected["entries"]) == contract.REJECTED_SIGNALS_MAX_ENTRIES == 1000
    assert rejected["entries"][0] == entries_by_symbol["AAA"][0]
    assert rejected["entries"][599] == entries_by_symbol["AAA"][599]
    assert rejected["entries"][600] == entries_by_symbol["BBB"][0]
    assert rejected["entries"][-1] == entries_by_symbol["BBB"][399]
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "1800" in warnings[0].getMessage()

    # A run without a refusal keeps the stats it had before #801.
    with_refusals = dict(stats_by_symbol)
    stats_by_symbol.update({"AAA": {}, "BBB": {}})
    clean = native_adapter.NativeAdapter().run(config, str(strategy_path))
    assert contract.REJECTED_SIGNALS_KEY not in clean.stats
    stats_by_symbol.update(with_refusals)

    # A stat the adapter cannot read fails the run instead of losing refusals.
    for malformed in ([], {"count": -1, "entries": []}, {"count": 1}):
        stats_by_symbol["BBB"] = {contract.REJECTED_SIGNALS_KEY: malformed}
        with pytest.raises(RuntimeError, match="BBB's rejected_signals stat"):
            native_adapter.NativeAdapter().run(config, str(strategy_path))
