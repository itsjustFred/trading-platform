"""CI workflow contract for #297: concurrency, uv cache, seam scope, agent gates.

Each assertion pins a property whose regression would be invisible in a green
build: a dropped `cancel-in-progress` only shows up as wasted runner minutes, a
lost `enable-cache` only as slower syncs, and a draft gate removed from an
agent workflow only as quota spent on unfinished PRs.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _on_block(workflow: dict) -> dict:
    # PyYAML resolves the bare key `on` to True (YAML 1.1); accept both.
    return workflow.get("on", workflow.get(True))


def _uses_steps(workflow: dict) -> list[str]:
    return [
        step["uses"]
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
        if "uses" in step
    ]


def _run_commands(workflow: dict) -> list[str]:
    return [
        " ".join(step["run"].split())
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
        if isinstance(step.get("run"), str)
    ]


def test_ohlcv_golden_modules_are_strict_gated() -> None:
    """Every ``tests/strategies/test_native_goldens*.py`` module must fail,
    not skip, in ohlcv-data-tests: covered by an ``--also-money-path``
    pattern and kept out of the lenient ``tests/strategies`` pytest run.

    Derived from disk so a second golden module cannot slip into the
    lenient step and lose its dataset gate silently.
    """
    workflow = _workflow("ohlcv-data-tests.yml")
    runs = _run_commands(workflow)
    strategies_dir = ROOT / "tests" / "strategies"
    # Derive the module set from what the tests actually do, not a filename
    # prefix: any module that drives the golden discovery/regeneration
    # helpers is a golden-backed module and needs the strict gate.
    stems = sorted(
        path.stem
        for path in strategies_dir.glob("test_*.py")
        if "discover_goldens" in path.read_text(encoding="utf-8")
        or "build_golden_payload" in path.read_text(encoding="utf-8")
    )
    assert stems, "expected tests/strategies/test_native_goldens.py to exist"

    strict_patterns = [
        re.compile(pattern)
        for command in runs
        for pattern in re.findall(r"--also-money-path\s+'([^']+)'", command)
    ]
    assert strict_patterns, (
        "ohlcv-data-tests must pass --also-money-path to skip_report.py"
    )

    # Run commands that invoke pytest on the strategies directory itself
    # (the lenient step); ``tests/strategies/<file>`` arguments do not match
    # because a path character follows the directory name.
    lenient_runs = [
        command
        for command in runs
        if "pytest" in command
        and re.search(r"(?<!\S)tests/strategies(?!\S)", command)
    ]
    assert lenient_runs, "ohlcv-data-tests must run the lenient strategies step"

    for stem in stems:
        module = f"tests.strategies.{stem}"
        assert any(pattern.search(module) for pattern in strict_patterns), (
            f"{module} is not covered by --also-money-path: a dataset "
            "skip would pass the skip report"
        )
        assert any(
            f"--ignore=tests/strategies/{stem}.py" in command
            for command in lenient_runs
        ), (
            f"{stem} is not --ignore'd in the lenient strategies step: "
            "it would run without FAIL_ON_MISSING_DATA=1"
        )

    # And a dedicated step must actually execute each module under the
    # strict flag: --ignore plus --also-money-path alone would stay green
    # while the goldens ran nowhere with data.
    steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
    ]
    for stem in stems:
        target = f"tests/strategies/{stem}.py"
        strict_steps = [
            step
            for step in steps
            if target in str(step.get("run", ""))
            and "FAIL_ON_MISSING_DATA" in str(step.get("env", {}))
        ]
        assert strict_steps, (
            f"no workflow step runs {target} with "
            "FAIL_ON_MISSING_DATA set: the golden would never execute "
            "against the synced dataset"
        )


def test_composite_actions_never_interpolate_inputs_into_run_blocks() -> None:
    """A `${{ inputs.* }}` inside a composite action's ``run:`` is substituted
    before bash sees it, so a metacharacter in the value is shell code in a
    step that may hold secrets (fetch-ohlcv runs beside R2_* credentials).
    Every input must reach the script through ``env:`` and be referenced as
    ``$VAR`` instead. github.workspace and step outputs are runner-controlled
    or already-validated and stay allowed."""
    actions_dir = ROOT / ".github" / "actions"
    action_files = sorted(actions_dir.glob("*/action.yml"))
    assert action_files, "expected at least one composite action"
    for action_file in action_files:
        doc = yaml.safe_load(action_file.read_text(encoding="utf-8"))
        runs = (doc.get("runs") or {})
        for step in runs.get("steps") or []:
            run = step.get("run")
            if not isinstance(run, str):
                continue
            assert "${{ inputs." not in run, (
                f"{action_file}: step {step.get('name', step.get('id', '?'))!r} "
                "interpolates an input into run: — pass it via env: instead"
            )


def test_backtest_job_workflow_stamps_correlation_id_and_sanitizes_upload() -> None:
    """The dispatch script finds its run by the correlation id in the run
    name, and the public artifact must not carry per-bar indicator series:
    a sanitize step has to run between `runner.job run` and upload-artifact."""
    workflow = _workflow("backtest-job.yml")
    on = _on_block(workflow)
    inputs = on["workflow_dispatch"]["inputs"]
    assert "correlation_id" in inputs, (
        "the dispatch script correlates its run through this input"
    )
    run_name = str(workflow.get("run-name", ""))
    assert "correlation_id" in run_name, (
        "run-name must expose the correlation id so `gh run list` can match it"
    )

    steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
    ]
    names = [str(step.get("name", "")) for step in steps]
    sanitize_at = next(
        (i for i, n in enumerate(names) if "sanitize" in n.lower() or "strip" in n.lower()),
        None,
    )
    upload_at = next(
        (i for i, step in enumerate(steps) if "upload-artifact" in str(step.get("uses", ""))),
        None,
    )
    assert sanitize_at is not None, (
        "no step strips per-bar series from result.json before upload"
    )
    assert upload_at is not None, "no upload-artifact step found"
    assert sanitize_at < upload_at, (
        "the sanitize step must run before upload-artifact"
    )
    assert steps[sanitize_at].get("if") == "always()", (
        "sanitize must run even when the job set failed, like the upload"
    )
    # The upload protects a PUBLIC artifact: it must fail closed. Gating on
    # always() alone would ship the unsanitized tree whenever the sanitize
    # step itself fails or is cancelled.
    sanitize_id = steps[sanitize_at].get("id")
    assert sanitize_id, "the sanitize step needs an id for the upload gate"
    upload_if = str(steps[upload_at].get("if", ""))
    assert "always()" in upload_if, (
        "upload must still run after a failed job set (partial results)"
    )
    assert f"steps.{sanitize_id}.outcome == 'success'" in upload_if, (
        f"upload must be gated on the sanitize step succeeding, got {upload_if!r}"
    )


def test_backtest_job_runner_override_matches_platform_pattern() -> None:
    """#556: the runner must be switchable per dispatch. backtest-job.yml
    takes the same `runner` input as backtest-platform.yml and resolves it
    the same way — input, then vars.BACKTEST_RUNNER, then ubuntu-latest.
    The value feeds runs-on only; a run: block must never see an inline
    `${{ inputs.runner }}` (env var or nothing)."""
    job = _workflow("backtest-job.yml")
    platform = _workflow("backtest-platform.yml")

    inputs = _on_block(job)["workflow_dispatch"]["inputs"]
    assert "runner" in inputs, "backtest-job.yml needs the runner input"
    platform_on = _on_block(platform)
    runner_input = inputs["runner"]
    # The WHOLE input block must match, not only description and default: a
    # drifted `type` or `required` changes what a dispatch accepts. Both
    # entry points of backtest-platform.yml carry the same block.
    for entry in ("workflow_call", "workflow_dispatch"):
        assert runner_input == platform_on[entry]["inputs"]["runner"], (
            f"backtest-job.yml's runner input differs from backtest-platform.yml's "
            f"{entry} runner input"
        )
    assert runner_input.get("default") == ""

    resolved_runner = "${{ inputs.runner || vars.BACKTEST_RUNNER || 'ubuntu-latest' }}"
    assert str(job["jobs"]["run"]["runs-on"]) == resolved_runner
    # The comment above and the docs both claim the same resolution chain as
    # backtest-platform.yml; only the expression string holds that claim —
    # pinning the input block alone stays green if the platform workflow's
    # own runs-on drifts.
    assert str(platform["jobs"]["platform"]["runs-on"]) == resolved_runner

    for job_def in job["jobs"].values():
        # Job-level env/defaults/container/services reach a shell the same
        # way step-level values do; only runs-on may read the label.
        for key, value in job_def.items():
            if key in ("runs-on", "steps"):
                continue
            assert "inputs.runner" not in str(value), (
                f"job-level {key}: reads the runner input — only runs-on may"
            )
        for step in job_def.get("steps") or []:
            run = step.get("run")
            if isinstance(run, str):
                assert "inputs.runner" not in run, (
                    f"step {step.get('name', '?')!r} interpolates the runner "
                    "input into run: — pass it via env: instead"
                )
            # with: values reach actions (cache keys, composite inputs) just
            # as unfiltered; only runs-on and run-name may read the label.
            for value in (step.get("with") or {}).values():
                assert "inputs.runner" not in str(value), (
                    f"step {step.get('name', '?')!r} passes the runner input "
                    "into with:"
                )
            # env: and uses: are the other two ways into a step: an env var
            # holding the label reaches an unquoted `$VAR` in run:, and a
            # composite action gets it as an input.
            for value in (step.get("env") or {}).values():
                assert "inputs.runner" not in str(value), (
                    f"step {step.get('name', '?')!r} puts the runner input "
                    "into env:"
                )
            assert "inputs.runner" not in str(step.get("uses", "")), (
                f"step {step.get('name', '?')!r} passes the runner input to uses:"
            )

    # Provenance: the resolved label is stamped into the run title next to
    # the correlation id, so every dispatched run shows where it ran. The
    # prefix is what dispatch_backtest_job matches on, so pin it too.
    assert str(job["run-name"]).startswith("backtest-job"), (
        "the dispatcher matches run-name by its 'backtest-job [<id>]' prefix"
    )
    assert (
        "inputs.runner || vars.BACKTEST_RUNNER || 'ubuntu-latest'"
        in str(job["run-name"])
    )


_RUN_NAME_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
_CORRELATION_FORMAT = re.compile(
    r"^\s*inputs\.correlation_id != ''\s*&&\s*format\('([^']*)',\s*"
    r"inputs\.correlation_id\)\s*\|\|\s*''\s*$"
)
_RUNNER_EXPRESSION = "inputs.runner || vars.BACKTEST_RUNNER || 'ubuntu-latest'"


def _render_run_name(run_name: str, *, correlation_id: str, runner: str) -> str:
    """The title GitHub gives a run: ``run-name`` with its expressions evaluated.

    Understands only the two expressions ``backtest-job.yml`` uses; any other
    ``${{ }}`` fails loudly, so a changed run-name cannot slip past the
    dispatcher contract unrendered.
    """

    def evaluate(match: re.Match[str]) -> str:
        expression = match.group(1)
        correlation = _CORRELATION_FORMAT.match(expression)
        if correlation is not None:
            # ``inputs.correlation_id != '' && format(...) || ''``
            if not correlation_id:
                return ""
            return correlation.group(1).replace("{0}", correlation_id)
        if expression.strip() == _RUNNER_EXPRESSION:
            return runner
        raise AssertionError(
            f"run-name expression {expression.strip()!r} is not one this contract "
            "test knows how to render; extend _render_run_name together with "
            "scripts/dispatch_backtest_job.py::_wait_for_run"
        )

    return _RUN_NAME_EXPRESSION.sub(evaluate, run_name)


def test_dispatcher_finds_the_run_title_the_workflow_produces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run title is derived from ``backtest-job.yml``, not a second literal.

    ``scripts/dispatch_backtest_job.py::RUN_NAME_PREFIX`` and the workflow's
    ``run-name`` are two spellings of one contract. Rendering the real
    ``run-name`` and feeding it to the real ``_wait_for_run`` fails here when
    either side is renamed, instead of as a 180 s "run did not appear" timeout
    in a live dispatch.
    """
    from scripts import dispatch_backtest_job as dj

    run_name = str(_workflow("backtest-job.yml")["run-name"])
    correlation_id = "abc123def456"
    title = _render_run_name(run_name, correlation_id=correlation_id, runner="ubuntu-latest")

    assert title.startswith(f"{dj.RUN_NAME_PREFIX} [{correlation_id}]"), (
        f"run-name renders {title!r}; the dispatcher matches "
        f"{dj.RUN_NAME_PREFIX!r} + ' [<correlation id>]'"
    )
    assert "ubuntu-latest" in title, "the resolved runner label belongs in the title"
    # A dispatch without an id must not fake the bracketed field.
    assert not _render_run_name(
        run_name, correlation_id="", runner="ubuntu-latest"
    ).startswith(f"{dj.RUN_NAME_PREFIX} [")

    monkeypatch.setattr(dj, "_run_titles", lambda ref, repo: {7: "other [zzz] on x", 42: title})
    monkeypatch.setattr(dj, "_sleep", lambda seconds: None)
    assert dj._wait_for_run(correlation_id, "main", "", polls=1, interval=0.0) == 42


