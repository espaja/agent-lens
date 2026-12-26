import { AlertTriangle, Copy, FolderX, Link2, PlugZap, ShieldAlert, Unlink } from "lucide-react";
import { getLocale, t } from "../../i18n/locale";
import { localizeBackendText } from "../../i18n/messages";
import type { AgentCapability, AuditFinding, ManageAgentId, ManagedRule, ManagedSkill, ManagedSkillMount, SubdirScopeEntry, WorkspaceRef } from "../../types/lens";
import { plural } from "../../utils/formatters";

export const AGENT_OPTIONS: { id: ManageAgentId; label: string }[] = [
  { id: "antigravity", label: "Antigravity" }, { id: "claude", label: "Claude Code" }, { id: "codex", label: "Codex" },
];
export const AGENT_LABELS: Record<ManageAgentId, string> = { antigravity: "Antigravity", claude: "Claude Code", codex: "Codex" };
export const DEFAULT_AGENT_CAPABILITIES: AgentCapability[] = [
  { id: "antigravity", label: "Antigravity", installed: true, installHint: "Not detected locally (~/.gemini or agy CLI).", supportedScopes: ["global", "workspace", "subdir"], targetPath: { global: "~/.gemini/config/skills.json", workspace: ".agents/skills/<slug>", subdir: "<subdir>/.agents/skills/<slug>" }, sharedWith: null, sharedScopes: [], bridgedGlobal: false },
  { id: "claude", label: "Claude Code", installed: true, installHint: "Not detected locally (~/.claude or claude CLI).", supportedScopes: ["global", "workspace", "subdir"], targetPath: { global: "~/.claude/skills/<slug>", workspace: ".claude/skills/<slug>", subdir: "<subdir>/.claude/skills/<slug>" }, sharedWith: null, sharedScopes: [], bridgedGlobal: false },
  { id: "codex", label: "Codex", installed: true, installHint: "Not detected locally (~/.codex or codex CLI).", supportedScopes: ["global", "workspace", "subdir"], targetPath: { global: "~/.codex/skills/<slug>", workspace: ".agents/skills/<slug>", subdir: "<subdir>/.agents/skills/<slug>" }, sharedWith: "antigravity", sharedScopes: ["workspace", "subdir"], bridgedGlobal: false },
];

export const resolveAgentCapabilities = (caps?: AgentCapability[]): AgentCapability[] => Array.isArray(caps) && caps.length > 0 ? caps : DEFAULT_AGENT_CAPABILITIES;
const locCount = (n: number, en: string, zh: string) => getLocale() === "zh-CN" ? `${n}\u00A0${zh}` : plural(n, en);
export const formatWorkspaceCount = (n: number) => locCount(n, "workspace", "个工作区");
export const formatSubdirCount = (n: number) => locCount(n, "subdir", "个子目录");
export const formatMountCount = (n: number) => locCount(n, "mount", "处挂载");
export const formatFileCount = (n: number) => locCount(n, "file", "个文件");
export const formatPortableSkillCount = (n: number) => locCount(n, "portable skill", "个可移植技能");
export const compactDisplayPath = (rawPath: string) => rawPath ? rawPath.replace(/^\/(?:Users|home)\/[^/]+\//, "~/") : "";

export function formatSkillDescription(raw: string): { text: string; truncated: boolean } {
  const s = (raw || "").trim();
  if (!s) return { text: "", truncated: false };
  if (s.endsWith("...")) return { text: `${s.slice(0, -3).replace(/[,;:\s-]+$/, "")}...`, truncated: true };
  if (!/[.!?)\]"']$/.test(s) && s.length >= 135) {
    const b = /[A-Za-z0-9_-]+$/.test(s) ? s.search(/\s+[A-Za-z0-9_-]+$/) : -1;
    return { text: `${(b > 40 ? s.slice(0, b) : s).replace(/[,;:\s-]+$/, "")}...`, truncated: true };
  }
  return { text: s, truncated: false };
}

export function summarizeSkillScopes(skill: ManagedSkill): string {
  const mounts = skill.mounts || [];
  if (mounts.length === 0) return t("manage.common.notMounted");
  const ws = new Set(mounts.filter((m) => m.scope === "workspace").map((m) => m.workspaceId));
  const sub = new Set(mounts.filter((m) => m.scope === "subdir").map((m) => `${m.workspaceId}:${m.relDir}`));
  return [...(mounts.some((m) => m.scope === "global") ? [t("manage.common.global")] : []), ...(ws.size ? [formatWorkspaceCount(ws.size)] : []), ...(sub.size ? [formatSubdirCount(sub.size)] : [])].join(" · ") || t("manage.common.active");
}

export function formatSkillSourceSemantics(skill: ManagedSkill): string {
  if (skill.sourceKind === "github") return skill.remoteCommitSha ? `GitHub · ${skill.remoteCommitSha.slice(0, 7)}` : "GitHub";
  const keys: Record<string, string> = { url: "manage.source.remoteUrl", upload: "manage.source.uploadedArchive", local: "manage.source.localImport" };
  return t(keys[skill.sourceKind || ""] || (skill.storeManaged ? "manage.source.managedStore" : "manage.source.localDir"));
}

