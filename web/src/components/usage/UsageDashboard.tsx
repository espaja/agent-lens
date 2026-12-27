import "../../i18n/registerUsage";
import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Command, RefreshCw } from "lucide-react";
import {
  consumeNavHandoff,
  consumeNavHandoffSync,
  getNavToken,
  hasUrlMockStateParam,
} from "../../api/bootFetch";
import { ApiError } from "../../api/client";
import { fetchUsageDashboard } from "../../api/usageClient";
import { t, useLocale } from "../../i18n/locale";
import { notifyRouteSettled, useRouteChunkState } from "../../routeRegistry";
import type {
  UsageCurrency,
  UsageDashboardResponse,
  UsageLogItem,
  UsageMetricKey,
  UsageRangeKey,
} from "../../types/usage";
import { UsageHeatmap } from "./UsageHeatmap";
import { UsageLiveStrip } from "./UsageLiveStrip";
import { UsageQuotaStrip } from "./UsageQuotaStrip";
import { UsageSummaryCards } from "./UsageSummaryCards";
import { UsageTables, type UsageDetailTab } from "./UsageTables";
import { UsageTrendChart } from "./UsageTrendChart";
import { DateRangePicker } from "./primitives/DateRangePicker";
import { UsageToastStack, useUsageToasts } from "./primitives/UsageToastStack";
import { formatCount } from "./format";

const DEFAULT_EXCHANGE_RATES: Record<UsageCurrency, number> = {
  USD: 1,
  CNY: 7.25,
  EUR: 0.92,
  JPY: 152,
};

export interface UsageDashboardProps {
  mockState: string | null;
  onOpenSession: (sessionId: string) => void;
}

const RANGE_OPTIONS: readonly UsageRangeKey[] = ["today", "24h", "7d", "14d", "30d", "all"];
const PREFS_STORAGE_KEY = "backread-usage-prefs-v1";
const LIVE_POLL_INTERVAL_MS = 10_000;

interface StoredPrefs {
  range?: UsageRangeKey;
  metric?: UsageMetricKey;
  tab?: UsageDetailTab;
  currency?: UsageCurrency;
}

