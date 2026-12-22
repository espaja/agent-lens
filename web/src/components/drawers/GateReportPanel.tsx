import { memo, useMemo } from "react";
import { Activity, AlertTriangle, Check, CheckCircle2, ChevronRight, Clock, Copy, MinusCircle, XCircle } from "lucide-react";
import { t, useLocale, type Locale } from "../../i18n/locale";
import type { BountyHeartbeat, BountyStatus, EvidenceGateRef, GateReport, GateStageItem, GateStageStatus } from "../../types/bounty";
import { formatAttempt } from "../../utils/formatters";
import { useClipboardCopy } from "../manage/useClipboardCopy";

export interface GateReportPanelProps {
  report: GateReport | null; gateStages?: GateStageItem[] | null; heartbeat?: BountyHeartbeat | null;
  status?: BountyStatus; stopReason?: string; maxStrikes?: number;
  attemptKind?: "strike" | "manual_verify" | "merge_rebase_gate"; verifyIndex?: number | null; rebaseIndex?: number | null;
  gateRefs?: EvidenceGateRef[]; onJumpToDiffFile?: (filePath: string, line?: number) => void;
}

const CANONICAL_STAGES: ReadonlyArray<[string, string]> = [
  ["anti_tamper", "Anti-Tamper"], ["repo_hygiene", "Repo Hygiene"], ["ast_grep", "AST-Grep Policy"],
  ["typecheck", "TypeScript Typecheck"], ["vite_build", "Vite Build"], ["unit_tests", "Python Unit Tests"], ["ui_smoke", "Dual-Viewport UI Smoke"],
];
const STAGE_LABELS: Record<string, string> = {
  runner: "Agent Runner", runner_failed: "Agent Runner", runner_idle_timeout: "Idle Timeout", runner_timeout: "Runtime Ceiling",
  runner_config: "Runner Configuration", runner_aborted: "Runner Aborted", gate_timeout: "Gate Timeout", empty_diff: "Workspace Diff",
  merge_gate: "Merge Gate", spike_smoke: "Spike Smoke", oracle: "Custom Oracle",
  ...Object.fromEntries(CANONICAL_STAGES),
};
const REDUNDANT_DETAILS = new Set(["passed", "failed", "running", "skipped", "skipped (fail-closed)"]);
const DIAG_HEADER_RE = /^(bounty_id|strike|attempt|stage|exit_code|command|reason|duration_ms|created_at)\s*:/i;
const DIAG_SECTION_RE = /^-{2,}\s*(.+?)\s*-{2,}$/;
const DIAG_SIGNAL_RE = /(\bFAILED\b|\bFAIL\b|\bERROR\b|error:|\w+Error\b|Exception\b|Traceback|assert(ion)?\b|Tampered|ANTI_TAMPER:|violation|denied|not found|No such file|cannot|refused|✗|❌|exit(ed)? (with )?(code|status) [1-9])/i;
const DIAG_CONT_RE = /^(\s+\S|[-*•]\s|\d+[.)]\s)/;

export function formatDurationMs(ms: number | null | undefined): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return "--";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60), r = Math.round(s % 60);
  return r > 0 ? `${m}m ${r}s` : `${m}m`;
}

export function formatDurationSec(sec: number | null | undefined): string {
  if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "--";
  if (sec < 60) return `${Math.floor(sec)}s`;
  const m = Math.floor(sec / 60), r = Math.floor(sec % 60);
  if (m < 60) return r > 0 ? `${m}m ${r}s` : `${m}m`;
  const h = Math.floor(m / 60), rm = m % 60;
  return rm > 0 ? `${h}h ${rm}m` : `${h}h`;
}

