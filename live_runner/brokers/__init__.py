"""Per-broker adapter factories (registry entry G06).

The static facts - trailing modes and timeframes, demo-flag and credential
env names, the preflight demo field, the market-data-stream flag - live in
``shared.broker_facts.BROKER_FACTS``. This package keeps only what must stay
in ``live_runner``: the code that builds each broker's live adapter.
``BROKERS`` is keyed by the same broker names as ``BROKER_FACTS``; a test in
``tests/live_runner/test_broker_registry.py`` asserts the key sets are equal
so a broker can never gain facts without an adapter entry or vice versa.

Lookups are exact: callers normalize broker names the way their own contract
already does (``shared.trailing`` strips and lowercases; the daemon's adapter
dispatch matches ``LiveAccountConfig.broker`` verbatim, so ``" Alpaca "`` is
still an unknown broker there).

Importing this package must stay side-effect free (G28): the broker modules
import adapters lazily inside their factories, never at module level.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from live_runner.base_adapter import BaseLiveAdapter
    from shared.models import LiveAccountConfig


class AdapterFactory(Protocol):
    """Builds the live adapter for one account, or ``None`` when unservable.

    ``env_values`` is the credential mapping (an explicitly passed mapping
    wins over ``os.environ``); the returned adapter is constructed but never
    connected. ``None`` means the account's credentials are missing or the
    adapter could not be built - the factory logs the reason itself.
    """

    def __call__(
        self,
        account: "LiveAccountConfig",
        *,
        env_values: Mapping[str, str],
        accounts_env_path: Path | str | None = None,
    ) -> "BaseLiveAdapter | None": ...


def _build_brokers() -> dict[str, AdapterFactory]:
    # Imported here, not at module level, so ``live_runner.brokers.alpaca`` /
    # ``ctrader`` can share this package without a cycle.
    from live_runner.brokers import alpaca, ctrader

    return {
        "alpaca": alpaca.build_adapter,
        "ctrader": ctrader.build_adapter,
    }


#: Adapter factories keyed by ``LiveAccountConfig.broker`` - the same names as
#: ``shared.broker_facts.BROKER_FACTS``.
BROKERS: dict[str, AdapterFactory] = _build_brokers()


def find_broker_spec(name: object) -> AdapterFactory | None:
    """Exact-match lookup; ``None`` for an unknown (or non-string) broker."""
    if not isinstance(name, str):
        return None
    return BROKERS.get(name)


def get_broker_spec(name: str) -> AdapterFactory:
    """Return the adapter factory for ``name``; raises on an unknown broker."""
    factory = find_broker_spec(name)
    if factory is None:
        known = ", ".join(sorted(BROKERS))
        raise ValueError(f"Unknown broker {name!r} (known brokers: {known})")
    return factory
