import { useState } from "react";
import { ArrowRight, Search, ChevronRight } from "lucide-react";
import { useLocale } from "../../i18n/locale";
import { read, useAnswer, concise, type SessionRef } from "./data";
import { formatClock23, formatMonthDayTime23, names } from "../../utils/timeLabels";
import { WorkbenchActions, type Browse } from "./WorkbenchActions";
import { readUrlMockState } from "../../api/client";
import { consumeBootFetch, hasUrlMockStateParam } from "../../api/bootFetch";

type Recent = { sessions: (SessionRef & { activity?: { state: string; failures?: number } | null })[] };
type Archive = { items: { id: string; title: string; app: string; updated: number }[] };

export function SessionChooser({
  onChoose,
  expanded = false,
  onBrowse,
}: {
  onChoose: (value: SessionRef) => void;
  expanded?: boolean;
  onBrowse?: Browse;
}) {
  const zh = useLocale() === "zh-CN";
  const [showSearch, setMore] = useState(false);
  const more = expanded || showSearch;
  const [limit, extend] = useState(5);
  const [draft, setDraft] = useState("");
  const [query, search] = useState("");
  const sample = readUrlMockState();
  const recent = useAnswer("recent", async (signal) => {
    if (onBrowse && !sample && !hasUrlMockStateParam()) {
      const initial = await consumeBootFetch<Recent>("/api/activity?view=picker", signal);
      if (Array.isArray(initial?.sessions)) return initial;
    }
    return read<Recent>(sample ? "snapshot" : "activity?view=picker", signal);
  });
  const fromArchive = !sample && (recent.error || recent.value?.sessions?.length === 0);
  const history = useAnswer((more || fromArchive) && !sample ? "archive:" + query : null, (signal) =>
    read<Archive>(
      "conversations?" + new URLSearchParams({ q: query, app: "", system: "0", offset: "0" }),
      signal,
    ),
  );
  const choices = new Map<string, Recent["sessions"][number]>();
  for (const s of recent.value?.sessions ?? []) {
    if (
      !query ||
      [s.title, s.id, s.sourceApp, s.workspaceLabel].join(" ").toLowerCase().includes(query.toLowerCase())
    )
      choices.set(s.id, s);
  }
  if (more || fromArchive)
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
  const today = new Date().toDateString();
  function recentTime(iso: string) {
    const date = new Date(iso);
    return date.toDateString() === today ? formatClock23(date) : formatMonthDayTime23(date, zh);
  }
  const rows = [...choices.values()].slice(0, more ? limit : onBrowse ? 6 : 3);
  const recentSessions = recent.value?.sessions ?? [];
  // Match Activity's priority order, counting sessions, never tool events.
  const issues = recentSessions.filter((s) =>
    ["failure", "interrupted"].includes(s.activity?.state ?? ""),
  ).length;
  const earlierErrors = recentSessions.filter((s) => s.activity?.failures).length;
  return (
    <>
      {onBrowse && (
        <WorkbenchActions
          sample={!!sample || hasUrlMockStateParam()}
          ready={!!recent.value || !!recent.error}
          onBrowse={onBrowse}
          issueCount={issues || earlierErrors}
          filter={issues ? "issues" : earlierErrors ? "history" : undefined}
        />
      )}
      <section className="ask-picker" aria-label={zh ? "选择会话" : "Choose a session"}>
        <div className="ask-between">
          <h2>
            {expanded
              ? zh
                ? "你指的是哪次会话？"
                : "Which session did you mean?"
              : fromArchive && rows.length
                ? zh
                  ? "最近归档的会话"
                  : "Recent archived sessions"
                : zh
                  ? "最近的会话"
                  : "Recent sessions"}
          </h2>
          {!onBrowse && !expanded && (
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
          <button
            className="ask-choice"
            type="button"
            key={s.id}
            onClick={() =>
              onChoose({ id: s.id, title: s.title, sourceApp: s.sourceApp, workspaceLabel: s.workspaceLabel })
            }
          >
            <span>
              <strong>
                {concise(
                  s.title?.replace(/^\[(Codex|Claude|Antigravity|Pi)\]\s*/i, (prefix, app: string) =>
                    app.toLowerCase() === s.sourceApp?.toLowerCase() ? "" : prefix,
                  ) || s.id,
                  92,
                )}
              </strong>
              <small title={s.workspaceLabel}>
                {s.activity?.state === "failure" && <b>{zh ? "最后一步报错" : "Last step failed"} · </b>}
                {s.activity?.state === "interrupted" && <b>{zh ? "已中断" : "Interrupted"} · </b>}
                {[
                  names[s.sourceApp ?? ""] ?? s.sourceApp,
                  !more && s.workspaceLabel?.includes("/")
                    ? s.workspaceLabel.split("/").filter(Boolean).at(-1)
                    : s.workspaceLabel,
                  more && s.id.split(":").at(-1)?.slice(0, 8),
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </small>
            </span>
            <time dateTime={s.lastModifiedIso}>
              {s.lastModifiedIso && Number.isFinite(Date.parse(s.lastModifiedIso))
                ? recentTime(s.lastModifiedIso)
                : "—"}
            </time>
            <ArrowRight size={15} />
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
            {!recent.value || ((more || fromArchive) && !sample && !history.value)
              ? zh
                ? "正在查找…"
                : "Looking for sessions…"
              : !query
                ? zh
                  ? "暂时没有可显示的会话。记录新的对话后，可以在这里回看。"
                  : "No sessions to show yet. New local conversations will appear here."
                : zh
                  ? "没有匹配的本地会话。可以换个词，或在问题中贴出会话 ID。"
                  : "No local match. Try other words or include the session ID in your question."}
          </p>
        )}
      </section>
    </>
  );
}
