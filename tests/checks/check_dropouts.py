"""Continuous recording when the stream drops out: the audio on both sides of
a gap must keep its real time, and streams that merely arrive unevenly must
not be cut into pieces. Runs the real pump with a pretend clock and stream.

Usage: python -I check_dropouts.py <recorder dir>"""
import random, sys, threading, types
from datetime import datetime, UTC

sys.path.insert(0, sys.argv[1])
import record  # noqa: E402

FRAME_SECS = 1024 / 44100
hdr = bytearray([0xFF, 0xF1, 0x50, 0x80, 0x02, 0x1F, 0xFC])       # one 16-byte 44.1 kHz frame
hdr[4], hdr[5] = 16 >> 3, ((16 & 7) << 5) | 0x1F
FRAME = bytes(hdr) + b"\0" * 9

H = 3600.0
T0 = datetime(2026, 12, 20, 21, 10, tzinfo=UTC).timestamp()       # 21:10, winter: UTC is station time


class Clock:
    now = T0
    def time(self): return self.now
    def sleep(self, s): pass


class File:
    """Stands in for _HourFile: keeps what was written and how it was labelled."""
    made: list = []
    def __init__(self, name, tz, bitrate, start_ts):
        self.opened, self.secs, self.closed = start_ts, 0.0, False
        File.made.append(self)
    def write(self, data, secs):
        self.secs += secs
        return True
    def close(self, end_ts):
        if not self.closed:
            self.closed, self.start = True, end_ts - self.secs
    close_later = close


clock = Clock()
record.time = clock
record._HourFile = File
record.print = lambda *a, **k: None


def run(events, drain_after=None):
    """events: (arrives at, seconds of audio, time that audio ends). Returns
    the files, and how far out the labels are: [(true time, error)]."""
    File.made = []
    clock.now = T0
    drain = threading.Event()
    it = iter(events)
    truth = []                                   # (position in the stream, true time there)
    pos, sent = 0.0, [0.0]

    def read1(n):
        nonlocal pos
        ev = next(it, None)
        if ev is None:
            return b""
        clock.now, secs, end = ev
        if drain_after and clock.now >= drain_after:
            drain.set()
        sent[0] += secs                          # round the total, not each piece
        frames = round((sent[0] - pos) / FRAME_SECS)
        truth.append((pos, end - frames * FRAME_SECS))
        pos += frames * FRAME_SECS
        return FRAME * frames

    proc = types.SimpleNamespace(stdout=types.SimpleNamespace(read1=read1))
    conn = record._Connection("T", record.ZoneInfo("Europe/London"), "128k", proc, drain)
    conn.thread.join(60)
    assert not conn.thread.is_alive() and not conn.failed
    errors, at, files = [], 0.0, [f for f in File.made if f.secs]
    i = 0
    for f in files:
        while i < len(truth) and truth[i][0] < at + f.secs - 1e-6:
            errors.append((truth[i][1], f.start + (truth[i][0] - at) - truth[i][1]))
            i += 1
        at += f.secs
    if not conn.drained:
        assert abs(at - pos) < 0.01, "audio lost or written twice"
    return files, errors


def steady(frm, to, step=1.0, behind=0.0):
    t = frm
    while t < to:
        t += step
        yield (t + behind, step, t)


def connect(at, burst):
    return [(at, burst, at)]


def worst(errors):
    return max(abs(e) for _, e in errors)


def show(what, files, errors):
    print(f"{what}: {len(files)} files, labels at most {worst(errors):.1f}s out")


# A connection with a 10 s burst, over several hours and midnight
files, err = run(connect(T0, 10) + list(steady(T0, T0 + 4 * H)))
show("steady", files, err)
assert len(files) == 5 and worst(err) < 0.5
for a, b in zip(files, files[1:]):
    assert abs(a.start + a.secs - b.start) < 0.1

