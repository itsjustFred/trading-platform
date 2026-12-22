"""Tests for scripts/signal_archive_labels.py (issue #308, triple-barrier labels)."""

from __future__ import annotations

import json
import types
from pathlib import Path

import pandas as pd
import pytest

from scripts import signal_archive_labels as labels
from shared import ohlcv_store

LATER = pd.Timestamp("2026-02-01", tz="UTC")
QUIET = (100.0, 101.0, 99.0, 100.5)


def _record(message_id: str = "m1", *, created_at="2026-01-05T00:30:00+00:00", **signal) -> dict:
    return {
        "type": "discord_signal_received",
        "discord_message_id": message_id,
        "message_created_at": created_at,
        "bot_name": "nitro",
        "account_id": None,
        "parse_status": "parsed",
        "signal": {
            "symbol": "AAPL",
            "timeframe": "1h",
            "action": "BUY",
            "stop_loss": 95.0,
            "take_profit": 110.0,
            "signal_type": "entry",
            **signal,
        },
    }


SHORT = {"action": "SELL", "stop_loss": 105.0, "take_profit": 90.0}


def _bars(*rows: tuple[float, float, float, float], start="2026-01-05T01:00") -> pd.DataFrame:
    """Hourly (open, high, low, close) bars; the first one is the entry bar."""
    frame = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
    frame.insert(0, "timestamp", pd.date_range(start, periods=len(rows), freq="1h", tz="UTC"))
    return frame


def _label(record: dict, frame: pd.DataFrame | None, limit: int = 3, now=LATER) -> dict:
    result = labels.label_record(
        record, load_frame=lambda _symbol, _timeframe: frame, time_limit_bars=limit, now=now
    )
    assert result is not None
    return result


@pytest.mark.parametrize(
    ("signal", "second_bar", "expected"),
    [
        ({}, (100, 110, 99, 105), ("target", 110.0, 2.0, 2, False)),
        ({}, (100, 101, 95, 99), ("stop", 95.0, -1.0, 2, False)),
        ({}, (100, 110, 95, 105), ("stop", 95.0, -1.0, 2, True)),
        (SHORT, (100, 101, 90, 95), ("target", 90.0, 2.0, 2, False)),
        (SHORT, (100, 105, 99, 101), ("stop", 105.0, -1.0, 2, False)),
        (SHORT, (100, 105, 90, 95), ("stop", 105.0, -1.0, 2, True)),
        # Opens beyond a barrier: exit at the open. The rest of the bar is not
        # ambiguous any more, whatever it reaches.
        ({}, (93, 111, 92, 100), ("stop", 93.0, -1.4, 2, False)),
        ({}, (112, 113, 94, 100), ("target", 112.0, 2.4, 2, False)),
        (SHORT, (107, 108, 89, 100), ("stop", 107.0, -1.4, 2, False)),
        (SHORT, (88, 106, 87, 100), ("target", 88.0, 2.4, 2, False)),
    ],
)
def test_the_first_barrier_reached_decides(signal, second_bar, expected):
    result = _label(_record(**signal), _bars(QUIET, second_bar, QUIET))

    outcome, price, return_r, held, ambiguous = expected
    assert result["outcome"] == outcome
    assert result["exit_price"] == price
    assert result["return_r"] == pytest.approx(return_r)
    assert result["bars_held"] == held
    assert result["ambiguous"] is ambiguous
    assert result["exit_time"] == "2026-01-05T02:00:00+00:00"
    assert result["reason"] is None


def test_the_entry_bar_counts():
    result = _label(_record(), _bars((100, 111, 99, 100)))

    assert (result["outcome"], result["bars_held"]) == ("target", 1)
    assert result["entry_price"] == 100.0


@pytest.mark.parametrize(("signal", "return_r"), [({}, 0.4), (SHORT, -0.4)])
def test_the_time_limit_exits_at_the_close_of_its_last_bar(signal, return_r):
    rows = [QUIET, QUIET, (100, 103, 99, 102), (100, 120, 80, 100)]

    result = _label(_record(**signal), _bars(*rows), limit=3)

    assert (result["outcome"], result["exit_price"], result["bars_held"]) == ("timeout", 102.0, 3)
    assert result["return_r"] == pytest.approx(return_r)
    assert result["time_limit_bars"] == 3


@pytest.mark.parametrize(
    ("created_at", "entry_time"),
    [
        ("2026-01-05T00:59:59+00:00", "2026-01-05T01:00:00+00:00"),
        ("2026-01-05T01:00:00+00:00", "2026-01-05T01:00:00+00:00"),
        ("2026-01-05T01:00:01+00:00", "2026-01-05T02:00:00+00:00"),
    ],
)
def test_the_entry_is_the_first_bar_that_starts_after_the_message(created_at, entry_time):
    frame = _bars(QUIET, QUIET, QUIET, QUIET, QUIET)

    assert _label(_record(created_at=created_at), frame)["entry_time"] == entry_time


def test_bars_before_the_entry_change_nothing():
    frame = _bars(QUIET, QUIET, (100, 111, 99, 100), start="2026-01-05T00:00")
    before = _label(_record(), frame)

    frame.loc[0, ["open", "high", "low", "close"]] = [100, 1000, 1, 100]

    assert before["outcome"] == "target"
    assert _label(_record(), frame) == before


def test_a_bar_that_is_still_forming_is_not_used():
    """Its close is not final, so it can neither time out nor be the entry."""
    frame = _bars(QUIET, QUIET, QUIET)

    result = _label(_record(), frame, now=pd.Timestamp("2026-01-05T03:59", tz="UTC"))

    assert result["reason"] == "data_ends_early"


