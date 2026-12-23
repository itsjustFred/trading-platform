#!/usr/bin/env python3
"""Build the informational MT5-vs-native parity comment for one strategy (#477).

Reads the two artifact manifests produced by ``backtest-platform.yml`` and
``backtest-mt5.yml`` (``manifest.json`` + ``run_NNN/`` directories), runs the
shared ``scripts.compare_trade_exports`` comparison for every run and emits a
Markdown section plus a JSON result.  The check never fails on trade
*differences* — only on real breakage: unreadable/missing artefacts, or two
sides that did not read the same OHLCV data.

Run as::

    python -m scripts.parity_compare \\
        --native-root artifacts/platform/my_strategy \\
        --mt5-root artifacts/mt5/my_strategy \\
        --strategy my_strategy \\
        --section-out comment_section.md --json-out parity_result.json
"""

from __future__ import annotations

import argparse
import json
import sys

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.parity_compare
import sys as _sys
from pathlib import Path
from pathlib import Path as _path
from typing import Any

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("parity_compare")
# --- end import-origin guard ---
# Anchor for tests/test_script_import_origin.py: the guard above is what makes
# this import resolve to this checkout when run as a module.
import shared  # noqa: F401

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.compare_trade_exports import (  # noqa: E402
    TradeSide,
    compare,
    read_side,
    render_markdown,
)
from shared import ohlcv_store  # noqa: E402


class ParityCompareError(RuntimeError):
    """A parity artefact is missing or unreadable (a real breakage)."""


_TF_SECONDS = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}

_LOW_TRADE_WARNING = 10

#: Extra seconds added to one bar when matching entry times across sides.
#: MT5 model-1 fills at the next tick while the platform fills at the next
#: bar open, so fills of the same signal can land almost a bar apart; the
#: buffer absorbs sub-bar clock skew without widening the window past ~1
#: bar + 5 min (which would start cross-matching distinct trades).
_MATCH_BUFFER_SECONDS = 300


def _match_tolerance(timeframe: str) -> float:
    """Entry-time match window: one bar of slack plus a small buffer.

    MT5 model-1 fills and the platform's next-bar-open fills can land on
    adjacent bars of the *run* timeframe, so the tolerance is the bar length
    plus five minutes rather than the comparator's 60s default.

    Session gaps are not modelled: two fills of the *same* signal can land
    hours apart across a weekend/holiday boundary on one side only, and a
    pair of distinct trades closer than the window could cross-match. Both
    are accepted because the window stays near one bar and the comparison
    is informational — it reports divergence, it does not gate on it.
    """
    seconds = _TF_SECONDS.get(str(timeframe).upper())
    if seconds is None:
        # The manifests are written by our own plan; an unknown token means
        # breakage, and silently widening the match window would hide it.
        raise ParityCompareError(f"unknown run timeframe {timeframe!r}")
    return float(seconds + _MATCH_BUFFER_SECONDS)


