"""Tests for ``scripts/ci/sanitize_backtest_results.py`` — the pre-upload
allow-list rebuild of the ``backtest-job-results`` artifact (#585).

The artifact is public, so the sanitizer does not delete keys from
``result.json`` — it CONSTRUCTS a new payload holding only the approved
fields: ``trades``, scalar ``stats`` (``daily_returns`` only for intraday
specs) and the DAILY equity curve (``meta.data.daily_equity_curve``,
kept as top-level ``daily_equity_curve`` only for intraday specs). Per-bar
``equity_curve``, ``drawings``, ``indicators``, ``meta`` and every unknown
key are dropped by construction. ``stats.json`` and ``summary.json`` get
the same stats treatment.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from runner.job import JobSpec, manifest_sha256, run_jobs
from scripts.ci import sanitize_backtest_results as san
from shared import ohlcv_store
from shared.constants import FIXED_DURATION_TIMEFRAMES


def _payload(
    *,
    timeframes: list[str] | None = None,
    stats: dict | None = None,
    daily_curve: list | None = None,
) -> dict:
    """A result.json-shaped payload with the fields a real run writes."""
    data: dict = {}
    if timeframes is not None:
        data["job_spec"] = {"timeframes": timeframes}
    if daily_curve is not None:
        data["daily_equity_curve"] = daily_curve
        data["equity_frequency"] = "daily"
    return {
        "meta": {
            "id": "job-1",
            "engine": "native",
            "data": data,
        },
        "trades": [{"trade_id": "t1", "pnl": 10.0}],
        "equity_curve": [
            {"time": "2024-01-02T00:00:00+00:00", "equity": 100010.0},
            {"time": "2024-01-02T01:00:00+00:00", "equity": 100020.0},
        ],
        "stats": stats
        if stats is not None
        else {
            "total_trades": 1,
            "win_rate": 1.0,
            "daily_return_count": 2,
            "daily_returns": [{"date": "2024-01-02", "return": 0.001}],
            "undefined_metrics": ["psr"],
            "price_basis": {"PARITY": "bid_ask"},
        },
        "indicators": [
            {"name": "sma_20", "values": [1.0, 2.0, 3.0]},
        ],
        "drawings": [
            {
                "type": "line",
                "start_time": "2024-01-01T00:00:00+00:00",
                "end_time": "2024-01-31T00:00:00+00:00",
                "val1": 100.0,
                "val2": 105.0,
            }
        ],
        "equity_evidence_status": "available",
        "some_future_field": {"per": "bar", "series": [1, 2, 3]},
    }


def _write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_result(root: Path, rel: str, payload: dict | None = None) -> Path:
    return _write_json(
        root / rel / "result.json",
        payload if payload is not None else _payload(timeframes=["1h"]),
    )


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


# ─── Allow-list rebuild ──────────────────────────────────────────────────────


def test_rebuilds_result_json_to_exact_allow_list(tmp_path) -> None:
    daily = [{"time": "2024-01-02T00:00:00+00:00", "equity": 100010.0}]
    result_path = _write_result(
        tmp_path,
        "job-a",
        _payload(timeframes=["1h"], daily_curve=daily),
    )
    rewritten = san.sanitize_tree(tmp_path)
    assert rewritten == [result_path]
    payload = _read(result_path)
    assert set(payload) == {"trades", "stats", "daily_equity_curve"}
    # The DAILY curve is kept as daily_equity_curve; the per-bar engine
    # curve, drawings, indicators, meta and unknown keys are gone.
    assert payload["daily_equity_curve"] == daily
    assert "equity_curve" not in payload
    assert payload["trades"] == [{"trade_id": "t1", "pnl": 10.0}]
    assert "drawings" not in payload
    assert "indicators" not in payload
    assert "meta" not in payload
    assert "some_future_field" not in payload


def test_daily_series_dropped_for_daily_spec_timeframe(tmp_path) -> None:
    result_path = _write_result(
        tmp_path,
        "job-a",
        _payload(
            timeframes=["1d"],
            daily_curve=[{"time": "2024-01-02", "equity": 1.0}],
        ),
    )
    san.sanitize_tree(tmp_path)
    payload = _read(result_path)
    # On a D1 spec "daily" IS per-bar: no equity curve, no daily_returns.
    assert set(payload) == {"trades", "stats"}
    assert "daily_returns" not in payload["stats"]
    assert payload["stats"]["total_trades"] == 1


def test_daily_series_dropped_when_timeframe_unknown(tmp_path) -> None:
    # No job_spec / execution_context anywhere: fail closed and drop the
    # daily series rather than risk publishing per-bar data.
    result_path = _write_result(tmp_path, "job-a", _payload(timeframes=None))
    san.sanitize_tree(tmp_path)
    payload = _read(result_path)
    assert set(payload) == {"trades", "stats"}
    assert "daily_returns" not in payload["stats"]
    assert "equity_curve" not in payload


def test_spec_timeframe_read_from_sibling_job_json(tmp_path) -> None:
    # A result.json without meta still gets the right call when the sibling
    # job.json names the spec timeframe.
    directory = tmp_path / "job-a"
    _write_json(directory / "job.json", {"timeframes": ["1h"]})
    result_path = _write_json(
        directory / "result.json",
        {
            "trades": [],
            "stats": {"daily_returns": [{"date": "d", "return": 0.0}]},
            "equity_curve": [{"time": "t", "equity": 1.0}],
        },
    )
    san.sanitize_tree(tmp_path)
    payload = _read(result_path)
    assert payload["stats"]["daily_returns"] == [{"date": "d", "return": 0.0}]
    # A bare top-level equity_curve is never trusted: only the named daily
    # series survives, and this file has none.
    assert "equity_curve" not in payload
    assert "daily_equity_curve" not in payload


def test_stats_filters_non_scalar_unknown_keys(tmp_path) -> None:
    stats = {
        "total_trades": 3,
        "win_rate": 0.5,
        "daily_return_count": 10,
        "daily_returns": [{"date": "d", "return": 0.01}],
        "undefined_metrics": ["psr"],
        "price_basis": {"PARITY": "bid_ask"},
        # Unknown non-scalar keys are dropped: a future per-bar stats field
        # must not reach the public artifact by default.
        "per_bar_series": [1.0, 2.0, 3.0],
        "nested": {"a": 1},
    }
    result_path = _write_result(
        tmp_path,
        "job-a",
        _payload(timeframes=["1h"], stats=stats),
    )
    san.sanitize_tree(tmp_path)
    kept = _read(result_path)["stats"]
    assert kept["total_trades"] == 3
    assert kept["win_rate"] == 0.5
    assert kept["daily_return_count"] == 10
    assert kept["daily_returns"] == [{"date": "d", "return": 0.01}]
    assert kept["undefined_metrics"] == ["psr"]
    assert kept["price_basis"] == {"PARITY": "bid_ask"}
    assert "per_bar_series" not in kept
    assert "nested" not in kept


def test_stats_json_gets_same_stats_filter(tmp_path) -> None:
    directory = tmp_path / "job-a"
    _write_json(directory / "job.json", {"timeframes": ["1d"]})
    stats_path = _write_json(
        directory / "stats.json",
        {
            "total_trades": 2,
            "daily_returns": [{"date": "d", "return": 0.01}],
            "daily_return_count": 5,
        },
    )
    san.sanitize_tree(tmp_path)
    stats = _read(stats_path)
    assert stats == {"total_trades": 2, "daily_return_count": 5}


def test_summary_json_stats_filtered_per_job_timeframe(tmp_path) -> None:
    summary_path = _write_json(
        tmp_path / "summary.json",
        {
            "run_status": "completed",
            "jobs": [
                {
                    "directory": "h1-job",
                    "timeframe": "1h",
                    "stats": {
                        "total_trades": 1,
                        "daily_returns": [{"date": "d", "return": 0.01}],
                    },
                },
                {
                    "directory": "d1-job",
                    "timeframe": "1d",
                    "stats": {
                        "total_trades": 2,
                        "daily_returns": [{"date": "d", "return": 0.02}],
                    },
                },
            ],
            "failed_jobs": [],
        },
    )
    san.sanitize_tree(tmp_path)
    summary = _read(summary_path)
    h1_stats = summary["jobs"][0]["stats"]
    d1_stats = summary["jobs"][1]["stats"]
    assert h1_stats["daily_returns"] == [{"date": "d", "return": 0.01}]
    assert "daily_returns" not in d1_stats
    assert d1_stats["total_trades"] == 2
    assert summary["run_status"] == "completed"


def test_sanitize_walks_nested_job_dirs(tmp_path) -> None:
    first = _write_result(tmp_path, "job-a")
    second = _write_result(tmp_path, "nested/job-b")
    san.sanitize_tree(tmp_path)
    for path in (first, second):
        payload = _read(path)
        assert set(payload) == {"trades", "stats"}


def test_sanitize_is_idempotent(tmp_path) -> None:
    # job.json rides along in the real contract: once meta is stripped it
    # is the only place the spec timeframe survives, so the daily-series
    # decision stays stable across passes.
    _write_json(tmp_path / "job-a" / "job.json", {"timeframes": ["1h"]})
    result_path = _write_result(tmp_path, "job-a")
    san.sanitize_tree(tmp_path)
    once = result_path.read_text(encoding="utf-8")
    # Second pass must not rewrite (and must not drop the kept equity
    # curve for lack of meta).
    daily = [{"time": "2024-01-02", "equity": 1.0}]
    with_curve = _write_result(
        tmp_path,
        "job-b",
        {
            "trades": [],
            "stats": {"total_trades": 0},
            "daily_equity_curve": daily,
        },
    )
    _write_json(tmp_path / "job-b" / "job.json", {"timeframes": ["1h"]})
    san.sanitize_tree(tmp_path)
    assert san.sanitize_tree(tmp_path) == []
    assert result_path.read_text(encoding="utf-8") == once
    assert _read(with_curve)["daily_equity_curve"] == daily


def test_intraday_timeframes_track_fixed_duration_constants() -> None:
    # ``_INTRADAY_TIMEFRAMES`` is a deliberate literal copy — the module is
    # stdlib-only — of the sub-daily half of
    # ``shared.constants._FIXED_DURATION_TIMEFRAMES``. Pin it so a new
    # sub-daily token fails here instead of silently dropping the daily
    # series from public artifacts.
    assert san._INTRADAY_TIMEFRAMES == (
        set(FIXED_DURATION_TIMEFRAMES) - {"1d", "1w"}
    )


def test_sanitize_refuses_files_outside_the_allow_list(tmp_path) -> None:
    # An atomic-write staging sibling (``*.tmp-*``) orphaned by a killed
    # run_job still holds the FULL raw result — the file-set check must
    # fail the gate rather than let it upload verbatim.
    _write_result(tmp_path, "job-a")
    stray = tmp_path / "job-a" / "result.json.tmp-123-deadbeef"
    stray.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected files"):
        san.sanitize_tree(tmp_path)
    assert san.main([str(tmp_path)]) == 1


@pytest.mark.parametrize("suffix", ["staging", "old"])
def test_sanitize_refuses_leftover_directory_swap_siblings(tmp_path, suffix) -> None:
    # A run_job killed between parking the old generation and swapping the
    # new one in leaves hidden ``.swap-*`` sibling directories holding a full
    # generation with allow-listed file names. They must fail the gate rather
    # than ship as extra job directories.
    _write_result(tmp_path, "job-a")
    leftover = tmp_path / f".swap-0123456789ab-123-deadbeef.{suffix}"
    leftover.mkdir()
    (leftover / "result.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="leftover"):
        san.sanitize_tree(tmp_path)
    assert san.main([str(tmp_path)]) == 1


def test_sanitize_missing_root_is_a_noop(tmp_path) -> None:
    assert san.sanitize_tree(tmp_path / "absent") == []
    assert san.main([str(tmp_path / "absent")]) == 0


def test_sanitize_rejects_invalid_json(tmp_path) -> None:
    bad = tmp_path / "job-a" / "result.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json", encoding="utf-8")
    assert san.main([str(tmp_path)]) == 1


def test_sanitize_rejects_non_object_json(tmp_path) -> None:
    bad = tmp_path / "job-a" / "result.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("[]", encoding="utf-8")
    try:
        san.sanitize_tree(tmp_path)
    except ValueError as exc:
        assert "is not a JSON object" in str(exc)
    else:  # pragma: no cover - the raise is the contract
        raise AssertionError("expected ValueError")


def test_cli_sanitizes_and_reports(tmp_path, capsys) -> None:
    result_path = _write_result(tmp_path, "job-a")
    rc = san.main([str(tmp_path)])
    assert rc == 0
    assert "sanitized" in capsys.readouterr().out
    assert set(_read(result_path)) == {"trades", "stats"}


# ─── Real backtest runs through the sanitizer ────────────────────────────────


def _ohlcv_frame(periods: int, *, freq: str) -> pd.DataFrame:
    """Deterministic oscillating closes, hourly or daily."""
    closes: list[float] = []
    price = 100.0
    for _ in range(max(1, periods // 80)):
        for _ in range(30):
            price += 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
        for _ in range(30):
            price -= 0.5
            closes.append(price)
        closes.extend(price for _ in range(20))
    closes = closes[:periods]
    timestamps = pd.date_range("2022-01-01", periods=len(closes), freq=freq, tz="UTC")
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


def _two_sided(frame: pd.DataFrame) -> pd.DataFrame:
    """Bid/ask layout ``fills: bid_ask`` requires."""
    spread = 0.02
    return pd.DataFrame(
        {
            "timestamp": frame["timestamp"],
            "bid_open": frame["open"],
            "bid_high": frame["high"],
            "bid_low": frame["low"],
            "bid_close": frame["close"],
            "bid_volume": frame["volume"],
            "ask_open": frame["open"] + spread,
            "ask_high": frame["high"] + spread,
            "ask_low": frame["low"] + spread,
            "ask_close": frame["close"] + spread,
            "ask_volume": frame["volume"],
        }
    )


@pytest.fixture
def ohlcv_store_dir(tmp_path: Path) -> tuple[Path, str]:
    """A synthetic two-sided H1 store; returns (data_root, manifest_sha)."""
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1h",
        _two_sided(_ohlcv_frame(1500, freq="1h")),
        asset_class="equities",
    )
    return tmp_path, manifest_sha256(tmp_path, "testsrc")


def _job_spec(sha: str, **overrides) -> JobSpec:
    payload = {
        "version": 1,
        "strategy": "example_sma",
        "engine": "platform",
        "params": {"fast_length": 5, "slow_length": 20},
        "symbols": ["PARITY"],
        "timeframes": ["H1"],
        "range": {"from": "2022-01-01", "to": "2022-06-30"},
        "data": {"source": "testsrc", "manifest_sha": sha},
        "fills": "bid_ask",
        "fees": "zero",
        "slippage": "none",
        "risk_per_trade_pct": 0.01,
    }
    payload.update(overrides)
    return JobSpec.model_validate(payload)


def _daily_store(tmp_path: Path) -> tuple[Path, str]:
    ohlcv_store.write_frame(
        tmp_path,
        "testsrc",
        "PARITY",
        "1d",
        _two_sided(_ohlcv_frame(800, freq="D")),
        asset_class="equities",
    )
    return tmp_path, manifest_sha256(tmp_path, "testsrc")


def test_real_h1_backtest_leaves_exact_allow_list(ohlcv_store_dir, tmp_path) -> None:
    data_root, sha = ohlcv_store_dir
    out = tmp_path / "out"
    results = run_jobs([_job_spec(sha)], out, data_dir=data_root)
    result = results[0]
    assert result.trade_count > 0

    # Sanity: the raw result.json really does carry the fields the
    # allow-list must drop — meta and the per-bar equity_curve.
    raw = _read(result.result_path)
    assert "meta" in raw
    assert len(raw.get("equity_curve") or []) > 100

    san.sanitize_tree(out)
    payload = _read(result.result_path)
    assert set(payload) == {"trades", "stats", "daily_equity_curve"}
    # The kept curve is the DAILY series, not the ~1500-point H1 one.
    assert 0 < len(payload["daily_equity_curve"]) < 200
    assert payload["stats"]["daily_returns"], "intraday spec keeps daily_returns"
    # stats.json and summary.json get the same stats filter.
    stats = _read(result.stats_path)
    assert stats["daily_returns"] == payload["stats"]["daily_returns"]
    summary = _read(out / "summary.json")
    assert summary["jobs"][0]["stats"]["daily_returns"]


def test_line_drawing_strategy_leaves_no_drawings(tmp_path) -> None:
    data_root = tmp_path / "data"
    ohlcv_store.write_frame(
        data_root,
        "testsrc",
        "PARITY",
        "1h",
        _two_sided(_ohlcv_frame(1500, freq="1h")),
        asset_class="equities",
    )
    sha = manifest_sha256(data_root, "testsrc")

    strategies_dir = tmp_path / "strategies"
    strategy_dir = strategies_dir / "line_draw"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "line_draw.py").write_text(
        "STRATEGY_META = {'name': 'line_draw', 'version': '1.0', "
        "'parameters': {}}\n"
        "import pandas as pd\n"
        "def generate_signals(df, params):\n"
        "    close = df['close']\n"
        "    fast = close.ewm(span=5, adjust=False).mean()\n"
        "    slow = close.ewm(span=20, adjust=False).mean()\n"
        "    entries = (fast > slow) & (fast.shift(1) <= slow.shift(1))\n"
        "    exits = (fast < slow) & (fast.shift(1) >= slow.shift(1))\n"
        "    drawings = [{\n"
        "        'type': 'line',\n"
        "        'start_time': '2022-01-01T00:00:00+00:00',\n"
        "        'end_time': '2022-06-30T00:00:00+00:00',\n"
        "        'val1': float(close.iloc[0]),\n"
        "        'val2': float(close.iloc[-1]),\n"
        "        'color': 'red',\n"
        "    }]\n"
        "    return entries, exits, {}, drawings\n",
        encoding="utf-8",
    )

    spec = _job_spec(sha, strategy="line_draw")
    out = tmp_path / "out"
    results = run_jobs(
        [spec], out, data_dir=data_root, strategies_dir=strategies_dir
    )
    result = results[0]

    raw = _read(result.result_path)
    assert raw.get("drawings"), "the line drawing must reach result.json first"
    assert any(d.get("val1") is not None for d in raw["drawings"])

    san.sanitize_tree(out)
    payload = _read(result.result_path)
    assert "drawings" not in payload
    assert set(payload) <= {"trades", "stats", "daily_equity_curve"}


def test_d1_spec_drops_daily_series(tmp_path) -> None:
    data_root, sha = _daily_store(tmp_path / "data")
    spec = _job_spec(
        sha,
        timeframes=["1d"],
        range={"from": "2022-06-01", "to": "2024-06-30"},
    )
    out = tmp_path / "out"
    results = run_jobs([spec], out, data_dir=data_root)
    result = results[0]

    raw = _read(result.result_path)
    # Sanity: the D1 run really does publish "daily" series that are
    # per-bar on this timeframe.
    assert (raw.get("meta") or {}).get("data", {}).get("daily_equity_curve")
    assert raw["stats"].get("daily_returns")

    san.sanitize_tree(out)
    payload = _read(result.result_path)
    assert set(payload) == {"trades", "stats"}
    assert "daily_returns" not in payload["stats"]
    assert "daily_returns" not in _read(result.stats_path)
    summary = _read(out / "summary.json")
    assert "daily_returns" not in summary["jobs"][0]["stats"]
