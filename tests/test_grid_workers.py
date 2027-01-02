"""``use_processes`` changes where a grid cell runs, never its row or artifact."""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

import runner.backtest_grid as bg
import runner.backtest_matrix as matrix
import runner.cli as runner_cli
import runner.engines.native_adapter as native_adapter
import runner.job as rjob
import runner.window_workers as window_workers
from shared import constants, ohlcv_store
from tests.test_job_spec_window_routing import _deterministic_two_sided_ohlcv
from tests.worker_pools import all_stopped, record_pools

SYMBOLS = ["TESTONE", "TESTTWO"]
#: What differs between two runs of the same cell: when they ran. The
#: provenance note's ``disclosure`` text repeats its ``resolved_at``.
RUN_TIMES = {"started_at", "finished_at", "created_at", "resolved_at", "disclosure"}


@pytest.fixture
def pools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """A sandboxed store with two symbols, and every pool opened."""
    root = tmp_path / "data"
    for index, symbol in enumerate(SYMBOLS):
        ohlcv_store.write_frame(
            root,
            "synthetic",
            symbol,
            "1h",
            _deterministic_two_sided_ohlcv(700 + 200 * index),
            asset_class="equities",
        )
    for module in (native_adapter, rjob, constants):
        monkeypatch.setattr(module, "DATA_DIR", root)
    return record_pools(monkeypatch, root)


def _grid(tmp_path: Path, name: str, **overrides: Any) -> dict[str, Any]:
    dataset = ohlcv_store.list_datasets(tmp_path / "data")[0]
    arguments: dict[str, Any] = {
        "strategy": "strategies/example_sma/example_sma.py",
        "symbols": SYMBOLS,
        "timeframes": ["1h"],
        "start": str(dataset.first)[:10],
        "end": str(dataset.last)[:10],
        "params": {"fees": "zero"},
        "output_dir": tmp_path / name,
        "data_dir": str(tmp_path / "data"),
        "save_sqlite": False,
    }
    return bg.run_backtest_grid(**{**arguments, **overrides})


def _stable(value: Any, output_dir: Path) -> Any:
    """``value`` without run times and without the name of the output folder."""
    if isinstance(value, dict):
        return {k: _stable(v, output_dir) for k, v in value.items() if k not in RUN_TIMES}
    if isinstance(value, list):
        return [_stable(item, output_dir) for item in value]
    return value.replace(str(output_dir), "OUT") if isinstance(value, str) else value


def test_cells_in_processes_give_the_same_rows_and_artifacts(
    pools: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relayed: list[Any] = []
    monkeypatch.setattr(
        window_workers.MeasuredRun, "relay_logs", lambda answer: relayed.append(answer)
    )
    alone = _grid(tmp_path, "alone")
    together = _grid(tmp_path, "together", max_workers=2, use_processes=True)

    assert alone["ok"] == together["ok"] == 2
    assert None not in pools[0].answers, "the workers must have run every cell"
    assert relayed == pools[0].answers, "what a cell logged belongs in the grid's log"
    assert _stable(together["runs"], tmp_path / "together") == _stable(
        alone["runs"], tmp_path / "alone"
    )
    for row, other in zip(alone["runs"], together["runs"], strict=True):
        first, second = (json.loads(Path(r["output"]).read_text()) for r in (row, other))
        assert first["trades"]
        assert _stable(second, tmp_path / "together") == _stable(first, tmp_path / "alone")
    assert all_stopped(pools[0])


def test_a_cell_written_by_a_worker_is_reused_by_resume(
    pools: list[Any], tmp_path: Path
) -> None:
    _grid(tmp_path, "cells", max_workers=2, use_processes=True)
    again = _grid(tmp_path, "cells", skip_existing=True)

    assert again["skipped_existing"] == 2


def test_a_lost_worker_leaves_its_cells_to_the_grid(
    pools: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_measure = window_workers._Worker.measure

    def measure(self: Any, run: Any) -> Any:
        self._process.kill()
        return real_measure(self, run)

    monkeypatch.setattr(window_workers._Worker, "measure", measure)
    summary = _grid(tmp_path, "cells", max_workers=2, use_processes=True)

    assert pools[0].answers == [None, None]
    assert summary["ok"] == 2


@pytest.mark.parametrize("workers_start", [True, False], ids=["lost worker", "no workers"])
def test_a_raising_cell_is_a_failed_row_as_with_threads(
    pools: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers_start: bool
) -> None:
    real_cell = bg.run_one_backtest

    def cell(**task: Any) -> dict[str, Any]:
        if task["symbol"] == "TESTONE":
            raise RuntimeError("raised before the cell's own error handling")
        return real_cell(**task)

    monkeypatch.setattr(bg, "run_one_backtest", cell)
    monkeypatch.setattr(window_workers._Worker, "measure", lambda self, run: None)
    if not workers_start:
        monkeypatch.setattr(window_workers, "open_workers", lambda count: None)
    threads = _grid(tmp_path, "threads", max_workers=2)
    processes = _grid(tmp_path, "processes", max_workers=2, use_processes=True)

    assert (processes["ok"], processes["failed"]) == (threads["ok"], threads["failed"]) == (1, 1)
    failed = [
        next(row for row in summary["runs"] if row["status"] == "failed")
        for summary in (processes, threads)
    ]
    assert failed[0] == failed[1]
    # The row is the thread path's pre-existing contract, not just equal
    # between the two paths: a change to the shared helper must fail here.
    assert failed[0] == {
        "status": "failed",
        "error": "grid cell raised outside isolation: raised before the cell's own error handling",
        "error_class": "fanout",
    }
    assert (tmp_path / "processes" / "grid_summary.json").is_file()


@pytest.mark.parametrize(
    ("max_workers", "use_processes"), [(1, True), (2, False)], ids=["one cell", "threads"]
)
def test_processes_are_used_only_on_request(
    pools: list[Any], tmp_path: Path, max_workers: int, use_processes: bool
) -> None:
    summary = _grid(tmp_path, "cells", max_workers=max_workers, use_processes=use_processes)

    assert summary["ok"] == 2
    assert not pools


@pytest.mark.parametrize("other", [{"use_subprocess": True}, {"load_result": lambda spec: None}])
def test_processes_do_not_combine_with_the_other_modes(
    tmp_path: Path, other: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="use_processes cannot be combined"):
        bg.run_backtest_grid(
            strategy="strategies/example_sma/example_sma.py",
            output_dir=tmp_path,
            use_processes=True,
            **other,
        )


@pytest.mark.parametrize("module", [bg, matrix], ids=["grid", "matrix"])
@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], (1, False)),
        (["--max-workers", "3"], (3, True)),
        (["--max-workers", "auto"], (4, True)),
        (["--max-workers", "3", "--subprocess"], (3, False)),
    ],
)
def test_the_command_lines_use_processes_only_when_asked_to(
    monkeypatch: pytest.MonkeyPatch, module: Any, flags: list[str], expected: tuple[Any, bool]
) -> None:
    """Of the module itself and of ``runner.cli``."""
    command = "grid" if module is bg else "matrix"
    calls: list[dict[str, Any]] = []

    def run(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"failed": 0, "failed_cells": 0}

    monkeypatch.setattr(window_workers, "room_for_runs", lambda: 4)
    for patched in (module, runner_cli):
        monkeypatch.setattr(patched, f"run_backtest_{command}", run)
    monkeypatch.setattr(sys, "argv", [command, "-s", "x", *flags])
    module.main()
    args = runner_cli.build_parser().parse_args([command, "-s", "x", *flags])
    args.func(args)

    assert [(call["max_workers"], call["use_processes"]) for call in calls] == [expected] * 2


