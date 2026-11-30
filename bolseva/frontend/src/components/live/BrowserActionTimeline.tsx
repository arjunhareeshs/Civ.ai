import React from 'react';
import { CheckCircle2, Clock, Circle } from 'lucide-react';
import { BrowserAction } from '../../types/browser';

interface BrowserActionTimelineProps {
  actions: BrowserAction[];
  currentAction?: string;
}

export const BrowserActionTimeline: React.FC<BrowserActionTimelineProps> = ({
  actions,
  currentAction,
}) => {
  return (
    <div className="space-y-2 py-2">
      {actions.map((act) => (
        <div key={act.id} className="flex items-center gap-2.5 text-sm">
          {act.status === 'done' ? (
            <CheckCircle2 className="w-4 h-4 text-calm-green shrink-0" />
          ) : act.status === 'active' ? (
            <Clock className="w-4 h-4 text-primary-red shrink-0 animate-pulse" />
          ) : (
            <Circle className="w-4 h-4 text-sand-border shrink-0" />
          )}

          <span
            className={`font-medium truncate ${
              act.status === 'done'
                ? 'line-through text-warm-gray'
                : act.status === 'active'
                ? 'text-charcoal font-semibold'
                : 'text-warm-gray'
            }`}
          >
            {act.title}
          </span>
        </div>
      ))}

      {currentAction && !actions.some((a) => a.title === currentAction) && (
        <div className="flex items-center gap-2.5 text-sm">
          <Clock className="w-4 h-4 text-primary-red shrink-0 animate-pulse" />
          <span className="font-semibold text-charcoal">{currentAction}</span>
        </div>
      )}
    </div>
  );
};
