import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowRight,
  ArrowUpRight,
  ChevronRight,
  CircleAlert,
  Clock3,
  Pin,
  RefreshCw,
  Search,
} from "lucide-react";
import { LiveRecent } from "./RecentWork";
import { fetchMatters } from "../api/mattersClient";
import { useLocale } from "../i18n/locale";
import type { MatterProfileItem } from "../types/matters";
import { localized } from "../utils/matterCopy";

import {
  TracePanel,
  agent,
  names,
  needsReview,
  readFeed,
  stateLabel,
  timeOf,
  title,
  when,
  workspace,
  type Feed,
  type OverviewProps,
  type Session,
} from "./ToolTrace";

export function Overview({ mockState, onMatter, onSession, onTasks }: OverviewProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [feed, setFeed] = useState<Feed | null>(null);
  const [matters, setMatters] = useState<MatterProfileItem[] | null>(null);
  const [error, setError] = useState(false);
  const [ledgerError, setLedgerError] = useState(false);
  const [tick, setTick] = useState(0);
  const [busy, setBusy] = useState(true);
  const [selected, setSelected] = useState("");
  const [query, setQuery] = useState("");
  const [source, setSource] = useState("");
  const [filter, setFilter] = useState<"all" | "issues" | "history">("all");
  const [limit, setLimit] = useState(6);
  const [activity, setActivity] = useState(false);
  const reading = !mockState && !activity;
  const panel = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number;
    const refresh = async () => {
      if (!document.hidden) {
        await Promise.all([
          readFeed(mockState, signal)
            .then((data) => {
              if (!signal.aborted) {
                setFeed(data);
                setError(false);
              }
            })
            .catch(() => {
              if (!signal.aborted) setError(true);
            }),
          fetchMatters(mockState, signal)
            .then((data) => {
              if (!signal.aborted) {
                setMatters(data.matters);
                setLedgerError(false);
              }
            })
            .catch(() => {
              if (!signal.aborted) setLedgerError(true);
            }),
        ]);
      }
      if (!signal.aborted) {
        setBusy(false);
        timer = window.setTimeout(refresh, 15000);
      }
    };
    void refresh();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [tick, mockState]);

  const profiles = useMemo(() => (matters ?? []).map((m) => localized(m, locale)), [matters, locale]);
  const priorities = profiles
    .filter((m) => m.statusGate !== "resolved")
    .sort(
      (a, b) =>
        Number(Boolean(b.needsMeReason)) - Number(Boolean(a.needsMeReason)) ||
        Number(b.isPinned) - Number(a.isPinned) ||
        b.updatedAt - a.updatedAt,
    );
  const sessions = feed?.sessions ?? [];
  const apps = Array.from(new Set(sessions.map((s) => s.sourceApp)));
  const matches = sessions.filter(
    (s) =>
      (!source || s.sourceApp === source) &&
      [title(s), agent(s), s.workspaceLabel, ...(s.activity?.events.map((e) => e.tool) ?? [])]
        .join(" ")
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
  const issues = matches.filter(needsReview);
  const history = matches.filter((s) => s.activity?.failures);
  const results = filter === "issues" ? issues : filter === "history" ? history : matches;
  const active = results.find((s) => s.id === selected) ?? results.find(needsReview) ?? results[0];
  const recent = sessions[0];
  const focusSession = (session: Session) => {
    setSelected(session.id);
    window.requestAnimationFrame(() => panel.current?.scrollIntoView({ block: "nearest" }));
  };
  const reset = () => {
    setSelected("");
    setLimit(6);
  };
  return (
    <div className="br-overview">
      <header className="br-between br-heading">
        <h1>{zh ? "工作概览" : "Work overview"}</h1>
        <button
          className="br-refresh"
          disabled={busy}
          onClick={() => {
            setBusy(true);
            setTick((x) => x + 1);
          }}
          title={reading ? (zh ? "重新读取本机会话" : "Recheck local sources") : zh ? "页面可见时每 15 秒更新" : "Updates every 15 seconds while visible"}
        >
          {busy
            ? zh
              ? "正在读取"
              : "Reading"
            : error || ledgerError
              ? zh
                ? "重试"
                : "Retry"
              : reading ? (zh ? "重新读取" : "Refresh") : (zh ? "更新于 " : "Updated ") + timeOf(feed?.scannedAt || "", true)}
          <RefreshCw size={14} />
        </button>
      </header>
      {(error || ledgerError) && (
        <div role="alert" className="br-alert">
          {[
            error && (zh ? "会话读取失败" : "Session scan failed"),
            ledgerError && (zh ? "事项读取失败" : "Could not load matters"),
          ]
            .filter(Boolean)
            .join(" · ")}
          {((error && feed) || (ledgerError && matters)) &&
            (zh ? "，保留上一次结果。" : ". Showing previous results.")}
        </div>
      )}
      {!mockState && (
        <>
          <div role="group" className="rw-tabs" aria-label={zh ? "概览视角" : "Overview mode"}>
            <button aria-pressed={!activity} onClick={() => setActivity(false)}>{zh ? "近期工作" : "Recent work"}</button>
            <button aria-pressed={activity} onClick={() => setActivity(true)}>{zh ? "活动记录" : "Activity"}</button>
          </div>
          <div hidden={activity}>
            <LiveRecent tick={tick} jump={(id, turn) => onSession(id, false, undefined, turn)} />
          </div>
        </>
      )}
      <div hidden={reading}>
      {recent && (
        <button
          className="br-latest"
          onClick={() => {
            setQuery("");
            setSource("");
            setFilter("all");
            setLimit(6);
            focusSession(recent);
          }}
        >
          <span>{zh ? "最近更新" : "Most recent"}</span>
          <strong>{title(recent)}</strong>
          <span>
            {agent(recent)} · {when(recent.lastModifiedIso, zh)}
          </span>
          <ArrowUpRight size={14} />
        </button>
      )}
      <div className="br-grid">
        <section>
          <div className="br-between br-section">
            <h2>{zh ? "接着做" : "Pick up where you left off"}</h2>
            <button onClick={() => onMatter()}>
              {zh ? "全部事项" : "All matters"}
              <ArrowRight size={14} />
            </button>
          </div>
          <div className="br-priorities">
            {!matters && !ledgerError && <div className="br-loading" />}
            {matters && !priorities.length && (
              <button onClick={() => onMatter()}>
                {zh ? "还没有待办事项，去添加" : "Add your first open matter"}
                <ArrowRight size={14} />
              </button>
            )}
            {priorities.slice(0, 3).map((m) => (
              <button className="br-priority" key={m.code} onClick={() => onMatter(m.code)}>
                <span className="br-meta">
                  {m.needsMeReason ? (
                    <CircleAlert size={13} />
                  ) : m.isPinned ? (
                    <Pin size={13} />
                  ) : (
                    <Clock3 size={13} />
                  )}
                  {m.projectGroup || m.scopeLabel || m.category || (zh ? "事项" : "Matter")} ·{" "}
                  {when(new Date(m.updatedAt * 1000).toISOString(), zh)}
                  {m.linkedSessionCount > 0 &&
                    (zh
                      ? ` · ${m.linkedSessionCount} 个会话`
                      : ` · ${m.linkedSessionCount} session${m.linkedSessionCount === 1 ? "" : "s"}`)}
                </span>
                <strong>{m.displayTitle}</strong>
                <span className="br-next">
                  {(m.hasOpenBlocker && m.latestBlockerSummary) ||
                    m.nextAction ||
                    m.wakeCondition ||
                    m.currentBrief ||
                    m.doneWhen}
                </span>
                <ChevronRight size={16} />
              </button>
            ))}
          </div>
        </section>
        <section ref={panel}>
          <div className="br-between br-section">
            <h2>{zh ? "调用追踪" : "Tool trace"}</h2>
            {active && <span className="br-muted">{when(active.lastModifiedIso, zh)}</span>}
          </div>
          {active ? (
            <TracePanel
              key={active.id}
              session={active}
              onMatter={onMatter}
              onSession={onSession}
              links={profiles.filter((m) => m.linkedSessionIds?.includes(active.id))}
            />
          ) : !feed && !error ? (
            <div className="br-loading" />
          ) : (
            <p>{zh ? "没有可查看的会话" : "No matching sessions"}</p>
          )}
        </section>
      </div>
      <section className="br-recent">
        <div className="br-between br-section">
          <h2>{zh ? "最近会话" : "Recent sessions"}</h2>
          <button onClick={() => onSession()}>
            {zh ? "对话归档" : "Archive"}
            <ArrowRight size={14} />
          </button>
        </div>
        <div className="br-between br-filters">
          <div className="br-segments">
            {(["all", "issues", "history"] as const).map((key, i) => (
              <button
                key={key}
                aria-pressed={filter === key}
                onClick={() => {
                  setFilter(key);
                  reset();
                }}
              >
                {(zh ? ["全部", "末尾异常", "有过报错"] : ["All", "Check last step", "Any error"])[i]}{" "}
                <span>{[matches, issues, history][i].length}</span>
              </button>
            ))}
          </div>
          <div className="br-search">
            <select
              value={source}
              aria-label="Agent"
              onChange={(e) => {
                setSource(e.target.value);
                reset();
              }}
            >
              <option value="">{zh ? "所有 Agent" : "All agents"}</option>
              {apps.map((app) => (
                <option key={app} value={app}>
                  {names[app] ?? app}
                </option>
              ))}
            </select>
            <label>
              <Search size={15} />
              <input
                type="search"
                aria-label={zh ? "搜索会话" : "Search sessions"}
                placeholder={zh ? "会话、项目或工具" : "Search activity"}
                value={query}
                onChange={(e) => {
                  setQuery(e.target.value);
                  reset();
                }}
              />
            </label>
          </div>
        </div>
        <div className="br-rows">
          {results.slice(0, limit).map((s) => (
            <button
              className="br-row"
              key={s.id}
              aria-pressed={s.id === active?.id}
              onClick={() => focusSession(s)}
            >
              <span className="br-agent">{agent(s)}</span>
              <strong>{title(s)}</strong>
              <span title={s.workspaceLabel}>{workspace(s, zh)}</span>
              <span className={needsReview(s) ? "br-alert" : ""}>
                {needsReview(s) && <CircleAlert size={14} />}
                {stateLabel(s, zh)}
              </span>
              <span>
                {s.activity?.latest?.tool === "agent"
                  ? zh
                    ? "接口请求"
                    : "API request"
                  : s.activity?.latest?.tool || "—"}
              </span>
              <time>{when(s.lastModifiedIso, zh)}</time>
            </button>
          ))}
          {feed && !results.length && <p>{zh ? "没有符合条件的会话" : "No matching sessions"}</p>}
        </div>
        {results.length > limit && (
          <button className="br-more" onClick={() => setLimit((n) => n + 12)}>
            {zh ? "显示更多" : "Show more"}
          </button>
        )}
      </section>
      <div className="br-between br-section">
        <h2>{zh ? "执行任务" : "Tasks"}</h2>
        <button onClick={onTasks}>
          {zh ? "打开任务页" : "All tasks"}
          <ArrowRight size={14} />
        </button>
      </div>
      </div>
    </div>
  );
}
