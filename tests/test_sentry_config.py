from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from shared import sentry as sentry_module
from shared.sentry import SentryConfig, SentryConfigError
from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_sentry_config_disables_without_dsn() -> None:
    config = SentryConfig.from_env({})

    assert config.enabled is False
    assert config.dsn == ""


def test_sentry_config_requires_dsn_when_enabled() -> None:
    with pytest.raises(SentryConfigError, match="SENTRY_DSN"):
        SentryConfig.from_env({"SENTRY_ENABLED": "true"})


def test_sentry_config_validates_sample_rates() -> None:
    with pytest.raises(SentryConfigError, match="SENTRY_SAMPLE_RATE"):
        SentryConfig.from_env(
            {
                "SENTRY_DSN": "https://public@example.com/1",
                "SENTRY_SAMPLE_RATE": "1.5",
            }
        )


def test_sentry_config_reads_enterprise_defaults() -> None:
    config = SentryConfig.from_env(
        {
            "SENTRY_DSN": "https://public@example.com/1",
            "SENTRY_ENVIRONMENT": "production",
            "SENTRY_TRACES_SAMPLE_RATE": "0.25",
            "SENTRY_PROFILES_SAMPLE_RATE": "0.05",
        }
    )

    assert config.enabled is True
    assert config.environment == "production"
    assert config.sample_rate == 1.0
    assert config.traces_sample_rate == 0.25
    assert config.profiles_sample_rate == 0.05
    assert config.send_default_pii is False
    assert config.enable_logs is True


def test_before_send_redacts_sensitive_payloads() -> None:
    event = {
        "request": {
            "headers": {
                "Authorization": "Bearer secret",
                "User-Agent": "pytest",
            }
        },
        "extra": {
            "api_key": "secret",
            "nested": [{"refresh-token": "secret"}, {"safe": "value"}],
            "message": (
                "Authorization: Bearer abc.def?token=leak "
                "https://example.test/callback?api_key=secret&safe=yes"
            ),
        },
    }

    redacted = sentry_module._before_send(event, {})  # noqa: SLF001

    assert redacted is not None
    assert redacted["request"]["headers"]["Authorization"] == "[Filtered]"
    assert redacted["request"]["headers"]["User-Agent"] == "pytest"
    assert redacted["extra"]["api_key"] == "[Filtered]"
    assert redacted["extra"]["nested"][0]["refresh-token"] == "[Filtered]"
    assert redacted["extra"]["nested"][1]["safe"] == "value"
    assert "Bearer [Filtered]" in redacted["extra"]["message"]
    assert "api_key=[Filtered]" in redacted["extra"]["message"]
    assert "safe=yes" in redacted["extra"]["message"]
    assert "secret" not in redacted["extra"]["message"]


def test_initialize_sentry_passes_validated_options(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    def fake_init(**kwargs: object) -> None:
        calls.update(kwargs)

    monkeypatch.setattr(sentry_module.sentry_sdk, "init", fake_init)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_tag", lambda *args, **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_context", lambda *args, **kwargs: None)
    sentry_module._reset_for_tests()  # noqa: SLF001

    config = SentryConfig.from_env(
        {
            "SENTRY_DSN": "https://public@example.com/1",
            "SENTRY_ENVIRONMENT": "production",
            "SENTRY_ENABLE_LOGS": "true",
            "SENTRY_SEND_DEFAULT_PII": "false",
            "SENTRY_TRACES_SAMPLE_RATE": "0.1",
        }
    )

    assert sentry_module.initialize_sentry("tests", config=config) is True
    assert calls["dsn"] == "https://public@example.com/1"
    assert calls["environment"] == "production"
    assert calls["enable_logs"] is True
    assert calls["send_default_pii"] is False
    assert calls["traces_sample_rate"] == 0.1
    assert callable(calls["before_send"])


# Runs in a child process: a real init installs process-wide hooks (logging, excepthook,
# threading, stdlib) that nothing undoes, so it must not happen in the pytest process.
_REAL_SDK_INIT = """
import functools
import json
import logging
import sys

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

from shared import sentry as sentry_module

events = []


class RecordingTransport(sentry_sdk.transport.Transport):
    def capture_envelope(self, envelope):
        event = envelope.get_event()
        if event is not None:
            events.append(event)


# The only change to the SDK: where envelopes go. Every option still reaches the real init.
sentry_sdk.init = functools.partial(sentry_sdk.init, transport=RecordingTransport)

service = sys.argv[1]
integrations = {
    "live-runner": None,
    "viewer": [StarletteIntegration(), FastApiIntegration()],
}[service]
config = sentry_module.SentryConfig.from_env(
    {"SENTRY_DSN": "https://public@example.invalid/1", "SENTRY_RELEASE": "test"}
)
active = sentry_module.initialize_sentry(service, integrations=integrations, config=config)
logging.getLogger("real-sdk-test").error("boom", extra={"broker_login": "hunter2"})
print(json.dumps({"active": active, "events": events}, default=str))
"""


