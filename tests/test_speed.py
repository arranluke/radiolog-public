"""Search and the Stations page against a real Postgres holding a realistic
amount of track history: the answers must equal those of plain, obviously
right queries, and an ordinary search must use an index instead of reading
the whole table. Timings are printed for information, never asserted.
Skipped without a database, like test_smoke.py (whose settings it uses).
"""

import json
import time

import pytest

from test_smoke import client  # noqa: F401  (skips this file too when there's no database)

from app import db  # noqa: E402
from app.routes import admin, search  # noqa: E402

STATIONS, PER_STATION, SONGS = 60, 5000, 9000


@pytest.fixture(scope="module")
def history(client):  # noqa: F811
    db.ex("INSERT INTO stations (name, url) SELECT 'Perf' || s, 'http://x/' FROM generate_series(1, %s) s", (STATIONS,))
    # A track every 4 minutes on each station; titles like "3fa9c1 5e0 - 77b21f 9d4".
    # Skewed: low-numbered songs are played far more often.
    db.ex("""INSERT INTO tracks (station, ts, title)
             SELECT 'Perf' || s, now() - (n * 240 + s) * interval '1 second',
                    substr(md5('a' || k %% 900), 1, 6) || ' ' || substr(md5('b' || k %% 900), 1, 3) || ' - ' ||
                    substr(md5('c' || k), 1, 6) || ' ' || substr(md5('d' || k), 1, 3)
             FROM generate_series(1, %(st)s) s, generate_series(0, %(per)s - 1) n,
                  LATERAL (SELECT (%(songs)s * power(((s * 7919 + n * 104729) %% 99991) / 99991.0, 2))::int AS k) x""",
          {"st": STATIONS, "per": PER_STATION, "songs": SONGS})
    db.ex("""INSERT INTO segments (station, rel_path, start_utc, end_utc, size_bytes, duration_s, state)
             SELECT 'Perf' || s, 'Perf' || s || '/' || n, now() - n * interval '1 hour',
                    now() - (n - 1) * interval '1 hour', 57000000, 3600, 'final'
             FROM generate_series(1, %s) s, generate_series(1, 1000) n""", (STATIONS,))
    for table in ("tracks", "segments", "stations"):
        db.ex(f"ANALYZE {table}")
    yield
    for table, column in (("tracks", "station"), ("segments", "station"), ("stations", "name")):
        db.ex(f"DELETE FROM {table} WHERE {column} LIKE 'Perf%%'")


def _word(sql):
    """The condition for one search word, written the plain way."""
    also = ""
    return f"(t.title ILIKE {sql}{also})"


def _expected(where, params):
    """The three plain queries the page used to make."""
    where = "t.station = ANY(%(stations)s) AND " + where
    params = {"stations": [r["name"] for r in db.q("SELECT name FROM stations")], **params}
    started = time.perf_counter()
    plays = db.q(f"SELECT t.station, t.ts FROM tracks t WHERE {where} ORDER BY t.ts DESC LIMIT 500", params)
    stations = db.q("SELECT t.station, count(*) AS n, min(t.ts) AS first_at, max(t.ts) AS last_at "
                    f"FROM tracks t WHERE {where} GROUP BY t.station", params)
    titles = db.q(f"SELECT t.title, count(*) AS n FROM tracks t WHERE {where} "
                  "GROUP BY t.title ORDER BY n DESC, t.title LIMIT 12", params)
    return plays, stations, titles, (time.perf_counter() - started) * 1000


def _songs_cases():
    cases = []
    return cases


