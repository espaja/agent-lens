import { useState } from "react";
import { ChevronDown } from "lucide-react";
import { useLocale } from "../i18n/locale";
import { hasOriginal } from "../utils/originalTurn";
import { read, useAnswer, type AnswerTurn } from "./ask/data";

export function TurnSource({
  sid,
  turn,
  expanded = false,
}: {
  sid: string;
  turn: AnswerTurn;
  expanded?: boolean;
}) {
  const zh = useLocale() === "zh-CN";
  const [show, reveal] = useState(expanded);
  type Source = {
    item: { id: string; summaries?: number };
    first: number;
    intervention?: unknown;
    messages: { role: string; stamp: string; body: string; turn: number }[];
  };
  const key = new URLSearchParams({ id: sid, turn: String(turn.turnIndex), view: "turn" }).toString();
  const excerpt = useAnswer(show ? key : null, async (signal) => {
    const page = await read<Source>("conversations?" + key, signal);
    if (
      page.item.id !== sid ||
      page.first !== turn.turnIndex ||
      page.intervention ||
      page.item.summaries ||
      !hasOriginal(page, turn)
    )
      throw Error();
    return page.messages.filter((m) => m.turn === turn.turnIndex);
  });
  return (
    <div className="ask-original turn-source">
      <button className="ask-link" type="button" aria-expanded={show} onClick={() => reveal(!show)}>
        {show ? (zh ? "收起原文" : "Hide source") : zh ? "核对原文" : "Read source"}
        <ChevronDown size={14} />
      </button>
      {show &&
        (excerpt.error ? (
          <p role="status">
            {zh ? "无法核对这一轮的原文。请检查归档。" : "Could not match this turn to the source."}
          </p>
        ) : !excerpt.value ? (
          <small>{zh ? "正在核对…" : "Checking…"}</small>
        ) : (
          <div tabIndex={0}>
            {excerpt.value.map((m, i) => (
              <p key={i}>
                <b>{m.role === "assistant" ? (zh ? "助手" : "Assistant") : zh ? "你" : "You"}</b>
                {m.body}
              </p>
            ))}
          </div>
        ))}
    </div>
  );
}
