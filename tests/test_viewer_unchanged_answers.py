"""A repeated API read is answered without a body while the answer is the same."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from starlette.middleware.gzip import GZipMiddleware

import viewer.main as viewer_main_module
from viewer.unchanged_answers import UnchangedAnswerMiddleware

DATA: dict[str, Any] = {}


def _app(*, tagged: bool) -> TestClient:
    DATA.clear()
    DATA["rows"] = ["größe"] * 400
    app = FastAPI()
    if tagged:
        app.add_middleware(UnchangedAnswerMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=500)
    calls = DATA["calls"] = []

    @app.get("/api/rows")
    def rows() -> dict[str, Any]:
        calls.append(1)
        return {"rows": DATA["rows"]}

    @app.post("/api/rows")
    def change() -> dict[str, Any]:
        return {"rows": DATA["rows"]}

    @app.get("/api/missing")
    def missing() -> None:
        raise HTTPException(404, "no")

    @app.get("/api/stream")
    def stream() -> StreamingResponse:
        return StreamingResponse(iter([b"[1,", b"2]"]), media_type="application/json")

    @app.get("/api/own-rules")
    def own_rules() -> JSONResponse:
        return JSONResponse({"a": 1}, headers={"Cache-Control": "no-store"})

    @app.get("/page")
    def page() -> dict[str, int]:
        return {"a": 1}

    return TestClient(app)


@pytest.fixture
def client() -> TestClient:
    return _app(tagged=True)


@pytest.mark.parametrize("encoding", ["gzip", "identity"])
def test_the_same_answer_is_not_sent_twice(client, encoding: str) -> None:
    headers = {"accept-encoding": encoding}
    first = client.get("/api/rows", headers=headers)
    assert first.json() == {"rows": DATA["rows"]}
    assert first.headers["cache-control"] == "private, no-cache"
    again = client.get("/api/rows", headers=headers | {"if-none-match": first.headers["etag"]})
    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["etag"] == first.headers["etag"]
    assert "content-length" not in again.headers
    # The answer was built again: only sending it was skipped.
    assert len(DATA["calls"]) == 2


def test_a_changed_answer_is_sent_in_full(client) -> None:
    first = client.get("/api/rows")
    DATA["rows"] = ["new"]
    again = client.get("/api/rows", headers={"if-none-match": first.headers["etag"]})
    assert again.status_code == 200
    assert again.json() == {"rows": ["new"]}
    assert again.headers["etag"] != first.headers["etag"]


def test_one_of_several_known_tags_is_enough(client) -> None:
    tag = client.get("/api/rows").headers["etag"]
    assert client.get("/api/rows", headers={"if-none-match": f'"x", {tag}'}).status_code == 304


@pytest.mark.parametrize("path", ["/api/missing", "/api/stream", "/api/own-rules", "/page"])
def test_other_answers_are_passed_on_as_they_are(client, path: str) -> None:
    plain = _app(tagged=False).get(path)
    response = client.get(path)
    assert "etag" not in response.headers
    assert response.status_code == plain.status_code
    assert response.content == plain.content
    assert response.headers.get("cache-control") == plain.headers.get("cache-control")


def test_a_write_is_never_answered_with_304(client) -> None:
    tag = client.get("/api/rows").headers["etag"]
    assert client.post("/api/rows", headers={"if-none-match": tag}).status_code == 200


def test_the_viewer_uses_it(isolated_db: Any) -> None:
    viewer = TestClient(viewer_main_module.app)
    first = viewer.get("/api/live/accounts")
    assert first.status_code == 200
    again = viewer.get("/api/live/accounts", headers={"If-None-Match": first.headers["etag"]})
    assert (again.status_code, again.content) == (304, b"")
