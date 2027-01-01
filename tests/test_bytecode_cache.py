"""``tests/bytecode_cache.py`` may save a compile, never change what runs."""

from __future__ import annotations

import hashlib
import importlib.util
import marshal
import os
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import CodeType, SimpleNamespace

import pytest
from _pytest.assertion import rewrite

from tests import bytecode_cache
from tests.bytecode_cache import MAX_IDLE_SECONDS, BytecodeCache
from tests.conftest import PROJECT_ROOT, sandboxed_env

SOURCE = b"def answer():\n    return 42\n\n\ndef fail():\n    raise ValueError('x')\n"


def _builder(source: bytes, path: str, built: list[str]) -> Callable[[], CodeType]:
    def _build() -> CodeType:
        built.append(path)
        return compile(source, path, "exec", dont_inherit=True)

    return _build


def _load(cache: BytecodeCache, source: bytes, path: str, built: list[str]) -> dict[str, object]:
    namespace: dict[str, object] = {}
    exec(cache.code("module", source, path, _builder(source, path, built)), namespace)
    return namespace


def test_the_second_load_does_not_compile(tmp_path: Path) -> None:
    built: list[str] = []
    for _ in range(2):
        namespace = _load(BytecodeCache(tmp_path / "cache"), SOURCE, "/a/m.py", built)
        assert namespace["answer"]() == 42  # type: ignore[operator]
    assert built == ["/a/m.py"]


def test_changed_source_is_compiled_even_with_the_same_size_and_path(tmp_path: Path) -> None:
    cache, built = BytecodeCache(tmp_path / "cache"), []
    _load(cache, SOURCE, "/a/m.py", built)
    changed = SOURCE.replace(b"42", b"43")
    assert _load(cache, changed, "/a/m.py", built)["answer"]() == 43  # type: ignore[operator]
    assert len(built) == 2


def test_another_kind_of_compile_is_another_entry(tmp_path: Path) -> None:
    cache, built = BytecodeCache(tmp_path / "cache"), []
    for kind in ("module", "asserts"):
        cache.code(kind, SOURCE, "/a/m.py", _builder(SOURCE, "/a/m.py", built))
    assert len(built) == 2


def test_an_entry_of_another_checkout_reports_this_checkouts_path(tmp_path: Path) -> None:
    cache, built = BytecodeCache(tmp_path / "cache"), []
    _load(cache, SOURCE, "/first/m.py", built)
    namespace = _load(cache, SOURCE, "/second/m.py", built)
    assert built == ["/first/m.py"]
    with pytest.raises(ValueError) as caught:
        namespace["fail"]()  # type: ignore[operator]
    assert traceback.extract_tb(caught.value.__traceback__)[-1].filename == "/second/m.py"


