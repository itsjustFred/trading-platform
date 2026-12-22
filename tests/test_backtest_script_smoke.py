"""End-to-end smoke tests for the standalone backtest scripts (#566).

Each of these scripts once rotted silently: ``engine_equivalence`` and
``run_native_window`` were refused by the automatic slippage cost model and
``regenerate_backtests`` by the risk-sizing guard, and nothing noticed until
a manual audit run. These tests run the scripts as real subprocesses on
synthetic OHLCV/reference data (never ``/mnt`` or the real ``DATA_DIR``) so a
broken script fails here instead of on the next audit.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pandas as pd

from runner.approval_gate import mark_generated_strategy
from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_script(
    argv: list[str], *, env_extra: dict[str, str] | None = None, timeout: int = 600
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=sandboxed_env(**(env_extra or {})),
        timeout=timeout,
    )


def _write_frame(
    data_root: Path,
    symbol: str,
    timeframe: str,
    frame: pd.DataFrame,
    *,
    asset_class: str,
) -> None:
    from shared import ohlcv_store

    ohlcv_store.write_frame(
        data_root, "testsrc", symbol, timeframe, frame, asset_class=asset_class
    )


def _trending_frame(
    periods: int, *, freq: str, start: str, up: float = 0.4, down: float = -0.4
) -> pd.DataFrame:
    """A deterministic price path: rise, fall, rise — enough trend for the
    EMA-cross strategies to take and close positions."""
    closes: list[float] = []
    price = 100.0
    third = periods // 3
    for index in range(periods):
        price += up if index < third else down if index < 2 * third else up
        closes.append(round(price, 4))
    timestamps = pd.date_range(start, periods=periods, freq=freq, tz="UTC")
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes,
            "high": [c + 0.05 for c in closes],
            "low": [c - 0.05 for c in closes],
            "close": closes,
            "volume": [1000.0] * periods,
        }
    )


# ─── scripts/engine_equivalence.py ───────────────────────────────────────────


def test_engine_equivalence_dump_runs_on_synthetic_data(tmp_path: Path) -> None:
    """``dump`` must run a CASE end to end: the auto slippage model refuses
    unclassified synthetic data unless the script declares its cost model."""
    data_root = tmp_path / "data"
    _write_frame(
        data_root,
        "BTCUSDT",
        "1d",
        _trending_frame(1500, freq="D", start="2022-06-01"),
        asset_class="crypto",
    )
    out = tmp_path / "equivalence.json"
    proc = _run_script(
        [
            "scripts/engine_equivalence.py",
            "dump",
            str(out),
            "--data-dir",
            str(data_root),
            "--only",
            "trend_btc_1d",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    case = payload["trend_btc_1d"]
    assert isinstance(case["trades"], list)
    assert case["bars"] > 0


def test_engine_equivalence_cost_declaration_overrides_case_params(
    monkeypatch, tmp_path: Path
) -> None:
    """A parity case cannot smuggle costs past the gross declarations: the
    harness's ``fees``/``slippage`` keys are laid on top of case params."""
    import scripts.engine_equivalence as equivalence

    captured = {}

    class _FakeEngine:
        def __init__(self, config, symbol):
            captured["config"] = config

    monkeypatch.setattr(equivalence, "TradeEngine", _FakeEngine)
    monkeypatch.setattr(
        equivalence,
        "load_ohlcv",
        lambda *_args, **_kwargs: pd.DataFrame({"close": [1.0, 2.0]}),
    )
    monkeypatch.setitem(
        equivalence.CASES,
        "cost_override",
        (
            "example_sma",
            "EURUSD",
            "1h",
            "2024-01-01",
            "2024-01-02",
            {"fees": "paid", "slippage": "spread", "slippage_default_bps": 7.0},
        ),
    )

    equivalence._build("cost_override", tmp_path)

    parameters = captured["config"].parameters
    assert parameters["fees"] == "zero"
    assert parameters["slippage"] == "none"
    assert parameters["slippage_default_bps"] == 7.0


