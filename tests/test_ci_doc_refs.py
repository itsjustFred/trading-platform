"""Tests for scripts/ci/check_doc_refs.py — the doc code-reference lint."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.check_doc_refs import (
    check_file,
    check_text,
    iter_doc_files,
    main,
)
from tests.conftest import sandboxed_env


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A minimal checkout: one module, one test file, one doc."""
    _write(
        tmp_path,
        "pkg/mod.py",
        "CONSTANT = 1\n\n\n"
        "def top_level():\n"
        "    pass\n\n\n"
        "class Widget:\n"
        "    limit = 3\n\n"
        "    def method(self):\n"
        "        def nested():\n"
        "            pass\n",
    )
    _write(
        tmp_path,
        "tests/test_mod.py",
        "def test_ok():\n    pass\n\n\n"
        "class TestGroup:\n    def test_member(self):\n        pass\n",
    )
    _write(tmp_path, "thing.mq5", "int CalculateLotSize(double d) { return 0; }\n")
    return tmp_path


def _kinds(violations) -> list[str]:
    return [v.kind for v in violations]


def test_line_reference_is_rejected(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "See `pkg/mod.py:12` for details.\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["line-ref"]
    assert violations[0].line == 1


def test_line_reference_range_is_rejected(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`pkg/mod.py:10-20`\n")
    assert _kinds(check_file(doc, repo)) == ["line-ref"]


_ADR = "docs/adr/0001-indicator-contract-warmup-and-shift.md"


def test_line_reference_in_adr_is_exempt(repo: Path) -> None:
    doc = _write(repo, _ADR, "See `pkg/mod.py:12`.\n")
    assert check_file(doc, repo) == []


def test_adr_files_are_not_scanned(repo: Path) -> None:
    _write(repo, _ADR, "`pkg/mod.py:12`\n")
    _write(repo, "docs/guide.md", "clean\n")
    scanned = {p.relative_to(repo).as_posix() for p in iter_doc_files(repo)}
    assert _ADR not in scanned
    assert "docs/guide.md" in scanned


def test_bare_filename_line_reference_is_rejected(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`mod.py:4`\n")
    # ``mod.py`` does not exist at the root — but the line-ref rule fires on
    # the syntax alone, before any resolution.
    assert _kinds(check_file(doc, repo)) == ["line-ref"]


def test_symbol_reference_resolves(repo: Path) -> None:
    doc = _write(
        repo,
        "docs/guide.md",
        "`pkg/mod.py::top_level`, `pkg/mod.py::Widget`, "
        "`pkg/mod.py::Widget::method`, `pkg/mod.py::CONSTANT`\n",
    )
    assert check_file(doc, repo) == []


def test_symbol_reference_nested_function(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`pkg/mod.py::Widget::method::nested`\n")
    assert check_file(doc, repo) == []


def test_unqualified_method_resolves_when_unique(repo: Path) -> None:
    """``file.py::method`` may name a method when the file has one bearer."""
    doc = _write(repo, "docs/guide.md", "`pkg/mod.py::method`\n")
    assert check_file(doc, repo) == []


def test_unqualified_nested_function_resolves(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`pkg/mod.py::nested`\n")
    assert check_file(doc, repo) == []


def test_ambiguous_name_requires_qualification(repo: Path) -> None:
    _write(
        repo,
        "pkg/dup.py",
        "class A:\n    def run(self):\n        pass\n\n\n"
        "class B:\n    def run(self):\n        pass\n",
    )
    doc = _write(repo, "docs/guide.md", "`pkg/dup.py::run`\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "ambiguous" in violations[0].detail
    assert "A::run" in violations[0].detail
    assert "B::run" in violations[0].detail


def test_qualified_ambiguous_name_resolves(repo: Path) -> None:
    _write(
        repo,
        "pkg/dup.py",
        "class A:\n    def run(self):\n        pass\n\n\n"
        "class B:\n    def run(self):\n        pass\n",
    )
    doc = _write(repo, "docs/guide.md", "`pkg/dup.py::B::run`\n")
    assert check_file(doc, repo) == []


def test_symbol_reference_missing_file(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`pkg/gone.py::top_level`\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "does not exist" in violations[0].detail


def test_symbol_reference_missing_symbol(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`pkg/mod.py::nope`\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "no symbol" in violations[0].detail


def test_symbol_reference_missing_class_member(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`pkg/mod.py::Widget::gone`\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "no symbol" in violations[0].detail


def test_symbol_reference_below_a_leaf_fails(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`pkg/mod.py::CONSTANT::deeper`\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "not a scope" in violations[0].detail


def test_pytest_node_id_resolves(repo: Path) -> None:
    doc = _write(
        repo,
        "docs/guide.md",
        "pinned by `tests/test_mod.py::test_ok` and "
        "`tests/test_mod.py::TestGroup::test_member`\n",
    )
    assert check_file(doc, repo) == []


def test_non_python_symbol_reference_uses_word_search(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`thing.mq5::CalculateLotSize`\n")
    assert check_file(doc, repo) == []
    doc2 = _write(repo, "docs/guide2.md", "`thing.mq5::Missing`\n")
    violations = check_file(doc2, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "no symbol" in violations[0].detail


def test_unsupported_extension_existing_file_is_word_searched(repo: Path) -> None:
    """``::`` refs to any existing file resolve by word search, whatever the ext."""
    _write(repo, "tool.ps1", "function Deploy_Thing { }\n")
    doc = _write(repo, "docs/guide.md", "`tool.ps1::Deploy_Thing`\n")
    assert check_file(doc, repo) == []
    doc2 = _write(repo, "docs/guide2.md", "`tool.ps1::Missing`\n")
    violations = check_file(doc2, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "no symbol" in violations[0].detail


def test_unsupported_extension_missing_file_is_ignored(repo: Path) -> None:
    """``os.path::join``-style ``::`` uses on absent files are not repo refs."""
    doc = _write(repo, "docs/guide.md", "call `os.path::join` first\n")
    assert check_file(doc, repo) == []


def test_supported_extension_missing_file_fails(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`thing.mq5::CalculateLotSize` and `gone.sh::x`\n")
    # ``thing.mq5`` exists; ``gone.sh`` does not — a supported ext must exist.
    _write(repo, "thing.mq5", "int CalculateLotSize(double d) { return 0; }\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "does not exist" in violations[0].detail


def test_unparseable_python_fails_closed(repo: Path) -> None:
    _write(repo, "pkg/broken.py", "def broken(:\n")
    doc = _write(repo, "docs/guide.md", "`pkg/broken.py::anything`\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "cannot parse" in violations[0].detail


def test_placeholder_paths_are_exempt(repo: Path) -> None:
    doc = _write(
        repo,
        ".agents/skills/x/SKILL.md",
        "- `path/to/file.py:123` example\n- `path/to/file.py::handler` example\n",
    )
    assert check_file(doc, repo) == []


def test_urls_and_ports_do_not_trip_line_rule(repo: Path) -> None:
    doc = _write(
        repo,
        "docs/guide.md",
        "see https://example.com:8443/a.py:12 and localhost:5556 and "
        "127.0.0.1:8080 and arXiv:2505.03659\n",
    )
    assert check_file(doc, repo) == []


def test_symbol_reference_outside_repo_fails(repo: Path) -> None:
    doc = _write(repo, "docs/guide.md", "`../outside.py::top_level`\n")
    violations = check_file(doc, repo)
    assert _kinds(violations) == ["symbol-ref"]
    assert "escapes" in violations[0].detail


def test_scanned_globs(repo: Path) -> None:
    _write(repo, "docs/a.md", "x\n")
    _write(repo, "docs/reports/b.md", "x\n")
    _write(repo, "AGENTS.md", "x\n")
    _write(repo, "CLAUDE.md", "x\n")
    _write(repo, ".agents/skills/s/SKILL.md", "x\n")
    _write(repo, "README.md", "not scanned\n`pkg/mod.py:1`\n")
    _write(repo, _ADR, "`pkg/mod.py:1`\n")
    scanned = {p.relative_to(repo).as_posix() for p in iter_doc_files(repo)}
    assert scanned == {
        "AGENTS.md",
        "CLAUDE.md",
        ".agents/skills/s/SKILL.md",
        "docs/a.md",
        "docs/reports/b.md",
    }


def test_main_reports_violations(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "docs/guide.md", "`pkg/mod.py:12`\n")
    assert main(["--root", str(repo)]) == 1
    err = capsys.readouterr().err
    assert "line-ref" in err
    assert "docs/guide.md:1" in err


def test_main_clean_repo_passes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "docs/guide.md", "`pkg/mod.py::top_level`\n")
    assert main(["--root", str(repo)]) == 0
    assert "all doc code references resolve" in capsys.readouterr().out


def test_check_text_line_numbers(repo: Path) -> None:
    violations = check_text("ok\n`pkg/mod.py:9`\n", "docs/x.md", repo)
    assert [(v.line, v.kind) for v in violations] == [(2, "line-ref")]


def test_script_runs_as_subprocess(repo: Path) -> None:
    """The CI invocation shape: ``python scripts/ci/check_doc_refs.py``."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "check_doc_refs.py"
    _write(repo, "docs/guide.md", "`pkg/mod.py::top_level`\n")
    # Point the script at the fixture root; the script itself lives in the
    # real checkout, so run it by path with --root.
    proc = subprocess.run(
        [sys.executable, str(script), "--root", str(repo)],
        capture_output=True,
        text=True,
        env=sandboxed_env(),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
