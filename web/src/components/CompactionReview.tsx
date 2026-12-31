import { CheckCircle2, CircleAlert } from "lucide-react";
import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { useLocale } from "../i18n/locale";
import { formatClock23, formatGroupedInt, formatMonthDay } from "../utils/timeLabels";
import { read, useAnswer } from "./ask/data";
import {
  compactionCount,
  updateCompactionLink,
  type CompactionTarget,
  type ReviewTurn,
} from "./sessionReviewData";

import { present, type CheckedRequest, type Point, type Report } from "./compactionData";
import { CompactionRequests } from "./CompactionRequests";

type Props = {
  sid: string;
  target: CompactionTarget;
  rows: ReviewTurn[];
  times?: number[];
  onClose: () => void;
  refresh: () => void;
};

function finding(report: Report, requests: CheckedRequest[], zh: boolean) {
  const n = requests.length;
  const open = requests.filter((r) => r.verified < report.events.length).length;
  if (!n || requests.every((r) => r.states.every((s) => s === "unknown"))) {
    return zh ? "日志没有提供可核对的提问文本" : "No request text available for comparison";
  }
  if (open)
    return zh
      ? n + " 条提问中有 " + open + " 条需要核对"
      : open + " of " + n + (n === 1 ? " request needs review" : " requests need review");
  const plural = n === 1 ? " request" : " requests";
  if (report.partial)
    return zh
      ? "在可核对的压缩记录中匹配到 " + n + " 条提问原文"
      : n + plural + " matched in the available records";
  if (requests.every((r) => r.states.every((s) => s === "quoted"))) {
    return zh
      ? "压缩摘要中找到了全部 " + n + " 条提问原文"
      : "The summary quotes all " + n + plural + " verbatim";
  }
  if (report.events.length === 1) {
    return zh
      ? "压缩后仍能找到全部 " + n + " 条提问原文"
      : (n === 1 ? "Your request is" : "All " + n + plural + " are") + " present verbatim";
  }
  return zh
    ? "每次压缩后都能找到全部 " + n + " 条提问原文"
    : (n === 1 ? "Your request is" : "All " + n + plural + " are") + " present after every compaction";
}

function number(n?: number | null) {
  return n == null ? "—" : formatGroupedInt(n);
}

function replyTurns(point: Point, zh: boolean) {
  const turns = Object.keys(point.replyRefs ?? {}).map(Number);
  if (!turns.length) return "—";
  const last = turns[turns.length - 1];
  if (last - turns[0] + 1 === turns.length) return "#" + turns[0] + (turns.length > 1 ? "–" + last : "");
  return turns.length + (zh ? " 轮" : " turns");
}

function contextNote(report: Report, zh: boolean) {
  const { turn, events } = report;
  const first = events.reduce((start, p, i) => {
    const keys = Object.keys(p.replyRefs ?? {});
    return keys.length !== 1 || Number(keys[0]) !== turn ? i + 1 : start;
  }, 0);
  if (
    first > 0 &&
    first < events.length &&
    events.slice(0, first).some((p) => Object.keys(p.replyRefs ?? {}).some((n) => Number(n) < turn))
  ) {
    return zh
      ? "从第 " +
          (first + 1) +
          " 次起，能核对的助手回复副本只来自第 " +
          turn +
          " 轮。更早的决定可能仍在摘要中。"
      : "From compaction " +
          (first + 1) +
          ", only turn " +
          turn +
          " has verifiable reply copies. Earlier decisions may still be in the summary.";
  }
  return zh
    ? "这里只核对用户文字，要求是否落实还要看后续回复。"
    : "Text matches alone cannot tell you whether the agent followed your requests.";
}

