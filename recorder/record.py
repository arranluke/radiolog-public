import io
import os
import random
import time
import json
import yaml
import threading
import subprocess
import smtplib
import ssl
import re
import requests
import hashlib
import html
import queue
import socket
import types
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, request, send_file

import db
import mp4util

from datetime import datetime, UTC, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import redis as redis_lib
    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False
    print("[WARN] redis-py not installed — Redis features disabled (pip install redis)")

# OPTIONAL EXTRAS: more track-info sources, when the extras/ folder is there
try:
    from extras import META_POLLERS, RETENTION_TABLES
except ModuleNotFoundError as e:
    if e.name != "extras":
        raise
    META_POLLERS, RETENTION_TABLES = {}, []

# Station config now lives in Postgres (edited from the admin panel). The
# YAML file is only read as a last-resort fallback if the database has never
# been reachable; CONFIG_CACHE_PATH holds the last config successfully read
# from the DB so the recorder can start even while Postgres is down.
CONFIG_PATH       = os.environ.get("LEGACY_CONFIG_PATH", "/config/stations.yml")
CONFIG_CACHE_PATH = os.environ.get("CONFIG_CACHE_PATH", "/config/stations.cache.json")
BASE_DIR = "/recordings"

# Control API token — the web app sends this in X-Recorder-Token.
RECORDER_API_TOKEN = os.environ.get("RECORDER_API_TOKEN", "")

# Several recorders (one per server) can share the stations between them —
# see "Cluster" below. Each needs a unique, stable name: leases are held in
# that name, so a recorder that restarts under the same name picks its
# stations straight back up. ADVERTISE_URL is how the web app reaches this
# recorder's control API.
NODE_ID       = os.environ.get("RECORDER_NODE") or socket.gethostname()
ADVERTISE_URL = os.environ.get("RECORDER_ADVERTISE_URL", f"http://{NODE_ID}:5001").rstrip("/")
# A pinned-only recorder records just the stations pinned to it (the
# station's "Recorder" setting), never a share of the rest.
PINNED_ONLY   = os.environ.get("RECORDER_PINNED_ONLY", "").strip().lower() in ("1", "true", "yes", "on")
APP_VERSION   = os.environ.get("APP_VERSION", "dev")  # the commit this image was built from

# Finished segments with less audio than this are reconnect debris (ffmpeg
# connected then immediately dropped) and are deleted at finalisation —
# this replaces the delete_small_recordings.sh cron job. Judged by actual
# audio duration rather than file size: the old 200 KB rule also deleted
# up to ~17s of genuine audio at 96k (e.g. the tail before a restart).
MIN_SEGMENT_SECONDS = float(os.environ.get("MIN_SEGMENT_SECONDS", "5"))
DEFAULT_RETENTION = 42  # days
DEFAULT_BITRATE = "128k"

# Each station can set `timezone: <IANA name>` in stations.yml (e.g.
# "Australia/Sydney"). Defaults to Europe/London since most stations on
# this platform are UK-based; DST (BST/GMT, or a station's own DST rules,
# or none at all for e.g. most of Australia) is handled automatically by
# zoneinfo — segment/day boundaries are computed from local wall-clock time
# and converted to real UTC instants via .timestamp(), so a spring-forward
# day naturally produces a short segment and a fall-back day a long one,
# with no special-casing required.
DEFAULT_STATION_TZ = "Europe/London"

# Silence detection config
SILENCE_THRESHOLD_DB = -36.0
SILENCE_MIN_DURATION = 5.0  # seconds

# When the hourly ffmpeg restart lands in the middle of a silence, the new
# process gets this many seconds of audio to report the silence again before
# the event is closed as over (silencedetect needs SILENCE_MIN_DURATION of it).
SILENCE_CARRY_GRACE = SILENCE_MIN_DURATION + 5  # seconds

# silencedetect also prints silence_end when ffmpeg stops mid-silence, so a
# reported end only counts once ffmpeg has kept running this long after it.
SILENCE_END_SETTLE = 2  # seconds

# A running ffmpeg prints a progress line to stderr about twice a second, so
# a gap this long means its input has hung rather than the station being
# silent. Used by the stall watchdog, which otherwise waits during silence.
FFMPEG_QUIET_TIMEOUT = 60  # seconds

# Recording stall watchdog. With hourly rotation in place, a stall restart
# (real or false-positive) can only ever cost part of an hour rather than
# part of a day, so this can afford to be more patient before acting —
# fewer disruptive restarts for brief hiccups that would have recovered on
# their own. Tune down if you'd rather detect real dead-air faster.
STALL_TIMEOUT = 600  # seconds

# Retry pacing for a stream that won't connect (404, refused, no audio).
# The wait grows with how long the station has been down, rather than with a
# count of attempts: a stream that dropped a moment ago is retried within a
# couple of seconds, while one that has been dead all day is tried about once
# a minute instead of once a second. Coming back up costs at most
# RETRY_FRACTION of the outage so far (10% → 30s down costs ~3s extra), and
# never more than RETRY_MAX_DELAY. Any attempt that receives real audio
# resets it.
RETRY_MIN_DELAY = float(os.environ.get("RETRY_MIN_DELAY", "2"))    # seconds
RETRY_MAX_DELAY = float(os.environ.get("RETRY_MAX_DELAY", "60"))   # seconds
RETRY_FRACTION  = float(os.environ.get("RETRY_FRACTION", "0.1"))   # of time down so far


def retry_delay(down_for: float) -> float:
    """Seconds to wait before the next connect attempt, given how long the
    station has been failing to connect."""
    return min(RETRY_MAX_DELAY, max(RETRY_MIN_DELAY, down_for * RETRY_FRACTION))

# How long past a segment's intended boundary we let ffmpeg finish on its
# own (via the -t flag below) before we step in and force it. -t makes
# ffmpeg stop itself based on actual encoded output duration rather than us
# guessing from wall-clock polling, so the normal case is now "it exits on
# its own right around the boundary" — this grace window just covers the
# few seconds that takes, not a fallback rotation mechanism.
SEGMENT_END_GRACE = 20  # seconds

# How often the "still growing" heartbeat is actually pushed to Redis while
# a segment is recording. Growth is still checked every second locally (for
# stall detection); STATUS_TTL is 10 minutes, so a write every 5s is more
# than enough to keep the status hash alive without hammering Redis once a
# second per station for no benefit.
STATUS_PUSH_INTERVAL = 5.0  # seconds

# Metadata poll interval
META_POLL_BASE   = 5.0   # seconds
META_POLL_JITTER = 2.0   # seconds

# -----------------------------
# Redis TTLs
# -----------------------------
PLS_CACHE_DEFAULT_TTL  = 600                  # 10 min   — PLS resolved URL fallback
STATUS_TTL             = 60 * 10              # 10 min   — station status heartbeat expiry

# -----------------------------
# In-memory fallback caches
# (used when Redis is unavailable)
# -----------------------------
_mem_pls_cache: Dict[str, Dict[str, Any]] = {}

# -----------------------------
# Redis client singleton
# -----------------------------
_redis_client      = None
_redis_client_lock = threading.Lock()

# Station registry (runtime thread handles only — not serialisable)
station_registry: Dict[str, Dict[str, Any]] = {}
registry_lock = threading.Lock()

# Shared config reference
_current_cfg: Dict[str, Any] = {}

# Shared HTTP session — reuses TCP/TLS connections for PLS and
# metadata polling instead of paying a fresh handshake on every request.
_http = requests.Session()

# Per-station last-cleanup date, so retention_cleanup only walks the
# filesystem once per day per station instead of after every segment
# (stations that stall/reconnect a lot were re-scanning their whole
# archive many times a day for nothing).
_last_cleanup_date: Dict[str, str] = {}
_last_cleanup_lock = threading.Lock()


# ============================================================
# Redis client
# ============================================================

def _get_redis(cfg: Dict[str, Any]):
    """Return a connected Redis client, or None if Redis is unavailable/unconfigured."""
    global _redis_client
    if not REDIS_AVAILABLE:
        return None
    with _redis_client_lock:
        if _redis_client is not None:
            try:
                _redis_client.ping()
                return _redis_client
            except Exception:
                print("[REDIS] Lost connection — reconnecting")
                _redis_client = None

        redis_cfg = cfg.get("redis", {})
        if not redis_cfg:
            return None
        try:
            client = redis_lib.Redis(
                host     = redis_cfg.get("host", "localhost"),
                port     = int(redis_cfg.get("port", 6379)),
                db       = int(redis_cfg.get("db", 0)),
                password = redis_cfg.get("password") or None,
                decode_responses         = True,
                socket_connect_timeout   = 3,
                socket_timeout           = 3,
            )
            client.ping()
            print(f"[REDIS] Connected to {redis_cfg.get('host','localhost')}:"
                  f"{redis_cfg.get('port',6379)} db={redis_cfg.get('db',0)}")
            _redis_client = client
        except Exception as e:
            print(f"[REDIS] Could not connect: {e} — falling back to in-memory/file storage")
            _redis_client = None
    return _redis_client


def _rkey(*parts: str) -> str:
    """Build a namespaced Redis key: radiolog:<part1>:<part2>..."""
    return "radiolog:" + ":".join(parts)


# ============================================================
# PLS URL cache  (Redis-backed, was in-memory only)
# ============================================================

def is_pls_url(url: str) -> bool:
    u = (url or "").lower()
    return u.endswith(".pls") or ".pls?" in u or u.endswith(".pls/")


def parse_pls_for_file1(text: str) -> str | None:
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";") or line.startswith("#"):
            continue
        if line.lower().startswith("file1="):
            return line.split("=", 1)[1].strip()
    return None


def infer_expiry_from_url(u: str) -> float | None:
    try:
        q    = parse_qs(urlparse(u).query)
        skey = q.get("aw_0_1st.skey") or q.get("skey")
        if not skey:
            return None
        val = int(str(skey[0]))
        if val > time.time() + 30:
            return float(val)
    except Exception:
        pass
    return None


def resolve_pls_url(pls_url: str, cfg: Dict[str, Any] | None = None) -> str | None:
    """Resolve a PLS playlist URL to its first stream URL.

    Checks Redis first (with TTL inferred from the URL's skey parameter),
    falls back to the in-memory dict when Redis is unavailable.
    """
    now = time.time()
    r   = _get_redis(cfg or _current_cfg)
    key = _rkey("pls", hashlib.sha256(pls_url.encode()).hexdigest()[:16])

    # --- Cache read ---
    if r:
        try:
            cached = r.get(key)
            if cached:
                return cached
        except Exception as e:
            print(f"[REDIS] PLS cache read error: {e}")
    else:
        entry = _mem_pls_cache.get(pls_url)
        if entry and entry.get("expires", 0) > now:
            return entry["resolved"]

    # --- Fetch PLS ---
    file1 = None
    try:
        resp  = _http.get(pls_url, timeout=10, headers={"User-Agent": "radiolog-recorder/1.0"})
        if resp.status_code == 200:
            file1 = parse_pls_for_file1(resp.text)
    except Exception as e:
        print(f"[PLS] Fetch error for {pls_url}: {e}")

    if not file1:
        print(f"[PLS] Could not resolve {pls_url} — using stale cache if available")
        if r:
            try:
                stale = r.get(key)
                return stale
            except Exception:
                pass
        else:
            entry = _mem_pls_cache.get(pls_url)
            return entry["resolved"] if entry else None

    # --- Cache write ---
    exp = infer_expiry_from_url(file1)
    ttl = int(max(30, (exp - now) - 30) if exp else PLS_CACHE_DEFAULT_TTL)

    if r:
        try:
            r.set(key, file1, ex=ttl)
            print(f"[PLS] Resolved and cached {pls_url} -> {file1} (TTL {ttl}s)")
        except Exception as e:
            print(f"[REDIS] PLS cache write error: {e}")
    else:
        _mem_pls_cache[pls_url] = {"resolved": file1, "expires": now + ttl}
        print(f"[PLS] Resolved {pls_url} -> {file1} (in-memory TTL {ttl}s)")

    return file1


def get_effective_stream_url(station_url: str, station_cfg: Dict[str, Any]) -> str:
    use_pls = bool(station_cfg.get("pls")) or is_pls_url(station_url)
    if not use_pls:
        return station_url
    resolved = resolve_pls_url(station_url)
    return resolved or station_url


# ============================================================
# Station live status  (Redis Hash — new)
# ============================================================

def status_update(cfg: Dict[str, Any], station_name: str, **fields):
    """Write live station fields to a Redis Hash with a heartbeat TTL.

    Called from the recorder (incl. silence detection) and metadata monitor so the
    hash always reflects the latest known state. The TTL means a crashed
    station's key expires automatically rather than showing stale data.

    Fields used:
      running      "1" / "0"
      silent       "1" / "0"
      last_title   str
      last_seen    ISO timestamp
      stall_count  int (incremented, not overwritten)
    """
    r = _get_redis(cfg)
    if not r:
        return
    key = _rkey("status", station_name)
    try:
        pipe = r.pipeline()
        # Increment stall_count atomically rather than overwriting
        if "stall_count" in fields:
            pipe.hincrby(key, "stall_count", int(fields.pop("stall_count")))
        if fields:
            pipe.hset(key, mapping={k: str(v) for k, v in fields.items()})
        pipe.expire(key, STATUS_TTL)
        pipe.execute()
    except Exception as e:
        print(f"[REDIS] Status update error for {station_name}: {e}")


