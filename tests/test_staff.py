"""Tests for the staff view: accounts, sign-in, escalations, audit log.

The tests use a seeded in-memory database (see conftest.py), a staff account
created here, and escalations added directly to the database.
"""

import logging
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from clinicflow.main import create_app
from clinicflow.models import (
    AuditLog,
    Clinic,
    Escalation,
    EscalationCategory,
    EscalationStatus,
    Patient,
    StaffUser,
)
from clinicflow.staff import (
    LoginLimiter,
    StaffError,
    StaffSessionStore,
    create_staff_user,
    hash_password,
    verify_password,
)

PASSWORD = "correct horse battery"  # 21 characters
SUMMARY = "Throbbing pain in lower left molar since yesterday"
CONTACT = ("Walk In Person", "555-0177")


def no_agent(session, clinic_id):
    return None  # the staff view never talks to the AI agent


def make_client(session_factory, **options) -> TestClient:
    return TestClient(create_app(session_factory=session_factory, agent_factory=no_agent, **options))


def add_staff(factory, username="frontdesk", password=PASSWORD, clinic_id=1) -> int:
    with factory() as s:
        return create_staff_user(
            s, clinic_id=clinic_id, username=username, display_name="Front Desk",
            password=password,
        ).id


def add_escalation(factory, category="medical_question", clinic_id=1, patient_id=None,
                   contact=CONTACT, created_at=None, status="open") -> int:
    with factory() as s:
        e = Escalation(
            clinic_id=clinic_id,
            patient_id=patient_id,
            contact_name=contact[0] if contact else None,
            callback_phone=contact[1] if contact else None,
            category=EscalationCategory(category),
            summary=SUMMARY,
            status=EscalationStatus(status),
            created_at=created_at or datetime(2026, 12, 2, 15, 0),
        )
        s.add(e)
        s.commit()
        return e.id


def login(client, username="frontdesk", password=PASSWORD):
    return client.post("/api/staff/login", json={"username": username, "password": password})


def audit_actions(factory) -> list[str]:
    with factory() as s:
        return [a.action for a in s.query(AuditLog).order_by(AuditLog.id)]


@pytest.fixture
def client(session_factory):
    add_staff(session_factory)
    return make_client(session_factory)


@pytest.fixture
def signed_in(client):
    assert login(client).status_code == 200
    return client


# --- Passwords ----------------------------------------------------------------


def test_password_hash_round_trip():
    stored = hash_password(PASSWORD)
    assert verify_password(PASSWORD, stored)
    assert not verify_password("wrong password!!", stored)
    assert PASSWORD not in stored


def test_same_password_gets_different_salt():
    assert hash_password(PASSWORD) != hash_password(PASSWORD)


def test_malformed_hash_never_verifies():
    assert not verify_password(PASSWORD, "not-a-hash")
    assert not verify_password(PASSWORD, "md5$1$2$3$aa$bb")


def test_short_password_and_duplicate_username_rejected(session_factory):
    with pytest.raises(StaffError, match="at least 12"):
        add_staff(session_factory, password="short")
    add_staff(session_factory)
    with pytest.raises(StaffError, match="taken"):
        add_staff(session_factory, username="FrontDesk")  # usernames are case-insensitive


def test_staff_repr_has_no_username_or_hash(session_factory):
    add_staff(session_factory)
    with session_factory() as s:
        user = s.query(StaffUser).one()
        assert "frontdesk" not in repr(user) and "scrypt" not in repr(user)


# --- Signing in -----------------------------------------------------------------


def test_login_sets_secure_cookie_and_audits(client, session_factory):
    response = login(client)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/staff/me").json()["display_name"] == "Front Desk"
    assert "staff.login" in audit_actions(session_factory)


def test_secure_flag_can_be_switched_on_for_https(session_factory):
    add_staff(session_factory)
    client = make_client(session_factory, secure_cookies=True)
    assert "secure" in login(client).headers["set-cookie"].lower()


def test_failure_message_is_identical_for_unknown_user(client, session_factory):
    wrong_password = login(client, password="not the password")
    unknown_user = login(client, username="nobody")
    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json() == unknown_user.json()

    with session_factory() as s:
        failures = s.query(AuditLog).filter_by(action="staff.login_failed").all()
    assert [f.details for f in failures] == ["reason=wrong_password", "reason=unknown_user"]
    assert failures[1].entity_id is None  # the typed username is not recorded
    assert all("nobody" not in (f.details or "") for f in failures)


def test_lockout_after_five_failures_then_expires(client):
    for _ in range(5):
        assert login(client, password="not the password").status_code == 401
    assert login(client).status_code == 401  # right password, but locked

    limiter = client.app.state.login_limiter
    limiter.clock = lambda: time.monotonic() + 16 * 60  # 16 minutes later
    assert login(client).status_code == 200


