"""Tests for ``scripts/dispatch_backtest_grid.py``: grids and matrices on Actions (#651).

``FakeActions`` replaces ``gh``. It does what ``backtest-job.yml`` does with a
dispatched spec: a real ``run_jobs`` over its own copy of a synthetic store,
then ``sanitize_tree``. So the collected outputs can be compared with the ones
a local run writes, and no test starts a real workflow run.
"""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

import runner.backtest_grid as backtest_grid
import runner.backtest_matrix as backtest_matrix
import runner.job as rjob
from runner.job import JobSpec, expand_jobs, resolve_strategy_path, run_jobs
from scripts import dispatch_backtest_grid as dg
from scripts import dispatch_backtest_job as dj
from scripts import recalculate_backtest_stats as recalc
from scripts.ci.sanitize_backtest_results import sanitize_tree
from shared import loaded_code, ohlcv_store
from shared.models import BacktestResult, IndicatorSeries
from tests.conftest import sandboxed_env
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame

_STRATEGY = str(resolve_strategy_path("example_sma"))


class FakeActions:
    """Answers the ``gh`` calls of a dispatch by really running the spec."""

    def __init__(self, data_root: Path, base: Path) -> None:
        self.data_root = data_root
        self.base = base
        self.specs: list[JobSpec] = []
        self.runner_inputs: list[str | None] = []
        self.titles: dict[int, str] = {}
        self.conclusions: dict[int, str] = {}
        self.fail_symbols: set[str] = set()
        self.tamper = None
        self.download_errors = 0
        self.no_artifact = False
        self.expired: set[int] = set()
        self.lose_run_list = False
        self.running: set[int] = set()
        self.head = "c" * 40
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))
        head = args[:2]
        if head == ["workflow", "run"]:
            inputs = dict(
                args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-f"
            )
            self._run(inputs)
            return ""
        if head == ["run", "list"]:
            if self.lose_run_list:
                raise KeyboardInterrupt
            return json.dumps(
                [{"databaseId": i, "displayTitle": t} for i, t in self.titles.items()]
            )
        if head == ["run", "watch"]:
            if self.conclusions[int(args[2])] != "success":
                raise subprocess.CalledProcessError(1, ["gh", *args])
            return ""
        if head == ["run", "view"]:
            return json.dumps(
                {
                    "status": "in_progress" if int(args[2]) in self.running else "completed",
                    "conclusion": self.conclusions[int(args[2])],
                    "headSha": self.head,
                }
            )
        if head == ["run", "download"]:
            if self.download_errors or self.no_artifact or int(args[2]) in self.expired:
                self.download_errors = max(0, self.download_errors - 1)
                raise subprocess.CalledProcessError(1, ["gh", *args])
            source = self.base / args[2]
            shutil.copytree(source, args[args.index("--dir") + 1], dirs_exist_ok=True)
            return ""
        if args[0] == "api" and args[1].endswith("/artifacts"):
            run_id = int(args[1].split("/")[-2])
            return json.dumps(
                {"artifacts": [{"name": dj.ARTIFACT_NAME, "expired": run_id in self.expired}]}
            )
        if args[0] == "api":
            return self.head + "\n"
        raise AssertionError(f"unexpected gh call: {args}")

    def _run(self, inputs: dict[str, str]) -> None:
        spec = JobSpec.model_validate(yaml.safe_load(inputs["spec"]))
        self.specs.append(spec)
        self.runner_inputs.append(inputs.get("runner"))
        run_id = 100 + len(self.specs)
        out = self.base / str(run_id)
        self.titles[run_id] = f"backtest-job [{inputs['correlation_id']}] on x"
        self.conclusions[run_id] = "success"
        real_run_job = rjob.run_job

        def run_job(job, *args, **kwargs):
            if job.symbols[0] in self.fail_symbols:
                raise RuntimeError("boom")
            return real_run_job(job, *args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(rjob, "run_job", run_job)
            try:
                run_jobs(spec, out, data_dir=self.data_root)
            except (RuntimeError, ValueError):  # fail-fast: the jobs after it never ran
                self.conclusions[run_id] = "failure"
        sanitize_tree(out)
        if self.tamper is not None:
            self.tamper(out)

    @property
    def dispatched_cells(self) -> list[tuple[str, str]]:
        return [
            (job.symbols[0], job.timeframes[0])
            for spec in self.specs
            for job in expand_jobs(spec)
        ]


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    frame = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500))
    daily = frame.head(300).assign(
        timestamp=pd.date_range("2023-06-01", periods=300, freq="1D", tz="UTC")
    )
    for symbol in ("AAA", "BBB", "CCC"):
        ohlcv_store.write_frame(root, "testsrc", symbol, "1h", frame, asset_class="equities")
        ohlcv_store.write_frame(root, "testsrc", symbol, "1d", daily, asset_class="equities")
    return root