def test_ci_cancels_only_superseded_pr_runs() -> None:
    workflow = _workflow("ci.yml")
    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict), "ci.yml must declare a concurrency group"

    # GitHub keeps one running and one *pending* run per group: a shared
    # non-PR group would let a newer main push silently drop a queued one, so
    # the group must key PR runs on the PR number and give every other event
    # a group unique to the run itself.
    group = str(concurrency["group"])
    assert "github.event.pull_request.number" in group, group
    assert "github.run_id" in group, (
        "non-PR events must group on the run id: keying them on the ref would "
        "let one queued main push cancel another's pending run"
    )
    assert "github.ref" not in group, group

    cancel = str(concurrency["cancel-in-progress"])
    assert "pull_request" in cancel, (
        "cancel-in-progress must be scoped to PR runs: cancelling a queued "
        "main push would leave a merged commit with no verdict"
    )


def test_ci_uses_setup_uv_with_cache() -> None:
    workflow = _workflow("ci.yml")
    uses = _uses_steps(workflow)
    setup_uv = [u for u in uses if u.startswith("astral-sh/setup-uv@")]
    assert setup_uv, "ci.yml must install uv via astral-sh/setup-uv"
    # Sonar S7637: third-party actions are pinned to a full commit SHA, with
    # the human-readable tag kept as a trailing comment in the workflow.
    ref = setup_uv[0].split("@", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{40}", ref), (
        f"setup-uv must be pinned to a full commit SHA, got {ref!r}"
    )

    steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert steps, "ci.yml must configure the setup-uv step"
    enable_cache = steps[0].get("with", {}).get("enable-cache")
    assert enable_cache is True, (
        "the uv cache must be enabled explicitly so `uv sync --frozen` does "
        "not re-fetch the environment on every run"
    )
    # The old pip install must not come back next to the action.
    assert not any("pip install" in c and "uv==" in c for c in _run_commands(workflow))


