"""Tests for scripts/mt5_parity.py — parity.yaml parsing and translation (#477).

The parity check is informational, so these tests pin the *translation*
contracts the workflows rely on: validation rejects, the fetch plan's
timeframe spellings (fetch-ohlcv takes platform spellings, not file tokens),
the runner.job spec shape (contract bridge params, bid_ask fills, tester
account mirrored) and the MT5-side plan's per-symbol window merge.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from scripts import mt5_parity
from tools.mt5_ci.contract_specs import contract_spec


def _write_parity(
    tmp_path: Path,
    *,
    body: str | None = None,
    ea: bool = True,
) -> Path:
    mt5_dir = tmp_path / "strategies" / "demo" / "mt5"
    mt5_dir.mkdir(parents=True)
    if ea:
        (mt5_dir / "DemoEA.mq5").write_text("// ea\n", encoding="utf-8")
    path = mt5_dir / "parity.yaml"
    path.write_text(
        body
        or """
version: 1
ea: DemoEA.mq5
model: 1
reason: test parity run
runs:
  - symbol: EURUSD
    tf: H1
    from: "2024-01-02"
    to: "2024-01-31"
  - symbol: NAS100
    tf: M15
    from: "2024-02-01"
    to: "2024-02-29"
""",
        encoding="utf-8",
    )
    return path


def test_load_parity_accepts_minimal_config(tmp_path: Path) -> None:
    config = mt5_parity.load_parity(_write_parity(tmp_path))
    assert config.strategy == "demo"
    assert config.model == 1
    assert [run.timeframe for run in config.runs] == ["H1", "M15"]
    assert config.runs[0].mt5_period == 16385
    assert config.runs[1].mt5_period == 15


def test_load_parity_warmup_days_override(tmp_path: Path) -> None:
    body = """
version: 1
ea: DemoEA.mq5
model: 1
reason: test parity run
warmup_days: 90
runs:
  - symbol: EURUSD
    tf: H1
    from: "2024-01-02"
    to: "2024-01-31"
"""
    config = mt5_parity.load_parity(_write_parity(tmp_path, body=body))
    assert config.warmup_days == 90
    out = tmp_path / "specs"
    mt5_parity.write_platform_specs(config, out_dir=out, source="dukascopy", manifest_sha="x")
    spec = yaml.safe_load((out / "run_000.yaml").read_text(encoding="utf-8"))
    # 90 days before 2024-01-02.
    assert spec["warmup_start"] == "2023-10-04"
    plan = mt5_parity.write_mt5_plan(config, out_path=tmp_path / "mt5_plan.json")
    assert plan["warmup_days"] == 90
    assert plan["symbols"][0]["from"].startswith("2023-10-04")


@pytest.mark.parametrize("value", ["-1", "1.5", "true", "'x'"])
def test_load_parity_rejects_bad_warmup_days(tmp_path: Path, value: str) -> None:
    body = f"""
version: 1
ea: DemoEA.mq5
reason: x
warmup_days: {value}
runs: [{{{_RUN_OK}}}]
"""
    path = _write_parity(tmp_path, body=body)
    with pytest.raises(mt5_parity.ParityError, match="warmup_days"):
        mt5_parity.load_parity(path)


def test_load_parity_risk_per_trade_pct_reaches_job_spec(tmp_path: Path) -> None:
    body = """
version: 1
ea: DemoEA.mq5
reason: test parity run
risk_per_trade_pct: 0.01
runs:
  - {symbol: EURUSD, tf: H1, from: "2024-01-02", to: "2024-01-31"}
"""
    config = mt5_parity.load_parity(_write_parity(tmp_path, body=body))
    assert config.risk_per_trade_pct == pytest.approx(0.01)
    out = tmp_path / "specs"
    mt5_parity.write_platform_specs(
        config, manifest_sha="x", source="dukascopy", out_dir=out
    )
    spec = yaml.safe_load((out / "run_000.yaml").read_text(encoding="utf-8"))
    assert spec["risk_per_trade_pct"] == pytest.approx(0.01)


def test_write_platform_specs_omits_risk_per_trade_pct_when_unset(
    tmp_path: Path,
) -> None:
    config = mt5_parity.load_parity(_write_parity(tmp_path))
    assert config.risk_per_trade_pct is None
    out = tmp_path / "specs"
    mt5_parity.write_platform_specs(
        config, manifest_sha="x", source="dukascopy", out_dir=out
    )
    spec = yaml.safe_load((out / "run_000.yaml").read_text(encoding="utf-8"))
    assert "risk_per_trade_pct" not in spec


@pytest.mark.parametrize("value", ["0", "-0.5", "1.5", "true", "'x'", "1e999"])
def test_load_parity_rejects_bad_risk_per_trade_pct(
    tmp_path: Path, value: str
) -> None:
    body = f"""
