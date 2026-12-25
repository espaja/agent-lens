import { useEffect, useMemo, useRef, useState, type ChangeEvent, type DragEvent } from "react";
import { AlertTriangle, ArrowLeft, Check, CheckCircle2, Copy, FileUp, Layers, Play, ShieldAlert, Sparkles, X } from "lucide-react";
import { importBountyBundle, preflightBountyBundle } from "../api/bountyClient";
import { t, useLocale, type Locale } from "../i18n/locale";
import type { BountyRepoOption, BundleImportResponse, BundlePreflightResponse, BundlePreflightTask } from "../types/bounty";
import { useDialogSurface } from "./ui/useDialogSurface";

export interface ImportBundleModalProps {
  open: boolean; entryLocked: boolean; mockState?: string | null; repos?: BountyRepoOption[]; defaultRepoPath?: string;
  onClose: () => void; onImported: (message: string, response: BundleImportResponse) => void;
}

function buildSampleBundle(defaultRepoName: string, locale: Locale): string {
  const repo = defaultRepoName || "backread", zh = locale === "zh-CN";
  const blocks = [
    ["dlv-sample-api-cache", zh ? "优化会话查询缓存" : "Optimize session query cache", "", ["lens_data/session_store.py"], [],
      zh ? "为会话列表查询增加 mtime 校验缓存，减少重复磁盘扫描开销。" : "Add mtime-validated caching for session list queries to reduce repeated disk scans.",
      zh ? ["所有现有单元测试通过", "保持只读观察语义，不修改宿主目录"] : ["All existing unit tests pass", "Strictly read-only observation semantics"]],
    ["dlv-sample-export-csv", zh ? "增加诊断结果导出" : "Add diagnostics summary export", "", ["web/src/components/SessionsWorkspace.tsx", "lens_data/session_store.py"], [".github/workflows/ci.yml"],
      zh ? "在会话工作台增加只读诊断摘要导出按钮，并同步更新 CI 检查步骤。" : "Add a read-only diagnostics summary export button in the Sessions view and update CI workflow checks.",
      zh ? ["桌面端 1440x900 与移动端 390x844 无横向溢出", "保持中英双语实时切换"] : ["Zero horizontal overflow at 1440x900 and 390x844", "Reactive EN and zh-CN copy"]],
    ["dlv-sample-gate-smoke", zh ? "补充双语 UI 冒烟断言" : "Extend bilingual UI smoke assertions", "dlv-sample-export-csv", [".harness/ui_smoke_probe.py"], [".harness/ui_smoke_probe.py"],
      zh ? "在 .harness/ui_smoke_probe.py 中增加导出按钮的可见性断言。" : "Add export button assertions inside .harness/ui_smoke_probe.py.",
      zh ? ["需人工确认修改受保护门禁脚本后再执行"] : ["Confirm protected harness change manually before execution"]],
  ] as const;
  return blocks.map(([id, title, dep, touch, sens, obj, invs]) => [
    "---", `id: ${id}`, `title: ${title}`, "mode: deliver", `repo: ${repo}`,
    ...(dep ? ["depends_on:", `  - ${dep}`] : []),
    "touch_scope:", ...touch.map((p) => `  - ${p}`),
    ...(sens.length ? ["sensitive_paths:", ...sens.map((p) => `  - ${p}`)] : []),
    "---", "", "## Objective", obj, "", "## Hard Invariants", ...invs.map((i) => `- ${i}`),
  ].join("\n")).join("\n\n===\n") + "\n";
}

