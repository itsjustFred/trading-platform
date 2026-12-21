"""``scripts/ops/notify_unit_failure.py``: the ``OnFailure=`` alert for a failed unit (#304).

No test here reaches the network: the sink backend is injected, and the one test
that goes through the real Discord backend patches ``requests.post``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.ops import notify_unit_failure as notify
from shared import alerts
from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]

SHOW_OUTPUT = (
    "Result=start-limit-hit\n"
    "ActiveState=failed\n"
    "SubState=failed\n"
    "ExecMainStatus=1\n"
    "ExecMainCode=1\n"
    "NRestarts=5\n"
    # Everything below must never reach the alert, even if systemctl printed it.
    "Environment=DATABASE_URL=postgresql://user:hunter2@db/prod ALPACA_SECRET=abc123\n"
    "ExecStart={ path=/x/.venv/bin/python ; argv[]=/x/.venv/bin/python -m live_runner.daemon ; }\n"
    "FragmentPath=/etc/systemd/system/trading-daemon.service\n"
)


class _Backend:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = fail

    def send(self, alert: Any) -> None:
        if self.fail:
            raise RuntimeError("webhook down")
        self.sent.append(dict(alert))


def _runner(stdout: str = SHOW_OUTPUT, returncode: int = 0, calls: list[list[str]] | None = None):
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append(argv)
        assert kwargs["timeout"] == notify.SYSTEMCTL_TIMEOUT_SECONDS
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    return run


def test_a_failed_unit_sends_one_alert_with_the_allowlisted_facts():
    backend = _Backend()
    calls: list[list[str]] = []

    code = notify.main(
        ["trading-daemon.service"],
        env={},
        runner=_runner(calls=calls),
        backend=backend,
        host="prod-1",
    )

    assert code == notify.EXIT_OK
    assert len(backend.sent) == 1
    alert = backend.sent[0]
    assert alert["level"] == "CRITICAL"
    assert alert["alert"] == "systemd_unit_failed"
    assert "trading-daemon.service" in alert["message"]
    assert "Result=start-limit-hit" in alert["message"]
    assert alert["data"] == {
        "alert": "systemd_unit_failed",
        "unit": "trading-daemon.service",
        "host": "prod-1",
        "Result": "start-limit-hit",
        "ActiveState": "failed",
        "SubState": "failed",
        "ExecMainStatus": "1",
        "ExecMainCode": "1",
        "NRestarts": "5",
    }
    # systemctl is asked only for the allowlisted properties, with a list argv
    # (no shell) and the unit after ``--``.
    assert calls == [
        ["systemctl", "show", "--no-pager", "-p", ",".join(notify.SHOW_PROPERTIES), "--",
         "trading-daemon.service"]
    ]


def test_the_alert_never_carries_unit_environment_or_command_line():
    backend = _Backend()

    notify.main(["trading-daemon.service"], env={}, runner=_runner(), backend=backend, host="h")

    rendered = alerts.format_alert_text(backend.sent[0])
    for forbidden in ("hunter2", "ALPACA_SECRET", "DATABASE_URL", "argv", "live_runner.daemon"):
        assert forbidden not in rendered
        assert forbidden not in repr(backend.sent[0])


@pytest.mark.parametrize(
    "runner_factory",
    [
        lambda: (lambda argv, **kw: (_ for _ in ()).throw(FileNotFoundError("systemctl"))),
        lambda: (
            lambda argv, **kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(argv, kw["timeout"])
            )
        ),
        lambda: _runner(stdout="", returncode=1),
    ],
    ids=["missing", "timeout", "nonzero"],
)
def test_an_unavailable_systemctl_still_sends_the_alert(runner_factory):
    backend = _Backend()

    code = notify.main(
        ["trading-backend.service"], env={}, runner=runner_factory(), backend=backend, host="h"
    )

    assert code == notify.EXIT_OK
    assert len(backend.sent) == 1
    assert backend.sent[0]["data"]["systemctl"] == "unavailable"
    assert "trading-backend.service" in backend.sent[0]["message"]


@pytest.mark.parametrize(
    "bad_unit",
    ["", "x", "a b.service", "$(reboot).service", "a;b.service", "-p.service ", "../x.service",
     "trading-daemon", "x" * 300 + ".service"],
)
def test_an_invalid_unit_name_is_refused_before_any_command_runs(bad_unit, capsys):
    backend = _Backend()
    calls: list[list[str]] = []

    code = notify.main([bad_unit], env={}, runner=_runner(calls=calls), backend=backend, host="h")

    assert code == notify.EXIT_BAD_UNIT
    assert calls == []
    assert backend.sent == []


@pytest.mark.parametrize(
    "escaped_unit",
    [r"mnt-data\x2dvolume.mount", r"trading-alert@trading\x2ddaemon.service.service"],
)
def test_systemd_escaped_unit_names_are_accepted(escaped_unit):
    """``\\`` is a legal unit-name character (``systemd-escape`` writes ``-`` as ``\\x2d``),
    so a failed ``mnt-data\\x2dvolume.mount`` must still page, not exit 2."""
    assert notify.valid_unit_name(escaped_unit)
    calls: list[list[str]] = []
    backend = _Backend()

    code = notify.main(
        [escaped_unit], env={}, runner=_runner(calls=calls), backend=backend, host="h"
    )

    assert code == notify.EXIT_OK
    assert calls and calls[0][-2:] == ["--", escaped_unit]


def test_a_delivery_failure_exits_nonzero(capsys):
    backend = _Backend(fail=True)

    code = notify.main(
        ["trading-daemon.service"], env={}, runner=_runner(), backend=backend, host="h"
    )

    assert code == notify.EXIT_DELIVERY_FAILED
    assert "could not be delivered" in capsys.readouterr().err


def test_unset_webhook_disables_alerting_without_touching_the_network(monkeypatch, capsys):
    import requests

    def no_network(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the network must not be used when alerting is disabled")

    monkeypatch.setattr(requests, "post", no_network)

    code = notify.main(["trading-daemon.service"], env={}, runner=_runner(), host="h")

    assert code == notify.EXIT_OK
    assert "alerting is disabled" in capsys.readouterr().out


def test_the_real_backend_posts_once_and_never_echoes_the_webhook(monkeypatch, capsys):
    import requests

    secret_url = "https://discord.example/api/webhooks/123/SECRET-TOKEN"
    posts: list[dict[str, Any]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    def fake_post(url: str, **kwargs: Any) -> _Response:
        posts.append({"url": url, **kwargs})
        return _Response()

    monkeypatch.setattr(requests, "post", fake_post)

    code = notify.main(
        ["trading-daemon.service"],
        env={alerts.WEBHOOK_URL_ENV: secret_url},
        runner=_runner(),
        host="h",
    )

    assert code == notify.EXIT_OK
    assert len(posts) == 1
    assert posts[0]["url"] == secret_url
    assert posts[0]["timeout"] <= alerts.ONESHOT_TIMEOUT_SECONDS
    assert posts[0]["json"]["allowed_mentions"] == {"parse": []}
    assert "trading-daemon.service" in posts[0]["json"]["content"]
    captured = capsys.readouterr()
    assert "SECRET-TOKEN" not in captured.out + captured.err
    assert "SECRET-TOKEN" not in posts[0]["json"]["content"]


def test_the_module_entry_point_refuses_a_bad_unit_name_as_a_subprocess():
    completed = subprocess.run(
        [sys.executable, "-m", "scripts.ops.notify_unit_failure", "not a unit"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=sandboxed_env(),
        timeout=120,
    )

    assert completed.returncode == notify.EXIT_BAD_UNIT
    assert "not a valid systemd unit name" in completed.stderr


# ── shared.alerts.send_alert_once ────────────────────────────────────────────


def test_send_alert_once_reports_sent_disabled_and_failed():
    ok = _Backend()
    assert alerts.send_alert_once({"message": "m"}, dedup_key="k", env={}, backend=ok) == (
        alerts.ONESHOT_SENT
    )
    assert len(ok.sent) == 1
    disabled = alerts.send_alert_once({"message": "m"}, dedup_key="k", env={})
    assert disabled == alerts.ONESHOT_DISABLED
    assert alerts.send_alert_once(
        {"message": "m"}, dedup_key="k", env={}, backend=_Backend(fail=True)
    ) == alerts.ONESHOT_FAILED


def test_send_alert_once_does_not_hang_on_a_stuck_backend():
    import threading
    import time

    release = threading.Event()

    class _Stuck:
        def send(self, alert: Any) -> None:
            release.wait(30)

    started = time.monotonic()
    try:
        outcome = alerts.send_alert_once(
            {"message": "m"}, dedup_key="k", env={}, backend=_Stuck(), timeout=0.5
        )
    finally:
        release.set()

    assert outcome == alerts.ONESHOT_FAILED
    assert time.monotonic() - started < 5.0
