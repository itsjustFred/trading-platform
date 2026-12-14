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
    import_artifact,
    load,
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


def test_import_artifact_writes_row_only_when_missing(isolated_db, tmp_path: Path) -> None:
    """The explicit JSON→SQLite back-fill: idempotent, never re-writes a row.

    A runner child writes the artifact and the SQLite row in two steps; when
    its row write fails (a locked database under contention) the artifact is
    the only copy left, and the run still succeeded — so the write path (never
    a read) imports it. A row that already exists is left alone: it is the
    authoritative copy, and an import must not overwrite database-side edits
    or re-write a row the child wrote correctly.
    """
    result = _result("bt-import")
    result.save(backtests_dir() / "bt-import.trades.json")

    assert import_artifact(result) is True
    assert backtest_store.load_backtest_result("bt-import") is not None

    assert import_artifact(result) is False

    edited = _result("bt-import")
    edited.stats = {"sharpe_ratio": 9.0}
    assert import_artifact(edited) is False
    reloaded = backtest_store.load_backtest_result("bt-import")
    assert reloaded is not None
    assert reloaded.stats["sharpe_ratio"] == 1.0


def test_import_artifact_ignores_a_blank_id(isolated_db) -> None:
    """Nothing to import without an id: a no-op, not a crash."""
    result = _result("bt-blank")
    result.meta.id = "   "

    assert import_artifact(result) is False


def test_load_by_meta_id_after_a_cli_named_artifact_fails_its_row(
    isolated_db, tmp_path: Path
) -> None:
    """The known id\u2194filename divergence, pinned so it cannot regress silently.

    ``runner.cli run`` names the artifact ``{strategy}_{ts}.trades.json``
    while ``meta.id`` is ``native-{strategy}-{ts}``, so a run whose SQLite
    write failed leaves a JSON artifact that ``artifact_path(meta.id)`` does
    not resolve: ``load(meta.id)`` returns ``None`` and the detail route 404s.
    That is pre-existing (the contained fallback on ``main`` resolved the same
    ``{id}.trades.json`` filename), and the viewer's run task is unaffected
    because it parses the "Saved to:" line and loads by the *filename* stem
    then imports under ``meta.id``.

    What this test guards is the other half: importing the artifact \u2014 as the
    run task does \u2014 writes the row under ``meta.id``, after which
    ``load_backtest_result(meta.id)`` (the DB-first read the viewer performs)
    serves it. So a viewer-launched run stays visible, while a direct
    by-id artifact lookup for a *CLI-named* file is the documented gap.
    """
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True)
    result = _result("native-demo-20240101-000000")
    cli_named = backtests_dir / "demo_20240101-000000.trades.json"
    result.save(cli_named)

    assert load("native-demo-20240101-000000", backtests_dir=backtests_dir) is None

    # The run/write path imports it (idempotent), which is what keeps a
    # viewer-launched run visible when its own row write failed.
    assert import_artifact(result) is True
    loaded = backtest_store.load_backtest_result("native-demo-20240101-000000")
    assert loaded is not None
    assert loaded.meta.id == "native-demo-20240101-000000"


def test_import_artifact_under_concurrent_calls(isolated_db, tmp_path: Path) -> None:
    """Concurrent imports of one id write exactly one row and never raise.

    The existence check and the write share a transaction
    (``only_if_absent``), so the second caller blocks on the first one's
    lock and then sees the row. The outcome is what matters: one row, the
    first writer's data, no exception out of the loser.
    """
    import threading

    result = _result("bt-concurrent")
    result.save(backtests_dir() / "bt-concurrent.trades.json")

    outcomes: list[bool] = []
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def _import() -> None:
        try:
            start.wait(timeout=10)
            outcomes.append(import_artifact(result))
        except BaseException as exc:  # noqa: BLE001 - recorded, not swallowed
            errors.append(exc)

    workers = [threading.Thread(target=_import) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)

    assert errors == []
    assert sorted(outcomes) == [False, True], outcomes
    assert backtest_store.load_backtest_result("bt-concurrent") is not None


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


def test_sqlite_row_restores_runtime_defaults_when_unset(
    isolated_db, tmp_path: Path
) -> None:
    """A row written with default runtime values must restore those defaults.

    ``_backtest_meta_from_record`` hardcodes a fallback per runtime field, and
    the round-trip test above only sets non-defaults. A drift in one of those
    fallbacks (e.g. ``modeling_resolution`` becoming ``"tick"``) silently
    changes the fill model of every DB-first optimization of such a base.
    """
    written = _result("bt-runtime-defaults")
    save(written, backtests_dir=tmp_path)

    row_loaded = backtest_store.load_backtest_result("bt-runtime-defaults")
    assert row_loaded is not None

    for name in (
        "modeling_resolution",
        "signal_exit_fill",
        "allow_fallback_stop",
        "reject_missing_stop",
        "require_explicit_column_roles",
    ):
        assert getattr(row_loaded.meta, name) == getattr(written.meta, name), name