def status_get_all(cfg: Dict[str, Any], names=None) -> List[Dict[str, Any]]:
    """Return live status from Redis: for the given station names, or for
    every station with a status key when names is None.

    All the reads go in one pipeline (one round trip). A recorder that
    reaches Redis over a slow link (e.g. a remote one through a tunnel)
    would otherwise spend one round trip per station and blow the web app's
    timeout for /status."""
    r = _get_redis(cfg)
    if not r:
        return []
    try:
        if names is None:
            # SCAN instead of KEYS — KEYS blocks the whole Redis server while it
            # walks the keyspace; with more stations/keys over time that stalls
            # every other client. SCAN does the same job incrementally.
            keys = sorted(r.scan_iter(match=_rkey("status", "*"), count=100))
        else:
            keys = [_rkey("status", n) for n in sorted(names)]
        if not keys:
            return []
        pipe = r.pipeline(transaction=False)
        for key in keys:
            pipe.hgetall(key)
        out = []
        for key, data in zip(keys, pipe.execute()):
            if not data:
                continue
            data["name"] = key.split(":")[-1]
            out.append(data)
        return out
    except Exception as e:
        print(f"[REDIS] Status read error: {e}")
        return []


# ============================================================
# Silence events  (Postgres, via the queued writer)
# ============================================================
# Events are keyed by (station, start_utc), so the monitor can close its
# open event later without needing a row id back from the database — which
# is what lets these writes be fire-and-forget through the queue.

def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def append_silence_event(station_name: str, event: Dict[str, Any],
                         cfg: Dict[str, Any] | None = None) -> str:
    """Record a new (open) silence event. Returns its key (the start ISO)."""
    db.writer.submit(
        "INSERT INTO silence_events (station, start_utc, end_utc, level_db) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (station, start_utc) DO NOTHING",
        (station_name, _parse_iso(event["start"]),
         _parse_iso(event["end"]) if event.get("end") else None,
         event.get("level")),
    )
    return event["start"]


def update_silence_event(station_name: str, key: str, updated: Dict[str, Any],
                         cfg: Dict[str, Any] | None = None):
    """Close an open silence event (set its end time)."""
    db.writer.submit(
        "UPDATE silence_events SET end_utc = %s WHERE station = %s AND start_utc = %s",
        (_parse_iso(updated["end"]) if updated.get("end") else None,
         station_name, _parse_iso(key)),
    )


def load_silence_events_between(station_name: str, start: datetime,
                                end: datetime) -> List[Dict[str, Any]]:
    try:
        rows = db.fetch_all(
            "SELECT start_utc, end_utc, level_db FROM silence_events "
            "WHERE station = %s AND start_utc >= %s AND start_utc < %s ORDER BY start_utc",
            (station_name, start, end),
        )
    except Exception as e:
        print(f"[DB] Silence read error for {station_name}: {e}")
        return []
    return [{
        "start": _iso_z(r["start_utc"]),
        "end":   _iso_z(r["end_utc"]) if r["end_utc"] else None,
        "level": r["level_db"],
    } for r in rows]


def _iso_z(d: datetime) -> str:
    return d.astimezone(UTC).isoformat().replace("+00:00", "Z")


# ============================================================
# Metadata / track log  (Postgres, via the queued writer)
# ============================================================

def append_metadata_event(station_name: str, ts: datetime, event: Dict[str, Any],
                          cfg: Dict[str, Any] | None = None):
    """Record one track change. `ts` (station-local time) is unused now —
    rows are stored by absolute UTC timestamp and bucketed into station-local
    days at query time — but the signature is kept for the call site."""
    db.writer.submit(
        "INSERT INTO tracks (station, ts, title, spotify) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (station, ts) DO NOTHING",
        (station_name, _parse_iso(event["timestamp"]), event["title"],
         db.jsonb(event["spotify"]) if event.get("spotify") else None),
    )


def get_now_playing_all() -> Dict[str, Dict[str, Any]]:
    """Latest track per station (one query for all stations)."""
    try:
        rows = db.fetch_all(
            "SELECT DISTINCT ON (station) station, ts, title, spotify "
            "FROM tracks WHERE ts > now() - interval '2 days' "
            "ORDER BY station, ts DESC"
        )
    except Exception as e:
        print(f"[DB] Now-playing read error: {e}")
        return {}
    return {r["station"]: {"timestamp": _iso_z(r["ts"]), "title": r["title"],
                           **({"spotify": r["spotify"]} if r["spotify"] else {})}
            for r in rows}


def get_now_playing(station_name: str, cfg: Dict[str, Any] | None = None) -> Dict[str, Any] | None:
    return get_now_playing_all().get(station_name)


# ============================================================
# Generic helpers
# ============================================================

def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_iso() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def _env_config() -> Dict[str, Any]:
    """Infrastructure + secrets: always from the environment, never the DB."""
    return {
        "redis": {
            "host":     os.environ.get("REDIS_HOST", "radiolog-recorder-redis"),
            "port":     int(os.environ.get("REDIS_PORT", "6379")),
            "db":       int(os.environ.get("REDIS_DB", "0")),
            "password": os.environ.get("REDIS_PASSWORD") or None,
        },
    }


def _station_from_row(r: Dict[str, Any]) -> Dict[str, Any]:
    """Map a DB row onto the same dict shape stations.yml used, so the rest
    of the recorder (which reads station.get("metadataType") etc.) is
    unchanged."""
    mtype = r.get("metadata_type") or "stream"
    return {
        "name":           r["name"],
        "displayName":    r.get("display_name") or None,
        "url":            r["url"],
        "pls":            bool(r.get("pls")),
        "bitrate":        r.get("bitrate") or DEFAULT_BITRATE,
        "retention":      int(r.get("retention_days") or DEFAULT_RETENTION),
        "timezone":       r.get("timezone") or DEFAULT_STATION_TZ,
        "metadataType":   "" if mtype == "stream" else mtype,
        "metadataURL":    r.get("metadata_url") or None,
        # metadataType "copy": this station's track info mirrors another's
        "metadataSource": r.get("metadata_source") if mtype == "copy" else None,
        "silence_alerts": bool(r.get("silence_alerts", True)),
        "recorder":       (r.get("recorder") or "").strip() or None,
    }


def _settings_to_cfg(settings: Dict[str, Any]) -> Dict[str, Any]:
    smtp   = dict(settings.get("smtp") or {})
    alerts = dict(settings.get("alerts") or {})
    if smtp.get("host"):
        smtp["password"] = os.environ.get("SMTP_PASSWORD", "")
    return {"smtp": smtp if smtp.get("host") else None, "alerts": alerts}


def load_config() -> Dict[str, Any]:
    """Build the runtime config: stations + settings from Postgres, secrets
    from the environment. Falls back to the last cached DB copy, then to the
    legacy stations.yml, so a database outage can't stop recording."""
    cfg = _env_config()
    try:
        rows     = db.fetch_stations()
        settings = db.fetch_settings()
        data = {
            "stations":     [_station_from_row(r) for r in rows if r["enabled"]],
            "all_stations": [_station_from_row(r) for r in rows],
            **_settings_to_cfg(settings),
        }
        try:
            tmp = CONFIG_CACHE_PATH + ".tmp"
            safe = {**data, "smtp": ({k: v for k, v in data["smtp"].items() if k != "password"}
                                     if data.get("smtp") else None)}
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(safe, f)
            os.replace(tmp, CONFIG_CACHE_PATH)
        except Exception as e:
            print(f"[CONFIG] Could not write cache {CONFIG_CACHE_PATH}: {e}")
        cfg.update(data)
        print(f"[CONFIG] Loaded {len(data['stations'])} enabled stations from database")
        return cfg
    except Exception as e:
        print(f"[CONFIG] Database unavailable ({e}) — trying cached config")

    try:
        with open(CONFIG_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Secrets are never written to the cache — re-inject from env.
        if data.get("smtp"):
            data["smtp"]["password"] = os.environ.get("SMTP_PASSWORD", "")
        cfg.update(data)
        print(f"[CONFIG] Using cached config ({len(data.get('stations', []))} stations)")
        return cfg
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[CONFIG] Cached config unreadable: {e}")

    try:
        with open(CONFIG_PATH, "r") as f:
            y = yaml.safe_load(f) or {}
        stations = [s for s in y.get("stations", []) if s.get("name") and s.get("url")]
        cfg.update({"stations": stations, "all_stations": stations,
                    "smtp": y.get("smtp"), "alerts": y.get("alerts", {})})
        print(f"[CONFIG] Using legacy {CONFIG_PATH} ({len(stations)} stations)")
    except Exception as e:
        print(f"[ERROR] No usable config source: {e}")
        cfg.update({"stations": [], "all_stations": []})
    return cfg


def ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)


def is_empty(path: str) -> bool:
    return os.path.isdir(path) and not os.listdir(path)


def midnight_boundary(now: datetime | None = None) -> datetime:
    if now is None:
        now = utc_now()
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def next_hour_boundary(now: datetime | None = None) -> datetime:
    if now is None:
        now = utc_now()
    return (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)


def get_station_tz(station: Dict[str, Any]) -> ZoneInfo:
    """Resolve a station's configured IANA timezone (stations.yml `timezone:`),
    falling back to DEFAULT_STATION_TZ if unset or invalid.
    """
    tz_name = station.get("timezone") or DEFAULT_STATION_TZ
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        print(f"[REC] Unknown timezone '{tz_name}' — falling back to "
              f"{DEFAULT_STATION_TZ} ({e}). Is the tzdata package installed?")
        return ZoneInfo(DEFAULT_STATION_TZ)


def aac_encode_bitrate(bitrate: str) -> str:
    """Opus stays intelligible down to ~16k (fine for talk stations); AAC
    quality falls apart well before that. Floor the *encoder* bitrate so
    low-bitrate stations (e.g. 16k/32k talk stations in stations.yml)
    don't get noticeably worse after moving from Opus to AAC. The
    configured/displayed bitrate is left as-is — this only affects what
    ffmpeg is actually told to encode at.
    """
    try:
        k = int(bitrate.rstrip("k"))
    except ValueError:
        return bitrate
    floored = max(k, 48)
    if floored != k:
        print(f"[REC] Bitrate {bitrate} raised to {floored}k for AAC encoding "
              f"(AAC needs more bits than Opus for comparable quality)")
    return f"{floored}k"


def parse_bitrate(raw: Any) -> str:
    if raw is None:
        return DEFAULT_BITRATE
    s = str(raw).strip().lower()
    if s.endswith("k"):
        try:
            int(s[:-1])
            return s
        except ValueError:
            pass
    else:
        try:
            return f"{int(s)}k"
        except ValueError:
            pass
    print(f"[WARN] Invalid bitrate value '{raw}', using {DEFAULT_BITRATE}")
    return DEFAULT_BITRATE


# ============================================================
# Email helpers
# ============================================================

def _smtp_connect(smtp_cfg: Dict[str, Any]):
    host     = smtp_cfg.get("host", "localhost")
    port     = int(smtp_cfg.get("port", 587))
    username = smtp_cfg.get("username", "")
    password = smtp_cfg.get("password", "")
    use_tls  = smtp_cfg.get("tls", port in (587, 465))

    # The password only goes to the server named in SMTP_HOST, when set (the
    # host itself comes from the admin Settings page).
    pinned = os.environ.get("SMTP_HOST", "").strip().lower()
    if password and pinned and host.strip().lower() != pinned:
        raise RuntimeError(f"SMTP password is only used with {pinned} (SMTP_HOST); "
                           f"Settings names {host}")

    # Verify the certificate; without a context smtplib accepts any.
    tls = ssl.create_default_context()
    if port == 465:
        conn = smtplib.SMTP_SSL(host, port, timeout=15, context=tls)
    else:
        conn = smtplib.SMTP(host, port, timeout=15)
        if use_tls:
            conn.starttls(context=tls)

    if username and password:
        conn.login(username, password)
    return conn


def send_email(cfg: Dict[str, Any], subject: str, body_text: str, body_html: str | None = None):
    # Station threads hold the cfg they were started with; prefer the latest
    # so SMTP/alert changes made in the admin panel apply immediately.
    cfg      = _current_cfg or cfg
    smtp_cfg = cfg.get("smtp")
    to       = cfg.get("alerts", {}).get("email")
    if not smtp_cfg or not to:
        return

    from_addr  = smtp_cfg.get("from") or smtp_cfg.get("username", "recorder@localhost")
    recipients = [to] if isinstance(to, str) else to

    msg            = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = from_addr
    msg["To"]      = ", ".join(recipients)
    msg.attach(MIMEText(body_text, "plain"))
    if body_html:
        msg.attach(MIMEText(body_html, "html"))

    try:
        conn = _smtp_connect(smtp_cfg)
        conn.sendmail(from_addr, recipients, msg.as_string())
        conn.quit()
        print(f"[EMAIL] Sent '{subject}' to {recipients}")
    except Exception as e:
        print(f"[EMAIL ERROR] Failed to send '{subject}': {e}")


def station_label(name: str) -> str:
    """The station's display name from the admin panel, falling back to its
    folder name. Read live, so renames show up in the next email."""
    for s in (_current_cfg.get("all_stations") or _current_cfg.get("stations") or []):
        if s.get("name") == name:
            return s.get("displayName") or name
    return name


def send_silence_start_alert(cfg: Dict[str, Any], station_name: str, started_at: str):
    label = station_label(station_name)
    send_email(
        cfg,
        subject=f"🔇 Silence detected on {label}",
        body_text=(
            f"Station:         {label}\n"
            f"Silence started: {started_at} UTC\n\n"
            f"You will receive another email when audio resumes."
        ),
        body_html=f"""<html><body style="font-family:sans-serif;color:#333">
          <h2 style="color:#c0392b">🔇 Silence detected</h2>
          <table cellpadding="6">
            <tr><td><b>Station</b></td><td>{html.escape(label)}</td></tr>
            <tr><td><b>Started</b></td><td>{started_at} UTC</td></tr>
          </table>
          <p style="color:#666;font-size:13px">Another alert will follow when audio resumes.</p>
        </body></html>""",
    )


