"""Helper for tests that let real worker processes measure backtests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import runner.window_workers as window_workers
from tests.conftest import sandboxed_env


def record_pools(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> list[Any]:
    """Every pool opened from now on, its workers reading ``data_root``.

    A pool in the list has ``count`` (its workers) and ``answers`` (what they
    delivered, in the order it was collected). The workers measure every run: this
    process leaves them all alone, so a test does not depend on their start-up.
    """
    monkeypatch.setattr(
        window_workers,
        "_worker_environment",
        lambda: sandboxed_env(
            DATA_DIR=str(data_root), PYTHONPATH=str(window_workers.REPOSITORY_ROOT)
        ),
    )
    opened: list[Any] = []

    class _Recording(window_workers.WindowWorkers):
        def __init__(self, count: int) -> None:
            super().__init__(count)
            self.count = count
            self.answers: list[Any] = []
            opened.append(self)

        def withdraw(self, key: str) -> bool:
            return False

        def take(self, key: str) -> Any:
            self._pending[key].exception(timeout=120)
            self.answers.append(super().take(key))
            return self.answers[-1]

    monkeypatch.setattr(window_workers, "WindowWorkers", _Recording)
    return opened


def all_stopped(pool: Any) -> bool:
    return all(worker._process.poll() is not None for worker in pool._workers)
