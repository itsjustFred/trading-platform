#!/usr/bin/env python3
"""Read a ``TradeExport.mqh`` deals CSV into the normalised trade list.

The MT5 side of a parity run (#476/#477) produces ``<prefix>_trades.csv`` —
one row per closed position, deals grouped by ``DEAL_POSITION_ID`` — from the
tester agent's ``MQL5\\Files`` sandbox. This reader maps it onto the same
trade-list schema ``runner.job`` writes as ``trades.parquet`` (#541):

    trade_id, symbol, direction, entry_time, entry_price, quantity,
    exit_time, exit_price, exit_count, pnl, net_pnl, fees, exit_reason,
    holding_bars

Field mapping:

- ``pnl`` is ``DEAL_PROFIT`` summed over the position's deals (gross of
  commission/swap, matching the platform's gross ``pnl``).
- ``fees`` is ``-(commission + swap)``: MT5 books both as negative deal
  amounts, the platform convention is a positive cost subtracted from gross
  (``net_pnl == pnl - fees``; a net swap credit stays negative, as documented
  on ``shared.models.Trade.fees``).
- ``net_pnl`` is ``profit + commission + swap`` — the balance delta.
- ``exit_count`` is the number of closing deals (partial closes collapse to
  the aggregate row, same as ``trades.parquet``).
- ``close_price`` is the volume-weighted mean of the exit deals — the same
  basis ``runner.job`` uses for ``trades.parquet``'s ``exit_price``.
- ``quantity`` is ``volume`` (MT5 lots) times ``contract_size``. The EA
  exports ``contract_size`` from the symbol spec
  (``SYMBOL_TRADE_CONTRACT_SIZE``); ``--contract-size`` overrides it for
  every row when the spec value is known to be wrong (e.g. a custom symbol
  whose contract size does not match the platform's unit convention).
- ``holding_bars`` is ``None``: the deal history carries no bar count.
- ``sl``/``tp`` are exported empty — deal history does not record the
  position's stops — and are not part of the normalised schema.

Timestamps: the CSV holds tester server time ``YYYY.MM.DD HH:MM:SS``. On the
CI custom symbol built from UTC bars that is UTC (docs/mt5_trade_export.md);
the reader parses it as UTC. ``--server-offset`` exists only for reading
exports from a broker-time symbol, where the offset is applied before the
UTC stamp.

Usage::

    python tools/mt5_ci/read_trade_export.py --input te_trades.csv \\
        --output trades.parquet
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path
from typing import Any

import pandas as pd

#: Columns of the normalised trade list — the ``trades.parquet`` schema from
#: ``runner.job`` (#541). Order matters for parquet readers downstream.
TRADE_LIST_COLUMNS = [
    "trade_id",
    "symbol",
    "direction",
    "entry_time",
    "entry_price",
    "quantity",
    "exit_time",
    "exit_price",
    "exit_count",
    "pnl",
    "net_pnl",
    "fees",
    "exit_reason",
    "holding_bars",
]

_MT5_TIME_FORMAT = "%Y.%m.%d %H:%M:%S"

_REQUIRED_CSV_COLUMNS = {
    "position_id",
    "symbol",
    "direction",
    "volume",
    "contract_size",
    "open_time",
    "open_price",
    "close_time",
    "close_price",
    "commission",
    "swap",
    "profit",
    "exit_count",
    "reason",
}


_SERVER_OFFSET_RE = re.compile(r"^([+-])(\d{1,2}):(\d{2})$")


def _parse_server_offset(offset: str) -> pd.Timedelta:
    """``+HH:MM`` / ``-HH:MM`` -> Timedelta; empty -> zero. Anything else
    is refused — a malformed offset must not silently shift timestamps."""
    offset = offset.strip()
    if not offset:
        return pd.Timedelta(0)
    match = _SERVER_OFFSET_RE.match(offset)
    if match is None:
        raise ValueError(
            f"server offset must look like '+HH:MM' or '-HH:MM', got {offset!r}"
        )
    sign = 1 if match.group(1) == "+" else -1
    return sign * pd.Timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))


def _parse_mt5_time(value: Any, *, server_offset: str = "") -> pd.Timestamp:
    """Parse ``YYYY.MM.DD HH:MM:SS`` as UTC, optionally shifting by a fixed
    server-time offset (``+HH:MM`` applied to reach UTC)."""
    ts = pd.to_datetime(str(value).strip(), format=_MT5_TIME_FORMAT, utc=True)
    if server_offset:
        ts = ts - _parse_server_offset(server_offset)
    return pd.Timestamp(ts)


def _contract_size_of(rec: Any, *, override: float | None, index: int) -> float:
    """Effective contract size for one row: the explicit override when
    given, else the exported ``contract_size`` column. Must be finite and
    positive — a zero would silently turn quantities into zero."""
    if override is not None:
        value = override
    else:
        try:
            value = float(rec["contract_size"])
        except (TypeError, ValueError):
            raise ValueError(
                f"row {index}: contract_size is not a number: "
                f"{rec['contract_size']!r}"
            ) from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"row {index}: contract_size must be positive, got {value!r}"
        )
    return value


def read_mt5_trade_export(
    path: str | Path,
    *,
    server_offset: str = "",
    contract_size: float | None = None,
) -> list[dict[str, Any]]:
    """Read one ``<prefix>_trades.csv`` into normalised trade-list rows.

    ``contract_size`` overrides the per-row ``contract_size`` column for
    every row (explicit input for symbols whose spec value does not match
    the platform's unit convention).

    Returns a list of dicts keyed by :data:`TRADE_LIST_COLUMNS`; times are
    ``pd.Timestamp`` in UTC.
    """
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = _REQUIRED_CSV_COLUMNS - set(frame.columns)
    if missing:
        raise ValueError(
            f"{path}: not a TradeExport deals CSV — missing columns "
            f"{sorted(missing)}"
        )

    rows: list[dict[str, Any]] = []
    for index, (_, rec) in enumerate(frame.iterrows()):
        direction = str(rec["direction"]).strip().upper()
        if direction not in ("LONG", "SHORT"):
            raise ValueError(
                f"{path}: position {rec['position_id']} has direction "
                f"{rec['direction']!r}, expected LONG or SHORT"
            )
        profit = float(rec["profit"])
        commission = float(rec["commission"])
        swap = float(rec["swap"])
        fees = -(commission + swap)
        lots = float(rec["volume"])
        rows.append(
            {
                "trade_id": int(rec["position_id"]),
                "symbol": str(rec["symbol"]).strip(),
                "direction": direction,
                "entry_time": _parse_mt5_time(rec["open_time"], server_offset=server_offset),
                "entry_price": float(rec["open_price"]),
                # MT5 volume is in lots; the platform's quantity is units.
                "quantity": lots * _contract_size_of(
                    rec, override=contract_size, index=index
                ),
                "exit_time": _parse_mt5_time(rec["close_time"], server_offset=server_offset),
                "exit_price": float(rec["close_price"]),
                "exit_count": int(rec["exit_count"]),
                "pnl": profit,
                "net_pnl": profit + commission + swap,
                "fees": fees,
                "exit_reason": str(rec["reason"]).strip() or None,
                "holding_bars": None,
            }
        )
    return rows


def write_trade_list(rows: list[dict[str, Any]], path: str | Path) -> None:
    """Write normalised rows as ``trades.parquet`` (the #541 schema)."""
    frame = pd.DataFrame(rows, columns=TRADE_LIST_COLUMNS)
    for column in ("entry_time", "exit_time"):
        frame[column] = pd.to_datetime(frame[column], utc=True, errors="coerce")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)


def read_trade_list_parquet(path: str | Path) -> list[dict[str, Any]]:
    """Read a ``trades.parquet`` back into normalised rows."""
    frame = pd.read_parquet(path)
    missing = set(TRADE_LIST_COLUMNS) - set(frame.columns)
    if missing:
        raise ValueError(f"{path}: not a trades.parquet — missing {sorted(missing)}")
    return frame[TRADE_LIST_COLUMNS].to_dict("records")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", required=True, type=Path, help="te_trades.csv")
    parser.add_argument("--output", required=True, type=Path, help="trades.parquet")
    parser.add_argument(
        "--server-offset",
        default="",
        help="fixed server->UTC offset like '+02:00' for broker-time symbols; "
        "leave empty for the UTC custom symbol",
    )
    parser.add_argument(
        "--contract-size",
        type=float,
        default=None,
        help="override the per-row contract_size column (explicit input; "
        "default uses the SYMBOL_TRADE_CONTRACT_SIZE the EA exported)",
    )
    args = parser.parse_args(argv)
    rows = read_mt5_trade_export(
        args.input,
        server_offset=args.server_offset,
        contract_size=args.contract_size,
    )
    write_trade_list(rows, args.output)
    print(f"wrote {args.output}: {len(rows)} trades")
    return 0


if __name__ == "__main__":
    sys.exit(main())
