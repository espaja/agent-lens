type LocalizedCopy<Key extends string> = Partial<Record<Key, Record<"en" | "zh-CN", string>>>;
export type BilingualPair = Record<"en" | "zh-CN", string>;

export type MatterTraceKind = "intent" | "grounding" | "progress" | "dead_end" | "blocker" | "context";

export type MatterStatusGate = "proposed" | "active" | "resolved";

export type MatterOutcome = "achieved" | "falsified" | "dropped";

export type MatterVisibility = "normal" | "local_only";

export type MatterFocusAction = "pin" | "unpin" | "promote" | "reopen";

export type MatterNeedsMeReason = "wake_due" | "blocker";

export type MatterSourceKind = "doc" | "branch" | "worktree" | "evidence" | "repo";

export type MatterSourceLiveStatus = "unmerged" | "merged" | "present" | "cleaned" | "missing" | "unknown";

export type MatterLinkRelation = "prereq" | "supports" | "related";

export type MatterLinkDirection = "outgoing" | "incoming" | "symmetric";

export interface MatterLinkItem {
  relation: MatterLinkRelation;
  direction: MatterLinkDirection;
  targetId: string;
  targetCode: string;
  targetTitle: string;
  targetBrief?: string | null;
  targetStatusGate: MatterStatusGate;
  targetOutcome: MatterOutcome | null;
  targetCategory: string | null;
  createdAt?: number;
}

export type MatterPlaybookSource = "builtin" | "custom" | "skill";

export interface MatterPlaybookItem {
  id: string;
  slug: string;
  source: MatterPlaybookSource;
  scope?: string;
  editable: boolean;
  path?: string;
  title: BilingualPair;
  summary: BilingualPair;
  prompt: BilingualPair;
}

export interface MatterPlaybooksResponse {
  ok: boolean;
  mockState?: string | null;
  playbooksDir: string;
  playbooks: MatterPlaybookItem[];
  playbook?: MatterPlaybookItem;
  deleted?: boolean;
}

export interface MatterDecisionOption {
  id: string;
  action: "promote" | "keep_active" | "drop";
  title: BilingualPair;
  detail: BilingualPair;
}

export interface MatterChecklistEntry {
  id: string;
  label: BilingualPair;
  sub: BilingualPair;
  status: string;
  rawRef: string | null;
  path: string | null;
}

export interface MatterTakeawayEntry {
  id: string;
  text: BilingualPair;
  kind?: MatterTraceKind;
  rawRef: string | null;
}

export type MatterAdaptiveBlock =
  | {
      kind: "decision";
      options: MatterDecisionOption[];
    }
  | {
      kind: "checklist";
      items: MatterChecklistEntry[];
    }
  | {
      kind: "handoff";
      headline: BilingualPair;
      context: BilingualPair;
      isStale: boolean;
      isWaiting: boolean;
      rawRef: string | null;
    }
  | {
      kind: "takeaways";
      nextStep: BilingualPair | null;
      points: MatterTakeawayEntry[];
      ruledOut: MatterTakeawayEntry[];
    };

export interface MatterSourceItem {
  displayLabel?: BilingualPair;
  kind: MatterSourceKind;
  label: string;
  path?: string;
  branch?: string;
  baseBranch?: string;
  note?: string;
  liveStatus?: MatterSourceLiveStatus;
  statusLabel?: string;
  previewable?: boolean;
  aheadCount?: number;
  behindCount?: number;
  commitSha?: string;
  updatedDate?: string;
}

export interface MatterLinkedSessionItem {
  sessionId: string;
  kind?: "local" | "external";
  agent: string;
  title: string;
  updatedDate: string;
  turnIndex: number | null;
  turnCount?: number | null;
  note: string;
  rawRef: string;
  externalUrl?: string | null;
  resolvable: boolean;
}

export interface MatterDiscoverSessionCandidate {
  sessionId: string;
  agent: string;
  title: string;
  workspace: string;
  updatedDate: string;
  turnCount?: number | null;
  turnIndex?: number | null;
  recommended: boolean;
}

export interface MatterDiscoverResponse {
  ok: boolean;
  mockState?: string | null;
  query: string;
  branches: MatterSourceItem[];
  docs: MatterSourceItem[];
  sessions: MatterDiscoverSessionCandidate[];
}

