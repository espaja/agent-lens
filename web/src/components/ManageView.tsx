import "../i18n/registerManage";
import "../i18n/registerAttention";
import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type PointerEvent,
} from "react";
import { Download, RefreshCw, ShieldAlert, X } from "lucide-react";
import { fetchBridgeCapabilities, fetchObserverStatus } from "../api/attentionClient";
import {
  consumeBootOrNavSync,
  consumeNavHandoff,
  consumeNavHandoffSync,
  getNavToken,
  hasUrlMockStateParam,
} from "../api/bootFetch";
import {
  ApiError,
  exportSkillBundle,
  fetchManageInventory,
  fetchManageUsageTelemetry,
  getCachedManageInventory,
  isAbsoluteLocalPath,
  mergeManageUsageTelemetry,
  prefetchFilePreview,
  readUrlMockState,
} from "../api/client";
import { fetchCheckup, fetchCheckupSummary } from "../api/checkupClient";
import { t, useLocale } from "../i18n/locale";
import { clearRouteChunkError, loadRouteChunk, notifyRouteSettled, useRouteChunkState } from "../routeRegistry";
import type { BridgeCapabilitiesResponse, ObserverStatusResponse } from "../types/attention";
import type { CheckupSummary, CheckupViewResponse } from "../types/checkup";
import type {
  ManageIntent,
  ManageInventoryResponse,
  ManageUsageTelemetryDelta,
  SkillUpdateCheck,
} from "../types/lens";
import { normalizeManageError, sanitizeServerMessage } from "../utils/errorMessages";
import { downloadJsonBundle } from "./manage/manageFormatters";
import type { HealthTabId } from "./manage/ManageModals";
import { ManagePatchbay } from "./manage/ManagePatchbay";
import type { ActivePanelKeyHandler, InventoryReloadOptions } from "./manage/types";
import { useClipboardCopy } from "./manage/useClipboardCopy";
import { useDialogSurface } from "./ui/useDialogSurface";

export interface ManageViewProps {
  active: boolean;
  escapeSuppressed?: boolean;
  refreshTick?: number;
  intent: ManageIntent | null;
  onConsumeIntent: () => void;
  onMutated: () => void;
  onBackToCockpit?: () => void;
}

type ManageModalMode = "none" | "install" | "bundle" | "health";

const resolveNext = <T extends { id: string }>(items: T[], prevId: string) =>
  prevId && items.some((i) => i.id === prevId) ? prevId : items[0]?.id || "";

function resolveDefaultScopeId(inv: ManageInventoryResponse | null): string {
  if (!inv) return "global";
  const wsList = inv.workspaces || [];
  if (inv.defaultWorkspaceId && wsList.some((w) => w.id === inv.defaultWorkspaceId)) {
    return inv.defaultWorkspaceId;
  }
  const currentRepoWs = wsList.find((w) => w.isCurrentRepo);
  if (currentRepoWs) return currentRepoWs.id;
  const activeWs = [...wsList]
    .filter((w) => (w.sessionCount || 0) > 0 || (w.mountedCount || 0) > 0)
    .sort(
      (a, b) =>
        (b.runningSessionCount || 0) - (a.runningSessionCount || 0) ||
        (b.sessionCount || 0) - (a.sessionCount || 0) ||
        (b.mountedCount || 0) - (a.mountedCount || 0) ||
        a.label.localeCompare(b.label),
    )[0];
  return activeWs ? activeWs.id : "global";
}

const prefetchFindingPreview = (f?: {
  category: string;
  path: string;
  line?: number;
  fixPayload?: Record<string, unknown>;
}) => {
  if (!f || f.category === "dangling_symlink" || !isAbsoluteLocalPath(f.path)) return;
  const ln =
    typeof f.line === "number" && f.line > 0
      ? f.line
      : typeof f.fixPayload?.line === "number" && f.fixPayload.line > 0
        ? f.fixPayload.line
        : undefined;
  const start = ln ? Math.max(1, ln - 15) : undefined;
  void prefetchFilePreview(f.path, 80, start && start > 1 ? { startLine: start } : undefined);
};

