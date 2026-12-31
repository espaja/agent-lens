import { useLayoutEffect, useRef, useState } from "react";
import { useLocale } from "../i18n/locale";
import type { RunUsageRow, SessionTurn } from "../types/lens";
import { RunGaps, PollEvidence } from "./RunEvidence";
import { CallList } from "./ask/CallList";
import { matchesResource, readRun, useAnswer, type SessionData } from "./ask/data";

export type TurnFilter = { resource: RunUsageRow } | { tool: string; inner: boolean };

type EvidenceSource = Pick<SessionData, "id" | "sourceApp" | "runUsage" | "records" | "recordsLimited" | "recordRevisions">;
function TurnCalls({
  data, turn, filter, onReload,
}: {
  data: EvidenceSource;
  turn: SessionTurn;
  filter?: TurnFilter;
  onReload?: () => void;
}) {
  const sid = data.id;
  const zh = useLocale() === "zh-CN";
  const panel = useRef<HTMLDivElement>(null);
  const positioned = useRef(false);
  const deferred = !!data.recordRevisions;
  const revision = data.recordRevisions?.[turn.turnIndex];
  // Small runs arrive whole. For large runs, read just this turn's receipts
  // and reject changed evidence even when the input text is identical.
  const query = useAnswer(
    data.records ? null : JSON.stringify([sid, turn.turnIndex, turn.inputStamp, turn.fullPrompt, deferred, revision]),
    async (signal) => {
      const run = await readRun(sid, signal, deferred ? turn.turnIndex : undefined);
      const check = run.turns.find((t) => t.turnIndex === turn.turnIndex);
      if (!check || check.inputStamp !== turn.inputStamp || check.fullPrompt !== turn.fullPrompt)
        throw Error();
      if (deferred && (run.recordRevisions?.[turn.turnIndex] ?? null) !== (revision ?? null)) throw Error();
      return run;
    },
    JSON.stringify([turn.toolCallCount, turn.nestedToolUsage, turn.commandExits, turn.errorCount]),
  );
  const snapshot = data.records ? data : query.value;
  useLayoutEffect(() => {
    // A jump near the end can hit the old scroll limit while calls are being read.
    // Only finish that jump if the user still has its turn button focused.
    if (!panel.current || positioned.current) return;
    positioned.current = true;
    const row = panel.current.closest(".sw-turn-row");
    if (
      row &&
      row.querySelector(".sw-run-row:focus") &&
      row.getBoundingClientRect().top > window.innerHeight / 3
    ) {
      row.scrollIntoView({ block: "start" });
    }
  }, [snapshot]);
  if (query.error)
    return (
      <p role="alert">
        {zh ? "本轮与当前日志无法核对。" : "Could not match this turn to the current log."}
        <button type="button" className="mt-btn" onClick={deferred && onReload ? onReload : query.retry}>
          {zh ? "重试" : "Retry"}
        </button>
      </p>
    );
  if (!snapshot) return <p role="status">{zh ? "读取调用记录…" : "Reading recorded calls…"}</p>;
  const all = snapshot.records;
  if (!all) return <p>{zh ? "此来源仅提供汇总。" : "Only aggregate evidence is available."}</p>;
  const rows = all.filter(
    (r) =>
      r.turn === turn.turnIndex &&
      (!filter ||
        ("resource" in filter
          ? matchesResource(r, filter.resource)
          : r.name === filter.tool && !!r.parent === filter.inner)),
  );
  return (
    <div ref={panel} className="run-call-panel">
      {snapshot.recordsLimited && (
        <p>
          {zh
            ? "逐次明细达到读取上限，汇总可能包含更多调用。"
            : "Some individual records are outside the event limit."}
        </p>
      )}
      <CallList
        key={filter ? JSON.stringify(filter) : "all"}
        turn={turn.turnIndex}
        resource={filter && "resource" in filter ? filter.resource : undefined}
        focus={filter && "resource" in filter ? "resources" : "tools"}
        tools={filter && "tool" in filter ? [filter.tool] : []}
        records={rows}
        allRecords={all}
      />
    </div>
  );
}

