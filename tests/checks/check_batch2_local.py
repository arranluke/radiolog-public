"""Batch 2 checks that need no database: CSP/HSTS + nonce (S9), Test stream (S8),
clip links (S11). Usage: python -I -X utf8 test_batch2_local.py <web dir>"""
import json, os, re, sys, types

os.environ.update(SECRET_KEY="x" * 50, COOKIE_SECURE="true", PUBLIC_URL="https://rec.example.org/")
sys.path.insert(0, sys.argv[1])

from fastapi.testclient import TestClient  # noqa: E402
import app.main as m  # noqa: E402
from app.routes import admin, player, auth  # noqa: E402

# no database here: the login page only needs these
auth.current_user = lambda request: None
import app.templating as tpl  # noqa: E402
tpl.current_user = lambda request: None

c = TestClient(m.app, base_url="https://testserver")

# ---------------------------------------------------------------- S9
r = c.get("/login")
assert r.status_code == 200, r.status_code
csp = r.headers["content-security-policy"]
nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
assert "script-src 'self' 'nonce-" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
assert r.headers["strict-transport-security"] == "max-age=31536000"
assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
inline = re.findall(r"<script(?![^>]*\bsrc=)([^>]*)>", r.text)
assert inline and all(f'nonce="{nonce}"' in a for a in inline if "application/json" not in a), inline
r2 = c.get("/login")
nonce2 = re.search(r"'nonce-([^']+)'", r2.headers["content-security-policy"]).group(1)
assert nonce2 != nonce
print(f"S9: CSP + HSTS on pages; {len(inline)} inline script(s) carry this request's nonce; nonce changes per request ✓")
s = c.get("/static/app.js")
assert "content-security-policy" in s.headers and "data-autosubmit" in s.text and "data-hide-on-error" in s.text
print("S9: shared script now handles the auto-submit and broken-artwork behaviour ✓")

# ---------------------------------------------------------------- S8
admin.require_admin = lambda request: {"id": 1, "username": "t", "role": "owner"}
admin.check_csrf = lambda request, tok: None
runs = []


class Res:
    returncode, stdout, stderr = 0, json.dumps({"streams": [{"codec_name": "mp3"}], "format": {}}), ""


admin.subprocess.run = lambda cmd, **k: runs.append(cmd) or Res()
import httpx  # noqa: E402
pls = {"text": ""}
httpx.get = lambda url, **k: types.SimpleNamespace(text=pls["text"])

for bad in ("file:///etc/passwd", "concat:/etc/passwd|/etc/hosts", "/etc/passwd", "ftp://x/y"):
    pls["text"] = f"[playlist]\nFile1={bad}\n"
    j = c.post("/admin/stations/test", json={"url": "http://radio.example/listen.pls"}).json()
    assert j["ok"] is False and "isn't an http(s) stream" in j["message"], (bad, j)
assert runs == [], "ffprobe must not run for a bad target"
print("S8: PLS pointing at file:, concat:, a bare path or ftp: is refused before ffprobe runs ✓")

pls["text"] = "[playlist]\nFile1=https://stream.example/live.mp3\n"
j = c.post("/admin/stations/test", json={"url": "http://radio.example/listen.pls"}).json()
assert j["ok"] is True and j["resolved_url"] == "https://stream.example/live.mp3", j
cmd = runs[-1]
assert cmd[cmd.index("-protocol_whitelist") + 1] == "http,https,tcp,tls,crypto,httpproxy"
j = c.post("/admin/stations/test", json={"url": "file:///etc/passwd"}).json()
assert j["ok"] is False
print("S8: a normal http(s) PLS still works; ffprobe is limited to network protocols ✓")

# ---------------------------------------------------------------- S11
got = {}
player.require_user = lambda request: {"id": 1, "username": "t"}
player.require_station = lambda user, st: None
player.check_csrf = lambda request, tok: None
player.clips.create = lambda *a: got.setdefault("base", a[-1]) and {"id": "abc"}
r = c.post("/api/clips", json={"station": "KISS", "date": "2026-12-13", "start": "a", "end": "b"},
           headers={"Host": "evil.example.net", "X-CSRF-Token": "x"})
assert got.get("base") == "https://rec.example.org", (r.status_code, r.text[:200], got)
print("S11: clip email links use PUBLIC_URL, not the Host header the client sent ✓")
print("ALL CHECKS PASSED")
