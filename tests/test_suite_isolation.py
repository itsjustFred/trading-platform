"""The suite must stay inside its sandbox.

In the main checkout this repo is the live platform: ``data/`` is its database and market data,
``logs/`` is the log read during a live incident, and ``.accounts.env`` / ``.env`` hold the real
broker and Discord credentials. A test that resolves any of those reads or writes production state,
and - worse - a test that *passes* because of a real credential is a result nobody can reproduce.

``conftest`` therefore points every one of those at a throwaway session directory and fails the run
at session end if the suite escaped. These tests pin both halves, plus the two guards that have no
directory to watch: the network must stay on localhost, and the integration suite must not discover
over HTTP while it is being imported or collected.
"""

from __future__ import annotations

import ast
import importlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import dotenv
import pytest

import tests.conftest as suite_conftest
from shared.db import core as _db_core
from tests.conftest import (
    ISOLATED_ACCOUNTS_ENV,
    ISOLATED_DOTENV_FILE,
    REPO_ACCOUNTS_ENV,
    REPO_DATA_DIR,
    REPO_ENV_FILE,
    REPO_LOG_DIR,
    TEST_DATA_DIR,
    TEST_LOG_DIR,
    diff_snapshots,
    sandboxed_env,
    snapshot_tree,
)


def _is_under(path: Path, root: Path) -> bool:
    return path.resolve() == root or root in path.resolve().parents


def _called_name(node: ast.AST) -> str:
    """The bare name of a call target, e.g. ``_discover_and_register_discord_services``."""
    if isinstance(node, ast.Call):
        target = node.func
    else:  # pragma: no cover - only calls are passed today
        target = node
    if isinstance(target, ast.Attribute):
        return target.attr
    return getattr(target, "id", "")


class _Config:  # no ``workerinput`` attribute: behaves like the controller
    pass


class _Session:
    config = _Config()
    exitstatus = pytest.ExitCode.OK


# --- the watched directories ------------------------------------------------------------------ #


def test_the_watched_repo_directories_are_data_and_logs() -> None:
    """``logs/`` was not watched before, and a run wrote 18 files into the live one."""
    assert [Path(root).name for root in suite_conftest.WATCHED_REPO_DIRS] == ["data", "logs"]


def test_env_data_dir_is_not_the_repo_data_dir() -> None:
    for var in ("DATA_DIR", "TRADING_DATA_DIR"):
        resolved = Path(os.environ[var]).resolve()
        assert not _is_under(resolved, REPO_DATA_DIR), f"{var} points into the repo data dir"


def test_env_log_dir_is_not_the_repo_log_dir() -> None:
    resolved = Path(os.environ["LOG_DIR"]).resolve()
    assert not _is_under(resolved, REPO_LOG_DIR), "LOG_DIR points into the repo logs dir"


def test_env_data_dir_is_the_conftest_session_dir() -> None:
    """Forced, not ``setdefault``: a production DATA_DIR exported in the shell must not survive."""
    assert Path(os.environ["DATA_DIR"]).resolve() == TEST_DATA_DIR


def test_env_log_dir_is_the_conftest_session_dir() -> None:
    """Same rule as DATA_DIR: the viewer's LOG_DIR must not survive into the suite."""
    assert Path(os.environ["LOG_DIR"]).resolve() == TEST_LOG_DIR


def test_platform_constants_resolve_outside_the_repo_data_and_log_dirs() -> None:
    import shared.constants as constants
    import shared.logging as shared_logging
    import viewer.http_helpers as viewer_http_helpers
    import viewer.main as viewer

    for name, path in (
        ("constants.DATA_DIR", constants.DATA_DIR),
        ("constants.OPTIMIZATIONS_DIR", constants.OPTIMIZATIONS_DIR),
        ("constants.LOG_DIR", constants.LOG_DIR),
        ("shared.logging.LOG_DIR", shared_logging.LOG_DIR),
        ("viewer.LOG_DIR", viewer.LOG_DIR),
        ("viewer.http_helpers.LOG_DIR", viewer_http_helpers.LOG_DIR),
        ("viewer.TASK_LOGS_DIR", viewer_http_helpers.TASK_LOGS_DIR),
        ("_db_core.DATA_DIR", _db_core.DATA_DIR),
        ("_db_core.DB_PATH", _db_core.DB_PATH),
    ):
        assert not _is_under(Path(path), REPO_DATA_DIR), f"{name} points into the repo data dir"
        assert not _is_under(Path(path), REPO_LOG_DIR), f"{name} points into the repo log dir"


def test_portfolio_optimizer_resolves_optimizations_dir_from_data_dir() -> None:
    """Issue #315: portfolio_optimizer must not hardcode ``<repo>/data/optimizations``."""
    import runner.portfolio_optimizer as portfolio_optimizer
    import shared.constants as constants

    assert portfolio_optimizer.OPTIMIZATIONS_DIR == constants.OPTIMIZATIONS_DIR
    assert not _is_under(portfolio_optimizer.OPTIMIZATIONS_DIR, REPO_DATA_DIR)


def test_sessionfinish_fails_the_run_when_a_watched_repo_dir_changed(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    """Both watched directories, not just ``data/``: writing the live-runner log is the same lie."""
    fake_data = tmp_path / "data"
    fake_data.mkdir()
    fake_logs = tmp_path / "logs"
    fake_logs.mkdir()
    watched = {str(fake_data): snapshot_tree(fake_data), str(fake_logs): snapshot_tree(fake_logs)}
    monkeypatch.setattr(suite_conftest, "_REPO_TREES_BEFORE", watched)

    session = _Session()
    suite_conftest.pytest_sessionfinish(session)
    assert session.exitstatus == pytest.ExitCode.OK

    (fake_logs / "live-runner.log").write_text("submitted order AAPL qty=1", encoding="utf-8")
    suite_conftest.pytest_sessionfinish(session)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    err = capsys.readouterr().err
    assert str(fake_logs) in err and "created: live-runner.log" in err
    # The guard cannot attribute the change to the suite, so the message must not claim it did.
    assert "the test session modified" not in err
    assert "cannot tell which" in err


def test_the_directory_guard_is_not_run_by_an_xdist_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker would snapshot a tree its siblings are still writing into.

    The other guards do run in workers: a worker is a separate process in which the tests
    really ran, so a violation recorded there must still fail the run - through ``workeroutput``,
    because xdist ignores a worker's ``session.exitstatus``.
    """

    class _WorkerConfig:
        workerinput = {"id": "gw0"}
        workeroutput: dict[str, object] = {}

    class _WorkerSession:
        config = _WorkerConfig()
        exitstatus = pytest.ExitCode.OK

    watched = tmp_path / "data"
    watched.mkdir()
    (watched / "written-during-the-session.txt").write_text("x", encoding="utf-8")
    original = suite_conftest._REPO_TREES_BEFORE
    suite_conftest._REPO_TREES_BEFORE = {str(watched): {}}
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", ["connect 'api.alpaca.markets'"])
    try:
        session = _WorkerSession()
        suite_conftest.pytest_sessionfinish(session)
    finally:
        suite_conftest._REPO_TREES_BEFORE = original
    # The directory change is not the worker's business...
    assert session.exitstatus == pytest.ExitCode.OK
    # ...but the network violation is reported to the controller, not dropped.
    reported = session.config.workeroutput["tp_violations"]
    assert any("attempted to reach the network" in message for message in reported)


def test_an_xdist_workers_violations_reach_the_controller_sessionfinish(
    monkeypatch, capsys
) -> None:
    """``pytest_testnodedown`` is the only path a worker's findings have to the controller."""
    monkeypatch.setattr(suite_conftest, "_WORKER_VIOLATIONS", [])
    node = types.SimpleNamespace(
        workeroutput={
            "tp_violations": ["\n\nERROR: the test session attempted to reach the network"]
        }
    )
    suite_conftest.pytest_testnodedown(node, None)

    session = _Session()
    suite_conftest.pytest_sessionfinish(session)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert "attempted to reach the network" in capsys.readouterr().err


def test_snapshot_diff_reports_created_modified_and_deleted(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("a")
    (tmp_path / "change.txt").write_text("a")
    (tmp_path / "gone.txt").write_text("a")
    before = snapshot_tree(tmp_path)

    (tmp_path / "change.txt").write_text("longer")
    (tmp_path / "gone.txt").unlink()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "new.txt").write_text("x")

    assert diff_snapshots(before, snapshot_tree(tmp_path)) == [
        "created: sub",
        "created: sub/new.txt",
        "deleted: gone.txt",
        "modified: change.txt",
    ]


def test_snapshot_of_an_unchanged_or_missing_tree_is_clean(tmp_path: Path) -> None:
    (tmp_path / "f").write_text("a")
    assert diff_snapshots(snapshot_tree(tmp_path), snapshot_tree(tmp_path)) == []
    assert snapshot_tree(tmp_path / "missing") == {}


# --- .accounts.env ---------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("module_name", "attribute"), suite_conftest.ACCOUNTS_ENV_MODULES, ids=lambda case: str(case)
)
def test_every_accounts_env_module_points_at_the_session_sandbox(
    module_name: str, attribute: str
) -> None:
    """Every copy, not just the one a test happens to import.

    Each of these modules resolves the checkout's real credential file, and a copy imported into
    another module (or into a function's default argument) binds the value at import time.
    """
    module = importlib.import_module(module_name)
    value = Path(getattr(module, attribute))
    assert value == ISOLATED_ACCOUNTS_ENV, f"{module_name}.{attribute} is {value}"
    assert not _is_under(value, REPO_ACCOUNTS_ENV.parent)
    # A file that exists here would be the same leak in a different directory: a test that needs
    # credentials writes its own under tmp_path.
    assert not value.exists(), f"{module_name}.{attribute} resolves to an existing file"


def test_the_resolver_defaults_are_not_frozen_at_the_repo_path() -> None:
    """The defect that made the leak possible: a default *argument* binds at import time.

    ``def f(accounts_env=DEFAULT_ACCOUNTS_ENV)`` keeps the path the module resolved when it was
    imported, so patching the module constant afterwards leaves the signature reading the real
    file. These three entry points therefore resolve at call time instead.
    """
    import inspect

    import live_runner.account_discovery as account_discovery
    import live_runner.daemon as daemon
    import live_runner.preflight as preflight

    for module, function_name, parameter in (
        (account_discovery, "discover_configured_accounts", "accounts_env"),
        (preflight, "run_live_preflight", "accounts_env_path"),
        (daemon, "sync_deployments_loop", "accounts_env"),
        (daemon, "run_daemon", "accounts_env"),
    ):
        default = inspect.signature(getattr(module, function_name)).parameters[parameter].default
        assert default is None, f"{module.__name__}.{function_name} froze a default: {default!r}"


def test_the_suite_drops_an_inherited_accounts_env_override() -> None:
    """Removed, not ``setdefault``: an exported TP_ACCOUNTS_ENV names a real credential file, and
    nothing in the suite may read one."""
    assert suite_conftest.ACCOUNTS_ENV_ENV_VAR not in os.environ
    # The one redirect that stays in play is the roster of module constants, so a test that patches
    # a module default still changes what the code reads.
    assert os.environ["DATA_DIR"] == str(TEST_DATA_DIR)


def test_the_credential_sweep_knows_every_integration_prefix() -> None:
    """Every broker, chat and monitoring family the platform integrates with.

    A var under a prefix this tuple does not know survives the sweep and reaches tests,
    where a test could pass against a real account. The families are pinned here so a
    removal fails loudly; a new integration adds its own in the same change that reads it.
    """
    assert set(suite_conftest._EXTERNAL_ENV_NAMESPACES) == {
        "ALPACA_",
        "CTRADER_",
        "DISCORD_",
        "SENTRY_",
    }


def test_no_allowlist_prefix_can_carry_a_renamed_token() -> None:
    """The CI context is allowed by exact name, so a renamed token has no way in.

    ``GITHUB_TOKEN`` is dropped by the credential sweep; a renamed token (``GITHUB_PAT``)
    would not match its marker, so the prefix that would carry it is not allowed at all -
    the allowed names are the context variables the tests and the workflow steps read.
    """
    # Only the two true prefixes may be prefix-matched at all: every other allowed name is
    # matched exactly, so GITHUB_REPOSITORY_EXTRA cannot ride in on GITHUB_REPOSITORY's stem.
    assert set(suite_conftest._SANDBOX_ENV_ALLOWLIST_PREFIXES) == {"LC_", "PYTEST_XDIST"}
    assert not suite_conftest._is_allowlisted_env("GITHUB_REPOSITORY_EXTRA")
    assert suite_conftest._is_allowlisted_env("GITHUB_REPOSITORY")
    assert "GITHUB_TOKEN" in suite_conftest._EXTERNAL_ENV_NAMES or (
        suite_conftest._is_external_credential_env("GITHUB_TOKEN")
    )
    assert not suite_conftest._is_external_credential_env("GITHUB_REPOSITORY")


