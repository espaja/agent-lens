import { useEffect, useMemo, useState, type MouseEvent } from "react";
import { Calendar, Filter, X } from "lucide-react";
import { fetchUsageDayDrilldown } from "../../api/usageClient";
import { t, type Locale } from "../../i18n/locale";
import type {
  UsageCurrency,
  UsageDayDrilldownResponse,
  UsageHeatmapCell,
  UsageMetricKey,
} from "../../types/usage";
import { formatCount, formatCurrency, formatTokens } from "./format";

export interface UsageHeatmapProps {
  cells: UsageHeatmapCell[];
  metric: UsageMetricKey;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  agentFilter: string;
  modelFilter: string;
  workspaceFilter: string;
  mockState: string | null;
  locale: Locale;
  onApplyDateRange: (startDate: string, endDate: string) => void;
}

function metricValue(cell: UsageHeatmapCell, metric: UsageMetricKey): number {
  if (metric === "cost") return cell.costUsd;
  if (metric === "requests") return cell.requests;
  return cell.totalTokens;
}

function computeLevel(val: number, maxVal: number): 0 | 1 | 2 | 3 | 4 {
  if (val <= 0 || maxVal <= 0) return 0;
  const ratio = val / maxVal;
  if (ratio <= 0.18) return 1;
  if (ratio <= 0.42) return 2;
  if (ratio <= 0.72) return 3;
  return 4;
}

