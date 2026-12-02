"""Database setup: the engine (connection), the session factory, and the Base class.

- engine:        knows how to talk to the database file.
- SessionLocal:  creates "sessions" — a unit of work where you add/change rows
                 and then commit them together.
- Base:          every table class in models.py inherits from this.
"""

import os

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

# Read settings (DATABASE_URL, ANTHROPIC_API_KEY) from the .env file, if present.
# Values already set in the environment win over .env.
load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///clinicflow.db")


class Base(DeclarativeBase):
    pass


def make_engine(url: str = DATABASE_URL, **engine_options) -> Engine:
    # echo=False on purpose: echo=True would print every SQL statement WITH its
    # values to the log — including patient names and phone numbers (PHI).
    engine = create_engine(url, echo=False, **engine_options)

    if url.startswith("sqlite"):
        # SQLite ignores foreign keys unless you switch them on for every
        # connection. Without this, an appointment could point to a patient
        # that doesn't exist.
        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


engine = make_engine()
SessionLocal = sessionmaker(bind=engine)


def init_db(target_engine: Engine = engine) -> None:
    """Create all tables that don't exist yet."""
    from clinicflow import models  # noqa: F401  (importing registers the tables on Base)

    Base.metadata.create_all(target_engine)
