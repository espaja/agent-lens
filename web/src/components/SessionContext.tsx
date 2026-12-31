import { AlertCircle, ArrowUpRight, ChevronRight, Files, Layers, Link2, Terminal } from "lucide-react";
import { useMemo } from "react";
import { useLocale } from "../i18n/locale";
import type { RunUsageRow } from "../types/lens";
import type { MatterProfileItem } from "../types/matters";
import { concise, type QueryState, type SessionData } from "./ask/data";
import { RunGaps, runTotals } from "./RunEvidence";
import { SkillHint } from "./SkillHint";
import { MatterSuggestion } from "./MatterSuggestion";
import { ReplayLinks } from "./SessionLinks";
import { resourceKey, recordedEdits } from "./SessionRunSummary";
import type { InspectionTarget, ReviewTurn } from "./sessionReviewData";

export type ReviewContextProps = {
  links: (Pick<MatterProfileItem, "code" | "displayTitle" | "copy"> & { turn: number | null })[];
  linksUnavailable?: boolean;
  matters: MatterProfileItem[];
  candidates: MatterProfileItem[];
  replay: { id: string; title: string }[];
  onMatter?: (code: string) => void;
  onInspect: (destination: InspectionTarget) => void;
  onRefresh: () => void;
};

function RelatedMatters({
  links,
  linksUnavailable,
  matters,
  replay,
  onMatter,
  onInspect,
  onRefresh,
  total,
}: ReviewContextProps & { total: number }) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const unique = new Map<string, { title: string; turns: Set<number>; matter?: MatterProfileItem }>();
  for (const link of links) {
    if (!unique.has(link.code))
      unique.set(link.code, {
        title: link.copy?.displayTitle?.[locale] ?? link.displayTitle,
        matter: matters.find((m) => m.code === link.code),
        turns: new Set(),
      });
    if (link.turn && link.turn <= total) unique.get(link.code)!.turns.add(link.turn);
  }
  for (const matter of matters) {
    if (!unique.has(matter.code))
      unique.set(matter.code, {
        title: matter.displayTitle,
        turns: new Set(),
        matter,
      });
  }
  if (!unique.size && !linksUnavailable)
    return replay.length ? (
      <div className="review-replays">
        <ReplayLinks citations={replay} />
      </div>
    ) : null;
  const active = [...unique.values()].filter(
    ({ matter }) => matter?.statusGate === "active" && matter.nextAction?.trim(),
  );
  const next = active.length === 1 ? active[0].matter : undefined;
  const status = zh
    ? { proposed: "待确认", active: "进行中", resolved: "已结束" }
    : { proposed: "Proposed", active: "Active", resolved: "Resolved" };
  return (
    <section className="review-matters">
      {!!unique.size && (
        <h2>
          <Link2 size={16} />
          {zh ? "关联事项" : "Linked matters"}
          {unique.size > 1 && <span>{unique.size}</span>}
        </h2>
      )}
      {linksUnavailable ? (
        <div role="status">
          {zh ? "暂时无法核对关联事项。" : "Matter links are unavailable."}
          <button className="review-action" type="button" onClick={onRefresh}>
            {zh ? "重试" : "Retry"}
          </button>
        </div>
      ) : null}
      {[...unique].map(([code, { title, turns, matter }]) => (
        <div key={code} className="review-matter">
          <div className="review-line">
            {onMatter ? (
              <button type="button" className="review-action" onClick={() => onMatter(code)}>
                {title}
                <ArrowUpRight size={14} />
              </button>
            ) : (
              <strong>{title}</strong>
            )}
            {matter && <small>{status[matter.statusGate]}</small>}
          </div>
          {matter?.currentBrief && <p>{concise(matter.currentBrief, 140)}</p>}
          {matter?.statusGate === "active" && matter.nextAction && matter !== next && (
            <p>
              {zh ? "事项下一步" : "Matter next step"} · {matter.nextAction}
            </p>
          )}
          <div className="review-sources">
            {[...turns]
              .sort((a, b) => a - b)
              .map((n) => (
                <button key={n} type="button" onClick={() => onInspect(n)}>
                  {zh ? "第 " + n + " 轮" : "Turn " + n}
                </button>
              ))}
          </div>
        </div>
      ))}
      {next && (
        <p className="review-next">
          <strong>{zh ? "事项下一步" : "Matter next step"}</strong>
          {next.nextAction}
        </p>
      )}
      {!!replay.length && (
        <div className="review-replays">
          <ReplayLinks citations={replay} />
        </div>
      )}
    </section>
  );
}

