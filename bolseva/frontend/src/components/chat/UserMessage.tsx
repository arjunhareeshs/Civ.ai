import React from 'react';
import { ChatMessage } from '../../types/conversation';

interface UserMessageProps {
  message: ChatMessage;
}

export const UserMessage: React.FC<UserMessageProps> = ({ message }) => {
  return (
    <div className="flex justify-end my-3 select-text">
      <div className="max-w-[85%] sm:max-w-md bg-primary-red-light border border-primary-red/25 rounded-2xl rounded-tr-sm px-4 py-3 shadow-subtle">
        <p className="text-charcoal text-lg leading-relaxed font-normal">{message.text}</p>
        <div className="flex items-center justify-end gap-1 mt-1">
          <span className="text-[11px] text-warm-gray">{message.timestamp}</span>
        </div>
      </div>
    </div>
  );
};
