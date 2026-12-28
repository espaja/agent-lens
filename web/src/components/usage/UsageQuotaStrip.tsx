import { memo } from "react";
import { Flame, Gauge } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageBillingBlock, UsageCurrency, UsageQuotaItem } from "../../types/usage";
import {
  formatCountdown,
  formatCurrency,
  formatLocalTimeShort,
  formatRemainingMinutes,
  formatTokens,
} from "./format";

export interface UsageQuotaStripProps {
  quotas: UsageQuotaItem[];
  activeBlock: UsageBillingBlock | null;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
}

export const UsageQuotaStrip = memo(function UsageQuotaStrip({
  quotas,
  activeBlock,
  currency,
  exchangeRates,
  locale,
}: UsageQuotaStripProps) {
  return (
    <section className="usg-pulse-grid" aria-label={t("usage.pulse.quotaTitle", undefined, locale)}>
      {/* CodexBar-style Live Provider Quota */}
      <article className="usg-pulse-card" data-slot="usage-quota-card">
        <div className="usg-pulse-head">
          <span className="usg-pulse-title">
            <Gauge size={14} aria-hidden="true" />
            {t("usage.pulse.quotaTitle", undefined, locale)}
          </span>
        </div>
        {quotas.length === 0 ? (
          <p className="usg-panel-sub">{t("usage.pulse.quotaEmpty", undefined, locale)}</p>
        ) : (
          quotas.map((q) => {
            const fillTone =
              q.stale ? " is-mono" : q.usedPercent >= 85 ? " is-danger" : q.usedPercent >= 65 ? " is-warn" : "";
            return (
              <div key={q.id} className="usg-subcard-list">
                <div className="usg-pulse-metrics">
                  <span>
                    <strong>{q.agentLabel}</strong> ·{" "}
                    {t("usage.pulse.quotaWindow", { window: q.windowLabel }, locale)}
                  </span>
                  <span>
                    <strong>{t("usage.pulse.quotaLeft", { pct: q.remainingPercent.toFixed(0) }, locale)}</strong>{" "}
                    ({t("usage.pulse.quotaUsed", { pct: q.usedPercent.toFixed(0) }, locale)})
                  </span>
                </div>
                <div
                  className="usg-meter-track"
                  role="progressbar"
                  aria-valuenow={Math.round(q.remainingPercent)}
                  aria-valuetext={t("usage.pulse.quotaLeft", { pct: q.remainingPercent.toFixed(0) }, locale)}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-label={`${q.agentLabel} ${q.windowLabel}`}
                >
                  <div className={`usg-meter-fill${fillTone}`} style={{ width: `${Math.min(100, Math.max(0, q.remainingPercent))}%` }} />
                </div>
                <div className="usg-pulse-metrics">
                  {q.stale ? (
                    <span className="usg-badge is-warn">{t("usage.pulse.quotaStale", undefined, locale)}</span>
                  ) : (
                    <span>{q.resetsInSeconds != null && q.resetsInSeconds > 0
                      ? t("usage.pulse.resetsIn", { time: formatCountdown(q.resetsInSeconds, locale) }, locale)
                      : t("usage.pulse.quotaLive", undefined, locale)}</span>
                  )}
                  <span className="mono">{formatLocalTimeShort(q.observedAtIso)}</span>
                </div>
              </div>
            );
          })
        )}
      </article>

      {/* ccusage-style Active 5-Hour Rolling Block */}
      <article className="usg-pulse-card" data-slot="usage-block-card">
        <div className="usg-pulse-head">
          <span className="usg-pulse-title">
            <Flame size={14} aria-hidden="true" />
            {t("usage.pulse.blockTitle", undefined, locale)}
          </span>
          <span className={`usg-badge${activeBlock ? " is-live" : ""}`}>
            {activeBlock
              ? t(
                  "usage.pulse.blockActive",
                  { left: formatRemainingMinutes(activeBlock.remainingMinutes, locale) },
                  locale,
                )
              : t("usage.pulse.blockIdle", undefined, locale)}
          </span>
        </div>
        {!activeBlock ? (
          <p className="usg-panel-sub">{t("usage.pulse.blockIdleDesc", undefined, locale)}</p>
        ) : (
          <div className="usg-subcard-list">
            <div className="usg-pulse-metrics">
              <span>
                {t(
                  "usage.pulse.blockWindow",
                  {
                    start: formatLocalTimeShort(activeBlock.startIso),
                    end: formatLocalTimeShort(activeBlock.endIso),
                  },
                  locale,
                )}
              </span>
              <span>
                <strong>{formatCurrency(activeBlock.costUsd, currency, exchangeRates)}</strong> ·{" "}
                <strong>{formatTokens(activeBlock.totalTokens)}</strong>
              </span>
            </div>
            <div
              className="usg-meter-track"
              role="progressbar"
              aria-valuenow={Math.round(activeBlock.progressPct)}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-label={t("usage.pulse.blockTitle", undefined, locale)}
            >
              <div
                className="usg-meter-fill is-mono"
                style={{ width: `${Math.min(100, Math.max(0, activeBlock.progressPct))}%` }}
              />
            </div>
            <div className="usg-pulse-metrics">
              <span>
                {t(
                  "usage.pulse.blockBurn",
                  {
                    rate: formatTokens(activeBlock.burnRateTokensPerHour),
                    cost: formatCurrency(activeBlock.burnRateCostPerHour, currency, exchangeRates),
                  },
                  locale,
                )}
              </span>
              <span className="mono">{activeBlock.models.slice(0, 2).join(", ")}</span>
            </div>
          </div>
        )}
      </article>
    </section>
  );
});
