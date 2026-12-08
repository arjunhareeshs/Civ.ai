import React, { useState, useRef } from 'react';
import { IconMic, IconMicOff, IconSend, IconPlus } from '../icons/Vectors';
import { VoiceWaveform } from '../assistant/VoiceWaveform';

interface MessageComposerProps {
  onSend: (text: string) => void;
  isListening: boolean;
  transcriptPartial?: string;
  audioLevel?: number;
  onToggleListening: () => void;
  onFileUpload?: (file: File) => void;
  disabled?: boolean;
}

export const MessageComposer: React.FC<MessageComposerProps> = ({
  onSend,
  isListening,
  transcriptPartial = '',
  audioLevel = 0.3,
  onToggleListening,
  onFileUpload,
  disabled = false,
}) => {
  const [text, setText] = useState('');
  const fileInputRef = useRef<HTMLInputElement>(null);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (text.trim() && !disabled) {
      onSend(text.trim());
      setText('');
    }
  };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file && onFileUpload) {
      onFileUpload(file);
    }
  };

  return (
    <div className="bg-cream-card/95 backdrop-blur-md border-t border-sand-border p-3 sm:p-4 shrink-0">
      <div className="max-w-3xl mx-auto">
        {/* Live Transcription Banner */}
        {isListening && (
          <div className="mb-2.5 p-3 rounded-xl bg-primary-red-light border border-primary-red/30 flex items-center justify-between gap-3 animate-fade-in">
            <div className="flex items-center gap-2">
              <VoiceWaveform isActive={true} audioLevel={audioLevel} barsCount={5} />
              <span className="text-sm font-semibold text-primary-red">Listening...</span>
            </div>
            <p className="text-base text-charcoal font-medium truncate flex-1 text-right">
              {transcriptPartial || 'Speak naturally now...'}
            </p>
          </div>
        )}

        <form onSubmit={handleSubmit} className="flex items-center gap-2 sm:gap-3">
          {/* Attachment Button */}
          <input
            type="file"
            ref={fileInputRef}
            onChange={handleFileChange}
            className="hidden"
            accept="image/jpeg,image/png,image/webp,application/pdf"
          />
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            disabled={disabled}
            className="p-3 rounded-full text-warm-gray hover:text-charcoal hover:bg-sandal-bg transition-all shrink-0 active:scale-95 disabled:opacity-40"
            title="Attach document or bill"
            aria-label="Attach document or bill"
          >
            <IconPlus className="w-5 h-5" />
          </button>

          {/* Text Input */}
          <div className="flex-1 relative">
            <input
              type="text"
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="Type or speak your reply…"
              disabled={disabled}
              className="w-full px-4 py-3 text-lg rounded-2xl bg-sandal-bg/40 border border-sand-border text-charcoal placeholder:text-warm-gray/60 focus:outline-none focus:ring-2 focus:ring-primary-red/30 focus:border-primary-red/40 transition-all font-normal"
            />
          </div>

          {/* Large Primary Microphone Button */}
          <button
            type="button"
            onClick={onToggleListening}
            disabled={disabled}
            className={`p-3.5 sm:p-4 rounded-full transition-all shrink-0 shadow-md active:scale-95 flex items-center justify-center ${
              isListening
                ? 'bg-primary-red text-white ring-4 ring-primary-red/30 animate-pulse'
                : 'bg-primary-red text-white hover:bg-primary-red-hover hover:shadow-lg'
            }`}
            title={isListening ? 'Stop listening' : 'Speak your request'}
            aria-label={isListening ? 'Stop listening' : 'Speak your request'}
          >
            {isListening ? <IconMicOff className="w-6 h-6" /> : <IconMic className="w-6 h-6" />}
          </button>

          {/* Send Button */}
          <button
            type="submit"
            disabled={!text.trim() || disabled}
            className="p-3.5 rounded-full bg-sandal-bg border border-sand-border text-charcoal hover:bg-primary-red hover:text-white hover:border-primary-red transition-all shrink-0 shadow-sm active:scale-95 disabled:opacity-30 disabled:hover:bg-sandal-bg disabled:hover:text-charcoal disabled:cursor-not-allowed"
            title="Send message"
            aria-label="Send message"
          >
            <IconSend className="w-5 h-5" />
          </button>
        </form>
      </div>
    </div>
  );
};
