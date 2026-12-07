"""Phase 2: memory layer. Sessions, conversation, artifacts, user memory, tasks, knowledge, packet."""

from __future__ import annotations

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from app.agent.state import (Citation, Fact, InfoItem, Procedure, ProcedureStep, Source, Status,
                             TaskState, Turn)
from app.tests.db import open_test_store
from app.memory_store import MemoryHub
from app.memory_store import gather
from app.memory_store import UNTRUSTED_CLOSE, build_packet


@pytest_asyncio.fixture
async def hub(tmp_path):
    now = [1_800_000_000.0]
    store = await open_test_store(tmp_path, lambda: now[0], "m.sqlite")
    h = MemoryHub.build(store, Fernet.generate_key(), tmp_path / "art")
    h._now = now
    h._store = store
    yield h
    await store.close()


async def test_sessions_and_conversation(hub):
    s = await hub.sessions.start("u1", "app", "ta")
    assert s.open and s.lang == "ta"
    from app.privacy import protect
    safe = protect("my number is 1234 5678 9012").text  # ingest protects before anything is stored
    await hub.conversation.add(role="user", text_en=safe, text_original=None,
                               lang="en", session_id=s.session_id, task_id="t1")
    await hub.conversation.add(role="agent", text_en="ok", text_original="சரி", lang="ta",
                               session_id=s.session_id, task_id="t1")
    msgs = await hub.conversation.for_session(s.session_id)
    assert [m["role"] for m in msgs] == ["user", "agent"]
    assert "123456789012" not in str(msgs) and "1234 5678 9012" not in str(msgs)  # redacted on write
    await hub.sessions.set_active(s.session_id, "t1")
    await hub.sessions.end(s.session_id, await hub.conversation.summarize_session(s.session_id))
    ended = await hub.sessions.get(s.session_id)
    assert not ended.open and ended.active_task_id == "t1" and "[ID ********9012]" in ended.summary
    s2 = await hub.sessions.start("u1")
    assert (await hub.sessions.previous("u1", exclude=s2.session_id)).session_id == s.session_id


async def test_artifacts_encrypted_integrity_and_expiry(hub, tmp_path):
    ref = await hub.artifacts.put(user_id="u1", session_id="s1", task_id="t1", kind="screenshot",
                                  data=b"\x89PNGsecret-pixels", mime="image/png", title="before submit")
    on_disk = next((tmp_path / "art").rglob(ref.artifact_id)).read_bytes()
    assert b"secret-pixels" not in on_disk  # encrypted at rest
    row, data = await hub.artifacts.get(ref.artifact_id)
    assert data == b"\x89PNGsecret-pixels" and row["kind"] == "screenshot"
    txt = await hub.artifacts.put(user_id="u1", session_id="s1", task_id="t1", kind="research_page",
                                  data="official page text", mime="text/plain", title="page for 234567890124",
                                  ttl_days=1)
    assert await hub.artifacts.get_text(txt.artifact_id) == "official page text"
    assert "234567890124" not in str(await hub.artifacts.list(task_id="t1"))  # titles are protected
    assert {a["kind"] for a in await hub.artifacts.list(session_id="s1")} == {"screenshot", "research_page"}
    next((tmp_path / "art").rglob(ref.artifact_id)).write_bytes(Fernet.generate_key())  # tamper
    with pytest.raises(Exception):
        await hub.artifacts.get(ref.artifact_id)
    hub._now[0] += 2 * 86400
    assert await hub.artifacts.purge_expired() == 1


