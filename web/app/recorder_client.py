"""Talks to the recorders' internal control APIs (never exposed publicly).

There can be several recorders, normally one per server, sharing the
stations between them (see "Cluster" in recorder/record.py). Each lists
itself in Redis with the URL of its API, which is how they're found here;
RECORDER_API_URL is only used when none has registered.

Each recorder keeps its recordings on its own disk. This web app reads the
local recorder's (LOCAL_NODE) straight from /recordings, and fetches the
others' through their APIs (/files and /files-list).
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import redis

from . import config

NODES_KEY    = "radiolog:nodes"
LEASE_PREFIX = "radiolog:lease:"
NODE_TIMEOUT = 20  # seconds — must match the recorder's NODE_TIMEOUT

_redis: redis.Redis | None = None


def _r() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis(host=config.REDIS_HOST, port=config.REDIS_PORT, db=config.REDIS_DB,
                             password=config.REDIS_PASSWORD, decode_responses=True,
                             socket_connect_timeout=3, socket_timeout=3)
    return _redis


# Connections for reading from the recorders, kept open between page loads:
# setting one up costs more than the request. Closed after a minute unused,
# well before the recorders' own limit (2 minutes).
_api = httpx.Client(headers={"X-Recorder-Token": config.RECORDER_API_TOKEN},
                    limits=httpx.Limits(keepalive_expiry=60))


def call(method: str, path: str, timeout: float = 5.0,
         base_url: str | None = None) -> tuple[bool, dict[str, Any]]:
    try:
        url = (base_url or config.RECORDER_API_URL) + path
        if method == "GET":
            r = _api.get(url, timeout=timeout)
        else:  # an action: on a fresh connection, so it can't be lost on one that has died
            r = httpx.request(method, url, timeout=timeout,
                              headers={"X-Recorder-Token": config.RECORDER_API_TOKEN})
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return r.status_code < 400 and data.get("status") in ("ok", "connected"), data
    except Exception as e:
        return False, {"status": "error", "message": f"Recorder unreachable: {e}"}


def off_air() -> dict[str, str]:
    """station -> since when, for stations whose stream is sending no audio:
    the recorders' own list, as on the Gaps page. Empty if it can't be read,
    or if no recorder is keeping it up to date."""
    try:
        r = _r()
        return r.hgetall("radiolog:live:offair") if r.get("radiolog:live:heartbeat") else {}
    except Exception as e:
        print(f"[RECORDERS] Can't read the off-air list from Redis: {e}")
        return {}


def nodes() -> list[dict[str, Any]]:
    """Every recorder that has registered recently, alive or not."""
    try:
        raw = _r().hgetall(NODES_KEY)
    except Exception as e:
        print(f"[RECORDERS] Can't read the recorder list from Redis: {e}")
        return []
    now, out = time.time(), []
    for name, value in raw.items():
        try:
            info = json.loads(value)
        except ValueError:
            continue
        seen = float(info.get("seen") or 0)
        out.append({"name": name, "url": (info.get("url") or "").rstrip("/"),
                    "stations": info.get("stations", 0), "seen": seen,
                    "alive": now - seen <= NODE_TIMEOUT,
                    "pinned_only": bool(info.get("pinned_only")),
                    "version": info.get("version") or "?"})
    return sorted(out, key=lambda n: n["name"])


def remote_nodes() -> dict[str, str]:
    """name -> API URL of every live recorder other than the local one."""
    return {n["name"]: n["url"] for n in nodes()
            if n["alive"] and n["url"] and n["name"] != config.LOCAL_NODE}


# Shared client for listing and downloading other recorders' files. Every
# use of it finishes its response in place (no streams left open), so it is
# never touched by the garbage collector; see open_file() for playback.
_files = httpx.Client(timeout=httpx.Timeout(10.0, read=60.0),
                      headers={"X-Recorder-Token": config.RECORDER_API_TOKEN})
AUTH_HEADER = f"X-Recorder-Token: {config.RECORDER_API_TOKEN}"

# Separate async client for playback, which streams to the browser. Created
# on first use so it belongs to the worker's event loop.
_play: httpx.AsyncClient | None = None


def _play_client() -> httpx.AsyncClient:
    global _play
    if _play is None:
        _play = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, read=60.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=20),
            headers={"X-Recorder-Token": config.RECORDER_API_TOKEN})
    return _play


def file_url(base_url: str, rel: str) -> str:
    return f"{base_url}/files/{rel}"


def remote_day_files(station: str, day: str) -> dict[str, dict[str, Any]]:
    """rel -> {node, url, size, mtime} for a station-local day's files on
    the other recorders' disks. A recorder that doesn't answer is skipped:
    its recordings just don't show until it's back."""
    others = remote_nodes()
    if not others:
        return {}
    y, m, d = day.split("-")

    def fetch(item):
        name, url = item
        try:
            r = _files.get(f"{url}/files-list/{station}/{day}", timeout=3.0)
            r.raise_for_status()
            return name, url, r.json().get("files", [])
        except Exception as e:
            print(f"[FILES] Could not list {station} {day} on {name}: {e}")
            return name, url, []

    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(others)) as pool:
        for name, url, files in pool.map(fetch, others.items()):
            for f in files:
                rel = f"{station}/{y}/{m}/{d}/{f['file']}"
                out[rel] = {"node": name, "url": file_url(url, rel),
                            "size": f.get("size"), "mtime": f.get("mtime", 0)}
    return out


async def open_file(url: str, range_header: str | None) -> httpx.Response:
    """Start streaming a recording from another recorder. The caller must
    close the response (await response.aclose()) however the request ends.

    This used to be the sync client with the response closed in a generator's
    `finally`. When the browser dropped the request (every click to another
    hour does), that generator was left for the garbage collector, which
    could run it while the same thread held the client's connection-pool
    lock: the thread deadlocked on itself, and every later playlist and
    remote-audio request queued behind that lock until the container was
    restarted."""
    client = _play_client()
    headers = {"Accept-Encoding": "identity"}  # bytes are passed on as-is, Content-Length too
    if range_header:
        headers["Range"] = range_header
    req = client.build_request("GET", url, headers=headers)
    return await client.send(req, stream=True)


def download(url: str, dest: str) -> None:
    with _files.stream("GET", url, timeout=httpx.Timeout(10.0, read=300.0)) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(256 * 1024):
                f.write(chunk)


def _targets() -> list[dict[str, Any]]:
    live = [n for n in nodes() if n["alive"] and n["url"]]
    return live or [{"name": None, "url": config.RECORDER_API_URL}]


def _call_all(method: str, path: str, timeout: float) -> list[tuple[dict, bool, dict]]:
    targets = _targets()
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        results = list(pool.map(lambda n: call(method, path, timeout, n["url"]), targets))
    return [(n, ok, data) for n, (ok, data) in zip(targets, results)]


def _failures(results) -> str:
    return "; ".join(f"{n['name'] or 'recorder'}: {d.get('message', 'no response')}"
                     for n, ok, d in results if not ok)


def reload() -> tuple[bool, dict[str, Any]]:
    # Stopping/restarting stations joins their threads, which can take a
    # while when several change at once.
    results = _call_all("POST", "/reload", timeout=120)
    merged: dict[str, list] = {"stopped": [], "started": [], "restarted": [], "unchanged": []}
    for _, ok, data in results:
        for key, names in (data.get("result") or {}).items():
            merged.setdefault(key, []).extend(names)
    ok = all(ok for _, ok, _ in results)
    return ok, {"status": "ok" if ok else "error", "result": merged,
                "message": _failures(results)}


def restart(name: str) -> tuple[bool, dict[str, Any]]:
    """Restart a station on whichever recorder is recording it."""
    try:
        owner = _r().get(LEASE_PREFIX + name)
    except Exception:
        owner = None
    node = next((n for n in nodes() if n["name"] == owner and n["url"]), None)
    return call("POST", f"/restart/{name}", timeout=60,
                base_url=node["url"] if node else None)


def status() -> tuple[bool, dict[str, Any]]:
    """Every recorder's stations in one list, each tagged with its node.
    ok when at least one recorder answered; the others are in `message`.
    `recorders` has each recorder's own answer: how long it took, and its
    backlogs, for the per-recorder health on the Stations page."""
    targets = _targets()

    def timed(n):
        t = time.monotonic()
        ok, data = call("GET", "/status", 5, n["url"])
        return ok, data, round((time.monotonic() - t) * 1000)

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        answers = list(pool.map(timed, targets))
    results = [(n, ok, data) for n, (ok, data, _) in zip(targets, answers)]
    stations, db_backlog, fin_backlog, recorders = [], 0, 0, []
    for n, (ok, data, ms) in zip(targets, answers):
        if ok:
            stations += data.get("stations", [])
            db_backlog += data.get("db_write_backlog", 0)
            fin_backlog += data.get("finalise_backlog", 0)
        recorders.append({"name": n["name"] or data.get("node") or "recorder", "ok": ok, "ms": ms,
                          "message": None if ok else data.get("message", "no response"),
                          "db_write_backlog": data.get("db_write_backlog", 0) if ok else None,
                          "finalise_backlog": data.get("finalise_backlog", 0) if ok else None})
    ok = any(ok for _, ok, _ in results)
    return ok, {"status": "ok" if ok else "error", "stations": stations,
                "db_write_backlog": db_backlog, "finalise_backlog": fin_backlog,
                "recorders": recorders, "message": _failures(results)}


def redis_status() -> tuple[bool, dict[str, Any]]:
    return call("GET", "/redis", base_url=_targets()[0]["url"])


def describe_reload(ok: bool, data: dict[str, Any]) -> tuple[str, str]:
    """Turn a reload result into a (flash level, message) pair."""
    if not ok:
        return "warning", ("Saved, but a recorder could not be told to reload: "
                           f"{data.get('message') or 'no response'}. It will pick up the "
                           "change next time it restarts.")
    r = data.get("result", {})
    parts = []
    for key, label in (("started", "Started"), ("restarted", "Restarted"), ("stopped", "Stopped")):
        if r.get(key):
            parts.append(f"{label}: {', '.join(r[key])}")
    if parts:
        return "success", "Recorder updated. " + "; ".join(parts) + "."
    return "success", "Saved. No recorder changes needed."
