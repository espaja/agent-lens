import { TurnTrack } from "./TurnTrack";
import { useEffect, useState, useRef } from "react";
import { ArrowRight, ChevronDown, RefreshCw, X } from "lucide-react";
import { readUrlMockState } from "../../api/client";
import { useLocale } from "../../i18n/locale";
import type { RunUsageRow } from "../../types/lens";
import { TurnSource } from "../TurnSource";
import { RunOverview } from "../RunOverview";
import { formatElapsed, RunCoverage, RunGaps } from "../RunEvidence";
import { CallList } from "./CallList";
import {
  actionName,
  concise,
  headline,
  count,
  isIssue,
  matchesResource,
  readRun,
  read,
  useAnswer,
  type AnswerTurn,
  type SessionData,
  type SessionRef,
} from "./data";
import type { Question, Resource } from "./question";

type Props = {
  session: SessionRef;
  plan: Question;
  choose: () => void;
  follow: (question: string) => void;
  adjust: (change: Partial<Question>) => void;
};

function ResourceEvidence({ rows, inspect }: { rows: RunUsageRow[]; inspect: (row: RunUsageRow) => void }) {
  const zh = useLocale() === "zh-CN";
  const kinds: Record<Resource, string> = {
    rule: zh ? "规则" : "Rules",
    skill: "Skill",
    mcp: "MCP",
    plugin: zh ? "插件" : "Plugins",
  };
  const labels = zh
    ? {
        call: "调用",
        read: "读取请求",
        linked: "清单关联",
        script: "脚本请求",
        resource: "辅助读取",
        context: "上下文",
      }
    : {
        call: "Calls",
        read: "Read requests",
        linked: "Catalog links",
        script: "Script requests",
        resource: "Helper reads",
        context: "Context",
      };
  return (
    <section className="ask-resource">
      <h3>{zh ? "关联和调用" : "Resources and calls"}</h3>
      {!rows.length ? (
        <p role="status">
          {zh
            ? "这段记录里没有可核对的关联，不能推断调用次数为零。"
            : "No matching evidence was recorded. Actual use is unknown."}
        </p>
      ) : (
        <>
          <small>
            {zh
              ? "上下文与读取单列。MCP 与所属插件可能指同一次调用。"
              : "Context and reads are separate. Plugin and MCP calls can overlap."}
          </small>
          {rows.map((row) => (
            <button
              key={row.kind + row.name + row.evidence}
              type="button"
              disabled={!row.byTurn?.length}
              onClick={() => inspect(row)}
            >
              <span>{kinds[row.kind]}</span>
              <strong>{row.name}</strong>
              <span>
                {labels[row.evidence]} × {row.count}
                {row.loopCount ? (zh ? `（含循环 ${row.loopCount}）` : ` (${row.loopCount} in loops)`) : ""}
              </span>
              {row.byTurn?.length ? <ArrowRight size={14} /> : null}
            </button>
          ))}
        </>
      )}
    </section>
  );
}

function Compare({ rows, focus }: { rows: AnswerTurn[]; focus: (n: number) => void }) {
  const zh = useLocale() === "zh-CN";
  const metrics: [string, (r: AnswerTurn) => string | number][] = [
    [zh ? "耗时" : "Elapsed", (row) => formatElapsed(row, zh)],
    [zh ? "外层调用" : "Outer calls", (r) => r.toolCallCount],
    [zh ? "封装内" : "Inner calls", (r) => count(r.nestedToolUsage) || "—"],
    [zh ? "工具报错" : "Tool errors", (r) => r.errorCount ?? "—"],
    [
      zh ? "非零退出" : "Nonzero exits",
      (r) => r.commandExits?.reduce((n, e) => n + (e.code ? e.count : 0), 0) ?? "—",
    ],
  ];
  return (
    <div className="ask-compare">
      <div>
        <span />
        {rows.map((t) => (
          <button type="button" className="ask-link" key={t.id} onClick={() => focus(t.turnIndex)}>
            {zh ? `第 ${t.turnIndex} 轮` : `Turn ${t.turnIndex}`} <ArrowRight size={14} />
          </button>
        ))}
      </div>
      <div>
        <span>{zh ? "问题" : "Question"}</span>
        {rows.map((t) => (
          <strong key={t.id}>{concise(t.fullPrompt, 88)}</strong>
        ))}
      </div>
      {metrics.map(([label, fn]) => (
        <div key={label}>
          <span>{label}</span>
          {rows.map((t) => (
            <b key={t.id}>{fn(t)}</b>
          ))}
        </div>
      ))}
      <div>
        <span>{zh ? "出现最多" : "Top action"}</span>
        {rows.map((t) => (
          <span key={t.id}>
            {(t.nestedToolUsage?.length ? t.nestedToolUsage : t.toolUsage)
              ?.slice(0, 2)
              .map((item) => item.name + " ×" + item.count)
              .join(" · ") || "—"}
          </span>
        ))}
      </div>
    </div>
  );
}

