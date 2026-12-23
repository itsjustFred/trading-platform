"""Tests for ``scripts/dispatch_backtest_grid.py jobs``: job-spec sets on Actions (#651).

An optimization grid is a spec with a list of ``params``; the component runs of a
portfolio are several specs. The fake ``gh`` of the grid tests really runs every
dispatched spec, so a collected set can be compared file by file with
``runner.job.run_jobs``.
"""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest
import yaml

from runner import job as rjob
from runner.job import JobSpec, expand_job_set, expand_jobs, run_jobs
from scripts import dispatch_backtest_grid as dg
from scripts import dispatch_backtest_job as dj
from scripts.ci.sanitize_backtest_results import sanitize_tree
from shared import ohlcv_store
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame
from tests.test_dispatch_backtest_grid import FakeActions

_PARAMS = [{"fast_length": fast, "slow_length": 21, "tiny": 1e-05} for fast in (5, 9, 13)]


@pytest.fixture(scope="module")
def data_root(tmp_path_factory) -> Path:
    """Read-only for the tests; ``actions`` hands the fake runner this store."""
    root = tmp_path_factory.mktemp("job-set-data")
    frame = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=700))
    for symbol in ("AAA", "BBB"):
        ohlcv_store.write_frame(root, "testsrc", symbol, "1h", frame, asset_class="equities")
    return root


@pytest.fixture
def actions(tmp_path: Path, data_root: Path, monkeypatch) -> FakeActions:
    fake = FakeActions(data_root, tmp_path / "runs")
    monkeypatch.setattr(dj, "_gh", fake)
    monkeypatch.setattr(dj, "_sleep", lambda seconds: None)
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: 0)
    return fake


@pytest.fixture
def write_spec(tmp_path: Path, data_root: Path):
    def write(name: str = "opt", **changes) -> str:
        payload = {
            "version": 1,
            "strategy": "example_sma",
            "params": _PARAMS,
            "symbols": ["AAA"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-01-25"},
            "data": {
                "source": "testsrc",
                "manifest_sha": rjob.manifest_sha256(data_root, "testsrc"),
            },
            "fees": "zero",
            "risk_per_trade_pct": 0.01,
            **changes,
        }
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(payload), encoding="utf-8")
        return str(path)

    return write


def _args(out: Path, *specs: str, extra: tuple[str, ...] = ()) -> list[str]:
    return ["jobs", *(a for spec in specs for a in ("--spec", spec)), "--out", str(out), *extra]


def _summary(out: Path) -> dict:
    return json.loads((out / "summary.json").read_text(encoding="utf-8"))


def _job_files(out: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(out)): path.read_bytes()
        for path in out.glob("*/*")
        if path.is_file() and path.parent.name != dg.STATE_DIR
    }


# ─── Same results as a local run ─────────────────────────────────────────────


def test_job_set_equals_the_local_run_file_by_file(
    tmp_path, data_root, actions, write_spec
) -> None:
    specs = [
        write_spec("optimization", symbols=["AAA", "BBB"]),
        write_spec("component", params={"fast_length": 7}, initial_capital=50_000.0),
        write_spec("basket", params={}, symbols=["AAA", "BBB"], symbols_mode="together"),
        # The same job again: a set runs it once, locally and on Actions.
        write_spec("repeated", params=_PARAMS[0], symbols=["BBB"]),
    ]
    local = tmp_path / "local"
    results = run_jobs([rjob.load_spec(path) for path in specs], local, data_dir=data_root)
    assert len(results) == 8
    assert all(result.trade_count for result in results)
    # The rewrite the workflow applies to every public artifact; nothing else.
    sanitize_tree(local)

    out = tmp_path / "remote"
    assert dg.main(_args(out, *specs, extra=("--batch-size", "4"))) == 0
    assert len(actions.dispatched_cells) == 8
    assert _job_files(out) == _job_files(local)
    want, got = _summary(local), _summary(out)
    origins = got.pop("collected_from_actions")
    assert set(origins) == {entry["directory"] for entry in want["jobs"]}
    assert {origin["commit"] for origin in origins.values()} == {actions.head}
    assert want.pop("generated_at")
    assert got.pop("generated_at")
    assert got == want  # also the order of the jobs


# ─── Batches ─────────────────────────────────────────────────────────────────