@pytest.fixture
def actions(tmp_path: Path, data_root: Path, monkeypatch) -> FakeActions:
    remote_root = tmp_path / "runner-data"
    shutil.copytree(data_root, remote_root)
    fake = FakeActions(remote_root, tmp_path / "runs")
    monkeypatch.setattr(dj, "_gh", fake)
    monkeypatch.setattr(dj, "_sleep", lambda seconds: None)
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: 0)
    return fake


def _flags(
    data_root: Path, out: Path, *extra: str, symbols="AAA,BBB,CCC", strategy=_STRATEGY
) -> list[str]:
    return [
        "--strategy", strategy,
        "--symbols", symbols,
        "--timeframes", "1h",
        "--start", "2024-01-01",
        "--end", "2024-01-10",
        "--params", '{"fees": "zero", "tiny": 1e-05}',
        "--data-dir", str(data_root),
        "--output-dir", str(out),
        "--skip-sqlite",
        *extra,
    ]  # fmt: skip


#: Long enough for the strategy to trade; the other tests only need a cell.
_LONG = ("--end", "2024-02-15")


def _local(module, flags: list[str]) -> dict:
    run = {backtest_grid: "run_backtest_grid", backtest_matrix: "run_backtest_matrix"}
    options = module.run_options(module.build_parser().parse_args(flags))
    return getattr(module, run[module])(**options)


def _csv_rows(path: Path) -> list[dict]:
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        row.pop("output", None)
    return rows


def _assert_same_csv(remote: Path, local: Path) -> None:
    """Equal but for the column that marks collected cells, which only they have."""
    rows = _csv_rows(remote)
    assert {row.pop("collected_from_actions") for row in rows} == {"True"}
    assert rows == _csv_rows(local)


_VOLATILE = {"output", "started_at", "finished_at", "collected_from_actions"}


def _comparable(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in row.items() if k not in _VOLATILE} for row in rows]


# ─── Same results as a local run ─────────────────────────────────────────────


def test_grid_matches_the_local_run(tmp_path, data_root, actions) -> None:
    local = _local(backtest_grid, _flags(data_root, tmp_path / "local", *_LONG))
    out = tmp_path / "remote"
    assert dg.main(["grid", *_flags(data_root, out, *_LONG), "--batch-size", "2"]) == 0

    remote = json.loads((out / "grid_summary.json").read_text())
    assert local["ok"] == remote["ok"] == 3
    # The rows say where their numbers come from; the rest is identical.
    assert all(row["collected_from_actions"] for row in remote["runs"])
    assert any(row["total_trades"] for row in local["runs"])
    assert _comparable(remote["runs"]) == _comparable(local["runs"])
    _assert_same_csv(out / "grid_matrix.csv", tmp_path / "local/grid_matrix.csv")
    for row in local["runs"]:
        name = Path(row["output"]).name
        want = BacktestResult.load(tmp_path / "local" / name)
        got = BacktestResult.load(out / name)
        assert [t.to_dict() for t in got.trades] == [t.to_dict() for t in want.trades]
        # The public allow-list drops this nested block; nothing else may differ.
        dropped = {"pending_entry_orders"}
        assert got.stats == {k: v for k, v in want.stats.items() if k not in dropped}
        assert got.meta.data["daily_equity_curve"] == want.meta.data["daily_equity_curve"]
        # Its curve is daily, its stats are not from it: nothing may recompute them.
        assert got.meta.data["equity_storage"] == {"resolution": "daily"}
        for field in ("id", "engine", "strategies", "backtest_start", "backtest_end",
                      "initial_capital", "parameters", "signal_exit_fill"):
            assert getattr(got.meta, field) == getattr(want.meta, field), field


