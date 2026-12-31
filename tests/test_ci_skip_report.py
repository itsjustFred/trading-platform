"""Tests for scripts/ci/skip_report.py — the CI skip-visibility gate."""

from __future__ import annotations

import fnmatch
import importlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.skip_report import (
    ALLOWED_SKIPS,
    FAKES_TEST_MODULES,
    MUST_NOT_SKIP_PATTERNS,
    build_report,
    collect_skips,
    fakes_modules_not_run,
    is_allowed_skip,
    is_money_path,
    main,
    normalize_reason,
    parse_junit,
    violations,
)
from tests.conftest import sandboxed_env

# A contract test must live under tests/fakes: anywhere else its
# classname loses the ``fakes`` segment and, named differently, the
# leaf fallback too — the money-path gate would never see it. Any
# import spelling that reaches the fakes package counts.
_FAKES_IMPORT = re.compile(
    r"\bfrom\s+\.*(?:tests\.)?fakes(?=[.\s#]|$)"
    r"|\bimport\s+\.*(?:tests\.)?fakes(?=[.\s#]|$)"
    r"|\bfrom\s+tests\s+import\s+[^\n]*\bfakes\b",
    re.MULTILINE,
)


def _fakes_import_ban(rel: str, raw: str) -> str | None:
    """Why ``rel`` may not import the broker fakes, or ``None`` when allowed.

    The ban protects contract tests: one placed outside ``tests/fakes``
    loses the ``fakes`` segment and could skip ungated. A file that is
    already money-path by its own module name (e.g. the migrated
    ``tests.test_live_*`` consumers) is gated either way, so the import
    cannot hide a contract test there.
    """
    name = rel.rsplit("/", 1)[-1]
    if not (
        name.startswith("test_")
        and name.endswith(".py")
        and not rel.startswith("tests/fakes/")
        and _FAKES_IMPORT.search(raw)
    ):
        return None
    module_name = rel[: -len(".py")].replace("/", ".")
    if is_money_path(module_name):
        return None
    return (
        f"{rel} imports the broker fakes outside tests/fakes: "
        "its contract tests would lose money-path gating"
    )


def _junit(cases: list[tuple[str, str, str | None]]) -> str:
    """Minimal pytest JUnit XML. ``cases`` are (classname, name, reason|None)."""
    body = ""
    for classname, name, reason in cases:
        skipped = ""
        if reason is not None:
            skipped = f'<skipped type="pytest.skip" message="{reason}">detail</skipped>'
        body += (
            f'<testcase classname="{classname}" name="{name}" time="0.1">'
            f"{skipped}</testcase>"
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        f'<testsuite name="pytest" tests="{len(cases)}">{body}</testsuite>'
        "</testsuites>"
    )


def _write(tmp_path: Path, name: str, cases: list[tuple[str, str, str | None]]) -> Path:
    path = tmp_path / name
    path.write_text(_junit(cases), encoding="utf-8")
    return path


def test_parse_junit_collects_only_skipped_cases(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "junit.xml",
        [
            ("tests.test_a", "test_runs", None),
            ("tests.test_a", "test_skips", "no dataset"),
            ("tests.live_runner.test_x", "test_money", "boom"),
        ],
    )
    skipped = parse_junit(path)
    assert [t.label for t in skipped] == [
        "tests.test_a::test_skips",
        "tests.live_runner.test_x::test_money",
    ]
    assert skipped[0].reason == "no dataset"


def test_parse_junit_falls_back_to_element_text(tmp_path: Path) -> None:
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="tests.test_a" name="t">'
        '<skipped type="pytest.skip">Skipped: bare reason</skipped>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert test.reason == "bare reason"


def test_parse_junit_collection_skip_uses_name_as_module(tmp_path: Path) -> None:
    """A module skipped at collection has empty classname and the module path
    in ``name``; without the fallback the whole-module skip bypasses the gate.
    """
    # Build a real pytest JUnit file: a package tests/live_runner whose module
    # importorskips at module level, exactly like test_ctrader_live_fix.py.
    # The project dir is clean so pytest derives the module name
    # "tests.live_runner.test_ctrader_live_fix" the way the repo does.
    proj = tmp_path / "proj"
    pkg = proj / "tests" / "live_runner"
    pkg.mkdir(parents=True)
    # An ini file pins rootdir to proj so nodeids — and therefore the JUnit
    # ``name`` attribute — are "tests.live_runner.test_..." exactly as in the
    # real repo, whose rootdir is the checkout root.
    (proj / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (proj / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "test_ctrader_live_fix.py").write_text(
        "import pytest\n"
        "pytest.importorskip('definitely_missing_extra_xyz')\n"
        "def test_never_runs():\n"
        "    pass\n",
        encoding="utf-8",
    )
    # A passing sibling keeps pytest's exit code at 0 — an all-skipped run
    # exits 5 (NO_TESTS_COLLECTED), which is not what CI produces.
    (proj / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    pass\n", encoding="utf-8"
    )
    junit = proj / "junit.xml"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--junitxml={junit}",
            "tests",
        ],
        capture_output=True,
        text=True,
        cwd=proj,
        env=sandboxed_env(),
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert junit.is_file()

    (test,) = parse_junit(junit)
    assert test.module == "tests.live_runner.test_ctrader_live_fix"
    assert test.label == test.module  # no "::test" suffix for a module skip
    assert "could not import 'definitely_missing_extra_xyz'" in test.reason
    assert is_money_path(test.module)
    assert violations([test]) == [test]
    assert main([str(junit)]) == 1


def test_parse_junit_collection_skip_with_path_shaped_name(tmp_path: Path) -> None:
    """If a pytest version emits the module as a path instead of a dotted
    name, separators and ``.py`` are normalised so the money-path match
    still fires."""
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="" name="tests/live_runner/test_x.py">'
        '<skipped message="collection skipped">('
        "'tests/live_runner/test_x.py', 1, \"Skipped: could not import 'nope'\""
        ")</skipped></testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert test.module == "tests.live_runner.test_x"
    assert is_money_path(test.module)
    assert violations([test]) == [test]


def test_parse_junit_reads_namespaced_xml(tmp_path: Path) -> None:
    """A ``{ns}`` prefix on the tags must not make the parse vacuous."""
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite xmlns="http://example.com/junit">'
        '<testcase classname="tests.fakes.test_alpaca" name="t">'
        '<skipped type="pytest.skip" message="needs broker"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert violations([test]) == [test]


