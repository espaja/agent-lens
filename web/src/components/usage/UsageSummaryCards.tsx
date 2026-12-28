import { memo, useState } from "react";
import { Activity, ChevronDown, ChevronUp, Coins, Database, Gauge, Layers } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageSummaryMetrics } from "../../types/usage";
import { FloatingTip } from "./primitives/FloatingTip";
import { RollingNumber } from "./primitives/RollingNumber";
import { formatCount, formatCurrency, formatTokens } from "./format";

export interface UsageSummaryCardsProps {
  summary: UsageSummaryMetrics;
  unpriced?: boolean;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
}

export const UsageSummaryCards = memo(function UsageSummaryCards({
  summary,
  unpriced,
  currency,
  exchangeRates,
  locale,
}: UsageSummaryCardsProps) {
  const [showMoreTokens, setShowMoreTokens] = useState(false);

  return (
    <section className="usg-kpi-grid" aria-label={t("usage.mode.tab", undefined, locale)}>
      {/* 1. Estimated Cost */}
      <article className="usg-kpi-card" data-kpi="cost">
        <div className="usg-kpi-head">
          <span className="usg-kpi-label">
            <Coins size={14} aria-hidden="true" />
            {t("usage.kpi.cost", undefined, locale)}
          </span>
          <span className="mono">{currency}</span>
        </div>
        <div className="usg-kpi-value">
          {unpriced && !summary.totalCostUsd ? "—" : <RollingNumber value={formatCurrency(summary.totalCostUsd, currency, exchangeRates)} />}
        </div>
        {unpriced ? <div className="usg-kpi-sub">
          {locale === "zh-CN" ? "部分请求缺少单价" : "Some rates unavailable"}
        </div> : <div className="usg-kpi-sub">
          <span className="usg-kpi-sub-text">
            {t(
              "usage.kpi.todayCost",
              { cost: formatCurrency(summary.todayCostUsd ?? 0, currency, exchangeRates) },
              locale,
            )}
          </span>
          <span className="usg-kpi-sub-text">
            {t(
              "usage.kpi.avgDay",
              { cost: formatCurrency(summary.avgCostPerDayUsd, currency, exchangeRates) },
              locale,
            )}
          </span>
        </div>}
      </article>

      {/* 2. Total Requests & Local Effective tok/s */}
      <article className="usg-kpi-card" data-kpi="requests">
        <div className="usg-kpi-head">
          <span className="usg-kpi-label">
            <Activity size={14} aria-hidden="true" />
            {t("usage.kpi.requests", undefined, locale)}
          </span>
          {summary.avgEffectiveTps != null ? (
            <FloatingTip content={t("usage.tps.tip", undefined, locale)}>
              <span className="usg-tps-inline mono" tabIndex={0}>
                <Gauge size={12} aria-hidden="true" />
                {t("usage.tps.badge", { tps: summary.avgEffectiveTps.toFixed(1) }, locale)}
              </span>
            </FloatingTip>
          ) : (
            <span className="mono">
              {t("usage.kpi.avgPerReq", { tokens: formatTokens(summary.avgTokensPerRequest) }, locale)}
            </span>
          )}
        </div>
        <div className="usg-kpi-value">
          <RollingNumber value={formatCount(summary.totalRequests)} />
        </div>
        <div className="usg-kpi-sub">
          <span className="usg-kpi-sub-text">
            {t(
              "usage.kpi.sessionsAndDays",
              { sessions: formatCount(summary.activeSessions), days: formatCount(summary.activeDays) },
              locale,
            )}
          </span>
        </div>
      </article>

      {/* 3. Real Tokens (cc-switch expandable breakdown) */}
      <article className="usg-kpi-card" data-kpi="tokens">
        <div className="usg-kpi-head">
          <span className="usg-kpi-label">
            <Layers size={14} aria-hidden="true" />
            {t("usage.kpi.tokens", undefined, locale)}
          </span>
          <button
            type="button"
            className="usg-kpi-more-btn"
            aria-label={t(showMoreTokens ? "usage.action.hideMetrics" : "usage.action.moreMetrics", undefined, locale)}
            aria-expanded={showMoreTokens}
            onClick={() => setShowMoreTokens((prev) => !prev)}
          >
            <span>{t(showMoreTokens ? "usage.action.hideMetrics" : "usage.action.moreMetrics", undefined, locale)}</span>
            {showMoreTokens ? <ChevronUp size={12} aria-hidden="true" /> : <ChevronDown size={12} aria-hidden="true" />}
          </button>
        </div>
        <div className="usg-kpi-value">
          <RollingNumber value={formatTokens(summary.totalTokens)} />
        </div>
        <div className="usg-kpi-sub">
          <span className="usg-kpi-sub-text">
            {t("usage.tok.input", undefined, locale)} {formatTokens(summary.inputTokens)} ·{" "}
            {t("usage.tok.output", undefined, locale)} {formatTokens(summary.outputTokens)}
          </span>
        </div>
        {showMoreTokens && (
          <div className="usg-token-detail-grid">
            <div className="usg-token-detail-item">
              <span>{t("usage.tok.input", undefined, locale)}</span>
              <strong>{formatTokens(summary.inputTokens)}</strong>
            </div>
            <div className="usg-token-detail-item">
              <span>{t("usage.tok.output", undefined, locale)}</span>
              <strong>{formatTokens(summary.outputTokens)}</strong>
            </div>
            <div className="usg-token-detail-item">
              <span>{t("usage.tok.cacheRead", undefined, locale)}</span>
              <strong>{formatTokens(summary.cacheReadTokens)}</strong>
            </div>
            <div className="usg-token-detail-item">
              <span>{t("usage.tok.cacheWrite", undefined, locale)}</span>
              <strong>{formatTokens(summary.cacheWriteTokens)}</strong>
            </div>
            <div className="usg-token-detail-item">
              <span>{t("usage.tok.reasoning", undefined, locale)}</span>
              <strong>{formatTokens(summary.reasoningTokens)}</strong>
            </div>
          </div>
        )}
      </article>

      {/* 4. Cache Hit Rate */}
      <article className="usg-kpi-card" data-kpi="cache-hit">
        <div className="usg-kpi-head">
          <span className="usg-kpi-label">
            <Database size={14} aria-hidden="true" />
            {t("usage.kpi.cacheHit", undefined, locale)}
          </span>
        </div>
        <div className="usg-kpi-value">
          <RollingNumber value={`${summary.cacheHitRate.toFixed(1)}%`} />
        </div>
        <div className="usg-kpi-sub">
          <FloatingTip content={t("usage.kpi.cacheFormula", undefined, locale)}>
            <span className="usg-kpi-sub-text" tabIndex={0}>
              {t("usage.kpi.savedCache", { tokens: formatTokens(summary.cacheReadTokens) }, locale)}
            </span>
          </FloatingTip>
        </div>
      </article>
    </section>
  );
});
