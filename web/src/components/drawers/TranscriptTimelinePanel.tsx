import { memo, useMemo } from "react";
import { Activity, CheckCircle2, Clock, FileText, Terminal, XCircle } from "lucide-react";
import { t, useLocale, type Locale } from "../../i18n/locale";
import type { BountyHeartbeat, BountyLinkageResponse, BountyStatus, GateReport, StrikeTranscriptEntry, TranscriptStepEntry } from "../../types/bounty";
import { cleanMarkdownLinks, formatAttempt } from "../../utils/formatters";
import { formatDurationMs, formatDurationSec } from "./GateReportPanel";

export interface TranscriptTimelinePanelProps {
  transcriptEntries?: StrikeTranscriptEntry[] | null; legacyTranscript: string; lastGateReport?: GateReport | null;
  heartbeat?: BountyHeartbeat | null; status?: BountyStatus; linkage?: BountyLinkageResponse | null;
  onJumpToLogs?: (attemptId: string) => void; onJumpToOverview?: () => void; onJumpToDiffFile?: (filePath: string, line?: number) => void;
}

const GATE_MARKER_RE = /^\[(?:strike\b|attempt\b|manual_verify\]|merge_rebase_gate\])/i;
const normKey = (s?: string | null) => (s || "").replace(/\s+/g, " ").trim().toLowerCase();
const isTimeoutEntry = (e: StrikeTranscriptEntry) => Boolean(e.timedOut || e.status === "timed_out" || e.timeoutKind || (e.gateStage || "").toLowerCase().includes("timeout"));
const parseTimeoutMs = (s?: string | null) => { const m = s?.match(/after\s+(\d+(?:\.\d+)?)\s*s\b/i); const v = m ? Number.parseFloat(m[1]) : 0; return Number.isFinite(v) && v > 0 ? Math.round(v * 1000) : 0; };

function resolveDurationMs(e: StrikeTranscriptEntry): number {
  if (typeof e.runnerDurationMs === "number" && Number.isFinite(e.runnerDurationMs) && e.runnerDurationMs > 0) return e.runnerDurationMs;
  if (e.startedAt && e.completedAt) { const s = Date.parse(e.startedAt), end = Date.parse(e.completedAt); if (Number.isFinite(s) && Number.isFinite(end) && end > s) return Math.round(end - s); }
  if (isTimeoutEntry(e)) {
    const r = parseTimeoutMs(e.verdictReason); if (r > 0) return r;
    for (const st of e.steps || []) { const v = parseTimeoutMs(st.summary) || parseTimeoutMs(st.detail); if (v > 0) return v; }
  }
  return 0;
}

const isLegacyZeroTimeout = (e: StrikeTranscriptEntry, durMs: number) =>
  isTimeoutEntry(e) && (!durMs || durMs <= 0) && (e.runnerExitCode === null || e.runnerExitCode === 0);

function cleanSteps(e: StrikeTranscriptEntry, hasPromptHeader: boolean): TranscriptStepEntry[] {
  const raw = Array.isArray(e.steps) ? e.steps : [];
  if (raw.length === 0) return [];
  const timeoutRun = isTimeoutEntry(e), vKey = normKey(e.verdictReason), seen = new Set<string>(), out: TranscriptStepEntry[] = [];
  let hasToStep = false;
  for (const step of raw) {
    const sum = (step.summary || "").trim(); if (!sum) continue;
    let kind = step.kind, actor = (step.actor || "runner").trim() || "runner";
    if (kind === "prompt" && (e.kind !== "strike" || GATE_MARKER_RE.test(sum))) { kind = "gate"; actor = "gate"; }
    if (kind === "prompt" && hasPromptHeader) continue;
    const sKey = normKey(sum);
    if (timeoutRun) {
      if (kind === "timeout" || /timed out|idle timeout|runner_timeout|runner_idle_timeout/.test(sKey) || (vKey.length > 0 && (sKey === vKey || sKey.includes(vKey)))) {
        if (hasToStep) continue;
        hasToStep = true; kind = "timeout";
      } else if (kind === "gate" && (e.gateStage === "runner_timeout" || e.gateStage === "runner_idle_timeout")) continue;
    }
    if (seen.has(sKey)) continue;
    seen.add(sKey);
    const det = (step.detail || "").trim(), dKey = normKey(det);
    const drop = !det || /^Strategy:\s*[a-z_]+$/i.test(det) || dKey === sKey || (vKey.length > 0 && dKey === vKey) || (kind === "timeout" && dKey.includes("timed out"));
    out.push({ ...step, actor, kind, summary: sum, detail: drop ? "" : det });
  }
  return out;
}

