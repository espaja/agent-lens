import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Archive, Check, CheckCircle2, ChevronDown, ClipboardCopy, ExternalLink, FileText, FolderGit2, GitMerge, Pause, Play, RefreshCw, RotateCcw, Terminal, Trash2, X } from "lucide-react";
import { addReviewAnnotation, dismissReviewAnnotation, fetchBountyInspect, fetchBountyLinkage, getCachedBountyInspect, getCachedBountyLinkage, requestTargetedFix, steerBounty } from "../../api/bountyClient";
import { t, useLocale } from "../../i18n/locale";
import type { BountyActionResponse, BountyInspectResponse, BountyLinkageResponse, BountyListItem, ConcreteExecutionBackend } from "../../types/bounty";
import { getModeLabel, getStatusLabel, toBountyCardDisplayMeta, toBountyCardSummary } from "../../utils/bountyProjection";
import { PostmortemPreviewModal } from "../PostmortemPreviewModal";
import { ConfirmCallout } from "../manage/ConfirmCallout";
import { useClipboardCopy } from "../manage/useClipboardCopy";
import { useDialogSurface } from "../ui/useDialogSurface";
import { useRovingTabs } from "../ui/useRovingTabs";
import { DiffViewerPanel, type DiffAnchorTarget } from "./DiffViewerPanel";
import { GateReportPanel } from "./GateReportPanel";
import { LogViewerPanel } from "./LogViewerPanel";
import { TranscriptTimelinePanel } from "./TranscriptTimelinePanel";

type DrawerTab = "overview" | "diff" | "logs" | "transcript";
type BusyKey = "open" | "verify" | "resume" | "pause" | "impossible" | "merge" | "purge" | "revert" | "steer";
type DrawerConfirmKind = "merge" | "revert" | "purge" | "impossible";

interface PendingDrawerConfirm {
  key: string;
  kind: DrawerConfirmKind;
  status: string;
  mode: BountyListItem["mode"];
  impossibleArchived: boolean;
  mergeCommitSha: string | null;
}

function isDrawerConfirmValid(bounty: BountyListItem | null, snap: PendingDrawerConfirm): boolean {
  if (!bounty) return false;
  if (
    bounty.status !== snap.status ||
    bounty.mode !== snap.mode ||
    Boolean(bounty.impossibleArchived) !== snap.impossibleArchived ||
    (bounty.mergeCommitSha ?? null) !== snap.mergeCommitSha
  ) {
    return false;
  }
  if (snap.kind === "merge") return bounty.status === "READY_TO_MERGE" && bounty.mode !== "explore";
  if (snap.kind === "revert") return bounty.status === "MERGED";
  if (snap.kind === "impossible") return bounty.status === "GATE_BLOCKED" && !bounty.impossibleArchived;
  return !CLOSED_WT.has(bounty.status);
}

export interface BountyLogDrawerProps {
  open: boolean; bounties: BountyListItem[]; selectedId: string | null; selectedRepo?: string | null; initialTab?: DrawerTab; mockState: string | null;
  onSelectBounty: (id: string, repoPath?: string) => void;
  onJumpToSessions?: (target: { worktree: string; bountyId: string; sessionId?: string | null }) => void;
  onOpenAntigravity?: (id: string, repoPath?: string | null) => Promise<BountyActionResponse | void>;
  onVerifyBounty?: (id: string, repoPath?: string | null) => Promise<void>; onResumeBounty?: (id: string, repoPath?: string | null) => Promise<void>; onPauseBounty?: (id: string, repoPath?: string | null) => Promise<void>;
  onMergeBounty?: (id: string, repoPath?: string | null) => Promise<void>; onPurgeBounty?: (id: string, repoPath?: string | null) => Promise<void>; onRevertBounty?: (id: string, repoPath?: string | null) => Promise<void>;
  onTargetedFixTriggered?: () => void; onArchiveImpossible?: (id: string, repoPath?: string | null) => Promise<void>; onClose: () => void;
}

interface LocalHandoffOverride {
  bountyId: string; executionBackend?: ConcreteExecutionBackend; handoffPath?: string;
  handoffPrompt?: string; gateFixPrompt?: string; cliResumeCommand?: string; sessionId?: string | null;
}

const VERIFIABLE = new Set(["GATE_BLOCKED", "PAUSED", "READY_TO_MERGE", "AWAITING_TRIAGE"]);
const FIX_FALLBACK = new Set(["GATE_BLOCKED", "AWAITING_TRIAGE"]);
const CLOSED_WT = new Set(["MERGED", "PURGED", "REVERTED"]);

const fallbackCliResume = (wt: string, sid?: string | null) => `cd "${wt.replace(/"/g, '\\"')}" && agy ${sid?.trim() ? `--resume ${sid.trim()}` : "--continue"}`;
const fallbackTakeoverPrompt = (id: string, mode: string, stage: string, reason: string) =>
  `Read .gate_artifacts/HANDOFF.md in this worktree to resume bounty ${id} (${mode}). Keep all Hard Invariants and read-only protected paths intact, inspect existing worktree changes, fix the ${stage || "gate"} failure${reason ? ` (${reason})` : ""}, and re-run verification until it exits 0.`;
