import { useState } from "react";
import { ArrowRight } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageDashboardResponse, UsageMetricKey } from "../../types/usage";
import { formatCount, formatCurrency, formatTokens } from "./format";

type Group = "model" | "workspace";
interface Props {
  data: UsageDashboardResponse;
  locale: Locale;
  metric: UsageMetricKey;
  group: Group;
  currency: UsageCurrency;
  rates: Record<UsageCurrency, number>;
  disabled: boolean;
  onMetric: (value: UsageMetricKey) => void;
  onGroup: (value: Group) => void;
  onInspect: (value: string) => void;
}

const keys = { cost: "metricCost", tokens: "metricTokens", requests: "metricRequests" } as const;

export function UsageBreakdown({
  data,
  locale,
  metric,
  group,
  currency,
  rates,
  disabled,
  onMetric,
  onGroup,
  onInspect,
}: Props) {
  const zh = locale === "zh-CN";
  const [expanded, setExpanded] = useState<Group | null>(null);
  const showAll = expanded === group;
  const { summary, byModel, byWorkspace } = data;
  const total = { cost: summary.totalCostUsd, tokens: summary.totalTokens, requests: summary.totalRequests }[
    metric
  ];
  const measure = (row: { costUsd: number; totalTokens: number; requests: number }) =>
    ({ cost: row.costUsd, tokens: row.totalTokens, requests: row.requests })[metric];
  const label = (value: number) =>
    metric === "cost"
      ? formatCurrency(value, currency, rates)
      : metric === "tokens"
        ? formatTokens(value)
        : formatCount(value);
  const missing =
    metric === "cost" ? byModel.filter((m) => m.pricingMatch === "unknown" && m.requests > 0) : [];
  // The server groups the full range. Paged requests are only for inspecting a row.
  const rows = (
    group === "model"
      ? byModel.map((m) => ({ id: m.model, label: m.model, value: measure(m) }))
      : byWorkspace.map((w) => ({ id: w.workspaceId, label: w.workspaceLabel, value: measure(w) }))
  )
    .filter((row) => row.value > 0 && Number.isFinite(row.value))
    .sort((a, b) => b.value - a.value || a.id.localeCompare(b.id));
  if (!summary.totalRequests) return null;
  const leader = rows[0];
  const share = (value: number) => ((value / total) * 100).toFixed(1) + "%";
  const valid = !!leader && total > 0 && leader.value <= total + 0.000001;
  return (
    <section className="usg-breakdown" aria-label={zh ? "用量构成" : "Usage breakdown"}>
      <div className="usg-breakdown-head">
        <div className="usg-pill-group" role="group" aria-label={zh ? "比较对象" : "Compare by"}>
          {(["model", "workspace"] as const).map((key) => (
            <button
              key={key}
              type="button"
              className="usg-pill-btn"
              aria-pressed={group === key}
              onClick={() => onGroup(key)}
            >
              {key === "model" ? (zh ? "按模型" : "Models") : zh ? "按工作区" : "Workspaces"}
            </button>
          ))}
        </div>
        <div className="usg-pill-group" role="group" aria-label={zh ? "比较指标" : "Compare metric"}>
          {(["cost", "tokens", "requests"] as const).map((key) => (
            <button
              key={key}
              type="button"
              className="usg-pill-btn"
              aria-pressed={metric === key}
              onClick={() => onMetric(key)}
            >
              {t("usage.trend." + keys[key], undefined, locale)}
            </button>
          ))}
        </div>
      </div>
      {valid ? (
        <>
          <h2>
            <strong>{leader.label}</strong>{" "}
            {zh
              ? "占所选范围" +
                { cost: "已估算费用", tokens: "Token 用量", requests: "请求数" }[metric] +
                "的 " +
                share(leader.value)
              : "accounts for " +
                share(leader.value) +
                " of " +
                { cost: "estimated cost", tokens: "tokens", requests: "requests" }[metric] +
                " in this range"}
          </h2>
          <div className="usg-breakdown-bars">
            {(showAll ? rows : rows.slice(0, 3)).map((row) => (
              <button
                type="button"
                key={row.id}
                disabled={disabled || !row.id}
                title={zh ? "查看相关请求" : "See matching requests"}
                onClick={() => onInspect(row.id)}
              >
                <span>{row.label}</span>
                <i aria-hidden="true">
                  <i style={{ width: Math.min(100, (row.value / total) * 100) + "%" }} />
                </i>
                <b>{label(row.value)}</b>
                <span>{share(row.value)}</span>
                <ArrowRight size={14} aria-hidden="true" />
              </button>
            ))}
          </div>
          {rows.length > 3 && (
            <button
              type="button"
              className="usg-breakdown-more"
              aria-expanded={showAll}
              onClick={() => setExpanded(showAll ? null : group)}
            >
              {showAll
                ? zh
                  ? "只看前三项"
                  : "Show top three"
                : zh
                  ? `查看全部 ${rows.length} 项`
                  : `Show all ${rows.length}`}
            </button>
          )}
          <small>
            {zh
              ? "按所选范围的总量计算。选择一行查看相关请求。"
              : "Shares use the filtered total. Select a row to inspect its requests."}
          </small>
        </>
      ) : (
        <p>
          {zh
            ? "当前没有可比较的数据。试试切换指标或时间范围。"
            : "No comparable data. Try another metric or date range."}
        </p>
      )}
      {missing.length > 0 && (
        <p className="usg-unpriced">
          {zh
            ? missing.length + " 个模型缺少匹配单价。估算费用可能偏低。"
            : "Missing rates for " + missing.length + " model(s). Estimates may be low."}
          <button type="button" onClick={() => onMetric("tokens")}>
            {zh ? "改看 Token 用量" : "Compare tokens"}
          </button>
        </p>
      )}
    </section>
  );
}
