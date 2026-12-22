import { useEffect, useMemo, useRef, useState, type MutableRefObject } from "react";
import { AlertTriangle, Check, ChevronDown, ChevronRight, Copy, FileText, RotateCcw, ShieldCheck, Wrench } from "lucide-react";
import { fetchFilePreview, fixHealthFinding, fixHealthFindingsBatch, isAbsoluteLocalPath } from "../../api/client";
import { t, useLocale } from "../../i18n/locale";
import { localizeBackendText } from "../../i18n/messages";
import type { AuditFinding } from "../../types/lens";
import { isAbortError, normalizeManageError, sanitizeServerMessage } from "../../utils/errorMessages";
import { FeedbackBanner } from "./FeedbackBanner";
import { formatFindingPlainCopy, getAuditCategoryMeta } from "./manageFormatters";
import type { ActivePanelKeyHandler, CopyHandler, FeedbackState, InventoryReloadOptions } from "./types";

interface PreviewWindow { content: string; startLine: number; endLine: number; totalLines: number; }
const getGrantEntry = (f: AuditFinding | null) => { const r = f?.fixPayload?.grantEntry ?? f?.fixPayload?.entry; return typeof r === "string" ? r.trim() : ""; };
const getFindingLine = (f: AuditFinding | null) => !f ? null : typeof f.line === "number" && f.line > 0 ? f.line : typeof f.fixPayload?.line === "number" && f.fixPayload.line > 0 ? f.fixPayload.line : null;
const isHighFinding = (f: AuditFinding) => f.category === "broken_mcp" || f.category === "skill_shadow_conflict" || f.severity === "error" || f.severity === "danger";

export interface HealthDetailPanelProps {
  selectedFinding: AuditFinding | null; allFindings?: AuditFinding[]; search: string; backupDisplayPath: string;
  copiedKey: string | null; onCopy: CopyHandler; onClearSearch: () => void;
  onReloadInventory: (opts?: InventoryReloadOptions) => Promise<void>; onMutated: () => void;
  panelKeyHandlerRef: MutableRefObject<ActivePanelKeyHandler | null>;
}

