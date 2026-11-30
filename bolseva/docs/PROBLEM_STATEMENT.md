# BolSeva — Problem Statement

## The problem

Millions of Indians face everyday tasks they don't know how to do: applying for a pension, paying an electricity bill, booking a doctor's appointment, filing a complaint about a failed UPI payment, updating a mobile number on Aadhaar, or claiming crop insurance. Nobody teaches these processes. Information is scattered across websites, apps and offices, mostly in English or formal Hindi, and every task has its own confusing steps.

## Who has it, where and how often

Rural citizens, elderly parents, daily-wage workers, small shopkeepers and first-time smartphone users in villages and small towns face this every week, whether it's a bill, a scheme, a hospital visit or a bank issue. Today they depend on a child, neighbour or paid agent, travel to an office, lose a day's wages, get overcharged, or give up. Their children in cities get constant calls asking "ye kaise karte hain?"

## The voice-first product

BolSeva is an autonomous voice AI agent that works like a patient helper who knows how everything works. Users simply talk in Hindi, Tamil, Bhojpuri, Marathi or any Indian language, through an app with one mic button or a simple phone call.

The user says: "Bijli ka bill zyada aaya hai, kya karun?"

- The agent understands the intent, asks follow-up questions and explains the options in simple spoken words.
- It acts on the user's behalf. It fills and submits forms, pays bills, books appointments and raises complaints, confirming each important step by voice.
- It reports back: "Aapki shikayat darj ho gayi, number hai 4521."
- It follows up on its own: "Kal bill ki last date hai."

## Why voice AI comes first

The core problem isn't a bad screen. People don't know what to ask for or which steps to follow, and menus and forms assume you already know the process. Only voice AI solves this:

- **It understands natural speech.** People describe messy situations in mixed languages and dialects, like "bill zyada aaya, meter wala aaya hi nahi." Voice AI understands the intent. No menu or keyword search can.
- **It talks back.** Like a helpful clerk, it asks "Kaunsa mahina? Consumer number bataiye" and explains things in simple words.
- **It acts, not just informs.** It completes the task, confirms each step by voice, and follows up later.
- **It works for everyone.** For users who can't read well or type in their script, voice is the only interface that works, even on basic phones without internet.

Without voice AI, BolSeva is just another app people can't use. With it, every Indian gets an assistant who listens, understands and gets things done in their own language.

---

## Original build prompt (hackathon submission)

Build a voice-first web app called BolSeva: an autonomous voice AI agent that helps Indians complete everyday tasks by talking. The prototype supports three tasks with mock backends: (1) electricity bill complaint and payment, (2) old-age pension application, (3) government clinic appointment booking. Mobile-first, runs in the phone browser.

**Your users and their languages:** Rural citizens, elderly people (60+), daily-wage workers, small shopkeepers and first-time smartphone users in villages and small towns. Many have low literacy and cannot type in their script. Support Hindi, English, Tamil, Marathi, Bengali, Bhojpuri and code-mixed speech like "mera bill zyada aaya, complaint karni hai." Expect regional accents and older voices. Auto-detect the language from the first sentence and reply in it. Users can switch anytime: "Tamil mein bolo."

**The voice flow, step by step:**

1. **Start.** One large mic button (at least 40% of the screen) with the text "Boliye, main madad karunga." On first open, the app greets the user by voice: "Namaste! Main BolSeva hoon. Aapko kis kaam mein madad chahiye?" Tap to listen. Tapping again or a 2-second silence stops it.
2. **User describes the problem.** "Bijli ka bill bahut zyada aaya hai, kya karun?" Send the transcript to an LLM that returns JSON: {intent, language, entities, confidence}. Intents: bill_complaint, bill_payment, pension_apply, clinic_booking, status_check.
3. **Agent explains the options.** "Samajh gaya, aapka bill zyada aaya hai. Main shikayat darj kar sakta hoon, ya bill bhar sakta hoon. Kya karna hai?"
4. **Slot filling, one question at a time.** Each task has a JSON schema of required fields. For a bill complaint: consumer number (10 digits), month and reason. "Apna consumer number boliye. Bill ke upar likha hota hai." Validate each answer instantly and read digits back in groups: "Aapne bola 4 5 2 1, 8 8 3 0, 6 7. Sahi hai?"
5. **Corrections.** "Nahi, mahina October tha." The agent updates only that field and confirms it.
6. **Confirmation before acting.** The agent reads back a summary: "Kya main shikayat darj kar doon?" It acts only after a clear yes ("haan", "theek hai", "kar do"). For payments it states the amount: "₹1,240 bharna hai, pakka?"
7. **Action.** Call the mock API, which returns a reference ID.
8. **Report back.** "Aapki shikayat darj ho gayi. Number hai 4521. SMS par bhi bhej diya hai."
9. **Follow-up.** Save the task in "Mere Kaam" and show a mock notification the next day: "Aapki shikayat par kaam shuru ho gaya hai." Users can ask: "Meri shikayat ka kya hua?"

**What the product says or shows back:**

- Every reply is spoken with text-to-speech in the user's language, in short sentences (under 15 words), with no jargon, at 0.9× speed.
- Chat bubbles with a live transcript, large text (at least 18px), and an icon for each task.
- A form card fills in live so family members can verify it.
- Voice commands: "dobara bolo" (repeat), "peeche jao" (back), "ruko" (stop), "kisi insaan se baat karao" (shows a helpline number).
- Show only the last 4 digits of Aadhaar and account numbers.

**Noise, accents, mixed languages and misheard input:**

- Background noise: if confidence is below 0.6, say "Thoda shor hai. Phone paas laakar dobara boliye." After 2 failures, show large tap buttons as a fallback.
- Accents and dialects: if the intent is unclear, never guess. Ask with choices: "Bill ki shikayat karni hai, ya bill bharna hai?"
- Mixed languages: accept code-mixed sentences. Extract entities in any language, so "October" or "aktubar" both become month 10. Reply in the dominant language.
- Misheard numbers and names: always repeat them back for confirmation. Accept number words in any language ("chaar", "naalu", "four"). On validation failure: "Ek number kam lag raha hai, dobara boliye."
- Silence: after 6 seconds, say "Main sun raha hoon, aaram se boliye." After 20 seconds, save progress.
- Interruptions: if the user speaks during a reply, stop the text-to-speech and listen.

**Tech and structure:**

React + Tailwind frontend, Node backend. Speech-to-text: Wispr Flow Voice API as the primary STT, streaming over WebSocket for live partial transcripts. Pass the expected field ("consumer number", "month") as context. On failure or low confidence, fall back to the Web Speech API. An LLM for intent, entities and replies, and an Indic TTS voice for speech. Folders: /components, /agent (intentDetector, slotFiller, responder), /voice (wisprStream, fallbackSTT, tts), /tasks (JSON schemas), /api (mock endpoints).

---

## Direction taken for this build

- BolSeva is a **dynamic, general-purpose autonomous agent**, not limited to the three example tasks above. Those are demo scenarios only.
- First languages: **English and Tamil**.
- Backend moved to **Python** (FastAPI + LangGraph); frontend stays React.
- Needs long-horizon tasks, strong web search, a browser engine and a solid harness. See `PRD.md`.
