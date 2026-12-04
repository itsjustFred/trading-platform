#!/usr/bin/env bash
# Decide whether the agent job's checkout may be posted from, and on the
# quota path undo what a cut-off run left behind. This is the shared, single
# copy of what used to be the mutation job's inline "Check checkout is
# unchanged" step; the review and pre-mortem stages keep their own guard
# inside run_agent.sh - it runs after the verdict parse, and the quota path
# exits 0 before either check (their agents may not edit at all, so a dirty
# tree on a normally finished run still fails there).
#
# The mutation agent is allowed to edit files while it works - applying a
# mutation is the job - so a dirty tree or a moved HEAD is only a problem
# once the run is over: what is left must be exactly the analysed commit.
#
# Two outcomes, classified by the run step's verdict, never re-derived here
# (the quota detector is run_agent.sh's has_quota_signature; this script only
# reads its `quota` output via $QUOTA):
#
#   QUOTA=true + checkout changed  -> the run was cut off mid-work (issue
#     #568: a provider 429 / usage limit can stop the agent between applying
#     a mutation and reverting it). That is the same transient infra failure
#     the "not run: quota" comment already reports, not an agent bug: revert
#     the job's own checkout and let the quota comment post. The revert is
#     `git reset --hard "$HEAD_SHA"` plus `git clean -fd` - reset covers the
#     index and a commit the agent may have made, which `git checkout -- .`
#     alone would not - and both run only inside this job's checkout, which
#     actions/checkout created for this run alone.
#   otherwise + checkout changed  -> a run that finished normally (or was
#     never classified as quota) left changes behind: a genuine agent bug,
#     so the step fails and posts nothing.
#
# Environment: HEAD_SHA (the analysed commit, from the job env) and QUOTA
# (the run step's `quota` output: 'true' only on the mid-run quota path).
set -euo pipefail

if [[ "$(git rev-parse HEAD)" != "$HEAD_SHA" ]] || [[ -n "$(git status --porcelain)" ]]; then
  if [[ "${QUOTA:-}" = "true" ]]; then
    echo "::warning::The agent run ended on quota and left the checkout modified; reverting it so the 'not run: quota' result can post."
    git status --porcelain
    git diff "$HEAD_SHA"
    git reset --hard "$HEAD_SHA"
    git clean -fd
    if [[ "$(git rev-parse HEAD)" != "$HEAD_SHA" ]] || [[ -n "$(git status --porcelain)" ]]; then
      echo "::error::The checkout was still modified after the quota revert; not posting."
      git status --porcelain
      git diff
      exit 1
    fi
    exit 0
  fi
  echo "::error::The checkout was modified (a mutation may not have been reverted); not posting."
  git status --porcelain
  git diff
  exit 1
fi