export function TurnEvidence({
  data,
  turn,
  selection,
  onReload,
}: {
  data: EvidenceSource;
  turn: SessionTurn;
  selection?: TurnFilter;
  onReload?: () => void;
}) {
  const zh = useLocale() === "zh-CN";
  const canInspect = data.sourceApp === "codex" && !!turn.inputStamp;
  const [filter, choose] = useState(canInspect ? selection : undefined);
  const [expanded, expand] = useState(canInspect && !!selection);
  const labels = zh
    ? {
        call: "调用",
        script: "脚本请求",
        read: "读取",
        resource: "辅助文件读取",
        linked: "清单关联",
        context: "上下文",
      }
    : {
        call: "calls",
        script: "script requests",
        read: "reads",
        resource: "helper reads",
        linked: "catalog links",
        context: "context",
      };
  const categories = zh
    ? { skill: "Skill", rule: "规则", mcp: "MCP", plugin: "插件" }
    : { skill: "Skill", rule: "Rule", mcp: "MCP", plugin: "Plugin" };
  const resources = (data.runUsage ?? []).flatMap((r) => {
    const n = r.byTurn?.find((t) => t.turn === turn.turnIndex)?.count;
    return n ? [{ r, n }] : [];
  });
  const selectedResource = filter && "resource" in filter ? filter.resource : null;
  const selectedCount =
    selectedResource &&
    resources.find(
      ({ r }) =>
        r.kind === selectedResource.kind &&
        r.name === selectedResource.name &&
        r.evidence === selectedResource.evidence,
    )?.n;
  const associated = (turn.triggeredSkills ?? []).filter(
    (skill) => !resources.some(({ r }) => r.kind === "skill" && r.name === skill.name),
  );
  const inspect = (f: TurnFilter) => {
    choose(f);
    expand(true);
  };
  const link = (name: string, f: TurnFilter) =>
    canInspect ? (
      <button type="button" key={name} onClick={() => inspect(f)}>
        {name}
      </button>
    ) : (
      <span key={name}>{name}</span>
    );
  const bucket = (inner: boolean) => {
    const tools = inner ? turn.nestedToolUsage : turn.toolUsage;
    if (!tools?.length) return null;
    return (
      <div>
        <span>
          {inner
            ? zh
              ? "封装内"
              : "Inner"
            : turn.nestedToolUsage?.length
              ? zh
                ? "外层"
                : "Outer"
              : zh
                ? "工具"
                : "Tools"}
        </span>
        <div>{tools.map((t) => link(t.name + " ×" + t.count, { tool: t.name, inner }))}</div>
      </div>
    );
  };
  const exits = turn.commandExits ?? [];
  const outcomes = exits.filter((e) => e.code !== 0).reduce((n, r) => n + r.count, 0);
  return (
    <div className="turn-evidence">
      <div className="turn-facts">
        {!filter && !!resources.length && (
          <div>
            <span>{zh ? "关联" : "Resources"}</span>
            <div>
              {resources.map(({ r, n }) =>
                link(categories[r.kind] + " · " + r.name + " " + labels[r.evidence] + " ×" + n, {
                  resource: r,
                }),
              )}
            </div>
          </div>
        )}
        {!filter && !!associated.length && (
          <div>
            <span>{zh ? "关联 Skill" : "Linked skills"}</span>
            <div>
              {associated.map((skill) => (
                <span key={skill.id}>{skill.name}</span>
              ))}
            </div>
          </div>
        )}
        {!filter && bucket(false)}
        {!filter && bucket(true)}
        {!filter && !!exits.length && (
          <div>
            <span>{zh ? "命令退出" : "Exits"}</span>
            <div>
              {exits.map((e) => (
                <span key={e.code}>
                  {zh ? `退出码 ${e.code} · ${e.count} 次` : `Code ${e.code} · ${e.count}`}
                </span>
              ))}
              {!!outcomes && (
                <small>
                  {zh ? "非零退出不一定表示任务失败。" : "Nonzero exits do not always mean failure."}
                </small>
              )}
            </div>
          </div>
        )}
      </div>
      {!filter && <RunGaps record={turn} />}
      {!canInspect && selection && (
        <small>
          {zh ? "此轮仅有汇总，未提供逐次调用记录。" : "Only totals are available for this turn."}
        </small>
      )}
      {!filter && turn.pollEvidence && (
        <details className="turn-method">
          <summary>{zh ? "核对轮询依据" : "Poll evidence"}</summary>
          <PollEvidence receipts={turn} />
        </details>
      )}
      {canInspect && (
        <>
          <div className="turn-drill">
            {filter && (
              <>
                <strong>
                  {"resource" in filter
                    ? categories[filter.resource.kind] +
                      " · " +
                      filter.resource.name +
                      " · " +
                      labels[filter.resource.evidence] +
                      " ×" +
                      (selectedCount ?? "—")
                    : filter.tool}
                </strong>
                <button type="button" onClick={() => choose(undefined)}>
                  {zh ? "查看整轮" : "Show entire turn"}
                </button>
              </>
            )}
            <button
              type="button"
              aria-expanded={expanded}
              data-action="toggle-call-list"
              onClick={() => expand(!expanded)}
            >
              {expanded ? (zh ? "收起调用明细" : "Hide calls") : zh ? "查看调用明细" : "Inspect calls"}
            </button>
          </div>
          {expanded && <TurnCalls data={data} turn={turn} filter={filter} onReload={onReload} />}
        </>
      )}
    </div>
  );
}