def test_success_resets_failure_count():
    limiter = LoginLimiter(max_failures=3)
    limiter.failed("a")
    limiter.failed("a")
    limiter.succeeded("a")
    limiter.failed("a")
    assert not limiter.is_locked("a")


def test_inactive_user_cannot_sign_in(client, session_factory):
    with session_factory() as s:
        s.query(StaffUser).one().is_active = False
        s.commit()
    assert login(client).status_code == 401


def test_deactivated_user_is_signed_out_immediately(signed_in, session_factory):
    with session_factory() as s:
        s.query(StaffUser).one().is_active = False
        s.commit()
    assert signed_in.get("/api/staff/me").status_code == 401


def test_login_must_be_json(client):
    response = client.post(
        "/api/staff/login", data={"username": "frontdesk", "password": PASSWORD}
    )
    assert response.status_code == 415  # a plain HTML form post is refused
    assert client.get("/api/staff/me").status_code == 401


# --- Sessions -------------------------------------------------------------------


STAFF_ROUTES = [
    ("GET", "/api/staff/me"),
    ("GET", "/api/staff/escalations"),
    ("GET", "/api/staff/escalations/1"),
    ("POST", "/api/staff/escalations/1/resolve"),
    ("GET", "/api/staff/audit"),
]


@pytest.mark.parametrize("method, path", STAFF_ROUTES)
def test_every_staff_route_needs_sign_in(client, session_factory, method, path):
    add_escalation(session_factory)
    response = client.request(method, path, json={} if method == "POST" else None)
    assert response.status_code == 401


def test_logout_ends_session(signed_in, session_factory):
    assert signed_in.post("/api/staff/logout", json={}).status_code == 200
    assert signed_in.get("/api/staff/me").status_code == 401
    assert "staff.logout" in audit_actions(session_factory)


def test_stolen_cookie_is_useless_after_logout(signed_in):
    token = signed_in.cookies.get("staff_session")
    signed_in.post("/api/staff/logout", json={})
    signed_in.cookies.set("staff_session", token)
    assert signed_in.get("/api/staff/me").status_code == 401


def test_idle_session_expires(session_factory):
    add_staff(session_factory)
    client = make_client(session_factory, staff_idle_timeout=0.05)
    login(client)
    time.sleep(0.1)
    assert client.get("/api/staff/me").status_code == 401


def test_session_has_maximum_age_even_if_active():
    now = [0.0]
    store = StaffSessionStore(idle_timeout=600, max_age=3600, clock=lambda: now[0])
    token = store.create(staff_id=1, clinic_id=1)
    for minute in range(5, 60, 5):  # used every 5 minutes for an hour
        now[0] = minute * 60
        assert store.get(token) is not None
    now[0] = 3601
    assert store.get(token) is None


# --- Escalations ------------------------------------------------------------------


def test_list_has_no_phi_and_puts_emergencies_first(signed_in, session_factory):
    old = add_escalation(session_factory, created_at=datetime(2026, 12, 2, 9, 0))
    emergency = add_escalation(session_factory, category="emergency",
                               created_at=datetime(2026, 12, 2, 16, 0))
    newer = add_escalation(session_factory, created_at=datetime(2026, 12, 2, 12, 0))

    response = signed_in.get("/api/staff/escalations")
    assert [e["id"] for e in response.json()] == [emergency, old, newer]
    for phi in (SUMMARY, *CONTACT):
        assert phi not in response.text


def test_list_times_are_shown_in_clinic_time(signed_in, session_factory):
    add_escalation(session_factory, created_at=datetime(2026, 12, 2, 15, 0))  # UTC
    [row] = signed_in.get("/api/staff/escalations").json()
    assert row["created_at"] == "2026-12-02 10:00"  # New York is UTC-5 in December


def test_list_filters_by_status(signed_in, session_factory):
    open_id = add_escalation(session_factory)
    done_id = add_escalation(session_factory, status="resolved")
    ids = lambda status: [e["id"] for e in signed_in.get(f"/api/staff/escalations?status={status}").json()]
    assert ids("open") == [open_id]
    assert ids("resolved") == [done_id]
    assert ids("all") == [open_id, done_id]
    assert signed_in.get("/api/staff/escalations?status=bogus").status_code == 422


def test_detail_shows_phi_and_is_audited(signed_in, session_factory):
    esc_id = add_escalation(session_factory)
    data = signed_in.get(f"/api/staff/escalations/{esc_id}").json()
    assert (data["name"], data["callback_phone"], data["summary"]) == (*CONTACT, SUMMARY)

    with session_factory() as s:
        view = s.query(AuditLog).filter_by(action="escalation.view").one()
        staff_id = s.query(StaffUser).one().id
    assert (view.actor, view.entity_id) == (f"staff:{staff_id}", esc_id)


