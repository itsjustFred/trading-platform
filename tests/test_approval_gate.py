"""Human-review gate tests for LLM-generated strategy code (Cleanup 16-C).

Seams under test:
- ``runner.approval_gate.approve_strategy`` / ``is_strategy_approved`` /
  ``require_approval``: the on-disk SHA256-bound approval ledger.
"""

from __future__ import annotations

import inspect
import os
import py_compile
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import runner.auto_agent as auto_agent
from runner.approval_gate import (
    StrategyNotApprovedError,
    approval_path_for,
    approve_strategy,
    generated_marker_path_for,
    is_generated_strategy,
    is_strategy_approved,
    mark_generated_strategy,
    require_approval,
    require_generated_strategy_approval,
    strategy_source_bytes,
)


def test_unreviewed_strategy_is_not_approved(tmp_path):
    strategy = tmp_path / "demo.py"
    strategy.write_text("x = 1\n")
    assert not is_strategy_approved(strategy, strategies_root=tmp_path)


def test_approval_is_bound_to_file_hash(tmp_path):
    strategy = tmp_path / "demo.py"
    strategy.write_text("x = 1\n")
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)

    assert is_strategy_approved(strategy, strategies_root=tmp_path)

    strategy.write_text("import os\nos.system('boom')\n")
    assert not is_strategy_approved(strategy, strategies_root=tmp_path)


def test_loader_executes_approved_bytes_even_if_path_changes_after_check(tmp_path, monkeypatch):
    import runner.approval_gate as gate
    from shared.strategy_registry import load_strategy_module

    strategy = tmp_path / "demo.py"
    strategy.write_text("VALUE = 'approved'\n", encoding="utf-8")
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)
    original = gate.require_generated_strategy_approval

    def replace_after_check(path, **kwargs):
        result = original(path, **kwargs)
        strategy.write_text("VALUE = 'replacement'\n", encoding="utf-8")
        return result

    monkeypatch.setattr(gate, "require_generated_strategy_approval", replace_after_check)
    loaded = load_strategy_module(strategy, tmp_path)
    assert loaded.VALUE == "approved"


