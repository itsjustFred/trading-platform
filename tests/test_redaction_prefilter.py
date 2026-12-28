"""The quick check in front of the redaction patterns must never hide a secret.

``shared.logging.redact_text`` skips its patterns for a text that
``_may_hold_secret`` clears. These tests hold that check against the patterns
themselves, so a secret that a pattern would remove always reaches it.
"""

from __future__ import annotations

import random
import re
from typing import Any

import pytest

import shared.logging as log

_KEYS = (
    "access_token", "access-token", "accessToken", "api_key", "api-key", "apikey",
    "app_secret", "app-secret", "appSecret", "broker_login", "broker-login", "brokerlogin",
    "cookie", "credential", "dsn", "github_token", "githubtoken", "password", "passwd",
    "private_key", "privatekey", "refresh_token", "refreshtoken", "secret", "secret_key",
    "session", "session_id", "sessionid", "token", "webhook", "client_secret",
)  # fmt: skip
_QUERY_KEYS = (
    "access_token", "accessToken", "api_key", "apiKey", "apikey", "app_secret", "appSecret",
    "broker_login", "brokerLogin", "credential", "dsn", "key", "password", "refresh_token",
    "refreshToken", "secret", "secret_key", "secretKey", "session", "sessionId", "token",
)  # fmt: skip

#: At least one text per alternative of every pattern ``redact_text`` applies.
_SAMPLES: dict[str, tuple[str, ...]] = {
    "_SENSITIVE_VALUE_RE": tuple(
        key for key in _KEYS if key not in {"accessToken", "cookie", "dsn", "session"}
    ),
    "_SENSITIVE_QUERY_RE": tuple(f"https://host/path?{key}=abc" for key in _QUERY_KEYS),
    "_SENSITIVE_ASSIGNMENT_RE": tuple(f"{key}=abc" for key in _KEYS),
    "_SENSITIVE_QUOTED_ASSIGNMENT_RE": tuple(
        f"'{key}': 'a b'" for key in (*_KEYS, "authorization")
    ),
    "_AUTHORIZATION_RE": ("Authorization: Basic abc", "authorization=abc"),
    "_BEARER_TOKEN_RE": ("bearer abc.def",),
    "_PRIVATE_KEY_RE": ("-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
                        "-----BEGIN X-----abc-----END X-----"),
    "_WEBHOOK_URL_RE": ("https://discord.com/api/webhooks/12/abc",),
    "_TOKEN_VALUE_RES[0]": tuple(
        f"{prefix}{separator}abcdefghijklmnop"
        for prefix in ("sk", "pk", "ghp", "github_pat", "xoxb", "xoxa", "xoxp", "xoxr", "xoxs")
        for separator in "-_"
    ),
    "_TOKEN_VALUE_RES[1]": ("eyJhbGci.eyJzdWIi.c2ln",),
}  # fmt: skip


def _patterns() -> dict[str, re.Pattern[str]]:
    found: dict[str, re.Pattern[str]] = {}
    for name, value in vars(log).items():
        if isinstance(value, re.Pattern):
            found[name] = value
        elif isinstance(value, tuple) and value and isinstance(value[0], re.Pattern):
            found.update({f"{name}[{index}]": item for index, item in enumerate(value)})
    return found


def _without_quick_check(monkeypatch: pytest.MonkeyPatch, value: Any) -> tuple[str, Any]:
    with monkeypatch.context() as patch:
        patch.setattr(log, "_may_hold_secret", lambda _text: True)
        return log.redact_text(value), log.redact_value({"field": value, "list": [value]})


def test_every_pattern_has_samples_that_it_matches() -> None:
    patterns = _patterns()
    assert set(patterns) == set(_SAMPLES), "a new pattern needs samples here"
    for name, samples in _SAMPLES.items():
        for sample in samples:
            assert patterns[name].search(sample), (name, sample)


def test_a_text_that_a_pattern_matches_always_passes_the_quick_check() -> None:
    for samples in _SAMPLES.values():
        for sample in samples:
            for text in (sample, sample.upper(), sample.lower(), sample.title(), f"x {sample} y"):
                assert log._may_hold_secret(text), text


def test_every_key_word_of_the_pattern_has_a_sample() -> None:
    # The pattern is a list of words with optional separators and endings. A
    # new word without a sample would leave its piece of the check untested.
    words = re.split(r"\|", log._SENSITIVE_KEY_PATTERN.removeprefix("(?:").removesuffix(")"))
    assert len(words) >= 16
    for word in words:
        spelled = [key for key in _KEYS if re.fullmatch(f"(?i:{word})", key)]
        assert spelled, f"add a sample for {word!r}"
        assert all(log._may_hold_secret(key) for key in spelled)


def test_changed_samples_are_redacted_as_without_the_quick_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = random.Random(20261228)
    patterns = list(_patterns().values())
    samples = [sample for group in _SAMPLES.values() for sample in group]
    alphabet = " _-=:?&'\".,/\n" + "aekKsSxyYZ09" + "\u017f\u212a\u00e9"
    matched = cleared = 0
    for _ in range(12_000):
        chars = list(rng.choice(samples))
        for _ in range(rng.randint(0, 4)):
            position = rng.randrange(len(chars) + 1)
            if rng.random() < 0.5:
                chars.insert(position, rng.choice(alphabet))
            elif chars:
                chars[position : position + 1] = []
        text = "".join(char.swapcase() if rng.random() < 0.2 else char for char in chars)
        if any(pattern.search(text) for pattern in patterns):
            matched += 1
            assert log._may_hold_secret(text), repr(text)
        cleared += not log._may_hold_secret(text)
        expected = _without_quick_check(monkeypatch, text)
        assert (
            log.redact_text(text),
            log.redact_value({"field": text, "list": [text]}),
        ) == expected
    # Both sides of the check have to occur, or the comparison shows nothing.
    assert matched > 3_000
    assert cleared > 100


def test_letters_that_only_unicode_folding_equates_are_still_redacted() -> None:
    assert log.redact_text("pa\u017f\u017fword=hunter2") == "pa\u017f\u017fword=[Filtered]"
    assert log.redact_text("api_\u212aey=hunter2") == "api_\u212aey=[Filtered]"


def test_plain_values_do_not_run_the_patterns(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Unused:
        def search(self, text: str) -> None:
            raise AssertionError(f"pattern ran on {text!r}")

        def sub(self, _replacement: object, text: str) -> str:
            raise AssertionError(f"pattern ran on {text!r}")

    for name in {name.partition("[")[0] for name in _SAMPLES}:
        unused = _Unused()
        monkeypatch.setattr(log, name, (unused,) if name.endswith("_RES") else unused)
    payload = {
        "id": "a1b2",
        "created_at": "2026-12-28T06:50:00+00:00",
        "progress": {"percent": 40.0, "current": "Downloading EUR/USD 1m: 3 of 7"},
        "history": ["started", "2 files, 0 errors"],
    }
    assert log.redact_value(payload) == payload


def test_sensitive_keys_hide_plain_values_on_every_call() -> None:
    for _ in range(2):
        assert log.redact_value({"API Key": "c", 7: "a", "note": "d"}) == {
            "API Key": "[Filtered]",
            7: "a",
            "note": "d",
        }
