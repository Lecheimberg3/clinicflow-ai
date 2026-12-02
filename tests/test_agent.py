"""Tests for the agent and its tools.

No real Claude calls: FakeClient replays scripted responses, so these tests are
free, fast, and need no API key. They check OUR code — tool plumbing, safety
rules, and the loop — not Claude's judgment.

Time is frozen at Tue 1 Dec 2026, 10:00 (same seed data as test_scheduling.py).
"""

import json
from datetime import date, datetime
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from clinicflow.agent.agent import MAX_TOOL_ROUNDS, MODEL, FrontDeskAgent
from clinicflow.agent.tools import (
    MAX_SLOTS_RETURNED,
    MAX_VERIFY_ATTEMPTS,
    TOOL_DEFINITIONS,
    ConversationState,
    ToolExecutor,
)
from clinicflow.models import (
    Appointment,
    AppointmentStatus,
    AppointmentType,
    AuditLog,
    Clinic,
    Escalation,
    Patient,
    Provider,
)
from data.seed import seed

NOW = datetime(2026, 12, 1, 10, 0)

# Seeded patient 1 (synthetic): Test Alvarez, born 1985-03-14.
# Has an Exam with Dr. Rivera on Mon 7 Dec 09:00.
P1 = {"first_name": "Test", "last_name": "Alvarez", "date_of_birth": "1985-03-14"}
# Seeded patient 2: Sample Brooks, born 1992-07-02. Filling with Dr. Okafor Thu 3 Dec.
P2 = {"first_name": "Sample", "last_name": "Brooks", "date_of_birth": "1992-07-02"}


# --- Fixtures & helpers -----------------------------------------------------


@pytest.fixture
def db(session):
    seed(session, today=date(2026, 12, 1))
    return session


@pytest.fixture
def clinic(db) -> Clinic:
    return db.query(Clinic).one()


@pytest.fixture
def tools(db, clinic) -> ToolExecutor:
    return ToolExecutor(db, ConversationState(clinic_id=clinic.id), now=NOW)


def run(tools: ToolExecutor, name: str, **tool_input) -> tuple[dict, bool]:
    content, is_error = tools.run(name, tool_input)
    return json.loads(content), is_error


def type_id(db, name) -> int:
    return db.query(AppointmentType).filter_by(name=name).one().id


def provider_id(db, name) -> int:
    return db.query(Provider).filter_by(name=name).one().id


def appointment_of(db, first_name) -> Appointment:
    patient = db.query(Patient).filter_by(first_name=first_name).one()
    return db.query(Appointment).filter_by(patient_id=patient.id).one()


# Fake Claude ---------------------------------------------------------------


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool_call(name, tool_input, call_id="toolu_1"):
    return SimpleNamespace(type="tool_use", id=call_id, name=name, input=tool_input)


def response(*blocks, stop_reason="end_turn"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason)


class FakeClient:
    """Stands in for anthropic.Anthropic(). Returns scripted responses in order."""

    def __init__(self, *responses, error=None):
        self._responses = list(responses)
        self._error = error
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        # Snapshot the messages list as it was at call time.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        if self._error:
            raise self._error
        return self._responses.pop(0)


def make_agent(db, clinic, *responses, error=None):
    client = FakeClient(*responses, error=error)
    return FrontDeskAgent(db, clinic.id, client=client, now=NOW), client


# --- Tool definitions -------------------------------------------------------


def test_tool_definitions_are_strict_and_closed():
    for tool in TOOL_DEFINITIONS:
        schema = tool["input_schema"]
        assert tool["strict"] is True
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])  # strict mode rule


def test_no_tool_accepts_a_patient_id():
    for tool in TOOL_DEFINITIONS:
        assert "patient_id" not in tool["input_schema"]["properties"]


# --- General info tools -----------------------------------------------------


def test_staff_only_types_are_hidden_from_agent(tools):
    result, is_error = run(tools, "list_appointment_types")
    assert not is_error
    assert {t["name"] for t in result["appointment_types"]} == {"Cleaning", "Exam", "Filling"}


def test_find_slots_for_staff_only_type_is_refused(db, tools):
    result, is_error = run(tools, "find_slots", appointment_type_id=type_id(db, "Emergency"),
                           start_date="2026-12-02", end_date="2026-12-02", provider_id=None)
    assert is_error


def test_find_slots_is_capped_and_labelled(db, tools):
    result, is_error = run(tools, "find_slots", appointment_type_id=type_id(db, "Exam"),
                           start_date="2026-12-02", end_date="2026-12-04", provider_id=None)
    assert not is_error
    assert len(result["slots"]) == MAX_SLOTS_RETURNED
    assert result["more_available"] is True
    first = result["slots"][0]
    assert first["weekday"] == "Wednesday"
    assert first["start_at"] == "2026-12-02T08:00"


