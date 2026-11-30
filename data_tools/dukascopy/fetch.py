"""Fetch Dukascopy daily m1 candle .bi5 files (BID and ASK) into a raw cache.

Ported from the out-of-repo ``fetch_bi5.py``. Layout::

    <raw_dir>/<SYM>/<SIDE>/<YYYY>/<MM>/<DD>.bi5   (MM 1-based)

A 0-byte file means Dukascopy returned an empty body / 404 (no data that
day). The cache is *not* final within the fetch window: every day in
``[start, end)`` is re-downloaded on each run, so a day that was empty or
partially published earlier is overwritten with whatever Dukascopy serves
now. Empty responses get one confirmation retry before being cached, so a
transient empty body is not mistaken for a closed market.
"""

from __future__ import annotations

import asyncio
import lzma
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

URL = "https://datafeed.dukascopy.com/datafeed/{sym}/{y}/{m0:02d}/{d:02d}/{side}_candles_min_1.bi5"
SIDES = ("BID", "ASK")

#: Seconds to wait before the single confirmation retry of an empty response.
EMPTY_CONFIRM_DELAY = 3.0


def _day_path(raw: Path, sym: str, side: str, day: date) -> Path:
    return raw / sym / side / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}.bi5"


def jobs(raw: Path, start: date, end: date, syms: list[str]):
    """Yield ``(url, out_path)`` for every ``sym/side/day`` in ``[start, end)``.

    Every file in the window is refetched: the window is bounded by the
    caller (the last published day onward, or the explicit ``--start`` /
    ``--full`` range), so re-downloading it is cheap and guarantees late-
    published bars and recovered empty days are picked up.
    """
    for sym in syms:
        for side in SIDES:
            day = start
            while day < end:
                out = _day_path(raw, sym, side, day)
                yield (
                    URL.format(sym=sym, y=day.year, m0=day.month - 1, d=day.day, side=side),
                    out,
                )
                day += timedelta(days=1)


class FetchStats:
    def __init__(self) -> None:
        self.ok = 0
        self.empty = 0
        self.retries = 0
        self.failed: list[str] = []

    @property
    def done(self) -> int:
        return self.ok + self.empty


async def _get_body(session, url: str) -> bytes:
    """GET ``url``; returns the raw body (b"" for 404/empty), validating lzma."""
    async with session.get(url, timeout=_client_timeout()) as r:
        body = await r.read()
        if r.status == 404:
            return b""
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}")
        if not body:
            return b""
        if body.lstrip()[:1] == b"<":
            raise RuntimeError("HTML body")
        lzma.decompress(body)  # validate
        return body


def _store_body(body: bytes, out: Path, st: FetchStats) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_bytes(body)
    os.replace(tmp, out)
    if body:
        st.ok += 1
    else:
        st.empty += 1


async def _fetch_one(session, url: str, out: Path, st: FetchStats) -> None:
    delay = 2.0
    for attempt in range(12):
        try:
            body = await _get_body(session, url)
            if not body:
                # An empty body may be a closed market *or* a transient miss:
                # confirm once before caching the day as empty.
                await asyncio.sleep(EMPTY_CONFIRM_DELAY)
                body = await _get_body(session, url)
            _store_body(body, out, st)
            return
        except Exception:
            # Retry everything, give up loudly via st.failed.
            st.retries += 1
            if attempt >= 11:
                st.failed.append(url)
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)


def _client_timeout():
    import aiohttp

    return aiohttp.ClientTimeout(total=60)


async def _fetch_all(
    todo: list[tuple[str, Path]], concurrency: int, st: FetchStats
) -> None:
    import aiohttp

    q: asyncio.Queue = asyncio.Queue()
    for j in todo:
        q.put_nowait(j)

    async def worker(session):
        while True:
            try:
                url, out = q.get_nowait()
            except asyncio.QueueEmpty:
                return
            await _fetch_one(session, url, out, st)

    conn = aiohttp.TCPConnector(limit=concurrency)
    async with aiohttp.ClientSession(
        connector=conn, headers={"User-Agent": "Mozilla/5.0"}
    ) as session:
        await asyncio.gather(*(worker(session) for _ in range(concurrency)))


def fetch_bi5_range(
    raw_dir: Path,
    symbols: list[str],
    start: date,
    end: date,
    *,
    concurrency: int = 8,
) -> FetchStats:
    """Fetch every daily ``{BID,ASK}_candles_min_1.bi5`` for the range.

    ``end`` is exclusive. Every file in the window is (re)downloaded — the
    cache is a scratch area, not a record of what was once true. Returns
    stats; ``st.failed`` lists URLs that never succeeded — callers must
    treat a non-empty list as an incomplete fetch.
    """
    todo = list(jobs(raw_dir, start, end, symbols))
    st = FetchStats()
    if todo:
        asyncio.run(_fetch_all(todo, max(1, concurrency), st))
    return st


# ─── Hourly tick files ──────────────────────────────────────────────────────
#
# Tick data is served one file per hour per instrument (both offer sides in
# each record), so the cache layout differs from the daily candle tree::
#
#     <raw_dir>/<SYM>/ticks/<YYYY>/<MM>/<DD>/<HH>.bi5   (MM 1-based)
#
TICK_URL = (
    "https://datafeed.dukascopy.com/datafeed/{sym}/{y}/{m0:02d}/{d:02d}"
    "/{hh:02d}h_ticks.bi5"
)


def _tick_path(raw: Path, sym: str, hour) -> Path:
    return (
        raw
        / sym
        / "ticks"
        / f"{hour.year:04d}"
        / f"{hour.month:02d}"
        / f"{hour.day:02d}"
        / f"{hour.hour:02d}.bi5"
    )


def tick_jobs(raw: Path, start: date, end: date, syms: list[str]):
    """Yield ``(url, out_path)`` for every ``sym/hour`` in ``[start, end)``.

    ``start``/``end`` are dates; the window covers every hour of every day in
    it. Like the candle fetch, every file in the window is refetched.
    """
    day = start
    while day < end:
        hour = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        day_end = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)
        while hour < day_end:
            for sym in syms:
                yield (
                    TICK_URL.format(
                        sym=sym,
                        y=hour.year,
                        m0=hour.month - 1,
                        d=hour.day,
                        hh=hour.hour,
                    ),
                    _tick_path(raw, sym, hour),
                )
            hour += timedelta(hours=1)
        day += timedelta(days=1)


def fetch_tick_range(
    raw_dir: Path,
    symbols: list[str],
    start: date,
    end: date,
    *,
    concurrency: int = 8,
) -> FetchStats:
    """Fetch every hourly ``{HH}h_ticks.bi5`` for the range.

    ``end`` is exclusive (dates). Same contract as :func:`fetch_bi5_range`:
    every file in the window is (re)downloaded and ``st.failed`` lists URLs
    that never succeeded.
    """
    todo = list(tick_jobs(raw_dir, start, end, symbols))
    st = FetchStats()
    if todo:
        asyncio.run(_fetch_all(todo, max(1, concurrency), st))
    return st
