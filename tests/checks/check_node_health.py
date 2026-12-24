"""Stations page: recorder health cards + group-by-recorder data (no database,
no recorders: both mocked). Usage: python -I -X utf8 test_node_health.py <web dir> [serve]"""
import json, os, re, sys, time
os.environ.update(SECRET_KEY="x" * 50, COOKIE_SECURE="false")
sys.path.insert(0, sys.argv[1])
from fastapi.testclient import TestClient  # noqa: E402
import app.main as m  # noqa: E402
from app.routes import admin  # noqa: E402
import app.templating as tpl  # noqa: E402

ADMIN = {"id": 1, "username": "t", "role": "owner", "all_stations": True}
admin.require_admin = lambda request: ADMIN
tpl.current_user = lambda request: ADMIN

def st(i, name, enabled=True, recorder=None):
    return {"id": i, "name": name, "display_name": None, "url": "http://x", "pls": False, "bitrate": "96k",
            "retention_days": 7, "timezone": "Europe/London", "metadata_type": "stream", "metadata_url": None,
            "metadata_source": None, "silence_alerts": True, "enabled": enabled, "song_matching": True,
            "notes": None, "recorder": recorder}
STATIONS = ([st(i, f"Main{i:02d}") for i in range(1, 5)] + [st(10 + i, f"Node{i:02d}") for i in range(1, 4)]
            + [st(20, "TestLounge", recorder="east"), st(21, "Orphan"), st(22, "Paused", enabled=False)])
LIVE = ([{"name": f"Main{i:02d}", "node": "main", "running": True, "silent": False} for i in range(1, 5)]
        + [{"name": f"Node{i:02d}", "node": "node2", "running": True, "silent": i == 2} for i in range(1, 4)]
        + [{"name": "TestLounge", "node": "east", "running": True, "silent": False}])
NOW = time.time()
NODES = [{"name": "east", "url": "https://rec-east.example", "stations": 1, "seen": NOW - 4, "alive": True, "pinned_only": True},
         {"name": "main", "url": "http://recorder:5001", "stations": 4, "seen": NOW - 2, "alive": True, "pinned_only": False},
         {"name": "node2", "url": "http://192.0.2.2:5001", "stations": 3, "seen": NOW - 3, "alive": True, "pinned_only": False},
         {"name": "old", "url": "http://old:5001", "stations": 0, "seen": NOW - 600, "alive": False, "pinned_only": False}]
ANSWERS = [{"name": "east", "ok": True, "ms": 2600, "message": None, "db_write_backlog": 0, "finalise_backlog": 0},
           {"name": "main", "ok": True, "ms": 12, "message": None, "db_write_backlog": 0, "finalise_backlog": 1},
           {"name": "node2", "ok": True, "ms": 30, "message": None, "db_write_backlog": 138, "finalise_backlog": 0}]

def fake_q(sql, p=()):
    if sql.startswith("SELECT * FROM stations"):
        return [dict(s) for s in STATIONS]
    return []
admin.db.q = fake_q
admin.rec.status = lambda: (True, {"status": "ok", "stations": LIVE, "db_write_backlog": 138,
                                   "finalise_backlog": 1, "recorders": ANSWERS, "message": ""})
admin.rec.nodes = lambda: NODES
admin.rec.off_air = lambda: {}          # check_day_clips.py covers off-air stations
admin.rec.redis_status = lambda: (True, {"used_memory": "9M"})

if len(sys.argv) > 2 and sys.argv[2] == "serve":
    import uvicorn
    uvicorn.run(m.app, host="127.0.0.1", port=8791, log_level="warning", lifespan="off")
    sys.exit()

c = TestClient(m.app)
html = c.get("/admin/stations").text
data = json.loads(re.search(r'<script type="application/json" id="recordersData">(.*?)</script>', html, re.S).group(1))
by = {r["name"]: r for r in data}
print([(r["name"], r["state"], r["recording"], r["attention"], r["pinned"]) for r in data])
assert [r["name"] for r in data] == ["east", "main", "node2", "old"]
assert by["east"]["state"] == "slow" and by["east"]["pinned_only"] and by["east"]["pinned"] == 1 and by["east"]["recording"] == 1
assert by["main"]["state"] == "ok" and by["main"]["recording"] == 4 and by["main"]["ms"] == 12
assert by["node2"]["state"] == "backlog" and by["node2"]["attention"] == 1 and by["node2"]["db_write_backlog"] == 138
assert by["old"]["state"] == "offline" and by["old"]["heartbeat"] == "10m ago" and by["old"]["ms"] is None
print("ok: one card per recorder - healthy, slow, writes waiting, offline; counts, pins and pinned-only right")
assert 'data-node="main"' in html and 'data-node=""' in html and 'id="groupByRecorder"' in html
print("ok: rows carry their recorder, and the 'Group by recorder' switch is there")

ANSWERS[0] = {"name": "east", "ok": False, "ms": 5003, "message": "Recorder unreachable: timed out",
              "db_write_backlog": None, "finalise_backlog": None}
j = c.get("/admin/stations/status.json").json()
b = [r for r in j["recorders"] if r["name"] == "east"][0]
assert b["state"] == "unreachable" and b["message"].startswith("Recorder unreachable") and b["ms"] is None
assert j["stations"]["TestLounge"]["node"] == "east"
print("ok: the 20-second refresh carries recorder health too (east not answering shows its error)")

# a recorder's error text is escaped in the page (JSON in a script tag can't break out)
ANSWERS[0]["message"] = "</script><img src=x onerror=alert(1)>"
html = c.get("/admin/stations").text
blob = re.search(r'id="recordersData">(.*?)</script>', html, re.S).group(1)
assert "<img" not in blob and "</script" not in blob.lower()
print("ok: recorder messages can't break out of the embedded data")
print("ALL CHECKS PASSED")
