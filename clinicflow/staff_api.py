"""Web API for the staff view: sign in, escalations, audit log.

Design: docs/step-6-staff-view.md

Rules enforced here:
- Every route except sign-in needs a valid staff session cookie (else 401).
- Staff only ever see their own clinic's escalations (another clinic's: 404).
- The escalation LIST has no PHI. Opening one shows PHI and is audited
  ("escalation.view"), so the clinic can tell who looked at what.
- Every POST must be JSON. With the SameSite=Strict cookie, this blocks
  cross-site form attacks: a form on another website can't send JSON.
- Nothing here logs PHI or passwords.
"""

from datetime import UTC, datetime
from typing import Callable
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from clinicflow.audit import record
from clinicflow.models import (
    AuditLog,
    Clinic,
    Escalation,
    EscalationCategory,
    EscalationStatus,
    Patient,
    StaffUser,
    utcnow,
)
from clinicflow.scheduling import staff_actor
from clinicflow.staff import LoginLimiter, StaffSession, StaffSessionStore, authenticate

COOKIE_NAME = "staff_session"
AUDIT_PAGE_SIZE = 50
MAX_ESCALATIONS_LISTED = 200
MAX_NOTE_CHARS = 1000


# --- Request bodies -----------------------------------------------------------


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=1, max_length=200)


class ResolveIn(BaseModel):
    note: str | None = Field(default=None, max_length=MAX_NOTE_CHARS)


# --- Helpers --------------------------------------------------------------------


def _clinic_time(utc_naive: datetime | None, clinic: Clinic) -> str | None:
    """A stored UTC timestamp shown on the clinic's wall clock, e.g. '2026-12-09 17:19'."""
    if utc_naive is None:
        return None
    local = utc_naive.replace(tzinfo=UTC).astimezone(ZoneInfo(clinic.timezone))
    return local.strftime("%Y-%m-%d %H:%M")


def require_json(request: Request) -> None:
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith("application/json"):
        raise HTTPException(415, "Requests must be JSON.")


# --- The router -------------------------------------------------------------------


