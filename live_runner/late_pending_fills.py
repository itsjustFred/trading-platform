"""Alert at daemon start on pending entries that filled after their expiry (#580).

An Alpaca pending entry rests good-till-cancelled and only the running daemon
enforces ``pending_entry_expiry_time``, so an order can still fill after it while
the daemon is down. This check reports such a fill once. It never cancels,
closes or places an order.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from live_runner.ledger.store import (
    get_live_reconciled_entry_fill,
    stamp_live_pending_entry_late_fill_alerted,
)
from live_runner.pending_entries import (
    PENDING_ENTRY_EXPIRY_BARS_KEY,
    PENDING_ENTRY_EXPIRY_TIME_KEY,
    PENDING_ENTRY_LATE_FILL_ALERTED_AT_KEY,
    is_pending_entry_signal,
    pending_entry_spec,
)
from shared.alerts import FINDINGS_DIGEST_KEY
from shared.logging import get_logger

logger = get_logger("live-runner")

LATE_FILL_ALERT = "pending_entry_filled_after_expiry"
FILL_TIME_UNKNOWN_ALERT = "pending_entry_fill_time_unknown"
CHECK_FAILED_ALERT = "late_pending_fill_check_failed"


async def report_late_pending_fill(
    signal_id: str,
    *,
    fill_unbooked: bool,
    filled_at: datetime | None,
    updated_at: datetime | None,
    position_note: str,
) -> None:
    """Alert once when this signal's pending entry filled after its expiry.

    ``filled_at`` is the broker's fill time and ``updated_at`` the order's last
    change, which no fill can be later than. ``fill_unbooked`` says that the
    ledger still lacks part of the broker's filled quantity. Never raises: a
    failure is logged with an alert marker and the next daemon start checks again.
    """
    try:
        await _report(
            signal_id,
            fill_unbooked=fill_unbooked,
            filled_at=filled_at,
            updated_at=updated_at,
            position_note=position_note,
        )
    except Exception as exc:  # except-kind: loop-survival - report only, retried next start
        logger.warning(
            "Could not check whether a pending entry filled after its expiry; "
            "the next daemon start checks again",
            extra={
                "data": {
                    "alert": CHECK_FAILED_ALERT,
                    "signal_id": signal_id,
                    "error": repr(exc),
                }
            },
        )


async def _report(
    signal_id: str,
    *,
    fill_unbooked: bool,
    filled_at: datetime | None,
    updated_at: datetime | None,
    position_note: str,
) -> None:
    entry = await asyncio.to_thread(get_live_reconciled_entry_fill, signal_id)
    if entry is None or not is_pending_entry_signal(entry.metadata):
        return
    if PENDING_ENTRY_LATE_FILL_ALERTED_AT_KEY in entry.metadata:
        return
    if (
        entry.metadata.get(PENDING_ENTRY_EXPIRY_TIME_KEY) is None
        and entry.metadata.get(PENDING_ENTRY_EXPIRY_BARS_KEY) is None
    ):
        return
    # A fill the stream booked happened while the daemon was running. Only one
    # that reconciliation booked, or could not book, happened while it was not.
    if not fill_unbooked and entry.last_reconciled_fill_at is None:
        return

    try:
        spec = pending_entry_spec(entry.metadata)
    except ValueError:
        spec = None
    # A row from before the absolute expiry was stored has only a bar count.
    expiry = spec.expiry_time if spec is not None else None
    if expiry is not None:
        booked_at = entry.last_reconciled_fill_at
        if not fill_unbooked and booked_at is not None and booked_at < expiry:
            return
        # ``updated_at`` can prove a fill on time, never late: it also moves on
        # changes that are not fills.
        latest_possible = filled_at if filled_at is not None else updated_at
        if latest_possible is not None and latest_possible < expiry:
            return

    late = expiry is not None and filled_at is not None
    data: dict[str, Any] = {
        "alert": LATE_FILL_ALERT if late else FILL_TIME_UNKNOWN_ALERT,
        "deployment_id": entry.deployment_id,
        "symbol": entry.symbol,
        "signal_id": signal_id,
        "expiry": _text(expiry),
        "filled_at": _text(filled_at),
        "order_updated_at": _text(updated_at),
        # One alert per order: the ops sink drops a repeated key.
        FINDINGS_DIGEST_KEY: signal_id,
    }
    logger.warning(
        "Pending entry %s while the daemon was not connected. Deployment %s, %s, "
        "expiry: %s, fill time: %s. This check closed and cancelled nothing. %s",
        "filled after its expiry"
        if late
        else "filled, and it is unknown whether that was after its expiry,",
        entry.deployment_id,
        entry.symbol,
        _text(expiry),
        _text(filled_at),
        position_note,
        extra={"data": data},
    )
    # Alert first: a crash in between repeats the alert instead of losing it.
    if not await asyncio.to_thread(
        stamp_live_pending_entry_late_fill_alerted, signal_id, datetime.now(timezone.utc)
    ):
        raise RuntimeError("the signal row is gone; the alert could not be marked as sent")


def _text(moment: datetime | None) -> str:
    return moment.isoformat() if moment is not None else "unknown"
