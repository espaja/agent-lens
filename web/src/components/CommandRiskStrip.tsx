import "../i18n/registerAttention";
import { useState } from "react";
import { t, useLocale } from "../i18n/locale";
import type { CommandRisk } from "../types/attention";

export interface CommandRiskStripProps {
  risk?: CommandRisk | null;
  compact?: boolean;
  collapsible?: boolean;
}

export function CommandRiskStrip({ risk, compact = false, collapsible = false }: CommandRiskStripProps) {
  const locale = useLocale();
  const [expandedIdx, setExpandedIdx] = useState<number | null>(null);
  if (!risk || !Array.isArray(risk.segments) || (!collapsible && !risk.segments.length)) return null;

  const activeSeg = expandedIdx !== null ? risk.segments.find((s) => s.index === expandedIdx) ?? null : null;

  const label = collapsible ? (locale === "zh-CN" ? "命令风险" : "Command risk")
    : t("attention.risk.title", undefined, locale);
  const unparsed = collapsible && risk.parseStatus === "unparsed" && risk.highestRisk === "unknown";
  const heading = (
    <span className="br-risk-head">
      <span className="br-risk-label">{label}</span>
      <span className={`br-risk-badge is-${risk.highestRisk}`}>
        {unparsed ? (locale === "zh-CN" ? "无法解析" : "Unparsed")
          : t(`attention.risk.${risk.highestRisk}`, undefined, locale)}
      </span>
      {risk.parseStatus !== "complete" && !unparsed && (
        <span className="br-risk-note">{t("attention.risk.partial", undefined, locale)}</span>
      )}
      {risk.truncated && (
        <span className="br-risk-note">{t("attention.risk.truncated", undefined, locale)}</span>
      )}
    </span>
  );
  const segments = (
    <>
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
    </>
  );
  return (
    <div className={`br-risk-strip${compact ? " is-compact" : ""}`} data-slot="command-risk-strip">
      {collapsible && risk.segments.length > 0 ? (
        <details>
          <summary>{heading}</summary>
          {segments}
        </details>
      ) : <>{heading}{risk.segments.length > 0 && segments}</>}
    </div>
  );
}
