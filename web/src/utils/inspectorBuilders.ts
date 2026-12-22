import { isRunningStatus } from "../api/client";
import { getLocale, t, type Locale } from "../i18n/locale";
import { localizeBackendText, localizeConfigSubtitle } from "../i18n/messages";
import type {
  AwakenedItem,
  CardiogramSpike,
  GlobalItem,
  InspectorPayload,
  MountItem,
  OriginKind,
  RosterMember,
  SessionOutcomeKind,
  SessionSummary,
  SessionTurn,
  SnapshotResponse,
  TriggerKind,
  WorkspaceNodeData,
} from "../types/lens";
import { formatAttempt, plural } from "./formatters";

const HAS_CJK_RE = /[\u4e00-\u9fff]/;
const LEADING_SLASH_CMD_RE =
  /^(?:(?:please\s+)?(?:use|run|invoke|execute|start|call)\s+(?:the\s+)?)?\/[a-z][a-z0-9_-]*(?:\s+(?:skill|command|workflow|tool))?(?:\s+(?:to|for|on|and)\b|\s*[:.,;-]\s*|\s+)/i;

export interface ResolvedOutcome {
  kind: SessionOutcomeKind;
  label: string;
  capLabel: string;
  tone: "live" | "ready" | "blocked" | "neutral";
}

export function formatLocalizedCount(
  n: number,
  enSingular: string,
  zhUnit: string,
  enPlural?: string,
): string {
  const safe = Number.isFinite(n) ? n : 0;
  return getLocale() === "zh-CN" ? `${safe} ${zhUnit}` : plural(safe, enSingular, enPlural);
}

