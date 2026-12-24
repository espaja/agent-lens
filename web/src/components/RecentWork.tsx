import { createContext, useContext, useEffect, useRef, useState } from "react";
import { ArrowLeft, ArrowUpRight, ChevronDown, ChevronRight, Files, History, X } from "lucide-react";
import { useLocale, type Locale } from "../i18n/locale";
import "../styles/recent-work.css";

export const ReadingLocale = createContext<Locale | null>(null);
function useReadingLocale() {
  const locale = useLocale();
  return useContext(ReadingLocale) ?? locale;
}
type Copy = Record<Locale, string>;
type Change = { text: Copy; at: number; refs: string[] };
type Item = {
  id: string;
  title: Copy;
  now: Copy;
  boundary: Copy;
  events: Change[];
  sessions: number;
  incomplete: boolean;
};
type Topic = { id: string; title: Copy; summary: Copy; items: Item[] };
type Evidence = {
  origin: number;
  at: number;
  turn: number;
  app?: string;
  sid?: string;
  archived?: boolean;
  status: string;
  question?: string;
  answer?: string;
};
export type Reading = {
  start: number;
  end: number;
  asOf: number;
  projects: Topic[];
  citedSessions: number;
  sessions: number;
  turns: number;
  failed: number;
  malformed: number;
  evidence: Record<string, Evidence>;
  later: {
    at: number;
    app: string;
    sid: string;
    turn: number;
    title: string;
    turns: number;
    reply: string;
    previous: Copy[];
  }[];
};
type OpenTurn = (id: string, turn: number) => void;
type Selection = { item: string; at: number; ref: string };
function fmt(ts: number, lang: Locale, clock = false) {
  return new Intl.DateTimeFormat(lang, {
    month: "short",
    day: "numeric",
    ...(clock ? { hour: "2-digit", minute: "2-digit", hourCycle: "h23" } : {}),
  }).format(ts * 1000);
}

function SourceDrawer({
  selection,
  data,
  close,
  choose,
  jump,
}: {
  selection: Selection;
  data: Reading;
  close: () => void;
  choose: (s: Selection) => void;
  jump?: OpenTurn;
}) {
  const lang = useReadingLocale(),
    zh = lang === "zh-CN";
  const dialog = useRef<HTMLDialogElement>(null);
  const item = data.projects.flatMap((t) => t.items).find((m) => m.id === selection.item);
  const change = item?.events.find((e) => e.at === selection.at && e.refs.includes(selection.ref));
  const record = change ? data.evidence[selection.ref] : null;
  const scroller = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = dialog.current!;
    const origin = document.activeElement;
    el.showModal();
    return () => {
      el.close();
      if (origin instanceof HTMLElement && origin.isConnected) origin.focus();
    };
  }, []);
  useEffect(() => {
    if (scroller.current) scroller.current.scrollTop = 0;
  }, [selection.ref]);
  return (
    <dialog
      ref={dialog}
      className="rw-drawer"
      aria-labelledby="rw-source-title"
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget && e.clientX < e.currentTarget.getBoundingClientRect().left)
          close();
      }}
    >
      <div className="rw-drawer-head">
        <strong id="rw-source-title">{zh ? "会话依据" : "Conversation evidence"}</strong>
        <button type="button" aria-label={zh ? "关闭" : "Close"} onClick={close}>
          <X size={18} />
        </button>
      </div>
      <div className="rw-drawer-body" ref={scroller}>
        {item && change && (
          <>
            <small>{item.title[lang]}</small>
            <h2>{change.text[lang]}</h2>
            <div className="rw-sources">
              {change.refs.map((id) => {
                const r = data.evidence[id];
                return (
                  <button
                    key={id}
                    aria-pressed={id === selection.ref}
                    onClick={() => choose({ ...selection, ref: id })}
                  >
                    {r.app || (zh ? "记录" : "Record")} · {fmt(r.at, lang, true)} ·{" "}
                    {zh ? "第 " + r.turn + " 轮" : "Turn " + r.turn}
                  </button>
                );
              })}
            </div>
          </>
        )}
        {record?.status === "ok" ? (
          <>
            <p className="rw-hint">
              {zh
                ? "本机原文节选，已过滤敏感行。省略处用 […] 标记。"
                : "Local excerpts with sensitive lines filtered. […] marks truncation."}
            </p>
            {(
              [
                ["question", zh ? "你的消息" : "Your message"],
                ["answer", record.app || "Agent"],
              ] as const
            ).map(([field, heading]) => (
              <section key={field}>
                <h3>{heading}</h3>
                <div className="rw-quote" dir="auto">
                  {record[field] ||
                    (zh ? "这一轮没有可显示的内容。" : "No available text for this turn.")}
                </div>
              </section>
            ))}
            {jump && record.sid && record.archived && (
              <button
                className="rw-link"
                onClick={() => {
                  close();
                  jump(record.sid!, record.turn);
                }}
              >
                {zh ? "前往会话归档" : "Go to archive"}
                <ArrowUpRight size={14} />
              </button>
            )}
          </>
        ) : (
          <p role="status">
            {zh
              ? "引用已变化、缺失或被过滤，无法确认这条原文。"
              : "This source changed, was filtered or is unavailable."}
          </p>
        )}
      </div>
    </dialog>
  );
}