const fmtIso = (iso?: string | null) => { if (!iso) return ""; const d = new Date(iso); return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }); };
const humanStage = (s: string) => { const k = (s || "").trim().toLowerCase(); return STAGE_LABELS[k] || (!k ? "Gate" : k.split(/[_\s-]+/).filter(Boolean).map((p) => p[0].toUpperCase() + p.slice(1)).join(" ")); };
const parseTimeoutSec = (r?: string | null) => { const m = r?.match(/after\s+(\d+(?:\.\d+)?)\s*s\b/i); const v = m ? Number.parseFloat(m[1]) : 0; return Number.isFinite(v) && v > 0 ? v : null; };
const isLegacyZeroTimeout = (r: GateReport | null) => Boolean(r && !r.passed && ((r.stage || "").toLowerCase().includes("timeout") || (r.reason || "").toLowerCase().includes("timed out")) && (!r.durationMs || r.durationMs <= 0) && r.exitCode === 0);
const stageStatusText = (s: GateStageStatus, loc: Locale) => t(`bounty.gate.status.${s === "passed" || s === "failed" || s === "running" ? s : "skipped"}`, undefined, loc);
const hasInfoDetail = (s: GateStageItem, loc: Locale) => { const tr = (s.detail || "").trim(), l = tr.toLowerCase(); return Boolean(tr && !REDUNDANT_DETAILS.has(l) && l !== stageStatusText(s.status, loc).toLowerCase()); };

function deriveFallbackStages(report: GateReport, locale: Locale): GateStageItem[] {
  const k = (report.stage || "").trim().toLowerCase(), ci = CANONICAL_STAGES.findIndex(([id]) => id === k);
  if (k === "merge_gate") return report.passed ? CANONICAL_STAGES.map(([id, label]) => ({ id, label, status: "passed", exitCode: 0, durationMs: null, detail: "" })) : [{ id: "merge_gate", label: "Merge Gate", status: "failed", exitCode: report.exitCode, durationMs: null, detail: report.reason || "" }];
  if (ci >= 0) return CANONICAL_STAGES.map(([id, label], idx) => idx < ci ? { id, label, status: "passed", exitCode: 0, durationMs: null, detail: "" }
    : idx === ci ? { id, label, status: report.passed ? "passed" : "failed", exitCode: report.exitCode, durationMs: null, detail: report.reason || "" }
    : { id, label, status: report.passed ? "passed" : "skipped", exitCode: null, durationMs: null, detail: report.passed ? "" : t("bounty.gate.status.skipped", undefined, locale) });
  return [{ id: k || "gate", label: humanStage(k), status: k === "running" ? "running" : report.passed ? "passed" : "failed", exitCode: report.exitCode, durationMs: isLegacyZeroTimeout(report) ? null : report.durationMs, detail: report.reason || "" }];
}

function StageIcon({ status }: { status: GateStageStatus }) {
  const Icon = status === "passed" ? CheckCircle2 : status === "failed" ? XCircle : status === "running" ? Activity : MinusCircle;
  return <Icon size={14} className={`bh-stage-icon is-${status === "passed" || status === "failed" || status === "running" ? status : "skipped"} icon-shrink`} aria-hidden="true" />;
}

type StageGroup = { kind: "stage"; stage: GateStageItem } | { kind: "skipped"; stages: GateStageItem[] };
function groupStages(stages: GateStageItem[]): StageGroup[] {
  const out: StageGroup[] = []; let run: GateStageItem[] = [];
  const flush = () => { if (run.length >= 2) out.push({ kind: "skipped", stages: run }); else if (run.length === 1) out.push({ kind: "stage", stage: run[0] }); run = []; };
  for (const s of stages) { if (s.status === "skipped") run.push(s); else { flush(); out.push({ kind: "stage", stage: s }); } }
  flush(); return out;
}