def send_silence_recovery_alert(cfg: Dict[str, Any], station_name: str,
                                started_at: str, ended_at: str):
    duration_str = "unknown"
    try:
        fmt  = "%Y-%m-%dT%H:%M:%S.%f" if "." in started_at else "%Y-%m-%dT%H:%M:%S"
        secs = int((
            datetime.strptime(ended_at.rstrip("Z"),   fmt) -
            datetime.strptime(started_at.rstrip("Z"), fmt)
        ).total_seconds())
        secs += int(SILENCE_MIN_DURATION)
        duration_str = f"{secs // 60}m {secs % 60}s"
    except Exception:
        pass

    label = station_label(station_name)
    send_email(
        cfg,
        subject=f"✅ Audio restored on {label} (silent for {duration_str})",
        body_text=(
            f"Station:         {label}\n"
            f"Silence started: {started_at} UTC\n"
            f"Audio restored:  {ended_at} UTC\n"
            f"Duration:        {duration_str}\n"
        ),
        body_html=f"""<html><body style="font-family:sans-serif;color:#333">
          <h2 style="color:#27ae60">✅ Audio restored</h2>
          <table cellpadding="6">
            <tr><td><b>Station</b></td><td>{html.escape(label)}</td></tr>
            <tr><td><b>Silence started</b></td><td>{started_at} UTC</td></tr>
            <tr><td><b>Audio restored</b></td><td>{ended_at} UTC</td></tr>
            <tr><td><b>Duration</b></td><td>{duration_str}</td></tr>
          </table>
          <p style="color:#888;font-size:12px">
            Duration includes the {int(SILENCE_MIN_DURATION)}-second detection
            window before silence was declared.
          </p>
        </body></html>""",
    )


# ============================================================
# Daily digest
# ============================================================

def daily_digest_loop(cfg: Dict[str, Any], stations: List[Dict[str, Any]]):
    """Re-reads the live config every pass, so recipients, digest hour and
    the station list all follow admin-panel changes (previously both were
    captured once at startup, so stations added later were never included)."""
    last_sent_date = None
    while True:
        cfg    = _current_cfg or cfg
        alerts = cfg.get("alerts") or {}
        now    = utc_now()
        try:
            digest_hour = int(alerts.get("digest_hour", 8))
        except (TypeError, ValueError):
            digest_hour = 8
        # The hour is in UK time (digest_tz) once it's been saved from the
        # current admin panel; older settings meant UTC.
        try:
            digest_now = now.astimezone(ZoneInfo(alerts.get("digest_tz") or "UTC"))
        except (ZoneInfoNotFoundError, ValueError):
            digest_now = now
        if (alerts.get("email") and alerts.get("digest_enabled", True)
                and digest_now.hour == digest_hour
                and digest_now.strftime("%Y-%m-%d") != last_sent_date):
            yesterday = (digest_now - timedelta(days=1)).strftime("%Y-%m-%d")
            # With several recorders, only the first to get here sends it
            # (without Redis there's no telling, so send rather than skip).
            r = _get_redis(cfg)
            first = True
            if r:
                try:
                    first = bool(r.set(_rkey("digest", yesterday), NODE_ID, nx=True, ex=2 * 86400))
                except Exception:
                    pass
            if first:
                _send_daily_digest(cfg, cfg.get("stations", []), yesterday)
            last_sent_date = digest_now.strftime("%Y-%m-%d")
        time.sleep(30)


def _send_daily_digest(cfg: Dict[str, Any], stations: List[Dict[str, Any]], date_str: str):
    lines_text = [f"Silence digest for {date_str}\n{'=' * 40}\n"]
    lines_html = [
        "<html><body style='font-family:sans-serif;color:#333'>",
        f"<h2>Silence digest — {date_str}</h2>",
    ]
    any_events = False

    for station in sorted(stations, key=lambda s: station_label(s.get("name", "")).lower()):
        name = station.get("name")
        if not name:
            continue
        label = station_label(name)

        day_start  = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
        day_events = load_silence_events_between(name, day_start, day_start + timedelta(days=1))

        lines_text.append(f"\n{label}")
        lines_html.append(f"<h3>{html.escape(label)}</h3>")

        if not day_events:
            lines_text.append("  No silence events.\n")
            lines_html.append("<p style='color:#27ae60'>No silence events.</p>")
            continue

        any_events = True
        lines_html.append(
            "<table border='1' cellpadding='6' cellspacing='0' style='border-collapse:collapse'>"
            "<tr><th>#</th><th>Started (UTC)</th><th>Ended (UTC)</th><th>Duration</th></tr>"
        )
        for i, ev in enumerate(day_events, 1):
            start        = ev.get("start", "—")
            end          = ev.get("end") or "still silent"
            duration_str = "—"
            try:
                fmt          = "%Y-%m-%dT%H:%M:%S.%f" if "." in start else "%Y-%m-%dT%H:%M:%S"
                secs         = int((
                    datetime.strptime(end.rstrip("Z"),   fmt) -
                    datetime.strptime(start.rstrip("Z"), fmt)
                ).total_seconds())
                duration_str = f"{secs // 60}m {secs % 60}s"
            except Exception:
                pass
            lines_text.append(f"  {i}. {start} → {end}  ({duration_str})")
            lines_html.append(
                f"<tr><td>{i}</td><td>{start}</td><td>{end}</td><td>{duration_str}</td></tr>"
            )
        lines_html.append("</table>")

    lines_html.append("</body></html>")

    subject = (
        f"⚠️ Daily silence digest — {date_str} (events detected)"
        if any_events else
        f"📻 Daily silence digest — {date_str}"
    )
    send_email(cfg, subject, "\n".join(lines_text), "\n".join(lines_html))


# ============================================================
# Segment index (Postgres) + finaliser
# ============================================================
# Each recorded file gets a row in `segments` when ffmpeg is spawned
# (state='recording'). When the file is closed it's handed to the finaliser
# thread, which — off the recording thread, so the next segment starts with
# no gap —
#   1. deletes it if it's reconnect debris (< MIN_SEGMENT_SECONDS of audio;
#      never just because it couldn't be measured),
#   2. remuxes it from fragmented MP4 to faststart MP4 (stream copy, same
#      AAC audio — this is the fix for slow loading/seeking in the player),
#   3. marks the row 'final' with its size and real duration.

_finalise_q: "queue.Queue[tuple]" = queue.Queue()   # (station, path[, attempt])

# A file at least this big that can't be measured is kept and tried again; a
# smaller one is what's left of a connection that dropped straight away
# (5 seconds at the lowest bitrate is about 20 kB).
UNMEASURED_KEEP_BYTES = 20_000
FINALISE_RETRY_AFTER  = (60, 600, 3600)   # seconds


def _rel_from_abs(abs_path: str) -> str:
    return os.path.relpath(abs_path, BASE_DIR).replace(os.sep, "/")


def append_segment(station_name: str, date_str: str, segment: Dict[str, Any]):
    db.writer.submit(
        "INSERT INTO segments (station, rel_path, start_utc, bitrate, state, node) "
        "VALUES (%s, %s, %s, %s, 'recording', %s) ON CONFLICT (rel_path) DO NOTHING",
        (station_name, segment["rel"], _parse_iso(segment["start_iso"]),
         segment.get("bitrate"), NODE_ID),
    )


def finalize_segment(station_name: str, date_str: str, filename: str, abs_path: str):
    _finalise_q.put((station_name, abs_path))


def _finalise_one(station_name: str, abs_path: str, attempt: int = 0):
    rel = _rel_from_abs(abs_path)
    if not os.path.isfile(abs_path):
        # ffmpeg never managed to create the file (connection refused etc.)
        db.writer.submit("DELETE FROM segments WHERE rel_path = %s", (rel,))
        return

    size     = os.path.getsize(abs_path)
    duration = mp4util.probe_duration(abs_path) if size > 1024 else None
    if duration is None and size >= UNMEASURED_KEEP_BYTES:
        # Measuring failed (a busy disk, ffprobe timing out): that says nothing
        # about the audio, so keep the file, list it without a length, and
        # try again later.
        db.writer.submit("UPDATE segments SET state = 'final', size_bytes = %s WHERE rel_path = %s",
                         (size, rel))
        if attempt < len(FINALISE_RETRY_AFTER):
            wait = FINALISE_RETRY_AFTER[attempt]
            print(f"[FINALISE] {station_name}: couldn't measure {rel}, trying again in {wait}s")
            t = threading.Timer(wait, _finalise_q.put, args=((station_name, abs_path, attempt + 1),))
            t.daemon = True
            t.start()
        else:
            print(f"[FINALISE] {station_name}: couldn't measure {rel}; kept as it is")
        return
    if duration is None or duration < MIN_SEGMENT_SECONDS:
        try:
            os.remove(abs_path)
            print(f"[FINALISE] {station_name}: removed {size // 1024} KB / "
                  f"{duration or 0:.1f}s reconnect fragment {rel}")
        except OSError as e:
            print(f"[FINALISE] Could not remove small segment {rel}: {e}")
        db.writer.submit("DELETE FROM segments WHERE rel_path = %s", (rel,))
        return

    t0 = time.time()
    if mp4util.remux_faststart(abs_path):
        print(f"[FINALISE] {station_name}: remuxed {rel} to faststart in {time.time() - t0:.1f}s")

    duration = mp4util.probe_duration(abs_path) or duration
    try:
        size = os.path.getsize(abs_path)
    except OSError:
        pass
    db.writer.submit(
        "UPDATE segments SET state = 'final', size_bytes = %s, duration_s = %s, "
        "end_utc = CASE WHEN %s::real IS NULL THEN NULL "
        "               ELSE start_utc + make_interval(secs => %s::real) END "
        "WHERE rel_path = %s",
        (size, duration, duration, duration, rel),
    )


def _finaliser_loop():
    while True:
        station_name, abs_path, *attempt = _finalise_q.get()
        try:
            _finalise_one(station_name, abs_path, *attempt)
        except Exception as e:
            print(f"[FINALISE ERROR] {abs_path}: {e}")


def _recover_unfinalised_segments():
    """Segments still marked 'recording' at startup were interrupted by a
    restart/crash — nothing is recording yet, so all of them are stale.
    Queue them for finalisation so they get remuxed like any other."""
    try:
        rows = db.fetch_all("SELECT station, rel_path, node FROM segments "
                            "WHERE state = 'recording' AND (node = %s OR node IS NULL)",
                            (NODE_ID,))
    except Exception as e:
        print(f"[FINALISE] Could not check for interrupted segments: {e}")
        return
    # Rows with no node predate multi-recorder support. Only take those whose
    # file is on this disk: finalising deletes the row of a missing file, and
    # on another recorder's segment that would lose it from the index.
    rows = [r for r in rows if r["node"] == NODE_ID
            or os.path.isfile(os.path.join(BASE_DIR, r["rel_path"]))]
    for r in rows:
        _finalise_q.put((r["station"], os.path.join(BASE_DIR, r["rel_path"])))
    if rows:
        print(f"[FINALISE] Queued {len(rows)} interrupted segment(s) from before restart")


# ============================================================
# Retention cleanup
# ============================================================

def _date_from_dirpath(station_root: str, dirpath: str) -> str | None:
    rel   = os.path.relpath(dirpath, station_root)
    parts = rel.replace("\\", "/").split("/")
    if len(parts) == 3:
        try:
            year, month, day = parts
            datetime(int(year), int(month), int(day))
            return f"{year}-{month}-{day}"
        except (ValueError, TypeError):
            pass
    return None


def _maybe_retention_cleanup(station_name: str, retention_days: int, tz: ZoneInfo):
    """Run retention_cleanup at most once per calendar day per station.

    Previously this ran in the `finally` block every time a recording
    segment ended — including stall-restarts, which for a flaky station
    can happen many times an hour. Each call walks that station's entire
    archive tree, which only ever needs to happen once a day since the
    cutoff date itself only advances once a day.
    """
    today_str = utc_now().astimezone(tz).strftime("%Y-%m-%d")
    with _last_cleanup_lock:
        if _last_cleanup_date.get(station_name) == today_str:
            return
        _last_cleanup_date[station_name] = today_str
    retention_cleanup(station_name, retention_days, tz)


def retention_cleanup(station_name: str, retention_days: int, tz: ZoneInfo | None = None):
    _retention_cleanup_db(station_name, retention_days, tz)
    station_root = os.path.join(BASE_DIR, station_name)
    if not os.path.exists(station_root):
        return

    # Folder names (Y/M/D) are this station's local calendar day, so "today"
    # and "yesterday" need to be computed in that same timezone — otherwise
    # a station far from UTC could have its actively-being-written folder
    # (still "today" locally) treated as eligible for deletion, or vice versa.
    now_local     = utc_now().astimezone(tz or ZoneInfo(DEFAULT_STATION_TZ))
    today_str     = now_local.strftime("%Y-%m-%d")
    yesterday_str = (now_local - timedelta(days=1)).strftime("%Y-%m-%d")
    cutoff_date   = (now_local - timedelta(days=retention_days)).strftime("%Y-%m-%d")

    print(f"[CLEANUP] {station_name}: removing dates before {cutoff_date} "
          f"(retention={retention_days}d)")

    for dirpath, subdirs, filenames in os.walk(station_root, topdown=False):
        dir_date = _date_from_dirpath(station_root, dirpath)

        if dir_date is not None:
            if dir_date in (today_str, yesterday_str):
                continue
            if dir_date >= cutoff_date:
                continue
            for filename in filenames:
                fp  = os.path.join(dirpath, filename)
                ext = os.path.splitext(filename)[1].lower()
                if ext not in ('.ogg', '.opus', '.mp3', '.m4a', '.aac',
                               '.flac', '.wav', '.json', '.tmp'):
                    continue
                try:
                    os.remove(fp)
                    print(f"[CLEANUP] Deleted {fp}")
                except Exception as e:
                    print(f"[CLEANUP ERROR] Failed to delete {fp}: {e}")

        if dirpath != station_root and is_empty(dirpath):
            try:
                os.rmdir(dirpath)
                print(f"[CLEANUP] Removed empty folder {dirpath}")
            except Exception:
                pass


