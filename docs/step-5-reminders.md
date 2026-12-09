# Step 5 — Appointment reminders (simulated)

Status: approved and implemented on branch `step-5-reminders`.

## Goal

Send each patient a reminder about 24 hours before their appointment.
Messages are **simulated**. Nothing goes out by real SMS or email (that is out of
scope for the MVP). The job records what it would have sent.

## How it works

- Code: `clinicflow/reminders.py`, main function `send_due_reminders(session, sender, now=None)`.
- Run once: `python -m clinicflow.reminders`. In production a scheduler (cron or
  similar) would run it about every 15 minutes. Scheduling is kept outside the app,
  so no new dependency is needed.

### Which appointments get a reminder

An appointment qualifies when all of these are true:

1. its status is `booked` (cancelled, completed and no-show appointments are skipped);
2. it starts after now and no more than 24 hours from now (clinic local time);
3. no reminder has been sent yet for **this start time**.

### Rules checked before sending

| Rule | What happens |
|---|---|
| **Consent.** The patient must have `reminders_opt_in = True`. Automated texts in the US generally need prior consent (TCPA). The default is `False`, so a patient is opted out until they opt in. | Not opted in: skipped, counted as `skipped_no_consent`. |
| **Quiet hours.** Send only from 08:00 to 20:00, clinic local time. | Outside that window the job sends nothing and exits. The next run inside the window catches up. |
| **Channel.** SMS if the patient has a phone number, otherwise email. | No phone and no email: skipped, counted as `skipped_no_contact`. |

The phone number is currently required on `Patient`, so in practice the channel
is SMS. The email fallback keeps the code ready for patients without a phone.

Known side effect of quiet hours: an appointment booked at 9 PM for 8 AM the
next morning gets no reminder. This is accepted for the MVP.

### Message content: minimum necessary

> Hi Test, this is a reminder of your appointment at Bright Smile Dental (DEMO)
> on Thu Dec 10 at 10:00 AM. To change it, call 555-0100.

The message includes **only** the first name, clinic, date and time, and the
clinic's phone number. It deliberately leaves out the **reason for the visit**
and the last name. Anyone holding the phone can read a text, so this follows
HIPAA's "minimum necessary" principle.

## PHI handling: "just log it" vs. "never log PHI"

The reminder text is PHI, so it cannot go into logs. This step resolves the
conflict as follows:

- **Simulated sender (`SimulatedSender`).** It stands in for an SMS or email
  provider and keeps the full messages in an in-memory **outbox**, the way the
  real provider would receive them. Tests read the outbox to check the wording.
- **Application log.** It gets one masked line per reminder, for example
  `reminder sent: appointment=12 channel=sms to=***0101`. The line has no name,
  no message text and no full number or email.
- **Audit log.** It gets one entry per reminder: actor `system:reminders`,
  action `reminder.send`, the appointment ID, and the channel plus start time.
  The entry has no contact details.

## Never sending twice

- A new table `reminders` stores `appointment_id`, `appointment_start_at`,
  `channel` and `sent_at`. A unique constraint on
  `(appointment_id, appointment_start_at)` means the database itself refuses a
  second reminder for the same appointment at the same time.
- **Running the job twice** sends nothing new.
- **Rescheduling.** The start time is part of the key, so a rescheduled
  appointment gets a fresh reminder for its new time.
- **Send failures.** The reminder row and its audit entry are written only after
  a successful send. If sending fails, nothing is recorded, the error type (never
  the content) is logged, and the next run retries.
- **Known limitation.** If two copies of the job ran at exactly the same moment,
  both could send before either records. The unique constraint still prevents a
  duplicate record, but not a duplicate message. Run a single job instance. A
  real provider integration would add a send-side idempotency key.

## Data model changes

- `Patient.reminders_opt_in: bool`, default `False`.
- New table `Reminder`.
- The seed data has 8 of the 10 fake patients opted in. Mock Eriksen and Example
  Haddad are opted out, so the demo shows the consent rule working.

There is no migrations tool yet, so after pulling this change recreate the demo
database with `python -m data.seed`. Alembic is a candidate for later.

## Tests (`tests/test_reminders.py`)

- sends for a booked appointment inside 24 hours; the outbox has the right wording
- the message contains no reason for the visit and no last name
- skips cancelled appointments, past appointments, and appointments more than 24 hours away
- running the job twice sends once
- a rescheduled appointment is reminded again for its new time
- skips patients who have not opted in
- sends nothing during quiet hours
- uses email when the phone is blank; skips a patient with no contact details
- a failed send records nothing, and the next run retries
- writes one audit entry per reminder, with no PHI
- the captured log output contains no PHI

## Decisions

| Question | Decision |
|---|---|
| SMS consent flag | Yes: `reminders_opt_in`, default False |
| Quiet hours | Yes: 08:00–20:00 clinic time |
| How many reminders | One, 24 hours ahead. The table supports adding more later (e.g. 2 hours ahead). |
