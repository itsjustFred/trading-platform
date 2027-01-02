"""The pool every multi-backtest entry point shares, and the job sets on it."""

from __future__ import annotations

import inspect
import json
import pickle
import subprocess
import sys
import threading
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import runner.job as rjob
import runner.portfolio_optimizer as portfolio_optimizer
import runner.window_workers as window_workers
from shared import ohlcv_store
from tests.conftest import sandboxed_env
from tests.test_job_spec_window_routing import _deterministic_two_sided_ohlcv
from tests.worker_pools import all_stopped, record_pools

ROOT = Path(__file__).resolve().parents[1]


class _Run:
    def __init__(self, name: str, log: list[str]) -> None:
        self.name, self.log = name, log

    def measure(self) -> str:
        self.log.append(self.name)
        return f"{self.name} here"


class _Workers:
    """Stands in for the processes: ``begun`` runs can no longer be withdrawn."""

    def __init__(self, begun: dict[str, Any]) -> None:
        self.begun = begun
        self.withdrawn: list[str] = []

    def submit(self, key: str, run: Any) -> None:
        pass

    def withdraw(self, key: str) -> bool:
        if key in self.begun:
            return False
        self.withdrawn.append(key)
        return True

    def take(self, key: str) -> Any:
        return self.begun[key]

    def close(self) -> None:
        pass


def _answer(value: Any) -> window_workers.MeasuredRun:
    return window_workers.MeasuredRun(pickle.dumps(value), {}, [])


def _pool(workers: _Workers) -> window_workers.RunPool:
    return window_workers.RunPool(workers)  # type: ignore[arg-type]


def test_a_run_no_worker_has_begun_is_measured_here() -> None:
    log: list[str] = []
    pool = _pool(_Workers({"1": _answer("from a worker"), "2": None}))
    pending = pool.start([_Run(name, log) for name in ("a", "b", "c")])

    assert [run.outcome() for run in pending] == ["a here", "from a worker", "c here"]
    assert log == ["a", "c"], "c: its worker died, so it is measured again here"


def test_this_process_measures_one_run_at_a_time() -> None:
    """Threads sharing a pool wait for the workers, not for each other's core."""
    log: list[str] = []
    workers = _Workers({"0": _answer("from a worker")})
    pool = _pool(workers)
    (pending,) = pool.start([_Run("a", log)])
    got: list[str] = []
    with pool.here:
        waiting = threading.Thread(target=lambda: got.append(pending.outcome()))
        waiting.start()
        waiting.join(timeout=10)
        assert got == ["from a worker"]
    assert log == workers.withdrawn == []


def test_without_workers_every_run_is_measured_here_when_it_is_asked_for() -> None:
    log: list[str] = []
    with window_workers.open_pool(1, 3) as pool:
        _first, second, third = pool.start([_Run(name, log) for name in ("a", "b", "c")])
        assert log == []
        assert second.outcome() == "b here"
        assert third.outcome_if_begun() is None
    assert log == ["b"]


def test_a_run_a_worker_could_not_load_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_Run, "__module__", "__main__")

    with pytest.raises(TypeError, match="imported module"):
        _pool(_Workers({})).start([_Run("a", [])])


@pytest.mark.parametrize(
    ("at_once", "runs", "workers"), [(1, 9, 0), (4, 9, 3), (4, 2, 1), (4, 1, 0)]
)
def test_this_process_counts_as_one_of_the_runs_at_once(
    monkeypatch: pytest.MonkeyPatch, at_once: int, runs: int, workers: int
) -> None:
    asked: list[int] = []
    monkeypatch.setattr(window_workers, "open_workers", lambda count: asked.append(count))
    with window_workers.open_pool(at_once, runs):
        pass
    assert asked == [workers]


