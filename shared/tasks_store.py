"""Background-task and verification-evidence storage.

Split out of ``shared/database.py`` by owner: task status helpers, the
``background_tasks``/``verification_evidence`` tables and their readers and
writers live here.
"""

from __future__ import annotations

import os
import re
from collections.abc import (
    Mapping,
)
from typing import (
    Any,
)
from uuid import (
    uuid4,
)

from sqlmodel import (
    Session,
    select,
)

from shared.db.core import (
    _detect_git_sha,
    _now_iso,
    _safe_duration_seconds,
    get_session,
    init_db,
)
from shared.db.models import (
    BackgroundTaskRecord,
    VerificationEvidenceModel,
)
from shared.logging import get_logger
from shared.models import (
    VerificationEvidenceRecord,
    VerificationEvidenceStatus,
)

logger = get_logger("database")


_EXECUTABLE_COMMAND_KEYS = frozenset(
    {"argv", "cmd", "command", "commandline", "entrypoint", "executable", "shell"}
)

TASK_STATUS_VALUES = frozenset(
    {
        "queued",
        "starting",
        "running",
        "paused",
        "completed",
        "failed",
        "cancelled",
        "interrupted",
        "partial",
        "skipped",
        "manual_required",
        "cleanup_pending",
        "cleanup_exhausted",
    }
)

ACTIVE_TASK_STATUSES = frozenset({"queued", "starting", "running", "paused"})

FINAL_TASK_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "interrupted",
        "partial",
        "skipped",
        "manual_required",
        "cleanup_pending",
        "cleanup_exhausted",
    }
)

_FINAL_TASK_STATUSES = FINAL_TASK_STATUSES

_TASK_STATUS_TO_EVIDENCE_STATUS = {
    "queued": VerificationEvidenceStatus.PARTIAL.value,
    "starting": VerificationEvidenceStatus.PARTIAL.value,
    "running": VerificationEvidenceStatus.PARTIAL.value,
    "paused": VerificationEvidenceStatus.PARTIAL.value,
    "completed": VerificationEvidenceStatus.SUCCESS.value,
    "failed": VerificationEvidenceStatus.FAILED.value,
    "cancelled": VerificationEvidenceStatus.SKIPPED.value,
    "interrupted": VerificationEvidenceStatus.FAILED.value,
    "partial": VerificationEvidenceStatus.PARTIAL.value,
    "skipped": VerificationEvidenceStatus.SKIPPED.value,
    "manual_required": VerificationEvidenceStatus.FAILED.value,
    "cleanup_pending": VerificationEvidenceStatus.PARTIAL.value,
    "cleanup_exhausted": VerificationEvidenceStatus.FAILED.value,
}



def normalize_task_status(status: object) -> str:
    normalized = str(status or "").strip().lower()
    if normalized not in TASK_STATUS_VALUES:
        raise ValueError(f"unknown task status: {status!r}")
    return normalized



def _strip_executable_command_fields(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip_executable_command_fields(child)
            for key, child in value.items()
            if re.sub(r"[^a-z0-9]", "", str(key).lower()) not in _EXECUTABLE_COMMAND_KEYS
        }
    if isinstance(value, list):
        return [_strip_executable_command_fields(child) for child in value]
    if isinstance(value, tuple):
        return tuple(_strip_executable_command_fields(child) for child in value)
    return value



def is_final_task_status(status: object) -> bool:
    """True when ``status`` is a known final background-task status."""
    try:
        return normalize_task_status(status) in FINAL_TASK_STATUSES
    except ValueError:
        return False



_MANUAL_VALIDATION_CATEGORIES = {
    "discord",
    "discord_bot",
    "scheduler",
    "service",
    "daemon",
    "websocket",
    "provider",
    "live",
}



def _normalize_evidence_status(value: str) -> str:
    normalized = str(value or "").strip().lower()
    allowed = {item.value for item in VerificationEvidenceStatus}
    if normalized not in allowed:
        raise ValueError(f"Invalid verification evidence status '{value}'")
    return normalized



def _verification_evidence_core_fields(row: VerificationEvidenceModel) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "run_id": str(row.run_id or ""),
        "component": str(row.component or ""),
        "flow_name": str(row.flow_name or ""),
        "category": str(row.category or ""),
        "status": str(row.status or VerificationEvidenceStatus.SKIPPED.value),
        "started_at": str(row.started_at or ""),
        "finished_at": str(row.finished_at or ""),
        "duration_seconds": (
            float(row.duration_seconds) if row.duration_seconds is not None else None
        ),
        "git_sha": str(row.git_sha or ""),
    }



def _verification_evidence_context_fields(
    row: VerificationEvidenceModel,
) -> dict[str, Any]:
    return {
        "environment": str(row.environment or ""),
        "mode": str(row.mode or ""),
        "metadata": dict(row.metadata_json or {}),
        "error_summary": str(row.error_summary or "") or None,
        "evidence_ref": str(row.evidence_ref or "") or None,
        "manual_validation_required": bool(row.manual_validation_required),
        "source": str(row.source or ""),
        "created_at": str(row.created_at or ""),
        "updated_at": str(row.updated_at or ""),
    }



def _verification_evidence_payload(row: VerificationEvidenceModel) -> dict[str, Any]:
    payload = _verification_evidence_core_fields(row)
    payload.update(_verification_evidence_context_fields(row))
    return payload



def _serialize_verification_evidence(row: VerificationEvidenceModel) -> dict[str, Any]:
    return _verification_evidence_payload(row)



def _normalize_task_record(row: Any) -> BackgroundTaskRecord | None:
    if row is None:
        return None
    if isinstance(row, BackgroundTaskRecord):
        return row
    if hasattr(row, "_mapping"):
        values = list(row._mapping.values())
        if values:
            return _normalize_task_record(values[0])
        return None
    if isinstance(row, (tuple, list)):
        return _normalize_task_record(row[0]) if row else None
    return None



def _validated_evidence_identifiers(
    *,
    component: str,
    flow_name: str,
    category: str,
) -> tuple[str, str, str]:
    """Validate and normalize the required evidence identifier fields."""
    normalized_component = str(component or "").strip()
    if not normalized_component:
        raise ValueError("component is required")
    normalized_flow_name = str(flow_name or "").strip()
    if not normalized_flow_name:
        raise ValueError("flow_name is required")
    normalized_category = str(category or "").strip().lower()
    if not normalized_category:
        raise ValueError("category is required")
    return normalized_component, normalized_flow_name, normalized_category



def _verification_evidence_run_record(
    session: Session,
    *,
    run_id: str,
    now_iso: str,
) -> VerificationEvidenceModel:
    """Load the existing evidence row for a run or create a fresh one."""
    existing = session.exec(
        select(VerificationEvidenceModel)
        .where(VerificationEvidenceModel.run_id == run_id)
        .limit(1)
    ).first()
    record = existing if isinstance(existing, VerificationEvidenceModel) else None
    if record is None:
        record = VerificationEvidenceModel(
            id=str(uuid4()),
            run_id=run_id,
            created_at=now_iso,
        )
    return record



def _verification_evidence_schedule(
    record: VerificationEvidenceModel,
    *,
    started_at: str | None,
    finished_at: str | None,
    duration_seconds: float | None,
    now_iso: str,
) -> tuple[str, str, float]:
    """Resolve started/finished timestamps and duration for an evidence upsert."""
    started_value = str(started_at or "").strip()
    if not started_value:
        started_value = str(record.started_at or "").strip() or now_iso
    finished_value = str(finished_at or "").strip()
    if not finished_value:
        finished_value = str(record.finished_at or "").strip() or now_iso

    safe_duration = _safe_duration_seconds(
        started_at=started_value,
        finished_at=finished_value,
        duration_seconds=duration_seconds,
    )
    if (
        duration_seconds is None
        and not str(started_at or "").strip()
        and not str(finished_at or "").strip()
        and record.duration_seconds is not None
    ):
        safe_duration = float(record.duration_seconds)
    return started_value, finished_value, safe_duration



