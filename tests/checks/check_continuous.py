"""Continuous recording (RECORDER_CONTINUOUS): one connection, files cut on
the hour. Runs the real loop with real ffmpeg, but with a generated test tone
instead of a stream and a file cut every 10 seconds instead of every hour.

The source sends 6 seconds of audio at once when it connects, like most
stream servers do, which is what used to cause the short repeated files.

Usage: python -I check_continuous.py <recorder dir>"""
import os, shutil, sys, tempfile, threading, time
from datetime import datetime, timedelta, UTC

sys.path.insert(0, sys.argv[1])
import record  # noqa: E402
import mp4util  # noqa: E402

if not shutil.which("ffmpeg"):
    print("ffmpeg not installed: skipped")
    sys.exit(0)

# Older ffmpeg (6.x, as on Ubuntu 24.04) treats the initial burst as lag and
# then reads 5% faster than real time to catch up, which no real stream does.
# Simulate the burst only where the catch-up rate can be held at 1.
import subprocess  # noqa: E402
_help = subprocess.run(["ffmpeg", "-hide_banner", "-h", "full"],
                       capture_output=True, text=True).stdout
BURST = ["-readrate_initial_burst", "6", "-readrate_catchup", "1"] if "readrate_catchup" in _help else []
print("connect burst simulated" if BURST else "older ffmpeg: no connect burst simulated")

# --- the ADTS frame splitter on its own ---------------------------------
hdr = bytes([0xFF, 0xF1, 0x50, 0x80, 0x02, 0x1F, 0xFC])          # 44.1 kHz, 16-byte frame
frame = bytearray(hdr) + b"\0" * 9
frame[3] = (frame[3] & 0xFC) | ((16 >> 11) & 3)
frame[4] = (16 >> 3) & 0xFF
frame[5] = ((16 & 7) << 5) | 0x1F
frame = bytes(frame)
buf = bytearray(b"junk" + frame * 3 + frame[:5])
junk, length, secs = record._adts_take(buf)
assert (junk, length) == (4, 48), (junk, length)
assert abs(secs - 3 * 1024 / 44100) < 1e-9
assert record._adts_take(bytearray(b"\x00" * 20))[1] == 0
print("ADTS splitter: ok")

# --- the loop, with fakes around it --------------------------------------
STEP = 10   # seconds between cuts, standing in for an hour


def next_boundary(now):
    s = now.second - now.second % STEP
    return now.replace(second=s, microsecond=0) + timedelta(seconds=STEP)


inserts, updates, finalised = {}, {}, []


class Writer:
    def submit(self, sql, args):
        if sql.startswith("UPDATE segments SET start_utc"):
            updates[args[1]] = args[0]


class FakeDB:
    writer = Writer()


class Silence:
    carried = False
    def __init__(self, *a, **k): self.starts = 0
    def silence_started(self): SILENCES.append(time.time())
    def end_reported(self): pass
    def silence_ended(self, *a, **k): pass
    def hand_over(self): pass
    def commit_end(self): pass


SILENCES = []


def tone_cmd(url, bitrate, silence_filter):
    # 440 Hz with 6 s of silence 14 s in; sent 6 s at once, then in real time
    return ["ffmpeg", "-hide_banner", "-loglevel", "level+info",
            "-readrate", "1", *BURST,
            "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=44100,volume='if(between(t,14,20),0,1)':eval=frame",
            "-c:a", "aac", "-b:a", "128k", "-f", "adts", "pipe:1",
            "-af", silence_filter, "-f", "null", "-"]


tmp = tempfile.mkdtemp()
record.BASE_DIR = tmp
record.db = FakeDB()
record.next_hour_boundary = next_boundary
record._connection_cmd = tone_cmd
record.SilenceTracker = Silence
record.status_update = lambda *a, **k: None
record.get_effective_stream_url = lambda url, st: url
record.append_segment = lambda name, d, seg: inserts.__setitem__(seg["rel"], seg["start_iso"])
record.finalize_segment = lambda name, d, f, path: finalised.append(path)

