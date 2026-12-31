import { Fragment, useState } from "react";
import { ArrowDown, ArrowUp, ArrowUpRight, ChevronLeft, ChevronRight, Search } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageDashboardResponse, UsageLogItem } from "../../types/usage";
import { agentDotClass, formatCount, formatCurrency, formatLocalDateTime, formatTokens } from "./format";
import { useHeadlessTable, type ColumnAccessor, type SortDir } from "./primitives/useHeadlessTable";

type SortKey = "time" | "model" | "workspace" | "input" | "output" | "tokens" | "cache" | "cost";
const columns: readonly ColumnAccessor<UsageLogItem, SortKey>[] = [
  { key: "time", getValue: (r) => r.tsMs },
  { key: "model", getValue: (r) => r.model },
  { key: "workspace", getValue: (r) => r.workspaceLabel },
  { key: "input", getValue: (r) => r.inputTokens },
  { key: "output", getValue: (r) => r.outputTokens },
  { key: "tokens", getValue: (r) => r.totalTokens },
  { key: "cache", getValue: (r) => r.cacheHitRate },
  { key: "cost", getValue: (r) => (r.pricingMatch === "unknown" ? null : r.costUsd) },
];

export function pricingRuleLabel(match: string, locale: Locale): string {
  if (match === "custom") return t("usage.pricing.matchCustom", undefined, locale);
  if (match === "exact") return t("usage.pricing.matchExact", undefined, locale);
  if (match === "family") return t("usage.pricing.matchFamily", undefined, locale);
  if (match === "provider") return t("usage.pricing.matchProvider", undefined, locale);
  return t("usage.pricing.matchUnknown", undefined, locale);
}

export type RequestPlace = { row: string; sortKey: SortKey; sortDir: SortDir; search: string };

type Props = {
  logs: UsageDashboardResponse["logs"];
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
  saved?: RequestPlace;
  onOpenSession: (sessionId: string, place: RequestPlace) => void;
  onPage: (offset: number) => void;
};

