"""Pin the derived MT5 reference reports to facts recorded from the XLSX.

``strategies/intraday_volatility_breakout/reference/*.htm`` are DERIVED
artifacts: they were produced by ``scripts/mt5_xlsx_report_to_html.py`` from
the archived MT5 XLSX exports in ``reference/original_xlsx/`` (kept as
non-parsed evidence; the XLSX importer was removed). They are not real MT5
HTML exports — a maintainer may replace them with genuine GUI exports.

These tests pin each derived file to constants recorded from the original
XLSX reports (trade counts, net profit, and a stable SHA-256 over the parsed
trade list) so any drift between the derived HTML and the archived evidence
fails loudly. No openpyxl is needed: the expected values are constants.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from validation.importers.mt5_html import MT5HTMLImporter

REFERENCE_DIR = (
    Path(__file__).resolve().parents[2]
    / "strategies"
    / "intraday_volatility_breakout"
    / "reference"
)

# (file, trade_count, total_pnl, sha256 of [trade.to_dict() for trade in trades])
# Hashes recorded from the archived XLSX reports via the pre-removal
# MT5XLSXImporter on main; verified identical after the XLSX->HTML conversion.
EXPECTED = {
    "EURUSD_H1": (
        492,
        21868.81,
        "780724f7fbc952806b9ff4f25f92a20811f7f65088273322d8214a9490ecd9aa",
    ),
    "NAS100_M15": (
        597,
        43791.14,
        "f4e7fb605fa37fe8d8082b7b43c53c7bf00ca31e120c81368c79c68b37ea5237",
    ),
    "SP500_M1": (
        512,
        39255.92,
        "b0e0930869f3f7089ccc8803d53d5e5078c93fc5ca3a2a85ddd03750f8df2c49",
    ),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_derived_report_matches_xlsx_facts(name: str) -> None:
    count, net_pnl, digest = EXPECTED[name]
    ref = MT5HTMLImporter().load(REFERENCE_DIR / f"{name}.htm")

    assert len(ref.trades) == count
    assert ref.stats["total_pnl"] == pytest.approx(net_pnl)

    blob = json.dumps(
        [t.to_dict() for t in ref.trades], sort_keys=True, default=str
    )
    assert hashlib.sha256(blob.encode()).hexdigest() == digest


def test_original_xlsx_evidence_is_archived_not_parsed() -> None:
    """The original XLSX exports stay in the repo as archived evidence."""
    archived = REFERENCE_DIR / "original_xlsx"
    for name in EXPECTED:
        assert (archived / f"{name}.xlsx").is_file()
