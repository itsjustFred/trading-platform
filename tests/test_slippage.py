"""Unit + engine tests for runner.slippage — fill-price slippage models (#130).

Decision (maintainer, 2026-11-21): slippage is applied to the FILL PRICE in
the adverse direction (never a separate cost line), scoped to the native
engine. FX/CFD classes take the spread from bid/ask bar
data where available (MT5-tester-like) with a configured bps fallback;
stocks/crypto take a configurable fixed bps default per asset class. Every
run records the resolved model in ``meta.data["slippage"]``; ``slippage:
"none"`` is the explicit parity opt-out.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import viewer.http_helpers
from runner.slippage import (
    BarSpreadSlippage,
    FixedBpsSlippage,
    ZeroSlippage,
    resolve_slippage_model,
)


class TestResolveSlippageModel:
    def test_unclassified_asset_class_refuses_under_auto(self) -> None:
        """Direct engine use (no asset class) fails closed unless the run
        declares slippage explicitly (maintainer decision 2026-11-22)."""
        with pytest.raises(ValueError, match="asset class"):
            resolve_slippage_model({}, asset_class="")
        model = resolve_slippage_model({"slippage": "none"}, asset_class="")
        assert isinstance(model, ZeroSlippage)
        assert model.describe()["model"] == "none"

    def test_equity_defaults_to_fixed_bps(self) -> None:
        model = resolve_slippage_model({}, asset_class="equities")
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(5.0)

    def test_crypto_defaults_to_fixed_bps(self) -> None:
        model = resolve_slippage_model({}, asset_class="crypto")
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(10.0)

    def test_forex_defaults_to_bar_spread(self) -> None:
        model = resolve_slippage_model({}, asset_class="forex")
        assert isinstance(model, BarSpreadSlippage)

    def test_volatility_cfd_defaults_to_bar_spread(self) -> None:
        """Dukascopy ships VOLIDXUSD/DOLLARIDXUSD as ``asset_class:
        'volatility'`` bid/ask CFDs — same class family as energy/commodity,
        so auto must map them, not refuse (fail-closed stays for truly
        unmapped classes like 'options')."""
        model = resolve_slippage_model({}, asset_class="volatility")
        assert isinstance(model, BarSpreadSlippage)

    def test_explicit_none_is_parity_opt_out(self) -> None:
        for spelling in ("none", "zero", "off", "parity"):
            model = resolve_slippage_model({"slippage": spelling}, asset_class="equities")
            assert isinstance(model, ZeroSlippage), spelling

    def test_numeric_slippage_is_fixed_bps(self) -> None:
        model = resolve_slippage_model({"slippage": 3.5}, asset_class="equities")
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(3.5)

    def test_slippage_bps_key_builds_fixed_model(self) -> None:
        model = resolve_slippage_model({"slippage_bps": 2.0}, asset_class="forex")
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(2.0)

    def test_spread_string_builds_bar_spread_model(self) -> None:
        model = resolve_slippage_model({"slippage": "spread"}, asset_class="equities")
        assert isinstance(model, BarSpreadSlippage)

    def test_bps_string_requires_or_uses_default(self) -> None:
        model = resolve_slippage_model(
            {"slippage": "bps", "slippage_bps": 4.0}, asset_class="equities"
        )
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(4.0)
        with pytest.raises(ValueError, match="slippage_bps"):
            resolve_slippage_model({"slippage": "bps"}, asset_class="")

    def test_unknown_spelling_rejected(self) -> None:
        with pytest.raises(ValueError, match="slippage"):
            resolve_slippage_model({"slippage": "bogus"}, asset_class="equities")

    def test_explicit_model_passthrough(self) -> None:
        sentinel = FixedBpsSlippage(bps=1.0)
        assert resolve_slippage_model({"slippage_model": sentinel}) is sentinel

    def test_negative_bps_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            FixedBpsSlippage(bps=-1.0)

    def test_slippage_defaults_override_table(self) -> None:
        model = resolve_slippage_model(
            {"slippage_defaults": {"equities": 12.5}}, asset_class="equities"
        )
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(12.5)

    def test_auto_with_slippage_bps_is_rejected(self) -> None:
        """``auto`` + ``slippage_bps`` must not silently drop the declared bps."""
        for spelling in ("auto", "default", ""):
            with pytest.raises(ValueError, match="slippage_bps"):
                resolve_slippage_model(
                    {"slippage": spelling, "slippage_bps": 7.0},
                    asset_class="equities",
                )

    def test_auto_without_slippage_key_and_bps_still_fixed(self) -> None:
        """Absent ``slippage`` + ``slippage_bps`` is an explicit fixed model,
        not the auto path — the bps is honoured, not rejected."""
        model = resolve_slippage_model({"slippage_bps": 7.0}, asset_class="forex")
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(7.0)

    def test_spread_without_class_or_bps_is_rejected(self) -> None:
        """``slippage='spread'`` may not fall back to a hard-coded 5bps."""
        with pytest.raises(ValueError, match=r"slippage_bps|slippage_default_bps"):
            resolve_slippage_model({"slippage": "spread"}, asset_class="")
        # ... but an explicit fallback or a classified asset class is fine.
        model = resolve_slippage_model(
            {"slippage": "spread", "slippage_default_bps": 3.0}, asset_class=""
        )
        assert isinstance(model, BarSpreadSlippage)
        assert model.default_bps == pytest.approx(3.0)
        model = resolve_slippage_model({"slippage": "spread"}, asset_class="forex")
        assert isinstance(model, BarSpreadSlippage)

    def test_spread_with_unmapped_class_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            resolve_slippage_model({"slippage": "spread"}, asset_class="options")

    def test_unmapped_class_auto_refuses(self) -> None:
        """An unmapped asset class refuses the run under auto resolution —
        gross fills are never a silent default (fail closed like #84)."""
        with pytest.raises(ValueError, match="options"):
            resolve_slippage_model({}, asset_class="options")
        with pytest.raises(ValueError, match="options"):
            resolve_slippage_model({"slippage": "auto"}, asset_class="options")

    def test_unclassified_auto_refuses(self) -> None:
        with pytest.raises(ValueError, match="asset class"):
            resolve_slippage_model({}, asset_class="")

    def test_unmapped_class_explicit_slippage_is_allowed(self) -> None:
        """Every explicit declaration bypasses the auto refusal."""
        none_model = resolve_slippage_model(
            {"slippage": "none"}, asset_class="options"
        )
        assert isinstance(none_model, ZeroSlippage)
        assert none_model.describe()["reason"] == "explicit_opt_out"
        bps_model = resolve_slippage_model(
            {"slippage": "bps", "slippage_bps": 4.0}, asset_class="options"
        )
        assert isinstance(bps_model, FixedBpsSlippage)
        assert bps_model.bps == pytest.approx(4.0)
        spread_model = resolve_slippage_model(
            {"slippage": "spread", "slippage_bps": 4.0}, asset_class="options"
        )
        assert isinstance(spread_model, BarSpreadSlippage)
        assert spread_model.default_bps == pytest.approx(4.0)

    def test_external_spread_params_degrade_auto_to_fixed_bps(self) -> None:
        """spread_price_col already prices the spread — the auto model must
        not charge the bar spread a second time. ``ask_ohlc`` does NOT
        degrade: it only moves SHORT triggers onto the ask side, and
        ask-triggered exits pass ``fill_side="ask"`` instead."""
        model = resolve_slippage_model(
            {"slippage": "auto", "spread_price_col": "spread"},
            asset_class="forex",
        )
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(1.0)

    def test_ask_ohlc_keeps_bar_spread_model(self) -> None:
        model = resolve_slippage_model(
            {"slippage": "auto", "ask_ohlc": True}, asset_class="forex"
        )
        assert isinstance(model, BarSpreadSlippage)

    def test_ask_triggered_short_exit_does_not_double_charge_spread(self) -> None:
        """``fill_side="ask"`` marks an ask-denominated fill: the bar spread
        is skipped, but the bps fallback still applies when the bar has no
        ask columns."""
        model = BarSpreadSlippage(default_bps=10.0)
        bar = pd.Series({"open": 100.0, "close": 100.0, "ask_close": 100.4})
        assert model.slip_price(102.0, "buy", bar, fill_side="ask") == pytest.approx(102.0)
        # Without ask columns the fallback bps applies symmetrically.
        plain = pd.Series({"open": 100.0, "close": 100.0})
        assert model.slip_price(100.0, "buy", plain, fill_side="ask") == pytest.approx(100.1)
        # fill_side never affects sells or non-ask buys.
        assert model.slip_price(100.0, "buy", bar) == pytest.approx(100.4)
        assert model.slip_price(100.0, "sell", bar, fill_side="ask") == pytest.approx(100.0)

    def test_explicit_spread_with_external_spread_params_degrades(self) -> None:
        model = resolve_slippage_model(
            {"slippage": "spread", "spread_price_col": "spread"},
            asset_class="forex",
        )
        assert isinstance(model, FixedBpsSlippage)

    def test_nan_bps_rejected(self) -> None:
        with pytest.raises(ValueError, match="slippage_bps"):
            resolve_slippage_model({"slippage_bps": float("nan")}, asset_class="equities")
        with pytest.raises(ValueError):
            resolve_slippage_model({"slippage": "auto", "slippage_bps": float("nan")})

    def test_inf_bps_rejected(self) -> None:
        with pytest.raises(ValueError, match="slippage"):
            resolve_slippage_model({"slippage_bps": float("inf")}, asset_class="equities")
        with pytest.raises(ValueError):
            resolve_slippage_model({"slippage": float("-inf")}, asset_class="equities")

    def test_none_spelling_with_slippage_bps_rejected(self) -> None:
        """``{"slippage":"none","slippage_bps":10}`` must not silently drop
        the declared bps — same conflict the CLI layer rejects."""
        for spelling in ("none", "zero", "off", "parity", "no"):
            with pytest.raises(ValueError, match="slippage_bps"):
                resolve_slippage_model(
                    {"slippage": spelling, "slippage_bps": 10.0},
                    asset_class="equities",
                )

    def test_none_spelling_with_tuning_keys_rejected(self) -> None:
        for extra in (
            {"slippage_default_bps": 5.0},
            {"slippage_defaults": {"equities": 5.0}},
        ):
            with pytest.raises(ValueError, match="slippage"):
                resolve_slippage_model(
                    {"slippage": "none", **extra}, asset_class="equities"
                )

    def test_non_string_non_numeric_slippage_rejected(self) -> None:
        """``slippage`` that is neither a spelling nor a number must raise,
        not fall through to the auto model."""
        for bad in (True, {"bps": 10}, ["bps"], object()):
            with pytest.raises(ValueError, match="slippage"):
                resolve_slippage_model({"slippage": bad}, asset_class="equities")

    def test_numeric_slippage_with_tuning_keys_rejected(self) -> None:
        """``{"slippage":7,"slippage_bps":20}`` must not silently keep 7."""
        for extra in (
            {"slippage_bps": 20.0},
            {"slippage_default_bps": 20.0},
            {"slippage_defaults": {"equities": 20.0}},
        ):
            with pytest.raises(ValueError, match="slippage"):
                resolve_slippage_model({"slippage": 7, **extra}, asset_class="equities")

    def test_spread_spelling_uses_slippage_bps_as_fallback(self) -> None:
        """``slippage='spread'`` + ``slippage_bps``: the bps is the bar-less
        fallback, not a conflicting declaration."""
        model = resolve_slippage_model(
            {"slippage": "spread", "slippage_bps": 10.0}, asset_class="forex"
        )
        assert isinstance(model, BarSpreadSlippage)
        assert model.default_bps == pytest.approx(10.0)
        bar = pd.Series({"open": 100.0, "close": 100.0})
        assert model.slip_price(100.0, "buy", bar) == pytest.approx(100.1)

    def test_bps_spelling_without_bps_uses_class_default(self) -> None:
        model = resolve_slippage_model({"slippage": "bps"}, asset_class="equities")
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(5.0)

    def test_per_class_defaults_beat_global_default_bps(self) -> None:
        model = resolve_slippage_model(
            {
                "slippage_defaults": {"equities": 20.0},
                "slippage_default_bps": 3.0,
            },
            asset_class="equities",
        )
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(20.0)
        # ...and the global default still applies to other classes.
        other = resolve_slippage_model(
            {
                "slippage_defaults": {"equities": 20.0},
                "slippage_default_bps": 3.0,
            },
            asset_class="crypto",
        )
        assert isinstance(other, FixedBpsSlippage)
        assert other.bps == pytest.approx(3.0)

    def test_slippage_defaults_keys_are_normalized(self) -> None:
        """``{"Equities": 20}`` must apply to ``equities`` — config names
        normalize like data columns (strip + lowercase)."""
        model = resolve_slippage_model(
            {"slippage_defaults": {" Equities ": 20.0}}, asset_class="equities"
        )
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(20.0)

    def test_slippage_defaults_unknown_key_rejected(self) -> None:
        with pytest.raises(ValueError, match="asset class"):
            resolve_slippage_model(
                {"slippage_defaults": {"options": 5.0}}, asset_class="equities"
            )
        with pytest.raises(ValueError, match="asset class"):
            resolve_slippage_model(
                {"slippage_defaults": {"not_a_class": 5.0}}, asset_class="crypto"
            )

    def test_slippage_defaults_conflicting_normalized_keys_rejected(self) -> None:
        with pytest.raises(ValueError, match="conflicting"):
            resolve_slippage_model(
                {"slippage_defaults": {"Equities": 20.0, "equities": 30.0}},
                asset_class="equities",
            )
        # Agreeing duplicates are harmless.
        model = resolve_slippage_model(
            {"slippage_defaults": {"Equities": 20.0, "equities": 20.0}},
            asset_class="equities",
        )
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(20.0)

    def test_slippage_defaults_non_dict_rejected(self) -> None:
        with pytest.raises(ValueError, match="slippage_defaults"):
            resolve_slippage_model(
                {"slippage_defaults": ["equities"]}, asset_class="equities"
            )

    def test_fixed_bps_rejects_dead_fallback_keys(self) -> None:
        """``slippage_bps`` fixes every asset class, so ``slippage_default_bps``
        / ``slippage_defaults`` beside it are silently dead config — reject,
        the same rule ``slippage=<number>`` already follows."""
        for extra in (
            {"slippage_default_bps": 2.0},
            {"slippage_defaults": {"forex": 2.0}},
        ):
            with pytest.raises(ValueError, match="slippage"):
                resolve_slippage_model(
                    {"slippage_bps": 3.0, **extra}, asset_class="forex"
                )
        # Same under the explicit 'bps' and 'spread' spellings (where
        # slippage_bps is the fixed value / the bar-less fallback).
        for spelling in ("bps", "spread"):
            with pytest.raises(ValueError, match="slippage"):
                resolve_slippage_model(
                    {
                        "slippage": spelling,
                        "slippage_bps": 3.0,
                        "slippage_defaults": {"forex": 2.0},
                    },
                    asset_class="forex",
                )

    def test_slippage_defaults_validated_on_gross_and_fixed_paths(self) -> None:
        """A typo'd ``slippage_defaults`` key must raise even when the run
        never reaches ``_class_default_bps``: an unclassified asset resolves
        gross, and a fixed ``slippage_bps`` never consults the fallbacks."""
        with pytest.raises(ValueError, match="asset class"):
            resolve_slippage_model(
                {"slippage_defaults": {"equitys": 20.0}}, asset_class=""
            )
        with pytest.raises(ValueError, match="asset class"):
            resolve_slippage_model(
                {
                    "slippage": "bps",
                    "slippage_bps": 3.0,
                    "slippage_defaults": {"bogus": 1.0},
                },
                asset_class="equities",
            )

    def test_fixed_bps_ignores_an_empty_slippage_defaults_dict(self) -> None:
        """``slippage_defaults: {}`` configures nothing, so beside a fixed
        ``slippage_bps`` it is not dead config and must not trip the
        rejection the populated dict does."""
        model = resolve_slippage_model(
            {"slippage_bps": 3.0, "slippage_defaults": {}}, asset_class="forex"
        )
        assert isinstance(model, FixedBpsSlippage)
        assert model.bps == pytest.approx(3.0)


class TestSlipPrice:
    def test_fixed_bps_adverse_direction(self) -> None:
        model = FixedBpsSlippage(bps=10.0)  # 0.1%
        assert model.slip_price(100.0, "buy") == pytest.approx(100.1)
        assert model.slip_price(100.0, "sell") == pytest.approx(99.9)

    def test_zero_is_identity(self) -> None:
        model = ZeroSlippage()
        assert model.slip_price(123.45, "buy") == 123.45
        assert model.slip_price(123.45, "sell") == 123.45

    def test_bar_spread_uses_bid_ask_columns(self) -> None:
        model = BarSpreadSlippage(default_bps=50.0)
        bar = pd.Series({"open": 100.0, "close": 100.0, "ask_close": 100.4})
        # ask - bid = 0.4 price units beats the 50bps fallback (0.5). The
        # canonical OHLC is the BID series, so the spread is charged once —
        # on the buy side (MT5 convention): buys lift to the ask, sells
        # stay on the bid.
        assert model.slip_price(100.0, "buy", bar) == pytest.approx(100.4)
        assert model.slip_price(100.0, "sell", bar) == pytest.approx(100.0)

    def test_bar_spread_even_count_median(self) -> None:
        # Four spread observations -> median is the mean of the middle two.
        model = BarSpreadSlippage(default_bps=50.0)
        bar = pd.Series(
            {
                "open": 100.0,
                "high": 100.0,
                "low": 100.0,
                "close": 100.0,
                "ask_open": 100.1,  # 0.1
                "ask_high": 100.3,  # 0.3
                "ask_low": 100.5,  # 0.5
                "ask_close": 100.7,  # 0.7
            }
        )
        # sorted diffs [0.1, 0.3, 0.5, 0.7] -> (0.3 + 0.5) / 2 = 0.4
        assert model.slip_price(100.0, "buy", bar) == pytest.approx(100.4)
        assert model.slip_price(100.0, "sell", bar) == pytest.approx(100.0)

    def test_bar_spread_falls_back_to_bps_without_ask(self) -> None:
        model = BarSpreadSlippage(default_bps=10.0)
        bar = pd.Series({"open": 100.0, "close": 100.0})
        assert model.slip_price(100.0, "buy", bar) == pytest.approx(100.1)
        assert model.slip_price(100.0, "sell", bar) == pytest.approx(99.9)

    def test_bar_spread_ignores_nonpositive_diffs(self) -> None:
        # Ask-side canonical data (ask_close == close) must not invent a
        # negative/zero spread; the bps fallback applies instead.
        model = BarSpreadSlippage(default_bps=10.0)
        bar = pd.Series({"open": 100.0, "close": 100.0, "ask_close": 100.0})
        assert model.slip_price(100.0, "buy", bar) == pytest.approx(100.1)

    def test_bar_spread_odd_count_median(self) -> None:
        """Three spread observations -> the middle value, not an average
        of neighbours (kills the even-count-only median mutant)."""
        model = BarSpreadSlippage(default_bps=50.0)
        bar = pd.Series(
            {
                "open": 100.0,
                "high": 100.0,
                "low": 100.0,
                # close has no ask counterpart -> 3 diffs: 0.1, 0.3, 0.5
                "ask_open": 100.1,
                "ask_high": 100.3,
                "ask_low": 100.5,
            }
        )
        assert model.slip_price(100.0, "buy", bar) == pytest.approx(100.3)
        assert model.slip_price(100.0, "sell", bar) == pytest.approx(100.0)

    def test_bar_spread_negative_default_bps_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            BarSpreadSlippage(default_bps=-0.5)


def _engine_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=30, freq="h", tz="UTC"),
            "open": [100.0] * 30,
            "high": [101.0] * 30,
            "low": [99.0] * 30,
            "close": [100.5] * 30,
            "volume": [1000.0] * 30,
        }
    )


