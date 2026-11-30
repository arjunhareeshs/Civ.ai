import React from 'react';
import { BolSevaOrb } from '../assistant/BolSevaOrb';
import { AssistantStatus } from '../assistant/AssistantStatus';
import { AssistantState, SupportedLanguage } from '../../types/conversation';
import { ListTodo, ArrowLeft } from 'lucide-react';

interface ChatHeaderProps {
  assistantState: AssistantState;
  language: SupportedLanguage;
  onLanguageToggle: () => void;
  onOpenTasks: () => void;
  onGoHome?: () => void;
  statusText?: string;
}

export const ChatHeader: React.FC<ChatHeaderProps> = ({
  assistantState,
  language,
  onLanguageToggle,
  onOpenTasks,
  onGoHome,
  statusText,
}) => {
  return (
    <header className="bg-cream-card/90 backdrop-blur-md border-b border-sand-border px-4 py-3 shrink-0 flex items-center justify-between gap-3 shadow-subtle z-10">
      {/* Brand & AI Orb */}
      <div className="flex items-center gap-3">
        {onGoHome && (
          <button
            onClick={onGoHome}
            className="p-1.5 -ml-1 text-warm-gray hover:text-charcoal hover:bg-sandal-bg rounded-lg transition-colors"
            title="Go to home"
            aria-label="Back to home"
          >
            <ArrowLeft className="w-5 h-5" />
          </button>
        )}

        <div className="flex items-center gap-2.5 cursor-pointer" onClick={onGoHome}>
          <BolSevaOrb state={assistantState} size="sm" />
          <div>
            <span className="font-bold text-charcoal text-lg tracking-tight block leading-none">
              BolSeva
            </span>
            <span className="text-[11px] text-warm-gray font-medium">Voice Assistant</span>
          </div>
        </div>
      </div>

      {/* Center Status / Activity Indicator (visible on larger screens) */}
      <div className="hidden sm:block">
        <AssistantStatus state={assistantState} lang={language} customText={statusText} />
      </div>

      {/* Controls: Language Toggle & My Tasks */}
      <div className="flex items-center gap-2">
        <button
          onClick={onLanguageToggle}
          className="px-3 py-1.5 rounded-full border border-sand-border bg-sandal-bg text-charcoal text-sm font-semibold hover:border-primary-red transition-all shadow-sm active:scale-95"
          title="Switch language"
        >
          {language === 'en' ? 'தமிழ்' : 'English'}
        </button>

        <button
          onClick={onOpenTasks}
          className="px-3.5 py-1.5 rounded-full bg-sandal-bg/70 hover:bg-primary-red hover:text-white border border-sand-border text-charcoal text-sm font-semibold transition-all shadow-sm active:scale-95 flex items-center gap-1.5"
          title="Open My Tasks"
        >
          <ListTodo className="w-4 h-4" />
          <span>My Tasks</span>
        </button>
      </div>
    </header>
  );
};
