"""Allowlisted environment for backtest child processes (no API keys or tokens)."""

from __future__ import annotations

import os

BACKTEST_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "PYTHONUNBUFFERED",
    "PYTHONPATH",
    "PYTHONHASHSEED",
    "VIRTUAL_ENV",
    "TMPDIR",
    "TEMP",
    "TMP",
    "DATA_DIR",
    "LOG_DIR",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "NUMBER_OF_PROCESSORS",
)
BACKTEST_ENV_ALWAYS_SET = {"PYTHONUNBUFFERED": "1"}
_BACKTEST_ENV_ALLOWLIST_CASEFOLD = frozenset(
    key.upper() for key in BACKTEST_ENV_ALLOWLIST
)


def build_backtest_child_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in _BACKTEST_ENV_ALLOWLIST_CASEFOLD
    }
    env.update(BACKTEST_ENV_ALWAYS_SET)
    return env
