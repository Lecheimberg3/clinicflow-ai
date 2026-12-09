"""Web server for the demo chat page.

Run it (from the project root):
    uvicorn clinicflow.main:create_app --factory --host 127.0.0.1 --port 8000

Endpoints:
    GET  /                                   the chat page
    POST /api/conversations                  start a conversation
    POST /api/conversations/{id}/messages    send a patient message, get the reply
    GET  /staff                              the staff view (sign-in required)
    /api/staff/...                           staff API, see clinicflow/staff_api.py

Privacy & security choices:
- Conversation IDs are long random secrets. Whoever holds an ID holds that
  conversation, including a verified patient's access, so IDs must be unguessable.
- Conversations live in memory only, expire after 30 idle minutes, and are capped
  in number. Nothing about message content is logged.
- API responses are marked "no-store" so browsers and proxies don't cache PHI.
- The page may only load scripts and styles from this server (Content-Security-Policy),
  and replies are inserted as plain text, never as HTML.
- The server listens on 127.0.0.1 only: reachable from this Mac, not the network.
"""

import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from clinicflow.models import Clinic
from clinicflow.staff import (
    SESSION_IDLE_SECONDS,
    SESSION_MAX_SECONDS,
    LoginLimiter,
    StaffSessionStore,
)
from clinicflow.staff_api import build_staff_router

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
MAX_MESSAGE_CHARS = 2000
MAX_CONVERSATIONS = 100
IDLE_TIMEOUT_SECONDS = 30 * 60


class Agent(Protocol):
    def reply(self, patient_text: str) -> str: ...


AgentFactory = Callable[[Session, int], Agent]


def _real_agent(session: Session, clinic_id: int) -> Agent:
    from clinicflow.agent import FrontDeskAgent  # imported here: needs the API key

    return FrontDeskAgent(session, clinic_id)


# --- In-memory conversation store -------------------------------------------


@dataclass
class Conversation:
    agent: Agent
    session: Session
    lock: threading.Lock = field(default_factory=threading.Lock)  # one message at a time
    last_used: float = field(default_factory=time.monotonic)


class ConversationStore:
    def __init__(self, max_conversations: int, idle_timeout: float):
        self._conversations: dict[str, Conversation] = {}
        self._lock = threading.Lock()
        self.max_conversations = max_conversations
        self.idle_timeout = idle_timeout

    def add(self, conversation: Conversation) -> str | None:
        """Store it and return its new ID, or None if the server is full."""
        with self._lock:
            self._remove_expired()
            if len(self._conversations) >= self.max_conversations:
                return None
            conversation_id = secrets.token_urlsafe(24)  # 192 random bits
            self._conversations[conversation_id] = conversation
            return conversation_id

    def get(self, conversation_id: str) -> Conversation | None:
        with self._lock:
            self._remove_expired()
            return self._conversations.get(conversation_id)

    def _remove_expired(self) -> None:
        now = time.monotonic()
        for cid, conv in list(self._conversations.items()):
            if now - conv.last_used > self.idle_timeout and not conv.lock.locked():
                del self._conversations[cid]
                conv.session.close()


# --- API models ----------------------------------------------------------------


class NewConversationOut(BaseModel):
    conversation_id: str
    clinic_name: str
    clinic_phone: str
    greeting: str


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class MessageOut(BaseModel):
    reply: str


# --- The app ---------------------------------------------------------------------


def create_app(
    session_factory: Callable[[], Session] | None = None,
    agent_factory: AgentFactory = _real_agent,
    max_conversations: int = MAX_CONVERSATIONS,
    idle_timeout: float = IDLE_TIMEOUT_SECONDS,
    staff_idle_timeout: float = SESSION_IDLE_SECONDS,
    staff_max_age: float = SESSION_MAX_SECONDS,
    secure_cookies: bool = False,  # set True when served over HTTPS
) -> FastAPI:
    """Build the web app. Tests pass their own database and a fake agent."""
    if session_factory is None:
        from clinicflow.db import SessionLocal, init_db

        init_db()
        session_factory = SessionLocal

    store = ConversationStore(max_conversations, idle_timeout)
    # No auto-generated API docs pages: less to expose.
    app = FastAPI(title="ClinicFlow AI (demo)", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.conversations = store
    app.state.staff_sessions = StaffSessionStore(staff_idle_timeout, staff_max_age)
    app.state.login_limiter = LoginLimiter()

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", include_in_schema=False)
    def chat_page():
        return FileResponse(STATIC_DIR / "chat.html")

    @app.get("/staff", include_in_schema=False)
    def staff_page():
        return FileResponse(STATIC_DIR / "staff.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(
        build_staff_router(
            session_factory,
            app.state.staff_sessions,
            app.state.login_limiter,
            secure_cookies=secure_cookies,
        )
    )

    @app.post("/api/conversations", response_model=NewConversationOut)
    def start_conversation():
        session = session_factory()
        clinic = session.scalars(select(Clinic)).first()
        if clinic is None:
            session.close()
            raise HTTPException(503, "No clinic set up. Run `python -m data.seed` first.")

        name, phone = clinic.name, clinic.phone
        conversation = Conversation(agent=agent_factory(session, clinic.id), session=session)
        session.commit()  # end the read transaction; hold no DB lock between messages
        conversation_id = store.add(conversation)
        if conversation_id is None:
            session.close()
            raise HTTPException(503, "The assistant is busy. Please try again shortly.")

        greeting = (
            f"Hi! I'm the virtual assistant for {name}. I can help you book, "
            "reschedule or cancel an appointment, or pass a message to our staff. "
            "If this is a medical emergency, please call 911."
        )
        return NewConversationOut(
            conversation_id=conversation_id, clinic_name=name, clinic_phone=phone,
            greeting=greeting,
        )

    @app.post("/api/conversations/{conversation_id}/messages", response_model=MessageOut)
    def send_message(conversation_id: str, message: MessageIn):
        conversation = store.get(conversation_id)
        if conversation is None:
            raise HTTPException(404, "This conversation has ended. Please start a new one.")
        if not conversation.lock.acquire(blocking=False):
            raise HTTPException(409, "Still answering your previous message.")
        try:
            reply = conversation.agent.reply(message.text.strip())
            conversation.session.commit()  # hold no DB lock between messages
            return MessageOut(reply=reply)
        finally:
            conversation.last_used = time.monotonic()
            conversation.lock.release()

    return app
