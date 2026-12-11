"""Shared deterministic fixtures for the engine-behavior and strategy tests.

Single source of the trend/consolidation OHLCV series, the bundled SMA
crossover strategy text, the OHLCV-on-disk parquet helpers, the
``TP_TEST_OHLCV_DIR`` dataset-gate resolution used by
``tests/strategies/conftest.py``, and ``with_zero_fees`` for engine contract
tests.
"""

from __future__ import annotations

import atexit
import math
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import pandas as pd

#: Opt-in dataset root for locally run, dataset-backed tests (see the strategy
#: data gate in ``tests/strategies/conftest.py``). Read-only by design, so
#: pointing it at a real dataset cannot trip the repo data-dir guard.
TEST_OHLCV_DIR_ENV = "TP_TEST_OHLCV_DIR"


def resolve_ohlcv_root(data_dir: Path) -> Path:
    """Directory holding ``<symbol>/<timeframe>.parquet`` shards.

    The explicit ``TP_TEST_OHLCV_DIR`` opt-in when one is exported (what
    ``AGENTS.md`` documents for local dataset-backed runs), else
    ``<data_dir>/ohlcv``. The suite's ``DATA_DIR`` is a throwaway temp
    directory (``tests/conftest.py``), so without the opt-in no local dataset
    is visible and such a test must skip naming the variable.
    """
    override = str(os.environ.get(TEST_OHLCV_DIR_ENV, "")).strip()
    return Path(override) if override else Path(data_dir) / "ohlcv"


#: Cached ``<tmp>/ohlcv`` symlink dirs exposing a bare OHLCV root (one that is
#: not literally named ``ohlcv``) to the manifest store, which resolves
#: ``<data_root>/ohlcv``. The holder dirs are removed at process exit —
#: ``rmtree`` deletes the ``ohlcv`` symlink itself, never its target.
_STORE_ROOT_LINKS: dict[Path, Path] = {}


def _cleanup_store_root_links() -> None:
    for holder in _STORE_ROOT_LINKS.values():
        shutil.rmtree(holder, ignore_errors=True)


atexit.register(_cleanup_store_root_links)


def resolve_store_data_root(ohlcv_root: Path) -> Path:
    """The data root whose ``ohlcv`` child is ``ohlcv_root``.

    ``resolve_ohlcv_root`` yields the OHLCV root itself: ``DATA_DIR/ohlcv``
    by default (so the data root is its parent), or whatever
    ``TP_TEST_OHLCV_DIR`` names — which may be a data root containing
    ``ohlcv/`` or a bare store root under any directory name. The last case
    is exposed through a cached ``ohlcv`` symlink, so engine ``data_dir``
    arguments and ``ohlcv_store`` lookups agree on the same dataset.
    """
    if (ohlcv_root / "ohlcv").is_dir():
        return ohlcv_root
    if ohlcv_root.name == "ohlcv":
        return ohlcv_root.parent
    linked = _STORE_ROOT_LINKS.get(ohlcv_root)
    if linked is None:
        holder = Path(tempfile.mkdtemp(prefix="tp-ohlcv-root-"))
        (holder / "ohlcv").symlink_to(ohlcv_root, target_is_directory=True)
        linked = holder
        _STORE_ROOT_LINKS[ohlcv_root] = linked
    return linked


#: Crossover strategy shared by the sizing/curve regression tests.
SMA_CROSSOVER_STRATEGY = """
import pandas as pd

STRATEGY_META = {"name": "__NAME__", "version": "1.0",
                 "parameters": {"fast_length": 3, "slow_length": 10}}

def generate_signals(df, params):
    close = df["close"]
    fast = close.rolling(int(params.get("fast_length", 3))).mean()
    slow = close.rolling(int(params.get("slow_length", 10))).mean()
    entries = (fast > slow) & (fast.shift(1) <= slow.shift(1))
    exits = (fast < slow) & (fast.shift(1) >= slow.shift(1))
    indicators = {"direction": pd.Series("LONG", index=df.index)}
    return entries, exits, indicators
"""


def sma_crossover_strategy_text(name: str = "sma_cross", *, with_stop_loss: bool = False) -> str:
    """Strategy text, optionally emitting a static stop_loss indicator."""
    text = SMA_CROSSOVER_STRATEGY.replace("__NAME__", name)
    if with_stop_loss:
        text = text.replace(
            '    indicators = {"direction": pd.Series("LONG", index=df.index)}\n',
            '    indicators = {\n'
            '        "direction": pd.Series("LONG", index=df.index),\n'
            '        "stop_loss": pd.Series([df["close"].iloc[0] * 0.95] * len(df), '
            'index=df.index),\n'
            '    }\n',
        )
    return text


def deterministic_ohlcv_frame(*, periods: int = 300, start: float = 100.0) -> pd.DataFrame:
    """Alternating trend/consolidation series producing SMA-crossover trades.

    Deterministic (no random component): repeated 100-bar cycles (30 up-bars
    (+0.5), 20 flat, 30 down (−0.5), 20 flat) until ``periods`` bars.
    """
    closes: list[float] = []
    price = start
    while len(closes) < periods:
        for _ in range(30):
            price += 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
        for _ in range(30):
            price -= 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
    closes = closes[:periods]
    timestamps = pd.date_range("2024-01-01", periods=len(closes), freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes,
            "high": [c + 0.25 for c in closes],
            "low": [c - 0.25 for c in closes],
            "close": closes,
            "volume": [1000.0] * len(closes),
        }
    )


