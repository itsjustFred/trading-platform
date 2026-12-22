"""Label archived Discord signals with their triple-barrier outcome (issue #308).

Reads the append-only ``signal_log`` archive like
``scripts/signal_archive_market_features.py`` and asks for every parsed entry
signal: which came first after the message, the signal's own stop, its own
target, or the time limit? One derived ``discord_signal_labels-<day>.jsonl``
sidecar per archive day, rewritten whole on every run.

The entry is the open of the first bar that starts at or after the message, so
no bar the author could already see counts. OHLC bars do not tell which side of
a bar came first: a bar that opens between the barriers and reaches both is
``ambiguous`` and counts as a stop. A signal the data cannot answer stays ``unlabelled`` with a reason.
Prices are the store's bid side, without costs.

    python -m scripts.signal_archive_labels
    python -m scripts.signal_archive_labels --since 2026-11-01 --time-limit-bars 48

Reads only; writes only under ``<data>/signal_log/``.
"""

from __future__ import annotations

# --- import-origin guard ---
import sys as _sys
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("signal_archive_labels")
# --- end import-origin guard ---

import argparse
import json
import math
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pandas as pd

from live_runner.signal_archive import ARCHIVE_DIR_NAME, ARCHIVE_SUFFIX
from live_runner.signal_sources.execution_timing import timeframe_seconds
from scripts.signal_archive_common import (
    archive_day,
    archive_files,
    dedupe_key,
    iter_records,
    parse_signal_time,
    signal_fields,
)
from shared import ohlcv_store
from shared.atomic_io import write_text_atomically
from shared.constants import DATA_DIR
from shared.logging import ensure_log_dir, get_logger, route_console_logs_to_stderr

logger = get_logger("signal-archive-labels")

LABELS_FILE_PREFIX = "discord_signal_labels-"
LABELS_SCHEMA_VERSION = 1
DEFAULT_TIME_LIMIT_BARS = 100

#: Longest distance between two bars that is still an ordinary market closure
#: (a holiday weekend). Beyond it bars are missing, and a barrier may have been
#: reached in between.
MAX_BAR_GAP = pd.Timedelta(days=5)

FrameLoader = Callable[[str, str], pd.DataFrame | None]


def _price(value: Any) -> float | None:
    if isinstance(value, bool):  # float(True) is 1.0
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _finished_bars_from(
    frame: pd.DataFrame, signal_time: pd.Timestamp, bar: pd.Timedelta, now: pd.Timestamp
) -> pd.DataFrame:
    """Bars that start at or after the signal and have ended by ``now``."""
    stamps = pd.to_datetime(frame["timestamp"], utc=True)
    wanted = (stamps >= signal_time) & (stamps + bar <= now)
    return frame.loc[wanted].assign(timestamp=stamps[wanted]).sort_values("timestamp")


