"""Tests for ``scripts/dispatch_backtest_job.py`` — the Actions dispatch helper (#556).

``gh`` is fully mocked: no test dispatches a real workflow run. The fake
records argv and answers ``gh run list`` with display titles, so the
correlation-id run matching is exercised for real — including a decoy run
dispatched by someone else in the same window.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pandas as pd
import pytest
import yaml

from runner.job import JobSpec, expand_jobs
from scripts import dispatch_backtest_job as dj

_VALID_SPEC = {
    "version": 1,
    "strategy": "gold_momentum",
    "engine": "platform",
    "params": {"lookback": 20},
    "symbols": ["EURUSD"],
    "timeframes": ["1h"],
    "range": {"from": "2022-01-01", "to": "2025-12-31"},
    "data": {"source": "dukascopy", "manifest_sha": "a" * 64},
    "fills": "bid_ask",
}


def _job_json_payload() -> str:
    """The ``job.json`` a real run writes for the single expanded job."""
    spec = JobSpec.model_validate(_VALID_SPEC)
    job = expand_jobs(spec)[0]
    return job.model_dump_json(by_alias=True)


def _summary_entry(directory: str) -> dict:
    """A ``jobs[]`` entry consistent with ``_job_json_payload`` and the
    zero-row ``trades.parquet`` / empty ``stats.json`` the fixtures write."""
    return {
        "directory": directory,
        "strategy": "gold_momentum",
        "symbol": "EURUSD",
        "timeframe": "1h",
        "stats": {},
        "trade_count": 0,
    }


def _empty_trades_parquet() -> bytes:
    buffer = io.BytesIO()
    pd.DataFrame({"entry_time": []}).to_parquet(buffer)
    return buffer.getvalue()


#: A real zero-row parquet file: the dispatch download reads its row count.
_EMPTY_TRADES_PARQUET = _empty_trades_parquet()


def _summary(*directories: str, status: str = "completed") -> str:
    """A ``summary.json`` payload in the shape ``run_jobs`` writes."""
    return json.dumps(
        {
            "run_status": status,
            "jobs": [_summary_entry(name) for name in directories],
        }
    ) + "\n"


#: ``run_job`` always writes the trades list, also when it is empty.
_EMPTY_RESULT_JSON = '{"trades": []}\n'

_ARTIFACT_DIR = "gold_momentum__EURUSD__H1__abcdef"

_ARTIFACT_FILES = {
    "summary.json": _summary(_ARTIFACT_DIR),
    f"{_ARTIFACT_DIR}/stats.json": "{}\n",
    f"{_ARTIFACT_DIR}/trades.parquet": _EMPTY_TRADES_PARQUET,
    f"{_ARTIFACT_DIR}/result.json": _EMPTY_RESULT_JSON,
    f"{_ARTIFACT_DIR}/job.json": _job_json_payload(),
}

_FAILED_ARTIFACT_FILES = {
    "summary.json": json.dumps(
        {
            "run_status": "failed",
            "jobs": [],
            "failed_jobs": [
                {
                    "status": "failed",
                    "strategy": "gold_momentum",
                    "symbol": "EURUSD",
                    "timeframe": "H1",
                    "engine": "platform",
                    "fills": "bid_ask",
                    "params": {"lookback": 20},
                    "error": "RuntimeError: boom",
                }
            ],
        }
    )
    + "\n",
}


class FakeGh:
    """Stands in for ``dispatch_backtest_job._gh``; records every call."""

    def __init__(
        self,
        *,
        artifact_files=None,
        watch_fails=False,
        new_run=True,
        decoy_run=True,
    ):
        self.calls: list[list[str]] = []
        self.dispatched = False
        self.run_id = 424242
        self.decoy_run_id = 777777
        self.artifact_files = (
            dict(_ARTIFACT_FILES) if artifact_files is None else artifact_files
        )
        self.watch_fails = watch_fails
        self.new_run = new_run
        self.decoy_run = decoy_run

    def _correlation_id(self) -> str:
        for call in reversed(self.calls):
            if call[:2] == ["workflow", "run"]:
                for arg in call:
                    if arg.startswith("correlation_id="):
                        return arg.split("=", 1)[1]
        return ""

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))
        head = args[:2]
        if head == ["workflow", "run"]:
            self.dispatched = True
            return ""
        if head == ["run", "list"]:
            # gh returns newest first: the decoy (someone else's concurrent
            # dispatch) is newer than ours, so a "max new id" strategy
            # would pick it.
            entries = []
            if self.dispatched and self.decoy_run:
                entries.append(
                    {
                        "databaseId": self.decoy_run_id,
                        "displayTitle": "backtest-job [dec0deced00dec0d]",
                    }
                )
            if self.dispatched and self.new_run:
                cid = self._correlation_id()
                entries.append(
                    {"databaseId": self.run_id, "displayTitle": f"backtest-job [{cid}]"}
                )
            entries.append({"databaseId": 1000, "displayTitle": "backtest-job"})
            return json.dumps(entries)
        if head == ["run", "watch"]:
            if self.watch_fails:
                raise subprocess.CalledProcessError(1, ["gh", *args])
            return ""
        if head == ["run", "download"]:
            out = Path(args[args.index("--dir") + 1])
            for rel, content in self.artifact_files.items():
                target = out / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, bytes):
                    target.write_bytes(content)
                else:
                    target.write_text(content, encoding="utf-8")
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    def calls_matching(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


@pytest.fixture
def fake_gh(monkeypatch):
    holder: dict[str, FakeGh] = {}

    def install(**kwargs) -> FakeGh:
        fake = FakeGh(**kwargs)
        holder["fake"] = fake
        monkeypatch.setattr(dj, "_gh", fake)
        monkeypatch.setattr(dj, "_sleep", lambda seconds: None)
        return fake

    return install


def _spec_json() -> str:
    return json.dumps(_VALID_SPEC)


def test_invalid_spec_never_calls_gh(fake_gh, capsys) -> None:
    fake = fake_gh()
    rc = dj.main(["--spec", "not: [a, mapping", "--out", "/tmp/x"])
    assert rc == 1
    assert fake.calls == []
    assert "invalid job spec" in capsys.readouterr().err


def test_dispatch_sends_spec_contents_and_downloads(tmp_path, fake_gh, capsys) -> None:
    fake = fake_gh()
    out = tmp_path / "results"
    rc = dj.main(
        ["--spec", _spec_json(), "--ref", "main", "--repo", "o/r", "--out", str(out)]
    )
    assert rc == 0

    dispatch = fake.calls_matching("workflow", "run")
    assert len(dispatch) == 1
    argv = dispatch[0]
    # Literal, not dj.WORKFLOW: the constant itself is part of the contract.
    assert argv[2] == "backtest-job.yml"
    assert "--ref" in argv
    assert "main" in argv
    spec_arg = argv[argv.index("-f") + 1]
    assert spec_arg.startswith("spec=")
    assert json.loads(spec_arg[len("spec="):])["strategy"] == "gold_momentum"
    # The correlation id is dispatched alongside the spec so the workflow's
    # run-name can carry it back.
    cid_arg = argv[argv.index("-f", argv.index("-f") + 1) + 1]
    assert cid_arg.startswith("correlation_id=")
    assert len(cid_arg.split("=", 1)[1]) >= 8
    assert "-R" in argv
    assert "o/r" in argv

    # The run matched by correlation id is ours (424242), not the newer
    # decoy run (777777) `gh run list` returns first.
    watch = fake.calls_matching("run", "watch")
    assert watch
    assert watch[0][2] == str(fake.run_id)
    download = fake.calls_matching("run", "download")
    assert download
    assert "--name" in download[0]
    # Literal, not dj.ARTIFACT_NAME: the artifact name is the contract.
    assert download[0][download[0].index("--name") + 1] == "backtest-job-results"

    # The artifact lands in the same layout run_job writes locally.
    assert (out / "summary.json").is_file()
    job_dir = out / "gold_momentum__EURUSD__H1__abcdef"
    assert (job_dir / "stats.json").is_file()
    assert (job_dir / "trades.parquet").read_bytes() == _EMPTY_TRADES_PARQUET
    assert "results downloaded" in capsys.readouterr().out


def test_file_spec_is_read_and_sent_inline(tmp_path, fake_gh, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    fake = fake_gh()
    spec_path = tmp_path / "my job spec.yaml"
    spec_path.write_text(yaml.safe_dump(_VALID_SPEC), encoding="utf-8")
    rc = dj.main(["--spec", str(spec_path), "--out", str(tmp_path / "out")])
    assert rc == 0
    spec_arg = fake.calls_matching("workflow", "run")[0]
    payload = spec_arg[spec_arg.index("-f") + 1][len("spec="):]
    # Contents, not the path: the file need not exist on the dispatched ref.
    assert yaml.safe_load(payload)["strategy"] == "gold_momentum"


@pytest.mark.parametrize(
    "runner_label", ["self-hosted-linux", "ubuntu-22.04", "runner_1"]
)
def test_runner_flag_is_passed_through_to_gh(tmp_path, fake_gh, runner_label) -> None:
    fake = fake_gh()
    rc = dj.main(
        [
            "--spec",
            _spec_json(),
            "--runner",
            runner_label,
            "--out",
            str(tmp_path / "out"),
        ]
    )
    assert rc == 0
    argv = fake.calls_matching("workflow", "run")[0]
    assert f"runner={runner_label}" in argv


def test_runner_flag_unset_omits_the_input(tmp_path, fake_gh) -> None:
    # No --runner: the workflow_dispatch `runner` input must not be sent at
    # all so the workflow falls back to vars.BACKTEST_RUNNER || ubuntu-latest.
    fake = fake_gh()
    rc = dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    assert rc == 0
    argv = fake.calls_matching("workflow", "run")[0]
    assert not any(arg.startswith("runner=") for arg in argv)


@pytest.mark.parametrize(
    "bad_runner",
    ["", "has space", "tab\there", "new\nline", "semi;colon", " lead"],
)
def test_invalid_runner_is_refused_before_dispatch(
    tmp_path, fake_gh, capsys, bad_runner
) -> None:
    fake = fake_gh()
    rc = dj.main(
        [
            "--spec",
            _spec_json(),
            "--runner",
            bad_runner,
            "--out",
            str(tmp_path / "out"),
        ]
    )
    assert rc == 1
    assert fake.calls == [], "runner validation must precede any gh call"
    assert "invalid --runner" in capsys.readouterr().err


def test_invalid_runner_error_never_echoes_the_value(
    tmp_path, fake_gh, capsys
) -> None:
    # The rejected --runner value is unvalidated operator input: a pasted
    # secret must not reach stderr (CI logs, terminal scrollback) — report
    # the shape, never the value.
    secret = "postgres://bob:hunter2@example.com/db"
    fake = fake_gh()
    rc = dj.main(
        [
            "--spec",
            _spec_json(),
            "--runner",
            secret,
            "--out",
            str(tmp_path / "out"),
        ]
    )
    assert rc == 1
    assert fake.calls == [], "runner validation must precede any gh call"
    err = capsys.readouterr().err
    assert secret not in err, "the rejected --runner value must not be echoed"
    assert "invalid --runner" in err


@pytest.mark.parametrize(
    "bad_label",
    [
        "has space",
        "tab\there",
        "new\nline",
        "semi;colon",
        " lead",
        "trail ",
        "a,b",
        "a[b]",
        "-leading-dash",
        "a" * 129,
        "",
    ],
)
def test_runner_label_regex_rejects_bad_labels(bad_label) -> None:
    # The regex is the whole guard: whitespace, punctuation and
    # over-length labels must never reach `gh workflow run -f runner=`.
    assert dj._RUNNER_LABEL_RE.fullmatch(bad_label) is None


@pytest.mark.parametrize("good_label", ["ubuntu-latest", "ubuntu-22.04", "a" * 128])
def test_runner_label_regex_accepts_valid_labels(good_label) -> None:
    # Digits, dots, underscores and dashes are all legitimate in runner
    # labels (ubuntu-22.04, self-hosted_01, ...).
    assert dj._RUNNER_LABEL_RE.fullmatch(good_label)


@pytest.mark.parametrize(
    "decoy_title",
    [
        # The label spells the id without brackets: a bare substring match
        # would adopt this run.
        "backtest-job [cafebabecafebabe] on deadbeefdeadbeef",
        # A UI dispatch skips _RUNNER_LABEL_RE, so its label can carry
        # brackets of its own; the id must still match only as the first
        # bracketed field, not anywhere in the title.
        "backtest-job [cafebabecafebabe] on x [deadbeefdeadbeef] y",
    ],
)
def test_wait_for_run_matches_only_the_bracketed_id_field(
    monkeypatch, decoy_title
) -> None:
    # The run-name ends with "on <label>", and the label is operator input:
    # it must never make this dispatcher adopt another dispatch's run and
    # download its results.
    cid = "deadbeefdeadbeef"
    titles = {999: decoy_title, 1001: f"backtest-job [{cid}] on ubuntu-latest"}
    monkeypatch.setattr(dj, "_run_titles", lambda ref, repo: titles)
    assert dj._wait_for_run(cid, "main", "") == 1001


def test_run_list_queries_display_titles(tmp_path, fake_gh) -> None:
    fake = fake_gh()
    dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    lists = fake.calls_matching("run", "list")
    assert lists
    assert "databaseId,displayTitle" in lists[0]


def test_run_list_filters_workflow_dispatch(tmp_path, fake_gh) -> None:
    # Only workflow_dispatch runs may match the correlation id — a scheduled
    # or push-triggered run of the same workflow must never be picked.
    fake = fake_gh()
    dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    lists = fake.calls_matching("run", "list")
    assert lists
    argv = lists[0]
    assert argv[argv.index("--event") + 1] == "workflow_dispatch"


def test_gh_raises_on_failure(monkeypatch) -> None:
    # _gh must fail loudly: without check=True a failed gh call would return
    # stderr/empty stdout and downstream parsing would misbehave silently.
    def fake_run(*args, **kwargs):
        assert kwargs.get("check") is True
        raise subprocess.CalledProcessError(1, args[0] if args else [])

    monkeypatch.setattr(dj.subprocess, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        dj._gh(["run", "list"])


def test_failed_run_downloads_partial_results_then_returns_1(
    tmp_path, fake_gh, capsys
) -> None:
    fake = fake_gh(watch_fails=True, artifact_files=dict(_FAILED_ARTIFACT_FILES))
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    # The workflow uploads with if: always(), so the partial tree — including
    # the failed_jobs summary — must still be fetched before exiting.
    assert fake.calls_matching("run", "download")
    assert (out / "summary.json").is_file()
    captured = capsys.readouterr()
    assert "failed job" in captured.err
    assert "gold_momentum" in captured.err
    assert "RuntimeError: boom" in captured.err
    assert "partial results" in captured.err


def test_summary_reporting_a_failed_run_returns_1_even_if_the_run_succeeded(
    tmp_path, fake_gh, capsys
) -> None:
    # The subset exemption is keyed on the artifact's own run_status, so the
    # exit code must follow it too: a workflow that swallows the job step's
    # failure (continue-on-error) concludes success, and a subset result set
    # would otherwise exit 0 as if it were complete.
    spec, files = _subset_artifact("failed")
    fake_gh(artifact_files=files, watch_fails=False)
    out = tmp_path / "out"
    rc = dj.main(["--spec", json.dumps(spec), "--out", str(out)])
    assert rc == 1
    assert "partial results" in capsys.readouterr().err


def test_failed_run_without_artifact_still_returns_1(tmp_path, fake_gh, capsys) -> None:
    # watch fails AND the artifact is gone (run died before upload): the
    # download error is reported and the exit stays non-zero.
    fake_gh(watch_fails=True, artifact_files={"unrelated.txt": "x"})
    rc = dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    assert rc == 1
    assert "download failed" in capsys.readouterr().err


def test_nonempty_out_is_refused_before_dispatch(tmp_path, fake_gh, capsys) -> None:
    # A stale job dir from an earlier dispatch must never merge with the
    # new download — and the refusal must happen BEFORE gh workflow run,
    # not after a run was already burned.
    fake = fake_gh()
    out = tmp_path / "out"
    stale = out / "old_strategy__EURUSD__H1__0000000000000000"
    stale.mkdir(parents=True)
    (stale / "job.json").write_text("{}", encoding="utf-8")
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert fake.calls == [], "refusal must precede any gh call"
    assert "not empty" in capsys.readouterr().err


def test_out_that_is_a_file_is_refused(tmp_path, fake_gh, capsys) -> None:
    fake = fake_gh()
    out = tmp_path / "out"
    out.write_text("not a dir", encoding="utf-8")
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert fake.calls == []
    assert "not empty" in capsys.readouterr().err


def test_existing_empty_out_dir_is_accepted(tmp_path, fake_gh) -> None:
    fake_gh()
    out = tmp_path / "out"
    out.mkdir()
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 0
    assert (out / "summary.json").is_file()


def test_downloaded_job_json_must_match_dispatched_spec(tmp_path, fake_gh, capsys) -> None:
    # A run that is not ours (or a stale artifact) shows up as a job.json
    # whose canonical payload is not in expand_jobs(spec). Verification
    # runs inside the temp dir BEFORE the copy, so --out stays untouched.
    foreign_job = dict(_VALID_SPEC)
    foreign_job["strategy"] = "other_strategy"
    foreign_spec = JobSpec.model_validate(foreign_job)
    foreign_job_json = expand_jobs(foreign_spec)[0].model_dump_json(by_alias=True)
    fake_gh(
        artifact_files={
            "summary.json": _summary("other_strategy__EURUSD__H1__abcdef"),
            "other_strategy__EURUSD__H1__abcdef/job.json": foreign_job_json,
            "other_strategy__EURUSD__H1__abcdef/result.json": _EMPTY_RESULT_JSON,
            "other_strategy__EURUSD__H1__abcdef/stats.json": "{}\n",
            "other_strategy__EURUSD__H1__abcdef/trades.parquet": _EMPTY_TRADES_PARQUET,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "does not match the dispatched spec" in capsys.readouterr().err
    # Nothing may be kept: the mismatched artifact never reaches --out.
    assert not (out / "summary.json").exists()
    assert not (out / "other_strategy__EURUSD__H1__abcdef").exists()


def test_failed_run_rejects_mismatched_jobs(tmp_path, fake_gh, capsys) -> None:
    # A failed run still uploads (if: always()), so its artifact is
    # downloaded — but a job.json that is not one of ours must still fail
    # verification; a failed run is no excuse to keep foreign results.
    foreign_job = dict(_VALID_SPEC)
    foreign_job["strategy"] = "other_strategy"
    foreign_job_json = expand_jobs(JobSpec.model_validate(foreign_job))[
        0
    ].model_dump_json(by_alias=True)
    fake_gh(
        watch_fails=True,
        artifact_files={
            "summary.json": json.dumps(
                {"run_status": "failed", "jobs": [], "failed_jobs": []}
            )
            + "\n",
            "other_strategy__EURUSD__H1__abcdef/job.json": foreign_job_json,
            "other_strategy__EURUSD__H1__abcdef/result.json": _EMPTY_RESULT_JSON,
            "other_strategy__EURUSD__H1__abcdef/stats.json": "{}\n",
            "other_strategy__EURUSD__H1__abcdef/trades.parquet": _EMPTY_TRADES_PARQUET,
        },
    )
    rc = dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    assert rc == 1
    assert "does not match the dispatched spec" in capsys.readouterr().err


def test_result_dir_without_job_json_is_refused(tmp_path, fake_gh, capsys) -> None:
    # run_job writes result.json BEFORE job.json; a run killed in between
    # uploads a result-carrying dir with no job.json. It must not be copied
    # into --out unverified.
    fake_gh(
        artifact_files={
            "summary.json": '{"run_status": "failed"}\n',
            "gold_momentum__EURUSD__H1__abcdef/result.json": _EMPTY_RESULT_JSON,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "no job.json" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_result_dir_with_only_trades_is_refused(tmp_path, fake_gh, capsys) -> None:
    # #604: run_job writes trades.parquet/stats.json BEFORE result.json and
    # job.json, so a run killed early leaves a directory carrying neither
    # marker. Every result directory must have BOTH spec files — checking
    # only dirs that already have one of them copies partial trees.
    fake_gh(
        artifact_files={
            "summary.json": '{"run_status": "failed"}\n',
            "gold_momentum__EURUSD__H1__abcdef/trades.parquet": _EMPTY_TRADES_PARQUET,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "no job.json" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_result_dir_without_result_json_is_refused(tmp_path, fake_gh, capsys) -> None:
    # The mirror case: a dir with job.json but no result.json is just as
    # partial — both marker files are required of every result directory.
    fake_gh(
        artifact_files={
            "summary.json": '{"run_status": "failed"}\n',
            "gold_momentum__EURUSD__H1__abcdef/job.json": _job_json_payload(),
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "no result.json" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_result_dir_with_only_markers_is_refused(tmp_path, fake_gh, capsys) -> None:
    # A directory carrying both markers but missing the data outputs is
    # just as incomplete: run_job always writes all four files, so the
    # full output set — not only the two markers — is required.
    fake_gh(
        artifact_files={
            "summary.json": _summary(_ARTIFACT_DIR, status="failed"),
            f"{_ARTIFACT_DIR}/job.json": _job_json_payload(),
            f"{_ARTIFACT_DIR}/result.json": _EMPTY_RESULT_JSON,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "no stats.json" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_missing_job_dir_is_refused(tmp_path, fake_gh, capsys) -> None:
    # A truncated upload can drop a whole result directory: every job the
    # spec expands to — as indexed by summary.json — must be present, not
    # just every directory that happened to arrive.
    spec = dict(_VALID_SPEC)
    spec["params"] = [{"lookback": 20}, {"lookback": 50}]
    jobs = expand_jobs(JobSpec.model_validate(spec))
    assert len(jobs) == 2
    dir_a, dir_b = "job__a", "job__b"
    fake_gh(
        artifact_files={
            "summary.json": _summary(dir_a, dir_b),
            f"{dir_a}/job.json": jobs[0].model_dump_json(by_alias=True),
            f"{dir_a}/result.json": _EMPTY_RESULT_JSON,
            f"{dir_a}/stats.json": "{}",
            f"{dir_a}/trades.parquet": _EMPTY_TRADES_PARQUET,
            # dir_b never arrived.
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", json.dumps(spec), "--out", str(out)])
    assert rc == 1
    assert "summary.json" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def _subset_artifact(status: str) -> tuple[dict, dict[str, str]]:
    """A self-consistent artifact holding only the first of two expanded jobs."""
    spec = dict(_VALID_SPEC)
    spec["params"] = [{"lookback": 20}, {"lookback": 50}]
    jobs = expand_jobs(JobSpec.model_validate(spec))
    assert len(jobs) == 2
    files = {
        "summary.json": _summary("job__a", status=status),
        "job__a/job.json": jobs[0].model_dump_json(by_alias=True),
        "job__a/result.json": _EMPTY_RESULT_JSON,
        "job__a/stats.json": "{}",
        "job__a/trades.parquet": _EMPTY_TRADES_PARQUET,
    }
    return spec, files


def test_completed_run_missing_an_expanded_job_is_refused(
    tmp_path, fake_gh, capsys
) -> None:
    # The artifact agrees with its own summary.json, yet the run claims it
    # completed while one job the dispatched spec expands to is missing
    # (e.g. --ref expands or dedups the spec differently). Every expanded
    # job must be present before a completed run exits 0. An unknown
    # run_status is refused outright (see
    # test_unknown_run_status_over_a_complete_tree_is_refused).
    spec, files = _subset_artifact("completed")
    fake_gh(artifact_files=files)
    out = tmp_path / "out"
    rc = dj.main(["--spec", json.dumps(spec), "--out", str(out)])
    assert rc == 1
    assert "1 of 2" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_failed_run_may_hold_a_subset_of_the_expanded_jobs(
    tmp_path, fake_gh, capsys
) -> None:
    # run_jobs is fail-fast: a failed run keeps the jobs that finished
    # before the failure, so a subset is the expected partial result.
    spec, files = _subset_artifact("failed")
    fake_gh(artifact_files=files, watch_fails=True)
    out = tmp_path / "out"
    rc = dj.main(["--spec", json.dumps(spec), "--out", str(out)])
    assert rc == 1
    assert (out / "job__a" / "job.json").is_file()
    assert "partial results" in capsys.readouterr().err


def test_unexpected_dir_not_in_summary_is_refused(tmp_path, fake_gh, capsys) -> None:
    # The mirror case: a result directory the run never reported in
    # summary.json is foreign to this artifact and must not be kept.
    fake_gh(
        artifact_files={
            "summary.json": _summary(),
            f"{_ARTIFACT_DIR}/job.json": _job_json_payload(),
            f"{_ARTIFACT_DIR}/result.json": _EMPTY_RESULT_JSON,
            f"{_ARTIFACT_DIR}/stats.json": "{}",
            f"{_ARTIFACT_DIR}/trades.parquet": _EMPTY_TRADES_PARQUET,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "summary.json" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_result_dir_without_trades_parquet_is_refused(
    tmp_path, fake_gh, capsys
) -> None:
    # The full output set is required: a run killed after stats.json but
    # before trades.parquet leaves a markers-plus-stats directory that
    # must not reach --out.
    fake_gh(
        artifact_files={
            "summary.json": _summary(_ARTIFACT_DIR, status="failed"),
            f"{_ARTIFACT_DIR}/job.json": _job_json_payload(),
            f"{_ARTIFACT_DIR}/result.json": _EMPTY_RESULT_JSON,
            f"{_ARTIFACT_DIR}/stats.json": "{}",
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "no trades.parquet" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_summary_without_jobs_list_is_refused(tmp_path, fake_gh, capsys) -> None:
    # A summary.json that cannot index its jobs cannot prove the artifact
    # is complete — refuse rather than copy an unverifiable tree.
    fake_gh(
        artifact_files={
            "summary.json": '{"run_status": "completed"}\n',
            f"{_ARTIFACT_DIR}/job.json": _job_json_payload(),
            f"{_ARTIFACT_DIR}/result.json": _EMPTY_RESULT_JSON,
            f"{_ARTIFACT_DIR}/stats.json": "{}",
            f"{_ARTIFACT_DIR}/trades.parquet": _EMPTY_TRADES_PARQUET,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "no jobs list" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_summary_malformed_jobs_entry_is_refused(tmp_path, fake_gh, capsys) -> None:
    # A jobs entry without a directory name means the index itself is
    # malformed; silently dropping it could hide a missing result dir.
    fake_gh(
        artifact_files={
            "summary.json": json.dumps(
                {
                    "run_status": "completed",
                    "jobs": [{"directory": _ARTIFACT_DIR}, {"stats": {}}],
                }
            )
            + "\n",
            f"{_ARTIFACT_DIR}/job.json": _job_json_payload(),
            f"{_ARTIFACT_DIR}/result.json": _EMPTY_RESULT_JSON,
            f"{_ARTIFACT_DIR}/stats.json": "{}",
            f"{_ARTIFACT_DIR}/trades.parquet": _EMPTY_TRADES_PARQUET,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "without a directory name" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_job_json_formatting_is_accepted(tmp_path, fake_gh) -> None:
    # job.json is compared as a canonical JobSpec payload, not raw text:
    # the same spec re-serialized with different whitespace/key order is
    # still one of ours.
    payload = json.loads(_job_json_payload())
    reformatted = json.dumps(payload, indent=4, sort_keys=True) + "\n"
    fake_gh(
        artifact_files={
            "summary.json": _summary(_ARTIFACT_DIR),
            f"{_ARTIFACT_DIR}/job.json": reformatted,
            f"{_ARTIFACT_DIR}/result.json": _EMPTY_RESULT_JSON,
            f"{_ARTIFACT_DIR}/stats.json": "{}",
            f"{_ARTIFACT_DIR}/trades.parquet": _EMPTY_TRADES_PARQUET,
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 0
    assert (out / _ARTIFACT_DIR / "job.json").is_file()


def test_job_output_names_match_sanitize_allowlist() -> None:
    # scripts/ci/sanitize_backtest_results.py enforces the same filename
    # contract on the upload side; the two allowlists must never drift.
    from scripts.ci import sanitize_backtest_results as san

    assert set(dj._JOB_OUTPUT_NAMES) | {dj.SUMMARY_JSON} == san._ALLOWED_FILE_NAMES


@pytest.mark.parametrize(
    "stray",
    [
        # a run killed while writing leaves its temp file behind (#604)
        "gold_momentum__EURUSD__H1__abcdef/trades.parquet.tmp-1-abcd1234",
        "gold_momentum__EURUSD__H1__abcdef/notes.txt",
        "gold_momentum__EURUSD__H1__abcdef/Trades.parquet",
        "gold_momentum__EURUSD__H1__abcdef/sub/x.bin",
        "other/notes.txt",
        "notes.txt",
    ],
)
def test_unexpected_file_in_artifact_is_refused(
    tmp_path, fake_gh, capsys, stray
) -> None:
    # Only summary.json at the root and the four run_job output names one
    # level down may exist: any other file is a partial or foreign tree and
    # must not reach --out (#604).
    fake_gh(artifact_files={**_ARTIFACT_FILES, stray: "x"})
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "unexpected file" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_missing_artifact_summary_is_an_error(tmp_path, fake_gh, capsys) -> None:
    fake_gh(artifact_files={"unrelated.txt": "x"})
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "no" in capsys.readouterr().err
    assert not (out / "summary.json").exists()


def test_artifact_with_top_level_dir_still_resolves(tmp_path, fake_gh) -> None:
    fake_gh(
        artifact_files={
            "backtest-results/summary.json": _summary("job"),
            "backtest-results/job/stats.json": "{}",
            "backtest-results/job/trades.parquet": _EMPTY_TRADES_PARQUET,
            "backtest-results/job/result.json": _EMPTY_RESULT_JSON,
            "backtest-results/job/job.json": _job_json_payload(),
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 0
    assert (out / "summary.json").is_file()
    assert (out / "job" / "stats.json").is_file()


def test_run_never_appearing_times_out(tmp_path, fake_gh, monkeypatch, capsys) -> None:
    fake = fake_gh(new_run=False, decoy_run=True)
    monkeypatch.setattr(dj, "_RUN_APPEAR_POLLS", 3)
    monkeypatch.setattr(dj, "_RUN_APPEAR_INTERVAL", 0.0)
    rc = dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    assert rc == 1
    assert fake.calls_matching("run", "watch") == []
    assert "dispatch/run lookup failed" in capsys.readouterr().err


def test_find_result_root_layouts(tmp_path) -> None:
    assert dj._find_result_root(tmp_path) is None
    (tmp_path / "summary.json").write_text("{}")
    assert dj._find_result_root(tmp_path) == tmp_path

    import shutil

    clean = tmp_path / "clean"
    clean.mkdir()
    artifact = clean / "backtest-results"
    artifact.mkdir()
    (artifact / "summary.json").write_text("{}")
    shutil.copytree(artifact, clean / "other", dirs_exist_ok=True)
    # Nested layout: the artifact kept its top-level directory.
    assert dj._find_result_root(clean) == clean / "backtest-results"


def test_default_out_uses_spec_stem_and_data_dir(tmp_path) -> None:
    spec_path = tmp_path / "my-spec.yaml"
    spec_path.write_text(yaml.safe_dump(_VALID_SPEC), encoding="utf-8")
    out = dj._default_out(str(spec_path))
    assert out.name == "my-spec"
    assert out.parent.name == "backtest_jobs"


def test_default_out_inline_spec() -> None:
    out = dj._default_out(_spec_json())
    # Content-hashed so different inline specs never share the default dir.
    assert out.name.startswith("inline-spec-")
    assert out.name != "inline-spec"
    # 8 hex chars of sha256 — enough to keep distinct specs apart.
    assert len(out.name.rsplit("-", 1)[-1]) == 8
    other = dict(_VALID_SPEC)
    other["params"] = {"lookback": 99}
    assert dj._default_out(json.dumps(other)).name != out.name


def test_failed_watch_with_a_completed_summary_still_returns_1(
    tmp_path, fake_gh, capsys
) -> None:
    # The run itself failed (runner crash after upload, a later step
    # failing) while the artifact claims completion: the dispatcher's own
    # observation of the run must still fail the exit code.
    fake_gh(watch_fails=True, artifact_files=dict(_ARTIFACT_FILES))
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "failed" in capsys.readouterr().err


def test_summary_entry_with_an_empty_directory_name_is_refused(
    tmp_path, fake_gh, capsys
) -> None:
    files = dict(_ARTIFACT_FILES)
    files["summary.json"] = json.dumps(
        {"run_status": "completed", "jobs": [{"directory": ""}]}
    )
    fake_gh(artifact_files=files)
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "directory name" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_nested_directory_inside_a_result_dir_is_refused(
    tmp_path, fake_gh, capsys
) -> None:
    # Only depth-1 directories are job directories; anything nested below
    # one is foreign to run_job's output set and must not reach --out.
    files = dict(_ARTIFACT_FILES)
    files[f"{_ARTIFACT_DIR}/nested/stats.json"] = "{}\n"
    fake_gh(artifact_files=files)
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "unexpected" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


@pytest.mark.parametrize("status", ["cancelled", "partial", None])
def test_unknown_run_status_over_a_complete_tree_is_refused(
    tmp_path, fake_gh, capsys, status
) -> None:
    # run_jobs writes only "completed" or "failed". Any other spelling (or
    # none) is a vocabulary the dispatcher does not know, so it must not be
    # read as success even when every expanded job directory is present.
    files = dict(_ARTIFACT_FILES)
    payload: dict = {"jobs": [_summary_entry(_ARTIFACT_DIR)]}
    if status is not None:
        payload["run_status"] = status
    files["summary.json"] = json.dumps(payload) + "\n"
    fake_gh(artifact_files=files)
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "run_status" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


def test_summary_job_dirs_reads_the_directory_run_jobs_writes(tmp_path) -> None:
    # The dispatcher's jobs[].directory reader is pinned to the producer
    # (runner.job::_summary_payload), not to a hand-built fixture: a rename
    # of the key there must fail here, not on a real dispatch.
    from types import SimpleNamespace

    from runner import job as job_module

    job = expand_jobs(JobSpec.model_validate(_VALID_SPEC))[0]
    result = SimpleNamespace(
        directory=tmp_path / _ARTIFACT_DIR,
        spec=job,
        stats={},
        trade_count=0,
    )
    payload = json.loads(json.dumps(job_module._summary_payload([result])))
    assert dj._summary_job_dirs(payload) == {_ARTIFACT_DIR}
    assert payload["run_status"] in dj._RUN_STATUSES
    # Both _summary_payload spellings — a completed run and a failed one —
    # must stay readable by the dispatcher's run_status allowlist: a new
    # spelling or a rename on the producer side must fail here (the
    # download refuses unknown run_status values, fail-closed).
    completed = job_module._summary_payload([result])
    failed = job_module._summary_payload(
        [result], failure={"job": job, "error": "boom"}
    )
    assert completed["run_status"] == "completed"
    assert failed["run_status"] == "failed"
    assert completed["run_status"] in dj._RUN_STATUSES
    assert failed["run_status"] in dj._RUN_STATUSES


@pytest.mark.parametrize("body", ["not json", "[]"])
def test_result_json_that_is_not_a_json_object_is_refused(
    tmp_path, fake_gh, capsys, body
) -> None:
    files = dict(_ARTIFACT_FILES)
    files[f"{_ARTIFACT_DIR}/result.json"] = body
    fake_gh(artifact_files=files)
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert "result.json" in capsys.readouterr().err
    assert not out.exists() or not any(out.iterdir())


@pytest.mark.parametrize("bad_runner", ["has space", "", "a;b", "x" * 200])
def test_dispatch_itself_refuses_an_invalid_runner_label(fake_gh, bad_runner) -> None:
    # The label check sits at the boundary the value crosses, not only in
    # main(): a direct caller of _dispatch must not reach `gh workflow run`
    # with an unchecked label, and the error must not echo the value.
    fake = fake_gh()
    with pytest.raises(dj.JobSpecError) as excinfo:
        dj._dispatch(
            "spec", ref="main", repo="", correlation_id="cid", runner=bad_runner
        )
    assert fake.calls == []
    if bad_runner:
        assert bad_runner not in str(excinfo.value)


def test_dispatch_arguments_are_keyword_only() -> None:
    # ref and repo are both str: a positional reorder would type-check and
    # send the repo as --ref. Keyword-only parameters make that a TypeError.
    with pytest.raises(TypeError):
        dj._dispatch("spec", "main", "", "cid", None)  # type: ignore[misc]


def test_job_spec_error_from_dispatch_exits_cleanly(tmp_path, monkeypatch, capsys) -> None:
    # _dispatch's label check is the backstop behind main's pre-check; if the
    # pre-check ever goes away the raise must still surface as `error: ...`
    # plus exit 1, not as a traceback out of the CLI.
    def boom(*args, **kwargs):
        raise dj.JobSpecError("invalid --runner value")

    monkeypatch.setattr(dj, "_dispatch", boom)
    rc = dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    assert rc == 1
    assert "invalid --runner" in capsys.readouterr().err


def test_a_strategy_with_its_own_data_never_calls_gh(tmp_path, fake_gh, capsys) -> None:
    fake = fake_gh()
    spec = json.dumps({**json.loads(_spec_json()), "strategy": "post_vix_dip_buy"})
    assert dj.main(["--spec", spec, "--out", str(tmp_path / "out")]) == 1
    assert fake.calls == []
    assert "data_requirements" in capsys.readouterr().err


def test_a_strategy_only_the_ref_has_is_left_to_the_runner(tmp_path, fake_gh, capsys) -> None:
    # The workflow makes the same check on the code of --ref.
    fake = fake_gh()
    spec = json.dumps({**json.loads(_spec_json()), "strategy": "only_on_the_ref"})
    dj.main(["--spec", spec, "--ref", "my-branch", "--out", str(tmp_path / "out")])
    assert len(fake.calls_matching("workflow", "run")) == 1
    assert "only_on_the_ref" in capsys.readouterr().err