type Skill = { sources: RunUsageRow[]; inputs: number[] };
function skillsFor(data: SessionData | undefined, rows: ReviewTurn[]) {
  const skills = new Map<string, Skill>();
  function skill(name: string) {
    const entry = skills.get(name) ?? { sources: [], inputs: [] };
    skills.set(name, entry);
    return entry;
  }
  for (const row of rows) if (row.role === "skill" && row.prompt) skill(row.prompt).inputs.push(row.turn);
  for (const row of data?.runUsage ?? []) if (row.kind === "skill") skill(row.name).sources.push(row);
  for (const turn of data?.turns ?? []) for (const linked of turn.triggeredSkills ?? []) skill(linked.name);
  return [...skills];
}

function Skills({
  data,
  rows,
  onInspect,
}: {
  data?: SessionData;
  rows: ReviewTurn[];
  onInspect: ReviewContextProps["onInspect"];
}) {
  const zh = useLocale() === "zh-CN";
  const skills = skillsFor(data, rows);
  const names = zh
    ? {
        call: "调用",
        read: "请求读取",
        context: "载入上下文",
        script: "脚本请求",
        resource: "辅助文件",
        linked: "关联",
      }
    : {
        call: "Call",
        read: "Read request",
        context: "In context",
        script: "Script request",
        resource: "Helper file",
        linked: "Linked",
      };
  const ordered = ["context", "call", "script", "read", "resource", "linked"];
  if (!skills.length) return null;
  return (
    <section className="review-skills">
      <h2>
        <Layers size={16} />
        {zh ? "技能记录" : "Skills"}
        {!!skills.length && <span>{skills.length}</span>}
      </h2>
      <div className="review-skill-list">
        {skills.map(([name, { sources, inputs }]) => {
          const sorted = [...sources].sort(
            (a, b) => ordered.indexOf(a.evidence) - ordered.indexOf(b.evidence),
          );
          const source = sorted[0];
          const first = source?.byTurn?.[0]?.turn;
          const inspect = first ? () => onInspect({ run: first, resource: resourceKey(source) }) : undefined;
          const label = source && names[source.evidence] + (source.count > 1 ? " ×" + source.count : "");
          return (
            <div key={name} className="review-skill">
              <SkillHint
                name={name}
                description={data?.skillDescriptions?.[name]}
                onInspect={inspect}
                evidence={[
                  ...(inputs.length ? [names.context + " ×" + inputs.length] : []),
                  ...sorted
                    .filter((s) => !inputs.length || s.evidence !== "context")
                    .map((s) => names[s.evidence] + " ×" + s.count),
                ].join(" · ")}
              />
              {!!inputs.length && (
                <div className="review-sources">
                  <small>{names.context}</small>
                  {inputs.map((n) => (
                    <button key={n} type="button" onClick={() => onInspect(n)}>
                      {zh ? "原文第 " + n + " 轮" : "Turn " + n}
                    </button>
                  ))}
                </div>
              )}
              {!inputs.length &&
                (inspect ? (
                  <button
                    type="button"
                    className="review-action"
                    aria-label={name + " · " + label + " · " + (zh ? "运行明细" : "Run details")}
                    onClick={inspect}
                  >
                    {label}
                    <ChevronRight size={13} />
                  </button>
                ) : (
                  <small>{label || names.linked}</small>
                ))}
            </div>
          );
        })}
      </div>
    </section>
  );
}

