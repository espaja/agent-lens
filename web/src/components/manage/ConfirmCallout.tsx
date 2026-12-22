import { useEffect, useRef } from "react";
import { AlertTriangle, Check, Trash2 } from "lucide-react";
import { t } from "../../i18n/locale";

export interface ConfirmCalloutCheckbox { label: string; checked: boolean; onChange: (checked: boolean) => void; }
export interface ConfirmCalloutProps {
  tone: "danger" | "warn"; title: string; description?: string; confirmLabel: string; busyLabel: string;
  cancelLabel?: string; busy: boolean; checkbox?: ConfirmCalloutCheckbox; onConfirm: () => void; onCancel: () => void;
}

export function ConfirmCallout({ tone, title, description, confirmLabel, busyLabel, cancelLabel, busy, checkbox, onConfirm, onCancel }: ConfirmCalloutProps) {
  const cancelBtnRef = useRef<HTMLButtonElement>(null);
  useEffect(() => { cancelBtnRef.current?.focus(); }, []);
  const isDanger = tone === "danger", ConfirmIcon = isDanger ? Trash2 : Check;
  return (
    <div className={`inline-banner is-${tone} manage-confirm-callout`} role="region" aria-label={title}>
      <div className="manage-confirm-head">
        <AlertTriangle size={15} color={isDanger ? "var(--danger)" : "var(--warn)"} className="icon-shrink manage-feedback-icon" />
        <strong className="manage-confirm-title">{title}</strong>
      </div>
      {description && <span className="text-muted manage-confirm-desc">{description}</span>}
      {checkbox && (
        <label className="manage-inline-check">
          <input type="checkbox" checked={checkbox.checked} disabled={busy} onChange={(e) => checkbox.onChange(e.target.checked)} />
          <span>{checkbox.label}</span>
        </label>
      )}
      <div className="drawer-footer-actions">
        <button type="button" className={isDanger ? "manage-danger-confirm-btn" : "manage-fix-confirm-btn"} disabled={busy} onClick={onConfirm}>
          <ConfirmIcon size={14} /><span>{busy ? busyLabel : confirmLabel}</span>
        </button>
        <button ref={cancelBtnRef} type="button" className="icon-btn" disabled={busy} onClick={onCancel}>{cancelLabel ?? t("manage.common.cancel")}</button>
      </div>
    </div>
  );
}
