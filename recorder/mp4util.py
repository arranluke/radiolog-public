"""
mp4util.py — container-level helpers for finished recording segments.

While a segment is being recorded it's written as *fragmented* MP4
(empty moov + one moof/mdat pair every 4s). That's deliberate: a killed
ffmpeg still leaves a playable file. But a fragmented file has no sample
index and no duration up front, so browsers have to walk hundreds of
fragments to find the duration or seek — that's the slow loading.

Once a segment is finished we remux it (stream copy, no re-encode) into a
normal MP4 with the moov index at the front ("faststart"). Same AAC audio,
same .m4a name — just a container that seeks with a single range request.
This is also the layout iOS Safari handles best.
"""

import os
import struct
import subprocess

REMUX_TIMEOUT = 300  # seconds — a 1h segment remuxes in well under a second locally


def top_level_boxes(path: str, limit: int = 20000) -> list[str]:
    """Return the sequence of top-level MP4 box types, e.g. ['ftyp','moov','mdat']."""
    types: list[str] = []
    try:
        size_total = os.path.getsize(path)
        with open(path, "rb") as f:
            pos = 0
            while pos + 8 <= size_total and len(types) < limit:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size, btype = struct.unpack(">I4s", hdr)
                if size == 1:  # 64-bit largesize follows
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                elif size == 0:  # box runs to end of file
                    size = size_total - pos
                if size < 8:
                    break  # corrupt / truncated — stop walking
                types.append(btype.decode("latin-1"))
                pos += size
    except OSError:
        pass
    return types


def needs_remux(path: str) -> bool:
    """True if the file is fragmented, or has its index after the audio."""
    types = top_level_boxes(path)
    if not types:
        return False
    if "moof" in types:
        return True
    if "moov" in types and "mdat" in types:
        return types.index("moov") > types.index("mdat")
    return False


def probe_duration(path: str) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        return float(out) if out and out != "N/A" else None
    except Exception:
        return None


def remux_faststart(path: str) -> bool:
    """Rewrite `path` in place as a faststart (non-fragmented) MP4.

    Stream copy only — the AAC audio is untouched. Writes to a temp file
    beside the original, sanity-checks it, then atomically swaps it in.
    Returns True if the file was remuxed, False if skipped or failed (the
    original is left alone on any failure).
    """
    if not needs_remux(path):
        return False

    tmp = path + ".remux.tmp"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", path,
        "-map", "0:a:0", "-c", "copy",
        "-movflags", "+faststart",
        "-f", "mp4", tmp,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=REMUX_TIMEOUT)
        if res.returncode != 0:
            print(f"[REMUX] ffmpeg failed for {path}: {res.stderr.strip()[:300]}")
            return False

        src_dur = probe_duration(path)
        new_dur = probe_duration(tmp)
        if new_dur is None or new_dur <= 0:
            print(f"[REMUX] Output has no duration, keeping original: {path}")
            return False
        # A segment cut short by a kill has a partly-written last fragment;
        # the remux drops those incomplete samples (at most one 4s fragment
        # plus change). Anything bigger than that means something is wrong.
        if src_dur and new_dur < src_dur - 6:
            print(f"[REMUX] Output shorter than source ({new_dur:.1f}s vs {src_dur:.1f}s), "
                  f"keeping original: {path}")
            return False
        types = top_level_boxes(tmp)
        if "moof" in types or "moov" not in types:
            print(f"[REMUX] Output not faststart ({types[:5]}), keeping original: {path}")
            return False

        # Keep the original timestamps: the audio hasn't changed, and tools
        # that look at file age (retention, "still recording?") stay correct.
        st = os.stat(path)
        os.replace(tmp, path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        return True
    except subprocess.TimeoutExpired:
        print(f"[REMUX] Timed out on {path}")
        return False
    except Exception as e:
        print(f"[REMUX] Error on {path}: {e}")
        return False
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