@pytest.mark.parametrize("damage", [b"", b"short", None, "flip"])
def test_a_damaged_entry_is_compiled_again(tmp_path: Path, damage: bytes | str | None) -> None:
    cache, built = BytecodeCache(tmp_path / "cache"), []
    _load(cache, SOURCE, "/a/m.py", built)
    (entry,) = [p for p in (tmp_path / "cache").iterdir() if p.name != "pruned"]
    raw = entry.read_bytes()
    if damage == "flip":
        entry.write_bytes(raw[:-3] + bytes([raw[-3] ^ 0xFF]) + raw[-2:])
    elif damage is None:
        entry.write_bytes(raw[: len(raw) // 2])
    else:
        assert isinstance(damage, bytes)
        entry.write_bytes(damage)
    for _ in range(2):
        assert _load(cache, SOURCE, "/a/m.py", built)["answer"]() == 42  # type: ignore[operator]
    assert len(built) == 2, "the damaged entry was used, or not replaced"


def test_an_entry_whose_content_does_not_match_its_digest_never_runs(tmp_path: Path) -> None:
    """Loadable code is not enough: these bytes are not what was written."""
    cache, built = BytecodeCache(tmp_path / "cache"), []
    _load(cache, SOURCE, "/a/m.py", built)
    (entry,) = [p for p in (tmp_path / "cache").iterdir() if p.name != "pruned"]
    other = marshal.dumps(compile("def answer():\n    return 0\n", "/a/m.py", "exec"))
    entry.write_bytes(entry.read_bytes()[:32] + other)
    assert _load(cache, SOURCE, "/a/m.py", built)["answer"]() == 42  # type: ignore[operator]
    assert len(built) == 2


def test_an_entry_that_holds_no_code_is_compiled_again(tmp_path: Path) -> None:
    cache, built = BytecodeCache(tmp_path / "cache"), []
    _load(cache, SOURCE, "/a/m.py", built)
    (entry,) = [p for p in (tmp_path / "cache").iterdir() if p.name != "pruned"]
    body = marshal.dumps(42)
    entry.write_bytes(hashlib.sha256(body).digest() + body)
    assert _load(cache, SOURCE, "/a/m.py", built)["answer"]() == 42  # type: ignore[operator]
    assert len(built) == 2


def test_another_interpreter_gets_its_own_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, built = BytecodeCache(tmp_path / "cache"), []
    _load(cache, SOURCE, "/a/m.py", built)
    monkeypatch.setattr(bytecode_cache, "_INTERPRETER", "another build")
    _load(cache, SOURCE, "/a/m.py", built)
    assert len(built) == 2


def test_an_unusable_directory_only_costs_the_compile(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    built: list[str] = []
    for _ in range(2):
        _load(BytecodeCache(blocker / "cache"), SOURCE, "/a/m.py", built)
    assert len(built) == 2


def test_concurrent_writers_leave_one_good_entry(tmp_path: Path) -> None:
    source = SOURCE + b"\n".join(b"x%d = %d" % (i, i) for i in range(5000))
    start = threading.Barrier(8)

    def _work(_: int) -> list[object]:
        start.wait(timeout=30)
        return [
            _load(BytecodeCache(tmp_path / "c"), source, "/a/m.py", [])["x4999"]
            for _ in range(5)
        ]

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(_work, range(8))) == [[4999] * 5] * 8
    assert len([p for p in (tmp_path / "c").iterdir() if p.name != "pruned"]) == 1


def test_idle_entries_go_and_used_ones_stay(tmp_path: Path) -> None:
    directory = tmp_path / "cache"
    cache = BytecodeCache(directory)
    old = time.time() - MAX_IDLE_SECONDS - 60
    _load(cache, SOURCE, "/a/m.py", [])
    (used,) = [p for p in directory.iterdir() if p.name != "pruned"]
    idle = directory / "0123"
    idle.write_bytes(b"x")
    for path in (used, idle, directory / "pruned"):
        os.utime(path, (old, old))
    _load(cache, SOURCE, "/a/m.py", [])  # a hit renews the entry
    _load(cache, SOURCE + b"y = 1\n", "/a/m.py", [])  # a write looks for idle ones
    assert used.exists()
    assert not idle.exists()


def test_a_test_file_edited_while_pytest_rewrites_it_is_not_filed_wrongly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "test_x.py"
    path.write_bytes(b"value = 1\n")

    def _rewrite_after_an_edit(fn: Path, config: object) -> tuple[bytes, CodeType]:
        fn.write_bytes(b"value = 2\n")
        source = fn.read_bytes()
        return importlib.util.source_hash(source), compile(source, str(fn), "exec")

    monkeypatch.setattr(rewrite, "_rewrite_test", _rewrite_after_an_edit)
    bytecode_cache.cache_rewritten_asserts(BytecodeCache(tmp_path / "cache"))
    config = SimpleNamespace(getini=lambda name: False)
    source_hash, _ = rewrite._rewrite_test(path, config)  # type: ignore[arg-type]
    assert source_hash == importlib.util.source_hash(b"value = 2\n")
    assert not (tmp_path / "cache").exists()


def test_loaded_code_records_the_same_hashes_with_a_warm_cache(tmp_path: Path) -> None:
    """The promotion gate's record comes from the file, not from the cache."""
    body = (
        "import sys, json\n"
        "import live_runner.accounts_env\n"
        "from shared import loaded_code\n"
        "assert loaded_code.compile.__module__ == 'tp_test_bytecode_cache'\n"
        "print(json.dumps({k: sorted(v) for k, v in sorted(loaded_code._LOADED.items())}))\n"
    )
    outputs = []
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-c", body],
            cwd=PROJECT_ROOT,
            env=sandboxed_env(),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        outputs.append(result.stdout)
    assert outputs[0] == outputs[1]
    source = PROJECT_ROOT / "live_runner" / "accounts_env.py"
    assert hashlib.sha256(source.read_bytes()).hexdigest() in outputs[0]
