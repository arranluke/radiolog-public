"""Turns audit-log rows into plain sentences for the Activity page and the
station page ("Turned silence emails off for 3 stations", not
"station.bulk.alerts_off")."""

from .features import hooks

# Filter groups on the Activity page: label -> action prefixes
ACTIONS = {
    "stations": ("Stations", ("station.", "recorder.")),
    "users":    ("Users and sign-in", ("user.", "password.")),
    "settings": ("Settings", ("settings.",)),
    **hooks.ACTIVITY_GROUPS,
}

FIELD_LABELS = {
    "display_name": "Display name", "url": "Stream URL", "pls": "Playlist URL",
    "bitrate": "Bitrate", "retention_days": "Keep for (days)", "timezone": "Timezone",
    "metadata_type": "Track info", "metadata_url": "Metadata API URL",
    "metadata_source": "Copy track info from", "silence_alerts": "Silence emails",
    "enabled": "Recording", "notes": "Notes",
    **hooks.STATION_LABELS,
}

BULK = {
    "alerts_on":  ("bi-envelope", "Turned silence emails on for"),
    "alerts_off": ("bi-envelope-slash", "Turned silence emails off for"),
    "enable":     ("bi-play-fill", "Started recording"),
    "disable":    ("bi-stop-fill", "Stopped recording"),
    "delete":     ("bi-trash", "Deleted"),
}


def _stations(names: list) -> str:
    names = [str(n) for n in names or []]
    if len(names) <= 4:
        return ", ".join(names) or "no stations"
    return f"{len(names)} stations ({', '.join(names[:3])} and {len(names) - 3} more)"


def _bool_word(v: str) -> str:
    return {"True": "on", "False": "off", "true": "on", "false": "off", "": "—"}.get(v, v)


def describe(row: dict) -> dict:
    """{at, username, icon, tone, text, changes: [(label, old, new)]}"""
    a, d = row["action"], row.get("detail") or {}
    st = d.get("station") or ""
    icon, tone, text, changes = "bi-dot", "", a, []

    if a == "station.create":
        icon, tone, text = "bi-plus-circle", "success", f"Added station {st}"
    elif a == "station.update":
        icon, text = "bi-pencil", f"Changed settings for {st}"
        for field, pair in (d.get("changed") or {}).items():
            old, new = (pair + ["", ""])[:2] if isinstance(pair, list) else ("", pair)
            if field in ("silence_alerts", "enabled", "pls", *hooks.STATION_DEFAULTS):
                old, new = _bool_word(str(old)), _bool_word(str(new))
            changes.append((FIELD_LABELS.get(field, field), old or "—", new or "—"))
        if not changes:
            text += " (nothing changed)"
    elif a == "station.delete":
        icon, tone, text = "bi-trash", "danger", f"Deleted station {st}"
    elif a == "station.restart":
        icon, text = "bi-arrow-clockwise", f"Restarted {st}"
    elif a == "station.enable":
        icon, tone, text = "bi-play-fill", "success", f"Started recording {st}"
    elif a == "station.disable":
        icon, tone, text = "bi-stop-fill", "warning", f"Stopped recording {st}"
    elif a.startswith("station.bulk."):
        icon, verb = BULK.get(a.rsplit(".", 1)[1], ("bi-collection", a))
        tone = "danger" if a.endswith("delete") else ""
        text = f"{verb} {_stations(d.get('stations'))}"
    elif a == "recorder.reload":
        icon, text = "bi-arrow-repeat", "Synced the recorder"
    elif a == "user.create":
        icon, tone = "bi-person-plus", "success"
        text = f"Added user {d.get('username')} ({d.get('role')})"
    elif a == "user.update":
        icon = "bi-person-gear"
        text = f"Changed user {d.get('username')}"
        extras = [f"role {d.get('role')}"] if d.get("role") else []
        if d.get("active") is False:
            extras.append("deactivated")
        if d.get("password_reset"):
            extras.append("password reset")
        if extras:
            text += " (" + ", ".join(extras) + ")"
    elif a == "user.delete":
        icon, tone, text = "bi-person-x", "danger", f"Deleted user {d.get('username')}"
    elif a in ("user.owner.auto", "user.role.cli"):
        icon = "bi-shield-lock"
        text = f"Made {d.get('username')} {'an owner' if a.endswith('auto') else d.get('role')} (from the server)"
    elif a == "password.change":
        icon, text = "bi-key", "Changed their own password"
    elif a == "settings.update":
        icon, text = "bi-gear", "Changed settings"
        alerts = d.get("alerts") or {}
        if alerts.get("email") is not None:
            changes.append(("Alert emails to", "", ", ".join(alerts.get("email") or []) or "nobody"))
        if alerts.get("digest_hour") is not None:
            on = alerts.get("digest_enabled", True)
            changes.append(("Daily summary", "", f"{alerts['digest_hour']:02d}:00" if on else "off"))
        if d.get("smtp_host") is not None:
            changes.append(("Mail server", "", d.get("smtp_host") or "—"))
    elif extra := hooks.describe(a, d):
        icon, text = extra

    return {"at": row["at"], "username": row.get("username"), "icon": icon, "tone": tone,
            "text": text, "changes": changes, "action": a}
