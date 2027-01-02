#!/usr/bin/env python3
"""Run the latest discovery grid trials as real native backtests.

The script intentionally does not depend on an LLM. It reads the discovery JSON,
maps discovered strategies to executable repository strategies, waits for the
required data files, and runs runner.cli with explicit --params and --output.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# isort: split

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of mutating another tree's schema. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.run_discovery_grid_backtests
import sys as _sys
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("run_discovery_grid_backtests")
# --- end import-origin guard ---
from runner.backtest_child_env import build_backtest_child_env
from shared import ohlcv_store

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DISCOVERY_PATH = Path("/mnt/block-volume-data/discovered_strategies/discovery_20260618_0752.json")
DATA_DIR = PROJECT_ROOT / "data"
BACKTEST_DIR = PROJECT_ROOT / "data" / "backtests"
LOG_DIR = PROJECT_ROOT / "logs"

STRATEGY_PATHS = {
    "sma": "strategies/example_sma/example_sma.py",
    "rsi": "strategies/mean_reversion_rsi_bb/mean_reversion_rsi_bb.py",
    "keltner": "strategies/custom_swings_supertrend/custom_swings_supertrend.py",
}


def load_trials() -> list[dict[str, Any]]:
    with DISCOVERY_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def wait_for_data(symbol: str, timeframe: str, timeout_seconds: int = 1800) -> tuple[bool, str]:
    # A malformed trials entry (a timeframe the store does not spell) must be
    # refused for THIS cell: ``find_dataset`` raises ``ValueError`` on it, and
    # raising inside the poll would abort the whole grid run before its
    # summary is written. The caller turns the reason into a skipped cell.
    try:
        ohlcv_store.find_dataset(DATA_DIR, symbol, timeframe, data_source="yfinance")
    except ValueError as exc:
        return False, f"invalid {symbol}/{timeframe}: {exc}"

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        entry = ohlcv_store.find_dataset(
            DATA_DIR, symbol, timeframe, data_source="yfinance"
        )
        if entry is not None:
            try:
                df = ohlcv_store.read_frame(entry, columns=["timestamp"])
                if not df.empty:
                    return True, str(entry.path)
            except Exception:  # noqa: S110 - unreadable parquet is retried until the deadline
                pass
        time.sleep(10)
    entry = ohlcv_store.find_dataset(DATA_DIR, symbol, timeframe, data_source="yfinance")
    path = entry.path if entry is not None else ohlcv_store.data_path(
        DATA_DIR, "yfinance", symbol, timeframe
    )
    return False, str(path)


def date_bounds(symbol: str, timeframe: str) -> tuple[str, str]:
    entry = ohlcv_store.find_dataset(
        DATA_DIR, symbol, timeframe, data_source="yfinance"
    )
    if entry is None:
        raise FileNotFoundError(f"No yfinance dataset for {symbol}/{timeframe}")
    bounds = ohlcv_store.dataset_bounds(entry)
    if bounds is None:
        raise ValueError(f"No timestamp bounds for {symbol}/{timeframe}")
    return bounds[0].strftime("%Y-%m-%d"), bounds[1].strftime("%Y-%m-%d")


def params_for(trial: dict[str, Any]) -> dict[str, Any]:
    strategy = trial["strategy"]
    p = trial.get("params", {})
    if strategy == "sma":
        return {"fast_length": int(p["sma_fast"]), "slow_length": int(p["sma_slow"])}
    if strategy == "rsi":
        return {
            "rsi_period": int(p["rsi_period"]),
            "rsi_entry": int(p["rsi_oversold"]),
            "rsi_exit": int(p["rsi_overbought"]),
            "bb_period": 20,
            "bb_std": 2.0,
            "max_hold": 15,
            "atr_period": 14,
            "atr_stop_mult": 2.0,
        }
    if strategy == "keltner":
        return {
            "st_period": int(p["keltner_period"]),
            "st_multiplier": float(p["keltner_mult"]),
            "ema_fast": 21,
            "ema_slow": 120,
            "ema_filter_enabled": False,
            "use_rrr": False,
            "use_breakeven": True,
            "use_trailing_sl": True,
            "trade_direction": "both",
        }
    raise ValueError(f"Unsupported discovered strategy: {strategy}")


def run_trial(trial: dict[str, Any]) -> dict[str, Any]:
    trial_id = trial["id"]
    strategy = trial["strategy"]
    symbol = trial["symbol"]
    timeframe = trial["timeframe"]
    output = BACKTEST_DIR / f"grid_{strategy}_{trial_id}.trades.json"
    log_path = LOG_DIR / f"grid_{strategy}_{trial_id}.log"
    started = datetime.now(timezone.utc).isoformat()
    result = {
        "id": trial_id,
        "strategy": strategy,
        "symbol": symbol,
        "timeframe": timeframe,
        "status": "pending",
        "started_at": started,
        "output": str(output),
        "log": str(log_path),
    }

    have_data, data_file = wait_for_data(symbol, timeframe)
    if not have_data:
        result.update({"status": "skipped", "reason": f"data unavailable: {data_file}", "finished_at": datetime.now(timezone.utc).isoformat()})
        return result

    start, end = date_bounds(symbol, timeframe)
    params = params_for(trial)
    cmd = [
        sys.executable,
        "-m",
        "runner.cli",
        "run",
        "--engine",
        "native",
        "--strategy",
        str(PROJECT_ROOT / STRATEGY_PATHS[strategy]),
        "--symbols",
        symbol,
        "--timeframe",
        timeframe,
        "--start",
        start,
        "--end",
        end,
        "--params",
        json.dumps(params),
        "--output",
        str(output),
        "--progress-stdout",
    ]
    env = build_backtest_child_env()

    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.run(
            cmd,
            check=False,
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=900,
        )

    stats = {}
    if output.exists():
        try:
            with output.open("r", encoding="utf-8") as f:
                payload = json.load(f)
            trades = payload.get("trades", [])
            stats = {
                "trades": len(trades),
                "total_pnl": payload.get("stats", {}).get("total_pnl"),
                "sharpe": payload.get("stats", {}).get("sharpe"),
            }
        except Exception as exc:
            result["parse_error"] = str(exc)

    result.update(
        {
            "status": "ok" if proc.returncode == 0 else "failed",
            "returncode": proc.returncode,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "stats": stats,
            "cmd": " ".join(cmd),
        }
    )
    return result


def main() -> None:
    BACKTEST_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    trials = load_trials()
    results: list[dict[str, Any]] = []
    for trial in trials:
        result = run_trial(trial)
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    summary = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "requested": len(trials),
        "ok": sum(1 for r in results if r["status"] == "ok"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "results": results,
    }
    (LOG_DIR / "grid_backtests_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    if summary["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
