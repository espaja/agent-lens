import "../i18n/registerAttention";
import { useState } from "react";
import { t, useLocale } from "../i18n/locale";
import type { CommandRisk } from "../types/attention";

export interface CommandRiskStripProps {
  risk?: CommandRisk | null;
  compact?: boolean;
}

export function CommandRiskStrip({ risk, compact = false }: CommandRiskStripProps) {
  const locale = useLocale();
  const [expandedIdx, setExpandedIdx] = useState<number | null>(null);
  if (!risk || !Array.isArray(risk.segments) || risk.segments.length === 0) return null;

  const activeSeg = expandedIdx !== null ? risk.segments.find((s) => s.index === expandedIdx) ?? null : null;

  return (
    <div className={`br-risk-strip${compact ? " is-compact" : ""}`} data-slot="command-risk-strip">
      <div className="br-risk-head">
        <span className="br-risk-label">{t("attention.risk.title", undefined, locale)}</span>
        <span className={`br-risk-badge is-${risk.highestRisk}`}>
          {t(`attention.risk.${risk.highestRisk}`, undefined, locale)}
        </span>
        {risk.parseStatus !== "complete" && (
          <span className="br-risk-note">{t("attention.risk.partial", undefined, locale)}</span>
        )}
        {risk.truncated && (
          <span className="br-risk-note">{t("attention.risk.truncated", undefined, locale)}</span>
        )}
      </div>
      <div className="br-risk-segments">
        {risk.segments.map((seg) => {
          const isExp = expandedIdx === seg.index;
          const label = t(`attention.risk.${seg.classification}`, undefined, locale);
          return (
            <button
              key={`${seg.index}-${seg.reasonCode}`}
              type="button"
              className={`br-risk-seg is-${seg.classification}${isExp ? " is-expanded" : ""}`}
              aria-expanded={isExp}
              aria-label={`${label} (${seg.reasonCode}): ${seg.displayText}`}
              onClick={() => setExpandedIdx((cur) => (cur === seg.index ? null : seg.index))}
            >
              {seg.operator && <span className="br-risk-op">{seg.operator}</span>}
              <code className="br-risk-cmd">{seg.displayText}</code>
              <span className="br-risk-tag">{label}</span>
            </button>
          );
        })}
      </div>
      {activeSeg && (
        <p className="br-risk-detail" role="status">
          {t(
            "attention.risk.segmentDetail",
            { reason: activeSeg.reasonCode, cmd: activeSeg.displayText },
            locale,
          )}
        </p>
      )}
    </div>
  );
}
