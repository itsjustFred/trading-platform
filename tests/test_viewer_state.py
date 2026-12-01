"""Characterization tests for ``viewer.state`` (S07 part 2).

``viewer.main`` moved its process-global caches, locks, flags and the
live-stream broker into ``viewer.state``. Readers and writers use
``viewer.state._X`` attribute access; ``viewer.main`` no longer carries
the moved names, so a stale old-spelling read or patch fails loudly with
``AttributeError`` instead of silently shadowing the real state.
"""

# Scalars that were rebound via ``global`` in the pre-move ``viewer.main``.
# They must only be touched as ``viewer.state._X`` attribute access:
# ``from viewer.state import <scalar>`` freezes the value at import time and
# ``global <scalar>`` in another module writes that module's own globals.
# Locks, caches and classes are shared objects and may be imported by value.
_REBOUND_STATE_SCALARS = (
    "_BACKTEST_META_CACHE_SOURCE_MTIME_NS",
    "_DATA_VIEWS_PREWARM_DONE",
    "_JSON_MIGRATION_STATUS",
    "_LEGACY_HOOKS_INSTALLED",
    "_PORTFOLIO_META_CACHE_WARMED",
    "_TASK_CACHE_HYDRATED",
)


def test_state_owns_the_moved_globals():
    """Every ``viewer.state`` global is absent from ``viewer.main``.

    The name set is parsed from ``state.py`` source so a global added to
    (or removed from) the module is covered automatically, and so a stale
    ``viewer.main._X`` read or ``monkeypatch.setattr`` fails loudly here.
    """
    import ast
    from pathlib import Path

    import viewer.main as viewer_main
    import viewer.state as viewer_state

    tree = ast.parse(Path(viewer_state.__file__).read_text(encoding="utf-8"))
    defined = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            defined.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    assert defined, "no state globals parsed"
    for name in defined:
        assert hasattr(viewer_state, name), name
        assert not hasattr(viewer_main, name), name


def test_rebound_state_scalars_never_imported_or_globalized_by_value():
    """Rebound ``viewer.state`` scalars must be attribute-accessed only.

    Static scan (ast) over first-party sources forbids the two ways a
    reader/writer could bypass the live binding:

    - ``from viewer.state import <scalar>`` — freezes the value at import
      time (``viewer.state`` has no public by-value API for these);
    - ``global <scalar>`` — ``STORE_GLOBAL`` writes the scanning module's
      own globals, silently shadowing ``viewer.state``.

    ``viewer/state.py`` itself is exempt from the ``global`` check: its own
    rebinds are the canonical writes.
    """
    import ast
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    state_path = repo_root / "viewer" / "state.py"
    offenders = []
    for path in repo_root.rglob("*.py"):
        rel_parts = path.relative_to(repo_root).parts
        if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        rel = path.relative_to(repo_root)
        in_viewer_pkg = rel_parts[0] == "viewer"
        is_state_module = path == state_path
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                is_state_import = module == "viewer.state" or (
                    node.level > 0 and module == "state" and in_viewer_pkg
                )
                if is_state_import:
                    offenders.extend(
                        f"{rel}:{node.lineno} from viewer.state import {alias.name}"
                        for alias in node.names
                        if alias.name in _REBOUND_STATE_SCALARS
                    )
            elif isinstance(node, ast.Global) and not is_state_module:
                offenders.extend(
                    f"{rel}:{node.lineno} global {name}"
                    for name in node.names
                    if name in _REBOUND_STATE_SCALARS
                )
    assert not offenders, offenders
