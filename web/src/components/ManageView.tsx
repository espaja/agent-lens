import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type PointerEvent,
} from "react";
import { Download, RefreshCw, ShieldAlert, X } from "lucide-react";
import {
  exportSkillBundle,
  fetchManageInventory,
  getCachedManageInventory,
  isAbsoluteLocalPath,
  prefetchFilePreview,
} from "../api/client";
import { t, useLocale } from "../i18n/locale";
import type {
  ManageIntent,
  ManageInventoryResponse,
  SkillUpdateCheck,
} from "../types/lens";
import { normalizeManageError, sanitizeServerMessage } from "../utils/errorMessages";
import { BundleImportPanel } from "./manage/BundleImportPanel";
import { HealthDetailPanel } from "./manage/HealthDetailPanel";
import {
  downloadJsonBundle,
  formatFindingPlainCopy,
} from "./manage/manageFormatters";
import { ManagePatchbay } from "./manage/ManagePatchbay";
import { SkillInstallWizard } from "./manage/SkillInstallWizard";
import type { ActivePanelKeyHandler, InventoryReloadOptions } from "./manage/types";
import { useClipboardCopy } from "./manage/useClipboardCopy";
import { useRovingTabs } from "./ui/useRovingTabs";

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

export function ManageView({
  active,
  escapeSuppressed = false,
  refreshTick = 0,
  intent,
  onConsumeIntent,
  onMutated,
}: ManageViewProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);

  const initInv = useMemo(() => getCachedManageInventory(), []);
  const [inventory, setInventory] = useState<ManageInventoryResponse | null>(initInv);
  const [loading, setLoading] = useState(() => !initInv);
  const [error, setError] = useState<string | null>(null);

  const [activeScopeId, setActiveScopeId] = useState<string>(() =>
    resolveDefaultScopeId(initInv),
  );
  const scopePinnedRef = useRef<boolean>(Boolean(initInv));
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const [modalMode, setModalMode] = useState<ManageModalMode>("none");
  const [search, setSearch] = useState("");
  const [selectedFindingId, setSelectedFindingId] = useState(
    () => initInv?.auditFindings?.[0]?.id || "",
  );
  const findingTabIds = useMemo(
    () => (inventory?.auditFindings ?? []).map((f) => f.id),
    [inventory?.auditFindings],
  );
  const activeFindingTabId = useMemo(() => {
    const list = inventory?.auditFindings ?? [];
    if (list.length === 0) return null;
    return list.find((f) => f.id === selectedFindingId)?.id ?? list[0].id;
  }, [inventory?.auditFindings, selectedFindingId]);
  const findingTabs = useRovingTabs<string>({
    tabs: findingTabIds,
    activeTab: activeFindingTabId,
    onSelect: setSelectedFindingId,
    idPrefix: "wb-findings",
  });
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

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      inventoryReqSeqRef.current += 1;
    };
  }, []);

  const loadInventory = useCallback(async (opts?: InventoryReloadOptions) => {
    if (!mountedRef.current) return;
    const seq = ++inventoryReqSeqRef.current;
    const hasCached = Boolean(getCachedManageInventory());
    if (!hasCached) setLoading(true);
    setError(null);
    try {
      const data = await fetchManageInventory();
      if (seq !== inventoryReqSeqRef.current || !mountedRef.current) return;
      setInventory(data);
      if (!data.usageTelemetry) {
        void fetchManageInventory(undefined, true).then(full => {
          if (seq === inventoryReqSeqRef.current && mountedRef.current) setInventory(full);
        }).catch(() => {
          if (seq === inventoryReqSeqRef.current) document.documentElement.dataset.usageUnavailable = "true";
        });
      }
      if (!scopePinnedRef.current) {
        scopePinnedRef.current = true;
        setActiveScopeId(resolveDefaultScopeId(data));
      }
      if (opts?.selectSkillSlug && !opts?.preserveRightMode) {
        const ms = data.skills.find((s) => s.slug === opts.selectSkillSlug);
        if (ms) setExpandedKey(`skill:${ms.id}`);
      }
      if (opts?.selectRulePath && !opts?.preserveRightMode) {
        const mr = data.rules.find((r) => r.path === opts.selectRulePath);
        if (mr) setExpandedKey(`rule:${mr.id}`);
      }
      setSelectedFindingId((p) => resolveNext(data.auditFindings, p));
    } catch (err: unknown) {
      if (seq === inventoryReqSeqRef.current && mountedRef.current && !hasCached) {
        setError(normalizeManageError(err, t("manage.rail.loadErrorFallback")));
      }
    } finally {
      if (seq === inventoryReqSeqRef.current && mountedRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadInventory();
  }, [loadInventory]);

  useEffect(() => {
    if (refreshTick !== prevTickRef.current) {
      prevTickRef.current = refreshTick;
      void loadInventory({ preserveRightMode: true });
    }
  }, [refreshTick, loadInventory]);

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
      setModalMode("install");
      setInstallResetNonce((n) => n + 1);
    } else if (intent.openBundle) {
      setModalMode("bundle");
      setBundleResetNonce((n) => n + 1);
    } else if (intent.tab === "health" || intent.targetFindingId) {
      if (intent.targetFindingId) {
        const f = inventory.auditFindings.find((x) => x.id === intent.targetFindingId);
        if (f) setSelectedFindingId(f.id);
      }
      setModalMode("health");
    } else {
      setModalMode("none");
    }

    if (intent.targetPath) {
      const rule = inventory.rules.find((r) => r.path === intent.targetPath);
      if (rule) {
        if (rule.scope === "workspace" && rule.workspaceId) {
          scopePinnedRef.current = true;
          setActiveScopeId(rule.workspaceId);
        }
        setExpandedKey(`rule:${rule.id}`);
      } else {
        const hk = (inventory.hooks || []).find(
          (h) => h.filePath === intent.targetPath || h.displayPath === intent.targetPath,
        );
        if (hk) {
          if (hk.scope === "workspace" && hk.workspaceId) {
            scopePinnedRef.current = true;
            setActiveScopeId(hk.workspaceId);
          }
          setExpandedKey(`hook:${hk.id}`);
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

  const workspaces = inventory.workspaces || [];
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
          onReloadInventory={loadInventory}
          onMutated={onMutated}
          onOpenInstall={() => {
            setModalMode("install");
            setInstallResetNonce((n) => n + 1);
          }}
          onOpenBundle={() => {
            setBundleExportNote(null);
            setModalMode("bundle");
            setBundleResetNonce((n) => n + 1);
          }}
          onOpenHealth={() => {
            setModalMode("health");
          }}
        />
      </div>

      {modalMode !== "none" && (
        <div
          className="wb-modal-backdrop"
          onClick={handleCloseModal}
          role="presentation"
        >
          <div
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
              {modalMode === "bundle" && bundleExportNote && (
                <div className="manage-feedback-banner" role="status">
                  <span>{bundleExportNote}</span>
                </div>
              )}

              {modalMode === "install" && (
                <SkillInstallWizard
                  workspaces={workspaces}
                  agentCapabilities={inventory.agentCapabilities}
                  storeDisplayPath={inventory.storeDisplayPath}
                  workspaceFilter={activeScopeId === "global" ? "all" : activeScopeId}
                  resetNonce={installResetNonce}
                  copiedKey={copiedKey}
                  onCopy={handleCopyText}
                  onClose={handleCloseModal}
                  onManageInstalledSkill={(slug) => {
                    const sk = inventory.skills.find((s) => s.slug === slug);
                    if (sk) openSkillInline(sk.id);
                    else handleCloseModal();
                  }}
                  onReloadInventory={loadInventory}
                  onMutated={onMutated}
                  panelKeyHandlerRef={panelKeyHandlerRef}
                />
              )}

              {modalMode === "bundle" && (
                <BundleImportPanel
                  skills={inventory.skills}
                  resetNonce={bundleResetNonce}
                  copiedKey={copiedKey}
                  onCopy={handleCopyText}
                  onClose={handleCloseModal}
                  onJumpToSkill={openSkillInline}
                  onReloadInventory={loadInventory}
                  onMutated={onMutated}
                  panelKeyHandlerRef={panelKeyHandlerRef}
                />
              )}

              {modalMode === "health" && (
                <>
                  {findings.length > 1 && (
                    <div className="wb-finding-pills" {...findingTabs.tablistProps}>
                      {findings.map((f) => {
                        const plain = formatFindingPlainCopy(f);
                        const isSel = selectedFinding?.id === f.id;
                        return (
                          <button
                            key={f.id}
                            type="button"
                            {...findingTabs.getTabProps(f.id)}
                            data-finding-id={f.id}
                            className={`wb-filter-pill${isSel ? " is-active" : ""}`}
                            onClick={() => setSelectedFindingId(f.id)}
                          >
                            <span>{plain.displayTitle}</span>
                          </button>
                        );
                      })}
                    </div>
                  )}
                  <div
                    {...(findings.length > 1 && selectedFinding
                      ? findingTabs.getPanelProps(selectedFinding.id)
                      : {})}
                  >
                    <HealthDetailPanel
                      selectedFinding={selectedFinding}
                      allFindings={findings}
                      search=""
                      backupDisplayPath={backupDisplayPath}
                      copiedKey={copiedKey}
                      onCopy={handleCopyText}
                      onClearSearch={() => setSearch("")}
                      onReloadInventory={loadInventory}
                      onMutated={onMutated}
                      panelKeyHandlerRef={panelKeyHandlerRef}
                    />
                  </div>
                </>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
