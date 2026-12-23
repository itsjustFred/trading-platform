"""Unit tests for ``scripts/ci/fetch_ohlcv.py`` — the R2 sync selection (#474).

Offline only: ``fetch_plan`` is pure data (which remote prefix, which
include patterns, which local layout), so the "syncs only the requested
files" contract is pinned without AWS credentials or network. The download
itself is exercised by actionlint and the real CI run on the PR.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts.ci import fetch_ohlcv


def test_fetch_plan_manifest_and_includes():
    plan = fetch_ohlcv.fetch_plan("dukascopy", ["XAUUSD"], ["1h"])
    assert plan.source == "dukascopy"
    assert plan.manifest_key == "dukascopy/manifest.json"
    assert len(plan.syncs) == 1
    sync = plan.syncs[0]
    assert sync.symbol == "XAUUSD"
    assert sync.token == "H1"
    assert sync.includes == ("XAUUSD_H1.parquet", "XAUUSD_H1_*.parquet")


def test_fetch_plan_maps_platform_timeframes_to_file_tokens():
    syncs = fetch_ohlcv.fetch_plan(
        "dukascopy", ["EURUSD"], ["1m", "30m", "4h", "1d", "1w", "tick", "s1", "mn1"]
    ).syncs
    assert [s.token for s in syncs] == [
        "M1", "M30", "H4", "D1", "W1", "TICK", "S1", "MN1"
    ]


def test_fetch_plan_never_crosses_timeframe_tokens():
    """``M1`` must not pull ``M15``/``M5`` files through a prefix glob."""
    (sync,) = fetch_ohlcv.fetch_plan("dukascopy", ["EURUSD"], ["1m"]).syncs
    for pattern in sync.includes:
        assert "M15" not in pattern, f"{pattern!r} can match M15 files"
        assert "M5" not in pattern, f"{pattern!r} can match M5 files"
    assert sync.includes == ("EURUSD_M1.parquet", "EURUSD_M1_*.parquet")


def test_fetch_plan_dedupes_and_uppercases():
    syncs = fetch_ohlcv.fetch_plan(
        "dukascopy", ["xauusd", "XAUUSD", " eurusd "], ["1h"]
    ).syncs
    assert sorted(s.symbol for s in syncs) == ["EURUSD", "XAUUSD"]


def test_fetch_plan_is_the_cartesian_product():
    syncs = fetch_ohlcv.fetch_plan(
        "dukascopy", ["EURUSD", "XAUUSD"], ["1h", "1d"]
    ).syncs
    assert {(s.symbol, s.token) for s in syncs} == {
        ("EURUSD", "H1"),
        ("EURUSD", "D1"),
        ("XAUUSD", "H1"),
        ("XAUUSD", "D1"),
    }


def test_fetch_plan_rejects_bad_input():
    with pytest.raises(ValueError, match="Invalid OHLCV symbol"):
        fetch_ohlcv.fetch_plan("dukascopy", ["../escape"], ["1h"])
    with pytest.raises(ValueError):
        fetch_ohlcv.fetch_plan("dukascopy", ["XAUUSD"], ["7h"])
    with pytest.raises(ValueError, match="at least one"):
        fetch_ohlcv._split_csv(" , ", what="symbols")


def test_fetch_plan_pairs_emits_exact_pairs_no_cross_product():
    """Explicit pairs must not degenerate into a symbols x timeframes
    product: ``XAUUSD:1h`` + ``EURUSD:1d`` is two syncs, not four (#563)."""
    plan = fetch_ohlcv.fetch_plan_pairs(
        "dukascopy", [("XAUUSD", "1h"), ("EURUSD", "1d")]
    )
    assert {(s.symbol, s.token) for s in plan.syncs} == {
        ("XAUUSD", "H1"),
        ("EURUSD", "D1"),
    }
    assert plan.manifest_key == "dukascopy/manifest.json"


def test_fetch_plan_pairs_dedupes_and_normalizes():
    plan = fetch_ohlcv.fetch_plan_pairs(
        "dukascopy",
        [("xauusd", "1h"), ("XAUUSD", "1h"), (" XAUUSD ", " 1H ")],
    )
    assert len(plan.syncs) == 1
    assert plan.syncs[0].symbol == "XAUUSD"
    assert plan.syncs[0].token == "H1"


def test_fetch_plan_pairs_rejects_bad_input():
    with pytest.raises(ValueError, match="at least one"):
        fetch_ohlcv.fetch_plan_pairs("dukascopy", [])
    with pytest.raises(ValueError):
        fetch_ohlcv.fetch_plan_pairs("dukascopy", [("../escape", "1h")])
    with pytest.raises(ValueError):
        fetch_ohlcv.fetch_plan_pairs("dukascopy", [("XAUUSD", "7h")])


def test_parse_pairs_validates_symbol_timeframe_shape():
    assert fetch_ohlcv._parse_pairs("XAUUSD:1h,eurusd:1d") == [
        ("XAUUSD", "1h"),
        ("eurusd", "1d"),
    ]
    for bad in ("XAUUSD", "XAUUSD:", ":1h", "XAUUSD:1h:extra"):
        with pytest.raises(ValueError, match="Invalid OHLCV pair"):
            fetch_ohlcv._parse_pairs(bad)


def test_main_pairs_dry_run_prints_the_plan(capsys):
    rc = fetch_ohlcv.main(
        [
            "--dest",
            ".cache/ohlcv",
            "--pairs",
            "XAUUSD:1h EURUSD:1d",
            "--dry-run",
        ]
    )
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert {(s["symbol"], s["token"]) for s in plan["syncs"]} == {
        ("XAUUSD", "H1"),
        ("EURUSD", "D1"),
    }


def test_main_rejects_mixed_or_missing_selection(capsys):
    rc = fetch_ohlcv.main(
        [
            "--dest",
            ".cache/ohlcv",
            "--pairs",
            "XAUUSD:1h",
            "--symbols",
            "EURUSD",
            "--dry-run",
        ]
    )
    assert rc == 2
    assert "cannot be combined" in capsys.readouterr().err
    rc = fetch_ohlcv.main(["--dest", ".cache/ohlcv", "--dry-run"])
    assert rc == 2
    assert "--pairs" in capsys.readouterr().err
    # --symbols and --timeframes are a pair: either one alone is rejected.
    for extra in (
        ["--symbols", "XAUUSD"],
        ["--timeframes", "1h"],
    ):
        rc = fetch_ohlcv.main(
            ["--dest", ".cache/ohlcv", "--dry-run", *extra]
        )
        assert rc == 2
        assert "both --symbols and --timeframes" in capsys.readouterr().err


def test_expected_files_selects_base_and_segments_only(tmp_path):
    sync = fetch_ohlcv.SymbolSync(
        symbol="EURUSD", token="TICK", includes=("x", "y")
    )
    for name in (
        "EURUSD_TICK.parquet",
        "EURUSD_TICK_2026_01.parquet",
        "EURUSD_TICK_2026_02.parquet",
        "EURUSD_M1.parquet",  # different token: never selected
        "notes.txt",
    ):
        (tmp_path / name).write_text("x")
    names = {p.name for p in fetch_ohlcv._expected_files(sync, tmp_path)}
    assert names == {
        "EURUSD_TICK.parquet",
        "EURUSD_TICK_2026_01.parquet",
        "EURUSD_TICK_2026_02.parquet",
    }


def test_dry_run_prints_the_plan_without_io(capsys):
    rc = fetch_ohlcv.main(
        [
            "--dest",
            ".cache/ohlcv",
            "--symbols",
            "XAUUSD",
            "--timeframes",
            "1h",
            "--dry-run",
        ]
    )
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["manifest_key"] == "dukascopy/manifest.json"
    assert plan["syncs"] == [
        {
            "symbol": "XAUUSD",
            "token": "H1",
            "includes": ["XAUUSD_H1.parquet", "XAUUSD_H1_*.parquet"],
        }
    ]


def _record_aws(calls: list, *, sync_writes: bool, manifest_writes: bool):
    """Fake ``_run_aws``: records argv heads, optionally materialises files."""

    def _run(args, *, env, endpoint):
        calls.append(tuple(args[:2]))
        if args[1] == "sync" and sync_writes:
            Path(args[3], "XAUUSD_H1.parquet").write_text("x")
        if args[1] == "cp" and manifest_writes:
            Path(args[3]).write_text("{}")
            os.utime(args[3], (1_780_000_000, 1_780_000_000))

    return _run


def _fetch_kwargs(dest) -> dict:
    return {
        "dest": dest,
        "plan": fetch_ohlcv.fetch_plan("DUKASCOPY", ["XAUUSD"], ["1h"]),
        "bucket": "tp-ohlcv",
        "endpoint": "https://r2.example",
        "env": {},
    }


def test_fetch_reads_the_manifest_before_and_after_the_files(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        fetch_ohlcv, "_run_aws", _record_aws(calls, sync_writes=True,
                                          manifest_writes=True)
    )
    root = fetch_ohlcv.fetch(**_fetch_kwargs(tmp_path))
    assert root == tmp_path.resolve()
    assert calls == [("s3", "cp"), ("s3", "sync"), ("s3", "cp")]
    src_dir = tmp_path / "ohlcv" / "dukascopy"
    assert (src_dir / "manifest.json").is_file()
    assert (src_dir / "XAUUSD" / "XAUUSD_H1.parquet").is_file()


def test_fetch_raises_when_sync_produces_no_files(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        fetch_ohlcv, "_run_aws", _record_aws(calls, sync_writes=False,
                                          manifest_writes=True)
    )
    kwargs = _fetch_kwargs(tmp_path)
    with pytest.raises(RuntimeError, match="produced no files"):
        fetch_ohlcv.fetch(**kwargs)
    # No manifest is left behind when a sync came back empty.
    assert calls == [("s3", "cp"), ("s3", "sync")]
    assert not (tmp_path / "ohlcv" / "dukascopy" / "manifest.json").exists()


def test_fetch_raises_when_manifest_download_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        fetch_ohlcv, "_run_aws", _record_aws([], sync_writes=True,
                                          manifest_writes=False)
    )
    kwargs = _fetch_kwargs(tmp_path)
    with pytest.raises(RuntimeError, match="manifest download missing"):
        fetch_ohlcv.fetch(**kwargs)


