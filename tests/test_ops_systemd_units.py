"""The systemd units ``scripts/setup_services.sh`` generates for ops alerts (#304).

The units are heredocs in a shell script, so nothing else keeps them honest: this is
the static half. It pins that every platform unit fires ``OnFailure=`` at the alert
template, that the start limit is set so a restart loop can actually reach it, that
the template and the heartbeat checker run the scripts this repo ships, and that the
heartbeat timer drives the checker. Nothing here installs or starts a unit.
"""

from __future__ import annotations

import configparser
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETUP_SCRIPT = ROOT / "scripts" / "setup_services.sh"
PLATFORM_UNITS = (
    "trading-backend.service",
    "trading-daemon.service",
    "trading-frontend.service",
)
ALERT_TEMPLATE = "trading-alert@.service"
HEARTBEAT_SERVICE = "trading-daemon-heartbeat.service"
HEARTBEAT_TIMER = "trading-daemon-heartbeat.timer"


def _script() -> str:
    return SETUP_SCRIPT.read_text(encoding="utf-8")


def _unit_text(unit_name: str) -> str:
    """The body of one heredoc-generated unit, up to its closing ``EOF``."""
    marker = f"> /etc/systemd/system/{unit_name}\n"
    script = _script()
    assert marker in script, f"setup_services.sh does not generate {unit_name}"
    return script.split(marker, 1)[1].split("\nEOF\n", 1)[0]


def _parsed(unit_name: str) -> configparser.ConfigParser:
    # systemd allows repeated keys (EnvironmentFile=); configparser must tolerate them.
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(_unit_text(unit_name))
    return parser


def _constant(name: str) -> int:
    match = re.search(rf"^{name}=(\d+)$", _script(), re.M)
    assert match, f"{name} is not defined in setup_services.sh"
    return int(match.group(1))


@pytest.mark.parametrize("unit", PLATFORM_UNITS)
def test_every_platform_unit_fires_the_alert_template_on_failure(unit: str):
    text = _unit_text(unit)
    assert "OnFailure=trading-alert@%n.service" in text
    # OnFailure= belongs in [Unit]; in [Service] systemd ignores it silently.
    assert _parsed(unit)["Unit"]["OnFailure"] == "trading-alert@%n.service"


@pytest.mark.parametrize("unit", PLATFORM_UNITS)
def test_the_start_limit_is_set_on_every_platform_unit(unit: str):
    """Without it, ``Restart=always`` + ``RestartSec=5`` never reaches systemd's default limit."""
    unit_section = _parsed(unit)["Unit"]
    assert unit_section["StartLimitIntervalSec"] == "${START_LIMIT_INTERVAL_SEC}"
    assert unit_section["StartLimitBurst"] == "${START_LIMIT_BURST}"


def test_the_start_limit_is_reachable_at_the_restart_interval():
    """BURST starts must fit in the interval at RestartSec, or OnFailure= can never fire."""
    interval = _constant("START_LIMIT_INTERVAL_SEC")
    burst = _constant("START_LIMIT_BURST")
    restart_sec = int(_parsed("trading-daemon.service")["Service"]["RestartSec"])

    assert burst >= 2
    assert (burst - 1) * restart_sec < interval, (
        "a crash loop spaced RestartSec apart must hit the start limit"
    )
    # ... and the limit must not be so tight a single bad deploy trips it.
    assert (burst - 1) * restart_sec * 2 < interval


def test_the_daemon_keeps_its_stop_budget_and_start_refusal_guards():
    service = _parsed("trading-daemon.service")["Service"]
    assert service["RestartPreventExitStatus"] == "5"
    assert service["TimeoutStopSec"] == "240"


def test_the_alert_template_runs_the_notifier_with_the_failed_unit_name():
    parsed = _parsed(ALERT_TEMPLATE)
    service = parsed["Service"]

    assert service["Type"] == "oneshot"
    assert service["ExecStart"].endswith(
        "/.venv/bin/python -m scripts.ops.notify_unit_failure %i"
    )
    # The module the unit runs is a real, shipped module.
    assert (ROOT / "scripts" / "ops" / "notify_unit_failure.py").is_file()
    # It must read the webhook from the same env files the daemon does.
    text = _unit_text(ALERT_TEMPLATE)
    assert "EnvironmentFile=${PROJECT_ROOT}/.env" in text
    assert "EnvironmentFile=-${PROJECT_ROOT}/.accounts.env" in text
    # No OnFailure= on the notifier itself: a broken webhook must not loop.
    assert "OnFailure" not in text
    assert "WorkingDirectory=${PROJECT_ROOT}" in text  # `-m scripts.ops...` needs the repo root


