"""Offline contract tests for the native strategy goldens (#479).

The dataset-backed comparison lives in ``tests/strategies/test_native_goldens.py``;
this module pins the on-disk schema, the single-job ``runner.job`` contract and
the CI fetch requirements so a malformed golden fails without market data.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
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


def test_golden_regenerated_block_is_validated(tmp_path: Path) -> None:
    source = _goldens()[0]
    payload = json.loads(source.read_text(encoding="utf-8"))
    payload["regenerated"] = {"reason": "engine fix moved exits", "date": "2026-01-01"}
    assert gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload["regenerated"] = {"reason": "  ", "date": "2026-01-01"}
    with pytest.raises(ValueError, match=r"regenerated\.reason"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload["regenerated"] = {"reason": "why", "date": ""}
    with pytest.raises(ValueError, match=r"regenerated\.date"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def _fake_golden_payload() -> dict:
    return {
        "version": 1,
        "strategy": "fake_strategy",
        "job": {
            "version": 1,
            "engine": "platform",
            "strategy": "fake_strategy",
            "params": {},
            "symbols": ["XAUUSD"],
            "timeframes": ["1h"],
            "range": {"from": "2025-01-01", "to": "2025-03-31"},
            "data": {"source": "dukascopy"},
        },
        "slice": {
            "source": "dukascopy",
            "symbol": "XAUUSD",
            "timeframe": "1h",
            "start": "2025-01-01",
            "end": "2025-03-31",
            "sha256": "0" * 64,
        },
        "expected": {"trades": [], "stats": {}},
    }


def _stage_fake_golden(tmp_path: Path) -> Path:
    path = (
        tmp_path
        / "strategies"
        / "fake_strategy"
        / "reference"
        / "native_golden.json"
    )
    path.parent.mkdir(parents=True)
    path.write_text(
        gen.canonical_golden_text(_fake_golden_payload()), encoding="utf-8"
    )
    return path


def _stub_regenerate_io(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point discovery at ``tmp_path`` and skip the data-backed rebuild."""
    monkeypatch.setattr(gen, "ROOT", tmp_path)

    def _payload(path: str | Path, data_root: object, **kwargs: object) -> dict:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    monkeypatch.setattr(gen, "build_golden_payload", _payload)


def test_regenerate_write_requires_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden_path = _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)
    before = golden_path.read_text(encoding="utf-8")
    assert gen.regenerate(data_root=tmp_path, check=False) == 2
    assert gen.regenerate(data_root=tmp_path, check=False, reason="   ") == 2
    assert golden_path.read_text(encoding="utf-8") == before


def test_regenerate_write_records_reason_in_golden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden_path = _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)
    assert (
        gen.regenerate(
            data_root=tmp_path,
            check=False,
            reason="  re-baseline after engine fix  ",
        )
        == 0
    )
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    today = datetime.now(timezone.utc).date().isoformat()
    assert payload["regenerated"] == {
        "reason": "re-baseline after engine fix",
        "date": today,
    }
    # Re-running with the same reason is a no-op: the stamp is stable.
    assert (
        gen.regenerate(
            data_root=tmp_path,
            check=False,
            reason="re-baseline after engine fix",
        )
        == 0
    )


def test_regenerate_check_needs_no_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)
    assert gen.regenerate(data_root=tmp_path, check=True) == 0


def test_main_requires_reason_when_writing(tmp_path: Path) -> None:
    assert gen.main(["--data-dir", str(tmp_path)]) == 2


def test_ci_requirements_cover_exactly_the_golden_slices() -> None:
    req = requirements.requirements(ROOT)
    assert req == {"symbols": ["EURUSD", "XAUUSD"], "timeframes": ["1h"]}
