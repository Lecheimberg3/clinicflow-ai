"""Appointment reminders (simulated SMS / email). Design: docs/step-5-reminders.md

Run once from the project root (a scheduler would run this every ~15 minutes):
    python -m clinicflow.reminders

PHI rules followed here:
- The message itself (first name, date, time) goes only to the sender's outbox.
- Logs get IDs and a masked destination (last 4 digits) only.
- The audit log gets the appointment ID, channel and start time — no contact details.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from clinicflow.audit import record
from clinicflow.models import Appointment, AppointmentStatus, Clinic, Provider, Reminder
from clinicflow.scheduling import clinic_now

logger = logging.getLogger(__name__)

# --- Settings ---------------------------------------------------------------

REMIND_AHEAD = timedelta(hours=24)  # remind for appointments starting within this window
QUIET_BEFORE = time(8, 0)  # send only from 08:00 ...
QUIET_AFTER = time(20, 0)  # ... until 20:00, clinic local time
ACTOR = "system:reminders"


# --- The (simulated) sender ------------------------------------------------


@dataclass(frozen=True)
class OutgoingMessage:
    channel: str  # "sms" or "email"
    to: str  # PHI: phone number or email address
    body: str  # PHI: contains the first name and appointment time


class SimulatedSender:
    """Stands in for a real SMS/email provider: keeps messages in memory.

    Swap this for a real provider later; it only needs a `send(message)` method.
    """

    def __init__(self):
        self.outbox: list[OutgoingMessage] = []

    def send(self, message: OutgoingMessage) -> None:
        self.outbox.append(message)


# --- The job ----------------------------------------------------------------


@dataclass
class RunResult:
    """What one run did. Counts only — safe to print."""

    sent: int = 0
    skipped_no_consent: int = 0
    skipped_no_contact: int = 0
    failed: int = 0
    quiet_hours_clinics: list[int] = field(default_factory=list)


def send_due_reminders(session: Session, sender, now: datetime | None = None) -> RunResult:
    """Send one reminder per upcoming appointment that is due one.

    `now` (clinic local time) lets tests freeze the clock.
    """
    result = RunResult()
    for clinic in session.scalars(select(Clinic)):
        local_now = clinic_now(clinic, now)
        if not is_sending_hours(local_now):
            result.quiet_hours_clinics.append(clinic.id)
            continue
        for appointment in _due_appointments(session, clinic, local_now):
            _remind(session, sender, clinic, appointment, result)
    return result


def is_sending_hours(local_now: datetime) -> bool:
    return QUIET_BEFORE <= local_now.time() < QUIET_AFTER


def _due_appointments(session: Session, clinic: Clinic, local_now: datetime) -> list[Appointment]:
    """Booked appointments starting in the next 24 hours, not yet reminded for that time."""
    already_reminded = select(Reminder.id).where(
        Reminder.appointment_id == Appointment.id,
        Reminder.appointment_start_at == Appointment.start_at,
    )
    query = (
        select(Appointment)
        .join(Provider)
        .where(
            Provider.clinic_id == clinic.id,
            Appointment.status == AppointmentStatus.BOOKED,
            Appointment.start_at > local_now,
            Appointment.start_at <= local_now + REMIND_AHEAD,
            ~already_reminded.exists(),
        )
        .order_by(Appointment.start_at)
    )
    return list(session.scalars(query))


def _remind(session, sender, clinic, appointment, result: RunResult) -> None:
    patient = appointment.patient
    if not patient.reminders_opt_in:
        result.skipped_no_consent += 1
        return

    channel, to = _choose_channel(patient)
    if channel is None:
        result.skipped_no_contact += 1
        return

    message = OutgoingMessage(channel=channel, to=to, body=reminder_text(clinic, appointment))
    try:
        sender.send(message)
    except Exception as e:  # any provider failure: record nothing, retry next run
        logger.error(
            "reminder failed: appointment=%s error=%s", appointment.id, type(e).__name__
        )
        result.failed += 1
        return

    # Record only AFTER a successful send, so a failure is retried next run.
    session.add(
        Reminder(
            appointment_id=appointment.id,
            appointment_start_at=appointment.start_at,
            channel=channel,
        )
    )
    record(
        session,
        actor=ACTOR,
        action="reminder.send",
        entity_type="appointment",
        entity_id=appointment.id,
        details=f"channel={channel} start={appointment.start_at.isoformat()}",
    )
    session.commit()
    logger.info(
        "reminder sent: appointment=%s channel=%s to=%s",
        appointment.id,
        channel,
        mask_contact(to),
    )
    result.sent += 1


def _choose_channel(patient) -> tuple[str | None, str | None]:
    """SMS if the patient has a phone number, else email, else nothing."""
    if patient.phone and patient.phone.strip():
        return "sms", patient.phone
    if patient.email and patient.email.strip():
        return "email", patient.email
    return None, None


def reminder_text(clinic: Clinic, appointment: Appointment) -> str:
    """Minimum necessary: first name, clinic, date/time, clinic phone. No reason for visit."""
    start = appointment.start_at
    hour = start.hour % 12 or 12
    when = f"{start:%a %b} {start.day} at {hour}:{start:%M} {start:%p}"
    return (
        f"Hi {appointment.patient.first_name}, this is a reminder of your appointment "
        f"at {clinic.name} on {when}. To change it, call {clinic.phone}."
    )


def mask_contact(value: str) -> str:
    """Keep only the last 4 characters (digits for a phone): '555-0101' -> '***0101'."""
    if "@" in value:
        return "***@" + value.split("@", 1)[1]  # the domain is not identifying
    digits = "".join(c for c in value if c.isdigit())
    return "***" + digits[-4:]


# --- Command line -------------------------------------------------------------

if __name__ == "__main__":
    from clinicflow.db import SessionLocal

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with SessionLocal() as session:
        result = send_due_reminders(session, SimulatedSender())
    # Counts only — never names, numbers or message text.
    print(
        f"Reminders: sent={result.sent} "
        f"skipped_no_consent={result.skipped_no_consent} "
        f"skipped_no_contact={result.skipped_no_contact} "
        f"failed={result.failed} "
        f"quiet_hours={'yes' if result.quiet_hours_clinics else 'no'}"
    )
