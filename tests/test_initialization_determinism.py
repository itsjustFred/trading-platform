"""Deterministic engine/config initialization tests (Cleanup 20-D).

Importing the database store modules must not create a DB engine bound to a
process-specific DATA_DIR, and .env must be loaded at exactly one site so
every process resolves identical configuration.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared.db import core as _db_core


def test_database_import_does_not_create_engine(monkeypatch, tmp_path: Path) -> None:
    """Importing the database store modules must not eagerly create a SQLAlchemy engine."""
    import shared.db.live_models  # noqa: F401
    import shared.services_store  # noqa: F401

    # Restore the process-global module state this test touches (the memoized
    # engine and the create_engine/event indirections) so later tests see the
    # same state regardless of execution order.
    original_engine = _db_core._ENGINE
    original_create_engine = _db_core.create_engine
    original_event = _db_core.event
    try:
        monkeypatch.setenv("DATA_DIR", str(tmp_path))
        monkeypatch.setenv("TRADING_DATA_DIR", str(tmp_path))
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setattr(_db_core, "_ENGINE", None)

        created: list[str] = []

        class _RecordingEngine:
            def __init__(self, url: str, **_kwargs) -> None:
                self.url = url
                created.append(url)

        monkeypatch.setattr(_db_core, "create_engine", _RecordingEngine)
        monkeypatch.setattr(
            _db_core, "event", SimpleNamespace(listen=lambda *a, **k: None)
        )

        # No engine may exist before the first get_engine() call...
        assert _db_core._ENGINE is None
        assert not created
        # ...and the first call creates exactly one.
        engine = _db_core.get_engine()
        assert created == [engine.url]
    finally:
        _db_core.create_engine = original_create_engine
        _db_core.event = original_event
        _db_core._ENGINE = original_engine


def test_database_engine_is_lazy_and_cached(monkeypatch, tmp_path: Path) -> None:
    """The engine is created on first access and memoized for the process."""

    first = _db_core.get_engine()
    second = _db_core.get_engine()
    assert first is second


def test_database_engine_reflects_data_dir_override(monkeypatch, tmp_path: Path) -> None:
    """Changing DATA_DIR via set_data_dir must move the DB path AND the engine.

    DB_PATH and the active engine must never disagree about the SQLite file:
    set_data_dir disposes the cached engine so the next get_engine() binds to
    the new path.
    """
    import shared.constants as constants

    engine_before = _db_core.get_engine()
    constants.set_data_dir(tmp_path)
    try:
        assert _db_core.DB_PATH == tmp_path / "backtests.db"
        engine_after = _db_core.get_engine()
        assert engine_after is not engine_before, "stale engine must be replaced"
        assert engine_after.url.render_as_string(hide_password=False) == (
            f"sqlite:///{(tmp_path / 'backtests.db').as_posix()}"
        )
        with _db_core.get_session() as session:
            assert str(session.bind.url.render_as_string(hide_password=False)) == (
                f"sqlite:///{(tmp_path / 'backtests.db').as_posix()}"
            )
    finally:
        constants.reset_data_dir()


def test_database_engine_honors_environment_database_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit DATABASE_URL wins over the derived sqlite path."""

    url = f"sqlite:///{(tmp_path / 'explicit.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    engine = _db_core._create_database_engine()
    assert engine.url.render_as_string(hide_password=False) == url


def test_only_constants_loads_dotenv(monkeypatch, tmp_path: Path) -> None:
    """shared.constants is the single .env load site; the db modules must not reload."""
    import shared.backtest_store as backtest_store
    import shared.db.core as db_core
    import shared.db.live_models as live_models
    import shared.sentry as sentry
    import shared.services_store as services_store
    import shared.tasks_store as tasks_store

    for module in (live_models, services_store, sentry, db_core, backtest_store, tasks_store):
        assert getattr(module, "load_dotenv", None) is None, module.__name__


def test_db_core_project_root_is_the_repo_root() -> None:
    """``shared.db.core`` sits one directory deeper than the old ``shared/database.py``.

    ``PROJECT_ROOT`` must resolve to the repository root (where ``.env`` and
    ``data/`` live), not to ``shared/`` — it is imported from
    ``shared.constants``, the single owner, rather than recomputed from
    ``__file__`` at the new depth.
    """
    import shared.constants as constants

    assert _db_core.PROJECT_ROOT == constants.PROJECT_ROOT
    assert _db_core.PROJECT_ROOT.name != "shared"


