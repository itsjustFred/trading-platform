"""Alpaca adapter construction and env names (registry entry G06).

The static facts live in ``shared.broker_facts.BROKER_FACTS["alpaca"]``; the
env names below are the live-runner spelling of the same facts and are pinned
to it by ``tests/live_runner/test_broker_registry.py``. Per-account ``ACC{n}``
blocks are the same base names with an ``_ACC{n}`` suffix
(``ALPACA_API_KEY_ACC1`` ...), assembled by ``live_runner.alpaca_adapter``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from shared.logging import get_logger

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


def build_adapter(
    account: LiveAccountConfig,
    *,
    env_values: Mapping[str, str],
    accounts_env_path: Path | str | None = None,
) -> BaseLiveAdapter | None:
    """Build the Alpaca adapter for ``account``; ``None`` when unservable."""
    # Part of the AdapterFactory signature; Alpaca persists no tokens to the
    # accounts-env file, so the path is accepted and discarded.
    del accounts_env_path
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
