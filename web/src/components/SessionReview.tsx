import { ArrowDownWideNarrow, ArrowUpNarrowWide, ChevronRight, CircleAlert, FoldVertical } from "lucide-react";
import { memo, useEffect, useId, useMemo, useRef, useState } from "react";
import { useLocale } from "../i18n/locale";
import { hasOriginal } from "../utils/originalTurn";
import { formatClock23, formatMonthDay, formatMonthDayTime23 } from "../utils/timeLabels";
import { readRun, useAnswer, type SessionData } from "./ask/data";
import type { Message } from "./ConversationMessages";
import { SessionContext, type ReviewContextProps } from "./SessionContext";
import { useTurnRecaps, type RecapResult } from "./useTurnRecaps";
import { SessionInspection } from "./SessionInspection";
import { SessionOverview } from "./SessionOverview";
import { CompactionReview } from "./CompactionReview";
import {
  elapsed,
  compactionCount,
  isCompaction,
  lastExchange,
  overview,
  periodLabel,
  turnDuration,
  type InspectionTarget,
  type Period,
  type RecapMode,
  type ReviewTurn,
  type ReviewUsage,
} from "./sessionReviewData";

type Props = ReviewContextProps & {
  item: { id: string; title: string; app: string; turns: number; updated: number; partial?: number };
  messages: Message[];
  reviewTurns?: ReviewTurn[];
  recapMode?: RecapMode;
  malformed?: number;
  inspection: InspectionTarget | null;
  onDismiss: () => void;
  onReviewChanged: () => void;
  onOpen: (destination: number | "run") => void;
  usage?: ReviewUsage | null;
};

function matchingTurn(row: ReviewTurn, match?: SessionData["turns"][number]) {
  const messages = [{ turn: row.turn, role: row.role, stamp: row.stamp, body: row.prompt }];
  return match && hasOriginal({ messages }, match) ? match : undefined;
}

const Exchange = memo(function Exchange({
  row,
  run,
  onInspect,
  period,
  result,
  intent,
  compactions,
  showTimes,
}: {
  compactions?: number[];
  showTimes: boolean;
  period?: Period;
  result: RecapResult;
  intent?: string;
  row: ReviewTurn;
  run?: SessionData["turns"][number];
  onInspect: Props["onInspect"];
}) {
  const zh = useLocale() === "zh-CN";
  const responseId = useId();
  const matched = matchingTurn(row, run);
  const inPeriod = (at?: number | null) => !!at && (!period || (period.from <= at && at < period.until));
  const replies = period ? row.replies.filter(inPeriod) : row.replies;
  const times = compactions?.filter(inPeriod);
  const end = replies.at(-1);
  const continued = !!period && !inPeriod(row.at);
  const prior = end && end !== row.replies.at(-1) ? end : undefined;
  const recap = typeof result === "object" ? result : undefined;
  const answer = recap?.answer;
  const ms = !continued && !prior && (!period || end) ? turnDuration(row) : 0;
  const when = continued ? replies[0] : row.at || end;
  const label = zh ? "第 " + row.turn + " 轮" : "Turn " + row.turn;
  const heading = recap?.ask ?? intent;
  const sourceLabel = zh ? "查看本轮原文" : "Read the full turn";
  const hasLog =
    matched && !!(matched.toolCallCount || matched.errorCount || matched.triggeredSkills?.length);
  return (
    <li className="review-exchange" data-turn-index={row.turn}>
      <div className="review-exchange-meta">
        <span>#{row.turn}</span>
        {when ? (
          <time dateTime={new Date(when).toISOString()}>{formatMonthDayTime23(new Date(when), zh)}</time>
        ) : null}
        {continued && <span>{zh ? "接续" : "Continued"}</span>}
        {hasLog && (
          <button
            type="button"
            className="review-run-link"
            data-issue={!!matched.errorCount || undefined}
            aria-label={label + (zh ? "运行明细" : " run details")}
            title={zh ? "查看本轮执行记录" : "Inspect this turn’s run records"}
            onClick={() => onInspect({ run: matched.turnIndex })}
          >
            {!!matched.errorCount && <CircleAlert size={12} aria-hidden="true" />}
            {matched.toolCallCount.toLocaleString(zh ? "zh-CN" : "en")} {zh ? "次调用" : "calls"}
            <ChevronRight size={12} aria-hidden="true" />
          </button>
        )}
        {!!times?.length && <button type="button" className="review-turn-compactions"
          title={zh ? "对比 Token，核对保留的提问" : "Compare tokens and check which requests remain"}
          aria-label={label + " · " + compactionCount(times.length, zh)}
          onClick={() => onInspect({ compaction: row.turn, at: period ? times[0] : undefined })}>
          <FoldVertical size={12} aria-hidden="true" />{compactionCount(times.length, zh)}
          <ChevronRight size={12} aria-hidden="true" />
        </button>}
        {!!ms && (
          <span className="review-duration" title={zh ? "从提问到最后一次回复" : "Input to last reply"}>
            {elapsed(ms, zh)}
          </span>
        )}
      </div>
      <button
        className="review-exchange-head"
        type="button"
        title={sourceLabel}
        aria-busy={result === "loading" || undefined}
        aria-describedby={answer ? responseId : undefined}
        aria-label={[label, sourceLabel, heading].filter(Boolean).join(" · ")}
        onClick={() => onInspect(prior ? { index: row.turn, replyAt: prior } : row.turn)}
      >
        {heading && (
          <span className="review-prompt" dir="auto">
            {heading}
          </span>
        )}
        {answer ? (
          <span className="review-response" id={responseId} dir="auto">
            {answer}
          </span>
        ) : result === "loading" ? (
          <span aria-hidden="true" className="review-recap-placeholder" />
        ) : (
          <span className="review-no-reply">
            {!recap
              ? sourceLabel
              : period && row.replies.length
                ? zh
                  ? "此时段未记录回复"
                  : "No reply in this period"
                : zh
                  ? "未记录回复"
                  : "No recorded reply"}
          </span>
        )}
        <ChevronRight size={14} aria-hidden="true" />
      </button>
      {showTimes && !!times?.length && (
        <div className="review-compaction-times" aria-label={zh ? "上下文压缩时间" : "Compaction times"}>
          {times.map((at, i) => {
            const d = new Date(at);
            const newDay = !i || new Date(times[i - 1]).toDateString() !== d.toDateString();
            return <button key={i} type="button" onClick={() => onInspect({ compaction: row.turn, at })}
              aria-label={label + " · " + formatMonthDayTime23(d, zh)}>
              <time dateTime={d.toISOString()}>
                {newDay && <strong>{formatMonthDay(d, zh)} </strong>}{formatClock23(d)}
              </time>
            </button>;
          })}
        </div>
      )}
    </li>
  );
});

