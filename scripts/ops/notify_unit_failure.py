"""Alert the operator that a systemd unit entered the ``failed`` state (#304).

Run by the templated ``trading-alert@.service`` that every platform unit names in
``OnFailure=`` (``scripts/setup_services.sh``)::

    python -m scripts.ops.notify_unit_failure trading-daemon.service

systemd starts ``OnFailure=`` units only when a unit ends in ``failed`` for good:
not on each crash that ``Restart=`` absorbs, but when a start limit is hit
(``StartLimitBurst`` within ``StartLimitIntervalSec``, which the generated units set
so a restart loop is reachable at all) or when a non-restarting exit lands
(``RestartPreventExitStatus=5``, a unit without ``Restart=``).

The alert goes through ``shared.alerts.send_alert_once``, the same sink and Discord
body the daemon uses, synchronously and with a timeout, so a hung webhook cannot hold
the unit open.

What the alert carries - and, deliberately, only this:

- the unit name (validated against systemd's own unit-name alphabet before it reaches
  any command line);
- the host name;
- the values of the allowlisted ``systemctl show`` properties in :data:`SHOW_PROPERTIES`
  (``Result`` names the cause, e.g. ``exit-code`` or ``start-limit-hit``).

It never reads the unit's environment, command line or journal: those can hold the
database URL, broker credentials or account ids. The operator is pointed at
``journalctl`` instead.

Exit codes: 0 alert sent, or alerting is disabled (no ``OPS_ALERT_WEBHOOK_URL``);
1 the alert could not be delivered; 2 the unit name is not a valid systemd unit name.
"""

from __future__ import annotations

import argparse
import re
import socket
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from shared.alerts import (
    ONESHOT_DISABLED,
    ONESHOT_SENT,
    AlertBackend,
    send_alert_once,
)

#: The only ``systemctl show`` properties that are read into the alert.
SHOW_PROPERTIES: tuple[str, ...] = (
    "Result",
    "ActiveState",
    "SubState",
    "ExecMainStatus",
    "ExecMainCode",
    "NRestarts",
)
SYSTEMCTL_TIMEOUT_SECONDS = 5.0
ALERT_MARKER = "systemd_unit_failed"

EXIT_OK = 0
EXIT_DELIVERY_FAILED = 1
EXIT_BAD_UNIT = 2

#: A systemd unit name: ASCII letters, digits and ``:-_.\@``, with a unit-type suffix.
_UNIT_NAME_RE = re.compile(
    r"^[A-Za-z0-9:_.\\@-]{1,200}\.(?:service|socket|timer|target|mount|path|scope|slice)$"
)

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def valid_unit_name(unit: str) -> bool:
    return bool(_UNIT_NAME_RE.fullmatch(unit))


def collect_unit_facts(unit: str, *, runner: Runner = subprocess.run) -> dict[str, str]:
    """The allowlisted ``systemctl show`` properties of ``unit``.

    A systemctl that is missing, slow or failing yields ``{"systemctl": "unavailable"}``
    instead of an exception: the unit failed either way, and the alert must still go out.
    """
    try:
        completed = runner(
            [
                "systemctl",
                "show",
                "--no-pager",
                "-p",
                ",".join(SHOW_PROPERTIES),
                "--",
                unit,
            ],
            capture_output=True,
            text=True,
            timeout=SYSTEMCTL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {"systemctl": "unavailable"}
    if completed.returncode != 0:
        return {"systemctl": "unavailable"}
    facts: dict[str, str] = {}
    for line in str(completed.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and key in SHOW_PROPERTIES:
            facts[key] = value.strip()
    return facts


def build_alert(unit: str, facts: Mapping[str, str], *, host: str) -> dict[str, Any]:
    result = facts.get("Result")
    reason = f" (Result={result})" if result else ""
    return {
        "service": "systemd",
        "level": "CRITICAL",
        "location": unit,
        "message": (
            f"systemd unit {unit} entered the failed state{reason}. "
            f"Inspect with: journalctl -u {unit} -n 100 --no-pager"
        ),
        "data": {"alert": ALERT_MARKER, "unit": unit, "host": host, **facts},
        "alert": ALERT_MARKER,
    }


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    runner: Runner = subprocess.run,
    backend: AlertBackend | None = None,
    host: str | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Alert that a systemd unit failed.")
    parser.add_argument("unit", help="the failed unit's name (systemd passes %%i / %%n)")
    unit = parser.parse_args(argv).unit
    if not valid_unit_name(unit):
        print("refusing: argument is not a valid systemd unit name", file=sys.stderr)
        return EXIT_BAD_UNIT

    facts = collect_unit_facts(unit, runner=runner)
    alert = build_alert(unit, facts, host=host if host is not None else socket.gethostname())
    outcome = send_alert_once(
        alert, dedup_key=f"{ALERT_MARKER}:{unit}", env=env, backend=backend
    )
    if outcome == ONESHOT_SENT:
        print(f"alert sent for failed unit {unit}")
        return EXIT_OK
    if outcome == ONESHOT_DISABLED:
        print(f"unit {unit} failed; alerting is disabled (OPS_ALERT_WEBHOOK_URL unset)")
        return EXIT_OK
    print(f"unit {unit} failed and the alert could not be delivered", file=sys.stderr)
    return EXIT_DELIVERY_FAILED


if __name__ == "__main__":
    sys.exit(main())
