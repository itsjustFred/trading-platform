"""ATR sizing parity with the removed vectorbt adapter (#484 follow-up).

The vectorbt adapter sized risk from the first published ``atr*`` signal when
the entry bar carried no finite stop level — ``stop_distance`` was the raw
ATR value (multiplier 1.0, no strategy ``atr_stop_mult``) — and recorded but
never armed a protective stop from it. Native must size identically and must
not turn the ATR distance into a live stop either. Golden values below were
captured by running ``VectorbtAdapter`` on ``origin/main`` @ 20dc8887 against
the same synthetic frame (qty 500.0 = 100_000 x 1% / ATR 2.0).
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from runner.engines.native_adapter import NativeAdapter
from tests.builders import make_backtest_config
from tests.helpers import write_ohlcv


def _frame(periods: int = 40) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-02", periods=periods, freq="h", tz="UTC"),
            "open": [100.0 + (i % 5) * 0.2 for i in range(periods)],
            "high": [100.3 + (i % 5) * 0.2 for i in range(periods)],
            "low": [99.7 + (i % 5) * 0.2 for i in range(periods)],
            "close": [100.0 + (i % 5) * 0.2 for i in range(periods)],
            "volume": [1000.0] * periods,
        }
    )


def _strategy(path: Path, indicators: str) -> None:
    path.write_text(
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    entries = pd.Series(False, index=df.index)\n"
        "    exits = pd.Series(False, index=df.index)\n"
        "    entries.iloc[2] = True\n"
        "    exits.iloc[12] = True\n"
        f"    indicators = {indicators}\n"
        "    return entries, exits, indicators, []\n",
        encoding="utf-8",
    )


def _config(tmp_path: Path):
    data_dir = tmp_path / "data"
    write_ohlcv(
        data_dir, "EURUSD", _frame(), timeframe="1h",
        source="test_source", asset_class="forex",
    )
    return make_backtest_config(
        start_date="2024-01-02",
        end_date="2024-01-03",
        symbols=["EURUSD"],
        timeframe="1h",
        data_dir=str(data_dir),
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero", "slippage": "none"},
        signal_exit_fill="close",
    )


def test_native_sizes_from_atr_when_stop_column_is_all_nan(tmp_path: Path):
    """gold_momentum's case: ``ATR`` + an all-NaN ``sl_price``.

    vectorbt on main sized this trade at qty 500.0 (risk 1_000 / ATR 2.0)
    and filled at 100.6; the ATR distance sized the position but never armed
    a stop. Native must reproduce both.
    """
    strategy = tmp_path / "atr_sizing.py"
    _strategy(
        strategy,
        "{'ATR': pd.Series(2.0, index=df.index), "
        "'sl_price': pd.Series(float('nan'), index=df.index)}",
    )

    result = NativeAdapter().run(_config(tmp_path), str(strategy))

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.entry_price == pytest.approx(100.6)
    assert trade.quantity == pytest.approx(500.0)
    # The ATR distance is sizing-only: no protective stop may be armed, so
    # the exit stays the strategy's own signal exit.
    assert trade.stop_loss is None
    assert trade.exits[-1].reason == "signal"


def test_native_sizes_from_atr_when_no_stop_key_is_published(tmp_path: Path):
    """A bare ``atr*`` key with no stop-level key sizes the same way."""
    strategy = tmp_path / "atr_only.py"
    _strategy(strategy, "{'atr': pd.Series(2.0, index=df.index)}")

    result = NativeAdapter().run(_config(tmp_path), str(strategy))

    assert len(result.trades) == 1
    assert result.trades[0].quantity == pytest.approx(500.0)


def test_native_declared_stop_wins_over_atr(tmp_path: Path):
    """A finite stop level keeps precedence: distance is |entry - stop|."""
    strategy = tmp_path / "stop_and_atr.py"
    _strategy(
        strategy,
        "{'ATR': pd.Series(2.0, index=df.index), "
        "'sl_price': pd.Series(95.0, index=df.index)}",
    )

    result = NativeAdapter().run(_config(tmp_path), str(strategy))

    assert len(result.trades) == 1
    trade = result.trades[0]
    # Fill at 100.6; the armed stop sits at 95.0 -> distance 5.6.
    assert trade.quantity == pytest.approx(1000.0 / 5.6)
    assert trade.stop_loss == pytest.approx(95.0)


def test_native_explicit_stop_distance_wins_over_atr(tmp_path: Path):
    """``stop_distance`` is the strategy's own distance and beats ``atr*``."""
    strategy = tmp_path / "distance_and_atr.py"
    _strategy(
        strategy,
        "{'ATR': pd.Series(2.0, index=df.index), "
        "'stop_distance': pd.Series(4.0, index=df.index)}",
    )

    result = NativeAdapter().run(_config(tmp_path), str(strategy))

    assert len(result.trades) == 1
    assert result.trades[0].quantity == pytest.approx(250.0)


def test_native_atr_nan_falls_back_to_default_stop_distance(tmp_path: Path):
    """An all-NaN ``atr*`` series carries no distance: the fallback applies."""
    strategy = tmp_path / "atr_nan.py"
    _strategy(
        strategy,
        "{'ATR': pd.Series(float('nan'), index=df.index)}",
    )

    result = NativeAdapter().run(_config(tmp_path), str(strategy))

    assert len(result.trades) == 1
    # fallback_stop_pct 2% of the 100.6 fill -> distance 2.012.
    assert result.trades[0].quantity == pytest.approx(1000.0 / (100.6 * 0.02))


def test_native_atr_first_published_column_wins(tmp_path: Path):
    """Multiple ``atr*`` keys: the first in publication order supplies the
    distance — the same first-column scan the removed vectorbt adapter ran
    (``_find_indicator_series`` iterated ``signals.columns`` in order)."""
    strategy = tmp_path / "atr_two.py"
    _strategy(
        strategy,
        "{'atr_wide': pd.Series(4.0, index=df.index), "
        "'atr_narrow': pd.Series(1.0, index=df.index)}",
    )

    result = NativeAdapter().run(_config(tmp_path), str(strategy))

    assert len(result.trades) == 1
    # distance 4.0 (atr_wide, published first) -> qty 1000 / 4.0.
    assert result.trades[0].quantity == pytest.approx(250.0)


def test_native_atr_nonpositive_value_is_refused(tmp_path: Path):
    """vectorbt raised on a non-finite or non-positive ATR; native does too."""
    strategy = tmp_path / "atr_bad.py"
    _strategy(strategy, "{'ATR': pd.Series(-1.0, index=df.index)}")

    adapter = NativeAdapter()
    config = _config(tmp_path)
    strategy_path = str(strategy)

    with pytest.raises(ValueError, match="ATR value must be finite and > 0"):
        adapter.run(config, strategy_path)
