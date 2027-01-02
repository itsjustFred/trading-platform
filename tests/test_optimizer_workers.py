"""Worker processes change when a study's runs happen, never what it publishes."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import optuna
import pytest

import runner.optimizer as optimizer_module
import runner.window_workers as window_workers
from shared import constants, loaded_code
from tests.conftest import sandboxed_env
from tests.test_optimizer_repeated_window_runs import (
    _published,
    _run,
    study_env,  # noqa: F401 - fixture
)

TRIALS = 14


@pytest.fixture
def worker_env(
    study_env: list[optuna.Study],  # noqa: F811 - the imported fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> list[optuna.Study]:
    """The study environment with the real, seeded sampler and sandboxed workers."""
    monkeypatch.setattr(constants, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(
        window_workers,
        "_worker_environment",
        lambda: sandboxed_env(
            DATA_DIR=str(tmp_path / "data"), PYTHONPATH=str(window_workers.REPOSITORY_ROOT)
        ),
    )
    studies: list[optuna.Study] = []
    real_study = optuna.study.create_study

    def create_study(**kwargs: Any) -> optuna.Study:
        studies.append(real_study(**kwargs, sampler=optuna.samplers.TPESampler(seed=5)))
        return studies[-1]

    monkeypatch.setattr(optimizer_module.optuna, "create_study", create_study)
    return studies


def _config(**overrides: Any) -> optimizer_module.OptimizationConfig:
    values: dict[str, Any] = {
        "base_backtest_id": "base-repeat",
        "target_metric": "sharpe",
        "n_trials": TRIALS,
        "test_top_fraction": 0.5,
        "parameter_ranges": {"fast_length": {"type": "int", "min": 3, "max": 15}},
    }
    return optimizer_module.OptimizationConfig(**{**values, **overrides})


def _wait_for_workers(workers: window_workers.WindowWorkers, count: int) -> None:
    deadline = time.monotonic() + 120
    while workers.free() < count:
        assert time.monotonic() < deadline, "window workers did not start"
        time.sleep(0.05)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[window_workers.WindowWorkers]:
    """Every pool a study starts, held back until its workers are ready."""
    pools: list[window_workers.WindowWorkers] = []

    class _ReadyWorkers(window_workers.WindowWorkers):
        def __init__(self, count: int) -> None:
            super().__init__(count)
            pools.append(self)
            self.submitted: list[Any] = []
            self.answers: list[Any] = []
            _wait_for_workers(self, count)

        def submit(self, key: str, run: Any) -> None:
            self.submitted.append(run)
            super().submit(key, run)

        def take(self, key: str) -> Any:
            answer = super().take(key)
            self.answers.append(answer)
            return answer

    monkeypatch.setattr(window_workers, "WindowWorkers", _ReadyWorkers)
    return pools


def test_a_study_with_workers_publishes_the_same_result(
    worker_env: list[optuna.Study], started: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    alone = optimizer_module.run_optimization(_config())
    assert not started

    submitted_in_search: list[Any] = []
    real_validation = optimizer_module._evaluate_trials_on_validation

    def spy(**kwargs: Any) -> Any:
        submitted_in_search.extend(started[0].submitted)
        return real_validation(**kwargs)

    monkeypatch.setattr(optimizer_module, "_evaluate_trials_on_validation", spy)
    together = optimizer_module.run_optimization(_config(max_workers=3))

    assert _published(together, worker_env[1]) == _published(alone, worker_env[0])
    pool = started[0]
    segments = together["three_way"]["segments"]
    answered = [answer for answer in pool.answers if answer is not None]
    assert len(answered) >= TRIALS // 2, "the workers must have done real work"
    # Nothing but train may run while the search can still ask for a trial.
    assert submitted_in_search
    assert {run.request.start_date for run in submitted_in_search} == {
        segments["train"]["start"]
    }
    assert {run.request.start_date for run in pool.submitted} == {
        segments[name]["start"] for name in ("train", "validation", "test")
    }
    assert all(worker._process.poll() is not None for worker in pool._workers)


def test_killed_workers_do_not_change_the_result(
    worker_env: list[optuna.Study],
    started: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alone = optimizer_module.run_optimization(_config())
    real_measure = optimizer_module._WindowRuns.measure
    calls: list[int] = []

    def measure(self: Any, run: Any) -> Any:
        calls.append(1)
        if len(calls) == 4:
            for worker in started[0]._workers:
                worker._process.kill()
        return real_measure(self, run)

    monkeypatch.setattr(optimizer_module._WindowRuns, "measure", measure)
    together = optimizer_module.run_optimization(_config(max_workers=3))

    assert _published(together, worker_env[1]) == _published(alone, worker_env[0])
    assert "Window worker stopped" in caplog.text


def test_workers_are_not_used_after_the_code_on_disk_changed(
    worker_env: list[optuna.Study],
    started: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(window_workers, "_IMPORTED_AT", 0.0)
    payload = optimizer_module.run_optimization(_config(n_trials=2, max_workers=3))

    assert payload["best_params"]
    assert not started
    assert "platform code on disk is newer" in caplog.text


def test_a_worker_that_started_during_an_edit_is_not_used(
    worker_env: list[optuna.Study],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The edit comes after the check of ``open_workers`` and before the imports end."""
    answers = iter([False])
    monkeypatch.setattr(
        window_workers, "code_changed_since_start", lambda: next(answers, True)
    )
    pool = window_workers.open_workers(2)
    assert pool is not None
    try:
        for key in ("one", "two"):
            pool.submit(key, _run(tmp_path))
        assert [pool._pending[key].result(timeout=120) for key in ("one", "two")] == [None, None]
        pool._threads.shutdown(wait=True)  # both starts are over
        assert pool.free(queued=5) <= 0
        assert all(worker._process.poll() is not None for worker in pool._workers)
        assert "platform code changed on disk while it started" in caplog.text
    finally:
        pool.close()


