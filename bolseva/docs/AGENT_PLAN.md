# BolSeva — Agent Core Plan

Scope: harness, memory, scheduling, Playwright browser, live view. Voice comes later (Phase 5 in `PRD.md`).

## 0. Decisions (these change the PRD)

1. **Plan one step at a time, not a full DAG upfront.** Official procedures change with the user's answers. `task_decomposer` produces only a short route (3–5 stages); `replanner` rewrites it when facts change.
2. **The LLM proposes, code decides.** The LLM outputs typed proposals only. A policy engine and a state machine allow, block or hold them for approval.
3. **Memory is built first, browser second.** The browser is a separate durable resource, not part of the LLM context.
4. **Dev storage:** SQLite behind a repository interface, Postgres later with no agent changes. No Docker/Redis needed to start.
5. **Scheduler:** a jobs table in the database plus an asyncio worker. Move to ARQ/Redis only if needed.

## 1. Agent architecture

One turn, for any event (user said something, a timer fired, a page changed):

```
event → 1 lease the task (lock)
      → 2 build WorkingPacket from memory
      → 3 LLM returns one typed Proposal
      → 4 policy engine: allow / needs_approval / deny
      → 5 state machine: is this transition valid?
      → 6 executor runs the tool (ask, search, browser)
      → 7 result → redact → update facts
      → 8 checkpoint + audit event
      → 9 emit events (UI, speech) + set next wake or wait
```

**Proposal types** (Pydantic discriminated union): `AskUser`, `Research`, `BrowserAction`, `RequestApproval`, `UpdateFacts`, `Wait`, `Handoff`, `Complete`. There is no `Submit`, `Pay`, `SendOTP` or `RunJS` proposal; those only happen through an approved `BrowserAction`.

**Stages:** understand_request → identify_type → check_eligibility_and_channel → collect_information → research_official_process → guided_browser_step → awaiting_user_input (OTP, captcha, face auth) → awaiting_confirmation → verify_completion → completed | needs_human_visit.

**Policy engine hard rules:** allowed domains only; no CAPTCHA/OTP/payment/face-auth bypass; submit and pay need an explicit approval record; no secrets in prompts or logs; step and cost budget per task.

## 2. Memory (build first)

| Layer | Holds | Store | In prompt? |
| --- | --- | --- | --- |
| Task state | goal, stage, facts, current question, next safe action, pending approval | `tasks`, `task_facts` | Always |
| Event log | every user turn, tool result, approval, checkpoint (append-only) | `task_events` | Last 4–8 turns |
| Rolling summary | compact summary of older turns | `task_summaries` | Always |
| User profile | language, "one step at a time", large text; only with consent | `user_memories` | Short |
| Evidence | official source URLs, redacted screenshots, request ID | `artifacts` + files | By reference |
| Secrets | Aadhaar number, OTP-adjacent data | vault, encrypted | **Never** |

**Truth model:** the event log is the source of truth; task state is a projection of it, so a crash can be replayed. LangGraph's checkpointer stores only where the graph paused.

**WorkingPacket** (rebuilt every turn, capped at about 3k tokens): task state + rolling summary + last 4–8 turns + relevant facts + current browser observation + sources for the current step. The full history is never sent.

**Safety in memory:**
- `redaction.py` runs on every input before storage or prompting: 12-digit Aadhaar, OTP-like codes, card/account numbers, passwords.
- `vault.py` keeps sensitive values encrypted; the LLM sees only a handle (`secret://task_123/aadhaar`) and a masked display (`********1234`). The browser tool resolves the handle at fill time.
- Compaction runs in the worker when idle, never while the user waits for a reply.

## 3. Scheduling and continuous execution

**Task status:** `running` · `waiting_user` · `waiting_external` · `scheduled` · `done` · `failed` · `needs_human`.

**Wake reasons:** `user_message` · `timer` · `external_status` · `resume_after_crash`.

**`scheduled_jobs` table:** `id, task_id, run_at, reason, payload, status, attempts, lease_until`.

**Worker loop** (`workers/task_worker.py`): poll for due jobs → claim with a lease → call `runtime.run_turn(task_id, event)` → write the result and next job. If the worker dies, an expired lease puts the job back in the queue; the task resumes from its last checkpoint.

