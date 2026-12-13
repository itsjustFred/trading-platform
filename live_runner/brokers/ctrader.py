"""cTrader adapter construction and env names (registry entry G06).

The static facts live in ``shared.broker_facts.BROKER_FACTS["ctrader"]``; the
env names below are the live-runner spelling of the same facts and are pinned
to it by ``tests/live_runner/test_broker_registry.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from live_runner.account_routing import ctrader_account_identifier
from live_runner.accounts_env import (
    DEFAULT_ACCOUNTS_ENV,
    resolve_path,
)
from shared.booleans import parse_bool_env
from shared.logging import get_logger

if TYPE_CHECKING:
    from live_runner.base_adapter import BaseLiveAdapter
    from shared.models import LiveAccountConfig

logger = get_logger("live-runner")

APP_ID_ENV = "CTRADER_APP_ID"
APP_SECRET_ENV = "CTRADER_APP_SECRET"
ACCESS_TOKEN_ENV = "CTRADER_ACCESS_TOKEN"
REFRESH_TOKEN_ENV = "CTRADER_REFRESH_TOKEN"
DEMO_ENV = "CTRADER_DEMO"


def resolve_credentials(
    env_values: Mapping[str, str],
) -> tuple[str, str, str, str, bool] | None:
    """Resolve the cTrader credential tuple, or ``None`` when incomplete.

    This is the daemon's variant: the raw ``CTRADER_DEMO`` value is stripped
    before the strict boolean parse, so a rejected value reports the stripped
    text. Preflight keeps its own resolver whose error quotes the raw value -
    the two differ only in that edge case and both are pinned by
    ``tests/live_runner/test_bool_env_parity.py``.
    """
    app_id = str(env_values.get(APP_ID_ENV, "")).strip()
    app_secret = str(env_values.get(APP_SECRET_ENV, "")).strip()
    access_token = str(env_values.get(ACCESS_TOKEN_ENV, "")).strip()
    refresh_token = str(env_values.get(REFRESH_TOKEN_ENV, "")).strip()
    if not app_id or not app_secret or not access_token:
        return None
    raw_demo_value = env_values.get(DEMO_ENV)
    demo_value = raw_demo_value.strip() if isinstance(raw_demo_value, str) else None
    demo = parse_bool_env(DEMO_ENV, demo_value, default=True)
    return app_id, app_secret, access_token, refresh_token, demo


def build_adapter(
    account: LiveAccountConfig,
    *,
    env_values: Mapping[str, str],
    accounts_env_path: Path | str | None = None,
) -> BaseLiveAdapter | None:
    """Build the cTrader adapter for ``account``; ``None`` when unservable."""
    from live_runner.ctrader_adapter import CTraderLiveAdapter

    credentials = resolve_credentials(env_values)
    if credentials is None:
        logger.warning(
            "Missing cTrader credentials for account",
            extra={"data": {"account_id": account.id}},
        )
        return None
    app_id, app_secret, access_token, refresh_token, demo = credentials
    account_identifier = ctrader_account_identifier(account)
    try:
        return CTraderLiveAdapter(
            app_id=app_id,
            app_secret=app_secret,
            access_token=access_token,
            refresh_token=refresh_token,
            account_id=account_identifier,
            demo=demo,
            account_config_id=account.id,
            accounts_env_path=resolve_path(
                accounts_env_path or None, default=DEFAULT_ACCOUNTS_ENV
            ),
            connect_max_attempts=1,
        )
    except Exception as exc:  # except-kind: money-decision
        logger.warning(
            "Could not initialize ctrader adapter",
            extra={"data": {"account_id": account.id, "error": str(exc)}},
        )
        return None
