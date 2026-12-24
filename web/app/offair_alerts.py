"""Emails when a station has been off air for a while, and again when it's back.

Uses the same off-air list as the "Right now" panel on the Gaps page: the
recorder puts a station in the radiolog:live:offair hash, with the time audio
stopped arriving, about 12 seconds after its stream drops. Nothing here
touches the recorder; this only reads that hash.

- A station that has been on the list for `offair_minutes` (Settings, default
  1), counted from when audio stopped (the same clock the Gaps page shows),
  gets one "off air" email.
- When it has been off the list for RECOVER_AFTER seconds, a "back on air"
  email follows. The wait rides out a recorder restart, which clears the
  list and re-adds stations that are still down a few seconds later, so a
  restart mid-outage doesn't send a false "back" and a second "off air".
- Stations with alert emails turned off are left out (the same per-station
  switch as silence emails). Recipients and SMTP are the Settings page's.
- If the recorder isn't reporting (no heartbeat), nothing is decided: the
  list can't be trusted either way while it's down.

Every web worker runs this, on every node, but only the one holding a short
Redis lease does the checking, so each alert goes out once. What's been
sent is kept in Redis, so a worker restart or a lease hand-over neither
repeats an alert nor loses the "back on air" email.
"""

import asyncio
import html
import json
import os
import socket
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from starlette.concurrency import run_in_threadpool

from . import config, db, mailer, media
from .routes import live

CHECK_EVERY   = 5    # seconds between looks at the off-air list
LEASE_SECS    = 20   # the checking worker renews this every pass
RECOVER_AFTER = 30   # seconds off the list before "back on air" is sent
RETRY_AFTER   = 60   # seconds before retrying an email that failed

LEASE   = "radiolog:notify:offair:lease"
ALERTED = "radiolog:notify:offair"  # station -> {"since": ISO, "sent": ISO}

# Take the lease if it's free, renew it if it's ours.
_LEASE_LUA = """
local v = redis.call('get', KEYS[1])
if v == ARGV[1] then redis.call('expire', KEYS[1], ARGV[2]) return 1 end
if not v then redis.call('set', KEYS[1], ARGV[1], 'EX', ARGV[2]) return 1 end
return 0
"""


def _parse(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or config.DEFAULT_TZ)
    except Exception:
        return ZoneInfo(config.DEFAULT_TZ)


def _local(dt: datetime, tz: ZoneInfo) -> str:
    return dt.astimezone(tz).strftime("%a %d %b, %H:%M:%S %Z")


def _dur(secs: float) -> str:
    s = max(0, int(secs))
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def _stations() -> dict:
    rows = db.q("SELECT name, display_name, timezone, silence_alerts FROM stations")
    return {r["name"]: r for r in rows}


def _email(subject: str, colour: str, heading: str, rows: list[tuple[str, str]], note: str,
           settings: dict) -> None:
    text = "\n".join(f"{k + ':':<16} {v}" for k, v in rows) + f"\n\n{note}\n"
    cells = "".join(f"<tr><td><b>{html.escape(k)}</b></td><td>{html.escape(v)}</td></tr>"
                    for k, v in rows)
    body = (f'<html><body style="font-family:sans-serif;color:#333">'
            f'<h2 style="color:{colour}">{html.escape(heading)}</h2>'
            f'<table cellpadding="6">{cells}</table>'
            f'<p style="color:#666;font-size:13px">{html.escape(note)}</p></body></html>')
    mailer.send(settings["alerts"]["email"], subject, text, body, smtp=settings["smtp"])


def _send_offair(name: str, st: dict | None, since: datetime, now: datetime, settings: dict):
    st = st or {}
    label, tz = st.get("display_name") or name, _zone(st.get("timezone"))
    _email(f"📡 {label} is off air (no audio for {_dur((now - since).total_seconds())})",
           "#c0392b", "📡 Off air",
           [("Station", label), ("No audio since", _local(since, tz)),
            ("Off air for", _dur((now - since).total_seconds()))],
           "The stream has stopped sending audio, so nothing is being recorded. "
           "Another email will follow when it's back on air. "
           f"It's also on the Gaps page in {config.APP_NAME}.", settings)


