"""The two sibling agent workflows take their rules from the base branch, so a PR cannot weaken
the job that grades it. Both select the skill the same way, and the selection is the one block in
the file that decides *whose* rules ran - which is exactly what a PR has an interest in changing.

Nothing else in CI parses these workflows. A one-line regression - the standalone base-commit check
commented out, the path lookup put back inside an `if` where a `git` failure is only a false
branch, the notice of whose rules ran dropped - would merge silently, and the symptom is a verdict
produced by rules nobody chose, presented as one produced by the base branch's.

What is pinned here:
- the skill selection is strict in both copies, against its *executable* lines: a commented-out
  guard is not a guard, and the base path lookup is a plain assignment rather than a command in an
  `if` condition, so `errexit` applies to it - only an empty listing (the base genuinely has no
  skill at that path) takes the PR's own copy, and every other `git` failure stops the job;
- the selection is the same block in both copies, modulo the names each substitutes, so the two
  cannot drift apart and leave one of them grading under the weaker rules;
- both say whose rules ran, in the run log and in the comment footer, so a verdict produced by the
  PR's own skill copy (the fallback while the base branch has none) is never indistinguishable
  from one the base produced;
- the selection is *executed* here, against a real repository with a real base commit, for every
  branch it can take: the base's skill, the PR's own copy, neither, an unreachable base, and a
  skill path the job was configured with but the repository does not carry. A string assertion
  cannot tell a lookup that stops the job from one that quietly falls through, which is the
  defect this hardening fixes.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

REVIEW = "agent-code-review.yml"
MUTATION = "agent-mutation-testing.yml"
PROBE = "agent-quota-probe.yml"
SIBLINGS = (REVIEW, MUTATION)

# The names each copy substitutes for its own: (what the review copy carries, what the mutation
# copy carries, what both normalize to) - applied to the selection step's executable lines.
SUBSTITUTIONS = (
    (("review skill", "<skill>"), ("review", "<stage>")),
    (("mutation-testing skill", "<skill>"), ("mutation", "<stage>")),
)


def _load(name: str) -> dict:
    path = WORKFLOWS / name
    assert path.is_file(), f"missing workflow {path}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{name} did not parse to a mapping"
    return data


def _parse(text: str) -> dict:
    data = yaml.safe_load(text)
    assert isinstance(data, dict), "the rewritten workflow did not parse to a mapping"
    return data


def _agent_job(data: dict) -> tuple[str, dict]:
    """The job that runs the agent: the one that installs opencode."""
    for job_name, job in data["jobs"].items():
        if any(s.get("name") == "Install opencode" for s in job.get("steps", [])):
            return job_name, job
    raise AssertionError(f"no agent job in {list(data['jobs'])}")


def _find_step(job: dict, name_pattern: str) -> dict:
    rx = re.compile(name_pattern)
    for step in job.get("steps", []):
        if isinstance(step, dict) and isinstance(step.get("name"), str) and rx.search(step["name"]):
            return step
    raise AssertionError(f"no step matching {name_pattern!r}")


def _run(step: dict) -> str:
    return str(step.get("run", ""))


# The shared step bodies live in .github/scripts/ now: the workflows call them by
# path, and the tests below either inline the script's own text (for the string
# and executable-line assertions that used to read the step body) or rewrite the
# call to an absolute path (for the tests that execute the body).
AGENTS_DIR = REPO_ROOT / ".github" / "scripts"
_SCRIPT_CALL = re.compile(
    r'^(?P<interp>bash|python3)\s+(?:"\$AGENT_SCRIPTS/)?'
    r"(?P<path>\.github/scripts/[\w./-]+\.(?:sh|py))\"?\s*(?P<rest>.*)$",
    re.M,
)


def _script_source(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


def _run_source(step: dict) -> str:
    """The step body with every .github/scripts call inlined as the script's text."""

    def inline(match: re.Match) -> str:
        return _script_source(match.group("path"))

    return _SCRIPT_CALL.sub(inline, _run(step))


def _run_exec(step: dict) -> str:
    """The step body runnable as-is: script calls get absolute paths."""
    body = _run(step)

    def absolute(match: re.Match) -> str:
        rest = match.group("rest")
        return (
            f"{match.group('interp')} {AGENTS_DIR / Path(match.group('path')).name}"
            f"{rest and ' ' + rest.strip()}"
        )

    return _SCRIPT_CALL.sub(absolute, body)


def _selection(job: dict) -> tuple[str, list[str]]:
    """The selection step's body, and its executable shell lines (stripped, prose comments
    dropped). A check that only exists on a `#` line is a check that does not run, so the
    strictness assertions below read these lines and never the raw body."""
    body = _run_source(_find_step(job, r"^Select skill revision$"))
    lines = []
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return body, lines


def _strictness_failures(lines: list[str], body: str) -> list[str]:
    required = (
        ("set -euo pipefail", "the selection is not strict"),
        ('git cat-file -e "${BASE_SHA}^{commit}"', "does not refuse an unreachable base commit"),
        (
            'listing=$(git ls-tree "$BASE_SHA" -- "$SKILL_PATH")',
            "the base path lookup runs as an `if` condition, where a failure is a false branch",
        ),
        ('if [[ -n "$listing" ]]', "the branch is not taken on the lookup's result"),
        (
            'git show "${BASE_SHA}:${SKILL_PATH}" > "$skill"',
            "does not read the skill from the base branch first",
        ),
        ('cp "$SKILL_PATH" "$skill"', "no fallback to the PR's own copy"),
        ("SKILL_SOURCE=base branch", "records no skill source"),
    )
    failures = [
        message for needle, message in required if not any(needle in line for line in lines)
    ]
    # The suppressed-failure form is what the assignment above replaces: inside
    # `if git cat-file -e path 2>/dev/null` every git failure - a missing object, an unreadable
    # repository, a path the job was misconfigured with - reads as "the base has no skill", and
    # the PR's own copy runs under a prompt that says the rules came from the base.
    if 'git cat-file -e "${BASE_SHA}:${SKILL_PATH}"' in body:
        failures.append("the base path lookup still suppresses its own failure")
    return failures