def upsert_verification_evidence(
    *,
    component: str,
    flow_name: str,
    category: str,
    status: VerificationEvidenceStatus | str,
    started_at: str | None = None,
    finished_at: str | None = None,
    duration_seconds: float | None = None,
    git_sha: str | None = None,
    environment: str | None = None,
    mode: str | None = None,
    metadata: dict[str, Any] | None = None,
    error_summary: str | None = None,
    evidence_ref: str | None = None,
    manual_validation_required: bool = False,
    source: str = "",
    run_id: str | None = None,
) -> VerificationEvidenceRecord:
    normalized_component, normalized_flow_name, normalized_category = (
        _validated_evidence_identifiers(component=component, flow_name=flow_name, category=category)
    )

    status_value = status.value if isinstance(status, VerificationEvidenceStatus) else str(status)
    normalized_status = _normalize_evidence_status(status_value)
    now_iso = _now_iso()
    normalized_run_id = str(run_id or "").strip() or str(uuid4())
    normalized_metadata = dict(metadata or {})
    normalized_source = str(source or "").strip().lower()
    normalized_environment = str(environment or os.environ.get("APP_ENV", "local")).strip().lower()
    normalized_mode = str(mode or "").strip().lower()
    normalized_git_sha = str(git_sha or _detect_git_sha()).strip()
    normalized_error = str(error_summary or "").strip()
    normalized_evidence_ref = str(evidence_ref or "").strip()
    init_db()
    with get_session() as session:
        record = _verification_evidence_run_record(session, run_id=normalized_run_id, now_iso=now_iso)

        started_value, finished_value, safe_duration = _verification_evidence_schedule(
            record,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_seconds,
            now_iso=now_iso,
        )

        record.component = normalized_component
        record.flow_name = normalized_flow_name
        record.category = normalized_category
        record.status = normalized_status
        record.started_at = started_value
        record.finished_at = finished_value
        record.duration_seconds = safe_duration
        record.git_sha = normalized_git_sha
        record.environment = normalized_environment
        record.mode = normalized_mode
        record.metadata_json = normalized_metadata
        record.error_summary = normalized_error
        record.evidence_ref = normalized_evidence_ref
        record.manual_validation_required = bool(manual_validation_required)
        record.source = normalized_source
        record.updated_at = now_iso
        if not str(record.created_at or "").strip():
            record.created_at = now_iso

        session.add(record)
        session.commit()
        session.refresh(record)
        payload = _serialize_verification_evidence(record)
    return VerificationEvidenceRecord.model_validate(payload)



def list_verification_evidence_records(
    *,
    component: str | None = None,
    category: str | None = None,
    status: VerificationEvidenceStatus | str | None = None,
    limit: int = 200,
) -> list[VerificationEvidenceRecord]:
    init_db()
    try:
        bounded_limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        bounded_limit = 200

    normalized_component = str(component or "").strip()
    normalized_category = str(category or "").strip().lower()
    if status is not None and str(status).strip():
        raw_status = status.value if isinstance(status, VerificationEvidenceStatus) else str(status)
        normalized_status = _normalize_evidence_status(raw_status)
    else:
        normalized_status = ""

    with get_session() as session:
        statement = select(VerificationEvidenceModel)
        if normalized_component:
            statement = statement.where(VerificationEvidenceModel.component == normalized_component)
        if normalized_category:
            statement = statement.where(VerificationEvidenceModel.category == normalized_category)
        if normalized_status:
            statement = statement.where(VerificationEvidenceModel.status == normalized_status)
        rows = session.exec(
            statement.order_by(
                VerificationEvidenceModel.finished_at.desc(),
                VerificationEvidenceModel.started_at.desc(),
                VerificationEvidenceModel.updated_at.desc(),
            ).limit(bounded_limit)
        ).all()

    payload: list[VerificationEvidenceRecord] = []
    for row in rows:
        if not isinstance(row, VerificationEvidenceModel):
            continue
        payload.append(VerificationEvidenceRecord.model_validate(_serialize_verification_evidence(row)))
    return payload



