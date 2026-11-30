import React, { useCallback, useMemo, useState } from 'react';
import { VoiceAssistantPage } from './pages/VoiceAssistantPage';
import { TasksPage } from './pages/TasksPage';
import { api, getUserId, TaskLine } from './services/api';
import { SupportedLanguage, TaskSummaryItem } from './types/conversation';

const STATUS: Record<string, { status: TaskSummaryItem['status']; label: string }> = {
  waiting_user: { status: 'need_reply', label: 'Needs your reply' },
  running: { status: 'in_progress', label: 'In progress' },
  scheduled: { status: 'in_progress', label: 'Scheduled' },
  waiting_external: { status: 'in_progress', label: 'Waiting for the office' },
  done: { status: 'completed', label: 'Completed' },
  failed: { status: 'failed', label: 'Could not finish' },
  needs_human: { status: 'failed', label: 'Needs a person' },
};

const toSummary = (t: TaskLine): TaskSummaryItem => {
  const s = t.stage === 'awaiting_confirmation' ? { status: 'waiting_approval' as const, label: 'Waiting for approval' } : STATUS[t.status] || STATUS.running;
  return {
    taskId: t.task_id,
    title: t.service || t.goal.slice(0, 60) || 'Task',
    goal: t.goal_original || t.goal,
    status: s.status,
    statusLabel: s.label,
    lastUpdated: '',
    stage: t.stage,
    referenceNumber: t.reference_id || undefined,
  };
};

export const App: React.FC = () => {
  const userId = useMemo(getUserId, []);
  const [page, setPage] = useState<'assistant' | 'tasks'>('assistant');
  const [language, setLanguage] = useState<SupportedLanguage>('en');
  const [tasks, setTasks] = useState<TaskSummaryItem[]>([]);

  const openTasks = useCallback(async () => {
    setPage('tasks');
    try {
      setTasks((await api.getUserTasks(userId)).map(toSummary));
    } catch {
      setTasks([]);
    }
  }, [userId]);

  return (
    <div className="min-h-screen bg-sandal-bg text-charcoal font-sans antialiased">
      {/* Kept mounted: leaving for the task list must not drop the call or the conversation. */}
      <div className={page === 'assistant' ? '' : 'hidden'}>
        <VoiceAssistantPage
          userId={userId}
          language={language}
          onLanguageToggle={() => setLanguage((l) => (l === 'en' ? 'ta' : 'en'))}
          onOpenTasks={openTasks}
        />
      </div>
      {page === 'tasks' && (
        <TasksPage tasks={tasks} language={language} onBackToChat={() => setPage('assistant')} onResumeTask={() => setPage('assistant')} />
      )}
    </div>
  );
};

export default App;
