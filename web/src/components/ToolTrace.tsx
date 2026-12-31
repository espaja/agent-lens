import { useEffect, useState } from "react";
import { ArrowRight, ArrowUpRight, ChevronLeft, ChevronRight, CircleAlert, Terminal } from "lucide-react";
import { fetchSnapshot, readUrlMockState } from "../api/client";
import { useLocale } from "../i18n/locale";
import type { MatterProfileItem } from "../types/matters";
import type { AttentionActivityEvent as Event, AttentionSessionActivity as Activity } from "../types/attention";
import type { SessionSummary } from "../types/lens";
import { names, timeOf, when } from "../utils/timeLabels";
import { ActivityFailures } from "./ActivityFailures";

export { names, timeOf, when };

export type Session = Pick<
  SessionSummary,
  "id" | "title" | "sourceApp" | "lastModifiedIso" | "workspaceLabel"
> & { archivedAt?: number | null; activity?: Activity | null };
export type Feed = { scannedAt: string; sessions: Session[] };
export type OverviewProps = {
  mockState: string | null;
  onMatter: (code?: string) => void;
  onSession: (
    id?: string,
    diagnose?: boolean,
    event?: string,
    turn?: number | "latest",
    reading?: { ref: string; revision: string },
    attention?: string,
    clearing?: string,
  ) => void;
  onOpenCheckup?: () => void;
  onSessionContext?: (id: string | null) => void;
};

export const agent = (s: Session) => names[s.sourceApp] || s.sourceApp;
export const title = (s: Session) => s.title.replace(/^\[(Codex|Claude|Pi)\]\s*/i, "");
export const needsReview = (s: Session) => ["failure", "interrupted"].includes(s.activity?.state || "");
const failed = (e: Event) => !["returned", "unknown", "probe"].includes(e.result);

export function stateLabel(s: Session, zh: boolean) {
  switch (s.activity?.state) {
    case "failure":
      return zh ? "最后一步报错" : "Last step failed";
    case "interrupted":
      return zh ? "已中断" : "Interrupted";
    case "reply":
      return zh ? "已回复" : "Replied";
    case "request":
      return zh ? "收到请求" : "Request received";
    case "call":
      return zh ? "发起调用" : "Tool called";
    case "result":
      return zh ? "调用已返回" : "Tool returned";
    default:
      return zh ? "无事件记录" : "No events";
  }
}

function resultLabel(e: Event, zh: boolean) {
  switch (e.result) {
    case "permission":
      return zh ? "权限受限" : "Permission denied";
    case "timeout":
      return zh ? "超时" : "Timed out";
    case "request_failed":
      return zh ? "请求失败" : "Request failed";
    case "error":
      return zh ? "报错" : "Error";
    case "probe":
      return zh ? "探测未命中" : "No match";
    case "returned":
      return zh ? "已返回" : "Returned";
    default:
      return zh ? "仅记录调用" : "Call recorded";
  }
}

export function workspace(s: Session, zh: boolean) {
  return s.workspaceLabel === "Unbound workspace"
    ? zh
      ? "未关联项目"
      : "No project"
    : s.workspaceLabel.split("/").at(-1);
}

function eventKey(e: Event) {
  return e.key ?? [e.at, e.step ?? "", e.tool].join("|");
}

