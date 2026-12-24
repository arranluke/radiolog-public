import json
import re
import subprocess
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo, available_timezones

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import config, db, mailer, media
from ..activity import ACTIONS as ACTIVITY_GROUPS, describe
from ..features import hooks
from .. import recorder_client as rec
from ..security import (FormBody, JsonBody, check_csrf, check_form_csrf, hash_password, is_owner,
                        password_problem, require_admin)
from ..templating import _ago, flash, render

router = APIRouter(prefix="/admin")

BITRATES = ["32k", "48k", "64k", "96k", "128k", "160k", "192k", "256k", "320k"]
METADATA_TYPES = [
    ("stream", "From the stream (ICY / tags)"),
    *hooks.METADATA_TYPES,      # these need an API address
    ("copy", "Same as another station"),
    ("none", "None"),
]
TIMEZONES = sorted(available_timezones())
USERNAME_RE = re.compile(r"^[a-z0-9._-]{2,40}$")


def _redirect(url: str):
    return RedirectResponse(url, 303)


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or config.DEFAULT_TZ)
    except Exception:
        return ZoneInfo(config.DEFAULT_TZ)


# ================================================================ live status

# status -> (Bootstrap badge classes, label, sort order). Problems sort first.
STATUS = {
    "offair":   ("danger",    "Off air",     0),
    "silent":   ("danger",    "Silent",      0),
    "stopped":  ("warning",   "Not running", 1),
    "degraded": ("warning",   "Degraded",    2),
    "unknown":  ("secondary", "Unknown",     3),
    "running":  ("success",   "Recording",   4),
    "disabled": ("secondary bg-opacity-25 text-body-secondary", "Stopped", 5),
}
PROBLEMS = ("offair", "silent", "stopped", "degraded", "unknown")


def _back(request: Request, default: str = "/admin/stations") -> str:
    """Where to return after a quick action: the page it came from, if it's ours."""
    ref = request.headers.get("referer") or ""
    path = urlparse(ref)
    if path.netloc and path.netloc != request.url.netloc:
        return default
    return (path.path + (f"?{path.query}" if path.query else "")) if path.path.startswith("/") else default


# Asks the recorders while the page reads the database, instead of after it
_background = ThreadPoolExecutor(max_workers=16, thread_name_prefix="recorders")


def _live_status(names: list[str] | None = None) -> dict:
    """Every station (or just `names`) with its live recording status, plus
    the recorder and Redis health. Shared by the Stations list, its
    auto-refresh and the station page."""
    answer = _background.submit(rec.status)
    where, params = ("WHERE name = ANY(%s)", (names,)) if names else ("", ())
    stations = db.q(f"SELECT * FROM stations {where} ORDER BY lower(name)", params)
    # Each station's newest track, one index lookup per station
    now_playing = {r["station"]: {**r, "label": hooks.label(r)} for r in db.q(
        f"SELECT t.station, t.ts, t.title, {hooks.song_cols('t')} "
        f"FROM (SELECT name FROM stations {where}) s CROSS JOIN LATERAL "
        "(SELECT * FROM tracks WHERE station = s.name AND ts > now() - interval '1 day' "
        f"ORDER BY ts DESC LIMIT 1) t {hooks.song_join('t')}", params)}
    open_silence = {r["station"] for r in db.q(
        "SELECT DISTINCT station FROM silence_events WHERE end_utc IS NULL "
        "AND start_utc > now() - interval '2 days'")}
    silence_24h = {r["station"]: r["n"] for r in db.q(
        "SELECT station, count(*) AS n FROM silence_events "
        "WHERE start_utc > now() - interval '24 hours' GROUP BY station")}

    off_air = rec.off_air()
    ok, st = answer.result()
    live = {s["name"]: s for s in st.get("stations", [])} if ok else {}

    rows = []
    for s in stations:
        l = live.get(s["name"], {})
        if not s["enabled"]:
            status = "disabled"
        elif not ok:
            status = "unknown"
        elif not l:
            status = "stopped"
        elif s["name"] in off_air:
            # Connecting to it, but getting nothing: the recorder's thread is
            # still "running", so this has to come first.
            status = "offair"
        elif l.get("silent") or s["name"] in open_silence:
            status = "silent"
        elif not l.get("running"):
            status = "degraded"
        else:
            status = "running"
        rows.append({"s": s, "live": l, "status": status, "badge": STATUS[status],
                     "off_air_since": media.parse_iso(off_air[s["name"]]) if status == "offair" else None,
                     "np": now_playing.get(s["name"]), "silence_24h": silence_24h.get(s["name"], 0)})
    rows.sort(key=lambda r: (STATUS[r["status"]][2], (r["s"]["display_name"] or r["s"]["name"]).lower()))

    counts = {k: sum(1 for r in rows if r["status"] == k) for k in STATUS}
    counts["attention"] = sum(counts[k] for k in PROBLEMS)
    return {"rows": rows, "counts": counts, "recorder_ok": ok, "recorder": st}