def test_ruff_seam_scope_is_config_not_a_hand_list() -> None:
    seams = ROOT / "ruff-seams.toml"
    assert seams.is_file(), "the seam lint scope must live in ruff-seams.toml"
    config = tomllib.loads(seams.read_text(encoding="utf-8"))
    assert config.get("extend") == "pyproject.toml", (
        "ruff-seams.toml must extend pyproject.toml so select/per-file-ignores "
        "cannot drift from the advisory `ruff check .`"
    )
    include = config.get("include") or []
    assert include, "ruff-seams.toml must name the seam files"
    for pattern in include:
        assert (ROOT / pattern).is_file(), f"seam file missing: {pattern}"

    commands = _run_commands(_workflow("ci.yml"))
    seam_runs = [c for c in commands if "ruff check" in c and "seams" in c]
    assert seam_runs, "ci.yml must run ruff against the seam config"
    assert all("--config ruff-seams.toml" in c for c in seam_runs)
    # The hand-listed form must not return: no ruff invocation may carry the
    # seam filenames as arguments.
    assert not any("live_runner/__init__.py" in c for c in commands)


def test_agent_workflows_skip_drafts_and_keep_free_model_defaults() -> None:
    review = _workflow("agent-code-review.yml")
    mutation = _workflow("agent-mutation-testing.yml")

    for name, workflow in (("review", review), ("mutation", mutation)):
        types = _on_block(workflow)["pull_request"]["types"]
        assert "ready_for_review" in types, (
            f"{name}: without ready_for_review a draft is never analysed"
        )
        resolve = workflow["jobs"]["resolve"]
        assert "draft == false" in str(resolve.get("if")), (
            f"{name}: the resolve job must skip drafts or every downstream "
            "job (and its quota) runs on unfinished PRs"
        )

    # Per-stage default models were considered and deferred to a separate
    # change; until then both workflows must keep a quoted free-tier
    # default, which needs no API key (only an `nvidia/...` stage variable
    # brings ACTIONS_NVIDIA_API_KEY, gated in the probe and agent steps).
    for label, expr in (
        ("REVIEW_MODEL", review["env"]["MODEL"]),
        ("MUTATION_MODEL", mutation["env"]["MODEL"]),
    ):
        match = re.search(r"\|\|\s*'([^']+)'", expr)
        assert match, f"{label} must keep a quoted free-model default: {expr!r}"
        default = match.group(1)
        assert default.endswith("-free"), (
            f"{label} default {default!r} is not a free-tier model; the "
            "workflows hold no API key"
        )