def _engine_strategy() -> Any:
    def strategy_fn(df, params):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        entries.iloc[10] = True
        exits.iloc[20] = True
        return entries, exits, {}, []

    return strategy_fn


def _engine_config(parameters: dict, **overrides) -> Any:
    from runner.engines.base import BacktestConfig

    payload = {
        "strategy_name": "slip-test",
        "symbols": ["TEST"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-31",
        "initial_capital": 100_000,
        "risk_per_trade_pct": 0.01,
        "modeling_resolution": "main_timeframe",
        "parameters": {"fees": "zero", **parameters},
    }
    payload.update(overrides)
    return BacktestConfig(**payload)


class TestNativeEngineFillPriceSlippage:
    def test_long_entry_and_exit_sit_adversely(self) -> None:
        from runner.engine import TradeEngine

        engine = TradeEngine(
            # #208 made next_open the default signal-exit fill; these cases
            # pin slippage on the explicit legacy close fill.
            _engine_config({"slippage_bps": 100.0}, signal_exit_fill="close"),  # 1%
            symbol="TEST",
        )
        result = engine.run(_engine_frame(), _engine_strategy())
        assert len(result.trades) == 1
        trade = result.trades[0]
        # Market entry fills next bar open (100.0); +1% adverse => 101.0.
        assert trade.entry_price == pytest.approx(101.0)
        # Signal exit fills at the signal bar's close (100.5); -1% => 99.495.
        assert trade.exits[0].price == pytest.approx(100.5 * 0.99)
        # Slippage flows through PnL, not a separate cost line.
        assert trade.fees == 0.0
        qty = trade.quantity
        expected_pnl = (trade.exits[0].price - trade.entry_price) * qty
        assert trade.pnl == pytest.approx(expected_pnl, abs=0.02)

    def test_none_slippage_preserves_parity_prices(self) -> None:
        from runner.engine import TradeEngine

        engine = TradeEngine(
            _engine_config({"slippage": "none"}, signal_exit_fill="close"),
            symbol="TEST",
        )
        result = engine.run(_engine_frame(), _engine_strategy())
        trade = result.trades[0]
        assert trade.entry_price == pytest.approx(100.0)
        assert trade.exits[0].price == pytest.approx(100.5)

    def test_short_direction_slips_the_other_way(self) -> None:
        from runner.engine import TradeEngine

        def short_strategy(df, params):
            entries = pd.Series(False, index=df.index)
            exits = pd.Series(False, index=df.index)
            entries.iloc[10] = True
            exits.iloc[20] = True
            direction = pd.Series("SHORT", index=df.index)
            return entries, exits, {"direction": direction}, []

        engine = TradeEngine(
            _engine_config({"slippage_bps": 100.0}, signal_exit_fill="close"),
            symbol="TEST",
        )
        result = engine.run(_engine_frame(), short_strategy)
        trade = result.trades[0]
        # SHORT entry sells: 100.0 * 0.99 = 99.0; exit buys: 100.5 * 1.01.
        assert trade.entry_price == pytest.approx(99.0)
        assert trade.exits[0].price == pytest.approx(100.5 * 1.01)

    def test_short_level_exit_gapped_at_open_slips_once(self) -> None:
        """#354 review SHORT mirror: a ``level`` exit whose level sits beyond
        the whole exit bar is marketable at the open — the fill base is the
        bar OPEN and slippage applies exactly once on top (buy side, up)."""
        from runner.engine import TradeEngine

        frame = _engine_frame()
        # Exit bar (index 20): the whole bar trades below the level exit
        # price, so the resting buy is marketable at the open.
        frame.loc[20, ["open", "high", "low", "close"]] = [104.0, 104.5, 103.5, 104.2]

        def short_level_strategy(df, params):
            n = len(df)
            entries = pd.Series([i == 10 for i in range(n)], index=df.index)
            exits = pd.Series([i == 20 for i in range(n)], index=df.index)
            indicators = {
                "direction": pd.Series("SHORT", index=df.index),
                "stop_loss": pd.Series([150.0] * n, index=df.index),
                "take_profit": pd.Series([50.0] * n, index=df.index),
                "exit_order_type": pd.Series(["level"] * n, index=df.index),
                "exit_price": pd.Series([105.0] * n, index=df.index),
            }
            return entries, exits, indicators, []

        engine = TradeEngine(
            _engine_config({"slippage_bps": 10.0}),  # 0.1%
            symbol="TEST",
        )
        result = engine.run(frame, short_level_strategy)
        assert len(result.trades) == 1
        trade = result.trades[0]

        leg = trade.exits[0]
        assert leg.reason == "signal"
        # Gap base = bar open 104.0 (no ask columns -> no bar spread);
        # SHORT buy slips UP once: 104 * 1.001.
        assert leg.price == pytest.approx(104.0 * 1.001)
        assert leg.pnl == pytest.approx(
            (trade.entry_price - leg.price) * leg.quantity
        )
        assert trade.meta["exit_level_gapped"] is True


class TestNativeAdapterMetadata:
    def test_run_records_slippage_model_in_meta(self, tmp_path: Path) -> None:
        from runner.engines.base import BacktestConfig
        from runner.engines.native_adapter import NativeAdapter
        from tests.helpers import write_ohlcv

        frame = _engine_frame()
        write_ohlcv(tmp_path, "SLIP", frame, asset_class="equities")
        strategy_path = tmp_path / "strat.py"
        strategy_path.write_text(
            "import pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    n = len(df)\n"
            "    entries = pd.Series([i == 10 for i in range(n)], index=df.index)\n"
            "    exits = pd.Series([i == 20 for i in range(n)], index=df.index)\n"
            "    return entries, exits, {}, []\n"
        )
        config = BacktestConfig(
            strategy_name="slip",
            symbols=["SLIP"],
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-01-31",
            initial_capital=100_000,
            risk_per_trade_pct=0.01,
            modeling_resolution="main_timeframe",
            data_dir=str(tmp_path),
            parameters={"fees": "zero"},
        )
        result = NativeAdapter().run(config, str(strategy_path))
        slippage_meta = result.meta.data["slippage"]
        models = slippage_meta["models"]
        assert set(models) == {"SLIP"}
        assert models["SLIP"]["model"] == "fixed_bps"
        assert models["SLIP"]["asset_class"] == "equities"
        # Classified equity run defaults to 5bps: entry 100 -> 100.05.
        assert result.trades[0].entry_price == pytest.approx(100.05)

    def test_price_basis_reflects_two_sided_data_on_native(
        self, tmp_path: Path
    ) -> None:
        """``price_basis`` is 'bid_ask' whenever the frame carries ask
        columns — #472 makes ask-side fills/triggers the engine default, so
        the basis no longer depends on which slippage model resolved."""
        from runner.engines.base import BacktestConfig
        from runner.engines.native_adapter import NativeAdapter
        from tests.helpers import write_ohlcv

        strategy_path = tmp_path / "strat.py"
        strategy_path.write_text(
            "import pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    n = len(df)\n"
            "    entries = pd.Series([i == 10 for i in range(n)], index=df.index)\n"
            "    exits = pd.Series([i == 20 for i in range(n)], index=df.index)\n"
            "    return entries, exits, {}, []\n"
        )

        def _config(parameters):
            return BacktestConfig(
                strategy_name="slip",
                symbols=["EURUSD"],
                timeframe="1h",
                start_date="2024-01-01",
                end_date="2024-01-31",
                initial_capital=100_000,
                risk_per_trade_pct=0.01,
                modeling_resolution="main_timeframe",
                data_dir=str(tmp_path),
                parameters=parameters,
            )

        write_ohlcv(tmp_path, "EURUSD", _forex_frame(), asset_class="forex")

        spread_result = NativeAdapter().run(
            _config({"fees": "zero"}), str(strategy_path)
        )
        model_meta = spread_result.meta.data["slippage"]["models"]["EURUSD"]
        assert model_meta["model"] == "bar_spread"
        assert model_meta["price_basis"] == "bid_ask"

        none_result = NativeAdapter().run(
            _config({"fees": "zero", "slippage": "none"}), str(strategy_path)
        )
        model_meta = none_result.meta.data["slippage"]["models"]["EURUSD"]
        assert model_meta["model"] == "none"
        # slippage='none' skips the cost model, not the ask-side fills:
        # buys still fill at the ask on a two-sided frame (#472).
        assert model_meta["price_basis"] == "bid_ask"

    def test_price_basis_single_price_on_all_nan_ask_columns(
        self, tmp_path: Path
    ) -> None:
        """``ask_*`` columns that are entirely NaN carry no two-sided
        information: ``price_basis`` reports ``single_price`` — the same
        predicate the engine uses to keep ``spread_price_col`` applied."""
        from runner.engines.base import BacktestConfig
        from runner.engines.native_adapter import NativeAdapter
        from tests.helpers import write_ohlcv

        strategy_path = tmp_path / "strat.py"
        strategy_path.write_text(
            "import pandas as pd\n"
            "def generate_signals(df, params):\n"
            "    n = len(df)\n"
            "    entries = pd.Series([i == 10 for i in range(n)], index=df.index)\n"
            "    exits = pd.Series([i == 20 for i in range(n)], index=df.index)\n"
            "    return entries, exits, {}, []\n"
        )
        frame = _forex_frame()
        for column in ("ask_open", "ask_high", "ask_low", "ask_close"):
            frame[column] = float("nan")
        write_ohlcv(tmp_path, "EURUSD", frame, asset_class="forex")

        config = BacktestConfig(
            strategy_name="slip",
            symbols=["EURUSD"],
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-01-31",
            initial_capital=100_000,
            risk_per_trade_pct=0.01,
            modeling_resolution="main_timeframe",
            data_dir=str(tmp_path),
            parameters={"fees": "zero"},
        )
        result = NativeAdapter().run(config, str(strategy_path))
        model_meta = result.meta.data["slippage"]["models"]["EURUSD"]
        assert model_meta["price_basis"] == "single_price"


def _forex_frame() -> pd.DataFrame:
    """Bid OHLC plus ``ask_*`` columns at a constant 0.4 spread; bar 15's
    high reaches 103 (LONG TP at 102) and bar 25's low reaches 97 (SHORT
    TP at 98)."""
    n = 30
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC"),
            "open": [100.0] * n,
            "high": [101.0] * n,
            "low": [99.0] * n,
            "close": [100.5] * n,
            "volume": [1000.0] * n,
        }
    )
    frame.loc[15, "high"] = 103.0
    frame.loc[25, "low"] = 97.0
    for col in ("open", "high", "low", "close"):
        frame[f"ask_{col}"] = frame[col] + 0.4
    return frame


