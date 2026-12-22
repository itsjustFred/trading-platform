"""The promotion gate refuses entries for code this process did not load (#736).

A promotion binds files on disk; the daemon executes what it imported. These
tests change and re-promote code under a "running" process and check that the
entry gate asks for a restart.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import sys
from pathlib import Path
from typing import Any

import pytest

import live_runner.daemon as daemon
from live_runner.internal_strategy_runner import InternalStrategyRunner
from live_runner.preflight import (
    LivePreflightAccountResult,
    _promotion_gate_errors,
)
from live_runner.promotion import (
    enforce_promotion_gate,
    strategy_target,
)
from runner.promotion_gate import StrategyNotPromotedError
from shared import loaded_code
from shared.strategy_registry import load_strategy_module
from tests.live_runner.test_entry_gate import (
    _entry_signal,
    _exit_signal,
    _leased_run,
    _seed_deployment,
)
from tests.test_promotion_gate import (
    STRATEGY_NAME,
    STRATEGY_SOURCE,
    promote_ramjet_bot,
    promote_strategy_file,
    ramjet_deployment,
    strategy_deployment,
    use_strategies_dir,
)

RESTART = "restart the daemon"


@pytest.fixture
def strategies_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return use_strategies_dir(tmp_path, monkeypatch)


def _strategy_path(strategies_dir: Path) -> Path:
    return strategies_dir / STRATEGY_NAME / f"{STRATEGY_NAME}.py"


def _change_and_repromote(strategies_dir: Path) -> Path:
    path = _strategy_path(strategies_dir)
    path.write_text(STRATEGY_SOURCE + "\nCHANGED = True\n", encoding="utf-8")
    promote_strategy_file(strategies_dir)
    return path


def _gate(**kwargs: Any) -> None:
    enforce_promotion_gate(strategy_deployment(), real_money=True, **kwargs)


def test_changed_and_repromoted_without_restart_is_refused(strategies_dir: Path) -> None:
    promote_strategy_file(strategies_dir)
    load_strategy_module(_strategy_path(strategies_dir), strategies_dir)
    _change_and_repromote(strategies_dir)

    with pytest.raises(StrategyNotPromotedError, match=RESTART):
        _gate()


def test_unchanged_loaded_code_passes(strategies_dir: Path) -> None:
    promote_strategy_file(strategies_dir)
    load_strategy_module(_strategy_path(strategies_dir), strategies_dir)

    _gate()


def test_never_loaded_code_passes(strategies_dir: Path) -> None:
    promote_strategy_file(strategies_dir)
    _change_and_repromote(strategies_dir)

    _gate()


def test_a_reloaded_strategy_passes(strategies_dir: Path) -> None:
    """The internal runner re-reads a changed strategy file: that code is current."""
    path = _strategy_path(strategies_dir)
    promote_strategy_file(strategies_dir)
    load_strategy_module(path, strategies_dir)
    _change_and_repromote(strategies_dir)
    load_strategy_module(path, strategies_dir)

    _gate()


def test_a_failed_reload_keeps_refusing(strategies_dir: Path) -> None:
    path = _strategy_path(strategies_dir)
    promote_strategy_file(strategies_dir)
    load_strategy_module(path, strategies_dir)
    path.write_text(STRATEGY_SOURCE + "\nraise RuntimeError('boom')\n", encoding="utf-8")
    promote_strategy_file(strategies_dir)
    with pytest.raises(RuntimeError, match="boom"):
        load_strategy_module(path, strategies_dir)

    with pytest.raises(StrategyNotPromotedError, match=RESTART):
        _gate()


def test_a_strategy_parameter_is_not_read_as_the_import_map(
    strategies_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a signal bot's target carries ``imported_modules_sha256``."""
    parameters = {"imported_modules_sha256": "off"}
    monkeypatch.setattr("tests.test_promotion_gate.DEFAULTS", parameters)
    _strategy_path(strategies_dir).write_text(
        STRATEGY_SOURCE.replace(
            "{'fast': 10, 'slow': 30, 'mode': 'trend'}", repr(parameters)
        ),
        encoding="utf-8",
    )
    promote_strategy_file(strategies_dir)

    _gate()


def test_a_caller_that_does_not_run_the_code_is_not_refused(strategies_dir: Path) -> None:
    promote_strategy_file(strategies_dir)
    load_strategy_module(_strategy_path(strategies_dir), strategies_dir)
    _change_and_repromote(strategies_dir)

    _gate(check_loaded_code=False)


