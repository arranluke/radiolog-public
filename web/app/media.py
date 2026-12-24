"""Recordings: per-day segment lists, station timezones and safe file paths."""

import os
import re
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import config, db, recorder_client

STATION_RE = re.compile(r"^[A-Za-z0-9_-]+$")
DATE_RE    = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Station/YYYY/MM/DD/HH-MM-SS[-2].ext — the recorder's naming (older
# archives may still hold opus/ogg/mp3 from before the move to AAC).
REL_RE     = re.compile(r"^([A-Za-z0-9_-]+)/(\d{4})/(\d{2})/(\d{2})/"
                        r"((\d{2})-(\d{2})-(\d{2})(?:-2)?\.(m4a|mp3|ogg|opus|aac))$")
MIME = {"m4a": "audio/mp4", "mp3": "audio/mpeg", "ogg": "audio/ogg",
        "opus": "audio/ogg", "aac": "audio/aac"}


def station_tz(name: str) -> ZoneInfo:
    row = db.one("SELECT timezone FROM stations WHERE name = %s", (name,))
    try:
        return ZoneInfo((row or {}).get("timezone") or config.DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(config.DEFAULT_TZ)


def local_today(tz: ZoneInfo) -> str:
    return datetime.now(tz).strftime("%Y-%m-%d")


def parse_date(s: str) -> date | None:
    if not s or not DATE_RE.match(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def day_bounds(tz: ZoneInfo, d: date) -> tuple[datetime, datetime]:
    """Station-local midnight → next local midnight, as aware datetimes.
    zoneinfo resolves the right offset on each side, so DST days are 23/25h."""
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    nxt   = d + timedelta(days=1)
    end   = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return start, end


def iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def abs_path(rel: str) -> str | None:
    """Resolve a recordings-relative path, refusing anything outside the root."""
    p = os.path.realpath(os.path.join(config.RECORDINGS_ROOT, rel))
    if not p.startswith(config.RECORDINGS_ROOT + os.sep):
        return None
    return p


def find_file(rel: str) -> str | None:
    """The recording's path if it's on this server's disk."""
    p = abs_path(rel)
    return p if p and os.path.isfile(p) else None


def remote_url(rel: str) -> str | None:
    """Where to fetch a recording that's on another recorder's disk (each
    recorder keeps its own), or None if that recorder isn't running."""
    row = db.one("SELECT node FROM segments WHERE rel_path = %s", (rel,))
    url = recorder_client.remote_nodes().get((row or {}).get("node"))
    return recorder_client.file_url(url, rel) if url else None


# The file cut at midnight can start a moment before it: its start is set to
# when its first audio was sent, and a server sends several seconds at once
# to a new connection. It's still the new day's file, and in its folder.
MIDNIGHT_SLACK = timedelta(seconds=60)


def _belongs_to(row: dict, d: date, start: datetime, end: datetime) -> bool:
    """Is this file part of day d (start to end)? By its start, except just
    before midnight, where its folder (the station-local date) decides."""
    m = REL_RE.match(row["rel_path"])
    folder = m and "-".join(m.group(2, 3, 4))
    if row["start_utc"] < start:
        return folder == f"{d:%Y-%m-%d}"
    if row["start_utc"] >= end - MIDNIGHT_SLACK:
        return folder != f"{d + timedelta(days=1):%Y-%m-%d}"
    return True


def segments_for_day(station: str, d: date, tz: ZoneInfo | None = None) -> list[dict]:
    """All recorded files for a station's local day, from the database plus
    any files on disk the database doesn't know about (e.g. written while
    Postgres was unreachable, or from before the import). A station that
    moved between recorders has files on more than one server; the other
    recorders' are listed over HTTP, and are left out while one is down."""
    tz = tz or station_tz(station)
    start, end = day_bounds(tz, d)
    rows = db.q(
        "SELECT rel_path, start_utc, end_utc, bitrate, size_bytes, duration_s, state "
        "FROM segments WHERE station = %s AND start_utc >= %s AND start_utc < %s",
        (station, start - MIDNIGHT_SLACK, end),
    )
    rows = [r for r in rows if _belongs_to(r, d, start, end)]
    remote = recorder_client.remote_day_files(station, f"{d:%Y-%m-%d}")
    out: dict[str, dict] = {}
    for r in rows:
        if not find_file(r["rel_path"]) and r["rel_path"] not in remote:
            continue
        out[r["rel_path"]] = {
            "file":      os.path.basename(r["rel_path"]),
            "rel":       r["rel_path"],
            "start_iso": iso_z(r["start_utc"]),
            "end_iso":   iso_z(r["end_utc"]),
            "duration":  r["duration_s"],
            "bitrate":   r["bitrate"],
            "size":      r["size_bytes"],
            "state":     r["state"],
        }

    # Files the database doesn't know — folder is the station-local date.
    found = []  # (rel, filename, source path or URL, size, mtime, node)
    day_dir = os.path.join(config.RECORDINGS_ROOT, station, f"{d:%Y}", f"{d:%m}", f"{d:%d}")
    if os.path.isdir(day_dir):
        for f in os.listdir(day_dir):
            full = os.path.join(day_dir, f)
            try:
                st = os.stat(full)
            except OSError:
                continue
            found.append((f"{station}/{d:%Y}/{d:%m}/{d:%d}/{f}", f, full,
                          st.st_size, st.st_mtime, config.LOCAL_NODE))
    for rel, info in remote.items():
        found.append((rel, os.path.basename(rel), info["url"],
                      info["size"], info["mtime"], info["node"]))

    probes: dict[str, Future] = {}
    for rel, f, source, size, mtime, node in found:
        m = REL_RE.match(rel)
        if not m or rel in out:
            continue
        hh, mm, ss = int(m.group(6)), int(m.group(7)), int(m.group(8))
        try:
            local = datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=tz)
        except ValueError:
            continue
        state = "recording" if time.time() - mtime < 120 else "final"
        if state == "final" and len(probes) < MAX_PROBES_PER_REQUEST:
            probes[rel] = _probe(station, rel, source, local, size, node)
        out[rel] = {
            "file": f, "rel": rel, "start_iso": iso_z(local), "end_iso": None,
            "duration": None, "bitrate": None, "size": size, "state": state,
        }

    # Wait a few seconds at most. Files not measured by then are listed
    # without a length (the player uses the next file's start, and learns
    # the real length when it plays one); their measuring carries on in the
    # background and is in the index for the next load.
    if probes:
        wait(probes.values(), timeout=PROBE_BUDGET_SECONDS)
    for rel, fut in probes.items():
        duration = fut.result() if fut.done() and not fut.exception() else None
        if duration:
            start = parse_iso(out[rel]["start_iso"])
            out[rel].update(duration=duration,
                            end_iso=iso_z(start + timedelta(seconds=duration)))
    return sorted(out.values(), key=lambda s: s["start_iso"])


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# Finished files on disk that the index doesn't know about (written while
# Postgres was down, or from before the import) are measured once and added
# to the index, so the timeline shows their real length and the next load
# doesn't need to probe them again. Up to 48 per page load, measured 8 at a
# time, and a page waits at most PROBE_BUDGET_SECONDS for them (they used to
# be measured one by one, which for other recorders' files over a slow link
# could hold a playlist request for minutes).
MAX_PROBES_PER_REQUEST = 48
PROBE_BUDGET_SECONDS   = 5
_probe_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="probe")
_probing: dict[str, Future] = {}   # rel -> measurement in progress, shared by all requests
_probing_lock = threading.Lock()