@pytest.mark.parametrize(
    "name",
    [
        "TP_ACCOUNTS_ENV",
        "DATABASE_URL",
        "ALPACA_API_KEY",
        "ALPACA_INTRADAY_START",
        "CTRADER_APP_SECRET",
        "DISCORD_BOT_RAMJET_TOKEN",
        "DISCORD_TRUSTED_AUTHOR_IDS",
        "SENTRY_DSN",
        "GITHUB_TOKEN",
        "NIM_API_KEY",
    ],
)
def test_external_credential_shaped_env_vars_are_cleared(name: str) -> None:
    assert suite_conftest._is_external_credential_env(name) is True
    assert name not in os.environ


@pytest.mark.parametrize(
    "name",
    [
        "DATA_DIR",
        "TRADING_DATA_DIR",
        "LOG_DIR",
        "TP_INTEGRATION_BASE_URL",
        "TP_TEST_OHLCV_DIR",
        "TRADING_PRODUCTION_DB",
        "PATH",
    ],
)
def test_suite_configuration_env_vars_are_not_credential_shaped(name: str) -> None:
    assert suite_conftest._is_external_credential_env(name) is False


def test_no_external_credential_env_var_is_set() -> None:
    """The autouse fixture cleared before this test; a direct ``os.environ`` write cannot leak."""
    leaked = [
        name for name in os.environ if suite_conftest._is_external_credential_env(name)
    ]
    assert leaked == []


def test_the_module_default_is_used_when_nothing_is_named(tmp_path: Path) -> None:
    """With no named path the resolver returns the caller's default - and nothing else.

    There is deliberately no environment override: an env var honoured by only some readers gave
    two components different views of the accounts file. A reintroduced ``TP_ACCOUNTS_ENV`` read
    here would fail this test.
    """
    from live_runner.accounts_env import resolve_path

    module_default = tmp_path / ".accounts.env"
    assert resolve_path(default=module_default) == module_default
    os.environ["TP_ACCOUNTS_ENV"] = "/somewhere/else/.accounts.env"
    try:
        assert resolve_path(default=module_default) == module_default
    finally:
        os.environ.pop("TP_ACCOUNTS_ENV", None)


def test_a_caller_named_accounts_env_is_used_verbatim(tmp_path: Path) -> None:
    """A named path is the caller's own configuration: the default must not replace it."""
    from live_runner.accounts_env import resolve_path

    named = tmp_path / "named.accounts.env"
    assert resolve_path(named, default=named) == named


def test_the_sandbox_accounts_env_carries_no_credentials() -> None:
    """The outcome the isolation exists for: no test can pass because of a real account.

    The file view is asserted, not the overlaid one: ``load`` also fills keys
    the file does not define from the process environment, which is not the
    checkout's.
    """
    from live_runner.accounts_env import load, read_file

    assert read_file(ISOLATED_ACCOUNTS_ENV) == {}
    assert load(ISOLATED_ACCOUNTS_ENV, environ={}) == {}


def test_no_imported_module_still_resolves_the_real_accounts_env() -> None:
    offenders = suite_conftest._accounts_env_readers()
    assert offenders == [], (
        "these modules still resolve the real .accounts.env: " + ", ".join(offenders)
    )


def test_the_reader_sweep_detects_a_planted_reference(monkeypatch) -> None:
    """The positive control: a sweep with nothing to find must be able to find something."""
    planted = types.ModuleType("planted_accounts_env_leak")
    planted.DEFAULT_ACCOUNTS_ENV = REPO_ACCOUNTS_ENV
    planted.SOME_ACCOUNTS_ENV_NOTE = REPO_ACCOUNTS_ENV.parent / "notes.txt"
    monkeypatch.setitem(sys.modules, planted.__name__, planted)
    try:
        assert suite_conftest._accounts_env_readers() == [
            "planted_accounts_env_leak.DEFAULT_ACCOUNTS_ENV"
        ]
    finally:
        sys.modules.pop(planted.__name__, None)


def test_sessionfinish_fails_the_run_when_a_module_resolves_the_real_accounts_env(
    monkeypatch, capsys
) -> None:
    planted = types.ModuleType("planted_sessionfinish_leak")
    planted.DEFAULT_ACCOUNTS_ENV = str(REPO_ACCOUNTS_ENV)
    monkeypatch.setitem(sys.modules, planted.__name__, planted)
    try:
        session = _Session()
        suite_conftest.pytest_sessionfinish(session)
    finally:
        sys.modules.pop(planted.__name__, None)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert "still resolve the real" in capsys.readouterr().err


# --- .env ------------------------------------------------------------------------------------- #


def test_the_repo_dotenv_file_is_redirected_to_the_session_file(
    monkeypatch, tmp_path: Path
) -> None:
    """``shared.constants`` and ``viewer.main`` load ``PROJECT_ROOT/.env`` at import time.

    Nothing can intervene before that load, so it is redirected rather than prevented: the call
    still happens, on the empty session file. An unrelated path must reach the real loader.
    """
    loaded: list[tuple[Path | None, object]] = []

    def _record(path=None, stream=None, *_args, **_kwargs):
        target = path if path is not None else _kwargs.get("dotenv_path")
        loaded.append((Path(target) if target is not None else None, stream))
        return {}

    monkeypatch.setattr(suite_conftest, "_real_load_dotenv", _record)
    dotenv.load_dotenv(REPO_ENV_FILE)
    dotenv.load_dotenv(dotenv_path=REPO_ENV_FILE)
    dotenv.load_dotenv(tmp_path / "unrelated.env")
    assert loaded == [
        (ISOLATED_DOTENV_FILE, None),
        (ISOLATED_DOTENV_FILE, None),
        (tmp_path / "unrelated.env", None),
    ]


def test_a_dotenv_stream_of_none_still_redirects_discovery(monkeypatch) -> None:
    """``stream=None`` is not a stream: discovery still has to find the redirected file."""
    loaded: list[Path | None] = []

    def _record(path=None, stream=None, *_args, **_kwargs):
        loaded.append(Path(path) if path is not None else None)
        return {}

    monkeypatch.setattr(suite_conftest, "_real_load_dotenv", _record)
    monkeypatch.setattr(dotenv, "find_dotenv", lambda usecwd: str(REPO_ENV_FILE))

    dotenv.load_dotenv(stream=None)
    dotenv.load_dotenv(None, None)

    assert loaded == [ISOLATED_DOTENV_FILE, ISOLATED_DOTENV_FILE]


def test_a_supplied_dotenv_stream_skips_file_discovery(monkeypatch) -> None:
    """A real stream is the caller's file: no path discovery and no redirect."""
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _record(*args, **kwargs):
        calls.append((args, kwargs))
        return {}

    def _no_discovery(*_args, **_kwargs):
        raise AssertionError("file discovery must not run for a supplied stream")

    monkeypatch.setattr(suite_conftest, "_real_load_dotenv", _record)
    monkeypatch.setattr(dotenv, "find_dotenv", _no_discovery)
    stream = io.StringIO("X=1\n")

    dotenv.load_dotenv(stream=stream)

    assert calls == [((None, stream), {})]


def test_a_symlink_to_a_secret_file_is_matched_by_its_target(
    monkeypatch, tmp_path: Path
) -> None:
    """A link is caught by what it points at, not by the name someone gave it."""
    link = tmp_path / "innocent-name"
    link.symlink_to(REPO_ACCOUNTS_ENV)
    assert suite_conftest._repo_secret_path(link) == REPO_ACCOUNTS_ENV
    # An attempt is refused *and* recorded, so the deliberate one below must not reach the
    # session-level guard.
    monkeypatch.setattr(suite_conftest, "_REPO_SECRET_OPENS", [])
    with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"\.accounts.env"):
        link.read_text(encoding="utf-8")



def test_the_session_dotenv_substitute_is_empty() -> None:
    """If it held anything, the suite would run against invented configuration."""
    assert ISOLATED_DOTENV_FILE.read_text(encoding="utf-8") == ""


def test_the_secret_file_matcher_only_names_the_real_files(tmp_path: Path) -> None:
    """The positive control for the read guard: same file name, different tree, no match."""
    assert suite_conftest._repo_secret_path(REPO_ACCOUNTS_ENV) == REPO_ACCOUNTS_ENV
    assert suite_conftest._repo_secret_path(REPO_ENV_FILE) == REPO_ENV_FILE
    assert suite_conftest._repo_secret_path(f"{REPO_ACCOUNTS_ENV}") == REPO_ACCOUNTS_ENV
    assert suite_conftest._repo_secret_path(REPO_ACCOUNTS_ENV.as_uri()) is None
    assert suite_conftest._repo_secret_path(tmp_path / ".accounts.env") is None
    assert suite_conftest._repo_secret_path(tmp_path / ".env") is None
    assert suite_conftest._repo_secret_path(REPO_ACCOUNTS_ENV.with_name("accounts.env")) is None
    assert suite_conftest._repo_secret_path(3) is None
    assert suite_conftest._repo_secret_path(None) is None


def test_the_secret_file_matcher_is_case_insensitive_on_case_insensitive_file_systems(
    monkeypatch,
) -> None:
    """On NTFS and default APFS ``.ENV`` *is* ``.env``: the same file under another spelling.

    The early name check must not wave a differently-cased name through, or the guard misses the
    open on exactly the platforms where the casing cannot protect the file. The platform flag is
    patched rather than skipped on because the comparison logic is what is under test, and it must
    hold wherever the flag says the file system folds case.
    """
    monkeypatch.setattr(suite_conftest, "_CASE_INSENSITIVE_FS", True)
    differently_cased = REPO_ENV_FILE.with_name(".ENV")
    assert suite_conftest._repo_secret_path(differently_cased) is not None
    monkeypatch.setattr(suite_conftest, "_CASE_INSENSITIVE_FS", False)
    assert suite_conftest._repo_secret_path(differently_cased) is None


def test_sessionfinish_fails_the_run_when_a_repo_secret_file_was_opened(
    monkeypatch, capsys
) -> None:
    monkeypatch.setattr(suite_conftest, "_REPO_SECRET_OPENS", [str(REPO_ACCOUNTS_ENV)])
    session = _Session()
    suite_conftest.pytest_sessionfinish(session)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    err = capsys.readouterr().err
    assert "tried to open the checkout's real credential file" in err
    assert "write its own under tmp_path" in err


def test_no_repo_secret_file_has_been_touched_so_far() -> None:
    """The live half of the guard, asserted at the point the suite is furthest along.

    The session-end check is the one that fails a run; this makes the same assertion inside a test,
    so a leak introduced earlier in this very module fails here with the offending paths.
    """
    assert suite_conftest.repo_secret_opens() == ()


# --- the suite must not write the real DATA_DIR --------------------------------------------- #


def _protected_data_dir() -> Path:
    """A real DATA_DIR root the guard protects (env-configured, else repo data)."""
    configured = suite_conftest._REAL_DATA_DIRS - {suite_conftest.REPO_DATA_DIR}  # noqa: SLF001
    return next(iter(configured)) if configured else suite_conftest.REPO_DATA_DIR


def _guard_probe_target() -> Path:
    """A unique path inside the protected DATA_DIR that must never exist.

    The guard tests aim at a fresh name rather than a real file: a regressed
    hook would then create a stray probe — caught by the directory snapshot —
    instead of overwriting live data like ``catalog.json`` or bumping the
    mtime of a real market-data file (#514 review).
    """
    return _protected_data_dir() / f"pytest-guard-probe-{uuid.uuid4().hex}.json"


def test_the_audit_hook_refuses_a_write_into_the_real_data_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#514: no test may write — or anything — into the real DATA_DIR; the
    host once collected a pytest artefact there."""
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIR_VIOLATIONS", [])
    target = _guard_probe_target()
    try:
        with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"real DATA_DIR"):
            target.write_text("{}")
    finally:
        # Only reachable when the hook itself is broken; keep the real
        # DATA_DIR clean even then. A refused unlink raises the same
        # violation, which is fine to swallow here.
        try:
            target.unlink(missing_ok=True)
        except suite_conftest.SuiteHermeticityViolation:
            pass
    # The attempt is recorded too, so a swallowed refusal still fails the session.
    assert suite_conftest.real_data_dir_violations() != ()


def test_the_audit_hook_refuses_removing_from_the_real_data_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIR_VIOLATIONS", [])
    target = _guard_probe_target()
    with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"real DATA_DIR"):
        os.remove(str(target))


def test_the_audit_hook_refuses_fd_based_mutations_of_the_real_data_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#514 pre-mortem: ``os.chown``/``os.utime`` accept a descriptor, so the
    guard resolves fds through /proc. A *writable* fd cannot be opened here —
    the ``open`` audit refuses it first — but chown/utime fire their audit
    event on a read-only fd too. The fd targets the protected root itself,
    never a real file: a regressed hook could at most bump a directory's
    metadata, not a catalog or market-data file."""
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIR_VIOLATIONS", [])
    root = _protected_data_dir()
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        pytest.skip("protected DATA_DIR does not exist or cannot be opened")
    try:
        with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"real DATA_DIR"):
            os.utime(fd, None)
        with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"real DATA_DIR"):
            os.chown(fd, os.getuid(), os.getgid())
    finally:
        os.close(fd)
    assert suite_conftest.real_data_dir_violations() != ()


