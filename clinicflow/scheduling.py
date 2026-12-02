"""Scheduling logic: find open slots, book, reschedule, cancel.

All datetimes here are naive and in the CLINIC'S LOCAL TIME.

Every function that changes data also writes an audit entry and commits both
together. Error messages never contain PHI, so they are safe to show a patient.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from clinicflow.audit import record
from clinicflow.models import (
    Appointment,
    AppointmentStatus,
    AppointmentType,
    Clinic,
    Patient,
    Provider,
)

# --- Settings ---------------------------------------------------------------

MIN_NOTICE = timedelta(hours=1)  # earliest bookable time = now + 1 hour
BOOKING_HORIZON = timedelta(days=180)  # latest bookable time = now + 180 days
MAX_SEARCH_DAYS = 31  # one search covers at most this many days

# --- Who is acting ----------------------------------------------------------

AGENT = "agent"


def staff_actor(staff_id: int) -> str:
    return f"staff:{staff_id}"


def is_staff(actor: str) -> bool:
    return actor.startswith("staff:")


# --- Errors -----------------------------------------------------------------


class SchedulingError(Exception):
    """Base class. Messages are PHI-free and safe to show a patient."""


class NotFound(SchedulingError):
    pass


class SlotUnavailable(SchedulingError):
    pass


class NotAllowed(SchedulingError):
    pass


# --- Finding open slots -----------------------------------------------------


@dataclass(frozen=True)
class Slot:
    provider_id: int
    start_at: datetime
    end_at: datetime


def clinic_now(clinic: Clinic, now: datetime | None = None) -> datetime:
    """The current time on the clinic's wall clock. Tests pass `now` to freeze time."""
    if now is not None:
        return now
    return datetime.now(ZoneInfo(clinic.timezone)).replace(tzinfo=None)


def find_open_slots(
    session: Session,
    *,
    appointment_type_id: int,
    start_date: date,
    end_date: date,
    provider_id: int | None = None,
    patient_id: int | None = None,
    ignore_appointment_id: int | None = None,
    now: datetime | None = None,
) -> list[Slot]:
    """All bookable slots for an appointment type between two dates (inclusive).

    provider_id:           only this provider (default: all active providers)
    patient_id:            also avoid times this patient is already booked elsewhere
    ignore_appointment_id: pretend this appointment doesn't exist (for rescheduling)
    """
    appt_type = _get(session, AppointmentType, appointment_type_id)
    clinic = appt_type.clinic

    if end_date < start_date:
        raise SchedulingError("The end date is before the start date.")
    if (end_date - start_date).days + 1 > MAX_SEARCH_DAYS:
        raise SchedulingError(f"Please search at most {MAX_SEARCH_DAYS} days at a time.")

    now = clinic_now(clinic, now)
    earliest = now + MIN_NOTICE
    latest = now + BOOKING_HORIZON
    duration = timedelta(minutes=appt_type.duration_minutes)
    step = timedelta(minutes=clinic.slot_interval_minutes)

    # Only active providers who offer this appointment type.
    query = select(Provider).where(
        Provider.clinic_id == clinic.id,
        Provider.is_active,
        Provider.appointment_types.any(AppointmentType.id == appt_type.id),
    )
    if provider_id is not None:
        query = query.where(Provider.id == provider_id)
    providers = session.scalars(query).all()

    busy = _busy_appointments(
        session,
        provider_ids=[p.id for p in providers],
        patient_id=patient_id,
        range_start=datetime.combine(start_date, time.min),
        range_end=datetime.combine(end_date + timedelta(days=1), time.min),
        ignore_appointment_id=ignore_appointment_id,
    )

    slots = []
    for provider in providers:
        blocks_by_weekday = _working_blocks(provider)
        taken = [
            (a.start_at, a.end_at)
            for a in busy
            if a.provider_id == provider.id
            or (patient_id is not None and a.patient_id == patient_id)
        ]

        day = start_date
        while day <= end_date:
            for block_start, block_end in blocks_by_weekday.get(day.weekday(), []):
                start = datetime.combine(day, block_start)
                block_end_at = datetime.combine(day, block_end)
                # The whole appointment must fit inside the block (lunch breaks!).
                while start + duration <= block_end_at:
                    end = start + duration
                    if earliest <= start <= latest and not _overlaps_any(start, end, taken):
                        slots.append(Slot(provider.id, start, end))
                    start += step
            day += timedelta(days=1)

    slots.sort(key=lambda s: (s.start_at, s.provider_id))
    return slots


