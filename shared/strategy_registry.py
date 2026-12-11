"""Helpers for discovering and editing strategy assets.

Listing/looking up strategies never executes strategy files: metadata is
derived by parsing the module AST. Importing a strategy is reserved for the
explicit :func:`load_strategy_module` entry point used by real backtest runs.
"""

from __future__ import annotations

import ast
import importlib.util
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from shared.atomic_io import write_text_atomically
from shared.models import StrategyType
from shared.paths import PathContainmentError, safe_join

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STRATEGIES_DIR = PROJECT_ROOT / "strategies"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StrategyEntry:
    slug: str
    file_path: Path
    relative_file: str
    directory: Path
    documentation_path: Path | None
    meta: dict[str, Any]

    @property
    def display_name(self) -> str:
        return str(self.meta.get("name") or self.slug)

    @property
    def engine(self) -> str:
        configured = str(self.meta.get("engine") or "").strip().lower()
        if configured:
            return configured
        return "pynecore" if self.file_path.stem.startswith("pynecore_") else "native"

    @property
    def created_at(self) -> str:
        try:
            return datetime.fromtimestamp(
                self.file_path.stat().st_mtime, tz=timezone.utc
            ).isoformat()
        except OSError:
            return ""


#: Signal-dict keys no supported engine executes. Empty since #525: the
#: native engine now honours ``entry_stop`` as a pending stop-entry level
#: (the D2-strict vectorbt fill it replaced), so no published key is dead.
#: ``exit_reason`` is a label the native engine replaces with its own exit
#: reasons, not a fill-semantics input. ``atr*``-prefixed signals are NOT
#: dead keys: the native engine sizes risk from the first ``atr*`` value on
#: bars with no finite stop, the same rule the removed adapter applied
#: (multiplier 1.0, sizing-only — see ``TradeEngine._atr_sizing_distance``),
#: so they need no refusal group. The detection machinery stays: a future
#: engine-unsupported key lands here and is refused on key presence.
#: The name is historical — the set is engine-agnostic now that the native
#: engine honours every formerly vectorbt-only key.
VECTORBT_ONLY_SIGNAL_KEYS = frozenset()


def _meta_value_node_ids(tree: ast.Module) -> set[int]:
    """``id()`` of every ``STRATEGY_META`` value subtree root.

    ``STRATEGY_META`` is configuration, not signal publication: its
    ``parameters`` dict names tuning knobs (``atr_period``,
    ``entry_stop_timeout``, …) that the naive key scan would misread as
    published signal series. ``STRATEGY_META`` is the only supported
    metadata name — ``load_strategy_meta`` reads nothing else — so a
    strategy keeping config under another name gets no skip and its knob
    names are scanned like any other literal (fail-loud, never silent).
    """
    ids: set[int] = set()
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        if any(
            isinstance(target, ast.Name) and target.id == "STRATEGY_META"
            for target in targets
        ) and isinstance(node.value, ast.expr):
            ids.add(id(node.value))
    return ids


def _walk_signal_nodes(tree: ast.Module):
    """Yield every node except ``STRATEGY_META`` value subtrees."""
    skip = _meta_value_node_ids(tree)
    stack = [tree]
    while stack:
        node = stack.pop()
        if id(node) in skip:
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _published_signal_keys(path: Path) -> frozenset[str]:
    """All signal-series keys a strategy file publishes, lowercased.

    Publication forms: dict literal keys, subscript *writes*
    (``indicators["entry_stop"] = ...`` — reads like ``params["x"]`` are not
    publications), ``dict(key=...)`` keywords and ``setdefault("key", ...)``
    positionals. ``STRATEGY_META`` subtrees are configuration, not signals.
    Dynamic keys are undetectable statically — the scan is best-effort.
    """
    source = _read_source(path)
    if source is None:
        return frozenset()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return frozenset()
    found: set[str] = set()
    for node in _walk_signal_nodes(tree):
        candidates: list[ast.expr] = []
        if isinstance(node, ast.Dict):
            candidates = [key for key in node.keys if key is not None]
        elif isinstance(node, ast.Subscript):
            # Only a Store-context subscript publishes a key; a Load read
            # (``params["atr_period"]``, ``signals["stop_loss"]``) does not.
            if isinstance(node.ctx, ast.Store):
                candidates = [node.slice]
        elif isinstance(node, ast.Call):
            # ``dict(entry_stop=...)`` publishes the key as a keyword name;
            # ``mapping.setdefault("entry_stop", ...)`` as a positional
            # constant. Both are publication forms a dict literal misses.
            if isinstance(node.func, ast.Name) and node.func.id == "dict":
                candidates.extend(
                    ast.Constant(value=keyword.arg)
                    for keyword in node.keywords
                    if keyword.arg is not None
                )
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "setdefault"
                and node.args
            ):
                candidates.append(node.args[0])
        else:
            continue
        for candidate in candidates:
            if isinstance(candidate, ast.Constant) and isinstance(candidate.value, str):
                found.add(candidate.value.lower())
    return frozenset(found)