def _health(recorder_ok: bool, recorder: dict, redis_answer: Future) -> dict:
    """Recorder/Redis health, with plain-English problems (empty when all is well).
    redis_answer: rec.redis_status, already running in the background."""
    redis_ok, redis = redis_answer.result()
    nodes = rec.nodes()
    problems = []
    if not recorder_ok:
        problems.append("The recorder isn't responding. " + (recorder.get("message") or "")
                        + " Check the radiolog-recorder container is running and that "
                          "RECORDER_API_TOKEN matches on both containers.")
    elif recorder.get("message"):
        problems.append("A recorder isn't responding: " + recorder["message"]
                        + " If it has stopped, the others take over its stations within a minute.")
    if not redis_ok:
        problems.append("Redis: " + (redis.get("reason") or redis.get("message") or "unavailable") + ".")
    if recorder_ok and (recorder.get("db_write_backlog") or 0) > 100:
        problems.append(f"{recorder['db_write_backlog']} database writes are waiting to be saved. "
                        "Recording is unaffected; they're saved once Postgres is reachable.")
    for n in nodes:
        if not n["alive"] and len(nodes) > 1:
            problems.append(f"Recorder {n['name']} is offline.")
    return {"problems": problems, "redis_ok": redis_ok, "redis": redis, "nodes": nodes}


SLOW_MS = 2000  # a recorder slower than this to answer is flagged (the web app gives up at 5 s)


def _since(secs: float) -> str:
    secs = max(0, int(secs))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return f"{secs}s ago"


def _recorder_health(live: dict, nodes: list[dict]) -> list[dict]:
    """One entry per recorder for the Stations page: whether it's up and
    answering, how quickly, its backlogs, and how its stations are doing."""
    answers = {a["name"]: a for a in live["recorder"].get("recorders", [])}
    info = {n["name"]: n for n in nodes}
    names = list(info) + [a for a in answers if a not in info]
    now, out = time.time(), []
    for name in names:
        n, a = info.get(name), answers.get(name)
        mine = [r for r in live["rows"] if r["live"].get("node") == name]
        writes = (a or {}).get("db_write_backlog") or 0
        if n and not n["alive"]:
            state, colour, label = "offline", "danger", "Offline"
        elif not a or not a["ok"]:
            state, colour, label = "unreachable", "danger", "Not answering"
        elif a["ms"] > SLOW_MS:
            state, colour, label = "slow", "warning", "Slow to answer"
        elif writes > 100:
            state, colour, label = "backlog", "warning", "Database writes waiting"
        else:
            state, colour, label = "ok", "success", "Healthy"
        out.append({
            "name": name, "state": state, "colour": colour, "label": label,
            "pinned_only": bool(n and n.get("pinned_only")),
            "heartbeat": _since(now - n["seen"]) if n else None,
            "ms": a["ms"] if a and a["ok"] else None,
            "message": a.get("message") if a and not a["ok"] else None,
            "recording": len(mine),
            "attention": sum(1 for r in mine if r["status"] in PROBLEMS),
            "pinned": sum(1 for r in live["rows"] if r["s"].get("recorder") == name and r["s"]["enabled"]),
            "db_write_backlog": writes, "finalise_backlog": (a or {}).get("finalise_backlog") or 0,
        })
    return out


@router.get("")
def admin_home(request: Request):
    require_admin(request)
    return _redirect("/admin/stations")


@router.post("/reload")
def reload(request: Request, form: FormBody):
    user = require_admin(request)
    check_form_csrf(request, form)
    level, msg = rec.describe_reload(*rec.reload())
    db.audit(user, "recorder.reload")
    flash(request, msg, level)
    return _redirect(_back(request))


@router.post("/stations/{name}/restart")
def station_restart(request: Request, form: FormBody, name: str):
    user = require_admin(request)
    check_form_csrf(request, form)
    ok, data = rec.restart(name)
    db.audit(user, "station.restart", {"station": name})
    flash(request, f"Restarted {name}." if ok else f"Restart failed: {data.get('message')}",
          "success" if ok else "danger")
    return _redirect(_back(request))


@router.post("/stations/{name}/enable")
@router.post("/stations/{name}/disable")
def station_toggle(request: Request, form: FormBody, name: str):
    user = require_admin(request)
    check_form_csrf(request, form)
    enable = request.url.path.endswith("/enable")
    n = db.ex("UPDATE stations SET enabled = %s, updated_at = now() WHERE name = %s", (enable, name))
    if n:
        db.audit(user, "station.enable" if enable else "station.disable", {"station": name})
        level, msg = rec.describe_reload(*rec.reload())
        copied_by = _copies_of(name)
        if copied_by and not enable:
            level, msg = "warning", (msg + f" Note: {', '.join(copied_by)} copy track info from "
                                     f"{name}, so they won't get new tracks while it's stopped.")
        flash(request, msg, level)
    return _redirect(_back(request))


# ================================================================ stations

@router.get("/stations")
def stations(request: Request):
    require_admin(request)
    redis_answer = _background.submit(rec.redis_status)
    live = _live_status()
    health = _health(live["recorder_ok"], live["recorder"], redis_answer)
    storage = {r["station"]: r for r in db.q(
        "SELECT station, coalesce(sum(size_bytes), 0) AS bytes, coalesce(sum(duration_s), 0) AS secs, "
        "min(start_utc) AS oldest FROM segments GROUP BY station")}
    return render(request, "admin/stations.html", **live, storage=storage,
                  storage_total=sum(r["bytes"] for r in storage.values()),
                  health=health, recorders=_recorder_health(live, health["nodes"]),
                  metadata_labels=dict(METADATA_TYPES))


@router.get("/stations/status.json")
def stations_status_json(request: Request):
    """What the Stations page needs to refresh itself in place."""
    require_admin(request)
    live = _live_status()
    out = {}
    for r in live["rows"]:
        np = r["np"]
        out[r["s"]["name"]] = {
            "status": r["status"], "badge": r["badge"][0], "label": r["badge"][1],
            "node": r["live"].get("node"), "handing_over": bool(r["live"].get("handing_over")),
            "last_seen": _ago(r["live"].get("last_seen")) if r["live"].get("last_seen") else "—",
            "np_title": np["label"] if np else None, "np_ago": _ago(np["ts"]) if np else None,
            "silence_24h": r["silence_24h"],
        }
    return JSONResponse({"ok": live["recorder_ok"], "counts": live["counts"], "stations": out,
                         "recorders": _recorder_health(live, rec.nodes())})


