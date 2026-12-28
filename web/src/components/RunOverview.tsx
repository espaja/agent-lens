import { useId, useState } from "react";
import { ChevronDown, Clock3 } from "lucide-react";
import { useLocale } from "../i18n/locale";
import type { RunUsageRow, SessionDetailResponse, ToolUsageItem } from "../types/lens";
import { RunCoverage, RunGaps, hasGaps, runDuration } from "./RunEvidence";

type Run = Pick<
  SessionDetailResponse,
  | "durationSec"
  | "runWindow"
  | "turns"
  | "toolUsage"
  | "nestedToolUsage"
  | "runUsage"
  | "evidencePartial"
  | "evidenceLimitMiB"
  | "unverifiedWrappers"
  | "unverifiedPolls"
  | "conditionalScripts"
> & {
  sourceApp?: string;
};
type Kind = RunUsageRow["kind"];
type Layer = "inner" | "outer";
type Props = {
  data: Run;
  onTurn?: (turn: number, row: RunUsageRow) => void;
  onTool?: (tool: string, inner: boolean) => void;
  onResource?: (row: RunUsageRow) => void;
};
const kinds: Kind[] = ["skill", "rule", "mcp", "plugin"];
const evidence: RunUsageRow["evidence"][] = ["call", "script", "read", "context", "linked", "resource"];

function stamp(ms: number) {
  const date = new Date(ms);
  return `${date.getMonth() + 1}/${date.getDate()} ${date.toTimeString().slice(0, 5)}`;
}
function sum(items: ToolUsageItem[] | undefined) {
  return items?.reduce((n, r) => n + r.count, 0) ?? 0;
}
function names(items: RunUsageRow[]) {
  return [...new Set(items.map((r) => r.name))];
}

