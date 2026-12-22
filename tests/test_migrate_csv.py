"""Tests for data_tools.migrate_csv backup/force semantics (B3)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from data_tools import migrate_csv
from data_tools.migrate_csv import _convert_ohlcv, _source_fingerprint


def _csv(path: Path, rows: int = 3) -> Path:
    path.write_text(
        "Datetime,Open,High,Low,Close,Volume\n"
        + "\n".join(f"2024-01-0{d},100,101,99,100.5,1000" for d in range(1, rows + 1)),
        encoding="utf-8",
    )
    return path


def test_force_backs_up_previous_artifact(tmp_path: Path) -> None:
    src = _csv(tmp_path / "a.csv")
    dest = tmp_path / "a.parquet"
    assert _convert_ohlcv(src, dest, False) == 1

    _csv(tmp_path / "a.csv", rows=5)
    with pytest.raises(RuntimeError, match="fingerprint"):
        _convert_ohlcv(src, dest, False)
    assert _convert_ohlcv(src, dest, False, force=True) == 1

    backups = list(tmp_path.glob("a.bak.*.parquet"))
    assert len(backups) == 1
    assert len(pd.read_parquet(backups[0])) == 3
    assert len(pd.read_parquet(dest)) == 5


def test_unverifiable_existing_migration_requires_force(tmp_path: Path) -> None:
    src = _csv(tmp_path / "a.csv")
    dest = tmp_path / "a.parquet"
    dest.write_bytes(b"legacy artifact")

    with pytest.raises(RuntimeError, match="no source fingerprint"):
        _convert_ohlcv(src, dest, False)


def test_source_fingerprint_reports_hash_and_rows(tmp_path: Path) -> None:
    src = _csv(tmp_path / "a.csv")
    fingerprint = _source_fingerprint(src)
    assert fingerprint.startswith("sha256:")
    assert "rows~3" in fingerprint


@pytest.fixture
def importer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Importer whose DATA_DIR and default source roots live below tmp_path."""
    monkeypatch.setattr(migrate_csv, "DATA_DIR", tmp_path / "store")
    monkeypatch.setattr(migrate_csv, "LEAN_DATA", tmp_path / "absent" / "lean")
    monkeypatch.setattr(migrate_csv, "STOCKKIT_DATA", tmp_path / "absent" / "stockkit")
    monkeypatch.setattr(migrate_csv, "LEAN_UNIVERSE", tmp_path / "absent" / "sp500.txt")
    return tmp_path


def _bars(path: Path, time_col: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"{time_col},open,high,low,close,volume\n2024-01-02T14:30:00Z,1,2,0.5,1.5,10\n",
        encoding="utf-8",
    )


def test_source_roots_come_from_the_command_line(importer: Path) -> None:
    lean = importer / "my_lean"
    _bars(lean / "XAUUSD_H1_2024.csv", "timestamp")
    _bars(lean / "AAPL_H1_730d.csv", "timestamp")
    _bars(lean / "MSFT_M15_60d.csv", "timestamp")
    _bars(lean / "equity" / "SPY_daily.csv", "timestamp")
    # Deliberately not named "data": the folder name must not matter.
    stockkit = importer / "my_stockkit"
    _bars(stockkit / "QQQ.csv", "Datetime")
    universe = importer / "members.txt"
    universe.write_text("AAPL\n", encoding="utf-8")

    migrate_csv.main(
        [
            "--execute",
            "--lean-data", str(lean),
            "--stockkit-data", str(stockkit),
            "--lean-universe", str(universe),
        ]
    )

    store = importer / "store"
    for source, symbol, timeframe in (
        ("dukascopy", "XAUUSD", "1h"),
        ("yfinance", "AAPL", "1h"),
        ("yfinance", "MSFT", "15m"),
        ("yfinance", "SPY", "1d"),
        ("yfinance", "QQQ", "5m"),
    ):
        path = migrate_csv.ohlcv_store.data_path(store, source, symbol, timeframe)
        assert path.is_file(), path
    assert (store / "universes" / "sp500_changes.txt").read_text(encoding="utf-8") == "AAPL\n"