def test_the_audit_hook_refuses_chown_and_utime_on_the_real_data_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIR_VIOLATIONS", [])
    target = str(_guard_probe_target())
    with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"real DATA_DIR"):
        os.utime(target, None)
    with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"real DATA_DIR"):
        os.chown(target, os.getuid(), os.getgid())


def test_a_read_from_the_real_data_dir_is_not_refused() -> None:
    """Only writes are guarded: read-only verification against host data stays
    possible (the issue asks for exactly that)."""
    target = _protected_data_dir() / "catalog.json"
    try:
        with open(target, "rb") as handle:
            handle.read(1)
    except OSError:
        pass  # absent on hosts without a catalog — the point is no violation


def test_writes_under_tmp_path_are_not_refused(tmp_path: Path) -> None:
    probe = tmp_path / "catalog.json"
    probe.write_text("{}")
    assert probe.read_text() == "{}"


# --- a checkout that lies inside the real DATA_DIR ------------------------------------------ #
# On a host whose DATA_DIR contains the agent worktrees, the protected root also contains this
# checkout, so the guard used to refuse every write the suite makes to its own files. The roots
# are monkeypatched rather than discovered, so these tests say the same thing on a host where the
# checkout is nowhere near a DATA_DIR (CI). ``_real_data_dir_violation`` writes nothing.


def _containing_root(monkeypatch: pytest.MonkeyPatch, *, containing_first: bool = True) -> Path:
    """Protect the checkout's parent plus the repo's own data dir."""
    roots = [suite_conftest.PROJECT_ROOT.parent, suite_conftest.REPO_DATA_DIR]
    if not containing_first:
        roots.reverse()
    # A tuple, not the frozenset the guard really holds: the guard iterates its
    # roots, and a set's order is randomised per process, so an ordered
    # sequence is what lets a test pin the outcome for either order.
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIRS", tuple(roots))
    return suite_conftest.PROJECT_ROOT


def test_a_write_in_a_checkout_inside_the_real_data_dir_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#559: the suite's own checkout is not real data, even when the host's
    DATA_DIR contains it - including the checkout's top directory, where
    pytest creates its cache directory."""
    project_root = _containing_root(monkeypatch)
    assert suite_conftest._real_data_dir_violation(  # noqa: SLF001
        project_root / "tests" / "test_suite_isolation.py"
    ) is None
    assert suite_conftest._real_data_dir_violation(project_root) is None  # noqa: SLF001


@pytest.mark.parametrize(
    "containing_first",
    (True, False),
    ids=("containing-root-first", "repo-data-dir-first"),
)
def test_a_containing_root_still_protects_everything_but_the_checkout(
    monkeypatch: pytest.MonkeyPatch, containing_first: bool
) -> None:
    """Only the checkout and what is inside it is exempt: the checkout's own
    ``data/``, a sibling worktree and a file beside the checkout all stay
    refused.

    Both root orders are pinned: exempting the checkout for one root must not
    end the scan, or the other root - the checkout's own ``data/`` here - would
    lose its protection.
    """
    project_root = _containing_root(monkeypatch, containing_first=containing_first)
    refused = (
        suite_conftest.REPO_DATA_DIR / "catalog.json",  # its own root
        project_root.parent / "sibling-worktree",
        project_root.parent / "notes.txt",
    )
    for path in refused:
        assert suite_conftest._real_data_dir_violation(path) is not None, path  # noqa: SLF001


def test_a_root_that_is_the_checkout_or_lies_inside_it_stays_protective(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exemption needs a root that is a *strict ancestor* of the checkout:
    a DATA_DIR equal to the checkout, or configured inside it, still refuses
    the suite's writes."""
    project_root = suite_conftest.PROJECT_ROOT
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIRS", frozenset({project_root}))
    assert suite_conftest._real_data_dir_violation(project_root / "tests") is not None  # noqa: SLF001

    inside = project_root / "configured-data-dir"
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIRS", frozenset({inside}))
    assert suite_conftest._real_data_dir_violation(inside / "catalog.json") is not None  # noqa: SLF001


def test_a_symlink_from_the_checkout_to_protected_data_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison is on resolved paths: a link that sits in the exempt
    checkout but points at the protected root beside it is a write into real
    data.

    A fake checkout under ``tmp_path`` is used rather than the real one, so the
    link can be created on a host where naming a protected path is itself
    refused.
    """
    checkout = (tmp_path / "checkout").resolve()
    checkout.mkdir()
    (tmp_path / "real-data").mkdir()
    link = checkout / "sneaky"
    # Created before the roots are monkeypatched: the live hook guards the same
    # global and would refuse the link itself rather than the write through it.
    link.symlink_to(tmp_path.resolve() / "real-data" / "catalog.json")
    monkeypatch.setattr(suite_conftest, "PROJECT_ROOT", checkout)
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIRS", frozenset({tmp_path.resolve()}))
    assert suite_conftest._real_data_dir_violation(link) is not None  # noqa: SLF001


def test_a_pipe_fd_is_not_a_writable_path_in_a_real_data_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#559: a pipe's ``/proc/self/fd`` link text is ``pipe:[123]``, not a path.
    Resolving it against the cwd invented a path under the checkout, which is
    how the guard refused the suite's own subprocess plumbing.

    ``_REAL_DATA_DIRS`` is the checkout itself, so the checkout exemption does
    not apply and only the fd handling can keep this clean.
    """
    monkeypatch.setattr(
        suite_conftest, "_REAL_DATA_DIRS", frozenset({suite_conftest.PROJECT_ROOT})
    )
    monkeypatch.chdir(suite_conftest.PROJECT_ROOT)
    read_fd, write_fd = os.pipe()
    try:
        assert suite_conftest._real_data_dir_violation(write_fd) is None  # noqa: SLF001
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_a_sandboxed_child_guards_the_real_data_dir_not_its_own_sandbox(
    tmp_path: Path,
) -> None:
    """#559: the child's HOME is the sandbox, so the host's ``DATA_DIR=~/data``
    must not re-resolve inside it.

    Before the fix the child recomputed the real roots with its sandboxed
    ``HOME``: ``~/data`` expanded to the child's own ``tmp_path/data``, the
    guard refused the child's sandboxed DATA_DIR writes (the golden CLI
    failure), and the host's real store was left unguarded in the child.
    The roots are resolved once in the parent and handed over, so the child
    guards exactly the same set - and may still write under its own DATA_DIR.
    """
    data_dir = tmp_path / "data"
    probe = (
        "import os\n"
        "import uuid\n"
        "from pathlib import Path\n"
        "import tp_test_conftest as conftest\n"
        # The regression itself: a write under the child's own DATA_DIR must
        # not be refused as 'inside the real DATA_DIR'.
        "target = Path(os.environ['DATA_DIR']) / 'child-writes-here'\n"
        "target.mkdir(parents=True)\n"
        "(target / 'f').write_text('ok')\n"
        # The handoff: the child guards the parent's roots verbatim, so the
        # real store stays protected without the child ever resolving '~'. A
        # write into any of them must still be refused; if one ever is not,
        # the probe file is removed again before the child fails the test.
        "roots = sorted(str(p) for p in conftest._REAL_DATA_DIRS)\n"
        "for root in roots:\n"
        "    attempt = Path(root) / f'pytest-child-probe-{uuid.uuid4().hex}'\n"
        "    try:\n"
        "        attempt.write_text('{}')\n"
        "    except conftest.SuiteHermeticityViolation:\n"
        "        pass\n"
        "    else:\n"
        "        try:\n"
        "            attempt.unlink()\n"
        "        except OSError:\n"
        "            pass\n"
        "        raise SystemExit(f'child wrote into real DATA_DIR root {root}')\n"
        "print(os.pathsep.join(roots))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(DATA_DIR=str(data_dir), HOME=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    child_roots = frozenset(
        Path(entry) for entry in completed.stdout.strip().splitlines()[-1].split(os.pathsep)
    )
    assert child_roots == suite_conftest._REAL_DATA_DIRS


def _child_real_data_dir_roots(
    env_updates: dict[str, str] | None = None,
) -> frozenset[Path]:
    """The ``_REAL_DATA_DIRS`` a sandboxed child ends up guarding, as root paths.

    *env_updates* edits the mapping after ``sandboxed_env()`` returns - the shape
    a test that wants to weaken (or widen) the handoff takes.
    """
    probe = (
        "import json\n"
        "import tp_test_conftest as conftest\n"
        "print(json.dumps(sorted(str(p) for p in conftest._REAL_DATA_DIRS)))\n"
    )
    env = sandboxed_env()
    if env_updates:
        env.update(env_updates)
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return frozenset(
        Path(entry) for entry in json.loads(completed.stdout.strip().splitlines()[-1])
    )


def test_a_sandboxed_child_unions_handed_real_data_dirs_with_its_own(
    tmp_path: Path,
) -> None:
    """#563: a test may edit the environment after ``sandboxed_env()`` returns,
    and a narrowed ``TP_TEST_REAL_DATA_DIRS`` must not be able to drop roots
    from the child's guard - the child unions the handed set with the roots it
    resolves itself."""
    decoy = tmp_path / "handed-only-root"
    child_roots = _child_real_data_dir_roots(
        {suite_conftest.REAL_DATA_DIRS_ENV_VAR: json.dumps([str(decoy)])}
    )
    assert decoy in child_roots
    # The child's own resolution always covers the repo data dir; a replaced
    # (rather than unioned) handoff would have dropped it.
    assert suite_conftest.REPO_DATA_DIR in child_roots