def _copy_sources(exclude: str | None = None) -> list[dict]:
    """Stations another can copy track info from: ones with their own source
    (no chains — copying a copy — and nothing from stations with none)."""
    return [r for r in db.q("SELECT name, display_name, metadata_type, enabled FROM stations "
                            "WHERE metadata_type NOT IN ('copy', 'none') ORDER BY lower(name)")
            if r["name"] != exclude]


def _copies_of(name: str) -> list[str]:
    return [r["name"] for r in db.q("SELECT name FROM stations WHERE metadata_type = 'copy' "
                                    "AND metadata_source = %s ORDER BY name", (name,))]


def _station_form_ctx(**extra):
    s = extra.get("s") or {}
    known = {n["name"]: n for n in rec.nodes()}
    if s.get("recorder") and s["recorder"] not in known:  # pinned to one not seen lately
        known[s["recorder"]] = {"name": s["recorder"], "alive": False}
    return {"bitrates": BITRATES, "metadata_types": METADATA_TYPES,
            "url_types": [t for t, _ in hooks.METADATA_TYPES], "timezones": TIMEZONES,
            "recorders": sorted(known.values(), key=lambda n: n["name"]),
            "copy_sources": _copy_sources(exclude=s.get("name") or None),
            "copied_by": _copies_of(s["name"]) if s.get("name") and not extra.get("is_new") else [],
            **extra}


def _parse_station(form, is_new: bool) -> tuple[dict, dict[str, str]]:
    f = {k: (form.get(k) or "").strip() for k in
         ("name", "display_name", "url", "bitrate", "retention_days", "timezone",
          "metadata_type", "metadata_url", "metadata_source", "notes", "recorder")}
    f["pls"] = form.get("pls") == "on"
    f["silence_alerts"] = form.get("silence_alerts") == "on"
    f["enabled"] = form.get("enabled") == "on"
    f.update(hooks.parse_station(form))
    errors: dict[str, str] = {}
    if f["recorder"] and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", f["recorder"]):
        errors["recorder"] = "Pick a recorder from the list."

    if is_new:
        if not media.STATION_RE.match(f["name"]):
            errors["name"] = "Letters, numbers, - and _ only (it becomes the folder name)."
        elif db.one("SELECT 1 FROM stations WHERE lower(name) = lower(%s)", (f["name"],)):
            errors["name"] = "A station with this name already exists."
    u = urlparse(f["url"])
    if u.scheme not in ("http", "https") or not u.netloc:
        errors["url"] = "Enter a full http:// or https:// stream URL."
    if f["bitrate"] not in BITRATES:
        errors["bitrate"] = "Choose a bitrate."
    try:
        f["retention_days"] = int(f["retention_days"])
        if not 1 <= f["retention_days"] <= 3650:
            raise ValueError
    except ValueError:
        errors["retention_days"] = "Whole number of days between 1 and 3650."
    if f["timezone"] not in TIMEZONES:
        errors["timezone"] = "Choose a timezone from the list."
    if f["metadata_type"] not in dict(METADATA_TYPES):
        errors["metadata_type"] = "Choose a metadata source."
    if f["metadata_type"] in dict(hooks.METADATA_TYPES):
        mu = urlparse(f["metadata_url"])
        if mu.scheme not in ("http", "https") or not mu.netloc:
            errors["metadata_url"] = "This metadata source needs its API URL."
    else:
        f["metadata_url"] = ""
    if f["metadata_type"] == "copy":
        src = db.one("SELECT name, metadata_type FROM stations WHERE name = %s", (f["metadata_source"],))
        if not src:
            errors["metadata_source"] = "Choose the station to copy track info from."
        elif src["name"] == f["name"]:
            errors["metadata_source"] = "A station can't copy itself."
        elif src["metadata_type"] in ("copy", "none"):
            errors["metadata_source"] = (f"{src['name']} doesn't have its own track info "
                                         "(it's set to copy or none). Choose another station.")
    else:
        f["metadata_source"] = ""
    return f, errors


def _backfill_copy(station: str, source: str, retention_days: int) -> int:
    """Fill a copying station's past track history from its source, going
    back as far as the copying station keeps recordings."""
    return db.ex("INSERT INTO tracks (station, ts, title, spotify) "
                 "SELECT %s, ts, title, spotify FROM tracks "
                 "WHERE station = %s AND ts > now() - make_interval(days => %s) "
                 "ON CONFLICT (station, ts) DO NOTHING", (station, source, retention_days))


BULK_ACTIONS = {
    "alerts_on":  "Turned silence emails on",
    "alerts_off": "Turned silence emails off",
    "enable":     "Started recording",
    "disable":    "Stopped recording",
    "delete":     "Deleted",
}


