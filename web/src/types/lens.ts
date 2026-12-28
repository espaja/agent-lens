import type { CommandRisk } from "./attention";

export type OriginKind = "official" | "external" | "custom";
export type TriggerKind = "invoked" | "auto_injected" | "dormant";
export type ManageAgentId = "antigravity" | "claude" | "codex";
export type AgentScope = "global" | "workspace" | "subdir";
export type ManageTab = "skills" | "rules" | "hooks" | "health";
export type SkillSourceKind = "github" | "local" | "url" | "upload" | "manual";
export type SkillUpdateStatus = "up_to_date" | "update_available" | "unsupported" | "error";
export type DiagnosticCategory = "error" | "timeout" | "permission" | "benign" | "none";
export type SessionAnomalySeverity = "danger" | "warn";
export type SessionAnomalyKind = "unresolved_error" | "retry_thrash" | "latency_spike" | "duplicate_skill_mount" | "workspace_misconfig" | string;
export type SessionOutcomeKind = "unknown" | "running" | "passed" | "ready" | "blocked" | "merged" | "purged" | "reverted" | "timed_out" | "idle" | "error" | "unlinked";
export type AuditCategory = "dangling_symlink" | "stale_project" | "stale_permission" | "broken_mcp" | "skill_shadow_conflict" | "symlink_skill_ignored" | "manifest_path_error" | "legacy_config_drift" | "adk_ssh_alias_drift" | "work_repo_adk_drift" | string;
export type EquipmentKind = "RULE" | "SKILL" | "HOOK" | "MCP" | string;
export type EquipmentState = "active" | "anomaly" | "idle" | string;
export type TpTheme = "paper" | "dark-film";
export type AppliedMountEntry = string | ManagedSkillMount;
export type ActiveView = "spatial" | "session" | "manage";

