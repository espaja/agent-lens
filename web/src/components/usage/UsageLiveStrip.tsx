import { memo, useState } from "react";
import { ArrowUpRight, Gauge, Radio } from "lucide-react";
import { t, type Locale } from "../../i18n/locale";
import type { UsageCurrency, UsageLiveSession, UsageLiveSummary } from "../../types/usage";
import { FloatingTip } from "./primitives/FloatingTip";
import { RollingNumber } from "./primitives/RollingNumber";
import { agentDotClass, formatCurrency, formatTokens } from "./format";

export interface UsageLiveStripProps {
  liveSummary?: UsageLiveSummary;
  liveSessions?: UsageLiveSession[];
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  locale: Locale;
  onOpenSession: (sessionId: string) => void;
}

function phaseLabel(phase: string, locale: Locale): string {
  if (phase === "bg_task") return t("usage.live.phaseBgTask", undefined, locale);
  if (phase === "reasoning") return t("usage.live.phaseReasoning", undefined, locale);
  if (phase === "tool_use") return t("usage.live.phaseToolUse", undefined, locale);
  if (phase === "responding") return t("usage.live.phaseResponding", undefined, locale);
  return t("usage.live.phaseIdle", undefined, locale);
}

function ageLabel(ageSeconds: number, locale: Locale): string {
  if (ageSeconds <= 2) return t("usage.live.justNow", undefined, locale);
  if (ageSeconds < 60) return t("usage.live.ageSec", { n: ageSeconds }, locale);
  return t("usage.live.ageMin", { n: Math.floor(ageSeconds / 60) }, locale);
}

export const UsageLiveStrip = memo(function UsageLiveStrip({
  liveSummary,
  liveSessions = [],
  currency,
  exchangeRates,
  locale,
  onOpenSession,
}: UsageLiveStripProps) {
  const [expanded, setExpanded] = useState(false);
  const runningCount = liveSummary?.runningCount ?? 0;
  const visible = expanded ? liveSessions : liveSessions.slice(0, 4);

  return (
    <section className="usg-live-panel" data-slot="usage-live-strip" aria-label={t("usage.live.title", undefined, locale)}>
      <div className="usg-live-head">
        <div className="usg-live-title-group">
          <span className={`usg-live-dot${runningCount > 0 ? " is-active" : ""}`} aria-hidden="true" />
          <Radio size={14} aria-hidden="true" />
          <h2 className="usg-live-title">{t("usage.live.title", undefined, locale)}</h2>
          <span className={`usg-badge${runningCount > 0 ? " is-live" : ""}`}>
            {runningCount > 0
              ? t("usage.live.runningCount", { count: runningCount }, locale)
              : t("usage.live.recentCount", { count: liveSessions.length }, locale)}
          </span>
        </div>

        <div className="usg-toolbar-group">
          {runningCount > 0 && liveSummary?.liveEffectiveTps != null && (
            <FloatingTip content={t("usage.tps.tip", undefined, locale)}>
              <span className="usg-tps-pill" tabIndex={0}>
                <Gauge size={12} aria-hidden="true" />
                <RollingNumber value={t("usage.tps.badge", { tps: liveSummary.liveEffectiveTps.toFixed(1) }, locale)} />
              </span>
            </FloatingTip>
          )}
          {liveSessions.length > 4 && (
            <button
              type="button"
              className="usg-kpi-more-btn"
              onClick={() => setExpanded((v) => !v)}
            >
              {expanded
                ? t("usage.live.showLess", undefined, locale)
                : t("usage.live.showAll", { count: liveSessions.length }, locale)}
            </button>
          )}
        </div>
      </div>

      {liveSessions.length === 0 ? (
        <p className="usg-panel-sub">{t("usage.live.none", undefined, locale)}</p>
      ) : (
        <div className="usg-live-grid">
          {visible.map((s) => {
            const isRun = s.status === "running";
            return (
              <button
                key={s.sessionId}
                type="button"
                className={`usg-live-card${isRun ? " is-running" : ""}`}
                onClick={() => onOpenSession(s.sessionId)}
              >
                <div className="usg-live-card-top">
                  <span className="usg-live-agent">
                    <span className={agentDotClass(s.agent)} aria-hidden="true" />
                    <strong>{s.agentLabel}</strong>
                    <span className="usg-live-ws">{s.workspaceLabel}</span>
                  </span>
                  <span className={`usg-badge${isRun ? " is-live" : ""}`}>
                    {isRun ? phaseLabel(s.phase, locale) : ageLabel(s.ageSeconds, locale)}
                  </span>
                </div>

                <div className="usg-live-card-title" title={s.title}>
                  {s.title}
                </div>

                <div className="usg-live-card-foot">
                  <span className="mono usg-live-model">{s.model}</span>
                  <span className="usg-live-nums mono">
                    {s.recentTps != null && (
                      <span className="usg-live-tps">~{s.recentTps.toFixed(1)} t/s</span>
                    )}
                    <span>{formatTokens(s.totalTokens)}</span>
                    <strong>{formatCurrency(s.costUsd, currency, exchangeRates)}</strong>
                    <ArrowUpRight size={12} aria-hidden="true" />
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
});
