import { memo, useEffect, useMemo, useRef, useState } from "react";
import { Check, ChevronDown, ChevronRight, Copy, FileCode2, FoldVertical, MessageSquarePlus, Send, UnfoldVertical, WrapText, X } from "lucide-react";
import { t, useLocale, type Locale } from "../../i18n/locale";
import type { BountyLinkageResponse, BountyStatus, DiffSummary, ReviewAnnotation, VisualArtifactItem } from "../../types/bounty";
import { countFileLines, normalizeDiffFiles, type ParsedDiffFile } from "../../utils/diffParser";
import { useClipboardCopy } from "../manage/useClipboardCopy";
import { VisualDiffPanel } from "./VisualDiffPanel";

export interface DiffAnchorTarget { filePath?: string; line?: number; }
export interface DiffViewerPanelProps {
  bountyId?: string | null; repoPath?: string | null; diff: string; diffSummary?: DiffSummary | null; status?: BountyStatus;
  linkage?: BountyLinkageResponse | null; activeAnchor?: DiffAnchorTarget | null;
  visualArtifacts?: VisualArtifactItem[] | null; visualProbeAvailable?: boolean; visualProbeReason?: string | null; mockState?: string | null;
  onVisualArtifactsCaptured?: (artifacts: VisualArtifactItem[]) => void; onJumpToTranscript?: (attemptId?: string) => void; onJumpToOverview?: () => void;
  onAddAnnotation?: (payload: { filePath: string; lineNumber: number; side: "old" | "new"; comment: string; hunkHeader?: string; codeAnchor?: string }) => Promise<void>;
  onDismissAnnotation?: (annotationId: string) => Promise<void>; onRequestTargetedFix?: () => Promise<void>;
}

const EMPTY_ANNOTATIONS: ReviewAnnotation[] = [];
const changeTypeLabel = (type: ParsedDiffFile["changeType"], locale: Locale) => t(`bounty.diff.${type === "added" || type === "deleted" || type === "renamed" ? type : "modified"}`, undefined, locale);

function computeInitialExpanded(files: ParsedDiffFile[]): Record<string, boolean> {
  const map: Record<string, boolean> = {}; let budget = 0;
  files.forEach((f, idx) => {
    const n = countFileLines(f);
    if (idx < 12 && (idx === 0 || budget + n <= 1500)) { map[f.path] = true; budget += n; } else map[f.path] = false;
  });
  return map;
}

