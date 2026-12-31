import { useEffect, useState } from "react";
import { ArrowLeft, Check, Copy, ExternalLink, SlidersHorizontal, X } from "lucide-react";
import { fetchFilePreview, getCachedFilePreview, isAbsoluteLocalPath } from "../api/client";
import { t } from "../i18n/locale";
import type { InspectorPayload, ManageIntent, PreviewResponse } from "../types/lens";
import { originClassName } from "../utils/inspectorBuilders";
import { useClipboardCopy } from "./manage/useClipboardCopy";
import { useDialogSurface } from "./ui/useDialogSurface";

const isEditable = (el: EventTarget | null) =>
  el instanceof HTMLElement && (["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName) || el.isContentEditable);

export interface ResourceReaderProps {
  stack: InspectorPayload[];
  escapeSuppressed?: boolean;
  onClose: () => void;
  onBack: () => void;
  onPush: (payload: InspectorPayload) => void;
  onJumpToSession: (sessionId: string, workspaceId?: string) => void;
  onJumpToWorkspaceSessions: (workspaceId: string) => void;
  onJumpToManage: (intent: ManageIntent) => void;
}

export function ResourceReader({
  stack,
  escapeSuppressed = false,
  onClose,
  onBack,
  onPush,
  onJumpToSession,
  onJumpToWorkspaceSessions,
  onJumpToManage,
}: ResourceReaderProps) {
  const current = stack.length > 0 ? stack[stack.length - 1] : null;
  const canGoBack = stack.length > 1;
  const previewPath =
    current && isAbsoluteLocalPath(current.path) && current.fileUrl !== "" && !current.id.startsWith("ws:")
      ? current.path!
      : null;
  const cached = previewPath ? getCachedFilePreview(previewPath, 100) : null;
  const [previewState, setPreviewState] = useState<{ path: string; data: PreviewResponse } | null>(null);
  const previewData =
    previewPath && previewState && previewState.path === previewPath
      ? previewState.data
      : cached?.ok
        ? cached
        : null;
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const { copiedKey, handleCopyText } = useClipboardCopy();
  const { surfaceRef } = useDialogSurface<HTMLElement>({
    open: Boolean(current),
    onClose,
    escapeDisabled: escapeSuppressed,
  });

  useEffect(() => {
    if (!current || escapeSuppressed || !canGoBack) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented) return;
      if (
        !isEditable(e.target) &&
        ((e.altKey && e.key === "ArrowLeft") ||
          (e.key === "Backspace" && !e.metaKey && !e.ctrlKey && !e.altKey))
      ) {
        e.preventDefault();
        onBack();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [current, escapeSuppressed, canGoBack, onBack]);

  useEffect(() => {
    setPreviewError(null);
    if (!previewPath) {
      setPreviewState(null);
      setPreviewLoading(false);
      return;
    }
    const warm = getCachedFilePreview(previewPath, 100),
      ctrl = new AbortController();
    setPreviewLoading(!warm?.ok);
    fetchFilePreview(previewPath, 100, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted) {
          if (res.ok) setPreviewState({ path: previewPath, data: res });
          else if (!warm?.ok) setPreviewError(res.error || t("sessions.inspector.previewUnavailablePath"));
        }
      })
      .catch((err: unknown) => {
        if (!ctrl.signal.aborted && !warm?.ok)
          setPreviewError(err instanceof Error ? err.message : t("sessions.inspector.previewFail"));
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setPreviewLoading(false);
      });
    return () => ctrl.abort();
  }, [previewPath]);

  if (!current) return null;
  const fileUrl = previewData?.fileUrl || current.fileUrl || "";
  const previewText = previewData?.ok && previewData.content ? previewData.content : current.preview || "";
  const lineCount = previewText ? previewText.split("\n").length : 0;
  const previewMeta = previewData?.ok
    ? previewData.truncated
      ? t("sessions.inspector.firstLines", { shown: 100, total: previewData.totalLines })
      : `${previewData.totalLines}L`
    : previewLoading
      ? t("common.status.loading")
      : lineCount > 0
        ? `${lineCount}L`
        : previewError && !current.preview
          ? t("sessions.inspector.previewUnavailable", { error: previewError })
          : "";
  const hasFooter = Boolean(
    current.actionManageIntent || current.actionSessionId || current.actionWorkspaceId || fileUrl,
  );

  return (
    <section
      ref={surfaceRef}
      tabIndex={-1}
      data-slot="resource-reader"
      className="tp-reader"
      role="dialog"
      aria-modal="true"
      aria-label={current.title}
    >
      <div className="tp-sheet-head">
        <div className="tp-sheet-head-copy">
          <h2 className="tp-sheet-title">{current.title}</h2>
          {(current.originLabel || current.subtitle) && (
            <p className="tp-sheet-sub tp-mono">
              {current.originLabel && (
                <>
                  <span className={originClassName(current.origin)}>{current.originLabel}</span>
                  {current.subtitle ? " · " : ""}
                </>
              )}
              {current.subtitle}
            </p>
          )}
        </div>
        <div className="tp-sheet-actions">
          {canGoBack && (
            <button
              type="button"
              className="tp-keycap bh-icon-keycap"
              onClick={onBack}
              aria-label={t("sessions.inspector.back")}
              title={t("sessions.inspector.backTip")}
            >
              <ArrowLeft size={14} />
            </button>
          )}
          <button
            type="button"
            className="tp-keycap bh-icon-keycap"
            onClick={onClose}
            aria-label={t("sessions.inspector.closeAria")}
            title={t("sessions.inspector.closeTip")}
          >
            <X size={14} />
          </button>
        </div>
      </div>

      <div className="tp-sheet-body" key={current.id}>
        {current.path && (
          <div className="tp-inspector-block">
            <div className="tp-inspector-block-head">
              <span className="tp-inspector-label">{t("sessions.inspector.localPath")}</span>
              <button
                type="button"
                className="tp-keycap bh-compact-btn is-subtle"
                onClick={() => handleCopyText(`path:${current.id}`, current.path!)}
                aria-label={t("sessions.inspector.copyLocalPathAria")}
              >
                {copiedKey === `path:${current.id}` ? (
                  <>
                    <Check size={12} color="var(--status-ready-ink)" />
                    <span>{t("common.action.copied")}</span>
                  </>
                ) : (
                  <>
                    <Copy size={12} />
                    <span>{t("common.action.copyPath")}</span>
                  </>
                )}
              </button>
            </div>
            <div className="tp-popover-code">{current.path}</div>
          </div>
        )}
        {current.scope && (
          <div className="tp-inspector-block">
            <span className="tp-inspector-label">{t("sessions.inspector.scope")}</span>
            <p className="tp-popover-meta">{current.scope}</p>
          </div>
        )}
        {current.suggestedAction && (
          <div className="tp-inspector-block">
            <span className="tp-inspector-label">{t("sessions.inspector.suggestedAction")}</span>
            <div className="tp-popover-code" style={{ borderColor: "var(--status-blocked-border)" }}>
              {current.suggestedAction}
            </div>
          </div>
        )}

        {current.relatedItems && current.relatedItems.length > 0 && (
          <div className="tp-inspector-block">
            <span className="tp-inspector-label">
              {current.relatedItemsLabel || t("sessions.inspector.relatedItems")}
            </span>
            <div className="tp-popover-list">
              {current.relatedItems.map((rel) => (
                <button
                  key={rel.id}
                  type="button"
                  className="tp-popover-list-row"
                  onClick={() => onPush(rel.payload)}
                >
                  <span
                    style={{
                      display: "flex",
                      flexDirection: "column",
                      alignItems: "flex-start",
                      minWidth: 0,
                    }}
                  >
                    <span className="tp-mono" style={{ fontWeight: 600, color: "var(--tp-ink)" }}>
                      {rel.title}
                    </span>
                    <span style={{ fontSize: "var(--text-caption)", color: "var(--tp-ink-muted)" }}>
                      {[rel.originLabel, rel.subtitle].filter(Boolean).join(" · ")}
                    </span>
                  </span>
                  <span className="tp-mono" style={{ color: "var(--tp-ink-muted)" }}>
                    ›
                  </span>
                </button>
              ))}
            </div>
          </div>
        )}

        {current.relatedSessions && current.relatedSessions.length > 0 && (
          <div className="tp-inspector-block">
            <span className="tp-inspector-label">{t("sessions.inspector.recentRuns")}</span>
            <div className="tp-popover-list">
              {current.relatedSessions.map((sess) => (
                <button
                  key={sess.id}
                  type="button"
                  className="tp-popover-list-row"
                  onClick={() => {
                    onJumpToSession(sess.id, sess.workspaceId);
                    onClose();
                  }}
                >
                  <span style={{ display: "inline-flex", alignItems: "center", gap: 6, minWidth: 0 }}>
                    <span className={`tp-dot${sess.running ? " is-live" : ""}`} aria-hidden="true" />
                    <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                      {sess.title}
                    </span>
                  </span>
                  <span
                    className="tp-mono"
                    style={{ fontSize: "var(--text-caption)", color: "var(--tp-ink-muted)", flexShrink: 0 }}
                  >
                    {sess.subtitle}
                  </span>
                </button>
              ))}
            </div>
          </div>
        )}

        {(current.path || previewText || previewLoading) && (
          <div className="tp-inspector-block">
            <div className="tp-inspector-block-head">
              <span className="tp-inspector-label">
                {current.bodyLabel || t("sessions.inspector.sourcePreview")}
                {previewMeta ? ` · ${previewMeta}` : ""}
              </span>
              {previewText && (
                <button
                  type="button"
                  className="tp-keycap bh-compact-btn is-subtle"
                  onClick={() => handleCopyText(`content:${current.id}`, previewText)}
                  aria-label={t("sessions.inspector.copyContentAria")}
                >
                  {copiedKey === `content:${current.id}` ? (
                    <>
                      <Check size={12} color="var(--status-ready-ink)" />
                      <span>{t("common.action.copied")}</span>
                    </>
                  ) : (
                    <>
                      <Copy size={12} />
                      <span>{t("sessions.inspector.copy")}</span>
                    </>
                  )}
                </button>
              )}
            </div>
            {previewText ? (
              <pre className="tp-code-pre">{previewText}</pre>
            ) : previewLoading ? (
              <div className="tp-popover-meta tp-mono">{t("sessions.inspector.loadingFile")}</div>
            ) : (
              <p className="tp-popover-meta">{t("sessions.inspector.noPreview")}</p>
            )}
          </div>
        )}
      </div>

      {hasFooter && (
        <div className="tp-sheet-bar">
          <div className="tp-popover-actions">
            {current.actionManageIntent && (
              <button
                type="button"
                data-action="inspector-open-manage"
                className="tp-keycap is-orange"
                onClick={() => {
                  onJumpToManage(current.actionManageIntent!);
                  onClose();
                }}
              >
                <SlidersHorizontal size={13} className="icon-shrink" />
                <span>{t("sessions.inspector.openConfig")}</span>
              </button>
            )}
            {current.actionSessionId ? (
              <button
                type="button"
                className="tp-keycap"
                onClick={() => {
                  onJumpToSession(current.actionSessionId!, current.actionWorkspaceId);
                  onClose();
                }}
              >
                {t("sessions.inspector.openRun")}
              </button>
            ) : current.actionWorkspaceId ? (
              <button
                type="button"
                className="tp-keycap"
                onClick={() => {
                  onJumpToWorkspaceSessions(current.actionWorkspaceId!);
                  onClose();
                }}
              >
                {t("sessions.inspector.viewRuns")}
              </button>
            ) : null}
            {fileUrl && (
              <a className="tp-keycap" href={fileUrl} target="_blank" rel="noopener noreferrer">
                <ExternalLink size={13} className="icon-shrink" />
                <span>{t("sessions.inspector.openFile")}</span>
              </a>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
