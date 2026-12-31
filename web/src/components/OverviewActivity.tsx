import { useReadEffect } from "../api/useReadEffect";
import "../i18n/registerAttention";
import { Fragment, memo, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowRight, ChevronRight, CircleAlert, Clock3, Pin, Search, SlidersHorizontal } from "lucide-react";
import { fetchAttention, fetchBridgeCapabilities } from "../api/attentionClient";
import {
  consumeBootOrNav,
  consumeBootOrNavSync,
  consumeNavHandoff,
  consumeNavHandoffSync,
  getNavToken,
  hasUrlMockStateParam,
} from "../api/bootFetch";
import { fetchMatters } from "../api/mattersClient";
import { useLocale } from "../i18n/locale";
import { notifyRouteSettled, type ActivityFilter } from "../routeRegistry";
import type { AttentionProjectionResponse, BridgeCapabilitiesResponse, Intervention } from "../types/attention";
import type { MatterProfileItem, MattersListResponse } from "../types/matters";
import { queueEntries, requestStatus } from "../utils/attention";
import { localized } from "../utils/matterCopy";
import { AttentionQueue, type QueueSelection } from "./AttentionQueue";
import { AttentionPanels } from "./IgnoredRequests";
import { useRequestIgnore } from "./RequestIgnore";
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
} from "./ToolTrace";

export type ActivityPlace = {
  id: string;
  event?: string;
  filter: "all" | ActivityFilter;
  query: string;
  source: string;
  limit: number;
  filtersOpen: boolean;
  top?: number;
};

export interface ActivityVisit {
  saved?: ActivityPlace;
  onOpen: (place: ActivityPlace, turn?: number) => void;
}

export interface OverviewActivityProps {
  mockState: string | null;
  tick: number;
  onBusy: (busy: boolean) => void;
  onStatusChange: (status: { hasAnyError: boolean; lastUpdatedIso: string }) => void;
  onMatter: OverviewProps["onMatter"];
  onSession: OverviewProps["onSession"];
  onSessionContext?: OverviewProps["onSessionContext"];
  activityVisit: ActivityVisit;
}