export const ManageView = memo(function ManageView({
  active,
  escapeSuppressed = false,
  refreshTick = 0,
  intent,
  onConsumeIntent,
  onMutated,
}: ManageViewProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const mountNavTokenRef = useRef<number>(getNavToken());

  const [bootInv] = useState<ManageInventoryResponse | null>(() => {
    if (hasUrlMockStateParam()) return null;
    const tok = mountNavTokenRef.current;
    const base = consumeBootOrNavSync<ManageInventoryResponse>("/api/manage/inventory?usage=0", tok);
    if (!base) return null;
    const delta = consumeNavHandoffSync<ManageUsageTelemetryDelta>("/api/manage/usage-telemetry", tok);
    return delta && !base.usageTelemetry ? mergeManageUsageTelemetry(base, delta) : base;
  });
  const [bootObserver] = useState<{
    obs: ObserverStatusResponse | null;
    br: BridgeCapabilitiesResponse | null;
  }>(() => {
    if (hasUrlMockStateParam()) return { obs: null, br: null };
    const tok = mountNavTokenRef.current;
    return {
      obs: consumeNavHandoffSync<ObserverStatusResponse>("/api/observer/status", tok),
      br: consumeNavHandoffSync<BridgeCapabilitiesResponse>("/api/bridge/capabilities", tok),
    };
  });
  const [badge, setBadge] = useState<CheckupSummary | null>(() =>
    !hasUrlMockStateParam()
      ? consumeNavHandoffSync<CheckupSummary>("/api/checkup?view=summary", mountNavTokenRef.current)
      : null,
  );
  const [badgeUnavailable, setBadgeUnavailable] = useState(false);
  const initialBadge = useRef(badge);
  const updateBadge = useCallback(({ok, hasSnapshot, scannedAt, ageDays, overdue, summary}: CheckupSummary) => {
    setBadge({ok, hasSnapshot, scannedAt, ageDays, overdue, summary});
    setBadgeUnavailable(false);
  }, []);
  const initInv = useMemo(() => bootInv ?? getCachedManageInventory(), [bootInv]);
  const [inventory, setInventory] = useState<ManageInventoryResponse | null>(initInv);
  const [loading, setLoading] = useState(() => !initInv);
  const [error, setError] = useState<string | null>(null);
  const [observerStatus, setObserverStatus] = useState<ObserverStatusResponse | null>(bootObserver.obs);
  const [bridgeCaps, setBridgeCaps] = useState<BridgeCapabilitiesResponse | null>(bootObserver.br);
  const [observerError, setObserverError] = useState<string | null>(null);
  const [observerLoaded, setObserverLoaded] = useState(() => Boolean(bootObserver.obs && bootObserver.br));

  const [activeScopeId, setActiveScopeId] = useState<string>(() =>
    resolveDefaultScopeId(initInv),
  );
  const scopePinnedRef = useRef<boolean>(Boolean(initInv));
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const jumpFromSession = useRef(false);
  const configRoot = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!expandedKey || !jumpFromSession.current) return;
    const frame = window.requestAnimationFrame(() => {
      const target = configRoot.current?.querySelector<HTMLElement>('.wb-item.is-expanded .wb-row-trigger');
      target?.focus({preventScroll:true});
      target?.scrollIntoView({ block:"center" });
      jumpFromSession.current = false;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [expandedKey]);
  const [modalMode, setModalMode] = useState<ManageModalMode>("none");
  const {
    Component: LazyManageModalContent,
    error: modalChunkError,
    retry: retryModalChunk,
  } = useRouteChunkState(modalMode !== "none" ? "manage-modals" : null);
  const [healthTab, setHealthTab] = useState<HealthTabId>("checkup");
  const [checkup, setCheckup] = useState<CheckupViewResponse | null>(null);
  const [checkupLoading, setCheckupLoading] = useState(true);
  const [checkupError, setCheckupError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [selectedFindingId, setSelectedFindingId] = useState(
    () => initInv?.auditFindings?.[0]?.id || "",
  );
  const [installResetNonce, setInstallResetNonce] = useState(0);
  const [bundleResetNonce, setBundleResetNonce] = useState(0);
  const [exportingBundle, setExportingBundle] = useState(false);
  const [bundleExportNote, setBundleExportNote] = useState<string | null>(null);
  const [updateMap, setUpdateMap] = useState<Record<string, SkillUpdateCheck>>({});

  const { copiedKey, handleCopyText } = useClipboardCopy();
  const prevTickRef = useRef(refreshTick);
  const panelKeyHandlerRef = useRef<ActivePanelKeyHandler | null>(null);
  const mountedRef = useRef(true);
  const inventoryReqSeqRef = useRef(0);
  const observerReqSeqRef = useRef(0);
  const initialBootInvRef = useRef<ManageInventoryResponse | null>(bootInv);
  const initialBootObsRef = useRef<{
    obs: ObserverStatusResponse | null;
    br: BridgeCapabilitiesResponse | null;
  } | null>(bootObserver);
  const skipInitialObserverRef = useRef<boolean>(Boolean(bootObserver.obs && bootObserver.br));
  const started = useRef(false);
  const checkupSeq = useRef(0);

  const loadObserver = useCallback(async (useInitialHandoff?: boolean) => {
    if (!mountedRef.current) return;
    const isInitial = useInitialHandoff === true;
    const seq = ++observerReqSeqRef.current;
    const effectiveMock = readUrlMockState();
    const staged = isInitial ? initialBootObsRef.current : null;
    initialBootObsRef.current = null;
    const allowHandoff = isInitial && !hasUrlMockStateParam();
    const tok = mountNavTokenRef.current;
    // Terminal discovery is independent. A slow or failed bridge is not an
    // observer outage and must not prevent access to the hook settings.
    const bridge = staged?.br
      ? Promise.resolve(staged.br)
      : allowHandoff
        ? consumeNavHandoff<BridgeCapabilitiesResponse>("/api/bridge/capabilities", undefined, tok).then(
            (d) => d ?? fetchBridgeCapabilities(effectiveMock),
          )
        : fetchBridgeCapabilities(effectiveMock);
    void bridge.catch(() => null).then((br) => {
      if (seq === observerReqSeqRef.current && mountedRef.current) setBridgeCaps(br);
    });
    try {
      const initial = staged?.obs ?? (allowHandoff
        ? await consumeNavHandoff<ObserverStatusResponse>("/api/observer/status", undefined, tok)
        : null);
      const obs = initial ?? await fetchObserverStatus(effectiveMock);
      if (seq === observerReqSeqRef.current && mountedRef.current) {
        setObserverStatus(obs);
        setObserverError(null);
        setObserverLoaded(true);
      }
    } catch (err: unknown) {
      if (seq === observerReqSeqRef.current && mountedRef.current) {
        setObserverStatus(null);
        setObserverError(err instanceof Error && err.message ? err.message : "load_failed");
        setObserverLoaded(true);
      }
    }
  }, []);

  const loadInventory = useCallback(async (opts?: InventoryReloadOptions, useInitialHandoff?: boolean) => {
    if (!mountedRef.current) return;
    const isInitial = useInitialHandoff === true;
    const seq = ++inventoryReqSeqRef.current;
    const activeMock = readUrlMockState();
    const syncBootData = isInitial ? initialBootInvRef.current : null;
    initialBootInvRef.current = null;
    const allowHandoff = isInitial && !hasUrlMockStateParam();
    const tok = mountNavTokenRef.current;
    const hasCached = Boolean(syncBootData || (isInitial && getCachedManageInventory()));
    if (!hasCached) setLoading(true);
    setError(null);

    // Fire lightweight Stage 2 usage-telemetry delta in parallel with Stage 1 (no-store)
    let resolvedDelta: ManageUsageTelemetryDelta | null = null;
    let fullFallbackApplied = false;
    const telemetryPromise: Promise<void> | null =
      !activeMock && !syncBootData?.usageTelemetry
        ? fetchManageUsageTelemetry(undefined, { useHandoff: allowHandoff, navToken: tok })
            .then((delta) => {
              if (seq !== inventoryReqSeqRef.current || !mountedRef.current) return;
              resolvedDelta = delta;
              setInventory((prev) =>
                prev && !prev.usageTelemetry ? mergeManageUsageTelemetry(prev, delta) : prev,
              );
              notifyRouteSettled();
            })
            .catch((err: unknown) => {
              if (seq !== inventoryReqSeqRef.current || !mountedRef.current) return;
              // Backward-compatibility fallback if running against a server without /usage-telemetry
              if (err instanceof ApiError && err.status === 404) {
                void fetchManageInventory(undefined, true)
                  .then((full) => {
                    if (seq === inventoryReqSeqRef.current && mountedRef.current) {
                      fullFallbackApplied = true;
                      setInventory(full);
                      if (!scopePinnedRef.current) {
                        scopePinnedRef.current = true;
                        setActiveScopeId(resolveDefaultScopeId(full));
                      }
                      setSelectedFindingId((p) => resolveNext(full.auditFindings, p));
                      notifyRouteSettled();
                    }
                  })
                  .catch(() => {
                    if (seq === inventoryReqSeqRef.current) {
                      document.documentElement.dataset.usageUnavailable = "true";
                    }
                  });
                return;
              }
              document.documentElement.dataset.usageUnavailable = "true";
            })
        : null;

    try {
      const data =
        syncBootData ??
        (await fetchManageInventory(undefined, false, { useHandoff: allowHandoff, navToken: tok }));
      if (seq !== inventoryReqSeqRef.current || !mountedRef.current) return;
      const merged =
        !data.usageTelemetry && resolvedDelta ? mergeManageUsageTelemetry(data, resolvedDelta) : data;
      // Scope fallback guard strictly to THIS inventory request seq (never block newer saves/refreshes!)
      if (!fullFallbackApplied) {
        setInventory(merged);
      }
      if (!data.usageTelemetry && !telemetryPromise && !activeMock && !fullFallbackApplied) {
        void fetchManageUsageTelemetry()
          .then((delta) => {
            if (seq === inventoryReqSeqRef.current && mountedRef.current) {
              setInventory((prev) =>
                prev && !prev.usageTelemetry ? mergeManageUsageTelemetry(prev, delta) : prev,
              );
              notifyRouteSettled();
            }
          })
          .catch(() => {
            if (seq === inventoryReqSeqRef.current) {
              document.documentElement.dataset.usageUnavailable = "true";
            }
          });
      }
      if (!scopePinnedRef.current) {
        scopePinnedRef.current = true;
        setActiveScopeId(resolveDefaultScopeId(merged));
      }
      if (merged.usageTelemetry) notifyRouteSettled();
      if (opts?.selectSkillSlug && !opts?.preserveRightMode) {
        const ms = merged.skills.find((s) => s.slug === opts.selectSkillSlug);
        if (ms) setExpandedKey(`skill:${ms.id}`);
      }
      if (opts?.selectRulePath && !opts?.preserveRightMode) {
        const mr = merged.rules.find((r) => r.path === opts.selectRulePath);
        if (mr) setExpandedKey(`rule:${mr.id}`);
      }
      setSelectedFindingId((p) => resolveNext(merged.auditFindings, p));
    } catch (err: unknown) {
      if (seq === inventoryReqSeqRef.current && mountedRef.current && !hasCached && !fullFallbackApplied) {
        setError(normalizeManageError(err, t("manage.rail.loadErrorFallback")));
      }
    } finally {
      if (seq === inventoryReqSeqRef.current && mountedRef.current) setLoading(false);
    }
  }, []);

  const loadCheckup = useCallback(async () => {
    const request = ++checkupSeq.current;
    setCheckupLoading(true);
    setCheckupError(null);
    try {
      const data = await fetchCheckup();
      if (mountedRef.current && request === checkupSeq.current) {
        setCheckup(data);
        updateBadge(data);
      }
    } catch (err: unknown) {
      if (mountedRef.current && request === checkupSeq.current) {
        setCheckupError(normalizeManageError(err, t("manage.rail.loadErrorFallback")));
      }
    } finally {
      if (mountedRef.current && request === checkupSeq.current) setCheckupLoading(false);
    }
  }, [updateBadge]);

  useLayoutEffect(() => {
    mountedRef.current = true;
    // Strict Mode replays setup and cleanup on the same instance. Retain its
    // one-shot handoffs and in-flight requests until a real replacement mounts.
    if (!started.current) {
      started.current = true;
      void loadInventory(undefined, true);
      if (!skipInitialObserverRef.current) void loadObserver(true);
      if (!initialBadge.current) {
        const handed = hasUrlMockStateParam() ? Promise.resolve(null) :
          consumeNavHandoff<CheckupSummary>("/api/checkup?view=summary", undefined, mountNavTokenRef.current);
        void handed.then(summary => summary ?? fetchCheckupSummary()).then(summary => {
          if (mountedRef.current && !checkupSeq.current) updateBadge(summary);
        }).catch(() => {
          if (mountedRef.current && !checkupSeq.current) setBadgeUnavailable(true);
        });
      }
    }
    return () => { mountedRef.current = false; };
  }, [loadInventory, loadObserver, updateBadge]);

  useLayoutEffect(() => {
    if (modalMode !== "health" || healthTab !== "checkup") return;
    void loadCheckup();
    return () => {
      checkupSeq.current += 1;
      setCheckup(null);
      setCheckupError(null);
    };
  }, [modalMode, healthTab, loadCheckup]);

  useEffect(() => {
    if (refreshTick !== prevTickRef.current) {
      prevTickRef.current = refreshTick;
      void loadInventory({ preserveRightMode: true });
      void loadObserver();
    }
  }, [refreshTick, loadInventory, loadObserver]);

  useEffect(() => {
    if (!intent || !inventory) return;
    if (intent.workspaceId && intent.workspaceId !== "all") {
      const wsExists = inventory.workspaces.some((w) => w.id === intent.workspaceId);
      if (wsExists) {
        scopePinnedRef.current = true;
        setActiveScopeId(intent.workspaceId);
      }
    } else if (intent.workspaceId === "all") {
      scopePinnedRef.current = true;
      setActiveScopeId("global");
    }
    setSearch(intent.search ?? "");

    if (intent.openInstall) {
      void loadRouteChunk("manage-modals").catch(() => undefined);
      setModalMode("install");
      setInstallResetNonce((n) => n + 1);
    } else if (intent.openBundle) {
      void loadRouteChunk("manage-modals").catch(() => undefined);
      setModalMode("bundle");
      setBundleResetNonce((n) => n + 1);
    } else if (intent.tab === "health" || intent.targetFindingId) {
      void loadRouteChunk("manage-modals").catch(() => undefined);
      if (intent.targetFindingId) {
        const f = inventory.auditFindings.find((x) => x.id === intent.targetFindingId);
        if (f) setSelectedFindingId(f.id);
        setHealthTab("fixes");
      } else {
        setHealthTab("checkup");
      }
      setModalMode("health");
    } else {
      setModalMode("none");
    }

    if (intent.targetPath) {
      // Same-named configurations may belong to different projects. Match a
      // recorded path only when it uniquely identifies a row.
      const target = intent.targetPath;
      const matches = (path: string) => path === target || path + "/SKILL.md" === target;
      const rules = inventory.rules.filter(r => r.path === target);
      const hooks = (inventory.hooks ?? []).filter(h => h.filePath === target || h.displayPath === target);
      const skills = inventory.skills.filter(sk => matches(sk.canonicalPath) || sk.mounts?.some(m => matches(m.linkPath)));
      if (rules.length + hooks.length + skills.length === 1) {
        jumpFromSession.current = true;
        const item = rules[0] || hooks[0];
        if (item) {
          if (item.scope === "workspace" && item.workspaceId) {
            scopePinnedRef.current = true;
            setActiveScopeId(item.workspaceId);
          }
          setSearch("");
          setExpandedKey((rules.length ? "rule:" : "hook:") + item.id);
        } else {
          const skill = skills[0];
          const mount = skill.mounts?.find(m => matches(m.linkPath));
          if (mount?.workspaceId && mount.scope !== "global") {
            scopePinnedRef.current = true;
            setActiveScopeId(mount.workspaceId);
          }
          setSearch(skill.slug);
          setExpandedKey("skill:" + skill.id);
        }
      }
    }
    if (intent.targetSlug) {
      const sk = inventory.skills.find(
        (s) =>
          s.slug === intent.targetSlug ||
          s.name.toLowerCase() === intent.targetSlug!.toLowerCase(),
      );
      if (sk) {
        if (!intent.workspaceId) {
          const inCurrent = (sk.mounts || []).some(
            (m) => m.scope === "global" || m.workspaceId === activeScopeId,
          );
          if (!inCurrent) {
            scopePinnedRef.current = true;
            setActiveScopeId("global");
          }
        }
        setExpandedKey(`skill:${sk.id}`);
      }
    }
    onConsumeIntent();
  }, [intent, inventory, activeScopeId, onConsumeIntent]);

  useEffect(() => {
    if (!active || escapeSuppressed) return;
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        if (panelKeyHandlerRef.current?.onSave?.()) e.preventDefault();
      } else if (e.key === "Escape" && !e.defaultPrevented) {
        if (panelKeyHandlerRef.current?.onEscape?.()) {
          e.preventDefault();
          return;
        }
        if (modalMode !== "none") {
          e.preventDefault();
          setModalMode("none");
        } else if (expandedKey !== null) {
          e.preventDefault();
          setExpandedKey(null);
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [active, escapeSuppressed, modalMode, expandedKey]);

  const handleCloseModal = useCallback(() => {
    setModalMode("none");
    setBundleExportNote(null);
  }, []);

  const dialog = useDialogSurface<HTMLDivElement>({
    open: modalMode !== "none",
    onClose: handleCloseModal,
    escapeDisabled: !active || escapeSuppressed,
    onBeforeEscape: () => Boolean(panelKeyHandlerRef.current?.onEscape?.()),
  });

  const handleUpdateCheckEntry = useCallback(
    (entry: SkillUpdateCheck) => setUpdateMap((p) => ({ ...p, [entry.slug]: entry })),
    [],
  );
  const handleBatchUpdateResults = useCallback(
    (results: SkillUpdateCheck[]) =>
      setUpdateMap((p) => ({ ...p, ...Object.fromEntries(results.map((r) => [r.slug, r])) })),
    [],
  );

  const handleExportBundle = async () => {
    if (exportingBundle) return;
    setExportingBundle(true);
    setBundleExportNote(null);
    try {
      const res = await exportSkillBundle();
      if (!res.ok) {
        setBundleExportNote(sanitizeServerMessage(res.error, tx("manage.rail.exportFailed")));
      } else {
        downloadJsonBundle(res.filename || "agent-lens-bundle.json", res.bundle);
        setBundleExportNote(
          tx("manage.rail.exportedSummarySimple", {
            portable: `${res.portableCount} skills`,
          }),
        );
      }
    } catch (err: unknown) {
      setBundleExportNote(normalizeManageError(err, tx("manage.rail.exportRetry")));
    } finally {
      if (mountedRef.current) setExportingBundle(false);
    }
  };

  const openSkillInline = useCallback((idOrSlug: string) => {
    setModalMode("none");
    setSearch("");
    setExpandedKey(`skill:${idOrSlug}`);
  }, []);

  const prefetchTarget = useCallback(
    (target: EventTarget | null) => {
      if (!inventory || !(target instanceof Element)) return;
      const slug = target.closest<HTMLElement>("[data-skill-slug]")?.getAttribute("data-skill-slug");
      if (slug) {
        const p = inventory.skills.find((s) => s.slug === slug)?.canonicalPath;
        if (p && isAbsoluteLocalPath(`${p}/SKILL.md`)) {
          void prefetchFilePreview(`${p}/SKILL.md`, 400);
        }
        return;
      }
      const fid = target.closest<HTMLElement>("[data-finding-id]")?.getAttribute("data-finding-id");
      if (fid) {
        prefetchFindingPreview(inventory.auditFindings.find((f) => f.id === fid));
      }
    },
    [inventory],
  );

  if (loading && !inventory) {
    return (
      <div data-slot="manage-view" className="manage-shell">
        <div className="manage-rail">
          <div className="state-panel">
            <p className="text-muted">{tx("common.status.loading")}</p>
          </div>
        </div>
      </div>
    );
  }

  if (error && !inventory) {
    return (
      <div data-slot="manage-view" className="manage-shell">
        <div className="manage-rail">
          <div className="state-panel">
            <ShieldAlert size={18} aria-hidden="true" />
            <h1 className="text-heading">{tx("manage.rail.unableToLoadTitle")}</h1>
            <p className="text-muted">{error}</p>
            <button type="button" className="primary-btn" onClick={() => void loadInventory()}>
              <RefreshCw size={14} />
              <span>{tx("manage.rail.retry")}</span>
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (!inventory) return null;

  const findings = inventory.auditFindings || [];
  const selectedFinding =
    findings.find((f) => f.id === selectedFindingId) || findings[0] || null;
  const backupDisplayPath = inventory.configInfo?.backupDisplayPath ?? "~/.tmp/agent-lens-backups";

  const modalTitle =
    modalMode === "install"
      ? tx("manage.patchbay.installBtn")
      : modalMode === "bundle"
        ? tx("manage.patchbay.bundleBtn")
        : tx("manage.rail.cleanupLabel");

  return (
    <div
      ref={configRoot}
      data-slot="manage-view"
      className="manage-shell"
      onPointerOver={(e: PointerEvent<HTMLDivElement>) => prefetchTarget(e.target)}
      onFocus={(e: FocusEvent<HTMLDivElement>) => prefetchTarget(e.target)}
    >
      <div className="manage-rail">
        <ManagePatchbay
          inventory={inventory}
          activeScopeId={activeScopeId}
          expandedKey={expandedKey}
          search={search}
          updateMap={updateMap}
          copiedKey={copiedKey}
          panelKeyHandlerRef={panelKeyHandlerRef}
          onCopy={handleCopyText}
          onScopeChange={(nextId) => {
            scopePinnedRef.current = true;
            setActiveScopeId(nextId);
            setExpandedKey(null);
          }}
          onExpandedKeyChange={setExpandedKey}
          onSearchChange={setSearch}
          onUpdateCheckEntry={handleUpdateCheckEntry}
          onBatchUpdateResults={handleBatchUpdateResults}
          onReloadInventory={(opts) => loadInventory(opts)}
          onMutated={onMutated}
          onOpenInstall={() => {
            void loadRouteChunk("manage-modals").catch(() => undefined);
            setModalMode("install");
            setInstallResetNonce((n) => n + 1);
          }}
          onOpenBundle={() => {
            void loadRouteChunk("manage-modals").catch(() => undefined);
            setBundleExportNote(null);
            setModalMode("bundle");
            setBundleResetNonce((n) => n + 1);
          }}
          onOpenHealth={() => {
            void loadRouteChunk("manage-modals").catch(() => undefined);
            setHealthTab("checkup");
            setModalMode("health");
          }}
          checkupActiveCount={badge?.summary?.totalActiveCount ?? 0}
          checkupOverdue={Boolean(badge?.overdue)}
          checkupUnavailable={badgeUnavailable}
          observerData={{
            status: observerStatus,
            bridge: bridgeCaps,
            error: observerError,
            loaded: observerLoaded,
            onReload: () => loadObserver(),
          }}
        />
      </div>

      {modalMode !== "none" && (
        <div
          className="wb-modal-backdrop"
          {...dialog.backdropProps}
          role="presentation"
        >
          <div
            ref={dialog.surfaceRef}
            tabIndex={-1}
            className="wb-modal-dialog"
            role="dialog"
            aria-modal="true"
            aria-label={modalTitle}
            data-slot="config-modal"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="manage-inspector-top">
              <span className="manage-inspector-kicker">{modalTitle}</span>
              <div className="wb-expand-actions">
                {modalMode === "bundle" && (
                  <button
                    type="button"
                    className="wb-btn-ghost"
                    disabled={exportingBundle}
                    onClick={() => void handleExportBundle()}
                  >
                    <Download size={12} aria-hidden="true" />
                    <span>{tx("manage.rail.exportBundle")}</span>
                  </button>
                )}
                <button
                  type="button"
                  aria-label={tx("common.action.close")}
                  className="bh-keycap-quiet bh-icon-keycap"
                  onClick={handleCloseModal}
                >
                  <X size={13} aria-hidden="true" />
                </button>
              </div>
            </div>

            <div className="manage-inspector-scroll">
              {LazyManageModalContent ? (
                <LazyManageModalContent
                  modalMode={modalMode}
                  locale={locale}
                  modalTitle={modalTitle}
                  inventory={inventory}
                  activeScopeId={activeScopeId}
                  installResetNonce={installResetNonce}
                  bundleResetNonce={bundleResetNonce}
                  bundleExportNote={bundleExportNote}
                  copiedKey={copiedKey}
                  healthTab={healthTab}
                  checkup={checkup}
                  checkupLoading={checkupLoading}
                  checkupError={checkupError}
                  findings={findings}
                  selectedFinding={selectedFinding}
                  backupDisplayPath={backupDisplayPath}
                  panelKeyHandlerRef={panelKeyHandlerRef}
                  onCopy={handleCopyText}
                  onClose={handleCloseModal}
                  onSelectHealthTab={setHealthTab}
                  onSelectFindingId={setSelectedFindingId}
                  onOpenSkillInline={openSkillInline}
                  onCheckupUpdated={(next: CheckupViewResponse) => { setCheckup(next); updateBadge(next); }}
                  onReloadCheckup={() => loadCheckup()}
                  onReloadInventory={(opts?: InventoryReloadOptions) => loadInventory(opts)}
                  onMutated={onMutated}
                  onClearSearch={() => setSearch("")}
                />
              ) : modalChunkError ? (
                <div className="state-panel" role="alert">
                  <p>{locale === "zh-CN" ? "面板加载失败，请重试。" : "Could not load this panel. Please retry."}</p>
                  <button
                    type="button"
                    className="mt-btn"
                    onClick={() => {
                      clearRouteChunkError("manage-modals");
                      retryModalChunk();
                    }}
                  >
                    {tx("common.action.retry")}
                  </button>
                </div>
              ) : (
                <div className="state-panel" role="status">
                  {tx("common.status.loading")}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
});
