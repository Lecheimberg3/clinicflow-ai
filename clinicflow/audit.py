"""Writing to the audit log.

Rule: `details` must never contain PHI (names, phone numbers, DOB, reasons).
Use IDs and times only.
"""

from sqlalchemy.orm import Session

from clinicflow.models import AuditLog


def record(
    session: Session,
    *,
    actor: str,
    action: str,
    entity_type: str | None = None,
    entity_id: int | None = None,
    details: str | None = None,
) -> AuditLog:
    """Add an audit entry to the session.

    It is NOT committed here: it is saved by the caller's commit, together with
    the change it describes — so either both are saved, or neither is.
    """
    entry = AuditLog(
        actor=actor,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details=details,
    )
    session.add(entry)
    return entry
