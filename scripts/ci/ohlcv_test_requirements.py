#!/usr/bin/env python3
"""OHLCV ``(symbol, timeframe)`` pairs the dataset-gated CI tests need (#563).

``ohlcv-data-tests.yml`` fetches exactly this list from the R2 mirror and then
runs the strategy suite under ``FAIL_ON_MISSING_DATA=1`` — a dataset-gated
test must fail loudly in CI, never skip silently. The fetch list is the union
of:

- the native goldens' ``job.symbols``/``job.timeframes`` (via
  ``scripts.ci.native_golden_requirements``) and the
  ``tests/strategies/ohlcv_slice_pins.json`` window pins, and
- every ``tests/strategies/test_*.py`` module that declares the data gate's
  ``TEST_SYMBOL``/``TEST_TIMEFRAME`` constants as string literals — a
  computed declaration fails the requirements run rather than silently
  dropping the module from the fetch set.

Pairs are emitted explicitly (``SYM:TF``), never as a symbols x timeframes
cross product. Module pairs that the Dukascopy mirror cannot serve — the
weekly pipeline publishes only ``data_tools.dukascopy.instruments``'
``CANONICAL_SYMBOLS`` at the weekly ``convert.TIMEFRAMES`` — are reported as
``uncovered`` instead of fetched: ``fetch_ohlcv`` would abort the job on a
pair with no remote files, and the workflow excludes those modules from the
strict pytest run with a notice naming them. If the mirror later publishes
one of those symbols — meaning the symbol is added to
``data_tools.dukascopy.instruments.CANONICAL_SYMBOLS`` — or a scoped run
adds the timeframe, the pair moves into the fetch list automatically on the
next requirements resolve. Alias spellings (``US500`` for ``SP500``) are not
resolved here: ``fetch_ohlcv`` syncs the declared spelling verbatim, so an
alias pair would abort the fetch; the module must name the canonical symbol.

Run from the repository root::

    python -m scripts.ci.ohlcv_test_requirements
    python -m scripts.ci.ohlcv_test_requirements --github-output
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from pathlib import Path as _path
from typing import Any

# --- import-origin guard ---
# `shared`/`data_tools` must resolve to this checkout, not the installed
# package. The mechanism lives in scripts/import_origin.py; only the
# invocation is per script. scripts/ goes on sys.path - never the repo root,
# which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.ci.ohlcv_test_requirements
_scripts_dir = str(_path(__file__).resolve().parents[1])
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("ci.ohlcv_test_requirements")
# --- end import-origin guard ---
from data_tools.dukascopy import convert, instruments  # noqa: E402
from scripts.ci import native_golden_requirements  # noqa: E402
from shared import ohlcv_store  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
STRATEGY_TESTS_GLOB = "tests/strategies/**/test_*.py"
SLICE_PINS_PATH = "tests/strategies/ohlcv_slice_pins.json"

#: Tokens the weekly Dukascopy job publishes — ``convert.TIMEFRAMES`` are
#: already the store's file tokens (``H1``, ``D1``…). Scoped
#: ``--timeframes`` runs can
#: add M30/MN1/TICK/S1 files ad hoc, but the requirements contract is the
#: weekly set: a pair outside it is reported uncovered rather than fetched
#: on the chance the file happens to exist.
_PUBLISHED_TOKENS = frozenset(convert.TIMEFRAMES)

# The weekly mirror contract is a literal set, not "whatever TIMEFRAMES
# happens to contain": a one-token edit there must fail here loudly instead
# of silently reclassifying every module on that timeframe as fetchable.
# An explicit raise, not ``assert``: ``python -O`` strips asserts.
if _PUBLISHED_TOKENS != frozenset({"M1", "M5", "M15", "H1", "H4", "D1", "W1"}):
    raise AssertionError(
        "weekly Dukascopy mirror token set changed; "
        "update this contract deliberately"
    )


_GATE_NAMES = frozenset({"TEST_SYMBOL", "TEST_TIMEFRAME"})


def _bound_names(target: ast.expr) -> set[str]:
    """Names an assignment target binds (``Name``/``Tuple``/``List``/``Starred``)."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Starred):
        return _bound_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for element in target.elts:
            names |= _bound_names(element)
        return names
    return set()