export function HealthDetailPanel({ selectedFinding, allFindings, search, backupDisplayPath, copiedKey, onCopy, onClearSearch, onReloadInventory, onMutated, panelKeyHandlerRef }: HealthDetailPanelProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const [showTech, setShowTech] = useState(false);
  const [preview, setPreview] = useState<PreviewWindow | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [confirmFixId, setConfirmFixId] = useState<string | null>(null);
  const [fixing, setFixing] = useState(false);
  const [confirmBatch, setConfirmBatch] = useState(false);
  const [batchRemoving, setBatchRemoving] = useState(false);
  const [feedback, setFeedback] = useState<FeedbackState | null>(null);
  const prevIdRef = useRef<string | null>(null), hlRef = useRef<HTMLDivElement | null>(null);

  const staleGrants = useMemo(() => {
    const items: Array<{ id: string; entry: string; path: string; line: number | null }> = [], seen = new Set<string>();
    for (const f of allFindings || []) {
      if (f.category !== "stale_permission" || !f.fixable) continue;
      const entry = getGrantEntry(f); if (!entry || seen.has(entry)) continue;
      seen.add(entry);
      items.push({ id: f.id, entry, path: f.path || (typeof f.fixPayload?.path === "string" ? f.fixPayload.path : ""), line: getFindingLine(f) });
    }
    return items;
  }, [allFindings]);

  const batchPath = staleGrants[0]?.path || "~/.gemini/config/config.json";
  const targetLine = getFindingLine(selectedFinding);

  useEffect(() => {
    const next = selectedFinding?.id ?? null;
    if (next === prevIdRef.current) return;
    prevIdRef.current = next; setShowTech(false); setPreview(null); setPreviewLoading(false); setConfirmFixId(null);
  }, [selectedFinding]);
  useEffect(() => { if (staleGrants.length < 2 && confirmBatch) setConfirmBatch(false); }, [staleGrants.length, confirmBatch]);

  useEffect(() => {
    if (!showTech || preview !== null || !selectedFinding || selectedFinding.category === "dangling_symlink" || !isAbsoluteLocalPath(selectedFinding.path)) return;
    const tl = getFindingLine(selectedFinding), start = tl ? Math.max(1, tl - 15) : 1, ctrl = new AbortController();
    setPreviewLoading(true);
    fetchFilePreview(selectedFinding.path, 80, ctrl.signal, start > 1 ? { startLine: start } : undefined)
      .then((res) => { if (!ctrl.signal.aborted && res.ok && res.content) { const sl = res.startLine ?? start, lc = res.content.split("\n").length; setPreview({ content: res.content, startLine: sl, endLine: res.endLine ?? sl + lc - 1, totalLines: res.totalLines || lc }); } })
      .catch((err: unknown) => { if (!isAbortError(err)) setPreview(null); })
      .finally(() => { if (!ctrl.signal.aborted) setPreviewLoading(false); });
    return () => ctrl.abort();
  }, [showTech, preview, selectedFinding]);

  useEffect(() => { if (showTech && preview && targetLine) hlRef.current?.scrollIntoView({ block: "center", behavior: "auto" }); }, [showTech, preview, targetLine]);
  useEffect(() => {
    const h: ActivePanelKeyHandler = {
      onEscape: () => {
        if (confirmBatch && !batchRemoving) { setConfirmBatch(false); return true; }
        if (confirmFixId !== null && !fixing) { setConfirmFixId(null); return true; }
        return false;
      },
    };
    panelKeyHandlerRef.current = h;
    return () => { if (panelKeyHandlerRef.current === h) panelKeyHandlerRef.current = null; };
  }, [panelKeyHandlerRef, confirmBatch, batchRemoving, confirmFixId, fixing]);

  const handleConfirmFix = async () => {
    if (!selectedFinding?.fixAction) return;
    setFixing(true); setFeedback(null);
    try {
      const res = await fixHealthFinding({ fixAction: selectedFinding.fixAction, fixPayload: selectedFinding.fixPayload || {} });
      if (!res.ok) setFeedback({ kind: "danger", text: sanitizeServerMessage(res.error, tx("manage.health.fixFailed")) });
      else {
        setConfirmFixId(null);
        setFeedback({ kind: "success", text: sanitizeServerMessage(res.message, tx("manage.health.fixApplied")), backupPaths: res.backupPath ? [res.backupPath] : undefined });
        await onReloadInventory(); onMutated();
      }
    } catch (err: unknown) { setFeedback({ kind: "danger", text: normalizeManageError(err, tx("manage.health.fixRetry")) }); }
    finally { setFixing(false); }
  };

  const handleConfirmBatch = async () => {
    if (staleGrants.length < 2) return;
    setBatchRemoving(true); setFeedback(null);
    try {
      const res = await fixHealthFindingsBatch({ fixAction: "remove_stale_permissions_batch", path: isAbsoluteLocalPath(batchPath) ? batchPath : undefined, grantEntries: staleGrants.map((i) => i.entry), confirm: true });
      if (!res.ok) setFeedback({ kind: "danger", text: sanitizeServerMessage(res.error, tx("manage.health.batchFailed")) });
      else {
        setConfirmBatch(false); setConfirmFixId(null);
        setFeedback({ kind: "success", text: tx("manage.health.batchDone", { count: res.removedCount ?? staleGrants.length }), backupPaths: res.backupPath ? [res.backupPath] : undefined });
        await onReloadInventory(); onMutated();
      }
    } catch (err: unknown) { setFeedback({ kind: "danger", text: normalizeManageError(err, tx("manage.health.batchRetry")) }); }
    finally { setBatchRemoving(false); }
  };

  const pathRow = (label: string, val: string, isGrant = false) => (
    <div className="manage-path-inline">
      <div className="manage-path-inline-main">
        <span className="text-muted">{label}</span>
        {isGrant ? <code className="manage-grant-inline" data-finding-target-entry="true" title={val}>{val}</code> : <span className="manage-path-strip-text mono" title={val}>{val}</span>}
      </div>
    </div>
  );

  const cat = selectedFinding ? getAuditCategoryMeta(selectedFinding.category) : null;
  const plain = selectedFinding ? formatFindingPlainCopy(selectedFinding) : null;
  const CatIcon = cat?.Icon;
  const isHigh = selectedFinding ? isHighFinding(selectedFinding) : false;
  const grantEntry = getGrantEntry(selectedFinding);
  const pathWithLine = selectedFinding?.path ? `${selectedFinding.path}${targetLine ? `:${targetLine}` : ""}` : "";
  const headerCopyKey = selectedFinding ? `finding-header-path-${selectedFinding.id}` : "";
  const techCopyKey = selectedFinding ? `finding-tech-path-${selectedFinding.id}` : "";
  const canPreview = Boolean(selectedFinding && selectedFinding.category !== "dangling_symlink" && isAbsoluteLocalPath(selectedFinding.path));

  return (
    <>
      {feedback && <FeedbackBanner kind={feedback.kind} text={feedback.text} backupPaths={feedback.backupPaths} onDismiss={() => setFeedback(null)} onCopy={onCopy} copiedKey={copiedKey} copyKeyPrefix="health-fix-backup" />}

      {staleGrants.length >= 2 && (
        <div className="manage-batch-bar">
          <span className="text-muted">{tx("manage.audit.stale_permission.label")} · <strong className="tabular-nums">{staleGrants.length}</strong></span>
          <button type="button" data-action="batch-remove-stale-grants" className="icon-btn" disabled={batchRemoving || fixing} onClick={() => { setConfirmFixId(null); setConfirmBatch((p) => !p); }}>
            <Wrench size={14} /><span>{tx("manage.health.removeAllStale", { count: staleGrants.length })}</span>
          </button>
        </div>
      )}

      {confirmBatch && staleGrants.length >= 2 && (
        <div className="inline-banner is-warn manage-confirm-callout" role="region" aria-label={tx("manage.health.batchConfirmTitle", { count: staleGrants.length })}>
          <div className="manage-confirm-head"><AlertTriangle size={15} color="var(--warn)" className="icon-shrink manage-feedback-icon" /><strong className="manage-confirm-title">{tx("manage.health.batchConfirmTitle", { count: staleGrants.length })}</strong></div>
          <span className="text-muted manage-confirm-desc">{tx("manage.health.batchConfirmDesc")}</span>
          {pathRow(tx("manage.health.configFile"), batchPath)}
          {pathRow(tx("manage.health.backupDestination"), backupDisplayPath)}
          <div className="manage-batch-checklist" role="list">{staleGrants.map((i) => <div key={i.id} role="listitem">{i.line ? `L${i.line} · ` : ""}{i.entry}</div>)}</div>
          <div className="drawer-footer-actions">
            <button type="button" data-action="confirm-batch-remove-stale-grants" className="manage-fix-confirm-btn" disabled={batchRemoving} onClick={() => void handleConfirmBatch()}><Check size={14} /><span>{batchRemoving ? tx("manage.health.batchRemoving") : tx("manage.health.batchConfirmBtn", { count: staleGrants.length })}</span></button>
            <button type="button" className="icon-btn" disabled={batchRemoving} onClick={() => setConfirmBatch(false)}>{tx("manage.common.cancel")}</button>
          </div>
        </div>
      )}

      {!selectedFinding || !cat || !plain || !CatIcon ? (
        <div className="manage-empty-stage">
          <div className="state-panel">
            <span className={`state-icon-vessel${search.trim() ? "" : " is-active"}`} aria-hidden="true"><ShieldCheck size={20} /></span>
            <div className="state-copy">
              <h1 className="text-heading">{tx(search.trim() ? "manage.health.emptyFilteredTitle" : "manage.health.emptyCleanTitle")}</h1>
              <p className="text-muted">{tx(search.trim() ? "manage.health.emptyFilteredDesc" : "manage.health.emptyCleanDesc")}</p>
            </div>
            {search.trim() && <div className="state-actions"><button type="button" className="icon-btn" onClick={onClearSearch}><RotateCcw size={14} /><span>{tx("manage.rail.clearSearchBtn")}</span></button></div>}
          </div>
        </div>
      ) : (
        <>
          <div className="manage-detail-head">
            <div className="manage-head-identity">
              <span className={`manage-icon-vessel ${isHigh ? "is-warn" : ""}`}><CatIcon size={18} color={isHigh ? "var(--warn)" : "var(--muted)"} className="icon-shrink" /></span>
              <div className="manage-head-copy">
                <h1 className="manage-detail-title">{plain.displayTitle}</h1>
                <p className="manage-detail-meta">{cat.label} · {tx(selectedFinding.fixable ? "manage.health.oneClickFix" : "manage.health.manualAction")}{targetLine ? ` · ${tx("manage.health.lineNumber", { line: targetLine })}` : ""}</p>
              </div>
            </div>
            <div className="manage-detail-actions">
              {selectedFinding.path && (
                <button type="button" className={`icon-btn is-ghost${copiedKey === headerCopyKey ? " is-copied" : ""}`} onClick={() => onCopy(headerCopyKey, selectedFinding.path)}>
                  {copiedKey === headerCopyKey ? <Check size={14} color="var(--active)" /> : <Copy size={14} />}<span>{tx(copiedKey === headerCopyKey ? "manage.common.copied" : "manage.common.copyPath")}</span>
                </button>
              )}
              {selectedFinding.fixable && selectedFinding.fixAction && (
                <button type="button" data-action="fix-finding" className="manage-fix-btn" disabled={fixing || batchRemoving} onClick={() => { setConfirmBatch(false); setConfirmFixId(confirmFixId === selectedFinding.id ? null : selectedFinding.id); }}>
                  <Wrench size={14} /><span>{plain.plainFixLabel}</span>
                </button>
              )}
            </div>
          </div>

          {(grantEntry || selectedFinding.path) && (
            <section className="manage-section">
              {grantEntry && pathRow(tx("manage.health.targetEntry"), grantEntry, true)}
              {selectedFinding.path && pathRow(tx("manage.health.configFile"), pathWithLine)}
            </section>
          )}

          {confirmFixId === selectedFinding.id && (
            <div className="inline-banner is-warn manage-confirm-callout" role="region" aria-label={tx("manage.health.confirmFixTitle", { label: plain.plainFixLabel })}>
              <div className="manage-confirm-head"><AlertTriangle size={15} color="var(--warn)" className="icon-shrink manage-feedback-icon" /><strong className="manage-confirm-title">{tx("manage.health.confirmFixTitle", { label: plain.plainFixLabel })}</strong></div>
              <span className="text-muted manage-confirm-desc">{tx("manage.health.confirmFixDesc")}</span>
              {selectedFinding.path && pathRow(tx("manage.health.configFile"), pathWithLine)}
              {grantEntry && pathRow(tx("manage.health.targetEntry"), grantEntry, true)}
              {pathRow(tx("manage.health.backupDestination"), backupDisplayPath)}
              <div className="drawer-footer-actions">
                <button type="button" className="manage-fix-confirm-btn" disabled={fixing} onClick={() => void handleConfirmFix()}><Check size={14} /><span>{tx(fixing ? "manage.health.fixing" : "manage.health.confirmFixBtn")}</span></button>
                <button type="button" className="icon-btn" disabled={fixing} onClick={() => setConfirmFixId(null)}>{tx("manage.common.cancel")}</button>
              </div>
            </div>
          )}

          <section className="manage-section">
            <h2 className="text-heading">{tx("manage.health.impactHeading")}</h2>
            <p className="manage-prose">{plain.impactText}</p>
            <div className={`inline-banner ${isHigh ? "is-warn" : "is-info"}`}><span>{plain.actionGuidance}</span></div>
          </section>

          <section className="manage-section is-last">
            <button type="button" className="advanced-toggle" aria-expanded={showTech} onClick={() => setShowTech((p) => !p)}>
              <span className="advanced-toggle-label"><FileText size={14} color="var(--muted)" className="icon-shrink" /><span className="advanced-toggle-title">{tx("manage.health.techDetailsTitle")}</span><span className="text-muted">{tx("manage.health.techDetailsHint")}</span></span>
              {showTech ? <ChevronDown size={15} color="var(--muted)" /> : <ChevronRight size={15} color="var(--muted)" />}
            </button>
            {showTech && (
              <div className="advanced-body">
                {selectedFinding.path && (
                  <div className="manage-path-inline">
                    <div className="manage-path-inline-main"><span className="text-muted">{tx("manage.health.affectedPath")}</span><span className="manage-path-strip-text mono" title={selectedFinding.path}>{selectedFinding.path}</span></div>
                    <button type="button" className={`icon-btn is-ghost${copiedKey === techCopyKey ? " is-copied" : ""}`} onClick={() => onCopy(techCopyKey, selectedFinding.path)}>
                      {copiedKey === techCopyKey ? <Check size={14} color="var(--active)" /> : <Copy size={14} />}<span>{tx(copiedKey === techCopyKey ? "manage.common.copied" : "manage.common.copyPath")}</span>
                    </button>
                  </div>
                )}
                <div className="advanced-subblock">
                  <span className="advanced-subblock-title">{tx("manage.health.diagnosticSummary")}</span>
                  <p className="manage-prose">{localizeBackendText(selectedFinding.detail, locale) || plain.impactText}</p>
                </div>
                {canPreview && (
                  <div className="advanced-subblock">
                    <span className="advanced-subblock-title">
                      {tx("manage.health.filePreview")}
                      {preview && <span className="text-muted tabular-nums"> · {tx("manage.health.previewRange", { start: preview.startLine, end: preview.endLine, total: preview.totalLines })}</span>}
                    </span>
                    {previewLoading ? <p className="text-muted">{tx("manage.health.loadingPreview")}</p>
                      : preview ? (
                        <div className="manage-doc-pre is-capped manage-tech-preview" role="region" aria-label={tx("manage.health.filePreview")}>
                          {preview.content.split("\n").map((lineText, idx) => {
                            const ln = preview.startLine + idx, isHl = targetLine !== null && ln === targetLine;
                            return <div key={ln} ref={isHl ? hlRef : undefined} data-preview-line={ln} className={`manage-preview-line${isHl ? " is-highlight" : ""}`}><span className="manage-preview-ln">{ln}</span><span>{lineText || " "}</span></div>;
                          })}
                        </div>
                      ) : <p className="text-muted">{tx("manage.health.cannotPreview")}</p>}
                  </div>
                )}
              </div>
            )}
          </section>
        </>
      )}
    </>
  );
}
