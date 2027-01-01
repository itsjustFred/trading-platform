"""Shared helpers, constants and task/job state for the viewer routers.

Moved out of ``viewer/main.py`` (improvement-run proposal S07, part 3 router split)
as a pure move — no behaviour change. Consumer modules resolve these names
through ``_vh.<name>`` attribute access so monkeypatching keeps propagating
exactly as it did when everything lived in ``viewer.main``.

Import-order caveat: the ``DATA_DIR``/``LOG_DIR`` environment bootstrap lives
in ``viewer/main.py`` and runs only when that module is imported first.
Importing this module (or a router) standalone —
e.g. from a test or a future CLI — skips that bootstrap; production enters via
``viewer.main:app``.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass
from datetime import (
    date,
    datetime,
    timezone,
)
from functools import lru_cache
from pathlib import Path
from typing import (
    Any,
    Callable,
    Literal,
    NamedTuple,
)

import pandas as pd
import pyarrow.parquet as pq
from fastapi import HTTPException
from pydantic import Field as PydanticField
from pydantic import field_validator, model_validator
from sqlmodel import SQLModel

from data_tools import (
    auto_download as _auto_download_config,
)
from data_tools import (
    cache_manager,
)
from data_tools.auto_download import reload_coverage_windows
from data_tools.catalog_builder import merge_ohlcv_entries
from live_runner.accounts_store import (
    get_live_account,
    list_live_accounts,  # noqa: F401, PLC2701
)
from live_runner.alpaca_adapter import (
    AlpacaLiveAdapter,
    resolve_alpaca_credentials,
)
from live_runner.deployments_store import (
    list_live_deployments,  # noqa: F401, PLC2701
    list_live_deployments_for_account,
)
from live_runner.ledger.store import (
    list_live_signal_executions_for_deployments,
    list_live_signals_for_deployments,
)
from live_runner.market_data_stream import LiveMarketDataStreamService
from runner.engines.rules import BacktestRuleSet, normalize_rule_set
from runner.job import (
    SlippageModelName,
    cost_engine_params,
    merge_cost_params,
)
from shared import backtest_store, ohlcv_store
from shared.atomic_io import write_text_atomically
from shared.backtest_store import (
    BACKTEST_PARTS,
    BACKTEST_TRADES_SUFFIX,  # noqa: F401 - re-exported for ``_vh.<name>`` router access
    BACKTESTS_DIR,
    BacktestChildSummary,
    list_backtest_metadata_rows,
    load_backtest_child_summary,
    load_backtest_equity_preview_map,
    load_backtest_equity_preview_points,
    load_backtest_equity_revisions,
    load_backtest_metadata_row,
    load_backtest_result,
    load_backtest_trades_page,
    load_portfolio_identities,
)

# Re-exported for ``_vh.<name>`` access from viewer routers.
from shared.backtest_store import delete_backtest as delete_backtest  # noqa: F401, PLC2701
from shared.backtest_store import delete_portfolio as delete_portfolio_record  # noqa: F401, PLC2701
from shared.backtest_store import (
    list_portfolios as list_portfolio_records,
)
from shared.constants import (
    DATA_DIR as RESOLVED_DATA_DIR,
)
from shared.constants import (
    DATA_MERGE_SENTINEL,
    normalize_timeframe,
)
from shared.constants import (
    LOG_DIR as RESOLVED_LOG_DIR,
)
from shared.db.core import (
    DB_PATH as BACKTEST_DB_PATH,
)
from shared.logging import (
    get_logger,
    redact_text,
    redact_value,
)
from shared.models import (
    BacktestResult,
    EquityPoint,
    LiveDeploymentConfig,
    Trade,
    TradeContractError,
    resolve_defined_stat,
)
from shared.models import (
    PortfolioComponent as PortfolioComponentModel,
)
from shared.paths import (
    PathContainmentError,
    safe_join,
)
from shared.strategy_registry import (
    DEFAULT_STRATEGIES_DIR,
    StrategyEntry,
    iter_strategy_files,
    load_strategy_meta,
    matches_strategy_identifier,
    strategy_documentation_path,
    strategy_identifier_aliases,
    strategy_relative_file,
    strategy_slug_for_path,
)
from shared.tasks_store import (
    delete_background_task_record,
    get_background_task_record,
    list_background_task_records,
    normalize_task_status,
    upsert_background_task_record,
)
from signal_bots.registry import get_signal_processor as get_signal_processor  # noqa: F401, PLC2701
from viewer import (
    core as legacy_viewer,
)
from viewer import (
    live_stats as _live_stats,
)
from viewer import (
    state as _viewer_state,
)
from viewer.tasks import recovery as _task_recovery
from viewer.utils import (
    known_commission as _known_commission,
)
from viewer.utils import (
    safe_float as _safe_float,
)
from viewer.utils import (
    serialize_live_timestamp as _serialize_live_timestamp,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = RESOLVED_DATA_DIR

LOG_DIR = RESOLVED_LOG_DIR

try:
    from live_runner.account_discovery import discover_configured_accounts
except ModuleNotFoundError:  # pragma: no cover - optional dependency for account discovery
    async def discover_configured_accounts() -> list[dict[str, Any]]:
        return []

logger = get_logger("viewer")

OHLCV_PARQUET_SUFFIX = ".parquet"

LIVE_DEPLOYMENTS_PATH = "/api/live/deployments"

TASK_NOT_FOUND_DETAIL = "Task not found"

INVALID_TASK_LOG_PATH_DETAIL = "Invalid task log path"

SAVED_TO_PREFIX = "saved to:"

SAVING_RESULTS_MESSAGE = "Saving results..."

PORTFOLIOS_DIR = DATA_DIR / "portfolios"

STRATEGIES_DIR = DEFAULT_STRATEGIES_DIR

REACT_DIST = PROJECT_ROOT / "frontend" / "dist"

STATIC_DIR = REACT_DIST

TASK_LOGS_DIR = LOG_DIR / "tasks"

JSON_FILE_GLOB = legacy_viewer.JSON_FILE_GLOB

BACKTEST_WATCHDOG_TIMEOUT_SECONDS = float(os.environ.get("BACKTEST_TIMEOUT_SECONDS", "300"))

BACKTEST_WATCHDOG_POLL_SECONDS = 2.0

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")

_SINGLEFLIGHT_PERSISTED_KEYS = legacy_viewer._SINGLEFLIGHT_RUNTIME_KEYS

_TASK_LOG_RESPONSE_MAX_LINES = 2000

def _kill_process_group(proc: subprocess.Popen) -> None:
    """Kill the child and everything it spawned.

    The runner is started with `start_new_session=True`, so it leads its own
    process group. A bare `proc.kill()` (SIGKILL to the direct child only)
    leaves grandchildren alive holding the inherited stdout pipe, which would
    keep the pump loop hanging and strand the task anyway.
    """
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        # ProcessLookupError (child gone) and PermissionError both derive
        # from OSError, which covers every killpg precondition failure.
        pgid = None
    if pgid is not None and pgid == proc.pid:
        # Only signal the group when the child actually leads it (it was
        # started with start_new_session=True). Otherwise the pgid is OUR
        # group and killpg would kill this process and its siblings.
        try:
            os.killpg(pgid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass

def _monitor_backtest_process(
    proc: subprocess.Popen,
    *,
    timeout_seconds: float = BACKTEST_WATCHDOG_TIMEOUT_SECONDS,
    poll_interval: float = BACKTEST_WATCHDOG_POLL_SECONDS,
    timed_out: threading.Event | None = None,
) -> bool:
    """Bound the whole child process lifetime.

    Runs alongside the stdout pump; unlike a `proc.wait(timeout=...)` after
    EOF, this watchdog fires even when a hung child never closes its stdout.
    Kills the child's whole process group when the deadline expires. Returns
    True when the child exited inside the budget, False when it was killed.
    When `timed_out` is given, it is set before the kill so the caller's
    failure path can report the watchdog timeout instead of the kill's
    negative exit code.
    """
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        if proc.poll() is not None:
            return True
        if time.monotonic() >= deadline:
            logger.warning(
                "Backtest watchdog: child pid %s exceeded %.0fs; terminating",
                proc.pid,
                timeout_seconds,
            )
            if timed_out is not None:
                timed_out.set()
            _kill_process_group(proc)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            return False
        time.sleep(max(0.01, float(poll_interval)))

DATA_TASKS = legacy_viewer.DATA_TASKS

DATA_TASKS_LOCK = legacy_viewer.DATA_TASKS_LOCK

ACTIVE_TASK_STATUSES = legacy_viewer.ACTIVE_TASK_STATUSES

FINAL_TASK_STATUSES = legacy_viewer.FINAL_TASK_STATUSES

_running_jobs = legacy_viewer._running_jobs

_JOBS_LOCK = legacy_viewer._JOBS_LOCK

_JOBS_TIMESTAMP = legacy_viewer._JOBS_TIMESTAMP

def _set_job_status(job_id: str, status: str) -> None:
    """Single lock-guarded status write (no-op for an unregistered job)."""
    legacy_viewer.set_job_status(job_id, status)

def _finish_job(
    job_id: str,
    *,
    status: str,
    result: Any | None,
    error: str | None,
) -> None:
    """Finalize status/result/error in one lock-guarded write on core's helper."""
    legacy_viewer.finish_job(job_id, status=status, result=result, error=error)

def _register_job(job_id: str, job: dict[str, Any]) -> None:
    """Register a job payload under the shared lock."""
    with _JOBS_LOCK:
        _running_jobs[job_id] = job
        _JOBS_TIMESTAMP[job_id] = time.monotonic()

_refresh_catalog = legacy_viewer._refresh_catalog

_LEGACY_START_DATA_TASK = legacy_viewer._start_data_task

_create_task_record = legacy_viewer._create_task_record

_set_task_status = legacy_viewer._set_task_status

_update_task_progress = legacy_viewer._update_task_progress

_update_task_fields = legacy_viewer._update_task_fields

_mark_task_finished = legacy_viewer._mark_task_finished

_snapshot_task = legacy_viewer._snapshot_task

_get_task = legacy_viewer._get_task

_task_log_path = legacy_viewer._task_log_path

_task_timestamp = legacy_viewer._task_timestamp

_write_task_log_line = legacy_viewer._write_task_log_line

_write_task_traceback = legacy_viewer._write_task_traceback

_serialize_task = legacy_viewer._serialize_task

_strategy_path = legacy_viewer._strategy_path

_parse_timeframe_list = legacy_viewer._parse_timeframe_list

_normalize_dukascopy_genesis_timeframe = legacy_viewer._normalize_dukascopy_genesis_timeframe

_load_dukascopy_genesis = legacy_viewer._load_dukascopy_genesis

_categorize_path = legacy_viewer._categorize_path

_load_catalog_ohlcv_entries = legacy_viewer._load_catalog_ohlcv_entries

_warning_message_from_entry = legacy_viewer._warning_message_from_entry

_dolthub_pull = legacy_viewer._dolthub_pull

_LEGACY_CREATE_TASK_RECORD = _create_task_record

_LEGACY_SET_TASK_STATUS = _set_task_status

_LEGACY_UPDATE_TASK_PROGRESS = _update_task_progress

_LEGACY_UPDATE_TASK_FIELDS = _update_task_fields

_LEGACY_MARK_TASK_FINISHED = _mark_task_finished

_LEGACY_GET_TASK = _get_task

_LEGACY_SERIALIZE_TASK = _serialize_task

def _run_coroutine_sync(coroutine_factory: Callable[[], Any]) -> Any:
    """Drive an async helper from sync code without `asyncio.run()`.

    The coroutine runs on its own worker thread with a private loop, so this
    stays safe whether the caller is a worker thread or the event loop itself
    (`asyncio.run()` would raise `RuntimeError` in the latter case and each
    call would otherwise spin a throwaway loop).
    """
    result: dict[str, Any] = {}
    done = threading.Event()

    def _runner() -> None:
        try:
            result["payload"] = asyncio.run(coroutine_factory())
        except BaseException as exc:  # noqa: BLE001 - re-raised verbatim on the joining thread
            result["error"] = exc
            raise
        finally:
            done.set()

    thread = threading.Thread(target=_runner, daemon=True, name="coro-sync-dispatch")
    thread.start()
    done.wait()
    if "error" in result:
        raise result["error"]
    return result.get("payload")

def _run_backtest_sync(runner: Callable[[Any], Any], payload: Any) -> Any:
    """Invoke the async `run_backtest` route logic from sync helpers."""
    async def _invoke() -> Any:
        return await runner(payload)

    return _run_coroutine_sync(lambda: _invoke())

_RECOVERY_SPEC_VERSION = _task_recovery.RECOVERY_SPEC_VERSION

_RECOVERY_BACKTEST_ENGINES = _task_recovery.RECOVERY_BACKTEST_ENGINES

_RECOVERY_DOWNLOAD_SOURCES = _task_recovery.RECOVERY_DOWNLOAD_SOURCES

_RECOVERY_SYMBOL_RE = _task_recovery.RECOVERY_SYMBOL_RE

_RECOVERY_TIMEFRAME_RE = _task_recovery.RECOVERY_TIMEFRAME_RE

_RECOVERY_EXECUTABLE_KEYS = _task_recovery.RECOVERY_EXECUTABLE_KEYS

_is_executable_recovery_key = _task_recovery.is_executable_recovery_key

_contains_executable_command = _task_recovery.contains_executable_command

_strip_executable_command_fields = _task_recovery.strip_executable_command_fields

_parse_recovery_spec = _task_recovery.parse_recovery_spec

_recovery_list = _task_recovery.recovery_list

_recovery_symbols = _task_recovery.recovery_symbols

_recovery_timeframes = _task_recovery.recovery_timeframes

_recovery_date = _task_recovery.recovery_date

_recovery_bool = _task_recovery.recovery_bool

_recovery_int = _task_recovery.recovery_int

_backtest_request_from_recovery_spec = _task_recovery.backtest_request_from_recovery_spec

_download_request_from_recovery_spec = _task_recovery.download_request_from_recovery_spec

_mark_task_manual_required = _task_recovery.mark_task_manual_required

_dispatch_typed_data_recovery = _task_recovery.dispatch_typed_data_recovery

_resume_interrupted_backtest_task = _task_recovery.resume_interrupted_backtest_task

_resume_interrupted_data_task = _task_recovery.resume_interrupted_data_task

_download_task_spec = _task_recovery.download_task_spec

class LogContentModel(SQLModel):
    name: str
    lines: list[str]
    total_lines: int

class NameUpdateRequest(SQLModel):
    name: str

class BacktestRunRequest(SQLModel):
    strategy: str
    engine: str = "native"
    symbols: list[str]
    timeframe: str = "1d"
    data_source: str = ""
    start: str = ""
    end: str = ""
    capital: float = 100000.0
    # Stricter than ``runner.job.JobSpec.risk_per_trade_pct`` (le=1.0) on
    # purpose: the API edge refuses a 100 % risk per trade, which is safe -
    # every request it accepts is also a valid spec. Changing it would also
    # change the public OpenAPI snapshot.
    risk_per_trade_pct: float | None = PydanticField(default=None, ge=0.0, lt=1.0)
    # #240: above 1 is leverage; the engine bounds the notional by
    # max_leverage (1x when unset) — no upper bound here.
    max_position_pct: float | None = PydanticField(default=None, gt=0.0)
    max_leverage: float | None = PydanticField(default=None, gt=0.0)
    modeling_resolution: str | None = "open_close"
    intrabar_resolution: str | None = None
    parameters: dict[str, Any] = {}
    # #635: explicit cost declarations, named and shaped exactly like the
    # ``runner.job.JobSpec`` fields of the same name (no second cost model).
    # Omitted (``None``) keeps today's behaviour: costs, if any, ride inside
    # ``parameters``. ``fees`` is ``"zero"`` or ``{rate, flat_per_trade}``
    # (fraction of notional per side / flat amount per closed trade);
    # ``slippage_bps`` / ``slippage_default_bps`` are basis points per fill
    # side. A cost declared both here and in ``parameters`` is refused.
    fees: str | dict[str, Any] | None = None
    slippage: SlippageModelName | None = None
    slippage_bps: float | None = PydanticField(default=None, ge=0.0, allow_inf_nan=False)
    slippage_default_bps: float | None = PydanticField(
        default=None, ge=0.0, allow_inf_nan=False
    )
    # #431: the backtest rule set, the same ``runner.engines.rules.BacktestRuleSet``
    # the CLI ``--rules`` flag and the job spec's ``rules`` section validate
    # against (``extra="forbid"``: an unknown rule or field is a 422, never a
    # silently rule-free run). Omitted (``None``) runs rule-free as before.
    rules: BacktestRuleSet | None = None
    # What the saved backtest keeps. The stats are the same either
    # way; ``daily`` saves one equity point per UTC day.
    equity_resolution: Literal["daily", "full"] = "daily"
    keep_indicators: bool = False

    @field_validator("slippage_bps", "slippage_default_bps", mode="before")
    @classmethod
    def _reject_bool_cost(cls, value: Any) -> Any:
        # Pydantic lax mode coerces True to 1.0; a bool is never a real cost.
        if isinstance(value, bool):
            raise ValueError("a boolean is not a valid slippage value")
        return value

    @model_validator(mode="after")
    def _validate_cost_declarations(self) -> "BacktestRunRequest":
        """Same checks ``JobSpec`` applies, plus the ``parameters`` conflict.

        Raised as ``ValueError`` so FastAPI answers 422 and a recovered task
        spec is refused the same way.
        """
        merge_cost_params(
            self.parameters,
            cost_engine_params(
                fees=self.fees,
                slippage=self.slippage,
                slippage_bps=self.slippage_bps,
                slippage_default_bps=self.slippage_default_bps,
            ),
        )
        return self

    @field_validator("rules", mode="after")
    @classmethod
    def _normalize_rules(cls, value: BacktestRuleSet | None) -> BacktestRuleSet | None:
        """The rule set the CLI's ``parse_rules_arg`` would hand the engine.

        ``normalize_rule_set`` collapses an empty ``{}`` to ``None`` so the
        viewer, the CLI and the job spec name the same run identically.
        """
        return normalize_rule_set(value)


_safe_asset_id = legacy_viewer._safe_asset_id

_contained_asset_path = legacy_viewer._contained_asset_path

def _contained_client_data_file(
    raw_path: str, *, allowed_suffix: str, base_dir: Path | None = None
) -> Path | None:
    """Validate a client-supplied data file path for reading or subprocess use.

    The resolved path must stay inside the client data tree (``DATA_DIR`` by
    default — signal CSVs live under ``DATA_DIR / "signals"`` and OHLCV
    parquet under ``DATA_DIR / "ohlcv"``) and must carry the expected suffix,
    so requests can neither read arbitrary files nor point a subprocess at
    code outside the data directory. ``base_dir`` narrows the tree for
    callers that manage a single subtree. Containment is
    :func:`shared.paths.safe_join`'s decision; absolute paths are accepted
    here because the client sends one, and are still checked against ``base``.
    """
    normalized = str(raw_path or "").strip()
    if not normalized:
        return None
    base = base_dir or DATA_DIR
    try:
        # Resolved first so the value keeps its old meaning: a relative path is
        # relative to the viewer's cwd (never inside DATA_DIR), and an absolute
        # one with a ``..`` that lands inside the tree is accepted. Containment
        # is safe_join's decision.
        resolved = Path(normalized).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    try:
        candidate = safe_join(base, resolved, allow_absolute=True)
    except PathContainmentError:
        return None
    if candidate.suffix.lower() != allowed_suffix.lower():
        return None
    return candidate

_live_market_data_service = LiveMarketDataStreamService(max_bars_per_symbol=500)

class _StoredResultViolatesContract(Exception):
    """A stored backtest row exists but breaks the Trade contract."""

def _load_stored_result_or_raise(
    backtest_id: str, parts: Collection[str] = BACKTEST_PARTS
) -> BacktestResult | None:
    """``load_backtest_result``; a Trade-contract violation (e.g. a legacy
    lower-case direction) is logged and re-raised as a private marker. Every
    other error propagates unchanged."""
    try:
        if parts == BACKTEST_PARTS:
            return load_backtest_result(backtest_id)
        return load_backtest_result(backtest_id, parts=parts)
    except TradeContractError as exc:
        logger.warning("Stored backtest %s violates the trade contract: %s", backtest_id, exc)
        raise _StoredResultViolatesContract(backtest_id) from exc

def _load_result_parts(
    backtest_id: str, parts: Collection[str]
) -> tuple[BacktestResult | None, BacktestChildSummary | None]:
    """:func:`_load_result` for a reader that needs only ``parts`` of a backtest.

    The second value counts the stored rows, including the parts left out. It is
    ``None`` when the result is complete: read from the JSON artifact, or missing.
    """
    summary = load_backtest_child_summary(backtest_id)
    if summary is None:
        return _load_result(backtest_id), None
    return _load_result(backtest_id, parts), summary


def _load_trades_page(backtest_id: str, *, offset: int, limit: int) -> list[Trade] | None:
    """One page of trades, ``None`` where :func:`_load_result` finds no result."""
    try:
        page = load_backtest_trades_page(backtest_id, offset=offset, limit=limit)
    except TradeContractError as exc:
        logger.warning("Stored backtest %s violates the trade contract: %s", backtest_id, exc)
        return None
    if page is not None:
        return page
    result = _load_result(backtest_id)
    return None if result is None else result.trades[offset : offset + limit]


def _load_result(
    backtest_id: str, parts: Collection[str] = BACKTEST_PARTS
) -> BacktestResult | None:
    try:
        result = _load_stored_result_or_raise(backtest_id, parts)
    except _StoredResultViolatesContract:
        # The row exists: never fall back to the JSON artifact here.
        return None
    if result is not None:
        return result

    # Read-only JSON fallback: the artifact is served as-is and SQLite is
    # never written on a read — the startup ``migrate_json_to_sqlite`` pass
    # owns the JSON→SQLite back-fill (#230 containment lives in the store).
    try:
        return backtest_store.load(backtest_id, backtests_dir=BACKTESTS_DIR)
    except Exception as exc:
        # The type name rides along: a ``ValueError`` (path escape), an
        # ``OSError`` (disk) and a ``JSONDecodeError`` (corrupt artifact) all
        # end up here, and the message alone does not tell them apart.
        logger.warning(
            "Could not load fallback JSON backtest %s: %s: %s",
            backtest_id,
            type(exc).__name__,
            exc,
        )
        return None

def _validated_task_id(task_id: str) -> str:
    normalized = str(task_id or "").strip()
    if _TASK_ID_RE.fullmatch(normalized) is None:
        raise HTTPException(status_code=400, detail="Invalid task id")
    return normalized

def _validated_task_log_path(task_id: str) -> Path:
    normalized = _validated_task_id(task_id)
    try:
        # Symlinks are refused outright: this path is read and appended to, and
        # a swap between check and use must not redirect either.
        return safe_join(TASK_LOGS_DIR, f"task_{normalized}.log", refuse_symlinks=True)
    except PathContainmentError:
        raise HTTPException(status_code=400, detail=INVALID_TASK_LOG_PATH_DETAIL) from None

def _task_for_log_access(task_id: str) -> tuple[str, dict[str, Any], Path]:
    normalized = _validated_task_id(task_id)
    record = get_background_task_record(normalized)
    if record is None or str(record.get("id") or "") != normalized:
        raise HTTPException(status_code=404, detail=TASK_NOT_FOUND_DETAIL)
    task = _get_task(normalized)
    if task is None:
        raise HTTPException(status_code=404, detail=TASK_NOT_FOUND_DETAIL)
    log_file = _validated_task_log_path(normalized)
    configured_log = task.get("log_file")
    if configured_log:
        try:
            configured_raw = Path(str(configured_log))
            configured_path = configured_raw.resolve()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=INVALID_TASK_LOG_PATH_DETAIL) from exc
        if (
            configured_raw.is_symlink()
            or configured_path != log_file
            or configured_path.is_symlink()
        ):
            raise HTTPException(status_code=400, detail=INVALID_TASK_LOG_PATH_DETAIL)
    return normalized, task, log_file

_DATA_SYMBOL_METADATA_KEYS = {
    "symbol",
    "timeframe",
    "path",
    "size_mb",
    "row_count",
    "file_count",
    "files",
    "start",
    "end",
    "source",
    "sources",
    "asset_class",
    "asset_classes",
    "columns",
    "last_updated",
    "validation",
    "warning_message",
    "validation_message",
    "error",
    "repo",
    "segment_count",
    "segments",
    "source_details",
}

_DATA_SEGMENT_METADATA_KEYS = {
    "path",
    "start",
    "end",
    "rows",
    "size_bytes",
    "segment",
    "last_updated",
    "validation",
    "error",
    "source",
    "asset_class",
}

def _optional_float(value: object) -> float | None:
    """Coerce to float, but let an absent value stay absent.

    ``_safe_float`` substitutes a default, which for psr and p_value means an
    undefined metric becomes the *worst* attainable value (psr 0.0, p_value 1.0)
    and so reads as a measured result rather than a missing one. runner/stats.py
    already names what it could not compute in ``stats["undefined_metrics"]``, and
    shared/backtest_store.py now lets that None through; this keeps it intact on the
    way to the client, where the UI already renders "N/A" for it.
    """
    # A bool is corrupt data here, not 1.0/0.0 — same rule as
    # shared.money.known_commission (G22).
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return numeric if math.isfinite(numeric) else None

def _round_optional(value: float | None, digits: int) -> float | None:
    """Round a value that may legitimately be absent.

    ``round(None, 4)`` is a TypeError, and it fired as a 500 on the backtests
    list the moment an undefined PSR was allowed to stay None. An absent metric
    has to survive formatting as well as parsing.
    """
    return None if value is None else round(value, digits)

@lru_cache(maxsize=8192)
def _parse_iso_datetime_cached(text: str) -> datetime | None:
    normalized = str(text or "").strip()
    if not normalized:
        return None
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        fallback = pd.to_datetime(normalized, utc=True, errors="coerce")
        if pd.isna(fallback):
            return None
        return fallback.to_pydatetime()

def _parse_iso_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    return _parse_iso_datetime_cached(text)

def _task_category_from_kind_source(kind: Any, source: Any) -> str:
    kind_key = str(kind or "").strip().lower()
    source_key = str(source or "").strip().lower()
    if kind_key == "backtest":
        return "backtest"
    if kind_key in {"optimization", "agent_conversion"}:
        return "optimization"
    if source_key == "resample":
        return "resample"
    return "download"

def _normalize_task_category(value: Any, kind: Any, source: Any) -> str:
    category = str(value or "").strip().lower()
    if category in {"backtest", "download", "optimization", "resample"}:
        return category
    return _task_category_from_kind_source(kind, source)