function Workspace({
  data,
  plan,
  adjust,
  follow,
}: Pick<Props, "plan" | "adjust" | "follow"> & { data: SessionData }) {
  const zh = useLocale() === "zh-CN";
  const turns = data.turns ?? [];
  const records = data.records ?? [];
  const mode = plan.focus;
  const [showDetails, toggleDetails] = useState(
    !plan.sessionUsage &&
      !plan.countOnly &&
      (plan.showTrace ||
        (plan.focus === "overview"
          ? plan.turns.length === 1
          : plan.narrative ||
            (plan.turns.length < 2 && plan.focus !== "resources" && plan.focus !== "reply"))),
  );
  const [picked, pick] = useState<number>();
  const [resource, inspect] = useState<RunUsageRow | null>(null);
  const [unscoped, clearScope] = useState(false);
  const [unverifiedOnly, missingOnly] = useState(!!plan.onlyUnverified && !data.recordsLimited);
  const details = useRef<HTMLElement>(null);
  const reveal = () => requestAnimationFrame(() => details.current?.scrollIntoView({ block: "nearest" }));

  const numbers = unscoped ? [] : [...new Set(plan.turns.map((n) => (n < 0 ? turns.at(n)?.turnIndex : n)))];
  const selected = numbers
    .map((n) => turns.find((t) => t.turnIndex === n))
    .filter((t): t is AnswerTurn => !!t);
  const missing = selected.length !== numbers.length;
  const base = numbers.length ? selected : turns;
  const baseSet = new Set(base.map((t) => t.turnIndex));
  const all = records.filter((r) => !numbers.length || baseSet.has(r.turn ?? 0));
  const hasNested = new Set(all.map((row) => row.parent).filter(Boolean));
  const wrappers = all.filter((row) => row.name === "exec" && !row.parent);
  const showWrappers = plan.wrappers && mode === "tools" && !!data.records;
  const events = all.filter((r) => {
    if (showWrappers && unverifiedOnly) return r.name === "exec" && !hasNested.has(r.id);
    if (mode === "failures" && !isIssue(r)) return false;
    if (mode === "files" && r.name !== "apply_patch") return false;
    if (["tools", "failures", "slow"].includes(mode) && plan.tools.length && !plan.tools.includes(r.name))
      return false;
    if (mode === "slow" && r.ms == null) return false;
    if (resource) return matchesResource(r, resource);
    if (mode === "resources" && data.records)
      return !!r.resources?.some((link) => !plan.resources.length || plan.resources.includes(link.kind));
    return true;
  });
  const usage = (data.runUsage ?? []).flatMap((row) => {
    if (mode === "resources" && plan.resources.length && !plan.resources.includes(row.kind)) return [];
    if (!numbers.length) return [row];
    const byTurn = row.byTurn?.filter((t) => baseSet.has(t.turn));
    return byTurn?.length
      ? [
          {
            ...row,
            byTurn,
            count: byTurn.reduce((n, e) => n + e.count, 0),
            loopCount: byTurn.reduce((n, e) => n + (e.loopCount ?? 0), 0),
          },
        ]
      : [];
  });
  const matched = new Set(events.map((e) => e.turn));
  const showTurns = base.filter((t) => {
    if (showWrappers && unverifiedOnly) return matched.has(t.turnIndex);
    if (resource) return resource.byTurn?.some((r) => r.turn === t.turnIndex);
    if (mode === "resources") return usage.some((r) => r.byTurn?.some((v) => v.turn === t.turnIndex));
    if ((mode === "failures" || mode === "slow") && plan.tools.length && data.records)
      return matched.has(t.turnIndex);
    if (mode === "failures")
      return matched.has(t.turnIndex) || t.errorCount || t.commandExits?.some((e) => e.code !== 0);
    if (mode === "files") return matched.has(t.turnIndex) || t.filesModified?.length;
    if (mode === "tools" && plan.tools.length)
      return matched.has(t.turnIndex) || t.toolUsage?.some((e) => plan.tools.includes(e.name));
    return true;
  });
  const selectedTurn =
    showTurns.find((t) => t.turnIndex === picked) ?? (showTurns.length === 1 ? showTurns[0] : undefined);
  useEffect(() => {
    // A projection with one hit does not silently narrow the next question.
    adjust({ focus: mode, turns: picked ? [picked] : unscoped ? [] : plan.turns });
  }, [adjust, picked, unscoped, mode, plan.turns]);
  const counts = new Map<number, number>();
  if (resource) {
    for (const entry of resource.byTurn ?? []) counts.set(entry.turn, entry.count);
  } else {
    for (const event of events)
      if (event.turn != null) counts.set(event.turn, (counts.get(event.turn) ?? 0) + 1);
  }
  const focus = (n?: number) => {
    pick(n);
    toggleDetails(true);
  };
  const drill = (n: number) => {
    focus(n);
    reveal();
  };
  const gaps = numbers.length
    ? {
        unverifiedWrappers: base.reduce((n, t) => n + (t.unverifiedWrappers ?? 0), 0),
        unverifiedPolls: base.reduce((n, t) => n + (t.unverifiedPolls ?? 0), 0),
        conditionalScripts: base.reduce((n, t) => n + (t.conditionalScripts ?? 0), 0),
      }
    : data;
  const outer = numbers.length ? base.reduce((s, t) => s + t.toolCallCount, 0) : count(data.toolUsage);
  const inner = numbers.length
    ? base.reduce((s, t) => s + count(t.nestedToolUsage), 0)
    : count(data.nestedToolUsage);
  const nonzero = base.reduce(
    (s, t) => s + (t.commandExits ?? []).reduce((n, r) => n + (r.code ? r.count : 0), 0),
    0,
  );
  const errors = base.reduce((s, t) => s + (t.errorCount || 0), 0);

  const last = base.at(-1);
  const reports = base.filter((t) => !!t.reported);
  const files = [
    ...new Set([...events.flatMap((r) => r.files ?? []), ...base.flatMap((t) => t.filesModified ?? [])]),
  ];
  const scope = selectedTurn ?? last;
  const stages = [...reports.slice(-3)];
  if (last && !last.reported && last.progress) stages.push(last);
  // Follow-ups use the same parser and scoped history as typed questions.
  const actions: [string, string][] = [];
  if (
    !plan.sessionUsage &&
    (mode === "overview" || (mode === "tools" && !plan.tools.length && !showWrappers))
  ) {
    const within = picked ? base.filter((t) => t.turnIndex === picked) : base;
    const issues = within.filter((t) => t.errorCount || t.commandExits?.some((e) => e.code !== 0)).length;
    const resources = new Set(
      usage
        .filter((r) => !picked || r.byTurn?.some((t) => t.turn === picked))
        .map((r) => r.kind + ":" + r.name),
    ).size;
    const edits = picked
      ? new Set([
          ...all.filter((r) => r.turn === picked).flatMap((r) => r.files ?? []),
          ...within.flatMap((t) => t.filesModified ?? []),
        ]).size
      : files.length;
    if (issues)
      actions.push(zh ? ["核对异常", "哪些调用发生了异常？"] : ["Inspect issues", "Which calls failed?"]);
    if (resources)
      actions.push(
        zh
          ? ["规则与工具", "关联了哪些规则、Skill、MCP 和插件？"]
          : ["Resources", "Which rules, skills, MCP tools and plugins were used?"],
      );
    if (edits) actions.push(zh ? ["改动文件", "改了哪些文件？"] : ["Edited files", "Which files changed?"]);
    if ((picked ? selectedTurn : gaps)?.unverifiedWrappers)
      actions.push(
        zh
          ? ["核对封装", "哪些封装缺少内部回执？"]
          : ["Audit wrappers", "Which wrappers lack inner receipts?"],
      );
  }
  if (!turns.length || missing)
    return (
      <p role="status">
        {zh ? "记录中找不到指定轮次。" : "The requested turn was not found."}
        {!!turns.length && (
          <button type="button" className="ask-link" onClick={() => clearScope(true)}>
            {zh ? "查看全部轮次" : "Show all turns"}
          </button>
        )}
      </p>
    );
  function answerTitle() {
    if (showWrappers && !data.recordsLimited) {
      const confirmed = wrappers.filter((w) => hasNested.has(w.id)).length;
      return zh
        ? `${wrappers.length} 个封装，${confirmed} 个有内部回执`
        : `${wrappers.length} wrappers · ${confirmed} with inner receipts`;
    }
    if (mode === "failures") {
      if (plan.tools.length && data.records)
        return zh
          ? `${events.length} 条匹配异常 · ${plan.tools.join(", ")}`
          : `${events.length} matching issues · ${plan.tools.join(", ")}`;
      return zh
        ? `${errors} 次工具报错，${nonzero} 次非零退出`
        : `${errors} tool errors, ${nonzero} nonzero exits`;
    }
    if (mode === "slow") {
      const longest = events.reduce(
        (best, event) => ((event.ms ?? -1) > (best?.ms ?? -1) ? event : best),
        events[0],
      );
      if (longest?.ms == null) return zh ? "没有可核对的调用耗时" : "No verified durations";
      const seconds = (longest.ms / 1000).toFixed(2);
      return zh
        ? `最长一条记录用时 ${seconds} 秒 · 第 ${longest.turn ?? "—"} 轮`
        : `Longest record · ${seconds} s · turn ${longest.turn ?? "—"}`;
    }
    if (mode === "resources") {
      const n = new Set(usage.map((i) => i.kind + ":" + i.name)).size;
      if (!n) return zh ? "未找到可核实的资源记录" : "No verified resource records";
      const title = zh ? `${n} 个相关资源有记录` : `${n} ${n === 1 ? "resource" : "resources"} with evidence`;
      if (plan.resources.length !== 1) return title;
      const calls = usage.filter((item) => item.evidence === "call").reduce((n, r) => n + r.count, 0);
      return !calls ? title : title + (zh ? ` · ${calls} 次调用` : ` · ${calls} calls`);
    }
    if (mode === "files")
      return zh ? `变更记录中可核对 ${files.length} 个文件名` : `${files.length} filenames in recorded edits`;
    if (mode === "tools" && plan.tools.length && data.records)
      return plan.tools.join(", ") + " · " + events.length;
    return zh
      ? `${base.length} 轮提问，${outer} 次${inner ? "外层" : ""}调用${inner ? "，封装内 " + inner + " 次" : ""}`
      : `${base.length} ${base.length === 1 ? "turn" : "turns"} · ${outer} ${inner ? "outer " : ""}calls${inner ? " · " + inner + " inner actions" : ""}`;
  }
  const precise =
    mode === "resources" || mode === "files" || mode === "failures" || mode === "tools" || mode === "slow";
  const compare = selected.length === 2 && !unscoped;
  const detailMode = showDetails || picked != null;
  const overview = mode === "overview" && !plan.sessionUsage && !numbers.length && !plan.countOnly;
  const recap = overview && plan.narrative && !plan.showTrace;
  const updates = recap ? stages.filter((t) => t !== last) : stages;
  const lastActions =
    recap && last && !last.reported && !last.progress
      ? [...new Set((last.toolUsage ?? []).map((row) => actionName(row.name, zh)))].slice(0, 3)
      : [];
  const see = (r: RunUsageRow) => {
    inspect(r);
    toggleDetails(true);
    pick(undefined);
    reveal();
  };

  return (
    <div className="ask-session-result">
      {recap && last && (
        <section className="ask-recap">
          <h2>
            {zh ? `第 ${last.turnIndex} 轮` : `Turn ${last.turnIndex}`} ·{" "}
            {last.reported
              ? zh
                ? "答复摘录"
                : "Reply excerpt"
              : last.progress
                ? zh
                  ? "进度摘录"
                  : "Progress excerpt"
                : zh
                  ? "运行记录"
                  : "Run record"}
          </h2>
          {last.reported || last.progress ? (
            <p>{concise(last.reported || last.progress || "", 240)}</p>
          ) : (
            <>
              {!!lastActions.length && <p>{lastActions.join(" · ")}</p>}
              <small>
                {zh
                  ? "运行记录里没有这轮的答复，请核对原文。"
                  : "No reply for this turn in the run record. Check the source."}
              </small>
            </>
          )}
          {!detailMode && <TurnSource sid={data.id} turn={last} />}
        </section>
      )}
      {overview ? (
        <RunOverview
          data={data}
          onResource={see}
          onTurn={(n, row) => {
            inspect(row);
            drill(n);
          }}
        />
      ) : (
        <RunCoverage detail={data} />
      )}
      {plan.sessionUsage && (
        <section className="ask-token-usage">
          <h2>
            {data.measuredTokens
              ? zh
                ? `会话累计 ${data.measuredTokens.total_tokens.toLocaleString()} 个 Token`
                : `${data.measuredTokens.total_tokens.toLocaleString()} tokens in this session`
              : zh
                ? "没有可核实的会话用量"
                : "Session usage is unavailable"}
          </h2>
          {data.measuredTokens && (
            <p>
              {zh ? "输入" : "Input"} {data.measuredTokens.input_tokens?.toLocaleString() ?? "—"} ·{" "}
              {zh ? "其中缓存" : "Cached input"}{" "}
              {data.measuredTokens.cached_input_tokens?.toLocaleString() ?? "—"} · {zh ? "输出" : "Output"}{" "}
              {data.measuredTokens.output_tokens?.toLocaleString() ?? "—"}
            </p>
          )}
          <small>
            {zh
              ? "采用最后一条累计读数。不能据此推算某轮或金额。"
              : "Latest cumulative reading. Per-turn usage and price cannot be inferred."}
          </small>
        </section>
      )}
      {!plan.sessionUsage &&
        !compare &&
        !plan.original &&
        (!precise || plan.narrative) &&
        updates.length > 0 && (
          <details className="run-replies" open={mode === "reply" || undefined}>
            <summary>
              {recap
                ? zh
                  ? "之前的答复"
                  : "Earlier replies"
                : zh
                  ? "阶段答复与进度"
                  : "Replies and updates"}
            </summary>
            <div className="ask-stages">
              {updates.map((t) => (
                <button type="button" key={t.id} onClick={() => drill(t.turnIndex)}>
                  <span>
                    {zh ? `第 ${t.turnIndex} 轮` : `Turn ${t.turnIndex}`} ·{" "}
                    {t.reported ? (zh ? "答复" : "Reply") : zh ? "进度" : "Update"}
                  </span>
                  <strong>{t.reported ? headline(t.reported) : headline(t.progress || t.fullPrompt)}</strong>
                </button>
              ))}
            </div>
          </details>
        )}
      {!overview && (!plan.sessionUsage || detailMode) && (
        <div className="ask-between ask-answer-head">
          <h2>{answerTitle()}</h2>
          {!!numbers.length && (
            <button
              className="ask-link"
              type="button"
              onClick={() => {
                clearScope(true);
                pick(undefined);
                inspect(null);
                toggleDetails(true);
              }}
            >
              {zh ? "全部轮次" : "All turns"}
              <X size={13} />
            </button>
          )}
        </div>
      )}
      {compare && <Compare rows={selected} focus={drill} />}
      {showWrappers && (
        <>
          <p>
            {zh
              ? `可核实 ${inner} 个内部动作。轮询单列，不重复计为启动命令。`
              : `${inner} verified inner actions. Polls are separate from command launches.`}
          </p>
          {!data.recordsLimited && !!gaps.unverifiedWrappers && (
            <button
              type="button"
              className="ask-link"
              onClick={() => {
                missingOnly(!unverifiedOnly);
                pick(undefined);
                toggleDetails(true);
              }}
            >
              {unverifiedOnly
                ? zh
                  ? "恢复全部记录"
                  : "Show all records"
                : zh
                  ? "只看缺内部回执的封装"
                  : "Inspect wrappers without receipts"}
            </button>
          )}
        </>
      )}
      {(!detailMode || showWrappers) && !plan.sessionUsage && <RunGaps record={gaps} />}
      {mode === "slow" && (
        <p className="ask-caption">
          {zh
            ? "用时按启动到结束计算，包含等待。并行操作的时间不能相加。"
            : "Durations include waiting and may overlap."}
        </p>
      )}
      {mode === "failures" && (
        <p className="ask-caption">
          {zh
            ? "非零退出可能只是查找无结果。报错与退出码分开统计。"
            : "A nonzero exit can mean a search had no matches. Tool errors and exits are separate."}
        </p>
      )}
      {mode === "files" && (
        <p className="ask-caption">
          {zh
            ? "仅列有变更记录的文件。通过脚本写入的文件可能未出现在这里。"
            : "Only recorded edits are listed. Scripted edits may be absent."}
        </p>
      )}
      {mode === "files" && !!files.length && (
        <div className="ask-file-list">
          {files.map((file) => (
            <code key={file}>{file}</code>
          ))}
        </div>
      )}
      {mode === "resources" && <ResourceEvidence rows={usage} inspect={see} />}
      {!resource && !!actions.length && (
        <div
          className="ask-controls ask-facets"
          role="group"
          aria-label={zh ? "根据当前记录继续问" : "Follow-ups for these records"}
        >
          {actions.map(([label, q]) => (
            <button type="button" key={q} onClick={() => follow(q)}>
              {label}
              <ArrowRight size={13} />
            </button>
          ))}
        </div>
      )}
      {(!detailMode || overview) && (
        <button
          type="button"
          className="ask-link ask-open-trace"
          aria-expanded={detailMode}
          onClick={() => {
            if (detailMode) {
              pick(undefined);
              inspect(null);
            }
            toggleDetails(!detailMode);
          }}
        >
          {detailMode
            ? zh
              ? "收起调用明细"
              : "Hide call details"
            : showTurns.length === 1
              ? zh
                ? "查看调用明细"
                : "Inspect calls"
              : zh
                ? "展开时间轴和调用明细"
                : "Inspect timeline and calls"}
          <ChevronDown size={15} />
        </button>
      )}
      {detailMode && (
        <>
          {resource && (
            <button
              type="button"
              className="ask-link"
              onClick={() => {
                inspect(null);
                focus(picked);
              }}
            >
              {resource.name} ·{" "}
              {picked ? (zh ? "查看整轮" : "Show entire turn") : zh ? "取消筛选" : "Clear filter"}
              <X size={14} />
            </button>
          )}
          {!showTurns.length ? (
            <p role="status">{zh ? "没有对应轮次的可核实记录。" : "No matching turn-level records."}</p>
          ) : (
            <div className="ask-trace">
              <TurnTrack
                rows={showTurns}
                active={selectedTurn}
                select={focus}
                counts={
                  resource ||
                  (showWrappers && unverifiedOnly) ||
                  mode === "failures" ||
                  mode === "files" ||
                  mode === "resources" ||
                  (["tools", "slow"].includes(mode) && !!plan.tools.length)
                    ? counts
                    : undefined
                }
              />
              <section ref={details} className="ask-inspect">
                {selectedTurn && (
                  <div className="ask-turn-data">
                    <div className="ask-between">
                      <h3>
                        {zh ? `第 ${selectedTurn.turnIndex} 轮` : `Turn ${selectedTurn.turnIndex}`} ·{" "}
                        {formatElapsed(selectedTurn, zh)}
                      </h3>
                      <small>{selectedTurn.timestamp}</small>
                    </div>
                    {resource ? (
                      <p>
                        {resource.name} ·{" "}
                        {zh
                          ? `匹配 ${counts.get(selectedTurn.turnIndex) ?? 0} 次`
                          : `${counts.get(selectedTurn.turnIndex) ?? 0} matches`}
                      </p>
                    ) : (
                      <p className="ask-caption">
                        {zh ? `${selectedTurn.toolCallCount} 次调用` : `${selectedTurn.toolCallCount} calls`}
                        {!!selectedTurn.nestedToolUsage?.length &&
                          (zh
                            ? ` · 封装内 ${count(selectedTurn.nestedToolUsage)} 次`
                            : ` · ${count(selectedTurn.nestedToolUsage)} inner actions`)}
                      </p>
                    )}
                    <TurnSource
                      key={selectedTurn.id}
                      sid={data.id}
                      turn={selectedTurn}
                      expanded={plan.original}
                    />
                    {!resource && !!selectedTurn.errorCount && (
                      <small>{selectedTurn.errorSummaries?.slice(0, 2).join(" · ")}</small>
                    )}
                    {!resource && <RunGaps record={selectedTurn} />}
                  </div>
                )}
                {data.recordsLimited && (
                  <p className="ask-caption">
                    {zh
                      ? "明细达到读取上限，总数包含未展开的调用。"
                      : "The event list is capped. Totals include additional calls."}
                  </p>
                )}
                {records.length > 0 ? (
                  <CallList
                    key={JSON.stringify([
                      mode,
                      resource?.kind,
                      resource?.name,
                      resource?.evidence,
                      selectedTurn?.turnIndex,
                      unscoped,
                      unverifiedOnly,
                    ])}
                    turn={selectedTurn?.turnIndex}
                    records={events}
                    allRecords={records}
                    resource={resource}
                    initialLayer={unverifiedOnly ? undefined : plan.layer}
                    focus={resource ? "resources" : mode}
                    tools={plan.tools}
                    selectTurn={drill}
                  />
                ) : (
                  <div>
                    <p>{zh ? "这个来源仅提供汇总。" : "Only aggregate records are available."}</p>
                    {(selectedTurn?.toolUsage ?? data.toolUsage)?.map((row) => (
                      <p key={row.name}>
                        {row.name} × {row.count}
                      </p>
                    ))}
                    {!selectedTurn && scope && <TurnSource sid={data.id} turn={scope} />}
                  </div>
                )}
              </section>
            </div>
          )}
        </>
      )}
      {!overview && !selectedTurn && detailMode && !showWrappers && <RunGaps record={gaps} />}
      {detailMode && (
        <details className="ask-method">
          <summary>{zh ? "数字是怎么算的？" : "How are calls counted?"}</summary>
          <p>
            {zh
              ? "按用户每次提问分段，外层与封装内动作分别统计。命令归在启动它的轮次，等待进程返回的轮询单独记录。"
              : "One segment per user input. Outer calls and inner actions overlap. Commands stay with their starting turn. Polls are counted separately."}
          </p>
          {data.pollEvidence && (
            <p>
              {zh ? "轮询依据" : "Poll evidence"} · {zh ? "完整回执" : "Full receipts"}{" "}
              {data.pollEvidence.full ?? 0} · {zh ? "进程和退出码" : "Process and exit"}{" "}
              {data.pollEvidence.exit ?? 0} · {zh ? "进程和输出" : "Process and output"}{" "}
              {data.pollEvidence.output ?? 0}
            </p>
          )}
        </details>
      )}
    </div>
  );
}

