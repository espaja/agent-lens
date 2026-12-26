import type { BountyMetrics, BountyMode, BountyStatus } from "./bounty";

export type CommandRiskLevel = "safe" | "exec" | "write" | "danger" | "unknown";
export type CommandParseStatus = "complete" | "partial" | "unparsed";

export interface CommandRiskSegment {
  index: number;
  operator: string;
  classification: CommandRiskLevel;
  reasonCode: string;
  displayText: string;
}

export interface CommandRisk {
  parseStatus: CommandParseStatus;
  highestRisk: CommandRiskLevel;
  truncated: boolean;
  segmentCount: number;
  dangerCount: number;
  segments: CommandRiskSegment[];
}

export type AttentionBucket = "needs_input" | "loop_risk" | "review_required" | "none";
export type ExecutionState = "working" | "paused" | "completed" | "failed" | "unknown";
export type EvidenceFreshness = "verified" | "recent" | "stale" | "unavailable";
export type SignalSource =
  | "bounty_runner"
  | "pi_extension"
  | "claude_hook"
  | "codex_hook"
  | "osc_7501"
  | "jsonl_poll";

export interface AttentionActivityEvent {
  key?: string;
  tool: string;
  at: string;
  end?: string;
  step?: number;
  code?: number | null;
  result: string;
}

export interface AttentionSessionActivity {
  latest?: AttentionActivityEvent | null;
  state: string;
  streak: number;
  partial: boolean;
  failures: number;
  total: number;
  events: AttentionActivityEvent[];
  latestFailure: AttentionActivityEvent | null;
}

export interface LiveObservationItem {
  observationId: string;
  source: string;
  eventType: string;
  occurredAt: string;
  receivedAt: string;
  tool: string;
  summary: string;
  command: string;
  cwd: string;
}

export interface AttentionItem {
  compositeKey: string;
  kind: "bounty" | "session" | "live_observation";
  id: string;
  revision: string;
  agent: string;
  workspaceId: string;
  workspaceLabel: string;
  repoId?: string;
  repoPath?: string;
  repoName?: string;
  bountyId?: string;
  matterCode?: string | null;
  attentionId?: string;
  bountyStatus?: BountyStatus;
  mode?: BountyMode;
  category?: string;
  ruleId?: string;
  sessionId?: string | null;
  observationId?: string;
  title: string;
  detail: string;
  attention: AttentionBucket;
  execution: ExecutionState;
  freshness: EvidenceFreshness;
  signalSource: SignalSource;
  severity: "critical" | "high" | "normal";
  streak?: number;
  failures?: number;
  openIncidentCount: number;
  updatedAt: string;
  archivedAt?: number | null;
  activity?: AttentionSessionActivity | null;
  liveEvents?: LiveObservationItem[];
  commandRisk?: CommandRisk | null;
  allowedActions: string[];
}

export interface AttentionProjectionResponse {
  ok: boolean;
  scannedAt: string;
  counts: {
    needsInput: number;
    loopRisk: number;
    reviewRequired: number;
    working: number;
    totalAttention: number;
    total: number;
  };
  metrics: BountyMetrics;
  workspaces: Array<{ id: string; label: string }>;
  sourceStatus: {
    bounty: { available: boolean; error: string };
    activity: { available: boolean; error: string };
    liveInbox: {
      available: boolean;
      error: string;
      initialized?: boolean;
      pendingCount?: number;
      processingCount?: number;
      quarantineCount?: number;
      storedEvents?: number;
      path?: string;
    };
  };
  items: AttentionItem[];
}

export interface PostmortemCitation {
  ref: string;
  label: string;
  turnIndex: number | null;
  stepIndex: number | null;
}

export interface PostmortemDraftResponse {
  ok: boolean;
  readOnlyPreview: boolean;
  subjectKind: "session" | "bounty";
  subjectId: string;
  workspaceLabel: string;
  frictionTitle: string;
  category: string;
  suggestedPath: string;
  guardrailTarget: string;
  citations: PostmortemCitation[];
  observedFacts: string[];
  uncertainties: string[];
  commandRisk?: CommandRisk | null;
  postmortemMarkdown: string;
  guardrailDiff: string;
  previewDigest: string;
}

export interface ObserverAgentStatus {
  agent: "pi" | "claude" | "codex";
  label: string;
  detected: boolean;
  installed: boolean;
  targetPath: string;
  displayPath: string;
  revision: string;
  events: string[];
  notes: string;
}

export interface LiveInboxStatus {
  initialized: boolean;
  pendingCount: number;
  processingCount?: number;
  quarantineCount: number;
  storedEvents: number;
  path: string;
}

export interface ObserverStatusResponse {
  ok: boolean;
  agents: ObserverAgentStatus[];
  liveInbox: LiveInboxStatus;
}

export interface ObserverInstallResponse {
  ok: boolean;
  dryRun?: boolean;
  installed?: boolean;
  agent: string;
  targetPath?: string;
  displayPath?: string;
  revision?: string;
  previewDigest?: string;
  previewContent?: string;
  backupPath?: string;
  error?: string;
  message?: string;
}

export interface ObserverUninstallResponse {
  ok: boolean;
  removed?: number;
  agent: string;
  backupPath?: string;
  revision?: string;
  error?: string;
  message?: string;
}

export interface BridgePaneInfo {
  paneId: string;
  sessionName: string;
  windowIndex: string;
  paneIndex: string;
  pid: number | null;
  command: string;
  cwd: string;
  title: string;
}

export interface BridgeCapabilitiesResponse {
  ok: boolean;
  zeroPtyOwnership: boolean;
  keystrokeInjection: boolean;
  adapters: {
    tmux: { installed: boolean; mirrorSupported: boolean; focusSupported: boolean; activePaneCount: number };
    terminalApp: { installed: boolean; mirrorSupported: boolean; focusSupported: boolean };
    ghostty: { installed: boolean; mirrorSupported: boolean; focusSupported: boolean };
    iterm2: { installed: boolean; mirrorSupported: boolean; focusSupported: boolean };
  };
  panes: BridgePaneInfo[];
}

export interface BridgeSnapshotResponse {
  ok: boolean;
  readOnlyMirror: boolean;
  visibleOnly?: boolean;
  transient: boolean;
  capturedAt: string;
  pane: BridgePaneInfo;
  truncated: boolean;
  content: string;
}
