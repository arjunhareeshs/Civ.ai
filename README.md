# BolSeva

**A voice helper that does government paperwork with you, in Tamil and English.**

You say what you need, for example "I want to apply for old age pension" or "my electricity bill is too high". BolSeva then:
1. finds the official process,
2. asks only what the form needs,
3. fills the official website in a browser you can watch live, and
4. asks for your OK before it submits anything.

OTPs and passwords stay with you: you type them on the page yourself.

**Pitch deck:** [bolseva/docs/BolSeva_Pitch_Deck.pdf](bolseva/docs/BolSeva_Pitch_Deck.pdf). **Project document:** [bolseva/docs/BolSeva_Project_Document.pdf](bolseva/docs/BolSeva_Project_Document.pdf)

## Run it (one command)

```bash
docker compose up --build
```

Open **http://localhost:3000**.

- **Without a `.env` file:** the app starts. A notice at the top shows which feature needs which key.
- **To enable everything:** copy `.env.example` to `.env`, fill in the keys below, and run the command again.

| Key | Enables | Free tier |
|---|---|---|
| `GEMINI_API_KEY` | the agent's reasoning (chat and voice turns) | https://aistudio.google.com/app/apikey |
| `SARVAM_API_KEY` | voice (Tamil / English speech-to-text and text-to-speech), plus a backup AI model | https://dashboard.sarvam.ai |
| `TAVILY_API_KEY` | live research of official government sources | https://app.tavily.com |
| `DATABASE_URL` (optional) | Supabase / Postgres; empty = local SQLite | |

| Service | Port | What it is |
|---|---|---|
| frontend | **3000** | the web app (nginx also forwards `/api` and `/ws` to the backend) |
| backend | 127.0.0.1:8000 | FastAPI agent API, `GET /api/health` |
| livekit-server | 7880, 7881, 50000-50100/udp | real-time voice (WebRTC) |
| voice-agent | | LiveKit Agents worker: Silero voice activity detection, Sarvam STT/TTS |

## How it works

```
browser ── voice (WebRTC) ──> LiveKit ──> voice agent (Silero VAD, Sarvam STT/TTS)
   │                                            │ every turn
   └── text, uploads, live browser view ──> backend: LangGraph agent
                                                ├─ LLM (Gemini, Sarvam backup)
                                                ├─ research (Tavily, official .gov.in sources)
                                                ├─ browser (Playwright, streamed live to the app)
                                                ├─ policy engine (approvals, privacy guard, OTP handoff)
                                                └─ storage (SQLite / Supabase; encrypted user files)
```

The code is in [`bolseva/`](bolseva/):

| Folder | Contents |
|---|---|
| `backend/` | the agent, API, memory, browser tools; tests in `backend/app/tests` |
| `voice/` | the real-time voice agent |
| `frontend/` | the React web app |
| `docs/` | design notes |

More detail: [bolseva/README.md](bolseva/README.md).

## Tests

```bash
cd bolseva/backend && uv run pytest -q     # about 160 tests, offline, no keys needed
cd bolseva/voice && python -m pytest -q    # voice agent tests (live ones skip without keys)
```