function Execution({ run, onInspect }: { run: SessionData; onInspect: ReviewContextProps["onInspect"] }) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const { calls } = runTotals(run, zh);
  const files = useMemo(() => recordedEdits(run), [run]);
  const errors = (run.turns ?? []).filter((t) => t.errorCount);
  const outer = !!run.nestedToolUsage?.length || !!run.unverifiedWrappers;
  return (
    <section className="review-execution">
      <div className="review-line">
        <h2>
          <Terminal size={16} />
          {zh ? "运行记录" : "Execution"}
          {run.evidencePartial && !run.evidenceLimitMiB && (
            <small>{zh ? "部分事件待核实" : "Partial evidence"}</small>
          )}
        </h2>
      </div>
      <div className="review-line">
        <span>{outer ? (zh ? "外层调用" : "Outer calls") : zh ? "工具调用" : "Tool calls"}</span>
        <strong>{calls || run.turns?.length ? calls.toLocaleString(locale) : "—"}</strong>
      </div>
      {files.references.size > 0 && (
        <button
          type="button"
          className="review-action review-files"
          onClick={() => onInspect({ run: 0, resource: "files" })}
        >
          <Files size={14} />
          {zh ? "变更文件名" : "Edited file names"}
          <strong>
            {files.partial ? "≥ " : ""}
            {files.references.size}
          </strong>
          <ChevronRight size={14} />
        </button>
      )}
      {!!errors.length && (
        <button
          type="button"
          className="review-action review-warning"
          onClick={() => onInspect({ run: 0, resource: "error" })}
        >
          <AlertCircle size={14} />
          {zh
            ? errors.length + " 轮有工具报错"
            : "Tool errors in " + errors.length + (errors.length === 1 ? " turn" : " turns")}
          <ChevronRight size={14} />
        </button>
      )}
      <RunGaps record={run} />
    </section>
  );
}

export function SessionContext({
  item,
  run,
  total,
  rows,
  ...props
}: ReviewContextProps & {
  item: { id: string; title: string };
  run: QueryState<SessionData>;
  total: number;
  rows: ReviewTurn[];
}) {
  const zh = useLocale() === "zh-CN";
  const data = run.value;
  const count = data?.turns?.length ?? 0;
  const limit = data?.evidenceLimitMiB;
  return (
    <aside className="review-context" aria-label={zh ? "会话关联与运行记录" : "Session context"}>
      <RelatedMatters {...props} total={total} />
      {!props.linksUnavailable &&
        !props.links.length &&
        !props.matters.length &&
        !!props.candidates.length && (
          <MatterSuggestion
            item={item}
            project={data?.workspaceLabel}
            candidates={props.candidates}
            onMatter={props.onMatter}
            onRefresh={props.onRefresh}
          />
        )}
      {data && (limit || total !== count) && (
        <p className="review-scope" role="status">
          <AlertCircle size={14} />
          <span>
            {zh
              ? "运行记录 " + count + " 轮 · 对话 " + total + " 轮"
              : count +
                (count === 1 ? " run turn" : " run turns") +
                " · " +
                total +
                (total === 1 ? " conversation turn" : " conversation turns")}
            {limit && (zh ? "，仅前 " + limit + " MiB" : " · first " + limit + " MiB only")}
          </span>
        </p>
      )}
      {(data || rows.some((row) => row.role === "skill")) && (
        <Skills data={data} rows={rows} onInspect={props.onInspect} />
      )}
      {data ? (
        <Execution run={data} onInspect={props.onInspect} />
      ) : (
        <div className="review-pending" role="status">
          {run.error ? (
            <>
              {zh ? "运行统计暂不可用。" : "Run statistics are unavailable."}
              <button className="mt-btn" type="button" onClick={run.retry}>
                {zh ? "重试" : "Retry"}
              </button>
            </>
          ) : zh ? (
            "正在读取运行统计…"
          ) : (
            "Reading run statistics…"
          )}
        </div>
      )}
    </aside>
  );
}
