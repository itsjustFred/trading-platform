"""Viewer ``logs`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
)
from sqlmodel import SQLModel

from viewer import http_helpers as _vh
from viewer.http_helpers import logger

router = APIRouter()


ALL_LOGS_NAME = _vh.legacy_viewer.ALL_LOGS_NAME

class LogFileModel(SQLModel):
    name: str
    size_bytes: int
    modified: str | None = None

@router.get("/api/logs")
async def list_logs() -> list[LogFileModel]:
    log_files = _vh.legacy_viewer._available_log_files()
    total_size = sum(path.stat().st_size for path in log_files) if log_files else 0
    latest_modified = (
        max(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc) for path in log_files).isoformat()
        if log_files
        else None
    )

    logs: list[LogFileModel] = [
        LogFileModel(name=ALL_LOGS_NAME, size_bytes=total_size, modified=latest_modified)
    ]
    logs.extend(
        LogFileModel(
            name=log_file.name,
            size_bytes=log_file.stat().st_size,
            modified=datetime.fromtimestamp(log_file.stat().st_mtime, tz=timezone.utc).isoformat(),
        )
        for log_file in log_files
    )
    return logs

@router.get("/api/logs/{log_name}")
async def get_log(
    log_name: str,
    lines: int = Query(default=200, ge=1, le=100000),
    level: str = Query(default=""),
    search: str = Query(default=""),
) -> _vh.LogContentModel:
    if log_name == ALL_LOGS_NAME:
        paths = _vh.legacy_viewer._available_log_files()
    else:
        # A NUL byte is an unparseable name rather than an escape: keep the
        # 400 this endpoint has always answered for it, and the 403 for a
        # name that resolves outside the log directory. safe_join refuses both
        # with PathContainmentError, which the branch below maps to 403, so
        # this guard is what preserves the historical 400 for the NUL case.
        if "\x00" in log_name:
            raise HTTPException(status_code=400, detail="Invalid log path")
        try:
            path = _vh.safe_join(_vh.LOG_DIR, log_name)
        except _vh.PathContainmentError:
            raise HTTPException(status_code=403, detail="Access denied") from None
        paths = [path] if path.exists() else []

    if log_name != ALL_LOGS_NAME and not paths:
        raise HTTPException(status_code=404, detail="Log file not found")

    try:
        entries = _vh.legacy_viewer._collect_log_entries(
            paths,
            predicate=_vh._log_entry_level_search_predicate(level, search),
        )
        if log_name == ALL_LOGS_NAME:
            entries.sort(
                key=lambda item: (
                    item["timestamp"] is None,
                    item["timestamp"] or datetime.max.replace(tzinfo=timezone.utc),
                    item["path"],
                    item["line_number"],
                )
            )

        total_lines = len(entries)
        response_limit = min(lines, _vh._TASK_LOG_RESPONSE_MAX_LINES)
        recent_entries = entries[-response_limit:] if len(entries) > response_limit else entries
        return _vh.LogContentModel(
            name=log_name,
            lines=[entry["line"] for entry in recent_entries],
            total_lines=total_lines,
        )
    except Exception as exc:
        logger.exception("Failed to read log '%s': %s", log_name, exc)
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "log read")) from exc