const STRATEGY_KEYS: Record<string, string> = { fresh: "bounty.transcript.strategyFresh", continue_session: "bounty.transcript.strategyContinue", fresh_reset: "bounty.transcript.strategyReset", interactive_verify: "bounty.transcript.strategyVerify" };
const strategyLabel = (s: string, locale: Locale) => STRATEGY_KEYS[s] ? t(STRATEGY_KEYS[s], undefined, locale) : (s || (locale === "zh-CN" ? "会话" : "Session"));

function exitLabel(e: StrikeTranscriptEntry, durMs: number, locale: Locale): string {
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  if (e.status === "running") return tx("bounty.transcript.statusRunning");
  if (e.status === "passed") return tx("bounty.transcript.statusPassed");
  if (isLegacyZeroTimeout(e, durMs)) return tx("bounty.timeout.unknownDuration");
  if (e.timeoutKind === "idle") return tx("bounty.transcript.statusIdleTimeout");
  if (e.timeoutKind === "ceiling") return tx("bounty.transcript.statusCeilingTimeout");
  if (e.status === "timed_out" || e.timedOut) return durMs > 0 ? tx("bounty.timeout.afterDuration", { dur: formatDurationMs(durMs) }) : tx("bounty.transcript.statusTimedOut");
  if (e.status === "aborted") return tx("bounty.transcript.statusAborted");
  if (e.runnerExitCode !== null && e.runnerExitCode !== 0) return tx("bounty.transcript.runnerExit", { code: e.runnerExitCode });
  if (e.gateExitCode !== null && e.gateExitCode !== 0) return tx("bounty.transcript.gateExit", { code: e.gateExitCode });
  return tx("bounty.transcript.statusFailed");
}

function parseLegacyTranscript(legacy: string, rep: GateReport | null | undefined, status: BountyStatus | undefined): StrikeTranscriptEntry[] {
  const cleaned = (legacy || "").replace(/\r\n/g, "\n").trim();
  if (!cleaned) return [];
  const blocks = cleaned.split(/\n(?=\[(?:strike|attempt|manual_verify|merge_rebase_gate)[^\]]*\])/i).map((b) => b.trim()).filter(Boolean);
  return blocks.map((block, idx) => {
    const first = block.split("\n")[0] || "", isV = /\[manual_verify\]/i.test(first), isRb = /\[merge_rebase_gate\]/i.test(first);
    const am = /\[attempt\s+(\d+)(?:\/(\d+))?\]/i.exec(first), sm = /\[strike\s+(\d+)(?:\/(\d+))?\]/i.exec(first);
    const strike = am ? Math.max(0, Number.parseInt(am[1], 10) - 1) : sm ? Number.parseInt(sm[1], 10) : idx;
    const maxStrikes = am?.[2] ? Number.parseInt(am[2], 10) : sm?.[2] ? Number.parseInt(sm[2], 10) : 0;
    const isLast = idx === blocks.length - 1;
    const passed = isLast ? Boolean(rep?.passed ?? (status === "READY_TO_MERGE" || status === "MERGED")) : false;
    return {
      attemptId: isV ? `verify-${idx + 1}` : `strike-${strike}`, strike, maxStrikes,
      kind: isV ? "manual_verify" : isRb ? "merge_rebase_gate" : "strike",
      status: isLast && status === "RUNNING" ? "running" : passed ? "passed" : "failed",
      retryable: !isV, timeoutKind: null, resumeStrategy: isV ? "interactive_verify" : strike === 0 ? "fresh" : "continue_session",
      promptSummary: "", runnerExitCode: null, runnerDurationMs: 0,
      gateStage: isLast && rep ? rep.stage : "gate", gatePassed: passed,
      gateExitCode: isLast && rep ? rep.exitCode : null, gateDurationMs: isLast && rep ? rep.durationMs : 0,
      verdictReason: isLast && rep ? rep.reason : "", startedAt: isLast && rep ? rep.createdAt : "", completedAt: isLast && rep ? rep.createdAt : null,
      steps: block.split("\n").map((l) => l.trim()).filter(Boolean).slice(0, 18).map((line) => ({ timestamp: null, actor: isV || isRb ? "gate" : "runner", kind: isV || isRb ? "gate" : "output", summary: line, detail: "" })),
    };
  });
}

