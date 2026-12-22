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
  const onCancelRef = useRef(onCancel);
  const busyRef = useRef(busy);
  onCancelRef.current = onCancel;
  busyRef.current = busy;

  useEffect(() => {
    cancelBtnRef.current?.focus();
  }, []);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        if (!busyRef.current) {
          onCancelRef.current();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, []);

  const isDanger = tone === "danger", ConfirmIcon = isDanger ? Trash2 : Check;
  return (
    <div
      data-slot="confirm-callout"
      data-tone={tone}
      className={`inline-banner is-${tone} manage-confirm-callout`}
      role="alertdialog"
      aria-label={title}
    >
      <div className="manage-confirm-head">
        <AlertTriangle size={15} color={isDanger ? "var(--danger)" : "var(--warn)"} className="icon-shrink manage-feedback-icon" aria-hidden="true" />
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
        <button type="button" data-action="confirm-callout-confirm" className={isDanger ? "manage-danger-confirm-btn" : "manage-fix-confirm-btn"} disabled={busy} onClick={onConfirm}>
          <ConfirmIcon size={14} aria-hidden="true" /><span>{busy ? busyLabel : confirmLabel}</span>
        </button>
        <button ref={cancelBtnRef} type="button" data-action="confirm-callout-cancel" className="icon-btn" disabled={busy} onClick={onCancel}>{cancelLabel ?? t("manage.common.cancel")}</button>
      </div>
    </div>
  );
}
