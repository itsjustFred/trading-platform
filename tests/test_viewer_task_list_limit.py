"""``GET /api/data/tasks?finished_limit=`` bounds the finished tasks only (#786)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

import viewer.http_helpers as helpers
import viewer.main as viewer_main_module


@pytest.fixture
def client(monkeypatch) -> TestClient:
    statuses = ["completed", "running", "failed", "queued", "completed", "cancelled", "completed"]
    tasks: dict[str, dict[str, Any]] = {
        f"task-{index}": {
            "name": f"Task {index}",
            "status": status,
            "created_at": f"2026-01-01T00:0{index}:00+00:00",
        }
        for index, status in enumerate(statuses)
    }
    monkeypatch.setattr(helpers, "_hydrate_task_cache_once", lambda: 0)
    monkeypatch.setattr(helpers, "DATA_TASKS", tasks)
    return TestClient(viewer_main_module.app)


def _ids(client: TestClient, path: str) -> list[str]:
    return [task["id"] for task in client.get(path).json()["tasks"]]


def test_without_a_limit_every_task_is_returned(client):
    assert _ids(client, "/api/data/tasks") == [f"task-{index}" for index in range(7)]
    assert _ids(client, "/api/tasks") == [f"task-{index}" for index in range(7)]


def test_the_limit_keeps_active_tasks_and_the_newest_finished_ones(client):
    assert _ids(client, "/api/data/tasks?finished_limit=2") == [
        "task-1",
        "task-3",
        "task-5",
        "task-6",
    ]
    assert _ids(client, "/api/data/tasks?finished_limit=0") == ["task-1", "task-3"]
    assert len(_ids(client, "/api/data/tasks?finished_limit=99")) == 7


@pytest.mark.parametrize("status", ["interrupted", "manual_required"])
def test_the_limit_keeps_tasks_that_wait_for_the_operator(client, status):
    """They are final, but only the operator can restart or settle them."""
    helpers.DATA_TASKS["task-0"]["status"] = status

    assert _ids(client, "/api/data/tasks?finished_limit=0") == ["task-0", "task-1", "task-3"]


def test_a_negative_limit_is_refused(client):
    assert client.get("/api/data/tasks?finished_limit=-1").status_code == 422


@pytest.mark.parametrize("query", ["", "?finished_limit=0", "?finished_limit=2"])
def test_status_counts_cover_the_tasks_the_limit_leaves_out(client, query):
    """The task pages show totals, which must not shrink with the list."""
    helpers.DATA_TASKS["task-0"]["status"] = "no such status"

    assert client.get(f"/api/data/tasks{query}").json()["status_counts"] == {
        "manual_required": 1,
        "running": 1,
        "failed": 1,
        "queued": 1,
        "completed": 2,
        "cancelled": 1,
    }


def test_counts_only_gives_the_same_counts_without_reading_a_task(client, monkeypatch):
    """The sidebar asks every three seconds on every page."""
    helpers.DATA_TASKS["task-0"]["status"] = "no such status"
    full = client.get("/api/data/tasks").json()

    def _refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a task was serialized")

    monkeypatch.setattr(helpers, "_serialize_task", _refuse)
    counted = client.get("/api/data/tasks?counts_only=true")

    assert counted.status_code == 200
    assert counted.json() == {"tasks": [], "status_counts": full["status_counts"]}


def test_counts_only_sees_a_status_change_at_once(client):
    helpers.DATA_TASKS["task-1"]["status"] = "completed"

    counts = client.get("/api/data/tasks?counts_only=true").json()["status_counts"]
    assert counts == {"completed": 4, "failed": 1, "queued": 1, "cancelled": 1}
