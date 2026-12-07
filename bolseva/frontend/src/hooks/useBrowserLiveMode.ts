import { useCallback, useEffect, useRef, useState } from 'react';

interface UseBrowserLiveModeProps {
  taskId: string | null;
  canvasRef: React.RefObject<HTMLCanvasElement | null>;
  initialControl?: 'agent' | 'user';
}

/**
 * Co-pilot live browser stream: renders JPEG frames from Chrome's CDP screencast over
 * /ws/tasks/{tid}/live. The human user maintains primary control at all times (left/right click,
 * scroll, direct keyboard & input) while the AI can seamlessly step in under server lock when asked.
 */
export const useBrowserLiveMode = ({ taskId, canvasRef, initialControl = 'user' }: UseBrowserLiveModeProps) => {
  const [wsControl, setWsControl] = useState<{ taskId: string | null; value: 'agent' | 'user' } | null>(null);
  const [isLiveConnected, setIsLiveConnected] = useState(false);
  const [hasFrame, setHasFrame] = useState(false);
  const [fps, setFps] = useState(0);
  const [focus, setFocus] = useState<{ editable: boolean; label: string } | null>(null);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const frames = useRef(0);

  const control: 'agent' | 'user' = wsControl && wsControl.taskId === taskId ? wsControl.value : initialControl;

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
            if (m.type === 'control' && (m.control === 'agent' || m.control === 'user')) {
              setWsControl({ taskId, value: m.control });
            }
            if (m.focus) setFocus(m.focus);
            if (m.error) setNotice({ kind: 'error', text: m.error });
            if (typeof m.error === 'string' && m.error.includes('no longer open')) {
              closed = true;
              setHasFrame(false);
            } else if (m.ack === 'text') {
              setNotice({ kind: 'ok', text: `Typed ${m.chars} characters into "${m.focus?.label || 'the box'}"` });
            } else if (m.ack === 'key') {
              setNotice({ kind: 'ok', text: `Pressed ${m.key}` });
            } else if (m.ack === 'click') {
              setNotice(null);
            }
          } catch {
            /* not JSON */
          }
          return;
        }
        if (drawing) return; // drop frame rather than fall behind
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

  const send = useCallback((msg: object) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(msg));
    }
  }, []);

  const sendClick = useCallback(
    (e: React.MouseEvent<HTMLCanvasElement>) => {
      const rect = canvasRef.current?.getBoundingClientRect();
      if (!rect || rect.width === 0 || rect.height === 0) return;
      const clamp = (v: number) => Math.max(0, Math.min(1, v));
      const button = e.button === 2 ? 'right' : e.button === 1 ? 'middle' : 'left';
      const clickCount = e.detail >= 2 ? 2 : 1;
      send({
        type: 'click',
        x: clamp((e.clientX - rect.left) / rect.width),
        y: clamp((e.clientY - rect.top) / rect.height),
        button,
        clickCount,
      });
    },
    [canvasRef, send],
  );

  const sendKey = useCallback((key: string) => send({ type: 'key', key }), [send]);
  const sendText = useCallback((text: string) => send({ type: 'text', text }), [send]);
  const sendScroll = useCallback((dy: number) => send({ type: 'scroll', dy }), [send]);

  return {
    control,
    isLiveConnected,
    hasFrame,
    fps,
    focus,
    notice,
    sendClick,
    sendKey,
    sendText,
    sendScroll,
  };
};
