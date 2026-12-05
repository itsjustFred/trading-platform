"""Service registry storage (signal bots, scheduled jobs).

Split out of ``shared/database.py`` by owner (S01): scheduler and viewer
read and write the ``services`` table through this module.
"""
from __future__ import annotations

from datetime import (
    datetime,
)
from typing import (
    Any,
)

from sqlalchemy import (
    JSON,
    Column,
    UniqueConstraint,
    or_,
    update,
)
from sqlmodel import (
    Field,
    SQLModel,
    select,
)

from shared.db.core import (
    _utcnow_naive,
    get_session,
    init_db,
)
from shared.logging import get_logger
from shared.models import (
    Service,
    ServiceStatus,
    ServiceType,
)

logger = get_logger("database")





class ServiceModel(SQLModel, table=True):
    __tablename__ = "services"
    __table_args__ = (UniqueConstraint("name", "type", name="uq_services_name_type"),)

    id: str = Field(primary_key=True)
    name: str = Field(index=True)
    type: str = Field(index=True)
    status: str = Field(default=ServiceStatus.STOPPED.value, index=True)
    config_json: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("config", JSON, nullable=False),
    )
    last_activity: datetime | None = Field(default=None, index=True)
    # When the service was last *tried*, successfully or not. `last_activity`
    # only advances on a successful read, so a service failing for days keeps
    # showing the last time it worked and reads as idle when it is retrying.
    last_attempt_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=_utcnow_naive, index=True)
    updated_at: datetime = Field(default_factory=_utcnow_naive, index=True)

    @classmethod
    def from_service(cls, service: Service) -> "ServiceModel":
        now = _utcnow_naive()
        return cls(
            id=str(service.id),
            name=str(service.name or "").strip(),
            type=str(service.type.value if isinstance(service.type, ServiceType) else service.type),
            status=str(
                service.status.value
                if isinstance(service.status, ServiceStatus)
                else service.status
            ),
            config_json=dict(service.config or {}),
            last_activity=service.last_activity,
            last_attempt_at=service.last_attempt_at,
            created_at=service.created_at,
            updated_at=now,
        )

    def to_service(self) -> Service:
        service_type = str(self.type or "").strip().lower()
        service_status = str(self.status or "").strip().lower()
        try:
            parsed_type = ServiceType(service_type)
        except ValueError:
            parsed_type = ServiceType.SCHEDULED_JOB
        try:
            parsed_status = ServiceStatus(service_status)
        except ValueError:
            parsed_status = ServiceStatus.STOPPED
        return Service(
            id=self.id,
            name=self.name,
            type=parsed_type,
            status=parsed_status,
            config=dict(self.config_json or {}),
            last_activity=self.last_activity,
            last_attempt_at=self.last_attempt_at,
            created_at=self.created_at,
        )





def _normalize_service_type(value: ServiceType | str) -> str:
    normalized = (
        str(value.value if isinstance(value, ServiceType) else value or "").strip().lower()
    )
    if normalized not in {ServiceType.DISCORD_BOT.value, ServiceType.SCHEDULED_JOB.value}:
        raise ValueError(f"Invalid service type '{value}'")
    return normalized





def _normalize_service_status(value: ServiceStatus | str) -> str:
    normalized = (
        str(value.value if isinstance(value, ServiceStatus) else value or "").strip().lower()
    )
    if normalized not in {
        ServiceStatus.RUNNING.value,
        ServiceStatus.PAUSED.value,
        ServiceStatus.FAILED.value,
        ServiceStatus.STOPPED.value,
    }:
        raise ValueError(f"Invalid service status '{value}'")
    return normalized





def create_service(service: Service) -> Service:
    init_db()
    normalized_name = str(service.name or "").strip()
    if not normalized_name:
        raise ValueError("Service name is required")
    normalized_type = _normalize_service_type(service.type)
    normalized_status = _normalize_service_status(service.status)
    with get_session() as session:
        duplicate = session.exec(
            select(ServiceModel)
            .where(ServiceModel.name == normalized_name)
            .where(ServiceModel.type == normalized_type)
            .limit(1)
        ).first()
        if duplicate is not None:
            raise ValueError(
                f"Service '{normalized_name}' with type '{normalized_type}' already exists"
            )
        record = ServiceModel.from_service(service)
        record.name = normalized_name
        record.type = normalized_type
        record.status = normalized_status
        record.config_json = dict(service.config or {})
        if service.last_activity is not None:
            record.last_activity = service.last_activity
        session.add(record)
        session.commit()
        session.refresh(record)
    return record.to_service()





