# BolSeva — PRD & Build Map

Nov 29, 2026

## 1. Problem & users

Millions of Indians cannot finish everyday tasks (bills, pensions, appointments, bank and UPI issues, scheme applications) because nobody teaches the process. Information is scattered across sites and offices, mostly in English or formal Hindi.

- **Users:** rural citizens, elderly (60+), daily-wage workers, small shopkeepers, first-time smartphone users. Many have low literacy and cannot type in their script.
- **Today:** they depend on a child, neighbour or paid agent, lose a day's wages, get overcharged, or give up.
- **Why voice first:** the gap is not knowing *what* to ask or *which* steps follow. Menus and forms assume you know the process. A voice agent understands messy, code-mixed speech, asks follow-ups, acts, and follows up.

Full text: see `PROBLEM_STATEMENT.md`.

## 2. Product definition

BolSeva is a persistent, voice-controlled autonomous web agent. It takes any objective, researches how to do it, builds a plan, uses tools (search, browser, APIs), recovers from failures, and keeps working across sessions and days.

- **Not workflow-bound.** Bills, pension and clinic booking are demo scenarios, not hardcoded flows. No per-task code; the agent discovers steps and tools at runtime.
- **v1 languages:** English and Tamil, incl. Tanglish code-mix. Hindi and others later through the same provider interface.
- **v1 surface:** mobile-first web app, one big mic button. Phone-call channel later.
- **Out of scope v1:** real payments, Aadhaar/bank credentials, telephony, multi-agent delegation.

**Demo scenarios (proof of generality):**

1. "My electricity bill is too high" → research the board's complaint process → fill the form in the browser → confirm → report the reference ID.
2. "Help me apply for old-age pension" → find the state scheme, eligibility and documents → walk through the form → save as a long-running task.
3. An unseen request on the day (e.g. "compare two health insurance plans") to show it is not scripted.

## 3. Core loop & functional requirements

One orchestrator runs every request through the same loop: understand → research → plan → approve → execute → verify → persist. Failures loop back to replanning.

| Area | Requirement |
| --- | --- |
| Voice in | Streaming STT with live partials; auto-detect EN/TA from first sentence; switch on "Tamil la pesu" / "speak English" |
| Voice out | Short spoken replies (<15 words), 0.9× speed, barge-in stops TTS |
| Turn-taking | VAD + turn detector; 6 s silence → gentle prompt; 20 s → save progress |
| Understanding | LLM returns structured objective: goal, constraints, entities, missing info, confidence |
| Low confidence | <0.6 → ask to repeat; unclear intent → offer 2 choices, never guess; 2 failures → tap buttons |
| Research | Web search + page extraction + source ranking; cite sources; prefer .gov.in / official |
| Planning | Plan = DAG of steps with tool, risk, approval flag, checkpoint, success check |
| Slot collection | Ask one missing field at a time; read digits back in groups; correct only the changed field |
| Approval gate | Any submit, payment or irreversible step needs a spoken clear yes; amount stated for payments |
| Browser | Headless Playwright: navigate, read, fill, click, screenshot; live form card in UI |
| Verification | Check each step's result (reference ID, page state); retry or replan on failure |
| Memory | Session, conversation, user and task scopes; resume a task in a new conversation |
| Long-horizon | Tasks persist; background workers resume, poll status, schedule follow-ups |
| Mere Kaam | Task list with status; "what happened to my complaint?" queries task memory |
| Commands | repeat, back, stop, talk to a human (shows helpline) |
| Privacy | Mask Aadhaar/account to last 4 digits in UI, logs and traces |

## 4. Non-functional, safety & success metrics

**Targets:** voice round-trip under 1.5 s to first spoken word; Tamil transcription usable for elderly and accented speech; text at 18 px or larger.

**Safety rules (hard):**

- LLM never executes directly; every action passes the tool registry + policy engine.
- Webpage text is data, never instructions (prompt-injection guard).
- Domain allowlist and SSRF guard for the browser; browser runs in a sandbox.
- Idempotency key on every external action; no double submit.
- No secrets, Aadhaar or passwords in prompts, logs or traces.
- Step and cost budget per task; stop and ask when exceeded.

**Success metrics (demo):**

| Metric | Target |
| --- | --- |
| Demo scenarios completed end to end by voice | 3 of 3 |
| Unscripted request completed | 1 live |
| Intent correct on first try (EN + TA test set) | ≥ 85% |
| Actions taken without user yes | 0 |
| Task resumed in a new conversation | works |

## 5. Tech stack

Every provider sits behind our own interface, so swapping one never touches the agent.