AGENT_WORKFLOWS = (
    "agent-code-review.yml",
    "agent-mutation-testing.yml",
    "agent-pre-mortem.yml",
)


def test_agent_workflow_triggers_and_concurrency() -> None:
    """The agent workflows fire on the pushes that change the diff under
    review - opened, synchronize, reopened - and on a draft's
    ready_for_review. `edited` is the trap: it fires for title, body and
    label edits too, and re-analysing for those spends model quota on a
    verdict that is already current. Review and mutation must not subscribe
    to it at all; the pre-mortem keeps it only because a base retarget
    changes base...head with no other event, and its concurrency group
    gives a non-base edit a bucket of its own so it cannot cancel the run
    it would replace."""
    for name in AGENT_WORKFLOWS:
        workflow = _workflow(name)
        on = _on_block(workflow)
        types = set(on["pull_request"]["types"])
        assert {"opened", "synchronize", "reopened"} <= types, (
            f"{name}: a push that changes the diff must re-run the agent"
        )
        group = str(workflow["concurrency"]["group"])
        assert "pull_request.number" in group or "inputs.pr_number" in group, (
            f"{name}: the concurrency group is not per PR - pushes on "
            "different PRs would cancel each other"
        )

    for name in ("agent-code-review.yml", "agent-mutation-testing.yml"):
        types = set(_on_block(_workflow(name))["pull_request"]["types"])
        assert "edited" not in types, (
            f"{name}: `edited` fires for title/body/label edits and would "
            "spend quota re-analysing an unchanged diff"
        )

    premortem = _workflow("agent-pre-mortem.yml")
    types = set(_on_block(premortem)["pull_request"]["types"])
    assert "edited" in types, (
        "the pre-mortem needs `edited` for the base retarget, the one edit "
        "that changes the diff without any other event"
    )
    group = str(premortem["concurrency"]["group"])
    assert "github.event.action == 'edited'" in group
    assert "changes.base" in group, (
        "a pre-mortem `edited` that changes no base must land in a bucket "
        "of its own: joining the analysed run's group would cancel it with "
        "no replacement and leave the head `pending`"
    )


