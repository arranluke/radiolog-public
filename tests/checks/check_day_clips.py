"""Which files belong to a day, clips across gaps, off-air status, and what
gets compressed. No database; the clips use real ffmpeg when it's there.
Usage: python -I check_day_clips.py <web dir>"""
import os, shutil, subprocess, sys, tempfile
from datetime import date, datetime, timedelta, UTC

tmp = tempfile.mkdtemp()
os.environ.update(SECRET_KEY="x" * 50, COOKIE_SECURE="false", RECORDINGS_ROOT=tmp)
sys.path.insert(0, sys.argv[1])
from fastapi.testclient import TestClient  # noqa: E402
import app.main as m  # noqa: E402
from app import clips, db, media, recorder_client  # noqa: E402
from app.routes import admin, player  # noqa: E402
import app.templating as tpl  # noqa: E402

USER = {"id": 1, "username": "t", "role": "owner", "all_stations": True, "stations": None}
for mod in (admin, player):
    mod.require_admin = mod.require_user = lambda request: USER
tpl.current_user = lambda request: USER
recorder_client.remote_nodes = lambda: {}

# ---- a day's files: the midnight file starts a fraction of a second early
ROWS = []


def row(folder, name, start, secs):
    rel = f"S/{folder}/{name}.m4a"
    ROWS.append({"rel_path": rel, "start_utc": start, "end_utc": start + timedelta(seconds=secs), "bitrate": "128k",
                 "size_bytes": 1, "duration_s": secs, "state": "final"})
    path = os.path.join(tmp, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        open(path, "wb").close()
    return path


def q(sql, p=()):
    if "FROM segments" in sql and "start_utc >= %s" in sql:
        return [r for r in ROWS if p[1] <= r["start_utc"] < p[2]]
    return []


db.q, db.one, db.ex = q, lambda sql, p=(): {"timezone": "UTC"} if "timezone" in sql else None, lambda *a: 1
media._probe = lambda *a: (_ for _ in ()).throw(AssertionError("measured a file that's in the index"))
D = datetime(2026, 12, 23, tzinfo=UTC)
row("2026/12/22", "23-00-00", D - timedelta(hours=1), 3600)
row("2026/12/22", "23-59-30", D - timedelta(seconds=30), 29)           # really the 22nd's
row("2026/12/23", "00-00-00", D - timedelta(seconds=.1), 3600)
row("2026/12/23", "23-00-00", D + timedelta(hours=23), 3600)
row("2026/12/24", "00-00-00", D + timedelta(hours=23, minutes=59, seconds=54), 3600)
days = {n: [s["file"] for s in media.segments_for_day("S", date(2026, 12, n))] for n in (22, 23, 24)}
assert days == {22: ["23-00-00.m4a", "23-59-30.m4a"], 23: ["00-00-00.m4a", "23-00-00.m4a"], 24: ["00-00-00.m4a"]}, days
print("midnight files are on their own day, once, and aren't measured again")

# ---- clips
if shutil.which("ffmpeg"):
    ROWS.clear()

    def tone(name, at, secs, freq):
        path = row("2026/12/23", name, D + timedelta(hours=1, seconds=at), secs)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={secs}",
                        "-c:a", "aac", path], check=True)
    tone("01-00-00", 0, 20, 300)
    tone("01-00-30", 30, 30, 900)          # nothing from 20 to 30
    tone("01-00-58", 58, 20, 300)          # overlaps the last by 2 s
    clips._pool = type("Now", (), {"submit": staticmethod(lambda fn, *a: fn(*a))})
    clips.cleanup_old = lambda: None

    def clip(a, b):
        done = {}
        db.ex = lambda sql, p=(): done.update(sql=sql, p=p) or 1
        clips.create(USER, "S", "2026-12-23", f"01:00:{a:02d}", f"01:{b // 60:02d}:{b % 60:02d}", "", "http://x")
        assert "'done'" in done["sql"], done
        out = max((os.path.join(r, f) for r, _, fs in os.walk(tmp) for f in fs if f.endswith(".mp3")), key=os.path.getmtime)
        secs = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                     "default=nk=1:nw=1", out], capture_output=True, text=True).stdout)
        os.remove(out)
        return secs
    for a, b, want in ((5, 15, 10), (15, 40, 15), (40, 70, 30), (0, 78, 68)):
        got = clip(a, b)
        assert abs(got - want) < 0.3, f"clip {a}-{b}: {got:.1f}s, expected {want}s"
    try:
        clip(22, 28)
        raise SystemExit("a clip of nothing was accepted")
    except clips.ClipError as e:
        assert "no recorded audio" in str(e)
    print("clips stop where they should, across gaps and overlaps; one with no audio is refused")

# ---- off air
stations = [{"id": i, "name": n, "display_name": None, "enabled": True, "recorder": None} for i, n in enumerate("ABC")]
db.q = lambda sql, p=(): [dict(s) for s in stations] if sql.startswith("SELECT * FROM stations") else []
admin.rec.status = lambda: (True, {"stations": [{"name": n, "node": "main", "running": True, "silent": n == "B"} for n in "ABC"]})


class Redis:
    beat = "now"
    def get(self, k): return self.beat
    def hgetall(self, k): return {"A": "2026-12-20T10:34:00Z", "B": "2026-12-24T10:00:00Z"} if k == "radiolog:live:offair" else {}


recorder_client._r = Redis
live = admin._live_status()
assert {r["s"]["name"]: r["status"] for r in live["rows"]} == {"A": "offair", "B": "offair", "C": "running"}
assert live["counts"]["attention"] == 2 and live["rows"][-1]["s"]["name"] == "C"
Redis.beat = None                       # no recorder is keeping the list up to date
assert admin._live_status()["counts"]["offair"] == 0
print("off-air stations are shown as off air and need attention")

# ---- compression: pages and data, never audio
c = TestClient(m.app)
r = c.get("/static/player.js", headers={"Accept-Encoding": "gzip"})
assert r.headers["content-encoding"] == "gzip" and len(r.text) > 40000
assert "content-encoding" not in c.get("/static/player.js", headers={"Accept-Encoding": "identity"}).headers
path = row("2026/12/23", "05-00-00", D, 1)
open(path, "wb").write(b"\0" * 50000)
url = "/recordings/S/2026/12/23/05-00-00.m4a"
r = c.get(url, headers={"Accept-Encoding": "gzip"})
assert r.status_code == 200 and "content-encoding" not in r.headers and r.headers["content-length"] == "50000"
r = c.get(url, headers={"Accept-Encoding": "gzip", "Range": "bytes=100-40099"})
assert r.status_code == 206 and "content-encoding" not in r.headers and r.headers["content-range"] == "bytes 100-40099/50000"
print("pages are compressed; audio is sent as it is, ranges included")
print("ALL CHECKS PASSED")
