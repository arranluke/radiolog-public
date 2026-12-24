"""Clip creation (ported from api.php apiClip).

A clip is a station + local date + wall-clock range. Segments rotate
hourly, so a range can span several files: they're stitched with the
concat demuxer, the range is cut out, and it's encoded once to MP3.
Jobs run in a small thread pool; status lives in the `clips` table.
"""

import html
import os
import re
import secrets
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import config, db, mailer, media, recorder_client

_pool = ThreadPoolExecutor(max_workers=config.CLIP_WORKERS, thread_name_prefix="clip")
CLIPS_DIR = "_clips"
HMS_RE = re.compile(r"^(\d+(:\d{1,2}){0,2}(\.\d+)?)$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ClipError(Exception):
    pass


def hms_to_seconds(t: str) -> float | None:
    t = (t or "").strip()
    if not HMS_RE.match(t):
        return None
    secs = 0.0
    for part in t.split(":"):
        secs = secs * 60 + float(part)
    return secs


def create(user: dict, station: str, date_str: str, start: str, end: str,
           notify_email: str, base_url: str) -> dict:
    d = media.parse_date(date_str)
    if not d or not media.STATION_RE.match(station):
        raise ClipError("Invalid station or date")
    wall_start, wall_end = hms_to_seconds(start), hms_to_seconds(end)
    if wall_start is None or wall_end is None or wall_end <= wall_start:
        raise ClipError("Invalid time range")
    if wall_end - wall_start > config.MAX_CLIP_SECONDS:
        raise ClipError(f"Clips are limited to {config.MAX_CLIP_SECONDS // 60} minutes")
    notify_email = (notify_email or "").strip()
    if notify_email and not EMAIL_RE.match(notify_email):
        raise ClipError("Invalid email address")

    tz = media.station_tz(station)
    day_start, _ = media.day_bounds(tz, d)
    usable = []
    for seg in media.segments_for_day(station, d, tz):
        # Local path, or the URL of a file on another recorder's disk
        p = media.find_file(seg["rel"]) or media.remote_url(seg["rel"])
        if not p:
            continue
        seg_start = datetime.fromisoformat(seg["start_iso"].replace("Z", "+00:00"))
        usable.append({"abs": p, "offset": (seg_start - day_start).total_seconds(),
                       "duration": seg["duration"]})
    if not usable:
        raise ClipError("No recordings for that date")

    usable.sort(key=lambda s: s["offset"])
    for i, seg in enumerate(usable):
        # Each file runs for as long as its audio does, or until the next one
        # starts if they overlap. One still being recorded has no length yet.
        seg["end"] = seg["offset"] + (seg["duration"] or 86400)
        if i + 1 < len(usable):
            seg["end"] = min(seg["end"], usable[i + 1]["offset"])
    overlapping = [s for s in usable if s["offset"] < wall_end and s["end"] > wall_start]
    if not overlapping:
        raise ClipError("Requested range has no recorded audio")

    clip_id = secrets.token_hex(16)
    rel_dir = f"{CLIPS_DIR}/{station}"
    os.makedirs(os.path.join(config.RECORDINGS_ROOT, rel_dir), exist_ok=True)
    rel_path = f"{rel_dir}/{station}-{clip_id[:12]}.mp3"

    db.ex("INSERT INTO clips (id, station, local_date, start_hms, end_hms, rel_path, "
          "notify_email, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
          (clip_id, station, d, start, end, rel_path, notify_email or None, user["id"]))

    _pool.submit(_run, clip_id, overlapping, wall_start, wall_end, rel_path,
                 station, start, end, notify_email, base_url)
    return {"id": clip_id}


def _run(clip_id, overlapping, wall_start, wall_end, rel_path, station,
         start, end, notify_email, base_url):
    out_abs  = os.path.join(config.RECORDINGS_ROOT, rel_path)
    parts    = out_abs + ".parts"
    try:
        # Hours recorded on another server are fetched first, so ffmpeg
        # only ever works on local files.
        for i, seg in enumerate(overlapping):
            if seg["abs"].startswith(("http://", "https://")):
                os.makedirs(parts, exist_ok=True)
                local = os.path.join(parts, f"{i:03d}{os.path.splitext(seg['abs'])[1]}")
                recorder_client.download(seg["abs"], local)
                seg["abs"] = local

        # Cut each file to its own part of the range, then join them: where
        # nothing was recorded in between, the clip is that much shorter
        # rather than running on past the end that was asked for.
        inputs = []
        for seg in overlapping:
            frm, to = max(wall_start, seg["offset"]), min(wall_end, seg["end"])
            inputs += ["-ss", f"{frm - seg['offset']:.3f}", "-t", f"{to - frm:.3f}", "-i", seg["abs"]]
        n = len(overlapping)
        join = "".join(f"[{i}:a:0]" for i in range(n)) + f"concat=n={n}:v=0:a=1[out]"
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs,
               "-filter_complex", join, "-map", "[out]",
               "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", "-ac", "2", out_abs]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if res.returncode != 0 or not os.path.isfile(out_abs):
            raise RuntimeError(res.stderr.strip()[-300:] or "ffmpeg failed")

        db.ex("UPDATE clips SET status = 'done', size_bytes = %s, finished_at = now() "
              "WHERE id = %s", (os.path.getsize(out_abs), clip_id))
    except Exception as e:
        print(f"[CLIP] {clip_id} failed: {e}")
        db.ex("UPDATE clips SET status = 'error', message = %s, finished_at = now() "
              "WHERE id = %s", (str(e)[:500], clip_id))
        return
    finally:
        shutil.rmtree(parts, ignore_errors=True)

    if notify_email:
        _email(notify_email, station, start, end, f"{base_url.rstrip('/')}/c/{clip_id}")
    cleanup_old()


