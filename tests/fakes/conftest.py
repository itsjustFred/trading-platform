"""Serial-only guard for the broker fakes.

The fakes patch ``sys.modules`` and keep per-instance broker state; running
them under a parallel pytest runner would race. Refuse any worker request
here so a future CI speed-up cannot silently parallelise these contract
tests, whichever plugin or spelling asks for it.
"""

from __future__ import annotations

import os
import re

import pytest

# Any registered option whose name suggests parallelism counts, whatever
# plugin contributed it — enumerating spellings cannot keep up with new
# runners, but "worker"/"process"/"parallel"/"concurrency" in the name can.
_SUSPECT_OPTION = re.compile(
    r"worker|process|parallel|concurren|jobs?", re.IGNORECASE
)
# Same idea for environment: a runner configured purely through env vars
# (or an xdist worker already spawned) still trips the guard.
_SUSPECT_ENV = re.compile(
    r"PYTEST.*(?:WORKER|PROCESS|PARALLEL|CONCURREN|JOB)", re.IGNORECASE
)


def _asks_for_workers(config: pytest.Config) -> bool:
    for name, value in vars(config.option).items():
        if _SUSPECT_OPTION.search(name) and value:
            return True
    # Raw args catch spellings no plugin registered (a mistyped or
    # forward-compatible flag). The keyword expression is free text — a
    # value like "-n fast" must not read as a worker request — so the arg
    # equal to that option's value is skipped. Other option values are
    # paths or node ids, which pytest itself would not parse as a
    # following worker flag.
    keyword = getattr(config.option, "keyword", None)
    for arg in config.args:
        text = str(arg)
        if text == keyword:
            continue
        if (
            (
                (text.startswith("-n") or text.startswith("-j"))
                and not text.startswith("--")
            )
            or text.startswith("--numprocesses")
            or text.startswith("--workers")
            or text.startswith("--jobs")
            or text.startswith("--forks")
            or text.startswith("--processes")
        ):
            return True
    return False


def pytest_configure(config: pytest.Config) -> None:
    parallel_env = any(_SUSPECT_ENV.search(key) for key in os.environ)
    if parallel_env or _asks_for_workers(config):
        raise pytest.UsageError(
            "tests/fakes must run serially: the fakes patch sys.modules "
            "and keep per-instance broker state (see README.md)"
        )
