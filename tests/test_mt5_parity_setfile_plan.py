"""CI-runnable plan-generation test for a parity.yaml that declares a setfile (#759).

The parity workflow never exercised ``setfile`` -> native-param translation
because no ``strategies/*/mt5/parity.yaml`` declares one.  This test runs the
real plan generation on the fixture in ``tests/fixtures/mt5_parity`` through the
same ``python -m scripts.mt5_parity`` subcommands the workflows call
(``plan``, ``write-platform-specs``, ``write-mt5-plan``) and pins the native
params emitted into the runner.job spec.

The fixture .set has the shape MT5 saves: UTF-16LE with a
BOM, ``[Tester]`` + ``[TesterInputs]`` sections and ``name=value||start||step
||stop||flag`` optimisation ranges on every line.  Its inputs are the real
``IntradayVolatilityBreakout.mq5`` EA inputs, so the enum names line up with
``_SETFILE_ENUM_VALUES``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from scripts import mt5_parity
from tools.mt5_ci import convert_setfile
from tools.mt5_ci.contract_specs import contract_spec

REPO_ROOT = Path(__file__).resolve().parents[1]
MT5_DIR = (
    REPO_ROOT / "strategies" / "intraday_volatility_breakout" / "mt5"
)
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "mt5_parity"
FIXTURE = FIXTURES / "parity_setfile.yaml"
FIXTURE_SETFILE = FIXTURES / "parity_setfile.set"
EA = MT5_DIR / "IntradayVolatilityBreakout.mq5"


def _run_cli(*argv: str) -> int:
    """Invoke the module entry point exactly as ``python -m scripts.mt5_parity``."""
    return mt5_parity.main(list(argv))


def _strategy_tree(tmp_path: Path, *, old: str = "", new: str = "") -> Path:
    """The fixture next to the real EA, with one .set value replaced if asked."""
    mt5_dir = tmp_path / "strategies" / "intraday_volatility_breakout" / "mt5"
    mt5_dir.mkdir(parents=True)
    shutil.copy2(EA, mt5_dir / EA.name)
    shutil.copy2(FIXTURE, mt5_dir / FIXTURE.name)
    text = convert_setfile.decode_setfile(FIXTURE_SETFILE.read_bytes())
    assert old in text
    (mt5_dir / FIXTURE_SETFILE.name).write_bytes(
        b"\xff\xfe" + text.replace(old, new, 1).encode("utf-16-le")
    )
    return mt5_dir / FIXTURE.name


def test_setfile_fixture_plan_generates_native_params(tmp_path: Path) -> None:
    parity = _strategy_tree(tmp_path)
    out_dir = tmp_path / "specs"
    plan_out = tmp_path / "mt5_plan.json"

    # Same order as the parity workflow: plan, then both writers.
    assert _run_cli("plan", "--parity", str(parity)) == 0
    assert (
        _run_cli(
            "write-platform-specs",
            "--parity",
            str(parity),
            "--manifest-sha",
            "testsha",
            "--source",
            "dukascopy",
            "--out-dir",
            str(out_dir),
        )
        == 0
    )
    assert (
        _run_cli(
            "write-mt5-plan", "--parity", str(parity), "--out", str(plan_out)
        )
        == 0
    )

    spec = yaml.safe_load((out_dir / "run_000.yaml").read_text(encoding="utf-8"))
    params = spec["params"]

    # Plain values pass through as strings; the native side coerces them.
    assert params["ATR_Period"] == "7"
    assert params["ATR_Multiplier"] == "0.3"
    assert params["Magic_Number"] == "123456"
    # Quoted .set strings lose their quotes (the tester applies the
    # unquoted value).
    assert params["Entry_Time"] == "16:30"
    assert params["Exit_Time"] == "22:55"

    # Bools: every case spelling MT5/ini exports collapse to a real bool —
    # bool("false") would be True in Python, so a verbatim passthrough would
    # invert the flag on the native side.
    assert params["Use_Candle_Close"] is True  # 'true'
    assert params["Reverse_Mode"] is False  # 'False'
    assert params["Evaluate_On_Confirmation_Bar"] is True  # 'TRUE'

    # ENUM_TIMEFRAMES period code 16385 == PERIOD_H1 -> platform '1h'.
    assert params["Confirmation_Timeframe"] == "1h"

    # Enums: the numeric code passes through untouched (the native
    # normaliser accepts '0'/'1'/'2'), while the MT5 enum *name* is mapped
    # through _SETFILE_ENUM_VALUES.
    assert params["Regime_Filter_Mode"] == "1"
    assert params["Trade_Direction"] == "long_only"  # TRADE_LONG_ONLY

    # An input the EA/native strategy does not declare passes through
    # verbatim; both sides ignore it, so parity is unaffected.  Pinned so a
    # future change to drop or reject unknown keys is deliberate.
    assert params["Not_A_Real_Input"] == "42"

    # The contract bridge still wins and is always present.
    for key, value in contract_spec("EURUSD").native_params().items():
        assert params[key] == pytest.approx(value)

    # The MT5 side keeps the raw .set spellings: the tester applies them and
    # inspect_report --expect-input compares against them.
    mt5_plan = json.loads(plan_out.read_text(encoding="utf-8"))
    assert mt5_plan["setfile"] == (
        "strategies/intraday_volatility_breakout/mt5/parity_setfile.set"
    )
    assert mt5_plan["ea_path"] == (
        "strategies/intraday_volatility_breakout/mt5/IntradayVolatilityBreakout.mq5"
    )
    assert mt5_plan["setfile_inputs"]["Trade_Direction"] == "TRADE_LONG_ONLY"
    assert mt5_plan["setfile_inputs"]["Confirmation_Timeframe"] == "16385"
    assert mt5_plan["setfile_inputs"]["Use_Candle_Close"] == "true"


def _write_specs(tmp_path: Path, parity: Path) -> int:
    return _run_cli(
        "write-platform-specs",
        "--parity",
        str(parity),
        "--manifest-sha",
        "x",
        "--source",
        "dukascopy",
        "--out-dir",
        str(tmp_path / "specs"),
    )


@pytest.mark.parametrize(
    ("key", "old", "value"),
    [
        ("Trade_Direction", "TRADE_LONG_ONLY", "TRADE_DIAGONAL"),
        ("Trade_Direction", "TRADE_LONG_ONLY", "7"),
        ("Regime_Filter_Mode", "1", "REGIME_SIDEWAYS"),
        ("Regime_Filter_Mode", "1", "2"),
    ],
)
def test_unknown_enum_value_fails_plan_generation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str, old: str, value: str
) -> None:
    """A name or code the EA's enum does not define must not reach the native
    side: ``_normalize_trade_direction`` would return it verbatim and the
    strategy would silently trade BOTH directions."""
    parity = _strategy_tree(tmp_path, old=f"{key}={old}", new=f"{key}={value}")

    assert _write_specs(tmp_path, parity) == 2
    assert f"{key}='{value}' is not a known MT5 enum value" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "native"),
    [("0", "0"), ("2", "2"), ("01", "1"), ("trade_short_only", "short_only")],
)
def test_valid_enum_value_reaches_the_native_side_canonically(
    tmp_path: Path, value: str, native: str
) -> None:
    """Every code of the enum passes, ``01`` as MT5 reads it, names in any case."""
    parity = _strategy_tree(
        tmp_path, old="Trade_Direction=TRADE_LONG_ONLY", new=f"Trade_Direction={value}"
    )

    assert _write_specs(tmp_path, parity) == 0
    spec = yaml.safe_load(
        (tmp_path / "specs" / "run_000.yaml").read_text(encoding="utf-8")
    )
    assert spec["params"]["Trade_Direction"] == native
