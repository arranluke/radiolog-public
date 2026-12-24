"""Station page: the Recorder list renders and a pin is saved (no database:
db calls are recorded). Usage: python -I -X utf8 test_pin_form.py <web dir>"""
import os, re, sys
os.environ.update(SECRET_KEY="x" * 50, COOKIE_SECURE="false")
sys.path.insert(0, sys.argv[1])
from fastapi.testclient import TestClient  # noqa: E402
import app.main as m  # noqa: E402
from app.routes import admin  # noqa: E402
import app.templating as tpl  # noqa: E402

ADMIN = {"id": 1, "username": "t", "role": "owner", "all_stations": True}
admin.require_admin = lambda request: ADMIN
tpl.current_user = lambda request: ADMIN
admin.check_form_csrf = lambda request, form: None
STATION = {"id": 7, "name": "EastOne", "display_name": None, "url": "http://s.example/live", "pls": False,
           "bitrate": "96k", "retention_days": 7, "timezone": "Europe/London", "metadata_type": "stream",
           "metadata_url": None, "metadata_source": None, "silence_alerts": True, "enabled": True,
           "song_matching": True, "notes": None, "recorder": None}
writes = []
admin.db.one = lambda sql, p=(): dict(STATION) if "FROM stations WHERE id" in sql else None
admin.db.q = lambda sql, p=(): []
admin.db.ex = lambda sql, p=(): writes.append((sql, p)) or 1
admin.db.audit = lambda *a, **k: None
admin.rec.nodes = lambda: [{"name": "main", "alive": True}, {"name": "node2", "alive": True},
                           {"name": "east", "alive": False}]
admin.rec.reload = lambda: (True, {})
admin.rec.describe_reload = lambda *a: ("success", "")

c = TestClient(m.app)
html = c.get("/admin/stations/7/edit").text
sel = re.search(r'<select[^>]*id="recorder".*?</select>', html, re.S).group(0)
opts = re.findall(r'<option value="([^"]*)"\s*(selected)?>([^<]*)', sel)
print("options:", [(v, t.strip(), bool(s)) for v, s, t in opts])
assert opts[0][0] == "" and opts[0][1] == "selected"
assert [o[0] for o in opts[1:]] == ["east", "main", "node2"] and "not running" in opts[1][2]
print("ok: Recorder list shows 'Any' (selected) and every known recorder, marking ones not running")

form = {k: ("on" if v is True else "" if v in (None, False) else str(v)) for k, v in STATION.items() if k != "id"}
form.update(recorder="east")
r = c.post("/admin/stations/7/edit", data=form, follow_redirects=False)
assert r.status_code == 303, (r.status_code, r.text[:300])
upd = [p for s, p in writes if "recorder" in p][-1]
assert upd["recorder"] == "east", upd
print("ok: pinning to 'east' is saved")

form.update(recorder="")
c.post("/admin/stations/7/edit", data=form, follow_redirects=False)
upd = [p for s, p in writes if "recorder" in p][-1]
assert upd["recorder"] is None
print("ok: 'Any recorder' saves as no pin")

form.update(recorder="bad name; drop")
r = c.post("/admin/stations/7/edit", data=form, follow_redirects=False)
assert r.status_code == 400 and "Pick a recorder from the list." in r.text
print("ok: a malformed recorder name is refused")

STATION["recorder"] = "oldbox"  # pinned to one that hasn't been seen lately
html = c.get("/admin/stations/7/edit").text
assert re.search(r'<option value="oldbox"\s*selected>oldbox \(not running\)', html)
print("ok: a pin to a recorder that's gone is still shown (and kept)")
print("ALL CHECKS PASSED")
