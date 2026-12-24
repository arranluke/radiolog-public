"""All configuration comes from environment variables (see .env.example)."""

import os


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


DATABASE_URL       = os.environ.get("DATABASE_URL", "postgresql://radiolog:radiolog@radiolog-db:5432/radiolog")
SCHEMA_PATH        = os.environ.get("SCHEMA_PATH", "/app/schema.sql")
RECORDINGS_ROOT    = os.path.realpath(os.environ.get("RECORDINGS_ROOT", "/recordings"))
# The recorder whose recordings are in RECORDINGS_ROOT; other recorders'
# are fetched over HTTP from their control API.
LOCAL_NODE         = os.environ.get("RECORDER_NODE", "main")

RECORDER_API_URL   = os.environ.get("RECORDER_API_URL", "http://radiolog-recorder:5001").rstrip("/")
RECORDER_API_TOKEN = os.environ.get("RECORDER_API_TOKEN", "")

REDIS_HOST         = os.environ.get("REDIS_HOST", "redis")
REDIS_PORT         = int(os.environ.get("REDIS_PORT", "6379"))
REDIS_DB           = int(os.environ.get("REDIS_DB", "0"))
REDIS_PASSWORD     = os.environ.get("REDIS_PASSWORD") or None

SECRET_KEY         = os.environ.get("SECRET_KEY", "")
# Set to false only if you are serving over plain http (not recommended).
COOKIE_SECURE      = _bool("COOKIE_SECURE", True)
SESSION_DAYS       = int(os.environ.get("SESSION_DAYS", "14"))

# The address people use to reach the site, e.g. https://recorder.example.org.
# Links in emails use it; without it they fall back to the request's Host
# header, which a client can set.
PUBLIC_URL         = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
SMTP_PASSWORD      = os.environ.get("SMTP_PASSWORD", "")
# The only mail server SMTP_PASSWORD may be sent to. Set it so that changing
# the server on the Settings page can't send the password somewhere else.
SMTP_HOST          = os.environ.get("SMTP_HOST", "").strip().lower()


# Optional: create this admin on first start if there are no users yet.
ADMIN_USERNAME     = os.environ.get("ADMIN_USERNAME", "").strip().lower()
ADMIN_PASSWORD     = os.environ.get("ADMIN_PASSWORD", "")

APP_NAME           = os.environ.get("APP_NAME", "RadioLog")
DEFAULT_TZ         = "Europe/London"  # must match the recorder's DEFAULT_STATION_TZ

CLIP_WORKERS       = int(os.environ.get("CLIP_WORKERS", "2"))
MAX_CLIP_SECONDS   = int(os.environ.get("MAX_CLIP_SECONDS", str(3 * 3600)))
