"""Database tables for ClinicFlow AI.

Time conventions
----------------
- Appointment times and business hours are in the CLINIC'S LOCAL TIME
  (see Clinic.timezone). "9:00" means 9:00 on the clinic's wall clock.
- Record-keeping timestamps (created_at, updated_at, audit log) are in UTC,
  so "when did this happen" is unambiguous no matter where the server runs.

PHI warning
-----------
Patient fields and Appointment.reason are protected health information (PHI).
Every class's __repr__ shows IDs only, so printing an object — or an error
message that includes one — never leaks PHI into logs.
"""

import enum
from datetime import UTC, date, datetime, time

from sqlalchemy import (
    CheckConstraint,
    Column,
    Enum,
    ForeignKey,
    Index,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from clinicflow.db import Base


def utcnow() -> datetime:
    """Current time in UTC, without tzinfo (SQLite can't store tzinfo)."""
    return datetime.now(UTC).replace(tzinfo=None)


class AppointmentStatus(enum.StrEnum):
    BOOKED = "booked"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    NO_SHOW = "no_show"


# ---------------------------------------------------------------------------
# Clinic and staff
# ---------------------------------------------------------------------------


class Clinic(Base):
    __tablename__ = "clinics"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(30))  # the clinic's number — not PHI
    timezone: Mapped[str] = mapped_column(String(64))  # e.g. "America/New_York"
    # Appointments may start every N minutes (e.g. 9:00, 9:15, 9:30 ...).
    # How LONG an appointment lasts comes from its AppointmentType.
    slot_interval_minutes: Mapped[int] = mapped_column(default=15)

    providers: Mapped[list["Provider"]] = relationship(back_populates="clinic")
    patients: Mapped[list["Patient"]] = relationship(back_populates="clinic")
    appointment_types: Mapped[list["AppointmentType"]] = relationship(
        back_populates="clinic"
    )

    def __repr__(self) -> str:
        return f"<Clinic id={self.id}>"


# Which provider offers which appointment types (many-to-many link table).
# E.g. the hygienist does cleanings; dentists do exams, fillings and emergencies.
provider_appointment_types = Table(
    "provider_appointment_types",
    Base.metadata,
    Column("provider_id", ForeignKey("providers.id"), primary_key=True),
    Column("appointment_type_id", ForeignKey("appointment_types.id"), primary_key=True),
)


class Provider(Base):
    """A dentist, doctor, or hygienist who sees patients."""

    __tablename__ = "providers"

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.id"))
    name: Mapped[str] = mapped_column(String(200))  # staff name — not PHI
    title: Mapped[str] = mapped_column(String(50))  # e.g. "DDS", "Hygienist"
    # Deactivate instead of deleting, so past appointments still point somewhere.
    is_active: Mapped[bool] = mapped_column(default=True)

    clinic: Mapped[Clinic] = relationship(back_populates="providers")
    business_hours: Mapped[list["BusinessHours"]] = relationship(
        back_populates="provider", cascade="all, delete-orphan"
    )
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="provider")
    # The appointment types this provider can be booked for.
    appointment_types: Mapped[list["AppointmentType"]] = relationship(
        secondary=provider_appointment_types
    )

    def offers(self, appt_type: "AppointmentType") -> bool:
        return any(t.id == appt_type.id for t in self.appointment_types)

    def __repr__(self) -> str:
        return f"<Provider id={self.id}>"


class BusinessHours(Base):
    """One block of working time for a provider on a weekday.

    A provider can have several blocks per day — that's how a lunch break works:
    Monday 09:00–13:00 and Monday 14:00–18:00.
    """

    __tablename__ = "business_hours"
    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday_valid"),
        CheckConstraint("start_time < end_time", name="hours_start_before_end"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("providers.id"))
    weekday: Mapped[int]  # 0 = Monday ... 6 = Sunday (same as Python's date.weekday())
    start_time: Mapped[time]
    end_time: Mapped[time]

    provider: Mapped[Provider] = relationship(back_populates="business_hours")

    def __repr__(self) -> str:
        return f"<BusinessHours id={self.id} provider_id={self.provider_id} weekday={self.weekday}>"


class AppointmentType(Base):
    """A kind of visit and how long it takes (e.g. Cleaning, 60 min)."""

    __tablename__ = "appointment_types"
    __table_args__ = (
        UniqueConstraint("clinic_id", "name", name="type_name_unique_per_clinic"),
        CheckConstraint("duration_minutes > 0", name="duration_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.id"))
    name: Mapped[str] = mapped_column(String(100))
    duration_minutes: Mapped[int]
    # Staff-only types (e.g. Emergency) can never be booked by the AI agent.
    # The agent must escalate to a human instead.
    staff_only: Mapped[bool] = mapped_column(default=False)

    clinic: Mapped[Clinic] = relationship(back_populates="appointment_types")

    def __repr__(self) -> str:
        return f"<AppointmentType id={self.id}>"


# ---------------------------------------------------------------------------
# Patients and appointments (contain PHI)
# ---------------------------------------------------------------------------