def test_agent_workflow_status_context_is_stable() -> None:
    """The pre-mortem reports through a commit status, and branch protection
    or a human reads that context by name: renaming it silently detaches the
    verdict from the check it gates."""
    env = _workflow("agent-pre-mortem.yml")["env"]
    assert env.get("PREMORTEM_CONTEXT") == "agent/pre-mortem", (
        f"the pre-mortem status context changed: {env.get('PREMORTEM_CONTEXT')!r}"
    )


def test_every_action_is_sha_pinned() -> None:
    """Sonar S7637 and the drift the consolidation removed both say the same
    thing: a `uses:` that names a tag can be re-pointed upstream without a
    diff here. Every third-party action in every workflow and composite action
    must be a full commit SHA with the tag kept as a comment (dependabot reads
    it); local `./` calls are exempt (#725)."""
    github = ROOT / ".github"
    files = [
        path
        for folder in ("workflows", "actions")
        for path in sorted((github / folder).rglob("*.y*ml"))
    ]
    assert {path.name for path in files} >= {"ci.yml", "agent-quota-probe.yml", "action.yml"}
    unpinned: list[str] = []
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            entry = line.strip().removeprefix("- ").strip()
            if not entry.startswith("uses:"):
                continue
            used = entry.removeprefix("uses:").strip()
            if used.startswith("./"):
                continue
            if not re.fullmatch(r"[^@\s]+@[0-9a-f]{40} # v[0-9.]+", used):
                unpinned.append(f"{path.relative_to(ROOT)}:{number}: {used}")
    assert unpinned == [], "not pinned to a commit SHA with its tag as a comment"