export function RunOverview({ data, onTurn, onTool, onResource }: Props) {
  const locale = useLocale(),
    zh = locale === "zh-CN";
  const fmt = (n: number) => n.toLocaleString(locale);
  const [open, setOpen] = useState<Layer | Kind | null>(null);
  const toggle = (key: Layer | Kind) => setOpen((current) => (current === key ? null : key));
  const base = useId();
  const turns = data.turns ?? [];
  const outer = data.toolUsage?.length ? sum(data.toolUsage) : turns.reduce((n, t) => n + t.toolCallCount, 0);
  const inner = sum(data.nestedToolUsage);
  const window = data.runWindow;
  const active = data.sourceApp === "antigravity";
  const observed = data.sourceApp === "claude" || data.sourceApp === "pi";
  const pending = data.evidencePartial || turns.some((t) => t.durationPartial);
  const seconds = data.durationSec ?? turns.reduce((n, t) => n + (t.durationSec || 0), 0);
  const span = window ? (window.endMs - window.startMs) / 1000 : 0;
  const categories: Record<Kind, string> = zh
    ? { rule: "规则", skill: "Skill", mcp: "MCP", plugin: "插件" }
    : { rule: "Rules", skill: "Skills", mcp: "MCP", plugin: "Plugins" };
  const labels = zh
    ? {
        call: "调用",
        script: "脚本请求",
        read: "读取",
        context: "上下文",
        linked: "清单关联",
        resource: "辅助文件",
      }
    : {
        call: "calls",
        script: "script requests",
        read: "reads",
        context: "in context",
        linked: "links",
        resource: "helper reads",
      };
  const activity = (ev: RunUsageRow["evidence"], n: number) =>
    zh
      ? labels[ev] + " " + fmt(n) + " 次"
      : fmt(n) + " " + (n === 1 ? labels[ev].replace(/s$/, "") : labels[ev]);
  const tools = open === "inner" ? data.nestedToolUsage : open === "outer" ? data.toolUsage : undefined;
  const gap = hasGaps(data);
  const linkedSkills = data.runUsage?.some((r) => r.kind === "skill")
    ? []
    : [...new Set(turns.flatMap((t) => (t.triggeredSkills ?? []).map((s) => s.name)))];
  const hasResources = !!data.runUsage?.length || !!linkedSkills.length;
  const unrecorded = kinds
    .filter(
      (kind) =>
        !(kind === "skill" && linkedSkills.length) && !data.runUsage?.some((row) => row.kind === kind),
    )
    .map((kind) => categories[kind]);
  const meter = (kind: Layer, label: string, n: number, rows?: ToolUsageItem[]) => {
    const value = (
      <>
        <span>
          {label}
          {!!rows?.length && <ChevronDown size={13} />}
        </span>
        <b>{n ? fmt(n) : "—"}</b>
      </>
    );
    return rows?.length ? (
      <button
        type="button"
        aria-expanded={open === kind}
        data-layer={kind}
        aria-controls={open === kind ? base + "-tools" : undefined}
        onClick={() => toggle(kind)}
      >
        {value}
      </button>
    ) : (
      <div>{value}</div>
    );
  };
  const evidenceList = (items: RunUsageRow[]) => (
    <div className="run-info-list">
      {items.map((row) => {
        const byTurn = row.byTurn ?? [];
        const info = (
          <>
            {row.name} · {activity(row.evidence, row.count)}
          </>
        );
        return (
          <div key={row.name + ":" + row.evidence}>
            <div>
              {onResource && byTurn.length ? (
                <button
                  type="button"
                  onClick={() => {
                    setOpen(null);
                    onResource(row);
                  }}
                >
                  {info}
                </button>
              ) : (
                <span>{info}</span>
              )}
              {row.loopCount ? (
                <small>
                  {zh
                    ? `含 ${row.loopCount} 次已核实的循环请求`
                    : `Includes ${row.loopCount} verified loop requests`}
                </small>
              ) : null}
            </div>
            {!!byTurn.length && (
              <div className="run-where">
                {byTurn.map(({ turn, count }) =>
                  onTurn ? (
                    <button
                      key={turn}
                      type="button"
                      aria-label={
                        zh
                          ? `查看第 ${turn} 轮，${activity(row.evidence, count)}`
                          : `Inspect turn ${turn}, ${activity(row.evidence, count)}`
                      }
                      onClick={() => {
                        setOpen(null);
                        onTurn(turn, row);
                      }}
                    >
                      {zh ? `第 ${turn} 轮 · ${fmt(count)} 次` : `Turn ${turn} · ${fmt(count)}`}
                    </button>
                  ) : (
                    <span key={turn}>
                      #{turn} ×{fmt(count)}
                    </span>
                  ),
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
  return (
    <section className="run-overview" data-slot="run-overview" aria-label={zh ? "运行概况" : "Run overview"}>
      <RunCoverage detail={data} />
      <div className="run-metrics">
        <div>
          <span>
            {active
              ? zh
                ? "活跃用时"
                : "Active time"
              : observed
                ? zh
                  ? "记录用时"
                  : "Recorded time"
                : zh
                  ? "累计用时"
                  : "Time in turns"}
          </span>
          <b data-stat="duration">
            {seconds >= 1 && pending ? "≥ " : ""}
            {runDuration(seconds, zh)}
          </b>
        </div>
        <div>
          <span>{zh ? "轮次" : "Turns"}</span>
          <b data-stat="turns">{turns.length ? fmt(turns.length) : "—"}</b>
        </div>
        {meter(
          "outer",
          inner ? (zh ? "外层调用" : "Outer calls") : zh ? "工具调用" : "Tool calls",
          outer,
          data.toolUsage,
        )}
        {!!(inner || data.unverifiedWrappers) &&
          meter("inner", zh ? "封装内动作" : "Inner actions", inner, data.nestedToolUsage)}
      </div>
      {tools && (
        <div id={base + "-tools"} className="run-tool-counts">
          {tools.map((item) => {
            const cell = (
              <>
                <span>{item.name}</span>
                <b>{fmt(item.count)}</b>
              </>
            );
            return onTool &&
              turns.some((t) =>
                (open === "inner" ? t.nestedToolUsage : t.toolUsage)?.some((e) => e.name === item.name),
              ) ? (
              <button
                type="button"
                key={item.name}
                onClick={() => {
                  setOpen(null);
                  onTool(item.name, open === "inner");
                }}
              >
                {cell}
              </button>
            ) : (
              <div key={item.name}>{cell}</div>
            );
          })}
        </div>
      )}
      <div className="run-timing">
        {window && span > 0 ? (
          <span>
            <Clock3 size={13} />
            {stamp(window.startMs)} – {stamp(window.endMs)} · {zh ? "跨度 " : "Span "}
            {runDuration(span, zh)}
          </span>
        ) : (
          <span>{zh ? "未记录完整的起止时间" : "Start or end time unavailable"}</span>
        )}
        <details>
          <summary>
            {gap || pending
              ? zh
                ? "部分记录待核实"
                : "Partial records"
              : zh
                ? "统计说明"
                : "About the counts"}
          </summary>
          <p>
            {active
              ? zh
                ? "活跃用时根据运行事件计算，扣除长时间的人为等待。"
                : "Active time excludes extended waits for input."
              : observed
                ? zh
                  ? "从每轮提问计到该轮最后一条回复或工具结果，缺少回复时无法确定用时。"
                  : "Time runs from each input to its last observed reply or tool result. Untimed turns are excluded."
                : zh
                  ? "累计用时为每轮有记录的用时之和。未结束的轮次只计到最近记录。"
                  : "Time in turns sums recorded turn durations. Open turns only count up to the latest record."}
            {zh
              ? "跨度包含轮次之间的等待。— 表示未见可核实的数据。"
              : " Span includes time between turns. A dash means evidence is unavailable."}
          </p>
          {!!inner && (
            <p>
              {zh
                ? "一个外层调用可包含多个动作，两层的次数不能相加。"
                : "One outer call can contain several inner actions. Keep these counts separate."}
            </p>
          )}
          <RunGaps record={data} />
        </details>
      </div>
      <div className="run-resources">
        {!!linkedSkills.length && (
          <div data-kind="skill" className="run-no-links">
            <strong>
              {categories.skill} {linkedSkills.length}
            </strong>{" "}
            · {linkedSkills.join(" · ")}
            <small>{zh ? "（仅记录关联，调用次数未知）" : " (Linked only, call count unknown)"}</small>
          </div>
        )}
        {kinds.map((kind) => {
          const rows = data.runUsage?.filter((r) => r.kind === kind) ?? [];
          if (!rows.length) return null;
          const distinct = names(rows);
          const totals = evidence
            .map((ev) => ({ ev, n: rows.filter((r) => r.evidence === ev).reduce((n, r) => n + r.count, 0) }))
            .filter((r) => r.n > 0);
          const expanded = open === kind;
          return (
            <div key={kind} data-kind={kind}>
              <button
                type="button"
                className="run-resource"
                aria-expanded={expanded}
                aria-controls={expanded ? base + "-" + kind : undefined}
                onClick={() => toggle(kind)}
              >
                <strong>
                  {categories[kind]}{" "}
                  <span>
                    {distinct.length}
                    {zh ? " 个" : ""}
                  </span>
                </strong>
                <span className="run-names" title={distinct.join(" · ")}>
                  {distinct.join(" · ")}
                </span>
                <span className="run-amount">
                  {totals
                    .filter(({ ev }) => ev !== "resource" || totals.length === 1)
                    .map(({ ev, n }) => (
                      <span key={ev}>{activity(ev, n)}</span>
                    ))}
                </span>
                <ChevronDown size={14} />
              </button>
              {expanded && (
                <div id={base + "-" + kind}>
                  {kind === "skill" && rows.some((r) => r.evidence === "script" || r.evidence === "read") && (
                    <small className="run-evidence-note">
                      {zh
                        ? "脚本请求按命令中可核实的次数计。读取技能说明单列，不能据此判断执行成功。"
                        : "Script requests count verified invocations. Reading skill instructions is separate. Neither proves success."}
                    </small>
                  )}
                  {evidenceList(rows)}
                </div>
              )}
            </div>
          );
        })}
        {!hasResources ? (
          <div className="run-no-links">
            {zh ? "没有可核实的资源关联记录。" : "No resource associations were recorded."}
          </div>
        ) : null}
      </div>
      {hasResources && !!unrecorded.length && (
        <small className="run-caveat">
          {zh ? "暂无关联记录 · " : "No recorded associations · "}
          {unrecorded.join(" · ")}
        </small>
      )}
      {data.runUsage?.some((r) => r.kind === "mcp" && r.evidence === "call") &&
        data.runUsage.some((r) => r.kind === "plugin" && r.evidence === "call") && (
          <small className="run-caveat">
            {zh
              ? "同一次调用可能同时列在 MCP 和所属插件下。"
              : "MCP and plugin entries can refer to the same call."}
          </small>
        )}
    </section>
  );
}
