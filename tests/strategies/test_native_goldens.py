"""Dataset-backed native golden checks for integrated strategies (#479).

Each ``strategies/<name>/reference/native_golden.json`` is regenerated in
memory through ``runner.job.run_job`` against the ``TP_TEST_OHLCV_DIR`` opt-in
and compared byte-for-byte (canonical JSON) with the committed file. The
window's ``shared/ohlcv_slice.py`` hash is recomputed in the same pass, so an
in-window data change fails here with the pinned vs actual golden diff.

Without ``TP_TEST_OHLCV_DIR`` every check skips like the other
dataset-backed strategy tests; CI sets the variable, which is what makes the
goldens load-bearing there. A skip is not a pass.
"""

from __future__ import annotations

import difflib
import os
from pathlib import Path

import pytest

from scripts.generate_native_goldens import (
    build_golden_payload,
    canonical_golden_text,
    discover_goldens,
    load_golden,
)
from shared.constants import DATA_DIR
from tests.helpers import (
    TEST_OHLCV_DIR_ENV,
    resolve_ohlcv_root,
    resolve_store_data_root,
)

ROOT = Path(__file__).resolve().parents[2]
STRATEGIES_DIR = ROOT / "strategies"


def _data_root() -> Path:
    if not str(os.environ.get(TEST_OHLCV_DIR_ENV, "")).strip():
        # Route through the strategies data gate so FAIL_ON_MISSING_DATA=1
        # (set on this module's CI step) fails instead of skipping: a skip
        # here would silently zero out the only enforcement of the goldens.
        import conftest as strategies_gate

        strategies_gate._data_gate_result(
            f"no local OHLCV dataset: set {TEST_OHLCV_DIR_ENV} to verify "
            "the native strategy goldens"
        )
    return resolve_store_data_root(resolve_ohlcv_root(DATA_DIR))


def test_data_root_skips_without_dataset(monkeypatch: pytest.MonkeyPatch) -> None:
    import conftest as strategies_gate

    monkeypatch.delenv(TEST_OHLCV_DIR_ENV, raising=False)
    # Pin the lenient branch: the strict CI step exports
    # FAIL_ON_MISSING_DATA=1, under which the gate fails instead of skipping.
    monkeypatch.setattr(strategies_gate, "FAIL_ON_MISSING_DATA", False)
    with pytest.raises(pytest.skip.Exception, match="no local OHLCV dataset"):
        _data_root()


def test_data_root_fails_under_fail_on_missing_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conftest as strategies_gate

    monkeypatch.delenv(TEST_OHLCV_DIR_ENV, raising=False)
    monkeypatch.setattr(strategies_gate, "FAIL_ON_MISSING_DATA", True)
    with pytest.raises(pytest.fail.Exception, match="FAIL_ON_MISSING_DATA"):
        _data_root()


def _require_golden_coverage(golden: dict) -> None:
    """Enforce the golden's dataset window through the strategies gate.

    Runs even when ``TP_TEST_OHLCV_DIR`` is set: under
    ``FAIL_ON_MISSING_DATA=1`` a synced-but-missing dataset must fail,
    not skip — a skip would silently unpin that golden.
    """
    import conftest as strategies_gate

    job = golden["job"]
    strategies_gate._require_ohlcv_coverage(
        job["symbols"][0],
        job["timeframes"][0],
        job["range"]["from"],
        job["range"]["to"],
    )


def test_golden_coverage_fails_under_fail_on_missing_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import conftest as strategies_gate

    monkeypatch.setenv(TEST_OHLCV_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(strategies_gate, "FAIL_ON_MISSING_DATA", True)
    golden = {
        "job": {
            "symbols": ["XAUUSD"],
            "timeframes": ["1h"],
            "range": {"from": "2025-01-01", "to": "2025-01-31"},
        }
    }
    with pytest.raises(pytest.fail.Exception, match="missing OHLCV dataset"):
        _require_golden_coverage(golden)


def test_golden_coverage_skips_without_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import conftest as strategies_gate

    monkeypatch.setenv(TEST_OHLCV_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(strategies_gate, "FAIL_ON_MISSING_DATA", False)
    golden = {
        "job": {
            "symbols": ["XAUUSD"],
            "timeframes": ["1h"],
            "range": {"from": "2025-01-01", "to": "2025-01-31"},
        }
    }
    with pytest.raises(pytest.skip.Exception, match="missing OHLCV dataset"):
        _require_golden_coverage(golden)


@pytest.mark.parametrize(
    "path",
    discover_goldens(ROOT),
    ids=lambda path: path.parent.parent.name,
)
def test_native_golden_matches_fresh_run_job(path: Path) -> None:
    data_root = _data_root()
    golden = load_golden(path)
    if golden["slice"]["sha256"] == "0" * 64:
        pytest.fail(
            f"{path} is an ungenerated seed (all-zero slice.sha256); "
            "regenerate it with `python -m scripts.generate_native_goldens`"
        )
    _require_golden_coverage(golden)
    actual = build_golden_payload(path, data_root, strategies_dir=STRATEGIES_DIR)
    expected_text = canonical_golden_text(golden)
    actual_text = canonical_golden_text(actual)
    if actual_text != expected_text:
        diff = "".join(
            difflib.unified_diff(
                expected_text.splitlines(keepends=True),
                actual_text.splitlines(keepends=True),
                fromfile=f"{path} (committed)",
                tofile=f"{path} (fresh run_job)",
            )
        )
        pytest.fail(
            f"native golden differs for {golden['strategy']}:\n{diff}\n"
            "If the change is intentional, regenerate with "
            "`python -m scripts.generate_native_goldens --data-dir <root> "
            "--reason \"<why>\"` and state the reason in the PR."
        )