def list_verification_evidence_summary(
    *,
    component: str | None = None,
    category: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    records = list_verification_evidence_records(
        component=component,
        category=category,
        limit=max(limit * 20, 400),
    )
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record in records:
        key = (record.component, record.flow_name, record.category)
        bucket = grouped.get(key)
        if bucket is None:
            bucket = {
                "component": record.component,
                "flow_name": record.flow_name,
                "category": record.category,
                "run_count": 0,
                "success_count": 0,
                "failed_count": 0,
                "partial_count": 0,
                "skipped_count": 0,
                "last_status": record.status.value,
                "last_run_at": record.finished_at or record.started_at or record.updated_at,
                "last_success_at": "",
                "last_error": "",
                "latest_git_sha": record.git_sha,
                "latest_environment": record.environment,
                "latest_mode": record.mode,
                "manual_validation_required": bool(record.manual_validation_required),
            }
            grouped[key] = bucket
        bucket["run_count"] += 1
        bucket[f"{record.status.value}_count"] += 1
        bucket["manual_validation_required"] = bool(bucket["manual_validation_required"]) or bool(
            record.manual_validation_required
        )
        if record.status == VerificationEvidenceStatus.SUCCESS and not bucket["last_success_at"]:
            bucket["last_success_at"] = record.finished_at or record.started_at or record.updated_at
        if not bucket["last_error"] and record.error_summary:
            bucket["last_error"] = record.error_summary

    items = list(grouped.values())
    items.sort(key=lambda item: str(item.get("last_run_at") or ""), reverse=True)
    bounded = max(1, min(int(limit), 2000))
    return items[:bounded]



def _task_status_to_evidence_status(task_status: str) -> str:
    normalized = normalize_task_status(task_status)
    return _TASK_STATUS_TO_EVIDENCE_STATUS[normalized]



def _task_requires_manual_validation(category: str) -> bool:
    normalized = str(category or "").strip().lower()
    if not normalized:
        return False
    return normalized in _MANUAL_VALIDATION_CATEGORIES



def _record_verification_evidence_for_task(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_at: str,
    updated_at: str,
) -> None:
    category = str(config_json.get("category") or task_type or "task").strip().lower()
    evidence_status = _task_status_to_evidence_status(status)
    started_at = str(config_json.get("started_at") or created_at or "").strip()
    finished_at = str(config_json.get("finished_at") or updated_at or "").strip()
    error_summary = ""
    if evidence_status in {VerificationEvidenceStatus.FAILED.value, VerificationEvidenceStatus.PARTIAL.value}:
        error_summary = str(config_json.get("error") or progress_message or "").strip()

    metadata = {
        "task_id": task_id,
        "task_type": task_type,
        "task_status": status,
        "task_name": name,
        "task_description": description,
        "task_source": source,
        "progress_message": progress_message,
        "total_items": config_json.get("total_items"),
        "result": config_json.get("result"),
    }
    evidence_ref = str(config_json.get("log_file") or "").strip()
    upsert_verification_evidence(
        run_id=f"task:{task_id}",
        component=str(source or task_type or category or "task").strip().lower(),
        flow_name=str(name or task_type or "background-task").strip(),
        category=category or "task",
        status=evidence_status,
        started_at=started_at or created_at,
        finished_at=finished_at or updated_at,
        duration_seconds=config_json.get("duration_seconds"),
        mode=str(config_json.get("control_mode") or "").strip().lower(),
        metadata=metadata,
        error_summary=error_summary or None,
        evidence_ref=evidence_ref or None,
        manual_validation_required=_task_requires_manual_validation(category),
        source=source or "task",
    )



def _build_background_task_record(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_at: str,
    updated_at: str,
) -> BackgroundTaskRecord:
    """Create a fresh background task row with all fields populated."""
    return BackgroundTaskRecord(
        id=task_id,
        type=task_type,
        status=status,
        config_json=config_json,
        progress_message=str(progress_message or ""),
        name=str(name or ""),
        description=str(description or ""),
        source=str(source or ""),
        created_at=created_at,
        updated_at=updated_at,
    )



def _update_background_task_record(
    record: BackgroundTaskRecord,
    *,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_at: str | None,
    created_value: str,
    updated_value: str,
) -> None:
    """Overwrite an existing background task row in place."""
    record.type = task_type
    record.status = status
    record.config_json = config_json
    record.progress_message = str(progress_message or "")
    record.name = str(name or "")
    record.description = str(description or "")
    record.source = str(source or "")
    if created_at or not str(record.created_at or "").strip():
        record.created_at = created_value
    record.updated_at = updated_value



def _record_task_completion_evidence(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any],
    progress_message: str,
    name: str,
    description: str,
    source: str,
    created_value: str,
    updated_value: str,
) -> None:
    """Mirror a finished task into verification evidence, logging on failure."""
    try:
        _record_verification_evidence_for_task(
            task_id=task_id,
            task_type=task_type,
            status=status,
            config_json=config_json,
            progress_message=str(progress_message or ""),
            name=str(name or ""),
            description=str(description or ""),
            source=str(source or ""),
            created_at=created_value,
            updated_at=updated_value,
        )
    except Exception as exc:
        logger.warning(
            "Failed to record verification evidence for task %s: %s",
            task_id,
            exc,
        )