def _retention_cleanup_db(station_name: str, retention_days: int, tz: ZoneInfo | None):
    """Drop index/track/silence rows older than the station's retention —
    same cutoff as the folders (station-local midnight of the cutoff day)."""
    tz        = tz or ZoneInfo(DEFAULT_STATION_TZ)
    now_local = utc_now().astimezone(tz)
    cutoff    = (now_local - timedelta(days=retention_days)).replace(
                    hour=0, minute=0, second=0, microsecond=0)
    for table, col in (("segments", "start_utc"), ("tracks", "ts"),
                       ("silence_events", "start_utc"), *RETENTION_TABLES):
        db.writer.submit(f"DELETE FROM {table} WHERE station = %s AND {col} < %s",
                         (station_name, cutoff))


def _housekeeping_loop():
    """Retention for every configured station — including disabled ones,
    whose archives previously never got cleaned because cleanup only ran
    inside a station's own recording loop. _maybe_retention_cleanup limits
    each station to one pass per local day."""
    while True:
        try:
            for st in (_current_cfg.get("all_stations") or _current_cfg.get("stations") or []):
                try:
                    ret = int(st.get("retention", DEFAULT_RETENTION))
                except (TypeError, ValueError):
                    ret = DEFAULT_RETENTION
                _maybe_retention_cleanup(st["name"], ret, get_station_tz(st))
        except Exception as e:
            print(f"[CLEANUP ERROR] Housekeeping pass failed: {e}")
        time.sleep(600)


# ============================================================
# Recording loop
# ============================================================

def _kill_proc(proc: subprocess.Popen, name: str, reason: str):
    if proc.poll() is not None:
        return
    print(f"[REC] Terminating ffmpeg for {name} ({reason})")
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        print(f"[REC] Killing hung ffmpeg for {name}")
        proc.kill()
        proc.wait()


# ============================================================
# Continuous recording: one connection, files cut on the hour
# ============================================================
# The hourly mode above reconnects to the stream every hour and stops each
# ffmpeg with -t. Most stream servers send a burst of buffered audio (often
# 5-15 s) to every new connection, so each hour's ffmpeg reaches its -t
# early, a short file is started to fill the gap, that one gets its own
# burst, and so on: two or three short files around each hour, all repeating
# the same few seconds, and every file labelled a few seconds late.
#
# With RECORDER_CONTINUOUS=true a station keeps one connection open. Its
# ffmpeg encodes to raw AAC (ADTS) on stdout, and the recorder itself cuts
# that into files on the hour, always between two AAC frames, so the files
# follow on from each other with nothing repeated and nothing lost. Each
# file is written by a small local ffmpeg that only wraps the frames it's
# fed into the same fragmented MP4 as before (no network, no re-encoding).
# A station reconnects only when its stream fails, stalls or is stopped.
#
# A file's start in the index is set when it's closed, to when its last
# audio arrived minus how much audio it holds, so the burst at the start of
# a connection is placed before the connect time, where it belongs.
#
# That only works while audio keeps up with the clock. When a stream drops
# out and comes back on the same connection (ffmpeg reconnects by itself),
# audio is missing, or the server's burst repeats some. So the pump compares
# the clock with the audio received, and starts a new file where they part
# by more than DRIFT_MAX, so the gap shows where it happened and the audio
# on both sides keeps its real time. Streams that arrive in pieces (HLS)
# fall behind and catch up all the time: audio that's late is held for up to
# DRIFT_WAIT to see whether the rest follows.

CONTINUOUS = os.environ.get("RECORDER_CONTINUOUS", "").strip().lower() in ("1", "true", "yes", "on")

_ADTS_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000,
               22050, 16000, 12000, 11025, 8000, 7350)


def _adts_take(buf: bytearray) -> tuple[int, int, float]:
    """Find the whole ADTS frames at the start of buf.

    Returns (junk, length, seconds): bytes before the first frame header to
    throw away, then the length of the whole frames that follow and how much
    audio they hold. A partial frame at the end is left for the next read."""
    n, pos, start, secs = len(buf), 0, None, 0.0
    while pos + 7 <= n:
        b1 = buf[pos + 1]
        flen = ((buf[pos + 3] & 0x03) << 11) | (buf[pos + 4] << 3) | (buf[pos + 5] >> 5)
        rate = (buf[pos + 2] >> 2) & 0x0F
        if buf[pos] != 0xFF or (b1 & 0xF6) != 0xF0 or flen < 7 or rate >= len(_ADTS_RATES):
            if start is None:
                pos += 1          # not a header: skip it
                continue
            break                 # bad data after good frames: dealt with next call
        if start is None:
            start = pos
        if pos + flen > n:
            break
        secs += 1024 * ((buf[pos + 6] & 0x03) + 1) / _ADTS_RATES[rate]
        pos += flen
    if start is None:
        return pos, 0, 0.0
    return start, pos - start, secs


def _cut_after(ts: float, tz: ZoneInfo) -> float:
    """The first hour boundary (station local time) after ts."""
    return next_hour_boundary(datetime.fromtimestamp(ts, UTC).astimezone(tz)).timestamp()


def _is_midnight(ts: float, tz: ZoneInfo) -> bool:
    local = datetime.fromtimestamp(ts, UTC).astimezone(tz)
    return local.hour == 0 and local.minute == 0


def _connection_cmd(url: str, bitrate: str, silence_filter: str) -> List[str]:
    """The ffmpeg that holds the connection: same input options, encoder and
    silence detection as the hourly mode, but raw AAC to stdout."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "level+info",
        "-reconnect", "1", "-reconnect_streamed", "1",
        "-reconnect_delay_max", "10",
        "-rw_timeout", str(30 * 1_000_000),
        "-fflags", "+genpts",
        "-i", url,
        "-c:a", "aac", "-b:a", aac_encode_bitrate(bitrate),
        "-f", "adts", "pipe:1",
        "-af", silence_filter,
        "-f", "null", "-",
    ]


class _HourFile:
    """One file of a continuous recording, written by a local ffmpeg that
    wraps the AAC frames it's given into fragmented MP4 (stream copy)."""

    def __init__(self, name: str, tz: ZoneInfo, bitrate: str, start_ts: float):
        local = datetime.fromtimestamp(start_ts, UTC).astimezone(tz)
        self.name     = name
        self.date_str = local.strftime("%Y-%m-%d")
        rel_dir       = f"{name}/{local:%Y}/{local:%m}/{local:%d}"
        out_dir       = os.path.join(BASE_DIR, name, f"{local:%Y}", f"{local:%m}", f"{local:%d}")
        ensure_dir(out_dir)
        fname = f"{local:%H-%M-%S}.m4a"
        if os.path.exists(os.path.join(out_dir, fname)):
            fname = f"{local:%H-%M-%S}-2.m4a"   # DST fall-back: the hour happens twice
        self.abs   = os.path.join(out_dir, fname)
        self.rel   = f"{rel_dir}/{fname}"
        self.secs  = 0.0
        self.closed = False
        append_segment(name, self.date_str, {
            "file": fname, "rel": self.rel,
            "start_iso": datetime.fromtimestamp(start_ts, UTC).isoformat().replace("+00:00", "Z"),
            "bitrate": bitrate,
        })
        print(f"[REC] {name}: new file {fname}")
        self.proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "aac", "-i", "pipe:0", "-c", "copy", "-bsf:a", "aac_adtstoasc",
             "-frag_duration", "4000000",
             # delay_moov: write the header once the first audio has arrived,
             # so it carries the AAC settings (the bitstream filter only
             # learns them from the first frame). Without them the file still
             # plays in a browser, but can't be streamed in pieces.
             "-movflags", "+frag_keyframe+empty_moov+default_base_moof+delay_moov",
             "-flush_packets", "1",
             "-f", "mp4", self.abs],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def write(self, data: bytes, secs: float) -> bool:
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            return False
        self.secs += secs
        return True

    def close(self, end_ts: float):
        """Finish the file, label it and queue it for the finaliser."""
        if self.closed:
            return
        self.closed = True
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.secs > 0:
            start = datetime.fromtimestamp(end_ts - self.secs, UTC)
            db.writer.submit("UPDATE segments SET start_utc = %s WHERE rel_path = %s",
                             (start, self.rel))
        finalize_segment(self.name, self.date_str, os.path.basename(self.abs), self.abs)

    def close_later(self, end_ts: float):
        """close() on its own thread, so the next file starts without a gap."""
        threading.Thread(target=self.close, args=(end_ts,), daemon=True,
                         name=f"close-{self.name}").start()


DRIFT_MAX    = 5.0    # seconds the audio may part from the clock before a new file
DRIFT_WAIT   = 20.0   # seconds to wait for late audio before calling it lost
DRIFT_SETTLE = 60.0   # seconds after a (re)connect in which a burst is expected
SPLIT_MIN    = 30.0   # don't split off files shorter than this


class _Connection:
    """Reads one connection's AAC and cuts it into files: on the hour, and
    where the stream dropped out."""

    def __init__(self, name: str, tz: ZoneInfo, bitrate: str, proc: subprocess.Popen,
                 drain_event: threading.Event | None):
        self.name, self.tz, self.bitrate, self.proc = name, tz, bitrate, proc
        self.drain_event = drain_event
        self.last_data: float | None = None
        self.drained = False
        self.failed = False
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"pump-{name}")
        self.thread.start()

    def _new_file(self, ts: float) -> "tuple[_HourFile, float]":
        return _HourFile(self.name, self.tz, self.bitrate, ts), _cut_after(ts, self.tz)

    def _write(self, cur: _HourFile, data: bytes, secs: float, end_ts: float,
               now: float, cut_at: float) -> "tuple[_HourFile, float]":
        """Write to cur, or to a new file if its writer has died. end_ts: when
        the audio already in cur ended."""
        if cur.write(data, secs):
            return cur, cut_at
        if cur.secs == 0:
            # A brand-new file's writer failed: don't spin through files.
            # Reconnect after a pause instead.
            raise RuntimeError("the file writer (ffmpeg) failed to start")
        print(f"[REC] {self.name}: file writer stopped, starting a new file")
        cur.close_later(end_ts)
        cur, cut_at = self._new_file(now)
        if not cur.write(data, secs):
            raise RuntimeError("the file writer (ffmpeg) failed to start")
        return cur, cut_at

    def _run(self):
        buf = bytearray()
        cur: _HourFile | None = None
        cut_at = 0.0
        # The audio after `total` seconds of this connection belongs at clock
        # time base + total. base is the smallest (clock - audio received)
        # seen while a burst is still settling; a new hour starts from the
        # smallest seen in the last one, which follows a slow or fast clock.
        total = 0.0
        base = low = 0.0
        settle_until = 0.0
        # Late audio, not written yet: [(data, seconds, arrived)]
        held: list = []
        held_low = 0.0

        def split(why: str, new_base: float, now: float):
            """Close cur where its audio ends and carry on in a new file."""
            nonlocal cur, cut_at, base, low, settle_until
            shift = new_base - base
            if cur.secs >= SPLIT_MIN:
                cur.close_later(base + written)
                # A gap: the new audio's own time. A repeat: its real start
                # isn't known until the burst is over, so now will do.
                cur, cut_at = self._new_file(new_base + written if shift > 0 else now)
                print(f"[REC] {self.name}: {why} {abs(shift):.0f}s of audio, new file")
            base = low = new_base
            settle_until = now + DRIFT_SETTLE

        def release(now: float):
            """Write out the held audio."""
            nonlocal cur, cut_at, written
            for d, s in held:
                cur, cut_at = self._write(cur, d, s, base + written, now, cut_at)
                written += s
            held.clear()

        written = 0.0     # seconds of this connection's audio in files so far
        held_since = 0.0
        try:
            while True:
                chunk = self.proc.stdout.read1(65536)
                if not chunk:
                    break
                now = time.time()
                buf += chunk
                junk, length, secs = _adts_take(buf)
                if not length:
                    if junk:
                        del buf[:junk]
                    continue
                data = bytes(buf[junk:junk + length])
                del buf[:junk + length]
                self.last_data = now
                total += secs
                drift = now - total

                if cur is None:
                    cur, cut_at = self._new_file(now)
                    base = low = drift
                    settle_until = now + DRIFT_SETTLE
                elif drift > base + DRIFT_MAX:
                    # Behind the clock: hold on to it until it catches up, or
                    # for long enough to know that it won't.
                    if not held:
                        held_since, held_low = now, drift
                    held.append((data, secs))
                    held_low = min(held_low, drift)
                    if now - held_since < DRIFT_WAIT:
                        continue
                    split("stream dropped out, lost", held_low, now)
                    release(now)
                    continue
                elif held:
                    release(now)          # it was only late

                if now < settle_until:
                    base = min(base, drift)
                elif drift < base - DRIFT_MAX:
                    split("stream reconnected, repeating", drift, now)
                low = min(low, drift)

                if now >= cut_at:
                    if cur.secs < MIN_SEGMENT_SECONDS and not _is_midnight(cut_at, self.tz):
                        # Only just connected: run on to the next hour rather
                        # than leave a fragment the finaliser would delete.
                        cut_at = _cut_after(cut_at, self.tz)
                    elif self.drain_event is not None and self.drain_event.is_set():
                        cur.close(base + written)
                        cur = None
                        self.drained = True
                        print(f"[REC] {self.name}: hour done, handing over to another recorder")
                        return
                    else:
                        cur.close_later(base + written)   # its audio ended with the last read
                        cur, cut_at = self._new_file(now)
                        base, low = low, drift

                cur, cut_at = self._write(cur, data, secs, base + written, now, cut_at)
                written += secs
        except Exception as e:
            self.failed = True
            print(f"[REC ERROR] {self.name}: {e}")
        finally:
            if cur is not None:
                try:
                    if held:
                        # Ended while waiting. A moment of audio is the last of
                        # what came before the gap, let go as ffmpeg stopped;
                        # more than that came after it.
                        if sum(s for _, s in held) >= MIN_SEGMENT_SECONDS:
                            split("stream dropped out, lost", held_low, time.time())
                        release(time.time())
                except Exception as e:
                    print(f"[REC ERROR] {self.name}: {e}")
                cur.close(base + written)


