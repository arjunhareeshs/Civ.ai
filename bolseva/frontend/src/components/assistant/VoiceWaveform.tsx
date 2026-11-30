import React from 'react';

interface VoiceWaveformProps {
  isActive: boolean;
  audioLevel?: number; // 0 to 1
  barsCount?: number;
  className?: string;
}

export const VoiceWaveform: React.FC<VoiceWaveformProps> = ({
  isActive,
  audioLevel = 0.3,
  barsCount = 5,
  className = '',
}) => {
  return (
    <div className={`flex items-center gap-1.5 h-6 ${className}`} aria-hidden="true">
      {Array.from({ length: barsCount }).map((_, i) => {
        // Vary heights naturally
        const centerDistance = Math.abs(i - Math.floor(barsCount / 2));
        const factor = 1 - centerDistance * 0.22;
        const baseHeight = isActive ? Math.max(6, Math.min(24, 6 + audioLevel * 20 * factor)) : 4;
        
        return (
          <span
            key={i}
            className="w-1 bg-primary-red/80 rounded-full transition-all duration-150"
            style={{
              height: `${baseHeight}px`,
              opacity: isActive ? 0.7 + (i % 2 === 0 ? 0.3 : 0.1) : 0.3,
            }}
          />
        );
      })}
    </div>
  );
};
