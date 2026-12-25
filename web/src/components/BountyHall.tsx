import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Layers, Lock, ShieldCheck, X } from "lucide-react";
import type { BountyDraftIntent, BountyInspectIntent } from "../App";
import {
  archiveImpossibleBounty,
  fetchBounties,
  getCachedBounties,
  mergeBounty,
  openBountyInAntigravity,
  pauseBounty,
  purgeBounty,
  resumeBounty,
  revertBounty,
  verifyBounty,
} from "../api/bountyClient";
import { t, useLocale } from "../i18n/locale";
import type {
  BountyActionKind,
  BountyActionResponse,
  BountyListItem,
  BountyMetrics,
  BountyRepoOption,
  BountyStatus,
} from "../types/bounty";
import type { TpTheme } from "../types/lens";
import { formatMetricPercent, toBountyCardDisplayMeta, toBountyCardSummary } from "../utils/bountyProjection";
import { BountyCard, type FocusGalleryTier } from "./BountyCard";
import { FocusActionConfirmModal, type FocusConfirmActionKind } from "./FocusActionConfirmModal";
import { ImportBundleModal } from "./ImportBundleModal";
import { NewBountyModal } from "./NewBountyModal";
import { BountyLogDrawer } from "./drawers/BountyLogDrawer";
import { GatePolicyDrawer } from "./drawers/GatePolicyDrawer";
import { FeedbackBanner } from "./manage/FeedbackBanner";

export interface BountyHallProps {
  children?: React.ReactNode;
  theme: TpTheme;
  mockState: string | null;
  draftIntent?: BountyDraftIntent | null;
  onConsumeDraftIntent?: () => void;
  inspectIntent?: BountyInspectIntent | null;
  onConsumeInspectIntent?: () => void;
  onChangeTheme: (next: TpTheme) => void;
  onMetricsChange?: (metrics: BountyMetrics) => void;
  onJumpToSessions?: (target: { worktree: string; bountyId: string; sessionId?: string | null }) => void;
}

interface ToastItem {
  id: number;
  text: string;
  isError?: boolean;
}

interface PendingDiscardItem {
  key: string;
  bounty: BountyListItem;
  expiresAt: number;
  remainingSec: number;
}

interface ConfirmRequest {
  action: FocusConfirmActionKind;
  bounty: BountyListItem;
}

const DISCARD_UNDO_WINDOW_MS = 5000;

const DEFAULT_METRICS: BountyMetrics = {
  revertRate: 0,
  revertRatePct: "0.0%",
  decisionLatencySec: null,
  purgeRatio: 0,
  purgeRatioPct: "0.0%",
  entryLocked: false,
};

const DECISION_STATUSES: ReadonlySet<BountyStatus> = new Set([
  "READY_TO_MERGE",
  "GATE_BLOCKED",
  "AWAITING_TRIAGE",
  "PAUSED",
]);

const LIVE_STATUSES: ReadonlySet<BountyStatus> = new Set(["RUNNING", "PENDING"]);

function classifyGalleryTier(status: BountyStatus): FocusGalleryTier {
  if (DECISION_STATUSES.has(status)) return "decision";
  if (LIVE_STATUSES.has(status)) return "live";
  return "archive";
}

function bountyKey(id: string, repoPath?: string | null): string {
  const repo = (repoPath || "").trim();
  return repo ? `${repo}::${id}` : id;
}

