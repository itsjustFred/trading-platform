"""Characterization tests for the accounts-env rules (S15).

These pin the behaviour that existed before the logic moved into
``live_runner.accounts_env``: path resolution precedence, ``.accounts.env``
loading and ``${VAR}`` expansion, and secret redaction. They were written
against the pre-move import surface and now exercise the new module directly;
the assertions are unchanged, which is what makes the move a pure refactor.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from live_runner import accounts_env, preflight
from live_runner.accounts_env import (
    DEFAULT_ACCOUNTS_ENV,
    LookupRecorder,
    load,
    mtime,
    overlay,
    read_file,
    redact,
    redaction_values,
    resolve_env_value,
    resolve_path,
)
from shared.booleans import parse_bool_env


def _write_env(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


# ─── path resolution ─────────────────────────────────────────────────────────


def test_default_accounts_env_is_the_project_file_name() -> None:
    """One constant, resolved at call time; the session sandbox renames only
    the directory, so the file name is the stable part of the contract."""
    assert DEFAULT_ACCOUNTS_ENV.name == ".accounts.env"
    assert DEFAULT_ACCOUNTS_ENV.is_absolute()


def test_resolve_path_uses_a_named_path_verbatim(tmp_path: Path) -> None:
    named = tmp_path / "named.accounts.env"
    default = tmp_path / "default.accounts.env"

    assert resolve_path(named, default=default) == named
    assert resolve_path(str(named), default=default) == named


def test_resolve_path_falls_back_to_the_callers_default(tmp_path: Path) -> None:
    default = tmp_path / "default.accounts.env"

    assert resolve_path(None, default=default) == default
    assert resolve_path(default=default) == default


def test_resolve_path_requires_a_default(tmp_path: Path) -> None:
    """``default`` is a required keyword: an optional module-default fallback
    would let a caller silently resolve the project file instead of its own
    configured one."""
    with pytest.raises(TypeError):
        resolve_path()


def test_resolve_path_has_no_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``TP_ACCOUNTS_ENV`` is deliberately not honoured: an env var read by only
    some readers gave components different views of the accounts file."""
    default = tmp_path / "default.accounts.env"
    monkeypatch.setenv("TP_ACCOUNTS_ENV", str(tmp_path / "stale.accounts.env"))

    assert resolve_path(default=default) == default


# ─── loading and ${VAR} expansion ────────────────────────────────────────────