def test_the_skip_gate_itself_is_money_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A skip on this module would disable the deselection scan and every
    # other check the script performs — it must fail the gate loudly, and
    # by identity so dropping the pattern cannot reopen the hole.
    import scripts.ci.skip_report as skip_report

    assert is_money_path("tests.test_ci_skip_report")
    assert is_money_path("tests.test_ci_skip_report.TestGate")
    monkeypatch.setattr(skip_report, "MUST_NOT_SKIP_PATTERNS", ())
    assert skip_report.is_money_path("tests.test_ci_skip_report")


def test_an_xfail_on_the_gate_itself_is_a_violation(tmp_path: Path) -> None:
    # An expected failure on the gate's own tests would hide the scan
    # stopping — the carve-out covers the gate module like the fakes.
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="tests.test_ci_skip_report" name="t">'
        '<skipped type="pytest.xfail" message="flaky"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert violations([test]) == [test]


def test_parse_junit_xfail_is_not_a_violation(tmp_path: Path) -> None:
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="tests.test_risk_engine" name="t">'
        '<skipped type="pytest.xfail" message="known engine gap"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert test.kind == "pytest.xfail"
    assert violations([test]) == []
    report = build_report([test], [str(path)])
    assert "XFailed tests: 1" in report
    assert "### XFail by reason" in report


def test_xfail_type_spellings_are_pinned(tmp_path: Path) -> None:
    """Only the known xfail ``type`` spellings exempt a skip; a type that
    merely ends in ``xfail`` still counts as a violation."""
    path = tmp_path / "junit.xml"
    cases = "".join(
        f'<testcase classname="tests.live_runner.test_x" name="{name}">'
        f'<skipped type="{kind}">r</skipped></testcase>'
        for name, kind in (
            ("real_xfail", "pytest.xfail"),
            ("bare_xfail", "xfail"),
            ("upper_xfail", "PYTEST.XFAIL"),
            ("suffix_trap", "pytest.skip.xfail"),
            ("prefix_trap", "notxfail"),
        )
    )
    path.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
    skipped = parse_junit(path)
    assert [t.name for t in violations(skipped)] == [
        "suffix_trap",
        "prefix_trap",
    ]


def test_a_fakes_xfail_is_a_violation(tmp_path: Path) -> None:
    # An expected-failure on the broker fakes would hide the adapter
    # breakage their contract tests exist to catch.
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="tests.fakes.test_alpaca" name="t">'
        '<skipped type="pytest.xfail" message="flaky"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert violations([test]) == [test]


def test_a_fakes_helper_module_xfail_is_a_violation(tmp_path: Path) -> None:
    # ``tests.fakes`` gates by path segment, not only the contract-module
    # leaf set: a helper module's expected failure must not slip through
    # the xfail carve-out either.
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="tests.fakes.helpers" name="t">'
        '<skipped type="pytest.xfail" message="flaky"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert violations([test]) == [test]


