import { Artifact } from './artifacts';
import { BrowserLiveState } from './browser';

export type AssistantState =
  | 'idle'
  | 'listening'
  | 'thinking'
  | 'speaking'
  | 'working'
  | 'waiting_approval'
  | 'completed'
  | 'error';

export type SupportedLanguage = 'en' | 'ta';

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant' | 'system';
  text: string;
  text_original?: string;
  text_en?: string;
  lang?: SupportedLanguage;
  timestamp: string;
  choices?: string[];
  artifacts?: Artifact[];
  liveBrowser?: BrowserLiveState;
  statusText?: string;
}

export interface TaskSummaryItem {
  taskId: string;
  title: string;
  goal: string;
  status: 'need_reply' | 'in_progress' | 'waiting_approval' | 'completed' | 'failed';
  statusLabel: string;
  lastUpdated: string;
  referenceNumber?: string;
  stage?: string;
  pendingQuestion?: string;
  pendingApprovalSummary?: string;
}
