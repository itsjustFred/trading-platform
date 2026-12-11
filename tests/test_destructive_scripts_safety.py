"""Safety guards for the destructive ops scripts (Cleanup 20-C).

Both scripts destroy large portions of the research corpus, so they must be
dry-run by default, require an explicit confirmation, keep a restorable backup
and swap the new state in atomically.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlmodel import select

import shared.backtest_store as _backtest_store
from shared.db import core as _db_core
from shared.db import models as _db_models
from shared.models import BacktestMeta, BacktestResult, Trade, TradeExit


@pytest.fixture
def isolated_db(monkeypatch, tmp_path: Path):
    engine = _db_core.create_engine(
        f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    monkeypatch.setattr(_db_core, "ENGINE", engine)
    monkeypatch.setattr(_db_core, "DATA_DIR", tmp_path)
    monkeypatch.setattr(_db_core, "_DB_INITIALIZED", False)
    from tests.conftest import _live_database_namespace

    yield _live_database_namespace()
    engine.dispose()


def _result(backtest_id: str) -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id=backtest_id,
            created_at=datetime.now(UTC).isoformat(),
            engine="vectorbt",
            strategies=["demo_strategy"],
            backtest_start="2024-01-01",
            backtest_end="2024-02-01",
            data={"symbols": ["EURUSD"], "timeframes": ["1h"], "source": "demo"},
            initial_capital=100_000.0,
            parameters={},
            tags=[],
            notes="",
        ),
        stats={"total_trades": 1},
        trades=[
            Trade(
                id=1,
                symbol="EURUSD",
                direction="LONG",
                entry_time="2024-01-02T00:00:00Z",
                entry_price=1.1,
                quantity=1.0,
                pnl=10.0,
                exits=[
                    TradeExit(
                        time="2024-01-03T00:00:00Z",
                        price=1.2,
                        quantity=1.0,
                        pnl=10.0,
                    )
                ],
            )
        ],
        equity_curve=[],
    )


def _seed_corpus(database, tmp_path: Path) -> Path:
    _db_core.init_db()
    _backtest_store.save_result_to_sqlite(_result("bt-seed"))
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    (backtests_dir / "bt-seed.trades.json").write_text(
        json.dumps(_result("bt-seed").to_dict()), encoding="utf-8"
    )
    return backtests_dir


# ─── scripts/regenerate_backtests.py ─────────────────────────────────────────


def test_existing_db_path_prefers_absolute_engine_url(monkeypatch, tmp_path):
    from scripts import regenerate_backtests as script

    db_file = tmp_path / "engine.db"
    db_file.touch()
    engine = _db_core.create_engine(f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setattr(_db_core, "ENGINE", engine)

    assert script._existing_db_path() == db_file.resolve()
    engine.dispose()


def test_existing_db_path_resolves_a_symlinked_database(monkeypatch, tmp_path):
    """The script resolves through ``database_file_for_url``, so a symlinked
    ``DATABASE_URL`` file selects the same real path the daemon's lock does."""
    from scripts import regenerate_backtests as script
    from shared.db.core import database_file_for_url

    target = tmp_path / "real" / "backtests.db"
    target.parent.mkdir()
    target.touch()
    link = tmp_path / "link.db"
    link.symlink_to(target)

    engine = _db_core.create_engine(f"sqlite:///{link.as_posix()}")
    monkeypatch.setattr(_db_core, "ENGINE", engine)

    assert script._existing_db_path() == database_file_for_url(
        f"sqlite:///{link.as_posix()}"
    )
    assert script._existing_db_path() == target.resolve()
    engine.dispose()