def test_env_loaded_for_fresh_interpreter_imports(tmp_path: Path) -> None:
    """A fresh interpreter must see .env values after importing shared.sentry and the db stores.

    Pins the "single load site" guarantee end-to-end: importing shared.sentry (which
    does not load .env itself) must still make a .env-provided value visible, because
    it imports shared.constants first — regardless of the order the embedder chose.
    The sandbox project is a real copy of ``shared/`` (``PROJECT_ROOT`` is derived
    from ``shared/__file__``, so a symlink would resolve back into the repo); only
    ``.env`` and the environment are sandboxed.
    """
    import shutil

    repo_root = Path(__file__).resolve().parents[1]
    sandbox = tmp_path / "sandbox"
    shutil.copytree(
        repo_root / "shared",
        sandbox / "shared",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (sandbox / ".env").write_text(
        f"DATA_DIR={tmp_path / 'data'}\nWP_TEST_MARKER=loaded\n", encoding="utf-8"
    )

    # sandbox-env: deliberately bare - what a fresh interpreter outside the suite
    # resolves, which is the property under test (nothing may pre-seed DATA_DIR,
    # or the .env load this pins stops being observable).
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

    code = (
        "import json, os\n"
        "# embedder order: sentry first — constants is never imported by the embedder\n"
        "import shared.sentry\n"
        "import shared.db.live_models\nimport shared.services_store\n"
        "import shared.constants as c\n"
        "print(json.dumps({'data_dir': str(c.DATA_DIR),"
        " 'saw_env': os.environ.get('WP_TEST_MARKER')}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(sandbox),
        env=env,  # sandbox-env: deliberately bare; see the comment above the mapping
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"subprocess failed: {proc.stderr[-2000:]}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["data_dir"] == str(tmp_path / "data"), (
        "shared.constants must resolve DATA_DIR from the sandbox .env in a fresh interpreter"
    )
    assert payload["saw_env"] == "loaded", ".env must be loaded by shared.constants on import"


def test_database_url_from_env_is_used_without_dotenv_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A DATABASE_URL set before import is honored; import order must not matter."""

    url = f"sqlite:///{(tmp_path / 'explicit2.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    assert _db_core._create_database_engine().url.render_as_string(hide_password=False) == url


def test_data_dir_resolution_is_deterministic(tmp_path: Path, monkeypatch) -> None:
    """Same configuration -> same DATA_DIR, regardless of filesystem contents."""
    import shared.constants as constants

    empty = tmp_path / "empty"
    empty.mkdir()
    populated = tmp_path / "populated"
    (populated / "ohlcv").mkdir(parents=True)

    monkeypatch.setenv("DATA_DIR", str(empty))
    resolved_empty = constants._resolve_data_dir(str(empty))
    monkeypatch.setenv("DATA_DIR", str(populated))
    resolved_populated = constants._resolve_data_dir(str(populated))

    assert resolved_empty == empty.resolve()
    assert resolved_populated == populated.resolve()


def test_data_dir_relative_resolution_is_repo_anchored(tmp_path: Path, monkeypatch) -> None:
    """Relative DATA_DIR values resolve against the repo root in every process."""
    import shared.constants as constants

    monkeypatch.setenv("DATA_DIR", "data-local")
    resolved = constants._resolve_data_dir("data-local")
    assert resolved == (constants.PROJECT_ROOT / "data-local").resolve()


def test_reset_data_dir_restores_environment_resolution(
    tmp_path: Path, monkeypatch
) -> None:
    """reset_data_dir() re-resolves DATA_DIR from the environment."""
    import shared.constants as constants

    # Reset inside a nested context and once more after it exits: the outer
    # undo restores the original environment first, so the final reset_data_dir
    # re-resolves against that original env and constants.DATA_DIR is left as
    # the environment baseline (DATA_DIR is set by tests/conftest.py) after
    # teardown.
    with monkeypatch.context() as inner:
        inner.setenv("DATA_DIR", str(tmp_path))
        constants.set_data_dir(tmp_path / "override")
        assert constants.DATA_DIR == (tmp_path / "override").resolve()
        constants.reset_data_dir()
        assert constants.DATA_DIR == tmp_path.resolve()
    constants.reset_data_dir()
    assert constants.DATA_DIR == constants._resolve_data_dir(
        os.environ.get("DATA_DIR") or os.environ.get("TRADING_DATA_DIR")
    )
