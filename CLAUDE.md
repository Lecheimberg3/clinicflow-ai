# ClinicFlow AI — AI front desk for small dental & medical clinics

## Goal
An AI assistant that handles the front desk of a small clinic (1–10 providers):
answers patient FAQs, books / reschedules / cancels appointments, sends reminders,
and hands off to a human when it should. Built with compliance (HIPAA) in mind from day one.

## Who I am
I'm Lucas — lawyer + AI master's student. I want to LEARN while building:
- After each task, explain what you did and why, in plain language.
- Prefer simple, readable code over clever code.
- Ask before adding a new dependency.

## Stack
- Python 3.12, FastAPI, SQLite (via SQLAlchemy)
- Claude API for the conversational agent (tool use)
- pytest for tests
- Simple HTML/JS chat page for the demo

## Hard rules
- SYNTHETIC DATA ONLY. Never use real patient data. Fake patients live in data/seed.py.
- Treat names, phone numbers, DOB, and appointment reasons as PHI:
never print them in logs; mask them in the audit log.
- The agent must NEVER give medical or dental advice or diagnoses. For symptoms,
pain, or emergencies, it escalates to staff (and tells emergencies to call 911).
- Every agent action (booking, cancel, escalation) is written to an audit log
(who, what, when — with PHI masked).
- Secrets go in .env only (never committed).

## MVP scope (in order)
1. Data model: clinic, providers, business hours, patients, appointments
2. Scheduling logic: find open slots, book, reschedule, cancel (with tests)
3. Agent: Claude with tools -> find_slots, book, reschedule, cancel, escalate_to_human
4. Chat page to demo the agent
5. Reminder job (simulated SMS/email: just log it)
6. Audit log + simple staff view of escalations

## Out of scope (for now)
Real SMS/email, insurance verification, EHR integrations, payments.