def test_sqlite_row_written_before_the_runtime_keys_restores_their_defaults(
    isolated_db, tmp_path: Path
) -> None:
    """A row saved before #666 has no ``currency``/``duration_days``/
    ``total_bars`` in its ``_backtest_config`` snapshot; it restores the
    pre-#666 defaults (``USD``, ``0``, ``0``), not whatever a later edit of
    the fallbacks would make up (#681)."""
    from sqlalchemy.orm.attributes import flag_modified

    from shared.db.core import get_session
    from shared.db.models import BacktestRecord

    written = _result("bt-pre-666-row")
    written.meta.currency = "EUR"
    written.meta.duration_days = 69
    written.meta.total_bars = 500
    save(written, backtests_dir=tmp_path)

    with get_session() as session:
        record = session.get(BacktestRecord, "bt-pre-666-row")
        assert record is not None
        data = dict(record.data)
        runtime = dict(data["_backtest_config"])
        for key in ("currency", "duration_days", "total_bars"):
            runtime.pop(key)
        data["_backtest_config"] = runtime
        record.data = data
        flag_modified(record, "data")
        session.add(record)
        session.commit()

    row_loaded = backtest_store.load_backtest_result("bt-pre-666-row")
    assert row_loaded is not None
    assert row_loaded.meta.currency == "USD"
    assert row_loaded.meta.duration_days == 0
    assert row_loaded.meta.total_bars == 0


def test_sqlite_row_round_trips_every_runtime_meta_field(
    isolated_db, tmp_path: Path
) -> None:
    """A new runtime field on ``BacktestMeta`` must reach BOTH stores.

    The optimizer loads the base DB-first (#655/#666), so a field added to
    the meta but missed in the ``_backtest_config`` snapshot (``save``) and
    in ``_backtest_meta_from_record`` would silently serve the restore
    default where the artifact still carries the real value — trials
    replayed under a different fill/stop/sizing model than the base ran
    with. Enumerating the dataclass fields makes the NEXT such field fail
    here instead of in a live optimization.
    """
    import dataclasses

    written = _result("bt-runtime-roundtrip")
    written.meta.risk_per_trade_pct = 0.02
    written.meta.max_position_exposure_pct = 0.05
    written.meta.max_leverage = 3.0
    written.meta.modeling_resolution = "open_close"
    written.meta.signal_exit_fill = "next_open"
    written.meta.allow_fallback_stop = False
    written.meta.reject_missing_stop = True
    written.meta.require_explicit_column_roles = True
    written.meta.currency = "EUR"
    written.meta.duration_days = 69
    written.meta.total_bars = 500
    written.meta.notes = "round-trip"
    written.meta.tags = ["tag-a"]
    written.meta.parameters = {"window": 10}

    save(written, backtests_dir=tmp_path)
    row_loaded = backtest_store.load_backtest_result("bt-runtime-roundtrip")
    artifact_loaded = load("bt-runtime-roundtrip", backtests_dir=tmp_path)
    assert row_loaded is not None
    assert artifact_loaded is not None

    for field in dataclasses.fields(BacktestMeta):
        name = field.name
        row_value = getattr(row_loaded.meta, name)
        artifact_value = getattr(artifact_loaded.meta, name)
        written_value = getattr(written.meta, name)
        if name == "data":
            # The row adds the `_backtest_config` runtime snapshot under
            # meta.data; everything else must come back verbatim.
            assert artifact_value == {
                key: value for key, value in row_value.items() if key != "_backtest_config"
            }, name
            continue
        if name == "created_at":
            # The row normalizes the timestamp through a SQL column —
            # compare instants, not spellings.
            assert datetime.fromisoformat(str(row_value)) == datetime.fromisoformat(
                str(artifact_value)
            ) == datetime.fromisoformat(str(written_value)), name
            continue
        assert row_value == artifact_value == written_value, name

    # Every field the optimizer's runtime config READS must be in the
    # snapshot `save` writes (the reader is the snapshot's consumer; `rules`
    # comes from `meta.data`). A runtime read added without a snapshot key
    # fails here instead of silently serving a restore default.
    import runner.optimizer as optimizer_module

    runtime = optimizer_module._runtime_config_from_base_result(row_loaded)
    assert set(runtime) - {"rules"} <= set(row_loaded.meta.data["_backtest_config"])
