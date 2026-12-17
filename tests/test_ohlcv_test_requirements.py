"""Contract tests for ``scripts/ci/ohlcv_test_requirements.py`` (#563).

The script decides what ``ohlcv-data-tests.yml`` fetches from R2 and which
dataset-gated strategy modules the strict pytest run must exclude because
the weekly Dukascopy mirror cannot serve their declared pair. These tests
pin both halves offline: no R2 access, no market data.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci import ohlcv_test_requirements as reqs

ROOT = Path(__file__).resolve().parents[1]

#: The dataset-gated modules whose declared pair the weekly Dukascopy mirror
#: does not publish (US500 is only an alias of SP500 in the store; AAPL/SPY
#: are not pipeline symbols at all). A new gated module must be classified
#: here — fetchable pairs join ``pairs``, the rest join ``uncovered``.
EXPECTED_UNCOVERED = {
    "tests/strategies/test_channel_breakout.py": "US500:1h",
    "tests/strategies/test_cross_asset_momentum.py": "AAPL:1d",
    "tests/strategies/test_pine_supertrend_dema.py": "US500:1h",
    "tests/strategies/test_post_vix_dip_buy.py": "SPY:1d",
    "tests/strategies/test_pynecore_orb.py": "US500:30m",
    "tests/strategies/test_pynecore_sma_crossover.py": "SPY:1h",
    "tests/strategies/test_sector_rotation.py": "AAPL:1d",
    "tests/strategies/test_short_term_reversal.py": "AAPL:1d",
    "tests/strategies/test_stat_arb_pairs.py": "AAPL:1d",
    "tests/strategies/test_trend_following.py": "US500:1h",
    "tests/strategies/test_volatility_breakout.py": "US500:1h",
}


def test_published_tokens_match_the_weekly_mirror_contract() -> None:
    """``_PUBLISHED_TOKENS`` derives from ``convert.TIMEFRAMES``; pin the
    literal weekly set so a one-token edit there fails loudly here instead
    of silently reclassifying every module on that timeframe."""
    assert reqs._PUBLISHED_TOKENS == frozenset(
        {"M1", "M5", "M15", "H1", "H4", "D1", "W1"}
    )


def test_published_does_not_resolve_symbol_aliases() -> None:
    """``US500`` aliases the published ``SP500``, but ``fetch_ohlcv`` syncs
    the declared spelling verbatim — resolving the alias here would emit a
    pair the mirror does not serve under that name, so the module must stay
    uncovered until it declares the canonical symbol."""
    assert reqs._published("US500", "1h") is False
    assert reqs._published("SP500", "1h") is True
    assert reqs._published("XAUUSD", "30m") is False


def test_requirements_unions_goldens_and_fetchable_modules() -> None:
    req = reqs.requirements(ROOT)
    # Golden pairs (EURUSD/1h plus the price_channel_bidirectional golden's
    # 1m intrabar frame, XAUUSD/1h) plus the four XAUUSD/1h gated
    # modules — all already covered by the golden fetch set.
    assert req["pairs"] == ["EURUSD:1h", "EURUSD:1m", "XAUUSD:1h"]
    assert req["uncovered"] == EXPECTED_UNCOVERED


def test_module_dataset_requirement_reads_gate_constants(tmp_path: Path) -> None:
    module = tmp_path / "test_fake.py"
    module.write_text(
        'TEST_START = "2025-01-01"\n'
        'TEST_END = "2025-03-31"\n'
        'TEST_SYMBOL = "nas100"\n'
        'TEST_TIMEFRAME = "1H"\n',
        encoding="utf-8",
    )
    assert reqs._module_dataset_requirement(module) == ("NAS100", "1h")


def test_module_dataset_requirement_requires_both_constants(tmp_path: Path) -> None:
    module = tmp_path / "test_partial.py"
    module.write_text('TEST_SYMBOL = "XAUUSD"\n', encoding="utf-8")
    assert reqs._module_dataset_requirement(module) is None
    module.write_text("x = 1\n", encoding="utf-8")
    assert reqs._module_dataset_requirement(module) is None


def test_module_dataset_requirement_rejects_non_literal_gate(
    tmp_path: Path,
) -> None:
    """A computed ``TEST_SYMBOL``/``TEST_TIMEFRAME`` would still engage the
    runtime data gate while the AST scan saw nothing — the module must fail
    the requirements run loudly instead of silently leaving the fetch set."""
    for body in (
        'TEST_SYMBOL = compute_symbol()\nTEST_TIMEFRAME = "1h"\n',
        'TEST_SYMBOL = "XAUUSD"\nTEST_TIMEFRAME = tf_for(symbol)\n',
        'TEST_SYMBOL: str\nTEST_TIMEFRAME = "1h"\n',
        'TEST_SYMBOL, OTHER = "XAUUSD", 1\nTEST_TIMEFRAME = "1h"\n',
        'from gates import TEST_SYMBOL, TEST_TIMEFRAME\n',
        'from gates import SYMBOL as TEST_SYMBOL\nTEST_TIMEFRAME = "1h"\n',
        'def TEST_SYMBOL():\n    return "XAUUSD"\nTEST_TIMEFRAME = "1h"\n',
    ):
        module = tmp_path / "test_computed.py"
        module.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match="string literal"):
            reqs._module_dataset_requirement(module)


def test_module_dataset_requirement_accepts_annotated_literals(
    tmp_path: Path,
) -> None:
    module = tmp_path / "test_annotated.py"
    module.write_text(
        'TEST_SYMBOL: str = "XAUUSD"\nTEST_TIMEFRAME: str = "1h"\n',
        encoding="utf-8",
    )
    assert reqs._module_dataset_requirement(module) == ("XAUUSD", "1h")


def _stage_repo(root: Path) -> None:
    golden = (
        root / "strategies" / "gold" / "reference" / "native_golden.json"
    )
    golden.parent.mkdir(parents=True)
    golden.write_text(
        json.dumps({"job": {"symbols": ["XAUUSD"], "timeframes": ["1h"]}}),
        encoding="utf-8",
    )
    tests_dir = root / "tests" / "strategies"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_published.py").write_text(
        'TEST_SYMBOL = "NAS100"\nTEST_TIMEFRAME = "1h"\n', encoding="utf-8"
    )
    (tests_dir / "test_unpublished_tf.py").write_text(
        'TEST_SYMBOL = "XAUUSD"\nTEST_TIMEFRAME = "30m"\n', encoding="utf-8"
    )
    (tests_dir / "test_unpublished_symbol.py").write_text(
        'TEST_SYMBOL = "AAPL"\nTEST_TIMEFRAME = "1d"\n', encoding="utf-8"
    )
    (tests_dir / "test_ungated.py").write_text("def test_x(): pass\n")


def test_requirements_fetches_the_golden_intrabar_timeframe(tmp_path: Path) -> None:
    """A golden whose ``modeling_resolution`` names a finer frame consumes a
    SECOND dataset per run, so its pair must join the fetch list."""
    _stage_repo(tmp_path)
    golden = tmp_path / "strategies" / "gold" / "reference" / "native_golden.json"
    golden.write_text(
        json.dumps(
            {
                "job": {
                    "symbols": ["XAUUSD"],
                    "timeframes": ["1h"],
                    "modeling_resolution": "1m",
                }
            }
        ),
        encoding="utf-8",
    )
    req = reqs.requirements(tmp_path)
    assert "XAUUSD:1h" in req["pairs"]
    assert "XAUUSD:1m" in req["pairs"]


def test_requirements_skips_intrabar_for_open_close_modeling(tmp_path: Path) -> None:
    _stage_repo(tmp_path)
    golden = tmp_path / "strategies" / "gold" / "reference" / "native_golden.json"
    golden.write_text(
        json.dumps(
            {
                "job": {
                    "symbols": ["XAUUSD"],
                    "timeframes": ["1h"],
                    "modeling_resolution": "open_close",
                }
            }
        ),
        encoding="utf-8",
    )
    req = reqs.requirements(tmp_path)
    assert req["pairs"] == ["NAS100:1h", "XAUUSD:1h"]


def test_requirements_includes_slice_pin_pairs(tmp_path: Path) -> None:
    """``ohlcv_slice_pins.json`` windows are consumed by the synced dataset
    without declaring the gate constants, so their pairs must be fetched
    even when no golden or gated module names them."""
    _stage_repo(tmp_path)
    pins = tmp_path / "tests" / "strategies" / "ohlcv_slice_pins.json"
    pins.write_text(
        json.dumps(
            {
                "slices": [
                    {
                        "source": "dukascopy",
                        "symbol": "eurusd",
                        "timeframe": "4H",
                        "start": "2025-01-01",
                        "end": "2025-03-31",
                        "sha256": "0" * 64,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    req = reqs.requirements(tmp_path)
    assert "EURUSD:4h" in req["pairs"]
    assert req["uncovered"] == {
        "tests/strategies/test_unpublished_symbol.py": "AAPL:1d",
        "tests/strategies/test_unpublished_tf.py": "XAUUSD:30m",
    }


def test_requirements_classifies_against_the_published_set(tmp_path: Path) -> None:
    _stage_repo(tmp_path)
    req = reqs.requirements(tmp_path)
    # NAS100/1h is published; XAUUSD/1h comes from the golden; the 30m and
    # AAPL pairs are outside the weekly mirror and land in uncovered.
    assert req["pairs"] == ["NAS100:1h", "XAUUSD:1h"]
    assert req["uncovered"] == {
        "tests/strategies/test_unpublished_symbol.py": "AAPL:1d",
        "tests/strategies/test_unpublished_tf.py": "XAUUSD:30m",
    }


def test_github_output_lists_pairs_and_uncovered_modules(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert reqs.main(["--github-output"]) == 0
    out_lines = capsys.readouterr().out.splitlines()
    assert out_lines[0] == "pairs=EURUSD:1h EURUSD:1m XAUUSD:1h"
    assert out_lines[1].startswith("uncovered_modules=tests/strategies/")
    assert "test_channel_breakout.py" in out_lines[1]


def test_requirements_names_the_file_on_malformed_pins_json(
    tmp_path: Path,
) -> None:
    """A malformed ``ohlcv_slice_pins.json`` fails naming its path."""
    _stage_repo(tmp_path)
    pins = tmp_path / "tests" / "strategies" / "ohlcv_slice_pins.json"
    pins.write_text('{"slices": [', encoding="utf-8")
    with pytest.raises(ValueError, match=r"ohlcv_slice_pins\.json"):
        reqs.requirements(tmp_path)


def test_module_dataset_requirement_warns_on_unscannable_module(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreadable/syntax-broken module must warn on stderr — a silent
    drop would remove its pair from the fetch set with no trace."""
    module = tmp_path / "test_broken.py"
    module.write_text("def test_x(:\n", encoding="utf-8")
    assert reqs._module_dataset_requirement(module) is None
    err = capsys.readouterr().err
    assert "warning: cannot scan" in err
    assert "test_broken.py" in err