def test_param_sets_share_runs_up_to_the_batch_size(tmp_path, actions, write_spec) -> None:
    spec = write_spec(params=[{"fast_length": n} for n in range(2, 7)])
    assert dg.main(_args(tmp_path / "out", spec, extra=("--batch-size", "2"))) == 0
    lengths = [[p["fast_length"] for p in spec.param_sets] for spec in actions.specs]
    assert lengths == [[2, 3], [4, 5], [6]]


@pytest.mark.parametrize("batch_size", [1, 3, 4, 7, 100])
def test_batches_cover_every_job_once_within_the_limit(write_spec, batch_size) -> None:
    breaker = {"loss_breaker": {"daily_loss_fraction": 0.05}}
    jobs = expand_job_set(
        rjob.load_spec(path)
        for path in (
            write_spec("a", symbols=["AAA", "BBB", "CCC"], timeframes=["1h", "4h"]),
            write_spec("b", symbols=["AAA", "BBB"], timeframes=["1h", "4h"],
                       symbols_mode="together", rules=breaker),
            write_spec("c", rules=breaker),
        )
    )  # fmt: skip
    batches = dg.plan_batches(jobs, batch_size)
    # A joined spec must also pass validation on the runner.
    sent = [JobSpec.model_validate(yaml.safe_load(dg._spec_text(b))) for b in batches]
    assert all(1 <= len(expand_jobs(spec)) <= batch_size for spec in sent)
    got = [dg._job_key(job) for spec in sent for job in expand_jobs(spec)]
    assert sorted(got) == sorted(dg._job_key(job) for job in jobs)


def test_dry_run_dispatches_and_writes_nothing(tmp_path, actions, write_spec, capsys) -> None:
    out = tmp_path / "out"
    assert dg.main(_args(out, write_spec(), extra=("--dry-run",))) == 0
    assert actions.specs == []
    assert not out.exists()
    printed = capsys.readouterr().out
    assert "3 jobs in 1 runs" in printed
    assert "3 param sets" in printed


# ─── Refused before anything is dispatched ───────────────────────────────────


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"engine": "mt5"}, "mt5"),
        ({"strategy": "no_such_strategy"}, "no_such_strategy"),
        # Reads VIX itself; the runner has only the bars of the spec.
        ({"strategy": "post_vix_dip_buy"}, "data_requirements"),
        ({"strategy": "post_vix_dip_buy", "symbols": ["AAA", "VIX"]}, "data_requirements"),
        ({"data": {"source": "testsrc", "manifest_sha": "a" * 64, "root": "/x"}}, "data.root"),
        ({"data": {"source": "a;b", "manifest_sha": "a" * 64}}, "source"),
        # YAML reads an unquoted date as a date object; the runner would get text.
        ({"params": {"since": date(2024, 1, 1)}}, "params"),
        ({"params": {"x": float("nan")}}, "params"),
        ({"unknown": 1}, "unknown"),
    ],
)
def test_a_spec_the_runner_cannot_repeat_is_refused(
    tmp_path, actions, write_spec, capsys, changes, message
) -> None:
    good, bad = write_spec("good"), write_spec("bad", **changes)
    assert dg.main(_args(tmp_path / "out", good, bad)) == 1
    assert actions.specs == []
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("extra", [(), ("--resume",)])
def test_a_directory_with_other_files_is_refused(tmp_path, actions, write_spec, extra) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "notes.txt").write_text("mine")
    assert dg.main(_args(out, write_spec(), extra=extra)) == 1
    assert actions.specs == []
    assert [path.name for path in out.iterdir()] == ["notes.txt"]


def test_other_code_on_the_ref_stops_the_dispatch(
    tmp_path, actions, write_spec, monkeypatch
) -> None:
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: 1)
    assert dg.main(_args(tmp_path / "out", write_spec())) == 1
    assert actions.specs == []


# ─── Failures and resume ─────────────────────────────────────────────────────


def test_other_data_on_the_runner_yields_no_result(
    tmp_path, data_root, actions, write_spec
) -> None:
    other = tmp_path / "other-data"
    shutil.copytree(data_root, other)
    frame = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=701))
    ohlcv_store.write_frame(other, "testsrc", "AAA", "1h", frame, asset_class="equities")
    actions.data_root = other
    out = tmp_path / "out"
    assert dg.main(_args(out, write_spec())) == 1
    summary = _summary(out)
    assert summary["run_status"] == "failed"
    assert summary["jobs"] == []
    assert "ManifestMismatchError" in summary["failed_jobs"][0]["error"]
    assert _job_files(out) == {}


