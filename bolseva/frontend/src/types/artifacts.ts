export type ArtifactType =
  | 'research'
  | 'link'
  | 'image'
  | 'upload'
  | 'info_request'
  | 'plan'
  | 'approval'
  | 'completion';

export interface ResearchSource {
  title: string;
  url: string;
  domain: string;
  isOfficial: boolean;
  summary: string;
}

export interface ResearchArtifact {
  type: 'research';
  id: string;
  topic: string;
  sources: ResearchSource[];
}

export interface LinkArtifact {
  type: 'link';
  id: string;
  url: string;
  title: string;
  domain: string;
  description: string;
  isOfficial?: boolean;
}

export interface ImageArtifact {
  type: 'image';
  id: string;
  url: string;
  alt: string;
  caption?: string;
}

export interface FileUploadArtifact {
  type: 'upload';
  id: string;
  fileName: string;
  fileSize?: string;
  fileType: string;
  status: 'uploading' | 'ready' | 'failed';
  privacyNote?: string;
}

export interface InfoRequestArtifact {
  type: 'info_request';
  id: string;
  slot: string;
  label: string;
  prompt: string;
  example?: string;
  digitsLen?: number;
  kind: 'number' | 'yes_no' | 'choice' | 'free';
  choices?: string[];
  currentValue?: string;
}

export interface PlanStep {
  id: string;
  title: string;
  status: 'pending' | 'in_progress' | 'done' | 'skipped';
  description?: string;
}

export interface PlanArtifact {
  type: 'plan';
  id: string;
  title: string;
  steps: PlanStep[];
}

export interface ApprovalDataShared {
  label: string;
  value: string;
  isMasked?: boolean;
}

export interface ApprovalArtifact {
  type: 'approval';
  id: string;
  approvalId: string;
  title: string;
  actionSummary: string;
  website: string;
  isOfficialSite: boolean;
  dataShared: ApprovalDataShared[];
  amount?: string;
  consequence?: string;
  status: 'pending' | 'approved' | 'rejected';
}

export interface CompletionArtifact {
  type: 'completion';
  id: string;
  taskId: string;
  title: string;
  referenceNumber: string;
  followUpDate?: string;
  summary: string;
  nextSteps: string[];
}

export type Artifact =
  | ResearchArtifact
  | LinkArtifact
  | ImageArtifact
  | FileUploadArtifact
  | InfoRequestArtifact
  | PlanArtifact
  | ApprovalArtifact
  | CompletionArtifact;