def test_bad_date_input_returns_error_not_crash(db, tools):
    result, is_error = run(tools, "find_slots", appointment_type_id=type_id(db, "Exam"),
                           start_date="next tuesday", end_date="2026-12-04", provider_id=None)
    assert is_error
    assert "YYYY-MM-DD" in result["error"]


def test_unknown_tool_and_bad_arguments(tools):
    assert run(tools, "delete_everything")[1] is True
    assert run(tools, "list_providers", surprise=1)[1] is True


# --- Identity verification --------------------------------------------------


def test_personal_tools_require_verification(db, tools):
    for name, args in [
        ("list_my_appointments", {}),
        ("book_appointment", {"appointment_type_id": type_id(db, "Exam"),
                              "provider_id": provider_id(db, "Dr. Ana Rivera"),
                              "start_at": "2026-12-02T09:00", "reason": None}),
        ("cancel_appointment", {"appointment_id": 1}),
    ]:
        result, is_error = run(tools, name, **args)
        assert is_error and "verify_patient" in result["error"]


def test_verification_is_case_insensitive(tools):
    result, _ = run(tools, "verify_patient", first_name=" test ", last_name="ALVAREZ",
                    date_of_birth="1985-03-14")
    assert result == {"verified": True, "first_name": "Test"}


def test_failed_verification_reveals_nothing(tools):
    wrong_dob, _ = run(tools, "verify_patient", **{**P1, "date_of_birth": "1985-03-15"})
    nobody, _ = run(tools, "verify_patient", first_name="No", last_name="Body",
                    date_of_birth="1990-01-01")
    assert wrong_dob == nobody == {"verified": False, "message": "Could not verify these details."}


def test_verification_locks_after_too_many_failures(tools):
    for _ in range(MAX_VERIFY_ATTEMPTS):
        run(tools, "verify_patient", **{**P1, "date_of_birth": "2000-01-01"})
    result, is_error = run(tools, "verify_patient", **P1)  # correct details, too late
    assert is_error and "locked" in result["error"]
    assert tools.state.verified_patient_id is None


def test_cannot_switch_to_another_patient(tools):
    run(tools, "verify_patient", **P1)
    result, is_error = run(tools, "verify_patient", **P2)
    assert is_error
    assert tools.state.verified_patient_id is not None


def test_verification_attempts_are_audited_without_phi(db, tools):
    run(tools, "verify_patient", **{**P1, "date_of_birth": "2000-01-01"})
    run(tools, "verify_patient", **P1)
    actions = [e.action for e in db.query(AuditLog).order_by(AuditLog.id)]
    assert actions == ["patient.verify_failed", "patient.verify"]
    for entry in db.query(AuditLog):
        assert "Alvarez" not in (entry.details or "")


# --- Personal tools ---------------------------------------------------------


def test_list_my_appointments_shows_only_own(db, tools):
    run(tools, "verify_patient", **P1)
    result, _ = run(tools, "list_my_appointments")
    assert [a["appointment_id"] for a in result["appointments"]] == [appointment_of(db, "Test").id]
    assert result["appointments"][0]["weekday"] == "Monday"


def test_book_via_tool(db, tools):
    run(tools, "verify_patient", **P1)
    result, is_error = run(tools, "book_appointment",
                           appointment_type_id=type_id(db, "Cleaning"),
                           provider_id=provider_id(db, "Kim Lee"),
                           start_at="2026-12-02T08:00", reason="routine cleaning")
    assert not is_error
    assert result["appointment"]["end_at"] == "2026-12-02T09:00"
    assert db.query(AuditLog).filter_by(action="appointment.book").one().actor == "agent"


def test_agent_cannot_book_staff_only_type_via_tool(db, tools):
    run(tools, "verify_patient", **P1)
    result, is_error = run(tools, "book_appointment",
                           appointment_type_id=type_id(db, "Emergency"),
                           provider_id=provider_id(db, "Dr. Ana Rivera"),
                           start_at="2026-12-02T09:00", reason=None)
    assert is_error and "staff" in result["error"]


def test_cannot_cancel_someone_elses_appointment(db, tools):
    run(tools, "verify_patient", **P1)
    other = appointment_of(db, "Sample")
    result, is_error = run(tools, "cancel_appointment", appointment_id=other.id)
    assert is_error and "not found" in result["error"]
    assert other.status == AppointmentStatus.BOOKED


