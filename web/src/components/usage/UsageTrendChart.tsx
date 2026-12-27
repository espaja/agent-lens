import { memo, useCallback, useMemo, useState, type MouseEvent } from "react";
import { BarChart3 } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type {
  UsageAgentId,
  UsageCurrency,
  UsageMetricKey,
  UsageTrendBucket,
} from "../../types/usage";
import { formatCount, formatCurrency, formatTokens } from "./format";

export interface UsageTrendChartProps {
  trends: UsageTrendBucket[];
  granularity: "hour" | "day";
  metric: UsageMetricKey;
  onChangeMetric: (m: UsageMetricKey) => void;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
}

const AGENT_STACK_ORDER: ReadonlyArray<{ id: UsageAgentId; label: string; barClass: string; dotClass: string }> = [
  { id: "antigravity", label: "Antigravity", barClass: "usg-chart-bar-ag", dotClass: "usg-dot usg-dot-ag" },
  { id: "claude", label: "Claude Code", barClass: "usg-chart-bar-claude", dotClass: "usg-dot usg-dot-claude" },
  { id: "codex", label: "Codex", barClass: "usg-chart-bar-codex", dotClass: "usg-dot usg-dot-codex" },
  { id: "pi", label: "Pi", barClass: "usg-chart-bar-pi", dotClass: "usg-dot usg-dot-pi" },
];

function bucketMetric(b: UsageTrendBucket, metric: UsageMetricKey): number {
  if (metric === "cost") return b.costUsd;
  if (metric === "requests") return b.requests;
  return b.totalTokens;
}

function agentSliceMetric(b: UsageTrendBucket, agent: UsageAgentId, metric: UsageMetricKey): number {
  const slice = b.byAgent?.[agent];
  if (!slice) return 0;
  if (metric === "cost") return slice.costUsd;
  if (metric === "requests") return slice.requests;
  return slice.tokens;
}

