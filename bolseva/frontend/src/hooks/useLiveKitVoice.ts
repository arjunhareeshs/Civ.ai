import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ConnectionState,
  Participant,
  ParticipantKind,
  RemoteTrack,
  Room,
  RoomEvent,
  Track,
} from 'livekit-client';
import { api } from '../services/api';
import { SupportedLanguage } from '../types/conversation';

/** What the voice agent is doing, from its `lk.agent.state` participant attribute. */
export type AgentVoiceState = 'off' | 'connecting' | 'initializing' | 'listening' | 'thinking' | 'speaking';

export interface Caption {
  who: 'user' | 'agent';
  text: string;
  final: boolean;
}

interface Options {
  userId: string;
  language: SupportedLanguage;
  sessionId: string | null;
  onSessionId?: (sessionId: string) => void;
  onUserFinal?: (text: string) => void;
  onError?: (message: string) => void;
}

/**
 * A real-time voice call with the BolSeva agent over LiveKit WebRTC.
 *
 * start(): the backend creates the room for this conversation and dispatches the agent
 * (POST /api/voice/sessions); the browser joins with the returned token and publishes the mic
 * with echo cancellation + noise suppression, so the agent never hears itself and barge-in works.
 * Audio: the agent's track plays through a hidden <audio> element.
 * Captions: the agent publishes live transcriptions of both sides on `lk.transcription`.
 * sendText(): typed input goes to the same agent turn pipeline (`lk.chat`) and is spoken back.
 */
