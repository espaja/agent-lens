import "../i18n/registerSessions";
import "../i18n/registerMatters";
import "../i18n/registerAttention";
import { readFeed, TracePanel, type Feed } from "./ToolTrace";
import { ReplayLinks, useSessionLinks } from "./SessionLinks";
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ChevronDown, ExternalLink, FileText, RefreshCw, Search, X } from "lucide-react";
import { PostmortemPreviewModal } from "./PostmortemPreviewModal";
import {
  fetchSessionDetail,
  fetchSnapshot,
  formatTokens,
  getCachedSessionDetail,
  getCachedSnapshot,
  isRunningStatus,
} from "../api/client";
import {
  appendMatterTrace,
  bufferUnassignedTrace,
  fetchMatters,
  getCachedMatters,
} from "../api/mattersClient";
import { localized, matterError } from "../utils/matterCopy";
import { t, useLocale } from "../i18n/locale";
import type {
  InspectorPayload,
  ManageIntent,
  ReadFileItem,
  SessionDetailResponse,
  SessionSummary,
  SnapshotResponse,
} from "../types/lens";
import type { MatterProfileItem } from "../types/matters";
import { useRovingTabs } from "./ui/useRovingTabs";
import { DeliverablesBay, FileWithTurns } from "./DeliverablesBay";
import { hasGaps, formatElapsed } from "./RunEvidence";
import { TurnEvidence, type TurnFilter } from "./TurnEvidence";
import { RunOverview } from "./RunOverview";
import { TurnSource } from "./TurnSource";
import { EquipmentLensBay } from "./EquipmentLensBay";
import { InspectorDrawer } from "./InspectorDrawer";
import { RunCardiogramModule } from "./RunCardiogramModule";

export interface SessionsWorkspaceProps {
  mockState: string | null;
  sessionFilter?: string | null;
  exactSession?: boolean;
  onSessionContext?: (id: string | null) => void;
  onReadConversation?: (id:string,turn:number)=>void;
  eventFocus?: string | null;
  turnFilter?: number | null;
  refreshTick?: number;
  onClearFilter?: () => void;
  onJumpToManage: (intent: ManageIntent) => void;
  onJumpToMatter?: (code?: string | null) => void;
}

type SessionDetailTab = "timeline" | "read" | "files" | "config" | "swarm";
type TurnAttachKind = "progress" | "dead_end" | "blocker" | "grounding";

const TURN_ATTACH_KINDS: ReadonlyArray<TurnAttachKind> = [
  "progress",
  "dead_end",
  "blocker",
  "grounding",
];

const MAX_INLINE_TOOLS = 7;

function formatDurationShort(sec?: number): string {
  const n = typeof sec === "number" && Number.isFinite(sec) && sec > 0 ? Math.round(sec) : 0;
  if (n <= 0) return "—";
  if (n < 60) return `${n}s`;
  const m = Math.floor(n / 60);
  const s = n % 60;
  return s > 0 ? `${m}m ${s}s` : `${m}m`;
}

