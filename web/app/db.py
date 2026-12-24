"""Postgres helpers for the web app."""

import copy
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from . import config

SCHEMA_LOCK = 727001  # shared with the recorder

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=10, timeout=10,
                               kwargs={"autocommit": True, "row_factory": dict_row}, open=True)
    return _pool


def apply_schema() -> None:
    with open(config.SCHEMA_PATH, encoding="utf-8") as f:
        sql = f.read()
    with pool().connection() as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_LOCK,))
        try:
            conn.execute(sql)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_LOCK,))


def q(sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
    with pool().connection() as conn:
        return conn.execute(sql, params).fetchall()


def one(sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
    with pool().connection() as conn:
        return conn.execute(sql, params).fetchone()


def ex(sql: str, params: tuple | dict = ()) -> int:
    with pool().connection() as conn:
        return conn.execute(sql, params).rowcount


def jsonb(v: Any) -> Jsonb:
    return Jsonb(v)


# ------------------------------------------------------------------ settings

DEFAULT_SETTINGS: dict[str, dict[str, Any]] = {
    "alerts": {"email": [], "digest_hour": 8, "digest_enabled": True,
               "offair_enabled": True, "offair_minutes": 5},
    "smtp":   {"host": "", "port": 465, "username": "", "from": "", "tls": True},
    "clips":  {"retention_days": 30},
}


def get_settings() -> dict[str, dict[str, Any]]:
    out = copy.deepcopy(DEFAULT_SETTINGS)
    for r in q("SELECT key, value FROM settings"):
        if isinstance(r["value"], dict):
            out.setdefault(r["key"], {}).update(r["value"])
    return out


def set_setting(key: str, value: dict[str, Any]) -> None:
    ex("INSERT INTO settings (key, value, updated_at) VALUES (%s, %s, now()) "
       "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
       (key, Jsonb(value)))


# ------------------------------------------------------------------ audit

def audit(user: dict | None, action: str, detail: dict | None = None) -> None:
    try:
        ex("INSERT INTO audit_log (user_id, username, action, detail) VALUES (%s, %s, %s, %s)",
           (user["id"] if user else None, user["username"] if user else None,
            action, Jsonb(detail) if detail else None))
    except Exception as e:  # auditing must never break the action itself
        print(f"[AUDIT] failed to record {action}: {e}")
