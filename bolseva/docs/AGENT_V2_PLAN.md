# BolSeva Agent v2: general agent, real tools, memory, live mode

Goal: one agent that works for any government scheme or service, with no per-scenario code. Each task follows research (Tavily, official sources), then a cited procedure, then guided browser steps, then verification. Everything is remembered per session, and the user can watch the browser live and take over.

## Rules for this version

1. **No scenario code anywhere in `app/`.** Service knowledge comes from research at runtime. Language and PII rules come from data files in `app/knowledge/`. Example sites live only in test fixtures.
2. **One typed tool call per step.** The LLM proposes, policy decides, Playwright performs one action, a real success signal is awaited, and the page is observed again.
3. **No model-written JavaScript.** Only reviewed scripts from a registry (`script_id`).
4. **No OTP, CAPTCHA, biometric or payment automation.** These are handoffs to the user in live mode.

## Phases

| Phase | Build | Gate (offline tests) |
| --- | --- | --- |
| 1. Rules as data | `app/knowledge/*.yaml`: EN/TA lexicons, UI signals, official-domain policy. Parsers, risk, observation flags and verification read them. Privacy is context-driven (`memory/privacy.py`), with no ID catalogue. Remove the TNEB defaults; move example sites into test fixtures as JSON service specs | Any long or mixed identifier is vaulted and credentials are dropped, by context and shape; no scenario or ID names in `app/` (grep test) |
| 2. Memory layer | Sessions, conversation messages, artifact store (encrypted files with sha256 and expiry), consented user memory, task memory (Mere Kaam), knowledge cache (procedures), and retrieval into the packet | A session's messages and artifacts are listed and read back; a procedure is reused across tasks; packet includes procedure, profile and other open tasks |
| 3. Tools | Browser toolkit v2 (schemas, locators, scripts registry, waits, network log, lazy load, masked screenshots, session manager with profiles and control lock, service) and search (Tavily provider, query planner, ranker, extract, citations, cache, monthly credit guard) | Typed calls validated; Tavily mocked over HTTP; ranking puts .gov.in first; credit guard stops at the cap |
| 4. Agent loop + session runtime | research → digest (cited procedure) → guided steps with expected-state checks; domain approval for non-official sites; goal switching (park and start a new task); status checks across tasks; follow-ups done by the agent itself; progress event bus | Three different fixture services complete with the same generic fake planner and no per-service code |
| 5. Live mode | Headed browser option, CDP screencast to WebSocket, input forwarding under a control lock, FastAPI app with REST and WS, minimal live page | Frames arrive from real Chromium; user input is rejected while the agent holds control; handing control back resumes the task |
| 6. Docs + full test run | Update `AGENT_IMPLEMENTATION.md` | All tests pass with no network and no LLM calls |