function buildAuthorSkillPrompt(defaultRepoName: string, locale: Locale): string {
  const repo = defaultRepoName || "<repo-name>";
  return (locale === "zh-CN" ? [
    "请按 Backread Bounty Bundle 协议（bounty-author 规范）把我们的需求拆分为可导入的任务清单：",
    "- 每个任务块以 YAML frontmatter（--- ... ---）开头，块之间用 === 分隔；",
    `- 必填字段：id、title、mode（deliver/explore）、repo（默认 ${repo}）、touch_scope（预期改动路径模式）、depends_on（如有依赖）、sensitive_paths（如涉及 .harness/、AGENTS.md、CI 或鉴权路径）；`,
    "- 正文包含 ## Objective 与 ## Hard Invariants（可验证的验收条件）；",
    "- 按模块拆分任务，避免同时改动同一个文件。",
  ] : [
    "Convert our requirements into a Backread task bundle (following the bounty-author skill):",
    "- Emit one or more YAML-frontmatter Markdown blocks (--- ... ---) separated by ===;",
    `- Populate id, title, mode (deliver|explore), repo (default ${repo}), touch_scope (expected file globs), depends_on, and sensitive_paths (any .harness/, AGENTS.md, CI, or auth paths);`,
    "- Include ## Objective and ## Hard Invariants with concrete, verifiable acceptance criteria;",
    "- Slice by module boundaries so parallel tasks in the same repo do not collide on hot files.",
  ]).join("\n");
}

const basenameOfPath = (raw: string) => { const c = raw.replace(/\/+$/, ""), p = c.split("/"); return p[p.length - 1] || c || "backread"; };