export function UsageRequests({
  logs,
  currency,
  exchangeRates,
  locale,
  saved,
  onOpenSession,
  onPage,
}: Props) {
  const zh = locale === "zh-CN";
  const [selected, select] = useState<string | null>(saved?.row ?? null);
  const table = useHeadlessTable({
    rows: logs.items,
    columns,
    initialSortKey: saved?.sortKey ?? "time",
    initialSortDir: saved?.sortDir ?? "desc",
    initialSearch: saved?.search,
    searchFilter: (r, q) =>
      [r.model, r.agentLabel, r.workspaceLabel, r.sessionId].some((v) => v?.toLowerCase().includes(q)),
  });
  const names = zh
    ? {
        time: "时间",
        model: "模型",
        workspace: "工作区",
        input: "新输入",
        output: "输出",
        tokens: "总 Token",
        cache: "缓存命中",
        cost: "费用",
      }
    : {
        time: "Time",
        model: "Model",
        workspace: "Workspace",
        input: "Input",
        output: "Output",
        tokens: "Tokens",
        cache: "Cache hit",
        cost: "Cost",
      };
  const pageFrom = logs.total ? logs.offset + 1 : 0;
  return (
    <>
      <div className="usg-request-tools">
        <label className="usg-table-search">
          <Search size={14} />
          <input
            type="search"
            aria-label={zh ? "在本页请求中查找" : "Find on this page"}
            placeholder={zh ? "在本页查找" : "Find on this page"}
            value={table.searchQuery}
            onChange={(e) => table.setSearchQuery(e.target.value)}
          />
        </label>
        <span>
          {formatCount(pageFrom)}–{formatCount(logs.offset + logs.items.length)} / {formatCount(logs.total)}
        </span>
        <button
          type="button"
          className="usg-sync-btn"
          disabled={logs.offset <= 0}
          onClick={() => onPage(Math.max(0, logs.offset - logs.limit))}
          aria-label={t("usage.action.prev", undefined, locale)}
        >
          <ChevronLeft size={15} />
        </button>
        <button
          type="button"
          className="usg-sync-btn"
          disabled={logs.offset + logs.limit >= logs.total}
          aria-label={t("usage.action.next", undefined, locale)}
          onClick={() => onPage(logs.offset + logs.limit)}
        >
          <ChevronRight size={15} />
        </button>
      </div>
      {!table.sortedRows.length ? (
        <p className="usg-empty">
          {table.searchQuery
            ? zh
              ? "本页没有匹配的请求"
              : "No matches on this page"
            : t("usage.status.empty", undefined, locale)}
        </p>
      ) : (
        <table className="usg-requests">
          <thead>
            <tr>
              {columns.map(({ key }) => (
                <th key={key} aria-sort={table.ariaSort(key)}>
                  <button type="button" onClick={() => table.toggleSort(key)}>
                    {names[key]}
                    {table.sortKey === key &&
                      (table.sortDir === "desc" ? <ArrowDown size={12} /> : <ArrowUp size={12} />)}
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {table.sortedRows.map((r) => {
              const rowKey = JSON.stringify([logs.offset, r.id, r.sessionId, r.tsMs]);
              const active = selected === rowKey;
              const time = formatLocalDateTime(r.tsIso);
              const toggle = () => select(active ? null : rowKey);
              return (
                <Fragment key={r.id}>
                  <tr data-selected={active || undefined} onClick={toggle}>
                    <td>
                      <time dateTime={r.tsIso} title={time}>
                        <span>{time.slice(0, 5)} </span>
                        {time.slice(6)}
                      </time>
                    </td>
                    <td>
                      <button
                        type="button"
                        aria-expanded={active}
                        title={r.model + " · " + r.agentLabel}
                        aria-label={time + " · " + r.agentLabel + " · " + r.model}
                        onClick={(e) => {
                          e.stopPropagation();
                          toggle();
                        }}
                      >
                        <span className={agentDotClass(r.agent)} aria-hidden="true" />
                        <span>{r.model}</span>
                      </button>
                    </td>
                    <td title={r.workspaceLabel}>{r.workspaceLabel}</td>
                    <td>{formatTokens(r.inputTokens)}</td>
                    <td>{formatTokens(r.outputTokens)}</td>
                    <td>{formatTokens(r.totalTokens)}</td>
                    <td>
                      {r.inputTokens + r.cacheReadTokens + r.cacheWriteTokens
                        ? r.cacheHitRate.toFixed(1) + "%"
                        : "—"}
                    </td>
                    <td>
                      {r.pricingMatch === "unknown"
                        ? "—"
                        : formatCurrency(r.costUsd, currency, exchangeRates)}
                    </td>
                  </tr>
                  {active && (
                    <tr className="usg-request-proof">
                      <td colSpan={columns.length}>
                        <div className="usg-request-meta">
                          <strong>
                            {r.agentLabel} · {r.model}
                          </strong>
                          <time dateTime={r.tsIso}>{time}</time>
                          <span>{r.workspaceLabel}</span>
                          <span>{pricingRuleLabel(r.pricingMatch, locale)}</span>
                          {r.sourceKind && <span>{r.sourceKind}</span>}
                          {r.sessionId && (
                            <button
                              type="button"
                              className="usg-sync-btn"
                              title={r.sessionId}
                              onClick={() =>
                                onOpenSession(r.sessionId, {
                                  row: rowKey,
                                  search: table.searchQuery,
                                  sortKey: table.sortKey,
                                  sortDir: table.sortDir,
                                })
                              }
                            >
                              {zh ? "查看会话" : "View session"}
                              <ArrowUpRight size={14} />
                            </button>
                          )}
                        </div>
                        <dl>
                          {(
                            [
                              [names.input, formatCount(r.inputTokens)],
                              [names.output, formatCount(r.outputTokens)],
                              [zh ? "缓存读取" : "Cache read", formatCount(r.cacheReadTokens)],
                              [zh ? "缓存写入" : "Cache write", formatCount(r.cacheWriteTokens)],
                              [zh ? "其中推理" : "Reasoning subset", formatCount(r.reasoningTokens)],
                              [names.tokens, formatCount(r.totalTokens)],
                              [
                                names.cache,
                                r.inputTokens + r.cacheReadTokens + r.cacheWriteTokens
                                  ? r.cacheHitRate.toFixed(1) + "%"
                                  : "—",
                              ],
                              [zh ? "记录用时" : "Duration", r.durationMs ? r.durationMs + " ms" : "—"],
                              [
                                zh ? "估算速度" : "Est. speed",
                                r.effectiveTps != null ? r.effectiveTps.toFixed(1) + " tok/s" : "—",
                              ],
                            ] as const
                          ).map(([label, value]) => (
                            <div key={label}>
                              <dt>{label}</dt>
                              <dd>{value}</dd>
                            </div>
                          ))}
                        </dl>
                      </td>
                    </tr>
                  )}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      )}
    </>
  );
}
