"""Smoke tests against a real Postgres (CI starts one; see .github/workflows/ci.yml).

They cover what a broken release most often breaks: the schema applies (twice),
the app starts, /healthz answers, sign-in works with its CSRF check, and a few
security-critical helpers behave. Skipped when no database is reachable at
DATABASE_URL, e.g. on a laptop without Postgres.
"""

import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "web"))

os.environ.setdefault("DATABASE_URL", "postgresql://radiolog:test@localhost:5432/radiolog")
os.environ.update({
    "SECRET_KEY": "test-secret-key-not-for-production",
    "COOKIE_SECURE": "false",
    "SCHEMA_PATH": os.path.join(ROOT, "db", "schema.sql"),
    "RECORDINGS_ROOT": tempfile.mkdtemp(),
    "SONG_MATCHING": "0",
    "ADMIN_USERNAME": "ci-owner",
    "ADMIN_PASSWORD": "ci-password-123",
    "RECORDER_API_URL": "http://127.0.0.1:9",   # nothing listens: recorder shows as down, fast
})

import psycopg  # noqa: E402
import pytest  # noqa: E402

try:
    psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3).close()
except Exception as e:  # no database here: skip, don't fail
    pytest.skip(f"no Postgres at DATABASE_URL ({type(e).__name__})", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app import clips, media  # noqa: E402
from app.routes.auth import _safe_next  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:      # runs the lifespan: schema + first owner
        yield c


def test_schema_is_idempotent(client):
    from app import db
    db.apply_schema()               # second run must not fail
    assert db.one("SELECT count(*) AS n FROM users WHERE role = 'owner'")["n"] >= 1


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


def test_pages_need_login(client):
    assert client.get("/player", follow_redirects=False).status_code == 303
    assert client.get("/api/stations").status_code == 401


def test_login_and_csrf(client):
    page = client.get("/login")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    bad = client.post("/login", data={"username": "ci-owner", "password": "ci-password-123"},
                      follow_redirects=False)
    assert bad.status_code == 403                      # no CSRF token -> refused
    ok = client.post("/login", data={"csrf": token, "username": "ci-owner",
                                     "password": "ci-password-123", "next": "/account"},
                     follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/account"
    assert client.get("/account").status_code == 200


def test_security_helpers():
    assert _safe_next("//evil.example/x") == "/"
    assert _safe_next("https://evil.example") == "/"
    assert _safe_next("/player?station=A") == "/player?station=A"
    assert media.abs_path("../../etc/passwd") is None
    assert media.REL_RE.match("A/2026/01/02/03-04-05.m4a")
    assert not media.REL_RE.match("A/2026/01/02/../../x.m4a")
    assert clips.hms_to_seconds("01:02:03") == 3723
    assert clips.hms_to_seconds("1;rm -rf") is None


