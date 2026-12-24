"""Track search (Metadata > Search): every time a track played, across days
and stations. Shows everything, including titles hidden from the charts."""

import csv
import io
from datetime import timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, StreamingResponse

from .. import config, db, media
from ..features import hooks
from ..security import require_user
from ..templating import render

router = APIRouter()

PERIODS = {"all": ("Everything kept", None),
           "24h": ("Last 24 hours", timedelta(hours=24)),
           "7d": ("Last 7 days", timedelta(days=7)),
           "30d": ("Last 30 days", timedelta(days=30))}
ROW_LIMIT = 500
MAX_TERMS = 8
# A clip of a play runs until the next track started, within these bounds
CLIP_DEFAULT = timedelta(minutes=4)
CLIP_MAX = timedelta(minutes=10)
# ...and at least this long, in case the "next track" was a jingle or the
# same title being re-sent a moment later
CLIP_MIN = timedelta(seconds=30)


def _cell(v: str) -> str:
    """Stop a spreadsheet treating a title that starts with = + - @ as a formula."""
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def _like(term: str) -> str:
    """Escape LIKE wildcards so '%' or '_' in a search are literal."""
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _build(user: dict, q: str, station: str, period: str, title: str, song: str = ""):
    """Shared by the page and the CSV: returns (where-sql, params, context)."""
    stations = db.q("SELECT name, display_name, timezone FROM stations ORDER BY lower(name)")
    if user["stations"] is not None:
        stations = [s for s in stations if s["name"] in user["stations"]]
    visible = [s["name"] for s in stations]
    if station and station not in visible:
        station = ""
    period = period if period in PERIODS else "all"

    terms = [t for t in q.split() if t][:MAX_TERMS]
    where = ["t.station = ANY(%(stations)s)"]
    params: dict = {"stations": [station] if station else visible}
    if title:  # exact title (from the "matching titles" list)
        where.append("lower(t.title) = lower(%(title)s)")
        params["title"] = title
    sf = hooks.song_filter(song) if song else None
    if sf:
        where.append(sf[0])
        params.update(sf[1])
    else:
        song = ""
    for i, term in enumerate(terms):  # every word must appear, in any order: in
        # the station's text, or in the song it's matched to
        also, extra = hooks.search_match(f"t{i}_song", _like(term))
        where.append(f"(t.title ILIKE %(t{i})s{also})")
        params.update({f"t{i}": _like(term)}, **extra)
    if PERIODS[period][1]:
        where.append("t.ts > now() - %(period)s")
        params["period"] = PERIODS[period][1]
    ctx = {"stations": stations, "station": station, "period": period, "q": q, "title": title,
           "info": {s["name"]: s for s in stations}, "searched": bool(terms or title or song),
           "song": song}
    return " AND ".join(where), params, ctx


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or config.DEFAULT_TZ)
    except Exception:
        return ZoneInfo(config.DEFAULT_TZ)


# Each play with the next track's start on the same station (= when it ended)
_PLAYS_SQL = """
    SELECT t.station, t.ts, t.title, t.spotify, {hidden} AS hidden, {song_cols},
           (SELECT n.ts FROM tracks n WHERE n.station = t.station AND n.ts > t.ts
            ORDER BY n.ts LIMIT 1) AS next_ts
    FROM tracks t {song_join} WHERE {where} ORDER BY t.ts DESC LIMIT {limit}
"""


# How many plays per station, and the most-played texts, in one pass over them
_COUNTS_SQL = """
    SELECT * FROM (
        SELECT t.station, t.title, count(*) AS n, min(t.ts) AS first_at, max(t.ts) AS last_at,
               grouping(t.title) = 1 AS is_station,
               row_number() OVER (PARTITION BY grouping(t.title)
                                  ORDER BY count(*) DESC, t.title, t.station) AS place
        FROM tracks t WHERE {where} GROUP BY GROUPING SETS ((t.station), (t.title))) c
    WHERE is_station OR place <= 12 ORDER BY place
"""


