#!/usr/bin/env python3
"""Resolve a ``backtest-job`` dispatch spec input into a spec file and its R2 fetch plan.

``.github/workflows/backtest-job.yml`` accepts a ``workflow_dispatch`` input
that is either inline YAML/JSON or a path to a committed spec file
(``docs/backtest_job_spec.md``). This module is the single resolver both the
workflow and ``scripts/dispatch_backtest_job.py`` share (#556): the input is
validated through ``runner.job`` (never trusted as text), an inline spec is
materialized to ``--spec-out`` so ``runner.job run --spec`` has a file to
read, and the ``(symbols, timeframes, source)`` the spec declares are
emitted for the ``fetch-ohlcv`` action — the workflow syncs only those
slices from R2.

Run from the repository root::

    python -m scripts.ci.backtest_job_inputs plan --input spec.yaml \
        --spec-out job-spec.yaml --github-output >> "$GITHUB_OUTPUT"
    python -m scripts.ci.backtest_job_inputs plan --input '{"version": 1, ...}'
"""

from __future__ import annotations

import argparse
import ast
import json
import sys

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.ci.backtest_job_inputs
import sys as _sys
from pathlib import Path
from pathlib import Path as _path
from typing import Any

_scripts_dir = str(_path(__file__).resolve().parents[1])
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("ci.backtest_job_inputs")
# --- end import-origin guard ---
import yaml  # noqa: E402
from pydantic import ValidationError  # noqa: E402

import shared  # noqa: F401,E402
from runner.engines.contract import resolve_intrabar_timeframe  # noqa: E402
from runner.job import (  # noqa: E402
    JobSpec,
    JobSpecError,
    expand_jobs,
    load_spec,
    resolve_strategy_path,
)
from shared import ohlcv_store  # noqa: E402
from shared.strategy_registry import load_strategy_meta_strict  # noqa: E402

#: Suffixes ``load_spec`` accepts; a dispatch input naming one of these and
#: an existing file is treated as a committed spec path, anything else is
#: parsed as inline YAML/JSON.
SPEC_FILE_SUFFIXES = (".yaml", ".yml", ".json")


def _spec_file_candidate(text: str) -> Path | None:
    """The path a dispatch input names, or ``None`` for inline content."""
    candidate = Path(text.strip())
    if candidate.suffix.lower() not in SPEC_FILE_SUFFIXES:
        return None
    try:
        if candidate.is_file():
            return candidate
    except OSError:
        return None
    return None


def _spec_from_mapping(payload: Any, *, origin: str) -> JobSpec:
    if not isinstance(payload, dict):
        raise JobSpecError(
            f"job spec {origin} must be a mapping at the top level, got "
            f"{type(payload).__name__}"
        )
    try:
        return JobSpec.model_validate(payload)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise JobSpecError(f"invalid job spec {origin}: {details}") from exc


def _check_within_workdir(path: Path, *, role: str, hint: str) -> Path:
    """Resolve ``path`` and refuse it when it lands outside the working directory.

    Dispatch inputs must never reach code, data or outputs outside the
    checked-out ref — the checkout is the trust boundary for both the spec
    file a path input names and the ``--spec-out`` an inline spec writes.
    """
    resolved = path.resolve()
    root = Path.cwd().resolve()
    if resolved != root and root not in resolved.parents:
        raise JobSpecError(
            f"{role} {path} resolves outside the working directory "
            f"{root}; {hint}"
        )
    return resolved


def resolve_spec_input(text: str) -> tuple[JobSpec, Path | None]:
    """Validate a dispatch spec input; return ``(spec, path_or_None)``.

    A value naming an existing ``.yaml``/``.yml``/``.json`` file inside the
    working directory is loaded through ``runner.job.load_spec`` (the path
    is returned for reuse). Any other value is parsed as inline YAML/JSON —
    JSON is a YAML subset, so one parser covers both — and validated the
    same way; the path slot is ``None`` because nothing exists on disk yet.
    """
    raw = str(text or "")
    candidate = _spec_file_candidate(raw)
    if candidate is not None:
        _check_within_workdir(
            candidate,
            role="job spec path",
            hint="commit the spec to the dispatched ref or pass it inline",
        )
        return load_spec(candidate), candidate
    # A single-line value with a spec-file suffix that names no existing
    # file is a path typo, not inline YAML — say so instead of failing on
    # the YAML shape.
    missing = Path(raw.strip())
    if "\n" not in raw and missing.suffix.lower() in SPEC_FILE_SUFFIXES:
        raise JobSpecError(
            f"job spec file {missing} does not exist; commit it to the "
            "dispatched ref or pass the spec inline"
        )
    try:
        payload = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise JobSpecError(
            f"job spec input is neither an existing spec file nor valid "
            f"inline YAML/JSON: {exc}"
        ) from exc
    return _spec_from_mapping(payload, origin="dispatch input"), None


