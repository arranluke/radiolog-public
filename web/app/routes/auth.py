from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, db
from ..security import (FormBody, check_form_csrf, current_user, end_other_sessions, end_session,
                        hash_password, login_session, password_problem, require_user,
                        throttle, verify_password)
from ..templating import flash, render

router = APIRouter()


def _insecure_warning(request: Request) -> str | None:
    """Secure-only cookies are dropped on plain http (except localhost), which
    would make login silently fail. Say so instead."""
    if config.COOKIE_SECURE and request.url.scheme == "http" \
            and request.url.hostname not in ("localhost", "127.0.0.1"):
        return ("You're using plain http://, so sign-in can't work: this site requires HTTPS "
                "(COOKIE_SECURE=true). Open it through your HTTPS address, or set "
                "COOKIE_SECURE=false if it's only used on a private network.")
    return None


def _safe_next(url: str | None) -> str:
    """Only allow same-site relative redirects after login."""
    if not url:
        return "/"
    p = urlparse(url)
    if p.scheme or p.netloc or not url.startswith("/") or url.startswith("//"):
        return "/"
    return url


@router.get("/login")
def login_form(request: Request, next: str = "/"):
    if current_user(request):
        return RedirectResponse(_safe_next(next), 303)
    return render(request, "login.html", next=_safe_next(next), warning=_insecure_warning(request))


@router.post("/login")
def login(request: Request, form: FormBody):
    check_form_csrf(request, form)
    username = (form.get("username") or "").strip().lower()
    password = form.get("password") or ""
    nxt = _safe_next(form.get("next"))
    ip = request.client.host if request.client else "?"

    if throttle.blocked(ip, username):
        return render(request, "login.html", 429, next=nxt, username=username,
                      error="Too many failed attempts. Try again in 15 minutes.")

    row = db.one("SELECT * FROM users WHERE username = %s", (username,))
    ok = verify_password(row["password_hash"] if row else None, password)
    if not ok or not row["active"]:
        throttle.fail(ip, username)
        return render(request, "login.html", 401, next=nxt, username=username,
                      error="Incorrect username or password.")

    throttle.clear(ip, username)
    login_session(request, row)
    db.ex("UPDATE users SET last_login_at = now() WHERE id = %s", (row["id"],))
    return RedirectResponse(nxt, 303)


@router.post("/logout")
def logout(request: Request, form: FormBody):
    check_form_csrf(request, form)
    end_session(request)
    return RedirectResponse("/login", 303)


@router.get("/account")
def account(request: Request):
    require_user(request)
    return render(request, "account.html")


@router.post("/account")
def account_save(request: Request, form: FormBody):
    user = require_user(request)
    check_form_csrf(request, form)
    current, new, confirm = form.get("current") or "", form.get("new") or "", form.get("confirm") or ""
    error = None
    if not verify_password(user["password_hash"], current):
        error = "Your current password is incorrect."
    elif new != confirm:
        error = "The new passwords don't match."
    else:
        error = password_problem(new)
    if error:
        return render(request, "account.html", 400, error=error)

    new_hash = hash_password(new)
    db.ex("UPDATE users SET password_hash = %s WHERE id = %s", (new_hash, user["id"]))
    db.audit(user, "password.change")
    user["password_hash"] = new_hash
    end_other_sessions(request, user["id"])
    end_session(request)
    login_session(request, user)  # keep this browser signed in; all others are ended
    flash(request, "Password changed. You've been signed out everywhere else.")
    return RedirectResponse("/account", 303)


@router.post("/account/sign-out-others")
def account_sign_out_others(request: Request, form: FormBody):
    user = require_user(request)
    check_form_csrf(request, form)
    n = end_other_sessions(request, user["id"])
    db.audit(user, "sessions.end_others", {"ended": n})
    flash(request, f"Signed out on {n} other device{'' if n == 1 else 's'}." if n
          else "You weren't signed in anywhere else.")
    return RedirectResponse("/account", 303)
