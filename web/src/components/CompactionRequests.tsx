import { ChevronLeft, ChevronRight, Copy, Search, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useLocale } from "../i18n/locale";
import { useAnswer } from "./ask/data";
import { readTurn } from "./sessionReviewData";
import { evidence, present, verifyVisibleText, type CheckedRequest, type Point } from "./compactionData";
import { MatchedReplies } from "./MatchedReplies";

function RequestText({
  sid,
  request,
  search,
  difference,
}: {
  sid: string;
  request: CheckedRequest;
  search: string;
  difference?: [number, number];
}) {
  const zh = useLocale() === "zh-CN";
  const [copied, setCopied] = useState<"yes" | "failed">();
  const { row, promptTail, unindexed } = request;
  const original = useAnswer(
    unindexed ? JSON.stringify([sid, row.turn, unindexed]) : null,
    async (signal) => {
      const messages = await readTurn(sid, row.turn, signal, row);
      const input = messages.find((message) => message.role === "user")?.body.trim();
      if (!input) throw Error("Input missing");
      await verifyVisibleText(input, unindexed);
      return input;
    },
  );
  const body = unindexed ? original.value : row.prompt + (promptTail ?? "");
  const mark = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!body || body.length < 260) return;
    const node = mark.current;
    const panel = node?.closest(".mt-detail-scroll");
    if (!node || !panel) return;
    const frame = requestAnimationFrame(() => {
      const box = node.getBoundingClientRect();
      const visible = panel.getBoundingClientRect();
      if (box.bottom > visible.bottom || box.top < visible.top) node.scrollIntoView({ block: "center" });
    });
    return () => cancelAnimationFrame(frame);
  }, [body, difference, search]);
  if (!body && original.error)
    return (
      <button type="button" className="review-action" onClick={original.retry}>
        {zh ? "重新读取原文" : "Retry reading the original"}
      </button>
    );
  if (!body) return <span role="status">{zh ? "正在读取原文…" : "Reading original…"}</span>;
  const text = body.trim();
  const chars = difference && Array.from(text);
  const at = difference
    ? chars!.slice(0, difference[0]).join("").length
    : search
      ? text.toLowerCase().indexOf(search)
      : -1;
  const end = difference ? chars!.slice(0, difference[1]).join("").length : at + search.length;
  return (
    <div className="compact-original">
      <blockquote dir="auto">
        {at < 0 ? (
          text
        ) : (
          <>
            {text.slice(0, at)}
            <mark ref={mark}>{text.slice(at, end)}</mark>
            {text.slice(end)}
          </>
        )}
      </blockquote>
      <button
        type="button"
        className="review-action"
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(body);
            setCopied("yes");
          } catch {
            setCopied("failed");
          }
        }}
      >
        <Copy size={14} aria-hidden="true" />
        <span role="status">
          {copied === "yes"
            ? zh
              ? "已复制"
              : "Copied"
            : copied === "failed"
              ? zh
                ? "请手动选取原文"
                : "Select the text to copy"
              : zh
                ? "复制要求"
                : "Copy request"}
        </span>
      </button>
    </div>
  );
}

