"""Tests for scripts/parity_compare.py — the informational PR comment (#477).

Offline and synthetic: both artifact trees are built in ``tmp_path`` from the
same normalized trade rows, so the tests pin the *comment contract* — run
matching by index, divergence reporting without failure, soft warnings for
thin runs, and breakage surfacing (missing artefacts) as a non-zero exit.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from scripts import parity_compare
from tools.mt5_ci.read_trade_export import TRADE_LIST_COLUMNS

MT5_HEADER = (
    "position_id,symbol,direction,volume,contract_size,open_time,open_price,"
    "close_time,close_price,sl,tp,commission,swap,profit,magic,exit_count,"
    "comment,reason"
)


def _native_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "trade_id": 1,
        "symbol": "EURUSD",
        "direction": "LONG",
        "entry_time": pd.Timestamp("2024-01-10 10:00", tz="UTC"),
        "entry_price": 1.10,
        "quantity": 100000.0,
        "exit_time": pd.Timestamp("2024-01-10 12:00", tz="UTC"),
        "exit_price": 1.101,
        "exit_count": 1,
        "pnl": 100.0,
        "net_pnl": 99.5,
        "fees": 0.5,
        "exit_reason": "tp",
        "holding_bars": 8,
    }
    row.update(overrides)
    return row


def _mt5_row(**overrides: object) -> str:
    values = {
        "position_id": "101",
        "symbol": "EURUSD_CI",
        "direction": "LONG",
        "volume": "1.00",
        "contract_size": "100000",
        "open_time": "2024.01.10 10:00:00",
        "open_price": "1.10",
        "close_time": "2024.01.10 12:00:00",
        "close_price": "1.101",
        "commission": "-0.50",
        "swap": "0.00",
        "profit": "100.50",
        "exit_count": "1",
        "reason": "tp",
        "sl": "",
        "tp": "",
        "magic": "123456",
        "comment": "",
    }
    values.update({k: str(v) for k, v in overrides.items()})
    order = [
        "position_id", "symbol", "direction", "volume", "contract_size",
        "open_time", "open_price", "close_time", "close_price", "sl", "tp",
        "commission", "swap", "profit", "magic", "exit_count", "comment",
        "reason",
    ]
    return ",".join(values[k] for k in order)


def _mt5_csv(*rows: str, **overrides: object) -> str:
    body = rows or (_mt5_row(**overrides),)
    return MT5_HEADER + "\n" + "\n".join(body) + "\n"


SHA = "a" * 64


def _write_manifest(root: Path, runs: list[dict[str, object]], sha: str | None) -> None:
    payload: dict[str, object] = {"strategy": "demo", "runs": runs}
    if sha is not None:
        payload["ohlcv_manifest_sha"] = sha
    (root / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_native(
    root: Path,
    rows_by_run: dict[int, list[dict[str, object]]],
    *,
    sha: str | None = SHA,
) -> None:
    runs = []
    for index, rows in rows_by_run.items():
        run_dir = root / f"run_{index:03d}"
        run_dir.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame(rows, columns=TRADE_LIST_COLUMNS)
        frame.to_parquet(run_dir / "trades.parquet", index=False)
        (run_dir / "stats.json").write_text("{}", encoding="utf-8")
        runs.append(
            {
                "index": index,
                "symbol": "EURUSD",
                "tf": "H1",
                "from": "2024-01-02",
                "to": "2024-01-31",
                "trades": f"run_{index:03d}/trades.parquet",
                "stats": f"run_{index:03d}/stats.json",
            }
        )
    _write_manifest(root, runs, sha)


def _write_mt5(
    root: Path, csv_by_run: dict[int, str], *, sha: str | None = SHA
) -> None:
    runs = []
    for index, csv in csv_by_run.items():
        run_dir = root / f"run_{index:03d}"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "te_trades.csv").write_text(csv, encoding="utf-8")
        runs.append(
            {
                "index": index,
                "symbol": "EURUSD",
                "tf": "H1",
                "from": "2024-01-02",
                "to": "2024-01-31",
                "trades": f"run_{index:03d}/te_trades.csv",
                "report": f"run_{index:03d}/report.html",
            }
        )
    _write_manifest(root, runs, sha)


def _artifacts(tmp_path: Path) -> Path:
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: [_native_row()] * 3})
    _write_mt5(root / "parity-mt5-demo", {0: _mt5_csv(*[_mt5_row()] * 3)})
    return root


def test_build_comment_reports_runs_without_failing_on_differences(
    tmp_path: Path,
) -> None:
    root = _artifacts(tmp_path)
    comment, payload = parity_compare.build_comment(
        artifacts_root=root, strategies=["demo"]
    )
    assert "## MT5 ↔ native parity" in comment
    assert "demo" in comment
    assert payload["breakage"] == []
    assert len(payload["strategies"]) == 1
    assert len(payload["strategies"][0]["runs"]) == 1
    # The comment header is emitted once for the whole comment, not
    # duplicated per strategy section.
    assert comment.count("## MT5 ↔ native parity") == 1
    assert "### `demo`" in comment


def test_build_comment_warns_on_thin_runs(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: [_native_row()]})
    _write_mt5(root / "parity-mt5-demo", {0: _mt5_csv()})
    _, payload = parity_compare.build_comment(
        artifacts_root=root, strategies=["demo"]
    )
    assert payload["strategies"][0]["warnings"]
    assert any("too few" in w for w in payload["strategies"][0]["warnings"])


def test_build_comment_reports_zero_trade_side_as_divergence(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: []})
    _write_mt5(root / "parity-mt5-demo", {0: _mt5_csv()})
    comment, payload = parity_compare.build_comment(
        artifacts_root=root, strategies=["demo"]
    )
    assert payload["breakage"] == []
    # The comparator must surface the one-sided run, not crash on empties.
    assert comment


def test_build_comment_surfaces_missing_artifact_as_breakage(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: [_native_row()] * 3})
    # mt5 side entirely absent
    comment, payload = parity_compare.build_comment(
        artifacts_root=root, strategies=["demo"]
    )
    assert len(payload["breakage"]) == 1
    assert payload["breakage"][0]["strategy"] == "demo"
    assert "Run breakage" in comment or "Breakage" in comment


def test_main_comment_mode_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _artifacts(tmp_path)
    out = tmp_path / "comment.md"
    rc = parity_compare.main(
        [
            "--artifacts-root", str(root),
            "--strategies", '["demo"]',
            "--comment-out", str(out),
            "--json-out", str(tmp_path / "result.json"),
        ]
    )
    assert rc == 0
    assert "MT5 ↔ native parity" in out.read_text(encoding="utf-8")

    # Breakage -> exit 2, but the comment file is still written.
    broken = tmp_path / "broken"
    (broken / "parity-platform-demo").mkdir(parents=True)
    rc = parity_compare.main(
        [
            "--artifacts-root", str(broken),
            "--strategies", "demo",
            "--comment-out", str(tmp_path / "broken.md"),
        ]
    )
    assert rc == 2
    assert "parity" in (tmp_path / "broken.md").read_text(encoding="utf-8")


def test_run_index_mismatch_is_breakage(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: [_native_row()] * 3})
    _write_mt5(root / "parity-mt5-demo", {1: _mt5_csv()})
    _, payload = parity_compare.build_comment(
        artifacts_root=root, strategies=["demo"]
    )
    assert len(payload["breakage"]) == 1
    assert "disagree on run indexes" in payload["breakage"][0]["error"]


def test_empty_mt5_export_is_breakage_not_a_crash(tmp_path: Path) -> None:
    """A zero-byte te_trades.csv used to escape as an uncaught
    EmptyDataError, killing parity_compare before the comment upsert —
    leaving a stale comment looking current. It must be breakage."""
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: [_native_row()] * 3})
    mt5_root = root / "parity-mt5-demo"
    run_dir = mt5_root / "run_000"
    run_dir.mkdir(parents=True)
    (run_dir / "te_trades.csv").write_bytes(b"")
    (mt5_root / "manifest.json").write_text(
        json.dumps(
            {
                "strategy": "demo",
                "ohlcv_manifest_sha": SHA,
                "runs": [
                    {
                        "index": 0,
                        "symbol": "EURUSD",
                        "tf": "H1",
                        "from": "2024-01-02",
                        "to": "2024-01-31",
                        "trades": "run_000/te_trades.csv",
                        "report": "run_000/report.html",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    comment, payload = parity_compare.build_comment(
        artifacts_root=root, strategies=["demo"]
    )
    assert len(payload["breakage"]) == 1
    assert payload["breakage"][0]["strategy"] == "demo"
    assert "Run breakage" in comment


def test_match_tolerance_rejects_unknown_timeframe() -> None:
    with pytest.raises(
        parity_compare.ParityCompareError, match="unknown run timeframe"
    ):
        parity_compare._match_tolerance("BOGUS")


@pytest.mark.parametrize("timeframe,seconds", [("M1", 60), ("M5", 300), ("H1", 3600)])
def test_match_tolerance_is_one_bar(timeframe: str, seconds: int) -> None:
    """#761: five extra minutes let an M1 trade match one six bars away."""
    assert parity_compare._match_tolerance(timeframe) == seconds


