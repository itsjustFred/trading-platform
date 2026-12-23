# Dependency security and updates

How this repo keeps its dependencies patched, and which known findings are
deliberately accepted. Decision record: issue #298 (maintainer decision
2026-11-23).

## Update channels

- **Dependabot** (`.github/dependabot.yml`): weekly, grouped, for the
  `github-actions` and `uv` ecosystems. Grouping means each run opens at
  most one PR per ecosystem containing every pending update, and nothing is
  ever auto-merged - a human reviews and merges each batch. **Paused since
  2026-12-11** (maintainer): both ecosystems carry
  `open-pull-requests-limit: 0`, which stops version-update PRs; Dependabot
  security updates use their own limit and still open. Remove the two limits
  in `.github/dependabot.yml` to resume.
- **Weekly audit** (`.github/workflows/security-audit.yml`, Mondays 06:17
  UTC plus manual dispatch):
  - `pip-audit` scans `requirements.txt` - the locked `uv.lock` export, so
    the audit covers every extra without installing them. pip-audit exits
    non-zero on *any* finding, so its exit status is not the gate:
    `scripts/pip_audit_severity_gate.py` enriches each finding with its
    CVSS v3.1 base score from the OSV database - the worst score over the
    advisory id *and* all of its aliases - and fails on scores >= 7.0
    (HIGH/CRITICAL). A finding whose severity cannot be determined also
    fails the gate - an unrated advisory is not a cleared one. Note that
    only CVSS v3.x vectors are scored: an advisory published with a
    CVSS v4-only vector (or no vector at all) scores as UNKNOWN and
    blocks, which is deliberate fail-closed behaviour - a red run means
    "severity undetermined", not necessarily "vulnerable". Dependencies
    pip-audit skipped entirely are printed as `SKIP` lines so unaudited
    packages stay visible.
  - `npm audit --audit-level=high` in `frontend/` fails on high/critical
    frontend findings.
- The audit job is expected to run red while high-severity findings exist
  in the locked set; each red run is the signal to bump or document, not
  noise to suppress.

Run the Python half locally:

```bash
uvx --no-build --python 3.12 --from pip-audit==2.10.1 pip-audit \
  --no-deps -r requirements.txt --format json --output /tmp/pip-audit.json \
  || test -s /tmp/pip-audit.json
python3 scripts/pip_audit_severity_gate.py /tmp/pip-audit.json
```

## Accepted-risk pins

`ctrader-open-api==0.9.2` is an exact pin with no upgrade path: 0.9.3 was
yanked and no newer release exists. Its metadata exact-pins three
transitive dependencies, which is why the weekly audit reports findings
that cannot be fixed by a version bump today:

| Locked package | Held at | Because |
| --- | --- | --- |
| `requests` | 2.32.3 | `ctrader-open-api` requires `requests==2.32.3` (CVE-2024-47081; unreachable here - see the note in `pyproject.toml`) |
| `pyOpenSSL` | 24.1.0 | `ctrader-open-api` requires `pyOpenSSL==24.1.0` |
| `cryptography` | 42.0.8 | `pyOpenSSL==24.1.0` requires `cryptography<43` |
| `protobuf` | 3.20.1 | `ctrader-open-api` requires `protobuf==3.20.1` |

Exposure differs per package:

- `requests==2.32.3` is a **core** dependency (`requests>=2.32.3,<3` in
  `pyproject.toml`), held at that version by the ctrader pin - it is
  installed by every `uv sync`, live demo deployment included.
- `pyOpenSSL`, `cryptography` and `protobuf` resolve only with the
  `ctrader` extra (`uv sync --extra ctrader`), which the live demo
  deployment uses; plain installs never see them.

Revisit all four when `ctrader-open-api` ships a release that relaxes its
pins; the weekly audit will keep reporting them until then.

## Held majors

`sentry-sdk` stays below 3 (#709). `shared/sentry.py::initialize_sentry`
passes `profiles_sample_rate`, `send_default_pii` and `enable_logs`; 3.x
removed all three and raises `TypeError: Unknown option`, which stops the
process that is starting. Renaming them is not enough, because 3.x also
changes what is sent, so these need a maintainer decision first:

- **Personal data**: `data_collection` replaces `send_default_pii`, and its
  defaults collect more than `send_default_pii=False` does today (user
  identity, request bodies, more headers and cookies). The SDK's own scrubber
  is gone, and local variables in stack frames are no longer scrubbed by
  default.
- **Logs**: they are sent without an opt-in, so `SENTRY_ENABLE_LOGS=false`
  needs a new implementation, and `LoggingIntegration`'s `level` now selects
  the logs that are sent instead of the breadcrumbs.
- **Profiling**: `SENTRY_PROFILES_SAMPLE_RATE` has no equivalent; only
  continuous profiling, which is sampled per session, is left.

`tests/test_sentry_config.py::test_the_real_sdk_accepts_every_option_initialize_sentry_passes`
runs the installed SDK and fails on an update that removes an option.

## Python version cap

`requires-python` is `>=3.12,<3.13`. 3.12 is the only tested interpreter:
the CI matrix, `mypy`'s `python_version`, ruff's `target-version` and
`viewer/state.py`'s `_DaemonThreadPoolExecutor` (which validates
`sys.version_info == (3, 12)` exactly) all assume it. Widening the cap
requires a tested 3.13 CI leg first; `uv.lock` and `requirements.txt` are
regenerated from `pyproject.toml` (`uv lock`, then
`scripts/sync_requirements_from_lock.py`) and
`tests/test_dependency_hygiene.py` fails if they drift.