def materialize_spec_input(text: str, spec_out: Path) -> tuple[JobSpec, Path]:
    """Resolve a dispatch input to a spec file ``runner.job run`` can read.

    File inputs are used in place (they must stay inside the working
    directory — a dispatch input must never name code or data outside the
    checked-out ref). Inline inputs are validated, then written to
    ``spec_out`` — also inside the working directory — as canonical YAML so
    the run's ``job.json`` echo and the fetch plan describe exactly what
    executes.
    """
    spec, path = resolve_spec_input(text)
    if path is not None:
        return spec, path.resolve()
    spec_out = _check_within_workdir(
        spec_out,
        role="spec output path",
        hint="pass a --spec-out inside the checkout",
    )
    payload = spec.model_dump(mode="json", by_alias=True)
    spec_out.parent.mkdir(parents=True, exist_ok=True)
    spec_out.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return spec, spec_out


#: What a strategy may import and still get everything it uses from its bars.
#: None of these reads market data. A new helper is refused until it is added.
_BARS_ONLY_IMPORTS = frozenset(
    {
        "__future__", "bisect", "collections", "dataclasses", "datetime", "decimal",
        "enum", "functools", "itertools", "logging", "math", "numpy", "operator",
        "pandas", "re", "statistics", "typing", "warnings", "zoneinfo",
        "shared.bar_timing", "shared.broker_clock", "shared.indicators",
        "shared.strategy_markers", "shared.trading_start",
    }
)  # fmt: skip
#: File readers of the allowed libraries, besides ``pandas.read_*``.
_READER_NAMES = frozenset(
    {"load", "loadtxt", "genfromtxt", "fromfile", "fromregex", "memmap", "open_memmap",
     "DataSource", "ExcelFile", "HDFStore"}
)  # fmt: skip
_READER_BUILTINS = frozenset({"open", "exec", "eval", "compile", "__import__"})


def _is_reader(name: str) -> bool:
    return name.startswith("read_") or name in _READER_NAMES


def _imported_names(node: ast.Import | ast.ImportFrom) -> list[str]:
    """Dotted names an import binds; a relative import keeps its dots."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base = "." * node.level + (node.module or "")
    return [f"{base}.{alias.name}" for alias in node.names]


def _bars_only_import(name: str) -> bool:
    parts = name.split(".")
    prefixes = {".".join(parts[:end]) for end in range(1, len(parts) + 1)}
    return bool(prefixes & _BARS_ONLY_IMPORTS) and not _is_reader(parts[-1])


def _outside_read(tree: ast.Module) -> str | None:
    """What in the source can read more than the bars, or ``None``."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name in _imported_names(node):
                if not _bars_only_import(name):
                    return f"line {node.lineno} imports {name}"
        elif isinstance(node, ast.Attribute) and _is_reader(node.attr):
            return f"line {node.lineno} uses {node.attr}"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _READER_BUILTINS
        ):
            return f"line {node.lineno} calls {node.func.id}"
    return None


def require_only_bars(strategy_path: Path) -> None:
    """Refuse a strategy that uses more than the bars the engine hands it.

    The runner has the synced bars of the spec, in a directory that is not
    ``DATA_DIR``. A strategy that reads anything else finds nothing there and can
    report success with other trades (#879). Every ``data_requirements`` entry of
    ``STRATEGY_META`` is such a read, even for a symbol the spec names. The source
    is checked too, without running it, so a read nobody declared is refused.
    """
    try:
        requirements = load_strategy_meta_strict(
            strategy_path, strategy_path.parent
        ).get("data_requirements")
        tree = ast.parse(strategy_path.read_text(encoding="utf-8"))
    except (ValueError, OSError, SyntaxError) as exc:
        raise JobSpecError(f"{strategy_path}: cannot check what it reads: {exc}") from exc
    reason = (
        f"STRATEGY_META declares data_requirements {requirements!r}"
        if requirements
        else _outside_read(tree)
    )
    if reason is not None:
        raise JobSpecError(
            f"{strategy_path} cannot run on GitHub Actions, run it locally: {reason}, "
            "and the runner has only the bars of the spec"
        )