def test_sqlite_backup_uses_online_backup_api(tmp_path, monkeypatch):
    from scripts import regenerate_backtests as script

    db_path = tmp_path / "backtests.db"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE backtests (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO backtests (id) VALUES ('bt-seed')")

    backed_up_from: list[Path] = []
    real_connect = sqlite3.connect

    class _TrackingConnection:
        """Wrap a real connection so ``backup`` calls can be observed."""

        def __init__(self, path: Path):
            self._connection = real_connect(path)

        def backup(self, target, **kwargs):
            backed_up_from.append(db_path)
            return self._connection.backup(target, **kwargs)

        def execute(self, *args, **kwargs):
            return self._connection.execute(*args, **kwargs)

        def commit(self):
            return self._connection.commit()

        def close(self):
            return self._connection.close()

    def tracking_connect(path, *args, **kwargs):
        if Path(path) == db_path and not args and not kwargs:
            return _TrackingConnection(Path(path))
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(script.sqlite3, "connect", tracking_connect)

    destination = script._dump_sqlite_backup(db_path, backup_dir)

    assert destination == backup_dir / "backtests.db"
    assert backed_up_from == [db_path], "snapshot must use the sqlite online backup API"
    with sqlite3.connect(destination) as restored:
        rows = restored.execute("SELECT id FROM backtests").fetchall()
    assert rows == [("bt-seed",)]


def test_sqlite_backup_survives_persisted_wal_content(tmp_path):
    from scripts import regenerate_backtests as script

    db_path = tmp_path / "backtests.db"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE backtests (id TEXT PRIMARY KEY)")
    connection.execute("INSERT INTO backtests (id) VALUES ('bt-seed')")
    connection.commit()
    # The commit above lives in <db>-wal until the last connection closes; a raw
    # file copy taken while the writer is still open misses it.
    assert (tmp_path / "backtests.db-wal").stat().st_size > 0
    open_writer = sqlite3.connect(db_path)

    try:
        destination = script._dump_sqlite_backup(db_path, backup_dir)
    finally:
        open_writer.close()
        connection.close()

    with sqlite3.connect(destination) as restored:
        rows = restored.execute("SELECT id FROM backtests").fetchall()
    assert rows == [("bt-seed",)]
    assert not (backup_dir / "backtests.db-wal").exists()


def test_existing_db_path_refuses_non_sqlite_engine_url(monkeypatch):
    from scripts import regenerate_backtests as script

    engine = SimpleNamespace(
        url="postgresql://user:pass@localhost/trading",
        dialect=SimpleNamespace(name="postgresql"),
    )
    monkeypatch.setattr(_db_core, "ENGINE", engine)

    with pytest.raises(SystemExit, match="not a SQLite"):
        script._existing_db_path()


@pytest.mark.parametrize(
    ("url", "match"),
    [
        ("sqlite://", "no SQLite file path"),
        ("sqlite:///:memory:", "in-memory SQLite database"),
    ],
)
def test_existing_db_path_refuses_sqlite_url_without_file(monkeypatch, url, match):
    from scripts import regenerate_backtests as script

    engine = _db_core.create_engine(url)
    monkeypatch.setattr(_db_core, "ENGINE", engine)

    with pytest.raises(SystemExit, match=match):
        script._existing_db_path()
    engine.dispose()


def test_existing_db_path_resolves_a_relative_sqlite_url_like_the_engine(
    monkeypatch, tmp_path
):
    """``database_file_for_url`` resolves a relative path against the cwd,
    exactly where the engine opens it - the script must name that file, not
    refuse it."""
    from scripts import regenerate_backtests as script

    monkeypatch.chdir(tmp_path)
    (tmp_path / "relative.db").touch()
    engine = _db_core.create_engine("sqlite:///relative.db")
    monkeypatch.setattr(_db_core, "ENGINE", engine)

    assert script._existing_db_path() == (tmp_path / "relative.db").resolve()
    engine.dispose()


def test_existing_db_path_refuses_missing_sqlite_file(monkeypatch, tmp_path):
    from scripts import regenerate_backtests as script

    missing = tmp_path / "missing.db"
    engine = _db_core.create_engine(f"sqlite:///{missing.as_posix()}")
    monkeypatch.setattr(_db_core, "ENGINE", engine)

    with pytest.raises(SystemExit, match="does not exist"):
        script._existing_db_path()
    engine.dispose()


def test_regenerate_refuses_non_sqlite_engine_before_backup_or_purge(
    monkeypatch, tmp_path
):
    from scripts import regenerate_backtests as script

    engine = SimpleNamespace(
        url="postgresql://user:pass@localhost/trading",
        dialect=SimpleNamespace(name="postgresql"),
    )
    monkeypatch.setattr(_db_core, "ENGINE", engine)
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(
        script, "init_db", lambda: pytest.fail("init_db must not run for a non-SQLite engine")
    )
    monkeypatch.setattr(
        script,
        "_snapshot_corpus",
        lambda *_args: pytest.fail("backup must not run for a non-SQLite engine"),
    )
    monkeypatch.setattr(
        script,
        "_purge_sqlite_backtests",
        lambda: pytest.fail("SQLite purge must not run for a non-SQLite engine"),
    )
    monkeypatch.setattr(
        script,
        "_purge_json_backtests",
        lambda *_args: pytest.fail("JSON purge must not run for a non-SQLite engine"),
    )

    with pytest.raises(SystemExit, match="not a SQLite"):
        script.regenerate(
            dry_run=False,
            assume_yes=True,
            backup_dir=tmp_path / "backup",
        )


def _write_sizing_strategy(tmp_path: Path, parameters: dict) -> Path:
    strategy_dir = tmp_path / "strategies" / "sized_demo"
    strategy_dir.mkdir(parents=True)
    strategy_path = strategy_dir / "sized_demo.py"
    strategy_path.write_text(
        "STRATEGY_META = {"
        f"'name': 'sized_demo', 'parameters': {parameters!r}"
        "}\n",
        encoding="utf-8",
    )
    return strategy_path


def test_restore_json_backups_targets_the_stores_own_corpus_dir(
    isolated_db, monkeypatch, tmp_path
):
    """The restore resolves its target the same way the purge did.

    A ``data_dir / "backtests"`` join would drift from the store's
    ``BACKTESTS_DIR`` for the live root, and the restore *unlinks* what the
    snapshot does not name — so a drifted root would delete live artifacts.
    """
    from scripts import regenerate_backtests as script

    # The layout rule, and the same one the store applies to its own
    # DATA_DIR — the two agree, which is what keeps the restore pointed at
    # the corpus the snapshot and the purge actually wrote.
    assert script._corpus_json_dir(script.DATA_DIR) == Path(script.DATA_DIR) / "backtests"
    assert script._corpus_json_dir(script.DATA_DIR) == script.BACKTESTS_DIR

    other = tmp_path / "other-data"
    other.mkdir(parents=True, exist_ok=True)
    assert script._corpus_json_dir(other) == other.resolve() / "backtests"


def test_restore_json_backups_removes_artifacts_the_snapshot_never_had(
    isolated_db, monkeypatch, tmp_path
):
    """The opt-in sweep drops what the snapshot never had.

    ``drop_unsnapshotted`` is passed only from ``_restore_empty_run``, where
    the purge ran first so anything left in the corpus was written by the
    failed run. A manual restore must not get it (see
    ``test_manual_restore_keeps_post_snapshot_artifacts``).
    """
    from scripts import regenerate_backtests as script

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True)
    backup_dir = tmp_path / "backup"
    (backup_dir / "backtests").mkdir(parents=True)
    (backup_dir / "backtests" / "bt-seed.trades.json").write_text("{}", encoding="utf-8")
    (backtests_dir / "bt-seed.trades.json").write_text("{}", encoding="utf-8")
    # Written after the snapshot: a failed strategy's leftover artifact.
    (backtests_dir / "bt-failed-orphan.trades.json").write_text("{}", encoding="utf-8")

    restored = script._restore_json_backups(
        backtests_dir, backup_dir, drop_unsnapshotted=True
    )

    assert restored == 1
    assert sorted(path.name for path in backtests_dir.glob("*.trades.json")) == [
        "bt-seed.trades.json"
    ]