def _working_blocks(provider: Provider) -> dict[int, list[tuple[time, time]]]:
    """Provider's hours per weekday, with touching/overlapping blocks merged.

    09:00-12:00 + 12:00-15:00 becomes 09:00-15:00, so an 11:30-12:30 slot is possible.
    09:00-13:00 + 14:00-18:00 stays as two blocks (that's a lunch break).
    """
    blocks: dict[int, list[tuple[time, time]]] = {}
    for h in sorted(provider.business_hours, key=lambda h: (h.weekday, h.start_time)):
        day_blocks = blocks.setdefault(h.weekday, [])
        if day_blocks and h.start_time <= day_blocks[-1][1]:
            last_start, last_end = day_blocks[-1]
            day_blocks[-1] = (last_start, max(last_end, h.end_time))
        else:
            day_blocks.append((h.start_time, h.end_time))
    return blocks


def _busy_appointments(
    session, *, provider_ids, patient_id, range_start, range_end, ignore_appointment_id
) -> list[Appointment]:
    """Non-cancelled appointments in the range for these providers (or this patient)."""
    who = [Appointment.provider_id.in_(provider_ids)]
    if patient_id is not None:
        who.append(Appointment.patient_id == patient_id)

    query = select(Appointment).where(
        Appointment.status != AppointmentStatus.CANCELLED,
        Appointment.start_at < range_end,
        Appointment.end_at > range_start,
        or_(*who),
    )
    if ignore_appointment_id is not None:
        query = query.where(Appointment.id != ignore_appointment_id)
    return list(session.scalars(query))


def _overlaps_any(start: datetime, end: datetime, taken: list[tuple[datetime, datetime]]) -> bool:
    """True if [start, end) overlaps any taken interval. Back-to-back does NOT overlap."""
    return any(start < taken_end and taken_start < end for taken_start, taken_end in taken)


# --- Book / reschedule / cancel ---------------------------------------------


def book_appointment(
    session: Session,
    *,
    patient_id: int,
    provider_id: int,
    appointment_type_id: int,
    start_at: datetime,
    actor: str,
    reason: str | None = None,
    now: datetime | None = None,
) -> Appointment:
    patient = _get(session, Patient, patient_id)
    provider = _get(session, Provider, provider_id)
    appt_type = _get(session, AppointmentType, appointment_type_id)

    if not patient.clinic_id == provider.clinic_id == appt_type.clinic_id:
        raise NotAllowed("Patient, provider and appointment type must belong to the same clinic.")
    _check_provider_and_type(provider, appt_type, actor)
    _check_slot_is_open(
        session, appt_type, provider, start_at, patient_id=patient.id, now=now
    )

    appointment = Appointment(
        patient=patient,
        provider=provider,
        appointment_type=appt_type,
        start_at=start_at,
        end_at=start_at + timedelta(minutes=appt_type.duration_minutes),
        reason=reason,
    )
    session.add(appointment)
    session.flush()  # assigns appointment.id so the audit entry can reference it

    record(
        session,
        actor=actor,
        action="appointment.book",
        entity_type="appointment",
        entity_id=appointment.id,
        details=(
            f"patient_id={patient.id} provider_id={provider.id} "
            f"type_id={appt_type.id} start={start_at.isoformat()}"
        ),
    )
    session.commit()
    return appointment


