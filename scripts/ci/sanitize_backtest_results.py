#!/usr/bin/env python3
"""Strip per-bar indicator series from ``result.json`` files before upload.

``runner.job run`` writes each job's ``result.json`` as the full
``BacktestResult`` (``shared.models::BacktestResult``), whose ``indicators``
list carries one value per bar — series like SMA overlays computed from the
OHLCV frame. The ``backtest-job-results`` artifact is public, so
``.github/workflows/backtest-job.yml`` runs this module between
``runner.job run`` and ``upload-artifact``: every ``result.json`` under the
given directory has its ``indicators`` key removed. Trades, stats, meta,
drawings and the equity curve stay — the same "no per-bar series derived
from prices" policy the parity workflow's ``collect_platform`` applies by
copying only ``trades.parquet``/``stats.json``/``job.json``.

Stdlib only: the workflow runs it with ``uv run --no-sync`` and it must
work even when the job set failed before producing anything.

Run from the repository root::

    python -m scripts.ci.sanitize_backtest_results backtest-results
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

#: Top-level ``result.json`` keys that hold per-bar series derived from the
#: OHLCV frame. ``equity_curve`` is deliberately NOT here: the lead decision
#: on #585 keeps it — it is mark-to-market equity, not a price series.
_STRIPPED_KEYS = ("indicators",)


def strip_result_series(root: Path) -> list[Path]:
    """Remove ``_STRIPPED_KEYS`` from every ``result.json`` under ``root``.

    Returns the paths rewritten. A missing root is a no-op (a run that
    failed before ``runner.job`` wrote anything still reaches the upload
    step, which warns on no files). Invalid JSON fails loudly — a corrupt
    result file must not ship silently.
    """
    if not root.is_dir():
        return []
    rewritten: list[Path] = []
    for result_path in sorted(root.rglob("result.json")):
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot parse {result_path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"{result_path} is not a JSON object")
        if not any(key in payload for key in _STRIPPED_KEYS):
            continue
        for key in _STRIPPED_KEYS:
            payload.pop(key, None)
        result_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        rewritten.append(result_path)
    return rewritten


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.ci.sanitize_backtest_results",
        description="Strip per-bar indicator series from result.json files "
        "before the backtest-job artifact upload.",
    )
    parser.add_argument(
        "root",
        type=Path,
        help="Result tree root (e.g. backtest-results); scanned recursively "
        "for result.json files",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        rewritten = strip_result_series(args.root)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for path in rewritten:
        print(f"stripped per-bar series from {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