def test_aws_env_maps_credentials_and_checksum_relaxations(monkeypatch):
    """R2 needs both checksum relaxations; without them aws-cli v2 fails
    against Cloudflare R2 (#546 mutation survivor)."""
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("R2_ENDPOINT", "https://r2.example")
    env = fetch_ohlcv._aws_env()
    assert env["AWS_ACCESS_KEY_ID"] == "ak"
    assert env["AWS_SECRET_ACCESS_KEY"] == "sk"
    assert env["AWS_DEFAULT_REGION"] == "auto"
    assert env["AWS_REQUEST_CHECKSUM_CALCULATION"] == "when_required"
    assert env["AWS_RESPONSE_CHECKSUM_VALIDATION"] == "when_required"


@pytest.mark.parametrize(
    "missing",
    ["R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT"],
)
def test_aws_env_rejects_missing_r2_configuration(monkeypatch, missing):
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setenv("R2_ENDPOINT", "https://r2.example")
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match="Missing R2 configuration"):
        fetch_ohlcv._aws_env()


def test_main_returns_2_without_aws_cli(monkeypatch, capsys):
    monkeypatch.setattr(fetch_ohlcv.shutil, "which", lambda _name: None)
    rc = fetch_ohlcv.main(
        ["--dest", ".cache/ohlcv", "--symbols", "XAUUSD",
         "--timeframes", "1h"]
    )
    assert rc == 2
    assert "aws CLI not found" in capsys.readouterr().err