function readStoredPrefs(): StoredPrefs {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage?.getItem(PREFS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as StoredPrefs;
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (err) {
    if (typeof document !== "undefined") {
      document.documentElement.dataset.usagePrefsFallback =
        err instanceof Error ? err.name : "storage_unavailable";
    }
    return {};
  }
}

export const UsageDashboard = memo(function UsageDashboard({ mockState, onOpenSession }: UsageDashboardProps) {
  const locale = useLocale();
  const initialPrefs = useRef<StoredPrefs>(readStoredPrefs()).current;
  const mountNavTokenRef = useRef<number>(getNavToken());
  const { toasts, push: pushToast, dismiss: dismissToast } = useUsageToasts();

  const [syncClickData] = useState<UsageDashboardResponse | null>(() => {
    if (mockState || hasUrlMockStateParam()) return null;
    const initRange = initialPrefs.range ?? "7d";
    return consumeNavHandoffSync<UsageDashboardResponse>(
      `/api/usage?range=${encodeURIComponent(initRange)}&limit=50`,
      mountNavTokenRef.current,
    );
  });

  const [range, setRange] = useState<UsageRangeKey>(initialPrefs.range ?? "7d");
  const [customStart, setCustomStart] = useState<string>(() => syncClickData?.startDate ?? "");
  const [customEnd, setCustomEnd] = useState<string>(() => syncClickData?.endDate ?? "");
  const [agent, setAgent] = useState<string>("");
  const [model, setModel] = useState<string>("");
  const [workspace, setWorkspace] = useState<string>("");
  const [metric, setMetric] = useState<UsageMetricKey>(initialPrefs.metric ?? "cost");
  const [activeTab, setActiveTab] = useState<UsageDetailTab>(initialPrefs.tab ?? "models");
  const [currencyOverride, setCurrencyOverride] = useState<UsageCurrency | null>(initialPrefs.currency ?? null);
  const [logOffset, setLogOffset] = useState<number>(0);
  const [selectedLog, setSelectedLog] = useState<UsageLogItem | null>(null);
  const [cmdkOpen, setCmdkOpen] = useState<boolean>(false);
  const {
    Component: LazyRequestDetailDrawer,
    error: drawerChunkError,
    retry: retryDrawerChunk,
  } = useRouteChunkState(selectedLog ? "usage-drawer" : null);
  const {
    Component: LazyUsageCommandPalette,
    error: cmdkChunkError,
    retry: retryCmdkChunk,
  } = useRouteChunkState(cmdkOpen ? "usage-cmdk" : null);

  const [data, setData] = useState<UsageDashboardResponse | null>(syncClickData);
  const [loading, setLoading] = useState<boolean>(() => !syncClickData);
  const [syncing, setSyncing] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState<number>(0);
  const skipInitialFetchRef = useRef<boolean>(Boolean(syncClickData));
  const forceRefreshNextRef = useRef<boolean>(false);
  const announceSyncToastRef = useRef<boolean>(false);

  useEffect(() => {
    try {
      const next: StoredPrefs = {
        range: range === "custom" ? "7d" : range,
        metric,
        tab: activeTab,
        currency: currencyOverride ?? undefined,
      };
      window.localStorage?.setItem(PREFS_STORAGE_KEY, JSON.stringify(next));
    } catch (err) {
      if (typeof document !== "undefined") {
        document.documentElement.dataset.usagePrefsFallback =
          err instanceof Error ? err.name : "storage_unavailable";
      }
    }
  }, [range, metric, activeTab, currencyOverride]);

  // Global ⌘K / Ctrl+K shortcut to open the cmdk command palette
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCmdkOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const effectiveStart = range === "custom" ? customStart : "";
  const effectiveEnd = range === "custom" ? customEnd : "";

  useLayoutEffect(() => {
    const controller = new AbortController();
    let pollTimer: number | undefined;
    let visibilityListener: (() => void) | null = null;
    const shouldForce = forceRefreshNextRef.current;
    const wantToast = announceSyncToastRef.current;
    forceRefreshNextRef.current = false;
    announceSyncToastRef.current = false;
    if (shouldForce) setSyncing(true);
    else if (!data) setLoading(true);

    const scheduleNextPoll = () => {
      if (controller.signal.aborted || mockState) return;
      pollTimer = window.setTimeout(() => {
        if (controller.signal.aborted) return;
        if (!document.hidden) {
          setReloadTick((n) => n + 1);
        } else {
          visibilityListener = () => {
            if (!document.hidden && !controller.signal.aborted) {
              if (visibilityListener) {
                document.removeEventListener("visibilitychange", visibilityListener);
                visibilityListener = null;
              }
              setReloadTick((n) => n + 1);
            }
          };
          document.addEventListener("visibilitychange", visibilityListener);
        }
      }, LIVE_POLL_INTERVAL_MS);
    };

    if (skipInitialFetchRef.current) {
      skipInitialFetchRef.current = false;
      notifyRouteSettled();
      scheduleNextPoll();
      return () => {
        controller.abort();
        if (pollTimer !== undefined) window.clearTimeout(pollTimer);
        if (visibilityListener) document.removeEventListener("visibilitychange", visibilityListener);
      };
    }

    const canUseClickHandoff =
      reloadTick === 0 &&
      !shouldForce &&
      !effectiveStart &&
      !effectiveEnd &&
      !agent &&
      !model &&
      !workspace &&
      logOffset === 0 &&
      !mockState &&
      !hasUrlMockStateParam();

    const initialUsageUrl = `/api/usage?range=${encodeURIComponent(range)}&limit=50`;
    const reqPromise: Promise<UsageDashboardResponse> = canUseClickHandoff
      ? consumeNavHandoff<UsageDashboardResponse>(
          initialUsageUrl,
          controller.signal,
          mountNavTokenRef.current,
        ).then(
          (handed) =>
            handed ??
            fetchUsageDashboard(
              {
                range,
                start: effectiveStart || undefined,
                end: effectiveEnd || undefined,
                agent: agent || undefined,
                model: model || undefined,
                workspace: workspace || undefined,
                limit: 50,
                offset: logOffset,
                refresh: shouldForce,
                mockState,
              },
              controller.signal,
            ),
        )
      : fetchUsageDashboard(
          {
            range,
            start: effectiveStart || undefined,
            end: effectiveEnd || undefined,
            agent: agent || undefined,
            model: model || undefined,
            workspace: workspace || undefined,
            limit: 50,
            offset: logOffset,
            refresh: shouldForce,
            mockState,
          },
          controller.signal,
        );

    reqPromise
      .then((res) => {
        if (!controller.signal.aborted) {
          setData(res);
          setError(null);
          setLoading(false);
          setSyncing(false);
          notifyRouteSettled();
          if (!customStart) setCustomStart(res.startDate);
          if (!customEnd) setCustomEnd(res.endDate);
          if (wantToast) {
            pushToast(t("usage.toast.synced", undefined, locale), {
              detail: t(
                "usage.status.meta",
                {
                  events: formatCount(res.cacheStats.totalEvents),
                  files: formatCount(res.cacheStats.filesTotal),
                  ms: Math.round(res.cacheStats.scanMs),
                },
                locale,
              ),
              tone: "success",
            });
          }
        }
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          const isStale404 = err instanceof ApiError && err.status === 404;
          const msg = isStale404
            ? t("usage.status.staleServer", undefined, locale)
            : err instanceof Error
              ? err.message
              : t("usage.status.error", undefined, locale);
          setError(msg);
          setLoading(false);
          setSyncing(false);
          if (wantToast) {
            pushToast(t("usage.status.error", undefined, locale), { detail: msg, tone: "error" });
          }
        }
      })
      .finally(() => {
        scheduleNextPoll();
      });

    return () => {
      controller.abort();
      if (pollTimer !== undefined) window.clearTimeout(pollTimer);
      if (visibilityListener) document.removeEventListener("visibilitychange", visibilityListener);
    };
  }, [range, effectiveStart, effectiveEnd, agent, model, workspace, logOffset, mockState, reloadTick]);

  const handleManualSync = useCallback(() => {
    forceRefreshNextRef.current = true;
    announceSyncToastRef.current = true;
    setReloadTick((n) => n + 1);
  }, []);

  const handleApplyDateRange = useCallback(
    (startDate: string, endDate: string) => {
      setCustomStart(startDate);
      setCustomEnd(endDate);
      setRange("custom");
      setLogOffset(0);
      pushToast(t("usage.toast.rangeApplied", undefined, locale), {
        detail: startDate === endDate ? startDate : `${startDate} → ${endDate}`,
        tone: "info",
      });
    },
    [locale, pushToast],
  );

  const handleResetFilters = useCallback(() => {
    setAgent("");
    setModel("");
    setWorkspace("");
    setLogOffset(0);
    pushToast(t("usage.toast.filtersCleared", undefined, locale), { tone: "info" });
  }, [locale, pushToast]);

  const effectiveCurrency: UsageCurrency = currencyOverride ?? data?.currency ?? "USD";
  const exchangeRates = data?.exchangeRates ?? DEFAULT_EXCHANGE_RATES;

  return (
    <div className="usg-shell" data-slot="usage-dashboard">
      {/* Unified Top Control & Filter Bar */}
      <div className="usg-toolbar">
        <div className="usg-toolbar-row">
          <div className="usg-toolbar-group">
            <div className="usg-pill-group" role="group" aria-label={t("usage.range.7d", undefined, locale)}>
              {RANGE_OPTIONS.map((rk) => (
                <button
                  key={rk}
                  type="button"
                  className="usg-pill-btn"
                  aria-pressed={range === rk}
                  onClick={() => {
                    setRange(rk);
                    setLogOffset(0);
                  }}
                >
                  {t(`usage.range.${rk}`, undefined, locale)}
                </button>
              ))}
            </div>

            <DateRangePicker
              startDate={range === "custom" ? customStart : data?.startDate ?? ""}
              endDate={range === "custom" ? customEnd : data?.endDate ?? ""}
              locale={locale}
              onApply={handleApplyDateRange}
            />
          </div>

          <div className="usg-toolbar-group">
            <button
              type="button"
              className="usg-sync-btn usg-cmdk-trigger"
              data-slot="usage-cmdk-trigger"
              onClick={() => setCmdkOpen(true)}
            >
              <Command size={12} aria-hidden="true" />
              <span>{t("usage.cmdk.trigger", undefined, locale)}</span>
              <kbd className="usg-kbd">⌘K</kbd>
            </button>

            <select
              className="usg-select"
              aria-label={t("usage.filter.currencyAria", undefined, locale)}
              value={effectiveCurrency}
              onChange={(e) => setCurrencyOverride(e.target.value as UsageCurrency)}
            >
              {(["USD", "CNY", "EUR", "JPY"] as const).map((cur) => (
                <option key={cur} value={cur}>
                  {cur}
                </option>
              ))}
            </select>

            <button
              type="button"
              className="usg-sync-btn"
              disabled={syncing}
              onClick={handleManualSync}
            >
              <RefreshCw size={13} className={syncing ? "is-spinning" : undefined} aria-hidden="true" />
              {t(syncing ? "usage.action.syncing" : "usage.action.sync", undefined, locale)}
            </button>
          </div>
        </div>

        <div className="usg-toolbar-row">
          <div className="usg-toolbar-group">
            <div className="usg-pill-group" role="group" aria-label={t("usage.filter.allAgents", undefined, locale)}>
              <button
                type="button"
                className="usg-pill-btn"
                aria-pressed={agent === ""}
                onClick={() => {
                  setAgent("");
                  setLogOffset(0);
                }}
              >
                {t("usage.filter.allAgents", undefined, locale)}
              </button>
              {(data?.filterOptions.agents ?? [
                { id: "antigravity", label: "Antigravity" },
                { id: "claude", label: "Claude Code" },
                { id: "codex", label: "Codex" },
                { id: "pi", label: "Pi" },
              ]).map((ag) => (
                <button
                  key={ag.id}
                  type="button"
                  className="usg-pill-btn"
                  aria-pressed={agent === ag.id}
                  onClick={() => {
                    setAgent((prev) => (prev === ag.id ? "" : ag.id));
                    setLogOffset(0);
                  }}
                >
                  {ag.label}
                </button>
              ))}
            </div>

            <select
              className="usg-select"
              aria-label={t("usage.filter.modelAria", undefined, locale)}
              value={model}
              onChange={(e) => {
                setModel(e.target.value);
                setLogOffset(0);
              }}
            >
              <option value="">{t("usage.filter.allModels", undefined, locale)}</option>
              {(data?.filterOptions.models ?? []).map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>

            <select
              className="usg-select"
              aria-label={t("usage.filter.workspaceAria", undefined, locale)}
              value={workspace}
              onChange={(e) => {
                setWorkspace(e.target.value);
                setLogOffset(0);
              }}
            >
              <option value="">{t("usage.filter.allWorkspaces", undefined, locale)}</option>
              {(data?.filterOptions.workspaces ?? []).map((ws) => (
                <option key={ws.id} value={ws.id}>
                  {ws.label}
                </option>
              ))}
            </select>
          </div>

          {data && (
            <span className="usg-sync-meta">
              {t(
                "usage.status.meta",
                {
                  events: formatCount(data.cacheStats.totalEvents),
                  files: formatCount(data.cacheStats.filesTotal),
                  ms: Math.round(data.cacheStats.scanMs),
                },
                locale,
              )}
            </span>
          )}
        </div>
      </div>

      {error && (
        <div className="usg-notice is-error" role="alert">
          <span>{data ? `${t("usage.status.stale", undefined, locale)} (${error})` : error}</span>
        </div>
      )}

      {loading && !data ? (
        <div className="usg-panel">
          <div className="usg-empty" role="status">
            {t("usage.status.loading", undefined, locale)}
          </div>
        </div>
      ) : data ? (
        <>
          <UsageLiveStrip
            liveSummary={data.liveSummary}
            liveSessions={data.liveSessions}
            currency={effectiveCurrency}
            exchangeRates={exchangeRates}
            locale={locale}
            onOpenSession={onOpenSession}
          />

          <UsageSummaryCards
            summary={data.summary}
            currency={effectiveCurrency}
            exchangeRates={exchangeRates}
            locale={locale}
          />

          <UsageQuotaStrip
            quotas={data.quotas}
            activeBlock={data.activeBlock}
            currency={effectiveCurrency}
            exchangeRates={exchangeRates}
            locale={locale}
          />

          <UsageTrendChart
            trends={data.trends}
            granularity={data.granularity}
            metric={metric}
            onChangeMetric={setMetric}
            currency={effectiveCurrency}
            exchangeRates={exchangeRates}
            locale={locale}
          />

          <UsageHeatmap
            cells={data.heatmap}
            metric={metric}
            currency={effectiveCurrency}
            exchangeRates={exchangeRates}
            agentFilter={agent}
            modelFilter={model}
            workspaceFilter={workspace}
            mockState={mockState}
            locale={locale}
            onApplyDateRange={handleApplyDateRange}
          />

          <UsageTables
            activeTab={activeTab}
            onChangeTab={setActiveTab}
            byModel={data.byModel}
            byAgent={data.byAgent}
            byWorkspace={data.byWorkspace}
            blocks={data.blocks}
            logs={data.logs}
            pricingCatalog={data.pricingCatalog}
            currency={effectiveCurrency}
            exchangeRates={exchangeRates}
            mockState={mockState}
            locale={locale}
            onSelectModelFilter={(m) => {
              setModel((prev) => (prev === m ? "" : m));
              setLogOffset(0);
            }}
            onSelectAgentFilter={(a) => {
              setAgent((prev) => (prev === a ? "" : a));
              setLogOffset(0);
            }}
            onSelectWorkspaceFilter={(w) => {
              setWorkspace((prev) => (prev === w ? "" : w));
              setLogOffset(0);
            }}
            onSelectLog={setSelectedLog}
            onPageOffsetChange={setLogOffset}
            onPricingSaved={(action) => {
              setCurrencyOverride(null);
              setReloadTick((n) => n + 1);
              pushToast(
                t(action === "reset" ? "usage.pricing.resetDone" : "usage.pricing.saved", undefined, locale),
                { tone: "success" },
              );
            }}
          />

          {selectedLog &&
            (LazyRequestDetailDrawer ? (
              <LazyRequestDetailDrawer
                item={selectedLog}
                currency={effectiveCurrency}
                exchangeRates={exchangeRates}
                locale={locale}
                onClose={() => setSelectedLog(null)}
                onOpenSession={onOpenSession}
              />
            ) : drawerChunkError ? (
              <div role="alert" className="usg-notice">
                <span>{t("usage.status.error", undefined, locale)}</span>
                <button type="button" className="usg-sync-btn" onClick={retryDrawerChunk}>
                  {t("common.action.retry", undefined, locale)}
                </button>
              </div>
            ) : null)}

          {cmdkOpen &&
            (LazyUsageCommandPalette ? (
              <LazyUsageCommandPalette
                open={cmdkOpen}
                onClose={() => setCmdkOpen(false)}
                locale={locale}
                liveSessions={data.liveSessions ?? []}
                models={data.filterOptions.models}
                workspaces={data.filterOptions.workspaces}
                currency={effectiveCurrency}
                exchangeRates={exchangeRates}
                onSelectRange={(rk: UsageRangeKey) => {
                  setRange(rk);
                  setLogOffset(0);
                }}
                onSelectAgent={(ag: string) => {
                  setAgent(ag);
                  setLogOffset(0);
                }}
                onSelectModel={(m: string) => {
                  setModel(m);
                  setLogOffset(0);
                }}
                onSelectWorkspace={(wsId: string) => {
                  setWorkspace(wsId);
                  setLogOffset(0);
                }}
                onSelectMetric={setMetric}
                onSelectCurrency={setCurrencyOverride}
                onSync={handleManualSync}
                onResetFilters={handleResetFilters}
                onOpenSession={onOpenSession}
              />
            ) : cmdkChunkError ? (
              <div role="alert" className="usg-notice">
                <span>{t("usage.status.error", undefined, locale)}</span>
                <button type="button" className="usg-sync-btn" onClick={retryCmdkChunk}>
                  {t("common.action.retry", undefined, locale)}
                </button>
              </div>
            ) : null)}
        </>
      ) : null}

      <UsageToastStack toasts={toasts} onDismiss={dismissToast} />
    </div>
  );
});
