import { Component, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { Locale } from "../i18n/locale";
import { validatedLayouts, cueLabels, type Annotation, type ReadingLayout } from "../utils/readingLayout";
import { formatClock23, formatMonthDay, formatMonthDayTime23 } from "../utils/timeLabels";
import { useReadingLocale, type Item, type OpenTurn, type Reading } from "./RecentWork";
import Surface from "./ReadingSurface";

type Reader = { data: Reading; jump?: OpenTurn };
type Open = (ref: string, from: HTMLElement) => void;
function date(ts: number, locale: Locale, clock = false) {
  const d = new Date(ts * 1000);
  const zh = locale === "zh-CN";
  return clock ? formatMonthDayTime23(d, zh) : formatMonthDay(d, zh);
}
function formatClockTime(at: number) {
  return formatClock23(new Date(at * 1000));
}

class SafeReading extends Component<{ fallback: ReactNode; children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

function Citation({
  token,
  data,
  open,
  label,
  children,
}: {
  token: string;
  data: Reading;
  open?: Open;
  label?: string;
  children?: string;
}) {
  const locale = useReadingLocale();
  const r = data.evidence[token];
  const zh = locale === "zh-CN";
  if (!r?.sid || r.status !== "ok")
    return children ?? <span className="story-unavailable">{zh ? "原文待核对" : "Source unavailable"}</span>;
  const caption = r.app + " · " + (zh ? "第 " + r.turn + " 轮" : "Turn " + r.turn);
  const stamp = date(r.at, locale, true);
  if (!open) {
    // Snapshots are intentionally offline. Only expand this one cited excerpt in place.
    if (children) return children;
    return (
      <details className="story-excerpt">
        <summary>
          {caption} · {stamp}
        </summary>
        {r.question && (
          <p dir="auto">
            <b>{zh ? "你" : "You"}</b>
            {r.question}
          </p>
        )}
        {r.answer && (
          <p dir="auto">
            <b>{r.app}</b>
            {r.answer}
          </p>
        )}
      </details>
    );
  }
  if (!data.revision) return children ?? null;
  const query = new URLSearchParams({
    session: r.sid,
    ref: token,
    revision: data.revision,
    turn: String(r.turn),
    lang: locale,
  });
  const purpose = (zh ? "打开完整会话 " : "Open full conversation ") + caption + " · " + stamp;
  return (
    <a
      href={"/sessions?" + query}
      className={children ? "story-sentence" : "story-cite"}
      data-cite={token}
      title={purpose}
      aria-label={children ? children + " · " + purpose : purpose}
      onClick={(event) => {
        if (
          event.defaultPrevented ||
          event.ctrlKey ||
          event.metaKey ||
          event.altKey ||
          event.shiftKey ||
          event.button !== 0
        )
          return;
        event.preventDefault();
        open(token, event.currentTarget);
      }}
    >
      {children ?? label ?? caption}
      <ArrowUpRight size={12} aria-hidden="true" />
    </a>
  );
}
function Work({
  item,
  data,
  open,
  layout,
  chronological,
}: {
  item: Item;
  data: Reading;
  open?: Open;
  layout?: ReadingLayout;
  chronological: boolean;
}) {
  const locale = useReadingLocale();
  const zh = locale === "zh-CN";
  const [sessions, setSessions] = useState(false);
  const bySource = new Map<number, Set<string>>();
  for (const event of item.events)
    for (const token of event.refs) {
      const origin = data.evidence[token].origin;
      const group = bySource.get(origin) ?? new Set<string>();
      group.add(token);
      bySource.set(origin, group);
    }
  const fields = useMemo(
    () =>
      ({
        now: item.now[locale],
        boundary: item.boundary[locale],
        ...Object.fromEntries(item.events.map((e, i) => ["event" + i, e.text[locale]])),
      }) as Record<string, string>,
    [item, locale],
  );
  function renderFact(slot: string, value: string, note?: Annotation) {
    const event = slot.startsWith("event") ? item.events[Number(slot.slice(5))] : null;
    const cue = note?.cue ? cueLabels[note.cue][locale] : undefined;
    const marks = note?.marks?.[locale];
    let body: ReactNode = value;
    if (event && open) {
      const primary = event.refs[event.refs.length - 1];
      body = (
        <Citation token={primary} data={data} open={open}>
          {value}
        </Citation>
      );
    } else if (marks && value === item.now[locale] && open) {
      const text = Array.from(value);
      const segments: ReactNode[] = [];
      let last = 0;
      marks.forEach(({ start, end, event, source }) => {
        segments.push(text.slice(last, start).join(""));
        segments.push(
          <Citation key={start} data={data} open={open} token={item.events[event].refs[source]}>
            {text.slice(start, end).join("")}
          </Citation>,
        );
        last = end;
      });
      body = (
        <>
          {segments}
          {text.slice(last).join("")}
        </>
      );
    }
    const secondary = event ? (open ? event.refs.slice(0, -1) : event.refs) : [];
    // A pair of records on the same day often establishes which change came
    // first. Show both clock times without implying continuous work between them.
    const sameDay =
      event &&
      open &&
      cue &&
      secondary.length > 0 &&
      secondary.length <= 2 &&
      secondary.every(
        (token) =>
          new Date(data.evidence[token].at * 1000).toDateString() ===
          new Date(event.at * 1000).toDateString(),
      );
    const clock = (at: number) => formatClockTime(at);
    return (
      <div data-fact={slot} key={slot} className={"story-fact " + (event ? "story-event" : "story-" + slot)}>
        {event ? (
          <div className="story-when">
            {cue && <span className="story-cue">{cue}</span>}
            {sameDay ? (
              <span className="story-clocks">
                {date(event.at, locale)}
                {secondary.map((token) => (
                  <span key={token}>
                    <Citation token={token} data={data} open={open} label={clock(data.evidence[token].at)} />{" "}
                    ·
                  </span>
                ))}
                <time dateTime={new Date(event.at * 1000).toISOString()}>{clock(event.at)}</time>
              </span>
            ) : (
              <time dateTime={new Date(event.at * 1000).toISOString()}>{date(event.at, locale, !!cue)}</time>
            )}
          </div>
        ) : (
          <span className={cue ? "story-cue" : "story-kind"}>
            {cue || (slot === "boundary" ? (zh ? "仍待确认" : "Unconfirmed") : zh ? "当前进展" : "Progress")}
          </span>
        )}
        <p>{body}</p>
        {!sameDay && secondary.length > 0 && (
          <div className="story-refs">
            {open && <span>{zh ? "另见" : "Also"}</span>}
            {secondary.map((token) => (
              <Citation
                key={token}
                token={token}
                open={open}
                data={data}
                label={date(data.evidence[token].at, locale, true)}
              />
            ))}
          </div>
        )}
      </div>
    );
  }
  const history = (
    <div className="story-Timeline">
      {item.events.map((_, i) => (
        <div className="story-child" key={i}>
          {renderFact("event" + i, fields["event" + i])}
        </div>
      ))}
    </div>
  );
  const plain = (
    <div className="story-Stack" data-reading-renderer="text">
      {renderFact("now", fields.now)}
      {renderFact("boundary", fields.boundary)}
      <details className="story-fold">
        <summary>{zh ? "查看经过" : "How it unfolded"}</summary>
        {history}
      </details>
    </div>
  );
  return (
    <section className="story-work" data-item={item.id}>
      <header>
        <h3 tabIndex={-1}>{item.title[locale]}</h3>
        {open && (
          <div className="story-actions">
            <button
              className="story-sessions"
              aria-expanded={sessions}
              aria-controls={"origins-" + item.id}
              onClick={() => setSessions(!sessions)}
            >
              {zh
                ? item.sessions + " 个会话"
                : item.sessions + (item.sessions === 1 ? " session" : " sessions")}
              <ChevronDown size={13} />
            </button>
          </div>
        )}
      </header>
      {item.incomplete && (
        <p className="story-unavailable" role="status">
          {zh
            ? "部分原文已变化或缺失，以下保留的是上次整理。"
            : "Some sources changed or are missing. Showing the previous summary."}
        </p>
      )}
      <div id={"origins-" + item.id} hidden={!sessions}>
        {sessions && (
          <ul className="story-origins">
            {[...bySource.entries()].map(([origin, group]) => {
              const keys = [...group],
                last = data.evidence[keys[keys.length - 1]];
              return (
                <li key={origin}>
                  <span>
                    {last.app || (zh ? "原文缺失" : "Source unavailable")} · {date(last.at, locale, true)}
                  </span>
                  <div>
                    {keys.map((k) => (
                      <Citation
                        key={k}
                        token={k}
                        open={open}
                        data={data}
                        label={zh ? "第 " + data.evidence[k].turn + " 轮" : "Turn " + data.evidence[k].turn}
                      />
                    ))}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
      {chronological ? (
        <>
          {history}
          {renderFact("now", fields.now)}
          {renderFact("boundary", fields.boundary)}
        </>
      ) : !layout || item.incomplete ? (
        plain
      ) : (
        <SafeReading key={data.revision} fallback={plain}>
          <Surface layout={layout} fields={fields} renderFact={renderFact} />
        </SafeReading>
      )}
    </section>
  );
}

export default function ReadingStory({ data, jump }: Reader) {
  const locale = useReadingLocale();
  const zh = locale === "zh-CN";
  const root = useRef<HTMLDivElement>(null);
  const prior = window.history.state?.readingPosition;
  const [timeOrder, setTimeOrder] = useState<string[]>(() =>
    prior?.revision === data.revision && Array.isArray(prior?.timeOrder) ? prior.timeOrder : [],
  );
  const items = useMemo(() => data.projects.flatMap((g) => g.items), [data.projects]);
  const pending = data.projects.flatMap((group) => group.items
    .filter(item => item.boundary[locale].trim())
    .map(item => ({ group, item })));
  const [project, setProject] = useState("");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState<number>(() => prior?.later && prior.revision === data.revision && Number.isSafeInteger(prior.limit) ? Math.max(6,prior.limit) : 6);
  const groupFilter = data.projects.some(g => g.id === project) ? project : "";
  const later = useMemo(() => {
    const word = query.trim().toLowerCase();
    return !word ? data.later : data.later.filter(s =>
      [s.app, s.title, s.reply, ...s.previous.flatMap(p => [p.en, p["zh-CN"]])]
        .some(value => value?.toLowerCase().includes(word)));
  }, [data.later, query]);
  const layouts = useMemo(() => validatedLayouts(data.layouts ?? [], items), [items, data.layouts]);
  const restored = useRef(false);
  function focusChapter(id: string) {
    const heading = document.getElementById(id);
    if (!heading || !root.current?.contains(heading)) return;
    heading.focus({ preventScroll: true });
    heading.scrollIntoView({ block: "start" });
  }
  useLayoutEffect(() => {
    const container = root.current?.closest<HTMLElement>(".bh-stage, .rw-local main");
    if (!container || restored.current) return;
    const fragment = window.location.hash.slice(1);
    const hasPosition = !!(prior && data.revision && prior.revision === data.revision);
    if (!hasPosition && !fragment.startsWith("story-")) return;
    // The text fallback and the final A2UI tree can have different heights.
    // Restore only once, after the last pending surface has mounted.
    const restore = () => {
      if (container.querySelector("[data-layout-pending]")) return;
      // A2UI resolves data bindings after constructing its children. An empty
      // first render doesn't mean the cited sentence disappeared.
      for (const surface of container.querySelectorAll('[data-reading-renderer="a2ui-1.0"]')) {
        if (!surface.querySelector(".story-now p")?.textContent) return;
      }
      if (!hasPosition) {
        focusChapter(fragment);
        restored.current = true;
        observer.disconnect();
        return;
      }
      if (prior.later) {
        const trigger = [...container.querySelectorAll<HTMLElement>("[data-later-turn]")].find(
          el => el.dataset.laterTurn === prior.later,
        );
        if (trigger) {
          trigger.closest("details")!.open = true;
          container.scrollTop = prior.scroll;
          trigger.focus({ preventScroll: true });
          trigger.scrollIntoView({ block: "nearest" });
        }
        restored.current = true;
        observer.disconnect();
        return;
      }
      const item = Array.from(container.querySelectorAll<HTMLElement>("[data-item]")).find(
        (s) => s.dataset.item === prior.item,
      );
      if (!item) {
        observer.disconnect();
        return;
      }
      if (prior.sessions && item.querySelector('[aria-expanded="false"].story-sessions')) {
        item.querySelector<HTMLButtonElement>(".story-sessions")?.click();
        return;
      }
      const source = [...item.querySelectorAll<HTMLElement>("[data-cite]")].find(
        (b) =>
          b.dataset.cite === prior.token &&
          !!b.closest(".story-origins") === prior.sessions &&
          b.closest<HTMLElement>("[data-fact]")?.dataset.fact === prior.fact,
      );
      if (!source) {
        // If a source went stale, restore the item without linking to another turn.
        item.scrollIntoView({ block: "nearest" });
        observer.disconnect();
        return;
      }
      if (prior.fold)
        item.querySelectorAll("details").forEach((fold) => {
          if (fold.contains(source)) fold.open = true;
        });
      container.scrollTop = prior.scroll;
      source.focus({ preventScroll: true });
      source.scrollIntoView({ block: "nearest" });
      restored.current = true;
      observer.disconnect();
    };
    const observer = new MutationObserver(restore);
    observer.observe(container, { childList: true, characterData: true, subtree: true });
    restore();
    return () => observer.disconnect();
  }, [data.revision, prior]);
  function open(token: string, from: HTMLElement) {
    const evidence = data.evidence[token];
    if (!jump || !evidence.sid || evidence.status !== "ok" || !data.revision) return;
    const item = from.closest<HTMLElement>("[data-item]");
    const readingPosition = {
      revision: data.revision,
      timeOrder,
      token,
      item: item?.dataset.item,
      fold: !!from.closest("details"),
      fact: from.closest<HTMLElement>("[data-fact]")?.dataset.fact,
      sessions: !!from.closest(".story-origins"),
      scroll: from.closest(".bh-stage")?.scrollTop ?? 0,
    };
    window.history.replaceState({ ...window.history.state, readingPosition }, "");
    jump(evidence.sid, evidence.turn, { ref: token, revision: data.revision });
  }

  const missing = data.failed || data.malformed || items.some((item) => item.incomplete);
  return (
    <div className="story" ref={root}>
      <div className="story-dateline">
        <span>
          {date(data.start, locale)} – {date(data.end, locale, true)}
        </span>
        <span>{zh ? items.length + " 件工作" : items.length + " work items"}</span>
        {items.length > 0 && (
          <span>
            {zh ? "来自 " + data.citedSessions + " 个会话" : "From " + data.citedSessions + " sessions"}
          </span>
        )}
      </div>
      {!items.length && !data.later.length && (
        <p className="rw-blank">
          {zh ? "近七天没有可读的会话。" : "No readable sessions in the past seven days."}
        </p>
      )}
      {!!missing && (
        <p role="status" className="story-unavailable">
          {zh ? "有些记录无法完整读取。" : "Some records could not be read completely."}
        </p>
      )}
      {(data.layoutUnavailable || (items.length > 0 && data.layouts && layouts.size !== items.length)) && (
        <p className="story-unavailable" role="status">
          {zh ? "部分编排与当前内容不符，已用文字显示。" : "Some layouts no longer match. Using text."}
        </p>
      )}
      {items.length > 0 && data.asOf - data.end > 86400 && (
        <p className="story-unavailable">
          {zh
            ? "下文保留上次整理的结论，之后的记录单独列出。"
            : "Later activity is separate from this earlier summary."}
        </p>
      )}
      {pending.length > 0 && <details className="story-review">
        <summary>{zh ? "还有哪些事待确认？" : "What still needs checking?"} <span>{pending.length}</span></summary>
        {data.projects.length > 1 && <div role="group" aria-label={zh ? "按项目查看" : "Filter by project"}>
          <button aria-pressed={!groupFilter} onClick={() => setProject("")}>{zh ? "全部" : "All"}</button>
          {data.projects.filter(g => pending.some(row => row.group === g)).map(g => (
            <button key={g.id} aria-pressed={groupFilter === g.id} onClick={() => setProject(g.id)}>{g.title[locale]}</button>
          ))}
        </div>}
        {pending.filter(row => !groupFilter || row.group.id === groupFilter).map(({group, item}) => (
          <button key={item.id} className="story-check" onClick={() => {
            const work = [...(root.current?.querySelectorAll<HTMLElement>("[data-item]") ?? [])]
              .find(el => el.dataset.item === item.id);
            work?.querySelector("h3")?.focus({preventScroll:true});
            work?.scrollIntoView({block:"start"});
          }}>
            <span><small>{group.title[locale]}</small> {item.title[locale]}</span>
            <span>{item.boundary[locale]}</span>
            <ArrowUpRight size={14} aria-hidden="true"/>
          </button>
        ))}
      </details>}
      {data.later.length > 0 && (
        <details className="story-later" open={!items.length || undefined}>
          <summary>
            {!items.length
              ? zh
                ? "最近的会话，尚未整理"
                : "Recent sessions awaiting synthesis"
              : zh
                ? "整理后新增 " + data.later.length + " 个会话，尚未归入事项"
                : data.later.length + " later sessions, not yet grouped"}
          </summary>
          {data.later.length > 6 && <label className="story-search">
            <input type="search" placeholder={zh ? "筛选标题、回复或之前的工作" : "Filter by title, reply or earlier work"}
              aria-label={zh ? "筛选新会话" : "Filter later sessions"} value={query}
              onChange={e => { setQuery(e.target.value); setLimit(6); }}/>
            <span role="status">{later.length} / {data.later.length}</span>
          </label>}
          {later.slice(0,limit).map((s) => (
            <section key={s.sid}>
              <header>
                <strong>{s.title || s.app}</strong>
                {jump && s.sid && s.turn > 0 && <button data-later-turn={s.sid+"#"+s.turn} onClick={event => {
                  if (data.revision) {
                    const readingPosition = { revision:data.revision, timeOrder, later:event.currentTarget.dataset.laterTurn,
                      limit:Math.max(6, data.later.indexOf(s)+1), scroll:event.currentTarget.closest(".bh-stage")?.scrollTop ?? 0 };
                    window.history.replaceState({ ...window.history.state, readingPosition }, "");
                  }
                  jump(s.sid, s.turn);
                }}>
                  {zh ? "打开第 "+s.turn+" 轮" : "Open turn "+s.turn} <ArrowUpRight size={12} aria-hidden="true"/>
                </button>}
              </header>
              <small>{s.app} · {date(s.at, locale, true)}</small>
              <p>{s.reply || (zh ? "暂无可显示的回复" : "No visible reply yet")}</p>
              {s.previous.length > 0 && (
                <small>
                  {zh ? "这段会话曾涉及 " : "Earlier in this conversation · "}
                  {s.previous.map((p) => p[locale]).join(" · ")}
                </small>
              )}
            </section>
          ))}
          {later.length > limit && <button className="wb-btn-ghost" onClick={() => setLimit(value => value+12)}>
            {zh ? "继续查看 · 还有 "+(later.length-limit)+" 个" : "Show more · "+(later.length-limit)+" left"}
          </button>}
          {!later.length && <p role="status">{zh ? "新会话的摘要中没有匹配内容。" : "No match in the later session excerpts."}</p>}
        </details>
      )}
      {items.length > 0 && (
        <nav className="story-toc" aria-label={zh ? "跳到工作" : "Jump to work"}>
          {data.projects.map((g) => (
            <button
              key={g.id}
              onClick={() => {
                const id = "story-" + g.id;
                if (jump) {
                  window.history.replaceState(
                    { ...window.history.state, readingPosition: undefined },
                    "",
                    "#" + id,
                  );
                }
                focusChapter(id);
              }}
            >
              {g.title[locale]}
            </button>
          ))}
        </nav>
      )}
      {data.projects.map((group) => {
        const time = timeOrder.includes(group.id);
        return (
          <article key={group.id} className="story-chapter">
            <header>
              <h2 id={"story-" + group.id} tabIndex={-1}>
                {group.title[locale]}
              </h2>
              <button
                aria-pressed={time}
                onClick={() =>
                  setTimeOrder((list) => (time ? list.filter((k) => k !== group.id) : [...list, group.id]))
                }
              >
                {time ? (zh ? "看进展" : "Progress") : zh ? "按时间读" : "Timeline"}
              </button>
            </header>
            <p className="story-lede">{group.summary[locale]}</p>
            {group.items.map((item) => (
              <Work
                key={item.id}
                item={item}
                data={data}
                open={jump ? open : undefined}
                layout={layouts.get(item.id)}
                chronological={time}
              />
            ))}
          </article>
        );
      })}
    </div>
  );
}
