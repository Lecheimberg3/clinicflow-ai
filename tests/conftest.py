"""Shared test setup: every test gets a brand-new in-memory database."""

from datetime import date

import pytest
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from clinicflow.db import init_db, make_engine
from data.seed import seed


@pytest.fixture
def session():
    engine = make_engine("sqlite://")  # "sqlite://" = in memory, gone after the test
    init_db(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def session_factory():
    """For web tests: one shared, seeded in-memory database, usable from the
    server's worker threads."""
    engine = make_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    init_db(engine)
    factory = sessionmaker(bind=engine)
    with factory() as s:
        seed(s, today=date(2026, 12, 1))
    yield factory
    engine.dispose()