version: 1
ea: DemoEA.mq5
reason: x
risk_per_trade_pct: {value}
runs: [{{{_RUN_OK}}}]
"""
    path = _write_parity(tmp_path, body=body)
    with pytest.raises(mt5_parity.ParityError, match="risk_per_trade_pct"):
        mt5_parity.load_parity(path)


def _bad_body(*, head: str = "", run: str) -> str:
    return f"ea: DemoEA.mq5\n{head}reason: x\nruns: [{{{run}}}]\n"


_RUN_OK = "symbol: EURUSD, tf: H1, from: '2024-01-02', to: '2024-01-31'"


@pytest.mark.parametrize(
    "body, match",
    [
        ("version: 2\nea: DemoEA.mq5\nreason: x\nruns: []\n", "version must be 1"),
        (_bad_body(head="model: 2\n", run=_RUN_OK), "model must be 1"),
        ("ea: DemoEA.mq5\nreason: x\nruns: []\n", "runs must be a non-empty list"),
        (
            _bad_body(run="symbol: EURUSD, tf: H1, from: a, to: b"),
            "ISO date",
        ),
        (
            _bad_body(run="symbol: EURUSD, tf: H1, from: '2024-02-01', to: '2024-01-01'"),
            "is after",
        ),
        (
            _bad_body(run="symbol: EURUSD, tf: W1, from: '2024-01-01', to: '2024-01-31'"),
            "unsupported parity timeframe",
        ),
        (
            _bad_body(run="symbol: NOT_A_SYMBOL!!, tf: H1, from: '2024-01-01', to: '2024-01-31'"),
            "invalid run symbol",
        ),
        (
            _bad_body(run="symbol: DAX, tf: H1, from: '2024-01-01', to: '2024-01-31'"),
            "no MT5 contract spec",
        ),
        (
            # duplicate `ea` key: the later one wins in YAML
            _bad_body(head="ea: Missing.mq5\n", run=_RUN_OK),
            "existing .mq5",
        ),
        (
            _bad_body(head="setfile: nope.set\n", run=_RUN_OK),
            "setfile must exist",
        ),
        (
            "ea: DemoEA.mq5\nreason: x\nunknown_key: 1\n"
            f"runs: [{{{_RUN_OK}}}]\n",
            "unknown keys",
        ),
        (
            _bad_body(run=_RUN_OK + ", extra: 1"),
            "unknown keys",
        ),
    ],
)
def test_load_parity_rejects_bad_configs(tmp_path: Path, body: str, match: str) -> None:
    path = _write_parity(tmp_path, body=body)
    with pytest.raises(mt5_parity.ParityError, match=match):
        mt5_parity.load_parity(path)


def test_load_parity_requires_mt5_location(tmp_path: Path) -> None:
    path = tmp_path / "parity.yaml"
    path.write_text("ea: x.mq5\n", encoding="utf-8")
    with pytest.raises(mt5_parity.ParityError, match="strategies/<name>/mt5/"):
        mt5_parity.load_parity(path)


def test_fetch_plan_uses_platform_timeframe_spellings(tmp_path: Path) -> None:
    config = mt5_parity.load_parity(_write_parity(tmp_path))
    plan = mt5_parity.fetch_plan(config)
    assert plan["symbols"] == ["EURUSD", "NAS100"]
    # fetch-ohlcv accepts platform spellings only; file tokens like M15 fail.
    assert plan["platform_timeframes"] == ["15m", "1h", "1m"]
    assert plan["mt5_timeframes"] == ["M1"]
    assert [run["tf"] for run in plan["runs"]] == ["H1", "M15"]


def test_write_platform_specs_shape(tmp_path: Path) -> None:
    config = mt5_parity.load_parity(_write_parity(tmp_path))
    out = tmp_path / "specs"
    manifest = mt5_parity.write_platform_specs(
        config, manifest_sha="abc123", source="dukascopy", out_dir=out
    )
    assert [run["spec"] for run in manifest["runs"]] == [
        "run_000.yaml",
        "run_001.yaml",
    ]
    spec = yaml.safe_load((out / "run_000.yaml").read_text(encoding="utf-8"))
    assert spec["version"] == 1
    assert spec["strategy"] == "demo"
    assert spec["engine"] == "platform"
    assert spec["symbols"] == ["EURUSD"]
    assert spec["timeframes"] == ["H1"]
    assert spec["range"] == {"from": "2024-01-02", "to": "2024-01-31"}
    # Indicator warmup: WARMUP_DAYS before range.from, trading still gated
    # to the run window (same contract as runner.cli --warmup-start).
    assert spec["warmup_start"] == "2023-12-03"
    assert spec["data"] == {"source": "dukascopy", "manifest_sha": "abc123"}
    platform = json.loads((out / "platform_manifest.json").read_text(encoding="utf-8"))
    assert platform["ohlcv_manifest_sha"] == "abc123"
    assert spec["fills"] == "bid_ask"
    assert spec["initial_capital"] == mt5_parity.TESTER_DEPOSIT
    assert spec["max_leverage"] == mt5_parity.TESTER_LEVERAGE
    # The contract bridge params must match the symbol's contract spec so the
    # native engine sizes in the same units as the MT5 custom symbol.
    spec_params = contract_spec("EURUSD").native_params()
    for key, value in spec_params.items():
        assert spec["params"][key] == pytest.approx(value)


def test_write_mt5_plan_merges_symbol_windows(tmp_path: Path) -> None:
    body = """