def test_module_dataset_requirement_scans_nested_module_scope(
    tmp_path: Path,
) -> None:
    """A gate declaration inside a top-level ``if`` still binds the module
    attribute at import, so the scan must see it — and a computed one must
    fail loudly like any other non-literal binding."""
    module = tmp_path / "test_nested.py"
    module.write_text(
        'import os\n'
        'if os.environ.get("CI"):\n'
        '    TEST_SYMBOL = "XAUUSD"\n'
        '    TEST_TIMEFRAME = "1h"\n',
        encoding="utf-8",
    )
    assert reqs._module_dataset_requirement(module) == ("XAUUSD", "1h")

    module.write_text(
        'try:\n'
        '    TEST_SYMBOL = compute_symbol()\n'
        'except Exception:\n'
        '    TEST_SYMBOL = "XAUUSD"\n'
        'TEST_TIMEFRAME = "1h"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="string literal"):
        reqs._module_dataset_requirement(module)


def test_requirements_rejects_malformed_slice_pin_entries(
    tmp_path: Path,
) -> None:
    """A pin entry without usable symbol/timeframe must fail naming the
    file — a raw ``KeyError`` or a ``NONE:tf`` pair names nothing useful."""
    _stage_repo(tmp_path)
    pins = tmp_path / "tests" / "strategies" / "ohlcv_slice_pins.json"
    for bad in (
        {"slices": [{"symbol": "XAUUSD"}]},
        {"slices": [{"symbol": None, "timeframe": "1h"}]},
        {"slices": [{"symbol": "  ", "timeframe": "1h"}]},
        {"slices": "not-a-list"},
        {"slices": ["not-a-mapping"]},
    ):
        pins.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError, match=r"ohlcv_slice_pins\.json"):
            reqs.slice_pin_pairs(tmp_path)


