"""Answers about a stored backtest, kept while the stored rows are the same.

A finished backtest does not change, but every visit of its page loaded all of its rows and
computed the same figures again. An answer is kept with the revision of the rows it was made
from (``shared/backtest_store.py::load_backtest_revision``), and the revision is read on every
request, so a rename, a new save or a delete is seen at once.
"""

from __future__ import annotations

import gzip
import hashlib
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from fastapi import Request, Response
from pydantic import TypeAdapter

from shared import backtest_store
from shared.db import core as db_core

#: Compressed bytes kept in memory over all backtests; the least recently used go first.
MAX_KEPT_BYTES = 64 * 1024 * 1024
#: Backtests whose intermediate values :func:`keep_for_stored_backtest` holds.
MAX_KEPT_VALUES = 64


@dataclass(frozen=True)
class _Answer:
    revision: str | None
    etag: str
    compressed: bytes


_ANSWERS: OrderedDict[tuple[str, str, object], _Answer] = OrderedDict()
_ANSWERS_LOCK = threading.Lock()
_VALUES: OrderedDict[tuple[str, str, object], tuple[str, Any]] = OrderedDict()


@lru_cache(maxsize=16)
def _adapter(model: Any) -> TypeAdapter[Any]:
    return TypeAdapter(model)


def _keep(key: tuple[str, str, object], answer: _Answer) -> None:
    with _ANSWERS_LOCK:
        _ANSWERS[key] = answer
        _ANSWERS.move_to_end(key)
        size = sum(len(kept.compressed) for kept in _ANSWERS.values())
        while size > MAX_KEPT_BYTES:
            _, dropped = _ANSWERS.popitem(last=False)
            size -= len(dropped.compressed)


def _answer(backtest_id: str, name: object, model: Any, build: Callable[[], Any]) -> _Answer:
    # Read before the rows: a save in between leaves an answer whose revision is already old,
    # so the next request builds it again.
    revision = backtest_store.load_backtest_revision(backtest_id)
    key = (str(db_core.get_engine().url), backtest_id, name)
    with _ANSWERS_LOCK:
        kept = None if name is None else _ANSWERS.get(key)
        if kept is not None and revision is not None and kept.revision == revision:
            _ANSWERS.move_to_end(key)
            return kept
    adapter = _adapter(model)
    # What FastAPI does with a returned object: validate, then serialize by the same adapter.
    body = adapter.dump_json(adapter.validate_python(build()), by_alias=True)
    etag = f'W/"{hashlib.sha256(body).hexdigest()[:32]}"'
    answer = _Answer(revision, etag, gzip.compress(body, 6, mtime=0))
    # Without a stored row the answer came from a JSON file, whose changes nobody tracks here.
    if revision is not None and name is not None:
        _keep(key, answer)
    return answer


def keep_for_stored_backtest[T](backtest_id: str, name: object, build: Callable[[], T]) -> T:
    """``build()``, reused while the stored backtest is the same. Callers must not change it."""
    revision = backtest_store.load_backtest_revision(backtest_id)
    if revision is None:
        return build()
    key = (str(db_core.get_engine().url), backtest_id, name)
    with _ANSWERS_LOCK:
        kept = _VALUES.get(key)
        if kept is not None and kept[0] == revision:
            _VALUES.move_to_end(key)
            return kept[1]
    value = build()
    with _ANSWERS_LOCK:
        _VALUES[key] = (revision, value)
        _VALUES.move_to_end(key)
        while len(_VALUES) > MAX_KEPT_VALUES:
            _VALUES.popitem(last=False)
    return value


def answer_for_stored_backtest(
    request: Request, backtest_id: str, name: object, model: Any, build: Callable[[], Any]
) -> Response:
    """``build()`` as JSON of the type ``model``, or an empty 304 when the browser has it.

    ``name`` tells the answers of one backtest apart and has to hold every parameter that
    ``build`` uses, and the state of anything it reads besides the stored backtest; with
    ``None`` the answer is not kept. Reads the store, so
    it belongs in a worker thread.
    """
    answer = _answer(backtest_id, name, model, build)
    headers = {"ETag": answer.etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    known = [tag.strip() for tag in request.headers.get("if-none-match", "").split(",")]
    if answer.etag in known:
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", ""):
        headers["Content-Encoding"] = "gzip"
        return Response(answer.compressed, media_type="application/json", headers=headers)
    body = gzip.decompress(answer.compressed)
    return Response(body, media_type="application/json", headers=headers)