@pytest.mark.parametrize("flag", ["--lean-data", "--stockkit-data", "--lean-universe"])
def test_a_missing_configured_source_is_refused_before_any_write(
    importer: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    present = {
        "--lean-data": importer / "lean",
        "--stockkit-data": importer / "stockkit",
        "--lean-universe": importer / "members.txt",
    }
    _bars(present["--lean-data"] / "AAPL_H1_730d.csv", "timestamp")
    _bars(present["--stockkit-data"] / "QQQ.csv", "Datetime")
    present["--lean-universe"].write_text("AAPL\n", encoding="utf-8")
    missing = importer / "nowhere"
    args = {**present, flag: missing}

    with pytest.raises(SystemExit) as refused:
        migrate_csv.main(["--execute", *(str(part) for item in args.items() for part in item)])

    assert refused.value.code == 2
    error = capsys.readouterr().err
    assert flag in error
    assert str(missing) in error
    assert not (importer / "store").exists()


@pytest.mark.parametrize("flag", ["--lean-data", "--stockkit-data", "--lean-universe"])
def test_a_source_of_the_wrong_kind_is_refused(
    importer: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    """A file is not a source directory and a directory is not a universe file."""
    file, folder = importer / "file.txt", importer / "folder"
    file.write_text("AAPL\n", encoding="utf-8")
    folder.mkdir()

    with pytest.raises(SystemExit) as refused:
        migrate_csv.main([flag, str(folder if flag == "--lean-universe" else file)])

    assert refused.value.code == 2
    assert flag in capsys.readouterr().err


def test_no_source_at_all_is_an_error(
    importer: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another machine has none of the default roots: not a green run of 0 files."""
    with pytest.raises(SystemExit) as refused:
        migrate_csv.main([])

    assert refused.value.code == 2
    error = capsys.readouterr().err
    for flag in ("--lean-data", "--stockkit-data", "--lean-universe"):
        assert flag in error


def test_an_absent_default_root_is_skipped_with_a_warning(
    importer: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stockkit = importer / "stockkit"
    _bars(stockkit / "QQQ.csv", "Datetime")

    with caplog.at_level("WARNING", logger=migrate_csv.logger.name):
        migrate_csv.main(["--execute", "--stockkit-data", str(stockkit)])

    assert migrate_csv.ohlcv_store.data_path(
        importer / "store", "yfinance", "QQQ", "5m"
    ).is_file()
    warned = "\n".join(record.getMessage() for record in caplog.records)
    assert "--lean-data" in warned
    assert "--lean-universe" in warned
    assert "--stockkit-data" not in warned


@pytest.mark.parametrize("flag", ["--lean-data", "--stockkit-data"])
def test_a_source_without_any_importable_csv_is_refused(
    importer: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    """The wrong folder must not end as a green run of 0 files."""
    folder = importer / "wrong"
    _bars(folder / "bot_state_AAPL.csv", "timestamp")

    with pytest.raises(SystemExit) as refused:
        migrate_csv.main(["--execute", flag, str(folder)])

    assert refused.value.code == 2
    error = capsys.readouterr().err
    assert flag in error
    assert str(folder) in error
    assert not (importer / "store").exists()


def test_an_empty_default_root_does_not_count_as_a_source(
    importer: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    migrate_csv.LEAN_DATA.mkdir(parents=True)

    with pytest.raises(SystemExit) as refused:
        migrate_csv.main(["--execute"])

    assert refused.value.code == 2
    assert "no source found" in capsys.readouterr().err


def test_a_repeated_run_over_migrated_files_is_not_an_error(
    importer: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing left to do is fine, as long as the source holds importable files."""
    lean = importer / "lean"
    _bars(lean / "equity" / "SPY_daily.csv", "timestamp")
    args = ["--execute", "--lean-data", str(lean)]

    migrate_csv.main(args)
    with caplog.at_level("INFO", logger=migrate_csv.logger.name):
        migrate_csv.main(args)

    assert "Migrated 0 files total." in caplog.text