export interface TokenBudget { rulesTokens: number; skillsTokens: number; mcpTokens: number; otherTokens: number; totalTokens: number; rulesBudget: number; otherBudget: number; totalBudget: number; rulesPct: number; otherPct: number; totalPct: number; }
export interface ProjectSummary { id: string; name: string; folders: string[]; folderLabels: string[]; }
export interface UsageScopeStat { sessions: number; calls: number; lastUsedIso: string; }
export interface EntityUsageStats { globalSessions: number; globalCalls: number; lastUsedIso: string; byWorkspace: Record<string, UsageScopeStat>; }
export interface ManageUsageTelemetry { totalSessions: number; runningSessions: number; }
export interface ManageWorkspaceTelemetry { sessionCount?: number; runningSessionCount?: number; lastActiveIso?: string; }
export interface ManageUsageTelemetryDelta {
  totalSessions?: number;
  runningSessions?: number;
  usageTelemetry?: ManageUsageTelemetry;
  workspaces?: Record<string, ManageWorkspaceTelemetry>;
  skills?: Record<string, EntityUsageStats>;
  skillsById?: Record<string, EntityUsageStats>;
  mcp?: Record<string, EntityUsageStats>;
  mcpById?: Record<string, EntityUsageStats>;
}
export interface ManagedPluginEntry { id: string; name?: string; title: string; subtitle: string; scope: string; excerpt?: string; origin?: OriginKind; originLabel?: string; displayPath: string; fullPath: string; fileUrl: string; }
export interface ManagedMcpServerEntry extends ManagedPluginEntry { tokens?: number; pluginName?: string; usage?: EntityUsageStats; }
export interface DataSourceInfo { dbConnected: boolean; brainRoots: string[]; sessionTotal: number; runningCount: number; hiddenSystemCount?: number; }
export interface GlobalItem { id: string; kind: string; title: string; subtitle: string; loadMode?: string; displayPath: string; fullPath: string; scope: string; lines: number; excerpt: string; fileUrl: string; origin?: OriginKind; originLabel?: string; }
export interface GlobalBaseline { permanentLines: number; items: GlobalItem[]; tokenBudget?: TokenBudget; }
export interface MountItem { id: string; shortName: string; kind: string; kindLabel: string; lines: number; displayPath: string; fullPath: string; description: string; excerpt: string; fileUrl: string; origin?: OriginKind; originLabel?: string; }
export interface WorkspaceNodeData { id: string; label: string; relPath: string; fullPath: string; domain: string; branch: string; mountedCount: number; sessionCount: number; runningSessionCount: number; summary: string; mounts: MountItem[]; projectName?: string; projectFolders?: string[]; tokenBudget?: TokenBudget; }
export interface ModifiedFileItem { relPath: string; fullPath: string; editCount: number; turnIndices: number[]; }
export interface DiagnosticIssueCounts { error: number; timeout: number; permission: number; benign: number; }
export interface SessionAnomaly { id: string; severity: SessionAnomalySeverity; kind: SessionAnomalyKind; category?: DiagnosticCategory; title: string; detail?: string; turnIndex?: number | null; stepIndex?: number | null; targetSkillSlug?: string; targetFindingId?: string; }
export interface SessionOutcome { kind: SessionOutcomeKind; label: string; stage?: string; }
export interface SessionSummary {
  id: string; workspaceId: string; workspaceLabel: string; workspaceIds?: string[]; workspaceLabels?: string[];
  projectName?: string; mountedFolders?: string[]; swarmStandingBy?: number; title: string; mode: string; modeLabel: string;
  status: string; statusLabel: string; timeAgo: string; lastModifiedIso: string; stepCount: number; childCount: number; sourceApp: string;
  sessionKind?: "human" | "bounty_exec" | "probe" | string;
  durationSec?: number; modifiedFileCount?: number; anomalyCount?: number;
  anomalySeverity?: "none" | "warn" | "danger" | string; issueCategory?: DiagnosticCategory; issueCounts?: DiagnosticIssueCounts;
  outcome?: SessionOutcome; approx?: boolean;
}
export interface AuditFinding { id: string; severity: string; category: AuditCategory; title: string; detail: string; path: string; line?: number; suggestedAction: string; fixable?: boolean; fixAction?: string; fixLabel?: string; fixPayload?: Record<string, unknown>; }
export interface HealthFixResponse { ok: boolean; action: string; message: string; backupPath: string; error?: string; }
export interface HealthBatchFixResponse { ok: boolean; action: string; removedCount: number; removedEntries: string[]; remainingCount: number; backupPath: string; message: string; error?: string; }
export interface BundleSubdirScope { workspaceName: string; relDir: string; }
export interface BundleSkillEntry { slug: string; source: string; sourceKind: string; scopes: { global: boolean; workspaceNames: string[]; subdirs: BundleSubdirScope[] }; agents: ManageAgentId[]; }
export interface BundleLinkedLocalSkill { slug: string; note: string; scopes: { global: boolean; workspaceNames: string[]; subdirs: BundleSubdirScope[] }; }
export interface SkillBundle { schemaVersion: number; kind: string; exportedAt: string; skills: BundleSkillEntry[]; linkedLocalSkills: BundleLinkedLocalSkill[]; }
export interface BundleExportResponse { ok: boolean; filename: string; portableCount: number; linkedCount: number; bundle: SkillBundle; error?: string; }
export interface BundlePlanItem { slug: string; source: string; status: "will_install" | "already_installed" | "will_update" | string; matchedWorkspaces: string[]; skippedWorkspaces: string[]; global: boolean; agents: string[]; }
export interface BundleImportResponse { ok: boolean; dryRun: boolean; plan?: BundlePlanItem[]; linkedLocalNotes?: (BundleLinkedLocalSkill | string)[]; skippedWorkspaces?: string[]; installed?: string[]; updated?: string[]; skipped?: string[]; errors?: string[]; backupDirs?: string[]; error?: string; }
export interface SnapshotResponse { schemaVersion: number; scannedAt: string; dataSource: DataSourceInfo; globalBaseline: GlobalBaseline; workspaces: WorkspaceNodeData[]; sessions: SessionSummary[]; auditFindings: AuditFinding[]; }
export interface TokenStats { inputTokens: number; cacheReadTokens: number; outputTokens: number; cacheHitRate: number; }
export interface ToolUsageItem { name: string; count: number; }
export interface ModelUsageItem { model: string; steps: number; }
export interface ReadFileItem { relPath: string; fullPath: string; readCount: number; turnIndices: number[]; isArtifact?: boolean; }
export interface AwakenedItem { id: string; name: string; scope: string; scopeLabel: string; triggered: boolean; stateText: string; path: string; reason: string; excerpt: string; fileUrl: string; origin?: OriginKind; originLabel?: string; triggerKind?: TriggerKind; triggerLabel?: string; }
export interface TurnTriggeredSkill { id: string; name: string; origin?: OriginKind; originLabel?: string; step?: number | null; path: string; }
export interface RunUsageRow {
  kind: "skill" | "rule" | "mcp" | "plugin";
  name: string;
  evidence: "call" | "read" | "context" | "linked" | "script" | "resource";
  count: number;
  loopCount?: number;
  byTurn?: { turn: number; count: number; loopCount?: number }[];
}
export interface RunReceipts {
  unverifiedWrappers?: number;
  unverifiedPolls?: number;
  conditionalScripts?: number;
  pollEvidence?: { full?: number; exit?: number; output?: number };
  nestedToolUsage?: ToolUsageItem[];
  commandExits?: { code: number; count: number }[];
}
export interface SessionTurn extends RunReceipts {
  inputStamp?: string;
  durationPartial?: boolean;
  id: string; turnIndex: number; timestamp: string; userPrompt: string; fullPrompt: string; slashCommand: string; stepRange: string; models: string[]; triggeredSkills: TurnTriggeredSkill[]; toolCallCount: number; toolUsage?: ToolUsageItem[]; filesRead?: string[]; artifactsTouched: string[]; durationSec?: number; filesModified?: string[]; errorCount?: number; errorSummaries?: string[]; hasAnomaly?: boolean; severity?: "none" | "warn" | "danger" | string; }
