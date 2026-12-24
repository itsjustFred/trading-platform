"""Native engine on every backtest path (#484, maintainer decision 2026-11-29).

Single backtests, optimization, grid / walk-forward / matrix and the API
paths the frontend calls all run on the native engine, so bid/ask fills from
#483 apply everywhere. These tests pin the *selection* defaults: each entry
point resolves to ``native`` unless the caller explicitly asks for another
engine, and a grid run on two-sided data fills a market buy at the ask.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pandas as pd
import pytest

from runner import optimizer
from runner.backtest_grid import run_backtest_grid
from runner.backtest_matrix import run_strategy_grid as matrix_run_strategy_grid
from runner.cli import build_parser
from runner.grid_tester import run_strategy_grid as grid_tester_run_strategy_grid
from runner.walkforward import run_walkforward
from shared.models import BacktestMeta, BacktestResult
from shared.strategy_registry import StrategyEntry
from tests.builders import make_backtest_config
from tests.helpers import write_ohlcv


def test_cli_run_engine_defaults_to_native():
    args = build_parser().parse_args(["run", "--strategy", "strategies/x/x.py"])
    assert args.engine == "native"


def test_cli_walkforward_engine_defaults_to_native():
    args = build_parser().parse_args(
        [
            "walkforward",
            "--strategy",
            "strategies/x/x.py",
            "--symbols",
            "EURUSD",
            "--start",
            "2024-01-01",
            "--end",
            "2024-06-30",
        ]
    )
    assert args.engine == "native"


def test_cli_grid_engine_defaults_to_native():
    args = build_parser().parse_args(["grid", "--strategy", "strategies/x/x.py"])
    assert args.engine == "native"


def test_backtest_grid_default_engine_is_native():
    assert (
        inspect.signature(run_backtest_grid).parameters["engine"].default == "native"
    )


def test_grid_tester_default_engine_is_native():
    assert (
        inspect.signature(grid_tester_run_strategy_grid)
        .parameters["engine_name"]
        .default
        == "native"
    )


def test_backtest_matrix_grid_default_engine_is_native():
    assert (
        inspect.signature(matrix_run_strategy_grid)
        .parameters["engine_name"]
        .default
        == "native"
    )


def test_walkforward_default_engine_is_native():
    assert (
        inspect.signature(run_walkforward).parameters["engine_name"].default
        == "native"
    )


def test_strategy_entry_engine_defaults_to_native(tmp_path: Path):
    entry = StrategyEntry(
        slug="plain",
        file_path=tmp_path / "plain.py",
        relative_file="plain.py",
        directory=tmp_path,
        documentation_path=None,
        meta={},
    )
    assert entry.engine == "native"


def test_optimizer_accepts_native_base_backtest(monkeypatch, tmp_path: Path):
    """The optimizer's engine gate must admit native base backtests (#484)."""
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir()
    monkeypatch.setattr(optimizer, "BACKTESTS_DIR", backtests_dir)

    result = BacktestResult(
        meta=BacktestMeta(
            id="bt_native_base",
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["no_such_strategy_slug"],
            backtest_start="2024-01-01",
            backtest_end="2024-06-30",
            data={"symbols": ["EURUSD"], "timeframes": ["1h"]},
            risk_per_trade_pct=0.01,
        ),
        trades=[],
    )
    result.save(backtests_dir / "bt_native_base.trades.json")

    config = optimizer.OptimizationConfig(
        base_backtest_id="bt_native_base",
        target_metric="sharpe",
        n_trials=1,
        parameter_ranges={"fast": {"type": "int", "min": 1, "max": 5}},
    )
    # Past the engine gate the run fails resolving the strategy file — the
    # pre-#484 gate rejected every non-vectorbt base backtest up front.
    with pytest.raises(FileNotFoundError, match="no_such_strategy_slug"):
        optimizer.run_optimization(config)


