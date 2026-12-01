"""Shared test setup: every test gets a brand-new, empty in-memory database."""

import pytest
from sqlalchemy.orm import Session

from clinicflow.db import make_engine, init_db


@pytest.fixture
def session():
    engine = make_engine("sqlite://")  # "sqlite://" = in memory, gone after the test
    init_db(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()
