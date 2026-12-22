import { memo, useEffect, useMemo, useRef, useState } from "react";
import { ArrowDownToLine, Check, Copy, Search, Terminal } from "lucide-react";
import { t, useLocale } from "../../i18n/locale";
import type { BountyHeartbeat, BountyStatus, LogAttemptEntry } from "../../types/bounty";
import { cleanMarkdownLinks, formatAttempt } from "../../utils/formatters";
import { useClipboardCopy } from "../manage/useClipboardCopy";

export interface LogViewerPanelProps {
  rawStdout: string; rawStderr: string; stackTrace: string; logAttempts?: LogAttemptEntry[] | null;
  status?: BountyStatus; heartbeat?: BountyHeartbeat | null; maxStrikes?: number;
  selectedAttemptId?: string | null; onSelectAttemptId?: (attemptId: string) => void;
}
type StreamFilter = "all" | "runner_stdout" | "runner_stderr" | "gate" | "errors";
interface RenderedLogLine { index: number; stream: "runner_stdout" | "runner_stderr" | "gate_stdout" | "gate_stderr"; badge: string; text: string; isError: boolean; }

const ERROR_LINE_RE = /\b(error|traceback|exception|fail|failed|fatal|panic|assertionerror|timeout|timed out)\b/i;
const splitLines = (text: string) => { const n = (text || "").replace(/\r\n/g, "\n"); if (!n.trim()) return []; const p = n.split("\n"); if (p[p.length - 1] === "") p.pop(); return p; };
const inferKind = (a: LogAttemptEntry) => {
  const s = `${a.attemptId} ${a.label} ${a.stage}`.toLowerCase();
  return s.includes("verify") ? "manual_verify" : s.includes("rebase") ? "merge_rebase_gate" : "strike";
};
const isLegacyZeroTimeout = (a?: LogAttemptEntry) =>
  Boolean(a && !a.passed && !a.isLive && (a.timedOut || (a.stage || "").toLowerCase().includes("timeout")) && (!a.runnerDurationMs || a.runnerDurationMs <= 0) && (a.runnerExitCode === null || a.runnerExitCode === 0));

