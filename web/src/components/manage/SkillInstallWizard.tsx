import { useEffect, useMemo, useRef, useState, type ChangeEvent, type DragEvent, type MutableRefObject } from "react";
import { AlertTriangle, Check, CheckCircle2, ChevronDown, ChevronRight, Copy, FileUp, Info, Plus, Search, SlidersHorizontal, Sparkles, X } from "lucide-react";
import { inspectSkillSource, installSkill, isAbsoluteLocalPath } from "../../api/client";
import { t, useLocale, type Locale } from "../../i18n/locale";
import { localizeBackendText } from "../../i18n/messages";
import type { AgentCapability, AppliedMountEntry, ManageAgentId, SkillInspectResponse, SkillInstallResponse, SubdirScopeEntry, WorkspaceRef } from "../../types/lens";
import { plural } from "../../utils/formatters";
import { normalizeManageError, sanitizeServerMessage } from "../../utils/errorMessages";
import { FeedbackBanner } from "./FeedbackBanner";
import { addSubdir, buildInstallPathPreview, formatFileCount, formatMountCount, formatSkillDescription, summarizeScopeSelection, toggleAgent, toggleIdInList } from "./manageFormatters";
import { ScopeMatrixEditor } from "./ScopeMatrixEditor";
import type { ActivePanelKeyHandler, CopyHandler, InventoryReloadOptions } from "./types";

const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
const ALLOWED_UPLOAD_EXT_RE = /\.(zip|md|markdown)$/i;
const fmtSize = (b: number) => !Number.isFinite(b) || b < 0 ? "" : b < 1024 ? `${b} B` : b < 1048576 ? `${(b / 1024).toFixed(1)} KB` : `${(b / 1048576).toFixed(2)} MB`;

async function fileToBase64(file: File): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer()), parts: string[] = [];
  for (let i = 0; i < bytes.length; i += 0x8000) {
    let chunk = "";
    for (let j = i, end = Math.min(i + 0x8000, bytes.length); j < end; j++) chunk += String.fromCharCode(bytes[j]);
    parts.push(chunk);
  }
  return btoa(parts.join(""));
}

function fmtAppliedMount(mount: AppliedMountEntry, locale: Locale): { label: string; path: string } {
  const p = typeof mount === "string" ? mount : mount.linkPath || "";
  const isM = typeof mount === "string" ? p.includes("skills.json") : Boolean(mount.viaManifest) || p.includes("skills.json");
  const isC = typeof mount === "string" ? p.includes("/.agents/skills/") : Boolean(mount.viaCopy) || p.includes("/.agents/skills/");
  const kind = t(isM ? "manage.mech.globalManifest" : isC ? "manage.mech.managedCopy" : "manage.mech.symlink", undefined, locale);
  const pfx = typeof mount === "string" ? "" : mount.scope === "global" ? `${t("manage.common.global", undefined, locale)} · ` : mount.workspaceLabel ? `${localizeBackendText(mount.workspaceLabel, locale)}${mount.relDir ? `/${mount.relDir}` : ""} · ` : "";
  return { label: `${pfx}${kind}`, path: p };
}

export interface SkillInstallWizardProps {
  workspaces: WorkspaceRef[]; agentCapabilities?: AgentCapability[]; storeDisplayPath: string; workspaceFilter: string;
  resetNonce: number; copiedKey: string | null; onCopy: CopyHandler; onClose: () => void;
  onManageInstalledSkill: (slug: string) => void; onReloadInventory: (opts?: InventoryReloadOptions) => Promise<void>;
  onMutated: () => void; panelKeyHandlerRef: MutableRefObject<ActivePanelKeyHandler | null>;
}

