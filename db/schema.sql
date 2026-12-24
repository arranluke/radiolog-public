-- RadioLog schema. Idempotent: applied on startup by both the recorder
-- and the web app (under an advisory lock), so there's no separate migration
-- step for a fresh install. Station names are the recording folder names,
-- so other tables reference them by name (recordings outlive a deleted
-- station row until retention removes them).

CREATE TABLE IF NOT EXISTS stations (
    id              serial PRIMARY KEY,
    name            text NOT NULL UNIQUE CHECK (name ~ '^[A-Za-z0-9_-]+$'),
    display_name    text,
    url             text NOT NULL,
    pls             boolean NOT NULL DEFAULT false,
    bitrate         text NOT NULL DEFAULT '128k' CHECK (bitrate ~ '^[0-9]+k$'),
    retention_days  integer NOT NULL DEFAULT 42 CHECK (retention_days BETWEEN 1 AND 3650),
    timezone        text NOT NULL DEFAULT 'Europe/London',
    metadata_type   text NOT NULL DEFAULT 'stream',  -- allowed values: see stations_metadata_type_check below
    metadata_url    text,
    silence_alerts  boolean NOT NULL DEFAULT true,
    enabled         boolean NOT NULL DEFAULT true,
    notes           text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- Upgrades for databases created by earlier versions (safe to re-run).
-- metadata_source: for metadata_type 'copy', the station whose track info
-- this station mirrors.
ALTER TABLE stations ADD COLUMN IF NOT EXISTS metadata_source text;
ALTER TABLE stations DROP CONSTRAINT IF EXISTS stations_metadata_type_check;
ALTER TABLE stations ADD CONSTRAINT stations_metadata_type_check
    CHECK (metadata_type IN ('stream', 'copy', 'none'
    ));

-- Small key/value store for non-secret settings edited in the admin panel
-- (alert recipients, digest hour, SMTP host/user, clip retention, ...).
-- Secrets (the SMTP password, API keys) stay in environment variables.
CREATE TABLE IF NOT EXISTS settings (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- One row per recorded file. Replaces the per-day playlist.json manifests.
CREATE TABLE IF NOT EXISTS segments (
    id          bigserial PRIMARY KEY,
    station     text NOT NULL,
    rel_path    text NOT NULL UNIQUE,          -- Station/YYYY/MM/DD/HH-MM-SS.m4a
    start_utc   timestamptz NOT NULL,
    end_utc     timestamptz,
    bitrate     text,
    size_bytes  bigint,
    duration_s  real,
    state       text NOT NULL DEFAULT 'recording' CHECK (state IN ('recording', 'final')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS segments_station_start ON segments (station, start_utc);
CREATE INDEX IF NOT EXISTS segments_state ON segments (state) WHERE state = 'recording';
-- Which recorder wrote the file (each keeps recordings on its own disk).
-- NULL for rows from before multi-recorder support, or indexed by the web app.
ALTER TABLE segments ADD COLUMN IF NOT EXISTS node text;

-- Track / now-playing history. Replaces _meta/*.json and the Redis meta lists.
CREATE TABLE IF NOT EXISTS tracks (
    id       bigserial PRIMARY KEY,
    station  text NOT NULL,
    ts       timestamptz NOT NULL,
    title    text NOT NULL,
    spotify  jsonb,
    UNIQUE (station, ts)
);
CREATE INDEX IF NOT EXISTS tracks_station_ts ON tracks (station, ts);
CREATE INDEX IF NOT EXISTS tracks_title_lower ON tracks (lower(title) text_pattern_ops);

-- Fast "contains" search on track titles (the Search page). pg_trgm ships
-- with Postgres and is a trusted extension; if it can't be enabled for any
-- reason, search still works, just without the index.
DO $$ BEGIN
    CREATE EXTENSION IF NOT EXISTS pg_trgm;
EXCEPTION WHEN others THEN
    RAISE NOTICE 'pg_trgm not available (%): track search will run unindexed', SQLERRM;
END $$;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
        CREATE INDEX IF NOT EXISTS tracks_title_trgm ON tracks USING gin (title gin_trgm_ops);
    END IF;
END $$;


-- Replaces _silence/*.json and the Redis silence lists.
CREATE TABLE IF NOT EXISTS silence_events (
    id         bigserial PRIMARY KEY,
    station    text NOT NULL,
    start_utc  timestamptz NOT NULL,
    end_utc    timestamptz,
    level_db   real,
    UNIQUE (station, start_utc)
);
CREATE INDEX IF NOT EXISTS silence_station_start ON silence_events (station, start_utc);

CREATE TABLE IF NOT EXISTS users (
    id             serial PRIMARY KEY,
    username       text NOT NULL UNIQUE CHECK (username = lower(username)),
    password_hash  text NOT NULL,
    role           text NOT NULL DEFAULT 'viewer',  -- see users_role_check below
    all_stations   boolean NOT NULL DEFAULT true,
    active         boolean NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_login_at  timestamptz
);

-- owner: everything an admin can do, and can't be edited, reset, demoted or
-- deleted by admins (only by another owner). Upgradable for older databases.
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('owner', 'admin', 'viewer'));

-- Signed-in sessions. The cookie carries a random id; only its SHA-256 is
-- stored. Signing out deletes the row, so a copied cookie stops working
-- too, and "sign out on all other devices" deletes the rest.
CREATE TABLE IF NOT EXISTS user_sessions (
    id          text PRIMARY KEY,                -- sha256 of the cookie's session id
    user_id     integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    last_seen   timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS user_sessions_user ON user_sessions (user_id);

-- Station access for viewers with all_stations = false.
-- (Replaces the ALLOWED_STATIONS env var, per user instead of per container.)
CREATE TABLE IF NOT EXISTS user_stations (
    user_id  integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    station  text NOT NULL,
    PRIMARY KEY (user_id, station)
);

CREATE TABLE IF NOT EXISTS clips (
    id            text PRIMARY KEY,               -- unguessable token, used in the download URL
    station       text NOT NULL,
    local_date    date NOT NULL,
    start_hms     text NOT NULL,
    end_hms       text NOT NULL,
    rel_path      text,                           -- _clips/Station/<file>.mp3
    status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'error')),
    message       text,
    size_bytes    bigint,
    notify_email  text,
    created_by    integer REFERENCES users(id) ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz
);
CREATE INDEX IF NOT EXISTS clips_created ON clips (created_at);

CREATE TABLE IF NOT EXISTS audit_log (
    id        bigserial PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    user_id   integer REFERENCES users(id) ON DELETE SET NULL,
    username  text,
    action    text NOT NULL,
    detail    jsonb
);
CREATE INDEX IF NOT EXISTS audit_at ON audit_log (at DESC);

-- The recorder (RECORDER_NODE) that should record this station. NULL: any
-- recorder, shared out evenly. If the named recorder is down, the others
-- record it until it's back.
ALTER TABLE stations ADD COLUMN IF NOT EXISTS recorder text;