def _record_station_continuous(name: str, station: Dict[str, Any], retention_days: int,
                               stop_event: threading.Event | None = None,
                               silence_event: threading.Event | None = None,
                               drain_event: threading.Event | None = None):
    url     = station.get("url", "")
    bitrate = parse_bitrate(station.get("bitrate"))
    cfg     = _current_cfg
    tz      = get_station_tz(station)
    print(f"[REC] Recorder for '{name}' started (continuous). "
          f"Retention={retention_days}d, bitrate={bitrate}, stall_timeout={STALL_TIMEOUT}s, "
          f"timezone={tz.key}")
    status_update(cfg, name, running="1", stall_count=0)

    silence        = SilenceTracker(name, station, silence_event)
    silence_filter = f"silencedetect=noise={SILENCE_THRESHOLD_DB}dB:d={SILENCE_MIN_DURATION}"

    def stopping() -> bool:
        return bool(stop_event and stop_event.is_set())

    down_since: float | None = None

    while not (stopping() or (drain_event and drain_event.is_set())):
        spawn_ts = time.time()
        spawn_iso = datetime.fromtimestamp(spawn_ts, UTC).isoformat().replace("+00:00", "Z")
        proc = None
        first_audio = None
        stalled = False
        try:
            cmd = _connection_cmd(get_effective_stream_url(url, station), bitrate, silence_filter)
            print(f"[REC] Connecting ffmpeg for {name}")
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            err = io.TextIOWrapper(proc.stderr, encoding="utf-8", errors="replace")
            last_output = [time.time()]
            reader = threading.Thread(target=_read_ffmpeg_stderr,
                                      args=(types.SimpleNamespace(stderr=err), name, silence,
                                            last_output),
                                      daemon=True, name=f"ffmpeg-stderr-{name}")
            reader.start()
            conn = _Connection(name, tz, bitrate, proc, drain_event)
            last_status_push = 0.0
            reason = None

            while True:
                if stopping():
                    reason = "stop requested"
                    break
                if conn.drained:
                    reason = "handed over"
                    break
                if conn.failed:
                    stalled = True
                    reason = "file writer failed"
                    break
                if proc.poll() is not None:
                    if proc.returncode != 0:
                        _ffmpeg_failed_at[name] = time.time()
                    print(f"[REC] ffmpeg exited for {name} with code {proc.returncode} "
                          f"(connected {time.time() - spawn_ts:.0f}s)")
                    break
                ld = conn.last_data
                if ld is not None:
                    _last_growth[name] = ld
                    if first_audio is None:
                        first_audio = ld
                        if down_since is not None:
                            print(f"[REC] {name}: stream back after {ld - down_since:.0f}s down")
                            down_since = None
                    if ld - last_status_push >= STATUS_PUSH_INTERVAL:
                        status_update(cfg, name, running="1", last_seen=utc_iso())
                        last_status_push = ld
                if time.time() - (ld or spawn_ts) >= STALL_TIMEOUT:
                    if (silence_event and silence_event.is_set() and
                            time.time() - last_output[0] < FFMPEG_QUIET_TIMEOUT):
                        pass
                    else:
                        print(f"[REC] STALL detected for {name} — restarting ffmpeg")
                        status_update(cfg, name, stall_count=1)
                        stalled = True
                        reason = "stall restart"
                        break
                if (silence.carried and first_audio is not None and
                        time.time() - first_audio >= SILENCE_CARRY_GRACE):
                    silence.silence_ended(spawn_iso)
                silence.commit_end()
                time.sleep(1)

            if proc.poll() is None:
                _kill_proc(proc, name, reason or "stopping")
            conn.thread.join(timeout=60)    # closes the last file
            reader.join(timeout=5)
            if reason == "handed over" or (proc.returncode == 0 and reason is None):
                silence.hand_over()
            else:
                silence.silence_ended(alert=False)
            proc = None

        except Exception as e:
            print(f"[REC ERROR] Exception for {name}: {e}")
            if proc and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            silence.silence_ended(alert=False)

        if stopping() or (drain_event and drain_event.is_set()):
            break
        if first_audio is None:
            if down_since is None:
                down_since = spawn_ts
            down_for = time.time() - down_since
            delay = retry_delay(down_for)
            print(f"[REC] {name}: no audio from stream (down {down_for:.0f}s) "
                  f"— retrying in {delay:.0f}s")
            wait_until = time.time() + delay
            while time.time() < wait_until and not stopping():
                time.sleep(min(1.0, wait_until - time.time()))
        elif stalled:
            time.sleep(3)
        else:
            time.sleep(0.5)

    silence.silence_ended(alert=False)
    status_update(cfg, name, running="0")
    print(f"[REC] Recorder for '{name}' stopping")


def record_station_loop(name: str, station: Dict[str, Any], retention_days: int,
                        stop_event: threading.Event | None = None,
                        silence_event: threading.Event | None = None,
                        drain_event: threading.Event | None = None):
    """drain_event: finish the segment in progress, then stop — how a
    station is handed to another recorder without cutting an hour short."""
    if CONTINUOUS:
        return _record_station_continuous(name, station, retention_days, stop_event,
                                           silence_event, drain_event)
    url     = station.get("url", "")
    bitrate = parse_bitrate(station.get("bitrate"))
    cfg     = _current_cfg
    tz      = get_station_tz(station)
    print(f"[REC] Recorder for '{name}' started. "
          f"Retention={retention_days}d, bitrate={bitrate}, stall_timeout={STALL_TIMEOUT}s, "
          f"timezone={tz.key}")

    status_update(cfg, name, running="1", stall_count=0)

    silence        = SilenceTracker(name, station, silence_event)
    silence_filter = f"silencedetect=noise={SILENCE_THRESHOLD_DB}dB:d={SILENCE_MIN_DURATION}"

    def interrupted() -> bool:
        return bool((stop_event and stop_event.is_set()) or
                    (drain_event and drain_event.is_set()))

    # When the stream started failing to connect; None while it's working.
    # Kept across midnight so a long outage keeps its slow retry pace.
    down_since: float | None = None

    while not interrupted():
        # All day/hour boundaries below are computed in the station's own
        # local time, not UTC. midnight_boundary()/next_hour_boundary() just
        # do wall-clock field arithmetic on whatever aware datetime they're
        # given, and zoneinfo resolves the correct UTC offset for the result
        # — so a spring-forward day's local midnight-to-midnight window is
        # genuinely 23 real hours, and a fall-back day is 25, with no extra
        # code needed here. .timestamp() always yields the correct absolute
        # instant regardless of which tz produced the local fields.
        now       = utc_now()
        now_local = now.astimezone(tz)
        end_dt    = midnight_boundary(now_local)
        end_ts    = end_dt.timestamp()
        date_str  = now_local.strftime("%Y-%m-%d")   # this station's local calendar day
        year      = now_local.strftime("%Y")
        month     = now_local.strftime("%m")
        day_str   = now_local.strftime("%d")

        out_dir = os.path.join(BASE_DIR, name, year, month, day_str)
        ensure_dir(out_dir)

        secs_until = int(end_ts - time.time())
        print(f"[REC] {name}: recording window open (~{max(1,secs_until)}s until midnight)")

        proc         = None
        current_file = None

        try:
            while time.time() < end_ts:
                if stop_event and stop_event.is_set():
                    break

                spawn_now       = utc_now()
                spawn_now_local = spawn_now.astimezone(tz)
                stamp           = spawn_now_local.strftime("%H-%M-%S")  # local time, matches the local-date folder it's filed under
                seg_file        = f"{stamp}.m4a"
                seg_abs         = os.path.join(out_dir, seg_file)
                if os.path.exists(seg_abs):
                    # Only reachable on a DST fall-back day, when the same
                    # local wall-clock hour occurs twice — disambiguate
                    # rather than silently overwrite the earlier segment.
                    seg_file = f"{stamp}-2.m4a"
                    seg_abs  = os.path.join(out_dir, seg_file)
                seg_rel         = f"{name}/{year}/{month}/{day_str}/{seg_file}"
                seg_iso         = spawn_now.isoformat().replace("+00:00", "Z")  # stored as absolute UTC — unambiguous regardless of station tz/DST
                current_file    = seg_abs

                # Segments rotate hourly rather than once every 24h. A single
                # day-long ffmpeg process was the reason a handful of stations
                # would fall over around 7am — some long-lived streams just
                # don't survive that many hours attached to one process. This
                # bounds the blast radius of any one segment failing (or of a
                # planned restart) to at most an hour of that station's day,
                # and lets the web UI stitch adjacent segments back together
                # for clips that cross an hour boundary (see web/app/clips.py).
                segment_end_dt = min(next_hour_boundary(spawn_now_local), end_dt)
                # ffmpeg typically finishes a second or so before the hour
                # (connect latency), which used to spawn a ~1s segment that
                # then got deleted as debris — losing that second of audio
                # every hour. If we're that close to the boundary, run this
                # segment on to the following hour instead. (Not across
                # local midnight: day folders must stay separate.)
                if (segment_end_dt < end_dt and
                        (segment_end_dt - spawn_now_local).total_seconds() < MIN_SEGMENT_SECONDS):
                    segment_end_dt = min(next_hour_boundary(segment_end_dt), end_dt)
                segment_end_ts = segment_end_dt.timestamp()
                # Exact intended duration for THIS segment (usually 3600s,
                # shorter for the first segment after a restart and for the
                # final segment before local midnight/a DST transition).
                # Passed to ffmpeg via -t below so the segment stops itself
                # based on actual encoded output duration — see the note
                # by SEGMENT_END_GRACE for why that matters.
                segment_duration_s = max(1, round((segment_end_dt - spawn_now_local).total_seconds()))

                append_segment(name, date_str, {
                    "file":      seg_file,
                    "rel":       seg_rel,
                    "start_iso": seg_iso,
                    "bitrate":   bitrate,
                })

                effective_url = get_effective_stream_url(url, station)
                ffmpeg_cmd = [
                    # info level is needed for silencedetect's output; the
                    # "level" flag tags each line so the stderr reader can
                    # pass warnings/errors through and drop the info chatter.
                    "ffmpeg", "-hide_banner", "-loglevel", "level+info",
                    "-reconnect", "1", "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "10",
                    # Network read timeout (µs): a connection that stays open
                    # but stops sending errors out after 30s instead of
                    # hanging until the 10-minute stall watchdog.
                    "-rw_timeout", str(30 * 1_000_000),
                    "-fflags", "+genpts",  # smooths PTS/DTS jumps from reconnects,
                                           # which the strict MP4 muxer chokes on
                    "-i", effective_url,
                    "-c:a", "aac", "-b:a", aac_encode_bitrate(bitrate),
                    "-avoid_negative_ts", "make_zero",
                    # Fragmented MP4: the moov (seek index) is written up front
                    # and audio is flushed in self-contained fragments, so a
                    # SIGKILL mid-segment (stall restart, container stop)
                    # leaves a valid, playable, seekable file instead of a
                    # truncated one with no index — the same robustness Ogg
                    # gave us for free, but in a container iOS Safari natively
                    # supports (with real seeking, unlike Opus-in-Ogg).
                    # frag_keyframe alone doesn't mean much for audio-only
                    # input (no video keyframe cadence to key off), so
                    # without -frag_duration the muxer only cuts a fragment
                    # whenever its internal buffering happens to allow —
                    # which scales with bitrate. Low-bitrate stations could
                    # then go quiet on disk for minutes at a time with
                    # nothing wrong, tripping the stall watchdog. Forcing a
                    # fixed fragment cadence makes on-disk growth roughly
                    # every N seconds regardless of bitrate.
                    "-frag_duration", "4000000",  # 4s, in microseconds
                    "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                    # Write each fragment to disk as soon as it's complete.
                    # Without this ffmpeg holds output in a 256 KB buffer, so
                    # the file only grew every ~20s at 96k (longer at lower
                    # bitrates) and a kill lost whatever was buffered. With
                    # it, the file grows every ~4s — which the off-air
                    # watcher relies on — and a kill loses at most ~4s.
                    "-flush_packets", "1",
                    # Tell ffmpeg to stop itself after exactly this much
                    # OUTPUT audio, rather than us externally killing the
                    # process near the wall-clock boundary. Killing
                    # externally meant every segment ran long by however
                    # long SIGTERM-to-exit took (ffmpeg finalizing the
                    # fragment, closing the file) — self-truncation avoids
                    # that entirely, which is also what was breaking the
                    # "segments don't overlap" assumption in the clip
                    # concat logic (see web/app/clips.py).
                    "-t", str(segment_duration_s),
                    "-f", "mp4", seg_abs,
                    # Second output: silence detection on the same decoded
                    # audio, discarded by the null muxer. Needs its own -t or
                    # ffmpeg would keep running after the segment is done.
                    "-af", silence_filter,
                    "-t", str(segment_duration_s),
                    "-f", "null", "-",
                ]

                print(f"[REC] Spawning ffmpeg for {name} -> {seg_file}")
                proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, text=True, bufsize=1,
                                        errors="replace")
                last_output = [time.time()]
                reader = threading.Thread(target=_read_ffmpeg_stderr,
                                          args=(proc, name, silence, last_output),
                                          daemon=True, name=f"ffmpeg-stderr-{name}")
                reader.start()
                first_audio_ts = None
                clean_exit     = False

                try:
                    last_size = os.path.getsize(seg_abs)
                except OSError:
                    last_size = 0

                last_growth_ts = time.time()
                last_status_push = 0.0
                stalled        = False

                while time.time() < segment_end_ts + SEGMENT_END_GRACE:
                    if stop_event and stop_event.is_set():
                        break

                    if proc.poll() is not None:
                        if proc.returncode != 0:
                            # Stream refused/failed — tell the off-air watcher
                            # now rather than waiting for growth to time out.
                            _ffmpeg_failed_at[name] = time.time()
                        clean_exit = proc.returncode == 0
                        actual_duration = time.time() - spawn_now.timestamp()
                        print(f"[REC] ffmpeg exited for {name} with code {proc.returncode} "
                              f"(ran {actual_duration:.1f}s, target was {segment_duration_s}s)")
                        proc = None
                        break

                    try:
                        current_size = os.path.getsize(seg_abs)
                    except OSError:
                        current_size = last_size

                    if current_size != last_size:
                        last_size      = current_size
                        last_growth_ts = time.time()
                        # Only real audio counts for the off-air watcher: a
                        # failed reconnect still writes a <1 KB header.
                        if current_size > 2048:
                            _last_growth[name] = last_growth_ts
                            if first_audio_ts is None:
                                first_audio_ts = last_growth_ts
                                if down_since is not None:
                                    print(f"[REC] {name}: stream back after "
                                          f"{first_audio_ts - down_since:.0f}s down")
                                    down_since = None
                        # File growth is checked every second (needed for
                        # stall detection), but the Redis heartbeat write
                        # only needs to happen every STATUS_PUSH_INTERVAL —
                        # STATUS_TTL is 10 minutes, so this still keeps the
                        # status hash comfortably alive without a Redis
                        # round-trip once a second per station.
                        if last_growth_ts - last_status_push >= STATUS_PUSH_INTERVAL:
                            status_update(cfg, name, running="1", last_seen=utc_iso())
                            last_status_push = last_growth_ts
                    elif time.time() - last_growth_ts >= STALL_TIMEOUT:
                        # Waiting out silence is only right while ffmpeg is
                        # still processing input; a hung one goes quiet too.
                        if (silence_event and silence_event.is_set() and
                                time.time() - last_output[0] < FFMPEG_QUIET_TIMEOUT):
                            last_growth_ts = time.time()
                        else:
                            print(f"[REC] STALL detected for {name} — restarting ffmpeg")
                            status_update(cfg, name, stall_count=1)
                            stalled = True
                            break

                    # A silence carried over from the previous ffmpeg that
                    # this one hasn't re-reported despite hearing audio is
                    # over; it ended around when this process took over.
                    if (silence.carried and first_audio_ts is not None and
                            time.time() - first_audio_ts >= SILENCE_CARRY_GRACE):
                        silence.silence_ended(seg_iso)
                    silence.commit_end()

                    time.sleep(1)

                stopping = bool(stop_event and stop_event.is_set())
                if proc and proc.poll() is None:
                    reason = ("stop requested" if stopping
                              else "stall restart" if stalled
                              else "midnight rotation" if time.time() >= end_ts
                              else "hourly rotation")
                    _kill_proc(proc, name, reason)
                    clean_exit = not (stopping or stalled)
                    proc = None

                # Let the reader see any final silence_end before deciding.
                reader.join(timeout=5)
                if clean_exit and not stopping:
                    silence.hand_over()
                else:
                    # Stall, failed stream or stop: audio can't be judged
                    # until a new ffmpeg is connected, so close the event
                    # (quietly — the off-air watcher covers outages).
                    silence.silence_ended(alert=False)

                if current_file:
                    finalize_segment(name, date_str,
                                     os.path.basename(current_file), current_file)
                    current_file = None

                if stop_event and stop_event.is_set():
                    break
                if drain_event and drain_event.is_set():
                    print(f"[REC] {name}: segment done, handing over to another recorder")
                    break
                if time.time() >= end_ts:
                    break
                if first_audio_ts is None:
                    # Never got audio this attempt: the stream is down. Wait
                    # in proportion to how long it has been down (see
                    # retry_delay) instead of hammering it every second.
                    if down_since is None:
                        down_since = spawn_now.timestamp()
                    down_for = time.time() - down_since
                    delay = retry_delay(down_for)
                    print(f"[REC] {name}: no audio from stream (down {down_for:.0f}s) "
                          f"— retrying in {delay:.0f}s")
                    wait_until = time.time() + delay
                    while time.time() < wait_until and not interrupted():
                        time.sleep(min(1.0, wait_until - time.time()))
                    if interrupted():
                        break
                elif stalled:
                    time.sleep(3)

        except Exception as e:
            print(f"[REC ERROR] Exception for {name}: {e}")
            if proc and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            silence.silence_ended(alert=False)

        finally:
            if current_file:
                finalize_segment(name, date_str,
                                 os.path.basename(current_file), current_file)
            time.sleep(0.5)

    silence.silence_ended(alert=False)
    status_update(cfg, name, running="0")
    print(f"[REC] Recorder for '{name}' stopping")


