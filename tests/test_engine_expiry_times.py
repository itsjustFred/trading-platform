"""``entry_expiry_time`` texts are parsed once, with the result pandas gives."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from runner.engine import TradeEngine
from runner.engine_pkg import trading_engine as module
from runner.engines.base import BacktestConfig
from tests.helpers import with_zero_fees


def _outcome(call):
    try:
        result = call()
    except Exception as error:  # except-kind: the error type and text are the outcome compared
        return type(error), str(error)
    return type(result), repr(result), getattr(result, "unit", None)


@pytest.mark.parametrize(
    "raw",
    [
        "2026-03-24T20:00:00+00:00", "2026-03-24T16:00:00-04:00", "2026-03-24T20:00:00Z",
        "2026-03-24 20:00", "2026-03-24", "2026-03-24T20:00:00.123456789+00:00",
        "2026-13-24T20:00:00+00:00", "2026-03-24 nonsense", "nonsense", "", "NaT", "20:00",
        "9999-12-31T23:59:59+00:00", np.str_("2026-03-24T20:00:00+00:00"),
        pd.Timestamp("2026-03-24 20:00", tz="America/New_York"), pd.NaT, None, True, 5, 1.5,
        datetime(2026, 3, 24, 20, tzinfo=timezone.utc), np.datetime64("2026-03-24T20:00"),
    ],
    ids=repr,
)
def test_same_as_pandas_on_every_read(raw):
    expected = _outcome(lambda: pd.to_datetime(raw, utc=True))
    if raw == "20:00":  # today at 20:00: the same unless midnight passes right here
        assert module._expiry_time(raw).time() == pd.to_datetime(raw, utc=True).time()
        return
    for _ in range(2):
        assert _outcome(lambda: module._expiry_time(raw)) == expected


@pytest.mark.parametrize("raw", ["now", "today", "20:00"])
def test_a_text_without_a_date_is_read_again(raw, monkeypatch):
    reads: list[object] = []
    original = pd.to_datetime

    def record(value, **kwargs):
        reads.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(module.pd, "to_datetime", record)
    module._expiry_time(raw)
    module._expiry_time(raw)
    assert reads == [raw, raw]


def test_a_run_parses_each_expiry_text_once(monkeypatch):
    bars = 200
    close = 100 + np.sin(np.arange(bars) / 5)
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-03-02", periods=bars, freq="min", tz="UTC"),
            "open": close, "high": close + 0.1, "low": close - 0.1, "close": close, "volume": 1.0,
        }
    )
    expiries = ["2026-03-02T01:00:00+00:00", "2026-03-02T03:10:00+00:00"]

    def strategy(df, params):
        fired = pd.Series(np.arange(bars) % 4 == 1)
        signals = {
            "entry_stop": df["close"] + 0.05,
            "stop_loss": df["close"] - 0.5,
            "take_profit": df["close"] + 0.5,
            "entry_expiry_time": pd.Series(np.where(np.arange(bars) < 60, *expiries), dtype=object),
        }
        return fired, pd.Series(False, index=df.index), signals, []

    def run():
        config = BacktestConfig(
            **with_zero_fees(
                {
                    "strategy_name": "expiry", "symbols": ["X"], "timeframe": "1m",
                    "start_date": "2026-03-02", "end_date": "2026-03-03",
                    "risk_per_trade_pct": 0.01, "parameters": {"fees": "zero", "slippage": "none"},
                }
            )
        )
        result = TradeEngine(config, symbol="X").run(frame, strategy)
        return [trade.to_dict() for trade in result.trades]

    reads: list[object] = []
    original = pd.to_datetime

    def record(value, *args, **kwargs):
        reads.append(value)
        return original(value, *args, **kwargs)

    module._dated_expiry_time.cache_clear()
    monkeypatch.setattr(module.pd, "to_datetime", record)
    trades = run()
    assert [read for read in reads if isinstance(read, str) and read in expiries] == expiries
    monkeypatch.setattr(module, "_expiry_time", lambda raw: original(raw, utc=True))
    assert trades and trades == run()
