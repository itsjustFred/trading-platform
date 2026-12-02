"""Per-broker fact registry (improvement-run proposal G06).

Each broker's static facts - supported trailing modes and timeframes, flip
capability, the demo-flag env name, the credential env keys and the adapter
factory - live in exactly one module under ``live_runner/brokers/``. Every
other module asks the registry instead of hard-coding ``broker == "..."``
branches that encode a fact.

Lookups are exact: callers normalize broker names the way their own contract
already does (``shared.trailing`` strips and lowercases; the daemon's adapter
dispatch matches ``LiveAccountConfig.broker`` verbatim, so ``" Alpaca "`` is
still an unknown broker there).

Importing this package must stay side-effect free (G28): the broker modules
import adapters lazily inside their factories, never at module level.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from live_runner.base_adapter import BaseLiveAdapter
    from shared.models import LiveAccountConfig

#: Builds the live adapter for one account. ``env_values`` is the credential
#: mapping (an explicitly passed mapping wins over ``os.environ``); the
#: returned adapter is constructed but never connected. ``None`` means the
#: account's credentials are missing or the adapter could not be built - the
#: factory logs the reason itself.
AdapterFactory = Callable[..., "BaseLiveAdapter | None"]


@dataclass(frozen=True)
class BrokerSpec:
    """The facts one broker declares; the registry is the single source."""

    #: ``LiveAccountConfig.broker`` value, lowercase.
    name: str
    #: Operator-facing display name ("Alpaca", "cTrader").
    label: str
    #: Trailing modes the live path executes on this broker.
    trailing_modes: frozenset[str]
    #: Signal timeframes live trailing can run on this broker.
    trailing_timeframes: frozenset[str]
    #: Whether the broker supports the removed ``supertrend_flip`` workflow.
    #: The mode was removed for every broker (maintainer decision 2026-11-26),
    #: so every spec is ``False``; the field stays so a future flip-capable
    #: broker has one obvious place to say so.
    flip_capable: bool
    #: Env var that resolves this broker's demo/paper flag, if it has one.
    demo_env_name: str | None
    #: Env keys that carry this broker's credentials (the demo flag is
    #: ``demo_env_name``, not repeated here).
    credential_env_keys: tuple[str, ...]
    #: ``LivePreflightAccountResult`` field holding the demo flag this broker
    #: resolved ("paper" for Alpaca, "demo" for cTrader).
    preflight_demo_field: str
    #: Whether ``live_runner.market_data_stream`` can stream quotes for it.
    supports_market_data_stream: bool
    #: Builds the broker's adapter for the daemon, or ``None`` when the
    #: account cannot be served.
    adapter_factory: AdapterFactory | None


def _build_brokers() -> dict[str, BrokerSpec]:
    # Imported here, not at module level, so ``live_runner.brokers.alpaca`` /
    # ``ctrader`` can import ``BrokerSpec`` from this package without a cycle.
    from live_runner.brokers import alpaca, ctrader

    return {spec.name: spec for spec in (alpaca.SPEC, ctrader.SPEC)}


BROKERS: dict[str, BrokerSpec] = _build_brokers()

#: Every broker name the registry knows, for "is this a real broker" checks.
KNOWN_BROKER_NAMES: frozenset[str] = frozenset(BROKERS)


def find_broker_spec(name: object) -> BrokerSpec | None:
    """Exact-match lookup; ``None`` for an unknown (or non-string) broker."""
    if not isinstance(name, str):
        return None
    return BROKERS.get(name)


def get_broker_spec(name: str) -> BrokerSpec:
    """Return the spec for ``name``; raises ``ValueError`` on an unknown broker."""
    spec = find_broker_spec(name)
    if spec is None:
        known = ", ".join(sorted(BROKERS))
        raise ValueError(f"Unknown broker {name!r} (known brokers: {known})")
    return spec