// A session can supply turns to several items. Group only this item's cited turns.
function CitedSessions({
  item,
  data,
  choose,
}: {
  item: Item;
  data: Reading;
  choose: (s: Selection) => void;
}) {
  const lang = useReadingLocale(),
    zh = lang === "zh-CN";
  const groups = new Map<number, Map<string, Selection>>();
  for (const e of item.events) {
    for (const ref of e.refs) {
      const source = data.evidence[ref].origin;
      const group = groups.get(source) ?? new Map<string, Selection>();
      group.set(ref, { item: item.id, ref, at: e.at });
      groups.set(source, group);
    }
  }
  const rows = [...groups].map(([source, entries]) => {
    const turns = Array.from(entries.values()).sort(
      (a, b) => data.evidence[a.ref].at - data.evidence[b.ref].at,
    );
    const last = data.evidence[turns[turns.length - 1].ref];
    const app = turns.map((t) => data.evidence[t.ref].app).find(Boolean);
    const others = data.projects
      .flatMap((p) => p.items)
      .filter(
        (other) =>
          other.id !== item.id &&
          other.events.some((e) => e.refs.some((t) => data.evidence[t].origin === source)),
      );
    return { source, turns, last, app, others };
  });
  return (
    <ul className="rw-related">
      {rows
        .sort((a, b) => b.last.at - a.last.at)
        .map(({ source, turns, last, app, others }) => (
          <li key={source}>
            <div>
              <strong>{app || (zh ? "原文缺失" : "Unavailable")}</strong>{" "}
              <time>{fmt(last.at, lang, true)}</time>
              {others.length > 0 && (
                <small>
                  {zh ? "也涉及 " : "Also covers "}
                  {others.map((t) => t.title[lang]).join(zh ? "、" : ", ")}
                </small>
              )}
            </div>
            <div className="rw-byline">
              {turns.map((t) => {
                const record = data.evidence[t.ref];
                return (
                  <button key={t.ref} onClick={() => choose(t)}>
                    {zh ? "第 " + record.turn + " 轮" : "Turn " + record.turn}
                    {record.status !== "ok" && (zh ? " · 缺失" : " · Missing")}
                    <ArrowUpRight size={12} />
                  </button>
                );
              })}
            </div>
          </li>
        ))}
    </ul>
  );
}