def _probe(station: str, rel: str, source: str, start: datetime, size: int, node: str) -> Future:
    """Measure a file in the background, at most once at a time per file."""
    with _probing_lock:
        fut = _probing.get(rel)
        if fut is not None:
            return fut
        fut = _probe_pool.submit(_index_disk_file, station, rel, source, start, size, node)
        _probing[rel] = fut
    # Outside the lock: a callback on an already-finished future runs right
    # here, and it takes the lock itself.
    fut.add_done_callback(lambda f: _forget_probe(rel, f))
    return fut


def _forget_probe(rel: str, fut: Future) -> None:
    with _probing_lock:
        if _probing.get(rel) is fut:
            del _probing[rel]


def _index_disk_file(station: str, rel: str, source: str, start: datetime, size: int,
                     node: str) -> float | None:
    """source: a local path, or another recorder's /files URL."""
    auth = (["-headers", recorder_client.AUTH_HEADER + "\r\n"]
            if source.startswith(("http://", "https://")) else [])
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", *auth, "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", source],
            capture_output=True, text=True, timeout=15).stdout.strip()
        duration = float(out) if out and out != "N/A" else None
    except Exception:
        return None
    if not duration:
        return None
    try:
        db.ex("INSERT INTO segments (station, rel_path, start_utc, end_utc, size_bytes, duration_s, state, node) "
              "VALUES (%s, %s, %s, %s, %s, %s, 'final', %s) ON CONFLICT (rel_path) DO NOTHING",
              (station, rel, start, start + timedelta(seconds=duration), size, duration, node))
    except Exception as e:
        print(f"[INDEX] could not index {rel}: {e}")
    return duration


def segment_state(rel: str) -> str | None:
    row = db.one("SELECT state FROM segments WHERE rel_path = %s", (rel,))
    return row["state"] if row else None