def _send_onair(name: str, st: dict | None, since: datetime | None, back: datetime,
                settings: dict):
    st = st or {}
    label, tz = st.get("display_name") or name, _zone(st.get("timezone"))
    rows = [("Station", label)]
    subject = f"✅ {label} is back on air"
    if since:
        took = _dur((back - since).total_seconds())
        subject += f" (off air for {took})"
        rows += [("No audio since", _local(since, tz)), ("Back on air", _local(back, tz)),
                 ("Off air for", took)]
    else:
        rows += [("Back on air", _local(back, tz))]
    _email(subject, "#27ae60", "✅ Back on air", rows,
           "Recording has resumed. The gap is on the station's timeline in the player.",
           settings)


class _Watcher:
    def __init__(self):
        self.gone: dict[str, tuple[float, datetime]] = {}  # alerted, now off the list: since when
        self.retry_at: dict[str, float] = {}               # station -> don't try emailing before
        self.last_error = 0.0

    def _may_try(self, name: str) -> bool:
        return self.retry_at.get(name, 0) <= time.monotonic()

    def _failed(self, name: str, what: str, e: Exception) -> None:
        self.retry_at[name] = time.monotonic() + RETRY_AFTER
        print(f"[OFFAIR] {what} email for {name} failed, retrying in {RETRY_AFTER}s: {e}")

    async def check(self, r) -> None:
        hb, offair, alerted = await asyncio.gather(
            r.get(live.HEARTBEAT), r.hgetall(live.OFFAIR), r.hgetall(ALERTED))
        if not hb:
            self.gone.clear()
            return
        if not offair and not alerted:
            self.gone.clear()
            return

        settings = await run_in_threadpool(db.get_settings)
        a = settings["alerts"]
        can_mail = bool(a.get("email") and settings["smtp"].get("host"))
        enabled = can_mail and a.get("offair_enabled", True) is not False
        try:
            after = max(1, int(a.get("offair_minutes") or 1)) * 60
        except (TypeError, ValueError):
            after = 60
        stations = await run_in_threadpool(_stations)
        now = datetime.now(UTC)

        # Off air long enough: one email per outage
        for name, since_iso in offair.items():
            self.gone.pop(name, None)
            if name in alerted or not enabled:
                continue
            st = stations.get(name)
            if not st or not st["silence_alerts"]:
                continue
            since = _parse(since_iso) or now
            if (now - since).total_seconds() < after or not self._may_try(name):
                continue
            try:
                await run_in_threadpool(_send_offair, name, st, since, now, settings)
            except Exception as e:
                self._failed(name, "Off-air", e)
                continue
            self.retry_at.pop(name, None)
            await r.hset(ALERTED, name, json.dumps({"since": media.iso_z(since),
                                                    "sent": media.iso_z(now)}))
            print(f"[OFFAIR] {name}: off air since {media.iso_z(since)}, email sent")

        # Alerted and now back: "back on air" once it's stayed back for a bit
        for name, raw in alerted.items():
            if name in offair:
                continue
            first, back = self.gone.setdefault(name, (time.monotonic(), now))
            if time.monotonic() - first < RECOVER_AFTER:
                continue
            try:
                since = _parse(json.loads(raw).get("since"))
            except (TypeError, ValueError, AttributeError):
                since = None
            if can_mail:
                if not self._may_try(name):
                    continue
                try:
                    await run_in_threadpool(_send_onair, name, stations.get(name), since, back,
                                            settings)
                except Exception as e:
                    self._failed(name, "Back-on-air", e)
                    continue
            await r.hdel(ALERTED, name)
            self.gone.pop(name, None)
            self.retry_at.pop(name, None)
            print(f"[OFFAIR] {name}: back on air" + (", email sent" if can_mail else ""))


async def run() -> None:
    me = f"{socket.gethostname()}:{os.getpid()}"
    watcher = _Watcher()
    while True:
        await asyncio.sleep(CHECK_EVERY)
        try:
            r = live.redis()
            if not await r.eval(_LEASE_LUA, 1, LEASE, me, LEASE_SECS):
                watcher.gone.clear()
                continue
            await watcher.check(r)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Redis/Postgres down etc. Keep trying, but don't fill the log.
            if time.monotonic() - watcher.last_error > 300:
                watcher.last_error = time.monotonic()
                print(f"[OFFAIR] check failed (will keep trying): {type(e).__name__}: {e}")