def test_detail_for_verified_patient_uses_patient_record(signed_in, session_factory):
    esc_id = add_escalation(session_factory, patient_id=1, contact=None)
    data = signed_in.get(f"/api/staff/escalations/{esc_id}").json()
    with session_factory() as s:
        patient = s.get(Patient, 1)
        assert data["name"] == f"{patient.first_name} {patient.last_name}"
        assert data["callback_phone"] == patient.phone
    assert data["verified_patient"] is True


def test_resolve_records_who_and_keeps_note_out_of_audit(signed_in, session_factory):
    esc_id = add_escalation(session_factory)
    note = "Called back Walk In Person, booked exam"
    response = signed_in.post(f"/api/staff/escalations/{esc_id}/resolve", json={"note": note})
    assert response.json() == {"id": esc_id, "status": "resolved"}

    data = signed_in.get(f"/api/staff/escalations/{esc_id}").json()
    assert (data["status"], data["resolved_by"], data["resolution_note"]) == (
        "resolved", "Front Desk", note,
    )
    assert data["resolved_at"]

    with session_factory() as s:
        entry = s.query(AuditLog).filter_by(action="escalation.resolve").one()
    assert entry.details == "note=yes"
    assert note not in entry.details


def test_cannot_resolve_twice(signed_in, session_factory):
    esc_id = add_escalation(session_factory)
    signed_in.post(f"/api/staff/escalations/{esc_id}/resolve", json={})
    assert signed_in.post(f"/api/staff/escalations/{esc_id}/resolve", json={}).status_code == 409


def test_resolve_must_be_json(signed_in, session_factory):
    esc_id = add_escalation(session_factory)
    response = signed_in.post(f"/api/staff/escalations/{esc_id}/resolve", data={"note": "x"})
    assert response.status_code == 415
    with session_factory() as s:
        assert s.get(Escalation, esc_id).status == EscalationStatus.OPEN


def test_other_clinics_escalations_are_invisible(signed_in, session_factory):
    with session_factory() as s:
        other = Clinic(name="Other Clinic (DEMO)", phone="555-0200", timezone="America/Chicago")
        s.add(other)
        s.commit()
        other_id = other.id
    theirs = add_escalation(session_factory, clinic_id=other_id)

    assert signed_in.get("/api/staff/escalations?status=all").json() == []
    assert signed_in.get(f"/api/staff/escalations/{theirs}").status_code == 404
    assert signed_in.post(f"/api/staff/escalations/{theirs}/resolve", json={}).status_code == 404


def test_unknown_escalation_is_404(signed_in):
    assert signed_in.get("/api/staff/escalations/999").status_code == 404


# --- Audit log --------------------------------------------------------------------


def test_audit_log_newest_first_and_opening_it_is_audited(signed_in):
    data = signed_in.get("/api/staff/audit").json()
    actions = [e["action"] for e in data["entries"]]
    assert actions[0] == "audit.view"
    assert actions[-1] == "staff.create"
    assert "staff.login" in data["actions"]


def test_audit_log_pages_and_filters(signed_in, session_factory):
    for _ in range(60):
        add_escalation(session_factory)
        with session_factory() as s:
            s.add(AuditLog(actor="agent", action="escalation.create"))
            s.commit()

    first = signed_in.get("/api/staff/audit").json()
    assert len(first["entries"]) == 50
    second = signed_in.get(f"/api/staff/audit?before_id={first['next_before_id']}").json()
    assert all(e["id"] < first["next_before_id"] for e in second["entries"])
    assert second["next_before_id"] is None

    only = signed_in.get("/api/staff/audit?action=escalation.create").json()["entries"]
    assert {e["action"] for e in only} == {"escalation.create"}


def test_paging_does_not_add_more_audit_views(signed_in, session_factory):
    first = signed_in.get("/api/staff/audit").json()
    signed_in.get(f"/api/staff/audit?before_id={first['entries'][0]['id']}")
    assert audit_actions(session_factory).count("audit.view") == 1


# --- PHI and page safety ------------------------------------------------------------


def test_no_phi_or_password_in_logs(client, session_factory, caplog):
    esc_id = add_escalation(session_factory)
    with caplog.at_level(logging.DEBUG):
        login(client, password="wrong password!!")
        login(client)
        client.get(f"/api/staff/escalations/{esc_id}")
        client.post(f"/api/staff/escalations/{esc_id}/resolve", json={"note": "called back"})
    for secret in (PASSWORD, "wrong password!!", SUMMARY, *CONTACT, "called back"):
        assert secret not in caplog.text


def test_staff_page_is_served_and_uses_text_only(client):
    page = client.get("/staff")
    assert page.status_code == 200 and "Sign in" in page.text
    js = client.get("/static/staff.js").text
    assert "textContent" in js
    assert ".innerHTML" not in js and "insertAdjacentHTML" not in js