export function SessionAnswer({ session, plan, choose, adjust, follow }: Props) {
  const zh = useLocale() === "zh-CN";
  const state = useAnswer(session.id, async (signal) => {
    let id = session.id;
    if (!id.includes(":") && !session.sourceApp && !readUrlMockState()) {
      // Resolve bare identifiers only against exact, unique discovery matches.
      const recent = await read<{ sessions: SessionRef[] }>("activity", signal);
      const matches = recent.sessions.filter((s) => s.id === id || s.id.endsWith(":" + id));
      if (matches.length > 1) throw Error();
      if (matches.length === 1) id = matches[0].id;
    }
    return readRun(id, signal);
  });
  const data = state.value;
  return (
    <section className="ask-session" data-slot="session-answer">
      <div className="ask-between ask-scope">
        <span>
          {(data?.sourceApp || session.sourceApp || session.id.split(":")[0]).replace(/^codex$/i, "Codex")} ·{" "}
          {concise((session.title || data?.title || session.id).replace(/^\[[^\]]{1,25}\]\s*/, ""), 60)}
        </span>
        <div>
          <button className="ask-link" type="button" onClick={choose}>
            {zh ? "换会话" : "Change session"}
          </button>
          <button
            className="ask-link"
            type="button"
            onClick={state.retry}
            aria-label={zh ? "刷新会话" : "Refresh session"}
          >
            <RefreshCw size={14} />
          </button>
        </div>
      </div>
      {data ? (
        <Workspace
          key={JSON.stringify([plan, data.id])}
          data={data}
          plan={plan}
          adjust={adjust}
          follow={follow}
        />
      ) : state.error ? (
        <p role="alert">
          {zh
            ? "没有读到这次会话。请核对 ID，或重新选择会话。"
            : "Could not read this session. Check its ID or choose another one."}
          <button type="button" className="ask-link" onClick={state.retry}>
            {zh ? "重试" : "Retry"}
          </button>
        </p>
      ) : (
        <p role="status">{zh ? "正在核对原始提问与调用回执…" : "Matching questions to recorded calls…"}</p>
      )}
    </section>
  );
}