async def test_session_folder_moves_to_completed_with_transcript_and_manifest(hub, tmp_path):
    import json

    root = tmp_path / "art"
    s = await hub.sessions.start("u1", "voice", "en")
    assert s.status == "active" and s.artifacts_dir == f"u1/sessions/active/{s.session_id}"
    await hub.conversation.add(role="user", text_en="old age pension", text_original=None, lang="en",
                               session_id=s.session_id, task_id="t1", meta={"stt_confidence": 0.91})
    shot = await hub.artifacts.put(user_id="u1", session_id=s.session_id, task_id="t1", kind="screenshot",
                                   data=b"png", mime="image/png", title="form")
    note = await hub.artifacts.put(user_id="u1", session_id=s.session_id, kind="note", data="x",
                                   mime="text/plain", title="session note")
    assert (root / "u1" / "sessions" / "active" / s.session_id / "t1" / shot.artifact_id).exists()
    assert (root / "u1" / "sessions" / "active" / s.session_id / "_session" / note.artifact_id).exists()
    assert (await hub.conversation.for_session(s.session_id))[0]["meta"] == {"stt_confidence": 0.91}

    await hub.sessions.end(s.session_id, "pension")
    folder = await hub.artifacts.complete_session(
        s.session_id, transcript=await hub.conversation.for_session(s.session_id))
    assert folder.startswith("u1/sessions/completed/") and folder.endswith(s.session_id)
    assert not (root / "u1" / "sessions" / "active" / s.session_id).exists()
    done = root / folder
    assert (done / "t1" / shot.artifact_id).exists()
    manifest = json.loads((done / "manifest.json").read_text(encoding="utf-8"))
    assert {a["kind"] for a in manifest["artifacts"]} == {"screenshot", "note", "transcript"}
    assert manifest["status"] == "completed" and "old age pension" not in (done / "manifest.json").read_text()
    # Rows were repointed: reads still work after the move, and the transcript decrypts.
    assert (await hub.artifacts.get(shot.artifact_id))[1] == b"png"
    tr = (await hub.artifacts.list(session_id=s.session_id, kind="transcript"))[0]
    assert json.loads(await hub.artifacts.get_text(tr["artifact_id"]))[0]["text_en"] == "old age pension"
    # Idempotent, and a late artifact (background task) lands in the completed folder + manifest.
    assert await hub.artifacts.complete_session(s.session_id, transcript=[]) == folder
    late = await hub.artifacts.put(user_id="u1", session_id=s.session_id, task_id="t1", kind="receipt_text",
                                   data="TKN-1", mime="text/plain", title="receipt")
    assert (done / "t1" / late.artifact_id).exists()
    assert len(json.loads((done / "manifest.json").read_text(encoding="utf-8"))["artifacts"]) == 4
    conv = await hub.sessions.overview(s.session_id)
    assert conv["status"] == "completed" and conv["message_count"] == 1 and conv["artifact_count"] == 4
    assert [c["session_id"] for c in await hub.sessions.history("u1")] == [s.session_id]


async def test_idle_sessions_are_found(hub):
    s = await hub.sessions.start("u1")
    assert await hub.sessions.idle(60) == []
    hub._now[0] += 120
    assert await hub.sessions.idle(60) == [s.session_id]
    await hub.conversation.add(role="user", text_en="hi", text_original=None, lang="en",
                               session_id=s.session_id, task_id=None)
    assert await hub.sessions.idle(60) == []  # activity resets the clock


async def test_migrations_upgrade_a_legacy_database(tmp_path):
    """A database made before migrations (v0, absolute artifact paths) upgrades in place."""
    import aiosqlite

    from app.store import migrations
    from app.store import Database

    path = tmp_path / "legacy.sqlite"
    async with aiosqlite.connect(path) as db:
        await db.executescript((migrations._DIR / "sqlite" / "0001_initial.sql").read_text(encoding="utf-8"))
        await db.execute("INSERT INTO sessions (session_id, user_id, channel, lang, started_at, ended_at)"
                         " VALUES ('s1', 'u1', 'app', 'en', 1, 2)")
        await db.execute(
            "INSERT INTO artifacts VALUES ('a1','u1','s1','t1','note','t','text/plain',"
            "'C:\\x\\.cache\\artifacts\\u1\\s1\\t1\\a1','h',1,0,'{}',1,NULL)")
        await db.commit()
    d = await Database.open(path)
    assert d.schema_version == migrations.latest() and await d.ping()
    async with d.conn.execute("SELECT status FROM sessions") as c:
        assert (await c.fetchone())[0] == "completed"
    async with d.conn.execute("SELECT path FROM artifacts") as c:
        assert (await c.fetchone())[0] == "u1/s1/t1/a1"
    await d.close()
    await d.close()  # idempotent
    assert not await d.ping()
    d2 = await Database.open(path)  # re-open: nothing to apply
    assert d2.schema_version == migrations.latest()
    await d2.close()