def test_intrabar_resolution_reaches_the_dispatched_job(tmp_path, data_root, actions) -> None:
    extra = ("--timeframes", "1d", "--intrabar-resolution", "1h", *_LONG)
    local = _local(
        backtest_grid, _flags(data_root, tmp_path / "local", *extra, symbols="AAA")
    )
    out = tmp_path / "out"
    assert dg.main(["grid", *_flags(data_root, out, *extra, symbols="AAA")]) == 0
    assert [spec.modeling_resolution for spec in actions.specs] == ["1h"]
    name = Path(local["runs"][0]["output"]).name
    want = BacktestResult.load(tmp_path / "local" / name)
    got = BacktestResult.load(out / name)
    assert got.meta.modeling_resolution == want.meta.modeling_resolution == "1h"
    assert [t.to_dict() for t in got.trades] == [t.to_dict() for t in want.trades]


def test_matrix_matches_the_local_run(tmp_path, data_root, actions) -> None:
    local = _local(
        backtest_matrix,
        _flags(data_root, tmp_path / "local", *_LONG, strategy="example_sma"),
    )
    out = tmp_path / "remote"
    flags = _flags(data_root, out, *_LONG, strategy="example_sma")
    assert dg.main(["matrix", *flags]) == 0

    remote = json.loads((out / "matrix_summary.json").read_text())
    assert local["ok_cells"] == remote["ok_cells"] == 3
    assert _comparable(remote["runs"]) == _comparable(local["runs"])
    _assert_same_csv(out / "matrix_matrix.csv", tmp_path / "local/matrix_matrix.csv")
    daily = (out / "matrix_daily_equity.csv").read_text()
    assert daily == (tmp_path / "local/matrix_daily_equity.csv").read_text()
    assert len(daily.splitlines()) > 100
    assert any(row["total_trades"] for row in local["runs"])
    assert (out / "example_sma" / "grid_summary.json").is_file()


def test_daily_bar_cells_say_that_their_daily_series_is_withheld(
    tmp_path, data_root, actions, capsys
) -> None:
    # The public artifact drops daily series of 1d/1w cells, so the matrix
    # daily CSV cannot carry them; that must not go unnoticed.
    out = tmp_path / "remote"
    flags = _flags(data_root, out, "--timeframes", "1h,1d", symbols="AAA", strategy="example_sma")
    assert dg.main(["matrix", *flags]) == 0
    rows = json.loads((out / "matrix_summary.json").read_text())["runs"]
    assert {r["timeframe"]: r.get("daily_returns_withheld") for r in rows} == {
        "1h": None,
        "1d": True,
    }
    assert "daily series" in capsys.readouterr().err


# ─── Batching and dispatch inputs ────────────────────────────────────────────


def test_batches_cover_every_cell_once_within_the_limit(tmp_path, data_root, actions) -> None:
    flags = _flags(data_root, tmp_path / "out", "--timeframes", "1h,1d")
    assert dg.main(["grid", *flags, "--batch-size", "4", "--runner", "my-box"]) == 0
    assert [len(expand_jobs(spec)) for spec in actions.specs] == [4, 2]
    assert sorted(actions.dispatched_cells) == sorted(
        (s, t) for s in ("AAA", "BBB", "CCC") for t in ("1h", "1d")
    )
    assert actions.runner_inputs == ["my-box", "my-box"]
    # The pin root is this machine's path; the runner has another one.
    assert {spec.data.root for spec in actions.specs} == {""}


def test_more_timeframes_than_the_batch_size_are_split(tmp_path, data_root, actions) -> None:
    flags = _flags(data_root, tmp_path / "out", "--timeframes", "1h,1d", symbols="AAA")
    assert dg.main(["grid", *flags, "--batch-size", "1"]) == 0
    assert [len(expand_jobs(spec)) for spec in actions.specs] == [1, 1]


