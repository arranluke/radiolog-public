import os
import time

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import (FileResponse, JSONResponse, RedirectResponse, Response,
                               StreamingResponse)
from starlette.concurrency import run_in_threadpool

from .. import clips, config, db, media, recorder_client
from ..features import hooks
from ..security import (JsonBody, check_csrf, current_user, is_admin, require_station, require_user)
from ..templating import render

router = APIRouter()


def visible_stations(user: dict) -> list[dict]:
    rows = db.q("SELECT name, display_name, timezone, enabled FROM stations ORDER BY lower(name)")
    return [r for r in rows if user["stations"] is None or r["name"] in user["stations"]]


@router.get("/")
def home(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    return RedirectResponse("/admin/stations" if is_admin(user) else "/player", 303)


@router.get("/player")
def player(request: Request, station: str = "", date: str = ""):
    user = require_user(request)
    stations = visible_stations(user)
    names = {s["name"] for s in stations}
    if station not in names:
        station = ""
    ctx = {"stations": stations, "station": station, "date": date, "station_tz": None,
           "today": None, "tz_offset_min": 0}
    if station:
        tz = media.station_tz(station)
        today = media.local_today(tz)
        d = media.parse_date(date)
        if not d:
            return RedirectResponse(f"/player?station={station}&date={today}", 303)
        start, _ = media.day_bounds(tz, d)
        ctx.update(date=d.isoformat(), station_tz=tz.key, today=today,
                   tz_offset_min=int(start.utcoffset().total_seconds() // 60))
        extra = hooks.player_context(station)
        ctx.update(**extra, page_extras=extra)
    return render(request, "player.html", **ctx)


# ------------------------------------------------------------------ JSON API

def _station_day(request: Request, station: str, date: str):
    user = require_user(request)
    if not media.STATION_RE.match(station or ""):
        return None, None, None
    require_station(user, station)
    d = media.parse_date(date)
    if not d:
        return None, None, None
    return user, d, media.station_tz(station)


@router.get("/api/stations")
def api_stations(request: Request):
    user = require_user(request)
    return [s["name"] for s in visible_stations(user)]


@router.get("/api/timezone")
def api_timezone(request: Request, station: str = ""):
    user = require_user(request)
    if not media.STATION_RE.match(station):
        return {"timezone": "Europe/London"}
    require_station(user, station)
    return {"timezone": media.station_tz(station).key}


@router.get("/api/playlist")
def api_playlist(request: Request, station: str = "", date: str = ""):
    user, d, tz = _station_day(request, station, date)
    if not d:
        return []
    return media.segments_for_day(station, d, tz)


@router.get("/api/silence")
def api_silence(request: Request, station: str = "", date: str = ""):
    user, d, tz = _station_day(request, station, date)
    if not d:
        return []
    start, end = media.day_bounds(tz, d)
    rows = db.q(
        "SELECT start_utc, end_utc, level_db FROM silence_events WHERE station = %s "
        "AND start_utc < %s AND coalesce(end_utc, now()) >= %s ORDER BY start_utc",
        (station, end, start))
    return [{"start": media.iso_z(r["start_utc"]), "end": media.iso_z(r["end_utc"]),
             "level": r["level_db"]} for r in rows]


@router.get("/api/metadata")
def api_metadata(request: Request, station: str = "", date: str = ""):
    user, d, tz = _station_day(request, station, date)
    if not d:
        return []
    start, end = media.day_bounds(tz, d)
    rows = db.q(f"SELECT t.ts, t.title, {hooks.song_cols('t')} FROM tracks t {hooks.song_join('t')} "
                "WHERE t.station = %s AND t.ts >= %s AND t.ts < %s ORDER BY t.ts", (station, start, end))
    out = []
    for r in rows:
        ev = {"timestamp": media.iso_z(r["ts"]), "title": r["title"]}
        if r["song_title"]:  # matched on Spotify: clean artist/title for the page and lock screen
            ev["song"] = {"artist": r["song_artist"], "title": r["song_title"], "album": r["song_album"]}
        if r["song_image"]:
            ev["spotify"] = {"image": r["song_image"], **({"album": r["song_album"]} if r["song_album"] else {})}
        out.append(ev)
    return out


@router.post("/api/clips")
def api_clip_create(request: Request, body: JsonBody):
    user = require_user(request)
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    station = str(body.get("station", ""))
    if not media.STATION_RE.match(station):
        return JSONResponse({"ok": False, "message": "Invalid station"}, 400)
    require_station(user, station)
    try:
        job = clips.create(user, station, str(body.get("date", "")), str(body.get("start", "")),
                           str(body.get("end", "")), str(body.get("notify_email", "")),
                           config.PUBLIC_URL or str(request.base_url))
    except clips.ClipError as e:
        return JSONResponse({"ok": False, "message": str(e)}, 400)
    return {"ok": True, "job": job["id"]}


@router.get("/api/clips/{clip_id}")
def api_clip_status(request: Request, clip_id: str):
    user = require_user(request)
    row = db.one("SELECT * FROM clips WHERE id = %s", (clip_id,))
    if not row:
        return JSONResponse({"status": "error", "message": "Job not found"}, 404)
    require_station(user, row["station"])
    return {"status": row["status"], "message": row["message"], "size": row["size_bytes"],
            "url": f"/c/{row['id']}"}


# ------------------------------------------------------------------ files

def _locate_recording(request: Request, rel: str):
    """Auth and lookup (blocking: database). Returns a Response to send as
    is, or (local path, remote URL, media type, Cache-Control)."""
    user = require_user(request)
    m = media.REL_RE.match(rel)
    if not m:
        return Response(status_code=404)
    require_station(user, m.group(1))
    path = media.find_file(rel)
    url  = None if path else media.remote_url(rel)
    if not path and not url:
        return Response(status_code=404)

    state = media.segment_state(rel)
    if state is None:  # not indexed — treat recently-written files as live
        state = ("recording" if not path or time.time() - os.path.getmtime(path) < 120
                 else "final")
    # Finished segments never change, so the browser can reuse what it has
    # already downloaded (the old player added a random ?cb= to every URL,
    # forcing a full re-download each time). The hour still being recorded
    # is growing, so it's never cached.
    cache = "private, max-age=3600" if state == "final" else "no-store"
    return path, url, media.MIME[m.group(9)], cache


@router.get("/recordings/{rel:path}")
async def recording_file(request: Request, rel: str):
    found = await run_in_threadpool(_locate_recording, request, rel)
    if isinstance(found, Response):
        return found
    path, url, media_type, cache = found
    if path:
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": cache})
    return await _proxy(url, request.headers.get("range"), media_type, cache)


class _UpstreamResponse(StreamingResponse):
    """Streams another recorder's response to the browser, and closes the
    upstream connection however the request ends: finished, the browser
    gone mid-stream, or gone before the first byte. Nothing is left for the
    garbage collector to close later (see recorder_client.open_file)."""

    def __init__(self, upstream: httpx.Response, **kwargs):
        self._upstream = upstream
        super().__init__(upstream.aiter_raw(64 * 1024), **kwargs)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._upstream.aclose()


async def _proxy(url: str, range_header: str | None, media_type: str, cache: str) -> Response:
    """Pass on a recording from another recorder's disk, Range and all, so
    seeking works the same as for local files."""
    try:
        upstream = await recorder_client.open_file(url, range_header)
    except Exception as e:
        print(f"[FILES] {url}: {e}")
        return Response(status_code=502)
    if upstream.status_code not in (200, 206, 416):
        await upstream.aclose()
        return Response(status_code=404 if upstream.status_code == 404 else 502)

    headers = {k: upstream.headers[k] for k in
               ("content-length", "content-range", "accept-ranges", "last-modified")
               if k in upstream.headers}
    headers["Cache-Control"] = cache
    return _UpstreamResponse(upstream, status_code=upstream.status_code,
                             media_type=media_type, headers=headers)


@router.get("/c/{clip_id}")
def clip_file(request: Request, clip_id: str, download: int = 0):
    """Clip downloads work without logging in: the 128-bit id in the link is
    the credential, so clips can be emailed or shared with people who don't
    have an account (as before). They expire with clip retention."""
    row = db.one("SELECT * FROM clips WHERE id = %s AND status = 'done'", (clip_id,))
    path = media.abs_path(row["rel_path"]) if row and row["rel_path"] else None
    if not path or not os.path.isfile(path):
        return Response("Clip not found or expired.", status_code=404, media_type="text/plain")
    name = f"{row['station']}-{row['local_date']}-{row['start_hms'].replace(':', '')}.mp3"
    return FileResponse(path, media_type="audio/mpeg",
                        filename=name,
                        content_disposition_type="attachment" if download else "inline",
                        headers={"Cache-Control": "private, max-age=86400"})