@router.post("/stations/bulk")
def stations_bulk(request: Request, form: FormBody):
    """Apply one action to several stations, then sync the recorder once."""
    user = require_admin(request)
    check_form_csrf(request, form)
    action = form.get("action")
    wanted = {n for n in form.getlist("names") if media.STATION_RE.match(n)}
    if action not in BULK_ACTIONS or not wanted:
        flash(request, "Tick at least one station, then choose what to do.", "warning")
        return _redirect("/admin/stations")
    names = [r["name"] for r in db.q("SELECT name FROM stations WHERE name = ANY(%s) ORDER BY lower(name)",
                                     (list(wanted),))]
    notes: list[str] = []
    warn = False

    if action in ("alerts_on", "alerts_off"):
        db.ex("UPDATE stations SET silence_alerts = %s, updated_at = now() WHERE name = ANY(%s)",
              (action == "alerts_on", names))
    elif action in ("enable", "disable"):
        db.ex("UPDATE stations SET enabled = %s, updated_at = now() WHERE name = ANY(%s)",
              (action == "enable", names))
        if action == "disable":
            orphaned = [c for n in names for c in _copies_of(n) if c not in names]
            if orphaned:
                warn = True
                notes.append(f"{', '.join(sorted(set(orphaned)))} copy track info from a stopped "
                             "station, so they won't get new tracks until it's started again.")
    elif action == "delete":
        # Keep stations that others (outside this selection) copy track info from
        blocked = {n: [c for c in _copies_of(n) if c not in names] for n in names}
        blocked = {n: cs for n, cs in blocked.items() if cs}
        names = [n for n in names if n not in blocked]
        if names:
            db.ex("DELETE FROM user_stations WHERE station = ANY(%s)", (names,))
            db.ex("DELETE FROM stations WHERE name = ANY(%s)", (names,))
            notes.append("Their recordings are still on disk.")
        for n, cs in blocked.items():
            warn = True
            notes.append(f"Kept {n}: {', '.join(cs)} copy track info from it.")

    if names:
        db.audit(user, f"station.bulk.{action}", {"stations": names})
    level, msg = rec.describe_reload(*rec.reload()) if names else ("warning", "")
    summary = (f"{BULK_ACTIONS[action]} for {len(names)} station{'s' if len(names) != 1 else ''}."
               if names else "Nothing was changed.")
    flash(request, " ".join(x for x in [summary, *notes, msg] if x),
          "warning" if warn or not names else level)
    return _redirect("/admin/stations")


@router.get("/stations/new")
def station_new(request: Request):
    require_admin(request)
    blank = {"name": "", "display_name": "", "url": "", "bitrate": "96k", "retention_days": 7,
             "timezone": "Europe/London", "metadata_type": "stream", "metadata_url": "", "metadata_source": "",
             "pls": False, "silence_alerts": True, "enabled": True, "notes": "",
             "recorder": "", **hooks.STATION_DEFAULTS}
    return render(request, "admin/station_form.html", **_station_form_ctx(s=blank, is_new=True, errors={}))


@router.post("/stations/new")
def station_create(request: Request, form: FormBody):
    user = require_admin(request)
    check_form_csrf(request, form)
    f, errors = _parse_station(form, is_new=True)
    if errors:
        return render(request, "admin/station_form.html", 400,
                      **_station_form_ctx(s=f, is_new=True, errors=errors))
    db.ex("""INSERT INTO stations (name, display_name, url, pls, bitrate, retention_days, timezone,
             metadata_type, metadata_url, metadata_source, silence_alerts, enabled, notes, recorder)
             VALUES (%(name)s, %(display_name)s, %(url)s, %(pls)s, %(bitrate)s, %(retention_days)s,
             %(timezone)s, %(metadata_type)s, %(metadata_url)s, %(metadata_source)s, %(silence_alerts)s,
             %(enabled)s, %(notes)s, %(recorder)s)""",
          {**f, "display_name": f["display_name"] or None, "recorder": f["recorder"] or None,
                             "metadata_url": f["metadata_url"] or None,
                             "metadata_source": f["metadata_source"] or None, "notes": f["notes"] or None})
    hooks.save_station(f["name"], f)
    db.audit(user, "station.create", {"station": f["name"], "url": f["url"]})
    filled = ""
    if f["metadata_type"] == "copy" and form.get("backfill") == "on":
        n = _backfill_copy(f["name"], f["metadata_source"], f["retention_days"])
        filled = f" Copied {n} past tracks from {f['metadata_source']}."
    level, msg = rec.describe_reload(*rec.reload())
    flash(request, f"Added {f['name']}.{filled} {msg}", level)
    sid = db.one("SELECT id FROM stations WHERE name = %s", (f["name"],))
    return _redirect(f"/admin/stations/{sid['id']}" if sid else "/admin/stations")


@router.get("/stations/{sid}/edit")
def station_edit(request: Request, sid: int):
    require_admin(request)
    s = db.one("SELECT * FROM stations WHERE id = %s", (sid,))
    if not s:
        return _redirect("/admin/stations")
    return render(request, "admin/station_form.html", **_station_form_ctx(s=s, is_new=False, errors={}))


