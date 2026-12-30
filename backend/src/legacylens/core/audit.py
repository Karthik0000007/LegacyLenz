"""Append-only record of security and lifecycle events."""

from sqlalchemy.orm import Session

from legacylens.core.models import AuditEvent, Json


def record(
    session: Session,
    action: str,
    *,
    target_type: str,
    target_id: str,
    project_id: str | None = None,
    actor_id: str | None = None,
    details: Json | None = None,
) -> None:
    """Add an event in the caller's transaction, so the action and its record are saved together.

    `details` must hold identifiers and counts only, never source text or secrets.
    """
    session.add(
        AuditEvent(
            action=action,
            target_type=target_type,
            target_id=target_id,
            project_id=project_id,
            actor_id=actor_id,
            details=details or {},
        )
    )
