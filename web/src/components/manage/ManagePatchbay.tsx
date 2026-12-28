import { HookEditor } from "./HookEditor";
import { ObserverSettings, type ObserverInitialData } from "./ObserverSettings";
import { ObserverHealth } from "../ObserverHealth";
import { formatGroupedInt } from "../../utils/timeLabels";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type MutableRefObject,
} from "react";
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Copy,
  Download,
  ExternalLink,
  FileText,
  Folder,
  Globe,
  Link2,
  Lock,
  Plug,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Sparkles,
  Trash2,
  Wrench,
  X,
} from "lucide-react";
import {
  ApiError,
  checkSkillUpdates,
  readUrlMockState,
  saveRuleFile,
  syncManagedCopies,
  uninstallSkill,
  updateInstalledSkill,
  updateSkillMounts,
} from "../../api/client";
import { t, useLocale } from "../../i18n/locale";
import { localizeBackendText } from "../../i18n/messages";
import type {
  AuditFinding,
  EntityUsageStats,
  ManageAgentId,
  ManagedHookEntry,
  ManagedMcpServerEntry,
  ManagedPluginEntry,
  ManagedRule,
  ManagedSkill,
  ManageInventoryResponse,
  SkillUpdateCheck,
  SubdirScopeEntry,
  WorkspaceRef,
} from "../../types/lens";
import { normalizeManageError, sanitizeServerMessage } from "../../utils/errorMessages";
import { ConfirmCallout } from "./ConfirmCallout";
import { FeedbackBanner } from "./FeedbackBanner";
import {
  formatSkillSourceSemantics,
  resolveEntryDisplayName,
} from "./manageFormatters";
import type {
  ActivePanelKeyHandler,
  CopyHandler,
  FeedbackState,
  InventoryReloadOptions,
} from "./types";

const CONTEXT_BUDGET_LIMIT = 40_000;
const TOP_ACTIVE_WORKSPACES_CAP = 8;
const POPOVER_SEARCH_RESULTS_CAP = 20;
const INLINE_MOUNT_CHIPS_CAP = 3;

export interface ManagePatchbayProps {
  inventory: ManageInventoryResponse;
  activeScopeId: string;
  expandedKey: string | null;
  search: string;
  updateMap: Record<string, SkillUpdateCheck>;
  copiedKey: string | null;
  panelKeyHandlerRef: MutableRefObject<ActivePanelKeyHandler | null>;
  onCopy: CopyHandler;
  onScopeChange: (scopeId: string) => void;
  onExpandedKeyChange: (key: string | null) => void;
  onSearchChange: (val: string) => void;
  onUpdateCheckEntry: (entry: SkillUpdateCheck) => void;
  onBatchUpdateResults: (results: SkillUpdateCheck[]) => void;
  onReloadInventory: (opts?: InventoryReloadOptions) => Promise<void>;
  onMutated: () => void;
  onOpenInstall: () => void;
  onOpenBundle: () => void;
  onOpenHealth: () => void;
  checkupActiveCount?: number;
  checkupOverdue?: boolean;
  checkupUnavailable?: boolean;
  observerData?: ObserverInitialData;
}

type ScopeSocketState = "mounted" | "inherited" | "drifted" | "empty";
type GlobalLibraryFilter = "all" | "mounted" | "unmounted";

const fmtInt = (n?: number) =>
  typeof n === "number" && Number.isFinite(n)
    ? formatGroupedInt(Math.max(0, Math.round(n)))
    : "0";

function isHostBundledSkill(sk: ManagedSkill): boolean {
  if (typeof sk.hostBundled === "boolean") return sk.hostBundled;
  if (sk.storeManaged) return false;
  if (sk.pluginName || sk.origin === "official") return true;
  const cp = (sk.canonicalPath || "").replace(/\\/g, "/").toLowerCase();
  return (
    cp.includes("/plugins/") ||
    cp.includes("/extensions/") ||
    cp.includes("/marketplace/") ||
    cp.includes("/builtin/")
  );
}

function deriveSkillMountPayload(sk: ManagedSkill) {
  const mounts = sk.mounts || [];
  const seen = new Set<string>();
  const subdirs: SubdirScopeEntry[] = [];
  for (const m of mounts) {
    if (m.scope === "subdir" && m.workspaceId && m.relDir) {
      const k = `${m.workspaceId}:${m.relDir}`;
      if (!seen.has(k)) {
        seen.add(k);
        subdirs.push({ workspaceId: m.workspaceId, relDir: m.relDir });
      }
    }
  }
  const activeAgents = Array.from(new Set(mounts.map((m) => m.agent))) as ManageAgentId[];
  return {
    global: mounts.some((m) => m.scope === "global"),
    wsIds: Array.from(
      new Set(
        mounts
          .filter((m) => m.scope === "workspace" && m.workspaceId)
          .map((m) => m.workspaceId),
      ),
    ),
    subdirs,
    agents: activeAgents.length > 0 ? activeAgents : (["antigravity"] as ManageAgentId[]),
  };
}

function resolveSkillScopeState(sk: ManagedSkill, scopeId: string): ScopeSocketState {
  const mounts = sk.mounts || [];
  const hasGlobal = mounts.some((m) => m.scope === "global");
  if (scopeId === "global") {
    if (mounts.some((m) => m.copyDrifted)) return "drifted";
    if (hasGlobal || mounts.length > 0) return "mounted";
    return "empty";
  }
  const wsMounts = mounts.filter((m) => m.scope !== "global" && m.workspaceId === scopeId);
  if (wsMounts.length > 0) {
    return wsMounts.some((m) => m.copyDrifted) ? "drifted" : "mounted";
  }
  return hasGlobal ? "inherited" : "empty";
}

function resolveSkillMountSummary(sk: ManagedSkill, wsById: Map<string, WorkspaceRef>) {
  const mounts = sk.mounts || [];
  const hasGlobal = mounts.some((m) => m.scope === "global");
  const wsLabels: string[] = [];
  const seenWs = new Set<string>();
  let drifted = false;
  for (const m of mounts) {
    if (m.copyDrifted) drifted = true;
    if (m.scope !== "global" && m.workspaceId && !seenWs.has(m.workspaceId)) {
      seenWs.add(m.workspaceId);
      const lbl = m.workspaceLabel || wsById.get(m.workspaceId)?.label || m.workspaceId;
      wsLabels.push(lbl);
    }
  }
  return {
    hasGlobal,
    wsLabels,
    drifted,
    isMountedAnywhere: hasGlobal || wsLabels.length > 0,
  };
}

function resolveUsageForScope(
  usage: EntityUsageStats | undefined,
  scopeId: string,
): { sessions: number; calls: number } {
  if (!usage) return { sessions: 0, calls: 0 };
  if (scopeId === "global") {
    return {
      sessions: usage.globalSessions || 0,
      calls: usage.globalCalls || 0,
    };
  }
  const wsStat = usage.byWorkspace?.[scopeId];
  return {
    sessions: wsStat?.sessions || 0,
    calls: wsStat?.calls || 0,
  };
}

function extractRuleFileName(rule: ManagedRule): string {
  const base = (rule.path || rule.displayPath || "").split("/").filter(Boolean).pop();
  return base || rule.title;
}

function SocketDot({ state }: { state: ScopeSocketState }) {
  return <span className={`pb-socket is-${state}`} aria-hidden="true" />;
}

interface InlineRuleEditorProps {
  rule: ManagedRule;
  copiedKey: string | null;
  panelKeyHandlerRef: MutableRefObject<ActivePanelKeyHandler | null>;
  onCopy: CopyHandler;
  onReloadInventory: (opts?: InventoryReloadOptions) => Promise<void>;
  onMutated: () => void;
}

function InlineRuleEditor({
  rule,
  copiedKey,
  panelKeyHandlerRef,
  onCopy,
  onReloadInventory,
  onMutated,
}: InlineRuleEditorProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const [draft, setDraft] = useState(rule.content);
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<FeedbackState | null>(null);

  useEffect(() => {
    setDraft(rule.content);
  }, [rule.id, rule.content]);

  const isDirty = draft !== rule.content;

  const handleSave = useCallback(async () => {
    if (rule.readOnlyOnDisk || !isDirty || saving) return;
    setSaving(true);
    setFeedback(null);
    try {
      const res = await saveRuleFile({ path: rule.path, content: draft, revision: rule.revision });
      if (!res.ok) {
        setFeedback({
          kind: "danger",
          text: sanitizeServerMessage(res.error, t("manage.rule.saveFailed")),
        });
      } else {
        setFeedback({
          kind: "success",
          text: t("manage.rule.saved", { lines: res.lines }),
          backupPaths: res.backupPath ? [res.backupPath] : undefined,
        });
        await onReloadInventory({ selectRulePath: rule.path, preserveRightMode: true });
        onMutated();
      }
    } catch (err: unknown) {
      setFeedback({
        kind: "danger",
        text: err instanceof ApiError && err.status === 409
          ? (locale === "zh-CN" ? "文件已被修改。请复制草稿，刷新后再核对。" : "The file changed on disk. Copy your draft, then refresh to compare.")
          : normalizeManageError(err, t("manage.rule.saveRetry")),
      });
    } finally {
      setSaving(false);
    }
  }, [locale, rule.readOnlyOnDisk, rule.path, rule.revision, isDirty, saving, draft, onReloadInventory, onMutated]);

  useEffect(() => {
    const h: ActivePanelKeyHandler = {
      onSave: () => {
        if (!rule.readOnlyOnDisk && isDirty && !saving) {
          void handleSave();
          return true;
        }
        return false;
      },
    };
    panelKeyHandlerRef.current = h;
    return () => {
      if (panelKeyHandlerRef.current === h) panelKeyHandlerRef.current = null;
    };
  }, [panelKeyHandlerRef, rule.readOnlyOnDisk, isDirty, saving, handleSave]);

  const pathCopyKey = `inline-rule-path-${rule.id}`;

  return (
    <div className="wb-expand-panel" data-slot="inline-rule-editor">
      <div className="wb-expand-toolbar">
        <div className="wb-expand-meta">
          <code className="wb-mono-path" title={rule.path}>
            {rule.displayPath}
          </code>
          <span className="wb-meta-sep">·</span>
          <span className="wb-mono-stat">
            {rule.lines}L · {fmtInt(rule.tokens)} tok
            {isDirty ? tx("manage.rule.unsavedSuffix") : ""}
          </span>
        </div>
        <div className="wb-expand-actions">
          <button
            type="button"
            className="wb-btn-ghost"
            onClick={() => onCopy(pathCopyKey, rule.path)}
          >
            {copiedKey === pathCopyKey ? <Check size={12} /> : <Copy size={12} />}
            <span>{tx(copiedKey === pathCopyKey ? "manage.common.copied" : "manage.common.copyPath")}</span>
          </button>
          {rule.fileUrl && (
            <a
              className="wb-btn-ghost"
              href={rule.fileUrl}
              target="_blank"
              rel="noopener noreferrer"
            >
              <ExternalLink size={12} />
              <span>{tx("manage.common.open")}</span>
            </a>
          )}
          {!rule.readOnlyOnDisk && isDirty && (
            <button
              type="button"
              className="wb-btn-ghost"
              disabled={saving}
              onClick={() => setDraft(rule.content)}
            >
              <RotateCcw size={12} />
              <span>{tx("manage.common.reset")}</span>
            </button>
          )}
          {!rule.readOnlyOnDisk && (
            <button
              type="button"
              className="wb-btn-primary"
              disabled={!isDirty || saving}
              title={tx("manage.rule.saveShortcut")}
              onClick={() => void handleSave()}
            >
              <Save size={12} />
              <span>
                {tx(
                  saving
                    ? "manage.rule.saving"
                    : isDirty
                      ? "manage.rule.saveChanges"
                      : "manage.rule.noChanges",
                )}
              </span>
            </button>
          )}
        </div>
      </div>

      {feedback && (
        <FeedbackBanner
          kind={feedback.kind}
          text={feedback.text}
          backupPaths={feedback.backupPaths}
          onDismiss={() => setFeedback(null)}
          onCopy={onCopy}
          copiedKey={copiedKey}
          copyKeyPrefix={`rule-bak-${rule.id}`}
        />
      )}

      {rule.readOnlyOnDisk ? (
        <pre className="manage-doc-pre">{rule.content}</pre>
      ) : (
        <textarea
          className="manage-doc-editor"
          value={draft}
          spellCheck={false}
          aria-label={tx("manage.rule.editAria", { title: rule.title })}
          onChange={(e) => setDraft(e.target.value)}
        />
      )}
    </div>
  );
}

function WorkspaceRecords({ usage, workspaces, skill, onScope }: {
  usage?: EntityUsageStats;
  workspaces: WorkspaceRef[];
  skill?: boolean;
  onScope: (id:string) => void;
}) {
  const zh = useLocale() === "zh-CN";
  const [all, setAll] = useState(false);
  const lookup = new Map(workspaces.map(ws => [ws.id,ws]));
  const rows = Object.entries(usage?.byWorkspace ?? {})
    .filter(([,r]) => r.sessions > 0 || r.calls > 0)
    .sort((a,b) => b[1].sessions - a[1].sessions || b[1].calls - a[1].calls);
  if (!rows.length) return null;
  const action = skill ? zh ? "条关联" : "matches" : zh ? "次调用" : "calls";
  return <section className="wb-records">
    <h4>{zh ? "哪些项目有使用记录？" : "Where was this used?"}</h4>
    {(all ? rows : rows.slice(0,3)).map(([id,stat]) => {
      const ws = lookup.get(id);
      return <button key={id} type="button" disabled={!ws} title={ws?.fullPath} onClick={() => onScope(id)}>
        <span>{ws?.label || id}</span>
        <span>{fmtInt(stat.sessions)} {zh ? "个会话" : "sessions"}</span>
        <span>{fmtInt(stat.calls)} {action}</span>
        <ChevronRight size={13} aria-hidden="true"/>
      </button>;
    })}
    {rows.length > 3 && <button type="button" aria-expanded={all} onClick={() => setAll(!all)}>
      {all ? zh ? "收起" : "Show less" : zh ? "查看全部 "+rows.length+" 个项目" : "Show all "+rows.length+" projects"}
    </button>}
    <small>{skill && (zh ? "关联记录包含技能文件读取或提及。" : "Matches include skill file reads or mentions. ")}
      {zh ? "同一会话可能涉及多个项目。" : "A session can span multiple projects."}</small>
  </section>;
}

