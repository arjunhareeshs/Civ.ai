import React, { useState } from 'react';
import { Loader2, Lock } from 'lucide-react';
import { IconShield } from '../icons/Vectors';

interface BrowserScreenshotProps {
  canvasRef: React.RefObject<HTMLCanvasElement | null>;
  url: string;
  pageTitle: string;
  control: 'agent' | 'user';
  hasFrame: boolean;
  fps?: number;
  focus?: { editable: boolean; label: string } | null;
  notice?: { kind: 'ok' | 'error'; text: string } | null;
  onClick?: (e: React.MouseEvent<HTMLCanvasElement>) => void;
  onWheel?: (dy: number) => void;
  onSendText?: (text: string) => void;
  onSendKey?: (key: string) => void;
}

const isOfficialHost = (url: string) => {
  try {
    const h = new URL(url).hostname;
    return h.endsWith('.gov.in') || h.endsWith('.nic.in');
  } catch {
    return false;
  }
};

/** The agent's real browser tab, streamed live. Nothing here is simulated. */
export const BrowserScreenshot: React.FC<BrowserScreenshotProps> = ({
  canvasRef,
  url,
  pageTitle,
  control,
  hasFrame,
  fps,
  focus,
  notice,
  onClick,
  onWheel,
  onSendText,
  onSendKey,
}) => {
  const [typed, setTyped] = useState('');
  const official = isOfficialHost(url);

  return (
    <div className="relative rounded-2xl overflow-hidden border border-sand-border bg-white shadow-elevated w-full">
      <div className="bg-[#2A2724] px-4 py-2 flex items-center gap-3 text-white select-none">
        <div className="flex-1 min-w-0 bg-black/40 rounded-lg px-3 py-1 flex items-center gap-2 text-xs font-mono">
          <Lock className="w-3.5 h-3.5 text-calm-green shrink-0" />
          <span className="truncate text-white/90" title={pageTitle}>{url || 'about:blank'}</span>
          {official && (
            <span className="bg-calm-green/20 text-calm-green px-1.5 rounded text-[10px] font-sans font-semibold shrink-0">
              official
            </span>
          )}
        </div>
        <div className="text-[11px] text-white/70 font-medium shrink-0 flex items-center gap-1">
          <IconShield className="w-3.5 h-3.5 text-calm-green" />
          <span className="hidden sm:inline">{hasFrame ? `Live${fps ? ` · ${fps} fps` : ''}` : 'Connecting'}</span>
        </div>
      </div>

      <div className="relative bg-[#FAFAFA] min-h-[300px] sm:min-h-[420px] flex items-center justify-center">
        <canvas
          ref={canvasRef}
          width={1280}
          height={800}
          onClick={onClick}
          onWheel={(e) => onWheel?.(e.deltaY)}
          className={`w-full h-auto ${hasFrame ? 'block' : 'hidden'} ${control === 'user' ? 'cursor-crosshair' : 'cursor-default'}`}
        />
        {!hasFrame && (
          <div className="flex flex-col items-center gap-2 text-warm-gray text-sm p-8 text-center">
            <Loader2 className="w-6 h-6 animate-spin text-primary-red" />
            <span>Connecting to the live browser…</span>
            <span className="text-xs truncate max-w-xs">{pageTitle}</span>
          </div>
        )}
        {control === 'user' && (
          <div className="absolute top-3 left-3 bg-soft-amber text-charcoal text-xs font-bold px-3 py-1 rounded-full shadow-lg flex items-center gap-1.5 z-10">
            <span className="w-2 h-2 rounded-full bg-charcoal animate-pulse" />
            <span>YOU HAVE CONTROL</span>
          </div>
        )}
      </div>

      {control === 'user' && (
        <div className="bg-[#221F1C] px-3 pt-2 text-xs" aria-live="polite">
          <span className={focus?.editable ? 'text-calm-green' : 'text-soft-amber'}>
            {focus?.editable ? `Typing into: ${focus.label || 'selected box'}` : 'Tap the box on the page first, then type below.'}
          </span>
          {notice && (
            <span className={`ml-3 ${notice.kind === 'error' ? 'text-red-300' : 'text-white/70'}`}>{notice.text}</span>
          )}
        </div>
      )}
      {control === 'user' && (
        <div className="bg-[#221F1C] p-3 border-t border-white/10 flex flex-wrap items-center gap-2">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (typed) {
                onSendText?.(typed);
                setTyped('');
              }
            }}
            className="flex-1 flex items-center gap-2 min-w-[220px]"
          >
            <input
              type="text"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              placeholder="Click a field above, then type here (OTP, captcha)…"
              autoComplete="off"
              className="flex-1 px-3 py-1.5 text-sm bg-black/50 border border-white/20 rounded-lg text-white placeholder:text-white/40 focus:outline-none focus:ring-1 focus:ring-soft-amber"
              autoFocus
            />
            <button type="submit" className="px-3 py-1.5 text-sm font-semibold rounded-lg bg-soft-amber text-charcoal hover:bg-amber-400">
              Type
            </button>
          </form>
          {onSendKey && (
            <div className="flex items-center gap-1">
              {[
                ['Enter', '↵'],
                ['Tab', '⇥'],
                ['Backspace', '⌫'],
              ].map(([k, label]) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => onSendKey(k)}
                  className="px-2.5 py-1 text-xs rounded bg-white/10 text-white hover:bg-white/20 font-mono"
                >
                  {label}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
};
