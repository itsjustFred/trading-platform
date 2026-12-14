"""Atomic directory replacement (``shared.atomic_io::replace_directory_atomically``).

A job directory holds several outputs that only make sense together. A
crash part-way through writing them must leave either the previous complete
set or no directory at all, never new files over an older generation's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shared.atomic_io import replace_directory_atomically


def _write(names: dict[str, str]):
    def _writer(staging: Path) -> str:
        for name, text in names.items():
            (staging / name).write_text(text, encoding="utf-8")
        return "done"

    return _writer


def _contents(directory: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in directory.iterdir()}


def test_creates_directory_with_writer_outputs(tmp_path):
    target = tmp_path / "job"

    assert replace_directory_atomically(target, _write({"a": "1", "b": "2"})) == "done"

    assert _contents(target) == {"a": "1", "b": "2"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["job"]


def test_replaces_existing_generation_wholesale(tmp_path):
    target = tmp_path / "job"
    target.mkdir()
    (target / "a").write_text("old", encoding="utf-8")
    (target / "stale").write_text("old", encoding="utf-8")

    replace_directory_atomically(target, _write({"a": "new"}))

    assert _contents(target) == {"a": "new"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["job"]


def test_writer_failure_keeps_previous_generation_untouched(tmp_path):
    target = tmp_path / "job"
    target.mkdir()
    (target / "a").write_text("old-a", encoding="utf-8")
    (target / "b").write_text("old-b", encoding="utf-8")

    def _crash(staging: Path) -> None:
        (staging / "a").write_text("new-a", encoding="utf-8")
        raise RuntimeError("killed mid-write")

    with pytest.raises(RuntimeError, match="killed mid-write"):
        replace_directory_atomically(target, _crash)

    assert _contents(target) == {"a": "old-a", "b": "old-b"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["job"]


def test_writer_failure_without_previous_generation_leaves_nothing(tmp_path):
    target = tmp_path / "job"

    def _crash(staging: Path) -> None:
        (staging / "a").write_text("partial", encoding="utf-8")
        raise RuntimeError("killed mid-write")

    with pytest.raises(RuntimeError):
        replace_directory_atomically(target, _crash)

    assert list(tmp_path.iterdir()) == []


def test_failed_swap_restores_previous_generation(tmp_path, monkeypatch):
    import shared.atomic_io as atomic_io

    target = tmp_path / "job"
    target.mkdir()
    (target / "a").write_text("old", encoding="utf-8")
    real_replace = atomic_io.os.replace
    calls = {"n": 0}

    def _flaky_replace(src, dst):
        calls["n"] += 1
        # First call parks the old generation; the second (staging onto
        # target) fails as if the filesystem refused the rename.
        if calls["n"] == 2:
            raise OSError("rename refused")
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", _flaky_replace)

    with pytest.raises(OSError, match="rename refused"):
        replace_directory_atomically(target, _write({"a": "new"}))

    assert _contents(target) == {"a": "old"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["job"]


def test_rejects_upward_traversal(tmp_path):
    with pytest.raises(ValueError):
        replace_directory_atomically(tmp_path / ".." / "job", _write({"a": "1"}))


def test_rejects_existing_non_directory_target(tmp_path):
    target = tmp_path / "job"
    target.write_text("a file", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        replace_directory_atomically(target, _write({"a": "1"}))

    assert target.read_text(encoding="utf-8") == "a file"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["job"]
