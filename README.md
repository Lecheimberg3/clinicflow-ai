# ClinicFlow AI

AI front desk for small dental & medical clinics. **Synthetic data only.**

## Setup

Requires Python 3.12+.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## Create a demo database

```bash
python -m data.seed      # wipes and recreates clinicflow.db with fake data
```

## Chat page (browser)

Needs `ANTHROPIC_API_KEY` in `.env`. Every message calls the real Claude API (costs money).

```bash
uvicorn clinicflow.main:create_app --factory --host 127.0.0.1 --port 8000
```

Then open http://127.0.0.1:8000 in your browser. Stop the server with Ctrl+C.

## Staff view (escalations + audit log)

Create your own staff account (asks for a password, minimum 12 characters, hidden as you type):

```bash
python -m clinicflow.staff add-user frontdesk --name "Front Desk"
```

Start the server (see above) and open http://127.0.0.1:8000/staff. Escalations
the agent created appear there, emergencies first. Opening one shows who to
call back and is recorded in the audit log. Design: [docs/step-6-staff-view.md](docs/step-6-staff-view.md).

Reseeding the database (`python -m data.seed`) deletes staff accounts too, so add yours again afterwards.

## Live agent test (real API, ~$0.15 a run)

```bash
python scripts/live_test.py        # 5 scenarios with PASS/FAIL checks
```

## Chat with the agent (terminal)

Needs `ANTHROPIC_API_KEY` in `.env`. Calls the real Claude API (costs money).

```bash
python -m clinicflow.agent.cli
```

Try: "Hi, I'm Test Alvarez, born 1985-03-14. What appointments do I have?"

## Appointment reminders (simulated)

Sends one reminder per booked appointment in the next 24 hours, to patients who
opted in, between 08:00 and 20:00 clinic time. Nothing is really sent: messages
go to an in-memory outbox and the log shows only masked details. Safe to run
repeatedly; no one is reminded twice. Design: [docs/step-5-reminders.md](docs/step-5-reminders.md).

```bash
python -m clinicflow.reminders
```

## Run tests

```bash
pytest
```