function TokenTable({
  report,
  index,
  select,
}: {
  report: Report;
  index: number;
  select: (index: number) => void;
}) {
  const zh = useLocale() === "zh-CN";
  const ag = report.app.startsWith("Antigravity");
  const codex = report.app === "Codex";
  const current = report.events[index];
  const coverage = report.checks.some((row) => row.states.some((s) => s !== "unknown"));
  const anyTokens = report.events.some((p) => p.before || p.after || p.next);
  const withRatio = report.events.some((p) => p.before && p.after);
  const withReplies = report.events.some((p) => Object.keys(p.replyRefs ?? {}).length);
  const many = report.events.length > 1;
  const label = (i: number) => (zh ? "第 " + (i + 1) + " 次" : "Compaction " + (i + 1));
  return (
    <section className="compact-ledger" aria-label={zh ? "逐次压缩记录" : "Compaction history"}>
      <div
        className="compact-grid"
        data-ratio={withRatio || undefined}
        data-coverage={coverage || undefined}
        data-tokens={anyTokens || undefined}
        data-replies={withReplies || undefined}
      >
        <div className="compact-line compact-labels" aria-hidden={many || undefined}>
          <span>#</span>
          <span>{zh ? "时间" : "Time"}</span>
          {anyTokens && (
            <>
              <span>{codex || ag ? (zh ? "压缩输入" : "Input") : zh ? "压缩前" : "Before"}</span>
              <span>{codex ? (zh ? "压后估算" : "Estimate") : zh ? "压缩后" : "After"}</span>
              <span>{zh ? "下次输入" : "Next input"}</span>
            </>
          )}
          {withRatio && <span className="compact-ratio">{zh ? "压后占比" : "After / input"}</span>}
          {coverage && <span className="compact-matches">{zh ? "提问原文" : "Requests"}</span>}
          {withReplies && <span className="compact-replies">{zh ? "回复副本" : "Replies"}</span>}
        </div>
        {report.events.map((point, i) => {
          const date = new Date(point.at);
          const time = formatClock23(date);
          const day = formatMonthDay(date, zh);
          const newDay = !i || new Date(report.events[i - 1].at).toDateString() !== date.toDateString();
          const count = report.checks.filter((r) => present(r.states[i])).length;
          const ratio = point.before && point.after ? point.after / point.before : undefined;
          const parts = [label(i), day, time];
          if (anyTokens)
            parts.push(
              (codex || ag ? (zh ? "压缩输入 " : "Compaction input ") : zh ? "压缩前 " : "Before ") +
                number(point.before),
              (codex ? (zh ? "压后估算 " : "After estimate ") : zh ? "压缩后 " : "After ") +
                number(point.after),
              (zh ? "下次输入 " : "Next input ") + number(point.next),
            );
          if (coverage) parts.push((zh ? "匹配原文 " : "Matched ") + count + " / " + report.checks.length);
          if (withReplies) parts.push((zh ? "回复副本 " : "Reply copies ") + replyTurns(point, zh));
          const Row = many ? "button" : "div";
          return (
            <Row
              key={i}
              className="compact-line compact-event"
              data-event={i + 1}
              {...(many
                ? {
                    type: "button" as const,
                    "aria-pressed": index === i,
                    "aria-label": parts.join(" · "),
                    onClick: () => select(i),
                  }
                : {})}
            >
              <span>{i + 1}</span>
              <time
                dateTime={date.toISOString()}
                title={day + " " + time + ":" + String(date.getSeconds()).padStart(2, "0")}
              >
                <span>{newDay ? day : ""}</span> {time}
              </time>
              {anyTokens && (
                <>
                  <span>{number(point.before)}</span>
                  <strong>{number(point.after)}</strong>
                  <span>{number(point.next)}</span>
                </>
              )}
              {withRatio && (
                <span className="compact-ratio">
                  {ratio != null ? (
                    <>
                      <i aria-hidden="true">
                        <b style={{ width: Math.min(100, ratio * 100) + "%" }} />
                      </i>
                      {(ratio * 100).toFixed(1)}%
                    </>
                  ) : (
                    "—"
                  )}
                </span>
              )}
              {coverage && (
                <span className="compact-matches" data-gap={count < report.checks.length || undefined}>
                  {count} / {report.checks.length}
                </span>
              )}
              {withReplies && <span className="compact-replies">{replyTurns(point, zh)}</span>}
            </Row>
          );
        })}
      </div>
      <div className="compact-legend">
        {!anyTokens
          ? zh
            ? "日志里没有可比较的 Token 记录。"
            : "No comparable token counts were logged."
          : codex
            ? zh
              ? "单位为 Token。压后估算取自日志，下次输入取自下一次模型请求。"
              : "Tokens. Estimate uses the post-compaction reading. Next input uses the next request in this turn."
            : ag
              ? zh
                ? "单位为 Token，输入含缓存读取。日志没有记录压缩后的上下文大小。"
                : "Input tokens include cache reads. The log does not report the resulting context size."
              : zh
                ? "单位为 Token，仅显示日志明确记录的数值。"
                : "Only recorded token counts are shown."}
        {withReplies &&
          (zh
            ? "回复副本列标出在本地保留记录中能核对到的轮次。"
            : " Replies shows turns matched in local records.")}
      </div>
      {(current.history || current.storedReplies != null || current.encrypted) && (
        <div className="compact-inventory" aria-live="polite">
          <strong>{label(index)}</strong>
          {current.history && (
            <span>
              {zh
                ? (current.replies ? "助手原文 " + current.replies + " 条" : "助手回复未单列") +
                  "，工具结果 " +
                  current.results +
                  " 条"
                : "New history includes " +
                  current.replies +
                  (current.replies === 1 ? " assistant message" : " assistant messages") +
                  " and " +
                  current.results +
                  (current.results === 1 ? " tool result" : " tool results")}
            </span>
          )}
          {current.storedReplies != null && (
            <span>
              {zh
                ? "另存助手记录 " +
                  current.storedReplies +
                  " 条" +
                  (current.repliesIncomplete ? "（不完整）" : "")
                : current.storedReplies +
                  " stored assistant records" +
                  (current.repliesIncomplete ? " (partial)" : "")}
            </span>
          )}
          {current.encrypted && (
            <span>{zh ? "摘要已加密，无法核对内容" : "Encrypted summary unavailable for comparison"}</span>
          )}
        </div>
      )}
    </section>
  );
}

