export type CheckupGroupId =
  | "config_security"
  | "rules_governance"
  | "workspace_rot"
  | "orphan_processes"
  | "self_storage";

export type CheckupRiskTier = "low_risk" | "manual_decision";
export type CheckupDeltaStatus = "new" | "woken" | "persisting" | "suppressed";

export interface CheckupStateBuckets {
  matterStatus: "open" | "resolved" | "none" | string;
  sizeBucket: string;
  nonCacheSuffixes?: string[];
  configHash: string;
}

export interface CheckupProvenance {
  matterStatus: "open" | "resolved" | "none" | string;
  openMatters: string[];
  resolvedMatters: string[];
  activeGoals: string[];
  lastSessionMtime: number | null;
  lastSessionMtimeIso: string;
  recentSessionActive: boolean;
  modifiedAfterLastSession: boolean;
  reverseLocked: boolean;
  lockReasons: string[];
  latestFileMtime: number | null;
  latestFileMtimeIso: string;
  suffixDistribution: Record<string, number>;
  visibleNonCacheSuffixes?: string[];
  nonCacheSuffixes?: string[];
}

export interface CheckupSuppressionMeta {
  reason: string;
  suppressedAt: string;
  expiresAt: string;
  stateFingerprint: string;
}

export interface CheckupFinding {
  findingKey: string;
  auditFindingId?: string;
  group: CheckupGroupId | string;
  category: string;
  severity: "high" | "warn" | "info" | string;
  riskTier: CheckupRiskTier;
  actionKind?: string;
  fixable?: boolean;
  fixAction?: string;
  fixLabel?: string;
  agent?: string;
  workspaceId?: string;
  workspaceLabel?: string;
  title: string;
  summary: string;
  path?: string;
  displayPath?: string;
  line?: number | null;
  sizeBytes?: number;
  suggestedAction?: string;
  deltaStatus?: CheckupDeltaStatus;
  wakeupReason?: "expired" | "state_changed" | "";
  wakeupChanges?: string[];
  suppressed?: boolean;
  suppression?: CheckupSuppressionMeta;
  stateBuckets?: CheckupStateBuckets;
  stateFingerprint?: string;
  provenance?: CheckupProvenance;
  evidence?: Record<string, unknown>;
}

export interface CheckupLowRiskBundle {
  count: number;
  whitelistFixableCount: number;
  handoffOnlyCount: number;
  reclaimableBytes: number;
  items: CheckupFinding[];
}

export interface CheckupDecisionGroup {
  id: CheckupGroupId | string;
  titleEn: string;
  titleZh: string;
  descEn: string;
  descZh: string;
  count: number;
  highCount: number;
  lockedCount: number;
  reclaimableBytes: number;
  items: CheckupFinding[];
}

export interface CheckupWeeklyDelta {
  hasPrevious: boolean;
  previousScannedAt: string;
  newCount: number;
  wokenCount: number;
  persistingCount: number;
  resolvedCount: number;
  unverifiedCount?: number;
  scanFailureCount?: number;
  scanIncomplete?: boolean;
  suppressedCount: number;
}

export interface CheckupProfilerSummary {
  matchedSessions: number;
  totalTurns: number;
  rulesPreloadTokensPerTurn: number;
  skillsCatalogPreloadTokensPerTurn: number;
  mcpPreloadTokensPerTurn: number;
  totalPreloadTokensPerTurn: number;
  zombieMountCount: number;
  recurringFailureCount: number;
  churnHotspotCount: number;
  zombieConfident: boolean;
}

export interface CheckupSelfStorageLocation {
  key: string;
  label: string;
  path: string;
  displayPath: string;
  exists: boolean;
  bytes: number;
  fileCount: number;
  entryCount: number;
  latestMtimeIso: string;
}

export interface RegressionRepo {
  key: string;
  root: string;
  label: string;
  head: string;
  examined: number;
  missingParent: number;
  pairs: { before: string; after: string }[];
}

export interface RegressionReview {
  limit: number;
  repos: RegressionRepo[];
  unavailable: string[];
}

export interface CheckupViewResponse {
  regressionReview?: RegressionReview | null;
  ok: boolean;
  schemaVersion: number;
  hasSnapshot: boolean;
  scannedAt: string;
  scannedAtTs: number;
  ageDays: number | null;
  overdueDaysThreshold: number;
  overdue: boolean;
  workspaceCount: number;
  summary: {
    totalActiveCount: number;
    lowRiskCount: number;
    manualDecisionCount: number;
    highSeverityCount: number;
    reverseLockedCount: number;
    suppressedCount: number;
    scanFailureCount?: number;
    scanIncomplete?: boolean;
  };
  scanFailures?: Array<{
    scope: string;
    sizeNowBytes?: number;
    limitBytes?: number;
    keyPrefix?: string;
    displayPath?: string;
    repoRoot?: string;
    error: string;
  }>;
  weeklyDelta: CheckupWeeklyDelta;
  lowRiskBundle: CheckupLowRiskBundle;
  decisionGroups: CheckupDecisionGroup[];
  suppressedFindings: CheckupFinding[];
  profilerSummary: CheckupProfilerSummary;
  selfStorage: {
    totalBytes: number;
    locations: CheckupSelfStorageLocation[];
  };
}

export type CheckupSummary = Pick<CheckupViewResponse,
  "ok" | "hasSnapshot" | "scannedAt" | "ageDays" | "overdue" | "summary">;

export type CheckupGaps = CheckupSummary & Pick<CheckupViewResponse, "scanFailures" | "weeklyDelta">;

export interface CheckupSuppressResponse {
  ok: boolean;
  error?: string;
  message?: string;
  checkup?: CheckupViewResponse;
}

export interface CheckupHandoffVerifiedItem {
  findingKey: string;
  group: string;
  category: string;
  riskTier: string;
  title: string;
  displayPath: string;
  suggestedAction: string;
  command: string;
  commandRisk?: { highestRisk?: string; dangerCount?: number; parseStatus?: string } | null;
  provenance?: Partial<CheckupProvenance>;
}

export interface CheckupHandoffBlockedItem {
  findingKey: string;
  title: string;
  displayPath?: string;
  code: string;
  reason: string;
}

export interface CheckupHandoffResponse {
  ok: boolean;
  error?: string;
  message?: string;
  generatedAt?: string;
  snapshotScannedAt?: string;
  verifiedCount: number;
  blockedCount: number;
  hasBlocked: boolean;
  verifiedItems: CheckupHandoffVerifiedItem[];
  blockedItems: CheckupHandoffBlockedItem[];
  handoffMarkdown: string;
}