@pytest.mark.parametrize(
    ("signal", "frame", "reason"),
    [
        ({"stop_loss": None}, _bars(QUIET), "missing_stop_or_target"),
        ({"take_profit": None}, _bars(QUIET), "missing_stop_or_target"),
        ({"stop_loss": True}, _bars(QUIET), "missing_stop_or_target"),
        ({"stop_loss": 100.0}, _bars(QUIET), "levels_on_wrong_side"),
        ({"take_profit": 100.0}, _bars(QUIET), "levels_on_wrong_side"),
        ({"action": "SELL"}, _bars(QUIET), "levels_on_wrong_side"),
        ({"action": "HOLD"}, _bars(QUIET), "unknown_action"),
        ({"signal_type": "exit"}, _bars(QUIET), "exit_signal"),
        ({"signal_type": "partial_exit"}, _bars(QUIET), "exit_signal"),
        ({"timeframe": ""}, _bars(QUIET), "unknown_timeframe"),
        ({}, None, "no_ohlcv"),
        ({}, pd.DataFrame(), "no_ohlcv"),
        ({}, _bars(QUIET, start="2026-01-04T01:00"), "no_bars_after_signal"),
        ({}, _bars(QUIET, start="2026-01-20T01:00"), "data_gap"),
        ({}, _bars(QUIET, QUIET), "data_ends_early"),
        ({}, _bars(QUIET, (100, float("nan"), 99, 100), (100, 111, 99, 100)), "bad_bar"),
        ({}, _bars((float("nan"), 101, 99, 100)), "bad_bar"),
    ],
)
def test_a_signal_the_data_cannot_answer_stays_unlabelled(signal, frame, reason):
    result = _label(_record(**signal), frame)

    assert (result["outcome"], result["reason"]) == ("unlabelled", reason)
    assert result["exit_price"] is None and result["return_r"] is None


def test_missing_bars_between_two_bars_are_not_skipped_over():
    """The stop may have been reached in the hole."""
    frame = pd.concat([_bars(QUIET), _bars((100, 111, 99, 100), start="2026-01-12T01:00")])

    assert _label(_record(), frame)["reason"] == "data_gap"


def test_a_holiday_weekend_is_not_a_gap():
    frame = pd.concat([_bars(QUIET), _bars((100, 111, 99, 100), start="2026-01-09T01:00")])

    assert _label(_record(), frame)["outcome"] == "target"


@pytest.mark.parametrize(("days", "outcome"), [(7, "target"), (14, "unlabelled")])
def test_a_missing_weekly_bar_is_a_gap(days, outcome):
    second = str(pd.Timestamp("2026-01-11") + pd.Timedelta(days=days))
    frame = pd.concat(
        [_bars(QUIET, start="2026-01-11"), _bars((100, 111, 99, 100), start=second)]
    )

    result = _label(_record(timeframe="1w"), frame, now=pd.Timestamp("2026-03-01", tz="UTC"))

    assert result["outcome"] == outcome


def test_a_bad_message_time_is_named():
    assert _label(_record(created_at="soon"), _bars(QUIET))["reason"] == "bad_message_created_at"


def _run(root: Path, *args: str) -> list[dict]:
    assert labels.main(["--data-dir", str(root), *args]) == 0
    out = root / "signal_log" / "labels"
    return [
        json.loads(line)
        for path in sorted(out.glob("discord_signal_labels-*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


def test_the_command_labels_the_archive_against_the_real_store(tmp_path, capsys):
    ohlcv_store.write_frame(
        tmp_path,
        "yfinance",
        "AAPL",
        "1h",
        _bars(QUIET, (100, 111, 99, 100), QUIET).assign(volume=1.0),
        asset_class="equity",
        region="US",
    )
    archive = tmp_path / "signal_log"
    archive.mkdir()
    first, second = (archive / f"discord_signals-2026-01-0{day}.jsonl" for day in (5, 6))
    rejected = {**_record("m9"), "parse_status": "rejected", "signal": None}
    first.write_text(
        "\n".join(
            [
                json.dumps(_record("m1")),
                '{"type": "discord_signal_rec',
                json.dumps(rejected),
                json.dumps({**_record("m1"), "type": "discord_signal_decision"}),
                json.dumps(_record("m2", symbol="NOPE")),
            ]
        ),
        encoding="utf-8",
    )
    # A restart archives the same message again, here into the next day's file.
    second.write_text(json.dumps(_record("m1")) + "\n", encoding="utf-8")
    raw = first.read_bytes()

    result = _run(tmp_path)

    assert [(r["discord_message_id"], r["outcome"], r["reason"]) for r in result] == [
        ("m1", "target", None),
        ("m2", "unlabelled", "no_ohlcv"),
    ]
    assert "2 file(s), 1 target, 0 stop, 0 timeout, 1 unlabelled" in capsys.readouterr().out
    assert _run(tmp_path) == result
    assert first.read_bytes() == raw


def test_an_unreadable_parquet_costs_only_its_own_signals(tmp_path, monkeypatch):
    calls = []
    entry = types.SimpleNamespace(path=Path("x.parquet"))

    def _broken(dataset):
        calls.append(dataset)
        raise OSError("truncated")

    monkeypatch.setattr(labels.ohlcv_store, "find_dataset", lambda *_a, **_k: entry)
    monkeypatch.setattr(labels.ohlcv_store, "read_frame", _broken)
    load = labels.store_loader(tmp_path)

    assert load("AAPL", "1h") is None
    assert load("AAPL", "1h") is None
    assert len(calls) == 1


def test_a_time_limit_below_one_bar_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        labels.main(["--data-dir", str(tmp_path), "--time-limit-bars", "0"])
