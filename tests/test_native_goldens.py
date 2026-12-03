"""Offline contract tests for the native strategy goldens (#479).

The dataset-backed comparison lives in ``tests/strategies/test_native_goldens.py``;
this module pins the on-disk schema, the single-job ``runner.job`` contract and
the CI fetch requirements so a malformed golden fails without market data.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from runner.job import JobSpec
from scripts import generate_native_goldens as gen
from scripts.ci import native_golden_requirements as requirements

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_STRATEGIES = {
    "custom_swings_supertrend",
    "pine_superosc_vumanchu",
    "qg_30min_es_breakout_strategy",
    "gold_momentum",
    "intraday_volatility_breakout",
}


def _goldens() -> list[Path]:
    return gen.discover_goldens(ROOT)


def test_discover_goldens_finds_the_integrated_set() -> None:
    paths = _goldens()
    assert {path.parent.parent.name for path in paths} == EXPECTED_STRATEGIES
    assert all(path.name == "native_golden.json" for path in paths)


def test_every_golden_is_well_formed() -> None:
    for path in _goldens():
        golden = gen.load_golden(path)
        assert golden["strategy"] == path.parent.parent.name
        assert golden["job"]["strategy"] == golden["strategy"]
        assert isinstance(golden["expected"]["trades"], list)
        assert isinstance(golden["expected"]["stats"], dict)


def test_golden_job_payload_validates_as_single_job_spec() -> None:
    manifest_sha = "0" * 64
    for path in _goldens():
        golden = gen.load_golden(path)
        payload = gen.job_payload_for_golden(golden, manifest_sha)
        spec = JobSpec.model_validate(payload)
        assert spec.is_single_job
        assert spec.data.manifest_sha == manifest_sha
        assert spec.symbols == [golden["slice"]["symbol"]]
        assert spec.timeframes == [golden["slice"]["timeframe"]]
        assert spec.range.start.isoformat() == golden["slice"]["start"]
        assert spec.range.end.isoformat() == golden["slice"]["end"]


def test_golden_rejects_a_pinned_manifest_sha(tmp_path: Path) -> None:
    source = _goldens()[0]
    payload = json.loads(source.read_text(encoding="utf-8"))
    payload["job"]["data"]["manifest_sha"] = "0" * 64
    with pytest.raises(ValueError, match="manifest_sha must stay unpinned"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_slice_job_mismatch(tmp_path: Path) -> None:
    source = _goldens()[0]
    payload = json.loads(source.read_text(encoding="utf-8"))
    payload["slice"]["symbol"] = "EURUSD"
    with pytest.raises(ValueError, match=r"slice\.symbol must equal"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_ci_requirements_cover_exactly_the_golden_slices() -> None:
    req = requirements.requirements(ROOT)
    assert req == {"symbols": ["EURUSD", "XAUUSD"], "timeframes": ["1h"]}
