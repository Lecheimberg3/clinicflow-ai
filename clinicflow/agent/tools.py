"""The tools Claude can call, and the code that runs them.

Two parts:
1. TOOL_DEFINITIONS - what Claude sees: each tool's name, purpose, and inputs.
2. ToolExecutor     - what actually happens when Claude calls a tool.

Safety lives HERE, in code, not only in the prompt:
- Claude never passes a patient ID. After verify_patient succeeds, the
  conversation remembers the patient, and every personal tool acts on that
  patient only. A manipulated Claude still can't touch someone else's records.
- Failed verification never reveals whether a person is a patient.
- After MAX_VERIFY_ATTEMPTS failures, verification is locked for the conversation.
- Staff-only appointment types are hidden from the agent (and blocked in step 2).
"""

import json
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clinicflow import scheduling
from clinicflow.audit import record
from clinicflow.models import (
    Appointment,
    AppointmentStatus,
    AppointmentType,
    Clinic,
    Escalation,
    EscalationCategory,
    Patient,
    Provider,
)

MAX_SLOTS_RETURNED = 20
MAX_VERIFY_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# 1. Tool definitions (sent to Claude)
# ---------------------------------------------------------------------------
# "strict": True makes Claude's inputs match the schema exactly. Strict mode
# needs every property listed in "required"; optional inputs are therefore
# typed as e.g. ["integer", "null"], and Claude sends null to leave them out.


def _tool(name: str, description: str, properties: dict | None = None) -> dict:
    properties = properties or {}
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


TOOL_DEFINITIONS = [
    _tool(
        "list_appointment_types",
        "List the appointment types patients can book, with their IDs and durations.",
    ),
    _tool(
        "list_providers",
        "List the clinic's providers (dentists and hygienists) with their IDs and "
        "the appointment types each one offers.",
    ),
    _tool(
        "find_slots",
        "Find open appointment times for an appointment type between two dates "
        "(inclusive, at most 31 days). Returns up to 20 slots in clinic local time. "
        "If the patient is verified, times when they already have an appointment "
        "are left out.",
        {
            "appointment_type_id": {"type": "integer"},
            "start_date": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
            "end_date": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
            "provider_id": {
                "type": ["integer", "null"],
                "description": "Only this provider, or null for any provider.",
            },
        },
    ),
    _tool(
        "verify_patient",
        "Verify the patient's identity with their full name and date of birth. "
        "Required before any tool that looks at or changes their appointments.",
        {
            "first_name": {"type": "string"},
            "last_name": {"type": "string"},
            "date_of_birth": {"type": "string", "format": "date", "description": "YYYY-MM-DD"},
        },
    ),
    _tool(
        "list_my_appointments",
        "List the verified patient's upcoming appointments.",
    ),
    _tool(
        "book_appointment",
        "Book an appointment for the verified patient. Only call after the patient "
        "has confirmed the exact details.",
        {
            "appointment_type_id": {"type": "integer"},
            "provider_id": {"type": "integer"},
            "start_at": {
                "type": "string",
                "description": "Clinic local time, YYYY-MM-DDTHH:MM (taken from find_slots).",
            },
            "reason": {
                "type": ["string", "null"],
                "description": "A few words, e.g. 'routine cleaning'. No medical details.",
            },
        },
    ),
    _tool(
        "reschedule_appointment",
        "Move one of the verified patient's appointments to a new time (and "
        "optionally a different provider). Only call after the patient confirms.",
        {
            "appointment_id": {"type": "integer"},
            "new_start_at": {"type": "string", "description": "YYYY-MM-DDTHH:MM"},
            "new_provider_id": {
                "type": ["integer", "null"],
                "description": "A different provider, or null to keep the same one.",
            },
        },
    ),
    _tool(
        "cancel_appointment",
        "Cancel one of the verified patient's appointments. Only call after the "
        "patient confirms.",
        {"appointment_id": {"type": "integer"}},
    ),
    _tool(
        "escalate_to_human",
        "Hand the conversation to clinic staff. Use for emergencies (after telling "
        "the patient to call 911), any symptom or medical question, new patients, "
        "billing, or anything you can't handle. Unless it is an emergency or the "
        "patient is already verified, you must first ask for their name and a "
        "callback phone number; the call is rejected without them.",
        {
            "category": {"type": "string", "enum": [c.value for c in EscalationCategory]},
            "summary": {
                "type": "string",
                "description": "What staff need to know to follow up.",
            },
            "contact_name": {
                "type": ["string", "null"],
                "description": "The person's name, or null if verified / unknown in an emergency.",
            },
            "callback_phone": {
                "type": ["string", "null"],
                "description": "Phone number staff should call, or null if verified / "
                "unknown in an emergency.",
            },
        },
    ),
]


# ---------------------------------------------------------------------------
# 2. Running the tools
# ---------------------------------------------------------------------------


class ToolError(Exception):
    """A problem Claude should see and can recover from (bad input, not verified...)."""


@dataclass
class ConversationState:
    """What the code remembers about one conversation, outside of Claude."""

    clinic_id: int
    verified_patient_id: int | None = None
    failed_verifications: int = 0
    # Set when an emergency escalation happens; the agent resets it each message.
    emergency_this_turn: bool = False


