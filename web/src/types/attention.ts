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
  | "goal_observer"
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

export interface Intervention {
  id: string;
  sessionId: string;
  turn: number;
  agent: string;
  title: string;
  description?: string;
  workspaceLabel: string;
  tool: string;
  kind: "permission" | "input" | "question";
  status: "waiting" | "unverified";
  observedAt: number;
  /** End of badge eligibility. Only log-only questions disappear at this time. */
  expiresAt: number;
  recovered?: boolean;
  /** A pinned identity survives, but the native turn could not be proved. */
  turnUnavailable?: boolean;
}

export type ClearingReason = "execution_end" | "tool_result" | "claude_result" | "aborted" | "turn_end" | "prompt_end";

/** History is independent of the active alert and its three-minute badge deadline. */
export type ClearedRequest = Omit<Intervention, "status" | "expiresAt" | "description" | "recovered" | "kind"> & {
  kind: "permission" | "input";
  clearing: { id: string; at: number; reason: ClearingReason; expiresAt: number };
};

export interface AttentionItem {
  intervention?: Intervention;
  otherInterventions?: Intervention[];
  /** An observed prompt whose original turn cannot be safely linked. */
  unverifiedPrompt?: boolean;
  compositeKey: string;
  kind: "session" | "live_observation" | "goal_alert";
  id: string;
  revision: string;
  agent: string;
  workspaceId: string;
  workspaceLabel: string;
  repoId?: string;
  repoPath?: string;
  repoName?: string;
  matterCode?: string | null;
  alertId?: string;
  alertRule?: string;
  attentionId?: string;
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
    /** Restorable occurrences across all workspaces. Excluded from the active counts. */
    ignored?: number | null;
    needsInput: number;
    loopRisk: number;
    reviewRequired: number;
    working: number;
    totalAttention: number;
    total: number;
  };
  workspaces: Array<{ id: string; label: string }>;
  sourceStatus: {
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
    goals?: { available: boolean; error: string };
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
  subjectKind: "session";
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

export interface ObserverSignal {
  at: number;
  resultAt?: number;
  expiresAt?: number;
  turn?: number;
  /** Opaque reference only. The current Attention queue supplies the validated link. */
  linkId?: string;
  clearedByLog?: boolean;
  status: "possible" | "unverified" | "progress" | "logOnly";
  reason: "recent" | "aged" | "insufficient" | "ambiguous" | "restarted" | "started" | "aborted" |
    "recovered" | "missingTurn" | "settling" | "incomplete" | ClearingReason;
}

export interface ObserverHealthAgent {
  agent: ObserverAgentStatus["agent"];
  configuration: {
    state: "complete" | "partial" | "different" | "absent" | "unreadable";
    missing?: string[];
  };
  lastRequestAt?: number | null;
  lastPairedEndAt?: number | null;
  records?: ObserverSignal[];
  limited?: boolean;
  unavailable?: boolean;
  repeated?: boolean;
}

export interface ObserverHealthResponse {
  ok: boolean;
  checkedAt?: number;
  limit?: number;
  graceSeconds?: number;
  incomplete?: boolean;
  error?: string;
  agents: ObserverHealthAgent[];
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
