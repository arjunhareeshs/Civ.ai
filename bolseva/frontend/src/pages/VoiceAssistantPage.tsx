import React, { useCallback, useEffect, useRef, useState } from 'react';
import { ListTodo, Check, X, Copy, PhoneOff, Paperclip, SendHorizontal, Volume2 } from 'lucide-react';
import { BolSevaOrb } from '../components/assistant/BolSevaOrb';
import { VoiceWaveform } from '../components/assistant/VoiceWaveform';
import { BrowserLiveCard } from '../components/live/BrowserLiveCard';
import { FileUploadCard } from '../components/artifacts/FileUploadCard';
import { useConversationEvents } from '../hooks/useConversationEvents';
import { useLiveKitVoice } from '../hooks/useLiveKitVoice';
import { api, ApiError, Health, Reply } from '../services/api';
import { AssistantState, SupportedLanguage } from '../types/conversation';
import { FileUploadArtifact } from '../types/artifacts';
import { IconMic, IconMicOff, IconCheckCircle, IconShield, IconVolume, IconVolumeOff } from '../components/icons/Vectors';

interface VoiceAssistantPageProps {
  userId: string;
  language: SupportedLanguage;
  onLanguageToggle: () => void;
  onOpenTasks: () => void;
}

const T = {
  en: {
    help: 'How can I help you today?',
    voice: 'Voice',
    tasks: 'My Tasks',
    start: 'Tap to talk',
    listening: 'Listening…',
    connecting: 'Connecting…',
    type: 'Type a message…',
    confirm: 'Confirmation required',
    yes: 'Yes, proceed',
    no: 'Not now',
    done: 'Completed',
    ref: 'Official reference',
    tapAudio: 'Tap to hear BolSeva',
    offline: 'Reconnecting to BolSeva…',
    suggestions: ['Help me apply for old age pension', 'I want an income certificate', 'Complaint about my electricity bill'],
  },
  ta: {
    help: 'உங்களுக்கு என்ன உதவி வேண்டும்?',
    voice: 'குரல்',
    tasks: 'என் பணிகள்',
    start: 'பேச தொடுங்கள்',
    listening: 'கேட்கிறேன்…',
    connecting: 'இணைக்கிறது…',
    type: 'செய்தியை தட்டச்சு செய்யுங்கள்…',
    confirm: 'உறுதிப்படுத்தல் தேவை',
    yes: 'ஆம், தொடரவும்',
    no: 'இப்போது வேண்டாம்',
    done: 'முடிந்தது',
    ref: 'அதிகாரப்பூர்வ குறிப்பு எண்',
    tapAudio: 'போல்சேவாவை கேட்க தொடுங்கள்',
    offline: 'மீண்டும் இணைக்கிறது…',
    suggestions: ['முதியோர் ஓய்வூதியம் விண்ணப்பிக்க உதவுங்கள்', 'வருமான சான்றிதழ் வேண்டும்', 'மின் கட்டண புகார்'],
  },
};

