"""CI runs the suite in parts; together the parts must run every test once.

Losing a file here would be silent: each part stays green and nothing reports
that a test never ran. These tests pin the split itself and the way
``ci.yml`` uses it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.ci import pytest_split
from tests.conftest import sandboxed_env

ROOT = Path(__file__).resolve().parents[1]


def _jobs() -> dict[str, dict]:
    path = ROOT / ".github" / "workflows" / "ci.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def _step(job: str, name: str) -> dict:
    [step] = [s for s in _jobs()[job]["steps"] if s.get("name") == name]
    return step


# --- the split -------------------------------------------------------------


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable, "-m", "pytest", "--collect-only", "-q",
            "-p", "no:cacheprovider", "-p", "scripts.ci.pytest_split", *args,
        ],
        cwd=root,
        env=sandboxed_env(PYTHONPATH=str(ROOT)),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _collect(root: Path, *args: str) -> list[str]:
    result = _run(root, *args)
    # 5: this part got no file, which a split of a few files can produce.
    assert result.returncode in (0, 5), result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if "::" in line]


def test_the_parts_together_collect_every_test_once(tmp_path: Path) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    package = tmp_path / "tests" / "package"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    # Marks what it collects, so a part that does not load it reports other ids.
    (package / "conftest.py").write_text(
        "def pytest_generate_tests(metafunc):\n"
        "    metafunc.fixturenames.append('marker')\n"
        "    metafunc.parametrize('marker', [None], ids=['conftest'])\n",
        encoding="utf-8",
    )
    body = "def test_one(): pass\ndef test_two(): pass\n"
    for number in range(12):
        folder = package if number % 3 == 0 else tmp_path / "tests"
        (folder / f"test_file_{number}.py").write_text(body, encoding="utf-8")

    parts = [_collect(tmp_path, "--ci-split", f"{part}/3") for part in (1, 2, 3)]

    assert sum(1 for part in parts if part) > 1, "nothing was split"
    assert sorted(test for part in parts for test in part) == sorted(_collect(tmp_path))
    assert len([test for part in parts for test in part]) == 24
    assert sum(test.endswith("[conftest]") for part in parts for test in part) == 8


def test_slow_files_are_spread_by_their_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pytest_split, "SLICE_FILES", frozenset({"tests/test_slice.py"}))
    monkeypatch.setattr(
        pytest_split,
        "SLOW_FILES",
        {"tests/test_slice.py": 50.0, "tests/test_a.py": 100.0, "tests/test_b.py": 60.0},
    )
    # The slice file is fixed to part 1, so the longest other file goes to part
    # 2 and the next one to part 1, which has less work by then.
    assert pytest_split.part_for("tests/test_slice.py", 2) == 1
    assert pytest_split.part_for("tests/test_a.py", 2) == 2
    assert pytest_split.part_for("tests/test_b.py", 2) == 1


def test_listed_files_exist() -> None:
    for path in {*pytest_split.SLOW_FILES, *pytest_split.SLICE_FILES}:
        assert (ROOT / path).is_file(), f"{path} was renamed or removed; update pytest_split.py"


@pytest.mark.parametrize("value", ["", "0/3", "4/3", "1", "1/0", "a/b", "1/3/5", "-1/3"])
def test_a_malformed_split_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        pytest_split.parse_split(value)


def test_a_malformed_split_stops_the_run(tmp_path: Path) -> None:
    """Ignoring it would make every part run the whole suite, or nothing."""
    (tmp_path / "test_file.py").write_text("def test_one(): pass\n", encoding="utf-8")

    result = _run(tmp_path, "--ci-split", "4/3")

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "part 4 does not exist" in result.stderr


def test_the_real_slice_tests_run_where_the_slice_is() -> None:
    for total in (1, 2, 5, 8):
        path = "tests/test_differential_reference_strategies.py"
        assert pytest_split.part_for(path, total) == pytest_split.SLICE_PART


# --- ci.yml ----------------------------------------------------------------


def test_the_matrix_runs_every_part() -> None:
    matrix = _jobs()["tests"]["strategy"]["matrix"]
    assert set(matrix) == {"part"}, "another matrix axis would change strategy.job-total"
    parts = matrix["part"]
    assert parts == list(range(1, len(parts) + 1))
    command = _step("tests", "Tests")["run"]
    assert "--ci-split ${{ matrix.part }}/${{ strategy.job-total }}" in command


def test_only_the_duplicate_gate_run_is_left_out_of_the_parts() -> None:
    """`test_full_roster` runs scripts/gate-tests.sh, which the gates job runs as well.

    Leaving it out is safe only while that step runs the whole script and can fail the
    required check, so both halves are pinned together.
    """
    duplicate = "tests/test_gate_tests_harness.py::test_full_roster"
    command = _step("tests", "Tests")["run"].split()
    deselected = [
        word.partition("=")[2] or following
        for word, following in zip(command, [*command[1:], ""], strict=True)
        if word.partition("=")[0] == "--deselect"
    ]
    assert deselected == [duplicate]
    path, _, name = duplicate.partition("::")
    # A renamed test would no longer be left out, and the parts would be slow again.
    assert f"def {name}(" in (ROOT / path).read_text(encoding="utf-8")

    gates = _step("gates", "Harness gates")
    assert gates["run"].split()[-2:] == ["bash", "scripts/gate-tests.sh"]
    assert "if" not in gates and "continue-on-error" not in gates
    assert "if" not in _jobs()["gates"]


def test_a_test_file_left_out_of_the_parts_is_a_gate_of_its_own() -> None:
    """The gates job runs these files whole; leaving any other file out would lose it.

    ``-k``, ``-m``, ``::`` or ``--deselect`` on the gate would run only part of the file,
    so such a gate does not entitle the parts to skip it.
    """
    command = _step("tests", "Tests")["run"].split()
    ignored = {word.partition("=")[2] for word in command if word.startswith("--ignore=")}
    ignored.remove("tests/strategies")  # run by the "Strategy tests" step
    script = (ROOT / "scripts" / "gate-tests.sh").read_text(encoding="utf-8")
    whole_files = set(
        re.findall(
            r'^run_one "[^"]+" \\\n'
            r'    "\$PYTHON" -m pytest -q -p no:cacheprovider (tests/\S+\.py)$(?! \\)',
            script,
            flags=re.MULTILINE,
        )
    )
    assert ignored == whole_files
    assert ignored, "the pattern above no longer matches the gate script"
    for path in ignored:
        assert (ROOT / path).is_file()
        assert path not in pytest_split.SLOW_FILES, "the parts would balance for absent work"


def test_the_gate_run_and_the_parts_select_the_same_tests_of_a_shared_file() -> None:
    """The parts pass ``-m "not slow"`` and the gates do not, so nothing may get lost."""
    assert '-m "not slow"' in _step("tests", "Tests")["run"]
    script = (ROOT / "scripts" / "gate-tests.sh").read_text(encoding="utf-8")
    assert " -m \"" not in script


def test_the_skip_report_reads_every_part() -> None:
    command = _step("python", "Skip report")["run"]
    assert "--require-broker-contracts" in command, "nothing else notices broker-fake tests that never ran"
    named = re.findall(r"junit/(\S+\.xml)", command)
    parts = _jobs()["tests"]["strategy"]["matrix"]["part"]
    assert sorted(named) == sorted([*(f"pytest-junit-{n}.xml" for n in parts), "strategy-junit.xml"])


def test_the_slice_is_downloaded_where_its_tests_run() -> None:
    condition = f"matrix.part == {pytest_split.SLICE_PART}"
    for name in (
        "Restore the differential slice raw days",
        "Restore the differential real-data slice",
        "Fetch the differential real-data slice",
    ):
        assert _step("tests", name)["if"] == condition


def test_the_required_check_waits_for_every_python_job() -> None:
    jobs = _jobs()
    required = jobs["python"]
    # The ruleset on main requires this check by name.
    assert required["name"] == "Python ubuntu-latest"
    # Without always() a failed job would skip this one, and GitHub counts a
    # skipped required check as passed.
    assert required["if"] == "always()"
    python_jobs = {key for key, job in jobs.items() if job["name"].startswith("Python")}
    assert set(required["needs"]) == python_jobs - {"python"}
    for key in python_jobs:
        assert not jobs[key].get("continue-on-error"), key


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")
@pytest.mark.parametrize(
    ("results", "passes"),
    [
        (["success", "success"], True),
        (["success", "failure"], False),
        (["success", "cancelled"], False),
        (["success", "skipped"], False),
        ([], False),
    ],
)
def test_the_required_check_fails_unless_every_job_succeeded(
    results: list[str], passes: bool
) -> None:
    script = _step("python", "Every Python job succeeded")["run"]
    needs = {f"job{n}": {"result": result, "outputs": {}} for n, result in enumerate(results)}
    completed = subprocess.run(
        # The shell GitHub uses for a `run:` step without an explicit shell.
        ["bash", "-e", "-c", script],
        env=sandboxed_env(RESULTS=json.dumps(needs)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (completed.returncode == 0) is passes, completed.stdout + completed.stderr
