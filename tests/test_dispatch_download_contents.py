"""End-to-end content check of a downloaded ``backtest-job-results`` artifact (#671).

The hand-written fixtures in ``tests/test_dispatch_backtest_job.py`` cannot
catch a drift between what ``run_jobs`` + ``sanitize_tree`` actually write
and what ``scripts/dispatch_backtest_job.py::_verify_downloaded_jobs``
accepts. This module builds the artifact the way ``backtest-job.yml`` does
-- a real ``run_jobs`` over a synthetic OHLCV store, then ``sanitize_tree``
on the output root -- feeds that tree to the verifier, and then corrupts one
field at a time: every cross-check between a job directory and its
``summary.json`` entry must fail closed, naming the directory and the field.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

from runner.job import JobSpec, JobSpecError, manifest_sha256, run_jobs
from scripts import dispatch_backtest_job as dj
from scripts.ci import sanitize_backtest_results as san
from shared import ohlcv_store

_REPO_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "backtest-job.yml"


def _ohlcv_frame(periods: int) -> pd.DataFrame:
    """Deterministic oscillating hourly closes: enough swings to trade."""
    closes: list[float] = []
    price = 100.0
    while len(closes) < periods:
        for step in (0.5, 0.0, -0.5, 0.0):
            for _ in range(25):
                price += step
                closes.append(price)
    closes = closes[:periods]
    timestamps = pd.date_range("2022-01-01", periods=len(closes), freq="1h", tz="UTC")
    spread = 0.02
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "bid_open": closes,
            "bid_high": [c + 0.25 for c in closes],
            "bid_low": [c - 0.25 for c in closes],
            "bid_close": closes,
            "bid_volume": [1000.0] * len(closes),
            "ask_open": [c + spread for c in closes],
            "ask_high": [c + 0.25 + spread for c in closes],
            "ask_low": [c - 0.25 + spread for c in closes],
            "ask_close": [c + spread for c in closes],
            "ask_volume": [1000.0] * len(closes),
        }
    )


def _spec(sha: str) -> JobSpec:
    return JobSpec.model_validate(
        {
            "version": 1,
            "strategy": "example_sma",
            "engine": "platform",
            "params": {"fast_length": 5, "slow_length": 20},
            "symbols": ["PARITY"],
            "timeframes": ["H1"],
            "range": {"from": "2022-01-01", "to": "2022-03-31"},
            "data": {"source": "testsrc", "manifest_sha": sha},
            "fills": "bid_ask",
            "fees": "zero",
            "slippage": "none",
            "risk_per_trade_pct": 0.01,
        }
    )


@pytest.fixture(scope="module")
def built_artifact(tmp_path_factory) -> tuple[Path, JobSpec]:
    """A real ``run_jobs`` + ``sanitize_tree`` tree, as the workflow uploads it."""
    base = tmp_path_factory.mktemp("dispatch-artifact")
    data_root = base / "data"
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY",
        "1h",
        _ohlcv_frame(1500),
        asset_class="equities",
    )
    spec = _spec(manifest_sha256(data_root, "testsrc"))
    out = base / "backtest-results"
    results = run_jobs([spec], out, data_dir=data_root)
    assert results[0].trade_count > 0, "fixture must produce trades"
    san.sanitize_tree(out)
    return out, spec


@pytest.fixture
def artifact(built_artifact, tmp_path) -> tuple[Path, JobSpec]:
    """A private, mutable copy of the module's built artifact tree."""
    source, spec = built_artifact
    root = tmp_path / "backtest-results"
    shutil.copytree(source, root)
    return root, spec


def _job_dir(root: Path) -> Path:
    (directory,) = (p for p in root.iterdir() if p.is_dir())
    return directory


def _rewrite_json(path: Path, mutate) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    mutate(payload)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _rewrite_summary_job(root: Path, mutate) -> None:
    _rewrite_json(root / "summary.json", lambda p: mutate(p["jobs"][0]))


def test_real_sanitized_artifact_passes_the_verifier(artifact) -> None:
    root, spec = artifact
    dj._verify_downloaded_jobs(root, spec)


def test_real_artifact_copy_through_download_lands_in_out(
    artifact, tmp_path, monkeypatch
) -> None:
    # The whole _download path (extract -> find root -> verify -> copy) on
    # the real tree, laid out the way gh extracts the workflow's upload.
    root, spec = artifact

    def fake_gh(args: list[str]) -> str:
        target = Path(args[args.index("--dir") + 1])
        shutil.copytree(root, target, dirs_exist_ok=True)
        return ""

    monkeypatch.setattr(dj, "_gh", fake_gh)
    out = tmp_path / "out"
    assert dj._download(1, out, "", spec) == out
    assert (out / "summary.json").is_file()
    assert _job_dir(out).joinpath("trades.parquet").is_file()


