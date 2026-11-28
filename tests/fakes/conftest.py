"""Serial-only guard for the broker fakes.

The fakes patch ``sys.modules`` and keep per-instance broker state; running
them under pytest-xdist would race. Refuse ``-n``/``--numprocesses`` here so
a future CI speed-up cannot silently parallelise these contract tests.
"""

from __future__ import annotations

import pytest

# Worker-count options used by parallel runners (pytest-xdist's
# ``numprocesses``/``-n``, plus the spellings other plugins adopt). The
# fakes patch ``sys.modules`` and keep per-instance broker state, so any
# parallel execution must be refused, whichever plugin asked for it.
_PARALLEL_OPTIONS = ("numprocesses", "workers")


def _asks_for_workers(config: pytest.Config) -> bool:
    # The keyword expression is free text: a value like "-n fast" must
    # not read as a worker request, so the arg equal to that option's
    # value is skipped. Other option values are paths or node ids, which
    # pytest itself would not parse as a following worker flag.
    keyword = getattr(config.option, "keyword", None)
    for arg in config.args:
        text = str(arg)
        if text == keyword:
            continue
        if (
            (text.startswith("-n") and not text.startswith("--"))
            or text.startswith("--numprocesses")
            or text.startswith("--workers")
        ):
            return True
    return False


def pytest_configure(config: pytest.Config) -> None:
    parallel = any(config.getoption(name, None) for name in _PARALLEL_OPTIONS) or _asks_for_workers(
        config
    )
    if parallel:
        raise pytest.UsageError(
            "tests/fakes must run serially: the fakes patch sys.modules "
            "and keep per-instance broker state (see README.md)"
        )
