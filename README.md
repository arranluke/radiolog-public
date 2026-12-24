# RadioLog

Records radio streams around the clock and lets you listen back to any
moment. Each station is saved as one audio file per hour, with the tracks it
played and any silences or outages. A web app gives you a player with a
24-hour timeline, track search, clips you can share, alerts, and an admin
panel for stations and users.

Note: AI was used to assist development of RadioLog

## Features

- **Player** with a 24-hour timeline for each station and day: zoom, seek,
  silences marked, and the track playing at each moment. The hour being
  recorded plays live. Works on phones, including lock-screen controls.
- **Clips:** pick a start and end and get a link that plays without signing
  in. Clips expire after 30 days by default.
- **Track history** from the stream's own metadata, or copied from another
  station, with search across every station and day, and CSV export.
- **Alerts:** emails when a station goes silent or off air, and when it's back,
  plus a daily summary. The Gaps page shows what's wrong right now.
- **Stations** are added, edited, stopped and restarted in the browser. Each
  has its own retention (1 to 3,650 days), bitrate and timezone.
- **Users** with owner, admin and viewer roles. Viewers can be limited to
  particular stations. An activity log records every change.

## Install

You need a server with Docker and the Compose plugin, and an HTTPS reverse
proxy in front of the web app (sign-in cookies are HTTPS-only).

1. Download it and create `.env`:
   ```sh
   git clone https://github.com/arranluke/radiolog-public.git radiolog
   cd radiolog
   cp .env.example .env
   # fill in POSTGRES_PASSWORD, RECORDER_API_TOKEN and SECRET_KEY, each with:
   openssl rand -hex 32
   # and set ADMIN_USERNAME, ADMIN_PASSWORD and PUBLIC_URL
   ```
2. Make the folders. The containers run as user 10001, which must own the
   recordings and config folders:
   ```sh
   mkdir -p recordings config backups
   sudo chown -R 10001:10001 recordings config
   ```
3. Start it:
   ```sh
   docker compose up -d --build
   docker compose logs -f recorder
   ```
4. Sign in with `ADMIN_USERNAME`, then remove `ADMIN_PASSWORD` from `.env`.
5. Add stations under **Stations > Add station**, and set the mail server and
   who gets alerts under **Admin > Settings**.

The web app listens on `127.0.0.1:8080`. An example Caddy config:

```
recorder.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

For nginx, pass `X-Forwarded-Proto` and `X-Forwarded-For`, and turn off
`proxy_buffering`.

## Settings

Set these in `.env`:

| Variable | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | Database password |
| `RECORDER_API_TOKEN` | Shared secret between the web app and the recorder |
| `SECRET_KEY` | Signs sessions; changing it signs everyone out |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | First user, created only when there are none |
| `SMTP_PASSWORD`, `SMTP_HOST` | Mail password, and the only server it may be sent to |
| `PUBLIC_URL` | The site's address, used in email links |
| `RECORDINGS_DIR` | Host folder for recordings |
| `BACKUP_DIR`, `BACKUP_HOUR` | Where nightly database backups go, and the hour (UTC) |
| `WEB_PORT`, `WEB_BIND` | Where the web app listens on the host |
| `RECORDER_CONTINUOUS` | `true`: one connection per station, files cut on the hour |
| `COOKIE_SECURE` | Keep `true` unless you're on plain http on a private network |

## Good to know

- **Disk space:** about 1 GB per station per day at 96k.
- **Backups:** the database is backed up nightly, keeping 7 days. The
  recordings aren't: they're ordinary files in `RECORDINGS_DIR`.
- **Never run `docker compose down -v`.** The `-v` deletes the database.
- **Locked out:** `docker compose exec web python -m app.cli reset-password <name>`.
- **Updating:** `git pull`, then `docker compose up -d --build`. The database
  upgrades itself. Recording stops for a few seconds.
- Check that you're allowed to record the stations you add.

## How it's built

```
recorder/   Python: runs ffmpeg for each station, detects silence, logs tracks
web/        Python (FastAPI, Jinja, Bootstrap): player, search, alerts, admin
db/         Postgres schema shared by both, and the backup script
tests/      pytest checks
```

Audio is stored as `<Station>/<YYYY>/<MM>/<DD>/<HH-MM-SS>.m4a`. Everything else
is in Postgres, with live status in Redis.

## Contributing

Bug reports and ideas are welcome as issues. Please open an issue before
writing code: this repository is generated from another one, so pull requests
can't be merged here directly.

## Licence

RadioLog is free software under the
[GNU Affero General Public License v3.0](LICENSE). You can use, change and
share it. If you change it and let other people use it, including over a
network, you must offer them your version's source code under the same licence.

Bootstrap and Bootstrap Icons, in `web/app/static/vendor/`, are under the MIT
licence.