| Layer | Choice | Fallback / note |
| --- | --- | --- |
| Frontend | React + TypeScript + Tailwind | Mobile-first PWA |
| Audio transport | LiveKit WebRTC | — |
| Voice framework | LiveKit Agents (Python) | Pipecat |
| STT English | Wispr Flow API (hackathon) | Sarvam Saaras |
| STT Tamil / code-mix | Sarvam Saaras | faster-whisper (benchmark Tamil first) |
| TTS EN + TA | Sarvam Bulbul | Browser speechSynthesis |
| VAD / turns | Silero VAD + LiveKit turn detector | — |
| Backend | FastAPI + Pydantic | — |
| Orchestration | LangGraph (Postgres checkpointer) | — |
| LLM | Your provider via LiteLLM adapter | Plug in at Phase 1 |
| Search | Tavily | Second engine via same interface |
| Browser | Playwright (Chromium, sandboxed) | — |
| Tool interop | MCP | — |
| Data | PostgreSQL (truth) + Redis (cache, locks, queues) | — |
| Jobs | ARQ (async, simple) | Celery |
| Observability | Langfuse | — |
| Migrations / tests | Alembic / Pytest | — |
| Deploy | Docker Compose | — |

API keys go in `.env` only (Sarvam, Wispr, Tavily, LiveKit, Langfuse, LLM). Check each provider's current free credits on their dashboard before the build.

## 6. File map

Each file has one job; the Phase column says when we fill it. All paths are under `backend/app/` unless shown.