def fetch_plan(spec: JobSpec, spec_path: Path) -> dict[str, Any]:
    """The OHLCV slices and metadata a spec run needs, as plain data.

    ``symbols``/``timeframes`` are the spec's own (already normalized and
    deduplicated by ``JobSpec`` validation) — the full cartesian product is
    what ``expand_jobs`` would fetch per job anyway. ``timeframes`` stay in
    platform spelling, which ``fetch-ohlcv`` accepts directly.

    The intrabar timeframe ``modeling_resolution`` selects is synced too: the
    engine reports success without it, only with other fills (#651).

    ``source`` is normalized through ``ohlcv_store.source_name`` — the same
    component rule every store path applies — so a spec value that is not a
    valid source name (shell metacharacters, whitespace, newlines) fails
    here, before it can reach ``$GITHUB_OUTPUT`` and the fetch step that
    holds the R2 credentials.

    Runs on the runner too, so a strategy that needs more than these slices is
    refused there before any data is fetched (:func:`require_only_bars`).
    """
    require_only_bars(resolve_strategy_path(spec.strategy))
    try:
        source = ohlcv_store.source_name(spec.data.source)
    except ValueError as exc:
        raise JobSpecError(
            f"data.source {spec.data.source!r} is not a valid OHLCV source "
            f"name: {exc}"
        ) from exc
    intrabar = [
        resolve_intrabar_timeframe(timeframe, spec.modeling_resolution)
        for timeframe in spec.timeframes
    ]
    return {
        "spec": str(spec_path),
        "symbols": list(spec.symbols),
        "timeframes": list(dict.fromkeys([*spec.timeframes, *filter(None, intrabar)])),
        "source": source,
        "jobs": len(expand_jobs(spec)),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.ci.backtest_job_inputs",
        description="Resolve a backtest-job dispatch spec input.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser(
        "plan", help="Validate the spec input and print its fetch plan"
    )
    plan.add_argument(
        "--input",
        required=True,
        help="Spec file path (committed) or inline YAML/JSON",
    )
    plan.add_argument(
        "--spec-out",
        type=Path,
        default=Path("job-spec.yaml"),
        help="Where to write an inline spec (default: job-spec.yaml)",
    )
    plan.add_argument(
        "--github-output",
        action="store_true",
        help="Print GitHub Actions output assignments instead of JSON",
    )
    return parser


def _github_output_lines(plan: dict[str, Any]) -> list[str]:
    """The ``key=value`` lines for ``--github-output``, newline-checked.

    Every value must be single-line: a ``\\n`` or ``\\r`` inside one would
    inject an extra ``$GITHUB_OUTPUT`` key (or split the value), so any
    offender fails the plan instead of reaching the workflow.
    """
    lines = [
        f"spec={plan['spec']}",
        f"symbols={' '.join(plan['symbols'])}",
        f"timeframes={' '.join(plan['timeframes'])}",
        f"source={plan['source']}",
        f"jobs={plan['jobs']}",
    ]
    for line in lines:
        key, _, value = line.partition("=")
        if "\n" in value or "\r" in value:
            raise JobSpecError(
                f"fetch plan value for {key} contains a newline; refusing "
                "to write it to GITHUB_OUTPUT"
            )
    return lines


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "plan":
        try:
            spec, path = materialize_spec_input(args.input, args.spec_out)
            plan = fetch_plan(spec, path)
            if args.github_output:
                for line in _github_output_lines(plan):
                    print(line)
            else:
                print(json.dumps(plan, indent=2, sort_keys=True))
        except JobSpecError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    return 2  # pragma: no cover - argparse guarantees a command


if __name__ == "__main__":
    raise SystemExit(main())
