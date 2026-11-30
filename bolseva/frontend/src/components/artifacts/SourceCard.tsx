import React from 'react';
import { ResearchArtifact } from '../../types/artifacts';
import { IconCheckCircle, IconExternal } from '../icons/Vectors';

interface SourceCardProps {
  artifact: ResearchArtifact;
}

export const SourceCard: React.FC<SourceCardProps> = ({ artifact }) => {
  return (
    <div className="my-2 bg-cream-card border border-sand-border rounded-xl p-3.5 shadow-subtle max-w-lg">
      <div className="flex items-center gap-2 mb-2">
        <span className="text-xs font-semibold uppercase tracking-wider text-warm-gray">Official Sources</span>
      </div>

      <div className="space-y-2">
        {artifact.sources.map((source, index) => (
          <div
            key={index}
            className="p-3 rounded-lg bg-sandal-bg/40 border border-sand-border/70 hover:border-sand-border transition-colors"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2">
                  <h4 className="font-semibold text-charcoal text-base leading-snug truncate">{source.title}</h4>
                  {source.isOfficial && (
                    <span className="inline-flex items-center gap-1 text-[11px] px-2 py-0.5 rounded-full bg-calm-green/10 text-calm-green font-medium shrink-0">
                      <IconCheckCircle className="w-3 h-3" />
                      .gov.in
                    </span>
                  )}
                </div>
                <p className="text-warm-gray text-xs mt-1 leading-relaxed line-clamp-2">{source.summary}</p>
                <span className="text-[11px] text-warm-gray/70 mt-1 block font-mono">{source.domain}</span>
              </div>

              <a
                href={source.url}
                target="_blank"
                rel="noopener noreferrer"
                className="shrink-0 p-1.5 text-primary-red hover:bg-primary-red/10 rounded-lg transition-colors"
                title="Open official site"
                aria-label={`Open ${source.title}`}
              >
                <IconExternal className="w-4 h-4" />
              </a>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
};