def test_loss_breaker_cells_are_not_joined_across_symbols(tmp_path, data_root, actions) -> None:
    # A spec refuses loss_breaker over several expanded symbols.
    rules = '{"loss_breaker": {"daily_loss_fraction": 0.05}}'
    flags = _flags(data_root, tmp_path / "out", "--rules", rules)
    assert dg.main(["grid", *flags]) == 0
    assert [spec.symbols for spec in actions.specs] == [["AAA"], ["BBB"], ["CCC"]]


def test_dry_run_dispatches_and_writes_nothing(tmp_path, data_root, actions, capsys) -> None:
    out = tmp_path / "out"
    assert dg.main(["grid", *_flags(data_root, out), "--dry-run"]) == 0
    assert actions.specs == []
    assert not out.exists()
    assert "3 cells" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [["--subprocess"], ["--batch-size", "0"], ["--runner", "a b"]])
def test_bad_options_never_dispatch(tmp_path, data_root, actions, extra) -> None:
    assert dg.main(["grid", *_flags(data_root, tmp_path / "out", *extra)]) == 1
    assert actions.specs == []


def test_a_cell_no_spec_can_express_stops_the_whole_dispatch(
    tmp_path, data_root, actions, capsys
) -> None:
    flags = _flags(data_root, tmp_path / "out", symbols="AAA,MISSING")
    assert dg.main(["grid", *flags]) == 1
    assert actions.specs == []
    assert "MISSING" in capsys.readouterr().err


@pytest.mark.parametrize("status", [1, 128])
def test_other_code_on_the_ref_stops_the_dispatch(
    tmp_path, data_root, actions, monkeypatch, status, capsys
) -> None:
    # Results of other strategy or engine code are not this checkout's results.
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: status)
    assert dg.main(["grid", *_flags(data_root, tmp_path / "out")]) == 1
    assert actions.specs == []
    assert "git" in capsys.readouterr().err


# ─── Failures and resume ─────────────────────────────────────────────────────


def _statuses(out: Path) -> dict[str, str]:
    rows = json.loads((out / "grid_summary.json").read_text())["runs"]
    return {row["symbol"]: row["status"] for row in rows}


def test_failed_job_is_a_failed_row_and_resume_runs_only_it(
    tmp_path, data_root, actions, capsys
) -> None:
    actions.fail_symbols = {"BBB"}
    out = tmp_path / "out"
    flags = _flags(data_root, out)
    assert dg.main(["grid", *flags]) == 1
    assert _statuses(out) == {"AAA": "ok", "BBB": "failed", "CCC": "failed"}
    assert not (out / "grid_example_sma_bbb_1h.trades.json").exists()
    err = capsys.readouterr().err
    assert "BBB/1h: no verified Actions job for this cell: RuntimeError: boom" in err
    assert "CCC/1h: no verified Actions job for this cell: its run did not finish it" in err

    # Without --resume an unfinished dispatch is not touched.
    actions.fail_symbols = set()
    dispatched = len(actions.specs)
    assert dg.main(["grid", *flags]) == 1
    assert len(actions.specs) == dispatched

    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert _statuses(out) == {"AAA": "ok", "BBB": "ok", "CCC": "ok"}
    assert [spec.symbols for spec in actions.specs[dispatched:]] == [["BBB", "CCC"]]


def _drop_job(out: Path) -> None:
    shutil.rmtree(next(p for p in sorted(out.iterdir()) if p.is_dir()))


def _change_job(out: Path) -> None:
    path = next(out.glob("*/job.json"))
    payload = json.loads(path.read_text())
    payload["initial_capital"] = 1.0
    path.write_text(json.dumps(payload))


@pytest.mark.parametrize("tamper", [_drop_job, _change_job])
def test_an_artifact_that_fails_verification_yields_no_result(
    tmp_path, data_root, actions, tamper
) -> None:
    actions.tamper = tamper
    out = tmp_path / "out"
    flags = _flags(data_root, out)
    assert dg.main(["grid", *flags]) == 1
    assert set(_statuses(out).values()) == {"failed"}
    assert not list(out.glob("*.trades.json"))
    # The same run would fail again, so --resume dispatches these cells anew.
    actions.tamper = None
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 2