class ToolExecutor:
    def __init__(self, session: Session, state: ConversationState, now: datetime | None = None):
        self.session = session
        self.state = state
        self.now = now  # None = real clinic time; tests pass a fixed time
        self._handlers = {
            "list_appointment_types": self._list_appointment_types,
            "list_providers": self._list_providers,
            "find_slots": self._find_slots,
            "verify_patient": self._verify_patient,
            "list_my_appointments": self._list_my_appointments,
            "book_appointment": self._book_appointment,
            "reschedule_appointment": self._reschedule_appointment,
            "cancel_appointment": self._cancel_appointment,
            "escalate_to_human": self._escalate_to_human,
        }

    def run(self, name: str, tool_input: dict) -> tuple[str, bool]:
        """Run one tool. Returns (JSON text for Claude, is_error)."""
        handler = self._handlers.get(name)
        if handler is None:
            return json.dumps({"error": f"Unknown tool: {name}"}), True
        try:
            return json.dumps(handler(**tool_input)), False
        except (ToolError, scheduling.SchedulingError) as e:
            self.session.rollback()
            return json.dumps({"error": str(e)}), True
        except TypeError:
            # Wrong or missing arguments.
            self.session.rollback()
            return json.dumps({"error": f"Invalid arguments for {name}."}), True

    # --- General information (no verification needed) ----------------------

    def _list_appointment_types(self) -> dict:
        types = self.session.scalars(
            select(AppointmentType)
            .where(AppointmentType.clinic_id == self.state.clinic_id, ~AppointmentType.staff_only)
            .order_by(AppointmentType.id)
        )
        return {
            "appointment_types": [
                {"id": t.id, "name": t.name, "duration_minutes": t.duration_minutes}
                for t in types
            ]
        }

    def _list_providers(self) -> dict:
        providers = self.session.scalars(
            select(Provider)
            .where(Provider.clinic_id == self.state.clinic_id, Provider.is_active)
            .order_by(Provider.id)
        )
        return {
            "providers": [
                {
                    "id": p.id,
                    "name": p.name,
                    "title": p.title,
                    # Bookable types only; staff-only types stay hidden.
                    "offers": [t.name for t in p.appointment_types if not t.staff_only],
                }
                for p in providers
            ]
        }

    def _find_slots(self, appointment_type_id, start_date, end_date, provider_id) -> dict:
        appt_type = self._bookable_type(appointment_type_id)
        slots = scheduling.find_open_slots(
            self.session,
            appointment_type_id=appt_type.id,
            start_date=_parse_date(start_date),
            end_date=_parse_date(end_date),
            provider_id=provider_id,
            patient_id=self.state.verified_patient_id,
            now=self.now,
        )
        names = self._provider_names()
        return {
            "slots": [
                {
                    "provider_id": s.provider_id,
                    "provider_name": names[s.provider_id],
                    "weekday": s.start_at.strftime("%A"),
                    "start_at": _fmt(s.start_at),
                    "end_at": _fmt(s.end_at),
                }
                for s in slots[:MAX_SLOTS_RETURNED]
            ],
            "total_open_slots": len(slots),
            "more_available": len(slots) > MAX_SLOTS_RETURNED,
        }

    # --- Identity ------------------------------------------------------------

    def _verify_patient(self, first_name, last_name, date_of_birth) -> dict:
        if self.state.failed_verifications >= MAX_VERIFY_ATTEMPTS:
            raise ToolError(
                "Verification is locked after too many attempts. Escalate to staff."
            )
        dob = _parse_date(date_of_birth)
        matches = self.session.scalars(
            select(Patient).where(
                Patient.clinic_id == self.state.clinic_id,
                func.lower(Patient.first_name) == first_name.strip().lower(),
                func.lower(Patient.last_name) == last_name.strip().lower(),
                Patient.date_of_birth == dob,
            )
        ).all()

        if len(matches) != 1:
            self.state.failed_verifications += 1
            record(self.session, actor=scheduling.AGENT, action="patient.verify_failed")
            self.session.commit()
            # Same message whether the person exists or not.
            return {"verified": False, "message": "Could not verify these details."}

        patient = matches[0]
        if self.state.verified_patient_id not in (None, patient.id):
            raise ToolError("A different patient is already verified in this conversation.")

        self.state.verified_patient_id = patient.id
        record(
            self.session,
            actor=scheduling.AGENT,
            action="patient.verify",
            entity_type="patient",
            entity_id=patient.id,
        )
        self.session.commit()
        return {"verified": True, "first_name": patient.first_name}

    # --- Personal tools (verified patient only) ------------------------------

    def _list_my_appointments(self) -> dict:
        patient_id = self._require_verified()
        now = scheduling.clinic_now(self._clinic(), self.now)
        appointments = self.session.scalars(
            select(Appointment)
            .where(
                Appointment.patient_id == patient_id,
                Appointment.status == AppointmentStatus.BOOKED,
                Appointment.start_at >= now,
            )
            .order_by(Appointment.start_at)
        )
        return {"appointments": [_describe(a) for a in appointments]}

    def _book_appointment(self, appointment_type_id, provider_id, start_at, reason) -> dict:
        patient_id = self._require_verified()
        appointment = scheduling.book_appointment(
            self.session,
            patient_id=patient_id,
            provider_id=provider_id,
            appointment_type_id=appointment_type_id,
            start_at=_parse_datetime(start_at),
            reason=reason,
            actor=scheduling.AGENT,
            now=self.now,
        )
        return {"booked": True, "appointment": _describe(appointment)}

    def _reschedule_appointment(self, appointment_id, new_start_at, new_provider_id) -> dict:
        appointment = self._own_appointment(appointment_id)
        scheduling.reschedule_appointment(
            self.session,
            appointment_id=appointment.id,
            new_start_at=_parse_datetime(new_start_at),
            new_provider_id=new_provider_id,
            actor=scheduling.AGENT,
            now=self.now,
        )
        return {"rescheduled": True, "appointment": _describe(appointment)}

    def _cancel_appointment(self, appointment_id) -> dict:
        appointment = self._own_appointment(appointment_id)
        scheduling.cancel_appointment(
            self.session, appointment_id=appointment.id, actor=scheduling.AGENT, now=self.now
        )
        return {"cancelled": True, "appointment": _describe(appointment)}

    # --- Escalation ----------------------------------------------------------

    def _escalate_to_human(self, category, summary, contact_name, callback_phone) -> dict:
        try:
            category = EscalationCategory(category)
        except ValueError:
            raise ToolError(f"Unknown category: {category}")

        contact_name = (contact_name or "").strip() or None
        callback_phone = (callback_phone or "").strip() or None
        verified = self.state.verified_patient_id is not None
        # Staff must be able to reach the person. Emergencies are never delayed.
        if category != EscalationCategory.EMERGENCY and not verified:
            if not contact_name or not _looks_like_phone(callback_phone):
                raise ToolError(
                    "Not sent yet: staff need a way to reach this person. Ask for their "
                    "name and a callback phone number, then call escalate_to_human again."
                )

        escalation = Escalation(
            clinic_id=self.state.clinic_id,
            patient_id=self.state.verified_patient_id,
            contact_name=contact_name,
            callback_phone=callback_phone,
            category=category,
            summary=summary,
        )
        self.session.add(escalation)
        self.session.flush()
        # Audit: category only. The summary may contain PHI.
        record(
            self.session,
            actor=scheduling.AGENT,
            action="escalation.create",
            entity_type="escalation",
            entity_id=escalation.id,
            details=f"category={category}",
        )
        self.session.commit()
        if category == EscalationCategory.EMERGENCY:
            self.state.emergency_this_turn = True
        return {"escalated": True, "escalation_id": escalation.id}

    # --- Helpers -------------------------------------------------------------

    def _clinic(self) -> Clinic:
        return self.session.get(Clinic, self.state.clinic_id)

    def _require_verified(self) -> int:
        if self.state.verified_patient_id is None:
            raise ToolError(
                "The patient is not verified yet. Ask for their full name and date "
                "of birth and call verify_patient first."
            )
        return self.state.verified_patient_id

    def _own_appointment(self, appointment_id: int) -> Appointment:
        """The appointment, but only if it belongs to the verified patient."""
        patient_id = self._require_verified()
        appointment = self.session.get(Appointment, appointment_id)
        if appointment is None or appointment.patient_id != patient_id:
            # Same answer for "doesn't exist" and "not yours".
            raise ToolError(f"Appointment {appointment_id} was not found for this patient.")
        return appointment

    def _bookable_type(self, appointment_type_id: int) -> AppointmentType:
        appt_type = self.session.get(AppointmentType, appointment_type_id)
        if appt_type is None or appt_type.clinic_id != self.state.clinic_id or appt_type.staff_only:
            raise ToolError(f"Appointment type {appointment_type_id} is not available here.")
        return appt_type

    def _provider_names(self) -> dict[int, str]:
        return {
            p.id: p.name
            for p in self.session.scalars(
                select(Provider).where(Provider.clinic_id == self.state.clinic_id)
            )
        }


def _describe(a: Appointment) -> dict:
    return {
        "appointment_id": a.id,
        "type": a.appointment_type.name,
        "provider_id": a.provider_id,
        "provider_name": a.provider.name,
        "weekday": a.start_at.strftime("%A"),
        "start_at": _fmt(a.start_at),
        "end_at": _fmt(a.end_at),
        "status": str(a.status),
    }


def _looks_like_phone(text: str | None) -> bool:
    """At least 7 digits — enough to rule out empty or made-up placeholders."""
    return text is not None and sum(c.isdigit() for c in text) >= 7


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M")


def _parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        raise ToolError(f"Invalid date '{text}'. Use YYYY-MM-DD.")


def _parse_datetime(text: str) -> datetime:
    try:
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise ToolError(f"Invalid date-time '{text}'. Use YYYY-MM-DDTHH:MM.")
    if dt.tzinfo is not None:
        raise ToolError("Give the time in clinic local time without a timezone.")
    return dt
