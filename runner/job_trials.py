"""Optimizer / walk-forward window runs through the job spec (#556).

``runner.job.run_job`` is the single backtest entry point, but a *window run*
— one optimizer trial on the train segment, one validation or holdout run, one
walk-forward fold — is not a job: it needs the engine result in memory, runs
the optimizer's or walk-forward's own stats pipeline over it, and runs
hundreds of times per study, so a result directory per run (and
``run_job``'s ``attach_daily_equity`` + canonical-stats pipeline, which does
not produce the stats those callers publish) is the wrong shape.

What IS shared is the definition of "spec -> engine config". This module is
the adapter that makes it so: it expresses a window run as a single-job
:class:`runner.job.JobSpec` (sub-day windows use the datetime range form,
#637) and builds the engine ``BacktestConfig`` through
:func:`runner.job.job_engine_request` — the same function ``run_job`` builds
its own config from. The caller keeps running the engine and its own stats
pipeline on that config.

A window run is only expressible when ALL of these hold; otherwise the legacy
``EngineRunRequest`` is built directly and the run is *marked* with the
reason (never silently — the marker lands in the result payload and the log):

``routing_disabled``
    :data:`ROUTING_ENABLED` is off (differential tests and operator escape
    hatch).
``engine_not_expressible``
    anything but the native adapter: the spec's ``platform`` engine is the
    registry's ``native``; test doubles stay legacy.
``symbols_not_single``
    a multi-symbol window: a job spec expands to one-symbol jobs, so a run
    that trades several symbols on one shared account is not a single job.
``engine_knob_not_in_spec``
    the request sets a knob the spec cannot express: a ``data_source`` (the
    spec pins the source itself, from the store) or a ``signal_exit_fill``
    outside the spec's two values. The risk/exit guards (``allow_fallback_stop``,
    ``reject_missing_stop``, ``require_explicit_column_roles``,
    ``fixed_risk_*``) are carried in the window spec payload.
``strategy_unresolvable``
    the strategy is not a registered one under ``strategies/`` (specs refuse
    arbitrary ``.py`` paths by design, #541), or its slug resolves to a
    different file.
``data_shape``
    the dataset cannot carry the spec's data pin: no dataset, datasets under
    more than one source, the pinned source selecting a different file than
    the unfiltered lookup the engine would do on the legacy path, a
    single-price frame (``fills: bid_ask`` cannot be honoured), or an
    intrabar timeframe the pinned source does not select.
``store_fault``
    a store/manifest/frame read raised; the legacy path re-reads the same
    store and reports its own error. An error that is NOT a data fault
    (anything but ``OSError``/``JobSpecError``/``ValueError``) is a code bug
    in the routing itself: it is still marked, but logged at ERROR with its
    traceback so it is never mistaken for a store problem.
``spec_invalid``
    the assembled ``JobSpec`` failed validation (an unparseable or non-UTC
    window bound, an out-of-range knob, a ``modeling_resolution`` the spec
    contract refuses). A failure of the shared builder
    (:func:`runner.job.job_engine_request`) after a valid spec, or of the
    engine-config build of the spec's own request, is a code bug and is
    logged at ERROR with its traceback.
``request_not_canonical``
    the spec cannot reproduce the request's own spelling of a carried field:
    a symbol or timeframe alias (``eurusd``, ``H1``), a window bound the spec
    re-renders (``...Z``), or a ``strategy_name`` that is not the registry
    slug. Routing would make the payload differ from the legacy one by
    spelling alone, so the request stays legacy. The check compares every
    ``EngineRunRequest`` field the spec round-trip is supposed to carry, so
    a field the spec payload drops lands here too instead of running on a
    different engine config.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from pydantic import ValidationError

import runner.job as rjob
from runner.engines._shared import frame_has_ask_side
from runner.engines.base import BacktestConfig, EngineAdapter
from runner.engines.contract import resolve_intrabar_timeframe
from runner.engines.native_adapter import NativeAdapter
from runner.engines.rules import BacktestRuleSet
from runner.job import JobSpec, JobSpecError, job_engine_request
from runner.run_request import EngineRunRequest, build_backtest_config
from shared import ohlcv_store
from shared.constants import normalize_timeframe
from shared.models import STORE_TIMEFRAMES
from shared.strategy_registry import (
    DEFAULT_STRATEGIES_DIR,
    find_strategy_entry,
    iter_strategy_entries,
)

logger = logging.getLogger(__name__)

#: Master switch. Off, every window run takes the legacy construction and is
#: marked ``routing_disabled`` — the differential tests flip it to compare the
#: two paths on the same inputs.
ROUTING_ENABLED = True

ROUTE_JOB_SPEC = "job_spec"
ROUTE_LEGACY = "legacy"

REASON_ROUTING_DISABLED = "routing_disabled"
REASON_ENGINE = "engine_not_expressible"
REASON_SYMBOLS = "symbols_not_single"
REASON_KNOB = "engine_knob_not_in_spec"
REASON_STRATEGY = "strategy_unresolvable"
REASON_DATA_SHAPE = "data_shape"
REASON_STORE_FAULT = "store_fault"
REASON_SPEC_INVALID = "spec_invalid"
REASON_NOT_CANONICAL = "request_not_canonical"

_SPEC_SIGNAL_EXIT_FILLS = frozenset({"next_open", "close"})
_EXPRESSIBLE_ENGINES = frozenset({"native", "platform"})

#: ``EngineRunRequest`` fields the spec round-trip does NOT have to reproduce
#: verbatim: ``engine_name`` is decided by the engine gate (the spec says
#: ``platform``), ``data_dir`` becomes the resolved data root, ``data_source``
#: is a fallback knob (the spec pins the source itself), and ``parameters``
#: are re-resolved by ``_engine_parameters``. Every OTHER field must come back
#: from ``job_engine_request`` equal to what the caller asked for (see
#: :func:`_not_echoed`), so a field the spec payload drops — or a new request
#: field nobody wired into the spec — can never run on a different engine
#: config than the legacy path would build.
_SPEC_REBUILT_FIELDS = frozenset({"engine_name", "data_dir", "data_source", "parameters"})


@dataclass
class RoutingLedger:
    """What a study / walk-forward run routed where — the explicit marker."""

    routed: int = 0
    legacy: int = 0
    fallback_reasons: dict[str, int] = field(default_factory=dict)

    def record(self, route: "WindowRoute") -> None:
        if route.route == ROUTE_JOB_SPEC:
            self.routed += 1
            return
        self.record_legacy(route.reason, route.error)

    def record_legacy(
        self, reason: str | None, error: BaseException | None = None
    ) -> None:
        """Count (and log) one window kept on the legacy path.

        Called with a route, and directly for a window whose legacy build
        then raised — that window still left the spec path and the published
        marker must not lose it.
        """
        self.legacy += 1
        name = reason or "unknown"
        first = name not in self.fallback_reasons
        self.fallback_reasons[name] = self.fallback_reasons.get(name, 0) + 1
        # Expected fallbacks log once per reason; a code bug caught on the
        # way to a fallback logs EVERY time with its traceback, so an earlier
        # expected fault of the same reason can never swallow it.
        if first or error is not None:
            logger.log(
                logging.ERROR if error is not None else logging.WARNING,
                "window run kept on the legacy engine-config path (%s); "
                "see runner.job_trials for the reason codes",
                name,
                exc_info=error,
            )

    def as_payload(self) -> dict[str, Any]:
        return {
            "job_spec": self.routed,
            "legacy": self.legacy,
            "fallback_reasons": dict(sorted(self.fallback_reasons.items())),
        }


_ACTIVE_LEDGER: ContextVar[RoutingLedger | None] = ContextVar(
    "job_trials_active_ledger", default=None
)


@contextmanager
def routing_ledger() -> Iterator[RoutingLedger]:
    """Collect the routing of every window run made inside the block."""
    ledger = RoutingLedger()
    token = _ACTIVE_LEDGER.set(ledger)
    try:
        yield ledger
    finally:
        _ACTIVE_LEDGER.reset(token)


def active_routing_payload() -> dict[str, Any]:
    """The active ledger's payload.

    Raises outside a :func:`routing_ledger` block: an all-zero payload would
    read as "this study routed nothing" for a runner that merely forgot the
    block, and the audit marker exists to be trusted.
    """
    ledger = _ACTIVE_LEDGER.get()
    if ledger is None:
        raise RuntimeError(
            "active_routing_payload() called outside a routing_ledger() block; "
            "wrap the study in `with routing_ledger():` or pass an explicit "
            "RoutingLedger"
        )
    return ledger.as_payload()


@contextmanager
def routing_delta() -> Iterator[dict[str, Any]]:
    """What the active ledger counted inside the block, for :func:`replay_routing`.

    The yielded dict is filled when the block ends without an error. It stays
    empty when no ledger is active.
    """
    delta: dict[str, Any] = {}
    ledger = _ACTIVE_LEDGER.get()
    before = ledger.as_payload() if ledger is not None else None
    yield delta
    if ledger is None or before is None:
        return
    after = ledger.as_payload()
    known = before["fallback_reasons"]
    delta["job_spec"] = after["job_spec"] - before["job_spec"]
    delta["fallback_reasons"] = {
        reason: count - known.get(reason, 0)
        for reason, count in after["fallback_reasons"].items()
        if count > known.get(reason, 0)
    }


def replay_routing(delta: Mapping[str, Any]) -> None:
    """Count a window run again whose outcome was reused, not run.

    The published block says how many of a study's window runs took which
    path; reusing an outcome must not change it.
    """
    ledger = _ACTIVE_LEDGER.get()
    if ledger is None or not delta:
        return
    ledger.routed += delta["job_spec"]
    for reason, count in delta["fallback_reasons"].items():
        for _ in range(count):
            ledger.record_legacy(reason)


@dataclass(frozen=True)
class WindowRoute:
    """The engine config for one window run, plus how it was built."""

    config: BacktestConfig
    route: str
    reason: str | None = None
    job: JobSpec | None = None
    #: The unexpected exception behind a fallback (a code bug, not a data or
    #: spec refusal); the ledger logs it with its traceback.
    error: BaseException | None = None


def route_window_config(
    request: EngineRunRequest,
    *,
    strategy: str | Path,
    engine: EngineAdapter | None = None,
    ledger: RoutingLedger | None = None,
) -> WindowRoute:
    """Build the engine config for one window run, through the spec if possible.

    ``request`` is the legacy request the caller already assembles (the
    resolved parameters, window and sizing it would hand the shared builder);
    ``strategy`` is the strategy file the engine will run. When the run is
    expressible as a single-job spec the config is built from that spec via
    :func:`runner.job.job_engine_request`; otherwise it is built from
    ``request`` directly and the returned route carries the fallback reason.
    A legacy build the builder then refuses still counts as a fallback before
    the builder's own exception propagates. The route is recorded on ``ledger``
    (default: the active :func:`routing_ledger`).
    """
    target = ledger if ledger is not None else _ACTIVE_LEDGER.get()
    try:
        route = _route(request, strategy=strategy, engine=engine)
    except _LegacyBuildError as exc:
        # The window fell back and the legacy builder then refused it. A
        # study keeps going after a refused trial (the optimizer records the
        # failure and runs the next one), so the fallback is counted before
        # the builder's own error is re-raised. Neither error is lost: the
        # routing error that sent the window here is logged with its
        # traceback (by the ledger, or directly without one), the builder's
        # refusal is logged with its own cause chain, and the builder's
        # exception reaches the caller with its ``__cause__`` intact.
        if target is not None:
            target.record_legacy(exc.reason, exc.routing_error)
        elif exc.routing_error is not None:
            logger.error(
                "window run kept on the legacy engine-config path (%s)",
                exc.reason,
                exc_info=exc.routing_error,
            )
        logger.warning(
            "window run kept on the legacy engine-config path (%s) and the "
            "legacy builder refused it: %s",
            exc.reason,
            exc.cause,
            exc_info=exc.cause,
        )
        raise exc.cause from exc.cause.__cause__
    if target is not None:
        target.record(route)
    elif route.error is not None:
        logger.error(
            "window run kept on the legacy engine-config path (%s)",
            route.reason,
            exc_info=route.error,
        )
    return route


class _LegacyBuildError(Exception):
    """The legacy builder refused a window the router had sent to it.

    Carries the fallback reason so the route can be counted before the
    builder's own exception reaches the caller, and the routing error (if any)
    that sent the window to the legacy builder so it is logged, not lost.
    """

    def __init__(
        self,
        reason: str,
        cause: BaseException,
        routing_error: BaseException | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.cause = cause
        self.routing_error = routing_error


def _legacy(
    request: EngineRunRequest,
    engine: EngineAdapter | None,
    reason: str,
    error: BaseException | None = None,
) -> WindowRoute:
    try:
        config = build_backtest_config(request, engine=engine)
    except Exception as exc:  # noqa: BLE001  # except-kind: propagate - the builder's own error, after the fallback is counted
        raise _LegacyBuildError(reason, exc, error) from exc
    return WindowRoute(
        config=config,
        route=ROUTE_LEGACY,
        reason=reason,
        error=error,
    )


def _knob_not_in_spec(request: EngineRunRequest) -> bool:
    """True when the request sets a knob a job spec cannot express.

    A ``data_source`` (the spec pins the source itself, from the store, so a
    caller-chosen one has no field to travel in) or a ``signal_exit_fill``
    outside the spec's two values. The risk/exit guards
    (``allow_fallback_stop`` / ``reject_missing_stop`` /
    ``require_explicit_column_roles`` / ``fixed_risk_*``) are NOT gated here:
    ``JobSpec`` carries them and :func:`_route` puts them in the window spec
    payload.
    """
    return bool(
        request.data_source
        or (
            request.signal_exit_fill is not None
            and request.signal_exit_fill not in _SPEC_SIGNAL_EXIT_FILLS
        )
    )


def _route(
    request: EngineRunRequest,
    *,
    strategy: str | Path,
    engine: EngineAdapter | None,
) -> WindowRoute:
    if not ROUTING_ENABLED:
        return _legacy(request, engine, REASON_ROUTING_DISABLED)
    if str(request.engine_name or "").strip().lower() not in _EXPRESSIBLE_ENGINES or (
        engine is not None and not isinstance(engine, NativeAdapter)
    ):
        return _legacy(request, engine, REASON_ENGINE)
    if len(request.symbols) != 1:
        return _legacy(request, engine, REASON_SYMBOLS)
    if _knob_not_in_spec(request):
        return _legacy(request, engine, REASON_KNOB)

    slug = _registered_slug(strategy)
    if slug is None:
        return _legacy(request, engine, REASON_STRATEGY)

    data_root = Path(request.data_dir) if request.data_dir else rjob.DATA_DIR
    pin, pin_reason, pin_error = _data_pin(
        data_root,
        request.symbols[0],
        request.timeframe,
        request.modeling_resolution,
        request.start_date,
        request.end_date,
    )
    if pin is None:
        return _legacy(request, engine, pin_reason or REASON_DATA_SHAPE, pin_error)
    source, manifest_sha = pin

    payload: dict[str, Any] = {
        "version": 1,
        "strategy": slug,
        "engine": "platform",
        "params": dict(request.parameters),
        "symbols": list(request.symbols),
        "timeframes": [request.timeframe],
        "range": {"from": request.start_date, "to": request.end_date},
        "data": {"source": source, "manifest_sha": manifest_sha},
        "initial_capital": request.initial_capital,
        "risk_per_trade_pct": request.risk_per_trade_pct,
        "max_position_exposure_pct": request.max_position_exposure_pct,
        "max_leverage": request.max_leverage,
        "modeling_resolution": request.modeling_resolution,
        "signal_exit_fill": request.signal_exit_fill,
        "warmup_start": request.warmup_start,
        "rules": request.rules,
        "allow_fallback_stop": request.allow_fallback_stop,
        "reject_missing_stop": request.reject_missing_stop,
        "require_explicit_column_roles": request.require_explicit_column_roles,
        "fixed_risk_max_total_exposure": request.fixed_risk_max_total_exposure,
        "fixed_risk_max_positions": request.fixed_risk_max_positions,
    }
    try:
        job = JobSpec.model_validate(payload)
    except ValidationError:
        # An invalid spec means the spec contract cannot hold this run; the
        # legacy builder then either runs it or raises its own error.
        return _legacy(request, engine, REASON_SPEC_INVALID)
    try:
        # Only what the result carries back, so it is not part of the spec.
        spec_request = dataclasses.replace(
            job_engine_request(
                job,
                strategy_path=rjob.resolve_strategy_path(job.strategy),
                data_root=data_root,
            ),
            keep_indicators=request.keep_indicators,
        )
    except ValueError as exc:
        # A VALID spec the shared builder then refuses is a regression in the
        # builder, not a property of the run: every window would take this
        # exit. Keep the legacy build but surface the traceback.
        return _legacy(request, engine, REASON_SPEC_INVALID, exc)
    if _not_echoed(request, spec_request):
        return _legacy(request, engine, REASON_NOT_CANONICAL)
    try:
        config = build_backtest_config(spec_request, engine=engine)
    except Exception as exc:  # noqa: BLE001  # except-kind: propagate - kept on the legacy build, which re-raises its own refusal after the fallback is counted
        # ``spec_request`` carries the same fields as ``request`` (checked by
        # ``_not_echoed``), so the builder refusing it is a routing bug even
        # when it is reachable only through a regression. Count the window as
        # a fallback with the traceback; the legacy build then runs it, or
        # refuses it itself, still counted.
        return _legacy(request, engine, REASON_SPEC_INVALID, exc)
    return WindowRoute(config=config, route=ROUTE_JOB_SPEC, job=job)


def _not_echoed(request: EngineRunRequest, spec_request: EngineRunRequest) -> list[str]:
    """Names of the request fields the spec round-trip did not reproduce.

    Empty when ``spec_request`` (built by ``job_engine_request``) carries every
    field of ``request`` that the spec is meant to carry, spelled the way the
    caller spelled it. ``rules`` compares as the validated rule set (a mapping
    and its model are the same rules).
    """
    differing: list[str] = []
    for item in dataclasses.fields(EngineRunRequest):
        name = item.name
        if name in _SPEC_REBUILT_FIELDS:
            continue
        asked, built = getattr(request, name), getattr(spec_request, name)
        if name == "rules" and isinstance(asked, Mapping):
            asked = BacktestRuleSet.model_validate(asked)
        if asked != built:
            differing.append(name)
    return differing


# ─── Strategy / data resolution ──────────────────────────────────────────────


def _registered_slug(strategy: str | Path) -> str | None:
    """The registry slug whose file is ``strategy``, or ``None``.

    A job spec carries only the slug and ``run_job`` resolves it through
    ``find_strategy_entry`` (first match wins), so a path is expressible only
    when that slug resolves back to the SAME file.
    """
    text = str(strategy or "").strip()
    if not text:
        return None
    candidate = Path(text).expanduser()
    try:
        resolved = (
            candidate if candidate.is_absolute() else Path.cwd() / candidate
        ).resolve()
        if not resolved.is_file():
            return None
        stamp = resolved.stat().st_mtime_ns
    except OSError:
        return None
    return _slug_for_file(str(resolved), stamp)


_SLUG_CACHE: dict[tuple[str, int], str | None] = {}


def _slug_for_file(resolved: str, stamp: int) -> str | None:
    key = (resolved, stamp)
    if key in _SLUG_CACHE:
        return _SLUG_CACHE[key]
    slug: str | None = None
    target = Path(resolved)
    for entry in iter_strategy_entries(DEFAULT_STRATEGIES_DIR):
        try:
            if entry.file_path.resolve() == target:
                slug = entry.slug
                break
        except OSError:
            continue
    if slug is not None:
        round_trip = find_strategy_entry(slug, DEFAULT_STRATEGIES_DIR)
        if round_trip is None or round_trip.file_path.resolve() != target:
            slug = None
    if len(_SLUG_CACHE) > 256:
        _SLUG_CACHE.clear()
    _SLUG_CACHE[key] = slug
    return slug


_MANIFEST_SHA_CACHE: dict[tuple[str, str, int, int], str] = {}


def _manifest_sha(data_root: Path, source: str) -> str:
    """``manifest_sha256`` cached on the manifest file's (mtime, size).

    A study makes hundreds of window runs against one manifest; hashing the
    whole file each time is pure overhead, and a changed manifest changes its
    stat, so the cache cannot serve a stale digest for an edited file.
    """
    path = ohlcv_store.manifest_path(data_root, source)
    try:
        stat = path.stat()
    except OSError as exc:
        raise JobSpecError(f"cannot read OHLCV manifest {path}: {exc}") from exc
    key = (str(data_root), source, stat.st_mtime_ns, stat.st_size)
    cached = _MANIFEST_SHA_CACHE.get(key)
    if cached is None:
        cached = rjob.manifest_sha256(data_root, source)
        if len(_MANIFEST_SHA_CACHE) > 64:
            _MANIFEST_SHA_CACHE.clear()
        _MANIFEST_SHA_CACHE[key] = cached
    return cached


_TWO_SIDED_CACHE: dict[tuple[str, str, int, str, str, str, str], bool] = {}


def _is_two_sided(
    data_root: Path,
    entry: ohlcv_store.DatasetEntry,
    start: str,
    end: str,
) -> bool:
    """``fills: bid_ask`` probe, cached per dataset state and window.

    Same predicate ``run_job`` enforces (``frame_has_ask_side`` over the
    window's frame), except for an EMPTY window: ``run_job`` refuses one
    (``attach_daily_equity`` needs a populated window), but a window run
    builds only the engine config and the engine reports no-data itself, so an
    empty window is not a routing refusal here (``True``). Only a populated
    verdict is cached. The window bounds are
    part of the key: the verdict is read off the window's slice, so a dataset
    whose ask side exists in only part of its history (ask quotes added
    mid-stream) must be re-probed per window — sharing one verdict across
    windows would let the spec route a single-price window under
    ``fills: bid_ask``, which is exactly what the legacy path never does.

    The manifest digest is part of the key too: ``write_frame`` records the
    dataset's columns in the manifest (the #507 two-sided marker), so a
    dataset rewritten to gain or lose its ask side changes the manifest even
    when its declared row count and last bar do not, and a verdict from
    before the rewrite must never be reused.
    """
    key = (
        str(entry.path),
        entry.source,
        entry.rows,
        entry.last,
        start,
        end,
        _manifest_sha(data_root, entry.source),
    )
    cached = _TWO_SIDED_CACHE.get(key)
    if cached is not None:
        return cached
    frame = ohlcv_store.read_frame(entry, start=start, end=end)
    if frame.empty:
        return True
    verdict = frame_has_ask_side(frame)
    if len(_TWO_SIDED_CACHE) > 256:
        _TWO_SIDED_CACHE.clear()
    _TWO_SIDED_CACHE[key] = verdict
    return verdict


def _pinned_matches_legacy(
    data_root: Path,
    *,
    symbol: str,
    source: str,
    timeframe: str,
    candidate: str,
    base: ohlcv_store.DatasetEntry,
    start: str,
    end: str,
) -> bool:
    """True when the source pin selects the entry this window would load.

    For every timeframe the window reads (the base one and, when modelled,
    the intrabar one) the pinned lookup and the legacy unfiltered lookup must
    select the same dataset, and that dataset's window slice must be
    two-sided: the pinned spec carries ``fills: bid_ask``.
    """
    legacy_entry = (
        base
        if candidate == timeframe
        else ohlcv_store.find_dataset(data_root, symbol, candidate)
    )
    if legacy_entry is None:
        # The base timeframe always resolves above, so only an intrabar
        # lookup lands here: both paths see no intrabar frame.
        return True
    pinned = ohlcv_store.find_dataset(
        data_root, symbol, candidate, data_source=source
    )
    if pinned is None or pinned.path.resolve() != legacy_entry.path.resolve():
        return False
    return _is_two_sided(data_root, pinned, start, end)


def _data_pin(
    data_root: Path,
    symbol: str,
    timeframe: str,
    modeling_resolution: str,
    start: str,
    end: str,
) -> tuple[tuple[str, str] | None, str | None, BaseException | None]:
    """``((source, manifest_sha), None, None)`` or ``(None, reason, error)``.

    ``error`` is set only for an UNEXPECTED exception (a code bug rather than
    a store fault), so the caller can log it with its traceback.

    A spec pins ONE source, while the legacy window run resolves every
    timeframe unfiltered. The run is expressible only when the pinned source
    selects the SAME datasets the legacy run loads — for the base timeframe
    AND the intrabar timeframe ``modeling_resolution`` selects; otherwise an
    intrabar frame stored under another source would be silently dropped on
    the spec path.
    """
    if normalize_timeframe(str(timeframe or "").strip()) not in STORE_TIMEFRAMES:
        return None, REASON_DATA_SHAPE, None
    try:
        base = ohlcv_store.find_dataset(data_root, symbol, timeframe)
        if base is None:
            return None, REASON_DATA_SHAPE, None
        source = str(base.source or "").strip()
        if not source:
            return None, REASON_DATA_SHAPE, None
        try:
            intrabar = resolve_intrabar_timeframe(timeframe, modeling_resolution)
        except ValueError:
            # The resolver reads no store: a refusal of the request's own
            # ``modeling_resolution`` is the spec contract not holding the
            # run, not a store fault (``except ValueError`` below is for
            # ``JobSpecError`` and unreadable stores).
            return None, REASON_SPEC_INVALID, None
        for candidate in dict.fromkeys([timeframe, *([intrabar] if intrabar else [])]):
            if not _pinned_matches_legacy(
                data_root,
                symbol=symbol,
                source=source,
                timeframe=timeframe,
                candidate=candidate,
                base=base,
                start=start,
                end=end,
            ):
                return None, REASON_DATA_SHAPE, None
        return (source, _manifest_sha(data_root, source)), None, None
    except (OSError, ValueError):
        # A store/manifest/frame that cannot be read or parsed (``JobSpecError``
        # is a ``ValueError``): the legacy path re-reads the same store and
        # reports its own error.
        return None, REASON_STORE_FAULT, None
    except Exception as exc:  # noqa: BLE001  # except-kind: best-effort - the legacy path still runs, but the bug is reported
        return None, REASON_STORE_FAULT, exc
