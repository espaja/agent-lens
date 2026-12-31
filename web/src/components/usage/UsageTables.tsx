import { memo, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { RotateCcw, Save } from "lucide-react";
import { saveUsagePricing } from "../../api/usageClient";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageDashboardResponse, UsagePricingEntry } from "../../types/usage";
import { useRovingTabs } from "../ui/useRovingTabs";
import { pricingRuleLabel, UsageRequests, type RequestPlace } from "./UsageRequests";
import {
  formatCount,
  formatCurrency,
  formatLocalDateTime,
  formatRemainingMinutes,
  formatTokens,
} from "./format";

export const usageDetailTabs = ["logs", "live", "calendar", "blocks", "pricing"] as const;
export type UsageDetailTab = (typeof usageDetailTabs)[number];

type Props = {
  activeTab: UsageDetailTab;
  inspectSequence?: number;
  onChangeTab: (tab: UsageDetailTab) => void;
  data: UsageDashboardResponse;
  queryKey: string;
  live: ReactNode;
  calendar: ReactNode;
  currency: UsageCurrency;
  mockState: string | null;
  locale: Locale;
  saved?: RequestPlace;
  onOpenSession: (id: string, place: RequestPlace) => void;
  onPageOffsetChange: (nextOffset: number) => void;
  onPricingSaved: (action: "save" | "reset") => void;
};

