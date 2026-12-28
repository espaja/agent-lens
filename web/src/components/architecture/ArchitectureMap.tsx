import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, Check, RefreshCw } from "lucide-react";
import { appendMockStateParam } from "../../api/client";
import { fetchCheckupSummary } from "../../api/checkupClient";
import { useLocale } from "../../i18n/locale";
import { useRovingTabs } from "../ui/useRovingTabs";
import type { TopNavRoute } from "../BountyTopBar";
import { ProjectAnswers } from "./ProjectAnswers";

type Station = "service" | "sessions" | "overview" | "matters" | "config";
const modes = ["project", "changes", "live"] as const;
const destinations: Partial<Record<Station, TopNavRoute>> = {
  sessions: "sessions",
  overview: "overview",
  matters: "matters",
  config: "manage",
};
const labelsEn = {
  records: "Local logs",
  service: "Local server",
  sessions: "Sessions",
  overview: "Overview",
  matters: "Matters",
  config: "Config",
};
const labelsZh = {
  records: "本机记录",
  service: "本地服务",
  sessions: "会话",
  overview: "概览",
  matters: "事项",
  config: "配置",
};
type Counts = Partial<Record<Station, number>>;
interface Sample {
  available: true;
  pid: number;
  port: number;
  python: string;
  maintenance: boolean | null;
  uptimeSec: number;
  sampledAt: number;
  active: Counts;
  totals: Counts;
  recent: { group: Station; area?: string; at: number; status: number; durationMs: number }[];
}
const total = (data: Counts) => Object.values(data).reduce((n, v) => n + (v ?? 0), 0);
const timeOf = (ms: number, now: number) => {
  const date = new Date(ms);
  const time = date.toLocaleTimeString("en-GB", { hour12: false });
  return date.toDateString() === new Date(now).toDateString() ? time : date.toLocaleDateString() + " " + time;
};

function useRuntime(enabled: boolean, tick: number) {
  const [sample, setSample] = useState<Sample | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "mock" | "offline">("loading");
  useEffect(() => {
    if (!enabled) {
      setSample(null);
      setState("loading");
      return;
    }
    let controller: AbortController | undefined;
    let timer: number | undefined;
    const stop = () => {
      controller?.abort();
      controller = undefined;
      window.clearTimeout(timer);
    };
    const read = async () => {
      stop();
      if (document.hidden) {
        setSample(null);
        setState("loading");
        return;
      }
      const current = new AbortController();
      controller = current;
      const deadline = window.setTimeout(() => current.abort(), 4500);
      try {
        const res = await fetch(appendMockStateParam("/api/architecture"), {
          cache: "no-store",
          signal: current.signal,
        });
        if (!res.ok) throw Error();
        const data: Sample | { available: false; mockOnly?: boolean } = await res.json();
        if (controller !== current) return;
        if (!data.available) {
          setSample(null);
          setState(data.mockOnly ? "mock" : "offline");
          return;
        }
        setSample(data);
        setState("ready");
      } catch {
        if (controller !== current) return;
        setState("offline");
        setSample(null);
      } finally {
        window.clearTimeout(deadline);
      }
      if (controller === current) timer = window.setTimeout(read, 3000);
    };
    document.addEventListener("visibilitychange", read);
    void read();
    return () => {
      stop();
      document.removeEventListener("visibilitychange", read);
    };
  }, [enabled, tick]);
  return { sample, state };
}