def test_a_fakes_skip_is_a_violation_without_the_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tests.fakes`` is money-path by identity, not by regex.

    A cleanup that dropped the ``fakes`` entry from
    ``MUST_NOT_SKIP_PATTERNS`` must not let a fakes skip through: the
    module check stands on its own.
    """
    import scripts.ci.skip_report as skip_report

    monkeypatch.setattr(skip_report, "MUST_NOT_SKIP_PATTERNS", ())
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="tests.fakes.test_alpaca" name="t">'
        '<skipped type="pytest.skip" message="needs broker"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert violations([test]) == [test]


def test_a_dotless_classname_fails_closed(tmp_path: Path) -> None:
    # A JUnit classname with no dotted module (a future pytest shape that
    # drops the module path) cannot be proven safe: it classifies as
    # money-path and gets no xfail exemption.
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="TestBracket" name="t">'
        '<skipped type="pytest.xfail" message="flaky"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert test.module == "TestBracket"
    assert violations([test]) == [test]


def test_no_xfail_spelling_exempts_the_fakes(tmp_path: Path) -> None:
    """Every recognised xfail spelling must still flag ``tests.fakes``.

    Iterating the live ``_XFAIL_TYPES`` set means a spelling added later
    is exercised here automatically: the fakes carve-out must dominate
    whatever the set grows to contain.
    """
    import scripts.ci.skip_report as skip_report

    kinds = sorted(skip_report._XFAIL_TYPES)
    assert kinds, "the xfail spelling set must not be empty"
    cases = "".join(
        f'<testcase classname="tests.fakes.test_alpaca" name="t{i}">'
        f'<skipped type="{kind}" message="x"/></testcase>'
        for i, kind in enumerate(kinds)
    )
    path = tmp_path / "junit.xml"
    path.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
    skipped = parse_junit(path)
    assert violations(skipped) == skipped


def test_parse_junit_nodeid_shaped_classname(tmp_path: Path) -> None:
    # A ``::``-carrying classname keeps only its module part: the test
    # address is not part of the module the gate classifies.
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="tests/fakes/test_alpaca.py::TestBracket::test_x" name="t">'
        '<skipped type="pytest.skip" message="why"/></testcase></testsuite>',
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert test.module == "tests.fakes.test_alpaca"
    assert violations([test]) == [test]


def test_a_package_less_fakes_classname_xfail_is_a_violation(
    tmp_path: Path,
) -> None:
    # ``test_alpaca.TestBracket`` has a dot, so it is classifiable — the
    # leaf fallback in ``_is_fakes_module`` is what keeps its xfail a
    # violation rather than an exempted expected failure.
    path = tmp_path / "junit.xml"
    path.write_text(
        '<testsuite><testcase classname="test_alpaca.TestBracket" name="t">'
        '<skipped type="pytest.xfail" message="flaky"/>'
        "</testcase></testsuite>",
        encoding="utf-8",
    )
    (test,) = parse_junit(path)
    assert violations([test]) == [test]


def test_collect_skips_warns_on_missing_files(tmp_path: Path) -> None:
    present = _write(tmp_path, "a.xml", [("tests.test_a", "t", "why")])
    skipped, missing = collect_skips([present, tmp_path / "absent.xml"])
    assert len(skipped) == 1
    assert missing == [str(tmp_path / "absent.xml")]


def test_is_money_path_covers_live_runner_and_engine_tests() -> None:
    assert is_money_path("tests.live_runner.test_loss_breaker")
    assert is_money_path("tests.test_risk_engine.TestGrouping")
    assert is_money_path("tests.test_native_engine_everywhere")
    assert is_money_path("tests.test_live_daemon_sizing")
    assert is_money_path("tests.test_grid_canonical_stats")
    # The shared broker fakes' contract tests drive the real adapters; a skip
    # there must fail CI, so the classification is pinned here — including
    # the classname variants a different rootdir/import-mode can emit.
    assert is_money_path("tests.fakes.test_alpaca")
    assert is_money_path("tests.fakes.test_ctrader")
    assert is_money_path("fakes.test_alpaca")
    assert is_money_path("test_alpaca")
    # A class-based testcase appends the class to the classname.
    assert is_money_path("test_alpaca.TestBracket")
    # Every contract module on disk is gated even in a package-less
    # import mode — the leaf set is derived, not hand-maintained.
    fakes_test_dir = (
        Path(__file__).resolve().parents[1] / "tests" / "fakes"
    )
    # Recursive: a contract module in a subdirectory is discovered too.
    test_modules = {
        p.stem
        for pattern in ("test_*.py", "*_test.py")
        for p in fakes_test_dir.rglob(pattern)
    }
    # Exact set, not just non-empty: a renamed contract module (``test_x``
    # matching neither ``python_files`` pattern, or a move out of
    # tests/fakes) must fail here rather than slip past a vacuous subset
    # check. Adding
    # a broker fake is a deliberate act — update this set with it.
    assert test_modules == {
        "test_adapter_contract",
        "test_alpaca",
        "test_ctrader",
        "test_ctrader_reconcile_scan",
    }
    # The gated leaf set is exactly the contract modules: helper stems
    # (conftest, the fake modules themselves) must not join it — they are
    # covered by the ``fakes`` path segment instead, and a common helper
    # name would over-gate unrelated modules.
    assert set(FAKES_TEST_MODULES) == {
        "test_adapter_contract",
        "test_alpaca",
        "test_ctrader",
        "test_ctrader_reconcile_scan",
    }
    # Pin the pattern itself: dropping the fakes entry while keeping
    # is_money_path green for other modules would silently un-gate them.
    assert any("fakes" in p.pattern for p in MUST_NOT_SKIP_PATTERNS)
    # No allowed-skip pair may match the fakes either: a reason-scoped
    # exemption would let a flaky contract test skip silently.
    assert not any(
        module_pattern.search(module)
        for module_pattern, _reason in ALLOWED_SKIPS
        for module in (
            "tests.fakes.test_adapter_contract",
            "tests.fakes.test_alpaca",
            "tests.fakes.test_ctrader",
            "tests.fakes.test_ctrader_reconcile_scan",
        )
    )
    # The fakes carve-out in is_allowed_skip is an invariant, not a side
    # effect of the current pairs: no reason may exempt them. One verbatim
    # reason per ALLOWED_SKIPS pair — extend this list with the pairs.
    allowed_reasons = (
        "set TP_TEST_OHLCV_DIR=/data to run this real-data smoke test",
        "the differential real-data slice is missing at /x",
    )
    assert len(allowed_reasons) == len(ALLOWED_SKIPS)
    for module in (
        "tests.fakes.test_alpaca",
        "tests.fakes.test_ctrader",
        "fakes.test_alpaca",
        "test_alpaca",
        "test_alpaca.TestBracket",
    ):
        for reason in allowed_reasons:
            assert not is_allowed_skip(module, reason)
    # A pytest marker on a fakes test lets a negating ``-m`` expression
    # deselect it under ``-m "not <mark>"`` — invisible to the JUnit skip
    # gate — and ``collect_ignore`` hides it from collection outright.
    # ``parametrize`` cannot deselect, so it stays allowed; every other
    # ``pytest.mark.`` spelling is banned, ``slow`` included.
    fakes_root = Path(__file__).resolve().parents[1] / "tests" / "fakes"
    fakes_marker = re.compile(r"pytest\.mark\.(?!parametrize\b)")
    for path in sorted(fakes_root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        assert not fakes_marker.search(source), (
            f"{path.name} must not carry a pytest marker: a negating -m "
            "expression would deselect it before the skip report"
        )
        assert "collect_ignore" not in source, (
            f"{path.name} must not ignore collection: deselected tests "
            "never reach the skip report"
        )
    # Deselection can also come from outside tests/fakes: an --ignore, a
    # collect_ignore, a collection hook, a pytest-config knob or a
    # PYTEST_ADDOPTS aimed at the fakes would hide every contract test just
    # as thoroughly. Scan every tracked file — workflows, actions,
    # conftest.py at any depth, pytest/tox/nox/just config, scripts, env
    # files, docs — so a deselection cannot hide in a location the scan
    # does not enumerate. Two file-level rules apply, however far apart
    # the token and the target sit:
    #
    # 1. ``fakes`` gate: a file carrying both a deselection token and the
    #    word ``fakes`` fails — it names the fakes directly.
    # 2. Broad-root gate: a path-taking token followed by a root that
    #    covers tests/fakes without naming it (``tests``, ``tests/``,
    #    ``tests/*``, ``.``) fails, as do collection hooks near such a
    #    root, a ``testpaths`` that excludes ``tests``, and ``-k``/``-m``
    #    expressions in a file that runs pytest over the tests root
    #    (``-m`` only when the expression is not a ``not ...`` form,
    #    which keeps unmarked fakes selected).
    #
    # Option tokens need non-alphanumeric boundaries so ``-m`` inside
    # "in-memory" cannot match; ``python -m``/``-m pytest`` is excluded
    # because it is the interpreter flag, not a pytest markexpr.
    _OPTION_TOKENS = (
        "--ignore",
        "--deselect",
        "--ignore-glob",
        "--keyword",
        "--markexpr",
        "-k",
    )
    _WORD_TOKENS = (
        "PYTEST_ADDOPTS",
        "addopts",
        "norecursedirs",
        "python_files",
        "python_classes",
        "python_functions",
        "pytest_ignore_collect",
        "pytest_collection_modifyitems",
        "collect_ignore",
        "markexpr",
        "mark.slow",
    )

    def _bounded(token: str) -> re.Pattern[str]:
        return re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])"
        )

    fakes_gate_patterns = [_bounded(t) for t in _OPTION_TOKENS] + [
        # ``python -m pytest`` and ``-m pytest`` are the interpreter flag;
        # only a ``-m`` that is neither can be a pytest markexpr.
        re.compile(
            r"(?<![A-Za-z0-9])(?<!python )(?<!python3 )"
            r"-m(?![A-Za-z0-9])"
        ),
    ]
    fakes_gate_patterns += [
        re.compile(rf"(?<![\w]){re.escape(t)}(?![\w])") for t in _WORD_TOKENS
    ]

    # A root argument that covers tests/fakes: bare ``tests``, ``tests/``,
    # ``tests/*``, ``.`` or ``./`` — but not a deeper path like
    # ``tests/strategies``.
    _BROAD_ARG = r"(?<![\w./-])(?:\./)?(?:\.|tests)/?\*?(?![\w./-])"
    _GAP = r"[=\s\"'\[\]]{0,6}"
    _OPT_BOUND = r"(?<![\w-])(?:{})(?![\w-])"
    _PATH_TOKENS = (
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "norecursedirs",
        "python_files",
        "python_classes",
        "python_functions",
        "addopts",
        "PYTEST_ADDOPTS",
        "collect_ignore",
        "collect_ignore_glob",
    )
    _HOOK_TOKENS = ("pytest_ignore_collect", "pytest_collection_modifyitems")
    # Path tokens immediately followed by a broad root argument, in
    # either CLI (``--ignore=tests``) or ini (``norecursedirs = tests``)
    # spelling.
    broad_path_arg = re.compile(
        _OPT_BOUND.format("|".join(_PATH_TOKENS))
        + _GAP
        + _BROAD_ARG
    )
    # A deselection argument that reaches tests/fakes through a glob
    # instead of spelling it: ``--ignore=tests/f*``, ``tests/fa?es`` or
    # ``tests/[f]akes`` match the fakes directory without containing the
    # literal word, so neither the ``fakes`` gate nor ``_BROAD_ARG`` sees
    # them. fnmatch decides whether the argument pattern matches the
    # ``tests/fakes`` path, covering every glob spelling at once. ``=``
    # stays in the capture so ``PYTEST_ADDOPTS=--ignore=tests/f*`` still
    # yields ``tests/f*`` after splitting.
    _DESELECT_ARG = re.compile(
        _OPT_BOUND.format("|".join(_PATH_TOKENS))
        + _GAP
        + r"[\"']?([^\s\"'\]\),]+)"
    )

    def _arg_reaches_fakes(arg: str) -> bool:
        for piece in arg.split("="):
            piece = (
                piece.strip("\"'")
                .removeprefix("./")
                .rstrip("/")
            )
            if fnmatch.fnmatchcase("tests/fakes", piece):
                return True
        return False

    def _glob_arg_hit(collapsed: str) -> bool:
        return any(
            _arg_reaches_fakes(match.group(1))
            for match in _DESELECT_ARG.finditer(collapsed)
        )
    # ``testpaths`` is a space-separated path list: it must contain a root
    # that actually covers tests/fakes (``tests``, ``tests/fakes`` or the
    # repo root ``.``). ``tests/unit`` starts with ``tests`` but narrows
    # collection away from the fakes, so a prefix check is not enough —
    # compare whole tokens instead.
    _TESTPATHS_LINE = re.compile(r"(?<![\w])testpaths\s*=\s*(.+)")
    _TESTPATHS_TOKEN = re.compile(r"[^\s,\"'\[\]]+")
    _TESTPATHS_ROOTS = {"tests", "tests/fakes", "."}

    def _testpaths_excludes(text: str) -> bool:
        for line in text.splitlines():
            match = _TESTPATHS_LINE.search(line)
            if match is None:
                continue
            tokens = [
                token.rstrip("/")
                for token in _TESTPATHS_TOKEN.findall(match.group(1))
            ]
            tokens = [t for t in tokens if t and not t.startswith("#")]
            if tokens and not any(t in _TESTPATHS_ROOTS for t in tokens):
                return True
        return False
    has_pytest = re.compile(r"\bpytest\b")
    collection_hook = re.compile(
        rf"(?<![\w])(?:{'|'.join(_HOOK_TOKENS)})(?![\w])"
    )
    # A reference to the tests root in a position that can drive
    # collection: a ``pytest``/``testpaths`` argument (flags may sit
    # between), a quoted ``"tests"`` path literal, or ``pytest .``.
    # Prose mentions like "the tests write" or "ok`. The" cannot match.
    broad_ref = re.compile(
        r"(?:\bpytest\b|\btestpaths\b)[=\s\"'\[\]:A-Za-z0-9_./-]{0,60}?"
        r"(?:\./)?tests/?\*?(?![\w./-])"
        r"|[\"'](?:\./)?tests[\"']"
        r"|\bpytest\b\s*[\"']?\.(?![\w./-])"
    )
    # ``-k``/``--keyword`` can exclude fakes by name; ``-m``/``--markexpr``
    # can exclude them by selecting a marked subset (fakes carry no
    # markers, so a ``not ...`` expression keeps them selected). Marker
    # names are identifiers — a dotted argument is a ``python -m`` module,
    # not a markexpr — and the segment since the last command separator
    # must not name an interpreter (``python``, ``sys.executable`` …).
    # The alnum lookahead forces the gap to consume quotes so
    # ``-m "not slow"`` cannot backtrack into a match.
    keyword_token = re.compile(_OPT_BOUND.format("-k|--keyword") + _GAP)
    positive_markexpr = re.compile(
        _OPT_BOUND.format("-m|--markexpr")
        + r"[=\s\"']{0,4}(?=[A-Za-z0-9_])(?!not\b|pytest\b)"
        r"(?![A-Za-z0-9_]*\.)"
    )
    _COMMAND_SEP = re.compile(r"[;&|]+")
    _INTERPRETER = re.compile(r"python|executable", re.IGNORECASE)
    def _markexpr_hit(text: str) -> bool:
        for match in positive_markexpr.finditer(text):
            segment = _COMMAND_SEP.split(text[: match.start()])[-1]
            if not _INTERPRETER.search(segment):
                return True
        return False

    def _broad_hit(raw: str) -> bool:
        # Each pattern below needs one of these words, and most of the tracked
        # files hold none: look for them before running the patterns.
        if not any(
            token in raw for token in (*_PATH_TOKENS, *_HOOK_TOKENS, "testpaths")
        ):
            return False
        collapsed = re.sub(r"\s+", " ", raw)
        return (
            broad_path_arg.search(collapsed) is not None
            or _glob_arg_hit(collapsed)
            or _testpaths_excludes(raw)
            or (collection_hook.search(collapsed) is not None
                and broad_ref.search(collapsed) is not None)
        )

    # Only files that can drive the suite's own collection matter for the
    # expression check: a ``-k`` in a test file's throwaway subprocess or
    # a ``-m`` in unrelated tooling cannot deselect CI's run.
    _CONFIG_NAMES = {
        "Makefile", "makefile", "GNUmakefile", "justfile", "Justfile",
        "noxfile.py", "pytest.ini", "pyproject.toml", "setup.cfg",
        "tox.ini",
    }

    def _is_invocation_surface(rel: str) -> bool:
        name = rel.rsplit("/", 1)[-1]
        return (
            rel.startswith(".github/")
            or name == "conftest.py"
            or name in _CONFIG_NAMES
            or name.startswith(".env")
            or name.endswith((".sh", ".yml", ".yaml"))
            or (rel.startswith("scripts/") and name.endswith(".py"))
        )

    # Positive control: the patterns must fire on canonical deselection
    # spellings, or the file scan below could pass vacuously — and must
    # not fire on the interpreter flag, hyphenated prose, or a narrower
    # deselection like ``--ignore=tests/strategies``.
    for sample in (
        "pytest --ignore=tests",
        "pytest --ignore tests/",
        "pytest --deselect tests",
        "norecursedirs = tests",
        "collect_ignore = [\"tests\"]",
        "addopts = --ignore tests/*",
        "testpaths = strategies",
        "testpaths = tests/unit",
        "testpaths = tests/unit tests/integration",
        "pytest --ignore=tests/f*",
        "pytest --ignore tests/fa?es",
        "PYTEST_ADDOPTS=--ignore=tests/f*",
        "norecursedirs = tests/[f]akes",
        'def pytest_ignore_collect(path): pass  # "tests"',
    ):
        assert _broad_hit(re.sub(r"\s+", " ", sample)), sample
    for sample in (
        "pytest --ignore=tests/unit",
        "pytest --ignore=tests/strategies",
        "pytest --ignore=tests/fixtures",
        "pytest tests/f*",
        "addopts = -p no:randomly",
        "testpaths = tests",
        "testpaths = tests/fakes",
        "testpaths = tests/unit tests/fakes",
        "testpaths = .",
        'collect_ignore = ["tests/fixtures"]',
        "def pytest_ignore_collect(path): pass",
        "in-memory state, market-hours close",
    ):
        assert not _broad_hit(re.sub(r"\s+", " ", sample)), sample
    assert keyword_token.search('pytest -k "not full_roster" tests/x.py')
    assert _markexpr_hit('pytest -m "slow" tests')
    assert _markexpr_hit("pytest --markexpr=integration tests")
    assert not _markexpr_hit('pytest -m "not slow" tests')
    assert not _markexpr_hit("python -m pytest tests")
    assert not _markexpr_hit("python -m scripts.fetch_slice tests")
    assert not _markexpr_hit('run: "$PYTHON" -m ruff check')

    repo_root = Path(__file__).resolve().parents[1]
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        env=sandboxed_env(),
        check=True,
    ).stdout
    self_path = Path(__file__).resolve()
    # The split plugin has to use a collection hook. It cannot drop the fakes
    # unnoticed: CI's skip report fails unless every contract module ran in one
    # of the parts (``--require-broker-contracts``, pinned in test_ci_pytest_split.py).
    split_plugin = "scripts/ci/pytest_split.py"
    assert (repo_root / split_plugin).is_file()
    for rel in listing.split("\0"):
        if not rel:
            continue
        source_path = repo_root / rel
        if source_path.resolve() == self_path or not source_path.is_file():
            continue  # this file names every token; gitlinks are dirs
        raw = source_path.read_text(encoding="utf-8", errors="ignore")
        if "fakes" in raw and rel != split_plugin:
            collapsed = re.sub(r"\s+", " ", raw)
            assert not any(
                p.search(collapsed) for p in fakes_gate_patterns
            ), f"{rel} may deselect tests/fakes"
        assert not _broad_hit(raw), (
            f"{rel} may broadly deselect tests/fakes"
        )
        ban = _fakes_import_ban(rel, raw)
        assert ban is None, ban
        if _is_invocation_surface(rel):
            for line in raw.splitlines():
                line = line.strip()
                if (
                    not line
                    or line.startswith("#")
                    or not has_pytest.search(line)
                    or not (
                        keyword_token.search(line)
                        or _markexpr_hit(line)
                    )
                ):
                    continue
                # A positional ``tests/<subdir>`` narrows the run away
                # from the fakes (flag values like ``--ignore=tests/x``
                # do not — they are excluded by the lookbehind); a bare
                # ``tests`` root, ``pytest .`` or no path at all (the
                # testpaths default) still covers them.
                narrow = re.search(
                    r"(?<![\w=/.~-])tests/[\w.*-]", line
                )
                broad = re.search(
                    r"(?<![\w=/.~-])(?:\./)?tests/?(?:[\"'\s)\]*,}]|$)"
                    r"|pytest\s+[\"']?\.(?![\w./-])",
                    line,
                )
                covers_fakes = broad or not narrow
                assert not covers_fakes, (
                    f"{rel} may deselect tests/fakes by expression: "
                    f"{line[:80]}"
                )
    assert not is_money_path("tests.test_safe_path")
    assert not is_money_path("tests.strategies.test_channel_breakout")


def test_the_fakes_import_ban_still_fails_a_non_money_path_importer() -> None:
    """The repo scan's ban is exercised here on synthetic paths: the inline
    check could otherwise be narrowed to nothing and still pass vacuously."""
    src = "from tests.fakes.alpaca import FakeAlpacaTradingClient\n"
    assert _fakes_import_ban("tests/test_helper.py", src) is not None
    # Money-path-by-name consumers are gated either way, so the import is
    # allowed there.
    assert _fakes_import_ban("tests/test_live_x.py", src) is None
    # Contract modules live under tests/fakes by definition.
    assert _fakes_import_ban("tests/fakes/test_alpaca.py", src) is None
    # Non-test files and files without the import are untouched.
    assert _fakes_import_ban("tests/helpers.py", src) is None
    assert _fakes_import_ban("tests/test_helper.py", "import os\n") is None


def test_a_drifted_fakes_contract_set_fails_the_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The import-time floor check must actually fire, not just exist.

    A contract module added or renamed under ``tests/fakes`` makes the
    discovered set differ from ``_FAKES_FLOOR``; the module import must
    raise rather than let the new module escape the money-path gate.
    """
    import scripts.ci.skip_report as skip_report

    drifted = [
        Path("/nonexistent/test_alpaca.py"),
        Path("/nonexistent/test_ctrader.py"),
        Path("/nonexistent/test_new_fake.py"),
    ]
    real_rglob = Path.rglob

    def rglob(self: Path, pattern: str):
        if self == skip_report._FAKES_TEST_DIR:
            return iter(drifted)
        return real_rglob(self, pattern)

    monkeypatch.setattr(Path, "rglob", rglob)
    try:
        with pytest.raises(RuntimeError, match="contract-module set changed"):
            importlib.reload(skip_report)
    finally:
        monkeypatch.undo()
        importlib.reload(skip_report)