def _forex_strategy(*, direction: str = "LONG", tp: float = 102.0) -> Any:
    # A SHORT's protective stop must sit ABOVE the entry to be valid.
    stop = 50.0 if direction == "LONG" else 150.0

    def strategy_fn(df, params):
        n = len(df)
        entries = pd.Series([i == 10 for i in range(n)], index=df.index)
        exits = pd.Series(False, index=df.index)
        indicators = {
            "stop_loss": pd.Series([stop] * n, index=df.index),
            "take_profit": pd.Series([tp] * n, index=df.index),
        }
        if direction != "LONG":
            indicators["direction"] = pd.Series([direction] * n, index=df.index)
        return entries, exits, indicators, []

    return strategy_fn


class TestNativeEngineForexSpread:
    """End-to-end: the auto model resolves forex -> bar spread, and the
    MT5 bid/ask convention charges the spread once per round trip."""

    def test_long_entry_pays_ask_tp_sells_bid(self) -> None:
        from runner.engine import TradeEngine

        engine = TradeEngine(
            _engine_config({"fees": "zero"}),
            symbol="EURUSD",
            asset_class="forex",
        )
        result = engine.run(_forex_frame(), _forex_strategy())
        assert len(result.trades) == 1
        trade = result.trades[0]
        # Entry fills next bar open (bid 100.0); the buy lifts to the ask.
        assert trade.entry_price == pytest.approx(100.4)
        # TP sells at the bid level: the spread is NOT subtracted again.
        tp_exit = trade.exits[0]
        assert tp_exit.reason == "tp"
        assert tp_exit.price == pytest.approx(102.0)

    def test_short_entry_sells_bid_exit_buys_ask(self) -> None:
        from runner.engine import TradeEngine

        engine = TradeEngine(
            _engine_config({"fees": "zero"}),
            symbol="EURUSD",
            asset_class="forex",
        )
        result = engine.run(
            _forex_frame(), _forex_strategy(direction="SHORT", tp=98.0)
        )
        trade = result.trades[0]
        # SHORT entry sells the bid: no spread on the sell side.
        assert trade.entry_price == pytest.approx(100.0)
        # #472: the SHORT TP level is ask-denominated — the ask low reaches
        # 98 and the buy-back fills AT the ask level 98.0; the quoted
        # spread is inside the fill, not added on top by the model.
        assert trade.exits[0].price == pytest.approx(98.0)

    def test_long_stop_loss_sells_bid_level(self) -> None:
        """A LONG stop exits on the bid: the bar spread is NOT subtracted
        again on the sell side (pins the exit-bar plumbing mutant)."""
        from runner.engine import TradeEngine

        def stop_strategy(df, params):
            n = len(df)
            entries = pd.Series([i == 10 for i in range(n)], index=df.index)
            exits = pd.Series(False, index=df.index)
            indicators = {
                "stop_loss": pd.Series([98.0] * n, index=df.index),
                "take_profit": pd.Series([200.0] * n, index=df.index),
            }
            return entries, exits, indicators, []

        engine = TradeEngine(
            _engine_config({"fees": "zero"}),
            symbol="EURUSD",
            asset_class="forex",
        )
        result = engine.run(_forex_frame(), stop_strategy)
        assert len(result.trades) == 1
        trade = result.trades[0]
        # Entry buys the ask: 100.0 + 0.4. Stop 98 triggers on bar 25
        # (bid low 97); the sell stays on the bid — 98.0 exactly, the
        # spread is not charged a second time on the exit side.
        assert trade.entry_price == pytest.approx(100.4)
        assert trade.exits[0].reason == "stop_loss"
        assert trade.exits[0].price == pytest.approx(98.0)

    def test_short_stop_loss_buys_ask_level(self) -> None:
        from runner.engine import TradeEngine

        def stop_strategy(df, params):
            n = len(df)
            entries = pd.Series([i == 10 for i in range(n)], index=df.index)
            exits = pd.Series(False, index=df.index)
            indicators = {
                "direction": pd.Series(["SHORT"] * n, index=df.index),
                "stop_loss": pd.Series([102.0] * n, index=df.index),
                "take_profit": pd.Series([50.0] * n, index=df.index),
            }
            return entries, exits, indicators, []

        engine = TradeEngine(
            _engine_config({"fees": "zero"}),
            symbol="EURUSD",
            asset_class="forex",
        )
        result = engine.run(_forex_frame(), stop_strategy)
        assert len(result.trades) == 1
        trade = result.trades[0]
        # SHORT entry sells the bid at 100.0 (no spread on sells).
        assert trade.entry_price == pytest.approx(100.0)
        # #472: the stop is ask-denominated — the ask high (103.4) reaches
        # the 102 stop and the buy-back fills AT the ask level 102.0, not
        # 102 + spread; the quoted spread is paid once, inside the fill.
        assert trade.exits[0].reason == "stop_loss"
        assert trade.exits[0].price == pytest.approx(102.0)

    def test_short_stop_does_not_double_charge_spread(self) -> None:
        """#472: an ask-triggered SHORT stop fills at the ask-denominated
        level WITHOUT paying the spread a second time — the default on
        two-sided data."""
        from runner.engine import TradeEngine

        def stop_strategy(df, params):
            n = len(df)
            entries = pd.Series([i == 10 for i in range(n)], index=df.index)
            exits = pd.Series(False, index=df.index)
            indicators = {
                "direction": pd.Series(["SHORT"] * n, index=df.index),
                # 103.2 sits between the bar's bid high (103.0) and ask
                # high (103.4): only the ask side can trigger it.
                "stop_loss": pd.Series([103.2] * n, index=df.index),
                "take_profit": pd.Series([50.0] * n, index=df.index),
            }
            return entries, exits, indicators, []

        engine = TradeEngine(
            _engine_config({"fees": "zero"}),
            symbol="EURUSD",
            asset_class="forex",
        )
        result = engine.run(_forex_frame(), stop_strategy)
        assert len(result.trades) == 1
        trade = result.trades[0]
        assert trade.exits[0].reason == "stop_loss"
        # Ask-triggered level is already ask-denominated: 103.2 exactly,
        # not 103.2 + 0.4.
        assert trade.exits[0].price == pytest.approx(103.2)


