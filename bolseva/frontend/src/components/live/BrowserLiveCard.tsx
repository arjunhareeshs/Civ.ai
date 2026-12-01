import React, { useRef } from 'react';
import { AlertTriangle, Paperclip } from 'lucide-react';
import { BrowserScreenshot } from './BrowserScreenshot';
import { BrowserLiveState } from '../../types/browser';
import { useBrowserLiveMode } from '../../hooks/useBrowserLiveMode';
import { IconHand } from '../icons/Vectors';

interface BrowserLiveCardProps {
  state: BrowserLiveState;
  onAttach?: () => void;
  onClose?: () => void;
}

/** Live browser panel: real frames, the current step, take-over / hand-back, handoff prompts. */
export const BrowserLiveCard: React.FC<BrowserLiveCardProps> = ({ state, onAttach, onClose }) => {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const live = useBrowserLiveMode({ taskId: state.taskId, canvasRef, initialControl: state.control });

  return (
    <div className="bg-cream-card border border-sand-border rounded-2xl p-3 sm:p-4 shadow-elevated w-full select-none">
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

      {state.currentAction && (
        <p className="mt-2 text-xs text-warm-gray truncate">
          <span className="font-semibold text-charcoal">Now:</span> {state.currentAction}
        </p>
      )}

      {state.hasHandoff && (
        <div className="mt-3 p-3 rounded-xl bg-soft-amber-light border border-soft-amber flex items-start gap-2.5">
          <AlertTriangle className="w-5 h-5 text-soft-amber shrink-0 mt-0.5" />
          <div className="flex-1 min-w-0">
            <h4 className="text-sm font-bold text-charcoal">Your turn</h4>
            <p className="text-xs text-warm-gray mt-0.5">{state.handoffInstruction}</p>
            {state.handoffKind === 'upload' && onAttach ? (
              <button
                type="button"
                onClick={onAttach}
                className="mt-2 px-3 py-1.5 rounded-lg bg-soft-amber text-charcoal font-bold text-xs shadow-sm hover:bg-amber-400 inline-flex items-center gap-1"
              >
                <Paperclip className="w-3.5 h-3.5" /> Attach document
              </button>
            ) : (
              live.control !== 'user' && (
                <button
                  type="button"
                  onClick={live.takeControl}
                  className="mt-2 px-3 py-1.5 rounded-lg bg-soft-amber text-charcoal font-bold text-xs shadow-sm hover:bg-amber-400"
                >
                  Take control now
                </button>
              )
            )}
          </div>
        </div>
      )}

      <div className="flex items-center justify-between gap-2 mt-3 pt-2.5 border-t border-sand-border/50 text-xs">
        {live.control === 'agent' ? (
          <button
            type="button"
            onClick={live.takeControl}
            className="px-3 py-1.5 rounded-lg border border-sand-border bg-white text-charcoal font-semibold hover:bg-sandal-bg shadow-sm flex items-center gap-1.5"
          >
            <IconHand className="w-3.5 h-3.5 text-primary-red" />
            <span>Take over</span>
          </button>
        ) : (
          <button
            type="button"
            onClick={live.giveControlToAgent}
            className="px-3 py-1.5 rounded-lg bg-calm-green text-white font-semibold hover:opacity-95 shadow-sm"
          >
            Done, return to BolSeva
          </button>
        )}
        {onClose && (
          <button type="button" onClick={onClose} className="text-warm-gray hover:text-primary-red py-1 px-2 font-medium">
            Hide browser
          </button>
        )}
      </div>
    </div>
  );
};
