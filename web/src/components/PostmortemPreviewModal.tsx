import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ClipboardCopy, FileText, X } from "lucide-react";
import { fetchPostmortemDraft } from "../api/attentionClient";
import { t, useLocale } from "../i18n/locale";
import type { PostmortemDraftResponse } from "../types/attention";
import { CommandRiskStrip } from "./CommandRiskStrip";
import { useClipboardCopy } from "./manage/useClipboardCopy";
import { useDialogSurface } from "./ui/useDialogSurface";

export interface PostmortemPreviewModalProps {
  open: boolean;
  kind: "session" | "bounty";
  targetId: string;
  repoPath?: string | null;
  mockState?: string | null;
  onClose: () => void;
}

export function PostmortemPreviewModal({
  open,
  kind,
  targetId,
  repoPath,
  mockState,
  onClose,
}: PostmortemPreviewModalProps) {
  const locale = useLocale();
  const targetKey = `${kind}|${targetId}|${repoPath || ""}`;
  const [draftState, setDraftState] = useState<{ key: string; data: PostmortemDraftResponse } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const reqSeqRef = useRef(0);
  const { copiedKey, handleCopyText } = useClipboardCopy();
  const { surfaceRef, backdropProps } = useDialogSurface<HTMLElement>({
    open,
    onClose,
  });

  useEffect(() => {
    const seq = ++reqSeqRef.current;
    // Always clear previous target's draft before loading a replacement target (prevents stale leaks on error).
    setDraftState(null);
    setError("");
    if (!open || !targetId) {
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    fetchPostmortemDraft(kind, targetId, { repo: repoPath, mockState, signal: controller.signal })
      .then((res) => {
        if (!controller.signal.aborted && reqSeqRef.current === seq) {
          setDraftState({ key: targetKey, data: res });
        }
      })
      .catch((err: unknown) => {
        if (!controller.signal.aborted && reqSeqRef.current === seq) {
          setDraftState(null);
          setError(err instanceof Error ? err.message : t("attention.postmortem.failed", undefined, locale));
        }
      })
      .finally(() => {
        if (!controller.signal.aborted && reqSeqRef.current === seq) {
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [open, kind, targetId, repoPath, targetKey, mockState, locale]);

  if (!open) return null;

  const draft = draftState && draftState.key === targetKey ? draftState.data : null;
  const isCurrentDraft = Boolean(
    draft && !loading && !error && draft.subjectId === targetId && draft.subjectKind === kind,
  );

  const modalNode = (
    <div className="tp-sheet-backdrop bh-drawer-backdrop br-pm-backdrop" {...backdropProps}>
      <aside
        ref={surfaceRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="br-pm-title"
        className="tp-sheet br-pm-sheet"
        data-slot="postmortem-preview-modal"
      >
        <div className="tp-sheet-head">
          <div className="tp-sheet-head-copy">
            <h2 id="br-pm-title" className="tp-sheet-title">
              <FileText size={14} className="icon-shrink" aria-hidden="true" />{" "}
              {t("attention.postmortem.title", undefined, locale)}
            </h2>
            <span className="tp-sheet-sub">{t("attention.postmortem.subtitle", undefined, locale)}</span>
          </div>
          <div className="tp-sheet-actions">
            <button
              type="button"
              className="tp-keycap bh-icon-keycap"
              onClick={onClose}
              aria-label={t("common.action.close", undefined, locale)}
            >
              <X size={14} aria-hidden="true" />
            </button>
          </div>
        </div>

        <div className="br-pm-body">
          {loading && <p className="br-muted">{t("attention.postmortem.loading", undefined, locale)}</p>}
          {error && <p role="alert" className="br-alert">{error}</p>}
          {isCurrentDraft && draft && (
            <>
              <div className="br-pm-header-card">
                <strong>{draft.frictionTitle}</strong>
                <div className="br-pm-anchor-list">
                  <span className="br-muted">{t("attention.postmortem.anchors", undefined, locale)}:</span>
                  {draft.citations.map((c) => (
                    <code key={`${c.ref}-${c.label}`} className="br-pm-anchor">
                      {c.ref}
                    </code>
                  ))}
                </div>
              </div>

              {draft.commandRisk && <CommandRiskStrip risk={draft.commandRisk} />}

              <section className="br-pm-panel">
                <div className="br-pm-panel-head">
                  <span>{t("attention.postmortem.markdown", undefined, locale)} · <code>{draft.suggestedPath}</code></span>
                  <button
                    type="button"
                    className="tp-keycap bh-compact-btn"
                    disabled={!isCurrentDraft}
                    onClick={() => handleCopyText("pm-md", draft.postmortemMarkdown)}
                  >
                    {copiedKey === "pm-md" ? <Check size={12} aria-hidden="true" /> : <ClipboardCopy size={12} aria-hidden="true" />}
                    <span>{copiedKey === "pm-md" ? t("common.action.copied", undefined, locale) : t("attention.postmortem.copyMd", undefined, locale)}</span>
                  </button>
                </div>
                <pre className="br-pm-code">{draft.postmortemMarkdown}</pre>
              </section>

              <section className="br-pm-panel">
                <div className="br-pm-panel-head">
                  <span>{t("attention.postmortem.guardrail", undefined, locale)} · <code>{draft.guardrailTarget}</code></span>
                  <button
                    type="button"
                    className="tp-keycap bh-compact-btn"
                    disabled={!isCurrentDraft}
                    onClick={() => handleCopyText("pm-diff", draft.guardrailDiff)}
                  >
                    {copiedKey === "pm-diff" ? <Check size={12} aria-hidden="true" /> : <ClipboardCopy size={12} aria-hidden="true" />}
                    <span>{copiedKey === "pm-diff" ? t("common.action.copied", undefined, locale) : t("attention.postmortem.copyDiff", undefined, locale)}</span>
                  </button>
                </div>
                <pre className="br-pm-code">{draft.guardrailDiff}</pre>
              </section>

              {draft.uncertainties.length > 0 && (
                <section className="br-pm-checklist">
                  <strong>{t("attention.postmortem.uncertainties", undefined, locale)}</strong>
                  <ul>
                    {draft.uncertainties.map((u, idx) => (
                      <li key={idx}>{u}</li>
                    ))}
                  </ul>
                </section>
              )}
            </>
          )}
        </div>
      </aside>
    </div>
  );

  return typeof document !== "undefined" ? createPortal(modalNode, document.body) : modalNode;
}
