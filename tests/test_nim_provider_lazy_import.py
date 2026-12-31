"""The viewer starts without importing ``openai``; only a NIM call needs it."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from runner.llm_providers.nim_provider import NIMProvider
from tests.conftest import sandboxed_env


def test_loading_the_providers_does_not_import_openai():
    code = (
        "import sys, runner.auto_agent; "
        "from runner.llm_providers.nim_provider import NIMProvider; "
        "print('openai' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=sandboxed_env(),
        check=True,
    )
    assert result.stdout.split()[-1] == "False"


def test_the_provider_builds_the_real_client_with_its_settings(monkeypatch):
    built: list[dict[str, object]] = []
    fake = SimpleNamespace(OpenAI=lambda **kwargs: built.append(kwargs) or "client")
    monkeypatch.setitem(sys.modules, "openai", fake)
    provider = NIMProvider(api_key="k", base_url="http://localhost", timeout_seconds=5)
    assert provider._client == "client"
    assert built == [{"base_url": "http://localhost", "api_key": "k", "timeout": 5.0}]


def test_a_missing_package_is_named_when_the_provider_is_built(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", None)
    with pytest.raises(ModuleNotFoundError, match="openai package is required"):
        NIMProvider(api_key="k")