function stepKindLabel(kind: TranscriptStepEntry["kind"], locale: Locale): string {
  const zh = locale === "zh-CN";
  if (kind === "prompt") return t("bounty.transcript.promptSummary", undefined, locale);
  if (kind === "gate") return t("bounty.transcript.gateLabelStep", undefined, locale);
  return kind === "tool" ? (zh ? "工具" : "Tool") : kind === "milestone" ? (zh ? "里程碑" : "Milestone") : kind === "timeout" ? (zh ? "超时" : "Timeout") : (zh ? "输出" : "Output");
}

export const TranscriptTimelinePanel = memo(function TranscriptTimelinePanel({ transcriptEntries, legacyTranscript, lastGateReport, heartbeat, status, linkage, onJumpToLogs, onJumpToOverview, onJumpToDiffFile }: TranscriptTimelinePanelProps) {
  const locale = useLocale(), isZh = locale === "zh-CN";
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const entries = useMemo(() => Array.isArray(transcriptEntries) && transcriptEntries.length > 0 ? transcriptEntries : parseLegacyTranscript(legacyTranscript, lastGateReport, status), [transcriptEntries, legacyTranscript, lastGateReport, status]);
  const titles = useMemo(() => {
    let vc = 0, rc = 0;
    return entries.map((e) => {
      if (e.kind === "manual_verify") vc += 1;
      if (e.kind === "merge_rebase_gate") rc += 1;
      return formatAttempt({ strike: e.strike, kind: e.kind, maxStrikes: e.maxStrikes > 0 ? e.maxStrikes : undefined, verifyIndex: e.kind === "manual_verify" ? (e.verifyIndex ?? vc) : undefined, rebaseIndex: e.kind === "merge_rebase_gate" ? (e.rebaseIndex ?? rc) : undefined }, locale);
    });
  }, [entries, locale]);

  if (entries.length === 0) {
    return (
      <div className="bh-drawer-empty">
        <Clock size={20} className="bh-empty-icon" aria-hidden="true" />
        <span className="bh-empty-title">{tx("bounty.transcript.emptyTitle")}</span>
        <p className="bh-empty-copy">{tx(status === "RUNNING" ? "bounty.transcript.emptyRunning" : "bounty.transcript.emptyDefault")}</p>
      </div>
    );
  }

  return (
    <div className="bh-timeline" role="list" aria-label={tx("bounty.drawer.tabTranscript")}>
      {entries.map((entry, idx) => {
        const tone = entry.status === "passed" ? "is-passed" : entry.status === "running" ? "is-running" : "is-failed";
        const durMs = resolveDurationMs(entry), legacyZero = isLegacyZeroTimeout(entry, durMs);
        const rawPrompt = entry.kind === "strike" ? (entry.promptSummary || "").trim() : "";
        const promptSummary = rawPrompt && !GATE_MARKER_RE.test(rawPrompt) ? rawPrompt : "";
        const steps = cleanSteps(entry, promptSummary.length > 0);
        const verdictText = (entry.verdictReason || "").trim(), vNorm = normKey(verdictText);
        const showVerdict = verdictText.length > 0 && !(isTimeoutEntry(entry) && vNorm.length > 0 && steps.some((s) => s.kind === "timeout" && (normKey(s.summary) === vNorm || normKey(s.summary).includes(vNorm))));

        return (
          <article key={`${entry.attemptId}-${idx}`} role="listitem" className={`bh-strike-card ${tone}`}>
            <div className="bh-strike-rail" aria-hidden="true">
              <span className={`bh-strike-node ${tone}`} />
              {idx < entries.length - 1 && <span className="bh-strike-line" />}
            </div>
            <div className="bh-strike-content">
              <div className="bh-strike-head">
                <div className="bh-strike-head-left">
                  <h3 className="bh-strike-title">{titles[idx]}</h3>
                  <span className="bh-strike-strategy tp-mono">{strategyLabel(entry.resumeStrategy, locale)}</span>
                </div>
                <span className={`bh-strike-status-pill ${tone} tp-mono`}>
                  {tone === "is-passed" ? <CheckCircle2 size={12} className="icon-shrink" aria-hidden="true" /> : tone === "is-running" ? <Activity size={12} className="icon-shrink" aria-hidden="true" /> : <XCircle size={12} className="icon-shrink" aria-hidden="true" />}
                  <span>{exitLabel(entry, durMs, locale)}</span>
                </span>
              </div>
              {promptSummary && (
                <details className="bh-strike-prompt">
                  <summary className="bh-strike-prompt-summary">{tx("bounty.transcript.promptSummary")}</summary>
                  <p className="bh-strike-prompt-copy">{cleanMarkdownLinks(promptSummary)}</p>
                </details>
              )}
              {steps.length > 0 && (
                <ul className="bh-strike-steps">
                  {steps.map((step, sIdx) => (
                    <li key={sIdx} className={`bh-strike-step is-${step.kind}`}>
                      <div className="bh-strike-step-head">
                        <span className="bh-strike-step-actor tp-mono">{step.actor || "runner"}</span>
                        <span className="bh-strike-step-kind tp-mono">{stepKindLabel(step.kind, locale)}</span>
                        <span className="bh-strike-step-summary">{cleanMarkdownLinks(step.summary)}</span>
                      </div>
                      {step.detail?.trim() && <p className="bh-strike-step-detail tp-mono">{cleanMarkdownLinks(step.detail)}</p>}
                    </li>
                  ))}
                </ul>
              )}
              {showVerdict && (
                <p className="bh-strike-verdict">
                  <span className="tp-mono bh-strike-verdict-stage">{entry.gateStage || (isZh ? "判定" : "verdict")}:</span>{" "}
                  {cleanMarkdownLinks(verdictText)}
                  {!entry.retryable && entry.status !== "passed" && entry.status !== "running" && <span className="bh-strike-noretry tp-mono"> · {tx("bounty.transcript.fastFail")}</span>}
                </p>
              )}
              <div className="bh-strike-foot">
                <div className="bh-strike-metrics tp-mono">
                  {legacyZero ? <span>{tx("bounty.timeout.unknownDuration")}</span> : durMs > 0 && <span>{tx("bounty.transcript.runnerLabel", { dur: formatDurationMs(durMs) })}</span>}
                  {entry.gateDurationMs > 0 && <span>{tx("bounty.transcript.gateLabel", { dur: formatDurationMs(entry.gateDurationMs) })}</span>}
                  {entry.status === "running" && heartbeat?.active && <span>{isZh ? `已运行 ${formatDurationSec(heartbeat.elapsedSeconds)} · 空闲 ${formatDurationSec(heartbeat.idleSeconds)}` : `Elapsed ${formatDurationSec(heartbeat.elapsedSeconds)} · Idle ${formatDurationSec(heartbeat.idleSeconds)}`}</span>}
                </div>
                <div className="bh-strike-actions">
                  {onJumpToDiffFile && (linkage?.byAttempt?.[entry.attemptId]?.filesTouched || []).slice(0, 3).map((fp) => (
                    <button key={fp} type="button" className="tp-keycap bh-linkage-pill tp-mono" onClick={() => onJumpToDiffFile(fp)}>{fp}</button>
                  ))}
                  {onJumpToLogs && <button type="button" className="tp-keycap bh-compact-btn" onClick={() => onJumpToLogs(entry.attemptId)}><Terminal size={12} className="icon-shrink" aria-hidden="true" /><span>{tx("bounty.transcript.logsBtn")}</span></button>}
                  {onJumpToOverview && <button type="button" className="tp-keycap bh-compact-btn" onClick={onJumpToOverview}><FileText size={12} className="icon-shrink" aria-hidden="true" /><span>{tx("bounty.transcript.overviewBtn")}</span></button>}
                </div>
              </div>
            </div>
          </article>
        );
      })}
    </div>
  );
});
