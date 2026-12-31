"""Guard tests for the shared database-isolation fixture.

``isolated_db`` lives in tests/conftest.py; the rest of the suite relies on its
contract:

- it redirects the database stores at a throwaway SQLite engine, database path
  and data dir, and resets the module-level init flag;
- the redirected engine keeps the production SQLite PRAGMAs (WAL, foreign keys,
  busy timeout) so behavior matches production;
- the real database that the module resolved at import time is never touched;
- module state is restored after the test.

The production database path is frozen at import time, before any fixture can
patch the store modules, so the negative control below compares against the
database the suite would have hit without isolation.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest
from sqlmodel import SQLModel

from shared.db import core as _db_core
from shared.db import models as _db_models

# Captured at import: the unpatched production database location.
REAL_DB_PATH: Path = _db_core.DB_PATH
REAL_ENGINE = _db_core.ENGINE
REAL_DATA_DIR = _db_core.DATA_DIR


def _count_real_backtest_rows() -> int:
    """Row count of the real database, read-only (never creates the file)."""
    if not REAL_DB_PATH.exists():
        return 0
    connection = sqlite3.connect(f"file:{REAL_DB_PATH}?mode=ro", uri=True)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM backtests").fetchone()[0])
    except sqlite3.OperationalError:
        # Real database exists but the table has not been created yet.
        return 0
    finally:
        connection.close()


def test_isolated_db_redirects_module_at_tmp_database(isolated_db, tmp_path: Path) -> None:
    db_module, _engine, data_dir = isolated_db

    # The fixture yields the aggregate namespace standing in for the deleted
    # ``shared.database`` module; it must delegate to the real owners.
    assert db_module.__name__ == "shared.database"
    assert db_module.get_engine is _db_core.get_engine
    assert db_module.DB_PATH == _db_core.DB_PATH
    assert data_dir == tmp_path / "data"
    assert data_dir.exists()

    # The module globals the suite's helpers read must point at the sandbox.
    assert _db_core.ENGINE.url.database == (data_dir / "backtests.db").as_posix()
    assert _db_core.DB_PATH == data_dir / "backtests.db"
    assert _db_core.DATA_DIR == data_dir


def test_isolated_db_writes_stay_out_of_real_database(isolated_db) -> None:
    before = _count_real_backtest_rows()

    record_id = "fixture_isolation_probe"
    with _db_core.get_session() as session:
        session.add(_db_models.BacktestRecord(id=record_id, strategies=["fixture"], engine="native"))
        session.commit()
        from sqlmodel import select

        saved = session.exec(
            select(_db_models.BacktestRecord).where(_db_models.BacktestRecord.id == record_id)
        ).first()

    assert saved is not None, "the write must land in the sandboxed database"
    assert _count_real_backtest_rows() == before, "real database must stay untouched"


def test_isolated_db_attaches_production_sqlite_pragmas(isolated_db) -> None:
    from sqlalchemy import text

    with _db_core.ENGINE.connect() as connection:
        journal_mode = connection.execute(text("PRAGMA journal_mode")).scalar()
        foreign_keys = connection.execute(text("PRAGMA foreign_keys")).scalar()
        busy_timeout = connection.execute(text("PRAGMA busy_timeout")).scalar()

    assert str(journal_mode).lower() == "wal"
    assert foreign_keys == 1
    assert busy_timeout == 30000


def test_isolated_db_supports_bare_init_db(isolated_db) -> None:
    """init_db() inside the fixture must build schema in the sandbox, not real DB."""
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(
            _db_models.BacktestRecord(id="init_db_probe", strategies=["fixture"], engine="native")
        )
        session.commit()

    from sqlalchemy import text

    with _db_core.ENGINE.connect() as connection:
        tables = {
            str(row[0])
            for row in connection.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        }
    assert "backtests" in tables


def test_isolated_db_restores_module_state_after_teardown(restored_db_state, isolated_db) -> None:
    """Patching is active inside the test and undone once the fixture tears down."""
    assert _db_core.ENGINE is not REAL_ENGINE
    assert _db_core.DB_PATH != REAL_DB_PATH
    assert _db_core.DATA_DIR != REAL_DATA_DIR


def test_grid_tester_sqlite_tests_do_not_use_bare_init_db() -> None:
    """tests/test_grid_tester_sqlite.py must run on the isolated_db fixture (B-32).

    A bare ``init_db()`` there writes permanent rows into the production
    database that the module resolved at import time.
    """
    source = Path(__file__).parent.joinpath("test_grid_tester_sqlite.py").read_text()
    assert "isolated_db" in source, "grid tester sqlite tests must opt into isolated_db"
    # Any top-level (0-indent) statement that merely calls init_db() is a bare
    # production write. Calls nested deeper (e.g. under `with _db_core.get_session()`)
    # still operate on the sandbox the test opted into.
    bare_calls = [
        line
        for line in source.splitlines()
        if line.strip() == "init_db()" and line == line.lstrip()
    ]
    assert bare_calls == [], f"bare init_db() found outside fixture usage: {bare_calls}"


def test_live_database_namespace_rejects_patches(monkeypatch) -> None:
    """The aggregate namespace delegates reads to owner modules; a patch on it
    would reach no production code, so writes must raise instead of passing
    vacuously."""
    from tests.conftest import _live_database_namespace

    namespace = _live_database_namespace()
    fake = lambda *args, **kwargs: None  # noqa: E731
    with pytest.raises(AssertionError, match="owning module"):
        monkeypatch.setattr(namespace, "save_live_signal", fake)
    with pytest.raises(AssertionError, match="owning module"):
        delattr(namespace, "save_live_signal")


@pytest.fixture
def restored_db_state():
    """Assert ``isolated_db`` restored module state after its own teardown.

    Listed before ``isolated_db`` so pytest finalizes it *after* that fixture
    has already restored the production module attributes.
    """
    yield
    assert _db_core.ENGINE is REAL_ENGINE
    assert _db_core.DB_PATH == REAL_DB_PATH
    assert _db_core.DATA_DIR == REAL_DATA_DIR


def _database_content(path: Path) -> tuple[list[tuple], object, int]:
    """Schema objects, journal mode and the number of rows in all tables."""
    with contextlib.closing(sqlite3.connect(path)) as connection:
        schema = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        journal = connection.execute("PRAGMA journal_mode").fetchone()
        rows = sum(
            connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            for kind, name, *_ in schema
            if kind == "table"
        )
    return schema, journal, rows


def test_the_copied_schema_is_the_one_create_all_builds(isolated_db, tmp_path):
    """The sandbox starts from a copied file; it must be what the models describe."""
    reference = tmp_path / "reference.db"
    engine = _db_core.create_engine(f"sqlite:///{reference}")
    _db_core.event.listen(engine, "connect", _db_core._configure_sqlite_connection)
    SQLModel.metadata.create_all(engine)
    engine.dispose()

    expected = _database_content(reference)
    assert expected[0]
    assert _database_content(tmp_path / "data" / "backtests.db") == expected


def test_a_model_registered_after_the_first_copy_gets_its_table(request):
    """The template belongs to one set of tables, not to the whole session."""
    from sqlalchemy import Column, Integer, Table, inspect

    late = Table("late_probe", SQLModel.metadata, Column("id", Integer, primary_key=True))
    try:
        _, engine, _ = request.getfixturevalue("isolated_db")
        assert "late_probe" in inspect(engine).get_table_names()
    finally:
        SQLModel.metadata.remove(late)
