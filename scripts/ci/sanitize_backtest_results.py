#!/usr/bin/env python3
"""Rebuild job artifacts to the public allow-list before upload.

``runner.job run`` writes each job's ``result.json`` as the full
``BacktestResult`` (``shared.models::BacktestResult``): the per-bar
``equity_curve``, ``indicators``, strategy-controlled ``drawings``, the
whole ``meta`` block and ``stats`` — including ``daily_returns``. The
``backtest-job-results`` artifact is public, and on an intraday spec the
per-bar equity curve is an affine image of the price series while open
(see the #585 review), so ``.github/workflows/backtest-job.yml`` runs this
module between ``runner.job run`` and ``upload-artifact``.

This is an ALLOW-LIST, not a deny-list: every file is rebuilt by
construction, so a ``BacktestResult`` field added later is dropped by
default until it is reviewed and named here.

What the artifact keeps:

- ``job.json`` — untouched; it is the resolved spec echo.
- ``trades.parquet`` — untouched; the trades list.
- ``stats.json`` — scalar stats only (see ``_sanitize_stats``).
- ``result.json`` — rebuilt to exactly ``trades``, ``stats`` and, for
  intraday specs only, ``daily_equity_curve`` (the DAILY series from
  ``meta.data.daily_equity_curve``, promoted to a top-level key). The
  per-bar ``equity_curve``, ``drawings``, ``indicators``, ``meta``,
  ``equity_evidence_status`` and every unknown key are dropped.
- ``summary.json`` — untouched except each ``jobs[]`` entry's ``stats``
  gets the same ``_sanitize_stats`` filter, keyed on that job's own
  ``timeframe``.

Those five names are the WHOLE allowed file set: ``sanitize_tree`` fails
on any other file under the root — including ``*.tmp-*`` atomic-write
staging siblings a SIGTERM'd ``run_job`` can orphan with the full raw
``BacktestResult`` inside — so the upload gate closes instead of shipping
an unsanitized file.

"Daily" series are only safe when the spec timeframe is intraday: on a
``1d``/``1w`` spec one "daily" point IS one bar, so ``daily_returns`` and
``daily_equity_curve`` are per-bar price-derived series and are dropped.
The spec timeframe is read from the sibling ``job.json`` (the resolved
single-job spec) with ``result.json``'s own ``meta.data.job_spec`` /
``execution_context`` as fallback; anything unrecognised fails CLOSED —
daily series are dropped rather than risk publishing per-bar data.

Stats keep scalar values plus the bounded provenance keys
``undefined_metrics`` and ``price_basis``; ``daily_returns`` survives only
for intraday specs, and any other non-scalar stats key is dropped.

Stdlib only: the workflow runs it with ``uv run --no-sync`` and it must
work even when the job set failed before producing anything.

Run from the repository root::

    python -m scripts.ci.sanitize_backtest_results backtest-results
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

#: Spec timeframes whose "daily" bucketing is genuinely finer than a bar.
#: Mirrors the fixed-duration sub-daily half of
#: ``shared.constants._FIXED_DURATION_TIMEFRAMES``; ``1d``/``1w`` and any
#: unrecognised value fail closed (daily series dropped). Kept as a
#: literal so this module stays stdlib-only — the spec's ``timeframes``
#: are already normalised platform spellings by ``runner.job.JobSpec``.
_INTRADAY_TIMEFRAMES = frozenset(
    {"tick", "s1", "1m", "5m", "15m", "30m", "1h", "4h"}
)

_SCALAR_TYPES = (str, int, float, bool, type(None))

#: Non-scalar ``stats`` keys that are bounded provenance, not series:
#: ``undefined_metrics`` is a list of metric names and ``price_basis`` a
#: small symbol->basis map. ``daily_returns`` is handled separately — it
#: is the one series-shaped stats member and survives only for intraday
#: specs. Every other non-scalar stats key is dropped: a future per-bar
#: stats field must not reach the public artifact by default.
_STATS_BOUNDED_KEYS = frozenset({"undefined_metrics", "price_basis"})

#: Every filename the public artifact may contain — the ``run_job``
#: contract plus ``summary.json``. Anything else under the root fails the
#: sanitize: a file this module does not rebuild would upload verbatim.
_ALLOWED_FILE_NAMES = frozenset(
    {"job.json", "trades.parquet", "result.json", "stats.json", "summary.json"}
)


def _is_intraday(timeframes: Any) -> bool:
    """True only when EVERY declared spec timeframe is sub-daily."""
    if not isinstance(timeframes, (list, tuple)) or not timeframes:
        return False
    normalized = [str(tf or "").strip().lower() for tf in timeframes]
    if not all(normalized):
        return False
    return all(tf in _INTRADAY_TIMEFRAMES for tf in normalized)


def _result_timeframes(payload: dict) -> list[str]:
    """The spec timeframe(s) a ``result.json`` declares, if any.

    ``meta.data.job_spec.timeframes`` is the resolved single-job spec —
    authoritative. ``execution_context.timeframe`` and top-level
    ``meta.data.timeframes`` are fallbacks for artifacts that predate the
    ``job_spec`` echo.
    """
    meta = payload.get("meta")
    data = meta.get("data") if isinstance(meta, dict) else None
    if not isinstance(data, dict):
        return []
    job_spec = data.get("job_spec")
    if isinstance(job_spec, dict):
        timeframes = job_spec.get("timeframes")
        if isinstance(timeframes, list) and timeframes:
            return [str(tf) for tf in timeframes]
    context = data.get("execution_context")
    if isinstance(context, dict) and context.get("timeframe"):
        return [str(context["timeframe"])]
    timeframes = data.get("timeframes")
    if isinstance(timeframes, list):
        return [str(tf) for tf in timeframes]
    return []


def _job_json_timeframes(job_json: Path) -> list[str]:
    """``timeframes`` from a sibling ``job.json``, or ``[]`` if unreadable."""
    try:
        payload = json.loads(job_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    timeframes = payload.get("timeframes") if isinstance(payload, dict) else None
    return [str(tf) for tf in timeframes] if isinstance(timeframes, list) else []


def _sanitize_stats(stats: dict, *, intraday: bool) -> dict:
    """Scalar stats plus bounded provenance; ``daily_returns`` iff intraday."""
    kept: dict[str, Any] = {}
    for key, value in stats.items():
        if key == "daily_returns":
            if intraday:
                kept[key] = value
        elif isinstance(value, _SCALAR_TYPES) or key in _STATS_BOUNDED_KEYS:
            kept[key] = value
    return kept


def _sanitize_result_payload(payload: dict, *, intraday: bool) -> dict:
    """Construct the allow-listed ``result.json`` payload.

    Only ``trades``, ``stats`` and (intraday only) ``daily_equity_curve``
    survive. The daily curve is read from ``meta.data.daily_equity_curve``;
    a top-level ``daily_equity_curve`` is also accepted so an
    already-sanitized file survives a second pass — a raw
    ``BacktestResult`` never carries that top-level key, and its per-bar
    ``equity_curve`` is never promoted.
    """
    out: dict[str, Any] = {}
    if "trades" in payload:
        out["trades"] = payload["trades"]
    stats = payload.get("stats")
    if isinstance(stats, dict):
        out["stats"] = _sanitize_stats(stats, intraday=intraday)

    daily_curve: Any = None
    meta = payload.get("meta")
    data = meta.get("data") if isinstance(meta, dict) else None
    if isinstance(data, dict):
        daily_curve = data.get("daily_equity_curve")
    if daily_curve is None and "meta" not in payload:
        # Already-sanitized shape: the top-level key is the daily series a
        # previous pass promoted. A payload that still carries ``meta`` is
        # a raw result — its top-level ``daily_equity_curve`` (if any) is
        # not trusted.
        daily_curve = payload.get("daily_equity_curve")
    if intraday and isinstance(daily_curve, list) and daily_curve:
        out["daily_equity_curve"] = daily_curve
    return out


def _sanitize_summary(payload: dict) -> dict:
    """``summary.json`` with each ``jobs[]`` entry's stats filtered."""
    jobs = payload.get("jobs")
    if not isinstance(jobs, list):
        return payload
    out = dict(payload)
    out["jobs"] = [
        _sanitize_summary_job(job) if isinstance(job, dict) else job
        for job in jobs
    ]
    return out


