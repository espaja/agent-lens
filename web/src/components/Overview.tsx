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
import { LiveRecent } from "./LiveRecent";
import { fetchAttention, fetchBridgeCapabilities } from "../api/attentionClient";
import { fetchMatters } from "../api/mattersClient";
import { useLocale } from "../i18n/locale";
import type { AttentionProjectionResponse, BridgeCapabilitiesResponse } from "../types/attention";
import type { MatterProfileItem } from "../types/matters";
import { localized } from "../utils/matterCopy";
import { AttentionEvidence } from "./AttentionEvidence";
import { AttentionQueue } from "./AttentionQueue";
import { UsageDashboard } from "./usage/UsageDashboard";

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

export function Overview({ mockState, onMatter, onSession, onTasks, onOpenTask }: OverviewProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [feed, setFeed] = useState<Feed | null>(null);
  const [attention, setAttention] = useState<AttentionProjectionResponse | null>(null);
  const [bridgeCaps, setBridgeCaps] = useState<BridgeCapabilitiesResponse | null>(null);
  const [matters, setMatters] = useState<MatterProfileItem[] | null>(null);
  const [activityError, setActivityError] = useState(false);
  const [attentionError, setAttentionError] = useState(false);
  const [ledgerError, setLedgerError] = useState(false);
  const [tick, setTick] = useState(0);
  const [busy, setBusy] = useState(true);
  const [selected, setSelected] = useState("");
  const [selectedAttentionKey, setSelectedAttentionKey] = useState("");
  const [wsFilter, setWsFilter] = useState("");
  const [triageAgentFilter, setTriageAgentFilter] = useState("");
  const [query, setQuery] = useState("");
  const [source, setSource] = useState("");
  const [filter, setFilter] = useState<"all" | "issues" | "history">("all");
  const [limit, setLimit] = useState(6);
  const [viewMode, setViewMode] = useState<"recent" | "activity" | "usage">(() => {
    if (typeof window === "undefined") return "recent";
    const v = new URLSearchParams(window.location.search).get("view")?.trim().toLowerCase();
    if (v === "usage") return "usage";
    if (v === "activity") return "activity";
    return "recent";
  });
  const usageMode = viewMode === "usage" && (!mockState || (typeof window !== "undefined" && new URLSearchParams(window.location.search).get("view") === "usage"));
  const reading = !mockState && viewMode === "recent";
  const showActivity = !reading && !usageMode;
  const panel = useRef<HTMLDivElement>(null);
  const evidenceRef = useRef<HTMLDivElement>(null);

  const selectViewMode = (next: "recent" | "activity" | "usage") => {
    setViewMode(next);
    if (typeof window !== "undefined" && !mockState) {
      const params = new URLSearchParams(window.location.search);
      if (next === "recent") params.delete("view");
      else params.set("view", next);
      const qs = params.toString();
      const url = `${window.location.pathname}${qs ? `?${qs}` : ""}${window.location.hash}`;
      if (url !== `${window.location.pathname}${window.location.search}${window.location.hash}`) {
        window.history.replaceState(window.history.state, "", url);
      }
    }
  };

  useEffect(() => {
    if (!showActivity) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number;
    void fetchBridgeCapabilities(mockState, signal)
      .then((caps) => {
        if (!signal.aborted) setBridgeCaps(caps);
      })
      .catch(() => {
        if (!signal.aborted) setBridgeCaps(null);
      });
    const refresh = async () => {
      if (!document.hidden) {
        await Promise.all([
          readFeed(mockState, signal)
            .then((data) => {
              if (!signal.aborted) {
                setFeed(data);
                setActivityError(false);
              }
            })
            .catch(() => {
              if (!signal.aborted) setActivityError(true);
            }),
          fetchAttention(mockState, signal)
            .then((data) => {
              if (!signal.aborted) {
                setAttention(data);
                setAttentionError(false);
              }
            })
            .catch(() => {
              if (!signal.aborted) setAttentionError(true);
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
  }, [tick, mockState, showActivity]);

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
  const attentionItems = attention?.items ?? [];
  const triageAgents = useMemo(
    () => Array.from(new Set(attentionItems.map((it) => it.agent).filter(Boolean))),
    [attentionItems],
  );
  const filteredAttention = useMemo(
    () =>
      attentionItems.filter(
        (it) =>
          (!wsFilter || it.workspaceId === wsFilter) &&
          (!triageAgentFilter || it.agent === triageAgentFilter),
      ),
    [attentionItems, wsFilter, triageAgentFilter],
  );
  const activeAttention = useMemo(
    () =>
      filteredAttention.find((it) => it.compositeKey === selectedAttentionKey) ??
      filteredAttention[0] ??
      null,
    [filteredAttention, selectedAttentionKey],
  );
  const degradedSources = useMemo(() => {
    const out: string[] = [];
    const st = attention?.sourceStatus;
    if (st?.bounty?.error) out.push(zh ? "任务账本" : "tasks");
    if (st?.activity?.error) out.push(zh ? "活动日志" : "activity");
    if (st?.liveInbox?.error) out.push(zh ? "实时观测队列" : "live inbox");
    return out;
  }, [attention, zh]);
  const hasAnyError = activityError || attentionError || ledgerError;
  const lastUpdatedIso = attention?.scannedAt || feed?.scannedAt || "";
  const staleNoticeParts = useMemo(() => {
    const parts: string[] = [];
    if (activityError && feed?.scannedAt) {
      parts.push(zh ? `会话 ${timeOf(feed.scannedAt, true)}` : `sessions ${timeOf(feed.scannedAt, true)}`);
    }
    if (attentionError && attention?.scannedAt) {
      parts.push(zh ? `队列 ${timeOf(attention.scannedAt, true)}` : `queue ${timeOf(attention.scannedAt, true)}`);
    }
    if (ledgerError && matters) {
      parts.push(zh ? "事项缓存" : "cached matters");
    }
    return parts;
  }, [activityError, attentionError, ledgerError, feed?.scannedAt, attention?.scannedAt, matters, zh]);
  const handleSelectAttention = (compositeKey: string) => {
    setSelectedAttentionKey(compositeKey);
    if (typeof window !== "undefined" && window.innerWidth <= 900) {
      window.requestAnimationFrame(() =>
        evidenceRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }),
      );
    }
  };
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
    <div className={reading ? "br-overview br-reading" : "br-overview"}>
      <header className="br-between br-heading">
        <h1 className={mockState ? undefined : "br-title-accessible"}>{zh ? "工作概览" : "Work overview"}</h1>
        {!mockState && (
          <div role="group" className="rw-tabs" aria-label={zh ? "概览视角" : "Overview mode"}>
            <button aria-pressed={viewMode === "recent"} onClick={() => selectViewMode("recent")}>{zh ? "近期工作" : "Recent work"}</button>
            <button aria-pressed={viewMode === "activity"} onClick={() => selectViewMode("activity")}>{zh ? "活动记录" : "Activity"}</button>
            <button aria-pressed={viewMode === "usage"} data-overview-tab="usage" onClick={() => selectViewMode("usage")}>{zh ? "用量统计" : "Usage"}</button>
          </div>
        )}
        {!usageMode && (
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
              : !reading && hasAnyError
                ? zh
                  ? "重试"
                  : "Retry"
                : reading ? (zh ? "重新读取" : "Refresh") : (zh ? "更新于 " : "Updated ") + timeOf(lastUpdatedIso, true)}
            <RefreshCw size={14} />
          </button>
        )}
      </header>
      {showActivity && (hasAnyError || degradedSources.length > 0) && (
        <div role="alert" className="br-alert">
          {[
            activityError && (zh ? "会话读取失败" : "Session scan failed"),
            attentionError && (zh ? "注意力队列刷新失败" : "Attention refresh failed"),
            ledgerError && (zh ? "事项读取失败" : "Could not load matters"),
            degradedSources.length > 0 &&
              (zh
                ? `部分数据源降级（${degradedSources.join("、")}）`
                : `Degraded sources (${degradedSources.join(", ")})`),
          ]
            .filter(Boolean)
            .join(" · ")}
          {staleNoticeParts.length > 0 &&
            (zh
              ? `，保留上次成功结果（${staleNoticeParts.join("、")}）。`
              : `. Showing previous results (${staleNoticeParts.join(", ")}).`)}
        </div>
      )}
      {!mockState && (
        <>
          <div hidden={viewMode !== "recent"}>
            <LiveRecent
              tick={tick}
              onBusy={setBusy}
              jump={(id, turn, citation) => onSession(id, false, undefined, turn, citation)}
            />
          </div>
        </>
      )}
      {usageMode && (
        <UsageDashboard
          mockState={mockState}
          onOpenSession={(sessionId) => onSession(sessionId)}
        />
      )}
      <div hidden={!showActivity}>
      {attentionItems.length > 0 && (
        <div className="br-triage-layout" data-slot="attention-triage-workbench">
          <AttentionQueue
            items={filteredAttention}
            selectedKey={activeAttention?.compositeKey ?? ""}
            onSelect={handleSelectAttention}
            workspaces={attention?.workspaces ?? []}
            workspaceFilter={wsFilter}
            onWorkspaceFilterChange={setWsFilter}
            agentFilter={triageAgentFilter}
            onAgentFilterChange={setTriageAgentFilter}
            agentOptions={triageAgents}
          />
          <div ref={evidenceRef}>
            <AttentionEvidence
              item={activeAttention}
              mockState={mockState}
              bridgeCaps={bridgeCaps}
              matters={profiles}
              onMatter={onMatter}
              onSession={onSession}
              onOpenTask={(bountyId, repoPath) =>
                onOpenTask ? onOpenTask(bountyId, repoPath) : onTasks()
              }
            />
          </div>
        </div>
      )}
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
          ) : !feed && !activityError ? (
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
