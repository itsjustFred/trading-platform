"""G28 part 2: importing ``live_runner`` modules must not touch Sentry or disk.

Before this change ``import live_runner.daemon`` ran ``initialize_sentry`` and
every ``get_logger(...)`` call opened ``LOG_DIR/<service>.log`` eagerly, so a
bare import (or ``python -m live_runner.daemon --help`` before the daemon_cli
split) created log files and initialised Sentry. These tests pin the new
contract: import is side-effect free, ``--help`` exits cleanly, and the entry
points initialise explicitly in the same order as before.
"""

from __future__ import annotations

import ast
import asyncio
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]

_IMPORT_EVERYTHING = """
import importlib
import pkgutil

import sentry_sdk
import shared.sentry

# Record calls BEFORE importing live_runner: ``daemon`` does
# ``from shared.sentry import initialize_sentry`` at its own import time, so
# the wrapper must already be in place for an import-time call to be seen.
calls = []
_real_initialize_sentry = shared.sentry.initialize_sentry


def _record_initialize_sentry(*args, **kwargs):
    calls.append("initialize_sentry")
    return _real_initialize_sentry(*args, **kwargs)


shared.sentry.initialize_sentry = _record_initialize_sentry


def _record_sdk_init(*args, **kwargs):
    calls.append("sentry_sdk.init")


sentry_sdk.init = _record_sdk_init

import live_runner
import live_runner.signal_sources

names = ["live_runner." + m.name for m in pkgutil.iter_modules(live_runner.__path__)]
names += [
    "live_runner.signal_sources." + m.name
    for m in pkgutil.iter_modules(live_runner.signal_sources.__path__)
]
for name in names:
    importlib.import_module(name)

assert not calls, f"Sentry was initialized at import time: {calls}"
assert not shared.sentry._INITIALIZED, "Sentry was initialized at import time"
print(f"imported {len(names)} live_runner modules")
"""


def _sandbox_env(tmp_path: Path) -> dict[str, str]:
    sandbox = tmp_path / "import-sandbox"
    return sandboxed_env(
        DATA_DIR=str(sandbox / "data"),
        LOG_DIR=str(sandbox / "logs"),
        HOME=str(sandbox / "home"),
    )


def _sandbox(tmp_path: Path) -> Path:
    return tmp_path / "import-sandbox"


def _created_files(sandbox: Path) -> list[Path]:
    return sorted(p for p in sandbox.rglob("*") if p.is_file()) if sandbox.exists() else []


def test_importing_every_live_runner_module_is_side_effect_free(tmp_path: Path) -> None:
    """No live_runner module may create files or initialise Sentry at import."""
    env = _sandbox_env(tmp_path)
    sandbox = _sandbox(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_EVERYTHING],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert "imported" in result.stdout
    assert _created_files(sandbox) == [], f"import created files: {_created_files(sandbox)}"


_HELP_NO_SENTRY = """
import sentry_sdk
import shared.sentry

calls = []
shared.sentry.initialize_sentry = lambda *a, **k: calls.append("initialize_sentry")
sentry_sdk.init = lambda *a, **k: calls.append("sentry_sdk.init")

from live_runner import daemon_cli

try:
    daemon_cli.main(["--help"])
except SystemExit as exc:
    assert exc.code == 0, exc.code

assert not calls, f"Sentry was initialized on --help: {calls}"
assert not shared.sentry._INITIALIZED, "Sentry was initialized on --help"
print("help-clean")
"""