@router.post("/stations/{sid}/edit")
def station_update(request: Request, form: FormBody, sid: int):
    user = require_admin(request)
    check_form_csrf(request, form)
    s = db.one("SELECT * FROM stations WHERE id = %s", (sid,))
    if not s:
        return _redirect("/admin/stations")
    f, errors = _parse_station(form, is_new=False)
    f["name"], f["id"] = s["name"], sid  # the name is the folder name: never renamed
    if f["metadata_type"] == "copy" and f["metadata_source"] == s["name"]:
        errors["metadata_source"] = "A station can't copy itself."
    copied_by = _copies_of(s["name"])
    if copied_by and f["metadata_type"] in ("copy", "none"):
        errors["metadata_type"] = (f"{', '.join(copied_by)} copy track info from this station, "
                                   "so it needs its own source. Change those first.")
    if errors:
        return render(request, "admin/station_form.html", 400,
                      **_station_form_ctx(s=f, is_new=False, errors=errors))
    db.ex("""UPDATE stations SET display_name = %(display_name)s, url = %(url)s, pls = %(pls)s,
             bitrate = %(bitrate)s, retention_days = %(retention_days)s, timezone = %(timezone)s,
             metadata_type = %(metadata_type)s, metadata_url = %(metadata_url)s,
             metadata_source = %(metadata_source)s,
             silence_alerts = %(silence_alerts)s, enabled = %(enabled)s,
             notes = %(notes)s, recorder = %(recorder)s,
             updated_at = now() WHERE id = %(id)s""",
          {**f, "display_name": f["display_name"] or None, "recorder": f["recorder"] or None,
           "metadata_url": f["metadata_url"] or None,
           "metadata_source": f["metadata_source"] or None, "notes": f["notes"] or None})
    changed = {k: [str(s[k] or ""), str(f[k] or "")] for k in f
               if k in s and k != "id" and (s[k] or "") != (f[k] or "")}
    hooks.save_station(s["name"], f, changed)
    db.audit(user, "station.update", {"station": s["name"], "changed": changed})
    filled = ""
    if f["metadata_type"] == "copy" and form.get("backfill") == "on":
        n = _backfill_copy(s["name"], f["metadata_source"], f["retention_days"])
        filled = f" Copied {n} past tracks from {f['metadata_source']}."
    level, msg = rec.describe_reload(*rec.reload())
    flash(request, f"Saved {s['name']}.{filled} {msg}", level)
    return _redirect(f"/admin/stations/{sid}")


@router.post("/stations/{sid}/delete")
def station_delete(request: Request, form: FormBody, sid: int):
    user = require_admin(request)
    check_form_csrf(request, form)
    s = db.one("SELECT name FROM stations WHERE id = %s", (sid,))
    if s:
        copied_by = _copies_of(s["name"])
        if copied_by:
            flash(request, f"{', '.join(copied_by)} copy track info from {s['name']}. "
                           "Point them at another station (or set them to None) before deleting it.",
                  "danger")
            return _redirect(f"/admin/stations/{sid}")
        db.ex("DELETE FROM stations WHERE id = %s", (sid,))
        db.ex("DELETE FROM user_stations WHERE station = %s", (s["name"],))
        db.audit(user, "station.delete", {"station": s["name"]})
        level, msg = rec.describe_reload(*rec.reload())
        flash(request, f"Deleted {s['name']}. Its recordings are still on disk "
                       f"(recordings/{s['name']}) — remove them manually if no longer needed. {msg}",
              level)
    return _redirect("/admin/stations")


@router.post("/stations/test")
def station_test(request: Request, body: JsonBody):
    """Probe a stream URL from the server so you know it works before saving."""
    require_admin(request)
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    url = str(body.get("url", "")).strip()
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        return JSONResponse({"ok": False, "message": "Enter a full http(s) URL first."})

    target = url
    if body.get("pls") or u.path.lower().endswith(".pls") or ".pls?" in url.lower():
        try:
            import httpx
            text = httpx.get(url, timeout=10, follow_redirects=True).text
            m = re.search(r"^File1=(.+)$", text, re.M | re.I)
            if not m:
                return JSONResponse({"ok": False, "message": "PLS file has no File1= entry."})
            target = m.group(1).strip()
        except Exception as e:
            return JSONResponse({"ok": False, "message": f"Could not fetch PLS: {e}"})
        t = urlparse(target)
        if t.scheme not in ("http", "https") or not t.netloc:
            return JSONResponse({"ok": False,
                                 "message": "The PLS file points to something that isn't an http(s) stream."})

    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-rw_timeout", "10000000",
             # network protocols only (HLS playlists included): never local files
             "-protocol_whitelist", "http,https,tcp,tls,crypto,httpproxy",
             "-show_entries", "stream=codec_name,sample_rate,channels,bit_rate:format=bit_rate:"
             "format_tags=icy-name,icy-br,StreamTitle,title,artist",
             "-of", "json", target],
            capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return JSONResponse({"ok": False, "message": "Timed out connecting to the stream."})
    if res.returncode != 0:
        # Drop ffmpeg's "[tcp @ 0x…]" prefixes; keep the last meaningful line.
        lines = [re.sub(r"^\[[^\]]+\]\s*", "", ln).strip() for ln in res.stderr.splitlines()]
        lines = [ln for ln in lines if ln]
        return JSONResponse({"ok": False, "message": "Couldn't open the stream: " +
                             (lines[0] if lines else "no response")[:200]})
    info = json.loads(res.stdout or "{}")
    st = (info.get("streams") or [{}])[0]
    tags = (info.get("format") or {}).get("tags") or {}
    br = st.get("bit_rate") or (info.get("format") or {}).get("bit_rate")
    return JSONResponse({
        "ok": True,
        "codec": st.get("codec_name"), "sample_rate": st.get("sample_rate"),
        "channels": st.get("channels"),
        "bitrate_k": round(int(br) / 1000) if br and str(br).isdigit() else tags.get("icy-br"),
        "name": tags.get("icy-name"),
        "now_playing": tags.get("StreamTitle") or " - ".join(
            x for x in (tags.get("artist"), tags.get("title")) if x) or None,
        "resolved_url": target if target != url else None,
    })


