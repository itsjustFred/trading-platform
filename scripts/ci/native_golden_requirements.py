#!/usr/bin/env python3
"""Print the OHLCV ``(symbol, timeframe)`` pairs the native goldens need (#479).

``ohlcv-data-tests.yml`` uses this so the R2 sync fetches exactly the slices
the golden tests consume — no more, no less. Pairs are emitted explicitly
(``SYM:TF``) rather than as a symbols x timeframes cross product: once
goldens span two timeframes the cross product would demand combinations that
do not exist on the mirror and abort the fetch (#563). Golden ``job`` blocks
store platform timeframe spellings already (``1h``, ``15m``), which are the
spellings ``fetch-ohlcv`` accepts.

Run from the repository root::

    python -m scripts.ci.native_golden_requirements
    python -m scripts.ci.native_golden_requirements --github-output
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from runner.engines.contract import resolve_intrabar_timeframe

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_GLOB = "strategies/*/reference/native_golden.json"


def pairs(root: Path = ROOT) -> list[tuple[str, str]]:
    """Sorted unique ``(SYMBOL, timeframe)`` pairs declared by the goldens."""
    found: set[tuple[str, str]] = set()
    for path in sorted(root.glob(GOLDEN_GLOB)):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read golden {path}: {exc}") from exc
        job = payload.get("job") or {}
        symbols = [str(s).upper() for s in job.get("symbols") or []]
        timeframes = [str(t).lower() for t in job.get("timeframes") or []]
        # The cross product belongs to the job spec, not to the union across
        # goldens: each golden's own symbols x timeframes is exactly what its
        # run_job consumes.
        # ``modeling_resolution`` loads a SECOND dataset per run (the intrabar
        # frame the engine fills pending orders and stops from); without it
        # here the R2 sync would not fetch that pair and the golden run would
        # die on a missing file. The JobSpec default (absent key) is
        # ``open_close``, which resolves to no intrabar frame.
        resolution = str(job.get("modeling_resolution") or "open_close")
        for symbol in symbols:
            for timeframe in timeframes:
                found.add((symbol, timeframe))
                intrabar = resolve_intrabar_timeframe(timeframe, resolution)
                if intrabar:
                    found.add((symbol, str(intrabar).lower()))
    return sorted(found)


def requirements(root: Path = ROOT) -> dict[str, list[str]]:
    """The fetch list as ``SYM:TF`` strings, ready for ``fetch-ohlcv --pairs``."""
    return {"pairs": [f"{symbol}:{timeframe}" for symbol, timeframe in pairs(root)]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--github-output",
        action="store_true",
        help="Print GitHub Actions output assignments instead of JSON",
    )
    args = parser.parse_args(argv)
    try:
        req = requirements()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.github_output:
        print(f"pairs={' '.join(req['pairs'])}")
    else:
        print(json.dumps(req, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