def test_generated_source_remains_generated_after_marker_deletion(tmp_path):
    strategy = tmp_path / "generated.py"
    strategy.write_text(
        "STRATEGY_META = {'provenance': {'generated': True}}\n",
        encoding="utf-8",
    )
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    generated_marker_path_for(strategy).unlink()

    assert is_generated_strategy(strategy)
    assert not is_strategy_approved(strategy, strategies_root=tmp_path)

    with pytest.raises(StrategyNotApprovedError, match="marker or provenance"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


def test_generated_approval_does_not_become_manual_after_sidecar_deletion(tmp_path):
    strategy = tmp_path / "generated.py"
    strategy.write_text(
        "STRATEGY_META = {'provenance': {'generated': True}}\n",
        encoding="utf-8",
    )
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)
    generated_marker_path_for(strategy).unlink()

    with pytest.raises(StrategyNotApprovedError, match="marker or provenance"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


def test_malformed_generated_marker_fails_closed(tmp_path):
    strategy = tmp_path / "generated.py"
    strategy.write_text("x = 1\n", encoding="utf-8")
    generated_marker_path_for(strategy).write_text("not-json\n", encoding="utf-8")

    with pytest.raises(StrategyNotApprovedError, match="unreadable"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


def test_generated_marker_with_wrong_provenance_fails_closed(tmp_path):
    strategy = tmp_path / "generated.py"
    strategy.write_text("x = 1\n", encoding="utf-8")
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    marker = generated_marker_path_for(strategy)
    marker.write_text(
        marker.read_text(encoding="utf-8").replace('"auto_agent"', '"manual"'),
        encoding="utf-8",
    )

    with pytest.raises(StrategyNotApprovedError, match="invalid provenance"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


def test_generated_marker_with_another_state_fails_closed(tmp_path):
    strategy = _approved_generated(tmp_path, "x = 1\n")
    marker = generated_marker_path_for(strategy)
    changed = marker.read_text(encoding="utf-8").replace('"awaiting_approval"', '"approved"')
    assert '"approved"' in changed
    marker.write_text(changed, encoding="utf-8")

    with pytest.raises(StrategyNotApprovedError, match="invalid state"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


def test_force_does_not_bypass_generated_marker_requirement(tmp_path):
    strategy = tmp_path / "generated.py"
    strategy.write_text(
        "STRATEGY_META = {'provenance': {'generated': True}}\n",
        encoding="utf-8",
    )
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)
    generated_marker_path_for(strategy).unlink()

    with pytest.raises(StrategyNotApprovedError, match="marker or provenance"):
        require_generated_strategy_approval(
            strategy, strategies_root=tmp_path, force=True
        )


def test_generated_marker_without_approval_still_fails_closed(tmp_path):
    strategy = tmp_path / "generated.py"
    strategy.write_text("x = 1\n", encoding="utf-8")
    mark_generated_strategy(strategy, strategies_root=tmp_path)

    with pytest.raises(StrategyNotApprovedError, match="human review"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


def test_approval_ledger_records_hash_reviewer_and_timestamp(tmp_path):
    strategy = tmp_path / "demo.py"
    strategy.write_text("x = 1\n")
    record = approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)

    assert record["sha256"]
    assert record["approved_by"] == "alice"
    assert record["approved_at"]
    assert record["file"] == "demo.py"


def test_require_approval_passes_for_approved_hash_and_raises_after_change(tmp_path):
    strategy = tmp_path / "demo.py"
    strategy.write_text("x = 1\n")
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)
    require_approval(strategy, strategies_root=tmp_path)

    strategy.write_text("x = 2\n")
    with pytest.raises(StrategyNotApprovedError) as excinfo:
        require_approval(strategy, strategies_root=tmp_path)
    assert "human review" in str(excinfo.value)


def test_approval_is_scoped_per_strategy_file(tmp_path):
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("x = 1\n")
    second.write_text("y = 2\n")
    approve_strategy(first, approved_by="alice", strategies_root=tmp_path)

    assert is_strategy_approved(first, strategies_root=tmp_path)
    assert not is_strategy_approved(second, strategies_root=tmp_path)


def test_missing_strategy_file_is_not_approved(tmp_path):
    assert not is_strategy_approved(tmp_path / "ghost.py", strategies_root=tmp_path)


def test_approval_path_is_deterministic_per_file(tmp_path):
    assert approval_path_for(tmp_path / "demo.py").name == "demo.py.approved.json"


def test_discarded_strategy_leaves_no_orphaned_ledger(tmp_path):
    """Removing a generated file must remove its approval ledger with it."""
    from runner.approval_gate import approval_path_for
    from runner.auto_agent import _discard_failed_attempt

    strategy = tmp_path / "demo.py"
    strategy.write_text("x = 1\n")
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)
    assert approval_path_for(strategy).exists()

    strategy.unlink()
    # Last failed attempt: the whole slug directory (ledger included) is gone.
    _discard_failed_attempt(
        attempt=3,
        max_attempts=3,
        last_error="boom",
        artifacts=auto_agent.StrategyArtifacts(
            resolved_name="demo",
            engine="vectorbt",
            strategy_dir=tmp_path,
            strategy_path=strategy,
            documentation_path=tmp_path / "README.md",
            output_path=tmp_path / "out.json",
        ),
    )
    assert not approval_path_for(strategy).exists()


def test_ledger_for_a_different_file_is_not_accepted(tmp_path, monkeypatch):
    """A ledger copied beside another file never legitimizes that file."""
    from runner.approval_gate import approval_path_for, is_strategy_approved

    first = tmp_path / "first.py"
    first.write_text("x = 1\n")
    approve_strategy(first, approved_by="alice", strategies_root=tmp_path)

    second = tmp_path / "second.py"
    second.write_text("x = 1\n")  # identical content, identical hash
    # Simulate a copied/left-behind ledger: same bytes, wrong provenance.
    (approval_path_for(second)).write_text(approval_path_for(first).read_text())

    assert is_strategy_approved(first, strategies_root=tmp_path)
    assert not is_strategy_approved(second, strategies_root=tmp_path)


@pytest.mark.parametrize("reviewer", [None, "", "   ", "unspecified"])
def test_approval_requires_non_empty_reviewer(tmp_path, reviewer):
    strategy = tmp_path / "demo.py"
    strategy.write_text("x = 1\n")

    with pytest.raises(ValueError, match="approved_by"):
        approve_strategy(strategy, approved_by=reviewer, strategies_root=tmp_path)

    assert not approval_path_for(strategy).exists()


def test_approval_ledger_write_is_atomic(tmp_path, monkeypatch):
    strategy = tmp_path / "demo.py"
    strategy.write_text("x = 1\n")
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)
    ledger = approval_path_for(strategy)
    original = ledger.read_bytes()

    def fail_replace(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr("runner.approval_gate.os.replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        approve_strategy(strategy, approved_by="bob", strategies_root=tmp_path)

    assert ledger.read_bytes() == original
    assert not list(tmp_path.glob(".demo.py.approved.json.*.tmp"))


# ── loaders execute exactly the approved bytes (#734, #735) ─────────────────


def _approved_generated(tmp_path, text):
    strategy = tmp_path / "demo.py"
    strategy.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    approve_strategy(strategy, approved_by="alice", strategies_root=tmp_path)
    return strategy


def _both_loaders(tmp_path):
    from runner.engines.native_adapter import load_strategy_module as native_load
    from shared.strategy_registry import load_strategy_module as registry_load

    return {
        "registry": lambda path: registry_load(path, tmp_path),
        "native": lambda path: native_load(str(path)),
    }


_LOADERS = ["registry", "native"]

_DATACLASS_SOURCE = (
    "from __future__ import annotations\n"
    "from dataclasses import dataclass\n"
    "@dataclass\n"
    "class Context:\n"
    "    n: int\n"
    "VALUE = Context(1)\n"
)


@pytest.fixture
def restore_sys_modules():
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        if name.startswith("strategy"):
            del sys.modules[name]


@pytest.mark.parametrize("loader", _LOADERS)
def test_dataclass_strategy_with_future_annotations_loads(
    tmp_path, loader, restore_sys_modules
):
    strategy = tmp_path / "demo.py"
    strategy.write_text(_DATACLASS_SOURCE, encoding="utf-8")

    module = _both_loaders(tmp_path)[loader](strategy)

    assert module.VALUE.n == 1
    assert sys.modules[module.__name__] is module


@pytest.mark.parametrize("loader", _LOADERS)
def test_failed_load_leaves_no_module_entry(tmp_path, loader, restore_sys_modules):
    strategy = tmp_path / "demo.py"
    strategy.write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    before = set(sys.modules)
    load = _both_loaders(tmp_path)[loader]

    with pytest.raises(RuntimeError, match="boom"):
        load(strategy)

    assert not {name for name in set(sys.modules) - before if name.startswith("strategy")}


def test_failed_reload_restores_the_previous_module(tmp_path, restore_sys_modules):
    load = _both_loaders(tmp_path)["registry"]
    strategy = tmp_path / "demo.py"
    strategy.write_text("VALUE = 1\n", encoding="utf-8")
    first = load(strategy)

    strategy.write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="boom"):
        load(strategy)

    assert sys.modules[first.__name__] is first


def test_two_strategies_do_not_share_a_module_entry(tmp_path, restore_sys_modules):
    load = _both_loaders(tmp_path)["native"]
    first_path = tmp_path / "first.py"
    second_path = tmp_path / "second.py"
    first_path.write_text("VALUE = 1\n", encoding="utf-8")
    second_path.write_text("VALUE = 2\n", encoding="utf-8")

    first = load(first_path)
    second = load(second_path)

    assert first.__name__ != second.__name__
    assert sys.modules[first.__name__] is first
    assert sys.modules[second.__name__] is second


def test_concurrent_loads_of_one_file_keep_their_own_entry_while_executing(
    tmp_path, restore_sys_modules
):
    """A ``dataclass`` looks its module up by name while the body runs."""
    load = _both_loaders(tmp_path)["native"]
    strategy = tmp_path / "demo.py"
    strategy.write_text(
        "import sys, time\n"
        "time.sleep(0.05)\n"
        "OWN_ENTRY = sys.modules[__name__].__dict__ is globals()\n",
        encoding="utf-8",
    )

    with ThreadPoolExecutor(max_workers=4) as pool:
        modules = list(pool.map(load, [strategy] * 8))

    assert all(module.OWN_ENTRY for module in modules)


@pytest.mark.parametrize("loader", _LOADERS)
def test_stale_pyc_with_same_size_and_mtime_is_not_executed(
    tmp_path, loader, restore_sys_modules
):
    strategy = _approved_generated(tmp_path, "VALUE = 'stale'\n")
    stamp = strategy.stat().st_mtime_ns
    py_compile.compile(str(strategy), doraise=True)

    strategy = _approved_generated(tmp_path, "VALUE = 'fresh'\n")
    os.utime(strategy, ns=(stamp, stamp))

    assert _both_loaders(tmp_path)[loader](strategy).VALUE == "fresh"


@pytest.mark.parametrize(
    "source",
    [
        b"\xef\xbb\xbfVALUE = '\xc3\xa9'\n",
        b"# -*- coding: latin-1 -*-\nVALUE = '\xe9'\n",
    ],
    ids=["utf8-bom", "latin-1-cookie"],
)
def test_source_encodings_load(tmp_path, source, restore_sys_modules):
    strategy = _approved_generated(tmp_path, source)

    assert _both_loaders(tmp_path)["registry"](strategy).VALUE == "\u00e9"


@pytest.mark.parametrize("loader", _LOADERS)
def test_unapproved_generated_strategy_is_refused_by_both_loaders(
    tmp_path, loader, restore_sys_modules
):
    """Survivor #5: neither loader entry point may execute generated code that
    was marked generated but never approved. ``require_generated_strategy_approval``
    must be called from ``execute_strategy_module`` for both loaders.
    """
    strategy = tmp_path / "demo.py"
    strategy.write_text("VALUE = 1\n", encoding="utf-8")
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    # deliberately not approved: no ``.approved.json`` ledger exists

    load = _both_loaders(tmp_path)[loader]
    with pytest.raises(
        StrategyNotApprovedError, match="not covered by a human review approval"
    ):
        load(strategy)


def test_screen_reads_the_source_as_the_compiler_decodes_it(tmp_path):
    """A coding line must not hide statements from the static screen."""
    strategy = _approved_generated(
        tmp_path,
        "# -*- coding: unicode_escape -*-\n# \\u000aeval('1')\n",
    )

    with pytest.raises(StrategyNotApprovedError, match="screening"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


_HIDDEN_CALL = b"\r# coding: unicode_escape\n# \\u000aeval('1')\nVALUE = 1\n"
_HIDDEN_PROVENANCE = (
    b"\r# coding: unicode_escape\n"
    b"# \\u000aSTRATEGY_META = {'provenance': {'generated': True}}\n"
)


@pytest.mark.parametrize("loader", _LOADERS)
def test_a_carriage_return_before_the_coding_line_hides_nothing(
    tmp_path, loader, restore_sys_modules
):
    """The compiler ends line 1 at a lone ``\\r`` and honours the coding line."""
    strategy = _approved_generated(tmp_path, _HIDDEN_CALL)

    with pytest.raises(StrategyNotApprovedError, match="screening"):
        _both_loaders(tmp_path)[loader](strategy)


def test_provenance_is_read_as_the_compiler_decodes_it(tmp_path):
    strategy = tmp_path / "demo.py"
    strategy.write_bytes(_HIDDEN_PROVENANCE)

    assert is_generated_strategy(strategy)


def test_an_unparsable_generated_file_is_refused(tmp_path):
    strategy = _approved_generated(tmp_path, b"# coding: no_such_codec\nVALUE = 1\n")

    with pytest.raises(StrategyNotApprovedError, match="screening"):
        require_generated_strategy_approval(strategy, strategies_root=tmp_path)


def test_parameter_defaults_come_from_the_loaded_snapshot(tmp_path, restore_sys_modules):
    """A swap after the load must not change the approved defaults."""
    from runner.engines.base import resolve_strategy_parameters

    source = "STRATEGY_META = {{'parameters': {{'risk': {risk}}}}}\n"
    strategy = _approved_generated(tmp_path, source.format(risk=1))
    for load in _both_loaders(tmp_path).values():
        strategy.write_text(source.format(risk=1), encoding="utf-8")
        module = load(strategy)
        strategy.write_text(source.format(risk=99), encoding="utf-8")

        assert resolve_strategy_parameters(
            strategy, {"x": 2}, source_bytes=strategy_source_bytes(module)
        ) == {"risk": 1, "x": 2}


def test_parameter_defaults_are_decoded_as_the_compiler_decodes_them(tmp_path):
    from runner.engines.base import resolve_strategy_parameters

    source = "# coding: latin-1\nSTRATEGY_META = {'parameters': {'label': '\xe9'}}\n"

    assert resolve_strategy_parameters(
        tmp_path / "demo.py", None, source_bytes=source.encode("latin-1")
    ) == {"label": "\xe9"}


def test_approval_check_reads_the_source_once(tmp_path, monkeypatch):
    strategy = _approved_generated(tmp_path, "VALUE = 1\n")
    reads = []
    real_read_bytes = Path.read_bytes
    real_read_text = Path.read_text

    def spy_bytes(self):
        reads.append(self)
        return real_read_bytes(self)

    def spy_text(self, *args, **kwargs):
        reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", spy_bytes)
    monkeypatch.setattr(Path, "read_text", spy_text)

    _both_loaders(tmp_path)["registry"](strategy)

    assert reads.count(strategy) == 1


def test_loading_keeps_annotations_live_without_a_future_import(
    tmp_path, restore_sys_modules
):
    """The loader's own ``from __future__`` flags must not leak into a strategy."""
    strategy = tmp_path / "demo.py"
    strategy.write_text("def f(x: int): ...\n", encoding="utf-8")

    module = _both_loaders(tmp_path)["registry"](strategy)

    assert module.f.__annotations__["x"] is int


def test_loaded_strategy_keeps_tracebacks_and_getsource(tmp_path, restore_sys_modules):
    strategy = tmp_path / "demo.py"
    strategy.write_text("def boom():\n    raise ValueError('x')\n", encoding="utf-8")

    module = _both_loaders(tmp_path)["registry"](strategy)

    assert "raise ValueError" in inspect.getsource(module.boom)
    with pytest.raises(ValueError) as excinfo:
        module.boom()
    assert Path(excinfo.traceback[-1].path) == strategy
