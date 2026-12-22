import type { KeyboardEvent, ReactNode } from "react";
import type { Locale } from "../i18n/locale";
import type { BountyActionKind, BountyCardSummary, BountyHeartbeat } from "../types/bounty";
import { clampText, getModeLabel, getStatusLabel } from "../utils/bountyProjection";

export type FocusGalleryTier = "decision" | "live" | "archive";

export interface BountyCardProps {
  card: BountyCardSummary;
  tier: FocusGalleryTier;
  repoName?: string;
  heartbeat?: BountyHeartbeat | null;
  mergeCommitSha?: string | null;
  busy?: boolean;
  locale: Locale;
  confirmCallout?: ReactNode;
  onInspect: (id: string) => void;
  onAction: (id: string, kind: BountyActionKind) => void;
}

function formatElapsedCompact(sec?: number | null): string {
  const n = typeof sec === "number" && Number.isFinite(sec) && sec > 0 ? Math.floor(sec) : 0;
  const m = Math.floor(n / 60);
  const s = n % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function BountyCard({
  card,
  tier,
  repoName,
  heartbeat,
  mergeCommitSha,
  busy = false,
  locale,
  confirmCallout,
  onInspect,
  onAction,
}: BountyCardProps) {
  const handleHeadlineKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      onInspect(card.id);
    }
  };

  const statusText = getStatusLabel(card.status, locale);
  const modeText = getModeLabel(card.mode, locale);
  const repoTag = repoName ? clampText(repoName, 14) : "";
  const compactHeadline = clampText(card.headline, 76);

  if (tier === "live") {
    const elapsed = formatElapsedCompact(heartbeat?.elapsedSeconds);
    return (
      <article
        data-slot="bounty-card"
        data-tier="live"
        data-bounty-id={card.id}
        data-mode={card.mode}
        data-status={card.status}
        className={`bh-live-row${confirmCallout ? " has-confirm" : ""}`}
      >
        <div
          role="button"
          tabIndex={0}
          className="bh-card-headline bh-live-main"
          onClick={() => onInspect(card.id)}
          onKeyDown={handleHeadlineKey}
        >
          <span className="bh-pulse-dot" aria-hidden="true" />
          <span className="bh-live-title">{compactHeadline}</span>
        </div>
        <div className="bh-live-right">
          <span className="bh-live-elapsed">{elapsed}</span>
          <div className="bh-card-actions">
            {card.actions.slice(0, 2).map((act) => (
              <button
                key={act.kind}
                type="button"
                data-action={act.kind}
                disabled={busy || act.disabled}
                title={act.title}
                className="bh-keycap-quiet"
                onClick={() => onAction(card.id, act.kind)}
              >
                {act.label}
              </button>
            ))}
          </div>
        </div>
        {confirmCallout && <div className="bh-card-confirm-wrap">{confirmCallout}</div>}
      </article>
    );
  }

  if (tier === "archive") {
    const shaShort = mergeCommitSha ? mergeCommitSha.slice(0, 7) : statusText;
    return (
      <article
        data-slot="bounty-card"
        data-tier="archive"
        data-bounty-id={card.id}
        data-mode={card.mode}
        data-status={card.status}
        className={`bh-archive-row${confirmCallout ? " has-confirm" : ""}`}
      >
        <div
          role="button"
          tabIndex={0}
          className="bh-card-headline bh-archive-main"
          onClick={() => onInspect(card.id)}
          onKeyDown={handleHeadlineKey}
        >
          <span className="bh-archive-title">{compactHeadline}</span>
        </div>
        <span className="bh-archive-meta">{shaShort}</span>
        <div className="bh-card-actions">
          {card.actions.slice(0, 1).map((act) => (
            <button
              key={act.kind}
              type="button"
              data-action={act.kind}
              disabled={busy || act.disabled}
              title={act.title}
              className="bh-keycap-quiet"
              onClick={() => onAction(card.id, act.kind)}
            >
              {act.label}
            </button>
          ))}
        </div>
        {confirmCallout && <div className="bh-card-confirm-wrap">{confirmCallout}</div>}
      </article>
    );
  }

  const metaLine = clampText(
    repoTag ? `${repoTag} · ${modeText} · ${statusText}` : `${modeText} · ${statusText}`,
    34,
  );

  return (
    <article
      data-slot="bounty-card"
      data-tier="decision"
      data-bounty-id={card.id}
      data-mode={card.mode}
      data-status={card.status}
      className="bh-decision-card"
    >
      <div className="bh-card-top">
        <div
          role="button"
          tabIndex={0}
          className="bh-card-headline"
          onClick={() => onInspect(card.id)}
          onKeyDown={handleHeadlineKey}
        >
          <span className="bh-signal-dot" aria-hidden="true" />
          <span className="bh-card-title-text">{compactHeadline}</span>
        </div>
      </div>

      <div className="bh-card-foot">
        <span className="bh-card-meta-pill">{metaLine}</span>
        <div className="bh-card-actions">
          {card.actions.slice(0, 2).map((act, idx) => {
            const isPrimary = idx === 0 && (act.kind === "merge" || act.kind === "resume" || act.kind === "steer");
            return (
              <button
                key={act.kind}
                type="button"
                data-action={act.kind}
                disabled={busy || act.disabled}
                title={act.title}
                className={isPrimary ? "bh-keycap-primary" : "bh-keycap-quiet"}
                onClick={() => onAction(card.id, act.kind)}
              >
                {act.label}
              </button>
            );
          })}
        </div>
      </div>

      {confirmCallout && <div className="bh-card-confirm-wrap">{confirmCallout}</div>}
    </article>
  );
}