def test_workflow_uploads_the_root_the_job_and_sanitizer_write() -> None:
    # The artifact root the verifier sees IS the workflow's upload path;
    # pin that the run step's --out, the sanitize argument and the
    # upload-artifact ``path`` are one and the same directory name.
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    steps = [step for job in workflow["jobs"].values() for step in job["steps"]]
    upload = next(
        s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert upload["with"]["name"] == dj.ARTIFACT_NAME
    assert upload["with"]["path"] == "backtest-results"
    run_step = next(s for s in steps if s.get("name") == "Run job spec")
    assert "--out backtest-results" in run_step["run"]
    sanitize_step = next(
        s for s in steps if s.get("name") == "Sanitize results for public upload"
    )
    assert sanitize_step["run"].split()[-1] == "backtest-results"


def test_upload_root_resolves_in_both_extraction_layouts(artifact, tmp_path) -> None:
    # upload-artifact of ``path: backtest-results`` stores the directory's
    # contents at the artifact root; a wrapper directory (older/other
    # extraction) must resolve to the same root.
    root, spec = artifact
    flat = tmp_path / "flat"
    shutil.copytree(root, flat)
    assert dj._find_result_root(flat) == flat
    dj._verify_downloaded_jobs(flat, spec)

    wrapped = tmp_path / "wrapped"
    shutil.copytree(root, wrapped / "backtest-results")
    resolved = dj._find_result_root(wrapped)
    assert resolved == wrapped / "backtest-results"
    dj._verify_downloaded_jobs(resolved, spec)


def test_summary_stats_are_comparable_with_stats_json_after_sanitize(artifact) -> None:
    # sanitize_backtest_results filters stats.json (timeframe from the
    # sibling job.json) and the summary entry (the entry's own timeframe)
    # with the SAME _sanitize_stats; the verifier compares the whole dicts.
    root = artifact[0]
    stats = json.loads((_job_dir(root) / "stats.json").read_text(encoding="utf-8"))
    entry = json.loads((root / "summary.json").read_text(encoding="utf-8"))["jobs"][0]
    assert entry["stats"] == stats
    assert stats["daily_returns"], "intraday spec keeps daily_returns in both copies"


# --- corruption: each one field, each must fail closed naming dir + field ---


def _bump_summary_stat(job: dict) -> None:
    job["stats"]["total_trades"] = job["stats"].get("total_trades", 0) + 999


def _bump_stats_json(payload: dict) -> None:
    payload["total_trades"] = payload.get("total_trades", 0) + 999


def _drop_summary_stats(job: dict) -> None:
    del job["stats"]


def _drop_summary_stat_key(job: dict) -> None:
    job["stats"].pop(next(iter(job["stats"])))


def test_summary_stats_mismatch_is_refused(artifact) -> None:
    root, spec = artifact
    _rewrite_summary_job(root, _bump_summary_stat)
    with pytest.raises(JobSpecError) as excinfo:
        dj._verify_downloaded_jobs(root, spec)
    message = str(excinfo.value)
    assert _job_dir(root).name in message
    assert "stats" in message


def test_stats_json_mismatch_is_refused(artifact) -> None:
    root, spec = artifact
    _rewrite_json(_job_dir(root) / "stats.json", _bump_stats_json)
    with pytest.raises(JobSpecError) as excinfo:
        dj._verify_downloaded_jobs(root, spec)
    message = str(excinfo.value)
    assert _job_dir(root).name in message
    assert "stats" in message


def test_summary_entry_without_stats_is_refused(artifact) -> None:
    root, spec = artifact
    _rewrite_summary_job(root, _drop_summary_stats)
    with pytest.raises(JobSpecError, match="stats"):
        dj._verify_downloaded_jobs(root, spec)


def test_stats_key_missing_from_one_copy_is_refused(artifact) -> None:
    root, spec = artifact
    _rewrite_summary_job(root, _drop_summary_stat_key)
    with pytest.raises(JobSpecError, match="stats"):
        dj._verify_downloaded_jobs(root, spec)


def test_trade_count_mismatch_is_refused(artifact) -> None:
    root, spec = artifact
    _rewrite_summary_job(root, lambda job: job.update(trade_count=job["trade_count"] + 1))
    with pytest.raises(JobSpecError) as excinfo:
        dj._verify_downloaded_jobs(root, spec)
    message = str(excinfo.value)
    assert _job_dir(root).name in message
    assert "trade_count" in message


@pytest.mark.parametrize("bad", [None, "7", 7.0, True, -1])
def test_non_integer_trade_count_is_refused(artifact, bad) -> None:
    root, spec = artifact
    _rewrite_summary_job(root, lambda job: job.update(trade_count=bad))
    with pytest.raises(JobSpecError, match="trade_count"):
        dj._verify_downloaded_jobs(root, spec)


def test_truncated_trades_parquet_is_refused(artifact) -> None:
    root, spec = artifact
    trades = _job_dir(root) / "trades.parquet"
    frame = pd.read_parquet(trades)
    assert len(frame) > 1
    frame.iloc[:-1].to_parquet(trades)
    with pytest.raises(JobSpecError) as excinfo:
        dj._verify_downloaded_jobs(root, spec)
    message = str(excinfo.value)
    assert _job_dir(root).name in message
    assert "trade_count" in message


def test_unreadable_trades_parquet_is_refused(artifact) -> None:
    root, spec = artifact
    (_job_dir(root) / "trades.parquet").write_bytes(b"PAR1")
    with pytest.raises(JobSpecError) as excinfo:
        dj._verify_downloaded_jobs(root, spec)
    message = str(excinfo.value)
    assert _job_dir(root).name in message
    assert "trades.parquet" in message


def test_trades_parquet_with_corrupt_data_pages_is_refused(artifact) -> None:
    """#707 verify nit: the footer still counts the rows, but the data pages
    are damaged. The row count alone would pass, so the file is read in full."""
    root, spec = artifact
    trades = _job_dir(root) / "trades.parquet"
    raw = bytearray(trades.read_bytes())
    footer_len = int.from_bytes(raw[-8:-4], "little")
    data_end = len(raw) - 8 - footer_len
    assert data_end > 4
    raw[4:data_end] = b"\xff" * (data_end - 4)
    trades.write_bytes(bytes(raw))
    assert pq.ParquetFile(trades).metadata.num_rows > 0
    with pytest.raises(JobSpecError) as excinfo:
        dj._verify_downloaded_jobs(root, spec)
    message = str(excinfo.value)
    assert _job_dir(root).name in message
    assert "trades.parquet" in message


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("strategy", "other_strategy"),
        ("symbol", "OTHER"),
        ("timeframe", "M5"),
    ],
)
def test_summary_identity_disagreeing_with_job_json_is_refused(
    artifact, field, value
) -> None:
    root, spec = artifact
    _rewrite_summary_job(root, lambda job: job.update({field: value}))
    with pytest.raises(JobSpecError) as excinfo:
        dj._verify_downloaded_jobs(root, spec)
    message = str(excinfo.value)
    assert _job_dir(root).name in message
    assert field in message