def test_manual_restore_keeps_post_snapshot_artifacts(isolated_db, monkeypatch, tmp_path):
    """The documented manual restore must not unlink artifacts made since the snapshot.

    ``restore_backups`` is the manual entry point (the module docstring names
    it), and an operator may restore an *older* snapshot days after the fact.
    Every backtest created since then has its JSON artifact deleted from SQLite
    by the SQLite half of the restore, so the artifact is the last copy — a
    blanket unlink there is permanent data loss, and it is not needed: the
    regeneration purge runs before the snapshot, so ``_restore_empty_run`` is
    the only caller that needs the corpus emptied, and it passes the opt-in
    sweep instead.
    """
    from scripts import regenerate_backtests as script

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True)
    backup_dir = tmp_path / "backup"
    (backup_dir / "backtests").mkdir(parents=True)
    (backup_dir / "backtests" / "bt-old.trades.json").write_text("{}", encoding="utf-8")
    # Created after the snapshot was taken.
    (backtests_dir / "bt-new-since-snapshot.trades.json").write_text("{}", encoding="utf-8")

    sqlite_restored, json_restored = script.restore_backups(
        backup_dir, data_dir=tmp_path
    )

    assert (sqlite_restored, json_restored) == (0, 1)
    # The post-snapshot artifact survives, and the snapshot's file is back.
    assert sorted(path.name for path in backtests_dir.glob("*.trades.json")) == [
        "bt-new-since-snapshot.trades.json",
        "bt-old.trades.json",
    ]


def test_restore_empty_run_sweeps_artifacts_the_snapshot_never_had(
    isolated_db, monkeypatch, tmp_path
):
    """The automatic restore of a fully failed run does empty the corpus.

    The purge already ran, so anything still in ``BACKTESTS_DIR`` at that
    point was written by the run that just failed and is not in the snapshot.
    That is the one caller allowed to drop it.
    """
    from scripts import regenerate_backtests as script

    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True)
    (backtests_dir / "bt-failed-orphan.trades.json").write_text("{}", encoding="utf-8")

    swept = script._restore_json_backups(
        backtests_dir,
        tmp_path / "no-such-backup",
        drop_unsnapshotted=True,
    )

    assert swept == 0
    assert list(backtests_dir.glob("*.trades.json")) == []


def test_regenerate_sqlite_failure_leaves_no_orphan_artifact(
    isolated_db, monkeypatch, tmp_path
):
    """A SQLite failure after the artifact write must leave no orphan JSON.

    The store writes the artifact first, so a failing SQLite write raises
    ``BacktestSqlitePersistError`` with the artifact already on disk. The
    script counts the strategy as failed — and must remove the artifact it
    just wrote, or the run reports a failure while the next startup
    migration imports that same artifact as a backtest.
    """
    from scripts import regenerate_backtests as script

    backtests_dir = tmp_path / "backtests"
    strategy_path = _write_sizing_strategy(tmp_path, {})

    monkeypatch.setattr(script, "get_engine", lambda _name: object())
    monkeypatch.setattr(script, "build_backtest_config", lambda request, *, engine=None: object())
    monkeypatch.setattr(script, "compute_stats_for_result", lambda _result: {})

    class _FakeEngine:
        def validate_config(self, _config):
            return []

        def run(self, _config, _strategy_path):
            return _result("native-sized-demo-20240101-000000")

    monkeypatch.setattr(script, "get_engine", lambda _name: _FakeEngine())

    def boom(_result):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(_backtest_store, "save_result_to_sqlite", boom)

    entry = {
        "engine": "native",
        "strategy": "sized_demo",
        "symbol": "EURUSD",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-01-31",
    }
    with pytest.raises(script.BacktestRunError, match="sized_demo: run failed"):
        script._run_strategy(
            entry,
            strategy_path,
            data_dir=tmp_path,
            backtests_dir=backtests_dir,
        )

    assert list(backtests_dir.glob("*.trades.json")) == []


@pytest.mark.parametrize(
    ("parameters", "expected_risk_pct"),
    [
        ({}, 0.01),
        ({"fixed_risk_amount": 500.0}, None),
        ({"Fixed_Risk_Amount": 500.0}, None),
        ({"fixed_risk_amount": 0.0}, 0.01),
        ({"fixed_risk_amount": "0"}, 0.01),
        ({"risk_per_trade_pct": 0.02}, 0.01),
    ],
)
def test_regenerate_sizing_fallback_only_when_engine_declares_none(
    monkeypatch, tmp_path, parameters, expected_risk_pct
):
    from scripts import regenerate_backtests as script

    strategy_path = _write_sizing_strategy(tmp_path, parameters)
    captured = {}

    def fake_build_backtest_config(request, *, engine=None):
        captured["request"] = request
        raise script.BacktestRunError("captured request")

    monkeypatch.setattr(script, "get_engine", lambda _name: object())
    monkeypatch.setattr(script, "build_backtest_config", fake_build_backtest_config)

    entry = {
        "engine": "native",
        "strategy": "sized_demo",
        "symbol": "EURUSD",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-01-31",
    }
    with pytest.raises(script.BacktestRunError, match="captured request"):
        script._run_strategy(
            entry,
            strategy_path,
            data_dir=tmp_path,
            backtests_dir=tmp_path / "backtests",
        )

    assert captured["request"].risk_per_trade_pct == expected_risk_pct


