import type { CommandRisk } from "./attention";

export type GoalAgentId = "antigravity" | "claude" | "codex" | "pi" | "generic";
export type GoalPromptTier = "minimal" | "standard" | "guarded";
export type GoalBindingMode = "managed" | "bound_readonly";
export type GoalBindingStatus = "active" | "paused" | "closed";
export type GoalAttributionLevel = "confirmed" | "linked" | "observed";
export type GoalAttributionDecision = "auto" | "confirmed" | "dismissed";
export type GoalCoverageStatus = "complete" | "partial" | "unavailable";

export interface GoalParsedContract {
  title: string;
  goal: string;
  doneWhen: string[];
  guardrails: string[];
  suggestedVerifyCmd: string | null;
}

export interface GoalContractDto {
  bindingId: string;
  matterId: string;
  matterCode: string;
  mdPath: string;
  mode: GoalBindingMode;
  status: GoalBindingStatus;
  allowedRepos: string[];
  softBudgetUsd: number | null;
  revisionId: string | null;
  revisionShort: string | null;
  content: string;
  parsed: GoalParsedContract;
  updatedAt: string;
}

export interface GoalAdapterVariant {
  command: string;
  prompt: string;
}

export interface GoalAdapterBundle {
  agent: GoalAgentId;
  tier: GoalPromptTier;
  inline: boolean;
  command: string;
  prompt: string;
  localOnlyBlocked?: boolean;
  byAgent: Record<GoalAgentId, Record<GoalPromptTier, GoalAdapterVariant>>;
  inlinePrompt: string;
}

export interface MatterGoalResponse {
  ok: boolean;
  bound: boolean;
  created?: boolean;
  matterCode: string;
  matterId: string;
  visibility: "normal" | "local_only";
  goal: GoalContractDto | null;
  adapters: GoalAdapterBundle | null;
  preferredAgent: GoalAgentId;
  preferredTier: GoalPromptTier;
  mockState?: string | null;
}

export interface GoalWorktreeEffect {
  windowId?: string;
  worktreePath: string;
  repoCommonDir?: string;
  repoName?: string;
  branch?: string | null;
  headSha?: string | null;
  baseHeadSha?: string | null;
  baseBranch?: string | null;
  detached?: boolean;
  bare?: boolean;
  locked?: boolean;
  prunable?: boolean;
  commitsSinceBase: number;
  stagedFiles: string[] | number;
  unstagedFiles: string[] | number;
  untrackedCount: number;
  baselineDirtyCount?: number;
  baselineDirtyFiles?: string[];
  additions: number;
  deletions: number;
  changedFiles?: string[];
  worktreeChangedFiles?: string[];
  sessionMatchedFiles?: string[];
  startedAt?: string;
  lastSeenAt?: string;
  state: "present" | "gone" | "error";
  error?: string | null;
}

export interface GoalGitEffects {
  worktrees: GoalWorktreeEffect[];
  totalFilesChanged: number;
  totalAdditions: number;
  totalDeletions: number;
}

export interface GoalSessionEffect {
  attributionId?: string;
  obsId?: string;
  revisionId?: string | null;
  provider: string;
  agent?: string;
  sessionId: string;
  title?: string;
  workspaceLabel?: string;
  workspacePath?: string;
  level: GoalAttributionLevel;
  decision?: GoalAttributionDecision;
  reason?: string;
  status?: string;
  turnStart?: number | null;
  turnEnd?: number | null;
  observedAt?: string;
  updatedAt?: string;
  anomalyCount?: number;
  failureCount?: number;
  failureStreak?: number;
  hasFailure?: boolean;
  failureSummary?: string | null;
  commandRisk?: CommandRisk | null;
  highRiskCommands?: string[];
  filesEdited?: string[];
  editedFiles?: string[];
}

export interface GoalCandidateEffect {
  attributionId?: string;
  obsId?: string;
  provider: string;
  agent?: string;
  sessionId: string;
  title?: string;
  workspaceLabel?: string;
  workspacePath?: string;
  level?: string;
  reason?: string;
  decision?: GoalAttributionDecision;
  turnStart?: number | null;
  turnEnd?: number | null;
  observedAt?: string;
  updatedAt?: string;
  tokens?: number;
  knownCostUsd?: number | null;
}

export interface GoalUsageByAgent {
  agent: string;
  tokens: number;
  knownCostUsd: number | null;
  unpricedTokens: number;
}

export interface GoalUsageEffects {
  attributedTokens: number;
  knownCostUsd: number | null;
  unpricedTokens: number;
  candidateSessionCount: number;
  byAgent: GoalUsageByAgent[];
  coverage: GoalCoverageStatus;
}

export interface GoalVerifyEvidence {
  obsId?: string;
  sessionId?: string | null;
  provider?: string;
  command: string;
  exitCode: number | null;
  passed?: boolean | null;
  matchesSuggested?: boolean;
  observedAt?: string;
  summary?: string;
  commandRisk?: CommandRisk | null;
}

export interface GoalVerificationEffects {
  suggestedVerifyCmd: string | null;
  commandRisk: CommandRisk | null;
  observedRuns: GoalVerifyEvidence[];
}

export interface GoalAlertItem {
  alertId: string;
  bindingId?: string;
  matterCode?: string;
  windowKey?: string;
  rule: "soft_budget" | "error_streak" | "stalled" | "worktree_unclean" | string;
  severity?: "critical" | "high" | "normal";
  title?: string;
  detail?: string;
  triggeredAt?: string;
  ackAt?: string | null;
  resolvedAt?: string | null;
  active?: boolean;
  acknowledged?: boolean;
}

export interface GoalProviderCoverageItem {
  provider: string;
  label: string;
  status: GoalCoverageStatus;
  note: string;
}

export interface GoalEffectsProjection {
  ok: boolean;
  asOf: string;
  partial: boolean;
  sourceErrors: Record<string, string>;
  matterCode: string;
  binding: GoalContractDto | null;
  revision?: {
    revisionId: string;
    revisionShort?: string;
    sha256?: string;
    observedAt?: string;
  } | null;
  git: GoalGitEffects;
  sessions: GoalSessionEffect[];
  usage: GoalUsageEffects;
  verification: GoalVerificationEffects;
  alerts: GoalAlertItem[];
  candidates: GoalCandidateEffect[];
  providerCoverage: GoalProviderCoverageItem[];
}

export interface EnableGoalPayload {
  allowLocalOnly?: boolean;
  allowedRepos?: string[];
  softBudgetUsd?: number | null;
}

export interface BindGoalPayload {
  path: string;
  allowedRepos?: string[];
  softBudgetUsd?: number | null;
  allowLocalOnly?: boolean;
}

export interface SaveGoalPayload {
  content?: string;
  softBudgetUsd?: number | null;
  allowedRepos?: string[];
  status?: GoalBindingStatus;
  preferredAgent?: GoalAgentId;
  preferredTier?: GoalPromptTier;
}

export interface SideEffectDecidePayload {
  attributionId?: string;
  obsId?: string;
  decision?: GoalAttributionDecision;
  alertId?: string;
  alertAction?: "ack" | "unack";
}