function formatDurationCompact(sec?: number): string {
  const n = typeof sec === "number" && Number.isFinite(sec) && sec > 0 ? Math.round(sec) : 0;
  if (n <= 0) return "—";
  if (n < 60) return `${n}s`;
  const m = Math.round(n / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem > 0 ? `${h}h${rem}m` : `${h}h`;
}

function localizeWorkspaceLabel(raw: string, isZh: boolean): string {
  if (!isZh) return raw;
  if (raw === "Unbound workspace") return "未绑定";
  return raw;
}

function formatMultiFolderProject(s: SessionSummary, isZh = false): string {
  if (Array.isArray(s.mountedFolders) && s.mountedFolders.length > 0) {
    return s.mountedFolders.map((x) => localizeWorkspaceLabel(x, isZh)).join(" + ");
  }
  if (Array.isArray(s.workspaceLabels) && s.workspaceLabels.length > 1) {
    return s.workspaceLabels.map((x) => localizeWorkspaceLabel(x, isZh)).join(" + ");
  }
  if (s.projectName && s.projectName.trim()) {
    return localizeWorkspaceLabel(s.projectName.trim(), isZh);
  }
  return localizeWorkspaceLabel(s.workspaceLabel || "Workspace", isZh);
}

function localizeTimeAgo(raw: string | undefined, isZh: boolean): string {
  const s = (raw || "").trim();
  if (!s || !isZh) return s;
  if (/^just now$/i.test(s)) return "刚刚";
  return s
    .replace(/^(\d+)\s*s\s*ago$/i, "$1秒前")
    .replace(/^(\d+)\s*m\s*ago$/i, "$1分钟前")
    .replace(/^(\d+)\s*h\s*ago$/i, "$1小时前")
    .replace(/^(\d+)\s*d\s*ago$/i, "$1天前")
    .replace(/^(\d+)\s*w\s*ago$/i, "$1周前");
}

function localizeRosterRole(raw: string, isZh: boolean): string {
  if (!isZh || !raw) return raw;
  const map: Record<string, string> = {
    Main: "主节点",
    Coordinator: "协调",
    Lead: "主控",
    Worker: "节点",
    "Swarm Worker": "节点",
    Subagent: "子代理",
    Verifier: "校验",
    Monitor: "监控",
  };
  return map[raw] ?? raw;
}

function localizeRosterStatus(raw: string, isZh: boolean): string {
  if (!isZh || !raw) return raw;
  const map: Record<string, string> = {
    Running: "运行中",
    Working: "运行中",
    Idle: "空闲",
    "Idle / Done": "空闲或已完成",
    Recycled: "已回收",
    Dispatched: "已派发",
  };
  return map[raw] ?? raw;
}

function formatCompactAlertVerdict(raw: string | undefined, isZh: boolean): string {
  const s = (raw || "").trim();
  if (!s || /^Clean run\b/i.test(s)) return "";
  if (!isZh) return s;
  return s
    .replace(/(\d+) recorded tool failures/g, "记录到 $1 次工具报错")
    .replace(/(\d+)\s+unresolved error\(s\)/gi, "⊗ $1 错误")
    .replace(/(\d+)\s+slow\/timeout spike\(s\)/gi, "⏱ $1 慢步骤")
    .replace(/(\d+)\s+rule\/permission block\(s\)/gi, "⊘ $1 拦截")
    .replace(/Live run active \((\d+) member\(s\)\)/gi, "运行中 ($1)");
}

function shortRuleLabel(name: string, path?: string): string {
  if (name.includes("GEMINI.md")) return "GEMINI.md";
  if (path) {
    const parts = path.replace(/\\/g, "/").split("/").filter(Boolean);
    if (parts.length >= 2) {
      const file = parts[parts.length - 1];
      const parent = parts[parts.length - 2];
      if (file === "AGENTS.md" && parent && !parent.startsWith(".")) {
        return `${parent}/AGENTS.md`;
      }
      return file;
    }
  }
  return name;
}

function matchesDrilldownFilter(
  s: SessionSummary,
  sessionFilter?: string | null,
): boolean {
  const sid = (sessionFilter || "").trim().toLowerCase();
  if (!sid) return true;
  return s.id.toLowerCase() === sid || s.id.toLowerCase().includes(sid);
}

export function SessionsWorkspace({
  exactSession = false,
  onSessionContext,
  onReadConversation,
  mockState,
  sessionFilter,
  eventFocus,
  turnFilter,
  refreshTick = 0,
  onJumpToManage,
  onJumpToMatter,
}: SessionsWorkspaceProps) {
  const locale = useLocale();
  const isZh = locale === "zh-CN";
  const tx = useCallback(
    (k: string, params?: Record<string, string | number>) => t(k, params, locale),
    [locale],
  );

  const queryOpts = useMemo(
    () => ({
      includeSystem: true,
      mockState,
      session: sessionFilter,
    }),
    [mockState, sessionFilter],
  );

  const [feed, setFeed] = useState<Feed | null>(null);
  const [snapshotFailed, setSnapshotFailed] = useState(false);
  const [detailFailed, setDetailFailed] = useState("");
  const [manualRefresh, setManualRefresh] = useState(0);
  useEffect(() => {
    if (!sessionFilter || mockState) return;
    const controller = new AbortController();
    void readFeed(mockState, controller.signal).then(data => {
      if (!controller.signal.aborted) setFeed(data);
    }).catch(() => { if (!controller.signal.aborted) setFeed(null); });
    return () => controller.abort();
  }, [mockState, sessionFilter, manualRefresh]);
  const pinned = feed?.sessions.find(row => row.id === sessionFilter);
  const [snapshot, setSnapshot] = useState<SnapshotResponse | null>(() => getCachedSnapshot(queryOpts));
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<SessionDetailResponse | null>(null);
  const [activeTab, setActiveTab] = useState<SessionDetailTab>("timeline");
  const [focusedTurn, setFocusedTurn] = useState<{ sessionId: string; turnIndex: number; seq: number; filter?:TurnFilter } | null>(null);
  const [innerFilter, setInnerFilter] = useState(false);
  const [activeToolFilter, setActiveToolFilter] = useState<string | null>(null);
  const [showAllTools, setShowAllTools] = useState<boolean>(false);
  const [showDiagnostics, setShowDiagnostics] = useState<boolean>(false);
  const [assetsDrawerOpen, setAssetsDrawerOpen] = useState<boolean>(false);
  const [pmOpen, setPmOpen] = useState<boolean>(false);
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [workspaceFilterId, setWorkspaceFilterId] = useState<string>("all");
  const [wsMenuOpen, setWsMenuOpen] = useState<boolean>(false);
  const [syncing, setSyncing] = useState<boolean>(false);
  const [inspectorStack, setInspectorStack] = useState<InspectorPayload[]>([]);

  const [attachingTurnIndex, setAttachingTurnIndex] = useState<number | null>(null);
  const [matterChoices, setMatterChoices] = useState<MatterProfileItem[]>(() =>
    (getCachedMatters(mockState, false)?.matters ?? []).filter((m) => m.statusGate !== "resolved"),
  );
  const [attachTargetCode, setAttachTargetCode] = useState<string>("__inbox__");
  const [attachKind, setAttachKind] = useState<TurnAttachKind>("progress");
  const [attachStep, setAttachStep] = useState("");
  const [attachSummary, setAttachSummary] = useState<string>("");
  const [attachBusy, setAttachBusy] = useState<boolean>(false);
  const [attachError, setAttachError] = useState<string | null>(null);
  const [attachedBadges, setAttachedBadges] = useState<
    Record<string, { code: string | null; label: string }>
  >({});

  const [linkRevision, setLinkRevision] = useState(0);
  const { bySession, replayLinks } = useSessionLinks(mockState, refreshTick, linkRevision);

  const mountedRef = useRef<boolean>(true);
  const snapshotSeqRef = useRef<number>(0);
  const detailSeqRef = useRef<number>(0);
  const workspace = useRef<HTMLElement>(null);
  const appliedTurnKeyRef = useRef<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const loadSnapshot = useCallback(
    async (manual = false) => {
      const seq = ++snapshotSeqRef.current;
      if (manual) { setManualRefresh(n => n + 1); setSyncing(true); setLinkRevision(n => n + 1); }
      try {
        const res = await fetchSnapshot(undefined, queryOpts);
        if (!mountedRef.current || seq !== snapshotSeqRef.current) return;
        setSnapshotFailed(false);
        setSnapshot(res);
      } catch {
        if (!mountedRef.current || seq !== snapshotSeqRef.current) return;
        setSnapshotFailed(true);
      } finally {
        if (mountedRef.current && seq === snapshotSeqRef.current && manual) {
          setSyncing(false);
        }
      }
    },
    [queryOpts],
  );

  useEffect(() => {
    void loadSnapshot(false);
  }, [loadSnapshot, refreshTick]);

  const nonProbeSessions = useMemo(() => {
    const raw = snapshot?.sessions ?? [];
    return raw.filter((s) => s.sessionKind !== "probe");
  }, [snapshot]);

  const hasDrilldown = Boolean(sessionFilter && sessionFilter.trim());

  const visibleSessions = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return nonProbeSessions.filter((s) => {
      if (exactSession && s.id !== sessionFilter) return false;
      if (hasDrilldown && !matchesDrilldownFilter(s, sessionFilter)) {
        return false;
      }
      if (workspaceFilterId !== "all") {
        const ids = s.workspaceIds && s.workspaceIds.length > 0 ? s.workspaceIds : [s.workspaceId];
        if (!ids.includes(workspaceFilterId)) return false;
      }
      if (q) {
        const hay = `${s.title} ${formatMultiFolderProject(s, isZh)}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [nonProbeSessions, hasDrilldown, exactSession, sessionFilter, workspaceFilterId, searchQuery, isZh]);

  const effectiveSelectedId = useMemo(() => {
    if (exactSession && sessionFilter) return sessionFilter;
    if (sessionFilter) {
      const exact = visibleSessions.find(
        (s) => s.id === sessionFilter || s.id.toLowerCase().includes(sessionFilter.toLowerCase()),
      );
      if (exact) return exact.id;
    }
    if (selectedId && visibleSessions.some((s) => s.id === selectedId)) {
      return selectedId;
    }
    return visibleSessions[0]?.id ?? null;
  }, [visibleSessions, selectedId, sessionFilter, exactSession]);

  useEffect(() => {
    // A default first row is not a user selection.
    onSessionContext?.(effectiveSelectedId === selectedId ? selectedId : null);
    return () => onSessionContext?.(null);
  }, [effectiveSelectedId, selectedId, onSessionContext]);

  useEffect(() => {
    setActiveToolFilter(null);
    setFocusedTurn(null);
    setInnerFilter(false);
    setShowDiagnostics(false);
    setAssetsDrawerOpen(false);
    setActiveTab("timeline");
    workspace.current?.querySelector(".sw-canvas")?.scrollTo({ top: 0 });
    setShowAllTools(false);
    setAttachingTurnIndex(null);
    setAttachError(null);
  }, [effectiveSelectedId]);

  const readSelected = useCallback(async () => {
    if (!effectiveSelectedId) return;
    const seq = ++detailSeqRef.current;
    try {
      const next = await fetchSessionDetail(effectiveSelectedId, undefined, mockState);
      if (!mountedRef.current || seq !== detailSeqRef.current) return;
      if (next.id !== effectiveSelectedId) {
        setDetailFailed(effectiveSelectedId);
        return;
      }
      setDetailFailed("");
      setDetail(next);
    } catch {
      if (mountedRef.current && seq === detailSeqRef.current) setDetailFailed(effectiveSelectedId);
    }
  }, [effectiveSelectedId, mockState]);

  useEffect(() => {
    if (!effectiveSelectedId) {
      setDetail(null);
      return;
    }
    const cached = getCachedSessionDetail(effectiveSelectedId, mockState);
    if (cached?.id === effectiveSelectedId) setDetail(cached);
    void readSelected();
    return () => {
      ++detailSeqRef.current;
    };
  }, [effectiveSelectedId, mockState, refreshTick, manualRefresh, readSelected]);

  const anyRunning = useMemo(
    () =>
      nonProbeSessions.some((s) => isRunningStatus(s.status)) ||
      isRunningStatus(detail?.status),
    [nonProbeSessions, detail?.status],
  );

  useEffect(() => {
    if (mockState || !anyRunning) return;
    const timer = window.setInterval(() => {
      void loadSnapshot(false);
      void readSelected();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [mockState, anyRunning, readSelected, loadSnapshot]);

  const workspaceOptions = useMemo(
    () => snapshot?.workspaces ?? [],
    [snapshot?.workspaces],
  );

  const activeWorkspaceLabel = useMemo(() => {
    if (workspaceFilterId === "all") return tx("sessions.rail.allWorkspaces");
    return (
      workspaceOptions.find((w) => w.id === workspaceFilterId)?.label ??
      tx("sessions.rail.allWorkspaces")
    );
  }, [workspaceFilterId, workspaceOptions, tx]);

  const activeDetail = detail && detail.id === effectiveSelectedId ? detail : null;
  const selectedSummary = useMemo(
    () => visibleSessions.find((s) => s.id === effectiveSelectedId) ?? (exactSession ? activeDetail : null),
    [visibleSessions, effectiveSelectedId, exactSession, activeDetail],
  );

  useEffect(() => {
    if (!turnFilter || !activeDetail) {
      if (!turnFilter) appliedTurnKeyRef.current = null;
      return;
    }
    const turnKey = `${activeDetail.id}:${turnFilter}`;
    if (appliedTurnKeyRef.current === turnKey) return;
    appliedTurnKeyRef.current = turnKey;
    setActiveTab("timeline");
    setFocusedTurn({ sessionId: activeDetail.id, turnIndex: turnFilter, seq: Date.now() });
    window.requestAnimationFrame(() => {
      const el = workspace.current?.querySelector<HTMLElement>(`.sw-turn-row[data-turn-index="${turnFilter}"]`);
      const reduceMotion =
        typeof window !== "undefined" &&
        typeof window.matchMedia === "function" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      el?.scrollIntoView({ block: "center", behavior: reduceMotion ? "auto" : "smooth" });
    });
  }, [turnFilter, activeDetail]);

  const openTurnAttach = useCallback(
    (turnIdx: number, _rawPrompt: string, hasError: boolean) => {
      if (attachingTurnIndex === turnIdx) {
        setAttachingTurnIndex(null);
        setAttachError(null);
        return;
      }

      setAttachingTurnIndex(turnIdx);
      setAttachKind(hasError ? "dead_end" : "progress");
      setAttachStep("");
      setAttachSummary("");
      setAttachError(null);
      fetchMatters(mockState, undefined, false)
        .then((res) => {
          if (!mountedRef.current) return;
          const openItems = res.matters.filter((m) => m.statusGate !== "resolved");
          setMatterChoices(openItems);
          setAttachTargetCode((prev) => {
            if (prev !== "__inbox__" && openItems.some((m) => m.code === prev)) return prev;
            return openItems[0]?.code || "__inbox__";
          });
        })
        .catch((err: unknown) => {
          if (!mountedRef.current) return;
          setAttachError(err instanceof Error ? err.message : "matters_unavailable");
        });
    },
    [attachingTurnIndex, mockState],
  );

  const submitTurnAttach = useCallback(
    async (e: FormEvent, sessionId: string, turnIdx: number) => {
      e.preventDefault();
      e.stopPropagation();
      const summaryText = attachSummary.trim();
      if (!summaryText) return;
      if (mockState) {
        setAttachError(tx("matters.notice.mockReadOnly"));
        return;
      }
      setAttachBusy(true);
      setAttachError(null);
      const rawRef = `session://${sessionId}#turn=${turnIdx}`;
      const badgeKey = `${sessionId}:${turnIdx}`;
      try {
        if (attachTargetCode === "__inbox__") {
          await bufferUnassignedTrace({
            kind: attachKind,
            summary: summaryText,
            rawRef,
            scopeHint: activeDetail?.workspaceId || undefined,
          });
          if (mountedRef.current) {
            setAttachedBadges((prev) => ({
              ...prev,
              [badgeKey]: { code: null, label: tx("matters.filter.unassigned") },
            }));
            setAttachingTurnIndex(null);
          }
        } else {
          await appendMatterTrace(attachTargetCode, {
            ...(attachKind === "blocker" ? { kind: attachKind, nextAction: attachStep.trim() } : { kind: attachKind }),
            summary: summaryText,
            rawRef,
            setResumePoint: true,
          });
          if (mountedRef.current) {
            setLinkRevision(n => n + 1);
            setAttachedBadges((prev) => ({
              ...prev,
              [badgeKey]: { code: attachTargetCode, label: matterChoices.find(m => m.code === attachTargetCode)?.displayTitle ?? tx("common.nav.matters") },
            }));
            setAttachingTurnIndex(null);
          }
        }
      } catch (err: unknown) {
        if (mountedRef.current) {
          setAttachError(matterError(err, locale));
        }
      } finally {
        if (mountedRef.current) setAttachBusy(false);
      }
    },
    [attachStep, matterChoices, locale, attachSummary, mockState, tx, attachTargetCode, attachKind, activeDetail?.workspaceId],
  );

  const isMultiAgent = useMemo(() => {
    if (!activeDetail) return false;
    return (
      (activeDetail.roster?.length ?? 0) > 1 ||
      activeDetail.mode === "swarm" ||
      activeDetail.mode === "subagent"
    );
  }, [activeDetail]);

  useEffect(() => {
    if (activeDetail && !isMultiAgent && activeTab === "swarm") {
      setActiveTab("timeline");
    }
  }, [activeDetail, isMultiAgent, activeTab]);

  const inspectFile = useCallback(
    (relPath: string, fullPath?: string) => {
      const resolvedPath =
        fullPath ||
        activeDetail?.filesModified?.find((f) => f.relPath === relPath)?.fullPath ||
        activeDetail?.deliverables?.find((d) => d.relPath === relPath)?.fullPath ||
        activeDetail?.filesRead?.find((r) => r.relPath === relPath)?.fullPath ||
        relPath;
      const cleanTitle =
        resolvedPath.includes("/.gemini/") && resolvedPath.includes("/brain/")
          ? resolvedPath.split("/").pop() || relPath
          : relPath;
      setInspectorStack([
        {
          id: `file:${resolvedPath}`,
          title: cleanTitle,
          subtitle: activeDetail?.workspaceLabel || "",
          path: resolvedPath,
          fileUrl: resolvedPath.startsWith("/") ? `file://${resolvedPath}` : "",
        },
      ]);
    },
    [activeDetail],
  );

  const inspectSkillOrConfig = useCallback(
    (name: string, explicitPath?: string, scopeLabel?: string, reason?: string) => {
      const rules = activeDetail?.awakened?.filter(a => a.name === name && (!explicitPath || a.path === explicitPath));
      const chips = activeDetail?.equipment?.filter(e => e.name === name && (!explicitPath || e.filePath === explicitPath));
      const aw = rules?.length === 1 ? rules[0] : undefined;
      const eq = chips?.length === 1 ? chips[0] : undefined;
      const effPath = explicitPath || aw?.path || eq?.filePath || "";
      setInspectorStack([
        {
          id: `cfg:${name}`,
          title: shortRuleLabel(name, effPath),
          subtitle: scopeLabel || aw?.scopeLabel || "",
          path: effPath,
          preview: aw?.excerpt || reason || "",
          fileUrl: effPath.startsWith("/") ? `file://${effPath}` : "",
          actionManageIntent: {
            search: name,
            workspaceId: activeDetail?.workspaceId,
            targetPath: effPath || undefined,
          },
        },
      ]);
    },
    [activeDetail],
  );

  const footprint = useMemo(() => {
    if (!activeDetail) {
      return { models: [], rules: [], skills: [], tools: [] };
    }
    const models =
      activeDetail.modelUsage && activeDetail.modelUsage.length > 0
        ? activeDetail.modelUsage
        : (activeDetail.modelsUsed && activeDetail.modelsUsed.length > 0
            ? activeDetail.modelsUsed
            : [activeDetail.primaryModel]
          )
            .filter(Boolean)
            .map((m) => ({ model: m, steps: 0 }));

    const rules = (activeDetail.awakened ?? [])
      .filter((a) => a.triggerKind === "auto_injected" || a.scopeLabel.toUpperCase().includes("RULE"))
      .map((a) => ({
        id: a.id,
        name: a.name,
        displayName: shortRuleLabel(a.name, a.path),
        path: a.path,
        scopeLabel: a.scopeLabel,
        reason: a.reason,
      }));

    const skills = (activeDetail.awakened ?? [])
      .filter((a) => a.triggerKind === "invoked")
      .map((a) => ({
        id: a.id,
        name: a.name,
        path: a.path,
        scopeLabel: a.scopeLabel,
        reason: a.reason,
      }));

    let tools = activeDetail.toolUsage ?? [];
    if (tools.length === 0 && activeDetail.oscilloscope?.steps) {
      const counts = new Map<string, number>();
      for (const st of activeDetail.oscilloscope.steps) {
        for (const tn of st.toolNames ?? []) {
          counts.set(tn, (counts.get(tn) ?? 0) + 1);
        }
      }
      tools = Array.from(counts.entries())
        .map(([name, count]) => ({ name, count }))
        .sort((a, b) => b.count - a.count);
    }

    return { models, rules, skills, tools };
  }, [activeDetail]);

  const rosterCount = activeDetail?.roster?.length ?? (selectedSummary ? selectedSummary.childCount + 1 : 1);
  const matterLinks = bySession.get(effectiveSelectedId ?? "") ?? [];
  const citations = effectiveSelectedId ? replayLinks[effectiveSelectedId] ?? [] : [];
  const alertVerdict =
    activeDetail?.diagnosticVerdict === "Activity unverified"
      ? isZh ? "没有可靠的记录能确认当前运行状态" : "The current run status could not be verified."
      : formatCompactAlertVerdict(activeDetail?.diagnosticVerdict, isZh);
  const effectiveAnomalyCount =
    activeDetail && selectedSummary && activeDetail.id === selectedSummary.id
      ? activeDetail.anomalyCount ?? selectedSummary.anomalyCount ?? 0
      : selectedSummary?.anomalyCount ?? 0;
  const verdictSeverity =
    (activeDetail?.anomalySeverity || selectedSummary?.anomalySeverity) === "danger"
      ? " is-error"
      : (activeDetail?.anomalySeverity || selectedSummary?.anomalySeverity) === "warn"
        ? " is-warn"
        : "";

  const filesReadList = useMemo<ReadFileItem[]>(
    () => activeDetail?.filesRead ?? [],
    [activeDetail],
  );
  const repoReadRows = useMemo(
    () => filesReadList.filter((r) => !r.isArtifact),
    [filesReadList],
  );
  const artReadRows = useMemo(
    () => filesReadList.filter((r) => r.isArtifact),
    [filesReadList],
  );

  const changedFilesCount = useMemo(() => {
    if (!activeDetail) return 0;
    const delivs = activeDetail.deliverables ?? [];
    if (delivs.length > 0) {
      const repoOnly = delivs.filter((d) => !d.isArtifact);
      return repoOnly.length > 0 ? repoOnly.length : delivs.length;
    }
    return activeDetail.filesModified?.length ?? 0;
  }, [activeDetail]);

  const activeConfigCount = useMemo(() => {
    if (!activeDetail) return 0;
    if (activeDetail.equipment && activeDetail.equipment.length > 0) {
      return activeDetail.equipment.filter(
        (eq) => eq.state === "anomaly" || eq.usedInRun || (eq.badge || "").toUpperCase() !== "IDLE",
      ).length;
    }
    return (activeDetail.awakened ?? []).filter((a) => a.triggerKind !== "dormant").length;
  }, [activeDetail]);

  const tabItems = useMemo(() => {
    if (!activeDetail) return [];
    const tabs: Array<[SessionDetailTab, string, number]> = [
      ["timeline", isZh ? "分轮明细" : "By turn", activeDetail.turns?.length ?? 0],
      ["read", tx("sessions.tab.read"), repoReadRows.length || filesReadList.length],
      ["files", tx("sessions.tab.files"), changedFilesCount],
      ["config", tx("sessions.tab.config"), activeConfigCount],
    ];
    if (isMultiAgent) {
      tabs.push(["swarm", tx("sessions.tab.swarm"), activeDetail.roster?.length ?? 0]);
    }
    return tabs;
  }, [activeDetail, repoReadRows.length, filesReadList.length, changedFilesCount, activeConfigCount, isMultiAgent, isZh, tx]);

  const tabs = useRovingTabs<SessionDetailTab>({
    tabs: tabItems.map(([key]) => key),
    activeTab,
    onSelect: setActiveTab,
  });
  const turnIds = useMemo(() => new Set(activeDetail?.turns?.map((turn) => turn.turnIndex)), [activeDetail]);
  const matchingTurns = useMemo(() => {
    if (!activeToolFilter) return activeDetail?.turns ?? [];
    if (innerFilter)
      return (activeDetail?.turns ?? []).filter((t) =>
        t.nestedToolUsage?.some((v) => v.name === activeToolFilter),
      );
    const steps = activeDetail?.oscilloscope?.steps ?? [];
    const indices = new Set(
      steps.filter((step) => step.toolNames?.includes(activeToolFilter)).map((step) => step.turnIndex),
    );
    return (activeDetail?.turns ?? []).filter(
      (t) => t.toolUsage?.some((item) => item.name === activeToolFilter) || indices.has(t.turnIndex),
    );
  }, [activeDetail, activeToolFilter, innerFilter]);
  const longestTurn = matchingTurns.reduce((longest, t) => Math.max(longest, t.durationSec || 0), 0);
  const filterTool = (name: string, inner: boolean) => {
    setActiveTab("timeline");
    setInnerFilter(inner);
    setActiveToolFilter(name);
    setFocusedTurn(null);
    window.requestAnimationFrame(() =>
      workspace.current?.querySelector(".sw-turn-matches")?.scrollIntoView({ block: "start" }),
    );
  };
  const cursor = matchingTurns.findIndex(
    (t) => t.turnIndex === focusedTurn?.turnIndex && focusedTurn?.sessionId === activeDetail?.id,
  );
  const goToTurn = (index: number, fromFile = false, filter?: TurnFilter) => {
    if (!activeDetail || !turnIds.has(index)) return;
    if (fromFile) setActiveToolFilter(null);
    setActiveTab("timeline");
    setFocusedTurn({ sessionId: activeDetail.id, turnIndex: index, seq: Date.now(), filter });
    window.requestAnimationFrame(() => {
      const row = workspace.current?.querySelector<HTMLElement>(`.sw-turn-row[data-turn-index="${index}"]`);
      row?.querySelector<HTMLElement>(".sw-run-row")?.focus({ preventScroll: true });
      row?.scrollIntoView({ block: filter ? "start" : "nearest" });
    });
  };

  const visibleTools = showAllTools
    ? footprint.tools
    : footprint.tools.slice(0, MAX_INLINE_TOOLS);
  const hiddenToolCount = Math.max(0, footprint.tools.length - MAX_INLINE_TOOLS);

  return (
    <section
      ref={workspace}
      data-slot="sessions-workspace"
      className="sw-shell tp-topology-shell"
      data-focused={Boolean(sessionFilter)}
      aria-label={tx("common.nav.sessions")}
    >
      <aside className="sw-rail" aria-label={tx("sessions.rail.aria")}>
        <div className="sw-rail-controls">
          <div className="sw-search-wrap">
            <Search size={12} className="sw-search-icon" aria-hidden="true" />
            <input
              type="search"
              value={searchQuery}
              placeholder={tx("sessions.rail.searchPlaceholder")}
              className="sw-search-input"
              onChange={(e) => setSearchQuery(e.target.value)}
            />
            {searchQuery && (
              <button
                type="button"
                aria-label={tx("common.action.close")}
                className="sw-search-clear"
                onClick={() => setSearchQuery("")}
              >
                <X size={12} aria-hidden="true" />
              </button>
            )}
          </div>

          <div className="sw-ws-filter-wrap">
            <button
              type="button"
              aria-expanded={wsMenuOpen}
              className="sw-ws-filter-btn"
              onClick={() => setWsMenuOpen((v) => !v)}
            >
              <span className="sw-ws-filter-label">{activeWorkspaceLabel}</span>
              <ChevronDown size={12} className="icon-shrink" aria-hidden="true" />
            </button>
            {wsMenuOpen && (
              <div className="sw-ws-popover" role="listbox">
                <button
                  type="button"
                  role="option"
                  aria-selected={workspaceFilterId === "all"}
                  className={`sw-ws-option${workspaceFilterId === "all" ? " is-selected" : ""}`}
                  onClick={() => {
                    setWorkspaceFilterId("all");
                    setWsMenuOpen(false);
                  }}
                >
                  <span>{tx("sessions.rail.allWorkspaces")}</span>
                  <span>{nonProbeSessions.length}</span>
                </button>
                {workspaceOptions.map((ws) => (
                  <button
                    key={ws.id}
                    type="button"
                    role="option"
                    aria-selected={workspaceFilterId === ws.id}
                    className={`sw-ws-option${workspaceFilterId === ws.id ? " is-selected" : ""}`}
                    onClick={() => {
                      setWorkspaceFilterId(ws.id);
                      setWsMenuOpen(false);
                    }}
                  >
                    <span>{ws.label}</span>
                    <span>{ws.sessionCount}</span>
                  </button>
                ))}
              </div>
            )}
          </div>

          <select
            aria-hidden="true"
            tabIndex={-1}
            className="sr-only bh-session-picker"
            value={effectiveSelectedId ?? ""}
            onChange={(e) => setSelectedId(e.target.value)}
          >
            {visibleSessions.map((s) => (
              <option key={s.id} value={s.id}>
                {s.title}
              </option>
            ))}
          </select>
        </div>

        <ul className="sw-rail-list">
          {visibleSessions.map((s) => {
            const isSel = s.id === effectiveSelectedId;
            const live = isRunningStatus(s.status);
            const anomCount = isSel ? effectiveAnomalyCount : s.anomalyCount ?? 0;
            const dotTone = live
              ? " is-running"
              : s.anomalySeverity === "danger"
                ? " is-error"
                : s.anomalySeverity === "warn"
                  ? " is-warn"
                  : "";
            const agoStr = localizeTimeAgo(s.timeAgo, isZh);
            const durCompact = formatDurationCompact(s.durationSec);
            const fullTip = agoStr ? `${agoStr} · ${formatDurationShort(s.durationSec)}` : formatDurationShort(s.durationSec);
            return (
              <li key={s.id} className="sw-rail-list-item">
                <button
                  type="button"
                  data-session-item={s.id}
                  title={fullTip}
                  className={`sw-rail-item${isSel ? " is-selected" : ""}`}
                  onClick={() => setSelectedId(s.id)}
                >
                  <span className="sw-rail-row-top">
                    <span className="sw-rail-title-wrap">
                      <span className={`sw-status-dot${dotTone}`} aria-hidden="true" />
                      <span className="sw-rail-title">{s.title}</span>
                    </span>
                    {anomCount > 0 && (
                      <span
                        data-session-anomalies={anomCount}
                        className={`sw-rail-anom-badge${s.anomalySeverity === "warn" ? " is-warn" : ""}`}
                      >
                        {anomCount}
                      </span>
                    )}
                  </span>
                  <span className="sw-rail-row-sub">
                    <span className="sw-rail-project">{formatMultiFolderProject(s, isZh)}</span>
                    <span className="sw-rail-dur">{durCompact}</span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      </aside>

      <div className="sw-canvas">
        <div data-slot="session-board" className="session-board run-board">
          {selectedSummary ? (
            <>
              <header className="sw-head">
                <h1 className="sw-title">{(activeDetail ?? selectedSummary).title}</h1>
                <div className="sw-overline-row">
                  <div className="sw-overline">
                    <span>{formatMultiFolderProject(activeDetail ?? selectedSummary, isZh)}</span>

                    {isMultiAgent && (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>{isZh ? `${rosterCount} 成员` : `${rosterCount} agents`}</span>
                      </>
                    )}
                    {showDiagnostics && activeDetail?.tokenBudget && (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>
                          {`${formatTokens(activeDetail.tokenBudget.totalTokens)} / 40k (${activeDetail.tokenBudget.totalPct.toFixed(1)}%)`}
                        </span>
                      </>
                    )}
                  </div>

                  <div className="sw-head-actions">
                    {onReadConversation && (
                      <button
                        type="button"
                        className="bh-keycap-quiet"
                        data-action="read-run-conversation"
                        onClick={() =>
                          onReadConversation(
                            selectedSummary.id,
                            focusedTurn?.sessionId === selectedSummary.id ? focusedTurn.turnIndex : 1,
                          )
                        }
                      >
                        {isZh ? "查看对话" : "View conversation"}
                      </button>
                    )}
                    {activeDetail && (
                      <button
                        type="button"
                        data-action="toggle-session-diagnostics"
                        aria-expanded={showDiagnostics}
                        className="bh-keycap-quiet"
                        onClick={() => setShowDiagnostics((v) => !v)}
                      >
                        <span>{isZh ? "诊断" : "Diagnostics"}</span>
                      </button>
                    )}
                    <button
                      type="button"
                      data-action="refresh-sessions"
                      aria-label={tx("common.action.refresh")}
                      title={tx("common.action.refresh")}
                      className="sw-icon-btn"
                      onClick={() => void loadSnapshot(true)}
                    >
                      <RefreshCw size={13} className={syncing ? "is-spinning" : ""} aria-hidden="true" />
                    </button>
                  </div>
                </div>

                {showDiagnostics && (
                  <div className="sw-head-actions sw-diagnostic-actions">
                    {activeDetail && (activeDetail.equipment?.length || activeDetail.awakened?.length) ? (
                      <button
                        type="button"
                        data-action="toggle-assets-drawer"
                        aria-expanded={assetsDrawerOpen}
                        className="bh-keycap-quiet"
                        onClick={() => setAssetsDrawerOpen((v) => !v)}
                      >
                        <span>
                          {t(
                            "attention.assets.pill",
                            {
                              active:
                                activeDetail.equipmentCounts?.active ??
                                (activeDetail.equipment ?? []).filter(
                                  (e) => e.usedInRun || e.state === "active",
                                ).length,
                              total: activeDetail.equipment?.length ?? activeDetail.awakened?.length ?? 0,
                            },
                            locale,
                          )}
                        </span>
                        {activeDetail.tokenBudget && (
                          <span>
                            {t(
                              "attention.assets.preload",
                              { tokens: formatTokens(activeDetail.tokenBudget.totalTokens) },
                              locale,
                            )}
                          </span>
                        )}
                      </button>
                    ) : null}
                    {activeDetail && (
                      <button
                        type="button"
                        data-action="open-session-postmortem"
                        className="bh-keycap-quiet"
                        onClick={() => setPmOpen(true)}
                      >
                        <FileText size={12} className="icon-shrink" aria-hidden="true" />
                        <span>{t("attention.evidence.postmortemDraft", undefined, locale)}</span>
                      </button>
                    )}
                  </div>
                )}
                {showDiagnostics && assetsDrawerOpen && activeDetail && (
                  <div className="sw-assets-drawer" data-slot="session-assets-drawer">
                    <EquipmentLensBay
                      equipment={activeDetail.equipment}
                      awakened={activeDetail.awakened}
                      tokenBudget={activeDetail.tokenBudget}
                      onInspectConfig={(cfg) =>
                        inspectSkillOrConfig(cfg.name, cfg.path, cfg.scopeLabel, cfg.reason)
                      }
                    />
                  </div>
                )}

                {(matterLinks.length > 0 || citations.length > 0) && (
                  <nav
                    className="sw-matter-links"
                    aria-label={isZh ? "关联事项与回放引用" : "Linked matters and replay citations"}
                  >
                    {matterLinks.map((m) => (
                      <button
                        key={m.code}
                        type="button"
                        onClick={() => onJumpToMatter?.(m.code)}
                        title={m.displayTitle}
                      >
                        {isZh ? "事项" : "Matter"} · {m.displayTitle}
                      </button>
                    ))}
                    <ReplayLinks citations={citations} />
                  </nav>
                )}
                {alertVerdict && (
                  <div className={`sw-verdict-line${verdictSeverity}`} data-slot="diagnostic-verdict">
                    <span>{alertVerdict}</span>
                  </div>
                )}
              </header>

              {activeDetail ? (
                <>
                  {detailFailed === activeDetail.id && (
                    <small className="run-partial" role="status">
                      {isZh
                        ? "刷新失败，当前显示上次读取的记录。"
                        : "Refresh failed. Showing the last available records."}
                    </small>
                  )}
                  <RunOverview
                    key={activeDetail.id}
                    data={activeDetail}
                    onTool={filterTool}
                    onTurn={(index, resource) => goToTurn(index, true, { resource })}
                  />
                  {pinned?.activity && (
                    <details
                      className="run-recent"
                      key={pinned.id + eventFocus}
                      open={!!eventFocus || undefined}
                    >
                      <summary>{isZh ? "最近事件（局部记录）" : "Recent events (partial)"}</summary>
                      <div className="br-overview br-diagnose">
                        <TracePanel session={pinned} focus={eventFocus} />
                      </div>
                    </details>
                  )}
                  {showDiagnostics && (
                    <>
                      <section className="sw-footprint" data-slot="session-footprint">
                        <div className="sw-fp-row">
                          <span className="sw-fp-label">{tx("sessions.footprint.models")}</span>
                          <div className="sw-fp-items">
                            {footprint.models.map((m) => (
                              <span key={m.model} className="sw-tag-static">
                                <span>{m.model}</span>
                                {m.steps > 0 && <span className="sw-tag-cnt">{m.steps}</span>}
                              </span>
                            ))}
                          </div>
                        </div>

                        {!!activeDetail.awakened?.length && (
                          <>
                            <div className="sw-fp-row">
                              <span className="sw-fp-label">{tx("sessions.footprint.rules")}</span>
                              <div className="sw-fp-items">
                                {footprint.rules.length > 0 ? (
                                  footprint.rules.map((r) => (
                                    <button
                                      key={r.id}
                                      type="button"
                                      title={r.path}
                                      className="sw-pill"
                                      onClick={() =>
                                        inspectSkillOrConfig(r.name, r.path, r.scopeLabel, r.reason)
                                      }
                                    >
                                      {r.displayName}
                                    </button>
                                  ))
                                ) : (
                                  <span className="sw-fp-none">—</span>
                                )}
                              </div>
                            </div>

                            <div className="sw-fp-row">
                              <span className="sw-fp-label">{tx("sessions.footprint.skills")}</span>
                              <div className="sw-fp-items">
                                {footprint.skills.length > 0 ? (
                                  footprint.skills.map((sk) => (
                                    <button
                                      key={sk.id}
                                      type="button"
                                      title={sk.path}
                                      className="sw-pill is-skill"
                                      onClick={() =>
                                        inspectSkillOrConfig(sk.name, sk.path, sk.scopeLabel, sk.reason)
                                      }
                                    >
                                      {`◆ ${sk.name}`}
                                    </button>
                                  ))
                                ) : (
                                  <span className="sw-fp-none">—</span>
                                )}
                              </div>
                            </div>
                          </>
                        )}
                        <div className="sw-fp-row">
                          <span className="sw-fp-label">{tx("sessions.footprint.tools")}</span>
                          <div className="sw-fp-items">
                            {visibleTools.length > 0 ? (
                              <>
                                {visibleTools.map((tl) => {
                                  const isAct = !innerFilter && activeToolFilter === tl.name;
                                  return (
                                    <button
                                      key={tl.name}
                                      type="button"
                                      aria-pressed={isAct}
                                      className={`sw-pill${isAct ? " is-active" : ""}`}
                                      onClick={() => {
                                        setActiveTab("timeline");
                                        setInnerFilter(false);
                                        setActiveToolFilter(isAct ? null : tl.name);
                                      }}
                                    >
                                      <span>{tl.name}</span>
                                      <span className="sw-tag-cnt">{tl.count}</span>
                                    </button>
                                  );
                                })}
                                {hiddenToolCount > 0 && (
                                  <button
                                    type="button"
                                    className="sw-pill is-quiet"
                                    onClick={() => setShowAllTools((v) => !v)}
                                  >
                                    {showAllTools
                                      ? tx("sessions.footprint.collapse")
                                      : tx("sessions.footprint.more", { count: hiddenToolCount })}
                                  </button>
                                )}
                              </>
                            ) : (
                              <span className="sw-fp-none">—</span>
                            )}
                          </div>
                        </div>
                      </section>

                      <RunCardiogramModule
                        detail={activeDetail}
                        focusedTurn={focusedTurn}
                        activeToolFilter={innerFilter ? null : activeToolFilter}
                        onClearToolFilter={() => setActiveToolFilter(null)}
                        onInspectFile={inspectFile}
                        onInspectSkill={(sk) => inspectSkillOrConfig(sk)}
                      />
                    </>
                  )}

                  <nav
                    className="sw-tabs-nav"
                    role="tablist"
                    aria-label={isZh ? "诊断详情" : "Diagnostic details"}
                  >
                    {tabItems.map(([tabId, label, count]) => (
                      <button
                        key={tabId}
                        type="button"
                        {...tabs.getTabProps(tabId)}
                        data-session-tab={tabId}
                        className={`sw-tab-trigger${activeTab === tabId ? " is-active" : ""}`}
                        onClick={() => setActiveTab(tabId)}
                      >
                        <span>{label}</span>
                        <span className="sw-tab-count">
                          {!count &&
                          activeDetail.sourceApp === "codex" &&
                          (tabId === "read" || tabId === "files")
                            ? "—"
                            : count}
                        </span>
                      </button>
                    ))}
                  </nav>

                  <div {...tabs.getPanelProps(activeTab)}>
                    {activeTab === "timeline" && (
                      <div className="sw-section-list" data-slot="session-turns-list">
                        {activeToolFilter && (
                          <div className="sw-turn-matches">
                            <strong>{activeToolFilter}</strong>
                            <span role="status">
                              {matchingTurns.length
                                ? isZh
                                  ? matchingTurns.length + " 轮有记录"
                                  : "Turns with evidence · " + matchingTurns.length
                                : isZh
                                  ? "没有对应轮次"
                                  : "No turn-level evidence"}
                            </span>
                            <button
                              className="mt-btn"
                              disabled={cursor <= 0}
                              onClick={() => goToTurn(matchingTurns[cursor - 1].turnIndex)}
                            >
                              {isZh ? "上一轮" : "Previous"}
                            </button>
                            <button
                              className="mt-btn"
                              disabled={cursor >= matchingTurns.length - 1}
                              onClick={() => goToTurn(matchingTurns[cursor + 1].turnIndex)}
                            >
                              {isZh ? "下一轮" : "Next"}
                            </button>
                            <button className="mt-btn mt-btn-quiet" onClick={() => setActiveToolFilter(null)}>
                              {isZh ? "全部轮次" : "All turns"}
                            </button>
                          </div>
                        )}
                        {matchingTurns.length > 0 && (
                          <div className="sw-run-row sw-run-columns" aria-hidden="true">
                            <span>{isZh ? "轮次" : "Turn"}</span>
                            <span>{isZh ? "开始" : "Start"}</span>
                            <span>{isZh ? "用时" : "Time"}</span>
                            <span>{isZh ? "调用" : "Calls"}</span>
                            <span>{isZh ? "封装内" : "Inner"}</span>
                            <span>{isZh ? "整轮异常" : "Turn issues"}</span>
                            <span />
                          </div>
                        )}
                        {matchingTurns.map((turn) => {
                          const isFocused =
                            focusedTurn?.sessionId === activeDetail.id &&
                            focusedTurn?.turnIndex === turn.turnIndex;
                          const isAttaching = attachingTurnIndex === turn.turnIndex;
                          const badgeKey = `${activeDetail.id}:${turn.turnIndex}`;
                          const savedBadge = attachedBadges[badgeKey];

                          const matched = (innerFilter ? turn.nestedToolUsage : turn.toolUsage)?.find(
                            (t) => t.name === activeToolFilter,
                          )?.count;
                          const inner = turn.nestedToolUsage?.reduce((n, v) => n + v.count, 0) ?? 0;
                          const nonzero =
                            turn.commandExits?.reduce((n, v) => n + (v.code ? v.count : 0), 0) ?? 0;
                          const issue = turn.errorCount
                            ? isZh
                              ? `${turn.errorCount} 次报错`
                              : `${turn.errorCount} ${turn.errorCount === 1 ? "error" : "errors"}`
                            : nonzero
                              ? isZh
                                ? `${nonzero} 次非零退出`
                                : `${nonzero} nonzero`
                              : hasGaps(turn)
                                ? isZh
                                  ? "待核实"
                                  : "Unverified"
                                : "—";
                          const elapsed = formatElapsed(turn, isZh);
                          return (
                            <div
                              key={turn.id}
                              data-turn-index={turn.turnIndex}
                              className={`sw-turn-row${isFocused ? " is-focused" : ""}`}
                            >
                              <button
                                type="button"
                                className="sw-run-row"
                                aria-expanded={isFocused}
                                aria-label={
                                  isZh
                                    ? `第 ${turn.turnIndex} 轮，${turn.timestamp}，用时 ${elapsed}，${turn.toolCallCount} 次调用，封装内 ${inner || "—"}，${issue}`
                                    : `Turn ${turn.turnIndex}, ${turn.timestamp}, ${elapsed}, ${turn.toolCallCount} calls, inner ${inner || "—"}, ${issue}`
                                }
                                onClick={() =>
                                  setFocusedTurn(
                                    isFocused
                                      ? null
                                      : {
                                          sessionId: activeDetail.id,
                                          turnIndex: turn.turnIndex,
                                          seq: Date.now(),
                                        },
                                  )
                                }
                              >
                                <span>#{turn.turnIndex}</span>
                                <time>{turn.timestamp || "—"}</time>
                                <span className="sw-row-time" title={elapsed}>
                                  <span>{elapsed}</span>
                                  <span className="sw-time-compact">{elapsed.replaceAll(" ", "")}</span>
                                  {longestTurn > 0 && (turn.durationSec ?? 0) > 0 && (
                                    <meter aria-hidden="true" value={turn.durationSec} max={longestTurn} />
                                  )}
                                </span>
                                <span>
                                  {activeToolFilter
                                    ? !innerFilter
                                      ? (matched ?? "—")
                                      : "—"
                                    : turn.toolCallCount}
                                </span>
                                <span>
                                  {activeToolFilter ? (innerFilter ? (matched ?? "—") : "—") : inner || "—"}
                                </span>
                                <span className={turn.errorCount ? "is-error" : nonzero ? "is-warn" : ""}>
                                  {issue}
                                </span>
                                <ChevronDown size={13} />
                              </button>
                              {(isFocused || isAttaching) && (
                                <div className="sw-run-detail" hidden={!isFocused}>
                                  <div className="sw-turn-head">
                                    <strong>
                                      {isZh ? `第 ${turn.turnIndex} 轮` : `Turn ${turn.turnIndex}`}
                                    </strong>
                                    <span className="sw-turn-head-right">
                                      {savedBadge && onJumpToMatter && (
                                        <button
                                          type="button"
                                          className="sw-pill"
                                          data-action="jump-attached-matter"
                                          onClick={(e) => {
                                            e.stopPropagation();
                                            onJumpToMatter(savedBadge.code);
                                          }}
                                        >
                                          <span>{savedBadge.label}</span>
                                          <ExternalLink size={10} aria-hidden="true" />
                                        </button>
                                      )}
                                      <button
                                        type="button"
                                        data-action="attach-turn-matter"
                                        className={`sw-turn-matter-trigger${isAttaching ? " is-open" : ""}`}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          openTurnAttach(
                                            turn.turnIndex,
                                            turn.userPrompt || activeDetail.title,
                                            (turn.errorSummaries?.length ?? 0) > 0,
                                          );
                                        }}
                                      >
                                        {isZh ? "+ 事项" : "+ Matter"}
                                      </button>
                                    </span>
                                  </div>

                                  <TurnEvidence
                                    key={turn.id + ":" + focusedTurn?.seq}
                                    data={activeDetail}
                                    turn={turn}
                                    selection={
                                      isFocused
                                        ? (focusedTurn?.filter ??
                                          (activeToolFilter
                                            ? { tool: activeToolFilter, inner: innerFilter }
                                            : undefined))
                                        : undefined
                                    }
                                  />
                                  {!!(
                                    turn.filesRead?.length ||
                                    turn.filesModified?.length ||
                                    turn.models?.length > 1
                                  ) && (
                                    <div className="sw-turn-chips">
                                      {turn.models?.length > 1 &&
                                        turn.models.map((m) => <span key={m}>{m}</span>)}
                                      {!!turn.filesRead?.length && (
                                        <span>
                                          {tx("sessions.osc.readTag")} {turn.filesRead.length}
                                        </span>
                                      )}
                                      {!!turn.filesModified?.length && (
                                        <span>
                                          {tx("sessions.osc.editTag")} {turn.filesModified.length}
                                        </span>
                                      )}
                                    </div>
                                  )}
                                  {!focusedTurn?.filter &&
                                    !activeToolFilter &&
                                    Boolean(turn.errorSummaries?.length) && (
                                      <details className="sw-errors" onClick={(e) => e.stopPropagation()}>
                                        <summary>
                                          {isZh
                                            ? `查看 ${turn.errorSummaries?.length} 条报错`
                                            : `Error details (${turn.errorSummaries?.length})`}
                                        </summary>
                                        {(turn.errorSummaries ?? []).map((es, idx) => (
                                          <div key={`${turn.id}:err:${idx}`} className="sw-turn-err">
                                            {`⊗ ${es}`}
                                          </div>
                                        ))}
                                      </details>
                                    )}
                                  <TurnSource
                                    key={activeDetail.id + turn.id}
                                    sid={activeDetail.id}
                                    turn={turn}
                                  />
                                  {isAttaching && (
                                    <form
                                      className="sw-turn-attach-bar"
                                      data-slot="turn-matter-attach-bar"
                                      onClick={(e) => e.stopPropagation()}
                                      onSubmit={(e) =>
                                        void submitTurnAttach(e, activeDetail.id, turn.turnIndex)
                                      }
                                    >
                                      <select
                                        className="sw-turn-attach-select"
                                        aria-label={tx("matters.unassigned.selectTarget")}
                                        value={attachTargetCode}
                                        onChange={(e) => setAttachTargetCode(e.target.value)}
                                      >
                                        {matterChoices.map((m) => (
                                          <option key={m.id} value={m.code}>
                                            {localized(m, locale).displayTitle.slice(0, 24)}
                                          </option>
                                        ))}
                                        <option value="__inbox__">{tx("matters.filter.unassigned")}</option>
                                      </select>
                                      <select
                                        className="sw-turn-attach-select"
                                        aria-label={isZh ? "记录类型" : "Record kind"}
                                        value={attachKind}
                                        onChange={(e) => setAttachKind(e.target.value as TurnAttachKind)}
                                      >
                                        {TURN_ATTACH_KINDS.map((k) => (
                                          <option key={k} value={k}>
                                            {tx(`matters.mode.${k}`)}
                                          </option>
                                        ))}
                                      </select>
                                      <input
                                        type="text"
                                        className="sw-turn-attach-input"
                                        value={attachSummary}
                                        onChange={(e) => setAttachSummary(e.target.value)}
                                        placeholder={tx("matters.drawer.composerProgress")}
                                      />
                                      {attachKind === "blocker" && attachTargetCode !== "__inbox__" && (
                                        <input
                                          className="sw-turn-attach-input"
                                          required
                                          value={attachStep}
                                          onChange={(e) => setAttachStep(e.target.value)}
                                          placeholder={tx("matters.drawer.nextActionStepPrefix")}
                                        />
                                      )}
                                      <button
                                        type="submit"
                                        className="mt-btn mt-btn-primary"
                                        disabled={attachBusy || !attachSummary.trim()}
                                      >
                                        {isZh ? "记入" : "Save"}
                                      </button>
                                      <button
                                        type="button"
                                        className="mt-btn"
                                        onClick={() => {
                                          setAttachingTurnIndex(null);
                                          setAttachError(null);
                                        }}
                                      >
                                        {tx("common.action.cancel")}
                                      </button>
                                      {attachError && <span className="sw-turn-err">{attachError}</span>}
                                    </form>
                                  )}
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}

                    {activeTab === "read" && (
                      <div className="dlv-list" data-slot="read-files-list">
                        {repoReadRows.length === 0 && artReadRows.length === 0 ? (
                          <div className="sw-empty">—</div>
                        ) : (
                          <>
                            {repoReadRows.map((row) => (
                              <FileWithTurns
                                key={row.fullPath || row.relPath}
                                path={row.relPath}
                                indices={row.turnIndices}
                                turnIds={turnIds}
                                onTurn={(index) => goToTurn(index, true)}
                              >
                                <button
                                  type="button"
                                  className="dlv-row"
                                  onClick={() => inspectFile(row.relPath, row.fullPath)}
                                >
                                  <span className="dlv-main">
                                    <span className="dlv-path">{row.relPath}</span>
                                  </span>
                                  <span className="dlv-stats">×{row.readCount}</span>
                                </button>
                              </FileWithTurns>
                            ))}
                            {artReadRows.length > 0 && (
                              <div className="dlv-artifact-group">
                                <div className="tp-inspector-label dlv-artifact-kicker">
                                  {tx("sessions.artifactsHeading", { count: artReadRows.length })}
                                </div>
                                {artReadRows.map((row) => (
                                  <FileWithTurns
                                    key={row.fullPath || row.relPath}
                                    path={row.relPath}
                                    indices={row.turnIndices}
                                    turnIds={turnIds}
                                    onTurn={(index) => goToTurn(index, true)}
                                  >
                                    <button
                                      type="button"
                                      className="dlv-row"
                                      onClick={() => inspectFile(row.relPath, row.fullPath)}
                                    >
                                      <span className="dlv-main">
                                        <span className="dlv-path">{row.relPath}</span>
                                        <span className="dlv-actor">{tx("sessions.artifactTag")}</span>
                                      </span>
                                      <span className="dlv-stats">
                                        <span>{`×${row.readCount}`}</span>
                                      </span>
                                    </button>
                                  </FileWithTurns>
                                ))}
                              </div>
                            )}
                          </>
                        )}
                      </div>
                    )}

                    {activeTab === "swarm" && isMultiAgent && (
                      <div className="sw-section-list" data-slot="swarm-members-list">
                        {(activeDetail.roster ?? []).map((rm) => (
                          <div key={rm.id} className="sw-member-row">
                            <div className="sw-member-head">
                              <span className="sw-member-handle">
                                {`${rm.handle} · ${localizeRosterRole(rm.role, isZh)}`}
                              </span>
                              <span className="sw-member-meta">
                                {`${localizeRosterStatus(rm.status, isZh)} · ${rm.stepCount} · ${rm.model}`}
                              </span>
                            </div>
                            {rm.brief && <div className="sw-member-brief">{rm.brief}</div>}
                          </div>
                        ))}
                      </div>
                    )}

                    {activeTab === "files" && (
                      <DeliverablesBay
                        deliverables={activeDetail.deliverables}
                        filesModified={activeDetail.filesModified}
                        onInspectFile={inspectFile}
                        turnIds={turnIds}
                        onTurn={(index) => goToTurn(index, true)}
                      />
                    )}

                    {activeTab === "config" && (
                      <EquipmentLensBay
                        equipment={activeDetail.equipment}
                        awakened={activeDetail.awakened}
                        tokenBudget={activeDetail.tokenBudget}
                        onInspectConfig={(cfg) =>
                          inspectSkillOrConfig(cfg.name, cfg.path, cfg.scopeLabel, cfg.reason)
                        }
                      />
                    )}
                  </div>
                </>
              ) : (
                <div className="sw-empty">
                  {detailFailed === effectiveSelectedId ? (
                    <button type="button" className="mt-btn" onClick={() => void readSelected()}>
                      {isZh ? "详情读取失败，重试" : "Could not read details. Retry"}
                    </button>
                  ) : (
                    tx("sessions.loadingDetail")
                  )}
                </div>
              )}
            </>
          ) : (
            <div className="sw-empty">
              {snapshotFailed || (effectiveSelectedId && detailFailed === effectiveSelectedId) ? (
                <button type="button" className="mt-btn" onClick={() => void loadSnapshot(true)}>
                  {isZh ? "读取失败，重试" : "Could not load the session. Retry"}
                </button>
              ) : snapshot && !(exactSession && effectiveSelectedId) ? (
                isZh ? (
                  "此会话暂无诊断记录"
                ) : (
                  "No diagnostics available"
                )
              ) : (
                tx("common.status.loading")
              )}
            </div>
          )}
        </div>
      </div>

      <InspectorDrawer
        stack={inspectorStack}
        onClose={() => setInspectorStack([])}
        onBack={() => setInspectorStack((prev) => prev.slice(0, -1))}
        onPush={(p) => setInspectorStack((prev) => [...prev, p])}
        onJumpToSession={(sid) => {
          setSelectedId(sid);
          setInspectorStack([]);
        }}
        onJumpToWorkspaceSessions={(wsId) => {
          setWorkspaceFilterId(wsId);
          setInspectorStack([]);
        }}
        onJumpToManage={(intent) => {
          setInspectorStack([]);
          onJumpToManage(intent);
        }}
      />

      {activeDetail && (
        <PostmortemPreviewModal
          open={pmOpen}
          kind="session"
          targetId={activeDetail.id}
          mockState={mockState}
          onClose={() => setPmOpen(false)}
        />
      )}
    </section>
  );
}
