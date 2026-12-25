import { readFeed, TracePanel, type Feed } from "./ToolTrace";
import { ReplayLinks, useSessionLinks } from "./SessionLinks";
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ChevronDown, ExternalLink, FileText, RefreshCw, Search, X } from "lucide-react";
import type { BountyDraftIntent } from "../App";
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
import { DeliverablesBay } from "./DeliverablesBay";
import { EquipmentLensBay } from "./EquipmentLensBay";
import { InspectorDrawer } from "./InspectorDrawer";
import { RunCardiogramModule } from "./RunCardiogramModule";
import { AccessibleListbox, type AccessibleListboxOption } from "./ui/AccessibleListbox";
import { useRovingTabs } from "./ui/useRovingTabs";

export interface SessionsWorkspaceProps {
  mockState: string | null;
  worktreeFilter?: string | null;
  bountyFilter?: string | null;
  sessionFilter?: string | null;
  eventFocus?: string | null;
  turnFilter?: number | null;
  refreshTick?: number;
  onClearFilter?: () => void;
  onJumpToManage: (intent: ManageIntent) => void;
  onJumpToBounties: () => void;
  onOpenBounty: (intent?: BountyDraftIntent) => void;
  onOpenBountyDiff?: (bountyId: string) => void;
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
  if (n <= 0) return "0s";
  if (n < 60) return `${n}s`;
  const m = Math.floor(n / 60);
  const s = n % 60;
  return s > 0 ? `${m}m ${s}s` : `${m}m`;
}

function formatDurationCompact(sec?: number): string {
  const n = typeof sec === "number" && Number.isFinite(sec) && sec > 0 ? Math.round(sec) : 0;
  if (n <= 0) return "0s";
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
  worktreeFilter?: string | null,
  bountyFilter?: string | null,
  sessionFilter?: string | null,
): boolean {
  const wt = (worktreeFilter || "").trim().toLowerCase();
  const bty = (bountyFilter || "").trim().toLowerCase();
  const sid = (sessionFilter || "").trim().toLowerCase();
  if (!wt && !bty && !sid) return true;

  if (sid && (s.id.toLowerCase() === sid || s.id.toLowerCase().includes(sid))) return true;
  if (bty) {
    const linked = (s.linkedCardId || "").toLowerCase();
    const wlbl = (s.workspaceLabel || "").toLowerCase();
    if (linked === bty || wlbl === bty || s.id.toLowerCase().includes(bty)) return true;
  }
  if (wt) {
    const wtBase = wt.replace(/\/+$/, "").split("/").pop() || "";
    const wsid = (s.workspaceId || "").toLowerCase();
    const wlbl = (s.workspaceLabel || "").toLowerCase();
    if (
      wsid.includes(wt) ||
      wlbl.includes(wt) ||
      (wtBase.length >= 3 && (wlbl === wtBase || wsid.includes(wtBase)))
    ) {
      return true;
    }
  }
  return false;
}

