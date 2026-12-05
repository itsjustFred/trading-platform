"""Offline contract tests for the native strategy goldens (#479).

The dataset-backed comparison lives in ``tests/strategies/test_native_goldens.py``;
this module pins the on-disk schema, the single-job ``runner.job`` contract and
the CI fetch requirements so a malformed golden fails without market data.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from runner.job import JobSpec, manifest_sha256
from scripts import generate_native_goldens as gen
from scripts.ci import native_golden_requirements as requirements
from shared import ohlcv_slice, ohlcv_store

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
        "expected": {
            "trades": [{"trade_id": 1}],
            "stats": {"total_trades": 1},
        },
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


def _freeze_clock(monkeypatch: pytest.MonkeyPatch, day: str) -> None:
    frozen = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return frozen if tz is None else frozen.astimezone(tz)  # type: ignore[arg-type]

    monkeypatch.setattr(gen, "datetime", _Clock)


def test_regenerate_rerun_same_reason_keeps_trade_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#563: a re-baseline records how far the pin moved. Re-running the write
    with the same reason on unchanged content (a full run after a
    ``--strategy`` run) must keep that record, not recount it against the
    already re-baselined file and show "3 -> 3"."""
    golden_path = _stage_fake_golden(tmp_path)  # 1 trade
    _stub_regenerate_io(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, "2026-01-02")

    def _three(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["trades"] = [
            {**payload["expected"]["trades"][0], "trade_id": i} for i in range(3)
        ]
        payload["expected"]["stats"]["total_trades"] = 3
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _three)
    assert gen.regenerate(data_root=tmp_path, check=False, reason="engine fix") == 0
    first = golden_path.read_text(encoding="utf-8")
    assert json.loads(first)["regenerated"]["trades_before"] == 1
    assert json.loads(first)["regenerated"]["trades_after"] == 3
    _freeze_clock(monkeypatch, "2026-01-03")
    assert gen.regenerate(data_root=tmp_path, check=False, reason="engine fix") == 0
    assert golden_path.read_text(encoding="utf-8") == first


def test_regenerate_write_records_reason_in_golden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden_path = _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, "2026-01-02")
    assert (
        gen.regenerate(
            data_root=tmp_path,
            check=False,
            reason="  re-baseline after engine fix  ",
        )
        == 0
    )
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    assert payload["regenerated"] == {
        "reason": "re-baseline after engine fix",
        "date": "2026-01-02",
        "trades_before": 1,
        "trades_after": 1,
    }
    stamped = golden_path.read_text(encoding="utf-8")
    # Re-running with the same reason on a later day is still a byte-level
    # no-op: the stamp keeps the original date.
    _freeze_clock(monkeypatch, "2026-01-09")
    assert (
        gen.regenerate(
            data_root=tmp_path,
            check=False,
            reason="re-baseline after engine fix",
        )
        == 0
    )
    assert golden_path.read_text(encoding="utf-8") == stamped
    # A different reason re-stamps with the current date.
    assert (
        gen.regenerate(
            data_root=tmp_path,
            check=False,
            reason="re-baseline after data fix",
        )
        == 0
    )
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    assert payload["regenerated"] == {
        "reason": "re-baseline after data fix",
        "date": "2026-01-09",
        "trades_before": 1,
        "trades_after": 1,
    }
    # The same reason with moved content is a new re-baseline: the date
    # must reflect today, not the earlier stamp.
    _freeze_clock(monkeypatch, "2026-02-01")

    def _moved(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["job"]["initial_capital"] = 200000.0
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _moved)
    assert (
        gen.regenerate(
            data_root=tmp_path,
            check=False,
            reason="re-baseline after data fix",
        )
        == 0
    )
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    assert payload["regenerated"] == {
        "reason": "re-baseline after data fix",
        "date": "2026-02-01",
        "trades_before": 1,
        "trades_after": 1,
    }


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
    # Pairs, not a symbols x timeframes cross product: once goldens span
    # two timeframes the cross product would demand pairs that do not
    # exist and abort the fetch (#563).
    assert req == {"pairs": ["EURUSD:1h", "XAUUSD:1h"]}


def _stage_golden_job(
    root: Path, strategy: str, symbols: list[str], timeframes: list[str]
) -> None:
    path = (
        root / "strategies" / strategy / "reference" / "native_golden.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"job": {"symbols": symbols, "timeframes": timeframes}}),
        encoding="utf-8",
    )