def test_download_error_is_retried_without_a_new_run(tmp_path, data_root, actions) -> None:
    actions.download_errors = 1
    out = tmp_path / "out"
    flags = _flags(data_root, out)
    assert dg.main(["grid", *flags]) == 1
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 1


def test_expired_artifact_is_dispatched_again(tmp_path, data_root, actions, capsys) -> None:
    actions.expired = {101}
    out = tmp_path / "out"
    flags = _flags(data_root, out, symbols="AAA")
    assert dg.main(["grid", *flags]) == 1
    assert "the artifact has expired" in capsys.readouterr().err
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 2
    assert _collected(out)["run_id"] == 102


def test_resume_waits_for_a_running_run_instead_of_repeating_it(
    tmp_path, data_root, actions
) -> None:
    actions.running = {101}
    out = tmp_path / "out"
    flags = _flags(data_root, out, "--batch-size", "1", symbols="AAA,BBB")
    for extra in ([], ["--resume"]):
        assert dg.main(["grid", *flags, *extra]) == 1
        # The run that is still going neither stops the other one nor is lost.
        assert _statuses(out) == {"AAA": "failed", "BBB": "ok"}
        state = json.loads(next(out.rglob("state.json")).read_text())
        assert [run["run_id"] for run in state["runs"]] == [101, 102]
        assert len(actions.specs) == 2
    actions.running = set()
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert _statuses(out) == {"AAA": "ok", "BBB": "ok"}
    assert len(actions.specs) == 2


def test_run_on_a_commit_not_fetched_yet_is_kept(tmp_path, data_root, actions, monkeypatch) -> None:
    # The ref moved after the check before the dispatch.
    answers = iter([0, 128, 0, 0])
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: next(answers))
    flags = _flags(data_root, tmp_path / "out", symbols="AAA")
    assert dg.main(["grid", *flags]) == 1
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 1


def test_failed_run_without_artifact_is_dispatched_again(tmp_path, data_root, actions) -> None:
    actions.no_artifact = True
    actions.fail_symbols = {"AAA"}
    out = tmp_path / "out"
    flags = _flags(data_root, out)
    assert dg.main(["grid", *flags]) == 1
    actions.no_artifact = False
    actions.fail_symbols = set()
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 2


def test_dispatch_killed_before_the_run_was_found_is_picked_up(
    tmp_path, data_root, actions
) -> None:
    actions.lose_run_list = True
    flags = _flags(data_root, tmp_path / "out")
    with pytest.raises(KeyboardInterrupt):
        dg.main(["grid", *flags])
    actions.lose_run_list = False
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 1


def _answer_code_check(monkeypatch, answers: dict[str, int]) -> None:
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: answers[sha])


def test_resume_never_reuses_jobs_of_other_code(
    tmp_path, data_root, actions, monkeypatch
) -> None:
    # Same spec, but the checkout (or --ref) changed since those jobs ran.
    out = tmp_path / "out"
    flags = _flags(data_root, out, symbols="AAA")
    assert dg.main(["grid", *flags]) == 0
    old, new = actions.head, "d" * 40

    # The ref still has the old code: nothing is reused and nothing dispatched.
    _answer_code_check(monkeypatch, {old: 1})
    (out / "grid_summary.json").unlink()
    assert dg.main(["grid", *flags, "--resume"]) == 1
    assert len(actions.specs) == 1
    assert not (out / "grid_summary.json").exists()

    # The ref has the new code: the cell runs again and names the new commit.
    actions.head = new
    _answer_code_check(monkeypatch, {old: 1, new: 0})
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 2
    assert _collected(out)["commit"] == new

    # Back on the old code its own jobs are found again, without a new run.
    _answer_code_check(monkeypatch, {old: 0, new: 1})
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 2
    assert _collected(out)["commit"] == old