export function extractRootCauseLines(diagnostics: string, reason: string): string[] {
  const sections: Array<{ name: string; lines: string[] }> = [{ name: "header", lines: [] }];
  let cur = sections[0], headerReason = "";
  for (const raw of diagnostics.split(/\r?\n/)) {
    const line = raw.replace(/\s+$/, ""), tr = line.trim(); if (!tr) continue;
    const sec = tr.match(DIAG_SECTION_RE);
    if (sec) { cur = { name: sec[1].toLowerCase(), lines: [] }; sections.push(cur); continue; }
    if (cur.name === "header" && DIAG_HEADER_RE.test(tr)) { if (/^reason\s*:/i.test(tr)) headerReason = tr.slice(tr.indexOf(":") + 1).trim(); continue; }
    cur.lines.push(line);
  }
  const rank = (n: string) => (n.includes("stderr") ? (n.includes("runner") ? 1 : 0) : n === "header" ? 3 : 2);
  const ordered = sections.filter((s) => s.lines.length > 0).sort((a, b) => rank(a.name) - rank(b.name));
  const rKey = reason.trim(), picked: string[] = [], seen = new Set<string>();
  const push = (l: string) => { const k = l.trim(); if (!k || k === rKey || seen.has(k)) return; seen.add(k); picked.push(l.length > 320 ? `${l.slice(0, 320)}…` : l); };
  for (const sec of ordered) {
    for (let i = 0; i < sec.lines.length && picked.length < 10; i++) {
      if (!DIAG_SIGNAL_RE.test(sec.lines[i])) continue;
      push(sec.lines[i]);
      for (let j = i + 1; j < sec.lines.length && j <= i + 6 && DIAG_CONT_RE.test(sec.lines[j]); j++) push(sec.lines[j]);
    }
    if (picked.length >= 10) break;
  }
  if (picked.length === 0) { const body = ordered.find((s) => s.name !== "header") || ordered[0]; body?.lines.slice(-6).forEach(push); }
  if (picked.length === 0 && headerReason) push(headerReason);
  return picked.slice(0, 10);
}

