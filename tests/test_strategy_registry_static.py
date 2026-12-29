"""Static strategy registry tests (Cleanup 20-D).

Listing/looking up strategies must not execute strategy files: the registry
derives metadata by parsing, and only explicit load entry points used for
actual backtests may import a module.
"""

from __future__ import annotations

import builtins
import os
import sys
from pathlib import Path

import pytest

from shared import strategy_registry


@pytest.fixture
def no_strategy_imports(monkeypatch):
    """Block exec/import of strategy files for the duration of a test."""

    original_import = builtins.__import__
    blocked: list[str] = []

    def _guard(name, globals=None, locals=None, fromlist=(), level=0):
        # importlib used by the registry goes through __import__ too; block
        # any import whose name matches a strategy module naming pattern.
        if name.startswith("strategy_"):
            blocked.append(name)
            raise AssertionError(f"strategy module import attempted: {name}")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _guard)
    return blocked


def test_iter_strategy_entries_does_not_execute_strategy_files(
    tmp_path: Path, no_strategy_imports
) -> None:
    """Listing strategies parses instead of importing."""
    from shared.strategy_registry import iter_strategy_entries

    strategy_dir = tmp_path / "example_strategy"
    strategy_dir.mkdir()
    (strategy_dir / "example_strategy.py").write_text(
        "STRATEGY_META = {'name': 'Example Strategy', 'tags': {'type': ['trend']}}\n",
        encoding="utf-8",
    )

    entries = iter_strategy_entries(strategy_dir)

    assert len(entries) == 1
    assert entries[0].slug == "example_strategy"
    assert entries[0].display_name == "Example Strategy"
    assert not no_strategy_imports


def test_strategy_folder_auxiliary_dirs_are_not_strategies(tmp_path: Path) -> None:
    """``mt5/``, ``reference/`` and ``_template/`` never load as strategies."""
    from shared.strategy_registry import iter_strategy_entries, iter_strategy_files

    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "foldered_strategy"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "foldered_strategy.py").write_text(
        "STRATEGY_META = {'name': 'Folded Strategy'}\n",
        encoding="utf-8",
    )
    (strategy_dir / "SOURCE.md").write_text("# source\n", encoding="utf-8")
    (strategy_dir / "__init__.py").write_text("", encoding="utf-8")

    mt5_dir = strategy_dir / "mt5"
    mt5_dir.mkdir()
    (mt5_dir / "mt5.py").write_text(
        "STRATEGY_META = {'name': 'MT5 Helper'}\n",
        encoding="utf-8",
    )
    reference_dir = strategy_dir / "reference"
    reference_dir.mkdir()
    (reference_dir / "reference.py").write_text(
        "STRATEGY_META = {'name': 'Reference Helper'}\n",
        encoding="utf-8",
    )
    template_dir = strategies_dir / "_template"
    template_dir.mkdir()
    (template_dir / "_template.py").write_text(
        "STRATEGY_META = {'name': 'Template'}\n",
        encoding="utf-8",
    )

    assert iter_strategy_files(strategies_dir) == [strategy_dir / "foldered_strategy.py"]
    entries = iter_strategy_entries(strategies_dir)
    assert [entry.slug for entry in entries] == ["foldered_strategy"]
    assert entries[0].display_name == "Folded Strategy"


def test_real_strategies_tree_nested_dirs_are_declared_auxiliary() -> None:
    """Every directory nested inside a strategy folder must be ignored by name.

    ``iter_strategy_files`` enumerates any ``<dir>/<dir>.py`` pair outside
    ``_STRATEGY_IGNORED_DIRS``; a new auxiliary folder (``data/``,
    ``fixtures/``, …) added without extending the set would be silently queued
    as a runnable strategy. This pins the reserved names against the real
    tree so adding one fails here instead of in a backtest queue.
    """
    from shared.strategy_registry import _STRATEGY_IGNORED_DIRS, DEFAULT_STRATEGIES_DIR

    undeclared = sorted(
        dirpath.name
        for dirpath in DEFAULT_STRATEGIES_DIR.rglob("*")
        if dirpath.is_dir()
        and len(dirpath.relative_to(DEFAULT_STRATEGIES_DIR).parts) >= 2
        and not dirpath.name.startswith((".", "__"))
        and dirpath.name not in _STRATEGY_IGNORED_DIRS
    )

    assert undeclared == []


