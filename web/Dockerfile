# Built from the repository root (see docker-compose.yml) so the shared
# database schema can be copied in.
FROM python:3.12-slim

# ffmpeg/ffprobe: clip creation and the "Test stream" button
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY web/requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY db/schema.sql /app/schema.sql
COPY web/app /app/app

# Runs as an unprivileged user, uid/gid 10001. The host folders mounted at
# /recordings must belong to it:  chown -R 10001:10001 <folder>
RUN groupadd --system --gid 10001 radiolog \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin radiolog

# Code must be readable by that user whatever permissions the files had on
# the host (uploads can arrive as 640, owned by root)
RUN chmod -R a+rX /app

# Which commit this image was built from, and when (set by the release
# pipeline; "dev" and blank for a local build). Shown at /version and in the
# profile menu; /version is also how a release checks it went live.
ARG GIT_SHA=dev
ARG BUILD_TIME=
ENV APP_VERSION=$GIT_SHA APP_BUILD_TIME=$BUILD_TIME
LABEL org.opencontainers.image.revision=$GIT_SHA org.opencontainers.image.created=$BUILD_TIME

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 10001:10001
EXPOSE 8000
# --proxy-headers: trust X-Forwarded-Proto/For from your reverse proxy so the
# app knows requests arrived over HTTPS and sees real client IPs.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips=\"${FORWARDED_ALLOW_IPS:-*}\" --workers ${WEB_WORKERS:-2}"]
