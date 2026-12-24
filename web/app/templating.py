"""Jinja rendering with the current user, CSRF token and flash messages."""

import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates

from . import config
from .features import HAS_EXTRAS
from .security import csrf_token, current_user, is_admin, is_owner

_HERE = os.path.dirname(__file__)
templates = Jinja2Templates(directory=[os.path.join(_HERE, "templates"),
                                       os.path.join(_HERE, "extras", "templates")])


def _ago(value) -> str:
    if not value:
        return "—"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    secs = int((datetime.now(UTC) - value).total_seconds())
    if secs < 0:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return f"{secs}s ago"


def _dt(value, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not value:
        return "—"
    return value.astimezone(UTC).strftime(fmt) + " UTC"


def _local(value, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """A UTC timestamp in UK time (the admin panel's own times)."""
    if not value:
        return "—"
    return value.astimezone(ZoneInfo(config.DEFAULT_TZ)).strftime(fmt)


def _https(url) -> str:
    """Only let https URLs (e.g. Spotify artwork) into src/href attributes."""
    return url if isinstance(url, str) and url.startswith("https://") else ""


def _dur(secs) -> str:
    """45s, 3m 12s, 1h 04m"""
    if secs is None:
        return "—"
    secs = int(secs)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs // 3600}h {secs % 3600 // 60:02d}m"


def _filesize(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _span(secs) -> str:
    """A long stretch of time: 6 days 22h, 14h 05m, 45m"""
    secs = int(secs or 0)
    if secs >= 2 * 86400:
        return f"{secs // 86400} days {secs % 86400 // 3600}h"
    return _dur(secs)


_STATIC = os.path.join(os.path.dirname(__file__), "static")
_asset_versions: dict[str, str] = {}


def _asset(path: str) -> str:
    """/static/<path>?v=<file's modified time>: the address changes whenever
    the file does, so browsers and proxies fetch the new one after an
    update instead of using a stale cached copy."""
    v = _asset_versions.get(path)
    if v is None:
        try:
            v = str(int(os.path.getmtime(os.path.join(_STATIC, path))))
        except OSError:
            v = "0"
        _asset_versions[path] = v
    return f"/static/{path}?v={v}"


templates.env.globals["asset"] = _asset
templates.env.globals["has_extras"] = HAS_EXTRAS
templates.env.filters["ago"] = _ago
templates.env.filters["span"] = _span
templates.env.filters["filesize"] = _filesize
templates.env.filters["dur"] = _dur
templates.env.filters["https"] = _https
templates.env.globals["is_admin"] = is_admin
templates.env.globals["is_owner"] = is_owner
templates.env.filters["dt"] = _dt
templates.env.filters["local"] = _local


def _build_info() -> tuple[str, datetime | None]:
    """This image's commit and build time (set when the release pipeline
    builds it; "dev" and None for a local build)."""
    built = None
    try:
        built = datetime.fromisoformat(os.environ.get("APP_BUILD_TIME", "").replace("Z", "+00:00"))
    except ValueError:
        pass
    return os.environ.get("APP_VERSION", "dev"), built


APP_VERSION, APP_BUILT = _build_info()
templates.env.globals["app_version"] = APP_VERSION
templates.env.globals["app_built"] = APP_BUILT


def flash(request: Request, message: str, level: str = "success") -> None:
    request.session.setdefault("flash", []).append([level, message])
    # SessionMiddleware only saves on mutation of the top-level dict
    request.session["flash"] = request.session["flash"]


def render(request: Request, name: str, status_code: int = 200, **ctx):
    flashes = request.session.pop("flash", [])
    return templates.TemplateResponse(request, name, {
        "user": current_user(request),
        "csrf": csrf_token(request),
        "flashes": flashes,
        "app_name": config.APP_NAME,
        # set per request by the security-headers middleware (main.py)
        "csp_nonce": getattr(request.state, "csp_nonce", ""),
        **ctx,
    }, status_code=status_code)