@pytest.mark.parametrize(
    ("cores", "free_gb", "expected"),
    [(4, 100.0, 4), (4, 6.0, 2), (4, 1.0, 1), (128, 1000.0, 64)],
)
def test_auto_is_what_the_machine_has_room_for(
    monkeypatch: pytest.MonkeyPatch, cores: int, free_gb: float, expected: int
) -> None:
    monkeypatch.setattr(window_workers.os, "sched_getaffinity", lambda pid: set(range(cores)))
    monkeypatch.setattr(window_workers, "_available_memory", lambda: int(free_gb * 1e9))

    assert window_workers.workers_arg("auto") == window_workers.room_for_runs() == expected
    assert window_workers.workers_arg("3") == 3, "a number stands"


def test_the_free_memory_is_read_from_this_machine() -> None:
    assert 10**7 < window_workers._available_memory() < 10**14


def test_unknown_free_memory_means_one_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def unknown() -> int:
        raise FileNotFoundError("/proc/meminfo")

    monkeypatch.setattr(window_workers, "_available_memory", unknown)
    assert window_workers.room_for_runs() == 1


@pytest.mark.parametrize("count", [0, -1, 65, 1.5, True, "2"])
def test_a_senseless_count_is_refused(count: Any, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_workers"):
        window_workers.check_runs_at_once(count)
    with pytest.raises(ValueError, match="max_workers"):
        rjob.run_jobs([], tmp_path, max_workers=count)


class _ReadsPrices:
    """Whether a worker keeps the prices it read for its next run."""

    def measure(self) -> bool:
        return ohlcv_store._kept_frames._users > 0


def test_a_worker_keeps_the_prices_it_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pools = record_pools(monkeypatch, tmp_path)
    with window_workers.open_pool(2, 2) as pool:
        assert [run.outcome() for run in pool.start([_ReadsPrices()] * 2)] == [True, True]
    assert None not in pools[0].answers


# ─── Job sets ────────────────────────────────────────────────────────────────


@pytest.fixture
def store(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    ohlcv_store.write_frame(
        root,
        "synthetic",
        "TESTJOB",
        "1h",
        _deterministic_two_sided_ohlcv(900),
        asset_class="equities",
    )
    return root


def _spec(store: Path, **overrides: Any) -> rjob.JobSpec:
    dataset = ohlcv_store.list_datasets(store)[0]
    return rjob.JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "example_sma",
            "engine": "platform",
            "params": [{"fast_length": fast} for fast in (5, 8, 11)],
            "symbols": ["TESTJOB"],
            "timeframes": ["1h"],
            "range": {"from": str(dataset.first)[:10], "to": str(dataset.last)[:10]},
            "data": {
                "source": "synthetic",
                "manifest_sha": rjob.manifest_sha256(store, "synthetic"),
            },
            "fees": "zero",
            "fills": "bid_ask",
            "risk_per_trade_pct": 0.01,
            **overrides,
        }
    )


def _files(out: Path) -> dict[str, Any]:
    """Every file of a job set, without the times it ran at."""
    # ``id`` is the strategy and the second the run was made in.
    times = {"generated_at", "created_at", "resolved_at", "disclosure", "id"}

    def stable(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items() if key not in times}
        return [stable(item) for item in value] if isinstance(value, list) else value

    return {
        str(path.relative_to(out)): stable(json.loads(path.read_text()))
        if path.suffix == ".json"
        else path.read_bytes()
        for path in sorted(out.rglob("*"))
        if path.is_file()
    }


