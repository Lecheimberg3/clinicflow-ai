"""Staff accounts: password hashing, sign-in with lockout, and sign-in sessions.

Design: docs/step-6-staff-view.md

Create an account (asks for the password with a hidden prompt):
    python -m clinicflow.staff add-user <username> --name "Display Name"

Security choices:
- Passwords are stored only as scrypt hashes with a random salt per user
  (Python's standard library, no extra dependency), and compared in constant time.
- A failed sign-in gives the same answer whether or not the username exists,
  and takes about as long (we hash a dummy password for unknown users).
- After 5 failures a username is locked for 15 minutes.
- Sessions are long random secrets kept in memory; they end after 15 idle
  minutes or 8 hours, whichever comes first.
"""

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from clinicflow.audit import record
from clinicflow.models import StaffUser
from clinicflow.scheduling import staff_actor  # "staff:N" in the audit log

# --- Settings ---------------------------------------------------------------

MIN_PASSWORD_LENGTH = 12
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 15 * 60
SESSION_IDLE_SECONDS = 15 * 60
SESSION_MAX_SECONDS = 8 * 60 * 60

# scrypt cost settings (n=2^14, r=8, p=1 is the commonly recommended minimum).
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


# --- Passwords --------------------------------------------------------------


def hash_password(password: str) -> str:
    """Return 'scrypt$n$r$p$salt$hash' (hex). A new random salt every time."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(digest_hex) // 2,
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)  # constant-time comparison


# Hashed once; checked against when the username doesn't exist, so a wrong
# username takes as long as a wrong password (no hint that the user is unknown).
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


class StaffError(Exception):
    pass


def create_staff_user(
    session: Session, *, clinic_id: int, username: str, display_name: str, password: str
) -> StaffUser:
    username = username.strip().lower()
    if not username or len(username) > 50:
        raise StaffError("Username must be 1–50 characters.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise StaffError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if session.scalars(select(StaffUser).filter_by(username=username)).first():
        raise StaffError("That username is taken.")

    user = StaffUser(
        clinic_id=clinic_id,
        username=username,
        display_name=display_name.strip() or username,
        password_hash=hash_password(password),
    )
    session.add(user)
    session.flush()
    record(
        session,
        actor="system:cli",
        action="staff.create",
        entity_type="staff_user",
        entity_id=user.id,
    )
    session.commit()
    return user


# --- Signing in ---------------------------------------------------------------


class LoginLimiter:
    """Counts failed sign-ins per username and locks it after too many."""

    def __init__(
        self,
        max_failures: int = MAX_FAILED_LOGINS,
        lockout_seconds: float = LOCKOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_failures = max_failures
        self.lockout_seconds = lockout_seconds
        self.clock = clock  # tests replace this to "move time forward"
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def is_locked(self, username: str) -> bool:
        with self._lock:
            until = self._locked_until.get(username)
            if until is None:
                return False
            if self.clock() >= until:  # lockout is over: start fresh
                del self._locked_until[username]
                self._failures.pop(username, None)
                return False
            return True

    def failed(self, username: str) -> None:
        with self._lock:
            count = self._failures.get(username, 0) + 1
            self._failures[username] = count
            if count >= self.max_failures:
                self._locked_until[username] = self.clock() + self.lockout_seconds

    def succeeded(self, username: str) -> None:
        with self._lock:
            self._failures.pop(username, None)


def authenticate(
    session: Session, limiter: LoginLimiter, username: str, password: str
) -> StaffUser | None:
    """Return the staff user if the sign-in is valid, else None. Audits both outcomes.

    The caller must show the same message for every failure.
    """
    username = username.strip().lower()
    user = session.scalars(select(StaffUser).filter_by(username=username)).first()

    if limiter.is_locked(username):
        ok, reason = False, "locked"
    elif user is None:
        verify_password(password, _DUMMY_HASH)  # spend the same time as a real check
        ok, reason = False, "unknown_user"
    else:
        password_ok = verify_password(password, user.password_hash)
        ok = password_ok and user.is_active
        reason = None if ok else ("wrong_password" if not password_ok else "inactive")

    if ok:
        limiter.succeeded(username)
        record(session, actor=staff_actor(user.id), action="staff.login",
               entity_type="staff_user", entity_id=user.id)
    else:
        if reason != "locked":
            limiter.failed(username)
        # Record the account only if it exists; never what was typed.
        record(
            session,
            actor="anonymous",
            action="staff.login_failed",
            entity_type="staff_user" if user else None,
            entity_id=user.id if user else None,
            details=f"reason={reason}",
        )
    session.commit()
    return user if ok else None


# --- Sessions -----------------------------------------------------------------


@dataclass
class StaffSession:
    staff_id: int
    clinic_id: int
    started: float
    last_used: float


class StaffSessionStore:
    """Signed-in staff sessions, in memory. A server restart signs everyone out."""

    def __init__(
        self,
        idle_timeout: float = SESSION_IDLE_SECONDS,
        max_age: float = SESSION_MAX_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.idle_timeout = idle_timeout
        self.max_age = max_age
        self.clock = clock
        self._sessions: dict[str, StaffSession] = {}
        self._lock = threading.Lock()

    def create(self, staff_id: int, clinic_id: int) -> str:
        now = self.clock()
        token = secrets.token_urlsafe(32)  # 256 random bits
        with self._lock:
            self._sessions[token] = StaffSession(staff_id, clinic_id, now, now)
        return token

    def get(self, token: str | None) -> StaffSession | None:
        """The live session for this token (and mark it used), or None."""
        if not token:
            return None
        now = self.clock()
        with self._lock:
            s = self._sessions.get(token)
            if s is None:
                return None
            if now - s.last_used > self.idle_timeout or now - s.started > self.max_age:
                del self._sessions[token]
                return None
            s.last_used = now
            return s

    def end(self, token: str | None) -> None:
        with self._lock:
            self._sessions.pop(token or "", None)


# --- Command line ---------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    import getpass

    from clinicflow.db import SessionLocal, init_db
    from clinicflow.models import Clinic

    parser = argparse.ArgumentParser(description="Manage staff accounts.")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add-user", help="Create a staff account.")
    add.add_argument("username")
    add.add_argument("--name", default="", help="Display name, e.g. 'Front Desk'")
    args = parser.parse_args()

    init_db()
    with SessionLocal() as session:
        clinic = session.scalars(select(Clinic)).first()
        if clinic is None:
            raise SystemExit("No clinic set up. Run `python -m data.seed` first.")
        password = getpass.getpass("Password (min 12 characters, hidden): ")
        if password != getpass.getpass("Repeat password: "):
            raise SystemExit("Passwords don't match.")
        try:
            user = create_staff_user(
                session,
                clinic_id=clinic.id,
                username=args.username,
                display_name=args.name,
                password=password,
            )
        except StaffError as e:
            raise SystemExit(str(e))
        print(f"Created staff user '{user.username}' (id {user.id}).")
