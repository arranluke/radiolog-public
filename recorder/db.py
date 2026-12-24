"""
db.py — Postgres access for the recorder.

Design rule: the database must never be able to stop a recording.

  * All writes (segments, tracks, silence events) go through a single
    background writer thread with an in-memory queue. If Postgres is down
    the writer keeps retrying with backoff and nothing upstream blocks.
  * Station config is read at startup/reload; the last good copy is cached
    to disk so the recorder can start even if Postgres is unavailable.
"""

import os
import queue
import threading
import time
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://radiolog:radiolog@radiolog-db:5432/radiolog")
SCHEMA_PATH  = os.environ.get("SCHEMA_PATH", "/app/schema.sql")
SCHEMA_LOCK  = 727001  # arbitrary advisory-lock id shared with the web app

_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()


def pool() -> ConnectionPool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ConnectionPool(
                DATABASE_URL, min_size=1, max_size=6, timeout=10,
                kwargs={"autocommit": True}, open=True,
                reconnect_timeout=0,  # keep trying forever in the background
            )
    return _pool


def apply_schema() -> None:
    with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
        sql = f.read()
    with pool().connection() as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_LOCK,))
        try:
            conn.execute(sql)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_LOCK,))


def fetch_all(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with pool().connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def fetch_stations() -> list[dict[str, Any]]:
    return fetch_all("SELECT * FROM stations ORDER BY name")


def fetch_settings() -> dict[str, Any]:
    return {r["key"]: r["value"] for r in fetch_all("SELECT key, value FROM settings")}


# ------------------------------------------------------------
# Queued writer
# ------------------------------------------------------------

class _Writer(threading.Thread):
    MAX_QUEUE = 100_000

    def __init__(self):
        super().__init__(daemon=True, name="db-writer")
        self.q: queue.Queue = queue.Queue(maxsize=self.MAX_QUEUE)
        self._dropped = 0

    def submit(self, sql: str, params: tuple = ()) -> None:
        try:
            self.q.put_nowait((sql, params))
        except queue.Full:
            self._dropped += 1
            if self._dropped % 1000 == 1:
                print(f"[DB] Write queue full — dropped {self._dropped} writes so far")

    def run(self):
        backoff = 1.0
        while True:
            sql, params = self.q.get()
            while True:
                try:
                    with pool().connection() as conn:
                        conn.execute(sql, params)
                    backoff = 1.0
                    break
                except (psycopg.OperationalError, psycopg.InterfaceError) as e:
                    # Connectivity problem (includes psycopg_pool.PoolTimeout,
                    # a subclass of OperationalError) — keep the write, retry.
                    print(f"[DB] Connection problem, retrying in {backoff:.0f}s "
                          f"({self.q.qsize()} queued): {e}")
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30)
                except Exception as e:
                    # Bad data / constraint error — retrying won't help.
                    print(f"[DB] Write failed, dropping: {e} :: {sql.split()[0:3]}")
                    break

    @property
    def backlog(self) -> int:
        return self.q.qsize()


writer = _Writer()


def jsonb(v: Any) -> Jsonb:
    return Jsonb(v)
