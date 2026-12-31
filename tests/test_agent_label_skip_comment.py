"""Unit tests for .github/scripts/label_skip_comment.py.

The "skipped: strategy-integration" comment body is generated in one place
for the two stages that skip on the label (mutation testing and pre-mortem);
these tests pin the exact body each produces, byte for byte, the same way
tests/test_agent_quota_comment.py pins the quota bodies.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "label_skip_comment.py"


def _load():
    spec = importlib.util.spec_from_file_location("label_skip_comment", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


label_skip_comment = _load()

BASE = "a" * 40
HEAD = "b" * 40
ENV = {
    "BASE_SHA": BASE,
    "HEAD_SHA": HEAD,
    "SKILL_PATH": ".agents/skills/actions-mutation-testing/SKILL.md",
}

NOT_ANALYSED = f"_Not analysed: base `{'a' * 8}` ... head `{'b' * 8}`._\n"


def _env(**overrides: str) -> dict[str, str]:
    env = dict(ENV)
    env.update(overrides)
    return env


def test_mutation_body() -> None:
    assert label_skip_comment.build_body("mutation", _env()) == (
        "# Mutation Testing Action\n\n"
        "**Summary:** Skipped: strategy-integration - this PR carries the "
        "`strategy-integration` label, so mutation testing does not run on "
        "it and gives no verdict. On these PRs `pr-verify-pass` counts only "
        "the SonarCloud and `code-review` findings.\n\n"
        f"{NOT_ANALYSED}"
        "\n---\n_Automated mutation testing skipped: strategy-integration "
        "(`actions-mutation-testing` skill)_\n"
    )


def test_premortem_body() -> None:
    env = _env(SKILL_PATH=".agents/skills/actions-pre-mortem/SKILL.md")
    assert label_skip_comment.build_body("premortem", env) == (
        "# Pre-Mortem Action\n\n"
        "**Summary:** Skipped: strategy-integration - this PR carries the "
        "`strategy-integration` label, so pre-mortem does not run on it and "
        "gives no verdict. On these PRs `pr-verify-pass` counts only the "
        "SonarCloud and `code-review` findings.\n\n"
        f"{NOT_ANALYSED}"
        "\n---\n_Automated pre-mortem skipped: strategy-integration (actions-pre-mortem skill)_\n"
    )


def test_an_unknown_stage_is_refused() -> None:
    import pytest

    env = _env()
    with pytest.raises(ValueError, match="unknown stage 'bogus'"):
        label_skip_comment.build_body("bogus", env)


def test_missing_env_vars_render_as_empty() -> None:
    """The workflow always sets BASE_SHA/HEAD_SHA/SKILL_PATH; when they are
    absent the body still renders, with empty SHAs and no skill name."""
    body = label_skip_comment.build_body("mutation", {})
    assert "_Not analysed: base `` ... head ``._" in body
    assert "(`` skill)_" in body


def test_short_shas_are_not_padded_or_replaced() -> None:
    body = label_skip_comment.build_body(
        "premortem", _env(BASE_SHA="abc", HEAD_SHA="de")
    )
    assert "_Not analysed: base `abc` ... head `de`._" in body


def test_the_skip_comment_and_the_verify_skill_state_the_same_rule() -> None:
    """#563: the skip comment and ``platform-pr-verify`` must not disagree on
    what a label-skipped stage means for ``pr-verify-pass``. Both carry the
    one shared rule sentence, and neither says "a skip is not a pass" (which
    reads as if the label could never be given on these PRs)."""
    skill = (
        REPO_ROOT / ".agents" / "skills" / "platform-pr-verify" / "SKILL.md"
    ).read_text(encoding="utf-8")
    rule = " ".join(label_skip_comment.VERIFY_RULE.split())
    # The rule must END where the comment ends it: a qualifier appended in
    # either place ("... findings rated blocking") would otherwise still
    # contain the shared prefix while the two disagree.
    ends_there = re.compile(re.escape(rule) + r"[;.]")
    assert ends_there.search(" ".join(skill.split())), (
        "SKILL.md no longer states the label-skip rule exactly as the skip "
        "comment does"
    )
    for stage in ("mutation", "premortem"):
        body = label_skip_comment.build_body(stage, _env())
        assert ends_there.search(" ".join(body.split()))
        assert "not a pass" not in body.lower()


def test_the_same_rule_check_catches_a_qualifier_appended_in_the_skill(
    tmp_path: Path,
) -> None:
    """The coupling above must fail when SKILL.md narrows the rule: pin the
    check itself against the drift Opus reproduced on #598."""
    rule = " ".join(label_skip_comment.VERIFY_RULE.split())
    drifted = rule + " rated blocking, plus nothing else unless a human asks;"
    assert not re.search(re.escape(rule) + r"[;.]", drifted)