@router.get("/stations/{sid}")
def station_detail(request: Request, sid: int):
    """Everything about one station on one page."""
    require_admin(request)
    s = db.one("SELECT * FROM stations WHERE id = %s", (sid,))
    if not s:
        flash(request, "That station no longer exists.", "warning")
        return _redirect("/admin/stations")
    name = s["name"]
    redis_answer = _background.submit(rec.redis_status)
    live = _live_status([name])
    row = live["rows"][0]
    tz = _zone(s["timezone"])
    now = datetime.now(UTC)

    def player_url(ts: datetime) -> str:
        return "/player?" + urlencode({"station": name, "date": ts.astimezone(tz).strftime("%Y-%m-%d"),
                                       "at": media.iso_z(ts)})

    tracks = db.q(f"SELECT t.ts, t.title, {hooks.song_cols('t')} FROM tracks t {hooks.song_join('t')} "
                  "WHERE t.station = %s ORDER BY t.ts DESC LIMIT 12", (name,))
    for t in tracks:
        t["label"] = hooks.label(t)
        t["local"] = t["ts"].astimezone(tz)
        t["listen_url"] = player_url(t["ts"])

    eff_end = ("CASE WHEN end_utc IS NULL AND start_utc < now() - interval '1 day' "
               "THEN start_utc ELSE coalesce(end_utc, now()) END")
    sil_stats = db.one(
        f"SELECT count(*) FILTER (WHERE start_utc > now() - interval '24 hours') AS n24, "
        f"  coalesce(sum(extract(epoch FROM ({eff_end}) - start_utc)) "
        f"    FILTER (WHERE start_utc > now() - interval '24 hours'), 0) AS secs24, "
        f"  count(*) AS n7, coalesce(sum(extract(epoch FROM ({eff_end}) - start_utc)), 0) AS secs7 "
        f"FROM silence_events WHERE station = %s AND start_utc > now() - interval '7 days'", (name,))
    silences = db.q("SELECT start_utc, end_utc FROM silence_events WHERE station = %s "
                    "AND start_utc > now() - interval '7 days' ORDER BY start_utc DESC LIMIT 8", (name,))
    for e in silences:
        stale = e["end_utc"] is None and now - e["start_utc"] > timedelta(days=1)
        e["ongoing"] = e["end_utc"] is None and not stale
        e["secs"] = None if stale else int(((e["end_utc"] or now) - e["start_utc"]).total_seconds())
        e["local"] = e["start_utc"].astimezone(tz)
        e["listen_url"] = player_url(e["start_utc"] - timedelta(seconds=10))

    rec_stats = db.one("SELECT count(*) AS files, coalesce(sum(size_bytes), 0) AS bytes, "
                       "coalesce(sum(duration_s), 0) AS secs, min(start_utc) AS oldest "
                       "FROM segments WHERE station = %s", (name,))

    # Last 24 hours, hour by hour (station time): how much of each was recorded
    this_hour = now.astimezone(tz).replace(minute=0, second=0, microsecond=0)
    first = this_hour - timedelta(hours=23)
    segs = db.q("SELECT start_utc, coalesce(end_utc, now()) AS end_utc FROM segments "
                "WHERE station = %s AND coalesce(end_utc, now()) > %s AND start_utc < now()",
                (name, first))
    hours = []
    for i in range(24):
        h0 = first + timedelta(hours=i)
        h1 = min(h0 + timedelta(hours=1), now)
        span = max((h1 - h0).total_seconds(), 1)
        got = sum(max(0, (min(g["end_utc"], h1) - max(g["start_utc"], h0)).total_seconds()) for g in segs)
        frac = min(got / span, 1)
        state = "full" if frac >= .97 else "partial" if frac > 0 else "none"
        hours.append({"label": h0.strftime("%H:00"), "frac": frac, "state": state,
                      "url": player_url(h0), "current": i == 23})

    viewers = db.q("SELECT username FROM users WHERE role = 'viewer' AND active AND (all_stations "
                   "OR id IN (SELECT user_id FROM user_stations WHERE station = %s)) ORDER BY username",
                   (name,))
    activity = db.q("SELECT * FROM audit_log WHERE detail->>'station' = %s "
                    "OR (jsonb_typeof(detail->'stations') = 'array' AND detail->'stations' ? %s) "
                    "ORDER BY at DESC LIMIT 8", (name, name))
    source = (db.one("SELECT id, name, display_name, enabled FROM stations WHERE name = %s",
                     (s["metadata_source"],)) if s["metadata_type"] == "copy" else None)
    copied_by = db.q("SELECT id, name, display_name FROM stations WHERE metadata_type = 'copy' "
                     "AND metadata_source = %s ORDER BY lower(name)", (name,))

    return render(request, "admin/station.html", s=s, r=row, tz=tz, tracks=tracks,
                  sil=sil_stats, silences=silences, rec_stats=rec_stats, hours=hours,
                  viewers=viewers, activity=[describe(a) for a in activity],
                  source=source, copied_by=copied_by,
                  **hooks.station_context(request, s),
                  health=_health(live["recorder_ok"], live["recorder"], redis_answer),
                  metadata_labels=dict(METADATA_TYPES),
                  local_now=now.astimezone(tz))


# ================================================================ users

@router.get("/users")
def users(request: Request):
    require_admin(request)
    rows = db.q("SELECT u.*, coalesce(array_agg(us.station ORDER BY us.station) "
                "FILTER (WHERE us.station IS NOT NULL), '{}') AS station_list "
                "FROM users u LEFT JOIN user_stations us ON us.user_id = u.id "
                "GROUP BY u.id ORDER BY u.username")
    return render(request, "admin/users.html", users=rows, tab="users")


