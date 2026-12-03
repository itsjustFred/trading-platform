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
        pytest.skip(
            f"no local OHLCV dataset: set {TEST_OHLCV_DIR_ENV} to verify "
            "the native strategy goldens"
        )
    return resolve_store_data_root(resolve_ohlcv_root(DATA_DIR))


@pytest.mark.parametrize(
    "path",
    discover_goldens(ROOT),
    ids=lambda path: path.parent.parent.name,
)
def test_native_golden_matches_fresh_run_job(path: Path) -> None:
    data_root = _data_root()
    golden = load_golden(path)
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
