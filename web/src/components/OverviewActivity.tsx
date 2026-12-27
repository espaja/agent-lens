import "../i18n/registerAttention";
import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, ArrowUpRight, ChevronRight, CircleAlert, Clock3, Pin, Search } from "lucide-react";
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
import { notifyRouteSettled } from "../routeRegistry";
import type { AttentionProjectionResponse, BridgeCapabilitiesResponse } from "../types/attention";
import type { MatterProfileItem, MattersListResponse } from "../types/matters";
import { localized } from "../utils/matterCopy";
import { AttentionEvidence } from "./AttentionEvidence";
import { AttentionQueue } from "./AttentionQueue";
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

export interface OverviewActivityProps {
  mockState: string | null;
  tick: number;
  onBusy: (busy: boolean) => void;
  onStatusChange: (status: { hasAnyError: boolean; lastUpdatedIso: string }) => void;
  onMatter: OverviewProps["onMatter"];
  onSession: OverviewProps["onSession"];
}

export const OverviewActivity = memo(function OverviewActivity({
  mockState,
  tick,
  onBusy,
  onStatusChange,
  onMatter,
  onSession,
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
  const [selected, setSelected] = useState("");
  const [selectedAttentionKey, setSelectedAttentionKey] = useState("");
  const [wsFilter, setWsFilter] = useState("");
  const [triageAgentFilter, setTriageAgentFilter] = useState("");
  const [query, setQuery] = useState("");
  const [source, setSource] = useState("");
  const [filter, setFilter] = useState<"all" | "issues" | "history">("all");
  const [limit, setLimit] = useState(6);
  const panel = useRef<HTMLDivElement>(null);
  const evidenceRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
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
        if (!skipAttn) {
          const attnP = allowHandoff
            ? consumeNavHandoff<AttentionProjectionResponse>("/api/attention", signal, navTok).then(
                (d) => d ?? fetchAttention(mockState, signal),
              )
            : fetchAttention(mockState, signal);
          tasks.push(
            attnP
              .then((data) => {
                if (!signal.aborted) {
                  setAttention(data);
                  setAttentionError(false);
                }
              })
              .catch(() => {
                if (!signal.aborted) setAttentionError(true);
              }),
          );
        }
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

  const handleSelectAttention = (compositeKey: string) => {
    setSelectedAttentionKey(compositeKey);
    if (typeof window !== "undefined" && window.innerWidth <= 900) {
      window.requestAnimationFrame(() =>
        evidenceRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }),
      );
    }
  };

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
  const active = useMemo(
    () => results.find((s) => s.id === selected) ?? results.find(needsReview) ?? results[0],
    [results, selected],
  );
  const recent = sessions[0];
  const activeLinks = useMemo(
    () => (active ? profiles.filter((m) => m.linkedSessionIds?.includes(active.id)) : []),
    [active, profiles],
  );

  const focusSession = (session: Session) => {
    setSelected(session.id);
    window.requestAnimationFrame(() => panel.current?.scrollIntoView({ block: "nearest" }));
  };
  const reset = () => {
    setSelected("");
    setLimit(6);
  };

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
      <div>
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
                links={activeLinks}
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
      </div>
    </>
  );
});

export default OverviewActivity;
