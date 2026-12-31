import { useReadEffect } from "../../api/useReadEffect";
import "../../i18n/registerUsage";
import { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowUp, RefreshCw, X } from "lucide-react";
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
import type { UsageCurrency, UsageDashboardResponse, UsageMetricKey, UsageRangeKey } from "../../types/usage";
import { UsageBreakdown, type UsageGroup } from "./UsageBreakdown";
import { UsageHeatmap } from "./UsageHeatmap";
import { UsageLiveStrip } from "./UsageLiveStrip";
import { UsageQuotaStrip } from "./UsageQuotaStrip";
import { UsageSummaryCards } from "./UsageSummaryCards";
import { UsageTables, type UsageDetailTab } from "./UsageTables";
import { UsageTrendChart } from "./UsageTrendChart";
import { DateRangePicker } from "./primitives/DateRangePicker";
import { UsageToastStack, useUsageToasts } from "./primitives/UsageToastStack";
import { CURRENCIES, RANGE_OPTIONS, readUsagePreferences, saveUsagePreference } from "./preferences";
import { formatCount, formatTokens } from "./format";
import { pricingRuleLabel, type RequestPlace } from "./UsageRequests";

const DEFAULT_EXCHANGE_RATES: Record<UsageCurrency, number> = {
  USD: 1,
  CNY: 7.25,
  EUR: 0.92,
  JPY: 152,
};

// Keep the controls for a single visit. Usage records are always fetched again.
export type UsagePlace = {
  range: UsageRangeKey;
  start: string;
  end: string;
  model: string;
  agent: string;
  workspace: string;
  group: UsageGroup;
  metric: UsageMetricKey;
  tab: UsageDetailTab;
  logOffset: number;
  scroll: number;
  request?: RequestPlace;
};

export interface UsageDashboardProps {
  mockState: string | null;
  saved?: UsagePlace;
  onOpenSession: (sessionId: string, place: UsagePlace, turn?: "latest") => void;
}

const LIVE_POLL_INTERVAL_MS = 10_000;