export function SessionsWorkspace({
  mockState,
  worktreeFilter,
  bountyFilter,
  sessionFilter,
  eventFocus,
  turnFilter,
  refreshTick = 0,
  onClearFilter,
  onJumpToManage,
  onOpenBountyDiff,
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
      worktree: worktreeFilter,
      bounty: bountyFilter,
      session: sessionFilter,
    }),
    [mockState, worktreeFilter, bountyFilter, sessionFilter],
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
  const [focusedTurn, setFocusedTurn] = useState<{ sessionId: string; turnIndex: number; seq: number } | null>(null);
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

  const hasDrilldown = Boolean(
    (worktreeFilter && worktreeFilter.trim()) ||
      (bountyFilter && bountyFilter.trim()) ||
      (sessionFilter && sessionFilter.trim()),
  );

  const visibleSessions = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return nonProbeSessions.filter((s) => {
      if (hasDrilldown && !matchesDrilldownFilter(s, worktreeFilter, bountyFilter, sessionFilter)) {
        return false;
      }
      if (workspaceFilterId !== "all") {
        const ids = s.workspaceIds && s.workspaceIds.length > 0 ? s.workspaceIds : [s.workspaceId];
        if (!ids.includes(workspaceFilterId)) return false;
      }
      if (q) {
        const hay = `${s.title} ${formatMultiFolderProject(s, isZh)} ${s.linkedCardId || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [nonProbeSessions, hasDrilldown, worktreeFilter, bountyFilter, sessionFilter, workspaceFilterId, searchQuery, isZh]);

  const effectiveSelectedId = useMemo(() => {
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
  }, [visibleSessions, selectedId, sessionFilter]);

  useEffect(() => {
    setActiveToolFilter(null);
    setShowAllTools(false);
    setAttachingTurnIndex(null);
    setAttachError(null);
  }, [effectiveSelectedId]);

  useEffect(() => {
    if (!effectiveSelectedId) {
      setDetail(null);
      return;
    }
    setDetailFailed("");
    const cached = getCachedSessionDetail(effectiveSelectedId, mockState);
    if (cached) setDetail(cached);

    let cancelled = false;
    const seq = ++detailSeqRef.current;
    fetchSessionDetail(effectiveSelectedId, undefined, mockState)
      .then((res) => {
        if (!cancelled && mountedRef.current && seq === detailSeqRef.current) {
          setDetail(res);
        }
      })
      .catch(() => {
        if (!cancelled && mountedRef.current && seq === detailSeqRef.current && !cached) {
          setDetail(null);
          setDetailFailed(effectiveSelectedId);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [effectiveSelectedId, mockState, refreshTick, manualRefresh]);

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
      if (effectiveSelectedId) {
        const seq = ++detailSeqRef.current;
        void fetchSessionDetail(effectiveSelectedId, undefined, mockState).then((res) => {
          if (mountedRef.current && seq === detailSeqRef.current) setDetail(res);
        });
      }
    }, 3000);
    return () => window.clearInterval(timer);
  }, [mockState, anyRunning, effectiveSelectedId, loadSnapshot]);

  const workspaceOptions = useMemo(
    () => (snapshot?.workspaces ?? []).filter((w) => w.domain !== "Bounty Worktree" || w.sessionCount > 0),
    [snapshot?.workspaces],
  );

  const activeWorkspaceLabel = useMemo(() => {
    if (workspaceFilterId === "all") return tx("sessions.rail.allWorkspaces");
    return (
      workspaceOptions.find((w) => w.id === workspaceFilterId)?.label ??
      tx("sessions.rail.allWorkspaces")
    );
  }, [workspaceFilterId, workspaceOptions, tx]);

  const selectedSummary = useMemo(
    () => visibleSessions.find((s) => s.id === effectiveSelectedId) ?? null,
    [visibleSessions, effectiveSelectedId],
  );

  const activeDetail = detail && detail.id === effectiveSelectedId ? detail : null;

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
      const el = document.querySelector<HTMLElement>(`[data-turn-index="${turnFilter}"]`);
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
      const aw = activeDetail?.awakened?.find((a) => a.name === name);
      const eq = activeDetail?.equipment?.find((e) => e.name === name);
      const effPath = explicitPath || aw?.path || eq?.filePath || "";
      setInspectorStack([
        {
          id: `cfg:${name}`,
          title: shortRuleLabel(name, effPath),
          subtitle: scopeLabel || aw?.scopeLabel || "",
          path: effPath,
          preview: aw?.excerpt || reason || "",
          fileUrl: effPath.startsWith("/") ? `file://${effPath}` : "",
          actionManageIntent: { search: name },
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
  const linkedBountyId = activeDetail?.linkedCardId || selectedSummary?.linkedCardId || "";
  const effectiveDurationSec =
    activeDetail?.oscilloscope?.durationSec ??
    activeDetail?.durationSec ??
    selectedSummary?.durationSec ??
    0;

  const alertVerdict = formatCompactAlertVerdict(activeDetail?.diagnosticVerdict, isZh);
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
      ["timeline", tx("sessions.tab.timeline"), activeDetail.turns?.length ?? 0],
      ["read", tx("sessions.tab.read"), repoReadRows.length || filesReadList.length],
      ["files", tx("sessions.tab.files"), changedFilesCount],
      ["config", tx("sessions.tab.config"), activeConfigCount],
    ];
    if (isMultiAgent) {
      tabs.push(["swarm", tx("sessions.tab.swarm"), activeDetail.roster?.length ?? 0]);
    }
    return tabs;
  }, [activeDetail, repoReadRows.length, filesReadList.length, changedFilesCount, activeConfigCount, isMultiAgent, tx]);

  const tabIds = useMemo<readonly SessionDetailTab[]>(
    () => tabItems.map(([tabId]) => tabId),
    [tabItems],
  );
  const sessionTabs = useRovingTabs<SessionDetailTab>({
    tabs: tabIds,
    activeTab,
    onSelect: setActiveTab,
    idPrefix: "sw-detail",
  });

  const wsFilterListboxOptions = useMemo<
    AccessibleListboxOption<{ id: string; count: number }>[]
  >(
    () => [
      {
        id: "all",
        label: tx("sessions.rail.allWorkspaces"),
        value: { id: "all", count: nonProbeSessions.length },
        selected: workspaceFilterId === "all",
      },
      ...workspaceOptions.map((ws) => ({
        id: ws.id,
        label: ws.label,
        value: { id: ws.id, count: ws.sessionCount },
        selected: workspaceFilterId === ws.id,
      })),
    ],
    [workspaceOptions, workspaceFilterId, nonProbeSessions.length, tx],
  );

  const visibleTools = showAllTools
    ? footprint.tools
    : footprint.tools.slice(0, MAX_INLINE_TOOLS);
  const hiddenToolCount = Math.max(0, footprint.tools.length - MAX_INLINE_TOOLS);

  return (
    <section
      data-slot="sessions-workspace"
      className="sw-shell tp-topology-shell"
      data-focused={Boolean(sessionFilter && !worktreeFilter && !bountyFilter)}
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

          <AccessibleListbox
            mode="trigger"
            idPrefix="sw-ws-filter"
            options={wsFilterListboxOptions}
            open={wsMenuOpen}
            onOpenChange={setWsMenuOpen}
            onSelect={(opt) => setWorkspaceFilterId(opt.value.id)}
            wrapperClassName="sw-ws-filter-wrap"
            triggerClassName="sw-ws-filter-btn"
            popoverClassName="sw-ws-popover"
            listboxAriaLabel={tx("sessions.rail.allWorkspaces")}
            renderTriggerContent={() => (
              <>
                <span className="sw-ws-filter-label">{activeWorkspaceLabel}</span>
                <ChevronDown size={12} className="icon-shrink" aria-hidden="true" />
              </>
            )}
            optionClassName={(_, { isActive, isSelected }) =>
              `sw-ws-option${isSelected ? " is-selected" : ""}${isActive ? " is-active" : ""}`
            }
            renderOption={(opt) => (
              <>
                <span>{opt.label}</span>
                <span>{opt.value.count}</span>
              </>
            )}
          />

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
                  aria-current={isSel ? "true" : undefined}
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
        <div data-slot="session-board" className="session-board">
          {pinned?.activity && <div className="br-overview br-diagnose">
            <h2>{pinned.title}</h2>
            <TracePanel key={pinned.id + eventFocus} session={pinned} focus={eventFocus}/>
          </div>}
          {hasDrilldown && (!sessionFilter || worktreeFilter || bountyFilter) && (
            <div className="ws-action-bar-anchor tp-ws-action-tray">
              <div data-slot="worktree-filter" className="ws-action-bar">
                <div className="bh-worktree-filter-meta">
                  <span>{bountyFilter || worktreeFilter || sessionFilter}</span>
                  <span className="bh-worktree-filter-count">
                    {tx(visibleSessions.length === 1 ? "sessions.filter.one" : "sessions.filter.many", { count: visibleSessions.length })}
                  </span>
                </div>
                {onClearFilter && (
                  <button
                    type="button"
                    data-action="clear-worktree-filter"
                    className="bh-keycap-quiet"
                    onClick={onClearFilter}
                  >
                    {tx("common.action.close")}
                  </button>
                )}
              </div>
            </div>
          )}

          {selectedSummary ? (
            <>
              <header className="sw-head">
                <div className="sw-overline-row">
                  <div className="sw-overline">
                    <span>{formatMultiFolderProject(activeDetail ?? selectedSummary, isZh)}</span>
                    <span className="sw-overline-sep">·</span>
                    <span>{formatDurationShort(effectiveDurationSec)}</span>
                    {isMultiAgent && (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>{isZh ? `${rosterCount} 成员` : `${rosterCount} agents`}</span>
                      </>
                    )}
                    {activeDetail?.tokenBudget && (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>
                          {`${formatTokens(activeDetail.tokenBudget.totalTokens)} / 40k (${activeDetail.tokenBudget.totalPct.toFixed(1)}%)`}
                        </span>
                      </>
                    )}
                  </div>

                  <div className="sw-head-actions">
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
                              active: activeDetail.equipmentCounts?.active ??
                                (activeDetail.equipment ?? []).filter((e) => e.usedInRun || e.state === "active").length,
                              total: (activeDetail.equipment?.length ?? activeDetail.awakened?.length ?? 0),
                            },
                            locale,
                          )}
                        </span>
                        {activeDetail.tokenBudget && (
                          <span>
                            {t("attention.assets.preload", { tokens: formatTokens(activeDetail.tokenBudget.totalTokens) }, locale)}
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
                    {linkedBountyId && onOpenBountyDiff && (
                      <button
                        type="button"
                        data-action="jump-bounty-task"
                        className="bh-keycap-quiet"
                        onClick={() => onOpenBountyDiff(linkedBountyId)}
                      >
                        <span>{tx("sessions.overline.openTask")}</span>
                        <ExternalLink size={11} className="icon-shrink" aria-hidden="true" />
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

                {!pinned?.activity && <h1 className="sw-title">{(activeDetail ?? selectedSummary).title}</h1>}

                {assetsDrawerOpen && activeDetail && (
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
                  <nav className="sw-matter-links" aria-label={isZh ? "关联事项与回放引用" : "Linked matters and replay citations"}>
                    {matterLinks.map(m => (
                      <button key={m.code} type="button" onClick={() => onJumpToMatter?.(m.code)} title={m.displayTitle}>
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

                    <div className="sw-fp-row">
                      <span className="sw-fp-label">{tx("sessions.footprint.tools")}</span>
                      <div className="sw-fp-items">
                        {visibleTools.length > 0 ? (
                          <>
                            {visibleTools.map((tl) => {
                              const isAct = activeToolFilter === tl.name;
                              return (
                                <button
                                  key={tl.name}
                                  type="button"
                                  aria-pressed={isAct}
                                  className={`sw-pill${isAct ? " is-active" : ""}`}
                                  onClick={() =>
                                    setActiveToolFilter((cur) => (cur === tl.name ? null : tl.name))
                                  }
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
                    activeToolFilter={activeToolFilter}
                    onClearToolFilter={() => setActiveToolFilter(null)}
                    onInspectFile={inspectFile}
                    onInspectSkill={(sk) => inspectSkillOrConfig(sk)}
                  />
                    </>
                  )}

                  <nav className="sw-tabs-nav" {...sessionTabs.tablistProps}>
                    {tabItems.map(([tabId, label, count]) => (
                      <button
                        key={tabId}
                        type="button"
                        {...sessionTabs.getTabProps(tabId)}
                        data-session-tab={tabId}
                        className={`sw-tab-trigger${activeTab === tabId ? " is-active" : ""}`}
                        onClick={() => setActiveTab(tabId)}
                      >
                        <span>{label}</span>
                        <span className="sw-tab-count">{count}</span>
                      </button>
                    ))}
                  </nav>

                  {activeTab === "timeline" && (
                    <div
                      className="sw-section-list"
                      data-slot="session-turns-list"
                      {...sessionTabs.getPanelProps("timeline")}
                    >
                      {(activeDetail.turns ?? []).map((turn) => {
                        const isFocused =
                          focusedTurn?.sessionId === activeDetail.id &&
                          focusedTurn?.turnIndex === turn.turnIndex;
                        const turnTools = turn.toolUsage ?? [];
                        const matchesTool =
                          !activeToolFilter ||
                          turnTools.some((tu) => tu.name === activeToolFilter);
                        const turnReads = turn.filesRead?.length ?? 0;
                        const turnWrites = turn.filesModified?.length ?? 0;
                        const showTurnModel =
                          (footprint.models.length > 1) && (turn.models?.length ?? 0) > 0;
                        const isAttaching = attachingTurnIndex === turn.turnIndex;
                        const badgeKey = `${activeDetail.id}:${turn.turnIndex}`;
                        const savedBadge = attachedBadges[badgeKey];

                        return (
                          <div
                            key={turn.id}
                            data-turn-index={turn.turnIndex}
                            className={`sw-turn-row is-interactive${isFocused ? " is-focused" : ""}${!matchesTool ? " is-dimmed" : ""}`}
                          >
                            <div className="sw-turn-head">
                              <button
                                type="button"
                                className="sw-turn-title"
                                aria-pressed={isFocused}
                                onClick={() =>
                                  setFocusedTurn({
                                    sessionId: activeDetail.id,
                                    turnIndex: turn.turnIndex,
                                    seq: Date.now(),
                                  })
                                }
                              >
                                <span className="sw-turn-idx">{`#${turn.turnIndex}`}</span>
                                <span>{turn.userPrompt || activeDetail.title}</span>
                              </button>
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
                                <span className="sw-turn-meta">
                                  {formatDurationShort(turn.durationSec)}
                                </span>
                              </span>
                            </div>

                            {(showTurnModel ||
                              turn.triggeredSkills.length > 0 ||
                              turnTools.length > 0 ||
                              turnReads > 0 ||
                              turnWrites > 0) && (
                              <div className="sw-turn-chips">
                                {showTurnModel &&
                                  turn.models.map((m) => (
                                    <span key={m} className="sw-mini-tag">
                                      {m}
                                    </span>
                                  ))}
                                {turn.triggeredSkills.map((sk) => (
                                  <span key={sk.id} className="sw-mini-tag is-strong">
                                    {`◆ ${sk.name}`}
                                  </span>
                                ))}
                                {turnTools.slice(0, 4).map((tu) => (
                                  <span
                                    key={tu.name}
                                    className={`sw-mini-tag${activeToolFilter === tu.name ? " is-strong" : ""}`}
                                  >
                                    {tu.count > 1 ? `${tu.name} ×${tu.count}` : tu.name}
                                  </span>
                                ))}
                                {turnTools.length > 4 && (
                                  <span className="sw-mini-tag">{`+${turnTools.length - 4}`}</span>
                                )}
                                {turnReads > 0 && (
                                  <span className="sw-mini-tag">
                                    {`${tx("sessions.osc.readTag")} ${turnReads}`}
                                  </span>
                                )}
                                {turnWrites > 0 && (
                                  <span className="sw-mini-tag">
                                    {`${tx("sessions.osc.editTag")} ${turnWrites}`}
                                  </span>
                                )}
                              </div>
                            )}

                            {Boolean(turn.errorSummaries?.length) && <details className="sw-errors" onClick={e => e.stopPropagation()}>
                              <summary>{isZh ? `查看 ${turn.errorSummaries?.length} 条报错` : `Error details (${turn.errorSummaries?.length})`}</summary>
                            {(turn.errorSummaries ?? []).map((es, idx) => (
                              <div key={`${turn.id}:err:${idx}`} className="sw-turn-err">
                                {`⊗ ${es}`}
                              </div>
                            ))}

                            </details>}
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
                                  <option value="__inbox__">
                                    {tx("matters.filter.unassigned")}
                                  </option>
                                </select>
                                <select
                                  className="sw-turn-attach-select"
                                  aria-label={isZh ? "记录类型" : "Record kind"}
                                  value={attachKind}
                                  onChange={(e) =>
                                    setAttachKind(e.target.value as TurnAttachKind)
                                  }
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
                                {attachKind === "blocker" && attachTargetCode !== "__inbox__" && <input
                                  className="sw-turn-attach-input" required value={attachStep}
                                  onChange={e => setAttachStep(e.target.value)} placeholder={tx("matters.drawer.nextActionStepPrefix")} />}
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
                                {attachError && (
                                  <span className="sw-turn-err">{attachError}</span>
                                )}
                              </form>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  {activeTab === "read" && (
                    <div
                      className="dlv-list"
                      data-slot="read-files-list"
                      {...sessionTabs.getPanelProps("read")}
                    >
                      {repoReadRows.length === 0 && artReadRows.length === 0 ? (
                        <div className="sw-empty">—</div>
                      ) : (
                        <>
                          {repoReadRows.map((row) => (
                            <button
                              key={row.fullPath || row.relPath}
                              type="button"
                              className="dlv-row"
                              onClick={() => inspectFile(row.relPath, row.fullPath)}
                            >
                              <span className="dlv-main">
                                <span className="dlv-path">{row.relPath}</span>
                              </span>
                              <span className="dlv-stats">
                                {row.turnIndices.length > 0 && (
                                  <span className="dlv-actor">
                                    {row.turnIndices
                                      .slice(0, 3)
                                      .map((ti) => `T${ti}`)
                                      .join(", ") +
                                      (row.turnIndices.length > 3
                                        ? ` +${row.turnIndices.length - 3}`
                                        : "")}
                                  </span>
                                )}
                                <span>{`×${row.readCount}`}</span>
                              </span>
                            </button>
                          ))}

                          {artReadRows.length > 0 && (
                            <div className="dlv-artifact-group">
                              <div className="tp-inspector-label dlv-artifact-kicker">
                                {tx("sessions.artifactsHeading", { count: artReadRows.length })}
                              </div>
                              {artReadRows.map((row) => (
                                <button
                                  key={row.fullPath || row.relPath}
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
                              ))}
                            </div>
                          )}
                        </>
                      )}
                    </div>
                  )}

                  {activeTab === "swarm" && isMultiAgent && (
                    <div
                      className="sw-section-list"
                      data-slot="swarm-members-list"
                      {...sessionTabs.getPanelProps("swarm")}
                    >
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
                    <div {...sessionTabs.getPanelProps("files")}>
                      <DeliverablesBay
                        deliverables={activeDetail.deliverables}
                        filesModified={activeDetail.filesModified}
                        onInspectFile={inspectFile}
                      />
                    </div>
                  )}

                  {activeTab === "config" && (
                    <div {...sessionTabs.getPanelProps("config")}>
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
                </>
              ) : (
                <div className="sw-empty">{detailFailed === effectiveSelectedId ? (isZh ? "未能读取详情，请刷新重试。" : "Could not load details. Refresh to retry.") : tx("sessions.loadingDetail")}</div>
              )}
            </>
          ) : (
            <div className="sw-empty">{snapshotFailed ? <button className="mt-btn" onClick={() => void loadSnapshot(true)}>{isZh ? "读取失败，重试" : "Scan failed. Retry"}</button> : snapshot ? (isZh ? "此会话暂无诊断记录" : "No diagnostics available") : tx("common.status.loading")}</div>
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
