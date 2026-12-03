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
from live_runner.brokers import BROKERS, get_broker_spec
from live_runner.brokers import alpaca as brokers_alpaca
from live_runner.brokers import ctrader as brokers_ctrader
from shared.broker_facts import BROKER_FACTS, find_broker_facts, get_broker_facts
from shared.trailing import (
    KNOWN_TRAILING_MODES,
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


# --------------------------------------------------------------------------- #
# Registry consistency: facts in shared, factories in live_runner, same names
# --------------------------------------------------------------------------- #


def test_the_two_registries_are_keyed_by_the_same_broker_names() -> None:
    """``BROKER_FACTS`` (shared) and ``BROKERS`` (adapter factories) must cover
    exactly the same brokers: a broker with facts but no factory would build
    no adapter, and one with a factory but no facts would fail every gate."""
    assert set(BROKER_FACTS) == set(BROKERS) == {"alpaca", "ctrader"}


def test_every_fact_mode_is_a_known_trailing_mode() -> None:
    """``broker_facts`` spells modes as literals to avoid an import cycle with
    ``shared.trailing``; this test is what keeps the literals honest."""
    for name, facts in BROKER_FACTS.items():
        assert facts.trailing_modes <= KNOWN_TRAILING_MODES, name
        assert facts.name == name


def test_the_live_runner_env_names_match_the_recorded_facts() -> None:
    """The ``*_ENV`` constants the adapters and preflight read must be the same
    strings the facts registry records, or the registry would document env
    names nothing reads."""
    alpaca = BROKER_FACTS["alpaca"]
    assert alpaca.demo_env_name == brokers_alpaca.PAPER_ENV
    assert alpaca.credential_env_keys == frozenset(
        {
            brokers_alpaca.API_KEY_ENV,
            brokers_alpaca.SECRET_KEY_ENV,
            brokers_alpaca.ENDPOINT_ENV,
            brokers_alpaca.ACCOUNT_ID_ENV,
            brokers_alpaca.BROKER_LOGIN_ENV,
            brokers_alpaca.ACCOUNT_NUMBER_ENV,
        }
    )

    ctrader = BROKER_FACTS["ctrader"]
    assert ctrader.demo_env_name == brokers_ctrader.DEMO_ENV
    assert ctrader.credential_env_keys == frozenset(
        {
            brokers_ctrader.APP_ID_ENV,
            brokers_ctrader.APP_SECRET_ENV,
            brokers_ctrader.ACCESS_TOKEN_ENV,
            brokers_ctrader.REFRESH_TOKEN_ENV,
        }
    )


def test_registry_lookups_are_exact_match() -> None:
    # Callers normalize (strip/lower) before lookup; the registry itself is
    # exact, so an unnormalized name is an unknown broker.
    assert find_broker_facts(" Alpaca ") is None
    assert find_broker_facts("") is None
    assert find_broker_facts(None) is None
    assert get_broker_facts("alpaca") is BROKER_FACTS["alpaca"]
    with pytest.raises(ValueError, match="Unknown broker"):
        get_broker_facts("mt5")
    with pytest.raises(ValueError, match="Unknown broker"):
        get_broker_spec("mt5")
    assert get_broker_spec("ctrader") is BROKERS["ctrader"]