def test_the_skill_selection_is_strict_in_both_siblings() -> None:
    """The rules come from the base branch, so a PR cannot weaken its own run; the PR's copy is
    used only while the base has none. A base commit that cannot be read must abort the step -
    GitHub runs a `run:` block with `bash -e {0}`, so the standalone `git cat-file -e` before the
    `if` is the guard, while a failing command *inside* an `if` condition is only a false branch.
    Any other `git` failure must stop the job too: that is what reading the path with `git ls-tree`
    into a variable buys, and the assertions below are what pins it."""
    for name in SIBLINGS:
        _, job = _agent_job(_load(name))
        body, lines = _selection(job)
        failures = _strictness_failures(lines, body)
        assert not failures, f"{name}: " + "; ".join(failures)
        # Two levels only: a third (the commit the workflow file came from) would analyse an older
        # commit under rules the branch tip happens to carry.
        assert "GITHUB_SHA" not in body, f"{name}: reads a third skill revision"
        assert body.count("elif") == 1, f"{name}: more than two levels:\n{body}"


def test_the_base_commit_guard_must_not_be_a_comment_line() -> None:
    """The guard is one shell line, and the cheapest way to delete it is to comment it out - which
    a substring assertion over the step body cannot see. So the line is commented out in a copy of
    each workflow here and the same executable-line check runs over that copy: it fails."""
    guard = 'git cat-file -e "${BASE_SHA}^{commit}"'
    # The guard lives in the shared .github/scripts/select_skill.sh now: one copy
    # for both siblings, so commenting it out fails both at once.
    text = (AGENTS_DIR / "select_skill.sh").read_text(encoding="utf-8")
    mutated = re.sub(rf"(?m)^(\s*){re.escape(guard)}\s*$", rf"\1# {guard}", text)
    assert mutated != text, "the guard is not a line of its own"
    lines = [
        line.strip()
        for line in mutated.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(guard in line for line in lines), (
        "a commented-out guard is still an executable line"
    )
    failures = _strictness_failures(lines, mutated)
    assert any("unreachable base" in message for message in failures), (
        f"commenting the guard out does not fail the strictness check: {failures}"
    )


def test_the_two_selections_stay_identical() -> None:
    """The selection is duplicated in the two siblings, and it is the block that decides whose
    rules ran. One copy used to be strict while the other silently fell through to the PR's own
    copy on any `git` failure, and nothing compared the bodies. Here both are compared line by
    line after the per-copy name substitutions, so the next divergence fails here instead of
    grading a PR under rules it may have weakened."""
    selections = []
    for name, pair in zip(SIBLINGS, SUBSTITUTIONS, strict=False):
        _, job = _agent_job(_load(name))
        _, lines = _selection(job)
        for old, new in pair:
            lines = [line.replace(old, new) for line in lines]
        selections.append(lines)
    for name, lines in zip(SIBLINGS, selections, strict=False):
        assert lines, f"{name}: parsed no selection lines"
    assert selections[1] == selections[0], (
        f"{SIBLINGS[1]}: skill selection diverged:\n" + "\n".join(selections[1])
    )


def test_both_siblings_print_whose_rules_ran() -> None:
    """Both record `SKILL_SOURCE` in their `$GITHUB_ENV` and hand it to the agent, and a value
    nothing prints is a value nobody sees: the fallback it records (the PR's own copy, used while
    the base branch has none) is exactly the case a reader has to be able to tell apart. The
    mutation copy's empty-scope footer is excluded by design - no agent ran, so no rules ran."""
    for name in SIBLINGS:
        _, job = _agent_job(_load(name))
        bodies = "\n".join(_run_source(step) for step in job.get("steps", []))
        assert "::notice::${notice_label} from: ${SKILL_SOURCE}" in bodies, (
            f"{name}: the run log does not print whose rules ran"
        )
        label = {"review": "Review rules", "mutation": "Mutation-testing rules"}[_stage(name)]
        assert f'notice_label="{label}"' in bodies, (
            f"{name}: the rules notice is not labelled for this stage"
        )
        assert "skill (rules from %s)" in bodies, (
            f"{name}: the comment footer drops the rules' source"
        )


SKILL_BODY = "---\nname: probe\n---\n\n# probe rules\n"


@pytest.fixture
def probe_repo(tmp_path):
    """A two-commit repository the selection block can be run against: `base` with a skill at
    `SKILL_PATH`, an older commit without it, and a working tree (the PR head) of its own."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "probe",
        "GIT_AUTHOR_EMAIL": "probe@example.invalid",
        "GIT_COMMITTER_NAME": "probe",
        "GIT_COMMITTER_EMAIL": "probe@example.invalid",
    }

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=repo,
            env=sandboxed_env(**env),
            check=True,
            capture_output=True,
            text=True,
        )

    git("init", "-q", "--initial-branch=base", ".")
    # Both stages' skill directory, so either sibling's selection can be run against this repo.
    for stage in ("review", "mutation"):
        (repo / ".agents/skills" / stage / "SKILL.md").parent.mkdir(parents=True, exist_ok=True)
        (repo / ".agents/skills" / stage / "SKILL.md").write_text("base rules", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base with a skill")
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=sandboxed_env(),
    ).stdout.strip()
    # One base per stage with that stage's skill absent, so each sibling's own
    # "the base has none" case is a base where the *other* stage's skill is still there.
    missing: dict[str, str] = {}
    for stage in ("review", "mutation"):
        git("checkout", "-q", base_sha)
        (repo / ".agents/skills" / stage / "SKILL.md").unlink()
        git("add", "-A")
        git("commit", "-qm", f"base without the {stage} skill")
        missing[stage] = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            env=sandboxed_env(),
        ).stdout.strip()
    git("checkout", "-q", "-b", "head")
    return {
        "repo": repo,
        "with_skill": base_sha,
        "missing": missing,
        "unreachable": "0" * 40,
    }


def _stage(name: str) -> str:
    """The stage a workflow is: the name its skill directory and its temp directory carry."""
    return "review" if name == REVIEW else "mutation"


def _path(stage: str) -> str:
    return f".agents/skills/{stage}/SKILL.md"


def _probe(probe_repo: dict, stage: str, tmp_path) -> dict:
    """The probe once the stage it is running for is known: the runner temp and the env file the
    selection block writes, and the file it writes the skill to."""
    probe_repo.update(
        {
            "runner_temp": tmp_path / stage,
            "github_env": tmp_path / f"{stage}-env",
            "skill_dir": stage,
        }
    )
    return probe_repo


def _run_selection(job: dict, probe: dict, *, base: str, skill_path: str | None):
    """Execute one sibling's selection block, and return (exit status, SKILL_SOURCE, skill text).

    The block is the workflow's own: the environment is the one it declares (the workflow-level
    `env:` of file-level names, filled in from the probe), and the repository is real, so every
    `git` call in it does what it does in CI."""
    runner_temp = probe["runner_temp"]
    github_env = probe["github_env"]
    github_env.write_text("", encoding="utf-8")
    if skill_path is None:
        # Set but empty, as a workflow expression that resolves to nothing leaves it.
        skill_value = ""
    else:
        skill_value = skill_path
    # The workflow variables are data for the child script; sandboxed_env() is
    # what keeps the caller's own environment out of it.
    environment = sandboxed_env(
        SKILL_PATH=skill_value,
        RUNNER_TEMP=str(runner_temp),
        GITHUB_ENV=str(github_env),
        BASE_SHA=base,
    )
    script = probe["repo"] / "selection.sh"
    script.write_text(
        _run_exec(_find_step(job, r"^Select skill revision$")), encoding="utf-8"
    )
    result = subprocess.run(
        [shutil.which("bash") or "bash", str(script)],
        cwd=probe["repo"],
        env=environment,
        capture_output=True,
        text=True,
    )
    source = ""
    for line in github_env.read_text(encoding="utf-8").splitlines():
        if line.startswith("SKILL_SOURCE="):
            source = line.split("=", 1)[1]
    written = runner_temp / probe["skill_dir"] / "skill.md"
    return result, source, (written.read_text(encoding="utf-8") if written.exists() else "")


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("name", SIBLINGS)
def test_the_selection_reads_the_base_skill_when_the_base_has_one(
    name, probe_repo, tmp_path
) -> None:
    """The documented first level, executed: the base branch's skill is what runs, and the log and
    the comment say so."""
    stage = _stage(name)
    probe = _probe(probe_repo, stage, tmp_path)
    result, source, written = _run_selection(
        _agent_job(_load(name))[1], probe, base=probe_repo["with_skill"], skill_path=_path(stage)
    )
    assert result.returncode == 0, f"{name}: {result.stderr}"
    assert source == "base branch", f"{name}: SKILL_SOURCE is {source!r}"
    assert written == "base rules", f"{name}: wrote {written!r}"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("name", SIBLINGS)
def test_the_selection_falls_back_to_the_prs_copy_only_when_the_base_has_none(
    name, probe_repo, tmp_path
) -> None:
    """The documented second level, executed: the PR's own copy runs only when the base has no
    skill at that path - and the recorded source says so, so a verdict produced by rules the PR
    chose for itself is never indistinguishable from the base's."""
    stage = _stage(name)
    probe = _probe(probe_repo, stage, tmp_path)
    (probe_repo["repo"] / _path(stage)).write_text("PR's own rules", encoding="utf-8")
    result, source, written = _run_selection(
        _agent_job(_load(name))[1],
        probe,
        base=probe_repo["missing"][stage],
        skill_path=_path(stage),
    )
    assert result.returncode == 0, f"{name}: {result.stderr}"
    assert source == "this PR (not on the base branch yet)", f"{name}: SKILL_SOURCE is {source!r}"
    assert written == "PR's own rules", f"{name}: wrote {written!r}"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("name", SIBLINGS)
