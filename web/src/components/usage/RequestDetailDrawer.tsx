import { ArrowUpRight, Info, X } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageLogItem } from "../../types/usage";
import { useDialogSurface } from "../ui/useDialogSurface";
import { agentDotClass, formatCount, formatCurrency, formatLocalDateTime, formatTokens } from "./format";

export interface RequestDetailDrawerProps {
  item: UsageLogItem | null;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
  onClose: () => void;
  onOpenSession: (sessionId: string) => void;
}

function pricingRuleLabel(match: string, locale: Locale): string {
  if (match === "custom") return t("usage.pricing.matchCustom", undefined, locale);
  if (match === "exact") return t("usage.pricing.matchExact", undefined, locale);
  if (match === "family") return t("usage.pricing.matchFamily", undefined, locale);
  if (match === "provider") return t("usage.pricing.matchProvider", undefined, locale);
  return t("usage.pricing.matchUnknown", undefined, locale);
}

function formatDurationMs(ms: number | undefined): string {
  if (!ms || ms <= 0) return "—";
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

export function RequestDetailDrawer({
  item,
  currency,
  exchangeRates,
  locale,
  onClose,
  onOpenSession,
}: RequestDetailDrawerProps) {
  const { surfaceRef, backdropProps } = useDialogSurface<HTMLDivElement>({
    open: Boolean(item),
    onClose,
  });

  if (!item) return null;

  return (
    <div className="usg-drawer-backdrop" {...backdropProps}>
      <div
        ref={surfaceRef}
        className="usg-drawer"
        role="dialog"
        aria-modal="true"
        aria-label={t("usage.drawer.title", undefined, locale)}
        tabIndex={-1}
      >
        <div className="usg-drawer-head">
          <div>
            <h2 className="usg-panel-title">{t("usage.drawer.title", undefined, locale)}</h2>
            <p className="usg-panel-sub mono">{formatLocalDateTime(item.tsIso)}</p>
          </div>
          <button
            type="button"
            className="usg-sync-btn"
            aria-label={t("usage.action.close", undefined, locale)}
            onClick={onClose}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>

        <div className="usg-drawer-body">
          <div className="usg-kv-grid">
            <div className="usg-kv-card">
              <span>{t("usage.col.agent", undefined, locale)}</span>
              <strong>
                <span className={agentDotClass(item.agent)} aria-hidden="true" /> {item.agentLabel}
              </strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.col.model", undefined, locale)}</span>
              <strong>{item.model}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.col.cost", undefined, locale)}</span>
              <strong>{formatCurrency(item.costUsd, currency, exchangeRates)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.drawer.pricingRule", undefined, locale)}</span>
              <strong>{pricingRuleLabel(item.pricingMatch, locale)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.tps.turnDuration", undefined, locale)}</span>
              <strong>{formatDurationMs(item.durationMs)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.tps.col", undefined, locale)}</span>
              <strong>{item.effectiveTps != null ? `~${item.effectiveTps.toFixed(1)} tok/s` : "—"}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.col.workspace", undefined, locale)}</span>
              <strong>{item.workspaceLabel}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.col.source", undefined, locale)}</span>
              <strong>{item.sourceKind || "transcript"}</strong>
            </div>
          </div>

          <div className="usg-kv-grid">
            <div className="usg-kv-card">
              <span>{t("usage.tok.total", undefined, locale)}</span>
              <strong>{formatCount(item.totalTokens)} ({formatTokens(item.totalTokens)})</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.kpi.cacheHit", undefined, locale)}</span>
              <strong>{item.cacheHitRate.toFixed(1)}%</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.tok.input", undefined, locale)}</span>
              <strong>{formatCount(item.inputTokens)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.tok.output", undefined, locale)}</span>
              <strong>{formatCount(item.outputTokens)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.tok.cacheRead", undefined, locale)}</span>
              <strong>{formatCount(item.cacheReadTokens)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.tok.cacheWrite", undefined, locale)}</span>
              <strong>{formatCount(item.cacheWriteTokens)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.tok.reasoning", undefined, locale)}</span>
              <strong>{formatCount(item.reasoningTokens)}</strong>
            </div>
            <div className="usg-kv-card">
              <span>{t("usage.drawer.session", undefined, locale)}</span>
              <strong>{item.sessionId}</strong>
            </div>
          </div>

          <div className="usg-notice">
            <Info size={14} aria-hidden="true" />
            <span>{t("usage.tps.drawerNotice", undefined, locale)}</span>
          </div>

          <div>
            <button
              type="button"
              className="usg-primary-btn"
              onClick={() => {
                onClose();
                onOpenSession(item.sessionId);
              }}
            >
              {t("usage.action.openSession", undefined, locale)}
              <ArrowUpRight size={14} aria-hidden="true" />
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