export function SkillInstallWizard({ workspaces, agentCapabilities, storeDisplayPath, workspaceFilter, resetNonce, copiedKey, onCopy, onClose, onManageInstalledSkill, onReloadInventory, onMutated, panelKeyHandlerRef }: SkillInstallWizardProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const [source, setSource] = useState("");
  const [upload, setUpload] = useState<{ filename: string; size: number } | null>(null);
  const [dragging, setDragging] = useState(false);
  const [inspecting, setInspecting] = useState(false);
  const [inspectErr, setInspectErr] = useState<string | null>(null);
  const [inspectRes, setInspectRes] = useState<SkillInspectResponse | null>(null);
  const [selSubpaths, setSelSubpaths] = useState<string[]>([]);
  const [expSubpaths, setExpSubpaths] = useState<string[]>([]);
  const [installGlobal, setInstallGlobal] = useState(false);
  const [installWsIds, setInstallWsIds] = useState<string[]>(() => (workspaceFilter !== "all" ? [workspaceFilter] : []));
  const [installSubdirs, setInstallSubdirs] = useState<SubdirScopeEntry[]>([]);
  const [installAgents, setInstallAgents] = useState<ManageAgentId[]>(["antigravity"]);
  const [overwrite, setOverwrite] = useState(false);
  const [excludeGit, setExcludeGit] = useState(false);
  const [showPreview, setShowPreview] = useState(false);
  const [showAdv, setShowAdv] = useState(false);
  const [expDups, setExpDups] = useState<Record<number, boolean>>({});
  const [showReceipt, setShowReceipt] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [installErr, setInstallErr] = useState<string | null>(null);
  const [success, setSuccess] = useState<SkillInstallResponse | null>(null);

  const fileRef = useRef<HTMLInputElement>(null), dragDepthRef = useRef(0), mountedRef = useRef(true), inspectReqSeqRef = useRef(0);

  useEffect(() => { setInstallErr(null); setSuccess(null); setShowReceipt(false); }, [resetNonce]);
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; inspectReqSeqRef.current += 1; }; }, []);
  useEffect(() => {
    const h: ActivePanelKeyHandler = { onEscape: () => { if (!source.trim() && !upload && !inspectRes && !installing) { onClose(); return true; } return false; } };
    panelKeyHandlerRef.current = h;
    return () => { if (panelKeyHandlerRef.current === h) panelKeyHandlerRef.current = null; };
  }, [panelKeyHandlerRef, source, upload, inspectRes, installing, onClose]);

  const isCollection = inspectRes?.mode === "collection";
  const candidates = useMemo(() => (isCollection ? inspectRes?.candidates || [] : []), [isCollection, inspectRes]);
  const selCandidates = useMemo(() => (isCollection ? candidates.filter((c) => selSubpaths.includes(c.subpath)) : []), [isCollection, candidates, selSubpaths]);
  const selDupCands = useMemo(() => selCandidates.filter((c) => (c.duplicates || []).length > 0), [selCandidates]);

  const previewSlug = !inspectRes ? "" : !isCollection ? (inspectRes.slug || "skill") : selCandidates.length === 0 ? tx("manage.install.previewNone")
    : selCandidates.length === 1 ? selCandidates[0].slug : selCandidates.length <= 3 ? `<${selCandidates.map((c) => c.slug).join(", ")}>` : tx("manage.install.previewCountSkills", { count: selCandidates.length });

  const unignoredGitWs = useMemo(() => {
    const ids = new Set([...installWsIds, ...installSubdirs.map((s) => s.workspaceId)]);
    return workspaces.filter((w) => ids.has(w.id) && w.isGitRepo === true && w.agentsIgnored === false);
  }, [workspaces, installWsIds, installSubdirs]);

  const pathPreview = useMemo(() => inspectRes ? buildInstallPathPreview(storeDisplayPath, previewSlug, { global: installGlobal, workspaceIds: installWsIds, subdirs: installSubdirs }, installAgents, workspaces) : [], [inspectRes, storeDisplayPath, previewSlug, installGlobal, installWsIds, installSubdirs, installAgents, workspaces]);

  const resetWizard = () => {
    setSource(""); setUpload(null); setDragging(false); dragDepthRef.current = 0; setInspectRes(null); setInspectErr(null);
    setInstallErr(null); setSuccess(null); setSelSubpaths([]); setExpSubpaths([]); setInstallGlobal(false);
    setInstallWsIds(workspaceFilter !== "all" ? [workspaceFilter] : []); setInstallSubdirs([]); setInstallAgents(["antigravity"]);
    setOverwrite(false); setExcludeGit(false); setShowPreview(false); setShowAdv(false); setExpDups({}); setShowReceipt(false);
  };

  const applyInspect = (res: SkillInspectResponse) => {
    setInspectRes(res); setOverwrite(false); setExcludeGit(false); setInstallGlobal(false);
    setInstallWsIds(workspaceFilter !== "all" ? [workspaceFilter] : []); setInstallSubdirs([]); setInstallAgents(["antigravity"]);
    const cands = res.mode === "collection" ? res.candidates || [] : [];
    setSelSubpaths(res.mode === "collection" && (res.defaultSelectAll ?? cands.length <= 5) ? cands.map((c) => c.subpath) : []);
    setExpSubpaths([]);
  };

  const beginInspect = () => {
    setInspecting(true); setInspectErr(null); setInstallErr(null); setSuccess(null); setInspectRes(null);
    setSelSubpaths([]); setExpSubpaths([]); setShowPreview(false); setShowAdv(false); setExpDups({});
  };

  const handleInspectSource = async (override?: string) => {
    const src = (override ?? source).trim();
    if (!src || !mountedRef.current) return;
    if (override !== undefined) setSource(override);
    const seq = ++inspectReqSeqRef.current;
    setUpload(null); beginInspect();
    try {
      const res = await inspectSkillSource({ source: src });
      if (seq !== inspectReqSeqRef.current || !mountedRef.current) return;
      if (!res.ok) setInspectErr(sanitizeServerMessage(res.error, tx("manage.install.inspectFailedUrl")));
      else applyInspect(res);
    } catch (err: unknown) { if (seq === inspectReqSeqRef.current && mountedRef.current) setInspectErr(normalizeManageError(err, tx("manage.install.inspectFailedPath"))); }
    finally { if (seq === inspectReqSeqRef.current && mountedRef.current) setInspecting(false); }
  };

  const handleInspectFile = async (file?: File) => {
    if (!file || !mountedRef.current) return;
    if (!ALLOWED_UPLOAD_EXT_RE.test(file.name)) { setInspectErr(tx("manage.install.unsupportedFileExt")); setInspectRes(null); setUpload(null); return; }
    if (file.size > MAX_UPLOAD_BYTES) { setInspectErr(tx("manage.install.fileTooLarge")); setInspectRes(null); setUpload(null); return; }
    const seq = ++inspectReqSeqRef.current;
    setSource(""); setUpload({ filename: file.name, size: file.size }); beginInspect();
    try {
      const contentBase64 = await fileToBase64(file);
      if (seq !== inspectReqSeqRef.current || !mountedRef.current) return;
      const res = await inspectSkillSource({ upload: { filename: file.name, contentBase64 } });
      if (seq !== inspectReqSeqRef.current || !mountedRef.current) return;
      if (!res.ok) { setInspectErr(sanitizeServerMessage(res.error, tx("manage.install.inspectFailedFile"))); setUpload(null); }
      else { setUpload({ filename: res.uploadFilename || file.name, size: file.size }); applyInspect(res); }
    } catch (err: unknown) { if (seq === inspectReqSeqRef.current && mountedRef.current) { setInspectErr(normalizeManageError(err, tx("manage.install.uploadReadFailed"))); setUpload(null); } }
    finally { if (seq === inspectReqSeqRef.current && mountedRef.current) setInspecting(false); }
  };

  const handleConfirmInstall = async () => {
    if (!inspectRes || (isCollection && selSubpaths.length === 0)) return;
    setInstalling(true); setInstallErr(null);
    try {
      const res = await installSkill({
        source: inspectRes.uploadToken ? undefined : inspectRes.normalizedSource || source.trim(),
        uploadToken: inspectRes.uploadToken || undefined, selectedSubpaths: isCollection ? selSubpaths : undefined,
        scopes: { global: installGlobal, workspaceIds: installWsIds, subdirs: installSubdirs },
        agents: installAgents.length ? installAgents : ["antigravity"], overwrite, excludeInGitInfo: unignoredGitWs.length > 0 && excludeGit,
      });
      if (!res.ok) setInstallErr(sanitizeServerMessage(res.error || (res.errors?.length ? res.errors.join("; ") : ""), tx("manage.install.installFailedOverwrite")));
      else {
        setShowReceipt(false); setSuccess(res);
        await onReloadInventory({ selectSkillSlug: res.installedSlugs?.[0] || res.slug || undefined, preserveRightMode: true });
        onMutated();
      }
    } catch (err: unknown) { setInstallErr(normalizeManageError(err, tx("manage.install.installRetry"))); }
    finally { setInstalling(false); }
  };

  if (success) {
    const scopeSummary = summarizeScopeSelection(installGlobal, installWsIds, installSubdirs), isBatch = Boolean(success.batch);
    const slugs = success.installedSlugs?.length ? success.installedSlugs : success.slug ? [success.slug] : [];
    const batchRes = (success.results || []).filter((i) => i.ok);
    const batchErrs = (success.errors || []).map((m) => sanitizeServerMessage(m, tx("manage.install.partialFailure")));
    const backupDirs = success.backupDirs?.length ? success.backupDirs : success.backupDir ? [success.backupDir] : [];
    const gitEx = success.gitExcludeApplied || [], gitWarn = success.gitUnignoredWarnings || [], mounts = success.appliedMounts || [], notes = success.skippedNotes || [];
    const firstSlug = slugs[0] || "", hasErrs = batchErrs.length > 0, storeKey = `install-store-${success.slug || firstSlug}`;
    const detailCnt = (isBatch ? batchRes.length : 1 + mounts.length) + gitEx.length + notes.length;

    return (
      <div className="success-stage">
        <div className="success-head">
          <span className={`manage-icon-vessel ${hasErrs ? "is-warn" : "is-active"}`}>{hasErrs ? <AlertTriangle size={18} color="var(--warn)" className="icon-shrink" /> : <CheckCircle2 size={18} color="var(--active)" className="icon-shrink" />}</span>
          <div className="manage-head-copy">
            <h1 className="manage-detail-title">{isBatch ? (hasErrs ? tx("manage.install.successBatchPartial", { count: slugs.length, failed: batchErrs.length }) : tx("manage.install.successBatchTitle", { count: slugs.length })) : tx("manage.install.successSingleTitle", { name: success.slug })}</h1>
            <p className="manage-detail-meta">{tx("manage.install.successScopeMeta", { scope: scopeSummary })}</p>
          </div>
        </div>
        {slugs.length > 0 && <FeedbackBanner kind="info" text={tx("manage.install.activeImmediately")} backupPaths={backupDirs.length ? backupDirs : undefined} onCopy={onCopy} copiedKey={copiedKey} copyKeyPrefix={`install-backup-${firstSlug || "batch"}`} />}
        {hasErrs && <FeedbackBanner kind="danger" text={tx("manage.install.partialFailureCount", { count: batchErrs.length })}><ul className="install-error-list">{batchErrs.map((m, i) => <li key={i}>{m}</li>)}</ul></FeedbackBanner>}
        {gitWarn.length > 0 && <FeedbackBanner kind="warn" text={gitWarn.length === 1 ? t("manage.scope.gitWarnSingle", { labels: gitWarn.map((w) => w.workspaceLabel).join(", ") }) : t("manage.scope.gitWarnPlural", { count: gitWarn.length, workspaces: plural(gitWarn.length, "workspace"), labels: gitWarn.map((w) => w.workspaceLabel).join(", ") })} />}

        <section className="manage-section">
          <button type="button" className="advanced-toggle" aria-expanded={showReceipt} onClick={() => setShowReceipt((p) => !p)}>
            <span className="advanced-toggle-label"><SlidersHorizontal size={14} color="var(--muted)" className="icon-shrink" /><span className="advanced-toggle-title">{tx("manage.install.receiptTitle", { count: detailCnt })}</span></span>
            {showReceipt ? <ChevronDown size={15} color="var(--muted)" /> : <ChevronRight size={15} color="var(--muted)" />}
          </button>
          {showReceipt && (
            <div className="advanced-body">
              <div className="path-preview-list">
                {isBatch ? batchRes.map((it, idx) => {
                  const p = it.storePath || `${storeDisplayPath}/${it.slug}`, ck = `install-batch-store-${it.slug}-${idx}`;
                  return (
                    <div key={`${it.slug}-${idx}`} className="path-preview-row">
                      <span className="text-muted">{it.slug} · {it.appliedMounts?.length ? formatMountCount(it.appliedMounts.length) : tx("manage.common.localStoreShort")}</span>
                      <div className="manage-path-val-row">
                        <span className="mono path-preview-val">{p}</span>
                        <button type="button" className={`icon-btn is-ghost${copiedKey === ck ? " is-copied" : ""}`} onClick={() => onCopy(ck, p)}>{copiedKey === ck ? <Check size={14} color="var(--active)" /> : <Copy size={14} />}<span>{tx(copiedKey === ck ? "manage.common.copied" : "manage.common.copyPath")}</span></button>
                      </div>
                    </div>
                  );
                }) : (
                  <>
                    <div className="path-preview-row">
                      <span className="text-muted">{tx("manage.install.localSkillStore")}</span>
                      <div className="manage-path-val-row">
                        <span className="mono path-preview-val">{success.storePath}</span>
                        <button type="button" className={`icon-btn is-ghost${copiedKey === storeKey ? " is-copied" : ""}`} onClick={() => onCopy(storeKey, success.storePath)}>{copiedKey === storeKey ? <Check size={14} color="var(--active)" /> : <Copy size={14} />}<span>{tx(copiedKey === storeKey ? "manage.common.copied" : "manage.common.copyPath")}</span></button>
                      </div>
                    </div>
                    {mounts.length > 0 ? mounts.map((m, i) => { const fm = fmtAppliedMount(m, locale); return <div key={i} className="path-preview-row"><span className="text-muted">{fm.label}</span><span className="mono path-preview-val">{fm.path}</span></div>; })
                      : <div className="path-preview-row"><span className="text-muted">{tx("manage.install.scopeLabel")}</span><span className="text-muted path-preview-val">{tx("manage.common.localStoreOnly")}</span></div>}
                  </>
                )}
                {gitEx.length > 0 && <div className="path-preview-row"><span className="text-muted">{tx("manage.install.gitExcludeApplied")}</span><span className="mono path-preview-val">{gitEx.join(", ")}</span></div>}
                {notes.map((n, i) => <div key={`skip-${i}`} className="path-preview-row"><span className="text-muted">{tx("manage.install.noteLabel")}</span><span className="text-muted path-preview-val">{localizeBackendText(n, locale)}</span></div>)}
              </div>
            </div>
          )}
        </section>

        <div className="drawer-footer-actions">
          {firstSlug && <button type="button" className="primary-btn" onClick={() => onManageInstalledSkill(firstSlug)}><SlidersHorizontal size={14} /><span>{tx(isBatch ? "manage.install.manageInstalledBatch" : "manage.install.manageSkill")}</span></button>}
          <button type="button" className="icon-btn" onClick={resetWizard}><Plus size={14} /><span>{tx("manage.install.installAnother")}</span></button>
        </div>
      </div>
    );
  }

  const singleSlug = inspectRes?.slug || "", singleName = inspectRes?.name || singleSlug, singleLines = inspectRes?.lines ?? 0;
  const singleFiles = inspectRes?.files || [], singleDups = inspectRes?.duplicates || [], singleExcerpt = inspectRes?.excerpt || "";
  const hasStoreDup = !isCollection && singleDups.some((d) => d.location === "store");
  const inspectDesc = inspectRes ? formatSkillDescription(inspectRes.description || "") : null;

  return (
    <>
      <div className="manage-detail-head">
        <div className="manage-head-identity">
          <span className="manage-icon-vessel is-accent"><Plus size={18} color="var(--accent)" className="icon-shrink" /></span>
          <div className="manage-head-copy"><h1 className="manage-detail-title">{t("manage.install.title")}</h1><p className="manage-detail-meta">{t("manage.install.subtitle")}</p></div>
        </div>
        <div className="manage-detail-actions"><button type="button" className="icon-btn" onClick={onClose}><X size={14} /><span>{t("manage.common.back")}</span></button></div>
      </div>

      <section className={`manage-section install-source-section${dragging ? " is-dragging" : ""}`}
        onDragEnter={(e: DragEvent<HTMLElement>) => { if (Array.from(e.dataTransfer.types || []).includes("Files")) { e.preventDefault(); dragDepthRef.current += 1; setDragging(true); } }}
        onDragOver={(e: DragEvent<HTMLElement>) => { if (Array.from(e.dataTransfer.types || []).includes("Files")) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; if (!dragging) setDragging(true); } }}
        onDragLeave={(e: DragEvent<HTMLElement>) => { if (Array.from(e.dataTransfer.types || []).includes("Files")) { e.preventDefault(); dragDepthRef.current = Math.max(0, dragDepthRef.current - 1); if (dragDepthRef.current === 0) setDragging(false); } }}
        onDrop={(e: DragEvent<HTMLElement>) => { e.preventDefault(); dragDepthRef.current = 0; setDragging(false); void handleInspectFile(e.dataTransfer.files?.[0]); }}
      >
        <div className="install-source-head"><h2 className="text-heading">{t("manage.install.sourceHeading")}</h2>{dragging && <span className="install-drop-hint">{t("manage.install.dropHint")}</span>}</div>
        <div className="input-action-row">
          <input id="manage-install-source" name="installSource" type="text" className="obsidian-input mono" value={source} onChange={(e) => { setSource(e.target.value); if (upload || inspectRes?.uploadToken) { setUpload(null); setInspectRes(null); setSelSubpaths([]); setExpSubpaths([]); } if (inspectErr) setInspectErr(null); }} onKeyDown={(e) => { if (e.key === "Enter") void handleInspectSource(); }} placeholder={t("manage.install.inputPlaceholder")} aria-label={t("manage.install.inputAria")} />
          <input ref={fileRef} type="file" accept=".zip,.md,.markdown" style={{ display: "none" }} onChange={(e: ChangeEvent<HTMLInputElement>) => { const f = e.target.files?.[0]; e.target.value = ""; void handleInspectFile(f); }} />
          <div className="input-action-buttons">
            <button type="button" className="icon-btn" disabled={inspecting} onClick={() => fileRef.current?.click()}><FileUp size={14} /><span>{t("manage.install.chooseFile")}</span></button>
            <button type="button" className="primary-btn" disabled={inspecting || !source.trim()} onClick={() => void handleInspectSource()}><Search size={14} /><span>{t(inspecting ? "manage.install.checking" : "manage.install.preview")}</span></button>
          </div>
        </div>
        {upload && (
          <div className="upload-active-chip">
            <FileUp size={14} color="var(--accent)" className="icon-shrink" />
            <span className="upload-chip-name mono" title={upload.filename}>{upload.filename}</span>
            <span className="upload-chip-meta">{fmtSize(upload.size)}{inspecting ? ` · ${tx("manage.install.checking")}` : ""}</span>
            <button type="button" className="upload-chip-remove" disabled={inspecting} onClick={() => { setUpload(null); setInspectRes(null); setInspectErr(null); setInstallErr(null); setSelSubpaths([]); setExpSubpaths([]); }} aria-label={tx("manage.install.removeUpload")} title={tx("manage.install.removeUpload")}><X size={13} /></button>
          </div>
        )}
        <p className="manage-detail-meta">{tx("manage.install.formatsHint")}</p>
        {inspectErr && <FeedbackBanner kind="danger" text={inspectErr} onDismiss={() => setInspectErr(null)} />}
      </section>

      {inspectRes && inspectDesc && (
        <>
          {isCollection ? (
            <section className="manage-section">
              <div className="manage-section-head">
                <div className="node-row-top">
                  <Sparkles size={16} color="var(--accent)" className="icon-shrink" />
                  <h2 className="text-heading">{tx("manage.install.collectionHeading", { count: candidates.length })}</h2>
                  <span className="manage-detail-meta">{tx("manage.install.collectionMeta", { selected: selSubpaths.length, total: candidates.length })}</span>
                </div>
                <div className="manage-dirty-controls">
                  <button type="button" className="icon-btn" disabled={candidates.length > 0 && selSubpaths.length === candidates.length} onClick={() => setSelSubpaths(candidates.map((c) => c.subpath))}>{tx("manage.install.selectAll")}</button>
                  <button type="button" className="icon-btn" disabled={selSubpaths.length === 0} onClick={() => setSelSubpaths([])}>{tx("manage.install.selectNone")}</button>
                </div>
              </div>
              {inspectRes.hint && <div className="inline-banner is-info"><div className="node-row-top"><Info size={15} color="var(--accent)" className="icon-shrink" /><span>{localizeBackendText(inspectRes.hint)}</span></div></div>}
              <div className="candidate-list">
                {candidates.map((c) => {
                  const chk = selSubpaths.includes(c.subpath), exp = expSubpaths.includes(c.subpath), cd = formatSkillDescription(c.description);
                  return (
                    <div key={c.subpath || c.slug} className={`candidate-item${chk ? " is-selected" : ""}`}>
                      <div className="candidate-item-top">
                        <label className="candidate-check-label">
                          <input type="checkbox" checked={chk} onChange={() => setSelSubpaths((p) => toggleIdInList(p, c.subpath))} />
                          <span className="candidate-copy">
                            <span className="candidate-title-line"><span className="candidate-name">{c.name}</span><span className="candidate-slug mono">{c.slug}</span></span>
                            <span className="candidate-meta">
                              {c.subpath && <span className="mono">{c.subpath}</span>}<span>{formatFileCount(c.fileCount)}</span><span>{c.lines}L</span>
                              {(c.duplicates || []).length > 0 && <span className="candidate-dup-warn"><AlertTriangle size={13} className="icon-shrink" /><span>{tx("manage.install.alreadyInstalled")}</span></span>}
                            </span>
                            {cd.text && <span className="candidate-desc">{cd.text}</span>}
                          </span>
                        </label>
                        <button type="button" className="icon-btn is-ghost" aria-expanded={exp} onClick={() => setExpSubpaths((p) => toggleIdInList(p, c.subpath))}>{exp ? <ChevronDown size={14} /> : <ChevronRight size={14} />}<span>{tx(exp ? "manage.install.hideSource" : "manage.install.preview")}</span></button>
                      </div>
                      {exp && (
                        <div className="candidate-preview-wrap">
                          <div className="manage-doc-sheet">
                            <div className="manage-doc-bar"><div className="manage-doc-bar-meta"><span className="manage-doc-path">{c.subpath ? `${c.subpath} · SKILL.md` : `${c.slug} · SKILL.md`}</span><span className="manage-doc-lines">{c.lines}L</span></div></div>
                            <pre className="manage-doc-pre is-capped">{c.excerpt || tx("manage.skill.noPreview")}</pre>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
              {selDupCands.length > 0 && (
                <div className="inline-banner is-warn">
                  <div className="node-row-top"><AlertTriangle size={15} color="var(--warn)" className="icon-shrink" /><strong>{tx("manage.install.collectionDupWarn", { count: selDupCands.length, slugs: selDupCands.map((c) => c.slug).join(", ") })}</strong></div>
                  <label className="manage-inline-check"><input type="checkbox" checked={overwrite} onChange={(e) => setOverwrite(e.target.checked)} /><span>{tx("manage.bundle.overwriteLabel")}</span></label>
                </div>
              )}
            </section>
          ) : (
            <section className="manage-section">
              {inspectRes.hint && <div className="inline-banner is-info"><div className="node-row-top"><Info size={15} color="var(--accent)" className="icon-shrink" /><span>{localizeBackendText(inspectRes.hint)}</span></div></div>}
              <div className="manage-section-head">
                <div className="node-row-top"><Sparkles size={16} color="var(--accent)" className="icon-shrink" /><h2 className="text-heading">{singleName}</h2></div>
                <button type="button" className="icon-btn" onClick={() => setShowPreview((p) => !p)}>{showPreview ? <ChevronDown size={14} /> : <ChevronRight size={14} />}<span>{tx(showPreview ? "manage.install.hideSource" : "manage.install.previewSkillMd")}</span></button>
              </div>
              {inspectDesc.text && <p className="manage-prose">{inspectDesc.text}{inspectDesc.truncated && !showPreview && <>{" "}<button type="button" className="manage-inline-link" onClick={() => setShowPreview(true)}>{tx("manage.install.readFullSkillMd")}</button></>}</p>}
              <span className="manage-detail-meta">{t("manage.install.singleMeta", { count: singleFiles.length, files: formatFileCount(singleFiles.length), lines: singleLines })}</span>
              {showPreview && (
                <div className="manage-doc-sheet">
                  <div className="manage-doc-bar"><div className="manage-doc-bar-meta"><span className="manage-doc-path">{singleSlug} · SKILL.md</span><span className="manage-doc-lines">{singleLines}L</span></div></div>
                  <pre className="manage-doc-pre is-capped">{singleExcerpt}</pre>
                </div>
              )}
              {singleDups.length > 0 && (
                <div className="inline-banner is-warn">
                  <div className="node-row-top"><AlertTriangle size={15} color="var(--warn)" className="icon-shrink" /><strong>{tx("manage.install.existsLocally", { slug: singleSlug })}</strong></div>
                  {singleDups.map((dup, idx) => {
                    const hasL = typeof dup.lines === "number" && dup.lines > 0, ck = `dup-path-${singleSlug}-${idx}`, isOpen = Boolean(expDups[idx]);
                    return (
                      <div key={idx} className="manage-dup-item">
                        <div className="manage-dup-row">
                          <div style={{ minWidth: 0 }}>
                            <div className="text-body">
                              <span>{dup.location === "store" ? tx("manage.install.existingStoreCopy") : localizeBackendText(dup.label, locale)}</span>
                              {hasL && <span className="text-muted"> · {tx("manage.install.incomingLocal", { incoming: singleLines, local: dup.lines! })}{singleLines > dup.lines! && <span className="origin-official"> · +{singleLines - dup.lines!}L</span>}</span>}
                            </div>
                          </div>
                          <div className="manage-dup-actions">
                            {dup.location !== "store" && isAbsoluteLocalPath(dup.path) && <button type="button" className="icon-btn" onClick={() => void handleInspectSource(dup.path)}>{tx("manage.install.useLocalCopy")}</button>}
                            {dup.path && (
                              <>
                                <button type="button" className={`icon-btn is-ghost${copiedKey === ck ? " is-copied" : ""}`} onClick={() => onCopy(ck, dup.path)}>{copiedKey === ck ? <Check size={14} color="var(--active)" /> : <Copy size={14} />}<span>{tx(copiedKey === ck ? "manage.common.copied" : "manage.common.copyPath")}</span></button>
                                <button type="button" className="icon-btn is-ghost" aria-expanded={isOpen} onClick={() => setExpDups((p) => ({ ...p, [idx]: !p[idx] }))}>{isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}<span>{tx(isOpen ? "manage.common.hidePath" : "manage.common.showPath")}</span></button>
                              </>
                            )}
                          </div>
                        </div>
                        {isOpen && dup.path && <code className="mono manage-dup-path-reveal">{dup.path}</code>}
                      </div>
                    );
                  })}
                  {hasStoreDup && <label className="manage-inline-check"><input type="checkbox" checked={overwrite} onChange={(e) => setOverwrite(e.target.checked)} /><span>{tx("manage.install.overwriteExisting")}</span></label>}
                </div>
              )}
            </section>
          )}

          <ScopeMatrixEditor
            idPrefix="install-scope" heading={t("manage.scope.heading")} workspaces={workspaces} agentCapabilities={agentCapabilities}
            globalChecked={installGlobal} onGlobalChange={setInstallGlobal} selectedWsIds={installWsIds} onToggleWorkspace={(id) => setInstallWsIds((p) => toggleIdInList(p, id))}
            subdirs={installSubdirs} onAddSubdir={(w, r) => setInstallSubdirs((p) => addSubdir(p, w, r))} onRemoveSubdir={(w, r) => setInstallSubdirs((p) => p.filter((x) => !(x.workspaceId === w && x.relDir === r)))}
            agents={installAgents} onToggleAgent={(a) => setInstallAgents((p) => toggleAgent(p, a))} unignoredGitWorkspaces={unignoredGitWs}
            excludeGitInfo={excludeGit} onExcludeGitInfoChange={setExcludeGit} showAdvanced={showAdv} onToggleAdvanced={() => setShowAdv((p) => !p)}
            advancedExtra={
              <div className="advanced-subblock">
                <span className="advanced-subblock-title">{t("manage.install.targetPathsPreview")}</span>
                <div className="path-preview-list">
                  {pathPreview.map((r, i) => <div key={i} className="path-preview-row"><span className="text-muted path-preview-label">{r.label}</span><span className="mono path-preview-val" title={r.path}>{r.path}</span></div>)}
                  {pathPreview.length === 1 && <div className="path-preview-row"><span className="text-muted path-preview-label">{t("manage.install.scopeLabel")}</span><span className="text-muted path-preview-val">{t("manage.install.storeOnlyNote")}</span></div>}
                </div>
              </div>
            }
          />
          {installErr && <FeedbackBanner kind="danger" text={installErr} onDismiss={() => setInstallErr(null)} />}
          <section className="manage-section is-last">
            <div className="drawer-footer-actions">
              <button type="button" className="primary-btn" disabled={installing || (isCollection && selSubpaths.length === 0)} onClick={() => void handleConfirmInstall()}>
                <Check size={14} /><span>{installing ? t("manage.install.installing") : isCollection ? t("manage.install.installSelected", { count: selSubpaths.length }) : t("manage.install.confirmInstall")}</span>
              </button>
            </div>
          </section>
        </>
      )}
    </>
  );
}
