import { formatUtcMinute } from "../../utils/formatters";
import "../../i18n/registerUsage";
import { useState, useEffect } from "react";
import { ArrowLeft, RefreshCw } from "lucide-react";
import { fetchUsageDashboard } from "../../api/usageClient";
import type { CheckupGaps, CheckupViewResponse } from "../../types/checkup";
import { fetchCheckup, fetchCheckupGaps } from "../../api/checkupClient";
import { readUrlMockState, appendMockStateParam } from "../../api/client";
import { fetchMatters } from "../../api/mattersClient";
import { buildCorrelationHeaders, parseServerTimingHeader } from "../../utils/observability";
import { useLocale } from "../../i18n/locale";
import { ScanGaps } from "../manage/ScanGaps";
import { RegressionCard } from "../manage/RegressionCard";
import { useClipboardCopy } from "../manage/useClipboardCopy";
import { UsageBreakdown } from "../usage/UsageBreakdown";
import { formatCurrency, formatTokens } from "../usage/format";
import type { Project } from "../architecture/projectEvidence";
import { read, timeAt, useAnswer, type QueryState } from "./data";
import type { Question, CheckFilter } from "./question";

function Pending({ state }: { state: QueryState<unknown> }) {
  const zh = useLocale() === "zh-CN";
  return state.error ? (
    <div role="alert">
      {zh ? "读取失败，暂时无法回答。" : "Could not read the source."}{" "}
      <button type="button" className="ask-link" onClick={state.retry}>
        {zh ? "重试" : "Retry"}
      </button>
    </div>
  ) : (
    <p role="status">{zh ? "正在读取本机记录…" : "Reading local records…"}</p>
  );
}

