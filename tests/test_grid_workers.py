"""``use_processes`` changes where a grid cell runs, never its row or artifact."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import runner.backtest_grid as bg
import runner.cli as runner_cli
import runner.engines.native_adapter as native_adapter
import runner.job as rjob
import runner.window_workers as window_workers
from shared import constants, ohlcv_store
from tests.conftest import sandboxed_env
from tests.test_job_spec_window_routing import _deterministic_two_sided_ohlcv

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
    monkeypatch.setattr(
        window_workers,
        "_worker_environment",
        lambda: sandboxed_env(
            DATA_DIR=str(root), PYTHONPATH=str(window_workers.REPOSITORY_ROOT)
        ),
    )
    opened: list[Any] = []

    class _Recording(window_workers.WindowWorkers):
        def __init__(self, count: int) -> None:
            super().__init__(count)
            self.count = count
            self.answers: list[Any] = []
            opened.append(self)

        def take(self, key: str) -> Any:
            # Wait for a worker, so the test does not depend on their start-up.
            self._pending[key].exception(timeout=120)
            self.answers.append(super().take(key))
            return self.answers[-1]

    monkeypatch.setattr(window_workers, "WindowWorkers", _Recording)
    return opened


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
    assert all(worker._process.poll() is not None for worker in pools[0]._workers)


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
        monkeypatch.setattr(bg, "open_workers", lambda count: None)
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


def test_the_flag_reaches_the_grid() -> None:
    parser = bg.build_parser()
    assert bg.run_options(parser.parse_args(["-s", "x"]))["use_processes"] is False
    assert bg.run_options(parser.parse_args(["-s", "x", "--processes"]))["use_processes"] is True


@pytest.mark.parametrize(("flags", "expected"), [([], False), (["--processes"], True)])
def test_the_flag_of_the_shared_command_line_reaches_the_grid(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], expected: bool
) -> None:
    received: dict[str, Any] = {}
    monkeypatch.setattr(
        runner_cli,
        "run_backtest_grid",
        lambda **kwargs: received.update(kwargs) or {"failed": 0},
    )
    args = runner_cli.build_parser().parse_args(["grid", "-s", "x", *flags])
    args.func(args)

    assert received["use_processes"] is expected