def _two_sided_frame(periods: int = 72) -> pd.DataFrame:
    stamps = pd.date_range("2024-01-02", periods=periods, freq="h", tz="UTC")
    close = [100.0 + (i % 7) * 0.1 for i in range(periods)]
    frame = pd.DataFrame(
        {
            "timestamp": stamps,
            "open": close,
            "high": [c + 0.3 for c in close],
            "low": [c - 0.3 for c in close],
            "close": close,
            "volume": [1000.0] * periods,
        }
    )
    for name in ("open", "high", "low", "close"):
        frame[f"ask_{name}"] = frame[name] + 0.5
    return frame


def _buy_once_strategy(path: Path) -> None:
    path.write_text(
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    entries = pd.Series(False, index=df.index)\n"
        "    exits = pd.Series(False, index=df.index)\n"
        "    entries.iloc[2] = True\n"
        "    exits.iloc[10] = True\n"
        "    return entries, exits, {}, []\n",
        encoding="utf-8",
    )


def test_backtest_grid_runs_native_and_fills_buy_at_ask(tmp_path: Path):
    """End-to-end: a default grid cell runs native and buys at the ask (#484)."""
    strategy = tmp_path / "buy_once.py"
    _buy_once_strategy(strategy)
    data_dir = tmp_path / "data"
    frame = _two_sided_frame()
    write_ohlcv(
        data_dir, "EURUSD", frame, timeframe="1h", source="test_source",
        asset_class="forex",
    )

    summary = run_backtest_grid(
        strategy=str(strategy),
        symbols=["EURUSD"],
        timeframes=["1h"],
        start="2024-01-02",
        end="2024-01-04",
        capital=100_000.0,
        risk_pct=0.01,
        params={"fees": "zero", "slippage": "none"},
        output_dir=tmp_path / "grid_out",
        data_dir=str(data_dir),
        save_sqlite=False,
        skip_existing=False,
    )

    runs = summary["runs"]
    assert len(runs) == 1
    assert runs[0]["status"] == "ok", runs[0]
    output = Path(runs[0]["output"])
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["meta"]["engine"] == "native"

    trades = payload["trades"]
    assert trades, "expected the buy-once strategy to trade"
    entry = trades[0]
    # The signal fires on bar index 2; the native engine fills the market buy
    # at the NEXT bar's ask open (bid open + 0.5 spread).
    fill_bar = frame.iloc[3]
    assert entry["entry_price"] == pytest.approx(float(fill_bar["ask_open"]))


