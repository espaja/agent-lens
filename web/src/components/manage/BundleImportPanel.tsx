import { useEffect, useRef, useState, type ChangeEvent, type MutableRefObject } from "react";
import { ChevronDown, ChevronRight, FileText, FileUp, Search, SlidersHorizontal, Upload, X } from "lucide-react";
import { importSkillBundle } from "../../api/client";
import { t } from "../../i18n/locale";
import type { BundleImportResponse, ManagedSkill } from "../../types/lens";
import { normalizeManageError, sanitizeServerMessage } from "../../utils/errorMessages";
import { ConfirmCallout } from "./ConfirmCallout";
import { FeedbackBanner } from "./FeedbackBanner";
import { formatAgentList, formatBundleStatus } from "./manageFormatters";
import type { ActivePanelKeyHandler, CopyHandler, InventoryReloadOptions } from "./types";

export interface BundleImportPanelProps {
  skills: ManagedSkill[]; resetNonce: number; copiedKey: string | null; onCopy: CopyHandler; onClose: () => void;
  onJumpToSkill: (skillId: string) => void; onReloadInventory: (opts?: InventoryReloadOptions) => Promise<void>;
  onMutated: () => void; panelKeyHandlerRef: MutableRefObject<ActivePanelKeyHandler | null>;
}

