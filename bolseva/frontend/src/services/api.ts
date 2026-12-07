import { SupportedLanguage } from '../types/conversation';

// Same origin in every setup: the Vite dev proxy (vite.config.ts) and nginx in Docker forward
// /api and /ws to the backend.
const API_BASE = '/api';

export interface Reply {
  text: string;
  text_en?: string;
  lang?: string;
  kind?: string;
  template?: string | null;
  choices?: string[];
}

export interface PendingApproval {
  approval_id: string;
  kind?: string;
  summary_en?: string;
  params_masked?: Record<string, unknown>;
  amount?: string | null;
  website?: string | null;
  screenshot_id?: string | null;
}

export interface SessionStartResponse {
  session_id: string;
  resume_task_id?: string | null;
  replies: Reply[];
}

export interface SendMessageResponse {
  task_id: string;
  status: string;
  stage: string;
  control?: string;
  reference_id?: string | null;
  pending_approval?: PendingApproval | null;
  handoff?: string | null;
  browser?: { task_id: string; url: string; title: string } | null;
  replies: Reply[];
}

export interface UploadResponse {
  artifact_id: string;
  file_name: string;
  mime: string;
  size: number;
  task_id: string | null;
  attached_to_page: boolean;
  status?: string;
  replies: Reply[];
}

export interface VoiceTicket {
  session_id: string;
  url: string;
  token: string;
  room: string;
  identity: string;
  replies: Reply[];
}

export interface TaskLine {
  task_id: string;
  goal: string;
  goal_original: string;
  status: string;
  stage: string;
  reference_id: string | null;
  service: string | null;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, init);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, detail);
  }
  return res.json() as Promise<T>;
}

const json = (body: unknown): RequestInit => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
});

/** One anonymous user per browser until login exists; it keys the user's folder and history. */
export function getUserId(): string {
  const KEY = 'bolseva.user_id';
  try {
    const existing = localStorage.getItem(KEY);
    if (existing) return existing;
    const id = `web-${crypto.randomUUID().slice(0, 12)}`;
    localStorage.setItem(KEY, id);
    return id;
  } catch {
    return `web-${Math.random().toString(36).slice(2, 14)}`;
  }
}

export interface Health {
  status: string;
  db: string;
  features: { ai: boolean; search: boolean; voice: boolean };
  missing: string[];
}

export const api = {
  health: () => call<Health>('/health'),

  /** resume=false: a new conversation that does not offer to continue the last open task. */
  startSession: (userId: string, lang: SupportedLanguage, resume = true) =>
    call<SessionStartResponse>('/sessions', json({ user_id: userId, lang, channel: 'app', resume })),

  sendMessage: (sessionId: string, text: string) =>
    call<SendMessageResponse>(`/sessions/${sessionId}/messages`, json({ text })),

  endSession: (sessionId: string) => call<{ summary: string }>(`/sessions/${sessionId}/end`, { method: 'POST' }),

  setLanguage: (sessionId: string, lang: SupportedLanguage) =>
    call<{ session_id: string; lang: string }>(`/sessions/${sessionId}/language`, json({ lang })),

  approve: (taskId: string, approvalId: string, approved: boolean) =>
    call<{ status: string; replies: Reply[] }>(`/tasks/${taskId}/approval`, json({ approval_id: approvalId, approved })),

  setBrowserControl: (taskId: string, who: 'user' | 'agent') =>
    call<{ control: string; replies: Reply[] }>(`/tasks/${taskId}/control`, json({ who })),

  getUserTasks: (userId: string) => call<TaskLine[]>(`/users/${userId}/tasks`),

  upload: (sessionId: string, file: File) => {
    const form = new FormData();
    form.append('file', file);
    return call<UploadResponse>(`/sessions/${sessionId}/uploads`, { method: 'POST', body: form });
  },

  deleteUpload: (userId: string, artifactId: string) =>
    call<{ deleted: string }>(`/uploads/${artifactId}?user_id=${encodeURIComponent(userId)}`, { method: 'DELETE' }),

  startVoice: (userId: string, lang: SupportedLanguage, sessionId: string | null) =>
    call<VoiceTicket>('/voice/sessions', json({ user_id: userId, lang, session_id: sessionId })),

  endVoice: (sessionId: string) => call<{ voice: string }>(`/voice/sessions/${sessionId}/end`, { method: 'POST' }),

  artifactUrl: (artifactId: string) => `${API_BASE}/artifacts/${artifactId}`,
};