export const UsageTrendChart = memo(function UsageTrendChart({
  trends,
  granularity,
  metric,
  onChangeMetric,
  currency,
  exchangeRates,
  locale,
}: UsageTrendChartProps) {
  const [stacked, setStacked] = useState(true);
  const [activeIdx, setActiveIdx] = useState<number | null>(null);

  const maxVal = useMemo(() => {
    let best = 0;
    for (const b of trends) {
      const v = bucketMetric(b, metric);
      if (v > best) best = v;
    }
    return best;
  }, [trends, metric]);

  const activeBucket = activeIdx != null ? trends[activeIdx] ?? null : null;

  const formatAxisVal = (val: number) => {
    if (metric === "cost") return formatCurrency(val, currency, exchangeRates);
    if (metric === "requests") return formatCount(val);
    return formatTokens(val);
  };

  const chartW = 860;
  const chartH = 190;
  const padL = 62;
  const padR = 12;
  const padT = 12;
  const padB = 26;
  const plotW = chartW - padL - padR;
  const plotH = chartH - padT - padB;
  const n = Math.max(1, trends.length);
  const slotW = plotW / n;
  const barW = Math.max(3, Math.min(28, slotW * 0.68));
  const labelStep = Math.max(1, Math.ceil(n / 10));

  const handleSvgMouseMove = useCallback(
    (e: MouseEvent<SVGSVGElement>) => {
      if (trends.length === 0) return;
      const svg = e.currentTarget;
      let svgX: number;
      let svgY: number;
      const ctm = typeof svg.getScreenCTM === "function" ? svg.getScreenCTM() : null;
      if (ctm && ctm.a !== 0 && ctm.d !== 0) {
        const pt = svg.createSVGPoint();
        pt.x = e.clientX;
        pt.y = e.clientY;
        const local = pt.matrixTransform(ctm.inverse());
        svgX = local.x;
        svgY = local.y;
      } else {
        const rect = svg.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return;
        const scale = Math.min(rect.width / chartW, rect.height / chartH);
        const offsetX = rect.left + (rect.width - chartW * scale) / 2;
        const offsetY = rect.top + (rect.height - chartH * scale) / 2;
        svgX = (e.clientX - offsetX) / scale;
        svgY = (e.clientY - offsetY) / scale;
      }
      if (svgY < padT || svgY > padT + plotH || svgX < padL || svgX > chartW - padR) {
        setActiveIdx((prev) => (prev === null ? prev : null));
        return;
      }
      const rawIdx = Math.floor((svgX - padL) / slotW);
      const idx = Math.max(0, Math.min(trends.length - 1, rawIdx));
      setActiveIdx((prev) => (prev === idx ? prev : idx));
    },
    [trends.length, slotW, plotH],
  );

  const handleSvgMouseLeave = useCallback(() => {
    setActiveIdx(null);
  }, []);

  return (
    <section className="usg-panel" data-slot="usage-trend-chart">
      <div className="usg-panel-head">
        <div className="usg-panel-title-wrap">
          <h2 className="usg-panel-title">
            <BarChart3 size={14} aria-hidden="true" /> {t("usage.trend.title", undefined, locale)}
          </h2>
          <p className="usg-panel-sub">
            {t(granularity === "hour" ? "usage.trend.hourly" : "usage.trend.daily", undefined, locale)}
          </p>
        </div>

        <div className="usg-toolbar-group">
          <div className="usg-pill-group" role="group" aria-label={t("usage.trend.title", undefined, locale)}>
            {(["cost", "tokens", "requests"] as const).map((mk) => (
              <button
                key={mk}
                type="button"
                className="usg-pill-btn"
                aria-pressed={metric === mk}
                onClick={() => onChangeMetric(mk)}
              >
                {t(
                  mk === "cost"
                    ? "usage.trend.metricCost"
                    : mk === "tokens"
                      ? "usage.trend.metricTokens"
                      : "usage.trend.metricRequests",
                  undefined,
                  locale,
                )}
              </button>
            ))}
          </div>
          <div className="usg-pill-group" role="group" aria-label={t("usage.trend.modeStacked", undefined, locale)}>
            <button
              type="button"
              className="usg-pill-btn"
              aria-pressed={stacked}
              onClick={() => setStacked(true)}
            >
              {t("usage.trend.modeStacked", undefined, locale)}
            </button>
            <button
              type="button"
              className="usg-pill-btn"
              aria-pressed={!stacked}
              onClick={() => setStacked(false)}
            >
              {t("usage.trend.modeTotal", undefined, locale)}
            </button>
          </div>
        </div>
      </div>

      {trends.length === 0 || maxVal <= 0 ? (
        <div className="usg-empty">{t("usage.trend.empty", undefined, locale)}</div>
      ) : (
        <div className="usg-chart-wrap">
          <svg
            className="usg-chart-svg"
            viewBox={`0 0 ${chartW} ${chartH}`}
            role="img"
            aria-label={t("usage.trend.title", undefined, locale)}
            onMouseMove={handleSvgMouseMove}
            onMouseLeave={handleSvgMouseLeave}
          >
            {[0, 0.5, 1].map((frac) => {
              const y = padT + plotH * (1 - frac);
              return (
                <g key={frac}>
                  <line x1={padL} y1={y} x2={chartW - padR} y2={y} className="usg-chart-grid-line" />
                  <text x={padL - 8} y={y + 4} textAnchor="end" className="usg-chart-axis-text">
                    {formatAxisVal(maxVal * frac)}
                  </text>
                </g>
              );
            })}

            {trends.map((b, idx) => {
              const cx = padL + idx * slotW + (slotW - barW) / 2;
              const totVal = bucketMetric(b, metric);
              const isAct = activeIdx === idx;

              let rects: React.ReactNode = null;
              if (stacked) {
                let yCursor = padT + plotH;
                rects = AGENT_STACK_ORDER.map((ag) => {
                  const sv = agentSliceMetric(b, ag.id, metric);
                  if (sv <= 0) return null;
                  const h = Math.max(1.5, (sv / maxVal) * plotH);
                  yCursor -= h;
                  return (
                    <rect
                      key={ag.id}
                      x={cx}
                      y={yCursor}
                      width={barW}
                      height={h}
                      rx={2}
                      className={`${ag.barClass}${isAct ? " is-active" : ""}`}
                    />
                  );
                });
              } else if (totVal > 0) {
                const h = Math.max(2, (totVal / maxVal) * plotH);
                rects = (
                  <rect
                    x={cx}
                    y={padT + plotH - h}
                    width={barW}
                    height={h}
                    rx={2}
                    className={`usg-chart-bar${isAct ? " is-active" : ""}`}
                  />
                );
              }

              const showXLabel = idx === 0 || idx === n - 1 || idx % labelStep === 0;
              return (
                <g key={b.bucket}>
                  {rects}
                  {showXLabel && (
                    <text
                      x={cx + barW / 2}
                      y={chartH - 6}
                      textAnchor="middle"
                      className="usg-chart-axis-text"
                    >
                      {b.label}
                    </text>
                  )}
                </g>
              );
            })}
          </svg>
        </div>
      )}

      <div className="usg-chart-legend">
        <div className="usg-legend-items">
          {AGENT_STACK_ORDER.map((ag) => (
            <span key={ag.id} className="usg-legend-item">
              <span className={ag.dotClass} aria-hidden="true" />
              {ag.label}
            </span>
          ))}
        </div>
        <div className="usg-heat-hover-readout">
          {activeBucket ? (
            <span>
              {activeBucket.bucket} · {formatCurrency(activeBucket.costUsd, currency, exchangeRates)} ·{" "}
              {formatTokens(activeBucket.totalTokens)} tok · {formatCount(activeBucket.requests)}{" "}
              {t("usage.trend.metricRequests", undefined, locale)}
            </span>
          ) : (
            <span>
              {trends[0]?.bucket ?? "—"} → {trends[trends.length - 1]?.bucket ?? "—"}
            </span>
          )}
        </div>
      </div>
    </section>
  );
});
