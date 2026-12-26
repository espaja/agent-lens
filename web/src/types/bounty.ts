export type BountyMode = "explore" | "deliver";

export type BountyExecutionBackend = "auto" | "desktop_native" | "headless_cli";

export type ConcreteExecutionBackend = "desktop_native" | "headless_cli";

export type BountyExecutionPolicy = "turbo" | "auto" | "review";

export type BountyStatus =
  | "PENDING"
  | "RUNNING"
  | "PAUSED"
  | "AWAITING_TRIAGE"
  | "READY_TO_MERGE"
  | "GATE_BLOCKED"
  | "MERGED"
  | "PURGED"
  | "REVERTED";

export type BountyIsolationMode = "best_effort" | "os_enforced" | "off";

export type BountyMockState =
  | "empty"
  | "running"
  | "blocked_long_error"
  | "ready_race";

export type BountyActionKind =
  | "resume"
  | "pause"
  | "steer"
  | "merge"
  | "purge"
  | "revert"
  | "impossible"
  | "inspect";

export interface BountyCardAction {
  kind: BountyActionKind;
  label: string;
  disabled: boolean;
  title?: string;
}

export interface BountyCardSummary {
  id: string;
  mode: BountyMode;
  status: BountyStatus;
  headline: string;
  actions: BountyCardAction[];
}

export interface GateReport {
  bountyId: string;
  strike: number;
  stage: string;
  passed: boolean;
  exitCode: number;
  reason: string;
  command: string;
  durationMs: number;
  diagnostics: string;
  createdAt: string;
}

export interface BountyHeartbeat {
  active: boolean;
  phase: string;
  strike: number;
  maxStrikes: number;
  startedAt: string | null;
  lastActivityAt: string | null;
  lastActivitySource: string;
  idleSeconds: number;
  elapsedSeconds: number;
  idleTimeoutSec: number;
  maxTimeoutSec: number;
  stdoutBytes: number;
  stderrBytes: number;
}

export type GateStageStatus = "passed" | "failed" | "running" | "skipped";

export interface GateStageItem {
  id: string;
  label: string;
  status: GateStageStatus;
  exitCode: number | null;
  durationMs: number | null;
  detail: string;
}

export interface DiffFileSummary {
  path: string;
  oldPath: string | null;
  changeType: "added" | "modified" | "deleted" | "renamed";
  additions: number;
  deletions: number;
  isBinary: boolean;
  patch: string;
}

export interface DiffSummary {
  baseCommit: string;
  headCommit: string;
  filesChanged: number;
  totalAdditions: number;
  totalDeletions: number;
  truncated: boolean;
  files: DiffFileSummary[];
}

export interface LogAttemptEntry {
  attemptId: string;
  strike: number;
  kind?: "strike" | "manual_verify" | "merge_rebase_gate";
  verifyIndex?: number | null;
  rebaseIndex?: number | null;
  label: string;
  stage: string;
  passed: boolean;
  isLive: boolean;
  timedOut?: boolean;
  exitCode: number | null;
  runnerExitCode: number | null;
  runnerDurationMs: number;
  gateDurationMs: number;
  runnerStdout: string;
  runnerStderr: string;
  gateStdout: string;
  gateStderr: string;
  createdAt: string;
}

export interface TranscriptStepEntry {
  timestamp: string | null;
  actor: string;
  kind: "prompt" | "tool" | "milestone" | "output" | "timeout" | "gate";
  summary: string;
  detail: string;
}

export interface StrikeTranscriptEntry {
  attemptId: string;
  strike: number;
  maxStrikes: number;
  kind: "strike" | "manual_verify" | "merge_rebase_gate";
  verifyIndex?: number | null;
  rebaseIndex?: number | null;
  status: "running" | "passed" | "failed" | "timed_out" | "aborted";
  retryable: boolean;
  timedOut?: boolean;
  timeoutKind: string | null;
  resumeStrategy: string;
  promptSummary: string;
  runnerExitCode: number | null;
  runnerDurationMs: number;
  gateStage: string;
  gatePassed: boolean;
  gateExitCode: number | null;
  gateDurationMs: number;
  verdictReason: string;
  startedAt: string;
  completedAt: string | null;
  steps: TranscriptStepEntry[];
}

