import { memo } from "react";
import { Activity, Coins, Database, Layers } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageMetricKey, UsageSummaryMetrics } from "../../types/usage";
import { RollingNumber } from "./primitives/RollingNumber";
import { formatCount, formatCurrency, formatTokens } from "./format";

type Props = {
  summary: UsageSummaryMetrics;
  unpriced: boolean;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
  metric: UsageMetricKey;
  onMetric: (key: UsageMetricKey) => void;
};

export const UsageSummaryCards = memo(function UsageSummaryCards({
  summary: s,
  unpriced,
  currency,
  exchangeRates,
  locale,
  metric,
  onMetric,
}: Props) {
  const zh = locale === "zh-CN";
  const money = (amount: number) => formatCurrency(amount, currency, exchangeRates);
  const counters = [
    {
      key: "cost",
      icon: Coins,
      label: zh ? "估算费用" : "Estimated cost",
      value: unpriced && !s.totalCostUsd ? "—" : money(s.totalCostUsd),
      caption: unpriced
        ? zh
          ? "部分请求缺少单价"
          : "Some rates unavailable"
        : t("usage.kpi.avgDay", { cost: money(s.avgCostPerDayUsd) }, locale),
    },
    {
      key: "requests",
      icon: Activity,
      label: zh ? "请求次数" : "Requests",
      value: formatCount(s.totalRequests),
      caption: t(
        "usage.kpi.sessionsAndDays",
        { sessions: formatCount(s.activeSessions), days: s.activeDays },
        locale,
      ),
    },
    {
      key: "tokens",
      icon: Layers,
      label: zh ? "Token 用量" : "Tokens",
      value: formatTokens(s.totalTokens),
      caption:
        (zh ? "新输入 " : "Input ") +
        formatTokens(s.inputTokens) +
        (zh ? " · 输出 " : " · Output ") +
        formatTokens(s.outputTokens),
    },
  ] as const;
  return (
    <section className="usg-metrics" aria-label={zh ? "选择比较指标" : "Compare usage by metric"}>
      {counters.map(({ key, icon: Icon, label, value, caption }) => (
        <button
          key={key}
          type="button"
          data-kpi={key}
          aria-pressed={metric === key}
          onClick={() => onMetric(key)}
        >
          <span>
            <Icon size={15} aria-hidden="true" />
            {label}
          </span>
          <strong>
            <RollingNumber value={value} />
          </strong>
          <small>{caption}</small>
        </button>
      ))}
      <div data-kpi="cache-hit" title={t("usage.kpi.cacheFormula", undefined, locale)}>
        <span>
          <Database size={15} aria-hidden="true" />
          {t("usage.kpi.cacheHit", undefined, locale)}
        </span>
        <strong>
          {s.cacheReadTokens + s.cacheWriteTokens + s.inputTokens > 0 ? s.cacheHitRate.toFixed(1) + "%" : "—"}
        </strong>
        <small>
          {zh ? "读取 " : "Read "}
          {formatTokens(s.cacheReadTokens)} · {zh ? "写入 " : "Write "}
          {formatTokens(s.cacheWriteTokens)}
        </small>
      </div>
    </section>
  );
});