def test_strategy_test_requirements_finds_gated_modules_in_subdirectories(
    tmp_path: Path,
) -> None:
    """#563: pytest collects ``tests/strategies`` recursively, so a gated module
    in a subdirectory runs in the strict step; its pair must be in the fetch
    list too, or it fails there for missing data nobody fetched."""
    nested = tmp_path / "tests" / "strategies" / "family"
    nested.mkdir(parents=True)
    (nested / "test_nested_gate.py").write_text(
        'TEST_SYMBOL = "XAUUSD"\nTEST_TIMEFRAME = "1h"\n', encoding="utf-8"
    )
    assert reqs.strategy_test_requirements(tmp_path) == {
        "tests/strategies/family/test_nested_gate.py": "XAUUSD:1h"
    }


def test_the_strict_data_steps_set_fail_on_missing_data() -> None:
    """#563: the dataset-gated strategy and golden steps must run with
    FAIL_ON_MISSING_DATA=1; dropping it would turn missing data back into a
    silent skip with every check green."""
    import yaml

    workflow = yaml.safe_load(
        (reqs.ROOT / ".github" / "workflows" / "ohlcv-data-tests.yml").read_text(
            encoding="utf-8"
        )
    )
    steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
    ]
    by_name = {step.get("name"): step for step in steps}
    for name in (
        "Strategy tests on the synced dataset",
        "Native golden tests on the synced dataset",
    ):
        assert name in by_name, f"step {name!r} is missing"
        env = by_name[name].get("env", {})
        assert str(env.get("FAIL_ON_MISSING_DATA")) == "1", (
            f"step {name!r} does not set FAIL_ON_MISSING_DATA=1"
        )