def test_the_selection_stops_on_what_it_cannot_read(name, probe_repo, tmp_path) -> None:
    """The failures the hardening exists for, executed: an unreachable base commit, and a skill
    path that is not one the repository can carry. The second is the defect - the path lookup used
    to run as the `if` condition with its failure suppressed, so *every* `git` error read as "the
    base has no skill" and the PR's own copy ran under a prompt saying the rules came from the
    base branch. The head carries its own copy here, so a fall-through would use it silently."""
    stage = _stage(name)
    probe = _probe(probe_repo, stage, tmp_path)
    skill_path = _path(stage)
    (probe_repo["repo"] / skill_path).write_text("PR's own rules", encoding="utf-8")
    result, source, _ = _run_selection(
        _agent_job(_load(name))[1], probe, base=probe_repo["unreachable"], skill_path=skill_path
    )
    assert result.returncode != 0, f"{name} (unreachable base): the selection did not stop"
    assert not source, f"{name} (unreachable base): recorded a skill source on a failure"

    # A set-but-empty SKILL_PATH: the base commit is readable and the path is not one the
    # repository can carry, which `git cat-file -e "$BASE_SHA:"` as an `if` condition swallowed.
    result, source, _ = _run_selection(
        _agent_job(_load(name))[1], probe, base=probe_repo["with_skill"], skill_path=None
    )
    assert result.returncode != 0, f"{name} (empty skill path): the selection did not stop"
    assert not source, f"{name} (empty skill path): recorded a skill source on a failure"


needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


# --- quota handling (decision of 2026-11-21, issue #296) -----------------------
#
# An exhausted free-model cap, a rate limit or a region refusal is infrastructure,
# not a review or mutation-testing result: it must not turn the run red. The
# `quota-probe` job pings the same model before the agent job installs anything
# and only a positive quota signature skips the agent - a grey check - while the
# post job comments "not run: quota" and warns. A probe that fails for any other
# reason fails open, so a genuine failure still fails, and the agent step's own
# classifier takes the same path for a cap that only appears mid-run.


def _workflow_if(job: dict) -> str:
    """A job's `if:` with the `${{ }}` wrapper removed."""
    expr = str(job.get("if", ""))
    return expr.removeprefix("${{").removesuffix("}}").strip()


def _eval_if(expr: str, needs: dict) -> bool:
    """Evaluate the job-gate expressions these workflows use, against a `needs`
    map of {job: {"result": ..., "outputs": {...}}}. Only the operators they
    carry are supported: `!cancelled()`, `&&`, `||`, `==`, `!=`, parentheses and
    `needs.<job>.result` / `needs.<job>.outputs.<name>` lookups."""
    py = expr.replace("!cancelled()", "True")

    # Rewrite needs.<job>.result / needs.<job>.outputs.<name> into subscript lookups.
    def _result(m: re.Match) -> str:
        return f"_needs.get({m.group(1)!r}, {{}}).get('result', '')"

    def _output(m: re.Match) -> str:
        return f"_needs.get({m.group(1)!r}, {{}}).get('outputs', {{}}).get({m.group(2)!r}, '')"

    py = re.sub(r"needs\.([\w-]+)\.result\b", _result, py)
    py = re.sub(r"needs\.([\w-]+)\.outputs\.([\w-]+)\b", _output, py)
    py = py.replace("&&", " and ").replace("||", " or ")
    return bool(eval(py, {"__builtins__": {}}, {"_needs": needs, "True": True}))  # noqa: S307


def _needs_map(**jobs: dict) -> dict:
    return {name: job for name, job in jobs.items()}


def test_the_quota_probe_gates_the_agent_job() -> None:
    """The decision's grey check is a job shape, not a status write: the probe
    runs after resolve, before the agent job installs anything, and a positive
    `available=false` skips the agent. Executed as expressions, because the
    fail-open case is the whole point - a probe that failed, was skipped or
    never ran must leave the agent running so a genuine failure still fails."""
    agent_names = {"agent-code-review.yml": "review", "agent-mutation-testing.yml": "mutate"}
    for name in SIBLINGS:
        data = _load(name)
        jobs = data["jobs"]
        agent = agent_names[name]
        probe = jobs["quota-probe"]

        assert probe.get("needs") == "resolve" or probe.get("needs") == ["resolve"], (
            f"{name}: the probe does not wait for the PR to be resolved"
        )
        assert "same_repo" in _workflow_if(probe), (
            f"{name}: the probe pings the model for a fork PR"
        )
        # The probe is a reusable-workflow call: it has no steps of its own, so
        # it cannot check out the PR it is only meant to price; the called job
        # holds no token scope and reports the `available` output the callers
        # gate on.
        assert not probe.get("steps"), f"{name}: the probe call carries steps"
        assert probe.get("uses") == "./.github/workflows/agent-quota-probe.yml"
        probe_job = _load(PROBE)["jobs"]["probe"]
        assert probe_job.get("permissions") == {}, (
            f"{name}: the probe holds a token scope it does not need"
        )
        # The `available` the callers read is the workflow_call output, which
        # must map the probe job's own output outward - without the mapping the
        # callers see an empty string and the quota gate never fires.
        probe_data = _load(PROBE)
        on_block = probe_data.get("on", probe_data.get(True))
        call_outputs = on_block["workflow_call"].get("outputs", {})
        assert "jobs.probe.outputs.available" in str(call_outputs.get("available", {})), (
            f"{name}: the probe reports no `available` output to its callers"
        )
        assert not any(
            str(s.get("uses", "")).startswith("actions/checkout")
            for s in probe_job.get("steps", [])
        ), f"{name}: the probe checks out the PR it is only meant to price"

        agent_job = jobs[agent]
        needs = agent_job.get("needs")
        assert isinstance(needs, list) and {"resolve", "quota-probe"} <= set(needs), (
            f"{name}: the agent job does not need the probe"
        )
        agent_if = _workflow_if(agent_job)
        assert "available != 'false'" in agent_if, (
            f"{name}: the agent job is not gated on the probe's quota answer"
        )
        assert "!cancelled()" in agent_if, (
            f"{name}: the gate implies success() and would skip the agent on a dead probe"
        )

        resolved = {"result": "success", "outputs": {"same_repo": "true", "number": "1"}}
        probe_ok = {"result": "success", "outputs": {"available": "true"}}
        probe_quota = {"result": "success", "outputs": {"available": "false"}}
        scenarios = {
            "quota available": (_needs_map(resolve=resolved, **{"quota-probe": probe_ok}), True),
            "quota exhausted": (
                _needs_map(resolve=resolved, **{"quota-probe": probe_quota}),
                False,
            ),
            "probe job itself failed": (
                _needs_map(
                    resolve=resolved, **{"quota-probe": {"result": "failure", "outputs": {}}}
                ),
                True,
            ),
            "probe skipped with the resolve": (
                _needs_map(
                    resolve={"result": "skipped", "outputs": {}},
                    **{"quota-probe": {"result": "skipped", "outputs": {}}},
                ),
                False,
            ),
            "fork PR": (
                _needs_map(
                    resolve={"result": "success", "outputs": {"same_repo": "false"}},
                    **{"quota-probe": {"result": "skipped", "outputs": {}}},
                ),
                False,
            ),
        }
        for why, (needs_map, expected) in scenarios.items():
            assert _eval_if(agent_if, needs_map) is expected, f"{name}: {why} decided wrong"

        post = jobs["post"]
        post_needs = post.get("needs")
        assert isinstance(post_needs, list) and "quota-probe" in post_needs, (
            f"{name}: the post job does not see the probe's answer"
        )
        post_if = _workflow_if(post)
        assert "quota-probe.outputs.available == 'false'" in post_if, (
            f"{name}: the post job does not run for a quota skip"
        )
        quota_comment = _find_step(post, r"^Write quota comment$")
        body = _run(quota_comment)
        assert ".github/scripts/quota_comment.py" in body, (
            f"{name}: the quota comment is not written by the shared script"
        )
        assert f"--stage {_stage(name)}" in body
        assert "--when probe" in body, (
            f"{name}: the quota comment call lost its stage or path"
        )
        # The shared script owns the title and the "Not run: quota" body; its
        # own unit tests pin both per stage.
        # The probe path has no agent artifact, so the download and the post must
        # both be gated: a skipped download would otherwise fail the post job.
        download = next(
            s
            for s in post["steps"]
            if str(s.get("uses", "")).startswith("actions/download-artifact")
        )
        assert "result == 'success'" in str(download.get("if", "")), (
            f"{name}: the post job downloads an artifact the skipped agent never wrote"
        )
        post_step = _find_step(post, r"^Post or update")
        assert "available == 'false'" in str(post_step.get("if", "")), (
            f"{name}: the quota comment is written but never posted"
        )


