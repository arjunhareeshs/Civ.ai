import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../services/api';

interface UseBrowserLiveModeProps {
  taskId: string | null;
  canvasRef: React.RefObject<HTMLCanvasElement | null>;
  initialControl?: 'agent' | 'user';
}

/**
 * Live view of the agent's real browser: JPEG frames from Chrome's screencast over
 * /ws/tasks/{tid}/live, drawn onto a canvas as they arrive. It runs independently of the voice
 * call, so the page updates while the agent is speaking. While the user holds control, clicks
 * and keys are sent back and replayed on the page (OTP, captcha); the agent cannot act then.
 */
export const useBrowserLiveMode = ({ taskId, canvasRef, initialControl = 'agent' }: UseBrowserLiveModeProps) => {
  const [control, setControl] = useState<'agent' | 'user'>(initialControl);
  const [isLiveConnected, setIsLiveConnected] = useState(false);
  const [hasFrame, setHasFrame] = useState(false);
  const [fps, setFps] = useState(0);
  // What the page says back while the user holds control: focused field, typing receipts, errors.
  const [focus, setFocus] = useState<{ editable: boolean; label: string } | null>(null);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const frames = useRef(0);

  useEffect(() => {
    setControl(initialControl);
  }, [initialControl]);

  useEffect(() => {
    if (!taskId) return;
    let closed = false;
    let retry = 500;
    let timer: number | undefined;
    let drawing = false;

    const connect = () => {
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${proto}//${window.location.host}/ws/tasks/${taskId}/live`);
      ws.binaryType = 'blob';
      wsRef.current = ws;
      ws.onopen = () => {
        retry = 500;
        setIsLiveConnected(true);
      };
      ws.onmessage = async (event) => {
        if (typeof event.data === 'string') {
          try {
            const m = JSON.parse(event.data);
            if (m.focus) setFocus(m.focus);
            if (m.error) setNotice({ kind: 'error', text: m.error });
            else if (m.ack === 'text') setNotice({ kind: 'ok', text: `Typed ${m.chars} characters into "${m.focus?.label || 'the box'}"` });
            else if (m.ack === 'key') setNotice({ kind: 'ok', text: `Pressed ${m.key}` });
            else if (m.ack === 'click') setNotice(null);
          } catch {
            /* not JSON */
          }
          return;
        }
        if (drawing) return; // drop a frame rather than fall behind
        const canvas = canvasRef.current;
        const ctx = canvas?.getContext('2d');
        if (!canvas || !ctx) return;
        drawing = true;
        try {
          const bmp = await createImageBitmap(event.data);
          if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
            canvas.width = bmp.width;
            canvas.height = bmp.height;
          }
          ctx.drawImage(bmp, 0, 0);
          bmp.close();
          frames.current += 1;
          setHasFrame(true);
        } finally {
          drawing = false;
        }
      };
      ws.onclose = () => {
        setIsLiveConnected(false);
        if (!closed) {
          timer = window.setTimeout(connect, retry);
          retry = Math.min(retry * 2, 8000);
        }
      };
    };
    connect();
    const fpsTimer = window.setInterval(() => {
      setFps(frames.current);
      frames.current = 0;
    }, 1000);
    return () => {
      closed = true;
      window.clearTimeout(timer);
      window.clearInterval(fpsTimer);
      wsRef.current?.close();
      setHasFrame(false);
    };
  }, [taskId, canvasRef]);

  const takeControl = useCallback(async () => {
    if (!taskId) return;
    await api.setBrowserControl(taskId, 'user');
    setControl('user');
  }, [taskId]);

  const giveControlToAgent = useCallback(async () => {
    if (!taskId) return;
    setControl('agent');
    await api.setBrowserControl(taskId, 'agent');
  }, [taskId]);

  const send = useCallback(
    (msg: object) => {
      if (control === 'user' && wsRef.current?.readyState === WebSocket.OPEN) wsRef.current.send(JSON.stringify(msg));
    },
    [control],
  );

  const sendClick = useCallback(
    (e: React.MouseEvent<HTMLCanvasElement>) => {
      const rect = canvasRef.current?.getBoundingClientRect();
      if (!rect) return;
      const clamp = (v: number) => Math.max(0, Math.min(1, v));
      send({ type: 'click', x: clamp((e.clientX - rect.left) / rect.width), y: clamp((e.clientY - rect.top) / rect.height) });
    },
    [canvasRef, send],
  );

  const sendKey = useCallback((key: string) => send({ type: 'key', key }), [send]);
  const sendText = useCallback((text: string) => send({ type: 'text', text }), [send]);
  const sendScroll = useCallback((dy: number) => send({ type: 'scroll', dy }), [send]);

  return {
    control, isLiveConnected, hasFrame, fps, focus, notice,
    takeControl, giveControlToAgent, sendClick, sendKey, sendText, sendScroll,
  };
};