export function formatCompactDuration(sec: number | undefined): string {
  if (!sec || !Number.isFinite(sec) || sec <= 0) return "";
  if (sec < 60) return `${Math.round(sec)}s`;
  const mins = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  if (mins < 60) return rem > 0 ? `${mins}m${rem}s` : `${mins}m`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hrs}h${remMins}m` : `${hrs}h`;
}

const SIMPLE_OUTCOMES: Record<string, [string, string, ResolvedOutcome["tone"]]> = {
  running: ["sessions.outcome.running", "sessions.cap.running", "live"],
  passed: ["sessions.outcome.passed", "sessions.cap.passed", "ready"],
  merged: ["sessions.outcome.merged", "sessions.cap.merged", "ready"],
  timed_out: ["sessions.outcome.timedOut", "sessions.cap.timedOut", "blocked"],
  error: ["sessions.outcome.error", "sessions.cap.error", "blocked"],
  purged: ["sessions.outcome.purged", "sessions.cap.purged", "neutral"],
  reverted: ["sessions.outcome.reverted", "sessions.cap.reverted", "neutral"],
  unlinked: ["sessions.outcome.unlinked", "sessions.cap.unlinked", "neutral"],
};

export function resolveSessionOutcome(
  session: SessionSummary | null | undefined,
  locale?: Locale,
): ResolvedOutcome {
  const fallback: ResolvedOutcome = {
    kind: "idle",
    label: t("sessions.outcome.idle", undefined, locale),
    capLabel: t("sessions.cap.idle", undefined, locale),
    tone: "neutral",
  };
  if (!session) return fallback;

  const raw = session.outcome;
  const kind: SessionOutcomeKind =
    raw?.kind ||
    (isRunningStatus(session.status)
      ? "running"
      : session.issueCategory === "error" || session.anomalySeverity === "danger"
        ? "error"
        : session.issueCategory === "timeout"
          ? "timed_out"
          : "idle");

  if (kind === "ready") {
    const isTriage = (raw?.label || "").toLowerCase().includes("triage");
    return {
      kind,
      label: t(isTriage ? "sessions.outcome.awaitingTriage" : "sessions.outcome.ready", undefined, locale),
      capLabel: t("sessions.cap.ready", undefined, locale),
      tone: "ready",
    };
  }
  if (kind === "blocked") {
    const stage = (raw?.stage || "").trim();
    const isFailed = (raw?.label || "").toLowerCase().startsWith("failed");
    return {
      kind,
      label: stage
        ? t(isFailed ? "sessions.outcome.failedStage" : "sessions.outcome.blockedStage", { stage }, locale)
        : t(isFailed ? "sessions.outcome.failed" : "sessions.outcome.blocked", undefined, locale),
      capLabel: t(isFailed ? "sessions.cap.error" : "sessions.cap.blocked", undefined, locale),
      tone: "blocked",
    };
  }
  const simple = SIMPLE_OUTCOMES[kind];
  return simple
    ? { kind, label: t(simple[0], undefined, locale), capLabel: t(simple[1], undefined, locale), tone: simple[2] }
    : fallback;
}

export function stripLeadingSlashCommand(text: string): string {
  const raw = (text || "").trim();
  if (!raw) return "";
  for (const line of raw.split(/\r?\n/).map((ln) => ln.trim()).filter(Boolean)) {
    let cur = line;
    let stripped = false;
    for (let i = 0; i < 4; i += 1) {
      const next = cur.replace(LEADING_SLASH_CMD_RE, "").trim();
      if (next === cur) break;
      cur = next;
      stripped = true;
    }
    if (!cur || /^\/[a-z][a-z0-9_-]*$/i.test(cur)) continue;
    return stripped && /^[a-z]/.test(cur) ? cur[0].toUpperCase() + cur.slice(1) : cur;
  }
  return raw.replace(/\s+/g, " ").trim();
}

export function formatSessionLabel(
  session: SessionSummary,
  opts?: { maxTitleLen?: number; includeDuration?: boolean; includeOutcome?: boolean },
): string {
  const maxLen = opts?.maxTitleLen ?? 44;
  const isBounty =
    session.sessionKind === "bounty_exec" ||
    Boolean(session.bountyObjective) ||
    typeof session.attemptStrike === "number";
  const cleaned = (stripLeadingSlashCommand((isBounty ? session.bountyObjective : "") || session.title || session.id) || session.id)
    .replace(/\s+/g, " ")
    .trim();
  const titlePart = cleaned.length <= maxLen ? cleaned : `${cleaned.slice(0, Math.max(1, maxLen - 1)).trimEnd()}…`;
  const parts = [titlePart];

  const strike = typeof session.attemptStrike === "number" ? session.attemptStrike : session.outcome?.strike;
  const maxStrikes = typeof session.attemptMaxStrikes === "number" ? session.attemptMaxStrikes : session.outcome?.maxStrikes;
  if (isBounty && typeof strike === "number") {
    parts.push(formatAttempt({ strike, maxStrikes: maxStrikes && maxStrikes > 0 ? maxStrikes : undefined }));
  }
  if (opts?.includeDuration ?? true) {
    const dur = formatCompactDuration(session.durationSec);
    if (dur) parts.push(dur);
  }
  if (opts?.includeOutcome ?? true) {
    const resolved = resolveSessionOutcome(session);
    if (isBounty || resolved.kind !== "idle") parts.push(resolved.label);
  }
  return parts.join(" · ");
}

export function isLatencySpike(spike: CardiogramSpike): boolean {
  const cmd = (spike.cmd || "").trim().toLowerCase();
  return cmd === "step-latency" || cmd === "turn-latency" || localizeBackendText(spike.label || "").trim().toLowerCase().startsWith("slow ");
}

export function originClassName(origin: OriginKind | undefined): string {
  return `origin-text is-${origin === "official" || origin === "external" ? origin : "custom"}`;
}

export function resolveOrigin(item: { origin?: OriginKind; originLabel?: string; kind?: string; scope?: string }): { origin: OriginKind; label: string } {
  const norm = localizeBackendText(item.originLabel || "");
  if (item.origin === "official" || norm === "Built-in" || norm === "Official Plugin") {
    return {
      origin: "official",
      label: t(item.scope === "builtin" || norm === "Built-in" ? "sessions.builder.origin.builtin" : "sessions.builder.origin.plugin"),
    };
  }
  if (item.origin === "external" || norm === "External") {
    return { origin: "external", label: t("sessions.builder.origin.external") };
  }
  if (item.scope === "builtin") return { origin: "official", label: t("sessions.builder.origin.builtin") };
  if (item.scope === "plugin" || item.kind === "plugin") return { origin: "official", label: t("sessions.builder.origin.plugin") };
  return { origin: "custom", label: t("sessions.builder.origin.custom") };
}

export function resolveTriggerInfo(item: AwakenedItem): { kind: TriggerKind; label: string } {
  const kind: TriggerKind =
    item.triggerKind ??
    (!item.triggered
      ? "dormant"
      : /gemini\.md|agents\.md/i.test(item.name)
        ? "auto_injected"
        : "invoked");
  const key = kind === "invoked" ? "sessions.wake.invoked" : kind === "auto_injected" ? "sessions.wake.autoInjected" : "sessions.wake.idle";
  return { kind, label: t(key) };
}

export function formatGlobalSubtitle(subtitle: string | undefined, lines: number, locale?: Locale): string {
  const raw = (subtitle || "").trim();
  const loc = locale ?? getLocale();
  const localizedConfig = localizeConfigSubtitle(raw, loc);
  const clean = localizedConfig !== raw ? localizedConfig : localizeBackendText(raw, loc);
  if (lines > 0 && !/\blines?\b|行|\d+L\b/i.test(clean)) {
    const unit = loc === "zh-CN" ? `${lines} 行` : `${lines}L`;
    return clean ? `${clean} · ${unit}` : unit;
  }
  return clean;
}

function formatMountKind(kind: string, lines: number): string {
  const key = ["rule", "skill", "mcp", "plugin"].includes(kind) ? `sessions.builder.kind.${kind}` : "sessions.builder.kind.config";
  const label = t(key);
  return lines > 0 ? `${label} · ${lines}L` : label;
}

export function buildCoreInspector(snapshot: SnapshotResponse): InspectorPayload {
  const { globalBaseline, workspaces, dataSource, auditFindings } = snapshot;
  return {
    id: "ag-core",
    title: t("sessions.spatial.coreTitle"),
    subtitle: t("sessions.builder.coreSubtitle", { time: snapshot.scannedAt }),
    scope: t("sessions.builder.coreScope"),
    bodyLabel: t("sessions.builder.runtimeOverview"),
    preview: [
      `Global Rule Lines: ${globalBaseline.permanentLines}L`,
      `Global Baseline Items: ${globalBaseline.items.length}`,
      `Discovered Workspaces: ${workspaces.length}`,
      `Indexed Runs: ${dataSource.sessionTotal} (${dataSource.runningCount} live)`,
      `Config Issues: ${auditFindings.length}`,
      `Data Source: ${dataSource.dbConnected ? "Read-only native index" : "Directory scan"}`,
    ].join("\n"),
    actionManageIntent: { tab: "rules" },
    relatedItemsLabel: t("sessions.builder.globalBaselineRelated"),
    relatedItems: (globalBaseline.items || []).map((gi) => {
      const originInfo = resolveOrigin(gi);
      return {
        id: gi.id,
        title: localizeBackendText(gi.title),
        subtitle: formatGlobalSubtitle(gi.subtitle, gi.lines),
        origin: originInfo.origin,
        originLabel: originInfo.label,
        payload: buildGlobalItemInspector(gi),
      };
    }),
  };
}

export function buildGlobalItemInspector(item: GlobalItem): InspectorPayload {
  const originInfo = resolveOrigin(item);
  const isRule = item.kind === "rule" || item.fullPath.endsWith("GEMINI.md");
  return {
    id: `global:${item.id}`,
    title: localizeBackendText(item.title),
    subtitle: formatGlobalSubtitle(item.subtitle, item.lines),
    origin: originInfo.origin,
    originLabel: originInfo.label,
    path: item.fullPath || item.displayPath,
    scope: item.scope && !HAS_CJK_RE.test(item.scope) ? item.scope : t("sessions.builder.globalScopeFallback"),
    bodyLabel: t("sessions.inspector.sourcePreview"),
    preview: item.excerpt,
    fileUrl: item.fileUrl,
    actionManageIntent: isRule
      ? { tab: "rules", targetPath: item.fullPath }
      : item.kind === "skill"
        ? { tab: "skills", search: item.title }
        : undefined,
  };
}

export function buildMountInspector(ws: WorkspaceNodeData, mount: MountItem): InspectorPayload {
  const originInfo = resolveOrigin(mount);
  const isRule = mount.kind === "rule" || mount.shortName.endsWith(".md") || /(?:AGENTS|GEMINI)\.md$/.test(mount.fullPath);
  return {
    id: `mount:${ws.id}:${mount.id}`,
    title: mount.shortName,
    subtitle: `${ws.label} · ${formatMountKind(mount.kind, mount.lines)}`,
    origin: originInfo.origin,
    originLabel: originInfo.label,
    path: mount.fullPath || mount.displayPath,
    scope: mount.description && !HAS_CJK_RE.test(mount.description)
      ? mount.description
      : t("sessions.builder.wsMountFallback", { label: ws.label }),
    bodyLabel: t("sessions.inspector.sourcePreview"),
    preview: mount.excerpt,
    fileUrl: mount.fileUrl,
    actionManageIntent: isRule
      ? { tab: "rules", targetPath: mount.fullPath, workspaceId: ws.id }
      : { tab: "skills", targetSlug: mount.shortName, workspaceId: ws.id },
  };
}

export function buildAwakenedInspector(item: AwakenedItem): InspectorPayload {
  const originInfo = resolveOrigin(item);
  const triggerInfo = resolveTriggerInfo(item);
  const isManagedRule = /(?:^|\/)(?:gemini|agents)\.md$/i.test(item.path || "") || /(?:gemini|agents)\.md/i.test(item.name || "");
  const scopeTag = t(
    item.scope === "global"
      ? "sessions.equipment.global"
      : item.scope === "builtin"
        ? "sessions.builder.origin.builtin"
        : item.scope === "plugin"
          ? "sessions.builder.kind.plugin"
          : "sessions.equipment.workspace",
  );
  const scopeFallback =
    triggerInfo.kind === "invoked"
      ? "sessions.builder.awakenedInvoked"
      : triggerInfo.kind === "auto_injected"
        ? "sessions.builder.awakenedInjected"
        : "sessions.builder.awakenedIdle";

  return {
    id: `awakened:${item.id}`,
    title: localizeBackendText(item.name),
    subtitle: `${scopeTag} · ${triggerInfo.label}`,
    origin: originInfo.origin,
    originLabel: originInfo.label,
    path: item.path,
    scope: item.reason && !HAS_CJK_RE.test(item.reason) ? localizeBackendText(item.reason) : t(scopeFallback),
    bodyLabel: t(triggerInfo.kind === "dormant" ? "sessions.builder.sourcePreviewIdle" : "sessions.inspector.sourcePreview"),
    preview: item.excerpt || t("sessions.builder.clickPreviewHint"),
    fileUrl: item.fileUrl,
    actionManageIntent: isManagedRule && item.path
      ? { tab: "rules", targetPath: item.path }
      : !isManagedRule && (item.scope === "workspace" || item.scope === "global") && item.name
        ? { tab: "skills", targetSlug: item.name }
        : undefined,
  };
}

export function buildTurnInspector(turn: SessionTurn, awakenedItems: AwakenedItem[]): InspectorPayload {
  const scopeParts = [
    formatLocalizedCount(turn.toolCallCount, "tool call", "次工具调用"),
    turn.triggeredSkills.length > 0
      ? formatLocalizedCount(turn.triggeredSkills.length, "skill invoked", "个技能调用", "skills invoked")
      : t("sessions.builder.noSkillsLoaded"),
    ...(turn.artifactsTouched.length > 0 ? [t("sessions.builder.updatedFiles", { files: turn.artifactsTouched.join(", ") })] : []),
  ];

  return {
    id: `turn:${turn.id}`,
    title: t("sessions.wake.turnLabel", { turn: turn.turnIndex }),
    subtitle: [turn.slashCommand, turn.timestamp, turn.stepRange, turn.models.join(" / ")].filter(Boolean).join(" · "),
    scope: scopeParts.join(" · "),
    bodyLabel: t("sessions.builder.prompt"),
    preview: turn.fullPrompt || turn.userPrompt,
    relatedItemsLabel: t("sessions.builder.skillsInvokedRelated"),
    relatedItems: turn.triggeredSkills.map((sk) => {
      const matched = awakenedItems.find((a) => a.id === sk.id || a.name === sk.name || (sk.path && a.path === sk.path));
      const originInfo = resolveOrigin({ origin: sk.origin || matched?.origin, originLabel: sk.originLabel || matched?.originLabel, scope: matched?.scope });
      return {
        id: `${turn.id}:${sk.id}`,
        title: sk.name,
        subtitle: sk.step != null ? t("sessions.builder.stepN", { step: sk.step }) : t("sessions.wake.invoked"),
        origin: originInfo.origin,
        originLabel: originInfo.label,
        payload: matched
          ? buildAwakenedInspector(matched)
          : {
              id: `turn-skill:${sk.id}`,
              title: sk.name,
              subtitle: sk.step != null ? t("sessions.builder.stepN", { step: sk.step }) : t("sessions.builder.invokedSkill"),
              origin: originInfo.origin,
              originLabel: originInfo.label,
              path: sk.path,
              scope: t("sessions.builder.invokedInTurn", { turn: turn.turnIndex }),
              bodyLabel: t("sessions.inspector.sourcePreview"),
              preview: "",
              actionManageIntent: originInfo.origin !== "official" && sk.name ? { tab: "skills", targetSlug: sk.name } : undefined,
            },
      };
    }),
  };
}

export function buildRosterInspector(member: RosterMember): InspectorPayload {
  const modelText = member.model || t("sessions.wake.defaultModel");
  const brief = (member.brief || "").trim();
  const detail = (member.detail || "").trim();
  const hasDistinctDetail = Boolean(detail && detail !== brief);
  return {
    id: `roster:${member.id}`,
    title: member.handle,
    subtitle: `${modelText}${member.stepCount > 0 ? ` · ${formatLocalizedCount(member.stepCount, "step", "步")}` : ""}`,
    scope: hasDistinctDetail ? brief || undefined : undefined,
    bodyLabel: t(hasDistinctDetail ? "sessions.builder.assignmentNotes" : "sessions.builder.assignment"),
    preview: (hasDistinctDetail ? detail : brief || detail) || t("sessions.builder.agentReady", { handle: member.handle }),
  };
}
