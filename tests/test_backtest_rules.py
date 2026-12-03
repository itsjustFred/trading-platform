"""``rules.broker_volume`` — the configurable broker volume grid (#431).

Live parity is one rule set a backtest/optimization run can switch on:
``mode: "refuse"`` mirrors the live path, which floors the risk-sized
volume onto the broker step grid and REFUSES an entry below the broker
minimum instead of upsizing it; ``mode: "round_up"`` keeps the legacy
``max(shares, min_lot)`` behaviour. No ``rules`` section at all reproduces
today's results exactly.
"""

import pytest

from runner.engine import TradeEngine
from runner.engine_pkg.trading_engine import _floor_to_lot_grid
from runner.engines.base import BacktestConfig
from runner.engines.contract import BROKER_VOLUME_REFUSALS_KEY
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
            "tick_size": 0.01,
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
        {"fixed_risk_amount": 500.0},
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
    # the spec's volume step.
    engine = _engine(
        {"fixed_risk_amount": 500.0},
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
    # fixed_risk 1.0 over a 5.0 distance at tick 0.01/1.0 sizes 0.002 —
    # below the EURUSD spec minimum 0.01. Live refuses; the backtest must
    # skip the entry and count the refusal, never trade 0.002 or round up.
    engine = _engine(
        {
            "fixed_risk_amount": 1.0,
            "tick_size": 0.01,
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
            "tick_size": 0.01,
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
            "fixed_risk_amount": 50.0,
            "tick_size": 0.01,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={"broker_volume": {"mode": "refuse"}},
    )

    # (50 / 5) * 0.01 = 0.1 — on the 0.01 grid and above the 0.01 minimum.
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
            "fixed_risk_amount": 50.0,
            "tick_size": 0.01,
            "tick_value": 1.0,
            "cap_fixed_risk_by_leverage": False,
        },
        rules={
            "broker_volume": {"mode": "refuse", "min_volume": 0.5}
        },
    )

    # 0.1 clears the EURUSD spec minimum but not the 0.5 override.
    quantity = engine._calculate_position_size(
        entry_price=100.0, stop_loss_price=95.0, direction="LONG"
    )

    assert quantity == 0.0
    assert engine._broker_volume_refusals == 1


def test_refuse_mode_applies_to_pct_sized_runs_too():
    # risk_per_trade_pct sizing has no lot metadata of its own; the rule
    # still guards the final volume (live refuses regardless of how the
    # size was computed).
    engine = _engine(
        {},
        rules={"broker_volume": {"mode": "refuse"}},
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
    # caps then bind, mirroring the fixed-risk branch's order.
    engine = _engine(
        {"tick_size": 0.01, "tick_value": 1.0},
        rules={"broker_volume": {"mode": "round_up"}},
        risk_per_trade_pct=1e-6,
    )
    # risk = 0.1; distance 99 -> raw ~1e-5 -> raised to the 0.01 spec min.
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
        "tick_size": 0.01,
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
        "fixed_risk_amount": 50.0,
        "tick_size": 0.01,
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
            "fixed_risk_amount": 65.0,
            "tick_size": 0.01,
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
            "fixed_risk_amount": 50.0,
            "tick_size": 0.01,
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