export const GateReportPanel = memo(function GateReportPanel({ report, gateStages, heartbeat, status, stopReason, maxStrikes, attemptKind, verifyIndex, rebaseIndex, gateRefs = [], onJumpToDiffFile }: GateReportPanelProps) {
  const locale = useLocale(), isZh = locale === "zh-CN";
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const { copiedKey, handleCopyText } = useClipboardCopy();

  const resolvedStages = useMemo<GateStageItem[]>(() => {
    const base = Array.isArray(gateStages) && gateStages.length > 0 ? gateStages : report ? deriveFallbackStages(report, locale) : [];
    if (base.length <= 1 || !report) return base;
    const timed = base.filter((s) => typeof s.durationMs === "number" && Number.isFinite(s.durationMs));
    return timed.length === 1 && typeof report.durationMs === "number" && report.durationMs > 0 && timed[0].durationMs === report.durationMs
      ? base.map((s) => s.id === timed[0].id ? { ...s, durationMs: null } : s) : base;
  }, [gateStages, report, locale]);

  const isRunning = status === "RUNNING" || Boolean(heartbeat?.active) || report?.stage === "running";
  const rawJson = useMemo(() => report ? JSON.stringify(report, null, 2) : "", [report]);
  const tone = (isRunning && !report) || report?.stage === "running" ? "is-running" : report?.passed ? "is-passed" : "is-failed";
  const bannerReason = report?.reason?.trim() || stopReason?.trim() || (tone === "is-running" ? `${isZh ? "阶段" : "Phase"}: ${heartbeat?.phase || "runner"}` : "");
  const diagText = (report?.diagnostics || "").trim(), isFailed = Boolean(report && !report.passed && tone === "is-failed");
  const rootCauseLines = useMemo(() => isFailed && diagText ? extractRootCauseLines(diagText, bannerReason) : [], [isFailed, diagText, bannerReason]);
  const diagLineCount = useMemo(() => diagText ? diagText.split(/\r?\n/).length : 0, [diagText]);
  const stageGroups = useMemo(() => groupStages(resolvedStages), [resolvedStages]);

  if (!report && resolvedStages.length === 0 && !heartbeat?.active) {
    return (
      <div className="tp-inspector-block">
        <span className="tp-inspector-label">{tx("bounty.gate.title")}</span>
        <div className="bh-drawer-empty bh-drawer-empty-compact">
          <Clock size={16} className="bh-empty-icon" aria-hidden="true" /><span className="bh-empty-title">{tx("bounty.gate.emptyTitle")}</span><p className="bh-empty-copy">{tx("bounty.gate.emptyCopy")}</p>
        </div>
      </div>
    );
  }

  const failedStage = resolvedStages.find((s) => s.status === "failed");
  const heading = tone === "is-running" ? tx("bounty.gate.verdictRunning") : tone === "is-passed" ? tx("bounty.gate.verdictPassed") : tx("bounty.gate.verdictBlocked", { stage: failedStage?.label || humanStage(report?.stage || "gate") });
  const legacyZero = isLegacyZeroTimeout(report), parsedTo = legacyZero ? parseTimeoutSec(report?.reason) : null;

  return (
    <div className="bh-gate-panel">
      <div className={`bh-gate-banner ${tone}`}>
        <div className="bh-gate-banner-top">
          <div className="bh-gate-banner-title-row">
            {tone === "is-passed" ? <CheckCircle2 size={15} className="bh-stage-icon is-passed icon-shrink" aria-hidden="true" /> : tone === "is-failed" ? <AlertTriangle size={15} className="bh-stage-icon is-failed icon-shrink" aria-hidden="true" /> : <Activity size={15} className="bh-stage-icon is-running icon-shrink" aria-hidden="true" />}
            <span className="bh-gate-verdict">{heading}</span>
          </div>
          {report && (
            <div className="bh-gate-meta tp-mono">
              <span>{formatAttempt({ strike: report.strike, kind: attemptKind, maxStrikes, verifyIndex, rebaseIndex }, locale)}</span>
              <span aria-hidden="true">·</span>
              {legacyZero ? <span>{parsedTo !== null ? tx("bounty.timeout.afterDuration", { dur: formatDurationSec(parsedTo) }) : tx("bounty.timeout.unknownDuration")}</span> : (
                <><span>{isZh ? `退出码 ${report.exitCode}` : `Exit ${report.exitCode}`}</span><span aria-hidden="true">·</span><span>{formatDurationMs(report.durationMs)}</span></>
              )}
              {report.createdAt && <><span aria-hidden="true">·</span><span>{fmtIso(report.createdAt)}</span></>}
            </div>
          )}
        </div>
        {bannerReason && <p className="bh-gate-reason">{bannerReason}</p>}
        {isFailed && diagText && (
          <div className="bh-gate-rootcause" data-slot="gate-root-cause">
            <div className="bh-gate-rootcause-head">
              <span className="tp-inspector-label">{tx(rootCauseLines.length > 0 ? "bounty.gate.rootCause" : "bounty.gate.diagnostics")}</span>
              <button type="button" data-action="copy-diagnostics" className="tp-keycap bh-compact-btn" onClick={() => handleCopyText("diagnostics", diagText)} title={tx("bounty.gate.copyDiagnostics")}>
                {copiedKey === "diagnostics" ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <Copy size={12} className="icon-shrink" aria-hidden="true" />}
                <span>{tx(copiedKey === "diagnostics" ? "common.action.copied" : "bounty.gate.copyDiagnostics")}</span>
              </button>
            </div>
            {rootCauseLines.length > 0 && <pre className="bh-gate-rootcause-pre tp-mono">{rootCauseLines.join("\n")}</pre>}
            {gateRefs.length > 0 && onJumpToDiffFile && (
              <div className="bh-linkage-strip">
                {gateRefs.slice(0, 6).map((ref, idx) => (
                  <button key={`${ref.filePath}:${ref.lineStart ?? idx}`} type="button" className="tp-keycap bh-linkage-pill tp-mono" onClick={() => onJumpToDiffFile(ref.filePath, ref.lineStart ?? undefined)}>
                    {tx("bounty.linkage.jumpToDiff")} · {ref.filePath}{ref.lineStart ? `:${ref.lineStart}` : ""}
                  </button>
                ))}
              </div>
            )}
            <details className="bh-gate-diag-details">
              <summary className="bh-gate-diag-summary tp-mono"><ChevronRight size={12} className="bh-disclosure-chevron icon-shrink" aria-hidden="true" /><span>{tx("bounty.gate.fullDiagnostics")} · {diagLineCount}</span></summary>
              <pre className="bh-gate-diag-pre tp-mono">{diagText}</pre>
            </details>
          </div>
        )}
        {heartbeat?.active && (
          <div className="bh-heartbeat-strip tp-mono">
            <span className="bh-live-dot" aria-hidden="true" />
            <span>{isZh ? `阶段：${heartbeat.phase || "runner"} · 已运行 ${formatDurationSec(heartbeat.elapsedSeconds)} · 空闲 ${formatDurationSec(heartbeat.idleSeconds)} / ${formatDurationSec(heartbeat.idleTimeoutSec)}` : `Phase: ${heartbeat.phase || "runner"} · Elapsed ${formatDurationSec(heartbeat.elapsedSeconds)} · Idle ${formatDurationSec(heartbeat.idleSeconds)} / ${formatDurationSec(heartbeat.idleTimeoutSec)}`}</span>
            {heartbeat.lastActivitySource && <span className="bh-heartbeat-source">{isZh ? `信号：${heartbeat.lastActivitySource}` : `signal: ${heartbeat.lastActivitySource}`}</span>}
          </div>
        )}
      </div>

      {resolvedStages.length > 0 && (
        <div className="bh-gate-stages" role="list" aria-label={tx("bounty.gate.title")}>
          {stageGroups.map((g) => g.kind === "skipped" ? (
            <div key={`skipped-${g.stages[0].id}`} role="listitem" className="bh-gate-stage-row bh-gate-stage-group is-skipped">
              <details className="bh-gate-skip-details">
                <summary className="bh-gate-skip-summary">
                  <StageIcon status="skipped" /><span className="bh-gate-stage-label">{tx("bounty.gate.skippedCount", { n: g.stages.length })}</span>
                  <span className="bh-gate-stage-badge is-skipped tp-mono">{tx("bounty.gate.failClosed")}</span>
                  <ChevronRight size={12} className="bh-disclosure-chevron bh-gate-skip-chevron icon-shrink" aria-hidden="true" />
                </summary>
                <ul className="bh-gate-skip-list">
                  {g.stages.map((s) => <li key={s.id} className="bh-gate-skip-item"><span className="bh-gate-skip-name">{s.label}</span>{hasInfoDetail(s, locale) && <span className="bh-gate-skip-detail tp-mono">{s.detail}</span>}</li>)}
                </ul>
              </details>
            </div>
          ) : <StageRow key={g.stage.id} stage={g.stage} />)}
        </div>
      )}

      {report && (
        <details className="bh-raw-disclosure">
          <summary className="bh-raw-disclosure-summary"><span>{tx("bounty.gate.rawJson")}</span></summary>
          <div className="bh-raw-disclosure-body">
            <div className="bh-raw-disclosure-bar">
              <span className="tp-mono bh-raw-disclosure-hint">{report.command || (isZh ? "门禁报告" : "gate report")}</span>
              <button type="button" className="tp-keycap bh-compact-btn" onClick={() => handleCopyText("gate-json", rawJson)}>
                {copiedKey === "gate-json" ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <Copy size={12} className="icon-shrink" aria-hidden="true" />}
                <span>{tx(copiedKey === "gate-json" ? "common.action.copied" : "bounty.gate.copyJson")}</span>
              </button>
            </div>
            <pre className="tp-code-pre">{rawJson}</pre>
          </div>
        </details>
      )}
    </div>
  );
});