def test_a_removed_fakes_contract_module_fails_the_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other drift direction: a renamed or deleted contract module.

    ``_discovered_tests != _FAKES_FLOOR`` must fire when the on-disk set
    shrinks below the floor too — a module that vanished would otherwise
    stop being money-path with no signal.
    """
    import scripts.ci.skip_report as skip_report

    drifted = [Path("/nonexistent/test_alpaca.py")]
    real_rglob = Path.rglob

    def rglob(self: Path, pattern: str):
        if self == skip_report._FAKES_TEST_DIR:
            return iter(drifted)
        return real_rglob(self, pattern)

    monkeypatch.setattr(Path, "rglob", rglob)
    try:
        with pytest.raises(RuntimeError, match="contract-module set changed"):
            importlib.reload(skip_report)
    finally:
        monkeypatch.undo()
        importlib.reload(skip_report)


def test_an_added_fakes_contract_module_also_fails_the_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pure-addition drift: every floor module still present plus a new one.

    ``_discovered_tests != _FAKES_FLOOR`` must fire on a strict superset too.
    A check weakened to "the floor is covered" (``floor - discovered``)
    would let a new contract module appear under ``tests/fakes`` without the
    gate-visible ``_FAKES_FLOOR`` update the comment above it demands — the
    new module would join ``FAKES_TEST_MODULES`` via ``_discovered_tests``
    but the drift itself would raise nothing.
    """
    import scripts.ci.skip_report as skip_report

    drifted = [
        Path("/nonexistent/test_alpaca.py"),
        Path("/nonexistent/test_ctrader.py"),
        Path("/nonexistent/test_ctrader_reconcile_scan.py"),
        Path("/nonexistent/test_new_fake.py"),
    ]
    real_rglob = Path.rglob

    def rglob(self: Path, pattern: str):
        if self == skip_report._FAKES_TEST_DIR:
            return iter(drifted)
        return real_rglob(self, pattern)

    monkeypatch.setattr(Path, "rglob", rglob)
    try:
        with pytest.raises(RuntimeError, match="contract-module set changed"):
            importlib.reload(skip_report)
    finally:
        monkeypatch.undo()
        importlib.reload(skip_report)