class TestCliSlippageFlags:
    def test_auto_plus_bps_rejected_at_cli_layer(self) -> None:
        from types import SimpleNamespace

        import runner.cli as runner_cli

        args = SimpleNamespace(
            slippage="auto", slippage_bps=7.0, slippage_default_bps=None
        )
        with pytest.raises(ValueError, match="auto"):
            runner_cli._slippage_params_from_args(args)

    def test_none_plus_bps_rejected_at_cli_layer(self) -> None:
        from types import SimpleNamespace

        import runner.cli as runner_cli

        args = SimpleNamespace(
            slippage="none", slippage_bps=7.0, slippage_default_bps=None
        )
        with pytest.raises(ValueError, match="none/zero"):
            runner_cli._slippage_params_from_args(args)

    def test_valid_combinations_pass_through(self) -> None:
        from types import SimpleNamespace

        import runner.cli as runner_cli

        args = SimpleNamespace(
            slippage="bps", slippage_bps=7.0, slippage_default_bps=None
        )
        assert runner_cli._slippage_params_from_args(args) == {
            "slippage": "bps",
            "slippage_bps": 7.0,
        }
        args = SimpleNamespace(
            slippage=None, slippage_bps=None, slippage_default_bps=2.5
        )
        assert runner_cli._slippage_params_from_args(args) == {
            "slippage_default_bps": 2.5
        }


