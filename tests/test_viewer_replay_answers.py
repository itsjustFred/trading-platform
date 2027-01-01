"""The trade chart's replay is reused only while its trades, candles and strategy are the same."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

import shared.backtest_store as backtest_store
import viewer.core as core
import viewer.http_helpers as helpers
import viewer.routers.backtests as router
import viewer.stored_answers as stored_answers
from shared import ohlcv_store
from shared.db import core as db_core
from shared.models import BacktestMeta, BacktestResult, Trade, TradeExit

URL = "/api/backtest/bt/replay"


def _write_candles(data_root: Path, *symbols: str, close: float = 100.0) -> None:
    times = pd.date_range("2024-01-01", periods=24 * 20, freq="1h", tz="UTC")
    manifest: dict[str, Any] = {}
    for symbol in symbols:
        path = ohlcv_store.data_path(data_root, "dukascopy", symbol, "1h")
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(
            {
                "timestamp": times,
                "open": close,
                "high": close + 1,
                "low": close - 1,
                "close": close,
                "volume": 5.0,
            }
        ).to_parquet(path)
        manifest[symbol] = {"asset_class": "metals", "files": {path.name: {"rows": len(times)}}}
    ohlcv_store.write_manifest(data_root, "dukascopy", manifest)


def _result(*symbols: str) -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id="bt",
            created_at="2024-02-01T00:00:00Z",
            engine="native",
            strategies=["demo.py"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-20",
            data={"symbols": list(symbols), "timeframes": ["1h"]},
            initial_capital=1000.0,
        ),
        trades=[
            Trade(
                id=number,
                symbol=symbol,
                direction="LONG",
                entry_time=f"2024-01-{number + 1:02d}T10:00:00+00:00",
                entry_price=100.0,
                quantity=2.0,
                exits=[TradeExit(f"2024-01-{number + 1:02d}T12:00:00+00:00", 101.0, 2.0, "tp")],
                pnl=2.0,
            )
            for number, symbol in enumerate(symbols, start=1)
        ],
        equity_curve=[],
        stats={"total_pnl": 2.0},
    )


@pytest.fixture
def client(isolated_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(helpers, "BACKTESTS_DIR", tmp_path)
    monkeypatch.setattr(core, "DATA_DIR", tmp_path)
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    (strategies / "demo.py").write_text("ta.sma(close, 5)\n", encoding="utf-8")
    monkeypatch.setattr(core, "STRATEGIES_DIR", strategies)
    monkeypatch.setattr(core, "_OHLCV_DF_CACHE", {})
    monkeypatch.setattr(stored_answers, "_ANSWERS", stored_answers.OrderedDict())
    monkeypatch.setattr(stored_answers, "_VALUES", stored_answers.OrderedDict())
    _write_candles(tmp_path, "XAUUSD")
    backtest_store.save_result_to_sqlite(_result("XAUUSD"))
    app = FastAPI()
    app.include_router(router.router)
    return TestClient(app)


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = router._replay_payload

    def _counted(backtest_id: str) -> dict[str, Any]:
        seen.append(backtest_id)
        return real(backtest_id)

    monkeypatch.setattr(router, "_replay_payload", _counted)
    return seen


def test_a_second_visit_reuses_the_replay(client: TestClient, builds: list[str]) -> None:
    first = client.get(URL)
    assert first.status_code == 200
    body = first.json()
    assert len(body["ohlcv_by_symbol"]["XAUUSD"]) == 480
    assert body["indicators"][0]["name"] == "SMA(5)"
    assert client.get(URL).json() == body
    assert builds == ["bt"]
    again = client.get(URL, headers={"If-None-Match": first.headers["etag"]})
    assert (again.status_code, again.content) == (304, b"")


def test_the_answer_is_the_payload(client: TestClient) -> None:
    assert client.get(URL).json() == router._replay_payload("bt")


def test_new_candles_are_in_the_next_answer(client: TestClient, tmp_path: Path) -> None:
    client.get(URL)
    _write_candles(tmp_path, "XAUUSD", close=222.0)
    assert client.get(URL).json()["ohlcv_by_symbol"]["XAUUSD"][0]["close"] == 222.0


def test_a_changed_strategy_is_in_the_next_answer(client: TestClient, tmp_path: Path) -> None:
    client.get(URL)
    (tmp_path / "strategies" / "demo.py").write_text("ta.sma(close, 9)\n", encoding="utf-8")
    assert client.get(URL).json()["indicators"][0]["name"] == "SMA(9)"


def test_a_changed_trade_is_in_the_next_answer(client: TestClient) -> None:
    client.get(URL)
    with db_core.get_engine().begin() as connection:
        connection.execute(text("UPDATE trades SET entry_price = 55.5"))
    assert client.get(URL).json()["trades"][0]["entry_price"] == 55.5


def test_a_replay_with_a_symbol_without_candles_is_not_kept(
    client: TestClient, builds: list[str], tmp_path: Path
) -> None:
    backtest_store.save_result_to_sqlite(_result("XAUUSD", "EURUSD"))
    assert list(client.get(URL).json()["missing_ohlcv"]) == ["EURUSD"]
    client.get(URL)
    assert builds == ["bt", "bt"]
    _write_candles(tmp_path, "XAUUSD", "EURUSD")
    body = client.get(URL).json()
    assert body["missing_ohlcv"] == {}
    assert sorted(body["ohlcv_by_symbol"]) == ["EURUSD", "XAUUSD"]


def test_a_missing_backtest_and_missing_candles_stay_404(
    client: TestClient, tmp_path: Path
) -> None:
    assert client.get("/api/backtest/none/replay").status_code == 404
    ohlcv_store.write_manifest(tmp_path, "dukascopy", {})
    answer = client.get(URL)
    assert (answer.status_code, answer.json()["detail"]["code"]) == (404, "MISSING_OHLCV")


@pytest.mark.parametrize("table", ["drawings", "indicators"])
def test_a_changed_drawing_or_indicator_is_in_the_next_answer(
    client: TestClient, table: str
) -> None:
    def write(statement: str) -> None:
        with db_core.get_engine().begin() as connection:
            connection.execute(text(statement))

    # The change keeps the length of the stored text.
    stamp = 1704103200
    first, later = (
        (
            f'{{"type": "marker", "time": {stamp}, "price": 1.0}}',
            f'{{"type": "marker", "time": {stamp}, "price": 1.5}}',
        )
        if table == "drawings"
        else (
            f'{{"name": "A", "type": "overlay", "data": [{{"time": {stamp}, "value": 1.0}}]}}',
            f'{{"name": "A", "type": "overlay", "data": [{{"time": {stamp}, "value": 1.5}}]}}',
        )
    )
    extra = ("type", "'marker'") if table == "drawings" else ("series_nr", "0")
    before = client.get(URL).json()
    write(
        f"INSERT INTO {table} (backtest_id, {extra[0]}, data) "
        f"VALUES ('bt', {extra[1]}, '{first}')".replace(":", "\\:")
    )
    added = client.get(URL).json()
    assert added == router._replay_payload("bt") != before
    write(f"UPDATE {table} SET data = '{later}'".replace(":", "\\:"))
    changed = client.get(URL).json()
    assert changed == router._replay_payload("bt") != added
