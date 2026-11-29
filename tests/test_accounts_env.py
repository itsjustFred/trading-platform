"""Characterization tests for the accounts-env rules (S15).

These pin the behaviour that existed before the logic moved into
``live_runner.accounts_env``: path resolution precedence, ``.accounts.env``
loading and ``${VAR}`` expansion, and secret redaction. They are written
against the pre-move import surface (``live_runner.credential_env`` and the
``live_runner.preflight`` helpers) and must keep passing unchanged after the
move - the move is a pure refactor.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from live_runner import preflight
from live_runner.credential_env import (
    DEFAULT_ACCOUNTS_ENV,
    accounts_env_mtime,
    load_accounts_env_values,
    overlay_process_env,
    read_accounts_env_file,
    resolve_accounts_env_path,
    resolve_env_value,
)


def _write_env(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


# ─── path resolution ─────────────────────────────────────────────────────────


def test_default_accounts_env_is_the_project_file_name() -> None:
    """One constant, resolved at call time; the session sandbox renames only
    the directory, so the file name is the stable part of the contract."""
    assert DEFAULT_ACCOUNTS_ENV.name == ".accounts.env"
    assert DEFAULT_ACCOUNTS_ENV.is_absolute()


def test_resolve_accounts_env_path_uses_a_named_path_verbatim(tmp_path: Path) -> None:
    named = tmp_path / "named.accounts.env"
    default = tmp_path / "default.accounts.env"

    assert resolve_accounts_env_path(named, default=default) == named
    assert resolve_accounts_env_path(str(named), default=default) == named


def test_resolve_accounts_env_path_falls_back_to_the_callers_default(tmp_path: Path) -> None:
    default = tmp_path / "default.accounts.env"

    assert resolve_accounts_env_path(None, default=default) == default
    assert resolve_accounts_env_path(default=default) == default


def test_resolve_accounts_env_path_has_no_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``TP_ACCOUNTS_ENV`` is deliberately not honoured: an env var read by only
    some readers gave components different views of the accounts file."""
    default = tmp_path / "default.accounts.env"
    monkeypatch.setenv("TP_ACCOUNTS_ENV", str(tmp_path / "stale.accounts.env"))

    assert resolve_accounts_env_path(default=default) == default


# ─── loading and ${VAR} expansion ────────────────────────────────────────────


def test_load_accounts_env_values_file_wins_over_environ(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\nB=\n")

    values = load_accounts_env_values(env_file, environ={"A": "env-value", "C": "env-only"})

    assert values["A"] == "file-value"
    # A present-but-empty file value stays defined by the file.
    assert values["B"] == ""
    assert values["C"] == "env-only"


def test_load_accounts_env_values_missing_file_is_environ_only(tmp_path: Path) -> None:
    values = load_accounts_env_values(
        tmp_path / "does-not-exist.env", environ={"A": "env-only"}
    )

    assert values == {"A": "env-only"}


def test_load_accounts_env_values_strips_values(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A = spaced \n")

    assert load_accounts_env_values(env_file, environ={})["A"] == "spaced"


def test_load_accounts_env_values_expands_dollar_brace_references(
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

    values = load_accounts_env_values(env_file, environ={})

    assert values["B"] == "hello-world"
    assert values["C"] == "env-value"
    assert values["D"] == ""
    # ``$VAR`` without braces is not a reference for the file loader.
    assert values["E"] == "$A-not-expanded"


def test_load_accounts_env_values_does_not_expand_environ_values(
    tmp_path: Path,
) -> None:
    """The overlay copies process-env values verbatim (stripped); interpolation
    is a property of the file parse, not of the overlay."""
    env_file = _write_env(tmp_path / ".accounts.env", "A=file\n")

    values = load_accounts_env_values(env_file, environ={"B": "${A}-literal"})

    assert values["B"] == "${A}-literal"


def test_read_accounts_env_file_is_the_file_only_view(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\n")

    file_values = read_accounts_env_file(env_file)
    overlaid = overlay_process_env(file_values, {"A": "env-value", "B": "env-only"})

    assert file_values == {"A": "file-value"}
    assert overlaid == {"A": "file-value", "B": "env-only"}


def test_read_accounts_env_file_unreadable_warns_and_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import live_runner.credential_env as credential_env_module

    env_file = _write_env(tmp_path / ".accounts.env", "A=file-value\n")
    warnings: list[str] = []

    def _raise_oserror(_path: object) -> dict[str, str]:
        raise PermissionError(13, "Permission denied")

    def _capture_warning(message: str, extra: dict | None = None) -> None:
        warnings.append(message)

    monkeypatch.setattr(credential_env_module, "dotenv_values", _raise_oserror)
    monkeypatch.setattr(credential_env_module.logger, "warning", _capture_warning)

    assert read_accounts_env_file(env_file) == {}
    assert any("Could not read accounts env file" in message for message in warnings)


def test_accounts_env_mtime_missing_file_returns_none(tmp_path: Path) -> None:
    assert accounts_env_mtime(tmp_path / "nope.env") is None


def test_accounts_env_mtime_tracks_writes(tmp_path: Path) -> None:
    import time

    env_file = _write_env(tmp_path / ".accounts.env", "A=1\n")
    before = accounts_env_mtime(env_file)
    assert before is not None

    time.sleep(0.01)
    _write_env(env_file, "A=2\n")

    assert accounts_env_mtime(env_file) != before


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


def test_redact_values_rewrites_values_back_to_references() -> None:
    values = {"SECRET_KEY": "s3cr3t-value"}

    message = preflight._redact_values(  # noqa: SLF001
        "token s3cr3t-value rejected", values
    )

    assert message == "token ${SECRET_KEY} rejected"


def test_redact_values_matches_repr_form_and_longest_first() -> None:
    values = {
        "SHORT": "abc",
        "LONG": "abcdef-secret",
    }

    message = preflight._redact_values(  # noqa: SLF001
        "got 'abcdef-secret' and \"abc\"", values
    )

    # The longer value is rewritten whole; the shorter one cannot cut it short.
    assert message == "got '${LONG}' and \"${SHORT}\""


def test_redact_values_ignores_values_shorter_than_three_chars() -> None:
    values = {"TINY": "ab"}

    assert preflight._redact_values("ab ab", values) == "ab ab"  # noqa: SLF001


def test_redaction_values_covers_file_values_and_referenced_expansion() -> None:
    values = preflight._redaction_values(  # noqa: SLF001
        env_values={"FILE_KEY": "file-secret"},
        expansion_env={"REF_KEY": "ref-secret", "OTHER_KEY": "other-secret"},
        referenced={"REF_KEY"},
    )

    assert values == {"FILE_KEY": "file-secret", "REF_KEY": "ref-secret"}


def test_redaction_values_without_references_covers_all_expansion() -> None:
    """``referenced=None`` means the config text is unknown: every expansion
    value counts as referenced."""
    values = preflight._redaction_values(  # noqa: SLF001
        env_values={"FILE_KEY": "file-secret"},
        expansion_env={"REF_KEY": "ref-secret", "OTHER_KEY": "other-secret"},
        referenced=None,
    )

    assert values == {
        "FILE_KEY": "file-secret",
        "REF_KEY": "ref-secret",
        "OTHER_KEY": "other-secret",
    }


def test_lookup_recorder_records_only_referenced_keys() -> None:
    recorder = preflight._LookupRecorder({"A": "1", "B": "2"})  # noqa: SLF001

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
