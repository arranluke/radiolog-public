"""Tidying up finished recordings: one that couldn't be measured is never
deleted. Real ffmpeg files, no database. Usage: python -I check_finalise.py <recorder dir>"""
import os, shutil, subprocess, sys, tempfile

sys.path.insert(0, sys.argv[1])
import record  # noqa: E402

if not shutil.which("ffmpeg"):
    print("ffmpeg not installed: skipped")
    sys.exit(0)

tmp = record.BASE_DIR = tempfile.mkdtemp()
sql = []
record.db = type("DB", (), {"writer": type("W", (), {"submit": staticmethod(lambda q, a: sql.append((q, a)))})})
timers = []


class Timer:
    def __init__(self, wait, fn, args=()): timers.append((wait, fn, args))
    def start(self): pass


record.threading.Timer = Timer


def make(name, secs):
    path = os.path.join(tmp, name)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=duration={secs}", "-c:a", "aac",
                    "-b:a", "128k", "-frag_duration", "4000000", "-movflags",
                    "+frag_keyframe+empty_moov+default_base_moof+delay_moov", "-f", "mp4", path], check=True)
    return path


real = record.mp4util.probe_duration
good = make("good.m4a", 60)
record.mp4util.probe_duration = lambda p: None                    # ffprobe timing out
record._finalise_one("S", good)
assert os.path.isfile(good), "a good recording was deleted because measuring it failed"
assert not any("DELETE" in q for q, _ in sql) and "state = 'final'" in sql[-1][0]
wait, put, args = timers.pop()
assert wait == 60
print("couldn't be measured: kept, listed, and tried again later")

record.mp4util.probe_duration = real
put(*args)
record._finalise_one(*record._finalise_q.get_nowait())
q, a = sql[-1]
assert "duration_s" in q and abs(a[1] - 60) < 0.2 and not record.mp4util.needs_remux(good)
print("the second try measures and optimises it")

record.mp4util.probe_duration = lambda p: None
record._finalise_one("S", good, len(record.FINALISE_RETRY_AFTER))
assert not timers and os.path.isfile(good)
print("still kept after the last try")

record.mp4util.probe_duration = real
short = make("short.m4a", 2)
record._finalise_one("S", short)
assert not os.path.exists(short) and "DELETE" in sql[-1][0]
scrap = os.path.join(tmp, "scrap.m4a")
open(scrap, "wb").write(b"\0" * 3000)
record._finalise_one("S", scrap)
assert not os.path.exists(scrap)
print("scraps under 5 seconds are still cleared away")
print("ALL CHECKS PASSED")
