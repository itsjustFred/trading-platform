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

# (file, trade_count, total_pnl, sha256 of [trade.to_dict() for trade in trades],
#  (max_drawdown_abs, max_drawdown_max_abs, max_drawdown_max_pct))
# Values recorded from the archived XLSX reports; the drawdown triple pins
# the absolut row separately from the maximal row's absolute part.
EXPECTED = {
    "EURUSD_H1": (
        492,
        21868.81,
        "780724f7fbc952806b9ff4f25f92a20811f7f65088273322d8214a9490ecd9aa",
        (499.6, 6617.58, 5.52),
    ),
    "NAS100_M15": (
        597,
        43791.14,
        "f4e7fb605fa37fe8d8082b7b43c53c7bf00ca31e120c81368c79c68b37ea5237",
        (297.81, 8258.71, 7.33),
    ),
    "SP500_M1": (
        512,
        39255.92,
        "b0e0930869f3f7089ccc8803d53d5e5078c93fc5ca3a2a85ddd03750f8df2c49",
        (409.24, 5395.97, 4.12),
    ),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_derived_report_matches_xlsx_facts(name: str) -> None:
    count, net_pnl, digest, drawdown = EXPECTED[name]
    ref = MT5HTMLImporter().load(REFERENCE_DIR / f"{name}.htm")

    assert len(ref.trades) == count
    assert ref.stats["total_pnl"] == pytest.approx(net_pnl)
    dd_abs, dd_max_abs, dd_max_pct = drawdown
    assert ref.stats["max_drawdown_abs"] == pytest.approx(dd_abs)
    assert ref.stats["max_drawdown_max_abs"] == pytest.approx(dd_max_abs)
    assert ref.stats["max_drawdown_max_pct"] == pytest.approx(dd_max_pct)
    # In these reports the relative and maximal troughs coincide, so the
    # relative row's money equals the maximal row's; the keys stay distinct.
    assert ref.stats["max_drawdown_rel_abs"] == pytest.approx(dd_max_abs)
    assert ref.stats["max_drawdown_pct"] == pytest.approx(dd_max_pct)
    assert "max_drawdown_equity_rel_abs" in ref.stats

    blob = json.dumps(
        [t.to_dict() for t in ref.trades], sort_keys=True, default=str
    )
    assert hashlib.sha256(blob.encode()).hexdigest() == digest


def test_parsed_report_period_round_trips_to_cross_platform() -> None:
    """Contract: the importer's parsed_meta.report_period shape is exactly
    what cross_platform._meta_report_period consumes for CAGR."""
    from validation.statistics.cross_platform import _meta_report_period

    ref = MT5HTMLImporter().load(REFERENCE_DIR / "EURUSD_H1.htm")
    period = _meta_report_period(ref.raw_metadata["parsed_meta"])
    assert period is not None
    start, end = period
    assert start.isoformat() == "2018-01-01T00:00:00+00:00"
    assert end.isoformat() == "2026-06-23T00:00:00+00:00"


def test_original_xlsx_evidence_is_archived_not_parsed() -> None:
    """The original XLSX exports stay in the repo as archived evidence."""
    archived = REFERENCE_DIR / "original_xlsx"
    for name in EXPECTED:
        assert (archived / f"{name}.xlsx").is_file()