export function CompactionReview({ sid, target, rows, times, onClose, refresh }: Props) {
  const zh = useLocale() === "zh-CN";
  const turn = target.compaction;
  const region = useRef<HTMLElement>(null);
  const [selected, choose] = useState(target.at);
  const [request, focus] = useState(target.request);
  const byTurn = useMemo(() => new Map(rows.map((row) => [row.turn, row])), [rows]);
  const data = useAnswer(JSON.stringify([sid, turn, byTurn.get(turn)?.revision]), async (signal) => {
    const params = new URLSearchParams({ id: sid, turn: String(turn) });
    const result = await read<Report>("conversations/compactions?" + params, signal);
    if (
      result.id !== sid ||
      result.turn !== turn ||
      !result.events?.length ||
      result.checks.some((check) => check.states.length !== result.events.length)
    )
      throw Error("Missing records");
    return result;
  });
  const report = data.value;
  const requests = useMemo(() => {
    if (!report || report.start !== byTurn.get(turn)?.at) return;
    if (report.checks.length !== rows.filter((r) => r.role === "user" && r.turn <= turn).length) return;
    const result: CheckedRequest[] = [];
    for (const check of report.checks) {
      const row = byTurn.get(check.turn);
      if (!row || row.role !== "user" || check.revision !== row.revision) return;
      result.push({ ...check, row, verified: check.states.filter(present).length });
    }
    return result.sort((a, b) => a.verified - b.verified || b.turn - a.turn);
  }, [report, byTurn, rows, turn]);
  useLayoutEffect(() => {
    const el = region.current;
    const scroller = el?.closest(".mt-detail-scroll");
    if (scroller) scroller.scrollTop = 0;
    el?.focus({ preventScroll: true });
  }, []);
  const index = !report
    ? -1
    : selected == null
      ? 0
      : report.events.findIndex((point) => point.at === selected);
  const stale =
    report &&
    (index < 0 ||
      !requests ||
      (times &&
        (times.length !== report.events.length || times.some((at, i) => at !== report.events[i].at))));
  const verified =
    !!requests?.length && report && requests.every((item) => item.verified === report.events.length);
  useLayoutEffect(() => {
    updateCompactionLink({ compaction: turn, at: selected, request });
  }, [turn, selected, request]);
  const select = (i: number) => choose(report!.events[i].at);
  return (
    <section
      className="review-inspection compact-review"
      ref={region}
      tabIndex={-1}
      aria-label={zh ? "上下文压缩详情" : "Context compaction details"}
      onKeyDown={(event) => {
        if (event.key === "Escape" && !event.defaultPrevented) onClose();
      }}
    >
      <div className="compact-heading">
        <div>
          {zh ? "第 " + turn + " 轮" : "Turn " + turn}
          {report && !stale && (
            <>
              {" "}
              · {report.app} · {compactionCount(report.events.length, zh, report.partial)}
            </>
          )}
        </div>
        {data.error || stale ? (
          <div className="review-line" role="alert">
            {zh
              ? "压缩记录已变化或暂时不可用，无法核对。"
              : "Compaction records changed or are unavailable."}
            <button
              type="button"
              className="mt-btn"
              onClick={() => {
                refresh();
                data.retry();
              }}
            >
              {zh ? "重新读取" : "Reload records"}
            </button>
          </div>
        ) : !report || !requests ? (
          <p role="status">
            {zh ? "正在本机逐次核对提问原文…" : "Checking requests against the local log…"}
          </p>
        ) : (
          <>
            <h2 data-verified={!!verified && !report.partial}>
              {verified && !report.partial ? (
                <CheckCircle2 size={20} aria-hidden="true" />
              ) : (
                <CircleAlert size={20} aria-hidden="true" />
              )}
              {finding(report, requests, zh)}
            </h2>
            <p>
              {report.partial &&
                (zh
                  ? "日志不完整，仅核对有时间的记录。"
                  : "Partial log. Only timed records were checked. ")}
              {verified
                ? contextNote(report, zh)
                : zh
                  ? "未匹配到原文的要求仍可能被概括保留。"
                  : "An unmatched request may still have been summarized."}
            </p>
          </>
        )}
      </div>
      {report && requests && !stale && (
        <>
          <TokenTable report={report} index={index} select={select} />
          <CompactionRequests
            sid={sid}
            requests={requests}
            index={index}
            events={report.events}
            select={select}
            focus={request}
            open={focus}
          />
        </>
      )}
    </section>
  );
}
