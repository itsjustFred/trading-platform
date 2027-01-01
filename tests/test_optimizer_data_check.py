"""The stored data of a window is checked once per study, and again when it changed."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import runner.optimizer as optimizer_module
from runner.engines.base import BacktestConfig
from shared import ohlcv_store
from tests.test_job_spec_window_routing import _deterministic_two_sided_ohlcv


def _write(root: Path, symbol: str, timeframe: str = "1h", bars: int = 30) -> None:
    ohlcv_store.write_frame(
        root,
        "synthetic",
        symbol,
        timeframe,
        _deterministic_two_sided_ohlcv(bars),
        asset_class="equities",
    )


def _config(tmp_path: Path, **overrides: Any) -> BacktestConfig:
    values: dict[str, Any] = {
        "strategy_name": "s",
        "symbols": ["AAA"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-02",
        "initial_capital": 1000.0,
        "data_dir": str(tmp_path),
    }
    return BacktestConfig(**{**values, **overrides})


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Any]:
    """The answers still to give (default: complete); every check made is logged."""
    made: list[Any] = []

    def ensure(**kwargs: Any) -> list[dict[str, Any]]:
        made.append(kwargs)
        return []

    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", ensure)
    optimizer_module._CHECKED_WINDOWS.clear()
    _write(tmp_path, "AAA")
    return made


def test_an_unchanged_window_is_checked_once(checks: list[Any], tmp_path: Path) -> None:
    for _ in range(3):
        optimizer_module._ensure_window_data(_config(tmp_path))

    assert len(checks) == 1
    assert checks[0]["symbols"] == ["AAA"]
    assert (checks[0]["start"], checks[0]["end"]) == ("2024-01-01", "2024-01-02")


@pytest.mark.parametrize(
    "change",
    [
        {"end_date": "2024-01-03"},
        {"start_date": "2023-12-31"},
        {"timeframe": "1d"},
        {"modeling_resolution": "open_close"},
        {"symbols": ["AAA", "BBB"]},
    ],
)
def test_another_window_is_checked(
    checks: list[Any], tmp_path: Path, change: dict[str, Any]
) -> None:
    _write(tmp_path, "BBB")
    optimizer_module._ensure_window_data(_config(tmp_path))
    optimizer_module._ensure_window_data(_config(tmp_path, **change))

    assert len(checks) == 2


def test_the_same_window_in_another_data_folder_is_checked(
    checks: list[Any], tmp_path: Path
) -> None:
    other = tmp_path / "other"
    _write(other, "AAA")
    for folder in (tmp_path, other, tmp_path, other):
        optimizer_module._ensure_window_data(_config(tmp_path, data_dir=str(folder)))

    assert [check["data_dir"] for check in checks] == [str(tmp_path), str(other)]


def test_changed_data_is_checked_again(checks: list[Any], tmp_path: Path) -> None:
    optimizer_module._ensure_window_data(_config(tmp_path))
    _write(tmp_path, "AAA", bars=40)
    optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 2

    path = ohlcv_store.list_datasets(tmp_path, symbol="AAA")[0].path
    copy = tmp_path / "copy.tmp"
    copy.write_bytes(path.read_bytes())
    copy.replace(path)
    optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 3


def test_a_changed_store_manifest_is_checked_again(
    checks: list[Any], tmp_path: Path
) -> None:
    optimizer_module._ensure_window_data(_config(tmp_path))
    manifest = ohlcv_store.read_manifest(tmp_path, "synthetic")
    manifest["AAA"]["asset_class"] = "metals"
    ohlcv_store.write_manifest(tmp_path, "synthetic", manifest)
    optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 2


def test_a_new_day_is_checked_again(
    checks: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a window may still lack depends on the current UTC day."""
    now = [datetime(2024, 1, 2, 23, 59, tzinfo=timezone.utc)]
    clock = SimpleNamespace(now=lambda tz: now[0].astimezone(tz))
    monkeypatch.setattr(optimizer_module, "datetime", clock)
    for _ in range(2):
        optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 1

    now[0] += timedelta(minutes=2)
    optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 2


def test_a_stat_preserving_rewrite_is_checked_again(
    checks: list[Any], tmp_path: Path
) -> None:
    optimizer_module._ensure_window_data(_config(tmp_path))
    path = ohlcv_store.list_datasets(tmp_path, symbol="AAA")[0].path
    before = path.stat()
    contents = bytearray(path.read_bytes())
    contents[len(contents) // 2] ^= 0xFF
    with open(path, "r+b") as handle:
        handle.write(contents)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (
        before.st_size,
        before.st_mtime_ns,
        before.st_ino,
    )
    optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 2


def test_a_replaced_segment_file_is_checked_again(
    checks: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tick and second data is stored in monthly files; any of them counts."""
    months = [tmp_path / f"AAA_S1_2024_0{month}.parquet" for month in (1, 2)]
    for path in months:
        path.write_bytes(b"old")
    entry = SimpleNamespace(path=months[0], segments=tuple(months))
    monkeypatch.setattr(ohlcv_store, "list_datasets", lambda *args, **kwargs: [entry])
    for _ in range(2):
        optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 1

    months[1].write_bytes(b"newer")
    optimizer_module._ensure_window_data(_config(tmp_path))
    assert len(checks) == 2


def test_a_backtest_runs_only_after_its_window_passed(
    checks: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)

    class _Engine:
        def run(self, *args: Any) -> Any:
            assert [(c["symbols"], c["start"], c["end"]) for c in checks] == [
                (["AAA"], "2024-01-01", "2024-01-02")
            ]
            raise LookupError("the engine was reached")

    monkeypatch.setattr(optimizer_module, "NativeAdapter", _Engine)
    with pytest.raises(LookupError, match="the engine was reached"):
        optimizer_module._run_native_backtest(config, Path("s.py"))

    def incomplete(**kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("no data for the window")

    optimizer_module._CHECKED_WINDOWS.clear()
    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", incomplete)
    with pytest.raises(RuntimeError, match="no data for the window"):
        optimizer_module._run_native_backtest(config, Path("s.py"))


def test_a_check_that_failed_or_downloaded_is_repeated(
    checks: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def ensure(**kwargs: Any) -> list[dict[str, Any]]:
        calls.append(1)
        if len(calls) <= 2:
            raise RuntimeError("OHLCV coverage has internal gaps")
        return [{"symbol": "AAA"}] if len(calls) == 3 else []

    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", ensure)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="internal gaps"):
            optimizer_module._ensure_window_data(_config(tmp_path))
    for _ in range(4):
        optimizer_module._ensure_window_data(_config(tmp_path))

    assert len(calls) == 4


def test_a_symbol_without_stored_data_is_always_checked(
    checks: list[Any], tmp_path: Path
) -> None:
    for _ in range(2):
        optimizer_module._ensure_window_data(_config(tmp_path, symbols=["AAA", "NONE"]))

    assert len(checks) == 2


def test_a_new_study_checks_again(
    checks: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    optimizer_module._ensure_window_data(_config(tmp_path))
    monkeypatch.setattr(optimizer_module, "_run_optimization", lambda *args, **kwargs: {})
    optimizer_module.run_optimization(
        optimizer_module.OptimizationConfig(
            base_backtest_id="x",
            target_metric="sharpe",
            parameter_ranges={"window": {"type": "int", "min": 2, "max": 3}},
        )
    )
    optimizer_module._ensure_window_data(_config(tmp_path))

    assert len(checks) == 2