def test_real_strategies_tree_top_level_dirs_are_strategies_or_auxiliary() -> None:
    """Top-level ``strategies/`` dirs must be strategy folders or declared aux.

    A strategy folder contains ``<name>.py``; a declared auxiliary dir is in
    ``_STRATEGY_IGNORED_DIRS``; anything else must hold no Python at all
    (e.g. a docs-only folder). A new auxiliary dir carrying ``.py`` files
    would otherwise ship in the wheel and be linted as platform code.
    """
    from shared.strategy_registry import _STRATEGY_IGNORED_DIRS, DEFAULT_STRATEGIES_DIR

    undeclared = []
    collisions = []
    for dirpath in DEFAULT_STRATEGIES_DIR.iterdir():
        if not dirpath.is_dir():
            continue
        if dirpath.name in _STRATEGY_IGNORED_DIRS:
            # A reserved aux dir holding <name>.py is never discovered — it
            # would only masquerade as a strategy. Fail so the collision is
            # renamed or the ignore set is revisited deliberately.
            if (dirpath / f"{dirpath.name}.py").exists():
                collisions.append(dirpath.name)
            continue
        if (dirpath / f"{dirpath.name}.py").exists():
            continue
        if not any(dirpath.rglob("*.py")):
            continue
        undeclared.append(dirpath.name)

    assert undeclared == []
    assert collisions == []


def test_iter_strategy_files_skips_symlinked_auxiliary_code(tmp_path: Path) -> None:
    """A strategy-named symlink into an ignored dir must not be discovered."""
    from shared.strategy_registry import iter_strategy_files

    strategies_dir = tmp_path / "strategies"
    aux_dir = strategies_dir / "foo" / "reference"
    aux_dir.mkdir(parents=True)
    hidden = aux_dir / "hidden.py"
    hidden.write_text("STRATEGY_META = {'name': 'Hidden'}\n", encoding="utf-8")
    (strategies_dir / "foo" / "foo.py").symlink_to(hidden)

    assert iter_strategy_files(strategies_dir) == []


def test_iter_strategy_files_skips_symlink_out_of_aux_dir(tmp_path: Path) -> None:
    """A symlink inside an aux dir resolving outside it must not be discovered.

    ``foo/reference/reference.py`` -> ``../foo.py`` resolves to ``foo/foo.py``,
    whose parents hold no ignored dir; only the candidate's own path reveals
    the auxiliary location.
    """
    from shared.strategy_registry import iter_strategy_files

    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "foo"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "foo.py").write_text("STRATEGY_META = {}\n", encoding="utf-8")
    aux_dir = strategy_dir / "reference"
    aux_dir.mkdir()
    (aux_dir / "reference.py").symlink_to(strategy_dir / "foo.py")

    files = iter_strategy_files(strategies_dir)

    assert [path.name for path in files] == ["foo.py"]