def test_daemon_help_exits_without_touching_disk_or_sentry(tmp_path: Path) -> None:
    """``python -m live_runner.daemon --help`` prints usage, exits 0, and never
    calls ``initialize_sentry``/``sentry_sdk.init`` (the recorders are
    installed before ``daemon_cli`` runs, so an import-time init would be
    seen even though the flag path never imports ``daemon``)."""
    env = _sandbox_env(tmp_path)
    sandbox = _sandbox(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", _HELP_NO_SENTRY],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "usage" in result.stdout.lower()
    assert "help-clean" in result.stdout
    assert _created_files(sandbox) == []


def test_initialize_runtime_initializes_sentry_for_the_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import live_runner.daemon as daemon

    calls: list[str] = []
    monkeypatch.setattr(daemon, "initialize_sentry", lambda service: calls.append(service) or True)
    monkeypatch.setattr(daemon, "ensure_log_dir", lambda: calls.append("log-dir"))

    daemon.initialize_runtime()
    daemon.initialize_runtime()

    assert calls == ["log-dir", "live-runner", "log-dir", "live-runner"]


def test_run_daemon_initializes_runtime_before_the_locked_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The init sequence is pinned: ``initialize_runtime`` runs before the
    alert sink, the single-instance lock and ``_run_daemon_locked`` - the same
    order the old import-time ``initialize_sentry`` guaranteed."""
    import live_runner.daemon as daemon

    order: list[str] = []
    monkeypatch.setattr(daemon, "initialize_runtime", lambda: order.append("init"))
    monkeypatch.setattr(daemon, "install_alert_sink", lambda: order.append("alerts"))
    monkeypatch.setattr(daemon, "close_alert_sink", lambda **_kwargs: order.append("close"))
    monkeypatch.setattr(daemon, "daemon_lock_path", lambda: tmp_path / "daemon.lock")

    async def fake_locked(**_kwargs: object) -> int:
        order.append("locked")
        return daemon.EXIT_OK

    monkeypatch.setattr(daemon, "_run_daemon_locked", fake_locked)

    exit_code = asyncio.run(
        daemon.run_daemon(accounts_env=tmp_path / "accounts.env", install_signal_handlers=False)
    )

    assert exit_code == daemon.EXIT_OK
    assert order == ["init", "alerts", "locked", "close"]


def test_main_runs_runtime_init_before_the_daemon_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``daemon.main()`` - the CLI path - runs ``initialize_runtime`` (whose
    own order is pinned by
    ``test_initialize_runtime_initializes_sentry_for_the_daemon``:
    ``ensure_log_dir`` then ``initialize_sentry("live-runner")``) before the
    event loop, ``run_daemon`` and the bounded close, and reports the exit
    code through ``_leave_the_process``."""
    import live_runner.daemon as daemon

    order: list[str] = []
    monkeypatch.setattr(daemon, "ensure_log_dir", lambda: order.append("log-dir"))
    monkeypatch.setattr(
        daemon, "initialize_sentry", lambda service: order.append(service) or True
    )

    async def fake_run_daemon() -> int:
        order.append("run_daemon")
        return daemon.EXIT_OK

    async def fake_close(_timeout: float) -> bool:
        order.append("close-loop")
        return True

    monkeypatch.setattr(daemon, "run_daemon", fake_run_daemon)
    monkeypatch.setattr(daemon, "close_the_loop_bounded", fake_close)
    monkeypatch.setattr(
        daemon, "_leave_the_process", lambda code: order.append(f"exit:{code}")
    )

    daemon.main()

    assert order == [
        "log-dir",
        "live-runner",
        "run_daemon",
        "close-loop",
        f"exit:{daemon.EXIT_OK}",
    ]


def test_initialize_runtime_creates_a_missing_log_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real ``ensure_log_dir`` half of ``initialize_runtime``: a fresh
    ``LOG_DIR`` (with missing parents) is created at the runtime boundary."""
    import live_runner.daemon as daemon
    import shared.logging as shared_logging

    monkeypatch.setattr(daemon, "initialize_sentry", lambda *a, **k: None)
    log_dir = tmp_path / "a" / "b" / "logs"
    monkeypatch.setattr(shared_logging, "LOG_DIR", log_dir)

    daemon.initialize_runtime()

    assert log_dir.is_dir()


def test_initialize_runtime_raises_on_a_bad_log_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fail-fast contract: ``LOG_DIR`` pointing at a regular file raises at
    ``initialize_runtime`` - startup - rather than silently dropping records
    at first emit."""
    import live_runner.daemon as daemon
    import shared.logging as shared_logging

    monkeypatch.setattr(daemon, "initialize_sentry", lambda *a, **k: None)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(shared_logging, "LOG_DIR", blocker)

    with pytest.raises(OSError):
        daemon.initialize_runtime()


def test_warn_if_runtime_not_initialized_warns_once_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An embedder driving the order path without ``initialize_runtime()``
    gets exactly one stderr note per process."""
    import live_runner.daemon as daemon

    monkeypatch.setattr(daemon, "_runtime_initialized", False)
    monkeypatch.setattr(daemon, "_runtime_init_warned", False)

    daemon._warn_if_runtime_not_initialized()
    daemon._warn_if_runtime_not_initialized()

    assert capsys.readouterr().err.count("initialize_runtime() was not called") == 1


def test_warn_if_runtime_not_initialized_is_quiet_once_initialized(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import live_runner.daemon as daemon

    monkeypatch.setattr(daemon, "_runtime_initialized", True)
    monkeypatch.setattr(daemon, "_runtime_init_warned", False)

    daemon._warn_if_runtime_not_initialized()

    assert "initialize_runtime() was not called" not in capsys.readouterr().err


def test_warn_if_runtime_not_initialized_survives_a_dead_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The order path must never raise from the warning itself: a broken
    ``sys.stderr`` (closed pipe, ``None`` under daemonization) is suppressed."""
    import live_runner.daemon as daemon

    monkeypatch.setattr(daemon, "_runtime_initialized", False)
    monkeypatch.setattr(daemon, "_runtime_init_warned", False)

    class _DeadStderr:
        def write(self, _text: str) -> int:
            raise OSError("broken pipe")

    monkeypatch.setattr(sys, "stderr", _DeadStderr())
    daemon._warn_if_runtime_not_initialized()
    assert daemon._runtime_init_warned is True

    monkeypatch.setattr(daemon, "_runtime_init_warned", False)
    monkeypatch.setattr(sys, "stderr", None)
    daemon._warn_if_runtime_not_initialized()  # must not raise either


def test_initialize_runtime_marks_the_runtime_initialized(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``initialize_runtime`` must set ``_runtime_initialized`` so the
    order-path warning stays quiet after a real init."""
    import live_runner.daemon as daemon
    import shared.logging as shared_logging

    monkeypatch.setattr(daemon, "initialize_sentry", lambda *a, **k: None)
    monkeypatch.setattr(shared_logging, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(daemon, "_runtime_initialized", False)
    monkeypatch.setattr(daemon, "_runtime_init_warned", False)

    daemon.initialize_runtime()

    assert daemon._runtime_initialized is True
    daemon._warn_if_runtime_not_initialized()
    assert "initialize_runtime() was not called" not in capsys.readouterr().err


def test_ensure_log_dir_raises_on_an_unwritable_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``mkdir(exist_ok=True)`` passes on an existing-but-unwritable
    directory; the writability probe must propagate its ``OSError`` so the
    fail-fast contract covers read-only mounts and wrong owners too."""
    import shared.logging as shared_logging

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_dir.chmod(0o555)
    monkeypatch.setattr(shared_logging, "LOG_DIR", log_dir)
    try:
        with pytest.raises(OSError):
            shared_logging.ensure_log_dir()
    finally:
        log_dir.chmod(0o755)


def test_an_exit_survives_a_broken_log_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The order path never runs ``initialize_runtime``: an exit-only close
    through ``prepare_order_with_risk`` with ``LOG_DIR`` pointing at a file
    still sizes and returns its prepared order. On the pre-fix head the
    per-order ``initialize_runtime`` call raised ``FileExistsError`` here and
    the exit was never sent."""
    import live_runner.daemon as daemon
    from shared.models import LiveDeploymentConfig, LiveSignal

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    import shared.logging as shared_logging

    monkeypatch.setattr(shared_logging, "LOG_DIR", blocker)
    # Patching ``LOG_DIR`` alone is not enough: ``daemon``'s module-level
    # ``logger`` (and every other already-imported module logger) holds a
    # handler whose ``baseFilename`` was baked at import. Sabotage every
    # existing file handler so the order path's records genuinely hit the
    # failing open - otherwise the test passes vacuously.
    sabotaged = []
    for existing in shared_logging._loggers.values():  # noqa: SLF001
        for handler in existing.handlers:
            if isinstance(handler, shared_logging._LazyRotatingFileHandler):  # noqa: SLF001
                monkeypatch.setattr(handler, "baseFilename", str(blocker / "dead.log"))
                monkeypatch.setattr(handler, "stream", None)
                sabotaged.append(handler)
    assert sabotaged, "no file handlers to sabotage - test would be vacuous"
    # Prove the sabotage engages before the order path runs: a record through
    # the daemon's own logger must hit the failing open. (The happy-path order
    # flow itself emits nothing, so this probe is what makes the broken
    # LOG_DIR real for the test.)
    daemon.logger.info("probe")
    assert any(
        handler._open_failed or handler._dropped for handler in sabotaged  # noqa: SLF001
    )

    deployment = LiveDeploymentConfig(
        strategy_name="demo",
        account_id="acc-1",
        symbols=["EURUSD"],
        timeframe="1h",
        status="ACTIVE",
        signal_source="internal",
        signal_config={},
        settings={"max_risk_per_trade": 0.01, "max_total_exposure": 0.05},
    )
    deployment_id = str(deployment.id)

    class _Adapter:
        async def get_positions(self):
            return [{"symbol": "EURUSD", "qty": -0.5}]

    monkeypatch.setattr(
        daemon,
        "get_account_net_filled_qty_by_deployment",
        lambda _account_id, _symbol: {deployment_id: -0.5},
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_exit_orders",
        lambda _deployment_id, _symbol: [],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_account_unfilled_exit_orders",
        lambda _account_id, _symbol, **_kwargs: [],
        raising=False,
    )
    signal = LiveSignal(
        deployment_id=deployment_id,
        symbol="EURUSD",
        action="sell",
        theoretical_price=1.1,
        timestamp=datetime.now(timezone.utc),
        metadata={"exit_only": True},
    )

    prepared, qty = asyncio.run(
        daemon.prepare_order_with_risk(_Adapter(), deployment, signal)
    )

    assert prepared.action == "buy"
    assert qty == pytest.approx(0.5)


def test_get_logger_creates_its_file_on_first_record_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The mechanism behind the import-time fix: ``get_logger`` attaches a
    deferred file handler, so no ``LOG_DIR`` or ``.log`` exists until a record
    is actually emitted."""
    import shared.logging as shared_logging

    log_dir = tmp_path / "logs"
    monkeypatch.setattr(shared_logging, "LOG_DIR", log_dir)
    monkeypatch.setattr(shared_logging, "_loggers", {})

    logger = shared_logging.get_logger("lazy-probe")
    assert not log_dir.exists()

    logger.info("first record")
    assert (log_dir / "lazy-probe.log").is_file()


def test_get_logger_creates_nested_log_dirs_on_first_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``LOG_DIR`` may point at a path whose parents do not exist yet; the
    first record must create the whole chain, not just the leaf."""
    import shared.logging as shared_logging

    log_dir = tmp_path / "a" / "b" / "logs"
    monkeypatch.setattr(shared_logging, "LOG_DIR", log_dir)
    monkeypatch.setattr(shared_logging, "_loggers", {})

    logger = shared_logging.get_logger("nested-probe")
    assert not log_dir.exists()

    logger.info("first record")
    assert (log_dir / "nested-probe.log").is_file()


def test_get_logger_survives_an_uncreatable_log_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``LOG_DIR`` that is a file (or unwritable) must not recurse or crash:
    the open failure is reported once on stderr, records inside the cool-down
    window are dropped without retrying, and the console handler keeps
    emitting."""
    import shared.logging as shared_logging

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(shared_logging, "LOG_DIR", blocker)
    monkeypatch.setattr(shared_logging, "_loggers", {})

    logger = shared_logging.get_logger("lazy-probe-bad")
    logger.info("first record")
    logger.info("second record")

    captured = capsys.readouterr()
    err = captured.err
    assert err.count("cannot open log file") == 1
    assert "RecursionError" not in err
    # ``emit`` opens the stream itself, so the failure produces the once-only
    # stderr warning and no ``handleError`` traceback at all.
    assert "Traceback" not in err
    # The file handler gives up for the cool-down window, but the console
    # StreamHandler is unaffected: both records still reach stdout, which is
    # the operator-visible fallback.
    assert captured.out.count("lazy-probe-bad") == 2


def test_lazy_handler_retries_the_open_after_the_cooldown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A transient ``LOG_DIR`` failure recovers: once the cool-down window
    passes the next record retries ``_open`` (and warns again if it fails)."""
    import shared.logging as shared_logging

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(shared_logging, "LOG_DIR", blocker)
    monkeypatch.setattr(shared_logging, "_loggers", {})

    now = [0.0]
    monkeypatch.setattr(shared_logging, "_monotonic_clock", lambda: now[0])

    logger = shared_logging.get_logger("lazy-probe-retry")

    logger.info("first record")
    # Simulate the cool-down window having elapsed.
    now[0] += 61
    logger.info("second record")

    err = capsys.readouterr().err
    # Each record retried the open and produced its own once-per-window warning.
    assert err.count("cannot open log file") == 2


def test_initialize_runtime_only_calls_known_idempotent_helpers() -> None:
    """Pins the cheap-and-idempotent contract: ``initialize_runtime`` sits on
    the ``main``/``run_daemon`` startup path only, so its body must remain
    bare calls to the whitelisted helpers - anything more belongs in
    ``run_daemon``/``main``."""
    import ast

    import live_runner.daemon as daemon

    tree = ast.parse(Path(daemon.__file__).read_text(encoding="utf-8"))
    fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "initialize_runtime"
    )
    # The body must be exactly the docstring plus bare call statements to the
    # whitelisted helpers, in order: a ``try/except`` around a call would keep
    # a naive call count unchanged while swallowing init failures
    # process-wide, and a set comparison would miss a duplicated call. The
    # sequence order is intentional and must not be reordered: fail-fast
    # ``ensure_log_dir`` first, then Sentry, then mark initialized last so a
    # mid-init failure never leaves the flag set.
    stmts = fn.body[1:]
    assert stmts
    called = []
    for stmt in stmts:
        assert isinstance(stmt, ast.Expr)
        assert isinstance(stmt.value, ast.Call)
        assert isinstance(stmt.value.func, ast.Name)
        called.append(stmt.value.func.id)
    assert called == ["ensure_log_dir", "initialize_sentry", "_mark_runtime_initialized"]


def test_every_runtime_entry_point_calls_initialize_runtime() -> None:
    """Pins the init contract: ``main`` and ``run_daemon`` MUST call
    ``initialize_runtime``, and the order-path functions must NOT - neither
    the wrapper nor the bare ``initialize_sentry``/``ensure_log_dir`` helpers
    inlined - a logging/Sentry failure there could refuse an exit that should
    flatten a position (bundle-13 blocker: per-order init let a bad
    ``LOG_DIR`` block order submission)."""
    import ast

    import live_runner.daemon as daemon

    tree = ast.parse(Path(daemon.__file__).read_text(encoding="utf-8"))

    def is_init_call(node: ast.AST, names: set[str]) -> bool:
        # Match both ``ensure_log_dir()`` and attribute forms like
        # ``logging.ensure_log_dir()``/``self.initialize_runtime()`` so an
        # init call cannot escape the pin by qualifying or aliasing the
        # receiver. (A ``from x import y as z`` alias remains invisible to a
        # name scan - documented limitation.)
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in names
        return isinstance(func, ast.Attribute) and func.attr in names

    def calls_any(fn_name: str, names: set[str]) -> bool:
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == fn_name
        )
        return any(is_init_call(node, names) for node in ast.walk(fn))

    for entry_point in ("main", "run_daemon"):
        assert calls_any(entry_point, {"initialize_runtime"}), entry_point
    # Every function that can place, size or flatten an order - not just the
    # three obvious names - must stay free of runtime init. ``ast.walk``
    # finds each def by name anywhere in the module.
    for order_path in (
        "prepare_order_with_risk",
        "submit_order_with_risk",
        "prepare_exit_intent_order",
        "size_live_signal_for_submission",
        "_submit_internal_strategy_signal",
        "_prepare_claim_and_submit_signal",
        "_prepare_claim_and_submit_signal_locked",
        "_claim_and_submit_prepared_signal",
    ):
        # The order path must not run runtime init - neither through the
        # ``initialize_runtime`` wrapper nor inlined as the bare helpers, so a
        # bad LOG_DIR/Sentry config can never refuse an exit that should
        # flatten a position (bundle-13 blocker).
        assert not calls_any(
            order_path,
            {"initialize_runtime", "initialize_sentry", "ensure_log_dir"},
        ), order_path

    # Exact-set pin: ``initialize_runtime`` is the ONLY function allowed to
    # call the bare helpers, and only ``main``/``run_daemon`` may call
    # ``initialize_runtime``. A new entry point or a refactor that inlines
    # init under a different name fails here instead of slipping blocking
    # I/O onto the order path.
    init_helpers = {"initialize_runtime", "initialize_sentry", "ensure_log_dir"}
    # ``ast.walk`` over each top-level function body also descends into
    # nested defs, so a helper nested inside any function is attributed to
    # that function's name and still lands in ``callers``.
    callers = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(is_init_call(sub, init_helpers) for sub in ast.walk(node))
    }
    assert callers == {"initialize_runtime", "main", "run_daemon"}

    # Alias/import-rename guard: the name scan above only sees the literal
    # names, so ``from shared.logging import ensure_log_dir as edl`` or
    # ``init_rt = initialize_runtime`` would smuggle an init call past every
    # check. Forbid both spellings for the init helpers.
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in {"ensure_log_dir", "initialize_sentry", "initialize_runtime"}:
                    assert alias.asname is None, (
                        f"{node.module}.{alias.name} must not be import-aliased"
                    )
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            if (
                isinstance(value, ast.Name)
                and value.id in init_helpers
            ):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    assert not (
                        isinstance(target, ast.Name) and target.id != value.id
                    ), f"{value.id} must not be rebound to another name"


def _named_call_lines(tree: ast.AST, func_name: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == func_name
    ]


def _has_named_call(tree: ast.AST, func_name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == func_name
        for node in ast.walk(tree)
    )


def _top_level_named_calls(tree: ast.Module, func_name: str) -> list[int]:
    return [
        stmt.value.lineno
        for stmt in tree.body
        if isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
        and stmt.value.func.id == func_name
    ]


def test_service_entry_points_restore_import_time_log_dir_fail_fast() -> None:
    """Every service entry point that builds module-level loggers keeps the
    bad-``LOG_DIR`` fail-fast, but inside its startup path - never at module
    level, so importing the module (``--help``, test collection, uvicorn's
    app import) cannot crash on a misconfigured host. ``runner`` and
    ``viewer`` still initialize Sentry at import (pre-existing, outside G28's
    ``live_runner`` scope); the runtime ``ensure_log_dir()`` runs inside
    ``main()``/``lifespan``/the ``__main__`` block instead."""

    moved = {
        "runner/cli.py": "main",
        "runner/backtest_matrix.py": "main",
        "runner/backtest_grid.py": "main",
        "viewer/main.py": "lifespan",
        "scripts/live_kill_switch.py": "main",
        "scripts/live_loss_breaker.py": "main",
        "scripts/overnight_strategy_discovery.py": "__main__",
        "scripts/signal_archive_market_features.py": "main",
        "scripts/repair_ctrader_close_attribution.py": "main",
        "scripts/run_risk_parity_backtest.py": "main",
        "scripts/dedupe_executions.py": "main",
    }
    for rel, where in moved.items():
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert not _top_level_named_calls(tree, "ensure_log_dir"), (
            f"{rel}: ensure_log_dir must not run at import time"
        )
        assert _has_named_call(tree, "ensure_log_dir"), (
            f"{rel}: lost its bad-LOG_DIR fail-fast entirely"
        )
        if where == "main":
            fn = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "main"
            )
            assert _named_call_lines(fn, "ensure_log_dir"), f"{rel}.main"
        elif where == "lifespan":
            fn = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "lifespan"
            )
            assert _named_call_lines(fn, "ensure_log_dir"), f"{rel}.lifespan"
        else:  # __main__ block: the call must sit inside a module-level If
            assert any(
                isinstance(node, ast.If)
                and any(
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "ensure_log_dir"
                    for sub in ast.walk(node)
                )
                for node in tree.body
            ), f"{rel} __main__ block"

    # ``runner`` and ``viewer`` used to initialize Sentry at import; the calls
    # now live inside ``main()``/``lifespan`` like the daemon's, so importing
    # either module (tests, ``--help``, uvicorn's app import) has no side
    # effects. Pin both the absence at module level and the presence inside.
    for rel, where in (("runner/cli.py", "main"), ("viewer/main.py", "lifespan")):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert not _top_level_named_calls(tree, "initialize_sentry"), rel
        assert _has_named_call(tree, "initialize_sentry"), rel
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == where
        )
        assert _named_call_lines(fn, "initialize_sentry"), f"{rel}.{where}"

    # ``live_runner.preflight`` is both a library module and a ``__main__``
    # CLI: its ``ensure_log_dir()`` must stay inside ``main()`` (after
    # ``parse_args``) so importing the module keeps the G28 no-side-effects
    # contract while the CLI still fails fast on a bad ``LOG_DIR``.
    tree = ast.parse((REPO_ROOT / "live_runner/preflight.py").read_text(encoding="utf-8"))
    main_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "main"
    )
    assert _named_call_lines(main_fn, "ensure_log_dir"), "preflight.main"
    # And it must NOT be a module-level call (that would be an import side effect).
    top_level_ensure = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
        and stmt.value.func.id == "ensure_log_dir"
    ]
    assert not top_level_ensure, "preflight module level"


def test_scheduler_start_fails_fast_on_bad_log_dir_before_starting() -> None:
    """``ServiceScheduler.start`` is the standalone-embedder boundary: pin
    ``ensure_log_dir()`` ahead of ``self._scheduler.start()`` so a bad
    ``LOG_DIR`` fails before the scheduler runs."""

    tree = ast.parse((REPO_ROOT / "scheduler/scheduler.py").read_text(encoding="utf-8"))
    cls = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "ServiceScheduler"
    )
    start_fn = next(
        node
        for node in cls.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "start"
    )
    ensure_lines = _named_call_lines(start_fn, "ensure_log_dir")
    scheduler_start_lines = [
        node.lineno
        for node in ast.walk(start_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "start"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "_scheduler"
    ]
    assert ensure_lines
    assert scheduler_start_lines
    assert max(ensure_lines) < min(scheduler_start_lines)


def test_live_smoke_order_worker_initializes_runtime_first() -> None:
    """The cTrader e2e worker calls ``submit_order_with_risk`` without
    ``main``/``run_daemon``; pin ``initialize_runtime()`` ahead of the order
    chokepoint so the worker cannot submit before Sentry/log init."""

    tree = ast.parse((REPO_ROOT / "scripts/live_smoke.py").read_text(encoding="utf-8"))
    worker = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_ctrader_strategy_e2e_worker"
    )
    init_lines = _named_call_lines(worker, "initialize_runtime")
    order_lines = _named_call_lines(worker, "submit_order_with_risk")
    assert init_lines
    assert order_lines
    assert max(init_lines) < min(order_lines)


def test_lazy_handler_rates_write_failures_instead_of_tracebacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A write failure on an already-open stream (disk full mid-run) reaches
    ``handleError``; it must get the same once-per-window stderr warning and
    drop accounting as ``_open`` failures, not a traceback per record."""
    import shared.logging as shared_logging

    monkeypatch.setattr(shared_logging, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(shared_logging, "_loggers", {})

    now = [0.0]
    monkeypatch.setattr(shared_logging, "_monotonic_clock", lambda: now[0])

    logger = shared_logging.get_logger("lazy-probe-writefail")
    logger.info("opens the file")

    handler = next(
        h
        for h in logger.handlers
        if isinstance(h, shared_logging._LazyRotatingFileHandler)  # noqa: SLF001
    )

    class _FailingStream:
        def write(self, _msg: str) -> int:
            raise OSError("disk full")

        def flush(self) -> None:
            pass

        def tell(self) -> int:
            return 0

    handler.stream = _FailingStream()  # type: ignore[assignment]

    logger.info("record one")
    # The warn path drops the dead stream so the next emit re-opens; sabotage
    # again to keep the write failure alive for the rate-limit assertions.
    assert handler.stream is None
    handler.stream = _FailingStream()  # type: ignore[assignment]
    logger.info("record two")
    err = capsys.readouterr().err
    assert err.count("cannot write log file") == 1
    assert "Traceback" not in err

    now[0] += 61
    handler.stream = _FailingStream()  # type: ignore[assignment]
    logger.info("record three")
    err = capsys.readouterr().err
    assert err.count("cannot write log file") == 1
    assert "Traceback" not in err

    # Self-heal: the second warning dropped the dead stream again, so the
    # next emit re-opened the real file and wrote - no third warning.
    logger.info("record four")
    err = capsys.readouterr().err
    assert "cannot write log file" not in err
    assert handler.stream is not None
    assert not isinstance(handler.stream, _FailingStream)


def test_lazy_handler_forces_delayed_open(tmp_path: Path) -> None:
    """``delay`` is forced inside ``__init__`` so no caller can restore the
    import-time file open this class removes; pin the attribute itself, not
    just the call site."""
    import shared.logging as shared_logging

    handler = shared_logging._LazyRotatingFileHandler(  # noqa: SLF001
        tmp_path / "probe.log"
    )
    assert handler.delay is True


def test_lazy_handler_open_retry_cooldown_is_bounded() -> None:
    """Pins the cool-down policy: without it every record on a dead
    ``LOG_DIR`` retries ``_open`` and warns, flooding stderr."""
    import shared.logging as shared_logging

    cooldown = shared_logging._LazyRotatingFileHandler._FAILURE_RETRY_COOLDOWN_SECONDS  # noqa: SLF001
    assert cooldown == 60.0


def test_lazy_handler_cooldown_window_is_clamped_to_one_second(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A zero/negative cool-down must not degrade into retry-and-warn on
    every record: the effective window is clamped to at least one second."""
    import shared.logging as shared_logging

    log_dir = tmp_path / "logs"
    log_dir.write_text("x", encoding="utf-8")  # a file where the dir should be
    monkeypatch.setattr(shared_logging, "LOG_DIR", log_dir)
    monkeypatch.setattr(shared_logging, "_loggers", {})
    monkeypatch.setattr(
        shared_logging._LazyRotatingFileHandler,  # noqa: SLF001
        "_FAILURE_RETRY_COOLDOWN_SECONDS",
        0.0,
    )

    now = [0.0]
    monkeypatch.setattr(shared_logging, "_monotonic_clock", lambda: now[0])

    logger = shared_logging.get_logger("lazy-probe-clamp")
    logger.info("first record")  # open fails: warns once
    capsys.readouterr()

    now[0] += 0.5  # inside the clamped 1s window
    logger.info("second record")  # still dropped: no retry, no second warning
    assert "cannot open log file" not in capsys.readouterr().err


def test_lazy_handler_reports_recovery_and_dropped_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """When ``LOG_DIR`` becomes writable again, the retried ``_open`` succeeds
    and warns once with the number of records dropped during the outage."""
    import shared.logging as shared_logging

    log_dir = tmp_path / "logs"
    log_dir.write_text("x", encoding="utf-8")  # a file where the dir should be
    monkeypatch.setattr(shared_logging, "LOG_DIR", log_dir)
    monkeypatch.setattr(shared_logging, "_loggers", {})

    now = [0.0]
    monkeypatch.setattr(shared_logging, "_monotonic_clock", lambda: now[0])

    logger = shared_logging.get_logger("lazy-probe-recover")
    logger.info("first record")  # open fails: log_dir is a file

    log_dir.unlink()
    log_dir.mkdir()
    now[0] += 61
    logger.info("second record")  # cool-down elapsed: retries and succeeds

    captured = capsys.readouterr()
    assert (log_dir / "lazy-probe-recover.log").is_file()
    assert "recovered" in captured.err
    assert "1 records were dropped" in captured.err


def test_lazy_handler_warns_again_on_a_second_outage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """After a recovery report consumes the once-flag, a NEW outage must warn
    on its first window again - otherwise the first cool-down of every outage
    after the first drops records silently."""
    import shutil

    import shared.logging as shared_logging

    log_dir = tmp_path / "logs"
    log_dir.write_text("x", encoding="utf-8")  # a file where the dir should be
    monkeypatch.setattr(shared_logging, "LOG_DIR", log_dir)
    monkeypatch.setattr(shared_logging, "_loggers", {})

    now = [0.0]
    monkeypatch.setattr(shared_logging, "_monotonic_clock", lambda: now[0])

    logger = shared_logging.get_logger("lazy-probe-second-outage")
    logger.info("first record")  # open fails: log_dir is a file -> warning 1

    log_dir.unlink()
    log_dir.mkdir()
    now[0] += 61
    logger.info("second record")  # cool-down elapsed: recovers, reports drops

    # Break it again: remove the dir, put a file back, and force the handler
    # to re-open (a live stream would keep writing to the unlinked file).
    shutil.rmtree(log_dir)
    log_dir.write_text("x", encoding="utf-8")
    for handler in logger.handlers:
        if isinstance(handler, shared_logging._LazyRotatingFileHandler):
            handler.stream = None
    now[0] += 61
    logger.info("third record")  # second outage -> warning 2

    err = capsys.readouterr().err
    assert err.count("cannot open log file") == 2
    assert err.count("recovered") == 1
