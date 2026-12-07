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
    hero: { container: 'w-36 h-36 sm:w-48 sm:h-48', ball: 'w-24 h-24 sm:w-32 sm:h-32', halo: 'w-36 h-36 sm:w-48 sm:h-48' },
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
      {/* A quiet status field; it expands only when there is a live voice state. */}
      <div
        className={`absolute rounded-full border transition-[transform,background-color,border-color] duration-300 pointer-events-none ${halo} ${
          state === 'idle'
            ? 'bg-primary-red/10 border-primary-red/20'
            : state === 'listening'
            ? 'bg-primary-red/15 border-primary-red/50'
            : state === 'thinking'
            ? 'bg-subtle-sandal/60 border-primary-red/30'
            : state === 'speaking'
            ? 'bg-primary-red/20 border-primary-red/50'
            : state === 'working'
            ? 'bg-primary-red/15 border-primary-red/30'
            : state === 'waiting_approval'
            ? 'bg-soft-amber/20 border-soft-amber/50'
            : state === 'completed'
            ? 'bg-calm-green/20 border-calm-green/50'
            : 'bg-primary-red/20 border-primary-red/50'
        }`}
        style={{
          transform: `scale(${haloScale})`,
        }}
      />

      {/* Core mark */}
      <div
        className={`relative rounded-full shadow-orb transition-[transform,background-color,border-color] duration-300 overflow-hidden flex items-center justify-center border ${ball} ${
          state === 'idle'
            ? 'bg-primary-red border-primary-red'
            : state === 'speaking'
            ? 'bg-primary-red border-primary-red scale-105'
            : state === 'waiting_approval'
            ? 'bg-soft-amber border-soft-amber scale-95'
            : state === 'completed'
            ? 'bg-calm-green border-calm-green scale-100'
            : 'bg-primary-red border-primary-red'
        }`}
      >
        <span className="h-1/3 w-1/3 rounded-full border border-white/60 bg-cream-card/75" />
        {state === 'working' && (
          <span className="absolute bottom-1 right-1 w-2.5 h-2.5 bg-cream-card border border-primary-red rounded-full" />
        )}
      </div>
    </div>
  );
};