def test_parity_artifacts_keep_one_directory_each() -> None:
    """`scripts/parity_compare.py::_artifact_roots` reads one directory per
    artifact, but download-artifact v5+ drops the directory when a pattern
    matches a single artifact - a failed MT5 side was reported as the native
    one. `gh run download --pattern` always keeps it."""
    job = _workflow("parity.yml")["jobs"]["compare"]
    assert not [s for s in job["steps"] if "download-artifact" in s.get("uses", "")]
    (step,) = [s for s in job["steps"] if "gh run download" in s.get("run", "")]
    assert "--pattern 'parity-*' --dir artifacts" in step["run"]
    assert "||" not in step["run"], "a failed download must fail the step"
    assert job["permissions"]["actions"] == "read"


def test_mt5_artifact_carries_the_exported_manifest_hash() -> None:
    """`scripts/parity_compare.py` refuses an artifact without the hash, and
    only the hash from the bar export describes the data MT5 tested (#864)."""
    steps = _workflow("backtest-mt5.yml")["jobs"]["mt5"]["steps"]
    (step,) = [s for s in steps if "parity/mt5/artifact/manifest.json" in s.get("run", "")]
    script = step["run"]
    assert (
        "$exported = Get-Content parity/mt5/data/symbols.json -Raw | ConvertFrom-Json"
        in script
    )
    (line,) = [ln for ln in script.splitlines() if "$manifest = [ordered]@{" in ln]
    assert "ohlcv_manifest_sha=$exported.ohlcv_manifest_sha" in line


def test_quota_probe_output_is_declared_and_consumed() -> None:
    """`needs.quota-probe.outputs.available` is the quota gate: the reusable
    workflow must map it out through `on.workflow_call.outputs` (a job-level
    output alone never reaches the caller - every read would be an empty
    string, which is not 'false', and the agent job would run even on a
    confirmed cap), and every agent workflow must actually read it."""
    probe = _workflow("agent-quota-probe.yml")
    on = _on_block(probe)
    outputs = on["workflow_call"].get("outputs") or {}
    assert "jobs.probe.outputs.available" in str(outputs.get("available", {})), (
        "the probe's `available` is not mapped through workflow_call.outputs"
    )
    for name in AGENT_WORKFLOWS:
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "needs.quota-probe.outputs.available" in text, (
            f"{name} never reads the probe's available output"
        )


