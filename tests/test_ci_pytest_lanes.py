"""The lanes of a CI part together run every test of the part once, and a red lane is seen.

A lost file or a swallowed exit status would be silent: the job stays green
although tests failed or never ran.
"""

from __future__ import annotations

import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

from scripts.ci import pytest_lanes, pytest_split
from tests.conftest import sandboxed_env

ROOT = Path(__file__).resolve().parents[1]


def _test_files() -> list[str]:
    return [p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("test_*.py")]


@pytest.mark.parametrize("total", [4, 5])
def test_every_file_of_a_part_is_in_one_lane_and_no_lane_is_empty(total: int) -> None:
    parts: dict[int, list[str]] = {}
    for path in _test_files():
        parts.setdefault(pytest_split.part_for(path, total), []).append(path)
    for part, members in parts.items():
        lanes = [pytest_split.lane_for(path, part, total, 4) for path in members]
        # With 4 parts, the hash that chose the part would put all its files into one lane.
        assert set(lanes) == {1, 2, 3, 4}, part
        assert max(lanes.count(n) for n in (1, 2, 3, 4)) < len(members) / 2, part


def test_the_slow_files_of_a_part_are_spread_over_its_lanes(monkeypatch) -> None:
    slow = {f"tests/test_slow_{n}.py": 100.0 for n in range(8)}
    monkeypatch.setattr(pytest_split, "SLOW_FILES", slow)
    monkeypatch.setattr(pytest_split, "SLICE_FILES", frozenset())
    for part in (1, 2):
        members = [path for path in slow if pytest_split.part_for(path, 2) == part]
        assert sorted(pytest_split.lane_for(p, part, 2, 4) for p in members) == [1, 2, 3, 4]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A checkout with 12 test files that record where and how they ran."""
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (root / ".venv").mkdir()
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    for number in range(12):
        (root / "tests" / f"test_file_{number}.py").write_text(
            "import os, tempfile\n"
            "from pathlib import Path\n"
            "def test_place(record_property):\n"
            "    here = Path(__file__).resolve().parents[1]\n"
            "    assert Path.cwd() == here and not (here / '.venv').exists()\n"
            "    assert Path(tempfile.gettempdir()) == here.parent / 'tmp'\n"
            "    record_property('checkout', str(here))\n",
            encoding="utf-8",
        )
    return root


def _run(project: Path, tmp_path: Path, *args: str) -> tuple[int, Path, str]:
    """Run two lanes in a child: this process's guards must not reach the lanes."""
    merged = tmp_path / "merged.xml"
    work = tmp_path / "work"
    code = (
        "import sys; from pathlib import Path; from scripts.ci import pytest_lanes as p; "
        "sys.exit(p.run_lanes(Path(sys.argv[1]), Path(sys.argv[2]), 2, sys.argv[4:], "
        "Path(sys.argv[3])))"
    )
    result = subprocess.run(
        [
            sys.executable, "-c", code, str(project), str(work), str(merged),
            "-q", "-p", "no:cacheprovider", "-p", "scripts.ci.pytest_split", *args,
        ],
        cwd=ROOT,
        env=sandboxed_env(PYTHONPATH=str(ROOT)),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return result.returncode, merged, result.stdout + result.stderr


def _cases(report: Path) -> list[ET.Element]:
    return list(ET.parse(report).getroot().iter("testcase"))


def test_the_lanes_run_every_test_once_in_their_own_checkout(
    project: Path, tmp_path: Path
) -> None:
    status, merged, output = _run(project, tmp_path)

    assert status == 0, output
    cases = _cases(merged)
    assert len(cases) == len({case.get("classname") for case in cases}) == 12
    checkouts = {p.get("value") for case in cases for p in case.iter("property")}
    assert len(checkouts) == 2
    assert str(project) not in checkouts


def test_one_failing_test_fails_the_run_and_is_in_the_report(
    project: Path, tmp_path: Path
) -> None:
    (project / "tests" / "test_file_3.py").write_text("def test_bad(): assert 0\n", "utf-8")

    status, merged, output = _run(project, tmp_path)

    assert status == 1, output
    assert "test_bad" in output
    assert len([case for case in _cases(merged) if case.find("failure") is not None]) == 1
    assert len(_cases(merged)) == 12


def test_a_lane_without_tests_fails_the_run(project: Path, tmp_path: Path) -> None:
    for path in sorted((project / "tests").glob("test_*.py"))[1:]:
        path.unlink()

    status, _, output = _run(project, tmp_path)

    assert status == 1, output


def test_a_lane_that_dies_without_a_report_fails_the_run(project: Path, tmp_path: Path) -> None:
    (project / "tests" / "test_file_3.py").write_text(
        "import os\ndef test_exit(): os._exit(0)\n", encoding="utf-8"
    )

    status, _, output = _run(project, tmp_path)

    assert status == 1, output


@pytest.mark.parametrize("lanes", ["0", "-1"])
def test_a_run_without_lanes_is_refused(tmp_path: Path, lanes: str) -> None:
    """It would start nothing, find no failure and pass."""
    merged = str(tmp_path / "merged.xml")
    with pytest.raises(SystemExit) as refused:
        pytest_lanes.main(["--lanes", lanes, "--junitxml", merged, "--", "tests/test_x.py"])
    assert refused.value.code == 2


def test_a_report_without_a_suite_is_refused(tmp_path: Path) -> None:
    (tmp_path / "empty.xml").write_text("<testsuites/>", encoding="utf-8")
    with pytest.raises(ValueError, match="no test suite"):
        pytest_lanes.merge_reports([tmp_path / "empty.xml"], tmp_path / "merged.xml")


def test_a_report_without_a_testcase_is_refused(tmp_path: Path) -> None:
    # A lane that found no test counts as failed even if its suite element
    # survived; pytest exits 5 for that today, but the merge must not rely on it.
    (tmp_path / "empty.xml").write_text(
        "<testsuites><testsuite name='pytest' tests='0'/></testsuites>", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="no testcase"):
        pytest_lanes.merge_reports([tmp_path / "empty.xml"], tmp_path / "merged.xml")


def test_ci_uses_one_lane_per_core() -> None:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    [step] = [s for s in yaml.safe_load(text)["jobs"]["tests"]["steps"] if s.get("name") == "Tests"]
    own, _, passed_on = step["run"].partition(" -- ")
    assert "--junitxml pytest-junit-${{ matrix.part }}.xml" in own
    assert '--lanes "$(nproc)"' in own
    # A lane option in the arguments would override the one each lane gets.
    assert "--ci-lane" not in passed_on
    assert "--junitxml" not in passed_on