def test_regenerate_sizing_fallback_ignores_non_native_fixed_risk(
    monkeypatch, tmp_path
):
    """Parameter sizing is native-only; a non-native engine entry reads only
    config.risk_per_trade_pct."""
    from scripts import regenerate_backtests as script

    strategy_path = _write_sizing_strategy(tmp_path, {"fixed_risk_amount": 500.0})
    captured = {}

    def fake_build_backtest_config(request, *, engine=None):
        captured["request"] = request
        raise script.BacktestRunError("captured request")

    monkeypatch.setattr(script, "get_engine", lambda _name: object())
    monkeypatch.setattr(script, "build_backtest_config", fake_build_backtest_config)

    entry = {
        "engine": "legacy_engine",
        "strategy": "sized_demo",
        "symbol": "EURUSD",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-01-31",
    }
    with pytest.raises(script.BacktestRunError, match="captured request"):
        script._run_strategy(
            entry,
            strategy_path,
            data_dir=tmp_path,
            backtests_dir=tmp_path / "backtests",
        )

    assert captured["request"].risk_per_trade_pct == 0.01


@pytest.mark.parametrize(
    ("parameters", "expected_keys"),
    [
        ({"fees": "paid"}, ["fees"]),
        ({"fee_rate": 0.001}, ["fee_rate"]),
        ({"fee_flat_per_trade": 1.0}, ["fee_flat_per_trade"]),
        ({"slippage": "spread"}, ["slippage"]),
        ({"slippage_bps": 3.0}, ["slippage_bps"]),
        ({"slippage_defaults": {"equity": 5.0}}, ["slippage_defaults"]),
        # Gross-equivalent declarations agree with the override and pass.
        ({"fees": "zero", "slippage": "none"}, []),
        ({"slippage": "none"}, []),
        # Null/empty spellings resolve as absent in the engines' own
        # resolvers, so they are not conflicts either.
        ({"fee_model": None}, []),
        ({"slippage_defaults": {}}, []),
        ({"slippage_model": None}, []),
        # Case/whitespace-insensitive gross spellings still agree.
        ({"fees": "Zero"}, []),
        ({"fees": " zero "}, []),
        # ``slippage='none'`` plus a tuning key is a cost declaration in
        # ``slippage_declared`` and must be refused, not silently dropped.
        ({"slippage": "none", "slippage_bps": 1.0}, ["slippage", "slippage_bps"]),
    ],
)
def test_regenerate_refuses_strategy_declared_cost_model(
    monkeypatch, tmp_path, parameters, expected_keys
):
    """A strategy whose STRATEGY_META.parameters declares its own cost model
    must be refused loudly — the gross-parity override (fees='zero',
    slippage='none') would otherwise silently discard the declaration."""
    from scripts import regenerate_backtests as script

    strategy_path = _write_sizing_strategy(tmp_path, parameters)
    captured = {}

    def fake_build_backtest_config(request, *, engine=None):
        captured["request"] = request
        raise script.BacktestRunError("captured request")

    monkeypatch.setattr(script, "get_engine", lambda _name: object())
    monkeypatch.setattr(script, "build_backtest_config", fake_build_backtest_config)

    entry = {
        "engine": "native",
        "strategy": "sized_demo",
        "symbol": "EURUSD",
        "timeframe": "1h",
        "start": "2024-01-01",
        "end": "2024-01-31",
    }
    if expected_keys:
        with pytest.raises(script.BacktestRunError) as excinfo:
            script._run_strategy(
                entry,
                strategy_path,
                data_dir=tmp_path,
                backtests_dir=tmp_path / "backtests",
            )
        message = str(excinfo.value)
        assert "sized_demo" in message
        for key in expected_keys:
            assert key in message
        assert "captured request" not in message
    else:
        with pytest.raises(script.BacktestRunError, match="captured request"):
            script._run_strategy(
                entry,
                strategy_path,
                data_dir=tmp_path,
                backtests_dir=tmp_path / "backtests",
            )
        assert captured["request"].parameters["fees"] == "zero"
        assert captured["request"].parameters["slippage"] == "none"


def test_declared_slippage_without_listed_key_still_refused(monkeypatch):
    """``slippage_declared`` can recognise a declaration that none of the
    mirrored ``_SLIPPAGE_COST_KEYS`` name (a tuning key added to the resolver
    later); the refusal must still fire or the gross-parity override would
    silently discard it."""
    from scripts import regenerate_backtests as script

    monkeypatch.setattr(
        script,
        "slippage_declared",
        lambda params: "slippage_spread_mult" in params,
    )

    assert script._declared_cost_keys({"slippage_spread_mult": 2.0}) == [
        "slippage (declared)"
    ]


def test_declared_fee_without_listed_key_still_refused(monkeypatch):
    """Fee-side mirror of the slippage placeholder: ``fee_declared`` lives
    next to ``resolve_fee_model`` and can recognise a declaration the
    script's mirrored key list does not name yet."""
    from scripts import regenerate_backtests as script

    monkeypatch.setattr(
        script, "fee_declared", lambda params: "fee_per_lot" in params
    )

    assert script._declared_cost_keys({"fee_per_lot": 1.0}) == ["fee (declared)"]


