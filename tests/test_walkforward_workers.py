"""Worker processes change when a walk-forward fold runs, never what it reports."""

from __future__ import annotations

import inspect
import json
import logging
import pickle
import sys
from pathlib import Path
from typing import Any

import pytest

import runner.cli as runner_cli
import runner.engines.native_adapter as native_adapter
import runner.job as rjob
import runner.job_trials as job_trials
import runner.walkforward as wf_module
import runner.window_workers as window_workers
from shared import constants, ohlcv_store
from tests.test_job_spec_window_routing import _deterministic_two_sided_ohlcv
from tests.worker_pools import all_stopped, record_pools

SYMBOL = "TESTWIN"


@pytest.fixture
def pools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """A sandboxed store, and every worker pool a walk-forward run opens."""
    root = tmp_path / "data"
    ohlcv_store.write_frame(
        root,
        "synthetic",
        SYMBOL,
        "1h",
        _deterministic_two_sided_ohlcv(4000),
        asset_class="equities",
    )
    for module in (native_adapter, rjob, constants):
        monkeypatch.setattr(module, "DATA_DIR", root)
    return record_pools(monkeypatch, root)


def _report(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    frame = ohlcv_store.list_datasets(tmp_path / "data")[0]
    arguments: dict[str, Any] = {
        "strategy": "strategies/example_sma/example_sma.py",
        "symbols": [SYMBOL],
        "timeframe": "1h",
        "start": str(frame.first)[:10],
        "end": str(frame.last)[:10],
        "train_months": 2,
        "test_months": 1,
        "risk_pct": 0.01,
        "params": {"fees": "zero"},
        "output_dir": tmp_path / "reports",
        "min_oos_daily_observations": 5,
    }
    report = wf_module.run_walkforward(**{**arguments, **overrides})
    unstable = {"created_at", "output_path"}
    return {key: value for key, value in report.items() if key not in unstable}


def test_folds_in_workers_give_the_same_report(pools: list[Any], tmp_path: Path) -> None:
    alone = _report(tmp_path)
    assert not pools

    together = _report(tmp_path, max_workers=2)

    assert json.dumps(together, default=str) == json.dumps(alone, default=str)
    assert len(alone["folds"]) >= 2
    # Both sides lose the test curve together when a fold drops it.
    assert all(fold["oos_equity_curve"] for fold in alone["folds"])
    assert all(fold["oos_daily_observations"] > 0 for fold in alone["folds"])
    assert sum(fold["is_stats"]["total_trades"] for fold in alone["folds"]) > 0
    assert sum(alone["job_routing"][key] for key in ("job_spec", "legacy")) == 2 * len(
        alone["folds"]
    )
    pool = pools[0]
    assert len(pool.answers) == 2 * len(alone["folds"])
    assert None not in pool.answers, "the workers must have measured every fold"
    assert all_stopped(pool)


def test_every_setting_of_a_fold_is_passed_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new fold setting that ``run_walkforward`` forgets would keep its default."""
    received: list[set[str]] = []
    expected = set(inspect.signature(wf_module._run_fold_backtest).parameters)

    def fold(**kwargs: Any) -> dict[str, Any]:
        received.append(set(kwargs))
        return {}

    monkeypatch.setattr(wf_module, "_run_fold_backtest", fold)
    wf_module.run_walkforward(
        strategy="strategies/example_sma/example_sma.py",
        symbols=[SYMBOL],
        start="2024-01-01",
        end="2024-06-30",
        train_months=1,
        test_months=1,
        output_dir=tmp_path,
    )

    # The ledger is the active one of the run, so worker processes can have their own.
    assert received
    assert all(names == expected - {"ledger"} for names in received)


def test_a_fold_reports_its_own_train_and_test_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fold(*, start: str, end: str, **kwargs: Any) -> dict[str, Any]:
        curve = [{"time": start, "equity": 100.0}]
        return {"window": [start, end], "_equity_curve": curve, "_daily_returns": []}

    monkeypatch.setattr(wf_module, "_run_fold_backtest", fold)
    report = wf_module.run_walkforward(
        strategy="strategies/example_sma/example_sma.py",
        symbols=[SYMBOL],
        start="2024-01-01",
        end="2024-06-30",
        train_months=1,
        test_months=1,
        output_dir=tmp_path,
    )

    assert len(report["folds"]) >= 2
    for row in report["folds"]:
        # Nothing but the stats: only the test window publishes a curve.
        assert row["is_stats"] == {"window": [row["train_start"], row["train_end"]]}
        assert row["oos_stats"]["window"] == [row["test_start"], row["test_end"]]
        assert [point["time"] for point in row["oos_equity_curve"]] == [row["test_start"]]


def test_a_fold_that_fails_raises_the_same_error(pools: list[Any], tmp_path: Path) -> None:
    with pytest.raises(Exception) as alone:
        _report(tmp_path, symbols=["NOPE"])
    with pytest.raises(type(alone.value)) as together:
        _report(tmp_path, symbols=["NOPE"], max_workers=2)

    assert str(together.value) == str(alone.value)
    assert all_stopped(pools[0])


def test_a_worker_that_dies_gives_the_same_report(
    pools: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alone = _report(tmp_path)
    measure = window_workers._Worker.measure

    def die(self: Any, run: Any) -> Any:
        self._process.kill()
        self._process.wait()
        return measure(self, run)

    monkeypatch.setattr(window_workers._Worker, "measure", die)
    together = _report(tmp_path, max_workers=2)

    assert json.dumps(together, default=str) == json.dumps(alone, default=str)
    pool = pools[0]
    assert pool.answers, "the run must have opened a pool"
    assert all(answer is None for answer in pool.answers)
    assert all_stopped(pool)


def test_no_more_workers_than_folds(pools: list[Any], tmp_path: Path) -> None:
    _report(tmp_path, max_workers=64, train_months=4, test_months=1)

    # This process measures one of them.
    assert pools[0].count == len(pools[0].answers) - 1 < 63


def test_an_engine_of_the_caller_stays_in_this_process(
    pools: list[Any], tmp_path: Path
) -> None:
    class _OwnEngine(native_adapter.NativeAdapter):
        """Could hold state that a second process would not see."""

        default_signal_exit_fill = native_adapter.NativeAdapter.default_signal_exit_fill
        supports_slippage = True
        runs = 0

        def run(self, *args: Any, **kwargs: Any) -> Any:
            type(self).runs += 1
            return super().run(*args, **kwargs)

    report = _report(tmp_path, engine=_OwnEngine(), max_workers=2)

    assert not pools
    assert _OwnEngine.runs == 2 * len(report["folds"]) > 0


def test_logs_and_routing_of_a_worker_reach_the_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _Workers:
        def submit(self, key: str, run: Any) -> None:
            pass

        def withdraw(self, key: str) -> bool:
            return False

        def take(self, key: str) -> Any:
            if key == "1":
                return None
            return window_workers.MeasuredRun(
                outcome=pickle.dumps({"fold": int(key)}),
                routing={"job_spec": 0, "fallback_reasons": {"data_shape": 1}},
                logs=[("some.engine", logging.WARNING, "100% sized")],
            )

        def close(self) -> None:
            pass

    class _Run:
        def measure(self) -> dict[str, Any]:
            return {"fold": "measured here"}

    monkeypatch.setattr(window_workers, "open_workers", lambda count: _Workers())
    runs: Any = [_Run(), _Run(), _Run()]
    with job_trials.routing_ledger() as routing:
        stats = wf_module._measure_runs(runs, 3)

    assert stats == [{"fold": 0}, {"fold": "measured here"}, {"fold": 2}]
    assert routing.as_payload()["fallback_reasons"] == {"data_shape": 2}
    assert caplog.record_tuples.count(("some.engine", logging.WARNING, "100% sized")) == 2


@pytest.mark.parametrize("count", [0, -1, 65, 1.5, True, "2"])
def test_a_senseless_worker_count_is_refused(count: Any) -> None:
    with pytest.raises(ValueError, match="max_workers"):
        wf_module.run_walkforward(
            strategy="x", symbols=[SYMBOL], start="2024-01-01", end="2024-12-31", max_workers=count
        )


@pytest.mark.parametrize(
    ("flags", "count"),
    [([], 1), (["--max-workers", "3"], 3), (["--max-workers", "auto"], 7)],
)
def test_the_command_lines_use_processes_only_when_asked_to(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], count: int
) -> None:
    """Of the module itself and of ``runner.cli``."""
    counts: list[int] = []
    monkeypatch.setattr(window_workers, "room_for_runs", lambda: 7)
    for patched in (wf_module, runner_cli):
        monkeypatch.setattr(
            patched, "run_walkforward", lambda **kwargs: counts.append(kwargs["max_workers"]) or {}
        )
    window = ["--symbols", SYMBOL, "--start", "2024-01-01", "--end", "2024-12-31"]
    args = runner_cli.build_parser().parse_args(["walkforward", "-s", "x", *window, *flags])
    args.func(args)
    monkeypatch.setattr(sys, "argv", ["walkforward", "--strategy", "x", *window, *flags])
    wf_module.main()

    assert counts == [count, count]
