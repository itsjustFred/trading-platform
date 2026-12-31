"""The backtest entry points import without collections and exempt what they loaded."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env

ROOT = Path(__file__).resolve().parents[1]

_PROBE = """
import argparse, gc, importlib, json, runpy, sys
collections = []
gc.collect()
at_start = gc.get_freeze_count()  # CPython keeps a few hundred of its own
def note(phase, info):
    if phase == "start" and info["generation"] == 2:  # a full collection
        collections.append(gc.get_freeze_count())
gc.callbacks.append(note)
seen = {}
def parse(self, *args, **kwargs):  # the first thing either entry point does
    seen["enabled"] = gc.isenabled()
    seen["frozen"] = gc.get_freeze_count() - at_start
    seen["before"] = collections.count(at_start)
    raise SystemExit(0)
argparse.ArgumentParser.parse_args = parse
module, how = sys.argv[1:]
sys.argv = [module]
try:
    if how == "command":
        runpy.run_module(module, run_name="__main__")
    else:
        importlib.import_module(module)
except SystemExit:
    pass
seen.setdefault("enabled", gc.isenabled())
seen.setdefault("frozen", gc.get_freeze_count() - at_start)
print(json.dumps(seen))
"""


def _probe(module: str, how: str) -> dict:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, module, how],
        cwd=ROOT, env=sandboxed_env(), capture_output=True, text=True, timeout=120, check=True,
    )
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("module", ["runner.cli", "runner.job_viewer"])
def test_a_command_exempts_what_it_imported(module):
    seen = _probe(module, "command")
    assert seen["enabled"] is True
    assert seen["frozen"] > 50_000
    assert seen["before"] == 0


@pytest.mark.parametrize("module", ["runner.cli", "runner.job_viewer"])
def test_an_importer_keeps_its_own_collector_settings(module):
    assert _probe(module, "import") == {"enabled": True, "frozen": 0}