def test_a_job_set_in_workers_writes_the_same_files(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pools = record_pools(monkeypatch, store)
    alone = rjob.run_jobs(_spec(store), tmp_path / "alone", data_dir=store)
    assert not pools
    together = rjob.run_jobs(_spec(store), tmp_path / "together", data_dir=store, max_workers=3)

    assert [pool.count for pool in pools] == [2]
    assert len(pools[0].answers) == 3
    assert None not in pools[0].answers, "the workers must have run every job"
    assert all_stopped(pools[0])
    assert [job.directory.name for job in together] == [job.directory.name for job in alone]
    assert all(job.trade_count for job in alone)
    assert _files(tmp_path / "together") == _files(tmp_path / "alone")


def test_after_a_failure_only_jobs_already_running_are_finished(
    tmp_path: Path, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = rjob.run_jobs(
        _spec(store, params={"fast_length": 11}), tmp_path / "done", data_dir=store
    )
    specs = [_spec(store, params={"fast_length": fast}) for fast in (5, 8, 11, 14)]
    ran: list[Any] = []

    def run_job(job: rjob.JobSpec, out_dir: Any, **_kwargs: Any) -> Any:
        ran.append(job.params)
        raise rjob.JobSpecError("no such data")

    monkeypatch.setattr(rjob, "run_job", run_job)
    # The third job is with a worker when the first one fails.
    workers = _Workers({"2": _answer(done[0])})
    monkeypatch.setattr(window_workers, "open_workers", lambda count: workers)

    with pytest.raises(rjob.JobSpecError, match="no such data"):
        rjob.run_jobs(specs, tmp_path / "out", data_dir=store, max_workers=2)

    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert ran == [{"fast_length": 5}]
    assert sorted(workers.withdrawn) == ["0", "1", "3"]
    assert [job["directory"] for job in summary["jobs"]] == [done[0].directory.name]
    assert [job["params"] for job in summary["failed_jobs"]] == [{"fast_length": 5}]


def test_the_command_line_hands_its_jobs_to_workers(store: Path, tmp_path: Path) -> None:
    """``python -m`` runs a module as ``__main__``, whose classes no worker can load."""
    spec = tmp_path / "spec.json"
    spec.write_text(_spec(store).model_dump_json(by_alias=True))
    done = subprocess.run(
        [
            *(sys.executable, "-m", "runner.job", "run", "--spec", str(spec)),
            *("--out", str(tmp_path / "out"), "--data-dir", str(store), "--max-workers", "2"),
        ],
        cwd=ROOT,
        env=sandboxed_env(DATA_DIR=str(store), PYTHONPATH=str(ROOT)),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    assert len(json.loads(done.stdout)) == 3


@pytest.mark.parametrize(
    ("flags", "count"),
    [([], 1), (["--max-workers", "3"], 3), (["--max-workers", "auto"], 7)],
)
def test_a_job_set_uses_processes_only_when_asked_to(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], count: int
) -> None:
    counts: list[int] = []
    monkeypatch.setattr(window_workers, "room_for_runs", lambda: 7)
    monkeypatch.setattr(
        rjob, "run_jobs", lambda *args, **kwargs: counts.append(kwargs["max_workers"]) or []
    )
    spec = tmp_path / "spec.json"
    spec.write_text(_spec(store).model_dump_json(by_alias=True))

    assert rjob.main(["run", "--spec", str(spec), "--out", str(tmp_path / "out"), *flags]) == 0
    assert counts == [count]


def test_a_portfolio_of_specs_passes_the_number_on(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def run_jobs(_specs: Any, _out: Any, **kwargs: Any) -> Any:
        received.update(kwargs)
        raise _Stop

    monkeypatch.setattr(portfolio_optimizer, "run_jobs", run_jobs)
    with pytest.raises(_Stop):
        portfolio_optimizer.optimize_portfolio_job_specs(
            [_spec(store)], out_dir=tmp_path, max_workers=3
        )

    assert received["max_workers"] == 3
    assert set(received) <= set(inspect.signature(rjob.run_jobs).parameters)


def test_linux_ends_a_worker_before_the_live_daemon_when_memory_runs_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A lost worker costs one repeated backtest, a lost daemon leaves trades alone."""
    score = Path("/proc/self/oom_score_adj")
    read = SimpleNamespace(measure=partial(score.read_text, "ascii"))
    opened = record_pools(monkeypatch, tmp_path)

    with window_workers.open_pool(2, 2) as pool:
        worker_score = pool.start([read])[0].outcome()

    assert opened[0].answers[0] is not None
    assert int(worker_score) == min(1000, int(score.read_text("ascii")) + 500)