export const DiffViewerPanel = memo(function DiffViewerPanel({
  bountyId, repoPath, diff, diffSummary, status, linkage, activeAnchor, visualArtifacts, visualProbeAvailable, visualProbeReason, mockState,
  onVisualArtifactsCaptured, onJumpToTranscript, onJumpToOverview, onAddAnnotation, onDismissAnnotation, onRequestTargetedFix,
}: DiffViewerPanelProps) {
  const locale = useLocale();
  const { copiedKey, handleCopyText } = useClipboardCopy();
  const [wrapLines, setWrapLines] = useState(false);
  const [composingLine, setComposingLine] = useState<{ filePath: string; lineNumber: number; side: "old" | "new"; hunkHeader: string; codeAnchor: string } | null>(null);
  const [draftComment, setDraftComment] = useState("");
  const [annBusy, setAnnBusy] = useState(false);
  const [annError, setAnnError] = useState<string | null>(null);
  const viewerRef = useRef<HTMLDivElement | null>(null);
  const lastScrolledRef = useRef<DiffAnchorTarget | null>(null);

  const files = useMemo(() => normalizeDiffFiles(diffSummary, diff), [diffSummary, diff]);
  const [expandedByPath, setExpandedByPath] = useState<Record<string, boolean>>(() => computeInitialExpanded(files));
  const fileSig = useMemo(() => files.map((f) => `${f.path}:${f.additions}:${f.deletions}`).join("|"), [files]);
  const lastSigRef = useRef(fileSig);

  useEffect(() => { if (lastSigRef.current !== fileSig) { lastSigRef.current = fileSig; setExpandedByPath(computeInitialExpanded(files)); } }, [fileSig, files]);
  useEffect(() => { setAnnError(null); }, [bountyId]);
  useEffect(() => { if (activeAnchor?.filePath) setExpandedByPath((p) => (p[activeAnchor.filePath!] === true ? p : { ...p, [activeAnchor.filePath!]: true })); }, [activeAnchor]);

  useEffect(() => {
    if (!activeAnchor) { lastScrolledRef.current = null; return; }
    if (lastScrolledRef.current === activeAnchor || (activeAnchor.filePath && expandedByPath[activeAnchor.filePath] === false)) return;
    const fid = window.requestAnimationFrame(() => {
      const root = viewerRef.current; if (!root) return;
      const scope: Element = (activeAnchor.filePath ? Array.from(root.querySelectorAll<HTMLElement>("section[data-diff-file]")).find((el) => el.dataset.diffFile === activeAnchor.filePath) : null) || root;
      const target = (typeof activeAnchor.line === "number" ? scope.querySelector<HTMLElement>(`[data-diff-line="${activeAnchor.line}"]`) : null) || (scope !== root ? (scope as HTMLElement) : null);
      if (target) { target.scrollIntoView({ block: "center", behavior: "auto" }); lastScrolledRef.current = activeAnchor; }
    });
    return () => window.cancelAnimationFrame(fid);
  }, [activeAnchor, expandedByPath]);

  const openAnnCount = useMemo(() => (linkage?.annotations || []).filter((a) => a.status === "open").length, [linkage]);
  const runAnnOp = async (fn: () => Promise<void>, fallback: string) => {
    setAnnBusy(true); setAnnError(null);
    try { await fn(); } catch (err: unknown) { setAnnError(err instanceof Error ? err.message : fallback); } finally { setAnnBusy(false); }
  };

  const changedFilePaths = useMemo(() => files.map((f) => f.path), [files]);
  const visualSection = bountyId ? <VisualDiffPanel bountyId={bountyId} repoPath={repoPath} artifacts={Array.isArray(visualArtifacts) ? visualArtifacts : []} changedFilePaths={changedFilePaths} probeAvailable={visualProbeAvailable} probeReason={visualProbeReason} mockState={mockState} onArtifactsCaptured={onVisualArtifactsCaptured} /> : null;

  if (files.length === 0) {
    return (
      <div className="bh-diff-viewer">
        {visualSection}
        <div className="bh-drawer-empty">
          <FileCode2 size={20} className="bh-empty-icon" aria-hidden="true" />
          <span className="bh-empty-title">{t("bounty.diff.emptyTitle")}</span>
          <p className="bh-empty-copy">{t(status === "RUNNING" ? "bounty.diff.emptyRunning" : status === "PURGED" ? "bounty.diff.emptyPurged" : "bounty.diff.emptyDefault")}</p>
        </div>
      </div>
    );
  }

  const totalAdd = diffSummary && Number.isFinite(diffSummary.totalAdditions) && diffSummary.files.length > 0 ? diffSummary.totalAdditions : files.reduce((s, f) => s + f.additions, 0);
  const totalDel = diffSummary && Number.isFinite(diffSummary.totalDeletions) && diffSummary.files.length > 0 ? diffSummary.totalDeletions : files.reduce((s, f) => s + f.deletions, 0);
  const filesChanged = diffSummary && diffSummary.filesChanged > 0 ? diffSummary.filesChanged : files.length;
  const addPct = Math.round((totalAdd / Math.max(1, totalAdd + totalDel)) * 100), delPct = Math.max(0, 100 - addPct);
  const allExpanded = files.every((f) => expandedByPath[f.path] !== false);

  return (
    <div ref={viewerRef} className="bh-diff-viewer">
      {visualSection}
      <div className="bh-diff-summary-strip">
        <div className="bh-diff-summary-stats tp-mono">
          <span className="bh-diff-file-count">{t(filesChanged === 1 ? "bounty.diff.filesChangedOne" : "bounty.diff.filesChangedMany", { n: filesChanged })}</span>
          <span className="tp-delta-add">+{totalAdd}</span><span className="tp-delta-del">-{totalDel}</span>
          <span className="bh-diff-ratio-bar" aria-hidden="true" title={`+${totalAdd} / -${totalDel}`}>
            {totalAdd > 0 && <span className="bh-diff-ratio-add" style={{ width: `${addPct}%` }} />}
            {totalDel > 0 && <span className="bh-diff-ratio-del" style={{ width: `${delPct}%` }} />}
          </span>
          {diffSummary?.truncated && <span className="bh-diff-truncated-badge">{t("bounty.diff.truncated")}</span>}
        </div>
        <div className="bh-diff-summary-actions">
          {openAnnCount > 0 && onRequestTargetedFix && !mockState && (
            <button type="button" data-action="send-targeted-fix" className="tp-keycap bh-keycap-primary bh-compact-btn" disabled={annBusy} onClick={() => void runAnnOp(onRequestTargetedFix, "Failed to trigger targeted fix.")}>
              <Send size={12} className="icon-shrink" aria-hidden="true" />
              <span>{t("bounty.diff.openComments", { n: openAnnCount })} · {t("bounty.diff.sendTargetedFix")}</span>
            </button>
          )}
          <button type="button" data-action="toggle-diff-wrap" aria-pressed={wrapLines} className={`tp-keycap bh-compact-btn${wrapLines ? " bh-keycap-primary" : ""}`} onClick={() => setWrapLines((p) => !p)}>
            <WrapText size={13} className="icon-shrink" aria-hidden="true" /><span>{t("bounty.diff.wrapLines")}</span>
          </button>
          <button type="button" className="tp-keycap bh-compact-btn" onClick={() => setExpandedByPath(Object.fromEntries(files.map((f) => [f.path, !allExpanded])))}>
            {allExpanded ? <FoldVertical size={13} className="icon-shrink" aria-hidden="true" /> : <UnfoldVertical size={13} className="icon-shrink" aria-hidden="true" />}
            <span>{t(allExpanded ? "bounty.diff.collapseAll" : "bounty.diff.expandAll")}</span>
          </button>
        </div>
      </div>

      {annError && (
        <div className="bh-diff-ann-error" role="alert">
          <span>{annError}</span>
          <button type="button" className="tp-keycap bh-icon-compact" aria-label={t("common.action.dismissNotice")} onClick={() => setAnnError(null)}><X size={11} aria-hidden="true" /></button>
        </div>
      )}

      <div className="bh-diff-files-list">
        {files.map((file) => {
          const isOpen = expandedByPath[file.path] !== false;
          const displayPath = file.changeType === "renamed" && file.oldPath ? `${file.oldPath} → ${file.path}` : file.path;
          const fileLink = linkage?.byFile?.[file.path];
          const fileAnns = (fileLink?.annotations || []).filter((a) => a.status !== "dismissed");
          const firstAttempt = fileLink?.attempts?.[0];
          return (
            <section key={file.path} data-diff-file={file.path} className="bh-diff-file">
              <div className="bh-diff-file-head">
                <button type="button" className="bh-diff-file-toggle" aria-expanded={isOpen} onClick={() => setExpandedByPath((p) => ({ ...p, [file.path]: p[file.path] === false }))}>
                  {isOpen ? <ChevronDown size={14} className="icon-shrink" aria-hidden="true" /> : <ChevronRight size={14} className="icon-shrink" aria-hidden="true" />}
                  <span className={`bh-diff-type-badge is-${file.changeType} tp-mono`}>{changeTypeLabel(file.changeType, locale)}</span>
                  <span className="bh-diff-file-path tp-mono" title={displayPath}>{displayPath}</span>
                </button>
                <div className="bh-diff-file-actions">
                  {firstAttempt && onJumpToTranscript && <button type="button" className="tp-keycap bh-linkage-pill tp-mono" onClick={() => onJumpToTranscript(firstAttempt)}>{t("bounty.linkage.jumpToSession")} · {firstAttempt}</button>}
                  {Boolean(fileLink && fileLink.gateRefs.length > 0) && onJumpToOverview && <button type="button" className="tp-keycap bh-linkage-pill tp-mono" onClick={onJumpToOverview}>{t("bounty.linkage.jumpToGate")}</button>}
                  <span className="bh-diff-file-delta tp-mono">
                    {file.additions > 0 && <span className="tp-delta-add">+{file.additions}</span>}
                    {file.deletions > 0 && <span className="tp-delta-del">-{file.deletions}</span>}
                  </span>
                  <button type="button" className="tp-keycap bh-icon-compact" onClick={() => handleCopyText(`path:${file.path}`, file.path)} aria-label={`${t("common.action.copyPath")} ${file.path}`} title={t("common.action.copyPath")}>
                    {copiedKey === `path:${file.path}` ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
                  </button>
                </div>
              </div>
              {isOpen && (
                <div className="bh-diff-scroll">
                  {file.isBinary || file.hunks.length === 0 ? (
                    <div className="bh-diff-binary-note tp-mono">{t(file.isBinary ? "bounty.diff.binaryNote" : "bounty.diff.metaNote")}</div>
                  ) : (
                    <table className={`bh-diff-table tp-mono${wrapLines ? " is-wrapped" : ""}`}>
                      <tbody>
                        {file.hunks.map((hunk, hIdx) => (
                          <DiffHunkRows
                            key={`${file.path}-hunk-${hIdx}`} filePath={file.path} hunk={hunk} activeAnchor={activeAnchor} annotations={fileAnns}
                            composingLine={composingLine} draftComment={draftComment} annBusy={annBusy} canAnnotate={Boolean(onAddAnnotation && !mockState)}
                            onStartCompose={(lineNumber, side, codeAnchor) => { setComposingLine({ filePath: file.path, lineNumber, side, hunkHeader: hunk.header, codeAnchor }); setDraftComment(""); }}
                            onChangeDraft={setDraftComment} onCancelCompose={() => setComposingLine(null)}
                            onSubmitCompose={() => { if (composingLine && draftComment.trim() && onAddAnnotation) void runAnnOp(async () => { await onAddAnnotation({ ...composingLine, comment: draftComment.trim() }); setDraftComment(""); setComposingLine(null); }, "Failed to save comment."); }}
                            onDismissAnnotation={onDismissAnnotation ? (id) => runAnnOp(() => onDismissAnnotation(id), "Failed to dismiss comment.") : undefined}
                          />
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              )}
            </section>
          );
        })}
      </div>
    </div>
  );
});

const DiffHunkRows = memo(function DiffHunkRows({ filePath, hunk, activeAnchor, annotations, composingLine, draftComment, annBusy, canAnnotate, onStartCompose, onChangeDraft, onCancelCompose, onSubmitCompose, onDismissAnnotation }: {
  filePath: string; hunk: ParsedDiffFile["hunks"][number]; activeAnchor?: DiffAnchorTarget | null; annotations: ReviewAnnotation[];
  composingLine: { filePath: string; lineNumber: number; side: "old" | "new" } | null; draftComment: string; annBusy: boolean; canAnnotate: boolean;
  onStartCompose: (lineNumber: number, side: "old" | "new", codeAnchor: string) => void; onChangeDraft: (val: string) => void;
  onCancelCompose: () => void; onSubmitCompose: () => void; onDismissAnnotation?: (annotationId: string) => Promise<void>;
}) {
  const locale = useLocale();
  const annsByKey = useMemo(() => {
    if (annotations.length === 0) return null;
    const map = new Map<string, ReviewAnnotation[]>();
    for (const a of annotations) { const k = `${a.side}:${a.lineNumber}`; const b = map.get(k); if (b) b.push(a); else map.set(k, [a]); }
    return map;
  }, [annotations]);

  return (
    <>
      <tr className="bh-diff-row is-hunk"><td className="bh-diff-ln" aria-hidden="true">...</td><td className="bh-diff-ln" aria-hidden="true">...</td><td className="bh-diff-sign" aria-hidden="true" /><td className="bh-diff-code">{hunk.header}</td></tr>
      {hunk.lines.map((line, lineIdx) => {
        const side: "old" | "new" = line.kind === "del" ? "old" : "new";
        const num = side === "old" ? line.oldLine : line.newLine;
        const isHit = Boolean(activeAnchor && activeAnchor.filePath === filePath && activeAnchor.line && (line.newLine === activeAnchor.line || line.oldLine === activeAnchor.line));
        const lineAnns = (annsByKey && num != null ? annsByKey.get(`${side}:${num}`) : null) ?? EMPTY_ANNOTATIONS;
        const isComp = Boolean(composingLine && composingLine.filePath === filePath && composingLine.lineNumber === num && composingLine.side === side);
        return (
          <DiffLineRow key={lineIdx} locale={locale} line={line} side={side} num={num} isHit={isHit} lineAnns={lineAnns} isComp={isComp} draft={isComp ? draftComment : ""} annBusy={annBusy} canAnnotate={canAnnotate} onStartCompose={() => { if (num) onStartCompose(num, side, line.text); }} onChangeDraft={onChangeDraft} onCancelCompose={onCancelCompose} onSubmitCompose={onSubmitCompose} onDismissAnnotation={onDismissAnnotation} />
        );
      })}
    </>
  );
});

const DiffLineRow = memo(function DiffLineRow({ locale, line, side, num, isHit, lineAnns, isComp, draft, annBusy, canAnnotate, onStartCompose, onChangeDraft, onCancelCompose, onSubmitCompose, onDismissAnnotation }: {
  locale: Locale; line: ParsedDiffFile["hunks"][number]["lines"][number]; side: "old" | "new"; num: number | null | undefined;
  isHit: boolean; lineAnns: ReviewAnnotation[]; isComp: boolean; draft: string; annBusy: boolean; canAnnotate: boolean;
  onStartCompose: () => void; onChangeDraft: (v: string) => void; onCancelCompose: () => void; onSubmitCompose: () => void; onDismissAnnotation?: (id: string) => Promise<void>;
}) {
  return (
    <>
      <tr className={`bh-diff-row is-${line.kind}${isHit ? " is-anchor-hit" : ""}`} data-diff-line={num ?? undefined} data-diff-side={side}>
        <td className="bh-diff-ln">{line.oldLine ?? ""}</td>
        <td className="bh-diff-ln bh-diff-ln-new">
          <span className="bh-diff-ln-inner">
            <span>{line.newLine ?? ""}</span>
            {canAnnotate && num && (
              <button type="button" className="bh-diff-ann-btn" title={t("bounty.diff.addComment", undefined, locale)} aria-label={t("bounty.diff.addComment", undefined, locale)} onClick={onStartCompose}>
                <MessageSquarePlus size={12} aria-hidden="true" />
              </button>
            )}
          </span>
        </td>
        <td className="bh-diff-sign">{line.prefix}</td>
        <td className="bh-diff-code">{line.text}</td>
      </tr>
      {lineAnns.length > 0 && (
        <tr className="bh-diff-ann-row"><td colSpan={4}>
          <div className="bh-diff-ann-thread">
            {lineAnns.map((ann) => (
              <div key={ann.annotationId} className="bh-diff-ann-item">
                <span className={`bh-diff-ann-status is-${ann.status} tp-mono`}>{t(`bounty.diff.${ann.status === "resolved" || ann.status === "injected" ? ann.status : "open"}`, undefined, locale)}</span>
                <span className="bh-diff-ann-body">{ann.comment}</span>
                {ann.status === "open" && onDismissAnnotation && <button type="button" className="tp-keycap bh-icon-compact" disabled={annBusy} aria-label={t("bounty.diff.dismiss", undefined, locale)} onClick={() => void onDismissAnnotation(ann.annotationId)}><X size={11} aria-hidden="true" /></button>}
              </div>
            ))}
          </div>
        </td></tr>
      )}
      {isComp && (
        <tr className="bh-diff-ann-row"><td colSpan={4}>
          <div className="bh-diff-ann-composer">
            <input type="text" className="bh-input" value={draft} disabled={annBusy} autoFocus placeholder={t("bounty.diff.commentPlaceholder", undefined, locale)} onChange={(e) => onChangeDraft(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); onSubmitCompose(); } else if (e.key === "Escape") { e.preventDefault(); onCancelCompose(); } }} />
            <button type="button" className="tp-keycap bh-keycap-primary bh-compact-btn" disabled={annBusy || !draft.trim()} onClick={onSubmitCompose}><span>{t("bounty.diff.saveComment", undefined, locale)}</span></button>
            <button type="button" className="tp-keycap bh-compact-btn" disabled={annBusy} onClick={onCancelCompose}><span>{t("common.action.cancel", undefined, locale)}</span></button>
          </div>
        </td></tr>
      )}
    </>
  );
});
