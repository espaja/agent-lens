import { ChevronLeft, ChevronRight } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { useLocale } from "../i18n/locale";
import { useAnswer, type QueryState, type SessionData } from "./ask/data";
import { TurnMessages } from "./ConversationMessages";
import { RunRows } from "./SessionRunSummary";
import { isRun, readTurn, type CompactionTarget, type InspectionTarget, type ReviewTurn } from "./sessionReviewData";

type Props = {
  item: { id: string; turns: number };
  initial: Exclude<InspectionTarget, CompactionTarget>;
  turns?: ReviewTurn[];
  run: QueryState<SessionData>;
  onClose: () => void;
  onOpen: (destination: number | "run") => void;
};

export function OriginalExchange({
  sid,
  index,
  expected,
  replyAt,
}: {
  sid: string;
  index: number;
  expected?: ReviewTurn;
  replyAt?: number;
}) {
  const zh = useLocale() === "zh-CN";
  const text = useAnswer(JSON.stringify([sid, index]), (signal) => readTurn(sid, index, signal, expected));
  if (text.error)
    return (
      <p role="alert">
        {zh ? "原文已变化或暂时不可用。" : "This turn changed or is unavailable."}
        <button type="button" className="mt-btn" onClick={text.retry}>
          {zh ? "重试" : "Retry"}
        </button>
      </p>
    );
  if (!text.value) return <p role="status">{zh ? "正在读取原文…" : "Reading conversation…"}</p>;
  return (
    <article className="chat-turn review-source" data-turn-index={index}>
      <TurnMessages messages={text.value} search="" complete={false} showTime focusReply={replyAt} />
    </article>
  );
}

export function SessionInspection({ item, initial, turns, run, onClose, onOpen }: Props) {
  const zh = useLocale() === "zh-CN";
  const [index, setIndex] = useState(
    isRun(initial) ? 0 : typeof initial === "number" ? initial : initial.index,
  );
  const region = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const el = region.current;
    if (!el) return;
    if (typeof initial === "object" && "run" in initial) return;
    const scroller = el.closest(".mt-detail-scroll");
    if (scroller) scroller.scrollTop = 0;
    if (!document.activeElement?.closest(".review-tools")) el.focus({ preventScroll: true });
  }, []);
  useLayoutEffect(() => {
    const el = region.current;
    const scroller = el?.closest(".mt-detail-scroll");
    if (index && el && scroller && el.getBoundingClientRect().top < scroller.getBoundingClientRect().top)
      el.scrollIntoView({ block: "start" });
  }, [index]);
  return (
    <section
      ref={region}
      className="review-inspection"
      tabIndex={-1}
      aria-label={index ? (zh ? "对话原文" : "Conversation") : zh ? "运行明细" : "Run details"}
      onKeyDown={(event) => {
        if (event.key === "Escape" && !event.defaultPrevented) onClose();
      }}
    >
      {index > 0 && (
        <div className="review-line">
          <div className="review-turn-picker">
            <button
              type="button"
              className="mt-btn mt-btn-quiet"
              disabled={index <= 1}
              aria-label={zh ? "上一轮" : "Previous turn"}
              onClick={() => setIndex(index - 1)}
            >
              <ChevronLeft size={16} />
            </button>
            <select
              value={index}
              aria-label={zh ? "选择轮次" : "Choose a turn"}
              onChange={(e) => setIndex(Number(e.target.value))}
            >
              {Array.from({ length: item.turns }, (_, i) => (
                <option key={i} value={i + 1}>
                  {zh ? "第 " + (i + 1) + " 轮" : "Turn " + (i + 1)} / {item.turns}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="mt-btn mt-btn-quiet"
              disabled={index >= item.turns}
              aria-label={zh ? "下一轮" : "Next turn"}
              onClick={() => setIndex(index + 1)}
            >
              <ChevronRight size={16} />
            </button>
          </div>
          <button type="button" className="review-action" onClick={() => onOpen(index)}>
            {zh ? "连续阅读" : "Continuous reading"}
          </button>
        </div>
      )}
      {index ? (
        <OriginalExchange
          key={index}
          sid={item.id}
          index={index}
          expected={turns?.find((t) => t.turn === index)}
          replyAt={
            typeof initial === "object" && "index" in initial && initial.index === index
              ? initial.replyAt
              : undefined
          }
        />
      ) : run.value ? (
        <RunRows
          data={run.value}
          onReload={run.retry}
          total={item.turns}
          target={typeof initial === "object" && "run" in initial ? initial : undefined}
        />
      ) : run.error ? (
        <button type="button" className="mt-btn" onClick={run.retry}>
          {zh ? "重新读取运行记录" : "Try loading run details again"}
        </button>
      ) : (
        <p role="status">{zh ? "正在读取运行记录…" : "Reading run details…"}</p>
      )}
    </section>
  );
}
