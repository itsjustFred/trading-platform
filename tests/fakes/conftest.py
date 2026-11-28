"""Serial-only guard for the broker fakes.

The fakes patch ``sys.modules`` and keep per-instance broker state; running
them under pytest-xdist would race. Refuse ``-n``/``--numprocesses`` here so
a future CI speed-up cannot silently parallelise these contract tests.
"""

from __future__ import annotations

import pytest


def pytest_configure(config: pytest.Config) -> None:
    if not config.pluginmanager.hasplugin("xdist"):
        return
    if config.getoption("numprocesses"):
        raise pytest.UsageError(
            "tests/fakes must run serially: the fakes patch sys.modules "
            "and keep per-instance broker state (see README.md)"
        )
