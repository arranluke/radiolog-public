"""status_get_all: only the named stations, one round trip, same results as before."""
import sys
sys.path.insert(0, sys.argv[1])
import fakeredis  # noqa: E402
import record  # noqa: E402

R = fakeredis.FakeRedis(decode_responses=True)
record._get_redis = lambda cfg: R
for n, s in (("A", "recording"), ("B", "silent"), ("C", "recording")):
    R.hset(f"radiolog:status:{n}", mapping={"state": s, "node": "main"})

# count round trips the real client would make
calls = {"cmd": 0, "pipe": 0}
orig_hgetall = R.hgetall
R.hgetall = lambda *a, **k: (calls.__setitem__("cmd", calls["cmd"] + 1), orig_hgetall(*a, **k))[1]
orig_pipeline = R.pipeline
def counting_pipeline(*a, **k):
    p = orig_pipeline(*a, **k)
    ex = p.execute
    def execute(*aa, **kk):
        calls["pipe"] += 1
        return ex(*aa, **kk)
    p.execute = execute
    return p
R.pipeline = counting_pipeline

allst = record.status_get_all({})
assert [s["name"] for s in allst] == ["A", "B", "C"], allst
assert allst[1]["state"] == "silent"
some = record.status_get_all({}, names=["C", "A", "Missing"])
assert [s["name"] for s in some] == ["A", "C"], some
assert record.status_get_all({}, names=[]) == []
assert calls["cmd"] == 0 and calls["pipe"] == 2, calls   # no per-station calls; 1 pipeline each (none for [])
print("PASS status_get_all: named subset, missing skipped, empty list, one pipeline per call", calls)