def _play(r: dict, info: dict) -> dict:
    st = info.get(r["station"], {})
    tz = _zone(st.get("timezone"))
    local = r["ts"].astimezone(tz)
    end = r["next_ts"] if r["next_ts"] and r["next_ts"] - r["ts"] <= CLIP_MAX else r["ts"] + CLIP_DEFAULT
    end = max(end, r["ts"] + CLIP_MIN)
    base = {"station": r["station"], "date": local.strftime("%Y-%m-%d"), "at": media.iso_z(r["ts"])}
    img = r.get("song_image") or ""
    return {
        "station": r["station"], "label": st.get("display_name") or r["station"],
        "date": local.strftime("%Y-%m-%d"), "weekday": local.strftime("%a"),
        "time": local.strftime("%H:%M:%S"), "tz": local.strftime("%Z"),
        "title": hooks.label(r), "sent_as": r["title"] if hooks.label(r) != r["title"] else None,
        "hidden": r["hidden"],
        "image": img if img.startswith("https://") else "",
        "listen_url": "/player?" + urlencode(base),
        "clip_url": "/player?" + urlencode({**base, "until": media.iso_z(end), "clip": "1"}),
    }


@router.get("/search")
@router.get("/search.csv")
def old_search(request: Request):
    """Search used to live at /search."""
    new = "/metadata" + request.url.path
    return RedirectResponse(new + ("?" + request.url.query if request.url.query else ""), 301)


@router.get("/metadata/search")
def search(request: Request, q: str = "", station: str = "", period: str = "all", title: str = "",
           song: str = "", label: str = ""):
    user = require_user(request)
    q, title = q.strip()[:200], title.strip()[:500]
    where, params, ctx = _build(user, q, station, period, title, song.strip()[:600])
    ctx["song_label"] = label.strip()[:300]
    ctx.update(plays=[], total=0, by_station=[], titles=[], truncated=False, periods=PERIODS,
               row_limit=ROW_LIMIT)
    if ctx["searched"]:
        counts = db.q(_COUNTS_SQL.format(where=where), params)
        ctx["by_station"] = [r for r in counts if r["is_station"]]
        ctx["total"] = sum(r["n"] for r in ctx["by_station"])
        ctx["truncated"] = ctx["total"] > ROW_LIMIT
        if not title:
            ctx["titles"] = [r for r in counts if not r["is_station"]]
        if ctx["total"]:
            ctx["plays"] = [_play(r, ctx["info"]) for r in db.q(
                _PLAYS_SQL.format(where=where, limit=ROW_LIMIT,
                                  hidden=hooks.hidden_sql("t.title", "t.station"),
                                  song_cols=hooks.song_cols("t"),
                                  song_join=hooks.song_join("t")), params)]
    ctx["csv_url"] = "/metadata/search.csv?" + urlencode(
        {k: v for k, v in {"q": q, "station": ctx["station"], "period": ctx["period"],
                           "title": title, "song": ctx["song"]}.items() if v})
    return render(request, "search.html", **ctx)


@router.get("/metadata/search.csv")
def search_csv(request: Request, q: str = "", station: str = "", period: str = "all", title: str = "",
               song: str = ""):
    """Every matching play (no row limit), e.g. for music reporting."""
    user = require_user(request)
    where, params, ctx = _build(user, q.strip()[:200], station, period, title.strip()[:500],
                                song.strip()[:600])
    if not ctx["searched"]:
        return StreamingResponse(iter(["Search for something first.\n"]), media_type="text/plain")

    def rows():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Station", "Station name", "Date", "Time", "Timezone", "Title", "Played at (UTC)",
                    *(heading for heading, _ in hooks.CSV_COLUMNS)])
        yield buf.getvalue()
        # Server-side cursor (needs a transaction): streams rows, low memory
        with db.pool().connection() as conn, conn.transaction(), \
                conn.cursor(name="search_csv") as cur:
            cur.execute(f"SELECT t.station, t.ts, t.title, {hooks.song_cols('t')} "
                        f"FROM tracks t {hooks.song_join('t')} WHERE {where} ORDER BY t.ts", params)
            zones = {n: _zone(st.get("timezone")) for n, st in ctx["info"].items()}
            while True:
                batch = cur.fetchmany(2000)  # send in chunks, not row by row
                if not batch:
                    break
                buf.seek(0)
                buf.truncate()
                for r in batch:
                    st = ctx["info"].get(r["station"], {})
                    local = r["ts"].astimezone(zones.get(r["station"]) or _zone(None))
                    w.writerow([r["station"], st.get("display_name") or r["station"],
                                local.strftime("%Y-%m-%d"), local.strftime("%H:%M:%S"),
                                local.strftime("%Z"), _cell(r["title"]), media.iso_z(r["ts"]),
                                *(_cell(r[col] or "") for _, col in hooks.CSV_COLUMNS)])
                yield buf.getvalue()

    name = "-".join(x for x in ("tracks", ctx["station"], (q or title)[:40].strip().replace(" ", "_")) if x)
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_") or "tracks"
    return StreamingResponse(rows(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'})