const PAGE = 12;
function Progress({
  rows,
  run,
  onInspect,
  period,
  sid,
  recapMode,
  active,
  refresh,
  compactions,
  compactedOnly,
}: {
  compactions: Map<number, number[]>;
  compactedOnly: boolean;
  recapMode?: RecapMode;
  active: boolean;
  refresh: () => void;
  rows: ReviewTurn[];
  run?: SessionData;
  onInspect: Props["onInspect"];
  period?: Period;
  sid: string;
}) {
  const zh = useLocale() === "zh-CN";
  const filter = period ? periodLabel(period, zh) : "";
  const [earliest, setEarliest] = useState(false);
  const [limit, setLimit] = useState(PAGE);
  const byTurn = useMemo(() => new Map(run?.turns?.map((t) => [t.turnIndex, t])), [run?.turns]);
  const ordered = useMemo(() => (earliest ? rows : [...rows].reverse()), [earliest, rows]);
  const shown = useMemo(() => ordered.slice(0, limit), [ordered, limit]);
  const recaps = useTurnRecaps(sid, shown, recapMode, period, active);
  const states = [...recaps.states.values()];
  const changed = states.includes("changed");
  const failed = states.includes("failed");
  const refreshed = useRef(false);
  useEffect(() => {
    if (!active || !changed || refreshed.current) return;
    // A live reply can arrive between the initial read and local inference.
    // Reconcile once, without looping on a continuously changing transcript.
    refreshed.current = true;
    refresh();
  }, [active, changed, refresh]);
  function notice() {
    if (changed) return zh ? "会话已更新" : "Conversation updated";
    if (recaps.offline) return zh ? "暂时无法生成概括" : "Summaries unavailable";
    if (failed) return zh ? "部分轮次未能概括" : "Some summaries are unavailable";
    if (states.includes("partial")) return zh ? "记录不完整" : "Incomplete transcript";
    if (states.includes("unavailable")) return zh ? "本机摘要模型不可用" : "On-device model unavailable";
    return "";
  }
  const status = notice();
  return (
    <section className="review-progress">
      <div className="review-line">
        <h2>
          {compactedOnly ? zh ? "发生压缩的轮次" : "Turns with compactions" : zh ? "对话进展" : "Conversation"}{" "}
          <span>{zh ? rows.length + " 轮" : rows.length + (rows.length === 1 ? " turn" : " turns")}</span>
        </h2>
        {!!filter && <span className="review-filter-date">{filter}</span>}
        {recaps.generating && !status && (
          <span className="review-recap-status" role="status">
            {zh ? "正在本机概括" : "Summarizing locally"}
          </span>
        )}
        {ordered.length > 1 && (
          <button
            type="button"
            className="review-action review-sort"
            onClick={() => {
              setEarliest((v) => !v);
              setLimit(PAGE);
            }}
          >
            {earliest ? <ArrowUpNarrowWide size={15} /> : <ArrowDownWideNarrow size={15} />}
            {earliest ? (zh ? "最早在前" : "Oldest first") : zh ? "最近在前" : "Newest first"}
          </button>
        )}
      </div>
      {!rows.length && (
        <p className="review-no-reply">
          {compactedOnly ? zh ? "此时段没有可对应的压缩轮次。" : "No turns matched compactions in this period."
            : period?.compactions.length ? zh ? "此时段有压缩记录，没有可见消息。" : "This period contains compactions but no visible messages."
            : zh
            ? "这个时段仅有用量记录，未找到可见消息。"
            : "Usage was recorded without visible messages in this period."}
        </p>
      )}
      {!!status && (
        <div className="review-recap-status" role="status">
          {status}
          {(changed || recaps.offline || failed) && (
            <button type="button" className="review-action" onClick={changed ? refresh : recaps.retry}>
              {changed ? (zh ? "重新读取" : "Reload") : zh ? "重试" : "Retry"}
            </button>
          )}
        </div>
      )}
      <ol ref={recaps.list} className="review-stream">
        {shown.map((row) => (
          <Exchange
            key={row.turn}
            row={row}
            run={byTurn.get(row.turn)}
            period={period}
            result={recaps.states.get(row.turn)!}
            intent={recaps.headings.get(row.turn)}
            compactions={compactions.get(row.turn)}
            showTimes={compactedOnly}
            onInspect={onInspect}
          />
        ))}
      </ol>
      {limit < ordered.length && (
        <button type="button" className="mt-btn" onClick={() => setLimit((n) => n + PAGE)}>
          {zh ? "继续查看" : "Show more"} ·{" "}
          {zh ? "还有 " + (ordered.length - limit) + " 轮" : ordered.length - limit + " remaining"}
        </button>
      )}
    </section>
  );
}

