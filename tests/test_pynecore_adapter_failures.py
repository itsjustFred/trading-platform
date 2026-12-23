from __future__ import annotations

import subprocess
from pathlib import Path

import pandas as pd
import pytest

from runner.engines.base import BacktestConfig
from runner.engines.pynecore_adapter import PyneCoreAdapter
from tests.builders import make_backtest_config


def _write_ohlcv(tmp_path: Path, symbol: str) -> None:
    from shared import ohlcv_store

    stamps = pd.date_range("2024-01-02", periods=20, freq="D", tz="UTC")
    ohlcv_store.write_frame(
        tmp_path / "data",
        "test",
        symbol,
        "1d",
        pd.DataFrame(
            {
                "timestamp": stamps,
                "open": [100.0] * len(stamps),
                "high": [101.0] * len(stamps),
                "low": [99.0] * len(stamps),
                "close": [100.5] * len(stamps),
                "volume": [1000.0] * len(stamps),
            }
        ),
        asset_class="equities",
    )


def _config(tmp_path: Path, symbols: list[str]) -> BacktestConfig:
    return make_backtest_config(risk_per_trade_pct=0.01, parameters={"fees": "zero"},
        strategy_name="pyne_demo",
        symbols=symbols,
        timeframe="1d",
        start_date="2024-01-01",
        end_date="2024-02-01",
        initial_capital=100_000.0,
        data_dir=str(tmp_path / "data"),
        # Frozen engine: next_open is refused; declare the legacy close fill.
        signal_exit_fill="close",
    )


def _write_strategy(tmp_path: Path) -> Path:
    strategy = tmp_path / "pyne_demo.py"
    strategy.write_text("STRATEGY_META = {'name': 'pyne_demo'}\n", encoding="utf-8")
    return strategy


def test_missing_pyne_binary_fails_loudly(tmp_path, monkeypatch):
    strategy = _write_strategy(tmp_path)
    _write_ohlcv(tmp_path, "SPY")
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.shutil.which", lambda name: None
    )
    import sys as _sys
    monkeypatch.setattr(
        _sys, "executable", str(tmp_path / "python-without-pyne" / "bin" / "python")
    )

    adapter = PyneCoreAdapter()
    config = _config(tmp_path, ["SPY"])
    with pytest.raises(RuntimeError, match="pyne"):
        adapter.run(config, str(strategy))


def test_failed_pyne_run_fails_loudly(tmp_path, monkeypatch):
    strategy = _write_strategy(tmp_path)
    _write_ohlcv(tmp_path, "SPY")
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.shutil.which", lambda name: "/usr/bin/pyne"
    )

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.subprocess.run", fake_run
    )

    adapter = PyneCoreAdapter()
    config = _config(tmp_path, ["SPY"])
    with pytest.raises(RuntimeError, match="pyne_demo"):
        adapter.run(config, str(strategy))


def test_pyne_timeout_is_reported_as_failure(tmp_path, monkeypatch):
    strategy = _write_strategy(tmp_path)
    _write_ohlcv(tmp_path, "SPY")
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.shutil.which", lambda name: "/usr/bin/pyne"
    )

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pyne", timeout=300)

    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.subprocess.run", fake_run
    )

    adapter = PyneCoreAdapter()
    config = _config(tmp_path, ["SPY"])
    with pytest.raises(RuntimeError, match=r"SPY.*timed out after 300 seconds"):
        # The raise must be self-contained (symbol + timeout in str(exc)): the
        # logger.exception side channel is a superset, never the only carrier
        # of the failure detail (pre-mortem 16-B #10).
        adapter.run(config, str(strategy))


def test_stats_are_merged_across_symbols(tmp_path, monkeypatch):
    strategy = _write_strategy(tmp_path)
    _write_ohlcv(tmp_path, "SPY")
    _write_ohlcv(tmp_path, "QQQ")
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.shutil.which", lambda name: "/usr/bin/pyne"
    )

    seen_symbols: list[str] = []

    def fake_run(*args, **kwargs):
        # both symbols succeed; each writes its own stats so the adapter must
        # merge them (the old all_stats = ... overwrite would keep only QQQ's).
        # Every symbol also writes a symbol-unique key: shared keys alone cannot
        # distinguish merge (`update`) from overwrite (`=`) — the overwrite would
        # keep QQQ's values for the shared keys and still satisfy the assertions
        # below. `spy_only` surviving is the actual merge pin.
        cmd = args[0]
        data_csv = Path(cmd[cmd.index("--trade") - 1])
        symbol = data_csv.name.split("_")[0]
        seen_symbols.append(symbol)
        stats_csv = Path(cmd[cmd.index("--strat") + 1])
        stats_csv.write_text(
            "metric,value\n"
            + f"total_pnl,{100.0 if symbol == 'SPY' else 200.0}\n"
            + f"sharpe_ratio,{1.0 if symbol == 'SPY' else 2.0}\n"
            + ("spy_only,42.0\n" if symbol == "SPY" else "qqq_only,7.0\n"),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.subprocess.run", fake_run
    )

    result = PyneCoreAdapter().run(_config(tmp_path, ["SPY", "QQQ"]), str(strategy))
    assert result.meta.engine == "pynecore"
    # Both symbols ran and both contributed: the per-symbol stats are merged
    # (never overwritten by the last symbol) and the symbol-unique keys from
    # both symbols survive. Canonical keys (total_pnl, sharpe_ratio) are then
    # recomputed from the merged trades/equity curve and win a collision with
    # any per-symbol CSV value of the same name (contract §6), so they carry
    # the derived values rather than the CSV literals.
    assert sorted(seen_symbols) == ["QQQ", "SPY"]
    assert result.stats["spy_only"] == 42.0
    assert result.stats["qqq_only"] == 7.0
    assert result.stats["total_pnl"] != 100.0  # merged, not last-symbol-wins
    assert result.stats["sharpe_ratio"] != 1.0
    # The stats look the venue up by what was read, not by the constant "source" (#596).
    assert result.meta.data["datasets"] == {
        symbol: {"source": "test", "asset_class": "equities"}
        for symbol in ("SPY", "QQQ")
    }


