#!/usr/bin/env python3
"""Print the OHLCV symbols/timeframes the native goldens need (#479).

``ohlcv-data-tests.yml`` uses this so the R2 sync fetches exactly the slices
the golden tests consume — no more, no less. Golden ``job`` blocks store
platform timeframe spellings already (``1h``, ``15m``), which are the
spellings ``fetch-ohlcv`` accepts.

Run from the repository root::

    python -m scripts.ci.native_golden_requirements
    python -m scripts.ci.native_golden_requirements --github-output
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_GLOB = "strategies/*/reference/native_golden.json"


def requirements(root: Path = ROOT) -> dict[str, list[str]]:
    """Sorted unique symbols/timeframes declared by every native golden."""
    symbols: set[str] = set()
    timeframes: set[str] = set()
    for path in sorted(root.glob(GOLDEN_GLOB)):
        payload = json.loads(path.read_text(encoding="utf-8"))
        job = payload.get("job") or {}
        symbols.update(str(symbol).upper() for symbol in job.get("symbols") or [])
        timeframes.update(str(tf).lower() for tf in job.get("timeframes") or [])
    return {"symbols": sorted(symbols), "timeframes": sorted(timeframes)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--github-output",
        action="store_true",
        help="Print GitHub Actions output assignments instead of JSON",
    )
    args = parser.parse_args(argv)
    req = requirements()
    if args.github_output:
        print(f"symbols={' '.join(req['symbols'])}")
        print(f"timeframes={' '.join(req['timeframes'])}")
    else:
        print(json.dumps(req, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
