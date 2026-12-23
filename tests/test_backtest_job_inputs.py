"""Tests for ``scripts/ci/backtest_job_inputs.py`` — the dispatch spec resolver (#556).

Offline only: spec inputs are validated through ``runner.job.JobSpec`` and
the fetch plan is pure data, so the "sync only what the spec needs" contract
is pinned without R2 credentials or a runner.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from runner.job import JobSpecError, load_spec
from scripts.ci import backtest_job_inputs as bj
from shared.strategy_registry import DEFAULT_STRATEGIES_DIR, iter_strategy_entries

_VALID_SPEC = {
    "version": 1,
    "strategy": "gold_momentum",
    "engine": "platform",
    "params": {"lookback": 20},
    "symbols": ["EURUSD", "XAUUSD"],
    "timeframes": ["1h"],
    "range": {"from": "2022-01-01", "to": "2025-12-31"},
    "data": {"source": "dukascopy", "manifest_sha": "a" * 64},
    "fills": "bid_ask",
}


def _write_spec(path: Path, payload: dict | None = None) -> Path:
    path.write_text(yaml.safe_dump(payload or _VALID_SPEC), encoding="utf-8")
    return path


def test_resolve_file_input_loads_committed_spec(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    spec_path = _write_spec(tmp_path / "job.yaml")
    spec, path = bj.resolve_spec_input("job.yaml")
    assert path is not None
    assert path.resolve() == spec_path
    assert spec.strategy == "gold_momentum"
    assert spec.symbols == ["EURUSD", "XAUUSD"]


def test_resolve_inline_json_input() -> None:
    spec, path = bj.resolve_spec_input(json.dumps(_VALID_SPEC))
    assert path is None
    assert spec.data.source == "dukascopy"
    assert spec.timeframes == ["1h"]


def test_resolve_inline_yaml_input() -> None:
    text = yaml.safe_dump(_VALID_SPEC)
    spec, path = bj.resolve_spec_input(text)
    assert path is None
    assert spec.symbols == ["EURUSD", "XAUUSD"]


def test_resolve_rejects_invalid_spec() -> None:
    bad = dict(_VALID_SPEC)
    bad["data"] = {"source": "dukascopy"}  # manifest_sha missing
    with pytest.raises(JobSpecError):
        bj.resolve_spec_input(yaml.safe_dump(bad))


def test_resolve_rejects_non_mapping_input() -> None:
    with pytest.raises(JobSpecError):
        bj.resolve_spec_input("just a string, not a spec")


def test_resolve_missing_yaml_path_is_not_a_file() -> None:
    # A path that does not exist is a typo, not inline YAML — the error
    # names the missing file instead of the YAML shape.
    with pytest.raises(JobSpecError, match="does not exist"):
        bj.resolve_spec_input("specs/does-not-exist.yaml")


def test_materialize_inline_writes_loadable_spec(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "nested" / "job-spec.yaml"
    spec, path = bj.materialize_spec_input(json.dumps(_VALID_SPEC), out)
    assert path == out
    assert out.is_file()
    # What the workflow hands to `runner.job run` must validate unchanged.
    assert load_spec(out).model_dump() == spec.model_dump()


def test_materialize_file_input_stays_in_place(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    spec_path = _write_spec(tmp_path / "job.yml")
    spec, path = bj.materialize_spec_input("job.yml", tmp_path / "ignored.yaml")
    assert path == spec_path
    assert not (tmp_path / "ignored.yaml").exists()
    assert spec.strategy == "gold_momentum"


def test_materialize_refuses_path_outside_workdir(tmp_path, monkeypatch) -> None:
    outside = tmp_path / "outside.yaml"
    _write_spec(outside)
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    with pytest.raises(JobSpecError, match="outside the working directory"):
        bj.materialize_spec_input(str(outside), workdir / "job-spec.yaml")


def test_resolve_refuses_path_outside_workdir(tmp_path, monkeypatch) -> None:
    # resolve_spec_input is the shared gate: dispatch_backtest_job reads
    # the returned path, so the containment check must live here, not only
    # in materialize_spec_input.
    outside = tmp_path / "outside.yaml"
    _write_spec(outside)
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    with pytest.raises(JobSpecError, match="outside the working directory"):
        bj.resolve_spec_input(str(outside))


def test_resolve_existing_file_with_foreign_suffix_is_inline(tmp_path, monkeypatch) -> None:
    # Only .yaml/.yml/.json name a spec file; an existing job.txt must NOT be
    # loaded as a spec — its text is parsed as inline content and fails there.
    monkeypatch.chdir(tmp_path)
    _write_spec(tmp_path / "job.txt")
    with pytest.raises(JobSpecError):
        bj.resolve_spec_input("job.txt")


def test_materialize_refuses_spec_out_outside_workdir(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(JobSpecError, match="outside the working directory"):
        bj.materialize_spec_input(
            json.dumps(_VALID_SPEC), tmp_path.parent / "escaped.yaml"
        )


def test_fetch_plan_carries_only_the_specs_slices() -> None:
    spec, _ = bj.resolve_spec_input(json.dumps(_VALID_SPEC))
    plan = bj.fetch_plan(spec, Path("job-spec.yaml"))
    assert plan == {
        "spec": "job-spec.yaml",
        "symbols": ["EURUSD", "XAUUSD"],
        "timeframes": ["1h"],
        "source": "dukascopy",
        "jobs": 2,
    }


def test_fetch_plan_counts_expanded_jobs() -> None:
    payload = dict(_VALID_SPEC)
    payload["params"] = [{"lookback": 10}, {"lookback": 20}]
    spec, _ = bj.resolve_spec_input(json.dumps(payload))
    # 2 param sets x 2 symbols x 1 timeframe
    assert bj.fetch_plan(spec, Path("s.yaml"))["jobs"] == 4


@pytest.mark.parametrize(
    ("timeframes", "resolution", "expected"),
    [
        (["1h"], "1m", ["1h", "1m"]),
        (["1h", "4h"], "1-lower", ["1h", "4h", "30m"]),
        (["4h"], "1-lower", ["4h", "1h"]),
        (["1h"], "open_close", ["1h"]),
    ],
)
def test_fetch_plan_includes_the_intrabar_frames(timeframes, resolution, expected) -> None:
    # The engine walks bars without intrabar data when the frame is absent and
    # reports success, so the runner must sync it (#651).
    payload = {**_VALID_SPEC, "timeframes": timeframes, "modeling_resolution": resolution}
    spec, _ = bj.resolve_spec_input(json.dumps(payload))
    assert bj.fetch_plan(spec, Path("s.yaml"))["timeframes"] == expected


def test_cli_plan_json_output(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    rc = bj.main(
        ["plan", "--input", json.dumps(_VALID_SPEC), "--spec-out", str(tmp_path / "s.yaml")]
    )
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["symbols"] == ["EURUSD", "XAUUSD"]
    assert plan["source"] == "dukascopy"


def test_cli_plan_github_output(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    rc = bj.main(
        [
            "plan",
            "--input",
            json.dumps(_VALID_SPEC),
            "--spec-out",
            str(tmp_path / "s.yaml"),
            "--github-output",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "symbols=EURUSD XAUUSD" in out
    assert "timeframes=1h" in out
    assert "source=dukascopy" in out
    assert "jobs=2" in out


def test_cli_plan_invalid_spec_exits_1(capsys) -> None:
    rc = bj.main(["plan", "--input", "not: [a, mapping"])
    assert rc == 1
    assert "error:" in capsys.readouterr().err


def _spec_json_with_source(source: str) -> str:
    payload = dict(_VALID_SPEC)
    payload["data"] = {"source": source, "manifest_sha": "a" * 64}
    return json.dumps(payload)


@pytest.mark.parametrize(
    "source",
    [
        # Shell metacharacters: the plan's source= line feeds a composite
        # action's run: block, so anything outside the store's component
        # rule must be refused before it reaches GITHUB_OUTPUT.
        'dukascopy"; echo PWNED',
        "dukascopy'$(id)'",
        "dukascopy`id`",
        # A newline would inject an extra GITHUB_OUTPUT key.
        "dukascopy\nspec=/etc/passwd",
        "dukascopy\r\njobs=0",
        "not a source",
        "",
    ],
)
def test_cli_plan_github_output_rejects_unsafe_source(
    source, tmp_path, monkeypatch, capsys
) -> None:
    # chdir matters: --spec-out must resolve INSIDE the working directory or
    # _check_within_workdir rejects the call before fetch_plan ever sees the
    # source — the unsafe-source cases would pass for the wrong reason.
    monkeypatch.chdir(tmp_path)
    rc = bj.main(
        [
            "plan",
            "--input",
            _spec_json_with_source(source),
            "--spec-out",
            str(tmp_path / "s.yaml"),
            "--github-output",
        ]
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "source=" not in out


def test_cli_plan_github_output_accepts_valid_source(
    tmp_path, monkeypatch, capsys
) -> None:
    # Positive control for the unsafe-source cases: with chdir applied, a
    # valid source must actually reach the plan and emit source=dukascopy —
    # proving the rejections above come from the source check, not an
    # earlier --spec-out containment failure.
    monkeypatch.chdir(tmp_path)
    rc = bj.main(
        [
            "plan",
            "--input",
            _spec_json_with_source("dukascopy"),
            "--spec-out",
            str(tmp_path / "s.yaml"),
            "--github-output",
        ]
    )
    assert rc == 0
    assert "source=dukascopy" in capsys.readouterr().out


def test_fetch_plan_normalizes_source_to_store_spelling() -> None:
    spec, _ = bj.resolve_spec_input(_spec_json_with_source("Dukascopy"))
    assert bj.fetch_plan(spec, Path("s.yaml"))["source"] == "dukascopy"


def test_github_output_refuses_newline_in_any_value(tmp_path, monkeypatch, capsys) -> None:
    # Every value written to GITHUB_OUTPUT must be single-line: a newline in
    # any of them (here the materialized spec path) is an output injection.
    monkeypatch.chdir(tmp_path)
    weird = tmp_path / "job\nspec.yaml"
    rc = bj.main(
        [
            "plan",
            "--input",
            json.dumps(_VALID_SPEC),
            "--spec-out",
            str(weird),
            "--github-output",
        ]
    )
    assert rc == 1
    assert "spec=" not in capsys.readouterr().out


# ─── Strategies that read more than their bars ───────────────────────────────


def test_only_known_strategies_read_more_than_their_bars() -> None:
    refused = set()
    for entry in iter_strategy_entries(DEFAULT_STRATEGIES_DIR):
        try:
            bj.require_only_bars(entry.file_path)
        except JobSpecError:
            refused.add(entry.slug)
    # A strategy that lands here cannot run on Actions; see the function.
    assert refused == {"post_vix_dip_buy"}


def test_the_runner_refuses_such_a_strategy_before_it_fetches_data(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)  # the resolved spec is written to the working directory
    spec = json.dumps({**_VALID_SPEC, "strategy": "post_vix_dip_buy"})
    assert bj.main(["plan", "--input", spec]) == 1
    assert "data_requirements" in capsys.readouterr().err


@pytest.mark.parametrize(
    "source",
    [
        "from shared import ohlcv_store",
        "from shared.constants import DATA_DIR",
        "import shared",
        "from data_tools.auto_download import ensure_backtest_data",
        "import os",
        "from pathlib import Path",
        "import requests",
        "from . import helper",
        "import pandas as pd\nx = pd.read_parquet('x')",
        "from pandas import read_csv",
        "import numpy as np\nx = np.load('x')",
        "def f():\n    import sqlite3",
        "x = open('x')",
        "STRATEGY_META = {'data_requirements': {'vix': {'symbol': 'VIX'}}}",
        "STRATEGY_META = dict(name='x')",
        "x = (",
    ],
)
def test_reads_beyond_the_bars_are_refused(tmp_path, source) -> None:
    path = tmp_path / "strategy.py"
    path.write_text(source + "\n", encoding="utf-8")
    with pytest.raises(JobSpecError, match=r"strategy\.py"):
        bj.require_only_bars(path)


def test_working_on_the_bars_is_allowed(tmp_path) -> None:
    path = tmp_path / "strategy.py"
    path.write_text(
        "from __future__ import annotations\n"
        "import numpy as np\nimport pandas as pd\n"
        "from numpy.lib.stride_tricks import sliding_window_view\n"
        "from shared.indicators import presets\n"
        "STRATEGY_META = {'name': 'x', 'data_requirements': {}}\n"
        "def generate_signals(df, params):\n"
        "    open = df['open']\n    return open, df.open, df.loc[0]\n",
        encoding="utf-8",
    )
    bj.require_only_bars(path)