def test_plan_regeneration_flags_unresolvable_strategy_parameters(
    monkeypatch, tmp_path
):
    """A strategy whose parameters cannot be resolved cannot be proven
    cost-clean: the plan flags it so the run refuses before the purge
    instead of discovering the failure after the corpus is gone."""
    from scripts import regenerate_backtests as script

    strategy_dir = tmp_path / "strategies" / "broken_strategy"
    strategy_dir.mkdir(parents=True)
    strategy_path = strategy_dir / "broken_strategy.py"
    strategy_path.write_text("STRATEGY_META = {\n", encoding="utf-8")

    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "detect_strategy_type", lambda _p, _root: object())
    monkeypatch.setattr(script, "load_strategy_meta", lambda _p, _root: {"tags": {}})
    monkeypatch.setattr(
        script, "_build_symbol_index", lambda _d: {"EURUSD": {"1h": [tmp_path / "x.parquet"]}}
    )
    monkeypatch.setattr(
        script, "_read_parquet_date_range", lambda _p: ("2024-01-01", "2024-02-01")
    )
    monkeypatch.setattr(script, "_count_sqlite_backtests", lambda: 0)

    plan = script.plan_regeneration(strategies=[str(strategy_path)])

    assert [entry["strategy"] for entry in plan.entries] == ["broken_strategy"]
    assert len(plan.cost_conflicts) == 1
    assert "broken_strategy" in plan.cost_conflicts[0]
    assert "could not resolve" in plan.cost_conflicts[0]


def test_regenerate_refuses_cost_declaring_strategy_before_purge(
    isolated_db, monkeypatch, tmp_path
):
    """The cost-model refusal runs at plan time: a corpus containing a
    cost-declaring strategy is refused before the snapshot/purge, so that
    strategy keeps its existing results instead of losing them to a run
    that exits non-zero after the purge already ran."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)

    def write_strategy(name: str, parameters: dict) -> Path:
        strategy_dir = tmp_path / "strategies" / name
        strategy_dir.mkdir(parents=True)
        strategy_path = strategy_dir / f"{name}.py"
        strategy_path.write_text(
            "STRATEGY_META = {"
            f"'name': '{name}', 'parameters': {parameters!r}"
            "}\n",
            encoding="utf-8",
        )
        return strategy_path

    ok_path = write_strategy("ok_strategy", {})
    cost_path = write_strategy("cost_strategy", {"slippage": "spread"})

    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(script, "detect_strategy_type", lambda _p, _root: object())
    monkeypatch.setattr(script, "load_strategy_meta", lambda _p, _root: {"tags": {}})
    monkeypatch.setattr(
        script, "_build_symbol_index", lambda _d: {"EURUSD": {"1h": [tmp_path / "x.parquet"]}}
    )
    monkeypatch.setattr(
        script, "_read_parquet_date_range", lambda _p: ("2024-01-01", "2024-02-01")
    )

    ran: list[str] = []
    monkeypatch.setattr(
        script,
        "_run_strategy",
        lambda entry, _path, **_kwargs: ran.append(entry["strategy"]),
    )
    monkeypatch.setattr(
        script,
        "_snapshot_corpus",
        lambda *_args: pytest.fail("snapshot must not run when a strategy is refused"),
    )
    monkeypatch.setattr(
        script,
        "_purge_sqlite_backtests",
        lambda: pytest.fail("SQLite purge must not run when a strategy is refused"),
    )
    monkeypatch.setattr(
        script,
        "_purge_json_backtests",
        lambda *_args: pytest.fail("JSON purge must not run when a strategy is refused"),
    )

    backup_dir = tmp_path / "backup"
    with pytest.raises(SystemExit, match="cost_strategy"):
        script.regenerate(
            dry_run=False,
            assume_yes=True,
            strategies=[str(ok_path), str(cost_path)],
            backup_dir=backup_dir,
        )

    assert ran == []
    assert not backup_dir.exists()
    with _db_core.get_session() as session:
        assert len(session.exec(select(_db_models.BacktestRecord)).all()) == 1
    assert (backtests_dir / "bt-seed.trades.json").exists()


def test_restore_backups_resolves_db_from_requested_data_dir(
    isolated_db, monkeypatch, tmp_path
):
    """Restore must target the requested data dir's DB, not the cached engine's."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    script._backup_json_files(backtests_dir, backup_dir)

    sqlite_restored, json_restored = script.restore_backups(
        backup_dir, data_dir=other_dir
    )

    assert (sqlite_restored, json_restored) == (1, 1)
    restored_db = other_dir / "backtests.db"
    assert restored_db.exists()
    with sqlite3.connect(restored_db) as connection:
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("bt-seed",)
        ]
    assert (other_dir / "backtests" / "bt-seed.trades.json").exists()
    # The live engine DB is untouched by a restore aimed at another data dir.
    with sqlite3.connect(script._existing_db_path()) as connection:
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("bt-seed",)
        ]


def test_restore_backups_accepts_legacy_snapshot_name(
    isolated_db, monkeypatch, tmp_path
):
    """Pre-#570 snapshots were named after the engine file, not ``backtests.db``."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    (backup_dir / "backtests.db").rename(backup_dir / "engine.db")
    script._backup_json_files(backtests_dir, backup_dir)

    sqlite_restored, json_restored = script.restore_backups(
        backup_dir, data_dir=other_dir
    )

    assert (sqlite_restored, json_restored) == (1, 1)
    with sqlite3.connect(other_dir / "backtests.db") as connection:
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("bt-seed",)
        ]


def test_restore_backups_refuses_ambiguous_legacy_snapshots(
    isolated_db, monkeypatch, tmp_path
):
    """Two non-canonical ``*.db`` snapshots must refuse, not guess."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    (backup_dir / "backtests.db").rename(backup_dir / "engine.db")
    (backup_dir / "other.db").write_bytes((backup_dir / "engine.db").read_bytes())
    script._backup_json_files(backtests_dir, backup_dir)

    with pytest.raises(SystemExit, match="ambiguous"):
        script.restore_backups(backup_dir, data_dir=other_dir)

    assert not (other_dir / "backtests" / "bt-seed.trades.json").exists()


