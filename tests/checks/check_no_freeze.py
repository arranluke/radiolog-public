"""One slow answer (Spotify, a recorder, email) must not hold up everybody
else's requests, and signing in must lead back to the exact address asked
for. Usage: python -I check_no_freeze.py <web dir>"""
import asyncio, inspect, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
os.environ.update(SECRET_KEY="x" * 50, COOKIE_SECURE="false", DATABASE_URL="postgresql://none:none@127.0.0.1:9/none",
                  SPOTIFY_CLIENT_ID="id", SPOTIFY_CLIENT_SECRET="secret")
sys.path.insert(0, sys.argv[1])
import httpx  # noqa: E402
from app import main, recorder_client as rc, security  # noqa: E402
from app.features import hooks  # noqa: E402
from app.routes import admin, auth, gaps, live, player, search  # noqa: E402

# ------------------------------------------------ pages that wait run in threads
ASYNC_OK = {"recording_file", "live_now", "live_stream"}   # wait without blocking
routers = [admin.router, auth.router, gaps.router, live.router, player.router, search.router, *hooks.routers()]
pages = [r.endpoint for router in routers for r in router.routes]
assert len(pages) > 30
bad = {p.__name__ for p in pages if inspect.iscoroutinefunction(p)} - ASYNC_OK
assert not bad, f"make these plain def, or they freeze the site while they wait: {sorted(bad)}"
print(f"ok: {len(pages)} pages, only {len(ASYNC_OK)} of them async")

# ------------------------------------------------ for real: a slow restart, and /version meanwhile
user = {"id": 1, "username": "a", "role": "admin", "stations": None}
security.current_user = lambda request: user
admin.require_admin = lambda request: user
admin.check_form_csrf = lambda request, form: None
admin.db.audit = lambda *a: None
rc.nodes = lambda: []
def slow_restart(name):
    time.sleep(1.5)
    return True, {}
admin.rec.restart = slow_restart

async def go():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(main.app), base_url="http://t") as c:
        t = time.monotonic()
        slow = asyncio.create_task(c.post("/admin/stations/A/restart", data={"csrf": "x"}))
        await asyncio.sleep(0.2)
        assert (await c.get("/version")).status_code == 200
        quick = time.monotonic() - t
        r = await slow
        assert r.status_code == 303, r.text
        return quick, time.monotonic() - t
quick, whole = asyncio.run(go())
assert quick < 1 < whole, (quick, whole)
print(f"ok: another page answered after {quick:.1f}s, during an action that took {whole:.1f}s")

# ------------------------------------------------ signing in keeps the whole address
def refuse(request):
    raise security.LoginRequired()
player.require_user = refuse
player.current_user = lambda request: None
async def ask(path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(main.app), base_url="http://t") as c:
        return await c.get(path)
want = "/player?station=A&date=2026-12-24&at=2026-12-24T10%3A00%3A00Z&clip=1"
r = asyncio.run(ask(want))
assert r.status_code == 303 and r.headers["location"].startswith("/login?")
nxt, = parse_qs(urlparse(r.headers["location"]).query)["next"]
assert nxt == want == auth._safe_next(nxt), nxt
print("ok: the sign-in link keeps the station, date and time")

# ------------------------------------------------ recorder connections are reused, and survive a restart
ports = []
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_GET(self):
        ports.append(self.client_address[1])
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", "15")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')
        self.close_connection = self.path == "/last"
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"
assert all(rc.call("GET", "/status", base_url=base)[0] for _ in range(3)) and len(set(ports)) == 1
assert rc.call("GET", "/last", base_url=base)[0]
time.sleep(0.2)
assert rc.call("GET", "/status", base_url=base)[0] and len(set(ports)) == 2
print("ok: one connection for several calls, and a new one after the recorder closes it")

print("ALL CHECKS PASSED")
