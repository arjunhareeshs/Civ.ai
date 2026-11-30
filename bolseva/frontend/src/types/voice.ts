import { SupportedLanguage } from './conversation';

export interface VoiceState {
  isSupported: boolean;
  isListening: boolean;
  isSpeaking: boolean;
  transcriptPartial: string;
  transcriptFinal: string;
  confidence: number;
  selectedLanguage: SupportedLanguage;
  volumeLevel: number;
  error?: string;
}
