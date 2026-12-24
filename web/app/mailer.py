"""Outgoing email. Host/user/from are admin-editable settings; the password
comes only from the SMTP_PASSWORD environment variable."""

import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from . import config, db


class MailNotConfigured(Exception):
    pass


def password_for(host: str) -> str:
    """SMTP_PASSWORD, but only for the server named in SMTP_HOST (when that
    is set), so an admin can't point the Settings page at a server of their
    own and receive the password."""
    if not config.SMTP_PASSWORD:
        return ""
    if config.SMTP_HOST and host.strip().lower() != config.SMTP_HOST:
        raise MailNotConfigured(
            f"The SMTP password is only used with {config.SMTP_HOST} (SMTP_HOST on the "
            f"server). To send through {host}, change SMTP_HOST there first.")
    return config.SMTP_PASSWORD


def send(to: list[str] | str, subject: str, text: str, html: str | None = None,
         smtp: dict | None = None) -> None:
    """smtp: settings to use instead of the saved ones (the Settings page's
    test button sends with what's on the form)."""
    smtp = smtp or db.get_settings()["smtp"]
    if not smtp.get("host"):
        raise MailNotConfigured("SMTP host is not set (Settings page).")
    recipients = [to] if isinstance(to, str) else list(to)
    from_addr  = smtp.get("from") or smtp.get("username") or "recorder@localhost"

    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, from_addr, ", ".join(recipients)
    msg.attach(MIMEText(text, "plain"))
    if html:
        msg.attach(MIMEText(html, "html"))

    password = password_for(smtp["host"]) if smtp.get("username") else ""
    port = int(smtp.get("port") or 465)
    # Check the server's certificate and name; without a context smtplib
    # encrypts but accepts any certificate.
    tls = ssl.create_default_context()
    if port == 465:
        conn = smtplib.SMTP_SSL(smtp["host"], port, timeout=15, context=tls)
    else:
        conn = smtplib.SMTP(smtp["host"], port, timeout=15)
        if smtp.get("tls", True):
            conn.starttls(context=tls)
    try:
        if password:
            conn.login(smtp["username"], password)
        conn.sendmail(from_addr, recipients, msg.as_string())
    finally:
        try:
            conn.quit()
        except Exception:
            pass