def _read_manifest(root: Path, *, side: str) -> dict[str, Any]:
    path = root / "manifest.json"
    if not path.is_file():
        raise ParityCompareError(f"{side} manifest not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))  # NOSONAR
    except json.JSONDecodeError as exc:
        raise ParityCompareError(f"{side} manifest is not valid JSON: {path}: {exc}") from exc
    runs = payload.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ParityCompareError(f"{side} manifest has no runs: {path}")
    return payload


def _require_same_ohlcv_data(
    native_manifest: dict[str, Any], mt5_manifest: dict[str, Any]
) -> None:
    """Refuse to compare trades of two OHLCV data states (#864).

    The two jobs sync the mirror separately, so an upload in between gives
    them different bars, and the differences would look like the port's.
    """
    shas = {
        "native": native_manifest.get("ohlcv_manifest_sha"),
        "mt5": mt5_manifest.get("ohlcv_manifest_sha"),
    }
    rerun = "Re-run all jobs of the workflow, not only the failed ones."
    missing = [side for side, sha in shas.items() if not sha]
    if missing:
        raise ParityCompareError(
            f"no ohlcv_manifest_sha in the {', '.join(missing)} artifact, so it is "
            "unknown whether both sides read the same OHLCV data (the artifact "
            f"predates the check, or its job is broken). {rerun}"
        )
    if shas["native"] != shas["mt5"]:
        raise ParityCompareError(
            "native and MT5 read different OHLCV data: manifest sha256 "
            f"native={shas['native']} mt5={shas['mt5']}. The mirror was updated "
            f"between the two syncs. {rerun}"
        )


def _resolve(root: Path, rel: Any, *, what: str) -> Path:
    path = root / str(rel)
    # Confinement: a manifest path must stay inside the artifact root.
    resolved = path.resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ParityCompareError(f"{what} escapes the artifact root: {rel}") from exc
    if not resolved.is_file():
        raise ParityCompareError(f"{what} not found: {resolved}")
    return resolved


def _asset_classes(symbols: list[str], source: str) -> set[str]:
    classes: set[str] = set()
    for symbol in symbols:
        try:
            classes.add(ohlcv_store.default_asset_class(source, symbol) or "")
        except Exception:  # noqa: BLE001 - a warning helper must not fail the report
            classes.add("")
    classes.discard("")
    return classes


def build_section(
    *,
    native_root: str | Path,
    mt5_root: str | Path,
    strategy: str,
    source: str = "dukascopy",
    initial_capital: float = 100_000.0,
    max_pairs: int = 50,
    include_header: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Compare every run and return (markdown section, JSON payload).

    ``include_header=False`` drops the ``##`` title and informational line —
    ``build_comment`` supplies those once for the whole comment.
    """
    native = Path(native_root)
    mt5 = Path(mt5_root)
    native_manifest = _read_manifest(native, side="native")
    mt5_manifest = _read_manifest(mt5, side="mt5")
    _require_same_ohlcv_data(native_manifest, mt5_manifest)
    native_runs = {int(run["index"]): run for run in native_manifest["runs"]}
    mt5_runs = {int(run["index"]): run for run in mt5_manifest["runs"]}
    if set(native_runs) != set(mt5_runs):
        raise ParityCompareError(
            "native and MT5 manifests disagree on run indexes: "
            f"native={sorted(native_runs)} mt5={sorted(mt5_runs)}"
        )

    sections: list[str] = []
    results: list[dict[str, Any]] = []
    warnings: list[str] = []
    symbols: list[str] = []
    for index in sorted(native_runs):
        nrun = native_runs[index]
        mrun = mt5_runs[index]
        symbol = str(nrun.get("symbol") or mrun.get("symbol") or "")
        timeframe = str(nrun.get("tf") or mrun.get("tf") or "")
        symbols.append(symbol)
        left_path = _resolve(native, nrun.get("trades"), what=f"native run {index} trades")
        right_path = _resolve(mt5, mrun.get("trades"), what=f"mt5 run {index} trades")
        left_rows = read_side(left_path, "parquet")
        right_rows = read_side(right_path, "mt5_csv")
        # Zero trades is a divergence to report, not a broken run: the
        # "empty export" failure mode is a missing/unreadable file, which
        # _resolve/read_side already refuse loudly.

        report = compare(
            TradeSide(rows=left_rows, label="native", source="parquet", path=str(left_path)),
            TradeSide(rows=right_rows, label="mt5", source="mt5_csv", path=str(right_path)),
            match_tolerance_seconds=_match_tolerance(timeframe),
            price_tolerance=0.0,
            pnl_tolerance=0.0,
            initial_capital=float(initial_capital),
            venue={
                "symbols": [symbol] if symbol else None,
                "data_source": source,
                "asset_class": None,
                "data_dir": None,
            },
            max_pairs=max_pairs,
        )
        results.append(
            {
                "index": index,
                "symbol": symbol,
                "tf": timeframe,
                "from": nrun.get("from"),
                "to": nrun.get("to"),
                "report": report,
            }
        )
        total = len(left_rows) + len(right_rows)
        if total < _LOW_TRADE_WARNING:
            warnings.append(
                f"run {index} ({symbol} {timeframe}): only {total} trades across both "
                "sides — too few to say much"
            )
        heading = (
            f"#### Run {index}: {symbol} {timeframe} "
            f"{nrun.get('from')} → {nrun.get('to')}"
        )
        sections.append(heading + "\n\n" + render_markdown(report))

    classes = _asset_classes(symbols, source)
    if len(classes) == 1:
        warnings.append(
            f"all runs use a single asset class ({next(iter(classes))}); "
            "parity across asset classes is not covered"
        )

    lines: list[str] = []
    if include_header:
        lines = [
            f"## MT5 ↔ native parity — `{strategy}`",
            "",
            "_Informational only: trade differences are reported, never gated._",
            "",
        ]
    if warnings:
        lines += ["**Soft warnings**", ""]
        lines += [f"- {warning}" for warning in warnings]
        lines += [""]
    lines += sections
    payload = {
        "strategy": strategy,
        "source": source,
        "runs": results,
        "warnings": warnings,
    }
    return "\n".join(lines), payload


def _artifact_roots(artifacts_root: str | Path, strategy: str) -> tuple[Path, Path]:
    root = Path(artifacts_root)
    return (
        root / f"parity-platform-{strategy}",
        root / f"parity-mt5-{strategy}",
    )


def build_comment(
    *,
    artifacts_root: str | Path,
    strategies: list[str],
    source: str = "dukascopy",
    initial_capital: float = 100_000.0,
    max_pairs: int = 50,
) -> tuple[str, dict[str, Any]]:
    """Build the single PR comment covering every parity strategy.

    A missing/broken artefact set is reported inside the comment (so the
    reader sees which side broke) and surfaced in the JSON payload's
    ``breakage`` list; the caller decides whether that fails the job.
    """
    lines = [
        "## MT5 ↔ native parity",
        "",
        "_Informational only: trade differences are reported, never gated._",
        "",
    ]
    results: list[dict[str, Any]] = []
    breakage: list[dict[str, str]] = []
    for strategy in strategies:
        native_root, mt5_root = _artifact_roots(artifacts_root, strategy)
        try:
            section, payload = build_section(
                native_root=native_root,
                mt5_root=mt5_root,
                strategy=strategy,
                source=source,
                initial_capital=initial_capital,
                max_pairs=max_pairs,
                include_header=False,
            )
        except ParityCompareError as exc:
            breakage.append({"strategy": strategy, "error": str(exc)})
            lines.append(
                f"### `{strategy}`\n\n**Run breakage**: {exc}\n"
            )
            continue
        except Exception as exc:  # noqa: BLE001 - the comment must still render
            # A malformed artifact (empty CSV, bad parquet, ...) is breakage
            # too: report it in the comment instead of dying before the
            # upsert and leaving a stale comment looking current. The
            # exception class is part of the message — "Error" alone would
            # not say what broke.
            detail = f"{type(exc).__name__}: {exc}"
            breakage.append({"strategy": strategy, "error": detail})
            lines.append(f"### `{strategy}`\n\n**Run breakage**: {detail}\n")
            continue
        results.append(payload)
        lines.append(f"### `{strategy}`\n\n{section}")
    if breakage:
        lines.insert(
            3,
            "**Breakage**: "
            + "; ".join(f"`{item['strategy']}` ({item['error']})" for item in breakage),
        )
    payload = {
        "source": source,
        "strategies": results,
        "breakage": breakage,
    }
    return "\n\n".join(lines) + "\n", payload


def _parse_strategies(raw: str) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ParityCompareError(f"--strategies is not valid JSON: {exc}") from exc
        if not isinstance(parsed, list):
            raise ParityCompareError("--strategies JSON must be a list")
        return [str(item) for item in parsed]
    return [item.strip() for item in text.split(",") if item.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--native-root", type=Path, default=None)
    parser.add_argument("--mt5-root", type=Path, default=None)
    parser.add_argument("--strategy", default=None)
    parser.add_argument("--artifacts-root", type=Path, default=None)
    parser.add_argument("--strategies", default=None)
    parser.add_argument("--source", default="dukascopy")
    parser.add_argument("--initial-capital", type=float, default=100_000.0)
    parser.add_argument("--max-pairs", type=int, default=50)
    parser.add_argument("--section-out", type=Path, default=None)
    parser.add_argument("--comment-out", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    try:
        if args.artifacts_root is not None or args.strategies is not None:
            if args.artifacts_root is None or args.strategies is None:
                raise ParityCompareError(
                    "comment mode needs both --artifacts-root and --strategies"
                )
            if args.comment_out is None:
                raise ParityCompareError("comment mode needs --comment-out")
            strategies = _parse_strategies(args.strategies)
            comment, payload = build_comment(
                artifacts_root=args.artifacts_root,
                strategies=strategies,
                source=args.source,
                initial_capital=args.initial_capital,
                max_pairs=args.max_pairs,
            )
            args.comment_out.parent.mkdir(parents=True, exist_ok=True)
            args.comment_out.write_text(comment, encoding="utf-8")  # NOSONAR
            if args.json_out is not None:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(  # NOSONAR
                    json.dumps(payload, indent=2) + "\n", encoding="utf-8"
                )
            broken = len(payload["breakage"])
            print(
                f"parity_compare: wrote {args.comment_out} "
                f"({len(payload['strategies'])} strategies, {broken} breakage)"
            )
            return 2 if broken else 0

        missing = [
            name
            for name, value in (
                ("--native-root", args.native_root),
                ("--mt5-root", args.mt5_root),
                ("--strategy", args.strategy),
                ("--section-out", args.section_out),
            )
            if value is None
        ]
        if missing:
            raise ParityCompareError(f"section mode missing: {', '.join(missing)}")
        section, payload = build_section(
            native_root=args.native_root,
            mt5_root=args.mt5_root,
            strategy=args.strategy,
            source=args.source,
            initial_capital=args.initial_capital,
            max_pairs=args.max_pairs,
        )
    except ParityCompareError as exc:
        print(f"parity_compare: {exc}", file=sys.stderr)
        return 2
    args.section_out.parent.mkdir(parents=True, exist_ok=True)
    args.section_out.write_text(section + "\n", encoding="utf-8")  # NOSONAR
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")  # NOSONAR
    print(f"parity_compare: wrote {args.section_out} ({len(payload['runs'])} runs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
