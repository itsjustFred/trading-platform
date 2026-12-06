"""Legacy backtest entry points vs ``run_job`` on the real golden slices (#556).

#556 requires results to stay byte-identical where nothing should change.
``tests/strategies/test_native_goldens.py`` pins a fresh ``run_job`` against the
committed golden; this module closes the other half: for every golden slice
it builds the run the way ``runner.cli run`` and a ``runner.backtest_grid``
cell do and requires the same trades and engine-stat values as ``run_job``
(exact equality — see ``tests/helpers/entrypoint_differential.py`` for the
comparison and the two normalisations it makes).

Gating is the golden module's, imported rather than copied: slice discovery
(``discover_goldens``), ``TP_TEST_OHLCV_DIR`` resolution and the
``FAIL_ON_MISSING_DATA`` strategies gate, so without a dataset every test here
skips locally and fails under the strict CI step. A skip is not a pass. The
test logic itself is proven offline on a synthetic store by
``tests/test_native_golden_entrypoints.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.generate_native_goldens import discover_goldens, load_golden
from tests.helpers.entrypoint_differential import (
    ENTRY_POINTS,
    assert_entry_point_matches_run_job,
)
from tests.strategies.test_native_goldens import (
    STRATEGIES_DIR,
    _data_root,
    _require_golden_coverage,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
@pytest.mark.parametrize(
    "path",
    discover_goldens(ROOT),
    ids=lambda path: path.parent.parent.name,
)
def test_entry_point_matches_run_job_on_golden_slice(
    path: Path, entry_point: str, tmp_path: Path
) -> None:
    data_root = _data_root()
    golden = load_golden(path)
    if golden["slice"]["sha256"] == "0" * 64:
        pytest.fail(
            f"{path} is an ungenerated seed (all-zero slice.sha256); "
            "regenerate it with `python -m scripts.generate_native_goldens`"
        )
    _require_golden_coverage(golden)
    assert_entry_point_matches_run_job(
        entry_point, golden, data_root, STRATEGIES_DIR, tmp_path
    )
