import React from 'react';
import { ExternalLink, Globe } from 'lucide-react';
import { LinkArtifact } from '../../types/artifacts';

interface LinkCardProps {
  artifact: LinkArtifact;
}

export const LinkCard: React.FC<LinkCardProps> = ({ artifact }) => {
  return (
    <a
      href={artifact.url}
      target="_blank"
      rel="noopener noreferrer"
      className="block my-3 bg-cream-card border border-sand-border rounded-card p-4 shadow-subtle max-w-xl hover:border-primary-red/50 transition-all group"
    >
      <div className="flex items-start gap-3">
        <div className="p-2.5 rounded-xl bg-sandal-bg text-primary-red shrink-0">
          <Globe className="w-5 h-5" />
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-xs font-semibold text-warm-gray uppercase tracking-wider">{artifact.domain}</span>
            {artifact.isOfficial && (
              <span className="text-xs px-2 py-0.5 rounded-full bg-calm-green/15 text-calm-green font-medium">
                Official
              </span>
            )}
          </div>
          <h4 className="font-semibold text-charcoal text-base mt-0.5 group-hover:text-primary-red transition-colors">
            {artifact.title}
          </h4>
          <p className="text-warm-gray text-sm mt-1 leading-relaxed">{artifact.description}</p>
        </div>
        <ExternalLink className="w-4 h-4 text-warm-gray group-hover:text-primary-red shrink-0 transition-colors mt-1" />
      </div>
    </a>
  );
};
