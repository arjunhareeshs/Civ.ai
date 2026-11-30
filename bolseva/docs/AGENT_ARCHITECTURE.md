# BolSeva — Agent Architecture (LangGraph)

Covers: graph state, nodes, loop control, Tamil input/output, stuck users, screenshots, long tasks, edge cases. Builds on `AGENT_PLAN.md`.

## 1. Principles

1. **One task = one LangGraph thread** (`thread_id = task_id`). The graph is event-driven: every event (user speech, timer, browser change, approval) is one `ainvoke` on that thread. When the agent needs the outside world it ends the invocation with a status; it never blocks.
2. **The LLM proposes, code decides.** Typed proposals only. Policy engine and state machine are deterministic.
3. **Reason in English, speak in the user's language.** Original text is always kept; the audit trail is English.
4. **Text first, vision last.** The LLM reads text page observations; screenshots are the exception.
5. **Stuck is a normal state, not an error.** It has its own detection and an escalation ladder.

## 2. Graph state (`agent/state.py`)

Small, serialisable, checkpointed every step. Big things (screenshots, full history) are stored outside and referenced by id.

| Field | Type | Purpose |
| --- | --- | --- |
| `task_id, user_id, conversation_id` | str | Identity |
| `status` | enum | running, waiting_user, waiting_external, scheduled, done, failed, needs_human |
| `stage` | enum | understand_request … completed (see §4) |
| `route` | list[Stage] | Short route (3–5 stages); `replanner` rewrites it |
| `goal_en`, `goal_original` | str | Canonical English goal + user's words |
| `facts` | dict[str, Fact] | `Fact{value or secret_ref, status: unknown/needed/asked/confirmed, source, turn}` |
| `current_question` | Question | `{id, slot, kind: yes_no/choice/number/free, text_en, attempts, rephrase_level}` |
| `event` | Event | The incoming event for this invocation |
| `lang` | LangState | `{user_pref: ta/en, detected, script, confidence, mixed: bool}` |
| `summary` | str | Rolling summary: decisions made, open questions |
| `recent_turns` | list (windowed 4–8) | Redacted, English + original |
| `observation` | BrowserObservation | Latest text observation (§7) |
| `proposal`, `decision` | Proposal, PolicyDecision | This step's proposal and the guard's verdict |
| `pending_approval` | Approval | `{action_hash, params_masked, expires_at}` |
| `pending_handoff` | Handoff | `{kind: otp/captcha/upload/payment/takeover, since}` |
| `progress` | Progress | `{steps_in_stage, no_progress_count, last_fact_turn, recent_proposal_hashes}` |
| `stuck` | StuckState | `{level 0–4, reason}` |
| `budgets` | Budgets | turns, llm_calls, browser_actions, vision_calls, cost, wall time |
| `outbox` | list[OutMessage] | Messages to speak/show this invocation; cleared at checkpoint |

Not in state: screenshots, raw transcripts, secrets (only `secret_ref` handles), audio.

## 3. Nodes

| Node | Type | Job |
| --- | --- | --- |
| `ingest` | code | Dedupe by `event_id`; redact Aadhaar/OTP/card numbers; detect language/script; write to event log |
| `route_event` | code | Branch by event kind: command, approval, timer, user speech, browser/resume |
| `handle_command` | code | "repeat", "back", "stop", "talk to a human"; no LLM |
| `understand` | LLM (small, temp 0) | Utterance + current question → `{text_en, intent, slot_updates, answer_kind, confusion, confidence}` |
| `update_facts` | code | Validate (digits, month, yes/no), apply corrections, invalidate dependent facts, require read-back for IDs |
| `load_context` | code | Build WorkingPacket (state + summary + recent turns + facts + observation + sources), capped at ~3k tokens |
| `decide` | LLM | One typed `Proposal` + `say_en` + `say_target` |
| `guard` | code | Policy engine + state machine: allow / needs_approval / deny / repair |
| `request_approval` | code | Create approval bound to hash of exact action and params; compose confirmation |
| `apply_approval` | code | Accept only a clear yes bound to a live, unexpired approval; re-run `guard` |
| `execute` | code | Dispatch to tool: research, browser action, mock API |
| `observe` | code (+vision) | Build text observation; decide whether a screenshot is needed (§8) |
| `verify` | code + small LLM | Compare observation to the step's expected outcome; success signals; advance, retry or replan |
| `progress_check` | code | Loop and stuck detection (§6) |
| `assist` | LLM/template | Run the next rung of the stuck-user ladder |
| `compose_reply` | LLM/template | Render outbox in the user's language (§5) |
| `checkpoint` | code | Save state, audit event, set next wake job, set status |
| `finalize` | code | Final verification, reference ID, follow-up jobs, close task |