export function ArchitectureMap({ onNavigate }: { onNavigate?: (route: TopNavRoute) => void }) {
  const zh = useLocale() === "zh-CN";
  const labels = zh ? labelsZh : labelsEn;
  const [mode, setMode] = useState<(typeof modes)[number]>(() => {
    const view = new URLSearchParams(window.location.search).get("view");
    return view === "runtime" ? "live" : view === "changes" ? "changes" : "project";
  });
  const [liveStation, setLiveStation] = useState<Station>("service");
  const [tick, refresh] = useState(0);
  const [probe, setProbe] = useState<"busy" | "read" | "empty" | "failed" | null>(null);
  const probeRequest = useRef<AbortController | null>(null);
  const root = useRef<HTMLElement>(null);
  const [inView, setInView] = useState(true);
  const [tabVisible, setTabVisible] = useState(!document.hidden);
  const visible = inView && tabVisible;
  const live = mode === "live";
  const { sample, state } = useRuntime(live && visible, tick);
  const target = destinations[liveStation];
  function switchMode(value: (typeof modes)[number]) {
    if (mode === value) return;
    const url = new URL(window.location.href);
    url.searchParams.set("view", value === "live" ? "runtime" : value);
    url.searchParams.delete("topic");
    window.history.replaceState(window.history.state, "", url);
    probeRequest.current?.abort();
    setMode(value);
    setProbe(null);
  }
  const tabs = useRovingTabs({ tabs: modes, activeTab: mode, onSelect: switchMode });
  useEffect(() => {
    const observer = new IntersectionObserver(([entry]) => setInView(entry.isIntersecting));
    if (root.current) observer.observe(root.current);
    const change = () => setTabVisible(!document.hidden);
    document.addEventListener("visibilitychange", change);
    return () => {
      observer.disconnect();
      document.removeEventListener("visibilitychange", change);
      probeRequest.current?.abort();
    };
  }, []);

  function choose(id: Station) {
    setLiveStation(id);
    probeRequest.current?.abort();
    setProbe(null);
  }
  const runProbe = async () => {
    probeRequest.current?.abort();
    const controller = new AbortController();
    probeRequest.current = controller;
    setProbe("busy");
    try {
      const check = await fetchCheckupSummary(undefined, controller.signal);
      if (controller.signal.aborted) return;
      setLiveStation("config");
      setProbe(check.hasSnapshot ? "read" : "empty");
    } catch {
      if (controller.signal.aborted) return;
      setProbe("failed");
    }
    refresh((n) => n + 1);
  };

  const titles = zh
    ? ["查已有功能", "看改动影响", "运行实况"]
    : ["Find existing work", "Review changes", "Live activity"];
  return (
    <section ref={root} className="arch-map" data-guide-section="architecture" data-slot="architecture-map">
      <div className="arch-head">
        <h1>{zh ? "看懂这个项目" : "Inside this project"}</h1>
        <div role="tablist" aria-label={zh ? "项目问题" : "Explore the project"} className="arch-modes">
          {modes.map((id, i) => (
            <button key={id} type="button" {...tabs.getTabProps(id)} onClick={() => switchMode(id)}>
              {titles[i]}
            </button>
          ))}
        </div>
      </div>
      <div className="arch-board" {...tabs.getPanelProps(mode)}>
        <ProjectAnswers
          zh={zh}
          enabled={!live}
          impact={mode === "changes"}
          onInspectLive={() => switchMode("live")}
          onReview={() => switchMode("changes")}
        />
        {live &&
          (sample ? (
            <>
              <div className="arch-now">
                <h2>
                  {total(sample.active) === 0
                    ? zh
                      ? "服务已响应，当前没有在途请求"
                      : "Server responded. No requests in flight."
                    : zh
                      ? `正在处理 ${total(sample.active)} 个请求`
                      : `${total(sample.active)} requests in progress`}
                </h2>
                <span className="arch-fresh" data-ready="true">
                  {timeOf(sample.sampledAt, sample.sampledAt)} · {zh ? "每 3 秒更新" : "3s refresh"}
                </span>
              </div>
              <div
                className="arch-groups"
                role="group"
                aria-label={zh ? "按功能查看已完成请求" : "Filter completed requests by area"}
              >
                {(["service", "overview", "sessions", "matters", "config"] as Station[]).map((group) => {
                  const value = group === "service" ? total(sample.totals) : (sample.totals[group] ?? 0);
                  const active = group === "service" ? total(sample.active) : (sample.active[group] ?? 0);
                  return (
                    <button
                      key={group}
                      type="button"
                      data-module={group}
                      onClick={() => choose(group)}
                      aria-pressed={liveStation === group}
                    >
                      <span>{group === "service" ? (zh ? "全部" : "All") : labels[group]}</span>
                      <strong>{value}</strong>
                      {active > 0 && <small>{zh ? `${active} 处理中` : `${active} active`}</small>}
                      <i
                        aria-hidden="true"
                        style={{ width: (value / Math.max(1, total(sample.totals))) * 100 + "%" }}
                      />
                    </button>
                  );
                })}
              </div>
              <RuntimePanel
                sample={sample}
                station={liveStation}
                labels={labels}
                zh={zh}
                probe={probe}
                runProbe={runProbe}
                choose={choose}
              />
              {target && onNavigate && (
                <button className="inspect-open" type="button" onClick={() => onNavigate(target)}>
                  {zh ? "打开" : "Open "}
                  {labels[liveStation]}
                  <ArrowUpRight size={14} />
                </button>
              )}
            </>
          ) : (
            <div className="arch-reading" role="status">
              <h2>
                {state === "mock"
                  ? zh
                    ? "示例模式"
                    : "Sample mode"
                  : state === "offline"
                    ? zh
                      ? "暂时读不到服务状态"
                      : "Server data unavailable"
                    : zh
                      ? "正在读取本地进程…"
                      : "Reading the local process…"}
              </h2>
              <p>
                {zh
                  ? "获得新数据后才会显示进程和请求数。"
                  : "Process and traffic data require a live sample."}
              </p>
              {state === "offline" && (
                <button type="button" className="wb-btn-ghost" onClick={() => refresh((n) => n + 1)}>
                  {zh ? "重试" : "Retry"}
                </button>
              )}
            </div>
          ))}
      </div>
    </section>
  );
}