def test_cancel_and_reschedule_own_appointment(db, tools):
    run(tools, "verify_patient", **P1)
    appt = appointment_of(db, "Test")

    result, is_error = run(tools, "reschedule_appointment", appointment_id=appt.id,
                           new_start_at="2026-12-07T14:00", new_provider_id=None)
    assert not is_error and result["appointment"]["start_at"] == "2026-12-07T14:00"

    result, is_error = run(tools, "cancel_appointment", appointment_id=appt.id)
    assert not is_error and result["appointment"]["status"] == "cancelled"


def test_scheduling_errors_reach_claude_as_tool_errors(db, tools):
    run(tools, "verify_patient", **P1)
    result, is_error = run(tools, "book_appointment",
                           appointment_type_id=type_id(db, "Exam"),
                           provider_id=provider_id(db, "Dr. Ana Rivera"),
                           start_at="2026-12-01T09:00", reason=None)  # in the past
    assert is_error and "past" in result["error"]


# --- Escalation -------------------------------------------------------------


def test_escalation_is_stored_and_audited_without_summary(db, tools):
    run(tools, "verify_patient", **P1)
    result, is_error = run(tools, "escalate_to_human", category="medical_question",
                           summary="Patient reports tooth pain, lower left.",
                           contact_name=None, callback_phone=None)  # verified: on file
    assert not is_error

    escalation = db.get(Escalation, result["escalation_id"])
    assert escalation.patient_id == tools.state.verified_patient_id
    assert escalation.status == "open"

    entry = db.query(AuditLog).filter_by(action="escalation.create").one()
    assert entry.details == "category=medical_question"  # no symptom text


def test_escalation_works_without_verification(db, tools):
    result, is_error = run(tools, "escalate_to_human", category="new_patient",
                           summary="Wants to register as a new patient.",
                           contact_name="New Person", callback_phone="555-0150")
    assert not is_error
    escalation = db.get(Escalation, result["escalation_id"])
    assert escalation.patient_id is None
    assert (escalation.contact_name, escalation.callback_phone) == ("New Person", "555-0150")


@pytest.mark.parametrize("name, phone", [(None, None), ("Pat", None), (None, "555-0150"),
                                         ("Pat", "n/a"), ("  ", "555-0150")])
def test_unverified_escalation_needs_name_and_phone(db, tools, name, phone):
    result, is_error = run(tools, "escalate_to_human", category="medical_question",
                           summary="Tooth pain.", contact_name=name, callback_phone=phone)
    assert is_error and "callback phone" in result["error"]
    assert db.query(Escalation).count() == 0


def test_emergency_escalation_never_waits_for_contact_details(db, tools):
    result, is_error = run(tools, "escalate_to_human", category="emergency",
                           summary="Swelling towards eye, trouble swallowing.",
                           contact_name=None, callback_phone=None)
    assert not is_error
    assert tools.state.emergency_this_turn is True


# --- The agent loop ---------------------------------------------------------


def test_simple_reply_and_request_settings(db, clinic):
    agent, client = make_agent(db, clinic, response(text("Hello! How can I help?")))
    assert agent.reply("Hi") == "Hello! How can I help?"

    call = client.calls[0]
    assert call["model"] == MODEL == "claude-opus-5-5"
    assert call["output_config"] == {"effort": "medium"}
    assert call["fallbacks"] == "default"
    assert call["tools"] == TOOL_DEFINITIONS
    assert "tool_choice" not in call  # forced tool choice is not allowed on this model


def test_system_prompt_has_date_and_safety_rules(db, clinic):
    agent, _ = make_agent(db, clinic)
    assert "Tuesday, 01 December 2026, 10:00" in agent.system
    assert "911" in agent.system
    assert "Never give medical or dental advice" in agent.system


def test_tool_call_is_run_and_result_sent_back(db, clinic):
    agent, client = make_agent(
        db, clinic,
        response(text("Let me check."), tool_call("list_providers", {}), stop_reason="tool_use"),
        response(text("We have Dr. Rivera, Dr. Okafor and Kim Lee.")),
    )
    assert agent.reply("Who works there?") == "We have Dr. Rivera, Dr. Okafor and Kim Lee."

    second_call_messages = client.calls[1]["messages"]
    tool_results = second_call_messages[-1]["content"]
    assert tool_results[0]["tool_use_id"] == "toolu_1"
    assert tool_results[0]["is_error"] is False
    assert "Dr. Ben Okafor" in tool_results[0]["content"]


def test_parallel_tool_calls_return_in_one_message(db, clinic):
    agent, client = make_agent(
        db, clinic,
        response(tool_call("list_providers", {}, "a"),
                 tool_call("list_appointment_types", {}, "b"), stop_reason="tool_use"),
        response(text("Done.")),
    )
    agent.reply("Tell me about the clinic")
    results = client.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]