def test_no_allowed_skip_reason_covers_a_protected_module() -> None:
    """Every protected module fails closed in ``is_allowed_skip``.

    An ``ALLOWED_SKIPS`` pair whose patterns happened to match the gate's
    own module or an unclassifiable name must not exempt it — the identity
    rule is shared with ``is_money_path``.
    """
    reasons = [
        "needs TP_TEST_OHLCV_DIR",
        "differential real-data slice",
        "vectorbt has no protective exits",
    ]
    for module in (
        "tests.fakes.test_alpaca",
        "tests.fakes.helpers",
        "tests.test_ci_skip_report",
        "TestBracket",
    ):
        for reason in reasons:
            assert not is_allowed_skip(module, reason), (module, reason)


def test_is_allowed_skip_is_scoped_to_the_emitting_module() -> None:
    trade_engine = "tests.test_trade_engine"
    diff_ref = "tests.test_differential_reference_strategies"
    # Real messages, verbatim from the tests that emit them.
    assert is_allowed_skip(
        trade_engine,
        "No local 1h OHLCV parquet data under /tmp/tp-pytest-session-x/data/ohlcv: "
        "set TP_TEST_OHLCV_DIR=/path/to/ohlcv to run this real-data smoke test "
        "(the suite's DATA_DIR is a throwaway temp directory)",
    )
    assert is_allowed_skip(
        diff_ref,
        "the differential real-data slice is missing at /x "
        "(point DIFFERENTIAL_REAL_SLICE_CSV at an existing slice)",
    )
    # The same reasons on any other module — including other money-path
    # modules — are not allowed.
    assert not is_allowed_skip(
        "tests.live_runner.test_x",
        "set TP_TEST_OHLCV_DIR=/data to run this real-data smoke test",
    )
    assert not is_allowed_skip(
        "tests.test_safe_path",
        "set TP_TEST_OHLCV_DIR=/data",
    )
    # Lookalike messages that no money-path module emits stay disallowed even
    # on the modules that do have allowances.
    assert not is_allowed_skip(trade_engine, "pynecore is not installed")
    assert not is_allowed_skip(diff_ref, "needs bash")
    assert not is_allowed_skip(
        "tests.test_mt5_parity_artifacts_fresh",
        "intraday_volatility_breakout_eurusd_h1.json not present in this checkout",
    )
    assert not is_allowed_skip(
        "tests.test_backfill_sharpe_column",
        "set TRADING_PRODUCTION_DB to a production copy to check the corpus",
    )


