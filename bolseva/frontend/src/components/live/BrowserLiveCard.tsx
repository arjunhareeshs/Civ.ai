import React, { useRef } from 'react';
import { Paperclip } from 'lucide-react';
import { BrowserScreenshot } from './BrowserScreenshot';
import { BrowserLiveState } from '../../types/browser';
import { useBrowserLiveMode } from '../../hooks/useBrowserLiveMode';

interface BrowserLiveCardProps {
  state: BrowserLiveState;
  onAttach?: () => void;
  onClose?: () => void;
}

/** Single-instance co-pilot browser panel: direct human interaction + live AI orchestration without handover prompts. */
export const BrowserLiveCard: React.FC<BrowserLiveCardProps> = ({ state, onAttach, onClose }) => {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const live = useBrowserLiveMode({ taskId: state.taskId, canvasRef, initialControl: state.control });

  return (
    <div className="bg-cream-card border border-sand-border rounded-2xl p-2.5 sm:p-3 shadow-elevated w-full flex-1 flex flex-col min-h-0 select-none">
      <BrowserScreenshot
        canvasRef={canvasRef}
        url={state.url}
        pageTitle={state.pageTitle}
        control={live.control}
        hasFrame={live.hasFrame}
        fps={live.fps}
        focus={live.focus}
        notice={live.notice}
        onClick={live.sendClick}
        onWheel={live.sendScroll}
        onSendKey={live.sendKey}
        onSendText={live.sendText}
      />

      <div className="flex items-center justify-between gap-2 mt-2.5 pt-2 border-t border-sand-border/50 text-xs">
        <div className="flex items-center gap-2 min-w-0">
          {state.currentAction && (
            <p className="text-warm-gray truncate">
              <span className="font-semibold text-charcoal">Status:</span> {state.currentAction}
            </p>
          )}
          {state.handoffKind === 'upload' && onAttach && (
            <button
              type="button"
              onClick={onAttach}
              className="px-2.5 py-1 rounded-lg bg-soft-amber text-charcoal font-semibold text-xs shadow-sm hover:bg-amber-400 inline-flex items-center gap-1 shrink-0"
            >
              <Paperclip className="w-3.5 h-3.5" /> Attach document
            </button>
          )}
        </div>
        {onClose && (
          <button type="button" onClick={onClose} className="text-warm-gray hover:text-primary-red py-1 px-2 font-medium shrink-0">
            Hide browser
          </button>
        )}
      </div>
    </div>
  );
};