def get_service(service_id: str) -> Service | None:
    normalized_id = str(service_id or "").strip()
    if not normalized_id:
        return None
    init_db()
    with get_session() as session:
        row = session.get(ServiceModel, normalized_id)
        if row is None:
            return None
    return row.to_service()





def list_services(*, service_type: ServiceType | str | None = None) -> list[Service]:
    init_db()
    with get_session() as session:
        statement = select(ServiceModel)
        if service_type is not None:
            statement = statement.where(ServiceModel.type == _normalize_service_type(service_type))
        rows = session.exec(
            statement.order_by(ServiceModel.created_at.desc(), ServiceModel.id.desc())
        ).all()
    return [row.to_service() for row in rows]





#: Statuses only an operator sets. Automated writers (`respect_operator_intent=True`) never
#: move a service out of one of them.
_OPERATOR_INTENT_SERVICE_STATUSES = (
    ServiceStatus.PAUSED.value,
    ServiceStatus.STOPPED.value,
)





def update_service_status(
    service_id: str,
    status: ServiceStatus | str,
    *,
    last_activity: datetime | None = None,
    respect_operator_intent: bool = True,
) -> Service | None:
    """Write a service's status, with PAUSED and STOPPED as an atomic floor.

    By default (`respect_operator_intent=True`) PAUSED and STOPPED are a floor: a
    service in either state is never moved to a *different* status by this
    function, whatever the target - including an automated STOPPED landing on
    PAUSED and vice versa. Writing the status the row already has is a harmless
    no-op. The pause or stop was set by a person, and nothing the process
    observes afterwards (a message arriving, a connector failing, a reconnect
    completing, a scheduler tick) outranks that.

    The default is fail-safe: a caller that forgets the flag cannot overwrite
    operator intent. Pass `False` only when *establishing* operator intent - the
    viewer status API that sets and clears a pause or stop. Making the floor
    apply there would swallow the very request that resumes a paused service:
    the endpoint would answer 200 while the row stayed PAUSED.

    The check is a conditional ``UPDATE`` rather than read-check-write. The
    previous shape read the row, compared in Python, and wrote it back, so a
    FAILED write that committed between the read and the write silently
    overwrote PAUSED; `_recover_failed_services` then read FAILED and restarted
    the bot the operator had paused. SQLite serialises writers, so a single
    statement whose ``WHERE`` re-tests the status cannot lose that race.
    """
    normalized_id = str(service_id or "").strip()
    if not normalized_id:
        return None
    normalized_status = _normalize_service_status(status)
    init_db()
    values: dict[str, Any] = {
        "status": normalized_status,
        "updated_at": _utcnow_naive(),
        # Any status write is an attempt, successful or not. Without this the
        # only record that anything tried is `updated_at`, which is a
        # row-modification timestamp rather than a statement about the service.
        "last_attempt_at": _utcnow_naive(),
    }
    if last_activity is not None:
        values["last_activity"] = last_activity
    with get_session() as session:
        statement = (
            update(ServiceModel)
            .where(ServiceModel.id == normalized_id)
            .values(**values)
        )
        if respect_operator_intent:
            # Re-tested in the same statement as the write, so a concurrent
            # PAUSE/STOP cannot be overwritten by a FAILED/RUNNING (or the other
            # operator state) landing after it. Same-status writes still apply.
            statement = statement.where(
                or_(
                    ServiceModel.status.not_in(_OPERATOR_INTENT_SERVICE_STATUSES),
                    ServiceModel.status == normalized_status,
                )
            )
        applied = session.execute(statement)
        if not applied.rowcount:
            # A refusal by the PAUSED floor matches no rows, so the
            # `last_attempt_at` carried by that statement is rolled back with it -
            # and the refused attempt is exactly the one worth seeing ("something
            # kept trying to un-pause a service an operator paused"). Record it on
            # its own, in the same transaction. The status stays untouched: this is
            # observation, not enforcement.
            session.execute(
                update(ServiceModel)
                .where(ServiceModel.id == normalized_id)
                .values(last_attempt_at=_utcnow_naive())
            )
        session.commit()
        record = session.get(ServiceModel, normalized_id)
        if record is None:
            return None
        session.refresh(record)
        return record.to_service()





def delete_service(service_id: str) -> bool:
    normalized_id = str(service_id or "").strip()
    if not normalized_id:
        return False
    init_db()
    with get_session() as session:
        record = session.get(ServiceModel, normalized_id)
        if record is None:
            return False
        session.delete(record)
        session.commit()
    return True


