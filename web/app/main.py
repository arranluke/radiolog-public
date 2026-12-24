import asyncio
import os
import secrets
import sys
from contextlib import asynccontextmanager
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from . import clips, config, db, offair_alerts, recorder_client, watchdog
from .features import hooks
from .routes import admin, auth, gaps, live, player, search
from .security import CSRFError, Forbidden, LoginRequired, hash_password
from .templating import render


def _bootstrap_admin() -> None:
    """Create the first user (as owner) from ADMIN_USERNAME/ADMIN_PASSWORD,
    only when the users table is empty. Installs from before the owner role
    existed get their earliest admin promoted, so there's always an owner."""
    if db.one("SELECT 1 FROM users LIMIT 1"):
        if not db.one("SELECT 1 FROM users WHERE role = 'owner' AND active"):
            row = db.one("UPDATE users SET role = 'owner' WHERE id = (SELECT id FROM users "
                         "WHERE role = 'admin' AND active ORDER BY created_at, id LIMIT 1) "
                         "RETURNING username")
            if row:
                db.audit(None, "user.owner.auto", {"username": row["username"]})
                print(f"[INIT] No owner yet: made '{row['username']}' (the first admin) the owner.")
        return
    if config.ADMIN_USERNAME and config.ADMIN_PASSWORD:
        # ON CONFLICT: both web workers run this at the same moment on first start
        db.ex("INSERT INTO users (username, password_hash, role) VALUES (%s, %s, 'owner') "
              "ON CONFLICT (username) DO NOTHING",
              (config.ADMIN_USERNAME, hash_password(config.ADMIN_PASSWORD)))
        print(f"[INIT] Created owner '{config.ADMIN_USERNAME}'. "
              "You can remove ADMIN_PASSWORD from the environment now.")
    else:
        print("[INIT] No users yet. Set ADMIN_USERNAME/ADMIN_PASSWORD, or run: "
              "docker compose exec web python -m app.cli create-user <name> --admin")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.apply_schema()
    _bootstrap_admin()
    clips.cleanup_old()
    hooks.start()
    dog = asyncio.create_task(watchdog.run())
    offair = asyncio.create_task(offair_alerts.run())
    yield
    offair.cancel()
    dog.cancel()


if not config.SECRET_KEY:
    print("[FATAL] SECRET_KEY is not set. Generate one with: "
          "python -c 'import secrets; print(secrets.token_urlsafe(48))'", file=sys.stderr)
    if os.environ.get("ALLOW_EPHEMERAL_SECRET") != "1":
        sys.exit(1)
    config.SECRET_KEY = secrets.token_urlsafe(48)

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY,
                   session_cookie="radiolog_session", max_age=config.SESSION_DAYS * 86400,
                   same_site="lax", https_only=config.COOKIE_SECURE)


SECURITY_HEADERS = [(b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"same-origin")]
# Only behind HTTPS (COOKIE_SECURE): tells browsers never to use plain http
# for this site again. Not includeSubDomains: other sites share the domain.
if config.COOKIE_SECURE:
    SECURITY_HEADERS.append((b"strict-transport-security", b"max-age=31536000"))

# Scripts: our own files, and inline <script> blocks carrying this request's
# nonce (templates add nonce="{{ csp_nonce }}"). Injected markup gets no
# nonce, so it can't run script even if an escaping bug lets it in.
# Styles stay "unsafe-inline" (style attributes are used throughout and
# can't run code). Images: ours plus https artwork (Spotify).
CSP = ("default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
       "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
       "media-src 'self' blob:; connect-src 'self'; font-src 'self'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


class SecurityHeaders:
    """Adds the headers to every response as it goes out. A plain ASGI
    middleware rather than @app.middleware("http"), which runs each response
    through an extra task and buffer: that gets in the way of streamed audio
    and the live Gaps stream noticing the browser has gone."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        nonce = secrets.token_urlsafe(16)
        scope.setdefault("state", {})["csp_nonce"] = nonce
        extra = SECURITY_HEADERS + [(b"content-security-policy",
                                     CSP.format(nonce=nonce).encode())]

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                have = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + \
                    [(k, v) for k, v in extra if k not in have]
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(SecurityHeaders)


class Compress:
    """Compresses pages, data, styles and scripts. Never audio, which is
    already compressed and is fetched in byte ranges that must match the
    file, nor the Gaps page's live stream, which has to go out at once."""

    SKIP = ("/recordings/", "/c/", "/api/live", "/healthz")
    SKIP_TYPES = (".woff2", ".woff", ".png", ".jpg", ".ico", ".webp")

    def __init__(self, app):
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1000, compresslevel=5)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        plain = (scope["type"] != "http" or path.startswith(self.SKIP) or path.endswith(self.SKIP_TYPES)
                 or any(k == b"range" for k, _ in scope["headers"]))
        await (self.app if plain else self.gzip)(scope, receive, send)


app.add_middleware(Compress)


def _wants_json(request: Request) -> bool:
    return request.url.path.startswith("/api/") or \
        "application/json" in request.headers.get("accept", "")


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, exc: LoginRequired):
    if _wants_json(request) or request.url.path.startswith("/recordings/"):
        return JSONResponse({"error": "login required"}, 401)
    nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse("/login?" + urlencode({"next": nxt}), 303)


@app.exception_handler(Forbidden)
def _forbidden(request: Request, exc: Forbidden):
    if _wants_json(request) or request.url.path.startswith("/recordings/"):
        return JSONResponse({"error": "forbidden"}, 403)
    return render(request, "error.html", 403, title="Not allowed",
                  message="Your account doesn't have access to this page.")


@app.exception_handler(CSRFError)
def _csrf(request: Request, exc: CSRFError):
    if _wants_json(request):
        return JSONResponse({"ok": False, "message": "Session expired — reload the page."}, 403)
    return render(request, "error.html", 403, title="Form expired",
                  message="That form was out of date (or your session expired). "
                          "Go back, reload the page and try again.")


@app.get("/healthz")
def healthz():
    try:
        db.one("SELECT 1")
        return PlainTextResponse("ok")
    except Exception:
        return PlainTextResponse("db unavailable", 503)


@app.get("/version")
def version():
    """Which commit the web app and each live recorder are running. The
    release pipeline reads this to confirm a deploy went live. Public: it
    shows only commit ids and recorder names."""
    return JSONResponse({"web": os.environ.get("APP_VERSION", "dev"),
                         "web_built": os.environ.get("APP_BUILD_TIME") or None,
                         "recorders": {n["name"]: n["version"]
                                       for n in recorder_client.nodes() if n["alive"]}})


app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")),
          name="static")
app.include_router(auth.router)
app.include_router(player.router)
app.include_router(gaps.router)
app.include_router(live.router)
app.include_router(search.router)
for extra in hooks.routers():
    app.include_router(extra)
app.include_router(admin.router)