def test_a_worker_knows_the_code_it_runs_before_its_first_run(
    worker_env: list[optuna.Study],
) -> None:
    source = Path(optimizer_module.__file__)
    pool = window_workers.WindowWorkers(1)
    try:
        _wait_for_workers(pool, 1)
        pool.submit(
            "hash", SimpleNamespace(measure=partial(loaded_code.loaded_sha256, source))
        )
        answer = pool._pending["hash"].result(timeout=120)
        assert answer is not None
        assert optimizer_module.pickle.loads(answer.outcome) == {
            hashlib.sha256(source.read_bytes()).hexdigest()
        }
    finally:
        pool.close()


def test_a_worker_gives_way_to_the_rest_of_the_machine(
    worker_env: list[optuna.Study],
) -> None:
    """The live daemon runs on the same machine as the studies."""
    own = os.nice(0)
    pool = window_workers.WindowWorkers(1)
    try:
        pool.submit("nice", SimpleNamespace(measure=partial(os.nice, 0)))
        answer = pool._pending["nice"].result(timeout=120)
        assert answer is not None
        assert optimizer_module.pickle.loads(answer.outcome) == min(
            19, own + window_workers.WORKER_NICENESS
        )
        assert window_workers.WORKER_NICENESS >= 5
    finally:
        pool.close()


def test_unchanged_code_is_recognised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(window_workers, "_IMPORTED_AT", time.time() + 1)
    assert window_workers.code_changed_since_start() is False


def test_a_run_that_fails_in_a_worker_is_left_to_the_study(
    worker_env: list[optuna.Study], tmp_path: Path
) -> None:
    pool = window_workers.WindowWorkers(1)
    try:
        _wait_for_workers(pool, 1)
        # No such symbol in the store: the engine refuses the run.
        pool.submit("bad", _run(tmp_path, symbols=["NOPE"]))
        assert pool.take("bad") is None
        assert pool.take("never submitted") is None
        assert pool.free() == 1, "the worker must survive a failed run"
    finally:
        pool.close()


