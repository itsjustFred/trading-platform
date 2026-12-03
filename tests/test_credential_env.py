from __future__ import annotations

import os
from pathlib import Path

import pytest

from live_runner.credential_env import (
    accounts_env_mtime,
    load_accounts_env_values,
    parse_bool_env,
)


def _write_env(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def test_parse_bool_env_missing_value_returns_default() -> None:
    assert parse_bool_env("SOME_FLAG", None, default=True) is True
    assert parse_bool_env("SOME_FLAG", None, default=False) is False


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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        (" y ", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("No", False),
        ("off", False),
    ],
)
def test_parse_bool_env_recognized_tokens(raw: str, expected: bool) -> None:
    assert parse_bool_env("SOME_FLAG", raw, default=True) is expected


@pytest.mark.parametrize("raw", ["ture", "eanbled", "", "  ", "2", "wahr", "t", "f"])
def test_parse_bool_env_typo_raises(raw: str) -> None:
    with pytest.raises(ValueError, match="SOME_FLAG"):
        parse_bool_env("SOME_FLAG", raw, default=True)


def test_parse_bool_env_error_lists_valid_values() -> None:
    with pytest.raises(ValueError, match="false") as exc_info:
        parse_bool_env("SOME_FLAG", "wahr", default=True)
    assert "true" in str(exc_info.value)


def test_load_accounts_env_values_reads_file(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path / ".accounts.env", "ALPACA_API_KEY=file-key\nCTRADER_DEMO=false\n"
    )

    values = load_accounts_env_values(env_file, environ={})

    assert values == {"ALPACA_API_KEY": "file-key", "CTRADER_DEMO": "false"}


def test_load_accounts_env_values_file_wins_over_environ(tmp_path: Path) -> None:
    """File-first precedence: .accounts.env beats the process environment."""
    env_file = _write_env(
        tmp_path / ".accounts.env",
        "ALPACA_API_KEY=file-key\nCTRADER_DEMO=false\n",
    )

    values = load_accounts_env_values(
        env_file,
        environ={"ALPACA_API_KEY": "os-key", "CTRADER_DEMO": "true"},
    )

    assert values["ALPACA_API_KEY"] == "file-key"
    assert values["CTRADER_DEMO"] == "false"


def test_load_accounts_env_values_environ_fills_missing_keys(tmp_path: Path) -> None:
    """Keys the file does not define are filled from the environment."""
    env_file = _write_env(tmp_path / ".accounts.env", "ALPACA_API_KEY=file-key\n")

    values = load_accounts_env_values(
        env_file,
        environ={"ALPACA_SECRET_KEY": "os-secret", "OTHER": "x"},
    )

    assert values["ALPACA_API_KEY"] == "file-key"
    assert values["ALPACA_SECRET_KEY"] == "os-secret"
    assert values["OTHER"] == "x"


def test_load_accounts_env_values_missing_file_uses_environ_only(tmp_path: Path) -> None:
    values = load_accounts_env_values(
        tmp_path / "does-not-exist.env",
        environ={"ALPACA_API_KEY": "os-key"},
    )

    assert values == {"ALPACA_API_KEY": "os-key"}


def test_load_accounts_env_values_unreadable_file_warns_and_uses_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that exists but cannot be read is a config error: discovery decides
    which accounts exist from this result, so it must not silently look like
    "no accounts configured"."""
    import live_runner.accounts_env as accounts_env_module

    unreadable = tmp_path / ".accounts.env"
    unreadable.write_text("ALPACA_API_KEY=file-key\n", encoding="utf-8")

    def _raise_oserror(_path: object) -> dict[str, str]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(accounts_env_module, "dotenv_values", _raise_oserror)
    warnings: list[str] = []

    def _capture_warning(message: str, extra: dict | None = None) -> None:
        warnings.append(message)

    monkeypatch.setattr(accounts_env_module.logger, "warning", _capture_warning)

    values = load_accounts_env_values(unreadable, environ={"ALPACA_API_KEY": "os-key"})

    assert values == {"ALPACA_API_KEY": "os-key"}
    assert any("Could not read accounts env file" in message for message in warnings)


def test_load_accounts_env_values_strips_and_skips_blank(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A = spaced \nB=\n")

    values = load_accounts_env_values(env_file, environ={})

    assert values["A"] == "spaced"
    # A present-but-empty value stays present (and empty): it must not be
    # silently replaced by the environment, which would invert precedence.
    assert values["B"] == ""


def test_load_accounts_env_values_defaults_to_process_environ(tmp_path: Path, monkeypatch) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "ALPACA_API_KEY=file-key\n")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "os-secret")

    values = load_accounts_env_values(env_file)

    assert values["ALPACA_API_KEY"] == "file-key"
    assert values["ALPACA_SECRET_KEY"] == "os-secret"


def test_accounts_env_mtime_missing_file_returns_none(tmp_path: Path) -> None:
    assert accounts_env_mtime(tmp_path / "nope.env") is None


def test_accounts_env_mtime_changes_on_write(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path / ".accounts.env", "A=1\n")
    before = accounts_env_mtime(env_file)
    assert before is not None

    import time

    time.sleep(0.01)
    _write_env(env_file, "A=2\n")

    assert accounts_env_mtime(env_file) != before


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
        from live_runner.credential_env import load_accounts_env_values as _real_load

        values = _real_load(accounts_env_path, environ={})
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
        from live_runner.credential_env import resolve_env_value

        monkeypatch.setenv("C1_TEST_KEY", "stale-env")
        assert resolve_env_value({"C1_TEST_KEY": "fresh-file"}, "C1_TEST_KEY") == "fresh-file"

    def test_present_but_empty_stays_empty(self, monkeypatch) -> None:
        """The `or`-fallback hole: '' must not fall through to os.environ."""
        from live_runner.credential_env import resolve_env_value

        monkeypatch.setenv("C1_TEST_KEY", "stale-env")
        assert resolve_env_value({"C1_TEST_KEY": ""}, "C1_TEST_KEY") == ""

    def test_absent_key_falls_back_to_process_env(self, monkeypatch) -> None:
        from live_runner.credential_env import resolve_env_value

        monkeypatch.setenv("C1_TEST_KEY", "env-only")
        assert resolve_env_value({}, "C1_TEST_KEY") == "env-only"

    def test_missing_everywhere_returns_default(self, monkeypatch) -> None:
        from live_runner.credential_env import resolve_env_value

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

    def test_ctrader_adapter_defaults_to_demo_when_unset(self, monkeypatch) -> None:
        """``CTRADER_DEMO`` absent everywhere must resolve to demo, never live."""
        from live_runner.ctrader_adapter import CTraderLiveAdapter

        monkeypatch.delenv("CTRADER_DEMO", raising=False)
        adapter = CTraderLiveAdapter(
            app_id="app",
            app_secret="secret",
            access_token="token",
            account_id="10105152",
            env_values={},
        )
        assert adapter.demo is True