def test_normalize_reason_collapses_session_tmp_dirs() -> None:
    a = "missing data under /tmp/tp-pytest-session-aaa/data/ohlcv"
    b = "missing data under /tmp/tp-pytest-session-bbb/data/ohlcv"
    assert normalize_reason(a) == normalize_reason(b)


def test_violations_only_flags_money_path_disallowed_skips(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "junit.xml",
        [
            ("tests.live_runner.test_x", "test_skips", "unexpected env"),
            # An allowed reason on the wrong module is still a violation.
            ("tests.live_runner.test_x", "test_dataset", "set TP_TEST_OHLCV_DIR=x"),
            # The same reason on its emitting module is allowed.
            ("tests.test_trade_engine", "test_smoke", "set TP_TEST_OHLCV_DIR=x"),
            ("tests.test_safe_path", "test_skips", "unexpected env"),
        ],
    )
    bad = violations(parse_junit(path))
    assert [t.name for t in bad] == ["test_skips", "test_dataset"]


def test_build_report_groups_by_reason_and_marks_money_path(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "junit.xml",
        [
            ("tests.test_a", "t1", "same reason"),
            ("tests.test_b", "t2", "same reason"),
            ("tests.live_runner.test_x", "t3", "money reason"),
        ],
    )
    skipped = parse_junit(path)
    report = build_report(skipped, [str(path)])
    assert "Skipped tests: 3" in report
    assert "| same reason | 2 |" in report
    assert "money reason ⚠ money-path" in report
    assert "1 money-path test(s) skipped" in report
    assert "`tests.live_runner.test_x::t3`" in report


