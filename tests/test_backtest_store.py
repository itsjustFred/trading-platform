"""Tests for the ``shared.backtest_store`` save/load facade (S04).

``save`` owns the artifact+SQLite pair with one documented error rule;
``load``/``artifact_path`` are read-only and contained. DB-touching tests run
against the ``isolated_db`` sandbox — never the production database.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

import shared.backtest_store as backtest_store
from shared.backtest_store import (
    BacktestSqlitePersistError,
    artifact_path,
    backtests_dir,
    load,
    load_path,
    save,
)
from shared.models import BacktestMeta, BacktestResult, EquityPoint


def _result(backtest_id: str = "bt-store-test") -> BacktestResult:
    meta = BacktestMeta(
        id=backtest_id,
        created_at=datetime.now(timezone.utc).isoformat(),
        engine="native",
        strategies=["test_strategy"],
        backtest_start="2024-01-01",
        backtest_end="2024-01-31",
        data={"symbols": ["AAPL"], "timeframes": ["1d"]},
        initial_capital=100000.0,
        parameters={},
    )
    return BacktestResult(
        meta=meta,
        stats={"sharpe_ratio": 1.0},
        trades=[],
        equity_curve=[EquityPoint(time="2024-01-02T00:00:00Z", equity=100000.0)],
        drawings=[],
        indicators=[],
    )


def test_save_writes_artifact_and_sqlite_row(isolated_db, tmp_path: Path) -> None:
    """Default path lands under the sandboxed ``backtests_dir()`` and the row
    is readable through ``load_backtest_result``."""
    _database_module, _engine, _data_dir = isolated_db
    result = _result("bt-save-both")

    written = save(result)

    assert written == (backtests_dir() / "bt-save-both.trades.json").resolve()
    assert written.is_file()
    assert backtest_store.load_backtest_result("bt-save-both") is not None


def test_save_explicit_path_and_sqlite_false(isolated_db, tmp_path: Path) -> None:
    """``path=`` wins over the default location; ``sqlite=False`` skips the DB."""
    result = _result("bt-save-path")
    target = tmp_path / "nested" / "custom-name.trades.json"

    written = save(result, path=target, sqlite=False)

    assert written == target.resolve()
    assert target.is_file()
    assert backtest_store.load_backtest_result("bt-save-path") is None


def test_save_sqlite_failure_keeps_artifact_and_raises_typed_error(
    isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented error rule: artifact stays, ``BacktestSqlitePersistError``."""

    def boom(_result: BacktestResult) -> None:
        raise RuntimeError("db is on fire")

    monkeypatch.setattr(backtest_store, "save_result_to_sqlite", boom)
    target = tmp_path / "bt-partial.trades.json"
    result = _result("bt-partial")

    with pytest.raises(BacktestSqlitePersistError):
        save(result, path=target)

    assert target.is_file()


def test_save_artifact_failure_never_touches_sqlite(
    isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An artifact write failure propagates raw and skips the DB write."""
    calls: list[BacktestResult] = []
    monkeypatch.setattr(
        backtest_store, "save_result_to_sqlite", lambda r: calls.append(r)
    )

    result = _result("bt-no-artifact")
    with pytest.raises(OSError):
        # A directory where the file must go: the artifact write fails.
        save(result, path=tmp_path)

    assert calls == []


def test_load_by_id_is_read_only(isolated_db, tmp_path: Path) -> None:
    """``load`` serves the artifact and never creates a SQLite row."""
    base = tmp_path / "backtests"
    result = _result("bt-load-id")
    result.save(base / "bt-load-id.trades.json")

    loaded = load("bt-load-id", backtests_dir=base)

    assert loaded is not None
    assert loaded.meta.id == "bt-load-id"
    assert backtest_store.load_backtest_result("bt-load-id") is None


def test_load_path_by_explicit_path(isolated_db, tmp_path: Path) -> None:
    result = _result("bt-load-path")
    target = tmp_path / "elsewhere" / "named.trades.json"
    result.save(target)

    loaded = load_path(target)

    assert loaded is not None
    assert loaded.meta.id == "bt-load-path"
    # A string is always an id to ``load``, never a path — a path-shaped
    # string is refused by the containment check instead of being read
    # unconstrained.
    assert load(str(target)) is None


def test_load_missing_and_unsafe_ids_return_none(tmp_path: Path) -> None:
    base = tmp_path / "backtests"
    base.mkdir(parents=True)

    assert load("does-not-exist", backtests_dir=base) is None
    for bad_id in ("../escape", "..", "a/b", "id name", ""):
        assert load(bad_id, backtests_dir=base) is None, bad_id


def test_artifact_path_is_contained(tmp_path: Path) -> None:
    base = tmp_path / "backtests"

    assert artifact_path("abc-123_X.Y", backtests_dir=base) == (
        base / "abc-123_X.Y.trades.json"
    ).resolve()
    for bad_id in ("../escape", "..", "a/b", "/etc/passwd", "id name", ""):
        assert artifact_path(bad_id, backtests_dir=base) is None, bad_id


def test_backtests_dir_follows_redirected_data_dir(
    isolated_db, tmp_path: Path
) -> None:
    """``backtests_dir()`` resolves ``shared.db.core.DATA_DIR`` at call time,
    so the ``isolated_db`` sandbox moves it — the frozen ``BACKTESTS_DIR``
    constant cannot."""
    _database_module, _engine, data_dir = isolated_db

    assert backtests_dir() == data_dir / "backtests"
    # The import-time constant cannot follow the per-test redirect.
    assert backtests_dir() != backtest_store.BACKTESTS_DIR
