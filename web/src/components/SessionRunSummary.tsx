import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ChevronDown } from "lucide-react";
import { useLocale } from "../i18n/locale";
import type { RunUsageRow, SessionTurn } from "../types/lens";
import { formatMonthDayTime23 } from "../utils/timeLabels";
import { concise, count, readRun, useAnswer, type SessionData } from "./ask/data";
import { formatElapsed, hasGaps, runTotals, RunGaps } from "./RunEvidence";
import type { RunTarget } from "./sessionReviewData";
import { TurnEvidence, type TurnFilter } from "./TurnEvidence";
import { TurnSource } from "./TurnSource";

type Locate = (turn: SessionTurn, signal: AbortSignal) => Promise<boolean>;
type Option = { key: string; label: string; filter: TurnFilter };

export function resourceKey(row: RunUsageRow) {
  return JSON.stringify([row.kind, row.name, row.evidence]);
}

export function recordedEdits(run: SessionData) {
  // Codex records scrubbed basenames, sometimes just the first few names.
  // The length of this list is not a count of distinct files on disk.
  const references = new Map<string, Set<number>>();
  const turns = new Set(run.turns?.map((t) => t.turnIndex));
  function remember(name: string, turn: number | null) {
    const refs = references.get(name) ?? new Set<number>();
    if (turn && turns.has(turn)) refs.add(turn);
    references.set(name, refs);
  }
  let partial = !!run.recordsLimited;
  for (const event of run.editRecords ?? run.records ?? []) {
    if (event.result !== "completed" || !event.fileCount) continue;
    if (event.fileCount > (event.files?.length ?? 0)) partial = true;
    for (const file of event.files ?? []) remember(file, event.turn);
  }
  for (const turn of run.turns ?? []) {
    for (const file of turn.filesModified ?? []) remember(file, turn.turnIndex);
  }
  return { references, partial };
}

function EditedNames({
  files,
  locate,
}: {
  files: ReturnType<typeof recordedEdits>;
  locate: (turn: number) => void;
}) {
  const zh = useLocale() === "zh-CN";
  const [query, search] = useState("");
  const needle = query.trim().toLowerCase();
  const matches = [...files.references.keys()].filter((name) => name.toLowerCase().includes(needle));
  return (
    <section className="review-file-index">
      <div className="review-line">
        {files.references.size > 10 && (
          <input
            type="search"
            placeholder={zh ? "查找文件名" : "Find a file name"}
            aria-label={zh ? "查找文件名" : "Find a file name"}
            value={query}
            onChange={(event) => search(event.target.value)}
          />
        )}
        <small>
          {zh ? "同名文件合并显示。" : "Matching names are grouped. "}
          {files.partial && (zh ? "部分记录未列全。" : "Some names are missing.")}
        </small>
      </div>
      {!matches.length && <p role="status">{zh ? "没有匹配的文件名" : "No matching file names"}</p>}
      <ul>
        {matches.map((name) => (
          <li key={name}>
            <code dir="auto">{name}</code>
            {[...files.references.get(name)!]
              .sort((a, b) => a - b)
              .map((n) => (
                <button
                  type="button"
                  key={n}
                  onClick={() => locate(n)}
                  aria-label={name + (zh ? " · 第 " + n + " 轮" : " · Turn " + n)}
                >
                  #{n}
                </button>
              ))}
          </li>
        ))}
      </ul>
    </section>
  );
}

function filterOptions(data: SessionData, zh: boolean) {
  const options: Option[] = [];
  const kinds = zh
    ? { skill: "技能", rule: "规则", mcp: "MCP", plugin: "插件" }
    : { skill: "Skill", rule: "Rule", mcp: "MCP", plugin: "Plugin" };
  const evidence = zh
    ? {
        call: "调用",
        read: "读取请求",
        script: "脚本请求",
        linked: "关联",
        context: "载入",
        resource: "辅助文件",
      }
    : {
        call: "call",
        read: "read request",
        script: "script request",
        linked: "linked",
        context: "in context",
        resource: "helper file",
      };
  for (const row of data.runUsage ?? []) {
    options.push({
      key: resourceKey(row),
      label: kinds[row.kind] + " · " + row.name + " · " + evidence[row.evidence] + " ×" + row.count,
      filter: { resource: row },
    });
  }
  for (const inner of [false, true]) {
    const prefix = inner ? (zh ? "封装内" : "Inner") : zh ? "工具" : "Tool";
    for (const tool of (inner ? data.nestedToolUsage : data.toolUsage) ?? []) {
      options.push({
        key: JSON.stringify([tool.name, inner]),
        label: prefix + " · " + tool.name + " ×" + tool.count,
        filter: { tool: tool.name, inner },
      });
    }
  }
  return options;
}

function matches(turn: SessionTurn, filter?: TurnFilter) {
  if (!filter) return turn.toolCallCount;
  if ("resource" in filter) return filter.resource.byTurn?.find((r) => r.turn === turn.turnIndex)?.count ?? 0;
  const counts = filter.inner ? turn.nestedToolUsage : turn.toolUsage;
  return counts?.find((item) => item.name === filter.tool)?.count ?? 0;
}