export function RecentWork({ data, jump }: { data: Reading; jump?: OpenTurn }) {
  const lang = useReadingLocale(),
    zh = lang === "zh-CN";
  const [current, setCurrent] = useState("");
  const [opened, setOpened] = useState<Record<string, boolean>>({});
  const [source, setSource] = useState<Selection | null>(null);
  const [detail, setDetail] = useState(false);
  const [linked, setLinked] = useState<Record<string, boolean>>({});
  const [more, setMore] = useState(false);
  const topic = data.projects.find((t) => t.id === current) ?? data.projects[0];
  const mobileHeading = useRef<HTMLHeadingElement>(null);
  const selectedRow = useRef<HTMLButtonElement>(null);
  const later = data.later;
  const sessions = (n: number) => (zh ? n + " 个会话" : n + (n === 1 ? " session" : " sessions"));
  const missing = data.failed + data.malformed;
  const from = fmt(data.start, lang),
    to = fmt(data.end, lang);
  function select(id: string) {
    setCurrent(id);
    setDetail(true);
    if (window.matchMedia("(max-width:760px)").matches)
      requestAnimationFrame(() => {
        mobileHeading.current?.focus({ preventScroll: true });
        mobileHeading.current?.scrollIntoView({ block: "nearest" });
      });
  }
  function back() {
    setDetail(false);
    requestAnimationFrame(() => selectedRow.current?.focus());
  }
  return (
    <div className="rw" data-detail={detail && !!topic}>
      <div className="rw-meta">
        <span>
          {from} – {to}
        </span>
        <span>
          {zh
            ? "读取 " + sessions(data.sessions) + "，" + data.turns + " 轮"
            : "Scanned " + sessions(data.sessions) + ", " + data.turns + " turns"}
        </span>
        {topic && (
          <span>
            {zh
              ? "引用 " +
                sessions(data.citedSessions) +
                " 中的 " +
                Object.keys(data.evidence).length +
                " 轮"
              : "Cited " +
                Object.keys(data.evidence).length +
                " turns from " +
                sessions(data.citedSessions)}
          </span>
        )}
      </div>
      {missing > 0 && (
        <p role="status" className="rw-caution">
          {zh
            ? "部分记录读取不完整，请以可查到的原文为准。"
            : "Some records could not be read completely."}
        </p>
      )}
      {topic && data.asOf - data.end > 86400 && (
        <p className="rw-caution">
          {zh
            ? "上次整理于 " + to + "，后续会话未改写以下结论。"
            : "Last synthesized " + to + ". Later sessions have not changed this account."}
        </p>
      )}
      {later.length > 0 && (
        <section className="rw-later">
          <button
            className="rw-toggle"
            aria-expanded={more || !topic}
            disabled={!topic}
            onClick={() => setMore(!more)}
          >
            {topic && <ChevronRight size={15} />}
            {topic
              ? zh
                ? "整理后还有 " + sessions(later.length) + "，查看新对话"
                : "See " + sessions(later.length) + " since this summary"
              : zh
                ? "最近的会话，尚未整理"
                : "Recent sessions awaiting synthesis"}
          </button>
          {(more || !topic) &&
            later.map((s) => (
              <div className="rw-unread" key={s.sid}>
                <small>
                  {s.app} · {fmt(s.at, lang, true)}
                </small>
                <div>
                  <strong>{s.title || (zh ? "未命名会话" : "Untitled conversation")}</strong>
                  {s.previous.length > 0 && (
                    <p>
                      <small>
                        {zh ? "同一会话曾涉及 " : "Earlier in this session · "}
                        {s.previous.map((t) => t[lang]).join(zh ? "、" : ", ")}
                      </small>
                    </p>
                  )}
                  <p>
                    {s.reply
                      ? (zh ? "最近回复节选　" : "Latest reply · ") + s.reply
                      : zh
                        ? "暂无可显示的回复"
                        : "No visible reply yet"}
                  </p>
                </div>
              </div>
            ))}
        </section>
      )}
      {!topic && !later.length && (
        <p className="rw-blank">
          {zh ? "近七天没有可读的会话。" : "No readable sessions in the past seven days."}
        </p>
      )}
      {topic && (
        <div className="rw-layout">
          <nav className="rw-index" aria-label={zh ? "近期工作" : "Recent work"}>
            {data.projects.map((t) => (
              <button
                key={t.id}
                className="rw-topic"
                data-topic={t.id}
                ref={topic.id === t.id ? selectedRow : undefined}
                onClick={() => select(t.id)}
                aria-pressed={topic.id === t.id}
              >
                <span className="rw-topic-first">
                  <strong>{t.title[lang]}</strong>
                  <ChevronRight size={16} />
                </span>
                <span>{t.summary[lang]}</span>
              </button>
            ))}
          </nav>
          <article className="rw-paper" aria-labelledby="rw-title" key={topic.id}>
            <button className="rw-back" onClick={back}>
              <ArrowLeft size={14} />
              {zh ? "全部工作" : "All work"}
            </button>
            <header>
              <h2 tabIndex={-1} ref={mobileHeading} id="rw-title">
                {topic.title[lang]}
              </h2>
              <time>
                {zh ? "更新于 " : "Updated "}
                {fmt(Math.max(...topic.items.flatMap((m) => m.events.map((e) => e.at))), lang, true)}
              </time>
            </header>
            {topic.items.map((m) => {
              const open = opened[m.id] ?? topic.items.length === 1;
              const last = m.events[m.events.length - 1];
              return (
                <section key={m.id} className="rw-item" data-item={m.id}>
                  <h3>{m.title[lang]}</h3>
                  <p>{m.now[lang]}</p>
                  <p className="rw-limit">
                    <span>{zh ? "仍待确认" : "Unconfirmed"}</span>
                    {m.boundary[lang]}
                  </p>
                  {m.incomplete && (
                    <p className="rw-caution" role="status">
                      {zh
                        ? "部分原文已变化或缺失，这段为上次整理的内容。"
                        : "Some citations changed or are missing. Showing the previous summary."}
                    </p>
                  )}
                  <div className="rw-actions">
                    <button
                      className="rw-toggle"
                      aria-expanded={open}
                      aria-controls={"rw-log-" + m.id}
                      onClick={() => setOpened((o) => ({ ...o, [m.id]: !open }))}
                    >
                      <History size={14} />
                      {open ? (zh ? "收起经过" : "Hide history") : zh ? "查看经过" : "History"}
                      <ChevronDown size={13} />
                    </button>
                    <button
                      className="rw-cite"
                      onClick={() =>
                        setSource({ item: m.id, at: last.at, ref: last.refs[last.refs.length - 1] })
                      }
                    >
                      <Files size={14} />
                      {zh ? "最近原文" : "Latest source"}
                    </button>
                    <button
                      className="rw-linked"
                      aria-expanded={!!linked[m.id]}
                      aria-controls={"rw-linked-" + m.id}
                      onClick={() => setLinked((v) => ({ ...v, [m.id]: !v[m.id] }))}
                    >
                      {sessions(m.sessions)}
                      <ChevronDown size={13} />
                    </button>
                  </div>
                  <div id={"rw-linked-" + m.id} hidden={!linked[m.id]}>
                    {linked[m.id] && <CitedSessions item={m} data={data} choose={setSource} />}
                  </div>
                  <ol id={"rw-log-" + m.id} className="rw-log" hidden={!open}>
                    {m.events.map((e) => (
                      <li key={e.refs.join(",") + e.text.en}>
                        <time>{fmt(e.at, lang, true)}</time>
                        <div>
                          <p>{e.text[lang]}</p>
                          <div className="rw-byline">
                            {e.refs.map((k) => {
                              const ref = data.evidence[k];
                              return (
                                <button
                                  key={k}
                                  data-cite={k}
                                  onClick={() => setSource({ item: m.id, at: e.at, ref: k })}
                                >
                                  {ref.status === "ok" ? ref.app : zh ? "缺少原文" : "Unavailable"} ·{" "}
                                  {zh ? "第 " + ref.turn + " 轮" : "Turn " + ref.turn}
                                  <ArrowUpRight size={12} />
                                </button>
                              );
                            })}
                          </div>
                        </div>
                      </li>
                    ))}
                  </ol>
                </section>
              );
            })}
          </article>
        </div>
      )}
      {source && (
        <SourceDrawer
          selection={source}
          data={data}
          close={() => setSource(null)}
          choose={setSource}
          jump={jump}
        />
      )}
    </div>
  );
}