def test_a_run_no_worker_has_begun_is_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    class _Slow:
        def wait_until_ready(self, log_level: int) -> None:
            pass

        def measure(self, run: Any) -> str:
            assert release.wait(60)
            return "measured"

        def stop(self) -> None:
            release.set()

    monkeypatch.setattr(window_workers, "_Worker", _Slow)
    pool = window_workers.WindowWorkers(1)
    try:
        _wait_for_workers(pool, 1)
        pool.submit("running", _run(tmp_path))
        pool.submit("queued", _run(tmp_path))
        while pool._threads._work_queue.qsize() > 1:
            time.sleep(0.01)
        assert pool.withdraw("queued")
        assert not pool.withdraw("running")
        assert pool.take("queued") is None
        assert pool.free() == 0
        release.set()
        assert pool.take("running") == "measured"
        assert pool.free() == 1
    finally:
        pool.close()


def test_a_worker_keeps_the_log_lines_of_a_run() -> None:
    class _Sized:
        def measure(self) -> str:
            logging.getLogger("some.engine").warning("sized on %s", "fallback")
            logging.getLogger("runner.job_trials").warning("kept on the legacy path")
            return "outcome"

    class _RoutingBug:
        def measure(self) -> str:
            logging.getLogger("runner.job_trials").error("bug")
            return "outcome"

    recorder = window_workers._Recorder()
    logging.getLogger().addHandler(recorder)
    try:
        answer = window_workers._answer(_Sized(), recorder)
        assert answer is not None
        assert answer.logs == [("some.engine", logging.WARNING, "sized on fallback")]
        assert window_workers._answer(_RoutingBug(), recorder) is None
    finally:
        logging.getLogger().removeHandler(recorder)


def test_the_study_logs_what_a_worker_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class _Answered:
        def knows(self, key: str) -> bool:
            return True

        def withdraw(self, key: str) -> bool:
            return False

        def take(self, key: str) -> Any:
            return window_workers.MeasuredRun(
                outcome=optimizer_module.pickle.dumps("outcome"),
                routing={},
                logs=[("some.engine", logging.WARNING, "100% sized")],
            )

    runs = optimizer_module._WindowRuns()
    runs._workers = _Answered()  # type: ignore[assignment]

    assert runs.measure(_run(tmp_path)) == "outcome"
    assert ("some.engine", logging.WARNING, "100% sized") in caplog.record_tuples


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_the_shadow_search_draws_what_the_study_draws_next(direction: str) -> None:
    """After a bad trial the next draw is known, also past the random start-up."""
    sign = 1.0 if direction == "maximize" else -1.0
    study = optuna.study.create_study(
        direction=direction, sampler=optuna.samplers.TPESampler(seed=3)
    )
    undisturbed = optuna.study.create_study(
        direction=direction, sampler=optuna.samplers.TPESampler(seed=3)
    )
    predicted: dict[int, int] = {}

    def draw(trial: Any) -> int:
        return trial.suggest_int("window", 1, 1000)

    def score(window: int, number: int) -> float:
        # Every trial after the third is worse than all before it.
        return sign * (window if number < 3 else -1000.0 - number)

    for number in range(30):
        trial = study.ask()
        window = draw(trial)
        shadow = optimizer_module._shadow_study(study)
        predicted[number + 1] = draw(shadow.ask())
        if number in predicted and number > 3:
            assert predicted[number] == window
        study.tell(trial, score(window, number))
        other = undisturbed.ask()
        assert draw(other) == window, "looking ahead must not move the study's sampler"
        undisturbed.tell(other, score(window, number))