interface InlineSkillDetailProps {
  skill: ManagedSkill;
  workspaces: WorkspaceRef[];
  updateInfo?: SkillUpdateCheck;
  copiedKey: string | null;
  busyKey: string | null;
  onCopy: CopyHandler;
  onScopeJump: (scopeId: string) => void;
  onToggleGlobalMount: (sk: ManagedSkill, nextGlobal: boolean) => Promise<void>;
  onToggleWorkspaceMount: (sk: ManagedSkill, wsId: string, mount: boolean) => Promise<void>;
  onRemoveSubdirMount: (sk: ManagedSkill, wsId: string, relDir: string) => Promise<void>;
  onHideGitExclude: (sk: ManagedSkill) => Promise<void>;
  onSyncCopies: (sk: ManagedSkill) => Promise<void>;
  onUpdateCheckEntry: (entry: SkillUpdateCheck) => void;
  onReloadInventory: (opts?: InventoryReloadOptions) => Promise<void>;
  onMutated: () => void;
}

function InlineSkillDetail({
  skill,
  workspaces,
  updateInfo,
  copiedKey,
  busyKey,
  onCopy,
  onScopeJump,
  onToggleGlobalMount,
  onToggleWorkspaceMount,
  onRemoveSubdirMount,
  onHideGitExclude,
  onSyncCopies,
  onUpdateCheckEntry,
  onReloadInventory,
  onMutated,
}: InlineSkillDetailProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);

  const [wsQuery, setWsQuery] = useState("");
  const [wsAdderOpen, setWsAdderOpen] = useState(false);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [upgrading, setUpgrading] = useState(false);
  const [showBindRemote, setShowBindRemote] = useState(false);
  const [remoteUrl, setRemoteUrl] = useState(skill.sourceUrl || "");
  const [confirmOverwriteSync, setConfirmOverwriteSync] = useState(false);
  const [confirmUninstall, setConfirmUninstall] = useState(false);
  const [removeStoreOnUninstall, setRemoveStoreOnUninstall] = useState(skill.storeManaged);
  const [uninstalling, setUninstalling] = useState(false);
  const [feedback, setFeedback] = useState<FeedbackState | null>(null);
  const adderBoxRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!wsAdderOpen) return;
    const onDocDown = (e: MouseEvent) => {
      if (adderBoxRef.current && !adderBoxRef.current.contains(e.target as Node)) {
        setWsAdderOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocDown);
    return () => document.removeEventListener("mousedown", onDocDown);
  }, [wsAdderOpen]);

  const curPayload = useMemo(() => deriveSkillMountPayload(skill), [skill]);
  const wsById = useMemo(() => new Map(workspaces.map((w) => [w.id, w])), [workspaces]);

  const unmountedWorkspaces = useMemo(() => {
    const mountedSet = new Set(curPayload.wsIds);
    const q = wsQuery.trim().toLowerCase();
    return workspaces
      .filter(
        (w) =>
          !mountedSet.has(w.id) &&
          (!q ||
            w.label.toLowerCase().includes(q) ||
            w.relPath.toLowerCase().includes(q)),
      )
      .sort(
        (a, b) =>
          (b.isCurrentRepo ? 1 : 0) - (a.isCurrentRepo ? 1 : 0) ||
          (b.runningSessionCount || 0) - (a.runningSessionCount || 0) ||
          (b.sessionCount || 0) - (a.sessionCount || 0) ||
          (b.mountedCount || 0) - (a.mountedCount || 0) ||
          a.label.localeCompare(b.label),
      )
      .slice(0, POPOVER_SEARCH_RESULTS_CAP);
  }, [workspaces, curPayload.wsIds, wsQuery]);

  const unignoredGitWorkspaces = useMemo(
    () =>
      curPayload.wsIds
        .map((wid) => wsById.get(wid))
        .filter((w): w is WorkspaceRef => Boolean(w && w.isGitRepo && w.agentsIgnored === false)),
    [curPayload.wsIds, wsById],
  );

  const driftedWsLabels = useMemo(() => {
    const names = new Set<string>();
    for (const m of skill.mounts || []) {
      if (m.copyDrifted && m.workspaceLabel) names.add(m.workspaceLabel);
    }
    return Array.from(names);
  }, [skill.mounts]);

  const handleCheckOne = async () => {
    setCheckingUpdate(true);
    setFeedback(null);
    try {
      const res = await checkSkillUpdates({
        canonicalPath: skill.canonicalPath,
        slug: skill.slug,
      });
      if (!res.ok || !res.results?.[0]) {
        setFeedback({
          kind: "danger",
          text: sanitizeServerMessage(res.error, t("manage.skill.updateCheckFailed")),
        });
      } else {
        onUpdateCheckEntry(res.results[0]);
      }
    } catch (err: unknown) {
      setFeedback({
        kind: "danger",
        text: normalizeManageError(err, t("manage.skill.updateCheckRetry")),
      });
    } finally {
      setCheckingUpdate(false);
    }
  };

  const handleUpgrade = async (explicitUrl?: string) => {
    setUpgrading(true);
    setFeedback(null);
    try {
      const res = await updateInstalledSkill({
        canonicalPath: skill.canonicalPath,
        slug: skill.slug,
        sourceUrl: explicitUrl?.trim() || undefined,
      });
      if (!res.ok) {
        setFeedback({
          kind: "danger",
          text: sanitizeServerMessage(res.error, t("manage.skill.upgradeFailed")),
        });
      } else {
        setShowBindRemote(false);
        setFeedback({
          kind: "success",
          text: t("manage.skill.upgradeDone", { lines: res.newLines }),
          backupPaths: res.backupDir ? [res.backupDir] : undefined,
        });
        await onReloadInventory({ selectSkillSlug: skill.slug, preserveRightMode: true });
        onMutated();
      }
    } catch (err: unknown) {
      setFeedback({
        kind: "danger",
        text: normalizeManageError(err, t("manage.skill.upgradeRetry")),
      });
    } finally {
      setUpgrading(false);
    }
  };

  const handleConfirmUninstall = async () => {
    setUninstalling(true);
    setFeedback(null);
    try {
      const res = await uninstallSkill({
        canonicalPath: skill.canonicalPath,
        slug: skill.slug,
        removeStore: skill.storeManaged && removeStoreOnUninstall,
      });
      if (!res.ok) {
        setFeedback({
          kind: "danger",
          text: sanitizeServerMessage(res.error, t("manage.skill.uninstallFailed")),
        });
      } else {
        setConfirmUninstall(false);
        await onReloadInventory({ preserveRightMode: true });
        onMutated();
      }
    } catch (err: unknown) {
      setFeedback({
        kind: "danger",
        text: normalizeManageError(err, t("manage.skill.uninstallRetry")),
      });
    } finally {
      setUninstalling(false);
    }
  };

  const pathCopyKey = `sk-path-${skill.id}`;
  const srcCopyKey = `sk-src-${skill.id}`;
  const preTok = skill.preloadTokens ?? Math.min(48, skill.tokens ?? 24);
  const bodyTok = skill.bodyTokens ?? skill.tokens ?? 0;
  const isBusy = busyKey !== null || upgrading || uninstalling;
  const isBundled = isHostBundledSkill(skill);

  const uniqueWsMounts = useMemo(() => {
    const byWs = new Map<string, { wsId: string; label: string; drifted: boolean; localMod: boolean }>();
    for (const m of skill.mounts || []) {
      if (m.scope !== "workspace" || !m.workspaceId) continue;
      const prev = byWs.get(m.workspaceId);
      const lbl = m.workspaceLabel || wsById.get(m.workspaceId)?.label || m.workspaceId;
      byWs.set(m.workspaceId, {
        wsId: m.workspaceId,
        label: lbl,
        drifted: Boolean(prev?.drifted || m.copyDrifted),
        localMod: Boolean(prev?.localMod || m.copyDriftKind === "local_modified"),
      });
    }
    return Array.from(byWs.values());
  }, [skill.mounts, wsById]);

  return (
    <div className="wb-expand-panel" data-slot="inline-skill-detail">
      <WorkspaceRecords usage={skill.usage} workspaces={workspaces} skill onScope={onScopeJump}/>
      <div className="wb-expand-toolbar">
        <div className="wb-expand-meta">
          <span className="wb-skill-desc">{skill.description}</span>
        </div>
        <div className="wb-expand-actions">
          <span className="wb-mono-stat">
            {formatSkillSourceSemantics(skill)} · {skill.lines}L ·{" "}
            {tx("manage.wb.tokSplit", { pre: fmtInt(preTok), body: fmtInt(bodyTok) })}
          </span>
          <button
            type="button"
            className="wb-btn-ghost"
            onClick={() => onCopy(pathCopyKey, skill.canonicalPath)}
          >
            {copiedKey === pathCopyKey ? <Check size={12} /> : <Copy size={12} />}
            <span>{tx(copiedKey === pathCopyKey ? "manage.common.copied" : "manage.common.copyPath")}</span>
          </button>
          {skill.canCheckUpdate && (
            <button
              type="button"
              className="wb-btn-ghost"
              disabled={checkingUpdate || isBusy}
              onClick={() => void handleCheckOne()}
            >
              <RefreshCw size={12} />
              <span>{tx(checkingUpdate ? "manage.skill.checking" : "manage.skill.checkUpdates")}</span>
            </button>
          )}
          {skill.storeManaged && updateInfo?.status === "update_available" && (
            <button
              type="button"
              className="wb-btn-primary"
              disabled={isBusy}
              onClick={() => void handleUpgrade()}
            >
              <RefreshCw size={12} />
              <span>{tx(upgrading ? "manage.skill.updating" : "manage.skill.updateNow")}</span>
            </button>
          )}
          {skill.storeManaged && !skill.sourceUrl && (
            <button
              type="button"
              className="wb-btn-ghost"
              onClick={() => setShowBindRemote((p) => !p)}
            >
              <Link2 size={12} />
              <span>{tx("manage.skill.bindRemote")}</span>
            </button>
          )}
          {skill.storeManaged && (
            <button
              type="button"
              className="wb-btn-ghost is-danger-ink"
              disabled={isBusy}
              onClick={() => setConfirmUninstall((p) => !p)}
            >
              <Trash2 size={12} />
              <span>{tx("manage.skill.uninstall")}</span>
            </button>
          )}
        </div>
      </div>

      {feedback && (
        <FeedbackBanner
          kind={feedback.kind}
          text={feedback.text}
          backupPaths={feedback.backupPaths}
          onDismiss={() => setFeedback(null)}
          onCopy={onCopy}
          copiedKey={copiedKey}
          copyKeyPrefix={`sk-bak-${skill.id}`}
        />
      )}

      {updateInfo && updateInfo.status !== "update_available" && (
        <div className="wb-inline-note">
          <span>
            {localizeBackendText(updateInfo.message, locale)}
            {updateInfo.remoteCommitSha
              ? ` · ${tx("manage.skill.commitPrefix", { sha: updateInfo.remoteCommitSha.slice(0, 7) })}`
              : ""}
          </span>
        </div>
      )}

      {showBindRemote && (
        <div className="wb-inline-form">
          <input
            type="text"
            className="wb-inline-input"
            value={remoteUrl}
            onChange={(e) => setRemoteUrl(e.target.value)}
            placeholder="https://github.com/owner/repo"
            aria-label={tx("manage.skill.bindRemoteAria")}
          />
          <button
            type="button"
            className="wb-btn-primary"
            disabled={!remoteUrl.trim() || upgrading}
            onClick={() => void handleUpgrade(remoteUrl)}
          >
            <span>{tx(upgrading ? "manage.skill.upgrading" : "manage.skill.bindAndUpgrade")}</span>
          </button>
          <button
            type="button"
            className="wb-btn-ghost"
            onClick={() => setShowBindRemote(false)}
          >
            <span>{tx("manage.common.cancel")}</span>
          </button>
        </div>
      )}

      {confirmOverwriteSync && (
        <ConfirmCallout
          tone="warn"
          title={tx(
            (skill.localModifiedCopyCount || 1) === 1
              ? "manage.skill.overwriteTitleSingle"
              : "manage.skill.overwriteTitlePlural",
            { count: skill.localModifiedCopyCount || 1 },
          )}
          description={tx("manage.skill.localEditsIn", {
            workspaces: driftedWsLabels.join(", "),
          })}
          confirmLabel={tx("manage.skill.confirmOverwrite")}
          busyLabel={tx("manage.status.syncing")}
          busy={isBusy}
          onConfirm={() => {
            setConfirmOverwriteSync(false);
            void onSyncCopies(skill);
          }}
          onCancel={() => setConfirmOverwriteSync(false)}
        />
      )}

      {confirmUninstall && (
        <div className="wb-confirm-box">
          <div className="wb-confirm-head">
            <strong>{tx("manage.skill.uninstallTitle", { name: skill.name })}</strong>
            <span className="text-muted">
              {tx(
                skill.storeManaged
                  ? "manage.skill.uninstallDescStore"
                  : "manage.skill.uninstallDescLocal",
              )}
            </span>
          </div>
          {skill.storeManaged && (
            <label className="wb-checkbox-line">
              <input
                type="checkbox"
                checked={removeStoreOnUninstall}
                onChange={(e) => setRemoveStoreOnUninstall(e.target.checked)}
              />
              <span>{tx("manage.skill.removeStoreCheckbox")}</span>
            </label>
          )}
          <div className="wb-expand-actions">
            <button
              type="button"
              className="wb-btn-primary"
              disabled={uninstalling}
              onClick={() => void handleConfirmUninstall()}
            >
              <span>
                {tx(uninstalling ? "manage.skill.uninstalling" : "manage.skill.confirmUninstall")}
              </span>
            </button>
            <button
              type="button"
              className="wb-btn-ghost"
              disabled={uninstalling}
              onClick={() => setConfirmUninstall(false)}
            >
              <span>{tx("manage.common.cancel")}</span>
            </button>
          </div>
        </div>
      )}

      {!isBundled && (
        <div className="wb-mounts-bar">
          <span className="wb-mounts-kicker">{tx("manage.wb.mountsLabel")}</span>
          <div className="wb-mounts-pills">
            {curPayload.global ? (
              <span className="wb-mount-pill is-active">
                <button
                  type="button"
                  className="wb-pill-jump"
                  onClick={() => onScopeJump("global")}
                >
                  <Globe size={11} aria-hidden="true" />
                  <span>{tx("manage.common.global")}</span>
                </button>
                {skill.storeManaged && (
                  <button
                    type="button"
                    className="wb-pill-remove"
                    disabled={isBusy}
                    aria-label={`${tx("manage.wb.actionUnmount")} ${tx("manage.common.global")}`}
                    onClick={() => void onToggleGlobalMount(skill, false)}
                  >
                    <X size={11} aria-hidden="true" />
                  </button>
                )}
              </span>
            ) : skill.storeManaged ? (
              <button
                type="button"
                className="wb-mount-pill-add"
                disabled={isBusy}
                onClick={() => void onToggleGlobalMount(skill, true)}
              >
                <span>{tx("manage.wb.mountGlobalAdd")}</span>
              </button>
            ) : null}

            {uniqueWsMounts.map((wm) => (
              <span
                key={wm.wsId}
                className={`wb-mount-pill is-active${wm.drifted ? " is-drifted" : ""}`}
              >
                <button
                  type="button"
                  className="wb-pill-jump"
                  onClick={() => onScopeJump(wm.wsId)}
                >
                  <Folder size={11} aria-hidden="true" />
                  <span>{wm.label}</span>
                </button>
                {wm.drifted && (
                  <button
                    type="button"
                    className="wb-pill-sync"
                    disabled={isBusy}
                    title={tx("manage.wb.actionSync")}
                    onClick={() => {
                      if (wm.localMod) setConfirmOverwriteSync(true);
                      else void onSyncCopies(skill);
                    }}
                  >
                    <RefreshCw size={10} aria-hidden="true" />
                  </button>
                )}
                {skill.storeManaged && (
                  <button
                    type="button"
                    className="wb-pill-remove"
                    disabled={isBusy}
                    aria-label={`${tx("manage.wb.actionUnmount")} ${wm.label}`}
                    onClick={() => void onToggleWorkspaceMount(skill, wm.wsId, false)}
                  >
                    <X size={11} aria-hidden="true" />
                  </button>
                )}
              </span>
            ))}

            {curPayload.subdirs.map((sd) => {
              const wsLbl = wsById.get(sd.workspaceId)?.label || sd.workspaceId;
              return (
                <span key={`${sd.workspaceId}:${sd.relDir}`} className="wb-mount-pill is-active">
                  <button
                    type="button"
                    className="wb-pill-jump"
                    onClick={() => onScopeJump(sd.workspaceId)}
                  >
                    <Folder size={11} aria-hidden="true" />
                    <span>
                      {wsLbl}/{sd.relDir}
                    </span>
                  </button>
                  {skill.storeManaged && (
                    <button
                      type="button"
                      className="wb-pill-remove"
                      disabled={isBusy}
                      aria-label={`${tx("manage.wb.actionUnmount")} ${wsLbl}/${sd.relDir}`}
                      onClick={() =>
                        void onRemoveSubdirMount(skill, sd.workspaceId, sd.relDir)
                      }
                    >
                      <X size={11} aria-hidden="true" />
                    </button>
                  )}
                </span>
              );
            })}

            {!curPayload.global &&
              uniqueWsMounts.length === 0 &&
              curPayload.subdirs.length === 0 &&
              !skill.storeManaged && (
                <span className="text-muted">{tx("manage.skill.notMountedAnywhere")}</span>
              )}

            {skill.storeManaged && workspaces.length > curPayload.wsIds.length && (
              <div className="wb-inline-adder" ref={adderBoxRef}>
                <input
                  type="text"
                  className="wb-adder-input"
                  value={wsQuery}
                  placeholder={tx("manage.wb.addWsPlaceholder")}
                  aria-label={tx("manage.scope.searchWorkspacesAria")}
                  onFocus={() => setWsAdderOpen(true)}
                  onChange={(e) => {
                    setWsQuery(e.target.value);
                    setWsAdderOpen(true);
                  }}
                  onKeyDown={(e: ReactKeyboardEvent<HTMLInputElement>) => {
                    if (e.key === "Escape") {
                      e.stopPropagation();
                      setWsAdderOpen(false);
                      setWsQuery("");
                    } else if (e.key === "Enter" && unmountedWorkspaces[0]) {
                      e.preventDefault();
                      const pick = unmountedWorkspaces[0];
                      setWsQuery("");
                      setWsAdderOpen(false);
                      void onToggleWorkspaceMount(skill, pick.id, true);
                    }
                  }}
                />
                {wsAdderOpen && (
                  <div className="wb-popover is-adder" role="listbox">
                    {unmountedWorkspaces.length === 0 ? (
                      <div className="wb-popover-empty">
                        {tx("manage.scope.noWorkspaceMatches", { query: wsQuery.trim() })}
                      </div>
                    ) : (
                      unmountedWorkspaces.map((w) => (
                        <button
                          key={w.id}
                          type="button"
                          className="wb-popover-item"
                          disabled={isBusy}
                          onClick={() => {
                            setWsQuery("");
                            setWsAdderOpen(false);
                            void onToggleWorkspaceMount(skill, w.id, true);
                          }}
                        >
                          <span className="wb-popover-item-main">
                            <Folder size={12} aria-hidden="true" />
                            <span className="wb-popover-name">{w.label}</span>
                            <span className="wb-popover-path">{w.relPath}</span>
                          </span>
                          <span className="wb-popover-meta">
                            {tx("manage.wb.scopeRowMeta", {
                              sessions: w.sessionCount || 0,
                              mounts: w.mountedCount || 0,
                            })}
                          </span>
                        </button>
                      ))
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {skill.storeManaged && unignoredGitWorkspaces.length > 0 && (
        <div className="wb-git-hint-row">
          <span className="text-muted">
            {tx(
              unignoredGitWorkspaces.length === 1
                ? "manage.scope.gitWarnSingle"
                : "manage.scope.gitWarnPlural",
              {
                count: unignoredGitWorkspaces.length,
                workspaces: unignoredGitWorkspaces.length,
                labels: unignoredGitWorkspaces.map((w) => w.label).join(", "),
              },
            )}
          </span>
          <button
            type="button"
            className="wb-btn-ghost"
            disabled={isBusy}
            onClick={() => void onHideGitExclude(skill)}
          >
            <span>{tx("manage.wb.gitHideBtn")}</span>
          </button>
        </div>
      )}

      <div className="manage-doc-sheet">
        <div className="manage-doc-bar">
          <span className="wb-mono-path" title={`${skill.canonicalPath}/SKILL.md`}>
            SKILL.md · {skill.lines}L
          </span>
          <div className="wb-expand-actions">
            <button
              type="button"
              className="wb-btn-ghost"
              onClick={() => onCopy(srcCopyKey, skill.excerpt || "")}
            >
              {copiedKey === srcCopyKey ? <Check size={12} /> : <Copy size={12} />}
              <span>
                {tx(copiedKey === srcCopyKey ? "manage.common.copied" : "manage.common.copySource")}
              </span>
            </button>
            {skill.fileUrl && (
              <a
                className="wb-btn-ghost"
                href={skill.fileUrl}
                target="_blank"
                rel="noopener noreferrer"
              >
                <ExternalLink size={12} />
                <span>{tx("manage.common.open")}</span>
              </a>
            )}
          </div>
        </div>
        <pre className="manage-doc-pre">{skill.excerpt || tx("manage.skill.noPreview")}</pre>
      </div>
    </div>
  );
}

export function ManagePatchbay({
  inventory,
  activeScopeId,
  expandedKey,
  search,
  updateMap,
  copiedKey,
  panelKeyHandlerRef,
  onCopy,
  onScopeChange,
  onExpandedKeyChange,
  onSearchChange,
  onUpdateCheckEntry,
  onBatchUpdateResults,
  onReloadInventory,
  onMutated,
  onOpenInstall,
  onOpenBundle,
  onOpenHealth,
  checkupActiveCount = 0,
  checkupOverdue = false,
  checkupUnavailable = false,
  observerData,
}: ManagePatchbayProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);

  const [scopeOpen, setScopeOpen] = useState(false);
  const [scopeQuery, setScopeQuery] = useState("");
  const [mountSkillOpen, setMountSkillOpen] = useState(false);
  const [mountSkillQuery, setMountSkillQuery] = useState("");
  const [skillFilter, setSkillFilter] = useState<"active" | "all">("active");
  const [globalLibFilter, setGlobalLibFilter] = useState<GlobalLibraryFilter>("all");
  const [bundledOpen, setBundledOpen] = useState(false);
  const [checkingAll, setCheckingAll] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [bannerErr, setBannerErr] = useState<string | null>(null);

  const scopePickerRef = useRef<HTMLDivElement | null>(null);
  const scopeInputRef = useRef<HTMLInputElement | null>(null);
  const mountSkillRef = useRef<HTMLDivElement | null>(null);
  const mountSkillInputRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);
  const updateCheckSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      updateCheckSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    setBundledOpen(false);
  }, [activeScopeId]);

  useEffect(() => {
    if (!scopeOpen) return;
    scopeInputRef.current?.focus();
    const onDown = (e: MouseEvent) => {
      if (scopePickerRef.current && !scopePickerRef.current.contains(e.target as Node)) {
        setScopeOpen(false);
      }
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [scopeOpen]);

  useEffect(() => {
    if (!mountSkillOpen) return;
    mountSkillInputRef.current?.focus();
    const onDown = (e: MouseEvent) => {
      if (mountSkillRef.current && !mountSkillRef.current.contains(e.target as Node)) {
        setMountSkillOpen(false);
      }
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [mountSkillOpen]);

  const workspaces = useMemo(() => inventory.workspaces || [], [inventory.workspaces]);
  const wsById = useMemo(() => new Map(workspaces.map((w) => [w.id, w])), [workspaces]);
  const activeWorkspace = useMemo(
    () =>
      activeScopeId === "global"
        ? null
        : workspaces.find((w) => w.id === activeScopeId) || null,
    [activeScopeId, workspaces],
  );
  const effectiveScopeId = activeWorkspace ? activeWorkspace.id : "global";
  const isGlobalMode = effectiveScopeId === "global";

  const isCurrentBoundWorkspace = (w: WorkspaceRef) =>
    Boolean(w.isCurrentRepo || (inventory.defaultWorkspaceId && w.id === inventory.defaultWorkspaceId));

  const wsSkillMountCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const sk of inventory.skills || []) {
      const seenWs = new Set<string>();
      for (const m of sk.mounts || []) {
        if (m.scope !== "global" && m.workspaceId && !seenWs.has(m.workspaceId)) {
          seenWs.add(m.workspaceId);
          counts.set(m.workspaceId, (counts.get(m.workspaceId) || 0) + 1);
        }
      }
    }
    return counts;
  }, [inventory.skills]);

  const sortedWorkspaces = useMemo(
    () =>
      [...workspaces].sort((a, b) => {
        const aCurr = isCurrentBoundWorkspace(a) ? 1 : 0;
        const bCurr = isCurrentBoundWorkspace(b) ? 1 : 0;
        if (bCurr !== aCurr) return bCurr - aCurr;
        const aM = Math.max(a.mountedCount || 0, wsSkillMountCounts.get(a.id) || 0);
        const bM = Math.max(b.mountedCount || 0, wsSkillMountCounts.get(b.id) || 0);
        const aActive = (a.sessionCount || 0) > 0 || aM > 0 ? 1 : 0;
        const bActive = (b.sessionCount || 0) > 0 || bM > 0 ? 1 : 0;
        return (
          bActive - aActive ||
          (b.runningSessionCount || 0) - (a.runningSessionCount || 0) ||
          (b.sessionCount || 0) - (a.sessionCount || 0) ||
          bM - aM ||
          a.label.localeCompare(b.label)
        );
      }),
    [workspaces, wsSkillMountCounts, inventory.defaultWorkspaceId],
  );

  const scopeDropdownItems = useMemo(() => {
    const sq = scopeQuery.trim().toLowerCase();
    if (!sq) {
      const top = sortedWorkspaces
        .filter(
          (w) =>
            w.id === effectiveScopeId ||
            isCurrentBoundWorkspace(w) ||
            (w.sessionCount || 0) > 0 ||
            (w.mountedCount || 0) > 0 ||
            (wsSkillMountCounts.get(w.id) || 0) > 0,
        )
        .slice(0, TOP_ACTIVE_WORKSPACES_CAP);
      return top.length > 0 ? top : sortedWorkspaces.slice(0, TOP_ACTIVE_WORKSPACES_CAP);
    }
    return sortedWorkspaces
      .filter(
        (w) =>
          w.label.toLowerCase().includes(sq) ||
          w.relPath.toLowerCase().includes(sq) ||
          w.fullPath.toLowerCase().includes(sq),
      )
      .slice(0, POPOVER_SEARCH_RESULTS_CAP);
  }, [scopeQuery, sortedWorkspaces, effectiveScopeId, wsSkillMountCounts, inventory.defaultWorkspaceId]);

  const q = search.trim().toLowerCase();
  const zh = locale === "zh-CN";
  const [section, setSection] = useState<"all" | "rules" | "skills" | "hooks" | "plugins">(
    () => new URLSearchParams(window.location.search).get("section") === "hooks" ? "hooks" : "all",
  );
  const [everyProject, setEveryProject] = useState(false);
  const crossProject = everyProject && (section === "rules" || section === "hooks");
  const showRules = section === "all" || section === "rules";
  const showSkills = section === "all" || section === "skills";
  const showHooks = section === "all" || section === "hooks";
  const showPlugins = section === "all" || section === "plugins";


  const scopeRules = useMemo(() => {
    const allR = inventory.rules || [];
    const inScope = allR
      .filter(
        (r) =>
          crossProject || r.scope === "global" ||
          (!isGlobalMode && r.workspaceId === effectiveScopeId),
      )
      .sort((a, b) => {
        if (!isGlobalMode && a.scope !== b.scope) {
          return a.scope === "workspace" ? -1 : 1;
        }
        return a.title.localeCompare(b.title);
      });
    if (!q) return inScope;
    return inScope.filter((r) =>
      [r.title, localizeBackendText(r.title, locale), r.displayPath, r.workspaceLabel, r.content].some((v) =>
        v.toLowerCase().includes(q),
      ),
    );
  }, [inventory.rules, isGlobalMode, effectiveScopeId, q, locale, crossProject]);

  const allSkills = useMemo(() => inventory.skills || [], [inventory.skills]);
  const userSkills = useMemo(
    () => allSkills.filter((sk) => !isHostBundledSkill(sk)),
    [allSkills],
  );
  const hostBundledSkills = useMemo(
    () => allSkills.filter((sk) => isHostBundledSkill(sk)),
    [allSkills],
  );

  const activeAllSkillsInScope = useMemo(
    () =>
      allSkills.filter((sk) => {
        if (isGlobalMode) {
          return (sk.mounts || []).some((m) => m.scope === "global");
        }
        return resolveSkillScopeState(sk, effectiveScopeId) !== "empty";
      }),
    [allSkills, isGlobalMode, effectiveScopeId],
  );

  const activeUserSkillsInProject = useMemo(
    () =>
      isGlobalMode
        ? []
        : userSkills.filter((sk) => resolveSkillScopeState(sk, effectiveScopeId) !== "empty"),
    [userSkills, isGlobalMode, effectiveScopeId],
  );

  const mountableStoreSkills = useMemo(() => {
    if (isGlobalMode) return [];
    const mq = mountSkillQuery.trim().toLowerCase();
    return userSkills
      .filter((sk) => {
        if (!sk.storeManaged) return false;
        const st = resolveSkillScopeState(sk, effectiveScopeId);
        if (st !== "empty") return false;
        return (
          !mq ||
          sk.name.toLowerCase().includes(mq) ||
          sk.slug.toLowerCase().includes(mq) ||
          sk.description.toLowerCase().includes(mq)
        );
      })
      .slice(0, POPOVER_SEARCH_RESULTS_CAP);
  }, [userSkills, isGlobalMode, effectiveScopeId, mountSkillQuery]);

  const libraryStats = useMemo(() => {
    let globalCount = 0;
    let wsOnlyCount = 0;
    let unmountedCount = 0;
    for (const sk of userSkills) {
      const sum = resolveSkillMountSummary(sk, wsById);
      if (sum.hasGlobal) globalCount += 1;
      else if (sum.wsLabels.length > 0) wsOnlyCount += 1;
      else unmountedCount += 1;
    }
    return {
      total: userSkills.length,
      mountedTotal: globalCount + wsOnlyCount,
      globalCount,
      wsOnlyCount,
      unmountedCount,
    };
  }, [userSkills, wsById]);

  const effectiveProjectSkillMode: "active" | "all" =
    q || activeUserSkillsInProject.length === 0 ? "all" : skillFilter;

  const displayedUserSkills = useMemo(() => {
    if (isGlobalMode) {
      const byLib = userSkills.filter((sk) => {
        if (q) return true;
        const sum = resolveSkillMountSummary(sk, wsById);
        if (globalLibFilter === "mounted") return sum.isMountedAnywhere;
        if (globalLibFilter === "unmounted") return !sum.isMountedAnywhere;
        return true;
      });
      const filtered = !q
        ? byLib
        : byLib.filter((s) =>
            [s.name, s.slug, s.description].some((v) => v.toLowerCase().includes(q)),
          );
      return [...filtered].sort((a, b) => {
        const sa = resolveSkillMountSummary(a, wsById);
        const sb = resolveSkillMountSummary(b, wsById);
        const ra = sa.drifted ? 0 : sa.hasGlobal ? 1 : sa.wsLabels.length > 0 ? 2 : 3;
        const rb = sb.drifted ? 0 : sb.hasGlobal ? 1 : sb.wsLabels.length > 0 ? 2 : 3;
        if (ra !== rb) return ra - rb;
        const ca = a.usage?.globalCalls || 0;
        const cb = b.usage?.globalCalls || 0;
        if (cb !== ca) return cb - ca;
        return a.slug.localeCompare(b.slug);
      });
    }

    const base =
      effectiveProjectSkillMode === "active" ? activeUserSkillsInProject : userSkills;
    const filtered = !q
      ? base
      : base.filter((s) =>
          [s.name, s.slug, s.description].some((v) => v.toLowerCase().includes(q)),
        );
    const stateRank: Record<ScopeSocketState, number> = {
      drifted: 0,
      mounted: 1,
      inherited: 2,
      empty: 3,
    };
    return [...filtered].sort((a, b) => {
      const sa = resolveSkillScopeState(a, effectiveScopeId);
      const sb = resolveSkillScopeState(b, effectiveScopeId);
      if (stateRank[sa] !== stateRank[sb]) return stateRank[sa] - stateRank[sb];
      const ua = resolveUsageForScope(a.usage, effectiveScopeId).sessions;
      const ub = resolveUsageForScope(b.usage, effectiveScopeId).sessions;
      if (ub !== ua) return ub - ua;
      return a.slug.localeCompare(b.slug);
    });
  }, [
    isGlobalMode,
    userSkills,
    wsById,
    globalLibFilter,
    q,
    effectiveProjectSkillMode,
    activeUserSkillsInProject,
    effectiveScopeId,
  ]);

  const matchingHostBundledSkills = useMemo(() => {
    const filtered = !q
      ? hostBundledSkills
      : hostBundledSkills.filter((s) =>
          [s.name, s.slug, s.description, s.pluginName || ""].some((v) =>
            v.toLowerCase().includes(q),
          ),
        );
    return [...filtered].sort((a, b) => {
      const ca = isGlobalMode
        ? a.usage?.globalCalls || 0
        : resolveUsageForScope(a.usage, effectiveScopeId).calls;
      const cb = isGlobalMode
        ? b.usage?.globalCalls || 0
        : resolveUsageForScope(b.usage, effectiveScopeId).calls;
      if (cb !== ca) return cb - ca;
      return a.slug.localeCompare(b.slug);
    });
  }, [hostBundledSkills, q, isGlobalMode, effectiveScopeId]);

  const bundledAwakenedInProject = useMemo(
    () =>
      isGlobalMode
        ? 0
        : hostBundledSkills.filter(
            (sk) => resolveUsageForScope(sk.usage, effectiveScopeId).sessions > 0,
          ).length,
    [hostBundledSkills, isGlobalMode, effectiveScopeId],
  );

  const bundledPreTokTotal = useMemo(
    () =>
      hostBundledSkills.reduce(
        (acc, sk) => acc + (sk.preloadTokens ?? Math.min(48, sk.tokens ?? 24)),
        0,
      ),
    [hostBundledSkills],
  );

  const mcpServers: ManagedMcpServerEntry[] = useMemo(
    () =>
      (inventory.mcpServers || []).filter(
        (m) =>
          !q ||
          [resolveEntryDisplayName(m), m.title || "", m.subtitle || "", m.pluginName || ""].some(
            (v) => v.toLowerCase().includes(q),
          ),
      ),
    [inventory.mcpServers, q],
  );

  const plugins: ManagedPluginEntry[] = useMemo(
    () =>
      (inventory.plugins || []).filter(
        (p) =>
          !q ||
          [resolveEntryDisplayName(p), p.title || "", p.subtitle || ""].some((v) =>
            v.toLowerCase().includes(q),
          ),
      ),
    [inventory.plugins, q],
  );

  const scopeHooks: ManagedHookEntry[] = useMemo(
    () =>
      (inventory.hooks || []).filter(
        (h) =>
          (crossProject || h.scope === "global" ||
            (!isGlobalMode && h.workspaceId === effectiveScopeId)) &&
          (!q ||
            [h.name, h.eventName, h.commandSummary, h.displayPath, h.agent, h.matcher || "", h.command || ""].some((v) =>
              v.toLowerCase().includes(q),
            )),
      ),
    [inventory.hooks, isGlobalMode, effectiveScopeId, q, crossProject],
  );

  const scopeSessions = isGlobalMode ? 0 : activeWorkspace?.sessionCount ?? 0;
  const scopeRunningSessions = isGlobalMode ? 0 : activeWorkspace?.runningSessionCount ?? 0;

  const telemetrySummary = useMemo(() => {
    const unfilteredScopeRules = (inventory.rules || []).filter(
      (r) =>
        r.scope === "global" ||
        (!isGlobalMode && r.workspaceId === effectiveScopeId),
    );
    const rulesTok = unfilteredScopeRules.reduce((acc, r) => acc + (r.tokens || 0), 0);
    const skillsPreTok = activeAllSkillsInScope.reduce(
      (acc, sk) => acc + (sk.preloadTokens ?? Math.min(48, sk.tokens ?? 24)),
      0,
    );
    const skillsBodyTok = activeAllSkillsInScope.reduce(
      (acc, sk) => acc + (sk.bodyTokens ?? sk.tokens ?? 0),
      0,
    );
    const mcpTok = (inventory.mcpServers || []).reduce((acc, m) => acc + (m.tokens || 0), 0);

    const preloadTotal = rulesTok + skillsPreTok + mcpTok;
    const wakeTotal = rulesTok + skillsBodyTok + mcpTok;
    const preloadPct = Math.min(
      100,
      Math.round((preloadTotal / CONTEXT_BUDGET_LIMIT) * 1000) / 10,
    );

    const projectDirectUserMounts = isGlobalMode
      ? []
      : userSkills.filter((sk) => {
          const st = resolveSkillScopeState(sk, effectiveScopeId);
          return st === "mounted" || st === "drifted";
        });

    const idleProjectMounts =
      !isGlobalMode && scopeSessions > 0
        ? projectDirectUserMounts.filter(
            (sk) => resolveUsageForScope(sk.usage, effectiveScopeId).sessions === 0,
          )
        : [];
    const idlePreTok = idleProjectMounts.reduce(
      (acc, sk) => acc + (sk.preloadTokens ?? Math.min(48, sk.tokens ?? 24)),
      0,
    );
    const idleBodyTok = idleProjectMounts.reduce(
      (acc, sk) => acc + (sk.bodyTokens ?? sk.tokens ?? 0),
      0,
    );

    return {
      rulesTok,
      skillsPreTok,
      mcpTok,
      preloadTotal,
      wakeTotal,
      preloadPct,
      rulesBarPct: Math.min(100, (rulesTok / CONTEXT_BUDGET_LIMIT) * 100),
      skillsBarPct: Math.min(100, (skillsPreTok / CONTEXT_BUDGET_LIMIT) * 100),
      mcpBarPct: Math.min(100, (mcpTok / CONTEXT_BUDGET_LIMIT) * 100),
      directMountCount: projectDirectUserMounts.length,
      idleCount: idleProjectMounts.length,
      idlePreTok,
      idleBodyTok,
    };
  }, [
    inventory.rules,
    inventory.mcpServers,
    isGlobalMode,
    effectiveScopeId,
    activeAllSkillsInScope,
    userSkills,
    scopeSessions,
  ]);

  const mutateSkillScopes = async (
    sk: ManagedSkill,
    mutator: (cur: ReturnType<typeof deriveSkillMountPayload>) => {
      global: boolean;
      wsIds: string[];
      subdirs: SubdirScopeEntry[];
    },
    opts?: { excludeInGitInfo?: boolean },
  ) => {
    if (busyKey) return;
    setBusyKey(sk.id);
    setBannerErr(null);
    try {
      const cur = deriveSkillMountPayload(sk);
      const next = mutator(cur);
      const res = await updateSkillMounts({
        canonicalPath: sk.canonicalPath,
        slug: sk.slug,
        scopes: {
          global: next.global,
          workspaceIds: next.wsIds,
          subdirs: next.subdirs,
        },
        agents: cur.agents,
        excludeInGitInfo: opts?.excludeInGitInfo,
      });
      if (!res.ok) {
        setBannerErr(sanitizeServerMessage(res.error, tx("manage.skill.scopeUpdateFailed")));
      } else {
        await onReloadInventory({ selectSkillSlug: sk.slug, preserveRightMode: true });
        onMutated();
      }
    } catch (err: unknown) {
      setBannerErr(normalizeManageError(err, tx("manage.skill.scopeUpdateRetry")));
    } finally {
      if (mountedRef.current) setBusyKey(null);
    }
  };

  const handleToggleGlobalMount = (sk: ManagedSkill, nextGlobal: boolean) =>
    mutateSkillScopes(sk, (cur) => ({
      global: nextGlobal,
      wsIds: cur.wsIds,
      subdirs: cur.subdirs,
    }));

  const handleToggleWorkspaceMount = (sk: ManagedSkill, wsId: string, mount: boolean) =>
    mutateSkillScopes(sk, (cur) => ({
      global: cur.global,
      wsIds: mount
        ? Array.from(new Set([...cur.wsIds, wsId]))
        : cur.wsIds.filter((id) => id !== wsId),
      subdirs: mount ? cur.subdirs : cur.subdirs.filter((sd) => sd.workspaceId !== wsId),
    }));

  const handleRemoveSubdirMount = (sk: ManagedSkill, wsId: string, relDir: string) =>
    mutateSkillScopes(sk, (cur) => ({
      global: cur.global,
      wsIds: cur.wsIds,
      subdirs: cur.subdirs.filter(
        (sd) => !(sd.workspaceId === wsId && sd.relDir === relDir),
      ),
    }));

  const handleHideGitExclude = (sk: ManagedSkill) =>
    mutateSkillScopes(
      sk,
      (cur) => ({ global: cur.global, wsIds: cur.wsIds, subdirs: cur.subdirs }),
      { excludeInGitInfo: true },
    );

  const handleSyncCopies = async (sk: ManagedSkill) => {
    if (busyKey) return;
    setBusyKey(sk.id);
    setBannerErr(null);
    try {
      const res = await syncManagedCopies({
        canonicalPath: sk.canonicalPath,
        slug: sk.slug,
      });
      if (!res.ok) {
        setBannerErr(sanitizeServerMessage(res.error, tx("manage.skill.syncCopiesFailed")));
      } else {
        await onReloadInventory({ selectSkillSlug: sk.slug, preserveRightMode: true });
        onMutated();
      }
    } catch (err: unknown) {
      setBannerErr(normalizeManageError(err, tx("manage.skill.syncCopiesRetry")));
    } finally {
      if (mountedRef.current) setBusyKey(null);
    }
  };

  const handleCheckAll = async () => {
    if (!mountedRef.current) return;
    const seq = ++updateCheckSeqRef.current;
    setCheckingAll(true);
    setBannerErr(null);
    try {
      const res = await checkSkillUpdates({ checkAll: true });
      if (seq !== updateCheckSeqRef.current || !mountedRef.current) return;
      if (!res.ok) {
        setBannerErr(sanitizeServerMessage(res.error, tx("manage.rail.checkUpdatesFailed")));
      } else {
        onBatchUpdateResults(res.results || []);
      }
    } catch (err: unknown) {
      if (seq === updateCheckSeqRef.current && mountedRef.current) {
        setBannerErr(normalizeManageError(err, tx("manage.rail.checkUpdatesRetry")));
      }
    } finally {
      if (seq === updateCheckSeqRef.current && mountedRef.current) {
        setCheckingAll(false);
      }
    }
  };

  const findings: AuditFinding[] = inventory.auditFindings || [];
  const toggleExpand = (key: string) =>
    onExpandedKeyChange(expandedKey === key ? null : key);

  const catalog = (inventory.codexCatalog || []).filter(entry =>
    !q || [entry.name, entry.path, entry.plugin, entry.description].some(v => v.toLowerCase().includes(q))
  );
  const systemCount = catalog.filter(entry => entry.kind === "system").length;
  const skillCount = displayedUserSkills.length + matchingHostBundledSkills.length + catalog.length;
  const pluginCount = mcpServers.length + plugins.length;
  const mcpPluginHookCount = (showPlugins ? pluginCount : 0) + (showHooks ? scopeHooks.length : 0);
  const filteredTotal = (showRules ? scopeRules.length : 0) + (showSkills ? skillCount : 0) + mcpPluginHookCount;
  const categories = [
    ["all", zh ? "全部" : "All", null],
    ["rules", zh ? "规则" : "Rules", scopeRules.length],
    ["skills", zh ? "技能" : "Skills", skillCount],
    ["hooks", "Hooks", scopeHooks.length],
    ["plugins", zh ? "插件与 MCP" : "Plugins & MCP", pluginCount],
  ] as const;

  const renderProjectSkillUsage = (
    usage: EntityUsageStats | undefined,
    st: ScopeSocketState,
  ) => {
    if (!inventory.usageTelemetry) return <span className="wb-usage-muted">—</span>;
    if (scopeSessions <= 0) {
      return <span className="wb-usage-muted">{tx("manage.wb.noSessionsYet")}</span>;
    }
    const { sessions: hits, calls } = resolveUsageForScope(usage, effectiveScopeId);
    if (hits > 0) {
      const pct = Math.min(100, Math.round((hits / Math.max(1, scopeSessions)) * 100));
      const title =
        calls > 0
          ? `${tx("manage.wb.hitRate", { hits, total: scopeSessions, pct })} · ${tx("manage.wb.callsSuffix", { calls })}`
          : undefined;
      return (
        <span className="wb-usage-meter" title={title}>
          <span className="wb-freq-track" aria-hidden="true">
            <span className="wb-freq-fill" style={{ width: `${pct}%` }} />
          </span>
          <span className="wb-usage-text">
            {tx("manage.wb.hitRate", { hits, total: scopeSessions, pct })}
          </span>
        </span>
      );
    }
    if (st === "mounted" || st === "drifted") {
      return (
        <span className="wb-idle-pill">
          {tx("manage.wb.idleBadge", { total: scopeSessions })}
        </span>
      );
    }
    if (st === "inherited") {
      return (
        <span className="wb-usage-muted">
          {tx("manage.wb.inheritedQuietZero", { total: scopeSessions })}
        </span>
      );
    }
    return <span className="wb-usage-muted">{tx("manage.wb.tagStoreOnly")}</span>;
  };

  const renderRecords = (usage: EntityUsageStats | undefined, skill: boolean) => {
    if (!inventory.usageTelemetry || !usage) return <span className="wb-usage-muted">—</span>;
    const { calls, sessions } = resolveUsageForScope(usage, effectiveScopeId);
    if (!calls && !sessions) return <span className="wb-usage-muted">—</span>;
    const action = skill ? zh ? "条关联" : "matches" : zh ? "次调用" : "calls";
    return <span className="wb-usage-text">
      {fmtInt(calls)} {action} · {fmtInt(sessions)} {zh ? "会话" : "sessions"}
    </span>;
  };

  const globalRulesCount = (inventory.rules || []).filter((r) => r.scope === "global").length;
  const globalHooksCount = (inventory.hooks || []).filter((h) => h.scope === "global").length;
  const showBundledList = Boolean(q) || bundledOpen;

  return (
    <section
      className="wb-stage"
      data-slot="config-patchbay"
      aria-label={tx("manage.patchbay.ariaLabel")}
    >
      <div className="wb-canvas">
        <header className="wb-topbar">
          <div className="wb-scope-picker" ref={scopePickerRef}>
            <button
              type="button"
              data-slot="scope-switcher-trigger"
              className="wb-scope-btn"
              aria-haspopup="listbox"
              aria-expanded={scopeOpen}
              aria-label={tx("manage.wb.scopeAria")}
              onClick={() => {
                setScopeOpen((p) => !p);
                setScopeQuery("");
              }}
            >
              {activeWorkspace ? (
                <Folder size={14} className="icon-shrink" aria-hidden="true" />
              ) : (
                <Globe size={14} className="icon-shrink" aria-hidden="true" />
              )}
              <span className="wb-scope-btn-name">
                {activeWorkspace
                  ? activeWorkspace.label
                  : tx("manage.wb.globalLibraryTitle")}
              </span>
              {activeWorkspace && isCurrentBoundWorkspace(activeWorkspace) && (
                <span className="wb-repo-badge">{tx("manage.wb.currentRepoBadge")}</span>
              )}
              <span className="wb-scope-btn-sub">
                {activeWorkspace
                  ? activeWorkspace.relPath
                  : tx("manage.wb.globalLibrarySub")}
              </span>
              <ChevronDown size={13} className="icon-shrink" aria-hidden="true" />
            </button>

            {scopeOpen && (
              <div className="wb-popover is-scope" role="listbox">
                <div className="wb-popover-search">
                  <Search size={13} className="wb-popover-search-icon" aria-hidden="true" />
                  <input
                    ref={scopeInputRef}
                    type="text"
                    className="wb-popover-input"
                    value={scopeQuery}
                    placeholder={tx("manage.wb.scopeSearchPlaceholder")}
                    aria-label={tx("manage.wb.scopeSearchAria")}
                    onChange={(e) => setScopeQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Escape") {
                        e.stopPropagation();
                        setScopeOpen(false);
                      } else if (e.key === "Enter" && scopeQuery.trim() && scopeDropdownItems[0]) {
                        e.preventDefault();
                        onScopeChange(scopeDropdownItems[0].id);
                        setScopeOpen(false);
                      }
                    }}
                  />
                </div>

                {!scopeQuery.trim() && (
                  <button
                    type="button"
                    role="option"
                    aria-selected={isGlobalMode}
                    className={`wb-popover-item${isGlobalMode ? " is-selected" : ""}`}
                    onClick={() => {
                      onScopeChange("global");
                      setScopeOpen(false);
                    }}
                  >
                    <span className="wb-popover-item-main">
                      <Globe size={13} aria-hidden="true" />
                      <span className="wb-popover-name">
                        {tx("manage.wb.globalLibraryTitle")}
                      </span>
                      <span className="wb-popover-path">
                        {tx("manage.wb.globalLibrarySub")}
                      </span>
                    </span>
                    <span className="wb-popover-meta">
                      {tx("manage.wb.globalRowMeta", {
                        rules: globalRulesCount,
                        skills: userSkills.length,
                      })}
                    </span>
                  </button>
                )}

                <div className="wb-popover-group-label">
                  {scopeQuery.trim()
                    ? tx("manage.wb.scopeMatchesGroup", { count: scopeDropdownItems.length })
                    : tx("manage.wb.scopeActiveGroup")}
                </div>

                <div className="wb-popover-list">
                  {scopeDropdownItems.length === 0 ? (
                    <div className="wb-popover-empty">
                      {tx("manage.wb.scopeNoMatch", { query: scopeQuery.trim() })}
                    </div>
                  ) : (
                    scopeDropdownItems.map((w) => {
                      const mCnt = Math.max(
                        w.mountedCount || 0,
                        wsSkillMountCounts.get(w.id) || 0,
                      );
                      const isCurr = isCurrentBoundWorkspace(w);
                      return (
                        <button
                          key={w.id}
                          type="button"
                          role="option"
                          aria-selected={effectiveScopeId === w.id}
                          className={`wb-popover-item${effectiveScopeId === w.id ? " is-selected" : ""}`}
                          onClick={() => {
                            onScopeChange(w.id);
                            setScopeOpen(false);
                          }}
                        >
                          <span className="wb-popover-item-main">
                            <Folder size={13} aria-hidden="true" />
                            <span className="wb-popover-name">{w.label}</span>
                            {isCurr && (
                              <span className="wb-repo-badge">
                                {tx("manage.wb.currentRepoBadge")}
                              </span>
                            )}
                            <span className="wb-popover-path">{w.relPath}</span>
                          </span>
                          <span className="wb-popover-meta">
                            {tx("manage.wb.scopeRowMeta", {
                              sessions: w.sessionCount || 0,
                              mounts: mCnt,
                            })}
                          </span>
                        </button>
                      );
                    })
                  )}
                </div>

                {!scopeQuery.trim() && workspaces.length > scopeDropdownItems.length && (
                  <div className="wb-popover-footer">
                    {tx("manage.wb.scopeMoreHint", {
                      shown: scopeDropdownItems.length,
                      total: workspaces.length,
                    })}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="pb-actions">
            <div className="pb-search-box">
              <Search size={13} className="pb-search-icon" aria-hidden="true" />
              <input
                type="text"
                className="pb-search-input"
                value={search}
                onChange={(e) => onSearchChange(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Escape" && search) {
                    e.preventDefault();
                    e.stopPropagation();
                    onSearchChange("");
                  }
                }}
                placeholder={tx("manage.patchbay.searchPlaceholder")}
                aria-label={tx("manage.patchbay.searchAria")}
              />
              {search && (
                <button
                  type="button"
                  className="pb-search-clear"
                  onClick={() => onSearchChange("")}
                  aria-label={tx("manage.rail.clearSearch")}
                >
                  <X size={12} aria-hidden="true" />
                </button>
              )}
            </div>

            <button
              type="button"
              data-manage-tab="health"
              className={`pb-health-btn${findings.length > 0 || checkupActiveCount > 0 || checkupOverdue ? " has-issues" : ""}`}
              onClick={onOpenHealth}
            >
              <AlertTriangle size={13} aria-hidden="true" />
              <span>
                {checkupUnavailable ? (locale === "zh-CN" ? "体检摘要不可用" : "Checkup unavailable")
                  : checkupActiveCount > 0
                  ? tx("manage.patchbay.cleanupBtn", { count: checkupActiveCount })
                  : locale === "zh-CN"
                    ? checkupOverdue ? "周检待运行" : "健康体检"
                    : checkupOverdue ? "Checkup due" : "Checkup"}
              </span>
            </button>

            <button
              type="button"
              data-action="check-all-updates"
              className="pb-action-btn"
              disabled={checkingAll}
              onClick={() => void handleCheckAll()}
              aria-label={tx("manage.rail.checkAllUpdates")}
              title={tx("manage.rail.checkAllUpdates")}
            >
              <RefreshCw size={13} aria-hidden="true" />
            </button>

            <button type="button" className="pb-action-btn" onClick={onOpenBundle}>
              <Download size={13} aria-hidden="true" />
              <span>{tx("manage.patchbay.bundleBtn")}</span>
            </button>

            <button type="button" className="pb-action-btn is-primary" onClick={onOpenInstall}>
              <Plus size={13} aria-hidden="true" />
              <span>{tx("manage.patchbay.installBtn")}</span>
            </button>
          </div>
        </header>

        <div className="br-config-tabs">
          {categories.map(([id, label, count]) => <button key={id} aria-pressed={section === id}
            data-config-section={id} onClick={() => {setSection(id); setEveryProject(false);}}>
            {label}{count !== null && <span>{count}</span>}
          </button>)}
        </div>
        {(section === "rules" || section === "hooks") && <label className="br-every">
          <input type="checkbox" checked={everyProject} onChange={e => setEveryProject(e.target.checked)} />
          {zh ? "包括其他项目" : "Include other projects"}
        </label>}
        <details className="br-usage">
          <summary>{zh ? "上下文估算与使用记录" : "Context estimates and usage"}</summary>
          {inventory.usageTelemetry && <p>{zh
            ? "展开 Skill 或 MCP 可按项目查看使用记录。Skill 关联包含读取或提及。没有记录时，无法据此判断是否使用过。"
            : "Open a skill or MCP server to see workspace records. Skill matches include reads or mentions. Missing records leave usage unknown."}</p>}
        {!inventory.usageTelemetry ? <p>{zh ? "暂无使用统计" : "No usage data yet"}</p> : isGlobalMode ? (
          <div className="wb-telemetry-strip" data-slot="scope-telemetry-strip">
            <div className="wb-telemetry-metrics is-global-grid">
              <div className="wb-stat-block">
                <span className="wb-stat-label">{tx("manage.wb.statGlobalBaseline")}</span>
                <span className="wb-stat-value">
                  {tx("manage.wb.statPreloadValue", {
                    used: fmtInt(telemetrySummary.preloadTotal),
                    limit: fmtInt(CONTEXT_BUDGET_LIMIT),
                    pct: telemetrySummary.preloadPct,
                  })}
                </span>
                {tx("manage.wb.statGlobalBaselineHint") && (
                  <span className="wb-stat-hint">{tx("manage.wb.statGlobalBaselineHint")}</span>
                )}
              </div>

              <div className="wb-stat-block">
                <span className="wb-stat-label">{tx("manage.wb.statSkillLibrary")}</span>
                <span className="wb-stat-value">
                  {tx("manage.wb.statSkillLibraryValue", {
                    total: fmtInt(libraryStats.total),
                  })}
                </span>
                <span className="wb-stat-hint">
                  {tx("manage.wb.statSkillLibrarySplit", {
                    global: libraryStats.globalCount,
                    workspace: libraryStats.wsOnlyCount,
                    unmounted: libraryStats.unmountedCount,
                  })}
                </span>
              </div>

              <div className="wb-stat-block">
                <span className="wb-stat-label">{tx("manage.wb.statGlobalMcp")}</span>
                <span className="wb-stat-value">
                  {tx("manage.wb.statGlobalMcpValue", {
                    mcp: (inventory.mcpServers || []).length,
                    plugins: (inventory.plugins || []).length,
                  })}
                </span>
                <span className="wb-stat-hint">
                  {tx("manage.wb.statGlobalMcpHooksHint", {
                    hooks: globalHooksCount,
                  })}
                </span>
              </div>
            </div>

            <div className="wb-budget-bar-row">
              <div className="wb-budget-track" aria-hidden="true">
                {telemetrySummary.rulesBarPct > 0 && (
                  <span
                    className="wb-budget-seg is-rules"
                    style={{ width: `${Math.max(1.5, telemetrySummary.rulesBarPct)}%` }}
                  />
                )}
                {telemetrySummary.skillsBarPct > 0 && (
                  <span
                    className="wb-budget-seg is-skills"
                    style={{ width: `${Math.max(1.5, telemetrySummary.skillsBarPct)}%` }}
                  />
                )}
                {telemetrySummary.mcpBarPct > 0 && (
                  <span
                    className="wb-budget-seg is-mcp"
                    style={{ width: `${Math.max(1.5, telemetrySummary.mcpBarPct)}%` }}
                  />
                )}
              </div>
              <span className="wb-budget-caption">
                {tx("manage.wb.budgetLegend", {
                  rules: fmtInt(telemetrySummary.rulesTok),
                  skills: fmtInt(telemetrySummary.skillsPreTok),
                  mcp: fmtInt(telemetrySummary.mcpTok),
                })}
              </span>
            </div>
          </div>
        ) : (
          <div className="wb-telemetry-strip" data-slot="scope-telemetry-strip">
            <div className="wb-telemetry-metrics">
              <div className="wb-stat-block">
                <span className="wb-stat-label">{tx("manage.wb.statProjectSessions")}</span>
                <span className="wb-stat-value">
                  {fmtInt(scopeSessions)}
                  {scopeRunningSessions > 0 && (
                    <span className="wb-live-pill">
                      {tx("manage.wb.statSessionsLive", { count: scopeRunningSessions })}
                    </span>
                  )}
                </span>
              </div>

              <div className="wb-stat-block">
                <span className="wb-stat-label">{tx("manage.wb.statPreload")}</span>
                <span className="wb-stat-value">
                  {tx("manage.wb.statPreloadValue", {
                    used: fmtInt(telemetrySummary.preloadTotal),
                    limit: fmtInt(CONTEXT_BUDGET_LIMIT),
                    pct: telemetrySummary.preloadPct,
                  })}
                </span>
              </div>

              <div className="wb-stat-block">
                <span className="wb-stat-label">{tx("manage.wb.statWakeCeiling")}</span>
                <span className="wb-stat-value">
                  {tx("manage.wb.statWakeValue", {
                    tokens: fmtInt(telemetrySummary.wakeTotal),
                  })}
                </span>
              </div>

              <div className="wb-stat-block">
                <span className="wb-stat-label">{tx("manage.wb.statMountHealth")}</span>
                <span
                  className={`wb-stat-value${telemetrySummary.idleCount > 0 ? " is-attention" : ""}`}
                >
                  {scopeSessions <= 0
                    ? tx("manage.wb.statMountHealthNoSess", {
                        count: telemetrySummary.directMountCount,
                      })
                    : telemetrySummary.idleCount > 0
                      ? tx("manage.wb.statUnusedWarn", {
                          count: telemetrySummary.idleCount,
                          pre: fmtInt(telemetrySummary.idlePreTok),
                          body: fmtInt(telemetrySummary.idleBodyTok),
                        })
                      : telemetrySummary.directMountCount > 0
                        ? tx("manage.wb.statUnusedClean", {
                            active: telemetrySummary.directMountCount,
                          })
                        : tx("manage.wb.statMountHealthBaselineOnly", {
                            count: 0,
                          })}
                </span>
              </div>
            </div>

            <div className="wb-budget-bar-row">
              <div className="wb-budget-track" aria-hidden="true">
                {telemetrySummary.rulesBarPct > 0 && (
                  <span
                    className="wb-budget-seg is-rules"
                    style={{ width: `${Math.max(1.5, telemetrySummary.rulesBarPct)}%` }}
                  />
                )}
                {telemetrySummary.skillsBarPct > 0 && (
                  <span
                    className="wb-budget-seg is-skills"
                    style={{ width: `${Math.max(1.5, telemetrySummary.skillsBarPct)}%` }}
                  />
                )}
                {telemetrySummary.mcpBarPct > 0 && (
                  <span
                    className="wb-budget-seg is-mcp"
                    style={{ width: `${Math.max(1.5, telemetrySummary.mcpBarPct)}%` }}
                  />
                )}
              </div>
              <span className="wb-budget-caption">
                {tx("manage.wb.budgetLegend", {
                  rules: fmtInt(telemetrySummary.rulesTok),
                  skills: fmtInt(telemetrySummary.skillsPreTok),
                  mcp: fmtInt(telemetrySummary.mcpTok),
                })}
              </span>
            </div>
          </div>
        )}

        </details>

        {bannerErr && (
          <div className="manage-feedback-banner" role="alert">
            <span>{bannerErr}</span>
            <button
              type="button"
              className="manage-banner-dismiss"
              onClick={() => setBannerErr(null)}
              aria-label={tx("manage.common.dismiss")}
            >
              <X size={12} aria-hidden="true" />
            </button>
          </div>
        )}

        {section === "hooks" && (
          <>
            {!readUrlMockState() && <ObserverHealth />}
            <ObserverSettings onMutated={onMutated} externalData={observerData} />
          </>
        )}

        {q && filteredTotal === 0 ? (
          <div className="pb-empty-state" role="status">
            <strong className="pb-empty-title">{tx("manage.patchbay.emptySearchTitle")}</strong>
            <p className="pb-empty-desc">
              {tx("manage.patchbay.emptySearchDesc", { query: search.trim() })}
            </p>
            <button
              type="button"
              className="pb-action-btn"
              onClick={() => onSearchChange("")}
            >
              <RotateCcw size={13} aria-hidden="true" />
              <span>{tx("manage.rail.clearSearchBtn")}</span>
            </button>
          </div>
        ) : (
          <div className="wb-sections">
            {showRules && (scopeRules.length > 0 || !q) && (
              <section className="wb-section" data-slot="wb-rules-section">
                <div className="wb-section-head">
                  <span className="pb-group-kicker">
                    <FileText size={11} aria-hidden="true" />{" "}
                    {tx(
                      isGlobalMode
                        ? "manage.wb.sectionGlobalRules"
                        : "manage.wb.sectionRules",
                      { count: scopeRules.length },
                    )}
                  </span>
                </div>

                <div className="wb-list">
                  {scopeRules.map((r) => {
                    const rowKey = `rule:${r.id}`;
                    const isOpen = expandedKey === rowKey;
                    const isInherited = r.scope === "global" && !isGlobalMode;
                    const identical = inventory.rules.filter(other =>
                      other.id !== r.id && r.content.trim() && other.content === r.content
                    );
                    return (
                      <div
                        key={r.id}
                        data-rule-id={r.id}
                        className={`wb-item${isOpen ? " is-expanded" : ""}`}
                      >
                        <div className="wb-row">
                          <button
                            type="button"
                            className="wb-row-trigger"
                            aria-expanded={isOpen}
                            onClick={() => toggleExpand(rowKey)}
                          >
                            <span className="wb-row-identity">
                              <SocketDot state={isInherited ? "inherited" : "mounted"} />
                              <span className="wb-row-title">{extractRuleFileName(r)}</span>
                              <span className="wb-tag">
                                {tx(
                                  isInherited
                                    ? "manage.wb.tagInherited"
                                    : r.scope === "global"
                                      ? "manage.wb.tagGlobalAlways"
                                      : "manage.wb.tagWorkspace",
                                )}
                              </span>
                              {identical.length > 0 && <span className="wb-tag" title={identical.map(rule => rule.displayPath).join("\n")}>
                                {zh ? `${identical.length + 1} 份内容相同` : `${identical.length + 1} identical`}
                              </span>}
                              <span className="wb-row-subpath">{r.displayPath}</span>
                            </span>
                            <span className="wb-row-metrics">
                              <span className="wb-tok-col">
                                {tx("manage.wb.tokSingle", { tokens: fmtInt(r.tokens) })} · {r.lines}L
                              </span>
                            </span>
                          </button>

                          <button
                            type="button"
                            className="wb-row-action"
                            onClick={() => toggleExpand(rowKey)}
                          >
                            <span>
                              {tx(
                                isOpen
                                  ? "manage.wb.actionCollapse"
                                  : r.readOnlyOnDisk
                                    ? "manage.wb.actionInspect"
                                    : "manage.common.edit",
                              )}
                            </span>
                            {isOpen ? (
                              <ChevronUp size={12} aria-hidden="true" />
                            ) : (
                              <ChevronDown size={12} aria-hidden="true" />
                            )}
                          </button>
                        </div>

                        {isOpen && (
                          <InlineRuleEditor
                            rule={r}
                            copiedKey={copiedKey}
                            panelKeyHandlerRef={panelKeyHandlerRef}
                            onCopy={onCopy}
                            onReloadInventory={onReloadInventory}
                            onMutated={onMutated}
                          />
                        )}
                      </div>
                    );
                  })}
                </div>
              </section>
            )}

            {showSkills && <section className="wb-section" data-slot="wb-skills-section">
              <div className="wb-section-head">
                <span className="pb-group-kicker">
                  <Sparkles size={11} aria-hidden="true" />{" "}
                  {tx(
                    isGlobalMode
                      ? "manage.wb.sectionSkillLibrary"
                      : "manage.wb.sectionProjectSkills",
                    { count: displayedUserSkills.length },
                  )}
                </span>

                <div className="wb-section-controls">
                  {!isGlobalMode && (
                    <div className="wb-mount-picker" ref={mountSkillRef}>
                      <button
                        type="button"
                        className="wb-filter-pill is-mount-trigger"
                        aria-expanded={mountSkillOpen}
                        onClick={() => {
                          setMountSkillOpen((p) => !p);
                          setMountSkillQuery("");
                        }}
                      >
                        <span>{tx("manage.wb.mountSkillBtn")}</span>
                        <ChevronDown size={11} aria-hidden="true" />
                      </button>

                      {mountSkillOpen && (
                        <div className="wb-popover is-mount-skill" role="listbox">
                          <div className="wb-popover-search">
                            <Search
                              size={12}
                              className="wb-popover-search-icon"
                              aria-hidden="true"
                            />
                            <input
                              ref={mountSkillInputRef}
                              type="text"
                              className="wb-popover-input"
                              value={mountSkillQuery}
                              placeholder={tx("manage.wb.mountSkillSearch")}
                              aria-label={tx("manage.wb.mountSkillSearch")}
                              onChange={(e) => setMountSkillQuery(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === "Escape") {
                                  e.stopPropagation();
                                  setMountSkillOpen(false);
                                }
                              }}
                            />
                          </div>
                          <div className="wb-popover-list">
                            {mountableStoreSkills.length === 0 ? (
                              <div className="wb-popover-empty">
                                {tx("manage.wb.mountSkillEmpty")}
                              </div>
                            ) : (
                              mountableStoreSkills.map((sk) => (
                                <button
                                  key={sk.id}
                                  type="button"
                                  className="wb-popover-item"
                                  disabled={busyKey !== null}
                                  onClick={() => {
                                    setMountSkillOpen(false);
                                    void handleToggleWorkspaceMount(
                                      sk,
                                      effectiveScopeId,
                                      true,
                                    );
                                  }}
                                >
                                  <span className="wb-popover-item-main">
                                    <Plus size={12} aria-hidden="true" />
                                    <span className="wb-popover-name">{sk.name}</span>
                                  </span>
                                  <span className="wb-popover-meta">
                                    {fmtInt(sk.preloadTokens ?? 24)} /{" "}
                                    {fmtInt(sk.bodyTokens ?? sk.tokens)} tok
                                  </span>
                                </button>
                              ))
                            )}
                          </div>
                        </div>
                      )}
                    </div>
                  )}

                  {!q && isGlobalMode && userSkills.length > 0 && (
                    <div className="wb-filter-seg" role="group">
                      <button
                        type="button"
                        className={`wb-filter-pill${globalLibFilter === "all" ? " is-active" : ""}`}
                        onClick={() => setGlobalLibFilter("all")}
                      >
                        {tx("manage.wb.libFilterAll", { count: libraryStats.total })}
                      </button>
                      <button
                        type="button"
                        className={`wb-filter-pill${globalLibFilter === "mounted" ? " is-active" : ""}`}
                        onClick={() => setGlobalLibFilter("mounted")}
                      >
                        {tx("manage.wb.libFilterMounted", {
                          count: libraryStats.mountedTotal,
                        })}
                      </button>
                      <button
                        type="button"
                        className={`wb-filter-pill${globalLibFilter === "unmounted" ? " is-active" : ""}`}
                        onClick={() => setGlobalLibFilter("unmounted")}
                      >
                        {tx("manage.wb.libFilterUnmounted", {
                          count: libraryStats.unmountedCount,
                        })}
                      </button>
                    </div>
                  )}

                  {!q && !isGlobalMode && activeUserSkillsInProject.length > 0 && (
                    <div className="wb-filter-seg" role="group">
                      <button
                        type="button"
                        className={`wb-filter-pill${effectiveProjectSkillMode === "active" ? " is-active" : ""}`}
                        onClick={() => setSkillFilter("active")}
                      >
                        {tx("manage.wb.filterActive", {
                          count: activeUserSkillsInProject.length,
                        })}
                      </button>
                      <button
                        type="button"
                        className={`wb-filter-pill${effectiveProjectSkillMode === "all" ? " is-active" : ""}`}
                        onClick={() => setSkillFilter("all")}
                      >
                        {tx("manage.wb.filterAll", { count: userSkills.length })}
                      </button>
                    </div>
                  )}
                </div>
              </div>

              {displayedUserSkills.length === 0 ? (
                q && skillCount > 0 ? null : <p className="wb-empty-note">
                  {tx(
                    isGlobalMode
                      ? "manage.wb.emptyLibraryFiltered"
                      : "manage.wb.emptyScopeSkills",
                  )}
                </p>
              ) : (
                <div className="wb-list">
                  {displayedUserSkills.map((sk) => {
                    const rowKey = `skill:${sk.id}`;
                    const isOpen = expandedKey === rowKey;
                    const st = resolveSkillScopeState(sk, effectiveScopeId);
                    const preTok = sk.preloadTokens ?? Math.min(48, sk.tokens ?? 24);
                    const bodyTok = sk.bodyTokens ?? sk.tokens ?? 0;
                    const hasUpdate = updateMap[sk.slug]?.status === "update_available";

                    if (isGlobalMode) {
                      const mountSum = resolveSkillMountSummary(sk, wsById);
                      const visibleWs = mountSum.wsLabels.slice(0, INLINE_MOUNT_CHIPS_CAP);
                      const extraWs = Math.max(
                        0,
                        mountSum.wsLabels.length - INLINE_MOUNT_CHIPS_CAP,
                      );
                      const libDotState: ScopeSocketState = mountSum.drifted
                        ? "drifted"
                        : mountSum.isMountedAnywhere
                          ? "mounted"
                          : "empty";

                      return (
                        <div
                          key={sk.id}
                          data-skill-slug={sk.slug}
                          className={`wb-item${isOpen ? " is-expanded" : ""}`}
                        >
                          <div className="wb-row">
                            <button
                              type="button"
                              className="wb-row-trigger"
                              aria-expanded={isOpen}
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span className="wb-row-identity">
                                <SocketDot state={libDotState} />
                                <span className="wb-row-title">{sk.name}</span>
                                <span className="wb-dist-chips">
                                  {mountSum.hasGlobal && (
                                    <span className="wb-dist-chip is-global">
                                      <Globe size={10} aria-hidden="true" />
                                      <span>{tx("manage.wb.tagGlobalAlways")}</span>
                                    </span>
                                  )}
                                  {visibleWs.map((wLbl) => (
                                    <span key={wLbl} className="wb-dist-chip">
                                      <Folder size={10} aria-hidden="true" />
                                      <span>{wLbl}</span>
                                    </span>
                                  ))}
                                  {extraWs > 0 && (
                                    <span className="wb-tag">
                                      {tx("manage.wb.distMoreProjects", { count: extraWs })}
                                    </span>
                                  )}
                                  {!mountSum.isMountedAnywhere && (
                                    <span className="wb-tag is-muted">
                                      {tx("manage.wb.distStoreOnly")}
                                    </span>
                                  )}
                                </span>
                                {hasUpdate && (
                                  <span className="wb-tag is-attention">
                                    {tx("manage.rail.updateBadge")}
                                  </span>
                                )}
                                {mountSum.drifted && (
                                  <span className="wb-tag is-attention">
                                    {tx("manage.patchbay.legendDrifted")}
                                  </span>
                                )}
                              </span>

                              <span className="wb-row-metrics">
                                <span className="wb-tok-col">
                                  {tx("manage.wb.tokSplit", {
                                    pre: fmtInt(preTok),
                                    body: fmtInt(bodyTok),
                                  })}
                                </span>
                                <span className="wb-usage-col">
                                  {renderRecords(sk.usage, true)}
                                </span>
                              </span>
                            </button>

                            <button
                              type="button"
                              className="wb-row-action"
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span>
                                {tx(
                                  isOpen
                                    ? "manage.wb.actionCollapse"
                                    : "manage.wb.actionManageMounts",
                                )}
                              </span>
                              {isOpen ? (
                                <ChevronUp size={12} aria-hidden="true" />
                              ) : (
                                <ChevronDown size={12} aria-hidden="true" />
                              )}
                            </button>
                          </div>

                          {isOpen && (
                            <InlineSkillDetail
                              skill={sk}
                              workspaces={workspaces}
                              updateInfo={updateMap[sk.slug]}
                              copiedKey={copiedKey}
                              busyKey={busyKey}
                              onCopy={onCopy}
                              onScopeJump={(sid) => {
                                onScopeChange(sid);
                                onExpandedKeyChange(null);
                              }}
                              onToggleGlobalMount={handleToggleGlobalMount}
                              onToggleWorkspaceMount={handleToggleWorkspaceMount}
                              onRemoveSubdirMount={handleRemoveSubdirMount}
                              onHideGitExclude={handleHideGitExclude}
                              onSyncCopies={handleSyncCopies}
                              onUpdateCheckEntry={onUpdateCheckEntry}
                              onReloadInventory={onReloadInventory}
                              onMutated={onMutated}
                            />
                          )}
                        </div>
                      );
                    }

                    const canOneClickToggle =
                      sk.storeManaged && (st === "mounted" || st === "empty");

                    return (
                      <div
                        key={sk.id}
                        data-skill-slug={sk.slug}
                        className={`wb-item${isOpen ? " is-expanded" : ""}`}
                      >
                        <div className="wb-row">
                          <button
                            type="button"
                            className="wb-row-trigger"
                            aria-expanded={isOpen}
                            onClick={() => toggleExpand(rowKey)}
                          >
                            <span className="wb-row-identity">
                              <SocketDot state={st} />
                              <span className="wb-row-title">{sk.name}</span>
                              {st === "mounted" && (
                                <span className="wb-tag">
                                  {tx("manage.wb.tagProjectMount")}
                                </span>
                              )}
                              {st === "inherited" && (
                                <span className="wb-tag">
                                  {tx("manage.wb.tagGlobalAlways")}
                                </span>
                              )}
                              {st === "empty" && (
                                <span className="wb-tag is-muted">
                                  {tx("manage.wb.tagStoreOnly")}
                                </span>
                              )}
                              {hasUpdate && (
                                <span className="wb-tag is-attention">
                                  {tx("manage.rail.updateBadge")}
                                </span>
                              )}
                              {st === "drifted" && (
                                <span className="wb-tag is-attention">
                                  {tx("manage.patchbay.legendDrifted")}
                                </span>
                              )}
                            </span>

                            <span className="wb-row-metrics">
                              <span className="wb-tok-col">
                                {tx("manage.wb.tokSplit", {
                                  pre: fmtInt(preTok),
                                  body: fmtInt(bodyTok),
                                })}
                              </span>
                              <span className="wb-usage-col">
                                {renderProjectSkillUsage(sk.usage, st)}
                              </span>
                            </span>
                          </button>

                          {st === "drifted" ? (
                            <button
                              type="button"
                              className="wb-row-action is-attention"
                              disabled={busyKey !== null}
                              onClick={() => {
                                if ((sk.localModifiedCopyCount ?? 0) > 0) {
                                  onExpandedKeyChange(rowKey);
                                } else {
                                  void handleSyncCopies(sk);
                                }
                              }}
                            >
                              <RefreshCw size={11} aria-hidden="true" />
                              <span>{tx("manage.wb.actionSync")}</span>
                            </button>
                          ) : canOneClickToggle ? (
                            <button
                              type="button"
                              data-socket-state={st}
                              data-socket-scope={effectiveScopeId}
                              className={`wb-row-action${st === "empty" ? " is-mount" : ""}`}
                              disabled={busyKey !== null}
                              onClick={() => {
                                void handleToggleWorkspaceMount(
                                  sk,
                                  effectiveScopeId,
                                  st === "empty",
                                );
                              }}
                            >
                              <span>
                                {tx(
                                  st === "empty"
                                    ? "manage.wb.actionMount"
                                    : "manage.wb.actionUnmount",
                                )}
                              </span>
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="wb-row-action"
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span>
                                {tx(
                                  isOpen
                                    ? "manage.wb.actionCollapse"
                                    : "manage.wb.actionInspect",
                                )}
                              </span>
                              {isOpen ? (
                                <ChevronUp size={12} aria-hidden="true" />
                              ) : (
                                <ChevronDown size={12} aria-hidden="true" />
                              )}
                            </button>
                          )}
                        </div>

                        {isOpen && (
                          <InlineSkillDetail
                            skill={sk}
                            workspaces={workspaces}
                            updateInfo={updateMap[sk.slug]}
                            copiedKey={copiedKey}
                            busyKey={busyKey}
                            onCopy={onCopy}
                            onScopeJump={(sid) => {
                              onScopeChange(sid);
                              onExpandedKeyChange(null);
                            }}
                            onToggleGlobalMount={handleToggleGlobalMount}
                            onToggleWorkspaceMount={handleToggleWorkspaceMount}
                            onRemoveSubdirMount={handleRemoveSubdirMount}
                            onHideGitExclude={handleHideGitExclude}
                            onSyncCopies={handleSyncCopies}
                            onUpdateCheckEntry={onUpdateCheckEntry}
                            onReloadInventory={onReloadInventory}
                            onMutated={onMutated}
                          />
                        )}
                      </div>
                    );
                  })}
                </div>
              )}

              {matchingHostBundledSkills.length > 0 && (
                <div className="wb-bundled-group" data-slot="wb-bundled-skills">
                  <button
                    type="button"
                    className="wb-bundled-toggle"
                    aria-expanded={showBundledList}
                    onClick={() => setBundledOpen((p) => !p)}
                  >
                    <span className="wb-bundled-toggle-main">
                      {showBundledList ? (
                        <ChevronDown size={13} className="icon-shrink" aria-hidden="true" />
                      ) : (
                        <ChevronRight size={13} className="icon-shrink" aria-hidden="true" />
                      )}
                      <span>
                        {isGlobalMode
                          ? tx("manage.wb.bundledGlobalSummary", {
                              total: matchingHostBundledSkills.length,
                            })
                          : tx("manage.wb.bundledProjectSummary", {
                              total: matchingHostBundledSkills.length,
                              used: bundledAwakenedInProject,
                            })}
                      </span>
                    </span>
                    <span className="wb-bundled-toggle-meta">
                      {tx("manage.wb.bundledRightMeta", {
                        tokens: fmtInt(bundledPreTokTotal),
                      })}
                    </span>
                  </button>

                  {showBundledList && (
                    <div className="wb-list is-bundled-list">
                      {matchingHostBundledSkills.map((sk) => {
                        const rowKey = `skill:${sk.id}`;
                        const isOpen = expandedKey === rowKey;
                        const preTok = sk.preloadTokens ?? Math.min(48, sk.tokens ?? 24);
                        const bodyTok = sk.bodyTokens ?? sk.tokens ?? 0;
                        return (
                          <div
                            key={sk.id}
                            data-skill-slug={sk.slug}
                            className={`wb-item${isOpen ? " is-expanded" : ""}`}
                          >
                            <div className="wb-row">
                              <button
                                type="button"
                                className="wb-row-trigger"
                                aria-expanded={isOpen}
                                onClick={() => toggleExpand(rowKey)}
                              >
                                <span className="wb-row-identity">
                                  <SocketDot state="inherited" />
                                  <span className="wb-row-title">{sk.name}</span>
                                  {sk.pluginName ? (
                                    <span className="wb-tag">{sk.pluginName}</span>
                                  ) : (
                                    <span className="wb-tag">
                                      {tx("manage.patchbay.tagPlugin")}
                                    </span>
                                  )}
                                </span>
                                <span className="wb-row-metrics">
                                  <span className="wb-tok-col">
                                    {tx("manage.wb.tokSplit", {
                                      pre: fmtInt(preTok),
                                      body: fmtInt(bodyTok),
                                    })}
                                  </span>
                                  <span className="wb-usage-col">
                                    {renderRecords(sk.usage, true)}
                                  </span>
                                </span>
                              </button>

                              <button
                                type="button"
                                className="wb-row-action"
                                onClick={() => toggleExpand(rowKey)}
                              >
                                <span>
                                  {tx(
                                    isOpen
                                      ? "manage.wb.actionCollapse"
                                      : "manage.wb.actionInspect",
                                  )}
                                </span>
                                {isOpen ? (
                                  <ChevronUp size={12} aria-hidden="true" />
                                ) : (
                                  <ChevronDown size={12} aria-hidden="true" />
                                )}
                              </button>
                            </div>

                            {isOpen && (
                              <InlineSkillDetail
                                skill={sk}
                                workspaces={workspaces}
                                updateInfo={updateMap[sk.slug]}
                                copiedKey={copiedKey}
                                busyKey={busyKey}
                                onCopy={onCopy}
                                onScopeJump={(sid) => {
                                  onScopeChange(sid);
                                  onExpandedKeyChange(null);
                                }}
                                onToggleGlobalMount={handleToggleGlobalMount}
                                onToggleWorkspaceMount={handleToggleWorkspaceMount}
                                onRemoveSubdirMount={handleRemoveSubdirMount}
                                onHideGitExclude={handleHideGitExclude}
                                onSyncCopies={handleSyncCopies}
                                onUpdateCheckEntry={onUpdateCheckEntry}
                                onReloadInventory={onReloadInventory}
                                onMutated={onMutated}
                              />
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
              {catalog.length > 0 && <details className="br-catalog" open={q ? true : undefined}>
                <summary>
                  {zh ? `Codex 内置 ${systemCount} · 插件缓存 ${catalog.length - systemCount}`
                      : `Codex built-ins ${systemCount} · Plugin cache ${catalog.length - systemCount}`}
                </summary>
                <p>{zh ? "仅显示本机文件。缓存不代表已启用，修改请到所属插件。"
                       : "Read-only files. Cached skills may be inactive. Manage them in the owning plugin."}</p>
                {catalog.map(entry => <details key={entry.path}>
                  <summary>{entry.name} <span>{entry.plugin ? entry.plugin + " · " + entry.version : "Codex"}</span></summary>
                  <p>{entry.description}</p>
                  <code>{entry.path}</code>
                  <button className="wb-btn-ghost" onClick={() => onCopy(entry.path, entry.path)}>
                    {tx(copiedKey === entry.path ? "manage.common.copied" : "manage.common.copyPath")}
                  </button>
                </details>)}
              </details>}
            </section>}

            {(showHooks || showPlugins) && (mcpPluginHookCount > 0 || !q) && (
              <section className="wb-section" data-slot="wb-mcp-hooks-section">
                <div className="wb-section-head">
                  <span className="pb-group-kicker">
                    <Plug size={11} aria-hidden="true" />{" "}
                    {section === "hooks" ? "Hooks" : section === "plugins" ? (zh ? "插件与 MCP" : "Plugins & MCP") : tx("manage.wb.sectionMcpHooks", { count: mcpPluginHookCount })}
                  </span>
                </div>

                {mcpPluginHookCount === 0 ? (
                  <p className="wb-empty-note">{section === "hooks" ? (zh ? "此范围未找到 Hook" : "No hooks in this scope") : tx("manage.wb.emptyScopeMcp")}</p>
                ) : (
                  <div className="wb-list">
                    {showPlugins && mcpServers.map((m) => {
                      const rowKey = `mcp:${m.id}`;
                      const isOpen = expandedKey === rowKey;
                      const name = resolveEntryDisplayName(m);
                      const pathKey = `mcp-p-${m.id}`;
                      const ex = (m.excerpt || "").trim();
                      return (
                        <div
                          key={m.id}
                          data-mcp-id={m.id}
                          className={`wb-item${isOpen ? " is-expanded" : ""}`}
                        >
                          <div className="wb-row">
                            <button
                              type="button"
                              className="wb-row-trigger"
                              aria-expanded={isOpen}
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span className="wb-row-identity">
                                <SocketDot state={isGlobalMode ? "mounted" : "inherited"} />
                                <span className="wb-row-title">{name}</span>
                                <span className="wb-tag">{tx("manage.patchbay.tagMcp")}</span>
                                {m.pluginName && (
                                  <span className="wb-tag">{m.pluginName}</span>
                                )}
                              </span>
                              <span className="wb-row-metrics">
                                <span className="wb-tok-col">
                                  {tx("manage.wb.tokSingle", {
                                    tokens: fmtInt(m.tokens),
                                  })}
                                </span>
                                <span className="wb-usage-col">
                                  {renderRecords(m.usage, false)}
                                </span>
                              </span>
                            </button>

                            <button
                              type="button"
                              className="wb-row-action"
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span>
                                {tx(
                                  isOpen
                                    ? "manage.wb.actionCollapse"
                                    : "manage.wb.actionInspect",
                                )}
                              </span>
                              {isOpen ? (
                                <ChevronUp size={12} aria-hidden="true" />
                              ) : (
                                <ChevronDown size={12} aria-hidden="true" />
                              )}
                            </button>
                          </div>

                          {isOpen && (
                            <div className="wb-expand-panel" data-slot="inline-mcp-detail">
                              <WorkspaceRecords usage={m.usage} workspaces={workspaces} onScope={onScopeChange}/>
                              <div className="wb-expand-toolbar">
                                <code className="wb-mono-path" title={m.fullPath}>
                                  {m.displayPath}
                                </code>
                                <div className="wb-expand-actions">
                                  <button
                                    type="button"
                                    className="wb-btn-ghost"
                                    onClick={() =>
                                      onCopy(pathKey, m.fullPath || m.displayPath)
                                    }
                                  >
                                    {copiedKey === pathKey ? (
                                      <Check size={12} />
                                    ) : (
                                      <Copy size={12} />
                                    )}
                                    <span>
                                      {tx(
                                        copiedKey === pathKey
                                          ? "manage.mcp.copiedPath"
                                          : "manage.mcp.copyConfigPath",
                                      )}
                                    </span>
                                  </button>
                                  {m.fileUrl && (
                                    <a
                                      className="wb-btn-ghost"
                                      href={m.fileUrl}
                                      target="_blank"
                                      rel="noopener noreferrer"
                                    >
                                      <ExternalLink size={12} />
                                      <span>{tx("manage.common.open")}</span>
                                    </a>
                                  )}
                                </div>
                              </div>
                              {ex && <pre className="manage-doc-pre">{ex}</pre>}
                              <p className="manage-readonly-caption">
                                <Lock size={11} className="icon-shrink" aria-hidden="true" />{" "}
                                <span>{tx("manage.mcp.readOnlyNote")}</span>
                              </p>
                            </div>
                          )}
                        </div>
                      );
                    })}

                    {showPlugins && plugins.map((p) => {
                      const rowKey = `plugin:${p.id}`;
                      const isOpen = expandedKey === rowKey;
                      const name = resolveEntryDisplayName(p);
                      const pathKey = `pl-p-${p.id}`;
                      const ex = (p.excerpt || "").trim();
                      return (
                        <div
                          key={p.id}
                          data-plugin-id={p.id}
                          className={`wb-item${isOpen ? " is-expanded" : ""}`}
                        >
                          <div className="wb-row">
                            <button
                              type="button"
                              className="wb-row-trigger"
                              aria-expanded={isOpen}
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span className="wb-row-identity">
                                <SocketDot state={isGlobalMode ? "mounted" : "inherited"} />
                                <span className="wb-row-title">{name}</span>
                                <span className="wb-tag">
                                  {tx("manage.patchbay.tagPlugin")}
                                </span>
                                <span className="wb-row-subpath">
                                  {localizeBackendText(p.subtitle, locale)}
                                </span>
                              </span>
                            </button>

                            <button
                              type="button"
                              className="wb-row-action"
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span>
                                {tx(
                                  isOpen
                                    ? "manage.wb.actionCollapse"
                                    : "manage.wb.actionInspect",
                                )}
                              </span>
                              {isOpen ? (
                                <ChevronUp size={12} aria-hidden="true" />
                              ) : (
                                <ChevronDown size={12} aria-hidden="true" />
                              )}
                            </button>
                          </div>

                          {isOpen && (
                            <div className="wb-expand-panel" data-slot="inline-plugin-detail">
                              <div className="wb-expand-toolbar">
                                <code className="wb-mono-path" title={p.fullPath}>
                                  {p.displayPath}
                                </code>
                                <div className="wb-expand-actions">
                                  <button
                                    type="button"
                                    className="wb-btn-ghost"
                                    onClick={() =>
                                      onCopy(pathKey, p.fullPath || p.displayPath)
                                    }
                                  >
                                    {copiedKey === pathKey ? (
                                      <Check size={12} />
                                    ) : (
                                      <Copy size={12} />
                                    )}
                                    <span>
                                      {tx(
                                        copiedKey === pathKey
                                          ? "manage.common.copied"
                                          : "manage.common.copyPath",
                                      )}
                                    </span>
                                  </button>
                                </div>
                              </div>
                              {ex && <pre className="manage-doc-pre">{ex}</pre>}
                              <p className="manage-readonly-caption">
                                <Lock size={11} className="icon-shrink" aria-hidden="true" />{" "}
                                <span>{tx("manage.mcp.readOnlyNote")}</span>
                              </p>
                            </div>
                          )}
                        </div>
                      );
                    })}

                    {showHooks && scopeHooks.map((hk) => {
                      const rowKey = `hook:${hk.id}`;
                      const isOpen = expandedKey === rowKey;
                      const isInherited = hk.scope === "global" && !isGlobalMode;
                      const cmdKey = `hk-cmd-${hk.id}`;
                      const pathKey = `hk-p-${hk.id}`;
                      return (
                        <div
                          key={hk.id}
                          data-hook-id={hk.id}
                          className={`wb-item${isOpen ? " is-expanded" : ""}`}
                        >
                          <div className="wb-row">
                            <button
                              type="button"
                              className="wb-row-trigger"
                              aria-expanded={isOpen}
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <span className="wb-row-identity">
                                <SocketDot state={isInherited ? "inherited" : "mounted"} />
                                <span className="wb-row-title">{hk.name}</span>
                                <span className="wb-tag">
                                  {hk.agent} · {hk.eventName}
                                </span>
                                <span className="wb-row-subpath">{hk.displayPath}</span>
                              </span>
                            </button>

                            <button
                              type="button"
                              className="wb-row-action"
                              onClick={() => toggleExpand(rowKey)}
                            >
                              <Wrench size={11} aria-hidden="true" />
                              <span>
                                {tx(
                                  isOpen
                                    ? "manage.wb.actionCollapse"
                                    : "manage.wb.actionInspect",
                                )}
                              </span>
                            </button>
                          </div>

                          {isOpen && (
                            <div className="wb-expand-panel" data-slot="inline-hook-detail">
                              <div className="wb-expand-toolbar">
                                <code className="wb-mono-path" title={hk.filePath}>
                                  {hk.displayPath}
                                  {hk.matcher ? ` · matcher: ${hk.matcher}` : ""}
                                </code>
                                <div className="wb-expand-actions">
                                  <button
                                    type="button"
                                    className="wb-btn-ghost"
                                    onClick={() =>
                                      onCopy(pathKey, hk.filePath || hk.displayPath)
                                    }
                                  >
                                    {copiedKey === pathKey ? (
                                      <Check size={12} />
                                    ) : (
                                      <Copy size={12} />
                                    )}
                                    <span>
                                      {tx(
                                        copiedKey === pathKey
                                          ? "manage.common.copied"
                                          : "manage.common.copyPath",
                                      )}
                                    </span>
                                  </button>
                                  <button
                                    type="button"
                                    className="wb-btn-ghost"
                                    onClick={() =>
                                      onCopy(cmdKey, hk.command || hk.commandSummary)
                                    }
                                  >
                                    {copiedKey === cmdKey ? (
                                      <Check size={12} />
                                    ) : (
                                      <Copy size={12} />
                                    )}
                                    <span>
                                      {tx(
                                        copiedKey === cmdKey
                                          ? "manage.common.copied"
                                          : "manage.hooks.copyCommand",
                                      )}
                                    </span>
                                  </button>
                                </div>
                              </div>
                              <HookEditor hook={hk} reload={async () => { await onReloadInventory({preserveRightMode: true}); onMutated(); }}/>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
                {section === "all" && <ObserverSettings onMutated={onMutated} externalData={observerData} />}
              </section>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