export const formatMountMechanismLabel = (m: ManagedSkillMount) => t(m.viaCopy ? "manage.mech.managedCopy" : m.viaManifest ? "manage.mech.globalManifest" : m.sharedViaBridge ? "manage.mech.sharedBridge" : "manage.mech.symlink");
export const summarizeScopeSelection = (global: boolean, wsIds: string[], subdirs: SubdirScopeEntry[]) =>
  [...(global ? [t("manage.common.global")] : []), ...(wsIds.length ? [formatWorkspaceCount(wsIds.length)] : []), ...(subdirs.length ? [formatSubdirCount(subdirs.length)] : [])].join(" · ") || t("manage.common.localStoreOnly");

export interface AuditCategoryMeta { label: string; defaultFixLabel: string; impactSummary: string; Icon: typeof ShieldAlert; }
const AUDIT_ICONS: Record<string, [typeof ShieldAlert, boolean]> = {
  dangling_symlink: [Unlink, true], stale_project: [FolderX, true], stale_permission: [ShieldAlert, true],
  broken_mcp: [PlugZap, false], skill_shadow_conflict: [Copy, false], symlink_skill_ignored: [Link2, true], manifest_path_error: [AlertTriangle, true],
  legacy_config_drift: [FolderX, false], adk_ssh_alias_drift: [AlertTriangle, false], work_repo_adk_drift: [AlertTriangle, false],
};

export function getAuditCategoryMeta(category: string): AuditCategoryMeta {
  const hit = AUDIT_ICONS[category], k = hit ? category : "default";
  return { label: hit ? t(`manage.audit.${k}.label`) : (category || t("manage.audit.default.label")), defaultFixLabel: hit && !hit[1] ? "" : t(`manage.audit.${k}.fix`), impactSummary: t(`manage.audit.${k}.impact`), Icon: hit ? hit[0] : ShieldAlert };
}

export interface FindingPlainCopy { displayTitle: string; impactText: string; actionGuidance: string; plainFixLabel: string; }
export function formatFindingPlainCopy(f: AuditFinding): FindingPlainCopy {
  const meta = getAuditCategoryMeta(f.category);
  const isGlobalSym = f.fixPayload?.isGlobal === true || Boolean(f.fixLabel?.includes("skills.json"));
  const displayTitle = localizeBackendText(f.title || "").replace(/:\s*(?:~\/|\/(?:Users|home)\/)[^\s]+$/g, "").trim() || meta.label;
  const plainFixLabel = f.category === "symlink_skill_ignored" ? t(isGlobalSym ? "manage.audit.symlink_skill_ignored.fixGlobal" : "manage.audit.symlink_skill_ignored.fix") : (meta.defaultFixLabel || t("manage.audit.default.fix"));
  const guideKey = f.category === "symlink_skill_ignored" ? (isGlobalSym ? "manage.audit.symlink_skill_ignored.guideGlobal" : "manage.audit.symlink_skill_ignored.guideWs")
    : f.category === "manifest_path_error" ? (f.fixable ? "manage.audit.manifest_path_error.guideFixable" : "manage.audit.manifest_path_error.guideManual")
    : AUDIT_ICONS[f.category] ? `manage.audit.${f.category}.guide` : "manage.audit.default.guide";
  return { displayTitle, impactText: meta.impactSummary, actionGuidance: t(guideKey), plainFixLabel };
}

export const formatBundleStatus = (status: string) => status === "will_install" ? { label: t("manage.bundle.status.new"), className: "origin-text is-official" }
  : status === "will_update" ? { label: t("manage.bundle.status.update"), className: "origin-text is-external" } : { label: t("manage.bundle.status.installed"), className: "origin-text is-custom" };

export const formatShortDate = (iso?: string) => { const s = (iso || "").trim(); return s.length >= 16 && s.includes("T") ? `${s.slice(0, 10)} ${s.slice(11, 16)}` : s.slice(0, 16); };

export function formatRuleRoleSubtitle(rule: ManagedRule): string {
  const base = (rule.path || rule.displayPath || "").split("/").filter(Boolean).pop() || localizeBackendText(rule.title);
  if (rule.scope === "global") return t("manage.ruleRole.global", { name: base });
  const u = base.toUpperCase();
  return t("manage.ruleRole.workspace", { name: u === "AGENTS.MD" ? "AGENTS.md" : u === "GEMINI.MD" ? "GEMINI.md" : base });
}

export const formatAgentList = (agents: string[]) => agents.map((a) => AGENT_LABELS[a as ManageAgentId] || a).join(" / ");
export function summarizeAdvanced(agents: ManageAgentId[], subdirs: SubdirScopeEntry[]): string {
  const safe = agents.length > 0 ? agents : (["antigravity"] as ManageAgentId[]);
  const ag = safe.length === 1 && safe[0] === "antigravity" ? t("manage.scope.antigravityOnly") : safe.map((a) => AGENT_LABELS[a]).join(" / ");
  return `${ag} · ${subdirs.length > 0 ? formatSubdirCount(subdirs.length) : t("manage.scope.noSubdirs")}`;
}

