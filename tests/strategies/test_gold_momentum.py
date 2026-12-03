"""
Regression-Test fuer Strategie: Gold Momentum

Smoke-Test: stellt sicher, dass zukuenftige Core-Updates die Strategie-Logik
nicht unbemerkt brechen. Getestet auf einem festen, kurzen Zeitraum.

Validiert am: 2026-12-02
Symbol/Timeframe: XAUUSD / 1h

Historie: Erwartungen am 2026-09-09 neu kalibriert (29 Trades / 15439.32
waren mit erfundenem ATR-Stop, diskreter MACD-Cross/RSI-50/40-Logik und
SMA-geglaettetem RSI/ATR erzeugt; Quelle: kontinuierlicher Score,
Wilder-RSI14, Wilder-ATR14, kein ATR-Stop). Am 2026-12-02 erneut
kalibriert (36 Trades / 2503.90 → 39 Trades / 10460.61) nach dem
bid/ask-Fill-Umstieg (#472); der Test liest jetzt den Datensatz ueber
TP_TEST_OHLCV_DIR bzw. DATA_DIR und ist in CI an den gepinnten
Dukascopy-Slice gebunden (#474).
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

STRATEGY_PATH = str(Path(__file__).parent.parent.parent / "strategies" / "gold_momentum" / "gold_momentum.py")
TEST_START = "2025-10-01"
TEST_END = "2025-12-31"
TEST_SYMBOL = "XAUUSD"
TEST_TIMEFRAME = "1h"
EXPECTED_TRADE_COUNT = 39
EXPECTED_NET_PROFIT = 10460.61


@pytest.fixture(scope="module")
def backtest_result():
    engine = NativeAdapter()
    config = make_backtest_config(signal_exit_fill="close", parameters={"fees": "zero"},
        strategy_name="gold_momentum",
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

    def test_core_indicators_emitted(self):
        """Momentum_Score und MACD_Line sind Teil des Strategy-Outputs.

        Contract post-#490: der Engine-Reicher gibt Indicators nicht mehr
        pro Trade in ``trade.meta`` aus — geprueft wird der
        ``generate_signals``-Output auf einem synthetischen Frame.
        """
        import numpy as np
        import pandas as pd

        mod = _load_strategy()
        rng = np.random.default_rng(7)
        close = pd.Series(2000 + np.cumsum(rng.normal(0.5, 8, 300)))
        df = pd.DataFrame(
            {
                "close": close,
                "high": close * 1.002,
                "low": close * 0.998,
                "open": close.shift(1).fillna(close.iloc[0]),
                "volume": 1000.0,
            }
        )
        _, _, ind, _ = mod.generate_signals(df, {})
        assert "Momentum_Score" in ind, "Momentum_Score fehlt im Indicator-Output"
        assert "MACD_Line" in ind, "MACD_Line fehlt im Indicator-Output"
        # sl_price gibt es im Standard NICHT mehr (erfundener ATR-Stop
        # entfernt; nur mit use_atr_stop=true vorhanden).

    def test_no_trade_exceeds_risk_limit(self, backtest_result):
        equity = 100_000.0
        for trade in backtest_result.trades:
            stop_distance = None
            sl = protective_stop_price(trade)
            if sl is not None:
                stop_distance = abs(trade.entry_price - sl)
            assert stop_distance is not None, (
                f"Trade {trade.id}: keine Stop-Distanz recorded"
            )
            assert stop_distance > 0, (
                f"Trade {trade.id}: Stop-Distanz nicht positiv: {stop_distance}"
            )
            entry_equity = trade.meta.get("equity_at_entry") or equity
            risk_pct = (stop_distance * trade.quantity) / entry_equity
            # XAUUSD wird teils gecappt (max_position_exposure) -> Risiko
            # darf unter, aber nie ueber dem Limit liegen.
            assert risk_pct <= 0.015, (
                f"Trade {trade.id}: Risk {risk_pct*100:.2f}% ueberschreitet Limit von 1.5%"
            )
            equity += trade.pnl


def _load_strategy():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "gold", str(Path(STRATEGY_PATH))
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSourceFidelity:
    def test_provenance_is_desenyon(self):
        mod = _load_strategy()
        assert mod.STRATEGY_META["tags"]["source"] == "desenyon-github"
        assert "desenyon" in mod.STRATEGY_META["source_url"]

    def test_rsi_is_wilder_not_sma(self):
        import numpy as np
        import pandas as pd

        mod = _load_strategy()
        rng = np.random.default_rng(7)
        close = pd.Series(2000 + np.cumsum(rng.normal(0.5, 8, 300)))
        df = pd.DataFrame(
            {
                "close": close,
                "high": close * 1.002,
                "low": close * 0.998,
                "open": close.shift(1).fillna(close.iloc[0]),
                "volume": 1000.0,
            }
        )
        _, _, ind, _ = mod.generate_signals(df, {})
        rsi = ind["RSI"].dropna()
        # Wilder-Referenz direkt nachgerechnet.
        delta = close.diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        ag = gain.ewm(alpha=1.0 / 14, min_periods=14, adjust=False).mean()
        al = loss.ewm(alpha=1.0 / 14, min_periods=14, adjust=False).mean()
        expected = 100 - (100 / (1 + ag / al.replace(0, np.nan)))
        pd.testing.assert_series_equal(
            rsi, expected.dropna(), check_names=False, rtol=1e-9
        )

    def test_no_stop_by_default_opt_in_emits_stop(self):
        import numpy as np
        import pandas as pd

        mod = _load_strategy()
        rng = np.random.default_rng(7)
        close = pd.Series(2000 + np.cumsum(rng.normal(0.5, 8, 300)))
        df = pd.DataFrame(
            {
                "close": close,
                "high": close * 1.002,
                "low": close * 0.998,
                "open": close.shift(1).fillna(close.iloc[0]),
                "volume": 1000.0,
            }
        )
        _, _, ind_default, _ = mod.generate_signals(df, {})
        assert ind_default["sl_price"].dropna().empty
        _, _, ind_stop, _ = mod.generate_signals(df, {"use_atr_stop": True})
        assert not ind_stop["sl_price"].dropna().empty