def test_restore_backups_refuses_bogus_single_db_snapshot(
    isolated_db, monkeypatch, tmp_path
):
    """An unrelated ``*.db`` in the backup dir must refuse, not wipe the corpus."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    with sqlite3.connect(backup_dir / "engine.db") as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    script._backup_json_files(backtests_dir, backup_dir)

    with pytest.raises(SystemExit, match="snapshot"):
        script.restore_backups(backup_dir, data_dir=other_dir)

    assert not (other_dir / "backtests" / "bt-seed.trades.json").exists()


def test_restore_backups_refuses_bogus_canonical_db_snapshot(
    isolated_db, monkeypatch, tmp_path
):
    """A bogus file named ``backtests.db`` must refuse like any other ``*.db``."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    with sqlite3.connect(backup_dir / "backtests.db") as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    script._backup_json_files(backtests_dir, backup_dir)

    with pytest.raises(SystemExit, match="snapshot"):
        script.restore_backups(backup_dir, data_dir=other_dir)

    assert not (other_dir / "backtests" / "bt-seed.trades.json").exists()


@pytest.mark.parametrize("snapshot_name", ["trading_platform", "archive.sqlite"])
def test_restore_backups_finds_snapshot_named_after_engine_file(
    isolated_db, tmp_path, snapshot_name
):
    """Pre-#570 snapshots are named ``db_path.name`` — the DATABASE_URL file,
    which need not end in ``.db``. The lookup must not depend on the suffix."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    (backup_dir / "backtests.db").rename(backup_dir / snapshot_name)
    script._backup_json_files(backtests_dir, backup_dir)

    sqlite_restored, json_restored = script.restore_backups(
        backup_dir, data_dir=other_dir
    )

    assert (sqlite_restored, json_restored) == (1, 1)
    with sqlite3.connect(other_dir / "backtests.db") as connection:
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("bt-seed",)
        ]
    assert (other_dir / "backtests" / "bt-seed.trades.json").exists()


def test_restore_backups_migrates_legacy_target_schema(
    isolated_db, tmp_path
):
    """An older unmigrated target DB must get the app's schema migrations
    before rows are copied, so the restore lands both halves instead of
    failing the INSERT on columns only a migration creates."""
    from sqlalchemy import create_engine, text
    from sqlmodel import SQLModel

    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    legacy_dir = tmp_path / "legacy"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    script._backup_json_files(backtests_dir, backup_dir)

    legacy_dir.mkdir()
    legacy_db = legacy_dir / "backtests.db"
    engine = create_engine(f"sqlite:///{legacy_db.as_posix()}")
    try:
        SQLModel.metadata.create_all(engine)
        # Regress ``backtests`` to a pre-migration shape: the migration-owned
        # columns are absent until ``_migrate_schema`` runs.
        with engine.begin() as connection:
            for column in (
                "tags",
                "equity_curve",
                "sharpe_ratio",
                "psr",
                "cagr",
                "p_value",
            ):
                connection.execute(
                    text(f'ALTER TABLE "backtests" DROP COLUMN "{column}"')
                )
    finally:
        engine.dispose()

    sqlite_restored, json_restored = script.restore_backups(
        backup_dir, data_dir=legacy_dir
    )

    assert (sqlite_restored, json_restored) == (1, 1)
    with sqlite3.connect(legacy_db) as connection:
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("bt-seed",)
        ]
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(backtests)").fetchall()
        }
    assert {"tags", "equity_curve", "sharpe_ratio", "p_value"} <= columns
    assert (legacy_dir / "backtests" / "bt-seed.trades.json").exists()


def test_ensure_sqlite_schema_creates_missing_parent_dir(tmp_path):
    """A restore target deep inside a not-yet-existing data dir must get its
    parent directories created, not fail on ``unable to open database file``."""
    from scripts import regenerate_backtests as script

    target = tmp_path / "nested" / "deeper" / "backtests.db"
    script._ensure_sqlite_schema(target)

    assert target.exists()
    with sqlite3.connect(target) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'backtests'"
        ).fetchone() == ("backtests",)


def test_ensure_sqlite_schema_sets_busy_timeout(monkeypatch, tmp_path):
    """The restore engine must carry a lock timeout so a contended database
    fails instead of hanging the restore forever."""
    import sqlalchemy

    from scripts import regenerate_backtests as script

    captured = {}
    real_create_engine = sqlalchemy.create_engine

    def spy(*args, **kwargs):
        captured.update(kwargs)
        return real_create_engine(*args, **kwargs)

    monkeypatch.setattr(sqlalchemy, "create_engine", spy)
    script._ensure_sqlite_schema(tmp_path / "backtests.db")

    assert captured["connect_args"]["timeout"] == 30.0


def test_restore_backups_prefers_canonical_snapshot_name(
    isolated_db, tmp_path
):
    """With ``backtests.db`` and a legacy-named snapshot both present, the
    canonical name wins — the legacy file here has an emptied ``backtests``
    table, so picking it would restore an empty corpus. The legacy name
    sorts before ``backtests.db`` so a first-match fallback cannot pass."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    (backup_dir / "archive.sqlite").write_bytes(
        (backup_dir / "backtests.db").read_bytes()
    )
    with sqlite3.connect(backup_dir / "archive.sqlite") as connection:
        for table in ("backtests", "trades", "equity_points", "drawings", "indicators"):
            connection.execute(f'DELETE FROM "{table}"')
    script._backup_json_files(backtests_dir, backup_dir)

    sqlite_restored, json_restored = script.restore_backups(
        backup_dir, data_dir=other_dir
    )

    assert (sqlite_restored, json_restored) == (1, 1)
    with sqlite3.connect(other_dir / "backtests.db") as connection:
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("bt-seed",)
        ]