export function buildInstallPathPreview(storeDisplayPath: string, slug: string, scopes: { global: boolean; workspaceIds: string[]; subdirs: SubdirScopeEntry[] }, agents: ManageAgentId[], workspaces: WorkspaceRef[]): { label: string; path: string }[] {
  const gLbl = t("manage.common.global"), cpLbl = t("manage.mech.managedCopy"), mfLbl = t("manage.mech.globalManifest"), symLbl = t("manage.mech.symlink");
  const rows = [{ label: t("manage.install.localSkillStore"), path: `${storeDisplayPath}/${slug}` }];
  const safe = agents.length > 0 ? agents : (["antigravity"] as ManageAgentId[]), has = (a: ManageAgentId) => safe.includes(a);
  if (scopes.global) {
    if (has("antigravity")) rows.push({ label: `${gLbl} · Antigravity · ${mfLbl}`, path: `~/.gemini/config/skills.json (include_only: ${slug})` });
    if (has("claude")) rows.push({ label: `${gLbl} · Claude Code · ${symLbl}`, path: `~/.claude/skills/${slug}` });
    if (has("codex")) rows.push({ label: `${gLbl} · Codex · ${symLbl}`, path: `~/.codex/skills/${slug}` });
  }
  const wsMap = new Map(workspaces.map((w) => [w.id, w]));
  const pushTarget = (prefixLbl: string, prefixPath: string) => {
    if (has("antigravity")) rows.push({ label: `${prefixLbl} · Antigravity · ${cpLbl}`, path: `${prefixPath}/.agents/skills/${slug}` });
    else if (has("codex")) rows.push({ label: `${prefixLbl} · Codex · ${symLbl}`, path: `${prefixPath}/.agents/skills/${slug}` });
    if (has("claude")) rows.push({ label: `${prefixLbl} · Claude Code · ${symLbl}`, path: `${prefixPath}/.claude/skills/${slug}` });
  };
  for (const wid of scopes.workspaceIds) { const ws = wsMap.get(wid); if (ws) pushTarget(ws.label, ws.relPath); }
  for (const sub of scopes.subdirs) { const ws = wsMap.get(sub.workspaceId), rel = sub.relDir.trim().replace(/^\/+|\/+$/g, ""); if (ws && rel) pushTarget(`${ws.label}/${rel}`, `${ws.relPath}/${rel}`); }
  return rows;
}

export const toggleIdInList = (list: string[], id: string) => list.includes(id) ? list.filter((i) => i !== id) : [...list, id];
export const toggleAgent = (list: ManageAgentId[], agent: ManageAgentId): ManageAgentId[] => list.includes(agent) ? (list.length > 1 ? list.filter((a) => a !== agent) : list) : [...list, agent];
export const addSubdir = (list: SubdirScopeEntry[], wsId: string, relRaw: string): SubdirScopeEntry[] => {
  const clean = relRaw.trim().replace(/^\/+|\/+$/g, "");
  return !wsId || !clean || clean.includes("..") || list.some((s) => s.workspaceId === wsId && s.relDir === clean) ? list : [...list, { workspaceId: wsId, relDir: clean }];
};

export function filterManageSkills(skills: ManagedSkill[], search: string, wsFilter: string): ManagedSkill[] {
  const q = search.trim().toLowerCase();
  return skills.filter((s) => (wsFilter === "all" || s.mounts.some((m) => m.workspaceId === wsFilter || m.scope === "global")) && (!q || [s.name, s.slug, s.description, s.canonicalPath].some((v) => v.toLowerCase().includes(q))));
}
export function filterManageRules(rules: ManagedRule[], search: string, wsFilter: string): ManagedRule[] {
  const q = search.trim().toLowerCase();
  return rules.filter((r) => (wsFilter === "all" || r.scope === "global" || r.workspaceId === wsFilter) && (!q || [r.title, localizeBackendText(r.title), r.displayPath, r.workspaceLabel].some((v) => v.toLowerCase().includes(q))));
}
export function filterManageFindings(findings: AuditFinding[], search: string): AuditFinding[] {
  const q = search.trim().toLowerCase();
  return !q ? findings : findings.filter((f) => [f.title, formatFindingPlainCopy(f).displayTitle, f.category, getAuditCategoryMeta(f.category).label, f.detail, f.path].some((v) => v.toLowerCase().includes(q)));
}
export const resolveEntryDisplayName = (e: { name?: string; title?: string; id: string }) => (e.name || "").trim() || (e.title || "").replace(/^(?:MCP|Plugin)\s*·\s*/i, "").trim() || e.title || e.id;
export function downloadJsonBundle(filename: string, data: unknown): void {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json;charset=utf-8" }));
  const a = document.createElement("a"); a.href = url; a.download = filename; document.body.appendChild(a); a.click(); a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