def test_failed_job_is_named_by_its_params_and_resume_runs_only_the_rest(
    tmp_path, actions, write_spec, monkeypatch, capsys
) -> None:
    # Same strategy, symbol and timeframe: only the params tell the jobs apart.
    real_run_job = rjob.run_job

    def run_job(job, *args, **kwargs):
        if job.params["fast_length"] == 9:
            raise RuntimeError("boom")
        return real_run_job(job, *args, **kwargs)

    out, spec = tmp_path / "out", write_spec()
    with monkeypatch.context() as patch:
        patch.setattr(rjob, "run_job", run_job)
        assert dg.main(_args(out, spec)) == 1
    summary = _summary(out)
    assert summary["run_status"] == "failed"
    assert len(summary["jobs"]) == len({Path(name).parts[0] for name in _job_files(out)}) == 1
    failed = {e["params"]["fast_length"]: e["error"] for e in summary["failed_jobs"]}
    assert set(failed) == {9, 13}
    assert "RuntimeError: boom" in failed[9]
    assert "did not finish" in failed[13]
    line = next(ln for ln in capsys.readouterr().err.splitlines() if "boom" in ln)
    assert '"fast_length": 9' in line

    # Without --resume an unfinished dispatch is not touched.
    assert dg.main(_args(out, spec)) == 1
    assert len(actions.specs) == 1

    assert dg.main(_args(out, spec, extra=("--resume",))) == 0
    assert [p["fast_length"] for p in actions.specs[1].param_sets] == [9, 13]
    summary = _summary(out)
    assert summary["run_status"] == "completed"
    assert "failed_jobs" not in summary
    assert len(summary["jobs"]) == 3
    assert {o["run_id"] for o in summary["collected_from_actions"].values()} == {101, 102}


def test_resume_drops_results_that_no_longer_count(
    tmp_path, actions, write_spec, monkeypatch
) -> None:
    out, spec = tmp_path / "out", write_spec(params={})
    assert dg.main(_args(out, spec)) == 0
    assert _job_files(out)
    # The commit cannot be checked any more, so its job may not be shown as a result.
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: 128)
    assert dg.main(_args(out, spec, extra=("--resume",))) == 1
    assert _job_files(out) == {}
    assert _summary(out)["run_status"] == "failed"
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: 0)
    assert dg.main(_args(out, spec, extra=("--resume",))) == 0
    assert _job_files(out)
    assert len(actions.specs) == 1


def test_interrupted_collection_never_looks_complete(
    tmp_path, actions, write_spec, monkeypatch
) -> None:
    out, spec = tmp_path / "out", write_spec()
    assert dg.main(_args(out, spec)) == 0
    want = _job_files(out)

    real_copytree, copied = shutil.copytree, []

    def killed(source, target, **kwargs):
        if copied:
            raise KeyboardInterrupt
        copied.append(target)
        return real_copytree(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(dg.shutil, "copytree", killed)
        with pytest.raises(KeyboardInterrupt):
            dg.main(_args(out, spec, extra=("--resume",)))
    assert len({Path(name).parts[0] for name in _job_files(out)}) == 1
    assert not (out / "summary.json").exists()

    # The set shrank since then: the copied directory is in no summary, but goes.
    smaller = write_spec("smaller", params=_PARAMS[1:])
    mine = out / "my_notes"
    mine.mkdir()
    assert Path(copied[0]).is_dir()
    assert dg.main(_args(out, smaller, extra=("--resume",))) == 0
    left = {Path(name).parts[0] for name in _job_files(out)}
    assert left == {entry["directory"] for entry in _summary(out)["jobs"]}
    assert len(left) == 2
    assert mine.is_dir()
    assert dg.main(_args(out, spec, extra=("--resume",))) == 0
    assert _job_files(out) == want
    assert len(actions.specs) == 1


def test_tampered_artifact_yields_no_result(tmp_path, actions, write_spec) -> None:
    def tamper(root: Path) -> None:
        stats = next(root.glob("*/stats.json"))
        stats.write_text(json.dumps({**json.loads(stats.read_text()), "total_pnl": 1e9}))

    actions.tamper = tamper
    out = tmp_path / "out"
    assert dg.main(_args(out, write_spec())) == 1
    assert _summary(out)["jobs"] == []
    assert _job_files(out) == {}