def _station_label(station: str) -> str:
    """Display name from the admin panel, falling back to the folder name
    (also if the lookup fails — a name is better than no email)."""
    try:
        row = db.one("SELECT display_name FROM stations WHERE name = %s", (station,))
        return (row or {}).get("display_name") or station
    except Exception:
        return station


def _email(to: str, station: str, start: str, end: str, url: str) -> None:
    station = _station_label(station)
    s, u = html.escape(station), html.escape(url)
    try:
        mailer.send(
            to, f"Your clip from {station} is ready",
            f"Your clip is ready.\n\n  Station: {station}\n  Time:    {start} – {end}\n"
            f"  Download: {url}\n",
            f"""<html><body style="font-family:sans-serif;color:#333">
<h2>Your clip is ready</h2>
<table cellpadding="6"><tr><td><b>Station</b></td><td>{s}</td></tr>
<tr><td><b>Time</b></td><td>{html.escape(start)} – {html.escape(end)}</td></tr></table>
<p><a href="{u}" style="background:#0d6efd;color:#fff;padding:.5em 1.2em;border-radius:6px;
text-decoration:none">Download clip</a></p></body></html>""")
    except Exception as e:
        print(f"[CLIP] email to {to} failed: {e}")


def cleanup_old() -> None:
    """Delete clips (files + rows) older than the configured retention, and
    mark jobs orphaned by a web restart as failed."""
    try:
        days = int(db.get_settings()["clips"].get("retention_days") or 30)
        for r in db.q("SELECT id, rel_path FROM clips WHERE created_at < now() - make_interval(days => %s)",
                      (days,)):
            p = media.abs_path(r["rel_path"]) if r["rel_path"] else None
            if p and os.path.isfile(p):
                os.remove(p)
            db.ex("DELETE FROM clips WHERE id = %s", (r["id"],))
        db.ex("UPDATE clips SET status = 'error', message = 'Interrupted by a restart' "
              "WHERE status = 'pending' AND created_at < now() - interval '1 hour'")
    except Exception as e:
        print(f"[CLIP] cleanup failed: {e}")