const StageRow = memo(function StageRow({ stage }: { stage: GateStageItem }) {
  const locale = useLocale(), isZh = locale === "zh-CN";
  const dk = `bounty.stage.${(stage.id || "").trim().toLowerCase()}.desc`, tr = t(dk, undefined, locale), desc = tr !== dk ? tr : "";
  return (
    <div role="listitem" className={`bh-gate-stage-row is-${stage.status}`}>
      <div className="bh-gate-stage-main">
        <StageIcon status={stage.status} /><span className="bh-gate-stage-label">{stage.label}</span>
        <span className={`bh-gate-stage-badge is-${stage.status} tp-mono`}>{stageStatusText(stage.status, locale)}</span>
      </div>
      <div className="bh-gate-stage-meta tp-mono">
        {stage.exitCode !== null && stage.status === "failed" && <span className="bh-gate-stage-exit">{isZh ? `退出码 ${stage.exitCode}` : `exit ${stage.exitCode}`}</span>}
        {stage.durationMs !== null && stage.durationMs > 0 && <span>{formatDurationMs(stage.durationMs)}</span>}
      </div>
      {desc && <p className="bh-gate-stage-desc">{desc}</p>}
      {hasInfoDetail(stage, locale) && <p className="bh-gate-stage-detail tp-mono">{stage.detail}</p>}
    </div>
  );
});
