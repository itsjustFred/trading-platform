"""All custom symbols are imported in one terminal launch (#729).

Each symbol must still be judged by its own status file. The import script and
the workflow step run on Windows only, so those two are checked as text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from tools.mt5_ci.check_import_status import import_failures, main

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "backtest-mt5.yml"
MQ5 = REPO_ROOT / "tools" / "mt5_ci" / "ImportCustomSymbol.mq5"

MANIFEST = {
    "symbols": [
        {"custom_symbol": "EURUSD_CI", "params": "EURUSD_CI.txt", "bars": 10},
        {"custom_symbol": "XAUUSD_CI", "params": "XAUUSD_CI.txt", "bars": 20},
    ]
}
OK_EUR = "OK EURUSD_CI bars=10 first=2024.01.01 22:00 last=2024.01.02 22:00 replaced=10"
OK_XAU = "OK XAUUSD_CI bars=20 first=2025.01.01 23:00 last=2025.01.02 23:00 replaced=20"


def _write(status_dir: Path, **statuses: str) -> Path:
    status_dir.mkdir(exist_ok=True)
    for name, text in statuses.items():
        (status_dir / f"{name}.txt").write_text(text, encoding="ascii")
    return status_dir


def test_every_symbol_with_its_own_ok_status_passes(tmp_path: Path) -> None:
    assert import_failures(MANIFEST, _write(tmp_path, EURUSD_CI=OK_EUR, XAUUSD_CI=OK_XAU)) == []


@pytest.mark.parametrize(
    ("xau_status", "expected"),
    [
        (None, "XAUUSD_CI: import script wrote no status"),
        ("", "XAUUSD_CI: empty status"),
        ("FAIL no bars parsed from x.csv", "XAUUSD_CI: FAIL no bars parsed from x.csv"),
        # The result of the symbol before it is not a result for this one.
        (OK_EUR, f"XAUUSD_CI: {OK_EUR}"),
        ("OK XAUUSD_CI2 replaced=20", "XAUUSD_CI: OK XAUUSD_CI2 replaced=20"),
        # Fewer bars than exported: the tester would run on a short history.
        (
            "OK XAUUSD_CI bars=20 replaced=2",
            "XAUUSD_CI: expected 20 bars, got: OK XAUUSD_CI bars=20 replaced=2",
        ),
    ],
)
def test_one_bad_symbol_fails_and_is_named(
    tmp_path: Path, xau_status: str | None, expected: str
) -> None:
    status_dir = _write(tmp_path, EURUSD_CI=OK_EUR)
    if xau_status is not None:
        _write(status_dir, XAUUSD_CI=xau_status)
    assert import_failures(MANIFEST, status_dir) == [expected]


@pytest.mark.parametrize("manifest", [{}, {"symbols": []}])
def test_an_empty_manifest_is_not_a_pass(tmp_path: Path, manifest: dict[str, object]) -> None:
    assert import_failures(manifest, tmp_path) == ["the manifest lists no symbols"]


def test_the_exit_code_fails_the_job(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = tmp_path / "symbols.json"
    manifest.write_text(json.dumps(MANIFEST), encoding="utf-8")
    status_dir = _write(tmp_path / "status", EURUSD_CI=OK_EUR)
    argv = ["--manifest", str(manifest), "--status-dir", str(status_dir), "--root", str(tmp_path)]
    assert main(argv) == 1
    assert "FAIL XAUUSD_CI" in capsys.readouterr().err
    _write(status_dir, XAUUSD_CI=OK_XAU)
    assert main(argv) == 0
    assert main([*argv[:-1], str(status_dir)]) == 2


def test_the_workflow_starts_the_import_terminal_once() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["mt5"]["steps"]
    step = next(s["run"] for s in steps if s.get("name") == "Create custom symbols")
    loops = re.findall(r"^foreach .*?^\}", step, flags=re.S | re.M)
    assert loops
    assert not any("Start-Process" in loop for loop in loops)
    launch = step.index("Start-Process")
    assert step.count("Start-Process") == 1
    # Old status files are gone before the launch, the check comes after it.
    assert step.index("Remove-Item -Path $filesDir -Recurse") < launch
    assert launch < step.index("tools.mt5_ci.check_import_status")
    assert "if ($checkExit -ne 0) { throw" in step
    assert "if (-not $finished) { throw" in step


def test_the_import_script_writes_one_status_per_params_file() -> None:
    code = re.sub(r"\s+", "", re.sub(r"//[^\n]*", "", MQ5.read_text(encoding="utf-8")))
    on_start = code.split("voidOnStart()", 1)[1]
    loop = re.search(r"do\{(.*?)\}while\(FileFindNext\(search,name\)\);", on_start)
    assert loop
    assert r'stringstatus=ImportSymbol(InpParamsDir+"\\"+name);' in loop.group(1)
    assert r'WriteStatus(InpStatusDir+"\\"+name,status)' in loop.group(1)
    # Closing the terminal in the loop or the import would drop the symbols after it.
    assert "TerminalClose" not in loop.group(1)
    assert "TerminalClose" not in code.split("stringImportSymbol(", 1)[1].split("voidOnStart()")[0]
