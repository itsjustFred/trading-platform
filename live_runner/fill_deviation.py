"""Page when a fill lands far from the price its signal expected (#304).

The expected price is the signal bar's close for a market order and the submitted
level for a resting entry. It only reports; the fill is already stored when it runs.
"""

from __future__ import annotations

import math
import os
from functools import lru_cache
from typing import Any

from shared.logging import get_logger
from shared.models import execution_price_is_usable

logger = get_logger("live-runner")

#: Deviation, in basis points of the expected price and in either direction, from
#: which a fill pages. ``0`` turns the alert off.
FILL_DEVIATION_BPS_ENV = "OPS_ALERT_FILL_DEVIATION_BPS"
DEFAULT_FILL_DEVIATION_BPS = 100.0

FILL_DEVIATION_ALERT = "fill_price_deviation"


@lru_cache(maxsize=8)
def _parse_threshold(raw: str) -> float:
    """Parse one setting; cached, so an unusable value is reported once, not per fill."""
    if not raw:
        return DEFAULT_FILL_DEVIATION_BPS
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0.0:
        return value
    logger.warning(
        "%s=%r is not a number of 0 or more; using the default of %s",
        FILL_DEVIATION_BPS_ENV,
        raw,
        DEFAULT_FILL_DEVIATION_BPS,
    )
    return DEFAULT_FILL_DEVIATION_BPS


def fill_deviation_threshold_bps() -> float:
    """The configured threshold; an unusable value falls back to the default."""
    return _parse_threshold(os.environ.get(FILL_DEVIATION_BPS_ENV, "").strip())


def report_fill_deviation(
    *,
    deployment_id: str,
    symbol: str,
    action: str,
    signal_id: str,
    expected_price: float | None,
    actual_price: float | None,
    price_verdict: str | None,
) -> None:
    """Log one alert-marked warning when the fill deviates by the threshold or more.

    Silent when either price is unknown. A broker-side close has no expected
    price of ours (its signal stores ``0.0``), so it never pages here.
    """
    threshold = fill_deviation_threshold_bps()
    if threshold <= 0.0 or not execution_price_is_usable(actual_price, price_verdict):
        return
    expected = float(expected_price or 0.0)
    if not math.isfinite(expected) or expected <= 0.0:
        return
    actual = float(actual_price or 0.0)
    direction = 1.0 if str(action or "").lower() == "buy" else -1.0
    adverse_bps = direction * (actual - expected) / expected * 10_000.0
    # The relative tolerance keeps a deviation of exactly the threshold on the paging side.
    if abs(adverse_bps) < threshold * (1.0 - 1e-9):
        return
    data: dict[str, Any] = {
        "alert": FILL_DEVIATION_ALERT,
        "deployment_id": deployment_id,
        "symbol": symbol,
        "action": action,
        "signal_id": signal_id,
        "expected_price": expected,
        "actual_price": actual,
        "adverse_bps": adverse_bps,
        "threshold_bps": threshold,
    }
    logger.warning(
        "Fill of %s %s at %s is %.1f bps %s than the expected %s",
        action,
        symbol,
        actual,
        abs(adverse_bps),
        "worse" if adverse_bps > 0 else "better",
        expected,
        extra={"data": data},
    )
