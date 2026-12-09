"""Fill the database with SYNTHETIC data. No real people, ever.

- Phone numbers use the 555-01xx range, which is reserved for fiction.
- Emails use example.com, which is reserved for documentation.

Run from the project root:
    python -m data.seed
WARNING: this wipes and recreates the database.
"""

from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from clinicflow.models import (
    Appointment,
    AppointmentType,
    BusinessHours,
    Clinic,
    Patient,
    Provider,
)

MON, TUE, WED, THU, FRI, SAT = range(6)

# (name, duration_minutes, staff_only)
APPOINTMENT_TYPES = [
    ("Cleaning", 60, False),
    ("Exam", 30, False),
    ("Filling", 45, False),
    ("Emergency", 30, True),  # only staff may book; the agent escalates instead
]

DENTIST_TYPES = ["Exam", "Filling", "Emergency"]
HYGIENIST_TYPES = ["Cleaning"]

# (name, title, appointment types offered, [(weekday, start, end), ...])
PROVIDERS = [
    (
        "Dr. Ana Rivera",
        "DDS",
        DENTIST_TYPES,
        [(d, time(9), time(13)) for d in (MON, TUE, WED)]
        + [(d, time(14), time(18)) for d in (MON, TUE, WED)],
    ),
    (
        "Dr. Ben Okafor",
        "DDS",
        DENTIST_TYPES,
        [(d, time(8), time(12)) for d in (WED, THU, FRI)]
        + [(d, time(13), time(17)) for d in (WED, THU, FRI)],
    ),
    (
        "Kim Lee",
        "Hygienist",
        HYGIENIST_TYPES,
        [(d, time(8), time(14)) for d in (TUE, WED, THU, FRI, SAT)],
    ),
]

# (first, last, date_of_birth, phone, email). Everyone has opted in to reminders
# except the names in NO_REMINDER_CONSENT, so the demo shows the consent rule.
PATIENTS = [
    ("Test", "Alvarez", date(1985, 3, 14), "555-0101", "t.alvarez@example.com"),
    ("Sample", "Brooks", date(1992, 7, 2), "555-0102", "s.brooks@example.com"),
    ("Demo", "Chen", date(1978, 11, 23), "555-0103", None),
    ("Fake", "Dubois", date(2001, 1, 9), "555-0104", "f.dubois@example.com"),
    ("Mock", "Eriksen", date(1965, 5, 30), "555-0105", None),
    ("Placeholder", "Fischer", date(1999, 9, 17), "555-0106", "p.fischer@example.com"),
    ("Dummy", "Garcia", date(1988, 12, 1), "555-0107", "d.garcia@example.com"),
    ("Example", "Haddad", date(2010, 4, 4), "555-0108", None),
    ("Trial", "Ivanova", date(1972, 8, 19), "555-0109", "t.ivanova@example.com"),
    ("Synthetic", "Jones", date(1995, 6, 25), "555-0110", "s.jones@example.com"),
]


NO_REMINDER_CONSENT = {"Eriksen", "Haddad"}


def next_weekday(start: date, weekday: int) -> date:
    """The first date strictly after `start` that falls on `weekday`."""
    days_ahead = (weekday - start.weekday() - 1) % 7 + 1
    return start + timedelta(days=days_ahead)


def seed(session: Session, today: date | None = None) -> Clinic:
    """Add one fake clinic with providers, hours, types, patients and a few appointments."""
    today = today or date.today()

    clinic = Clinic(
        name="Bright Smile Dental (DEMO)",
        phone="555-0100",
        timezone="America/New_York",
        slot_interval_minutes=15,
    )
    session.add(clinic)

    types = {
        name: AppointmentType(
            clinic=clinic, name=name, duration_minutes=minutes, staff_only=staff_only
        )
        for name, minutes, staff_only in APPOINTMENT_TYPES
    }
    session.add_all(types.values())

    providers = []
    for name, title, offered, hours in PROVIDERS:
        provider = Provider(clinic=clinic, name=name, title=title)
        provider.appointment_types = [types[t] for t in offered]
        provider.business_hours = [
            BusinessHours(weekday=wd, start_time=start, end_time=end)
            for wd, start, end in hours
        ]
        providers.append(provider)
    session.add_all(providers)

    patients = [
        Patient(
            clinic=clinic,
            first_name=f,
            last_name=l,
            date_of_birth=dob,
            phone=p,
            email=e,
            reminders_opt_in=l not in NO_REMINDER_CONSENT,
        )
        for f, l, dob, p, e in PATIENTS
    ]
    session.add_all(patients)

    # A few upcoming appointments (relative to today, so the demo never goes stale),
    # each placed inside that provider's working hours.
    rivera, okafor, lee = providers

    def book(provider, patient, type_name, day, start, reason):
        start_at = datetime.combine(day, start)
        end_at = start_at + timedelta(minutes=types[type_name].duration_minutes)
        return Appointment(
            provider=provider,
            patient=patient,
            appointment_type=types[type_name],
            start_at=start_at,
            end_at=end_at,
            reason=reason,
        )

    session.add_all(
        [
            book(rivera, patients[0], "Exam", next_weekday(today, MON), time(9, 0), "Routine checkup"),
            book(okafor, patients[1], "Filling", next_weekday(today, THU), time(10, 0), "Filling, lower left"),
            book(lee, patients[2], "Cleaning", next_weekday(today, TUE), time(8, 0), "6-month cleaning"),
        ]
    )

    session.commit()
    return clinic


if __name__ == "__main__":
    from clinicflow.db import Base, SessionLocal, engine, init_db

    Base.metadata.drop_all(engine)
    init_db(engine)
    with SessionLocal() as session:
        seed(session)
        # Print counts only — never names, phones or reasons.
        print(
            "Seeded: 1 clinic, "
            f"{session.query(Provider).count()} providers, "
            f"{session.query(AppointmentType).count()} appointment types, "
            f"{session.query(Patient).count()} patients, "
            f"{session.query(Appointment).count()} appointments."
        )