def two_sided_ohlcv_frame(bid: pd.DataFrame, *, spread: float = 0.02) -> pd.DataFrame:
    """Dukascopy-style two-sided layout: ``bid_*`` is the input OHLC, ``ask_*`` a spread above."""
    return pd.DataFrame(
        {
            "timestamp": bid["timestamp"],
            "bid_open": bid["open"],
            "bid_high": bid["high"],
            "bid_low": bid["low"],
            "bid_close": bid["close"],
            "bid_volume": bid["volume"],
            "ask_open": bid["open"] + spread,
            "ask_high": bid["high"] + spread,
            "ask_low": bid["low"] + spread,
            "ask_close": bid["close"] + spread,
            "ask_volume": bid["volume"],
        }
    )


def write_two_source_dataset(
    data_dir,
    symbol: str,
    windows: Mapping[str, tuple[str, int]],
    closes_by_source: Mapping[str, Sequence[float]] | None = None,
    *,
    timeframe: str = "1d",
    asset_class: str = "equities",
) -> dict[str, Path]:
    """Store ``symbol`` under two sources whose selection rules disagree.

    ``alpaca`` sorts first by path while ``selection_rank`` prefers
    ``dukascopy``, so callers that must pick "the dataset the engines load"
    can tell the two rules apart with one fixture. ``windows`` maps each
    source to a ``(start, periods)`` daily window; ``closes_by_source`` pins
    each source's close series (same length as its window) so the loaded
    data itself identifies the winning source — a flat close is used when
    omitted.

    Returns the written paths keyed by source.
    """
    written: dict[str, Path] = {}
    for source, (start, periods) in windows.items():
        stamps = pd.date_range(start, periods=periods, freq="D", tz="UTC")
        if closes_by_source is None:
            closes: Sequence[float] = [100.0] * periods
        else:
            closes = closes_by_source[source]
            assert len(closes) == len(stamps), (
                f"{source}: {len(closes)} closes for {len(stamps)} bars"
            )
        written[source] = write_ohlcv(
            data_dir,
            symbol,
            pd.DataFrame(
                {
                    "timestamp": stamps,
                    "open": list(closes),
                    "high": [value + 1.0 for value in closes],
                    "low": [value - 1.0 for value in closes],
                    "close": list(closes),
                    "volume": [1000.0] * len(stamps),
                }
            ),
            timeframe=timeframe,
            source=source,
            asset_class=asset_class,
        )
    return written


def write_ohlcv(
    data_dir, symbol: str, frame: pd.DataFrame, *, timeframe: str = "1h",
    source: str = "test_source", asset_class: str = "equities",
) -> Path:
    """Write ``frame`` as the OHLCV dataset for ``symbol`` under ``data_dir``.

    Routes through ``ohlcv_store.write_frame`` so fixtures land in the
    manifest layout (``ohlcv/<source>/<SYMBOL>/<SYMBOL>_<TF>.parquet``).
    The frame is normalised to the store's write contract first — sorted,
    unique, UTC timestamps. Returns the written parquet path.
    """
    from shared import ohlcv_store

    prepared = frame.copy()
    prepared.columns = [str(column).lower() for column in prepared.columns]
    if "timestamp" in prepared.columns:
        prepared["timestamp"] = pd.to_datetime(
            prepared["timestamp"], utc=True, errors="coerce"
        )
        prepared = prepared.dropna(subset=["timestamp"])
        prepared = prepared.sort_values("timestamp").drop_duplicates(
            subset=["timestamp"], keep="last"
        )
    return ohlcv_store.write_frame(
        data_dir, source, symbol, timeframe, prepared, asset_class=asset_class
    )


def _finite_float_or_none(value) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def protective_stop_price(trade) -> float | None:
    """The stop price the engine recorded for ``trade``, or ``None``.

    Current contract (post-#490): the strategy/engine protective stop is
    ``trade.stop_loss``; when a strategy emits none, the sizing fallback
    stop the risk math used is ``trade.meta["sizing_stop_loss"]``. The
    pre-#490 ``trade.meta["sl_price"]``/``risk_math`` keys no longer exist.
    Non-finite values are treated as missing so ``is not None`` guards
    cannot pass on NaN/inf stops.
    """
    if trade.stop_loss is not None:
        return _finite_float_or_none(trade.stop_loss)
    return _finite_float_or_none((trade.meta or {}).get("sizing_stop_loss"))


def with_zero_fees(payload: dict) -> dict:
    """Merge an explicit no-cost declaration into engine-test params (#84, #130).

    Shared by engine contract/parity tests whose fixtures assert
    gross-equivalent numbers: declaring ``fees="zero"`` and
    ``slippage="none"`` keeps the numbers identical while satisfying the
    mandatory cost-model gates. (The name predates #130; it now declares a
    fully cost-free run, not just fees.)
    """
    merged = dict(payload)
    params = dict(merged.get("parameters") or {})
    params.setdefault("fees", "zero")
    params.setdefault("slippage", "none")
    merged["parameters"] = params
    return merged