def test_search(history, monkeypatch, capsys):
    monkeypatch.setattr(search, "require_user", lambda request: {"stations": None})
    monkeypatch.setattr(search, "render", lambda request, template, **ctx: ctx)
    ran = []
    real_q = db.q
    monkeypatch.setattr(search.db, "q", lambda sql, params=(): ran.append((sql, params)) or real_q(sql, params))
    some = real_q("SELECT title FROM tracks WHERE station = 'Perf1' ORDER BY title LIMIT 1 OFFSET 700")[0]["title"]
    first, second = some.split()[0], some.split()[3]
    cases = [("one word", {"q": first}, _word("%(a)s"), {"a": f"%{first}%"}),
             ("two words", {"q": f"{second} {first}"}, _word("%(a)s") + " AND " + _word("%(b)s"),
              {"a": f"%{first}%", "b": f"%{second}%"}),
             ("two letters", {"q": "ab"}, _word("%(a)s"), {"a": "%ab%"}),
             ("no match", {"q": "zzzzzz"}, _word("%(a)s"), {"a": "%zzzzzz%"}),
             ("last 24 hours", {"q": "ab", "period": "24h"},
              _word("%(a)s") + " AND t.ts > now() - interval '24 hours'", {"a": "%ab%"}),
             ("exact title", {"title": some}, "lower(t.title) = lower(%(a)s)", {"a": some}),
             *_songs_cases()]
    lines = []
    for name, asked, where, params in cases:
        plays, stations, titles, before = _expected(where, params)
        ran.clear()
        started = time.perf_counter()
        got = search.search(None, **asked)
        after = (time.perf_counter() - started) * 1000
        assert got["total"] == sum(r["n"] for r in stations), name
        assert (got["total"] == 0) == (name == "no match"), name
        assert ({r["station"]: (r["n"], r["first_at"], r["last_at"]) for r in got["by_station"]}
                == {r["station"]: (r["n"], r["first_at"], r["last_at"]) for r in stations}), name
        assert [r["n"] for r in got["by_station"]] == sorted((r["n"] for r in stations), reverse=True), name
        if "title" not in asked:
            assert [(r["title"], r["n"]) for r in got["titles"]] == [(r["title"], r["n"]) for r in titles], name
        assert len(got["plays"]) == len(plays), name
        assert ([(p["station"], p["listen_url"].split("at=")[1]) for p in got["plays"][:20]]
                == [(p["station"], search.media.iso_z(p["ts"]).replace(":", "%3A")) for p in plays[:20]]), name
        counts = next((s, p) for s, p in ran if "GROUPING SETS" in s)
        plan = json.dumps(real_q("EXPLAIN (FORMAT JSON) " + counts[0], counts[1]))
        whole = '"Seq Scan", "Parallel Aware": false, "Async Capable": false, "Relation Name": "tracks"' in plan \
            or '"Seq Scan", "Parallel Aware": true, "Async Capable": false, "Relation Name": "tracks"' in plan
        lines.append(f"  {name:22}{got['total']:>8} plays  {before:7.0f} ms before  {after:7.0f} ms now"
                     f"{'  (reads the whole table)' if whole else ''}")
        if name not in ("two letters",):       # too short for the title index
            assert not whole, f"{name}: no index used\n{plan}"
    with capsys.disabled():
        print("\nSearch, with", real_q("SELECT count(*) AS n FROM tracks")[0]["n"], "tracks:")
        print("\n".join(lines))


def test_stations_page(history, monkeypatch, capsys):
    before = {r["station"]: (r["ts"], r["title"]) for r in db.q(
        "SELECT DISTINCT ON (station) station, ts, title FROM tracks "
        "WHERE ts > now() - interval '1 day' ORDER BY station, ts DESC")}
    live = admin._live_status()
    now = {r["s"]["name"]: (r["np"]["ts"], r["np"]["title"]) for r in live["rows"] if r["np"]}
    assert {k: v for k, v in now.items() if k in before} == now and len(now) >= STATIONS
    one, = admin._live_status(["Perf7"])["rows"]
    assert (one["np"]["ts"], one["np"]["title"]) == before["Perf7"]

    monkeypatch.setattr(admin, "require_admin", lambda request: {"id": 1, "role": "admin", "stations": None})
    monkeypatch.setattr(admin, "render", lambda request, template, **ctx: ctx)
    took, real_q = [], db.q

    def timed(sql, params=()):
        started = time.perf_counter()
        rows = real_q(sql, params)
        took.append((round((time.perf_counter() - started) * 1000), " ".join(sql.split())[:60]))
        return rows
    monkeypatch.setattr(admin.db, "q", timed)
    started = time.perf_counter()
    page = admin.stations(None)
    whole = (time.perf_counter() - started) * 1000
    assert page["storage"]["Perf1"]["bytes"] == 57_000_000_000
    with capsys.disabled():
        print(f"\nStations page data: {whole:.0f} ms, of which queries:", *(f"\n  {ms:4} ms  {q}" for ms, q in took))
