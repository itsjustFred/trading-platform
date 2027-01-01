---
name: platform-pr-verify
description: Explains what to verify in a PR to get it to `pr-verify-pass`. Use after every push to a PR. On PRs with the `strategy-integration` label only SonarCloud and `code-review` findings count; mutation testing and pre-mortem are skipped.
---

The repo has multiple PR review bots and checks running for PRs:

- SonarCloud: static analysis. You can also list all issues with `sonar list issues --project itsjustFred_trading-platform --pull-request <N> --format toon`. With many issues the output gets large (e.g. PR #139 about 190k characters), so filter with `--severities` or redirect to a file and search it instead of reading it whole.
- `mutation-testing` action: Agent that mutates the PR's changed code and looks for surviving mutations. Add missing tests for surviving mutations.
- `pre-mortem` action: Agent writing grounded future-failure scenarios for changed code. Fix valid findings without expanding scope.
- `code-review` action: Agent reviewing the code for errors first, then clarity, then spec and repo standards. Fix valid findings.
- cubic: AI-powered code review bot. Fix valid findings.

On a PR with the `strategy-integration` label, `mutation-testing` and `pre-mortem` do not run and their comments say "skipped: strategy-integration" — those stages give no verdict and have no findings to weigh. On these PRs `pr-verify-pass` counts only the SonarCloud and `code-review` findings; it is given once every check that did run is green, and every other rule in this skill stays.

A PR that changes any `strategies/*/reference/native_golden.json` must state in the PR body, per golden, which trades/stats (or slice hash) moved and why — the `regenerated.reason` recorded in the golden must be explained, not just asserted. A golden diff without that statement is a finding.

If you want a second AI-powered review bot, trigger CodeRabbit manually. Note limits: 3 reviews/h, max. 150 files/review.

While these tools help provide valuable insights, they can be wrong, and the agent actions usually run on weaker models than you. Accept a finding only with a concrete reason. Record the result in one PR comment that starts with `<!-- platform-pr-verify -->`: the head commit SHA you verified and every accepted finding across all tools, each with a one-line reason, or "No accepted findings". Edit this comment when findings change instead of adding a new one.

Wait for the checks with `python scripts/agents/wait_for_checks.py <N> --keep-going` (exit 3 means still running: run it again), not with a `sleep` loop or `gh pr checks --watch`.

When every check on the head commit has finished and is green, or each of its findings is fixed or accepted, add the `pr-verify-pass` label.
`pr-verify-pass` is valid only for the commit it was given on. Before you push a new commit to the PR, remove the label; after the push, run this skill again.