export function UsageHeatmap({
  cells,
  metric,
  currency,
  exchangeRates,
  agentFilter,
  modelFilter,
  workspaceFilter,
  mockState,
  locale,
  onApplyDateRange,
}: UsageHeatmapProps) {
  const [hovered, setHovered] = useState<UsageHeatmapCell | null>(null);
  const [selection, setSelection] = useState<{ start: string; end: string } | null>(null);
  const [drilldown, setDrilldown] = useState<UsageDayDrilldownResponse | null>(null);
  const [drillLoading, setDrillLoading] = useState(false);
  const [drillError, setDrillError] = useState<string | null>(null);

  const maxVal = useMemo(() => {
    let best = 0;
    for (const c of cells) {
      const v = metricValue(c, metric);
      if (v > best) best = v;
    }
    return best;
  }, [cells, metric]);

  const monthLabels = useMemo(() => {
    const labels: Array<{ col: number; label: string }> = [];
    let lastMonth = "";
    const totalCols = Math.ceil(cells.length / 7);
    for (let col = 0; col < totalCols; col++) {
      const cell = cells[col * 7];
      if (!cell) continue;
      const mo = cell.date.slice(0, 7);
      if (mo !== lastMonth) {
        lastMonth = mo;
        labels.push({ col, label: cell.date.slice(5, 7) });
      }
    }
    return { labels, totalCols };
  }, [cells]);

  useEffect(() => {
    if (!selection) {
      setDrilldown(null);
      setDrillError(null);
      return;
    }
    const controller = new AbortController();
    setDrillLoading(true);
    setDrillError(null);
    fetchUsageDayDrilldown(
      {
        startDate: selection.start,
        endDate: selection.end,
        agent: agentFilter,
        model: modelFilter,
        workspace: workspaceFilter,
        mockState,
      },
      controller.signal,
    )
      .then((res) => {
        if (!controller.signal.aborted) {
          setDrilldown(res);
          setDrillLoading(false);
        }
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          setDrillError(err instanceof Error ? err.message : "drilldown_failed");
          setDrillLoading(false);
        }
      });
    return () => controller.abort();
  }, [selection, agentFilter, modelFilter, workspaceFilter, mockState]);

  useEffect(() => {
    if (!selection) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setSelection(null);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selection]);

  const handleCellClick = (cell: UsageHeatmapCell, e: MouseEvent<HTMLButtonElement>) => {
    if (e.shiftKey && selection) {
      const [a, b] = selection.start <= cell.date ? [selection.start, cell.date] : [cell.date, selection.start];
      setSelection({ start: a, end: b });
      return;
    }
    if (selection && selection.start === cell.date && selection.end === cell.date) {
      setSelection(null);
      return;
    }
    setSelection({ start: cell.date, end: cell.date });
  };

  const weekdayLabels = locale === "zh-CN" ? ["日", "一", "二", "三", "四", "五", "六"] : ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

  const drillMax = useMemo(() => {
    if (!drilldown) return 0;
    let best = 0;
    for (const item of drilldown.trends) {
      const v = metric === "cost" ? item.costUsd : metric === "requests" ? item.requests : item.totalTokens;
      if (v > best) best = v;
    }
    return best;
  }, [drilldown, metric]);

  return (
    <section className="usg-panel" data-slot="usage-heatmap">
      <div className="usg-panel-head">
        <div className="usg-panel-title-wrap">
          <h2 className="usg-panel-title">
            <Calendar size={14} aria-hidden="true" /> {t("usage.heatmap.title", undefined, locale)}
          </h2>
          <p className="usg-panel-sub">{t("usage.heatmap.subtitle", undefined, locale)}</p>
        </div>
        <div className="usg-heat-hover-readout">
          {hovered ? (
            <span>
              {hovered.date} · {formatCurrency(hovered.costUsd, currency, exchangeRates)} ·{" "}
              {formatTokens(hovered.totalTokens)} tok · {formatCount(hovered.requests)}{" "}
              {t("usage.trend.metricRequests", undefined, locale)}
            </span>
          ) : (
            <span>{t("usage.heatmap.hoverHint", undefined, locale)}</span>
          )}
        </div>
      </div>

      <div className="usg-heatmap-scroll">
        <div className="usg-heatmap-inner">
          <div className="usg-heatmap-months" aria-hidden="true">
            {Array.from({ length: monthLabels.totalCols }, (_, colIdx) => {
              const hit = monthLabels.labels.find((m) => m.col === colIdx);
              return <span key={colIdx}>{hit ? hit.label : ""}</span>;
            })}
          </div>
          <div className="usg-heatmap-body">
            <div className="usg-heatmap-days" aria-hidden="true">
              {weekdayLabels.map((lbl, idx) => (
                <span key={lbl}>{idx % 2 === 1 ? lbl : ""}</span>
              ))}
            </div>
            <div className="usg-heatmap-grid" role="grid" aria-label={t("usage.heatmap.title", undefined, locale)}>
              {cells.map((cell) => {
                const lvl = computeLevel(metricValue(cell, metric), maxVal);
                const isSelected = Boolean(
                  selection && (cell.date === selection.start || cell.date === selection.end),
                );
                const isInRange = Boolean(
                  selection && cell.date > selection.start && cell.date < selection.end,
                );
                const ariaDesc = `${cell.date}: ${formatCurrency(cell.costUsd, currency, exchangeRates)}, ${formatTokens(cell.totalTokens)} tokens, ${cell.requests} requests`;
                return (
                  <button
                    key={cell.date}
                    type="button"
                    data-date={cell.date}
                    data-level={lvl}
                    aria-label={ariaDesc}
                    aria-pressed={isSelected || isInRange}
                    title={ariaDesc}
                    className={`usg-heat-cell${isSelected ? " is-selected" : ""}${isInRange ? " is-in-range" : ""}`}
                    onMouseEnter={() => setHovered(cell)}
                    onFocus={() => setHovered(cell)}
                    onMouseLeave={() => setHovered(null)}
                    onClick={(e) => handleCellClick(cell, e)}
                  />
                );
              })}
            </div>
          </div>
        </div>
      </div>

      <div className="usg-heatmap-foot">
        <span className="mono">
          {cells[0]?.date ?? "—"} → {cells[cells.length - 1]?.date ?? "—"}
        </span>
        <div className="usg-heat-legend" aria-hidden="true">
          <span>{t("usage.heatmap.less", undefined, locale)}</span>
          {[0, 1, 2, 3, 4].map((lvl) => (
            <span key={lvl} className="usg-heat-swatch" data-level={lvl} />
          ))}
          <span>{t("usage.heatmap.more", undefined, locale)}</span>
        </div>
      </div>

      {selection && (
        <div className="usg-drilldown" data-slot="usage-heatmap-drilldown">
          <div className="usg-drilldown-head">
            <strong className="mono">
              {selection.start === selection.end
                ? t("usage.heatmap.drillHourly", { date: selection.start }, locale)
                : t("usage.heatmap.drillRange", { start: selection.start, end: selection.end }, locale)}
            </strong>
            <div className="usg-toolbar-group">
              <button
                type="button"
                className="usg-sync-btn"
                onClick={() => onApplyDateRange(selection.start, selection.end)}
              >
                <Filter size={12} aria-hidden="true" />
                {t("usage.action.applyFilter", undefined, locale)}
              </button>
              <button
                type="button"
                className="usg-sync-btn"
                aria-label={t("usage.action.close", undefined, locale)}
                onClick={() => setSelection(null)}
              >
                <X size={12} aria-hidden="true" />
                {t("usage.action.close", undefined, locale)}
              </button>
            </div>
          </div>

          {drillLoading && <p className="usg-panel-sub">{t("usage.heatmap.loading", undefined, locale)}</p>}
          {drillError && <p className="usg-notice is-error">{drillError}</p>}

          {drilldown && !drillLoading && (
            <>
              <div className="usg-drilldown-kpis">
                <div className="usg-drilldown-kpi">
                  <span>{t("usage.kpi.cost", undefined, locale)}</span>
                  <strong>{formatCurrency(drilldown.summary.totalCostUsd, currency, exchangeRates)}</strong>
                </div>
                <div className="usg-drilldown-kpi">
                  <span>{t("usage.kpi.tokens", undefined, locale)}</span>
                  <strong>{formatTokens(drilldown.summary.totalTokens)}</strong>
                </div>
                <div className="usg-drilldown-kpi">
                  <span>{t("usage.kpi.requests", undefined, locale)}</span>
                  <strong>{formatCount(drilldown.summary.totalRequests)}</strong>
                </div>
                <div className="usg-drilldown-kpi">
                  <span>{t("usage.kpi.cacheHit", undefined, locale)}</span>
                  <strong>{drilldown.summary.cacheHitRate.toFixed(1)}%</strong>
                </div>
              </div>

              {drilldown.trends.length > 0 && (
                <div className="usg-mini-bars" aria-label={t("usage.trend.title", undefined, locale)}>
                  {drilldown.trends.map((b, idx) => {
                    const v = metric === "cost" ? b.costUsd : metric === "requests" ? b.requests : b.totalTokens;
                    const hPct = drillMax > 0 ? Math.max(4, Math.round((v / drillMax) * 100)) : 0;
                    const showLbl =
                      drilldown.trends.length <= 12 ||
                      idx === 0 ||
                      idx === drilldown.trends.length - 1 ||
                      idx % Math.ceil(drilldown.trends.length / 8) === 0;
                    const tip = `${b.bucket}: ${formatCurrency(b.costUsd, currency, exchangeRates)} · ${formatTokens(b.totalTokens)} tok · ${b.requests} req`;
                    return (
                      <div key={b.bucket} className="usg-mini-bar-col" title={tip}>
                        <div
                          className={`usg-mini-bar${v <= 0 ? " is-zero" : ""}`}
                          style={{ height: v <= 0 ? "2px" : `${hPct}%` }}
                        />
                        <span className="usg-mini-bar-lbl">{showLbl ? b.label : ""}</span>
                      </div>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </section>
  );
}
