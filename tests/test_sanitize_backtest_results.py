"""Tests for ``scripts/ci/sanitize_backtest_results.py`` — the pre-upload
strip of per-bar indicator series from ``result.json`` (#585).

The ``backtest-job-results`` artifact is public: ``result.json`` must keep
trades, stats, meta, drawings and the equity curve, but never the
``indicators`` list — one value per bar, derived from OHLCV.
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.ci import sanitize_backtest_results as san


def _result_payload() -> dict:
    return {
        "meta": {"id": "job-1", "engine": "native"},
        "trades": [{"trade_id": "t1", "pnl": 10.0}],
        "equity_curve": [{"time": "2024-01-02", "equity": 100010.0}],
        "stats": {"total_trades": 1, "win_rate": 1.0},
        "indicators": [
            {"name": "sma_20", "values": [1.0, 2.0, 3.0]},
            {"name": "close", "values": [1.1, 2.2, 3.3]},
        ],
        "drawings": [{"type": "line"}],
    }


def _write_result(root: Path, rel: str, payload: dict | None = None) -> Path:
    path = root / rel / "result.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload if payload is not None else _result_payload()),
        encoding="utf-8",
    )
    return path


def test_strip_removes_indicators_keeps_everything_else(tmp_path) -> None:
    result_path = _write_result(tmp_path, "job-a")
    rewritten = san.strip_result_series(tmp_path)
    assert rewritten == [result_path]
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert "indicators" not in payload
    assert payload["trades"] == [{"trade_id": "t1", "pnl": 10.0}]
    assert payload["equity_curve"] == [{"time": "2024-01-02", "equity": 100010.0}]
    assert payload["stats"]["total_trades"] == 1
    assert payload["meta"]["id"] == "job-1"
    assert payload["drawings"] == [{"type": "line"}]


def test_strip_walks_nested_job_dirs(tmp_path) -> None:
    first = _write_result(tmp_path, "job-a")
    second = _write_result(tmp_path, "nested/job-b")
    san.strip_result_series(tmp_path)
    for path in (first, second):
        assert "indicators" not in json.loads(path.read_text(encoding="utf-8"))


def test_strip_is_idempotent_and_skips_clean_files(tmp_path) -> None:
    clean = _write_result(tmp_path, "job-a", {"meta": {}, "trades": []})
    before = clean.read_text(encoding="utf-8")
    assert san.strip_result_series(tmp_path) == []
    assert clean.read_text(encoding="utf-8") == before


def test_strip_missing_root_is_a_noop(tmp_path) -> None:
    assert san.strip_result_series(tmp_path / "absent") == []
    assert san.main([str(tmp_path / "absent")]) == 0


def test_strip_rejects_invalid_json(tmp_path) -> None:
    bad = tmp_path / "job-a" / "result.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json", encoding="utf-8")
    assert san.main([str(tmp_path)]) == 1


def test_strip_rejects_non_object_json(tmp_path) -> None:
    # Valid JSON that is not an object must fail loudly, not be treated as a
    # result payload (or crash on `key in payload` for a string).
    bad = tmp_path / "job-a" / "result.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("[]", encoding="utf-8")
    try:
        san.strip_result_series(tmp_path)
    except ValueError as exc:
        assert "is not a JSON object" in str(exc)
    else:  # pragma: no cover - the raise is the contract
        raise AssertionError("expected ValueError")


def test_cli_strips_and_reports(tmp_path, capsys) -> None:
    result_path = _write_result(tmp_path, "job-a")
    rc = san.main([str(tmp_path)])
    assert rc == 0
    assert "stripped" in capsys.readouterr().out
    assert "indicators" not in json.loads(result_path.read_text(encoding="utf-8"))