def _all_station_names() -> list[dict]:
    return db.q("SELECT name, display_name FROM stations ORDER BY lower(coalesce(display_name, name))")


def _owner_count(exclude_id: int | None = None) -> int:
    return db.one("SELECT count(*) AS n FROM users WHERE role = 'owner' AND active "
                  "AND id <> coalesce(%s, -1)", (exclude_id,))["n"]


def _roles_for(actor: dict) -> list[str]:
    """Only an owner can make someone an owner."""
    return ["viewer", "admin", "owner"] if is_owner(actor) else ["viewer", "admin"]


def _protected(actor: dict, target: dict) -> bool:
    """Owners can't be changed by anyone but an owner."""
    return target["role"] == "owner" and not is_owner(actor)


@router.get("/users/new")
def user_new(request: Request):
    require_admin(request)
    blank = {"username": "", "role": "viewer", "all_stations": True, "active": True}
    return render(request, "admin/user_form.html", u=blank, is_new=True, errors={},
                  station_names=_all_station_names(), selected=set(),
                  roles=_roles_for(require_admin(request)))


@router.get("/users/{uid}/edit")
def user_edit(request: Request, uid: int):
    actor = require_admin(request)
    u = db.one("SELECT * FROM users WHERE id = %s", (uid,))
    if not u:
        return _redirect("/admin/users")
    if _protected(actor, u):
        flash(request, f"{u['username']} is an owner. Only an owner can change their account.", "warning")
        return _redirect("/admin/users")
    selected = {r["station"] for r in db.q("SELECT station FROM user_stations WHERE user_id = %s", (uid,))}
    return render(request, "admin/user_form.html", u=u, is_new=False, errors={},
                  station_names=_all_station_names(), selected=selected, roles=_roles_for(actor))


@router.post("/users/new")
@router.post("/users/{uid}/edit")
def user_save(request: Request, form: FormBody, uid: int | None = None):
    admin = require_admin(request)
    check_form_csrf(request, form)
    is_new = uid is None
    existing = None if is_new else db.one("SELECT * FROM users WHERE id = %s", (uid,))
    if not is_new and not existing:
        return _redirect("/admin/users")
    if existing and _protected(admin, existing):
        flash(request, f"{existing['username']} is an owner. Only an owner can change their account.", "danger")
        return _redirect("/admin/users")

    f = {
        "username": (form.get("username") or "").strip().lower() if is_new else existing["username"],
        "role": form.get("role") or "viewer",
        "all_stations": form.get("all_stations") == "on",
        "active": form.get("active") == "on",
    }
    selected = {s for s in form.getlist("stations") if media.STATION_RE.match(s)}
    password = form.get("password") or ""
    errors: dict[str, str] = {}

    if f["role"] not in _roles_for(admin):
        errors["role"] = ("Only an owner can make someone an owner." if f["role"] == "owner"
                          else "Choose a role.")
        f["role"] = existing["role"] if existing else "viewer"
    if is_new:
        if not USERNAME_RE.match(f["username"]):
            errors["username"] = "2–40 characters: lowercase letters, numbers, . _ -"
        elif db.one("SELECT 1 FROM users WHERE username = %s", (f["username"],)):
            errors["username"] = "That username is taken."
    if is_new or password:
        problem = password_problem(password)
        if problem:
            errors["password"] = problem
    if not is_new and existing["role"] == "owner" and (f["role"] != "owner" or not f["active"]) \
            and _owner_count(exclude_id=uid) == 0:
        errors["role"] = "This is the only owner, so it can't be demoted or deactivated. Make someone else an owner first."
    if not is_new and uid == admin["id"] and not f["active"]:
        errors["active"] = "You can't deactivate your own account."

    if errors:
        return render(request, "admin/user_form.html", 400, u={**(existing or {}), **f},
                      is_new=is_new, errors=errors, station_names=_all_station_names(),
                      selected=selected, roles=_roles_for(admin))

    if is_new:
        uid = db.one("INSERT INTO users (username, password_hash, role, all_stations, active) "
                     "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                     (f["username"], hash_password(password), f["role"], f["all_stations"],
                      f["active"]))["id"]
    else:
        db.ex("UPDATE users SET role = %s, all_stations = %s, active = %s WHERE id = %s",
              (f["role"], f["all_stations"], f["active"], uid))
        if password:
            db.ex("UPDATE users SET password_hash = %s WHERE id = %s", (hash_password(password), uid))
    db.ex("DELETE FROM user_stations WHERE user_id = %s", (uid,))
    if not f["all_stations"]:
        for s in selected:
            db.ex("INSERT INTO user_stations (user_id, station) VALUES (%s, %s)", (uid, s))

    db.audit(admin, "user.create" if is_new else "user.update",
             {"username": f["username"], "role": f["role"], "active": f["active"],
              "password_reset": bool(password) and not is_new})
    flash(request, f"{'Created' if is_new else 'Saved'} user {f['username']}.")
    return _redirect("/admin/users")


@router.post("/users/{uid}/delete")
def user_delete(request: Request, form: FormBody, uid: int):
    admin = require_admin(request)
    check_form_csrf(request, form)
    u = db.one("SELECT * FROM users WHERE id = %s", (uid,))
    if not u:
        return _redirect("/admin/users")
    if u["id"] == admin["id"]:
        flash(request, "You can't delete your own account.", "danger")
    elif _protected(admin, u):
        flash(request, f"{u['username']} is an owner. Only an owner can delete them.", "danger")
    elif u["role"] == "owner" and _owner_count(exclude_id=uid) == 0:
        flash(request, "You can't delete the only owner.", "danger")
    else:
        db.ex("DELETE FROM users WHERE id = %s", (uid,))
        db.audit(admin, "user.delete", {"username": u["username"]})
        flash(request, f"Deleted user {u['username']}.")
    return _redirect("/admin/users")


