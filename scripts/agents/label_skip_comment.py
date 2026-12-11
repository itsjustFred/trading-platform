#!/usr/bin/env python3
"""The "skipped: strategy-integration" PR-comment body, in the one place the
mutation-testing and pre-mortem workflows read it from.

A PR carrying the `strategy-integration` label skips those two stages: the
agent jobs never run, so the post job writes this body instead of a verdict.
The skipped stage gives no verdict - the body says so and states the rule
``VERIFY_RULE`` that the `platform-pr-verify` skill carries word for word:
on these PRs `pr-verify-pass` counts only the SonarCloud and `code-review`
findings. The code-review
workflow has no skip path and never calls this script.

Environment: ``BASE_SHA``, ``HEAD_SHA`` (8-char prefixes are used) and
``SKILL_PATH`` (for the skill directory name in the footer).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_LABEL = "strategy-integration"

_STAGES = {
    "mutation": {
        "title": "# Mutation Testing Action",
        "noun": "mutation testing",
        "footer": (
            "\n---\n_Automated mutation testing skipped: strategy-integration "
            "(`%s` skill)_\n"
        ),
    },
    "premortem": {
        "title": "# Pre-Mortem Action",
        "noun": "pre-mortem",
        "footer": "\n---\n_Automated pre-mortem skipped: strategy-integration (%s skill)_\n",
    },
}


# The one sentence the skip comment shares with the platform-pr-verify skill,
# so the two cannot drift apart (#563; pinned by the skip-comment tests).
VERIFY_RULE = (
    "On these PRs `pr-verify-pass` counts only the SonarCloud and "
    "`code-review` findings"
)


def build_body(stage: str, env: dict[str, str]) -> str:
    """The comment body for ``stage`` on the label-skip path."""
    try:
        spec = _STAGES[stage]
    except KeyError:
        raise ValueError(f"unknown stage {stage!r}") from None
    base_sha = env.get("BASE_SHA", "")
    head_sha = env.get("HEAD_SHA", "")
    skill_path = env.get("SKILL_PATH", "")
    skill_name = Path(skill_path).parent.name
    return (
        f"{spec['title']}\n\n"
        f"**Summary:** Skipped: strategy-integration - this PR carries the "
        f"`{_LABEL}` label, so {spec['noun']} does not run on it and gives "
        f"no verdict. {VERIFY_RULE}.\n\n"
        f"_Not analysed: base `{base_sha[:8]}` ... head `{head_sha[:8]}`._\n"
        f"{spec['footer'] % skill_name}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stage", required=True, choices=sorted(_STAGES))
    args = parser.parse_args(argv)
    try:
        body = build_body(args.stage, dict(os.environ))
    except ValueError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