def build_staff_router(
    session_factory: Callable[[], Session],
    sessions: StaffSessionStore,
    limiter: LoginLimiter,
    secure_cookies: bool = False,
) -> APIRouter:
    router = APIRouter(prefix="/api/staff")

    def db():
        with session_factory() as session:
            yield session

    def current_staff(request: Request, session: Session = Depends(db)) -> StaffUser:
        """The signed-in, still-active staff user, or 401."""
        token = request.cookies.get(COOKIE_NAME)
        live: StaffSession | None = sessions.get(token)
        user = session.get(StaffUser, live.staff_id) if live else None
        if user is None or not user.is_active:
            sessions.end(token)
            raise HTTPException(401, "Please sign in.")
        return user

    # --- Signing in and out --------------------------------------------------

    @router.post("/login", dependencies=[Depends(require_json)])
    def login(body: LoginIn, response: Response, session: Session = Depends(db)):
        user = authenticate(session, limiter, body.username, body.password)
        if user is None:
            # One message for every failure: unknown user, wrong password, locked.
            raise HTTPException(
                401, "Wrong username or password, or too many attempts. Try again later."
            )
        token = sessions.create(user.id, user.clinic_id)
        response.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,  # page scripts can't read it
            samesite="strict",  # other websites can't send it
            secure=secure_cookies,  # True in production (HTTPS only)
            path="/",
        )
        return {"username": user.username, "display_name": user.display_name}

    @router.post("/logout", dependencies=[Depends(require_json)])
    def logout(request: Request, response: Response, session: Session = Depends(db)):
        token = request.cookies.get(COOKIE_NAME)
        live = sessions.get(token)
        if live:
            record(session, actor=staff_actor(live.staff_id), action="staff.logout",
                   entity_type="staff_user", entity_id=live.staff_id)
            session.commit()
        sessions.end(token)
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"signed_out": True}

    @router.get("/me")
    def me(user: StaffUser = Depends(current_staff)):
        return {
            "username": user.username,
            "display_name": user.display_name,
            "clinic_name": user.clinic.name,
        }

    # --- Escalations -------------------------------------------------------------

    @router.get("/escalations")
    def list_escalations(
        status: str = "open",
        user: StaffUser = Depends(current_staff),
        session: Session = Depends(db),
    ):
        if status not in ("open", "resolved", "all"):
            raise HTTPException(422, "status must be open, resolved or all.")
        query = select(Escalation).where(Escalation.clinic_id == user.clinic_id)
        if status != "all":
            query = query.where(Escalation.status == EscalationStatus(status))
        rows = list(session.scalars(query))

        # Open first: emergencies, then oldest waiting. Resolved after: newest first.
        open_rows = sorted(
            (e for e in rows if e.status == EscalationStatus.OPEN),
            key=lambda e: (e.category != EscalationCategory.EMERGENCY, e.created_at),
        )
        resolved_rows = sorted(
            (e for e in rows if e.status == EscalationStatus.RESOLVED),
            key=lambda e: e.created_at,
            reverse=True,
        )
        clinic = user.clinic
        # No PHI in the list: no names, phone numbers or summaries.
        return [
            {
                "id": e.id,
                "category": str(e.category),
                "status": str(e.status),
                "created_at": _clinic_time(e.created_at, clinic),
                "verified_patient": e.patient_id is not None,
            }
            for e in (open_rows + resolved_rows)[:MAX_ESCALATIONS_LISTED]
        ]

    def _own_escalation(session: Session, user: StaffUser, escalation_id: int) -> Escalation:
        escalation = session.get(Escalation, escalation_id)
        if escalation is None or escalation.clinic_id != user.clinic_id:
            raise HTTPException(404, "Escalation not found.")
        return escalation

    @router.get("/escalations/{escalation_id}")
    def escalation_detail(
        escalation_id: int,
        user: StaffUser = Depends(current_staff),
        session: Session = Depends(db),
    ):
        e = _own_escalation(session, user, escalation_id)

        # Who to call back: the verified patient's record, or what the person gave.
        name, phone = e.contact_name, e.callback_phone
        if e.patient_id is not None:
            patient = session.get(Patient, e.patient_id)
            name = name or f"{patient.first_name} {patient.last_name}"
            phone = phone or patient.phone

        # HIPAA access logging: record that this staff member viewed PHI.
        record(session, actor=staff_actor(user.id), action="escalation.view",
               entity_type="escalation", entity_id=e.id)
        session.commit()

        clinic = user.clinic
        return {
            "id": e.id,
            "category": str(e.category),
            "status": str(e.status),
            "created_at": _clinic_time(e.created_at, clinic),
            "verified_patient": e.patient_id is not None,
            "name": name,
            "callback_phone": phone,
            "summary": e.summary,
            "resolved_at": _clinic_time(e.resolved_at, clinic),
            "resolved_by": e.resolved_by.display_name if e.resolved_by else None,
            "resolution_note": e.resolution_note,
        }

    @router.post("/escalations/{escalation_id}/resolve", dependencies=[Depends(require_json)])
    def resolve_escalation(
        escalation_id: int,
        body: ResolveIn,
        user: StaffUser = Depends(current_staff),
        session: Session = Depends(db),
    ):
        e = _own_escalation(session, user, escalation_id)
        if e.status == EscalationStatus.RESOLVED:
            raise HTTPException(409, "Already resolved.")

        note = (body.note or "").strip() or None
        e.status = EscalationStatus.RESOLVED
        e.resolved_at = utcnow()
        e.resolved_by_staff_id = user.id
        e.resolution_note = note
        # The note may contain PHI: the audit log only says whether there was one.
        record(session, actor=staff_actor(user.id), action="escalation.resolve",
               entity_type="escalation", entity_id=e.id,
               details=f"note={'yes' if note else 'no'}")
        session.commit()
        return {"id": e.id, "status": str(e.status)}

    # --- Audit log ---------------------------------------------------------------

    @router.get("/audit")
    def audit_log(
        before_id: int | None = None,
        action: str | None = None,
        user: StaffUser = Depends(current_staff),
        session: Session = Depends(db),
    ):
        # Opening the audit log is itself recorded (first page only, so paging
        # through doesn't flood the log with "audit.view" rows).
        if before_id is None:
            record(session, actor=staff_actor(user.id), action="audit.view")
            session.commit()

        query = select(AuditLog).order_by(AuditLog.id.desc()).limit(AUDIT_PAGE_SIZE)
        if before_id is not None:
            query = query.where(AuditLog.id < before_id)
        if action:
            query = query.where(AuditLog.action == action)
        entries = list(session.scalars(query))
        actions = sorted(session.scalars(select(AuditLog.action).distinct()))

        clinic = user.clinic
        return {
            # Details are PHI-free by design (see clinicflow/audit.py).
            "entries": [
                {
                    "id": a.id,
                    "time": _clinic_time(a.created_at, clinic),
                    "actor": a.actor,
                    "action": a.action,
                    "entity": f"{a.entity_type} {a.entity_id}" if a.entity_type else "",
                    "details": a.details or "",
                }
                for a in entries
            ],
            # Where the "Older" button continues from; None when there's nothing older.
            "next_before_id": entries[-1].id if len(entries) == AUDIT_PAGE_SIZE else None,
            "actions": actions,
        }

    return router