def test_load_file_wins_over_environ(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\nB=\n")

    values = load(env_file, environ={"A": "env-value", "C": "env-only"})

    assert values["A"] == "file-value"
    # A present-but-empty file value stays defined by the file.
    assert values["B"] == ""
    assert values["C"] == "env-only"


def test_load_missing_file_is_environ_only(tmp_path: Path) -> None:
    values = load(tmp_path / "does-not-exist.env", environ={"A": "env-only"})

    assert values == {"A": "env-only"}


def test_load_strips_values(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A = spaced \n")

    assert load(env_file, environ={})["A"] == "spaced"


def test_read_file_strips_quoted_file_values(tmp_path: Path) -> None:
    """A quoted value keeps its inner whitespace through the dotenv parse;
    ``read_file`` strips it like every other reader expects."""
    env_file = _write_env(tmp_path / ".accounts.env", 'A=" spaced "\n')

    assert read_file(env_file)["A"] == "spaced"


def test_overlay_strips_environ_values() -> None:
    assert overlay({"A": "file"}, environ={"B": " env-value "})["B"] == "env-value"


def test_resolve_env_value_strips_result() -> None:
    assert resolve_env_value({"KEY": "  value  "}, "KEY") == "value"


def test_load_expands_dollar_brace_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``${VAR}`` inside the file resolves against earlier file keys and the
    process environment; an unknown reference expands to empty."""
    monkeypatch.setenv("FROM_ENV", "env-value")
    env_file = _write_env(
        tmp_path / ".accounts.env",
        "A=hello\n"
        "B=${A}-world\n"
        "C=${FROM_ENV}\n"
        "D=${NOT_DEFINED_ANYWHERE}\n"
        "E=$A-not-expanded\n",
    )

    values = load(env_file, environ={})

    assert values["B"] == "hello-world"
    assert values["C"] == "env-value"
    assert values["D"] == ""
    # ``$VAR`` without braces is not a reference for the file loader.
    assert values["E"] == "$A-not-expanded"


def test_load_does_not_expand_environ_values(tmp_path: Path) -> None:
    """The overlay copies process-env values verbatim (stripped); interpolation
    is a property of the file parse, not of the overlay."""
    env_file = _write_env(tmp_path / ".accounts.env", "A=file\n")

    values = load(env_file, environ={"B": "${A}-literal"})

    assert values["B"] == "${A}-literal"


def test_read_file_is_the_file_only_view(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\n")

    file_values = read_file(env_file)
    overlaid = overlay(file_values, {"A": "env-value", "B": "env-only"})

    assert file_values == {"A": "file-value"}
    assert overlaid == {"A": "file-value", "B": "env-only"}


def test_read_file_unreadable_warns_and_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\n")
    warnings: list[str] = []

    def _raise_oserror(_path: object) -> dict[str, str]:
        raise PermissionError(13, "Permission denied")

    def _capture_warning(message: str, extra: dict | None = None) -> None:
        warnings.append(message)

    monkeypatch.setattr(accounts_env, "dotenv_values", _raise_oserror)
    monkeypatch.setattr(accounts_env.logger, "warning", _capture_warning)

    assert read_file(env_file) == {}
    assert any("Could not read accounts env file" in message for message in warnings)


def test_read_file_strict_propagates_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\n")

    def _raise_oserror(_path: object) -> dict[str, str]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(accounts_env, "dotenv_values", _raise_oserror)

    with pytest.raises(PermissionError):
        read_file(env_file, strict=True)


def test_mtime_missing_file_returns_none(tmp_path: Path) -> None:
    assert mtime(tmp_path / "nope.env") is None


def test_mtime_tracks_writes(tmp_path: Path) -> None:
    import time

    env_file = _write_env(tmp_path / ".accounts.env", "A=1\n")
    before = mtime(env_file)
    assert before is not None

    time.sleep(0.01)
    _write_env(env_file, "A=2\n")

    assert mtime(env_file) != before


def test_mtime_is_nanosecond_resolution(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=1\n")

    assert mtime(env_file) == env_file.stat().st_mtime_ns


def test_resolve_env_value_file_first_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "env-value")

    assert resolve_env_value({"SOME_KEY": "file-value"}, "SOME_KEY") == "file-value"
    # Present-but-empty stays empty: it must not fall through to the environment.
    assert resolve_env_value({"SOME_KEY": ""}, "SOME_KEY") == ""
    assert resolve_env_value({}, "SOME_KEY") == "env-value"
    assert resolve_env_value(None, "SOME_KEY", default="fallback") == "env-value"
    monkeypatch.delenv("SOME_KEY")
    assert resolve_env_value({}, "SOME_KEY", default="fallback") == "fallback"


# ─── preflight views and redaction ───────────────────────────────────────────


def test_accounts_env_views_split_file_and_expansion(tmp_path: Path) -> None:
    """The credentials view is file-only; the expansion view adds the process
    environment for keys the file does not define."""
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\n")

    file_values, expansion_env = preflight._accounts_env_views(env_file)  # noqa: SLF001

    assert file_values == {"A": "file-value"}
    assert expansion_env["A"] == "file-value"


def test_accounts_env_views_expansion_env_fills_from_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENV_ONLY_KEY", "env-value")
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\n")

    file_values, expansion_env = preflight._accounts_env_views(env_file)  # noqa: SLF001

    assert "ENV_ONLY_KEY" not in file_values
    assert expansion_env["ENV_ONLY_KEY"] == "env-value"


def test_redact_rewrites_values_back_to_references() -> None:
    values = {"SECRET_KEY": "s3cr3t-value"}

    message = redact("token s3cr3t-value rejected", values)

    assert message == "token ${SECRET_KEY} rejected"


def test_redact_matches_repr_form_and_longest_first() -> None:
    values = {
        "SHORT": "abc",
        "LONG": "abcdef-secret",
    }

    message = redact("got 'abcdef-secret' and \"abc\"", values)

    # The longer value is rewritten whole; the shorter one cannot cut it short.
    assert message == "got '${LONG}' and \"${SHORT}\""


def test_redact_ignores_values_shorter_than_three_chars() -> None:
    values = {"TINY": "ab"}

    assert redact("ab ab", values) == "ab ab"


def test_redact_replaces_every_occurrence() -> None:
    assert redact("abc abc abc", {"K": "abc"}) == "${K} ${K} ${K}"


def test_redact_matches_repr_escaped_form() -> None:
    """Exception text quoting a value with ``!r`` escapes backslashes and
    quotes; the escaped form must still be rewritten."""
    secret = 'a\\b"c'

    assert redact(f"err: {secret!r}", {"K": secret}) == "err: '${K}'"


def test_redaction_values_covers_file_values_and_referenced_expansion() -> None:
    values = redaction_values(
        env_values={"FILE_KEY": "file-secret"},
        expansion_env={"REF_KEY": "ref-secret", "OTHER_KEY": "other-secret"},
        referenced={"REF_KEY"},
    )

    assert values == {"FILE_KEY": "file-secret", "REF_KEY": "ref-secret"}


def test_redaction_values_without_references_covers_all_expansion() -> None:
    """``referenced=None`` means the config text is unknown: every expansion
    value counts as referenced."""
    values = redaction_values(
        env_values={"FILE_KEY": "file-secret"},
        expansion_env={"REF_KEY": "ref-secret", "OTHER_KEY": "other-secret"},
        referenced=None,
    )

    assert values == {
        "FILE_KEY": "file-secret",
        "REF_KEY": "ref-secret",
        "OTHER_KEY": "other-secret",
    }


def test_redaction_values_covers_every_expansion_key_when_referenced_none() -> None:
    expansion_env = {f"K{i}": f"secret-{i}" for i in range(5)}

    values = redaction_values(env_values={}, expansion_env=expansion_env, referenced=None)

    assert values == expansion_env


def test_lookup_recorder_records_only_referenced_keys() -> None:
    recorder = LookupRecorder({"A": "1", "B": "2"})

    assert recorder["A"] == "1"
    assert recorder.get("B") == "2"
    assert recorder.get("MISSING", "d") == "d"
    assert recorder.looked_up == {"A", "B", "MISSING"}


# ─── config-side expansion errors ────────────────────────────────────────────


def test_expand_env_mapping_leaves_unknown_reference_literal() -> None:
    from live_runner.config_parser import expand_env_mapping

    assert expand_env_mapping({"k": "${MISSING}"}, {}) == {"k": "${MISSING}"}


def test_assert_no_unexpanded_env_names_the_reference() -> None:
    from live_runner.config_parser import assert_no_unexpanded_env

    with pytest.raises(ValueError, match=r"\$\{MISSING_KEY\}"):
        assert_no_unexpanded_env({"channel": "${MISSING_KEY}"})


def test_load_empty_file_value_still_wins_over_environ(tmp_path: Path) -> None:
    """File-first precedence covers present-but-empty: an operator who blanks
    a key in the file must not have it silently refilled from the environment."""
    env_file = _write_env(tmp_path / ".accounts.env", "B=\n")

    values = load(env_file, environ={"B": "env-value"})

    assert values["B"] == ""


def test_overlay_ignores_non_string_environ_values() -> None:
    values = overlay({"A": "file"}, environ={"B": 123, "C": None})  # type: ignore[dict-item]

    assert "B" not in values
    assert "C" not in values


def test_resolve_env_value_returns_default_for_non_string_file_value() -> None:
    assert resolve_env_value({"KEY": 123}, "KEY", default="fallback") == "fallback"  # type: ignore[dict-item]


def test_read_file_drops_empty_keys(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "=orphan\nA=ok\n")

    values = read_file(env_file)

    assert "" not in values
    assert values["A"] == "ok"


def test_read_file_drops_empty_keys_from_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``key`` guard drops empty keys even when the dotenv parser yields
    one; pin it at the module seam so the filter cannot be removed silently."""
    env_file = _write_env(tmp_path / ".accounts.env", "A=ok\n")

    def _loaded(_path: object) -> dict[str, str]:
        return {"": "orphan", "A": "ok"}

    monkeypatch.setattr(accounts_env, "dotenv_values", _loaded)

    values = read_file(env_file)

    assert "" not in values
    assert values["A"] == "ok"


def test_lookup_recorder_mapping_protocol_iterates_all_keys() -> None:
    recorder = LookupRecorder({"A": "1", "B": "2"})

    assert set(recorder) == {"A", "B"}
    assert len(recorder) == 2


# ─── strict boolean parsing ──────────────────────────────────────────────────
#
# The token matrix and the rejection message are pinned caller-side in
# tests/live_runner/test_bool_env_parity.py; what remains here is the signature
# contract that file does not cover.


def test_parse_bool_env_default_must_be_passed_explicitly() -> None:
    """The caller decides the fallback, so ``default`` cannot become optional.

    ``allow_short`` is ``False`` when unconfigured; a signature that defaults
    it to ``True`` would let a caller that forgets it enable live short selling
    with every existing test still green. Pre-mortem finding on PR #457.
    """

    with pytest.raises(TypeError):
        parse_bool_env("SOME_FLAG", None)  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        parse_bool_env("SOME_FLAG", None, True)  # type: ignore[call-arg]


# ─── loading edge cases the characterization above does not pin ──────────────


def test_load_returns_exactly_the_file_keys(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path / ".accounts.env", "ALPACA_API_KEY=file-key\nCTRADER_DEMO=false\n"
    )

    values = load(env_file, environ={})

    assert values == {"ALPACA_API_KEY": "file-key", "CTRADER_DEMO": "false"}


def test_load_unreadable_file_warns_and_uses_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that exists but cannot be read is a config error: discovery decides
    which accounts exist from this result, so it must not silently look like
    "no accounts configured"."""
    unreadable = tmp_path / ".accounts.env"
    unreadable.write_text("ALPACA_API_KEY=file-key\n", encoding="utf-8")

    def _raise_oserror(_path: object) -> dict[str, str]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(accounts_env, "dotenv_values", _raise_oserror)
    warnings: list[str] = []

    def _capture_warning(message: str, extra: dict | None = None) -> None:
        warnings.append(message)

    monkeypatch.setattr(accounts_env.logger, "warning", _capture_warning)

    values = load(unreadable, environ={"ALPACA_API_KEY": "os-key"})

    assert values == {"ALPACA_API_KEY": "os-key"}
    assert any("Could not read accounts env file" in message for message in warnings)


def test_load_defaults_to_process_environ(tmp_path: Path, monkeypatch) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "ALPACA_API_KEY=file-key\n")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "os-secret")

    values = load(env_file)

    assert values["ALPACA_API_KEY"] == "file-key"
    assert values["ALPACA_SECRET_KEY"] == "os-secret"


def test_daemon_load_accounts_env_values_is_file_first(tmp_path: Path, monkeypatch) -> None:
    """daemon._load_accounts_env_values delegates to the shared file-first resolver."""
    import live_runner.daemon as daemon

    env_file = _write_env(tmp_path / ".accounts.env", "CTRADER_DEMO=false\n")
    monkeypatch.setenv("CTRADER_DEMO", "true")

    assert daemon._load_accounts_env_values(env_file)["CTRADER_DEMO"] == "false"


def test_discovery_accounts_env_is_file_first(tmp_path: Path, monkeypatch) -> None:
    """account_discovery must not let os.environ overwrite .accounts.env values."""
    import live_runner.account_discovery as account_discovery

    env_file = _write_env(tmp_path / ".accounts.env", "CTRADER_APP_ID=file-app\n")
    monkeypatch.setenv("CTRADER_APP_ID", "os-app")
    monkeypatch.setattr(account_discovery, "DEFAULT_ACCOUNTS_ENV", env_file)

    captured: dict[str, object] = {}

    def _capture_load(accounts_env_path, **_kwargs):
        values = load(accounts_env_path, environ={})
        captured.update(values)
        return values

    monkeypatch.setattr(account_discovery, "load_accounts_env_values", _capture_load)

    async def _none_discovery(*_args, **_kwargs):
        return []

    monkeypatch.setattr(account_discovery, "discover_ctrader_accounts", _none_discovery)

    accounts = asyncio_run(account_discovery.discover_configured_accounts(accounts_env=env_file))

    assert accounts == []
    assert captured == {"CTRADER_APP_ID": "file-app"}
    # os.environ must not have been mutated by discovery.
    assert os.environ["CTRADER_APP_ID"] == "os-app"


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


class TestResolveEnvValue:
    """C1: file-first precedence with absent-vs-empty distinction."""

    def test_file_value_wins_over_process_env(self, monkeypatch) -> None:
        monkeypatch.setenv("C1_TEST_KEY", "stale-env")
        assert resolve_env_value({"C1_TEST_KEY": "fresh-file"}, "C1_TEST_KEY") == "fresh-file"

    def test_present_but_empty_stays_empty(self, monkeypatch) -> None:
        """The `or`-fallback hole: '' must not fall through to os.environ."""
        monkeypatch.setenv("C1_TEST_KEY", "stale-env")
        assert resolve_env_value({"C1_TEST_KEY": ""}, "C1_TEST_KEY") == ""

    def test_absent_key_falls_back_to_process_env(self, monkeypatch) -> None:
        monkeypatch.setenv("C1_TEST_KEY", "env-only")
        assert resolve_env_value({}, "C1_TEST_KEY") == "env-only"

    def test_missing_everywhere_returns_default(self, monkeypatch) -> None:
        monkeypatch.delenv("C1_TEST_KEY", raising=False)
        assert resolve_env_value({}, "C1_TEST_KEY") == ""
        assert resolve_env_value(None, "C1_TEST_KEY", default="d") == "d"


class TestAdapterEnvValues:
    def test_alpaca_adapter_prefers_env_values_map(self, monkeypatch) -> None:
        from live_runner import alpaca_adapter as module

        monkeypatch.setenv("ALPACA_API_KEY", "stale-env-key")
        adapter = module.AlpacaLiveAdapter(
            account_id="test",
            env_values={"ALPACA_API_KEY": "file-key", "ALPACA_SECRET_KEY": "file-secret"},
        )
        assert adapter.api_key == "file-key"
        assert adapter.secret_key == "file-secret"

    def test_alpaca_adapter_empty_file_value_not_shadowed(self, monkeypatch) -> None:
        from live_runner import alpaca_adapter as module

        monkeypatch.setenv("ALPACA_API_KEY", "stale-env-key")
        with pytest.raises(ValueError, match="Missing Alpaca credentials"):
            module.AlpacaLiveAdapter(
                account_id="test",
                env_values={"ALPACA_API_KEY": "", "ALPACA_SECRET_KEY": "s"},
            )

    def test_alpaca_adapter_defaults_to_paper_when_unset(self, monkeypatch) -> None:
        """``ALPACA_PAPER`` absent everywhere must resolve to paper, never live."""
        from live_runner import alpaca_adapter as module

        monkeypatch.delenv("ALPACA_PAPER", raising=False)
        adapter = module.AlpacaLiveAdapter(
            account_id="test",
            env_values={"ALPACA_API_KEY": "k", "ALPACA_SECRET_KEY": "s"},
        )
        assert adapter.paper is True