export interface GatePolicyRule {
  id: string;
  severity: string;
  message: string;
  files: string[];
  language: string;
}

export interface GatePolicyStage {
  id: string;
  label: string;
  description: string;
}

export interface GatePolicyCommands {
  mergeGateCmd?: string;
  fastGateCmd?: string;
  spikeSmokeCmd?: string;
  visualProbeCmd?: string | null;
}

export interface GatePolicyResponse {
  ok: boolean;
  repoPath: string;
  manifestFound?: boolean;
  manifestPath?: string;
  protectedPaths: string[];
  commands: GatePolicyCommands;
  stages: GatePolicyStage[];
  astGrepRules: GatePolicyRule[];
  visualProbeAvailable?: boolean;
  visualProbeReason?: string | null;
}

export interface VisualArtifactItem {
  attemptId: string;
  viewport: string;
  route: string;
  baseUrl: string;
  headUrl: string;
  capturedAt: string;
}

export interface BountyHandoffInfo {
  available: boolean;
  executionBackend: ConcreteExecutionBackend;
  handoffPath: string | null;
  handoffUpdatedAt: string | null;
  sessionId: string | null;
  cliResumeCommand: string | null;
  handoffPrompt: string | null;
  gateFixPrompt: string | null;
  desktopConversationTitle: string | null;
  desktopConversationUrl: string | null;
  verifyCommand: string | null;
  changedFiles: string[];
}

export interface PreflightCheckItem {
  id: string;
  label: string;
  status: "ok" | "warn" | "error";
  detail: string;
  hint: string;
}

export interface BountyPreflightResponse {
  ok: boolean;
  ready: boolean;
  repoPath: string;
  agentLensHome: string;
  runnerCmd: string;
  detectedClis: string[];
  desktopNativeAvailable: boolean;
  desktopProjectId: string | null;
  defaultBackend: ConcreteExecutionBackend;
  checks: PreflightCheckItem[];
}

export interface BountyMetricsCounts {
  total: number;
  running: number;
  paused: number;
  readyToMerge: number;
  awaitingTriage: number;
  gateBlocked: number;
  merged: number;
  mergedEver: number;
  purged: number;
  reverted: number;
}

export interface BountyMetrics {
  revertRate: number;
  revertRatePct: number | string;
  decisionLatencySec: number | null;
  purgeRatio: number;
  purgeRatioPct: number | string;
  entryLocked: boolean;
  counts?: BountyMetricsCounts;
}

export interface BountyRepoOption {
  repoPath: string;
  repoName: string;
}

export interface BountyListItem {
  id: string;
  title: string;
  mode: BountyMode;
  executionBackend: ConcreteExecutionBackend;
  status: BountyStatus;
  strikes: number;
  maxStrikes: number;
  summaryLine: string;
  mergeCommitSha: string | null;
  impossibleArchived: boolean;
  createdAt: string;
  updatedAt: string;
  heartbeat: BountyHeartbeat | null;
  parentId: string | null;
  dagId: string | null;
  matterCode?: string | null;
  dependsOn: string[];
  blockedBy: string | null;
  stopReason: string;
  openAnnotationsCount: number;
  attentionCategory: string | null;
  repoPath: string;
  repoName: string;
}

export interface ReviewAnnotation {
  annotationId: string;
  bountyId: string;
  filePath: string;
  lineNumber: number;
  side: "old" | "new";
  hunkHeader: string;
  codeAnchor: string;
  comment: string;
  author: string;
  status: "open" | "injected" | "resolved" | "dismissed";
  createdAt: string;
  updatedAt: string;
  injectedInStrike: number | null;
  resolvedInStrike: number | null;
  resolvedRunId: number | null;
}

export interface EvidenceGateRef {
  attemptId: string;
  strike: number;
  gateStage: string;
  filePath: string;
  lineStart: number | null;
  lineEnd: number | null;
  snippet: string;
}

export interface EvidenceSessionStep {
  attemptId: string;
  sessionId: string;
  stepIndex: number | null;
  filePath: string;
  lineStart: number | null;
  lineEnd: number | null;
  snippet: string;
}

export interface FileLinkageEntry {
  filePath: string;
  attempts: string[];
  gateRefs: EvidenceGateRef[];
  sessionSteps: EvidenceSessionStep[];
  annotations: ReviewAnnotation[];
}

