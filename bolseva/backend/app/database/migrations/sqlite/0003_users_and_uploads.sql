-- 0003: users as a first-class table (every session, task and artifact belongs to one),
-- user uploads as artifacts (source = 'user'), and the voice room of a session.

CREATE TABLE IF NOT EXISTS users (
    user_id        TEXT PRIMARY KEY,
    display_name   TEXT,
    preferred_lang TEXT NOT NULL DEFAULT 'en',
    created_at     REAL NOT NULL,
    last_seen_at   REAL NOT NULL
);

INSERT OR IGNORE INTO users (user_id, created_at, last_seen_at)
    SELECT user_id, MIN(started_at), MAX(COALESCE(last_activity_at, started_at)) FROM sessions GROUP BY user_id;
INSERT OR IGNORE INTO users (user_id, created_at, last_seen_at)
    SELECT user_id, MIN(created_at), MAX(updated_at) FROM tasks GROUP BY user_id;
INSERT OR IGNORE INTO users (user_id, created_at, last_seen_at)
    SELECT user_id, MIN(created_at), MAX(created_at) FROM artifacts GROUP BY user_id;

ALTER TABLE artifacts ADD COLUMN source TEXT NOT NULL DEFAULT 'agent';   -- agent | user
ALTER TABLE artifacts ADD COLUMN file_name TEXT;                         -- original name of an upload
CREATE INDEX IF NOT EXISTS artifacts_user ON artifacts(user_id, source, created_at);

ALTER TABLE sessions ADD COLUMN voice_room TEXT;                          -- LiveKit room while a call is open