export const UsageTables = memo(function UsageTables({
  activeTab,
  inspectSequence,
  onChangeTab,
  data,
  queryKey,
  live,
  calendar,
  currency,
  mockState,
  locale,
  saved,
  onOpenSession,
  onPageOffsetChange,
  onPricingSaved,
}: Props) {
  const zh = locale === "zh-CN";
  const { logs, blocks, pricingCatalog, exchangeRates } = data;
  const { getTabProps, getPanelProps } = useRovingTabs({
    tabs: usageDetailTabs,
    activeTab,
    onSelect: onChangeTab,
  });
  const panel = useRef<HTMLElement>(null);
  const lastInspection = useRef(0);
  useLayoutEffect(() => {
    if (!inspectSequence || inspectSequence === lastInspection.current || activeTab !== "logs") return;
    lastInspection.current = inspectSequence;
    const tab = panel.current?.querySelector<HTMLButtonElement>('[role="tab"][aria-selected="true"]');
    tab?.focus({ preventScroll: true });
    panel.current?.scrollIntoView({ block: "start" });
  }, [inspectSequence, activeTab]);

  const pricingDirty = useRef(false);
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
    if (pricingDirty.current) return;
    setDraftCurrency(currency);
    setDraftFx({
      USD: "1",
      CNY: String(exchangeRates.CNY ?? 7.25),
      EUR: String(exchangeRates.EUR ?? 0.92),
      JPY: String(exchangeRates.JPY ?? 152),
    });
  }, [currency, exchangeRates.CNY, exchangeRates.EUR, exchangeRates.JPY]);

  const setModelField = (
    model: string,
    field: "input" | "output" | "cacheRead" | "cacheWrite",
    value: string,
    base: UsagePricingEntry,
  ) => {
    pricingDirty.current = true;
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
      const saved = await saveUsagePricing({
        action: "save",
        currency: draftCurrency,
        exchangeRates: {
          CNY: Number(draftFx.CNY) || 7.25,
          EUR: Number(draftFx.EUR) || 0.92,
          JPY: Number(draftFx.JPY) || 152,
        },
        customModels,
      });
      pricingDirty.current = false;
      setDraftCurrency(saved.currency);
      setDraftFx({
        USD: "1",
        CNY: String(saved.exchangeRates.CNY),
        EUR: String(saved.exchangeRates.EUR),
        JPY: String(saved.exchangeRates.JPY),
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
      const saved = await saveUsagePricing({ action: "reset" });
      pricingDirty.current = false;
      setDraftCurrency(saved.currency);
      setDraftFx({
        USD: "1",
        CNY: String(saved.exchangeRates.CNY),
        EUR: String(saved.exchangeRates.EUR),
        JPY: String(saved.exchangeRates.JPY),
      });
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

  const tabs = zh
    ? {
        logs: "请求明细",
        live: "实时与配额",
        calendar: "年度日历",
        blocks: "5 小时周期",
        pricing: "定价与汇率",
      }
    : { logs: "Requests", live: "Live & quotas", calendar: "Year", blocks: "5h blocks", pricing: "Pricing" };
  return (
    <section ref={panel} className="usg-panel" data-slot="usage-detail-tabs">
      <div className="usg-tablist" role="tablist" aria-label={t("usage.tabs.aria", undefined, locale)}>
        {usageDetailTabs.map((tab) => (
          <button
            key={tab}
            type="button"
            {...getTabProps(tab)}
            className="usg-tab-btn"
            onClick={() => onChangeTab(tab)}
          >
            {tabs[tab]}
            {tab === "logs" && <span>{formatCount(logs.total)}</span>}
            {tab === "live" && !!data.liveSummary?.runningCount && (
              <span>{data.liveSummary.runningCount}</span>
            )}
            {tab === "live" && data.quotas.some((q) => !q.stale && q.usedPercent >= 85) && (
              <strong aria-label={zh ? "配额已使用至少 85%" : "Quota usage at or above 85%"}>!</strong>
            )}
          </button>
        ))}
      </div>
      {activeTab === "logs" && (
        <div {...getPanelProps("logs")}>
          <UsageRequests
            key={queryKey}
            saved={saved}
            logs={logs}
            currency={currency}
            exchangeRates={exchangeRates}
            locale={locale}
            onOpenSession={onOpenSession}
            onPage={onPageOffsetChange}
          />
        </div>
      )}
      {activeTab === "live" && (
        <div {...getPanelProps("live")} className="usg-account">
          <p className="usg-panel-sub">
            {zh
              ? "全部本机会话与最近记录的账户配额"
              : "All local sessions and the latest account quota records"}
          </p>
          {live}
        </div>
      )}
      {activeTab === "calendar" && <div {...getPanelProps("calendar")}>{calendar}</div>}
      {activeTab === "blocks" && (
        <div {...getPanelProps("blocks")}>
          <p className="usg-panel-sub">
            {data.range === "today" || data.range === "24h"
              ? zh
                ? "显示近 7 天内最近的 30 个周期。"
                : "Up to 30 recent blocks from the last 7 days."
              : zh
                ? "显示所选时段内最近的 30 个周期。"
                : "Up to 30 recent blocks in the selected range."}
          </p>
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
                        {formatLocalDateTime(b.startIso).slice(0, 11)} →{" "}
                        {formatLocalDateTime(b.endIso).slice(
                          formatLocalDateTime(b.startIso).slice(0, 5) ===
                            formatLocalDateTime(b.endIso).slice(0, 5)
                            ? 6
                            : 0,
                          11,
                        )}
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
                      <td className="mono" title={b.models.join(", ")}>
                        {b.models.slice(0, 2).join(", ")}
                        {b.models.length > 2 && " +" + (b.models.length - 2)}
                      </td>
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

      {activeTab === "pricing" && (
        <div {...getPanelProps("pricing")} className="usg-subcard-list">
          <div className="usg-pricing-bar">
            <div className="usg-fx-grid">
              <label className="usg-fx-field">
                <span>{t("usage.pricing.currency", undefined, locale)}</span>
                <select
                  className="usg-select"
                  value={draftCurrency}
                  onChange={(e) => {
                    pricingDirty.current = true;
                    setDraftCurrency(e.target.value as UsageCurrency);
                  }}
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
                    onChange={(e) => {
                      pricingDirty.current = true;
                      setDraftFx((prev) => ({ ...prev, [cur]: e.target.value }));
                    }}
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
                          {pricingRuleLabel(entry.matchKind, locale)}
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
