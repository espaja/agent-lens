import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Layers, Lock, MoreHorizontal, ShieldCheck, X } from "lucide-react";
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
import { formatMetricPercent, getModeLabel, getStatusLabel, toBountyCardDisplayMeta, toBountyCardSummary } from "../utils/bountyProjection";
import { BountyCard, type FocusGalleryTier } from "./BountyCard";
import { ImportBundleModal } from "./ImportBundleModal";
import { NewBountyModal } from "./NewBountyModal";
import { BountyLogDrawer } from "./drawers/BountyLogDrawer";
import { GatePolicyDrawer } from "./drawers/GatePolicyDrawer";
import { ConfirmCallout } from "./manage/ConfirmCallout";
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
const CLOSED_STATUSES: ReadonlySet<BountyStatus> = new Set(["MERGED", "PURGED", "REVERTED"]);

type ConfirmableCardAction = "merge" | "purge" | "revert";

interface PendingCardConfirm {
  key: string;
  id: string;
  repoPath: string | null;
  kind: ConfirmableCardAction;
  status: BountyStatus;
  mode: BountyListItem["mode"];
  mergeCommitSha: string | null;
}

function isConfirmEligible(item: BountyListItem, kind: ConfirmableCardAction): boolean {
  if (kind === "merge") return item.status === "READY_TO_MERGE" && item.mode !== "explore";
  if (kind === "revert") return item.status === "MERGED";
  return !CLOSED_STATUSES.has(item.status);
}