def test_a_real_data_dir_root_containing_a_colon_survives_the_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#563: the handoff is a list, and a root may itself contain the list
    separator - an ``os.pathsep``-joined value splits ``data:with:colons`` into
    fragments and the guard loses the root. The encoding must survive any path."""
    colon_root = tmp_path / "data:with:colons"
    monkeypatch.setattr(
        suite_conftest,
        "_REAL_DATA_DIRS",
        frozenset({colon_root, suite_conftest.REPO_DATA_DIR}),
    )
    child_roots = _child_real_data_dir_roots()
    assert colon_root in child_roots


@pytest.mark.parametrize(
    "handoff",
    [
        pytest.param(json.dumps("/some/root:/other/root"), id="json-string"),
        pytest.param(json.dumps({"root": "/some/root"}), id="json-object"),
        pytest.param(json.dumps(["/some/root", 7]), id="non-string-entry"),
        pytest.param(json.dumps(["/some/root", ""]), id="empty-entry"),
        pytest.param(json.dumps([]), id="empty-list"),
        pytest.param("[" * 50000 + "]" * 50000, id="deeply-nested"),
        pytest.param("/some/root:/other/root", id="not-json"),
    ],
)
def test_a_malformed_real_data_dirs_handoff_fails_the_child_loudly(
    handoff: str,
) -> None:
    """#563: the handoff must decode to a list of path strings. ``json.loads``
    also accepts a bare string or an object; iterating one would turn the
    host's real roots into one-character garbage roots and leave the real
    store unguarded with no error - so anything else fails the child at import,
    naming the variable."""
    env = sandboxed_env()
    env[suite_conftest.REAL_DATA_DIRS_ENV_VAR] = handoff
    completed = subprocess.run(
        [sys.executable, "-c", "import tp_test_conftest"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode != 0, completed.stdout + completed.stderr
    assert suite_conftest.REAL_DATA_DIRS_ENV_VAR in completed.stderr


def test_a_malformed_handoff_still_exits_70_when_stderr_is_closed() -> None:
    """#563 pre-mortem: the refusal must not depend on being able to write the
    report - a closed stderr inside sitecustomize must not re-open the guard.
    The child closes fd 2 itself before the import runs the check, so the
    exit code is the only signal left."""
    env = sandboxed_env()
    env[suite_conftest.REAL_DATA_DIRS_ENV_VAR] = "not json"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; os.close(2); import tp_test_conftest",
        ],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 70, completed.stdout + completed.stderr


def test_a_self_sandboxing_child_removes_its_session_dir_on_the_guard_refusal(
    tmp_path: Path,
) -> None:
    """#597 follow-up: ``os._exit`` skips atexit, so the refusal used to leak
    the session directory a ``shares_sandbox=False`` child had just created.
    The child now removes its own ``_SESSION_ROOT`` before exiting 70 - and
    only its own: a sharing child's session root belongs to the parent."""
    temp_root = tmp_path / "tmp"
    temp_root.mkdir()
    env = sandboxed_env(shares_sandbox=False, TMPDIR=str(temp_root))
    env[suite_conftest.REAL_DATA_DIRS_ENV_VAR] = "not json"
    completed = subprocess.run(
        [sys.executable, "-c", "import tests.conftest"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 70, completed.stdout + completed.stderr
    assert list(temp_root.glob("tp-pytest-session-*")) == []


def test_a_sharing_childs_guard_refusal_keeps_the_parents_session_dir() -> None:
    """The other half of the #597 session-dir fix: the removal is guarded by
    ``not _CHILD_PROCESS``. A sharing child exits 70 with a ``_SESSION_ROOT``
    that is the *parent's*, so the directory the parent - and every other child
    of this session - is still using has to survive it. This pin holds on both
    sides of the fix: it guards the invariant the new removal must not break,
    while the test above pins the leak it fixes."""
    env = sandboxed_env()
    env[suite_conftest.REAL_DATA_DIRS_ENV_VAR] = "not json"
    completed = subprocess.run(
        [sys.executable, "-c", "import tp_test_conftest"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 70, completed.stdout + completed.stderr
    assert suite_conftest._SESSION_ROOT.is_dir()


def test_the_unguarded_opt_in_is_written_only_for_the_explicit_kwarg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#597 follow-up: the opt-in flag is the one variable that re-opens the
    child guard, so it must be unreachable except through ``sandboxed_env``'s
    own kwarg. It is deliberately outside ``CHILD_MARKER_ENV_VARS`` and the
    allowlist, so a variable the caller's shell exported never reaches a
    child's environment - a plain build drops it even when this process has
    one set - and only ``allow_unguarded_child=True`` writes it. The pre-mortem
    on this round asked for provenance the flag does not carry; this is the
    half of that answer that holds without changing the opt-in mechanism."""
    name = suite_conftest.CHILD_ALLOW_UNGUARDED_ENV_VAR
    monkeypatch.setenv(name, suite_conftest.CHILD_ALLOW_UNGUARDED_FLAG_VALUE)
    assert name not in sandboxed_env()
    opted_in = sandboxed_env(allow_unguarded_child=True)
    assert opted_in[name] == suite_conftest.CHILD_ALLOW_UNGUARDED_FLAG_VALUE


def test_the_unguarded_opt_in_flag_is_refused_as_an_override() -> None:
    """#650 item 1: naming the flag in the overrides
    (``sandboxed_env(TP_TEST_CHILD_ALLOW_UNGUARDED="1")``) would get around the
    keyword - and the opt-in call-site pin below, which looks for the keyword.
    Only ``allow_unguarded_child=True`` may write it."""
    name = suite_conftest.CHILD_ALLOW_UNGUARDED_ENV_VAR
    with pytest.raises(AssertionError, match="allow_unguarded_child=True"):
        sandboxed_env(**{name: suite_conftest.CHILD_ALLOW_UNGUARDED_FLAG_VALUE})


def test_the_unguarded_opt_in_is_not_inherited_through_the_override_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#690 review: inside a genuine child, a name listed in the inherited
    override list (``TP_TEST_CHILD_ENV``) is re-admitted from ``os.environ``.
    Listing the opt-in flag there must not hand it to a grandchild - only the
    keyword writes it - and the name must not travel on in the list either."""
    name = suite_conftest.CHILD_ALLOW_UNGUARDED_ENV_VAR
    monkeypatch.setattr(suite_conftest, "_child_markers_are_genuine", lambda _environ: True)
    monkeypatch.setenv(name, suite_conftest.CHILD_ALLOW_UNGUARDED_FLAG_VALUE)
    monkeypatch.setenv(suite_conftest.CHILD_ENV_OVERRIDES_ENV_VAR, f"{name},DATA_DIR")
    env = sandboxed_env(EXTRA_FIXTURE_VALUE="x")
    assert name not in env
    listed = env.get(suite_conftest.CHILD_ENV_OVERRIDES_ENV_VAR, "").split(",")
    assert name not in listed
    bare = sandboxed_env()
    assert name not in bare
    assert name not in bare.get(suite_conftest.CHILD_ENV_OVERRIDES_ENV_VAR, "").split(",")


def test_the_unguarded_opt_in_is_refused_for_a_self_sandboxing_child() -> None:
    """#650 item 6: a ``shares_sandbox=False`` child does not get the shim on
    its PYTHONPATH, so nothing ever reads the opt-in - the flag would be a
    silent no-op that reads like a decision. Refuse the combination."""
    with pytest.raises(AssertionError, match="shares_sandbox=False"):
        sandboxed_env(shares_sandbox=False, allow_unguarded_child=True)


def test_an_opted_in_child_gets_an_unreachable_github_api_by_default() -> None:
    """#650 item 6: an opted-in child runs with no network guard, and a helper
    that finds no ``GITHUB_API_URL`` falls back to the real ``api.github.com``
    (``.github/scripts/post_comment.py``). Point it at a dead local port unless
    the test names its own stub; a guarded child is left as it was."""
    opted_in = sandboxed_env(allow_unguarded_child=True)
    assert opted_in["GITHUB_API_URL"] == suite_conftest.UNGUARDED_CHILD_GITHUB_API_URL
    stubbed = sandboxed_env(allow_unguarded_child=True, GITHUB_API_URL="http://127.0.0.1:1234")
    assert stubbed["GITHUB_API_URL"] == "http://127.0.0.1:1234"
    assert "GITHUB_API_URL" not in sandboxed_env()


# The audited ``allow_unguarded_child=True`` call sites: each drives a
# stdlib-only ``.github/scripts`` helper with the runner's system python3, or
# tests the opt-in mechanism itself. A new opt-in fails here until it is added
# with a reason, instead of passing silently (#650 item 4).
_THIS_FILE = "tests/test_suite_isolation.py"
_AUDITED_UNGUARDED_OPT_INS = frozenset(
    {
        # run_agent.sh / workflow steps drive stdlib-only .github/scripts helpers
        # (quota_comment.py, parse_verdict.py, post_comment.py) with system python3.
        ("tests/test_agent_pipeline_contracts.py", "_premortem_verdict"),
        ("tests/test_agent_pipeline_contracts.py", "_run_comment_post"),
        (
            "tests/test_agent_pipeline_contracts.py",
            "test_the_mid_run_quota_skip_reports_instead_of_failing",
        ),
        (
            "tests/test_agent_sibling_hardening.py",
            "test_the_mid_run_quota_skip_reports_instead_of_failing",
        ),
        # run_agent.sh with a stub opencode; its only Python child is parse_verdict.py.
        ("tests/agents/test_run_agent_diff_base.py", "_run"),
        # Tests of the opt-in mechanism itself.
        (_THIS_FILE, "test_a_failed_guard_leaves_no_half_loaded_conftest_behind"),
        (_THIS_FILE, "test_an_opted_in_child_gets_an_unreachable_github_api_by_default"),
        (_THIS_FILE, "test_an_opted_in_child_runs_unguarded_with_a_warning"),
        (_THIS_FILE, "test_the_unguarded_opt_in_does_not_reach_a_grandchild"),
        (_THIS_FILE, "test_the_unguarded_opt_in_is_refused_for_a_self_sandboxing_child"),
        (_THIS_FILE, "test_the_unguarded_opt_in_is_written_only_for_the_explicit_kwarg"),
    }
)


def _keyword_opts_in(kw: ast.keyword) -> bool:
    """Whether one call keyword may pass ``allow_unguarded_child`` (not a literal False).

    Also a ``**{...}`` dict literal or ``**dict(...)`` naming it (#690 review). A
    ``**variable`` cannot be resolved statically; that spelling is the residual.
    """
    if kw.arg == "allow_unguarded_child":
        return not (isinstance(kw.value, ast.Constant) and kw.value.value is False)
    if kw.arg is not None:
        return False
    value = kw.value
    if isinstance(value, ast.Dict):
        return any(
            isinstance(key, ast.Constant) and key.value == "allow_unguarded_child"
            for key in value.keys
        )
    if isinstance(value, ast.Call):
        return any(_keyword_opts_in(inner) for inner in value.keywords)
    return False


class _OptInSiteVisitor(ast.NodeVisitor):
    """Records the innermost function holding each ``allow_unguarded_child`` call."""

    def __init__(self, relpath: str) -> None:
        self.relpath = relpath
        self.stack: list[str] = []
        self.sites: set[tuple[str, str]] = set()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Call(self, node: ast.Call) -> None:
        if any(_keyword_opts_in(kw) for kw in node.keywords):
            self.sites.add((self.relpath, self.stack[-1] if self.stack else "<module>"))
        self.generic_visit(node)


def _unguarded_opt_in_sites() -> set[tuple[str, str]]:
    sites: set[tuple[str, str]] = set()
    for path in sorted((_PROJECT_ROOT / "tests").rglob("*.py")):
        relpath = path.relative_to(_PROJECT_ROOT).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            # Only the deliberately broken strategy fixtures; Python cannot run them either.
            assert "fixtures" in path.parts, f"{relpath} does not parse"
            continue
        visitor = _OptInSiteVisitor(relpath)
        visitor.visit(tree)
        sites |= visitor.sites
    return sites


def test_every_unguarded_opt_in_is_an_audited_call_site() -> None:
    """#650 item 4: opt-in provenance. The flag itself cannot say who set it,
    so the set of functions that pass ``allow_unguarded_child`` (anything but
    a literal ``False``) is pinned, each by the innermost function holding the call."""
    found = _unguarded_opt_in_sites()
    unaudited = sorted(found - _AUDITED_UNGUARDED_OPT_INS)
    assert not unaudited, (
        "new allow_unguarded_child call site(s); audit that the child is a stdlib-only "
        f"script with no .env reads and no real network, then add them: {unaudited}"
    )
    stale = sorted(_AUDITED_UNGUARDED_OPT_INS - found)
    assert not stale, f"audited opt-in sites that no longer exist: {stale}"


def test_the_opt_in_pin_sees_dict_unpacked_spellings() -> None:
    """#690 review: ``**{"allow_unguarded_child": True}`` and
    ``**dict(allow_unguarded_child=True)`` are opt-ins the pin must record."""
    source = (
        "def literal():\n"
        "    sandboxed_env(**{'allow_unguarded_child': True})\n"
        "def via_dict():\n"
        "    sandboxed_env(**dict(allow_unguarded_child=True))\n"
        "def plain():\n"
        "    sandboxed_env(**{'DATA_DIR': 'x'}, allow_unguarded_child=False)\n"
    )
    visitor = _OptInSiteVisitor("probe.py")
    visitor.visit(ast.parse(source))
    assert visitor.sites == {("probe.py", "literal"), ("probe.py", "via_dict")}


def test_only_the_process_that_created_the_session_root_owns_it(tmp_path: Path) -> None:
    """#650 item 7: the session directory is removed (atexit, and on the
    exit-70 path) only by the process whose ``mkdtemp`` created it. A sharing
    child adopts the parent's directory and must never own it."""
    assert suite_conftest._owns_session_root()
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import tp_test_conftest as c; print(c._owns_session_root(), c._SESSION_ROOT)",
        ],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    owns, root = completed.stdout.split(maxsplit=1)
    assert owns == "False"
    assert Path(root.strip()) == suite_conftest._SESSION_ROOT


def test_sandboxed_env_drops_a_caller_supplied_real_data_dirs_override(
    tmp_path: Path,
) -> None:
    """#563: the handoff is derived state. A caller naming the variable in
    ``sandboxed_env(...)`` overrides must not get it through - the env carries
    this process's own roots, so the child still guards the repo data dir."""
    decoy = tmp_path / "override-only-root"
    env = sandboxed_env(
        **{suite_conftest.REAL_DATA_DIRS_ENV_VAR: json.dumps([str(decoy)])}
    )
    handed = json.loads(env[suite_conftest.REAL_DATA_DIRS_ENV_VAR])
    assert str(decoy) not in handed
    assert str(suite_conftest.REPO_DATA_DIR) in handed


def test_the_real_data_dirs_handoff_is_sorted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#563: the encoding is deterministic, so a consumer that diffs or logs
    it never sees a set-iteration order."""
    roots = frozenset(tmp_path / name for name in ("c", "a", "b"))
    monkeypatch.setattr(suite_conftest, "_REAL_DATA_DIRS", roots)
    handed = json.loads(sandboxed_env()[suite_conftest.REAL_DATA_DIRS_ENV_VAR])
    assert handed == sorted(str(root) for root in roots)


def test_expand_user_expands_a_leading_tilde_via_pwd_not_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#559/#563: ``~`` resolves against the account's real home (``pwd``),
    never the environment's ``HOME`` - the sandbox points HOME inside the
    session, and expanding against it would guard the sandbox instead of the
    host's real store."""
    monkeypatch.setenv("HOME", str(tmp_path))
    try:
        import pwd

        home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError, AttributeError):
        pytest.skip("pwd is unavailable on this platform")
    assert suite_conftest._expand_user("~/data") == Path(home) / "data"
    assert suite_conftest._expand_user("~") == Path(home)
    assert suite_conftest._expand_user(str(tmp_path / "plain")) == tmp_path / "plain"


# --- the integration suite must not discover over HTTP while importing ------------------------ #


def test_the_integration_module_names_no_default_port() -> None:
    """A hardcoded port is what made a bare ``pytest`` talk to a live viewer."""
    source = (Path(__file__).resolve().parents[1] / "tests" / "integration").joinpath(
        "test_strategy_pipeline.py"
    ).read_text(encoding="utf-8")
    assert "TP_INTEGRATION_BASE_URL" in source
    assert "5556" not in source, "the integration module still carries a default port"
    assert "_discover_strategy_matrix" in source
    assert "pytest_generate_tests" not in source, (
        "discovery must wait for test setup: collection runs even for deselected tests"
    )


# --- the network ------------------------------------------------------------------------------ #


@pytest.mark.parametrize(
    "host",
    ["localhost", "127.0.0.1", "::1", "127.0.0.2", "0.0.0.0", "::", None],
)
def test_a_local_address_is_not_a_network_violation(host: str | None) -> None:
    assert suite_conftest._is_local_host(host) is True


@pytest.mark.parametrize(
    "host", ["api.alpaca.markets", "35.221.23.121", "live.ctrader.com", "example.com", "10.0.0.1"]
)
def test_a_remote_address_is_a_network_violation(host: str) -> None:
    assert suite_conftest._is_local_host(host) is False


def test_a_loopback_name_lookup_is_allowed() -> None:
    # Real resolver call: the guard must not stand between the suite and localhost.
    socket.getaddrinfo("localhost", 80)


def test_a_loopback_connect_is_allowed_through_to_the_os(monkeypatch) -> None:
    """The guard stops the *network*, not localhost: a real localhost connect still succeeds."""
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", [])
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        probe = socket.socket()
        try:
            probe.connect(("127.0.0.1", port))
            accepted, _ = listener.accept()
            accepted.close()
        finally:
            probe.close()
    finally:
        listener.close()
    assert suite_conftest.network_violations() == ()


def test_a_remote_name_lookup_is_refused(monkeypatch, request) -> None:
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", [])
    with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"api\.alpaca\.markets"):
        socket.getaddrinfo("api.alpaca.markets", 443)
    assert suite_conftest.network_violations() == (
        f"name lookup 'api.alpaca.markets' during test {request.node.nodeid} "
        f"(thread {threading.current_thread().name})",
    )


def test_a_remote_connect_is_refused(monkeypatch, request) -> None:
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", [])
    probe = socket.socket()
    try:
        with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"35\.221\.23\.121"):
            probe.connect(("35.221.23.121", 443))
    finally:
        probe.close()
    assert suite_conftest.network_violations() == (
        f"connect '35.221.23.121' during test {request.node.nodeid} "
        f"(thread {threading.current_thread().name})",
    )