async def test_user_memory_needs_consent_and_refuses_secrets(hub):
    assert not await hub.users.remember("u1", "district", "Madurai", consented=False)
    assert await hub.users.remember("u1", "district", "Madurai", consented=True)
    assert not await hub.users.remember("u1", "id", "1234 5678 9012", consented=True)
    assert not await hub.users.remember("u1", "pin", "PIN is 4829", consented=True)
    assert not await hub.users.remember("u1", "Bad Key!", "x", consented=True)
    assert await hub.users.all("u1") == {"district": "Madurai"}
    await hub.users.forget("u1", "district")
    assert await hub.users.all("u1") == {}


def _proc(verified_source: bool = True) -> Procedure:
    return Procedure(
        service="old age pension", region="Madurai",
        steps=[ProcedureStep(n=1, text_en="Apply online", citations=["c1"])],
        citations=[Citation(id="c1", url="https://x.gov.in/", official=verified_source)],
        official_url="https://x.gov.in/", verified=verified_source,
    )


async def test_knowledge_cache_only_verified_and_expires(hub):
    assert not await hub.knowledge.put(_proc(verified_source=False))
    assert await hub.knowledge.put(_proc())
    got = await hub.knowledge.get("Old Age Pension", "madurai")  # normalised keys
    assert got and got.service == "old age pension"
    hub._now[0] += 15 * 86400
    assert await hub.knowledge.get("old age pension", "Madurai") is None


async def test_task_memory_and_retrieval(hub):
    store = hub._store
    a = TaskState(user_id="u1", goal_en="apply for old age pension", status=Status.WAITING_USER)
    b = TaskState(user_id="u1", goal_en="income certificate appointment", status=Status.DONE, reference_id="TKN-9")
    for t in (a, b):
        await store.create_task(t)
    assert [t.task_id for t in await hub.tasks.open("u1")] == [a.task_id]
    assert (await hub.tasks.find("u1", "what happened to TKN-9?")).task_id == b.task_id
    assert (await hub.tasks.find("u1", "my old age pension application")).task_id == a.task_id
    await hub.users.remember("u1", "district", "Madurai", consented=True)
    ctx = await gather(hub, a)
    assert ctx.user_facts == {"district": "Madurai"} and [t.task_id for t in ctx.other_tasks] == [b.task_id]


def test_packet_has_procedure_profile_tasks_and_stays_capped():
    from app.memory_store import MemoryContext
    from app.memory_store import TaskLine

    t = TaskState(user_id="u", goal_en="pension")
    t.procedure = _proc()
    t.procedure.required_info = [InfoItem(slot="aadhaar_number", label_en="Aadhaar", kind="number", digits_len=12,
                                          sensitive=True, form_labels=["Aadhaar number"])]
    t.facts["aadhaar_number"] = Fact(secret_ref="secret://t/aadhaar-1", display="********9012", status="confirmed")
    t.recent_turns = [Turn(role="user", text_en="long turn " * 60, turn=i) for i in range(8)]
    t.sources = [Source(url="https://s.gov.in", snippet="x " * 500)]
    from app.agent.state import BrowserObservation
    t.observation = BrowserObservation(url="https://x.gov.in", text="page " * 3000)
    mem = MemoryContext({"district": "Madurai"}, [TaskLine("abc", "income cert", "income cert", "done", "completed",
                                                            "TKN-1", None)], "asked about pension")
    p = build_packet(t, 3500, {"turns": 9}, memory=mem)
    assert p.tokens <= 3500
    for section in ("## PROCEDURE", "needs: aadhaar_number", "## USER_PROFILE", "## OTHER_TASKS"):
        assert section in p.text
    # stable sections lead, so consecutive calls share a cacheable prefix
    assert p.text.startswith("## PROCEDURE")
    assert p.text.index("## USER_PROFILE") < p.text.index("## TASK") < p.text.index("## PAGE")
    assert "********9012" in p.text and "secret://" not in p.text.replace("(secret: use fact=", "")
    assert p.text.count(UNTRUSTED_CLOSE) == p.text.count("<<UNTRUSTED_DATA")