class Patient(Base):
    """A patient. ALL personal fields here are PHI."""

    __tablename__ = "patients"

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.id"))
    first_name: Mapped[str] = mapped_column(String(100))  # PHI
    last_name: Mapped[str] = mapped_column(String(100))  # PHI
    date_of_birth: Mapped[date]  # PHI — used with name to verify identity in chat
    phone: Mapped[str] = mapped_column(String(30))  # PHI — used for reminders
    email: Mapped[str | None] = mapped_column(String(200))  # PHI, optional
    # Consent to automated reminders (TCPA). Off until the patient opts in.
    reminders_opt_in: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    clinic: Mapped[Clinic] = relationship(back_populates="patients")
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="patient")

    def __repr__(self) -> str:
        return f"<Patient id={self.id}>"  # never include name/phone/DOB here


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint("start_at < end_at", name="appointment_start_before_end"),
        # Speeds up "what does Dr. X have booked this week?" — the core slot query.
        Index("ix_appointments_provider_start", "provider_id", "start_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("providers.id"))
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    appointment_type_id: Mapped[int] = mapped_column(ForeignKey("appointment_types.id"))
    start_at: Mapped[datetime]  # clinic local time
    end_at: Mapped[datetime]  # clinic local time; stored to keep overlap checks simple
    reason: Mapped[str | None] = mapped_column(Text)  # PHI — never log this
    # Cancelling changes the status; rows are never deleted.
    status: Mapped[AppointmentStatus] = mapped_column(
        Enum(AppointmentStatus, values_callable=lambda e: [m.value for m in e]),
        default=AppointmentStatus.BOOKED,
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    provider: Mapped[Provider] = relationship(back_populates="appointments")
    patient: Mapped[Patient] = relationship(back_populates="appointments")
    appointment_type: Mapped[AppointmentType] = relationship()

    def __repr__(self) -> str:
        return f"<Appointment id={self.id} status={self.status}>"


class Reminder(Base):
    """A reminder that was sent for an appointment (see clinicflow/reminders.py).

    Unique per (appointment, start time): the database itself refuses a second
    reminder for the same visit, while a rescheduled appointment (new start
    time) can be reminded again. Contact details are not stored here.
    """

    __tablename__ = "reminders"
    __table_args__ = (
        UniqueConstraint(
            "appointment_id", "appointment_start_at", name="one_reminder_per_start_time"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.id"))
    appointment_start_at: Mapped[datetime]  # clinic local time it was sent for
    channel: Mapped[str] = mapped_column(String(10))  # "sms" or "email"
    sent_at: Mapped[datetime] = mapped_column(default=utcnow)  # UTC

    def __repr__(self) -> str:
        return f"<Reminder id={self.id} appointment_id={self.appointment_id}>"


# ---------------------------------------------------------------------------
# Escalations to human staff
# ---------------------------------------------------------------------------


class EscalationCategory(enum.StrEnum):
    EMERGENCY = "emergency"
    MEDICAL_QUESTION = "medical_question"
    NEW_PATIENT = "new_patient"
    BILLING = "billing"
    OTHER = "other"


class EscalationStatus(enum.StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class Escalation(Base):
    """A conversation the agent handed to staff.

    `summary` may contain PHI (symptoms, callback number). It is for staff eyes
    only and must never be logged or copied into the audit log.
    """

    __tablename__ = "escalations"

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.id"))
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id"))  # if verified
    # For people who are not verified, so staff can call back. PHI — never log.
    contact_name: Mapped[str | None] = mapped_column(String(200))
    callback_phone: Mapped[str | None] = mapped_column(String(30))
    category: Mapped[EscalationCategory] = mapped_column(
        Enum(EscalationCategory, values_callable=lambda e: [m.value for m in e])
    )
    summary: Mapped[str] = mapped_column(Text)  # PHI — never log
    status: Mapped[EscalationStatus] = mapped_column(
        Enum(EscalationStatus, values_callable=lambda e: [m.value for m in e]),
        default=EscalationStatus.OPEN,
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)  # UTC
    # Filled in when a staff member closes it from the staff view.
    resolved_at: Mapped[datetime | None]  # UTC
    resolved_by_staff_id: Mapped[int | None] = mapped_column(ForeignKey("staff_users.id"))
    resolution_note: Mapped[str | None] = mapped_column(Text)  # PHI — never log or audit

    resolved_by: Mapped["StaffUser | None"] = relationship()

    def __repr__(self) -> str:
        return f"<Escalation id={self.id} category={self.category} status={self.status}>"


# ---------------------------------------------------------------------------
# Staff accounts (for the staff view)
# ---------------------------------------------------------------------------


class StaffUser(Base):
    """A clinic staff member who can sign in to the staff view.

    One account per person (HIPAA: unique user identification), so the audit
    log can say exactly who did what ("staff:3"). Deactivate, never delete.
    """

    __tablename__ = "staff_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.id"))
    username: Mapped[str] = mapped_column(String(50), unique=True)
    display_name: Mapped[str] = mapped_column(String(100))
    # scrypt hash with a random salt (see clinicflow/staff.py). Never the password.
    password_hash: Mapped[str] = mapped_column(String(300))
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)  # UTC

    clinic: Mapped[Clinic] = relationship()

    def __repr__(self) -> str:
        return f"<StaffUser id={self.id}>"  # no username or hash


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


class AuditLog(Base):
    """Who did what, when. Append-only: rows can be added but never changed or deleted.

    `details` must already be PHI-masked before it is written here.
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)  # UTC
    actor: Mapped[str] = mapped_column(String(50))  # "agent", "staff:3", "system"
    action: Mapped[str] = mapped_column(String(50))  # e.g. "appointment.book"
    entity_type: Mapped[str | None] = mapped_column(String(50))  # e.g. "appointment"
    entity_id: Mapped[int | None]
    details: Mapped[str | None] = mapped_column(Text)  # masked, human-readable summary

    def __repr__(self) -> str:
        return f"<AuditLog id={self.id} action={self.action}>"


class AuditLogIsAppendOnly(Exception):
    pass


@event.listens_for(AuditLog, "before_update")
def _block_audit_update(_mapper, _connection, target):
    raise AuditLogIsAppendOnly(f"Audit log entry {target.id} cannot be modified.")


@event.listens_for(AuditLog, "before_delete")
def _block_audit_delete(_mapper, _connection, target):
    raise AuditLogIsAppendOnly(f"Audit log entry {target.id} cannot be deleted.")