class TestViewerOhlcvAssetClass:
    def test_asset_class_comes_from_the_loaded_ohlcv_path(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        from tests.helpers import write_ohlcv
        from viewer import core

        monkeypatch.setattr(core, "DATA_DIR", tmp_path)
        monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
        write_ohlcv(
            tmp_path,
            "EURUSD",
            _engine_frame(),
            timeframe="1h",
            source="dukascopy",
            asset_class="forex",
        )

        assert core.ohlcv_asset_class("EURUSD", "1h") == "forex"
        assert core.ohlcv_asset_class("MISSING", "1h") == ""
        assert core.ohlcv_asset_class("*", "1h") == ""

    def test_best_source_wins_when_sources_disagree(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        """``_load_ohlcv_df`` merges only the best-priority source's matches;
        the class must come from that same source, not from a competing
        dataset the loader never reads (#471 manifest store)."""
        from tests.helpers import write_ohlcv
        from viewer import core

        monkeypatch.setattr(core, "DATA_DIR", tmp_path)
        monkeypatch.setattr(viewer.http_helpers, "DATA_DIR", core.DATA_DIR)
        frame = _engine_frame()
        write_ohlcv(tmp_path, "MIXED", frame, source="aaa_src", asset_class="equities")
        write_ohlcv(tmp_path, "MIXED", frame, source="zzz_src", asset_class="crypto")

        assert core.ohlcv_asset_class("MIXED", "1h") == "equities"


class TestAssertSlippageSupported:
    """#130 fail-closed gate: engines outside the slippage scope must refuse
    a declared model rather than run gross silently (#318 left native as the
    only engine)."""

    def test_native_is_slippage_capable(self):
        from runner.slippage import assert_slippage_supported

        assert_slippage_supported("native", {"slippage_bps": 5.0})
        assert_slippage_supported("native", {"slippage": "bps"})

    def test_non_native_engines_refuse_declared_slippage(self):
        from runner.slippage import assert_slippage_supported

        for engine in ("unknown_engine", "other_removed_engine"):
            with pytest.raises(ValueError, match="does not model slippage"):
                assert_slippage_supported(engine, {"slippage_bps": 5.0})

    def test_none_declaration_is_allowed_everywhere(self):
        from runner.slippage import assert_slippage_supported

        assert_slippage_supported("unknown_engine", {"slippage": "none"})
        assert_slippage_supported("other_engine", None)

    def test_engine_name_spelling_is_normalized(self):
        """#318: ``get_engine`` resolves case/whitespace itself, so the
        slippage gate must see the same engine — ``--engine NATIVE`` with a
        declared model is native, not an unsupported engine."""
        from runner.slippage import assert_slippage_supported

        assert_slippage_supported("NATIVE", {"slippage_bps": 5.0})
        assert_slippage_supported("  Native  ", {"slippage": "bps"})
        with pytest.raises(ValueError, match="does not model slippage"):
            assert_slippage_supported("LEAN", {"slippage_bps": 5.0})

    def test_capability_is_declared_in_the_adapters_own_class_body(self):
        """#766: read like ``default_signal_exit_fill``. An adapter that
        declares nothing — even one named ``native``, or one inheriting from
        ``NativeAdapter`` — does not count as pricing slippage."""
        from runner.engines.native_adapter import NativeAdapter
        from runner.slippage import assert_slippage_supported, engine_supports_slippage

        class _Undeclared:
            name = "native"

        class _SilentSubclass(NativeAdapter):
            pass

        class _TruthyButNotTrue(NativeAdapter):
            supports_slippage = "no"  # type: ignore[assignment]

        class _Declared(NativeAdapter):
            supports_slippage = True

        assert engine_supports_slippage(NativeAdapter())
        assert engine_supports_slippage(_Declared())
        for engine in (_Undeclared(), _SilentSubclass(), _TruthyButNotTrue(), None):
            assert not engine_supports_slippage(engine)  # type: ignore[arg-type]
            with pytest.raises(ValueError, match="does not model slippage"):
                assert_slippage_supported(engine, {"slippage_bps": 5.0})  # type: ignore[arg-type]
            assert_slippage_supported(engine, {"slippage": "none"})  # type: ignore[arg-type]

    def test_a_name_resolves_to_the_registered_adapters_declaration(self, monkeypatch):
        """#766: grid and matrix gate on a name; being registered under it is
        not enough, the adapter behind it must declare the capability."""
        import runner.engines.registry as registry
        from runner.slippage import engine_supports_slippage

        class _GrossEngine:
            name = "native"

        monkeypatch.setattr(registry, "get_engine", lambda _name: _GrossEngine())
        assert not engine_supports_slippage("native")


def _shipped_adapter_classes() -> list[type]:
    """Every concrete adapter class defined under ``runner.engines``."""
    import importlib
    import inspect
    import pkgutil

    import runner.engines
    from runner.engines.base import EngineAdapter

    found = []
    for info in pkgutil.walk_packages(runner.engines.__path__, "runner.engines."):
        module = importlib.import_module(info.name)
        found += [
            cls
            for cls in vars(module).values()
            if inspect.isclass(cls)
            and issubclass(cls, EngineAdapter)
            and not inspect.isabstract(cls)
            and cls.__module__ == module.__name__
        ]
    return found


def _fills(
    engine: Any, tmp_path: Path, direction: str, parameters: dict
) -> tuple[float, float]:
    """Entry and exit price of one signal-to-signal trade through ``run``."""
    from runner.engines.base import BacktestConfig
    from tests.helpers import write_ohlcv

    write_ohlcv(tmp_path, "SLIP", _engine_frame(), asset_class="equities")
    strategy_path = tmp_path / "strat.py"
    strategy_path.write_text(
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    n = len(df)\n"
        "    entries = pd.Series([i == 10 for i in range(n)], index=df.index)\n"
        "    exits = pd.Series([i == 20 for i in range(n)], index=df.index)\n"
        f"    direction = pd.Series({direction!r}, index=df.index)\n"
        "    return entries, exits, {'direction': direction}, []\n"
    )
    config = BacktestConfig(
        strategy_name="slip",
        symbols=["SLIP"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-01-31",
        initial_capital=100_000,
        risk_per_trade_pct=0.01,
        modeling_resolution="main_timeframe",
        data_dir=str(tmp_path),
        parameters={"fees": "zero", **parameters},
    )
    (trade,) = engine.run(config, str(strategy_path)).trades
    assert trade.direction == direction
    return trade.entry_price, trade.exits[-1].price


def _assert_prices_slippage(engine: Any, tmp_path: Path) -> None:
    """Both fills of a trade move adversely by exactly the modelled bps.

    ``{}`` is the auto model (5 bps on equities): the case in which no
    slippage is declared, so no gate would catch an engine that ignores it.
    """
    for direction, entry_side in (("LONG", 1), ("SHORT", -1)):
        entry, exit_ = _fills(engine, tmp_path, direction, {"slippage": "none"})
        for parameters, bps in (({}, 5.0), ({"slippage_bps": 50.0}, 50.0)):
            shift = entry_side * bps / 10_000
            assert _fills(engine, tmp_path, direction, parameters) == pytest.approx(
                (entry * (1 + shift), exit_ * (1 - shift)), rel=1e-12
            ), (direction, parameters)


class TestSlippageCapabilityIsReal:
    """#766: the declaration must be backed by the engine's own fills."""

    def test_every_shipped_adapter_is_registered_under_its_name(self) -> None:
        """Closes the loop for the proof below: no adapter escapes it."""
        from runner.engines.registry import get_engine
        from shared.constants import VALID_ENGINES

        classes = _shipped_adapter_classes()
        assert {type(get_engine(name)) for name in VALID_ENGINES} == set(classes)
        assert {cls().name for cls in classes} == set(VALID_ENGINES)

    @pytest.mark.parametrize(
        "adapter", _shipped_adapter_classes(), ids=lambda cls: cls.__name__
    )
    def test_every_engine_claiming_slippage_prices_it_into_fills(
        self, adapter: type, tmp_path: Path
    ) -> None:
        from runner.slippage import engine_supports_slippage

        engine = adapter()
        if engine_supports_slippage(engine):
            _assert_prices_slippage(engine, tmp_path)
        else:
            assert adapter.__name__ != "NativeAdapter"

    def test_the_proof_rejects_an_engine_that_only_claims_slippage(
        self, tmp_path: Path
    ) -> None:
        from runner.engines.native_adapter import NativeAdapter

        class _ClaimsButFillsGross(NativeAdapter):
            supports_slippage = True

            def run(self, config, strategy_path, progress_callback=None):
                gross = {
                    k: v for k, v in config.parameters.items() if k != "slippage_bps"
                }
                config.parameters = {**gross, "slippage": "none"}
                return super().run(config, strategy_path, progress_callback)

        with pytest.raises(AssertionError, match="LONG"):
            _assert_prices_slippage(_ClaimsButFillsGross(), tmp_path)