version: 1
ea: DemoEA.mq5
reason: test
runs:
  - {symbol: EURUSD, tf: H1, from: "2024-01-10", to: "2024-01-20"}
  - {symbol: EURUSD, tf: M15, from: "2024-01-05", to: "2024-01-25"}
"""
    config = mt5_parity.load_parity(_write_parity(tmp_path, body=body))
    plan = mt5_parity.write_mt5_plan(config, out_path=tmp_path / "mt5_plan.json")
    assert len(plan["symbols"]) == 1
    symbol = plan["symbols"][0]
    assert symbol["symbol"] == "EURUSD"
    assert symbol["custom_symbol"] == contract_spec("EURUSD").custom_symbol
    # The export window reaches WARMUP_DAYS before the earliest run so the
    # tester's indicators are warm at FromDate; the run window itself is
    # unchanged in plan["runs"].
    assert symbol["from"] == "2023-12-06"
    assert symbol["to"] == "2024-01-25"
    assert plan["warmup_days"] == mt5_parity.WARMUP_DAYS
    assert plan["runs"][0]["from"] == "2024-01-10"
    assert symbol["params"] == contract_spec("EURUSD").mt5_params()
    assert plan["ea"] == "DemoEA.mq5"
    assert plan["ea_path"] == "strategies/demo/mt5/DemoEA.mq5"
    assert plan["deposit"] == mt5_parity.TESTER_DEPOSIT
    assert [run["mt5_period"] for run in plan["runs"]] == [16385, 15]


def _setfile_bytes() -> bytes:
    """A Strategy-Tester .set body: UTF-16LE+BOM, [Tester] + [TesterInputs]."""
    text = (
        "[Tester]\r\nExpert=demo\\DemoEA\r\n\r\n"
        "[TesterInputs]\r\n"
        "ATR_Period=5||5||1||50||N\r\n"
        "Use_Candle_Close=false||false||0||true||N\r\n"
        "Confirmation_Timeframe=15||15||1||49153||N\r\n"
        "Regime_Filter_Mode=0||0||0||1||N\r\n"
        "Trade_Direction=0||0||0||2||N\r\n"
        "Entry_Time=16:30||16:30||0||23:59||N\r\n"
    )
    return b"\xff\xfe" + text.encode("utf-16-le")


def _write_parity_with_setfile(tmp_path: Path) -> Path:
    mt5_dir = tmp_path / "strategies" / "demo" / "mt5"
    mt5_dir.mkdir(parents=True)
    (mt5_dir / "DemoEA.mq5").write_text("// ea\n", encoding="utf-8")
    (mt5_dir / "demo.set").write_bytes(_setfile_bytes())
    path = mt5_dir / "parity.yaml"
    path.write_text(
        """
version: 1
ea: DemoEA.mq5
setfile: demo.set
reason: test
runs:
  - {symbol: EURUSD, tf: H1, from: "2024-01-02", to: "2024-01-31"}
