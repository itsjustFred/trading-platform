"""Tests for ``scripts/dispatch_backtest_job.py`` — the Actions dispatch helper (#556).

``gh`` is fully mocked: no test dispatches a real workflow run. The fake
records argv and simulates the run appearing in ``gh run list`` only after
``gh workflow run`` was called, so the before/after run-id matching is
exercised for real.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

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

_ARTIFACT_FILES = {
    "summary.json": '{"run_status": "completed"}\n',
    "gold_momentum__EURUSD__H1__abcdef/stats.json": "{}\n",
    "gold_momentum__EURUSD__H1__abcdef/trades.parquet": "PAR1",
}


class FakeGh:
    """Stands in for ``dispatch_backtest_job._gh``; records every call."""

    def __init__(self, *, artifact_files=None, watch_fails=False, new_run=True):
        self.calls: list[list[str]] = []
        self.dispatched = False
        self.run_id = 424242
        self.artifact_files = (
            dict(_ARTIFACT_FILES) if artifact_files is None else artifact_files
        )
        self.watch_fails = watch_fails
        self.new_run = new_run

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))
        head = args[:2]
        if head == ["workflow", "run"]:
            self.dispatched = True
            return ""
        if head == ["run", "list"]:
            ids = [1000]
            if self.dispatched and self.new_run:
                ids.append(self.run_id)
            return json.dumps([{"databaseId": i} for i in ids])
        if head == ["run", "watch"]:
            if self.watch_fails:
                raise subprocess.CalledProcessError(1, ["gh", *args])
            return ""
        if head == ["run", "download"]:
            out = Path(args[args.index("--dir") + 1])
            for rel, content in self.artifact_files.items():
                target = out / rel
                target.parent.mkdir(parents=True, exist_ok=True)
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
    assert argv[2] == dj.WORKFLOW
    assert "--ref" in argv
    assert "main" in argv
    spec_arg = argv[argv.index("-f") + 1]
    assert spec_arg.startswith("spec=")
    assert json.loads(spec_arg[len("spec="):])["strategy"] == "gold_momentum"
    assert "-R" in argv
    assert "o/r" in argv

    watch = fake.calls_matching("run", "watch")
    assert watch
    assert watch[0][2] == str(fake.run_id)
    download = fake.calls_matching("run", "download")
    assert download
    assert "--name" in download[0]
    assert download[0][download[0].index("--name") + 1] == dj.ARTIFACT_NAME

    # The artifact lands in the same layout run_job writes locally.
    assert (out / "summary.json").is_file()
    job_dir = out / "gold_momentum__EURUSD__H1__abcdef"
    assert (job_dir / "stats.json").is_file()
    assert (job_dir / "trades.parquet").read_text() == "PAR1"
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


def test_run_list_before_dispatch_primes_the_id_set(tmp_path, fake_gh) -> None:
    fake = fake_gh()
    dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    lists = fake.calls_matching("run", "list")
    # One listing before dispatch, at least one after.
    assert len(lists) >= 2


def test_failed_run_returns_1_and_skips_download(tmp_path, fake_gh, capsys) -> None:
    fake = fake_gh(watch_fails=True)
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 1
    assert fake.calls_matching("run", "download") == []
    assert "dispatch/watch failed" in capsys.readouterr().err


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
            "backtest-results/summary.json": "{}\n",
            "backtest-results/job/stats.json": "{}",
        }
    )
    out = tmp_path / "out"
    rc = dj.main(["--spec", _spec_json(), "--out", str(out)])
    assert rc == 0
    assert (out / "summary.json").is_file()
    assert (out / "job" / "stats.json").is_file()


def test_run_never_appearing_times_out(tmp_path, fake_gh, monkeypatch, capsys) -> None:
    fake = fake_gh(new_run=False)
    monkeypatch.setattr(dj, "_RUN_APPEAR_POLLS", 3)
    monkeypatch.setattr(dj, "_RUN_APPEAR_INTERVAL", 0.0)
    rc = dj.main(["--spec", _spec_json(), "--out", str(tmp_path / "out")])
    assert rc == 1
    assert fake.calls_matching("run", "watch") == []
    assert "dispatch/watch failed" in capsys.readouterr().err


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
    assert out.name == "inline-spec"