def test_restore_backups_replaces_existing_target_rows(
    isolated_db, tmp_path
):
    """Restore must clear the target's backtest tables first: a stale row in
    ``backtests.db`` is replaced by the snapshot, not left alongside it."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    other_dir = tmp_path / "other"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    script._backup_json_files(backtests_dir, backup_dir)

    other_dir.mkdir()
    target_db = other_dir / "backtests.db"
    script._ensure_sqlite_schema(target_db)
    snapshot = backup_dir / "backtests.db"
    with sqlite3.connect(target_db) as connection:
        connection.execute(f"ATTACH DATABASE '{snapshot}' AS src")
        columns = [
            row[1]
            for row in connection.execute("PRAGMA src.table_info(backtests)")
        ]
        quoted = ", ".join(f'"{column}"' for column in columns)
        select_exprs = ", ".join(
            "'stale-row'" if column == "id" else f'"{column}"' for column in columns
        )
        connection.execute(
            f'INSERT INTO "backtests" ({quoted}) '
            f'SELECT {select_exprs} FROM "src"."backtests"'
        )
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("stale-row",)
        ]

    sqlite_restored, json_restored = script.restore_backups(
        backup_dir, data_dir=other_dir
    )

    assert (sqlite_restored, json_restored) == (1, 1)
    with sqlite3.connect(target_db) as connection:
        assert connection.execute("SELECT id FROM backtests").fetchall() == [
            ("bt-seed",)
        ]


def test_restore_backups_leaves_corpus_untouched_on_schema_mismatch(
    isolated_db, monkeypatch, tmp_path
):
    """A legacy-schema target fails before the JSON half is restored."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    legacy_dir = tmp_path / "legacy"
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()

    script._dump_sqlite_backup(script._existing_db_path(), backup_dir)
    script._backup_json_files(backtests_dir, backup_dir)

    legacy_dir.mkdir()
    with sqlite3.connect(legacy_dir / "backtests.db") as connection:
        connection.execute('CREATE TABLE "backtests" (id TEXT PRIMARY KEY)')

    with pytest.raises(sqlite3.OperationalError):
        script.restore_backups(backup_dir, data_dir=legacy_dir)

    assert not (legacy_dir / "backtests" / "bt-seed.trades.json").exists()


def test_regenerate_initializes_schema_before_purge(isolated_db, monkeypatch, tmp_path):
    """``init_db`` must run before the purge so a fresh DATA_DIR has schema."""
    from scripts import regenerate_backtests as script

    order: list[str] = []
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", tmp_path / "backtests")
    monkeypatch.setattr(script, "init_db", lambda: order.append("init_db"))
    monkeypatch.setattr(
        script, "_purge_sqlite_backtests", lambda: order.append("purge_sqlite")
    )
    monkeypatch.setattr(script, "_snapshot_corpus", lambda *_args: None)
    monkeypatch.setattr(script, "_purge_json_backtests", lambda *_args: 0)
    monkeypatch.setattr(
        script, "plan_regeneration", lambda **_kwargs: script.RegenerationPlan(no_data=True)
    )

    script.regenerate(dry_run=False, assume_yes=True, backup_dir=tmp_path / "backup")

    assert order == ["init_db", "purge_sqlite"]


def test_regenerate_refuses_when_corpus_db_is_not_engine_db(
    isolated_db, monkeypatch, tmp_path
):
    """A DATA_DIR that does not resolve to the engine's SQLite file must stop
    before backup/purge — otherwise the two halves target different files."""
    from scripts import regenerate_backtests as script

    other_dir = tmp_path / "other"
    monkeypatch.setattr(script, "DATA_DIR", other_dir)
    monkeypatch.setattr(script, "BACKTESTS_DIR", other_dir / "backtests")
    monkeypatch.setattr(
        script, "init_db", lambda: pytest.fail("init_db must not run on a split target")
    )
    monkeypatch.setattr(
        script, "_snapshot_corpus", lambda *_args: pytest.fail("backup must not run")
    )
    monkeypatch.setattr(
        script,
        "_purge_sqlite_backtests",
        lambda: pytest.fail("purge must not run on a split target"),
    )

    with pytest.raises(SystemExit, match="must target one file"):
        script.regenerate(dry_run=False, assume_yes=True, backup_dir=tmp_path / "backup")


def test_regenerate_dry_run_reports_plan_without_destroying(isolated_db, monkeypatch, tmp_path):
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", backtests_dir)

    plan = script.plan_regeneration()

    with _db_core.get_session() as session:
        assert session.exec(select(_db_models.BacktestRecord)).all()
    assert (backtests_dir / "bt-seed.trades.json").exists()
    assert hasattr(plan, "entries")


