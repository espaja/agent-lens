import { memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, RotateCcw, Save, Search } from "lucide-react";
import { saveUsagePricing } from "../../api/usageClient";
import { t, type Locale } from "../../i18n/locale";
import type {
  UsageAgentRow,
  UsageBillingBlock,
  UsageCurrency,
  UsageLogItem,
  UsageModelRow,
  UsagePricingEntry,
  UsageWorkspaceRow,
} from "../../types/usage";
import { useRovingTabs } from "../ui/useRovingTabs";
import { FloatingTip } from "./primitives/FloatingTip";
import { useHeadlessTable, type ColumnAccessor } from "./primitives/useHeadlessTable";
import {
  agentDotClass,
  formatCount,
  formatCurrency,
  formatLocalDateTime,
  formatRemainingMinutes,
  formatTokens,
} from "./format";

export type UsageDetailTab = "models" | "agents" | "blocks" | "logs" | "pricing";
const DETAIL_TABS: readonly UsageDetailTab[] = ["models", "agents", "blocks", "logs", "pricing"];

type ModelSortKey = "model" | "requests" | "input" | "output" | "cacheRead" | "cacheHit" | "tps" | "cost";
type LogSortKey = "time" | "model" | "input" | "output" | "cacheRead" | "cacheHit" | "tps" | "cost";

const MODEL_COLUMNS: readonly ColumnAccessor<UsageModelRow, ModelSortKey>[] = [
  { key: "model", getValue: (r) => r.model },
  { key: "requests", getValue: (r) => r.requests },
  { key: "input", getValue: (r) => r.inputTokens },
  { key: "output", getValue: (r) => r.outputTokens },
  { key: "cacheRead", getValue: (r) => r.cacheReadTokens },
  { key: "cacheHit", getValue: (r) => r.cacheHitRate },
  { key: "tps", getValue: (r) => r.avgEffectiveTps ?? -1 },
  { key: "cost", getValue: (r) => r.costUsd },
];

const LOG_COLUMNS: readonly ColumnAccessor<UsageLogItem, LogSortKey>[] = [
  { key: "time", getValue: (r) => r.tsMs },
  { key: "model", getValue: (r) => r.model },
  { key: "input", getValue: (r) => r.inputTokens },
  { key: "output", getValue: (r) => r.outputTokens },
  { key: "cacheRead", getValue: (r) => r.cacheReadTokens },
  { key: "cacheHit", getValue: (r) => r.cacheHitRate },
  { key: "tps", getValue: (r) => r.effectiveTps ?? -1 },
  { key: "cost", getValue: (r) => r.costUsd },
];

export interface UsageTablesProps {
  activeTab: UsageDetailTab;
  inspectSequence?: number;
  onChangeTab: (tab: UsageDetailTab) => void;
  byModel: UsageModelRow[];
  byAgent: UsageAgentRow[];
  byWorkspace: UsageWorkspaceRow[];
  blocks: UsageBillingBlock[];
  logs: {
    total: number;
    limit: number;
    offset: number;
    items: UsageLogItem[];
  };
  pricingCatalog: UsagePricingEntry[];
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  mockState: string | null;
  locale: Locale;
  onSelectModelFilter: (model: string) => void;
  onSelectAgentFilter: (agent: string) => void;
  onSelectWorkspaceFilter: (workspaceId: string) => void;
  onSelectLog: (item: UsageLogItem) => void;
  onPageOffsetChange: (nextOffset: number) => void;
  onPricingSaved: (action: "save" | "reset") => void;
}

function matchBadgeLabel(match: string, locale: Locale): string {
  if (match === "custom") return t("usage.pricing.matchCustom", undefined, locale);
  if (match === "exact") return t("usage.pricing.matchExact", undefined, locale);
  if (match === "family") return t("usage.pricing.matchFamily", undefined, locale);
  if (match === "provider") return t("usage.pricing.matchProvider", undefined, locale);
  return t("usage.pricing.matchUnknown", undefined, locale);
}

function SortIcon({ active, dir }: { active: boolean; dir: "asc" | "desc" }) {
  if (!active) return null;
  return dir === "asc" ? <ArrowUp size={11} aria-hidden="true" /> : <ArrowDown size={11} aria-hidden="true" />;
}

