"""Every live-deployment setting the frontend sends has a backend reader.

``frontend/src/lib/deploymentSettings.ts`` turns the deployment form into the
free-form ``settings`` object of ``POST /api/live/deployments``. An unknown key
is not refused there, so a key renamed on one side only would silently drop a
risk limit the operator confirmed. This pins each ``settingKey`` to a backend
module that reads it under that exact name.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SETTINGS_TS = REPO / "frontend" / "src" / "lib" / "deploymentSettings.ts"
BACKEND_PACKAGES = ("risk", "live_runner", "shared")


def _frontend_setting_keys() -> set[str]:
    return set(re.findall(r'settingKey:\s*"([a-z0-9_]+)"', SETTINGS_TS.read_text(encoding="utf-8")))


def _backend_source() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for package in BACKEND_PACKAGES
        for path in sorted((REPO / package).rglob("*.py"))
    )


def test_the_frontend_declares_deployment_settings():
    # Guards the regex: a reformatted table must not make the contract vacuous.
    assert len(_frontend_setting_keys()) >= 20


def test_every_frontend_deployment_setting_has_a_backend_reader():
    source = _backend_source()
    unread = sorted(
        key
        for key in _frontend_setting_keys()
        if f'"{key}"' not in source and f"'{key}'" not in source
    )
    assert unread == [], f"frontend sends settings no backend module reads: {unread}"
