import React from 'react';
import { ApprovalArtifact } from '../../types/artifacts';
import { IconShield, IconCheckCircle, IconGlobe } from '../icons/Vectors';
import { Check, X, Lock } from 'lucide-react';

interface ApprovalCardProps {
  artifact: ApprovalArtifact;
  onApprove: (approved: boolean) => void;
}

export const ApprovalCard: React.FC<ApprovalCardProps> = ({ artifact, onApprove }) => {
  const isPending = artifact.status === 'pending';

  return (
    <div className="my-3 bg-soft-amber-light/70 border-2 border-soft-amber rounded-2xl p-4 sm:p-5 shadow-elevated max-w-lg select-none">
      {/* Header */}
      <div className="flex items-center gap-2 text-soft-amber font-bold text-xs tracking-wider uppercase mb-1.5">
        <IconShield className="w-4 h-4 shrink-0" />
        <span>Your Approval Required</span>
      </div>

      <h3 className="text-xl font-bold text-charcoal leading-snug">{artifact.title}</h3>
      <p className="text-warm-gray text-sm mt-1 leading-relaxed">{artifact.actionSummary}</p>

      {/* Payment Highlight if applicable */}
      {artifact.amount && (
        <div className="my-3 p-3 rounded-xl bg-white border border-soft-amber/40 flex items-center justify-between">
          <span className="text-xs font-semibold text-warm-gray">Total Amount to Pay</span>
          <span className="text-xl font-bold text-charcoal">{artifact.amount}</span>
        </div>
      )}

      {/* Target Official Portal */}
      <div className="mt-2.5 flex items-center gap-2 text-xs text-warm-gray bg-white/80 p-2.5 rounded-xl border border-sand-border">
        <IconGlobe className="w-4 h-4 text-primary-red shrink-0" />
        <span className="font-semibold text-charcoal truncate">{artifact.website}</span>
        {artifact.isOfficialSite && (
          <span className="ml-auto text-[11px] font-semibold text-calm-green bg-calm-green/10 px-2 py-0.5 rounded-full">
            Official Portal
          </span>
        )}
      </div>

      {/* Shared Data Preview (Masked for safety) */}
      {artifact.dataShared && artifact.dataShared.length > 0 && (
        <div className="mt-2.5 space-y-1.5 bg-white/60 p-3 rounded-xl border border-sand-border/70">
          <span className="text-xs font-semibold text-warm-gray block mb-1">Details being submitted:</span>
          {artifact.dataShared.map((d, i) => (
            <div key={i} className="flex items-center justify-between text-xs sm:text-sm">
              <span className="text-warm-gray">{d.label}</span>
              <span className="font-mono font-medium text-charcoal flex items-center gap-1">
                {d.isMasked && <Lock className="w-3 h-3 text-warm-gray" />}
                {d.value}
              </span>
            </div>
          ))}
        </div>
      )}

      {/* Approval Actions */}
      {isPending ? (
        <div className="mt-4 grid grid-cols-2 gap-3 pt-1">
          <button
            type="button"
            onClick={() => onApprove(false)}
            className="px-4 py-2.5 rounded-xl border border-sand-border bg-white text-charcoal font-semibold text-sm hover:bg-sandal-bg transition-all active:scale-95 flex items-center justify-center gap-1.5 shadow-sm"
          >
            <X className="w-4 h-4 text-warm-gray" />
            <span>Not now</span>
          </button>

          <button
            type="button"
            onClick={() => onApprove(true)}
            className="px-4 py-2.5 rounded-xl bg-calm-green text-white font-semibold text-sm hover:opacity-95 transition-all active:scale-95 flex items-center justify-center gap-1.5 shadow-md"
          >
            <Check className="w-4 h-4" />
            <span>Yes, proceed</span>
          </button>
        </div>
      ) : (
        <div className="mt-3 pt-2 text-center">
          <span
            className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-semibold ${
              artifact.status === 'approved'
                ? 'bg-calm-green/15 text-calm-green'
                : 'bg-primary-red/15 text-primary-red'
            }`}
          >
            {artifact.status === 'approved' ? (
              <>
                <IconCheckCircle className="w-3.5 h-3.5 text-calm-green" />
                Approved by you
              </>
            ) : (
              <>
                <X className="w-3.5 h-3.5" />
                Declined
              </>
            )}
          </span>
        </div>
      )}
    </div>
  );
};