def engine_dead_signal_keys(keys: Iterable[str]) -> frozenset[str]:
    """Published signal keys no supported engine executes, lowercased.

    Used for *runtime* key sets — e.g. the indicator dict
    ``generate_signals`` actually returned, which catches keys built
    dynamically that the static :func:`_published_signal_keys` scan cannot
    see (#484). ``atr*`` keys are consumed by native ATR sizing and are not
    dead.
    """
    published = frozenset(str(key).lower() for key in keys)
    return published & VECTORBT_ONLY_SIGNAL_KEYS


def engine_dead_signal_keys_for_path(path: Path) -> frozenset[str]:
    """Path-based :func:`engine_dead_signal_keys` — one AST scan."""
    return engine_dead_signal_keys(_published_signal_keys(path))


def vectorbt_only_signal_keys(path: Path) -> frozenset[str]:
    """Legacy name kept for callers; see :func:`engine_dead_signal_keys_for_path`."""
    return engine_dead_signal_keys_for_path(path)


#: Directories inside ``strategies/`` that hold source/reference material, not
#: runnable strategies. They are ignored even when a contained file happens to
#: match the folder/file naming rule (for example ``mt5/mt5.py``). The names
#: are reserved: a strategy slug must not collide with them. When adding a
#: name here, update the matching ``pyproject.toml`` excludes (wheel packages,
#: ruff ``extend-exclude``, mypy ``exclude``) — pinned by
#: ``test_auxiliary_dir_exclusions_cover_ignore_set``.
_STRATEGY_IGNORED_DIRS = frozenset(
    {"mt5", "reference", "_template", "original_xlsx"}
)


def is_ignored_strategy_dir_name(name: str) -> bool:
    """Return whether ``name`` is a reserved auxiliary directory under ``strategies/``.

    Discovery ignores these names; callers that resolve a strategy by name
    (e.g. promotion) must refuse them too, or they would load code the
    registry never lists.
    """
    return name in _STRATEGY_IGNORED_DIRS


def iter_strategy_files(strategies_dir: Path = DEFAULT_STRATEGIES_DIR) -> list[Path]:
    if not strategies_dir.exists():
        return []

    root = strategies_dir.resolve()
    files: list[Path] = []
    for path in strategies_dir.rglob("*.py"):
        if path.name.startswith("__") or path.stem.endswith("_context"):
            continue
        try:
            # Resolve before the ignore check: a strategy-named symlink into an
            # auxiliary dir (or outside the tree) must not be discovered.
            # ``resolve()`` is load-bearing here — dropping it re-opens the
            # symlink bypass pinned by the tests below. RuntimeError covers
            # symlink loops (ELOOP) on Python 3.12.
            resolved = path.resolve()
        except (OSError, RuntimeError) as exc:
            logger.warning("strategy discovery: cannot resolve %s: %s", path, exc)
            continue
        try:
            # ValueError here means the resolved path escapes the strategies
            # tree — the intended containment skip.
            resolved_parts = resolved.relative_to(root).parts[:-1]
        except ValueError:
            continue
        try:
            # The resolved target can also hide the auxiliary location: a
            # symlink inside ``foo/reference/`` pointing at ``foo/foo.py``
            # resolves to parents with no ignored dir. Check the candidate's
            # own path as well.
            candidate_parts = path.relative_to(strategies_dir).parts[:-1]
        except ValueError:
            candidate_parts = ()
        if _STRATEGY_IGNORED_DIRS.intersection(resolved_parts) or (
            _STRATEGY_IGNORED_DIRS.intersection(candidate_parts)
        ):
            continue
        if path.parent != strategies_dir and path.parent.name != path.stem:
            continue
        files.append(path)
    return sorted(files)


def _relative_strategy_path(path: Path, strategies_dir: Path) -> Path | None:
    try:
        return path.resolve().relative_to(strategies_dir.resolve())
    except ValueError:
        return None


