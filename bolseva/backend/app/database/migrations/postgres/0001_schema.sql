-- BolSeva schema for Postgres / Supabase.
--
-- Lives in its own schema (DATABASE_SCHEMA, default "bolseva"), which Supabase does NOT expose
-- through its auto-generated REST API, and every table has row-level security switched on with
-- no policies: only the backend's own database role (the connection string) can read or write.
--
--   users ──< sessions ──< messages          one user, many conversations, many turns
--     │          └──────< artifacts           files made in a conversation (session folder)
--     ├────────< artifacts (source='user')    uploads: images, PDFs (users/<id>/uploads/)
--     ├────────< tasks ──< task_events        agent tasks and their append-only event log
--     │            ├─────< scheduled_jobs     reminders, follow-ups, crash resumes
--     │            ├─────< action_ledger      idempotency for real-world actions
--     │            └─────< secrets            encrypted identifiers (vault)
--     └────────< user_memories                consented long-term facts
--   knowledge                                 verified procedures, shared across users

CREATE TABLE IF NOT EXISTS users (
    user_id        text PRIMARY KEY,
    display_name   text,
    preferred_lang text NOT NULL DEFAULT 'en',
    profile        jsonb NOT NULL DEFAULT '{}'::jsonb,   -- non-secret preferences (state, district...)
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_seen_at   timestamptz NOT NULL DEFAULT now()
);

-- A session = one conversation (app open / phone call). It can touch several tasks.
CREATE TABLE IF NOT EXISTS sessions (
    session_id       text PRIMARY KEY,
    user_id          text NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    channel          text NOT NULL,                         -- app | voice
    lang             text NOT NULL,
    status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed')),
    active_task_id   text,
    summary          text NOT NULL DEFAULT '',
    artifacts_dir    text,                                  -- folder, relative to the storage root
    voice_room       text,                                  -- LiveKit room while a call is open
    started_at       timestamptz NOT NULL,
    ended_at         timestamptz,
    last_activity_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id, started_at DESC);
CREATE INDEX IF NOT EXISTS sessions_status ON sessions(status, last_activity_at);

-- Every turn of every conversation (privacy-protected text; identifiers are masked).
CREATE TABLE IF NOT EXISTS messages (
    seq           bigserial PRIMARY KEY,
    message_id    text NOT NULL UNIQUE,
    session_id    text REFERENCES sessions(session_id) ON DELETE CASCADE,
    task_id       text,
    role          text NOT NULL CHECK (role IN ('user', 'agent')),
    text_en       text NOT NULL,
    text_original text,
    lang          text NOT NULL,
    kind          text NOT NULL DEFAULT 'say',
    meta          jsonb NOT NULL DEFAULT '{}'::jsonb,         -- stt confidence, offered choices
    created_at    timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, seq);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id, seq);

CREATE TABLE IF NOT EXISTS tasks (
    task_id     text PRIMARY KEY,
    user_id     text NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    status      text NOT NULL,
    stage       text NOT NULL,
    state       jsonb NOT NULL,                              -- the TaskState snapshot
    version     integer NOT NULL DEFAULT 0,
    lease_owner text,
    lease_until timestamptz,
    created_at  timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_user ON tasks(user_id, updated_at DESC);

-- Files: what the agent produced (screenshots, research, receipts, transcripts) and what the
-- user uploaded (source = 'user'). Bytes live on disk (encrypted); `path` is relative to the
-- storage root so folders can move.
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id text PRIMARY KEY,
    user_id     text NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    session_id  text,
    task_id     text,
    source      text NOT NULL DEFAULT 'agent' CHECK (source IN ('agent', 'user')),
    kind        text NOT NULL,
    title       text NOT NULL,
    file_name   text,
    mime        text NOT NULL,
    path        text NOT NULL,
    sha256      text NOT NULL,
    size        bigint NOT NULL,
    encrypted   boolean NOT NULL,
    meta        jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at  timestamptz NOT NULL,
    expires_at  timestamptz
);
CREATE INDEX IF NOT EXISTS artifacts_user ON artifacts(user_id, source, created_at);
CREATE INDEX IF NOT EXISTS artifacts_session ON artifacts(session_id, created_at);
CREATE INDEX IF NOT EXISTS artifacts_task ON artifacts(task_id, created_at);
CREATE INDEX IF NOT EXISTS artifacts_expiry ON artifacts(expires_at) WHERE expires_at IS NOT NULL;