export const LogViewerPanel = memo(function LogViewerPanel({ rawStdout, rawStderr, stackTrace, logAttempts, status, heartbeat, maxStrikes, selectedAttemptId, onSelectAttemptId }: LogViewerPanelProps) {
  const locale = useLocale(), isZh = locale === "zh-CN";
  const { copiedKey, handleCopyText } = useClipboardCopy();
  const [filter, setFilter] = useState<StreamFilter>("all");
  const [query, setQuery] = useState("");
  const [autoFollow, setAutoFollow] = useState(true);
  const [internalAttemptId, setInternalAttemptId] = useState("");
  const viewportRef = useRef<HTMLDivElement>(null);

  const normalizedAttempts = useMemo<LogAttemptEntry[]>(() => Array.isArray(logAttempts) && logAttempts.length > 0 ? logAttempts : [{
    attemptId: "latest", strike: 0, label: status === "RUNNING" ? formatAttempt({ strike: 0, maxStrikes }, locale) : t("bounty.logs.latest", undefined, locale),
    stage: status === "RUNNING" ? "running" : "gate", passed: status === "READY_TO_MERGE" || status === "MERGED", isLive: status === "RUNNING",
    exitCode: null, runnerExitCode: null, runnerDurationMs: 0, gateDurationMs: 0, runnerStdout: rawStdout || "", runnerStderr: rawStderr || "", gateStdout: "", gateStderr: "", createdAt: "",
  }], [logAttempts, rawStdout, rawStderr, status, maxStrikes, locale]);

  const attemptLabels = useMemo(() => {
    const map = new Map<string, string>(); let vc = 0, rc = 0;
    for (const a of normalizedAttempts) {
      const kind = a.kind ?? inferKind(a);
      if (kind === "manual_verify") vc += 1;
      if (kind === "merge_rebase_gate") rc += 1;
      const base = formatAttempt({ strike: a.strike, kind, maxStrikes, verifyIndex: kind === "manual_verify" ? (a.verifyIndex ?? vc) : undefined, rebaseIndex: kind === "merge_rebase_gate" ? rc : undefined, label: a.label }, locale);
      const sfx = a.isLive ? ` · ${t("bounty.logs.streaming", undefined, locale)}` : isLegacyZeroTimeout(a) ? ` · ${t("bounty.timeout.unknownDuration", undefined, locale)}` : "";
      map.set(a.attemptId, `${base}${sfx}`);
    }
    return map;
  }, [normalizedAttempts, maxStrikes, locale]);

  const latestId = normalizedAttempts[normalizedAttempts.length - 1]?.attemptId || "latest";
  const activeAttemptId = (selectedAttemptId && normalizedAttempts.some((a) => a.attemptId === selectedAttemptId)) ? selectedAttemptId
    : (internalAttemptId && normalizedAttempts.some((a) => a.attemptId === internalAttemptId)) ? internalAttemptId : latestId;
  const activeAttempt = normalizedAttempts.find((a) => a.attemptId === activeAttemptId) || normalizedAttempts[normalizedAttempts.length - 1];
  const isLatest = activeAttempt?.attemptId === latestId;

  const allLines = useMemo<RenderedLogLine[]>(() => {
    if (!activeAttempt) return [];
    const lines: RenderedLogLine[] = []; let counter = 1;
    const push = (text: string, stream: RenderedLogLine["stream"], badge: string, err: boolean) => {
      for (const raw of splitLines(text)) { const cleaned = cleanMarkdownLinks(raw); lines.push({ index: counter++, stream, badge, text: cleaned, isError: err || ERROR_LINE_RE.test(cleaned) }); }
    };
    if (activeAttempt.runnerStdout.trim() || activeAttempt.runnerStderr.trim() || activeAttempt.gateStdout.trim() || activeAttempt.gateStderr.trim()) {
      push(activeAttempt.runnerStdout, "runner_stdout", "OUT", false); push(activeAttempt.runnerStderr, "runner_stderr", "ERR", true);
      push(activeAttempt.gateStdout, "gate_stdout", "GATE", false); push(activeAttempt.gateStderr, "gate_stderr", "GERR", true);
    } else if (isLatest) { push(rawStdout, "runner_stdout", "OUT", false); push(rawStderr, "runner_stderr", "ERR", true); }
    return lines;
  }, [activeAttempt, isLatest, rawStdout, rawStderr]);

  const filteredLines = useMemo(() => {
    const q = query.trim().toLowerCase();
    return allLines.filter((l) => {
      if (filter === "runner_stdout" && l.stream !== "runner_stdout") return false;
      if (filter === "runner_stderr" && l.stream !== "runner_stderr") return false;
      if (filter === "gate" && l.stream !== "gate_stdout" && l.stream !== "gate_stderr") return false;
      if (filter === "errors" && !l.isError) return false;
      return !q || l.text.toLowerCase().includes(q);
    });
  }, [allLines, filter, query]);

  const isStreaming = Boolean(status === "RUNNING" || activeAttempt?.isLive || heartbeat?.active);
  useEffect(() => { if (autoFollow && isStreaming && viewportRef.current) viewportRef.current.scrollTop = viewportRef.current.scrollHeight; }, [autoFollow, isStreaming, filteredLines.length]);
  const trimmedStack = (stackTrace || "").trim();
  const visibleCopyText = useMemo(() => filteredLines.map((l) => l.text).join("\n"), [filteredLines]);

  return (
    <div className="bh-log-viewer">
      <div className="bh-log-toolbar">
        <div className="bh-log-toolbar-row">
          {normalizedAttempts.length > 1 ? (
            <select className="bh-select bh-log-attempt-select tp-mono" aria-label={isZh ? "选择日志尝试" : "Select log attempt"} value={activeAttemptId} onChange={(e) => { setInternalAttemptId(e.target.value); onSelectAttemptId?.(e.target.value); }}>
              {normalizedAttempts.map((a) => <option key={a.attemptId} value={a.attemptId}>{attemptLabels.get(a.attemptId) || a.label}</option>)}
            </select>
          ) : (
            <span className="bh-log-attempt-pill tp-mono">{(activeAttempt && attemptLabels.get(activeAttempt.attemptId)) || t("bounty.logs.latest")}</span>
          )}
          <div className="bh-log-toolbar-right">
            {isStreaming && <span className="bh-streaming-badge tp-mono"><span className="bh-live-dot" aria-hidden="true" /><span>{t("bounty.logs.streaming")}</span></span>}
            {isStreaming && (
              <button type="button" className={`tp-keycap bh-compact-btn${autoFollow ? " bh-keycap-primary" : ""}`} aria-pressed={autoFollow} onClick={() => setAutoFollow((p) => !p)} title={t("bounty.logs.autoFollow")}>
                <ArrowDownToLine size={12} className="icon-shrink" aria-hidden="true" /><span>{t("bounty.logs.autoFollow")}</span>
              </button>
            )}
            <button type="button" className="tp-keycap bh-compact-btn" disabled={filteredLines.length === 0} onClick={() => handleCopyText("logs", visibleCopyText)}>
              {copiedKey === "logs" ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <Copy size={12} className="icon-shrink" aria-hidden="true" />}
              <span>{t(copiedKey === "logs" ? "common.action.copied" : "common.action.copy")}</span>
            </button>
          </div>
        </div>
        <div className="bh-log-toolbar-row">
          <div className="tp-well bh-log-filter-group" role="group" aria-label={isZh ? "日志流筛选" : "Log stream filter"}>
            {([["all", "bounty.logs.filterAll"], ["runner_stdout", "bounty.logs.filterStdout"], ["runner_stderr", "bounty.logs.filterStderr"], ["gate", "bounty.logs.filterGate"], ["errors", "bounty.logs.filterErrors"]] as const).map(([k, lk]) => (
              <button key={k} type="button" aria-pressed={filter === k} className={`bh-log-filter-btn${filter === k ? " is-active" : ""}`} onClick={() => setFilter(k)}>{t(lk)}</button>
            ))}
          </div>
          <div className="bh-log-search-wrap">
            <Search size={13} className="bh-log-search-icon" aria-hidden="true" />
            <input type="search" className="bh-input bh-log-search-input" aria-label={t("bounty.logs.searchPlaceholder")} value={query} onChange={(e) => setQuery(e.target.value)} placeholder={t("bounty.logs.searchPlaceholder")} />
            {query.trim().length > 0 && <span className="bh-log-match-count tp-mono">{filteredLines.length}</span>}
          </div>
        </div>
      </div>

      {filteredLines.length === 0 ? (
        <div className="bh-drawer-empty">
          <Terminal size={20} className="bh-empty-icon" aria-hidden="true" />
          <span className="bh-empty-title">{t(allLines.length === 0 ? (isStreaming ? "bounty.logs.waitingTitle" : "bounty.logs.emptyTitle") : "bounty.logs.noMatchTitle")}</span>
          <p className="bh-empty-copy">{t(allLines.length === 0 ? (isStreaming ? "bounty.logs.waitingCopy" : "bounty.logs.emptyCopy") : "bounty.logs.noMatchCopy")}</p>
        </div>
      ) : (
        <div ref={viewportRef} className="bh-log-viewport tp-mono">
          {filteredLines.map((line) => (
            <div key={`${line.stream}-${line.index}`} className={`bh-log-line${line.isError ? " is-error" : ""}`}>
              <span className="bh-log-ln" aria-hidden="true">{line.index}</span>
              <span className={`bh-log-stream-tag is-${line.stream}`} aria-hidden="true">{line.badge}</span>
              <span className="bh-log-text">{line.text || " "}</span>
            </div>
          ))}
        </div>
      )}

      {trimmedStack.length > 0 && (
        <details className="bh-raw-disclosure">
          <summary className="bh-raw-disclosure-summary"><span>{t("bounty.logs.stackTrace")}</span></summary>
          <div className="bh-raw-disclosure-body">
            <div className="bh-raw-disclosure-bar">
              <span className="tp-mono bh-raw-disclosure-hint">{t("bounty.logs.stackHint")}</span>
              <button type="button" className="tp-keycap bh-compact-btn" onClick={() => handleCopyText("stack", trimmedStack)}>
                {copiedKey === "stack" ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <Copy size={12} className="icon-shrink" aria-hidden="true" />}
                <span>{t(copiedKey === "stack" ? "common.action.copied" : "common.action.copy")}</span>
              </button>
            </div>
            <pre className="tp-code-pre">{trimmedStack}</pre>
          </div>
        </details>
      )}
    </div>
  );
});
