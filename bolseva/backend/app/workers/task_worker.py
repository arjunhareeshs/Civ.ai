"""Background worker: runs due jobs (timers, follow-ups, continuations), resumes crashed turns,
and completes idle sessions (archives their artifact folder).

Jobs are claimed with a lease. If this process dies, the lease expires and another worker
(or this one after restart) claims the job again; the task resumes from its last checkpoint.
"""

from __future__ import annotations

import asyncio
import logging
import time

from ..agent.runtime import AgentRuntime, TaskBusy, TurnResult
from ..agent.session import SessionRuntime
from ..agent.state import Event, Status

log = logging.getLogger("bolseva.worker")


class TaskWorker:
    def __init__(self, runtime: AgentRuntime, *, lease_s: float = 120, poll_s: float = 1.0,
                 max_attempts: int = 5, recover_after_s: float = 30,
                 sessions: SessionRuntime | None = None, session_idle_s: float = 0, sweep_every_s: float = 60):
        self.runtime = runtime
        self.store = runtime.deps.store
        self.lease_s = lease_s
        self.poll_s = poll_s
        self.max_attempts = max_attempts
        self.recover_after_s = recover_after_s
        self.sessions = sessions
        self.session_idle_s = session_idle_s  # 0 = never auto-complete sessions
        self.sweep_every_s = sweep_every_s
        self._last_sweep = 0.0

    async def sweep_sessions(self) -> list[str]:
        if not self.sessions or self.session_idle_s <= 0:
            return []
        try:
            closed = await self.sessions.close_idle(self.session_idle_s)
        except Exception:  # noqa: BLE001 - housekeeping must not stop the worker
            log.exception("idle-session sweep failed")
            return []
        if closed:
            log.info("completed %d idle session(s)", len(closed))
        return closed

    async def recover(self) -> int:
        """Find events that were logged but never finished, and queue a resume for each."""
        n = 0
        for ev in await self.store.unprocessed_events(self.recover_after_s):
            jobs = await self.store.jobs(ev.task_id)
            if any(j.reason == "resume_after_crash" and j.payload.get("event_id") == ev.event_id
                   and j.status in ("pending", "running") for j in jobs):
                continue
            await self.store.schedule_job(ev.task_id, self.store.clock(), "resume_after_crash",
                                          {"event_id": ev.event_id})
            n += 1
        return n

    async def run_once(self) -> list[TurnResult]:
        results: list[TurnResult] = []
        for job in await self.store.claim_due_jobs(self.lease_s):
            try:
                if job.reason == "resume_after_crash":
                    r = await self.runtime.resume(job.payload["event_id"])
                else:
                    kind = "continue" if job.reason == "continue" else "timer"
                    ev = Event(event_id=f"job:{job.id}", task_id=job.task_id, kind=kind,
                               payload={"reason": job.reason, **job.payload})
                    r = await self.runtime.handle(ev)
                await self.store.finish_job(job.id)
                if r:
                    results.append(r)
            except TaskBusy:
                await self.store.retry_job(job.id, self.store.clock() + 5, "task busy")
            except Exception as e:  # noqa: BLE001 - one bad job must not stop the worker
                log.exception("job %s (%s) failed", job.id, job.reason)
                if job.attempts >= self.max_attempts:
                    await self.store.finish_job(job.id, "failed", str(e)[:300])
                    task = await self.store.get_task(job.task_id)
                    if task:
                        task.status = Status.NEEDS_HUMAN
                        await self.store.save_task(task)
                else:
                    await self.store.retry_job(job.id, self.store.clock() + 10 * 2 ** job.attempts, str(e)[:300])
        return results

    async def run_forever(self, stop: asyncio.Event) -> None:
        await self.recover()
        while not stop.is_set():
            if time.monotonic() - self._last_sweep >= self.sweep_every_s:
                self._last_sweep = time.monotonic()
                await self.sweep_sessions()
            if not await self.run_once():
                try:
                    await asyncio.wait_for(stop.wait(), self.poll_s)
                except TimeoutError:
                    pass