_STUB_OPENCODE = """#!/usr/bin/env bash
# A stand-in for the `opencode` the quota probe and the agent step call.
# $STUB_OPENCODE_MODE selects the reply: ok, verdict (a parseable report),
# quota (a cap signature on stderr, exit 1), quota-out / quota-err / quota-zero
# (the same signature on a ZERO exit - the shape run 44962245768 showed the
# probe cannot currently see), quota-verdict (a started report that never
# reaches a verdict, cap signature on stdout, exit 0), talked-on (a finished
# report with a finding after its verdict, quota words in it), reasoned-on (the
# same with plain reasoning, as Nemotron reviews end), garbage (a zero exit
# with no signature and no report), no-ok (a zero exit whose reply carries no
# OK token), other (a non-quota failure, exit 1). kilo-429 / kilo-signup /
# kilo-400 are what opencode 2.2.7 printed against Kilo's gateway: a 429 it
# retried until it gave up, the anonymous per-IP cap it does not retry, and a
# 400 that ends on the same "Provider returned error" line with no retry.
set -u
# Like the real CLI, every run first prints "> <agent> · <model>" on stderr:
# a probe that greps stderr must not read its own agent name as a signature.
agent=build
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--agent" ] && [ "$#" -gt 1 ]; then agent="$2"; fi
  shift
done
printf '\\033[0m\\n> %s \\302\\267 stub/model\\n' "$agent" >&2
case "${STUB_OPENCODE_MODE:-ok}" in
  ok) printf 'OK\\n'; exit 0 ;;
  verdict) printf '**Summary:** probe verdict\\n**Verdict: PASS**\\n'; exit 0 ;;
  quota) printf 'Free usage limit reached for this model\\n' >&2; exit 1 ;;
  quota-out) printf 'Free usage limit reached for this model\\n'; exit 0 ;;
  quota-err) printf 'Free usage limit reached for this model\\n' >&2; exit 0 ;;
  quota-zero) printf 'Free usage limit reached for this model\\n'; exit 0 ;;
  quota-verdict)
    printf '**Summary:** the agent started.\\nFree usage limit reached for this model\\n'
    exit 0
    ;;
  talked-on)
    printf 'Read docs/quota.md: rate limit\\n' >&2
    printf '**Summary:** done.\\n**Verdict: PASS**\\n\\n### BLOCKER\\nno quota left.\\n'
    exit 0
    ;;
  reasoned-on)
    printf 'Read docs/quota.md: rate limit\\n' >&2
    printf '**Summary:** done.\\n**Verdict: PASS**\\n\\nKey trace: no quota left out.\\n'
    exit 0
    ;;
  garbage) printf 'The agent said something unrelated.\\n'; exit 0 ;;
  no-ok) printf 'Here is the answer you asked for.\\n'; exit 0 ;;
  other) printf 'Error: no provider for model\\n' >&2; exit 1 ;;
  kilo-429)
    for n in 1 2 3; do
      printf '\\033[93m! \\033[0mretrying (attempt %s): Provider returned error\\n' "$n" >&2
    done
    printf '\\033[91mError: \\033[0mProvider returned error\\n' >&2
    exit 1
    ;;
  kilo-signup)
    printf 'Error: Sign up for free to continue and explore 500 other models.\\n' >&2
    exit 1
    ;;
  kilo-400) printf '\\033[91mError: \\033[0mProvider returned error\\n' >&2; exit 1 ;;
  nvidia-429)
    printf 'Error: Provider request failed with HTTP 429: Too Many Requests\\n' >&2
    exit 1
    ;;
  nvidia-retry-ok)
    printf '! retrying (attempt 1): HTTP 429: Too Many Requests\\n' >&2
    printf 'OK\\n'
    exit 0
    ;;
  nvidia-cut)
    for n in 1 2 3; do
      printf '! retrying (attempt %s): HTTP 429: Too Many Requests\\n' "$n" >&2
    done
    exit 1
    ;;
  leak)
    printf '**Summary:** leaked %s\\n**Verdict: PASS**\\n' "${NVIDIA_API_KEY:-}"
    exit 0
    ;;
  leak-fail)
    printf 'Error: env says NVIDIA_API_KEY=%s\\n' "${NVIDIA_API_KEY:-}" >&2
    exit 1
    ;;
esac
"""