def strategy_slug_for_path(path: Path, strategies_dir: Path = DEFAULT_STRATEGIES_DIR) -> str:
    relative = _relative_strategy_path(path, strategies_dir)
    if relative and len(relative.parts) >= 2 and relative.parts[-1] == f"{relative.parts[-2]}.py":
        return relative.parts[-2]
    if path.parent.name == path.stem:
        return path.parent.name
    return path.stem


def strategy_relative_file(path: Path, strategies_dir: Path = DEFAULT_STRATEGIES_DIR) -> str:
    relative = _relative_strategy_path(path, strategies_dir)
    return relative.as_posix() if relative else path.name


def strategy_documentation_path(
    path: Path, strategies_dir: Path = DEFAULT_STRATEGIES_DIR
) -> Path | None:
    readme_path = path.parent / "README.md"
    if readme_path.exists():
        return readme_path

    legacy_md = path.with_suffix(".md")
    if legacy_md.exists():
        return legacy_md

    folder_md = path.parent / f"{path.stem}.md"
    if path.parent != strategies_dir and folder_md.exists():
        return folder_md
    return None


def load_strategy_module(path: Path, strategies_dir: Path = DEFAULT_STRATEGIES_DIR):
    """Explicitly import a strategy module (executes the file).

    Only real backtest/engine runs should call this: listing or looking up
    strategies uses :func:`load_strategy_meta`, which parses instead.
    """
    from runner.approval_gate import require_generated_strategy_approval

    require_generated_strategy_approval(path, strategies_root=strategies_dir)
    module_name = f"strategy_{strategy_slug_for_path(path, strategies_dir).replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load strategy module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _strategy_meta_statements(tree: ast.Module) -> list[ast.stmt]:
    """Top-level statements that bind ``STRATEGY_META``, in source order.

    The single walker both metadata readers share: ``Assign``,
    ``AnnAssign`` and ``AugAssign`` all count as bindings, so a parser
    improvement lands in listing-time and run-time reads at once instead of
    drifting apart. Callers decide what an unreadable binding means — the
    lenient reader skips it, the strict reader raises.
    """
    statements: list[ast.stmt] = []
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.AugAssign):
            targets = [node.target]
        if any(
            isinstance(target, ast.Name) and target.id == "STRATEGY_META"
            for target in targets
        ):
            statements.append(node)
    return statements


def _strategy_meta_literal(source: str) -> dict[str, Any] | None:
    """Return the STRATEGY_META literal parsed from source, or None.

    Never executes the file: the assignment is located in the module AST and
    decoded with ``ast.literal_eval``. Dynamic (non-literal) metadata returns
    None so callers can skip the strategy instead of importing it.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    meta: dict[str, Any] | None = None
    for node in _strategy_meta_statements(tree):
        if isinstance(node, ast.AugAssign):
            # `STRATEGY_META += ...` mutates a binding the literal reader
            # cannot resolve; skipping it would look like "no metadata".
            return None
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError):
            return None
        if not isinstance(value, dict):
            return None
        # Last assignment wins, matching module semantics: an earlier literal
        # is not the metadata the module would actually expose.
        meta = dict(value)
    return meta


def _read_source(path: Path) -> str | None:
    """Return the file's source, or None if unreadable."""
    try:
        return path.resolve().read_text(encoding="utf-8")
    except OSError:
        return None


def _contained_strategy_source(path: Path, strategies_dir: Path) -> str | None:
    """Return the file's source, or None if unreadable or outside strategies_dir.

    Validates the constructed path before touching the file system (S8707):
    a ``path`` argument that escapes ``strategies_dir`` — e.g. via ``..`` or a
    symlink pointing elsewhere — is rejected instead of read. Listing/lookup
    only ever inspects the strategy tree, never arbitrary files.
    """
    try:
        # Resolved first so a relative path keeps its old meaning: relative to
        # the cwd, not to ``strategies_dir``. Callers pass
        # ``strategies/<slug>/<slug>.py`` while running from the repo root, and
        # joining that onto the strategies dir again would read nothing and
        # silently return no metadata. The strategies dir itself is allowed:
        # _read_source answers a directory with an OSError, which callers
        # already treat as "unreadable".
        resolved = safe_join(
            strategies_dir, path.resolve(), allow_absolute=True, allow_base=True
        )
    except (PathContainmentError, OSError, RuntimeError):
        return None
    return _read_source(resolved)