def _outcome(
    bars: pd.DataFrame,
    *,
    side: int,
    stop: float,
    target: float,
    signal_time: pd.Timestamp,
    bar: pd.Timedelta,
    time_limit_bars: int,
) -> dict[str, Any]:
    """The label fields. ``side`` is +1 for long and -1 for short."""
    if bars.empty:
        return {"reason": "no_bars_after_signal"}
    max_gap = max(MAX_BAR_GAP, bar)
    entry = _price(bars.iloc[0]["open"])
    entry_time = bars.iloc[0]["timestamp"]
    if entry_time - signal_time > max_gap:
        return {"reason": "data_gap"}
    if entry is None:
        return {"reason": "bad_bar"}
    risk = side * (entry - stop)
    out: dict[str, Any] = {"entry_time": entry_time.isoformat(), "entry_price": entry}
    if risk <= 0 or side * (target - entry) <= 0:
        return {**out, "reason": "levels_on_wrong_side"}

    def _exit(outcome: str, row: Any, price: float, held: int, ambiguous: bool = False) -> dict:
        return {
            **out,
            "outcome": outcome,
            "ambiguous": ambiguous,
            "exit_time": row.timestamp.isoformat(),
            "exit_price": price,
            "return_r": side * (price - entry) / risk,
            "bars_held": held,
        }

    previous = entry_time
    for held, row in enumerate(bars.head(time_limit_bars).itertuples(index=False), 1):
        if row.timestamp - previous > max_gap:
            return {**out, "reason": "data_gap"}
        previous = row.timestamp
        prices = [_price(getattr(row, name)) for name in ("open", "high", "low", "close")]
        if any(price is None for price in prices):
            return {**out, "reason": "bad_bar"}
        opened, high, low, close = prices
        # A bar that opens beyond a barrier exits there; what follows in the
        # bar is too late to matter.
        if side * (opened - stop) <= 0:
            return _exit("stop", row, opened, held)
        if side * (opened - target) >= 0:
            return _exit("target", row, opened, held)
        worst, best = (low, high) if side > 0 else (high, low)
        stopped = side * (worst - stop) <= 0
        reached = side * (best - target) >= 0
        if stopped:
            return _exit("stop", row, stop, held, ambiguous=reached)
        if reached:
            return _exit("target", row, target, held)
        if held == time_limit_bars:
            return _exit("timeout", row, close, held)
    return {**out, "reason": "data_ends_early"}


def label_record(
    record: Mapping[str, Any],
    *,
    load_frame: FrameLoader,
    time_limit_bars: int = DEFAULT_TIME_LIMIT_BARS,
    now: pd.Timestamp | None = None,
) -> dict[str, Any] | None:
    """The label of one archive record, or ``None`` when it is no parsed signal."""
    fields = signal_fields(record)
    if fields is None:
        return None
    symbol, timeframe, created_at = fields
    signal = record["signal"]
    stop, target = _price(signal.get("stop_loss")), _price(signal.get("take_profit"))
    side = {"BUY": 1, "LONG": 1, "SELL": -1, "SHORT": -1}.get(
        str(signal.get("action") or "").strip().upper()
    )
    out: dict[str, Any] = {
        "type": "discord_signal_label",
        "schema_version": LABELS_SCHEMA_VERSION,
        "discord_message_id": str(record.get("discord_message_id") or ""),
        "message_created_at": record.get("message_created_at"),
        "bot_name": record.get("bot_name"),
        "account_id": record.get("account_id"),
        "symbol": symbol,
        "timeframe": timeframe or None,
        "side": {1: "long", -1: "short"}.get(side or 0),
        "stop_loss": stop,
        "take_profit": target,
        "time_limit_bars": time_limit_bars,
        "outcome": "unlabelled",
        "reason": None,
        "ambiguous": False,
        "entry_time": None,
        "entry_price": None,
        "exit_time": None,
        "exit_price": None,
        "return_r": None,
        "bars_held": None,
    }
    signal_time = parse_signal_time(created_at)
    if signal.get("signal_type") in {"exit", "partial_exit"}:
        return {**out, "reason": "exit_signal"}
    if side is None:
        return {**out, "reason": "unknown_action"}
    if stop is None or target is None:
        return {**out, "reason": "missing_stop_or_target"}
    if signal_time is None:
        return {**out, "reason": "bad_message_created_at"}
    try:
        bar_seconds = timeframe_seconds(timeframe) if timeframe else None
    except ValueError:
        bar_seconds = None
    if bar_seconds is None:
        return {**out, "reason": "unknown_timeframe"}
    frame = load_frame(symbol, timeframe)
    if frame is None or "timestamp" not in frame:
        return {**out, "reason": "no_ohlcv"}
    bar = pd.Timedelta(seconds=bar_seconds)
    bars = _finished_bars_from(
        frame, signal_time, bar, now if now is not None else pd.Timestamp.now(tz="UTC")
    )
    return out | _outcome(
        bars,
        side=side,
        stop=stop,
        target=target,
        signal_time=signal_time,
        bar=bar,
        time_limit_bars=time_limit_bars,
    )


