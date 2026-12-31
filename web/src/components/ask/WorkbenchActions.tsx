import { Activity, ArrowUpRight, CalendarDays, ChartNoAxesColumn } from "lucide-react";
import { useLocale } from "../../i18n/locale";
import { preloadRoute, type ActivityFilter, type OverviewMode } from "../../routeRegistry";
import type { UsageCurrency } from "../../types/usage";
import { formatCurrency } from "../usage/format";
import { readUsagePreferences } from "../usage/preferences";
import { read, useAnswer } from "./data";

export type Browse = (view: Exclude<OverviewMode, "ask">, filter?: ActivityFilter) => void;

type Summary = { totalCostUsd: number; totalRequests: number };
type Usage = {
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  today: Summary;
  last7d: Summary;
  last30d: Summary;
};

// These are previews only. The destination always rechecks its own evidence.
function usagePreview(usage: Usage | undefined, zh: boolean) {
  const { range, currency = usage?.currency } = readUsagePreferences();
  const period =
    range === "today"
      ? usage?.today
      : range === "7d"
        ? usage?.last7d
        : range === "30d"
          ? usage?.last30d
          : null;
  const label =
    range === "today"
      ? zh
        ? "今日用量"
        : "Usage today"
      : range === "7d"
        ? zh
          ? "近 7 天用量"
          : "Usage · 7 days"
        : range === "30d"
          ? zh
            ? "近 30 天用量"
            : "Usage · 30 days"
          : zh
            ? "用量统计"
            : "Usage";
  if (
    !usage ||
    !currency ||
    !period?.totalRequests ||
    !Number.isFinite(period.totalCostUsd) ||
    period.totalCostUsd <= 0 ||
    !(usage.exchangeRates?.[currency] > 0)
  )
    return { label };
  return { label, value: "≈ " + formatCurrency(period.totalCostUsd, currency, usage.exchangeRates) };
}

export function WorkbenchActions({
  sample,
  ready,
  onBrowse,
  issueCount,
  filter,
}: {
  sample: boolean;
  ready: boolean;
  onBrowse: Browse;
  issueCount: number;
  filter?: ActivityFilter;
}) {
  const zh = useLocale() === "zh-CN";
  // Let the session picker paint before auxiliary previews compete for the index.
  const recent = useAnswer(sample || !ready ? null : "projects", async (signal) => {
    const data = await read<{ projectCount: number }>("recent-work?view=count", signal);
    return data.projectCount;
  });
  const usage = useAnswer(
    sample || !ready || !["today", "7d", "30d"].includes(readUsagePreferences().range) ? null : "usage",
    (signal) => read<Usage>("usage/summary?view=preview", signal),
  );
  const actions = [
    {
      mode: "recent",
      icon: CalendarDays,
      label: zh ? "工作回顾" : "Recent work",
      value: recent.value
        ? zh
          ? recent.value + " 个项目"
          : recent.value + (recent.value === 1 ? " project" : " projects")
        : undefined,
    },
    {
      mode: "activity",
      icon: Activity,
      label:
        filter === "issues"
          ? zh
            ? "异常会话"
            : "Flagged sessions"
          : filter === "history"
            ? zh
              ? "有过报错"
              : "Past errors"
            : zh
              ? "运行动态"
              : "Activity",
      value:
        filter && issueCount
          ? zh
            ? issueCount + " 个会话"
            : issueCount + (issueCount === 1 ? " session" : " sessions")
          : undefined,
    },
    { mode: "usage", icon: ChartNoAxesColumn, ...usagePreview(usage.value, zh) },
  ] as const;
  return (
    <div className="ask-browse">
      {actions.map(({ mode, icon: Icon, label, value }) =>
        mode === "recent" && sample ? null : (
          <button
            key={mode}
            type="button"
            data-overview-tab={mode}
            data-flagged={(mode === "activity" && issueCount > 0) || undefined}
            onPointerEnter={() => void preloadRoute("overview", "?view=" + mode)}
            onClick={() => onBrowse(mode, mode === "activity" ? filter : undefined)}
          >
            <span>
              <Icon size={15} aria-hidden="true" />
              {label}
            </span>
            <strong>{value ?? (zh ? "查看" : "View")}</strong>
            <ArrowUpRight size={15} aria-hidden="true" />
          </button>
        ),
      )}
    </div>
  );
}
