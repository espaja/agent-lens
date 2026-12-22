import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Archive, Check, CheckCircle2, ChevronDown, ClipboardCopy, ExternalLink, FolderGit2, GitMerge, Pause, Play, RefreshCw, RotateCcw, Terminal, Trash2, X } from "lucide-react";
import { addReviewAnnotation, dismissReviewAnnotation, fetchBountyInspect, fetchBountyLinkage, getCachedBountyInspect, getCachedBountyLinkage, requestTargetedFix } from "../../api/bountyClient";
import { t, useLocale } from "../../i18n/locale";
import type { BountyActionResponse, BountyInspectResponse, BountyLinkageResponse, BountyListItem, ConcreteExecutionBackend } from "../../types/bounty";
import { ConfirmCallout } from "../manage/ConfirmCallout";
import { useClipboardCopy } from "../manage/useClipboardCopy";
import { DiffViewerPanel, type DiffAnchorTarget } from "./DiffViewerPanel";
import { GateReportPanel } from "./GateReportPanel";
import { LogViewerPanel } from "./LogViewerPanel";
import { TranscriptTimelinePanel } from "./TranscriptTimelinePanel";

type DrawerTab = "overview" | "diff" | "logs" | "transcript";
type BusyKey = "open" | "verify" | "resume" | "pause" | "impossible" | "merge" | "purge" | "revert";
type DrawerConfirmAction = "merge" | "revert" | "impossible" | "purge";