## 4. Stages (state machine, `agent/state_machine.py`)

`understand_request → identify_type → check_eligibility_and_channel → collect_information → research_official_process → guided_browser_step → awaiting_user_input → awaiting_confirmation → verify_completion → completed | needs_human_visit`

Allowed transitions are a fixed table. Any back-edge (e.g. a correction returns to `collect_information`) is explicit. A proposal that would make an illegal transition is rejected by `guard`.

## 5. Language: Tamil in, Tamil out

**Input (user speaks Tamil, Tanglish or mixed):**
- STT returns Tamil script or romanised text. `ingest` stores `text_original` and `lang` (dominant language wins; code-mix is normal).
- `understand` receives the original text, the current question and its expected slot, and returns `text_en` (faithful translation) plus language-neutral slot values: `month=10`, `digits="4521883067"`, `yes_no=true`. One call does understanding and translation; there is no separate translation step.
- Numbers: the LLM extracts them, then a deterministic parser cross-checks (Tamil numerals ௧௨௩, Tamil number words, English words, digits). Mismatch → ask the user to repeat.
- Names and IDs are kept verbatim; they are never translated.

```json
// user: "என் ஆதார்ல மொபைல் நம்பர் மாத்தணும்"
{ "text_en": "I need to change the mobile number in my Aadhaar",
  "intent": "update_aadhaar_mobile", "slot_updates": {"requested_change": "mobile_number"},
  "confusion": false, "confidence": 0.93 }
```

**Output:**
- `decide` returns `say_en` (audited, checked by policy) and `say_target` in the reply language: colloquial spoken Tamil in Tamil script, under 15 words, one question, no jargon.
- **Critical messages use fixed templates, not free LLM text:** amounts, digit read-back, approval requests, OTP/handoff instructions, helpline. Templates exist per language; slots are filled from facts.
- Reply language = `lang.user_pref`. A command like "English-ல பேசு" or "speak Tamil" changes it. Mixed input → reply in the dominant language.
- Validators before speaking: Tamil-script ratio matches target, no sensitive numbers, length limit, no English-only jargon. Failure → regenerate once, then fall back to the template.

```
agent: "சரி. பழைய மொபைல் நம்பர் இப்போ உங்ககிட்ட இருக்கா?"   (Ok. Do you still have the old mobile number?)
```

Have a native Tamil speaker review all templates and the eval set before the demo.

## 6. Loop control

**Inner loop** (tool work): `decide → guard → execute → observe → verify → progress_check → decide …`

**The invocation yields (ends) when** the proposal is `AskUser`, `RequestApproval`, `Handoff`, `Wait` or `Complete`; or on a cap: 8 inner steps, 45 s wall time, or any budget exhausted. LangGraph `recursion_limit` is the final backstop.

| After | Condition | Next |
| --- | --- | --- |
| `guard` | allow | `execute` |
| `guard` | needs_approval | `request_approval` → `compose_reply` (yield) |
| `guard` | deny / repair | back to `decide` with the reason, max 2 times, then `assist` or `needs_human` |
| `verify` | success | next stage, or `finalize` |
| `verify` | fail | retry with another locator (max 2) → `replanner` → else `assist` |
| `progress_check` | stuck level ≥ 1 | `assist` (yield) |

**Stuck signals:** same question asked twice with no slot filled · answer is "don't know" / "தெரியல" · same proposal hash 3 times · no stage or fact change in 6 inner steps · browser action with no page change · a stage open too long.

**Stuck-user ladder** (never repeat the same wording; each rung changes the approach):
1. Rephrase in simpler words, add where to find it ("bill-ன் மேல பாருங்க").
2. Split into a yes/no or 2–3 choices.
3. Offer a different way: show the document to the camera (vision read, with consent), or let the agent proceed with what is known.
4. Offer a person: send the task link by SMS to a family member, show the helpline, or book a centre visit.
5. Park the task: save progress, status `waiting_user`, reminder job ("நாளை தொடரலாமா?"). Never fail silently.