def _assignment_parts(
    node: ast.stmt,
) -> tuple[list[ast.expr], ast.expr | None] | None:
    """``(targets, value)`` for assignment nodes; ``None`` otherwise."""
    if isinstance(node, ast.Assign):
        return list(node.targets), node.value
    if isinstance(node, ast.AnnAssign):
        return [node.target], node.value
    return None


def _classify_gate_target(
    target: ast.expr, literal: str | None
) -> tuple[str | None, set[str]]:
    """``(literal-bound gate name, non-literal gate names)`` for a target."""
    bound = _bound_names(target) & _GATE_NAMES
    if not bound:
        return None, set()
    if isinstance(target, ast.Name) and literal is not None:
        return target.id, set()
    return None, bound


def _imported_names(node: ast.Import | ast.ImportFrom) -> set[str]:
    names: set[str] = set()
    for alias in node.names:
        if isinstance(node, ast.Import):
            bound = alias.asname or alias.name.split(".")[0]
        else:
            bound = alias.asname or alias.name
        if bound in _GATE_NAMES:
            names.add(bound)
    return names


def _nonliteral_bindings(node: ast.stmt) -> set[str]:
    """Gate names bound by non-assignment statements (imports, defs, …)."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return _imported_names(node)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name} & _GATE_NAMES
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return _bound_names(node.target) & _GATE_NAMES
    if isinstance(node, (ast.With, ast.AsyncWith)):
        names: set[str] = set()
        for item in node.items:
            if item.optional_vars is not None:
                names |= _bound_names(item.optional_vars) & _GATE_NAMES
        return names
    return set()


def _module_scope_statements(node: ast.AST) -> Iterator[ast.stmt]:
    """Every statement that can bind a module attribute.

    Descends into compound statements (``if``/``try``/``for``/``with``/
    ``match`` …) — a gate declaration inside one still binds the module
    attribute at import when the branch runs — but never into ``def`` or
    ``class`` bodies, which bind names in their own scope. The ``def``/
    ``class`` statement itself is still yielded so a gate-named definition
    fails loudly.
    """
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield child
            continue
        if isinstance(child, ast.stmt):
            yield child
        yield from _module_scope_statements(child)


def _gate_assignments(tree: ast.Module) -> tuple[dict[str, str], set[str]]:
    """Split module-scope gate bindings into literals and non-literal names."""
    declared: dict[str, str] = {}
    nonliteral: set[str] = set()
    for node in _module_scope_statements(tree):
        parts = _assignment_parts(node)
        if parts is None:
            nonliteral |= _nonliteral_bindings(node)
            continue
        targets, value = parts
        literal: str | None = None
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            literal = value.value
        for target in targets:
            name, bad = _classify_gate_target(target, literal)
            if name is not None and literal is not None:
                declared[name] = literal
            nonliteral |= bad
    return declared, nonliteral


def _module_dataset_requirement(path: Path) -> tuple[str, str] | None:
    """The ``(symbol, timeframe)`` a test module's data gate declares.

    Mirrors ``tests/strategies/conftest.py``: the module-scope fixture only
    engages when BOTH ``TEST_SYMBOL`` and ``TEST_TIMEFRAME`` are set, so a
    module missing either one is not dataset-gated here either. A gate name
    bound to anything but a string literal raises: the runtime gate would
    still engage on the computed value while this scan saw nothing, which
    would silently drop the module's pair from the fetch set.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        # A syntax error also fails pytest collection loudly; an OS-level
        # read failure would otherwise drop the module without a trace.
        print(f"warning: cannot scan {path}: {exc}", file=sys.stderr)
        return None
    declared, nonliteral = _gate_assignments(tree)
    if nonliteral:
        raise ValueError(
            f"{path}: {' and '.join(sorted(nonliteral))} must be assigned a "
            "string literal so the requirements scan can classify the "
            "module's data gate; a computed declaration would silently drop "
            "the module from the fetch set"
        )
    symbol = declared.get("TEST_SYMBOL")
    timeframe = declared.get("TEST_TIMEFRAME")
    if not symbol or not timeframe:
        return None
    return symbol.strip().upper(), timeframe.strip().lower()


