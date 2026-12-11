"""Viewer ``services`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
import json
from datetime import (
    datetime,
    timezone,
)
from typing import (
    Any,
    Literal,
)

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
)
from sqlmodel import SQLModel

from shared.models import (
    Service,
    ServiceStatus,
    ServiceType,
)
from shared.services_store import (
    create_service,
    delete_service,
    get_service,
    list_services,
    update_service_status,
)
from viewer import http_helpers as _vh
from viewer.http_helpers import logger

router = APIRouter()


SERVICE_NOT_FOUND_DETAIL = "Service not found"

class ServiceCreateRequest(SQLModel):
    name: str
    type: Literal["discord_bot", "scheduled_job"]
    status: Literal["running", "paused", "failed", "stopped"] = "stopped"
    config: dict[str, Any] = {}

class ServiceStatusUpdateRequest(SQLModel):
    status: Literal["running", "paused", "failed", "stopped"]

SERVICE_STALE_AFTER_SECONDS = 120

def _serialize_service_payload(service: Service) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    last_activity = service.last_activity
    if last_activity is not None and last_activity.tzinfo is None:
        # Stored naive-UTC; comparing it against an aware `now` would raise.
        last_activity = last_activity.replace(tzinfo=timezone.utc)
    age_seconds = (now - last_activity).total_seconds() if last_activity else None
    last_attempt = service.last_attempt_at
    if last_attempt is not None and last_attempt.tzinfo is None:
        last_attempt = last_attempt.replace(tzinfo=timezone.utc)
    attempt_age = (
        (now - last_attempt).total_seconds() if last_attempt else None
    )
    payload = {
        "id": str(service.id),
        "name": service.name,
        "type": service.type.value,
        "status": service.status.value,
        "config": service.config or {},
        "last_activity": service.last_activity.isoformat() if service.last_activity else None,
        # "When did this last work?" and "when did anyone last try?" are different
        # questions. Only the second one tells an operator whether the process is
        # still making an effort - a service failing for days shows a stale
        # `last_activity` and looks idle, when it is retrying.
        "last_attempt_at": (
            service.last_attempt_at.isoformat() if service.last_attempt_at else None
        ),
        "last_attempt_age_seconds": (
            None if attempt_age is None else max(0.0, attempt_age)
        ),
        # `status` alone cannot distinguish a live-but-idle service from a dead
        # one, which is exactly the ambiguity a heartbeat exists to remove.
        "last_activity_age_seconds": None if age_seconds is None else max(0.0, age_seconds),
        "is_stale": last_activity is None or age_seconds > SERVICE_STALE_AFTER_SECONDS,
        # Discord signal ingestion was removed: stored discord_bot rows are
        # retired - nothing runs them, so the UI marks them instead of
        # showing a RUNNING nothing executes.
        "retired": service.type == ServiceType.DISCORD_BOT,
        "created_at": service.created_at.isoformat(),
    }
    safe_payload = _vh.redact_value(payload)
    return safe_payload if isinstance(safe_payload, dict) else {}

@router.get("/api/services")
async def get_services_endpoint(
    type: str | None = Query(default=None),  # noqa: A002 - follows API contract
) -> list[dict[str, Any]]:
    normalized_type = str(type or "").strip().lower()
    selected_type: ServiceType | None = None
    if normalized_type:
        if normalized_type not in {ServiceType.DISCORD_BOT.value, ServiceType.SCHEDULED_JOB.value}:
            raise HTTPException(status_code=400, detail="type must be 'discord_bot' or 'scheduled_job'")
        selected_type = ServiceType(normalized_type)
    services = await asyncio.to_thread(list_services, service_type=selected_type)
    return [_serialize_service_payload(service) for service in services]

@router.post("/api/services", status_code=201)
async def create_service_endpoint(payload: ServiceCreateRequest) -> dict[str, Any]:
    if str(payload.type or "").strip().lower() == ServiceType.DISCORD_BOT.value:
        raise HTTPException(
            status_code=400,
            detail=(
                "service type 'discord_bot' is retired: Discord signal ingestion "
                "was removed and nothing can run one"
            ),
        )
    try:
        service = Service(
            name=str(payload.name or "").strip(),
            type=ServiceType(payload.type),
            status=ServiceStatus(payload.status),
            config=dict(payload.config or {}),
            created_at=datetime.now(timezone.utc),
        )
        created = await asyncio.to_thread(create_service, service)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    return _serialize_service_payload(created)

@router.get("/api/services/{service_id}")
async def get_service_endpoint(service_id: str) -> dict[str, Any]:
    service = await asyncio.to_thread(get_service, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail=SERVICE_NOT_FOUND_DETAIL)
    return _serialize_service_payload(service)

@router.put("/api/services/{service_id}/status")
async def update_service_status_endpoint(
    service_id: str,
    payload: ServiceStatusUpdateRequest,
) -> dict[str, Any]:
    try:
        # This endpoint IS the operator setting or clearing a pause, so the
        # PAUSED floor does not apply here - it is the one caller allowed to
        # overwrite a paused row, and it has to be explicit that it is.
        updated = await asyncio.to_thread(
            update_service_status,
            service_id,
            payload.status,
            respect_operator_intent=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=SERVICE_NOT_FOUND_DETAIL)
    return _serialize_service_payload(updated)

@router.delete("/api/services/{service_id}")
async def delete_service_endpoint(service_id: str) -> dict[str, Any]:
    deleted = await asyncio.to_thread(delete_service, service_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=SERVICE_NOT_FOUND_DETAIL)
    return {"status": "deleted", "id": service_id}

def _service_log_tokens(service: Service) -> set[str]:
    tokens: set[str] = set()
    for value in (
        str(service.id),
        str(service.name or ""),
        str((service.config or {}).get("channel_id") or ""),
        str((service.config or {}).get("token_env_key") or ""),
    ):
        token = value.strip().lower()
        if token:
            tokens.add(token)
    return tokens

def _entry_matches_service_log(entry: dict[str, Any], *, service: Service, tokens: set[str]) -> bool:
    line = str(entry.get("line") or "")
    line_lower = line.lower()
    if any(token in line_lower for token in tokens):
        return True

    path_name = str(entry.get("path") or "").lower()
    if any(token in path_name for token in tokens):
        return True

    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        payload = None

    if payload is not None:
        payload_blob = json.dumps(payload, default=str).lower()
        if any(token in payload_blob for token in tokens):
            return True

    if service.type.value == "discord_bot":
        discord_markers = ("discord", "webhook", "signal", "channel")
        if any(marker in line_lower for marker in discord_markers):
            return True
        if payload is not None:
            payload_blob = json.dumps(payload, default=str).lower()
            if any(marker in payload_blob for marker in discord_markers):
                return True

    return False

@router.get("/api/services/{service_id}/logs")
async def get_service_logs_endpoint(
    service_id: str,
    lines: int = Query(default=200, ge=1, le=100000),
    level: str = Query(default=""),
    search: str = Query(default=""),
) -> _vh.LogContentModel:
    service = await asyncio.to_thread(get_service, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail=SERVICE_NOT_FOUND_DETAIL)
    try:
        entries = _vh.legacy_viewer._collect_log_entries(
            _vh.legacy_viewer._available_log_files(),
            predicate=_vh._log_entry_level_search_predicate(level, search),
        )
        service_terms = _service_log_tokens(service)
        entries = [
            entry
            for entry in entries
            if _entry_matches_service_log(entry, service=service, tokens=service_terms)
        ]
        total_lines = len(entries)
        response_limit = min(lines, _vh._TASK_LOG_RESPONSE_MAX_LINES)
        recent_entries = entries[-response_limit:] if len(entries) > response_limit else entries
        return _vh.LogContentModel(
            name=f"service:{service.name}",
            lines=[entry["line"] for entry in recent_entries],
            total_lines=total_lines,
        )
    except Exception as exc:
        logger.exception("Failed to load service logs for %s: %s", service_id, exc)
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "service logs")) from exc