## 7. Browser observation and control

Detail in `AGENT_PLAN.md` §4. Key points for the loop:
- `BrowserObservation` = URL, title, main heading, form fields (label, type, masked value), errors, buttons, tab/iframe count, `page_hash`.
- `page_hash` before and after an action tells `verify` whether anything changed.
- Handles: new tabs and popups (adopt or close), iframes (frame-aware locators), downloads (save, list as artifact), file uploads (handoff to the user), session expiry (detect login page → handoff), site down or maintenance text (wait and retry later via timer, tell the user).

## 8. Screenshots (many images, bounded context)

- Default is no screenshot. Take one only for: milestones (before submit, after confirmation), failures, `page_hash` changed unexpectedly, or a text observation that cannot explain the page.
- Capture with Playwright `mask=` over password, OTP and ID fields, so sensitive regions never reach disk or the model.
- Vision runs in a separate `observe` step with caps: 1–2 images per call, `vision_calls` budget per task. The result is saved as **text** in the action ledger.
- Old images are never re-sent. Later turns see only the text description and a file reference.
- Files live in task storage with retention rules; the state holds ids only.

## 9. Long tasks (100+ turns)

- WorkingPacket is rebuilt every turn; the cap holds regardless of length.
- Summary is regenerated by the worker when idle, from the event log and facts, not only from the previous summary, to avoid drift. It lists decisions, confirmed facts and open questions.
- Per-stage turn limits trigger the stuck ladder.
- Returning after hours or days: the agent opens with a short resume ("நேத்து மொபைல் நம்பர் மாத்த ஆரம்பிச்சோம். தொடரலாமா?") and offers to restart.
- Several tasks per user: a task list; a new request mid-task asks "இதை நிறுத்திட்டு புதுசு ஆரம்பிக்கவா?" and parks the old one.

## 10. Edge cases

| Case | Handling |
| --- | --- |
| STT confidence < 0.6 / noise | Ask to repeat; after 2 failures show tap buttons |
| Intent unclear | Offer 2 choices; never guess |
| Correction ("no, October") | Update only that field; invalidate dependents; confirm |
| Contradicting facts | Ask which is right; keep both until resolved |
| User changes goal | Confirm; park old task; start new |
| Unclear "yes" ("hmm ok") | Not an approval; ask again with an explicit yes/no |
| Approval goes stale | Expires after 10 min or if `page_hash` changed; re-ask |
| User speaks Aadhaar aloud | Redact at ingest; say "don't say it aloud"; ask for masked field entry |
| OTP / CAPTCHA / face auth / payment | Handoff via live view; agent never sees or repeats it; resume only after page change |
| Locator not found | Re-observe, alternate locator, then replan |
| Navigation timeout / site down | Retry with backoff; then timer-based retry and tell the user |
| Off-domain redirect | Blocked by route guard; go back; log |
| Prompt injection in page or search result | Wrapped as untrusted data; policy rejects proposals justified only by page text |
| Invalid LLM JSON | Repair prompt once → simpler prompt → fallback model → `needs_human` |
| LLM or provider outage | Fallback model; if none, tell the user and schedule a retry |
| Duplicate or concurrent events | `event_id` dedupe + one lease per task |
| Process crash | Lease expires; job requeued; resume from last checkpoint |
| Conflicting official sources | Prefer official domain and newest date; if unsure, say so and offer helpline |
| Anger or distress | Short empathy, offer a human immediately |
| Emergency mentioned | Say call 112, pause the task |
| Out of scope or refused | Explain simply; offer what can be done |
| Budget exceeded | Stop; summarise; ask whether to continue |

## 11. Files

`agent/state.py` · `agent/proposals.py` · `agent/state_machine.py` · `agent/graph.py` (builds the graph) · `agent/nodes/*.py` (one file per node) · `agent/templates/{ta,en}.py` · `agent/prompts/{understand,decide,assist,summarize}.md` · `llm/adapter.py` · `tests/agent/scenarios/`

## 12. Testing (scripted scenarios)

Run the whole graph with a fake LLM and fake browser. Required scenarios: confused user (3 "don't know" in a row), silent user, contradicting user, Tamil code-mix with number words, user says Aadhaar aloud, OTP handoff, stale approval, locator failure, off-domain redirect, injected page text, crash mid-task, 100-turn replay with a packet-size assertion.
