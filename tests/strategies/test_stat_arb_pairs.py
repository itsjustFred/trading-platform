"""
Regression-Test fuer Strategie: Statistical Arbitrage Pairs

Smoke-Test: stellt sicher, dass zukuenftige Core-Updates die Strategie-Logik
nicht unbemerkt brechen. Getestet auf einem festen Zeitraum mit genuegend Warmup.

Validiert am: 2026-09-09
Symbol/Timeframe: AAPL / 1d

Historie: Erwartungen am 2026-09-09 neu kalibriert (11 Trades / 4006.10
mit erfundenem ATR-Stop erzeugt, der 4 Trades frueh stoppte; Quelle:
nur z-Score-Exits, kein ATR-Stop — jetzt 7 Trades, alle
mean_reversion).
"""

import math
from pathlib import Path

import pytest

from runner.engines.native_adapter import NativeAdapter
from tests.builders import make_backtest_config

STRATEGY_PATH = str(Path(__file__).parent.parent.parent / "strategies" / "stat_arb_pairs" / "stat_arb_pairs.py")
TEST_START = "2021-01-01"
TEST_END = "2024-12-31"
TEST_SYMBOL = "AAPL"
TEST_TIMEFRAME = "1d"
EXPECTED_TRADE_COUNT = 7
EXPECTED_NET_PROFIT = 12224.60


@pytest.fixture(scope="module")
def backtest_result():
    engine = NativeAdapter()
    config = make_backtest_config(signal_exit_fill="close", parameters={"fees": "zero"},
        strategy_name="stat_arb_pairs",
        symbols=[TEST_SYMBOL],
        timeframe=TEST_TIMEFRAME,
        start_date=TEST_START,
        end_date=TEST_END,
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
    )
    return engine.run(config, STRATEGY_PATH)


class TestStrategyRegression:
    def test_trade_count(self, backtest_result):
        assert len(backtest_result.trades) == EXPECTED_TRADE_COUNT, (
            f"Erwartet {EXPECTED_TRADE_COUNT} Trades, erhalten {len(backtest_result.trades)}"
        )

    def test_net_profit(self, backtest_result):
        actual = sum(t.pnl for t in backtest_result.trades)
        assert math.isclose(actual, EXPECTED_NET_PROFIT, abs_tol=0.50), (
            f"Net Profit: erwartet {EXPECTED_NET_PROFIT:.2f}, erhalten {actual:.2f}"
        )

    def test_trade_meta_contains_core_indicator(self, backtest_result):
        for trade in backtest_result.trades:
            assert "ZScore" in trade.meta, f"Trade {trade.id}: 'ZScore' fehlt in trade.meta"
            # sl_price gibt es im Standard NICHT mehr (erfundener ATR-Stop
            # entfernt; nur mit use_atr_stop=true vorhanden).

    def test_no_trade_exceeds_risk_limit(self, backtest_result):
        equity = 100_000.0
        for trade in backtest_result.trades:
            risk_math = trade.meta.get("risk_math", {})
            stop_distance = risk_math.get("stop_distance")
            assert stop_distance is not None, (
                f"Trade {trade.id}: keine Stop-Distanz in risk_math"
            )
            assert stop_distance > 0, (
                f"Trade {trade.id}: Stop-Distanz nicht positiv: {stop_distance}"
            )
            risk_pct = (stop_distance * trade.quantity) / risk_math.get(
                "equity_at_entry", equity
            )
            assert risk_pct <= 0.015, (
                f"Trade {trade.id}: Risk {risk_pct*100:.2f}% ueberschreitet Limit von 1.5%"
            )
            equity += trade.pnl


def _random_walk_frame():
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(5)
    close = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.02, 500))))
    return pd.DataFrame(
        {
            "close": close,
            "high": close * 1.005,
            "low": close * 0.995,
            "open": close.shift(1).fillna(close.iloc[0]),
            "volume": 1_000_000.0,
        }
    )


def _load_strategy():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "statarb", str(Path(STRATEGY_PATH))
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSourceFidelity:
    def test_no_atr_stop_by_default_opt_in_emits_stop(self):
        mod = _load_strategy()
        df = _random_walk_frame()
        _, _, ind_default, _ = mod.generate_signals(df, {})
        assert "ATR" not in ind_default
        assert ind_default["sl_price"].dropna().empty
        _, _, ind_stop, _ = mod.generate_signals(df, {"use_atr_stop": True})
        assert "ATR" in ind_stop
        assert not ind_stop["sl_price"].dropna().empty

    def test_threshold_defaults_match_source(self):
        """Empty params trade exactly like the source's thresholds spelled out."""
        mod = _load_strategy()
        df = _random_walk_frame()
        source_defaults = {
            "lookback": 60,
            "entry_zscore": 2.0,
            "exit_zscore": 0.5,
            "stop_zscore": 4.0,
        }
        entries, exits, _, _ = mod.generate_signals(df, {})
        assert entries.any() and exits.any(), "the frame must exercise both thresholds"
        explicit_entries, explicit_exits, _, _ = mod.generate_signals(df, source_defaults)
        assert entries.equals(explicit_entries)
        assert exits.equals(explicit_exits)

    def test_atr_stop_defaults_match_source(self):
        """Empty params with use_atr_stop trade exactly like the spelled-out
        ATR defaults (atr_period=14, atr_stop_mult=2.0), on a frame where the
        ATR stop really fires - so an unpinned ATR default changes behaviour
        instead of silently passing."""
        mod = _load_strategy()
        df = _random_walk_frame()
        defaults = {"use_atr_stop": True, "atr_period": 14, "atr_stop_mult": 2.0}
        entries, exits, ind, _ = mod.generate_signals(df, {"use_atr_stop": True})
        assert entries.any() and exits.any(), "the frame must enter and exit"
        assert (
            ind["exit_reason"].dropna() == "stop_loss"
        ).any(), "the frame must trigger the ATR stop, or this pin vacuously passes"
        explicit_entries, explicit_exits, explicit_ind, _ = mod.generate_signals(
            df, defaults
        )
        assert entries.equals(explicit_entries)
        assert exits.equals(explicit_exits)
        assert ind["sl_price"].equals(explicit_ind["sl_price"])

    def test_default_zscore_stop_fires_at_minus_four(self):
        """A long entered near z = -2.5 is stopped out on the first bar at or below -4.0.

        The random-walk frame never reaches -4, so the stop threshold gets
        its own frame: calm bars, then a slow slide whose z-score steps
        -2.52, -3.36, -3.87, -4.07, -4.08. Only a stop in (3.87, 4.07] exits
        on exactly the -4.07 bar.
        """
        import numpy as np
        import pandas as pd

        mod = _load_strategy()
        log_returns = np.concatenate(
            [0.002 * np.sin(np.arange(120)), np.full(15, -0.002), np.zeros(20)]
        )
        close = pd.Series(100 * np.exp(np.cumsum(log_returns)))
        df = pd.DataFrame(
            {
                "close": close,
                "high": close * 1.005,
                "low": close * 0.995,
                "open": close.shift(1).fillna(close.iloc[0]),
                "volume": 1_000_000.0,
            }
        )

        entries, exits, ind, _ = mod.generate_signals(df, {})
        assert entries.any() and exits.any()
        first_entry = int(entries.to_numpy().argmax())
        first_exit = int(exits.to_numpy().argmax())
        zscore = ind["ZScore"]
        held = zscore.iloc[first_entry:first_exit]
        assert (held > -4.0).all(), "the position must be held while z is above -4"
        assert zscore.iloc[first_exit] <= -4.0
        assert ind["exit_reason"].iloc[first_exit] == "zscore_stop"