const sizeLabel = (n: number) => (n > 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)} MB` : `${Math.ceil(n / 1024)} KB`);

export const VoiceAssistantPage: React.FC<VoiceAssistantPageProps> = ({ userId, language, onLanguageToggle, onOpenTasks }) => {
  const t = T[language];
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [assistantState, setAssistantState] = useState<AssistantState>('thinking');
  const [notice, setNotice] = useState<string>('');
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [uploads, setUploads] = useState<(FileUploadArtifact & { artifactId?: string })[]>([]);
  const [browserHidden, setBrowserHidden] = useState(false);
  const [health, setHealth] = useState<Health | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const listEnd = useRef<HTMLDivElement>(null);

  const conv = useConversationEvents({ sessionId, onAssistantStateChange: setAssistantState });
  const { addMessage, isConnected } = conv;

  const voice = useLiveKitVoice({
    userId,
    language,
    sessionId,
    onSessionId: setSessionId,
    onUserFinal: (text) => addMessage({ role: 'user', text, lang: language }),
    onError: (m) => setNotice(m),
  });

  /** Replies arrive on the event socket; only add them from a response if the socket is down. */
  const showReplies = useCallback(
    (replies: Reply[] = []) => {
      if (isConnected) return;
      replies.forEach((r) => r.text && addMessage({ role: 'assistant', text: r.text, lang: r.lang as SupportedLanguage, choices: r.choices }));
    },
    [addMessage, isConnected],
  );

  // Which features have their API keys: the app runs without any and says what is missing.
  useEffect(() => {
    api.health().then(setHealth).catch(() => setHealth(null));
  }, []);

  // Open the conversation once; close it when the page goes away (the server also closes idle ones).
  useEffect(() => {
    let alive = true;
    api
      .startSession(userId, language)
      .then((s) => {
        if (!alive) return;
        setSessionId(s.session_id);
        s.replies.forEach((r) => addMessage({ role: 'assistant', text: r.text, lang: r.lang as SupportedLanguage, choices: r.choices }));
        setAssistantState('idle');
      })
      .catch((e) => {
        setNotice(`BolSeva is not reachable (${e instanceof Error ? e.message : 'network'}).`);
        setAssistantState('error');
      });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId]);

  useEffect(() => {
    if (!sessionId) return;
    const end = () => navigator.sendBeacon(`/api/sessions/${sessionId}/end`);
    window.addEventListener('pagehide', end);
    return () => window.removeEventListener('pagehide', end);
  }, [sessionId]);

  useEffect(() => {
    // Block body: scrollIntoView returns a Promise in newer Chrome, and an effect may only return a cleanup.
    listEnd.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [conv.messages.length]);
  useEffect(() => {
    if (conv.liveBrowser) setBrowserHidden(false);
  }, [conv.liveBrowser?.taskId]);

  // The orb follows the voice agent while a call is on, the backend otherwise.
  const orbState: AssistantState = voice.active
    ? ({ off: 'idle', connecting: 'thinking', initializing: 'thinking', listening: 'listening', thinking: 'thinking', speaking: 'speaking' } as const)[voice.state]
    : assistantState;
  const level = voice.state === 'speaking' ? voice.agentLevel : voice.userLevel;

  const send = async (text: string) => {
    const msg = text.trim();
    if (!msg || !sessionId || busy) return;
    setDraft('');
    setNotice('');
    if (voice.active && (await voice.sendText(msg))) {
      addMessage({ role: 'user', text: msg, lang: language }); // the agent answers aloud and on screen
      return;
    }
    addMessage({ role: 'user', text: msg, lang: language });
    setBusy(true);
    setAssistantState('thinking');
    try {
      const r = await api.sendMessage(sessionId, msg);
      showReplies(r.replies);
      setAssistantState(r.status === 'done' ? 'completed' : 'idle');
    } catch (e) {
      setNotice(e instanceof ApiError && e.status === 409 ? 'Still working on your last request…' : `Could not send (${(e as Error).message}).`);
      setAssistantState('idle');
    } finally {
      setBusy(false);
    }
  };

  const onFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file || !sessionId) return;
    const local = `up-${Date.now()}`;
    setUploads((u) => [
      ...u,
      { type: 'upload', id: local, fileName: file.name, fileType: file.type.split('/').pop() || 'file', fileSize: sizeLabel(file.size), status: 'uploading' },
    ]);
    try {
      const r = await api.upload(sessionId, file);
      setUploads((u) =>
        u.map((x) =>
          x.id === local
            ? {
                ...x,
                artifactId: r.artifact_id,
                fileName: r.file_name,
                status: 'ready',
                privacyNote: r.attached_to_page
                  ? 'Encrypted in your folder and attached to the website form.'
                  : 'Encrypted in your folder. Numbers in the file name are masked.',
              }
            : x,
        ),
      );
      showReplies(r.replies);
    } catch (err) {
      setUploads((u) => u.map((x) => (x.id === local ? { ...x, status: 'failed', privacyNote: (err as Error).message } : x)));
    }
  };

  const removeUpload = async (id: string) => {
    const item = uploads.find((u) => u.id === id);
    setUploads((u) => u.filter((x) => x.id !== id));
    if (item?.artifactId) await api.deleteUpload(userId, item.artifactId).catch(() => undefined);
  };

  const decide = async (approved: boolean) => {
    const a = conv.approval;
    if (!a) return;
    conv.setApproval(null);
    setAssistantState(approved ? 'working' : 'idle');
    try {
      const r = await api.approve(a.taskId, a.approvalId, approved);
      showReplies(r.replies);
    } catch (e) {
      setNotice(`Could not send your answer (${(e as Error).message}).`);
    }
  };

  const micButton = async () => {
    if (!voice.active && health && !health.features.voice) {
      setNotice(health.missing.find((m) => m.startsWith('Voice')) || 'Voice key not set.');
      return;
    }
    if (!voice.active) await voice.start();
    else await voice.toggleMic();
  };

  const lastAssistant = [...conv.messages].reverse().find((m) => m.role === 'assistant');
  const subtitle =
    voice.caption?.who === 'agent' && voice.caption.text
      ? voice.caption.text
      : lastAssistant?.text || t.help;
  const userCaption = voice.caption?.who === 'user' && !voice.caption.final ? voice.caption.text : '';
  const browser = conv.liveBrowser && !browserHidden ? conv.liveBrowser : null;

  return (
    <div className="h-screen bg-sandal-bg flex flex-col p-4 sm:p-6 max-w-4xl mx-auto overflow-hidden relative">
      <header className="flex items-center justify-between py-1 shrink-0 z-20">
        <div className="flex items-center gap-2">
          <span className="font-bold text-charcoal text-xl tracking-tight">BolSeva</span>
          <span className={`text-xs px-2 py-0.5 rounded-full font-semibold ${voice.active ? 'bg-calm-green/15 text-calm-green' : 'bg-primary-red/10 text-primary-red'}`}>
            {voice.active ? `${t.voice} · ${voice.state}` : t.voice}
          </span>
          {!isConnected && sessionId && <span className="text-[11px] text-warm-gray">{t.offline}</span>}
        </div>
        <div className="flex items-center gap-2">
          <button onClick={onOpenTasks} className="p-2 sm:px-3 sm:py-1.5 rounded-full bg-cream-card hover:bg-white border border-sand-border text-charcoal text-xs font-semibold flex items-center gap-1.5">
            <ListTodo className="w-4 h-4 text-warm-gray" />
            <span className="hidden sm:inline">{t.tasks}</span>
          </button>
          <button onClick={onLanguageToggle} className="px-3 py-1 rounded-full border border-sand-border bg-cream-card text-charcoal text-xs font-bold hover:border-primary-red">
            {language === 'ta' ? 'English' : 'தமிழ்'}
          </button>
        </div>
      </header>

      {health && health.missing.length > 0 && (
        <div role="status" className="mt-2 mx-auto max-w-2xl w-full rounded-xl border border-soft-amber bg-soft-amber-light px-4 py-2.5 text-xs text-charcoal">
          <p className="font-bold mb-0.5">{language === 'ta' ? 'சில அம்சங்களுக்கு API key இல்லை' : 'Some features need an API key'}</p>
          <ul className="list-disc pl-4 space-y-0.5">
            {health.missing.map((m) => (
              <li key={m}>{m}</li>
            ))}
          </ul>
        </div>
      )}

      <main className="flex-1 flex flex-col my-2 w-full overflow-y-auto min-h-0">
        {/* Voice presence + live captions */}
        <div className={`flex ${browser ? 'items-center gap-3 bg-cream-card/90 px-4 py-2.5 rounded-2xl border border-sand-border mb-3' : 'flex-col items-center text-center pt-4'}`}>
          <div className={browser ? '' : 'mb-5 cursor-pointer'} onClick={browser ? undefined : micButton}>
            <BolSevaOrb state={orbState} size={browser ? 'sm' : 'hero'} audioLevel={level} />
          </div>
          <div className="min-w-0 flex-1">
            <h2 className={browser ? 'text-sm sm:text-base font-semibold text-charcoal line-clamp-2' :'text-2xl sm:text-3xl font-bold text-charcoal leading-snug px-4'}>{subtitle}</h2>
            {conv.progressText && (orbState === 'working' || orbState === 'thinking') && (
              <p className="text-xs text-warm-gray mt-1 truncate">{conv.progressText}</p>
            )}
          </div>
          {voice.active && (voice.micOn || userCaption) && (
            <div className={`${browser ? '' : 'mt-4'} flex items-center gap-2.5 px-4 py-2 rounded-full bg-primary-red-light border border-primary-red/30 text-charcoal max-w-full`}>
              <VoiceWaveform isActive={voice.micOn} audioLevel={voice.userLevel} barsCount={5} />
              {!browser && <span className="text-sm font-medium truncate">{userCaption || (voice.micOn ? t.listening : '')}</span>}
            </div>
          )}
        </div>

        {voice.needsAudioTap && (
          <button onClick={voice.unlockAudio} className="mx-auto my-2 px-4 py-2 rounded-full bg-primary-red text-white text-sm font-semibold flex items-center gap-2">
            <Volume2 className="w-4 h-4" /> {t.tapAudio}
          </button>
        )}

        {browser && (
          <div className="w-full">
            <BrowserLiveCard state={browser} onAttach={() => fileInputRef.current?.click()} onClose={() => setBrowserHidden(true)} />
          </div>
        )}

        {/* Conversation */}
        {!browser && conv.messages.length > 1 && (
          <div className="mt-6 w-full max-w-2xl mx-auto space-y-2">
            {conv.messages.slice(-12).map((m) => (
              <div key={m.id} className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
                <div className={`px-3 py-2 rounded-2xl text-sm max-w-[85%] ${m.role === 'user' ? 'bg-primary-red text-white' : 'bg-cream-card border border-sand-border text-charcoal'}`}>
                  {m.text}
                  {!!m.choices?.length && m.role === 'assistant' && (
                    <div className="flex flex-wrap gap-1.5 mt-2">
                      {m.choices.map((c) => (
                        <button key={c} onClick={() => send(c)} className="text-xs px-2.5 py-1 rounded-full border border-sand-border bg-white hover:border-primary-red">
                          {c}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            ))}
            <div ref={listEnd} />
          </div>
        )}

        {!browser && uploads.length > 0 && (
          <div className="w-full max-w-md mx-auto">
            {uploads.map((u) => (
              <FileUploadCard key={u.id} artifact={u} onRemove={() => removeUpload(u.id)} />
            ))}
          </div>
        )}

        {!browser && conv.messages.length <= 1 && (
          <div className="mt-8 flex flex-wrap justify-center gap-2 max-w-md mx-auto">
            {t.suggestions.map((s) => (
              <button key={s} onClick={() => send(s)} className="text-xs px-3 py-1.5 rounded-full bg-cream-card border border-sand-border text-charcoal hover:border-primary-red">
                {s}
              </button>
            ))}
          </div>
        )}

        {conv.completion && (
          <div className="my-3 p-4 rounded-2xl bg-calm-green-light border-2 border-calm-green max-w-md mx-auto w-full text-center">
            <div className="flex items-center justify-center gap-2 text-calm-green font-bold text-xs uppercase mb-1">
              <IconCheckCircle className="w-4 h-4" />
              <span>{t.done}</span>
            </div>
            <div className="my-2 p-3 bg-white rounded-xl border border-calm-green/40 flex items-center justify-between">
              <div className="text-left">
                <span className="text-[10px] text-warm-gray font-semibold block">{t.ref}</span>
                <span className="font-mono text-xl font-bold text-charcoal">{conv.completion.referenceNumber}</span>
              </div>
              <button onClick={() => navigator.clipboard.writeText(conv.completion!.referenceNumber)} className="p-2 rounded-lg bg-sandal-bg/60 hover:bg-calm-green hover:text-white text-xs font-semibold flex items-center gap-1">
                <Copy className="w-3.5 h-3.5" /> Copy
              </button>
            </div>
          </div>
        )}

        {notice && <p className="text-center text-xs text-primary-red mt-3">{notice}</p>}
      </main>

      {conv.approval && (
        <div className="absolute inset-x-4 bottom-28 z-30 bg-soft-amber-light/95 backdrop-blur-md border-2 border-soft-amber rounded-2xl p-4 shadow-elevated max-w-md mx-auto">
          <div className="flex items-center gap-2 text-xs font-bold text-soft-amber uppercase mb-1">
            <IconShield className="w-4 h-4" />
            <span>{t.confirm}</span>
          </div>
          <h4 className="font-bold text-lg text-charcoal leading-snug">{conv.approval.summary}</h4>
          {conv.approval.details && <p className="text-xs text-warm-gray mt-1 whitespace-pre-line">{conv.approval.details}</p>}
          {conv.approval.screenshotId && (
            <a href={api.artifactUrl(conv.approval.screenshotId)} target="_blank" rel="noreferrer" className="text-xs underline text-charcoal mt-1 inline-block">
              View the page before it is submitted
            </a>
          )}
          <div className="grid grid-cols-2 gap-2.5 mt-3">
            <button onClick={() => decide(false)} className="py-2 rounded-xl border border-sand-border bg-white text-charcoal text-sm font-semibold flex items-center justify-center gap-1">
              <X className="w-4 h-4 text-warm-gray" /> {t.no}
            </button>
            <button onClick={() => decide(true)} className="py-2 rounded-xl bg-calm-green text-white text-sm font-bold flex items-center justify-center gap-1">
              <Check className="w-4 h-4" /> {t.yes}
            </button>
          </div>
        </div>
      )}

      <footer className="pt-2 pb-1 shrink-0 z-20 space-y-3">
        {/* Website mode is voice + browser only: no typing box. */}
        {!browser && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            send(draft);
          }}
          className="max-w-xl mx-auto flex items-center gap-2"
        >
          <input
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder={t.type}
            disabled={!sessionId}
            className="flex-1 px-4 py-2.5 rounded-2xl bg-cream-card border border-sand-border text-charcoal placeholder:text-warm-gray/60 focus:outline-none focus:ring-2 focus:ring-primary-red/30"
          />
          <button type="submit" disabled={!draft.trim() || !sessionId || busy} className="p-2.5 rounded-full bg-cream-card border border-sand-border text-charcoal disabled:opacity-40" aria-label="Send">
            <SendHorizontal className="w-5 h-5" />
          </button>
        </form>
        )}

        <div className="max-w-md mx-auto flex items-center justify-center gap-4">
          <input type="file" ref={fileInputRef} onChange={onFile} className="hidden" accept="image/jpeg,image/png,image/webp,application/pdf" />
          <button type="button" onClick={() => fileInputRef.current?.click()} disabled={!sessionId} className="p-3 rounded-full bg-cream-card border border-sand-border hover:bg-white disabled:opacity-40" title="Attach a photo or PDF" aria-label="Attach a photo or PDF">
            <Paperclip className="w-5 h-5 text-primary-red" />
          </button>

          <button
            type="button"
            onClick={micButton}
            disabled={!sessionId || voice.state === 'connecting'}
            className={`p-5 rounded-full shadow-orb active:scale-95 text-white ${voice.active && voice.micOn ? 'bg-primary-red ring-8 ring-primary-red/25' : 'bg-primary-red hover:bg-primary-red-hover'} disabled:opacity-60`}
            title={!voice.active ? t.start : voice.micOn ? 'Mute microphone' : 'Unmute microphone'}
            aria-label={!voice.active ? t.start : voice.micOn ? 'Mute microphone' : 'Unmute microphone'}
          >
            {voice.active && !voice.micOn ? <IconMicOff className="w-8 h-8" /> : <IconMic className="w-8 h-8" />}
          </button>

          {voice.active ? (
            <button type="button" onClick={voice.stop} className="p-3 rounded-full bg-cream-card border border-sand-border hover:bg-white" title="End voice call" aria-label="End voice call">
              <PhoneOff className="w-5 h-5 text-primary-red" />
            </button>
          ) : (
            <span className="w-11" />
          )}

          <button type="button" onClick={voice.toggleMute} disabled={!voice.active} className="p-3 rounded-full bg-cream-card border border-sand-border hover:bg-white disabled:opacity-40" title={voice.muted ? 'Unmute BolSeva' : 'Mute BolSeva'} aria-label={voice.muted ? 'Unmute BolSeva' : 'Mute BolSeva'}>
            {voice.muted ? <IconVolumeOff className="w-5 h-5 text-warm-gray" /> : <IconVolume className="w-5 h-5 text-primary-red" />}
          </button>
        </div>
        {!voice.active && <p className="text-center text-xs text-warm-gray">{voice.state === 'connecting' ? t.connecting : t.start}</p>}
      </footer>
    </div>
  );
};
