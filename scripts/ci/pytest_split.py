"""Run one part of the test suite, so CI can spread it over several machines.

``python -m pytest -p scripts.ci.pytest_split --ci-split 2/5`` collects only the
test files that belong to part 2 of 5. Every part is an ordinary serial pytest
process on its own runner: nothing runs side by side inside one checkout, so the
serial-only guard in ``tests/fakes/conftest.py`` still holds.

The split works per file and hooks into pytest's own collection. Each file
pytest finds is mapped to exactly one part by :func:`part_for`, so a new test
file always runs somewhere without being listed anywhere.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path

import pytest

#: The part whose CI job downloads the real-data slice.
SLICE_PART = 1

#: Test files that read the slice, so they must run in :data:`SLICE_PART`.
#: In any other part the file is missing while ``REQUIRE_REAL_DATA_SLICE`` is
#: set, which fails the tests instead of skipping them.
SLICE_FILES = frozenset({"tests/test_differential_reference_strategies.py"})

#: Approximate CI seconds of the slowest files. They only balance the parts: a
#: wrong or missing entry makes one part slower, it never drops a test.
SLOW_FILES: Mapping[str, float] = {
    "tests/test_gate_tests_harness.py": 510.0,  # runs scripts/gate-tests.sh as a whole
    "tests/test_suite_isolation.py": 430.0,
    "tests/test_alpaca_adapter.py": 70.0,
    "tests/test_backtest_account_loss_breaker.py": 26.0,
    "tests/test_script_import_origin.py": 23.0,
    "tests/agents/test_guard_shell.py": 15.0,
    "tests/test_live_daemon_shutdown.py": 14.0,
    "tests/test_dukascopy_pipeline.py": 13.0,
}

_SPLIT = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")


def parse_split(value: str) -> tuple[int, int]:
    """``"2/5"`` as ``(2, 5)``."""
    match = _SPLIT.fullmatch(value)
    if match is None:
        raise ValueError(f"expected PART/TOTAL such as 2/5, got {value!r}")
    part, total = int(match[1]), int(match[2])
    if part > total:
        raise ValueError(f"part {part} does not exist in a split into {total}")
    return part, total


def _slow_file_parts(slow_files: Mapping[str, float], total: int) -> dict[str, int]:
    """Give each slow file, longest first, to the part with the least work."""
    load = dict.fromkeys(range(1, total + 1), 0.0)
    parts: dict[str, int] = {}
    for path in sorted(slow_files, key=lambda p: (p not in SLICE_FILES, -slow_files[p], p)):
        part = SLICE_PART if path in SLICE_FILES else min(load, key=lambda n: (load[n], n))
        parts[path] = part
        load[part] += slow_files[path]
    return parts


def part_for(path: str, total: int) -> int:
    """The part, 1 to ``total``, that runs the test file at ``path``.

    ``path`` is relative to the repository root, with forward slashes.
    """
    if path in SLICE_FILES:
        return SLICE_PART
    slow = _slow_file_parts(SLOW_FILES, total).get(path)
    if slow is not None:
        return slow
    return int(hashlib.sha256(path.encode()).hexdigest(), 16) % total + 1


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--ci-split",
        metavar="PART/TOTAL",
        help="collect only the test files of this part, e.g. 2/5",
    )


def pytest_configure(config: pytest.Config) -> None:
    value = config.getoption("--ci-split")
    if value is None:
        return
    try:
        parse_split(value)
    except ValueError as exc:
        raise pytest.UsageError(f"--ci-split: {exc}") from exc


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    value = config.getoption("--ci-split")
    if value is None or collection_path.suffix != ".py" or not collection_path.is_file():
        return None
    if collection_path.name in ("__init__.py", "conftest.py"):
        return None  # shared by every part
    part, total = parse_split(value)
    path = collection_path.relative_to(config.rootpath).as_posix()
    # None, not False: other hooks (--ignore, the virtualenv check) still decide.
    return None if part_for(path, total) == part else True
