import { useCallback, useEffect, useRef, useState } from 'react';
import { ChatMessage, AssistantState } from '../types/conversation';
import { BrowserLiveState } from '../types/browser';

/** The backend's live event for one conversation (backend/app/agent/events.py AgentEvent). */
export interface AgentEvent {
  type: 'reply' | 'progress' | 'form_card' | 'approval' | 'handoff' | 'browser' | 'status' | 'research' | 'upload' | 'checkpoint';
  task_id: string | null;
  session_id: string | null;
  data: Record<string, any>;
  at: string;
}

export interface ApprovalRequest {
  taskId: string;
  approvalId: string;
  kind: string;
  summary: string;
  details: string;
  screenshotId?: string | null;
}

export interface Completion {
  taskId: string;
  referenceNumber: string;
}

interface Props {
  sessionId: string | null;
  onEvent?: (ev: AgentEvent) => void;
  onAssistantStateChange?: (state: AssistantState) => void;
}

const now = () => new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

const STEP_LABEL: Record<string, string> = {
  navigate: 'Opening page',
  read: 'Reading the page',
  write: 'Filling a field',
  touch: 'Clicking / choosing',
  press: 'Pressing a key',
  wait_for_state: 'Waiting for the page',
  screenshot: 'Taking a snapshot',
  scroll: 'Scrolling',
  back: 'Going back',
  run_script: 'Checking the page',
};

/**
 * Follows /ws/sessions/{sid}: one socket per conversation, reconnecting with backoff. Builds the
 * conversation, the live-browser panel state, the pending approval and the completion from the
 * backend's real events, so voice turns, typed turns, uploads and approvals all show up the same way.
 */
export const useConversationEvents = ({ sessionId, onEvent, onAssistantStateChange }: Props) => {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [liveBrowser, setLiveBrowser] = useState<BrowserLiveState | null>(null);
  const [approval, setApproval] = useState<ApprovalRequest | null>(null);
  const [completion, setCompletion] = useState<Completion | null>(null);
  const [progressText, setProgressText] = useState<string>('');
  const [isConnected, setIsConnected] = useState(false);
  const cb = useRef({ onEvent, onAssistantStateChange });
  cb.current = { onEvent, onAssistantStateChange };

  const addMessage = useCallback((msg: Omit<ChatMessage, 'id' | 'timestamp'>) => {
    const m: ChatMessage = { ...msg, id: `m-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`, timestamp: now() };
    setMessages((prev) => [...prev, m]);
    return m;
  }, []);

  const updateLastMessage = useCallback((updater: (prev: ChatMessage) => ChatMessage) => {
    setMessages((prev) => (prev.length ? [...prev.slice(0, -1), updater(prev[prev.length - 1])] : prev));
  }, []);

  const handle = useCallback(
    (ev: AgentEvent) => {
      const d = ev.data || {};
      const tid = ev.task_id;
      if (tid) setActiveTaskId(tid);
      const state = (s: AssistantState) => cb.current.onAssistantStateChange?.(s);

      switch (ev.type) {
        case 'reply':
          if (d.text) addMessage({ role: 'assistant', text: d.text, lang: d.lang, choices: d.choices || [] });
          break;
        case 'progress':
          if (d.step === 'researching') {
            setProgressText('Checking the official process…');
            state('thinking');
          } else if (d.step === 'browser') {
            const label = STEP_LABEL[d.tool] || 'Working on the page';
            setProgressText(d.target ? `${label}: ${d.target}` : label);
            state('working');
            setLiveBrowser((prev) =>
              prev && tid === prev.taskId
                ? {
                    ...prev,
                    currentAction: label,
                    actions: [
                      ...prev.actions.map((a) => ({ ...a, status: 'done' as const })),
                      { id: ev.at, title: d.target ? `${label}: ${d.target}` : label, status: 'active' as const },
                    ].slice(-8),
                  }
                : prev,
            );
          } else if (d.step === 'thinking') {
            state('thinking');
          } else if (d.step === 'continuing') {
            setProgressText('Still working on it…');
            state('working');
          }
          break;
        case 'checkpoint': {
          const label = STEP_LABEL[d.tool] || (d.tool === 'handoff' ? 'Your step' : 'Step');
          const verdict = d.outcome === 'error' ? `problem: ${(d.errors || [])[0] || 'the page shows an error'}`
            : d.outcome === 'no_change' ? 'no change on the page' : 'done';
          const line = `${label}${d.target ? ` (${d.target})` : ''}: ${verdict}`;
          setProgressText(line);
          setLiveBrowser((prev) => (prev ? { ...prev, currentAction: line } : prev));
          break;
        }
        case 'browser':
          if (tid && d.url) {
            setLiveBrowser((prev) => ({
              isActive: true,
              taskId: tid,
              url: d.url,
              pageTitle: d.title || d.url,
              control: prev?.taskId === tid ? prev.control : 'agent',
              currentAction: prev?.taskId === tid ? prev.currentAction : 'Page loaded',
              actions: prev?.taskId === tid ? prev.actions : [],
              hasHandoff: prev?.taskId === tid ? prev.hasHandoff : false,
            }));
          }
          break;
        case 'approval':
          if (d.state === 'requested' && tid) {
            setApproval({
              taskId: tid,
              approvalId: d.approval_id,
              kind: d.kind,
              summary: d.summary || 'Confirm this step',
              details: d.details || '',
              screenshotId: d.screenshot_id,
            });
            state('waiting_approval');
          } else if (d.state === 'granted' || d.state === 'rejected') {
            setApproval(null);
          }
          break;
        case 'handoff':
          setLiveBrowser((prev) =>
            prev
              ? {
                  ...prev,
                  hasHandoff: d.state === 'requested',
                  handoffKind: d.kind,
                  control: d.state === 'taken' ? 'user' : d.state === 'returned' ? 'agent' : prev.control,
                  handoffInstruction:
                    d.kind === 'upload'
                      ? 'The website needs a document. Attach it with the paper-clip button and I will put it in.'
                      : `Please complete the ${d.kind || 'OTP'} step on the screen yourself, then hand control back.`,
                }
              : prev,
          );
          break;
        case 'status':
          if (d.reference_id && tid) {
            setCompletion({ taskId: tid, referenceNumber: d.reference_id });
            state('completed');
          } else if (d.status === 'waiting_user') {
            setProgressText('');
            state('idle');
          }
          break;
      }
      cb.current.onEvent?.(ev);
    },
    [addMessage],
  );

  useEffect(() => {
    if (!sessionId) return;
    let ws: WebSocket | null = null;
    let closed = false;
    let retry = 500;
    let timer: number | undefined;

    const connect = () => {
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      ws = new WebSocket(`${proto}//${window.location.host}/ws/sessions/${sessionId}`);
      ws.onopen = () => {
        retry = 500;
        setIsConnected(true);
      };
      ws.onmessage = (m) => {
        try {
          handle(JSON.parse(m.data));
        } catch {
          /* ignore malformed */
        }
      };
      ws.onclose = () => {
        setIsConnected(false);
        if (!closed) {
          timer = window.setTimeout(connect, retry);
          retry = Math.min(retry * 2, 8000);
        }
      };
    };
    connect();
    return () => {
      closed = true;
      window.clearTimeout(timer);
      ws?.close();
    };
  }, [sessionId, handle]);

  return {
    messages,
    setMessages,
    addMessage,
    updateLastMessage,
    activeTaskId,
    setActiveTaskId,
    liveBrowser,
    setLiveBrowser,
    approval,
    setApproval,
    completion,
    setCompletion,
    progressText,
    isConnected,
  };
};