# Start just after a cut, so the run covers several whole periods
while time.time() % STEP > 1.5:
    time.sleep(0.2)
t0 = time.time()
drain = threading.Event()
threading.Timer(32, drain.set).start()
th = threading.Thread(target=record._record_station_continuous,
                      args=("Test", {"url": "x", "bitrate": "128k", "timezone": "Europe/London"}, 42),
                      kwargs={"drain_event": drain})
th.start()
th.join(timeout=90)
assert not th.is_alive(), "didn't stop after the hand-over"
time.sleep(2)   # files closed on their own threads

files = sorted(finalised)
print(f"\nfiles: {len(files)} (ran {time.time() - t0:.0f}s)")
rows = []
for path in files:
    rel = os.path.relpath(path, tmp).replace(os.sep, "/")
    dur = mp4util.probe_duration(path)
    start = updates[rel].timestamp()
    rows.append((rel, start, dur))
    print(f"  {rel.split('/')[-1]}  start {datetime.fromtimestamp(start, UTC):%H:%M:%S.%f}"[:-3]
          + f"  {dur:6.2f}s  ends {datetime.fromtimestamp(start + dur, UTC):%H:%M:%S.%f}"[:-3])

assert len(rows) >= 4, "expected a file per 10 s"
for (r1, s1, d1), (r2, s2, d2) in zip(rows, rows[1:]):
    gap = s2 - (s1 + d1)
    assert abs(gap) < 0.3, f"{r2} starts {gap:+.2f}s from where {r1} ends"
for rel, s, d in rows[1:-1]:
    assert abs(d - STEP) < 0.5, f"{rel} holds {d:.2f}s, expected {STEP}"
    cut = datetime.fromtimestamp(s, UTC)
    assert cut.second % STEP == 0 or cut.second % STEP == STEP - 1, f"{rel} not cut on a boundary"
first_rel, first_start, first_dur = rows[0]
connect = datetime.fromisoformat(inserts[first_rel].replace("Z", "+00:00")).timestamp()
# Not every ffmpeg honours -readrate_initial_burst, so the burst is reported
# rather than required. Either way a file never starts after its audio did.
assert first_start <= connect + 1, "first file labelled later than its connect"
assert all(d > record.MIN_SEGMENT_SECONDS for _, _, d in rows), "short fragment left behind"
assert SILENCES, "silencedetect output didn't reach the tracker"


def has_audio_config(path):
    """The header's esds box must hold the AAC settings (descriptor tag 5):
    the player needs them to stream the hour being recorded in pieces."""
    head = open(path, "rb").read(4096)
    i = head.find(b"esds")
    assert i > 0, f"{path}: no esds box"
    p = i + 8                                   # past the type and version/flags

    def desc(p):
        tag, n, p = head[p], 0, p + 1
        while True:
            n, p = (n << 7) | (head[p] & 0x7F), p + 1
            if not head[p - 1] & 0x80:
                return tag, n, p
    tag, _, p = desc(p)
    assert tag == 3, "esds doesn't start with an ES descriptor"
    flags = head[p + 2]; p += 3
    p += (2 if flags & 0x80 else 0) + (2 if flags & 0x20 else 0)
    if flags & 0x40:
        p += 1 + head[p]
    tag, _, p = desc(p)
    assert tag == 4, "no decoder config descriptor"
    tag, n, p = desc(p + 13)
    return tag == 5 and n >= 2


# The finaliser is a stub here, so these are the files exactly as written.
assert all(has_audio_config(p) for p in files), "a file's header lacks the AAC settings (delay_moov)"
print("headers carry the AAC settings: ok")
total = sum(d for _, _, d in rows)
print(f"one connection, {len(rows)} files, {total:.1f}s of audio, no gaps or repeats over 0.3 s")
print(f"first file starts {connect - first_start:.1f}s before the connect (the burst)")
print(f"silence reported at +{SILENCES[0] - t0:.0f}s")
print("ALL CHECKS PASSED")
