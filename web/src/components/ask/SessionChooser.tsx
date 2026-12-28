import { useState } from "react";
import { ArrowUpRight, Search, ChevronRight } from "lucide-react";
import { useLocale } from "../../i18n/locale";
import { read, useAnswer, concise, timeAt, type SessionRef } from "./data";
import { readUrlMockState } from "../../api/client";

type Recent = { sessions: SessionRef[] };
type Archive = { items: { id: string; title: string; app: string; updated: number }[] };

export function SessionChooser({
  onChoose,
  expanded = false,
}: {
  onChoose: (value: SessionRef) => void;
  expanded?: boolean;
}) {
  const zh = useLocale() === "zh-CN";
  const [showSearch, setMore] = useState(false);
  const more = expanded || showSearch;
  const [limit, extend] = useState(5);
  const [draft, setDraft] = useState("");
  const [query, search] = useState("");
  const sample = readUrlMockState();
  const recent = useAnswer("recent", (signal) => read<Recent>(sample ? "snapshot" : "activity", signal));
  const history = useAnswer(more && !sample ? "archive:" + query : null, (signal) =>
    read<Archive>(
      "conversations?" + new URLSearchParams({ q: query, app: "", system: "0", offset: "0" }),
      signal,
    ),
  );
  const choices = new Map<string, SessionRef>();
  for (const s of recent.value?.sessions ?? []) {
    if (
      !query ||
      [s.title, s.id, s.sourceApp, s.workspaceLabel].join(" ").toLowerCase().includes(query.toLowerCase())
    )
      choices.set(s.id, s);
  }
  if (more)
    for (const s of history.value?.items ?? []) {
      if (!choices.has(s.id))
        choices.set(s.id, {
          ...s,
          sourceApp: s.app,
          lastModifiedIso: s.updated
            ? new Date(s.updated < 1e11 ? s.updated * 1000 : s.updated).toISOString()
            : undefined,
        });
    }
  const rows = [...choices.values()].slice(0, more ? limit : 3);
  return (
    <section className="ask-picker" aria-label={zh ? "选择会话" : "Choose a session"}>
      <div className="ask-between">
        <h2>
          {expanded
            ? zh
              ? "你指的是哪次会话？"
              : "Which session did you mean?"
            : zh
              ? "最近的会话"
              : "Recent sessions"}
        </h2>
        {!expanded && (
          <button
            type="button"
            className="ask-link"
            aria-expanded={more}
            onClick={() => {
              setMore(!more);
              search("");
              setDraft("");
              extend(5);
            }}
          >
            {more ? (zh ? "收起" : "Show less") : zh ? "查找更多" : "Find more"}
            <ChevronRight size={14} />
          </button>
        )}
      </div>
      {more && (
        <form
          className="ask-search"
          onSubmit={(e) => {
            e.preventDefault();
            search(draft.trim());
            extend(5);
          }}
        >
          <Search size={16} />
          <input
            aria-label={zh ? "查找会话" : "Find a session"}
            placeholder={zh ? "搜索标题、项目名或会话 ID" : "Search titles, projects or session IDs"}
            value={draft}
            maxLength={120}
            onChange={(e) => {
              setDraft(e.target.value);
              if (!e.target.value) {
                search("");
                extend(5);
              }
            }}
          />
          <button>{zh ? "查找" : "Find"}</button>
        </form>
      )}
      {rows.map((s) => (
        <button className="ask-choice" type="button" key={s.id} onClick={() => onChoose(s)}>
          <span>
            <strong>{concise(s.title || s.id, 92)}</strong>
            <small>
              {[s.sourceApp, s.workspaceLabel, s.id.split(":").at(-1)?.slice(0, 8)]
                .filter(Boolean)
                .join(" · ")}
            </small>
          </span>
          <time>{timeAt(s.lastModifiedIso, true)}</time>
          <ArrowUpRight size={15} />
        </button>
      ))}
      {more && rows.length < choices.size && (
        <button type="button" className="ask-link" onClick={() => extend((n) => n + 10)}>
          {zh ? "显示更多会话" : "Show more sessions"}
          <ChevronRight size={14} />
        </button>
      )}
      {!!(recent.error || history.error) && (
        <button type="button" className="ask-link" onClick={recent.error ? recent.retry : history.retry}>
          {zh ? "部分会话未能读取，重试" : "Some sessions could not be read. Retry"}
        </button>
      )}
      {!rows.length && !recent.error && !history.error && (
        <p role="status">
          {!recent.value || (more && !sample && !history.value)
            ? zh
              ? "正在查找…"
              : "Looking for sessions…"
            : zh
              ? "没有匹配的本地会话。可以换个词，或在问题中贴出会话 ID。"
              : "No local match. Try other words or include the session ID in your question."}
        </p>
      )}
    </section>
  );
}