export function ImportBundleModal({ open, entryLocked, mockState, repos = [], defaultRepoPath = "", onClose, onImported }: ImportBundleModalProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const [content, setContent] = useState("");
  const [selectedRepoPath, setSelectedRepoPath] = useState(() => defaultRepoPath || repos[0]?.repoPath || "");
  const [report, setReport] = useState<BundlePreflightResponse | null>(null);
  const [reportSnapshot, setReportSnapshot] = useState<{ content: string; defaultRepo: string } | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [deferredIds, setDeferredIds] = useState<Set<string>>(() => new Set());
  const [preAuthById, setPreAuthById] = useState<Record<string, boolean>>({});
  const [applyChain, setApplyChain] = useState(false);
  const [checking, setChecking] = useState(false);
  const [importing, setImporting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const [copiedPrompt, setCopiedPrompt] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const wasOpenRef = useRef(false);
  const preflightSeqRef = useRef(0);

  const clearPreflightReport = () => {
    preflightSeqRef.current += 1;
    setReport(null);
    setReportSnapshot(null);
    setSelectedIds(new Set());
    setDeferredIds(new Set());
    setPreAuthById({});
    setApplyChain(false);
  };

  const repoOptions = useMemo<BountyRepoOption[]>(() => repos.length > 0 ? repos
    : defaultRepoPath ? [{ repoPath: defaultRepoPath, repoName: basenameOfPath(defaultRepoPath), bountyCount: 0, activeCount: 0, blockedCount: 0, readyCount: 0, entryLocked: false }] : [], [repos, defaultRepoPath]);
  const defaultRepoName = useMemo(() => repoOptions.find((r) => r.repoPath === selectedRepoPath)?.repoName || (selectedRepoPath ? basenameOfPath(selectedRepoPath) : repoOptions[0]?.repoName || "backread"), [repoOptions, selectedRepoPath]);

  useEffect(() => {
    const justOpened = open && !wasOpenRef.current;
    wasOpenRef.current = open;
    if (!open) return;
    if (justOpened) {
      setErrorMsg(null);
      clearPreflightReport();
      setSelectedRepoPath(defaultRepoPath && repoOptions.some((r) => r.repoPath === defaultRepoPath) ? defaultRepoPath : (repoOptions[0]?.repoPath || ""));
      return;
    }
    setSelectedRepoPath((prev) => {
      const next = (prev && repoOptions.some((r) => r.repoPath === prev)) ? prev : (defaultRepoPath && repoOptions.some((r) => r.repoPath === defaultRepoPath) ? defaultRepoPath : (repoOptions[0]?.repoPath || ""));
      if (next !== prev) clearPreflightReport();
      return next;
    });
  }, [open, defaultRepoPath, repoOptions]);

  const { surfaceRef, backdropProps } = useDialogSurface<HTMLDivElement>({
    open,
    onClose,
    canClose: !checking && !importing,
    initialFocusRef: textareaRef,
    contentKey: report ? "preflight" : "edit",
  });
  useEffect(() => { if (open && !report) textareaRef.current?.focus(); }, [open, report]);

  const runPreflight = async (rawText?: string, repoOverride?: string) => {
    const text = (rawText ?? content).trim();
    const targetRepo = (repoOverride ?? selectedRepoPath).trim();
    if (!text) { setErrorMsg(tx("bounty.bundle.emptyError")); return; }
    const seq = ++preflightSeqRef.current;
    setChecking(true); setErrorMsg(null);
    try {
      const res = await preflightBountyBundle({ content: text, format: "auto", defaultRepo: targetRepo || undefined });
      if (seq !== preflightSeqRef.current) return;
      setReport(res);
      setReportSnapshot({ content: text, defaultRepo: targetRepo });
      setSelectedIds(new Set(res.tasks.filter((i) => i.defaultSelected).map((i) => i.id)));
      setDeferredIds(new Set(res.tasks.filter((i) => i.defaultDeferred).map((i) => i.id)));
      setPreAuthById(Object.fromEntries(res.tasks.filter((i) => i.sensitiveHits.length > 0).map((i) => [i.id, false])));
      setApplyChain(res.suggestedChainEdges.length > 0);
    } catch (err) { if (seq === preflightSeqRef.current) setErrorMsg(err instanceof Error ? err.message : String(err)); }
    finally { if (seq === preflightSeqRef.current) setChecking(false); }
  };

  const handleFileLoad = async (file: File) => {
    if (checking || importing) return;
    try {
      const text = await file.text();
      clearPreflightReport();
      setContent(text);
      setErrorMsg(null);
      await runPreflight(text, selectedRepoPath);
    } catch (err) { setErrorMsg(err instanceof Error ? err.message : String(err)); }
  };

  const toggleSet = (setter: React.Dispatch<React.SetStateAction<Set<string>>>, id: string) =>
    setter((prev) => { const n = new Set(prev); if (n.has(id)) n.delete(id); else n.add(id); return n; });

  const launchCounts = useMemo(() => {
    if (!report) return { selected: 0, launch: 0, defer: 0 };
    let launch = 0, defer = 0;
    for (const tk of report.tasks) { if (selectedIds.has(tk.id)) { if (deferredIds.has(tk.id)) defer += 1; else launch += 1; } }
    return { selected: launch + defer, launch, defer };
  }, [report, selectedIds, deferredIds]);

  const effectiveWaves = !report ? 0 : (applyChain && report.chainedWaves.length > 0 ? report.chainedWaves.length : report.waves.length);

  const handleConfirmImport = async () => {
    if (!report || !reportSnapshot || launchCounts.selected === 0) return;
    if (reportSnapshot.content !== content.trim() || reportSnapshot.defaultRepo !== selectedRepoPath.trim()) {
      clearPreflightReport();
      return;
    }
    setImporting(true); setErrorMsg(null);
    try {
      const preAuthorizedPaths: Record<string, string[]> = {};
      for (const tk of report.tasks) if (selectedIds.has(tk.id) && preAuthById[tk.id] && tk.sensitiveHits.length > 0) preAuthorizedPaths[tk.id] = tk.sensitiveHits;
      const res = await importBountyBundle({
        content: reportSnapshot.content,
        format: "auto",
        defaultRepo: reportSnapshot.defaultRepo || undefined,
        selectedIds: Array.from(selectedIds),
        deferredIds: Array.from(deferredIds).filter((id) => selectedIds.has(id)),
        preAuthorizedPaths,
        applySuggestedChain: applyChain,
      });
      clearPreflightReport(); setContent("");
      onImported(tx("bounty.bundle.importedToast", { total: res.importedCount, launched: res.launchedCount, waiting: res.waitingCount, deferred: res.deferredCount }), res);
    } catch (err) { setErrorMsg(err instanceof Error ? err.message : String(err)); }
    finally { setImporting(false); }
  };

  if (!open) return null;
  const isMockPreview = Boolean(mockState);
  const launchBtnLabel = launchCounts.launch > 0 && launchCounts.defer > 0 ? tx("bounty.bundle.launchAndDeferBtn", { launch: launchCounts.launch, defer: launchCounts.defer })
    : launchCounts.launch > 0 ? tx("bounty.bundle.launchBtn", { launch: launchCounts.launch }) : tx("bounty.bundle.stageDeferredBtn", { defer: launchCounts.defer });

  return (
    <div className="tp-modal-backdrop bh-modal-backdrop" role="presentation" {...backdropProps}>
      <div ref={surfaceRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="bh-import-bundle-title" data-modal="import-bundle" className="tp-module bh-modal bh-bundle-modal">
        <div className="bh-modal-head">
          <div className="bh-modal-title-group">
            <h2 id="bh-import-bundle-title" className="bh-modal-title">{tx("bounty.bundle.title")}</h2>
            <p className="bh-modal-sub">{tx(report ? "bounty.bundle.preflightSub" : "bounty.bundle.sub")}</p>
          </div>
          <button type="button" className="tp-keycap bh-icon-keycap" onClick={onClose} aria-label={tx("common.action.close")}><X size={14} aria-hidden="true" /></button>
        </div>

        <div className="bh-modal-body">
          {!report ? (
            <>
              {repoOptions.length > 0 && (
                <div className="bh-field">
                  <label htmlFor="bh-bundle-repo" className="bh-field-label">{tx("bounty.bundle.defaultRepo")}</label>
                  <select id="bh-bundle-repo" className="bh-select" disabled={checking || importing} value={selectedRepoPath} onChange={(e) => { clearPreflightReport(); setSelectedRepoPath(e.target.value); }}>
                    {repoOptions.map((r) => <option key={r.repoPath} value={r.repoPath}>{r.repoName || basenameOfPath(r.repoPath)}</option>)}
                  </select>
                </div>
              )}
              <div className={`bh-bundle-dropzone${dragging ? " is-dragging" : ""}`} onDragOver={(e: DragEvent<HTMLDivElement>) => { e.preventDefault(); setDragging(true); }} onDragLeave={() => setDragging(false)} onDrop={(e: DragEvent<HTMLDivElement>) => { e.preventDefault(); setDragging(false); const f = e.dataTransfer.files?.[0]; if (f) void handleFileLoad(f); }}>
                <div className="bh-bundle-drop-copy"><FileUp size={15} className="icon-shrink" aria-hidden="true" /><span>{tx("bounty.bundle.dropLabel")}</span></div>
                <div className="bh-bundle-drop-actions">
                  <input ref={fileInputRef} type="file" accept=".md,.markdown,.json,.txt" tabIndex={-1} aria-hidden="true" className="bh-sr-only" onChange={(e: ChangeEvent<HTMLInputElement>) => { const f = e.target.files?.[0]; e.target.value = ""; if (f) void handleFileLoad(f); }} />
                  <button type="button" className="tp-keycap bh-starter-pill" onClick={() => fileInputRef.current?.click()}><span>{tx("bounty.bundle.chooseFile")}</span></button>
                  <button type="button" data-action="bundle-load-sample" className="tp-keycap bh-starter-pill" onClick={() => { setContent(buildSampleBundle(defaultRepoName, locale)); setErrorMsg(null); }}><Sparkles size={12} aria-hidden="true" /><span>{tx("bounty.bundle.loadSample")}</span></button>
                  <button type="button" data-action="bundle-copy-prompt" className="tp-keycap bh-starter-pill" onClick={() => { const p = buildAuthorSkillPrompt(defaultRepoName, locale); void navigator.clipboard.writeText(p).then(() => { setCopiedPrompt(true); window.setTimeout(() => setCopiedPrompt(false), 1800); }).catch(() => setErrorMsg(p)); }}>
                    {copiedPrompt ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
                    <span>{tx(copiedPrompt ? "bounty.bundle.copiedSkillPrompt" : "bounty.bundle.copySkillPrompt")}</span>
                  </button>
                </div>
              </div>
              <div className="bh-field">
                <label htmlFor="bh-bundle-content" className="bh-field-label">{tx("bounty.bundle.pasteLabel")}</label>
                <textarea ref={textareaRef} id="bh-bundle-content" data-field="bundle-content" className="bh-textarea bh-bundle-textarea tp-mono" rows={10} disabled={checking || importing} value={content} onChange={(e) => { clearPreflightReport(); setContent(e.target.value); if (errorMsg) setErrorMsg(null); }} placeholder={tx("bounty.bundle.pastePlaceholder")} />
              </div>
            </>
          ) : (
            <div className="bh-bundle-preflight" data-slot="bundle-preflight">
              <div className="bh-bundle-stats">
                <span className="bh-bundle-stat-pill tp-mono">{tx("bounty.bundle.statTasks", { n: report.summary.totalTasks })}</span>
                <span className="bh-bundle-stat-pill tp-mono">{tx(report.summary.repoCount === 1 ? "bounty.bundle.statRepoOne" : "bounty.bundle.statRepos", { n: report.summary.repoCount })}</span>
                <span className="bh-bundle-stat-pill tp-mono"><Layers size={12} aria-hidden="true" /><span>{tx("bounty.bundle.statWaves", { n: effectiveWaves })}</span></span>
                <span className="bh-bundle-stat-pill is-green tp-mono">{tx("bounty.bundle.statReady", { n: report.summary.greenCount })}</span>
                {report.summary.amberCount > 0 && <span className="bh-bundle-stat-pill is-amber tp-mono">{tx("bounty.bundle.statNeedsDecision", { n: report.summary.amberCount })}</span>}
                {report.summary.protectedTaskCount > 0 && <span className="bh-bundle-stat-pill is-red tp-mono">{tx("bounty.bundle.statProtected", { n: report.summary.protectedTaskCount })}</span>}
              </div>
              <div className="bh-bundle-strategy"><span>{tx(`bounty.bundle.strategy.${report.summary.recommendedStrategy}`)}</span></div>
              {report.conflicts.length > 0 && (
                <div className="bh-bundle-conflicts" data-slot="bundle-conflicts">
                  <div className="bh-bundle-conflicts-head"><AlertTriangle size={14} className="icon-shrink" aria-hidden="true" /><span>{tx("bounty.bundle.conflictsTitle", { n: report.conflicts.length })}</span></div>
                  <ul className="bh-bundle-conflict-list">
                    {report.conflicts.map((c, idx) => <li key={`${c.taskA}-${c.taskB}-${idx}`}><span className="tp-mono">{c.taskA} ↔ {c.taskB}</span><span className="bh-bundle-conflict-paths tp-mono">{c.overlappingPaths.join(", ")}</span></li>)}
                  </ul>
                  {report.suggestedChainEdges.length > 0 && (
                    <label className="bh-bundle-check-inline"><input type="checkbox" checked={applyChain} onChange={(e) => setApplyChain(e.target.checked)} /><span>{tx("bounty.bundle.autoChainToggle", { waves: report.chainedWaves.length })}</span></label>
                  )}
                </div>
              )}
              <ul className="bh-bundle-task-list">
                {report.tasks.map((task: BundlePreflightTask) => {
                  const isSel = selectedIds.has(task.id), isBlocked = task.blockingIssues.length > 0;
                  const riskLabel = tx(isBlocked ? "bounty.bundle.riskBlocked" : task.riskLevel === "red" ? "bounty.bundle.riskRed" : task.riskLevel === "amber" ? "bounty.bundle.riskAmber" : "bounty.bundle.riskGreen");
                  return (
                    <li key={task.id} data-bundle-task={task.id} data-risk={task.riskLevel} className={`bh-bundle-task-row is-${task.riskLevel}${!isSel ? " is-unchecked" : ""}`}>
                      <div className="bh-bundle-task-top">
                        <label className="bh-bundle-task-check"><input type="checkbox" checked={isSel} disabled={isBlocked} onChange={() => { if (!isBlocked) toggleSet(setSelectedIds, task.id); }} /><span className="bh-bundle-task-title">{task.title}</span></label>
                        <div className="bh-bundle-task-badges">
                          <span className="bh-bundle-chip tp-mono">{tx("bounty.bundle.waveTag", { n: task.wave })}</span>
                          {task.repoName && <span className="bh-bundle-chip tp-mono">{task.repoName}</span>}
                          <span className={`bh-bundle-risk-pill is-${task.riskLevel}`}>
                            {task.riskLevel === "green" ? <CheckCircle2 size={11} aria-hidden="true" /> : task.riskLevel === "red" ? <ShieldAlert size={11} aria-hidden="true" /> : <AlertTriangle size={11} aria-hidden="true" />}
                            <span>{riskLabel}</span>
                          </span>
                        </div>
                      </div>
                      <div className="bh-bundle-task-meta tp-mono">
                        <span>{task.id}</span><span>·</span><span>{task.mode}</span>
                        {task.dependsOn.length > 0 && <><span>·</span><span>{tx("bounty.dag.after")} {task.dependsOn.join(", ")}</span></>}
                      </div>
                      {task.protectedHits.length > 0 && (
                        <div className="bh-bundle-alert is-red">
                          <div className="bh-bundle-alert-paths"><span>{tx("bounty.bundle.protectedHint")}</span> <span className="tp-mono">{task.protectedHits.join(", ")}</span></div>
                          {isSel && <label className="bh-bundle-check-inline"><input type="checkbox" checked={deferredIds.has(task.id)} onChange={() => toggleSet(setDeferredIds, task.id)} /><span>{tx("bounty.bundle.deferToggle")}</span></label>}
                        </div>
                      )}
                      {task.sensitiveHits.length > 0 && (
                        <div className="bh-bundle-alert is-amber">
                          <div className="bh-bundle-alert-paths"><span>{tx("bounty.bundle.sensitiveHint")}</span> <span className="tp-mono">{task.sensitiveHits.join(", ")}</span></div>
                          {isSel && <label className="bh-bundle-check-inline"><input type="checkbox" checked={Boolean(preAuthById[task.id])} onChange={() => setPreAuthById((p) => ({ ...p, [task.id]: !p[task.id] }))} /><span>{tx("bounty.bundle.preAuthToggle")}</span></label>}
                        </div>
                      )}
                      {isBlocked && <div className="bh-bundle-alert is-red">{task.blockingIssues.join(" · ")}</div>}
                    </li>
                  );
                })}
              </ul>
              {isMockPreview && <p className="bh-bundle-mock-note">{tx("bounty.bundle.mockNote")}</p>}
            </div>
          )}
          {errorMsg && <div className="bh-modal-error" role="alert">{errorMsg}</div>}
        </div>

        <div className="bh-modal-foot">
          {report ? (
            <>
              <button type="button" data-action="bundle-back" className="tp-keycap bh-btn" onClick={() => { setReport(null); setErrorMsg(null); }} disabled={importing}><ArrowLeft size={13} aria-hidden="true" /><span>{tx("bounty.bundle.backToEdit")}</span></button>
              <button type="button" data-action="bundle-launch" className="tp-keycap bh-keycap-primary bh-btn" disabled={importing || entryLocked || isMockPreview || launchCounts.selected === 0} onClick={() => void handleConfirmImport()}><Play size={13} aria-hidden="true" /><span>{importing ? tx("bounty.bundle.launching") : launchBtnLabel}</span></button>
            </>
          ) : (
            <>
              <button type="button" className="tp-keycap bh-btn" onClick={onClose} disabled={checking}><span>{tx("common.action.cancel")}</span></button>
              <button type="button" data-action="bundle-run-preflight" className="tp-keycap bh-keycap-primary bh-btn" disabled={checking || !content.trim()} onClick={() => void runPreflight()}><Play size={13} aria-hidden="true" /><span>{tx(checking ? "bounty.bundle.checking" : "bounty.bundle.runPreflight")}</span></button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