# ============================================================
# Silence detection
# ============================================================
#
# Silence is detected inside the recorder's own ffmpeg (a second output that
# runs silencedetect into the null muxer) instead of a separate ffmpeg per
# station, so each stream is fetched and decoded once. The catch is that the
# recorder starts a new ffmpeg every hour, which resets silencedetect — so
# the tracker below keeps an open silence event across that restart and only
# closes it once the new process has heard audio.

def _alerts_enabled(name: str, station: Dict[str, Any]) -> bool:
    """Read from the live config, so switching silence emails on/off in the
    admin panel applies straight away without restarting the station."""
    for s in (_current_cfg.get("stations") or []):
        if s.get("name") == name:
            return s.get("silence_alerts", True) is not False
    return station.get("silence_alerts", True) is not False


# Alert emails go out on one background worker: SMTP can block for up to a
# minute, which used to hold up silence detection while it waited. A single
# worker also keeps a start alert ahead of its recovery alert.
_alert_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="alert-email")


class SilenceTracker:
    """One station's silence state, shared by the recorder loop and the
    stderr reader of whichever ffmpeg is currently running."""

    def __init__(self, name: str, station: Dict[str, Any],
                 silence_event: threading.Event | None = None):
        self.name          = name
        self.station       = station
        self.silence_event = silence_event
        self._lock         = threading.RLock()
        self._start: str | None = None   # start ISO of the open event (also its DB key)
        self._pending_end: tuple[float, str] | None = None   # reported, not yet confirmed
        self.carried       = False       # open event handed over from the previous ffmpeg

    def silence_started(self):
        with self._lock:
            if self._pending_end is not None:
                # Audio came back and went again within the same process.
                self.silence_ended(self._pending_end[1])
            if self._start is not None:
                # The new ffmpeg is still hearing the silence the previous
                # one reported — it's the same event, not a new one.
                self.carried = False
                return
            ts = utc_iso()
            print(f"[SILENCE] {self.name}: silence_start at {ts}")
            self._start = append_silence_event(
                self.name, {"start": ts, "end": None, "level": SILENCE_THRESHOLD_DB})
            status_update(_current_cfg, self.name, silent="1")
            live_publish("silence_start", self.name, ts)
            if self.silence_event:
                self.silence_event.set()
            if _alerts_enabled(self.name, self.station):
                _alert_pool.submit(send_silence_start_alert, _current_cfg, self.name, ts)

    def silence_ended(self, end_iso: str | None = None, alert: bool = True):
        with self._lock:
            if self._start is None:
                return
            start, ts   = self._start, end_iso or utc_iso()
            self._start = None
            self._pending_end = None
            self.carried = False
            print(f"[SILENCE] {self.name}: silence_end at {ts}")
            update_silence_event(
                self.name, start, {"start": start, "end": ts, "level": SILENCE_THRESHOLD_DB})
            status_update(_current_cfg, self.name, silent="0")
            live_publish("silence_end", self.name)
            if self.silence_event:
                self.silence_event.clear()
            if alert and _alerts_enabled(self.name, self.station):
                _alert_pool.submit(send_silence_recovery_alert,
                                   _current_cfg, self.name, start, ts)

    def end_reported(self):
        """silencedetect printed silence_end. That's also what it prints
        for a silence still in progress when ffmpeg stops at the end of a
        segment, so hold it until commit_end() sees ffmpeg still running."""
        with self._lock:
            if self._start is not None and self._pending_end is None:
                self._pending_end = (time.time(), utc_iso())

    def commit_end(self):
        """Called once a second while ffmpeg is running: a silence_end
        that has stood for SILENCE_END_SETTLE wasn't the shutdown flush."""
        with self._lock:
            if (self._pending_end is not None and
                    time.time() - self._pending_end[0] >= SILENCE_END_SETTLE):
                self.silence_ended(self._pending_end[1])

    def hand_over(self):
        """The ffmpeg that saw the silence has rotated out. Keep the event
        open (dropping its shutdown silence_end); the next ffmpeg either
        re-reports it or proves it's over."""
        with self._lock:
            self._pending_end = None
            if self._start is not None:
                self.carried = True


def _read_ffmpeg_stderr(proc: subprocess.Popen, name: str,
                        tracker: SilenceTracker, last_output: List[float]):
    """Drain the recorder ffmpeg's stderr: silencedetect lines drive the
    tracker, warnings/errors are passed through to our log, and the rest
    (info-level progress stats) is only used as a liveness heartbeat."""
    try:
        for line in proc.stderr:
            last_output[0] = time.time()
            line = line.strip()
            if not line:
                continue
            if "silence_start:" in line:
                tracker.silence_started()
            elif "silence_end:" in line:
                tracker.end_reported()
            elif "[info]" not in line:
                print(f"[FFMPEG] {name}: {line}")
    except Exception as e:
        print(f"[SILENCE ERROR] stderr reader for {name}: {e}")


# ============================================================
# Metadata monitor
# ============================================================

def _copies_of(source: str) -> List[str]:
    """Enabled stations whose track info is copied from `source`. Read from
    the live config each time, so admin changes apply without restarts."""
    return [s["name"] for s in (_current_cfg.get("stations") or [])
            if s.get("metadataType") == "copy" and s.get("metadataSource") == source]


def metadata_monitor_loop(name: str, station: Dict[str, Any], cfg: Dict[str, Any],
                          stop_event: threading.Event | None = None):
    url           = station.get("url", "")
    metadata_url  = station.get("metadataURL")
    metadata_type = (station.get("metadataType") or "").strip().lower()
    tz            = get_station_tz(station)

    if metadata_type == "none":
        print(f"[META] Metadata disabled for '{name}'")
        return
    if metadata_type == "copy":
        # Nothing to poll: tracks arrive from the source station's monitor
        # (see _copies_of below).
        print(f"[META] '{name}' copies track info from '{station.get('metadataSource')}'")
        return

    print(f"[META] Metadata monitor for '{name}' started "
          f"(type={metadata_type or 'ffprobe'})")

    now         = utc_now()
    current_day = now.astimezone(tz).date()   # local day, matches the recorder's day-file bucketing
    last_title  = None

    while not (stop_event and stop_event.is_set()):
        proc = None
        try:
            if metadata_type in META_POLLERS and metadata_url:
                title = META_POLLERS[metadata_type](_http, metadata_url)

            else:
                if stop_event and stop_event.is_set():
                    break

                effective_url = get_effective_stream_url(url, station)
                cmd = [
                    "ffprobe", "-v", "quiet",
                    "-show_entries", "format_tags=title,artist,album,StreamTitle",
                    "-of", "json", effective_url,
                ]
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
                try:
                    out, _ = proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, _ = proc.communicate()
                    proc = None
                    out  = ""

                meta       = json.loads(out) if out else {}
                tags       = meta.get("format", {}).get("tags", {})
                raw_artist = tags.get("artist", "").strip()
                raw_title  = tags.get("title",  "").strip()
                combined   = (f"{raw_artist} - {raw_title}".strip(" -")
                              if (raw_artist or raw_title) else "")
                title      = tags.get("StreamTitle") or combined or None

            if title and title != last_title:
                now       = utc_now()
                now_local = now.astimezone(tz)

                if now_local.date() != current_day:
                    current_day  = now_local.date()

                ts           = now.isoformat().replace("+00:00", "Z")  # stored per-event timestamp stays absolute UTC
                event: Dict[str, Any] = {"timestamp": ts, "title": title}

                # O(1) Redis RPUSH — no full list reload needed. Bucketed by
                # the station's local day (now_local), not UTC, so this
                # file lines up with the recordings folder for the same date.
                append_metadata_event(name, now_local, event, cfg)
                status_update(cfg, name, last_title=title, last_seen=ts)
                print(f"[META] {name}: {title}")
                # Stations set to copy this one's track info get the same
                # event.
                for copy in _copies_of(name):
                    append_metadata_event(copy, now_local, event, cfg)
                    status_update(cfg, copy, last_title=title)
                last_title = title

        except Exception as e:
            print(f"[META ERROR] {name}: {e}")
        finally:
            if proc and proc.poll() is None:
                proc.kill()
                try:
                    proc.communicate()
                except Exception:
                    pass

        # Wakes immediately when the station is stopped (was a plain sleep,
        # which made every stop wait up to ~7s for this thread).
        pause = META_POLL_BASE + random.uniform(0, META_POLL_JITTER)
        if stop_event:
            stop_event.wait(pause)
        else:
            time.sleep(pause)


# ============================================================
# Station registry
# ============================================================