export interface BountyLogDrawerProps {
  open: boolean; bounties: BountyListItem[]; selectedId: string | null; initialTab?: DrawerTab; mockState: string | null;
  onSelectBounty: (id: string) => void;
  onJumpToSessions?: (target: { worktree: string; bountyId: string; sessionId?: string | null }) => void;
  onOpenAntigravity?: (id: string) => Promise<BountyActionResponse | void>;
  onVerifyBounty?: (id: string) => Promise<void>; onResumeBounty?: (id: string) => Promise<void>; onPauseBounty?: (id: string) => Promise<void>;
  onMergeBounty?: (id: string) => Promise<void>; onPurgeBounty?: (id: string) => Promise<void>; onRevertBounty?: (id: string) => Promise<void>;
  onTargetedFixTriggered?: () => void; onArchiveImpossible?: (id: string) => Promise<void>; onClose: () => void;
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
  open, bounties, selectedId, initialTab = "overview", mockState, onSelectBounty, onJumpToSessions,
  onOpenAntigravity, onVerifyBounty, onResumeBounty, onPauseBounty, onMergeBounty, onPurgeBounty, onRevertBounty,
  onTargetedFixTriggered, onArchiveImpossible, onClose,
}: BountyLogDrawerProps) {
  const locale = useLocale(), isZh = locale === "zh-CN";
  const [tab, setTab] = useState<DrawerTab>(initialTab);
  const [dataState, setDataState] = useState<{ id: string; payload: BountyInspectResponse } | null>(null);
  const [linkageState, setLinkageState] = useState<{ id: string; payload: BountyLinkageResponse } | null>(null);
  const [activeAnchor, setActiveAnchor] = useState<DiffAnchorTarget | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const [drawerBusy, setDrawerBusy] = useState<BusyKey | null>(null);
  const [pendingConfirm, setPendingConfirm] = useState<DrawerConfirmAction | null>(null);
  const [selectedAttemptId, setSelectedAttemptId] = useState<string | null>(null);
  const [handoffOverride, setHandoffOverride] = useState<LocalHandoffOverride | null>(null);
  const [handoffHighlighted, setHandoffHighlighted] = useState(false);
  const [takeoverOpen, setTakeoverOpen] = useState(false);

  const reqSeqRef = useRef(0);
  const prevActiveIdRef = useRef<string | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const { copiedKey, handleCopyText } = useClipboardCopy();

  const activeId = selectedId || bounties[0]?.id || null;
  const cachedData = open && activeId ? getCachedBountyInspect(activeId, mockState) : null;
  const cachedLinkage = open && activeId ? getCachedBountyLinkage(activeId, mockState) : null;
  const data = dataState && dataState.id === activeId ? dataState.payload : cachedData;
  const linkage = linkageState && linkageState.id === activeId ? linkageState.payload : cachedLinkage;
  const activeBounty = useMemo(() => (activeId ? bounties.find((b) => b.id === activeId) || null : null), [bounties, activeId]);
  const activeStatus = activeBounty?.status ?? data?.status ?? "";
  const activeUpdatedAt = activeBounty?.updatedAt ?? "";

  useEffect(() => {
    if (open) { openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null; return; }
    const op = openerRef.current; openerRef.current = null;
    if (op?.isConnected) op.focus({ preventScroll: true });
  }, [open]);

  useEffect(() => { if (open) setTab(initialTab); }, [open, initialTab]);
  useEffect(() => { setPendingConfirm(null); }, [open, activeId, tab]);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented) {
        e.preventDefault();
        if (pendingConfirm) {
          if (!drawerBusy) setPendingConfirm(null);
          return;
        }
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose, pendingConfirm, drawerBusy]);

  useEffect(() => {
    if (!open || !activeId) {
      prevActiveIdRef.current = null; setDataState(null); setLinkageState(null); setError(null); setLoading(false);
      setSelectedAttemptId(null); setHandoffHighlighted(false); setTakeoverOpen(false);
      return;
    }
    const idChanged = prevActiveIdRef.current !== activeId;
    prevActiveIdRef.current = activeId;
    const warmInspect = getCachedBountyInspect(activeId, mockState), warmLinkage = getCachedBountyLinkage(activeId, mockState);
    if (idChanged) {
      setTab(initialTab); setDataState(warmInspect ? { id: activeId, payload: warmInspect } : null);
      setLinkageState(warmLinkage ? { id: activeId, payload: warmLinkage } : null);
      setActiveAnchor(null); setSelectedAttemptId(null); setHandoffHighlighted(false); setTakeoverOpen(false);
    }
    let cancelled = false;
    const seq = ++reqSeqRef.current;
    setLoading(!warmInspect); setError(null);

    fetchBountyInspect(activeId, mockState)
      .then((res) => { if (seq === reqSeqRef.current && !cancelled) { setDataState({ id: activeId, payload: res }); setError(null); } })
      .catch((err: unknown) => { if (seq !== reqSeqRef.current || cancelled) return; if (!warmInspect) setError(err instanceof Error ? err.message : "Failed to load telemetry."); })
      .finally(() => { if (seq === reqSeqRef.current && !cancelled) setLoading(false); });

    void fetchBountyLinkage(activeId, mockState)
      .then((lk) => { if (!cancelled) setLinkageState({ id: activeId, payload: lk }); })
      .catch((lkErr: unknown) => { if (typeof document !== "undefined") document.documentElement.dataset.linkageLoadFallback = lkErr instanceof Error ? lkErr.message : "linkage_unavailable"; });
    return () => { cancelled = true; };
  }, [open, activeId, activeStatus, activeUpdatedAt, initialTab, mockState, reloadTick]);

  useEffect(() => {
    if (!open || !activeId || activeStatus !== "RUNNING" || mockState) return;
    let cancelled = false;
    const id = window.setInterval(() => {
      const seq = ++reqSeqRef.current;
      fetchBountyInspect(activeId, mockState)
        .then((res) => { if (seq === reqSeqRef.current && !cancelled) { setDataState({ id: activeId, payload: res }); setError(null); } })
        .catch((err: unknown) => { if (seq === reqSeqRef.current && !cancelled && typeof document !== "undefined") document.documentElement.dataset.drawerPollError = err instanceof Error ? err.message : "poll_failed"; });
    }, 1500);
    return () => { cancelled = true; window.clearInterval(id); };
  }, [open, activeId, activeStatus, mockState]);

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
    if (!activeId) return;
    setDataState((prev) => {
      const base = prev && prev.id === activeId ? prev.payload : getCachedBountyInspect(activeId, mockState);
      return base ? { id: activeId, payload: { ...base, visualArtifacts: next } } : prev;
    });
  }, [activeId, mockState]);

  const handleAddAnnotation = useCallback(async (payload: { filePath: string; lineNumber: number; side: "old" | "new"; comment: string; hunkHeader?: string; codeAnchor?: string }) => {
    if (!activeId) return;
    await addReviewAnnotation(activeId, payload);
    setLinkageState({ id: activeId, payload: await fetchBountyLinkage(activeId, mockState) });
  }, [activeId, mockState]);

  const handleDismissAnnotation = useCallback(async (annId: string) => {
    if (!activeId) return;
    await dismissReviewAnnotation(activeId, annId);
    setLinkageState({ id: activeId, payload: await fetchBountyLinkage(activeId, mockState) });
  }, [activeId, mockState]);

  const handleRequestTargetedFix = useCallback(async () => {
    if (!activeId) return;
    await requestTargetedFix(activeId); onTargetedFixTriggered?.(); setReloadTick((n) => n + 1);
  }, [activeId, onTargetedFixTriggered]);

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
  const isReady = activeBounty?.status === "READY_TO_MERGE", isMerged = activeBounty?.status === "MERGED";
  const isImpArchived = Boolean(activeBounty?.impossibleArchived), canVerify = Boolean(activeBounty && VERIFIABLE.has(activeBounty.status));

  const showMerge = Boolean(isReady && onMergeBounty), showResume = Boolean((isBlocked || isPaused) && onResumeBounty);
  const showPause = Boolean(activeStatus === "RUNNING" && onPauseBounty), showVerify = Boolean(!isClosed && onVerifyBounty);
  const showPurge = Boolean(activeBounty && !isClosed && onPurgeBounty), showRevert = Boolean(isMerged && onRevertBounty), showImp = Boolean(isBlocked && onArchiveImpossible);
  const showWtBar = Boolean(activeId && activeBounty && ((!isClosed && (onOpenAntigravity || onVerifyBounty || onResumeBounty || onPauseBounty || onMergeBounty || onPurgeBounty || onArchiveImpossible)) || showRevert));

  const ov = handoffOverride && handoffOverride.bountyId === activeId ? handoffOverride : null;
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

  const runAction = async (key: BusyKey, fn?: (id: string) => Promise<void>) => {
    if (!activeId || !fn || drawerBusy) return;
    setDrawerBusy(key);
    try { await fn(activeId); setReloadTick((n) => n + 1); } finally { setDrawerBusy(null); }
  };

  const confirmDrawerAction = async (action: DrawerConfirmAction) => {
    const handler =
      action === "merge" ? onMergeBounty
      : action === "revert" ? onRevertBounty
      : action === "impossible" ? onArchiveImpossible
      : onPurgeBounty;
    await runAction(action, handler);
    setPendingConfirm(null);
  };

  const handleOpenEditor = async () => {
    if (!activeId || !onOpenAntigravity || drawerBusy) return;
    setDrawerBusy("open");
    try {
      const res = await onOpenAntigravity(activeId);
      if (res) setHandoffOverride({ bountyId: activeId, executionBackend: res.executionBackend, handoffPath: res.handoffPath, handoffPrompt: res.handoffPrompt, gateFixPrompt: res.gateFixPrompt, cliResumeCommand: res.cliResumeCommand, sessionId: res.sessionId });
      setHandoffHighlighted(true); setTakeoverOpen(true); setReloadTick((n) => n + 1);
    } finally { setDrawerBusy(null); }
  };

  const resolvedHeartbeat = data?.heartbeat ?? activeBounty?.heartbeat ?? null;
  const gatePanel = tab === "overview" && data ? (
    <GateReportPanel report={report} gateStages={data.gateStages} heartbeat={resolvedHeartbeat} status={activeBounty?.status ?? data.status} stopReason={data.stopReason} maxStrikes={data.maxStrikes ?? activeBounty?.maxStrikes} attemptKind={latestAttemptMeta.attemptKind} verifyIndex={latestAttemptMeta.verifyIndex} rebaseIndex={latestAttemptMeta.rebaseIndex} gateRefs={allGateRefs} onJumpToDiffFile={handleJumpToDiffFile} />
  ) : null;
  const headerSub = bounties.length === 0 ? (activeId || t("bounty.drawer.noSelection")) : activeBounty ? `${t(`bounty.mode.${activeBounty.mode}`)} · ${t(`bounty.status.${activeBounty.status}`)}` : "";

  return (
    <div className="tp-sheet-backdrop bh-drawer-backdrop" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <aside data-slot="bounty-drawer" data-open="true" className="tp-sheet bh-drawer" aria-label={t("bounty.drawer.aria")}>
        <div className="tp-sheet-head">
          <div className="tp-sheet-head-copy">
            <h2 className="tp-sheet-title">{t("bounty.drawer.title")}</h2>
            {headerSub && <span className="tp-sheet-sub tp-mono">{headerSub}</span>}
          </div>
          <div className="tp-sheet-actions">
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
            <select className="bh-select bh-drawer-bounty-select tp-mono" aria-label={t("bounty.drawer.selectBounty")} value={activeId || ""} onChange={(e) => onSelectBounty(e.target.value)}>
              {bounties.map((b) => <option key={b.id} value={b.id}>{b.id} ({t(`bounty.status.${b.status}`)})</option>)}
            </select>
          )}
          <div className="tp-well bh-drawer-tabs" role="tablist" aria-label={t("bounty.drawer.tabsAria")}>
            {([["overview", "bounty.drawer.tabOverview"], ["diff", "bounty.drawer.tabDiff"], ["logs", "bounty.drawer.tabLogs"], ["transcript", "bounty.drawer.tabTranscript"]] as const).map(([k, lk]) => (
              <button key={k} type="button" role="tab" data-drawer-tab={k} aria-selected={tab === k} className={`bh-tab-btn${tab === k ? " is-active" : ""}`} onClick={() => setTab(k)}>{t(lk)}</button>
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
                    {showMerge && <button type="button" data-action="drawer-merge" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null || activeBounty?.mode === "explore"} onClick={() => setPendingConfirm("merge")} title={activeBounty?.mode === "explore" ? t("bounty.action.mergeDisabledExplore", undefined, locale) : (isZh ? "将已验证的工作树合并到目标分支" : "Merge verified worktree into base branch")}><GitMerge size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "merge" ? "..." : t("bounty.action.merge")}</span></button>}
                    {showResume && <button type="button" data-action="resume" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null || (loading && !data) || isImpArchived || (!mockState && !hasWorktree)} onClick={() => void runAction("resume", onResumeBounty)} title={isImpArchived ? (isZh ? "已归档至 IMPOSSIBLE.md" : "Already archived to IMPOSSIBLE.md") : hasWorktree || mockState ? (isZh ? "携带失败诊断在当前工作树恢复执行" : "Resume execution in this worktree with failure diagnostics") : t("bounty.drawer.worktreeMissing", undefined, locale)}><Play size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "resume" ? t("bounty.drawer.resuming") : t("bounty.action.resume")}</span></button>}
                    {showPause && <button type="button" data-action="pause-bounty" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null} onClick={() => void runAction("pause", onPauseBounty)}><Pause size={13} className="icon-shrink" aria-hidden="true" /><span>{t("bounty.action.pause")}</span></button>}
                    {showRevert && <button type="button" data-action="drawer-revert" className="tp-keycap bh-keycap-primary bh-drawer-jump-btn" disabled={drawerBusy !== null} onClick={() => setPendingConfirm("revert")} title={activeBounty?.mergeCommitSha ? (isZh ? `回滚提交 ${activeBounty.mergeCommitSha.slice(0, 8)}` : `Revert commit ${activeBounty.mergeCommitSha.slice(0, 8)}`) : (isZh ? "回滚已合并的提交" : "Revert merged commit")}><RotateCcw size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "revert" ? "..." : t("bounty.action.revert")}</span></button>}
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
                    {showImp && <button type="button" data-action="impossible" className="tp-keycap bh-keycap-quiet bh-drawer-jump-btn" disabled={drawerBusy !== null || (loading && !data) || isImpArchived} onClick={() => setPendingConfirm("impossible")} title={isImpArchived ? (isZh ? "已归档至 IMPOSSIBLE.md" : "Already archived to IMPOSSIBLE.md") : (isZh ? "将失败记录归档至 IMPOSSIBLE.md 并清理工作树" : "Archive failure record to IMPOSSIBLE.md and clean up worktree")}><Archive size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "impossible" ? t("bounty.drawer.archiving") : isImpArchived ? t("bounty.drawer.archived") : t("bounty.action.impossible")}</span></button>}
                    {showPurge && <button type="button" data-action="drawer-purge" className="tp-keycap bh-keycap-quiet bh-drawer-jump-btn" disabled={drawerBusy !== null} onClick={() => setPendingConfirm("purge")} title={isZh ? "废弃此任务并清理隔离工作树" : "Discard worktree and remove this task"}><Trash2 size={13} className="icon-shrink" aria-hidden="true" /><span>{drawerBusy === "purge" ? "..." : t("bounty.action.purge")}</span></button>}
                  </div>
                )}
              </div>
            </div>

            {pendingConfirm && activeId && (
              <div className="bh-drawer-confirm-wrap">
                {pendingConfirm === "purge" && (
                  <ConfirmCallout
                    key={`${activeId}:drawer-purge`}
                    tone="danger"
                    title={t("bounty.confirm.purgeTitle", undefined, locale)}
                    description={t("bounty.confirm.purgeDesc", { id: activeId }, locale)}
                    confirmLabel={t("bounty.confirm.purgeBtn", undefined, locale)}
                    busyLabel={t("bounty.confirm.purgeBusy", undefined, locale)}
                    cancelLabel={t("common.action.cancel", undefined, locale)}
                    busy={drawerBusy === "purge"}
                    onConfirm={() => void confirmDrawerAction("purge")}
                    onCancel={() => setPendingConfirm(null)}
                  />
                )}
                {pendingConfirm === "impossible" && (
                  <ConfirmCallout
                    key={`${activeId}:drawer-impossible`}
                    tone="danger"
                    title={t("bounty.confirm.impossibleTitle", { id: activeId }, locale)}
                    description={t("bounty.confirm.impossibleDesc", undefined, locale)}
                    confirmLabel={t("bounty.confirm.impossibleBtn", undefined, locale)}
                    busyLabel={t("bounty.confirm.impossibleBusy", undefined, locale)}
                    cancelLabel={t("common.action.cancel", undefined, locale)}
                    busy={drawerBusy === "impossible"}
                    onConfirm={() => void confirmDrawerAction("impossible")}
                    onCancel={() => setPendingConfirm(null)}
                  />
                )}
                {pendingConfirm === "merge" && (
                  <ConfirmCallout
                    key={`${activeId}:drawer-merge`}
                    tone="warn"
                    title={t("bounty.confirm.mergeTitle", { id: activeId }, locale)}
                    description={t("bounty.confirm.mergeDesc", undefined, locale)}
                    confirmLabel={t("bounty.confirm.mergeBtn", undefined, locale)}
                    busyLabel={t("bounty.confirm.mergeBusy", undefined, locale)}
                    cancelLabel={t("common.action.cancel", undefined, locale)}
                    busy={drawerBusy === "merge"}
                    onConfirm={() => void confirmDrawerAction("merge")}
                    onCancel={() => setPendingConfirm(null)}
                  />
                )}
                {pendingConfirm === "revert" && (
                  <ConfirmCallout
                    key={`${activeId}:drawer-revert`}
                    tone="warn"
                    title={t("bounty.confirm.revertTitle", { id: activeId }, locale)}
                    description={
                      activeBounty?.mergeCommitSha
                        ? t("bounty.confirm.revertDescSha", { sha: activeBounty.mergeCommitSha.slice(0, 7) }, locale)
                        : t("bounty.confirm.revertDesc", undefined, locale)
                    }
                    confirmLabel={t("bounty.confirm.revertBtn", undefined, locale)}
                    busyLabel={t("bounty.confirm.revertBusy", undefined, locale)}
                    cancelLabel={t("common.action.cancel", undefined, locale)}
                    busy={drawerBusy === "revert"}
                    onConfirm={() => void confirmDrawerAction("revert")}
                    onCancel={() => setPendingConfirm(null)}
                  />
                )}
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

        <div className="tp-sheet-body">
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
                            <button key={depId} type="button" className="tp-keycap bh-linkage-pill tp-mono" onClick={() => onSelectBounty(depId)}>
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
                {tab === "diff" && <DiffViewerPanel bountyId={activeId} diff={data.diff || ""} diffSummary={data.diffSummary} status={activeBounty?.status ?? data.status} linkage={linkage} activeAnchor={activeAnchor} visualArtifacts={data.visualArtifacts} visualProbeAvailable={data.visualProbeAvailable} visualProbeReason={data.visualProbeReason} mockState={mockState} onVisualArtifactsCaptured={handleVisualCaptured} onJumpToTranscript={handleJumpToTranscript} onJumpToOverview={handleJumpToOverview} onAddAnnotation={handleAddAnnotation} onDismissAnnotation={handleDismissAnnotation} onRequestTargetedFix={handleRequestTargetedFix} />}
                {tab === "logs" && <LogViewerPanel rawStdout={data.raw_stdout || ""} rawStderr={data.raw_stderr || ""} stackTrace={data.stack_trace || ""} logAttempts={data.logAttempts} status={activeBounty?.status ?? data.status} heartbeat={resolvedHeartbeat} maxStrikes={data.maxStrikes ?? activeBounty?.maxStrikes} selectedAttemptId={selectedAttemptId} onSelectAttemptId={setSelectedAttemptId} />}
                {tab === "transcript" && <TranscriptTimelinePanel transcriptEntries={data.transcriptEntries} legacyTranscript={data.transcript || ""} lastGateReport={report} heartbeat={resolvedHeartbeat} status={activeBounty?.status ?? data.status} linkage={linkage} onJumpToLogs={handleJumpToLogs} onJumpToOverview={handleJumpToOverview} onJumpToDiffFile={handleJumpToDiffFile} />}
              </>
            ) : null}
        </div>
      </aside>
    </div>
  );
}
