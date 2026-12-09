"""Tests for the reminder job (clinicflow/reminders.py).

Time is frozen: the data is seeded on Tue 2026-12-01, and "now" is
Wed 2026-12-02 12:00. The only seeded appointment in the next 24 hours is
Sample Brooks's filling with Dr. Okafor on Thu 2026-12-03 at 10:00.
"""

import logging
from datetime import date, datetime

import pytest

from clinicflow.models import (
    Appointment,
    AppointmentStatus,
    AuditLog,
    Patient,
    Provider,
    Reminder,
)
from clinicflow.reminders import (
    SimulatedSender,
    mask_contact,
    send_due_reminders,
)
from clinicflow.scheduling import AGENT, reschedule_appointment
from data.seed import seed

NOW = datetime(2026, 12, 2, 12, 0)  # Wednesday noon, clinic time
THURSDAY_10AM = datetime(2026, 12, 3, 10, 0)


@pytest.fixture
def clinic(session):
    return seed(session, today=date(2026, 12, 1))


@pytest.fixture
def sender():
    return SimulatedSender()


def thursday_appointment(session) -> Appointment:
    return session.query(Appointment).filter_by(start_at=THURSDAY_10AM).one()


# --- The happy path ---------------------------------------------------------


def test_sends_reminder_for_appointment_within_24_hours(session, clinic, sender):
    result = send_due_reminders(session, sender, now=NOW)

    assert result.sent == 1
    [message] = sender.outbox
    assert message.channel == "sms"
    assert message.to == "555-0102"
    assert message.body == (
        "Hi Sample, this is a reminder of your appointment at Bright Smile Dental (DEMO) "
        "on Thu Dec 3 at 10:00 AM. To change it, call 555-0100."
    )


def test_message_is_minimum_necessary(session, clinic, sender):
    send_due_reminders(session, sender, now=NOW)
    appt = thursday_appointment(session)
    body = sender.outbox[0].body
    assert appt.reason not in body
    assert appt.patient.last_name not in body
    assert appt.appointment_type.name not in body  # "Filling" also hints at the reason


def test_records_reminder_and_audit_entry_without_phi(session, clinic, sender):
    send_due_reminders(session, sender, now=NOW)
    appt = thursday_appointment(session)

    reminder = session.query(Reminder).one()
    assert (reminder.appointment_id, reminder.appointment_start_at, reminder.channel) == (
        appt.id,
        THURSDAY_10AM,
        "sms",
    )

    entry = session.query(AuditLog).filter_by(action="reminder.send").one()
    assert (entry.actor, entry.entity_type, entry.entity_id) == (
        "system:reminders",
        "appointment",
        appt.id,
    )
    patient = appt.patient
    for phi in (patient.first_name, patient.last_name, patient.phone, appt.reason):
        assert phi not in entry.details


def test_log_output_contains_no_phi(session, clinic, sender, caplog):
    with caplog.at_level(logging.INFO, logger="clinicflow.reminders"):
        send_due_reminders(session, sender, now=NOW)

    assert "reminder sent" in caplog.text
    assert "***0102" in caplog.text  # masked destination only
    patient = thursday_appointment(session).patient
    for phi in (patient.first_name, patient.last_name, patient.phone, sender.outbox[0].body):
        assert phi not in caplog.text


# --- Which appointments qualify --------------------------------------------


def test_skips_cancelled_appointments(session, clinic, sender):
    thursday_appointment(session).status = AppointmentStatus.CANCELLED
    session.commit()
    assert send_due_reminders(session, sender, now=NOW).sent == 0


def test_skips_appointments_more_than_24_hours_away(session, clinic, sender):
    # Tuesday 9:00 is 49 hours before Thursday 10:00: nothing is due yet.
    assert send_due_reminders(session, sender, now=datetime(2026, 12, 1, 9, 0)).sent == 0


def test_skips_appointments_already_started(session, clinic, sender):
    after_start = datetime(2026, 12, 3, 10, 30)
    assert send_due_reminders(session, sender, now=after_start).sent == 0


def test_running_twice_sends_once(session, clinic, sender):
    send_due_reminders(session, sender, now=NOW)
    second = send_due_reminders(session, sender, now=NOW)
    assert second.sent == 0
    assert len(sender.outbox) == 1
    assert session.query(Reminder).count() == 1


