"""Tests for scheduling logic.

Time is frozen: "today" is Tuesday 1 Dec 2026 and "now" is 10:00 clinic time.
Seeded appointments (see data/seed.py):
  - Dr. Rivera, Mon 7 Dec, 09:00-09:30 Exam     (patient 1)
  - Dr. Okafor, Thu 3 Dec, 10:00-10:45 Filling  (patient 2)
  - Kim Lee,    Tue 8 Dec, 08:00-09:00 Cleaning (patient 3)
Working hours:
  - Rivera: Mon-Wed 09-13 and 14-18   (dentist: Exam, Filling, Emergency)
  - Okafor: Wed-Fri 08-12 and 13-17   (dentist: Exam, Filling, Emergency)
  - Lee:    Tue-Sat 08-14             (hygienist: Cleaning)
Durations: Cleaning 60, Exam 30, Filling 45, Emergency 30.
"""

from datetime import date, datetime, time, timedelta

import pytest

from clinicflow.models import (
    Appointment,
    AppointmentStatus,
    AppointmentType,
    AuditLog,
    BusinessHours,
    Clinic,
    Patient,
    Provider,
)
from clinicflow.scheduling import (
    AGENT,
    NotAllowed,
    NotFound,
    SchedulingError,
    SlotUnavailable,
    book_appointment,
    cancel_appointment,
    find_open_slots,
    reschedule_appointment,
    staff_actor,
)
from data.seed import seed

TODAY = date(2026, 12, 1)  # Tuesday
NOW = datetime(2026, 12, 1, 10, 0)
STAFF = staff_actor(1)

TUE_DEC_1 = date(2026, 12, 1)
WED_DEC_2 = date(2026, 12, 2)
THU_DEC_3 = date(2026, 12, 3)
MON_DEC_7 = date(2026, 12, 7)


# --- Helpers ----------------------------------------------------------------


@pytest.fixture
def db(session):
    seed(session, today=TODAY)
    return session


def provider(db, name) -> Provider:
    return db.query(Provider).filter_by(name=name).one()


def appt_type(db, name) -> AppointmentType:
    return db.query(AppointmentType).filter_by(name=name).one()


def patient(db, n) -> Patient:
    """The n-th seeded patient (1-based)."""
    return db.query(Patient).order_by(Patient.id).all()[n - 1]


def seeded_appointment(db, provider_name) -> Appointment:
    return db.query(Appointment).filter_by(provider=provider(db, provider_name)).one()


def slot_times(db, type_name, day, provider_name=None, **kwargs) -> list[time]:
    slots = find_open_slots(
        db,
        appointment_type_id=appt_type(db, type_name).id,
        start_date=day,
        end_date=day,
        provider_id=provider(db, provider_name).id if provider_name else None,
        now=kwargs.pop("now", NOW),
        **kwargs,
    )
    return [s.start_at.time() for s in slots]


def book(db, *, provider_name, type_name, start_at, patient_n=4, actor=AGENT, now=NOW):
    return book_appointment(
        db,
        patient_id=patient(db, patient_n).id,
        provider_id=provider(db, provider_name).id,
        appointment_type_id=appt_type(db, type_name).id,
        start_at=start_at,
        actor=actor,
        reason="Checkup",
        now=now,
    )


# --- Finding slots: business hours & lunch breaks ---------------------------


def test_slots_stay_inside_business_hours(db):
    times = slot_times(db, "Exam", WED_DEC_2, "Dr. Ana Rivera")
    assert times[0] == time(9, 0)
    assert times[-1] == time(17, 30)  # 17:30-18:00 is the last exam that fits


def test_slots_follow_the_15_minute_grid(db):
    times = slot_times(db, "Exam", WED_DEC_2, "Dr. Ana Rivera")
    assert all(t.minute in (0, 15, 30, 45) for t in times)