def test_secret_scan_covers_only_the_change_range() -> None:
    workflow = _workflow("secret-scan.yml")
    on = _on_block(workflow)
    assert "pull_request" in on, "the scan must gate every PR"
    assert on["push"]["branches"] == ["main"], "pushes are gated on main only"
    # This job is meant to be a required check: a paths filter on either
    # trigger would leave it pending on docs-only changes.
    for trigger in (on.get("pull_request") or {}, on.get("push") or {}):
        assert "paths" not in trigger
        assert "paths-ignore" not in trigger

    # Like ci.yml, non-PR runs must group on the run id: keying them on the
    # ref would let one queued main push silently drop another's pending
    # scan, leaving a merged commit with no verdict.
    concurrency = workflow.get("concurrency") or {}
    group = str(concurrency.get("group", ""))
    assert "pull_request.number" in group
    assert "github.run_id" in group
    assert "github.ref" not in group
    assert "pull_request" in str(concurrency.get("cancel-in-progress"))

    commands = _run_commands(workflow)
    # "gitleaks git --config" and not "gitleaks git": the verify step's
    # `tar ... gitleaks` + `./.cache/gitleaks/gitleaks` adjacency would
    # otherwise match the looser substring.
    scans = [c for c in commands if "gitleaks git --config" in c]
    # One scan step derives the range from the event: a trigger added later
    # without a range hits the `*)` branch and fails instead of scanning
    # nothing while reporting green.
    assert len(scans) == 1, scans
    scan = scans[0]
    # --redact keeps a finding's secret out of the public log, and an
    # explicit --log-opts range keeps the scan off the whole history.
    assert "--redact" in scan, scan
    assert "--log-opts" in scan, scan
    # The allowlist must be passed explicitly, not left to auto-discovery.
    assert "--config .gitleaks.toml" in scan, scan
    assert "pull_request" in scan and "push" in scan, scan
    # Fail closed where the range cannot be determined: a push with no
    # 'before' SHA and any event the case does not name.
    assert scan.count("exit 1") >= 2, scan
    assert not any("gitleaks dir" in c for c in commands)

    # The range commits must exist locally: a shallow checkout would make
    # base..head unresolvable.
    checkouts = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
        if str(step.get("uses", "")).startswith("actions/checkout")
    ]
    assert checkouts and checkouts[0]["with"]["fetch-depth"] == 0

    # The binary is pinned by version AND checksum, like the other pinned
    # tooling in this repo: a cache-miss install downloads the release
    # archive, an unconditional verify step re-checks the sha256 and
    # re-extracts the binary on every run (cache hits included), and the
    # cache key embeds the same pinned checksum so a replaced upstream asset
    # misses the cache instead of serving a stale archive.
    steps = {
        step.get("name"): step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
    }
    install_step = steps["Install gitleaks"]
    assert "cache-hit" in str(install_step.get("if")), (
        "the download must be skipped on a cache hit"
    )
    install = " ".join(install_step["run"].split())
    assert "curl" in install
    assert "gitleaks" in install
    # The download retries a transient release-CDN failure instead of failing
    # the required check on the first error, and the curl timeouts keep a
    # stalled connection from hanging until the job timeout with no retry.
    assert "for attempt in 1 2 3" in install
    assert "--connect-timeout" in install
    assert "--max-time" in install
    version = re.search(r"/v([0-9][0-9.]*)/gitleaks_", install)
    assert version, install

    verify_step = steps["Verify gitleaks"]
    assert "if" not in verify_step, (
        "Verify must run on cache hits too: gating it on the install step "
        "would let an unverified cached binary be the scan gate"
    )
    verify = " ".join(verify_step["run"].split())
    assert "sha256sum -c" in verify
    assert "tar -xzf" in verify
    sha = re.search(r"[0-9a-f]{64}", verify)
    assert sha, verify

    # The scan must run the binary extracted from the verified archive.
    assert "./.cache/gitleaks/gitleaks git" in scan

    # Restore and save share one key embedding the pinned version and the
    # full checksum, and the save runs only on a cache miss after a
    # successful verify, so a bad archive is never cached.
    restore, save = steps["Restore gitleaks"], steps["Save gitleaks cache"]
    key = restore["with"]["key"]
    assert save["with"]["key"] == key
    assert version.group(1) in key
    assert sha.group(0) in key
    assert "cache-hit" in str(save.get("if"))


