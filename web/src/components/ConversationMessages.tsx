import { lazy, Suspense, useState } from "react";
import { formatMonthDayTime23 } from "../utils/timeLabels";
import { t, useLocale } from "../i18n/locale";

export type Message = {
  role:
    "user" | "assistant" | "intent" | "outcome" | "actions" | "learned" | "skill" | "command" | "attachment";
  body: string;
  turn: number;
  stamp: string;
};

const ConversationText = lazy(() => import("./ConversationText"));
export const preloadConversationText = () => {
  void import("./ConversationText").catch(() => undefined);
};

export function MessageText({ message, search }: { message: Message; search: string }) {
  const [original, setOriginal] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const text = message.body;
  const index = search ? text.toLowerCase().indexOf(search.toLowerCase()) : -1;
  const start = expanded ? 0 : Math.max(0, index - 240);
  const end = expanded ? text.length : start + Math.max(1200, search.length + 240);
  if (message.role === "attachment")
    return <span className="mt-original">{t("sessions.archive.attachment")}</span>;
  if (message.role === "skill" || message.role === "command") {
    return (
      <details className="mt-original" open={index >= 0 || undefined}>
        <summary>
          {t(message.role === "skill" ? "sessions.archive.skill" : "sessions.archive.command")}
        </summary>
        <p>{text}</p>
      </details>
    );
  }
  if (message.role === "actions" || message.role === "learned") {
    return (
      <details className="mt-original" open={index >= 0 || undefined}>
        <summary>
          {t(message.role === "actions" ? "sessions.archive.actions" : "sessions.archive.learned")}
        </summary>
        <MessageText message={{ ...message, role: "assistant" }} search={search} />
      </details>
    );
  }
  return (
    <div className={`chat-message is-${message.role}`}>
      {original ? (
        <div>{text}</div>
      ) : index < 0 ? (
        <Suspense fallback={<div>{text.slice(start, end)}</div>}>
          <ConversationText text={text.slice(start, end) + (end < text.length ? "…" : "")} />
        </Suspense>
      ) : (
        <div>
          {start > 0 && "…"}
          {text.slice(start, index)}
          <mark>{text.slice(index, index + search.length)}</mark>
          {text.slice(index + search.length, end)}
          {end < text.length && "…"}
        </div>
      )}
      {(text.includes("`") || text.includes("<") || text.includes("](")) && (
        <button className="mt-step-jump" aria-pressed={original} onClick={() => setOriginal(!original)}>
          {t(original ? "sessions.archive.formatted" : "sessions.archive.original")}
        </button>
      )}
      {!original && text.length > 1200 && (
        <button className="mt-step-jump" onClick={() => setExpanded(!expanded)}>
          {t(expanded ? "sessions.archive.less" : "sessions.archive.expand")}
        </button>
      )}
    </div>
  );
}

// Fold only a trailing sequence of assistant updates. When the reader
// selects a period, keep its last reply between the earlier and later groups.
function FoldedReplies({
  messages,
  later = false,
  showTime,
}: {
  messages: Message[];
  later?: boolean;
  showTime?: boolean;
}) {
  const zh = useLocale() === "zh-CN";
  const [expanded, setExpanded] = useState(false);
  const n = messages.length;
  return (
    <details className="chat-earlier" open={expanded} onToggle={(e) => setExpanded(e.currentTarget.open)}>
      <summary>
        {zh
          ? (later ? "此后的 " : "此前的 ") + n + " 条回复"
          : n + (later ? " later " : " earlier ") + (n === 1 ? "reply" : "replies")}
      </summary>
      {expanded && <TurnMessages messages={messages} search="" complete showTime={showTime} />}
    </details>
  );
}

export function TurnMessages({
  messages,
  search,
  complete,
  showTime,
  focusReply,
}: {
  messages: Message[];
  search: string;
  complete: boolean;
  showTime?: boolean;
  focusReply?: number;
}) {
  const zh = useLocale() === "zh-CN";
  let start = messages.length;
  if (!search && !complete) {
    while (start > 0 && messages[start - 1].role === "assistant") start--;
  }
  let focus = messages.length - 1;
  if (focusReply) {
    while (focus >= start && Date.parse(messages[focus].stamp) !== focusReply) focus--;
    if (focus < start)
      return (
        <p role="alert">
          {zh ? "所选时段的回复已变化，请重新打开会话。" : "The selected reply changed. Reopen the session."}
        </p>
      );
  }
  const render = (m: Message, i: number) => {
    const at = showTime && Date.parse(m.stamp);
    if (!at || !Number.isFinite(at)) return <MessageText key={i} message={m} search={search} />;
    return (
      <div key={i} className="review-stamped" data-role={m.role}>
        <time dateTime={m.stamp}>{formatMonthDayTime23(new Date(at), zh)}</time>
        <MessageText message={m} search={search} />
      </div>
    );
  };
  if (focus - start < 2 && !focusReply) return <>{messages.map(render)}</>;
  return (
    <>
      {messages.slice(0, start).map(render)}
      {focus > start && <FoldedReplies messages={messages.slice(start, focus)} showTime={showTime} />}
      {render(messages[focus], focus)}
      {focus + 1 < messages.length && (
        <FoldedReplies messages={messages.slice(focus + 1)} later showTime={showTime} />
      )}
    </>
  );
}
