"""Answers about a stored backtest are reused while, and only while, its rows are the same."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

import shared.backtest_store as backtest_store
import viewer.http_helpers as helpers
import viewer.routers.backtests as router
import viewer.stored_answers as stored_answers
from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade, TradeExit

PATHS = ["/stats", "/equity", "/equity?max_points=20&sampling=minmax", "/trades", "/trades?limit=3"]


def _result(*, backtest_id: str = "bt", notes: str = "", pnl: float = 5.0) -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id=backtest_id,
            created_at="2024-02-01T00:00:00Z",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-02-01",
            data={"symbols": ["AAPL"], "timeframes": ["1h"]},
            initial_capital=1000.0,
            notes=notes,
        ),
        trades=[
            Trade(
                id=number,
                symbol="AAPL",
                direction="LONG",
                entry_time=f"2024-01-{number + 1:02d}T10:00:00+00:00",
                entry_price=100.0,
                quantity=2.0,
                exits=[TradeExit(f"2024-01-{number + 1:02d}T12:00:00+00:00", 101.0, 2.0, "tp")],
                pnl=pnl * number,
            )
            for number in range(1, 9)
        ],
        equity_curve=[
            EquityPoint(time=f"2024-01-{day:02d}T00:00:00+00:00", equity=1000.0 + pnl * day)
            for day in range(1, 29)
        ],
        stats={"total_pnl": pnl, "sharpe_ratio": 1.0, "cagr": 0.1, "max_drawdown_pct": 0.2},
    )


@pytest.fixture
def client(isolated_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> TestClient:
    monkeypatch.setattr(helpers, "BACKTESTS_DIR", tmp_path)
    monkeypatch.setattr(stored_answers, "_ANSWERS", stored_answers.OrderedDict())
    monkeypatch.setattr(stored_answers, "_VALUES", stored_answers.OrderedDict())
    monkeypatch.setattr(
        router,
        "_benchmark_daily_returns",
        lambda *_a, **_k: router.pd.Series(
            [0.01, -0.02, 0.03] * 9,
            index=router.pd.date_range("2024-01-02", periods=27, tz="UTC"),
        ),
    )
    backtest_store.save_result_to_sqlite(_result())
    app = FastAPI()
    app.include_router(router.router)
    return TestClient(app)


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The ids whose rows were loaded, in order."""
    seen: list[str] = []
    for name in ("load_backtest_result", "load_backtest_trades_page"):
        real = getattr(helpers, name)

        def _counted(backtest_id: str, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            seen.append(backtest_id)
            return _real(backtest_id, *args, **kwargs)

        monkeypatch.setattr(helpers, name, _counted)
    return seen


def _fresh(client: TestClient, path: str) -> Any:
    stored_answers._ANSWERS.clear()
    stored_answers._VALUES.clear()
    return client.get(f"/api/backtest/bt{path}").json()


@pytest.mark.parametrize("path", [*PATHS, "/capm"])
def test_a_second_visit_does_not_load_the_backtest_again(client, loads, path: str) -> None:
    first = client.get(f"/api/backtest/bt{path}")
    assert first.status_code == 200
    assert loads
    loads.clear()
    assert client.get(f"/api/backtest/bt{path}").content == first.content
    assert loads == []


@pytest.mark.parametrize("path", PATHS)
def test_a_browser_that_has_the_answer_gets_no_body(client, path: str) -> None:
    first = client.get(f"/api/backtests/bt{path}")
    assert first.headers["cache-control"] == "no-cache"
    again = client.get(
        f"/api/backtests/bt{path}", headers={"If-None-Match": f'"x", {first.headers["etag"]}'}
    )
    assert (again.status_code, again.content) == (304, b"")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE trades SET pnl = pnl + 1, net_pnl = 7 WHERE trade_nr = 2",
        "UPDATE trades SET exits = '[]' WHERE trade_nr = 2",
        "UPDATE trades SET direction = 'SHORT' WHERE trade_nr = 1",
        "UPDATE equity_points SET equity = equity + 1 WHERE id = 5",
        "DELETE FROM trades WHERE trade_nr = 1",
        "DELETE FROM equity_points WHERE id = 5",
    ],
)
@pytest.mark.parametrize("path", [*PATHS, "/capm"])
def test_changed_rows_are_seen_at_once(client, isolated_db, statement: str, path: str) -> None:
    before = client.get(f"/api/backtest/bt{path}")
    with isolated_db[1].begin() as connection:
        connection.execute(text(statement))
    after = client.get(
        f"/api/backtest/bt{path}", headers={"If-None-Match": before.headers.get("etag", "")}
    )
    shown = before.json() if after.status_code == 304 else after.json()
    assert shown == _fresh(client, path)