def test_plan_regeneration_defaults_strategies_to_native(
    monkeypatch, tmp_path
):
    """plan_regeneration must plan engine="native" for regular strategies."""
    from scripts import regenerate_backtests as script

    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "demo_strategy"
    strategy_dir.mkdir(parents=True)
    strategy_file = strategy_dir / "demo_strategy.py"
    strategy_file.write_text(
        "STRATEGY_META = {'name': 'Demo Strategy'}\n", encoding="utf-8"
    )

    parquet_path = tmp_path / "ohlcv" / "EURUSD_1h.parquet"
    parquet_path.parent.mkdir(parents=True)
    pd.DataFrame(
        {"timestamp": pd.date_range("2024-01-01", periods=3, freq="h")}
    ).to_parquet(parquet_path)

    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "DEFAULT_STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(script, "_count_sqlite_backtests", lambda: 0)
    monkeypatch.setattr(
        script,
        "_build_symbol_index",
        lambda _data_dir: {"EURUSD": {"1h": [parquet_path]}},
    )

    plan = script.plan_regeneration(strategies=[str(strategy_file)])

    assert [entry["engine"] for entry in plan.entries] == ["native"]


def test_regenerate_confirmed_run_restores_corpus_when_all_runs_fail(
    isolated_db, monkeypatch, tmp_path
):
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", backtests_dir)

    def failing_run(*_args, **_kwargs):
        raise script.BacktestRunError("demo_strategy: run failed (boom)")

    monkeypatch.setattr(script, "_run_strategy", failing_run)
    monkeypatch.setattr(
        script, "iter_strategy_files", lambda _root: [Path("strategies/demo/demo_strategy.py")]
    )
    monkeypatch.setattr(script, "detect_strategy_type", lambda _p, _root: object())
    monkeypatch.setattr(script, "load_strategy_meta", lambda _p, _root: {"tags": {}})
    monkeypatch.setattr(
        script, "_build_symbol_index", lambda _d: {"EURUSD": {"1h": [tmp_path / "x.parquet"]}}
    )
    monkeypatch.setattr(script, "_read_parquet_date_range", lambda _p: ("2024-01-01", "2024-02-01"))

    outcome = script.regenerate(dry_run=False, assume_yes=True, strategies=[])

    assert outcome.successes == 0
    assert outcome.failures >= 1
    with _db_core.get_session() as session:
        assert len(session.exec(select(_db_models.BacktestRecord)).all()) == 1
    assert outcome.restored is True
    assert (backtests_dir / "bt-seed.trades.json").exists()


def test_regenerate_failed_auto_restore_warns_with_backup_dir(
    isolated_db, monkeypatch, tmp_path, capsys
):
    """A failing auto-restore must name the kept backup, not fail silently."""
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", backtests_dir)
    backup_dir = tmp_path / "backup"

    def failing_run(*_args, **_kwargs):
        raise script.BacktestRunError("demo_strategy: run failed (boom)")

    monkeypatch.setattr(script, "_run_strategy", failing_run)
    monkeypatch.setattr(
        script, "iter_strategy_files", lambda _root: [Path("strategies/demo/demo_strategy.py")]
    )
    monkeypatch.setattr(script, "detect_strategy_type", lambda _p, _root: object())
    monkeypatch.setattr(script, "load_strategy_meta", lambda _p, _root: {"tags": {}})
    monkeypatch.setattr(
        script, "_build_symbol_index", lambda _d: {"EURUSD": {"1h": [tmp_path / "x.parquet"]}}
    )
    monkeypatch.setattr(script, "_read_parquet_date_range", lambda _p: ("2024-01-01", "2024-02-01"))

    def broken_restore(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(script, "restore_backups", broken_restore)

    with pytest.raises(RuntimeError, match="database is locked"):
        script.regenerate(
            dry_run=False, assume_yes=True, strategies=[], backup_dir=backup_dir
        )

    assert str(backup_dir) in capsys.readouterr().out


def test_regenerate_refuses_backup_dir_inside_backtests_dir(isolated_db, monkeypatch, tmp_path):
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", backtests_dir)

    with pytest.raises(ValueError, match="outside"):
        script.regenerate(
            dry_run=False,
            assume_yes=True,
            backup_dir=backtests_dir / "snapshot",
        )

    # Nothing was purged: the validation runs before the destructive steps.
    with _db_core.get_session() as session:
        assert len(session.exec(select(_db_models.BacktestRecord)).all()) == 1
    assert (backtests_dir / "bt-seed.trades.json").exists()


def test_regenerate_refuses_without_confirmation(isolated_db, monkeypatch, tmp_path):
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", backtests_dir)

    with pytest.raises(SystemExit):
        script.regenerate(
            dry_run=False, assume_yes=False, strategies=["s.py"], _input=lambda _p: "n"
        )

    with _db_core.get_session() as session:
        assert len(session.exec(select(_db_models.BacktestRecord)).all()) == 1
    assert (backtests_dir / "bt-seed.trades.json").exists()


def test_regenerate_keeps_json_backup_outside_backtests_dir(isolated_db, monkeypatch, tmp_path):
    from scripts import regenerate_backtests as script

    backtests_dir = _seed_corpus(isolated_db, tmp_path)
    monkeypatch.setattr(script, "DATA_DIR", tmp_path)
    monkeypatch.setattr(script, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(script, "iter_strategy_files", lambda _root: [])
    monkeypatch.setattr(script, "_build_symbol_index", lambda _d: {})

    outcome = script.regenerate(dry_run=False, assume_yes=True, strategies=[])

    assert outcome.successes == 0
    assert outcome.restored is True
    backups = [p for p in tmp_path.rglob("*.trades.json") if p.parent != backtests_dir]
    assert any(p.name == "bt-seed.trades.json" for p in backups)
    assert (backtests_dir / "bt-seed.trades.json").exists()