export function TracePanel({
  session: s,
  links,
  onMatter,
  onSession,
  focus,
  onReadFailure,
  stale: feedStale,
  refresh,
  preferErrors,
}: Partial<Pick<OverviewProps, "onMatter" | "onSession">> & {
  session: Session;
  links?: MatterProfileItem[];
  focus?: string | null;
  onReadFailure?: (turn?: number, key?: string) => void;
  stale?: boolean;
  refresh?: number;
  preferErrors?: boolean;
}) {
  const zh = useLocale() === "zh-CN";
  const a = s.activity;
  const events = a?.events ?? [];
  const [cursor, setCursor] = useState<Event | null>(() => events.find((e) => eventKey(e) === focus) ?? null);
  const [chosenError, chooseError] = useState(cursor && !failed(cursor) ? undefined : focus);
  const [showCalls, setShowCalls] = useState(() =>
    (!!cursor && !failed(cursor)) || (!focus && !preferErrors && a?.state === "interrupted"));
  const current = (cursor && events.find((e) => eventKey(e) === eventKey(cursor))) ??
    a?.latest ?? events.at(-1);
  const index = current ? events.findIndex((e) => eventKey(e) === eventKey(current)) : -1;
  const lastError = a?.latestFailure;
  const latest = a?.latest ?? events.at(-1);
  const alert = needsReview(s);
  const [peek, setPeek] = useState(false);
  const canReview = !!lastError && !readUrlMockState();
  const related = onMatter && links?.map((m) => (
    <button className="br-related" key={m.id} onClick={() => onMatter(m.code)}>
      {m.displayTitle}
      <ArrowUpRight size={14} />
    </button>
  ));
  if (canReview && !showCalls) {
    return (
      <article className="br-inspector br-error-inspector">
        <ActivityFailures session={s} selected={chosenError} choose={chooseError}
          onRead={onReadFailure ?? (onSession ? turn => onSession(s.id, false, undefined, turn) : undefined)}
          stale={feedStale} refresh={refresh}
          onTrace={() => {
            setCursor(null);
            setShowCalls(true);
          }} />
        {related}
      </article>
    );
  }
  const tools = new Map<string, { count: number; last: number }>();
  events.forEach((event, i) => {
    if (event.tool === "agent" || event.tool === "command") return;
    tools.set(event.tool, { count: (tools.get(event.tool)?.count ?? 0) + 1, last: i });
  });
  const frequent = [...tools].sort((a, b) => b[1].count - a[1].count).slice(0, 3);

  const inspect = (idx: number) => setCursor(events[idx] ?? null);
  return (
    <article className="br-inspector">
      <div className="br-between">
        <span className={alert ? "br-alert" : "br-muted"}>
          {alert ? <CircleAlert size={15} /> : <Terminal size={15} />}
          {stateLabel(s, zh)}
        </span>
        <span className="br-muted">
          {agent(s)} · {workspace(s, zh)}
        </span>
      </div>
      {onSession && <h3>{title(s)}</h3>}
      {current && a ? (
        <>
          <div className="br-readout">
            <strong title={current.tool}>{current.tool === "agent" ? agent(s) : current.tool}</strong>
            <span className={failed(current) ? "br-alert" : ""}>
              {resultLabel(current, zh)}
              {current.code != null && (zh ? " · 退出码 " : " · Exit code ") + current.code}
            </span>
            {!cursor && latest && failed(latest) && a.streak > 1 && (
              <span className="br-alert">× {a.streak}</span>
            )}
          </div>
          <div className="br-trace">
            <div className="br-bars" aria-hidden="true">
              {events.map((e, i) => (
                <i key={i} className={failed(e) ? "is-error" : ""} data-current={index === i} />
              ))}
            </div>
            <input
              type="range"
              min="0"
              max={Math.max(0, events.length - 1)}
              value={Math.max(0, index)}
              aria-label={zh ? "逐步查看调用" : "Explore events"}
              aria-valuetext={current.tool + " · " + resultLabel(current, zh)}
              onChange={(e) => inspect(Number(e.target.value))}
            />
          </div>
          <div className="br-between br-scrub">
            <button
              disabled={index <= 0}
              onClick={() => inspect(index - 1)}
              aria-label={zh ? "上一步" : "Previous event"}
            >
              <ChevronLeft size={16} />
            </button>
            <span>
              {current.step != null
                ? (zh ? "步骤 " : "Step ") + current.step
                : index >= 0
                  ? index + 1 + " / " + events.length
                  : resultLabel(current, zh)}
              {" · "}
              {timeOf(current.at, true)}
              {current.end && current.end !== current.at && " → " + timeOf(current.end, true)}
            </span>
            <button
              disabled={index >= events.length - 1}
              onClick={() => inspect(index + 1)}
              aria-label={zh ? "下一步" : "Next event"}
            >
              <ChevronRight size={16} />
            </button>
          </div>
          {frequent.length > 0 && (
            <div className="br-tools">
              {frequent.map(([tool, stat]) => (
                <button
                  key={tool}
                  onClick={() => inspect(stat.last)}
                  title={(zh ? "跳到最近一次调用 " : "Go to last call of ") + tool}
                >
                  <span>{tool}</span> ×{stat.count}
                </button>
              ))}
            </div>
          )}
          <div className="br-between br-meta">
            <span>
              {zh ? `展示 ${events.length} / ${a.total} 条事件` : `${events.length} of ${a.total} events`}
              {a.partial && (zh ? " · 部分记录" : " · Partial")}
            </span>
            {cursor && <button onClick={() => setCursor(null)}>{zh ? "回到最新" : "Latest"}</button>}
            {canReview && <button type="button" onClick={() => {
              if (cursor && failed(cursor)) chooseError(eventKey(cursor));
              setShowCalls(false);
            }}>
              {cursor && failed(cursor) ? zh ? "查看这次报错" : "Review this error" : zh ? "返回报错记录" : "Back to errors"}
            </button>}
          </div>
        </>
      ) : (
        <p className="br-muted">
          {zh ? "最近的记录里没有可显示的工具调用。" : "No tool calls in the available records."}
        </p>
      )}
      {related}
      {peek && <Exchange session={s} />}
      {onSession && (
        <div className="br-actions">
          <button className="br-primary" onClick={() => onSession(s.id, true, current && eventKey(current))}>
            {zh ? "查看诊断" : "Inspect session"}
            <ArrowUpRight size={14} />
          </button>
          {s.archivedAt !== undefined && (
            <button aria-expanded={peek} onClick={() => setPeek(!peek)}>
              {peek ? (zh ? "收起预览" : "Close preview") : zh ? "最近问答" : "Last turn"}
            </button>
          )}
          <button onClick={() => onReadFailure ? onReadFailure(undefined, chosenError ?? undefined) : onSession(s.id)}>
            {zh ? "会话复盘" : "Review session"}
            <ArrowRight size={14} />
          </button>
        </div>
      )}
    </article>
  );
}

