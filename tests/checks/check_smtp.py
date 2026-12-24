"""SMTP password pinning and certificate checks, web app and recorder.
Usage: python -I test_smtp.py <src_extract dir>"""
import importlib, os, ssl, sys

root = sys.argv[1]
os.environ["SECRET_KEY"] = "x" * 50
os.environ["SMTP_PASSWORD"] = "pw-123"
sys.path.insert(0, os.path.join(root, "web"))

calls = []


class FakeConn:
    def __init__(self, host, port, timeout=None, context=None):
        calls.append(("connect", host, port, context))
    def starttls(self, context=None): calls.append(("starttls", context))
    def login(self, u, p): calls.append(("login", u, p))
    def sendmail(self, *a): calls.append(("sendmail",))
    def quit(self): pass


def check_ctx(ctx):
    assert isinstance(ctx, ssl.SSLContext), ctx
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname, "certificate not checked"


def web(pin):
    os.environ["SMTP_HOST"] = pin
    from app import config, mailer
    importlib.reload(config); importlib.reload(mailer)
    mailer.smtplib.SMTP_SSL = FakeConn
    mailer.smtplib.SMTP = FakeConn
    return mailer


# --- web app
m = web("")
calls.clear(); m.send("a@b.co", "s", "t", smtp={"host": "mail.example.com", "port": 465, "username": "u"})
check_ctx(calls[0][3]); assert ("login", "u", "pw-123") in calls
print("web, no SMTP_HOST: works as before, certificate checked (465) ✓")

calls.clear(); m.send("a@b.co", "s", "t", smtp={"host": "mail.example.com", "port": 587, "username": "u", "tls": True})
check_ctx(calls[1][1]); assert ("login", "u", "pw-123") in calls
print("web, STARTTLS on 587: certificate checked ✓")

m = web("Mail.Example.com")
calls.clear(); m.send("a@b.co", "s", "t", smtp={"host": "mail.example.com ", "port": 465, "username": "u"})
assert ("login", "u", "pw-123") in calls
print("web, SMTP_HOST matches (any case): password used ✓")

calls.clear()
try:
    m.send("a@b.co", "s", "t", smtp={"host": "evil.example.net", "port": 465, "username": "u"})
    raise SystemExit("FAILED: sent to another host")
except m.MailNotConfigured as e:
    assert calls == [], "should not even connect"
    print("web, other server: refused before connecting ✓ ->", e)

calls.clear(); m.send("a@b.co", "s", "t", smtp={"host": "relay.local", "port": 25, "username": "", "tls": False})
assert not any(c[0] == "login" for c in calls)
print("web, other server without a username: allowed, no password sent ✓")

# --- the Settings test button goes through the same check
from app.routes import admin  # noqa: E402
assert "smtp_host_pin=config.SMTP_HOST" in open(admin.__file__, encoding="utf-8").read()

# --- recorder
sys.path.insert(0, os.path.join(root, "recorder"))
import record  # noqa: E402
record.smtplib.SMTP_SSL = FakeConn
record.smtplib.SMTP = FakeConn
cfg = {"host": "mail.example.com", "port": 465, "username": "u", "password": "pw-123"}

os.environ["SMTP_HOST"] = ""
calls.clear(); record._smtp_connect(cfg)
check_ctx(calls[0][3]); assert ("login", "u", "pw-123") in calls
print("recorder, no SMTP_HOST: works as before, certificate checked ✓")

os.environ["SMTP_HOST"] = "mail.example.com"
calls.clear(); record._smtp_connect(cfg); assert ("login", "u", "pw-123") in calls
calls.clear()
try:
    record._smtp_connect(dict(cfg, host="evil.example.net"))
    raise SystemExit("FAILED")
except RuntimeError as e:
    assert calls == []
    print("recorder, other server: refused before connecting ✓ ->", e)

calls.clear(); record._smtp_connect(dict(cfg, port=587, tls=True))
check_ctx(calls[1][1])
print("recorder, STARTTLS: certificate checked ✓")

# send_email logs a refusal rather than crashing the alert worker
record._current_cfg = {"smtp": dict(cfg, host="evil.example.net"), "alerts": {"email": ["a@b.co"]}}
record.send_email({}, "subj", "body")
print("recorder alert worker survives a refused send ✓")
print("ALL CHECKS PASSED")