def test_preflight_judges_the_files_and_not_its_own_imports(strategies_dir: Path) -> None:
    promote_strategy_file(strategies_dir)
    load_strategy_module(_strategy_path(strategies_dir), strategies_dir)
    _change_and_repromote(strategies_dir)
    deployment = strategy_deployment()
    account = LivePreflightAccountResult(
        account_id=deployment.account_id, broker="alpaca", ok=True, paper=False
    )

    assert _promotion_gate_errors([deployment], [account]) == []

    _strategy_path(strategies_dir).write_text("CHANGED = 2\n", encoding="utf-8")
    assert len(_promotion_gate_errors([deployment], [account])) == 1


def test_paper_accounts_skip_the_check(strategies_dir: Path) -> None:
    promote_strategy_file(strategies_dir)
    load_strategy_module(_strategy_path(strategies_dir), strategies_dir)
    _change_and_repromote(strategies_dir)

    enforce_promotion_gate(strategy_deployment(), real_money=False)


def test_the_viewer_does_not_refuse_because_of_its_own_imports(
    strategies_dir: Path,
) -> None:
    from viewer.live_control import promotion_gate_refusal

    promote_strategy_file(strategies_dir)
    load_strategy_module(_strategy_path(strategies_dir), strategies_dir)
    _change_and_repromote(strategies_dir)

    assert promotion_gate_refusal(strategy_deployment(), demo_flag=False) is None


def test_daemon_refuses_the_entry_and_submits_the_exit(
    strategies_dir: Path, isolated_db_sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, _engine, _data_dir = isolated_db_sandbox
    deployment = _seed_deployment(database, status="ACTIVE").model_copy(
        update={"strategy_name": STRATEGY_NAME}
    )
    promote_strategy_file(strategies_dir)
    load_strategy_module(_strategy_path(strategies_dir), strategies_dir)
    _change_and_repromote(strategies_dir)
    # The adapter double is demo; the gate is made to judge it as real money.
    monkeypatch.setattr(daemon, "is_real_money", lambda _flag: True)
    refusals: list[str] = []
    real_gate = daemon.enforce_promotion_gate

    def recording_gate(*args: Any, **kwargs: Any) -> None:
        try:
            real_gate(*args, **kwargs)
        except StrategyNotPromotedError as exc:
            refusals.append(str(exc))
            raise

    monkeypatch.setattr(daemon, "enforce_promotion_gate", recording_gate)

    exit_outcome, _events, exit_adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=_exit_signal(deployment),
        is_exit=True,
        patch_exit_ledger=True,
    )
    assert exit_outcome == "submitted"
    assert len(exit_adapter.submitted) == 1
    assert refusals == []

    entry_outcome, _events, entry_adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=_entry_signal(deployment),
        is_exit=False,
    )
    assert entry_outcome == "refused"
    assert entry_adapter.submitted == []
    assert len(refusals) == 1 and RESTART in refusals[0]


def test_runner_drops_a_bundle_older_than_what_the_process_loaded(
    strategies_dir: Path,
) -> None:
    """Two deployments, one file, unchanged mtime: neither may keep old code."""
    path = _strategy_path(strategies_dir)
    promote_strategy_file(strategies_dir)
    stamp = path.stat().st_mtime_ns
    runner = InternalStrategyRunner(submit_signal=None, load_target=strategy_target)
    first = strategy_deployment()
    second = strategy_deployment(id="33333333-3333-3333-3333-333333333333")
    stale = runner._bundle(first, "1h")
    assert stale is not None

    _change_and_repromote(strategies_dir)
    os.utime(path, ns=(stamp, stamp))
    assert runner._bundle(second, "1h") is not None

    assert runner._bundle(first, "1h") is not stale


# ── modules imported by the process (signal processors and their imports) ───


