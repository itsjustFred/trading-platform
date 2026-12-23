"""The MT5 tester ini must not name a real trade server (#760).

The tester only starts with a login, password and server in ``[Common]``. With
a real server the terminal signs in there with the placeholder login on every
run. The ini is written in ``.github/workflows/backtest-mt5.yml`` and runs on
Windows only, so its lines are checked here.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "backtest-mt5.yml"


def _tester_step() -> str:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["mt5"]["steps"]
    return next(s["run"] for s in steps if s.get("name") == "Run tester for each parity run")


def test_the_tester_ini_names_no_real_server() -> None:
    assert re.findall(r"^\s*'Server=([^']*)'", _tester_step(), flags=re.M) == ["Offline"]


def test_the_tester_ini_still_configures_an_account() -> None:
    body = _tester_step()
    assert '"Login=$env:TESTER_LOGIN"' in body
    assert "'Password=placeholder'" in body