export function SessionReview({
  item,
  messages,
  reviewTurns,
  recapMode,
  usage,
  malformed,
  inspection,
  onDismiss,
  onReviewChanged,
  onOpen,
  ...context
}: Props) {
  const [period, choose] = useState<number | null>(null);
  const [compactedOnly, filterCompactions] = useState(false);
  const run = useAnswer(JSON.stringify([item.id, item.updated]), (signal) =>
    readRun(item.id, signal, "review"),
  );
  const rows = useMemo(
    () => (reviewTurns?.length ? reviewTurns : [lastExchange(messages, item.turns)]),
    [reviewTurns, messages, item.turns],
  );
  const times = run.value?.compactions?.times;
  const stats = useMemo(() => overview(rows, usage, times), [rows, usage, times]);
  const current = period != null ? stats.periods[period] : undefined;
  const filtering = compactedOnly && stats.byTurn.size > 0;
  const visible = useMemo(() => rows.filter(row => {
    if (current && !current.turns.has(row.turn)) return false;
    return !filtering || stats.byTurn.get(row.turn)?.some(at => !current || (current.from <= at && at < current.until));
  }), [rows, current, filtering, stats.byTurn]);
  const limited = !!item.partial || !!malformed || item.turns !== rows.length;
  return (
    <div className="session-review" data-slot="session-review">
      {!isCompaction(inspection) && <SessionOverview
        app={item.app}
        stats={stats}
        turns={item.turns}
        usage={usage}
        run={run.value}
        pending={!run.value && !run.error}
        period={period}
        choose={choose}
        limited={limited}
        inspecting={inspection !== null}
        compactedOnly={filtering}
        onCompactions={() => {
          filterCompactions(!filtering);
          if (!filtering && current && !current.compactions.length) choose(null);
        }}
      />}
      {isCompaction(inspection) ? (
        <CompactionReview
          key={inspection.compaction}
          sid={item.id}
          target={inspection}
          rows={rows}
          times={stats.byTurn.get(inspection.compaction)}
          onClose={onDismiss}
          refresh={() => { run.retry(); onReviewChanged(); }}
        />
      ) : inspection !== null && (
        <SessionInspection
          key={JSON.stringify(inspection)}
          item={item}
          initial={inspection}
          turns={reviewTurns}
          run={run}
          onClose={onDismiss}
          onOpen={onOpen}
        />
      )}
      <div className="review-layout" data-filtered={!!current || filtering || undefined} hidden={inspection !== null}>
        <Progress
          key={(current?.from ?? "all") + (filtering ? "-compacted" : "")}
          run={run.value}
          compactions={stats.byTurn}
          compactedOnly={filtering}
          onInspect={context.onInspect}
          rows={visible}
          period={current}
          sid={item.id}
          recapMode={recapMode}
          active={inspection === null}
          refresh={onReviewChanged}
        />
        <SessionContext {...context} item={item} total={item.turns} rows={rows} run={run} />
      </div>
    </div>
  );
}