def load_strategy_meta(
    path: Path, strategies_dir: Path | None = None
) -> dict[str, Any]:
    """Read a strategy's STRATEGY_META without executing the strategy file.

    Reading is contained to ``strategies_dir`` (default: the repository's
    strategy tree). Engine runs that need metadata for a user-selected path
    outside the tree pass the file's own directory — the run already trusts
    that path explicitly (see :func:`resolve_strategy_parameters`).
    """
    source = _contained_strategy_source(path, strategies_dir or DEFAULT_STRATEGIES_DIR)
    if source is None:
        return {}
    meta = _strategy_meta_literal(source)
    return dict(meta) if isinstance(meta, dict) else {}


def load_strategy_meta_strict(
    path: Path, strategies_dir: Path | None = None
) -> dict[str, Any]:
    """Like :func:`load_strategy_meta`, but raises when metadata cannot load.

    Listing-time lookups stay lenient (``{}`` for anything unreadable or
    dynamic); engine runs need the opposite: a strategy whose ``STRATEGY_META``
    cannot be read must not silently run on caller-supplied overrides alone.
    A module with no ``STRATEGY_META`` assignment is legitimate and returns
    ``{}`` — only unreadable source, invalid syntax, or a present-but-not-a-
    literal-dict assignment is an error. A path that does not exist at all
    also returns ``{}``: there is no metadata to silently drop, and the
    engine's own module import fails loudly on the missing file.
    """
    strategies_dir = strategies_dir or DEFAULT_STRATEGIES_DIR
    try:
        contained = safe_join(
            strategies_dir, path.resolve(), allow_absolute=True, allow_base=True
        )
    except (PathContainmentError, OSError, RuntimeError) as exc:
        raise ValueError(
            f"cannot load strategy metadata for {path}: {exc}"
        ) from exc
    if not contained.exists():
        return {}
    source = _contained_strategy_source(path, strategies_dir)
    if source is None:
        raise ValueError(
            f"cannot load strategy metadata for {path}: strategy source is "
            "unreadable or outside its allowed directory"
        )
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(
            f"cannot load strategy metadata for {path}: invalid Python syntax ({exc})"
        ) from exc
    meta: dict[str, Any] | None = None
    for node in _strategy_meta_statements(tree):
        if isinstance(node, ast.AugAssign):
            # An augmented assignment cannot be resolved to a literal dict
            # statically; treating it as "no metadata" would let the run
            # proceed on overrides alone.
            raise ValueError(
                f"cannot load strategy metadata for {path}: STRATEGY_META "
                "uses an augmented assignment, not a literal dict"
            )
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"cannot load strategy metadata for {path}: STRATEGY_META is not a "
                "literal dict"
            ) from exc
        if not isinstance(value, dict):
            raise ValueError(
                f"cannot load strategy metadata for {path}: STRATEGY_META is not a dict"
            )
        # Last assignment wins, matching module semantics.
        meta = dict(value)
    return meta if meta is not None else {}


def read_strategy_source(path: Path, strategies_dir: Path | None = None) -> str | None:
    """Return a strategy file's source without executing it.

    Uses the same containment rule as :func:`load_strategy_meta`: the default
    root is the repository strategy tree, while engine callers pass the file's
    own directory — ``resolved.parent`` — which makes the containment check
    vacuous (a file is always inside its own parent). Engine callers therefore
    bypass containment entirely and rely on the path already being trusted
    (see :func:`runner.engines.base.resolve_strategy_parameters`).
    """
    return _contained_strategy_source(path, strategies_dir or DEFAULT_STRATEGIES_DIR)


def _strategy_type_from_meta(meta: dict[str, Any]) -> StrategyType | None:
    candidates: list[Any] = [
        meta.get("strategy_type"),
        meta.get("type"),
    ]

    tags = meta.get("tags")
    if isinstance(tags, dict):
        candidates.extend(
            [
                tags.get("strategy_type"),
                tags.get("type"),
            ]
        )

    normalized_tokens: set[str] = set()
    for candidate in candidates:
        if isinstance(candidate, (list, tuple, set)):
            normalized_tokens.update(_identifier_key(str(item)) for item in candidate)
        elif candidate is not None:
            normalized_tokens.add(_identifier_key(str(candidate)))

    if "signal processor" in normalized_tokens:
        return StrategyType.SIGNAL_PROCESSOR
    if "market data" in normalized_tokens:
        return StrategyType.MARKET_DATA
    return None