@pytest.mark.parametrize("path", [*PATHS, "/capm"])
def test_a_new_save_under_the_same_id_is_seen(client, path: str) -> None:
    before = client.get(f"/api/backtest/bt{path}").json()
    assert backtest_store.delete_backtest("bt")
    assert client.get(f"/api/backtest/bt{path}").status_code == 404
    backtest_store.save_result_to_sqlite(_result(pnl=-3.0))  # SQLite gives the same row ids again
    after = client.get(f"/api/backtest/bt{path}").json()
    assert after != before
    assert after == _fresh(client, path)


def test_a_save_during_the_calculation_is_not_missed(client, monkeypatch) -> None:
    real = router._stats_payload

    def _saved_meanwhile(backtest_id: str) -> dict[str, Any]:
        payload = real(backtest_id)
        backtest_store.save_result_to_sqlite(_result(pnl=-3.0))
        monkeypatch.setattr(router, "_stats_payload", real)
        return payload

    monkeypatch.setattr(router, "_stats_payload", _saved_meanwhile)
    old = client.get("/api/backtest/bt/stats").json()
    new = client.get("/api/backtest/bt/stats").json()
    assert new != old
    assert new == _fresh(client, "/stats")


def test_an_answer_from_a_json_file_is_not_kept(client, tmp_path) -> None:
    artifact = tmp_path / "file-only.trades.json"
    _result(backtest_id="file-only").save(artifact)
    first = client.get("/api/backtest/file-only/stats").json()
    _result(backtest_id="file-only", pnl=-3.0).save(artifact)
    assert client.get("/api/backtest/file-only/stats").json() != first
    assert not stored_answers._ANSWERS


@pytest.mark.parametrize("path", [*PATHS, "/capm"])
def test_two_backtests_do_not_share_an_answer(client, path: str) -> None:
    other = _result(backtest_id="bt2", pnl=9.0)
    # Another curve than a multiple of the first one: CAPM reads returns.
    other.equity_curve[10].equity += 300.0
    other.stats["sharpe_ratio"] = 2.0
    backtest_store.save_result_to_sqlite(other)
    first, second = (f"/api/backtest/{backtest_id}{path}" for backtest_id in ("bt", "bt2"))
    fresh = _fresh(client, path)
    stored_answers._ANSWERS.clear()
    stored_answers._VALUES.clear()
    fresh_second = client.get(second).json()
    assert fresh != fresh_second
    for _ in range(2):
        assert client.get(first).json() == fresh
        assert client.get(second).json() == fresh_second

    other.trades[0].pnl = 777.0
    other.equity_curve[5].equity += 50.0
    other.stats["total_pnl"] = 777.0
    backtest_store.save_result_to_sqlite(other)
    assert client.get(first).json() == fresh
    assert client.get(second).json() != fresh_second


def test_requests_with_other_parameters_do_not_share_an_answer(client) -> None:
    """Every order: whichever came first must not be handed out for the others."""
    paths = [
        "/equity",
        "/equity?max_points=20&sampling=minmax",
        "/equity?max_points=10&sampling=minmax",
        "/trades",
        "/trades?limit=3",
        "/trades?limit=3&offset=2",
    ]
    fresh = {path: _fresh(client, path) for path in paths}
    assert all(fresh[one] != fresh[two] for one in paths for two in paths if one < two)
    for order in (paths, paths[::-1]):
        stored_answers._ANSWERS.clear()
        for path in order * 2:
            assert client.get(f"/api/backtest/bt{path}").json() == fresh[path], path


def test_the_kept_answers_stay_within_their_limit(client, monkeypatch) -> None:
    client.get("/api/backtest/bt/stats")
    size = sum(len(kept.compressed) for kept in stored_answers._ANSWERS.values())
    monkeypatch.setattr(stored_answers, "MAX_KEPT_BYTES", size * 2)
    for limit in range(1, 9):
        assert client.get(f"/api/backtest/bt/trades?limit={limit}").status_code == 200
    kept = sum(len(answer.compressed) for answer in stored_answers._ANSWERS.values())
    assert kept <= size * 2


@pytest.mark.parametrize("encoding", ["gzip", "identity"])
def test_a_client_without_gzip_gets_plain_json(client, encoding: str) -> None:
    response = client.get("/api/backtest/bt/trades", headers={"accept-encoding": encoding})
    assert response.headers.get("content-encoding", "identity") == encoding
    assert len(response.json()) == 8
