"""Gaps: recent silences across every station the user can see."""

from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, Request

from .. import config, db, media
from ..security import require_user
from ..templating import render

router = APIRouter()

PERIODS = {"24h": ("Last 24 hours", timedelta(hours=24)),
           "7d": ("Last 7 days", timedelta(days=7)),
           "30d": ("Last 30 days", timedelta(days=30))}
MIN_DURATIONS = {"0": "Any length", "10": "10 seconds or more", "30": "30 seconds or more",
                 "60": "1 minute or more", "300": "5 minutes or more"}
ROW_LIMIT = 300
# An event with no end this old was almost certainly left open by a
# recorder restart rather than being a days-long silence.
STALE_OPEN = timedelta(days=1)


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or config.DEFAULT_TZ)
    except Exception:
        return ZoneInfo(config.DEFAULT_TZ)


@router.get("/gaps")
def gaps(request: Request, station: str = "", period: str = "7d",
         min_len: str = Query("0", alias="min")):
    user = require_user(request)
    period = period if period in PERIODS else "7d"
    min_secs = min_len if min_len in MIN_DURATIONS else "0"

    stations = db.q("SELECT name, display_name, timezone FROM stations ORDER BY lower(name)")
    if user["stations"] is not None:
        stations = [s for s in stations if s["name"] in user["stations"]]
    visible = [s["name"] for s in stations]
    if station and station not in visible:
        station = ""
    info = {s["name"]: s for s in stations}

    # Effective end: the real end, "now" for a silence still going on, or the
    # start itself for a stale open event (unknown length — counts as zero).
    eff_end = ("CASE WHEN s.end_utc IS NULL AND s.start_utc < now() - interval '1 day' "
               "THEN s.start_utc ELSE coalesce(s.end_utc, now()) END")
    where = ["s.station = ANY(%(stations)s)", "s.start_utc > now() - %(period)s",
             f"({eff_end}) - s.start_utc >= make_interval(secs => %(min)s)"]
    params = {"stations": [station] if station else visible,
              "period": PERIODS[period][1], "min": int(min_secs)}
    cond = " AND ".join(where)

    rows = db.q(f"SELECT s.station, s.start_utc, s.end_utc FROM silence_events s "
                f"WHERE {cond} ORDER BY s.start_utc DESC LIMIT {ROW_LIMIT}", params)
    by_station = db.q(
        f"SELECT s.station, count(*) AS n, "
        f"  sum(extract(epoch FROM ({eff_end}) - s.start_utc)) AS secs, "
        f"  max(s.start_utc) AS last_at "
        f"FROM silence_events s WHERE {cond} GROUP BY s.station ORDER BY secs DESC", params)

    now = datetime.now(UTC)
    events = []
    for r in rows:
        st = info.get(r["station"], {})
        tz = _zone(st.get("timezone"))
        start_local = r["start_utc"].astimezone(tz)
        end = r["end_utc"]
        stale = end is None and now - r["start_utc"] > STALE_OPEN
        ongoing = end is None and not stale
        secs = int(((end or now) - r["start_utc"]).total_seconds())
        date = start_local.strftime("%Y-%m-%d")
        base = {"station": r["station"], "date": date,
                "at": media.iso_z(r["start_utc"]),
                "until": media.iso_z(end or min(now, r["start_utc"] + timedelta(minutes=5)))}
        events.append({
            "station": r["station"],
            "label": st.get("display_name") or r["station"],
            "date": date,
            "start": start_local.strftime("%H:%M:%S"),
            "end": end.astimezone(tz).strftime("%H:%M:%S") if end else None,
            "tz": start_local.strftime("%Z"),
            "secs": None if stale else secs,
            "ongoing": ongoing,
            "stale": stale,
            "listen_url": "/player?" + urlencode(base),
            "clip_url": "/player?" + urlencode({**base, "clip": "1"}),
        })

    summary = {
        "count": sum(r["n"] for r in by_station),
        "secs": int(sum(float(r["secs"] or 0) for r in by_station)),
        "stations": len(by_station),
        "ongoing": sum(1 for e in events if e["ongoing"]),
    }
    return render(request, "gaps.html", events=events, by_station=by_station, info=info,
                  summary=summary, stations=stations, station=station, period=period,
                  min_secs=min_secs, periods=PERIODS, min_durations=MIN_DURATIONS,
                  truncated=len(rows) >= ROW_LIMIT, row_limit=ROW_LIMIT)
