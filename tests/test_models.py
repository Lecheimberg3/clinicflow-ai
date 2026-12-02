from datetime import date, datetime, time

import pytest
from sqlalchemy.exc import IntegrityError

from clinicflow.models import (
    Appointment,
    AppointmentStatus,
    AppointmentType,
    AuditLog,
    AuditLogIsAppendOnly,
    BusinessHours,
    Patient,
    Provider,
)
from data.seed import next_weekday, seed


# --- Seed data -------------------------------------------------------------


def test_seed_creates_expected_data(session):
    clinic = seed(session)

    assert len(clinic.providers) == 3
    assert len(clinic.patients) == 10
    assert session.query(Appointment).count() == 3
    durations = {t.name: t.duration_minutes for t in clinic.appointment_types}
    assert durations == {"Cleaning": 60, "Exam": 30, "Filling": 45, "Emergency": 30}


def test_seed_providers_offer_the_right_types(session):
    clinic = seed(session)
    offered = {p.name: sorted(t.name for t in p.appointment_types) for p in clinic.providers}
    assert offered == {
        "Dr. Ana Rivera": ["Emergency", "Exam", "Filling"],
        "Dr. Ben Okafor": ["Emergency", "Exam", "Filling"],
        "Kim Lee": ["Cleaning"],
    }


def test_seed_appointments_match_what_provider_offers(session):
    seed(session)
    for appt in session.query(Appointment):
        assert appt.provider.offers(appt.appointment_type)


def test_only_emergency_is_staff_only(session):
    clinic = seed(session)
    staff_only = {t.name for t in clinic.appointment_types if t.staff_only}
    assert staff_only == {"Emergency"}


def test_appointment_type_is_not_staff_only_by_default(session):
    clinic = seed(session)
    new_type = AppointmentType(clinic=clinic, name="Consult", duration_minutes=20)
    session.add(new_type)
    session.commit()
    assert new_type.staff_only is False


def test_seed_appointments_fall_inside_provider_hours(session):
    seed(session)
    for appt in session.query(Appointment):
        day = appt.start_at.weekday()
        assert any(
            h.weekday == day
            and h.start_time <= appt.start_at.time()
            and appt.end_at.time() <= h.end_time
            for h in appt.provider.business_hours
        ), f"{appt} is outside its provider's hours"


def test_seed_appointment_length_matches_type(session):
    seed(session)
    for appt in session.query(Appointment):
        minutes = (appt.end_at - appt.start_at).total_seconds() / 60
        assert minutes == appt.appointment_type.duration_minutes


def test_new_appointment_defaults_to_booked(session):
    seed(session)
    assert all(a.status == AppointmentStatus.BOOKED for a in session.query(Appointment))


def test_next_weekday_is_strictly_after_start():
    monday = date(2026, 11, 30)
    assert next_weekday(monday, 0) == date(2026, 12, 7)  # next Monday, not today
    assert next_weekday(monday, 1) == date(2026, 12, 1)


# --- Database rules --------------------------------------------------------


def test_foreign_keys_are_enforced(session):
    seed(session)
    provider = session.query(Provider).first()
    appt_type = session.query(AppointmentType).first()
    session.add(
        Appointment(
            provider_id=provider.id,
            patient_id=9999,  # does not exist
            appointment_type_id=appt_type.id,
            start_at=datetime(2030, 1, 7, 9, 0),
            end_at=datetime(2030, 1, 7, 9, 30),
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()


def test_business_hours_must_end_after_start(session):
    seed(session)
    provider = session.query(Provider).first()
    session.add(
        BusinessHours(provider=provider, weekday=0, start_time=time(17), end_time=time(9))
    )
    with pytest.raises(IntegrityError):
        session.commit()


def test_weekday_must_be_0_to_6(session):
    seed(session)
    provider = session.query(Provider).first()
    session.add(BusinessHours(provider=provider, weekday=7, start_time=time(9), end_time=time(17)))
    with pytest.raises(IntegrityError):
        session.commit()


def test_appointment_must_end_after_start(session):
    seed(session)
    appt = session.query(Appointment).first()
    appt.end_at = appt.start_at
    with pytest.raises(IntegrityError):
        session.commit()


def test_appointment_type_names_unique_per_clinic(session):
    clinic = seed(session)
    session.add(AppointmentType(clinic=clinic, name="Cleaning", duration_minutes=90))
    with pytest.raises(IntegrityError):
        session.commit()


# --- PHI safety -------------------------------------------------------------


def test_repr_never_contains_phi(session):
    seed(session)
    patient = session.query(Patient).first()
    appt = session.query(Appointment).first()

    text = repr(patient) + repr(appt)
    for phi in (patient.first_name, patient.last_name, patient.phone, str(patient.date_of_birth), appt.reason):
        assert phi not in text


# --- Audit log --------------------------------------------------------------


def test_audit_log_can_be_written(session):
    entry = AuditLog(actor="agent", action="appointment.book", entity_type="appointment", entity_id=1)
    session.add(entry)
    session.commit()
    assert entry.created_at is not None


def test_audit_log_cannot_be_modified(session):
    entry = AuditLog(actor="agent", action="appointment.book")
    session.add(entry)
    session.commit()

    entry.action = "something.else"
    with pytest.raises(AuditLogIsAppendOnly):
        session.commit()


def test_audit_log_cannot_be_deleted(session):
    entry = AuditLog(actor="agent", action="appointment.book")
    session.add(entry)
    session.commit()

    session.delete(entry)
    with pytest.raises(AuditLogIsAppendOnly):
        session.commit()