def test_requirements_pairs_stay_within_each_golden(tmp_path: Path) -> None:
    """The symbols x timeframes product belongs to one golden's job spec,
    not to the union across goldens: a two-timeframe golden must not drag
    in pairs formed with another golden's symbols (#563)."""
    _stage_golden_job(tmp_path, "aaa", ["AAA"], ["1h", "4h"])
    _stage_golden_job(tmp_path, "bbb", ["BBB"], ["15m"])
    assert requirements.pairs(tmp_path) == [
        ("AAA", "1h"),
        ("AAA", "4h"),
        ("BBB", "15m"),
    ]


def test_requirements_normalizes_symbol_and_timeframe_case(
    tmp_path: Path,
) -> None:
    _stage_golden_job(tmp_path, "caser", ["xauusd"], ["1H"])
    assert requirements.pairs(tmp_path) == [("XAUUSD", "1h")]


def test_requirements_handles_missing_symbols_timeframes(
    tmp_path: Path,
) -> None:
    path = (
        tmp_path / "strategies" / "bare" / "reference" / "native_golden.json"
    )
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"job": {}}), encoding="utf-8")
    assert requirements.requirements(tmp_path) == {"pairs": []}


def test_requirements_github_output_format(capsys: pytest.CaptureFixture[str]) -> None:
    assert requirements.main(["--github-output"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "pairs=EURUSD:1h XAUUSD:1h",
    ]


def test_golden_rejects_invalid_slice_sha256(tmp_path: Path) -> None:
    for bad in ("abc", "g" * 64, "A" * 64, "0" * 65):
        payload = _fake_golden_payload()
        payload["slice"]["sha256"] = bad
        with pytest.raises(
            ValueError, match="sha256 must be a lowercase sha256 hex digest"
        ):
            gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_slice_source_mismatch(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["slice"]["source"] = "other_source"
    with pytest.raises(
        ValueError, match=r"slice\.source must equal job\.data\.source"
    ):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_multi_job_spec(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["job"]["params"] = [{}, {}]
    manifest_dir = tmp_path / "ohlcv" / "dukascopy"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="must expand to exactly one job"):
        gen.job_spec_for_golden(payload, tmp_path)


def test_golden_rejects_multiple_symbols_or_timeframes(tmp_path: Path) -> None:
    for key, extra in (("symbols", "EURUSD"), ("timeframes", "4h")):
        payload = _fake_golden_payload()
        payload["job"][key] = [payload["job"][key][0], extra]
        with pytest.raises(ValueError, match="exactly one"):
            gen.validate_golden(payload, tmp_path / "native_golden.json")
    for key in ("symbols", "timeframes"):
        payload = _fake_golden_payload()
        payload["job"][key] = []
        with pytest.raises(ValueError, match="exactly one"):
            gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_non_dict_params(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["job"]["params"] = "oops"
    with pytest.raises(ValueError, match=r"job\.params must be a mapping"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_canonical_golden_text_sorts_keys() -> None:
    text = gen.canonical_golden_text({"b": 1, "a": {"d": 4, "c": 3}})
    assert text.index('"a"') < text.index('"b"')
    assert text.index('"c"') < text.index('"d"')


def test_discover_goldens_returns_sorted_paths(tmp_path: Path) -> None:
    for name in ("mango", "apple", "kiwi"):
        path = (
            tmp_path
            / "strategies"
            / name
            / "reference"
            / "native_golden.json"
        )
        path.parent.mkdir(parents=True)
        path.write_text("{}", encoding="utf-8")
    paths = gen.discover_goldens(tmp_path)
    assert [p.parent.parent.name for p in paths] == ["apple", "kiwi", "mango"]


def test_regenerate_strategy_filter_strips_whitespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)
    assert (
        gen.regenerate(data_root=tmp_path, check=True, only=" fake_strategy ")
        == 0
    )


def test_golden_rejects_empty_data_source(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["job"]["data"]["source"] = ""
    with pytest.raises(
        ValueError, match=r"job\.data\.source must be a non-empty string"
    ):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_empty_slice_fields(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["slice"]["symbol"] = ""
    with pytest.raises(ValueError, match=r"slice\.symbol must be non-empty"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_missing_range_to(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["job"]["range"] = {"from": "2025-01-01"}
    with pytest.raises(ValueError, match=r"job\.range needs 'from' and 'to'"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_wrong_expected_types(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["expected"] = {"trades": {}, "stats": []}
    with pytest.raises(ValueError, match=r"expected\.trades must be a list"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload["expected"] = {"trades": [], "stats": []}
    with pytest.raises(ValueError, match=r"expected\.stats must be a mapping"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload["expected"] = {"trades": {}, "stats": {}}
    with pytest.raises(ValueError, match=r"expected\.trades must be a list"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_regenerate_check_prints_diff_on_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)

    def _drifted(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["stats"] = {"total_trades": 1, "drifted": True}
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _drifted)
    assert gen.regenerate(data_root=tmp_path, check=True) == 1
    out = capsys.readouterr().out
    assert "--- " in out
    assert "+++ " in out
    assert "@@" in out
    assert "native_golden.json" in out


def test_regenerate_check_prints_diff_when_trade_count_drifts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#563: --check reports drift as a diff and exit 1. A fresh run whose
    trade count moved still carries the committed ``regenerated`` stamp
    (``trades_after`` = the old count); that stale stamp must not make the
    check fail validation before the diff is printed."""
    golden_path = _stage_fake_golden(tmp_path)  # 1 trade
    committed = json.loads(golden_path.read_text(encoding="utf-8"))
    committed["regenerated"] = {
        "reason": "initial pin",
        "date": "2026-01-02",
        "trades_before": 1,
        "trades_after": 1,
    }
    golden_path.write_text(gen.canonical_golden_text(committed), encoding="utf-8")
    _stub_regenerate_io(monkeypatch, tmp_path)

    def _three(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["trades"] = [
            {**payload["expected"]["trades"][0], "trade_id": i} for i in range(3)
        ]
        payload["expected"]["stats"]["total_trades"] = 3
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _three)
    assert gen.regenerate(data_root=tmp_path, check=True) == 1
    out = capsys.readouterr().out
    assert "--- " in out
    assert "+++ " in out
    assert "@@" in out


def test_golden_rejects_wrong_engine(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["job"]["engine"] = "vectorbt"
    with pytest.raises(ValueError, match=r"job\.engine must be 'platform'"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_wrong_job_version(tmp_path: Path) -> None:
    for bad in (0, 2):
        payload = _fake_golden_payload()
        payload["job"]["version"] = bad
        with pytest.raises(ValueError, match=r"job\.version must be 1"):
            gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_job_strategy_mismatch(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["job"]["strategy"] = "other_strategy"
    with pytest.raises(ValueError, match=r"job\.strategy must equal"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_empty_strategy(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["strategy"] = "  "
    with pytest.raises(ValueError, match=r"strategy must be a non-empty"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_null_regenerated_block(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["regenerated"] = None
    with pytest.raises(ValueError, match=r"regenerated must be a mapping"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_unknown_top_level_keys(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["unexpected"] = {"nested": True}
    with pytest.raises(ValueError, match=r"unknown top-level key"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_regenerate_write_skips_identical_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden_path = _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)
    assert gen.regenerate(data_root=tmp_path, check=False, reason="same") == 0
    before_bytes = golden_path.read_bytes()
    before_mtime = golden_path.stat().st_mtime_ns
    assert gen.regenerate(data_root=tmp_path, check=False, reason="same") == 0
    assert golden_path.read_bytes() == before_bytes
    assert golden_path.stat().st_mtime_ns == before_mtime


def _two_sided_frame(periods: int = 400) -> pd.DataFrame:
    """Deterministic oscillating prices, bid/ask layout like the job-spec fixture."""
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
    spread = 0.02
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "bid_open": closes,
            "bid_high": [c + 0.25 for c in closes],
            "bid_low": [c - 0.25 for c in closes],
            "bid_close": closes,
            "bid_volume": [1000.0] * periods,
            "ask_open": [c + spread for c in closes],
            "ask_high": [c + 0.25 + spread for c in closes],
            "ask_low": [c - 0.25 + spread for c in closes],
            "ask_close": [c + spread for c in closes],
            "ask_volume": [1000.0] * periods,
        }
    )


def _synthetic_golden_payload() -> dict:
    return {
        "version": 1,
        "strategy": "example_sma",
        "job": {
            "version": 1,
            "engine": "platform",
            "strategy": "example_sma",
            "params": {"fast_length": 5, "slow_length": 20},
            "symbols": ["PARITY"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-01-31"},
            "data": {"source": "testsrc"},
            "fills": "bid_ask",
            "fees": "zero",
            "slippage": "none",
            "initial_capital": 100000.0,
            "modeling_resolution": "main_timeframe",
            "risk_per_trade_pct": 0.01,
        },
        "slice": {
            "source": "testsrc",
            "symbol": "PARITY",
            "timeframe": "1h",
            "start": "2024-01-01",
            "end": "2024-01-31",
            "sha256": "0" * 64,
        },
        "expected": {"trades": [], "stats": {"total_trades": 0}},
    }


def test_regenerate_strategy_filter_limits_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _stage_fake_golden(tmp_path)
    other = _fake_golden_payload()
    other["strategy"] = "other_strategy"
    other["job"]["strategy"] = "other_strategy"
    other_path = (
        tmp_path
        / "strategies"
        / "other_strategy"
        / "reference"
        / "native_golden.json"
    )
    other_path.parent.mkdir(parents=True)
    other_path.write_text(gen.canonical_golden_text(other), encoding="utf-8")
    _stub_regenerate_io(monkeypatch, tmp_path)

    def _drifted(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["stats"] = {"total_trades": 1, "drifted": True}
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _drifted)
    assert (
        gen.regenerate(data_root=tmp_path, check=True, only="fake_strategy") == 1
    )
    out = capsys.readouterr().out
    assert "fake_strategy" in out
    assert "other_strategy" not in out


def test_job_spec_for_golden_uses_data_root_manifest(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY",
        "1h",
        _two_sided_frame(),
        asset_class="equities",
    )
    spec = gen.job_spec_for_golden(_synthetic_golden_payload(), data_root)
    assert spec.data.manifest_sha == manifest_sha256(data_root, "testsrc")
    assert spec.data.manifest_sha != "0" * 64


def test_regenerate_recomputes_slice_hash_and_expected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end on a synthetic store: the slice hash and expected outputs
    must come from a real ``window_slice_hash``/``run_job``, not constants."""
    data_root = tmp_path / "data"
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY",
        "1h",
        _two_sided_frame(),
        asset_class="equities",
    )
    golden_path = (
        tmp_path
        / "strategies"
        / "example_sma"
        / "reference"
        / "native_golden.json"
    )
    golden_path.parent.mkdir(parents=True)
    golden_path.write_text(
        gen.canonical_golden_text(_synthetic_golden_payload()), encoding="utf-8"
    )
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    assert (
        gen.regenerate(
            data_root=data_root, check=False, reason="seed synthetic golden"
        )
        == 0
    )
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    expected_hash = ohlcv_slice.window_slice_hash(
        data_root,
        source="testsrc",
        symbol="PARITY",
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-31",
    )
    assert payload["slice"]["sha256"] == expected_hash
    assert payload["slice"]["sha256"] != "0" * 64
    stats = payload["expected"]["stats"]
    assert isinstance(payload["expected"]["trades"], list)
    assert stats["total_trades"] == len(payload["expected"]["trades"])


def test_golden_rejects_trades_stats_count_mismatch(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["expected"] = {
        "trades": [{"trade_id": 1}, {"trade_id": 2}],
        "stats": {"total_trades": 5},
    }
    with pytest.raises(ValueError, match=r"total_trades must equal"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_canonical_golden_text_rejects_nan(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["expected"]["stats"]["total_trades"] = float("nan")
    with pytest.raises(ValueError):
        gen.canonical_golden_text(payload)


def test_golden_rejects_committed_empty_trades(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    # A real slice hash means the golden claims a verified window: empty
    # trades there is a vacuous pin, not an ungenerated seed.
    payload["slice"]["sha256"] = "a" * 64
    payload["expected"] = {"trades": [], "stats": {"total_trades": 0}}
    with pytest.raises(ValueError, match=r"expected\.trades must be non-empty"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_allows_empty_trades_on_ungenerated_seed(tmp_path: Path) -> None:
    payload = _fake_golden_payload()
    payload["slice"]["sha256"] = "0" * 64
    payload["expected"] = {"trades": [], "stats": {"total_trades": 0}}
    gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_load_golden_accepts_an_ungenerated_seed(tmp_path: Path) -> None:
    path = tmp_path / "native_golden.json"
    path.write_text(
        json.dumps(_synthetic_golden_payload()), encoding="utf-8"
    )
    golden = gen.load_golden(path)
    assert golden["expected"]["trades"] == []


def test_regenerate_refuses_to_write_empty_trades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden_path = _stage_fake_golden(tmp_path)
    # The seed itself is valid: an empty expected with total_trades 0 reads
    # fine — only the *regenerated* result must be non-empty.
    assert gen.load_golden(golden_path)
    _stub_regenerate_io(monkeypatch, tmp_path)

    def _empty(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = _fake_golden_payload()
        payload["expected"] = {"trades": [], "stats": {"total_trades": 0}}
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _empty)
    before = golden_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match=r"expected\.trades is empty"):
        gen.regenerate(data_root=tmp_path, check=False, reason="why")
    assert golden_path.read_text(encoding="utf-8") == before


def test_golden_rejects_non_finite_stats(tmp_path: Path) -> None:
    """NaN/Infinity in ``expected.stats`` must fail validation naming the
    key — otherwise ``canonical_golden_text`` dies at write time with an
    ``Out of range float`` error that names nothing (#563)."""
    for bad in (float("nan"), float("inf"), float("-inf")):
        payload = _fake_golden_payload()
        payload["expected"]["stats"]["sharpe_ratio"] = bad
        with pytest.raises(
            ValueError, match=r"expected\.stats\.sharpe_ratio"
        ):
            gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload = _fake_golden_payload()
    payload["expected"]["stats"]["nested"] = {"deep": float("nan")}
    with pytest.raises(ValueError, match=r"expected\.stats\.nested\.deep"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload = _fake_golden_payload()
    payload["expected"]["stats"]["daily_returns"] = [
        {"return": 0.1},
        {"return": float("inf")},
    ]
    with pytest.raises(
        ValueError, match=r"expected\.stats\.daily_returns\[1\]\.return"
    ):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_non_finite_trade_fields(tmp_path: Path) -> None:
    """A NaN inside ``expected.trades`` fails with the key named, same as
    stats — otherwise the serializer's ``Out of range float`` names
    nothing (#563)."""
    payload = _fake_golden_payload()
    payload["expected"]["trades"] = [
        {"trade_id": 1, "r_multiple": float("nan")}
    ]
    with pytest.raises(ValueError, match=r"expected\.trades\[0\]\.r_multiple"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload = _fake_golden_payload()
    payload["expected"]["trades"] = [
        {"trade_id": 1, "nested": {"fill": float("-inf")}}
    ]
    with pytest.raises(
        ValueError, match=r"expected\.trades\[0\]\.nested\.fill"
    ):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_regenerated_trade_counts_are_validated(tmp_path: Path) -> None:
    source = _goldens()[0]
    payload = json.loads(source.read_text(encoding="utf-8"))
    payload["regenerated"] = {
        "reason": "engine fix moved exits",
        "date": "2026-01-01",
        "trades_before": 14,
        "trades_after": len(payload["expected"]["trades"]),
    }
    assert gen.validate_golden(payload, tmp_path / "native_golden.json")
    for key in ("trades_before", "trades_after"):
        for bad in (-1, "3", 1.5, True):
            payload["regenerated"] = {
                "reason": "why",
                "date": "2026-01-01",
                key: bad,
            }
            with pytest.raises(
                ValueError, match=rf"regenerated\.{key} must be"
            ):
                gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_regenerate_write_stamps_trade_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden_path = _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)

    def _more_trades(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["trades"] = [{"trade_id": i} for i in range(3)]
        payload["expected"]["stats"]["total_trades"] = 3
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _more_trades)
    assert (
        gen.regenerate(data_root=tmp_path, check=False, reason="why") == 0
    )
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    assert payload["regenerated"]["trades_before"] == 1
    assert payload["regenerated"]["trades_after"] == 3


def test_regenerate_names_the_stats_key_on_non_finite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A NaN produced by ``run_job`` must surface through ``validate_golden``'s
    key-named message, not the serializer's ``Out of range float``."""
    _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)

    def _nan_stats(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["stats"]["sharpe_ratio"] = float("nan")
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _nan_stats)
    with pytest.raises(ValueError, match=r"expected\.stats\.sharpe_ratio"):
        gen.regenerate(data_root=tmp_path, check=False, reason="why")


def test_regenerate_validates_new_payload_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden_path = _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)

    def _invalid(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["version"] = 2
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _invalid)
    before = golden_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="version must be 1"):
        gen.regenerate(data_root=tmp_path, check=False, reason="why")
    assert golden_path.read_text(encoding="utf-8") == before


def test_requirements_names_the_file_on_malformed_json(
    tmp_path: Path,
) -> None:
    """A truncated golden must fail naming its path, not die inside
    ``json.loads`` with no indication of which file broke."""
    path = (
        tmp_path / "strategies" / "broken" / "reference" / "native_golden.json"
    )
    path.parent.mkdir(parents=True)
    path.write_text('{"job": {"symbols": [', encoding="utf-8")
    with pytest.raises(ValueError, match=r"native_golden\.json"):
        requirements.pairs(tmp_path)


def test_requirements_keeps_the_decode_error_as_cause(
    tmp_path: Path,
) -> None:
    """The ``ValueError`` must chain the original ``JSONDecodeError`` so the
    root cause survives in the traceback."""
    path = (
        tmp_path / "strategies" / "broken" / "reference" / "native_golden.json"
    )
    path.parent.mkdir(parents=True)
    path.write_text('{"job": {"symbols": [', encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        requirements.pairs(tmp_path)
    assert isinstance(excinfo.value.__cause__, json.JSONDecodeError)


def test_regenerate_same_reason_changed_content_redates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keeping the recorded date/counts is only valid while the content is
    unchanged: a same-reason rerun that moved the golden is a new
    re-baseline and must stamp today's date with fresh counts."""
    golden_path = _stage_fake_golden(tmp_path)
    _stub_regenerate_io(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, "2026-01-02")

    def _three(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["trades"] = [
            {**payload["expected"]["trades"][0], "trade_id": i}
            for i in range(3)
        ]
        payload["expected"]["stats"]["total_trades"] = 3
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _three)
    assert gen.regenerate(data_root=tmp_path, check=False, reason="engine fix") == 0
    _freeze_clock(monkeypatch, "2026-01-03")

    def _five(path: str | Path, data_root: object, **kwargs: object) -> dict:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload["expected"]["trades"] = [{"trade_id": i} for i in range(5)]
        payload["expected"]["stats"]["total_trades"] = 5
        return payload

    monkeypatch.setattr(gen, "build_golden_payload", _five)
    assert gen.regenerate(data_root=tmp_path, check=False, reason="engine fix") == 0
    payload = json.loads(golden_path.read_text(encoding="utf-8"))
    assert payload["regenerated"] == {
        "reason": "engine fix",
        "date": "2026-01-03",
        "trades_before": 3,
        "trades_after": 5,
    }


def test_golden_rejects_trades_after_count_mismatch(tmp_path: Path) -> None:
    """``regenerated.trades_after`` records the re-baselined trade count; a
    value that disagrees with ``expected.trades`` makes the audit trail
    lie, so validation must fail loudly."""
    payload = _fake_golden_payload()
    payload["regenerated"] = {
        "reason": "engine fix",
        "date": "2026-01-01",
        "trades_after": 5,
    }
    with pytest.raises(ValueError, match=r"trades_after"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")
    payload["regenerated"]["trades_after"] = 1
    gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_golden_rejects_non_finite_values_anywhere_in_expected(
    tmp_path: Path,
) -> None:
    """``_require_finite`` covers the whole ``expected`` mapping, not just
    the two known sub-blocks — a future float block must fail with its key
    named, not inside ``json.dumps``."""
    payload = _fake_golden_payload()
    payload["expected"]["metrics"] = {"x": float("nan")}
    with pytest.raises(ValueError, match=r"expected\.metrics\.x"):
        gen.validate_golden(payload, tmp_path / "native_golden.json")


def test_regenerate_write_ignores_unchanged_empty_seed_golden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ungenerated seed golden pins zero trades by design
    (``slice.sha256`` all-zero). A write run that would leave it
    byte-identical must not trip the empty-trades refusal — that guard
    exists for re-baselines that would write an empty baseline, not for
    no-op seeds sitting in the discovered set."""
    committed = _fake_golden_payload()
    committed["expected"] = {"trades": [], "stats": {"total_trades": 0}}
    committed["regenerated"] = {
        "reason": "seed pin",
        "date": "2026-01-02",
        "trades_before": 0,
        "trades_after": 0,
    }
    golden_path = (
        tmp_path
        / "strategies"
        / "fake_strategy"
        / "reference"
        / "native_golden.json"
    )
    golden_path.parent.mkdir(parents=True)
    golden_path.write_text(
        gen.canonical_golden_text(committed), encoding="utf-8"
    )
    _stub_regenerate_io(monkeypatch, tmp_path)
    _freeze_clock(monkeypatch, "2026-01-03")
    assert (
        gen.regenerate(data_root=tmp_path, check=False, reason="seed pin")
        == 0
    )
    assert golden_path.read_text(encoding="utf-8") == gen.canonical_golden_text(
        committed
    )
