"""``ohlcv_store.frames_kept``: an unchanged price window is read once."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from shared import ohlcv_store


def _write(root: Path, *, close: float = 1.0, days: int = 10) -> None:
    ohlcv_store.write_frame(
        root,
        "src",
        "SYM",
        "1d",
        pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-01", periods=days, freq="D", tz="UTC"),
                "open": 1.0,
                "high": close + 1.0,
                "low": 0.5,
                "close": close,
                "volume": 10.0,
            }
        ),
        asset_class="crypto",
    )


def _load(root: Path, start: str = "2024-01-02", end: str = "2024-01-05", **kwargs) -> pd.DataFrame:
    entry, frame = ohlcv_store.load_dataset(root, "SYM", "1d", start=start, end=end, **kwargs)
    assert entry is not None
    return frame


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[list[Path]]:
    seen: list[list[Path]] = []
    real = ohlcv_store._read_segment_frames

    def counted(paths: list[Path], **kwargs):
        seen.append(paths)
        return real(paths, **kwargs)

    monkeypatch.setattr(ohlcv_store, "_read_segment_frames", counted)
    return seen


def test_an_unchanged_window_is_read_once(tmp_path: Path, reads: list) -> None:
    _write(tmp_path)
    plain = _load(tmp_path)
    reads.clear()
    with ohlcv_store.frames_kept():
        frames = [_load(tmp_path) for _ in range(3)]
    assert len(reads) == 1
    for frame in frames:
        pd.testing.assert_frame_equal(frame, plain, check_exact=True)


def test_outside_the_block_every_read_goes_to_the_file(tmp_path: Path, reads: list) -> None:
    _write(tmp_path)
    with ohlcv_store.frames_kept():
        _load(tmp_path)
    _load(tmp_path)
    _load(tmp_path)
    assert len(reads) == 3
    assert not ohlcv_store._kept_frames._frames


def test_a_window_only_answers_for_its_own_bounds_and_columns(tmp_path: Path) -> None:
    """A training window must never be handed out as validation or test data."""
    _write(tmp_path)
    with ohlcv_store.frames_kept():
        for _ in range(2):
            assert len(_load(tmp_path, "2024-01-02", "2024-01-05")) == 4
            later = _load(tmp_path, "2024-01-06", "2024-01-07")
            assert later["timestamp"].dt.day.tolist() == [6, 7]
            assert len(_load(tmp_path, "2024-01-02", "2024-01-07")) == 6
            assert list(_load(tmp_path, columns=["close"]).columns) == ["close"]
            assert "open" in _load(tmp_path).columns


def test_a_caller_cannot_change_what_the_next_one_gets(tmp_path: Path) -> None:
    _write(tmp_path)
    with ohlcv_store.frames_kept():
        for _ in range(3):
            frame = _load(tmp_path)
            assert frame["close"].tolist() == [1.0] * 4
            assert "signal" not in frame.columns
            frame.loc[:, "close"] = -5.0
            frame["signal"] = 1


def test_a_replaced_price_file_is_read_again(tmp_path: Path) -> None:
    _write(tmp_path)
    with ohlcv_store.frames_kept():
        assert _load(tmp_path)["close"].iloc[0] == 1.0
        _write(tmp_path, close=2.0)
        assert _load(tmp_path)["close"].iloc[0] == 2.0


def test_the_inner_block_shares_with_the_outer_one(tmp_path: Path, reads: list) -> None:
    _write(tmp_path)
    with ohlcv_store.frames_kept():
        with ohlcv_store.frames_kept():
            _load(tmp_path)
        _load(tmp_path)
    assert len(reads) == 1


def test_windows_above_the_limit_are_not_kept(
    tmp_path: Path, reads: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path)
    size = int(_load(tmp_path).memory_usage(deep=True).sum())
    reads.clear()
    monkeypatch.setattr(ohlcv_store, "KEPT_FRAMES_MAX_BYTES", size)
    with ohlcv_store.frames_kept():
        _load(tmp_path)
        _load(tmp_path, "2024-01-06", "2024-01-09")  # no room left
        _load(tmp_path)
        _load(tmp_path, "2024-01-06", "2024-01-09")
        _load(tmp_path, "2024-01-01", "2024-01-10")  # too large by itself
    assert len(reads) == 4


def test_a_missing_file_fails_as_before(tmp_path: Path) -> None:
    _write(tmp_path)
    entry = ohlcv_store.find_dataset(tmp_path, "SYM", "1d")
    assert entry is not None
    with ohlcv_store.frames_kept():
        ohlcv_store.read_frame(entry)
        entry.path.unlink()
        with pytest.raises(FileNotFoundError):
            ohlcv_store.read_frame(entry)


@pytest.mark.parametrize(
    ("module", "function"),
    [
        ("runner.optimizer", "run_optimization"),
        ("runner.walkforward", "run_walkforward"),
        ("runner.backtest_grid", "run_backtest_grid"),
    ],
)
def test_the_long_runs_keep_their_windows(
    module: str, function: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    entered: list[int] = []
    monkeypatch.setattr(ohlcv_store._kept_frames, "enter", lambda: entered.append(1))
    monkeypatch.setattr(ohlcv_store._kept_frames, "leave", lambda: None)
    with pytest.raises(TypeError):
        getattr(importlib.import_module(module), function)(no_such_argument=1)
    assert entered == [1]
