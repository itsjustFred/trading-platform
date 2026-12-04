"""Unit tests for scripts/agents/label_skip_comment.py.

The "skipped: strategy-integration" comment body is generated in one place
for the two stages that skip on the label (mutation testing and pre-mortem);
these tests pin the exact body each produces, byte for byte, the same way
tests/test_agent_quota_comment.py pins the quota bodies.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "agents" / "label_skip_comment.py"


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
        "it. A skip is not a pass: `platform-pr-verify` counts only the "
        "SonarCloud and `code-review` findings on these PRs.\n\n"
        f"{NOT_ANALYSED}"
        "\n---\n_Automated mutation testing skipped: strategy-integration "
        "(`actions-mutation-testing` skill)_\n"
    )


def test_premortem_body() -> None:
    env = _env(SKILL_PATH=".agents/skills/actions-pre-mortem/SKILL.md")
    assert label_skip_comment.build_body("premortem", env) == (
        "# Pre-Mortem Action\n\n"
        "**Summary:** Skipped: strategy-integration - this PR carries the "
        "`strategy-integration` label, so pre-mortem does not run on it. A "
        "skip is not a pass: `platform-pr-verify` counts only the SonarCloud "
        "and `code-review` findings on these PRs.\n\n"
        f"{NOT_ANALYSED}"
        "\n---\n_Automated pre-mortem skipped: strategy-integration (actions-pre-mortem skill)_\n"
    )


def test_an_unknown_stage_is_refused() -> None:
    import pytest

    env = _env()
    with pytest.raises(ValueError):
        label_skip_comment.build_body("bogus", env)