""",
        encoding="utf-8",
    )
    return path


def test_write_mt5_plan_includes_setfile(tmp_path: Path) -> None:
    config = mt5_parity.load_parity(_write_parity_with_setfile(tmp_path))
    plan = mt5_parity.write_mt5_plan(config, out_path=tmp_path / "plan.json")
    # Paths are repo-relative: the plan is consumed on the Windows runner.
    assert plan["setfile"] == "strategies/demo/mt5/demo.set"
    assert plan["ea_path"] == "strategies/demo/mt5/DemoEA.mq5"
    # The .set values the tester must apply, for inspect_report --expect-input.
    assert plan["setfile_inputs"]["ATR_Period"] == "5"
    assert plan["setfile_inputs"]["Use_Candle_Close"] == "false"
    assert plan["setfile_inputs"]["Confirmation_Timeframe"] == "15"


def test_load_parity_parses_setfile_inputs(tmp_path: Path) -> None:
    config = mt5_parity.load_parity(_write_parity_with_setfile(tmp_path))
    assert config.setfile_inputs["Regime_Filter_Mode"] == "0"
    assert config.setfile_inputs["Entry_Time"] == "16:30"


def test_load_parity_rejects_unparseable_setfile(tmp_path: Path) -> None:
    mt5_dir = tmp_path / "strategies" / "demo" / "mt5"
    mt5_dir.mkdir(parents=True)
    (mt5_dir / "DemoEA.mq5").write_text("// ea\n", encoding="utf-8")
    (mt5_dir / "demo.set").write_text("not a setfile\n", encoding="utf-8")
    path = mt5_dir / "parity.yaml"
    path.write_text(
        """
version: 1
ea: DemoEA.mq5
setfile: demo.set
reason: test
runs:
  - {symbol: EURUSD, tf: H1, from: "2024-01-02", to: "2024-01-31"}
""",
        encoding="utf-8",
    )
    with pytest.raises(mt5_parity.ParityError, match="setfile"):
        mt5_parity.load_parity(path)


def test_setfile_inputs_reach_native_params(tmp_path: Path) -> None:
    config = mt5_parity.load_parity(_write_parity_with_setfile(tmp_path))
    out = tmp_path / "specs"
    mt5_parity.write_platform_specs(
        config, manifest_sha="abc123", source="dukascopy", out_dir=out
    )
    spec = yaml.safe_load((out / "run_000.yaml").read_text(encoding="utf-8"))
    params = spec["params"]
    # EA input names pass through (the native strategy accepts them as
    # aliases) with MT5 value encodings translated.
    assert params["ATR_Period"] == "5"
    assert params["Use_Candle_Close"] is False
    assert params["Confirmation_Timeframe"] == "15m"  # PERIOD_M15 code 15
    assert params["Entry_Time"] == "16:30"
    # Numeric enums already speak the native normaliser's language.
    assert params["Regime_Filter_Mode"] == "0"
    assert params["Trade_Direction"] == "0"
    # The contract bridge still wins and is always present.
    for key, value in contract_spec("EURUSD").native_params().items():
        assert params[key] == pytest.approx(value)


def test_setfile_timeframe_name_and_period_prefix(tmp_path: Path) -> None:
    mt5_dir = tmp_path / "strategies" / "demo" / "mt5"
    mt5_dir.mkdir(parents=True)
    (mt5_dir / "DemoEA.mq5").write_text("// ea\n", encoding="utf-8")
    (mt5_dir / "demo.set").write_bytes(
        b"\xff\xfe"
        + (
            "[TesterInputs]\r\n"
            "Confirmation_Timeframe=PERIOD_M15||PERIOD_M15||0||49153||N\r\n"
        ).encode("utf-16-le")
    )
    path = mt5_dir / "parity.yaml"
    path.write_text(
        """
version: 1
ea: DemoEA.mq5
setfile: demo.set
reason: test
runs:
  - {symbol: EURUSD, tf: H1, from: "2024-01-02", to: "2024-01-31"}
""",
        encoding="utf-8",
    )
    config = mt5_parity.load_parity(path)
    assert mt5_parity._setfile_native_params(config)["Confirmation_Timeframe"] == "15m"


def test_setfile_unknown_timeframe_is_loud(tmp_path: Path) -> None:
    mt5_dir = tmp_path / "strategies" / "demo" / "mt5"
    mt5_dir.mkdir(parents=True)
    (mt5_dir / "DemoEA.mq5").write_text("// ea\n", encoding="utf-8")
    (mt5_dir / "demo.set").write_bytes(
        b"\xff\xfe"
        + "[TesterInputs]\r\nConfirmation_Timeframe=42||42||0||49153||N\r\n".encode(
            "utf-16-le"
        )
    )
    path = mt5_dir / "parity.yaml"
    path.write_text(
        """
