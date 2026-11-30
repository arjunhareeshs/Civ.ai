import React from 'react';
import { AssistantState } from '../../types/conversation';

interface BolSevaOrbProps {
  state: AssistantState;
  size?: 'sm' | 'md' | 'lg' | 'hero';
  audioLevel?: number; // 0 to 1
  className?: string;
  onClick?: () => void;
}

export const BolSevaOrb: React.FC<BolSevaOrbProps> = ({
  state,
  size = 'md',
  audioLevel = 0,
  className = '',
  onClick,
}) => {
  // Dimensions per size
  const sizeMap = {
    sm: { container: 'w-8 h-8', ball: 'w-6 h-6', halo: 'w-8 h-8' },
    md: { container: 'w-12 h-12', ball: 'w-9 h-9', halo: 'w-12 h-12' },
    lg: { container: 'w-24 h-24', ball: 'w-16 h-16', halo: 'w-24 h-24' },
    hero: { container: 'w-48 h-48', ball: 'w-32 h-32', halo: 'w-48 h-48' },
  };

  const { container, ball, halo } = sizeMap[size];

  // Dynamic halo scaling based on audio level or state
  const haloScale =
    state === 'listening'
      ? Math.max(1.15, 1.1 + audioLevel * 0.4)
      : state === 'speaking'
      ? Math.max(1.1, 1.05 + audioLevel * 0.3)
      : 1;

  return (
    <div
      onClick={onClick}
      role={onClick ? 'button' : undefined}
      aria-label={`BolSeva Assistant: ${state}`}
      className={`relative flex items-center justify-center select-none cursor-default ${container} ${className}`}
    >
      {/* Outer Halo Rings */}
      <div
        className={`absolute rounded-full transition-all duration-300 pointer-events-none ${halo} ${
          state === 'idle'
            ? 'bg-primary-red/10 animate-breathe'
            : state === 'listening'
            ? 'bg-primary-red/20 ring-4 ring-primary-red/30'
            : state === 'thinking'
            ? 'bg-subtle-sandal/60 ring-2 ring-primary-red/25 animate-spin-slow'
            : state === 'speaking'
            ? 'bg-primary-red/25 ring-2 ring-primary-red/40 animate-pulse'
            : state === 'working'
            ? 'bg-primary-red/15 ring-2 ring-primary-red/20'
            : state === 'waiting_approval'
            ? 'bg-soft-amber/20 ring-4 ring-soft-amber/40'
            : state === 'completed'
            ? 'bg-calm-green/25 ring-4 ring-calm-green/40'
            : 'bg-primary-red/20 ring-2 ring-primary-red/50 animate-pulse'
        }`}
        style={{
          transform: `scale(${haloScale})`,
        }}
      />

      {/* Orbiting particle for thinking state */}
      {state === 'thinking' && (
        <div className="absolute inset-0 animate-spin" style={{ animationDuration: '3s' }}>
          <div className="w-2.5 h-2.5 bg-cream-card rounded-full shadow-md ml-auto mr-1 mt-1 border border-primary-red/20" />
        </div>
      )}

      {/* Waveform radiating ring for listening/speaking */}
      {(state === 'listening' || state === 'speaking') && (
        <div
          className="absolute inset-0 rounded-full border border-primary-red/30 animate-ping opacity-60 pointer-events-none"
          style={{ animationDuration: state === 'listening' ? '2s' : '1.2s' }}
        />
      )}

      {/* Core Sphere */}
      <div
        className={`relative rounded-full shadow-orb transition-all duration-500 overflow-hidden flex items-center justify-center ${ball} ${
          state === 'idle'
            ? 'animate-float'
            : state === 'speaking'
            ? 'scale-105'
            : state === 'waiting_approval'
            ? 'scale-95 ring-2 ring-soft-amber'
            : state === 'completed'
            ? 'ring-2 ring-calm-green scale-100'
            : ''
        }`}
        style={{
          background:
            state === 'waiting_approval'
              ? 'radial-gradient(circle at 35% 30%, #F5DCA8 0%, #D88E3E 55%, #A2621C 100%)'
              : state === 'completed'
              ? 'radial-gradient(circle at 35% 30%, #BFE7D5 0%, #4F8B70 60%, #2E5A47 100%)'
              : 'radial-gradient(circle at 35% 30%, #FBF1EA 0%, #DE7171 42%, #C85C5C 70%, #9E3E3E 100%)',
        }}
      >
        {/* Subtle Cream Specular Highlight */}
        <div className="absolute top-[12%] left-[18%] w-[38%] h-[32%] rounded-full bg-gradient-to-br from-white/70 via-cream-card/30 to-transparent blur-[1px]" />

        {/* Ambient bottom bounce light */}
        <div className="absolute bottom-[8%] right-[15%] w-[40%] h-[30%] rounded-full bg-cream-card/15 blur-[2px]" />

        {/* Working Active Indicator (small badge when browsing) */}
        {state === 'working' && (
          <span className="absolute bottom-1 right-1 w-2.5 h-2.5 bg-cream-card border border-primary-red rounded-full animate-ping" />
        )}
      </div>
    </div>
  );
};