@pytest.mark.parametrize("service", ["live-runner", "viewer"])
def test_the_real_sdk_accepts_every_option_initialize_sentry_passes(service: str) -> None:
    """The SDK raises ``TypeError: Unknown option`` for an option it does not know.

    That stops the process that is starting, and a test with a stand-in for
    ``sentry_sdk.init`` cannot see it: sentry-sdk 3 removed three of the options (#709).
    The logged error proves that the resulting client is live, tagged and redacting.
    """
    result = subprocess.run(
        [sys.executable, "-c", _REAL_SDK_INIT, service],
        cwd=REPO_ROOT,
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr[-3000:]
    report = json.loads(result.stdout.splitlines()[-1])
    assert report["active"] is True
    (event,) = report["events"]
    assert event["logentry"]["message"] == "boom"
    assert event["tags"]["service"] == service
    # A key the SDK's own scrubber does not know, so only our ``before_send`` can filter it.
    assert event["extra"]["broker_login"] == "[Filtered]"
    assert "hunter2" not in result.stdout


def test_initialize_sentry_initializes_the_sdk_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``initialize_runtime`` is called by both ``main`` and ``run_daemon`` in
    one process, so a second call must return early without touching
    ``sentry_sdk.init`` again."""
    init_calls: list[dict[str, object]] = []

    monkeypatch.setattr(
        sentry_module.sentry_sdk, "init", lambda **kwargs: init_calls.append(kwargs)
    )
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_tag", lambda *args, **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_context", lambda *args, **kwargs: None)
    sentry_module._reset_for_tests()  # noqa: SLF001

    config = SentryConfig.from_env({"SENTRY_DSN": "https://public@example.com/1"})

    assert sentry_module.initialize_sentry("tests", config=config) is True
    assert sentry_module.initialize_sentry("tests", config=config) is True
    assert len(init_calls) == 1


def test_initialize_sentry_returns_false_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The disabled path must report ``False`` so a caller can tell Sentry is
    not active; a ``True`` here would claim coverage that does not exist."""
    monkeypatch.setattr(sentry_module.sentry_sdk, "init", lambda **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_tag", lambda *args, **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_context", lambda *args, **kwargs: None)
    sentry_module._reset_for_tests()  # noqa: SLF001

    config = SentryConfig.from_env({})
    assert config.enabled is False
    assert sentry_module.initialize_sentry("tests", config=config) is False

    # Later tests in this file rely on _INITIALIZED staying True (the flush
    # tests never initialize themselves), so restore the state this reset
    # cleared.
    sentry_module._reset_for_tests()  # noqa: SLF001
    enabled = SentryConfig.from_env({"SENTRY_DSN": "https://public@example.com/1"})
    assert sentry_module.initialize_sentry("tests", config=enabled) is True


def test_capture_exception_uses_scoped_context(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    class Scope:
        def set_tag(self, key: str, value: object) -> None:
            calls[f"tag:{key}"] = value

        def set_context(self, key: str, value: object) -> None:
            calls[f"context:{key}"] = value

    class ScopeManager:
        def __enter__(self) -> Scope:
            calls["entered"] = True
            return Scope()

        def __exit__(self, *args: object) -> None:
            calls["exited"] = True

    monkeypatch.setattr(sentry_module.sentry_sdk, "new_scope", lambda: ScopeManager())
    monkeypatch.setattr(sentry_module.sentry_sdk, "capture_exception", lambda exc: "event-id")

    event_id = sentry_module.capture_exception(
        RuntimeError("boom"),
        service_name="scheduler",
        context={"task_id": "abc"},
    )

    assert event_id == "event-id"
    assert calls["entered"] is True
    assert calls["exited"] is True
    assert calls["tag:service"] == "scheduler"
    assert calls["context:error_context"] == {"task_id": "abc"}


def test_capture_message_uses_scoped_context(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    class Scope:
        def set_tag(self, key: str, value: object) -> None:
            calls[f"tag:{key}"] = value

        def set_context(self, key: str, value: object) -> None:
            calls[f"context:{key}"] = value

    class ScopeManager:
        def __enter__(self) -> Scope:
            calls["entered"] = True
            return Scope()

        def __exit__(self, *args: object) -> None:
            calls["exited"] = True

    seen: dict[str, object] = {}

    def _capture_message(message, level="error"):
        seen["message"] = message
        seen["level"] = level
        return "event-id"

    monkeypatch.setattr(sentry_module.sentry_sdk, "new_scope", lambda: ScopeManager())
    monkeypatch.setattr(sentry_module.sentry_sdk, "capture_message", _capture_message)

    event_id = sentry_module.capture_message(
        "a state an operator has to act on",
        service_name="live-runner",
        context={"component": "live_trailing_stops"},
    )

    assert event_id == "event-id"
    assert seen == {
        "message": "a state an operator has to act on",
        "level": "error",
    }
    assert calls["entered"] is True
    assert calls["exited"] is True
    assert calls["tag:service"] == "live-runner"
    assert calls["context:error_context"] == {"component": "live_trailing_stops"}


@pytest.mark.filterwarnings("error::DeprecationWarning:shared.sentry")
@pytest.mark.parametrize("kind", ["exception", "message"])
def test_the_real_sdk_sends_the_service_and_context_with_one_event_only(kind: str) -> None:
    """Without a stand-in for the SDK: ``push_scope`` is gone in sentry-sdk 3 (#709)."""
    import sentry_sdk

    events: list[dict] = []

    class Transport(sentry_sdk.transport.Transport):
        def capture_envelope(self, envelope) -> None:
            events.append(envelope.get_event())

    client = sentry_sdk.Client(
        dsn="https://public@example.invalid/1",
        transport=Transport,
        default_integrations=False,
    )
    with sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        details = {"service_name": "live-runner", "context": {"task_id": "abc"}}
        if kind == "exception":
            event_id = sentry_module.capture_exception(RuntimeError("boom"), **details)
        else:
            event_id = sentry_module.capture_message("boom", **details)
        sentry_sdk.capture_message("unrelated")

    first, second = events
    assert first["event_id"] == event_id
    assert first["tags"]["service"] == "live-runner"
    assert first["contexts"]["error_context"] == {"task_id": "abc"}
    assert "service" not in second.get("tags", {})
    assert "error_context" not in second.get("contexts", {})


def test_flush_sentry_flushes_the_initialized_sdk_within_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shutdown path's flush reaches the SDK, and it is bounded.

    ``live_runner/daemon.py`` leaves through ``os._exit``, which runs no atexit
    hook: without this call every event a shutdown emitted (a drain timeout, an
    exit path that gave up) stays in the queue. The bound is what lets the
    daemon count the flush inside its exit window - a flush is a network wait,
    and the shutdown has a budget.
    """
    monkeypatch.setattr(sentry_module, "_INITIALIZED", True)
    flushed: list[float] = []

    def _flush(*, timeout: float) -> None:
        flushed.append(timeout)

    monkeypatch.setattr(sentry_module.sentry_sdk, "flush", _flush)

    assert sentry_module.flush_sentry(2.0) is True
    assert flushed == [2.0]


def test_flush_sentry_is_a_noop_when_the_sdk_was_never_initialized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing to flush, and nothing to wait for, without an initialized SDK."""

    calls: list[float] = []
    monkeypatch.setattr(
        sentry_module.sentry_sdk, "flush", lambda *, timeout: calls.append(timeout)
    )
    sentry_module._reset_for_tests()  # noqa: SLF001

    assert sentry_module.flush_sentry(2.0) is False
    # A removed early-return would still return False (the flush error is
    # caught), so the call itself must be asserted absent.
    assert calls == []


def test_flush_sentry_reports_a_failing_flush_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flush that fails must not take the exit code down with it.

    The caller is on its way out of the process; losing the events in the queue
    is strictly better than losing the exit code that says a broker outcome was
    left unknown.
    """

    def _boom(timeout: float) -> None:
        raise OSError("the SDK is wedged")

    monkeypatch.setattr(sentry_module.sentry_sdk, "flush", _boom)
    monkeypatch.setattr(sentry_module, "_INITIALIZED", True)

    assert sentry_module.flush_sentry(2.0) is False


# ─── its own strict boolean parser, deliberately not the live env parser ───


@pytest.mark.parametrize(
    "value,expected",
    [
        ("1", True),
        ("true", True),
        ("TRUE", True),
        (" yes ", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        (" off ", False),
    ],
)
def test_sentry_reads_the_boolean_tokens_it_accepts(value, expected) -> None:
    config = SentryConfig.from_env(
        {"SENTRY_DSN": "https://public@example.com/1", "SENTRY_DEBUG": value}
    )

    assert config.debug is expected


@pytest.mark.parametrize("value", ["", "ture", "maybe", "2"])
def test_sentry_rejects_an_unrecognized_boolean_value(value) -> None:
    with pytest.raises(SentryConfigError, match="SENTRY_DEBUG must be a boolean value"):
        SentryConfig.from_env(
            {"SENTRY_DSN": "https://public@example.com/1", "SENTRY_DEBUG": value}
        )


@pytest.mark.parametrize("value", ["y", "n"])
def test_sentry_rejects_the_short_tokens_the_live_env_parsers_accept(value) -> None:
    """``shared.sentry._parse_bool`` is NOT ``shared.booleans.parse_bool_env`` (G08).

    Its token set is narrower, it answers ``SentryConfigError`` rather than a
    bare ``ValueError``, and a missing value with no default is a configuration
    error rather than a caller default. Pinned here so a later merge attempt
    starts from the current behaviour.
    """

    with pytest.raises(SentryConfigError, match="SENTRY_DEBUG must be a boolean value"):
        sentry_module._parse_bool(value, name="SENTRY_DEBUG", default=False)  # noqa: SLF001


def test_sentry_requires_a_boolean_value_when_no_default_is_given() -> None:
    with pytest.raises(SentryConfigError, match="SENTRY_ENABLED is required"):
        sentry_module._parse_bool(None, name="SENTRY_ENABLED")  # noqa: SLF001