def reschedule_appointment(
    session: Session,
    *,
    appointment_id: int,
    new_start_at: datetime,
    actor: str,
    new_provider_id: int | None = None,
    now: datetime | None = None,
) -> Appointment:
    appointment = _get(session, Appointment, appointment_id)
    _check_can_change(appointment, now)

    provider = appointment.provider
    if new_provider_id is not None:
        provider = _get(session, Provider, new_provider_id)
        if provider.clinic_id != appointment.provider.clinic_id:
            raise NotAllowed("The new provider must belong to the same clinic.")
    _check_provider_and_type(provider, appointment.appointment_type, actor)
    _check_slot_is_open(
        session,
        appointment.appointment_type,
        provider,
        new_start_at,
        patient_id=appointment.patient_id,
        ignore_appointment_id=appointment.id,  # its own current slot doesn't count
        now=now,
    )

    old_start, old_provider_id = appointment.start_at, appointment.provider_id
    appointment.provider = provider
    appointment.start_at = new_start_at
    appointment.end_at = new_start_at + timedelta(
        minutes=appointment.appointment_type.duration_minutes
    )

    record(
        session,
        actor=actor,
        action="appointment.reschedule",
        entity_type="appointment",
        entity_id=appointment.id,
        details=(
            f"from={old_start.isoformat()} provider_id={old_provider_id} -> "
            f"to={new_start_at.isoformat()} provider_id={provider.id}"
        ),
    )
    session.commit()
    return appointment


def cancel_appointment(
    session: Session,
    *,
    appointment_id: int,
    actor: str,
    now: datetime | None = None,
) -> Appointment:
    appointment = _get(session, Appointment, appointment_id)
    _check_can_change(appointment, now)

    appointment.status = AppointmentStatus.CANCELLED
    record(
        session,
        actor=actor,
        action="appointment.cancel",
        entity_type="appointment",
        entity_id=appointment.id,
        details=f"start={appointment.start_at.isoformat()}",
    )
    session.commit()
    return appointment


# --- Checks -------------------------------------------------------------------


def _get(session: Session, model, object_id: int):
    obj = session.get(model, object_id)
    if obj is None:
        raise NotFound(f"{model.__name__} {object_id} was not found.")
    return obj


def _check_provider_and_type(provider: Provider, appt_type: AppointmentType, actor: str) -> None:
    if not provider.is_active:
        raise NotAllowed("This provider is not currently taking appointments.")
    if appt_type.staff_only and not is_staff(actor):
        raise NotAllowed(f"{appt_type.name} appointments can only be booked by clinic staff.")
    if not provider.offers(appt_type):
        raise NotAllowed(f"{provider.name} does not offer {appt_type.name} appointments.")


def _check_can_change(appointment: Appointment, now: datetime | None) -> None:
    if appointment.status != AppointmentStatus.BOOKED:
        raise NotAllowed(f"This appointment is {appointment.status}, so it can't be changed.")
    if appointment.start_at <= clinic_now(appointment.provider.clinic, now):
        raise NotAllowed("This appointment has already started or passed.")


def _check_slot_is_open(
    session: Session,
    appt_type: AppointmentType,
    provider: Provider,
    start_at: datetime,
    *,
    patient_id: int,
    ignore_appointment_id: int | None = None,
    now: datetime | None = None,
) -> None:
    """Booking uses the SAME logic as searching: the time must be in the open-slot list."""
    now = clinic_now(provider.clinic, now)
    if start_at < now + MIN_NOTICE:
        raise SlotUnavailable(
            "That time is in the past or too soon. Appointments need at least 1 hour's notice."
        )
    if start_at > now + BOOKING_HORIZON:
        raise SlotUnavailable("That time is too far ahead. We book up to 180 days in advance.")

    open_slots = find_open_slots(
        session,
        appointment_type_id=appt_type.id,
        start_date=start_at.date(),
        end_date=start_at.date(),
        provider_id=provider.id,
        patient_id=patient_id,
        ignore_appointment_id=ignore_appointment_id,
        now=now,
    )
    if not any(slot.start_at == start_at for slot in open_slots):
        raise SlotUnavailable("That time is not available. Please choose another slot.")