def strategy_test_requirements(root: Path = ROOT) -> dict[str, str]:
    """Repo-relative test path → ``SYM:TF`` for every gated module."""
    found: dict[str, str] = {}
    for path in sorted(root.glob(STRATEGY_TESTS_GLOB)):
        requirement = _module_dataset_requirement(path)
        if requirement is None:
            continue
        symbol, timeframe = requirement
        found[str(path.relative_to(root))] = f"{symbol}:{timeframe}"
    return found


def slice_pin_pairs(root: Path = ROOT) -> set[tuple[str, str]]:
    """``(symbol, timeframe)`` pairs pinned by ``ohlcv_slice_pins.json``.

    The pins test consumes the synced dataset without declaring the data
    gate's constants, so its pairs join the fetch list directly — like the
    goldens, a pinned window that is not fetched fails the strict run.
    """
    path = root / SLICE_PINS_PATH
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read slice pins {path}: {exc}") from exc
    slices = payload.get("slices") or []
    if not isinstance(slices, list):
        raise ValueError(f"{path}: 'slices' must be a list")
    pairs: set[tuple[str, str]] = set()
    for index, entry in enumerate(slices):
        if not isinstance(entry, dict):
            raise ValueError(f"{path}: slices[{index}] must be a mapping")
        symbol = entry.get("symbol")
        timeframe = entry.get("timeframe")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError(
                f"{path}: slices[{index}].symbol must be a non-empty string"
            )
        if not isinstance(timeframe, str) or not timeframe.strip():
            raise ValueError(
                f"{path}: slices[{index}].timeframe must be a non-empty string"
            )
        # Timeframes are normalized to platform spelling (``4H`` → ``4h``)
        # for ``_published``/``tf_token``.
        pairs.add((symbol.upper(), timeframe.lower()))
    return pairs


def _published(symbol: str, timeframe: str) -> bool:
    """Whether the weekly Dukascopy mirror can serve ``symbol``/``timeframe``."""
    if symbol.upper() not in instruments.CANONICAL_SYMBOLS:
        return False
    try:
        token = ohlcv_store.tf_token(timeframe)
    except ValueError:
        return False
    return token in _PUBLISHED_TOKENS


def requirements(root: Path = ROOT) -> dict[str, Any]:
    """``pairs`` to fetch plus ``uncovered`` gated modules the mirror lacks."""
    pairs = (
        set(native_golden_requirements.pairs(root)) | slice_pin_pairs(root)
    )
    pair_strings = {f"{symbol}:{timeframe}" for symbol, timeframe in pairs}
    uncovered: dict[str, str] = {}
    for module, pair in strategy_test_requirements(root).items():
        symbol, _, timeframe = pair.partition(":")
        if _published(symbol, timeframe):
            pair_strings.add(pair)
        else:
            uncovered[module] = pair
    return {
        "pairs": sorted(pair_strings),
        "uncovered": {key: uncovered[key] for key in sorted(uncovered)},
    }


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
    uncovered_modules = " ".join(req["uncovered"])
    if args.github_output:
        print(f"pairs={' '.join(req['pairs'])}")
        print(f"uncovered_modules={uncovered_modules}")
        # Human-readable detail goes to stderr: stdout is the machine
        # contract appended to GITHUB_OUTPUT.
        for module, pair in req["uncovered"].items():
            print(
                f"uncovered: {module} needs {pair} — not in the weekly "
                "Dukascopy mirror; excluded from the strict pytest run",
                file=sys.stderr,
            )
    else:
        print(json.dumps(req, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
