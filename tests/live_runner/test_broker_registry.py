"""Characterization pins for the per-broker facts (improvement-run G06).

Before the broker facts move into ``live_runner/brokers/`` these tests pin
today's behaviour through today's public entry points: the per-broker
trailing-timeframe table, the demo-flag env resolution for each broker, and
the credential env keys each resolver reads. They must pass unchanged before
and after the move - a failure after the refactor means a fact changed.

Already pinned elsewhere and not duplicated here:

- per-broker trailing *modes* and the fail-closed lookups:
  ``tests/test_trailing_modes.py``
- adapter construction per broker (class, paper/demo routing, missing
  credentials): ``tests/live_runner/test_daemon_adapter_factory_routing.py``
- strict boolean parsing parity across every ``CTRADER_DEMO`` /
  ``ALPACA_PAPER`` reader: ``tests/live_runner/test_bool_env_parity.py``
- the removed ``supertrend_flip`` mode refusal:
  ``tests/test_trailing_modes.py``
"""

from __future__ import annotations

import pytest

from live_runner import daemon, preflight
from live_runner.alpaca_adapter import resolve_alpaca_credentials
from shared.trailing import (
    LIVE_TRAILING_TIMEFRAMES_BY_BROKER,
    live_trailing_timeframes,
)

_ALPACA_TRAILING_TIMEFRAMES = frozenset({"1m", "5m", "15m", "30m", "1h"})

_CTRADER_CREDENTIALS = {
    "CTRADER_APP_ID": "app-id",
    "CTRADER_APP_SECRET": "app-secret",
    "CTRADER_ACCESS_TOKEN": "access-token",
    "CTRADER_REFRESH_TOKEN": "refresh-token",
}


# --------------------------------------------------------------------------- #
# Supported trailing timeframes, per broker
# --------------------------------------------------------------------------- #


def test_trailing_timeframe_table_is_the_per_broker_fact() -> None:
    assert LIVE_TRAILING_TIMEFRAMES_BY_BROKER == {
        "alpaca": _ALPACA_TRAILING_TIMEFRAMES,
    }


@pytest.mark.parametrize("broker", ["alpaca", " Alpaca ", "ALPACA"])
def test_alpaca_trails_on_the_utc_aligned_intraday_timeframes(broker: str) -> None:
    # 1d is excluded on purpose: Alpaca stamps equity daily bars at New-York
    # midnight, so a daily trail would run a session late versus replay.
    assert live_trailing_timeframes(broker) == _ALPACA_TRAILING_TIMEFRAMES


@pytest.mark.parametrize("broker", ["ctrader", "unknown", "", None])
def test_brokers_without_a_timeframe_entry_trail_on_nothing(broker: object) -> None:
    assert live_trailing_timeframes(broker) == frozenset()


# --------------------------------------------------------------------------- #
# Demo-flag env names and credential env keys
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "resolver",
    [daemon._resolve_ctrader_credentials, preflight._resolve_ctrader_credentials],
)
def test_ctrader_demo_flag_defaults_to_demo_and_reads_CTRADER_DEMO(
    resolver,
) -> None:
    credentials = resolver(dict(_CTRADER_CREDENTIALS))
    assert credentials is not None
    assert credentials[-1] is True

    live = resolver({**_CTRADER_CREDENTIALS, "CTRADER_DEMO": "false"})
    assert live is not None
    assert live[-1] is False


def test_ctrader_credentials_require_app_id_secret_and_access_token() -> None:
    for missing in ("CTRADER_APP_ID", "CTRADER_APP_SECRET", "CTRADER_ACCESS_TOKEN"):
        env = {key: value for key, value in _CTRADER_CREDENTIALS.items() if key != missing}
        assert daemon._resolve_ctrader_credentials(env) is None
        assert preflight._resolve_ctrader_credentials(env) is None


def test_ctrader_demo_flag_rejects_an_unparseable_value() -> None:
    env = {**_CTRADER_CREDENTIALS, "CTRADER_DEMO": "maybe"}
    with pytest.raises(ValueError, match="Invalid boolean value for CTRADER_DEMO"):
        daemon._resolve_ctrader_credentials(env)
    with pytest.raises(ValueError, match="Invalid boolean value for CTRADER_DEMO"):
        preflight._resolve_ctrader_credentials(env)


def test_alpaca_paper_flag_defaults_to_paper_and_reads_ALPACA_PAPER() -> None:
    credentials = resolve_alpaca_credentials(
        env={"ALPACA_API_KEY": "key", "ALPACA_SECRET_KEY": "secret"}
    )
    assert credentials == ("key", "secret", True)

    live = resolve_alpaca_credentials(
        env={
            "ALPACA_API_KEY": "key",
            "ALPACA_SECRET_KEY": "secret",
            "ALPACA_PAPER": "false",
        }
    )
    assert live == ("key", "secret", False)


def test_alpaca_credentials_require_both_key_and_secret() -> None:
    assert (
        resolve_alpaca_credentials(env={"ALPACA_API_KEY": "key"}) is None
    )
    assert (
        resolve_alpaca_credentials(env={"ALPACA_SECRET_KEY": "secret"}) is None
    )