def test_looking_ahead_does_not_log_new_studies(caplog: pytest.LogCaptureFixture) -> None:
    study = optuna.study.create_study(sampler=optuna.samplers.TPESampler(seed=3))
    study.ask()
    optuna_logger = logging.getLogger("optuna")
    optuna_logger.addHandler(caplog.handler)
    try:
        optimizer_module._shadow_study(study)
    finally:
        optuna_logger.removeHandler(caplog.handler)

    assert "shadow" not in caplog.text


def test_a_worker_answers_none_when_the_run_it_measures_fails(
    worker_env: list[optuna.Study], tmp_path: Path
) -> None:
    """The worker measured the failing run itself, then measured the next one.

    Waiting on the pending future (not ``take``) removes the race where
    ``take`` cancels the task before a worker thread picks it up.
    """
    class _Raising:
        def measure(self) -> str:
            raise RuntimeError("engine refused the run")

    assert window_workers._answer(_Raising(), window_workers._Recorder()) is None

    source = Path(optimizer_module.__file__)
    pool = window_workers.WindowWorkers(1)
    try:
        _wait_for_workers(pool, 1)
        pool.submit("bad", _run(tmp_path, symbols=["NOPE"]))
        assert pool._pending["bad"].result(timeout=120) is None
        assert pool.free() == 1, "the worker must survive a failed run"
        pool.submit(
            "good", SimpleNamespace(measure=partial(loaded_code.loaded_sha256, source))
        )
        answer = pool._pending["good"].result(timeout=120)
        assert answer is not None
        assert optimizer_module.pickle.loads(answer.outcome) == {
            hashlib.sha256(source.read_bytes()).hexdigest()
        }
    finally:
        pool.close()


@pytest.mark.parametrize(
    ("direction", "worst"),
    [("maximize", 10.0), ("minimize", 50.0)],
)
def test_the_shadow_study_scores_the_running_trial_as_the_worst_so_far(
    direction: str, worst: float
) -> None:
    study = optuna.create_study(
        direction=direction, sampler=optuna.samplers.TPESampler(seed=3)
    )
    for value in (10.0, 50.0, 30.0):
        trial = study.ask()
        trial.suggest_int("window", 1, 100)
        study.tell(trial, value)
    running = study.ask()
    running.suggest_int("window", 1, 100)

    shadow = optimizer_module._shadow_study(study)

    assert [trial.value for trial in shadow.trials] == [10.0, 50.0, 30.0, worst]
    assert shadow.trials[-1].state == optuna.trial.TrialState.COMPLETE


