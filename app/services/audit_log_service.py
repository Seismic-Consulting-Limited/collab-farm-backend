import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log_model import AuditLog
from app.models.user_model import User


# this function creates an audit-log entry and adds it to the active database session.
def add_audit_log(
    session: AsyncSession,
    *,
    actor: Optional[User],
    action: str,
    description: str,
    category: str,
    entity_type: Optional[str] = None,
    entity_id: Optional[uuid.UUID] = None,
    metadata_json: Optional[dict] = None,
    actor_email_fallback: str = "system@collabfarm.com",
    actor_name_fallback: Optional[str] = None,
    created_at: Optional[datetime] = None,
) -> AuditLog:
    """Queue an AuditLog entry inside the active SQLAlchemy session."""
    actor_id = getattr(actor, "id", None) if actor else None
    actor_email = getattr(actor, "email", None) or actor_email_fallback
    actor_name = actor_name_fallback
    if actor:
        first = getattr(actor, "first_name", "") or ""
        last = getattr(actor, "last_name", "") or ""
        combined = f"{first} {last}".strip()
        actor_name = combined or actor_email

    kwargs = dict(
        actor_id=actor_id,
        actor_email=actor_email,
        actor_name=actor_name,
        action=action[:160],
        description=description,
        category=category[:80],
        entity_type=entity_type[:60] if entity_type else None,
        entity_id=entity_id,
        metadata_json=metadata_json,
    )
    if created_at is not None:
        kwargs["created_at"] = created_at

    entry = AuditLog(**kwargs)
    session.add(entry)
    return entry