def test_appointment_must_not_run_into_lunch_break(db):
    times = slot_times(db, "Filling", WED_DEC_2, "Dr. Ana Rivera")  # 45 min
    assert time(12, 15) in times  # 12:15-13:00 fits exactly
    assert time(12, 30) not in times  # would end 13:15, during lunch
    assert time(13, 0) not in times  # lunch
    assert time(13, 30) not in times  # lunch
    assert time(14, 0) in times  # afternoon block


def test_touching_blocks_are_merged(db):
    p = provider(db, "Dr. Ana Rivera")
    # Replace Wednesday hours with two blocks that touch at 12:00 (no break).
    p.business_hours = [h for h in p.business_hours if h.weekday != 2] + [
        BusinessHours(weekday=2, start_time=time(9), end_time=time(12)),
        BusinessHours(weekday=2, start_time=time(12), end_time=time(15)),
    ]
    db.commit()

    times = slot_times(db, "Filling", WED_DEC_2, "Dr. Ana Rivera")
    assert time(11, 30) in times  # 11:30-12:15 spans both blocks


def test_no_slots_on_providers_day_off(db):
    assert slot_times(db, "Exam", THU_DEC_3, "Dr. Ana Rivera") == []  # Rivera: Mon-Wed


def test_inactive_provider_has_no_slots(db):
    provider(db, "Dr. Ana Rivera").is_active = False
    db.commit()
    assert slot_times(db, "Exam", WED_DEC_2, "Dr. Ana Rivera") == []


def test_all_providers_are_searched_and_sorted(db):
    slots = find_open_slots(
        db,
        appointment_type_id=appt_type(db, "Exam").id,
        start_date=WED_DEC_2,
        end_date=WED_DEC_2,
        now=NOW,
    )
    # All three work on Wednesday, but only the two dentists do exams.
    assert {s.provider_id for s in slots} == {
        provider(db, n).id for n in ("Dr. Ana Rivera", "Dr. Ben Okafor")
    }
    assert slots == sorted(slots, key=lambda s: (s.start_at, s.provider_id))


def test_only_providers_offering_the_type_get_slots(db):
    cleaning = find_open_slots(db, appointment_type_id=appt_type(db, "Cleaning").id,
                               start_date=WED_DEC_2, end_date=WED_DEC_2, now=NOW)
    assert {s.provider_id for s in cleaning} == {provider(db, "Kim Lee").id}
    # Asking for a dentist's cleaning slots gives nothing.
    assert slot_times(db, "Cleaning", WED_DEC_2, "Dr. Ana Rivera") == []


# --- Finding slots: overlaps ------------------------------------------------


def test_existing_appointment_blocks_overlapping_slots(db):
    # Rivera has an exam Mon 09:00-09:30.
    times = slot_times(db, "Exam", MON_DEC_7, "Dr. Ana Rivera")
    assert time(9, 0) not in times
    assert time(9, 15) not in times  # 09:15-09:45 overlaps 09:00-09:30


def test_back_to_back_is_allowed(db):
    times = slot_times(db, "Exam", MON_DEC_7, "Dr. Ana Rivera")
    assert time(9, 30) in times  # starts exactly when the previous one ends


def test_longer_appointment_cannot_start_before_existing_one(db):
    # Okafor has a filling Thu 10:00-10:45. Another 45-min filling at 09:30 would end 10:15.
    times = slot_times(db, "Filling", THU_DEC_3, "Dr. Ben Okafor")
    assert time(9, 15) in times  # 09:15-10:00, ends exactly at 10:00
    assert time(9, 30) not in times
    assert time(10, 30) not in times  # starts during the filling
    assert time(10, 45) in times