@pytest.mark.parametrize(
    ("direction", "bad"),
    [("maximize", 10.0), ("minimize", 50.0)],
)
def test_plan_search_tells_predicted_trials_the_worst_score(
    direction: str,
    bad: float,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Predicted trials are told the bad score, never the best one so far."""
    study = optuna.create_study(
        direction=direction, sampler=optuna.samplers.TPESampler(seed=3)
    )
    for value in (10.0, 50.0, 30.0):
        trial = study.ask()
        trial.suggest_int("window", 1, 100)
        study.tell(trial, value)
    running = study.ask()
    running.suggest_int("window", 1, 100)

    told: list[float] = []
    real_shadow_study = optimizer_module._shadow_study

    def recording_shadow(seen: optuna.Study) -> optuna.Study:
        shadow = real_shadow_study(seen)
        tell = shadow.tell

        def recording_tell(trial: Any, value: float) -> Any:
            told.append(value)
            return tell(trial, value)

        shadow.tell = recording_tell  # type: ignore[method-assign]
        return shadow

    monkeypatch.setattr(optimizer_module, "_shadow_study", recording_shadow)
    monkeypatch.setattr(optimizer_module, "DATA_DIR", tmp_path / "data")

    class _Free:
        def free(self, queued: int = 0) -> int:
            return 1

        def knows(self, key: str) -> bool:
            return False

        def submit(self, key: str, run: Any) -> None:
            pass

    runs = optimizer_module._WindowRuns()
    runs._workers = _Free()  # type: ignore[assignment]

    # Seven trials minus the four the shadow already holds: three predictions.
    runs.plan_search(study, lambda trial: _run(tmp_path), 7)

    assert told == [bad, bad, bad]


def test_a_strategy_edit_while_a_worker_measures_is_not_served_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer's key was taken before the edit, so the study re-measures."""
    begun = threading.Event()
    release = threading.Event()
    worker_outcome = optimizer_module._WindowOutcome(
        stats={"sharpe_ratio": 111.0},
        trade_count=1,
        subperiod_pnl={},
        moments=None,
        daily_observations=1,
    )

    class _BlockingWorker:
        def wait_until_ready(self, log_level: int) -> None:
            pass

        def measure(self, run: Any) -> Any:
            begun.set()
            assert release.wait(60)
            return window_workers.MeasuredRun(
                outcome=optimizer_module.pickle.dumps(worker_outcome),
                routing={},
                logs=[],
            )

        def stop(self) -> None:
            release.set()

    monkeypatch.setattr(window_workers, "_Worker", _BlockingWorker)
    monkeypatch.setattr(optimizer_module, "DATA_DIR", tmp_path / "data")
    parent_calls: list[Any] = []

    def measure(run: Any) -> Any:
        parent_calls.append(run)
        return optimizer_module._WindowOutcome(
            stats={"sharpe_ratio": 222.0},
            trade_count=1,
            subperiod_pnl={},
            moments=None,
            daily_observations=1,
        )

    monkeypatch.setattr(optimizer_module, "_measure_window_run", measure)
    runs = optimizer_module._WindowRuns()
    pool = window_workers.WindowWorkers(1)
    runs._workers = pool
    try:
        _wait_for_workers(pool, 1)
        run = _run(tmp_path)
        runs.plan([run])
        assert begun.wait(60), "the worker must have begun the run"
        (tmp_path / "strategy.py").write_text("A = 22\n", encoding="utf-8")
        release.set()

        assert runs.measure(run).stats == {"sharpe_ratio": 222.0}
        assert len(parent_calls) == 1
        # The re-measured outcome is the one the study keeps for this state.
        assert runs.measure(run).stats == {"sharpe_ratio": 222.0}
        assert len(parent_calls) == 1
    finally:
        pool.close()


def test_no_worker_survives_a_study_that_raises(
    worker_env: list[optuna.Study],
    started: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(**kwargs: Any) -> Any:
        raise RuntimeError("validation blew up")

    monkeypatch.setattr(optimizer_module, "_evaluate_trials_on_validation", boom)

    with pytest.raises(RuntimeError, match="validation blew up"):
        optimizer_module.run_optimization(_config(n_trials=2, max_workers=3))

    assert started
    assert all(worker._process.poll() is not None for worker in started[0]._workers)


def test_a_sampler_that_cannot_be_continued_only_stops_the_predictions(
    tmp_path: Path,
) -> None:
    class _Free:
        def free(self, queued: int = 0) -> int:
            return 1

    runs = optimizer_module._WindowRuns()
    runs._workers = _Free()  # type: ignore[assignment]
    study = optuna.study.create_study()
    study.ask()

    def suggest(trial: Any) -> Any:
        raise RuntimeError("no more trials")

    runs.plan_search(study, suggest, 10)
    assert runs._predict is False


@pytest.mark.parametrize(
    ("asked", "expected"), [({}, 1), ({"max_workers": 2}, 2), ({"max_workers": 64}, 4)]
)
def test_the_viewer_uses_processes_only_when_asked_to_and_as_far_as_there_is_room(
    monkeypatch: pytest.MonkeyPatch, asked: dict[str, int], expected: int
) -> None:
    monkeypatch.setattr(optimizer_module, "room_for_runs", lambda: 4)
    config = _config(**asked)

    assert optimizer_module.with_room_on_this_machine(config).max_workers == expected
