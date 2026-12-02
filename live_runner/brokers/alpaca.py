"""Alpaca broker facts and adapter construction (registry entry G06).

The env names below are the single definition of which variables carry this
broker's credentials and demo flag; ``alpaca_adapter``, the daemon, preflight
and account discovery read them from here. Per-account ``ACC{n}`` blocks are
the same base names with an ``_ACC{n}`` suffix (``ALPACA_API_KEY_ACC1`` ...),
assembled by ``live_runner.alpaca_adapter``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from live_runner.brokers import BrokerSpec
from shared.logging import get_logger
from shared.trailing import TRAILING_MODE_NONE, TRAILING_MODE_PERCENT

if TYPE_CHECKING:
    from live_runner.base_adapter import BaseLiveAdapter
    from shared.models import LiveAccountConfig

logger = get_logger("live-runner")

API_KEY_ENV = "ALPACA_API_KEY"
SECRET_KEY_ENV = "ALPACA_SECRET_KEY"
PAPER_ENV = "ALPACA_PAPER"
ENDPOINT_ENV = "ALPACA_ENDPOINT"
ACCOUNT_ID_ENV = "ALPACA_ACCOUNT_ID"
BROKER_LOGIN_ENV = "ALPACA_BROKER_LOGIN"
ACCOUNT_NUMBER_ENV = "ALPACA_ACCOUNT_NUMBER"

#: Matches one per-account ``ACC{n}`` credential block key
#: (``ALPACA_API_KEY_ACC1`` ...); the ``index`` group is the block number.
ACCOUNT_BLOCK_RE = re.compile(rf"^{API_KEY_ENV}_ACC(?P<index>\d+)$")

#: Signal timeframes live trailing can run on Alpaca: UTC-aligned intraday
#: bars only. ``1d`` is excluded because Alpaca stamps equity daily bars at
#: New-York midnight (05:00Z/04:00Z), so a daily trail would run a session
#: late versus replay; ``4h``/``1w`` are not served by its market-data adapter.
TRAILING_TIMEFRAMES = frozenset({"1m", "5m", "15m", "30m", "1h"})


def build_adapter(
    account: LiveAccountConfig,
    *,
    env_values: Mapping[str, str],
    accounts_env_path: Path | str | None = None,
) -> BaseLiveAdapter | None:
    """Build the Alpaca adapter for ``account``; ``None`` when unservable."""
    from live_runner.alpaca_adapter import (
        AlpacaLiveAdapter,
        resolve_alpaca_credentials,
    )

    credentials = resolve_alpaca_credentials(
        account_id=account.id,
        broker_login=account.broker_login,
        env=env_values,
    )
    if credentials is None:
        logger.warning(
            "Missing Alpaca credentials for account",
            extra={"data": {"account_id": account.id}},
        )
        return None
    api_key, secret_key, paper = credentials
    try:
        return AlpacaLiveAdapter(
            api_key=api_key,
            secret_key=secret_key,
            paper=paper,
            account_id=account.id,
        )
    except Exception as exc:  # except-kind: money-decision
        logger.warning(
            "Could not initialize alpaca adapter",
            extra={"data": {"account_id": account.id, "error": str(exc)}},
        )
        return None


SPEC = BrokerSpec(
    name="alpaca",
    label="Alpaca",
    trailing_modes=frozenset({TRAILING_MODE_NONE, TRAILING_MODE_PERCENT}),
    trailing_timeframes=TRAILING_TIMEFRAMES,
    flip_capable=False,
    demo_env_name=PAPER_ENV,
    credential_env_keys=(API_KEY_ENV, SECRET_KEY_ENV),
    preflight_demo_field="paper",
    supports_market_data_stream=True,
    adapter_factory=build_adapter,
)
