"""Static per-broker facts (improvement-run G06).

One frozen ``BrokerFacts`` per broker, keyed by the ``LiveAccountConfig.broker``
value. This module is pure data - every field is a ``str``, ``frozenset`` or
``Literal`` - so it stays a leaf of the ``shared`` layer: ``shared.trailing``
builds its per-broker tables from it at module load, ``live_runner`` reads it
freely, and nothing here imports ``live_runner``.

Trailing-mode values are string literals (``"none"`` / ``"percent"``) rather
than ``shared.trailing`` constants so this module cannot form an import cycle
with ``shared.trailing``; ``tests/live_runner/test_broker_registry.py`` pins
every mode set as a subset of ``KNOWN_TRAILING_MODES``.

The adapter factories that consume these facts live in ``live_runner/brokers/``;
a test there asserts the two registries are keyed by the same broker names.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

#: Which ``LivePreflightAccountResult`` field holds the demo flag a broker
#: resolved (Alpaca fills ``paper``, cTrader fills ``demo``).
PreflightDemoField = Literal["paper", "demo"]


@dataclass(frozen=True)
class BrokerFacts:
    """The static facts one broker declares; the registry is the single source."""

    #: ``LiveAccountConfig.broker`` value, lowercase.
    name: str
    #: Trailing modes the live path executes on this broker.
    trailing_modes: frozenset[str]
    #: Signal timeframes live trailing can run on this broker.
    trailing_timeframes: frozenset[str]
    #: Env var carrying this broker's demo/paper flag (``None``: no flag).
    demo_env_name: str | None
    #: Env keys carrying this broker's credentials (the demo flag is
    #: ``demo_env_name``, not repeated here).
    credential_env_keys: frozenset[str]
    #: ``LivePreflightAccountResult`` field holding the resolved demo flag.
    preflight_demo_field: PreflightDemoField
    #: Whether ``live_runner.market_data_stream`` can stream quotes for it.
    supports_market_data_stream: bool
    #: Whether a ledger ``filled_qty`` unit is NOT one account-currency unit per
    #: 1.0 price move, so realized money needs each fill's ``pip_value`` (#784).
    fills_need_pip_value: bool
    #: Whether an account can hold several positions in one symbol (hedging), so
    #: a fill closes its own deployment's position and not the account's net (#799).
    accounts_can_hedge: bool


BROKER_FACTS: dict[str, BrokerFacts] = {
    "alpaca": BrokerFacts(
        name="alpaca",
        # ``percent`` is trailed by ``live_runner/trailing_stops.py``, which
        # replaces the protective stop order in place (#167).
        trailing_modes=frozenset({"none", "percent"}),
        # UTC-aligned intraday bars only: ``1d`` is excluded because Alpaca
        # stamps equity daily bars at New-York midnight (05:00Z/04:00Z), so a
        # daily trail would run a session late versus replay; ``4h``/``1w``
        # are not served by its market-data adapter at all.
        trailing_timeframes=frozenset({"1m", "5m", "15m", "30m", "1h"}),
        demo_env_name="ALPACA_PAPER",
        credential_env_keys=frozenset(
            {
                "ALPACA_API_KEY",
                "ALPACA_SECRET_KEY",
                "ALPACA_ENDPOINT",
                "ALPACA_ACCOUNT_ID",
                "ALPACA_BROKER_LOGIN",
                "ALPACA_ACCOUNT_NUMBER",
            }
        ),
        preflight_demo_field="paper",
        supports_market_data_stream=True,
        # Shares/coins in a USD account.
        fills_need_pip_value=False,
        accounts_can_hedge=False,
    ),
    "ctrader": BrokerFacts(
        name="ctrader",
        # No trailable mode remains: ``supertrend_flip`` was removed and
        # ``percent`` stays unsupported because the adapter declares no
        # ``supports_stop_amendment`` capability.
        trailing_modes=frozenset({"none"}),
        trailing_timeframes=frozenset(),
        demo_env_name="CTRADER_DEMO",
        credential_env_keys=frozenset(
            {
                "CTRADER_APP_ID",
                "CTRADER_APP_SECRET",
                "CTRADER_ACCESS_TOKEN",
                "CTRADER_REFRESH_TOKEN",
            }
        ),
        preflight_demo_field="demo",
        supports_market_data_stream=False,
        # 0.01-lot steps, quoted in any currency.
        fills_need_pip_value=True,
        accounts_can_hedge=True,
    ),
}

#: Every broker name the registry knows, for "is this a real broker" checks.
KNOWN_BROKER_NAMES: frozenset[str] = frozenset(BROKER_FACTS)


def find_broker_facts(name: object) -> BrokerFacts | None:
    """Exact-match lookup; ``None`` for an unknown (or non-string) broker."""
    if not isinstance(name, str):
        return None
    return BROKER_FACTS.get(name)


def get_broker_facts(name: str) -> BrokerFacts:
    """Return the facts for ``name``; raises ``ValueError`` on an unknown broker."""
    facts = find_broker_facts(name)
    if facts is None:
        known = ", ".join(sorted(BROKER_FACTS))
        raise ValueError(f"Unknown broker {name!r} (known brokers: {known})")
    return facts