def test_rescheduled_appointment_is_reminded_again(session, clinic, sender):
    send_due_reminders(session, sender, now=NOW)
    appt = thursday_appointment(session)
    reschedule_appointment(
        session,
        appointment_id=appt.id,
        new_start_at=datetime(2026, 12, 3, 11, 0),
        actor=AGENT,
        now=NOW,
    )

    result = send_due_reminders(session, sender, now=NOW)
    assert result.sent == 1
    assert "11:00 AM" in sender.outbox[-1].body
    assert session.query(Reminder).count() == 2


# --- Consent, quiet hours, channel -----------------------------------------


def test_skips_patient_without_consent(session, clinic, sender):
    thursday_appointment(session).patient.reminders_opt_in = False
    session.commit()

    result = send_due_reminders(session, sender, now=NOW)
    assert (result.sent, result.skipped_no_consent) == (0, 1)
    assert sender.outbox == []


def test_new_patients_are_opted_out_by_default(session, clinic):
    patient = Patient(
        clinic=clinic,
        first_name="New",
        last_name="Person",
        date_of_birth=date(2000, 1, 1),
        phone="555-0199",
    )
    session.add(patient)
    session.commit()
    assert patient.reminders_opt_in is False


def test_seed_has_two_patients_opted_out(session, clinic):
    assert session.query(Patient).filter_by(reminders_opt_in=False).count() == 2


@pytest.mark.parametrize(
    "clock",
    [datetime(2026, 12, 2, 7, 59), datetime(2026, 12, 2, 20, 0), datetime(2026, 12, 2, 23, 0)],
)
def test_sends_nothing_during_quiet_hours(session, clinic, sender, clock):
    # Thursday 10:00 is within 24 hours of all these times, but it's too early/late.
    result = send_due_reminders(session, sender, now=clock)
    assert result.sent == 0
    assert result.quiet_hours_clinics == [clinic.id]


def test_sends_at_start_of_sending_hours(session, clinic, sender):
    assert send_due_reminders(session, sender, now=datetime(2026, 12, 2, 10, 0)).sent == 1


def test_uses_email_when_phone_is_blank(session, clinic, sender):
    thursday_appointment(session).patient.phone = ""
    session.commit()

    send_due_reminders(session, sender, now=NOW)
    [message] = sender.outbox
    assert (message.channel, message.to) == ("email", "s.brooks@example.com")


def test_skips_patient_with_no_contact_details(session, clinic, sender):
    patient = thursday_appointment(session).patient
    patient.phone, patient.email = "", None
    session.commit()

    result = send_due_reminders(session, sender, now=NOW)
    assert (result.sent, result.skipped_no_contact) == (0, 1)


# --- Failures ---------------------------------------------------------------


class BrokenSender:
    def send(self, message):
        raise ConnectionError("provider down")


def test_failed_send_records_nothing_and_is_retried(session, clinic, sender, caplog):
    with caplog.at_level(logging.ERROR, logger="clinicflow.reminders"):
        result = send_due_reminders(session, BrokenSender(), now=NOW)

    assert (result.sent, result.failed) == (0, 1)
    assert session.query(Reminder).count() == 0
    assert session.query(AuditLog).filter_by(action="reminder.send").count() == 0
    assert "ConnectionError" in caplog.text

    # Next run, the provider is back: the reminder goes out.
    assert send_due_reminders(session, sender, now=NOW).sent == 1


def test_each_due_appointment_gets_one_reminder(session, clinic, sender):
    # Several due appointments: each gets exactly one reminder.
    okafor = session.query(Provider).filter_by(name="Dr. Ben Okafor").one()
    other = session.query(Patient).filter_by(last_name="Fischer").one()
    session.add(
        Appointment(
            provider=okafor,
            patient=other,
            appointment_type=thursday_appointment(session).appointment_type,
            start_at=datetime(2026, 12, 3, 8, 0),
            end_at=datetime(2026, 12, 3, 8, 45),
        )
    )
    session.commit()

    result = send_due_reminders(session, sender, now=NOW)
    assert result.sent == 2
    assert sorted(m.to for m in sender.outbox) == ["555-0102", "555-0106"]


# --- Masking ----------------------------------------------------------------


@pytest.mark.parametrize(
    "value, masked",
    [("555-0101", "***0101"), ("(555) 010-1234", "***1234"), ("t.alvarez@example.com", "***@example.com")],
)
def test_mask_contact(value, masked):
    assert mask_contact(value) == masked
