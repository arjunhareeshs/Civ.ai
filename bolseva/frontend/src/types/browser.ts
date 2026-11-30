export interface BrowserAction {
  id: string;
  title: string;
  status: 'done' | 'active' | 'pending';
}

export interface BrowserLiveState {
  isActive: boolean;
  taskId: string;
  url: string;
  pageTitle: string;
  control: 'agent' | 'user';
  currentAction: string;
  actions: BrowserAction[];
  hasHandoff?: boolean;
  handoffKind?: 'otp' | 'captcha' | 'payment' | 'login' | 'upload' | 'face_auth' | 'takeover';
  handoffInstruction?: string;
  screenshotUrl?: string;
  latestFrameBase64?: string;
}
