"""trading-platform viewer backend (FastAPI app, middleware, startup).

Routes live in ``viewer/routers/``; shared helpers in ``viewer/http_helpers.py``
(split from this module, improvement-run proposal S07 part 3 — pure move).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv
from fastapi import (
    FastAPI,
    Request,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from starlette.middleware.gzip import GZipMiddleware

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
os.environ.setdefault("PYNE_SAVE_SCRIPT_TOML", "0")
from shared.constants import (
    DATA_DIR as RESOLVED_DATA_DIR,
)
from shared.constants import (
    LOG_DIR as RESOLVED_LOG_DIR,
)

DATA_DIR = RESOLVED_DATA_DIR
os.environ.setdefault("DATA_DIR", str(DATA_DIR))
os.environ.setdefault("TRADING_DATA_DIR", str(DATA_DIR))
LOG_DIR = RESOLVED_LOG_DIR
os.environ.setdefault("LOG_DIR", str(LOG_DIR))

from live_runner.kill_switch import (
    kill_switch_payload,  # noqa: F401 - resolved via viewer.main by viewer.live_control
    read_kill_switch_state,
)
from live_runner.promotion import (
    enforce_promotion_gate,  # noqa: F401 - resolved via viewer.main by viewer.live_control
    is_real_money,  # noqa: F401 - resolved via viewer.main by viewer.live_control
)
from runner.promotion_gate import (
    StrategyNotPromotedError,  # noqa: F401 - resolved via viewer.main by viewer.live_control
)
from shared.database import (
    ENTRIES_HALT_SETTINGS_KEY,  # noqa: F401 - resolved via viewer.main by viewer.live_control
    ensure_live_account,  # noqa: F401 - resolved via viewer.main by viewer.live_control
    entries_halt_marker_is_halted,  # noqa: F401 - resolved via viewer.main by viewer.live_control
    get_live_account,
    get_live_kill_switch_state,  # noqa: F401 - resolved via viewer.main by viewer.live_control
    init_db,
    list_background_task_records,
    list_backtest_ids,  # noqa: F401 - monkeypatch target for the shared viewer_client fixture
    list_live_accounts,
    list_live_deployment_submission_claims,
    mark_background_tasks_interrupted,
    migrate_json_to_sqlite,
    record_live_control_audit,  # noqa: F401 - resolved via viewer.main by viewer.live_control
    upsert_background_task_record,
    utcnow_naive,  # noqa: F401 - resolved via viewer.main by viewer.live_control
)
from shared.logging import ensure_log_dir, redact_text, redact_value
from shared.sentry import initialize_sentry
from viewer import core as legacy_viewer
from viewer import http_helpers as _vh
from viewer.http_helpers import logger
from viewer.routers import (
    backtests,
    data,
    live,
    logs,
    optimizations,
    portfolios,
    services,
    strategies,
    symbols,
    tasks,
    verification,
    ws,
)
from viewer.routers.portfolios import (
    _load_portfolio_payload,
    _upsert_portfolio_meta_cache_from_payload,
)
from viewer.utils import safe_float as _safe_float

initialize_sentry(
    "viewer",
    integrations=[
        StarletteIntegration(),
        FastApiIntegration(),
    ],
)
PARQUET_SUFFIX = ".parquet"
_STATIC_ASSET_SUFFIXES = {
    ".js",
    ".mjs",
    ".css",
    ".map",
    ".json",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".webp",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".txt",
    ".xml",
    ".webmanifest",
}
LOGS_DIR = _vh.LOG_DIR
SUPPORTED_LLM_PROVIDER_NAMES = _vh.legacy_viewer.SUPPORTED_LLM_PROVIDER_NAMES
_scan_ohlcv_filesystem = _vh.legacy_viewer._scan_ohlcv_filesystem
_LEGACY_SNAPSHOT_TASK = _vh._snapshot_task
def _run_background_job(job):
    """Schedule the blocking callable ``job`` on the daemon-thread prewarm pool.

    Startup cache prewarms fan out into blocking database scans (equity/backtest
    metadata loads, payload rebuilds). ``asyncio.to_thread`` uses the loop's
    default executor, and closing the loop joins that executor with
    ``wait=True`` — so an event-loop shutdown (e.g. a ``TestClient`` lifespan
    exit, or uvicorn draining) blocks until every in-flight blocking scan
    finishes, which can be unbounded on a populated database. Routing these
    fire-and-forget cache warmers at ``viewer.state._DaemonThreadPoolExecutor`` decouples
    shutdown from both the loop's default executor and the interpreter-exit
    thread join.

    ``job`` is a plain synchronous callable (not a coroutine factory). A worker
    cut off at teardown is acceptable for the jobs routed here: the cache warmers
    only leave a cold cache, and the JSON→SQLite migration is idempotent on
    startup (``migrate_json_to_sqlite(skip_existing=True)`` skips rows already
    written), so an interrupted migration simply resumes on the next boot. Do
    **not** route a non-resumable durable write here — a worker killed
    mid-instruction would leave partial persistent state the next boot cannot
    reconcile.
    """
    return asyncio.get_running_loop().run_in_executor(
        _vh._viewer_state._BACKGROUND_PREWARM_EXECUTOR, job
    )
async def _run_background_job_async(job):
    return await _run_background_job(job)
def _run_json_to_sqlite_migration() -> None:
    with _vh._viewer_state._JSON_MIGRATION_STATUS_LOCK:
        if _vh._viewer_state._JSON_MIGRATION_STATUS in {"running", "completed"}:
            return
        _vh._viewer_state._JSON_MIGRATION_STATUS = "running"
    try:
        summary = migrate_json_to_sqlite()
        logger.info(
            "Startup JSON→SQLite migration finished",
            extra={"data": {"summary": summary}},
        )
        with _vh._viewer_state._JSON_MIGRATION_STATUS_LOCK:
            _vh._viewer_state._JSON_MIGRATION_STATUS = "completed"
    except Exception as exc:
        with _vh._viewer_state._JSON_MIGRATION_STATUS_LOCK:
            _vh._viewer_state._JSON_MIGRATION_STATUS = "failed"
        logger.warning("Startup JSON→SQLite migration failed: %s", exc)
async def _prewarm_data_views_background() -> None:
    try:
        await _run_background_job(_prewarm_data_views_once)
    except Exception as exc:
        logger.warning("Data views prewarm failed: %s", exc)
async def _prewarm_live_accounts_background() -> None:
    try:
        await _run_background_job(
            lambda: _vh._cached_live_accounts_payload(force_refresh=True)
        )
    except Exception as exc:
        logger.warning("Live accounts prewarm failed: %s", exc)
async def _prewarm_strategies_background() -> None:
    try:
        await _run_background_job(lambda: _vh._cached_strategies_payload(force_refresh=True))
    except Exception as exc:
        logger.warning("Strategies prewarm failed: %s", exc)
async def _prewarm_backtest_metadata_background() -> None:
    try:
        count = await _run_background_job(_vh._refresh_backtest_meta_cache)
        logger.info("Backtest metadata cache warmed (%s items)", count)
    except Exception as exc:
        logger.warning("Backtest metadata prewarm failed: %s", exc)
async def _prewarm_portfolio_metadata_background() -> None:
    try:
        count = await _run_background_job(_vh._refresh_portfolio_meta_cache)
        logger.info("Portfolio metadata cache warmed (%s items)", count)
    except Exception as exc:
        logger.warning("Portfolio metadata prewarm failed: %s", exc)
async def _prewarm_tasks_cache_background() -> None:
    try:
        count = await _run_background_job(lambda: _vh._hydrate_task_cache_once(True))
        logger.info("Task cache warmed (%s items)", count)
    except Exception as exc:
        logger.warning("Task cache prewarm failed: %s", exc)
_RECOVERY_OPERATIONS = _vh._task_recovery.RECOVERY_OPERATIONS
_BacktestRecoveryParameters = _vh._task_recovery.BacktestRecoveryParameters
_BacktestRecoverySpec = _vh._task_recovery.BacktestRecoverySpec
_DataRecoverySpec = _vh._task_recovery.DataRecoverySpec
_recovery_spec = _vh._task_recovery.recovery_spec
_recovery_backtest_spec = _vh._task_recovery.recovery_backtest_spec
_queue_unrecoverable_task = _vh._task_recovery.queue_unrecoverable_task
_resume_interrupted_tasks = _vh._task_recovery.resume_interrupted_tasks
_resume_interrupted_downloader_task = _vh._task_recovery.resume_interrupted_downloader_task
@asynccontextmanager
async def lifespan(app: FastAPI):
    # ``get_logger`` creates the file lazily now (G28); uvicorn imports this
    # module to start the service, so ``ensure_log_dir`` runs here at startup
    # instead of at import. Sentry stays at import time (web integrations must
    # patch route/middleware construction, which happens before lifespan).
    ensure_log_dir()
    await asyncio.to_thread(init_db)
    await asyncio.to_thread(_recover_maintenance_deletes)
    json_migration_task = asyncio.create_task(
        _run_background_job_async(_run_json_to_sqlite_migration)
    )
    data_views_prewarm_task = asyncio.create_task(_prewarm_data_views_background())
    live_accounts_prewarm_task = asyncio.create_task(_prewarm_live_accounts_background())
    strategies_prewarm_task = asyncio.create_task(_prewarm_strategies_background())
    backtests_meta_prewarm_task = asyncio.create_task(_prewarm_backtest_metadata_background())
    portfolios_meta_prewarm_task = asyncio.create_task(_prewarm_portfolio_metadata_background())
    task_cache_prewarm_task = asyncio.create_task(_prewarm_tasks_cache_background())
    live_market_data_sync_task = asyncio.create_task(_sync_live_market_data_stream_background())
    app.state.json_migration_task = json_migration_task
    app.state.data_views_prewarm_task = data_views_prewarm_task
    app.state.live_accounts_prewarm_task = live_accounts_prewarm_task
    app.state.strategies_prewarm_task = strategies_prewarm_task
    app.state.backtests_meta_prewarm_task = backtests_meta_prewarm_task
    app.state.portfolios_meta_prewarm_task = portfolios_meta_prewarm_task
    app.state.task_cache_prewarm_task = task_cache_prewarm_task
    app.state.live_market_data_sync_task = live_market_data_sync_task
    await asyncio.to_thread(
        mark_background_tasks_interrupted,
        from_statuses=["queued", "starting", "running", "paused"],
    )
    # The hooks swap the persistence-aware task implementations onto the legacy
    # module; they MUST be installed before any helper that creates or updates
    # task records (resume below), or those writes land on the in-memory
    # originals and never persist.
    install_legacy_task_hooks()
    await asyncio.to_thread(_resume_interrupted_tasks)
    await asyncio.to_thread(_vh.legacy_viewer.evict_jobs)
    try:
        yield
    finally:
        for task in (
            json_migration_task,
            data_views_prewarm_task,
            live_accounts_prewarm_task,
            strategies_prewarm_task,
            backtests_meta_prewarm_task,
            portfolios_meta_prewarm_task,
            task_cache_prewarm_task,
            live_market_data_sync_task,
        ):
            if not task.done():
                task.cancel()
        for task in (
            json_migration_task,
            data_views_prewarm_task,
            live_accounts_prewarm_task,
            strategies_prewarm_task,
            backtests_meta_prewarm_task,
            portfolios_meta_prewarm_task,
            task_cache_prewarm_task,
            live_market_data_sync_task,
        ):
            with suppress(asyncio.CancelledError):
                await task
        with suppress(Exception):
            await _vh._viewer_state._LIVE_STREAM_BROKER.shutdown()
        with suppress(Exception):
            await _vh._live_market_data_service.stop()
app = FastAPI(title="trading-platform viewer", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=500)
_QUIET_EXACT_PATHS = {
    "/api/tasks",
    "/api/data/tasks",
    "/api/live/accounts",
    _vh.LIVE_DEPLOYMENTS_PATH,
    "/api/live/reconciliation",
}
_QUIET_PREFIX_PATHS = (
    "/api/tasks/",
    "/api/data/tasks/",
    "/api/live/balances/",
    "/api/live/stats/",
    "/api/live/trades/",
)
_UVICORN_ACCESS_PATH_RE = re.compile(r'"[A-Z]+ (?P<path>/[^ ]*) HTTP/[^"]+"')
def _is_quiet_request_path(path: str) -> bool:
    normalized = str(path or "").split("?", 1)[0]
    if normalized in _QUIET_EXACT_PATHS:
        return True
    return any(normalized.startswith(prefix) for prefix in _QUIET_PREFIX_PATHS)
def _is_quiet_access_log_message(message: str) -> bool:
    matched = _UVICORN_ACCESS_PATH_RE.search(str(message or ""))
    if matched is None:
        return False
    return _is_quiet_request_path(matched.group("path"))
class _QuietAccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        return not _is_quiet_access_log_message(message)
def _configure_uvicorn_access_log_filter() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    # Access logs are intentionally disabled; request logging is handled by
    # api_request_logging_middleware with structured timestamps.
    access_logger.handlers.clear()
    access_logger.propagate = False
    access_logger.disabled = True
def _configure_third_party_log_filters() -> None:
    # Alpaca stream internals emit noisy plain-text websocket logs that bypass our
    # structured logger; silence them and rely on live_runner structured warnings.
    alpaca_ws_logger = logging.getLogger("alpaca.data.live.websocket")
    alpaca_ws_logger.handlers.clear()
    alpaca_ws_logger.propagate = False
    alpaca_ws_logger.setLevel(logging.CRITICAL)
_configure_uvicorn_access_log_filter()
_configure_third_party_log_filters()
async def _sync_live_market_data_stream_background() -> None:
    while True:
        try:
            deployments = await asyncio.to_thread(_vh.list_live_deployments)
            accounts = await asyncio.to_thread(_vh.list_live_accounts)
            account_lookup = {account.id: account for account in accounts}
            # C1: quotes resolve credentials from the same file-first source
            # as execution, never bare process env.
            from live_runner.accounts_env import DEFAULT_ACCOUNTS_ENV
            from live_runner.accounts_env import load as load_accounts_env_values

            env_values = await asyncio.to_thread(
                load_accounts_env_values, DEFAULT_ACCOUNTS_ENV
            )
            await _vh._live_market_data_service.refresh_from_deployments(
                deployments, account_lookup, env_values=env_values
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Live market-data stream sync failed: %s", exc)
        await asyncio.sleep(10)
def _is_static_asset_request(path: str) -> bool:
    return Path(path).suffix.lower() in _STATIC_ASSET_SUFFIXES
def _static_asset_path(rel_path: str) -> Path | None:
    """The static file ``rel_path`` names, or None when it is missing or escapes.

    Containment is :func:`shared.paths.safe_join`'s decision; ``None`` keeps the
    middleware's two answers (serve the file, or fall through) in one branch.
    """
    try:
        candidate = _vh.safe_join(_vh.STATIC_DIR, rel_path)
    except _vh.PathContainmentError:
        return None
    return candidate if candidate.is_file() else None
@app.middleware("http")
async def static_spa_middleware(request: Request, call_next):
    path = request.url.path
    excluded_paths = {"/docs", "/redoc", "/openapi.json"}
    if (
        request.method in {"GET", "HEAD"}
        and not path.startswith("/api")
        and not path.startswith("/ws")
        and path not in excluded_paths
    ):
        rel_path = path.strip("/")
        if rel_path:
            candidate = _static_asset_path(rel_path)
            if candidate is not None:
                return FileResponse(candidate)
            if _is_static_asset_request(rel_path):
                # Missing static asset must not fall back to index.html,
                # otherwise browsers report MIME errors for module scripts.
                return await call_next(request)
        index_file = _vh.STATIC_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return HTMLResponse(
            "<!doctype html><title>Trading Platform</title>"
            "<h1>Frontend not built</h1>"
            "<p>The React frontend has not been built. Run "
            "<code>npm run build</code> in <code>frontend/</code>, or use the "
            "Vite dev server for development.</p>",
            status_code=503,
        )
    return await call_next(request)
@app.middleware("http")
async def api_request_logging_middleware(request: Request, call_next):
    path = request.url.path
    method = request.method
    started_at = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception:
        duration_ms = round((time.perf_counter() - started_at) * 1000.0, 2)
        logger.exception(
            "HTTP request failed",
            extra={
                "data": {
                    "method": method,
                    "path": path,
                    "status": 500,
                    "duration_ms": duration_ms,
                }
            },
        )
        raise

    duration_ms = round((time.perf_counter() - started_at) * 1000.0, 2)
    log = logger.debug if _is_quiet_request_path(path) else logger.info
    log(
        "HTTP request completed",
        extra={
            "data": {
                "method": method,
                "path": path,
                "status": int(response.status_code),
                "duration_ms": duration_ms,
            }
        },
    )
    return response
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    error_id = uuid.uuid4().hex
    logger.exception(
        "Unhandled server exception",
        extra={
            "data": {
                "method": request.method,
                "path": request.url.path,
                "error_id": error_id,
                "error": str(exc),
                "traceback": traceback.format_exc(),
            }
        },
    )
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal server error (error_id={error_id})"},
    )
def _upsert_portfolio_meta_cache(portfolio_id: str) -> None:
    normalized_id = str(portfolio_id or "").strip()
    if not normalized_id:
        return
    payload = _load_portfolio_payload(normalized_id)
    _upsert_portfolio_meta_cache_from_payload(payload)
def _sanitize_portfolio_payload(payload: dict[str, Any]) -> dict[str, Any]:
    sanitized = dict(payload)
    raw_components = sanitized.get("components") if isinstance(sanitized.get("components"), list) else []
    components: list[dict[str, Any]] = []
    for raw_component in raw_components:
        if hasattr(raw_component, "model_dump"):
            component = raw_component.model_dump()
        elif isinstance(raw_component, dict):
            component = dict(raw_component)
        else:
            continue
        components.append(component)
    sanitized["components"] = components
    if not isinstance(sanitized.get("combined_stats"), dict):
        sanitized["combined_stats"] = {}
    if not isinstance(sanitized.get("combined_equity"), list):
        sanitized["combined_equity"] = []
    if not isinstance(sanitized.get("trades"), list):
        sanitized["trades"] = []
    return sanitized
def _recover_maintenance_deletes() -> None:
    targets = (
        ("backtest", _vh.BACKTESTS_DIR, _vh.BACKTEST_TRADES_SUFFIX, lambda value: _vh.delete_backtest(value)),
        (
            "portfolio",
            _vh.PORTFOLIOS_DIR,
            ".json",
            lambda value: _vh.delete_portfolio_record(value),
        ),
    )
    for kind, base_dir, suffix, db_delete in targets:
        if base_dir.is_symlink() or not base_dir.exists():
            continue
        try:
            journals = list(base_dir.glob(".*.delete-journal.json"))
        except OSError:
            continue
        for journal_path in journals:
            try:
                payload = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError):
                continue
            asset_id = _vh._safe_asset_id(payload.get("asset_id") if isinstance(payload, dict) else "")
            if not asset_id:
                continue
            expected_path = _vh._contained_asset_path(base_dir, asset_id, suffix)
            if expected_path is None:
                continue
            _vh._recover_maintenance_delete_journal(
                journal_path,
                kind=kind,
                expected_path=expected_path,
                db_delete=db_delete,
            )
def _warm_backtest_equity_preview_cache(limit: int = 50) -> None:
    items = _vh._snapshot_backtest_meta_cache()
    backtest_ids = [str(item.get("id") or "").strip() for item in items if str(item.get("id") or "").strip()]
    _vh._bulk_warm_backtest_equity_preview(backtest_ids, limit=limit)
def install_legacy_task_hooks() -> None:
    """Wire the persistence-aware task wrappers into the legacy core module.

    Explicit injection (called from lifespan startup) instead of import-time
    attribute reassignment: behavior no longer depends on which module was
    imported first and the wrapper chain is visible to static analysis. It must
    run before any helper that creates or updates task records — writes made
    before installation land on the in-memory originals and never persist.
    ``_resume_interrupted_tasks`` enforces this with a RuntimeError; the other
    helpers rely on the lifespan calling this first.
    """
    if _vh._viewer_state._LEGACY_HOOKS_INSTALLED:
        return
    _vh.legacy_viewer._create_task_record = _vh._create_task_record
    _vh.legacy_viewer._get_task = _vh._get_task
    _vh.legacy_viewer._snapshot_task = _vh._snapshot_task
    _vh.legacy_viewer._update_task_fields = _vh._update_task_fields
    _vh.legacy_viewer._set_task_status = _vh._set_task_status
    _vh.legacy_viewer._update_task_progress = _vh._update_task_progress
    _vh.legacy_viewer._mark_task_finished = _vh._mark_task_finished
    _vh.legacy_viewer._serialize_task = _vh._serialize_task
    _vh._viewer_state._LEGACY_HOOKS_INSTALLED = True
def _seed_default_live_accounts() -> None:
    return
def _auto_download_source(symbol: str, timeframe: str) -> str:
    """Vendor plan source; the routing rules live in data_tools.auto_download."""
    return _vh._auto_download_config.auto_download_source(symbol, timeframe)
def _prewarm_data_views_once() -> None:
    with _vh._viewer_state._DATA_VIEWS_CACHE_LOCK:
        if _vh._viewer_state._DATA_VIEWS_PREWARM_DONE:
            return

    try:
        _vh._get_data_views()
    except Exception as exc:
        logger.warning("Data views prewarm failed: %s", exc)
        return

    with _vh._viewer_state._DATA_VIEWS_CACHE_LOCK:
        _vh._viewer_state._DATA_VIEWS_PREWARM_DONE = True
def _needs_data_views_cache(path: str) -> bool:
    if path == "/api/data/overview":
        return True
    if path.startswith("/api/data/category/"):
        return True
    return path == "/api/symbols"
@app.middleware("http")
async def data_views_prewarm_middleware(request: Request, call_next):
    if request.method in {"GET", "HEAD"} and _needs_data_views_cache(request.url.path):
        prewarm_task = getattr(request.app.state, "data_views_prewarm_task", None)
        if isinstance(prewarm_task, asyncio.Task) and not prewarm_task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(prewarm_task)
        elif not _vh._viewer_state._DATA_VIEWS_PREWARM_DONE:
            await asyncio.to_thread(_prewarm_data_views_once)
    return await call_next(request)
def _merge_timeframe_entry_dates(current: str | None, candidate: Any, *, latest: bool) -> str | None:
    value = str(candidate or "").strip()
    if not value:
        return current
    if current is None:
        return value
    if latest:
        return value if value > current else current
    return value if value < current else current
def _canonical_timeframe_path(paths: set[str], timeframe: str) -> str:
    if not paths:
        return ""
    normalized_tf = _vh.normalize_timeframe(timeframe)
    sorted_paths = sorted(paths)
    for path_value in sorted_paths:
        if _vh.normalize_timeframe(Path(path_value).stem) == normalized_tf:
            return path_value
    return sorted_paths[0]
def _finalize_backtest_run(
    *,
    task_id: str,
    handle: Any,
    returncode: int,
    output_path: str,
    backtest_id: str,
    latest_message: str,
    report_stage: Callable[..., None],
) -> None:
    """Record completion or failure of a backtest runner process."""
    if returncode != 0:
        error_text = latest_message or f"Backtest command exited with code {returncode}"
        _vh._write_task_log_line(
            handle,
            task_id,
            f"[{_vh._task_timestamp()}] Backtest failed: {error_text}",
            stream="stderr",
            log_level="error",
            source="backtest",
            ingest_task_progress=False,
        )
        _vh._mark_task_finished(
            task_id,
            status="failed",
            returncode=returncode,
            error=error_text,
        )
        _vh._running_jobs[task_id]["status"] = "failed"
        _vh._running_jobs[task_id]["result"] = None
        _vh._running_jobs[task_id]["error"] = error_text
        return

    report_stage(handle, percent=96.0, message=_vh.SAVING_RESULTS_MESSAGE)
    result_payload = {
        "output_path": output_path or None,
        "backtest_id": backtest_id or None,
    }
    compact_result = {key: value for key, value in result_payload.items() if value}
    final_trade_count = _vh._count_backtest_trades(backtest_id, latest_message)
    _vh._upsert_backtest_meta_cache(backtest_id or "")
    _vh._update_task_fields(task_id, result=compact_result)
    report_stage(
        handle,
        percent=100.0,
        message=f"Completed - {final_trade_count} trades found",
    )
    _vh._write_task_log_line(
        handle,
        task_id,
        f"[{_vh._task_timestamp()}] Backtest completed successfully.",
        stream="task",
        source="backtest",
        ingest_task_progress=False,
    )
    _vh._mark_task_finished(task_id, status="completed", returncode=0)
    _vh._running_jobs[task_id]["status"] = "completed"
    _vh._running_jobs[task_id]["result"] = compact_result
    _vh._running_jobs[task_id]["error"] = None

app.include_router(strategies.router)
app.include_router(backtests.router)
app.include_router(optimizations.router)
app.include_router(portfolios.router)
app.include_router(live.accounts_router)
app.include_router(services.router)
app.include_router(verification.router)
app.include_router(live.router)
app.include_router(data.router)
app.include_router(tasks.router)
app.include_router(data.symbol_router)
app.include_router(logs.router)
app.include_router(symbols.router)
app.include_router(ws.router)

__all__ = [
    "BacktestRunRequest",
    "DATA_TASKS",
    "DATA_TASKS_LOCK",
    "ENTRIES_HALT_SETTINGS_KEY",
    "LiveKillSwitchHaltRequest",
    "LiveKillSwitchResumeRequest",
    "LiveSubmissionDrainOutcome",
    "LiveSubmissionDrainResult",
    "MAX_BROKER_ORDER_CONFLICT_ROWS",
    "OHLCV_PARQUET_SUFFIX",
    "StrategyNotPromotedError",
    "_PAUSE_REASON_LIVE",
    "_PAUSE_REASON_UNKNOWN",
    "_PreparedDownloadRequest",
    "_RECOVERY_BACKTEST_ENGINES",
    "_RECOVERY_DOWNLOAD_SOURCES",
    "_RECOVERY_EXECUTABLE_KEYS",
    "_RECOVERY_SPEC_VERSION",
    "_RECOVERY_SYMBOL_RE",
    "_RECOVERY_TIMEFRAME_RE",
    "_TASK_ID_RE",
    "_apply_recovery_data_metadata",
    "_audit_live_control",
    "_backtest_request_from_recovery_spec",
    "_broker_reported_demo_flag",
    "_cached_live_accounts_payload",
    "_contained_client_data_file",
    "_contains_executable_command",
    "_discover_live_accounts_payload",
    "_dispatch_typed_data_recovery",
    "_download_request_from_recovery_spec",
    "_drain_live_deployment_submissions",
    "_ensure_live_account_for_deployment",
    "_is_executable_recovery_key",
    "_json_safe",
    "_kill_switch_details",
    "_live_control_actor",
    "_live_kill_switch_state_payload",
    "_live_ws_error_detail",
    "_log_live_endpoint_request",
    "_mark_task_manual_required",
    "_normalize_download_source",
    "_now_iso",
    "_parse_recovery_spec",
    "_pause_non_demo_deployments",
    "_persist_task_snapshot",
    "_promotion_gate_refusal",
    "_queue_live_ws_message",
    "_recovery_bool",
    "_require_kill_switch_confirmation",
    "_require_live_control_confirmation",
    "_require_promotion_gate",
    "_resolve_live_deployment_signal_source",
    "_reverify_account_against_broker",
    "_serialize_live_deployment_payload",
    "_recovery_date",
    "_recovery_int",
    "_recovery_list",
    "_recovery_symbols",
    "_recovery_timeframes",
    "_resume_interrupted_backtest_task",
    "_resume_interrupted_data_task",
    "_run_backtest_sync",
    "_safe_float",
    "_serialize_live_account_payload",
    "_start_data_task",
    "_start_dukascopy_download",
    "_start_generic_download",
    "_strip_executable_command_fields",
    "_validate_download_genesis",
    "_validate_download_limits",
    "enforce_promotion_gate",
    "ensure_live_account",
    "entries_halt_marker_is_halted",
    "get_live_account",
    "get_live_kill_switch_state",
    "is_real_money",
    "kill_switch_payload",
    "legacy_viewer",
    "list_background_task_records",
    "list_live_accounts",
    "list_live_deployment_submission_claims",
    "logger",
    "read_kill_switch_state",
    "record_live_control_audit",
    "redact_text",
    "redact_value",
    "run_backtest",
    "upsert_background_task_record",
    "utcnow_naive",
]

# Names resolved lazily as ``viewer.main.<name>`` by viewer.live_control,
# viewer.state and viewer.tasks.recovery (``_main()`` lookups).
from viewer.http_helpers import (
    _RECOVERY_BACKTEST_ENGINES,  # noqa: F401, PLC2701 - resolved via viewer.main
    _RECOVERY_DOWNLOAD_SOURCES,  # noqa: F401, PLC2701 - resolved via viewer.main
    _RECOVERY_EXECUTABLE_KEYS,  # noqa: F401, PLC2701 - resolved via viewer.main
    _RECOVERY_SPEC_VERSION,  # noqa: F401, PLC2701 - resolved via viewer.main
    _RECOVERY_SYMBOL_RE,  # noqa: F401, PLC2701 - resolved via viewer.main
    _RECOVERY_TIMEFRAME_RE,  # noqa: F401, PLC2701 - resolved via viewer.main
    _TASK_ID_RE,  # noqa: F401, PLC2701 - resolved via viewer.main
    DATA_TASKS,  # noqa: F401, PLC2701 - resolved via viewer.main
    DATA_TASKS_LOCK,  # noqa: F401, PLC2701 - resolved via viewer.main
    OHLCV_PARQUET_SUFFIX,  # noqa: F401, PLC2701 - resolved via viewer.main
    BacktestRunRequest,  # noqa: F401, PLC2701 - resolved via viewer.main
    _apply_recovery_data_metadata,  # noqa: F401, PLC2701 - resolved via viewer.main
    _backtest_request_from_recovery_spec,  # noqa: F401, PLC2701 - resolved via viewer.main
    _cached_live_accounts_payload,  # noqa: F401, PLC2701 - resolved via viewer.main
    _contained_client_data_file,  # noqa: F401, PLC2701 - resolved via viewer.main
    _contains_executable_command,  # noqa: F401, PLC2701 - resolved via viewer.main
    _discover_live_accounts_payload,  # noqa: F401, PLC2701 - resolved via viewer.main
    _dispatch_typed_data_recovery,  # noqa: F401, PLC2701 - resolved via viewer.main
    _download_request_from_recovery_spec,  # noqa: F401, PLC2701 - resolved via viewer.main
    _is_executable_recovery_key,  # noqa: F401, PLC2701 - resolved via viewer.main
    _json_safe,  # noqa: F401, PLC2701 - resolved via viewer.main
    _live_ws_error_detail,  # noqa: F401, PLC2701 - resolved via viewer.main
    _mark_task_manual_required,  # noqa: F401, PLC2701 - resolved via viewer.main
    _normalize_download_source,  # noqa: F401, PLC2701 - resolved via viewer.main
    _now_iso,  # noqa: F401, PLC2701 - resolved via viewer.main
    _parse_recovery_spec,  # noqa: F401, PLC2701 - resolved via viewer.main
    _persist_task_snapshot,  # noqa: F401, PLC2701 - resolved via viewer.main
    _PreparedDownloadRequest,  # noqa: F401, PLC2701 - resolved via viewer.main
    _queue_live_ws_message,  # noqa: F401, PLC2701 - resolved via viewer.main
    _recovery_bool,  # noqa: F401, PLC2701 - resolved via viewer.main
    _recovery_date,  # noqa: F401, PLC2701 - resolved via viewer.main
    _recovery_int,  # noqa: F401, PLC2701 - resolved via viewer.main
    _recovery_list,  # noqa: F401, PLC2701 - resolved via viewer.main
    _recovery_symbols,  # noqa: F401, PLC2701 - resolved via viewer.main
    _recovery_timeframes,  # noqa: F401, PLC2701 - resolved via viewer.main
    _resume_interrupted_backtest_task,  # noqa: F401, PLC2701 - resolved via viewer.main
    _resume_interrupted_data_task,  # noqa: F401, PLC2701 - resolved via viewer.main
    _run_backtest_sync,  # noqa: F401, PLC2701 - resolved via viewer.main
    _start_data_task,  # noqa: F401, PLC2701 - resolved via viewer.main
    _start_dukascopy_download,  # noqa: F401, PLC2701 - resolved via viewer.main
    _start_generic_download,  # noqa: F401, PLC2701 - resolved via viewer.main
    _strip_executable_command_fields,  # noqa: F401, PLC2701 - resolved via viewer.main
    _validate_download_genesis,  # noqa: F401, PLC2701 - resolved via viewer.main
    _validate_download_limits,  # noqa: F401, PLC2701 - resolved via viewer.main
)
from viewer.routers.backtests import run_backtest  # noqa: F401, PLC2701 - resolved via viewer.main
from viewer.routers.live import (
    _PAUSE_REASON_LIVE,  # noqa: F401, PLC2701 - resolved via viewer.main
    _PAUSE_REASON_UNKNOWN,  # noqa: F401, PLC2701 - resolved via viewer.main
    MAX_BROKER_ORDER_CONFLICT_ROWS,  # noqa: F401, PLC2701 - resolved via viewer.main
    LiveKillSwitchHaltRequest,  # noqa: F401, PLC2701 - resolved via viewer.main
    LiveKillSwitchResumeRequest,  # noqa: F401, PLC2701 - resolved via viewer.main
    LiveSubmissionDrainOutcome,  # noqa: F401, PLC2701 - resolved via viewer.main
    LiveSubmissionDrainResult,  # noqa: F401, PLC2701 - resolved via viewer.main
    _audit_live_control,  # noqa: F401, PLC2701 - resolved via viewer.main
    _broker_reported_demo_flag,  # noqa: F401, PLC2701 - resolved via viewer.main
    _drain_live_deployment_submissions,  # noqa: F401, PLC2701 - resolved via viewer.main
    _ensure_live_account_for_deployment,  # noqa: F401, PLC2701 - resolved via viewer.main
    _kill_switch_details,  # noqa: F401, PLC2701 - resolved via viewer.main
    _live_control_actor,  # noqa: F401, PLC2701 - resolved via viewer.main
    _live_kill_switch_state_payload,  # noqa: F401, PLC2701 - resolved via viewer.main
    _log_live_endpoint_request,  # noqa: F401, PLC2701 - resolved via viewer.main
    _pause_non_demo_deployments,  # noqa: F401, PLC2701 - resolved via viewer.main
    _promotion_gate_refusal,  # noqa: F401, PLC2701 - resolved via viewer.main
    _require_kill_switch_confirmation,  # noqa: F401, PLC2701 - resolved via viewer.main
    _require_live_control_confirmation,  # noqa: F401, PLC2701 - resolved via viewer.main
    _require_promotion_gate,  # noqa: F401, PLC2701 - resolved via viewer.main
    _resolve_live_deployment_signal_source,  # noqa: F401, PLC2701 - resolved via viewer.main
    _reverify_account_against_broker,  # noqa: F401, PLC2701 - resolved via viewer.main
    _serialize_live_account_payload,  # noqa: F401, PLC2701 - resolved via viewer.main
    _serialize_live_deployment_payload,  # noqa: F401, PLC2701 - resolved via viewer.main
)
