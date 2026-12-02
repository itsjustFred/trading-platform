"""Tests for the backtest job spec and ``run_job`` entry point (#487)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

import runner.job as rjob
from runner.job import (
    JobSpec,
    JobSpecError,
    ManifestMismatchError,
    expand_jobs,
    load_spec,
    manifest_sha256,
    run_job,
    run_jobs,
    verify_manifest_pin,
)
from shared import ohlcv_store


def _deterministic_ohlcv(periods: int = 1500) -> pd.DataFrame:
    """Oscillating closes -> repeated SMA crossovers (same shape as the
    engine-contract fixture, sized for an hourly job-spec run)."""
    closes: list[float] = []
    price = 100.0
    for _ in range(max(1, periods // 80)):
        for _ in range(30):
            price += 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
        for _ in range(30):
            price -= 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
    closes = closes[:periods]
    timestamps = pd.date_range("2024-01-01", periods=periods, freq="1h", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes,
            "high": [c + 0.25 for c in closes],
            "low": [c - 0.25 for c in closes],
            "close": closes,
            "volume": [1000.0] * periods,
        }
    )


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, str]:
    """A tiny synthetic OHLCV store under tmp_path; returns (data_root, sha)."""
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1h",
        _deterministic_ohlcv(),
        asset_class="equities",
    )
    return tmp_path, manifest_sha256(tmp_path, "testsrc")


def _spec_payload(sha: str, **overrides) -> dict:
    payload = {
        "version": 1,
        "strategy": "example_sma",
        "engine": "platform",
        "params": {"fast_length": 5, "slow_length": 20},
        "symbols": ["PARITY"],
        "timeframes": ["H1"],
        "range": {"from": "2024-01-01", "to": "2024-12-31"},
        "data": {"source": "testsrc", "manifest_sha": sha},
        "fills": "bid_ask",
        "fees": "zero",
        "slippage": "none",
        "risk_per_trade_pct": 0.01,
    }
    payload.update(overrides)
    return payload


def _spec(sha: str, **overrides) -> JobSpec:
    return JobSpec.model_validate(_spec_payload(sha, **overrides))


# ─── Spec validation ─────────────────────────────────────────────────────────


def test_valid_spec_normalizes_symbols_and_timeframes(store):
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["parity"],
        timeframes=["M15", "h1", "H1"],
    )
    # File-token and alias spellings resolve to the execution vocabulary;
    # duplicates collapse.
    assert spec.symbols == ["PARITY"]
    assert spec.timeframes == ["15m", "1h"]
    assert spec.is_single_job is False
    assert spec.range.start.isoformat() == "2024-01-01"
    assert spec.range.end.isoformat() == "2024-12-31"


def test_single_job_spec_flag(store):
    _data_root, sha = store
    spec = _spec(sha)
    assert spec.is_single_job is True
    assert len(expand_jobs(spec)) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": 2},
        {"engine": "vectorbt"},
        {"fills": "mid"},
        {"timeframes": ["MN1"]},  # store-only monthly: not executable
        {"timeframes": ["bogus"]},
        {"symbols": []},
        {"symbols": ["BAD/SYMBOL"]},
        {"params": [1, 2]},
        {"params": "fast=5"},
        {"fees": "lots"},
        {"fees": {"bogus": 1.0}},
        {"fees": {}},
        {"fees": {"rate": -0.1}},
        {"fees": {"rate": True}},
        {"slippage": "none", "slippage_bps": 5.0},
        {"slippage": "auto", "slippage_bps": 5.0},
        {"unexpected_key": True},
    ],
)
def test_bad_specs_rejected(store, overrides):
    _data_root, sha = store
    payload = _spec_payload(sha, **overrides)
    # data.manifest_sha must stay a valid digest so each case fails on ITS
    # own field, not on an earlier validation error.
    with pytest.raises(ValidationError):
        JobSpec.model_validate(payload)


def test_missing_required_fields_rejected(store):
    _data_root, sha = store
    payload = _spec_payload(sha)
    del payload["version"]
    with pytest.raises(ValidationError):
        JobSpec.model_validate(payload)
    payload = _spec_payload(sha)
    del payload["data"]
    with pytest.raises(ValidationError):
        JobSpec.model_validate(payload)


def test_range_order_validated(store):
    _data_root, sha = store
    payload = _spec_payload(
        sha, range={"from": "2024-12-31", "to": "2024-01-01"}
    )
    with pytest.raises(ValidationError, match="must not be after"):
        JobSpec.model_validate(payload)


def test_manifest_sha_must_be_hex_digest(store):
    _data_root, _sha = store
    payload = _spec_payload("not-a-hash")
    with pytest.raises(ValidationError, match="manifest_sha"):
        JobSpec.model_validate(payload)


def test_fees_mapping_accepted(store):
    _data_root, sha = store
    spec = _spec(sha, fees={"rate": 0.0005, "flat_per_trade": 1.0})
    assert spec.fees == {"rate": 0.0005, "flat_per_trade": 1.0}


def test_load_spec_yaml_and_json(store, tmp_path):
    _data_root, sha = store
    yaml_path = tmp_path / "job.yaml"
    yaml_path.write_text(yaml.safe_dump(_spec_payload(sha)), encoding="utf-8")
    spec = load_spec(yaml_path)
    assert spec.strategy == "example_sma"

    json_path = tmp_path / "job.json"
    json_path.write_text(json.dumps(_spec_payload(sha)), encoding="utf-8")
    assert load_spec(json_path).data.source == "testsrc"


def test_load_spec_rejects_garbage(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(JobSpecError):
        load_spec(bad)
    bad.write_text("strategy: [unclosed\n", encoding="utf-8")
    with pytest.raises(JobSpecError):
        load_spec(bad)


# ─── Expansion ───────────────────────────────────────────────────────────────


def test_expand_jobs_matrix_order_and_single_fields(store):
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["AAA", "BBB"],
        timeframes=["M15", "H1"],
        params=[{"p": 1}, {"p": 2}],
    )
    jobs = expand_jobs(spec)
    assert len(jobs) == 8
    # params outermost, then symbol, then timeframe
    assert [(j.params, j.symbols[0], j.timeframes[0]) for j in jobs[:4]] == [
        ({"p": 1}, "AAA", "15m"),
        ({"p": 1}, "AAA", "1h"),
        ({"p": 1}, "BBB", "15m"),
        ({"p": 1}, "BBB", "1h"),
    ]
    assert jobs[4].params == {"p": 2}
    for job in jobs:
        assert len(job.symbols) == 1
        assert len(job.timeframes) == 1
        assert isinstance(job.params, dict)


def test_expand_jobs_dedupes_identical_combinations(store):
    _data_root, sha = store
    spec = _spec(
        sha,
        symbols=["AAA", "aaa"],
        timeframes=["H1", "1h"],
        params=[{"p": 1}, {"p": 1}],
    )
    jobs = expand_jobs(spec)
    assert len(jobs) == 1
    assert jobs[0].symbols == ["AAA"]
    assert jobs[0].timeframes == ["1h"]


def test_run_job_rejects_multi_job_spec(store, tmp_path):
    _data_root, sha = store
    spec = _spec(sha, symbols=["AAA", "BBB"])
    with pytest.raises(JobSpecError, match="exactly one job"):
        run_job(spec, tmp_path / "out", data_dir=_data_root)
    assert not (tmp_path / "out").exists()


# ─── Manifest pinning ────────────────────────────────────────────────────────


def test_manifest_sha256_and_verify(store):
    data_root, sha = store
    manifest = ohlcv_store.manifest_path(data_root, "testsrc")
    assert sha == hashlib.sha256(manifest.read_bytes()).hexdigest()
    verify_manifest_pin(data_root, "testsrc", sha)  # no raise


def test_manifest_mismatch_fails_loudly(store):
    data_root, _sha = store
    # Rewrite the manifest with an extra declared symbol: same file, new hash.
    manifest = ohlcv_store.read_manifest(data_root, "testsrc")
    manifest["FAKE"] = {"files": {}}
    ohlcv_store.write_manifest(data_root, "testsrc", manifest)
    with pytest.raises(ManifestMismatchError, match="manifest mismatch"):
        verify_manifest_pin(data_root, "testsrc", _sha)


def test_run_job_manifest_mismatch_before_engine(store, tmp_path):
    data_root, _sha = store
    spec = _spec("0" * 64)
    out = tmp_path / "out"
    with pytest.raises(ManifestMismatchError):
        run_job(spec, out, data_dir=data_root)
    assert not out.exists()


def test_run_job_missing_dataset_under_pinned_source(store, tmp_path):
    data_root, sha = store
    spec = _spec(sha, symbols=["NOTTHERE"])
    with pytest.raises(JobSpecError, match=r"no .* dataset"):
        run_job(spec, tmp_path / "out", data_dir=data_root)


# ─── Engine gate ─────────────────────────────────────────────────────────────


def test_run_job_mt5_raises_not_implemented(store, tmp_path):
    _data_root, sha = store
    spec = _spec(sha, engine="mt5")
    with pytest.raises(NotImplementedError, match="#477"):
        run_job(spec, tmp_path / "out", data_dir=_data_root)


# ─── End-to-end ──────────────────────────────────────────────────────────────


def test_run_job_end_to_end_writes_contract_outputs(store, tmp_path):
    data_root, sha = store
    spec = _spec(sha)
    result = run_job(spec, tmp_path / "out", data_dir=data_root)

    assert result.trade_count > 0
    for path in (
        result.trades_path,
        result.stats_path,
        result.result_path,
        result.spec_path,
    ):
        assert path.is_file(), path

    frame = pd.read_parquet(result.trades_path)
    assert len(frame) == result.trade_count
    for column in (
        "trade_id",
        "symbol",
        "direction",
        "entry_time",
        "entry_price",
        "quantity",
        "exit_time",
        "exit_price",
        "pnl",
    ):
        assert column in frame.columns
    assert set(frame["direction"]) <= {"LONG", "SHORT"}
    assert frame["entry_time"].dt.tz is not None

    stats = json.loads(result.stats_path.read_text(encoding="utf-8"))
    for key in ("total_trades", "win_rate", "profit_factor", "sharpe_ratio"):
        assert key in stats
    assert stats["total_trades"] == result.trade_count

    job_doc = json.loads(result.spec_path.read_text(encoding="utf-8"))
    assert job_doc["data"]["manifest_sha"] == sha
    assert job_doc["fills"] == "bid_ask"
    assert job_doc["engine"] == "platform"

    full = json.loads(result.result_path.read_text(encoding="utf-8"))
    assert full["meta"]["data"]["job_spec"]["data"]["source"] == "testsrc"
    assert full["stats"]["total_trades"] == result.trade_count


def test_run_jobs_writes_summary_and_runs_matrix(store, tmp_path):
    data_root, sha = store
    spec = _spec(
        sha,
        timeframes=["H1"],
        params=[{"fast_length": 5, "slow_length": 20}],
    )
    results = run_jobs([spec], tmp_path / "out", data_dir=data_root)
    assert len(results) == 1
    summary = json.loads(
        (tmp_path / "out" / "summary.json").read_text(encoding="utf-8")
    )
    assert len(summary["jobs"]) == 1
    assert summary["jobs"][0]["trade_count"] == results[0].trade_count


def test_cli_manifest_sha_and_expand(store, tmp_path, capsys):
    data_root, sha = store
    spec_path = tmp_path / "job.yaml"
    spec_path.write_text(yaml.safe_dump(_spec_payload(sha)), encoding="utf-8")

    assert (
        rjob.main(
            ["manifest-sha", "--source", "testsrc", "--data-dir", str(data_root)]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == sha

    assert rjob.main(["expand", "--spec", str(spec_path)]) == 0
    jobs = json.loads(capsys.readouterr().out)
    assert len(jobs) == 1
    assert jobs[0]["data"]["manifest_sha"] == sha


def test_cli_run_end_to_end(store, tmp_path, capsys):
    data_root, sha = store
    spec_path = tmp_path / "job.yaml"
    spec_path.write_text(yaml.safe_dump(_spec_payload(sha)), encoding="utf-8")
    out = tmp_path / "cli-out"
    assert (
        rjob.main(
            [
                "run",
                "--spec",
                str(spec_path),
                "--out",
                str(out),
                "--data-dir",
                str(data_root),
            ]
        )
        == 0
    )
    printed = json.loads(capsys.readouterr().out)
    assert printed[0]["trades"] > 0
    assert (out / "summary.json").is_file()