def _write_strategy(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")


def test_native_run_accepts_entry_stop_signal_key(tmp_path: Path):
    """``entry_stop`` is honoured: the native engine maps it to a pending
    stop entry order (#525), so the #484 refusal no longer fires."""
    from runner.engines.native_adapter import NativeAdapter

    strategy = tmp_path / "entry_stop_strategy.py"
    _write_strategy(
        strategy,
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    entries = pd.Series(False, index=df.index)\n"
        "    exits = pd.Series(False, index=df.index)\n"
        "    indicators = {'entry_stop': pd.Series(0.0, index=df.index)}\n"
        "    return entries, exits, indicators, []\n",
    )
    adapter = NativeAdapter()
    strategy_path = str(strategy)

    result = adapter.run(_native_run_config(tmp_path), strategy_path)
    assert result.trades == []


def test_native_run_accepts_atr_sizing_keys(tmp_path: Path):
    """``atr*`` keys are consumed by native ATR sizing, not refused (#484).

    The removed vectorbt adapter sized risk from the first ``atr*`` signal
    when the bar carried no finite stop; native now does the same, so a
    strategy emitting a bare ``atr*`` key runs instead of being refused.
    """
    from runner.engines.native_adapter import NativeAdapter

    strategy = tmp_path / "atr_sizing_strategy.py"
    _write_strategy(
        strategy,
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    entries = pd.Series(False, index=df.index)\n"
        "    exits = pd.Series(False, index=df.index)\n"
        "    indicators = {'atr_stop': pd.Series(1.0, index=df.index)}\n"
        "    return entries, exits, indicators, []\n",
    )

    result = NativeAdapter().run(_native_run_config(tmp_path), str(strategy))
    assert result.trades == []


def test_native_run_accepts_dynamically_built_entry_stop_key(tmp_path: Path):
    """A computed ``entry_stop`` key bypasses the static scan and is honoured
    at runtime like any other pending-entry signal (#525)."""
    from runner.engines.native_adapter import NativeAdapter

    strategy = tmp_path / "dynamic_entry_stop.py"
    _write_strategy(
        strategy,
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    entries = pd.Series(False, index=df.index)\n"
        "    exits = pd.Series(False, index=df.index)\n"
        "    key = 'entry' + '_stop'\n"
        "    indicators = {key: pd.Series(0.0, index=df.index)}\n"
        "    return entries, exits, indicators, []\n",
    )
    data_dir = tmp_path / "data"
    write_ohlcv(
        data_dir, "EURUSD", _two_sided_frame(), timeframe="1h",
        source="test_source", asset_class="forex",
    )
    config = make_backtest_config(
        start_date="2024-01-02",
        end_date="2024-01-05",
        symbols=["EURUSD"],
        timeframe="1h",
        data_dir=str(data_dir),
    )
    adapter = NativeAdapter()
    strategy_path = str(strategy)

    result = adapter.run(config, strategy_path)
    assert result.trades == []


def _native_run_config(tmp_path: Path):
    data_dir = tmp_path / "data"
    write_ohlcv(
        data_dir, "EURUSD", _two_sided_frame(), timeframe="1h",
        source="test_source", asset_class="forex",
    )
    return make_backtest_config(
        start_date="2024-01-02",
        end_date="2024-01-05",
        symbols=["EURUSD"],
        timeframe="1h",
        data_dir=str(data_dir),
    )


def test_native_run_accepts_entry_stop_in_dataframe_output(tmp_path: Path):
    """DataFrame-returning strategies get the same honouring (#525)."""
    from runner.engines.native_adapter import NativeAdapter

    strategy = tmp_path / "df_entry_stop.py"
    _write_strategy(
        strategy,
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    out = df.copy()\n"
        "    out['entries'] = False\n"
        "    out['exits'] = False\n"
        "    col = 'entry' + '_stop'\n"
        "    out[col] = 0.0\n"
        "    return out\n",
    )
    adapter = NativeAdapter()
    config = _native_run_config(tmp_path)
    strategy_path = str(strategy)

    result = adapter.run(config, strategy_path)
    assert result.trades == []


def test_native_run_accepts_all_nan_entry_stop(tmp_path: Path):
    """An all-NaN ``entry_stop`` column is inert and runs cleanly (#525)."""
    from runner.engines.native_adapter import NativeAdapter

    strategy = tmp_path / "nan_entry_stop.py"
    _write_strategy(
        strategy,
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    entries = pd.Series(False, index=df.index)\n"
        "    exits = pd.Series(False, index=df.index)\n"
        "    indicators = {'entry_stop': pd.Series(float('nan'), index=df.index)}\n"
        "    return entries, exits, indicators, []\n",
    )
    adapter = NativeAdapter()
    config = _native_run_config(tmp_path)
    strategy_path = str(strategy)

    result = adapter.run(config, strategy_path)
    assert result.trades == []


def test_native_run_accepts_dynamically_built_atr_key(tmp_path: Path):
    """A computed ``atr*`` key bypasses the static scan and still runs —
    native consumes it for sizing like the removed adapter did."""
    from runner.engines.native_adapter import NativeAdapter

    strategy = tmp_path / "dynamic_atr.py"
    _write_strategy(
        strategy,
        "import pandas as pd\n\n\n"
        "def generate_signals(df, params):\n"
        "    entries = pd.Series(False, index=df.index)\n"
        "    exits = pd.Series(False, index=df.index)\n"
        "    key = 'atr' + '_value'\n"
        "    indicators = {key: pd.Series(1.0, index=df.index)}\n"
        "    return entries, exits, indicators, []\n",
    )

    result = NativeAdapter().run(_native_run_config(tmp_path), str(strategy))
    assert result.trades == []


def test_native_run_accepts_valued_entry_stop_key(tmp_path: Path):
    """A valued ``entry_stop`` indicator is honoured, not refused (#525).

    The dead-key set is now empty, so the runtime backstop never fires for
    ``entry_stop`` — all-NaN and valued columns both run.
    """
    from runner.engine_pkg.trading_engine import TradeEngine

    frame = _two_sided_frame()
    engine = TradeEngine(
        make_backtest_config(
            start_date="2024-01-02",
            end_date="2024-01-05",
            symbols=["EURUSD"],
            timeframe="1h",
            parameters={"fees": "zero", "slippage": "none"},
        ),
        symbol="EURUSD",
    )

    def strategy_fn(df, params):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        dead = "entry" + "_stop"
        return entries, exits, {dead: pd.Series(1.0, index=df.index)}, []

    result = engine.run(frame, strategy_fn)
    assert result.trades == []


def test_dead_key_refusal_still_fires_for_registry_keys(monkeypatch):
    """The refusal machinery is retained for future dead keys: patching the
    registry back to refusing ``entry_stop`` restores the ValueError."""
    import shared.strategy_registry as registry
    from runner.engine_pkg.trading_engine import TradeEngine

    monkeypatch.setattr(
        registry, "VECTORBT_ONLY_SIGNAL_KEYS", frozenset({"entry_stop"})
    )

    frame = _two_sided_frame()
    engine = TradeEngine(
        make_backtest_config(
            start_date="2024-01-02",
            end_date="2024-01-05",
            symbols=["EURUSD"],
            timeframe="1h",
            parameters={"fees": "zero", "slippage": "none"},
        ),
        symbol="EURUSD",
    )

    def strategy_fn(df, params):
        entries = pd.Series(False, index=df.index)
        exits = pd.Series(False, index=df.index)
        dead = "entry" + "_stop"
        return entries, exits, {dead: pd.Series(1.0, index=df.index)}, []

    with pytest.raises(ValueError, match="entry_stop"):
        engine.run(frame, strategy_fn)


def test_native_adapter_refuses_a_dead_key_before_loading_the_strategy(
    monkeypatch, tmp_path
):
    """#766: the adapter's static scan refuses on its own. The strategy raises
    on import, so neither its code nor the runtime backstop above is reached."""
    import shared.strategy_registry as registry
    from runner.engines.native_adapter import (
        NativeAdapter,
        native_unsupported_signal_key_errors,
    )

    strategy = tmp_path / "dead_key.py"
    strategy.write_text(
        "raise RuntimeError('strategy was imported')\n"
        "def generate_signals(df, params):\n"
        "    return df['a'], df['b'], {'entry_stop': df['close']}, []\n"
    )
    assert native_unsupported_signal_key_errors(str(strategy)) == []

    monkeypatch.setattr(
        registry, "VECTORBT_ONLY_SIGNAL_KEYS", frozenset({"entry_stop"})
    )
    (error,) = native_unsupported_signal_key_errors(str(strategy))
    assert "no engine executes: entry_stop" in error
    config = make_backtest_config(
        start_date="2024-01-02",
        end_date="2024-01-05",
        symbols=["EURUSD"],
        timeframe="1h",
        data_dir=str(tmp_path),
        parameters={"fees": "zero", "slippage": "none"},
    )
    with pytest.raises(ValueError, match="no engine executes: entry_stop"):
        NativeAdapter().run(config, str(strategy))


def test_normalize_strategy_output_does_not_refuse_dead_signal_keys():
    """The live internal runner calls ``_normalize_strategy_output``
    directly; the dead-key refusal is a backtest gate and must not fire
    there (#484 follow-up)."""
    from runner.engine_pkg.trading_engine import TradeEngine

    frame = _two_sided_frame()
    engine = TradeEngine(
        make_backtest_config(
            start_date="2024-01-02",
            end_date="2024-01-05",
            symbols=["EURUSD"],
            timeframe="1h",
            parameters={"fees": "zero", "slippage": "none"},
        ),
        symbol="EURUSD",
    )
    entries = pd.Series(False, index=frame.index)
    exits = pd.Series(False, index=frame.index)
    dead = "entry" + "_stop"
    output = (
        entries,
        exits,
        {dead: pd.Series(1.0, index=frame.index)},
        [],
    )

    norm_entries, norm_exits, _indicators, _drawings = (
        engine._normalize_strategy_output(output, frame)
    )
    assert norm_entries is not None
    assert norm_exits is not None


def test_valid_engines_is_native_only_and_registry_refuses_the_rest():
    """#318: 'native' is the only selectable engine; removed engines refuse."""
    from shared.constants import VALID_ENGINES

    assert set(VALID_ENGINES) == {"native"}

    from runner.engines.registry import get_engine

    for removed in ("vectorbt", "lean", "pynecore", "signal_replay"):
        with pytest.raises(ValueError, match=removed) as exc_info:
            get_engine(removed)
        # The error must name the valid engines, not claim the removed one is available.
        assert str(exc_info.value).count(removed) == 1
        assert "Available: native" in str(exc_info.value)

    # #318 pre-mortem: the registry normalizes spelling itself, so a
    # mixed-case name from an edge guard, a queued child or stored JSON
    # resolves the same adapter instead of dying in the child.
    assert get_engine("NATIVE").name == "native"
    assert get_engine("  Native  ").name == "native"


def test_grid_record_defaults_to_native_engine():
    """Stored grid metadata defaults to native, never the removed engine."""
    from shared.db.models import GridRecord

    assert GridRecord(id="g1", strategy="s").engine == "native"


def test_stored_vectorbt_artifact_still_deserializes(tmp_path: Path):
    """#484: removing the engine must not break reading stored results —
    viewer/optimizer consumers still load ``engine="vectorbt"`` artifacts."""
    from shared.models import BacktestMeta, BacktestResult

    result = BacktestResult(
        meta=BacktestMeta(
            id="legacy-vectorbt",
            created_at="2024-01-01T00:00:00+00:00",
            engine="vectorbt",
            strategies=["example_sma"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-10",
            initial_capital=100_000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        ),
        trades=[],
    )
    path = result.save(tmp_path / "legacy-vectorbt.trades.json")

    loaded = BacktestResult.load(path)
    assert loaded.meta.engine == "vectorbt"
    assert loaded.meta.id == "legacy-vectorbt"


def test_agent_step_one_prompt_recommends_native_first():
    """#484: the auto-agent's framework menu leads with native."""
    from runner.agent_prompts import step_one_developer_prompt

    prompt = step_one_developer_prompt(requested_engine=None)
    assert "native" in prompt


def test_native_run_uses_the_parameter_defaults_of_the_loaded_source(
    monkeypatch, tmp_path: Path
):
    """A file swapped right after the load must not change the defaults (#735)."""
    from runner.engines import native_adapter

    source = (
        "import pandas as pd\n\n"
        "STRATEGY_META = {{'parameters': {{'lookback': {lookback}}}}}\n\n\n"
        "def generate_signals(df, params):\n"
        "    empty = pd.Series(False, index=df.index)\n"
        "    return empty, empty, {{}}, []\n"
    )
    strategy = tmp_path / "swapped_strategy.py"
    _write_strategy(strategy, source.format(lookback=1))
    real_load = native_adapter.load_strategy_module

    def _load_then_swap(path):
        module = real_load(path)
        _write_strategy(strategy, source.format(lookback=99))
        return module

    monkeypatch.setattr(native_adapter, "load_strategy_module", _load_then_swap)

    result = native_adapter.NativeAdapter().run(_native_run_config(tmp_path), str(strategy))

    assert result.meta.parameters["lookback"] == 1
