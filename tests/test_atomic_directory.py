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


def _swap_prefix(target: Path) -> str:
    import shared.atomic_io as atomic_io

    return atomic_io._directory_swap_prefix(target)


def _dead_pid() -> int:
    # Above the kernel's pid_max, so no live process can carry it.
    return int(Path("/proc/sys/kernel/pid_max").read_text().strip()) + 1


def test_sweeps_siblings_of_a_killed_writer(tmp_path):
    """A writer killed between park and swap leaves both generations as
    hidden siblings; the next call for that target removes them."""
    target = tmp_path / "job"
    prefix = _swap_prefix(target)
    for suffix in ("old", "staging"):
        leftover = tmp_path / f"{prefix}{_dead_pid()}-deadbeef.{suffix}"
        leftover.mkdir()
        (leftover / "trades.parquet").write_text("stale", encoding="utf-8")
    live = tmp_path / f"{prefix}{__import__('os').getpid()}-cafebabe.staging"
    live.mkdir()

    replace_directory_atomically(target, _write({"a": "new"}))

    assert _contents(target) == {"a": "new"}
    # Only the live writer's sibling (this process) survives.
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(["job", live.name])


def test_sweep_leaves_other_targets_siblings_alone(tmp_path):
    other = tmp_path / "other"
    leftover = tmp_path / f"{_swap_prefix(other)}{_dead_pid()}-deadbeef.old"
    leftover.mkdir()

    replace_directory_atomically(tmp_path / "job", _write({"a": "1"}))

    assert leftover.is_dir()


@pytest.mark.parametrize("dangling", [False, True])
def test_rejects_symlinked_target(tmp_path, dangling):
    real = tmp_path / "real"
    if not dangling:
        real.mkdir()
        (real / "a").write_text("old", encoding="utf-8")
    target = tmp_path / "job"
    target.symlink_to(real, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink"):
        replace_directory_atomically(target, _write({"a": "new"}))

    assert target.is_symlink()
    if not dangling:
        assert _contents(real) == {"a": "old"}


def test_long_target_name_near_name_max(tmp_path):
    """Sibling names must not grow with the target name: a job directory name
    close to NAME_MAX (255) still swaps in."""
    target = tmp_path / ("j" * 250)

    replace_directory_atomically(target, _write({"a": "1"}))
    replace_directory_atomically(target, _write({"a": "2"}))

    assert _contents(target) == {"a": "2"}


def test_failed_restore_keeps_previous_generation_and_raises_swap_error(
    tmp_path, monkeypatch, caplog
):
    import shared.atomic_io as atomic_io

    target = tmp_path / "job"
    target.mkdir()
    (target / "a").write_text("old", encoding="utf-8")
    real_replace = atomic_io.os.replace
    calls = {"n": 0}

    def _replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("swap refused")
        if calls["n"] == 3:
            raise OSError("restore refused")
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", _replace)

    with caplog.at_level("WARNING", logger="shared.atomic_io"):
        with pytest.raises(OSError, match="swap refused"):
            replace_directory_atomically(target, _write({"a": "new"}))

    parked = [p for p in tmp_path.iterdir() if p.name.endswith(".old")]
    assert len(parked) == 1
    assert _contents(parked[0]) == {"a": "old"}
    assert str(parked[0]) in caplog.text


def test_lost_race_to_another_writer_retries_and_wins(tmp_path, monkeypatch):
    """Another writer swaps its generation in after our park check: the swap
    retries, parks that generation and lands ours (last writer wins)."""
    import errno

    import shared.atomic_io as atomic_io

    target = tmp_path / "job"
    real_replace = atomic_io.os.replace
    calls = {"n": 0}

    def _replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            Path(dst).mkdir()
            (Path(dst) / "a").write_text("other writer", encoding="utf-8")
            raise OSError(errno.ENOTEMPTY, "Directory not empty")
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", _replace)

    replace_directory_atomically(target, _write({"a": "ours"}))

    assert _contents(target) == {"a": "ours"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["job"]


def test_concurrent_writers_each_land_a_complete_generation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    target = tmp_path / "job"

    def _one(tag: str) -> None:
        replace_directory_atomically(
            target, _write({"a": tag, "b": tag, "c": tag})
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        for trial in range(30):
            futures = [pool.submit(_one, f"{trial}-{w}") for w in range(2)]
            for future in futures:
                future.result()
            contents = _contents(target)
            assert set(contents) == {"a", "b", "c"}
            assert len(set(contents.values())) == 1, contents
    assert sorted(p.name for p in tmp_path.iterdir()) == ["job"]
