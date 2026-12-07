import React, { useCallback, useEffect, useState } from 'react';

interface TraceSession {
  session_id: string;
  user_id: string;
  channel: string;
  lang: string;
  active_task_id: string | null;
  status: string;
  started_at: number;
  last_activity_at: number | null;
  message_count: number;
}

interface TraceTool {
  idem_key: string;
  task_id: string;
  status: string;
  tool: string;
  action: Record<string, unknown>;
  ok: boolean | null;
  error_kind: string | null;
  error: string | null;
  replayed: boolean | null;
  verification_notes: string[];
  url: string | null;
  page_title: string | null;
  flags: string[];
  created_at: number;
  updated_at: number;
}

interface TraceMessage {
  seq: number;
  message_id: string;
  role: 'user' | 'agent';
  text_en: string;
  text_original: string | null;
  lang: string;
  kind: string;
  created_at: number;
  meta: Record<string, unknown>;
}

interface TimelineItem {
  ts: number;
  category: string;
  title: string;
  detail: string;
  subdetail: string;
  data: Record<string, unknown>;
}

interface LlmPlanItem {
  id: number;
  task_id: string;
  created_at: number;
  turn?: number;
  model?: string;
  latency_ms?: number;
  images_count?: number;
  ok?: boolean;
  prompt_preview?: string;
  error?: string;
  decision?: {
    action?: string;
    target?: string;
    value?: string;
    reply_en?: string;
    reply_ta?: string;
    next_stage?: string | null;
    goal_en?: string | null;
    service?: string | null;
    ask_slot?: string | null;
    handoff_kind?: string | null;
  } | null;
}

interface SessionTracePayload {
  session: TraceSession;
  summary: {
    user_turns: number;
    agent_turns: number;
    llm_calls?: number;
    tool_calls: number;
    tool_errors: number;
    handoffs: number;
    voice_stt_events: number;
    voice_tts_events: number;
  };
  active_tool?: { tool?: string; action?: string; target?: string; at?: string } | null;
  task: {
    task_id: string;
    status: string;
    stage: string;
    control: string;
    pending_handoff: Record<string, unknown> | null;
    last_error: string | null;
    service: string | null;
    region: string | null;
    observation: {
      url: string | null;
      title: string | null;
      flags: string[];
      errors: string[];
      fields: Array<{ label: string; type: string; value: string }>;
      buttons: string[];
    } | null;
  } | null;
  messages: TraceMessage[];
  llm_plans?: LlmPlanItem[];
  tools: TraceTool[];
  audits: Array<{ id: number; task_id: string; kind: string; data: Record<string, unknown>; created_at: number }>;
  bus_events: Array<{ type: string; task_id: string | null; data: Record<string, unknown>; at: string }>;
  timeline: TimelineItem[];
}

type Tab = 'timeline' | 'llm' | 'tools' | 'stt_tts' | 'task';

const fmtTime = (ts: number) => {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleTimeString();
};