# Five minutes off, back with an 8 s burst: the reported bug
drop = T0 + 20 * 60
files, err = run(connect(T0, 10) + list(steady(T0, drop)) + connect(drop + 300, 8)
                 + list(steady(drop + 300, T0 + 2 * H)))
show("5 minutes off air", files, err)
assert len(files) == 4 and worst(err) < 1.5, [(f.start - T0, f.secs) for f in files]
gap = files[1].start - (files[0].start + files[0].secs)
assert abs(gap - 292) < 2, f"gap of {gap:.0f}s where 292s are missing"
assert abs(files[1].opened - files[1].start) < 10, "shown at the wrong time while it's recording"

# Off air across the hour, and across midnight
for name, frm, to in (("across the hour", 45 * 60, 55 * 60), ("across midnight", 2.75 * H, 2.95 * H)):
    files, err = run(connect(T0, 5) + list(steady(T0, T0 + frm)) + connect(T0 + to, 5)
                     + list(steady(T0 + to, T0 + 4 * H)))
    show(name, files, err)
    assert worst(err) < 1.5

# Comes back sending 20 s it had already sent
files, err = run(connect(T0, 10) + list(steady(T0, drop)) + connect(drop + 2, 20)
                 + list(steady(drop + 2, T0 + 2 * H)))
show("reconnect that repeats 18 s", files, err)
assert len(files) == 4 and worst(err) < 1.5

# Three separate drop-outs in one hour
ev, t = connect(T0, 6), T0
for m in (12, 25, 38):
    ev += list(steady(t, T0 + m * 60))
    t = T0 + m * 60 + 90
    ev += connect(t, 6)
files, err = run(ev + list(steady(t, T0 + H)))
show("three drop-outs", files, err)
assert worst(err) < 1.5

# HLS: 10 s pieces, a few seconds early or late, arriving in several reads
random.seed(4)
ev, t = [], T0
while t < T0 + 5 * H:
    t += 10
    at = t + random.uniform(0, 4)
    ev += [(at, 4, t - 6), (at + .05, 4, t - 2), (at + .1, 2, t)]
files, err = run(ev)
show("HLS, uneven", files, err)
assert len(files) == 6, "a stream that arrives in pieces was cut up"

# The network stalls for 15 s, then everything arrives: nothing is missing
files, err = run(connect(T0, 5) + list(steady(T0, drop)) + connect(drop + 15, 15)
                 + list(steady(drop + 15, T0 + 40 * 60)))
show("15 s late, nothing lost", files, err)
assert len(files) == 1 and worst(err) < 0.5

# A server whose clock is 0.02% out, for a day, either way
for rate in (1.0002, 0.9998):
    ev = connect(T0, 5) + [(T0 + i * 2, 2 * rate, T0 + i * 2) for i in range(1, 43200)]
    files, err = run(ev)
    show(f"clock {rate} for a day", files, err)
    assert len(files) == 25 and worst(err) < 2.5

# Handing over to another recorder on the hour still works
files, err = run(connect(T0, 5) + list(steady(T0, T0 + 3 * H)), drain_after=T0 + 60)
show("hand-over", files, err)
assert len(files) == 1 and abs(files[0].start + files[0].secs - (T0 + 50 * 60)) < 1.5

# The connection ends while late audio is being held: it's kept
files, err = run(connect(T0, 5) + list(steady(T0, drop)) + list(steady(drop + 60, drop + 72)))
show("ends just after a drop-out", files, err)
assert len(files) == 2 and worst(err) < 1.5

# The stream hangs until ffmpeg is stopped 10 minutes later, which lets go of
# the last scrap of audio it was holding: that mustn't move the whole file
end = T0 + 30 * 60
files, err = run(connect(T0, 5) + list(steady(T0, end)) + [(end + 600, .1, end + .1)])
show("hangs, then stopped", files, err)
assert len(files) == 1 and worst(err) < 0.5
print("ALL CHECKS PASSED")
