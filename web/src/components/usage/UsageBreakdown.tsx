import { useState } from "react";
import { ArrowRight, Search } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageDashboardResponse, UsageMetricKey } from "../../types/usage";
import { formatCount, formatCurrency, formatTokens } from "./format";

export type UsageGroup = "model" | "workspace" | "agent";
type Props = {
  data: UsageDashboardResponse;
  locale: Locale;
  metric: UsageMetricKey;
  group: UsageGroup;
  currency: UsageCurrency;
  rates: Record<UsageCurrency, number>;
  disabled: boolean;
  onMetric?: (value: UsageMetricKey) => void;
  onGroup: (value: "model" | "workspace") => void;
  onAgent?: () => void;
  onInspect: (value: string) => void;
};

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
  onAgent,
  onInspect,
}: Props) {
  const zh = locale === "zh-CN";
  const [query, search] = useState("");
  const { summary, byModel, byWorkspace, byAgent } = data;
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
  const unpriced = byModel.some((m) => m.pricingMatch === "unknown" && m.requests > 0);
  // Use the full filtered rollups. The log page is only an inspection window.
  const rows = (
    group === "model"
      ? byModel.map((m) => ({
          id: m.model,
          name: m.model,
          value: measure(m),
          requests: m.requests,
          secondary: m.agents.join(", "),
          missing: m.pricingMatch === "unknown",
        }))
      : group === "workspace"
        ? byWorkspace.map((w) => ({
            id: w.workspaceId,
            name: w.workspaceLabel,
            value: measure(w),
            requests: w.requests,
            secondary: w.topModel,
            missing: w.unpricedTokens != null ? w.unpricedTokens > 0 : unpriced && !w.costUsd,
          }))
        : byAgent.map((a) => ({
            id: a.agent,
            name: a.label,
            value: measure(a),
            requests: a.requests,
            secondary: a.topModel,
            missing: a.unpricedTokens != null ? a.unpricedTokens > 0 : unpriced && !a.costUsd,
          }))
  )
    .filter((row) => row.requests > 0 && Number.isFinite(row.value))
    .sort((a, b) => b.value - a.value || a.id.localeCompare(b.id));
  const groups: UsageGroup[] = onAgent ? ["model", "workspace", "agent"] : ["model", "workspace"];
  const labels = zh
    ? { model: "模型", workspace: "工作区", agent: "Agent" }
    : { model: "Models", workspace: "Workspaces", agent: "Agents" };
  const shown =
    !onMetric && rows.length > 6
      ? rows.filter((r) => (r.name + " " + r.secondary).toLowerCase().includes(query.trim().toLowerCase()))
      : rows;
  return (
    <section className="usg-breakdown" aria-label={zh ? "用量构成" : "Usage breakdown"}>
      <div className="usg-breakdown-head">
        <div className="usg-pill-group" role="group" aria-label={zh ? "比较对象" : "Compare by"}>
          {groups.map((key) => (
            <button
              type="button"
              className="usg-pill-btn"
              key={key}
              aria-pressed={group === key}
              onClick={() => {
                search("");
                if (key === "agent") onAgent?.();
                else onGroup(key);
              }}
            >
              {labels[key]}
            </button>
          ))}
        </div>
        {onMetric ? (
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
        ) : (
          rows.length > 6 && (
            <label className="usg-rank-search">
              <Search size={14} aria-hidden="true" />
              <input
                type="search"
                value={query}
                aria-label={(zh ? "筛选" : "Filter ") + labels[group]}
                placeholder={zh ? "筛选 " + rows.length + " 项" : "Filter " + rows.length}
                onChange={(e) => search(e.target.value)}
              />
            </label>
          )
        )}
      </div>
      {onMetric && rows[0] && total > 0 && (
        <h2>
          <strong>{rows[0].name}</strong> {zh ? "占" : "·"} {((100 * rows[0].value) / total).toFixed(1)}%
        </h2>
      )}
      <div className="usg-breakdown-bars">
        {shown.map((row) => {
          const known = !(row.missing && metric === "cost" && !row.value);
          const share = total > 0 && known ? (row.value / total) * 100 : null;
          return (
            <button
              type="button"
              key={row.id}
              disabled={disabled || !row.id}
              title={[row.name, row.secondary, zh ? "查看相关请求" : "See matching requests"]
                .filter(Boolean)
                .join(" · ")}
              onClick={() => onInspect(row.id)}
            >
              <span>{row.name}</span>
              <i aria-hidden="true">
                <i style={{ width: Math.min(100, share ?? 0) + "%" }} />
              </i>
              <b>{known ? (row.missing && metric === "cost" ? "≥ " : "") + label(row.value) : "—"}</b>
              <span>{share === null ? "—" : share.toFixed(1) + "%"}</span>
              <ArrowRight size={14} aria-hidden="true" />
            </button>
          );
        })}
        {!shown.length && <p className="usg-empty">{zh ? "没有匹配记录" : "No matching records"}</p>}
      </div>
      {unpriced && metric === "cost" && (
        <p className="usg-unpriced">
          {zh
            ? "部分请求缺少单价，费用仅包含可计价记录。"
            : "Estimates include only requests with known rates."}
        </p>
      )}
    </section>
  );
}