@pytest.mark.parametrize("open_time,matched", [("11:00:00", 1), ("11:00:01", 0)])
def test_entries_match_up_to_exactly_one_bar_apart(
    tmp_path: Path, open_time: str, matched: int
) -> None:
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: [_native_row()]})
    _write_mt5(
        root / "parity-mt5-demo", {0: _mt5_csv(open_time=f"2024.01.10 {open_time}")}
    )
    _, payload = parity_compare.build_comment(artifacts_root=root, strategies=["demo"])

    assert payload["breakage"] == []
    match = payload["strategies"][0]["runs"][0]["report"]["match"]
    assert match["matched_count"] == matched


def test_different_ohlcv_data_is_breakage(tmp_path: Path) -> None:
    """The two jobs sync separately; trades of two data states must not be
    presented as a comparison of the port (#864)."""
    root = tmp_path / "artifacts"
    rows, csv = [_native_row()] * 3, _mt5_csv(*[_mt5_row()] * 3)
    _write_native(root / "parity-platform-demo", {0: rows}, sha="a" * 64)
    _write_mt5(root / "parity-mt5-demo", {0: csv}, sha="b" * 64)
    out = tmp_path / "comment.md"
    rc = parity_compare.main(
        ["--artifacts-root", str(root), "--strategies", "demo", "--comment-out", str(out)]
    )
    assert rc == 2
    comment = out.read_text(encoding="utf-8")
    assert "different OHLCV data" in comment
    assert "a" * 64 in comment
    assert "b" * 64 in comment
    assert "#### Run 0" not in comment


@pytest.mark.parametrize(
    ("native_sha", "mt5_sha", "named"),
    [(None, SHA, "native"), (SHA, None, "mt5"), (None, None, "native, mt5"), (SHA, "", "mt5")],
)
def test_artifact_without_ohlcv_hash_is_breakage(
    tmp_path: Path, native_sha: str | None, mt5_sha: str | None, named: str
) -> None:
    root = tmp_path / "artifacts"
    _write_native(root / "parity-platform-demo", {0: [_native_row()]}, sha=native_sha)
    _write_mt5(root / "parity-mt5-demo", {0: _mt5_csv()}, sha=mt5_sha)
    _, payload = parity_compare.build_comment(artifacts_root=root, strategies=["demo"])
    (item,) = payload["breakage"]
    assert f"no ohlcv_manifest_sha in the {named} artifact" in item["error"]
