"""Answer a repeated API read with an empty 304 when the browser already has the same answer.

The pages ask for the same lists again and again: every few seconds while they are open, and on
every visit. Each answer is still built from the current data; only sending it is skipped when
it is byte for byte what the browser holds.
"""

from __future__ import annotations

import hashlib

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class UnchangedAnswerMiddleware:
    """Has to sit inside the compression, so that an unchanged answer is not compressed either."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "GET"
            or not scope["path"].startswith("/api/")
        ):
            await self.app(scope, receive, send)
            return
        known = Headers(scope=scope).get("if-none-match", "")
        start: Message | None = None

        async def _send(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start" and _is_plain_json(message):
                # Held back: whether it is a 304 depends on the body.
                start = message
                return
            if start is None:
                await send(message)
                return
            held, start = start, None
            # A body that comes in parts is a stream: pass it on as it is.
            if not message.get("more_body", False):
                message = _tagged(held, message, known)
            await send(held)
            await send(message)

        await self.app(scope, receive, _send)


def _is_plain_json(start: Message) -> bool:
    headers = Headers(raw=start["headers"])
    return (
        start["status"] == 200
        and headers.get("content-type", "").startswith("application/json")
        and "etag" not in headers
        and "cache-control" not in headers
    )


def _tagged(start: Message, body: Message, known: str) -> Message:
    """Add the tag of ``body`` to ``start``; the empty 304 body when it is in ``known``."""
    # Weak: the compression around this changes the bytes, not the content.
    etag = f'W/"{hashlib.blake2b(body.get("body", b""), digest_size=16).hexdigest()}"'
    headers = MutableHeaders(raw=start["headers"])
    headers["ETag"] = etag
    # Kept by this browser only, and never used without asking first.
    headers["Cache-Control"] = "private, no-cache"
    if etag not in {tag.strip() for tag in known.split(",")}:
        return body
    start["status"] = 304
    del headers["content-length"]
    del headers["content-type"]
    return {"type": "http.response.body", "body": b"", "more_body": False}
