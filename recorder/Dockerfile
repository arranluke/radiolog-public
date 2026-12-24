# Built from the repository root (see docker-compose.yml) so the shared
# database schema can be copied in.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY recorder/requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY db/schema.sql /app/schema.sql
COPY recorder/ /app/

# Runs as an unprivileged user, uid/gid 10001. The host folders mounted at
# /recordings and /config must belong to it:  chown -R 10001:10001 <folder>
RUN groupadd --system --gid 10001 radiolog \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin radiolog

# Code must be readable by that user whatever permissions the files had on
# the host (uploads can arrive as 640, owned by root)
RUN chmod -R a+rX /app

# Which commit this image was built from (set by the release pipeline; "dev"
# for a local build). Shown at /version and used to check a deploy went live.
ARG GIT_SHA=dev
ENV APP_VERSION=$GIT_SHA
LABEL org.opencontainers.image.revision=$GIT_SHA

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 10001:10001
CMD ["python3", "record.py"]