def test_pyne_cli_executes_the_approval_bound_bytes(tmp_path, monkeypatch):
    """Survivor #11: the bytes the ``pyne`` CLI executes are the approval-bound
    snapshot: ``adapter.run`` must call ``require_generated_strategy_approval``
    with ``source_bytes`` equal to the file bytes for the CLI copy, and the
    written copy must equal those bytes (no second, unapproved disk read).
    """
    strategy = tmp_path / "pyne_demo.py"
    strategy.write_text("STRATEGY_META = {'name': 'pyne_demo'}\n", encoding="utf-8")
    file_bytes = strategy.read_bytes()
    _write_ohlcv(tmp_path, "SPY")
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.shutil.which", lambda name: "/usr/bin/pyne"
    )

    seen_source_bytes: list[bytes | None] = []

    def spy(path, *, strategies_root=None, force=False, source_bytes=None):
        seen_source_bytes.append(source_bytes)
        return None

    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.require_generated_strategy_approval", spy
    )

    copied_bytes: list[bytes] = []

    def fake_run(*args, **kwargs):
        cmd = list(args[0])
        copy_path = Path(cmd[cmd.index("run") + 1])
        copied_bytes.append(copy_path.read_bytes())
        stats_csv = Path(cmd[cmd.index("--strat") + 1])
        stats_csv.write_text("metric,value\ntotal_pnl,0.0\n", encoding="utf-8")
        return subprocess.CompletedProcess(args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("runner.engines.pynecore_adapter.subprocess.run", fake_run)

    adapter = PyneCoreAdapter()
    config = _config(tmp_path, ["SPY"])
    adapter.run(config, str(strategy))

    # The gate binds the snapshot to the executed bytes three times:
    # strategy-artifact loading, the helper-namespace load, and the pyne CLI
    # copy. Mutant #11 drops the last one (no approval of the executed copy).
    assert seen_source_bytes.count(file_bytes) == 3
    assert copied_bytes and copied_bytes[0] == file_bytes


@pytest.mark.parametrize("swap", ["after the first read", "during the first symbol"])
def test_a_run_keeps_the_code_and_defaults_it_read_first(tmp_path, monkeypatch, swap):
    """A file swapped during the run changes neither the parameters nor the code."""
    from runner.engines import pynecore_adapter

    source = "STRATEGY_META = {{'name': 'pyne_demo', 'parameters': {{'risk': {risk}}}}}\n"
    strategy = _write_strategy(tmp_path)
    strategy.write_text(source.format(risk=1), encoding="utf-8")
    _write_ohlcv(tmp_path, "SPY")
    _write_ohlcv(tmp_path, "QQQ")
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter.shutil.which", lambda name: "/usr/bin/pyne"
    )
    executed: list[str] = []
    fill_parameters: list[int] = []

    real_read = pynecore_adapter.read_strategy_bytes

    def swap_file():
        strategy.write_text(source.format(risk=99), encoding="utf-8")

    def read_then_swap(path):
        read = real_read(path)
        if swap == "after the first read":
            swap_file()
        return read

    monkeypatch.setattr(pynecore_adapter, "read_strategy_bytes", read_then_swap)

    def fake_run(cmd, *args, **kwargs):
        executed.append(Path(cmd[cmd.index("run") + 1]).read_text(encoding="utf-8"))
        Path(cmd[cmd.index("--trade") + 1]).write_text("", encoding="utf-8")
        swap_file()
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("runner.engines.pynecore_adapter.subprocess.run", fake_run)
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter._parse_trade_csv", lambda *args: []
    )
    monkeypatch.setattr(
        "runner.engines.pynecore_adapter._apply_fill_parity",
        lambda trades, df, config, parameters: fill_parameters.append(parameters["risk"]),
    )

    result = PyneCoreAdapter().run(_config(tmp_path, ["SPY", "QQQ"]), str(strategy))

    assert executed == [source.format(risk=1)] * 2
    assert fill_parameters == [1, 1]
    assert result.meta.parameters["risk"] == 1