def upsert_background_task_record(
    *,
    task_id: str,
    task_type: str,
    status: str,
    config_json: dict[str, Any] | None = None,
    progress_message: str = "",
    name: str = "",
    description: str = "",
    source: str = "",
    created_at: str | None = None,
    updated_at: str | None = None,
) -> None:
    normalized_id = str(task_id or "").strip()
    if not normalized_id:
        raise ValueError("task_id is required")

    normalized_type = str(task_type or "").strip() or "unknown"
    normalized_status = normalize_task_status(status)
    normalized_config = _strip_executable_command_fields(dict(config_json or {}))
    now_iso = _now_iso()
    created_value = str(created_at or "").strip() or now_iso
    updated_value = str(updated_at or "").strip() or now_iso

    init_db()
    with get_session() as session:
        record = session.get(BackgroundTaskRecord, normalized_id)
        if record is None:
            record = _build_background_task_record(
                task_id=normalized_id,
                task_type=normalized_type,
                status=normalized_status,
                config_json=normalized_config,
                progress_message=progress_message,
                name=name,
                description=description,
                source=source,
                created_at=created_value,
                updated_at=updated_value,
            )
        else:
            _update_background_task_record(
                record,
                task_type=normalized_type,
                status=normalized_status,
                config_json=normalized_config,
                progress_message=progress_message,
                name=name,
                description=description,
                source=source,
                created_at=created_at,
                created_value=created_value,
                updated_value=updated_value,
            )
        session.add(record)
        session.commit()

    if normalized_status in FINAL_TASK_STATUSES:
        _record_task_completion_evidence(
            task_id=normalized_id,
            task_type=normalized_type,
            status=normalized_status,
            config_json=normalized_config,
            progress_message=progress_message,
            name=name,
            description=description,
            source=source,
            created_value=created_value,
            updated_value=updated_value,
        )



def get_background_task_record(task_id: str) -> dict[str, Any] | None:
    normalized_id = str(task_id or "").strip()
    if not normalized_id:
        return None

    init_db()
    with get_session() as session:
        record = session.get(BackgroundTaskRecord, normalized_id)
    if record is None:
        return None
    return {
        "id": record.id,
        "type": record.type,
        "status": record.status,
        "config_json": dict(record.config_json or {}),
        "progress_message": str(record.progress_message or ""),
        "name": str(record.name or ""),
        "description": str(record.description or ""),
        "source": str(record.source or ""),
        "created_at": str(record.created_at or ""),
        "updated_at": str(record.updated_at or ""),
    }



def list_background_task_records(*, statuses: list[str] | None = None) -> list[dict[str, Any]]:
    init_db()
    with get_session() as session:
        statement = select(BackgroundTaskRecord)
        if statuses:
            normalized_statuses = [normalize_task_status(status) for status in statuses]
            if normalized_statuses:
                statement = statement.where(BackgroundTaskRecord.status.in_(normalized_statuses))
        rows = session.exec(
            statement.order_by(BackgroundTaskRecord.created_at.desc(), BackgroundTaskRecord.id.desc())
        ).all()

    payload: list[dict[str, Any]] = []
    for row in rows:
        record = _normalize_task_record(row)
        if record is None:
            continue
        payload.append(
            {
                "id": record.id,
                "type": record.type,
                "status": record.status,
                "config_json": dict(record.config_json or {}),
                "progress_message": str(record.progress_message or ""),
                "name": str(record.name or ""),
                "description": str(record.description or ""),
                "source": str(record.source or ""),
                "created_at": str(record.created_at or ""),
                "updated_at": str(record.updated_at or ""),
            }
        )
    return payload



def mark_background_tasks_interrupted(
    *,
    from_statuses: list[str] | tuple[str, ...] = ("queued", "running"),
) -> list[dict[str, Any]]:
    normalized = [normalize_task_status(status) for status in from_statuses]
    if not normalized:
        return []

    init_db()
    now_iso = _now_iso()
    with get_session() as session:
        rows = session.exec(
            select(BackgroundTaskRecord).where(BackgroundTaskRecord.status.in_(normalized))
        ).all()
        interrupted: list[dict[str, Any]] = []
        for row in rows:
            record = _normalize_task_record(row)
            if record is None:
                continue
            record.status = "interrupted"
            record.progress_message = "Interrupted by server restart"
            record.updated_at = now_iso
            session.add(record)
            interrupted.append(
                {
                    "id": record.id,
                    "type": record.type,
                    "status": record.status,
                    "config_json": dict(record.config_json or {}),
                    "progress_message": str(record.progress_message or ""),
                    "name": str(record.name or ""),
                    "description": str(record.description or ""),
                    "source": str(record.source or ""),
                    "created_at": str(record.created_at or ""),
                    "updated_at": str(record.updated_at or ""),
                }
            )
        session.commit()
    return interrupted



def delete_background_task_record(task_id: str) -> bool:
    normalized_id = str(task_id or "").strip()
    if not normalized_id:
        return False

    init_db()
    with get_session() as session:
        record = session.get(BackgroundTaskRecord, normalized_id)
        if record is None:
            return False
        session.delete(record)
        session.commit()
    return True