def _matrix(tmp_path: Path, name: str, **overrides: Any) -> dict[str, Any]:
    dataset = ohlcv_store.list_datasets(tmp_path / "data")[0]
    arguments: dict[str, Any] = {
        "strategy_identifiers": ["example_sma", "donchian_breakout_atr"],
        "symbols": SYMBOLS,
        "timeframes": ["1h"],
        "start": str(dataset.first)[:10],
        "end": str(dataset.last)[:10],
        "params": {"fees": "zero", "slippage": "none"},
        "output_dir": tmp_path / name,
        "data_dir": str(tmp_path / "data"),
        "save_sqlite": False,
    }
    return matrix.run_backtest_matrix(**{**arguments, **overrides})


def test_the_matrix_shares_one_pool_between_its_strategies(
    pools: list[Any], tmp_path: Path
) -> None:
    alone = _matrix(tmp_path, "alone", strategy_workers=1)
    assert not pools
    together = _matrix(tmp_path, "together", max_workers=3, use_processes=True)

    assert alone["ok_cells"] == together["ok_cells"] == 4
    assert [pool.count for pool in pools] == [2]
    assert len(pools[0].answers) == 4
    assert None not in pools[0].answers, "the workers must have run every cell"
    assert all_stopped(pools[0])
    assert together["effective_total_workers"] == together["max_workers"] == 3
    for key in ("runs", "strategy_overview", "daily_equity_rows"):
        assert _stable(together[key], tmp_path / "together") == _stable(
            alone[key], tmp_path / "alone"
        )
    for name in ("matrix_matrix.csv", "matrix_daily_equity.csv"):
        text = (tmp_path / "together" / name).read_text()
        assert text.replace("/together/", "/alone/") == (tmp_path / "alone" / name).read_text()


@pytest.mark.parametrize("other", [{"use_subprocess": True}, {"load_result": lambda spec: None}])
def test_processes_of_the_matrix_do_not_combine_with_the_other_modes(
    pools: list[Any], tmp_path: Path, other: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="use_processes cannot be combined"):
        _matrix(tmp_path, "refused", use_processes=True, **other)


def test_the_matrix_limits_the_processes_it_starts(
    pools: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    monkeypatch.setattr(
        matrix, "open_pool", lambda at_once, runs: asked.append(at_once) or nullcontext()
    )
    assert _matrix(tmp_path, "many", max_workers=1000, use_processes=True)["max_workers"] == 64
    with pytest.raises(ValueError, match="max_workers"):
        _matrix(tmp_path, "none", max_workers=0, use_processes=True)
    assert asked == [64]