**Rules:**
- One turn per task at a time (task lease), so a user message and a timer never run together.
- Every external action carries an idempotency key; a retry never double-submits.
- Silence timers: 6 s → gentle prompt; 20 s → task becomes `waiting_user` with a reminder job.
- Follow-ups ("Kal bill ki last date hai") are `timer` jobs created by the agent.
- Retry with backoff per error type; after the budget is spent, set `needs_human`.

## 4. Browser control (Playwright)

**BrowserManager** keeps one isolated context per task, with:

```
allowed domains · current URL/title · storage state (encrypted)
latest page observation · milestone screenshots · action ledger
```

**Actions the agent may use** (typed, no free JavaScript): `goto`, `click(role, name)`, `fill(label, value | secret_handle)`, `select`, `press`, `wait_for(text)`, `read_page`. Locators are `get_by_role`, `get_by_label`, visible text; never coordinates.

**Observation** (`observe.py`) is text, not screenshots: URL, title, main heading, form labels with current values (secrets masked), visible errors, available buttons. This is what the LLM sees.

**Guards** (`guards.py`):
- Route interception blocks any request outside the allowed domains and private/internal IPs.
- Page text is data; it is wrapped and never treated as instructions.
- Stop and hand off on CAPTCHA, OTP, face auth or payment pages.
- Success check after the final step: reference ID, confirmation text or tracking state.
- Screenshots only at milestones or failures, with sensitive regions redacted.
- Saved storage state is never committed to git or exposed.

**For the demo:** a local mock "TNEB-style" site in `tools/http/` so the full flow is testable without touching real government sites.

## 5. Live mode

The user watches the agent work and can take over, for example to enter an OTP.

- **Dev:** headed Chromium, so you see it on your screen.
- **App:** stream the page through a CDP screencast (`Page.startScreencast`, JPEG frames) over a WebSocket to a canvas in the frontend. Mouse and key events from the canvas go back through the same socket.
- **Control lock:** `agent` or `user` holds control, never both. The agent hands over when it hits an OTP or CAPTCHA step ("Please enter the OTP yourself"), and resumes only after the user hands back.
- **Live form card:** field values (masked) from the observation, pushed on the events socket so family members can verify.

## 6. Build stages

| Stage | Build | Gate (must pass before the next) |
| --- | --- | --- |
| A. Contracts | `config.py`, `.env.example`, `pyproject.toml`, LLM adapter interface, `agent/state.py`, proposal models, event models | Models validate; fake LLM returns a valid proposal |
| B. Memory | repositories + DB models, event log, `redaction.py`, `vault.py`, `working_packet.py`, summarizer | Redaction catches test Aadhaar/OTP; packet stays under the token cap on a 100-turn replay |
| C. Harness | `runtime.py`, `state_machine.py`, policy engine, registry, dispatcher, checkpoints, audit, CLI chat | A CLI task runs end to end; a submit is blocked without approval |
| D. Scheduler | jobs table, task worker, leases, timers | Kill the process mid-task; restart; the task resumes without repeating a step |
| E. Browser | BrowserManager, actions, observe, guards, ledger, mock site | Agent completes the mock complaint form; an off-domain request is blocked; OTP page triggers handoff |
| F. Live view | CDP screencast, input forwarding, control lock | You watch the run in the browser and take over for the OTP step |

Then Phase 2 continues with search (Tavily) and Phase 5 adds voice, as in the PRD.

## 7. Files added to the structure

`agent/state_machine.py` · `agent/proposals.py` · `memory/redaction.py` · `memory/vault.py` · `memory/working_packet.py` · `tools/browser/{manager,actions,observe,guards,live}.py` · `llm/adapter.py`

## 8. Packages (run from `backend/`)

```
uv add fastapi "uvicorn[standard]" pydantic pydantic-settings sqlalchemy aiosqlite httpx cryptography langgraph litellm playwright tavily-python
uv run playwright install chromium
```

Add the provider's SDK once the LLM is chosen.

## 9. Needed from you

1. LLM provider and model for the adapter.
2. OK on decisions 1, 4 and 5 above (incremental planning, SQLite first, DB-backed scheduler).