@pytest.fixture
def bot_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A throwaway repository holding the ramjet bot, importable and recorded."""
    import live_runner.promotion as live_promotion
    import signal_bots.registry as registry

    package = tmp_path / "bots736"
    (package / "ramjet").mkdir(parents=True)
    for init in (package, package / "ramjet"):
        (init / "__init__.py").write_text("", encoding="utf-8")
    (package / "ramjet" / "config.yaml").write_text("ram_jet: {}\n", encoding="utf-8")
    (package / "ramjet" / "processor.py").write_text(
        "from bots736 import helper\nLIMIT = helper.LIMIT\n", encoding="utf-8"
    )
    (package / "helper.py").write_text("LIMIT = 1\n", encoding="utf-8")
    monkeypatch.setattr(registry, "_ROOT", package)
    monkeypatch.setattr(live_promotion, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(loaded_code, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    loaded_code.install()
    yield package
    for name in [n for n in sys.modules if n.split(".")[0] == "bots736"]:
        del sys.modules[name]


def _repromote_helper(package: Path) -> None:
    (package / "helper.py").write_text("LIMIT = 2\n", encoding="utf-8")
    promote_ramjet_bot()


def test_changed_dependency_of_a_loaded_processor_is_refused(bot_repo: Path) -> None:
    promote_ramjet_bot()
    importlib.import_module("bots736.ramjet.processor")
    enforce_promotion_gate(ramjet_deployment(), real_money=True)
    _repromote_helper(bot_repo)

    with pytest.raises(StrategyNotPromotedError, match=RESTART):
        enforce_promotion_gate(ramjet_deployment(), real_money=True)


def test_dependency_not_imported_yet_passes(bot_repo: Path) -> None:
    importlib.import_module("bots736.ramjet")
    promote_ramjet_bot()
    _repromote_helper(bot_repo)

    enforce_promotion_gate(ramjet_deployment(), real_money=True)


def test_dependency_imported_lazily_after_the_change_passes(bot_repo: Path) -> None:
    importlib.import_module("bots736.ramjet")
    promote_ramjet_bot()
    _repromote_helper(bot_repo)
    importlib.import_module("bots736.ramjet.processor")

    enforce_promotion_gate(ramjet_deployment(), real_money=True)


def test_imported_module_without_a_record_is_refused(
    bot_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    promote_ramjet_bot()
    module = importlib.import_module("bots736.ramjet.processor")
    monkeypatch.delitem(loaded_code._LOADED, str(Path(module.__file__).resolve()))

    with pytest.raises(StrategyNotPromotedError, match=RESTART):
        enforce_promotion_gate(ramjet_deployment(), real_money=True)


def test_stale_pyc_is_not_what_gets_recorded(bot_repo: Path) -> None:
    import py_compile

    helper = bot_repo / "helper.py"
    stamp = helper.stat().st_mtime_ns
    py_compile.compile(str(helper), doraise=True)
    helper.write_text("LIMIT = 2\n", encoding="utf-8")
    os.utime(helper, ns=(stamp, stamp))

    assert importlib.import_module("bots736.helper").LIMIT == 2


def test_importing_live_runner_starts_the_recorder() -> None:
    import live_runner.promotion

    assert loaded_code.loaded_sha256(live_runner.promotion.__file__)


def _load_changing_strategy(tmp_path, monkeypatch, *, second_source: bytes):
    """Load a strategy whose file is rewritten right after its bytes were read."""
    from runner import approval_gate

    path = tmp_path / "changing.py"
    path.write_bytes(b"VALUE = 1\n")
    real_read = approval_gate.read_strategy_bytes

    def read_then_change(target):
        data = real_read(target)
        path.write_bytes(second_source)
        return data

    monkeypatch.setattr(approval_gate, "read_strategy_bytes", read_then_change)
    module = approval_gate.execute_strategy_module(path, "strategy", strategies_root=tmp_path)
    monkeypatch.setattr(approval_gate, "read_strategy_bytes", real_read)
    return path, module


def test_strategy_changed_during_its_load_counts_as_stale(tmp_path, monkeypatch):
    """The approved snapshot is what runs, so its hash is what is recorded."""
    path, module = _load_changing_strategy(tmp_path, monkeypatch, second_source=b"VALUE = 2\n")

    assert module.VALUE == 1
    assert loaded_code.loaded_sha256(path) == {hashlib.sha256(b"VALUE = 1\n").hexdigest()}
    on_disk = hashlib.sha256(path.read_bytes()).hexdigest()
    assert loaded_code.stale_files({path: on_disk}) == [path]


def test_failed_strategy_reload_keeps_the_recorded_hash(tmp_path):
    """A reload that raises leaves the old module running, and its record too."""
    from runner.approval_gate import execute_strategy_module

    path = tmp_path / "broken_later.py"
    path.write_bytes(b"VALUE = 1\n")
    execute_strategy_module(path, "strategy", strategies_root=tmp_path)
    recorded = loaded_code.loaded_sha256(path)

    path.write_bytes(b"raise RuntimeError('broken')\n")
    with pytest.raises(RuntimeError, match="broken"):
        execute_strategy_module(path, "strategy", strategies_root=tmp_path)

    assert loaded_code.loaded_sha256(path) == recorded
