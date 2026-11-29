"""Public live-account statistics interface.

This module is the viewer's seam for realised PnL and commission attribution.
"""

from __future__ import annotations

from typing import Any

from shared.database import load_live_account_stats_inputs
from viewer import main as _viewer_main

LIVE_POSITION_FLAT_THRESHOLD = _viewer_main.LIVE_POSITION_FLAT_THRESHOLD


def calculate_realized_live_pnl(rows: list[dict[str, Any]]) -> tuple[float, int, int]:
    return _viewer_main._calculate_realized_live_pnl(rows)


def closed_round_trip_commission(rows: list[dict[str, Any]]) -> float | None:
    return _viewer_main._closed_round_trip_commission(rows)


def live_account_stats_payload(account_id: str) -> dict[str, Any]:
    balances, execution_rows = load_live_account_stats_inputs(account_id)
    return _viewer_main._live_account_stats_payload_from_inputs(
        account_id, balances, execution_rows
    )


__all__ = [
    "LIVE_POSITION_FLAT_THRESHOLD",
    "calculate_realized_live_pnl",
    "closed_round_trip_commission",
    "live_account_stats_payload",
]
