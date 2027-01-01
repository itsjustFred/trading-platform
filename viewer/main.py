"""trading-platform viewer backend (FastAPI app, middleware, startup).

Routes live in ``viewer/routers/``; shared helpers in ``viewer/http_helpers.py``
(split from this module, improvement-run proposal S07 part 3 — pure move).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager, suppress
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from fastapi import (
    FastAPI,
    Request,
    Response,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import NotModifiedResponse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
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

from shared.backtest_store import migrate_json_to_sqlite
from shared.db.core import init_db
from shared.logging import ensure_log_dir, get_logger
from shared.sentry import initialize_sentry
from shared.tasks_store import mark_background_tasks_interrupted
from viewer import http_helpers as _vh
from viewer import state as _viewer_state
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
from viewer.unchanged_answers import UnchangedAnswerMiddleware

logger = get_logger("viewer")

initialize_sentry(
    "viewer",
    integrations=[
        StarletteIntegration(),
        FastApiIntegration(),
    ],
)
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
        _viewer_state._BACKGROUND_PREWARM_EXECUTOR, job
    )
async def _run_background_job_async(job):
    return await _run_background_job(job)
def _run_json_to_sqlite_migration() -> None:
    with _viewer_state._JSON_MIGRATION_STATUS_LOCK:
        if _viewer_state._JSON_MIGRATION_STATUS in {"running", "completed"}:
            return
        _viewer_state._JSON_MIGRATION_STATUS = "running"
    try:
        summary = migrate_json_to_sqlite()
        logger.info(
            "Startup JSON→SQLite migration finished",
            extra={"data": {"summary": summary}},
        )
        with _viewer_state._JSON_MIGRATION_STATUS_LOCK:
            _viewer_state._JSON_MIGRATION_STATUS = "completed"
    except Exception as exc:
        with _viewer_state._JSON_MIGRATION_STATUS_LOCK:
            _viewer_state._JSON_MIGRATION_STATUS = "failed"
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
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Modules that log through the plain root logger (``runner.optimizer``)
    # reach the service's stderr and the strategy-conversion task logs only if
    # it is configured, and it is the entry point's job to do that.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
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
    await asyncio.to_thread(_vh._task_recovery.resume_interrupted_tasks)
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
            await _viewer_state._LIVE_STREAM_BROKER.shutdown()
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
app.add_middleware(UnchangedAnswerMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=500)
_QUIET_EXACT_PATHS = {
    "/api/tasks",
    "/api/data/tasks",
    "/api/live/accounts",
    _vh.LIVE_DEPLOYMENTS_PATH,
    "/api/live/reconciliation",
    "/api/live/rejections",
}
_QUIET_PREFIX_PATHS = (
    "/api/tasks/",
    "/api/data/tasks/",
    "/api/live/balances/",
    "/api/live/stats/",
    "/api/live/deployment-stats/",
    "/api/live/trades/",
)
def _is_quiet_request_path(path: str) -> bool:
    normalized = str(path or "").split("?", 1)[0]
    if normalized in _QUIET_EXACT_PATHS:
        return True
    return any(normalized.startswith(prefix) for prefix in _QUIET_PREFIX_PATHS)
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
#: ``assets/<name>-<content hash>.<suffix>``: Vite gives changed content a new name.
_HASHED_ASSET_RE = re.compile(r"assets/[^/]+-[A-Za-z0-9_-]{8}\.[a-z0-9]+")
#: Text files shrink to about a third; images and fonts are already compressed.
_COMPRESSIBLE_SUFFIXES = {".js", ".mjs", ".css", ".html", ".svg", ".json", ".map", ".txt", ".xml"}
@lru_cache(maxsize=256)
def _gzipped_file(path: Path, mtime_ns: int, size: int) -> bytes:
    """``path`` compressed, once per build: the time and size are only there for the cache."""
    return gzip.compress(path.read_bytes(), compresslevel=9, mtime=0)
async def _static_file_response(request: Request, path: Path, rel_path: str) -> Response:
    """Serve ``path`` so that a visit transfers no more than it has to.

    A hashed bundle can be kept for good. Every other file keeps its name across builds, so the
    browser has to ask each time, and an unchanged file is answered with an empty 304. Text is
    compressed here because ``GZipMiddleware`` sits inside this middleware and never sees it.
    """
    stat_result = path.stat()
    hashed = _HASHED_ASSET_RE.fullmatch(rel_path) is not None
    headers = {
        "Cache-Control": "public, max-age=31536000, immutable" if hashed else "no-cache",
        "Vary": "Accept-Encoding",
    }
    response: Response = FileResponse(path, stat_result=stat_result, headers=headers)
    if (
        path.suffix.lower() in _COMPRESSIBLE_SUFFIXES
        and "gzip" in request.headers.get("accept-encoding", "")
        and "range" not in request.headers
    ):
        body = await asyncio.to_thread(
            _gzipped_file, path, stat_result.st_mtime_ns, stat_result.st_size
        )
        etag = response.headers["etag"].rstrip('"') + '-gzip"'
        response = Response(
            body,
            media_type=response.media_type,
            headers={
                **headers,
                "Content-Encoding": "gzip",
                "ETag": etag,
                "Last-Modified": response.headers["last-modified"],
            },
        )
    known = request.headers.get("if-none-match", "")
    if response.headers["etag"] in [tag.strip().removeprefix("W/") for tag in known.split(",")]:
        return NotModifiedResponse(response.headers)
    return response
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
                return await _static_file_response(request, candidate, rel_path)
            if _is_static_asset_request(rel_path):
                # Missing static asset must not fall back to index.html,
                # otherwise browsers report MIME errors for module scripts.
                return await call_next(request)
        index_file = _vh.STATIC_DIR / "index.html"
        if index_file.exists():
            return await _static_file_response(request, index_file, "index.html")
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
def _recover_maintenance_deletes() -> None:
    targets = (
        (
            "backtest",
            _vh.BACKTESTS_DIR,
            _vh.BACKTEST_TRADES_SUFFIX,
            lambda value: _vh.delete_backtest(value),
        ),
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
            asset_id = _vh._safe_asset_id(
                payload.get("asset_id") if isinstance(payload, dict) else ""
            )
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
def install_legacy_task_hooks() -> None:
    """Wire the persistence-aware task wrappers into the legacy core module.

    Explicit injection (called from lifespan startup) instead of import-time
    attribute reassignment: behavior no longer depends on which module was
    imported first and the wrapper chain is visible to static analysis. It must
    run before any helper that creates or updates task records — writes made
    before installation land on the in-memory originals and never persist.
    ``viewer.tasks.recovery.resume_interrupted_tasks`` enforces this with a
    RuntimeError; the other helpers rely on the lifespan calling this first.
    """
    if _viewer_state._LEGACY_HOOKS_INSTALLED:
        return
    _vh.legacy_viewer._create_task_record = _vh._create_task_record
    _vh.legacy_viewer._get_task = _vh._get_task
    _vh.legacy_viewer._snapshot_task = _vh._snapshot_task
    _vh.legacy_viewer._update_task_fields = _vh._update_task_fields
    _vh.legacy_viewer._set_task_status = _vh._set_task_status
    _vh.legacy_viewer._update_task_progress = _vh._update_task_progress
    _vh.legacy_viewer._mark_task_finished = _vh._mark_task_finished
    _vh.legacy_viewer._serialize_task = _vh._serialize_task
    _viewer_state._LEGACY_HOOKS_INSTALLED = True
def _auto_download_source(symbol: str, timeframe: str) -> str:
    """Vendor plan source; the routing rules live in data_tools.auto_download."""
    return _vh._auto_download_config.auto_download_source(symbol, timeframe)
def _prewarm_data_views_once() -> None:
    with _viewer_state._DATA_VIEWS_CACHE_LOCK:
        if _viewer_state._DATA_VIEWS_PREWARM_DONE:
            return

    try:
        _vh._get_data_views()
    except Exception as exc:
        logger.warning("Data views prewarm failed: %s", exc)
        return

    with _viewer_state._DATA_VIEWS_CACHE_LOCK:
        _viewer_state._DATA_VIEWS_PREWARM_DONE = True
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
        elif not _viewer_state._DATA_VIEWS_PREWARM_DONE:
            await asyncio.to_thread(_prewarm_data_views_once)
    return await call_next(request)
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

