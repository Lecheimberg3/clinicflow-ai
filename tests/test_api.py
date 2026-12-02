"""Tests for the web API behind the chat page.

The agent is replaced by a tiny fake, so these tests check only the web layer:
conversations, validation, expiry, limits, and security headers. (The agent
itself is tested in test_agent.py.)
"""

import time
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from clinicflow.db import init_db, make_engine
from clinicflow.main import MAX_MESSAGE_CHARS, create_app
from data.seed import seed


class EchoAgent:
    """Fake agent: replies with what it heard, and remembers its conversation."""

    instances = []

    def __init__(self, session, clinic_id):
        self.heard = []
        EchoAgent.instances.append(self)

    def reply(self, patient_text):
        self.heard.append(patient_text)
        return f"echo: {patient_text}"


@pytest.fixture
def session_factory():
    # One shared in-memory database, usable from the server's worker threads.
    engine = make_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    init_db(engine)
    factory = sessionmaker(bind=engine)
    with factory() as s:
        seed(s, today=date(2026, 12, 1))
    yield factory
    engine.dispose()


def make_client(session_factory, **options) -> TestClient:
    EchoAgent.instances.clear()
    app = create_app(session_factory=session_factory, agent_factory=EchoAgent, **options)
    return TestClient(app)


@pytest.fixture
def client(session_factory):
    return make_client(session_factory)


def start(client) -> str:
    response = client.post("/api/conversations")
    assert response.status_code == 200
    return response.json()["conversation_id"]


# --- Page ------------------------------------------------------------------


def test_chat_page_is_served_with_security_headers(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Call 911" in response.text
    assert "synthetic data only" in response.text
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_static_files_are_served(client):
    assert client.get("/static/chat.js").status_code == 200
    assert client.get("/static/chat.css").status_code == 200


def test_page_inserts_messages_as_text_not_html(client):
    js = client.get("/static/chat.js").text
    assert "textContent" in js
    assert ".innerHTML" not in js and "insertAdjacentHTML" not in js


def test_no_api_docs_exposed(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


# --- Conversations ------------------------------------------------------------


def test_start_conversation(client):
    data = client.post("/api/conversations").json()
    assert data["clinic_name"] == "Bright Smile Dental (DEMO)"
    assert data["clinic_phone"] == "555-0100"
    assert "911" in data["greeting"]
    assert len(data["conversation_id"]) >= 32  # long random secret


def test_send_message_and_get_reply(client):
    cid = start(client)
    response = client.post(f"/api/conversations/{cid}/messages", json={"text": "  Hello  "})
    assert response.status_code == 200
    assert response.json() == {"reply": "echo: Hello"}
    assert response.headers["Cache-Control"] == "no-store"


def test_each_conversation_has_its_own_agent(client):
    a, b = start(client), start(client)
    assert a != b
    client.post(f"/api/conversations/{a}/messages", json={"text": "one"})
    client.post(f"/api/conversations/{b}/messages", json={"text": "two"})
    assert [agent.heard for agent in EchoAgent.instances] == [["one"], ["two"]]


def test_unknown_conversation_is_404(client):
    response = client.post("/api/conversations/not-a-real-id/messages", json={"text": "hi"})
    assert response.status_code == 404


@pytest.mark.parametrize("body", [{"text": ""}, {"text": "x" * (MAX_MESSAGE_CHARS + 1)}, {}])
def test_invalid_messages_are_rejected(client, body):
    cid = start(client)
    assert client.post(f"/api/conversations/{cid}/messages", json=body).status_code == 422
    assert EchoAgent.instances[0].heard == []


def test_idle_conversations_expire(session_factory):
    client = make_client(session_factory, idle_timeout=0.05)
    cid = start(client)
    time.sleep(0.1)
    response = client.post(f"/api/conversations/{cid}/messages", json={"text": "hi"})
    assert response.status_code == 404


def test_number_of_conversations_is_capped(session_factory):
    client = make_client(session_factory, max_conversations=2)
    start(client)
    start(client)
    assert client.post("/api/conversations").status_code == 503


def test_one_message_at_a_time_per_conversation(client):
    cid = start(client)
    # Simulate a reply still in progress by holding the conversation's lock.
    conversation = client.app.state.conversations.get(cid)
    conversation.lock.acquire()
    try:
        response = client.post(f"/api/conversations/{cid}/messages", json={"text": "again"})
        assert response.status_code == 409
    finally:
        conversation.lock.release()


def test_no_clinic_gives_clear_error():
    engine = make_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    init_db(engine)  # empty database: no seed
    client = TestClient(create_app(sessionmaker(bind=engine), agent_factory=EchoAgent))
    response = client.post("/api/conversations")
    assert response.status_code == 503
    assert "data.seed" in response.json()["detail"]
