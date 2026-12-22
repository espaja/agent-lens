import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, CheckCircle2, Layers, Lock, ShieldCheck, X } from "lucide-react";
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
import { ImportBundleModal } from "./ImportBundleModal";
import { NewBountyModal } from "./NewBountyModal";
import { BountyLogDrawer } from "./drawers/BountyLogDrawer";
import { GatePolicyDrawer } from "./drawers/GatePolicyDrawer";
import { ConfirmCallout } from "./manage/ConfirmCallout";
import { FeedbackBanner } from "./manage/FeedbackBanner";

export interface BountyHallProps {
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

type CardConfirmAction = "purge" | "merge" | "revert";

interface PendingCardConfirm {
  bountyId: string;
  kind: CardConfirmAction;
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

function classifyGalleryTier(status: BountyStatus): FocusGalleryTier {
  if (DECISION_STATUSES.has(status)) return "decision";
  if (LIVE_STATUSES.has(status)) return "live";
  return "archive";
}

export function BountyHall({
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
  const [busyIds, setBusyIds] = useState<Set<string>>(() => new Set());
  const [pendingConfirm, setPendingConfirm] = useState<PendingCardConfirm | null>(null);

  const [modalOpen, setModalOpen] = useState<boolean>(false);
  const [modalLaunchMode, setModalLaunchMode] = useState<"open_app" | "background">("background");
  const [bundleOpen, setBundleOpen] = useState<boolean>(false);
  const [policyOpen, setPolicyOpen] = useState<boolean>(false);

  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerInitialTab, setDrawerInitialTab] = useState<"overview" | "diff" | "logs">("overview");
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const mountedRef = useRef<boolean>(true);
  const loadSeqRef = useRef<number>(0);
  const hasLoadedRef = useRef<boolean>(Boolean(initialCached));
  const busyIdsRef = useRef<Set<string>>(new Set());
  const toastSeqRef = useRef<number>(0);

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
    async (opts?: { manual?: boolean; showLoading?: boolean }) => {
      const seq = ++loadSeqRef.current;
      if (opts?.showLoading || !hasLoadedRef.current) {
        setLoading(true);
      }
      try {
        const res = await fetchBounties(mockState, undefined, repoScope);
        if (!mountedRef.current || seq !== loadSeqRef.current) return;
        hasLoadedRef.current = true;
        setBounties(res.bounties ?? []);
        if (res.repos) setRepos(res.repos);
        if (res.repoPath) setDefaultRepoPath(res.repoPath);
        const nextMetrics = res.metrics ?? DEFAULT_METRICS;
        setMetrics(nextMetrics);
        onMetricsChange?.(nextMetrics);
        setLoadError(null);
        setLoading(false);
      } catch (err) {
        if (!mountedRef.current || seq !== loadSeqRef.current) return;
        const msg = err instanceof Error ? err.message : String(err);
        setLoadError(msg);
        setLoading(false);
        if (opts?.manual) {
          pushToast(msg, true);
        }
      }
    },
    [mockState, repoScope, onMetricsChange, pushToast],
  );

  useEffect(() => {
    const cached = getCachedBounties(mockState, repoScope);
    hasLoadedRef.current = Boolean(cached);
    setPendingConfirm(null);
    setLoadError(null);
    if (cached) {
      setBounties(cached.bounties ?? []);
      setLoading(false);
    } else {
      setLoading(true);
    }
    void loadBounties({ showLoading: !cached });
  }, [mockState, repoScope, loadBounties]);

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

      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (!entryLocked) {
          setModalLaunchMode("open_app");
          setModalOpen(true);
        }
        return;
      }