# ================================================================ settings

DIGEST_TZ = config.DEFAULT_TZ  # the daily summary hour is set in UK time


def _settings_for_form() -> dict:
    """Settings as the form shows them. Installs from before the summary
    hour was in UK time stored it in UTC: show it converted."""
    s = db.get_settings()
    a = s["alerts"]
    if not a.get("digest_tz"):
        try:
            utc_hour = datetime.now(UTC).replace(hour=int(a.get("digest_hour", 8)), minute=0)
            a["digest_hour"] = utc_hour.astimezone(ZoneInfo(DIGEST_TZ)).hour
        except (TypeError, ValueError):
            a["digest_hour"] = 8
    return s


def _settings_from_form(form, errors: dict) -> dict:
    emails = [e.strip() for e in re.split(r"[,\s;]+", form.get("alert_emails") or "") if e.strip()]
    bad = [e for e in emails if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", e)]
    if bad:
        errors["alert_emails"] = f"Not valid: {', '.join(bad)}"

    def _int(name, lo, hi, label):
        try:
            v = int(form.get(name) or "")
            if lo <= v <= hi:
                return v
        except ValueError:
            pass
        errors[name] = f"{label} must be between {lo} and {hi}."
        return None

    return {
        "alerts": {"email": emails, "digest_hour": _int("digest_hour", 0, 23, "Summary time"),
                   "digest_tz": DIGEST_TZ, "digest_enabled": form.get("digest_enabled") == "on",
                   "offair_enabled": form.get("offair_enabled") == "on",
                   "offair_minutes": _int("offair_minutes", 1, 1440, "Off-air wait")},
        "smtp": {"host": (form.get("smtp_host") or "").strip(),
                 "port": _int("smtp_port", 1, 65535, "Port"),
                 "username": (form.get("smtp_username") or "").strip(),
                 "from": (form.get("smtp_from") or "").strip(),
                 "tls": form.get("smtp_tls") == "on"},
        "clips": {"retention_days": _int("clip_retention_days", 1, 3650, "Clip retention")},
    }


def _render_settings(request: Request, s: dict, errors: dict, status: int = 200):
    return render(request, "admin/settings.html", status, s=s, errors=errors,
                  smtp_password_set=bool(config.SMTP_PASSWORD), smtp_host_pin=config.SMTP_HOST,
                  digest_tz=DIGEST_TZ,
                  tab="settings")


@router.get("/settings")
def settings(request: Request):
    require_admin(request)
    return _render_settings(request, _settings_for_form(), {})


@router.post("/settings")
def settings_save(request: Request, form: FormBody):
    user = require_admin(request)
    check_form_csrf(request, form)
    errors: dict[str, str] = {}
    new = _settings_from_form(form, errors)
    if errors:
        return _render_settings(request, new, errors, 400)
    for k, v in new.items():
        db.set_setting(k, v)
    db.audit(user, "settings.update", {"alerts": new["alerts"], "smtp_host": new["smtp"]["host"]})
    ok, _ = rec.reload()  # recorder picks up alert/SMTP changes without restarting stations
    flash(request, "Settings saved." + ("" if ok else " (Recorder unreachable — it will pick "
                                                        "these up when it next reloads.)"),
          "success" if ok else "warning")
    return _redirect("/admin/settings")


@router.post("/settings/test-email")
def settings_test_email(request: Request, form: FormBody):
    """Send a test with what's on the form, saved or not, so you can try
    mail settings before saving them."""
    user = require_admin(request)
    check_form_csrf(request, form)
    errors: dict[str, str] = {}
    new = _settings_from_form(form, errors)
    if errors:
        return _render_settings(request, new, errors, 400)
    to = new["alerts"]["email"]
    if not to:
        errors["alert_emails"] = "Add at least one address to send the test to."
        return _render_settings(request, new, errors, 400)
    try:
        mailer.send(to, "RadioLog test email",
                    f"This is a test from the RadioLog admin panel, sent by {user['username']}.",
                    smtp=new["smtp"])
        flash(request, f"Test email sent to {', '.join(to)}. "
                       "Your changes aren't saved yet: press Save settings to keep them.", "success")
    except Exception as e:
        flash(request, f"Test email failed: {e}", "danger")
    # Show the form as it was, unsaved changes included
    return _render_settings(request, new, {})


# ================================================================ activity

@router.get("/activity")
def activity(request: Request, kind: str = "", station: str = ""):
    require_admin(request)
    where, params = [], []
    if kind in ACTIVITY_GROUPS:
        prefixes = ACTIVITY_GROUPS[kind][1]
        where.append("(" + " OR ".join("action LIKE %s" for _ in prefixes) + ")")
        params += [p + "%" for p in prefixes]
    else:
        kind = ""
    if station and media.STATION_RE.match(station):
        where.append("(detail->>'station' = %s OR (jsonb_typeof(detail->'stations') = 'array' "
                     "AND detail->'stations' ? %s))")
        params += [station, station]
    else:
        station = ""
    rows = db.q("SELECT * FROM audit_log " + ("WHERE " + " AND ".join(where) if where else "")
                + " ORDER BY at DESC LIMIT 200", tuple(params))
    return render(request, "admin/activity.html", rows=[describe(r) for r in rows],
                  kind=kind, station=station, groups=ACTIVITY_GROUPS, tab="activity")