def _sanitize_progress_history(entries: Any) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    if not isinstance(entries, list):
        return history
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        timestamp = str(entry.get("timestamp") or "").strip()
        if not timestamp:
            continue
        percent = _safe_float(entry.get("percent"), default=float("nan"))
        if not math.isfinite(percent):
            continue
        history.append(
            {
                "timestamp": timestamp,
                "percent": max(0.0, min(100.0, round(percent, 2))),
            }
        )
    return history[-120:]

def _task_status_or_manual(value: object) -> str:
    try:
        return normalize_task_status(value)
    except ValueError:
        return "manual_required"

def _task_status_weight(value: object) -> float:
    return _viewer_state._TASK_STATUS_WEIGHTS.get(_task_status_or_manual(value), 100.0)

def _ensure_task_runtime_metadata(task: dict[str, Any]) -> None:
    started_at = str(task.get("started_at") or task.get("created_at") or _now_iso())
    task["started_at"] = started_at
    task["category"] = _normalize_task_category(task.get("category"), task.get("kind"), task.get("source"))
    history = _sanitize_progress_history(task.get("progress_history"))
    if not history:
        history = [
            {
                "timestamp": started_at,
                "percent": max(0.0, min(100.0, _safe_float(task.get("progress"), 0.0))),
            }
        ]
    task["progress_history"] = history

def _append_task_progress_history(task: dict[str, Any], percent: Any) -> None:
    numeric = _safe_float(percent, default=float("nan"))
    if not math.isfinite(numeric):
        return
    _ensure_task_runtime_metadata(task)
    bounded = max(0.0, min(100.0, round(numeric, 2)))
    history = list(task.get("progress_history") or [])
    if history:
        last = history[-1]
        if _safe_float(last.get("percent"), default=-1.0) == bounded:
            return
    history.append({"timestamp": _now_iso(), "percent": bounded})
    task["progress_history"] = history[-120:]

def _task_elapsed_seconds(task: dict[str, Any], status: str) -> int | None:
    status = _task_status_or_manual(status)
    started = _parse_iso_datetime(task.get("started_at") or task.get("created_at"))
    if started is None:
        return None
    if status in FINAL_TASK_STATUSES:
        ended = _parse_iso_datetime(task.get("finished_at") or task.get("updated_at")) or datetime.now(
            timezone.utc
        )
    else:
        ended = datetime.now(timezone.utc)
    elapsed = (ended - started).total_seconds()
    if elapsed < 0:
        return 0
    return round(elapsed)

def _task_eta_seconds(task: dict[str, Any], status: str, elapsed_seconds: int | None) -> int | None:
    status = _task_status_or_manual(status)
    if elapsed_seconds is None or status in FINAL_TASK_STATUSES:
        return None
    progress = _safe_float(task.get("progress"), 0.0)
    if progress <= 0.0 or progress >= 100.0:
        return None
    eta = elapsed_seconds * (100.0 - progress) / progress
    if not math.isfinite(eta):
        return None
    return max(0, round(eta))