def test_build_report_marks_allowed_money_path_groups_env_gated(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "junit.xml",
        [
            (
                "tests.test_trade_engine",
                "test_smoke",
                "No local 1h OHLCV parquet data under /x: set TP_TEST_OHLCV_DIR=/d",
            ),
        ],
    )
    report = build_report(parse_junit(path), [str(path)])
    assert "env-gated" in report
    assert "⚠ money-path" not in report


def test_main_writes_github_step_summary(tmp_path: Path, monkeypatch) -> None:
    path = _write(tmp_path, "junit.xml", [("tests.test_a", "t", "why not")])
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main([str(path)]) == 0
    assert "## Pytest skip report" in summary.read_text(encoding="utf-8")


def test_main_exits_nonzero_on_money_path_skip(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "junit.xml",
        [("tests.test_risk_engine", "test_x", "not a dataset gate")],
    )
    assert main([str(path)]) == 1


def test_main_exits_zero_when_only_dataset_gated_money_path_skips(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path,
        "junit.xml",
        [("tests.test_trade_engine", "test_x", "set TP_TEST_OHLCV_DIR=/data")],
    )
    assert main([str(path)]) == 0


def test_main_also_money_path_flags_scoped_module(tmp_path: Path) -> None:
    """``--also-money-path`` extends the gate for one invocation only."""
    path = _write(
        tmp_path,
        "junit.xml",
        [("tests.strategies.test_native_goldens", "test_x", "no dataset")],
    )
    # Not money-path by default: the same skip passes without the flag —
    # ci.yml runs this module without a dataset and must stay green.
    assert main([str(path)]) == 0
    assert (
        main(
            [
                "--also-money-path",
                r"(?:^|\.)test_native_goldens(?:\.|$)",
                str(path),
            ]
        )
        == 1
    )


def test_main_xfail_on_also_money_path_module_is_a_violation(
    tmp_path: Path,
) -> None:
    """An xfail on a strictly-gated module hides the same breakage a skip
    would, so --also-money-path makes xfails count as violations too."""
    path = _write(
        tmp_path,
        "junit.xml",
        [("tests.strategies.test_native_goldens", "test_x", "known gap")],
    )
    junit = path.read_text(encoding="utf-8").replace(
        'type="pytest.skip"', 'type="pytest.xfail"'
    )
    path.write_text(junit, encoding="utf-8")
    pattern = r"(?:^|\.)test_native_goldens"
    # Without the strict gate the module is not money-path: xfail passes.
    assert main([str(path)]) == 0
    # With it, the xfail is a violation.
    assert main(["--also-money-path", pattern, str(path)]) == 1


def test_main_require_broker_contracts_needs_every_contract_module_to_have_run(tmp_path: Path) -> None:
    modules = sorted(FAKES_TEST_MODULES)
    ran = [(f"tests.fakes.{module}", "test_x", None) for module in modules]
    first = _write(tmp_path, "first.xml", ran[:1])
    rest = _write(tmp_path, "rest.xml", ran[1:])
    empty = _write(tmp_path, "empty.xml", [])

    # Together the parts are complete; either one alone is not.
    assert main(["--require-broker-contracts", str(first), str(rest)]) == 0
    assert main(["--require-broker-contracts", str(rest), str(empty)]) == 1
    assert main([str(rest), str(empty)]) == 0


def test_fakes_modules_not_run_does_not_count_a_skip_as_run(tmp_path: Path) -> None:
    module = sorted(FAKES_TEST_MODULES)[0]
    path = _write(tmp_path, "junit.xml", [(f"tests.fakes.{module}", "test_x", "no broker")])

    assert module in fakes_modules_not_run([path])


@pytest.mark.parametrize(
    ("classname", "counts"),
    [
        ("tests.fakes.{}", True),
        ("tests.fakes.{}.TestClass", True),
        ("tests/fakes/{}.py", True),
        ("{}.TestClass", True),
        ("tests.other.{}", False),
    ],
)
def test_fakes_modules_not_run_recognises_the_module(
    tmp_path: Path, classname: str, counts: bool
) -> None:
    module = sorted(FAKES_TEST_MODULES)[0]
    path = _write(tmp_path, "junit.xml", [(classname.format(module), "test_x", None)])

    assert (module not in fakes_modules_not_run([path])) is counts


def test_main_fails_loudly_when_a_junit_input_is_missing(tmp_path: Path) -> None:
    """A missing JUnit file must not pass silently: no report, no verdict."""
    assert main([str(tmp_path / "absent.xml")]) == 2


# ── money-path classification completeness ──────────────────────────────────
# A new test module that imports the money path (live_runner, risk, the
# backtest engines) but matches no MUST_NOT_SKIP_PATTERNS entry would let its
# skips pass unreported. This test forces every such module to be classified:
# either it matches a pattern, or it is named below with the reason it is not
# a money-path test. Update the lists together — that is the point.

