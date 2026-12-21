"""Importing a module must not configure the root logger; only an entry point's ``main`` may.

An import-time ``logging.basicConfig`` makes every later ``basicConfig`` in the same process a
no-op, so whichever module happens to be imported first decides the level, format and stream
of the whole process - e.g. ``scripts.fetch_differential_slice --quiet`` kept logging INFO
because ``data_tools.resample`` had already configured the root logger on import.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]

_PROBE = """
import importlib, logging, sys
importlib.import_module(sys.argv[1])
print(bool(logging.getLogger().handlers))
"""


@pytest.mark.parametrize(
    "module",
    [
        "data_tools.catalog_builder",
        "data_tools.dolthub_manager",
        "data_tools.migrate_csv",
        "data_tools.resample",
        "data_tools.validate",
        "runner.converters.cli",
    ],
)
def test_import_leaves_root_logger_unconfigured(module: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", _PROBE, module],
        cwd=REPO_ROOT,
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert completed.stdout.strip().splitlines()[-1] == "False"


def test_fetch_differential_slice_quiet_raises_the_root_level() -> None:
    probe = (
        "import logging\n"
        "import scripts.fetch_differential_slice as cli\n"
        "cli._configure_logging(True)\n"
        "print(logging.getLogger().level)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert completed.stdout.strip().splitlines()[-1] == str(logging.WARNING)


def test_viewer_startup_shows_info_lines_of_ordinary_loggers() -> None:
    """Modules without ``shared.logging`` (``runner.optimizer``) log through the root logger.

    The backend service's stderr and the strategy-conversion task logs read it, so the
    viewer has to configure it itself; it must not depend on what an import happens to do.
    """
    probe = (
        "import asyncio, logging\n"
        "import viewer.main as viewer\n"
        "class Stop(Exception): pass\n"
        "def stop(): raise Stop\n"
        "viewer.ensure_log_dir = stop\n"
        "async def start():\n"
        "    async with viewer.lifespan(viewer.app): pass\n"
        "try: asyncio.run(start())\n"
        "except Stop: pass\n"
        "logging.getLogger('runner.optimizer').info('visible to the operator')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert "INFO  visible to the operator" in completed.stderr
