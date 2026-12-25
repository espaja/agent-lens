import { useEffect, useMemo, useState } from "react";
import {
  ArrowLeft,
  ArrowUpRight,
  ChevronLeft,
  ChevronRight,
  GitFork,
  Info,
  PanelLeft,
  Search,
  X,
} from "lucide-react";
import { useLocale } from "../i18n/locale";
import "../styles/replay.css";

type Packet = {
  id: number;
  ts: number;
  sid: string;
  archived?: boolean;
  app: string;
  turn: number;
  text: string;
};
type Change = {
  through?: number;
  absorbed?: string[];
  members?: string[];
  reason?: string;
  id: string;
  title: string;
  at: number;
  parent: string;
  op: "create" | "split" | "update";
  points: { text: string; ref: number }[];
};
type Pair = {
  previous?: Pair;
  base: string;
  note: string;
  verdict: "full" | "partial" | "missing" | "conflict";
  links: string[];
};
type Topic = { title: string; rows: Pair[] };
type Run = {
  mode: string;
  modes: string[];
  windows?: number[];
  hash: string;
  info: {
    project: string;
    groups?: Pick<Change, "id" | "members" | "reason" | "title" | "points">[];
    active?: string[];
    excluded?: { first: number; last: number; turns: number }[];
    turns: number;
    sessions: number;
    engine: string;
    until: number;
    inputHash: string;
    gaps?: { batch: number; first: number; last: number; turns: number }[];
    stats: { sessions: number; messages: number };
  };
  changes: Change[];
  packets: Packet[];
  comparison?: Topic[];
};

function FrozenSource({ packet, hash }: { packet: Packet; hash: string }) {
  const zh = useLocale() === "zh-CN";
  const [text, setText] = useState<string>();
  const [open, setOpen] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!open || text) return;
    const controller = new AbortController();
    setFailed(false);
    fetch(`/api/replay/source?hash=${encodeURIComponent(hash)}&ref=${packet.id}`, {
      signal: controller.signal, cache: "no-store",
    }).then(res => {
      if (!res.ok) throw new Error();
      return res.json();
    }).then(data => setText(data.text))
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [open, hash, packet.id, text]);
  return (
    <details onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>{zh ? "核对冻结时的脱敏原文" : "Check redacted source at capture"}</summary>
      {open && <p className="rp-source">{text ?? (failed
        ? (zh ? "原文无法核验" : "Source unavailable")
        : (zh ? "正在读取本地快照…" : "Reading local capture…"))}</p>}
    </details>
  );
}

type Point = Change["points"][number];

