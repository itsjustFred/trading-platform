"""G28 part 2: importing ``live_runner`` modules must not touch Sentry or disk.

Before this change ``import live_runner.daemon`` ran ``initialize_sentry`` and
every ``get_logger(...)`` call opened ``LOG_DIR/<service>.log`` eagerly, so a
bare import (or ``python -m live_runner.daemon --help`` before the daemon_cli
split) created log files and initialised Sentry. These tests pin the new
contract: import is side-effect free, ``--help`` exits cleanly, and the entry
points initialise explicitly in the same order as before.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]

_IMPORT_EVERYTHING = """
import importlib
import pkgutil

import live_runner
import live_runner.signal_sources
import shared.sentry

names = ["live_runner." + m.name for m in pkgutil.iter_modules(live_runner.__path__)]
names += [
    "live_runner.signal_sources." + m.name
    for m in pkgutil.iter_modules(live_runner.signal_sources.__path__)
]
for name in names:
    importlib.import_module(name)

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


def test_daemon_help_exits_without_touching_disk_or_sentry(tmp_path: Path) -> None:
    """``python -m live_runner.daemon --help`` prints usage and exits 0."""
    env = _sandbox_env(tmp_path)
    sandbox = _sandbox(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "live_runner.daemon", "--help"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "usage" in result.stdout.lower()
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
    per-order paths, so its body must remain bare calls to the whitelisted
    helpers - anything more belongs in ``run_daemon``/``main``."""
    import ast

    import live_runner.daemon as daemon

    tree = ast.parse(Path(daemon.__file__).read_text(encoding="utf-8"))
    fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "initialize_runtime"
    )
    # The body must be exactly the docstring plus bare call statements to the
    # whitelisted helpers: a ``try/except`` around a call would keep a naive
    # call count unchanged while swallowing init failures process-wide.
    allowed = {"initialize_sentry", "ensure_log_dir"}
    stmts = fn.body[1:]
    assert stmts
    called = set()
    for stmt in stmts:
        assert isinstance(stmt, ast.Expr)
        assert isinstance(stmt.value, ast.Call)
        assert isinstance(stmt.value.func, ast.Name)
        called.add(stmt.value.func.id)
    assert called == allowed


def test_every_runtime_entry_point_calls_initialize_runtime() -> None:
    """Pins the init contract on every Sentry-dependent entry point: dropping
    the call from an order path would silently lose error reporting for
    embedders that skip ``main``/``run_daemon``."""
    import ast

    import live_runner.daemon as daemon

    tree = ast.parse(Path(daemon.__file__).read_text(encoding="utf-8"))

    def calls_initialize_runtime(fn_name: str) -> bool:
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == fn_name
        )
        return any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "initialize_runtime"
            for node in ast.walk(fn)
        )

    for entry_point in (
        "main",
        "run_daemon",
        "prepare_order_with_risk",
        "submit_order_with_risk",
        "_prepare_claim_and_submit_signal",
    ):
        assert calls_initialize_runtime(entry_point), entry_point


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