def _source_declares_signal_processor(source: str) -> bool:
    """Return whether the source statically defines a signal-processor class.

    Pure AST check (never executes the file): a class whose name ends with
    ``SignalProcessor`` and that defines a ``process_signal`` method. Preserves
    detection for strategies whose STRATEGY_META lacks a literal
    ``strategy_type`` without reintroducing module execution.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if not node.name.lower().endswith("signalprocessor"):
            continue
        for item in node.body:
            if (
                isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name == "process_signal"
            ):
                return True
    return False


def detect_strategy_type(
    path: Path,
    strategies_dir: Path | None = None,
) -> StrategyType:
    """Detect the strategy type from parsed metadata, without executing the file.

    Resolution order: literal ``STRATEGY_META`` (``strategy_type``/``type``,
    optionally under ``tags``), then a statically detected signal-processor
    class shape (``*SignalProcessor`` with a ``process_signal`` method).
    Executing the strategy file is intentionally never done here.
    """
    source = _contained_strategy_source(path, strategies_dir or DEFAULT_STRATEGIES_DIR)
    if source is None:
        return StrategyType.MARKET_DATA
    meta = _strategy_meta_literal(source)
    detected = _strategy_type_from_meta(dict(meta)) if isinstance(meta, dict) else None
    if detected is not None:
        return detected
    if _source_declares_signal_processor(source):
        return StrategyType.SIGNAL_PROCESSOR
    return StrategyType.MARKET_DATA


def iter_strategy_entries(strategies_dir: Path = DEFAULT_STRATEGIES_DIR) -> list[StrategyEntry]:
    entries: list[StrategyEntry] = []
    for path in iter_strategy_files(strategies_dir):
        meta = load_strategy_meta(path, strategies_dir)
        if not meta:
            continue
        entries.append(
            StrategyEntry(
                slug=strategy_slug_for_path(path, strategies_dir),
                file_path=path,
                relative_file=strategy_relative_file(path, strategies_dir),
                directory=path.parent,
                documentation_path=strategy_documentation_path(path, strategies_dir),
                meta=meta,
            )
        )
    return entries


def _normalized_identifier(value: str) -> list[str]:
    return "".join(ch.lower() if ch.isalnum() else " " for ch in value).split()


def _identifier_key(value: str) -> str:
    return " ".join(_normalized_identifier(value))


def strategy_identifier_aliases(entry: StrategyEntry) -> set[str]:
    aliases = {
        entry.slug,
        entry.relative_file,
        entry.file_path.name,
        entry.file_path.stem,
        entry.display_name,
    }
    return {_identifier_key(alias) for alias in aliases if alias}


def matches_strategy_identifier(entry: StrategyEntry, identifier: str) -> bool:
    if not identifier:
        return False
    return _identifier_key(identifier) in strategy_identifier_aliases(entry)


def find_strategy_entry(
    identifier: str, strategies_dir: Path = DEFAULT_STRATEGIES_DIR
) -> StrategyEntry | None:
    for entry in iter_strategy_entries(strategies_dir):
        if matches_strategy_identifier(entry, identifier):
            return entry
    return None


def read_strategy_documentation(entry: StrategyEntry) -> str:
    if not entry.documentation_path or not entry.documentation_path.exists():
        return ""
    return entry.documentation_path.read_text(encoding="utf-8")


def update_strategy_display_name(
    strategy_file: Path, new_name: str, strategies_dir: Path = DEFAULT_STRATEGIES_DIR
) -> dict[str, Any]:
    source = strategy_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(strategy_file))
    line_offsets = _line_offsets(source)

    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "STRATEGY_META"
            for target in node.targets
        ):
            continue
        if not isinstance(node.value, ast.Dict):
            break
        for key, value in zip(node.value.keys, node.value.values, strict=False):
            if not isinstance(key, ast.Constant) or key.value != "name":
                continue
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                continue
            start = _offset_from_position(line_offsets, value.lineno, value.col_offset)
            end = _offset_from_position(line_offsets, value.end_lineno, value.end_col_offset)
            updated = source[:start] + repr(new_name) + source[end:]
            write_text_atomically(strategy_file, updated)
            entry = find_strategy_entry(
                strategy_slug_for_path(strategy_file, strategies_dir),
                strategies_dir,
            )
            return entry.meta if entry else {"name": new_name}
        break
    raise ValueError(f"Could not update STRATEGY_META.name in {strategy_file}")


def _line_offsets(source: str) -> list[int]:
    offsets = [0]
    running = 0
    for line in source.splitlines(keepends=True):
        running += len(line)
        offsets.append(running)
    return offsets


def _offset_from_position(offsets: list[int], lineno: int | None, col: int | None) -> int:
    if lineno is None or col is None:
        raise ValueError("Missing AST source positions")
    return offsets[lineno - 1] + col