export interface AttemptLinkageEntry {
  attemptId: string;
  strike: number;
  sessionId: string;
  filesTouched: string[];
  gateRefs: EvidenceGateRef[];
  resolvedAnnotations: Array<{ filePath: string; lineStart: number | null; snippet: string }>;
}

export interface BountyLinkageResponse {
  ok: boolean;
  bountyId: string;
  byFile: Record<string, FileLinkageEntry>;
  byAttempt: Record<string, AttemptLinkageEntry>;
  bySession: Record<string, { sessionId: string; attempts: string[]; filesTouched: string[]; steps: EvidenceSessionStep[] }>;
  annotations: ReviewAnnotation[];
}

export interface AttentionInboxItem {
  attentionId: string;
  bountyId: string;
  matterCode?: string | null;
  repoId?: string;
  repoPath?: string;
  repoName?: string;
  revision?: string;
  bountyTitle: string;
  bountyStatus: BountyStatus;
  mode: BountyMode;
  category:
    | "circuit_breaker_high_risk"
    | "circuit_breaker_spin"
    | "paused"
    | "gate_blocked"
    | "dependency_blocked"
    | "ready_for_decision";
  severity: "critical" | "high" | "normal";
  ruleId: string;
  title: string;
  detail: string;
  evidence: Record<string, unknown>;
  allowedActions: string[];
  createdAt: string;
}

export interface AttentionInboxResponse {
  ok: boolean;
  count: number;
  criticalCount: number;
  highCount: number;
  items: AttentionInboxItem[];
}

export interface AttentionBatchResponse {
  ok: boolean;
  action: string;
  total: number;
  succeeded: number;
  failed: number;
  results: Array<{
    bountyId: string;
    ok: boolean;
    action: string;
    result?: unknown;
    error?: string;
    message?: string;
  }>;
}

export interface BountyCheckpoint {
  checkpointId: number;
  bountyId: string;
  strike: number;
  phase: string;
  sessionId: string;
  baseCommit: string;
  worktreeTreeSha: string;
  diffStat: { filesChanged?: number; additions?: number; deletions?: number };
  changedFiles: string[];
  steeringNote: string;
  reason: string;
  createdAt: string;
  resumedAt: string | null;
}

export interface DagNodeStatus {
  id: string;
  title: string;
  status: BountyStatus;
  mode: BountyMode;
  parentId: string | null;
  dependsOn: string[];
  stopReason: string;
  summaryLine: string;
  blocker: {
    kind?: string;
    rootCauseBountyId?: string;
    rootCauseStage?: string;
    directUpstreamId?: string;
    upstreamStatus?: string;
    upstreamReason?: string;
  } | null;
}

export interface DagStatusResponse {
  ok: boolean;
  dagId: string;
  topologicalOrder: string[];
  nodes: DagNodeStatus[];
  edges: Array<{ from: string; to: string; policy: string }>;
}

export interface BountyListResponse {
  ok: boolean;
  repoPath: string;
  scope: "all" | "repo";
  repos: BountyRepoOption[];
  mockState: string | null;
  metrics: BountyMetrics;
  bounties: BountyListItem[];
}

export interface BountyInspectResponse {
  ok: boolean;
  id: string;
  status: BountyStatus;
  mode: BountyMode;
  matterCode?: string | null;
  revision?: string;
  executionBackend: ConcreteExecutionBackend;
  executionPolicy?: BountyExecutionPolicy;
  strikes: number;
  maxStrikes: number;
  stopReason: string;
  bountyFile: string;
  objective: string;
  hardInvariants: string[];
  full_worktree_path: string;
  raw_stdout: string;
  raw_stderr: string;
  stack_trace: string;
  transcript: string;
  diff: string;
  lastGateReport: GateReport | null;
  heartbeat: BountyHeartbeat | null;
  gateStages: GateStageItem[];
  diffSummary: DiffSummary;
  logAttempts: LogAttemptEntry[];
  transcriptEntries: StrikeTranscriptEntry[];
  handoff: BountyHandoffInfo;
  latestCheckpoint?: BountyCheckpoint | null;
  visualArtifacts?: VisualArtifactItem[];
  visualProbeAvailable?: boolean;
  visualProbeReason?: string | null;
}

