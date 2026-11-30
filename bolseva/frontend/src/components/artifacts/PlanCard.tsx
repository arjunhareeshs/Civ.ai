import React from 'react';
import { CheckCircle2, Circle, Clock } from 'lucide-react';
import { PlanArtifact } from '../../types/artifacts';

interface PlanCardProps {
  artifact: PlanArtifact;
}

export const PlanCard: React.FC<PlanCardProps> = ({ artifact }) => {
  return (
    <div className="my-3 bg-cream-card border border-sand-border rounded-card p-4 shadow-subtle max-w-lg">
      <div className="flex items-center justify-between mb-3">
        <h4 className="font-semibold text-charcoal text-base">{artifact.title || 'How we will do this'}</h4>
        <span className="text-xs text-warm-gray font-medium">Step by step</span>
      </div>

      <div className="space-y-2.5">
        {artifact.steps.map((step, index) => {
          const isDone = step.status === 'done';
          const isInProgress = step.status === 'in_progress';

          return (
            <div
              key={step.id || index}
              className={`flex items-start gap-3 p-2.5 rounded-xl transition-colors ${
                isInProgress ? 'bg-sandal-bg/80 border border-primary-red/20' : 'bg-transparent'
              }`}
            >
              <div className="mt-0.5 shrink-0">
                {isDone ? (
                  <CheckCircle2 className="w-5 h-5 text-calm-green" />
                ) : isInProgress ? (
                  <Clock className="w-5 h-5 text-primary-red animate-pulse" />
                ) : (
                  <Circle className="w-5 h-5 text-sand-border" />
                )}
              </div>

              <div className="flex-1 min-w-0">
                <p
                  className={`text-base leading-snug font-medium ${
                    isDone
                      ? 'line-through text-warm-gray'
                      : isInProgress
                      ? 'text-charcoal font-semibold'
                      : 'text-warm-gray'
                  }`}
                >
                  {step.title}
                </p>
                {step.description && (
                  <p className="text-xs text-warm-gray mt-0.5 leading-relaxed">{step.description}</p>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
};