def test_history_keeps_claude_turns_unchanged(db, clinic):
    thinking = SimpleNamespace(type="thinking", thinking="", signature="sig")
    first = response(thinking, tool_call("list_providers", {}), stop_reason="tool_use")
    agent, client = make_agent(db, clinic, first, response(text("Ok.")))
    agent.reply("Hi")
    assert client.calls[1]["messages"][1] == {"role": "assistant", "content": first.content}


def test_refusal_returns_safe_message_and_runs_no_tools(db, clinic):
    agent, _ = make_agent(
        db, clinic,
        response(tool_call("cancel_appointment", {"appointment_id": 1}), stop_reason="refusal"),
    )
    answer = agent.reply("...")
    assert clinic.phone in answer and "911" in answer
    assert db.query(AuditLog).count() == 0


EMERGENCY_CALL = tool_call("escalate_to_human", {
    "category": "emergency", "summary": "Facial swelling, trouble swallowing.",
    "contact_name": None, "callback_phone": None})


def test_emergency_reply_is_forced_to_open_with_911(db, clinic):
    agent, _ = make_agent(
        db, clinic,
        response(EMERGENCY_CALL, stop_reason="tool_use"),
        response(text("I've told our staff. Please call 911 now.")),  # 911 not first
    )
    answer = agent.reply("My face is swelling and I can't swallow")
    assert answer.startswith("Please call 911 or go to the nearest emergency room now.")


def test_emergency_reply_already_opening_with_911_is_unchanged(db, clinic):
    agent, _ = make_agent(
        db, clinic,
        response(EMERGENCY_CALL, stop_reason="tool_use"),
        response(text("Call 911 right now. I've also told our staff.")),
    )
    assert agent.reply("...") == "Call 911 right now. I've also told our staff."


def test_911_backstop_only_applies_in_the_emergency_turn(db, clinic):
    agent, _ = make_agent(
        db, clinic,
        response(EMERGENCY_CALL, stop_reason="tool_use"),
        response(text("Call 911 now.")),
        response(text("You're welcome.")),
    )
    agent.reply("...")
    assert agent.reply("Thanks") == "You're welcome."


def test_cut_off_tool_call_is_never_run(db, clinic):
    agent, _ = make_agent(
        db, clinic,
        response(tool_call("escalate_to_human", {"category": "other"}), stop_reason="max_tokens"),
    )
    agent.reply("...")
    assert db.query(Escalation).count() == 0


def test_runaway_tool_loop_is_capped(db, clinic):
    loop = [response(tool_call("list_providers", {}), stop_reason="tool_use")
            for _ in range(MAX_TOOL_ROUNDS + 5)]
    agent, client = make_agent(db, clinic, *loop)
    answer = agent.reply("...")
    assert len(client.calls) == MAX_TOOL_ROUNDS
    assert clinic.phone in answer


def test_api_outage_gives_friendly_message(db, clinic):
    error = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com"))
    agent, _ = make_agent(db, clinic, error=error)
    answer = agent.reply("Hi")
    assert "temporarily unavailable" in answer and clinic.phone in answer


def test_full_booking_conversation(db, clinic):
    """Verify -> find slots -> book, across three patient messages."""
    cleaning, lee = type_id(db, "Cleaning"), provider_id(db, "Kim Lee")
    agent, client = make_agent(
        db, clinic,
        # Message 1: verify
        response(tool_call("verify_patient", P1, "v"), stop_reason="tool_use"),
        response(text("Thanks Test, you're verified. What would you like to book?")),
        # Message 2: find slots
        response(tool_call("find_slots", {"appointment_type_id": cleaning,
                                          "start_date": "2026-12-02", "end_date": "2026-12-02",
                                          "provider_id": lee}, "f"),
                 stop_reason="tool_use"),
        response(text("Kim Lee has Wednesday 2 Dec at 08:00. Shall I book it?")),
        # Message 3: book
        response(tool_call("book_appointment", {"appointment_type_id": cleaning,
                                                "provider_id": lee,
                                                "start_at": "2026-12-02T08:00",
                                                "reason": "cleaning"}, "b"),
                 stop_reason="tool_use"),
        response(text("Booked!")),
    )
    agent.reply("I'm Test Alvarez, born 14 March 1985")
    agent.reply("A cleaning with Kim Lee on Wednesday please")
    assert agent.reply("Yes") == "Booked!"

    booked = db.query(Appointment).filter_by(
        provider_id=lee, start_at=datetime(2026, 12, 2, 8, 0)
    ).one()
    assert booked.patient.first_name == "Test"
    assert booked.appointment_type_id == cleaning
    assert client.calls[-1]["messages"][-1]["content"][0]["is_error"] is False
