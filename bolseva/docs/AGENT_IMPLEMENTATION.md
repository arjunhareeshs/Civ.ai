# BolSeva — Agent Implementation (v2, as built)

Nov 29, 2026. One general agent for any government scheme or service. Its loop is research (official sources) → cited procedure → guided browser steps → verified result. It has session memory and artifact storage, and a live mode where the user watches the browser and takes over when needed. Plan: `AGENT_V2_PLAN.md`.

## 1. Principles (enforced in code)

| # | Principle | Where |
| --- | --- | --- |
| 1 | **No scenario code.** Services are learned at runtime from research. Language words, UI signals and domains are YAML data. There is no catalogue of ID formats. Example sites exist only as test fixtures. | `app/knowledge/*.yaml`; a test greps `app/` for scenario strings |
| 2 | **One event = one graph run**, which always ends at compose → checkpoint. | `agent/graph.py` |
| 3 | **The LLM proposes, code decides.** It fills a flat `DecisionOut`; code converts it to typed proposals and the policy engine rules on them. | `proposals.py`, `policies/engine.py` |
| 4 | **One typed browser call per step**, with expected state. No model-written JavaScript: `run_script` takes an id from a reviewed registry. | `tools/browser/schemas.py`, `scripts.py` |
| 5 | **Facts come from official sources, with citations.** A procedure is "verified" only if every step cites an official source. Only verified procedures are cached. | `tools/web_search/citation_manager.py`, `nodes/acting.digest` |
| 6 | **No irreversible step without a clear yes**, bound to the exact call and page, with a masked screenshot for review. Non-government domains need a separate yes. | `engine._browser`, `nodes/reasoning.request_approval` |
| 7 | **Secrets never reach the LLM, logs, transcript or artifacts.** Privacy is decided by context and shape, not by known ID formats: what was asked (the procedure's `sensitive` flag, an OTP/login step), identifier shape (9+ digits, mixed letter+digit tokens, number words) and credential cues. Identifiers are vaulted (the LLM sees `[ID ******1234]`); credentials are dropped. Known secrets are scrubbed exactly from page text and tool output. Read-backs are spoken in full but stored masked. | `memory/privacy.py`, `memory/vault.py`, `nodes/intake`, `AgentDeps.scrub_result` |
| 8 | **OTP, captcha, payment, login and biometric steps go to the user**, with a control lock so agent and user never act at once. | `engine.HANDOFF_FLAGS`, `tools/browser/live.py`, `session.py` |
| 9 | **Every external action happens exactly once** (idempotency ledger). An interrupted submit is never retried blindly. | `executor/dispatcher.py` |
| 10 | **Everything is bounded:** LLM and Gemini quotas, monthly Tavily credits, per-task budgets, step and time caps, and the packet token cap. | `llm/rate_limiter.py`, `web_search/credits.py`, `policies/engine.py`, `executor/scheduler.py` |
| 11 | **It keeps working when parts fail:** parser fallback for understanding, sources-only when digest fails, retry jobs, the stuck ladder. | `nodes/*` |

## 2. Architecture

```mermaid
flowchart LR
    subgraph Clients
        UI[Live page / app<br/>chat · canvas · approve · take control]
        V[Voice layer - later]
    end
    UI <-- REST + WS events --> API[FastAPI<br/>api/server.py]
    UI <-- WS JPEG frames / input --> LIVE[LiveHub<br/>CDP screencast + control lock]
    API --> SR[SessionRuntime<br/>start · say · switch · approve · control · end]
    SR --> RT[AgentRuntime<br/>task lease, one graph run per event]
    W[TaskWorker<br/>timers · follow-ups · crash resume] --> RT
    RT --> G[[LangGraph agent loop]]
    G --> MEM[(Memory hub<br/>tasks · events · sessions · messages<br/>artifacts · user memory · knowledge · vault)]
    G --> SEARCH[SearchService<br/>planner · Tavily · ranker · extract · citations · credits]
    G --> BR[BrowserService<br/>Playwright: one context per task]
    LIVE --- BR
    G --> BUS{{EventBus}} --> API
```

### The agent loop (one graph run)

```mermaid
flowchart TD
    E[event] --> ingest[ingest<br/>dedupe · privacy guard/vault · language · transcript]
    ingest -->|command| cmd[handle_command]
    ingest -->|speech| und[understand LLM] --> uf[update_facts<br/>read-back · secret binding · consent]
    ingest -->|approval| ap[apply_approval]
    ingest -->|timer/handoff/silence| misc[handle_timer · resume_handoff · handle_silence]
    uf --> pc
    ap -->|yes| guard
    subgraph Inner loop - caps 12 steps / 60 s
        lc[load_context<br/>packet ≤ 3.5k tokens: task · procedure · profile · other tasks · page] --> dec[decide LLM]
        dec --> guard{guard: policy + stage table}
        guard -->|allow| ex[execute]
        ex -->|research| dg[digest LLM → cited Procedure → verify → cache + artifacts]
        ex -->|browser| vf
        dg --> vf[verify<br/>expected state · page change · errors · network · reference id]
        vf --> ss[save_step] --> pc[progress_check] --> lc
        guard -->|deny ≤2| lc
    end
    guard -->|needs_approval| ra[request_approval<br/>action or domain + screenshot]
    guard --> ask & rem[remember → consent] & resp[respond] & sw[switch_task] & wt[wait] & fin[finalize<br/>receipt + follow-up]
    guard -->|handoff| ho[handoff → user control]
    vf -->|OTP/captcha page| ho
    pc -->|stuck| as[assist ladder]
    ra & ask & rem & resp & sw & wt & fin & ho & as & cmd & misc --> cmp[compose<br/>EN/TA templates · validated LLM text] --> cp[checkpoint] --> X((end))
```

## 3. Memory layer

| Scope | Store | Holds | Into the packet? |
| --- | --- | --- | --- |
| Task state | `tasks` | goal, stage, facts, procedure, approvals, observation | Always |
| Event log and audit | `task_events` | redacted events; guard, action, approval and handoff records | No (audit) |
| Conversation | `messages` | full redacted transcript per session and task | Last 8 turns + notes |
| Sessions | `sessions` | sittings, active task, end summary; facts confirmed by other tasks in the same session are offered back instead of re-asked (secrets by handle) | SESSION_FACTS + previous summary |
| User memory | `user_memories` | consented facts (language, district); secrets refused | USER_PROFILE |
| Tasks (Mere Kaam) | over `tasks` | status lines, lookup by reference or goal | OTHER_TASKS |
| Knowledge | `knowledge` | verified procedures per service and region, 14-day TTL | PROCEDURE (on cache hit) |
| Artifacts | `artifacts` + files | screenshots (masked), research pages, procedure JSON, receipts; Fernet-encrypted, sha256-checked, with expiry | By id only |
| Secrets | `secrets` (vault) | any identifier the user gave; purged at session end once its task is done and no open task uses it | Masked handle only |

## 4. Tools

**Browser** (`tools/browser/`):

| Module | Role |
| --- | --- |
| `schemas` | typed calls: navigate, read, write, touch, press, wait_for_state, screenshot, run_script, scroll, back |
| `locators` | role, label, text, placeholder or test_id; frame-aware |
| `scripts` | 8 reviewed read-only scripts |
| `observer` | text observation, flags, masking |
| `waits` | real signals, no sleeps |
| `network` | failed requests, HTTP errors, page errors |
| `lazy_load` | bounded scroll until the page stops growing |
| `screenshots` | masked capture |
| `session_manager` | one Chromium; a context per task; `fast_read` and `interactive` profiles; route guard; control lock |
| `service` | observe → act → wait → observe |
| `live` | CDP screencast + input |
| `fake` | SiteSpec-driven fake |

**Search** (`tools/web_search/`):

| Module | Role |
| --- | --- |
| `query_planner` | 1–3 queries; official domains for official purposes |
| `tavily_provider` | search + extract, error mapping |
| `ranker` | authority, relevance, locality, freshness, diversity |
| `service` | cache, parallel queries, extract top official pages |
| `citation_manager` | build + verify citations |
| `credits` | monthly cap |
| `fake` | fixture corpus |

## 5. Running

```
cd backend
uv run pytest -q                                   # 139 tests, no network, no LLM
uv run uvicorn app.main:app --port 8000            # open http://127.0.0.1:8000 (live page)
BROWSER_HEADLESS=false BROWSER_SLOW_MO_MS=250 ...  # also show a real Chromium window
uv run python -m app.agent.cli --live              # terminal chat with a visible browser
uv run python -m app.agent.cli --live --site app/tests/fixtures/services/<x>.json   # needs SiteSpec-only JSON
```

`.env` needs `GEMINI_API_KEY` and `TAVILY_API_KEY`. `TAVILY_MONTHLY_CREDITS` (900) and the LLM daily caps protect the free tiers.

## 6. Not built yet

- **Voice:** STT/TTS (Phase 5 of the PRD). Replies and events are ready for it.
- **Phase 6 security:** authentication and per-user authorization on the API. Until then, bind to 127.0.0.1 only.
- **Not wired yet:** a vision step for screenshots, file uploads (handed off today), MCP tools, the React frontend (`api/static/live.html` is a minimal stand-in).
- **Browser state across restarts:** a real Chromium context does not survive a process restart. The task resumes, but the page reopens from `official_url`.
- **Live tests not yet run:** Gemini and Tavily have not been called end to end by the agent. The first live run should be watched, and real government sites will expose locator and flow gaps.
- **Language review:** a native Tamil speaker should review `templates/ta.py` and `knowledge/lexicon/ta.yaml`.
