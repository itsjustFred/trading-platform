"""Viewer ``data`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
import copy
import os
import sys
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    HTTPException,
    Query,
)
from sqlmodel import SQLModel

from viewer import http_helpers as _vh

symbol_router = APIRouter()

router = APIRouter()


AGENT_CONVERT_PROVIDER_NAMES: tuple[str, ...] = ("nim", "copilot_sdk")

_queue_agent_task = _vh.legacy_viewer._queue_agent_task

_launch_agent_task = _vh.legacy_viewer._launch_agent_task

DEFAULT_MODEL_NAME = _vh.legacy_viewer.DEFAULT_MODEL_NAME

SUPPORTED_MODEL_NAMES = _vh.legacy_viewer.SUPPORTED_MODEL_NAMES

DEFAULT_LLM_PROVIDER_NAME = _vh.legacy_viewer.DEFAULT_LLM_PROVIDER_NAME

_parse_symbol_list = _vh.legacy_viewer._parse_symbol_list

_collect_dukascopy_genesis = _vh.legacy_viewer._collect_dukascopy_genesis

_download_task_labels = _vh.legacy_viewer._download_task_labels

_scan_dolthub_repos = _vh.legacy_viewer._scan_dolthub_repos

_dolthub_repo_status = _vh.legacy_viewer._dolthub_repo_status

_safe_int = _vh.legacy_viewer._safe_int

class DataDownloadRequest(SQLModel):
    source: str = "dukascopy"
    symbols: str = ""
    timeframes: str = "1m"
    start: str = ""
    end: str = ""
    offer_side: str = "bid"
    price_type: str | None = None
    merge_tick: bool = False
    merge_bid_ask: bool = False
    merge_s1: bool = False
    batch_size: int | None = None
    concurrency: int | None = None
    pause_ms: int = 1000
    query_timeout_seconds: int = 900

class DataResampleRequest(SQLModel):
    source_path: str
    target_timeframes: str

class DataHarvestRequest(SQLModel):
    source: str = "dukascopy"
    symbol: str
    asset_class: str | None = None
    start: str | None = None

class AgentConvertRequest(SQLModel):
    code: str
    strategy_name: str | None = None
    engine: str | None = None
    provider: str | None = None
    model: str | None = None
    symbols: list[str] | None = None
    timeframe: str | None = None
    start: str | None = None
    end: str | None = None
    capital: float = 100000.0

class DataValidateRequest(SQLModel):
    symbol: str | None = None
    report: str | None = None

class DataCalibrateRequest(SQLModel):
    symbols: str
    timeframes: str | None = None
    price_type: str = "bid"
    start_year: int = 2020
    min_year: int = 1990
    force: bool = False
    verbose: bool = False

def _data_overview_payload() -> dict[str, Any]:
    data_views = _vh._get_data_views()
    result = [dict(item) for item in data_views.get("overview_categories", [])]

    dolthub_repos = _scan_dolthub_repos()
    if dolthub_repos:
        result.append(
            {
                "name": "Dolthub Repos",
                "symbol_count": len({repo.get("repo") for repo in dolthub_repos}),
                "file_count": len(dolthub_repos),
                "total_size_mb": round(
                    sum(repo.get("size_bytes", 0) for repo in dolthub_repos) / (1024 * 1024), 2
                ),
                "start": None,
                "end": None,
            }
        )

    return {"categories": sorted(result, key=lambda item: str(item.get("name") or ""))}

@router.get("/api/data/overview")
async def data_overview() -> dict[str, Any]:
    return await asyncio.to_thread(_data_overview_payload)

def _data_category_payload(category_name: str) -> dict[str, Any]:
    target = category_name.lower()
    if target == "dolthub repos":
        repos = []
        for repo in _scan_dolthub_repos():
            validation, validation_message = _dolthub_repo_status(Path(repo.get("path", "")))
            repos.append(
                {
                    "symbol": repo.get("repo"),
                    "timeframe": "repo",
                    "path": repo.get("path"),
                    "size_mb": round(repo.get("size_bytes", 0) / (1024 * 1024), 2),
                    "start": None,
                    "end": None,
                    "source": "dolthub",
                    "repo": True,
                    "last_updated": repo.get("last_updated"),
                    "validation": validation,
                    "warning_message": validation_message,
                    "validation_message": validation_message,
                }
            )
        return {
            "symbols": [
                _vh._metadata_only_data_symbol(repo)
                for repo in sorted(repos, key=lambda item: item["symbol"] or "")
            ]
        }

    data_views = _vh._get_data_views()
    symbols = [
        _vh._metadata_only_data_symbol(item)
        for item in data_views.get("category_symbols", {}).get(target, [])
    ]

    return {
        "symbols": sorted(
            symbols,
            key=lambda item: (item.get("symbol") or "", item.get("timeframe") or ""),
        )
    }

@router.get("/api/data/category/{category_name}")
async def data_category_details(category_name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_data_category_payload, category_name)

@router.post("/api/data/cache/invalidate")
async def invalidate_data_cache(
    reason: str = Query(default="manual"),
    include_validation: bool | None = Query(default=None),
) -> dict[str, Any]:
    return _manual_cache_invalidation_payload(
        reason=reason,
        include_validation=include_validation,
    )

def _resolve_download_offer_side(payload: DataDownloadRequest) -> str:
    provided_fields = (
        payload.model_fields_set
        if hasattr(payload, "model_fields_set")
        else getattr(payload, "__fields_set__", set())
    )
    offer_side_value = payload.offer_side
    if payload.price_type and "offer_side" not in provided_fields:
        offer_side_value = payload.price_type
    offer_side = str(offer_side_value or "bid").strip().lower()
    if offer_side not in {"bid", "ask", "both"}:
        raise HTTPException(status_code=400, detail="offer_side must be one of: bid, ask, both")
    return offer_side

def _prepare_download_request(payload: DataDownloadRequest) -> _vh._PreparedDownloadRequest:
    # "jforex" is the retired spelling of the same Dukascopy dataset; both
    # route to the in-repo pipeline, which is the only writer of
    # ohlcv/dukascopy (#488).
    source = _vh._normalize_download_source(payload.source or "dukascopy")
    request = _vh._PreparedDownloadRequest(
        source=source,
        symbols=payload.symbols,
        timeframes=payload.timeframes,
        start=payload.start,
        end=payload.end,
        offer_side=_resolve_download_offer_side(payload),
        merge_tick=bool(payload.merge_tick or payload.merge_bid_ask),
        merge_s1=bool(payload.merge_s1 or payload.merge_bid_ask),
        batch_size=_safe_int(
            payload.batch_size if payload.batch_size is not None else payload.concurrency, 10
        ),
        pause_ms=_safe_int(payload.pause_ms, 1000),
        query_timeout_seconds=_safe_int(payload.query_timeout_seconds, 900),
        symbol_list=_parse_symbol_list(payload.symbols),
        timeframe_list=[
            _vh._normalize_dukascopy_genesis_timeframe(timeframe)
            for timeframe in _vh._parse_timeframe_list(payload.timeframes)
        ],
    )
    _vh._validate_download_limits(request)
    _vh._validate_download_genesis(request)
    return request

@router.post(
    "/api/data/download",
    responses={400: {"description": "Invalid download request"}},
)
async def data_download(payload: DataDownloadRequest) -> dict[str, Any]:
    request = _prepare_download_request(payload)
    task_id = str(uuid.uuid4())
    name, description = _download_task_labels(
        request.source, request.symbol_list, request.timeframe_list
    )
    if request.source == "dukascopy":
        return _vh._start_dukascopy_download(task_id, request, name=name, description=description)
    return _vh._start_generic_download(task_id, request, name=name, description=description)

def _manual_cache_invalidation_payload(
    *,
    reason: str,
    include_validation: bool | None = None,
) -> dict[str, Any]:
    removed_entries = _vh.cache_manager.invalidate_cache(
        _vh.DATA_DIR,
        include_validation=include_validation,
        reason=reason,
    )
    _vh._invalidate_data_views_cache()
    return {
        "status": "ok",
        "removed_entries": removed_entries,
        "reason": reason,
        "include_validation": include_validation,
        "cache_stats": _vh.cache_manager.get_cache_stats(),
    }

@router.post(
    "/api/agent/convert",
    status_code=202,
    responses={400: {"description": "Invalid conversion request"}},
)
async def agent_convert(payload: AgentConvertRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
    code = str(payload.code or "")
    if not code.strip():
        raise HTTPException(status_code=400, detail="A non-empty 'code' field is required")

    provider = str(payload.provider or "").strip().lower() or DEFAULT_LLM_PROVIDER_NAME
    if provider not in AGENT_CONVERT_PROVIDER_NAMES:
        raise HTTPException(status_code=400, detail=f"Unsupported provider '{provider}'")

    model = str(payload.model or "").strip() or None
    if provider == "nim":
        model = model or DEFAULT_MODEL_NAME
        if model not in SUPPORTED_MODEL_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported model '{model}' for provider '{provider}'",
            )
    elif provider == "copilot_sdk":
        model = (
            model
            or str(os.getenv("COPILOT_SDK_MODEL") or "gpt-5-mini").strip()
            or "gpt-5-mini"
        )

    # #318: refuse a removed engine at the edge — the background task would
    # only fail later with a less actionable error.
    engine = str(payload.engine or "").strip().lower() or None
    if engine is not None and engine != "native":
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported engine '{engine}': only 'native' exists",
        )

    task_payload = {
        "code": code,
        "strategy_name": str(payload.strategy_name or "").strip() or None,
        "engine": engine,
        "provider": provider,
        "model": model,
        "symbols": (
            [str(symbol).strip().upper() for symbol in payload.symbols if str(symbol).strip()]
            if isinstance(payload.symbols, list)
            else None
        ),
        "timeframe": str(payload.timeframe or "").strip().lower() or None,
        "start": str(payload.start or "").strip() or None,
        "end": str(payload.end or "").strip() or None,
        "capital": payload.capital,
    }

    task_id = str(uuid.uuid4())
    queued = _queue_agent_task(task_id, task_payload)
    background_tasks.add_task(_launch_agent_task, task_id, task_payload)
    return queued

@router.get("/api/data/dukascopy/genesis")
async def get_dukascopy_genesis(
    symbols: str = Query(default=""),
    timeframes: str = Query(default=""),
) -> dict[str, Any]:
    requested_symbols = _parse_symbol_list(symbols)
    requested_timeframes = _vh._parse_timeframe_list(timeframes)
    genesis_index = _vh._load_dukascopy_genesis()
    coverage = _collect_dukascopy_genesis(
        genesis_index,
        symbols=requested_symbols or None,
        timeframes=requested_timeframes or None,
    )
    return {
        "source": "dukascopy",
        "coverage": coverage,
    }

@router.get("/api/data/dukascopy/instruments")
async def get_dukascopy_instruments() -> dict[str, Any]:
    """Every instrument the Dukascopy feed registry can serve.

    The download modal's symbol picker is searchable over this list; the
    registry (~1600 entries) is the same one ``update_dataset`` resolves
    against, so anything listed here passes request validation.
    """
    from data_tools.dukascopy import instruments as dukascopy_instruments

    return {
        "source": "dukascopy",
        "instruments": [
            {
                "symbol": inst.symbol,
                "name": inst.name,
                "asset_class": inst.asset_class,
                "start_tick": (
                    inst.start_tick.isoformat() if inst.start_tick else None
                ),
            }
            for inst in dukascopy_instruments.registry()
        ],
    }

@router.get("/api/data/check")
async def data_check(
    symbol: str = Query(default=""),
    timeframe: str = Query(default="1d"),
    start: str = Query(default=""),
    end: str = Query(default=""),
) -> dict[str, Any]:
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = _vh.normalize_timeframe(str(timeframe or "").strip())
    if not normalized_symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    if not normalized_timeframe:
        raise HTTPException(status_code=400, detail="timeframe is required")

    # The first check after a change of the store builds the index: off the event loop.
    index = await asyncio.to_thread(_vh._cached_ohlcv_availability_index)
    result = _vh._data_check_result(
        symbol=normalized_symbol,
        timeframe=normalized_timeframe,
        start=start,
        end=end,
        availability_index=index,
    )
    return {
        "available": bool(result.get("available")),
        "missing_range": result.get("missing_range"),
    }

@router.post(
    "/api/data/resample",
    responses={400: {"description": "source_path is not a parquet file in the data directory"}},
)
async def data_resample(payload: DataResampleRequest) -> dict[str, Any]:
    target_timeframes = payload.target_timeframes
    source_path = _vh._contained_client_data_file(
        payload.source_path, allowed_suffix=_vh.OHLCV_PARQUET_SUFFIX
    )
    if source_path is None:
        raise HTTPException(
            status_code=400,
            detail="source_path must be a parquet file inside the OHLCV data directory",
        )
    task_id = str(uuid.uuid4())
    cmd = [
        sys.executable,
        "-u",
        "-m",
        "data_tools.resample",
        "--source",
        str(source_path),
        "--timeframes",
        target_timeframes,
    ]
    result = _vh._start_data_task(
        task_id,
        cmd,
        total_items=1,
        name="Resample data",
        description=f"Resample {source_path.name or source_path} into {target_timeframes}.",
        source="resample",
    )
    _vh._apply_recovery_data_metadata(
        task_id,
        command=[str(part) for part in cmd],
        downloader="resample",
        task_spec={
            "version": _vh._RECOVERY_SPEC_VERSION,
            "kind": "data",
            "operation": "resample",
            "source_path": str(source_path),
            "target_timeframes": [
                item.strip().lower()
                for item in str(target_timeframes).split(",")
                if item.strip()
            ],
        },
    )
    return result

@router.post("/api/data/harvest")
async def data_harvest(payload: DataHarvestRequest) -> dict[str, Any]:
    source = str(payload.source or "dukascopy").strip().lower()
    if source != "dukascopy":
        raise HTTPException(status_code=400, detail="Smart Harvest currently supports only source='dukascopy'")

    symbol = str(payload.symbol or "").strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="symbol is required")

    asset_class = str(payload.asset_class or "").strip().lower()
    start = str(payload.start or "").strip()

    task_id = str(uuid.uuid4())
    cmd = [
        sys.executable,
        "-u",
        "-m",
        "scripts.adaptive_harvester",
        "--symbol",
        symbol,
    ]
    if asset_class:
        cmd.extend(["--asset_class", asset_class])
    if start:
        cmd.extend(["--start", start])

    result = _vh._start_data_task(
        task_id,
        cmd,
        total_items=1,
        name=f"Smart Harvest {symbol}",
        description=f"Adaptive auto-tuned Dukascopy harvest for {symbol}.",
        source="harvest",
    )
    _vh._apply_recovery_data_metadata(
        task_id,
        command=[str(part) for part in cmd],
        downloader="harvest",
        task_spec={
            "version": _vh._RECOVERY_SPEC_VERSION,
            "kind": "data",
            "operation": "harvest",
            "source": "dukascopy",
            "symbols": [symbol],
            "asset_class": asset_class or None,
            "start": start or None,
        },
        symbols=[symbol],
        start=start or None,
    )
    return result

@router.post("/api/data/validate")
async def data_validate(payload: DataValidateRequest) -> dict[str, Any]:
    task_id = str(uuid.uuid4())
    cmd = [sys.executable, "-u", "-m", "data_tools.validate", "--data-dir", str(_vh.DATA_DIR)]
    if payload.symbol:
        cmd.extend(["--symbol", payload.symbol])
    if payload.report:
        cmd.extend(["--report", payload.report])
    result = _vh._start_data_task(
        task_id,
        cmd,
        total_items=1,
        name="Validate data",
        description="Validate OHLCV data quality and structure.",
        source="validate",
    )
    _vh._apply_recovery_data_metadata(
        task_id,
        command=[str(part) for part in cmd],
        downloader="validate",
        task_spec={
            "version": _vh._RECOVERY_SPEC_VERSION,
            "kind": "data",
            "operation": "validate",
            "symbol": str(payload.symbol).strip().upper() if payload.symbol else None,
            "report": str(payload.report).strip() if payload.report else None,
        },
        symbols=[str(payload.symbol).strip().upper()] if payload.symbol else None,
    )
    return result

@router.post("/api/data/calibrate")
async def data_calibrate(payload: DataCalibrateRequest) -> dict[str, Any]:
    symbols = str(payload.symbols or "").strip()
    if not symbols:
        raise HTTPException(status_code=400, detail="symbols is required")

    task_id = str(uuid.uuid4())
    cmd = [
        sys.executable,
        "-u",
        "-m",
        "data_tools.dukascopy_discovery",
        "--symbols",
        symbols,
        "--price-type",
        payload.price_type,
        "--start-year",
        str(payload.start_year),
        "--min-year",
        str(payload.min_year),
    ]
    if payload.timeframes:
        cmd.extend(["--timeframes", payload.timeframes])
    if payload.force:
        cmd.append("--force")
    if payload.verbose:
        cmd.append("--verbose")

    result = _vh._start_data_task(
        task_id,
        cmd,
        total_items=1,
        name="Calibrate Dukascopy genesis",
        description=f"Discover genesis boundaries for {symbols}.",
        source="calibrate",
    )
    _vh._apply_recovery_data_metadata(
        task_id,
        command=[str(part) for part in cmd],
        downloader="calibrate",
        task_spec={
            "version": _vh._RECOVERY_SPEC_VERSION,
            "kind": "data",
            "operation": "calibrate",
            "source": "dukascopy",
            "symbols": [s.strip().upper() for s in symbols.split(",") if s.strip()],
            "timeframes": (
                [tf.strip().lower() for tf in str(payload.timeframes).split(",") if tf.strip()]
                if payload.timeframes
                else []
            ),
            "price_type": str(payload.price_type or "bid").strip().lower(),
            "start_year": int(payload.start_year),
            "min_year": int(payload.min_year),
            "force": bool(payload.force),
            "verbose": bool(payload.verbose),
        },
        symbols=[s.strip().upper() for s in symbols.split(",") if s.strip()],
        timeframes=(
            [tf.strip().lower() for tf in str(payload.timeframes).split(",") if tf.strip()]
            if payload.timeframes
            else None
        ),
    )
    return result

@symbol_router.delete(
    "/api/data/symbol",
    responses={
        400: {"description": "Path query parameter is missing"},
        403: {"description": "Path is outside the OHLCV data directory or is not a parquet file"},
    },
)
async def delete_symbol_data(path: str = Query(default="")) -> dict[str, Any]:
    if not path:
        raise HTTPException(status_code=400, detail="Path required")

    # Containment must be checked on resolved paths (prefix strings can be
    # spoofed with ".." components) and deletion is restricted to the parquet
    # files the catalog manages.
    file_path = _vh._contained_client_data_file(path, allowed_suffix=_vh.OHLCV_PARQUET_SUFFIX)
    if file_path is None:
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    try:
        # Keep the source manifest consistent: a deleted parquet must not
        # stay declared or every store reader would keep resolving it. The
        # manifest is rewritten BEFORE the unlink, inside the source lock,
        # and rolled back if the unlink fails: an error then leaves the
        # file on disk still declared (recoverable) instead of a manifest
        # entry pointing at a missing parquet. A hard crash between the
        # manifest write and the unlink still leaves an undeclared orphan —
        # the unavoidable residue of a two-file commit.
        entry = _vh.ohlcv_store.entry_for_path(_vh.DATA_DIR, file_path)
        if entry is not None:
            with _vh.ohlcv_store.manifest_update_lock(_vh.DATA_DIR, entry.source):
                # read_manifest returns a private copy of the cached
                # payload, safe to mutate below.
                manifest = _vh.ohlcv_store.read_manifest(_vh.DATA_DIR, entry.source)
                # Snapshot for rollback: if the unlink below fails, the
                # parquet is still on disk and must stay declared or the
                # dataset silently disappears from every store reader.
                manifest_snapshot = copy.deepcopy(manifest)
                meta = manifest.get(entry.symbol)
                files = meta.get("files") if isinstance(meta, dict) else None
                if isinstance(files, dict):
                    files.pop(file_path.name, None)
                    if files:
                        _vh.ohlcv_store.write_manifest(_vh.DATA_DIR, entry.source, manifest)
                    else:
                        manifest.pop(entry.symbol, None)
                        _vh.ohlcv_store.write_manifest(_vh.DATA_DIR, entry.source, manifest)
                try:
                    file_path.unlink()
                except OSError:
                    with suppress(OSError):
                        _vh.ohlcv_store.write_manifest(
                            _vh.DATA_DIR, entry.source, manifest_snapshot
                        )
                    raise
        else:
            file_path.unlink()
        _vh.cache_manager.invalidate_cache(_vh.DATA_DIR, reason="manual")
        _vh._invalidate_data_views_cache()
        _vh._refresh_catalog()
        return {"status": "deleted"}
    except OSError as exc:
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "data deletion")) from exc

