"""A new portfolio's max drawdown is measured on bars, not on daily closes."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from runner.daily_equity import attach_daily_equity
from runner.engines.mtm_equity import BASIS_MARK_TO_MARKET, build_mark_to_market_curve
from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade, TradeExit
from tests.helpers import write_ohlcv

CAPITAL = 100_000.0
START, END = "2024-01-01", "2024-01-10"


@pytest.fixture(autouse=True)
def _no_portfolios_left_behind(viewer_client):
    """The session's database is shared, and other tests expect it to be empty."""
    before = {row["id"] for row in viewer_client.get("/api/portfolios").json()}
    yield
    for row in viewer_client.get("/api/portfolios").json():
        if row["id"] not in before:
            assert viewer_client.delete(f"/api/portfolios/{row['id']}").status_code == 200


def _prices(moves: dict[str, float], freq: str = "h") -> pd.Series:
    """100 on every bar, except for the bars named in ``moves``."""
    index = pd.date_range(START, f"{END}T23:59", freq=freq, tz="UTC")
    prices = pd.Series(100.0, index=index)
    for time, price in moves.items():
        assert pd.Timestamp(time, tz="UTC") in index
        prices[pd.Timestamp(time, tz="UTC")] = price
    return prices


def _save(tmp_path, name: str, prices: pd.Series, *, curve="daily", timeframe="1h", data=True,
          quantity=1000.0, basis=BASIS_MARK_TO_MARKET, exit_price=100.0,
          entry="2024-01-02") -> None:
    """A run that holds ``quantity`` from ``entry`` to the 9th, saved as the store saves it."""
    symbol = name.upper()
    if data:
        frame = pd.DataFrame({"timestamp": prices.index, "volume": 1.0})
        for column in ("open", "high", "low", "close"):
            frame[column] = prices.to_numpy()
        write_ohlcv(tmp_path, symbol, frame, timeframe=timeframe)
    opened, leave = pd.Timestamp(entry, tz="UTC"), pd.Timestamp("2024-01-09", tz="UTC")
    pnl = (exit_price - 100.0) * quantity
    trades = [
        Trade(
            id=1, symbol=symbol, direction="LONG", entry_time=opened.isoformat(),
            entry_price=100.0, quantity=quantity,
            exits=[TradeExit(time=leave.isoformat(), price=exit_price, quantity=quantity, pnl=pnl)],
            pnl=pnl, fees=0.0, net_pnl=pnl,
        )
    ]
    points, _ = build_mark_to_market_curve(
        trades, {symbol: prices}, CAPITAL, start_time=f"{START}T00:00:00+00:00"
    )
    if curve == "daily":
        last = {point.time[:10]: point for point in points}
        points = [points[0], *last.values()]
    result = BacktestResult(
        meta=BacktestMeta(
            id=name, created_at="2024-02-01T00:00:00+00:00", engine="native", strategies=[name],
            backtest_start=START, backtest_end=END, initial_capital=CAPITAL,
            data={"symbols": [symbol], "timeframes": [timeframe], "equity_curve_basis": basis},
        ),
        trades=trades,
        equity_curve=[EquityPoint(time=p.time, equity=p.equity) for p in points],
    )
    directory = tmp_path / "backtests"
    directory.mkdir(parents=True, exist_ok=True)
    result.save(directory / f"{name}.trades.json")


