"""Backtest child processes get an allowlisted environment, never the parent's secrets."""

from __future__ import annotations

from runner.backtest_child_env import build_backtest_child_env


def test_backtest_child_uses_filtered_environment(monkeypatch):
    monkeypatch.setenv("NIM_API_KEY", "secret-key")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    monkeypatch.setenv("TEMP", r"C:\Windows\Temp")

    env = build_backtest_child_env()

    assert "NIM_API_KEY" not in env
    assert "GITHUB_TOKEN" not in env
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["SystemRoot"] == r"C:\Windows"
    assert env["COMSPEC"] == r"C:\Windows\System32\cmd.exe"
    assert env["TEMP"] == r"C:\Windows\Temp"
    assert env["PYTHONUNBUFFERED"] == "1"