def test_a_unix_socket_connect_is_not_a_network_violation(monkeypatch) -> None:
    """A filesystem socket has no network in it, and pytest's own transports use one."""
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", [])
    probe = socket.socket(socket.AF_UNIX)
    try:
        with pytest.raises(OSError):  # no such socket, refused by the OS and not by the guard
            probe.connect("/definitely/not/a/socket.sock")
    finally:
        probe.close()
    assert suite_conftest.network_violations() == ()


@pytest.mark.parametrize(
    "call",
    [
        lambda: socket.gethostbyname("api.alpaca.markets"),
        lambda: socket.gethostbyaddr(b"193.123.232.1"),
        lambda: socket.getnameinfo(("35.221.23.121", 443), 0),
        lambda: socket.socket().sendto(b"x", ("35.221.23.121", 443)),
    ],
    ids=["gethostbyname", "gethostbyaddr", "getnameinfo", "sendto"],
)
def test_a_datagram_or_bare_lookup_is_refused_too(monkeypatch, call) -> None:
    """UDP and a DNS-only lookup reach the network without a ``connect``."""
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", [])
    with pytest.raises(suite_conftest.SuiteHermeticityViolation):
        call()
    assert len(suite_conftest.network_violations()) == 1


@pytest.mark.skipif(not hasattr(socket.socket, "sendmsg"), reason="sendmsg is Unix-only")
def test_a_remote_sendmsg_is_refused(monkeypatch) -> None:
    """``sendmsg`` carries its destination in a different argument shape than ``sendto``."""
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", [])
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(suite_conftest.SuiteHermeticityViolation):
            probe.sendmsg([b"x"], (), 0, ("35.221.23.121", 443))
    finally:
        probe.close()
    assert len(suite_conftest.network_violations()) == 1


@pytest.mark.parametrize("host", [b"localhost", b"127.0.0.1"])
def test_a_byte_form_local_name_stays_local(host: bytes) -> None:
    assert suite_conftest._is_local_host(host) is True


@pytest.mark.parametrize("host", [b"api.alpaca.markets", b"35.221.23.121"])
def test_a_byte_form_remote_name_is_still_refused(host: bytes) -> None:
    assert suite_conftest._is_local_host(host) is False


def test_a_network_violation_names_the_test_that_attempted_it(
    monkeypatch, request
) -> None:
    """The guard must attribute a refused socket call to a test node id (#381).

    The session-finish report is the only place a swallowed
    ``SuiteHermeticityViolation`` surfaces, so the recorded entry has to carry
    enough context to find the offender without a bisect.
    """
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", [])
    monkeypatch.setattr(suite_conftest, "_CURRENT_TEST_NODEID", request.node.nodeid)
    with pytest.raises(suite_conftest.SuiteHermeticityViolation):
        socket.getaddrinfo("platform.dukascopy.com", 443)
    (violation,) = suite_conftest.network_violations()
    assert "platform.dukascopy.com" in violation
    assert request.node.nodeid in violation


def _consume_stub_hits(edge: str, nodeid: str) -> list[str]:
    """Remove and return the stub hits a test deliberately triggered.

    The session-end failure exists to expose *accidental* leaks; a test that
    exercises the blocked edge on purpose must not leave its own hit behind.
    Only hits recorded on the calling thread are consumed: a leaked worker
    thread firing during this test is attributed to this node id too, and it
    must stay behind to fail the session.
    """
    hits = suite_conftest._DUKASCOPY_STUB_HITS
    thread_label = f"(thread {threading.current_thread().name})"
    mine = [
        hit
        for hit in hits
        if edge in hit and nodeid in hit and thread_label in hit
    ]
    hits[:] = [hit for hit in hits if hit not in mine]
    return mine


def test_dukascopy_native_fetch_is_stubbed_in_tests(request) -> None:
    """``_fetch_one`` is the single aiohttp edge to ``datafeed.dukascopy.com``."""
    import asyncio

    from data_tools.dukascopy import native

    with pytest.raises(RuntimeError, match="must not fetch Dukascopy"):
        asyncio.run(
            native._fetch_one(
                None, None, "https://datafeed.dukascopy.com/datafeed/x", None
            )
        )

    (hit,) = _consume_stub_hits("dukascopy_native._fetch_one", request.node.nodeid)
    assert request.node.nodeid in hit


def test_sessionfinish_fails_the_run_when_the_network_was_reached(monkeypatch, capsys) -> None:
    """A guard that only raises is swallowed by the first ``except Exception`` it meets."""
    monkeypatch.setattr(suite_conftest, "_NETWORK_VIOLATIONS", ["connect 'api.alpaca.markets'"])
    session = _Session()
    suite_conftest.pytest_sessionfinish(session)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert "attempted to reach the network" in capsys.readouterr().err


def test_no_network_violation_has_been_recorded_so_far() -> None:
    violations = suite_conftest.network_violations()
    assert violations == (), (
        "the suite already reached outside localhost: " + ", ".join(violations)
    )


# --- the integration suite must not discover over HTTP while importing ------------------------ #


def test_the_integration_module_makes_no_connection_while_importing() -> None:
    """Discovery at import time ran during collection, deselected or not.

    A bare ``pytest`` (no ``-m "not slow"``) therefore POSTed real backtest runs to whatever
    viewer was listening on the default port. Discovery now needs TP_INTEGRATION_BASE_URL and
    happens inside a fixture, so importing the module must touch no socket at all.
    """
    source = (
        "import socket\n"
        "attempts = []\n"
        "real_connect = socket.socket.connect\n"
        "real_lookup = socket.getaddrinfo\n"
        "def _connect(self, address):\n"
        "    attempts.append(('connect', address))\n"
        "    raise OSError('blocked')\n"
        "def _lookup(host, *rest):\n"
        "    attempts.append(('lookup', host))\n"
        "    raise OSError('blocked')\n"
        "socket.socket.connect = _connect\n"
        "socket.getaddrinfo = _lookup\n"
        "import tests.integration.test_strategy_pipeline as module\n"
        "print('ATTEMPTS', attempts)\n"
        "print('IMPORTED', module.__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", source],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        env=sandboxed_env(TP_INTEGRATION_BASE_URL="http://127.0.0.1:5556"),
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ATTEMPTS []" in result.stdout, result.stdout + result.stderr
    assert "IMPORTED tests.integration.test_strategy_pipeline" in result.stdout


