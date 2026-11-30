import React from 'react';
import { AssistantState, SupportedLanguage } from '../../types/conversation';
import { VoiceWaveform } from './VoiceWaveform';

interface AssistantStatusProps {
  state: AssistantState;
  lang: SupportedLanguage;
  customText?: string;
  audioLevel?: number;
  className?: string;
}

export const AssistantStatus: React.FC<AssistantStatusProps> = ({
  state,
  lang,
  customText,
  audioLevel = 0.3,
  className = '',
}) => {
  const getStatusText = () => {
    if (customText) return customText;

    if (lang === 'ta') {
      switch (state) {
        case 'listening':
          return 'நான் கேட்கிறேன், பேசுங்கள்...';
        case 'thinking':
          return 'யோசிக்கிறேன்...';
        case 'speaking':
          return 'பதில் சொல்கிறேன்...';
        case 'working':
          return 'அரசு இணையதளத்தில் பார்க்கிறேன்...';
        case 'waiting_approval':
          return 'உங்கள் அனுமதி தேவைப்படுகிறது...';
        case 'completed':
          return 'பணி வெற்றிகரமாக முடிந்தது';
        case 'error':
          return 'மீண்டும் முயற்சி செய்கிறேன்...';
        default:
          return 'உதவ காத்திருக்கிறேன்';
      }
    }

    switch (state) {
      case 'listening':
        return 'Listening to you...';
      case 'thinking':
        return 'Checking official details...';
      case 'speaking':
        return 'Speaking...';
      case 'working':
        return 'Navigating government portal...';
      case 'waiting_approval':
        return 'Waiting for your approval...';
      case 'completed':
        return 'Task completed';
      case 'error':
        return 'Let’s try that again';
      default:
        return 'Ready to assist';
    }
  };

  return (
    <div className={`flex items-center gap-2 text-warm-gray text-base font-medium select-none ${className}`}>
      {(state === 'listening' || state === 'speaking') && (
        <VoiceWaveform isActive={true} audioLevel={audioLevel} barsCount={4} />
      )}
      {state === 'thinking' && (
        <span className="w-2.5 h-2.5 rounded-full bg-primary-red animate-pulse" />
      )}
      {state === 'waiting_approval' && (
        <span className="w-2.5 h-2.5 rounded-full bg-soft-amber animate-pulse" />
      )}
      {state === 'completed' && (
        <span className="w-2.5 h-2.5 rounded-full bg-calm-green" />
      )}
      <span>{getStatusText()}</span>
    </div>
  );
};
