"""Characterization tests for ``viewer.state`` (S07 part 2).

``viewer.main`` moved its process-global caches, locks, flags and the
live-stream broker into ``viewer.state``. ``viewer.main._X`` reads delegate
via module ``__getattr__`` and writes forward via module ``__setattr__`` so
rebound scalars cannot be shadowed. These tests pin that contract.
"""

def test_state_owns_the_moved_globals():
    import viewer.main as viewer_main
    import viewer.state as viewer_state

    for name in (
        "_STRATEGIES_CACHE",
        "_STRATEGIES_CACHE_LOCK",
        "_LIVE_ACCOUNTS_CACHE",
        "_DATA_VIEWS_CACHE",
        "_BACKTEST_META_CACHE",
        "_BACKTEST_EQUITY_PREVIEW_CACHE",
        "_PORTFOLIO_META_CACHE",
        "_TASK_STATUS_WEIGHTS",
        "_COALESCED_CLEANUP_PENDING",
        "_COALESCED_CLEANUP_STATE_LOCK",
        "_LIVE_STREAM_BROKER",
        "_BACKGROUND_PREWARM_EXECUTOR",
        "_DaemonThreadPoolExecutor",
    ):
        assert getattr(viewer_state, name) is getattr(viewer_main, name), name


def test_state_scalars_are_not_shadowed_by_viewer_main():
    """A write on ``viewer.state`` is visible through ``viewer.main._X``."""
    import viewer.main as viewer_main
    import viewer.state as viewer_state

    sentinel = object()
    original = viewer_state._TASK_CACHE_HYDRATED
    try:
        viewer_state._TASK_CACHE_HYDRATED = sentinel
        assert viewer_main._TASK_CACHE_HYDRATED is sentinel
    finally:
        viewer_state._TASK_CACHE_HYDRATED = original


def test_viewer_main_write_to_state_name_forwards_to_state():
    """``viewer.main._X = ...`` on a moved name writes through to state."""
    import viewer.main as viewer_main
    import viewer.state as viewer_state

    sentinel = object()
    original = viewer_state._TASK_CACHE_HYDRATED
    try:
        viewer_main._TASK_CACHE_HYDRATED = sentinel
        assert viewer_state._TASK_CACHE_HYDRATED is sentinel
        assert sentinel not in vars(viewer_main).values()
    finally:
        viewer_main._TASK_CACHE_HYDRATED = original
    assert viewer_state._TASK_CACHE_HYDRATED is original


def test_viewer_main_write_to_own_name_stays_on_main():
    """Names that are real ``viewer.main`` attributes are not forwarded."""
    import viewer.main as viewer_main
    import viewer.state as viewer_state

    sentinel = object()
    assert not hasattr(viewer_state, "_state_write_probe")
    try:
        viewer_main._state_write_probe = sentinel
        assert vars(viewer_main)["_state_write_probe"] is sentinel
    finally:
        del viewer_main._state_write_probe


def test_viewer_main_does_not_shadow_state_names_in_its_dict():
    """Delegated names must not exist in ``viewer.main.__dict__`` — a stale
    module-level binding would silently bypass ``viewer.state``."""
    import viewer.main as viewer_main

    for name in viewer_main._STATE_DELEGATED_NAMES:
        assert name not in vars(viewer_main), name


def test_delegated_names_match_state_module_definitions():
    """``_STATE_DELEGATED_NAMES`` must equal ``viewer.state``'s own globals.

    Parsed from source so a global added to (or removed from) ``state.py``
    without updating the allowlist fails here instead of drifting silently.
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
    expected = defined - {"_main"}
    assert viewer_main._STATE_DELEGATED_NAMES == expected


def test_viewer_main_module_class_forwards_writes():
    """The module-class swap installing ``__setattr__`` must stay in place."""
    import viewer.main as viewer_main

    assert type(viewer_main).__name__ == "_ViewerMainModule"


def test_state_globals_never_imported_or_globalized_by_value():
    """Rebound ``viewer.state`` scalars must be attribute-accessed only.

    Static scan (ast) over first-party sources forbids the three ways a
    reader/writer could bypass the live binding:

    - ``from viewer.state import ...`` — freezes the value at import time
      (``viewer.state`` has no public by-value API);
    - ``from viewer.main import <delegated name>`` — same freeze through
      the delegation shim;
    - ``global <delegated name>`` — ``STORE_GLOBAL`` writes
      ``viewer.main.__dict__`` directly, bypassing ``__setattr__``
      write-forwarding.
    """
    import ast
    from pathlib import Path

    import viewer.main as viewer_main

    delegated = viewer_main._STATE_DELEGATED_NAMES
    repo_root = Path(__file__).resolve().parent.parent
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
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                is_state_import = module == "viewer.state" or (
                    node.level > 0 and module == "state" and in_viewer_pkg
                )
                is_main_import = module == "viewer.main" or (
                    node.level > 0 and module == "main" and in_viewer_pkg
                )
                if is_state_import:
                    offenders.append(f"{rel}:{node.lineno} from viewer.state import")
                elif is_main_import:
                    offenders.extend(
                        f"{rel}:{node.lineno} from viewer.main import {alias.name}"
                        for alias in node.names
                        if alias.name in delegated
                    )
            elif isinstance(node, ast.Global):
                offenders.extend(
                    f"{rel}:{node.lineno} global {name}"
                    for name in node.names
                    if name in delegated
                )
    assert not offenders, offenders


def test_viewer_main_delete_of_state_name_forwards_to_state():
    """``del viewer.main._X`` on a delegated name deletes it on ``state``."""
    import viewer.main as viewer_main
    import viewer.state as viewer_state

    original = viewer_state._LEGACY_HOOKS_INSTALLED
    try:
        del viewer_main._LEGACY_HOOKS_INSTALLED
        assert not hasattr(viewer_state, "_LEGACY_HOOKS_INSTALLED")
        assert not hasattr(viewer_main, "_LEGACY_HOOKS_INSTALLED")
    finally:
        viewer_state._LEGACY_HOOKS_INSTALLED = original


def test_state_internal_helpers_are_not_delegated():
    """``viewer.state`` helpers like ``_main`` stay internal to state."""
    import viewer.main as viewer_main
    import viewer.state as viewer_state

    assert "_main" not in viewer_main._STATE_DELEGATED_NAMES
    assert not hasattr(viewer_main, "_main")
    assert viewer_state._main() is viewer_main


def test_unknown_attribute_still_raises_attribute_error():
    import viewer.main as viewer_main

    assert not hasattr(viewer_main, "_definitely_not_a_viewer_global")
