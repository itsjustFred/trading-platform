"""Tests for tools/mt5_ci/read_trade_export.py.

The reader maps the TradeExport.mqh deals CSV onto the normalised trade-list
schema (``trades.parquet`` columns, #541). Pinned here: the commission/swap
sign convention (MT5 books them negative; the platform's ``fees`` is a
positive cost), UTC timestamp parsing, the server-offset escape hatch, and
the refusal cases for files that are not trade exports.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "tools" / "mt5_ci" / "read_trade_export.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("mt5_ci_read_trade_export", str(SCRIPT))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


reader = _load_module()

HEADER = (
    "position_id,symbol,direction,volume,contract_size,open_time,open_price,"
    "close_time,close_price,sl,tp,commission,swap,profit,magic,exit_count,"
    "comment,reason"
)

CSV = HEADER + "\n" + "\n".join(
    [
        "101,EURUSD_CI,LONG,0.10,100000,2026.02.25 17:15:00,1.17981,"
        "2026.02.25 22:55:00,1.18058,,,-0.50,0.00,259.49,123456,1,"
        "tp 1.18058,deal",
        "102,EURUSD_CI,SHORT,0.20,100000,2026.02.26 17:30:00,1.17855,"
        "2026.02.26 22:55:00,1.17987,,,-1.00,-0.25,-500.28,123456,2,"
        "sl 1.17987,stop_loss",
    ]
) + "\n"


def _write(tmp_path: Path, text: str = CSV) -> Path:
    path = tmp_path / "te_trades.csv"
    path.write_text(text, encoding="utf-8")
    return path


def test_reads_two_positions(tmp_path: Path) -> None:
    rows = reader.read_mt5_trade_export(_write(tmp_path))
    assert len(rows) == 2
    long_trade = rows[0]

    assert long_trade["trade_id"] == 101
    assert long_trade["direction"] == "LONG"
    assert long_trade["symbol"] == "EURUSD_CI"
    assert long_trade["entry_price"] == pytest.approx(1.17981)
    assert long_trade["exit_price"] == pytest.approx(1.18058)
    # quantity = lots * contract_size = 0.10 * 100000 = 10000 units.
    assert long_trade["quantity"] == pytest.approx(10000.0)
    assert long_trade["exit_count"] == 1
    assert long_trade["pnl"] == pytest.approx(259.49)
    # fees = -(commission + swap) = -(-0.50 + 0.00) = 0.50
    assert long_trade["fees"] == pytest.approx(0.50)
    assert long_trade["net_pnl"] == pytest.approx(259.49 - 0.50)
    assert long_trade["exit_reason"] == "deal"
    assert long_trade["holding_bars"] is None


def test_short_position_swap_and_reason(tmp_path: Path) -> None:
    rows = reader.read_mt5_trade_export(_write(tmp_path))
    short_trade = rows[1]
    assert short_trade["direction"] == "SHORT"
    # fees = -(-1.00 + -0.25) = 1.25
    assert short_trade["fees"] == pytest.approx(1.25)
    assert short_trade["net_pnl"] == pytest.approx(-500.28 - 1.25)
    assert short_trade["exit_reason"] == "stop_loss"
    assert short_trade["exit_count"] == 2


def test_timestamps_are_utc(tmp_path: Path) -> None:
    rows = reader.read_mt5_trade_export(_write(tmp_path))
    entry = rows[0]["entry_time"]
    assert isinstance(entry, pd.Timestamp)
    assert entry.tz is not None
    assert entry.isoformat() == "2026-02-25T17:15:00+00:00"


def test_server_offset_shifts_to_utc(tmp_path: Path) -> None:
    rows = reader.read_mt5_trade_export(_write(tmp_path), server_offset="+02:00")
    assert rows[0]["entry_time"].isoformat() == "2026-02-25T15:15:00+00:00"


@pytest.mark.parametrize(
    "offset", ["02:00", "++02:00", "abc", "+2", "+0200", "+02:0", "GMT+2"]
)
def test_malformed_server_offset_refused(tmp_path: Path, offset: str) -> None:
    """A malformed offset must fail loudly — silently parsing it would
    shift every timestamp in the trade list."""
    path = _write(tmp_path)
    with pytest.raises(ValueError, match="server offset"):
        reader.read_mt5_trade_export(path, server_offset=offset)


def test_missing_column_refused(tmp_path: Path) -> None:
    bad = HEADER.replace(",reason", "") + "\n101,EURUSD_CI,LONG,0.1,,,,,,,,,,,1,,\n"
    path = _write(tmp_path, bad)
    with pytest.raises(ValueError, match="missing columns"):
        reader.read_mt5_trade_export(path)


def test_bad_direction_refused(tmp_path: Path) -> None:
    bad = CSV.replace(",LONG,", ",HOLD,", 1)
    path = _write(tmp_path, bad)
    with pytest.raises(ValueError, match="direction"):
        reader.read_mt5_trade_export(path)


def test_missing_contract_size_refused(tmp_path: Path) -> None:
    old_header = HEADER.replace(",contract_size", "")
    row = CSV.splitlines()[1].split(",")
    row.remove("100000")
    bad = old_header + "\n" + ",".join(row) + "\n"
    path = _write(tmp_path, bad)
    with pytest.raises(ValueError, match="missing columns"):
        reader.read_mt5_trade_export(path)


def test_zero_contract_size_refused(tmp_path: Path) -> None:
    bad = CSV.replace(",100000,", ",0,", 1)
    path = _write(tmp_path, bad)
    with pytest.raises(ValueError, match="contract_size"):
        reader.read_mt5_trade_export(path)


def test_contract_size_override_replaces_column(tmp_path: Path) -> None:
    rows = reader.read_mt5_trade_export(_write(tmp_path), contract_size=1.0)
    assert rows[0]["quantity"] == pytest.approx(0.10)


def test_write_and_read_parquet_roundtrip(tmp_path: Path) -> None:
    rows = reader.read_mt5_trade_export(_write(tmp_path))
    out = tmp_path / "trades.parquet"
    reader.write_trade_list(rows, out)
    back = reader.read_trade_list_parquet(out)
    assert len(back) == 2
    assert back[0]["trade_id"] == 101
    assert back[0]["entry_time"] == rows[0]["entry_time"]
    assert back[0]["net_pnl"] == pytest.approx(rows[0]["net_pnl"])
    # Schema columns are exactly the trades.parquet set.
    frame = pd.read_parquet(out)
    assert list(frame.columns) == reader.TRADE_LIST_COLUMNS
