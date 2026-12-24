"""L12: a station that finished its hand-over segment isn't called off air;
a genuinely stopped station still is. Runs one pass of the real watcher."""
import sys, threading, time
sys.path.insert(0, sys.argv[1])
import record  # noqa: E402


class Stop(Exception):
    pass


def one_pass():
    published = []
    record.live_publish = lambda kind, name, *a: published.append((kind, name))
    record._get_redis = lambda cfg: None
    real_sleep = record.time.sleep
    record.time.sleep = lambda s: (_ for _ in ()).throw(Stop())
    try:
        record._live_watch_loop()
    except Stop:
        pass
    finally:
        record.time.sleep = real_sleep
    return published


dead = threading.Thread(target=lambda: None); dead.start(); dead.join()
alive_stop = threading.Event()
alive = threading.Thread(target=alive_stop.wait); alive.start()


def entry(thread, draining):
    d = threading.Event()
    if draining:
        d.set()
    return {"stop_event": threading.Event(), "silence_event": threading.Event(),
            "drain_event": d, "threads": [thread, thread], "station": {}}


now = time.time()
record._current_cfg = {"stations": [{"name": n, "url": "http://x"} for n in ("Moving", "Crashed", "Fine", "DrainingStillRecording")]}
record._owned.clear(); record._owned.update({"Moving", "Crashed", "Fine", "DrainingStillRecording"})
record.station_registry.clear()
record.station_registry.update({
    "Moving": entry(dead, True),                  # finished its last segment, waiting to be released
    "Crashed": entry(dead, False),                # thread died: really off air
    "Fine": entry(alive, False),
    "DrainingStillRecording": entry(alive, True), # still recording its last segment, audio stopped
})
for n in ("Moving", "Crashed", "Fine", "DrainingStillRecording"):
    record._station_started[n] = now - 600
    record._last_growth[n] = now - 1
record._last_growth["DrainingStillRecording"] = now - 600   # no audio for 10 min
record._offair_since.clear()

pub = one_pass()
print("published:", pub)
assert ("offair", "Moving") not in pub, "handed-over station flagged off air"
assert ("offair", "Crashed") in pub, "a stopped station must still be flagged"
assert ("offair", "Fine") not in pub
assert ("offair", "DrainingStillRecording") in pub, "silent while still recording its last segment must be flagged"
print("ok: hand-over isn't off air; a crashed station and a silent last segment still are")

# a station already flagged off air that then gets handed over is cleared
record._offair_since["Moving"] = "2026-12-13T22:00:00Z"
pub = one_pass()
assert ("onair", "Moving") in pub and "Moving" not in record._offair_since
print("ok: an off-air flag on a station that is moving away is cleared")
alive_stop.set()
print("ALL CHECKS PASSED")