function LocateTurn({ turn, onLocate }: { turn: SessionTurn; onLocate: Locate }) {
  const zh = useLocale() === "zh-CN";
  const [state, setState] = useState<"loading" | "missing" | "failed" | null>(null);
  const locator = useRef<AbortController | null>(null);
  useEffect(() => () => locator.current?.abort(), []);
  async function locate() {
    locator.current?.abort();
    const request = new AbortController();
    locator.current = request;
    setState("loading");
    try {
      const found = await onLocate(turn, request.signal);
      if (!request.signal.aborted) setState(found ? null : "missing");
    } catch {
      if (!request.signal.aborted) setState("failed");
    }
  }
  return (
    <div>
      <button type="button" className="mt-btn" disabled={state === "loading"} onClick={() => void locate()}>
        {state === "loading" ? (zh ? "核对中…" : "Checking…") : zh ? "定位原文" : "Find original turn"}
      </button>
      {state === "missing" && (
        <small role="status">
          {zh ? "找不到一致的原文，请核对归档。" : "No matching original turn. Check archive coverage."}
        </small>
      )}
      {state === "failed" && (
        <small role="status">{zh ? "读取失败，请重试。" : "Could not read this turn. Retry."}</small>
      )}
    </div>
  );
}

// Both ordinary reviews and direct transcript links inspect the same evidence, in one full-width table.
export function RunRows({
  data,
  total,
  target,
  onLocate,
  onReload,
}: {
  data: SessionData;
  total: number;
  target?: RunTarget;
  onLocate?: Locate;
  onReload: () => void;
}) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [selected, select] = useState(target?.run ?? 0);
  const [key, filter] = useState(target?.resource ?? "");
  const root = useRef<HTMLElement>(null);
  const options = filterOptions(data, zh);
  const files = useMemo(() => recordedEdits(data), [data]);
  const selection = options.find((o) => o.key === key)?.filter;
  const turns = data.turns ?? [];
  const summary = runTotals(data, zh);
  const issues = turns.filter((t) => t.errorCount);
  const exits = turns.filter((t) => t.commandExits?.some((exit) => exit.code !== 0 && exit.count > 0));
  const missing = turns.filter((t) => hasGaps(t) || t.durationPartial);
  const visible =
    key === "files"
      ? []
      : key === "error"
        ? issues
        : key === "exit"
          ? exits
          : key === "gaps"
            ? missing
            : selection
              ? turns.filter((t) => matches(t, selection))
              : turns;
  const peak = visible.reduce((n, row) => Math.max(n, row.durationSec ?? 0), 1);
  const nested = count(data.nestedToolUsage);
  const limit = data.evidenceLimitMiB;
  const fmt = (n: number) => n.toLocaleString(locale);
  const jump = useRef(!!target);
  useLayoutEffect(() => {
    if (!jump.current || !root.current) return;
    jump.current = false;
    const row =
      root.current.querySelector<HTMLElement>('[aria-expanded="true"][data-turn-number]') ?? root.current;
    row.focus({ preventScroll: true });
    row.scrollIntoView({ block: "start" });
  }, [key, selected]);
  return (
    <section
      className="review-log"
      ref={root}
      tabIndex={-1}
      aria-label={zh ? "逐轮运行记录" : "Run evidence by turn"}
    >
      <div className="review-log-meta">
        <span>
          {summary.label} <b>{summary.time}</b>
        </span>
        <span>
          {nested || data.unverifiedWrappers
            ? zh
              ? "外层调用"
              : "Outer calls"
            : zh
              ? "工具调用"
              : "Tool calls"}{" "}
          <b>{turns.length || summary.calls ? fmt(summary.calls) : "—"}</b>
        </span>
        {!!nested && (
          <span>
            {zh ? "封装内动作" : "Inner actions"} <b>{fmt(nested)}</b>
          </span>
        )}
        {!!(files.references.size || options.length || issues.length || exits.length || missing.length) && (
          <select
            aria-label={zh ? "筛选运行记录" : "Filter runs"}
            value={key}
            onChange={(e) => {
              filter(e.target.value);
              select(0);
              const el = root.current;
              const clip = el?.closest(".mt-detail-scroll");
              if (el && clip && el.getBoundingClientRect().top < clip.getBoundingClientRect().top)
                el.scrollIntoView({ block: "start" });
            }}
          >
            <option value="">
              {zh ? "全部运行记录" : "All run turns"} · {turns.length}
            </option>
            {!!files.references.size && (
              <option value="files">
                {zh ? "变更文件名" : "Edited file names"} · {files.references.size}
              </option>
            )}
            {!!issues.length && (
              <option value="error">
                {zh ? "工具报错" : "Tool errors"} · {issues.length}
              </option>
            )}
            {!!exits.length && (
              <option value="exit">
                {zh ? "非零退出" : "Nonzero exit"} · {exits.length}
              </option>
            )}
            {!!missing.length && (
              <option value="gaps">
                {zh ? "待核实" : "Needs verification"} · {missing.length}
              </option>
            )}
            {options.map((option) => (
              <option key={option.key} value={option.key}>
                {option.label}
              </option>
            ))}
          </select>
        )}
      </div>
      {(data.evidencePartial || turns.length !== total) && (
        <p role="status" className="review-log-limit">
          {turns.length !== total &&
            (zh
              ? "原文有 " + total + " 轮。以下统计来自 " + turns.length + " 轮运行记录。"
              : "Transcript · " +
                total +
                " turns. The log covers " +
                turns.length +
                (turns.length === 1 ? " run turn." : " run turns."))}
          {limit
            ? zh
              ? "仅包含日志前 " + limit + " MiB。"
              : " Only the first " + limit + " MiB was read."
            : data.evidencePartial &&
              (zh
                ? "部分事件无法核对，以下仅统计已记录的调用。"
                : " Some events could not be verified. Only recorded calls are counted.")}
        </p>
      )}
      {key === "files" && (
        <EditedNames
          files={files}
          locate={(turn) => {
            jump.current = true;
            filter("");
            select(turn);
          }}
        />
      )}
      {visible.length ? (
        <div className="review-log-row review-log-columns" aria-hidden="true">
          <span>{zh ? "轮次" : "Turn"}</span>
          <span>{zh ? "开始时间" : "Start"}</span>
          <span>{zh ? "请求" : "Request"}</span>
          <span>{zh ? "用时" : "Elapsed"}</span>
          <span>{selection ? (zh ? "匹配" : "Matches") : zh ? "调用" : "Calls"}</span>
          <span>{zh ? "执行记录" : "Evidence"}</span>
        </div>
      ) : (
        key !== "files" && (
          <p role="status">
            {zh ? "没有可核对的逐轮运行记录。" : "No turn-level run records are available."}
          </p>
        )
      )}
      {visible.map((turn) => {
        const open = turn.turnIndex === selected;
        const at = Date.parse(turn.inputStamp ?? "");
        const exits = turn.commandExits?.reduce((n, e) => n + (e.code ? e.count : 0), 0);
        const issue = turn.errorCount
          ? (zh ? "报错 " : "Errors ") + turn.errorCount
          : exits
            ? (zh ? "非零退出 " : "Nonzero ") + exits
            : "";
        const note = issue || (hasGaps(turn) || turn.durationPartial ? (zh ? "记录不全" : "Partial") : "—");
        return (
          <div key={turn.id} className="review-log-entry">
            <button
              className="review-log-row"
              type="button"
              data-turn-number={turn.turnIndex}
              aria-expanded={open}
              onClick={() => select(open ? 0 : turn.turnIndex)}
            >
              <span>#{turn.turnIndex}</span>
              <time>{at ? formatMonthDayTime23(new Date(at), zh) : turn.timestamp || "—"}</time>
              <span className="review-log-prompt" dir="auto">
                {concise(turn.fullPrompt || turn.userPrompt || "", open ? 640 : 110) || "—"}
              </span>
              <span className="review-log-duration">
                {formatElapsed(turn, zh)}
                {!!turn.durationSec && (
                  <meter min={0} max={peak} value={turn.durationSec} aria-hidden="true" />
                )}
              </span>
              <span className="review-log-calls">
                {fmt(matches(turn, selection))}
                <small>{selection ? (zh ? " 次匹配" : " matches") : zh ? " 次调用" : " calls"}</small>
              </span>
              <span data-issue={!!issue || undefined}>{note}</span>
              <ChevronDown size={15} />
            </button>
            {open && (
              <div className="review-log-expanded">
                <TurnEvidence data={data} turn={turn} selection={selection} onReload={onReload} />
                {turn.errorSummaries?.map((error, i) => (
                  <p key={i}>{error}</p>
                ))}
                {onLocate ? (
                  <LocateTurn turn={turn} onLocate={onLocate} />
                ) : (
                  <TurnSource sid={data.id} turn={turn} />
                )}
              </div>
            )}
          </div>
        );
      })}
      <RunGaps record={data} />
    </section>
  );
}

export function SessionRunSummary({
  id,
  updated,
  conversationTurns,
  onLocate,
}: {
  id: string;
  updated: number;
  conversationTurns: number;
  onLocate: Locate;
}) {
  const zh = useLocale() === "zh-CN";
  const query = useAnswer(JSON.stringify([id, updated]), (signal) => readRun(id, signal, "review"));
  if (query.error)
    return (
      <p role="alert">
        {zh ? "此会话的运行记录不可用" : "Run data unavailable for this session"}
        <button type="button" className="mt-btn" onClick={query.retry}>
          {zh ? "重试" : "Retry"}
        </button>
      </p>
    );
  if (!query.value) return <p role="status">{zh ? "读取运行记录…" : "Loading run data…"}</p>;
  return <RunRows data={query.value} total={conversationTurns} onLocate={onLocate} onReload={query.retry} />;
}
