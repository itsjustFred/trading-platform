#!/usr/bin/env python3
"""The one verdict parser the three agent CI workflows share.

The agent workflows post a PR comment that must end with a verdict line, and
the pre-mortem also maps that verdict onto a commit status. The verdict used
to be read by a per-workflow shell regex; one of the copies accepted
``Verdict: PASSed`` as PASS. This module is the single, unit-tested reader:

- ``verdict`` extracts the final ``**Summary:**`` report from the agent's raw
  stream, requires the verdict to be the last non-empty line (a trailing
  "Human sign-off required." note is tolerated, everything else invalidates
  it), and accepts exactly the verdict tokens the stage's skill documents -
  an exact-token match, so ``PASSed`` and ``BLOCKED`` are refused.
- ``trim-review`` cuts plain reasoning a review wrote after its verdict, so
  that ``verdict`` can read the report; it never cuts a finding.
- ``check-head`` verifies that a posted comment names the commit it was
  computed for, so a stale ``head_sha`` cannot pass for the current one.

Stdlib only: the workflows call it with the runner's system ``python3``.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# stage -> (temp dir name, allowed verdict tokens). The tokens are the ones
# each skill's "Verdicts:" line documents; tests/test_agent_verdict_parser.py
# pins them against the SKILL.md files so the two cannot drift.
STAGES = {
    "review": ("review", frozenset({"BLOCK", "CHANGES-REQUESTED", "PASS", "INCOMPLETE"})),
    "mutation": ("mutation", frozenset({"PASS", "GAPS", "INCOMPLETE"})),
    "premortem": ("premortem", frozenset({"BLOCK", "CHANGES-REQUESTED", "PASS", "INCOMPLETE"})),
}

# A line that carries only the sign-off note the skills ask for on its own
# line after the verdict (the pre-mortem tolerates it; harmless for the rest).
_SIGNOFF_ONLY = re.compile(r"^[\s*_]*Human sign-off required\.[\s*_]*$")

# `Verdict: TOKEN` after the bold markers are removed (the shell original ran
# `tr -d '*'` first), where TOKEN must be followed by end-of-line or a
# character that cannot extend it into a different word: not a letter, an
# underscore or a hyphen. `PASSed`, `BLOCKED` and `INCOMPLETELY` therefore do
# not match, while `Verdict: PASS — reason` and `**Verdict: PASS**` do.
def _verdict_pattern(verdicts: frozenset[str]) -> re.Pattern[str]:
    tokens = "|".join(sorted(verdicts, key=len, reverse=True))
    return re.compile(rf"^Verdict:\s*({tokens})(?![A-Za-z_-])(.*)$")


def extract_report(raw: str) -> str:
    """Keep only the final comment: the tail starting at the last column-0
    ``**Summary:**`` line, minus a closing code fence the model may have
    wrapped around it."""
    lines = raw.splitlines()
    start = -1
    for index, line in enumerate(lines):
        if line.startswith("**Summary:"):
            start = index
    if start < 0:
        return ""
    tail = lines[start:]
    # A fence the model closed and then padded with blank lines still ends
    # the report: drop the padding before looking for the closing fence.
    while tail and not tail[-1].strip():
        tail.pop()
    if tail and tail[-1].strip() == "```":
        tail = tail[:-1]
    return "\n".join(tail) + "\n"


def parse_verdict(report: str, stage: str) -> str | None:
    """The verdict token of ``report``, or None when it does not end with a
    valid verdict line for ``stage``."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}; expected one of {sorted(STAGES)}")
    verdicts = STAGES[stage][1]
    pattern = _verdict_pattern(verdicts)
    # The verdict must be the last non-empty line; a sign-off-only line after
    # it is skipped, and anything else means the model kept talking.
    candidates = [
        line
        for line in report.splitlines()
        if line.strip() and not _SIGNOFF_ONLY.match(line)
    ]
    if not candidates:
        return None
    # The shell original ran `tr -d '*'` on the line first, so the bold
    # markers around `**Verdict:` and the token do not reach the match.
    match = pattern.match(candidates[-1].replace("*", "").strip())
    return match.group(1) if match else None


# A verdict line as a review writes it: column 0, bold or as a heading.
_VERDICT_LINE = re.compile(r"^(?:#{1,6}\s+)?\**Verdict:")

# Text after the verdict that may carry a result: a second verdict, a severity
# or verdict word, a finding header's confidence field, the template's
# outside-the-diff section, or a sign-off note inside other text.
_RESULT_AFTER_VERDICT = re.compile(
    r"Verdict:|^\W*(?i:verdict):"
    r"|(?i:\bblock(?:s|ed|ing|ers?)?\b|\bshould[- ]fix(?:es)?\b|\bchanges[- ]requested\b"
    r"|\bincomplete\b|\bnits?\b|\bnoticed outside\b|\bhuman sign-off required\b"
    r"|·\s*`?(?:confirmed|possible)\b)"
)