def _sanitize_summary_job(job: dict) -> dict:
    stats = job.get("stats")
    if not isinstance(stats, dict):
        return job
    out = dict(job)
    out["stats"] = _sanitize_stats(
        stats, intraday=_is_intraday([job.get("timeframe")])
    )
    return out


def _load_json_object(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot parse {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{path} is not a JSON object")
    return payload


def _write_json(path: Path, payload: dict) -> None:
    # Write-then-replace: a kill between truncate and write must not leave
    # a partial result file that the upload step ships as authoritative.
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    ) as handle:
        handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        tmp_name = handle.name
    try:
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def sanitize_tree(root: Path) -> list[Path]:
    """Rebuild every artifact under ``root`` to the public allow-list.

    Returns the paths rewritten. A missing root is a no-op (a run that
    failed before ``runner.job`` wrote anything still reaches the upload
    step, which warns on no files). Invalid JSON fails loudly — a corrupt
    result file must not ship silently — and so does any file outside
    ``_ALLOWED_FILE_NAMES`` or a leftover ``.swap-*`` directory of a killed
    ``run_job``.
    """
    if not root.is_dir():
        return []
    # ``shared.atomic_io::replace_directory_atomically`` stages and parks job
    # directories as hidden ``.swap-*`` siblings; a run killed mid-swap leaves
    # them behind holding a full generation under allow-listed file names.
    leftovers = sorted(
        str(path.relative_to(root))
        for path in root.rglob(".swap-*")
        if path.is_dir()
    )
    if leftovers:
        raise ValueError(
            "refusing to sanitize: leftover directory-swap siblings of a "
            f"killed run would ship as job directories: {', '.join(leftovers)}"
        )
    stray = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() and path.name not in _ALLOWED_FILE_NAMES
    )
    if stray:
        raise ValueError(
            "refusing to sanitize: unexpected files would ship "
            f"unsanitized: {', '.join(stray)}"
        )
    rewritten: list[Path] = []
    timeframe_cache: dict[Path, list[str]] = {}

    def directory_timeframes(directory: Path) -> list[str]:
        if directory not in timeframe_cache:
            timeframe_cache[directory] = _job_json_timeframes(
                directory / "job.json"
            )
        return timeframe_cache[directory]

    for result_path in sorted(root.rglob("result.json")):
        directory = result_path.parent
        payload = _load_json_object(result_path)
        timeframes = directory_timeframes(directory) or _result_timeframes(payload)
        sanitized = _sanitize_result_payload(
            payload, intraday=_is_intraday(timeframes)
        )
        if sanitized != payload:
            _write_json(result_path, sanitized)
            rewritten.append(result_path)

    for stats_path in sorted(root.rglob("stats.json")):
        payload = _load_json_object(stats_path)
        sanitized = _sanitize_stats(
            payload,
            intraday=_is_intraday(directory_timeframes(stats_path.parent)),
        )
        if sanitized != payload:
            _write_json(stats_path, sanitized)
            rewritten.append(stats_path)

    for summary_path in sorted(root.rglob("summary.json")):
        payload = _load_json_object(summary_path)
        sanitized = _sanitize_summary(payload)
        if sanitized != payload:
            _write_json(summary_path, sanitized)
            rewritten.append(summary_path)

    return rewritten


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.ci.sanitize_backtest_results",
        description="Rebuild backtest-job artifacts to the public "
        "allow-list before the artifact upload.",
    )
    parser.add_argument(
        "root",
        type=Path,
        help="Result tree root (e.g. backtest-results); scanned recursively "
        "for result.json / stats.json / summary.json files",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        rewritten = sanitize_tree(args.root)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for path in rewritten:
        print(f"sanitized {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
