import { useEffect, useRef } from "react";
import { AlertTriangle, X } from "lucide-react";
import { t, useLocale } from "../i18n/locale";
import type { BountyListItem } from "../types/bounty";
import {
  getModeLabel,
  getStatusLabel,
  stripLeadingSlashCommand,
  toBountyCardDisplayMeta,
} from "../utils/bountyProjection";

export type FocusConfirmActionKind = "merge" | "revert" | "impossible";

export interface FocusActionConfirmModalProps {
  open: boolean;
  action: FocusConfirmActionKind | null;
  bounty: BountyListItem | null;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}

const FOCUSABLE_SELECTOR = [
  "button:not([disabled])",
  "[href]",
  "input:not([disabled])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  '[tabindex]:not([tabindex="-1"])',
].join(", ");

const ACTION_COPY: Record<
  FocusConfirmActionKind,
  { titleKey: string; descKey: string; submitKey: string; busyKey: string; tone: "warn" | "danger" }
> = {
  merge: {
    titleKey: "bounty.confirm.mergeTitle",
    descKey: "bounty.confirm.mergeDesc",
    submitKey: "bounty.confirm.mergeSubmit",
    busyKey: "bounty.confirm.mergeBusy",
    tone: "warn",
  },
  revert: {
    titleKey: "bounty.confirm.revertTitle",
    descKey: "bounty.confirm.revertDesc",
    submitKey: "bounty.confirm.revertSubmit",
    busyKey: "bounty.confirm.revertBusy",
    tone: "warn",
  },
  impossible: {
    titleKey: "bounty.confirm.impossibleTitle",
    descKey: "bounty.confirm.impossibleDesc",
    submitKey: "bounty.confirm.impossibleSubmit",
    busyKey: "bounty.confirm.impossibleBusy",
    tone: "danger",
  },
};

export function FocusActionConfirmModal({
  open,
  action,
  bounty,
  busy,
  onCancel,
  onConfirm,
}: FocusActionConfirmModalProps) {
  const locale = useLocale();
  const tx = (k: string, params?: Record<string, string | number>) => t(k, params, locale);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const wasOpenRef = useRef<boolean>(false);

  useEffect(() => {
    if (open && !wasOpenRef.current) {
      openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      const frame = window.requestAnimationFrame(() => {
        cancelBtnRef.current?.focus();
      });
      wasOpenRef.current = true;
      return () => window.cancelAnimationFrame(frame);
    }
    if (!open && wasOpenRef.current) {
      wasOpenRef.current = false;
      const opener = openerRef.current;
      openerRef.current = null;
      if (opener?.isConnected) {
        opener.focus({ preventScroll: true });
      }
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        if (!busy) {
          onCancel();
        }
        return;
      }
      if (e.key === "Tab") {
        const root = dialogRef.current;
        if (!root) return;
        const focusables = Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
          (el) => el.offsetParent !== null,
        );
        if (focusables.length === 0) {
          e.preventDefault();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement as HTMLElement | null;
        if (e.shiftKey) {
          if (!active || active === first || !root.contains(active)) {
            e.preventDefault();
            last.focus();
          }
        } else if (!active || active === last || !root.contains(active)) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [open, busy, onCancel]);

  if (!open || !action || !bounty) return null;

  const copy = ACTION_COPY[action];
  const displayMeta = toBountyCardDisplayMeta(bounty);
  const titleText = stripLeadingSlashCommand(bounty.title || "") || bounty.title || bounty.id;
  const modeLabel = getModeLabel(bounty.mode, locale);
  const statusLabel = getStatusLabel(bounty.status, locale);
  const shortSha = bounty.mergeCommitSha ? bounty.mergeCommitSha.slice(0, 8) : "";
  const metaParts = [displayMeta.repoName, modeLabel, statusLabel, shortSha].filter(Boolean);

  return (
    <div
      className="bh-modal-backdrop bh-confirm-backdrop"
      data-slot="focus-confirm-backdrop"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) {
          onCancel();
        }
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="bh-confirm-title"
        aria-describedby="bh-confirm-desc"
        data-slot="focus-confirm-modal"
        data-confirm-action={action}
        data-bounty-id={bounty.id}
        className="bh-confirm-modal"
      >
        <div className="bh-confirm-head">
          <div className="bh-confirm-head-main">
            <span className={`bh-confirm-icon is-${copy.tone}`} aria-hidden="true">
              <AlertTriangle size={18} />
            </span>
            <h2 id="bh-confirm-title" className="bh-confirm-title">
              {tx(copy.titleKey)}
            </h2>
          </div>
          <button
            type="button"
            data-action="confirm-close"
            disabled={busy}
            aria-label={tx("common.action.close")}
            className="bh-keycap-quiet bh-icon-keycap bh-confirm-close"
            onClick={onCancel}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>

        <div className="bh-confirm-summary" data-slot="confirm-task-summary">
          <p className="bh-confirm-task-title">{titleText}</p>
          <p className="bh-confirm-task-meta tp-mono">{metaParts.join(" · ")}</p>
        </div>

        <p id="bh-confirm-desc" className="bh-confirm-desc">
          {tx(copy.descKey)}
        </p>

        <div className="bh-confirm-foot">
          <button
            ref={cancelBtnRef}
            type="button"
            data-action="confirm-cancel"
            disabled={busy}
            className="bh-keycap-quiet bh-confirm-cancel-btn"
            onClick={onCancel}
          >
            {tx("common.action.cancel")}
          </button>
          <button
            type="button"
            data-action="confirm-submit"
            disabled={busy}
            className="bh-keycap-primary bh-confirm-submit-btn"
            onClick={onConfirm}
          >
            {tx(busy ? copy.busyKey : copy.submitKey)}
          </button>
        </div>
      </div>
    </div>
  );
}
