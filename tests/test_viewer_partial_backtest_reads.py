"""The backtest endpoints read only the rows they need and answer the same.

The reference is what the handlers did before: load the complete backtest,
build the payload from it, and drop what was not asked for.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, text

import shared.backtest_store as backtest_store
import viewer.http_helpers as helpers
import viewer.routers.backtests as router
from shared.models import (
    BacktestMeta,
    BacktestResult,
    EquityPoint,
    IndicatorSeries,
    Trade,
    TradeContractError,
    TradeExit,
)

FULL = "bt-full"
NO_CURVE = "bt-no-curve"
UNREADABLE_CURVE = "bt-unreadable-curve"
EMPTY = "bt-empty"
BAD_DIRECTION = "bt-bad-direction"
JSON_ONLY = "bt-json-only"
MISSING = "bt-missing"
ALL_IDS = [FULL, NO_CURVE, UNREADABLE_CURVE, EMPTY, BAD_DIRECTION, JSON_ONLY, MISSING]


def _trade(nr: int, **extra: Any) -> Trade:
    day = f"2024-01-{nr % 27 + 1:02d}"
    return Trade(
        id=nr,
        symbol="AAPL",
        direction="LONG" if nr % 2 else "SHORT",
        entry_time=f"{day}T10:00:00+00:00",
        entry_price=100.0 + nr,
        quantity=2.0,
        exits=[TradeExit(time=f"{day}T1{nr % 10}:30:00+00:00", price=101.0, quantity=2.0, reason="tp")],
        pnl=float(nr % 5 - 2),
        **extra,
    )


def _result(backtest_id: str, *, trades: int, points: int, rich: bool = False) -> BacktestResult:
    rows = [_trade(nr) for nr in range(trades, 0, -1)]  # stored out of order
    if rich:
        rows[0].meta = {"risk_math": {"position_size": 3.0, "realized_risk_amount": 5.0,
                                      "equity_at_entry": 1000.0}}
        rows[1].tags = ["größe"]
        rows[2].id = rows[3].id  # equal numbers keep their stored order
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
        ),
        trades=rows,
        equity_curve=[
            EquityPoint(time=f"2024-01-{i % 28 + 1:02d}T{i % 24:02d}:00:00+00:00", equity=1000.0 + i)
            for i in range(points)
        ],
        stats={"total_pnl": 1.0, "sharpe_ratio": 1.0, "cagr": 0.1, "max_drawdown_pct": 0.2},
        indicators=[IndicatorSeries(name="ema", type="line", data=[{"time": 1, "value": 2.0}])]
        if rich
        else [],
        drawings=[{"type": "hline", "price": 1.0}] if rich else [],
    )


@pytest.fixture
def client(isolated_db, monkeypatch, tmp_path):
    _mod, engine, _data_dir = isolated_db
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    monkeypatch.setattr(helpers, "BACKTESTS_DIR", artifacts)
    for result in (
        _result(FULL, trades=130, points=300, rich=True),
        _result(NO_CURVE, trades=12, points=0),
        _result(UNREADABLE_CURVE, trades=12, points=5),
        _result(EMPTY, trades=0, points=0),
        _result(BAD_DIRECTION, trades=5, points=5),
    ):
        assert backtest_store.save_result_to_sqlite(result)
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE equity_points SET time = 'broken' WHERE backtest_id = :id"),
            {"id": UNREADABLE_CURVE},
        )
        connection.execute(
            text("UPDATE trades SET direction = 'long' WHERE backtest_id = :id AND trade_nr = 5"),
            {"id": BAD_DIRECTION},
        )
    _result(JSON_ONLY, trades=9, points=9, rich=True).save(artifacts / f"{JSON_ONLY}.trades.json")
    # The row wins over an artifact with other content, also when the row is refused.
    _result(BAD_DIRECTION, trades=1, points=1).save(artifacts / f"{BAD_DIRECTION}.trades.json")
    app = FastAPI()
    app.include_router(router.router)
    return TestClient(app)


def _full(backtest_id: str) -> BacktestResult:
    result = helpers._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404)
    return result


def _old_detail(backtest_id: str, include: dict[str, bool]) -> dict[str, Any]:
    payload = _full(backtest_id).to_dict()
    for flag, name in (("trades", "trades"), ("equity", "equity_curve"),
                       ("indicators", "indicators"), ("drawings", "drawings")):
        if not include.get(flag, flag == "trades"):
            payload.pop(name, None)
    return payload


def _assert_same(client: TestClient, url: str, expected: Any) -> None:
    """Same status and same bytes, so key order counts too."""
    response = client.get(url)
    try:
        payload = expected()
    except HTTPException as exc:
        assert response.status_code == exc.status_code, url
        return
    assert response.status_code == 200, url
    reference = FastAPI()
    reference.add_api_route("/", lambda: payload)
    assert response.content == TestClient(reference).get("/").content, url


@pytest.mark.parametrize("backtest_id", ALL_IDS)
def test_responses_match_the_full_load(client, backtest_id: str) -> None:
    base = f"/api/backtest/{backtest_id}"
    viewer = helpers.legacy_viewer
    _assert_same(client, f"{base}/info", lambda: viewer._backtest_info_payload(_full(backtest_id)))
    _assert_same(
        client,
        f"{base}/equity",
        lambda: sorted(viewer._equity_to_viewer(_full(backtest_id)), key=lambda p: p["time"]),
    )
    for offset, limit in ((0, 100), (0, 1), (3, 4), (100, 100), (129, 5), (500, 10), (10**30, 5)):
        _assert_same(
            client,
            f"{base}/trades?offset={offset}&limit={limit}",
            lambda o=offset, n=limit: [
                viewer._trade_to_viewer(t) for t in _full(backtest_id).trades[o : o + n]
            ],
        )
    for bits in range(16):
        include = {
            name: bool(bits >> i & 1)
            for i, name in enumerate(("trades", "equity", "indicators", "drawings"))
        }
        query = "&".join(f"include_{name}={str(on).lower()}" for name, on in include.items())
        _assert_same(client, f"{base}?{query}", lambda i=include: _old_detail(backtest_id, i))
    _assert_same(client, base, lambda: _old_detail(backtest_id, {}))


def test_the_cases_are_what_they_claim(client) -> None:
    status = {i: client.get(f"/api/backtest/{i}/info").status_code for i in ALL_IDS}
    assert [i for i, code in status.items() if code != 200] == [BAD_DIRECTION, MISSING]
    for backtest_id in (NO_CURVE, UNREADABLE_CURVE):  # rebuilt from the trades
        assert client.get(f"/api/backtest/{backtest_id}/equity").json()
    assert client.get(f"/api/backtest/{EMPTY}/equity").json() == []
    with pytest.raises(TradeContractError, match="'long'"):
        backtest_store.load_backtest_result(BAD_DIRECTION, parts=())
    with pytest.raises(TradeContractError, match="'long'"):
        backtest_store.load_backtest_trades_page(BAD_DIRECTION, offset=0, limit=1)


@pytest.mark.parametrize(
    ("path", "max_rows"), [("info", 3), ("trades?limit=10", 12), ("equity", 303)]
)
def test_an_endpoint_reads_only_its_rows(client, isolated_db, path: str, max_rows: int) -> None:
    """130 trades and 300 points are stored; count the rows that leave the store."""
    _mod, engine, _data_dir = isolated_db
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(_conn, _cursor, statement, *_rest):
        statements.append(" ".join(statement.split()))

    built = {"trades": 0, "points": 0}
    trade_builder = backtest_store._build_backtest_trades
    curve_builder = backtest_store._build_backtest_equity_curve

    def _trades(rows):
        built["trades"] += len(rows)
        return trade_builder(rows)

    def _curve(rows):
        built["points"] += len(rows)
        return curve_builder(rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backtest_store, "_build_backtest_trades", _trades)
        patch.setattr(backtest_store, "_build_backtest_equity_curve", _curve)
        assert client.get(f"/api/backtest/{FULL}/{path}").status_code == 200
    event.remove(engine, "before_cursor_execute", _record)
    assert statements
    assert built["trades"] + built["points"] <= max_rows
    wants_curve = path == "equity"
    assert any("equity_points.equity" in s for s in statements) is wants_curve
    assert not any("FROM drawings" in s or "FROM indicators" in s for s in statements)


@pytest.mark.parametrize("path", ["", "/info", "/stats", "/equity", "/trades", "/capm"])
def test_the_store_is_not_read_on_the_event_loop(client, monkeypatch, path: str) -> None:
    """A huge backtest takes seconds to read; other requests must be served meanwhile."""
    loop_threads: set[int] = set()
    read_threads: set[int] = set()

    @client.app.middleware("http")
    async def _note_loop_thread(request, call_next):
        loop_threads.add(threading.get_ident())
        return await call_next(request)

    real = backtest_store.init_db

    def _init_db(*args, **kwargs):
        read_threads.add(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(backtest_store, "init_db", _init_db)
    monkeypatch.setattr(router, "_benchmark_daily_returns", lambda *_a, **_k: router.pd.Series(dtype=float))
    client.get(f"/api/backtest/{FULL}{path}")
    assert loop_threads
    assert read_threads
    assert not loop_threads & read_threads