const fallbackGateFixPrompt = (wt: string, stage: string, ec: number | null | undefined, reason: string) =>
  `Outer gate failed on \`${stage || "gate"}\`${typeof ec === "number" ? ` (exit ${ec})` : ""}${wt ? ` in \`${wt}\`` : ""}.${reason ? `\nReason: ${reason}` : ""}\nFix this root cause strictly inside the isolated worktree (do not touch protected paths or the main checkout), re-run verification until it exits 0, then stop so I can run Verify Gate.`;

export function BountyLogDrawer({
  open, bounties, selectedId, selectedRepo, initialTab = "overview", mockState, onSelectBounty, onJumpToSessions,
  onOpenAntigravity, onVerifyBounty, onResumeBounty, onPauseBounty, onMergeBounty, onPurgeBounty, onRevertBounty,
  onTargetedFixTriggered, onArchiveImpossible, onClose,
}: BountyLogDrawerProps) {
  const locale = useLocale(), isZh = locale === "zh-CN";
  const [tab, setTab] = useState<DrawerTab>(initialTab);
  const drawerTabIds = useMemo<readonly DrawerTab[]>(
    () => ["overview", "diff", "logs", "transcript"],
    [],
  );
  const drawerTabs = useRovingTabs<DrawerTab>({
    tabs: drawerTabIds,
    activeTab: tab,
    onSelect: setTab,
    idPrefix: "bh-drawer",
  });
  const [dataState, setDataState] = useState<{ id: string; payload: BountyInspectResponse } | null>(null);
  const [linkageState, setLinkageState] = useState<{ id: string; payload: BountyLinkageResponse } | null>(null);
  const [activeAnchor, setActiveAnchor] = useState<DiffAnchorTarget | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const [drawerBusy, setDrawerBusy] = useState<BusyKey | null>(null);
  const [selectedAttemptId, setSelectedAttemptId] = useState<string | null>(null);
  const [handoffOverride, setHandoffOverride] = useState<LocalHandoffOverride | null>(null);
  const [handoffHighlighted, setHandoffHighlighted] = useState(false);
  const [takeoverOpen, setTakeoverOpen] = useState(false);
  const [pendingConfirm, setPendingConfirm] = useState<PendingDrawerConfirm | null>(null);
  const [steerDrafts, setSteerDrafts] = useState<Record<string, string>>({});
  const [steerNotices, setSteerNotices] = useState<Record<string, "saved" | "resumed">>({});
  const [steerErrors, setSteerErrors] = useState<Record<string, string>>({});
  const [pmOpen, setPmOpen] = useState(false);

  const reqSeqRef = useRef(0);
  const prevActiveIdRef = useRef<string | null>(null);
  const { copiedKey, handleCopyText } = useClipboardCopy();
  const { surfaceRef, backdropProps } = useDialogSurface<HTMLElement>({
    open,
    onClose,
    canClose: !drawerBusy && !pmOpen,
    onBeforeEscape: () => {
      if (pendingConfirm && !drawerBusy) {
        setPendingConfirm(null);
        return true;
      }
      return false;
    },
  });

  const activeId = selectedId || bounties[0]?.id || null;
  const matchingById = useMemo(
    () => (activeId ? bounties.filter((b) => b.id === activeId) : []),
    [bounties, activeId],
  );
  const ambiguousTarget = Boolean(activeId && !selectedRepo && matchingById.length > 1);
  const activeBounty = useMemo(() => {
    if (!activeId) return null;
    if (selectedRepo) {
      // Never silently fall back to another repository's task with the same id.
      return bounties.find((b) => b.id === activeId && b.repoPath === selectedRepo) || null;
    }
    if (matchingById.length > 1) return null;
    return matchingById[0] || null;
  }, [bounties, activeId, selectedRepo, matchingById]);
  const activeRepo = activeBounty?.repoPath || selectedRepo || null;
  const activeKey = activeId ? (activeRepo ? `${activeRepo}::${activeId}` : activeId) : null;
  const canInspectTarget = Boolean(open && activeId && !ambiguousTarget && (!selectedRepo || activeBounty !== null));
  const cachedData = canInspectTarget ? getCachedBountyInspect(activeId!, mockState, activeRepo) : null;
  const cachedLinkage = canInspectTarget ? getCachedBountyLinkage(activeId!, mockState, activeRepo) : null;
  const data = dataState && dataState.id === activeKey ? dataState.payload : cachedData;
  const linkage = linkageState && linkageState.id === activeKey ? linkageState.payload : cachedLinkage;
  const activeStatus = activeBounty?.status ?? data?.status ?? "";
  const activeUpdatedAt = activeBounty?.updatedAt ?? "";

  useEffect(() => { if (open) setTab(initialTab); }, [open, initialTab]);
  useEffect(() => {
    if (!activeKey) return;
    if (activeStatus === "RUNNING" || Boolean(data?.latestCheckpoint?.resumedAt)) {
      setSteerDrafts((prev) => {
        if (!(activeKey in prev)) return prev;
        const next = { ...prev };
        delete next[activeKey];
        return next;
      });
    }
  }, [activeKey, activeStatus, data?.latestCheckpoint?.resumedAt]);

  useEffect(() => {
    if (!open || !activeKey || !pendingConfirm) return;
    if (pendingConfirm.key !== activeKey || !isDrawerConfirmValid(activeBounty, pendingConfirm)) {
      setPendingConfirm(null);
    }
  }, [open, activeKey, activeBounty, pendingConfirm]);

  useEffect(() => {
    if (!canInspectTarget || !activeId || !activeKey) {
      prevActiveIdRef.current = null; setDataState(null); setLinkageState(null); setError(null); setLoading(false);
      setSelectedAttemptId(null); setHandoffHighlighted(false); setTakeoverOpen(false);
      return;
    }
    const idChanged = prevActiveIdRef.current !== activeKey;
    prevActiveIdRef.current = activeKey;
    const warmInspect = getCachedBountyInspect(activeId, mockState, activeRepo), warmLinkage = getCachedBountyLinkage(activeId, mockState, activeRepo);
    if (idChanged) {
      setTab(initialTab); setDataState(warmInspect ? { id: activeKey, payload: warmInspect } : null);
      setLinkageState(warmLinkage ? { id: activeKey, payload: warmLinkage } : null);
      setActiveAnchor(null); setSelectedAttemptId(null); setHandoffHighlighted(false); setTakeoverOpen(false);
    }
    let cancelled = false;
    const seq = ++reqSeqRef.current;
    setLoading(!warmInspect); setError(null);

    fetchBountyInspect(activeId, mockState, undefined, activeRepo)
      .then((res) => { if (seq === reqSeqRef.current && !cancelled) { setDataState({ id: activeKey, payload: res }); setError(null); } })
      .catch((err: unknown) => { if (seq !== reqSeqRef.current || cancelled) return; if (!warmInspect) setError(err instanceof Error ? err.message : "Failed to load telemetry."); })
      .finally(() => { if (seq === reqSeqRef.current && !cancelled) setLoading(false); });

    void fetchBountyLinkage(activeId, mockState, undefined, activeRepo)
      .then((lk) => { if (!cancelled) setLinkageState({ id: activeKey, payload: lk }); })
      .catch((lkErr: unknown) => { if (typeof document !== "undefined") document.documentElement.dataset.linkageLoadFallback = lkErr instanceof Error ? lkErr.message : "linkage_unavailable"; });
    return () => { cancelled = true; };
  }, [canInspectTarget, open, activeId, activeRepo, activeKey, activeStatus, activeUpdatedAt, initialTab, mockState, reloadTick]);

  useEffect(() => {
    if (!canInspectTarget || !activeId || !activeKey || activeStatus !== "RUNNING" || mockState) return;
    let cancelled = false;
    const id = window.setInterval(() => {
      const seq = ++reqSeqRef.current;
      fetchBountyInspect(activeId, mockState, undefined, activeRepo)
        .then((res) => { if (seq === reqSeqRef.current && !cancelled) { setDataState({ id: activeKey, payload: res }); setError(null); } })
        .catch((err: unknown) => { if (seq === reqSeqRef.current && !cancelled && typeof document !== "undefined") document.documentElement.dataset.drawerPollError = err instanceof Error ? err.message : "poll_failed"; });
    }, 1500);
    return () => { cancelled = true; window.clearInterval(id); };
  }, [open, activeId, activeRepo, activeKey, activeStatus, mockState]);

  const allGateRefs = useMemo(() => {
    if (!linkage?.byAttempt) return [];
    const seen = new Set<string>(), out = [];
    for (const att of Object.values(linkage.byAttempt)) {
      for (const ref of att.gateRefs || []) {
        const k = `${ref.gateStage}:${ref.filePath}:${ref.lineStart ?? ""}`;
        if (!seen.has(k)) { seen.add(k); out.push(ref); }
      }
    }
    return out;
  }, [linkage]);

  const handleJumpToLogs = useCallback((aid: string) => { setSelectedAttemptId(aid); setTab("logs"); }, []);
  const handleJumpToDiffFile = useCallback((fp: string, line?: number) => { setActiveAnchor({ filePath: fp, line }); setTab("diff"); }, []);
  const handleJumpToOverview = useCallback(() => setTab("overview"), []);
  const handleJumpToTranscript = useCallback((aid?: string) => { if (aid) setSelectedAttemptId(aid); setTab("transcript"); }, []);

  const handleVisualCaptured = useCallback((next: NonNullable<BountyInspectResponse["visualArtifacts"]>) => {
    if (!activeId || !activeKey) return;
    setDataState((prev) => {
      const base = prev && prev.id === activeKey ? prev.payload : getCachedBountyInspect(activeId, mockState, activeRepo);
      return base ? { id: activeKey, payload: { ...base, visualArtifacts: next } } : prev;
    });
  }, [activeId, activeRepo, activeKey, mockState]);

  const handleAddAnnotation = useCallback(async (payload: { filePath: string; lineNumber: number; side: "old" | "new"; comment: string; hunkHeader?: string; codeAnchor?: string }) => {
    if (!activeId || !activeKey) return;
    await addReviewAnnotation(activeId, activeRepo ? { ...payload, repoPath: activeRepo } : payload);
    setLinkageState({ id: activeKey, payload: await fetchBountyLinkage(activeId, mockState, undefined, activeRepo) });
  }, [activeId, activeRepo, activeKey, mockState]);

  const handleDismissAnnotation = useCallback(async (annId: string) => {
    if (!activeId || !activeKey) return;
    await dismissReviewAnnotation(activeId, annId, undefined, activeRepo);
    setLinkageState({ id: activeKey, payload: await fetchBountyLinkage(activeId, mockState, undefined, activeRepo) });
  }, [activeId, activeRepo, activeKey, mockState]);

  const handleRequestTargetedFix = useCallback(async () => {
    if (!activeId) return;
    await requestTargetedFix(activeId, activeRepo ? { repoPath: activeRepo } : undefined); onTargetedFixTriggered?.(); setReloadTick((n) => n + 1);
  }, [activeId, activeRepo, onTargetedFixTriggered]);

  const latestAttemptMeta = useMemo(() => {
    const tE = Array.isArray(data?.transcriptEntries) ? data.transcriptEntries : [];
    const lE = Array.isArray(data?.logAttempts) ? data.logAttempts : [];
    const lastT = tE[tE.length - 1] ?? null, lastL = lE[lE.length - 1] ?? null;
    const kind = lastT?.kind ?? lastL?.kind ?? "strike";
    let verifyIndex = lastT?.verifyIndex ?? lastL?.verifyIndex;
    if (kind === "manual_verify" && (!verifyIndex || verifyIndex <= 0)) verifyIndex = Math.max(1, tE.filter((e) => e.kind === "manual_verify").length || lE.filter((e) => e.kind === "manual_verify").length);
    let rebaseIndex = lastT?.rebaseIndex ?? lastL?.rebaseIndex;
    if (kind === "merge_rebase_gate" && (!rebaseIndex || rebaseIndex <= 0)) rebaseIndex = Math.max(1, tE.filter((e) => e.kind === "merge_rebase_gate").length || lE.filter((e) => e.kind === "merge_rebase_gate").length);
    return { attemptKind: kind, verifyIndex, rebaseIndex };
  }, [data?.transcriptEntries, data?.logAttempts]);

  if (!open) return null;

  const report = data?.lastGateReport || null;
  const worktreePath = (data?.full_worktree_path || "").trim(), hasWorktree = worktreePath.length > 0;
  const isClosed = Boolean(activeBounty && CLOSED_WT.has(activeBounty.status));
  const isBlocked = activeBounty?.status === "GATE_BLOCKED", isPaused = activeBounty?.status === "PAUSED";
  const isDeferredPaused = Boolean(isPaused && !hasWorktree);
  const canResumeWorktree = Boolean(mockState || hasWorktree || isDeferredPaused);
  const isReady = activeBounty?.status === "READY_TO_MERGE", isMerged = activeBounty?.status === "MERGED";
  const isImpArchived = Boolean(activeBounty?.impossibleArchived), canVerify = Boolean(activeBounty && VERIFIABLE.has(activeBounty.status));

  const showMerge = Boolean(isReady && onMergeBounty), showResume = Boolean((isBlocked || isPaused) && onResumeBounty);
  const showPause = Boolean(activeStatus === "RUNNING" && onPauseBounty), showVerify = Boolean(!isClosed && onVerifyBounty);
  const showPurge = Boolean(activeBounty && !isClosed && onPurgeBounty), showRevert = Boolean(isMerged && onRevertBounty), showImp = Boolean(isBlocked && onArchiveImpossible);
  const showWtBar = Boolean(activeId && activeBounty && ((!isClosed && (onOpenAntigravity || onVerifyBounty || onResumeBounty || onPauseBounty || onMergeBounty || onPurgeBounty || onArchiveImpossible)) || showRevert));

  const ov = handoffOverride && handoffOverride.bountyId === activeKey ? handoffOverride : null;
  const executionBackend: ConcreteExecutionBackend = ov?.executionBackend || data?.handoff?.executionBackend || data?.executionBackend || activeBounty?.executionBackend || "headless_cli";
  const isDesktop = executionBackend === "desktop_native";
  const handoffPath = ov?.handoffPath || data?.handoff?.handoffPath || null;
  const sessionId = ov?.sessionId ?? data?.handoff?.sessionId ?? null;
  const desktopConvTitle = data?.handoff?.desktopConversationTitle || null;
  const desktopConvUrl = data?.handoff?.desktopConversationUrl || (isDesktop && sessionId ? `conversation://${sessionId}` : null);
  const gateFixPrompt = isDesktop ? (ov?.gateFixPrompt || data?.handoff?.gateFixPrompt || (FIX_FALLBACK.has(activeBounty?.status || "") || (report && !report.passed) ? fallbackGateFixPrompt(worktreePath, report?.stage || "gate", report?.exitCode, report?.reason || "") : "")) : "";
  const cliResumeCmd = isDesktop ? "" : (ov?.cliResumeCommand || data?.handoff?.cliResumeCommand || (hasWorktree ? fallbackCliResume(worktreePath, sessionId) : ""));
  const handoffPrompt = isDesktop ? "" : (ov?.handoffPrompt || data?.handoff?.handoffPrompt || (activeId && activeBounty ? fallbackTakeoverPrompt(activeId, activeBounty.mode, report?.stage || "gate", report?.reason || "") : ""));
  const hasHandoffContent = isDesktop ? Boolean(gateFixPrompt || desktopConvUrl) : Boolean(cliResumeCmd || handoffPrompt);
  const showTakeoverToggle = Boolean(showWtBar && !isClosed && (onOpenAntigravity || hasHandoffContent));
  const failureFirst = isBlocked || Boolean(report && !report.passed && report.stage !== "running");

  const wtHint = isMerged ? `${t("bounty.status.MERGED")}${activeBounty?.mergeCommitSha ? ` (${activeBounty.mergeCommitSha.slice(0, 8)})` : ""}`
    : isDesktop ? (desktopConvTitle || sessionId || t(hasWorktree ? "bounty.drawer.worktreeReady" : "bounty.drawer.worktreeMissing"))
    : sessionId ? t("bounty.drawer.cliReady") : t(hasWorktree || handoffPath || mockState ? "bounty.drawer.handoffSynced" : "bounty.drawer.worktreeMissing");

  const runAction = async (key: BusyKey, fn?: (id: string, repoPath?: string | null) => Promise<void>) => {
    if (!activeId || !fn || drawerBusy) return;
    setDrawerBusy(key);
    try {
      await fn(activeId, activeRepo);
      if (key === "resume" && activeKey) {
        setSteerDrafts((prev) => {
          if (!(activeKey in prev)) return prev;
          const next = { ...prev };
          delete next[activeKey];
          return next;
        });
      }
      setPendingConfirm(null);
      setReloadTick((n) => n + 1);
    } finally { setDrawerBusy(null); }
  };

  const requestDrawerConfirm = (kind: DrawerConfirmKind) => {
    if (!activeKey || !activeBounty || ambiguousTarget || drawerBusy) return;
    const snap: PendingDrawerConfirm = {
      key: activeKey,
      kind,
      status: activeBounty.status,
      mode: activeBounty.mode,
      impossibleArchived: Boolean(activeBounty.impossibleArchived),
      mergeCommitSha: activeBounty.mergeCommitSha ?? null,
    };
    if (!isDrawerConfirmValid(activeBounty, snap)) return;
    setPendingConfirm(snap);
  };

  const renderDrawerConfirm = () => {
    if (!pendingConfirm || !activeBounty || pendingConfirm.key !== activeKey || !isDrawerConfirmValid(activeBounty, pendingConfirm)) return null;
    const kind = pendingConfirm.kind;
    const summary = toBountyCardSummary(activeBounty, locale);
    const meta = toBountyCardDisplayMeta(activeBounty);
    const summaryLine = t("bounty.confirm.summary", {
      title: summary.headline,
      repo: meta.repoName || activeBounty.repoPath || "-",
      mode: getModeLabel(activeBounty.mode, locale),
      status: getStatusLabel(activeBounty.status, locale),
    }, locale);
    const shaShort = activeBounty.mergeCommitSha ? activeBounty.mergeCommitSha.slice(0, 7) : "";
    const impact =
      kind === "purge" ? t("bounty.confirm.purgeDesc", { id: activeBounty.id }, locale)
      : kind === "merge" ? t("bounty.confirm.mergeDesc", { id: activeBounty.id }, locale)
      : kind === "impossible" ? t("bounty.confirm.impossibleDesc", { id: activeBounty.id }, locale)
      : shaShort ? t("bounty.confirm.revertDescSha", { sha: shaShort }, locale)
      : t("bounty.confirm.revertDesc", undefined, locale);
    const title =
      kind === "purge" ? t("bounty.confirm.purgeTitle", undefined, locale)
      : kind === "merge" ? t("bounty.confirm.mergeTitle", { id: activeBounty.id }, locale)
      : kind === "impossible" ? t("bounty.confirm.impossibleTitle", { id: activeBounty.id }, locale)
      : t("bounty.confirm.revertTitle", { id: activeBounty.id }, locale);
    const confirmLabel =
      kind === "purge" ? t("bounty.confirm.purgeBtn", undefined, locale)
      : kind === "merge" ? t("bounty.confirm.mergeBtn", undefined, locale)
      : kind === "impossible" ? t("bounty.confirm.impossibleBtn", undefined, locale)
      : t("bounty.confirm.revertBtn", undefined, locale);
    const busyLabel =
      kind === "purge" ? t("bounty.confirm.purgeBusy", undefined, locale)
      : kind === "merge" ? t("bounty.confirm.mergeBusy", undefined, locale)
      : kind === "impossible" ? t("bounty.confirm.impossibleBusy", undefined, locale)
      : t("bounty.confirm.revertBusy", undefined, locale);
    const handler =
      kind === "purge" ? onPurgeBounty
      : kind === "merge" ? onMergeBounty
      : kind === "impossible" ? onArchiveImpossible
      : onRevertBounty;
    return (
      <div className="bh-drawer-confirm-wrap">
        <ConfirmCallout
          key={`${activeKey}:${kind}`}
          tone={kind === "purge" || kind === "impossible" ? "danger" : "warn"}
          title={title}
          description={`${summaryLine} — ${impact}`}
          confirmLabel={confirmLabel}
          busyLabel={busyLabel}
          cancelLabel={t("common.action.cancel", undefined, locale)}
          busy={drawerBusy === kind}
          onConfirm={() => {
            if (!isDrawerConfirmValid(activeBounty, pendingConfirm)) {
              setPendingConfirm(null);
              return;
            }
            void runAction(kind, handler);
          }}
          onCancel={() => setPendingConfirm(null)}
        />
      </div>
    );
  };

  const canSteer = Boolean(activeId && activeBounty && !ambiguousTarget && !isClosed && (isPaused || isBlocked) && !mockState);
  const unresumedCheckpoint = data?.latestCheckpoint && !data.latestCheckpoint.resumedAt ? data.latestCheckpoint : null;
  const unresumedCheckpointNote = unresumedCheckpoint?.steeringNote ?? "";
  const activeSteerDraft = activeKey ? (steerDrafts[activeKey] ?? unresumedCheckpointNote) : "";
  const activeSteerNotice = activeKey ? steerNotices[activeKey] : undefined;
  const activeSteerError = activeKey ? (steerErrors[activeKey] ?? "") : "";

  const handleSteerSubmit = async (autoResume: boolean) => {
    if (!activeId || !activeKey || !canSteer || drawerBusy) return;
    const targetKey = activeKey;
    const trimmed = activeSteerDraft.trim();
    if (!trimmed || trimmed.length > 4000) return;
    setDrawerBusy("steer");
    setSteerNotices((prev) => {
      if (!(targetKey in prev)) return prev;
      const next = { ...prev };
      delete next[targetKey];
      return next;
    });
    setSteerErrors((prev) => {
      if (!(targetKey in prev)) return prev;
      const next = { ...prev };
      delete next[targetKey];
      return next;
    });
    try {
      await steerBounty(activeId, {
        steeringNote: trimmed,
        autoResume,
        repoPath: activeRepo || undefined,
        expectedCheckpointId: unresumedCheckpoint?.checkpointId,
        expectedRevision: data?.revision,
      });
      setSteerNotices((prev) => ({ ...prev, [targetKey]: autoResume ? "resumed" : "saved" }));
      if (autoResume) {
        setSteerDrafts((prev) => {
          const curVal = (prev[targetKey] ?? unresumedCheckpointNote).trim();
          if (curVal !== trimmed) return prev;
          const next = { ...prev };
          delete next[targetKey];
          return next;
        });
        onTargetedFixTriggered?.();
      }
      setReloadTick((n) => n + 1);
    } catch (err: unknown) {
      const msg = err instanceof Error && err.message ? err.message : t("attention.steer.failedNotice", undefined, locale);
      setSteerErrors((prev) => ({ ...prev, [targetKey]: msg }));
    } finally {
      setDrawerBusy(null);
    }
  };

  const handleOpenEditor = async () => {
    if (!activeId || !activeKey || !onOpenAntigravity || drawerBusy) return;
    setDrawerBusy("open");
    try {
      const res = await onOpenAntigravity(activeId, activeRepo);
      if (res) setHandoffOverride({ bountyId: activeKey, executionBackend: res.executionBackend, handoffPath: res.handoffPath, handoffPrompt: res.handoffPrompt, gateFixPrompt: res.gateFixPrompt, cliResumeCommand: res.cliResumeCommand, sessionId: res.sessionId });
      setHandoffHighlighted(true); setTakeoverOpen(true); setReloadTick((n) => n + 1);
    } finally { setDrawerBusy(null); }
  };

  const resolvedHeartbeat = data?.heartbeat ?? activeBounty?.heartbeat ?? null;
  const gatePanel = tab === "overview" && data ? (
    <GateReportPanel report={report} gateStages={data.gateStages} heartbeat={resolvedHeartbeat} status={activeBounty?.status ?? data.status} stopReason={data.stopReason} maxStrikes={data.maxStrikes ?? activeBounty?.maxStrikes} attemptKind={latestAttemptMeta.attemptKind} verifyIndex={latestAttemptMeta.verifyIndex} rebaseIndex={latestAttemptMeta.rebaseIndex} gateRefs={allGateRefs} onJumpToDiffFile={handleJumpToDiffFile} />
  ) : null;
  const headerSub = bounties.length === 0 ? (activeId || t("bounty.drawer.noSelection")) : activeBounty ? `${t(`bounty.mode.${activeBounty.mode}`)} · ${t(`bounty.status.${activeBounty.status}`)}` : "";

  return (
    <div className="tp-sheet-backdrop bh-drawer-backdrop" {...backdropProps}>
      <aside ref={surfaceRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="bh-bounty-drawer-title" data-slot="bounty-drawer" data-open="true" className="tp-sheet bh-drawer">
        <div className="tp-sheet-head">
          <div className="tp-sheet-head-copy">
            <h2 id="bh-bounty-drawer-title" className="tp-sheet-title">{t("bounty.drawer.title")}</h2>
            {headerSub && <span className="tp-sheet-sub tp-mono">{headerSub}</span>}
          </div>
          <div className="tp-sheet-actions">
            {activeId && (
              <button
                type="button"
                data-action="drawer-postmortem-draft"
                className="tp-keycap bh-drawer-jump-btn"
                onClick={() => setPmOpen(true)}
              >
                <FileText size={13} className="icon-shrink" aria-hidden="true" />
                <span>{t("attention.evidence.postmortemDraft", undefined, locale)}</span>
              </button>
            )}
            {activeId && onJumpToSessions && (
              <button type="button" data-action="jump-session" className="tp-keycap bh-drawer-jump-btn" disabled={loading && !data} onClick={() => { onClose(); onJumpToSessions({ worktree: hasWorktree ? worktreePath : activeId, bountyId: activeId, sessionId: sessionId || undefined }); }} title={t("bounty.drawer.openInSessionsTip")}>
                <ExternalLink size={13} className="icon-shrink" aria-hidden="true" /><span>{t("bounty.drawer.openInSessions")}</span>
              </button>
            )}
            {activeId && <button type="button" className="tp-keycap bh-icon-keycap" onClick={() => setReloadTick((n) => n + 1)} disabled={loading} aria-label={t("bounty.drawer.reloadTip")} title={t("bounty.drawer.reloadTip")}><RefreshCw size={13} className={loading ? "is-spinning" : ""} aria-hidden="true" /></button>}
            <button type="button" className="tp-keycap bh-icon-keycap" onClick={onClose} aria-label={t("bounty.drawer.closeTip")} title={t("bounty.drawer.closeTip")}><X size={14} aria-hidden="true" /></button>
          </div>
        </div>

        <div className="tp-sheet-bar">
          {bounties.length > 0 && (
            <select
              className="bh-select bh-drawer-bounty-select tp-mono"
              aria-label={t("bounty.drawer.selectBounty")}
              value={activeKey || ""}
              onChange={(e) => {
                const picked = bounties.find((b) => (b.repoPath ? `${b.repoPath}::${b.id}` : b.id) === e.target.value);
                if (picked) onSelectBounty(picked.id, picked.repoPath);
              }}
            >
              {bounties.map((b) => {
                const k = b.repoPath ? `${b.repoPath}::${b.id}` : b.id;
                const label = b.repoName ? `${b.id} · ${b.repoName} (${t(`bounty.status.${b.status}`)})` : `${b.id} (${t(`bounty.status.${b.status}`)})`;
                return <option key={k} value={k}>{label}</option>;
              })}
            </select>
          )}
          <div className="tp-well bh-drawer-tabs" {...drawerTabs.tablistProps} aria-label={t("bounty.drawer.tabsAria")}>
            {([["overview", "bounty.drawer.tabOverview"], ["diff", "bounty.drawer.tabDiff"], ["logs", "bounty.drawer.tabLogs"], ["transcript", "bounty.drawer.tabTranscript"]] as const).map(([k, lk]) => (
              <button key={k} type="button" {...drawerTabs.getTabProps(k)} data-drawer-tab={k} className={`bh-tab-btn${tab === k ? " is-active" : ""}`} onClick={() => setTab(k)}>{t(lk)}</button>
            ))}
          </div>
        </div>

        {showWtBar && tab === "overview" && (
          <div className="bh-drawer-worktree-bar">
            <div className="bh-drawer-worktree-top">
              <div className="bh-drawer-worktree-meta">
                <span className="tp-mono bh-engine-badge" data-engine-badge={executionBackend}>{t(isDesktop ? "bounty.modal.engineDesktop" : "bounty.modal.engineCli")}</span>
                <span className="tp-mono bh-drawer-worktree-hint" title={wtHint}>{wtHint}</span>
              </div>
              <div className="bh-drawer-worktree-actions">
                {(showMerge || showResume || showPause || showVerify || showRevert) && (
                  <div className="bh-drawer-action-group is-primary">
                    {showMerge && <button type="button" data-action="drawer-merge" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null || activeBounty?.mode === "explore"} onClick={() => requestDrawerConfirm("merge")} title={activeBounty?.mode === "explore" ? t("bounty.action.mergeDisabledExplore", undefined, locale) : (isZh ? "将已验证的工作树合并到目标分支" : "Merge verified worktree into base branch")}><GitMerge size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "merge" ? "..." : t("bounty.action.merge")}</span></button>}
                    {showResume && <button type="button" data-action="resume" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null || (loading && !data) || isImpArchived || !canResumeWorktree} onClick={() => void runAction("resume", onResumeBounty)} title={isImpArchived ? (isZh ? "已归档至 IMPOSSIBLE.md" : "Already archived to IMPOSSIBLE.md") : canResumeWorktree ? (isZh ? "携带失败诊断或纠偏指令恢复执行" : "Resume execution with diagnostics or steering note") : t("bounty.drawer.worktreeMissing", undefined, locale)}><Play size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "resume" ? t("bounty.drawer.resuming") : t("bounty.action.resume")}</span></button>}
                    {showPause && <button type="button" data-action="pause-bounty" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null} onClick={() => void runAction("pause", onPauseBounty)}><Pause size={13} className="icon-shrink" aria-hidden="true" /><span>{t("bounty.action.pause")}</span></button>}
                    {showRevert && <button type="button" data-action="drawer-revert" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null} onClick={() => requestDrawerConfirm("revert")} title={activeBounty?.mergeCommitSha ? (isZh ? `回滚提交 ${activeBounty.mergeCommitSha.slice(0, 8)}` : `Revert commit ${activeBounty.mergeCommitSha.slice(0, 8)}`) : (isZh ? "回滚已合并的提交" : "Revert merged commit")}><RotateCcw size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "revert" ? "..." : t("bounty.action.revert")}</span></button>}
                    {showVerify && <button type="button" data-action="verify-bounty" className={`tp-keycap${showMerge || showResume || showPause || showRevert ? "" : " bh-keycap-primary"} bh-drawer-jump-btn`} disabled={drawerBusy !== null || (loading && !data) || !canVerify || (!mockState && !hasWorktree)} onClick={() => void runAction("verify", onVerifyBounty)} title={!canVerify ? (isZh ? "仅阻塞、可合并、暂停或待分诊任务支持重新验门" : "Only Blocked, Ready, Paused, or Triage tasks can be verified") : hasWorktree || mockState ? (isZh ? "在当前工作树改动上重新运行门禁检查" : "Re-run verification gate on current worktree edits") : t("bounty.drawer.worktreeMissing", undefined, locale)}><CheckCircle2 size={13} className="icon-shrink" aria-hidden="true" /><span>{t(drawerBusy === "verify" ? "bounty.drawer.verifying" : "bounty.drawer.verifyGate")}</span></button>}
                  </div>
                )}
                {(showTakeoverToggle || showImp || showPurge) && (
                  <div className="bh-drawer-action-group is-secondary">
                    {showTakeoverToggle && (
                      <button type="button" data-action="toggle-takeover" className="tp-keycap bh-keycap-quiet bh-drawer-jump-btn bh-takeover-toggle" aria-expanded={takeoverOpen} aria-controls="bh-takeover-panel" onClick={() => { if (takeoverOpen) setHandoffHighlighted(false); setTakeoverOpen(!takeoverOpen); }} title={t(isDesktop ? "bounty.drawer.takeoverDesktopHint" : "bounty.drawer.takeoverCliHint", undefined, locale)}>
                        <Terminal size={13} className="icon-shrink" aria-hidden="true" /><span>{t("bounty.drawer.takeover")}</span><ChevronDown size={12} className="bh-takeover-chevron icon-shrink" aria-hidden="true" />
                      </button>
                    )}
                    {showImp && <button type="button" data-action="impossible" className="tp-keycap bh-keycap-quiet bh-drawer-jump-btn" disabled={drawerBusy !== null || (loading && !data) || isImpArchived} onClick={() => requestDrawerConfirm("impossible")} title={isImpArchived ? (isZh ? "已归档至 IMPOSSIBLE.md" : "Already archived to IMPOSSIBLE.md") : (isZh ? "将失败记录归档至 IMPOSSIBLE.md 并清理工作树" : "Archive failure record to IMPOSSIBLE.md and clean up worktree")}><Archive size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "impossible" ? t("bounty.drawer.archiving") : isImpArchived ? t("bounty.drawer.archived") : t("bounty.action.impossible")}</span></button>}
                    {showPurge && <button type="button" data-action="drawer-purge" className="tp-keycap bh-keycap-quiet bh-drawer-jump-btn" disabled={drawerBusy !== null} onClick={() => requestDrawerConfirm("purge")} title={isZh ? "废弃此任务并清理隔离工作树" : "Discard worktree and remove this task"}><Trash2 size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "purge" ? "..." : t("bounty.action.purge")}</span></button>}
                  </div>
                )}
              </div>
            </div>
            {renderDrawerConfirm()}

            {canSteer && (
              <div className="br-steer-box" data-slot="bounty-steer-panel">
                <div className="br-steer-head">
                  <strong>{t("attention.steer.title", undefined, locale)}</strong>
                  <div className="br-steer-meta">
                    {unresumedCheckpoint && unresumedCheckpoint.steeringNote && (
                      <span>{t("attention.steer.draftActive", undefined, locale)}</span>
                    )}
                    <span>{t("attention.steer.charCount", { count: activeSteerDraft.length }, locale)}</span>
                  </div>
                </div>
                <textarea
                  aria-label={t("attention.steer.title", undefined, locale)}
                  className="br-steer-input"
                  maxLength={4000}
                  disabled={drawerBusy === "steer"}
                  placeholder={t("attention.steer.placeholder", undefined, locale)}
                  value={activeSteerDraft}
                  onChange={(e) => {
                    if (!activeKey) return;
                    const val = e.target.value.slice(0, 4000);
                    setSteerDrafts((prev) => ({ ...prev, [activeKey]: val }));
                  }}
                />
                {activeSteerError && <p role="alert" className="br-alert">{activeSteerError}</p>}
                {activeSteerNotice && (
                  <p role="status" className="br-observer-notice">
                    {t(
                      activeSteerNotice === "resumed"
                        ? "attention.steer.resumedNotice"
                        : "attention.steer.savedNotice",
                      undefined,
                      locale,
                    )}
                  </p>
                )}
                <div className="br-steer-actions">
                  <div className="br-steer-btns">
                    <button
                      type="button"
                      data-action="steer-save-draft"
                      className="tp-keycap bh-compact-btn"
                      disabled={drawerBusy !== null || !activeSteerDraft.trim()}
                      onClick={() => void handleSteerSubmit(false)}
                    >
                      {t("attention.steer.saveDraft", undefined, locale)}
                    </button>
                    <button
                      type="button"
                      data-action="steer-resume"
                      className="tp-keycap bh-keycap-primary bh-compact-btn"
                      disabled={drawerBusy !== null || !activeSteerDraft.trim() || !canResumeWorktree}
                      onClick={() => void handleSteerSubmit(true)}
                    >
                      {t("attention.steer.resumeWithNote", undefined, locale)}
                    </button>
                  </div>
                </div>
              </div>
            )}

            {showTakeoverToggle && takeoverOpen && (
              <div id="bh-takeover-panel" role="region" aria-label={t("bounty.drawer.manualTakeover", undefined, locale)} className={`bh-handoff-strip${handoffHighlighted ? " is-highlighted" : ""}`} data-handoff-backend={executionBackend}>
                <div className="bh-takeover-head">
                  <div className="bh-takeover-head-copy">
                    <span className="bh-handoff-label">{t("bounty.drawer.manualTakeover")}</span>
                    <span className="bh-takeover-hint">{t(isDesktop ? "bounty.drawer.takeoverDesktopHint" : "bounty.drawer.takeoverCliHint")}</span>
                  </div>
                  {onOpenAntigravity && (
                    <button type="button" data-action="open-antigravity" className="tp-keycap bh-compact-btn" disabled={drawerBusy !== null || (loading && !data) || (!mockState && !hasWorktree)} onClick={() => void handleOpenEditor()} title={!(hasWorktree || mockState) ? t("bounty.drawer.worktreeMissing", undefined, locale) : t(isDesktop ? "bounty.drawer.openWorktree" : "bounty.drawer.coldHandoff", undefined, locale)}>
                      <FolderGit2 size={12} className="icon-shrink" aria-hidden="true" /><span>{t(drawerBusy === "open" ? "bounty.drawer.opening" : isDesktop ? "bounty.drawer.openWorktree" : "bounty.drawer.coldHandoff")}</span>
                    </button>
                  )}
                </div>
                {isDesktop ? ((gateFixPrompt || desktopConvUrl) && (
                  <div className="bh-handoff-row bh-handoff-row-secondary">
                    <div className="bh-handoff-copy-col">
                      <span className="bh-handoff-label bh-handoff-label-muted">{t("bounty.drawer.fixFollowUpLabel")}</span>
                      {gateFixPrompt && <p className="bh-handoff-preview" title={gateFixPrompt}>{gateFixPrompt}</p>}
                      {desktopConvUrl && <code className="bh-handoff-cmd tp-mono" title={desktopConvUrl}>{desktopConvUrl}</code>}
                    </div>
                    {gateFixPrompt && (
                      <button type="button" data-action="copy-fix-prompt" className="tp-keycap bh-compact-btn" onClick={() => handleCopyText("fix-prompt", gateFixPrompt)} title={t("bounty.drawer.fixFollowUpLabel", undefined, locale)}>
                        {copiedKey === "fix-prompt" ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <ClipboardCopy size={12} className="icon-shrink" aria-hidden="true" />}
                        <span>{copiedKey === "fix-prompt" ? `✓ ${t("common.action.copied")}` : t("bounty.drawer.copyFixFollowUp")}</span>
                      </button>
                    )}
                  </div>
                )) : (
                  <>
                    {cliResumeCmd && (
                      <div className="bh-handoff-row bh-handoff-row-secondary">
                        <div className="bh-handoff-copy-col"><span className="bh-handoff-label bh-handoff-label-muted">{t("bounty.drawer.cliResumeLabel")}</span><code className="bh-handoff-cmd tp-mono" title={cliResumeCmd}>{cliResumeCmd}</code></div>
                        <button type="button" data-action="copy-cli-resume" className="tp-keycap bh-compact-btn" onClick={() => handleCopyText("cli-resume", cliResumeCmd)} title={`${t("bounty.drawer.cliResumeLabel", undefined, locale)}: ${cliResumeCmd}`}>
                          {copiedKey === "cli-resume" ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <Terminal size={12} className="icon-shrink" aria-hidden="true" />}
                          <span>{copiedKey === "cli-resume" ? `✓ ${t("common.action.copied")}` : t("bounty.drawer.copyCliResume")}</span>
                        </button>
                      </div>
                    )}
                    {handoffPrompt && (
                      <div className="bh-handoff-row bh-handoff-row-secondary">
                        <div className="bh-handoff-copy-col"><span className="bh-handoff-label bh-handoff-label-muted">{t("bounty.drawer.coldHandoffLabel")}</span><p className="bh-handoff-preview" title={handoffPrompt}>{handoffPrompt}</p></div>
                        <button type="button" data-action="copy-handoff-prompt" className="tp-keycap bh-compact-btn" onClick={() => handleCopyText("handoff-prompt", handoffPrompt)} title={t("bounty.drawer.coldHandoffLabel", undefined, locale)}>
                          {copiedKey === "handoff-prompt" ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <ClipboardCopy size={12} className="icon-shrink" aria-hidden="true" />}
                          <span>{copiedKey === "handoff-prompt" ? `✓ ${t("common.action.copied")}` : t("bounty.drawer.copyColdHandoff")}</span>
                        </button>
                      </div>
                    )}
                  </>
                )}
              </div>
            )}
          </div>
        )}

        <div className="tp-sheet-body" {...drawerTabs.getPanelProps(tab)}>
          {!activeId ? <p className="tp-popover-meta">{t("bounty.drawer.noBounties")}</p>
            : loading && !data ? <p className="tp-popover-meta tp-mono">{t("bounty.drawer.loadingInspect")}</p>
            : error ? <p className="bh-form-error" role="alert">{error}</p>
            : data ? (
              <>
                {tab === "overview" && (
                  <div className="bh-drawer-section-stack">
                    {failureFirst && gatePanel}
                    {activeBounty && (activeBounty.dependsOn?.length > 0 || activeBounty.blockedBy) && (
                      <div className="tp-inspector-block bh-dag-chain">
                        <span className="tp-inspector-label">{t("bounty.dag.upstream")}</span>
                        <div className="bh-linkage-strip">
                          {(activeBounty.dependsOn || []).map((depId) => (
                            <button key={depId} type="button" className="tp-keycap bh-linkage-pill tp-mono" onClick={() => onSelectBounty(depId, activeRepo || undefined)}>
                              {activeBounty.blockedBy === depId ? t("bounty.dag.blockedBy", { deps: depId }, locale) : depId}
                            </button>
                          ))}
                        </div>
                      </div>
                    )}
                    <div className="tp-inspector-block"><span className="tp-inspector-label">{t("bounty.drawer.objective")}</span><p className="bh-overview-objective">{data.objective || t("bounty.drawer.noObjective")}</p></div>
                    {data.hardInvariants && data.hardInvariants.length > 0 && (
                      <div className="tp-inspector-block"><span className="tp-inspector-label">{t("bounty.drawer.hardInvariants")}</span><ul className="bh-invariant-list">{data.hardInvariants.map((inv, idx) => <li key={idx}>{inv}</li>)}</ul></div>
                    )}
                    {!failureFirst && gatePanel}
                    <div className="bh-overview-paths">
                      <div className="tp-inspector-block"><span className="tp-inspector-label">{t("bounty.drawer.bountyFile")}</span><div className="tp-popover-code">{data.bountyFile || "N/A"}</div></div>
                      <div className="tp-inspector-block"><span className="tp-inspector-label">{t("bounty.drawer.worktreePath")}</span><div className="tp-popover-code">{worktreePath || t("bounty.drawer.worktreeCleaned")}</div></div>
                    </div>
                  </div>
                )}
                {tab === "diff" && <DiffViewerPanel bountyId={activeId} repoPath={activeRepo} diff={data.diff || ""} diffSummary={data.diffSummary} status={activeBounty?.status ?? data.status} linkage={linkage} activeAnchor={activeAnchor} visualArtifacts={data.visualArtifacts} visualProbeAvailable={data.visualProbeAvailable} visualProbeReason={data.visualProbeReason} mockState={mockState} onVisualArtifactsCaptured={handleVisualCaptured} onJumpToTranscript={handleJumpToTranscript} onJumpToOverview={handleJumpToOverview} onAddAnnotation={handleAddAnnotation} onDismissAnnotation={handleDismissAnnotation} onRequestTargetedFix={handleRequestTargetedFix} />}
                {tab === "logs" && <LogViewerPanel rawStdout={data.raw_stdout || ""} rawStderr={data.raw_stderr || ""} stackTrace={data.stack_trace || ""} logAttempts={data.logAttempts} status={activeBounty?.status ?? data.status} heartbeat={resolvedHeartbeat} maxStrikes={data.maxStrikes ?? activeBounty?.maxStrikes} selectedAttemptId={selectedAttemptId} onSelectAttemptId={setSelectedAttemptId} />}
                {tab === "transcript" && <TranscriptTimelinePanel transcriptEntries={data.transcriptEntries} legacyTranscript={data.transcript || ""} lastGateReport={report} heartbeat={resolvedHeartbeat} status={activeBounty?.status ?? data.status} linkage={linkage} onJumpToLogs={handleJumpToLogs} onJumpToOverview={handleJumpToOverview} onJumpToDiffFile={handleJumpToDiffFile} />}
              </>
            ) : null}
        </div>
      </aside>
      {activeId && (
        <PostmortemPreviewModal
          open={pmOpen}
          kind="bounty"
          targetId={activeId}
          repoPath={activeRepo}
          mockState={mockState}
          onClose={() => setPmOpen(false)}
        />
      )}
    </div>
  );
}