export function LiveRecent({ tick, jump }: { tick: number; jump: OpenTurn }) {
  const zh = useLocale() === "zh-CN";
  const [result, setResult] = useState<Reading | null>(null);
  const [error, setError] = useState(false);
  const [reading, setReading] = useState(false);
  useEffect(() => {
    setReading(true);
    const controller = new AbortController();
    fetch("/api/recent-work", { signal: controller.signal, cache: "no-store" })
      .then((r) => {
        if (!r.ok) throw Error("read");
        return r.json();
      })
      .then((d) => {
        if (!controller.signal.aborted) {
          setResult(d);
          setError(false);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      })
      .finally(() => {
        if (!controller.signal.aborted) setReading(false);
      });
    return () => controller.abort();
  }, [tick]);
  return (
    <>
      {reading && result && (
        <span role="status" className="rw-hint">
          {zh ? "正在重新核对来源…" : "Rechecking sources…"}
        </span>
      )}
      {error && (
        <p role="alert" className="rw-caution">
          {zh
            ? "工作还原读取失败。可以重试或查看活动记录。"
            : "Could not read recent work. Retry or see activity."}
        </p>
      )}
      {result ? (
        <RecentWork data={result} jump={jump} />
      ) : (
        !error && (
          <p role="status" className="rw-blank">
            {zh ? "正在核对本机会话…" : "Checking local conversations…"}
          </p>
        )
      )}
    </>
  );
}
