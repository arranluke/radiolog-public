"""Live "right now" status: stations off air or silent, pushed to the browser.

The recorder publishes each change on a Redis channel the moment it
happens; this streams the current picture to open pages with Server-Sent
Events (a plain long-lived HTTP response — no extra ports or libraries in
the browser). Each change sends the full, per-user filtered snapshot, which
is tiny and means the page never has to reconcile deltas.
"""

import asyncio
import json
import time
from datetime import UTC, datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import redis.asyncio as aioredis
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .. import config, db
from ..security import require_user

router = APIRouter()

CHANNEL   = "radiolog:live"
SILENT    = "radiolog:live:silent"
OFFAIR    = "radiolog:live:offair"
HEARTBEAT = "radiolog:live:heartbeat"
KEEPALIVE = 15  # seconds between snapshots when nothing changes (also keeps proxies from timing out)

_redis: aioredis.Redis | None = None


def redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.Redis(host=config.REDIS_HOST, port=config.REDIS_PORT, db=config.REDIS_DB,
                                password=config.REDIS_PASSWORD, decode_responses=True,
                                socket_connect_timeout=3, health_check_interval=30)
    return _redis


def _visibility(user: dict) -> dict:
    """Station labels/timezones, plus which stations this user may see."""
    rows = db.q("SELECT name, display_name, timezone FROM stations")
    return {
        "allowed": user["stations"],  # None = all
        "info": {r["name"]: r for r in rows},
    }


def _entry(kind: str, station: str, since: str, vis: dict) -> dict:
    info = vis["info"].get(station, {})
    try:
        tz = ZoneInfo(info.get("timezone") or config.DEFAULT_TZ)
    except Exception:
        tz = ZoneInfo(config.DEFAULT_TZ)
    try:
        since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        since_dt = datetime.now(UTC)
    date = since_dt.astimezone(tz).strftime("%Y-%m-%d")
    q = {"station": station, "date": date, "at": since}
    return {"kind": kind, "station": station, "label": info.get("display_name") or station,
            "since": since, "tz": tz.key,
            "since_local": since_dt.astimezone(tz).strftime("%H:%M:%S %Z"),  # same style as the list below
            "player_url": "/player?" + urlencode(q)}


async def snapshot(vis: dict, event: dict | None = None) -> dict:
    r = redis()
    hb, silent, offair = await asyncio.gather(r.get(HEARTBEAT), r.hgetall(SILENT), r.hgetall(OFFAIR))
    allowed = vis["allowed"]
    ok = lambda name: allowed is None or name in allowed  # noqa: E731
    items = [_entry("offair", n, s, vis) for n, s in offair.items() if ok(n)]
    # A station that's off air can't also be meaningfully "silent"
    items += [_entry("silent", n, s, vis) for n, s in silent.items() if ok(n) and n not in offair]
    items.sort(key=lambda e: e["since"])
    if event and event.get("station") and not ok(event["station"]):
        event = None  # don't leak other stations' activity
    return {"ok": True, "recorder_alive": bool(hb), "items": items,
            "event": event, "at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}


def _sse(data: dict) -> str:
    return f"data: {json.dumps(data)}\n\n"


@router.get("/api/live")
async def live_now(request: Request):
    user = await run_in_threadpool(require_user, request)
    vis = await run_in_threadpool(_visibility, user)
    try:
        return await snapshot(vis)
    except Exception as e:
        return JSONResponse({"ok": False, "message": f"Live status unavailable ({e})"}, 503)


@router.get("/api/live/stream")
async def live_stream(request: Request):
    user = await run_in_threadpool(require_user, request)
    vis = await run_in_threadpool(_visibility, user)

    async def events():
        yield "retry: 5000\n\n"  # browser reconnects after 5s if the stream drops
        pubsub = None
        try:
            pubsub = redis().pubsub()
            await pubsub.subscribe(CHANNEL)
            yield _sse(await snapshot(vis))
            last = time.monotonic()
            while not await request.is_disconnected():
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg:
                    try:
                        event = json.loads(msg["data"])
                    except (TypeError, ValueError):
                        event = None
                    yield _sse(await snapshot(vis, event))
                    last = time.monotonic()
                elif time.monotonic() - last >= KEEPALIVE:
                    yield _sse(await snapshot(vis))
                    last = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Redis down etc. — tell the page, end the stream; the browser retries.
            yield _sse({"ok": False, "message": f"Live status unavailable ({type(e).__name__})"})
        finally:
            if pubsub is not None:
                try:
                    await pubsub.unsubscribe(CHANNEL)
                    await pubsub.aclose()
                except Exception:
                    pass

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",  # stop nginx / Nginx Proxy Manager buffering the stream
    })
