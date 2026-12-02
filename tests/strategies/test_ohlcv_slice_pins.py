"""Verify the pinned OHLCV window hashes in ``ohlcv_slice_pins.json`` (#474).

The weekly Dukascopy pipeline appends to the mirrored parquet files, so a
file-level hash would drift every week. What must stay pinned is the exact
slice each dataset-backed strategy test consumes. This module recomputes
``shared.ohlcv_slice.window_slice_hash`` for every pinned window against the
``TP_TEST_OHLCV_DIR`` opt-in and fails — never skips — on a mismatch or a
missing dataset, so a silent data change cannot re-baseline a golden.

Without ``TP_TEST_OHLCV_DIR`` the check skips like every other
dataset-backed test; CI sets the variable, which is what makes the pins
load-bearing there. The canonical hashing recipe (column order, dtypes,
timezone) is documented in ``shared.ohlcv_slice``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from shared import ohlcv_slice
from shared.constants import DATA_DIR
from tests.helpers import (
    TEST_OHLCV_DIR_ENV,
    resolve_ohlcv_root,
    resolve_store_data_root,
)

PINS_PATH = Path(__file__).with_name("ohlcv_slice_pins.json")


def _load_pins() -> list[dict]:
    payload = json.loads(PINS_PATH.read_text(encoding="utf-8"))
    slices = payload.get("slices")
    assert isinstance(slices, list), "ohlcv_slice_pins.json 'slices' is not a list"
    assert slices, "ohlcv_slice_pins.json has no slices"
    for entry in slices:
        for key in ("source", "symbol", "timeframe", "start", "end", "sha256"):
            assert entry.get(key), f"pin entry missing {key!r}: {entry}"
    return slices


def test_pins_file_is_well_formed():
    """Structural check that runs even without a dataset."""
    _load_pins()


@pytest.mark.parametrize(
    "pin",
    _load_pins(),
    ids=lambda p: f"{p['symbol']}/{p['timeframe']}/{p['start']}",
)
def test_pinned_slice_hash_matches(pin):
    ohlcv_root = resolve_ohlcv_root(DATA_DIR)
    if not str(os.environ.get(TEST_OHLCV_DIR_ENV, "")).strip():
        pytest.skip(
            f"no local OHLCV dataset: set {TEST_OHLCV_DIR_ENV} to verify "
            "the pinned slice hashes"
        )
    data_root = resolve_store_data_root(ohlcv_root)
    try:
        actual = ohlcv_slice.window_slice_hash(
            data_root,
            source=pin["source"],
            symbol=pin["symbol"],
            timeframe=pin["timeframe"],
            start=pin["start"],
            end=pin["end"],
        )
    except LookupError as exc:
        raise AssertionError(
            f"pinned slice {pin['symbol']}/{pin['timeframe']} "
            f"{pin['start']}..{pin['end']} is not readable under {ohlcv_root}: {exc}"
        ) from exc
    assert actual == pin["sha256"], (
        f"OHLCV slice changed: {pin['symbol']}/{pin['timeframe']} "
        f"{pin['start']}..{pin['end']} ({pin.get('used_by', 'unknown')})\n"
        f"  pinned: {pin['sha256']}\n"
        f"  actual: {actual}\n"
        "If the change is intentional, re-pin with "
        "shared.ohlcv_slice.window_slice_hash and update the affected "
        "test expectations in the same commit."
    )