export function BundleImportPanel({ skills, resetNonce, copiedKey, onCopy, onClose, onJumpToSkill, onReloadInventory, onMutated, panelKeyHandlerRef }: BundleImportPanelProps) {
  const [jsonText, setJsonText] = useState("");
  const [showEditor, setShowEditor] = useState(false);
  const [overwrite, setOverwrite] = useState(false);
  const [confirmOverwrite, setConfirmOverwrite] = useState(false);
  const [checking, setChecking] = useState(false);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [plan, setPlan] = useState<BundleImportResponse | null>(null);
  const [result, setResult] = useState<BundleImportResponse | null>(null);
  const fileRef = useRef<HTMLInputElement>(null), mountedRef = useRef(true), dryRunReqSeqRef = useRef(0);

  useEffect(() => { setError(null); setResult(null); setConfirmOverwrite(false); }, [resetNonce]);
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; dryRunReqSeqRef.current += 1; }; }, []);
  useEffect(() => {
    const h: ActivePanelKeyHandler = {
      onEscape: () => {
        if (confirmOverwrite && !importing) { setConfirmOverwrite(false); return true; }
        if (!jsonText.trim() && !plan && !importing) { onClose(); return true; }
        return false;
      },
    };
    panelKeyHandlerRef.current = h;
    return () => { if (panelKeyHandlerRef.current === h) panelKeyHandlerRef.current = null; };
  }, [panelKeyHandlerRef, confirmOverwrite, jsonText, plan, importing, onClose]);

  const parseInput = (override?: string): unknown | null => {
    const raw = (override ?? jsonText).trim();
    if (!raw) { setError(t("manage.bundle.emptyError")); return null; }
    try { return JSON.parse(raw); } catch { setError(t("manage.bundle.invalidJson")); return null; }
  };

  const handleDryRun = async (ow = overwrite, overrideText?: string) => {
    const parsed = parseInput(overrideText);
    if (!parsed || !mountedRef.current) return;
    const seq = ++dryRunReqSeqRef.current;
    setChecking(true); setError(null); setResult(null); setConfirmOverwrite(false);
    try {
      const res = await importSkillBundle({ bundle: parsed, dryRun: true, overwrite: ow });
      if (seq !== dryRunReqSeqRef.current || !mountedRef.current) return;
      if (!res.ok) { setError(sanitizeServerMessage(res.error, t("manage.bundle.dryRunFailed"))); setPlan(null); }
      else { setPlan(res); setShowEditor(false); }
    } catch (err: unknown) {
      if (seq !== dryRunReqSeqRef.current || !mountedRef.current) return;
      setError(normalizeManageError(err, t("manage.bundle.dryRunVerify"))); setPlan(null);
    } finally { if (seq === dryRunReqSeqRef.current && mountedRef.current) setChecking(false); }
  };

  const handleFileSelect = (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]; if (!file) return;
    const r = new FileReader();
    r.onload = () => {
      const text = typeof r.result === "string" ? r.result : "";
      setJsonText(text); setPlan(null); setResult(null); setError(null); setConfirmOverwrite(false);
      if (text.trim()) void handleDryRun(overwrite, text);
    };
    r.readAsText(file); e.target.value = "";
  };

  const handleConfirmImport = async () => {
    const parsed = parseInput(); if (!parsed) return;
    setImporting(true); setError(null);
    try {
      const res = await importSkillBundle({ bundle: parsed, dryRun: false, overwrite });
      if (!res.ok) setError(sanitizeServerMessage(res.error, t("manage.bundle.importFailed")));
      else {
        setConfirmOverwrite(false);
        const firstSlug = (res.installed || [])[0] || (res.updated || [])[0];
        await onReloadInventory({ selectSkillSlug: firstSlug, preserveRightMode: true });
        setPlan(null); setResult(res); onMutated();
      }
    } catch (err: unknown) { setError(normalizeManageError(err, t("manage.bundle.importRetry"))); }
    finally { setImporting(false); }
  };

  const hasParsed = Boolean(plan || result);
  const updateCount = (plan?.plan || []).filter((i) => i.status === "will_update").length;
  const importedSlugs = result ? [...(result.installed || []), ...(result.updated || [])] : [];
  const firstSlug = importedSlugs[0] || "";
  const matchedSkill = firstSlug ? skills.find((s) => s.slug === firstSlug || s.name.toLowerCase() === firstSlug.toLowerCase()) || null : null;

  return (
    <>
      <div className="manage-detail-head">
        <div className="manage-head-identity">
          <span className="manage-icon-vessel is-accent"><Upload size={18} color="var(--accent)" className="icon-shrink" /></span>
          <div className="manage-head-copy"><h1 className="manage-detail-title">{t("manage.bundle.title")}</h1><p className="manage-detail-meta">{t("manage.bundle.subtitle")}</p></div>
        </div>
        <div className="manage-detail-actions"><button type="button" className="icon-btn" onClick={onClose}><X size={14} /><span>{t("manage.common.back")}</span></button></div>
      </div>

      <section className="manage-section">
        <div className="manage-section-head">
          <h2 className="text-heading">{t("manage.bundle.jsonHeading")}</h2>
          <div className="manage-detail-actions">
            <input id="manage-bundle-file" name="bundleFile" ref={fileRef} type="file" accept=".json,application/json" style={{ display: "none" }} onChange={handleFileSelect} />
            <button type="button" className="icon-btn" onClick={() => fileRef.current?.click()}><FileUp size={14} /><span>{t("manage.bundle.chooseFile")}</span></button>
            <button type="button" className={hasParsed ? "icon-btn" : "primary-btn"} disabled={checking || !jsonText.trim()} onClick={() => void handleDryRun()}><Search size={14} /><span>{t(checking ? "manage.bundle.checking" : "manage.bundle.previewPlan")}</span></button>
          </div>
        </div>
        {hasParsed && (
          <button type="button" className="advanced-toggle" aria-expanded={showEditor} onClick={() => setShowEditor((p) => !p)}>
            <span className="advanced-toggle-label">
              <FileText size={14} color="var(--muted)" className="icon-shrink" /><span className="advanced-toggle-title">{t("manage.bundle.loaded")}</span>
              <span className="text-muted tabular-nums">{jsonText.split("\n").length}L · {t(showEditor ? "manage.bundle.clickCollapse" : "manage.bundle.clickEdit")}</span>
            </span>
            {showEditor ? <ChevronDown size={15} color="var(--muted)" /> : <ChevronRight size={15} color="var(--muted)" />}
          </button>
        )}
        {(!hasParsed || showEditor) && (
          <textarea id="manage-bundle-json" name="bundleJson" className="bundle-textarea" value={jsonText} onChange={(e) => { setJsonText(e.target.value); setPlan(null); setResult(null); setError(null); setConfirmOverwrite(false); }} spellCheck={false} placeholder={t("manage.bundle.placeholder")} aria-label={t("manage.bundle.ariaLabel")} />
        )}
        {error && <FeedbackBanner kind="danger" text={error} onDismiss={() => setError(null)} />}
      </section>

      {result && (
        <FeedbackBanner kind="success" text={t("manage.bundle.summary", { installed: (result.installed || []).length, updated: (result.updated || []).length, skipped: (result.skipped || []).length })} backupPaths={result.backupDirs} onDismiss={() => setResult(null)} onCopy={onCopy} copiedKey={copiedKey} copyKeyPrefix="bundle-import-backup">
          {(result.skippedWorkspaces || []).length > 0 && <span className="text-muted">{t("manage.bundle.skippedWorkspaces", { list: (result.skippedWorkspaces || []).join(", ") })}</span>}
          {(result.errors || []).length > 0 && <span className="manage-rail-notice is-danger">{t("manage.bundle.errorsPrefix", { list: (result.errors || []).map((m) => sanitizeServerMessage(m, t("manage.bundle.partialError"))).join("; ") })}</span>}
          {firstSlug && matchedSkill && (
            <div className="drawer-footer-actions">
              <button type="button" className="primary-btn" onClick={() => { setResult(null); setPlan(null); onJumpToSkill(matchedSkill.id); }}>
                <SlidersHorizontal size={14} /><span>{importedSlugs.length === 1 ? t("manage.bundle.configureSkill", { slug: firstSlug }) : t("manage.bundle.manageImported")}</span>
              </button>
            </div>
          )}
        </FeedbackBanner>
      )}

      {plan && (
        <>
          <section className="manage-section">
            <h2 className="text-heading">{t("manage.bundle.planHeading", { count: (plan.plan || []).length })}</h2>
            {(plan.plan || []).length === 0 ? <p className="text-muted">{t("manage.bundle.noPortable")}</p> : (
              <div className="path-preview-list">
                {(plan.plan || []).map((item, idx) => {
                  const st = formatBundleStatus(item.status);
                  const scopes = [...(item.global ? [t("manage.common.global")] : []), ...(item.matchedWorkspaces.length ? [item.matchedWorkspaces.join(", ")] : [])];
                  return (
                    <div key={`${item.slug}-${idx}`} className="path-preview-row">
                      <span><strong style={{ color: "var(--text-primary)" }}>{item.slug}</strong> · <span className={st.className}>{st.label}</span></span>
                      <span className="text-muted path-preview-val">{scopes.length ? scopes.join(" · ") : t("manage.common.localStoreShort")}{item.agents.length ? ` · ${formatAgentList(item.agents)}` : ""}</span>
                    </div>
                  );
                })}
              </div>
            )}
            {(plan.skippedWorkspaces || []).length > 0 && <FeedbackBanner kind="info" text={t("manage.bundle.notClonedLocally", { list: (plan.skippedWorkspaces || []).join(", ") })} />}
            {(plan.linkedLocalNotes || []).length > 0 && (
              <div className="inline-banner">
                <strong>{t("manage.bundle.localLinkedHeading")}</strong>
                {(plan.linkedLocalNotes || []).map((e, i) => <span key={i} className="text-muted">{typeof e === "string" ? sanitizeServerMessage(e, t("manage.bundle.syncViaGit")) : `${e.slug}: ${sanitizeServerMessage(e.note, t("manage.bundle.syncViaGit"))}`}</span>)}
              </div>
            )}
          </section>

          <section className="manage-section is-last">
            <label className={`check-option${overwrite ? " is-checked" : ""}`} style={{ alignSelf: "flex-start" }}>
              <input type="checkbox" checked={overwrite} disabled={checking || importing} onChange={(e) => { const n = e.target.checked; setOverwrite(n); setConfirmOverwrite(false); if (jsonText.trim()) void handleDryRun(n); }} />
              <span>{t("manage.bundle.overwriteLabel")}</span>
            </label>
            {confirmOverwrite && updateCount > 0 ? (
              <ConfirmCallout tone="warn" title={t("manage.bundle.overwriteTitle", { count: updateCount })} description={t("manage.bundle.overwriteDesc")} confirmLabel={t("manage.skill.confirmOverwrite")} busyLabel={t("manage.bundle.importing")} busy={importing} onConfirm={() => void handleConfirmImport()} onCancel={() => setConfirmOverwrite(false)} />
            ) : (
              <div className="drawer-footer-actions">
                <button type="button" className="primary-btn" disabled={importing || checking} onClick={() => { if (overwrite && updateCount > 0) setConfirmOverwrite(true); else void handleConfirmImport(); }}>
                  <Upload size={14} /><span>{t(importing ? "manage.bundle.importing" : "manage.bundle.confirmImport")}</span>
                </button>
              </div>
            )}
          </section>
        </>
      )}
    </>
  );
}