# ─── scripts/intraday_volatility_breakout_audit/run_native_window.py ──────────


def _write_ivb_references(tmp_path: Path, spread: str = "10") -> tuple[Path, Path]:
    """Synthetic MT5-style inputs for one audit case (``eurusd``).

    Returns ``(references_dir, ref_dir)``: the tester M1 CSV export and the
    EA log live under ``references/<case folder>/``; the parsed MT5 trade
    table lives directly under ``ref_dir``.
    """
    references = tmp_path / "references"
    case_dir = references / "mt5-eurusd-h1"
    case_dir.mkdir(parents=True)

    # M1 bars for five server days, covering the strategy's entry/exit clock.
    rows = ["<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\t<FLAG>"]
    base = pd.Timestamp("2026-01-05")
    for day_offset in range(5):
        day = base + pd.Timedelta(days=day_offset)
        for minute in range(0, 24 * 60, 5):
            stamp = day + pd.Timedelta(minutes=minute)
            drift = 1.08500 + 0.00002 * minute * (1 if day_offset % 2 == 0 else -1)
            rows.append(
                f"{stamp:%Y.%m.%d}\t{stamp:%H:%M:%S}\t{drift:.5f}\t{drift + 0.00010:.5f}"
                f"\t{drift - 0.00010:.5f}\t{drift + 0.00002:.5f}\t100\t0\t{spread}\t0"
            )
    (case_dir / "EURUSD_M1_2026.01.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    # UTF-16 EA log: one "Levels calculated" line per day -> daily ATR feed.
    log_lines = []
    for day_offset in range(-1, 7):
        day = base + pd.Timedelta(days=day_offset)
        log_lines.append(
            f"{day:%Y.%m.%d} 10:00:00   Levels calculated | ATR: 0.0048 | Stop: 0.00120"
        )
    (case_dir / "eurusd_h1.log").write_bytes("\n".join(log_lines).encode("utf-16"))

    ref_dir = tmp_path / "ref"
    ref_dir.mkdir()
    (ref_dir / "mt5_trades_eurusd.csv").write_text(
        "entry_time,exit_time,dir,vol,entry,exit,pnl\n"
        "2026.01.05 16:35:00,2026.01.05 22:55:00,LONG,0.10,1.08500,1.08550,12.50\n"
        "2026.01.06 17:00:00,2026.01.06 22:50:00,SHORT,0.10,1.08400,1.08450,-8.00\n",
        encoding="utf-8",
    )
    return references, ref_dir


def test_run_native_window_runs_on_synthetic_references(tmp_path: Path) -> None:
    """The audit window runner must declare its spread cost model: the feed's
    asset class is undetermined, so the auto slippage model refuses it."""
    references, ref_dir = _write_ivb_references(tmp_path)
    proc = _run_script(
        [
            "scripts/intraday_volatility_breakout_audit/run_native_window.py",
            "--ref-dir",
            str(ref_dir),
            "--references",
            str(references),
            "--symbols",
            "eurusd",
        ],
        timeout=900,
    )
    assert proc.returncode == 0, proc.stderr
    assert "eurusd" in proc.stdout


def test_run_native_window_refuses_unpriced_spread(tmp_path: Path) -> None:
    """A feed whose spread column is all zeros must refuse, not audit a
    zero-cost run as if the spread were priced through ``spread_price_col``."""
    references, ref_dir = _write_ivb_references(tmp_path, spread="0")
    proc = _run_script(
        [
            "scripts/intraday_volatility_breakout_audit/run_native_window.py",
            "--ref-dir",
            str(ref_dir),
            "--references",
            str(references),
            "--symbols",
            "eurusd",
        ],
        timeout=900,
    )
    assert proc.returncode != 0
    assert "spread" in (proc.stderr + proc.stdout).lower()


def test_run_native_window_refuses_unapproved_generated_strategy_file(
    tmp_path: Path,
) -> None:
    """Survivor #15: an unapproved generated strategy passed via
    ``--strategy-file`` is refused before any audit data is loaded; the run is
    cheap because the gate trips before the feed is parsed."""
    strategy = tmp_path / "unapproved_ivb.py"
    strategy.write_text("STRATEGY_META = {'name': 'unapproved'}\n", encoding="utf-8")
    mark_generated_strategy(strategy, strategies_root=tmp_path)
    # deliberately not approved: no ``.approved.json`` ledger exists

    references, ref_dir = _write_ivb_references(tmp_path)
    # Without its feed the case cannot get past loading data, so only a gate
    # that runs first can report the missing approval.
    (references / "mt5-eurusd-h1" / "EURUSD_M1_2026.01.csv").unlink()
    proc = _run_script(
        [
            "scripts/intraday_volatility_breakout_audit/run_native_window.py",
            "--ref-dir",
            str(ref_dir),
            "--references",
            str(references),
            "--symbols",
            "eurusd",
            "--strategy-file",
            str(strategy),
        ],
        timeout=900,
    )
    assert proc.returncode != 0
    combined = (proc.stdout + proc.stderr).lower()
    assert "strategy file is not covered by a human review approval" in combined


# ─── scripts/regenerate_backtests.py ─────────────────────────────────────────


def test_regenerate_backtests_runs_one_strategy_on_synthetic_data(tmp_path: Path) -> None:
    """A real ``--yes`` regeneration of one strategy must succeed end to end:
    the engine refuses runs without explicit risk sizing, and the corpus is
    a gross-parity artifact so the cost model is declared too."""
    data_root = tmp_path / "data"
    _write_frame(
        data_root,
        "EURUSD",
        "1h",
        _trending_frame(600, freq="h", start="2024-01-01", up=0.0002, down=-0.0002),
        asset_class="forex",
    )
    proc = _run_script(
        [
            "-m",
            "scripts.regenerate_backtests",
            "--yes",
            "--strategy",
            str(REPO_ROOT / "strategies" / "example_sma" / "example_sma.py"),
            "--backup-dir",
            str(tmp_path / "backup"),
        ],
        env_extra={"DATA_DIR": str(data_root)},
    )
    assert proc.returncode == 0, proc.stderr
    assert "successes=1" in proc.stdout
    assert "failures=0" in proc.stdout

    artifacts = list((data_root / "backtests").glob("*.trades.json"))
    assert len(artifacts) == 1
    meta = json.loads(artifacts[0].read_text(encoding="utf-8"))["meta"]
    assert meta["risk_per_trade_pct"] == 0.01
    assert meta["parameters"]["slippage"] == "none"
    assert meta["parameters"]["fees"] == "zero"
    assert meta["data"]["slippage"]["models"]["EURUSD"]["model"] == "none"


def test_regenerate_backtests_gross_parity_runs_without_asset_class(tmp_path: Path) -> None:
    """The corpus is gross-parity, so regeneration declares ``slippage: "none"``
    itself; a dataset whose manifest names no asset class must still run
    instead of tripping the auto per-class slippage model's refusal."""
    data_root = tmp_path / "data"
    _write_frame(
        data_root,
        "EURUSD",
        "1h",
        _trending_frame(600, freq="h", start="2024-01-01", up=0.0002, down=-0.0002),
        asset_class="",
    )
    proc = _run_script(
        [
            "-m",
            "scripts.regenerate_backtests",
            "--yes",
            "--strategy",
            str(REPO_ROOT / "strategies" / "example_sma" / "example_sma.py"),
            "--backup-dir",
            str(tmp_path / "backup"),
        ],
        env_extra={"DATA_DIR": str(data_root)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "successes=1" in proc.stdout
    assert "failures=0" in proc.stdout
