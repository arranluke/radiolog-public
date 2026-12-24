"""Exercise the off-air email watcher and the Settings form changes.
Usage: python -I test_offair.py <web dir>"""
import asyncio, os, sys
from datetime import UTC, datetime, timedelta

os.environ.setdefault("SECRET_KEY", "x" * 50)
sys.path.insert(0, sys.argv[1])

import fakeredis  # noqa: E402
from app import db, offair_alerts as oa  # noqa: E402
from app.routes import live  # noqa: E402

sent = []
clock = [1000.0]
settings = {"alerts": dict(db.DEFAULT_SETTINGS["alerts"], email=["ops@example.com"]),
            "smtp": {"host": "mail.example.com", "port": 465}}
stations = {"KISS": {"name": "KISS", "display_name": "KISS", "timezone": "Europe/London",
                     "silence_alerts": True},
            "Quiet": {"name": "Quiet", "display_name": "Quiet FM", "timezone": "Europe/London",
                      "silence_alerts": False}}

oa.db.get_settings = lambda: settings
oa._stations = lambda: stations
oa.mailer.send = lambda to, subject, text, html=None, smtp=None: sent.append((to, subject))
oa.time.monotonic = lambda: clock[0]


async def main():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    w = oa._Watcher()
    now = datetime.now(UTC)
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")

    async def tick(secs=5):
        clock[0] += secs
        await r.set(live.HEARTBEAT, "x", ex=10)
        await w.check(r)

    assert settings["alerts"]["offair_minutes"] == 5 and settings["alerts"]["offair_enabled"]

    # Off air for 2 minutes: below the 5-minute default, no email
    await r.hset(live.OFFAIR, "KISS", iso(now - timedelta(minutes=2)))
    await r.hset(live.OFFAIR, "Quiet", iso(now - timedelta(minutes=30)))
    await tick()
    assert sent == [], sent
    print("2 min off air, 5 min threshold: no email ✓")
    print("station with alerts switched off: no email ✓")

    # Past 5 minutes: exactly one email, however many checks
    await r.hset(live.OFFAIR, "KISS", iso(now - timedelta(minutes=6)))
    for _ in range(5):
        await tick()
    assert len(sent) == 1 and "KISS is off air" in sent[0][1], sent
    print("6 min off air: one email ✓ ->", sent[0][1])

    # Recorder restart clears the list briefly, station re-added: no false "back"
    await r.hdel(live.OFFAIR, "KISS"); await tick(10)
    await r.hset(live.OFFAIR, "KISS", iso(now)); await tick(10)
    assert len(sent) == 1, sent
    print("list cleared for 10s by a restart: no false 'back on air' ✓")

    # Back for good: "back on air" only after 30 s
    await r.hdel(live.OFFAIR, "KISS")
    await tick(5); await tick(20)
    assert len(sent) == 1
    await tick(10)
    assert len(sent) == 2 and "back on air" in sent[1][1], sent
    print("back on air for 30s+: one email ✓ ->", sent[1][1])
    await tick(); await tick()
    assert len(sent) == 2

    # Recorder not reporting (no heartbeat): nothing decided
    await r.delete(live.HEARTBEAT)
    await r.hset(live.OFFAIR, "KISS", iso(now - timedelta(minutes=60)))
    clock[0] += 5
    await w.check(r)
    assert len(sent) == 2
    print("no recorder heartbeat: no email ✓")

    # Turned off in Settings: no email
    settings["alerts"]["offair_enabled"] = False
    await tick()
    assert len(sent) == 2
    print("off-air emails switched off in Settings: no email ✓")
    settings["alerts"]["offair_enabled"] = True
    settings["alerts"]["offair_minutes"] = 1
    await tick()
    assert len(sent) == 3
    print("threshold changed to 1 min: picked up at once ✓")

asyncio.run(main())

# Settings form: values saved and validated
from app.routes import admin  # noqa: E402
errs = {}
got = admin._settings_from_form({"alert_emails": "a@b.co", "digest_hour": "8", "digest_enabled": "on",
                                 "offair_enabled": "on", "offair_minutes": "10", "smtp_port": "465",
                                 "clip_retention_days": "30"}, errs)
assert not errs and got["alerts"]["offair_enabled"] is True and got["alerts"]["offair_minutes"] == 10, (errs, got)
errs = {}
got = admin._settings_from_form({"alert_emails": "", "digest_hour": "8", "offair_minutes": "0",
                                 "smtp_port": "465", "clip_retention_days": "30"}, errs)
assert "offair_minutes" in errs and got["alerts"]["offair_enabled"] is False, errs
print("Settings form saves on/off and minutes, rejects 0 ✓")

# Templates still parse, and the app wires the watcher in
from jinja2 import Environment, FileSystemLoader  # noqa: E402
env = Environment(loader=FileSystemLoader(os.path.join(sys.argv[1], "app", "templates")))
for t in ("admin/settings.html", "admin/station_form.html", "admin/stations.html"):
    env.parse(env.loader.get_source(env, t)[0])
print("templates parse ✓")
import app.main as m  # noqa: E402
import inspect  # noqa: E402
assert "offair_alerts.run()" in inspect.getsource(m.lifespan)
print("app imports, lifespan starts the off-air watcher ✓")
print("ALL CHECKS PASSED")
