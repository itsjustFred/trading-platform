#!/usr/bin/env python3
"""Export OHLCV M1 bars as MT5 custom-symbol import files (#477).

Reads the same ``shared.ohlcv_store`` datasets the platform job uses and
writes, per symbol:

- ``<custom_symbol>_M1.csv`` — the tab-separated "export bars" format
  ``ImportCustomSymbol.mq5`` consumes (bid OHLC plus a per-bar spread in
  points derived from ``ask_* - bid_*``),
- ``imports/<custom_symbol>.txt`` — the key=value parameter file the import
  script reads from ``MQL5\\Files``,
- ``symbols.json`` — the manifest the Windows workflow loops over, plus the
  sha256 of the OHLCV manifest the bars came from (``ohlcv_manifest_sha``).

Run from the repository root as a module::

    python -m tools.mt5_ci.export_mt5_bars \\
        --plan parity/mt5/mt5_plan.json --data-root .cache/ohlcv \\
        --source dukascopy --out-dir parity/mt5/mt5_data
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from shared import ohlcv_store
from tools.mt5_ci.contract_specs import contract_spec


class ExportError(RuntimeError):
    """The OHLCV data cannot produce a usable MT5 custom symbol."""


def _num(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return math.nan
    return number if math.isfinite(number) else math.nan


def _price_text(value: float) -> str:
    # Fixed notation: MT5 StringToDouble accepts it and it never emits
    # scientific notation for index-sized prices.
    return f"{value:.10f}".rstrip("0").rstrip(".") or "0"


def _side(frame: pd.DataFrame, name: str) -> pd.Series:
    if name not in frame.columns:
        return pd.Series(math.nan, index=frame.index, dtype="float64")
    return pd.to_numeric(frame[name], errors="coerce")


def _spread_points(frame: pd.DataFrame, point: float) -> pd.Series:
    """Per-bar spread in MT5 points from the two-sided quote columns."""
    close = _side(frame, "close")
    # Per-bar fallback: prefer the close-side spread, use the open-side
    # spread on bars where ask_close is missing.
    spread_close = _side(frame, "ask_close") - close
    spread_open = _side(frame, "ask_open") - _side(frame, "open")
    spread_price = spread_close.where(spread_close.notna(), spread_open)
    usable = spread_price.notna() & (spread_price > 0)
    if not bool(usable.any()):
        raise ExportError(
            "M1 frame has no usable ask_* quote columns; the MT5 custom "
            "symbol would silently run single-price while the platform job "
            "requires fills: bid_ask"
        )
    # MT5 spreads are integer points; round-to-nearest is unbiased, while
    # floor/ceil would systematically favour one side of the parity check.
    points = (spread_price.where(usable) / point).round().fillna(0).astype(int)
    return points.clip(lower=0)


def _write_rates_csv(frame: pd.DataFrame, *, path: Path, point: float) -> int:
    required = {"timestamp", "open", "high", "low", "close"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ExportError(f"M1 frame is missing columns: {missing}")
    work = frame.copy()
    for column in ("open", "high", "low", "close", "volume"):
        work[column] = pd.to_numeric(work[column], errors="coerce")
    work = work.dropna(subset=["open", "high", "low", "close"])
    if work.empty:
        raise ExportError("M1 frame has no rows with usable OHLC after filtering")
    work = work.sort_values("timestamp")
    spread = _spread_points(work, point)

    lines = [
        "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>"
    ]
    timestamps = pd.to_datetime(work["timestamp"], utc=True)
    for ts, (_, row), spread_points in zip(
        timestamps, work.iterrows(), spread.tolist(), strict=True
    ):
        stamp = ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo else ts
        volume = row.get("volume")
        tick_volume = 0 if pd.isna(volume) else round(float(volume))
        lines.append(
            "\t".join(
                [
                    stamp.strftime("%Y.%m.%d"),
                    stamp.strftime("%H:%M:%S"),
                    _price_text(float(row["open"])),
                    _price_text(float(row["high"])),
                    _price_text(float(row["low"])),
                    _price_text(float(row["close"])),
                    str(tick_volume),
                    "0",
                    str(int(spread_points)),
                ]
            )
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")  # NOSONAR
    return len(lines) - 1


def _write_import_params(*, path: Path, spec_params: dict[str, object], csv_rel: str) -> None:
    params = dict(spec_params)
    params["csv"] = csv_rel
    text = "".join(f"{key}={value}\r\n" for key, value in params.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="ascii", newline="")  # NOSONAR


def export_plan(
    plan: dict[str, Any],
    *,
    data_root: str | Path,
    source: str,
    out_dir: str | Path,
    timeframe: str = "1m",
) -> dict[str, Any]:
    """Materialise the MT5 import files for every symbol in ``plan``."""
    root = Path(data_root)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)  # NOSONAR
    symbols_out: list[dict[str, Any]] = []
    for item in plan.get("symbols") or []:
        symbol = str(item.get("symbol") or "").strip().upper()
        spec = contract_spec(symbol)
        start = str(item.get("from") or "")
        end = str(item.get("to") or "")
        if not start or not end:
            raise ExportError(f"plan symbol {symbol!r} is missing from/to")
        entry, frame = ohlcv_store.load_dataset(
            root, symbol, timeframe, start=start, end=end, data_source=source
        )
        if entry is None:
            raise ExportError(
                f"no {symbol}/{timeframe} dataset under source {source!r} in "
                f"{ohlcv_store.store_root(root)}; run fetch-ohlcv first"
            )
        if frame.empty:
            raise ExportError(f"{symbol}/{timeframe} has no bars in {start}..{end}")

        csv_name = f"{spec.custom_symbol}_M1.csv"
        csv_path = out / csv_name
        bars = _write_rates_csv(frame, path=csv_path, point=spec.point)
        params_name = f"{spec.custom_symbol}.txt"
        params_path = out / "imports" / params_name
        _write_import_params(
            path=params_path,
            spec_params=spec.mt5_params(),
            csv_rel=f"mt5_ci\\{csv_name}",
        )
        symbols_out.append(
            {
                "symbol": symbol,
                "custom_symbol": spec.custom_symbol,
                "csv": csv_name,
                "params": params_name,
                "bars": bars,
                "from": start,
                "to": end,
                "point": spec.point,
                "contract_size": spec.contract_size,
            }
        )
    # The digest of runner.job.manifest_sha256, which the platform side records.
    store_manifest = ohlcv_store.manifest_path(root, source).read_bytes()
    manifest = {
        "ohlcv_manifest_sha": hashlib.sha256(store_manifest).hexdigest(),
        "symbols": symbols_out,
    }
    (out / "symbols.json").write_text(  # NOSONAR
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--source", default="dukascopy")
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--timeframe", default="1m")
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"))  # NOSONAR
        manifest = export_plan(
            plan,
            data_root=args.data_root,
            source=args.source,
            out_dir=args.out_dir,
            timeframe=args.timeframe,
        )
    except (OSError, json.JSONDecodeError, ExportError, KeyError) as exc:
        print(f"export_mt5_bars: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"symbols": len(manifest["symbols"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