function EvidenceList({ card, prior, packets, openSource, query }: {
  card: Change; prior?: Change; packets: Map<number, Packet>; openSource: (source: Packet) => void; query: string;
}) {
  const zh = useLocale() === "zh-CN";
  const [showChanges, setShowChanges] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [session, setSession] = useState("");
  const sources = new Map<string,Packet>();
  const points = card.points;
  for (const point of points) {
    const packet = packets.get(point.ref);
    if (packet) sources.set(packet.sid, packet);
  }
  const signature = (p: Point) => JSON.stringify([p.ref,p.text]);
  const before = new Set(prior?.points.map(signature));
  const now = new Set(points.map(signature));
  const added = points.filter(p => !before.has(signature(p)));
  const removed = prior?.points.filter(p => !now.has(signature(p))) ?? [];
  const filtered = session ? points.filter(p => packets.get(p.ref)?.sid === session) : points;
  const visible = expanded || query || session ? filtered : filtered.slice(0,3);
  function render(items: Point[], earlier = false) {
    return <ul className="rp-points">
      {items.map((point,i) => {
        const packet = packets.get(point.ref);
        const number = (earlier && prior ? prior.points : points).indexOf(point)+1;
        return <li key={i}>
          {point.text}{" "}
          {packet && <button
            title={packet.app + " · " + new Date(packet.ts * 1000).toLocaleDateString(zh ? "zh-CN" : "en")}
            aria-label={(zh ? "查看来源" : "View source") + " " + number}
            onClick={() => openSource(packet)}>{number}</button>}
        </li>;
      })}
    </ul>;
  }
  return <section className="rp-evidence">
    <div className="rp-evidence-head">
      <span>{zh ? `${points.length} 条要点 · ${sources.size} 个会话` : `Points ${points.length} · Sessions ${sources.size}`}</span>
      {prior && <button aria-pressed={showChanges} onClick={() => setShowChanges(!showChanges)}>
        {showChanges ? (zh ? "查看此版" : "This version") : (zh ? "与上一版对比" : "Compare previous")}
      </button>}
    </div>
    {showChanges && prior ? <>
      <h3>{zh ? "本版新增或改写" : "Added or revised"} · {added.length}</h3>
      {render(added)}
      <h3>{zh ? "上一版有，本版未保留原文" : "Earlier wording no longer present"} · {removed.length}</h3>
      {render(removed,true)}
    </> : <>
      {sources.size > 1 && <select value={session} onChange={e => setSession(e.target.value)}
        aria-label={zh ? "按来源会话筛选" : "Filter by source session"}>
        <option value="">{zh ? "全部来源会话" : "All source sessions"}</option>
        {Array.from(sources.values(),(p,i) => <option key={p.sid} value={p.sid}>
          {i+1} · {p.app} · {new Date(p.ts * 1000).toLocaleDateString(zh ? "zh-CN" : "en")} · {points.filter(pt => packets.get(pt.ref)?.sid === p.sid).length}
        </option>)}
      </select>}
      {render(visible)}
      {!query && !session && points.length>3 && <button className="rp-more" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? (zh ? "收起" : "Show less") : (zh ? `展开其余 ${points.length-3} 条` : `Show ${points.length-3} more`)}
      </button>}
    </>}
  </section>;
}