def trim_review_report(report: str) -> str:
    """``report`` without the reasoning a review added after its verdict.

    Review models sometimes justify a clean PASS after the verdict line, which
    ``parse_verdict`` refuses. The text is cut only when the report has exactly
    one verdict line, outside a code fence and with a valid token, and nothing
    after it looks like a result. Any other report comes back unchanged, so
    ``parse_verdict`` still refuses it. A sign-off line is kept.
    """
    lines = report.splitlines()
    found = [index for index, line in enumerate(lines) if _VERDICT_LINE.match(line)]
    if len(found) != 1:
        return report
    position = found[0]
    if sum(line.lstrip().startswith("```") for line in lines[:position]) % 2:
        return report
    verdict_line = lines[position].lstrip("#").strip()
    if parse_verdict(verdict_line, "review") is None:
        return report
    tail = [line for line in lines[position + 1 :] if line.strip()]
    sign_off = [line for line in tail if _SIGNOFF_ONLY.match(line)]
    extra = [line for line in tail if not _SIGNOFF_ONLY.match(line)]
    if any(_RESULT_AFTER_VERDICT.search(line) for line in extra):
        return report
    return "\n".join([*lines[:position], verdict_line, *sign_off[:1]]) + "\n"


_HEAD_REF = re.compile(r"head[`'\s]*`?([0-9a-f]{7,40})`?", re.IGNORECASE)


def comment_names_head(text: str, head_sha: str) -> bool:
    """True when ``text`` carries an analysed-head reference for ``head_sha``.

    The agent comments end with ``_Analysed base `xxxxxxxx` ... head
    `yyyyyyyy`._`` using the 8-character prefix; a full SHA also matches. A
    comment that names no head at all does not match - a quota or verdict
    body without the pair cannot be proven to be about this commit.
    """
    head_sha = head_sha.lower()
    for found in _HEAD_REF.findall(text.lower()):
        if head_sha.startswith(found) or found.startswith(head_sha):
            return True
    return False


# The verdict tag every posted comment carries, and the head reference its
# footer writes. post_comment.py's quota-overwrite guard keys on both, so
# they are defined once here rather than as stringly literals in each module.
VERDICT_TAG = "Verdict:"


def comment_is_real_verdict(text: str, head_sha: str) -> bool:
    """True when a posted comment body carries a verdict and names ``head_sha``.

    The marker substring alone is not enough (a quota body can quote it) and
    the head reference alone is not either (an "Analysed" footer rides on
    quota bodies too): a real verdict for this head has both.
    """
    return VERDICT_TAG in text and comment_names_head(text, head_sha)


def _fail(message: str) -> int:
    print(f"::error::{message}", file=sys.stderr)
    return 1


def _cmd_verdict(args: argparse.Namespace) -> int:
    raw = Path(args.file).read_text(encoding="utf-8", errors="replace")
    report = extract_report(raw)
    if not report:
        return _fail("agent output has no '**Summary:' report line; not posting.")
    verdict = parse_verdict(report, args.stage)
    if verdict is None:
        return _fail(
            f"agent output does not end with a valid verdict line "
            f"({', '.join(sorted(STAGES[args.stage][1]))}); not posting."
        )
    print(verdict)
    return 0


def _cmd_trim_review(args: argparse.Namespace) -> int:
    path = Path(args.file)
    report = path.read_text(encoding="utf-8", errors="replace")
    trimmed = trim_review_report(report)
    if trimmed != report:
        path.write_text(trimmed, encoding="utf-8")
        cut = len(report.encode()) - len(trimmed.encode())
        print(
            f"::notice::Cut {cut} bytes the review wrote around or after its verdict line; "
            "the raw output is an artifact of this run.",
            file=sys.stderr,
        )
    return 0


def _cmd_check_head(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text(encoding="utf-8", errors="replace")
    if not comment_names_head(text, args.expect_head):
        return _fail(
            f"the comment does not name the analysed head {args.expect_head[:8]}; "
            "refusing to treat it as a result for this commit."
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    verdict_cmd = sub.add_parser("verdict", help="print the report's verdict token")
    verdict_cmd.add_argument("--stage", required=True, choices=sorted(STAGES))
    verdict_cmd.add_argument("file", help="the extracted report (or raw agent output)")
    verdict_cmd.set_defaults(func=_cmd_verdict)
    trim_cmd = sub.add_parser(
        "trim-review", help="cut reasoning after a review's verdict, in place"
    )
    trim_cmd.add_argument("file", help="the extracted review report")
    trim_cmd.set_defaults(func=_cmd_trim_review)
    head_cmd = sub.add_parser(
        "check-head", help="verify the comment names the analysed head"
    )
    head_cmd.add_argument("--expect-head", required=True)
    head_cmd.add_argument("file")
    head_cmd.set_defaults(func=_cmd_check_head)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
