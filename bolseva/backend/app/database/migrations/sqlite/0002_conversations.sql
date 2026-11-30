-- 0002: conversation lifecycle + one artifact folder per session.
--
--   sessions.status            active -> completed (on end, or after the idle timeout)
--   sessions.artifacts_dir     the session's folder, relative to the artifacts root:
--                                active/<session_id>                 while the conversation runs
--                                completed/<YYYY-MM-DD>/<session_id> after it is completed
--   sessions.last_activity_at  last message time; drives the idle sweep
--   messages.meta_json         per-turn extras (stt confidence, offered choices, template)
--   artifacts.path             now RELATIVE to the artifacts root, so the folder can move
--                              (session completion, a Docker volume, another machine).

ALTER TABLE sessions ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
ALTER TABLE sessions ADD COLUMN artifacts_dir TEXT;
ALTER TABLE sessions ADD COLUMN last_activity_at REAL;
UPDATE sessions SET status = 'completed' WHERE ended_at IS NOT NULL;
UPDATE sessions SET last_activity_at = COALESCE(ended_at, started_at);
CREATE INDEX IF NOT EXISTS sessions_status ON sessions(status, last_activity_at);

ALTER TABLE messages ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}';

-- Old rows stored absolute paths (".../artifacts/<user>/<session>/<task>/<id>"); keep the part
-- under the artifacts root. Those legacy files stay where they are and still resolve.
UPDATE artifacts
   SET path = substr(replace(path, '\', '/'), instr(replace(path, '\', '/'), '/artifacts/') + 11)
 WHERE instr(replace(path, '\', '/'), '/artifacts/') > 0;

-- One row per conversation, for listing and dashboards.
CREATE VIEW IF NOT EXISTS conversations AS
SELECT s.session_id, s.user_id, s.channel, s.lang, s.status, s.summary, s.active_task_id,
       s.artifacts_dir, s.started_at, s.ended_at, s.last_activity_at,
       (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.session_id) AS message_count,
       (SELECT COUNT(*) FROM artifacts a WHERE a.session_id = s.session_id) AS artifact_count
  FROM sessions s;