# The money-path modules a test can import, enumerated explicitly: the live
# order path, the risk engine, and the runner modules that carry the trade
# math — engine(s), fees, slippage, and the backtest runners/optimizers that
# MUST_NOT_SKIP_PATTERNS classifies. Both ``runner.x`` and ``from runner
# import x`` forms are matched. Deliberately out of scope, matching the
# MUST_NOT_SKIP_PATTERNS boundary: runner.stats/strategy_ir/grid/
# cli/agent_*/llm_* (reporting, codegen, plumbing), shared.* (data models —
# the math lives in runner/risk), data_tools, validation.*, signal_bots,
# scheduler.
_MONEY_PATH_RUNNER = (
    r"(?:engines|engine|fees|slippage|daily_equity|walkforward|optimizer"
    r"|portfolio_optimizer)\b"
)
_MONEY_PATH_IMPORT = re.compile(
    r"^\s*(?:"
    r"(?:from|import)\s+(?:live_runner|risk)\b"
    r"|(?:from|import)\s+runner\." + _MONEY_PATH_RUNNER +
    r"|from\s+runner\s+import\s+" + _MONEY_PATH_RUNNER +
    r")",
    re.M,
)

_NON_MONEY_PATH_MODULES = {
    "tests.builders.test_builders": (
        "fixture-builder contract tests; engine/model imports only "
        "type-check builder output"
    ),
    "tests.test_alerts": (
        "ops alert sink plumbing; touches live_runner.daemon only for "
        "control-plane wiring"
    ),
    "tests.test_discord_signal_parsing": (
        "Discord message text parsing; feeds ingestion, not order/risk math"
    ),
    "tests.test_models": (
        "shared model shapes; the runner.daily_equity import only exercises "
        "result attachment, not order/risk math"
    ),
    "tests.test_packaging": "packaging and wheel surface checks",
    "tests.test_resample": (
        "OHLCV resample utility; imports execution_timing for a candle-close edge"
    ),
    "tests.test_service_discovery": "service/account discovery, not order math",
    "tests.test_stats_ruin_consumers": (
        "stats consumers; live_runner import covers promotion-score plumbing"
    ),
    "tests.test_strategy_registry_static": (
        "static strategy-registry contract checks; the engine imports only "
        "read alias/key tables, no trading math runs"
    ),
    "tests.test_suite_isolation": "suite hermeticity self-guard",
    "tests.test_symbol_class": "symbol classification / market-data plumbing",
    "tests.test_universe_provenance": (
        "universe provenance tracking around optimizer artifacts; not "
        "order/risk math"
    ),
    "tests.test_venue_calendar": "venue calendar helpers",
    "tests.test_viewer_backtest_run_rules": (
        "#431 viewer request validation: imports runner.engines.rules only "
        "to validate and normalise the rule-set model on the HTTP request; "
        "no engine runs and no order/risk math executes in-process"
    ),
    "tests.test_viewer_features": (
        "#635 viewer dispatch (differential) tests: the backtest engine "
        "runs in a subprocess via runner.job_viewer / runner.cli, and the "
        "in-process runner.engines.base import only resolves strategy "
        "parameters for the params-untouched assertion — no order/risk "
        "math runs in-process"
    ),
}

# The dataset-gated strategy suite (#289): every skip it emits is the data
# gate, which the report already counts — classifying each file would add
# noise, not coverage. This exemption goes away with #289, when the gate is
# closed and the suite either runs or is removed.
_NON_MONEY_PATH_PREFIXES = ("tests.strategies.",)


def test_every_money_path_importing_module_is_classified() -> None:
    # An exemption must never cover a money-path module: that would let its
    # skips pass unreported while looking reviewed.
    misclassified = [
        module
        for module in (*_NON_MONEY_PATH_MODULES, *_NON_MONEY_PATH_PREFIXES)
        if is_money_path(module)
    ]
    assert not misclassified, (
        "money-path modules cannot be exempted in _NON_MONEY_PATH_MODULES / "
        "_NON_MONEY_PATH_PREFIXES: " + ", ".join(misclassified)
    )

    tests_root = Path(__file__).resolve().parents[1] / "tests"
    # Both pytest test-file globs: a module named ``x_test.py`` is
    # collected exactly like ``test_x.py`` and must be classified too.
    test_files = {
        p
        for pattern in ("test_*.py", "*_test.py")
        for p in tests_root.rglob(pattern)
    }
    unclassified: list[str] = []
    for path in sorted(test_files):
        classname = "tests." + ".".join(
            path.relative_to(tests_root).with_suffix("").parts
        )
        if classname in _NON_MONEY_PATH_MODULES or classname.startswith(
            _NON_MONEY_PATH_PREFIXES
        ):
            continue
        if not _MONEY_PATH_IMPORT.search(path.read_text(encoding="utf-8")):
            continue
        if not is_money_path(classname):
            unclassified.append(classname)
    assert not unclassified, (
        "these test modules import the money path but are neither matched by "
        "MUST_NOT_SKIP_PATTERNS nor exempted in _NON_MONEY_PATH_MODULES — "
        "classify them so their skips cannot pass silently: "
        + ", ".join(unclassified)
    )


def test_job_grid_differential_modules_stay_gated():
    """The anchored ``MUST_NOT_SKIP_PATTERNS`` entries covering the
    job-grid/job-spec/run-request differentials must keep matching the
    real module paths — a rename or package split would silently un-gate
    the money-path tests the patterns exist to protect."""
    tests_root = Path(__file__).resolve().parents[1] / "tests"
    for rel in ("test_job_grid.py", "test_job_spec.py", "test_run_request.py"):
        path = tests_root / rel
        assert path.is_file(), rel
        classname = "tests." + path.stem
        assert is_money_path(classname), classname


def test_every_must_not_skip_pattern_matches_a_real_module() -> None:
    """A renamed money-path suite must not silently escape the never-skip
    gate: each pattern has to match at least one test module on disk, or
    the guard it names is skippable again (pre-mortem on #601).
    Best-effort static scan: it cannot see modules created outside this
    checkout layout (code-review on #601)."""
    root = Path(__file__).resolve().parent.parent
    tests_dir = root / "tests"
    modules = {
        "tests."
        + path.relative_to(tests_dir)
        .with_suffix("")
        .as_posix()
        .replace("/", ".")
        for path in tests_dir.rglob("test_*.py")
        if "__pycache__" not in path.parts
    }
    # A pattern matching no module on disk is a silently escaped guard —
    # dead family prefixes are deleted from MUST_NOT_SKIP_PATTERNS rather
    # than allowlisted (review on #601).
    for pattern in MUST_NOT_SKIP_PATTERNS:
        assert any(
            pattern.search(module) for module in modules
        ), f"{pattern.pattern} matches no test module"
