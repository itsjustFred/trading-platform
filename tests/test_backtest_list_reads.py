"""The lists of backtests do not read the curves, except to judge a run without the ruin flag."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import event, text

import shared.backtest_store as backtest_store
from shared.db import core as db_core
from shared.models import BacktestMeta, BacktestResult, EquityPoint


def _save(backtest_id: str, *equities: float, ruined: bool | None = False) -> None:
    stats: dict[str, Any] = {"sharpe_ratio": 1.0}
    if ruined is not None:
        stats["ruined"] = ruined
    backtest_store.save_result_to_sqlite(
        BacktestResult(
            meta=BacktestMeta(
                id=backtest_id,
                created_at=f"2024-02-01T00:00:00Z-{backtest_id}",
                engine="native",
                strategies=["demo"],
                backtest_start="2024-01-01",
                backtest_end="2024-02-01",
                data={"symbols": ["AAPL"], "timeframes": ["1h"]},
                initial_capital=1000.0,
            ),
            trades=[],
            equity_curve=[
                EquityPoint(time=f"2024-01-{day:02d}T00:00:00+00:00", equity=equity)
                for day, equity in enumerate(equities, start=1)
            ],
            stats=stats,
        )
    )
    if ruined is None:
        # As stored before the flag existed.
        with db_core.get_engine().begin() as connection:
            connection.execute(
                text("UPDATE backtests SET stats = json_remove(stats, '$.ruined') WHERE id = :id"),
                {"id": backtest_id},
            )


@pytest.fixture
def curve_reads(isolated_db: Any) -> Iterator[list[str]]:
    """The statements that asked for a stored curve."""
    db_core.init_db()
    reads: list[str] = []

    def _record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.lstrip().startswith("SELECT") and "backtests.equity_curve" in statement:
            reads.append(statement)

    _save("a", 1000.0, 1010.0)
    _save("b", 1000.0, -5.0, ruined=True)
    engine = db_core.get_engine()
    event.listen(engine, "before_cursor_execute", _record)
    yield reads
    event.remove(engine, "before_cursor_execute", _record)


def test_the_lists_leave_the_curves_out(curve_reads: list[str]) -> None:
    assert [(row["id"], row["ruined"]) for row in backtest_store.list_backtest_metadata_rows()] == [
        ("b", True),
        ("a", False),
    ]
    assert [row["id"] for row in backtest_store.list_backtest_fingerprint_rows()] == ["b", "a"]
    row = backtest_store.load_backtest_metadata_row("a")
    assert row is not None and row["ruined"] is False
    assert curve_reads == []


def test_a_run_without_the_flag_is_still_judged_by_its_curve(curve_reads: list[str]) -> None:
    _save("c", 1000.0, 0.0, ruined=None)
    _save("d", 1000.0, 900.0, ruined=None)
    curve_reads.clear()
    listed = {row["id"]: row["ruined"] for row in backtest_store.list_backtest_metadata_rows()}
    assert listed == {"a": False, "b": True, "c": True, "d": False}
    assert len(curve_reads) == 2
    for backtest_id, ruined in listed.items():
        row = backtest_store.load_backtest_metadata_row(backtest_id)
        assert row is not None and row["ruined"] is ruined