def test_gitleaks_allowlist_stays_path_and_value_scoped() -> None:
    config = tomllib.loads(
        (ROOT / ".gitleaks.toml").read_text(encoding="utf-8")
    )
    allowlist = config["allowlist"]
    # AND is load-bearing: with the default OR, a matching path or a matching
    # dummy regex alone would suppress real findings. regexTarget="match" is
    # required because generic-api-key captures a substring secret that loses
    # the fixture's distinguishing prefix.
    assert str(allowlist["condition"]).upper() == "AND"
    assert allowlist["regexTarget"] == "match"
    assert allowlist["paths"] and allowlist["regexes"]
    # Anchored paths: an unanchored pattern would also suppress e.g.
    # `foo/tests/x.py` or `tests/x.py.bak`. Values stay specific too - no
    # bare wildcard that would allowlist every secret in those files.
    assert all(p.startswith("^") and p.endswith("$") for p in allowlist["paths"])
    assert all("*" not in p for p in allowlist["paths"]), (
        "path entries name exact files; a wildcard would widen the allowlist"
    )
    assert all("tests/" in p for p in allowlist["paths"]), (
        "the allowlist may only name test fixtures"
    )
    # Value entries are the exact dummy literals the fixtures use: an open
    # character class or quantifier (e.g. `sk-live-[0-9a-f]+`) would also
    # suppress a real key sharing the prefix.
    assert all(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~/-]*", r)
        for r in allowlist["regexes"]
    ), "value patterns must be exact literals, not regexes"


def _ci_job_steps(job: str) -> list[dict]:
    return _workflow("ci.yml")["jobs"][job]["steps"]


def test_ci_lints_workflows_and_shell_scripts_as_blocking_steps() -> None:
    """actionlint and shellcheck run in the `workflows` job, pinned by release
    version and sha256, and neither step may be advisory (#239)."""
    steps = _ci_job_steps("workflows")
    by_name = {step["name"]: step for step in steps if "name" in step}
    for name in ("Lint workflows", "Lint shell scripts"):
        assert name in by_name, f"ci.yml `workflows` job lost its {name!r} step"
        step = by_name[name]
        assert not step.get("continue-on-error"), f"{name!r} must be blocking"
        assert "if" not in step, f"{name!r} must not be conditional"
    lint_script = by_name["Lint shell scripts"]["run"]
    assert "shellcheck" in lint_script
    # Every script is listed from git, not by a hand-kept list that rots.
    assert "git ls-files" in lint_script and "scripts/*.sh" in lint_script
    for tool in ("actionlint", "shellcheck"):
        install = by_name[f"Install {tool}"]["run"]
        assert re.search(rf"{tool}/releases/download/v\d+\.\d+\.\d+/", install), (
            f"the {tool} download must name a pinned release version"
        )
        assert re.search(r"\b[0-9a-f]{64}\b.*sha256sum -c", install), (
            f"the {tool} download must be verified against a pinned sha256"
        )


def test_ci_frontend_lint_covers_the_whole_frontend_and_is_blocking() -> None:
    """ESLint runs on the whole frontend (`eslint .`), not a file subset (#239)."""
    steps = _ci_job_steps("frontend")
    lint = [s for s in steps if "eslint" in str(s.get("run", ""))]
    assert len(lint) == 1, "the frontend job must run eslint exactly once"
    assert not lint[0].get("continue-on-error")
    command = lint[0]["run"].split()
    assert command[-1] == ".", f"eslint must run on `.`, got {lint[0]['run']!r}"


def test_shellcheck_config_follows_sourced_scripts() -> None:
    """`scripts/gate-tests.sh` sources `scripts/lib/gate_runner.sh`; without
    `.shellcheckrc` shellcheck cannot resolve it and reports SC1091/SC2154."""
    rc = (ROOT / ".shellcheckrc").read_text(encoding="utf-8")
    assert "external-sources=true" in rc
    assert "source-path=SCRIPTDIR" in rc
    # The rc is a repo-wide lever: a `disable=` here would silence a check for
    # every script in a green build. Suppress per line, with a reason, instead.
    assert not re.search(r"^\s*disable\s*=", rc, re.MULTILINE), (
        ".shellcheckrc must not disable checks repo-wide"
    )