export const OverviewActivity = memo(function OverviewActivity({
  mockState,
  tick,
  onBusy,
  onStatusChange,
  onMatter,
  onSession,
  onSessionContext,
  activityVisit,
}: OverviewActivityProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const mountNavTokenRef = useRef<number>(getNavToken());
  const [initialStaged] = useState<{
    feed: Feed | null;
    attention: AttentionProjectionResponse | null;
    matters: MatterProfileItem[] | null;
    bridge: BridgeCapabilitiesResponse | null;
  }>(() => {
    if (tick !== 0 || mockState || hasUrlMockStateParam()) {
      return { feed: null, attention: null, matters: null, bridge: null };
    }
    const tok = mountNavTokenRef.current;
    const bootFeed = consumeNavHandoffSync<Feed>("/api/activity", tok);
    const bootAttn = consumeNavHandoffSync<AttentionProjectionResponse>("/api/attention", tok);
    const bootMatters = consumeBootOrNavSync<MattersListResponse>("/api/matters", tok);
    const bootBridge = consumeNavHandoffSync<BridgeCapabilitiesResponse>("/api/bridge/capabilities", tok);
    return {
      feed: bootFeed,
      attention: bootAttn,
      matters: bootMatters?.matters ?? null,
      bridge: bootBridge,
    };
  });
  const [feed, setFeed] = useState<Feed | null>(initialStaged.feed);
  const [attention, setAttention] = useState<AttentionProjectionResponse | null>(initialStaged.attention);
  const [bridgeCaps, setBridgeCaps] = useState<BridgeCapabilitiesResponse | null>(initialStaged.bridge);
  const [matters, setMatters] = useState<MatterProfileItem[] | null>(initialStaged.matters);
  const [activityError, setActivityError] = useState(false);
  const [attentionError, setAttentionError] = useState(false);
  const [ledgerError, setLedgerError] = useState(false);
  const initialFeedDoneRef = useRef(Boolean(initialStaged.feed));
  const initialAttnDoneRef = useRef(Boolean(initialStaged.attention));
  const initialMattersDoneRef = useRef(Boolean(initialStaged.matters));
  const initialBridgeDoneRef = useRef(Boolean(initialStaged.bridge));
  const [origin] = useState(() => {
    if (activityVisit.saved) return activityVisit.saved;
    const params = new URLSearchParams(window.location.search);
    const id = params.getAll("session").length === 1 && params.get("session");
    return id ? { id, event: params.get("event") ?? undefined } : undefined;
  });
  const initialPosition = useRef(origin);
  const activeRow = useRef<HTMLButtonElement>(null);
  const [selected, setSelected] = useState(origin?.id ?? "");
  const [selection, setSelection] = useState<QueueSelection | null>(null);
  const [wsFilter, setWsFilter] = useState<AttentionProjectionResponse["workspaces"][number] | null>(null);
  const [triageAgentFilter, setTriageAgentFilter] = useState("");
  const [query, setQuery] = useState(activityVisit.saved?.query ?? "");
  const [source, setSource] = useState(activityVisit.saved?.source ?? "");
  const [filter, setFilter] = useState<"all" | ActivityFilter>(() => {
    const choice = activityVisit.saved?.filter ?? new URLSearchParams(window.location.search).get("filter");
    return choice === "issues" || choice === "history" ? choice : "all";
  });
  const changeFilter = (next: typeof filter) => {
    setFilter(next);
    const url = new URL(window.location.href);
    if (next === "all") url.searchParams.delete("filter");
    else url.searchParams.set("filter", next);
    window.history.replaceState(window.history.state, "", url);
  };
  const [limit, setLimit] = useState(activityVisit.saved?.limit ?? 6);
  const [sessionFiltersOpen, setSessionFiltersOpen] = useState(activityVisit.saved?.filtersOpen ?? false);
  const sessionFilterId = useId();
  const refreshAttention = useRef<() => void>(() => {});
  const ignore = useRequestIgnore(() => refreshAttention.current());

  useReadEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number | undefined;
    let firstPass = true;
    const isInitialMount = tick === 0 && !mockState && !hasUrlMockStateParam();
    const navTok = mountNavTokenRef.current;

    // Resolve Bridge independently so delayed Bridge responses are NEVER dropped (B5)
    if (initialBridgeDoneRef.current && tick === 0) {
      initialBridgeDoneRef.current = false;
    } else {
      const bridgePromise = isInitialMount
        ? consumeNavHandoff<BridgeCapabilitiesResponse>("/api/bridge/capabilities", signal, navTok).then(
            (d) => d ?? fetchBridgeCapabilities(mockState, signal),
          )
        : fetchBridgeCapabilities(mockState, signal);

      void bridgePromise
        .then((caps) => {
          if (!signal.aborted) setBridgeCaps(caps);
        })
        .catch(() => {
          if (!signal.aborted) setBridgeCaps(null);
        });
    }

    // A pre-click poll or navigation handoff must not restore an ignored row.
    let requestRevision = 0;
    const readAttention = async (allowHandoff = false) => {
      const revision = ++requestRevision;
      try {
        const initial = allowHandoff
          ? await consumeNavHandoff<AttentionProjectionResponse>("/api/attention", signal, navTok)
          : null;
        const data = initial ?? await fetchAttention(mockState, signal);
        if (!signal.aborted && revision === requestRevision) {
          setAttention(data);
          setAttentionError(false);
        }
      } catch {
        if (!signal.aborted && revision === requestRevision) setAttentionError(true);
      }
    };
    refreshAttention.current = () => void readAttention();

    const refresh = async () => {
      if (!document.hidden) {
        const allowHandoff = firstPass && isInitialMount;
        const skipFeed = firstPass && tick === 0 && initialFeedDoneRef.current;
        const skipAttn = firstPass && tick === 0 && initialAttnDoneRef.current;
        const skipMatters = firstPass && tick === 0 && initialMattersDoneRef.current;
        if (firstPass) {
          initialFeedDoneRef.current = false;
          initialAttnDoneRef.current = false;
          initialMattersDoneRef.current = false;
        }
        firstPass = false;

        const tasks: Promise<void>[] = [];
        if (!skipFeed) {
          const feedP = allowHandoff
            ? consumeNavHandoff<Feed>("/api/activity", signal, navTok).then(
                (d) => d ?? readFeed(mockState, signal),
              )
            : readFeed(mockState, signal);
          tasks.push(
            feedP
              .then((data) => {
                if (!signal.aborted) {
                  setFeed(data);
                  setActivityError(false);
                }
              })
              .catch(() => {
                if (!signal.aborted) setActivityError(true);
              }),
          );
        }
        if (!skipAttn) tasks.push(readAttention(allowHandoff));
        if (!skipMatters) {
          const mattersP = allowHandoff
            ? consumeBootOrNav<MattersListResponse>("/api/matters", signal, navTok).then(
                (d) => d ?? fetchMatters(mockState, signal),
              )
            : fetchMatters(mockState, signal);
          tasks.push(
            mattersP
              .then((data) => {
                if (!signal.aborted) {
                  setMatters(data.matters);
                  setLedgerError(false);
                }
              })
              .catch(() => {
                if (!signal.aborted) setLedgerError(true);
              }),
          );
        }

        if (tasks.length > 0) {
          await Promise.all(tasks);
        }
      }
      if (!signal.aborted) {
        onBusy(false);
        notifyRouteSettled();
        timer = window.setTimeout(refresh, 15000);
      }
    };

    const allPrimaryReady =
      tick === 0 && initialFeedDoneRef.current && initialAttnDoneRef.current && initialMattersDoneRef.current;
    if (allPrimaryReady) {
      initialFeedDoneRef.current = false;
      initialAttnDoneRef.current = false;
      initialMattersDoneRef.current = false;
      onBusy(false);
      notifyRouteSettled();
      timer = window.setTimeout(refresh, 15000);
      return () => {
        controller.abort();
        if (timer !== undefined) window.clearTimeout(timer);
      };
    }

    onBusy(true);
    void refresh();
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [tick, mockState, onBusy]);

  useEffect(() => {
    const recheck = () => {
      if (!document.hidden) refreshAttention.current();
    };
    document.addEventListener("visibilitychange", recheck);
    return () => document.removeEventListener("visibilitychange", recheck);
  }, []);

  const hasAnyError = activityError || attentionError || ledgerError;
  const lastUpdatedIso = attention?.scannedAt || feed?.scannedAt || "";

  useEffect(() => {
    onStatusChange({ hasAnyError, lastUpdatedIso });
  }, [hasAnyError, lastUpdatedIso, onStatusChange]);

  const profiles = useMemo(() => (matters ?? []).map((m) => localized(m, locale)), [matters, locale]);
  const priorities = useMemo(
    () =>
      profiles
        .filter((m) => m.statusGate !== "resolved")
        .sort(
          (a, b) =>
            Number(Boolean(b.needsMeReason)) - Number(Boolean(a.needsMeReason)) ||
            Number(b.isPinned) - Number(a.isPinned) ||
            b.updatedAt - a.updatedAt,
        ),
    [profiles],
  );
  const due = priorities.filter((m) => m.needsMeReason);
  const suggestions = priorities.filter((m) => !m.needsMeReason);
  const sessions = feed?.sessions ?? [];
  // The visible queue follows the same deadline as the menu and the reader,
  // even while the next Activity scan is in flight.
  const [ageTick, setAgeTick] = useState(0);
  const { attentionItems, nextDeadline } = useMemo(() => {
    let nextDeadline = Infinity;
    const now = Date.now();
    const ageRequest = (request: Intervention): Intervention | undefined => {
      const status = requestStatus(request, now);
      if (status === "gone") return undefined;
      if (status === "waiting" || request.kind === "question") {
        nextDeadline = Math.min(nextDeadline, request.expiresAt * 1000);
      }
      return status === request.status ? request : { ...request, status };
    };
    const attentionItems = (attention?.items ?? []).map((item) => {
      if (!item.intervention && !item.otherInterventions) return item;
      return {
        ...item,
        intervention: item.intervention && ageRequest(item.intervention),
        otherInterventions: item.otherInterventions?.map(ageRequest).filter((r) => r !== undefined),
      };
    });
    return { attentionItems, nextDeadline };
  }, [attention, ageTick]);
  useEffect(() => {
    if (!Number.isFinite(nextDeadline)) return;
    // Re-arm on ageTick if an early callback leaves the deadline unchanged.
    const age = () => setAgeTick((n) => n + 1);
    const timer = window.setTimeout(age, Math.max(0, Math.ceil(nextDeadline - Date.now())));
    document.addEventListener("visibilitychange", age);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", age);
    };
  }, [nextDeadline, ageTick]);
  const triageAgents = useMemo(
    () => Array.from(new Set(attentionItems.map((it) => it.agent).filter(Boolean))),
    [attentionItems],
  );
  const degradedSources = useMemo(() => {
    const out: string[] = [];
    const st = attention?.sourceStatus;
    if (st?.activity?.error) out.push(zh ? "活动日志" : "activity");
    if (st?.liveInbox?.error) out.push(zh ? "实时观测队列" : "live inbox");
    if (st?.goals?.error) out.push(zh ? "目标观测" : "goals");
    return out;
  }, [attention, zh]);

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

  const apps = useMemo(() => Array.from(new Set(sessions.map((s) => s.sourceApp))), [sessions]);
  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!source && !q) return sessions;
    return sessions.filter(
      (s) =>
        (!source || s.sourceApp === source) &&
        (!q ||
          [title(s), agent(s), s.workspaceLabel, ...(s.activity?.events.map((e) => e.tool) ?? [])]
            .join(" ")
            .toLowerCase()
            .includes(q)),
    );
  }, [sessions, source, query]);

  const issues = useMemo(() => matches.filter(needsReview), [matches]);
  const history = useMemo(() => matches.filter((s) => s.activity?.failures), [matches]);
  const results = filter === "issues" ? issues : filter === "history" ? history : matches;
  const showIssueFilters = filter !== "all" || issues.length > 0 || history.length > 0;
  const active = useMemo(
    () => results.find((s) => s.id === selected),
    [results, selected],
  );
  const visibleLimit = Math.max(limit, active ? results.indexOf(active) + 1 : 0);
  useLayoutEffect(() => {
    if (!initialPosition.current || !feed || (!attention && !attentionError) || (!matters && !ledgerError)) return;
    initialPosition.current = undefined;
    const row = activeRow.current;
    if (!row) return;
    row.focus({ preventScroll: true });
    const scroller = row.closest(".bh-stage");
    if (scroller && activityVisit.saved?.top != null)
      scroller.scrollTop += row.getBoundingClientRect().top - activityVisit.saved.top;
    else row.scrollIntoView({ block: "center" });
  }, [feed, attention, attentionError, matters, ledgerError, activityVisit.saved]);
  useEffect(() => {
    onSessionContext?.(active?.id ?? null);
    return () => onSessionContext?.(null);
  }, [active?.id, onSessionContext]);
  const activeLinks = useMemo(
    () => (active ? profiles.filter((m) => m.linkedSessionIds?.includes(active.id)) : []),
    [active, profiles],
  );

  const stale = attentionError || !!attention?.sourceStatus.liveInbox.error || !!attention?.sourceStatus.activity.error;
  const entries = useMemo(() => queueEntries(attentionItems, stale), [attentionItems, stale]);
  const waitingSessions = new Set(entries.filter((entry) => entry.level === "waiting").map((entry) => entry.request?.sessionId));
  const queue = (historyButton?: ReactNode) => attention && (
    <AttentionQueue
      entries={entries}
      history={historyButton}
      stale={stale}
      selection={selection}
      onSelect={setSelection}
      workspaces={attention.workspaces}
      workspaceFilter={wsFilter}
      onWorkspaceFilterChange={setWsFilter}
      agentFilter={triageAgentFilter}
      onAgentFilterChange={setTriageAgentFilter}
      agentOptions={triageAgents}
      actions={ignore}
      batchUnavailable={!!mockState || stale || attention.counts.ignored == null}
      mockState={mockState}
      bridgeCaps={bridgeCaps}
      matters={profiles}
      onMatter={onMatter}
      onSession={onSession}
    />
  );
  const reset = () => {
    setSelected("");
    setLimit(6);
  };

  const sessionFiltered = !!source || filter !== "all";
  const canFilterSessions = sessionFiltered || sessionFiltersOpen || apps.length > 1 || showIssueFilters;
  const allMatters = (
    <button type="button" onClick={() => onMatter()}>
      {zh ? "全部事项" : "All matters"}
      <ArrowRight size={14} aria-hidden="true" />
    </button>
  );
  const [expandDue, setExpandDue] = useState(false);
  const matterRows = (list: MatterProfileItem[], expanded = false) => (
    <div className="br-priorities">
      {list.slice(0, expanded ? list.length : 3).map((m) => (
        <button className="br-priority" key={m.code} onClick={() => onMatter(m.code)}>
          <span className="br-meta">
            {m.needsMeReason ? (
              <><CircleAlert size={13} />{m.needsMeReason === "blocker"
                ? (zh ? "有阻塞" : "Blocked") : (zh ? "到期跟进" : "Follow-up due")} · </>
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
              (m.needsMeReason === "wake_due" && m.wakeCondition) ||
              m.nextAction ||
              m.wakeCondition ||
              m.currentBrief ||
              m.doneWhen}
          </span>
          <ChevronRight size={16} />
        </button>
      ))}
    </div>
  );

  return (
    <>
      {(hasAnyError || degradedSources.length > 0) && (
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
      <div className="br-activity">
        {attention && (
          <div data-slot="attention-triage-workbench">
            {ignore.feedback}
            {!mockState && attention.counts.ignored !== undefined ? (
              <AttentionPanels attention={attention} actions={ignore} stale={stale} waiting={waitingSessions.size}
                onRetry={() => refreshAttention.current()} onSession={onSession}>
                {queue}
              </AttentionPanels>
            ) : queue()}
          </div>
        )}
        {due.length > 0 && (
          <section className="br-resume br-due">
            <div className="br-between br-section">
              <h2>{zh ? "需跟进的事项" : "Matters to follow up"} · {due.length}</h2>
              {allMatters}
            </div>
            {matterRows(due, expandDue)}
            {due.length > 3 && <button type="button" className="br-review-more" aria-expanded={expandDue}
              onClick={() => setExpandDue(!expandDue)}>
              {expandDue ? zh ? "收起" : "Show less" : zh ? "还有 "+(due.length-3)+" 件需跟进" : "Show "+(due.length-3)+" more follow-ups"}
            </button>}
          </section>
        )}
        <section className="br-recent">
          <div className="br-recent-head">
            <h2>{zh ? "最近会话" : "Recent sessions"}</h2>
            <div className="br-search">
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
            {canFilterSessions && (
              <button type="button" className="br-session-filter" aria-expanded={sessionFiltersOpen || sessionFiltered}
                aria-controls={sessionFilterId}
                onClick={() => {
                  if (sessionFiltered) { setSource(""); changeFilter("all"); reset(); }
                  setSessionFiltersOpen(!sessionFiltered && !sessionFiltersOpen);
                }}>
                <SlidersHorizontal size={15} aria-hidden="true" />
                {sessionFiltered ? (zh ? "清除筛选" : "Clear filters") : (zh ? "筛选" : "Filter")}
              </button>
            )}
            <button type="button" className="br-open-archive" onClick={() => onSession()}>
              {zh ? "对话归档" : "Archive"}
              <ArrowRight size={14} aria-hidden="true" />
            </button>
          </div>
          {!activityError && showIssueFilters && !sessionFiltersOpen && filter === "all" && (
            <div className="br-review-next">
              <span>{issues.length ? (zh ? "最后一步报错或中断" : "The last step failed or stopped")
                : (zh ? "有过报错，结果待核对" : "Recorded errors to review")} · {issues.length || history.length}</span>
              <button type="button" onClick={() => {
                const first = issues[0] || history[0];
                if (!first) return;
                changeFilter(issues.length ? "issues" : "history");
                setLimit(6);
                setSelected(first.id);
                window.requestAnimationFrame(() => {
                  const row = document.querySelector<HTMLElement>(".br-recent .br-row[aria-expanded=true]");
                  row?.focus({ preventScroll: true });
                  row?.scrollIntoView({block:"nearest"});
                });
              }}>{zh ? "检查第一条" : "Inspect first trace"} <ArrowRight size={14} aria-hidden="true" /></button>
            </div>
          )}
          <div id={sessionFilterId} className="br-between br-filters" hidden={!canFilterSessions || !(sessionFiltersOpen || sessionFiltered)}>
            {showIssueFilters && <div className="br-segments">
              {(["all", "issues", "history"] as const).map((key, i) => (
                (key === "all" || key === filter || [matches, issues, history][i].length > 0) && <button
                  key={key}
                  aria-pressed={filter === key}
                  onClick={() => {
                    changeFilter(key);
                    reset();
                  }}
                >
                  {(zh ? ["全部", "末尾异常", "有过报错"] : ["All", "Check last step", "Any error"])[i]}{" "}
                  <span>{[matches, issues, history][i].length}</span>
                </button>
              ))}
            </div>}
            <div className="br-search">
              {(apps.length > 1 || source) && <select
                value={source}
                aria-label="Agent"
                onChange={(e) => {
                  setSource(e.target.value);
                  reset();
                }}
              >
                <option value="">{zh ? "所有 Agent" : "All agents"}</option>
                {source && !apps.includes(source) && <option value={source}>{names[source] ?? source}</option>}
                {apps.map((app) => (
                  <option key={app} value={app}>
                    {names[app] ?? app}
                  </option>
                ))}
              </select>}
            </div>
          </div>
          <div className="br-rows">
            {results.slice(0, visibleLimit).map((s) => (
              <Fragment key={s.id}>
                <button
                  ref={s.id === active?.id ? activeRow : undefined}
                  type="button" className="br-row" title={s.activity?.failures
                    ? zh ? "查看报错原因和后续结果" : "Review errors and subsequent results"
                    : zh ? "展开或收起调用追踪" : "Toggle tool trace"}
                  aria-expanded={s.id === active?.id}
                  onClick={() => setSelected(s.id === active?.id ? "" : s.id)}
                >
                  <span className="br-agent">{agent(s)}</span>
                  <strong>{title(s)}</strong>
                  <span title={s.workspaceLabel}>{workspace(s, zh)}</span>
                  <span className={needsReview(s) ? "br-alert" : ""}>
                    {needsReview(s) && <CircleAlert size={14} />}
                    {s.activity?.failures && !needsReview(s)
                      ? zh ? s.activity.failures + " 次报错" : s.activity.failures + (s.activity.failures === 1 ? " error" : " errors")
                      : stateLabel(s, zh)}
                  </span>
                  <span>
                    {s.activity?.failures && !needsReview(s) ? stateLabel(s, zh)
                      : s.activity?.latest?.tool === "agent"
                      ? zh
                        ? "接口请求"
                        : "API request"
                      : s.activity?.latest?.tool || "—"}
                  </span>
                  <time>{when(s.lastModifiedIso, zh)}</time>
                  <ChevronRight size={14} className="br-row-caret" aria-hidden="true" />
                </button>
                {s.id === active?.id && (
                  <section className="br-session-trace" aria-label={zh ? "调用追踪" : "Tool trace"}>
                    <TracePanel session={s} links={activeLinks} onMatter={onMatter} onSession={onSession}
                      preferErrors={filter === "history"}
                      focus={origin?.id === s.id ? origin.event : undefined} stale={activityError} refresh={tick}
                      onReadFailure={(turn, event) => activityVisit.onOpen({
                        id: s.id, event, query, source, filter, limit: visibleLimit,
                        filtersOpen: sessionFiltersOpen, top: activeRow.current?.getBoundingClientRect().top,
                      }, turn)} />
                  </section>
                )}
              </Fragment>
            ))}
            {!feed && !activityError && <p role="status">{zh ? "正在读取会话…" : "Loading sessions…"}</p>}
            {feed && !results.length && <p>{sessions.length
              ? zh ? "没有符合条件的会话" : "No matching sessions"
              : zh ? "暂无最近会话" : "No recent sessions"}</p>}
          </div>
          {results.length > visibleLimit && (
            <button className="br-more" onClick={() => setLimit(visibleLimit + 12)}>
              {zh ? "显示更多" : "Show more"}
            </button>
          )}
        </section>
        {suggestions.length > 0 && (
          <section className="br-resume br-suggestions">
            <div className="br-between br-section">
              <h2>{zh ? "接着做" : "Pick up where you left off"}</h2>
              {allMatters}
            </div>
            {matterRows(suggestions)}
          </section>
        )}
      </div>
    </>
  );
});

export default OverviewActivity;