export function BountyHall({
  children,
  mockState,
  draftIntent,
  onConsumeDraftIntent,
  inspectIntent,
  onConsumeInspectIntent,
  onMetricsChange,
  onJumpToSessions,
}: BountyHallProps) {
  const locale = useLocale();
  const tx = useCallback(
    (k: string, params?: Record<string, string | number>) => t(k, params, locale),
    [locale],
  );

  const repoScope = mockState ? undefined : "all";
  const initialCached = getCachedBounties(mockState, repoScope);

  const [bounties, setBounties] = useState<BountyListItem[]>(() => initialCached?.bounties ?? []);
  const [repos, setRepos] = useState<BountyRepoOption[]>(() => initialCached?.repos ?? []);
  const [defaultRepoPath, setDefaultRepoPath] = useState<string>(() => initialCached?.repoPath ?? "");
  const [metrics, setMetrics] = useState<BountyMetrics>(() => initialCached?.metrics ?? DEFAULT_METRICS);
  const [loading, setLoading] = useState<boolean>(() => !initialCached);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loadErrorDismissed, setLoadErrorDismissed] = useState<boolean>(false);
  const [busyIds, setBusyIds] = useState<Set<string>>(() => new Set());

  const [modalOpen, setModalOpen] = useState<boolean>(false);
  const [modalLaunchMode, setModalLaunchMode] = useState<"open_app" | "background">("background");
  const [bundleOpen, setBundleOpen] = useState<boolean>(false);
  const [policyOpen, setPolicyOpen] = useState<boolean>(false);
  const [confirmRequest, setConfirmRequest] = useState<ConfirmRequest | null>(null);
  const [confirmBusy, setConfirmBusy] = useState<boolean>(false);

  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [selectedRepo, setSelectedRepo] = useState<string | null>(null);
  const [drawerInitialTab, setDrawerInitialTab] = useState<"overview" | "diff" | "logs">("overview");
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [pendingDiscards, setPendingDiscards] = useState<PendingDiscardItem[]>([]);

  const mountedRef = useRef<boolean>(true);
  const hasLoadedRef = useRef<boolean>(Boolean(initialCached));
  const loadSeqRef = useRef<number>(0);
  const busyIdsRef = useRef<Set<string>>(new Set());
  const toastSeqRef = useRef<number>(0);
  const bountiesRef = useRef<BountyListItem[]>(bounties);
  const pendingDiscardIdsRef = useRef<Set<string>>(new Set());
  const pendingTimersRef = useRef<Map<string, number>>(new Map());

  bountiesRef.current = bounties;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      for (const timerId of pendingTimersRef.current.values()) {
        window.clearTimeout(timerId);
      }
      pendingTimersRef.current.clear();
      pendingDiscardIdsRef.current.clear();
    };
  }, []);

  useEffect(() => {
    if (pendingDiscards.length === 0) return;
    const interval = window.setInterval(() => {
      const now = Date.now();
      setPendingDiscards((prev) =>
        prev.map((item) => ({
          ...item,
          remainingSec: Math.max(1, Math.ceil((item.expiresAt - now) / 1000)),
        })),
      );
    }, 250);
    return () => window.clearInterval(interval);
  }, [pendingDiscards.length]);

  const pushToast = useCallback((text: string, isError = false) => {
    const id = ++toastSeqRef.current;
    setToasts((prev) => [...prev.slice(-3), { id, text, isError }]);
    window.setTimeout(() => {
      if (mountedRef.current) {
        setToasts((prev) => prev.filter((it) => it.id !== id));
      }
    }, 4500);
  }, []);

  const syncBusySet = useCallback(() => {
    if (mountedRef.current) {
      setBusyIds(new Set(busyIdsRef.current));
    }
  }, []);

  const loadBounties = useCallback(
    async (opts?: { manual?: boolean; showLoading?: boolean }) => {
      const seq = ++loadSeqRef.current;
      if ((!hasLoadedRef.current || opts?.showLoading) && bountiesRef.current.length === 0) {
        setLoading(true);
      }
      try {
        const res = await fetchBounties(mockState, undefined, repoScope);
        if (!mountedRef.current || seq !== loadSeqRef.current) return;
        hasLoadedRef.current = true;
        const visibleBounties = (res.bounties ?? []).filter(
          (item) => !pendingDiscardIdsRef.current.has(bountyKey(item.id, item.repoPath)),
        );
        setBounties(visibleBounties);
        if (res.repos) setRepos(res.repos);
        if (res.repoPath) setDefaultRepoPath(res.repoPath);
        const nextMetrics = res.metrics ?? DEFAULT_METRICS;
        setMetrics(nextMetrics);
        onMetricsChange?.(nextMetrics);
        setLoadError(null);
        setLoadErrorDismissed(false);
      } catch (err) {
        if (!mountedRef.current || seq !== loadSeqRef.current) return;
        const msg = err instanceof Error ? err.message : String(err);
        setLoadError(msg || tx("bounty.hall.loadFailed"));
        if (opts?.manual) {
          setLoadErrorDismissed(false);
          pushToast(msg, true);
        }
      } finally {
        if (mountedRef.current && seq === loadSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [mockState, repoScope, onMetricsChange, pushToast, tx],
  );

  useEffect(() => {
    void loadBounties();
  }, [loadBounties]);

  const hasActiveRuns = useMemo(
    () => bounties.some((b) => b.status === "RUNNING" || b.status === "PENDING"),
    [bounties],
  );

  useEffect(() => {
    if (mockState) return;
    const intervalMs = hasActiveRuns ? 2200 : 8000;
    const timer = window.setInterval(() => {
      void loadBounties();
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [mockState, hasActiveRuns, loadBounties]);

  useEffect(() => {
    if (!draftIntent) return;
    setModalLaunchMode("background");
    setModalOpen(true);
  }, [draftIntent]);

  useEffect(() => {
    if (!inspectIntent) return;
    setSelectedId(inspectIntent.bountyId);
    setSelectedRepo(inspectIntent.repoPath?.trim() || null);
    setDrawerInitialTab(inspectIntent.tab ?? "overview");
    setDrawerOpen(true);
    onConsumeInspectIntent?.();
  }, [inspectIntent, onConsumeInspectIntent]);

  const entryLocked = Boolean(metrics.entryLocked) || metrics.revertRate > 0.1;

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const inEditable =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);

      if (inEditable || modalOpen || bundleOpen || policyOpen || drawerOpen || confirmRequest !== null) return;

      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (!entryLocked) {
          setModalLaunchMode("open_app");
          setModalOpen(true);
        }
        return;
      }

      if (e.key === "n" && !e.metaKey && !e.ctrlKey && !e.altKey && !entryLocked) {
        e.preventDefault();
        setModalLaunchMode("background");
        setModalOpen(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [entryLocked, modalOpen, bundleOpen, policyOpen, drawerOpen, confirmRequest]);

  const reconcileMutationResponse = useCallback(
    async (res?: BountyActionResponse | void) => {
      if (res && typeof res === "object") {
        if (res.bounty) {
          const updated = res.bounty;
          const updatedRepo = (updated.repoPath || "").trim();
          setBounties((prev) => {
            if (updatedRepo) {
              const exactIdx = prev.findIndex((b) => b.id === updated.id && (b.repoPath || "").trim() === updatedRepo);
              if (exactIdx >= 0) {
                return prev.map((b, i) => (i === exactIdx ? { ...b, ...updated } : b));
              }
              return [updated, ...prev];
            }
            const idMatches = prev.filter((b) => b.id === updated.id);
            if (idMatches.length === 1) {
              return prev.map((b) => (b.id === updated.id ? { ...b, ...updated } : b));
            }
            return prev;
          });
        }
        if (res.metrics && (repoScope !== "all" || repos.length <= 1)) {
          setMetrics(res.metrics);
          onMetricsChange?.(res.metrics);
        }
      }
      await loadBounties({ manual: true });
    },
    [loadBounties, onMetricsChange, repoScope, repos.length],
  );

  const runCardMutation = useCallback(
    async (
      id: string,
      repoPath: string | null | undefined,
      fn: () => Promise<BountyActionResponse | void>,
      onSuccessNotice?: (res?: BountyActionResponse | void) => string | null,
    ): Promise<boolean> => {
      const key = bountyKey(id, repoPath);
      if (busyIdsRef.current.has(key)) return false;
      busyIdsRef.current.add(key);
      syncBusySet();
      try {
        const res = await fn();
        await reconcileMutationResponse(res);
        const notice = onSuccessNotice?.(res);
        if (notice) pushToast(notice);
        return true;
      } catch (err) {
        pushToast(err instanceof Error ? err.message : String(err), true);
        await loadBounties({ manual: true });
        return false;
      } finally {
        busyIdsRef.current.delete(key);
        syncBusySet();
      }
    },
    [reconcileMutationResponse, loadBounties, pushToast, syncBusySet],
  );

  const openConfirmAction = useCallback(
    (id: string, action: FocusConfirmActionKind, repoPath?: string | null) => {
      const key = bountyKey(id, repoPath);
      if (busyIdsRef.current.has(key)) return;
      const bounty =
        bountiesRef.current.find((item) => bountyKey(item.id, item.repoPath) === key) ??
        (!repoPath ? bountiesRef.current.find((item) => item.id === id) : undefined);
      if (!bounty) return;
      setConfirmRequest({ action, bounty });
    },
    [],
  );

  const handleConfirmSubmit = useCallback(async () => {
    if (!confirmRequest || confirmBusy) return;
    const { action, bounty } = confirmRequest;
    const repoPath = bounty.repoPath ?? null;
    setConfirmBusy(true);
    try {
      if (action === "merge") {
        await runCardMutation(
          bounty.id,
          repoPath,
          () => mergeBounty(bounty.id, undefined, repoPath),
          (res) => {
            const sha = (res?.mergeCommitSha || res?.bounty?.mergeCommitSha)?.slice(0, 7);
            return tx("bounty.notice.merged", { id: bounty.id, sha: sha ? ` (${sha})` : "" });
          },
        );
      } else if (action === "revert") {
        await runCardMutation(
          bounty.id,
          repoPath,
          () => revertBounty(bounty.id, undefined, repoPath),
          (res) => {
            const sha = (res?.revertCommitSha || res?.bounty?.mergeCommitSha)?.slice(0, 7);
            return tx("bounty.notice.reverted", { id: bounty.id, sha: sha ? ` (${sha})` : "" });
          },
        );
      } else if (action === "impossible") {
        await runCardMutation(
          bounty.id,
          repoPath,
          () => archiveImpossibleBounty(bounty.id, undefined, repoPath),
          () => tx("bounty.notice.archived", { id: bounty.id }),
        );
      }
    } finally {
      if (mountedRef.current) {
        setConfirmBusy(false);
        setConfirmRequest(null);
      }
    }
  }, [confirmRequest, confirmBusy, runCardMutation, tx]);

  const queueDiscard = useCallback(
    (id: string, repoPath?: string | null) => {
      const key = bountyKey(id, repoPath);
      if (pendingDiscardIdsRef.current.has(key) || busyIdsRef.current.has(key)) return;
      const bounty =
        bountiesRef.current.find((item) => bountyKey(item.id, item.repoPath) === key) ??
        (!repoPath ? bountiesRef.current.find((item) => item.id === id) : undefined);
      if (!bounty) return;
      const resolvedKey = bountyKey(bounty.id, bounty.repoPath);
      if (pendingDiscardIdsRef.current.has(resolvedKey) || busyIdsRef.current.has(resolvedKey)) return;

      pendingDiscardIdsRef.current.add(resolvedKey);
      setBounties((prev) => prev.filter((item) => bountyKey(item.id, item.repoPath) !== resolvedKey));
      if (
        selectedId === bounty.id &&
        (!selectedRepo || selectedRepo === (bounty.repoPath || "").trim())
      ) {
        setDrawerOpen(false);
      }

      const expiresAt = Date.now() + DISCARD_UNDO_WINDOW_MS;
      const timerId = window.setTimeout(() => {
        pendingTimersRef.current.delete(resolvedKey);
        if (!mountedRef.current) return;
        setPendingDiscards((prev) => prev.filter((item) => item.key !== resolvedKey));
        void runCardMutation(
          bounty.id,
          bounty.repoPath,
          () => purgeBounty(bounty.id, undefined, bounty.repoPath),
          () => tx("bounty.notice.purged", { id: bounty.id }),
        ).finally(() => {
          pendingDiscardIdsRef.current.delete(resolvedKey);
        });
      }, DISCARD_UNDO_WINDOW_MS);

      pendingTimersRef.current.set(resolvedKey, timerId);
      setPendingDiscards((prev) => [
        ...prev.filter((item) => item.key !== resolvedKey),
        { key: resolvedKey, bounty, expiresAt, remainingSec: Math.ceil(DISCARD_UNDO_WINDOW_MS / 1000) },
      ]);
    },
    [selectedId, selectedRepo, runCardMutation, tx],
  );

  const undoDiscard = useCallback((key: string) => {
    const timerId = pendingTimersRef.current.get(key);
    if (timerId !== undefined) {
      window.clearTimeout(timerId);
      pendingTimersRef.current.delete(key);
    }
    pendingDiscardIdsRef.current.delete(key);

    setPendingDiscards((prev) => {
      const target = prev.find((item) => item.key === key);
      if (target) {
        setBounties((curr) =>
          curr.some((item) => bountyKey(item.id, item.repoPath) === key)
            ? curr
            : [target.bounty, ...curr],
        );
      }
      return prev.filter((item) => item.key !== key);
    });
  }, []);

  const openInspect = useCallback(
    (id: string, tab: "overview" | "diff" | "logs" = "overview", repoPath?: string | null) => {
      setSelectedId(id);
      setSelectedRepo(repoPath?.trim() || null);
      setDrawerInitialTab(tab);
      setDrawerOpen(true);
    },
    [],
  );

  const handleCardAction = useCallback(
    (id: string, kind: BountyActionKind, repoPath?: string | null) => {
      if (kind === "inspect" || kind === "steer") {
        openInspect(id, "overview", repoPath);
        return;
      }
      if (kind === "merge") {
        openConfirmAction(id, "merge", repoPath);
      } else if (kind === "purge") {
        queueDiscard(id, repoPath);
      } else if (kind === "resume") {
        void runCardMutation(
          id,
          repoPath,
          () => resumeBounty(id, repoPath ? { repoPath } : undefined),
          () => tx("bounty.notice.resumed", { id }),
        );
      } else if (kind === "pause") {
        void runCardMutation(id, repoPath, () => pauseBounty(id, undefined, undefined, repoPath));
      } else if (kind === "revert") {
        openConfirmAction(id, "revert", repoPath);
      } else if (kind === "impossible") {
        openConfirmAction(id, "impossible", repoPath);
      }
    },
    [openInspect, openConfirmAction, queueDiscard, runCardMutation, tx],
  );

  const { decisionItems, liveItems, archiveItems } = useMemo(() => {
    const decision: BountyListItem[] = [];
    const live: BountyListItem[] = [];
    const archive: BountyListItem[] = [];
    for (const item of bounties) {
      const tier = classifyGalleryTier(item.status);
      if (tier === "decision") decision.push(item);
      else if (tier === "live") live.push(item);
      else archive.push(item);
    }
    return { decisionItems: decision, liveItems: live, archiveItems: archive };
  }, [bounties]);

  const isEmptyGallery = decisionItems.length === 0 && liveItems.length === 0 && archiveItems.length === 0;

  return (
    <section
      data-slot="bounty-hall"
      className="bh-shell"
      aria-label={tx("bounty.hall.aria")}
    >
      <div className="bh-stage">
        {children}
        <div className="bh-gallery">
          {entryLocked && (
            <div role="alert" className="bh-lock-banner">
              <span>
                <Lock size={12} className="icon-shrink" aria-hidden="true" />{" "}
                {tx("bounty.metric.lockedBanner", {
                  rate: formatMetricPercent(metrics.revertRate, metrics.revertRatePct),
                })}
              </span>
              <span>{tx("bounty.metric.lockedTip")}</span>
            </div>
          )}

          {loadError && !loadErrorDismissed && (
            <FeedbackBanner
              kind={isEmptyGallery ? "danger" : "warn"}
              text={tx("bounty.hall.loadFailed")}
              onDismiss={isEmptyGallery ? undefined : () => setLoadErrorDismissed(true)}
            >
              {loadError !== tx("bounty.hall.loadFailed") && (
                <span className="bh-load-error-detail">{loadError}</span>
              )}
              <div className="drawer-footer-actions">
                <button
                  type="button"
                  data-action="retry-load"
                  className="tp-keycap bh-compact-btn"
                  disabled={loading}
                  onClick={() => {
                    setLoadError(null);
                    void loadBounties({ manual: true, showLoading: true });
                  }}
                >
                  {tx("bounty.hall.retry")}
                </button>
              </div>
            </FeedbackBanner>
          )}

          {loading && isEmptyGallery && !loadError && !children && (
            <div className="bh-calm-loading" role="status" aria-live="polite" data-slot="bounty-loading">
              <span className="bh-pulse-dot" aria-hidden="true" />
              <span>{tx("bounty.hall.loading")}</span>
            </div>
          )}

          {!loading && !loadError && isEmptyGallery && !children && (
            <div className="bh-calm-empty">
              <h1 className="bh-calm-title">{tx("bounty.calm.title")}</h1>
              {tx("bounty.calm.copy") && (
                <p className="bh-calm-copy">{tx("bounty.calm.copy")}</p>
              )}
            </div>
          )}

          {decisionItems.length > 0 && (
            <div className="bh-attention-strip" data-slot="tasks-attention-summary">
              <span>{tx("attention.tasks.summary", { count: decisionItems.length })}</span>
              <div className="bh-attention-strip-items">
                {decisionItems.slice(0, 3).map((item) => {
                  const key = bountyKey(item.id, item.repoPath);
                  const meta = toBountyCardDisplayMeta(item);
                  const label = meta.repoName ? `${item.id} · ${meta.repoName}` : item.id;
                  return (
                    <button
                      key={`attn-${key}`}
                      type="button"
                      className="bh-keycap-quiet"
                      onClick={() => openInspect(item.id, "overview", item.repoPath)}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {decisionItems.length > 0 && (
            <section className="bh-tier" aria-label={tx("bounty.tier.decision")}>
              <header className="bh-tier-header">
                <span className="bh-tier-kicker">{tx("bounty.tier.decision")}</span>
                <span className="bh-tier-count">{decisionItems.length}</span>
              </header>
              <div className="bh-decision-list">
                {decisionItems.map((item) => {
                  const summary = toBountyCardSummary(item, locale);
                  const meta = toBountyCardDisplayMeta(item);
                  const key = bountyKey(item.id, item.repoPath);
                  return (
                    <BountyCard
                      key={key}
                      card={summary}
                      tier="decision"
                      repoName={repos.length > 1 ? meta.repoName : undefined}
                      heartbeat={item.heartbeat}
                      mergeCommitSha={item.mergeCommitSha}
                      busy={busyIds.has(key)}
                      locale={locale}
                      onInspect={(id) => openInspect(id, "overview", item.repoPath)}
                      onAction={(id, kind) => handleCardAction(id, kind, item.repoPath)}
                    />
                  );
                })}
              </div>
            </section>
          )}

          {liveItems.length > 0 && (
            <section className="bh-tier" aria-label={tx("bounty.tier.live")}>
              <header className="bh-tier-header">
                <span className="bh-tier-kicker">{tx("bounty.tier.live")}</span>
                <span className="bh-tier-count">{liveItems.length}</span>
              </header>
              <div className="bh-live-list">
                {liveItems.map((item) => {
                  const summary = toBountyCardSummary(item, locale);
                  const key = bountyKey(item.id, item.repoPath);
                  return (
                    <BountyCard
                      key={key}
                      card={summary}
                      tier="live"
                      heartbeat={item.heartbeat}
                      mergeCommitSha={item.mergeCommitSha}
                      busy={busyIds.has(key)}
                      locale={locale}
                      onInspect={(id) => openInspect(id, "overview", item.repoPath)}
                      onAction={(id, kind) => handleCardAction(id, kind, item.repoPath)}
                    />
                  );
                })}
              </div>
            </section>
          )}

          {archiveItems.length > 0 && (
            <section className="bh-tier" aria-label={tx("bounty.tier.archive")}>
              <header className="bh-tier-header">
                <span className="bh-tier-kicker">{tx("bounty.tier.archive")}</span>
                <span className="bh-tier-count">{archiveItems.length}</span>
              </header>
              <div className="bh-archive-list">
                {archiveItems.map((item) => {
                  const summary = toBountyCardSummary(item, locale);
                  const key = bountyKey(item.id, item.repoPath);
                  return (
                    <BountyCard
                      key={key}
                      card={summary}
                      tier="archive"
                      heartbeat={item.heartbeat}
                      mergeCommitSha={item.mergeCommitSha}
                      busy={busyIds.has(key)}
                      locale={locale}
                      onInspect={(id) => openInspect(id, "overview", item.repoPath)}
                      onAction={(id, kind) => handleCardAction(id, kind, item.repoPath)}
                    />
                  );
                })}
              </div>
            </section>
          )}
        </div>

      <footer className="bh-command-dock">
        <div className="bh-command-dock-inner">
          <button
            type="button"
            data-action="new-bounty"
            disabled={entryLocked}
            className="bh-command-trigger"
            onClick={() => {
              setModalLaunchMode("open_app");
              setModalOpen(true);
            }}
          >
            <span className="bh-command-prompt">{tx("bounty.dock.placeholder")}</span>
            <kbd className="bh-kbd">⌘K</kbd>
          </button>

          <div className="bh-dock-utilities">
            <button
              type="button"
              data-action="open-bundle"
              disabled={entryLocked}
              className="bh-keycap-quiet"
              onClick={() => setBundleOpen(true)}
            >
              <Layers size={13} className="icon-shrink" aria-hidden="true" />
              <span>{tx("bounty.dock.bundle")}</span>
            </button>
            <button
              type="button"
              data-action="open-policy"
              className="bh-keycap-quiet"
              onClick={() => setPolicyOpen(true)}
            >
              <ShieldCheck size={13} className="icon-shrink" aria-hidden="true" />
              <span>{tx("bounty.dock.policy")}</span>
            </button>
          </div>
        </div>
      </footer>
      </div>

      <NewBountyModal
        open={modalOpen}
        initialLaunchMode={modalLaunchMode}
        draftIntent={draftIntent}
        repos={repos}
        defaultRepoPath={defaultRepoPath}
        onClose={() => {
          setModalOpen(false);
          onConsumeDraftIntent?.();
        }}
        onCreated={(res) => {
          setModalOpen(false);
          onConsumeDraftIntent?.();
          void reconcileMutationResponse(res);
        }}
      />

      <ImportBundleModal
        open={bundleOpen}
        entryLocked={entryLocked}
        mockState={mockState}
        repos={repos}
        defaultRepoPath={defaultRepoPath}
        onClose={() => setBundleOpen(false)}
        onImported={(msg) => {
          setBundleOpen(false);
          pushToast(msg);
          void loadBounties({ manual: true });
        }}
      />

      <GatePolicyDrawer
        open={policyOpen}
        mockState={mockState}
        repo={defaultRepoPath || undefined}
        onClose={() => setPolicyOpen(false)}
      />

      <BountyLogDrawer
        open={drawerOpen}
        bounties={bounties}
        selectedId={selectedId}
        selectedRepo={selectedRepo}
        initialTab={drawerInitialTab}
        mockState={mockState}
        onSelectBounty={(id, repoPath) => {
          setSelectedId(id);
          setSelectedRepo(repoPath?.trim() || null);
        }}
        onJumpToSessions={onJumpToSessions}
        onOpenAntigravity={async (id, repoPath) => {
          const res = await openBountyInAntigravity(id, undefined, undefined, repoPath);
          await reconcileMutationResponse(res);
          return res;
        }}
        onVerifyBounty={async (id, repoPath) => {
          await runCardMutation(id, repoPath, () => verifyBounty(id, undefined, repoPath));
        }}
        onResumeBounty={async (id, repoPath) => {
          await runCardMutation(
            id,
            repoPath,
            () => resumeBounty(id, repoPath ? { repoPath } : undefined),
            () => tx("bounty.notice.resumed", { id }),
          );
        }}
        onPauseBounty={async (id, repoPath) => {
          await runCardMutation(id, repoPath, () => pauseBounty(id, undefined, undefined, repoPath));
        }}
        onMergeBounty={async (id, repoPath) => {
          openConfirmAction(id, "merge", repoPath);
        }}
        onPurgeBounty={async (id, repoPath) => {
          queueDiscard(id, repoPath);
        }}
        onRevertBounty={async (id, repoPath) => {
          openConfirmAction(id, "revert", repoPath);
        }}
        onArchiveImpossible={async (id, repoPath) => {
          openConfirmAction(id, "impossible", repoPath);
        }}
        onTargetedFixTriggered={() => {
          void loadBounties({ manual: true });
        }}
        onClose={() => setDrawerOpen(false)}
      />

      <FocusActionConfirmModal
        open={confirmRequest !== null}
        action={confirmRequest?.action ?? null}
        bounty={confirmRequest?.bounty ?? null}
        busy={confirmBusy}
        onCancel={() => {
          if (!confirmBusy) setConfirmRequest(null);
        }}
        onConfirm={() => {
          void handleConfirmSubmit();
        }}
      />

      {(toasts.length > 0 || pendingDiscards.length > 0) && (
        <div className="bh-toast-stack" role="status" aria-live="polite">
          {pendingDiscards.map((item) => (
            <div
              key={`undo-${item.key}`}
              className="bh-undo-snackbar"
              data-slot="discard-undo-snackbar"
              data-bounty-id={item.bounty.id}
            >
              <span className="bh-undo-text">
                {tx("bounty.undo.discarded", { sec: item.remainingSec })}
              </span>
              <button
                type="button"
                data-action="undo-discard"
                className="bh-undo-btn"
                onClick={() => undoDiscard(item.key)}
              >
                {tx("bounty.undo.action")}
              </button>
            </div>
          ))}
          {toasts.map((toast) => (
            <div key={toast.id} className={`bh-toast${toast.isError ? " is-error" : ""}`}>
              <span>{toast.text}</span>
              <button
                type="button"
                aria-label={tx("common.action.dismissNotice")}
                className="bh-toast-dismiss"
                onClick={() => setToasts((prev) => prev.filter((it) => it.id !== toast.id))}
              >
                <X size={13} aria-hidden="true" />
              </button>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
