"""
Regression-Test fuer Strategie: QG-30Min ES Breakout Strategy

Smoke-Test: stellt sicher, dass zukuenftige Core-Updates die Strategie-Logik
nicht unbemerkt brechen. Getestet auf einem festen, kurzen Zeitraum.

Validiert am: 2026-12-02
Symbol/Timeframe: XAUUSD / 1h

Historie: am 2026-12-02 erneut kalibriert (72 Trades / 369.39 → 83 Trades
/ -872.26) nach dem bid/ask-Fill-Umstieg (#472); der Test las zuvor einen
veralteten lokalen ``data/``-Pfad und liest jetzt den Datensatz ueber
TP_TEST_OHLCV_DIR bzw. DATA_DIR, in CI an den gepinnten Dukascopy-Slice
gebunden (#474).
"""

import math
from pathlib import Path

import pytest

from runner.engines.native_adapter import NativeAdapter
from shared.constants import DATA_DIR
from tests.builders import make_backtest_config
from tests.helpers import (
    protective_stop_price,
    resolve_ohlcv_root,
    resolve_store_data_root,
)

STRATEGY_PATH = str(
    Path(__file__).parent.parent.parent
    / "strategies"
    / "qg_30min_es_breakout_strategy"
    / "qg_30min_es_breakout_strategy.py"
)

# Window retargeted: the old window (2006-01-02..2006-03-31) has no local
# coverage (XAUUSD/1h starts 2025-06-01) and is unrunnable.
TEST_START = "2025-06-02"
TEST_END = "2025-09-30"
TEST_SYMBOL = "XAUUSD"
TEST_TIMEFRAME = "1h"

# Golden-master re-baselined 2026-09-09 for the Pine-verified fade semantics
# (long: adx < 30 & close < breakout_long; short: adx > 30 & close <
# breakout_short with breakout_short = high - FRACT*|open-low|; exit 14:55 NY).
# The 42-trade/-3679.87 golden encoded the inverted breakout semantics from
# Cleanup #35 (long adx > 30 & close >= level), which contradicted the Pine.
# Older values before that: 62 trades / +9408.30 (fade era, different
# stop/exit handling). Re-baselined again 2026-12-02 for the #472 bid/ask
# fill change (72→83 trades, 369.39→-872.26) on the pinned slice (#474).
EXPECTED_TRADE_COUNT = 83
EXPECTED_NET_PROFIT = -872.26


@pytest.fixture(scope="module")
def backtest_result():
    engine = NativeAdapter()
    config = make_backtest_config(signal_exit_fill="close", parameters={"fees": "zero"},
        strategy_name="qg_30min_es_breakout_strategy",
        symbols=[TEST_SYMBOL],
        timeframe=TEST_TIMEFRAME,
        start_date=TEST_START,
        end_date=TEST_END,
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        data_dir=str(resolve_store_data_root(resolve_ohlcv_root(DATA_DIR))),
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

    def test_all_trades_have_a_protective_stop(self, backtest_result):
        """Jeder Trade muss einen Stop haben (post-#490: ``trade.stop_loss``
        bzw. ``meta["sizing_stop_loss"]``, nicht mehr ``meta["sl_price"]``)."""
        for trade in backtest_result.trades:
            assert protective_stop_price(trade) is not None, (
                f"Trade {trade.id}: kein Stop recorded"
            )

    def test_no_trade_exceeds_risk_limit(self, backtest_result):
        equity = backtest_result.meta.initial_capital
        assert equity > 0, "Initial capital must be positive"

        for trade in backtest_result.trades:
            sl = protective_stop_price(trade)
            assert sl is not None, f"Trade {trade.id}: kein Stop recorded"
            stop_dist = abs(trade.entry_price - sl)
            risk_usd = stop_dist * trade.quantity

            if equity <= 0:
                pytest.fail(f"Equity became non-positive before trade {trade.id}")

            risk_pct = risk_usd / equity
            assert risk_pct <= 0.015, (
                f"Trade {trade.id}: Risk {risk_pct*100:.2f}% ueberschreitet Limit von 1.5%"
            )
            equity += trade.pnl
