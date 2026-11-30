from __future__ import annotations

import pytest

from shared import sentry as sentry_module
from shared.sentry import SentryConfig, SentryConfigError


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


def test_initialize_sentry_warns_once_when_disabled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A disabled Sentry config must not be silent: the first skipped init
    warns on stderr once per process; repeat calls stay quiet."""
    sentry_module._reset_for_tests()  # noqa: SLF001
    monkeypatch.setattr(sentry_module.sentry_sdk, "init", lambda **kwargs: None)
    config = SentryConfig.from_env({})
    assert config.enabled is False

    assert sentry_module.initialize_sentry("tests", config=config) is False
    assert sentry_module.initialize_sentry("tests", config=config) is False
    assert capsys.readouterr().err.count("sentry: disabled") == 1

    # Same ordering contract as the sibling test: leave _INITIALIZED True.
    sentry_module._reset_for_tests()  # noqa: SLF001
    enabled = SentryConfig.from_env({"SENTRY_DSN": "https://public@example.com/1"})
    assert sentry_module.initialize_sentry("tests", config=enabled) is True


def test_initialize_sentry_warns_once_on_service_name_mismatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second ``initialize_sentry`` under a different service name returns
    False (the SDK keeps the first service's tags) and warns once on stderr;
    a third mismatch stays quiet."""
    monkeypatch.setattr(sentry_module.sentry_sdk, "init", lambda **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_tag", lambda *args, **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_context", lambda *args, **kwargs: None)
    sentry_module._reset_for_tests()  # noqa: SLF001

    enabled = SentryConfig.from_env({"SENTRY_DSN": "https://public@example.com/1"})
    assert sentry_module.initialize_sentry("svc-a", config=enabled) is True
    assert sentry_module.initialize_sentry("svc-b", config=enabled) is False
    assert sentry_module.initialize_sentry("svc-c", config=enabled) is False

    err = capsys.readouterr().err
    assert err.count("already initialized") == 1
    assert "svc-a" in err

    sentry_module._reset_for_tests()  # noqa: SLF001
    assert sentry_module.initialize_sentry("tests", config=enabled) is True


def test_reset_for_tests_clears_the_mismatch_warned_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``_reset_for_tests`` must clear ``_MISMATCH_WARNED`` too, or one
    test's mismatch warning would silence every later test's."""
    monkeypatch.setattr(sentry_module.sentry_sdk, "init", lambda **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_tag", lambda *args, **kwargs: None)
    monkeypatch.setattr(sentry_module.sentry_sdk, "set_context", lambda *args, **kwargs: None)
    sentry_module._reset_for_tests()  # noqa: SLF001

    enabled = SentryConfig.from_env({"SENTRY_DSN": "https://public@example.com/1"})
    assert sentry_module.initialize_sentry("svc-a", config=enabled) is True
    assert sentry_module.initialize_sentry("svc-b", config=enabled) is False
    assert capsys.readouterr().err.count("already initialized") == 1

    sentry_module._reset_for_tests()  # noqa: SLF001
    assert sentry_module.initialize_sentry("svc-c", config=enabled) is True
    assert sentry_module.initialize_sentry("svc-d", config=enabled) is False
    assert capsys.readouterr().err.count("already initialized") == 1

    sentry_module._reset_for_tests()  # noqa: SLF001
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

    monkeypatch.setattr(sentry_module.sentry_sdk, "push_scope", lambda: ScopeManager())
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
    """``shared.sentry._parse_bool`` is NOT ``credential_env.parse_bool_env`` (G08).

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