def test_cancelled_appointment_frees_the_slot(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")
    cancel_appointment(db, appointment_id=appt.id, actor=STAFF, now=NOW)
    assert time(9, 0) in slot_times(db, "Exam", MON_DEC_7, "Dr. Ana Rivera")


def test_patient_cannot_be_in_two_places_at_once(db):
    # Patient 1 books a cleaning with Kim Lee Wed 09:00-10:00 ...
    book(db, provider_name="Kim Lee", type_name="Cleaning",
         start_at=datetime(2026, 12, 2, 9, 0), patient_n=1)
    # ... so for patient 1, a Dr. Rivera exam between 09:00 and 09:45 is not offered.
    times = slot_times(db, "Exam", WED_DEC_2, "Dr. Ana Rivera", patient_id=patient(db, 1).id)
    assert time(9, 0) not in times
    assert time(9, 45) not in times
    assert time(10, 0) in times
    # Other patients still see 09:00.
    assert time(9, 0) in slot_times(db, "Exam", WED_DEC_2, "Dr. Ana Rivera")


# --- Finding slots: past, notice, horizon -----------------------------------


def test_no_slots_in_the_past_or_within_one_hour(db):
    # Now is Tue 10:00. Kim Lee works Tue 08-14. Earliest allowed is 11:00.
    times = slot_times(db, "Cleaning", TUE_DEC_1, "Kim Lee")
    assert times[0] == time(11, 0)


def test_no_slots_on_a_past_day(db):
    assert slot_times(db, "Cleaning", date(2026, 11, 25), "Kim Lee") == []


def test_no_slots_beyond_booking_horizon(db):
    far_wednesday = WED_DEC_2 + timedelta(weeks=30)  # ~210 days ahead
    assert slot_times(db, "Exam", far_wednesday, "Dr. Ana Rivera") == []


def test_search_range_is_validated(db):
    exam_id = appt_type(db, "Exam").id
    with pytest.raises(SchedulingError):
        find_open_slots(db, appointment_type_id=exam_id,
                        start_date=WED_DEC_2, end_date=TUE_DEC_1, now=NOW)
    with pytest.raises(SchedulingError):
        find_open_slots(db, appointment_type_id=exam_id,
                        start_date=WED_DEC_2, end_date=WED_DEC_2 + timedelta(days=31), now=NOW)


# --- Booking ----------------------------------------------------------------


def test_book_creates_appointment_with_correct_end_time(db):
    appt = book(db, provider_name="Dr. Ana Rivera", type_name="Filling",
                start_at=datetime(2026, 12, 2, 9, 0))
    assert appt.id is not None
    assert appt.status == AppointmentStatus.BOOKED
    assert appt.end_at == datetime(2026, 12, 2, 9, 45)


def test_book_writes_audit_entry_without_phi(db):
    appt = book(db, provider_name="Dr. Ana Rivera", type_name="Exam",
                start_at=datetime(2026, 12, 2, 9, 0))
    entry = db.query(AuditLog).filter_by(action="appointment.book").one()
    assert entry.actor == AGENT
    assert entry.entity_id == appt.id

    p = appt.patient
    for phi in (p.first_name, p.last_name, p.phone, str(p.date_of_birth), appt.reason):
        assert phi not in entry.details


def test_cannot_double_book_a_slot(db):
    start = datetime(2026, 12, 2, 9, 0)
    book(db, provider_name="Dr. Ana Rivera", type_name="Exam", start_at=start, patient_n=4)
    with pytest.raises(SlotUnavailable):
        book(db, provider_name="Dr. Ana Rivera", type_name="Exam", start_at=start, patient_n=5)


def test_cannot_book_in_the_past(db):
    with pytest.raises(SlotUnavailable, match="past or too soon"):
        book(db, provider_name="Kim Lee", type_name="Cleaning",
             start_at=datetime(2026, 12, 1, 9, 0))


def test_cannot_book_with_less_than_one_hour_notice(db):
    with pytest.raises(SlotUnavailable, match="past or too soon"):
        book(db, provider_name="Kim Lee", type_name="Cleaning",
             start_at=datetime(2026, 12, 1, 10, 30))


def test_cannot_book_type_the_provider_does_not_offer(db):
    with pytest.raises(NotAllowed, match="does not offer Cleaning"):
        book(db, provider_name="Dr. Ana Rivera", type_name="Cleaning",
             start_at=datetime(2026, 12, 2, 9, 0))


def test_cannot_reschedule_to_provider_who_does_not_offer_type(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")  # an Exam
    with pytest.raises(NotAllowed, match="does not offer Exam"):
        reschedule_appointment(db, appointment_id=appt.id,
                               new_provider_id=provider(db, "Kim Lee").id,
                               new_start_at=datetime(2026, 12, 2, 9, 0), actor=AGENT, now=NOW)


def test_cannot_book_too_far_ahead(db):
    with pytest.raises(SlotUnavailable, match="too far ahead"):
        book(db, provider_name="Dr. Ana Rivera", type_name="Exam",
             start_at=datetime(2027, 7, 7, 9, 0))


def test_cannot_book_off_grid_time(db):
    with pytest.raises(SlotUnavailable):
        book(db, provider_name="Dr. Ana Rivera", type_name="Exam",
             start_at=datetime(2026, 12, 2, 9, 5))


def test_cannot_book_during_lunch(db):
    with pytest.raises(SlotUnavailable):
        book(db, provider_name="Dr. Ana Rivera", type_name="Exam",
             start_at=datetime(2026, 12, 2, 13, 15))


def test_agent_cannot_book_staff_only_type(db):
    with pytest.raises(NotAllowed, match="only be booked by clinic staff"):
        book(db, provider_name="Dr. Ana Rivera", type_name="Emergency",
             start_at=datetime(2026, 12, 2, 9, 0), actor=AGENT)


def test_staff_can_book_staff_only_type(db):
    appt = book(db, provider_name="Dr. Ana Rivera", type_name="Emergency",
                start_at=datetime(2026, 12, 2, 9, 0), actor=STAFF)
    assert appt.appointment_type.name == "Emergency"


def test_cannot_book_inactive_provider(db):
    provider(db, "Dr. Ana Rivera").is_active = False
    db.commit()
    with pytest.raises(NotAllowed):
        book(db, provider_name="Dr. Ana Rivera", type_name="Exam",
             start_at=datetime(2026, 12, 2, 9, 0))


def test_cannot_book_patient_from_another_clinic(db):
    other = Clinic(name="Other Clinic (DEMO)", phone="555-0199", timezone="America/New_York")
    outsider = Patient(clinic=other, first_name="Other", last_name="Person",
                       date_of_birth=date(1990, 1, 1), phone="555-0198")
    db.add_all([other, outsider])
    db.commit()
    with pytest.raises(NotAllowed):
        book_appointment(
            db,
            patient_id=outsider.id,
            provider_id=provider(db, "Dr. Ana Rivera").id,
            appointment_type_id=appt_type(db, "Exam").id,
            start_at=datetime(2026, 12, 2, 9, 0),
            actor=AGENT,
            now=NOW,
        )


def test_unknown_ids_raise_not_found(db):
    with pytest.raises(NotFound):
        book_appointment(db, patient_id=9999, provider_id=1, appointment_type_id=1,
                         start_at=datetime(2026, 12, 2, 9, 0), actor=AGENT, now=NOW)


def test_failed_booking_writes_nothing(db):
    before = (db.query(Appointment).count(), db.query(AuditLog).count())
    with pytest.raises(SlotUnavailable):
        book(db, provider_name="Kim Lee", type_name="Cleaning",
             start_at=datetime(2026, 12, 1, 9, 0))
    after = (db.query(Appointment).count(), db.query(AuditLog).count())
    assert before == after


# --- Rescheduling -----------------------------------------------------------


def test_reschedule_moves_appointment_and_frees_old_slot(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")  # Mon 09:00 exam
    reschedule_appointment(db, appointment_id=appt.id,
                           new_start_at=datetime(2026, 12, 7, 14, 0), actor=AGENT, now=NOW)

    assert appt.start_at == datetime(2026, 12, 7, 14, 0)
    assert appt.end_at == datetime(2026, 12, 7, 14, 30)
    assert time(9, 0) in slot_times(db, "Exam", MON_DEC_7, "Dr. Ana Rivera")

    entry = db.query(AuditLog).filter_by(action="appointment.reschedule").one()
    assert "2026-12-07T09:00" in entry.details and "2026-12-07T14:00" in entry.details


def test_reschedule_can_overlap_its_own_old_slot(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")  # Mon 09:00-09:30
    reschedule_appointment(db, appointment_id=appt.id,
                           new_start_at=datetime(2026, 12, 7, 9, 15), actor=AGENT, now=NOW)
    assert appt.start_at == datetime(2026, 12, 7, 9, 15)


def test_reschedule_to_another_provider(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")
    okafor = provider(db, "Dr. Ben Okafor")
    reschedule_appointment(db, appointment_id=appt.id, new_provider_id=okafor.id,
                           new_start_at=datetime(2026, 12, 3, 8, 0), actor=AGENT, now=NOW)
    assert appt.provider_id == okafor.id


def test_cannot_reschedule_into_taken_slot(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")
    with pytest.raises(SlotUnavailable):
        # Okafor's filling is Thu 10:00-10:45.
        reschedule_appointment(db, appointment_id=appt.id,
                               new_provider_id=provider(db, "Dr. Ben Okafor").id,
                               new_start_at=datetime(2026, 12, 3, 10, 15), actor=AGENT, now=NOW)


def test_cannot_reschedule_cancelled_appointment(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")
    cancel_appointment(db, appointment_id=appt.id, actor=AGENT, now=NOW)
    with pytest.raises(NotAllowed, match="cancelled"):
        reschedule_appointment(db, appointment_id=appt.id,
                               new_start_at=datetime(2026, 12, 7, 14, 0), actor=AGENT, now=NOW)


def test_cannot_reschedule_past_appointment(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")  # Mon 7 Dec 09:00
    later = datetime(2026, 12, 7, 9, 10)
    with pytest.raises(NotAllowed, match="already started"):
        reschedule_appointment(db, appointment_id=appt.id,
                               new_start_at=datetime(2026, 12, 8, 9, 0), actor=AGENT, now=later)


def test_agent_cannot_reschedule_staff_only_appointment(db):
    appt = book(db, provider_name="Dr. Ana Rivera", type_name="Emergency",
                start_at=datetime(2026, 12, 2, 9, 0), actor=STAFF)
    with pytest.raises(NotAllowed):
        reschedule_appointment(db, appointment_id=appt.id,
                               new_start_at=datetime(2026, 12, 2, 10, 0), actor=AGENT, now=NOW)


# --- Cancelling -------------------------------------------------------------


def test_cancel_sets_status_and_writes_audit(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")
    cancel_appointment(db, appointment_id=appt.id, actor=AGENT, now=NOW)

    assert appt.status == AppointmentStatus.CANCELLED
    assert db.get(Appointment, appt.id) is not None  # row kept, not deleted
    entry = db.query(AuditLog).filter_by(action="appointment.cancel").one()
    assert entry.entity_id == appt.id


def test_cannot_cancel_twice(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")
    cancel_appointment(db, appointment_id=appt.id, actor=AGENT, now=NOW)
    with pytest.raises(NotAllowed):
        cancel_appointment(db, appointment_id=appt.id, actor=AGENT, now=NOW)


def test_cannot_cancel_past_appointment(db):
    appt = seeded_appointment(db, "Dr. Ana Rivera")
    with pytest.raises(NotAllowed, match="already started"):
        cancel_appointment(db, appointment_id=appt.id, actor=AGENT,
                           now=datetime(2026, 12, 8, 12, 0))