export function UsageAnswer({
  plan,
  adjust,
}: {
  plan: Question;
  adjust: (change: Partial<Question>) => void;
}) {
  const locale = useLocale(),
    zh = locale === "zh-CN";
  const [group, groupBy] = useState(plan.group);
  const [metric, measure] = useState(plan.metric);
  const [range, change] = useState(plan.range);
  const [row, inspect] = useState("");
  useEffect(() => {
    adjust({ group, metric, range });
  }, [adjust, group, metric, range]);
  const [offset, move] = useState(0);
  const dates = range === "custom" ? plan.dates : undefined;
  const needsRange = range === "custom" && !dates;
  const all = useAnswer(needsRange ? null : JSON.stringify([range, dates]), (signal) =>
    fetchUsageDashboard({ range, ...dates, limit: 8 }, signal),
  );
  const detail = useAnswer(row ? JSON.stringify([range, row, offset, group]) : null, (signal) =>
    fetchUsageDashboard(
      {
        range,
        ...dates,
        limit: 8,
        offset,
        [group]: row,
      },
      signal,
    ),
  );
  const d = all.value;
  if (!needsRange && !d) return <Pending state={all} />;
  if (dates && d && (d.startDate !== dates.start || d.endDate !== dates.end)) {
    return (
      <p role="alert">
        {zh
          ? "记录的日期与指定范围不符，无法给出可靠统计。"
          : "The returned dates differ from the requested range. Totals are unavailable."}
      </p>
    );
  }
  const items = detail.value?.logs;
  const title = group === "model" ? row : d?.byWorkspace.find((w) => w.workspaceId === row)?.workspaceLabel;
  return (
    <section className="ask-usage">
      <div className="ask-between">
        <h2>
          {needsRange
            ? zh
              ? "没能确定日期，请选择时间范围。"
              : "Couldn’t determine the dates. Choose a time range."
            : d?.startDate === d?.endDate
              ? d?.startDate
              : `${d?.startDate} – ${d?.endDate}`}
        </h2>
        <select
          aria-label={zh ? "选择时间范围" : "Time range"}
          value={range}
          onChange={(e) => {
            change(e.target.value as typeof range);
            inspect("");
            move(0);
          }}
        >
          {plan.range === "custom" && (
            <option value="custom" disabled={!plan.dates}>
              {plan.dates ? (zh ? "指定日期" : "Custom dates") : zh ? "选择范围" : "Choose range"}
            </option>
          )}
          {(["today", "24h", "7d", "14d", "30d", "all"] as const).map((v, i) => (
            <option key={v} value={v}>
              {
                (zh
                  ? ["今天", "近 24 小时", "近 7 天", "近 14 天", "近 30 天", "全部"]
                  : ["Today", "Last 24 hours", "Last 7 days", "Last 14 days", "Last 30 days", "All time"])[i]
              }
            </option>
          ))}
        </select>
      </div>
      {d && !row && d.summary.totalRequests > 0 && (
        <UsageBreakdown
          data={d}
          locale={locale}
          metric={metric}
          group={group}
          currency={d.currency}
          rates={d.exchangeRates}
          disabled={false}
          onMetric={measure}
          onGroup={groupBy}
          onInspect={(id) => {
            inspect(id);
            move(0);
          }}
        />
      )}
      {d && !d.summary.totalRequests && (
        <p>{zh ? "所选时间内没有可用的请求记录。" : "No request records in this range."}</p>
      )}
      {d && !!row && (
        <>
          <button className="ask-link" type="button" onClick={() => inspect("")}>
            <ArrowLeft size={14} />
            {zh ? "返回比较" : "Back to comparison"}
          </button>
          <h3>
            {title} · {items?.total ?? "…"} {zh ? "条请求" : "requests"}
          </h3>
          {!items ? (
            <Pending state={detail} />
          ) : (
            <>
              {items.items.map((item) => (
                <details key={item.id} className="ask-detail">
                  <summary>
                    {timeAt(item.tsMs, true)} · {item.model} · {formatTokens(item.totalTokens)}{" "}
                    {zh ? "个 token" : "tokens"}
                  </summary>
                  <p>
                    {item.agentLabel} · {item.workspaceLabel} ·{" "}
                    {item.pricingMatch === "unknown"
                      ? zh
                        ? "无单价"
                        : "Unpriced"
                      : formatCurrency(item.costUsd, d.currency, d.exchangeRates)}
                  </p>
                  <small>
                    {zh ? "输入" : "Input"} {item.inputTokens} · {zh ? "输出" : "Output"} {item.outputTokens}{" "}
                    · {zh ? "缓存读取" : "Cached"} {item.cacheReadTokens}
                  </small>
                </details>
              ))}
              {items.total > 8 && (
                <div className="ask-pager">
                  <button type="button" onClick={() => move(offset - 8)} disabled={!offset}>
                    {zh ? "上页" : "Previous"}
                  </button>
                  <span>
                    {offset + 1}–{Math.min(offset + 8, items.total)} / {items.total}
                  </span>
                  <button type="button" onClick={() => move(offset + 8)} disabled={offset + 8 >= items.total}>
                    {zh ? "下页" : "Next"}
                  </button>
                </div>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}

export function HealthAnswer({ plan }: { plan: Question }) {
  const zh = useLocale() === "zh-CN";
  const [choice, show] = useState<CheckFilter>(plan.checks);
  const gapsOnly = choice === "missing";
  const state = useAnswer<CheckupGaps | CheckupViewResponse>(gapsOnly ? "gaps" : "health", (signal) =>
    gapsOnly ? fetchCheckupGaps(undefined, signal) : fetchCheckup(undefined, signal),
  );
  const [limit, setLimit] = useState(5);
  const { copiedKey, handleCopyText } = useClipboardCopy();
  const data = state.value;
  if (!data) return <Pending state={state} />;
  if (!data.hasSnapshot)
    return (
      <p>
        {zh ? "还没有体检快照，本次没有启动扫描。" : "No Checkup snapshot is available. No scan was started."}
      </p>
    );
  const full = "decisionGroups" in data ? data : undefined;
  const items = full
    ? [...full.lowRiskBundle.items, ...full.decisionGroups.flatMap((group) => group.items)]
    : [];
  const high = items.filter((r) => r.severity === "high");
  const protectedItems = items.filter((r) => r.provenance?.reverseLocked);
  const active = choice === "priority" ? (high.length ? "high" : "all") : choice;
  const current = active === "protected" ? protectedItems : active === "high" ? high : items;
  const incomplete = !!(
    data.summary.scanIncomplete ||
    data.scanFailures?.length ||
    data.weeklyDelta.scanIncomplete
  );
  const names = {
    all: zh ? "全部" : "All",
    high: zh ? "高风险" : "High risk",
    protected: zh ? "受保护" : "Protected",
    missing: zh ? "未查完" : "Incomplete",
    history: zh ? "历史回测" : "Regressions",
  };
  return (
    <section className="ask-health">
      <div className="ask-between">
        <h2>
          {active === "missing"
            ? incomplete
              ? zh
                ? "有项目未能核实"
                : "Some checks are incomplete"
              : zh
                ? "快照中没有失败记录"
                : "No failed probes in this snapshot"
            : active === "history"
              ? zh
                ? "历史修复候选"
                : "Historical candidates"
              : active === "high"
                ? zh
                  ? `先看 ${high.length} 项高风险`
                  : `Start with ${high.length} high-risk findings`
                : zh
                  ? `${names[active]} · ${current.length} 项`
                  : `${names[active]} · ${current.length} findings`}
        </h2>
        <button type="button" className="ask-link" onClick={state.retry}>
          <RefreshCw size={14} />
          {zh ? "重读快照" : "Reload snapshot"}
        </button>
      </div>
      <p className="ask-caption">
        {formatUtcMinute(data.scannedAt)} ·{" "}
        {zh ? "读取上次结果，未重新扫描。" : "Last recorded findings. No new scan."}
        {data.overdue && (zh ? " 这份快照已过期。" : " This snapshot is out of date.")}
      </p>
      <div className="ask-controls">
        {(["high", "all", "protected", "missing", "history"] as const).map((k) => (
          <button
            key={k}
            type="button"
            aria-pressed={active === k}
            onClick={() => {
              show(k);
              setLimit(5);
            }}
          >
            {names[k]}{" "}
            {
              {
                all: data.summary.totalActiveCount,
                high: data.summary.highSeverityCount,
                protected: data.summary.reverseLockedCount,
                missing: data.summary.scanFailureCount,
                history: null,
              }[k]
            }
          </button>
        ))}
      </div>
      {active === "missing" ? (
        <ScanGaps data={data} expanded />
      ) : active === "history" ? (
        full?.regressionReview ? (
          <RegressionCard review={full.regressionReview} copiedKey={copiedKey} onCopy={handleCopyText} />
        ) : (
          <p>{zh ? "本次没有历史修复记录。" : "No history in this snapshot."}</p>
        )
      ) : (
        <>
          {incomplete && (
            <button className="ask-link" type="button" onClick={() => show("missing")}>
              {zh ? "扫描不完整，查看缺口" : "Incomplete scan · Inspect gaps"}
            </button>
          )}
          {current.slice(0, limit).map((item) => (
            <details className="ask-detail" key={item.findingKey}>
              <summary>{item.title}</summary>
              <p>{item.summary}</p>
              {item.displayPath && <code>{item.displayPath}</code>}
              {item.provenance?.reverseLocked && (
                <small>{zh ? "受保护，需手动确认。" : "Protected. Manual review required."}</small>
              )}
              {item.suggestedAction && <p>{item.suggestedAction}</p>}
            </details>
          ))}
          {current.length > limit && (
            <button className="ask-link" type="button" onClick={() => setLimit((n) => n + 10)}>
              {zh ? "查看更多" : "Show more"} · {current.length - limit}
            </button>
          )}
        </>
      )}
    </section>
  );
}

export function LatencyAnswer() {
  const zh = useLocale() === "zh-CN";
  const state = useAnswer("latency", (signal) =>
    Promise.all(
      [
        ["manage/inventory?usage=0", "配置清单", "Inventory"],
        ["manage/usage-telemetry", "使用情况", "Usage"],
        ["checkup?view=summary", "体检摘要", "Checkup summary"],
        ["observer/status", "观测器", "Observer"],
        ["bridge/capabilities", "终端功能", "Terminal capabilities"],
      ].map(async ([path, cn, en]) => {
        const start = performance.now();
        try {
          const { headers } = buildCorrelationHeaders({ Accept: "application/json" });
          const response = await fetch(appendMockStateParam("/api/" + path), {
            cache: "no-store",
            headers,
            signal,
          });
          const serverTiming = parseServerTimingHeader(response.headers.get("Server-Timing"));
          const bytes = await response.arrayBuffer();
          const valid = response.ok && JSON.parse(new TextDecoder().decode(bytes))?.ok !== false;
          return {
            cn,
            en,
            ms: valid ? Math.round(performance.now() - start) : null,
            serverMs: valid ? serverTiming.totalMs : null,
            size: bytes.byteLength,
          };
        } catch {
          return { cn, en, ms: null, serverMs: null, size: 0 };
        }
      }),
    ),
  );
  const readings = state.value;
  if (!readings) return <Pending state={state} />;
  const ms = readings[0].ms;
  const peak = Math.max(1, ...readings.map((r) => r.ms ?? 0));
  const hasServerTiming = readings.some((r) => r.serverMs !== null);
  return (
    <section>
      <div className="ask-between">
        <h2>
          {ms == null
            ? zh
              ? "配置清单未返回"
              : "Inventory unavailable"
            : zh
              ? `配置清单用时 ${ms}\u00a0ms`
              : `Inventory took ${ms}\u00a0ms`}
        </h2>
        <button type="button" className="ask-link" onClick={state.retry}>
          <RefreshCw size={15} />
          {zh ? "重新测量" : "Measure again"}
        </button>
      </div>
      <p>
        {hasServerTiming
          ? zh
            ? "首屏只需要配置清单。以下请求并行发起，不能把用时相加。显示客户端往返用时与服务端处理用时（Server-Timing），不含界面渲染。"
            : "Only inventory is required for the first view. These requests run concurrently. Shows client round-trip and server processing time (Server-Timing), excluding rendering."
          : zh
            ? "首屏只需要配置清单。以下请求并行发起，不能把用时相加。测量包含传输和解析，不含界面渲染。"
            : "Only inventory is required for the first view. These requests run concurrently. Times include transfer and decoding, not rendering."}
      </p>
      {readings.map((row) => (
        <div className={`ask-reading${hasServerTiming ? " has-server-timing" : ""}`} key={row.en}>
          <span>{zh ? row.cn : row.en}</span>
          <meter max={peak} value={row.ms ?? 0} aria-label={zh ? row.cn : row.en} />
          <b>{row.ms == null ? (zh ? "不可用" : "Unavailable") : `${row.ms}\u00a0ms`}</b>
          {hasServerTiming && (
            <small className="ask-server-ms">
              {row.serverMs == null
                ? "—"
                : zh
                  ? `服务 ${row.serverMs}\u00a0ms`
                  : `server ${row.serverMs}\u00a0ms`}
            </small>
          )}
          <small className="ask-size">
            {row.size < 1024 ? `${row.size}\u00a0B` : `${(row.size / 1024).toFixed(1)}\u00a0KiB`}
          </small>
        </div>
      ))}
    </section>
  );
}

export function ProjectAnswer({ plan }: { plan: Question }) {
  const zh = useLocale() === "zh-CN";
  const [all, showAll] = useState(false);
  const url =
    "architecture?" +
    new URLSearchParams({ view: "project", lang: zh ? "zh-CN" : "en", q: all ? "" : plan.topic });
  const source = useAnswer(url, (signal) => read<Project | { available: false }>(url, signal));
  const d = source.value;
  if (!d) return <Pending state={source} />;
  if (!d.available) return <p>{zh ? "当前服务没有可读取的项目记录。" : "The project is unavailable."}</p>;
  return (
    <section>
      <h2>
        {d.name} · {d.topics.length} {zh ? "个相关主题" : "matching topics"}
      </h2>
      {!d.topics.length && (
        <p>
          {zh
            ? "没有匹配的记录，不能据此断定功能不存在。"
            : "No notes matched. This does not establish absence."}
        </p>
      )}
      {d.topics.map((topic) => (
        <details key={topic.id} className="ask-detail" open={d.topics.length === 1}>
          <summary>{topic.label}</summary>
          <p>{topic.decision}</p>
          {topic.pitfall && (
            <p>
              {zh ? "以前遇到过的问题" : "Past issue"} · {topic.pitfall}
            </p>
          )}
          <p>{topic.check}</p>
          {topic.files.map((f) => (
            <code key={f.name}>
              {f.name}
              {f.line ? " · " + f.line : ""}
              {!f.present ? (zh ? " · 未找到" : " · Missing") : ""}
            </code>
          ))}
        </details>
      ))}
      {!all && d.topics.length < d.count && (
        <button type="button" className="ask-link" onClick={() => showAll(true)}>
          {zh ? "列出全部记录" : "Show all notes"}
        </button>
      )}
    </section>
  );
}

export function MatterAnswer({ practice }: { practice: boolean }) {
  const zh = useLocale() === "zh-CN";
  const state = useAnswer("matters", (signal) => fetchMatters(readUrlMockState(), signal));
  const [limit, reveal] = useState(5);
  if (!state.value) return <Pending state={state} />;
  const items = state.value.matters
    .filter((m) => (practice ? m.isReviewDue : m.statusGate !== "resolved"))
    .sort((a, b) => Number(!!b.needsMeReason) - Number(!!a.needsMeReason) || b.updatedAt - a.updatedAt);
  return (
    <section>
      <h2>
        {practice ? (zh ? "到期复习" : "Due for review") : zh ? "待跟进的事项" : "Open work"} · {items.length}
      </h2>
      {items.slice(0, limit).map((m) => (
        <details key={m.id} className="ask-detail">
          <summary>{m.displayTitle}</summary>
          {m.currentBrief && <p>{m.currentBrief}</p>}
          {m.latestBlockerSummary && <p>{m.latestBlockerSummary}</p>}
          {m.nextAction && (
            <p>
              {zh ? "下一步" : "Next"} · {m.nextAction}
            </p>
          )}
          <a
            href={appendMockStateParam(
              "/matters?matter=" + encodeURIComponent(m.code) + "&lang=" + (zh ? "zh-CN" : "en"),
            )}
          >
            {zh ? "查看事项和依据" : "Inspect sources"}
          </a>
        </details>
      ))}
      {items.length > limit && (
        <button className="ask-link" type="button" onClick={() => reveal((n) => n + 10)}>
          {zh ? "查看更多" : "Show more"}
        </button>
      )}
    </section>
  );
}

export function LiveAnswer() {
  const zh = useLocale() === "zh-CN";
  const state = useAnswer("server", (signal) =>
    read<{
      available: boolean;
      pid: number;
      port: number;
      sampledAt: number;
      active: Record<string, number>;
      recent: { at: number; group: string; status: number; durationMs: number }[];
    }>("architecture", signal),
  );
  const d = state.value;
  if (!d) return <Pending state={state} />;
  if (!d.available) return <p>{zh ? "没有实时服务数据。" : "Live activity is unavailable."}</p>;
  const active = Object.values(d.active).reduce((a, b) => a + b, 0);
  return (
    <section>
      <div className="ask-between">
        <h2>{zh ? `本地服务正在处理 ${active} 个请求` : `${active} requests in progress`}</h2>
        <button className="ask-link" type="button" onClick={state.retry}>
          <RefreshCw size={14} />
          {zh ? "再看一次" : "Refresh"}
        </button>
      </div>
      <p>
        {timeAt(d.sampledAt)} · PID {d.pid} · {zh ? "端口" : "Port"} {d.port}
      </p>
      {d.recent.slice(0, 6).map((r, i) => (
        <div className="ask-reading" key={i}>
          <time>{timeAt(r.at)}</time>
          <strong>{r.group}</strong>
          <span>HTTP {r.status}</span>
          <span>{r.durationMs} ms</span>
        </div>
      ))}
    </section>
  );
}
