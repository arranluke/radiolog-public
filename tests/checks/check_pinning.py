"""Pinning: several recorders share one (fake) Redis, running the real
_cluster_tick. Usage: python -I -X utf8 test_pinning.py <recorder dir>"""
import contextlib, io, sys, threading
sys.path.insert(0, sys.argv[1])
import fakeredis  # noqa: E402
import record  # noqa: E402

class FakeRedisLua(fakeredis.FakeRedis):
    """The recorder's two compare-and-act scripts, done in Python."""
    def eval(self, script, numkeys, key, node, *args):
        if self.get(key) != node:
            return 0
        if script == record._RENEW_LUA:
            return int(self.pexpire(key, int(args[0])))
        if script == record._RELEASE_LUA:
            return self.delete(key)
        raise AssertionError("unknown script")


R = FakeRedisLua(decode_responses=True)
record._get_redis = lambda cfg: REDIS_UP and R
record._clear_stale_live = lambda r, name: None
REDIS_UP = True

STATIONS = [f"S{i:02d}" for i in range(59)]
EAST = ["EastOne", "EastTwo", "EastThree", "EastFour", "EastFive"]


def cfg(pins):
    return {"stations": [{"name": n, "url": "http://x", "recorder": pins.get(n)} for n in STATIONS + EAST]}


class Thread:
    def __init__(self): self.alive = True
    def is_alive(self): return self.alive


class Node:
    def __init__(self, name, pinned_only=False):
        self.name, self.pinned_only = name, pinned_only
        self.owned, self.registry, self.up = set(), {}, True

    @contextlib.contextmanager
    def active(self):
        record.NODE_ID, record.PINNED_ONLY = self.name, self.pinned_only
        record._owned.clear(); record._owned.update(self.owned)
        record.station_registry.clear(); record.station_registry.update(self.registry)
        yield
        self.owned = set(record._owned)
        self.registry = dict(record.station_registry)

    def tick(self, conf):
        record._current_cfg = conf
        with self.active():
            with contextlib.redirect_stdout(io.StringIO()):
                record._cluster_tick()
        # what reconcile would do: start what we hold, stop what we don't
        for n in self.owned - set(self.registry):
            t = Thread()
            self.registry[n] = {"drain_event": threading.Event(), "threads": [t, t]}
        for n in set(self.registry) - self.owned:
            del self.registry[n]

    def segment_end(self):
        """Top of the hour: stations marked for hand-over finish and stop."""
        for e in self.registry.values():
            if e["drain_event"].is_set():
                e["threads"][0].alive = False

    def restart(self):
        """Process restarts quickly: its leases are still in Redis (TTL), but
        it starts with nothing running."""
        self.owned, self.registry = set(), {}

    def die(self):
        self.up = False
        for n in self.owned:
            R.delete(record._lease_key(n))
        R.hdel(record.NODES_KEY, self.name)
        self.owned, self.registry = set(), {}


def run(nodes, conf, ticks=6):
    for _ in range(ticks):
        for n in nodes:
            if n.up:
                n.tick(conf)


def hour(nodes, conf):
    run(nodes, conf)
    for n in nodes:
        if n.up:
            n.segment_end()
    run(nodes, conf)


def check(nodes, label):
    owners = {}
    for n in nodes:
        for s in n.owned:
            assert s not in owners, f"{label}: {s} recorded by {owners[s]} and {n.name}"
            owners[s] = n.name
    missing = [s for s in STATIONS + EAST if s not in owners]
    summary = ", ".join(f"{n.name} {len(n.owned)}" for n in nodes if n.up)
    return owners, missing, summary


pins = {b: "east" for b in EAST}
conf = cfg(pins)
main, node2, east = Node("main"), Node("node2"), Node("east", pinned_only=True)

# 1. today's two recorders, east not running yet: the pinned stations are shared out
hour([main, node2], conf)
o, miss, s = check([main, node2], "before east")
assert not miss and abs(len(main.owned) - len(node2.owned)) <= 1, s
print(f"1. east not running: all 64 recorded by the other two ({s}) ✓")

# 2. east starts: it claims nothing yet (its stations are held); main/node2 hand them over at the hour
nodes = [main, node2, east]
run(nodes, conf)
assert east.owned == set(), east.owned
hour(nodes, conf)
o, miss, s = check(nodes, "after east joins")
assert east.owned == set(EAST), (east.owned, s)
assert not miss, miss
assert abs(len(main.owned) - len(node2.owned)) <= 1 and len(main.owned) + len(node2.owned) == 59, s
print(f"2. east joins: at the hour it takes exactly its 5 pinned stations, nothing else ({s}) ✓")