export const TraceLogsPage: React.FC = () => {
  const [sessions, setSessions] = useState<TraceSession[]>([]);
  const [selectedSid, setSelectedSid] = useState<string>('');
  const [trace, setTrace] = useState<SessionTracePayload | null>(null);
  const [tab, setTab] = useState<Tab>('timeline');
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [error, setError] = useState<string>('');
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  const loadSessions = useCallback(async () => {
    try {
      const r = await fetch('/api/trace/sessions?limit=40');
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const data = await r.json();
      const list: TraceSession[] = data.sessions || [];
      setSessions(list);
      setSelectedSid((prev) => prev || list[0]?.session_id || '');
      setError('');
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to load sessions');
    }
  }, []);

  const loadTrace = useCallback(async (sid: string) => {
    if (!sid) return;
    try {
      const r = await fetch(`/api/trace/sessions/${encodeURIComponent(sid)}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setTrace(await r.json());
      setError('');
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to load trace');
    }
  }, []);

  useEffect(() => {
    let alive = true;
    fetch('/api/trace/sessions?limit=40')
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((data) => {
        if (!alive) return;
        const list: TraceSession[] = data.sessions || [];
        setSessions(list);
        setSelectedSid((prev) => prev || list[0]?.session_id || '');
        setError('');
      })
      .catch((e) => {
        if (alive) setError(e instanceof Error ? e.message : 'Failed to load sessions');
      });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (!selectedSid) return;
    let alive = true;
    fetch(`/api/trace/sessions/${encodeURIComponent(selectedSid)}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((data) => {
        if (!alive) return;
        setTrace(data);
        setError('');
      })
      .catch((e) => {
        if (alive) setError(e instanceof Error ? e.message : 'Failed to load trace');
      });
    return () => {
      alive = false;
    };
  }, [selectedSid]);

  useEffect(() => {
    if (!autoRefresh) return;
    const id = window.setInterval(() => {
      void loadSessions();
      if (selectedSid) void loadTrace(selectedSid);
    }, 2500);
    return () => window.clearInterval(id);
  }, [autoRefresh, selectedSid, loadSessions, loadTrace]);

  const toggle = (key: string) => setExpanded((prev) => ({ ...prev, [key]: !prev[key] }));

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 px-5 py-6 md:px-8 md:py-8 text-sm">
      <div className="max-w-[1440px] mx-auto space-y-5">
        <header className="flex flex-wrap items-end justify-between gap-5 border-b border-slate-800 pb-5">
          <div>
            <p className="text-[11px] font-mono text-slate-500 mb-1">Operations / Session traces</p>
            <h1 className="text-xl font-semibold tracking-tight text-white">BolSeva observability</h1>
            <p className="mt-1 text-xs text-slate-400">
              Standalone monitoring layer: STT transcripts, TTS replies, agent state, and tool execution logs.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <select
              className="h-9 max-w-xs rounded-lg border border-slate-700 bg-slate-900 px-3 font-mono text-xs text-slate-100 outline-none transition-colors focus:border-sky-500"
              value={selectedSid}
              onChange={(e) => setSelectedSid(e.target.value)}
            >
              {sessions.length === 0 && <option value="">No sessions found</option>}
              {sessions.map((s) => (
                <option key={s.session_id} value={s.session_id}>
                  {s.session_id.slice(0, 10)}... | {s.lang} | {s.message_count} msgs | {s.status}
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={() => {
                void loadSessions();
                if (selectedSid) void loadTrace(selectedSid);
              }}
              className="h-9 rounded-lg border border-slate-700 bg-slate-900 px-3 text-xs font-medium text-slate-200 transition-colors hover:border-slate-600 hover:bg-slate-800"
            >
              Refresh
            </button>
            <label className="flex h-9 items-center gap-2 rounded-lg border border-slate-800 px-3 text-xs text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                checked={autoRefresh}
                onChange={(e) => setAutoRefresh(e.target.checked)}
              />
              Live (2.5s)
            </label>
            <a href="/" className="inline-flex h-9 items-center rounded-lg bg-indigo-600 px-3 text-xs font-medium text-white transition-colors hover:bg-indigo-500">
              Back to App
            </a>
          </div>
        </header>

        {error && (
          <div className="rounded-lg border border-red-900 bg-red-950/50 px-4 py-3 text-xs text-red-200">
            Trace error: {error}
          </div>
        )}

        {trace && (
          <>
            {trace.active_tool && (
              <div className="rounded-xl border border-amber-700/70 bg-amber-950/40 px-4 py-2.5 text-xs text-amber-200 flex items-center justify-between gap-2">
                <span className="font-mono">
                  ACTIVE TOOL: <strong>{trace.active_tool.action || trace.active_tool.tool}</strong>
                  {trace.active_tool.target ? ` -> ${trace.active_tool.target}` : ''}
                </span>
                <span className="font-mono text-[11px] text-amber-400">in progress</span>
              </div>
            )}
            <section className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
              <div className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                <div className="font-mono text-[11px] text-slate-500">User STT</div>
                <div className="mt-2 font-mono text-2xl font-semibold tabular-nums text-sky-400">{trace.summary.user_turns}</div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                <div className="font-mono text-[11px] text-slate-500">Agent TTS</div>
                <div className="mt-2 font-mono text-2xl font-semibold tabular-nums text-emerald-400">{trace.summary.agent_turns}</div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                <div className="font-mono text-[11px] text-slate-500">Tool calls</div>
                <div className="mt-2 font-mono text-2xl font-semibold tabular-nums text-amber-300">{trace.summary.tool_calls}</div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                <div className="font-mono text-[11px] text-slate-500">Tool errors</div>
                <div className="mt-2 font-mono text-2xl font-semibold tabular-nums text-rose-400">{trace.summary.tool_errors}</div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                <div className="font-mono text-[11px] text-slate-500">Handoffs</div>
                <div className="mt-2 font-mono text-2xl font-semibold tabular-nums text-purple-400">{trace.summary.handoffs}</div>
              </div>
              <div className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                <div className="font-mono text-[11px] text-slate-500">Task status</div>
                <div className="mt-2 truncate font-mono text-sm font-medium text-slate-100">
                  {trace.task ? `${trace.task.status} (${trace.task.control})` : 'none'}
                </div>
              </div>
            </section>

            <nav className="flex gap-1 overflow-x-auto border-b border-slate-800 pb-2">
              {(
                [
                  ['timeline', `Full Timeline (${trace.timeline.length})`],
                  ['llm', `LLM Thinking (${trace.llm_plans?.length ?? 0})`],
                  ['tools', `Tool Calls (${trace.tools.length})`],
                  ['stt_tts', `STT & TTS (${trace.messages.length})`],
                  ['task', 'Live Page & State'],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  onClick={() => setTab(id)}
                  className={`shrink-0 rounded-lg px-3 py-2 text-xs transition-colors ${
                    tab === id ? 'bg-slate-800 text-white font-medium' : 'text-slate-400 hover:bg-slate-900 hover:text-slate-200'
                  }`}
                >
                  {label}
                </button>
              ))}
            </nav>

            {tab === 'timeline' && (
              <div className="space-y-2.5">
                {trace.timeline.map((item, idx) => {
                  const key = `tl-${idx}`;
                  const badge =
                    item.category === 'stt' || item.category === 'voice_stt'
                      ? 'bg-sky-900/70 text-sky-200 border-sky-700'
                      : item.category === 'llm'
                        ? 'bg-violet-900/60 text-violet-200 border-violet-700'
                        : item.category === 'tool'
                          ? 'bg-amber-900/60 text-amber-200 border-amber-700'
                          : 'bg-emerald-900/60 text-emerald-200 border-emerald-700';
                  return (
                    <div key={key} className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2 min-w-0">
                          <span className={`rounded-md border px-2 py-1 font-mono text-[10px] ${badge}`}>{item.category}</span>
                          <span className="font-medium text-slate-100 truncate">{item.title}</span>
                        </div>
                        <div className="flex items-center gap-3 shrink-0 font-mono text-[11px] text-slate-500">
                          <span>{fmtTime(item.ts)}</span>
                          <button type="button" onClick={() => toggle(key)} className="text-indigo-400 hover:text-indigo-300">
                            {expanded[key] ? 'Hide JSON' : 'JSON'}
                          </button>
                        </div>
                      </div>
                      {item.detail && <div className="mt-2 text-slate-200 break-words">{item.detail}</div>}
                      {item.subdetail && <div className="mt-1.5 text-xs text-slate-400 break-words">{item.subdetail}</div>}
                      {expanded[key] && (
                        <pre className="mt-3 overflow-x-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-slate-300">
                          {JSON.stringify(item.data, null, 2)}
                        </pre>
                      )}
                    </div>
                  );
                })}
              </div>
            )}

            {tab === 'llm' && (
              <div className="space-y-2.5">
                {(trace.llm_plans ?? []).length === 0 && (
                  <p className="text-slate-400 text-xs">No LLM planning calls recorded yet.</p>
                )}
                {(trace.llm_plans ?? []).map((lp, idx) => {
                  const key = `llm-${lp.id ?? idx}`;
                  const dec = lp.decision;
                  return (
                    <div key={key} className="space-y-2 rounded-xl border border-slate-800 bg-slate-900 p-4">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-xs font-medium text-violet-300">
                          Turn {lp.turn ?? '?'} | {lp.model ?? 'llm'} | {lp.latency_ms ?? '?'}ms
                          {lp.images_count ? ` | ${lp.images_count} img` : ''} —{' '}
                          {lp.ok === false ? 'ERROR' : dec?.action ?? 'plan'}
                        </span>
                        <div className="flex items-center gap-3 font-mono text-[11px] text-slate-500">
                          <span>{fmtTime(lp.created_at)}</span>
                          <button type="button" onClick={() => toggle(key)} className="text-indigo-400 hover:text-indigo-300">
                            {expanded[key] ? 'Hide Prompt' : 'Prompt & JSON'}
                          </button>
                        </div>
                      </div>
                      {dec?.target && <div className="font-mono text-xs text-sky-300 break-all">Target: {dec.target}</div>}
                      {dec?.reply_en && <div className="text-xs text-slate-200">Reply (EN): {dec.reply_en}</div>}
                      {dec?.reply_ta && <div className="text-xs text-slate-400">Reply (TA): {dec.reply_ta}</div>}
                      {lp.error && <div className="text-xs text-rose-300">Error: {lp.error}</div>}
                      {expanded[key] && (
                        <div className="space-y-2 pt-1">
                          {lp.prompt_preview && (
                            <pre className="max-h-72 overflow-auto whitespace-pre-wrap rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-slate-300">
                              {lp.prompt_preview}
                            </pre>
                          )}
                          <pre className="overflow-x-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-slate-300">
                            {JSON.stringify(dec ?? lp, null, 2)}
                          </pre>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}

            {tab === 'tools' && (
              <div className="space-y-2.5">
                {trace.tools.length === 0 && <p className="text-slate-400 text-xs">No tool calls recorded yet.</p>}
                {trace.tools.map((t) => (
                  <div key={t.idem_key} className="space-y-2 rounded-xl border border-slate-800 bg-slate-900 p-4">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-xs font-medium text-amber-300">
                        {t.tool} — {t.ok === true ? 'OK' : t.ok === false ? `FAILED (${t.error_kind})` : t.status}
                      </span>
                      <span className="font-mono text-[11px] text-slate-500">{fmtTime(t.created_at)}</span>
                    </div>
                    {t.url && <div className="font-mono text-xs text-sky-300 break-all">URL: {t.url}</div>}
                    {t.error && <div className="text-xs text-rose-300">Error: {t.error}</div>}
                    {t.verification_notes.length > 0 && (
                      <div className="text-xs text-yellow-300">Notes: {t.verification_notes.join('; ')}</div>
                    )}
                    <pre className="overflow-x-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-slate-300">
                      {JSON.stringify(t.action, null, 2)}
                    </pre>
                  </div>
                ))}
              </div>
            )}

            {tab === 'stt_tts' && (
              <div className="space-y-2.5">
                {trace.messages.map((m) => (
                  <div key={m.seq} className="rounded-xl border border-slate-800 bg-slate-900 p-4">
                    <div className="flex items-center justify-between font-mono text-[11px] text-slate-500">
                      <span>
                        #{m.seq} | {m.role.toUpperCase()} | lang={m.lang} | kind={m.kind}
                        {m.meta.stt_confidence !== undefined ? ` | stt_conf=${String(m.meta.stt_confidence)}` : ''}
                        {m.meta.template ? ` | template=${String(m.meta.template)}` : ''}
                      </span>
                      <span>{fmtTime(m.created_at)}</span>
                    </div>
                    <div className="mt-2 text-slate-100">{m.text_original || m.text_en}</div>
                    {m.text_original && m.text_original !== m.text_en && (
                      <div className="mt-1 text-xs text-slate-400">EN: {m.text_en}</div>
                    )}
                  </div>
                ))}
              </div>
            )}

            {tab === 'task' && (
              <pre className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900 p-4 font-mono text-xs text-slate-200">
                {JSON.stringify({ task: trace.task, audits: trace.audits, bus_events: trace.bus_events }, null, 2)}
              </pre>
            )}
          </>
        )}
      </div>
    </div>
  );
};
