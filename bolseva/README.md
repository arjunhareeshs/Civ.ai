# BolSeva

A voice agent that helps people in Tamil Nadu with government schemes and services, in Tamil and English.

## Layout

```
bolseva/
├── livekit.yaml            local LiveKit server config
├── backend/                FastAPI + LangGraph agent + Playwright
│   ├── Dockerfile, pyproject.toml, uv.lock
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
2. the folder moves to `users/<user>/sessions/completed/<date>/<sid>/`;
3. `manifest.json` is written, listing ids, kinds and hashes but not the file contents.

Schema changes go in a new `backend/app/database/migrations/NNNN_name.sql`. They are applied at startup and tracked per database (`migrations/sqlite/`, `migrations/postgres/`).

## Run

All commands run from the **repository root** (the folder that contains `bolseva/`). The one
config file is `.env` there; copy `.env.example`. The app starts without it and shows which feature
needs which key. For Supabase set `DATABASE_URL` (Session pooler URI, port 5432); empty means local
SQLite in `bolseva/backend/data/`.

### Option A: Docker (everything)

```bash
docker compose up --build -d
docker compose ps          # wait until all four are "healthy"
```
Open http://localhost:3000

### Option B: on this machine (4 terminals, for development)

```bash
# 1. LiveKit (repo root)
docker compose up -d livekit-server
# 2. Backend
cd bolseva/backend && uv sync && uv run playwright install chromium
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
# 3. Voice agent (first time: python -m venv .venv; .venv\Scripts\pip install -r requirements.txt; .venv\Scripts\python agent.py download-files)
cd bolseva/voice && .venv\Scripts\python agent.py start
# 4. Web app
cd bolseva/frontend && npm install && npm run dev     # http://127.0.0.1:5173
```
On a busy laptop the voice worker may refuse calls (CPU gate); start it with
`VOICE_LOAD_THRESHOLD=0.999` for local testing. PowerShell: `$env:VOICE_LOAD_THRESHOLD="0.999"` (not `set`).

## Test

```bash
cd bolseva/backend && uv run pytest -q                 # about 160 tests, offline (no credits)
cd bolseva/voice && .venv\Scripts\python -m pytest -q  # offline + live Sarvam (+ e2e when services run)
$env:PYTHONUTF8="1"; .venv\Scripts\python -m pytest -s tests/test_app_flow_e2e.py   # full web-app voice flow (PowerShell)
```

### Manual check in the browser
1. Open the web app: the greeting appears, `/api/health` shows `"db":"ok"`.
2. Type "I want to apply for old age pension in Tamil Nadu" -> an answer from official sources.
3. Tap the mic: allow the microphone, BolSeva speaks; say the same request -> spoken answer,
   with "I'm checking the official process" while it works.
4. Say "தமிழ்ல பேசுங்க, என்ன டாக்குமெண்ட்ஸ் வேணும்?" -> answer in Tamil.
5. Paper-clip: attach a photo or PDF -> card shows "Uploaded"; file is in
   `backend/data/users/<your id>/uploads/` (encrypted) and in `GET /api/users/<id>/uploads`.
6. If the agent opens a website, the live browser panel streams it; "Take over" gives you the mouse.
7. "My Tasks" lists your real tasks. End the call with the red phone button.
