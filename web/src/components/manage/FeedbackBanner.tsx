import { useState, type ReactNode } from "react";
import { AlertTriangle, Check, CheckCircle2, ChevronDown, ChevronRight, Copy, Info, ShieldAlert, X } from "lucide-react";
import { t } from "../../i18n/locale";
import type { CopyHandler, FeedbackKind } from "./types";

export interface FeedbackBannerProps {
  kind: FeedbackKind; text: string; backupPaths?: string[]; onDismiss?: () => void;
  onCopy?: CopyHandler; copiedKey?: string | null; copyKeyPrefix?: string; children?: ReactNode;
}
const KIND_META: Record<FeedbackKind, [typeof Info, string]> = {
  success: [CheckCircle2, "var(--active)"], warn: [AlertTriangle, "var(--warn)"],
  danger: [ShieldAlert, "var(--danger)"], info: [Info, "var(--accent)"],
};

export function FeedbackBanner({ kind, text, backupPaths, onDismiss, onCopy, copiedKey, copyKeyPrefix = "backup", children }: FeedbackBannerProps) {
  const [showPaths, setShowPaths] = useState(false);
  const paths = (backupPaths || []).map((p) => (p || "").trim()).filter(Boolean);
  const copyKey = `${copyKeyPrefix}-paths`, isCopied = copiedKey === copyKey, isDanger = kind === "danger";
  const [Icon, iconColor] = KIND_META[kind];
  return (
    <div className={`inline-banner is-${kind} manage-feedback-banner`} role={isDanger ? "alert" : "status"} aria-live={isDanger ? "assertive" : "polite"} aria-atomic="true">
      <div className="manage-feedback-head">
        <div className="manage-feedback-main">
          <Icon size={15} color={iconColor} className="icon-shrink manage-feedback-icon" />
          <span className="manage-feedback-text">{text}</span>
        </div>
        {onDismiss && <button type="button" className="manage-banner-dismiss" onClick={onDismiss} aria-label={t("manage.common.dismissNotice")} title={t("manage.common.dismiss")}><X size={14} /></button>}
      </div>
      {children && <div className="manage-feedback-extra">{children}</div>}
      {paths.length > 0 && (
        <div className="manage-backup-strip">
          <div className="manage-backup-row">
            <span className="text-muted">{paths.length === 1 ? t("manage.common.backupSingle") : t("manage.common.backupMultiple", { count: paths.length })}</span>
            <div className="manage-backup-actions">
              {onCopy && (
                <button type="button" className={`icon-btn is-ghost${isCopied ? " is-copied" : ""}`} onClick={() => onCopy(copyKey, paths.join("\n"))}>
                  {isCopied ? <Check size={14} color="var(--active)" /> : <Copy size={14} />}
                  <span>{t(isCopied ? "manage.common.copied" : paths.length === 1 ? "manage.common.copyBackupPath" : "manage.common.copyAllPaths")}</span>
                </button>
              )}
              <button type="button" className="icon-btn is-ghost" aria-expanded={showPaths} onClick={() => setShowPaths((p) => !p)}>
                {showPaths ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                <span>{t(showPaths ? "manage.common.hidePaths" : "manage.common.showPaths")}</span>
              </button>
            </div>
          </div>
          {showPaths && <div className="manage-backup-paths">{paths.map((p, i) => <code key={`${p}-${i}`} className="mono manage-backup-code">{p}</code>)}</div>}
        </div>
      )}
    </div>
  );
}