def _json_safe(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:
        return str(value)

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _normalize_order(value: str, *, default: str = "desc") -> str:
    normalized = str(value or default).strip().lower()
    return "asc" if normalized == "asc" else "desc"

def _measured_last_sort_key(value: Any, *, descending: bool) -> tuple[int, float]:
    """Ascending key that keeps unmeasured values last in both directions.

    ``(0, oriented)`` for a measurement — negated when descending so the
    ascending sort still yields largest-first — and ``(1, 0.0)`` for unknown,
    which sorts after every measured value either way.
    """
    numeric = _safe_float(value, float("nan")) if value is not None else float("nan")
    if not math.isfinite(numeric):
        return (1, 0.0)
    return (0, -numeric if descending else numeric)

def _portfolio_equity_preview(values: Any, *, limit: int = 50) -> list[float]:
    if not isinstance(values, list) or not values:
        return []
    numeric_values = []
    for point in values:
        if isinstance(point, dict):
            numeric_values.append(_safe_float(point.get("equity"), 0.0))
        else:
            numeric_values.append(_safe_float(point, 0.0))
    numeric_values = [float(value) for value in numeric_values if math.isfinite(value)]
    return _downsample_numeric_minmax(numeric_values, limit=limit)

def _downsample_numeric_minmax(values: list[float], *, limit: int) -> list[float]:
    """Downsample a numeric series while preserving extremes.

    Produces up to ~2*bucket_count points (min+max per bucket) plus final point,
    which captures drawdowns/peaks better than uniform stepping.
    """
    if not values:
        return []

    normalized_limit = int(limit) if isinstance(limit, int) else 50
    normalized_limit = max(1, min(normalized_limit, 2000))
    if len(values) <= normalized_limit:
        return [float(v) for v in values]

    # Reserve space for the last point so the series always ends correctly.
    # For min/max sampling we target about half as many buckets as limit.
    bucket_count = max(1, (normalized_limit - 1) // 2)
    n = len(values)
    step = n / bucket_count

    sampled: list[float] = []
    for bucket in range(bucket_count):
        start = int(bucket * step)
        end = int((bucket + 1) * step)
        if bucket == bucket_count - 1:
            end = n
        if start >= n:
            break
        if end <= start:
            end = min(n, start + 1)

        window = values[start:end]
        if not window:
            continue
        min_val = min(window)
        max_val = max(window)

        # Keep a stable order to reduce “zig-zag” artifacts when min/max are equal.
        if min_val == max_val:
            sampled.append(float(min_val))
        else:
            sampled.append(float(min_val))
            sampled.append(float(max_val))

    sampled.append(float(values[-1]))
    # Hard cap in case bucket logic overshoots.
    if len(sampled) > normalized_limit:
        sampled = [*sampled[: normalized_limit - 1], float(values[-1])]
    return sampled

def _portfolio_stats_have_values(stats: dict[str, Any]) -> bool:
    if not isinstance(stats, dict):
        return False
    keys = ("net_profit", "total_return", "sharpe", "cagr", "max_drawdown", "win_rate", "trade_count")
    for key in keys:
        numeric = _safe_float(stats.get(key), 0.0)
        if abs(numeric) > 1e-12:
            return True
    return False

def _portfolio_stats_from_trades(
    trades: list[dict[str, Any]],
    *,
    account_capital: float,
) -> dict[str, Any]:
    if not trades:
        return {}

    ordered_trades = sorted(trades, key=_component_trade_time)
    total_pnl = 0.0
    wins = 0
    equity = account_capital
    peak = account_capital
    max_drawdown = 0.0

    for trade in ordered_trades:
        pnl_value = trade.get("net_pnl")
        if pnl_value is None:
            pnl_value = _safe_float(trade.get("pnl"), 0.0)
            pnl_value -= _safe_float(trade.get("fees"), 0.0)
        pnl = _safe_float(pnl_value, 0.0)
        total_pnl += pnl
        equity += pnl
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
        if pnl > 0:
            wins += 1

    trade_count = len(ordered_trades)
    win_rate = (wins / trade_count) if trade_count else 0.0
    total_return = (total_pnl / account_capital) if account_capital else 0.0
    return {
        "trade_count": trade_count,
        "net_profit": round(total_pnl, 6),
        "total_return": round(total_return, 8),
        "win_rate": round(win_rate, 8),
        "max_drawdown": round(max_drawdown, 8),
    }

def _portfolio_summary_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    account_capital = _safe_float(payload.get("account_capital"), 100000.0) or 100000.0
    stats = legacy_viewer.PortfolioStats.from_dict(payload.get("combined_stats", {})).to_dict()
    trades = payload.get("trades") if isinstance(payload.get("trades"), list) else []
    normalized_trades = [trade for trade in trades if isinstance(trade, dict)]
    if normalized_trades and not _portfolio_stats_have_values(stats):
        stats = {
            **stats,
            **_portfolio_stats_from_trades(
                normalized_trades,
                account_capital=account_capital,
            ),
        }
    # None stays None: combined_stats carries null for a metric the producer
    # named in undefined_metrics, and coercing it to 0.0 here would publish a
    # fabricated measurement that sorts as measured zero.
    cagr = _optional_float(stats.get("cagr"))
    max_drawdown_raw = _optional_float(stats.get("max_drawdown"))
    max_drawdown = abs(max_drawdown_raw) if max_drawdown_raw is not None else None
    net_profit = _optional_float(stats.get("net_profit"))
    total_return = _optional_float(stats.get("total_return"))
    win_rate = _normalize_win_rate(stats.get("win_rate"))
    p_value = _optional_float(stats.get("p_value"))
    components = payload.get("components") if isinstance(payload.get("components"), list) else []
    return {
        "id": str(payload.get("id") or ""),
        "name": str(payload.get("name") or ""),
        "account_capital": account_capital,
        "strategy_count": len(components),
        "total_return": total_return,
        "sharpe_ratio": _round_optional(_optional_float(stats.get("sharpe")), 6),
        "sharpe": _round_optional(_optional_float(stats.get("sharpe")), 3),
        "cagr": _round_optional(cagr * 100.0 if cagr is not None else None, 2),
        "max_drawdown": max_drawdown,
        "max_drawdown_pct": _round_optional(
            max_drawdown * 100.0 if max_drawdown is not None else None, 2
        ),
        "net_profit": _round_optional(net_profit, 2),
        "net_profit_pct": _round_optional(
            net_profit / account_capital * 100 if net_profit is not None else None, 2
        ),
        "psr": stats.get("psr"),
        "p_value": round(p_value, 6) if p_value is not None else None,
        "win_rate": _round_optional(
            win_rate * 100.0 if win_rate is not None else None, 2
        ),
        "trade_count": int(_safe_float(stats.get("trade_count"), len(normalized_trades))),
        "equity_mini": _portfolio_equity_preview(payload.get("combined_equity", []), limit=50),
        "created_at": str(payload.get("created_at", "")),
    }

def _refresh_portfolio_meta_cache() -> int:
    payloads = _snapshot_portfolio_payloads()
    next_cache: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        portfolio_id = str(payload.get("id") or "").strip()
        if not portfolio_id:
            continue
        next_cache[portfolio_id] = _portfolio_summary_from_payload(payload)
    with _viewer_state._PORTFOLIO_META_CACHE_LOCK:
        _viewer_state._PORTFOLIO_META_CACHE.clear()
        _viewer_state._PORTFOLIO_META_CACHE.update(next_cache)
        _viewer_state._PORTFOLIO_META_CACHE_WARMED = True
    return len(next_cache)

def _snapshot_portfolio_payloads() -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    PORTFOLIOS_DIR.mkdir(parents=True, exist_ok=True)

    for file_path in sorted(PORTFOLIOS_DIR.glob(JSON_FILE_GLOB)):
        try:
            data = _normalize_portfolio_payload(json.loads(file_path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Could not read portfolio %s: %s", file_path.name, exc)
            continue
        portfolio_id = str(data.get("id") or file_path.stem).strip()
        if not portfolio_id:
            continue
        data["id"] = portfolio_id
        by_id[portfolio_id] = data

    try:
        records = list_portfolio_records()
    except Exception as exc:
        logger.warning("Could not read portfolio records from DB: %s", exc)
        records = []
    for record in records:
        if hasattr(record, "model_dump"):
            source = record.model_dump()
        elif isinstance(record, dict):
            source = dict(record)
        else:
            source = {}
        data = _normalize_portfolio_payload(source)
        portfolio_id = str(data.get("id") or "").strip()
        if not portfolio_id or portfolio_id in by_id:
            continue
        by_id[portfolio_id] = data

    payloads = list(by_id.values())
    payloads.sort(
        key=lambda item: (
            str(item.get("created_at") or ""),
            str(item.get("id") or ""),
        ),
        reverse=True,
    )
    return payloads

class PortfolioStoreState(NamedTuple):
    """Which portfolios are stored, cheap enough to look at before every delete."""

    files: dict[str, tuple[int, ...]]
    records: dict[str, tuple[Any, ...]]


#: A file written this shortly before it is looked at can be written again
#: without its timestamp moving.
_FILE_TIMESTAMP_SETTLE_NS = 1_000_000_000

def _portfolio_store_state() -> PortfolioStoreState | None:
    """The current state, or ``None`` when it cannot tell a change reliably."""
    settled_before = time.time_ns() - _FILE_TIMESTAMP_SETTLE_NS
    files: dict[str, tuple[int, ...]] = {}
    try:
        for path in PORTFOLIOS_DIR.glob(JSON_FILE_GLOB):
            stat = path.stat()
            if max(stat.st_mtime_ns, stat.st_ctime_ns) > settled_before:
                return None
            files[path.name] = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
        records = load_portfolio_identities()
    except Exception as exc:
        logger.warning("Could not read the portfolio store state: %s", exc)
        return None
    return PortfolioStoreState(files=files, records=records)

def _maintenance_journal_path(artifact_path: Path) -> Path:
    return artifact_path.with_name(f".{artifact_path.name}.delete-journal.json")

def _maintenance_staged_path(artifact_path: Path) -> Path:
    return artifact_path.with_name(f".{artifact_path.name}.delete-staged")

def _write_maintenance_journal(path: Path, payload: dict[str, Any]) -> None:
    write_text_atomically(path, json.dumps(payload, sort_keys=True))

def _remove_maintenance_journal(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True

def _recover_maintenance_delete_journal(
    journal_path: Path,
    *,
    kind: str,
    expected_path: Path,
    db_delete: Callable[[str], bool],
) -> bool:
    try:
        payload = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    task_id = _safe_asset_id(payload.get("asset_id"))
    if not task_id or str(payload.get("kind") or "") != kind:
        return False
    original = expected_path.resolve()
    staged = _maintenance_staged_path(original)
    if Path(str(payload.get("original") or "")).resolve() != original:
        return False
    if Path(str(payload.get("staged") or "")).resolve() != staged:
        return False
    if staged.is_symlink():
        return False
    phase = str(payload.get("phase") or "prepared")
    if phase == "rollback_failed":
        return False
    if staged.exists():
        if not staged.is_file():
            return False
        if phase != "db_deleted":
            try:
                db_delete(task_id)
            except Exception:
                return False
        try:
            _write_maintenance_journal(
                journal_path,
                {**payload, "phase": "db_deleted"},
            )
        except OSError:
            return False
        try:
            staged.unlink()
        except OSError:
            return False
        return _remove_maintenance_journal(journal_path)
    if original.exists():
        _remove_maintenance_journal(journal_path)
        return False
    if phase == "db_deleted":
        return _remove_maintenance_journal(journal_path)

    return False

def _delete_asset_with_artifacts(
    asset_id: str,
    *,
    kind: str,
    artifact_path: Path | None,
    db_delete: Callable[[str], bool],
) -> dict[str, Any]:
    normalized_id = _safe_asset_id(asset_id)
    result: dict[str, Any] = {
        "id": normalized_id,
        "status": "failed",
        "database": "not_attempted",
        "artifact": "not_attempted",
    }
    if not normalized_id or artifact_path is None:
        result["error"] = "invalid asset"
        return result
    raw_path = artifact_path
    if raw_path.is_symlink() or raw_path.parent.is_symlink():
        result["error"] = "invalid artifact path"
        return result
    if raw_path.exists() and not raw_path.is_file():
        result["artifact"] = "failed"
        result["error"] = "artifact is not a regular file"
        return result

    journal_path = _maintenance_journal_path(raw_path)
    staged_path = _maintenance_staged_path(raw_path)
    if journal_path.exists():
        recovered = _recover_maintenance_delete_journal(
            journal_path,
            kind=kind,
            expected_path=raw_path,
            db_delete=db_delete,
        )
        if (
            recovered
            and not journal_path.exists()
            and not staged_path.exists()
            and not raw_path.exists()
        ):
            result.update(
                status="deleted",
                database="recovered",
                artifact="deleted",
            )
            return result
    if staged_path.exists():
        result.update(
            status="cleanup_pending",
            database="unknown",
            artifact="staged",
            recovery_required=True,
            manual_required=True,
            error="previous delete is awaiting cleanup",
        )
        return result

    staged = False
    if raw_path.exists():
        payload = {
            "version": 1,
            "kind": kind,
            "asset_id": normalized_id,
            "original": str(raw_path.resolve()),
            "staged": str(staged_path.resolve()),
            "phase": "prepared",
        }
        try:
            _write_maintenance_journal(journal_path, payload)
            os.replace(raw_path, staged_path)
            staged = True
            _write_maintenance_journal(journal_path, {**payload, "phase": "staged"})
        except OSError as exc:
            rollback_error: OSError | None = None
            if staged and staged_path.exists() and not raw_path.exists():
                try:
                    os.replace(staged_path, raw_path)
                except OSError as restore_exc:
                    rollback_error = restore_exc
            if rollback_error is not None:
                try:
                    _write_maintenance_journal(
                        journal_path,
                        {**payload, "phase": "rollback_failed"},
                    )
                except OSError:
                    pass
                result.update(
                    status="cleanup_pending",
                    artifact="staged",
                    recovery_required=True,
                    manual_required=True,
                    journal_pending=True,
                    error=redact_text(str(rollback_error))[:300],
                )
                return result
            if not _remove_maintenance_journal(journal_path):
                result.update(
                    status="cleanup_pending",
                    artifact="restored",
                    recovery_required=True,
                    manual_required=True,
                    journal_pending=True,
                    error=redact_text(str(exc))[:300],
                )
                return result
            result["artifact"] = "failed"
            result["error"] = redact_text(str(exc))[:300]
            return result

    try:
        database_deleted = bool(db_delete(normalized_id))
    except Exception as exc:
        if staged:
            try:
                os.replace(staged_path, raw_path)
                if not _remove_maintenance_journal(journal_path):
                    result.update(
                        status="cleanup_pending",
                        artifact="restored",
                        recovery_required=True,
                        manual_required=True,
                        journal_pending=True,
                        error=redact_text(str(exc))[:300],
                    )
                else:
                    result["artifact"] = "restored"
            except OSError as restore_exc:
                try:
                    _write_maintenance_journal(
                        journal_path,
                        {**payload, "phase": "rollback_failed"},
                    )
                except OSError:
                    pass
                result.update(
                    status="cleanup_pending",
                    artifact="staged",
                    recovery_required=True,
                    manual_required=True,
                    journal_pending=True,
                    error=redact_text(str(restore_exc))[:300],
                )
        else:
            result["artifact"] = "absent"
            result["error"] = redact_text(str(exc))[:300]
        result["database"] = "failed"
        return result

    result["database"] = "deleted" if database_deleted else "absent"
    if staged:
        try:
            _write_maintenance_journal(
                journal_path,
                {
                    "version": 1,
                    "kind": kind,
                    "asset_id": normalized_id,
                    "original": str(raw_path.resolve()),
                    "staged": str(staged_path.resolve()),
                    "phase": "db_deleted",
                },
            )
        except OSError as exc:
            result.update(
                status="cleanup_pending",
                artifact="staged",
                recovery_required=True,
                manual_required=True,
                journal_pending=True,
                error=redact_text(str(exc))[:300],
            )
            return result
        try:
            staged_path.unlink()
        except OSError as exc:
            result.update(
                status="cleanup_pending",
                artifact="staged",
                recovery_required=True,
                manual_required=True,
                journal_pending=True,
                error=redact_text(str(exc))[:300],
            )
            return result
        result["artifact"] = "deleted"
        result["status"] = "deleted"
        if not _remove_maintenance_journal(journal_path):
            result.update(
                status="cleanup_pending",
                recovery_required=True,
                manual_required=True,
                journal_pending=True,
            )
        return result

    result["artifact"] = "absent"
    result["status"] = "deleted" if database_deleted else "not_found"
    return result

def _bulk_delete_skipped_item(item_id: str, reason: str) -> dict[str, Any]:
    """Per-item entry for a confirmed id that was not deleted.

    Used by the phase-2 (confirm) handlers of the two-phase bulk-delete
    endpoints when an id no longer meets the deletion criterion.
    """
    return {"id": item_id, "status": "skipped", "reason": reason}

def _bulk_delete_failed_item(item_id: str, exc: Exception) -> dict[str, Any]:
    """Per-item entry for an unexpected error while handling one id."""
    return {
        "id": item_id,
        "status": "failed",
        "database": "not_attempted",
        "artifact": "not_attempted",
        "error": redact_text(str(exc))[:300],
    }

def _current_duplicate_member(
    load_members: Callable[[], list[dict[str, Any]]], item_id: str
) -> dict[str, Any] | None:
    """Return ``item_id``'s member entry from a fresh duplicate-group read.

    Used immediately before each confirmed delete. The confirm loop must not
    act on the dry-run snapshot: if the other members of a group disappear in
    between, the id may now be the last surviving entry, and deleting it would
    destroy the group's only copy. ``None`` means it is no longer a duplicate
    (or no longer exists).
    """
    for member in load_members():
        if str(member["id"]) == item_id:
            return member
    return None

def _current_backtest_store_mtime_ns() -> int:
    try:
        return int(BACKTEST_DB_PATH.stat().st_mtime_ns)
    except OSError:
        return 0

def _refresh_backtest_meta_cache() -> int:
    """Read the backtest list again, and the previews of the changed backtests.

    The database file is shared with the live daemon and the task store, so it
    changes all the time without any backtest having changed.
    """
    source_mtime_ns = _current_backtest_store_mtime_ns()
    # Read before the previews: a curve replaced in between is then read again
    # by the next refresh instead of being taken for the current one.
    revisions = load_backtest_equity_revisions()
    rows = list_backtest_metadata_rows()
    next_cache: dict[str, dict[str, Any]] = {}
    for row in rows:
        backtest_id = str(row.get("id") or "").strip()
        if not backtest_id:
            continue
        next_cache[backtest_id] = dict(row)
    sources = {
        backtest_id: (revisions[backtest_id], row)
        for backtest_id, row in next_cache.items()
        if backtest_id in revisions
    }
    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        unchanged = {
            backtest_id
            for backtest_id, source in sources.items()
            if _viewer_state._BACKTEST_EQUITY_PREVIEW_SOURCES.get(backtest_id) == source
            and (backtest_id, 50) in _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE
        }
        next_preview_cache = {
            key: values
            for key, values in _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.items()
            if key[0] in unchanged
        }
    changed_ids = [backtest_id for backtest_id in next_cache if backtest_id not in unchanged]
    preview_map = load_backtest_equity_preview_map(changed_ids, limit=50) if changed_ids else {}
    for backtest_id in changed_ids:
        next_preview_cache[(backtest_id, 50)] = list(preview_map.get(backtest_id, []))
    with _viewer_state._BACKTEST_META_CACHE_LOCK:
        _viewer_state._BACKTEST_META_CACHE.clear()
        _viewer_state._BACKTEST_META_CACHE.update(next_cache)
        _viewer_state._BACKTEST_META_CACHE_SOURCE_MTIME_NS = source_mtime_ns
    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.clear()
        _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.update(next_preview_cache)
        _viewer_state._BACKTEST_EQUITY_PREVIEW_SOURCES.clear()
        _viewer_state._BACKTEST_EQUITY_PREVIEW_SOURCES.update(sources)
    return len(next_cache)

def _ensure_backtest_meta_cache() -> None:
    source_mtime_ns = _current_backtest_store_mtime_ns()
    with _viewer_state._BACKTEST_META_CACHE_LOCK:
        if (
            _viewer_state._BACKTEST_META_CACHE
            and _viewer_state._BACKTEST_META_CACHE_SOURCE_MTIME_NS >= source_mtime_ns
        ):
            return
    _refresh_backtest_meta_cache()

def _import_artifact_row(result: BacktestResult | None) -> None:
    """Back-fill the SQLite row of a finished run whose child write failed.

    A runner child writes the artifact and the SQLite row in two steps; when
    its row write fails (most plausibly a locked database under contention
    with the viewer) the run still succeeded, and before the explicit
    back-fill the task's result link answered 404 and dropped out of the list
    until the viewer restarted. Reads stay read-only, so this lives on the
    write path only, and the store's import is a no-op once a row exists.

    A failure here is logged, never fatal: the run already succeeded, and the
    startup ``migrate_json_to_sqlite`` pass can still import the artifact.
    """
    if result is None:
        return
    try:
        backtest_store.import_artifact(result)
    except Exception as exc:
        backtest_id = str(getattr(result.meta, "id", "") or "")
        logger.warning(
            "Could not import backtest %s into SQLite: %s", backtest_id, exc, exc_info=True
        )


def _resolve_backtest_output_id(output_path: str) -> tuple[str, str]:
    """Map a 'saved to' path to (output_path, backtest_id) for a trades result file.

    A payload that is not an artifact file is refused, not passed through:
    ``("", "")`` makes the caller keep whatever it already tracked, while
    returning the payload would store a prose string as the run's output path.
    The suffix test is the whole gate — a decorated ``Saved to: <path>
    (note)`` fails it, so prose can never become a path. A path-shaped payload
    that names nothing is still passed through: the child may be mid-run, and
    the caller keeps its previous value rather than losing it.
    """
    if not output_path:
        return "", ""
    filename = Path(output_path).name
    if not filename.endswith(BACKTEST_TRADES_SUFFIX):
        return "", ""
    backtest_id = filename[: -len(BACKTEST_TRADES_SUFFIX)]
    if backtest_id:
        loaded_result = _load_result(backtest_id)
        if loaded_result is not None:
            meta_id = str(getattr(loaded_result.meta, "id", "") or "").strip()
            if meta_id:
                backtest_id = meta_id
            # The run wrote an artifact; if its own SQLite write failed, the
            # row is imported here instead of on a read.
            _import_artifact_row(loaded_result)
    return output_path, backtest_id

def _update_saved_backtest(
    output_path: str, prev_output_path: str, prev_backtest_id: str
) -> tuple[str, str]:
    """Merge a new 'saved to' path into the tracked output path / backtest id."""
    new_path, new_id = _resolve_backtest_output_id(output_path)
    return new_path or prev_output_path, new_id or prev_backtest_id

def _count_backtest_trades(backtest_id: str, latest_message: str) -> int:
    """Count trades of the finished backtest, falling back to the runner log line."""
    final_trade_count = 0
    if backtest_id:
        loaded_result = _load_result(backtest_id)
        if loaded_result is not None:
            final_trade_count = len(loaded_result.trades)
    if final_trade_count == 0 and isinstance(latest_message, str):
        match = re.search(r"result:\s*(\d+)\s+trades", latest_message.lower())
        if match:
            try:
                final_trade_count = int(match.group(1))
            except ValueError:
                final_trade_count = 0
    return final_trade_count

def _upsert_backtest_meta_cache(backtest_id: str) -> None:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return

    row = load_backtest_metadata_row(normalized_id)
    preview_values: list[float] = []
    if row is not None:
        preview_points = load_backtest_equity_preview_points(normalized_id, 50)
        for point in preview_points:
            try:
                preview_values.append(float(point.equity))
            except (TypeError, ValueError):
                continue

    with _viewer_state._BACKTEST_META_CACHE_LOCK:
        if row is None:
            _viewer_state._BACKTEST_META_CACHE.pop(normalized_id, None)
        else:
            _viewer_state._BACKTEST_META_CACHE[normalized_id] = dict(row)

    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        stale_keys = [
            key
            for key in _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE
            if key[0] == normalized_id
        ]
        for key in stale_keys:
            _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.pop(key, None)
        if row is not None:
            _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE[(normalized_id, 50)] = list(preview_values)

def _snapshot_backtest_meta_cache() -> list[dict[str, Any]]:
    _ensure_backtest_meta_cache()
    with _viewer_state._BACKTEST_META_CACHE_LOCK:
        return [dict(item) for item in _viewer_state._BACKTEST_META_CACHE.values()]

def _cached_backtest_equity_preview_only(backtest_id: str, *, limit: int = 50) -> list[float]:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return []

    try:
        normalized_limit = int(limit)
    except (TypeError, ValueError):
        normalized_limit = 50
    normalized_limit = max(1, min(normalized_limit, 200))

    cache_key = (normalized_id, normalized_limit)
    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        cached = _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.get(cache_key)
        if cached is not None:
            return list(cached)

        fallback_keys = [
            key
            for key in _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.keys()
            if key[0] == normalized_id
        ]
        if not fallback_keys:
            return []
        fallback_keys.sort(key=lambda key: key[1], reverse=True)
        return list(_viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.get(fallback_keys[0], []))

def _bulk_warm_backtest_equity_preview(backtest_ids: list[str], *, limit: int = 50) -> None:
    normalized_ids = [str(backtest_id or "").strip() for backtest_id in backtest_ids if str(backtest_id or "").strip()]
    if not normalized_ids:
        return

    try:
        normalized_limit = int(limit)
    except (TypeError, ValueError):
        normalized_limit = 50
    normalized_limit = max(1, min(normalized_limit, 200))

    missing_ids: list[str] = []
    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        for backtest_id in normalized_ids:
            cache_key = (backtest_id, normalized_limit)
            if cache_key not in _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE:
                missing_ids.append(backtest_id)
    if not missing_ids:
        return

    preview_map = load_backtest_equity_preview_map(missing_ids, limit=normalized_limit)
    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        for backtest_id in missing_ids:
            cache_key = (backtest_id, normalized_limit)
            values = preview_map.get(backtest_id, [])
            _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE[cache_key] = list(values)

def _normalize_win_rate(value: Any) -> float | None:
    if value is None:
        return None
    # _optional_float, not _safe_float: a NaN/inf/unparseable stored value is
    # unmeasured (None), not a measured 0% win rate.
    numeric = _optional_float(value)
    if numeric is None:
        return None
    if numeric > 1.0 and numeric <= 100.0:
        numeric = numeric / 100.0
    if numeric < 0.0:
        return 0.0
    if numeric > 1.0:
        return 1.0
    return numeric

def _task_config_payload(task: dict[str, Any]) -> dict[str, Any]:
    _ensure_task_runtime_metadata(task)
    progress = _json_safe(dict(task.get("progress_detail") or {}))
    payload: dict[str, Any] = {
        "kind": task.get("kind"),
        "source": task.get("source"),
        "category": task.get("category"),
        "provider": task.get("provider"),
        "model": task.get("model"),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
        "duration_seconds": task.get("duration_seconds"),
        "progress_history": _json_safe(_sanitize_progress_history(task.get("progress_history"))),
        "total_items": int(task.get("total_items", 0) or 0),
        "supports_control": bool(task.get("supports_control", False)),
        "control_mode": str(task.get("control_mode", "") or ""),
        "progress_percent": float(task.get("progress", 0.0) or 0.0),
        "progress_detail": progress,
        "error": _json_safe(task.get("error")),
        "result": _json_safe(task.get("result")),
        "restart_config": _json_safe(task.get("restart_config")),
        "task_spec": _json_safe(task.get("task_spec")),
        "recovery_rejected": _json_safe(task.get("recovery_rejected")),
        "recovery_mode": _json_safe(task.get("recovery_mode")),
    }
    if task.get("pid") is not None:
        payload["pid"] = task.get("pid")
    if task.get("downloader") is not None:
        payload["downloader"] = _json_safe(task.get("downloader"))
    for key in (
        "symbols",
        "timeframes",
        "start",
        "end",
        "offer_side",
        "price_type",
        "merge_tick",
        "merge_s1",
        "batch_size",
        "pause_ms",
        "query_timeout_seconds",
    ):
        if key in task and task.get(key) is not None:
            payload[key] = _json_safe(task.get(key))
    for key in _SINGLEFLIGHT_PERSISTED_KEYS:
        if key in task and task.get(key) is not None:
            payload[key] = _json_safe(task.get(key))
    return _strip_executable_command_fields(payload)

def _persist_task_snapshot(task_id: str, task: dict[str, Any]) -> None:
    try:
        _ensure_task_runtime_metadata(task)
        status = _task_status_or_manual(task.get("status"))
        task["status"] = status
        if status in FINAL_TASK_STATUSES and not task.get("finished_at"):
            task["finished_at"] = str(task.get("updated_at") or _now_iso())
        progress_detail = dict(task.get("progress_detail") or {})
        progress_message = str(progress_detail.get("current") or "")
        upsert_background_task_record(
            task_id=task_id,
            task_type=str(task.get("kind") or "unknown"),
            status=status,
            config_json=_task_config_payload(task),
            progress_message=progress_message,
            name=str(task.get("name") or ""),
            description=str(task.get("description") or ""),
            source=str(task.get("source") or ""),
            created_at=str(task.get("created_at") or ""),
            updated_at=str(task.get("updated_at") or ""),
        )
    except Exception as exc:
        logger.warning("Could not persist task %s: %s", task_id, exc)  # NOSONAR

def _decorate_task_from_record(task_id: str, task: dict[str, Any]) -> None:
    record = get_background_task_record(task_id)
    if record is None:
        return

    if not task.get("created_at"):
        task["created_at"] = record.get("created_at") or _now_iso()
    if not task.get("updated_at"):
        task["updated_at"] = record.get("updated_at") or task.get("created_at")

    if task.get("name") in (None, ""):
        task["name"] = record.get("name", "")
    if task.get("description") in (None, ""):
        task["description"] = record.get("description", "")
    if task.get("source") in (None, ""):
        task["source"] = record.get("source", "")
    if task.get("kind") in (None, ""):
        task["kind"] = record.get("type", "data")
    if task.get("status") in (None, ""):
        task["status"] = _task_status_or_manual(record.get("status"))
    else:
        task["status"] = _task_status_or_manual(task.get("status"))

    config_payload = dict(record.get("config_json") or {})
    task["category"] = _normalize_task_category(
        config_payload.get("category") or task.get("category"),
        task.get("kind"),
        task.get("source"),
    )
    task["started_at"] = str(
        config_payload.get("started_at") or task.get("started_at") or task.get("created_at") or _now_iso()
    )
    finished_at = str(config_payload.get("finished_at") or task.get("finished_at") or "").strip()
    if finished_at:
        task["finished_at"] = finished_at
    total_items = int(config_payload.get("total_items", task.get("total_items", 0)) or 0)
    task["total_items"] = total_items

    progress_detail = dict(config_payload.get("progress_detail") or {})
    progress_detail.setdefault("completed", 0)
    progress_detail.setdefault("failed", 0)
    progress_detail.setdefault("total", max(total_items, 0))
    progress_detail.setdefault(
        "percent",
        float(config_payload.get("progress_percent", _task_status_weight(task.get("status")))),
    )
    progress_detail.setdefault(
        "current",
        redact_text(str(record.get("progress_message") or "")),
    )
    if progress_detail.get("current"):
        progress_detail["current"] = redact_text(str(progress_detail["current"]))
    task["progress"] = float(progress_detail.get("percent", 0.0) or 0.0)
    task["progress_detail"] = progress_detail

    supports_control = bool(config_payload.get("supports_control", task.get("supports_control", True)))
    task["supports_control"] = supports_control
    task["control_mode"] = str(config_payload.get("control_mode", task.get("control_mode", "thread")) or "thread")
    task.setdefault("pause_event", threading.Event())
    task.setdefault("stop_event", threading.Event())
    task.setdefault("log_file", str(_task_log_path(task_id)))
    if config_payload.get("task_spec") is not None:
        task["task_spec"] = config_payload.get("task_spec")
    for key in ("recovery_rejected", "recovery_mode"):
        if config_payload.get(key) is not None:
            task[key] = config_payload[key]
    for key in _SINGLEFLIGHT_PERSISTED_KEYS:
        if key in config_payload and key not in task:
            task[key] = config_payload[key]
    record_history = _sanitize_progress_history(config_payload.get("progress_history"))
    if record_history:
        task["progress_history"] = record_history
    _ensure_task_runtime_metadata(task)

def _singleflight_reservation_is_stale(
    record: dict[str, Any], config_payload: dict[str, Any]
) -> bool:
    status = _task_status_or_manual(record.get("status"))
    if status not in ACTIVE_TASK_STATUSES or not config_payload.get("download_request_key"):
        return False
    if str(config_payload.get("singleflight_owner_boot_id") or "") != str(
        getattr(legacy_viewer, "SINGLEFLIGHT_BOOT_ID", "")
    ):
        return True
    try:
        return int(config_payload.get("owner_pid")) != os.getpid()
    except (TypeError, ValueError):
        return True

def _build_task_from_record(record: dict[str, Any]) -> dict[str, Any]:
    task_id = str(record.get("id") or "").strip()
    config_payload = dict(record.get("config_json") or {})
    total_items = int(config_payload.get("total_items", 0) or 0)
    raw_status = str(record.get("status") or "").strip().lower()
    stale_singleflight = _singleflight_reservation_is_stale(record, config_payload)
    if stale_singleflight:
        raw_status = "interrupted"
    status = _task_status_or_manual(raw_status)
    status_error = None
    if stale_singleflight:
        status_error = "Singleflight reservation invalidated by server restart"
        for key in _SINGLEFLIGHT_PERSISTED_KEYS:
            config_payload.pop(key, None)
    elif status == "manual_required" and raw_status != "manual_required":
        status_error = "Unknown persisted task status; manual review required"
    if status not in ACTIVE_TASK_STATUSES and config_payload.get("download_request_key"):
        for key in _SINGLEFLIGHT_PERSISTED_KEYS:
            config_payload.pop(key, None)
    progress_detail = dict(config_payload.get("progress_detail") or {})
    progress_detail.setdefault("completed", 0)
    progress_detail.setdefault("failed", 0)
    progress_detail.setdefault("total", max(total_items, 0))
    progress_detail.setdefault(
        "percent",
        float(config_payload.get("progress_percent", _task_status_weight(status))),
    )
    progress_detail.setdefault(
        "current",
        redact_text(str(record.get("progress_message") or "")),
    )
    raw_error = config_payload.get("error")
    task = {
        "id": task_id,
        "name": str(record.get("name") or ""),
        "description": str(record.get("description") or ""),
        "kind": str(record.get("type") or "data"),
        "source": str(record.get("source") or ""),
        "status": status,
        "log_file": str(_task_log_path(task_id)),
        "total_items": total_items,
        "progress": float(progress_detail.get("percent", 0.0) or 0.0),
        "progress_detail": progress_detail,
        "supports_control": bool(config_payload.get("supports_control", False)),
        "control_mode": str(config_payload.get("control_mode", "thread") or "thread"),
        "created_at": str(record.get("created_at") or _now_iso()),
        "updated_at": str(record.get("updated_at") or _now_iso()),
        "started_at": str(
            config_payload.get("started_at") or record.get("created_at") or _now_iso()
        ),
        "finished_at": str(config_payload.get("finished_at") or ""),
        "category": _normalize_task_category(
            config_payload.get("category"),
            record.get("type"),
            record.get("source"),
        ),
        "progress_history": _sanitize_progress_history(config_payload.get("progress_history")),
        "pause_event": threading.Event(),
        "stop_event": threading.Event(),
        "error": redact_text(str(raw_error)) if raw_error is not None else status_error,
        "result": config_payload.get("result"),
    }
    if config_payload.get("pid") is not None:
        task["pid"] = config_payload.get("pid")
    if config_payload.get("downloader") is not None:
        task["downloader"] = config_payload.get("downloader")
    for key in _SINGLEFLIGHT_PERSISTED_KEYS:
        if key in config_payload and key not in task:
            task[key] = config_payload[key]
    if config_payload.get("task_spec") is not None:
        task["task_spec"] = config_payload["task_spec"]
    for key in ("recovery_rejected", "recovery_mode"):
        if config_payload.get(key) is not None:
            task[key] = config_payload[key]
    for key in (
        "symbols",
        "timeframes",
        "start",
        "end",
        "offer_side",
        "price_type",
        "merge_tick",
        "merge_s1",
        "batch_size",
        "pause_ms",
        "query_timeout_seconds",
    ):
        if key in config_payload and config_payload.get(key) is not None:
            task[key] = config_payload[key]
    if status_error:
        task["recovery_mode"] = "manual"
        task["recovery_rejected"] = status_error
    _ensure_task_runtime_metadata(task)
    return task

def _apply_recovery_data_metadata(
    task_id: str,
    *,
    command: list[str],
    downloader: str | None = None,
    task_spec: dict[str, Any] | None = None,
    symbols: list[str] | None = None,
    timeframes: list[str] | None = None,
    start: str | None = None,
    end: str | None = None,
    offer_side: str | None = None,
    price_type: str | None = None,
    merge_tick: bool | None = None,
    merge_s1: bool | None = None,
    batch_size: int | None = None,
    pause_ms: int | None = None,
    query_timeout_seconds: int | None = None,
) -> None:
    task = _get_task(task_id)
    if task is None:
        logger.warning("Cannot apply recovery metadata for unknown task %s", task_id)
        return
    with DATA_TASKS_LOCK:
        task["command"] = [str(part) for part in command]
    payload_updates: dict[str, Any] = {}
    if task_spec is not None:
        payload_updates["task_spec"] = _json_safe(task_spec)
    if downloader is not None:
        payload_updates["downloader"] = downloader
    if symbols is not None:
        payload_updates["symbols"] = list(symbols)
    if timeframes is not None:
        payload_updates["timeframes"] = list(timeframes)
    if start is not None:
        payload_updates["start"] = start
    if end is not None:
        payload_updates["end"] = end
    if offer_side is not None:
        payload_updates["offer_side"] = offer_side
    if price_type is not None:
        payload_updates["price_type"] = price_type
    if merge_tick is not None:
        payload_updates["merge_tick"] = bool(merge_tick)
    if merge_s1 is not None:
        payload_updates["merge_s1"] = bool(merge_s1)
    if batch_size is not None:
        payload_updates["batch_size"] = int(batch_size)
    if pause_ms is not None:
        payload_updates["pause_ms"] = int(pause_ms)
    if query_timeout_seconds is not None:
        payload_updates["query_timeout_seconds"] = int(query_timeout_seconds)
    _update_task_fields(task_id, **payload_updates)

def _create_task_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
    task = _LEGACY_CREATE_TASK_RECORD(*args, **kwargs)
    _ensure_task_runtime_metadata(task)
    _append_task_progress_history(task, task.get("progress"))
    task_id = str(task.get("id") or "")
    if task_id:
        _persist_task_snapshot(task_id, task)
    return task

def _coalesced_cleanup_state_path() -> Path:
    return DATA_DIR / ".coalesced-cleanup-state.json"

def _load_coalesced_cleanup_state() -> dict[str, dict[str, Any]]:
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        try:
            payload = json.loads(_coalesced_cleanup_state_path().read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            return {}
        if not isinstance(payload, dict):
            return {}
        state: dict[str, dict[str, Any]] = {}
        for task_id, entry in payload.items():
            normalized = str(task_id or "").strip()
            if _TASK_ID_RE.fullmatch(normalized) is None or not isinstance(entry, dict):
                continue
            try:
                attempts = max(0, int(entry.get("attempts", 0)))
            except (TypeError, ValueError):
                attempts = 0
            state[normalized] = {
                "attempts": attempts,
                "exhausted": bool(entry.get("exhausted")),
            }
            if len(state) >= _viewer_state._COALESCED_CLEANUP_MAX_ENTRIES:
                break
        return state

def _write_coalesced_cleanup_state(state: dict[str, dict[str, Any]]) -> None:
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        path = _coalesced_cleanup_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomically(path, json.dumps(state, sort_keys=True))

def _update_coalesced_cleanup_state(
    task_id: str, *, attempts: int, exhausted: bool
) -> None:
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        state = _load_coalesced_cleanup_state()
        state[task_id] = {
            "attempts": max(0, int(attempts)),
            "exhausted": bool(exhausted),
        }
        while len(state) > _viewer_state._COALESCED_CLEANUP_MAX_ENTRIES:
            state.pop(next(iter(state)))
        _write_coalesced_cleanup_state(state)

def _clear_coalesced_cleanup_state(task_id: str) -> None:
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        state = _load_coalesced_cleanup_state()
        if task_id not in state:
            return
        state.pop(task_id, None)
        if state:
            _write_coalesced_cleanup_state(state)
            return
        try:
            _coalesced_cleanup_state_path().unlink(missing_ok=True)
        except OSError:
            pass

def _is_coalesced_cleanup_marker(record: dict[str, Any]) -> bool:
    config = dict(record.get("config_json") or {})
    return bool(config.get("coalesced_cleanup_pending"))

def _is_coalesced_cleanup_pending(record: dict[str, Any]) -> bool:
    status = _task_status_or_manual(record.get("status"))
    if status == "cleanup_exhausted":
        return False
    if status == "cleanup_pending" or _is_coalesced_cleanup_marker(record):
        return True
    if status not in {"queued", "starting", "running", "paused"}:
        return False
    task_id = str(record.get("id") or "").strip()
    state = _load_coalesced_cleanup_state().get(task_id, {})
    if state.get("exhausted"):
        return False
    return _coalesced_cleanup_attempts(task_id, record) > 0

def _is_coalesced_cleanup_exhausted(record: dict[str, Any]) -> bool:
    config = dict(record.get("config_json") or {})
    status = _task_status_or_manual(record.get("status"))
    if status == "cleanup_exhausted" or config.get("coalesced_cleanup_exhausted"):
        return True
    if status == "cleanup_pending":
        return False
    task_id = str(record.get("id") or "").strip()
    state = _load_coalesced_cleanup_state().get(task_id, {})
    return bool(state.get("exhausted"))

def _coalesced_cleanup_attempts(
    task_id: str, record: dict[str, Any] | None = None
) -> int:
    state = _load_coalesced_cleanup_state().get(task_id, {})
    try:
        persisted = int(state.get("attempts", 0))
    except (TypeError, ValueError):
        persisted = 0
    if record is None:
        try:
            record = get_background_task_record(task_id)
        except Exception:
            record = None
    config_attempts = 0
    if isinstance(record, dict):
        try:
            config_attempts = int(
                dict(record.get("config_json") or {}).get("coalesced_cleanup_attempts", 0)
            )
        except (TypeError, ValueError):
            config_attempts = 0
    return max(
        persisted,
        config_attempts,
        _viewer_state._COALESCED_CLEANUP_ATTEMPTS.get(task_id, 0),
    )

def _remember_coalesced_cleanup(task_id: str) -> tuple[str, ...]:
    evicted: list[str] = []
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        if task_id not in _viewer_state._COALESCED_CLEANUP_PENDING:
            _viewer_state._COALESCED_CLEANUP_PENDING.add(task_id)
            while task_id in _viewer_state._COALESCED_CLEANUP_ORDER:
                _viewer_state._COALESCED_CLEANUP_ORDER.remove(task_id)
            _viewer_state._COALESCED_CLEANUP_ORDER.append(task_id)
        while (
            len(_viewer_state._COALESCED_CLEANUP_ORDER)
            > _viewer_state._COALESCED_CLEANUP_MAX_ENTRIES
        ):
            oldest = _viewer_state._COALESCED_CLEANUP_ORDER.pop(0)
            _viewer_state._COALESCED_CLEANUP_PENDING.discard(oldest)
            _viewer_state._COALESCED_CLEANUP_ATTEMPTS.pop(oldest, None)
            evicted.append(oldest)
    return tuple(evicted)

def _forget_coalesced_cleanup(task_id: str) -> None:
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        _viewer_state._COALESCED_CLEANUP_PENDING.discard(task_id)
        _viewer_state._COALESCED_CLEANUP_ATTEMPTS.pop(task_id, None)
        _viewer_state._COALESCED_CLEANUP_EXHAUSTED.discard(task_id)
        try:
            _viewer_state._COALESCED_CLEANUP_ORDER.remove(task_id)
        except ValueError:
            pass

def _persist_coalesced_cleanup_state(
    task_id: str,
    *,
    attempts: int,
    exhausted: bool,
    fallback: dict[str, Any] | None = None,
) -> bool:
    try:
        _update_coalesced_cleanup_state(
            task_id, attempts=attempts, exhausted=exhausted
        )
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not persist local coalesced cleanup state: %s", exc)

    try:
        record = get_background_task_record(task_id) or {}
    except Exception:
        record = {}
    if not record and fallback is not None:
        record = dict(fallback)
    config = dict(record.get("config_json") or {})
    config.pop("coalesced_cleanup_pending", None)
    if exhausted:
        config["coalesced_cleanup_exhausted"] = True
    else:
        config["coalesced_cleanup_pending"] = True
        config["coalesced_cleanup_attempts"] = max(0, int(attempts))
    record_values: dict[str, Any] = {
        "task_id": task_id,
        "task_type": str(record.get("type") or "data"),
        "status": "cleanup_exhausted" if exhausted else "cleanup_pending",
        "config_json": config,
        "progress_message": (
            "Cleanup exhausted; manual removal required"
            if exhausted
            else "Pending cleanup of coalesced provisional task"
        ),
    }
    for key in ("name", "description", "source", "created_at"):
        if record.get(key):
            record_values[key] = str(record[key])
    try:
        upsert_background_task_record(**record_values)
    except Exception as exc:
        logger.warning("Could not persist coalesced cleanup marker: %s", exc)
        return False
    return True

def _remember_coalesced_cleanup_exhausted(task_id: str) -> None:
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        _viewer_state._COALESCED_CLEANUP_EXHAUSTED.add(task_id)
        while (
            len(_viewer_state._COALESCED_CLEANUP_EXHAUSTED)
            > _viewer_state._COALESCED_CLEANUP_MAX_ENTRIES
        ):
            _viewer_state._COALESCED_CLEANUP_EXHAUSTED.pop()

def _exhaust_coalesced_cleanup(task_id: str, attempts: int) -> None:
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        _forget_coalesced_cleanup(task_id)
    _remember_coalesced_cleanup_exhausted(task_id)
    _persist_coalesced_cleanup_state(task_id, attempts=attempts, exhausted=True)

def _retry_coalesced_cleanup(task_id: str) -> bool:
    try:
        delete_background_task_record(task_id)
    except Exception as exc:
        attempts = _coalesced_cleanup_attempts(task_id) + 1
        with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
            _viewer_state._COALESCED_CLEANUP_ATTEMPTS[task_id] = attempts
            _remember_coalesced_cleanup(task_id)
        if attempts >= _viewer_state._COALESCED_CLEANUP_MAX_ATTEMPTS:
            _exhaust_coalesced_cleanup(task_id, attempts)
        else:
            _persist_coalesced_cleanup_state(
                task_id, attempts=attempts, exhausted=False
            )
        logger.warning(  # NOSONAR
            "Could not retry provisional coalesced task cleanup %s: %s",
            task_id,
            exc,
        )
        return False
    with _viewer_state._COALESCED_CLEANUP_STATE_LOCK:
        _forget_coalesced_cleanup(task_id)
    try:
        _clear_coalesced_cleanup_state(task_id)
    except OSError:
        pass
    return True

def _get_task(task_id: str) -> dict[str, Any] | None:
    normalized = str(task_id or "").strip()
    if _TASK_ID_RE.fullmatch(normalized) is None:
        return None
    task_id = normalized
    with DATA_TASKS_LOCK:
        cleanup_pending = task_id in _viewer_state._COALESCED_CLEANUP_PENDING
        cleanup_exhausted = task_id in _viewer_state._COALESCED_CLEANUP_EXHAUSTED
        if cleanup_pending or cleanup_exhausted:
            DATA_TASKS.pop(task_id, None)
    if cleanup_exhausted:
        return None
    if cleanup_pending:
        _retry_coalesced_cleanup(task_id)
        return None

    task = _LEGACY_GET_TASK(task_id)
    if task is not None:
        record = get_background_task_record(task_id)
        if record is not None and _is_coalesced_cleanup_exhausted(record):
            with DATA_TASKS_LOCK:
                DATA_TASKS.pop(task_id, None)
            _forget_coalesced_cleanup(task_id)
            _remember_coalesced_cleanup_exhausted(task_id)
            return None
        if record is not None and _is_coalesced_cleanup_pending(record):
            with DATA_TASKS_LOCK:
                DATA_TASKS.pop(task_id, None)
            _retry_coalesced_cleanup(task_id)
            return None
        _decorate_task_from_record(task_id, task)
        return task

    record = get_background_task_record(task_id)
    if record is None:
        return None
    if _is_coalesced_cleanup_exhausted(record):
        _forget_coalesced_cleanup(task_id)
        _remember_coalesced_cleanup_exhausted(task_id)
        return None
    if _is_coalesced_cleanup_pending(record):
        _retry_coalesced_cleanup(task_id)
        return None
    hydrated = _build_task_from_record(record)
    with DATA_TASKS_LOCK:
        existing = DATA_TASKS.get(task_id)
        if existing is not None:
            _decorate_task_from_record(task_id, existing)
            return existing
        DATA_TASKS[task_id] = hydrated
        return hydrated

def _snapshot_task(task_id: str) -> dict[str, Any] | None:
    current = _get_task(task_id)
    return dict(current) if current is not None else None

def _evict_coalesced_cleanup_tasks() -> tuple[set[str], int]:
    with DATA_TASKS_LOCK:
        cleanup_ids = {
            task_id
            for task_id in _viewer_state._COALESCED_CLEANUP_PENDING
            if task_id not in _viewer_state._COALESCED_CLEANUP_EXHAUSTED
        }
        for task_id in set(_viewer_state._COALESCED_CLEANUP_PENDING):
            DATA_TASKS.pop(task_id, None)
        return cleanup_ids, len(DATA_TASKS)

def _hydrate_background_task_records(
    records: list[dict[str, Any]],
) -> tuple[set[str], int]:
    cleanup_ids: set[str] = {
        task_id
        for task_id in _viewer_state._COALESCED_CLEANUP_PENDING
        if task_id not in _viewer_state._COALESCED_CLEANUP_EXHAUSTED
    }
    exhausted_ids: set[str] = set()
    with DATA_TASKS_LOCK:
        for task_id in (
            set(_viewer_state._COALESCED_CLEANUP_PENDING)
            | _viewer_state._COALESCED_CLEANUP_EXHAUSTED
        ):
            DATA_TASKS.pop(task_id, None)
        for record in records:
            task_id = str(record.get("id") or "").strip()
            if not task_id or _TASK_ID_RE.fullmatch(task_id) is None:
                continue
            if _is_coalesced_cleanup_exhausted(record):
                DATA_TASKS.pop(task_id, None)
                exhausted_ids.add(task_id)
                continue
            if _is_coalesced_cleanup_pending(record):
                DATA_TASKS.pop(task_id, None)
                if (
                    _coalesced_cleanup_attempts(task_id, record)
                    >= _viewer_state._COALESCED_CLEANUP_MAX_ATTEMPTS
                ):
                    exhausted_ids.add(task_id)
                else:
                    _remember_coalesced_cleanup(task_id)
                    cleanup_ids.add(task_id)
                continue
            if task_id in cleanup_ids or task_id in DATA_TASKS:
                continue
            DATA_TASKS[task_id] = _build_task_from_record(record)
        terminal = sorted(
            (
                str(task.get("updated_at") or ""),
                task_id,
            )
            for task_id, task in DATA_TASKS.items()
            if _task_status_or_manual(task.get("status")) in FINAL_TASK_STATUSES
        )
        max_terminal_tasks = int(getattr(legacy_viewer, "MAX_TERMINAL_TASKS", 1024))
        excess = len(terminal) - max_terminal_tasks
        if excess > 0:
            for _, task_id in terminal[:excess]:
                DATA_TASKS.pop(task_id, None)
    for task_id in exhausted_ids:
        _exhaust_coalesced_cleanup(
            task_id,
            max(
                _viewer_state._COALESCED_CLEANUP_MAX_ATTEMPTS,
                _coalesced_cleanup_attempts(task_id),
            ),
        )
    return cleanup_ids, len(DATA_TASKS)

def _hydrate_task_cache_once(force: bool = False) -> int:
    with _viewer_state._TASK_CACHE_HYDRATION_LOCK:
        if _viewer_state._TASK_CACHE_HYDRATED and not force:
            cleanup_ids, size = _evict_coalesced_cleanup_tasks()
            for task_id in cleanup_ids:
                _retry_coalesced_cleanup(task_id)
            return size
        records = list_background_task_records()
        cleanup_ids, size = _hydrate_background_task_records(records)
        for task_id in cleanup_ids:
            _retry_coalesced_cleanup(task_id)
        _viewer_state._TASK_CACHE_HYDRATED = True
        return size

def _update_task_fields(task_id: str, **updates: Any) -> dict[str, Any] | None:
    task = _LEGACY_UPDATE_TASK_FIELDS(task_id, **updates)
    if task is not None:
        _ensure_task_runtime_metadata(task)
        if (
            _task_status_or_manual(task.get("status")) in FINAL_TASK_STATUSES
            and not task.get("finished_at")
        ):
            task["finished_at"] = str(task.get("updated_at") or _now_iso())
        if "progress" in updates:
            _append_task_progress_history(task, task.get("progress"))
        _persist_task_snapshot(task_id, task)
    return task

def _set_task_status(task_id: str, status: str) -> dict[str, Any] | None:
    task = _LEGACY_SET_TASK_STATUS(task_id, status)
    if task is not None:
        _ensure_task_runtime_metadata(task)
        if _task_status_or_manual(status) in FINAL_TASK_STATUSES and not task.get("finished_at"):
            task["finished_at"] = str(task.get("updated_at") or _now_iso())
        _append_task_progress_history(task, task.get("progress"))
        _persist_task_snapshot(task_id, task)
    return task

def _update_task_progress(
    task_id: str,
    *,
    percent: float | None = None,
    current: str | None = None,
    total: int | None = None,
) -> dict[str, Any] | None:
    task = _LEGACY_UPDATE_TASK_PROGRESS(
        task_id,
        percent=percent,
        current=current,
        total=total,
    )
    if task is not None:
        _ensure_task_runtime_metadata(task)
        _append_task_progress_history(task, task.get("progress"))
        _persist_task_snapshot(task_id, task)
    return task

def _mark_task_finished(
    task_id: str,
    *,
    status: str,
    returncode: int | None = None,
    error: str | None = None,
) -> dict[str, Any] | None:
    task = _LEGACY_MARK_TASK_FINISHED(
        task_id,
        status=status,
        returncode=returncode,
        error=error,
    )
    if task is not None:
        _ensure_task_runtime_metadata(task)
        task["finished_at"] = str(task.get("updated_at") or _now_iso())
        _append_task_progress_history(task, task.get("progress"))
        _persist_task_snapshot(task_id, task)
    return task

def _discard_coalesced_download_registration(task_id: str) -> None:
    with DATA_TASKS_LOCK:
        task = DATA_TASKS.pop(task_id, None)
    try:
        delete_background_task_record(task_id)
    except Exception as exc:
        attempts = 1
        persisted = _persist_coalesced_cleanup_state(
            task_id,
            attempts=attempts,
            exhausted=False,
            fallback={
                "id": task_id,
                "type": str((task or {}).get("kind") or "data"),
                "status": "cleanup_pending",
                "source": str((task or {}).get("source") or ""),
                "name": str((task or {}).get("name") or ""),
                "description": str((task or {}).get("description") or ""),
            },
        )
        if not persisted:
            _remember_coalesced_cleanup(task_id)
        logger.warning(
            "Could not remove provisional coalesced task %s; persisted cleanup marker: %s",
            task_id,
            exc,
        )

def _dukascopy_scope_identity(
    identity: dict[str, Any],
    dukascopy_pipeline: Any,
    dukascopy_scoped: bool,
) -> dict[str, Any]:
    """Single-flight scope fields, derived from ``SCOPED_FETCH_PARAMS`` (#488).

    Every field the pipeline's ``update_dataset`` honours must participate
    in the key, so the field set is read from ``SCOPED_FETCH_PARAMS`` — not
    hard-coded — and each value is normalised from the parameter's declared
    default (``bool`` flags coerce with ``bool()``, string/``None`` fields
    with ``str()``). ``timeframes`` is excluded: it is already a top-level
    genesis-normalized key. When the pipeline does not honour scoped
    fetching yet, every field collapses to its type-empty so differently
    scoped requests still share one key.
    """
    import inspect

    params = inspect.signature(dukascopy_pipeline.update_dataset).parameters
    scope: dict[str, Any] = {}
    for param_name in dukascopy_pipeline.SCOPED_FETCH_PARAMS:
        if param_name == "timeframes":
            continue
        default = params[param_name].default if param_name in params else None
        if not dukascopy_scoped:
            scope[param_name] = _dukascopy_scope_default(default)
            continue
        scope[param_name] = _dukascopy_scope_value(identity, param_name, default)
    return scope

def _dukascopy_scope_default(default: Any) -> Any:
    """Type-empty scope value used when scoped fetching is unsupported."""
    if isinstance(default, bool):
        return False
    if isinstance(default, str) or default is None:
        return ""
    return None

def _dukascopy_scope_value(identity: dict[str, Any], param_name: str, default: Any) -> Any:
    """Normalise one request field the way ``update_dataset`` declares it."""
    value = identity.get(param_name)
    if param_name == "price_type":
        value = value or identity.get("offer_side")
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, str) or default is None:
        return str(value or "")
    return value

def _dukascopy_request_identity(identity: dict[str, Any]) -> dict[str, Any]:
    """Single-flight identity fields for a dukascopy download request (#488).

    Symbols key on their canonical pipeline name so an alias request and a
    canonical request coalesce instead of running two pipeline updates on the
    same dataset; timeframes key on genesis spellings; ``end`` is clamped to
    the last complete UTC day exactly as ``_dukascopy_download_command`` does,
    or identical commands would get distinct keys and duplicate updates.
    """
    from data_tools.dukascopy import pipeline as dukascopy_pipeline
    from data_tools.dukascopy.convert import canonical_symbol

    symbols = [
        canonical_symbol(str(symbol)) or str(symbol).strip().upper()
        for symbol in identity.get("symbols", [])
    ]
    # ``supports_scoped_fetch`` is derived from ``update_dataset``'s
    # signature, so the collapse below tracks the implemented capability —
    # there is no flag to flip ahead of the implementation (#488).
    dukascopy_scoped = dukascopy_pipeline.supports_scoped_fetch()
    if dukascopy_scoped:
        # Genesis spellings (m1, h1, ...) are the canonical key form; a
        # caller bypassing _prepare_download_request could pass platform
        # spellings (1m, 1h) that would otherwise split the single-flight
        # key for the same dataset (#488).
        timeframes = list(
            dict.fromkeys(
                _normalize_dukascopy_genesis_timeframe(str(t))
                for t in identity.get("timeframes", [])
            )
        )
    else:
        timeframes = []
    end = identity.get("end") or None
    if end:
        end_day = _iso_date_or_none(end)
        last_complete = dukascopy_pipeline.last_complete_utc_day()
        if end_day is not None and end_day > last_complete:
            end = last_complete.isoformat()
    return {
        "symbols": symbols,
        "timeframes": timeframes,
        "end": end,
        "scope": _dukascopy_scope_identity(identity, dukascopy_pipeline, dukascopy_scoped),
    }

def _download_request_key_for_source(identity: dict[str, Any]) -> str:
    source = _normalize_download_source(identity.get("source"))
    if source == "dukascopy":
        dukascopy_identity = _dukascopy_request_identity(identity)
        symbols = dukascopy_identity["symbols"]
        timeframes = dukascopy_identity["timeframes"]
        end = dukascopy_identity["end"]
        scope = dukascopy_identity["scope"]
    else:
        symbols = [
            str(symbol).strip().upper() for symbol in identity.get("symbols", [])
        ]
        timeframes = identity.get("timeframes", [])
        end = identity.get("end") or None
        scope = {}
    request_identity = {
        "source": source,
        "symbols": symbols,
        "timeframes": timeframes,
        "start": identity.get("start") or None,
        "end": end,
        # ``scope`` carries exactly the fields in
        # ``dukascopy_pipeline.SCOPED_FETCH_PARAMS`` (derived, not
        # hard-coded) when the pipeline honours them; pacing and
        # validation-only options always collapse because ``update_dataset``
        # manages its own pacing (#488).
        "scope": scope,
        "batch_size": 0,
        "pause_ms": 0,
        "options": {},
    }
    if source == "dolthub":
        # Invariant (#157): a DoltHub download is always the full dataset -
        # `_generic_download_command` runs `dolthub_manager update`, which
        # takes no symbol/timeframe/date arguments - so every request shares
        # one single-flight key and scoping fields are deliberately dropped.
        # If dolthub_manager ever gains scoped updates, this collapse becomes
        # a bug: a differently scoped request would merge into the running one.
        request_identity.update(symbols=[], timeframes=[], start=None, end=None)
    return legacy_viewer._download_request_key(request_identity)

def _command_argument(cmd: list[str], flag: str) -> str:
    try:
        return str(cmd[cmd.index(flag) + 1])
    except (ValueError, IndexError):
        return ""

def _download_command_timeframes(cmd: list[str]) -> list[str]:
    return [
        _normalize_dukascopy_genesis_timeframe(timeframe)
        for timeframe in _parse_timeframe_list(_command_argument(cmd, "--timeframes"))
    ]

def _start_singleflight_download(
    task_id: str,
    request_key: str,
    starter: Callable[..., dict[str, Any]],
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        result = legacy_viewer._start_singleflight_download(
            task_id, request_key, starter, *args, **kwargs
        )
    except Exception:
        with DATA_TASKS_LOCK:
            registration_exists = task_id in DATA_TASKS
        if not registration_exists:
            _discard_coalesced_download_registration(task_id)
        raise
    if result.get("coalesced"):
        _discard_coalesced_download_registration(task_id)
    return result

def _start_data_task(
    task_id: str,
    cmd: list[str],
    **kwargs: Any,
) -> dict[str, Any]:
    source = str(kwargs.get("source") or "system")
    if source not in {"yfinance", "huggingface", "alpaca", "dolthub"}:
        return _LEGACY_START_DATA_TASK(task_id, cmd, **kwargs)
    request_key = _download_request_key_for_source(
        {
            "source": source,
            "symbols": _command_argument(cmd, "--symbols").split(","),
            "timeframes": _download_command_timeframes(cmd),
            "start": _command_argument(cmd, "--start"),
            "end": _command_argument(cmd, "--end"),
        }
    )
    return _start_singleflight_download(
        task_id,
        request_key,
        _LEGACY_START_DATA_TASK,
        cmd,
        **kwargs,
    )

def _serialize_task(
    task_id: str,
    task: dict[str, Any],
    *,
    include_log: bool = False,
    max_log_bytes: int = 2048,
) -> dict[str, Any]:
    _ensure_task_runtime_metadata(task)
    payload = _LEGACY_SERIALIZE_TASK(
        task_id,
        task,
        include_log=include_log,
        max_log_bytes=max_log_bytes,
    )
    status = _task_status_or_manual(payload.get("status") or task.get("status"))
    elapsed_seconds = _task_elapsed_seconds(task, status)
    eta_seconds = _task_eta_seconds(task, status, elapsed_seconds)
    progress_payload = dict(payload.get("progress") or {})
    progress_percent = _safe_float(progress_payload.get("percent"), _safe_float(task.get("progress"), 0.0))
    progress_message = str(progress_payload.get("current") or "")
    completed_at = str(task.get("finished_at") or "")
    if not completed_at and status in FINAL_TASK_STATUSES:
        completed_at = str(task.get("updated_at") or "")
    error_message = task.get("error")
    if error_message in (None, ""):
        error_message = None
    elif not isinstance(error_message, str):
        error_message = str(error_message)
    if error_message is not None:
        error_message = redact_text(error_message)
    payload["can_restart"] = status in {"interrupted", "failed"}
    payload["category"] = _normalize_task_category(
        task.get("category"),
        task.get("kind"),
        task.get("source"),
    )
    payload["started_at"] = str(task.get("started_at") or task.get("created_at") or "")
    payload["finished_at"] = str(task.get("finished_at") or "")
    payload["completed_at"] = completed_at
    payload["elapsed_seconds"] = elapsed_seconds
    payload["eta_seconds"] = eta_seconds
    payload["duration_seconds"] = _safe_float(task.get("duration_seconds"), elapsed_seconds or 0.0) if status in FINAL_TASK_STATUSES else task.get("duration_seconds")
    payload["progress_percent"] = max(0.0, min(100.0, round(progress_percent, 2)))
    payload["progress_message"] = progress_message
    payload["error"] = error_message
    payload["error_message"] = error_message
    payload["provider"] = task.get("provider")
    payload["model"] = task.get("model")
    safe_payload = redact_value(payload)
    return safe_payload if isinstance(safe_payload, dict) else {}

def _redact_ws_message(message: Any) -> dict[str, Any]:
    safe_message = redact_value(message)
    if isinstance(safe_message, dict):
        return safe_message
    return {"type": "error", "error": "Live stream unavailable"}

async def _queue_live_ws_message(
    queue: asyncio.Queue[dict[str, Any]],
    message: dict[str, Any],
) -> None:
    if queue.full():
        with suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    await queue.put(_redact_ws_message(message))

def _live_ws_error_detail(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, str):
            return redact_text(detail)
        try:
            return redact_text(
                json.dumps(redact_value(detail), ensure_ascii=False, default=str)
            )
        except Exception:
            return "Live stream unavailable"
    return "Live stream unavailable"

def _discover_live_accounts_payload() -> list[dict[str, Any]]:
    discovered = _run_coroutine_sync(discover_configured_accounts)
    payload: list[dict[str, Any]] = []
    for account in discovered:
        if isinstance(account, dict):
            account_id = str(account.get("id") or "").strip()
            if not account_id:
                continue
            normalized_login = (
                str(account.get("broker_login") or account.get("login")).strip()
                if account.get("broker_login") or account.get("login")
                else None
            )
            normalized_ctid = (
                str(account.get("ctid")).strip() if account.get("ctid") else None
            )
            # Only a real boolean counts as the source asserting demo-ness. A
            # missing or non-boolean value is reported to the client as
            # unasserted rather than invented into a False.
            raw_is_demo = account.get("is_demo")
            is_demo = raw_is_demo if isinstance(raw_is_demo, bool) else None
            payload.append(
                {
                    "id": account_id,
                    "name": str(account.get("name") or account_id),
                    "broker": str(account.get("broker") or "unknown"),
                    "balance": _safe_float(account.get("balance"), 0.0),
                    "is_demo": bool(is_demo),
                    "is_demo_asserted": is_demo is not None,
                    "broker_login": normalized_login,
                    "login": normalized_login,
                    "ctid": normalized_ctid,
                }
            )
            continue
        normalized_login = (
            str(account.broker_login).strip() if getattr(account, "broker_login", None) else None
        )
        normalized_ctid = (
            str(account.ctid).strip() if getattr(account, "ctid", None) else None
        )
        is_demo = bool(account.is_demo)
        payload.append(
            {
                "id": account.id,
                "name": account.name,
                "broker": account.broker,
                "balance": float(account.balance),
                "is_demo": is_demo,
                # A LiveAccount always carries a real boolean, so the source did
                # assert the flag. Spelled out so the persistence path below has
                # one rule to read instead of inferring it per branch.
                "is_demo_asserted": True,
                "broker_login": normalized_login,
                "login": normalized_login,
                "ctid": normalized_ctid,
            }
        )
    return payload

def _cached_live_accounts_payload(*, force_refresh: bool = False) -> list[dict[str, Any]]:
    now = time.monotonic()
    provider_marker = id(discover_configured_accounts)
    with _viewer_state._LIVE_ACCOUNTS_CACHE_LOCK:
        if (
            not force_refresh
            and now < float(_viewer_state._LIVE_ACCOUNTS_CACHE.get("expires_at", 0.0))
            and _viewer_state._LIVE_ACCOUNTS_CACHE.get("provider_marker") == provider_marker
        ):
            cached = _viewer_state._LIVE_ACCOUNTS_CACHE.get("payload", [])
            if isinstance(cached, list):
                return [dict(item) for item in cached if isinstance(item, dict)]

    payload = _discover_live_accounts_payload()
    with _viewer_state._LIVE_ACCOUNTS_CACHE_LOCK:
        _viewer_state._LIVE_ACCOUNTS_CACHE["payload"] = [dict(item) for item in payload]
        _viewer_state._LIVE_ACCOUNTS_CACHE["expires_at"] = (
            time.monotonic() + _viewer_state._LIVE_ACCOUNTS_CACHE_TTL_SECONDS
        )
        _viewer_state._LIVE_ACCOUNTS_CACHE["provider_marker"] = provider_marker
        return [dict(item) for item in payload]

def _list_strategies_payload() -> list[dict[str, Any]]:
    entries = _safe_strategy_entries()
    if not entries:
        return []

    stats_by_slug = _strategy_list_stats_from_backtests(entries)
    payload: list[dict[str, Any]] = []
    for entry in entries:
        strategy_stats = stats_by_slug.get(
            entry.slug,
            {"backtest_count": 0, "best_sharpe": None},
        )
        payload.append(
            _strategy_list_payload(
                entry,
                backtest_count=max(int(strategy_stats.get("backtest_count", 0) or 0), 0),
                best_sharpe=(
                    float(strategy_stats["best_sharpe"])
                    if strategy_stats.get("best_sharpe") is not None
                    else None
                ),
                equity_preview=(
                    list(strategy_stats.get("equity_preview", []))
                    if isinstance(strategy_stats.get("equity_preview"), list)
                    else []
                ),
            )
        )

    return payload

def _cached_strategies_payload(*, force_refresh: bool = False) -> list[dict[str, Any]]:
    now = time.monotonic()
    with _viewer_state._STRATEGIES_CACHE_LOCK:
        if not force_refresh and now < float(
            _viewer_state._STRATEGIES_CACHE.get("expires_at", 0.0)
        ):
            cached = _viewer_state._STRATEGIES_CACHE.get("payload", [])
            if isinstance(cached, list):
                return [dict(item) for item in cached if isinstance(item, dict)]

    payload = _list_strategies_payload()
    with _viewer_state._STRATEGIES_CACHE_LOCK:
        _viewer_state._STRATEGIES_CACHE["payload"] = [dict(item) for item in payload]
        _viewer_state._STRATEGIES_CACHE["expires_at"] = (
            time.monotonic() + _viewer_state._STRATEGIES_CACHE_TTL_SECONDS
        )
        return [dict(item) for item in payload]

def _deployment_ids_for_account(
    account_id: str, deployments: list[LiveDeploymentConfig]
) -> list[str]:
    ids = {account_id}
    for deployment in deployments:
        ids.add(str(deployment.id))
        strategy_name = str(deployment.strategy_name or "").strip()
        if strategy_name:
            ids.add(strategy_name)
    return sorted(ids)

def _signal_status_from_row(row: dict[str, Any]) -> str:
    if row.get("execution_id"):
        return "Filled"
    metadata = row.get("signal_metadata")
    signal_metadata = metadata if isinstance(metadata, dict) else {}
    source = str(row.get("source") or signal_metadata.get("source") or "internal").lower()
    wait_enabled = bool(
        signal_metadata.get("wait_for_candle_close")
        or signal_metadata.get("wait_candle_close")
    )
    if source.startswith("discord") and wait_enabled:
        return "Waiting"
    return "Pending"

def _waiting_countdown(signal_metadata: dict[str, Any], signal_time_unix: float) -> int | None:
    if not (
        signal_metadata.get("wait_for_candle_close")
        or signal_metadata.get("wait_candle_close")
    ):
        return None
    timeframe = normalize_timeframe(str(signal_metadata.get("timeframe") or "")) or ""
    matched = re.match(r"^(\d+)([smhdw])$", timeframe)
    if not matched:
        return None
    count = int(matched.group(1))
    unit = matched.group(2)
    unit_seconds = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 7 * 86400,
    }
    timeframe_seconds = count * unit_seconds.get(unit, 0)
    if timeframe_seconds <= 0:
        return None
    now = time.time()
    signal_reference = signal_time_unix if signal_time_unix > 0 else now
    close_unix = ((int(signal_reference) // timeframe_seconds) + 1) * timeframe_seconds
    remaining = int(max(0, math.ceil(close_unix - now)))
    return remaining

def _ensure_equity_curve(result: BacktestResult, initial_capital: float) -> list[EquityPoint]:
    if result.equity_curve:
        return result.equity_curve

    start_raw = result.meta.backtest_start or result.meta.created_at
    end_raw = result.meta.backtest_end or result.meta.created_at or start_raw
    if not start_raw:
        return []

    start_ts = pd.to_datetime(start_raw, utc=True, errors="coerce")
    end_ts = pd.to_datetime(end_raw, utc=True, errors="coerce")
    if pd.isna(start_ts):
        return []
    if pd.isna(end_ts):
        end_ts = start_ts

    stats = result.stats or {}
    if "net_profit" in stats:
        ending_equity = initial_capital + _safe_float(stats.get("net_profit"), 0.0)
    else:
        total_return = _safe_float(stats.get("total_return"), 0.0)
        ending_equity = initial_capital * (1.0 + total_return)
    if not math.isfinite(ending_equity):
        ending_equity = initial_capital

    start_iso = pd.Timestamp(start_ts).isoformat()
    end_iso = pd.Timestamp(end_ts).isoformat()
    start_value = round(float(initial_capital), 2)
    end_value = round(float(ending_equity), 2)

    points = [EquityPoint(time=start_iso, equity=start_value)]
    if end_iso != start_iso or end_value != start_value:
        points.append(EquityPoint(time=end_iso, equity=end_value))
    return points

def _safe_strategy_entries() -> list[StrategyEntry]:
    entries: list[StrategyEntry] = []
    if not STRATEGIES_DIR.exists():
        return entries

    for path in iter_strategy_files(STRATEGIES_DIR):
        try:
            meta = load_strategy_meta(path, STRATEGIES_DIR)
        except Exception as exc:
            logger.warning("Skipping strategy %s due to import error: %s", path, exc)
            continue

        if not meta:
            continue

        entries.append(
            StrategyEntry(
                slug=strategy_slug_for_path(path, STRATEGIES_DIR),
                file_path=path,
                relative_file=strategy_relative_file(path, STRATEGIES_DIR),
                directory=path.parent,
                documentation_path=strategy_documentation_path(path, STRATEGIES_DIR),
                meta=meta,
            )
        )

    return sorted(entries, key=lambda entry: entry.slug)

def _safe_strategy_entry(identifier: str) -> StrategyEntry | None:
    normalized = str(identifier or "").strip()
    if not normalized:
        return None
    for entry in _safe_strategy_entries():
        if matches_strategy_identifier(entry, normalized):
            return entry
    return None

def _normalize_strategy_key(value: Any) -> str:
    return str(value or "").strip().lower().replace("_", " ").replace("-", " ")

def _normalize_symbol_key(value: Any) -> str:
    return str(value or "").strip().upper()

def _normalize_timeframe_key(value: Any) -> str:
    return normalize_timeframe(str(value or "").strip() or "1h")

def _component_trade_time(trade: dict[str, Any]) -> str:
    for key in ("exit_time_iso", "entry_time_iso"):
        value = str(trade.get(key) or "").strip()
        if value:
            return value
    raw_exit = trade.get("exit_time")
    raw_entry = trade.get("entry_time")
    for value in (raw_exit, raw_entry):
        if value is None:
            continue
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
            except (TypeError, ValueError, OSError):
                continue
        parsed = pd.to_datetime(value, utc=True, errors="coerce")
        if not pd.isna(parsed):
            return pd.Timestamp(parsed).isoformat()
    return ""

def _trade_numeric_value(trade: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = trade.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(parsed):
            return parsed
    return None

def _normalize_portfolio_trade_side_direction(trade: dict[str, Any]) -> tuple[str, str]:
    raw = str(
        trade.get("side")
        or trade.get("direction")
        or trade.get("action")
        or ""
    ).strip().upper()
    if not raw:
        return "BUY", "LONG"
    if raw in {"BUY", "LONG", "B", "+1"} or "BUY" in raw:
        return "BUY", "LONG"
    if raw in {"SELL", "SHORT", "S", "-1"} or "SELL" in raw:
        return "SELL", "SHORT"
    if "LONG" in raw:
        return "BUY", "LONG"
    if "SHORT" in raw:
        return "SELL", "SHORT"
    return "BUY", "LONG"

def _normalize_portfolio_trade_fields(raw_trade: dict[str, Any]) -> dict[str, Any]:
    trade = dict(raw_trade)

    side, direction = _normalize_portfolio_trade_side_direction(trade)
    trade["side"] = side
    trade["direction"] = direction

    entry_price = _trade_numeric_value(trade, "entry_price", "entry", "open_price", "price")
    if entry_price is not None:
        trade["entry_price"] = entry_price

    exits = trade.get("exits")
    if not isinstance(exits, list):
        exits = []

    exit_price = _trade_numeric_value(trade, "exit_price", "close_price")
    if exit_price is None:
        for exit_row in reversed(exits):
            if not isinstance(exit_row, dict):
                continue
            exit_price = _trade_numeric_value(exit_row, "price", "exit_price")
            if exit_price is not None:
                break
    if exit_price is not None:
        trade["exit_price"] = exit_price

    quantity = _trade_numeric_value(
        trade,
        "quantity",
        "qty",
        "filled_qty",
        "filled_quantity",
        "order_qty",
    )
    if quantity is None:
        for exit_row in exits:
            if not isinstance(exit_row, dict):
                continue
            quantity = _trade_numeric_value(exit_row, "quantity", "qty", "filled_qty")
            if quantity is not None:
                break
    if quantity is not None:
        trade["quantity"] = quantity

    position_size = _trade_numeric_value(
        trade,
        "position_size",
        "size",
        "quantity",
        "qty",
        "filled_qty",
        "filled_quantity",
    )
    if position_size is not None:
        trade["position_size"] = position_size

    size = _trade_numeric_value(
        trade,
        "size",
        "position_size",
        "quantity",
        "qty",
        "filled_qty",
        "filled_quantity",
    )
    trade["size"] = _safe_float(size, _safe_float(quantity, 0.0))

    gross_pnl = _trade_numeric_value(trade, "gross_pnl", "pnl", "realized_pnl", "profit")
    net_pnl = _trade_numeric_value(trade, "net_pnl", "net_profit")
    fees = _trade_numeric_value(trade, "fees", "commission")
    if net_pnl is None and gross_pnl is not None:
        net_pnl = gross_pnl - (fees or 0.0)
    if net_pnl is not None:
        trade["net_pnl"] = net_pnl
        trade["pnl"] = net_pnl
    if gross_pnl is not None:
        trade["gross_pnl"] = gross_pnl
    if fees is not None:
        trade["fees"] = fees
    pnl_pct = _trade_numeric_value(trade, "pnl_pct", "profit_pct", "return_pct")
    if pnl_pct is not None:
        trade["pnl_pct"] = pnl_pct

    for iso_key, raw_key in (("entry_time_iso", "entry_time"), ("exit_time_iso", "exit_time")):
        existing = str(trade.get(iso_key) or "").strip()
        if existing:
            continue
        raw_value = trade.get(raw_key)
        if raw_value is None:
            continue
        parsed = pd.to_datetime(raw_value, utc=True, errors="coerce")
        if pd.isna(parsed):
            continue
        trade[iso_key] = pd.Timestamp(parsed).isoformat()

    trade["time"] = _component_trade_time(trade)
    trade["date"] = str(trade.get("time") or "").split("T", 1)[0]
    trade["duration"] = _trade_duration_text(trade)
    return trade

def _normalized_iso_timestamp(value: Any) -> str:
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(parsed):
        return ""
    return pd.Timestamp(parsed).isoformat()

def _portfolio_backtest_trade_lookup(backtest_id: str) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    normalized_backtest_id = str(backtest_id or "").strip()
    if not normalized_backtest_id:
        return {}

    result = _load_result(normalized_backtest_id)
    if result is None:
        return {}

    lookup: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for trade in result.trades:
        payload = legacy_viewer._trade_to_viewer(trade)
        symbol = _normalize_symbol_key(payload.get("symbol") or trade.symbol)
        direction = str(payload.get("direction") or trade.direction or "").strip().upper() or "LONG"
        trade_time_iso = (
            str(payload.get("exit_time_iso") or "").strip()
            or str(payload.get("entry_time_iso") or "").strip()
        )
        normalized_time = _normalized_iso_timestamp(trade_time_iso)
        if not symbol or not normalized_time:
            continue
        key = (symbol, direction, normalized_time)
        lookup.setdefault(key, []).append(payload)
    return lookup

def _enrich_portfolio_trade_from_backtest(
    trade: dict[str, Any],
    *,
    backtest_id: str,
    lookup_cache: dict[str, dict[tuple[str, str, str], list[dict[str, Any]]]],
) -> dict[str, Any]:
    normalized_backtest_id = str(backtest_id or "").strip()
    if not normalized_backtest_id:
        return trade

    lookup = lookup_cache.get(normalized_backtest_id)
    if lookup is None:
        lookup = _portfolio_backtest_trade_lookup(normalized_backtest_id)
        lookup_cache[normalized_backtest_id] = lookup
    if not lookup:
        return trade

    symbol = _normalize_symbol_key(trade.get("symbol"))
    direction = str(trade.get("direction") or "").strip().upper() or "LONG"
    trade_time = _normalized_iso_timestamp(
        trade.get("time") or trade.get("exit_time_iso") or trade.get("entry_time_iso")
    )
    if not symbol or not trade_time:
        return trade

    candidate_keys = [
        (symbol, direction, trade_time),
        (symbol, "LONG", trade_time),
        (symbol, "SHORT", trade_time),
    ]

    candidates: list[dict[str, Any]] = []
    selected_key: tuple[str, str, str] | None = None
    for key in candidate_keys:
        entries = lookup.get(key)
        if entries:
            candidates = entries
            selected_key = key
            break
    if not candidates or selected_key is None:
        return trade

    selected_index = 0
    pnl_value = _trade_numeric_value(trade, "pnl")
    if pnl_value is not None and len(candidates) > 1:
        selected_index = min(
            range(len(candidates)),
            key=lambda idx: abs(_safe_float(candidates[idx].get("pnl"), 0.0) - pnl_value),
        )
    candidate = candidates.pop(selected_index)
    if not candidates:
        lookup.pop(selected_key, None)

    if _trade_numeric_value(trade, "entry_price", "entry") is None:
        candidate_entry = _trade_numeric_value(candidate, "entry_price")
        if candidate_entry is not None:
            trade["entry_price"] = candidate_entry
    if _trade_numeric_value(trade, "exit_price", "close_price") is None:
        candidate_exit = _trade_numeric_value(candidate, "exit_price")
        if candidate_exit is not None:
            trade["exit_price"] = candidate_exit
    if _trade_numeric_value(trade, "quantity", "qty", "filled_qty") is None:
        candidate_qty = _trade_numeric_value(candidate, "quantity")
        if candidate_qty is not None:
            trade["quantity"] = candidate_qty
    if _trade_numeric_value(trade, "position_size", "size") is None:
        candidate_size = _trade_numeric_value(candidate, "position_size", "quantity")
        if candidate_size is not None:
            trade["position_size"] = candidate_size
    if _trade_numeric_value(trade, "pnl_pct", "profit_pct", "return_pct") is None:
        candidate_pnl_pct = _trade_numeric_value(candidate, "pnl_pct")
        if candidate_pnl_pct is not None:
            trade["pnl_pct"] = candidate_pnl_pct

    if not str(trade.get("entry_time_iso") or "").strip():
        trade["entry_time_iso"] = str(candidate.get("entry_time_iso") or "")
    if not str(trade.get("exit_time_iso") or "").strip():
        trade["exit_time_iso"] = str(candidate.get("exit_time_iso") or "")
    if not isinstance(trade.get("exits"), list):
        exits = candidate.get("exits")
        if isinstance(exits, list):
            trade["exits"] = [dict(item) for item in exits if isinstance(item, dict)]
    if not str(trade.get("exit_reason") or "").strip():
        trade["exit_reason"] = str(candidate.get("exit_reason") or "")
    if not str(trade.get("side") or "").strip():
        trade["side"] = "SELL" if direction == "SHORT" else "BUY"

    return trade

def _component_group_key(item: dict[str, Any], group_by: str) -> str:
    if group_by == "strategy":
        return str(item.get("strategy_name") or "unknown")
    if group_by == "symbol":
        return str(item.get("symbol") or "unknown").upper()
    if group_by == "timeframe":
        return _normalize_timeframe_key(item.get("timeframe"))
    return str(item.get("component_id") or "")

def _compute_portfolio_contributions(
    *,
    portfolio: dict[str, Any],
    group_by: str = "component",
) -> list[dict[str, Any]]:
    components = portfolio.get("components", [])
    if not isinstance(components, list):
        components = []
    trades = portfolio.get("trades", [])
    if not isinstance(trades, list):
        trades = []

    normalized_group = str(group_by or "component").strip().lower()
    if normalized_group not in {"component", "strategy", "symbol", "timeframe"}:
        normalized_group = "component"

    grouped: dict[str, dict[str, Any]] = {}
    total_return = _safe_float((portfolio.get("combined_stats") or {}).get("total_return"), 0.0)
    total_drawdown = abs(_safe_float((portfolio.get("combined_stats") or {}).get("max_drawdown"), 0.0))

    component_metrics = _collect_component_contribution_metrics(components)

    grouped = _accumulate_portfolio_buckets(
        components=components,
        component_metrics=component_metrics,
        grouped=grouped,
        normalized_group=normalized_group,
    )

    component_ids_by_group = {
        key: {str(component_id) for component_id in value.get("component_ids", [])}
        for key, value in grouped.items()
    }

    _accumulate_trade_pnls(
        trades=trades,
        component_ids_by_group=component_ids_by_group,
        grouped=grouped,
    )

    total_pnl = _safe_float((portfolio.get("combined_stats") or {}).get("net_profit"), 0.0)
    contributions = [
        _portfolio_contribution_payload(
            grouped[key],
            group=normalized_group,
            total_return=total_return,
            total_drawdown=total_drawdown,
            total_pnl=total_pnl,
        )
        for key in sorted(grouped.keys())
    ]
    return contributions

def _empty_contribution_metrics() -> dict[str, float | None]:
    # None, not 0/1: a component with no linked stats has *unmeasured* metrics,
    # and the fold must skip them rather than average a fabricated zero in.
    return {
        "sharpe_ratio": None,
        "psr": None,
        "p_value": None,
        "max_drawdown": None,
        "win_rate": None,
        "cagr": None,
        "total_return": None,
    }

def _collect_component_contribution_metrics(
    components: list[dict[str, Any]],
) -> dict[str, dict[str, float | None]]:
    """Load per-component stats from the linked backtest results."""
    component_metrics: dict[str, dict[str, float | None]] = {}
    for component in components:
        component_id = str(component.get("component_id") or "").strip()
        if not component_id:
            continue
        raw_win_rate = _normalize_win_rate(component.get("win_rate"))
        metrics = _empty_contribution_metrics()
        metrics["win_rate"] = raw_win_rate
        backtest_id = str(component.get("backtest_id") or "").strip()
        if backtest_id:
            result = _load_result(backtest_id)
            if result is not None:
                try:
                    raw = legacy_viewer._canonical_stats_from_result(result)
                    if "max_drawdown_pct" in raw:
                        drawdown_value = _optional_float(
                            resolve_defined_stat(raw, "max_drawdown_pct", None)
                        )
                    else:
                        drawdown_value = _optional_float(raw.get("max_drawdown"))
                    metrics = {
                        # resolve_defined_stat honours undefined_metrics: a QS
                        # failure publishes sharpe_ratio as null and named, so
                        # the contribution fold skips it instead of averaging 0.
                        "sharpe_ratio": _optional_float(
                            resolve_defined_stat(raw, "sharpe_ratio", None)
                        ),
                        "psr": _optional_float(resolve_defined_stat(raw, "psr", None)),
                        "p_value": _optional_float(resolve_defined_stat(raw, "p_value", None)),
                        "max_drawdown": (
                            abs(drawdown_value) if drawdown_value is not None else None
                        ),
                        "win_rate": _normalize_win_rate(
                            resolve_defined_stat(raw, "win_rate", None)
                        ),
                        "cagr": _optional_float(resolve_defined_stat(raw, "cagr", None)),
                        "total_return": _optional_float(
                            resolve_defined_stat(raw, "total_return", None)
                        ),
                    }
                except Exception as exc:
                    logger.warning(
                        "Could not compute contribution metrics for component %s (%s): %s",
                        component_id,
                        backtest_id,
                        exc,
                    )
        component_metrics[component_id] = metrics
    return component_metrics

def _new_contribution_bucket(
    *,
    normalized_group: str,
    key: str,
    component_id: str,
    strategy_name: str,
    symbol: str,
    timeframe: str,
) -> dict[str, Any]:
    return {
        "group": normalized_group,
        "group_value": key,
        "component_id": component_id,
        "component_ids": [],
        "strategy_name": strategy_name,
        "symbol": symbol,
        "timeframe": timeframe,
        "weight": 0.0,
        "return_contribution": 0.0,
        "return_contribution_pct": 0.0,
        "drawdown_contribution": 0.0,
        "drawdown_contribution_pct": 0.0,
        "trade_count": 0,
        "win_rate": 0.0,
        "wins": 0,
        "pnl_total": 0.0,
        "pnl_contribution": 0.0,
        "pnl_contribution_pct": 0.0,
        "sharpe_sum": 0.0,
        "psr_sum": 0.0,
        "p_value_sum": 0.0,
        "max_drawdown_sum": 0.0,
        "win_rate_sum": 0.0,
        "cagr_sum": 0.0,
        "total_return_sum": 0.0,
        "sharpe_weight": 0.0,
        "psr_weight": 0.0,
        "p_value_weight": 0.0,
        "max_drawdown_weight": 0.0,
        "win_rate_weight": 0.0,
        "cagr_weight": 0.0,
        "total_return_weight": 0.0,
    }

def _accumulate_portfolio_buckets(
    *,
    components: list[dict[str, Any]],
    component_metrics: dict[str, dict[str, float]],
    grouped: dict[str, dict[str, Any]],
    normalized_group: str,
) -> dict[str, dict[str, Any]]:
    """Fold every component's weight/contributions/metrics into its group bucket."""
    for component in components:
        component_id = str(component.get("component_id") or "").strip()
        if not component_id:
            continue
        strategy_name = str(component.get("strategy_name") or "").strip()
        symbol = _normalize_symbol_key(component.get("symbol"))
        timeframe = _normalize_timeframe_key(component.get("timeframe"))
        key = _component_group_key(component, normalized_group)
        bucket = grouped.setdefault(
            key,
            _new_contribution_bucket(
                normalized_group=normalized_group,
                key=key,
                component_id=component_id,
                strategy_name=strategy_name,
                symbol=symbol,
                timeframe=timeframe,
            ),
        )
        if not bucket.get("strategy_name"):
            bucket["strategy_name"] = strategy_name
        if not bucket.get("symbol"):
            bucket["symbol"] = symbol
        if not bucket.get("timeframe"):
            bucket["timeframe"] = timeframe
        bucket["component_ids"].append(component_id)
        weight = _safe_float(component.get("weight"), 0.0)
        bucket["weight"] = _safe_float(bucket.get("weight"), 0.0) + weight

        metrics = component_metrics.get(component_id) or _empty_contribution_metrics()
        _fold_contribution_values(bucket, component, metrics, weight)
        _fold_metric_sums(bucket, metrics, weight)
    return grouped

def _derived_contribution(
    reported: Any, derived: float
) -> float:
    """Use the derived value when the reported one is missing or dust."""
    value = _safe_float(reported, float("nan"))
    if (
        not math.isfinite(value)
        or (abs(value) <= 1e-12 and abs(derived) > 1e-12)
    ):
        return derived
    return value

def _fold_contribution_values(
    bucket: dict[str, Any],
    component: dict[str, Any],
    metrics: dict[str, float | None],
    weight: float,
) -> None:
    return_contribution = _derived_contribution(
        component.get("return_contribution"),
        _safe_float(metrics.get("total_return"), 0.0) * weight,
    )
    drawdown_contribution = _derived_contribution(
        component.get("drawdown_contribution"),
        abs(_safe_float(metrics.get("max_drawdown"), 0.0)) * max(weight, 0.0),
    )

    bucket["return_contribution"] = _safe_float(bucket.get("return_contribution"), 0.0) + return_contribution
    bucket["drawdown_contribution"] = _safe_float(bucket.get("drawdown_contribution"), 0.0) + abs(
        drawdown_contribution
    )

_FOLDABLE_CONTRIBUTION_METRICS = (
    "sharpe_ratio",
    "psr",
    "p_value",
    "max_drawdown",
    "win_rate",
    "cagr",
    "total_return",
)

def _fold_metric_sums(
    bucket: dict[str, Any], metrics: dict[str, float | None], weight: float
) -> None:
    """Accumulate weighted metric sums into the group bucket."""
    metric_weight = max(weight, 0.000001)
    for key in _FOLDABLE_CONTRIBUTION_METRICS:
        numeric = _optional_float(metrics.get(key))
        if numeric is None:
            continue
        if key == "max_drawdown":
            numeric = abs(numeric)
        bucket[f"{key}_sum"] = _safe_float(bucket.get(f"{key}_sum"), 0.0) + numeric * metric_weight
        bucket[f"{key}_weight"] = (
            _safe_float(bucket.get(f"{key}_weight"), 0.0) + metric_weight
        )

def _folded_metric(bucket: dict[str, Any], key: str) -> float | None:
    """Weighted mean of one folded metric, or None when nothing was measured.

    The denominator MUST be the per-metric ``{key}_weight`` accumulated only
    over components that measured ``key`` — never a bucket-wide weight, or an
    unmeasured metric would be averaged in as 0.
    """
    weight = _safe_float(bucket.get(f"{key}_weight"), 0.0)
    if weight <= 0:
        return None
    return _safe_float(bucket.get(f"{key}_sum"), 0.0) / weight

def _accumulate_trade_pnls(
    *,
    trades: list[dict[str, Any]],
    component_ids_by_group: dict[str, set[str]],
    grouped: dict[str, dict[str, Any]],
) -> None:
    """Add per-trade counts and PnL to the groups owning their component."""
    for trade in trades:
        component_id = str(trade.get("component_id") or "").strip()
        if not component_id:
            continue
        for key, component_ids in component_ids_by_group.items():
            if component_id not in component_ids:
                continue
            bucket = grouped[key]
            pnl_value = trade.get("net_pnl")
            if pnl_value is None:
                pnl_value = _safe_float(trade.get("pnl"), 0.0)
                pnl_value -= _safe_float(trade.get("fees"), 0.0)
            pnl_value = _safe_float(pnl_value, 0.0)
            bucket["trade_count"] = int(bucket.get("trade_count") or 0) + 1
            if pnl_value > 0:
                bucket["wins"] = int(bucket.get("wins") or 0) + 1
            bucket["pnl_total"] = _safe_float(bucket.get("pnl_total"), 0.0) + pnl_value

def _portfolio_contribution_display_value(
    bucket: dict[str, Any], group: str, default_value: str
) -> str:
    if group != "component":
        return default_value
    strategy_name = str(bucket.get("strategy_name") or default_value or "").strip()
    symbol = _normalize_symbol_key(bucket.get("symbol"))
    timeframe = _normalize_timeframe_key(bucket.get("timeframe"))
    suffix_values = [value for value in [symbol, timeframe] if value]
    if strategy_name and suffix_values:
        return f"{strategy_name} ({', '.join(suffix_values)})"
    if strategy_name:
        return strategy_name
    return default_value

def _portfolio_contribution_payload(
    bucket: dict[str, Any],
    *,
    group: str,
    total_return: float,
    total_drawdown: float,
    total_pnl: float,
) -> dict[str, Any]:
    trade_count = int(bucket.get("trade_count") or 0)
    wins = int(bucket.get("wins") or 0)
    return_value = _safe_float(bucket.get("return_contribution"), 0.0)
    drawdown_value = abs(_safe_float(bucket.get("drawdown_contribution"), 0.0))
    return_pct = 0.0 if total_return == 0 else (return_value / total_return) * 100.0
    drawdown_pct = 0.0 if total_drawdown == 0 else (drawdown_value / total_drawdown) * 100.0
    pnl_value = _safe_float(bucket.get("pnl_total"), 0.0)
    pnl_pct = 0.0 if total_pnl == 0 else (pnl_value / total_pnl) * 100.0
    sharpe_ratio = _folded_metric(bucket, "sharpe_ratio")
    psr = _folded_metric(bucket, "psr")
    p_value = _folded_metric(bucket, "p_value")
    max_drawdown = _folded_metric(bucket, "max_drawdown")
    metric_win_rate = _folded_metric(bucket, "win_rate")
    cagr = _folded_metric(bucket, "cagr")
    total_return = _folded_metric(bucket, "total_return")
    display_value = _portfolio_contribution_display_value(
        bucket, group, str(bucket.get("group_value") or "")
    )
    return {
        "group": group,
        "group_value": display_value,
        "component_id": str(bucket.get("component_id") or ""),
        "component_ids": bucket.get("component_ids", []),
        "strategy_name": bucket.get("strategy_name", ""),
        "symbol": bucket.get("symbol", ""),
        "timeframe": bucket.get("timeframe", ""),
        "weight": round(_safe_float(bucket.get("weight"), 0.0), 6),
        "return_contribution": round(return_value, 8),
        "return_contribution_pct": round(return_pct, 3),
        "drawdown_contribution": round(drawdown_value, 8),
        "drawdown_contribution_pct": round(drawdown_pct, 3),
        "trade_count": trade_count,
        "win_rate": (
            round(metric_win_rate * 100.0, 2) if metric_win_rate is not None else None
        ),
        "wins": wins,
        "sharpe_ratio": _round_optional(sharpe_ratio, 6),
        "psr": _round_optional(psr, 6),
        "p_value": _round_optional(p_value, 6),
        "max_drawdown": _round_optional(max_drawdown, 6),
        "cagr": _round_optional(cagr, 6),
        "total_return": _round_optional(total_return, 6),
        "pnl_total": round(pnl_value, 6),
        "pnl_contribution": round(pnl_value, 6),
        "pnl_contribution_pct": round(pnl_pct, 3),
    }

def _source_components_from_strategies(strategies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map legacy 'strategies' rows into component-shaped dicts."""
    source_components: list[dict[str, Any]] = []
    for strategy_row in strategies:
        if not isinstance(strategy_row, dict):
            continue
        source_components.append(
            {
                "strategy_name": strategy_row.get("strategy_name") or strategy_row.get("name") or "",
                "symbol": strategy_row.get("symbol") or "",
                "timeframe": strategy_row.get("timeframe") or "1h",
                "weight": strategy_row.get("risk_per_trade_pct", 1.0),
                "risk_config": {"max_positions": strategy_row.get("max_positions", 99)},
                "settings": {},
                "backtest_id": strategy_row.get("backtest_id", ""),
            }
        )
    return source_components

def _build_portfolio_components(source_components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize every raw component dict into a portfolio component payload."""
    components: list[dict[str, Any]] = []
    for index, raw_component in enumerate(source_components, start=1):
        strategy_name = str(raw_component.get("strategy_name") or raw_component.get("name") or "").strip()
        symbol = _normalize_symbol_key(raw_component.get("symbol"))
        timeframe = _normalize_timeframe_key(raw_component.get("timeframe"))
        weight = _safe_float(
            raw_component.get("weight"),
            _safe_float(raw_component.get("risk_per_trade_pct"), 1.0),
        )
        if not math.isfinite(weight) or weight <= 0:
            weight = 1.0

        raw_risk_config = raw_component.get("risk_config")
        risk_config = dict(raw_risk_config) if isinstance(raw_risk_config, dict) else {}
        if not risk_config and raw_component.get("max_positions") is not None:
            risk_config["max_positions"] = int(_safe_float(raw_component.get("max_positions"), 99))

        raw_settings = raw_component.get("settings")
        settings = dict(raw_settings) if isinstance(raw_settings, dict) else {}
        component_id = str(
            raw_component.get("component_id")
            or settings.get("component_id")
            or f"component-{index:03d}"
        ).strip()
        backtest_id = str(raw_component.get("backtest_id") or "").strip()
        return_contribution = _safe_float(
            raw_component.get("return_contribution"),
            _safe_float(settings.get("return_contribution"), 0.0),
        )
        return_contribution_pct = _safe_float(
            raw_component.get("return_contribution_pct"),
            _safe_float(settings.get("return_contribution_pct"), 0.0),
        )
        drawdown_contribution = _safe_float(
            raw_component.get("drawdown_contribution"),
            _safe_float(settings.get("drawdown_contribution"), 0.0),
        )
        drawdown_contribution_pct = _safe_float(
            raw_component.get("drawdown_contribution_pct"),
            _safe_float(settings.get("drawdown_contribution_pct"), 0.0),
        )
        trade_count = int(
            _safe_float(
                raw_component.get("trade_count"),
                _safe_float(settings.get("trade_count"), 0),
            )
        )
        win_rate = _safe_float(
            raw_component.get("win_rate"),
            _safe_float(settings.get("win_rate"), 0.0),
        )
        wins = int(
            _safe_float(
                raw_component.get("wins"),
                _safe_float(settings.get("wins"), 0),
            )
        )
        legacy_risk_per_trade_pct = _safe_float(
            raw_component.get("legacy_risk_per_trade_pct"),
            _safe_float(settings.get("legacy_risk_per_trade_pct"), weight),
        )
        legacy_max_positions = int(
            _safe_float(
                raw_component.get("legacy_max_positions"),
                _safe_float(
                    settings.get("legacy_max_positions"),
                    _safe_float(risk_config.get("max_positions"), 99),
                ),
            )
        )

        # Optional: computed at create time from the daily return streams
        # (``viewer/routers/portfolios.py::_component_correlations_to_portfolio``);
        # absent on older portfolios, where it stays unknown instead of 0.
        raw_correlation = raw_component.get(
            "correlation_to_portfolio", settings.get("correlation_to_portfolio")
        )
        correlation_to_portfolio = (
            _safe_float(raw_correlation, math.nan) if raw_correlation is not None else math.nan
        )

        component_payload = PortfolioComponentModel(
            strategy_name=strategy_name,
            symbol=symbol,
            timeframe=timeframe,
            weight=weight,
            risk_config=risk_config,
            settings=settings,
            backtest_id=backtest_id or None,
        ).model_dump()
        component_payload.update(
            {
                "component_id": component_id,
                "backtest_id": backtest_id,
                "return_contribution": return_contribution,
                "return_contribution_pct": return_contribution_pct,
                "drawdown_contribution": drawdown_contribution,
                "drawdown_contribution_pct": drawdown_contribution_pct,
                "trade_count": trade_count,
                "win_rate": win_rate,
                "wins": wins,
                "legacy_risk_per_trade_pct": legacy_risk_per_trade_pct,
                "legacy_max_positions": legacy_max_positions,
                "correlation_to_portfolio": (
                    correlation_to_portfolio if math.isfinite(correlation_to_portfolio) else None
                ),
            }
        )
        components.append(component_payload)
    return components

def _match_component_for_trade(
    trade: dict[str, Any],
    components: list[dict[str, Any]],
    *,
    strategy_name: str,
    symbol: str,
    timeframe: str,
) -> dict[str, Any] | None:
    """Find a component matching a trade by strategy/symbol/timeframe."""
    if not strategy_name:
        return None
    normalized_strategy = _normalize_strategy_key(strategy_name)
    for candidate in components:
        if _normalize_strategy_key(candidate.get("strategy_name")) != normalized_strategy:
            continue
        candidate_symbol = _normalize_symbol_key(candidate.get("symbol"))
        candidate_timeframe = _normalize_timeframe_key(candidate.get("timeframe"))
        if symbol and candidate_symbol and symbol != candidate_symbol:
            continue
        if timeframe and candidate_timeframe and timeframe != candidate_timeframe:
            continue
        return candidate
    return None

def _portfolio_legacy_strategy_rows(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map components back into the legacy 'strategies' row shape."""
    return [
        {
            "backtest_id": str(component.get("backtest_id") or ""),
            "strategy_name": str(component.get("strategy_name") or ""),
            "risk_per_trade_pct": _safe_float(component.get("legacy_risk_per_trade_pct"), 1.0),
            "max_positions": int(_safe_float(component.get("legacy_max_positions"), 99)),
        }
        for component in components
    ]

def _normalize_portfolio_trades(
    raw_trades: list[Any], *, components: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Normalize portfolio trades and enrich them from their source backtests."""
    component_by_id = {
        str(component.get("component_id") or ""): component
        for component in components
        if str(component.get("component_id") or "").strip()
    }
    backtest_trade_lookup_cache: dict[str, dict[tuple[str, str, str], list[dict[str, Any]]]] = {}
    normalized_trades: list[dict[str, Any]] = []
    for raw_trade in raw_trades:
        if not isinstance(raw_trade, dict):
            continue
        trade = dict(raw_trade)
        component_id = str(trade.get("component_id") or "").strip()
        component = component_by_id.get(component_id)

        strategy_name = str(trade.get("strategy_name") or trade.get("strategy") or "").strip()
        symbol = _normalize_symbol_key(trade.get("symbol"))
        timeframe_text = str(trade.get("timeframe") or "").strip()
        timeframe = _normalize_timeframe_key(timeframe_text) if timeframe_text else ""

        if component is None:
            component = _match_component_for_trade(
                trade,
                components,
                strategy_name=strategy_name,
                symbol=symbol,
                timeframe=timeframe,
            )
            if component is not None:
                component_id = str(component.get("component_id") or "")

        if component is not None:
            if not strategy_name:
                strategy_name = str(component.get("strategy_name") or "")
            if not symbol:
                symbol = _normalize_symbol_key(component.get("symbol"))
            if not timeframe:
                timeframe = _normalize_timeframe_key(component.get("timeframe"))
            if not str(trade.get("backtest_id") or "").strip():
                trade["backtest_id"] = str(component.get("backtest_id") or "")

        trade["component_id"] = component_id
        trade["strategy_name"] = strategy_name
        trade["strategy"] = strategy_name
        trade["symbol"] = symbol
        trade["timeframe"] = timeframe or "1h"
        trade = _enrich_portfolio_trade_from_backtest(
            trade,
            backtest_id=str(trade.get("backtest_id") or ""),
            lookup_cache=backtest_trade_lookup_cache,
        )
        trade = _normalize_portfolio_trade_fields(trade)
        if "id" not in trade:
            nr_value = trade.get("nr")
            if component_id and nr_value is not None:
                trade["id"] = f"{component_id}-{nr_value}"
            elif nr_value is not None:
                trade["id"] = str(nr_value)
            else:
                trade["id"] = uuid.uuid4().hex[:10]
        normalized_trades.append(trade)
    return normalized_trades

def _compute_strategy_contributions(
    grouped: list[dict[str, Any]], *, combined_stats: dict[str, Any]
) -> list[dict[str, Any]]:
    """Derive per-strategy PnL contribution percentages from grouped stats."""
    total_pnl = _safe_float(combined_stats.get("net_profit"), 0.0)
    strategy_contributions: list[dict[str, Any]] = []
    for item in grouped:
        contribution_pnl = _safe_float(item.get("pnl_total"), 0.0)
        pct = 0.0 if total_pnl == 0 else (contribution_pnl / total_pnl) * 100.0
        strategy_contributions.append(
            {
                "strategy_name": item.get("group_value", ""),
                "pnl_contribution": round(contribution_pnl, 2),
                "pnl_contribution_pct": round(pct, 3),
            }
        )
    return strategy_contributions

def _known_trade_pnls(trades: list[dict[str, Any]]) -> list[float] | None:
    """Every trade's P&L, or ``None`` when one is missing or not a finite number.

    A row without a P&L is not a flat trade; a rate over the rest would look
    measured while it leaves trades out.
    """
    pnls: list[float] = []
    for trade in trades:
        pnl = _optional_float(trade.get("pnl"))
        if pnl is None:
            return None
        pnls.append(pnl)
    return pnls


def _portfolio_trade_win_rate(trades: list[dict[str, Any]]) -> float | None:
    """Share of the combined trades with a positive (weighted) P&L, as a fraction.

    The combined stats are computed from the equity curve alone
    (``compute_stats(trades=[])``), which reports a measured ``0.0`` win rate
    for every portfolio; the trades are what the win rate is about. ``None``
    when there are no trades or one of them has no known P&L.
    """
    pnls = _known_trade_pnls(trades)
    if not pnls:
        return None
    return round(sum(1 for pnl in pnls if pnl > 0) / len(pnls), 4)


def _portfolio_trade_profit_factor(trades: list[dict[str, Any]]) -> float | None:
    """Gross profit over gross loss of the combined (weighted) trades.

    Like the win rate, the equity-only ``compute_stats`` reports ``0.0`` for
    every portfolio. ``None`` when there are no trades, no losing trade (the
    ratio is undefined, not zero) or a trade without a known P&L.
    """
    pnls = _known_trade_pnls(trades)
    if not pnls:
        return None
    gross_loss = -sum(pnl for pnl in pnls if pnl < 0)
    if gross_loss <= 0:
        return None
    gross_profit = sum(pnl for pnl in pnls if pnl > 0)
    return round(gross_profit / gross_loss, 4)


def _normalize_portfolio_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)

    raw_components = normalized.get("components")
    if isinstance(raw_components, list) and raw_components:
        source_components = [item for item in raw_components if isinstance(item, dict)]
    else:
        source_components = _source_components_from_strategies(normalized.get("strategies", []))

    components = _build_portfolio_components(source_components)
    normalized["components"] = components
    normalized["strategies"] = _portfolio_legacy_strategy_rows(components)

    normalized_trades = _normalize_portfolio_trades(
        normalized.get("trades", []),
        components=components,
    )

    normalized_trades.sort(key=_component_trade_time)
    normalized["trades"] = normalized_trades

    component_contributions = normalized.get("component_contributions")
    if not isinstance(component_contributions, list):
        normalized["component_contributions"] = _compute_portfolio_contributions(
            portfolio=normalized,
            group_by="component",
        )

    if not isinstance(normalized.get("strategy_contributions"), list):
        normalized["strategy_contributions"] = _compute_strategy_contributions(
            _compute_portfolio_contributions(portfolio=normalized, group_by="strategy"),
            combined_stats=normalized.get("combined_stats")
            if isinstance(normalized.get("combined_stats"), dict)
            else {},
        )

    combined_stats = normalized.get("combined_stats") if isinstance(normalized.get("combined_stats"), dict) else {}
    if normalized_trades and not _portfolio_stats_have_values(combined_stats):
        account_capital = _safe_float(normalized.get("account_capital"), 100000.0) or 100000.0
        derived_stats = _portfolio_stats_from_trades(
            normalized_trades,
            account_capital=account_capital,
        )
        normalized["combined_stats"] = {
            **combined_stats,
            **derived_stats,
        }

    if normalized_trades and isinstance(normalized.get("combined_stats"), dict):
        # Portfolios stored before these came from the combined trades carry a
        # measured-looking 0.0 for both; the trades are what they describe.
        normalized["combined_stats"] = {
            **normalized["combined_stats"],
            "win_rate": _portfolio_trade_win_rate(normalized_trades),
            "profit_factor": _portfolio_trade_profit_factor(normalized_trades),
        }

    return normalized

def _trade_duration_text(trade: dict[str, Any]) -> str:
    duration_text = str(trade.get("duration") or "").strip()
    if duration_text:
        return duration_text

    holding_bars = int(_safe_float(trade.get("holding_bars"), 0))
    if holding_bars > 0:
        suffix = "bar" if holding_bars == 1 else "bars"
        return f"{holding_bars} {suffix}"

    entry_time = pd.to_datetime(trade.get("entry_time_iso"), utc=True, errors="coerce")
    exit_time = pd.to_datetime(trade.get("exit_time_iso"), utc=True, errors="coerce")
    if pd.isna(entry_time) or pd.isna(exit_time):
        return ""
    delta = pd.Timestamp(exit_time) - pd.Timestamp(entry_time)
    seconds = int(delta.total_seconds())
    if seconds <= 0:
        return ""
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"

def _strategy_identifier_key(identifier: str) -> str:
    normalized = "".join(ch.lower() if ch.isalnum() else " " for ch in str(identifier or ""))
    return " ".join(normalized.split())

def _strategy_list_payload(
    entry: StrategyEntry,
    *,
    backtest_count: int = 0,
    best_sharpe: float | None = None,
    equity_preview: list[float] | None = None,
) -> dict[str, Any]:
    tags = entry.meta.get("tags", {})
    if not isinstance(tags, dict):
        tags = {}

    parameters = entry.meta.get("parameters", {})
    if not isinstance(parameters, dict) or not parameters:
        parameters = legacy_viewer._extract_ast_parameters(entry.file_path)

    return {
        "slug": entry.slug,
        "name": entry.display_name,
        "version": entry.meta.get("version", "1.0.0"),
        "file": entry.relative_file,
        "created_at": entry.created_at,
        "tags": tags,
        "type": tags.get("type", []),
        "source": tags.get("source", ""),
        "link": tags.get("link", ""),
        "source_url": entry.meta.get("source_url", ""),
        "notes": entry.meta.get("notes", ""),
        "asset_class": tags.get("asset_class", []),
        "complexity": tags.get("complexity", ""),
        "engine": entry.engine,
        "parameters": parameters if isinstance(parameters, dict) else {},
        "backtest_count": max(int(backtest_count or 0), 0),
        "best_sharpe": best_sharpe,
        "equity_preview": list(equity_preview or []),
    }

def _strategy_list_stats_from_backtests(entries: list[StrategyEntry]) -> dict[str, dict[str, Any]]:
    stats_by_slug: dict[str, dict[str, Any]] = {
        entry.slug: {
            "backtest_count": 0,
            "best_sharpe": None,
            "equity_preview": [],
            "_latest_backtest_id": "",
            "_latest_created_at": "",
        }
        for entry in entries
    }
    if not entries:
        return stats_by_slug

    alias_to_slugs: dict[str, set[str]] = {}
    for entry in entries:
        for alias in strategy_identifier_aliases(entry):
            alias_to_slugs.setdefault(alias, set()).add(entry.slug)

    try:
        metadata_rows = _snapshot_backtest_meta_cache()
    except Exception as exc:
        logger.warning("Could not read backtest metadata cache while listing strategies: %s", exc)
        return stats_by_slug

    for row in metadata_rows:
        strategy_key = _strategy_identifier_key(str(row.get("strategy_name") or ""))
        if not strategy_key:
            continue
        matched_slugs = alias_to_slugs.get(strategy_key, set())
        if not matched_slugs:
            continue

        backtest_id = str(row.get("id") or "").strip()
        created_at = str(row.get("created_at") or "")
        sharpe_value = None
        raw_sharpe = row.get("sharpe_ratio")
        if raw_sharpe is not None:
            try:
                parsed_sharpe = float(raw_sharpe)
                if math.isfinite(parsed_sharpe):
                    sharpe_value = parsed_sharpe
            except (TypeError, ValueError):
                sharpe_value = None

        for slug in matched_slugs:
            bucket = stats_by_slug.setdefault(
                slug,
                {
                    "backtest_count": 0,
                    "best_sharpe": None,
                    "equity_preview": [],
                    "_latest_backtest_id": "",
                    "_latest_created_at": "",
                },
            )
            bucket["backtest_count"] = max(int(bucket.get("backtest_count", 0) or 0) + 1, 0)
            if sharpe_value is not None:
                current_best = bucket.get("best_sharpe")
                if current_best is None or sharpe_value > float(current_best):
                    bucket["best_sharpe"] = sharpe_value
            current_latest = str(bucket.get("_latest_created_at") or "")
            if backtest_id and (not current_latest or created_at >= current_latest):
                bucket["_latest_backtest_id"] = backtest_id
                bucket["_latest_created_at"] = created_at

    preview_backtest_ids = [
        str(bucket.get("_latest_backtest_id") or "").strip()
        for bucket in stats_by_slug.values()
        if str(bucket.get("_latest_backtest_id") or "").strip()
    ]
    if preview_backtest_ids:
        _bulk_warm_backtest_equity_preview(preview_backtest_ids, limit=50)

    for bucket in stats_by_slug.values():
        backtest_id = str(bucket.get("_latest_backtest_id") or "").strip()
        bucket["equity_preview"] = (
            _cached_backtest_equity_preview_only(backtest_id, limit=50) if backtest_id else []
        )
        bucket.pop("_latest_backtest_id", None)
        bucket.pop("_latest_created_at", None)

    return stats_by_slug

def _infer_symbol_category(path_value: str, fallback_asset_class: str) -> str:
    normalized = path_value.replace("\\", "/").lower()
    path_parts = {part.lower() for part in Path(path_value).parts}

    if "metals" in path_parts or "/metals/" in normalized:
        return "metals"
    if "indices" in path_parts or "/indices/" in normalized:
        return "indices"
    if "energy" in path_parts or "/energy/" in normalized:
        return "energy"
    if "forex" in path_parts or "/forex/" in normalized:
        return "forex"
    if "equity" in path_parts or "stocks" in path_parts or "/equity/" in normalized:
        return "equity"
    if "etf" in path_parts or "/etf/" in normalized:
        return "etf"
    if "crypto" in path_parts or "/crypto/" in normalized:
        return "crypto"
    return (fallback_asset_class or "other").lower()

def _format_catalog_date(value: object) -> str | None:
    if value is None:
        return None
    timestamp = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(timestamp):
        return None
    return timestamp.date().isoformat()

def _manifest_stat_date(value: object) -> str | None:
    """Date for a manifest ``first``/``last`` stat — ISO fast path, pandas fallback."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return _format_catalog_date(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).date().isoformat()

def _catalog_timestamp_to_epoch(value: object) -> float | None:
    if value is None:
        return None
    timestamp = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(timestamp):
        return None
    return float(timestamp.timestamp())

def _should_reuse_cached_parquet_entry(cached_entry: dict[str, Any] | None, file_mtime: float) -> bool:
    if not isinstance(cached_entry, dict):
        return False

    cached_last_updated = _catalog_timestamp_to_epoch(cached_entry.get("last_updated"))
    if cached_last_updated is not None:
        return file_mtime <= (cached_last_updated + 1e-6)

    # Backward compatibility for stale catalog payloads without last_updated.
    try:
        return float(file_mtime) <= float(cached_entry.get("mtime_ns")) / 1_000_000_000
    except (TypeError, ValueError):
        return False

def _catalog_metadata_by_path(catalog_entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    metadata_by_path: dict[str, dict[str, Any]] = {}
    for entry in catalog_entries:
        if not isinstance(entry, dict):
            continue

        path_value = entry.get("path")
        if path_value:
            metadata_by_path[str(path_value)] = entry

        segments = entry.get("segments")
        if isinstance(segments, list):
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                segment_path = segment.get("path")
                if not segment_path:
                    continue
                merged_segment_entry = dict(entry)
                merged_segment_entry.update(segment)
                metadata_by_path[str(segment_path)] = merged_segment_entry
    return metadata_by_path

def _read_parquet_summary(parquet_path: Path) -> dict[str, Any]:
    parquet_file = pq.ParquetFile(parquet_path)
    metadata = parquet_file.metadata
    columns = list(parquet_file.schema_arrow.names)
    summary: dict[str, Any] = {
        "rows": metadata.num_rows if metadata is not None else None,
        "start": None,
        "end": None,
        "columns": columns,
    }
    if metadata is None or metadata.num_rows == 0 or metadata.num_row_groups == 0:
        return summary

    bounds = ohlcv_store.timestamp_bounds_from_parquet(
        parquet_file, timestamp_column=None, verify_edges=False
    )
    if bounds is not None:
        summary["start"] = _format_catalog_date(bounds[0])
        summary["end"] = _format_catalog_date(bounds[1])
    return summary

def _scan_single_file_ohlcv_entries(
    metadata_by_path: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    ohlcv_root = DATA_DIR / "ohlcv"
    if not ohlcv_root.exists():
        return []

    if metadata_by_path is None:
        catalog_entries, _ = _load_catalog_ohlcv_entries()
        metadata_by_path = _catalog_metadata_by_path(catalog_entries)

    try:
        datasets = ohlcv_store.list_datasets(DATA_DIR)
    except Exception as exc:
        logger.warning("Could not list OHLCV datasets: %s", exc)
        return []

    manifest_mtime_by_source: dict[str, int | None] = {}

    def _source_manifest_mtime_ns(source: str) -> int | None:
        if source not in manifest_mtime_by_source:
            try:
                manifest_mtime_by_source[source] = os.stat(
                    ohlcv_store.manifest_path(DATA_DIR, source)
                ).st_mtime_ns
            except OSError:
                manifest_mtime_by_source[source] = None
        return manifest_mtime_by_source[source]

    entries: list[dict[str, Any]] = []
    for dataset in datasets:
        manifest_mtime_ns = _source_manifest_mtime_ns(dataset.source)
        file_stats = dataset.file_stats
        file_columns = dataset.file_columns
        for parquet_path in sorted(dataset.segments):
            # One lstat covers is_file() + is_symlink(): only real files.
            try:
                file_stat = os.lstat(parquet_path)
            except OSError:
                continue
            if not stat.S_ISREG(file_stat.st_mode):
                continue
            file_mtime = file_stat.st_mtime
            segment = dataset.segment_label(parquet_path)
            parsed: dict[str, Any] = {
                "source": dataset.source,
                "asset_class": dataset.asset_class,
                "symbol": dataset.symbol,
                "timeframe": dataset.timeframe,
                "path": str(parquet_path),
            }
            if dataset.region:
                parsed["region"] = dataset.region
            if segment:
                parsed["segment"] = segment
            # Schema declared at publish time: the manifest fast path never
            # opens the parquet, so columns (e.g. the two-sided bid_*/ask_*
            # marker) come from the manifest when the writer recorded them.
            declared_columns = file_columns.get(parquet_path.name)
            if declared_columns:
                parsed["columns"] = list(declared_columns)

            path_key = str(parquet_path)
            cached_entry = metadata_by_path.get(path_key)

            used_cached_summary = False
            if (
                _should_reuse_cached_parquet_entry(cached_entry, file_mtime)
                and isinstance(cached_entry, dict)
            ):
                for key in ("rows", "size_bytes", "columns", "start", "end", "last_updated"):
                    if cached_entry.get(key) is not None:
                        parsed[key] = cached_entry.get(key)
                used_cached_summary = True

            if not used_cached_summary:
                # Manifest stats are authoritative while the parquet is not
                # newer than the manifest that declared it — writers always
                # publish data first and manifest last. A file touched after
                # its manifest falls back to a footer read.
                stat_row = file_stats.get(parquet_path.name)
                start_value = end_value = None
                rows = None
                if (
                    stat_row is not None
                    and manifest_mtime_ns is not None
                    and file_stat.st_mtime_ns <= manifest_mtime_ns
                ):
                    rows, first, last = stat_row
                    start_value = _manifest_stat_date(first)
                    end_value = _manifest_stat_date(last)
                if rows is not None and (start_value is not None or end_value is not None):
                    parsed["rows"] = rows
                    parsed["start"] = start_value
                    parsed["end"] = end_value
                else:
                    try:
                        parsed.update(_read_parquet_summary(parquet_path))
                    except (OSError, ValueError, KeyError) as exc:
                        logger.warning("Could not read date range from %s: %s", parquet_path, exc)

            if parsed.get("size_bytes") is None:
                parsed["size_bytes"] = file_stat.st_size

            entries.append(parsed)

    return entries

def _cached_catalog_ohlcv_entries() -> list[dict[str, Any]]:
    # Peek only: a full catalog build scans every parquet footer and the
    # fundamentals tree — far too slow for a listing endpoint on large
    # stores. Without a usable catalog the manifest store scan below answers
    # the same question directly from manifest.json.
    try:
        entries = cache_manager.peek_catalog_ohlcv_entries(DATA_DIR)
    except Exception as exc:
        logger.warning("Catalog cache load failed, falling back to catalog/file scan: %s", exc)
        entries = []

    if not isinstance(entries, list):
        entries = []

    if not entries:
        # No usable catalog: peek already rejected a stale catalog.json, so
        # re-reading that same file raw would serve exactly what the
        # fingerprint check refused. The manifest store scan is the source
        # of truth for the listing.
        return _scan_single_file_ohlcv_entries({})

    include_last_updated = (DATA_DIR / "catalog.json").exists()
    if include_last_updated:
        normalized_entries = [
            entry
            for entry in entries
            if isinstance(entry, dict) and str(entry.get("path", "")).endswith(OHLCV_PARQUET_SUFFIX)
        ]
        if normalized_entries:
            return normalized_entries

    normalized_entries: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if not str(entry.get("path", "")).endswith(OHLCV_PARQUET_SUFFIX):
            continue
        normalized = dict(entry)
        normalized.pop("last_updated", None)
        normalized_entries.append(normalized)
    if normalized_entries:
        return normalized_entries
    return _scan_single_file_ohlcv_entries({})

def _data_views_cache_key() -> tuple[Any, ...]:
    catalog_path = DATA_DIR / "catalog.json"
    if catalog_path.exists():
        try:
            stat = catalog_path.stat()
            catalog_stamp: tuple[Any, ...] = (True, int(stat.st_mtime_ns), int(stat.st_size))
        except OSError:
            catalog_stamp = (True, None, None)
    else:
        catalog_stamp = (False, None, None)

    try:
        cache_stats = cache_manager.get_cache_stats()
        cache_stamp = cache_stats.get("last_invalidation_at")
    except Exception:
        cache_stamp = None

    try:
        store_stamp = ohlcv_store.store_signature(DATA_DIR)
    except Exception:
        store_stamp = ()

    return str(DATA_DIR), catalog_stamp, cache_stamp, store_stamp

def _metadata_only_segment(segment: dict[str, Any]) -> dict[str, Any]:
    return {key: segment[key] for key in _DATA_SEGMENT_METADATA_KEYS if key in segment}

def _metadata_only_data_symbol(entry: dict[str, Any]) -> dict[str, Any]:
    sanitized = {key: entry[key] for key in _DATA_SYMBOL_METADATA_KEYS if key in entry}
    segments = sanitized.get("segments")
    if isinstance(segments, list):
        sanitized["segments"] = [
            _metadata_only_segment(segment)
            for segment in segments
            if isinstance(segment, dict)
        ]
    return sanitized

def _build_overview_categories(logical_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    categories: dict[str, dict[str, Any]] = {}
    for entry in logical_entries:
        category = str(entry.get("category") or "Other")
        bucket = categories.setdefault(
            category,
            {"count": 0, "size_bytes": 0, "symbols": set(), "start": None, "end": None},
        )
        bucket["count"] += 1
        bucket["size_bytes"] += max(int(entry.get("size_bytes", 0) or 0), 0)
        bucket["symbols"].add(entry.get("symbol"))

        start_value = entry.get("start")
        end_value = entry.get("end")
        if start_value and (bucket["start"] is None or start_value < bucket["start"]):
            bucket["start"] = start_value
        if end_value and (bucket["end"] is None or end_value > bucket["end"]):
            bucket["end"] = end_value

    return [
        {
            "name": name,
            "symbol_count": len(data["symbols"]),
            "file_count": data["count"],
            "total_size_mb": round(data["size_bytes"] / (1024 * 1024), 2),
            "start": data["start"],
            "end": data["end"],
        }
        for name, data in sorted(categories.items())
    ]

def _build_symbols_payload(entries: list[dict[str, Any]]) -> dict[str, Any]:
    categories: dict[str, list[str]] = {}
    seen: set[str] = set()

    for dataset in entries:
        symbol = str(dataset.get("symbol", "") or "")
        if not symbol or symbol in seen:
            continue

        seen.add(symbol)
        category = _infer_symbol_category(
            str(dataset.get("path", "") or ""),
            str(dataset.get("asset_class", "other") or "other"),
        )
        categories.setdefault(category, []).append(symbol)

    for category in categories:
        categories[category].sort()

    return {"symbols": sorted(seen), "categories": categories}

def _invalidate_data_views_cache() -> None:
    with _viewer_state._DATA_VIEWS_CACHE_LOCK:
        _viewer_state._DATA_VIEWS_CACHE["key"] = None
        _viewer_state._DATA_VIEWS_CACHE["overview_categories"] = []
        _viewer_state._DATA_VIEWS_CACHE["category_symbols"] = {}
        _viewer_state._DATA_VIEWS_CACHE["symbols_payload"] = {"symbols": [], "categories": {}}
    # Without the lock: a build holds it for seconds and routes call this on the event loop.
    _viewer_state._DATA_AVAILABILITY_CACHE["generation"] = object()

def _get_data_views() -> dict[str, Any]:
    key = _data_views_cache_key()
    with _viewer_state._DATA_VIEWS_CACHE_LOCK:
        if _viewer_state._DATA_VIEWS_CACHE.get("key") == key:
            return _viewer_state._DATA_VIEWS_CACHE

    entries = _cached_catalog_ohlcv_entries()
    logical_entries = _aggregate_symbol_timeframe_entries(
        entries,
        include_category=True,
        include_size_bytes=True,
    )
    category_symbols: dict[str, list[dict[str, Any]]] = {}
    for entry in logical_entries:
        category_key = str(entry.get("category") or "Other").lower()
        category_symbols.setdefault(category_key, []).append(
            _metadata_only_data_symbol(
                {k: v for k, v in entry.items() if k not in {"category", "size_bytes"}}
            )
        )

    computed = {
        "key": key,
        "overview_categories": _build_overview_categories(logical_entries),
        "category_symbols": category_symbols,
        "symbols_payload": _build_symbols_payload(logical_entries),
    }

    with _viewer_state._DATA_VIEWS_CACHE_LOCK:
        _viewer_state._DATA_VIEWS_CACHE.update(computed)
        return _viewer_state._DATA_VIEWS_CACHE

def _normalize_coverage_date(value: str | None) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    parsed = pd.to_datetime(text, utc=True, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date().isoformat()

def _availability_entry_span(entry: dict[str, Any]) -> tuple[int, int]:
    """(coverage span in days, row count) for picking the widest alias entry."""

    def _day(value: Any) -> date | None:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None

    start = _day(entry.get("start") or entry.get("start_date"))
    end = _day(entry.get("end") or entry.get("end_date"))
    span = (end - start).days if start is not None and end is not None and end >= start else 0
    try:
        rows = int(entry.get("row_count") or 0)
    except (TypeError, ValueError):
        rows = 0
    return span, rows

def _build_ohlcv_availability_index() -> dict[tuple[str, str], dict[str, Any]]:
    from data_tools.dukascopy.convert import canonical_symbol

    entries = _aggregate_symbol_timeframe_entries(_cached_catalog_ohlcv_entries())
    index: dict[tuple[str, str], dict[str, Any]] = {}
    canonical_keys: set[tuple[str, str]] = set()
    for entry in entries:
        raw_symbol = str(entry.get("symbol") or "").strip().upper()
        timeframe = normalize_timeframe(str(entry.get("timeframe") or "").strip())
        if not raw_symbol or not timeframe:
            continue
        # Legacy spellings in older catalog entries resolve to the canonical
        # pipeline name so canonicalized requests still find them (#488). The
        # widest coverage wins — a short-range alias must not hide a longer
        # dataset — and an entry stored under the canonical spelling wins
        # every span tie.
        symbol = canonical_symbol(raw_symbol) or raw_symbol
        key = (symbol, timeframe)
        is_canonical = symbol == raw_symbol
        span = _availability_entry_span(entry)
        existing = index.get(key)
        if existing is None or span > _availability_entry_span(existing) or (
            span == _availability_entry_span(existing)
            and is_canonical
            and key not in canonical_keys
        ):
            index[key] = entry
            if is_canonical:
                canonical_keys.add(key)
    return index

def _cached_ohlcv_availability_index() -> dict[tuple[str, str], dict[str, Any]]:
    """The availability index of the current store state; READ-ONLY for callers.

    Building it goes through every dataset, seconds on a large store, and the
    run form asks once per symbol. It is as fresh as the data pages: a changed
    manifest or catalog and every download, deletion or resample renews it.
    Starting a backtest does not use it and always looks at the store itself.
    """
    with _viewer_state._DATA_AVAILABILITY_LOCK:
        # Read before building: a change during the build is seen next time.
        cache = _viewer_state._DATA_AVAILABILITY_CACHE
        key = (cache["generation"], _data_views_cache_key())
        if cache["key"] != key:
            index = _build_ohlcv_availability_index()
            # Empty can also mean that the scan failed, so it is built again.
            cache.update(key=key if index else None, index=index)
        return cache["index"]

def _check_entry_range_coverage(
    entry: dict[str, Any] | None,
    *,
    requested_start: str,
    requested_end: str,
) -> tuple[bool, dict[str, str] | None]:
    normalized_start = _normalize_coverage_date(requested_start)
    normalized_end = _normalize_coverage_date(requested_end)
    if normalized_start and normalized_end and normalized_start > normalized_end:
        normalized_start, normalized_end = normalized_end, normalized_start

    if entry is None:
        return False, {
            "start": normalized_start or "",
            "end": normalized_end or "",
        }

    available_start = _normalize_coverage_date(str(entry.get("start") or ""))
    available_end = _normalize_coverage_date(str(entry.get("end") or ""))

    if normalized_start is None and normalized_end is None:
        return True, None

    if available_start is None or available_end is None:
        return False, {
            "start": normalized_start or "",
            "end": normalized_end or "",
        }

    required_start = normalized_start or available_start
    required_end = normalized_end or available_end
    if required_start >= available_start and required_end <= available_end:
        return True, None

    if required_start > available_end:
        return False, {"start": required_start, "end": required_end}
    if required_end < available_start:
        return False, {"start": required_start, "end": required_end}

    missing_start = required_start if required_start < available_start else None
    missing_end = required_end if required_end > available_end else None
    if missing_start and missing_end:
        return False, {"start": required_start, "end": required_end}
    if missing_start:
        return False, {"start": missing_start, "end": available_start}
    if missing_end:
        return False, {"start": available_end, "end": missing_end}

    return False, {"start": required_start, "end": required_end}

def _allow_small_backtest_boundary_gap(
    *,
    requested_start: str,
    requested_end: str,
    available_start: str | None,
    available_end: str | None,
    tolerance_days: int = 3,
) -> tuple[bool, str | None]:
    normalized_requested_start = _normalize_coverage_date(requested_start)
    normalized_requested_end = _normalize_coverage_date(requested_end)
    normalized_available_start = _normalize_coverage_date(available_start)
    normalized_available_end = _normalize_coverage_date(available_end)
    if normalized_available_start is None or normalized_available_end is None:
        return False, None

    if (
        normalized_requested_start is not None
        and normalized_requested_start < normalized_available_start
        and (
            normalized_requested_end is None
            or normalized_requested_end <= normalized_available_end
        )
    ):
        leading_gap_days = int(
            (pd.Timestamp(normalized_available_start) - pd.Timestamp(normalized_requested_start)).days
        )
        if 0 < leading_gap_days <= max(int(tolerance_days), 0):
            return True, f"leading gap of {leading_gap_days} day(s)"

    if (
        normalized_requested_end is not None
        and normalized_requested_end > normalized_available_end
        and (
            normalized_requested_start is None
            or normalized_requested_start >= normalized_available_start
        )
    ):
        trailing_gap_days = int(
            (pd.Timestamp(normalized_requested_end) - pd.Timestamp(normalized_available_end)).days
        )
        if 0 < trailing_gap_days <= max(int(tolerance_days), 0):
            return True, f"trailing gap of {trailing_gap_days} day(s)"

    return False, None

def _data_check_result(
    *,
    symbol: str,
    timeframe: str,
    start: str = "",
    end: str = "",
    availability_index: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    if not normalized_symbol or not normalized_timeframe:
        return {"available": False, "missing_range": {"start": "", "end": ""}}

    # The index is keyed by canonical pipeline names; resolve legacy
    # spellings so alias and canonical requests see the same coverage (#488).
    from data_tools.dukascopy.convert import canonical_symbol

    normalized_symbol = canonical_symbol(normalized_symbol) or normalized_symbol
    index = availability_index if availability_index is not None else _build_ohlcv_availability_index()
    entry = index.get((normalized_symbol, normalized_timeframe))
    available, missing_range = _check_entry_range_coverage(
        entry,
        requested_start=start,
        requested_end=end,
    )
    return {"available": available, "missing_range": missing_range}

def _auto_download_source_plan(
    *,
    symbol: str,
    timeframe: str,
    start: str | None,
    end: str | None,
) -> list[dict[str, str | None]]:
    """Shared vendor plan from data_tools.auto_download (env-configurable)."""
    reload_coverage_windows()
    return _auto_download_config.auto_download_source_plan(
        symbol=symbol,
        timeframe=timeframe,
        start=start or None,
        end=end or None,
    )

def _download_missing_ohlcv_data(
    *,
    symbol: str,
    timeframe: str,
    start: str | None,
    end: str | None,
    source: str,
) -> None:
    """Dispatch through the shared ``data_tools.auto_download`` implementation.

    The viewer roots downloads at ``DATA_DIR``; vendor selection and the
    Alpaca→yfinance credential fallback live in ``download_missing_ohlcv_data``.
    """
    _auto_download_config.download_missing_ohlcv_data(
        data_root=DATA_DIR,
        symbol=symbol,
        timeframe=timeframe,
        start=start or None,
        end=end or None,
        source=source,
    )

def _collect_missing_backtest_data(
    *,
    symbol_list: list[str],
    timeframe: str,
    start: str,
    end: str,
) -> list[dict[str, Any]]:
    """Return the per-symbol missing-range entries for the requested data."""
    availability_index = _build_ohlcv_availability_index()
    missing_items: list[dict[str, Any]] = []
    for symbol in symbol_list:
        availability = _data_check_result(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            availability_index=availability_index,
        )
        if availability.get("available"):
            continue
        missing_items.append(
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "missing_range": availability.get("missing_range"),
                "source": _auto_download_config.auto_download_source(symbol, timeframe),
            }
        )
    return missing_items

def _verify_missing_download_coverage(
    *,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    log_callback: Callable[[str], None] | None = None,
) -> None:
    """Re-check coverage after an auto-download; tolerate only small boundary gaps."""
    from data_tools.dukascopy.convert import canonical_symbol

    availability_index = _build_ohlcv_availability_index()
    canonical = canonical_symbol(symbol) or str(symbol).strip().upper()
    timeframe_key = normalize_timeframe(str(timeframe or "").strip())
    verification = _data_check_result(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        availability_index=availability_index,
    )
    if verification.get("available"):
        return
    coverage_entry = availability_index.get((canonical, timeframe_key))
    tolerated_gap = False
    tolerated_reason: str | None = None
    if isinstance(coverage_entry, dict):
        tolerated_gap, tolerated_reason = _allow_small_backtest_boundary_gap(
            requested_start=start,
            requested_end=end,
            available_start=str(coverage_entry.get("start") or ""),
            available_end=str(coverage_entry.get("end") or ""),
        )
    if tolerated_gap:
        if log_callback is not None:
            available_start = str((coverage_entry or {}).get("start") or "unknown")
            available_end = str((coverage_entry or {}).get("end") or "unknown")
            log_callback(
                (
                    f"Auto-download coverage tolerance for {symbol} {timeframe}: "
                    f"{tolerated_reason}; available range {available_start} → {available_end}."
                )
            )
    else:
        raise RuntimeError(
            f"Auto-download did not provide required data range for {symbol} {timeframe}"
        )

def _download_and_verify_missing_data(
    missing_items: list[dict[str, Any]],
    *,
    normalized_timeframe: str,
    start: str,
    end: str,
    progress_callback: Callable[[float, str], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
) -> None:
    total_missing = len(missing_items)
    for index, missing in enumerate(missing_items, start=1):
        progress_before = 10.0 + ((index - 1) / total_missing) * 35.0
        if progress_callback is not None:
            progress_callback(progress_before, f"Downloading data... {round(progress_before)}%")

        symbol = str(missing["symbol"])
        source = str(missing["source"])
        missing_range = missing.get("missing_range") if isinstance(missing.get("missing_range"), dict) else {}
        download_start = str((missing_range or {}).get("start") or start or "").strip() or None
        download_end = str((missing_range or {}).get("end") or end or "").strip() or None

        source_plan = _auto_download_source_plan(
            symbol=symbol,
            timeframe=normalized_timeframe,
            start=download_start,
            end=download_end,
        )
        for source_index, step in enumerate(source_plan, start=1):
            step_source = str(step.get("source") or source or "").strip().lower()
            step_start = str(step.get("start") or "").strip() or None
            step_end = str(step.get("end") or "").strip() or None
            if log_callback is not None:
                suffix = (
                    f" [{source_index}/{len(source_plan)}]"
                    if len(source_plan) > 1
                    else ""
                )
                coverage_note = (
                    " [coverage unknown: no configured vendor window covers this range]"
                    if str(step.get("coverage") or "") == "unknown"
                    else ""
                )
                log_callback(
                    (
                        f"Auto-download{suffix}: {symbol} {normalized_timeframe} via {step_source} "
                        f"({step_start or 'auto'} → {step_end or 'latest'}){coverage_note}"
                    )
                )
            _download_missing_ohlcv_data(
                symbol=symbol,
                timeframe=normalized_timeframe,
                start=step_start,
                end=step_end,
                source=step_source,
            )
        cache_manager.invalidate_cache(DATA_DIR, reason="auto-backtest-download")
        _invalidate_data_views_cache()
        _refresh_catalog()

        _verify_missing_download_coverage(
            symbol=symbol,
            timeframe=normalized_timeframe,
            start=start,
            end=end,
            log_callback=log_callback,
        )

        progress_after = 10.0 + (index / total_missing) * 35.0
        if progress_callback is not None:
            progress_callback(progress_after, f"Downloading data... {round(progress_after)}%")

def _ensure_backtest_data_availability(
    *,
    symbols: list[str],
    timeframe: str,
    start: str = "",
    end: str = "",
    progress_callback: Callable[[float, str], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    normalized_timeframe = normalize_timeframe(timeframe)
    symbol_list = [str(symbol or "").strip().upper() for symbol in symbols if str(symbol or "").strip()]
    if not symbol_list or not normalized_timeframe:
        return []

    # Legacy spellings (US100 -> NAS100) must resolve to the canonical names
    # the pipeline publishes, or the availability check, the download and the
    # post-download verify would each key on a different symbol (#488).
    from data_tools.dukascopy.convert import canonical_symbol

    deduped_symbols: list[str] = []
    seen_symbols: set[str] = set()
    for symbol in symbol_list:
        resolved = canonical_symbol(symbol) or symbol
        if resolved not in seen_symbols:
            seen_symbols.add(resolved)
            deduped_symbols.append(resolved)
    symbol_list = deduped_symbols

    missing_items = _collect_missing_backtest_data(
        symbol_list=symbol_list,
        timeframe=normalized_timeframe,
        start=start,
        end=end,
    )

    if not missing_items:
        return []

    _download_and_verify_missing_data(
        missing_items,
        normalized_timeframe=normalized_timeframe,
        start=start,
        end=end,
        progress_callback=progress_callback,
        log_callback=log_callback,
    )

    return missing_items

def _entry_size_bytes(entry: dict[str, Any]) -> int:
    raw_size = entry.get("size_bytes", 0)
    try:
        size = int(raw_size)
    except (TypeError, ValueError):
        size = 0

    if size > 0:
        return size

    path_value = Path(str(entry.get("path", "")))
    try:
        if path_value.exists():
            return int(path_value.stat().st_size)
    except OSError:
        return 0
    return 0

def _normalize_ohlcv_validation(
    validation_payload: dict[str, Any],
    warning_message: str | None,
    error_message: str | None,
) -> dict[str, Any]:
    """Normalize a catalog validation payload; an empty dict means 'omit'."""
    if not validation_payload and not warning_message and not error_message:
        return {}
    normalized_validation = dict(validation_payload)
    status = str(normalized_validation.get("status") or "").strip().lower()
    if status not in {"ok", "warning", "error"}:
        status = "ok"
    if status == "ok" and (warning_message or error_message):
        status = "warning"
    normalized_validation["status"] = status
    return normalized_validation

_ASSET_CLASS_CATEGORIES = {
    "equity": "Equities",
    "equities": "Equities",
    "stock": "Equities",
    "stocks": "Equities",
    "etf": "ETFs",
    "etfs": "ETFs",
    "forex": "Forex",
    "metals": "Metals",
    "metal": "Metals",
    "indices": "Indices",
    "index": "Indices",
    "idx": "Indices",
    "energy": "Energy",
    "crypto": "Crypto",
    "rates": "Rates",
    "earnings": "Earnings",
    "options": "Options",
}

_PREFERRED_ASSET_CLASS_ORDER = (
    "etf",
    "etfs",
    "index",
    "indices",
    "idx",
    "forex",
    "fx",
    "metals",
    "metal",
    "xauusd",
    "energy",
    "crypto",
    "rates",
    "options",
    "earnings",
)

_GENERIC_EQUITY_CLASSES = frozenset({"equity", "equities", "stock", "stocks"})

def _preferred_asset_class(values: list[str]) -> str:
    normalized = sorted({str(v).strip().lower() for v in values if str(v or "").strip()})
    if not normalized:
        return ""
    for preferred in _PREFERRED_ASSET_CLASS_ORDER:
        if preferred in normalized:
            return preferred
    # A class not yet in the preference list still beats a generic equity
    # label: "bond"+"equity" is a bond, not an equity (#514 pre-mortem).
    non_generic = [v for v in normalized if v not in _GENERIC_EQUITY_CLASSES]
    if non_generic:
        return non_generic[0]
    return normalized[0]

def _entry_source_key(
    record: dict[str, Any],
    entry_source_fallback: str,
) -> str:
    source = str(record.get("source") or "").strip()
    if source and source != DATA_MERGE_SENTINEL:
        return source
    parsed = ohlcv_store.parse_dataset_path(
        DATA_DIR, str(record.get("path") or "")
    )
    if parsed:
        return str(parsed[0])
    return entry_source_fallback or "unknown"

def _entry_source_details(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-source breakdown for a (possibly merged) OHLCV entry (#514).

    Each group carries that source's own date range, row count and a
    representative file path so a symbol present in several sources lists
    every source instead of collapsing into one "mixed" row.
    """
    raw_segments = entry.get("segments")
    records = (
        [segment for segment in raw_segments if isinstance(segment, dict)]
        if isinstance(raw_segments, list)
        else []
    )
    entry_source = str(entry.get("source") or "").strip()
    if entry_source == DATA_MERGE_SENTINEL:
        entry_source = ""

    if not records:
        file_paths = [
            str(path_value).strip()
            for path_value in (
                entry.get("files") if isinstance(entry.get("files"), list) else []
            )
            if str(path_value).strip()
        ]
        if not file_paths and str(entry.get("path") or "").strip():
            file_paths = [str(entry.get("path") or "").strip()]
        # Entry-level stats describe the whole (single-file) entry; only
        # attribute them when there is exactly one file to own them.
        attach_stats = len(file_paths) == 1
        records = [
            {
                "path": path_value,
                "source": entry_source,
                "asset_class": entry.get("asset_class"),
                "start": (
                    (entry.get("start") or entry.get("start_date"))
                    if attach_stats
                    else None
                ),
                "end": (
                    (entry.get("end") or entry.get("end_date"))
                    if attach_stats
                    else None
                ),
                "rows": entry.get("row_count", entry.get("rows")) if attach_stats else None,
                "size_bytes": entry.get("size_bytes") if attach_stats else None,
            }
            for path_value in file_paths
        ]

    groups: dict[str, dict[str, Any]] = {}
    for record in records:
        source_key = _entry_source_key(record, entry_source)
        group = groups.setdefault(
            source_key,
            {
                "source": source_key,
                "asset_class": "",
                "files": [],
                "rows_total": 0,
                "rows_seen": False,
                "start": None,
                "end": None,
                "size_bytes": 0,
            },
        )
        path_value = str(record.get("path") or "").strip()
        if path_value:
            group["files"].append(path_value)
        asset_class = str(record.get("asset_class") or "").strip().lower()
        if asset_class and asset_class != DATA_MERGE_SENTINEL and not group["asset_class"]:
            group["asset_class"] = asset_class
        rows_value = record.get("rows", record.get("row_count"))
        try:
            group["rows_total"] += max(int(rows_value), 0)
            group["rows_seen"] = True
        except (TypeError, ValueError):
            pass
        size_value = record.get("size_bytes")
        try:
            group["size_bytes"] += max(int(size_value), 0)
        except (TypeError, ValueError):
            pass
        start_value = record.get("start", record.get("start_date"))
        end_value = record.get("end", record.get("end_date"))
        if start_value and (group["start"] is None or str(start_value) < str(group["start"])):
            group["start"] = start_value
        if end_value and (group["end"] is None or str(end_value) > str(group["end"])):
            group["end"] = end_value

    details: list[dict[str, Any]] = []
    for source_key in sorted(groups):
        group = groups[source_key]
        files = sorted(set(group["files"]))
        detail: dict[str, Any] = {
            "source": source_key,
            "path": files[0] if files else "",
            "files": files,
            "file_count": len(files),
            "rows": group["rows_total"] if group["rows_seen"] else None,
            "start": group["start"],
            "end": group["end"],
            "size_mb": round(group["size_bytes"] / (1024 * 1024), 2),
        }
        if group["asset_class"]:
            detail["asset_class"] = group["asset_class"]
        details.append(detail)
    return details

def _aggregate_ohlcv_entry_payload(
    entry: dict[str, Any],
    *,
    include_category: bool = False,
    include_size_bytes: bool = False,
) -> dict[str, Any]:
    path_value = str(entry.get("path") or "")
    asset_class_values = [
        str(item).strip()
        for item in (
            entry.get("asset_classes")
            if isinstance(entry.get("asset_classes"), list)
            else []
        )
        if str(item).strip() and str(item).strip() != DATA_MERGE_SENTINEL
    ]
    asset_class = str(entry.get("asset_class") or "").strip().lower()
    if asset_class == DATA_MERGE_SENTINEL or (not asset_class and asset_class_values):
        asset_class = _preferred_asset_class(asset_class_values)
    category = (
        _ASSET_CLASS_CATEGORIES.get(asset_class) or _categorize_path(path_value)
    ) if include_category else ""
    start_value = entry.get("start") or entry.get("start_date")
    end_value = entry.get("end") or entry.get("end_date")
    size_bytes = _entry_size_bytes(entry)
    warning_message = _warning_message_from_entry(entry)
    error_message = str(entry.get("error") or "").strip() or None

    row_count_raw = entry.get("row_count", entry.get("rows"))
    try:
        row_count = int(row_count_raw) if row_count_raw is not None else None
    except (TypeError, ValueError):
        row_count = None

    files = [
        str(file_path).strip()
        for file_path in (entry.get("files") if isinstance(entry.get("files"), list) else [])
        if str(file_path).strip()
    ]
    if not files and path_value:
        files = [path_value]

    source_values = [
        str(item).strip()
        for item in (entry.get("sources") if isinstance(entry.get("sources"), list) else [])
        if str(item).strip() and str(item).strip() != DATA_MERGE_SENTINEL
    ]
    column_values = [
        str(item).strip()
        for item in (entry.get("columns") if isinstance(entry.get("columns"), list) else [])
        if str(item).strip()
    ]

    output_entry: dict[str, Any] = {
        "symbol": str(entry.get("symbol") or "Unknown"),
        "timeframe": normalize_timeframe(str(entry.get("timeframe") or "unknown")),
        "path": path_value,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "start": start_value,
        "end": end_value,
        "start_date": start_value,
        "end_date": end_value,
        "source": str(entry.get("source") or ""),
        "files": files,
        "file_count": len(files),
    }
    if row_count is not None:
        output_entry["row_count"] = row_count
    if source_values:
        output_entry["sources"] = sorted(set(source_values))
    if asset_class:
        output_entry["asset_class"] = asset_class
    if asset_class_values:
        output_entry["asset_classes"] = sorted(set(asset_class_values))
    source_details = _entry_source_details(entry)
    if len(source_details) > 1:
        output_entry["source_details"] = source_details
    if column_values:
        output_entry["columns"] = sorted(set(column_values))
    if include_size_bytes:
        output_entry["size_bytes"] = size_bytes

    if include_category:
        output_entry["category"] = category

    validation_payload = entry.get("validation")
    normalized_validation = _normalize_ohlcv_validation(
        validation_payload if isinstance(validation_payload, dict) else {},
        warning_message,
        error_message,
    )
    if normalized_validation:
        output_entry["validation"] = normalized_validation
    if warning_message:
        output_entry["warning_message"] = warning_message
        output_entry["validation_message"] = warning_message
    if error_message:
        output_entry["error"] = error_message
    if entry.get("repo"):
        output_entry["repo"] = True
    if entry.get("last_updated") is not None:
        output_entry["last_updated"] = entry.get("last_updated")

    segment_entries = sorted(
        [
            segment
            for segment in (entry.get("segments") if isinstance(entry.get("segments"), list) else [])
            if isinstance(segment, dict)
        ],
        key=lambda segment: str(segment.get("path") or ""),
    )
    include_segments = len(segment_entries) > 1 or any(
        str(segment.get("segment") or "").strip() for segment in segment_entries
    )
    if include_segments:
        output_entry["segments"] = segment_entries
        output_entry["segment_count"] = len(segment_entries)

    return output_entry

def _aggregate_symbol_timeframe_entries(
    entries: list[dict[str, Any]],
    *,
    include_category: bool = False,
    include_size_bytes: bool = False,
) -> list[dict[str, Any]]:
    logical_entries: list[dict[str, Any]] = []
    merged_entries = merge_ohlcv_entries([entry for entry in entries if isinstance(entry, dict)])
    logical_entries.extend(
        _aggregate_ohlcv_entry_payload(
            entry,
            include_category=include_category,
            include_size_bytes=include_size_bytes,
        )
        for entry in merged_entries
    )

    logical_entries.sort(
        key=lambda item: (
            str(item.get("category") or ""),
            str(item.get("symbol") or ""),
            str(item.get("timeframe") or ""),
            str(item.get("source") or ""),
            str(item.get("path") or ""),
        )
    )
    return logical_entries

def _run_backtest_process(
    *,
    task_id: str,
    handle: Any,
    cmd: list[str],
    env: dict[str, str],
    output_path: str,
    backtest_id: str,
    report_stage: Callable[..., None],
    watchdog_timed_out: threading.Event,
) -> tuple[Any, str, str, str]:
    """Launch the runner process and drain its stdout.

    Returns ``(proc, latest_message, output_path, backtest_id)``.
    """
    command_display = redact_text(" ".join(str(part) for part in cmd))
    _write_task_log_line(
        handle,
        task_id,
        f"[{_task_timestamp()}] Starting command: {command_display}",
        stream="task",
        source="backtest",
        ingest_task_progress=False,
    )

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=str(PROJECT_ROOT),
        env=env,
        text=True,
        bufsize=1,
        # Leads its own process group so _kill_process_group can signal the
        # whole tree without touching this process (see its docstring).
        start_new_session=True,
    )
    _update_task_fields(task_id, pid=proc.pid, process=proc)

    # Watchdog bounds the whole child lifetime: it fires even if a hung child
    # never closes stdout (a post-EOF proc.wait() timeout would never cover
    # that case). It must start BEFORE the stdout pump below — the pump only
    # returns at EOF, so starting it after would never watch a hung child.
    watchdog = threading.Thread(
        target=_monitor_backtest_process,
        args=(proc,),
        kwargs={
            "timeout_seconds": BACKTEST_WATCHDOG_TIMEOUT_SECONDS,
            "timed_out": watchdog_timed_out,
        },
        daemon=True,
        name=f"backtest-watchdog-{task_id}",
    )
    watchdog.start()

    latest_message = ""
    if proc.stdout is not None:
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\n")
            if line:
                _write_task_log_line(
                    handle,
                    task_id,
                    line,
                    stream="stdout",
                    source="backtest",
                    ingest_task_progress=False,
                )
            outcome = _consume_backtest_line(
                line,
                output_path=output_path,
                backtest_id=backtest_id,
            )
            if outcome is None:
                continue
            parsed_message, stage, output_path, backtest_id = outcome
            latest_message = parsed_message
            if stage is not None:
                percent, message = stage
                report_stage(handle, percent=percent, message=message)
            if output_path or backtest_id:
                _update_task_fields(
                    task_id,
                    output_path=output_path or None,
                    backtest_id=backtest_id or None,
                )
    return proc, latest_message, output_path, backtest_id

def _prepare_backtest_runner_data(
    *,
    task_id: str,
    handle: Any,
    symbols: list[str],
    timeframe: str,
    start: str,
    end: str,
    report_stage: Callable[..., None],
    report_download_phase: Callable[[float, str], None],
) -> None:
    """Ensure OHLCV availability, then report the running-backtest stage."""
    _set_task_status(task_id, "running")
    _running_jobs[task_id]["status"] = "running"
    report_stage(handle, percent=10.0, message="Loading market data...")

    missing_downloads = _ensure_backtest_data_availability(
        symbols=symbols,
        timeframe=timeframe,
        start=start,
        end=end,
        progress_callback=report_download_phase,
        log_callback=lambda message: _write_task_log_line(
            handle,
            task_id,
            f"[{_task_timestamp()}] {message}",
            stream="task",
            source="backtest",
            ingest_task_progress=False,
        ),
    )
    if missing_downloads:
        report_stage(handle, percent=45.0, message="Downloading data... 45%")
    report_stage(handle, percent=45.0, message="Running backtest... 45%")

def _consume_backtest_line(
    line: str,
    *,
    output_path: str,
    backtest_id: str,
) -> tuple[str, tuple[float, str] | None, str, str] | None:
    """Parse one runner stdout line.

    Returns ``(message, stage, output_path, backtest_id)`` or ``None`` when the
    line carries no usable message.
    """
    parsed_message = _backtest_runner_log_message(line)
    if not parsed_message:
        return None
    stage = _backtest_runner_stage(parsed_message)
    if parsed_message.lower().startswith("saved to:"):
        output_path, backtest_id = _update_saved_backtest(
            parsed_message[len(SAVED_TO_PREFIX):].strip(),
            output_path,
            backtest_id,
        )
    return parsed_message, stage, output_path, backtest_id

def _backtest_runner_log_message(raw_line: str) -> str:
    text = str(raw_line or "").strip()
    if not text:
        return ""
    try:
        payload_json = json.loads(text)
    except json.JSONDecodeError:
        return text

    if isinstance(payload_json, dict):
        message = payload_json.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    return text

def _backtest_runner_stage(message: str) -> tuple[float, str] | None:
    normalized = message.lower()
    if normalized.startswith("progress:"):
        payload = message.split(":", 2)
        if len(payload) == 3:
            try:
                percent = float(payload[1])
            except ValueError:
                return None
            progress_message = payload[2].strip() or "Running backtest..."
            scaled = 45.0 + (max(0.0, min(percent, 100.0)) * 0.55)
            if progress_message:
                return (scaled, f"Running backtest... {round(scaled)}%")
            return (scaled, "Running backtest...")
        return None
    if "auto-detected date range" in normalized:
        return (50.0, "Running backtest... 50%")
    if "starting command:" in normalized:
        return (52.0, "Running backtest... 52%")
    if "running backtest:" in normalized:
        return (58.0, "Running backtest... 58%")
    if "result:" in normalized and "trades" in normalized:
        return (82.0, "Processing trades...")
    if normalized.startswith("result:"):
        return (90.0, "Calculating statistics...")
    if normalized.startswith(SAVED_TO_PREFIX):
        return (96.0, SAVING_RESULTS_MESSAGE)
    return None

def _log_safe(value: object) -> str:
    """Sanitize user-controlled values before writing them to logs (S5145)."""
    text = str(value)
    return "".join(ch if ch.isprintable() else "?" for ch in text)

def _internal_error_detail(exc: Exception, operation: str) -> str:
    error_id = uuid.uuid4().hex
    logger.exception(
        "%s failed",
        operation,
        extra={"data": {"operation": operation, "error_id": error_id, "error": str(exc)}},
    )
    return f"Internal server error (error_id={error_id})"

def _public_value_error_detail(exc: Exception) -> str:
    return redact_text(str(exc))[:300]

def _execution_risk_value(
    row: dict[str, Any], metadata: dict[str, Any], field: str
) -> float | None:
    """Prefer the execution row's risk value; fall back to signal metadata."""
    row_value = row.get(field)
    if row_value is not None:
        return _safe_float(row_value)
    metadata_value = metadata.get(field)
    if metadata_value is not None:
        return _safe_float(metadata_value)
    return None

async def _live_trades_payload(account_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_build_live_trades_payload, account_id)

def _build_live_trades_payload(account_id: str) -> dict[str, Any]:
    deployments = list_live_deployments_for_account(account_id)
    deployment_ids = _deployment_ids_for_account(account_id, deployments)
    rows = list_live_signal_executions_for_deployments(deployment_ids)
    # #784: the client-side P&L walks need the same pip-value rule the stats
    # endpoint applies, so the payload carries the per-fill stored value and
    # whether this account's broker requires it.
    broker = _live_stats.get_live_account_broker(account_id)
    pip_value_required = _live_stats.pip_value_required_for_broker(broker)
    trades = _live_stats.remembered(
        rows,
        ("trades payload", account_id, broker),
        lambda: _live_trades_from_rows(account_id, rows, broker),
    )
    return {
        "account_id": account_id,
        "deployment_ids": deployment_ids,
        # A new list: the rows in it are shared with later answers.
        "trades": list(trades),
        "pip_value_required": pip_value_required,
    }

def _live_trades_from_rows(
    account_id: str, rows: list[dict[str, Any]], broker: str | None
) -> list[dict[str, Any]]:
    # #799: the same round-trip walk the stats endpoint uses also yields what
    # each fill's closing part realized, so the Live pages show realized PnL
    # instead of a second client-side calculation (and broker-side closes are
    # priced like any other closing fill).
    realized = _live_stats.calculate_realized_live_pnl(
        rows,
        pip_value_required=_live_stats.pip_value_required_for_broker(broker),
        per_deployment=_live_stats.deployment_books_for_broker(broker),
    )

    trades: list[dict[str, Any]] = []
    for row in rows:
        fill_realized = realized.fill_realized.get(
            id(row), _live_stats.FillRealizedPnl(None)
        )
        signal_metadata = row.get("signal_metadata")
        metadata = signal_metadata if isinstance(signal_metadata, dict) else {}
        signal_iso, signal_unix = _serialize_live_timestamp(row.get("signal_timestamp"))
        execution_iso, execution_unix = _serialize_live_timestamp(row.get("execution_timestamp"))
        trades.append(
            {
                "signal_id": str(row.get("signal_id", "")),
                "execution_id": str(row.get("execution_id", "")),
                "deployment_id": row.get("deployment_id", ""),
                "account_id": account_id,
                "symbol": row.get("symbol", ""),
                "action": row.get("action", ""),
                # _optional_float: a missing/corrupt price or size is unknown,
                # and a NaN here would reach JSONResponse and 500 (G22).
                "theoretical_price": _optional_float(row.get("theoretical_price")),
                # None is "no usable price" (#124, review of #143), never a fill at 0.0.
                "actual_price": _optional_float(row.get("actual_price")),
                "actual_price_observed": row.get("actual_price_observed"),
                "slippage": _optional_float(row.get("slippage")),
                "slippage_bps": _optional_float(row.get("slippage_bps")),
                # #134: the slippage split a later SlippageModel (#130) fits
                # against. Each is None independently when its inputs are
                # missing; quote_snapshot_missing flags a fill whose signal
                # carries no usable quote snapshot - never silently zero.
                "signal_delay_bps": _optional_float(row.get("signal_delay_bps")),
                "execution_slippage_bps": _optional_float(
                    row.get("execution_slippage_bps")
                ),
                "spread_bps": _optional_float(row.get("spread_bps")),
                "quote_snapshot_missing": bool(row.get("quote_snapshot_missing")),
                "quote_bid": _optional_float(row.get("quote_bid")),
                "quote_ask": _optional_float(row.get("quote_ask")),
                "quote_price": _optional_float(row.get("quote_price")),
                "quote_time": _serialize_live_timestamp(row.get("quote_time"))[0]
                or None,
                "quote_source": row.get("quote_source"),
                "order_type": row.get("order_type"),
                "requested_qty": _optional_float(row.get("requested_qty")),
                "producer_at": _serialize_live_timestamp(row.get("producer_at"))[0]
                or None,
                "message_received_at": (
                    _serialize_live_timestamp(row.get("message_received_at"))[0] or None
                ),
                "order_submitted_at": (
                    _serialize_live_timestamp(row.get("order_submitted_at"))[0] or None
                ),
                "broker_ack_at": _serialize_live_timestamp(row.get("broker_ack_at"))[0]
                or None,
                "filled_qty": _optional_float(row.get("filled_qty")),
                # #784: NULL stays null - "no trusted scale", not 1.0.
                "pip_value": _optional_float(row.get("pip_value")),
                # #799: realized PnL of the closed part of this fill in account
                # currency; null for opening/adds and when unknown (the reason
                # names the cause). Where the stats endpoint reports a
                # total_pnl, it is their sum rounded to two decimals.
                "realized_pnl": fill_realized.realized_pnl,
                "realized_pnl_missing_reason": fill_realized.missing_reason,
                "realized_outcome": fill_realized.outcome,
                "position_size": _execution_risk_value(row, metadata, "position_size"),
                "risk_amount": _execution_risk_value(row, metadata, "risk_amount"),
                "risk_percent": _execution_risk_value(row, metadata, "risk_percent"),
                "exit_reason": (
                    str(row.get("exit_reason")).strip()
                    if row.get("exit_reason") not in (None, "")
                    else None
                ),
                # None is "fee not known yet" (#124), never a zero fee; a
                # corrupt stored value is unknown too, not a measured $0 (G22).
                "commission": _known_commission(row.get("commission")),
                "signal_timestamp": signal_iso,
                "signal_time": signal_unix,
                "execution_timestamp": execution_iso,
                "execution_time": execution_unix,
                "broker_order_id": row.get("broker_order_id", ""),
                "signal_metadata": metadata,
            }
        )
    return trades

async def _live_signals_payload(account_id: str, *, limit: int = 200) -> dict[str, Any]:
    deployments = await asyncio.to_thread(list_live_deployments_for_account, account_id)
    deployment_ids = _deployment_ids_for_account(account_id, deployments)
    rows = await asyncio.to_thread(
        list_live_signals_for_deployments,
        deployment_ids,
        limit=limit,
    )

    signals: list[dict[str, Any]] = []
    for row in rows:
        metadata = row.get("signal_metadata")
        signal_metadata = metadata if isinstance(metadata, dict) else {}
        signal_iso, signal_unix = _serialize_live_timestamp(row.get("signal_timestamp"))
        execution_iso, execution_unix = _serialize_live_timestamp(row.get("execution_timestamp"))
        raw_source = str(row.get("source") or signal_metadata.get("source") or "internal").lower()
        if raw_source.startswith("discord"):
            source = "discord"
        elif raw_source == "broker_close":
            # A close the broker made (#144): not an entry of ours, so it gets
            # its own label rather than reading as an internal signal. Its
            # theoretical_price is 0.0 by construction - the marker price is the
            # fill's actual_price, which the row already carries.
            source = "broker_close"
        else:
            source = "internal"
        status = _signal_status_from_row(row)
        waiting_seconds = (
            _waiting_countdown(signal_metadata, signal_unix)
            if status == "Waiting"
            else None
        )
        if status == "Waiting" and waiting_seconds is not None and waiting_seconds <= 0:
            status = "Pending"
        raw_message = signal_metadata.get("discord_content")
        signals.append(
            {
                "signal_id": str(row.get("signal_id") or ""),
                "deployment_id": str(row.get("deployment_id") or ""),
                "symbol": str(row.get("symbol") or ""),
                "action": str(row.get("action") or ""),
                "status": status,
                "source": source,
                "execution_id": (
                    str(row.get("execution_id") or "")
                    if row.get("execution_id") is not None
                    else None
                ),
                "signal_timestamp": signal_iso,
                "signal_time": signal_unix,
                "execution_timestamp": execution_iso,
                "execution_time": execution_unix,
                "theoretical_price": _safe_float(row.get("theoretical_price"), 0.0),
                "actual_price": (
                    _safe_float(row.get("actual_price"))
                    if row.get("actual_price") is not None
                    else None
                ),
                "filled_qty": (
                    _safe_float(row.get("filled_qty"))
                    if row.get("filled_qty") is not None
                    else None
                ),
                "commission": _known_commission(row.get("commission")),
                "broker_order_id": (
                    str(row.get("broker_order_id") or "")
                    if row.get("broker_order_id") is not None
                    else None
                ),
                "signal_metadata": signal_metadata,
                "raw_message": str(raw_message).strip() if raw_message else None,
                "waiting_for_candle_close": bool(
                    signal_metadata.get("wait_for_candle_close")
                    or signal_metadata.get("wait_candle_close")
                ),
                "waiting_countdown_seconds": waiting_seconds,
            }
        )

    return {
        "account_id": account_id,
        "deployment_ids": deployment_ids,
        "signals": signals,
    }

async def _live_positions_payload(account_id: str) -> dict[str, Any]:
    account = await asyncio.to_thread(get_live_account, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Live account not found")
    if account.broker != "alpaca":
        raise HTTPException(
            status_code=400,
            detail="Live positions endpoint currently supports only Alpaca accounts",
        )

    credentials = resolve_alpaca_credentials(
        account_id=account.id,
        broker_login=account.broker_login,
    )
    if credentials is None:
        raise HTTPException(status_code=400, detail="Missing Alpaca credentials for account")
    api_key, secret_key, paper = credentials

    adapter = AlpacaLiveAdapter(
        api_key=api_key,
        secret_key=secret_key,
        paper=paper,
        account_id=account.id,
    )
    rows = await adapter.get_positions()
    positions = [
        {
            "symbol": str(row.get("symbol") or ""),
            # _optional_float, not _safe_float: an absent or corrupt value is
            # unknown, not a measured 0.00 — and a NaN would reach JSONResponse
            # and 500 the endpoint (G22).
            "qty": _optional_float(row.get("qty")),
            "entry_price": _optional_float(row.get("entry_price")),
            "current_price": _optional_float(row.get("current_price")),
            # _optional_float, not _safe_float: an absent unrealized P&L is
            # unknown, not a measured 0.0 — the viewer header must be able to
            # say "one open position is unpriced" instead of understating the
            # total (G22).
            "unrealized_pnl": _optional_float(row.get("unrealized_pnl")),
        }
        for row in rows
    ]
    return {"account_id": account_id, "positions": positions}

def _log_entry_level_search_predicate(
    level: str,
    search: str,
) -> Callable[[str, dict[str, Any] | None], bool] | None:
    level_filter = legacy_viewer._normalize_log_levels(level)
    query = search.lower() if search else ""
    if not level_filter and not query:
        return None

    def matches(safe_line: str, payload: dict[str, Any] | None) -> bool:
        if query and query not in safe_line.lower():
            return False
        if not level_filter:
            return True
        entry_level = legacy_viewer._extract_log_level(safe_line, payload)
        return entry_level in level_filter

    return matches

_DUKASCOPY_SOURCE_ALIASES = frozenset({"jforex"})

def _normalize_download_source(source: object) -> str:
    """Collapse retired download-source spellings to the canonical name.

    "jforex" is the retired spelling of the same Dukascopy dataset; every
    request-prep, keying and recovery path routes it through the in-repo
    pipeline (#488).
    """
    normalized = str(source or "").strip().lower()
    return "dukascopy" if normalized in _DUKASCOPY_SOURCE_ALIASES else normalized

@dataclass(frozen=True)
class _PreparedDownloadRequest:
    source: str
    symbols: str
    timeframes: str
    start: str
    end: str
    offer_side: str
    merge_tick: bool
    merge_s1: bool
    batch_size: int
    pause_ms: int
    query_timeout_seconds: int
    symbol_list: list[str]
    timeframe_list: list[str]

def _validate_download_limits(request: _PreparedDownloadRequest) -> None:
    if request.batch_size < 1 or request.batch_size > 50:
        raise HTTPException(status_code=400, detail="batch_size must be between 1 and 50")
    if request.pause_ms < 0 or request.pause_ms > 60000:
        raise HTTPException(status_code=400, detail="pause_ms must be between 0 and 60000")
    if request.source == "dukascopy" and (
        request.query_timeout_seconds < 30
        or request.query_timeout_seconds > legacy_viewer.MAX_DATA_QUERY_TIMEOUT_SECONDS
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "query_timeout_seconds must be between 30 and "
                f"{int(legacy_viewer.MAX_DATA_QUERY_TIMEOUT_SECONDS)}"
            ),
        )
    if request.source == "dukascopy":
        _validate_dukascopy_download_scope(request)

def _validate_dukascopy_download_scope(request: _PreparedDownloadRequest) -> None:
    """Pipeline-specific request checks for ``source == "dukascopy"`` (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline
    from data_tools.dukascopy.convert import (
        TICK_TIMEFRAMES,
        canonical_symbol,
        platform_timeframe_spelling,
    )

    # Requests carry genesis spellings (m1, h1, ...); compare in
    # platform-token space against the pipeline whitelist so a new
    # timeframe cannot drift out of sync with the spelling map. Unknown
    # spellings still fail loudly here.
    unsupported = sorted(
        timeframe
        for timeframe in request.timeframe_list
        if platform_timeframe_spelling(timeframe)
        not in dukascopy_pipeline.TIMEFRAME_WHITELIST
    )
    if unsupported:
        supported = sorted(
            {
                _normalize_dukascopy_genesis_timeframe(platform)
                for platform in dukascopy_pipeline.TIMEFRAME_WHITELIST
            }
        )
        raise HTTPException(
            status_code=400,
            detail=(
                "Dukascopy pipeline downloads support timeframes "
                + ", ".join(supported)
                + "; got unsupported: "
                + ", ".join(unsupported)
            ),
        )
    # Tick/s1 scopes fetch hourly bi5 files; without an explicit start the
    # pipeline would pull every tick hour since the instrument's first tick
    # — years of data. Refuse at the boundary with a clear 400 (#488).
    tick_platform_tokens = {
        ohlcv_store.platform_timeframe(token) for token in TICK_TIMEFRAMES
    }
    requests_tick = any(
        platform_timeframe_spelling(timeframe) in tick_platform_tokens
        for timeframe in request.timeframe_list
    )
    if requests_tick and not str(request.start or "").strip():
        raise HTTPException(
            status_code=400,
            detail=(
                "tick/s1 downloads require an explicit start date; "
                "without one the fetch covers every hourly tick file "
                "since the instrument's first tick"
            ),
        )
    # Symbols the pipeline cannot fetch must fail at the request
    # boundary, not inside the download subprocess (#488).
    unserved = sorted(
        {
            symbol
            for symbol in request.symbol_list
            if canonical_symbol(symbol) is None
        }
    )
    if unserved:
        raise HTTPException(
            status_code=400,
            detail=(
                "Dukascopy pipeline does not serve symbol(s): "
                + ", ".join(unserved)
            ),
        )
    # The pipeline's date parser accepts ISO datetimes as well as dates;
    # reject malformed values here so the request fails with 400 instead
    # of crashing the task.
    for label, value in (("start", request.start), ("end", request.end)):
        text = str(value or "").strip()
        if not text:
            continue
        try:
            datetime.fromisoformat(text)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"{label} must be an ISO date (YYYY-MM-DD)",
            ) from exc
    # The pipeline clamps ``end`` to the last complete UTC day internally;
    # a ``start`` beyond it can never be served, so refuse it here with a
    # clear 400 instead of a failed download task (#488).
    start_day = _iso_date_or_none(request.start)
    last_complete = dukascopy_pipeline.last_complete_utc_day()
    if start_day is not None and start_day > last_complete:
        raise HTTPException(
            status_code=400,
            detail=(
                f"start {request.start} is after the last complete UTC day "
                f"({last_complete.isoformat()}); Dukascopy has published "
                "no data beyond it"
            ),
        )

def _iso_date_or_none(value: object) -> date | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
    # Match pipeline._parse_date: aware datetimes resolve to the UTC day,
    # not the wall-clock day (#488).
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.date()

def _dukascopy_genesis_violations(
    request: _PreparedDownloadRequest, genesis_index: dict[str, dict[str, str]]
) -> dict[str, str]:
    """``{symbol/timeframe: genesis}`` pairs the request start precedes."""
    from data_tools.dukascopy.convert import canonical_symbol

    # Compare parsed dates, not strings: request.start may be an ISO datetime
    # and genesis keys are zero-padded dates, so lexical order can disagree
    # with chronological order (#488).
    request_start = _iso_date_or_none(request.start)
    too_early: dict[str, str] = {}
    for symbol in request.symbol_list:
        # The genesis index is keyed by canonical names; legacy spellings
        # (US100 -> NAS100) must resolve before the lookup or the guard is
        # silently skipped (#488).
        canonical = canonical_symbol(symbol)
        if canonical is None:
            continue
        symbol_data = genesis_index.get(canonical, {})
        for timeframe in request.timeframe_list:
            genesis = symbol_data.get(timeframe)
            if not genesis:
                continue
            genesis_day = _iso_date_or_none(genesis)
            precedes = (
                request_start < genesis_day
                if request_start is not None and genesis_day is not None
                else request.start < genesis
            )
            if precedes:
                too_early[f"{symbol}/{timeframe}"] = genesis
    return too_early

def _validate_download_genesis(request: _PreparedDownloadRequest) -> None:
    if request.source != "dukascopy" or not request.start:
        return

    genesis_index = _load_dukascopy_genesis()
    too_early = _dukascopy_genesis_violations(request, genesis_index)
    if not too_early:
        return

    details = ", ".join(
        f"{symbol_tf} >= {genesis}" for symbol_tf, genesis in sorted(too_early.items())
    )
    raise HTTPException(
        status_code=400,
        detail=f"Start date {request.start} precedes Dukascopy genesis for: {details}",
    )

def _dukascopy_download_command(request: _PreparedDownloadRequest) -> list[str]:
    """Pipeline command for a manual Dukascopy download (#488).

    Runs ``python -m data_tools.dukascopy update`` against DATA_DIR *without*
    ``--upload``: only the weekly cron mirrors the dataset to R2. The pipeline
    fetches bi5, stores two-sided bid/ask M1 and rebuilds the requested
    candle timeframes from M1; ``tick``/``s1`` come from the hourly tick
    feed as monthly segment files. Offer side, merge flags, batch/pause do
    not appear here — the published layout is always two-sided.
    """
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    cmd = [
        sys.executable,
        "-u",
        "-m",
        "data_tools.dukascopy",
        "update",
        "--data-dir",
        str(DATA_DIR),
        "--symbols",
        ",".join(request.symbol_list),
        "--timeframes",
        ",".join(request.timeframe_list),
    ]
    if request.start:
        cmd.extend(["--start", request.start])
    # The UI end date is inclusive; the pipeline fetch window is exclusive.
    # Clamp it to the last complete UTC day here too so the recorded command
    # matches what the pipeline will actually fetch — today's bi5 files are
    # still unpublished (#488).
    end = request.end or None
    end_day = _iso_date_or_none(end)
    last_complete = dukascopy_pipeline.last_complete_utc_day()
    if end_day is not None and end_day > last_complete:
        end = last_complete.isoformat()
    exclusive_end = dukascopy_pipeline.exclusive_end_for_inclusive(end)
    if exclusive_end:
        cmd.extend(["--end", exclusive_end])
    return cmd

def _start_dukascopy_download(
    task_id: str,
    request: _PreparedDownloadRequest,
    *,
    name: str,
    description: str,
) -> dict[str, Any]:
    cmd = _dukascopy_download_command(request)
    request_key = _download_request_key_for_source(
        {
            "source": "dukascopy",
            "symbols": request.symbol_list,
            "timeframes": request.timeframe_list,
            "start": request.start or None,
            "end": request.end or None,
        }
    )
    result = _start_singleflight_download(
        task_id,
        request_key,
        _LEGACY_START_DATA_TASK,
        cmd,
        total_items=max(len(request.symbol_list), 1),
        name=name,
        description=description,
        source="dukascopy",
    )
    if not result.get("coalesced"):
        _apply_recovery_data_metadata(
            task_id,
            command=[str(part) for part in cmd],
            downloader="dukascopy",
            task_spec=_download_task_spec(request),
            symbols=request.symbol_list,
            timeframes=request.timeframe_list,
            start=request.start or None,
            end=request.end or None,
            offer_side=request.offer_side,
            price_type=request.offer_side,
            merge_tick=request.merge_tick,
            merge_s1=request.merge_s1,
            batch_size=request.batch_size,
            pause_ms=request.pause_ms,
            query_timeout_seconds=request.query_timeout_seconds,
        )
    return result

def _generic_download_command(request: _PreparedDownloadRequest) -> list[str]:
    module_names = {
        "yfinance": "data_tools.downloaders.yfinance_dl",
        "huggingface": "data_tools.downloaders.huggingface_dl",
        "alpaca": "data_tools.downloaders.alpaca_dl",
    }
    if request.source == "dolthub":
        # Full-dataset update only: no symbol/timeframe/date flags exist, so
        # the request key collapses all DoltHub downloads into one
        # single-flight slot (see `_download_request_key_for_source`, #157).
        return [sys.executable, "-u", "-m", "data_tools.dolthub_manager", "update"]
    if request.source not in module_names:
        raise HTTPException(status_code=400, detail="Unknown source")

    cmd = [
        sys.executable,
        "-u",
        "-m",
        module_names[request.source],
        "--symbols",
        request.symbols,
        "--timeframes",
        request.timeframes,
    ]
    if request.start:
        cmd.extend(["--start", request.start])
    if request.end:
        cmd.extend(["--end", request.end])
    return cmd

def _start_generic_download(
    task_id: str,
    request: _PreparedDownloadRequest,
    *,
    name: str,
    description: str,
) -> dict[str, Any]:
    cmd = _generic_download_command(request)
    result = _start_data_task(
        task_id,
        cmd,
        total_items=max(len(request.symbol_list) * len(request.timeframe_list), 1),
        name=name,
        description=description,
        source=request.source,
    )
    if not result.get("coalesced"):
        _apply_recovery_data_metadata(
            task_id,
            command=[str(part) for part in cmd],
            downloader=request.source,
            task_spec=_download_task_spec(request),
            symbols=request.symbol_list,
            timeframes=request.timeframe_list,
            start=request.start or None,
            end=request.end or None,
        )
    return result

