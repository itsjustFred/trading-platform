"""Report pytest skips from JUnit XML and fail on money-path skips.

CI runs pytest with ``--junitxml``; this script reads the resulting files and
prints a markdown table of skipped tests grouped by skip reason, so a quietly
narrowed suite is visible in the job summary instead of hidden inside a green
build ("a skip is not a pass", AGENTS.md).

The report is appended to ``$GITHUB_STEP_SUMMARY`` when that variable is set.

Exit status is non-zero when a test on the money path was skipped for a reason
that is not explicitly allowed. The money-path set is ``MUST_NOT_SKIP_PATTERNS``
below; the allowed skips are ``ALLOWED_SKIPS`` — ``(module, reason)`` pairs for
gates that can never open in CI, each scoped to the module that emits it.
XFail outcomes (``<skipped type="pytest.xfail">``) are reported separately and
never count as violations: an xfail is an expected outcome, not a hidden skip.
The exception is ``tests.fakes`` — its contract tests must actually run, so an
xfail there counts as a violation like any other skip.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

GITHUB_STEP_SUMMARY_ENV = "GITHUB_STEP_SUMMARY"

# The per-run pytest sandbox dir (tests/conftest.py) is embedded in dataset-gate
# skip messages; normalising it keeps one logical reason in one table row.
_SESSION_DIR_PATTERN = re.compile(r"tp-pytest-session-[A-Za-z0-9_-]+")

#: Leaf module names of the shared broker fakes' contract tests, used when
#: a JUnit classname loses its package (``fakes.test_alpaca`` emitted as
#: ``test_alpaca``). Derived from ``tests/fakes`` at import; discovery
#: fails closed — a missing directory or a contract-module set that differs
#: from ``_FAKES_FLOOR`` raises — so the gate cannot silently degrade.
#: ``fakes`` itself is matched as a dotted segment in ``_is_fakes_module``
#: and in the money-path pattern below — both derive from this one set.
#:
#: Location contract: every broker-fake contract test must live under
#: ``tests/fakes``. A contract module placed elsewhere is not discovered by
#: the glob, carries no ``fakes`` path segment, and would lose money-path
#: protection silently — so a missing directory fails the import loudly.
_FAKES_TEST_DIR = Path(__file__).resolve().parents[2] / "tests" / "fakes"
_FAKES_FLOOR = {
    "test_adapter_contract",
    "test_alpaca",
    "test_ctrader",
    "test_ctrader_reconcile_scan",
}
if not _FAKES_TEST_DIR.is_dir():
    raise RuntimeError(
        "tests/fakes is missing: broker-fake contract tests lost their "
        "money-path gate"
    )
# The expected contract-module set is pinned exactly: adding a broker fake
# or renaming one is a deliberate act that must update this floor, so a
# contract test cannot appear or disappear without a gate-visible change.
# The ``!=`` below is load-bearing — weakening it to a subset check would
# let a new contract module lose money-path gating silently.
# Both of pytest's default test-file globs: a contract module named
# ``alpaca_test.py`` is collected exactly like ``test_alpaca.py``.
_discovered_tests = {
    p.stem
    for pattern in ("test_*.py", "*_test.py")
    for p in _FAKES_TEST_DIR.rglob(pattern)
}
if _discovered_tests != _FAKES_FLOOR:
    raise RuntimeError(
        "tests/fakes contract-module set changed "
        f"(found {sorted(_discovered_tests)}): update _FAKES_FLOOR so the "
        "money-path gate vouches for every broker fake"
    )
# Only collected-test-module stems (``test_*.py`` and ``*_test.py``) join
# the leaf set: a package-less JUnit classname can only come from a
# collected test module, and a helper stem (``utils.py``) would over-gate
# every unrelated module sharing that name. Helpers under tests/fakes
# stay gated through the ``fakes`` path segment in ``_is_fakes_module``
# regardless.
FAKES_TEST_MODULES = frozenset(_FAKES_FLOOR | _discovered_tests)

#: The gate's own tests are money-path by identity too: a rename that
#: moved ``tests/test_ci_skip_report.py`` would otherwise leave the
#: pattern below matching a module that no longer exists, letting the
#: deselection scan skip silently. The import fails closed if the file
#: is gone, so a rename must update the gate in the same change.
_GATE_TEST_MODULE = "tests.test_ci_skip_report"
_GATE_TEST_PATH = (
    Path(__file__).resolve().parents[2] / "tests" / "test_ci_skip_report.py"
)
if not _GATE_TEST_PATH.is_file():
    raise RuntimeError(
        "tests/test_ci_skip_report.py is missing: the skip gate's own "
        "tests lost their money-path protection"
    )

#: Money-path surfaces that must never skip silently in CI. Each pattern is
#: matched against the JUnit ``classname`` — pytest's dotted module path, e.g.
#: ``tests.live_runner.test_account_order_lock`` (a class-based testcase keeps
#: its class as a trailing component, which the ``^``-anchored prefixes still
#: match). The set is derived from the packages AGENTS.md names as the money
#: path: ``live_runner`` (the live order path), ``risk`` (the risk engine), and
#: the backtest engines and sizing under ``runner``/``strategies`` runtime.
MUST_NOT_SKIP_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        # tests/live_runner/** — orders, kill switch, reconciliation, sizing.
        r"^tests\.live_runner\.",
        # The live surface outside the package tests: adapters, daemon,
        # preflight, promotion gate, broker fills.
        r"^tests\.test_live_",
        r"^tests\.test_alpaca_",
        r"^tests\.test_ctrader_",
        r"^tests\.test_broker_",
        r"^tests\.test_daemon",
        r"^tests\.test_preflight",
        r"^tests\.test_loss_breaker",
        r"^tests\.test_account_",
        # Approval gate and the strategy loaders.
        r"^tests\.test_approval_gate",
        r"^tests\.test_promotion",
        r"^tests\.test_deployment_policy",
        # The .accounts.env resolution/loading/redaction module every live
        # reader shares; a silent skip would hide credential-path breakage.
        r"^tests\.test_accounts_env",
        # Live ledger/control/deployment store coverage: the stores these
        # tests drive moved under live_runner/ (S01p2), so they import the
        # money path directly now.
        r"^tests\.test_database_control_plane",
        r"^tests\.test_delete_live_deployment",
        r"^tests\.test_database_migrations",
        r"^tests\.test_repair_ctrader_close_attribution",
        r"^tests\.test_signal_deployment_referential_integrity",
        r"^tests\.test_viewer_indicator_start",  # runs the engine to pin the first bar
        r"^tests\.test_viewer_live_control",
        r"^tests\.test_latest_live_balances",
        r"^tests\.test_viewer_live_history_reads",
        r"^tests\.test_viewer_live_stats",
        r"^tests\.test_viewer_live_deployment_stats",
        r"^tests\.test_market_data_stream",
        r"^tests\.test_shutdown_budget",
        # StockKit Discord-bot deployment routing (live_runner.stockkit_routing)
        # — kept with the live signal path; the removed StockKit importer tests
        # are gone with it.
        r"^tests\.test_stockkit",
        # The #304 ops-alert surface: the WARNING-level fail-closed refusals
        # must carry their alert marker (a skip would silently un-page a
        # refusal on the order path), and the failure notifier, heartbeat
        # checker and unit files are the only thing that can report a dead
        # or crash-looping daemon.
        r"^tests\.test_refusal_alert_markers",
        r"^tests\.test_ops_",
        # Live signal-level resolution shared by the broker adapters
        # (risk.signal_levels / risk.live).
        r"^tests\.test_signal_levels",
        # The gate's own tests: a skip here would disable the deselection
        # scan and every other check this script performs, silently.
        r"^tests\.test_ci_skip_report",
        # tests/fakes/** — shared broker fakes with contract tests that drive
        # the real live adapters; a silent skip would hide adapter breakage.
        # ``fakes`` is matched as a dotted segment so a different
        # rootdir/import-mode classname (``fakes.test_alpaca``) still
        # gates; the FAKES_TEST_MODULES leaf fallback covers a
        # package-less classname (``test_alpaca``). ``(\.|$)`` also
        # matches the bare package.
        rf"(?:^|\.)fakes(?:\.|$)|(?:^|\.)"
        rf"(?:{'|'.join(re.escape(m) for m in sorted(FAKES_TEST_MODULES))})"
        r"(?:\.|$)",
        # risk/ engine and its parity/validation coverage.
        r"^tests\.test_risk",
        r"^tests\.validation\.test_.*risk",
        r"^tests\.test_risk_parity",
        # Backtest engines (native) and their contract/parity/sizing
        # semantics.
        r"^tests\.test_intrabar_",
        r"^tests\.test_engine",
        r"^tests\.test_native_",
        r"^tests\.test_trade_engine",
        r"^tests\.test_direction_strictness",
        r"^tests\.test_adapter_curve",
        r"^tests\.test_strategy_meta_adapters",
        r"^tests\.test_strategy_ir",
        # Sizing, fills, fees, slippage, exits — the money math itself.
        # test_ohlcv_store verifies the store→consumer contract (sizing,
        # slippage resolve the manifest's asset_class), so it imports the
        # money path and must never skip either.
        r"^tests\.test_ohlcv_store",
        r"^tests\.test_sizing",
        r"^tests\.test_lot_grid",
        r"^tests\.test_realistic_fills",
        r"^tests\.test_bid_ask_fills",
        r"^tests\.test_bar_spread_units",
        r"^tests\.test_slippage",
        r"^tests\.test_fees",
        r"^tests\.test_execution_timing",
        r"^tests\.test_fill_dedupe",
        # test_trading_start pins from which bar a backtest may trade.
        r"^tests\.test_trading_start",
        r"^tests\.test_trailing_modes",
        # The N01 notional-cap default across live sizing, the native
        # engine and the optimizer.
        r"^tests\.test_notional_cap_default",
        # The #601 non-finite/bool coercion refusals across risk, the
        # engine and the live runner — a silent skip would hide the
        # money-path guards this module exists to pin.
        r"^tests\.test_nonfinite_coercions",
        # The #704 unpriced-bar mark of the native engine's equity curve and
        # the breaker's pre-entry mark; a skip would hide a NaN equity point.
        r"^tests\.test_native_unpriced_mark",
        # The pending stop/limit fill-price boundaries of the native engine
        # (#682): a skip would hide a flipped >=/<= on a money-path fill.
        r"^tests\.test_pending_stop_limit_fill_price",
        # Backtest runners/reporting and portfolio-level money metrics.
        # test_job_spec drives run_job end-to-end through the native engine,
        # so a silent skip would hide engine breakage behind spec plumbing.
        r"^tests\.test_job_spec",
        # test_job_grid runs grid cells through run_job and the native
        # engine end-to-end (differential vs the legacy engine path), so a
        # silent skip would hide money-path breakage behind grid plumbing.
        r"^tests\.test_job_grid",
        # test_dispatch_job_sets compares a dispatched job set with run_jobs on
        # the native engine, file by file; a skip would hide a difference.
        r"^tests\.test_dispatch_job_sets",
        # test_job_viewer drives the same run_job money path through the
        # viewer dispatch contract; a silent skip would hide engine breakage.
        r"^tests\.test_job_viewer",
        # test_run_request pins the shared EngineRunRequest -> BacktestConfig
        # builder against each legacy call site's kwargs; a silent skip would
        # hide config drift on the money path.
        r"^tests\.test_run_request",
        # test_grid_identity pins grid --resume reuse safety, including that a
        # ruled and a rule-free cell never share a fingerprint (#431); a
        # silent skip would let --resume serve a result computed under other
        # rules.
        r"^tests\.test_grid_identity",
        # test_grid_canonical_stats pins the one stats convention every
        # grid/matrix cell publishes (#596).
        r"^tests\.test_grid_canonical_stats",
        # test_grid_workers pins that worker processes measure every grid cell
        # exactly as this process does, test_run_pool the same for job sets.
        r"^tests\.test_grid_workers",
        r"^tests\.test_run_pool",
        r"^tests\.test_backtest",
        r"^tests\.test_walkforward",
        r"^tests\.test_portfolio",
        r"^tests\.test_mtm_equity",
        r"^tests\.test_mtm_curve_batching",
        r"^tests\.test_daily_equity",
        r"^tests\.test_flat_stretch_drawdown",
        # test_equity_storage pins that compacting a saved curve keeps the
        # stats measured on every bar (drawdown, ruin).
        r"^tests\.test_equity_storage",
        r"^tests\.test_curve_times",
        r"^tests\.test_missing_data_failures",
        r"^tests\.test_differential_reference",
        r"^tests\.test_optimization",
        r"^tests\.test_optimizer",
        # Engine parity against the reference library, engine residual
        # verification, commission math in the live adapters, risk-engine
        # consumers and the runner CLI surface.
        r"^tests\.parity\.",
        r"^tests\.test_verified_residuals",
        r"^tests\.test_commission",
        r"^tests\.test_signal_bots_risk",
        r"^tests\.test_runner",
    )
)

#: ``(module pattern, reason pattern)`` pairs: the only skips a money-path
#: module may have in CI. Each pair names the module that emits the reason, so
#: a lookalike message from a different module still fails. Everything else on
#: the money path must run.
ALLOWED_SKIPS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    # tests/test_trade_engine.py real-data smoke needs the local OHLCV opt-in;
    # the suite's DATA_DIR is a throwaway dir, so CI has no dataset (#289).
    (
        re.compile(r"^tests\.test_trade_engine"),
        re.compile(r"TP_TEST_OHLCV_DIR", re.IGNORECASE),
    ),
    # tests/test_differential_reference_strategies.py: the downloaded real-data
    # slice is absent on a Dukascopy outage (PRs warn-and-skip, #289) ...
    (
        re.compile(r"^tests\.test_differential_reference_strategies"),
        re.compile(
            r"differential real-data slice|DIFFERENTIAL_REAL_SLICE_CSV",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class SkippedTest:
    """One ``<testcase>`` that carries a ``<skipped>`` child.

    ``module`` is the dotted module path used for money-path matching. For a
    normal testcase it is the JUnit ``classname``; for a module skipped at
    collection (``pytest.importorskip`` / ``allow_module_level``) pytest emits
    an empty ``classname`` and puts the module path in ``name`` instead, so the
    two are folded together here — otherwise a whole-module skip would bypass
    the gate.
    """

    module: str
    name: str
    reason: str
    kind: str  # "skip" or "xfail" (pytest.xfail)
    source: str

    @property
    def label(self) -> str:
        if self.name == self.module:
            return self.module
        return f"{self.module}::{self.name}"


def _is_fakes_module(module: str) -> bool:
    # ``fakes`` as a dotted segment covers ``tests.fakes.*`` and the
    # ``fakes.*`` classname a different rootdir/import-mode can emit; the
    # leaf names cover a fully package-less classname. Both directions
    # fail closed: an over-match only makes the gate stricter.
    parts = module.split(".")
    # ``any`` covers a class-based testcase, whose JUnit classname appends
    # the class after the module (``test_alpaca.TestFoo``).
    return "fakes" in parts or any(part in FAKES_TEST_MODULES for part in parts)


def _is_unclassifiable(module: str) -> bool:
    """Whether the module string carries no dotted path to classify.

    ``tests/`` is a package, so every classname pytest emits today is
    dotted. A bare name (``TestBracket``, or an empty string folded in
    from a malformed entry) means a future JUnit shape dropped the module
    — there is no way to prove the surface is not money-path, so callers
    fail closed on it.
    """
    return "." not in module


def _is_gate_module(module: str) -> bool:
    return module == _GATE_TEST_MODULE or module.startswith(
        _GATE_TEST_MODULE + "."
    )


def _is_protected_module(module: str) -> bool:
    """Modules whose skips and xfails must never pass the gate silently.

    ``tests.fakes`` and the gate's own tests are protected by identity,
    not by pattern: neither may depend on a regex entry surviving a
    future cleanup or rename. An unclassifiable (dotless) module is
    protected too — with no path to inspect, fail closed.
    """
    return (
        _is_unclassifiable(module)
        or _is_fakes_module(module)
        or _is_gate_module(module)
    )


ExtraPatterns = tuple[re.Pattern[str], ...]


def is_money_path(module: str, extra_patterns: ExtraPatterns = ()) -> bool:
    if _is_protected_module(module):
        return True
    return any(
        pattern.search(module)
        for pattern in (*MUST_NOT_SKIP_PATTERNS, *extra_patterns)
    )


def is_allowed_skip(module: str, reason: str) -> bool:
    # Protected modules — the broker fakes' contract tests (the money
    # path's tripwire), the gate's own tests, unclassifiable names — may
    # never be exempted by a reason-scoped allowance.
    if _is_protected_module(module):
        return False
    return any(
        module_pattern.search(module) and reason_pattern.search(reason)
        for module_pattern, reason_pattern in ALLOWED_SKIPS
    )


def normalize_reason(reason: str) -> str:
    """Collapse per-run volatile text so one logical reason forms one group."""
    return _SESSION_DIR_PATTERN.sub("tp-pytest-session-…", reason).strip()


_COLLECTION_SKIP_MESSAGE = "collection skipped"


def _reason_from_skipped_text(text: str) -> str:
    """Pull the ``Skipped: …`` reason out of a collection-skip payload.

    pytest writes ``('path', line, "Skipped: reason")`` — a repr tuple, with
    either quote style — into the element text when ``message`` only says
    "collection skipped".
    """
    match = re.search(r"Skipped:\s*(.*)", text, re.DOTALL)
    if match is None:
        return text.strip()
    reason = match.group(1).strip()
    # Drop the tuple's closing quote and paren: '…")' or "…')".
    return re.sub(r"['\"]\)?\s*$", "", reason).strip()


def _skipped_reason(skipped: ET.Element) -> str:
    message = (skipped.get("message") or "").strip()
    if message and message != _COLLECTION_SKIP_MESSAGE:
        return message
    return _reason_from_skipped_text((skipped.text or "").strip())


def _module_from_case(classname: str, name: str) -> str:
    """Best-effort dotted module path for a skipped testcase.

    Normal testcases carry the dotted module in ``classname``; a module
    skipped at collection carries it in ``name`` instead. pytest's
    ``mangle_test_address`` already emits dotted paths, but normalise
    separators and a trailing ``.py`` so a path-shaped value from another
    pytest version still classifies as money-path rather than slipping
    through as an unmatched module.
    """
    # A nodeid-shaped value (``tests/fakes/test_alpaca.py::Test::test_x``)
    # keeps only its module part: the ``::`` tail is the test address, not
    # the module the gate classifies.
    module = (classname or name).split("::", 1)[0]
    module = module.replace("/", ".").replace("\\", ".")
    if module.endswith(".py"):
        module = module[: -len(".py")]
    return module


def _local_name(tag: str) -> str:
    """An element's local name, ignoring any ``{ns}`` prefix.

    A pytest version emitting namespaced JUnit XML would otherwise make
    every ``iter("testcase")`` match nothing and pass the gate vacuously.
    """
    return tag.rsplit("}", 1)[-1]


def parse_junit(path: Path) -> list[SkippedTest]:
    """Every skipped testcase in one pytest JUnit XML file."""
    root = ET.parse(path).getroot()
    skipped: list[SkippedTest] = []
    for case in root.iter():
        if _local_name(case.tag) != "testcase":
            continue
        for child in case:
            if _local_name(child.tag) != "skipped":
                continue
            classname = (case.get("classname") or "").strip()
            name = (case.get("name") or "").strip()
            skipped.append(
                SkippedTest(
                    module=_module_from_case(classname, name),
                    name=name,
                    reason=_skipped_reason(child),
                    kind=(child.get("type") or "").strip() or "pytest.skip",
                    source=str(path),
                )
            )
            break
    return skipped


def fakes_modules_not_run(paths: list[Path]) -> list[str]:
    """The ``FAKES_TEST_MODULES`` without a testcase that ran in any report.

    The skip gate sees only tests pytest collected. When a run is split over
    several jobs, this shows that the split left no contract module out.
    """
    ran: set[str] = set()
    for path in paths:
        if not path.is_file():
            continue
        for case in ET.parse(path).getroot().iter():
            if _local_name(case.tag) != "testcase":
                continue
            if any(_local_name(child.tag) == "skipped" for child in case):
                continue
            parts = _module_from_case((case.get("classname") or "").strip(), "").split(".")
            # Under a ``fakes`` package, or package-less with the module first; the
            # same name in another package proves nothing.
            ran.update(parts if "fakes" in parts else parts[:1])
    return sorted(FAKES_TEST_MODULES - ran)


def collect_skips(paths: list[Path]) -> tuple[list[SkippedTest], list[str]]:
    """Parse every existing XML file; report the ones that are absent."""
    skipped: list[SkippedTest] = []
    missing: list[str] = []
    for path in paths:
        if not path.is_file():
            missing.append(str(path))
            continue
        skipped.extend(parse_junit(path))
    return skipped, missing


#: The JUnit ``type`` spellings that mark an expected failure. Matched
#: explicitly — a suffix match would let an unrelated type ending in
#: "xfail" exempt a real money-path skip. The set is closed on purpose:
#: an unrecognised spelling fails closed as a regular skip (a loud CI
#: failure on the money path), never a silent exemption.
_XFAIL_TYPES = frozenset({"pytest.xfail", "xfail"})


def _is_xfail(test: SkippedTest) -> bool:
    """Whether the JUnit ``type`` marks an expected failure."""
    return test.kind.strip().lower() in _XFAIL_TYPES


def _is_violation(
    test: SkippedTest, extra_patterns: ExtraPatterns = ()
) -> bool:
    """Whether one skipped testcase fails the money-path gate.

    XFail outcomes are excluded everywhere except the protected modules
    (``tests.fakes``, the gate's own tests, unclassifiable names): an
    expected failure there would hide the breakage they exist to catch.
    """
    # Protected modules — the fakes, the gate's own tests, unclassifiable
    # names — are money-path by identity inside ``is_money_path``, and an
    # xfail on any of them hides exactly what they exist to catch.
    if not is_money_path(test.module, extra_patterns):
        return False
    if is_allowed_skip(test.module, test.reason):
        return False
    # A module gated by --also-money-path is strict for this run: an xfail
    # there hides the same breakage a skip would, so it counts as a
    # violation just like on a protected module.
    return (
        not _is_xfail(test)
        or _is_protected_module(test.module)
        or any(pattern.search(test.module) for pattern in extra_patterns)
    )


def violations(
    skipped: list[SkippedTest], extra_patterns: ExtraPatterns = ()
) -> list[SkippedTest]:
    """Money-path skips whose (module, reason) pair is not on the allowed list."""
    return [
        test for test in skipped if _is_violation(test, extra_patterns)
    ]


def _truncate(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _skip_groups(tests: list[SkippedTest]) -> dict[str, list[SkippedTest]]:
    groups: dict[str, list[SkippedTest]] = defaultdict(list)
    for test in tests:
        groups[normalize_reason(test.reason)].append(test)
    return groups


def _reason_table(
    groups: dict[str, list[SkippedTest]],
    *,
    money_markers: bool = True,
    extra_patterns: ExtraPatterns = (),
) -> list[str]:
    lines = ["| Reason | Count | Examples |", "|---|---:|---|"]
    for reason in sorted(groups, key=lambda r: (-len(groups[r]), r)):
        members = groups[reason]
        money = [t for t in members if is_money_path(t.module, extra_patterns)]
        bad = [
            t for t in money if _is_violation(t, extra_patterns)
        ]
        if not money_markers:
            marker = ""
        elif bad:
            marker = " ⚠ money-path"
        elif money:
            marker = " · env-gated"
        else:
            marker = ""
        examples = "<br>".join(
            f"`{_truncate(t.label, 80)}`" for t in members[:3]
        )
        if len(members) > 3:
            examples += f"<br>…and {len(members) - 3} more"
        lines.append(
            f"| {_truncate(reason)}{marker} | {len(members)} | {examples} |"
        )
    return lines


def build_report(
    skipped: list[SkippedTest],
    sources: list[str],
    extra_patterns: ExtraPatterns = (),
) -> str:
    """The markdown report appended to the step summary and stdout."""
    skips = [t for t in skipped if not _is_xfail(t)]
    xfails = [t for t in skipped if _is_xfail(t)]

    lines = ["## Pytest skip report", ""]
    lines.append(f"JUnit input: {', '.join(sources)}")
    lines.append(f"Skipped tests: {len(skips)}")
    if xfails:
        fakes_xfails = sum(1 for t in xfails if _is_fakes_module(t.module))
        note = "expected outcomes, not counted"
        if fakes_xfails:
            note += f"; {fakes_xfails} tests.fakes xfail(s) DO count as violations"
        lines.append(f"XFailed tests: {len(xfails)} ({note})")
    if not skipped:
        lines.append("")
        lines.append("No skips.")
        return "\n".join(lines) + "\n"

    bad = violations(skipped, extra_patterns)
    lines.append("")
    if bad:
        lines.append(
            f"**{len(bad)} money-path test(s) skipped for a disallowed reason** — "
            "CI is not exercising them:"
        )
        lines.append("")
        lines.extend(f"- `{t.label}` — {_truncate(t.reason)}" for t in bad)
        lines.append("")

    lines.append("### Skips by reason")
    lines.append("")
    if skips:
        lines.extend(
            _reason_table(
                _skip_groups(skips), extra_patterns=extra_patterns
            )
        )
    else:
        lines.append("None.")

    if xfails:
        lines.append("")
        lines.append("### XFail by reason")
        lines.append("")
        lines.extend(
            _reason_table(
                _skip_groups(xfails),
                money_markers=False,
                extra_patterns=extra_patterns,
            )
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "junit_xml",
        nargs="+",
        type=Path,
        help="pytest --junitxml output file(s) to read",
    )
    parser.add_argument(
        "--also-money-path",
        action="append",
        default=[],
        metavar="REGEX",
        help="extra JUnit classname regex treated as money-path for this "
        "invocation only — e.g. a dataset-gated module that must never "
        "skip in the job that syncs its data",
    )
    parser.add_argument(
        "--require-broker-contracts",
        action="store_true",
        help="also fail when a tests/fakes contract module ran in none of the "
        "reports; for a suite that is split over several jobs",
    )
    args = parser.parse_args(argv)
    extra_patterns: ExtraPatterns = tuple(
        re.compile(pattern) for pattern in args.also_money_path
    )

    skipped, missing = collect_skips(args.junit_xml)
    for path in missing:
        # A missing input means the skip report cannot vouch for the run —
        # fail loudly rather than let money-path skips pass unreported.
        print(f"error: JUnit XML not found: {path}", file=sys.stderr)

    existing = [str(p) for p in args.junit_xml if p.is_file()]
    report = build_report(skipped, existing, extra_patterns)
    print(report)

    summary = os.environ.get(GITHUB_STEP_SUMMARY_ENV, "").strip()
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report + "\n")

    if missing:
        return 2
    if args.require_broker_contracts:
        not_run = fakes_modules_not_run(args.junit_xml)
        if not_run:
            print(
                f"error: tests/fakes modules that ran in no report: {', '.join(not_run)}",
                file=sys.stderr,
            )
            return 1
    bad = violations(skipped, extra_patterns)
    if bad:
        print(
            f"error: {len(bad)} money-path test(s) skipped for a disallowed reason",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