const EMPTY_MODELS: readonly UsageModelRow[] = [];
const EMPTY_LOGS: readonly UsageLogItem[] = [];

export const UsageTables = memo(function UsageTables({
  activeTab,
  inspectSequence,
  onChangeTab,
  byModel,
  byAgent,
  byWorkspace,
  blocks,
  logs,
  pricingCatalog,
  currency,
  exchangeRates,
  mockState,
  locale,
  onSelectModelFilter,
  onSelectAgentFilter,
  onSelectWorkspaceFilter,
  onSelectLog,
  onPageOffsetChange,
  onPricingSaved,
}: UsageTablesProps) {
  const { getTabProps, getPanelProps } = useRovingTabs<UsageDetailTab>({
    tabs: DETAIL_TABS,
    activeTab,
    onSelect: onChangeTab,
  });

  const modelTable = useHeadlessTable<UsageModelRow, ModelSortKey>({
    rows: activeTab === "models" ? byModel : EMPTY_MODELS,
    columns: MODEL_COLUMNS,
    initialSortKey: "cost",
    initialSortDir: "desc",
    searchFilter: (r, q) =>
      r.model.toLowerCase().includes(q) || r.agents.some((a) => a.toLowerCase().includes(q)),
  });

  const logTable = useHeadlessTable<UsageLogItem, LogSortKey>({
    rows: activeTab === "logs" ? logs.items : EMPTY_LOGS,
    columns: LOG_COLUMNS,
    initialSortKey: "time",
    initialSortDir: "desc",
    searchFilter: (r, q) =>
      r.model.toLowerCase().includes(q) ||
      r.agentLabel.toLowerCase().includes(q) ||
      r.workspaceLabel.toLowerCase().includes(q),
  });

  const lastInspection = useRef(0);
  const panel = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    if (!inspectSequence || inspectSequence === lastInspection.current || activeTab !== "logs") return;
    lastInspection.current = inspectSequence;
    logTable.setSearchQuery("");
    panel.current?.querySelector<HTMLButtonElement>('[role="tab"][aria-selected="true"]')?.focus({ preventScroll:true });
    panel.current?.scrollIntoView({ block: "start" });
  }, [inspectSequence, activeTab, logTable.setSearchQuery]);

  const [cols, setCols] = useState({
    workspace: true,
    input: true,
    output: true,
    cacheRead: true,
    cacheWrite: false,
    reasoning: false,
    cacheHit: true,
    tps: true,
  });

  const [draftCurrency, setDraftCurrency] = useState<UsageCurrency>(currency);
  const [draftFx, setDraftFx] = useState<Record<UsageCurrency, string>>({
    USD: "1",
    CNY: String(exchangeRates.CNY ?? 7.25),
    EUR: String(exchangeRates.EUR ?? 0.92),
    JPY: String(exchangeRates.JPY ?? 152),
  });
  const [draftModels, setDraftModels] = useState<
    Record<string, { input: string; output: string; cacheRead: string; cacheWrite: string }>
  >({});
  const [pricingSaving, setPricingSaving] = useState(false);
  const [pricingMsg, setPricingMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  useEffect(() => {
    setDraftCurrency(currency);
    setDraftFx({
      USD: "1",
      CNY: String(exchangeRates.CNY ?? 7.25),
      EUR: String(exchangeRates.EUR ?? 0.92),
      JPY: String(exchangeRates.JPY ?? 152),
    });
  }, [currency, exchangeRates]);

  const setModelField = (
    model: string,
    field: "input" | "output" | "cacheRead" | "cacheWrite",
    value: string,
    base: UsagePricingEntry,
  ) => {
    setDraftModels((prev) => ({
      ...prev,
      [model]: {
        input: prev[model]?.input ?? String(base.input),
        output: prev[model]?.output ?? String(base.output),
        cacheRead: prev[model]?.cacheRead ?? String(base.cacheRead),
        cacheWrite: prev[model]?.cacheWrite ?? String(base.cacheWrite),
        [field]: value,
      },
    }));
  };

  const handleSavePricing = async () => {
    if (mockState) {
      setPricingMsg({ kind: "err", text: t("usage.pricing.mockReadOnly", undefined, locale) });
      return;
    }
    setPricingSaving(true);
    setPricingMsg(null);
    try {
      const customModels: Record<
        string,
        { input: number; output: number; cacheRead: number; cacheWrite: number }
      > = {};
      for (const [m, vals] of Object.entries(draftModels)) {
        customModels[m] = {
          input: Math.max(0, Number(vals.input) || 0),
          output: Math.max(0, Number(vals.output) || 0),
          cacheRead: Math.max(0, Number(vals.cacheRead) || 0),
          cacheWrite: Math.max(0, Number(vals.cacheWrite) || 0),
        };
      }
      await saveUsagePricing({
        action: "save",
        currency: draftCurrency,
        exchangeRates: {
          CNY: Number(draftFx.CNY) || 7.25,
          EUR: Number(draftFx.EUR) || 0.92,
          JPY: Number(draftFx.JPY) || 152,
        },
        customModels,
      });
      setDraftModels({});
      setPricingMsg({ kind: "ok", text: t("usage.pricing.saved", undefined, locale) });
      onPricingSaved("save");
    } catch (err) {
      setPricingMsg({
        kind: "err",
        text: err instanceof Error ? err.message : t("usage.status.error", undefined, locale),
      });
    } finally {
      setPricingSaving(false);
    }
  };

  const handleResetPricing = async () => {
    if (mockState) {
      setPricingMsg({ kind: "err", text: t("usage.pricing.mockReadOnly", undefined, locale) });
      return;
    }
    setPricingSaving(true);
    setPricingMsg(null);
    try {
      await saveUsagePricing({ action: "reset" });
      setDraftModels({});
      setPricingMsg({ kind: "ok", text: t("usage.pricing.resetDone", undefined, locale) });
      onPricingSaved("reset");
    } catch (err) {
      setPricingMsg({
        kind: "err",
        text: err instanceof Error ? err.message : t("usage.status.error", undefined, locale),
      });
    } finally {
      setPricingSaving(false);
    }
  };

  const tabCounts: Record<UsageDetailTab, number | null> = {
    models: byModel.length,
    agents: byAgent.filter((a) => a.requests > 0).length,
    blocks: blocks.length,
    logs: logs.total,
    pricing: null,
  };

  const fromIdx = logs.total === 0 ? 0 : logs.offset + 1;
  const toIdx = Math.min(logs.total, logs.offset + logs.items.length);

  return (
    <section ref={panel} className="usg-panel" data-slot="usage-detail-tabs">
      <div className="usg-tabs-bar">
        <div className="usg-tablist" role="tablist" aria-label={t("usage.tabs.aria", undefined, locale)}>
          {DETAIL_TABS.map((tab) => {
            const cnt = tabCounts[tab];
            return (
              <button
                key={tab}
                type="button"
                className="usg-tab-btn"
                {...getTabProps(tab)}
                onClick={() => onChangeTab(tab)}
              >
                {t(`usage.tab.${tab}`, undefined, locale)}
                {cnt !== null && <span className="mono"> ({formatCount(cnt)})</span>}
              </button>
            );
          })}
        </div>

        {(activeTab === "models" || activeTab === "logs") && (
          <label className="usg-table-search">
            <Search size={13} aria-hidden="true" />
            <input
              type="search"
              placeholder={t("usage.table.searchPlaceholder", undefined, locale)}
              value={activeTab === "models" ? modelTable.searchQuery : logTable.searchQuery}
              onChange={(e) => {
                if (activeTab === "models") modelTable.setSearchQuery(e.target.value);
                else logTable.setSearchQuery(e.target.value);
              }}
            />
          </label>
        )}
      </div>

      {/* Tab 1: Sortable Models Table */}
      {activeTab === "models" && (
        <div {...getPanelProps("models")}>
          {modelTable.sortedRows.length === 0 ? (
            <div className="usg-empty">{t("usage.status.empty", undefined, locale)}</div>
          ) : (
            <div className="usg-table-wrap">
              <table className="usg-table">
                <thead>
                  <tr>
                    <th aria-sort={modelTable.ariaSort("model")}>
                      <button type="button" className="usg-th-sort" onClick={() => modelTable.toggleSort("model")}>
                        {t("usage.col.model", undefined, locale)}
                        <SortIcon active={modelTable.sortKey === "model"} dir={modelTable.sortDir} />
                      </button>
                    </th>
                    <th>{t("usage.col.agent", undefined, locale)}</th>
                    <th className="is-num" aria-sort={modelTable.ariaSort("requests")}>
                      <button type="button" className="usg-th-sort is-num" onClick={() => modelTable.toggleSort("requests")}>
                        {t("usage.col.requests", undefined, locale)}
                        <SortIcon active={modelTable.sortKey === "requests"} dir={modelTable.sortDir} />
                      </button>
                    </th>
                    <th className="is-num" aria-sort={modelTable.ariaSort("input")}>
                      <button type="button" className="usg-th-sort is-num" onClick={() => modelTable.toggleSort("input")}>
                        {t("usage.col.input", undefined, locale)}
                        <SortIcon active={modelTable.sortKey === "input"} dir={modelTable.sortDir} />
                      </button>
                    </th>
                    <th className="is-num" aria-sort={modelTable.ariaSort("output")}>
                      <button type="button" className="usg-th-sort is-num" onClick={() => modelTable.toggleSort("output")}>
                        {t("usage.col.output", undefined, locale)}
                        <SortIcon active={modelTable.sortKey === "output"} dir={modelTable.sortDir} />
                      </button>
                    </th>
                    <th className="is-num" aria-sort={modelTable.ariaSort("cacheRead")}>
                      <button type="button" className="usg-th-sort is-num" onClick={() => modelTable.toggleSort("cacheRead")}>
                        {t("usage.col.cacheRead", undefined, locale)}
                        <SortIcon active={modelTable.sortKey === "cacheRead"} dir={modelTable.sortDir} />
                      </button>
                    </th>
                    <th className="is-num" aria-sort={modelTable.ariaSort("cacheHit")}>
                      <button type="button" className="usg-th-sort is-num" onClick={() => modelTable.toggleSort("cacheHit")}>
                        {t("usage.col.cacheHit", undefined, locale)}
                        <SortIcon active={modelTable.sortKey === "cacheHit"} dir={modelTable.sortDir} />
                      </button>
                    </th>
                    <th className="is-num" aria-sort={modelTable.ariaSort("tps")}>
                      <FloatingTip content={t("usage.tps.tip", undefined, locale)}>
                        <button type="button" className="usg-th-sort is-num" onClick={() => modelTable.toggleSort("tps")}>
                          {t("usage.tps.col", undefined, locale)}
                          <SortIcon active={modelTable.sortKey === "tps"} dir={modelTable.sortDir} />
                        </button>
                      </FloatingTip>
                    </th>
                    <th className="is-num" aria-sort={modelTable.ariaSort("cost")}>
                      <button type="button" className="usg-th-sort is-num" onClick={() => modelTable.toggleSort("cost")}>
                        {t("usage.col.cost", undefined, locale)}
                        <SortIcon active={modelTable.sortKey === "cost"} dir={modelTable.sortDir} />
                      </button>
                    </th>
                    <th className="is-num">{t("usage.col.share", undefined, locale)}</th>
                  </tr>
                </thead>
                <tbody>
                  {modelTable.sortedRows.map((row) => (
                    <tr
                      key={row.model}
                      className="is-clickable"
                      onClick={() => onSelectModelFilter(row.model)}
                    >
                      <td>
                        <span className="usg-model-cell" title={row.model}>
                          <span className={agentDotClass(row.agent)} aria-hidden="true" />
                          {row.model}
                        </span>
                      </td>
                      <td>
                        <span className="usg-badge">{row.agents.join(", ")}</span>
                      </td>
                      <td className="is-num">{formatCount(row.requests)}</td>
                      <td className="is-num">{formatTokens(row.inputTokens)}</td>
                      <td className="is-num">{formatTokens(row.outputTokens)}</td>
                      <td className="is-num">{formatTokens(row.cacheReadTokens)}</td>
                      <td className="is-num">{row.cacheHitRate.toFixed(1)}%</td>
                      <td className="is-num">
                        {row.avgEffectiveTps != null ? `~${row.avgEffectiveTps.toFixed(1)}` : "—"}
                      </td>
                      <td className="is-num">
                        <strong>{formatCurrency(row.costUsd, currency, exchangeRates)}</strong>
                      </td>
                      <td className="is-num">
                        <span className="usg-share-bar">
                          <span className="usg-share-track" aria-hidden="true">
                            <span
                              className="usg-share-fill"
                              style={{ width: `${Math.min(100, Math.max(2, row.shareCost))}%` }}
                            />
                          </span>
                          <span>{row.shareCost.toFixed(1)}%</span>
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* Tab 2: Agents & Workspaces */}
      {activeTab === "agents" && (
        <div {...getPanelProps("agents")} className="usg-split-grid">
          <div className="usg-subcard-list">
            <h3 className="usg-panel-title">{t("usage.section.byAgent", undefined, locale)}</h3>
            {byAgent.map((ag) => (
              <div key={ag.agent} className="usg-agent-row">
                <div className="usg-agent-row-top">
                  <button
                    type="button"
                    className="usg-agent-name"
                    onClick={() => onSelectAgentFilter(ag.agent)}
                  >
                    <span className={agentDotClass(ag.agent)} aria-hidden="true" />
                    {ag.label}
                  </button>
                  <strong className="mono">{formatCurrency(ag.costUsd, currency, exchangeRates)}</strong>
                </div>
                <div className="usg-meter-track" aria-hidden="true">
                  <div
                    className="usg-meter-fill is-mono"
                    style={{ width: `${Math.min(100, Math.max(0, ag.shareCost))}%` }}
                  />
                </div>
                <div className="usg-agent-meta">
                  <span>
                    {formatTokens(ag.totalTokens)} tok · {formatCount(ag.requests)}{" "}
                    {t("usage.col.requests", undefined, locale)} · {formatCount(ag.sessions)}{" "}
                    {t("usage.col.sessions", undefined, locale)}
                  </span>
                  <span className="mono">
                    {ag.avgEffectiveTps != null ? `~${ag.avgEffectiveTps.toFixed(1)} t/s · ` : ""}
                    {ag.cacheHitRate.toFixed(1)}% {t("usage.col.cacheHit", undefined, locale)}
                  </span>
                </div>
              </div>
            ))}
          </div>

          <div className="usg-subcard-list">
            <h3 className="usg-panel-title">{t("usage.section.byWorkspace", undefined, locale)}</h3>
            {byWorkspace.length === 0 ? (
              <div className="usg-empty">{t("usage.status.empty", undefined, locale)}</div>
            ) : (
              byWorkspace.slice(0, 12).map((ws) => (
                <div key={ws.workspaceId} className="usg-agent-row">
                  <div className="usg-agent-row-top">
                    <button
                      type="button"
                      className="usg-agent-name"
                      onClick={() => onSelectWorkspaceFilter(ws.workspaceId)}
                    >
                      {ws.workspaceLabel}
                    </button>
                    <strong className="mono">{formatCurrency(ws.costUsd, currency, exchangeRates)}</strong>
                  </div>
                  <div className="usg-meter-track" aria-hidden="true">
                    <div
                      className="usg-meter-fill is-mono"
                      style={{ width: `${Math.min(100, Math.max(0, ws.shareCost))}%` }}
                    />
                  </div>
                  <div className="usg-agent-meta">
                    <span>
                      {formatTokens(ws.totalTokens)} tok · {formatCount(ws.requests)}{" "}
                      {t("usage.col.requests", undefined, locale)} · {formatCount(ws.sessions)}{" "}
                      {t("usage.col.sessions", undefined, locale)}
                    </span>
                    <span className="mono">{ws.topModel || "—"}</span>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      )}

      {/* Tab 3: 5-Hour Billing Blocks */}
      {activeTab === "blocks" && (
        <div {...getPanelProps("blocks")}>
          {blocks.length === 0 ? (
            <div className="usg-empty">{t("usage.status.empty", undefined, locale)}</div>
          ) : (
            <div className="usg-table-wrap">
              <table className="usg-table">
                <thead>
                  <tr>
                    <th>{t("usage.col.window", undefined, locale)}</th>
                    <th>{t("usage.col.status", undefined, locale)}</th>
                    <th>{t("usage.col.model", undefined, locale)}</th>
                    <th className="is-num">{t("usage.col.requests", undefined, locale)}</th>
                    <th className="is-num">{t("usage.col.totalTokens", undefined, locale)}</th>
                    <th className="is-num">{t("usage.tps.col", undefined, locale)}</th>
                    <th className="is-num">{t("usage.col.burnRate", undefined, locale)}</th>
                    <th className="is-num">{t("usage.col.cost", undefined, locale)}</th>
                  </tr>
                </thead>
                <tbody>
                  {blocks.map((b) => (
                    <tr key={b.id}>
                      <td className="mono">
                        {formatLocalDateTime(b.startIso).slice(0, 11)} → {formatLocalDateTime(b.endIso).slice(6, 11)}
                      </td>
                      <td>
                        <span className={`usg-badge${b.isActive ? " is-live" : ""}`}>
                          {b.isActive
                            ? t(
                                "usage.pulse.blockActive",
                                { left: formatRemainingMinutes(b.remainingMinutes, locale) },
                                locale,
                              )
                            : "5h"}
                        </span>
                      </td>
                      <td className="mono">{b.models.slice(0, 2).join(", ")}</td>
                      <td className="is-num">{formatCount(b.requests)}</td>
                      <td className="is-num">{formatTokens(b.totalTokens)}</td>
                      <td className="is-num">
                        {b.avgEffectiveTps != null ? `~${b.avgEffectiveTps.toFixed(1)}` : "—"}
                      </td>
                      <td className="is-num">{formatTokens(b.burnRateTokensPerHour)}/h</td>
                      <td className="is-num">
                        <strong>{formatCurrency(b.costUsd, currency, exchangeRates)}</strong>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* Tab 4: Sortable Request Logs */}
      {activeTab === "logs" && (
        <div {...getPanelProps("logs")} className="usg-subcard-list">
          <div className="usg-log-controls">
            <span className="usg-panel-sub">{t("usage.logs.localNote", undefined, locale)}</span>
            <div className="usg-col-toggles" aria-label={t("usage.logs.columns", undefined, locale)}>
              {(
                [
                  ["workspace", "usage.col.workspace"],
                  ["input", "usage.col.input"],
                  ["output", "usage.col.output"],
                  ["cacheRead", "usage.col.cacheRead"],
                  ["cacheWrite", "usage.col.cacheWrite"],
                  ["reasoning", "usage.col.reasoning"],
                  ["cacheHit", "usage.col.cacheHit"],
                  ["tps", "usage.tps.col"],
                ] as const
              ).map(([key, labelKey]) => (
                <label key={key} className="usg-col-toggle">
                  <input
                    type="checkbox"
                    checked={cols[key]}
                    onChange={(e) => setCols((prev) => ({ ...prev, [key]: e.target.checked }))}
                  />
                  <span>{t(labelKey, undefined, locale)}</span>
                </label>
              ))}
            </div>
          </div>

          {logTable.sortedRows.length === 0 ? (
            <div className="usg-empty">{t("usage.status.empty", undefined, locale)}</div>
          ) : (
            <>
              <div className="usg-table-wrap">
                <table className="usg-table">
                  <thead>
                    <tr>
                      <th aria-sort={logTable.ariaSort("time")}>
                        <button type="button" className="usg-th-sort" onClick={() => logTable.toggleSort("time")}>
                          {t("usage.col.time", undefined, locale)}
                          <SortIcon active={logTable.sortKey === "time"} dir={logTable.sortDir} />
                        </button>
                      </th>
                      <th>{t("usage.col.agent", undefined, locale)}</th>
                      <th aria-sort={logTable.ariaSort("model")}>
                        <button type="button" className="usg-th-sort" onClick={() => logTable.toggleSort("model")}>
                          {t("usage.col.model", undefined, locale)}
                          <SortIcon active={logTable.sortKey === "model"} dir={logTable.sortDir} />
                        </button>
                      </th>
                      {cols.workspace && <th>{t("usage.col.workspace", undefined, locale)}</th>}
                      {cols.input && (
                        <th className="is-num" aria-sort={logTable.ariaSort("input")}>
                          <button type="button" className="usg-th-sort is-num" onClick={() => logTable.toggleSort("input")}>
                            {t("usage.col.input", undefined, locale)}
                            <SortIcon active={logTable.sortKey === "input"} dir={logTable.sortDir} />
                          </button>
                        </th>
                      )}
                      {cols.output && (
                        <th className="is-num" aria-sort={logTable.ariaSort("output")}>
                          <button type="button" className="usg-th-sort is-num" onClick={() => logTable.toggleSort("output")}>
                            {t("usage.col.output", undefined, locale)}
                            <SortIcon active={logTable.sortKey === "output"} dir={logTable.sortDir} />
                          </button>
                        </th>
                      )}
                      {cols.cacheRead && (
                        <th className="is-num" aria-sort={logTable.ariaSort("cacheRead")}>
                          <button type="button" className="usg-th-sort is-num" onClick={() => logTable.toggleSort("cacheRead")}>
                            {t("usage.col.cacheRead", undefined, locale)}
                            <SortIcon active={logTable.sortKey === "cacheRead"} dir={logTable.sortDir} />
                          </button>
                        </th>
                      )}
                      {cols.cacheWrite && <th className="is-num">{t("usage.col.cacheWrite", undefined, locale)}</th>}
                      {cols.reasoning && <th className="is-num">{t("usage.col.reasoning", undefined, locale)}</th>}
                      {cols.cacheHit && (
                        <th className="is-num" aria-sort={logTable.ariaSort("cacheHit")}>
                          <button type="button" className="usg-th-sort is-num" onClick={() => logTable.toggleSort("cacheHit")}>
                            {t("usage.col.cacheHit", undefined, locale)}
                            <SortIcon active={logTable.sortKey === "cacheHit"} dir={logTable.sortDir} />
                          </button>
                        </th>
                      )}
                      {cols.tps && (
                        <th className="is-num" aria-sort={logTable.ariaSort("tps")}>
                          <button type="button" className="usg-th-sort is-num" onClick={() => logTable.toggleSort("tps")}>
                            {t("usage.tps.col", undefined, locale)}
                            <SortIcon active={logTable.sortKey === "tps"} dir={logTable.sortDir} />
                          </button>
                        </th>
                      )}
                      <th className="is-num" aria-sort={logTable.ariaSort("cost")}>
                        <button type="button" className="usg-th-sort is-num" onClick={() => logTable.toggleSort("cost")}>
                          {t("usage.col.cost", undefined, locale)}
                          <SortIcon active={logTable.sortKey === "cost"} dir={logTable.sortDir} />
                        </button>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {logTable.sortedRows.map((row) => (
                      <tr
                        key={row.id}
                        className="is-clickable"
                        onClick={() => onSelectLog(row)}
                      >
                        <td className="mono">{formatLocalDateTime(row.tsIso)}</td>
                        <td>
                          <span className={agentDotClass(row.agent)} aria-hidden="true" /> {row.agentLabel}
                        </td>
                        <td>
                          <span className="usg-model-cell" title={row.model}>
                            {row.model}
                          </span>
                        </td>
                        {cols.workspace && <td>{row.workspaceLabel}</td>}
                        {cols.input && <td className="is-num">{formatTokens(row.inputTokens)}</td>}
                        {cols.output && <td className="is-num">{formatTokens(row.outputTokens)}</td>}
                        {cols.cacheRead && <td className="is-num">{formatTokens(row.cacheReadTokens)}</td>}
                        {cols.cacheWrite && <td className="is-num">{formatTokens(row.cacheWriteTokens)}</td>}
                        {cols.reasoning && <td className="is-num">{formatTokens(row.reasoningTokens)}</td>}
                        {cols.cacheHit && <td className="is-num">{row.cacheHitRate.toFixed(1)}%</td>}
                        {cols.tps && (
                          <td className="is-num">
                            {row.effectiveTps != null ? `~${row.effectiveTps.toFixed(1)}` : "—"}
                          </td>
                        )}
                        <td className="is-num">
                          <strong>{formatCurrency(row.costUsd, currency, exchangeRates)}</strong>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <div className="usg-pagination">
                <span>
                  {t(
                    "usage.logs.showing",
                    { from: formatCount(fromIdx), to: formatCount(toIdx), total: formatCount(logs.total) },
                    locale,
                  )}
                </span>
                <div className="usg-toolbar-group">
                  <button
                    type="button"
                    className="usg-sync-btn"
                    disabled={logs.offset <= 0}
                    onClick={() => onPageOffsetChange(Math.max(0, logs.offset - logs.limit))}
                  >
                    {t("usage.action.prev", undefined, locale)}
                  </button>
                  <button
                    type="button"
                    className="usg-sync-btn"
                    disabled={logs.offset + logs.limit >= logs.total}
                    onClick={() => onPageOffsetChange(logs.offset + logs.limit)}
                  >
                    {t("usage.action.next", undefined, locale)}
                  </button>
                </div>
              </div>
            </>
          )}
        </div>
      )}

      {/* Tab 5: Pricing & Currency */}
      {activeTab === "pricing" && (
        <div {...getPanelProps("pricing")} className="usg-subcard-list">
          <div className="usg-pricing-bar">
            <div className="usg-fx-grid">
              <label className="usg-fx-field">
                <span>{t("usage.pricing.currency", undefined, locale)}</span>
                <select
                  className="usg-select"
                  value={draftCurrency}
                  onChange={(e) => setDraftCurrency(e.target.value as UsageCurrency)}
                >
                  {(["USD", "CNY", "EUR", "JPY"] as const).map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </label>
              {(["CNY", "EUR", "JPY"] as const).map((cur) => (
                <label key={cur} className="usg-fx-field">
                  <span className="mono">1 USD =</span>
                  <input
                    type="number"
                    step="0.01"
                    min="0.01"
                    className="usg-input"
                    aria-label={`${cur} exchange rate`}
                    value={draftFx[cur]}
                    onChange={(e) => setDraftFx((prev) => ({ ...prev, [cur]: e.target.value }))}
                  />
                  <span className="mono">{cur}</span>
                </label>
              ))}
            </div>
            <div className="usg-toolbar-group">
              <button
                type="button"
                className="usg-sync-btn"
                disabled={pricingSaving}
                onClick={handleResetPricing}
              >
                <RotateCcw size={13} aria-hidden="true" />
                {t("usage.action.resetPricing", undefined, locale)}
              </button>
              <button
                type="button"
                className="usg-primary-btn"
                disabled={pricingSaving}
                onClick={handleSavePricing}
              >
                <Save size={13} aria-hidden="true" />
                {t("usage.action.savePricing", undefined, locale)}
              </button>
            </div>
          </div>

          <p className="usg-panel-sub">{t("usage.pricing.note", undefined, locale)}</p>
          {pricingMsg && (
            <div className={`usg-notice${pricingMsg.kind === "err" ? " is-error" : ""}`} role="status">
              {pricingMsg.text}
            </div>
          )}

          <div className="usg-table-wrap">
            <table className="usg-table">
              <thead>
                <tr>
                  <th>{t("usage.col.model", undefined, locale)}</th>
                  <th>{t("usage.drawer.pricingRule", undefined, locale)}</th>
                  <th className="is-num">{t("usage.col.input", undefined, locale)} ($/1M)</th>
                  <th className="is-num">{t("usage.col.output", undefined, locale)} ($/1M)</th>
                  <th className="is-num">{t("usage.col.cacheRead", undefined, locale)} ($/1M)</th>
                  <th className="is-num">{t("usage.col.cacheWrite", undefined, locale)} ($/1M)</th>
                </tr>
              </thead>
              <tbody>
                {pricingCatalog.map((entry) => {
                  const edited = draftModels[entry.model];
                  return (
                    <tr key={entry.model}>
                      <td className="mono">{entry.model}</td>
                      <td>
                        <span className={`usg-badge${entry.isCustom ? " is-live" : ""}`}>
                          {matchBadgeLabel(entry.matchKind, locale)}
                        </span>
                      </td>
                      {(["input", "output", "cacheRead", "cacheWrite"] as const).map((field) => (
                        <td key={field} className="is-num">
                          <input
                            type="number"
                            step="0.01"
                            min="0"
                            className="usg-input"
                            aria-label={`${entry.model} ${field}`}
                            value={edited ? edited[field] : String(entry[field])}
                            onChange={(e) => setModelField(entry.model, field, e.target.value, entry)}
                          />
                        </td>
                      ))}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  );
});
