import React from 'react';
import { ChatMessage, AssistantState } from '../../types/conversation';
import { BolSevaOrb } from '../assistant/BolSevaOrb';
import { SourceCard } from '../artifacts/SourceCard';
import { LinkCard } from '../artifacts/LinkCard';
import { ImageArtifact } from '../artifacts/ImageArtifact';
import { FileUploadCard } from '../artifacts/FileUploadCard';
import { InfoRequestCard } from '../artifacts/InfoRequestCard';
import { PlanCard } from '../artifacts/PlanCard';
import { ApprovalCard } from '../artifacts/ApprovalCard';
import { CompletionCard } from '../artifacts/CompletionCard';
import { Volume2 } from 'lucide-react';

interface AssistantMessageProps {
  message: ChatMessage;
  assistantState?: AssistantState;
  onChoiceSelect?: (choice: string) => void;
  onInfoSubmit?: (val: string) => void;
  onApproveAction?: (approved: boolean) => void;
  onSpeakText?: (text: string) => void;
  onViewTask?: () => void;
}

export const AssistantMessage: React.FC<AssistantMessageProps> = ({
  message,
  assistantState = 'idle',
  onChoiceSelect,
  onInfoSubmit,
  onApproveAction,
  onSpeakText,
  onViewTask,
}) => {
  return (
    <div className="flex items-start gap-3 my-4 select-text max-w-full">
      {/* Small BolSeva Orb Avatar */}
      <div className="mt-1 shrink-0">
        <BolSevaOrb state={assistantState} size="sm" />
      </div>

      <div className="flex-1 min-w-0">
        {/* Main Message Card */}
        <div className="bg-cream-card border border-sand-border rounded-2xl rounded-tl-sm p-4 shadow-subtle max-w-[95%] sm:max-w-xl">
          <div className="flex items-start justify-between gap-2">
            <p className="text-charcoal text-lg leading-relaxed font-normal whitespace-pre-wrap">
              {message.text}
            </p>

            {onSpeakText && (
              <button
                onClick={() => onSpeakText(message.text)}
                className="p-1.5 text-warm-gray hover:text-primary-red hover:bg-sandal-bg rounded-lg transition-colors shrink-0"
                title="Listen to this message"
                aria-label="Listen to this message"
              >
                <Volume2 className="w-4 h-4" />
              </button>
            )}
          </div>

          {/* Quick Choice Buttons */}
          {message.choices && message.choices.length > 0 && (
            <div className="flex flex-wrap gap-2 mt-3 pt-3 border-t border-sand-border/50">
              {message.choices.map((choice, i) => (
                <button
                  key={i}
                  type="button"
                  onClick={() => onChoiceSelect?.(choice)}
                  className="px-3.5 py-1.5 rounded-full border border-sand-border bg-sandal-bg/60 text-charcoal text-base font-medium hover:bg-primary-red hover:text-white hover:border-primary-red transition-all shadow-sm active:scale-95"
                >
                  {choice}
                </button>
              ))}
            </div>
          )}

          {/* Timestamp */}
          <div className="flex items-center justify-end mt-2">
            <span className="text-[11px] text-warm-gray">{message.timestamp}</span>
          </div>
        </div>

        {/* Embedded Artifacts */}
        {message.artifacts && message.artifacts.length > 0 && (
          <div className="mt-2 space-y-2">
            {message.artifacts.map((artifact) => {
              switch (artifact.type) {
                case 'research':
                  return <SourceCard key={artifact.id} artifact={artifact} />;
                case 'link':
                  return <LinkCard key={artifact.id} artifact={artifact} />;
                case 'image':
                  return <ImageArtifact key={artifact.id} artifact={artifact} />;
                case 'upload':
                  return <FileUploadCard key={artifact.id} artifact={artifact} />;
                case 'info_request':
                  return (
                    <InfoRequestCard
                      key={artifact.id}
                      artifact={artifact}
                      onSubmit={(val) => onInfoSubmit?.(val)}
                    />
                  );
                case 'plan':
                  return <PlanCard key={artifact.id} artifact={artifact} />;
                case 'approval':
                  return (
                    <ApprovalCard
                      key={artifact.id}
                      artifact={artifact}
                      onApprove={(appr) => onApproveAction?.(appr)}
                    />
                  );
                case 'completion':
                  return (
                    <CompletionCard
                      key={artifact.id}
                      artifact={artifact}
                      onViewTask={onViewTask}
                    />
                  );
                default:
                  return null;
              }
            })}
          </div>
        )}
      </div>
    </div>
  );
};