def store_loader(data_root: Path, data_source: str = "") -> FrameLoader:
    """Load each dataset once; ``None`` when there is none or it is unreadable."""
    frames: dict[tuple[str, str], pd.DataFrame | None] = {}

    def _load(symbol: str, timeframe: str) -> pd.DataFrame | None:
        key = (symbol, timeframe)
        if key not in frames:
            frames[key] = None
            entry = ohlcv_store.find_dataset(
                data_root, symbol, timeframe, data_source=data_source
            )
            if entry is not None:
                try:
                    frames[key] = ohlcv_store.read_frame(entry)
                except Exception as exc:  # except-kind: loop-survival
                    logger.warning(
                        "OHLCV parquet unreadable; its signals stay unlabelled",
                        extra={"data": {"path": str(entry.path), "error": str(exc)}},
                    )
        return frames[key]

    return _load


def process_archive_file(
    input_path: Path,
    output_path: Path,
    *,
    load_frame: FrameLoader,
    time_limit_bars: int = DEFAULT_TIME_LIMIT_BARS,
    seen_keys: set[tuple[str, str, str]] | None = None,
) -> dict[str, int]:
    """Label one archive day into its sidecar. Returns the count per outcome."""
    counts = dict.fromkeys(("target", "stop", "timeout", "unlabelled"), 0)
    lines: list[str] = []
    seen = seen_keys if seen_keys is not None else set()
    for record in iter_records(input_path):
        key = dedupe_key(record)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        label = label_record(record, load_frame=load_frame, time_limit_bars=time_limit_bars)
        if label is None:
            continue
        counts[label["outcome"]] += 1
        lines.append(json.dumps(label, sort_keys=True))
    write_text_atomically(output_path, "".join(f"{line}\n" for line in lines))
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Data root holding ohlcv/ and signal_log/ (default: $DATA_DIR)",
    )
    parser.add_argument(
        "--signal-log-dir",
        default=None,
        help="Archive directory (default: <data-dir>/signal_log)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Sidecar directory (default: <signal-log-dir>/labels)",
    )
    parser.add_argument("--since", default="", help="Only archive days >= YYYY-MM-DD")
    parser.add_argument("--until", default="", help="Only archive days <= YYYY-MM-DD")
    parser.add_argument(
        "--time-limit-bars",
        type=int,
        default=DEFAULT_TIME_LIMIT_BARS,
        help="Bars, entry bar included, until a signal times out (default: %(default)s)",
    )
    parser.add_argument(
        "--data-source",
        default="",
        help="Restrict OHLCV selection to a source (see ohlcv_store.find_dataset)",
    )
    args = parser.parse_args(argv)
    if args.time_limit_bars < 1:
        parser.error("--time-limit-bars must be at least 1")
    ensure_log_dir()

    route_console_logs_to_stderr()

    data_root = Path(args.data_dir).expanduser() if args.data_dir else Path(DATA_DIR)
    signal_log_dir = (
        Path(args.signal_log_dir).expanduser()
        if args.signal_log_dir
        else data_root / ARCHIVE_DIR_NAME
    )
    output_dir = (
        Path(args.output_dir).expanduser() if args.output_dir else signal_log_dir / "labels"
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    files = archive_files(signal_log_dir, since=args.since, until=args.until)
    load_frame = store_loader(data_root, args.data_source)
    seen_keys: set[tuple[str, str, str]] = set()
    totals = dict.fromkeys(("target", "stop", "timeout", "unlabelled"), 0)
    for input_path in files:
        counts = process_archive_file(
            input_path,
            output_dir / f"{LABELS_FILE_PREFIX}{archive_day(input_path)}{ARCHIVE_SUFFIX}",
            load_frame=load_frame,
            time_limit_bars=args.time_limit_bars,
            seen_keys=seen_keys,
        )
        for outcome, count in counts.items():
            totals[outcome] += count
    print(
        f"signal_archive_labels: {len(files)} file(s), "
        + ", ".join(f"{count} {outcome}" for outcome, count in totals.items())
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
