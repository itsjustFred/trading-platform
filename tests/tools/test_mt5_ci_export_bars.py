"""Tests for tools/mt5_ci/contract_specs.py and export_mt5_bars.py (#477).

The custom-symbol export is the seam where the platform's OHLCV store becomes
MT5 tester input: bid OHLC plus a per-bar spread in points.  These tests pin
the spread derivation, the file layout the Windows workflow consumes, and the
refusal when the store cannot supply two-sided quotes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from runner.job import manifest_sha256
from shared import ohlcv_store
from tools.mt5_ci import export_mt5_bars
from tools.mt5_ci.contract_specs import contract_spec, known_symbols


def _frame(*, with_ask: bool = True) -> pd.DataFrame:
    timestamps = pd.date_range("2024-01-02 10:00", periods=3, freq="1min", tz="UTC")
    data = {
        "timestamp": timestamps,
        "open": [1.10000, 1.10010, 1.10020],
        "high": [1.10050, 1.10060, 1.10070],
        "low": [1.09990, 1.10000, 1.10010],
        "close": [1.10040, 1.10050, 1.10060],
        "volume": [10.0, 20.0, 30.0],
    }
    if with_ask:
        # 2-point spread at 1e-5 point size -> SPREAD column = 2.
        data["ask_close"] = [c + 0.00002 for c in data["close"]]
    return pd.DataFrame(data)


def _store(tmp_path: Path, *, with_ask: bool = True) -> Path:
    ohlcv_store.write_frame(
        tmp_path,
        "dukascopy",
        "EURUSD",
        "1m",
        _frame(with_ask=with_ask),
        asset_class="fx",
    )
    return tmp_path


def _plan() -> dict:
    return {
        "symbols": [
            {
                "symbol": "EURUSD",
                "custom_symbol": contract_spec("EURUSD").custom_symbol,
                "from": "2024-01-02",
                "to": "2024-01-02",
                "params": contract_spec("EURUSD").mt5_params(),
            }
        ]
    }


def test_contract_spec_bridge_params() -> None:
    spec = contract_spec("EURUSD")
    assert spec.custom_symbol == "EURUSD_CI"
    native = spec.native_params()
    # tick_size == tick_value == point -> the native sizing formula's
    # conversion factor is 1, so quantities are plain units.
    assert native["tick_size"] == spec.point
    assert native["tick_value"] == spec.point
    assert native["lot_step"] == pytest.approx(0.01 * 100_000.0)
    assert native["min_lot"] == pytest.approx(0.01 * 100_000.0)
    mt5 = spec.mt5_params()
    assert mt5["symbol"] == "EURUSD_CI"
    assert mt5["contract_size"] == "100000"
    assert mt5["calc_mode"] == "forex"


def test_index_and_metal_specs_use_cfdleverage() -> None:
    """SYMBOL_CALC_MODE_CFD ignores the tester Leverage, so index/metal
    custom symbols must use CFDLEVERAGE or MT5 refuses every order whose
    notional exceeds the deposit (#564)."""
    for symbol in ("NAS100", "SP500", "US30", "XAUUSD"):
        assert contract_spec(symbol).mt5_params()["calc_mode"] == "cfdleverage"
    # FX keeps the forex calc mode (leverage already applies there).
    assert contract_spec("EURUSD").mt5_params()["calc_mode"] == "forex"
    assert contract_spec("USDJPY").mt5_params()["calc_mode"] == "forex"


def test_contract_spec_rejects_unknown_symbol() -> None:
    with pytest.raises(KeyError, match="no MT5 contract spec"):
        contract_spec("NOTASYM")
    assert "EURUSD" in known_symbols()
    assert "NAS100" in known_symbols()


def test_export_plan_writes_mt5_import_files(tmp_path: Path) -> None:
    data_root = _store(tmp_path)
    out = tmp_path / "mt5_data"
    manifest = export_mt5_bars.export_plan(
        _plan(), data_root=data_root, source="dukascopy", out_dir=out
    )
    assert len(manifest["symbols"]) == 1
    entry = manifest["symbols"][0]
    csv_path = out / entry["csv"]
    assert csv_path.is_file()
    lines = csv_path.read_text(encoding="ascii").splitlines()
    assert lines[0].startswith("<DATE>\t<TIME>")
    assert lines[0].endswith("<SPREAD>")
    assert len(lines) == 4  # header + 3 bars
    # ask_close - close = 0.00002 = 2 points at point=1e-5.
    assert lines[1].split("\t")[-1] == "2"

    params_path = out / "imports" / entry["params"]
    params = dict(
        line.split("=", 1)
        for line in params_path.read_text(encoding="ascii").splitlines()
        if "=" in line
    )
    assert params["symbol"] == "EURUSD_CI"
    assert params["csv"] == f"mt5_ci\\{entry['csv']}"
    assert params["point"] == "0.00001"

    symbols_json = json.loads((out / "symbols.json").read_text(encoding="utf-8"))
    assert symbols_json["symbols"][0]["custom_symbol"] == "EURUSD_CI"
    assert symbols_json["symbols"][0]["bars"] == 3


def test_spread_falls_back_per_bar_to_ask_open(tmp_path: Path) -> None:
    """Bars with a missing ask_close use ask_open - open; the fallback is
    per-bar, not all-or-nothing."""
    frame = _frame()
    frame.loc[1, "ask_close"] = None
    frame["ask_open"] = [o + 0.00003 for o in frame["open"]]
    data_root = tmp_path / "store"
    ohlcv_store.write_frame(
        data_root, "dukascopy", "EURUSD", "1m", frame,
        asset_class="fx",
    )
    out = tmp_path / "mt5_data"
    export_mt5_bars.export_plan(
        _plan(), data_root=data_root, source="dukascopy", out_dir=out
    )
    lines = (out / "EURUSD_CI_M1.csv").read_text(encoding="ascii").splitlines()
    spreads = [line.split("\t")[-1] for line in lines[1:]]
    # Bars 0 and 2: ask_close - close = 2 points. Bar 1: ask_open - open = 3.
    assert spreads == ["2", "3", "2"]


def test_export_plan_refuses_single_price_data(tmp_path: Path) -> None:
    data_root = _store(tmp_path, with_ask=False)
    plan = _plan()
    with pytest.raises(export_mt5_bars.ExportError, match="ask_"):
        export_mt5_bars.export_plan(
            plan, data_root=data_root, source="dukascopy", out_dir=tmp_path / "out"
        )


def test_export_plan_refuses_missing_dataset(tmp_path: Path) -> None:
    plan = _plan()
    with pytest.raises(export_mt5_bars.ExportError, match="run fetch-ohlcv"):
        export_mt5_bars.export_plan(
            plan, data_root=tmp_path, source="dukascopy", out_dir=tmp_path / "out"
        )


def test_export_records_the_manifest_hash_the_platform_side_pins(tmp_path: Path) -> None:
    """Both sides' hashes are compared, so they must be the same digest (#864)."""
    data_root = _store(tmp_path)
    out = tmp_path / "mt5_data"
    export_mt5_bars.export_plan(
        _plan(), data_root=data_root, source="Dukascopy", out_dir=out
    )
    written = json.loads((out / "symbols.json").read_text(encoding="utf-8"))
    assert written["ohlcv_manifest_sha"] == manifest_sha256(data_root, "dukascopy")