version: 1
ea: DemoEA.mq5
setfile: demo.set
reason: test
runs:
  - {symbol: EURUSD, tf: H1, from: "2024-01-02", to: "2024-01-31"}
""",
        encoding="utf-8",
    )
    config = mt5_parity.load_parity(path)
    with pytest.raises(mt5_parity.ParityError, match="Confirmation_Timeframe"):
        mt5_parity.write_platform_specs(
            config, manifest_sha="x", source="dukascopy", out_dir=tmp_path / "s"
        )


def test_discover_parity_files_maps_changed_paths(tmp_path: Path) -> None:
    root = tmp_path
    parity = _write_parity(root)
    other = root / "strategies" / "other" / "mt5"
    other.mkdir(parents=True)
    (other / "OtherEA.mq5").write_text("// ea\n", encoding="utf-8")
    (other / "parity.yaml").write_text(
        """
version: 1
ea: OtherEA.mq5
reason: other
runs:
  - {symbol: GBPUSD, tf: H1, from: "2024-01-02", to: "2024-01-31"}
""",
        encoding="utf-8",
    )
    changed = [
        "strategies/demo/mt5/IntradayVolatilityBreakout.mq5",
        "strategies/other/README.md",  # outside mt5/: ignored
        "docs/parity.md",
        "strategies/demo/src/foo.py",  # strategy dir but not mt5/: ignored
    ]
    found = mt5_parity.discover_parity_files(changed, root)
    assert [item["strategy"] for item in found] == ["demo"]
    assert found[0]["parity_file"] == str(parity)
    assert found[0]["runs"] == 2

    found_both = mt5_parity.discover_parity_files(
        [*changed, "strategies/other/mt5/parity.yaml"], root
    )
    assert [item["strategy"] for item in found_both] == ["demo", "other"]


def test_discover_skips_strategy_without_parity_yaml(tmp_path: Path) -> None:
    mt5_dir = tmp_path / "strategies" / "bare" / "mt5"
    mt5_dir.mkdir(parents=True)
    (mt5_dir / "Bare.mq5").write_text("// ea\n", encoding="utf-8")
    found = mt5_parity.discover_parity_files(["strategies/bare/mt5/Bare.mq5"], tmp_path)
    assert found == []


def test_collect_platform_copies_job_outputs(tmp_path: Path) -> None:
    out = tmp_path / "jobs"
    job_dir = out / "demo__EURUSD__H1__abc"
    job_dir.mkdir(parents=True)
    (job_dir / "trades.parquet").write_bytes(b"parquet")
    (job_dir / "stats.json").write_text("{}", encoding="utf-8")
    (job_dir / "job.json").write_text("{}", encoding="utf-8")
    (out / "summary.json").write_text(
        json.dumps({"jobs": [{"directory": job_dir.name}]}), encoding="utf-8"
    )
    manifest = tmp_path / "platform_manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "strategy": "demo",
                "ohlcv_manifest_sha": "abc123",
                "runs": [
                    {
                        "index": 0,
                        "spec": "run_000.yaml",
                        "symbol": "EURUSD",
                        "tf": "H1",
                        "from": "2024-01-02",
                        "to": "2024-01-31",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    dest = tmp_path / "native"
    payload = mt5_parity.collect_platform(
        out_dir=out, manifest_path=manifest, dest_dir=dest
    )
    run_dir = dest / "run_000"
    assert (run_dir / "trades.parquet").read_bytes() == b"parquet"
    assert (run_dir / "stats.json").is_file()
    assert payload["runs"][0]["trades"] == "run_000/trades.parquet"
    written = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert written["runs"][0]["stats"] == "run_000/stats.json"
    assert written["ohlcv_manifest_sha"] == "abc123"


def test_collect_platform_refuses_mismatched_summary(tmp_path: Path) -> None:
    out = tmp_path / "jobs"
    out.mkdir()
    (out / "summary.json").write_text(
        json.dumps({"jobs": [{"directory": "a"}, {"directory": "b"}]}),
        encoding="utf-8",
    )
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({"strategy": "demo", "runs": [{"index": 0}]}), encoding="utf-8"
    )
    with pytest.raises(mt5_parity.ParityError, match="lists 2 jobs"):
        mt5_parity.collect_platform(out_dir=out, manifest_path=manifest, dest_dir=tmp_path / "d")
