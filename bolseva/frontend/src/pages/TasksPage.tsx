import React from 'react';
import { TaskSummaryItem, SupportedLanguage } from '../types/conversation';
import { ArrowLeft, Clock, CheckCircle2, ShieldAlert, AlertCircle, MessageCircle, ChevronRight } from 'lucide-react';

interface TasksPageProps {
  tasks: TaskSummaryItem[];
  language: SupportedLanguage;
  onBackToChat: () => void;
  onResumeTask: (taskId: string) => void;
}

export const TasksPage: React.FC<TasksPageProps> = ({
  tasks,
  language,
  onBackToChat,
  onResumeTask,
}) => {
  const isTa = language === 'ta';

  const getStatusBadge = (status: TaskSummaryItem['status']) => {
    switch (status) {
      case 'need_reply':
        return {
          icon: <MessageCircle className="w-4 h-4 text-primary-red" />,
          label: isTa ? 'உங்கள் பதில் தேவை' : 'Needs your reply',
          className: 'bg-primary-red-light text-primary-red border-primary-red/20',
        };
      case 'in_progress':
        return {
          icon: <Clock className="w-4 h-4 text-primary-red animate-pulse" />,
          label: isTa ? 'செயலில் உள்ளது' : 'In progress',
          className: 'bg-sandal-bg text-charcoal border-sand-border',
        };
      case 'waiting_approval':
        return {
          icon: <ShieldAlert className="w-4 h-4 text-soft-amber" />,
          label: isTa ? 'அனுமதிக்காக காத்திருக்கிறது' : 'Waiting for approval',
          className: 'bg-soft-amber-light text-soft-amber border-soft-amber/30',
        };
      case 'completed':
        return {
          icon: <CheckCircle2 className="w-4 h-4 text-calm-green" />,
          label: isTa ? 'முடிக்கப்பட்டது' : 'Completed',
          className: 'bg-calm-green-light text-calm-green border-calm-green/30',
        };
      case 'failed':
      default:
        return {
          icon: <AlertCircle className="w-4 h-4 text-warm-gray" />,
          label: isTa ? 'தொடர இயலவில்லை' : 'Could not continue',
          className: 'bg-sand-border/40 text-warm-gray border-sand-border',
        };
    }
  };

  return (
    <div className="app-shell max-w-4xl select-none">
      {/* Header */}
      <header className="flex items-center gap-3 border-b border-sand-border pb-5 mb-7">
        <button
          onClick={onBackToChat}
          className="app-icon-control -ml-1"
          title="Back to conversation"
          aria-label="Back to conversation"
        >
          <ArrowLeft className="w-5 h-5" />
        </button>

        <div>
          <h1 className="text-2xl font-semibold text-charcoal leading-tight">
            {isTa ? 'என் பணிகள்' : 'My Tasks'}
          </h1>
          <p className="text-xs text-warm-gray mt-0.5">
            {isTa ? 'உங்கள் கடந்தகால மற்றும் செயலில் உள்ள விண்ணப்பங்கள்' : 'Your ongoing and completed public services'}
          </p>
        </div>
      </header>

      {/* Task List */}
      <main className="flex-1 space-y-3">
        {tasks.length === 0 ? (
          <div className="text-center py-16 bg-cream-card rounded-card border border-sand-border p-6 shadow-subtle">
            <Clock className="w-12 h-12 text-warm-gray/40 mx-auto mb-3" />
            <h3 className="text-lg font-bold text-charcoal">
              {isTa ? 'எந்த பணிகளும் இல்லை' : 'No tasks yet'}
            </h3>
            <p className="text-warm-gray text-sm mt-1 max-w-sm mx-auto">
              {isTa
                ? 'முதியோர் ஓய்வூதியம், மின் கட்டண புகார் போன்றவற்றைப் பற்றி கேட்கலாம்.'
                : 'Ask BolSeva to help with pensions, electricity complaints, or clinic appointments.'}
            </p>
            <button
              onClick={onBackToChat}
              className="mt-6 min-h-10 px-5 rounded-lg bg-primary-red text-white font-medium text-base shadow-sm hover:bg-primary-red-hover transition-colors"
            >
              {isTa ? 'உதவி கேட்கவும்' : 'Ask for help'}
            </button>
          </div>
        ) : (
          tasks.map((task) => {
            const badge = getStatusBadge(task.status);
            return (
              <div
                key={task.taskId}
                onClick={() => onResumeTask(task.taskId)}
                className="bg-cream-card border border-sand-border rounded-card p-5 shadow-subtle hover:border-primary-red/45 hover:shadow-elevated transition-[border-color,box-shadow] cursor-pointer group"
              >
                <div className="flex items-start justify-between gap-3 mb-2">
                  <span
                    className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-semibold border ${badge.className}`}
                  >
                    {badge.icon}
                    <span>{badge.label}</span>
                  </span>

                  <span className="text-xs text-warm-gray">{task.lastUpdated}</span>
                </div>

                <h3 className="text-lg font-semibold text-charcoal group-hover:text-primary-red transition-colors leading-snug">
                  {task.title}
                </h3>
                <p className="text-warm-gray text-sm mt-1 leading-relaxed line-clamp-2">{task.goal}</p>

                {task.referenceNumber && (
                  <div className="mt-3 py-1.5 px-3 rounded-lg bg-sandal-bg/60 border border-sand-border/70 flex items-center justify-between text-xs">
                    <span className="text-warm-gray font-medium">Ref No:</span>
                    <span className="font-mono font-bold text-charcoal">{task.referenceNumber}</span>
                  </div>
                )}

                <div className="mt-5 pt-3 border-t border-sand-border/50 flex items-center justify-between text-xs font-medium text-primary-red">
                  <span>{isTa ? 'தொடர தொடவும்' : 'Tap to continue task'}</span>
                  <ChevronRight className="w-4 h-4 group-hover:translate-x-1 transition-transform" />
                </div>
              </div>
            );
          })
        )}
      </main>
    </div>
  );
};
