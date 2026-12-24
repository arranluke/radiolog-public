"""Drive record_station_loop with a fake clock and a fake ffmpeg to see how
the retry back-off behaves. Usage: python -I test_backoff.py <recorder dir>"""
import io, sys, tempfile, threading
from datetime import datetime, UTC

sys.path.insert(0, sys.argv[1])
import record  # noqa: E402


class Clock:
    def __init__(self, t): self.t = t
    def time(self): return self.t
    def sleep(self, s):
        self.t += max(s, 0.001)
        for at, fn in list(HOOKS):
            if self.t >= at:
                HOOKS.remove((at, fn)); fn()


class FakeTime:  # stands in for the `time` module inside record.py
    def __init__(self, c): self.c = c
    def time(self): return self.c.time()
    def sleep(self, s): self.c.sleep(s)
    def __getattr__(self, k): return getattr(__import__("time"), k)


HOOKS = []
T0 = datetime(2026, 12, 14, 9, 0, 5, tzinfo=UTC).timestamp()   # mid-morning, away from midnight


def run(scenario, down_from, down_to, stop_at):
    """Stream is up except between down_from and down_to (seconds after T0)."""
    clock = Clock(T0)
    spawns, log = [], []
    tmp = tempfile.mkdtemp()

    class FakeProc:
        def __init__(self, cmd, **kw):
            self.path = cmd[cmd.index("-f") + 2]
            self.dur = float(cmd[cmd.index("-t") + 1])
            self.start = clock.t
            rel = clock.t - T0
            self.ok = not (down_from <= rel < down_to)
            spawns.append((rel, self.ok))
            self.stderr = io.StringIO("")
            self.returncode = None
            open(self.path, "wb").close()

        def poll(self):
            if self.returncode is not None:
                return self.returncode
            rel = clock.t - T0
            if not self.ok:
                self.returncode = 1                 # 404: exits at once
            elif down_from <= rel < down_to:
                self.returncode = 1                 # stream dropped mid-run
            elif clock.t >= self.start + self.dur:
                self.returncode = 0                 # -t reached
            else:
                with open(self.path, "ab") as f:    # audio arriving
                    f.write(b"\0" * 4000)
            return self.returncode

        def terminate(self): self.returncode = -15
        kill = terminate
        def wait(self, timeout=None): return self.returncode

    class Silence:
        carried = False
        def __init__(self, *a, **k): pass
        def silence_ended(self, *a, **k): pass
        def hand_over(self): pass
        def commit_end(self): pass

    record.time = FakeTime(clock)
    record.utc_now = lambda: datetime.fromtimestamp(clock.t, UTC)
    record.subprocess.Popen = FakeProc
    record.SilenceTracker = Silence
    record.BASE_DIR = tmp
    record.status_update = lambda *a, **k: None
    record.append_segment = lambda *a, **k: None
    record.finalize_segment = lambda *a, **k: None
    record.get_effective_stream_url = lambda url, st: url

    stop = threading.Event()
    HOOKS.clear(); HOOKS.append((T0 + stop_at, stop.set))
    real_print = print
    record.print = lambda *a, **k: log.append(f"t={clock.t - T0:7.1f}  " + " ".join(map(str, a)))
    record.record_station_loop("Test", {"url": "http://x/stream", "bitrate": "128k"}, 42,
                               stop_event=stop)
    record.print = real_print
    return spawns, log


def report(title, spawns, log, down_from, down_to):
    print(f"\n=== {title} ===")
    fails = [t for t, ok in spawns if not ok]
    back = next((t for t, ok in spawns if ok and t >= down_to), None)
    print(f"connect attempts while down: {len(fails)}")
    if len(fails) > 1:
        gaps = [round(b - a, 1) for a, b in zip(fails, fails[1:])]
        print("gaps between attempts (s):", gaps if len(gaps) <= 14 else gaps[:8] + ["..."] + gaps[-4:])
    if back is not None:
        print(f"stream came back at t={down_to:.0f}s, recorder reconnected at t={back:.1f}s "
              f"(+{back - down_to:.1f}s)")
    for line in log:
        if "back after" in line:
            print("  log:", line)
    return fails, back


# 1. Brief drop: 20 s
s, l = run("brief", 100, 120, 400)
f, b = report("Stream drops for 20 seconds", s, l, 100, 120)
assert b is not None and b - 120 <= 3, "brief drop should be picked up within ~2-3s"

# 2. Five-minute outage
s, l = run("5min", 100, 400, 900)
f, b = report("Stream drops for 5 minutes", s, l, 100, 400)
assert b - 400 <= 30.5

# 3. Dead for 2 hours, then fixed
s, l = run("2h", 100, 100 + 7200, 7200 + 600)
f, b = report("Stream dead for 2 hours (like StationTwo)", s, l, 100, 7300)
assert b - 7300 <= 61
assert len(f) < 200, "should be ~150 attempts over 2h, not ~7000"

# 4. Dead all day: attempts per day
s, l = run("day", 0, 10**9, 86_400 - 3605)
f = [t for t, ok in s if not ok]
print(f"\n=== Dead for a whole day ===\nattempts in {(86_400-3605)/3600:.0f}h: {len(f)} "
      f"(was ~1 per second = {86_400 - 3605})")

print("\nretry_delay table:", {d: record.retry_delay(d) for d in (0, 10, 30, 60, 120, 300, 600, 3600)})
print("ALL CHECKS PASSED")