export function CompactionRequests({
  sid,
  requests,
  index,
  events,
  select,
  focus,
  open,
}: {
  sid: string;
  requests: CheckedRequest[];
  index: number;
  events: Point[];
  select: (index: number) => void;
  focus?: number;
  open: (turn: number | undefined) => void;
}) {
  const zh = useLocale() === "zh-CN";
  const count = events.length;
  const [search, setSearch] = useState("");
  const [gapsOnly, filter] = useState(false);
  const [limit, show] = useState(20);
  const previous = useRef<{ trigger: HTMLElement; scroll: number } | null>(null);
  const region = useRef<HTMLDivElement>(null);
  const query = search.trim().toLowerCase();
  const gaps = requests.filter((r) => r.verified < count).length;
  const matches = requests.filter(({ row, verified, promptTail }) => {
    if (gapsOnly && verified === count) return false;
    return (
      !query ||
      (row.recap?.ask ?? row.recapAsk ?? "").toLowerCase().includes(query) ||
      (row.prompt + (promptTail ?? "")).toLowerCase().includes(query) ||
      String(row.turn) === query.replace(/^#/, "")
    );
  });
  const chosen = matches.find((r) => r.turn === focus);
  const turn = (n: number) => (zh ? "第 " + n + " 轮" : "Turn " + n);
  const occurrence = (i: number) => (zh ? "第 " + (i + 1) + " 次" : "Compaction " + (i + 1));
  useLayoutEffect(() => {
    const el = region.current;
    const scroller = el?.closest(".mt-detail-scroll");
    if (!el || !scroller) return;
    if (chosen) {
      el.querySelector<HTMLElement>(".compact-source")?.focus({ preventScroll: true });
      if (
        el.getBoundingClientRect().bottom > scroller.getBoundingClientRect().bottom ||
        el.getBoundingClientRect().top < scroller.getBoundingClientRect().top
      ) {
        el.scrollIntoView({ block: "start" });
      }
    } else if (previous.current) {
      const { scroll, trigger } = previous.current;
      previous.current = null;
      if (trigger.isConnected && !document.activeElement?.closest(".compact-search")) {
        scroller.scrollTop = scroll;
        trigger.focus({ preventScroll: true });
      }
    }
  }, [chosen]);
  if (!requests.length || requests.every((r) => r.states.every((s) => s === "unknown"))) return null;
  return (
    <section className="compact-requests">
      <div className="review-line">
        <h2>
          {zh ? "核对提问" : "Check a request"}{" "}
          <span>
            {matches.length === requests.length
              ? requests.length
              : matches.length + " / " + requests.length}
          </span>
        </h2>
        {gaps > 0 && gaps < requests.length && (
          <button
            type="button"
            className="review-action"
            aria-pressed={gapsOnly}
            onClick={() => {
              filter(!gapsOnly);
              open(undefined);
              show(20);
            }}
          >
            {zh ? "只看待核对" : "Needs review"} · {gaps}
          </button>
        )}
        <label className="compact-search">
          <Search size={15} aria-hidden="true" />
          <input
            type="search"
            value={search}
            placeholder={zh ? "搜索提问或轮次" : "Search requests or turn #"}
            aria-label={zh ? "搜索提问或轮次" : "Search requests or turn number"}
            onChange={(event) => {
              setSearch(event.target.value);
              open(undefined);
              show(20);
            }}
            onKeyDown={(event) => {
              if (event.key === "Escape" && search) {
                event.preventDefault();
                setSearch("");
              }
            }}
          />
          {search && (
            <button
              type="button"
              aria-label={zh ? "清空搜索" : "Clear search"}
              onClick={() => setSearch("")}
            >
              <X size={14} aria-hidden="true" />
            </button>
          )}
        </label>
      </div>
      {query && requests.some((r) => r.unindexed) && (
        <small>
          {zh
            ? "部分超长提问只搜索了开头，可按轮次打开全文。"
            : "Some very long requests were searched by prefix. Open a turn for the full text."}
        </small>
      )}
      <div ref={region} className="compact-request-body">
        {chosen && (
          <section
            key={chosen.turn}
            className="compact-source"
            tabIndex={-1}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                open(undefined);
              }
            }}
          >
            <div className="review-line">
              <button type="button" className="review-action" onClick={() => open(undefined)}>
                <ChevronLeft size={15} />
                {zh ? "返回提问列表" : "Back to requests"}
              </button>
              <strong>
                {turn(chosen.turn)} · {zh ? "我的原文" : "My original request"}
              </strong>
            </div>
            <RequestText
              sid={sid}
              request={chosen}
              search={query}
              difference={chosen.differences?.[index]}
            />
            {count > 1 && (
              <div className="compact-steps">
                {chosen.states.map((state, i) => (
                  <button
                    type="button"
                    key={i}
                    aria-label={occurrence(i) + " · " + evidence(state, zh)}
                    aria-pressed={index === i}
                    data-match={present(state)}
                    onClick={() => select(i)}
                  >
                    {i + 1}
                  </button>
                ))}
              </div>
            )}
            <p role="status" data-match={present(chosen.states[index])}>
              {occurrence(index)} · {evidence(chosen.states[index], zh)}
              {chosen.differences?.[index] &&
                (zh
                  ? "。高亮标出原文中与副本不同的范围。"
                  : ". The highlight spans the differences in your original request.")}
            </p>
            <MatchedReplies sid={sid} request={chosen} events={events} index={index} select={select} />
          </section>
        )}
        <div hidden={!!chosen}>
          {!matches.length && (
            <p className="review-no-reply">
              {zh ? "没有匹配的提问，试试更短的关键词。" : "No matching requests. Try a shorter phrase."}
            </p>
          )}
          <ol>
            {matches.slice(0, limit).map((item) => {
              const { row, states, verified } = item;
              const gap = states.findIndex((s) => !present(s));
              const title =
                row.recap?.ask ??
                row.recapAsk ??
                (row.prompt.length > 200
                  ? zh
                    ? "查看这条提问的原文"
                    : "Read this request in full"
                  : row.prompt);
              const copies = events[index].replyRefs?.[item.turn]?.length;
              const uniform = !gaps && count > 1;
              return (
                <li key={item.turn}>
                  <button
                    type="button"
                    className="compact-request"
                    data-request={item.turn}
                    onClick={(event) => {
                      previous.current = {
                        trigger: event.currentTarget,
                        scroll: event.currentTarget.closest(".mt-detail-scroll")?.scrollTop ?? 0,
                      };
                      if (gap !== -1 && present(states[index])) select(gap);
                      open(item.turn);
                    }}
                  >
                    <span>#{item.turn}</span>
                    <span dir="auto">{title}</span>
                    <span data-match={uniform ? undefined : gap === -1}>
                      {gap !== -1
                        ? occurrence(gap) + (zh ? "待核对" : " · check")
                        : uniform
                          ? copies
                            ? zh
                              ? copies + " 条回复副本"
                              : copies + (copies === 1 ? " reply copy" : " reply copies")
                            : null
                          : count > 1
                            ? verified + " / " + count + (zh ? " 次匹配" : " matched")
                            : states[0] === "quoted"
                              ? zh
                                ? "摘要中有原文"
                                : "Quoted"
                              : zh
                                ? "有原文"
                                : "Verbatim"}
                    </span>
                    <ChevronRight size={14} aria-hidden="true" />
                  </button>
                </li>
              );
            })}
          </ol>
          {matches.length > limit && (
            <button type="button" className="mt-btn" onClick={() => show(limit + 20)}>
              {zh ? "继续查看" : "Show more"} · {matches.length - limit}
            </button>
          )}
        </div>
      </div>
    </section>
  );
}
