import React, { useState } from 'react';
import { HelpCircle, Mic, ArrowRight } from 'lucide-react';
import { InfoRequestArtifact } from '../../types/artifacts';

interface InfoRequestCardProps {
  artifact: InfoRequestArtifact;
  onSubmit: (val: string) => void;
  onVoiceTrigger?: () => void;
}

export const InfoRequestCard: React.FC<InfoRequestCardProps> = ({
  artifact,
  onSubmit,
  onVoiceTrigger,
}) => {
  const [value, setValue] = useState(artifact.currentValue || '');

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (value.trim()) {
      onSubmit(value.trim());
    }
  };

  return (
    <div className="my-3 bg-cream-card border-2 border-primary-red/25 rounded-card p-4 shadow-subtle max-w-lg">
      <div className="flex items-center gap-2 mb-2 text-primary-red">
        <HelpCircle className="w-5 h-5 shrink-0" />
        <span className="text-xs font-bold uppercase tracking-wider">Required Detail</span>
      </div>

      <h4 className="font-semibold text-charcoal text-lg leading-snug">{artifact.prompt}</h4>

      {artifact.example && (
        <p className="text-xs text-warm-gray mt-1">
          Example: <span className="font-mono bg-sandal-bg/70 px-1.5 py-0.5 rounded text-charcoal">{artifact.example}</span>
        </p>
      )}

      {/* Choice Buttons if applicable */}
      {artifact.choices && artifact.choices.length > 0 ? (
        <div className="flex flex-wrap gap-2 mt-4">
          {artifact.choices.map((choice, i) => (
            <button
              key={i}
              type="button"
              onClick={() => onSubmit(choice)}
              className="px-4 py-2 rounded-xl border border-sand-border bg-sandal-bg/40 text-charcoal font-medium text-base hover:bg-primary-red hover:text-white hover:border-primary-red transition-all shadow-sm active:scale-95"
            >
              {choice}
            </button>
          ))}
        </div>
      ) : (
        <form onSubmit={handleSubmit} className="mt-4 flex items-center gap-2">
          <input
            type={artifact.kind === 'number' ? 'tel' : 'text'}
            value={value}
            onChange={(e) => setValue(e.target.value)}
            placeholder={artifact.example || 'Type your answer...'}
            className="flex-1 px-3.5 py-2.5 rounded-xl border border-sand-border bg-white text-charcoal font-medium text-base focus:outline-none focus:ring-2 focus:ring-primary-red/30 transition-all placeholder:text-warm-gray/60"
            autoFocus
          />

          {onVoiceTrigger && (
            <button
              type="button"
              onClick={onVoiceTrigger}
              className="p-2.5 rounded-xl border border-sand-border bg-sandal-bg text-primary-red hover:bg-primary-red hover:text-white transition-all shadow-sm shrink-0"
              title="Speak your answer"
              aria-label="Speak your answer"
            >
              <Mic className="w-5 h-5" />
            </button>
          )}

          <button
            type="submit"
            disabled={!value.trim()}
            className="px-4 py-2.5 rounded-xl bg-primary-red text-white font-medium text-base hover:bg-primary-red-hover disabled:opacity-40 disabled:cursor-not-allowed transition-all shadow-sm shrink-0 flex items-center gap-1 active:scale-95"
          >
            <span>Save</span>
            <ArrowRight className="w-4 h-4" />
          </button>
        </form>
      )}
    </div>
  );
};