export interface BountyCreatePayload {
  id?: string;
  repoPath?: string;
  mode: BountyMode;
  launchMode?: "open_app" | "background";
  executionBackend?: BountyExecutionBackend;
  executionPolicy?: BountyExecutionPolicy;
  objective: string;
  hardInvariants?: string[];
  maxStrikes?: number;
  oracleCmd?: string;
  protectedPaths?: string[];
  idleTimeoutSec?: number;
  maxTimeoutSec?: number;
  parentId?: string;
  dagId?: string;
  matterCode?: string;
  dependsOn?: string[];
  dependencyPolicy?: "merged" | "gate_passed";
  autoMerge?: boolean;
  allowedSensitivePaths?: string[];
  isolationMode?: BountyIsolationMode;
  sync?: boolean;
}

export interface BountyActionResponse {
  ok: boolean;
  passed?: boolean;
  bounty?: BountyListItem | null;
  bountyFile?: string;
  worktreePath?: string;
  appName?: string;
  mergeCommitSha?: string;
  revertCommitSha?: string;
  impossiblePath?: string;
  executionBackend?: ConcreteExecutionBackend;
  handoffPath?: string;
  handoffPrompt?: string;
  gateFixPrompt?: string;
  cliResumeCommand?: string;
  sessionId?: string | null;
  metrics?: BountyMetrics;
  message?: string;
  error?: string;
  reason?: string;
}

export type BundleRiskLevel = "green" | "amber" | "red";

export type BundleStrategy =
  | "multi_repo_parallel"
  | "parallel_ready"
  | "dag_waves"
  | "swarm_recommended"
  | "scope_unknown";

export interface BundlePreflightTask {
  id: string;
  title: string;
  mode: BountyMode;
  repo: string;
  matterCode?: string | null;
  repoPath: string;
  repoName: string;
  dependsOn: string[];
  touchScope: string[];
  sensitivePaths: string[];
  allowedSensitivePaths: string[];
  executionPolicy: BountyExecutionPolicy;
  executionBackend: BountyExecutionBackend;
  maxStrikes: number;
  objective: string;
  hardInvariants: string[];
  wave: number;
  riskLevel: BundleRiskLevel;
  recommendedAction:
    | "auto_run"
    | "pre_authorize"
    | "defer_manual"
    | "serialize_overlap"
    | "fix_before_launch";
  defaultSelected: boolean;
  defaultDeferred: boolean;
  protectedHits: string[];
  sensitiveHits: string[];
  blockingIssues: string[];
  warnings: string[];
}

export interface BundleConflictItem {
  repoPath: string;
  repoName: string;
  taskA: string;
  taskB: string;
  overlappingPaths: string[];
  severity: "medium" | "high";
  recommendation: string;
}

export interface BundlePreflightSummary {
  totalTasks: number;
  repoCount: number;
  repos: string[];
  greenCount: number;
  amberCount: number;
  redCount: number;
  protectedTaskCount: number;
  blockingTaskCount: number;
  conflictCount: number;
  waveCount: number;
  chainedWaveCount: number;
  recommendedStrategy: BundleStrategy;
}

export interface BundlePreflightResponse {
  ok: boolean;
  ready: boolean;
  protocolVersion: number;
  format: string;
  bundleId: string;
  title: string;
  summary: BundlePreflightSummary;
  tasks: BundlePreflightTask[];
  conflicts: BundleConflictItem[];
  waves: string[][];
  suggestedChainEdges: Array<{ from: string; dependsOn: string }>;
  chainedWaves: string[][];
  cycle: string[];
}

export interface BundleImportPayload {
  content: string;
  format?: "auto" | "markdown" | "json";
  defaultRepo?: string;
  selectedIds?: string[];
  deferredIds?: string[];
  preAuthorizedPaths?: Record<string, string[]>;
  applySuggestedChain?: boolean;
  deferProtected?: boolean;
  pausedOnly?: boolean;
  dryRun?: boolean;
  sync?: boolean;
}

export interface BundleImportResponse {
  ok: boolean;
  dryRun: boolean;
  importedCount: number;
  launchedCount: number;
  waitingCount: number;
  deferredCount: number;
  skippedIds: string[];
  dagIdsByRepo: Record<string, string>;
  bounties: BountyListItem[];
  preflight: BundlePreflightResponse;
}
