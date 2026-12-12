"""Signal-replay persistence on the viewer's ``run-signals`` path (#656)."""

from __future__ import annotations

from typing import Any

import viewer.http_helpers
import viewer.routers.backtests as backtests_router
from tests.test_viewer_features import (
    _leverage_replay_payload,
    _stub_signal_replay_pipeline,
    _wait_for_viewer_task,
)


def _run_replay(viewer_client, monkeypatch) -> dict[str, Any]:
    import viewer.main as viewer_app_module

    _stub_signal_replay_pipeline(viewer_app_module, monkeypatch, {})
    response = viewer_client.post("/api/backtests/run-signals", json=_leverage_replay_payload())
    assert response.status_code == 202
    return _wait_for_viewer_task(viewer_app_module, response.json()["task_id"])


def test_failed_row_write_retries_the_import(viewer_client, monkeypatch, tmp_path) -> None:
    """A row write that fails after the artifact landed is back-filled at once,
    so the replay is not missing from the backtest list until a restart."""
    store = backtests_router.backtest_store
    imported: list[str] = []

    def _save_without_row(result, *, path):
        raise store.BacktestSqlitePersistError("database is locked")

    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", tmp_path)
    monkeypatch.setattr(store, "save", _save_without_row)
    monkeypatch.setattr(
        viewer.http_helpers,
        "_import_artifact_row",
        lambda result: imported.append(result.meta.id),
    )

    task = _run_replay(viewer_client, monkeypatch)

    assert task["status"] == "completed"
    assert imported == ["signal-replay-leverage"]


def test_successful_save_does_not_re_import(viewer_client, monkeypatch, tmp_path) -> None:
    store = backtests_router.backtest_store
    imported: list[str] = []

    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", tmp_path)
    monkeypatch.setattr(store, "save", lambda result, *, path: None)
    monkeypatch.setattr(
        viewer.http_helpers,
        "_import_artifact_row",
        lambda result: imported.append(result.meta.id),
    )

    task = _run_replay(viewer_client, monkeypatch)

    assert task["status"] == "completed"
    assert imported == []


def test_refused_artifact_path_fails_the_task(viewer_client, monkeypatch, tmp_path) -> None:
    """When containment refuses the artifact path (e.g. a symlink at that
    name), the replay fails instead of re-creating the unchecked join."""
    store = backtests_router.backtest_store
    saved: list[Any] = []

    monkeypatch.setattr(viewer.http_helpers, "BACKTESTS_DIR", tmp_path)
    monkeypatch.setattr(store, "artifact_path", lambda *_a, **_k: None)
    monkeypatch.setattr(store, "save", lambda result, *, path: saved.append(path))

    task = _run_replay(viewer_client, monkeypatch)

    assert task["status"] == "failed"
    assert saved == []
