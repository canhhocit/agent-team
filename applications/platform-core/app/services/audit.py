import uuid
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tables import AuditLog


async def record_audit_log(
    db: AsyncSession,
    *,
    actor_type: str,
    actor_id: str,
    action: str,
    target_resource: str,
    project_id: uuid.UUID | None = None,
    details: dict | None = None,
) -> AuditLog:
    """Persist an immutable audit log entry for security and governance traceability."""
    entry = AuditLog(
        actor_type=actor_type,
        actor_id=actor_id,
        project_id=project_id,
        action=action,
        target_resource=target_resource,
        details=details or {},
    )
    db.add(entry)
    return entry