def test_resume_keeps_jobs_whose_commit_cannot_be_checked(
    tmp_path, data_root, actions, monkeypatch
) -> None:
    out = tmp_path / "out"
    flags = _flags(data_root, out, symbols="AAA")
    assert dg.main(["grid", *flags]) == 0
    _answer_code_check(monkeypatch, {actions.head: 128})
    assert dg.main(["grid", *flags, "--resume"]) == 1
    assert _statuses(out) == {"AAA": "failed"}
    assert len(actions.specs) == 1


def test_code_edited_while_the_runs_were_going_is_noticed(
    tmp_path, data_root, actions, monkeypatch
) -> None:
    # Checked before dispatch, after the run, and again when the cell is stored.
    answers = iter([0, 0, 1])
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: next(answers))
    out = tmp_path / "out"
    assert dg.main(["grid", *_flags(data_root, out, symbols="AAA")]) == 1
    assert _statuses(out) == {"AAA": "failed"}


def test_a_run_is_looked_up_in_the_repository_it_was_dispatched_to(
    tmp_path, data_root, actions
) -> None:
    actions.download_errors = 1
    flags = _flags(data_root, tmp_path / "out", symbols="AAA")
    assert dg.main(["grid", *flags, "--repo", "o/first"]) == 1
    actions.calls.clear()
    assert dg.main(["grid", *flags, "--repo", "o/second", "--resume"]) == 0
    assert actions.calls
    assert all("o/first" in call for call in actions.calls)


def test_code_check_covers_everything_that_decides_a_result(
    tmp_path, data_root, actions, monkeypatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: seen.extend(paths) or 0)
    assert dg.main(["grid", *_flags(data_root, tmp_path / "out", symbols="AAA")]) == 0
    assert {
        "runner", "shared", "risk", "data_tools", "uv.lock", "strategies/example_sma",
        ".github/workflows/backtest-job.yml", ".github/actions/fetch-ohlcv",
        "scripts/ci/backtest_job_inputs.py", "scripts/ci/fetch_ohlcv.py",
        "scripts/ci/sanitize_backtest_results.py",
    } <= set(seen)  # fmt: skip
    assert all((dg._REPO_ROOT / path).exists() for path in seen)


