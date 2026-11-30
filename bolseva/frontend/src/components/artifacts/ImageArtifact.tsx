import React, { useState } from 'react';
import { Maximize2, X } from 'lucide-react';
import { ImageArtifact as ImageArtifactType } from '../../types/artifacts';

interface ImageArtifactProps {
  artifact: ImageArtifactType;
}

export const ImageArtifact: React.FC<ImageArtifactProps> = ({ artifact }) => {
  const [isOpen, setIsOpen] = useState(false);

  return (
    <div className="my-3 max-w-md">
      <div className="relative rounded-card overflow-hidden border border-sand-border bg-cream-card shadow-subtle group">
        <img
          src={artifact.url}
          alt={artifact.alt}
          className="w-full h-auto object-cover max-h-72 cursor-pointer hover:opacity-95 transition-opacity"
          onClick={() => setIsOpen(true)}
        />
        <button
          onClick={() => setIsOpen(true)}
          className="absolute top-2 right-2 p-1.5 rounded-lg bg-charcoal/60 text-white backdrop-blur-sm opacity-0 group-hover:opacity-100 transition-opacity"
          title="Expand image"
          aria-label="Expand image"
        >
          <Maximize2 className="w-4 h-4" />
        </button>
        {artifact.caption && (
          <p className="p-2.5 text-xs text-warm-gray text-center bg-cream-card border-t border-sand-border/50">
            {artifact.caption}
          </p>
        )}
      </div>

      {/* Expanded Modal */}
      {isOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-charcoal/80 backdrop-blur-sm animate-fade-in"
          onClick={() => setIsOpen(false)}
        >
          <div className="relative max-w-3xl max-h-[90vh] bg-cream-card rounded-card overflow-hidden shadow-elevated p-2">
            <button
              onClick={() => setIsOpen(false)}
              className="absolute top-4 right-4 p-2 rounded-full bg-cream-card text-charcoal shadow-md hover:bg-sandal-bg transition-colors"
              aria-label="Close image"
            >
              <X className="w-5 h-5" />
            </button>
            <img src={artifact.url} alt={artifact.alt} className="max-w-full max-h-[80vh] object-contain rounded-xl" />
            {artifact.caption && (
              <p className="p-3 text-sm text-charcoal text-center font-medium">{artifact.caption}</p>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
