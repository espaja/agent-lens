export type UsageRangeKey = "today" | "24h" | "7d" | "14d" | "30d" | "all" | "custom";
export type UsageCurrency = "USD" | "CNY" | "EUR" | "JPY";
export type UsageMetricKey = "cost" | "tokens" | "requests";
export type UsageAgentId = "antigravity" | "claude" | "codex" | "pi";

export interface UsageSummaryMetrics {
  totalCostUsd: number;
  totalRequests: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  reasoningTokens: number;
  totalTokens: number;
  cacheHitRate: number;
  activeSessions: number;
  activeDays: number;
  avgCostPerDayUsd: number;
  avgTokensPerRequest: number;
  todayCostUsd?: number;
  todayTokens?: number;
  todayRequests?: number;
  avgEffectiveTps?: number | null;
  timedRequests?: number;
}

export interface UsageLiveSummary {
  runningCount: number;
  recentCount: number;
  liveEffectiveTps: number | null;
}

export interface UsageLiveSession {
  sessionId: string;
  agent: string;
  agentLabel: string;
  model: string;
  workspaceId: string;
  workspaceLabel: string;
  title: string;
  status: "running" | "recent";
  phase: string;
  lastActivityIso: string;
  ageSeconds: number;
  requests: number;
  totalTokens: number;
  outputTokens: number;
  costUsd: number;
  recentTps: number | null;
}

export interface UsageQuotaItem {
  id: string;
  agent: string;
  agentLabel: string;
  windowLabel: string;
  windowMinutes: number;
  usedPercent: number;
  remainingPercent: number;
  resetsAtIso: string | null;
  resetsInSeconds: number | null;
  observedAtIso: string | null;
  stale: boolean;
  available: boolean;
}

export interface UsageBillingBlock {
  id: string;
  startIso: string;
  endIso: string;
  isActive: boolean;
  remainingMinutes: number;
  progressPct: number;
  requests: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  cacheHitRate: number;
  costUsd: number;
  burnRateTokensPerHour: number;
  burnRateCostPerHour: number;
  avgEffectiveTps?: number | null;
  models: string[];
  agents: string[];
}

export interface UsageHeatmapCell {
  date: string;
  requests: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  costUsd: number;
  cacheHitRate: number;
}

export interface UsageTrendAgentSlice {
  tokens: number;
  costUsd: number;
  requests: number;
}

export interface UsageTrendBucket {
  unpricedTokens?: number;
  bucket: string;
  label: string;
  requests: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  costUsd: number;
  byAgent: Record<UsageAgentId, UsageTrendAgentSlice>;
}

export interface UsageModelRow {
  model: string;
  agent: string;
  agents: string[];
  requests: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  reasoningTokens: number;
  totalTokens: number;
  cacheHitRate: number;
  avgEffectiveTps?: number | null;
  costUsd: number;
  shareCost: number;
  shareTokens: number;
  pricingMatch: string;
}

export interface UsageAgentRow {
  unpricedTokens?: number;
  agent: string;
  label: string;
  requests: number;
  sessions: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  reasoningTokens: number;
  totalTokens: number;
  cacheHitRate: number;
  avgEffectiveTps?: number | null;
  costUsd: number;
  shareCost: number;
  shareTokens: number;
  topModel: string;
}

export interface UsageWorkspaceRow {
  unpricedTokens?: number;
  workspaceId: string;
  workspaceLabel: string;
  requests: number;
  sessions: number;
  totalTokens: number;
  costUsd: number;
  shareCost: number;
  topAgent: string;
  topModel: string;
}

export interface UsageLogItem {
  id: number;
  tsIso: string;
  tsMs: number;
  agent: string;
  agentLabel: string;
  model: string;
  sessionId: string;
  workspaceId: string;
  workspaceLabel: string;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  reasoningTokens: number;
  durationMs?: number;
  effectiveTps?: number | null;
  totalTokens: number;
  cacheHitRate: number;
  costUsd: number;
  sourceKind: string;
  pricingMatch: string;
}

export interface UsagePricingEntry {
  model: string;
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
  matchKind: string;
  isCustom: boolean;
}

export interface UsageDashboardResponse {
  ok: boolean;
  scannedAt: string;
  cacheStats: {
    scanMs: number;
    filesTotal: number;
    filesReparsed: number;
    totalEvents: number;
  };
  range: UsageRangeKey;
  startDate: string;
  endDate: string;
  granularity: "hour" | "day";
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  pricingCatalog: UsagePricingEntry[];
  summary: UsageSummaryMetrics;
  liveSummary?: UsageLiveSummary;
  liveSessions?: UsageLiveSession[];
  quotas: UsageQuotaItem[];
  activeBlock: UsageBillingBlock | null;
  blocks: UsageBillingBlock[];
  heatmap: UsageHeatmapCell[];
  trends: UsageTrendBucket[];
  byModel: UsageModelRow[];
  byAgent: UsageAgentRow[];
  byWorkspace: UsageWorkspaceRow[];
  logs: {
    total: number;
    limit: number;
    offset: number;
    items: UsageLogItem[];
  };
  filterOptions: {
    agents: Array<{ id: string; label: string }>;
    models: string[];
    workspaces: Array<{ id: string; label: string }>;
  };
}

export interface UsageDayDrilldownResponse {
  ok: boolean;
  startDate: string;
  endDate: string;
  granularity: "hour" | "day";
  summary: UsageSummaryMetrics;
  trends: UsageTrendBucket[];
  topModels: UsageModelRow[];
  byAgent: UsageAgentRow[];
}
