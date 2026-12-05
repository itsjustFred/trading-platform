"""Viewer ``verification`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
from typing import (
    Any,
    Literal,
)

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
)
from pydantic import Field as PydanticField
from sqlmodel import SQLModel

from shared.models import (
    VerificationEvidenceRecord,
    VerificationEvidenceSummary,
)
from shared.tasks_store import (
    list_verification_evidence_records,
    list_verification_evidence_summary,
    upsert_verification_evidence,
)
from viewer import http_helpers as _vh

router = APIRouter()



class VerificationEvidenceCreateRequest(SQLModel):
    component: str
    flow_name: str
    category: str
    status: Literal["success", "failed", "partial", "skipped"]
    started_at: str | None = None
    finished_at: str | None = None
    duration_seconds: float | None = None
    git_sha: str | None = None
    environment: str | None = None
    mode: str | None = None
    evidence_metadata: dict[str, Any] = PydanticField(default_factory=dict, alias="metadata")
    error_summary: str | None = None
    evidence_ref: str | None = None
    manual_validation_required: bool = False
    source: str = ""
    run_id: str | None = None

@router.get("/api/verification/evidence")
async def get_verification_evidence(
    component: str = Query(default=""),
    category: str = Query(default=""),
    status: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=2000),
) -> list[VerificationEvidenceRecord]:
    try:
        return await asyncio.to_thread(
            list_verification_evidence_records,
            component=str(component or "").strip() or None,
            category=str(category or "").strip() or None,
            status=str(status or "").strip() or None,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc

@router.get("/api/verification/evidence/summary")
async def get_verification_evidence_summary(
    component: str = Query(default=""),
    category: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=2000),
) -> list[VerificationEvidenceSummary]:
    try:
        return await asyncio.to_thread(
            list_verification_evidence_summary,
            component=str(component or "").strip() or None,
            category=str(category or "").strip() or None,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc

@router.post(
    "/api/verification/evidence",

    status_code=201,
)
async def create_verification_evidence(
    payload: VerificationEvidenceCreateRequest,
) -> VerificationEvidenceRecord:
    try:
        return await asyncio.to_thread(
            upsert_verification_evidence,
            component=str(payload.component or "").strip(),
            flow_name=str(payload.flow_name or "").strip(),
            category=str(payload.category or "").strip(),
            status=payload.status,
            started_at=payload.started_at,
            finished_at=payload.finished_at,
            duration_seconds=payload.duration_seconds,
            git_sha=payload.git_sha,
            environment=payload.environment,
            mode=payload.mode,
            metadata=dict(payload.evidence_metadata or {}),
            error_summary=payload.error_summary,
            evidence_ref=payload.evidence_ref,
            manual_validation_required=payload.manual_validation_required,
            source=payload.source,
            run_id=payload.run_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc

