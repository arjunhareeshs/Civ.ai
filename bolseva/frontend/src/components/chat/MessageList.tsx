import React, { useEffect, useRef } from 'react';
import { ChatMessage, AssistantState } from '../../types/conversation';
import { UserMessage } from './UserMessage';
import { AssistantMessage } from './AssistantMessage';

interface MessageListProps {
  messages: ChatMessage[];
  assistantState: AssistantState;
  onChoiceSelect?: (choice: string) => void;
  onInfoSubmit?: (val: string) => void;
  onApproveAction?: (approved: boolean) => void;
  onSpeakText?: (text: string) => void;
  onViewTask?: () => void;
}

export const MessageList: React.FC<MessageListProps> = ({
  messages,
  assistantState,
  onChoiceSelect,
  onInfoSubmit,
  onApproveAction,
  onSpeakText,
  onViewTask,
}) => {
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, assistantState]);

  return (
    <div className="flex-1 overflow-y-auto px-4 py-4 space-y-4">
      {messages.map((message) => {
        if (message.role === 'user') {
          return <UserMessage key={message.id} message={message} />;
        }
        return (
          <AssistantMessage
            key={message.id}
            message={message}
            assistantState={assistantState}
            onChoiceSelect={onChoiceSelect}
            onInfoSubmit={onInfoSubmit}
            onApproveAction={onApproveAction}
            onSpeakText={onSpeakText}
            onViewTask={onViewTask}
          />
        );
      })}
      <div ref={bottomRef} />
    </div>
  );
};
