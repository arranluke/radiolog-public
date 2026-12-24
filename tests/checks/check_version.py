"""/version: the web app's own version plus each live recorder's, as the
release pipeline reads them. Usage: python check_version.py <web dir>"""
import json
import os
import sys
import time

os.environ.update(SECRET_KEY="x" * 50, COOKIE_SECURE="false", APP_VERSION="sha-abc1234",
                  APP_BUILD_TIME="2026-12-14T18:05:09Z")
sys.path.insert(0, sys.argv[1])
import fakeredis  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import recorder_client as rc  # noqa: E402

R = fakeredis.FakeRedis(decode_responses=True)
rc._r = lambda: R
now = time.time()
# what each recorder writes in its heartbeat (see _cluster_tick in record.py)
R.hset(rc.NODES_KEY, mapping={
    "main":  json.dumps({"url": "http://recorder:5001", "seen": now, "stations": 29, "version": "sha-abc1234"}),
    "node2": json.dumps({"url": "http://192.0.2.2:5001", "seen": now, "stations": 30, "version": "sha-0000001"}),
    "old":   json.dumps({"url": "http://old:5001", "seen": now - 3600, "stations": 0, "version": "sha-0000000"}),
    "east":   json.dumps({"url": "https://rec-east.example", "seen": now, "stations": 1}),  # built before versions
})

c = TestClient(m.app)
r = c.get("/version")
assert r.status_code == 200, r.status_code
d = r.json()
print(d)
assert d == {"web": "sha-abc1234", "web_built": "2026-12-14T18:05:09Z", "recorders": {"east": "?", "main": "sha-abc1234", "node2": "sha-0000001"}}, d
print("ok: /version shows the web app's version and every live recorder's (offline ones left out)")

# the pipeline calls it from outside, with no session: it must not need a sign-in
assert not c.cookies and r.headers["content-type"].startswith("application/json")
print("ok: /version answers without a sign-in")

# the recorder side: the heartbeat carries APP_VERSION
src = open(os.path.join(sys.argv[1], "..", "recorder", "record.py"), encoding="utf-8").read()
assert '"version": APP_VERSION' in src and 'APP_VERSION   = os.environ.get("APP_VERSION", "dev")' in src
print("ok: each recorder's heartbeat includes its version")
# the profile menu: version and build time (UK time) on every signed-in page
from types import SimpleNamespace  # noqa: E402

from app.templating import templates  # noqa: E402

class _Req(SimpleNamespace):
    def url_for(self, *a, **k):
        return "/"

html = templates.env.get_template("base.html").render(
    request=_Req(url=SimpleNamespace(path="/"), state=SimpleNamespace()),
    user={"username": "sam", "role": "owner", "id": 1}, csrf="x", flashes=[], app_name="Test", csp_nonce="n")
i = html.index('id="buildInfo"'); menu = html[i:i + 300]
print(" ".join(menu.split()))
assert "Version sha-abc1234" in menu and "Built 14 Dec 2026, 18:05" in menu, menu
print("ok: the profile menu shows the version and build time (December, so UK time = UTC)")

import importlib  # noqa: E402

import app.templating as tp  # noqa: E402

os.environ.pop("APP_BUILD_TIME"); os.environ.pop("APP_VERSION")
tp = importlib.reload(tp)
assert tp.APP_VERSION == "dev" and tp.APP_BUILT is None
print("ok: a local build shows 'dev', built locally")
print("ALL CHECKS PASSED")