export interface RosterMember { id: string; handle: string; role: string; model: string; status: string; stepCount: number; sleeping: boolean; isVerifier: boolean; conversationId: string; brief: string; detail: string; }
export interface BoardPost { id: string; actor: string; target: string; stepTag: string; timestamp: string; summary: string; detail: string; }
export interface ArtifactRef { id: string; title: string; subtitle: string; path: string; preview: string; fileUrl: string; }
export interface CardiogramSpike { binIndex: number; barIndices: number[]; label: string; cmd: string; cmdRecorded?: boolean; commandRisk?: CommandRisk | null; exitCode: number | null; summary: string; stderrExcerpt?: string; category?: DiagnosticCategory; turnIndex: number; stepIndex: number; }
export interface CardiogramSlice { binIndex: number; turnIndex: number | null; stepIndex: number | null; stepRange?: string; category: DiagnosticCategory; summary: string; cmd?: string; cmdRecorded?: boolean; exitCode?: number | null; stderrExcerpt?: string; toolNames?: string[]; durationSec?: number | null; }
export interface CardiogramLane { trackLabel: string; handle: string; role: string; segments: number[]; }
export interface CardiogramData { bars: number[]; orangeBins: number[]; spikes: CardiogramSpike[]; slices?: CardiogramSlice[]; swimlanes: CardiogramLane[]; overflowTracks: number; liveTailStart: number | null; sampleCount: number; }
export type OscilloscopeEventKind = "wake" | "error" | "timeout" | "permission" | "benign";
export interface OscilloscopeBootItem { id: string; name: string; scopeLabel: string; path: string; }
export interface OscilloscopeInterval { startPct: number; endPct: number; state: "active" | "error" | "live"; }
export interface OscilloscopeEvent { id: string; kind: OscilloscopeEventKind; pct: number; offsetSec: number; stepIndex: number; turnIndex: number; label: string; summary: string; cmd: string; exitCode: number | null; stderrExcerpt: string; }
export interface OscilloscopeLane { id: string; handle: string; role: string; status: string; isRunning: boolean; stepCount: number; intervals: OscilloscopeInterval[]; events: OscilloscopeEvent[]; }
export type OscilloscopeStepKind = "user" | "tool" | "cmd_result" | "tool_result" | "progress" | "reply" | "system" | string;
export type PermissionFlagKind = "folder_grant" | "network" | "sandbox_bypass" | "approval" | "blocked" | string;
export interface SkillSwitchSegment { id: string; name: string; scope: string; scopeLabel: string; origin?: OriginKind; turnIndex: number; endTurnIndex: number; stepIndex?: number | null; path: string; trigger?: string; }
export interface WorkspaceAccessItem { id: string; label: string; relPath: string; fullPath: string; role: "selected" | "accessed"; readCount: number; writeCount: number; cmdCount: number; firstTurn: number; }
export interface SessionWorkspaceAccess { selected: WorkspaceAccessItem[]; accessed: WorkspaceAccessItem[]; }
export interface PermissionEventItem { kind: PermissionFlagKind; stepIndex: number; turnIndex: number; summary: string; }
export interface SessionPermissions { sandboxMode: "workspace" | "multi_workspace" | "extended" | string; connectedFolders: string[]; guardHookCount: number; guardHooks: string[]; crossWorkspaceReads: number; crossWorkspaceWrites: number; networkCount: number; networkSteps: number[]; bypassCount: number; approvalCount: number; approvalSteps: number[]; blockedCount: number; blockedSteps: number[]; events: PermissionEventItem[]; }
export interface OscilloscopeStep { id: string; pct: number; offsetSec: number; handle: string; role: string; model?: string; turnIndex: number; stepIndex: number; stepKind?: OscilloscopeStepKind; preview?: string; outTok?: number; lastTool?: string; category: DiagnosticCategory | "wake"; summary: string; activeSkills: string[]; wokenSkills?: string[]; turnSkills?: string[]; permFlags?: PermissionFlagKind[]; toolNames: string[]; cmd: string; commandRisk?: CommandRisk | null; exitCode: number | null; stderrExcerpt: string; touchedFiles: string[]; readFiles?: string[]; durationSec: number; }
export interface OscilloscopeData { durationSec: number; isRunning: boolean; sparkline: number[]; bootItems: OscilloscopeBootItem[]; lanes: OscilloscopeLane[]; steps: OscilloscopeStep[]; }
export interface EquipmentChip { id: string; name: string; kind: EquipmentKind; state: EquipmentState; usedInRun?: boolean; badge?: string; meta?: string; scopeLabel?: string; filePath?: string; findingId?: string; fixable?: boolean; fixAction?: string; fixLabel?: string; fixPayload?: Record<string, unknown>; }
export interface EquipmentCounts { active: number; anomaly: number; idle: number; }
export interface DeliverableWafer { basename: string; relPath: string; fullPath: string; addLines: number; delLines: number; editCount: number; isArtifact: boolean; live: boolean; approx?: boolean; actor?: string; }
export interface TmpDraftFile { basename: string; relPath: string; fullPath: string; editCount: number; }
export interface SessionDetailResponse extends SessionSummary, RunReceipts {
  runWindow?: { startMs: number; endMs: number } | null;
  runUsage?: RunUsageRow[];
  evidencePartial?: boolean;
  evidenceLimitMiB?: number;
  primaryModel: string; modelsUsed: string[]; modelUsage?: ModelUsageItem[]; toolUsage?: ToolUsageItem[]; filesRead?: ReadFileItem[]; tokenStats: TokenStats; awakened: AwakenedItem[]; skillSequence?: SkillSwitchSegment[]; workspaceAccess?: SessionWorkspaceAccess; permissions?: SessionPermissions; roster: RosterMember[]; boardPosts: BoardPost[]; artifacts: ArtifactRef[]; turns?: SessionTurn[]; filesModified?: ModifiedFileItem[]; anomalies?: SessionAnomaly[]; cardiogram?: CardiogramData; oscilloscope?: OscilloscopeData; equipment?: EquipmentChip[]; equipmentCounts?: EquipmentCounts; deliverables?: DeliverableWafer[]; tmpFiles?: TmpDraftFile[]; diagnosticVerdict?: string; tokenBudget?: TokenBudget; }