export const useLiveKitVoice = ({ userId, language, sessionId, onSessionId, onUserFinal, onError }: Options) => {
  const [state, setState] = useState<AgentVoiceState>('off');
  const [micOn, setMicOn] = useState(true);
  const [muted, setMuted] = useState(false);
  const [caption, setCaption] = useState<Caption | null>(null);
  const [userLevel, setUserLevel] = useState(0);
  const [agentLevel, setAgentLevel] = useState(0);
  const [needsAudioTap, setNeedsAudioTap] = useState(false);

  const roomRef = useRef<Room | null>(null);
  const startingRef = useRef(false);
  const voiceSessionIdRef = useRef<string | null>(null);
  const mutedRef = useRef(false);
  const audioEls = useRef<HTMLMediaElement[]>([]);
  const levelTimer = useRef<number | null>(null);
  const cb = useRef({ onSessionId, onUserFinal, onError });
  useEffect(() => {
    cb.current = { onSessionId, onUserFinal, onError };
  });

  const cleanup = useCallback(() => {
    if (levelTimer.current) window.clearInterval(levelTimer.current);
    levelTimer.current = null;
    audioEls.current.forEach((el) => el.remove());
    audioEls.current = [];
    roomRef.current = null;
    startingRef.current = false;
    setState('off');
    setCaption(null);
    setUserLevel(0);
    setAgentLevel(0);
  }, []);

  const stop = useCallback(async () => {
    const room = roomRef.current;
    const sid = voiceSessionIdRef.current ?? sessionId;
    voiceSessionIdRef.current = null;
    if (!room) return;
    try {
      await room.disconnect();
    } finally {
      cleanup();
      if (sid) api.endVoice(sid).catch(() => undefined);
    }
  }, [cleanup, sessionId]);

  const start = useCallback(async () => {
    if (roomRef.current || startingRef.current) return;
    startingRef.current = true;
    setState('connecting');
    try {
      const ticket = await api.startVoice(userId, language, sessionId);
      voiceSessionIdRef.current = ticket.session_id;
      if (ticket.session_id !== sessionId) cb.current.onSessionId?.(ticket.session_id);

      const room = new Room({
        adaptiveStream: true,
        dynacast: true,
        audioCaptureDefaults: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      roomRef.current = room;

      const agentOf = (p: Participant) => p.kind === ParticipantKind.AGENT;
      const readAgentState = (p: Participant) => {
        const s = p.attributes['lk.agent.state'];
        if (s === 'initializing' || s === 'listening' || s === 'thinking' || s === 'speaking') setState(s);
      };

      room
        .on(RoomEvent.TrackSubscribed, (track: RemoteTrack) => {
          if (track.kind !== Track.Kind.Audio) return;
          const el = track.attach();
          el.muted = mutedRef.current;
          el.style.display = 'none';
          document.body.appendChild(el);
          audioEls.current.push(el);
        })
        .on(RoomEvent.TrackUnsubscribed, (track: RemoteTrack) => {
          track.detach().forEach((el) => {
            el.remove();
            audioEls.current = audioEls.current.filter((x) => x !== el);
          });
        })
        .on(RoomEvent.ParticipantAttributesChanged, (_changed, p) => {
          if (agentOf(p)) readAgentState(p);
        })
        .on(RoomEvent.ParticipantConnected, (p) => {
          if (agentOf(p)) readAgentState(p);
        })
        .on(RoomEvent.AudioPlaybackStatusChanged, () => setNeedsAudioTap(!room.canPlaybackAudio))
        .on(RoomEvent.Disconnected, () => cleanup())
        .on(RoomEvent.ConnectionStateChanged, (s: ConnectionState) => {
          if (s === ConnectionState.Reconnecting) setState('connecting');
        });

      // Live captions for both sides. Each segment streams in; the final one closes it.
      room.registerTextStreamHandler('lk.transcription', async (reader, participant) => {
        const who: Caption['who'] = participant?.identity === room.localParticipant.identity ? 'user' : 'agent';
        let text = '';
        try {
          for await (const chunk of reader) {
            text += chunk;
            setCaption({ who, text, final: false });
          }
          const final = reader.info.attributes?.['lk.transcription_final'] !== 'false';
          setCaption({ who, text, final });
          if (who === 'user' && final && text.trim()) cb.current.onUserFinal?.(text.trim());
        } catch {
          /* stream interrupted on disconnect */
        }
      });

      await room.connect(ticket.url, ticket.token, { autoSubscribe: true });
      await room.localParticipant.setMicrophoneEnabled(true);
      setMicOn(true);
      setNeedsAudioTap(!room.canPlaybackAudio);
      room.remoteParticipants.forEach((p) => agentOf(p) && readAgentState(p));
      setState((s) => (s === 'connecting' ? 'initializing' : s));

      levelTimer.current = window.setInterval(() => {
        setUserLevel(room.localParticipant.audioLevel || 0);
        let agent = 0;
        room.remoteParticipants.forEach((p) => {
          if (agentOf(p)) agent = Math.max(agent, p.audioLevel || 0);
        });
        setAgentLevel(agent);
      }, 100);
    } catch (e) {
      roomRef.current?.disconnect();
      cleanup();
      cb.current.onError?.(e instanceof Error ? e.message : 'Could not start the voice call');
    } finally {
      startingRef.current = false;
    }
  }, [cleanup, language, sessionId, userId]);

  const toggleMic = useCallback(async () => {
    const room = roomRef.current;
    if (!room || room.state !== ConnectionState.Connected) return;
    const next = !micOn;
    await room.localParticipant.setMicrophoneEnabled(next);
    setMicOn(next);
  }, [micOn]);

  const toggleMute = useCallback(() => {
    const next = !muted;
    mutedRef.current = next;
    audioEls.current.forEach((el) => {
      el.muted = next;
    });
    setMuted(next);
  }, [muted]);

  /** Browsers block audio until a user gesture; call from a click if `needsAudioTap`. */
  const unlockAudio = useCallback(async () => {
    await roomRef.current?.startAudio();
    setNeedsAudioTap(false);
  }, []);

  /** Typed text into the voice turn pipeline: the agent handles it like speech and answers aloud. */
  const sendText = useCallback(async (text: string) => {
    const room = roomRef.current;
    if (!room || room.state !== ConnectionState.Connected) return false;
    await room.localParticipant.sendText(text, { topic: 'lk.chat' });
    return true;
  }, []);

  const clearCaption = useCallback(() => setCaption(null), []);

  useEffect(
    () => () => {
      roomRef.current?.disconnect();
      cleanup();
    },
    [cleanup],
  );

  return {
    state,
    active: state !== 'off',
    micOn,
    muted,
    caption,
    userLevel,
    agentLevel,
    needsAudioTap,
    start,
    stop,
    toggleMic,
    toggleMute,
    unlockAudio,
    sendText,
    clearCaption,
  };
};