function RuntimePanel({
  sample,
  station,
  labels,
  zh,
  probe,
  runProbe,
  choose,
}: {
  sample: Sample;
  station: Station;
  labels: Record<Station, string>;
  zh: boolean;
  probe: "busy" | "read" | "empty" | "failed" | null;
  runProbe: () => void;
  choose: (station: Station) => void;
}) {
  const all = station === "service";
  const areas: Record<string, string> = zh
    ? {
        "recent-work": "近期工作",
        activity: "活动记录",
        attention: "提醒",
        usage: "用量",
        conversations: "聊天记录",
        sessions: "会话诊断",
        snapshot: "会话索引",
        preview: "文件预览",
        postmortem: "复盘",
        matters: "事项",
        intake: "借鉴评估",
        replay: "回放",
        goals: "目标",
        checkup: "体检",
        manage: "配置清单",
        observer: "观察器",
        skills: "技能",
        rules: "规则",
        hooks: "钩子",
        audit: "审查",
        bundle: "配置包",
        bridge: "终端连接",
      }
    : {
        "recent-work": "Recent work",
        activity: "Activity",
        attention: "Attention",
        usage: "Usage",
        conversations: "Conversations",
        sessions: "Session detail",
        snapshot: "Session index",
        preview: "File preview",
        postmortem: "Postmortem",
        matters: "Matters",
        intake: "Review practices",
        replay: "Replay",
        goals: "Goals",
        checkup: "Checkup",
        manage: "Config inventory",
        observer: "Observer",
        skills: "Skills",
        rules: "Rules",
        hooks: "Hooks",
        audit: "Audit",
        bundle: "Bundle",
        bridge: "Terminal bridge",
      };
  const count = all ? total(sample.totals) : (sample.totals[station] ?? 0);
  const active = all ? total(sample.active) : (sample.active[station] ?? 0);
  const visible = sample.recent.filter((e) => all || e.group === station).slice(0, 5);
  const seconds = sample.uptimeSec;
  const elapsed = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map((n) => String(n).padStart(2, "0"))
    .join(":");
  const status =
    sample.maintenance === null
      ? zh
        ? "未知"
        : "Unknown"
      : sample.maintenance
        ? zh
          ? "运行中"
          : "Alive"
        : zh
          ? "已停"
          : "Stopped";
  return (
    <section className="arch-reading arch-runtime">
      <div className="arch-runtime-head">
        <div>
          <h2>
            {all ? (zh ? "全部请求" : "All requests") : labels[station]}
            <span className="arch-metric">
              {zh ? `处理中 ${active} · 已完成 ${count}` : `${active} in progress · ${count} completed`}
            </span>
          </h2>
          <p className="arch-meta">
            <span>
              PID {sample.pid} · :{sample.port}
            </span>
            <span>Python {sample.python}</span>
            <span>
              {zh ? "已运行" : "Uptime"} {elapsed}
            </span>
            <span>
              {zh ? "提醒线程" : "Reminder worker"} · {status}
            </span>
          </p>
        </div>
        <button type="button" className="wb-btn-ghost" disabled={probe === "busy"} onClick={runProbe}>
          {probe === "read" || probe === "empty" ? <Check size={14} /> : <RefreshCw size={14} />}
          {zh ? "试读体检快照" : "Read Checkup snapshot"}
        </button>
      </div>
      {probe && (
        <p role="status">
          {probe === "read"
            ? zh
              ? "快照已读取，没有重新扫描。"
              : "Snapshot read without scanning."
            : probe === "empty"
              ? zh
                ? "配置已响应，还没有快照。"
                : "Config responded. No snapshot yet."
              : probe === "failed"
                ? zh
                  ? "快照读取失败。"
                  : "Could not read snapshot."
                : zh
                  ? "读取中…"
                  : "Reading…"}
        </p>
      )}
      <div className="arch-recent">
        {visible.map((e, i) => (
          <button
            type="button"
            key={`${e.group}-${e.at}-${e.status}-${e.durationMs}-${visible.slice(0, i).filter((v) => v.at === e.at && v.group === e.group).length}`}
            onClick={() => choose(e.group)}
          >
            <time>{timeOf(e.at, sample.sampledAt)}</time>
            <strong>
              {areas[e.area || ""] ||
                (e.group === "service" ? (zh ? "其他接口" : "Other API") : labels[e.group])}
            </strong>
            <span data-error={e.status >= 400}>HTTP {e.status}</span>
            <span>{e.durationMs} ms</span>
          </button>
        ))}
        {!visible.length && (
          <p>
            {zh
              ? "最近的记录里还没有符合条件的已完成请求。"
              : "No matching completed requests in recent history."}
          </p>
        )}
      </div>
      <p className="arch-note">
        {zh
          ? "统计本次服务启动后的 API 请求。显示最近 16 条中的至多 5 条。本页状态轮询和健康检查除外。接口活动无法证明助手仍在执行。"
          : "API calls since server startup, showing up to five of the last 16. Excludes status and health polls. Activity alone cannot confirm that an agent is running."}
      </p>
    </section>
  );
}