# stays stable over more hours
for _ in range(3):
    hour(nodes, conf)
o, miss, s = check(nodes, "stable")
assert east.owned == set(EAST) and not miss, s
print(f"   stable over 3 more hours ({s}) ✓")

# 3. east's host goes down: its stations fall back to main and node2 within a tick
east.die()
run(nodes, conf)
o, miss, s = check(nodes, "east down")
assert not miss, miss
assert all(o[b] in ("main", "node2") for b in EAST)
print(f"3. east goes down: its 5 stations are picked up by the others straight away ({s}) ✓")

# 4. east comes back: they return at the end of the hour
east.up = True
run(nodes, conf)
assert east.owned == set()
hour(nodes, conf)
o, miss, s = check(nodes, "east back")
assert east.owned == set(EAST) and not miss, s
print(f"4. east returns: its stations move back at the end of the hour ({s}) ✓")

# 5. a pinned-only recorder never takes unpinned stations, even if the others are down
main.die(); node2.die()
run(nodes, conf)
assert east.owned == set(EAST), east.owned
print("5. main and node2 both down: east still records only its own 5 ✓")
main.up = node2.up = True
hour(nodes, conf)
o, miss, s = check(nodes, "all back")
assert not miss and east.owned == set(EAST), s

# 6. Redis unreachable for a long time: east records only its pinned stations (standalone)
REDIS_UP = False
record._redis_down_since = None
east.tick(conf)                               # starts the clock
record._redis_down_since -= record.CLUSTER_STANDALONE_AFTER + 1
east.tick(conf)
assert east.owned == set(EAST), east.owned
main.tick(conf)
record._redis_down_since -= record.CLUSTER_STANDALONE_AFTER + 1
main.tick(conf)
assert main.owned == set(STATIONS + EAST)     # a normal recorder still records everything
REDIS_UP = True
record._redis_down_since = None
hour(nodes, conf); hour(nodes, conf)
o, miss, s = check(nodes, "after redis outage")
assert not miss and east.owned == set(EAST), s
print(f"6. Redis lost: east keeps to its own 5, the others record everything; settles after ({s}) ✓")

# 7. unpinning a station: east hands it over at the hour, the others take it
pins2 = dict(pins); del pins2["EastFive"]
conf2 = cfg(pins2)
hour(nodes, conf2)
o, miss, s = check(nodes, "unpinned")
assert "EastFive" not in east.owned and o["EastFive"] in ("main", "node2") and not miss, s
print(f"7. unpinning a station moves it off east at the hour ({s}) ✓")

# 8. nothing pinned, no east: exactly the old behaviour (even split)
R.flushall()
a, b = Node("main"), Node("node2")
conf3 = cfg({})
hour([a, b], conf3)
o, miss, s = check([a, b], "no pins")
assert not miss and {len(a.owned), len(b.owned)} == {32}, s
print(f"8. no pins: even split as before ({s}) ✓")

# 9. pinned to a recorder that has never run: shared out like any other
conf4 = cfg({"S00": "ghost"})
run([a, b], conf4)
o, miss, s = check([a, b], "ghost")
assert not miss, miss
print("9. pinned to a recorder that isn't running: still recorded by the others ✓")
# 10. quick restarts resume held stations (13 Dec bug: a pinned-only recorder crashed here)
pins10 = {b: "east" for b in EAST}
conf10 = cfg(pins10)
for k in list(R.scan_iter("radiolog:*")):
    R.delete(k)
m10, n10, b10 = Node("main"), Node("node2"), Node("east", pinned_only=True)
nodes10 = [m10, n10, b10]
hour(nodes10, conf10); hour(nodes10, conf10)
before = {n.name: set(n.owned) for n in nodes10}
assert b10.owned == set(EAST), b10.owned
b10.restart()
run(nodes10, conf10, ticks=2)
assert b10.owned == set(EAST), ("east did not resume its pinned stations", b10.owned)
m10.restart()
run(nodes10, conf10, ticks=2)
assert m10.owned == before["main"], ("main did not resume exactly its stations", m10.owned ^ before["main"])
hour(nodes10, conf10)
o, miss, s = check(nodes10, "after restarts")
assert not miss and b10.owned == set(EAST), (miss, s)
assert abs(len(m10.owned) - len(n10.owned)) <= 1, s
print(f"10. quick restarts: east and main resume what they held, and the split stays even ({s}) ✓")
print("ALL CHECKS PASSED")