export interface MatterTraceItem {
  copy?: LocalizedCopy<"summary">;
  originalSummary?: string;
  id: string;
  idempotencyKey: string | null;
  matterId: string | null;
  actorSource: string;
  kind: MatterTraceKind;
  summary: string;
  rawRef: string | null;
  scopeHint: string | null;
  visibility: MatterVisibility;
  createdAt: number;
  occurredAt?: number;
}

export interface MatterProfileItem {
  copy?: LocalizedCopy<
    | "displayTitle"
    | "currentBrief"
    | "doneWhen"
    | "nextAction"
    | "wakeCondition"
    | "category"
    | "projectGroup"
    | "latestBlockerSummary"
  >;
  adaptiveBlock?: MatterAdaptiveBlock;
  id: string;
  code: string;
  displayTitle: string;
  seedText: string;
  currentBrief: string | null;
  nextAction: string | null;
  doneWhen: string | null;
  resumePoint: string | null;
  briefLocked: boolean;
  foldedTraceId: string | null;
  statusGate: MatterStatusGate;
  outcome: MatterOutcome | null;
  isPinned: boolean;
  isGrounded: boolean;
  visibility: MatterVisibility;
  wakeCondition: string | null;
  scopeHint: string | null;
  scopeLabel: string | null;
  repos?: string[];
  repoLabels?: string[];
  category: string | null;
  projectGroup: string | null;
  playbookId?: string | null;
  reviewDueDate?: string | null;
  reviewIntervalDays?: number | null;
  lastReviewedAt?: number | null;
  reviewCount?: number;
  isReviewDue?: boolean;
  links?: MatterLinkItem[];
  sources: MatterSourceItem[];
  linkedSessionCount: number;
  linkedSessionIds?: string[];
  linkedSessions: MatterLinkedSessionItem[];
  baselineSessions: number;
  createdAt: number;
  updatedAt: number;
  traceCount: number;
  humanPushes: number;
  deadEndsHit: number;
  totalSessions: number;
  ageDays: number;
  idleDays: number;
  isStalePin: boolean;
  isWakeDue: boolean;
  hasOpenBlocker: boolean;
  isStaleHandoff?: boolean;
  needsMeReason: MatterNeedsMeReason | null;
  latestBlockerSummary: string | null;
  recentDeadEnds: MatterTraceItem[];
}

export interface MattersSummary {
  needsMeCount?: number;
  reviewDueCount?: number;
  pinnedCount: number;
  maxPinned: number;
  activeCount: number;
  ungroundedCount: number;
  waitingCount: number;
  proposedCount: number;
  resolvedCount: number;
  unassignedTraceCount: number;
}

export interface MattersListResponse {
  ok: boolean;
  mockState: string | null;
  dbInitialized: boolean;
  categories?: string[];
  summary: MattersSummary;
  matters: MatterProfileItem[];
  unassignedTraces: MatterTraceItem[];
}

export interface MatterDetailResponse {
  ok: boolean;
  mockState?: string | null;
  matter: MatterProfileItem;
  traces: MatterTraceItem[];
  unfoldedCount: number;
}

export interface MatterImportPreview {
  importedCount: number;
  pinnedCount: number;
  waitingCount: number;
  resolvedCount: number;
  ungroundedActiveCount: number;
  skippedCount: number;
  localOnlyCount: number;
  previewTitles: string[];
}

export interface MatterImportResponse {
  ok: boolean;
  dryRun: boolean;
  importResult: MatterImportPreview;
  snapshot?: MattersListResponse;
}

export interface MatterMutationResponse {
  ok: boolean;
  inferredAction?: string;
  skippedLocked?: boolean;
  claimedSessionCount?: number;
  matter?: MatterProfileItem;
  trace?: MatterTraceItem;
  detail?: MatterDetailResponse;
  snapshot: MattersListResponse;
}

export type PracticeResult = "independent" | "hint" | "solution" | "stuck";
export interface PracticeInput {
  question: string;
  answer: string;
  reflection: string;
  result: PracticeResult;
  playbookId: string;
  scheduleReview: boolean;
  attemptId: string;
}
export interface PracticeEntry extends Omit<PracticeInput, "scheduleReview" | "attemptId"> {
  id: string;
  createdAt: number;
}
export interface LearningSnapshot {
  items: Record<string, {
    count: number;
    question?: string;
    lastAt?: number;
    result?: PracticeResult;
    playbookId?: string;
  }>;
  methods: { playbookId: string; retests: number; independent: number }[];
}
