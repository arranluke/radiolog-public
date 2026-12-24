"""
Convert existing recordings to the fast-loading layout and index them.

  docker compose exec recorder python tools/optimise_archive.py --dry-run
  docker compose exec recorder python tools/optimise_archive.py
  docker compose exec recorder python tools/optimise_archive.py --station MyStation

For every finished recording (anything not modified in the last 2 hours):
  * .m4a files still in the fragmented recording layout are remuxed to a
    normal faststart MP4 — stream copy, the AAC audio itself is untouched,
    same file name. This is what makes old recordings load and seek quickly.
  * its real duration and size are stored in the index (and files the index
    didn't know about are added), so the player timeline is exact.

Safe to run while recording and safe to re-run: files already done are
skipped after a quick header check. Nothing is deleted.
"""

import argparse
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db       # noqa: E402
import mp4util  # noqa: E402

ROOT = "/recordings"
NAME_RE = re.compile(r"^(\d{2})-(\d{2})-(\d{2})(?:-2)?\.(m4a|mp3|ogg|opus|aac)$")
MIN_AGE = 2 * 3600  # never touch files that might still be recording


def station_zones():
    zones = {}
    for r in db.fetch_all("SELECT name, timezone FROM stations"):
        try:
            zones[r["name"]] = ZoneInfo(r["timezone"])
        except Exception:
            pass
    return zones


def find_files(station_filter):
    for station in sorted(os.listdir(ROOT)):
        if station.startswith("_") or (station_filter and station != station_filter):
            continue
        sroot = os.path.join(ROOT, station)
        if not os.path.isdir(sroot):
            continue
        for dirpath, _, files in os.walk(sroot):
            parts = os.path.relpath(dirpath, sroot).split(os.sep)
            if len(parts) != 3 or not all(p.isdigit() for p in parts):
                continue
            for f in sorted(files):
                m = NAME_RE.match(f)
                if m:
                    yield station, parts, f, m


def process(station, parts, fname, m, zone, known, dry_run):
    full = os.path.join(ROOT, station, *parts, fname)
    rel = "/".join([station, *parts, fname])
    try:
        if time.time() - os.path.getmtime(full) < MIN_AGE:
            return "recent", rel
    except OSError:
        return "gone", rel

    is_m4a = m.group(4) == "m4a"
    needs = is_m4a and mp4util.needs_remux(full)
    have = known.get(rel)
    if not needs and have and have["duration_s"] and have["state"] == "final":
        return "ok", rel
    if dry_run:
        return ("would-remux" if needs else "would-index"), rel

    if needs and not mp4util.remux_faststart(full):
        return "remux-failed", rel
    duration = mp4util.probe_duration(full)
    size = os.path.getsize(full)

    if have:
        db.fetch_all("UPDATE segments SET size_bytes = %s, duration_s = %s, state = 'final', "
                     "end_utc = CASE WHEN %s::real IS NULL THEN end_utc "
                     "ELSE start_utc + make_interval(secs => %s::real) END "
                     "WHERE rel_path = %s RETURNING id", (size, duration, duration, duration, rel))
    else:
        y, mo, d = (int(x) for x in parts)
        hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
        start = datetime(y, mo, d, hh, mm, ss, tzinfo=zone)
        end = start + timedelta(seconds=duration) if duration else None
        db.fetch_all("INSERT INTO segments (station, rel_path, start_utc, end_utc, size_bytes, "
                     "duration_s, state) VALUES (%s, %s, %s, %s, %s, %s, 'final') "
                     "ON CONFLICT (rel_path) DO NOTHING RETURNING id",
                     (station, rel, start, end, size, duration))
    return ("remuxed" if needs else "indexed"), rel


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="report what would change, change nothing")
    ap.add_argument("--station", help="only this station")
    ap.add_argument("--workers", type=int, default=2,
                    help="files processed in parallel (default 2 — keeps disk load low while recording)")
    args = ap.parse_args()

    db.apply_schema()
    zones = station_zones()
    default_zone = ZoneInfo("Europe/London")
    known = {r["rel_path"]: r for r in db.fetch_all(
        "SELECT rel_path, duration_s, state FROM segments" +
        (" WHERE station = %s" if args.station else ""), (args.station,) if args.station else ())}

    files = list(find_files(args.station))
    print(f"{len(files)} recordings found{' for ' + args.station if args.station else ''}"
          f"{' (dry run)' if args.dry_run else ''}")
    counts, t0 = {}, time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [pool.submit(process, st, parts, f, m, zones.get(st, default_zone), known, args.dry_run)
                for st, parts, f, m in files]
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                result, rel = fut.result()
            except Exception as e:
                result, rel = "error", str(e)
            counts[result] = counts.get(result, 0) + 1
            if result in ("remux-failed", "error"):
                print(f"  ! {result}: {rel}")
            if i % 250 == 0 or i == len(futs):
                rate = i / max(1e-6, time.time() - t0)
                print(f"  {i}/{len(futs)}  ({rate:.1f} files/s)  " +
                      ", ".join(f"{k} {v}" for k, v in sorted(counts.items())), flush=True)
    print("Done." if not args.dry_run else "Dry run finished — run without --dry-run to apply.")


if __name__ == "__main__":
    main()