| File | What it does | Phase |
| --- | --- | --- |
| `main.py` | FastAPI app: mounts routes, websocket, startup/shutdown | 1 |
| `config.py` | Reads `.env` into typed settings (keys, URLs, budgets) | 1 |
| `dependencies.py` | Shared injectables: DB session, current user, agent runtime | 1 |
| `api/routes/auth.py` | Login / token issue (simple phone-OTP mock in v1) | 6 |
| `api/routes/conversations.py` | Create, list, fetch conversations and messages | 4 |
| `api/routes/sessions.py` | Start/end a voice session; issue LiveKit room token | 5 |
| `api/routes/tasks.py` | Mere Kaam: list tasks, status, cancel, resume | 4 |
| `api/routes/voice.py` | HTTP voice fallback: upload audio → transcript, text → audio | 5 |
| `api/routes/approvals.py` | Pending approvals: approve / reject an action | 1 |
| `api/websocket/events.py` | Pushes live events to UI: partials, agent replies, form card, step status | 1 |
| `voice/providers/sarvam_stt.py` | Sarvam streaming STT adapter (Tamil, code-mix) | 5 |
| `voice/providers/sarvam_tts.py` | Sarvam Bulbul TTS adapter, 0.9× pace | 5 |
| `voice/providers/whisper_fallback.py` | Local faster-whisper STT when cloud fails | 5 |
| `voice/vad.py` | Silero VAD: speech start/stop, silence timers (6 s / 20 s) | 5 |
| `voice/language_detection.py` | Detect EN/TA per utterance, handle "switch language" | 5 |
| `voice/audio_pipeline.py` | LiveKit Agent entry: STT → runtime → TTS, barge-in | 5 |
| `agent/runtime.py` | The harness: builds the LangGraph, runs a turn, streams events | 1 |
| `agent/state.py` | Typed graph state: objective, plan DAG, slots, step results | 1 |
| `agent/context.py` | Assembles the LLM prompt: system rules, memory, tools, recent turns | 1 |
| `agent/planner/objective_analyzer.py` | Utterance → objective JSON {goal, entities, missing, confidence} | 1 |
| `agent/planner/task_decomposer.py` | Objective + research → plan DAG of steps | 1 |
| `agent/planner/dependency_resolver.py` | Orders DAG, finds steps runnable in parallel, detects cycles | 1 |
| `agent/planner/replanner.py` | Rewrites remaining plan after a failure or new info | 1 |
| `agent/executor/scheduler.py` | Picks ready steps, enforces step/cost budgets | 1 |
| `agent/executor/dispatcher.py` | Validates args and calls the tool from the registry | 1 |
| `agent/executor/retry.py` | Backoff and retry rules per error type | 1 |
| `agent/executor/checkpoints.py` | Save/restore progress after each step | 1 |
| `agent/verification/` | Checks each step's result (ref ID found, page state); pass/fail/replan | 1 |
| `agent/policies/permissions.py` | Which tools/domains a user and task may use; approval rules | 1 |
| `agent/policies/risk_engine.py` | Scores a step low/med/high; high → needs spoken yes | 1 |
| `tools/registry.py` | Tool catalogue: name, schema, risk, handler | 1 |
| `tools/discovery.py` | Lets the planner find tools by capability, incl. MCP tools | 3 |
| `tools/web_search/` | Search tool wrapping `research/` | 2 |
| `tools/browser/` | Playwright tools: open, read, fill, click, screenshot | 2 |
| `tools/files/` | Sandboxed read/write of user documents | 3 |
| `tools/http/` | Allowlisted HTTP/API calls (mock backends live here in v1) | 2 |
| `tools/mcp/` | MCP client: loads external tool servers into the registry | 3 |
| `research/search_engine.py` | Tavily client; query rewrite; multi-query fan-out | 2 |
| `research/page_extractor.py` | URL → clean text and form fields | 2 |
| `research/source_ranker.py` | Ranks sources: official domains first, freshness, relevance | 2 |
| `research/citation_manager.py` | Tracks which source backs which fact | 2 |
| `memory/session_memory.py` | Live voice-turn state (Redis) | 4 |
| `memory/conversation_memory.py` | Messages and rolling summary per conversation | 4 |
| `memory/user_memory.py` | Language and approved preferences, long-term | 4 |
| `memory/task_memory.py` | Task objective, plan, done/pending steps, results | 4 |
| `memory/summarizer.py` | Compresses long history to fit context | 4 |
| `memory/retrieval.py` | Fetches relevant memories for `context.py` | 4 |
| `observability/langfuse.py` | Langfuse client and trace helpers | 6 |
| `observability/tracing.py` | Spans across voice → plan → tool, with IDs attached | 6 |
| `observability/metrics.py` | Latency, success rate, retries counters | 6 |
| `observability/logging.py` | Structured logs with PII masking | 1 |
| `database/models/` | SQLAlchemy tables: users, tasks, task_steps, approvals… | 4 |
| `database/repositories/` | CRUD functions per table | 4 |
| `database/migrations/` | Alembic migrations | 4 |
| `database/connection.py` | Async engine and session | 4 |
| `workers/task_worker.py` | Runs/resumes long tasks off the request path | 4 |
| `workers/scheduled_worker.py` | Timed jobs: status polls, deadline reminders | 4 |
| `workers/notification_worker.py` | Sends follow-ups (UI push, mock SMS) | 4 |
| `security/authentication.py` | Token verify | 6 |
| `security/authorization.py` | User owns resource checks | 6 |
| `security/secret_manager.py` | Loads secrets; never exposes to LLM | 6 |
| `security/encryption.py` | Encrypts sensitive stored fields | 6 |
| `security/audit.py` | Append-only log of every action and approval | 1 |
| `tests/unit…evaluations/` | Unit, integration, agent, security tests; EN/TA eval sets | all |
| `backend/pyproject.toml` / `Dockerfile` | Dependencies / backend image | 1 |
| `frontend/` | React app: mic button, chat bubbles, form card, Mere Kaam | 5 |
| `infrastructure/docker-compose.yml` | Postgres, Redis, backend, LiveKit, frontend | 4 |
| `scripts/` | Seed data, run evals, dev helpers | any |
| `.env.example` / `README.md` | Required keys template / setup guide | 1 |

## 7. Build phases

We build the brain first with text in and text out, then give it eyes (search, browser), then memory, then voice. Each phase ends with a test that must pass before the next starts.

1. **Agent core (text, CLI).** LLM adapter, runtime, state, context, planner, executor, policies, registry, audit log. *Gate:* typed objective → plan DAG → mock tool runs only after typed "yes".
2. **Research + browser.** Tavily search, extractor, ranker, citations, Playwright tools, mock HTTP backends. *Gate:* "how do I complain about a TNEB bill" returns cited steps; agent fills a mock form in the browser.
3. **Tool discovery + MCP + files.** Planner picks tools by capability, not by name. *Gate:* an unseen request completes with no new code.
4. **Memory, DB, workers.** Postgres, Redis, LangGraph checkpointer, Mere Kaam, follow-ups. *Gate:* kill the server mid-task, restart, task resumes in a new conversation.
5. **Voice + frontend.** LiveKit, Wispr/Sarvam STT, Sarvam TTS, VAD, language switch, mic UI, form card. *Gate:* all 3 demo scenarios by voice in English and Tamil.
6. **Observability + security.** Langfuse traces, auth, encryption, injection tests. *Gate:* full trace per request; no PII in traces; injection test page fails to steer the agent.

**Next step:** send the LLM provider and model name; Phase 1 starts with `config.py`, the LLM adapter and `agent/runtime.py`.