function Exchange({ session }: { session: Session }) {
  const zh = useLocale() === "zh-CN";
  const [data, setData] = useState<{
    turn: number;
    question: string;
    answer: string | null;
    partial: boolean;
  } | null>();
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    fetch("/api/activity/preview?id=" + encodeURIComponent(session.id), { signal, cache: "no-store" })
      .then((response) => (response.ok ? response.json() : { preview: null }))
      .then((result) => {
        if (!signal.aborted) setData(result.preview ?? null);
      })
      .catch(() => {
        if (!signal.aborted) setData(null);
      });
    return () => controller.abort();
  }, [session.id, session.lastModifiedIso]);
  return (
    <div className="br-exchange">
      {data === undefined ? (
        zh ? (
          "正在读取…"
        ) : (
          "Reading…"
        )
      ) : data === null ? (
        zh ? (
          "暂无可预览的本机对话。"
        ) : (
          "No local preview available."
        )
      ) : (
        <>
          <strong>
            {zh ? `第 ${data.turn} 轮提问` : `Request · Turn ${data.turn}`}
            {data.partial && (zh ? " · 部分记录" : " · Partial")}
          </strong>
          <p>{data.question}</p>
          <strong>{agent(session)}</strong>
          <p>{data.answer || (zh ? "这轮暂未记录回复。" : "No reply recorded for this turn.")}</p>
        </>
      )}
    </div>
  );
}

export async function readFeed(mockState: string | null, signal: AbortSignal): Promise<Feed> {
  if (mockState) return fetchSnapshot(signal, { mockState });
  const res = await fetch("/api/activity", { signal, cache: "no-store" });
  if (!res.ok) throw new Error(String(res.status));
  return res.json();
}