export const UsageDashboard = memo(function UsageDashboard({
  mockState,
  saved,
  onOpenSession,
}: UsageDashboardProps) {
  const locale = useLocale();
  const restoring = useRef(saved);
  const [initialPrefs] = useState(readUsagePreferences);
  const mountNavTokenRef = useRef<number>(getNavToken());
  const { toasts, push: pushToast, dismiss: dismissToast } = useUsageToasts();

  const [syncClickData] = useState<UsageDashboardResponse | null>(() => {
    if (saved || mockState || hasUrlMockStateParam()) return null;
    const initRange = initialPrefs.range;
    return consumeNavHandoffSync<UsageDashboardResponse>(
      `/api/usage?range=${encodeURIComponent(initRange)}&limit=50`,
      mountNavTokenRef.current,
    );
  });

  const [range, updateRange] = useState<UsageRangeKey>(saved?.range ?? initialPrefs.range);
  const [customStart, setCustomStart] = useState<string>(
    () => saved?.start ?? syncClickData?.startDate ?? "",
  );
  const [customEnd, setCustomEnd] = useState<string>(() => saved?.end ?? syncClickData?.endDate ?? "");
  const [agent, setAgent] = useState<string>(saved?.agent ?? "");
  const [model, setModel] = useState<string>(saved?.model ?? "");
  const [workspace, setWorkspace] = useState<string>(saved?.workspace ?? "");
  const [metric, updateMetric] = useState<UsageMetricKey>(saved?.metric ?? initialPrefs.metric ?? "cost");
  const [activeTab, updateTab] = useState<UsageDetailTab>(saved?.tab ?? initialPrefs.tab ?? "logs");
  const [currencyOverride, updateCurrency] = useState<UsageCurrency | null>(initialPrefs.currency ?? null);
  const [logOffset, setLogOffset] = useState<number>(saved?.logOffset ?? 0);
  const [cmdkOpen, setCmdkOpen] = useState<boolean>(false);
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

  const setRange = (next: UsageRangeKey) => {
    updateRange(next);
    saveUsagePreference({ range: next === "custom" ? "7d" : next });
  };
  const setCurrencyOverride = (next: UsageCurrency | null) => {
    updateCurrency(next);
    saveUsagePreference({ currency: next ?? undefined });
  };
  const setMetric = (next: UsageMetricKey) => {
    updateMetric(next);
    saveUsagePreference({ metric: next });
  };
  const setActiveTab = (next: UsageDetailTab) => {
    updateTab(next);
    saveUsagePreference({ tab: next });
  };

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
  const [group, setGroup] = useState<UsageGroup>(saved?.group ?? "model");
  const [drill, setDrill] = useState(0);
  const scope = JSON.stringify([range, effectiveStart, effectiveEnd, agent, model, workspace]);
  const selection = JSON.stringify([scope, logOffset]);
  const toolbar = useRef<HTMLDivElement>(null);
  const filterLine = useRef<HTMLDivElement>(null);
  const backToChart = useCallback(() => {
    toolbar.current?.scrollIntoView({ block: "start" });
    toolbar.current?.querySelector("h1")?.focus({ preventScroll: true });
  }, []);
  const [shown, setShown] = useState(selection);
  const replacing = shown !== selection;

  function openSession(id: string, request?: RequestPlace) {
    const scroll = toolbar.current?.closest(".bh-stage")?.scrollTop ?? 0;
    onOpenSession(
      id,
      {
        range,
        start: customStart,
        end: customEnd,
        model,
        agent,
        workspace,
        metric,
        group,
        logOffset,
        scroll,
        request,
        tab: activeTab,
      },
      request ? undefined : "latest",
    );
  }
  const openLiveSession = (id: string) => openSession(id);

  useLayoutEffect(() => {
    const place = restoring.current;
    const stage = toolbar.current?.closest(".bh-stage");
    if (!place || !data || !stage || replacing) return;
    restoring.current = undefined;
    stage.scrollTop = place.scroll;
    if (!place.request) return;
    // New requests can move the original row. Never select its old position.
    const target =
      stage.querySelector<HTMLElement>(".usg-request-proof button") ??
      stage.querySelector<HTMLElement>('.usg-tablist [aria-selected="true"]');
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "nearest" });
  }, [data, replacing]);

  const inspectRequests = (value: string) => {
    if (group === "model") setModel(value);
    else if (group === "agent") setAgent(value);
    else setWorkspace(value);
    setLogOffset(0);
    updateTab("logs");
    setDrill((n) => n + 1);
  };

  useReadEffect(() => {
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
          setShown(selection);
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
    backToChart();
    pushToast(t("usage.toast.filtersCleared", undefined, locale), { tone: "info" });
  }, [backToChart, locale, pushToast]);

  const zh = locale === "zh-CN";
  const activeFilters = [
    {
      key: "agent",
      label: data?.filterOptions.agents.find((a) => a.id === agent)?.label || agent,
      clear: setAgent,
    },
    { key: "model", label: model, clear: setModel },
    {
      key: "workspace",
      label: data?.filterOptions.workspaces.find((w) => w.id === workspace)?.label || workspace,
      clear: setWorkspace,
    },
  ].filter((f) => f.label);
  const pricing = model && data?.byModel.find((row) => row.model === model)?.pricingMatch;
  const speed = data?.summary?.avgEffectiveTps;
  const avgTokens = data?.summary?.avgTokensPerRequest;
  useLayoutEffect(() => {
    const node = filterLine.current;
    const shell = node?.parentElement;
    if (!node || !shell) return;
    const update = () => shell.style.setProperty("--filter-height", node.offsetHeight + "px");
    update();
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => {
      observer.disconnect();
      shell.style.removeProperty("--filter-height");
    };
  }, [activeFilters.length]);

  const effectiveCurrency: UsageCurrency = currencyOverride ?? data?.currency ?? "USD";
  const exchangeRates = data?.exchangeRates ?? DEFAULT_EXCHANGE_RATES;

  return (
    <div className="usg-shell" data-slot="usage-dashboard">
      <div className="usg-toolbar" ref={toolbar}>
        <div className="usg-toolbar-row">
          <h1 tabIndex={-1}>{zh ? "用量统计" : "Usage"}</h1>
          <div className="usg-toolbar-group">
            <div
              className="usg-pill-group"
              role="group"
              aria-label={t("usage.range.label", undefined, locale)}
            >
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
              startDate={range === "custom" ? customStart : (data?.startDate ?? "")}
              endDate={range === "custom" ? customEnd : (data?.endDate ?? "")}
              locale={locale}
              onApply={handleApplyDateRange}
            />
          </div>

          <div className="usg-toolbar-group">
            <select
              className="usg-select"
              aria-label={t("usage.filter.currencyAria", undefined, locale)}
              value={effectiveCurrency}
              onChange={(e) => setCurrencyOverride(e.target.value as UsageCurrency)}
            >
              {CURRENCIES.map((cur) => (
                <option key={cur} value={cur}>
                  {cur}
                </option>
              ))}
            </select>

            <button type="button" className="usg-sync-btn" disabled={syncing} onClick={handleManualSync}>
              <RefreshCw size={13} className={syncing ? "is-spinning" : undefined} aria-hidden="true" />
              {t(syncing ? "usage.action.syncing" : "usage.action.sync", undefined, locale)}
            </button>
          </div>
        </div>
      </div>
      {activeFilters.length > 0 && (
        <div className="usg-current-filters" ref={filterLine} aria-label={zh ? "当前范围" : "Current scope"}>
          <div className="usg-filter-chips">
            {activeFilters.map(({ key, label, clear }) => (
              <button
                key={key}
                type="button"
                onClick={() => {
                  clear("");
                  setLogOffset(0);
                  if (activeFilters.length === 1) backToChart();
                }}
                aria-label={(zh ? "取消筛选 " : "Clear filter ") + label}
                title={label}
              >
                <span>{label}</span>
                <X size={13} />
              </button>
            ))}
            {activeFilters.length > 1 && (
              <button type="button" onClick={handleResetFilters}>
                {zh ? "清空" : "Clear all"}
              </button>
            )}
          </div>
          {!replacing && (
            <div className="usg-scope-facts">
              {pricing && <span>{pricingRuleLabel(pricing, locale)}</span>}
              {!!avgTokens && (
                <span>
                  {formatTokens(avgTokens)} {zh ? "Token / 请求" : "tokens / request"}
                </span>
              )}
              {speed != null && (
                <span>
                  {zh ? "估算速度 " : "Est. speed "}
                  {speed.toFixed(1)} tok/s
                </span>
              )}
            </div>
          )}
          <button type="button" className="usg-to-chart" onClick={backToChart}>
            <ArrowUp size={14} />
            {zh ? "回到趋势" : "Back to chart"}
          </button>
        </div>
      )}

      {error && (
        <div className="usg-notice is-error" role="alert">
          <span>{data ? `${t("usage.status.stale", undefined, locale)} (${error})` : error}</span>
        </div>
      )}

      {replacing && !error && (
        <span role="status" className="usg-panel-sub">
          {t("usage.status.loading", undefined, locale)}
        </span>
      )}
      {loading && !data ? (
        <div className="usg-panel">
          <div className="usg-empty" role="status">
            {t("usage.status.loading", undefined, locale)}
          </div>
        </div>
      ) : data ? (
        <>
          <div className="usg-results" aria-busy={replacing && !error} inert={replacing}>
            <div className="usg-analysis">
              <UsageSummaryCards
                summary={data.summary}
                locale={locale}
                currency={effectiveCurrency}
                exchangeRates={exchangeRates}
                metric={metric}
                onMetric={setMetric}
                unpriced={data.byModel.some((row) => row.pricingMatch === "unknown" && row.requests > 0)}
              />
              <div className="usg-comparison">
                <UsageTrendChart
                  trends={data.trends}
                  granularity={data.granularity}
                  metric={metric}
                  onRange={handleApplyDateRange}
                  currency={effectiveCurrency}
                  exchangeRates={exchangeRates}
                  locale={locale}
                />
                <UsageBreakdown
                  data={data}
                  group={group}
                  onGroup={setGroup}
                  onAgent={() => setGroup("agent")}
                  metric={metric}
                  currency={effectiveCurrency}
                  rates={exchangeRates}
                  locale={locale}
                  disabled={!!error || replacing}
                  onInspect={inspectRequests}
                />
              </div>
            </div>
            <UsageTables
              saved={restoring.current?.request}
              inspectSequence={!replacing && !error ? drill : undefined}
              queryKey={scope}
              activeTab={activeTab}
              onChangeTab={setActiveTab}
              data={data}
              live={
                <>
                  <UsageLiveStrip
                    liveSummary={data.liveSummary}
                    liveSessions={data.liveSessions}
                    currency={effectiveCurrency}
                    exchangeRates={exchangeRates}
                    locale={locale}
                    onOpenSession={openLiveSession}
                  />
                  <UsageQuotaStrip
                    quotas={data.quotas}
                    activeBlock={data.activeBlock}
                    currency={effectiveCurrency}
                    exchangeRates={exchangeRates}
                    locale={locale}
                  />
                </>
              }
              calendar={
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
                  onApplyDateRange={(from, until) => {
                    handleApplyDateRange(from, until);
                    updateTab("logs");
                    backToChart();
                  }}
                />
              }
              currency={effectiveCurrency}
              mockState={mockState}
              locale={locale}
              onOpenSession={openSession}
              onPageOffsetChange={setLogOffset}
              onPricingSaved={() => {
                setCurrencyOverride(null);
                setReloadTick((n) => n + 1);
              }}
            />
          </div>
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
                onOpenSession={openLiveSession}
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