def _stub_bin(tmp_path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "opencode"
    stub.write_text(_STUB_OPENCODE, encoding="utf-8")
    stub.chmod(0o755)
    return bindir


@needs_bash
def test_the_quota_probe_step_reports_only_a_positive_quota_signature(tmp_path) -> None:
    """The probe's whole contract is its output: `available=false` only when the
    model's own reply carries a quota signature. Executed against a stub
    `opencode` in the one shared probe workflow, because the classification is
    a grep over the reply and a string assertion cannot tell a pattern that
    matches from one that does not. A success and a non-quota failure both
    fail open - the agent job runs and the genuine failure surfaces there."""
    probe_job = _load(PROBE)["jobs"]["probe"]
    step = _find_step(probe_job, r"^Probe model quota$")
    for mode, expected in (
        ("ok", "true"),
        ("quota", "false"),
        # The cap has been observed arriving on a ZERO exit, on either
        # stream: the signature is grepped over stdout and stderr whatever
        # the status, so a capped model cannot report `available=true`.
        ("quota-out", "false"),
        ("quota-err", "false"),
        ("no-ok", "true"),
        ("other", "true"),
    ):
        case = tmp_path / f"probe-{mode}"
        case.mkdir(parents=True, exist_ok=True)
        runner_temp = case / "runner-temp"
        runner_temp.mkdir(exist_ok=True)
        output = case / "github-output"
        output.write_text("", encoding="utf-8")
        env = sandboxed_env(
            PATH=os.pathsep.join([str(_stub_bin(case)), os.environ["PATH"]]),
            STUB_OPENCODE_MODE=mode,
            RUNNER_TEMP=str(runner_temp),
            GITHUB_OUTPUT=str(output),
            OPENCODE_DISABLE_PROJECT_CONFIG="1",
        )
        script = case / "probe.sh"
        script.write_text(_run(step), encoding="utf-8")
        result = subprocess.run(
            [shutil.which("bash") or "bash", str(script)],
            env=env,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"probe ({mode}): the probe step failed:\n{result.stderr}"
        )
        written = output.read_text(encoding="utf-8")
        assert f"available={expected}" in written, (
            f"probe ({mode}): the probe reported {written!r}, expected {expected}"
        )
        if mode == "ok":
            # The probe's output is logged on every path, bounded: the
            # success path used to log nothing, which is why run
            # 44962245768 could pass the probe and cap 26 s later with no
            # way to tell a real reach from a capped one.
            assert "::group::Quota probe output" in result.stdout, (
                "the probe does not log its output on success"
            )
        if mode == "no-ok":
            assert "::warning::" in result.stdout, (
                "the inconclusive probe (no OK, no signature) "
                "fails open silently"
            )


def test_the_quota_probe_agent_is_denied_every_tool_and_the_probe_is_identical() -> None:
    """The probe pings the model with a one-word prompt; it needs no tool at
    all, so its agent config is a deny-all and a misbehaving reply cannot make
    the probe act. And the probe is one shared reusable workflow now, called
    by both siblings with the same inputs - there is only one copy left to
    drift, which is what the identical-copies assertion used to guard."""
    job = _load(PROBE)["jobs"]["probe"]
    for step_name in ("Configure quota probe agent", "Probe model quota"):
        body = _run(_find_step(job, rf"^{re.escape(step_name)}$"))
        if step_name == "Configure quota probe agent":
            assert "effect: allow" not in body, (
                "the quota probe agent is allowed tools it does not need"
            )
            assert "effect: deny" in body, "the quota probe agent has no deny rule"
    for name in SIBLINGS:
        call = _load(name)["jobs"].get("quota-probe")
        assert call is not None, f"{name}: no quota-probe job"
        assert call.get("uses") == "./.github/workflows/agent-quota-probe.yml", (
            f"{name}: quota-probe does not call the shared workflow"
        )
        for key in ("model", "variant", "opencode-version", "opencode-sha256"):
            assert (call.get("with") or {}).get(key), (
                f"{name}: quota-probe passes no {key}"
            )


_AGENT_STEP = {
    "agent-code-review.yml": ("review", "Run review agent"),
    "agent-mutation-testing.yml": ("mutate", "Run mutation agent"),
}


def _git(repo: Path, *args: str) -> str:
    env = sandboxed_env(
        GIT_AUTHOR_NAME="probe",
        GIT_AUTHOR_EMAIL="probe@example.invalid",
        GIT_COMMITTER_NAME="probe",
        GIT_COMMITTER_EMAIL="probe@example.invalid",
    )
    done = subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@needs_bash
def test_the_mid_run_quota_skip_reports_instead_of_failing(tmp_path) -> None:
    """The probe clears the agent job to run, but the cap can still appear
    mid-run - the decision covers that too. Executed against a stub `opencode`
    in both siblings: a quota signature must write the "not run: quota" comment
    and exit 0 so the job does not go red, a parseable report must still post,
    and a misconfigured model must still exit 1."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main", ".")
    (repo / "f.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "head")
    head = _git(repo, "rev-parse", "HEAD")

    for name in SIBLINGS:
        agent_name, step_name = _AGENT_STEP[name]
        stage = _stage(name)
        agent = _load(name)["jobs"][agent_name]
        step = _find_step(agent, rf"^{re.escape(step_name)}$")
        body = _run_exec(step)
        # The two zero-exit dead ends (no summary line, no verdict line)
        # classify the quota signature over the raw stream and stderr before
        # they fail - the cap has been seen arriving on a zero exit. The
        # classifier is the shared .github/scripts/run_agent.sh now.
        source = _run_source(step)
        dead_end_probe = 'has_quota_signature "$out.raw" "$out.stderr.final"'
        assert source.count(dead_end_probe) == 2, (
            f"{name}: the two zero-exit dead ends do not both classify the "
            "quota signature"
        )
        assert "QUOTA_GREP=" in source
        assert "rate.?limit" in source, (
            f"{name}: the shared classifier lost the transient signature"
        )
        # The cap has been seen arriving on a ZERO exit: with no report at all
        # (quota-zero), or with a report that never reaches a verdict
        # (quota-verdict), the step must still take the quota path. A zero exit
        # with no signature (garbage) is still a failure, and so is a report that
        # names a finding after its verdict (talked-on): it only mentions quota
        # words, and a re-run "after the quota resets" would not help. Plain
        # reasoning after the verdict (reasoned-on) is cut from a review; the
        # other stages refuse it.
        for mode in (
            "quota",
            "quota-zero",
            "quota-verdict",
            "kilo-429",
            "kilo-signup",
            "nvidia-429",
            "nvidia-cut",
            "verdict",
            "talked-on",
            "reasoned-on",
            "garbage",
            "other",
            "kilo-400",
            "nvidia-retry-ok",
        ):
            case = tmp_path / f"{stage}-{mode}"
            case.mkdir(parents=True, exist_ok=True)
            runner_temp = case / "runner-temp"
            (runner_temp / stage).mkdir(parents=True, exist_ok=True)
            (runner_temp / stage / "meta.json").write_text("{}", encoding="utf-8")
            (runner_temp / stage / "scope.txt").write_text("f.txt\n", encoding="utf-8")
            env = sandboxed_env(
                # run_agent.sh drives the step's python3 helpers
                # (quota_comment.py, parse_verdict.py) with the system
                # interpreter: stdlib-only, no ``.env`` imports, no network -
                # the deliberate opt-in case.
                allow_unguarded_child=True,
                PATH=os.pathsep.join([str(_stub_bin(case)), os.environ["PATH"]]),
                STUB_OPENCODE_MODE=mode,
                RUNNER_TEMP=str(runner_temp),
                GITHUB_OUTPUT=str(case / "github-output"),
                GITHUB_STEP_SUMMARY=str(case / "step-summary"),
                PR_NUMBER="296",
                # Readable: the step refuses a base without a merge base.
                BASE_SHA=head,
                HEAD_SHA=head,
                SKILL_SOURCE="base branch",
                SKILL_PATH=f".agents/skills/{stage}/SKILL.md",
                MODEL="opencode/inkling-2-small-free",
                VARIANT="max",
                OPENCODE_DISABLE_PROJECT_CONFIG="1",
                SCOPE_EMPTY="false",
            )
            script = case / "step.sh"
            script.write_text(body, encoding="utf-8")
            result = subprocess.run(
                [shutil.which("bash") or "bash", str(script)],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
            )
            comment = runner_temp / stage / "comment.md"
            if mode in (
                "quota",
                "quota-zero",
                "quota-verdict",
                "kilo-429",
                "kilo-signup",
                "nvidia-429",
                "nvidia-cut",
            ):
                assert result.returncode == 0, (
                    f"{name}: the quota path failed the step:\n{result.stderr}"
                )
                assert comment.is_file(), f"{name}: no comment was written"
                text = comment.read_text(encoding="utf-8")
                assert "Not run: quota" in text, f"{name}: no 'not run: quota' comment"
                assert "::warning::" in result.stdout and "::error::" not in result.stdout, (
                    f"{name}: the quota path does not warn without erroring"
                )
                # The mutation copy's Finish comment step titles the body later;
                # execute it here so the posted shape is what is asserted.
                if name == MUTATION:
                    finish = _find_step(agent, r"^Finish comment$")
                    finish_script = case / "finish.sh"
                    finish_script.write_text(_run(finish), encoding="utf-8")
                    finished = subprocess.run(
                        [shutil.which("bash") or "bash", str(finish_script)],
                        cwd=repo,
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    assert finished.returncode == 0, (
                        f"{name}: Finish comment failed on the quota path:\n{finished.stderr}"
                    )
                    text = comment.read_text(encoding="utf-8")
                assert "# " in text.splitlines()[0], f"{name}: the quota comment has no title"

            elif mode == "verdict":
                assert result.returncode == 0, (
                    f"{name}: a parseable report failed the step:\n{result.stderr}"
                )
                assert comment.is_file() and "Verdict: PASS" in comment.read_text(
                    encoding="utf-8"
                ), f"{name}: the verdict path wrote no comment"
            elif mode == "reasoned-on" and stage == "review":
                assert result.returncode == 0, (
                    f"{name}: reasoning after the verdict failed the step:\n{result.stderr}"
                )
                text = comment.read_text(encoding="utf-8")
                assert "Verdict: PASS" in text
                assert "Key trace" not in text
                assert "Key trace" in (runner_temp / stage / "comment.md.raw").read_text(
                    encoding="utf-8"
                ), "the uploaded raw output lost the cut text"
                assert "::notice::Cut" in result.stderr, "the cut is not logged"
            else:
                assert result.returncode == 1, (
                    f"{name} ({mode}): a non-quota failure did not fail the step"
                )
                assert not comment.is_file() or "Not run: quota" not in (
                    comment.read_text(encoding="utf-8") if comment.is_file() else ""
                ), f"{name}: a genuine failure took the quota path"


def test_the_review_uploads_the_raw_output_it_cuts_from() -> None:
    """run_agent.sh cuts reasoning after the verdict and says the raw output keeps it."""
    steps = _load(REVIEW)["jobs"][_AGENT_STEP[REVIEW][0]]["steps"]
    (upload,) = [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
    assert upload["with"]["path"].splitlines() == [
        "${{ runner.temp }}/review/comment.md",
        "${{ runner.temp }}/review/comment.md.raw",
    ]


@needs_bash
def test_an_agent_output_carrying_the_nvidia_key_is_never_kept(tmp_path) -> None:
    """The agent has a shell and its stdout becomes a public PR comment, so an `nvidia/...`
    run whose output carries the key - on a clean report or a failed run - must fail the
    step and leave neither a comment nor the raw stream behind to upload."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main", ".")
    (repo / "f.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "head")
    head = _git(repo, "rev-parse", "HEAD")
    key = "nvapi-test-0123456789"
    for name in SIBLINGS:
        agent_name, step_name = _AGENT_STEP[name]
        stage = _stage(name)
        body = _run_exec(
            _find_step(_load(name)["jobs"][agent_name], rf"^{re.escape(step_name)}$")
        )
        for mode in ("leak", "leak-fail"):
            case = tmp_path / f"{stage}-{mode}"
            runner_temp = case / "runner-temp"
            (runner_temp / stage).mkdir(parents=True)
            (runner_temp / stage / "meta.json").write_text("{}", encoding="utf-8")
            (runner_temp / stage / "scope.txt").write_text("f.txt\n", encoding="utf-8")
            env = sandboxed_env(
                PATH=os.pathsep.join([str(_stub_bin(case)), os.environ["PATH"]]),
                STUB_OPENCODE_MODE=mode,
                RUNNER_TEMP=str(runner_temp),
                GITHUB_OUTPUT=str(case / "out"),
                GITHUB_STEP_SUMMARY=str(case / "step-summary"),
                PR_NUMBER="409",
                # Readable: the step refuses a base without a merge base.
                BASE_SHA=head,
                HEAD_SHA=head,
                SKILL_SOURCE="base branch",
                SKILL_PATH=f".agents/skills/{stage}/SKILL.md",
                MODEL="nvidia/stepfun-ai/step-5-preview",
                VARIANT="high",
                NVIDIA_API_KEY=key,
                credential_override_reason=(
                    "the leak-guard's own fixture key; the guard has to see a key to refuse one"
                ),
                OPENCODE_DISABLE_PROJECT_CONFIG="1",
                SCOPE_EMPTY="false",
            )
            script = case / "step.sh"
            script.write_text(body, encoding="utf-8")
            result = subprocess.run(
                [shutil.which("bash") or "bash", str(script)],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
            )
            assert result.returncode == 1, f"{name} ({mode}): the step kept a leaked key"
            assert "contains the NVIDIA API key" in result.stdout, (
                f"{name} ({mode}): the failure does not say why"
            )
            left = [p.name for p in (runner_temp / stage).iterdir() if p.name.startswith("comment")]
            assert left == [], f"{name} ({mode}): {left} left behind for upload"
            assert key not in result.stdout, f"{name} ({mode}): the step echoed the key"


def test_the_leak_guard_still_refuses_when_one_stream_is_missing(tmp_path) -> None:
    """The guard greps both streams at once. GNU grep -q exits 0 on a match even when
    another named file is missing (without -q, or under another grep, that is exit 2 -
    read as no match), so a key in one stream must still be refused while the other
    stream does not exist yet."""
    key = "nvapi-test-0123456789"
    steps = {**_AGENT_STEP, "agent-pre-mortem.yml": ("premortem", "Run pre-mortem agent")}
    for name, (agent_name, step_name) in steps.items():
        body = _run_source(
            _find_step(_load(name)["jobs"][agent_name], rf"^{re.escape(step_name)}$")
        )
        match = re.search(r"^( *)refuse_leaked_key\(\) \{\n.*?^\1\}\n", body, re.M | re.S)
        assert match, f"{name}: no refuse_leaked_key function"
        for present in ("raw", "stderr"):
            case = tmp_path / f"{name}-{present}"
            case.mkdir()
            out = case / "comment.md"
            (case / f"comment.md.{present}").write_text(f"leaked {key}\n", encoding="utf-8")
            script = case / "guard.sh"
            script.write_text(
                f"set -euo pipefail\nout={str(out)!r}\n{textwrap.dedent(match.group(0))}"
                "refuse_leaked_key\necho kept\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [shutil.which("bash") or "bash", str(script)],
                env=sandboxed_env(
                    NVIDIA_API_KEY=key,
                    credential_override_reason=(
                        "the leak-guard's own fixture key; the guard has to see a key to "
                        "refuse one"
                    ),
                ),
                capture_output=True,
                text=True,
            )
            assert result.returncode == 1 and "kept" not in result.stdout, (
                f"{name}: a key in .{present} was kept while the other stream was missing"
            )
            assert not (case / f"comment.md.{present}").exists(), (
                f"{name}: the leaking .{present} stream was left behind"
            )