def test_the_integration_module_is_skipped_without_the_opt_in() -> None:
    """No default port: an unset TP_INTEGRATION_BASE_URL skips the module instead of guessing."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rs",
            "-p",
            "no:cacheprovider",
            "tests/integration/test_strategy_pipeline.py",
        ],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        timeout=300,
        # The child runs the repo's suite as its own pytest process, so it builds its
        # own sandbox instead of sharing this session.
        env=sandboxed_env(shares_sandbox=False),
        check=False,
    )
    combined = result.stdout + result.stderr
    assert "TP_INTEGRATION_BASE_URL is not set" in combined, combined
    assert "1 skipped" in combined, combined


def test_a_deselected_integration_test_makes_no_http_call() -> None:
    """``-m "not slow"`` still collects the module; it must not still discover over HTTP."""
    import http.server
    import threading

    hits: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def _record(self) -> None:
            hits.append(self.path)
            body = b"[]"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _record
        do_POST = _record

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-m",
                "not slow",
                "-p",
                "no:cacheprovider",
                "tests/integration/test_strategy_pipeline.py",
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            # Same as the opt-in case above: a pytest child builds its own sandbox.
            env=sandboxed_env(TP_INTEGRATION_BASE_URL=base_url, shares_sandbox=False),
            timeout=300,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    combined = result.stdout + result.stderr
    assert hits == [], combined
    assert "deselected" in combined, combined


# --- the inherited environment and the children a test spawns ---------------------------------- #


def test_a_parent_env_var_outside_the_allowlist_never_reaches_a_test(tmp_path: Path) -> None:
    """S16: the sandbox clears to an allowlist, so an inherited variable is gone.

    The sandbox used to clear only credential-shaped names. Everything else a
    developer exported (or a CI runner set) reached every test and every child a
    test spawned, and a name the allowlist does not carry has no meaning inside
    the suite: either a test sets it itself, or nothing may observe it. The child
    is a real pytest process, so this pin covers the sweep itself and not only
    the helper a test would use.
    """
    result = _run_throwaway_suite(
        tmp_path,
        "import os\n"
        "from pathlib import Path\n"
        "def test_sees_no_inherited_variable():\n"
        "    assert 'TP_SANDBOX_PROBE' not in os.environ\n"
        "def test_home_is_the_session_sandbox():\n"
        "    session_root = Path(os.environ['DATA_DIR']).parent\n"
        "    assert Path(os.environ['HOME']) == session_root / 'home'\n",
        env_extra={"TP_SANDBOX_PROBE": "leaked"},
    )

    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr


@pytest.mark.parametrize(
    "module_name",
    ["live_runner.accounts_env", "scripts.live_smoke"],
    ids=lambda case: str(case),
)
def test_a_subprocess_resolves_the_accounts_env_into_the_session_sandbox(module_name: str) -> None:
    """S16: a child resolves the accounts env to the session sandbox, not the checkout.

    The sandbox patches the module constant in this process only, so a child
    imported the real value and would read the checkout's real credential file.
    The path is printed, never read, so the pin holds in a checkout with or
    without that file. Both packages that define the constant today are pinned,
    because a child's guard wraps modules by file, not by package name.
    """
    from tests.conftest import sandboxed_env

    body = (
        f"import {module_name}\n"
        f"print({module_name}.DEFAULT_ACCOUNTS_ENV)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    resolved = Path(result.stdout.strip())
    assert resolved == ISOLATED_ACCOUNTS_ENV, (
        f"a child resolved the accounts env to {resolved}, not the session sandbox"
        f" {ISOLATED_ACCOUNTS_ENV}"
    )
    assert not resolved.exists(), "the session sandbox file must not exist"


def test_a_child_guard_wraps_every_first_party_module() -> None:
    """The child's accounts-env guard is not a package list.

    The constant lives in ``live_runner`` and ``scripts`` today; a guard that only
    wraps those two packages would resolve the checkout's real path for a constant
    added in another package tomorrow. A module from a third package is pinned here:
    its loader in a sandboxed child is the guard's wrapper, so a future constant in
    that file is patched the day it appears.
    """
    from tests.conftest import sandboxed_env

    expected = suite_conftest._ChildAccountsEnvLoader.__name__
    body = (
        "import shared.constants\n"
        "print('LOADER', type(shared.constants.__loader__).__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"LOADER {expected}" in result.stdout, (
        f"a child did not wrap a first-party module outside live_runner/scripts: "
        f"{result.stdout}{result.stderr}"
    )


def test_a_subprocess_does_not_load_the_repo_dotenv() -> None:
    """S16: a child importing ``shared.constants`` loads the session substitute.

    ``shared.constants`` loads ``<repo>/.env`` at import time. This process
    redirects that load; a child had no redirect and filled its environment from
    the checkout's real file - broker credentials included. The redirect is what
    the child reports, so the pin names the loader a sandboxed child gets rather
    than the raw library call.
    """
    from tests.conftest import sandboxed_env

    body = (
        "import dotenv\n"
        "print('LOADER', dotenv.load_dotenv.__name__)\n"
        "import shared.constants\n"
        "print('IMPORTED', bool(shared.constants.DATA_DIR))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "IMPORTED True" in result.stdout, result.stdout + result.stderr
    assert "LOADER _redirected_load_dotenv" in result.stdout, (
        "a child loads .env through the raw loader: " + result.stdout + result.stderr
    )


def test_a_caller_sitecustomize_runs_after_the_guard(tmp_path: Path) -> None:
    """A caller-provided ``sitecustomize`` runs, but never before the child's guard.

    The shim is first on the child's PYTHONPATH so a stray one cannot pre-empt the audit
    hook, the ``.env`` redirect or the accounts-env guard; a caller that provides one on
    purpose (the golden run's fixture tree) still gets it, run after the guard is installed.
    """
    from tests.conftest import sandboxed_env

    tree = tmp_path / "caller-tree"
    tree.mkdir()
    (tree / "sitecustomize.py").write_text(
        "print('CALLER-SITECUSTOMIZE-RAN')\n",
        encoding="utf-8",
    )
    body = (
        "import dotenv\n"
        "print('LOADER', dotenv.load_dotenv.__name__)\n"
        "import shared.constants\n"
        "print('IMPORTED', bool(shared.constants.DATA_DIR))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(PYTHONPATH=str(tree)),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CALLER-SITECUSTOMIZE-RAN" in result.stdout, (
        "a caller sitecustomize did not run in the sandboxed child: "
        + result.stdout
        + result.stderr
    )
    assert "LOADER _redirected_load_dotenv" in result.stdout, (
        "a caller sitecustomize ran before the guard: " + result.stdout + result.stderr
    )
    assert "IMPORTED True" in result.stdout, result.stdout + result.stderr


def test_a_child_keeps_the_overrides_its_parent_named() -> None:
    """The child's own sweeps keep what the naming parent handed it.

    ``SENTRY_*`` is credential-shaped, so the child's credential sweep drops it - and a
    ``SENTRY_RELEASE`` a test names for its child (the golden run does) is the test's own
    fixture value, not a developer's credential. A sweep that dropped it sent the child
    into git detection to find a release, which is a subprocess the child's own guards
    then refuse.
    """
    from tests.conftest import sandboxed_env

    os.environ["SENTRY_DSN"] = "dummy-not-a-real-dsn"
    try:
        child_env = sandboxed_env(SENTRY_RELEASE="golden-fixture-release")
    finally:
        os.environ.pop("SENTRY_DSN", None)
    # The unnamed one never reaches the child at all: the parent-side construction is the
    # first sweep, and this is the variable the credential guard exists for.
    assert "SENTRY_DSN" not in child_env

    body = "import os\nprint('RELEASE', os.environ.get('SENTRY_RELEASE'))\n"
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=child_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RELEASE golden-fixture-release" in result.stdout, (
        "a child dropped an override its parent named: " + result.stdout + result.stderr
    )


def test_a_child_guard_covers_the_checkout_through_any_spelling(tmp_path: Path) -> None:
    """The child's wrap follows the file, not the spelling of the path it was found through.

    A child reaches the checkout through whatever path entry its PYTHONPATH names - a
    symlink to the repo, an editable install - and a prefix comparison alone would miss
    those, leaving a module's accounts-env constant resolved against the checkout.
    """
    from tests.conftest import sandboxed_env

    link = tmp_path / "checkout-link"
    link.symlink_to(_PROJECT_ROOT, target_is_directory=True)
    expected = suite_conftest._ChildAccountsEnvLoader.__name__
    body = (
        "import shared.constants\n"
        "print('LOADER', type(shared.constants.__loader__).__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(PYTHONPATH=str(link)),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"LOADER {expected}" in result.stdout, (
        f"a child importing through a symlinked checkout root was not guarded: "
        f"{result.stdout}{result.stderr}"
    )


def test_sandboxed_env_marks_and_names_a_sharing_child_together() -> None:
    """The marker and the session directory are one act of ``sandboxed_env()``.

    A child that was marked but not named - or the reverse - would take the wrong branch
    of the sandbox for a reason nobody can see, so the pair is pinned here as well as
    asserted at child startup.
    """
    sharing = suite_conftest.sandboxed_env()
    assert sharing[suite_conftest.CHILD_SANDBOX_ENV_VAR] == suite_conftest.CHILD_SANDBOX_FLAG_VALUE
    assert sharing["TP_TEST_SESSION_ROOT"] == str(suite_conftest._SESSION_ROOT)
    own = suite_conftest.sandboxed_env(shares_sandbox=False)
    # A child that builds its own sandbox still carries the provenance (nonce, session root) -
    # that is what marks it as a child of this session rather than a forged top level - but not
    # the sharing flag, which is what would make it adopt this session's directories.
    assert suite_conftest.CHILD_SANDBOX_ENV_VAR not in own
    assert suite_conftest._child_markers_are_genuine(own)


def test_no_allowlist_entry_is_credential_shaped() -> None:
    """The allowlist must not become a way past the credential sweep.

    An entry added to make a test pass that spells like a credential - a token, a key, a
    DSN, a broker's prefix - would hand every test and every child the variable the sweep
    exists to remove, and a test could then pass against a real account. The documented
    entries are paths and flags; this fails the day one of them stops being one.
    """
    entries = (
        *suite_conftest._SANDBOX_ENV_ALLOWLIST,
        *suite_conftest._SANDBOX_ENV_ALLOWLIST_PREFIXES,
    )
    credential_shaped = [
        name for name in entries if suite_conftest._is_external_credential_env(name)
    ]
    assert credential_shaped == [], (
        "these allowlist entries spell like credentials and would defeat the sweep: "
        + ", ".join(sorted(credential_shaped))
    )


def test_the_child_marker_is_one_spelling_everywhere() -> None:
    """Builder, generated shim and teardown guard read one constant.

    A single-site rename of the marker would leave a sharing child unrecorded - or, worse,
    treated as a parent that removes a session directory still in use. The constant is shared,
    and the shim's generated text is checked against it here.
    """
    marker = suite_conftest.CHILD_SANDBOX_ENV_VAR
    value = suite_conftest.CHILD_SANDBOX_FLAG_VALUE
    shim = (suite_conftest.CHILD_SANDBOX_SHIM_DIR / "sitecustomize.py").read_text(encoding="utf-8")
    assert f'os.environ.get("{marker}") == "{value}"' in shim, (
        "the generated shim reads a different marker than the constant that builds it"
    )
    assert suite_conftest.sandboxed_env()[marker] == value
    assert marker not in suite_conftest.sandboxed_env(shares_sandbox=False)


def test_a_suite_capable_child_fails_closed_when_the_guard_cannot_load(
    tmp_path: Path,
) -> None:
    """#597: a child that can import pytest must not run when the guard cannot load.

    ``sitecustomize`` only prints an exception raised while importing the child
    guards, so before this pin a broken ``tests/conftest.py`` left a venv child
    running with no audit hook, no ``.env`` redirect and no accounts-env guard.
    The shim now exits 70 for that interpreter instead of continuing unguarded.
    """
    broken_repo = tmp_path / "broken-repo"
    (broken_repo / "tests").mkdir(parents=True)
    (broken_repo / "tests" / "conftest.py").write_text(
        "raise ImportError('deliberately broken guard')\n",
        encoding="utf-8",
    )
    env = sandboxed_env()
    env[suite_conftest.CHILD_REPO_ROOT_ENV_VAR] = str(broken_repo)
    completed = subprocess.run(
        [sys.executable, "-c", "print('CHILD-RAN')"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 70, completed.stdout + completed.stderr
    assert "tests/conftest.py failed to load" in completed.stderr
    assert "CHILD-RAN" not in completed.stdout


def test_a_child_without_pytest_fails_closed_when_the_guard_cannot_load(
    tmp_path: Path,
) -> None:
    """#597 design fix: "cannot import pytest" is not the safety property.

    A sandboxed system ``python3`` has no pytest, but it can still import
    ``dotenv`` (a plain apt package on a dev host) and the repo code on
    PYTHONPATH - so with a failed guard import, ``import shared.constants``
    would load the real ``.env`` with no redirect and no audit hook. Every
    sandboxed child whose guard cannot load now exits 70, pytest or not.

    The ``pytest.py`` that raises stands in for the missing package so the pin
    does not depend on which system interpreter runs it: what the pin needs is
    the *guard* import failing, and the stub reaches the child as the caller
    path ``sandboxed_env`` prepends behind the shim.
    """
    broken_repo = tmp_path / "broken-repo"
    (broken_repo / "tests").mkdir(parents=True)
    (broken_repo / "tests" / "conftest.py").write_text(
        "raise ImportError('deliberately broken guard')\n",
        encoding="utf-8",
    )
    no_pytest = tmp_path / "no-pytest"
    no_pytest.mkdir()
    (no_pytest / "pytest.py").write_text(
        "raise ImportError('pytest is unavailable in this interpreter')\n",
        encoding="utf-8",
    )
    env = sandboxed_env(PYTHONPATH=str(no_pytest))
    env[suite_conftest.CHILD_REPO_ROOT_ENV_VAR] = str(broken_repo)
    completed = subprocess.run(
        [sys.executable, "-c", "print('CHILD-RAN')"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 70, completed.stdout + completed.stderr
    assert "tests/conftest.py failed to load" in completed.stderr
    assert "refusing to run unguarded" in completed.stderr
    assert "CHILD-RAN" not in completed.stdout


def test_an_opted_in_child_runs_unguarded_with_a_warning(
    tmp_path: Path,
) -> None:
    """The deliberate exception: ``sandboxed_env(allow_unguarded_child=True)``.

    A test that runs system-python workflow scripts which cannot load the
    guards opts in per call. The child still gets exactly one stderr warning
    naming what it lacks - the audit hook, the ``.env`` redirect and the
    network guard - and then runs, which is what the workflow-step tests
    need. A ``pytest.py`` that raises stands in for the missing package so
    the pin does not depend on which system interpreter CI has: what the pin
    needs is the *guard* import failing, and the stub reaches the child as the
    caller path ``sandboxed_env`` prepends behind the shim.
    """
    broken_repo = tmp_path / "broken-repo"
    (broken_repo / "tests").mkdir(parents=True)
    (broken_repo / "tests" / "conftest.py").write_text(
        "raise ImportError('deliberately broken guard')\n",
        encoding="utf-8",
    )
    no_pytest = tmp_path / "no-pytest"
    no_pytest.mkdir()
    (no_pytest / "pytest.py").write_text(
        "raise ImportError('pytest is unavailable in this interpreter')\n",
        encoding="utf-8",
    )
    env = sandboxed_env(PYTHONPATH=str(no_pytest), allow_unguarded_child=True)
    env[suite_conftest.CHILD_REPO_ROOT_ENV_VAR] = str(broken_repo)
    completed = subprocess.run(
        [sys.executable, "-c", "print('CHILD-RAN')"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "CHILD-RAN" in completed.stdout
    warnings = [
        line
        for line in completed.stderr.splitlines()
        if "tests/conftest.py failed to load" in line
    ]
    assert len(warnings) == 1, completed.stderr
    assert "allow_unguarded_child" in warnings[0]
    assert "unguarded" in warnings[0]


def _broken_guard_env(tmp_path: Path, guard_source: str, **kwargs) -> dict[str, str]:
    broken_repo = tmp_path / "broken-repo"
    (broken_repo / "tests").mkdir(parents=True)
    (broken_repo / "tests" / "conftest.py").write_text(guard_source, encoding="utf-8")
    no_pytest = tmp_path / "no-pytest"
    no_pytest.mkdir()
    (no_pytest / "pytest.py").write_text(
        "raise ImportError('pytest is unavailable in this interpreter')\n",
        encoding="utf-8",
    )
    env = sandboxed_env(PYTHONPATH=str(no_pytest), **kwargs)
    env[suite_conftest.CHILD_REPO_ROOT_ENV_VAR] = str(broken_repo)
    return env


def test_the_unguarded_opt_in_does_not_reach_a_grandchild(tmp_path: Path) -> None:
    """The opt-in covers only the process the test started (#639 pre-mortem).

    An opted-in child that starts another Python process must not hand it an
    unguarded pass: the grandchild's failed guard exits 70 like any other.
    """
    env = _broken_guard_env(
        tmp_path,
        "raise ImportError('deliberately broken guard')\n",
        allow_unguarded_child=True,
    )
    script = (
        "import os, subprocess, sys\n"
        "r = subprocess.run([sys.executable, '-c', 'print(1)'], env=dict(os.environ))\n"
        "print('GRANDCHILD-RC', r.returncode)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "GRANDCHILD-RC 70" in completed.stdout, completed.stdout + completed.stderr


def test_a_guard_that_raises_system_exit_still_fails_closed(tmp_path: Path) -> None:
    """``sys.exit()`` inside the guard is a BaseException: the shim must still
    refuse with exit 70 instead of letting the child exit 0 unguarded."""
    env = _broken_guard_env(tmp_path, "import sys\nsys.exit()\n")
    completed = subprocess.run(
        [sys.executable, "-c", "print('CHILD-RAN')"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 70, completed.stdout + completed.stderr
    assert "CHILD-RAN" not in completed.stdout


def test_a_failed_guard_leaves_no_half_loaded_conftest_behind(
    tmp_path: Path,
) -> None:
    """A guard that dies partway must not stay importable as ``tests.conftest``.

    The shim binds ``sys.modules['tests.conftest']`` before ``exec_module``
    runs, so a guard that raises partway leaves a half-initialised module
    registered under both names. In an opted-in child - the only branch that
    continues past a failed guard - a later ``import tests.conftest`` would
    return that half module instead of re-running the real conftest and
    failing. The shim drops both registrations when the guard import fails.
    """
    broken_repo = tmp_path / "broken-repo"
    (broken_repo / "tests").mkdir(parents=True)
    (broken_repo / "tests" / "conftest.py").write_text(
        "raise ImportError('deliberately broken guard')\n",
        encoding="utf-8",
    )
    no_pytest = tmp_path / "no-pytest"
    no_pytest.mkdir()
    (no_pytest / "pytest.py").write_text(
        "raise ImportError('pytest is unavailable in this interpreter')\n",
        encoding="utf-8",
    )
    env = sandboxed_env(
        PYTHONPATH=str(no_pytest), allow_unguarded_child=True
    )
    env[suite_conftest.CHILD_REPO_ROOT_ENV_VAR] = str(broken_repo)
    completed = subprocess.run(
        [sys.executable, "-c", "import tests.conftest"],
        cwd=str(_PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode != 0, completed.stdout + completed.stderr


def test_the_documented_test_opt_ins_are_on_the_allowlist() -> None:
    """Every variable the docs name as a test opt-in survives the sweep.

    DATABASE_URL and the accounts env are cleared from the environment on purpose; these are
    the opposite - paths and flags a maintainer chose, which the tests read and skip without.
    Dropping one from the allowlist would turn a deliberate opt-in into a silent skip.
    """
    opt_ins = (
        "TP_TEST_OHLCV_DIR",  # AGENTS.md: the dataset-backed strategy runs
        "TP_INTEGRATION_BASE_URL",  # tests/integration: the live-pipeline opt-in
        "TRADING_PRODUCTION_DB",  # the corpus checks against a production copy
        "DIFFERENTIAL_REAL_SLICE_CSV",  # CI's differential slice cache
        "REQUIRE_REAL_DATA_SLICE",  # CI turns a missing slice into a failure
        "PLAYWRIGHT_BROWSERS_PATH",  # a browser install outside the sandbox HOME
        # ohlcv-data-tests.yml: turns the strategies dataset gate's skips
        # into failures for the native-golden step.
        "FAIL_ON_MISSING_DATA",
    )
    for name in opt_ins:
        assert suite_conftest._is_allowlisted_env(name), (
            f"{name} is documented as a test opt-in but is no longer on the allowlist"
        )


def test_a_credential_shaped_override_needs_its_reason() -> None:
    """A credential-shaped override is the shape a leaked real credential would take.

    The redaction tests plant a dummy key in a child on purpose; anything else handing a
    child a credential-shaped variable has to say why in the same call, so the exception is
    a reviewed one and not a convenience.
    """
    from tests.conftest import sandboxed_env

    with pytest.raises(AssertionError, match="credential_override_reason"):
        sandboxed_env(ALPACA_API_KEY="not-a-real-key")
    named = sandboxed_env(
        ALPACA_API_KEY="not-a-real-key",
        credential_override_reason="the leak-guard's own fixture key",
    )
    assert named["ALPACA_API_KEY"] == "not-a-real-key"


def test_every_environment_variable_production_reads_is_accounted_for() -> None:
    """Every env var the platform reads is swept, allowed, or named with its reason.

    A variable that reaches production code reaches every test too. The three ways it can be
    accounted for: the credential sweep clears it, the allowlist keeps it (the documented
    opt-ins and the platform's own paths), or it is on this accepted list with the reason it
    is safe to let through. A new reader adds a name here, and that is where the decision is
    made deliberately rather than by finding out a test silently saw nothing.

    Read from source, not from the environment: the point is the names production *can* read.
    """
    import re

    readers: dict[str, str] = {}
    pattern = re.compile(
        r"(?:os\.environ\.get\(\s*|os\.getenv\(\s*|os\.environ\[\s*)"
        r"([\"\'])([A-Za-z_][A-Za-z0-9_]*)\2"
    )
    packages = (
        "data_tools",
        "live_runner",
        "risk",
        "runner",
        "scheduler",
        "scripts",
        "shared",
        "signal_bots",
        "validation",
        "viewer",
    )
    for package in packages:
        for path in sorted((_PROJECT_ROOT / package).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            source = path.read_text(encoding="utf-8")
            for match in pattern.finditer(source):
                readers.setdefault(match.group(3), f"{package}/{path.name}")
    unaccounted = sorted(
        f"{name} ({readers[name]})"
        for name in readers
        if not suite_conftest._is_external_credential_env(name)
        and not suite_conftest._is_allowlisted_env(name)
        and name not in _ACCEPTED_PRODUCTION_ENV_READS
    )
    assert unaccounted == [], (
        "these production environment variables are neither swept nor allowed nor accepted "
        "with a reason - add each to _ACCEPTED_PRODUCTION_ENV_READS in this file or to the "
        "allowlist, or make it credential-shaped so the sweep clears it:\n  "
        + "\n  ".join(unaccounted)
    )


#: Environment variables production reads that the suite lets through, each with the reason it
#: is safe to: none of them carries a credential, and each is a path, a timeout, a model or
#: tool selection, or a job input the tests set deliberately.
_ACCEPTED_PRODUCTION_ENV_READS = frozenset(
    {
        "APP_ENV",  # the deployment's own name; tests set it where they test it
        "BACKTEST_TIMEOUT_SECONDS",  # the CLI's own timeout
        "COPILOT_CLI_EXECUTABLE",  # which copilot CLI to run
        "COPILOT_CLI_PATH",  # ditto
        "COPILOT_SDK_MODEL",  # model selection
        "CTRADER_CONNECT_BACKOFF_S",  # retry tuning
        "CTRADER_CONNECT_MAX_ATTEMPTS",  # retry tuning
        "CTRADER_VERIFY_ACCOUNT_ID",  # a job's input for the verify script
        "CTRADER_VERIFY_ORDER_ID",  # a job's input for the verify script
        "DISCORD_AUTH_SCHEME",  # per-bot auth scheme selection
        "DISCORD_CHANNEL_ID",  # a channel the tests set themselves
        "DOLT_TIMEOUT_SECONDS",  # dolthub request timeout
        "DUKASCOPY_JNLP_URL",  # the JForex bootstrap URL; the download edge is stubbed
        "DUKASCOPY_LOGIN",  # a Dukascopy demo login; the download edge is stubbed
        "DUKASCOPY_PASSWORD",  # see DUKASCOPY_LOGIN: same stubbing, never a live path
        "DUKASCOPY_USERNAME",  # see DUKASCOPY_LOGIN: same stubbing, never a live path
        "GIT_SHA",  # release detection metadata
        "HF_INTRADAY_COVERAGE_END",  # a dataset's coverage bound
        "JAVA_HOME",  # which JDK the JVM starts from
        "JFOREX_ALLOW_CUSTOM_JVM",  # a 1/0 escape hatch for a custom JVM path
        "JFOREX_CLASSPATH",  # the SDK's own classpath
        "JFOREX_HOME",  # the SDK's home
        "JFOREX_JARS",  # the SDK's jars
        "JFOREX_JVM_PATH",  # which JVM to start
        "JFOREX_TRUSTED_JAVA_HOME",  # the JDK roots a JVM may come from
        "JFOREX_TRUSTED_JAVA_HOMES",  # ditto
        "LEAN_PROJECT_DIR",  # the Lean engine's project directory
        "LOG_LEVEL",  # the log level, which tests set per test
        "MATRIX_ENGINE",  # the matrix runner's engine selection
        "MATRIX_MAX_WORKERS",  # the matrix runner's worker count
        "MATRIX_OUTPUT_DIR",  # the matrix runner's output directory
        "MATRIX_TIMEOUT_SECONDS",  # the matrix runner's timeout
        "PYTHON_BIN",  # which interpreter the matrix runner spawns
        "TRADING_PLATFORM_REPO",  # the repo root the matrix runner works in
        "TRADING_PLATFORM_VERSION",  # release detection metadata
    }
)


def test_the_audit_hook_refuses_a_secret_file_opened_through_os_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``os.open``/``os.openat`` raise the same ``open`` audit event ``open()`` does.

    The guard is on the event, not on the API, so a read that reaches for the lower-level call
    is refused the same way - pinned here, because the event's argument shape is the contract
    and a reader reaching around ``open`` is the obvious next attempt.
    """
    import os as _os

    # An attempt is refused *and* recorded, so the deliberate one here goes into a list this
    # test throws away - exactly as the symlink test below does. Without that the session-end
    # guard would fail a green run for the attempt this pin made on purpose.
    monkeypatch.setattr(suite_conftest, "_REPO_SECRET_OPENS", [])
    with pytest.raises(suite_conftest.SuiteHermeticityViolation, match=r"\.accounts\.env"):
        _os.open(str(REPO_ACCOUNTS_ENV), _os.O_RDONLY)


def test_a_child_never_sees_a_credential_variable_the_sweep_removed() -> None:
    """An allowlist prefix cannot re-admit what the credential sweep removed.

    The CI job's context is allowed through by prefix (``GITHUB_*``), and a token in that
    context - ``GITHUB_TOKEN`` - spells like the credentials the sweep exists to remove. The
    credential sweep runs first, so the name is gone before any allowlist could carry it,
    and this pins the interaction rather than trusting the order.
    """
    from tests.conftest import sandboxed_env

    os.environ["GITHUB_TOKEN"] = "ghp_secret_probe"
    try:
        child_env = sandboxed_env(GITHUB_REPOSITORY="itsjustFred/trading-platform")
    finally:
        os.environ.pop("GITHUB_TOKEN", None)
    # The allowed one the child needs, the credential-shaped one gone.
    assert child_env["GITHUB_REPOSITORY"] == "itsjustFred/trading-platform"
    assert "GITHUB_TOKEN" not in child_env
    assert "GITHUB_TOKEN" not in os.environ

    body = "import os\nprint('TOKEN', os.environ.get('GITHUB_TOKEN'))\n"
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=child_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert "TOKEN None" in result.stdout, result.stdout + result.stderr


def test_a_grandchild_of_a_sandboxed_child_inherits_the_guard() -> None:
    """A child that starts its own child hands the sandbox on, markers included.

    The child's own sweep cleared the marker variables - they are not allowlist names - so a
    grandchild started with the inherited environment (what production code does when a daemon
    or a viewer worker starts one) lost the guard entirely: no ``.env`` redirect, no
    accounts-env isolation, no network refusal. The markers survive the sweep in a child now,
    and the grandchild runs under the same sandbox as its parent.
    """
    from tests.conftest import sandboxed_env

    grandchild = (
        "import live_runner.accounts_env as accounts_env\n"
        "print('ACCOUNTS', accounts_env.DEFAULT_ACCOUNTS_ENV)\n"
        "import dotenv\n"
        "print('LOADER', dotenv.load_dotenv.__name__)\n"
        "import socket\n"
        "try:\n"
        "    socket.getaddrinfo('1.1.1.1', 443)\n"
        "    print('NET', 'REACHED')\n"
        "except Exception as exc:\n"
        "    print('NET', type(exc).__name__)\n"
    )
    child = (
        "import subprocess, sys\n"
        "probe = " + repr(grandchild) + "\n"
        "result = subprocess.run(\n"
        "    [sys.executable, '-c', probe],\n"
        "    capture_output=True, text=True, check=False,\n"
        ")\n"
        "print('GRANDCHILD', result.stdout)\n"
        "raise SystemExit(result.returncode)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", child],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"ACCOUNTS {ISOLATED_ACCOUNTS_ENV}" in result.stdout, (
        "a grandchild resolved the accounts env outside the session sandbox: "
        + result.stdout
        + result.stderr
    )
    assert "LOADER _redirected_load_dotenv" in result.stdout, (
        "a grandchild loaded .env through the raw loader: " + result.stdout + result.stderr
    )
    assert "NET SuiteHermeticityViolation" in result.stdout, (
        "a grandchild reached the network unguarded: " + result.stdout + result.stderr
    )


def test_a_forged_child_marker_does_not_adopt_the_named_session(tmp_path: Path) -> None:
    """A caller can spell the marker variables; only ``sandboxed_env()`` can make them true.

    ``TP_TEST_CHILD_SANDBOX=1 TP_TEST_SESSION_ROOT=<elsewhere> DATA_DIR=<prod>`` in the shell
    would make a top-level run take the child branch, where the data roots are only filled in,
    so the suite would write against a directory the caller named. The marker is genuine only
    with the nonce ``sandboxed_env()`` wrote into the session directory it handed over.
    """
    forged = tmp_path / "forged-session"
    forged.mkdir()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_suite_isolation.py::test_env_data_dir_is_the_conftest_session_dir",
        ],
        cwd=str(_PROJECT_ROOT),
        env={  # sandbox-env: deliberately forged env; the forge is what is under test
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(_PROJECT_ROOT),
            "HOME": str(tmp_path / "home"),
            "DATA_DIR": str(tmp_path / "prod-data"),
            "TP_TEST_CHILD_SANDBOX": "1",
            "TP_TEST_SESSION_ROOT": str(forged),
        },
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == pytest.ExitCode.OK, (
        "a forged child marker made the run adopt the named session: "
        + result.stdout
        + result.stderr
    )


def test_a_forged_child_override_list_is_not_honoured(tmp_path: Path) -> None:
    """The recorded-override list is a handoff, not a caller's input.

    ``TP_TEST_CHILD_ENV=ALPACA_API_KEY ALPACA_API_KEY=dummyA pytest`` would carry the key
    through the suite's own sweep into every test, because both sweeps skip names the list
    records. The list means something only in a process ``sandboxed_env()`` started.
    """
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_suite_isolation.py::test_no_external_credential_env_var_is_set",
        ],
        cwd=str(_PROJECT_ROOT),
        env={  # sandbox-env: deliberately forged env; the forge is what is under test
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(_PROJECT_ROOT),
            "HOME": str(tmp_path / "home"),
            "TP_TEST_CHILD_ENV": "ALPACA_API_KEY",
            "ALPACA_API_KEY": "dummy-not-a-real-key",
        },
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == pytest.ExitCode.OK, (
        "a forged override list carried a credential into the suite: "
        + result.stdout
        + result.stderr
    )


def test_a_sandbox_sharing_child_must_be_finished_by_its_test(tmp_path: Path) -> None:
    """The lifetime contract, enforced: a sharing child still alive at teardown fails.

    A child that shares the session sandbox owns no lifetime of its own - the session
    directory is removed when the pytest process exits - so a test that leaves one running
    is reported rather than allowed to write into a directory about to disappear. The probe
    child sleeps far longer than this test does.
    """
    from tests.conftest import sandboxed_env

    marker = tmp_path / "child-started"
    leak = (
        "import time\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('started')\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", leak],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for _ in range(200):
        if marker.exists():
            break
        time.sleep(0.05)
    assert marker.exists(), "the probe child never started; this pin proves nothing"
    with pytest.raises(pytest.fail.Exception, match="left sandbox-sharing child"):
        suite_conftest.finish_shared_sandbox_children()
    # The enforcement killed it, so this test's own teardown finds nothing left to report.
    assert child.poll() is not None, "the enforcement did not finish the child it reported"


def test_a_child_keeps_a_home_its_parent_named(tmp_path: Path) -> None:
    """A sweep that clobbered a named HOME would fail the test that named it.

    A config-step probe hands its child the HOME its fixture tree lives in; the child's
    own sweep points HOME at the session sandbox by default, and has to step aside for
    the name the parent recorded.
    """
    from tests.conftest import sandboxed_env

    home = tmp_path / "child-home"
    home.mkdir()
    body = "import os\nprint('HOME', os.environ.get('HOME'))\n"
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(HOME=str(home)),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"HOME {home}" in result.stdout, (
        "a child clobbered the HOME its parent named: " + result.stdout + result.stderr
    )


def test_a_self_sandboxing_child_keeps_the_overrides_it_named() -> None:
    """``shares_sandbox=False`` records its overrides too - the child sweeps them itself.

    Such a child runs the repo's suite (or imports this conftest) without the shim, and
    its own sweep still runs: a variable the naming test meant it to see must survive that
    sweep, not only survive the parent's environment construction.
    """
    from tests.conftest import sandboxed_env

    body = (
        "import tests.conftest  # noqa: F401 - importing it runs the sweep this pins\n"
        "import os\n"
        "print('PROBE', os.environ.get('TP_CHILD_PROBE_VAR'))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(shares_sandbox=False, TP_CHILD_PROBE_VAR="named-for-this-child"),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROBE named-for-this-child" in result.stdout, (
        "a self-sandboxing child dropped an override its parent named: "
        + result.stdout
        + result.stderr
    )


def test_a_child_guard_patches_by_value_not_by_name() -> None:
    """The child's guard matches the path an attribute holds, not the attribute's name.

    A future rename of the accounts-env constant to a name without ``ACCOUNTS_ENV`` in it
    would slip past a name filter and leave that child resolving the checkout's real
    credential path. The loader is exercised directly here, on a module-shaped object: the
    patch pass is the same one a real import runs.
    """
    probe = types.ModuleType("probe")
    probe.CREDENTIALS_FILE = REPO_ACCOUNTS_ENV
    probe.REPO_DOTENV = REPO_ENV_FILE
    probe.UNRELATED_PATH = REPO_ACCOUNTS_ENV.parent / "notes.txt"
    probe.NOT_A_PATH = "some string"

    class _NoopLoader:
        def create_module(self, spec: object) -> object:
            return None

        def exec_module(self, module: object) -> None:
            return None

    suite_conftest._ChildAccountsEnvLoader(_NoopLoader()).exec_module(probe)

    assert probe.CREDENTIALS_FILE == ISOLATED_ACCOUNTS_ENV
    assert probe.REPO_DOTENV == ISOLATED_DOTENV_FILE
    assert probe.UNRELATED_PATH == REPO_ACCOUNTS_ENV.parent / "notes.txt"
    assert probe.NOT_A_PATH == "some string"


def test_a_subprocess_refuses_the_network() -> None:
    """S16: the network guard covers a child too, or a call escapes the audit hook.

    The hook is installed in the pytest process only; a child that resolved a
    remote host did so unguarded. The child reports what its lookup raised, so
    the pin holds without this machine (or CI) having network access.
    """
    from tests.conftest import sandboxed_env

    body = (
        "import socket\n"
        "try:\n"
        "    socket.getaddrinfo('api.alpaca.markets', 443)\n"
        "    print('REACHED')\n"
        "except Exception as exc:\n"
        "    print('BLOCKED', type(exc).__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(_PROJECT_ROOT),
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "BLOCKED SuiteHermeticityViolation" in result.stdout, result.stdout + result.stderr


# --- end-to-end: the real pytest process must exit non-zero ----------------------------------- #
#
# The tests above assert that ``pytest_sessionfinish`` mutates a fake session's exit status. That
# does not prove pytest honours the mutation, which is what makes a leak fail CI. These run a real
# pytest process in a throwaway project whose ``tests/conftest.py`` is this file's conftest, so
# ``PROJECT_ROOT`` (and therefore the guarded directories and files) is the throwaway tree.

_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _run_throwaway_suite(
    tmp_path: Path,
    test_source: str,
    extra_args: tuple[str, ...] = (),
    seed_files: dict[str, str] | None = None,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "data").mkdir()
    (project / "logs").mkdir()
    for name, content in (seed_files or {}).items():
        (project / name).write_text(content, encoding="utf-8")
    (project / "tests" / "conftest.py").write_text(
        Path(suite_conftest.__file__).read_text(encoding="utf-8"), encoding="utf-8"
    )
    (project / "tests" / "test_throwaway.py").write_text(test_source, encoding="utf-8")
    # Not sandboxed_env(): the throwaway project's own conftest is the copy under test, and a
    # child shim would pre-load the repo's conftest into the child before pytest loads the
    # copy - the run must exercise the copy exactly as a real run loads it. The inherited
    # environment is already the swept one, and the copy sweeps it again.
    # sandbox-env: throwaway suite loads its own copied conftest
    env = {
        **os.environ,
        "PYTHONPATH": str(_PROJECT_ROOT),
        **(env_extra or {}),
    }
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            *extra_args,
            "tests/test_throwaway.py",
        ],
        cwd=project,
        env=env,  # sandbox-env: the throwaway suite loads its own copied conftest
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


@pytest.mark.parametrize("secret", [".accounts.env", ".env"])
@pytest.mark.parametrize("extra_args", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_real_pytest_process_exits_nonzero_when_a_test_reads_a_repo_secret_file(
    tmp_path: Path, secret: str, extra_args: tuple[str, ...]
) -> None:
    """The guard the audit hook exists for: a real run fails, in one process and across xdist."""
    leak = (
        "from pathlib import Path\n"
        "def test_reads_a_secret_file():\n"
        f"    (Path(__file__).resolve().parents[1] / {secret!r}).read_text(encoding='utf-8')\n"
    )
    result = _run_throwaway_suite(
        tmp_path,
        leak,
        extra_args,
        seed_files={secret: "ALPACA_API_KEY=fake\n"},
    )

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "tried to open the checkout's real credential file" in result.stderr
    assert secret in result.stderr


@pytest.mark.parametrize("secret", [".accounts.env", ".env"])
@pytest.mark.parametrize("extra_args", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_real_pytest_process_exits_nonzero_when_a_test_swallows_the_secret_guard(
    tmp_path: Path, secret: str, extra_args: tuple[str, ...]
) -> None:
    """The audit hook raises inside ``open``, but a broad ``except`` in the code under test
    swallows it - which is why the session-end backstop exists. It must still fail the run in
    one process, and across xdist workers, where only ``workeroutput`` carries the worker's
    findings to the controller (a worker's own ``exitstatus`` is ignored)."""
    leak = (
        "from pathlib import Path\n"
        "def test_swallows_the_guard():\n"
        "    try:\n"
        f"        (Path(__file__).resolve().parents[1] / {secret!r}).read_text(encoding='utf-8')\n"
        "    except Exception:\n"
        "        pass\n"
    )
    result = _run_throwaway_suite(
        tmp_path,
        leak,
        extra_args,
        seed_files={secret: "ALPACA_API_KEY=fake\n"},
    )

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "tried to open the checkout's real credential file" in result.stderr


@pytest.mark.parametrize("extra_args", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_real_pytest_process_exits_nonzero_when_a_test_reaches_the_network(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    """The Alpaca discovery test that made this necessary: it resolved a live host and connected."""
    leak = (
        "import socket\n"
        "def test_reaches_the_network():\n"
        "    socket.getaddrinfo('api.alpaca.markets', 443)\n"
    )
    result = _run_throwaway_suite(tmp_path, leak, extra_args)

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "attempted to reach the network" in result.stderr
    assert "api.alpaca.markets" in result.stderr


@pytest.mark.parametrize("extra_args", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_real_pytest_process_exits_nonzero_when_a_test_writes_the_repo_logs_dir(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    leak = (
        "from pathlib import Path\n"
        "def test_leaks():\n"
        "    (Path(__file__).resolve().parents[1] / 'logs' / 'live-runner.log').write_text('x')\n"
    )
    result = _run_throwaway_suite(tmp_path, leak, extra_args)

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "ERROR: the repo directories" in result.stderr
    assert "created: live-runner.log" in result.stderr
    assert "logs" in result.stderr


@pytest.mark.parametrize("extra_args", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_real_pytest_process_exits_nonzero_when_a_test_writes_the_repo_data_dir(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    leak = (
        "from pathlib import Path\n"
        "def test_leaks():\n"
        "    (Path(__file__).resolve().parents[1] / 'data' / 'backtests.db').write_text('x')\n"
    )
    result = _run_throwaway_suite(tmp_path, leak, extra_args)

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    # #514: the write is refused by the audit hook before it lands, so the
    # directory snapshot never sees a change — the real-DATA_DIR guard is
    # the mechanism that fails this run now.
    assert "tried to write into a real DATA_DIR" in result.stderr
    assert "backtests.db" in result.stderr


@pytest.mark.parametrize("extra_args", [(), ("-n", "2")], ids=["serial", "xdist"])
def test_real_pytest_process_exits_zero_when_nothing_leaves_the_sandbox(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    """The control: a run that touches neither the watched trees nor the network stays green."""
    clean = (
        "import os, socket\n"
        "from pathlib import Path\n"
        "def test_writes_only_to_the_session_dir():\n"
        "    (Path(os.environ['DATA_DIR']) / 'ok.txt').write_text('x')\n"
        "    (Path(os.environ['LOG_DIR']) / 'ok.log').write_text('x')\n"
        "def test_names_localhost_only():\n"
        "    socket.getaddrinfo('localhost', 5556)\n"
    )
    result = _run_throwaway_suite(tmp_path, clean, extra_args)

    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert "ERROR" not in result.stderr


def test_real_pytest_process_runs_the_suite_without_xdist(tmp_path: Path) -> None:
    """``pytest_testnodedown`` is an xdist hookspec, so the conftest must mark it optional.

    Without the marker a plain run - ``-p no:xdist`` while debugging, or an environment whose
    ``dev`` extra was never installed - dies in plugin validation with INTERNALERROR before a
    single test runs.
    """
    clean = (
        "def test_ok():\n"
        "    assert True\n"
    )
    result = _run_throwaway_suite(tmp_path, clean, ("-p", "no:xdist"))

    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert "INTERNALERROR" not in result.stderr
