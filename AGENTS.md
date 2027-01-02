# AGENTS.md

This repo executes live trades as well as critical backtests and has a very high standard for correctness, reliability, clarity, maintainability and testing.
Production and CI run on Linux only; Windows is used only for MT5 backtests, so scripts need not be Windows/macOS-portable — Windows-specific code is kept only where the MT5 backtest path needs it.
When creating an issue or PR, mention model as well as harness at the bottom of its body. If using t3code, include that as well, but don't leave out original harness.
Unless explicitly told, never push directly to main.
Use conventional commit style messages unless not appropriate.
If making changes, also check if you need to update other things such as docs, skills, etc.
Docs reference code as `path/to/file.py::symbol`, never `file.py:line`; `python scripts/ci/check_doc_refs.py` enforces it in CI (see `docs/README.md`).
Work in your own git worktree on a fresh `origin/main`, never in the main checkout: the live daemon runs from it. Claude Code sessions get the `scripts/agents/guard_shell.py` PreToolUse hook automatically via `.claude/settings.json` (other harnesses are not covered by the hook).

## Tests

Do NOT weaken, remove, bypass or rewrite a test just to achieve a passing result, instead fix the underlying problem. Change tests only when the task changes or you can independently identify that the test is wrong.
Bug fixes start with a test that fails on the unfixed code; say in the PR that it failed before the fix. New behaviour on the money path (`live_runner`, `risk`, the backtest engines, sizing) is written test-first: the test lands in the same PR and fails without the change.
Install the dev tooling with `uv sync --frozen --all-extras` and run `uv run ruff check <changed files>` and `uv run mypy` (no arguments) before a PR. CI blocks on every ruff finding except E501 (line length, still advisory because of a backlog). In the main checkout the guard hook blocks plain `uv run` (it can mutate the daemon's venv) - use `uv run --no-sync ...` there.
In `frontend/`, check with `npm run typecheck` and `npm run lint`: they reuse results for unchanged files, a bare `tsc -b` or `eslint .` starts over.
The test sandbox (see `tests/conftest.py`) guards only the pytest process: a test that starts a Python subprocess must hand it `sandboxed_env()` (from `tests/conftest.py`; the static scan in `tests/test_subprocess_env_contract.py` fails a spawn call without it), or a child importing `shared.constants` loads the checkout's real `.env` and resolves the real `.accounts.env` path.

## Issues

When creating an issue, give the appropriate labels. If things are unclear, give the `needs-decision` label. This signals that a maintainer needs to look at the issue and decide on unclear points, like open questions.

## Pull Requests

Before starting work, check open PRs for an existing PR on this issue, and do not submit a competing one unless explicitly told by the user, instead add useful context or an alternative approach.
Before creating a PR, make sure to have a complete, review-ready change. This includes running all relevant tests making sure none fails. You don't need to run the full test suite locally, but at least the tests for the code you've changed and code that uses it. If a required check cannot run, report the limitation and do not claim the change is ready. Strategy tests that need real market data skip unless `TP_TEST_OHLCV_DIR` points at an OHLCV directory; a skip is not a pass. In CI the `ohlcv-data-tests` workflow syncs the pinned Dukascopy windows from R2 and runs them — see `docs/DATA_SOURCES.md` "R2 sync in CI".
Include test coverage for the change.
To wait for a PR's checks, run `python scripts/agents/wait_for_checks.py <PR>`: it returns when all checks are done, at the first failure, or after 9 minutes (exit 3: run it again). Do not poll with `sleep N; gh pr checks`, and do not use `gh pr checks --watch`, which has no time limit. If your harness can watch a PR for you (t3code: `watch_pull_request`), use that instead.
Treat the project CI as a confirmation of the locally validated change, do not rely on an open PR as the primary development loop.
After you're done with the work and have added it to the PR, run the skill in `.agents/skills/platform-pr-verify` as a verification pipeline, unless instructed otherwise.
A PR that changes anything a user sees in the frontend carries screenshots of what is new or changed, in the PR description, so the reviewer can judge it without checking out the branch. Take them from a local `vite preview` build of the branch (mock the API if needed and say so), push the images to the orphan `pr-assets` branch under `<PR number>/`, and embed them as `https://raw.githubusercontent.com/<owner>/<repo>/pr-assets/<PR number>/<file>.png`. Never show account ids, balances or other private data in a screenshot.
When your work on a PR is done and a human needs to review it because an agent's review is not enough (e.g. a behaviour change on the live-trading path, a judgement call the issue leaves open, or something a human directly touches like the frontend), add the `ready-for-human` label and say in a comment what the human should look at.
When referencing an issue, include it in the PR description, but not in the title.
After merging a PR that fully solves an issue, close the issue unless told otherwise. If it only partly solves it, leave it open and comment remaining scope with PR link.
When being asked whether you are confident to merge a PR, also look at the checks and read the comment for accepted findings and check that `pr-verify-pass` was given on the current head. If you think these aren't ok, say so. When giving reasons why you are not confident, list all of them. If you are confident and a `<model>-confident` label exists for your model (e.g. `opus-confident`), add it.
To merge several PRs, or one that is behind main, run `python scripts/agents/merge_batch.py <PR> <PR> ...`: it tests them together on the current main in one CI run and then squash-merges each one, without touching their branches (exit 3: run it again). Do not merge a PR that is behind main any other way. Pass `--human-approved <PR>` only for a PR the maintainer told you to merge.
Update the live checkout only to a commit on main whose `ci-main` run is green.
When merging a PR, use squash-merge and set the commit message to use the format `<type>(<scope>): <description> (#<number>)`, e.g. `fix(optimizer): annualise Sharpe at measured observation density (#392)`.
