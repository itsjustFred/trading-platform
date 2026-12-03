#!/usr/bin/env python3
"""Generate golden fixture JSON files from MT5 HTML backtest reports."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from validation.importers.mt5_html import MT5HTMLImporter
from validation.reference import ValidationReference

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "validation" / "goldens"
REPORTS = [
    (
        PROJECT_ROOT
        / "strategies"
        / "intraday_volatility_breakout"
        / "reference"
        / "EURUSD_H1.htm",
        "eurusd_h1_golden.json",
    ),
    (
        PROJECT_ROOT
        / "strategies"
        / "intraday_volatility_breakout"
        / "reference"
        / "NAS100_M15.htm",
        "nas100_m15_golden.json",
    ),
    (
        PROJECT_ROOT
        / "strategies"
        / "intraday_volatility_breakout"
        / "reference"
        / "SP500_M1.htm",
        "sp500_m1_golden.json",
    ),
]


def generate() -> None:
    importer = MT5HTMLImporter()
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)

    for source_path, filename in REPORTS:
        if not source_path.exists():
            print(f"[ERROR] Report not found: {source_path}", file=sys.stderr)
            sys.exit(1)

        ref: ValidationReference = importer.load(source_path)
        json_path = FIXTURE_DIR / filename

        # model_dump(mode="json") converts datetimes/dates to ISO strings
        data = ref.model_dump(mode="json")
        # run_regression resolves a relative source_path against the golden
        # file's directory, so store the report path relative to FIXTURE_DIR
        # — portable across machines, unlike the importer's absolute path.
        data["source_path"] = Path(
            os.path.relpath(source_path, FIXTURE_DIR)
        ).as_posix()
        json_path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"[OK] {filename}  ({len(ref.trades)} trades)")


if __name__ == "__main__":
    generate()