export function ReplayView({ onExit }: { onExit: () => void }) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const t = (cn: string, en: string) => (zh ? cn : en);
  const [run, setRun] = useState<Run>();
  const [status, setStatus] = useState("loading");
  const [rail, setRail] = useState(() => window.innerWidth > 760);
  const [query, setQuery] = useState("");
  const params = new URLSearchParams(window.location.search);
  const [current, setCurrent] = useState(() => params.get("topic") ?? "");
  const [compare, setCompare] = useState(
    () => params.get("view") === "compare",
  );
  const [timeline, setTimeline] = useState(
    () => params.get("view") === "timeline",
  );
  const [topic, setTopic] = useState(
    () => Number(params.get("reference")) || 0,
  );
  const [position, setPosition] = useState(-1);
  const [source, setSource] = useState<Packet>();
  const [info, setInfo] = useState(false);
  const [onlySplits, setOnlySplits] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const engine =
      new URLSearchParams(window.location.search).get("engine") ?? "";
    fetch("/api/replay?engine=" + encodeURIComponent(engine), {
      signal: controller.signal,
      cache: "no-store",
    })
      .then((response) => {
        if (!response.ok) throw new Error();
        return response.json();
      })
      .then(({ replay }) => {
        if (replay) setRun(replay);
        else setStatus("empty");
      })
      .catch(() => {
        if (!controller.signal.aborted) setStatus("error");
      });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    function close(e: KeyboardEvent) {
      if (e.key !== "Escape") return;
      if (source || info) {
        setSource(undefined);
        setInfo(false);
      } else if (window.innerWidth <= 760) setRail(false);
    }
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [source, info]);

  const packets = useMemo(
    () => new Map(run?.packets.map((p) => [p.id, p])),
    [run],
  );
  const records = useMemo(() => {
    const map = new Map<string, Change[]>();
    for (const c of run?.changes ?? []) {
      const history = map.get(c.id) ?? [];
      history.push(c);
      map.set(c.id, history);
    }
    return Array.from(map.values()).sort((a, b) => b.at(-1)!.at - a.at(-1)!.at);
  }, [run]);
  const summaries = useMemo(() => {
    const active = new Set(run?.info.active ?? records.map((h) => h[0].id));
    const combined: Change[][] = [];
    for (const group of run?.info.groups ?? []) {
      const members = group.members ?? [];
      members.forEach((k) => active.delete(k));
      const at = Math.max(...group.points.map((p) => p.ref));
      combined.push([
        { ...group, id: "g" + group.id, at, op: "update", parent: "" },
      ]);
    }
    return [...combined, ...records.filter((h) => active.has(h[0].id))].sort(
      (a, b) => b.at(-1)!.at - a.at(-1)!.at,
    );
  }, [records, run]);
  const lookup = [...summaries, ...records];
  const selected = lookup.find((h) => h[0].id === current) ?? summaries[0];
  if (!run || !selected)
    return (
      <div className="rp-empty">
        <p>
          {status === "loading"
            ? t("正在读取回放…", "Loading replay…")
            : status === "error"
              ? t(
                  "回放读取失败，请核对数据指纹。",
                  "Could not verify replay data.",
                )
              : t(
                  "暂无回放。请先运行 scripts/backread replay。",
                  "No replay yet. Run scripts/backread replay first.",
                )}
        </p>
        <button onClick={onExit}>{t("返回事项", "Back to matters")}</button>
      </div>
    );
  const index = position < 0 ? selected.length - 1 : position;
  const card = selected[index];
  const point = packets.get(card.at)!;
  const comparison = run.comparison ?? [];
  const all = comparison.flatMap((c) => c.rows);
  const label = {
    create: t("新建", "Created"),
    split: t("拆分", "Split"),
    update: t("更新", "Updated"),
  };
  const verdict = {
    full: t("保留", "Retained"),
    partial: t("部分", "Partial"),
    missing: t("遗漏", "Missing"),
    conflict: t("冲突", "Conflict"),
  };
  const date = (ts: number, time = false) =>
    new Date(ts * 1000).toLocaleString(locale, {
      month: "short",
      day: "numeric",
      ...(time ? { year: "numeric", hour: "2-digit", minute: "2-digit" } : {}),
    });
  const filter = query.trim().toLowerCase();
  const members =
    card.members ??
    selected.slice(0, index + 1).flatMap((change) => change.absorbed ?? []);
  // A summary can omit a qualifying result. Keep adjacent evidence reachable
  // without treating another goal's highlights as facts about this goal.
  const cited = new Set(
    summaries.flatMap((h) => h.at(-1)!.points.map((p) => p.ref + ":" + p.text)),
  );
  const contexts = card.points.map((p) => packets.get(p.ref)!);
  const adjacent = card.members
    ? records
        .filter((h) => card.members!.includes(h[0].id))
        .flatMap((h) => h.at(-1)!.points)
        .filter((p) => {
          if (cited.has(p.ref + ":" + p.text)) return false;
          const other = packets.get(p.ref)!;
          return contexts.some(
            (ctx) =>
              ctx.sid === other.sid && Math.abs(ctx.turn - other.turn) <= 2,
          );
        })
        .sort((a, b) => a.ref - b.ref)
    : [];
  // Reconstruct removed facts from snapshots, including runs predating restore.
  const latestFacts = new Set(card.points.map(p => JSON.stringify([p.ref, p.text])));
  const withdrawn = new Map<string, Change["points"][number]>();
  if (!card.members) {
    for (const version of selected.slice(0, index)) {
      for (const p of version.points) {
        const key = JSON.stringify([p.ref, p.text]);
        if (!latestFacts.has(key)) withdrawn.set(key, p);
      }
    }
  }
  const owners = summaries.filter(
    (h) =>
      h[0].members?.includes(card.id) ||
      h.some((c) => c.absorbed?.includes(card.id)),
  );
  const filtered = (onlySplits ? records : summaries).filter(
    (h) =>
      (!onlySplits || !!h[0].parent) &&
      (!filter ||
        [h.at(-1)!.title, ...h.at(-1)!.points.map((p) => p.text)]
          .join(" ")
          .toLowerCase()
          .includes(filter)),
  );
  function dismiss() {
    setSource(undefined);
    setInfo(false);
    if (window.innerWidth <= 760) setRail(false);
  }
  function choose(key: string, version = -1) {
    setCurrent(key);
    setPosition(version);
    setTimeline(false);
    setCompare(false);
    dismiss();
  }
  const gaps = run.info.gaps ?? [];
  const skipped = gaps.reduce((total, g) => total + g.turns, 0);
  const excluded = run.info.excluded ?? [];
  const selectedTopic = comparison[topic];
  const previous = all.flatMap((row) => (row.previous ? [row.previous] : []));
  const tally = (rows: Pair[]) =>
    Object.entries(verdict)
      .map(([k, v]) => v + " " + rows.filter((row) => row.verdict === k).length)
      .join(" / ");
  const modeName = (key: string) =>
    key === "initial"
      ? t("初跑", "First pass")
      : key === "local-goals"
        ? t("本地归并", "Grouped")
        : key === "goals"
          ? t("本轮", "Current")
          : key === "strong"
            ? run.modes.some((k) => k.endsWith("goals"))
              ? t("上轮", "Previous")
              : "Codex"
            : t("本地规则", "Rules");
  const splits = records.filter((h) => h[0].parent).length;
  return (
    <div className="rp">
      {rail && (
        <button
          className="rp-shade"
          onClick={() => setRail(false)}
          aria-label={t("关闭侧栏", "Close sidebar")}
        />
      )}
      {rail && (
        <aside className="rp-side">
          <div className="rp-line">
            <button onClick={onExit}>
              <ArrowLeft />
              {t("事项", "Matters")}
            </button>
            <button
              onClick={() => setRail(false)}
              aria-label={t("收起侧栏", "Collapse sidebar")}
            >
              <PanelLeft />
            </button>
          </div>
          {run.modes?.length > 1 &&
            (run.modes.length > 3 ? (
              <select
                className="rp-run-select"
                aria-label={t("选择回放", "Choose run")}
                value={run.mode}
                onChange={(e) =>
                  window.location.assign(
                    "/matters?replay=1&engine=" +
                      e.target.value +
                      "&lang=" +
                      locale,
                  )
                }
              >
                {run.modes.map((k) => (
                  <option key={k} value={k}>
                    {modeName(k)} ·{" "}
                    {["initial", "strong", "goals"].includes(k)
                      ? "Codex"
                      : t("规则提取", "Local")}
                  </option>
                ))}
              </select>
            ) : (
              <nav className="rp-modes">
                {run.modes.map((key) => (
                  <a
                    key={key}
                    aria-current={key === run.mode}
                    href={"/matters?replay=1&engine=" + key + "&lang=" + locale}
                  >
                    {modeName(key)}
                  </a>
                ))}
              </nav>
            ))}
          <label className="rp-search">
            <Search />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t("搜索事项与内容", "Search replay")}
            />
          </label>
          <div className="rp-line rp-dim">
            <span>
              {t("自动归类", "Topics")} · {filtered.length}
            </span>
            <button
              aria-pressed={onlySplits}
              onClick={() => setOnlySplits((v) => !v)}
            >
              <GitFork />
              {t("拆分", "Splits")}
            </button>
          </div>
          <div className="rp-list">
            {filtered.map((h) => {
              const c = h.at(-1)!;
              return (
                <button
                  key={c.id}
                  title={c.title}
                  aria-current={!compare && !timeline && c.id === card.id}
                  onClick={() => choose(c.id)}
                >
                  <span>
                    {h[0].parent && <GitFork />}
                    {c.title}
                  </span>
                  <small>{date(packets.get(c.at)!.ts)}</small>
                </button>
              );
            })}
            {!filtered.length && <p>{t("没有匹配事项", "No matches")}</p>}
          </div>
        </aside>
      )}
      <main>
        <header className="rp-line">
          {!rail && (
            <button
              onClick={() => setRail(true)}
              aria-label={t("打开侧栏", "Open sidebar")}
            >
              <PanelLeft />
            </button>
          )}
          <strong>{run.info.project}</strong>
          <div className="rp-switch">
            <button
              aria-pressed={!compare && !timeline}
              onClick={() => {
                setTimeline(false);
                setCompare(false);
                dismiss();
              }}
            >
              {t("回放", "Replay")}
            </button>
            <button
              aria-pressed={timeline}
              onClick={() => {
                setTimeline(true);
                setCompare(false);
                dismiss();
              }}
            >
              {t("历程", "History")}
            </button>
            {comparison.length > 0 && (
              <button
                aria-pressed={compare}
                onClick={() => {
                  setTimeline(false);
                  setCompare(true);
                  dismiss();
                }}
              >
                {t("对照", "Compare")}
              </button>
            )}
          </div>
          <button
            aria-label={t("回放信息", "Replay details")}
            onClick={() => {
              setSource(undefined);
              setInfo(!info);
            }}
          >
            <Info />
          </button>
        </header>
        {(skipped > 0 || excluded.length > 0) && (
          <button
            className="rp-gap"
            onClick={() => {
              setSource(undefined);
              setInfo(true);
            }}
          >
            {excluded.length
              ? t("有时段未纳入回放，查看范围", "View excluded periods")
              : zh
                ? `回放有缺口 · 安全检查拦截了 ${skipped} 轮`
                : `Incomplete replay · ${skipped} turns blocked by safety checks`}{" "}
            <ChevronRight />
          </button>
        )}
        <div
          className="rp-scroll"
          key={timeline ? "timeline" : compare ? "compare-" + topic : card.id}
        >
          {timeline ? (
            <div className="rp-page">
              <h1>{t("事项演变", "Topic history")}</h1>
              <p className="rp-dim">
                {run.info.sessions} {t("个会话", "sessions")} · {records.length}{" "}
                {t("个事项", "topics")} · {splits} {t("次拆分", "splits")} ·{" "}
                {run.changes.length - records.length} {t("次更新", "updates")}
              </p>
              {run.info.active && (
                <p className="rp-dim">
                  {t("归并后", "After consolidation")} · {summaries.length}
                </p>
              )}
              {run.changes.map((c, i) => {
                const source = packets.get(c.at)!;
                const versions = records.find((h) => h[0].id === c.id)!;
                const version = versions.indexOf(c);
                const origin = records.find((h) => h[0].id === c.parent)?.[0]
                  .title;
                return (
                  <button
                    className="rp-event"
                    key={i}
                    onClick={() => choose(c.id, version)}
                  >
                    <small>
                      {date(source.ts, true)} · {label[c.op]} · {source.app}
                    </small>
                    <strong>{c.title}</strong>
                    {origin && (
                      <small>
                        {t("拆分自", "Split from")} {origin}
                      </small>
                    )}
                    <span>{c.points.find((p) => p.ref === c.at)?.text}</span>
                  </button>
                );
              })}
            </div>
          ) : compare && selectedTopic ? (
            <div className="rp-page">
              <h1>{t("与人工回放对照", "Manual comparison")}</h1>
              <p className="rp-dim">
                {t("冻结后逐条复核", "Reviewed after freezing")} · {all.length}{" "}
                {t("条", "points")}
              </p>
              {previous.length > 0 && (
                <div className="rp-dim">
                  {t("上轮", "Previous")}　{tally(previous)}
                </div>
              )}
              <div>
                <strong>{t("本轮", "Current")}</strong>　{tally(all)}
              </div>
              <select
                aria-label={t("人工回放主题", "Reference topic")}
                value={topic}
                onChange={(e) => setTopic(Number(e.target.value))}
              >
                {comparison.map((c, i) => (
                  <option key={i} value={i}>
                    {c.title}
                  </option>
                ))}
              </select>
              {selectedTopic.rows.map((row, i) => (
                <section key={i} className="rp-row">
                  <small>{t("人工回放", "Reference")}</small>
                  <p>{row.base}</p>
                  {row.previous && (
                    <div className="rp-prior">
                      <strong>
                        {t("上轮", "Previous")} ·{" "}
                        {verdict[row.previous.verdict]}
                      </strong>
                      　{row.previous.note}
                      {row.previous.links.map((key) => (
                        <a
                          key={key}
                          href={
                            "/matters?replay=1&engine=strong&lang=" +
                            locale +
                            "&topic=" +
                            key
                          }
                          target="_blank"
                          rel="noreferrer"
                        >
                          {t("上轮原卡", "Previous card")} {key} ↗
                        </a>
                      ))}
                    </div>
                  )}
                  <div>
                    <strong>
                      {row.previous && t("本轮 · ", "Current · ")}
                      {verdict[row.verdict]}
                    </strong>
                    　{row.note}
                  </div>
                  {row.links.map((id) => (
                    <button key={id} onClick={() => choose(id)}>
                      {lookup.find((h) => h[0].id === id)?.at(-1)?.title ?? id}
                      <ArrowUpRight />
                    </button>
                  ))}
                </section>
              ))}
            </div>
          ) : (
            <div className="rp-page">
              <p className="rp-dim">
                {run.info.engine === "offline"
                  ? t("本地规则提取", "Local extraction")
                  : run.info.engine}{" "}
                · {date(point.ts, true)}
              </p>
              <h1>{card.title}</h1>
              {owners.map((owner) => (
                <button
                  key={owner[0].id}
                  className="rp-parent"
                  onClick={() => choose(owner[0].id)}
                >
                  <ArrowLeft />
                  {owner.at(-1)!.title}
                </button>
              ))}
              {card.reason && <p className="rp-dim">{card.reason}</p>}
              {members.length > 0 && (
                <details className="rp-members">
                  <summary>
                    {t("查看归并前的事项", "Source topics")} · {members.length}
                  </summary>
                  {members.map((key) => (
                    <button
                      key={key}
                      className="rp-rev"
                      onClick={() => choose(key)}
                    >
                      {records.find((h) => h[0].id === key)?.at(-1)?.title}
                      <ChevronRight />
                    </button>
                  ))}
                </details>
              )}
              {selected[0].parent && (
                <button
                  className="rp-parent"
                  onClick={() => choose(selected[0].parent)}
                >
                  <GitFork />
                  {t("查看拆分来源", "View parent")}
                </button>
              )}
              {selected.length > 1 && (
                <div className="rp-history">
                  <button
                    disabled={index === 0}
                    onClick={() => setPosition(index - 1)}
                    aria-label={t("上一版", "Previous version")}
                  >
                    <ChevronLeft />
                  </button>
                  <span>
                    {label[card.op]}　{index + 1} / {selected.length}
                  </span>
                  <button
                    disabled={index === selected.length - 1}
                    onClick={() => setPosition(index + 1)}
                    aria-label={t("下一版", "Next version")}
                  >
                    <ChevronRight />
                  </button>
                  <input
                    aria-label={t("事项版本", "Version")}
                    type="range"
                    min="0"
                    max={selected.length - 1}
                    value={index}
                    disabled={selected.length === 1}
                    onChange={(e) => setPosition(Number(e.target.value))}
                  />
                </div>
              )}
              <EvidenceList key={card.id + ":" + index} card={card} prior={selected[index-1]}
                packets={packets} query={filter} openSource={packet => {setSource(packet); setInfo(false);}}/>
              {adjacent.length > 0 && (
                <details className="rp-adjacent">
                  <summary>
                    {t(
                      "同一会话的补充证据",
                      "Related evidence in these sessions",
                    )}{" "}
                    · {adjacent.length}
                  </summary>
                  <ul className="rp-points">
                    {adjacent.map((p, i) => (
                      <li key={i}>
                        {p.text}
                        <button
                          aria-label={
                            t("补充来源", "Related source") + " " + (i + 1)
                          }
                          onClick={() => {
                            setInfo(false);
                            setSource(packets.get(p.ref));
                          }}
                        >
                          {i + 1}
                        </button>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              {withdrawn.size > 0 && (
                <details className="rp-adjacent">
                  <summary>
                    {t("已撤下的旧要点，仅供核对", "Removed points · historical only")} · {withdrawn.size}
                  </summary>
                  <ul className="rp-points">
                    {Array.from(withdrawn, ([key, p], i) => (
                      <li key={key}>
                        {p.text}
                        <button
                          aria-label={t("查看旧来源", "View earlier source") + " " + (i + 1)}
                          onClick={() => { setSource(packets.get(p.ref)); setInfo(false); }}
                        >
                          {i + 1}
                        </button>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              {card.through && (
                <p className="rp-dim">
                  {t("本批可见的最后一轮", "Last turn available in this batch")}{" "}
                  · {date(card.through, true)}
                </p>
              )}
              {!card.members && (
                <details>
                  <summary>
                    {t("变更记录", "History")} · {selected.length}
                  </summary>
                  {selected.map((c, i) => (
                    <button
                      key={c.at}
                      className="rp-rev"
                      aria-pressed={index === i}
                      onClick={() => setPosition(i)}
                    >
                      {label[c.op]} · {date(packets.get(c.at)!.ts, true)} ·{" "}
                      {packets.get(c.at)!.app}
                    </button>
                  ))}
                </details>
              )}
            </div>
          )}
        </div>
        {(source || info) && (
          <aside className="rp-drawer" aria-label={t("详情", "Details")}>
            <div className="rp-line">
              <strong>
                {source
                  ? t("会话摘录", "Session excerpt")
                  : t("回放信息", "Replay details")}
              </strong>
              <button onClick={dismiss} aria-label={t("关闭", "Close")}>
                <X />
              </button>
            </div>
            {source ? (
              <>
                <p className="rp-dim">
                  {source.app} · {date(source.ts, true)} · {t("轮次", "Turn")}{" "}
                  {source.turn}
                </p>
                <p className="rp-source">{source.text}</p>
                {run.mode === "goals" && <FrozenSource key={source.id} packet={source} hash={run.hash} />}
                {source.archived ? <a href={`/sessions?session=${encodeURIComponent(source.sid)}&turn=${source.turn}&lang=${locale}`}>
                  {t("打开会话归档中的这一轮", "Open this turn in Sessions")}
                </a> : <p className="rp-dim">{t("会话归档尚未收录这一轮", "Turn missing from Sessions archive")}</p>}
                <small>{source.sid}</small>
              </>
            ) : (
              <>
                <p>
                  {run.info.stats.sessions}{" "}
                  {t("个候选会话", "candidate sessions")} ·{" "}
                  {run.info.stats.messages} {t("条消息", "messages")}
                </p>
                {excluded.map((g) => (
                  <p key={g.first}>
                    <strong>
                      {t("沿用上轮排除时段", "Previously withheld interval")}
                    </strong>
                    <br />
                    {date(g.first, true)} – {date(g.last, true)}
                  </p>
                ))}
                {gaps.map((g) => (
                  <p key={g.batch}>
                    <strong>
                      {t("未处理", "Not processed")} · {t("批次", "Batch")}{" "}
                      {g.batch}
                    </strong>
                    <br />
                    {date(g.first, true)} – {date(g.last, true)} · {g.turns}{" "}
                    {t("轮", "turns")}
                  </p>
                ))}
                {skipped > 0 && (
                  <p>
                    {run.info.turns - skipped} / {run.info.turns}{" "}
                    {t("轮进入模型结果", "turns in processed batches")}
                  </p>
                )}
                {run.windows && (
                  <p>
                    {run.windows.length}{" "}
                    {t(
                      "批按时间依次处理，每批只接收该批摘录和上批事项状态。",
                      "chronological batches. Each receives its own excerpts and the previous state.",
                    )}
                  </p>
                )}
                <p>
                  {run.info.sessions} {t("个入选会话", "selected sessions")} ·{" "}
                  {run.info.turns} {t("轮", "turns")}
                </p>
                <p>
                  {records.length} {t("个事项", "topics")} · {splits}{" "}
                  {t("次拆分", "splits")} ·{" "}
                  {run.changes.length - records.length} {t("次更新", "updates")}
                </p>
                <p>
                  {t("截止时间", "Cutoff")} · {date(run.info.until, true)}
                </p>
                {run.info.active && (
                  <p>
                    {t("归并后", "After consolidation")} · {summaries.length}
                  </p>
                )}
                <small>{t("输入指纹", "Input SHA-256")}</small>
                <p>{run.info.inputHash}</p>
                <small>{t("结果指纹", "Result SHA-256")}</small>
                <p>{run.hash}</p>
              </>
            )}
          </aside>
        )}
      </main>
    </div>
  );
}