def test_code_check_covers_modules_imported_from_another_strategy(monkeypatch, tmp_path) -> None:
    """#848: the collected cell is stamped with this checkout's hashes of them."""
    strategy = tmp_path / "strategies" / "demo" / "demo.py"
    other = tmp_path / "strategies" / "other" / "rules.py"
    for path, source in ((strategy, "from strategies.other import rules\n"), (other, "")):
        path.parent.mkdir(parents=True)
        path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(loaded_code, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(dg, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(dg, "resolve_strategy_path", lambda name: strategy)
    seen: list[str] = []
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: seen.extend(paths) or 0)

    dg._require_same_code("a" * 40, [SimpleNamespace(strategy="demo")])

    assert "strategies/other/rules.py" in seen


def test_code_check_refuses_a_strategy_whose_imports_are_unknown(monkeypatch, tmp_path) -> None:
    strategy = tmp_path / "strategies" / "demo" / "demo.py"
    strategy.parent.mkdir(parents=True)
    strategy.write_text("import helper\n", encoding="utf-8")
    (tmp_path / "helper.py").write_text("def broken(:\n", encoding="utf-8")
    monkeypatch.setattr(loaded_code, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(dg, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(dg, "resolve_strategy_path", lambda name: strategy)
    monkeypatch.setattr(dg, "_code_diff_status", lambda sha, paths: 0)

    with pytest.raises(dg.OtherCode, match=r"imports of demo\.py are unknown"):
        dg._require_same_code("a" * 40, [SimpleNamespace(strategy="demo")])


# ─── What a collected cell says about itself ─────────────────────────────────


def _collected(out: Path, name: str = "grid_example_sma_aaa_1h") -> dict:
    result = BacktestResult.load(out / f"{name}.trades.json")
    return result.meta.data["collected_from_actions"]


def test_collected_cell_names_its_run_and_what_it_lacks(tmp_path, data_root, actions) -> None:
    out = tmp_path / "out"
    flags = _flags(data_root, out, "--timeframes", "1h,1d", symbols="AAA")
    assert dg.main(["grid", *flags]) == 0
    hourly = _collected(out)
    assert hourly["run_id"] == 101
    assert hourly["commit"] == actions.head
    name = "grid_example_sma_aaa_1h.trades.json"
    assert BacktestResult.load(out / name).meta.data["source"] == "testsrc"
    assert {"bar_level_equity_curve", "stats.pending_entry_orders", "slippage"} <= set(
        hourly["missing"]
    )
    assert "stats.daily_returns" not in hourly["missing"]
    assert "stats.daily_returns" in _collected(out, "grid_example_sma_aaa_1d")["missing"]


@pytest.mark.parametrize("timeframe", ["1h", "1d"])
def test_every_gap_to_a_local_result_is_declared(
    tmp_path, data_root, actions, timeframe
) -> None:
    extra = ("--timeframes", timeframe, *_LONG)
    local = _local(
        backtest_grid, _flags(data_root, tmp_path / "local", *extra, symbols="AAA")
    )
    out = tmp_path / "out"
    assert dg.main(["grid", *_flags(data_root, out, *extra, symbols="AAA")]) == 0
    name = Path(local["runs"][0]["output"]).name
    want = BacktestResult.load(tmp_path / "local" / name)
    got = BacktestResult.load(out / name)
    gaps = {key for key in want.meta.data if key not in got.meta.data}
    gaps |= {f"stats.{key}" for key in want.stats if key not in got.stats}
    assert gaps
    assert gaps - set(got.meta.data["collected_from_actions"]["missing"]) == set()


def test_collected_cell_keeps_the_configured_rules(tmp_path, data_root, actions) -> None:
    # The optimizer and the viewer's re-run read a base run's rules from here.
    rules = ("--rules", '{"broker_volume": {"min_volume": 1, "volume_step": 1}}')
    local = _local(
        backtest_grid, _flags(data_root, tmp_path / "local", *rules, symbols="AAA")
    )
    out = tmp_path / "out"
    assert dg.main(["grid", *_flags(data_root, out, *rules, symbols="AAA")]) == 0
    name = Path(local["runs"][0]["output"]).name
    want = BacktestResult.load(tmp_path / "local" / name).meta.data["rules_config"]
    got = BacktestResult.load(out / name).meta.data
    assert got["rules_config"] == want
    assert "rules" in got["collected_from_actions"]["missing"]


def test_stats_recalculation_leaves_a_collected_cell_alone(
    tmp_path, data_root, actions, monkeypatch, capsys
) -> None:
    out = tmp_path / "out"
    assert dg.main(["grid", *_flags(data_root, out, *_LONG, symbols="AAA")]) == 0
    path = next(out.glob("*.trades.json"))
    before = path.read_bytes()
    monkeypatch.setattr(recalc, "compute_stats_for_result", lambda result: {"cagr": 1.0})
    assert recalc._recalculate_json_backtests(out, dry_run=False) == (1, 0, 0)
    assert path.read_bytes() == before
    message = "collected from GitHub Actions without its bar-level equity curve"
    assert f"skipped {path}: {message}" in capsys.readouterr().out

    saved: list = []
    monkeypatch.setattr(recalc, "list_backtest_ids", lambda: ["x"])
    monkeypatch.setattr(recalc, "load_backtest_result", lambda _id: BacktestResult.load(path))
    monkeypatch.setattr(recalc, "save_result_to_sqlite", saved.append)
    assert recalc._recalculate_sqlite_backtests(dry_run=False) == (1, 0, 0)
    assert saved == []
    assert f"skipped x: {message}" in capsys.readouterr().out


@pytest.mark.parametrize("keep", [False, True])
def test_loaded_cell_honours_keep_indicators(tmp_path, data_root, keep) -> None:
    local = _local(backtest_grid, _flags(data_root, tmp_path / "local", symbols="AAA"))

    def load(spec):
        result = BacktestResult.load(local["runs"][0]["output"])
        result.indicators = [IndicatorSeries(name="sma", type="overlay", data=[])]
        return result

    options = backtest_grid.run_options(
        backtest_grid.build_parser().parse_args(
            _flags(data_root, tmp_path / "out", symbols="AAA")
        )
    )
    summary = backtest_grid.run_backtest_grid(
        **options, keep_indicators=keep, load_result=load
    )
    stored = BacktestResult.load(summary["runs"][0]["output"])
    assert len(stored.indicators) == int(keep)


@pytest.mark.parametrize(
    ("run", "strategy"),
    [
        (backtest_grid.run_backtest_grid, {"strategy": _STRATEGY}),
        (backtest_matrix.run_backtest_matrix, {"strategy_identifiers": ["example_sma"]}),
    ],
)
def test_load_result_refuses_subprocess_mode_up_front(tmp_path, run, strategy) -> None:
    with pytest.raises(ValueError, match="use_subprocess"):
        run(
            **strategy,
            output_dir=tmp_path / "out",
            use_subprocess=True,
            load_result=lambda spec: pytest.fail("no cell may start"),
        )
    assert not (tmp_path / "out").exists()


def test_damaged_local_copy_is_downloaded_again(tmp_path, data_root, actions) -> None:
    out = tmp_path / "out"
    flags = _flags(data_root, out)
    assert dg.main(["grid", *flags]) == 0
    next((out / dg.STATE_DIR).rglob("trades.parquet")).unlink()
    assert dg.main(["grid", *flags, "--resume"]) == 0
    assert len(actions.specs) == 1


def test_changed_local_data_is_not_answered_by_old_jobs(tmp_path, data_root, actions) -> None:
    out = tmp_path / "out"
    flags = _flags(data_root, out)
    assert dg.main(["grid", *flags]) == 0
    frame = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1600))
    ohlcv_store.write_frame(data_root, "testsrc", "AAA", "1h", frame, asset_class="equities")
    shutil.rmtree(actions.data_root)
    shutil.copytree(data_root, actions.data_root)
    assert dg.main(["grid", *flags, "--resume"]) == 0
    # The manifest pin covers the whole source, so every cell is asked again.
    assert sorted(actions.dispatched_cells[3:]) == [(s, "1h") for s in ("AAA", "BBB", "CCC")]


def test_local_resume_recomputes_a_collected_cell(tmp_path, data_root, actions) -> None:
    # Its stats cannot be recomputed from the daily curve the artifact keeps.
    out = tmp_path / "out"
    flags = _flags(data_root, out)
    assert dg.main(["grid", *flags]) == 0
    summary = _local(backtest_grid, [*flags, "--resume"])
    assert summary["ok"] == 3
    assert summary["skipped_existing"] == 0


def test_code_diff_status_sees_a_changed_tracked_file(tmp_path, monkeypatch) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path, check=True, capture_output=True, text=True, env=sandboxed_env(),
        ).stdout.strip()

    (tmp_path / "runner").mkdir()
    (tmp_path / "runner" / "a.py").write_text("1\n")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "x")
    sha = git("rev-parse", "HEAD")
    monkeypatch.setattr(dg, "_REPO_ROOT", tmp_path)
    assert dg._code_diff_status(sha, ["runner"]) == 0
    (tmp_path / "runner" / "a.py").write_text("2\n")
    assert dg._code_diff_status(sha, ["runner"]) == 1
    assert dg._code_diff_status("d" * 40, ["runner"]) > 1
    # An untracked file is code the commit does not have.
    git("checkout", "-q", "--", ".")
    assert dg._code_diff_status(sha, ["runner"]) == 0
    (tmp_path / "runner" / "new.py").write_text("3\n")
    assert dg._code_diff_status(sha, ["runner"]) == 1


@pytest.mark.parametrize("kind", ["grid", "matrix"])
def test_a_strategy_with_its_own_data_is_never_dispatched(
    tmp_path, data_root, actions, capsys, kind
) -> None:
    # It reads VIX itself. The runner has only the bars of the spec, so the job
    # would report success without a single trade.
    name = "post_vix_dip_buy"
    strategy = str(resolve_strategy_path(name)) if kind == "grid" else name
    out = tmp_path / "out"
    assert dg.main([kind, *_flags(data_root, out, symbols="AAA", strategy=strategy)]) == 1
    assert actions.specs == []
    assert "data_requirements" in capsys.readouterr().err