      if (inEditable || modalOpen || bundleOpen || policyOpen || drawerOpen) return;
      if (e.key === "n" && !e.metaKey && !e.ctrlKey && !e.altKey && !entryLocked) {
        e.preventDefault();
        setModalLaunchMode("background");
        setModalOpen(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [entryLocked, modalOpen, bundleOpen, policyOpen, drawerOpen]);

  const reconcileMutationResponse = useCallback(
    async (res?: BountyActionResponse | void) => {
      if (res && typeof res === "object") {
        if (res.bounty) {
          const updated = res.bounty;
          setBounties((prev) => {
            const exists = prev.some((b) => b.id === updated.id);
            return exists
              ? prev.map((b) => (b.id === updated.id ? { ...b, ...updated } : b))
              : [updated, ...prev];
          });
        }
        if (res.metrics) {
          setMetrics(res.metrics);
          onMetricsChange?.(res.metrics);
        }
      }
      await loadBounties({ manual: true });
    },
    [loadBounties, onMetricsChange],
  );

  const runCardMutation = useCallback(
    async (
      id: string,
      fn: () => Promise<BountyActionResponse | void>,
      formatSuccess?: (res?: BountyActionResponse | void) => string | null,
    ) => {
      if (busyIdsRef.current.has(id)) return;
      busyIdsRef.current.add(id);
      syncBusySet();
      try {
        const res = await fn();
        await reconcileMutationResponse(res);
        const successText = formatSuccess?.(res);
        if (successText) {
          pushToast(successText, false);
        }
      } catch (err) {
        pushToast(err instanceof Error ? err.message : String(err), true);
        await loadBounties({ manual: true });
      } finally {
        busyIdsRef.current.delete(id);
        syncBusySet();
      }
    },
    [reconcileMutationResponse, loadBounties, pushToast, syncBusySet],
  );

  const formatMergeSuccess = useCallback(
    (id: string, res?: BountyActionResponse | void) => {
      const rawSha = res && typeof res === "object" ? res.mergeCommitSha || res.bounty?.mergeCommitSha : null;
      const sha = rawSha ? ` (${rawSha.slice(0, 7)})` : "";
      return tx("bounty.notice.merged", { id, sha });
    },
    [tx],
  );

  const formatRevertSuccess = useCallback(
    (id: string, res?: BountyActionResponse | void) => {
      const rawSha = res && typeof res === "object" ? res.revertCommitSha : null;
      const sha = rawSha ? ` (${rawSha.slice(0, 7)})` : "";
      return tx("bounty.notice.reverted", { id, sha });
    },
    [tx],
  );

  const openInspect = useCallback((id: string, tab: "overview" | "diff" | "logs" = "overview") => {
    setPendingConfirm(null);
    setSelectedId(id);
    setDrawerInitialTab(tab);
    setDrawerOpen(true);
  }, []);

  const handleCardAction = useCallback(
    (id: string, kind: BountyActionKind) => {
      if (kind === "inspect" || kind === "steer") {
        openInspect(id, "overview");
        return;
      }
      if (kind === "merge" || kind === "purge" || kind === "revert") {
        setPendingConfirm({ bountyId: id, kind });
        return;
      }
      if (kind === "resume") {
        void runCardMutation(id, () => resumeBounty(id), () => tx("bounty.notice.resumed", { id }));
      } else if (kind === "pause") {
        void runCardMutation(id, () => pauseBounty(id));
      }
    },
    [openInspect, runCardMutation, tx],
  );

  const handleConfirmCardAction = useCallback(
    async (item: BountyListItem, kind: CardConfirmAction) => {
      const id = item.id;
      if (kind === "merge") {
        await runCardMutation(id, () => mergeBounty(id), (res) => formatMergeSuccess(id, res));
      } else if (kind === "purge") {
        await runCardMutation(id, () => purgeBounty(id), () => tx("bounty.notice.purged", { id }));
      } else if (kind === "revert") {
        await runCardMutation(id, () => revertBounty(id), (res) => formatRevertSuccess(id, res));
      }
      setPendingConfirm((prev) => (prev && prev.bountyId === id && prev.kind === kind ? null : prev));
    },
    [runCardMutation, formatMergeSuccess, formatRevertSuccess, tx],
  );

  const renderCardConfirmCallout = useCallback(
    (item: BountyListItem) => {
      if (!pendingConfirm || pendingConfirm.bountyId !== item.id) return undefined;
      const { kind } = pendingConfirm;
      const isBusy = busyIds.has(item.id);
      const cancelLabel = tx("common.action.cancel");
      if (kind === "purge") {
        return (
          <ConfirmCallout
            key={`${item.id}:purge`}
            tone="danger"
            title={tx("bounty.confirm.purgeTitle")}
            description={tx("bounty.confirm.purgeDesc", { id: item.id })}
            confirmLabel={tx("bounty.confirm.purgeBtn")}
            busyLabel={tx("bounty.confirm.purgeBusy")}
            cancelLabel={cancelLabel}
            busy={isBusy}
            onConfirm={() => void handleConfirmCardAction(item, "purge")}
            onCancel={() => setPendingConfirm(null)}
          />
        );
      }
      if (kind === "merge") {
        return (
          <ConfirmCallout
            key={`${item.id}:merge`}
            tone="warn"
            title={tx("bounty.confirm.mergeTitle", { id: item.id })}
            description={tx("bounty.confirm.mergeDesc")}
            confirmLabel={tx("bounty.confirm.mergeBtn")}
            busyLabel={tx("bounty.confirm.mergeBusy")}
            cancelLabel={cancelLabel}
            busy={isBusy}
            onConfirm={() => void handleConfirmCardAction(item, "merge")}
            onCancel={() => setPendingConfirm(null)}
          />
        );
      }
      const shaShort = item.mergeCommitSha ? item.mergeCommitSha.slice(0, 7) : "";
      return (
        <ConfirmCallout
          key={`${item.id}:revert`}
          tone="warn"
          title={tx("bounty.confirm.revertTitle", { id: item.id })}
          description={
            shaShort
              ? tx("bounty.confirm.revertDescSha", { sha: shaShort })
              : tx("bounty.confirm.revertDesc")
          }
          confirmLabel={tx("bounty.confirm.revertBtn")}
          busyLabel={tx("bounty.confirm.revertBusy")}
          cancelLabel={cancelLabel}
          busy={isBusy}
          onConfirm={() => void handleConfirmCardAction(item, "revert")}
          onCancel={() => setPendingConfirm(null)}
        />
      );
    },
    [pendingConfirm, busyIds, tx, handleConfirmCardAction],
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

          {loading && isEmptyGallery && (
            <div className="bh-state-loading" data-slot="bounty-loading" role="status" aria-live="polite">
              {tx("bounty.hall.loading")}
            </div>
          )}

          {loadError && (
            <FeedbackBanner
              kind={isEmptyGallery ? "danger" : "warn"}
              text={tx("bounty.hall.loadFailed")}
              onDismiss={isEmptyGallery ? undefined : () => setLoadError(null)}
            >
              <span className="bh-load-error-detail">{loadError}</span>
              <button
                type="button"
                data-action="retry-bounties"
                className="bh-keycap-quiet"
                disabled={loading}
                onClick={() => void loadBounties({ manual: true, showLoading: isEmptyGallery })}
              >
                {tx("common.action.retry")}
              </button>
            </FeedbackBanner>
          )}

          {!loading && !loadError && isEmptyGallery && (
            <div className="bh-calm-empty">
              <h1 className="bh-calm-title">{tx("bounty.calm.title")}</h1>
              {tx("bounty.calm.copy") && (
                <p className="bh-calm-copy">{tx("bounty.calm.copy")}</p>
              )}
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
                  return (
                    <BountyCard
                      key={item.id}
                      card={summary}
                      tier="decision"
                      repoName={repos.length > 1 ? meta.repoName : undefined}
                      heartbeat={item.heartbeat}
                      mergeCommitSha={item.mergeCommitSha}
                      busy={busyIds.has(item.id)}
                      locale={locale}
                      confirmCallout={renderCardConfirmCallout(item)}
                      onInspect={(id) => openInspect(id)}
                      onAction={handleCardAction}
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
                  return (
                    <BountyCard
                      key={item.id}
                      card={summary}
                      tier="live"
                      heartbeat={item.heartbeat}
                      mergeCommitSha={item.mergeCommitSha}
                      busy={busyIds.has(item.id)}
                      locale={locale}
                      confirmCallout={renderCardConfirmCallout(item)}
                      onInspect={(id) => openInspect(id)}
                      onAction={handleCardAction}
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
                  return (
                    <BountyCard
                      key={item.id}
                      card={summary}
                      tier="archive"
                      heartbeat={item.heartbeat}
                      mergeCommitSha={item.mergeCommitSha}
                      busy={busyIds.has(item.id)}
                      locale={locale}
                      confirmCallout={renderCardConfirmCallout(item)}
                      onInspect={(id) => openInspect(id)}
                      onAction={handleCardAction}
                    />
                  );
                })}
              </div>
            </section>
          )}
        </div>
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
        initialTab={drawerInitialTab}
        mockState={mockState}
        onSelectBounty={(id) => setSelectedId(id)}
        onJumpToSessions={onJumpToSessions}
        onOpenAntigravity={async (id) => {
          const res = await openBountyInAntigravity(id);
          await reconcileMutationResponse(res);
          return res;
        }}
        onVerifyBounty={async (id) => {
          await runCardMutation(id, () => verifyBounty(id));
        }}
        onResumeBounty={async (id) => {
          await runCardMutation(id, () => resumeBounty(id), () => tx("bounty.notice.resumed", { id }));
        }}
        onPauseBounty={async (id) => {
          await runCardMutation(id, () => pauseBounty(id));
        }}
        onMergeBounty={async (id) => {
          await runCardMutation(id, () => mergeBounty(id), (res) => formatMergeSuccess(id, res));
        }}
        onPurgeBounty={async (id) => {
          await runCardMutation(id, () => purgeBounty(id), () => tx("bounty.notice.purged", { id }));
        }}
        onRevertBounty={async (id) => {
          await runCardMutation(id, () => revertBounty(id), (res) => formatRevertSuccess(id, res));
        }}
        onArchiveImpossible={async (id) => {
          await runCardMutation(id, () => archiveImpossibleBounty(id), () => tx("bounty.notice.archived", { id }));
        }}
        onTargetedFixTriggered={() => {
          void loadBounties({ manual: true });
        }}
        onClose={() => setDrawerOpen(false)}
      />

      {toasts.length > 0 && (
        <div className="bh-toast-stack" role="status" aria-live="polite">
          {toasts.map((toast) => (
            <div key={toast.id} data-slot="bounty-toast" className={`bh-toast${toast.isError ? " is-error" : " is-success"}`}>
              <span className="bh-toast-body">
                {toast.isError ? (
                  <AlertTriangle size={15} className="icon-shrink bh-toast-icon-error" aria-hidden="true" />
                ) : (
                  <CheckCircle2 size={15} className="icon-shrink bh-toast-icon-success" aria-hidden="true" />
                )}
                <span>{toast.text}</span>
              </span>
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