def test_iter_strategy_files_survives_symlink_loop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A self-referential symlink must not abort discovery of other strategies.

    The skip is reported: a silently dropped strategy would vanish from
    backtest queues without a trace.
    """
    import logging

    from shared.strategy_registry import iter_strategy_files

    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "foo"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "foo.py").write_text("STRATEGY_META = {}\n", encoding="utf-8")
    bad_dir = strategies_dir / "bar"
    bad_dir.mkdir()
    (bad_dir / "bar.py").symlink_to(bad_dir / "bar.py")

    with caplog.at_level(logging.WARNING, logger="shared.strategy_registry"):
        files = iter_strategy_files(strategies_dir)

    assert [path.name for path in files] == ["foo.py"]
    assert "bar.py" in caplog.text


def test_auxiliary_dir_exclusions_cover_ignore_set() -> None:
    """Wheel, ruff and mypy excludes must cover ``_STRATEGY_IGNORED_DIRS``.

    Discovery ignores aux dirs by name; the pyproject excludes keep the same
    material out of the wheel and the lint/type surface. A name added to only
    some of the sites ships restricted code or fails CI loudly — pin the
    contract here instead.
    """
    import re
    import tomllib

    from shared.strategy_registry import _STRATEGY_IGNORED_DIRS

    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_exclude = config["tool"]["hatch"]["build"]["targets"]["wheel"]["exclude"]
    ruff_exclude = config["tool"]["ruff"]["extend-exclude"]
    mypy_exclude = config["tool"]["mypy"]["exclude"]

    for name in _STRATEGY_IGNORED_DIRS:
        assert f"strategies/**/{name}" in wheel_exclude, name
        assert f"strategies/**/{name}" in ruff_exclude, name
        assert re.search(mypy_exclude, f"strategies/s/nested/{name}/x.py"), name
        assert re.search(mypy_exclude, f"strategies/{name}/x.py"), name


def test_find_strategy_entry_does_not_execute_strategy_files(
    tmp_path: Path, no_strategy_imports
) -> None:
    """Lookup by identifier parses instead of importing."""
    from shared.strategy_registry import find_strategy_entry

    strategy_dir = tmp_path / "lookup_strategy"
    strategy_dir.mkdir()
    (strategy_dir / "lookup_strategy.py").write_text(
        "STRATEGY_META = {'name': 'Lookup Strategy'}\n",
        encoding="utf-8",
    )

    entry = find_strategy_entry("lookup_strategy", strategy_dir)

    assert entry is not None
    assert entry.display_name == "Lookup Strategy"
    assert not no_strategy_imports


def test_load_strategy_meta_is_static(tmp_path: Path) -> None:
    """load_strategy_meta returns parsed STRATEGY_META without importing."""
    from shared.strategy_registry import load_strategy_meta

    strategy_dir = tmp_path / "static_meta"
    strategy_dir.mkdir()
    (strategy_dir / "static_meta.py").write_text(
        "STRATEGY_META = {'name': 'Static Meta', 'engine': 'native'}\n",
        encoding="utf-8",
    )

    meta = load_strategy_meta(strategy_dir / "static_meta.py", strategy_dir)

    assert meta == {"name": "Static Meta", "engine": "native"}


def test_load_strategy_meta_without_literal(tmp_path: Path) -> None:
    """Dynamic STRATEGY_META yields {} and an explicit-load error is not raised."""
    from shared.strategy_registry import load_strategy_meta

    strategy_dir = tmp_path / "dynamic_meta"
    strategy_dir.mkdir()
    (strategy_dir / "dynamic_meta.py").write_text(
        "import os\nSTRATEGY_META = {'name': os.environ.get('X', 'y')}\n",
        encoding="utf-8",
    )

    assert load_strategy_meta(strategy_dir / "dynamic_meta.py", strategy_dir) == {}


def test_load_strategy_meta_resolves_a_relative_path_from_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative strategy path keeps its old meaning: relative to the cwd.

    ``scripts/regenerate_backtests.py``, ``scripts/engine_speed_benchmark.py``
    and the matrix runner pass paths such as
    ``strategies/example_sma/example_sma.py`` while running from the repo root.
    Joining that onto ``strategies_dir`` a second time would look in
    ``strategies/strategies/...``, read nothing, and silently return ``{}``
    (and ``MARKET_DATA`` from the type fallback).
    """
    from shared.models import StrategyType
    from shared.strategy_registry import detect_strategy_type, load_strategy_meta

    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "relative_strategy"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "relative_strategy.py").write_text(
        "STRATEGY_META = {'name': 'Relative', 'strategy_type': 'signal_processor'}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    relative = Path("strategies") / "relative_strategy" / "relative_strategy.py"

    assert load_strategy_meta(relative, strategies_dir) == {
        "name": "Relative",
        "strategy_type": "signal_processor",
    }
    assert detect_strategy_type(relative, strategies_dir) == StrategyType.SIGNAL_PROCESSOR


def test_detect_strategy_type_is_static(tmp_path: Path) -> None:
    """Type detection reads STRATEGY_META statically; falls back to MARKET_DATA."""
    from shared.models import StrategyType
    from shared.strategy_registry import detect_strategy_type

    strategy_dir = tmp_path / "typed_strategy"
    strategy_dir.mkdir()
    (strategy_dir / "typed_strategy.py").write_text(
        "STRATEGY_META = {'name': 'Typed', 'strategy_type': 'signal_processor'}\n",
        encoding="utf-8",
    )

    detected = detect_strategy_type(strategy_dir / "typed_strategy.py", strategy_dir)
    assert detected == StrategyType.SIGNAL_PROCESSOR

    # A signal-processor *class* is detected statically from the AST class shape
    # (name + process_signal method) — the file is still never executed.
    class_dir = tmp_path / "class_strategy"
    class_dir.mkdir()
    (class_dir / "class_strategy.py").write_text(
        "class ExampleSignalProcessor:\n"
        "    def process_signal(self, raw_signal, market_data):\n"
        "        return raw_signal\n",
        encoding="utf-8",
    )
    assert detect_strategy_type(class_dir / "class_strategy.py", class_dir) == (
        StrategyType.SIGNAL_PROCESSOR
    )

    # A class without the process_signal method is not a signal processor.
    bare_dir = tmp_path / "bare_strategy"
    bare_dir.mkdir()
    (bare_dir / "bare_strategy.py").write_text(
        "class ExampleSignalProcessor:\n"
        "    def run(self):\n"
        "        return None\n",
        encoding="utf-8",
    )
    assert detect_strategy_type(bare_dir / "bare_strategy.py", bare_dir) == (
        StrategyType.MARKET_DATA
    )


def test_strategy_reads_are_contained_to_strategies_dir(tmp_path: Path) -> None:
    """Path traversal / outside files are never read by listing-time lookups (S8707)."""
    from shared.models import StrategyType
    from shared.strategy_registry import detect_strategy_type, load_strategy_meta

    strategy_dir = tmp_path / "strategies"
    strategy_dir.mkdir()
    (strategy_dir / "contained.py").write_text(
        "STRATEGY_META = {'name': 'Contained', 'strategy_type': 'signal_processor'}\n",
        encoding="utf-8",
    )

    # A file outside strategies_dir is not read, even when pointed at directly.
    outside = tmp_path / "outside.py"
    outside.write_text(
        "STRATEGY_META = {'name': 'Outside', 'strategy_type': 'signal_processor'}\n",
        encoding="utf-8",
    )
    assert load_strategy_meta(outside, strategy_dir) == {}
    assert detect_strategy_type(outside, strategy_dir) == StrategyType.MARKET_DATA

    # A traversal path that resolves outside is rejected as well.
    traversal = strategy_dir / ".." / "outside.py"
    assert load_strategy_meta(traversal, strategy_dir) == {}
    assert detect_strategy_type(traversal, strategy_dir) == StrategyType.MARKET_DATA

    # A symlink escaping the tree is rejected; a contained symlink is followed.
    escaping_link = strategy_dir / "escape.py"
    escaping_link.symlink_to(outside)
    assert load_strategy_meta(escaping_link, strategy_dir) == {}

    linked_name = strategy_dir / "linked.py"
    linked_name.symlink_to(strategy_dir / "contained.py")
    assert load_strategy_meta(linked_name, strategy_dir) == {
        "name": "Contained",
        "strategy_type": "signal_processor",
    }


def test_iter_strategy_entries_skips_dynamic_meta(tmp_path: Path) -> None:
    """Strategies with non-literal STRATEGY_META are skipped, not imported."""
    from shared.strategy_registry import iter_strategy_entries

    dynamic_dir = tmp_path / "dynamic_strategy"
    dynamic_dir.mkdir()
    (dynamic_dir / "dynamic_strategy.py").write_text(
        "import os\nSTRATEGY_META = {'name': os.environ.get('STRATEGY_NAME', 'never')}\n",
        encoding="utf-8",
    )

    assert iter_strategy_entries(dynamic_dir) == []


def test_vectorbt_only_signal_keys_detects_dict_and_subscript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``entry_stop`` counts as a dict-literal key or subscript index only."""
    import shared.strategy_registry as registry
    from shared.strategy_registry import vectorbt_only_signal_keys

    monkeypatch.setattr(
        registry, "VECTORBT_ONLY_SIGNAL_KEYS", frozenset({"entry_stop"})
    )

    strategy_dir = tmp_path / "stop_strategy"
    strategy_dir.mkdir()
    (strategy_dir / "stop_strategy.py").write_text(
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    indicators = {'stop_loss': pd.Series([1.0]), 'entry_stop': pd.Series([2.0])}\n"
        "    indicators['entry_stop'] = indicators['entry_stop'] * 2\n"
        "    return pd.Series([True]), pd.Series([False]), indicators\n",
        encoding="utf-8",
    )

    assert vectorbt_only_signal_keys(strategy_dir / "stop_strategy.py") == frozenset(
        {"entry_stop"}
    )


def test_vectorbt_only_signal_keys_covers_call_publication_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``dict(entry_stop=...)`` and ``setdefault("entry_stop", ...)`` also count."""
    import shared.strategy_registry as registry
    from shared.strategy_registry import vectorbt_only_signal_keys

    monkeypatch.setattr(
        registry, "VECTORBT_ONLY_SIGNAL_KEYS", frozenset({"entry_stop"})
    )

    strategy_dir = tmp_path / "call_forms"
    strategy_dir.mkdir()
    (strategy_dir / "call_forms.py").write_text(
        "def generate_signals(df, params):\n"
        "    indicators = dict(entry_stop=1.0, stop_loss=2.0)\n"
        "    indicators.setdefault('entry_stop', 3.0)\n"
        "    return None, None, indicators\n",
        encoding="utf-8",
    )

    assert vectorbt_only_signal_keys(strategy_dir / "call_forms.py") == frozenset(
        {"entry_stop"}
    )


def test_vectorbt_only_signal_keys_ignores_mentions_and_other_keys(tmp_path: Path) -> None:
    """A STRATEGY_META note or variable name mentioning the key must not match."""
    from shared.strategy_registry import vectorbt_only_signal_keys

    strategy_dir = tmp_path / "mention_strategy"
    strategy_dir.mkdir()
    (strategy_dir / "mention_strategy.py").write_text(
        "STRATEGY_META = {'name': 'Mention', 'notes': 'no entry_stop fills here'}\n"
        "entry_stop_distance = 1.5\n"
        "def generate_signals(df, params):\n"
        "    indicators = {'stop_distance': entry_stop_distance, 'exit_reason': 'x'}\n"
        "    return None, None, indicators\n",
        encoding="utf-8",
    )

    assert vectorbt_only_signal_keys(strategy_dir / "mention_strategy.py") == frozenset()


def test_vectorbt_only_signal_keys_ignores_strategy_meta_parameters(tmp_path: Path) -> None:
    """Tuning knobs under ``STRATEGY_META`` are config, not published signals."""
    from shared.strategy_registry import vectorbt_only_signal_keys

    strategy_dir = tmp_path / "meta_params"
    strategy_dir.mkdir()
    (strategy_dir / "meta_params.py").write_text(
        "STRATEGY_META = {\n"
        "    'name': 'Meta Params',\n"
        "    'parameters': {'atr_period': 14, 'entry_stop': 1.5},\n"
        "}\n"
        "def generate_signals(df, params):\n"
        "    return None, None, {'stop_distance': 2.0}\n",
        encoding="utf-8",
    )

    assert vectorbt_only_signal_keys(strategy_dir / "meta_params.py") == frozenset()


def test_vectorbt_only_signal_keys_real_registry() -> None:
    """The shipped registry: no strategy emits a dead signal key (#525).

    ``entry_stop`` left the dead set when the native engine learned pending
    stop entries, so us100_scalper is honoured again."""
    from shared.strategy_registry import (
        VECTORBT_ONLY_SIGNAL_KEYS,
        iter_strategy_files,
        strategy_slug_for_path,
        vectorbt_only_signal_keys,
    )

    # exit_reason is a replaceable label, not a fill-semantics input — adding
    # it would exclude nearly every strategy (pre-mortem finding, PR #447).
    assert "exit_reason" not in VECTORBT_ONLY_SIGNAL_KEYS

    strategies_dir = Path(__file__).resolve().parents[1] / "strategies"
    hits = {
        strategy_slug_for_path(path, strategies_dir)
        for path in iter_strategy_files(strategies_dir)
        if vectorbt_only_signal_keys(path)
    }

    assert hits == set()


def test_engine_dead_signal_keys_ignores_atr_keys(tmp_path: Path) -> None:
    """``atr*`` keys are consumed by native ATR sizing — never dead (#484)."""
    from shared.strategy_registry import engine_dead_signal_keys_for_path

    strategy_dir = tmp_path / "atr_only"
    strategy_dir.mkdir()
    (strategy_dir / "atr_only.py").write_text(
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    indicators = {'atr': pd.Series([1.0]), 'atr_value': pd.Series([2.0])}\n"
        "    return pd.Series([True]), pd.Series([False]), indicators\n",
        encoding="utf-8",
    )

    assert engine_dead_signal_keys_for_path(strategy_dir / "atr_only.py") == frozenset()


def test_engine_dead_signal_keys_real_registry() -> None:
    """The shipped registry: no strategy emits a dead signal key (#525)."""
    from shared.strategy_registry import (
        engine_dead_signal_keys_for_path,
        iter_strategy_files,
        strategy_slug_for_path,
    )

    strategies_dir = Path(__file__).resolve().parents[1] / "strategies"
    hits = {
        strategy_slug_for_path(path, strategies_dir)
        for path in iter_strategy_files(strategies_dir)
        if engine_dead_signal_keys_for_path(path)
    }

    assert hits == set()


def test_published_signal_keys_ignores_param_reads(tmp_path: Path) -> None:
    """``params['atr_period']`` reads and STRATEGY_META parameters are not
    signal publications — the scan must not count tuning knob names."""
    from shared.strategy_registry import engine_dead_signal_keys_for_path

    strategy_dir = tmp_path / "param_reads"
    strategy_dir.mkdir()
    (strategy_dir / "param_reads.py").write_text(
        "STRATEGY_META = {'parameters': {'atr_period': 14, 'entry_stop_timeout': 5}}\n"
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    period = params['atr_period']\n"
        "    signals = {'stop_loss': pd.Series([1.0])}\n"
        "    signals['stop_loss'] = signals['stop_loss'] * period\n"
        "    return None, None, signals\n",
        encoding="utf-8",
    )

    assert engine_dead_signal_keys_for_path(strategy_dir / "param_reads.py") == frozenset()


def test_published_signal_keys_still_catches_subscript_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Store-context subscripts publish keys; Load-context reads do not."""
    import shared.strategy_registry as registry
    from shared.strategy_registry import engine_dead_signal_keys_for_path

    monkeypatch.setattr(
        registry, "VECTORBT_ONLY_SIGNAL_KEYS", frozenset({"entry_stop"})
    )

    strategy_dir = tmp_path / "subscript_writes"
    strategy_dir.mkdir()
    (strategy_dir / "subscript_writes.py").write_text(
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    indicators = {}\n"
        "    indicators['entry_stop'] = pd.Series([1.0])\n"
        "    lookback = params.get('window', indicators.get('window', 3))\n"
        "    return None, None, indicators\n",
        encoding="utf-8",
    )

    assert engine_dead_signal_keys_for_path(
        strategy_dir / "subscript_writes.py"
    ) == frozenset({"entry_stop"})






def test_load_strategy_module_remains_explicit(tmp_path: Path) -> None:
    """The explicit load entry point still exists for real backtest runs."""
    from runner.approval_gate import load_strategy_module

    strategy_dir = tmp_path / "explicit_strategy"
    strategy_dir.mkdir()
    (strategy_dir / "explicit_strategy.py").write_text(
        "MARKER = 'loaded'\nSTRATEGY_META = {'name': 'Explicit'}\n",
        encoding="utf-8",
    )

    module = load_strategy_module(strategy_dir / "explicit_strategy.py", strategy_dir)
    assert module.MARKER == "loaded"


def test_engine_dead_signal_keys_runtime_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runtime variant catches keys the static scan cannot see (#484).
    ``atr*`` keys are consumed by native ATR sizing and are never dead.

    The shipped dead set is empty (#525), so the test pins a representative
    key to prove the intersection still works."""
    import shared.strategy_registry as registry
    from shared.strategy_registry import engine_dead_signal_keys

    monkeypatch.setattr(
        registry, "VECTORBT_ONLY_SIGNAL_KEYS", frozenset({"entry_stop"})
    )

    assert engine_dead_signal_keys(
        {"entries", "exits", "Entry_Stop", "atr_value", "stop_loss", "sma"}
    ) == frozenset({"entry_stop"})
    assert engine_dead_signal_keys({"atr_stop", "ATR_value", "take_profit"}) == frozenset()
    assert engine_dead_signal_keys(set()) == frozenset()
    assert engine_dead_signal_keys({"entries", "exits", "stop_loss"}) == frozenset()


def test_load_strategy_meta_strict_raises_for_source_outside_dir(tmp_path: Path) -> None:
    """A path escaping strategies_dir is an error, not a silent {}."""
    from shared.strategy_registry import load_strategy_meta_strict

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir()
    outsider = tmp_path / "outsider.py"
    outsider.write_text("STRATEGY_META = {'name': 'Out'}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="cannot load strategy metadata"):
        load_strategy_meta_strict(outsider, strategies_dir)


def test_load_strategy_meta_strict_raises_on_syntax_error(tmp_path: Path) -> None:
    from shared.strategy_registry import load_strategy_meta_strict

    strategy_dir = tmp_path / "bad_syntax"
    strategy_dir.mkdir()
    (strategy_dir / "bad_syntax.py").write_text("def broken(:\n", encoding="utf-8")

    with pytest.raises(ValueError, match="invalid Python syntax"):
        load_strategy_meta_strict(strategy_dir / "bad_syntax.py", strategy_dir)


def test_load_strategy_meta_strict_raises_on_non_dict_literal(tmp_path: Path) -> None:
    from shared.strategy_registry import load_strategy_meta_strict

    strategy_dir = tmp_path / "list_meta"
    strategy_dir.mkdir()
    (strategy_dir / "list_meta.py").write_text(
        "STRATEGY_META = ['not', 'a', 'dict']\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="STRATEGY_META is not a dict"):
        load_strategy_meta_strict(strategy_dir / "list_meta.py", strategy_dir)


def test_load_strategy_meta_strict_returns_empty_for_missing_file(tmp_path: Path) -> None:
    """No file means no STRATEGY_META to drop; the engine import fails loudly."""
    from shared.strategy_registry import load_strategy_meta_strict

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir()

    assert load_strategy_meta_strict(
        strategies_dir / "missing.py", strategies_dir
    ) == {}


def test_load_strategy_meta_strict_raises_on_literal_eval_failure(tmp_path: Path) -> None:
    """``STRATEGY_META = object()`` is present but not a literal: strict must
    raise, not return ``{}`` and let the run proceed on overrides alone."""
    from shared.strategy_registry import load_strategy_meta_strict

    strategy_dir = tmp_path / "call_meta"
    strategy_dir.mkdir()
    (strategy_dir / "call_meta.py").write_text(
        "STRATEGY_META = object()\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="not a literal dict"):
        load_strategy_meta_strict(strategy_dir / "call_meta.py", strategy_dir)


def test_load_strategy_meta_strict_raises_on_augmented_assignment(tmp_path: Path) -> None:
    """``STRATEGY_META += ...`` cannot be resolved to a literal dict — even
    after a valid literal assignment, whose keys it would silently drop."""
    from shared.strategy_registry import load_strategy_meta_strict

    strategy_dir = tmp_path / "aug_meta"
    strategy_dir.mkdir()
    (strategy_dir / "aug_meta.py").write_text(
        "STRATEGY_META = {'a': 1}\nSTRATEGY_META += {'b': 2}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="augmented assignment"):
        load_strategy_meta_strict(strategy_dir / "aug_meta.py", strategy_dir)


def test_load_strategy_meta_strict_last_assignment_wins(tmp_path: Path) -> None:
    """A rebound STRATEGY_META resolves to the last literal, like the module."""
    from shared.strategy_registry import load_strategy_meta_strict

    strategy_dir = tmp_path / "rebind_meta"
    strategy_dir.mkdir()
    (strategy_dir / "rebind_meta.py").write_text(
        "STRATEGY_META = {'a': 1}\nSTRATEGY_META = {'b': 2}\n",
        encoding="utf-8",
    )

    assert load_strategy_meta_strict(
        strategy_dir / "rebind_meta.py", strategy_dir
    ) == {"b": 2}


def test_lenient_and_strict_meta_readers_agree_on_valid_sources(tmp_path: Path) -> None:
    """Both readers share ``_strategy_meta_statements``: on a resolvable
    literal they must return the same metadata, or listing-time and
    run-time parameter defaults would disagree."""
    from shared.strategy_registry import load_strategy_meta, load_strategy_meta_strict

    strategy_dir = tmp_path / "agree_meta"
    strategy_dir.mkdir()
    (strategy_dir / "agree_meta.py").write_text(
        "STRATEGY_META: dict = {'a': 1}\nSTRATEGY_META = {'b': 2}\n",
        encoding="utf-8",
    )
    path = strategy_dir / "agree_meta.py"

    assert load_strategy_meta(path, strategy_dir) == {"b": 2}
    assert load_strategy_meta_strict(path, strategy_dir) == {"b": 2}


def test_iter_strategy_files_skips_declared_aux_dirs(tmp_path: Path) -> None:
    """Every ``_STRATEGY_IGNORED_DIRS`` name must be excluded from
    discovery even when it holds a matching ``<dir>/<dir>.py`` pair
    (mutation survivor: ``is_ignored_strategy_dir_name`` always False)."""
    from shared.strategy_registry import (
        _STRATEGY_IGNORED_DIRS,
        iter_strategy_files,
    )

    for name in _STRATEGY_IGNORED_DIRS:
        aux = tmp_path / name
        aux.mkdir()
        (aux / f"{name}.py").write_text("X = 1\n", encoding="utf-8")

    assert iter_strategy_files(tmp_path) == []


def test_registry_load_registers_each_strategy_under_its_own_name(tmp_path: Path) -> None:
    """Survivor #13: two registry loads must register under distinct,
    path-derived module names and keep distinct ``sys.modules`` entries. A
    shared ``module_name = "strategy"`` would make the second load clobber
    the first."""
    from runner.approval_gate import load_strategy_module

    first_dir = tmp_path / "alpha_strategy"
    first_dir.mkdir()
    (first_dir / "alpha_strategy.py").write_text("VALUE = 'first'\n", encoding="utf-8")
    second_dir = tmp_path / "beta_strategy"
    second_dir.mkdir()
    (second_dir / "beta_strategy.py").write_text("VALUE = 'second'\n", encoding="utf-8")

    first = load_strategy_module(first_dir / "alpha_strategy.py", tmp_path)
    second = load_strategy_module(second_dir / "beta_strategy.py", tmp_path)

    assert first.__name__.startswith("strategy_alpha_strategy_")
    assert second.__name__.startswith("strategy_beta_strategy_")
    assert first.__name__ != second.__name__
    assert sys.modules[first.__name__] is first
    assert sys.modules[second.__name__] is second

    del sys.modules[first.__name__]
    del sys.modules[second.__name__]


def test_unchanged_strategies_are_parsed_once_and_an_edit_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lookup by name reads every strategy; only new source text is parsed.

    The edit keeps the file's size and modification time, so a cache that asked
    the file system instead of the text would answer with the old metadata.
    """
    path = tmp_path / "parse_once" / "parse_once.py"
    path.parent.mkdir()
    path.write_text(
        'STRATEGY_META = {"name": "Parse Once", "parameters": {"length": 10}}\n', encoding="utf-8"
    )
    # A cache with room for one strategy would parse both again on every lookup.
    other = tmp_path / "other_one" / "other_one.py"
    other.parent.mkdir()
    other.write_text('STRATEGY_META = {"name": "Other One"}\n', encoding="utf-8")
    before = path.stat()
    parsed: list[str] = []
    real_parse = strategy_registry.ast.parse
    monkeypatch.setattr(
        strategy_registry.ast,
        "parse",
        lambda source, *args, **kwargs: parsed.append(source)
        or real_parse(source, *args, **kwargs),
    )

    first = strategy_registry.find_strategy_entry("parse_once", tmp_path)
    assert first is not None
    # The caller owns what it gets, nested values included.
    first.meta["parameters"]["length"] = 99
    second = strategy_registry.find_strategy_entry("parse_once", tmp_path)
    assert second is not None
    assert second.meta["parameters"] == {"length": 10}
    assert len(parsed) == 2  # each of the two files once

    path.write_text(
        'STRATEGY_META = {"name": "Parse Once", "parameters": {"length": 20}}\n', encoding="utf-8"
    )
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    edited = strategy_registry.find_strategy_entry("parse_once", tmp_path)
    assert edited is not None
    assert edited.meta["parameters"] == {"length": 20}
