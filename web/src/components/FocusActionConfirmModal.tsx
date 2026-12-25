import { useRef } from "react";
import { AlertTriangle, X } from "lucide-react";
import { t, useLocale } from "../i18n/locale";
import type { BountyListItem } from "../types/bounty";
import {
  getModeLabel,
  getStatusLabel,
  stripLeadingSlashCommand,
  toBountyCardDisplayMeta,
} from "../utils/bountyProjection";
import { useDialogSurface } from "./ui/useDialogSurface";

export type FocusConfirmActionKind = "merge" | "revert" | "impossible";

export interface FocusActionConfirmModalProps {
  open: boolean;
  action: FocusConfirmActionKind | null;
  bounty: BountyListItem | null;
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}

const ACTION_COPY: Record<
  FocusConfirmActionKind,
  { titleKey: string; descKey: string; submitKey: string; busyKey: string; tone: "warn" | "danger" }
> = {
  merge: {
    titleKey: "bounty.confirm.mergeTitle",
    descKey: "bounty.confirm.mergeDesc",
    submitKey: "bounty.confirm.mergeBtn",
    busyKey: "bounty.confirm.mergeBusy",
    tone: "warn",
  },
  revert: {
    titleKey: "bounty.confirm.revertTitle",
    descKey: "bounty.confirm.revertDesc",
    submitKey: "bounty.confirm.revertBtn",
    busyKey: "bounty.confirm.revertBusy",
    tone: "warn",
  },
  impossible: {
    titleKey: "bounty.confirm.impossibleTitle",
    descKey: "bounty.confirm.impossibleDesc",
    submitKey: "bounty.confirm.impossibleBtn",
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

  const cancelBtnRef = useRef<HTMLButtonElement | null>(null);
  const { surfaceRef, backdropProps } = useDialogSurface<HTMLDivElement>({
    open: Boolean(open && action && bounty),
    onClose: onCancel,
    canClose: !busy,
    escapeDisabled: busy,
    initialFocusRef: cancelBtnRef,
  });

  if (!open || !action || !bounty) return null;

  const copy = ACTION_COPY[action];
  const displayMeta = toBountyCardDisplayMeta(bounty);
  const titleText = stripLeadingSlashCommand(bounty.title || "") || bounty.title || bounty.id;
  const modeLabel = getModeLabel(bounty.mode, locale);
  const statusLabel = getStatusLabel(bounty.status, locale);
  const shortSha = bounty.mergeCommitSha ? bounty.mergeCommitSha.slice(0, 7) : "";
  const metaParts = [displayMeta.repoName, modeLabel, statusLabel, shortSha].filter(Boolean);
  const descText =
    action === "revert" && shortSha
      ? tx("bounty.confirm.revertDescSha", { sha: shortSha })
      : tx(copy.descKey, { id: bounty.id });

  return (
    <div
      className="bh-modal-backdrop bh-confirm-backdrop"
      data-slot="focus-confirm-backdrop"
      {...backdropProps}
    >
      <div
        ref={surfaceRef}
        tabIndex={-1}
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
              {tx(copy.titleKey, { id: bounty.id })}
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
          {descText}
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