def test_the_heartbeat_service_runs_the_checker_and_the_timer_drives_it():
    service = _parsed(HEARTBEAT_SERVICE)["Service"]
    timer = _parsed(HEARTBEAT_TIMER)

    assert service["Type"] == "oneshot"
    assert service["ExecStart"].endswith("/.venv/bin/python -m scripts.ops.check_daemon_heartbeat")
    assert (ROOT / "scripts" / "ops" / "check_daemon_heartbeat.py").is_file()
    assert "WorkingDirectory=${PROJECT_ROOT}" in _unit_text(HEARTBEAT_SERVICE)
    assert timer["Timer"]["Unit"] == HEARTBEAT_SERVICE
    assert timer["Timer"]["OnBootSec"]
    assert timer["Timer"]["OnUnitActiveSec"] == "1min"
    assert timer["Install"]["WantedBy"] == "timers.target"
    # Reads the same env as the daemon, so both resolve the same DAEMON_HEARTBEAT_* settings.
    assert "EnvironmentFile=${PROJECT_ROOT}/.env" in _unit_text(HEARTBEAT_SERVICE)


def test_the_checker_interval_is_well_inside_the_default_stale_threshold():
    """A check every minute against a 300 s threshold: a dead daemon pages within ~6 minutes."""
    from shared import heartbeat

    assert heartbeat.DEFAULT_INTERVAL_SECONDS * 3 < heartbeat.DEFAULT_STALE_SECONDS
    assert heartbeat.DEFAULT_STALE_SECONDS >= 120


def test_the_script_tells_the_operator_how_to_enable_the_timer():
    script = _script()
    assert "systemctl enable --now trading-daemon-heartbeat.timer" in script
    for unit in (ALERT_TEMPLATE, HEARTBEAT_SERVICE, HEARTBEAT_TIMER):
        assert f'echo "  /etc/systemd/system/{unit}"' in script


def test_the_operators_test_alert_command_names_an_instance_the_notifier_accepts():
    """``OnFailure=trading-alert@%n.service`` makes the instance ``<unit>.service``.

    The test command the script prints must reach the notifier with the same shape:
    ``systemctl start trading-alert@trading-daemon.service`` has the instance
    ``trading-daemon`` (the ``.service`` is the template's own suffix), which the
    notifier rejects as not a unit name (exit 2) - the operator would "test" nothing.
    """
    from scripts.ops.notify_unit_failure import valid_unit_name

    commands = re.findall(r"systemctl start (trading-alert@\S+)", _script())
    assert commands, "setup_services.sh prints no test-alert command"
    for command in commands:
        assert command.endswith(".service")
        instance = command.removeprefix("trading-alert@").removesuffix(".service")
        assert valid_unit_name(instance), f"{command!r} passes {instance!r} to the notifier"
        # ... which is what OnFailure= hands over for the real daemon unit.
        assert instance == "trading-daemon.service"


def test_the_runbook_uses_the_same_test_alert_command_as_the_script():
    runbook = (ROOT / "docs" / "live-deploy-runbook.md").read_text(encoding="utf-8")
    assert "systemctl start trading-alert@trading-daemon.service.service" in runbook
    assert "systemctl start trading-alert@trading-daemon.service " not in runbook


def _timer_seconds(value: str) -> float:
    match = re.fullmatch(r"(\d+)(s|min)", value.strip())
    assert match, f"unsupported timer value {value!r}"
    return int(match.group(1)) * (60 if match.group(2) == "min" else 1)


def test_the_first_heartbeat_check_waits_out_the_daemons_startup_and_the_stale_threshold():
    """A pre-reboot heartbeat file is hours old; checking before the daemon has had time to
    migrate and beat would page "daemon is dead" (and recover) on every reboot."""
    from shared import heartbeat

    first_check = _timer_seconds(_parsed(HEARTBEAT_TIMER)["Timer"]["OnBootSec"])
    assert first_check > heartbeat.DEFAULT_STALE_SECONDS


def test_the_script_warns_when_no_alert_webhook_is_configured():
    """With the start limit in place a crash loop ends ``failed``; without a webhook that
    ends silently, so the operator is told at install time."""
    assert "WARNING: OPS_ALERT_WEBHOOK_URL is not set" in _script()
