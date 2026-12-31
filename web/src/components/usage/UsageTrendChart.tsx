import { memo, useMemo, useState } from "react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageAgentId, UsageCurrency, UsageMetricKey, UsageTrendBucket } from "../../types/usage";
import { formatCount, formatCurrency, formatTokens } from "./format";

export interface UsageTrendChartProps {
  trends: UsageTrendBucket[];
  granularity: "hour" | "day";
  metric: UsageMetricKey;
  onRange: (from: string, to: string) => void;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
}

const AGENT_STACK_ORDER: ReadonlyArray<{
  id: UsageAgentId;
  label: string;
  barClass: string;
  dotClass: string;
}> = [
  { id: "antigravity", label: "Antigravity", barClass: "usg-chart-bar-ag", dotClass: "usg-dot usg-dot-ag" },
  {
    id: "claude",
    label: "Claude Code",
    barClass: "usg-chart-bar-claude",
    dotClass: "usg-dot usg-dot-claude",
  },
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
  trends: raw,
  granularity,
  metric,
  onRange,
  currency,
  exchangeRates,
  locale,
}: UsageTrendChartProps) {
  const zh = locale === "zh-CN";
  const [activeFrom, setActiveFrom] = useState<string | null>(null);

  const trends = useMemo(() => {
    const step = Math.max(1, Math.ceil(raw.length / 48));
    const points = [];
    for (let start = 0; start < raw.length; start += step) {
      const part = raw.slice(start, start + step);
      const first = part[0];
      const last = part[part.length - 1];
      const slices = AGENT_STACK_ORDER.map((agent) => ({
        ...agent,
        amount: part.reduce((sum, b) => sum + agentSliceMetric(b, agent.id, metric), 0),
      })).filter((v) => v.amount > 0);
      points.push({
        from: first.bucket,
        until: last.bucket,
        label: first.label,
        slices,
        value: part.reduce((sum, b) => sum + bucketMetric(b, metric), 0),
        requests: part.reduce((sum, b) => sum + b.requests, 0),
        missing: metric === "cost" && part.some((b) => !!b.unpricedTokens),
      });
    }
    return points;
  }, [raw, metric]);
  const maxVal = useMemo(() => {
    let best = 0;
    for (const b of trends) {
      const v = b.value;
      if (v > best) best = v;
    }
    if (!best) return 0;
    // Round the midpoint up in the display currency, then scale the bars in USD.
    const rate = metric === "cost" ? exchangeRates[currency] || 1 : 1;
    const half = (best * rate) / 2;
    const magnitude = 10 ** Math.floor(Math.log10(half));
    const interval = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((n) => n * magnitude >= half) ?? 10;
    const step = interval * magnitude;
    const integral = metric !== "cost" || currency === "JPY";
    return (2 * (integral ? Math.ceil(step) : step)) / rate;
  }, [trends, metric, currency, exchangeRates]);

  const peak = trends.reduce((best, b, i) => (b.value > trends[best].value ? i : best), 0);
  const current = activeFrom ? trends.find((b) => b.from === activeFrom) : undefined;
  const highlight = current ?? trends[peak];
  const format = (val: number) =>
    metric === "cost"
      ? formatCurrency(val, currency, exchangeRates)
      : metric === "requests"
        ? formatCount(val)
        : formatTokens(val);
  const amount = (b: (typeof trends)[number]) =>
    b.missing ? (b.value > 0 ? "≥ " + format(b.value) : zh ? "无定价" : "Unpriced") : format(b.value);
  const period = (b: (typeof trends)[number]) => (b.from === b.until ? b.from : b.from + " – " + b.until);
  const series = AGENT_STACK_ORDER.filter((a) => trends.some((b) => b.slices.some((s) => s.id === a.id)));
  const title =
    metric === "cost"
      ? zh
        ? "费用趋势"
        : "Cost over time"
      : metric === "requests"
        ? zh
          ? "请求趋势"
          : "Requests over time"
        : zh
          ? "Token 趋势"
          : "Tokens over time";
  const labels = Math.ceil(trends.length / 7);
  const hourly = granularity === "hour";
  return (
    <section className="usg-trend" data-slot="usage-trend-chart" aria-label={title}>
      <div className="usg-trend-title">
        <h2>{title}</h2>
        {highlight && maxVal > 0 && (
          <span>
            {!current && (zh ? "峰值 " : "Peak ")}
            {period(highlight)} · <strong>{amount(highlight)}</strong>
          </span>
        )}
      </div>
      {!maxVal ? (
        <p className="usg-empty">
          {trends.some((b) => b.missing)
            ? zh
              ? "缺少单价，可切换到请求次数或 Token 用量。"
              : "Rates unavailable. Compare requests or tokens instead."
            : t("usage.trend.empty", undefined, locale)}
        </p>
      ) : (
        <div className="usg-plot">
          <div className="usg-axis" aria-hidden="true">
            {[1, 0.5, 0].map((f) => (
              <span key={f}>{format(maxVal * f).replace(/\.00$/, "")}</span>
            ))}
          </div>
          <div
            className="usg-bars"
            data-sparse={trends.length <= 9 || undefined}
            onPointerLeave={() => setActiveFrom(null)}
            onBlur={() => setActiveFrom(null)}
          >
            {trends.map((b, i) => {
              const active = current === b;
              const dated = !hourly && /^\d{4}-\d{2}-\d{2}$/.test(b.from);
              const visible = i % labels === 0;
              return (
                <button
                  type="button"
                  key={b.from}
                  data-active={active || undefined}
                  data-peak={i === peak || undefined}
                  aria-label={
                    period(b) +
                    " · " +
                    amount(b) +
                    (dated ? (zh ? "，查看这一时段" : ", inspect period") : "")
                  }
                  onFocus={() => setActiveFrom(b.from)}
                  onPointerEnter={() => setActiveFrom(b.from)}
                  onClick={() => {
                    if (dated) {
                      setActiveFrom(null);
                      onRange(b.from, b.until);
                    } else setActiveFrom(b.from);
                  }}
                >
                  <span
                    className="usg-bar"
                    aria-hidden="true"
                    style={{ height: (b.value / maxVal) * 100 + "%" }}
                  >
                    {b.slices.length > 0 && b.value > 0 ? (
                      b.slices.map((slice) => (
                        <i key={slice.id} className={slice.barClass} style={{ flex: slice.amount }} />
                      ))
                    ) : (
                      <i className="usg-chart-bar" style={{ flex: 1 }} />
                    )}
                  </span>
                  {visible && (
                    <small aria-hidden="true" data-mobile={i % (labels * 2) === 0 || undefined}>
                      {b.label}
                    </small>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}
      <div className="usg-chart-legend">
        {series.map((a) => {
          const slice = current?.slices.find((s) => s.id === a.id);
          return (
            <span key={a.id} className="usg-legend-item">
              <span className={a.dotClass} aria-hidden="true" />
              {a.label}
              {slice && <b>{format(slice.amount)}</b>}
            </span>
          );
        })}
      </div>
    </section>
  );
});
