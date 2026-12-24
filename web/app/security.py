"""Authentication, CSRF protection, login throttling and station access."""

import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, Request
from starlette.datastructures import FormData

from . import config, db

_ph = PasswordHasher()
# Verified against when the username doesn't exist, so a login attempt takes
# the same time whether or not the account exists.
_DUMMY_HASH = _ph.hash(secrets.token_hex(16))

MIN_PASSWORD_LEN = 10


class LoginRequired(Exception):
    pass


class Forbidden(Exception):
    pass


class CSRFError(Exception):
    pass


# ------------------------------------------------------------------ passwords

def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(stored_hash: str | None, pw: str) -> bool:
    try:
        return _ph.verify(stored_hash or _DUMMY_HASH, pw) and stored_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def password_problem(pw: str) -> str | None:
    if len(pw) < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters."
    return None


def _pw_fingerprint(password_hash: str) -> str:
    """Stored in the session; changes whenever the password does, so
    changing/resetting a password logs out every other session."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


# ------------------------------------------------------------------ sessions

SEEN_EVERY = 300  # seconds: how often last_seen is written for an active session


def _sid_key(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def login_session(request: Request, user: dict) -> None:
    """Start a session: a database row the cookie points to, so it can be
    ended from the server side (sign out, sign out everywhere)."""
    request.session.clear()
    sid = secrets.token_urlsafe(32)
    db.ex("DELETE FROM user_sessions WHERE expires_at < now()")
    db.ex("INSERT INTO user_sessions (id, user_id, expires_at) "
          "VALUES (%s, %s, now() + make_interval(days => %s))",
          (_sid_key(sid), user["id"], config.SESSION_DAYS))
    request.session["uid"] = user["id"]
    request.session["sid"] = sid
    request.session["pwf"] = _pw_fingerprint(user["password_hash"])
    request.session["csrf"] = secrets.token_urlsafe(32)


def end_session(request: Request) -> None:
    """Sign out: delete this session's row as well as the cookie."""
    sid = request.session.get("sid")
    if sid:
        db.ex("DELETE FROM user_sessions WHERE id = %s", (_sid_key(sid),))
    request.session.clear()


def end_other_sessions(request: Request, user_id: int) -> int:
    """Sign this user out everywhere except this browser."""
    keep = _sid_key(request.session.get("sid") or "")
    return db.ex("DELETE FROM user_sessions WHERE user_id = %s AND id <> %s", (user_id, keep))


def current_user(request: Request) -> dict | None:
    if hasattr(request.state, "user"):
        return request.state.user
    user = None
    uid, sid = request.session.get("uid"), request.session.get("sid")
    if uid and sid:
        # One query: the user, if this session is still on record and current
        row = db.one("SELECT u.*, s.last_seen AS _seen FROM user_sessions s "
                     "JOIN users u ON u.id = s.user_id "
                     "WHERE s.id = %s AND s.user_id = %s AND s.expires_at > now()",
                     (_sid_key(sid), uid))
        if row:
            seen = row.pop("_seen")
            if seen and time.time() - seen.timestamp() > SEEN_EVERY:
                db.ex("UPDATE user_sessions SET last_seen = now() WHERE id = %s",
                      (_sid_key(sid),))
        if (row and row["active"]
                and hmac.compare_digest(request.session.get("pwf", ""),
                                        _pw_fingerprint(row["password_hash"]))):
            row["stations"] = None if (is_admin(row) or row["all_stations"]) else {
                r["station"] for r in db.q("SELECT station FROM user_stations WHERE user_id = %s",
                                           (row["id"],))
            }
            user = row
        else:
            request.session.clear()
    elif uid:
        request.session.clear()  # cookie from before server-side sessions: sign in again
    request.state.user = user
    return user


def require_user(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise LoginRequired()
    return user


ADMIN_ROLES = ("owner", "admin")


def is_admin(user: dict | None) -> bool:
    """Owners have every admin permission."""
    return bool(user) and user["role"] in ADMIN_ROLES


def is_owner(user: dict | None) -> bool:
    return bool(user) and user["role"] == "owner"


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if not is_admin(user):
        raise Forbidden()
    return user


def can_access_station(user: dict, station: str) -> bool:
    return user["stations"] is None or station in user["stations"]


def require_station(user: dict, station: str) -> None:
    if not can_access_station(user, station):
        raise Forbidden()


# ------------------------------------------------------------------ CSRF

def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(32)
    return tok


def check_csrf(request: Request, submitted: str | None) -> None:
    expected = request.session.get("csrf", "")
    if not expected or not submitted or not hmac.compare_digest(expected, submitted):
        raise CSRFError()


def check_form_csrf(request: Request, form: FormData) -> None:
    """Verify a submitted form's CSRF token."""
    check_csrf(request, form.get("csrf"))


# ------------------------------------------------------------------ request bodies
# Pages that wait for anything (the database, a recorder, Spotify, email) are
# plain "def", which FastAPI runs in a thread. An "async def" page that waits
# stops everyone else's requests in the same process, playback included.
# Reading the body is the only part that has to be async, so it's done here.

async def _form_body(request: Request) -> FormData:
    return await request.form()


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {}


FormBody = Annotated[FormData, Depends(_form_body)]
JsonBody = Annotated[dict, Depends(_json_body)]


# ------------------------------------------------------------------ throttling

class LoginThrottle:
    """At most MAX failures per (ip) and per (username) in WINDOW seconds."""
    MAX, WINDOW = 10, 15 * 60

    def __init__(self):
        self._fails: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque:
        d = self._fails[key]
        while d and now - d[0] > self.WINDOW:
            d.popleft()
        return d

    def blocked(self, ip: str, username: str) -> bool:
        now = time.time()
        with self._lock:
            return any(len(self._prune(k, now)) >= self.MAX
                       for k in (f"ip:{ip}", f"u:{username}"))

    def fail(self, ip: str, username: str) -> None:
        now = time.time()
        with self._lock:
            for k in (f"ip:{ip}", f"u:{username}"):
                self._prune(k, now).append(now)

    def clear(self, ip: str, username: str) -> None:
        with self._lock:
            self._fails.pop(f"ip:{ip}", None)
            self._fails.pop(f"u:{username}", None)


throttle = LoginThrottle()
