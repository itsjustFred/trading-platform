"""A command run by the warm server must be indistinguishable from a new process."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from runner import warm_run
from tests.conftest import sandboxed_env

ROOT = Path(__file__).resolve().parents[1]


def _environment(runtime: Path, **extra: str) -> dict[str, str]:
    return sandboxed_env(
        XDG_RUNTIME_DIR=str(runtime), TP_WARM_RUN_DEBUG="1", PYTHONPATH=str(ROOT), **extra
    )


def _command(*arguments: str) -> list[str]:
    return [sys.executable, "-m", "runner.warm_run", *arguments]


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    # A short path: a socket name may not be longer than 107 bytes.
    runtime = tmp_path_factory.mktemp("r")
    return _environment(runtime)


@pytest.fixture(scope="module")
def server(env):
    process = subprocess.Popen(_command("serve"), cwd=ROOT, env=env, stderr=subprocess.PIPE, text=True)
    try:
        assert "ready" in process.stderr.readline()
        yield process
    finally:
        process.terminate()
        process.wait(timeout=10)


def _run(env, *arguments: str, cwd: Path = ROOT):
    return subprocess.run(
        _command(*arguments), cwd=cwd, env=env, capture_output=True, text=True, timeout=120
    )


def _cold(env, *arguments: str):
    return subprocess.run(
        [sys.executable, "-m", "runner.cli", *arguments],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )


@pytest.mark.parametrize("arguments", [
    ("engines",),
    (),
    ("run", "--no-such-option"),
    ("run", "--strategy", "strategies/none/none.py", "--symbols", "NOPE"),
])
def test_same_output_and_exit_code_as_a_new_process(server, env, arguments):
    warm, cold = _run(env, *arguments), _cold(env, *arguments)
    assert warm.stderr.startswith("warm_run: warm\n")
    assert warm.returncode == cold.returncode
    if not arguments or arguments[0] == "engines":
        assert warm.stdout == cold.stdout
    assert bool(warm.stderr.removeprefix("warm_run: warm\n")) is bool(cold.stderr)


def test_another_environment_runs_cold(server, env):
    other = _environment(Path(env["XDG_RUNTIME_DIR"]), TP_SOME_SETTING="1")
    result = _run(other, "engines")
    assert "warm_run: cold" in result.stderr
    assert result.returncode == 0


def test_changed_source_runs_cold_and_ends_the_server(tmp_path):
    """The server compares the loaded files with what is on disk now."""
    marker = (
        "import sys; from runner import warm_run as w; real = w._source_stamps; seen = []\n"
        "def stamps():\n    seen.append(1); return {**real(), 'edited': (len(seen), 0)}\n"
        "w._source_stamps = stamps; sys.exit(w._serve())"
    )
    environment = _environment(tmp_path)
    process = subprocess.Popen(
        [sys.executable, "-c", marker], cwd=ROOT, env=_environment(tmp_path), stderr=subprocess.PIPE, text=True
    )
    try:
        assert "ready" in process.stderr.readline()
        result = _run(environment, "engines")
        assert "out of date" in result.stderr
        assert result.returncode == 0
        assert process.wait(timeout=10) == 0
    finally:
        process.kill()


def test_stamps_cover_loaded_modules_and_settings():
    stamps = warm_run._source_stamps()
    assert str(ROOT / "runner" / "warm_run.py") in stamps
    assert str(ROOT / ".env") in stamps


def test_a_killed_client_stops_its_run(tmp_path):
    script = (
        "import sys, time; from runner import cli, warm_run as w\n"
        f"def slow():\n    open({str(tmp_path / 'pid')!r}, 'w').write(str(__import__('os').getpid())); time.sleep(60)\n"
        "cli.main = slow; sys.exit(w._serve())"
    )
    server = subprocess.Popen(
        [sys.executable, "-c", script], cwd=ROOT, env=_environment(tmp_path), stderr=subprocess.PIPE, text=True
    )
    try:
        assert "ready" in server.stderr.readline()
        client = subprocess.Popen(_command("engines"), cwd=ROOT, env=_environment(tmp_path))
        pid_file = tmp_path / "pid"
        _wait(lambda: pid_file.exists() and pid_file.read_text())
        run = int(pid_file.read_text())
        client.send_signal(signal.SIGTERM)
        client.wait(timeout=10)
        _wait(lambda: not Path(f"/proc/{run}").exists())
    finally:
        server.terminate()
        server.wait(timeout=10)


def _wait(condition, seconds: float = 15.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_a_directory_others_can_enter_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    (tmp_path / f"tp-warm-run-{os.getuid()}").mkdir(mode=0o755)
    with pytest.raises(PermissionError):
        warm_run._socket_path()


def test_without_a_private_directory_there_is_no_server(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with pytest.raises(PermissionError):
        warm_run._socket_path()
