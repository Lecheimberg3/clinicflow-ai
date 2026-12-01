"""Chat with the agent in the terminal. Uses the real Claude API (costs money).

    python -m data.seed            # once, to create the demo database
    python -m clinicflow.agent.cli

Synthetic data only. Try e.g. "Hi, I'm Test Alvarez, born 1985-03-14 —
what appointments do I have?"
"""

from sqlalchemy import select

from clinicflow.agent import FrontDeskAgent
from clinicflow.db import SessionLocal, init_db
from clinicflow.models import Clinic


def main() -> None:
    init_db()
    with SessionLocal() as session:
        clinic = session.scalars(select(Clinic)).first()
        if clinic is None:
            print("No clinic found. Run `python -m data.seed` first.")
            return

        agent = FrontDeskAgent(session, clinic.id)
        print(f"{clinic.name} — demo chat (synthetic data). Ctrl+C or empty line to quit.\n")
        while True:
            try:
                text = input("You: ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not text:
                break
            print(f"\nAssistant: {agent.reply(text)}\n")


if __name__ == "__main__":
    main()
