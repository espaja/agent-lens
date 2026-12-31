import { ChevronLeft, ChevronRight } from "lucide-react";
import { useState } from "react";
import { useLocale } from "../i18n/locale";
import { formatMonthDayTime23 } from "../utils/timeLabels";
import { useAnswer } from "./ask/data";
import { verifyVisibleText, type CheckedRequest, type Point } from "./compactionData";
import { MessageText } from "./ConversationMessages";
import { readTurn } from "./sessionReviewData";

// The transcript can change between the checkpoint read and opening a reply.
// Validate the complete public turn before interpreting any position in it.
async function matchingReplies(sid: string, request: CheckedRequest, signal: AbortSignal) {
  const rows = (await readTurn(sid, request.turn, signal, request.row)).filter(
    (row) => row.role === "assistant",
  );
  const json = JSON.stringify(rows.map((row) => [row.stamp, row.body]));
  await verifyVisibleText(json, request.replyRevision);
  return rows;
}

export function MatchedReplies({
  sid,
  request,
  events,
  index,
  select,
}: {
  sid: string;
  request: CheckedRequest;
  events: Point[];
  index: number;
  select: (i: number) => void;
}) {
  const zh = useLocale() === "zh-CN";
  const [chosen, setChosen] = useState<{ event: number; at: number }>();
  const [reading, show] = useState(false);
  const copies = (i: number) => events[i].replyRefs?.[request.turn] ?? [];
  const matches = copies(index);
  const last = events.reduce((k, _, i) => (copies(i).length ? i : k), -1);
  const data = useAnswer(
    reading && request.replyRevision ? JSON.stringify([sid, request.replyRevision]) : null,
    (signal) => matchingReplies(sid, request, signal),
  );
  if (events[index].storedReplies == null) return null;
  const length = matches.length;
  if (!length)
    return (
      <div className="compact-copies review-line">
        {zh
          ? "这次的本地保留记录中，未匹配到本轮助手回复。"
          : "No reply from this turn matched the local record."}
        {last !== -1 && (
          <button
            type="button"
            className="review-action"
            onClick={() => {
              select(last);
              show(true);
            }}
          >
            {zh ? "查看第 " + (last + 1) + " 次的副本" : "View copies at compaction " + (last + 1)}
            <ChevronRight size={13} aria-hidden="true" />
          </button>
        )}
      </div>
    );
  const pos = chosen?.event === index && chosen.at < length ? chosen.at : length - 1;
  const current = data.value?.[matches[pos]];
  return (
    <section className="compact-copies">
      {!reading ? (
        <button type="button" className="review-action" onClick={() => show(true)}>
          {zh
            ? "查看本地保留的 " + length + " 条助手回复"
            : "Read " + length + (length === 1 ? " locally stored reply" : " locally stored replies")}
          <ChevronRight size={14} aria-hidden="true" />
        </button>
      ) : data.error || (data.value && !current) ? (
        <p role="alert">
          {zh ? "原文已变化或暂时无法核对。" : "The original changed or could not be verified."}
          <button type="button" className="mt-btn" onClick={data.retry}>
            {zh ? "重试" : "Retry"}
          </button>
        </p>
      ) : !data.value || !current ? (
        <p role="status">{zh ? "正在核对回复…" : "Verifying replies…"}</p>
      ) : (
        <>
          <div className="review-line">
            <strong>{zh ? "本地保留的回复" : "Locally stored replies"}</strong>
            <div className="review-turn-picker">
              <button
                type="button"
                className="mt-btn mt-btn-quiet"
                disabled={!pos}
                aria-label={zh ? "上一条回复" : "Previous reply"}
                onClick={() => setChosen({ event: index, at: pos - 1 })}
              >
                <ChevronLeft size={15} />
              </button>
              <select
                value={pos}
                aria-label={zh ? "选择回复" : "Choose a reply"}
                onChange={(e) => setChosen({ event: index, at: Number(e.target.value) })}
              >
                {matches.map((ref, i) => {
                  const date = new Date(data.value![ref].stamp);
                  return (
                    <option key={ref} value={i}>
                      {i + 1} / {length} · {formatMonthDayTime23(date, zh)}
                    </option>
                  );
                })}
              </select>
              <button
                type="button"
                className="mt-btn mt-btn-quiet"
                disabled={pos >= length - 1}
                aria-label={zh ? "下一条回复" : "Next reply"}
                onClick={() => setChosen({ event: index, at: pos + 1 })}
              >
                <ChevronRight size={15} />
              </button>
            </div>
          </div>
          <MessageText key={matches[pos]} message={current} search="" />
        </>
      )}
    </section>
  );
}