def _create(client, **weights: float) -> dict:
    response = client.post(
        "/api/portfolios",
        json={
            "name": "Basket",
            "account_capital": CAPITAL,
            "components": [
                {"strategy_name": name, "symbol": name.upper(), "timeframe": "1h",
                 "backtest_id": name, "weight": weight}
                for name, weight in weights.items()
            ],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_a_loss_that_recovers_within_the_day_counts(viewer_client, tmp_path):
    _save(tmp_path, "aaa", _prices({"2024-01-04T12:00": 80.0}))

    portfolio = _create(viewer_client, aaa=1.0)

    stats = portfolio["combined_stats"]
    assert stats["max_drawdown"] == pytest.approx(-0.20)
    assert stats["max_drawdown_basis"] == {
        "basis": "bars", "reasons": {}, "daily_max_drawdown": pytest.approx(0.0),
    }
    # The stored curve stays daily.
    assert len(portfolio["combined_equity"]) == 10
    loaded = viewer_client.get(f"/api/portfolios/{portfolio['id']}").json()
    assert loaded["combined_stats"]["max_drawdown_basis"]["basis"] == "bars"


def test_losses_at_the_same_time_add_up_and_at_other_times_do_not(viewer_client, tmp_path):
    _save(tmp_path, "aaa", _prices({"2024-01-04T12:00": 80.0}))
    _save(tmp_path, "same", _prices({"2024-01-04T12:00": 90.0}))
    _save(tmp_path, "later", _prices({"2024-01-04T15:00": 90.0}))
    _save(tmp_path, "hedge", _prices({"2024-01-04T12:00": 120.0}))

    def drawdown(**weights: float) -> float:
        return _create(viewer_client, **weights)["combined_stats"]["max_drawdown"]

    assert drawdown(aaa=0.5, same=0.5) == pytest.approx(-0.15)
    assert drawdown(aaa=0.5, later=0.5) == pytest.approx(-0.10)
    assert drawdown(aaa=0.5, hedge=0.5) == pytest.approx(0.0)


def test_the_path_starts_each_day_at_the_previous_close(viewer_client, tmp_path):
    """Down to 90 at the close of the 4th, then 72 (-20 %) at noon of the 5th."""
    prices = _prices({})
    prices["2024-01-04T23:00":"2024-01-05T11:00"] = 90.0
    prices[pd.Timestamp("2024-01-05T12:00", tz="UTC")] = 72.0
    _save(tmp_path, "aaa", prices)

    stats = _create(viewer_client, aaa=0.5)["combined_stats"]

    # Close of the 4th: 1 - 0.5 * 10 % = 0.95; noon of the 5th: 0.95 * (1 - 0.5 * 20 %).
    assert stats["max_drawdown"] == pytest.approx(0.95 * 0.90 - 1.0)
    assert stats["max_drawdown_basis"]["daily_max_drawdown"] == pytest.approx(-0.05)


@pytest.mark.parametrize("curve", ["daily", "full"])
def test_the_first_day_counts(viewer_client, tmp_path, curve):
    """Down to 80 within the first day, which then closes at 90."""
    prices = _prices({"2024-01-01T12:00": 80.0, "2024-01-01T23:00": 90.0})
    _save(tmp_path, "aaa", prices, curve=curve, entry="2024-01-01T05:00")
    _save(tmp_path, "slump", _prices({"2024-01-01T23:00": 90.0}), curve=curve,
          entry="2024-01-01T05:00")
    assert _create(viewer_client, aaa=1.0)["combined_stats"]["max_drawdown"] == pytest.approx(-0.20)
    stats = _create(viewer_client, slump=1.0)["combined_stats"]
    assert stats["max_drawdown"] == pytest.approx(-0.10)
    assert stats["max_drawdown_basis"]["daily_max_drawdown"] == pytest.approx(0.0)


def test_a_loss_on_the_very_first_bar_counts(viewer_client, tmp_path):
    """Bought at 100 on the first bar, which closes at 99.5 and is never seen again."""
    _save(tmp_path, "aaa", _prices({"2024-01-01T00:00": 99.5}), entry="2024-01-01T00:00")
    stats = _create(viewer_client, aaa=1.0)["combined_stats"]
    assert stats["max_drawdown_basis"]["basis"] == "bars"
    assert stats["max_drawdown"] == pytest.approx(-0.005)


def test_a_leveraged_portfolio_can_lose_more_than_everything(viewer_client, tmp_path):
    """As for a single backtest, the figure is not cut off at -100 %."""
    _save(tmp_path, "aaa", _prices({"2024-01-04T12:00": 80.0}))
    stats = _create(viewer_client, aaa=6.0)["combined_stats"]
    assert stats["max_drawdown"] == pytest.approx(-1.20)


def test_bars_of_different_length_are_compared_when_they_close(viewer_client, tmp_path):
    """The 4h bar from 08:00 closes at 12:00, long after the 1h bar from 09:00."""
    _save(tmp_path, "slow", _prices({"2024-01-04T08:00": 90.0}, freq="4h"), timeframe="4h")
    _save(tmp_path, "early", _prices({"2024-01-04T09:00": 80.0}))
    _save(tmp_path, "together", _prices({"2024-01-04T12:00": 80.0}))
    apart = _create(viewer_client, slow=0.5, early=0.5)["combined_stats"]
    overlapping = _create(viewer_client, slow=0.5, together=0.5)["combined_stats"]
    assert apart["max_drawdown"] == pytest.approx(-0.10)
    assert overlapping["max_drawdown"] == pytest.approx(-0.15)


def test_a_saved_bar_curve_needs_no_price_data(viewer_client, tmp_path):
    _save(tmp_path, "aaa", _prices({"2024-01-04T12:00": 80.0}), curve="full", data=False)
    stats = _create(viewer_client, aaa=1.0)["combined_stats"]
    assert stats["max_drawdown"] == pytest.approx(-0.20)
    assert stats["max_drawdown_basis"]["basis"] == "bars"


def test_missing_prices_keep_the_daily_figure_for_the_whole_portfolio(viewer_client, tmp_path):
    _save(tmp_path, "aaa", _prices({"2024-01-04T12:00": 80.0}))
    _save(tmp_path, "gone", _prices({}), data=False)

    portfolio = _create(viewer_client, aaa=0.5, gone=0.5)

    stats = portfolio["combined_stats"]
    assert stats["max_drawdown"] == pytest.approx(0.0)
    assert stats["max_drawdown_basis"]["basis"] == "daily"
    gone = next(c for c in portfolio["components"] if c["strategy_name"] == "gone")
    assert stats["max_drawdown_basis"]["reasons"] == {
        gone["component_id"]: "no 1h price data for GONE"
    }


def test_a_damaged_dataset_does_not_block_the_portfolio(viewer_client, tmp_path):
    _save(tmp_path, "aaa", _prices({}))
    [dataset] = (tmp_path / "ohlcv").rglob("*.parquet")
    dataset.write_bytes(b"not a parquet file")
    basis = _create(viewer_client, aaa=1.0)["combined_stats"]["max_drawdown_basis"]
    assert basis["basis"] == "daily"
    [reason] = basis["reasons"].values()
    assert "AAA" in reason or "cannot be read" in reason


def test_a_trade_without_a_price_does_not_block_the_portfolio(viewer_client, tmp_path):
    _save(tmp_path, "aaa", _prices({}))
    path = tmp_path / "backtests" / "aaa.trades.json"
    payload = json.loads(path.read_text())
    payload["trades"][0]["exits"][0]["price"] = None
    path.write_text(json.dumps(payload))
    basis = _create(viewer_client, aaa=1.0)["combined_stats"]["max_drawdown_basis"]
    assert basis["basis"] == "daily"
    assert list(basis["reasons"].values()) == [
        "its trades or price data cannot be read (TypeError)"
    ]


def test_a_daily_bar_run_needs_no_price_data(viewer_client, tmp_path):
    """Its daily closes are its bars."""
    prices = _prices({"2024-01-05": 80.0}, freq="D")
    _save(tmp_path, "aaa", prices, timeframe="1d", data=False)
    stats = _create(viewer_client, aaa=1.0)["combined_stats"]
    assert stats["max_drawdown_basis"]["basis"] == "bars"
    assert stats["max_drawdown"] == pytest.approx(-0.20)


def test_changed_prices_are_noticed_on_the_day_they_differ(viewer_client, tmp_path):
    prices = _prices({"2024-01-04T12:00": 80.0})
    _save(tmp_path, "aaa", prices)
    changed = prices.copy()
    changed[pd.Timestamp("2024-01-06T23:00", tz="UTC")] = 99.0
    frame = pd.DataFrame({"timestamp": changed.index, "volume": 1.0})
    for column in ("open", "high", "low", "close"):
        frame[column] = changed.to_numpy()
    write_ohlcv(tmp_path, "AAA", frame)

    stats = _create(viewer_client, aaa=1.0)["combined_stats"]

    assert stats["max_drawdown"] == pytest.approx(0.0)
    [reason] = stats["max_drawdown_basis"]["reasons"].values()
    assert "2024-01-06" in reason


def _save_with_realized_curve(
    tmp_path, prices: pd.Series, final: float = CAPITAL, timeframe: str = "1h"
) -> None:
    """As runs were saved before #196: the equity moves only when a trade closes."""
    _save(tmp_path, "aaa", prices, timeframe=timeframe)
    path = tmp_path / "backtests" / "aaa.trades.json"
    result = BacktestResult.load(path)
    result.equity_curve = [
        EquityPoint(time=f"2024-01-{day:02d}T00:00:00+00:00", equity=CAPITAL if day < 9 else final)
        for day in range(1, 11)
    ]
    del result.meta.data["equity_curve_basis"]
    result.save(path)


def test_an_old_curve_gets_the_losses_of_its_open_positions(viewer_client, tmp_path):
    """Down to 80 at the close of the 4th and to 60 the day after; the curve shows neither."""
    prices = _prices({"2024-01-05T12:00": 60.0})
    prices["2024-01-04T12:00":"2024-01-05T11:00"] = 80.0
    _save_with_realized_curve(tmp_path, prices)

    portfolio = _create(viewer_client, aaa=0.5)

    stats = portfolio["combined_stats"]
    # Close of the 4th: 1 - 0.5 * 20 % = 0.9; then 60 is 25 % below 80.
    assert stats["max_drawdown"] == pytest.approx(0.9 * (1 - 0.5 * 0.25) - 1.0)
    assert stats["max_drawdown_basis"]["daily_max_drawdown"] == pytest.approx(0.0)
    assert {point["equity"] for point in portfolio["combined_equity"]} == {CAPITAL}


def test_an_old_daily_bar_run_is_rebuilt_too(viewer_client, tmp_path):
    """One point per bar already, but without the open position."""
    _save_with_realized_curve(tmp_path, _prices({"2024-01-05": 80.0}, freq="D"), timeframe="1d")
    stats = _create(viewer_client, aaa=1.0)["combined_stats"]
    assert stats["max_drawdown"] == pytest.approx(-0.20)


def test_an_old_curve_must_still_match_where_nothing_is_open(viewer_client, tmp_path):
    _save_with_realized_curve(tmp_path, _prices({}), final=CAPITAL + 500.0)
    stats = _create(viewer_client, aaa=1.0)["combined_stats"]
    [reason] = stats["max_drawdown_basis"]["reasons"].values()
    assert "2024-01-09" in reason


def test_prices_adjusted_since_the_run_are_refused(viewer_client, tmp_path):
    """A 2:1 split halves the old prices; the fills at 100 are then impossible."""
    _save_with_realized_curve(tmp_path, _prices({}) / 2)
    stats = _create(viewer_client, aaa=1.0)["combined_stats"]
    assert stats["max_drawdown_basis"]["basis"] == "daily"
    [reason] = stats["max_drawdown_basis"]["reasons"].values()
    assert reason == "today's AAA price data do not contain its fill of 2024-01-02"


def test_the_daily_figures_do_not_change(viewer_client, tmp_path):
    """Same closes with and without a dip inside a day: only the drawdown differs."""
    moves = {"2024-01-04T23:00": 95.0, "2024-01-09T00:00": 110.0}
    _save(tmp_path, "calm", _prices(moves), exit_price=110.0)
    _save(tmp_path, "dips", _prices({**moves, "2024-01-06T12:00": 80.0}), exit_price=110.0)
    calm = _create(viewer_client, calm=1.0)
    dips = _create(viewer_client, dips=1.0)
    assert calm["combined_equity"] == dips["combined_equity"]
    for key in ("sharpe", "sortino", "cagr", "total_return", "max_drawdown_duration"):
        assert calm["combined_stats"][key] == dips["combined_stats"][key]
    for stats, expected in ((calm["combined_stats"], -0.05), (dips["combined_stats"], -0.20)):
        assert stats["max_drawdown_basis"]["basis"] == "bars"
        assert stats["max_drawdown"] == pytest.approx(expected)
        assert stats["calmar"] == pytest.approx(stats["cagr"] / -expected)


def test_the_engines_own_daily_storage_can_be_rebuilt(viewer_client, tmp_path):
    """A run whose bar curve was replaced by a daily one (#960) gets its dip back."""
    prices = _prices({"2024-01-08T12:00": 80.0})
    _save(tmp_path, "aaa", prices, curve="full")
    path = tmp_path / "backtests" / "aaa.trades.json"
    result = BacktestResult.load(path)
    result.equity_curve = result.equity_curve[:2] + result.equity_curve[-60:]
    attach_daily_equity(result, start=START, end=END)
    assert len(result.equity_curve) <= 12
    result.save(path)

    stats = _create(viewer_client, aaa=1.0)["combined_stats"]
    assert stats["max_drawdown"] == pytest.approx(-0.20)
