import React from 'react';
import { FileText, ShieldCheck, Check, Trash2, Loader2, AlertCircle } from 'lucide-react';
import { FileUploadArtifact } from '../../types/artifacts';

interface FileUploadCardProps {
  artifact: FileUploadArtifact;
  onRemove?: () => void;
}

export const FileUploadCard: React.FC<FileUploadCardProps> = ({ artifact, onRemove }) => {
  return (
    <div className="my-3 bg-cream-card border border-sand-border rounded-card p-4 shadow-subtle max-w-md">
      <div className="flex items-start gap-3">
        <div className="p-3 rounded-xl bg-sandal-bg text-primary-red shrink-0">
          <FileText className="w-6 h-6" />
        </div>

        <div className="flex-1 min-w-0">
          <div className="flex items-center justify-between gap-2">
            <h4 className="font-semibold text-charcoal text-base truncate">{artifact.fileName}</h4>
            {onRemove && (
              <button
                onClick={onRemove}
                className="text-warm-gray hover:text-primary-red p-1 rounded transition-colors"
                title="Remove file"
                aria-label="Remove file"
              >
                <Trash2 className="w-4 h-4" />
              </button>
            )}
          </div>

          <div className="flex items-center gap-2 mt-1">
            <span className="text-xs uppercase text-warm-gray font-mono">{artifact.fileType}</span>
            {artifact.fileSize && (
              <>
                <span className="text-xs text-warm-gray">•</span>
                <span className="text-xs text-warm-gray">{artifact.fileSize}</span>
              </>
            )}

            {artifact.status === 'ready' && (
              <span className="inline-flex items-center gap-1 text-xs text-calm-green font-medium ml-auto">
                <Check className="w-3.5 h-3.5" />
                Uploaded
              </span>
            )}
            {artifact.status === 'uploading' && (
              <span className="inline-flex items-center gap-1 text-xs text-warm-gray font-medium ml-auto">
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                Encrypting...
              </span>
            )}
            {artifact.status === 'failed' && (
              <span className="inline-flex items-center gap-1 text-xs text-primary-red font-medium ml-auto">
                <AlertCircle className="w-3.5 h-3.5" />
                Failed
              </span>
            )}
          </div>

          {/* Privacy Note */}
          <div className="mt-3 pt-2.5 border-t border-sand-border/60 flex items-start gap-2 text-xs text-warm-gray">
            <ShieldCheck className="w-4 h-4 text-calm-green shrink-0 mt-0.5" />
            <p className="leading-snug">
              {artifact.privacyNote ||
                'Encrypted in your secure local vault. Sensitive numbers are automatically masked.'}
            </p>
          </div>
        </div>
      </div>
    </div>
  );
};
