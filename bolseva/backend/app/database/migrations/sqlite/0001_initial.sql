-- 0001: core agent schema. Every statement is idempotent (IF NOT EXISTS), so databases created
-- before migrations existed upgrade cleanly.

CREATE TABLE IF NOT EXISTS tasks (
    task_id     TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    status      TEXT NOT NULL,
    stage       TEXT NOT NULL,
    state_json  TEXT NOT NULL,
    version     INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_until REAL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_user ON tasks(user_id, updated_at);

-- Append-only. User turns, tool results, approvals, guard verdicts, checkpoints.
CREATE TABLE IF NOT EXISTS task_events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT NOT NULL UNIQUE,
    task_id      TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   REAL NOT NULL,
    processed    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS events_task ON task_events(task_id, seq);
CREATE INDEX IF NOT EXISTS events_unprocessed ON task_events(processed, created_at);

-- One row per external action, keyed by idempotency key. Prevents double submits.
CREATE TABLE IF NOT EXISTS action_ledger (
    idem_key    TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    status      TEXT NOT NULL,          -- started | done
    action_json TEXT NOT NULL,
    result_json TEXT,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id           TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    run_at       REAL NOT NULL,
    reason       TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status       TEXT NOT NULL,         -- pending | running | done | failed | cancelled
    attempts     INTEGER NOT NULL DEFAULT 0,
    lease_until  REAL,
    last_error   TEXT
);
CREATE INDEX IF NOT EXISTS jobs_due ON scheduled_jobs(status, run_at);

CREATE TABLE IF NOT EXISTS secrets (
    ref        TEXT PRIMARY KEY,
    task_id    TEXT NOT NULL,
    kind       TEXT NOT NULL,
    ciphertext BLOB NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS user_profiles (
    user_id      TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    updated_at   REAL NOT NULL
);

-- A session = one sitting (app open / phone call). It can touch several tasks.
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    channel        TEXT NOT NULL,
    lang           TEXT NOT NULL,
    active_task_id TEXT,
    summary        TEXT NOT NULL DEFAULT '',
    started_at     REAL NOT NULL,
    ended_at       REAL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id, started_at);

-- Full conversation transcript (redacted), per session and task.
CREATE TABLE IF NOT EXISTS messages (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id    TEXT NOT NULL UNIQUE,
    session_id    TEXT,
    task_id       TEXT,
    role          TEXT NOT NULL,      -- user | agent
    text_en       TEXT NOT NULL,
    text_original TEXT,
    lang          TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'say',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, seq);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id, seq);

-- Files the agent produced: screenshots, page snapshots, research extracts, procedures, receipts.
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    session_id  TEXT,
    task_id     TEXT,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    mime        TEXT NOT NULL,
    path        TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    size        INTEGER NOT NULL,
    encrypted   INTEGER NOT NULL,
    meta_json   TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL
);
CREATE INDEX IF NOT EXISTS artifacts_task ON artifacts(task_id, created_at);
CREATE INDEX IF NOT EXISTS artifacts_session ON artifacts(session_id, created_at);

-- Long-term facts about the user, saved only with consent (never secrets).
CREATE TABLE IF NOT EXISTS user_memories (
    user_id    TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    source     TEXT NOT NULL,
    consented  INTEGER NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (user_id, key)
);

-- Verified procedures from official sources, reused across tasks and users until stale.
CREATE TABLE IF NOT EXISTS knowledge (
    service_key    TEXT NOT NULL,
    region         TEXT NOT NULL,
    procedure_json TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    fetched_at     REAL NOT NULL,
    expires_at     REAL NOT NULL,
    PRIMARY KEY (service_key, region)
);