function matchesConfirmSnapshot(item: BountyListItem, snap: PendingCardConfirm): boolean {
  return (
    isConfirmEligible(item, snap.kind) &&
    item.status === snap.status &&
    item.mode === snap.mode &&
    (item.mergeCommitSha ?? null) === snap.mergeCommitSha
  );
}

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
  const [busyIds, setBusyIds] = useState<Set<string>>(() => new Set());
  const [loading, setLoading] = useState<boolean>(() => !initialCached);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loadErrorDismissed, setLoadErrorDismissed] = useState<boolean>(false);
  const [pendingConfirm, setPendingConfirm] = useState<PendingCardConfirm | null>(null);

  const [modalOpen, setModalOpen] = useState<boolean>(false);
  const [modalLaunchMode, setModalLaunchMode] = useState<"open_app" | "background">("background");
  const [bundleOpen, setBundleOpen] = useState<boolean>(false);
  const [policyOpen, setPolicyOpen] = useState<boolean>(false);
  const [dockMenuOpen, setDockMenuOpen] = useState<boolean>(false);

  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [selectedRepo, setSelectedRepo] = useState<string | null>(null);
  const [drawerInitialTab, setDrawerInitialTab] = useState<"overview" | "diff" | "logs">("overview");
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const mountedRef = useRef<boolean>(true);
  const loadSeqRef = useRef<number>(0);
  const busyIdsRef = useRef<Set<string>>(new Set());
  const toastSeqRef = useRef<number>(0);
  const dockOverflowRef = useRef<HTMLDivElement | null>(null);
  const dockOverflowBtnRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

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
    async (opts?: { manual?: boolean }) => {
      const seq = ++loadSeqRef.current;
      if (opts?.manual && bounties.length === 0) {
        setLoading(true);
      }
      try {
        const res = await fetchBounties(mockState, undefined, repoScope);
        if (!mountedRef.current || seq !== loadSeqRef.current) return;
        setBounties(res.bounties ?? []);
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
        setLoadError(msg);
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
    [mockState, repoScope, onMetricsChange, pushToast, bounties.length],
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

  useEffect(() => {
    if (!pendingConfirm) return;
    const match = bounties.find((b) => bountyKey(b.id, b.repoPath) === pendingConfirm.key);
    if (!match || !matchesConfirmSnapshot(match, pendingConfirm)) {
      setPendingConfirm(null);
    }
  }, [bounties, pendingConfirm]);

  useEffect(() => {
    if (!pendingConfirm || drawerOpen || modalOpen || bundleOpen || policyOpen) return;
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busyIdsRef.current.has(pendingConfirm.key)) {
        e.preventDefault();
        setPendingConfirm(null);
      }
    };
    window.addEventListener("keydown", onEsc);
    return () => window.removeEventListener("keydown", onEsc);
  }, [pendingConfirm, drawerOpen, modalOpen, bundleOpen, policyOpen]);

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

      if (inEditable || modalOpen || bundleOpen || policyOpen || drawerOpen) return;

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
  }, [entryLocked, modalOpen, bundleOpen, policyOpen, drawerOpen]);

  useEffect(() => {
    if (!dockMenuOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setDockMenuOpen(false);
        dockOverflowBtnRef.current?.focus();
      }
    };
    const handleOutsideClick = (e: MouseEvent) => {
      const target = e.target as Node | null;
      if (target && dockOverflowRef.current?.contains(target)) return;
      setDockMenuOpen(false);
      dockOverflowBtnRef.current?.focus();
    };
    document.addEventListener("keydown", handleKeyDown);
    document.addEventListener("click", handleOutsideClick);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      document.removeEventListener("click", handleOutsideClick);
    };
  }, [dockMenuOpen]);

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
    ) => {
      const key = bountyKey(id, repoPath);
      if (busyIdsRef.current.has(key)) return;
      busyIdsRef.current.add(key);
      syncBusySet();
      try {
        const res = await fn();
        await reconcileMutationResponse(res);
        const notice = onSuccessNotice?.(res);
        if (notice) pushToast(notice);
      } catch (err) {
        pushToast(err instanceof Error ? err.message : String(err), true);
        await loadBounties({ manual: true });
      } finally {
        busyIdsRef.current.delete(key);
        syncBusySet();
      }
    },
    [reconcileMutationResponse, loadBounties, pushToast, syncBusySet],
  );

  const openInspect = useCallback(
    (id: string, tab: "overview" | "diff" | "logs" = "overview", repoPath?: string | null) => {
      setPendingConfirm(null);
      setSelectedId(id);
      setSelectedRepo(repoPath?.trim() || null);
      setDrawerInitialTab(tab);
      setDrawerOpen(true);
    },
    [],
  );

  const executeConfirmedCardAction = useCallback(
    async (target: PendingCardConfirm) => {
      const { id, repoPath, kind } = target;
      const current = bounties.find((b) => bountyKey(b.id, b.repoPath) === target.key);
      if (!current || !matchesConfirmSnapshot(current, target)) {
        setPendingConfirm(null);
        return;
      }
      if (kind === "merge") {
        await runCardMutation(
          id,
          repoPath,
          () => mergeBounty(id, undefined, repoPath),
          (res) => {
            const sha = res?.bounty?.mergeCommitSha?.slice(0, 7);
            return tx("bounty.notice.merged", { id, sha: sha ? ` (${sha})` : "" });
          },
        );
      } else if (kind === "purge") {
        await runCardMutation(
          id,
          repoPath,
          () => purgeBounty(id, undefined, repoPath),
          () => tx("bounty.notice.purged", { id }),
        );
      } else if (kind === "revert") {
        await runCardMutation(
          id,
          repoPath,
          () => revertBounty(id, undefined, repoPath),
          (res) => {
            const sha = res?.bounty?.mergeCommitSha?.slice(0, 7);
            return tx("bounty.notice.reverted", { id, sha: sha ? ` (${sha})` : "" });
          },
        );
      }
      setPendingConfirm((prev) => (prev?.key === target.key ? null : prev));
    },
    [bounties, runCardMutation, tx],
  );

  const handleCardAction = useCallback(
    (id: string, kind: BountyActionKind, repoPath?: string | null) => {
      if (kind === "inspect" || kind === "steer") {
        openInspect(id, "overview", repoPath);
        return;
      }
      if (kind === "merge" || kind === "purge" || kind === "revert") {
        const key = bountyKey(id, repoPath);
        const item = bounties.find((b) => bountyKey(b.id, b.repoPath) === key);
        if (!item || !isConfirmEligible(item, kind)) return;
        setPendingConfirm({
          key,
          id,
          repoPath: repoPath?.trim() || null,
          kind,
          status: item.status,
          mode: item.mode,
          mergeCommitSha: item.mergeCommitSha ?? null,
        });
        return;
      }
      if (kind === "resume") {
        void runCardMutation(
          id,
          repoPath,
          () => resumeBounty(id, repoPath ? { repoPath } : undefined),
          () => tx("bounty.notice.resumed", { id }),
        );
      } else if (kind === "pause") {
        void runCardMutation(id, repoPath, () => pauseBounty(id, undefined, undefined, repoPath));
      }
    },
    [openInspect, runCardMutation, tx],
  );

  const renderCardConfirm = (item: BountyListItem, key: string) => {
    if (!pendingConfirm || pendingConfirm.key !== key) return undefined;
    const kind = pendingConfirm.kind;
    const summary = toBountyCardSummary(item, locale);
    const meta = toBountyCardDisplayMeta(item);
    const summaryLine = tx("bounty.confirm.summary", {
      title: summary.headline,
      repo: meta.repoName || item.repoPath || "-",
      mode: getModeLabel(item.mode, locale),
      status: getStatusLabel(item.status, locale),
    });
    const shaShort = item.mergeCommitSha ? item.mergeCommitSha.slice(0, 7) : "";
    const impact =
      kind === "purge"
        ? tx("bounty.confirm.purgeDesc", { id: item.id })
        : kind === "merge"
          ? tx("bounty.confirm.mergeDesc", { id: item.id })
          : shaShort
            ? tx("bounty.confirm.revertDescSha", { sha: shaShort })
            : tx("bounty.confirm.revertDesc");
    const title =
      kind === "purge"
        ? tx("bounty.confirm.purgeTitle")
        : kind === "merge"
          ? tx("bounty.confirm.mergeTitle", { id: item.id })
          : tx("bounty.confirm.revertTitle", { id: item.id });
    const confirmLabel =
      kind === "purge"
        ? tx("bounty.confirm.purgeBtn")
        : kind === "merge"
          ? tx("bounty.confirm.mergeBtn")
          : tx("bounty.confirm.revertBtn");
    const busyLabel =
      kind === "purge"
        ? tx("bounty.confirm.purgeBusy")
        : kind === "merge"
          ? tx("bounty.confirm.mergeBusy")
          : tx("bounty.confirm.revertBusy");
    return (
      <ConfirmCallout
        key={`${key}:${kind}`}
        tone={kind === "purge" ? "danger" : "warn"}
        title={title}
        description={`${summaryLine} — ${impact}`}
        confirmLabel={confirmLabel}
        busyLabel={busyLabel}
        cancelLabel={tx("common.action.cancel")}
        busy={busyIds.has(key)}
        onConfirm={() => void executeConfirmedCardAction(pendingConfirm)}
        onCancel={() => setPendingConfirm(null)}
      />
    );
  };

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

          {loading && isEmptyGallery && !children && (
            <div className="bh-state-loading" role="status" aria-live="polite">
              {tx("bounty.hall.loading")}
            </div>
          )}

          {loadError && !loadErrorDismissed && (
            <FeedbackBanner
              kind={isEmptyGallery ? "danger" : "warn"}
              text={tx("bounty.hall.loadFailed")}
              onDismiss={isEmptyGallery ? undefined : () => setLoadErrorDismissed(true)}
            >
              <span className="bh-load-error-detail">{loadError}</span>
              <div className="drawer-footer-actions">
                <button
                  type="button"
                  data-action="retry-load"
                  className="tp-keycap bh-compact-btn"
                  onClick={() => void loadBounties({ manual: true })}
                >
                  {tx("bounty.hall.retry")}
                </button>
              </div>
            </FeedbackBanner>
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
                      confirmSlot={renderCardConfirm(item, key)}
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
                      confirmSlot={renderCardConfirm(item, key)}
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
                      confirmSlot={renderCardConfirm(item, key)}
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
              setDockMenuOpen(false);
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

          <div ref={dockOverflowRef} className="bh-dock-overflow">
            {dockMenuOpen && (
              <div
                id="bh-dock-overflow-menu"
                role="menu"
                aria-label={tx("bounty.dock.more")}
                className="bh-dock-overflow-menu"
              >
                <button
                  type="button"
                  role="menuitem"
                  data-action="open-bundle-mobile"
                  disabled={entryLocked}
                  className="bh-keycap-quiet bh-dock-overflow-item"
                  onClick={() => {
                    setDockMenuOpen(false);
                    setBundleOpen(true);
                  }}
                >
                  <Layers size={15} className="icon-shrink" aria-hidden="true" />
                  <span>{tx("bounty.dock.bundle")}</span>
                </button>
                <button
                  type="button"
                  role="menuitem"
                  data-action="open-policy-mobile"
                  className="bh-keycap-quiet bh-dock-overflow-item"
                  onClick={() => {
                    setDockMenuOpen(false);
                    setPolicyOpen(true);
                  }}
                >
                  <ShieldCheck size={15} className="icon-shrink" aria-hidden="true" />
                  <span>{tx("bounty.dock.policy")}</span>
                </button>
              </div>
            )}
            <button
              ref={dockOverflowBtnRef}
              type="button"
              data-action="dock-overflow"
              aria-label={tx("bounty.dock.more")}
              aria-haspopup="menu"
              aria-expanded={dockMenuOpen}
              aria-controls="bh-dock-overflow-menu"
              className="bh-keycap-quiet bh-dock-overflow-btn"
              onClick={() => setDockMenuOpen((open) => !open)}
            >
              <MoreHorizontal size={18} className="icon-shrink" aria-hidden="true" />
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
          await runCardMutation(
            id,
            repoPath,
            () => mergeBounty(id, undefined, repoPath),
            (res) => {
              const sha = res?.bounty?.mergeCommitSha?.slice(0, 7);
              return tx("bounty.notice.merged", { id, sha: sha ? ` (${sha})` : "" });
            },
          );
        }}
        onPurgeBounty={async (id, repoPath) => {
          await runCardMutation(
            id,
            repoPath,
            () => purgeBounty(id, undefined, repoPath),
            () => tx("bounty.notice.purged", { id }),
          );
        }}
        onRevertBounty={async (id, repoPath) => {
          await runCardMutation(
            id,
            repoPath,
            () => revertBounty(id, undefined, repoPath),
            (res) => {
              const sha = res?.bounty?.mergeCommitSha?.slice(0, 7);
              return tx("bounty.notice.reverted", { id, sha: sha ? ` (${sha})` : "" });
            },
          );
        }}
        onArchiveImpossible={async (id, repoPath) => {
          await runCardMutation(
            id,
            repoPath,
            () => archiveImpossibleBounty(id, undefined, repoPath),
            () => tx("bounty.notice.archived", { id }),
          );
        }}
        onTargetedFixTriggered={() => {
          void loadBounties({ manual: true });
        }}
        onClose={() => setDrawerOpen(false)}
      />

      {toasts.length > 0 && (
        <div className="bh-toast-stack" role="status" aria-live="polite">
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
