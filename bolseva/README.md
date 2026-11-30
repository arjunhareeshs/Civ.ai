# BolSeva

A voice agent that helps people in Tamil Nadu with government schemes and services, in Tamil and English.

## Layout

```
bolseva/
├── docker-compose.yml      full stack: livekit-server, backend, voice-agent, frontend
├── livekit.yaml            local LiveKit server config
├── .env / .env.example     LiveKit + Sarvam keys (voice stack)
├── backend/                FastAPI + LangGraph agent + Playwright
│   ├── Dockerfile, .env(.example), pyproject.toml, uv.lock
│   ├── data/               ALL runtime state (gitignored; /data volume in Docker)
│   │   ├── agent.sqlite        tasks, events, sessions + messages (conversations), artifact index, vault
│   │   ├── vault.key           dev-only encryption key (use VAULT_KEY in production)
│   │   ├── artifacts/          active/<session>/  ->  completed/<YYYY-MM-DD>/<session>/ (+ manifest.json)
│   │   └── cache/              LLM + search caches, credit/usage counters
│   └── app/
│       ├── main.py             ASGI entry (opens the DB at startup, closes it on shutdown)
│       ├── config.py           typed settings (DATA_DIR and derived paths)
│       ├── api/                HTTP + WebSocket API (server.py), minimal live page
│       ├── agent/              graph, runtime, session runtime, nodes, policies, executor, prompts, templates
│       ├── database/           connection.py (lifecycle), migrations/ (NNNN_*.sql), repositories/ (SqliteStore)
│       ├── memory/             sessions, conversation, artifacts, vault, privacy, user/task/knowledge memory
│       ├── knowledge/          lexicons, UI signals, official domains (YAML)
│       ├── llm/                Gemini client, rate/credit guard, cache, circuit breaker
│       ├── tools/              browser (Playwright), web_search (Tavily), http mock sites, registry
│       ├── workers/            background jobs, crash recovery, idle-session completion
│       └── tests/              unit, agent, integration
├── voice/                  LiveKit Agents + Sarvam voice worker (agent.py, workflow.py, config.yaml, prompts.yaml)
├── frontend/               React + Vite web app (Dockerfile + nginx.conf for the container)
├── scripts/                llm_smoke.py
└── docs/                   PRD, problem statement, agent architecture/plan/implementation
```

## Conversations and artifacts

- `sessions`: one row per conversation, with status `active` → `completed`, summary, folder, last activity.
- `messages`: every turn (privacy-protected), with `meta_json` holding STT confidence and offered choices.
- `conversations`: a view with one row per session, including message and artifact counts.
- `artifacts`: index of the session's files. Paths are stored relative to `data/artifacts`, so folders can move.

When a session ends (`POST /api/sessions/{sid}/end`, a call hang-up, or `SESSION_IDLE_TIMEOUT_S` with no activity):
1. its encrypted transcript is saved into the folder;
2. the folder moves to `completed/<date>/<sid>/`;
3. `manifest.json` is written, listing ids, kinds and hashes but not the file contents.

Schema changes go in a new `backend/app/database/migrations/NNNN_name.sql`. They are applied at startup and tracked with `PRAGMA user_version`.

## Run

```bash
# Docker: whole stack
docker compose up --build -d
docker compose ps                     # wait for "healthy"
# web app http://127.0.0.1:8080 · API http://127.0.0.1:8000/api/health · LiveKit ws://127.0.0.1:7880

# Host: backend only
cd backend && uv sync && uv run playwright install chromium
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000

# Tests
cd backend && uv run pytest -q
cd voice && .venv/Scripts/python -m pytest -q    # Windows path; .venv/bin/python on Linux/macOS
```