-- Append-only. User turns, tool results, approvals, guard verdicts, audit records.
CREATE TABLE IF NOT EXISTS task_events (
    seq        bigserial PRIMARY KEY,
    event_id   text NOT NULL UNIQUE,
    task_id    text NOT NULL,
    kind       text NOT NULL,
    payload    jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    processed  boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS events_task ON task_events(task_id, seq);
CREATE INDEX IF NOT EXISTS events_unprocessed ON task_events(created_at) WHERE NOT processed;

-- One row per external action, keyed by idempotency key. Prevents double submits.
CREATE TABLE IF NOT EXISTS action_ledger (
    idem_key   text PRIMARY KEY,
    task_id    text NOT NULL,
    status     text NOT NULL CHECK (status IN ('started', 'done')),
    action     jsonb NOT NULL,
    result     jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id          text PRIMARY KEY,
    task_id     text NOT NULL,
    run_at      timestamptz NOT NULL,
    reason      text NOT NULL,
    payload     jsonb NOT NULL,
    status      text NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed', 'cancelled')),
    attempts    integer NOT NULL DEFAULT 0,
    lease_until timestamptz,
    last_error  text
);
CREATE INDEX IF NOT EXISTS jobs_due ON scheduled_jobs(status, run_at);
CREATE INDEX IF NOT EXISTS jobs_task ON scheduled_jobs(task_id, run_at);

CREATE TABLE IF NOT EXISTS secrets (
    ref        text PRIMARY KEY,
    task_id    text NOT NULL,
    kind       text NOT NULL,
    ciphertext bytea NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS secrets_task ON secrets(task_id, kind);

-- Long-term facts about the user, saved only with consent (never secrets).
CREATE TABLE IF NOT EXISTS user_memories (
    user_id    text NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    key        text NOT NULL,
    value      text NOT NULL,
    source     text NOT NULL,
    consented  boolean NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, key)
);

-- Verified procedures from official sources, reused across tasks and users until stale.
CREATE TABLE IF NOT EXISTS knowledge (
    service_key text NOT NULL,
    region      text NOT NULL,
    procedure   jsonb NOT NULL,
    content_hash text NOT NULL,
    fetched_at  timestamptz NOT NULL,
    expires_at  timestamptz NOT NULL,
    PRIMARY KEY (service_key, region)
);

-- One row per conversation, for listing and dashboards.
CREATE OR REPLACE VIEW conversations AS
SELECT s.session_id, s.user_id, s.channel, s.lang, s.status, s.summary, s.active_task_id,
       s.artifacts_dir, s.started_at, s.ended_at, s.last_activity_at,
       (SELECT count(*) FROM messages m WHERE m.session_id = s.session_id) AS message_count,
       (SELECT count(*) FROM artifacts a WHERE a.session_id = s.session_id) AS artifact_count
  FROM sessions s;

-- Row-level security on, no policies: Supabase's anon/authenticated roles see nothing; the
-- backend connects as the owner role, which bypasses RLS.
ALTER TABLE users          ENABLE ROW LEVEL SECURITY;
ALTER TABLE sessions       ENABLE ROW LEVEL SECURITY;
ALTER TABLE messages       ENABLE ROW LEVEL SECURITY;
ALTER TABLE tasks          ENABLE ROW LEVEL SECURITY;
ALTER TABLE artifacts      ENABLE ROW LEVEL SECURITY;
ALTER TABLE task_events    ENABLE ROW LEVEL SECURITY;
ALTER TABLE action_ledger  ENABLE ROW LEVEL SECURITY;
ALTER TABLE scheduled_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE secrets        ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_memories  ENABLE ROW LEVEL SECURITY;
ALTER TABLE knowledge      ENABLE ROW LEVEL SECURITY;
