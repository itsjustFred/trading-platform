"""Run one CI part of the test suite as several pytest processes side by side.

A hosted runner has four cores, and one pytest process uses one of them. The
suite must not run in parallel inside one checkout (the broker contract tests
and the isolation guard refuse it), so every lane gets a full copy of the checkout and its own
temporary directory, and runs an ordinary serial pytest there. That is the same
separation the parts have on their own runners.

``python -m scripts.ci.pytest_lanes --lanes 4 --junitxml report.xml -- <pytest args>``

The lanes' JUnit reports are merged into one. The exit status is 0 only if every
lane exited 0 and wrote its report; a lane that found no test counts as failed,
because then the split is broken.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: Not part of the checkout: the interpreter is used from where it is, and the
#: tests get the slice cache by absolute path.
NOT_COPIED = shutil.ignore_patterns(".venv", ".cache", "__pycache__")


def _has_testcase(report: Path) -> bool:
    """Whether *report* is a readable JUnit file holding at least one testcase."""
    if not report.is_file():
        return False
    try:
        return next(ET.parse(report).getroot().iter("testcase"), None) is not None
    except ET.ParseError:
        return False


def merge_reports(reports: Sequence[Path], merged: Path) -> None:
    """Write the test suites of all *reports* into one JUnit file."""
    root = ET.Element("testsuites", {"name": "pytest tests"})
    for report in reports:
        parsed = ET.parse(report).getroot()
        suites = list(parsed.iter("testsuite"))
        if not suites:
            raise ValueError(f"{report} contains no test suite")
        if not list(parsed.iter("testcase")):
            raise ValueError(f"{report} contains no testcase")
        root.extend(suites)
    ET.ElementTree(root).write(merged, encoding="utf-8", xml_declaration=True)


def run_lanes(source: Path, work: Path, lanes: int, args: Sequence[str], junitxml: Path) -> int:
    """Run *args* split over *lanes* copies of *source* below *work*."""
    processes = []
    for lane in range(1, lanes + 1):
        home = work / f"lane-{lane}"
        checkout, tmp = home / "checkout", home / "tmp"
        tmp.mkdir(parents=True)
        shutil.copytree(source, checkout, symlinks=True, ignore=NOT_COPIED)
        report, log = home / "junit.xml", home / "log.txt"
        command = [
            sys.executable, "-m", "pytest", *args,
            "--ci-lane", f"{lane}/{lanes}", f"--junitxml={report}",
        ]
        with log.open("wb") as output:
            process = subprocess.Popen(
                command,
                cwd=checkout,
                env={**os.environ, "TMPDIR": str(tmp)},
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        processes.append((lane, process, report, log))

    started = time.monotonic()
    failed = []
    for lane, process, report, log in processes:
        status = process.wait()
        print(f"\n=== lane {lane}/{lanes}: exit {status}", flush=True)
        sys.stdout.write(log.read_text(encoding="utf-8", errors="replace"))
        if status != 0 or not _has_testcase(report):
            failed.append(lane)
    print(f"\n{lanes} lanes, {time.monotonic() - started:.0f} s, failed: {failed or 'none'}")
    # Also after a failure: the report names the tests that failed.
    written = [report for _, _, report, _ in processes if _has_testcase(report)]
    if written:
        merge_reports(written, junitxml)
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lanes", type=int, required=True)
    parser.add_argument("--junitxml", type=Path, required=True)
    parser.add_argument("pytest_args", nargs="+", help="after --, passed to every lane")
    args = parser.parse_args(argv)
    if args.lanes < 1:
        parser.error("--lanes must be at least 1")
    with tempfile.TemporaryDirectory(prefix="ci-lanes-") as work:
        return run_lanes(ROOT, Path(work), args.lanes, args.pytest_args, args.junitxml)


if __name__ == "__main__":
    sys.exit(main())