def test_summary_entry_missing_identity_field_is_refused(artifact) -> None:
    root, spec = artifact
    _rewrite_summary_job(root, lambda job: job.pop("symbol"))
    with pytest.raises(JobSpecError, match="symbol"):
        dj._verify_downloaded_jobs(root, spec)


def test_duplicate_summary_entry_for_one_directory_is_refused(artifact) -> None:
    root, spec = artifact
    _rewrite_json(
        root / "summary.json", lambda p: p["jobs"].append(dict(p["jobs"][0]))
    )
    with pytest.raises(JobSpecError, match="more than once"):
        dj._verify_downloaded_jobs(root, spec)


@pytest.mark.parametrize(
    ("mutate", "field"),
    [
        (lambda p: p["stats"].update(total_pnl=1.0), "stats"),
        (lambda p: p.pop("stats"), "stats"),
        (lambda p: p["trades"].pop(), "trades"),
        (lambda p: p.pop("trades"), "trades"),
    ],
)
def test_result_json_contradicting_the_verified_files_is_refused(
    artifact, mutate, field
) -> None:
    # The grid collection publishes the stats and trades of this file (#651).
    root, spec = artifact
    _rewrite_json(_job_dir(root) / "result.json", mutate)
    with pytest.raises(JobSpecError, match=rf"result\.json.*{field}"):
        dj._verify_downloaded_jobs(root, spec)


def test_non_finite_stats_compare_equal_when_identical(artifact) -> None:
    # NaN != NaN under ==; the comparison must still accept two copies that
    # both carry the same non-finite value (json.dumps writes NaN as-is).
    root, spec = artifact
    directory = _job_dir(root)
    _rewrite_json(directory / "stats.json", lambda p: p.update(sharpe=float("nan")))
    _rewrite_json(directory / "result.json", lambda p: p["stats"].update(sharpe=float("nan")))
    _rewrite_summary_job(root, lambda job: job["stats"].update(sharpe=float("nan")))
    dj._verify_downloaded_jobs(root, spec)