def _start_station(name: str, station: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    with registry_lock:
        if name in station_registry:
            if station_registry[name]["threads"][0].is_alive():
                print(f"[REGISTRY] {name} is already running — skipping start")
                return False

        raw_ret = station.get("retention", DEFAULT_RETENTION)
        try:
            retention = int(raw_ret)
        except Exception:
            print(f"[WARN] Invalid retention '{raw_ret}' for {name}, using {DEFAULT_RETENTION}")
            retention = DEFAULT_RETENTION

        stop_event    = threading.Event()
        silence_event = threading.Event()
        drain_event   = threading.Event()

        t_rec  = threading.Thread(target=record_station_loop,
                                  args=(name, station, retention, stop_event, silence_event,
                                        drain_event),
                                  daemon=True)
        t_meta = threading.Thread(target=metadata_monitor_loop,
                                  args=(name, station, cfg, stop_event), daemon=True)

        # Grace period for the off-air watcher: judged from start time until
        # the first audio arrives.
        _station_started[name] = time.time()
        _last_growth.pop(name, None)
        _ffmpeg_failed_at.pop(name, None)

        for t in (t_rec, t_meta):
            t.start()

        station_registry[name] = {
            "stop_event":    stop_event,
            "silence_event": silence_event,
            "drain_event":   drain_event,
            "threads":       [t_rec, t_meta],
            "station":       station,
        }
        print(f"[REGISTRY] Started {name}")
        return True


def _stop_station(name: str, timeout: int = 15):
    with registry_lock:
        if name not in station_registry:
            print(f"[REGISTRY] {name} not in registry — nothing to stop")
            return
        entry = station_registry.pop(name)

    entry["stop_event"].set()
    print(f"[REGISTRY] Stop signal sent to {name}")
    for t in entry["threads"]:
        t.join(timeout=timeout)
        if t.is_alive():
            print(f"[REGISTRY] Thread {t.name} for {name} did not exit in time")

    status_update(_current_cfg, name, running="0")


# Station settings read live from _current_cfg — changing these never
# needs a restart (and so never drops audio).
LIVE_STATION_KEYS = {"silence_alerts", "metadataSource", "displayName", "recorder"}


def _restart_view(station: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in station.items() if k not in LIVE_STATION_KEYS}


def reconcile(new_cfg: Dict[str, Any]) -> Dict[str, Any]:
    with _reconcile_lock:
        return _reconcile(new_cfg)


def _reconcile(new_cfg: Dict[str, Any]) -> Dict[str, Any]:
    global _current_cfg
    _current_cfg = new_cfg

    # Only the enabled stations this recorder holds (see "Cluster").
    owned = _owned_names()
    desired: Dict[str, Dict[str, Any]] = {
        s["name"]: s
        for s in new_cfg.get("stations", [])
        if s.get("name") and s.get("url") and s["name"] in owned
    }

    with registry_lock:
        currently_running = set(station_registry.keys())
    desired_names = set(desired.keys())

    stopped, started, restarted, unchanged = [], [], [], []

    # Stations are stopped/restarted in parallel: each stop waits for its
    # ffmpeg processes to exit, and doing them one at a time made bulk
    # changes from the admin panel take far too long.
    to_stop = sorted(currently_running - desired_names)
    if to_stop:
        with ThreadPoolExecutor(max_workers=min(16, len(to_stop))) as pool:
            list(pool.map(_stop_station, to_stop))
        stopped.extend(to_stop)

    # Previously only added/removed names were acted on, so editing a
    # station's URL, bitrate, timezone etc. did nothing until it was
    # manually stopped and started. Compare the full station config.
    for name in desired_names & currently_running:
        with registry_lock:
            running_cfg = station_registry.get(name, {}).get("station") or {}
        if _restart_view(running_cfg) != _restart_view(desired[name]):
            restarted.append(name)
        else:
            with registry_lock:  # keep the live-read settings current
                if name in station_registry:
                    station_registry[name]["station"] = desired[name]
            unchanged.append(name)

    if restarted:
        def _restart(name):
            _stop_station(name)
            _start_station(name, desired[name], new_cfg)
        with ThreadPoolExecutor(max_workers=min(16, len(restarted))) as pool:
            list(pool.map(_restart, restarted))

    for name in desired_names - currently_running:
        _start_station(name, desired[name], new_cfg)
        started.append(name)

    if stopped or started or restarted:
        print(f"[RECONCILE] stopped={stopped} started={started} "
              f"restarted={restarted} unchanged={len(unchanged)}")
    return {"stopped": stopped, "started": started,
            "restarted": restarted, "unchanged": unchanged}


# ============================================================
# Live status (Redis pub/sub) — "off air" and "silent right now"
# ============================================================
# The web app subscribes to LIVE_CHANNEL and pushes changes to open pages
# straight away. Current state is also kept in two hashes so a page that
# opens mid-incident gets the full picture immediately:
#   radiolog:live:silent  station -> ISO time silence was detected
#   radiolog:live:offair  station -> ISO time audio stopped arriving
# plus a heartbeat key so the web can tell if the recorder itself is down.

LIVE_CHANNEL    = _rkey("live")
LIVE_SILENT     = _rkey("live", "silent")
LIVE_OFFAIR     = _rkey("live", "offair")
LIVE_HEARTBEAT  = _rkey("live", "heartbeat")
# No new audio for this long = off air. Recordings grow every ~4s (fragment
# cadence, flushed straight to disk — see -flush_packets) and an hourly
# reconnect takes a few seconds, so 12s means something is really wrong, without
# waiting for the 10-minute stall restart.
OFFAIR_AFTER    = 12.0
LIVE_WATCH_EVERY = 2.0

_last_growth: Dict[str, float] = {}     # station -> time its recording last grew
_station_started: Dict[str, float] = {}  # station -> time its threads were started
_offair_since: Dict[str, str] = {}       # stations currently off air (watcher-owned)
_ffmpeg_failed_at: Dict[str, float] = {}  # station -> last time its recording ffmpeg exited with an error
# A failed ffmpeg with no audio for this long = off air immediately (the
# growth timeout above is the backstop for streams that hang without failing).
OFFAIR_FAST_AFTER = 5.0


def live_publish(kind: str, station: str, since: str | None = None):
    """kind: silence_start | silence_end | offair | onair"""
    r = _get_redis(_current_cfg)
    if not r:
        return
    try:
        pipe = r.pipeline()
        if kind == "silence_start":
            pipe.hset(LIVE_SILENT, station, since or utc_iso())
        elif kind == "silence_end":
            pipe.hdel(LIVE_SILENT, station)
        elif kind == "offair":
            pipe.hset(LIVE_OFFAIR, station, since or utc_iso())
        elif kind == "onair":
            pipe.hdel(LIVE_OFFAIR, station)
        pipe.publish(LIVE_CHANNEL, json.dumps({"type": kind, "station": station,
                                               "since": since, "at": utc_iso()}))
        pipe.execute()
    except Exception as e:
        print(f"[LIVE] publish failed ({kind} {station}): {e}")


def _live_reset():
    """Fresh start: nothing is known to be silent/off air until observed.
    Skipped while other recorders are running — the state is theirs too
    (stations this one takes over are cleared as it claims them)."""
    r = _get_redis(_current_cfg)
    if not r:
        return
    try:
        if any(n != NODE_ID for n in _live_nodes(r, time.time())):
            return
        r.delete(LIVE_SILENT, LIVE_OFFAIR)
        r.publish(LIVE_CHANNEL, json.dumps({"type": "reset", "at": utc_iso()}))
    except Exception as e:
        print(f"[LIVE] reset failed: {e}")


def _live_watch_loop():
    """Every couple of seconds: decide which enabled stations are off air
    (thread not running, or no new audio for OFFAIR_AFTER seconds) and
    publish transitions. Also refreshes the recorder heartbeat."""
    while True:
        try:
            now     = time.time()
            # Only stations recorded here; others are their recorder's to judge
            enabled = ({s["name"] for s in (_current_cfg.get("stations") or [])}
                       & _owned_names())
            with registry_lock:
                running = {n for n, e in station_registry.items() if e["threads"][0].is_alive()}
                # Handed over: finished its last segment here and is about to be
                # released (next cluster tick) for another recorder to pick up.
                # Not off air, just moving.
                handed_over = {n for n, e in station_registry.items()
                               if e["drain_event"].is_set() and not e["threads"][0].is_alive()}
            enabled -= handed_over

            for name in enabled:
                ref = max(_last_growth.get(name, 0.0), _station_started.get(name, 0.0))
                failing = (_ffmpeg_failed_at.get(name, 0.0) > _last_growth.get(name, 0.0)
                           and now - ref > OFFAIR_FAST_AFTER)
                off = name not in running or not ref or failing or now - ref > OFFAIR_AFTER
                if off and name not in _offair_since:
                    last = _last_growth.get(name)
                    since = (datetime.fromtimestamp(last, UTC).isoformat().replace("+00:00", "Z")
                             if last else utc_iso())
                    _offair_since[name] = since
                    print(f"[LIVE] {name}: OFF AIR (no audio since {since})")
                    live_publish("offair", name, since)
                elif not off and name in _offair_since:
                    _offair_since.pop(name, None)
                    print(f"[LIVE] {name}: back on air")
                    live_publish("onair", name)

            # Disabled/removed/handed-over stations aren't ours to call off air
            for name in list(_offair_since):
                if name not in enabled:
                    _offair_since.pop(name, None)
                    live_publish("onair", name)

            r = _get_redis(_current_cfg)
            if r:
                r.set(LIVE_HEARTBEAT, utc_iso(), ex=10)
        except Exception as e:
            print(f"[LIVE] watcher error: {e}")
        time.sleep(LIVE_WATCH_EVERY)


# ============================================================
# Cluster — sharing stations between recorders
# ============================================================
# Any number of recorders (normally one per server) can run against the
# same Postgres and Redis, each keeping its recordings on its own disk.
# Each enabled station is recorded by one of them, settled through Redis:
#
#   radiolog:nodes            recorder -> {"url", "seen", "stations"}  (who's alive)
#   radiolog:lease:<station>  recorder name, expires after LEASE_TTL   (who records it)
#
# Every CLUSTER_TICK each recorder renews the leases it holds and claims
# unheld stations until it has its fair share. A recorder above its share
# while another is below it hands the extras over at the end of their
# current segment (normally the top of the hour), so moving a station costs
# the same couple of seconds as an ordinary hourly rotation. A recorder that
# dies stops renewing; once its leases expire the others take its stations.
#
# Recording comes first: if Redis is unreachable a recorder keeps what it's
# recording, and after CLUSTER_STANDALONE_AFTER records every enabled
# station (if the main server is down, this is what keeps the second one
# useful). When Redis is back, any station recorded twice is settled by
# whoever holds its lease.
#
# Pinning: a station whose "recorder" names a live recorder is recorded by
# that one only, outside the even share. If that recorder is gone, the
# station joins the shared pool, and it goes back when the recorder
# returns (at the end of the current segment, like any hand-over). A
# RECORDER_PINNED_ONLY recorder takes nothing but its own pinned stations,
# standalone included.

CLUSTER_TICK             = 3     # seconds
LEASE_TTL                = 30    # seconds
NODE_TIMEOUT             = 20    # seconds without a heartbeat before a recorder counts as gone
NODE_FORGET_AFTER        = 86400 # seconds before a gone recorder is dropped from the list
CLUSTER_STANDALONE_AFTER = 60    # seconds

NODES_KEY = _rkey("nodes")

# Compare-and-act, so a recorder can never extend or delete a lease that
# has meanwhile passed to another one.
_RENEW_LUA   = ("if redis.call('get', KEYS[1]) == ARGV[1] then "
                "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end")
_RELEASE_LUA = ("if redis.call('get', KEYS[1]) == ARGV[1] then "
                "return redis.call('del', KEYS[1]) else return 0 end")

_owned: set = set()             # stations this recorder holds (or, standalone, takes)
_owned_lock     = threading.Lock()
_reconcile_lock = threading.Lock()
_redis_down_since: float | None = None


def _lease_key(station: str) -> str:
    return _rkey("lease", station)


def _owned_names() -> set:
    with _owned_lock:
        return set(_owned)


def _live_nodes(r, now: float) -> Dict[str, Dict[str, Any]]:
    nodes = {}
    for node, raw in r.hgetall(NODES_KEY).items():
        try:
            info = json.loads(raw)
        except ValueError:
            info = {}
        age = now - float(info.get("seen") or 0)
        if age <= NODE_TIMEOUT:
            nodes[node] = info
        elif age > NODE_FORGET_AFTER:
            r.hdel(NODES_KEY, node)
    return nodes


def _clear_stale_live(r, name: str):
    """A station just taken over may carry "silent"/"off air" flags (and an
    open silence event) from a recorder that died mid-incident. This
    recorder will raise them again within seconds if they still apply."""
    try:
        if r.hexists(LIVE_SILENT, name):
            live_publish("silence_end", name)
        if r.hexists(LIVE_OFFAIR, name):
            live_publish("onair", name)
    except Exception as e:
        print(f"[CLUSTER] Could not clear live state for {name}: {e}")
    db.writer.submit("UPDATE silence_events SET end_utc = now() "
                     "WHERE station = %s AND end_utc IS NULL", (name,))


def _cluster_tick() -> None:
    global _redis_down_since
    now     = time.time()
    stations = [s for s in (_current_cfg.get("stations") or []) if s.get("name") and s.get("url")]
    enabled = sorted(s["name"] for s in stations)
    pins    = {s["name"]: s.get("recorder") for s in stations}
    held    = _owned_names()
    mine    = held & set(enabled)

    r = _get_redis(_current_cfg)
    if not r:
        _redis_down_since = _redis_down_since or now
        if now - _redis_down_since >= CLUSTER_STANDALONE_AFTER:
            want = ({n for n in enabled if pins.get(n) == NODE_ID} if PINNED_ONLY
                    else set(enabled))
            if mine != want:
                print(f"[CLUSTER] Redis unreachable for {CLUSTER_STANDALONE_AFTER}s — "
                      + ("recording the stations pinned here" if PINNED_ONLY
                         else "recording every enabled station"))
            mine = want
        with _owned_lock:
            _owned.clear()
            _owned.update(mine)
        return
    _redis_down_since = None

    ttl_ms = LEASE_TTL * 1000
    r.hset(NODES_KEY, NODE_ID, json.dumps({"url": ADVERTISE_URL, "seen": now,
                                           "stations": len(mine), "pinned_only": PINNED_ONLY,
                                           "version": APP_VERSION}))
    nodes = _live_nodes(r, now)
    nodes.setdefault(NODE_ID, {})

    with registry_lock:
        entries = dict(station_registry)

    for name in held - mine:  # disabled or removed: free it straight away
        r.eval(_RELEASE_LUA, 1, _lease_key(name), NODE_ID)

    # Leases we hold: renew, re-take if expired (Redis blip), or give up if
    # another recorder has it — it's recording that station too, and two
    # recorders on one station is the thing to avoid.
    for name in sorted(mine):
        if r.eval(_RENEW_LUA, 1, _lease_key(name), NODE_ID, ttl_ms):
            continue
        if r.set(_lease_key(name), NODE_ID, nx=True, px=ttl_ms):
            continue
        print(f"[CLUSTER] {name} is held by {r.get(_lease_key(name))} — stopping it here")
        mine.discard(name)

    # Finished handovers: the station recorded to the end of its segment
    # and stopped, so let it go for another recorder to pick up.
    for name, e in entries.items():
        if name in mine and e["drain_event"].is_set() and not e["threads"][0].is_alive():
            r.eval(_RELEASE_LUA, 1, _lease_key(name), NODE_ID)
            mine.discard(name)
            print(f"[CLUSTER] Released {name}")

    owners = dict(zip(enabled, r.mget([_lease_key(n) for n in enabled]))) if enabled else {}

    def home(name):
        """The live recorder this station is pinned to, else None."""
        p = pins.get(name)
        return p if p and p in nodes else None

    def allowed(name):
        h = home(name)
        return h == NODE_ID if h else not PINNED_ONLY

    # The even share covers unpinned stations (and pinned ones whose
    # recorder is down), split between recorders that aren't pinned-only.
    pool    = {n for n in enabled if home(n) is None}
    general = {n for n, i in nodes.items() if not i.get("pinned_only")} - {NODE_ID}
    if not PINNED_ONLY:
        general.add(NODE_ID)
    counts = {n: 0 for n in general}
    for name in pool:
        if owners.get(name) in counts:
            counts[owners[name]] += 1
    if NODE_ID in counts:
        counts[NODE_ID] = len(mine & pool)
    share = -(-len(pool) // len(general)) if general else 0  # ceil: stations per recorder

    # Claim unheld stations up to our share. Two recorders may go for the
    # same one; SET NX lets exactly one win.
    for name in enabled:
        owner = owners.get(name)
        if name in mine or owner not in (None, NODE_ID):
            continue
        if owner == NODE_ID:
            # Still ours from before this recorder restarted: carry on.
            if r.eval(_RENEW_LUA, 1, _lease_key(name), NODE_ID, ttl_ms):
                mine.add(name)
                # Only even-share stations count towards the share; a pinned-only
                # recorder has no share at all (it isn't in counts).
                if NODE_ID in counts and name in pool:
                    counts[NODE_ID] += 1
                _clear_stale_live(r, name)
                print(f"[CLUSTER] Resumed {name}")
            continue
        if not allowed(name):
            continue
        if home(name) == NODE_ID:  # pinned here: always ours, outside the share
            if r.set(_lease_key(name), NODE_ID, nx=True, px=ttl_ms):
                mine.add(name)
                _clear_stale_live(r, name)
                print(f"[CLUSTER] Claimed {name} (pinned here)")
            continue
        others = [c for n, c in counts.items() if n != NODE_ID]
        if counts[NODE_ID] < share or not others or counts[NODE_ID] <= min(others):
            if r.set(_lease_key(name), NODE_ID, nx=True, px=ttl_ms):
                mine.add(name)
                counts[NODE_ID] += 1
                _clear_stale_live(r, name)
                print(f"[CLUSTER] Claimed {name}")

    draining = {n for n, e in entries.items() if n in mine and e["drain_event"].is_set()}

    # Stations that belong elsewhere (pinned to another live recorder, or
    # not pinned here on a pinned-only recorder): hand them over at the end
    # of their current segment.
    for name in sorted(mine - draining):
        if name in entries and not allowed(name):
            print(f"[CLUSTER] Handing {name} over at the end of its current segment "
                  f"({'pinned to ' + home(name) if home(name) else 'not pinned here'})")
            entries[name]["drain_event"].set()
            draining.add(name)

    # Over our share of the pool while another recorder is under it: hand
    # the extras over at the end of their current segment.
    if NODE_ID in counts:
        room     = sum(max(0, share - c) for n, c in counts.items() if n != NODE_ID)
        excess   = min(counts[NODE_ID] - share, room) - len(draining & pool)
        candidates = [n for n in sorted((mine & pool) - draining, reverse=True) if n in entries]
        for name in candidates[:max(0, excess)]:
            print(f"[CLUSTER] Handing {name} over at the end of its current segment")
            entries[name]["drain_event"].set()

    with _owned_lock:
        _owned.clear()
        _owned.update(mine)


def cluster_sync() -> Dict[str, Any]:
    """One cluster pass, then start/stop stations to match what we hold."""
    try:
        _cluster_tick()
    except Exception as e:
        print(f"[CLUSTER] Tick failed: {e}")
    return reconcile(_current_cfg)


def _cluster_loop():
    while True:
        time.sleep(CLUSTER_TICK)
        try:
            cluster_sync()
        except Exception as e:
            print(f"[CLUSTER] Sync failed: {e}")


# ============================================================
# Flask API
# ============================================================

_flask_app = Flask(__name__)


@_flask_app.before_request
def _check_token():
    """The control API can stop stations, so it requires the shared token
    the web app holds. It should also never be published outside the
    Docker network (see docker-compose.yml)."""
    if not RECORDER_API_TOKEN:
        return None  # warned about at startup
    import hmac
    sent = request.headers.get("X-Recorder-Token", "")
    if not hmac.compare_digest(sent, RECORDER_API_TOKEN):
        return jsonify({"status": "error", "message": "unauthorised"}), 401
    return None


@_flask_app.route("/reload", methods=["POST"])
def api_reload():
    try:
        global _current_cfg
        _current_cfg = load_config()
        result = cluster_sync()  # claims newly enabled stations straight away
        return jsonify({"status": "ok", "node": NODE_ID, "result": result}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@_flask_app.route("/status", methods=["GET"])
def api_status():
    """Thread liveness merged with rich Redis status fields."""
    cfg = _current_cfg

    with registry_lock:
        thread_status = {}
        for name, entry in station_registry.items():
            t_rec, t_meta = entry["threads"]
            meta_expected = (entry["station"].get("metadataType") or "") not in ("none", "copy")
            thread_status[name] = {
                # the recorder (which also does silence detection) must be
                # alive; the metadata thread exits by design when metadata
                # is disabled
                "running":  t_rec.is_alive(),
                "threads":  sum(1 for t in entry["threads"] if t.is_alive()),
                "threads_expected": 2 if meta_expected else 1,
                "silent":   entry["silence_event"].is_set(),
                "handing_over": entry["drain_event"].is_set(),
                "node":     NODE_ID,
            }

    # Only this recorder's stations: the rest are dropped by the merge below anyway.
    redis_status = {s["name"]: s for s in status_get_all(cfg, names=list(thread_status))}
    merged = [{**redis_status.get(name, {}), **ts, "name": name}
              for name, ts in thread_status.items()]
    return jsonify({
        "status": "ok",
        "node": NODE_ID,
        "stations": merged,
        "db_write_backlog": db.writer.backlog,
        "finalise_backlog": _finalise_q.qsize(),
    }), 200


@_flask_app.route("/now-playing", methods=["GET"])
def api_now_playing():
    return jsonify({"status": "ok", "now_playing": get_now_playing_all()}), 200


@_flask_app.route("/redis", methods=["GET"])
def api_redis_health():
    """Report Redis connectivity and basic stats."""
    cfg = _current_cfg
    r   = _get_redis(cfg)
    if not r:
        return jsonify({
            "status":    "disconnected",
            "available": REDIS_AVAILABLE,
            "reason":    "redis-py not installed" if not REDIS_AVAILABLE
                         else "Redis unreachable",
        }), 503
    try:
        r.ping()
        info = r.info("server")
        mem  = r.info("memory")
        return jsonify({
            "status":        "connected",
            "host":          cfg.get("redis", {}).get("host", "localhost"),
            "port":          cfg.get("redis", {}).get("port", 6379),
            "redis_version": info.get("redis_version"),
            "uptime_days":   round(info.get("uptime_in_seconds", 0) / 86400, 1),
            "used_memory":   mem.get("used_memory_human"),
            "peak_memory":   mem.get("used_memory_peak_human"),
            "keys":          r.dbsize(),
        }), 200
    except Exception as e:
        return jsonify({"status": "error", "detail": str(e)}), 503


@_flask_app.route("/restart/<station_name>", methods=["POST"])
def api_restart(station_name: str):
    """Stop + start one station with its current config (e.g. to clear a
    stuck stream) without touching the others."""
    cfg     = _current_cfg
    station = next((s for s in cfg.get("stations", []) if s.get("name") == station_name), None)
    if not station:
        return jsonify({"status": "error",
                        "message": f"{station_name} is not an enabled station"}), 404
    if station_name not in _owned_names():
        return jsonify({"status": "error",
                        "message": f"{station_name} isn't recorded by {NODE_ID}"}), 409
    _stop_station(station_name)
    _start_station(station_name, station, cfg)
    return jsonify({"status": "ok", "restarted": station_name}), 200


# Recordings on this recorder's disk, for the web app on the main server,
# which passes them on to the browser (see "Cluster"). Same token as the rest
# of the API. Range requests are supported, so seeking works through the proxy.
_FILE_RE = re.compile(r"^[A-Za-z0-9_-]+/\d{4}/\d{2}/\d{2}/"
                      r"\d{2}-\d{2}-\d{2}(?:-2)?\.(m4a|mp3|ogg|opus|aac)$")
_FILE_MIME = {"m4a": "audio/mp4", "mp3": "audio/mpeg", "ogg": "audio/ogg",
              "opus": "audio/ogg", "aac": "audio/aac"}


@_flask_app.route("/files/<path:rel>", methods=["GET"])
def api_file(rel: str):
    m    = _FILE_RE.match(rel)
    root = os.path.realpath(BASE_DIR)
    path = os.path.realpath(os.path.join(root, rel))
    if not m or not path.startswith(root + os.sep) or not os.path.isfile(path):
        return jsonify({"status": "error", "message": "not found"}), 404
    return send_file(path, mimetype=_FILE_MIME[m.group(1)], conditional=True, max_age=0)


@_flask_app.route("/files-list/<station>/<day>", methods=["GET"])
def api_file_list(station: str, day: str):
    """A station-local day's files on this disk (YYYY-MM-DD), including
    ones the database doesn't know about yet."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", station) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return jsonify({"status": "error", "message": "bad station or date"}), 400
    y, mo, d = day.split("-")
    day_dir  = os.path.join(BASE_DIR, station, y, mo, d)
    files    = []
    if os.path.isdir(day_dir):
        for f in os.listdir(day_dir):
            if not _FILE_RE.match(f"{station}/{y}/{mo}/{d}/{f}"):
                continue
            try:
                st = os.stat(os.path.join(day_dir, f))
            except OSError:
                continue
            files.append({"file": f, "size": st.st_size, "mtime": st.st_mtime})
    return jsonify({"status": "ok", "node": NODE_ID, "files": files})


def _run_flask():
    """Served by waitress rather than Flask's built-in development server.
    With several recorders the API streams whole hour-long recordings to the
    web app (often over a VPN or tunnel); waitress has a fixed thread pool and drops
    connections that go quiet, where the development server starts a thread
    per request with no limits or timeouts."""
    from waitress import serve
    port = int(os.environ.get("RELOAD_API_PORT", 5001))
    print(f"[INIT] Reload API listening on :{port}")
    serve(_flask_app, host="0.0.0.0", port=port, ident=None,
          threads=int(os.environ.get("API_THREADS", 16)),
          channel_timeout=120,    # drop a connection with no traffic for 2 minutes
          connection_limit=200)


# ============================================================
# Main
# ============================================================

def _init_database():
    """Apply the schema (idempotent). Retries briefly so a recorder that
    starts a moment before Postgres still sets things up, but never blocks
    recording for long — load_config() has cache/YAML fallbacks."""
    for attempt in range(1, 7):
        try:
            db.apply_schema()
            print("[DB] Schema ready")
            return True
        except Exception as e:
            print(f"[DB] Not ready (attempt {attempt}/6): {e}")
            time.sleep(5)
    print("[DB] Continuing without database — writes will queue until it's back")
    return False


def main():
    global _current_cfg

    if not RECORDER_API_TOKEN:
        print("[WARN] RECORDER_API_TOKEN is not set — the control API is unauthenticated. "
              "Set it (and the same value on the web container).")

    db_ok = _init_database()
    db.writer.start()
    threading.Thread(target=_finaliser_loop, daemon=True, name="finaliser").start()
    if db_ok:
        _recover_unfinalised_segments()

    cfg          = load_config()
    _current_cfg = cfg
    stations     = cfg.get("stations", [])

    print(f"[INIT] {len(stations)} enabled stations")
    if not stations:
        print("[WARN] No enabled stations — add some in the admin panel")

    # Eagerly test Redis at startup so connection status is visible in logs
    # before any station threads run. _get_redis() is otherwise lazy.
    r = _get_redis(cfg)
    if r:
        try:
            info = r.info("server")
            mem  = r.info("memory")
            print(f"[REDIS] OK — version={info.get('redis_version')} "
                  f"memory={mem.get('used_memory_human')} "
                  f"keys={r.dbsize()}")
        except Exception as e:
            print(f"[REDIS] Connected but info failed: {e}")
    elif not REDIS_AVAILABLE:
        print("[REDIS] redis-py not installed — status/caches disabled")
    else:
        redis_cfg = cfg.get("redis", {})
        print(f"[REDIS] Could not connect to {redis_cfg.get('host','localhost')}:"
              f"{redis_cfg.get('port',6379)} — status/caches degraded")

    threading.Thread(target=_run_flask, daemon=True, name="flask-api").start()
    threading.Thread(target=daily_digest_loop, args=(cfg, stations),
                     daemon=True, name="digest").start()
    threading.Thread(target=_housekeeping_loop, daemon=True, name="housekeeping").start()
    _live_reset()

    # The cluster decides which stations this recorder takes (all of them
    # when it's the only one), then keeps that up to date.
    print(f"[CLUSTER] This recorder is '{NODE_ID}' ({ADVERTISE_URL})"
          + (" — pinned stations only" if PINNED_ONLY else ""))
    cluster_sync()
    threading.Thread(target=_cluster_loop, daemon=True, name="cluster").start()

    # Started after the stations so none is judged before it has begun.
    threading.Thread(target=_live_watch_loop, daemon=True, name="live-watch").start()

    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()