import { useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { useLocale } from "../../i18n/locale";
import type { RunUsageRow } from "../../types/lens";
import { actionName, isIssue, resourceCount, timeAt, type EventRecord } from "./data";
import type { Focus } from "./question";

function duration(ms: number | undefined) {
  if (ms === undefined) return "—";
  return ms < 1000
    ? ms + " ms"
    : ms < 60000
      ? (ms / 1000).toFixed(1) + " s"
      : Math.floor(ms / 60000) + "m " + Math.floor((ms / 1000) % 60) + "s";
}

function result(r: EventRecord, zh: boolean) {
  if (r.code != null) return (zh ? "退出 " : "Exit ") + r.code;
  const words: Record<string, string[]> = {
    probe: ["探测", "Probe"],
    returned: ["已返回", "Returned"],
    completed: ["已结束", "Completed"],
    observed: ["有回执", "Recorded"],
    failed: ["失败", "Failed"],
    error: ["报错", "Error"],
    timeout: ["超时", "Timeout"],
    permission: ["权限问题", "Permission"],
    request_failed: ["请求失败", "Request failed"],
    declined: ["已拒绝", "Declined"],
    cancelled: ["已取消", "Canceled"],
  };
  return words[r.result ?? ""]?.[zh ? 0 : 1] || (zh ? "无返回记录" : "No return");
}

export function CallList({
  records,
  focus,
  tools,
  turn,
  selectTurn,
  allRecords,
  initialLayer,
  resource,
}: {
  records: EventRecord[];
  allRecords: EventRecord[];
  focus: Focus;
  tools: string[];
  turn?: number;
  initialLayer?: "outer" | "inner";
  selectTurn?: (n: number) => void;
  resource?: RunUsageRow | null;
}) {
  const zh = useLocale() === "zh-CN";
  const [layer, setLayer] = useState<"inner" | "outer" | "all" | null>(null);
  const [name, filter] = useState("");
  const [page, setPage] = useState(0);
  const [open, expand] = useState<string | null>(null);
  const [order, sort] = useState<"time" | "duration">(focus === "slow" ? "duration" : "time");
  const scoped = turn == null ? records : records.filter((e) => e.turn === turn);
  const inner = scoped.filter((e) => !!e.parent).length;
  const active =
    layer ??
    initialLayer ??
    (focus === "failures" || focus === "slow" || focus === "resources" || tools.length
      ? "all"
      : inner > 0
        ? "inner"
        : "outer");
  const candidates = scoped.filter((e) => active === "all" || (active === "inner") === !!e.parent);
  const toolOptions = new Map<string, number>();
  for (const event of candidates) toolOptions.set(event.name, (toolOptions.get(event.name) ?? 0) + 1);
  const rows = candidates.filter((e) => !name || e.name === name);
  if (order === "duration") rows.sort((a, b) => (b.ms ?? -1) - (a.ms ?? -1));
  const script = resource?.evidence === "script" ? resource : undefined;
  const requests = script ? rows.reduce((n, row) => n + resourceCount(row, script), 0) : 0;
  const size = 8;
  const start = Math.min(page, Math.max(0, Math.ceil(rows.length / size) - 1)) * size;
  const show = (next: "inner" | "outer" | "all") => {
    setLayer(next);
    filter("");
    setPage(0);
    expand(null);
  };
  return (
    <section className="ask-events" aria-label={zh ? "逐次调用" : "Individual calls"}>
      <div className="ask-between">
        <h3>
          {turn != null
            ? zh
              ? `第 ${turn} 轮调用`
              : `Calls in turn ${turn}`
            : zh
              ? "调用明细"
              : "Individual calls"}
        </h3>
        <button
          className="ask-link"
          type="button"
          onClick={() => {
            sort(order === "time" ? "duration" : "time");
            setPage(0);
          }}
        >
          {order === "time" ? (zh ? "按耗时排序" : "Sort by duration") : zh ? "按时间排序" : "Sort by time"}
        </button>
      </div>
      <div className="ask-controls">
        <div role="group" aria-label={zh ? "统计层级" : "Call layer"}>
          {((active === "inner" && !inner) || (active === "outer" && scoped.length === inner)) && (
            <small>{active === "inner" ? (zh ? "封装内" : "Inner") : zh ? "外层" : "Outer"}</small>
          )}
          {!!inner && (
            <button type="button" aria-pressed={active === "inner"} onClick={() => show("inner")}>
              {zh ? "封装内" : "Inner"} {inner}
            </button>
          )}
          {scoped.length > inner && (
            <button type="button" aria-pressed={active === "outer"} onClick={() => show("outer")}>
              {zh ? "外层" : "Outer"} {scoped.length - inner}
            </button>
          )}
          {!!inner && scoped.length > inner && (
            <button type="button" aria-pressed={active === "all"} onClick={() => show("all")}>
              {zh ? "合看" : "Both"}
            </button>
          )}
        </div>
        {toolOptions.size > 1 && (
          <select
            aria-label={zh ? "筛选调用" : "Filter calls"}
            value={name}
            onChange={(e) => {
              filter(e.target.value);
              setPage(0);
              expand(null);
            }}
          >
            <option value="">{zh ? "所有工具" : "All tools"}</option>
            {[...toolOptions.entries()]
              .sort((a, b) => b[1] - a[1])
              .map(([key, n]) => (
                <option key={key} value={key}>
                  {key} · {n}
                </option>
              ))}
          </select>
        )}
      </div>
      {script && !!requests && (
        <p className="ask-caption">
          {zh
            ? `当前 ${rows.length} 条命令包含 ${requests} 次脚本请求。展开一条命令可核对记录。`
            : `${requests} script requests across ${rows.length} recorded commands. Expand a command to check its evidence.`}
        </p>
      )}
      {active === "all" && inner > 0 && scoped.length > inner && (
        <small>
          {zh
            ? "每个外层调用可能包含多个动作，两层不可相加。"
            : "One outer call can contain several actions. The two levels overlap."}
        </small>
      )}
      {!rows.length && (
        <p role="status">
          {zh ? "当前条件下没有可核实的逐次记录。" : "No individual records match this scope."}
        </p>
      )}
      {rows.slice(start, start + size).map((row) => {
        // Row numbers alone may be reused if a live log has been rewritten.
        const identity = JSON.stringify([row.turn, row.id, row.parent, row.at, row.name]);
        const expanded = open === identity;
        const owner = expanded && row.parent ? allRecords.find((e) => e.id === row.parent) : null;
        const children = expanded && !row.parent ? allRecords.filter((e) => e.parent === row.id) : [];
        return (
          <div key={identity} className="ask-event" data-issue={isIssue(row)}>
            <button type="button" onClick={() => expand(expanded ? null : identity)} aria-expanded={expanded}>
              <time>{timeAt(row.at)}</time>
              <span title={row.name}>
                {script
                  ? script.name + " ×" + resourceCount(row, script)
                  : row.proof && row.name === "write_stdin"
                    ? zh
                      ? "进程轮询"
                      : "Process poll"
                    : actionName(row.name, zh)}
                {!script && row.program && " · " + row.program}
              </span>
              <span>{duration(row.ms)}</span>
              <span>{result(row, zh)}</span>
              {expanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
            </button>
            {expanded && (
              <div className="ask-event-details">
                {row.turn && selectTurn && turn !== row.turn && (
                  <button type="button" className="ask-link" onClick={() => selectTurn(row.turn!)}>
                    {zh ? `定位到第 ${row.turn} 轮` : `Inspect turn ${row.turn}`}
                  </button>
                )}
                {row.at && <span>{timeAt(row.at, true)}</span>}
                <span>
                  {zh ? "工具名" : "Tool"} · <code>{row.name}</code>
                </span>
                {owner && (
                  <span>
                    {zh ? "外层记录" : "Parent event"} #{owner.id} · {owner.name} · {result(owner, zh)}
                  </span>
                )}
                {children.length > 0 && (
                  <span>
                    {zh ? "包含" : "Contains"} {children.map((r) => r.name).join(" · ")}
                  </span>
                )}
                {row.name === "exec" && !children.length && (
                  <span>{zh ? "没有可归属的内部回执。" : "No linked inner receipts."}</span>
                )}
                {row.proof && (
                  <span>
                    {zh ? "轮询依据" : "Poll evidence"} ·{" "}
                    {
                      {
                        full: zh ? "完整回执" : "Full receipt",
                        exit: zh ? "进程与退出码" : "Process and exit",
                        output: zh ? "进程与输出" : "Process and output",
                      }[row.proof]
                    }
                  </span>
                )}
                {row.resources?.map((r, i) => (
                  <span key={i}>
                    {r.name} ·{" "}
                    {zh
                      ? {
                          call: "调用",
                          script: "脚本请求",
                          context: "上下文",
                          read: "读取",
                          resource: "辅助文件读取",
                          linked: "清单关联",
                        }[r.evidence]
                      : r.evidence}{" "}
                    × {r.count}
                  </span>
                ))}
                {row.resourcesLimited && (
                  <span>{zh ? "仅显示部分关联。" : "Some resource links omitted."}</span>
                )}
                {row.files?.length ? <span>{row.files.join(" · ")}</span> : null}
                {typeof row.code === "number" && (
                  <span>
                    {zh
                      ? "退出码属于这次命令，无法单独判断整项任务的结果。"
                      : "This exit code applies to one command. It cannot establish the task outcome."}
                  </span>
                )}
              </div>
            )}
          </div>
        );
      })}
      {rows.length > size && (
        <div className="ask-pager">
          <button type="button" disabled={start === 0} onClick={() => setPage(start / size - 1)}>
            {zh ? "上页" : "Previous"}
          </button>
          <span>
            {start + 1}–{Math.min(start + size, rows.length)} / {rows.length}
          </span>
          <button
            type="button"
            disabled={start + size >= rows.length}
            onClick={() => setPage(start / size + 1)}
          >
            {zh ? "下页" : "Next"}
          </button>
        </div>
      )}
    </section>
  );
}
