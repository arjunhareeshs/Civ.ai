import React, { useState } from 'react';
import { CompletionArtifact } from '../../types/artifacts';
import { IconCheckCircle } from '../icons/Vectors';
import { Copy, Check, Calendar, ArrowRight } from 'lucide-react';

interface CompletionCardProps {
  artifact: CompletionArtifact;
  onViewTask?: () => void;
}

export const CompletionCard: React.FC<CompletionCardProps> = ({ artifact, onViewTask }) => {
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    navigator.clipboard.writeText(artifact.referenceNumber);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="my-3 bg-calm-green-light/80 border-2 border-calm-green rounded-2xl p-4 sm:p-5 shadow-elevated max-w-lg">
      <div className="flex items-center gap-2 text-calm-green font-bold text-xs tracking-wider uppercase mb-1">
        <IconCheckCircle className="w-4 h-4" />
        <span>Service Completed</span>
      </div>

      <h3 className="text-xl font-bold text-charcoal leading-snug">{artifact.title}</h3>
      <p className="text-warm-gray text-sm mt-1 leading-relaxed">{artifact.summary}</p>

      {/* Reference Number Box */}
      <div className="my-3.5 p-3.5 rounded-xl bg-white border border-calm-green/30 flex items-center justify-between">
        <div>
          <span className="text-[11px] text-warm-gray font-medium block">Acknowledgement / Ref No.</span>
          <span className="font-mono text-xl font-bold text-charcoal tracking-wider">
            {artifact.referenceNumber}
          </span>
        </div>

        <button
          onClick={handleCopy}
          className="p-2 rounded-lg border border-sand-border bg-sandal-bg/60 text-charcoal hover:bg-calm-green hover:text-white transition-all shadow-sm flex items-center gap-1.5 text-xs font-semibold"
          title="Copy reference number"
        >
          {copied ? (
            <>
              <Check className="w-3.5 h-3.5 text-calm-green" />
              <span>Copied</span>
            </>
          ) : (
            <>
              <Copy className="w-3.5 h-3.5" />
              <span>Copy</span>
            </>
          )}
        </button>
      </div>

      {/* Follow-up reminder if set */}
      {artifact.followUpDate && (
        <div className="flex items-center gap-2 text-xs text-warm-gray mb-3 bg-white/70 p-2.5 rounded-xl border border-sand-border">
          <Calendar className="w-3.5 h-3.5 text-primary-red shrink-0" />
          <span>
            Follow-up: <strong>{artifact.followUpDate}</strong>
          </span>
        </div>
      )}

      {/* Next Steps List */}
      {artifact.nextSteps && artifact.nextSteps.length > 0 && (
        <div className="mt-3 pt-2.5 border-t border-calm-green/20">
          <ul className="space-y-1 text-xs sm:text-sm text-warm-gray">
            {artifact.nextSteps.map((step, idx) => (
              <li key={idx} className="flex items-start gap-2">
                <span className="w-1.5 h-1.5 rounded-full bg-calm-green mt-2 shrink-0" />
                <span>{step}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {onViewTask && (
        <button
          onClick={onViewTask}
          className="mt-3.5 w-full py-2 rounded-xl bg-white border border-sand-border text-charcoal font-semibold text-sm hover:bg-sandal-bg transition-all shadow-sm flex items-center justify-center gap-1.5 active:scale-98"
        >
          <span>View in My Tasks</span>
          <ArrowRight className="w-4 h-4 text-warm-gray" />
        </button>
      )}
    </div>
  );
};