export interface PreviewResponse { ok: boolean; path: string; fileUrl: string; totalLines: number; startLine?: number; endLine?: number; truncated: boolean; content: string; error?: string; }

export interface ManagedSkillMount { scope: "global" | "workspace" | "subdir"; workspaceId: string; workspaceLabel: string; relDir: string; agent: ManageAgentId; linkPath: string; sharedViaBridge: boolean; viaManifest?: boolean; viaCopy?: boolean; copyDrifted?: boolean; copyDriftKind?: "" | "store_updated" | "local_modified"; }
export interface ManagedSkill { id: string; slug: string; name: string; description: string; origin: OriginKind; originLabel: string; storeManaged: boolean; hostBundled?: boolean; canonicalPath: string; sourceUrl: string; lines: number; tokens?: number; preloadTokens?: number; bodyTokens?: number; usage?: EntityUsageStats; pluginName?: string; excerpt: string; fileUrl: string; mounts: ManagedSkillMount[]; sourceKind?: SkillSourceKind; installedAt?: string; updatedAt?: string; remoteCommitSha?: string; remoteCommitDate?: string; contentSha256?: string; canCheckUpdate?: boolean; driftedCopyCount?: number; localModifiedCopyCount?: number; }
export interface SkillUpdateCheck { slug: string; canonicalPath: string; status: SkillUpdateStatus; message: string; localLines: number; remoteLines: number | null; localCommitSha: string; remoteCommitSha: string; remoteCommitDate: string; remoteCommitMessage: string; checkedAt: string; }
export interface SkillCheckUpdateResponse { ok: boolean; results: SkillUpdateCheck[]; error?: string; }
export interface SkillUpdateResponse { ok: boolean; slug: string; storePath: string; oldLines: number; newLines: number; remoteCommitSha: string; remoteCommitDate: string; backupDir: string; syncedCopies?: string[]; error?: string; }
export interface ManagedRule { id: string; revision?: string; title: string; scope: "global" | "workspace"; scopeLabel: string; workspaceId: string; workspaceLabel: string; origin: OriginKind; originLabel: string; path: string; displayPath: string; lines: number; tokens?: number; readOnlyOnDisk: boolean; content: string; fileUrl: string; }
export interface ManagedHookEntry { location?: (string | number)[]; id: string; name: string; scope: "global" | "workspace"; scopeLabel: string; workspaceId: string; workspaceLabel: string; agent: string; eventName: string; filePath: string; displayPath: string; commandSummary: string; command?: string; matcher?: string; readOnly: boolean; }
export interface WorkspaceRef { id: string; label: string; relPath: string; fullPath: string; isCurrentRepo?: boolean; mountedCount?: number; sessionCount?: number; runningSessionCount?: number; lastActiveIso?: string; isGitRepo?: boolean; agentsIgnored?: boolean; gitExcludePath?: string; projectName?: string; projectFolders?: string[]; tokenBudget?: TokenBudget; }
export interface ManageConfigInfo { settingsPath: string; backupDisplayPath: string; storeDisplayPath: string; codeRootDisplayPath: string; }
export interface AgentCapability { id: ManageAgentId; label: string; installed: boolean; installHint: string; supportedScopes: AgentScope[]; targetPath: { global: string; workspace: string; subdir: string }; sharedWith: ManageAgentId | null; sharedScopes?: AgentScope[]; bridgedGlobal?: boolean; }
export interface CodexSkillSource {
  name: string;
  description: string;
  kind: "system" | "cache";
  plugin: string;
  version: string;
  path: string;
}
export interface ManageInventoryResponse { codexCatalog?: CodexSkillSource[]; defaultWorkspaceId?: string; storeDir: string; storeDisplayPath: string; configInfo?: ManageConfigInfo; agentCapabilities?: AgentCapability[]; skills: ManagedSkill[]; rules: ManagedRule[]; hooks?: ManagedHookEntry[]; plugins?: ManagedPluginEntry[]; mcpServers?: ManagedMcpServerEntry[]; projects?: ProjectSummary[]; tokenBudget?: TokenBudget; usageTelemetry?: ManageUsageTelemetry; workspaces: WorkspaceRef[]; auditFindings: AuditFinding[]; }
export interface SkillInspectFile { path: string; size: number; }
export interface SkillInspectDuplicate { location: string; path: string; label: string; lines?: number; matchReason?: string; }
export interface SkillUploadPayload { filename: string; contentBase64: string; }
export interface SkillInspectCandidate { subpath: string; slug: string; name: string; description: string; lines: number; excerpt: string; fileCount: number; files: SkillInspectFile[]; installSource: string; duplicates: SkillInspectDuplicate[]; }
export interface SkillInspectResponse { ok: boolean; mode?: "single" | "collection"; sourceKind: string; normalizedSource: string; uploadToken?: string; uploadFilename?: string; hint?: string; slug?: string; name?: string; description?: string; lines?: number; excerpt?: string; files?: SkillInspectFile[]; duplicates?: SkillInspectDuplicate[]; selectedSubpath?: string; defaultSelectAll?: boolean; candidates?: SkillInspectCandidate[]; error?: string; }
export interface SubdirScopeEntry { workspaceId: string; relDir: string; }
export interface SkillScopesPayload { global: boolean; workspaceIds: string[]; subdirs: SubdirScopeEntry[]; }
export interface GitUnignoredWarning { workspaceId: string; workspaceLabel: string; relPath: string; }
export interface SkillInstallItemResult { ok: boolean; slug: string; subpath?: string; storePath?: string; appliedMounts?: AppliedMountEntry[]; skippedNotes?: string[]; backupDir?: string; error?: string; }
export interface SkillInstallResponse { ok: boolean; slug: string; storePath: string; appliedMounts: AppliedMountEntry[]; skippedNotes: string[]; backupDir: string; gitExcludeApplied?: string[]; gitUnignoredWarnings?: GitUnignoredWarning[]; batch?: boolean; installedSlugs?: string[]; results?: SkillInstallItemResult[]; errors?: string[]; backupDirs?: string[]; error?: string; }
export interface SkillMountsResponse { ok: boolean; appliedMounts: AppliedMountEntry[]; removedMounts: string[]; skippedNotes: string[]; gitExcludeApplied?: string[]; gitUnignoredWarnings?: GitUnignoredWarning[]; error?: string; }
export interface SkillSyncCopiesResponse { ok: boolean; slug: string; syncedCopies: string[]; skippedNotes: string[]; backupDir?: string; error?: string; }
export interface SkillUninstallResponse { ok: boolean; removedMounts: string[]; backupDir: string; error?: string; }
export interface RuleSaveResponse { ok: boolean; path: string; lines: number; backupPath: string; error?: string; }
export interface ManageIntent { tab?: ManageTab; workspaceId?: string; search?: string; targetPath?: string; targetSlug?: string; targetFindingId?: string; openInstall?: boolean; openBundle?: boolean; }
export interface InspectorRelatedItem { id: string; title: string; subtitle: string; origin?: OriginKind; originLabel?: string; payload: InspectorPayload; }
export interface InspectorRelatedSession { id: string; workspaceId: string; title: string; subtitle: string; running: boolean; }
export interface InspectorPayload { id: string; title: string; subtitle?: string; origin?: OriginKind; originLabel?: string; path?: string; scope?: string; bodyLabel?: string; preview?: string; fileUrl?: string; suggestedAction?: string; severity?: string; actionWorkspaceId?: string; actionSessionId?: string; actionManageIntent?: ManageIntent; relatedItemsLabel?: string; relatedItems?: InspectorRelatedItem[]; relatedSessions?: InspectorRelatedSession[]; }
