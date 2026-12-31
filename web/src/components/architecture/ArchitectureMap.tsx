import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, Check, Download, RefreshCw } from "lucide-react";
import { hasUrlMockStateParam } from "../../api/bootFetch";
import { appendMockStateParam } from "../../api/client";
import { fetchCheckupSummary } from "../../api/checkupClient";
import {
  downloadSanitizedDiagnostics,
  fetchObservabilitySummary,
  type LatencyMetrics,
  type LogLevel,
  type ObservabilitySummaryResponse,
  type OverrideSource,
  type WebVitalMetricName,
  type WebVitalRating,
} from "../../api/observabilityClient";
import { useLocale } from "../../i18n/locale";
import {
  applySummaryConfig,
  buildCorrelationHeaders,
  captureObservabilityReadToken,
  extractResponseCorrelation,
  isAbortLikeError,
  isObservabilityReadCurrent,
  notifyObservabilityReadFailed,
  recordApiError,
  trackAction,
  updateLogLevelPreference,
  updateTelemetryPreference,
  useObservabilityConfig,
} from "../../utils/observability";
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
  overview: "工作台",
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

const LOG_LEVELS: readonly LogLevel[] = ["DEBUG", "INFO", "WARNING", "ERROR"];
const VITAL_ORDER: readonly WebVitalMetricName[] = ["LCP", "INP", "CLS", "FCP", "TTFB"];

const formatMs = (value: number | null | undefined) =>
  typeof value === "number" && Number.isFinite(value) ? `${value.toFixed(1)}\u00a0ms` : "—";

const formatBytes = (bytes: number | null | undefined) => {
  const n = typeof bytes === "number" && Number.isFinite(bytes) && bytes >= 0 ? bytes : 0;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)}\u00a0MiB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)}\u00a0KiB`;
  return `${Math.round(n)}\u00a0B`;
};

const formatVitalValue = (metric: WebVitalMetricName, value: number) =>
  metric === "CLS" ? value.toFixed(3) : `${Math.round(value)}\u00a0ms`;

function overrideSourceLabel(source: OverrideSource, zh: boolean): string {
  if (source === "cli") return zh ? "由命令行参数覆盖" : "Overridden by CLI flag";
  if (source === "env") return zh ? "由环境变量覆盖" : "Overridden by env var";
  if (source === "file") return zh ? "来自 settings.json" : "From settings.json";
  return zh ? "默认值" : "Default";
}

function vitalRatingLabel(rating: WebVitalRating, zh: boolean): string {
  if (rating === "good") return zh ? "良好" : "Good";
  if (rating === "needs-improvement") return zh ? "需改进" : "Needs improvement";
  return zh ? "较差" : "Poor";
}

function traceReasonLabel(reason: string, zh: boolean): string {
  const norm = (reason || "").trim().toLowerCase();
  if (
    norm === "slow_error" ||
    norm === "slow+error" ||
    norm === "error+slow" ||
    norm === "slow_and_error"
  ) {
    return zh ? "慢请求与错误" : "Slow & error";
  }
  if (norm === "slow") return zh ? "慢请求" : "Slow";
  if (norm === "error") return zh ? "错误" : "Error";
  return reason || (zh ? "已记录" : "Recorded");
}

type ObsSummaryState = "loading" | "ready" | "unavailable" | "mock";

function useRuntime(enabled: boolean, tick: number) {
  const [sample, setSample] = useState<Sample | null>(null);
  const [obsSummary, setObsSummary] = useState<ObservabilitySummaryResponse | null>(null);
  const [obsState, setObsState] = useState<ObsSummaryState>("loading");
  const [state, setState] = useState<"loading" | "ready" | "mock" | "offline">("loading");
  useEffect(() => {
    if (!enabled) {
      setSample(null);
      setObsSummary(null);
      setObsState("loading");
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
        setObsSummary(null);
        setObsState("loading");
        setState("loading");
        return;
      }
      if (hasUrlMockStateParam()) {
        setSample(null);
        setObsSummary(null);
        setObsState("mock");
        setState("mock");
        return;
      }
      const current = new AbortController();
      controller = current;
      const deadline = window.setTimeout(() => current.abort(), 4500);
      const archUrl = appendMockStateParam("/api/architecture");
      const archStartedAt = typeof performance !== "undefined" ? performance.now() : 0;
      const corr = buildCorrelationHeaders({ Accept: "application/json" });
      const obsReadToken = captureObservabilityReadToken();

      const archTask = (async (): Promise<Sample | { available: false; mockOnly?: boolean } | null> => {
        try {
          const res = await fetch(archUrl, {
            cache: "no-store",
            headers: corr.headers,
            signal: current.signal,
          });
          const elapsedMs = typeof performance !== "undefined" ? performance.now() - archStartedAt : 0;
          if (!res.ok) {
            const resolvedCorr = extractResponseCorrelation(res, corr);
            recordApiError({
              url: archUrl,
              status: res.status,
              code: "http_error",
              durationMs: elapsedMs,
              requestId: resolvedCorr.requestId,
              traceId: resolvedCorr.traceId,
            });
            return null;
          }
          return (await res.json()) as Sample | { available: false; mockOnly?: boolean };
        } catch (err) {
          if (!isAbortLikeError(err)) {
            const elapsedMs = typeof performance !== "undefined" ? performance.now() - archStartedAt : 0;
            recordApiError({
              url: archUrl,
              status: 0,
              code: "network_error",
              durationMs: elapsedMs,
              requestId: corr.requestId,
              traceId: corr.traceId,
            });
          }
          return null;
        }
      })();

      const obsTask = fetchObservabilitySummary(current.signal)
        .then((summary) => ({ ok: true as const, summary, aborted: false }))
        .catch((err: unknown) => ({ ok: false as const, summary: null, aborted: isAbortLikeError(err) }));

      try {
        const [archData, obsOutcome] = await Promise.all([archTask, obsTask]);
        if (controller !== current) return;

        if (obsOutcome.ok && obsOutcome.summary) {
          if (isObservabilityReadCurrent(obsReadToken) && applySummaryConfig(obsOutcome.summary, obsReadToken)) {
            setObsSummary(obsOutcome.summary);
            setObsState(
              obsOutcome.summary.mockOnly ? "mock" : obsOutcome.summary.available ? "ready" : "unavailable",
            );
          }
        } else if (!obsOutcome.aborted && isObservabilityReadCurrent(obsReadToken)) {
          notifyObservabilityReadFailed(obsReadToken);
          setObsSummary(null);
          setObsState("unavailable");
        }

        if (!archData) {
          setState("offline");
          setSample(null);
        } else if (!archData.available) {
          setSample(null);
          setState(archData.mockOnly ? "mock" : "offline");
        } else {
          setSample(archData);
          setState("ready");
        }
      } finally {
        window.clearTimeout(deadline);
      }
      if (controller === current && !hasUrlMockStateParam()) {
        timer = window.setTimeout(read, 3000);
      }
    };
    document.addEventListener("visibilitychange", read);
    void read();
    return () => {
      stop();
      document.removeEventListener("visibilitychange", read);
    };
  }, [enabled, tick]);
  return { sample, obsSummary, obsState, state };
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
  const { sample, obsSummary, obsState, state } = useRuntime(live && visible, tick);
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
    trackAction("guide_mode_change", value);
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
    trackAction("checkup_probe");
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
                obsSummary={obsSummary}
                obsState={obsState}
                station={liveStation}
                labels={labels}
                zh={zh}
                probe={probe}
                runProbe={runProbe}
                choose={choose}
                onRefreshSummary={() => refresh((n) => n + 1)}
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
                {state === "mock"
                  ? zh
                    ? "示例模式下仅展示只读状态，不写入本地日志、链路追踪或统计文件。"
                    : "Sample mode is read-only: local logs, traces, and telemetry are not written to disk."
                  : zh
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

type SettingNoticeState =
  | { kind: "log_saved"; level: LogLevel; backedUp: boolean }
  | { kind: "log_overridden"; effectiveLevel: LogLevel; source: OverrideSource }
  | { kind: "log_failed" }
  | { kind: "telemetry_saved"; effectiveEnabled: boolean }
  | { kind: "telemetry_overridden"; effectiveEnabled: boolean; source: OverrideSource }
  | { kind: "telemetry_failed" }
  | null;

type ExportStatusState =
  | { kind: "idle" }
  | { kind: "busy" }
  | { kind: "done"; filename: string; bytes: number; truncated: boolean }
  | { kind: "error" };

function RuntimePanel({
  sample,
  obsSummary,
  obsState,
  station,
  labels,
  zh,
  probe,
  runProbe,
  choose,
  onRefreshSummary,
}: {
  sample: Sample;
  obsSummary: ObservabilitySummaryResponse | null;
  obsState: ObsSummaryState;
  station: Station;
  labels: Record<Station, string>;
  zh: boolean;
  probe: "busy" | "read" | "empty" | "failed" | null;
  runProbe: () => void;
  choose: (station: Station) => void;
  onRefreshSummary: () => void;
}) {
  const obs = useObservabilityConfig();
  const [exportState, setExportState] = useState<ExportStatusState>({ kind: "idle" });
  const [settingNotice, setSettingNotice] = useState<SettingNoticeState>(null);

  const activeMetrics: LatencyMetrics | null = obsSummary
    ? station === "service"
      ? obsSummary.metrics.overall
      : obsSummary.metrics.byGroup[station] ?? obsSummary.metrics.overall
    : null;
  const errorTotal = activeMetrics ? activeMetrics.errors4xx + activeMetrics.errors5xx : 0;
  const filteredTraces = (obsSummary?.recentTraces ?? []).filter(
    (trace) => station === "service" || trace.routeGroup === station,
  );
  const effectiveLogLevel = obs.configLoaded ? obs.logLevel : obsSummary?.config.logLevel ?? "INFO";
  const effectiveLogSource = obs.configLoaded
    ? obs.logLevelSource
    : obsSummary?.config.logLevelSource ?? "default";
  const effectiveTelemetryEnabled = obs.configLoaded
    ? obs.telemetryEnabled
    : obsSummary?.config.telemetryEnabled ?? false;
  const effectiveTelemetrySource = obs.configLoaded
    ? obs.telemetrySource
    : obsSummary?.config.telemetrySource ?? "default";
  const isMockReadOnly = Boolean(
    obs.mockOnly || obs.urlMockState || hasUrlMockStateParam() || obsSummary?.mockOnly,
  );
  const logLevelLocked = isMockReadOnly || effectiveLogSource === "cli" || effectiveLogSource === "env";
  const telemetryLocked =
    isMockReadOnly || effectiveTelemetrySource === "cli" || effectiveTelemetrySource === "env";

  const handleLogLevelChange = async (nextLevel: LogLevel) => {
    if (logLevelLocked || obs.saving || nextLevel === effectiveLogLevel) return;
    setSettingNotice(null);
    try {
      const res = await updateLogLevelPreference(nextLevel);
      if (res.overriddenFields.includes("logLevel")) {
        setSettingNotice({
          kind: "log_overridden",
          effectiveLevel: res.config.logLevel,
          source: res.config.logLevelSource,
        });
      } else {
        setSettingNotice({
          kind: "log_saved",
          level: res.config.logLevel,
          backedUp: Boolean(res.backupPath),
        });
      }
      onRefreshSummary();
    } catch {
      setSettingNotice({ kind: "log_failed" });
    }
  };

  const handleTelemetryToggle = async (next: boolean) => {
    if (telemetryLocked || obs.saving || next === effectiveTelemetryEnabled) return;
    setSettingNotice(null);
    try {
      const res = await updateTelemetryPreference(next);
      if (res.overriddenFields.includes("telemetryEnabled")) {
        setSettingNotice({
          kind: "telemetry_overridden",
          effectiveEnabled: res.config.telemetryEnabled,
          source: res.config.telemetrySource,
        });
      } else {
        setSettingNotice({
          kind: "telemetry_saved",
          effectiveEnabled: res.config.telemetryEnabled,
        });
      }
      onRefreshSummary();
    } catch {
      setSettingNotice({ kind: "telemetry_failed" });
    }
  };

  const handleExportDiagnostics = async () => {
    if (exportState.kind === "busy") return;
    setExportState({ kind: "busy" });
    try {
      const result = await downloadSanitizedDiagnostics();
      trackAction("diagnostics_export");
      const anyTruncated = Boolean(
        result.truncated.logs ||
          result.truncated.traces ||
          result.truncated.telemetry ||
          result.truncated.summary,
      );
      setExportState({
        kind: "done",
        filename: result.filename,
        bytes: result.bytes,
        truncated: anyTruncated,
      });
    } catch {
      setExportState({ kind: "error" });
    }
  };

  const settingNoticeIsError =
    settingNotice?.kind === "log_failed" || settingNotice?.kind === "telemetry_failed";

  const settingNoticeText = (() => {
    if (!settingNotice) return null;
    if (settingNotice.kind === "log_failed") {
      return zh ? "日志级别保存失败，请重试。" : "Could not save log level. Please retry.";
    }
    if (settingNotice.kind === "telemetry_failed") {
      return zh ? "本地统计设置保存失败，请重试。" : "Could not update local telemetry setting.";
    }
    if (settingNotice.kind === "log_saved") {
      return settingNotice.backedUp
        ? zh
          ? `日志级别已更新为 ${settingNotice.level}（已备份原配置）。`
          : `Log level saved as ${settingNotice.level} (previous settings backed up).`
        : zh
          ? `日志级别已更新为 ${settingNotice.level}。`
          : `Log level saved as ${settingNotice.level}.`;
    }
    if (settingNotice.kind === "log_overridden") {
      return zh
        ? `已写入配置文件，但当前运行${overrideSourceLabel(settingNotice.source, true)}（生效值：${settingNotice.effectiveLevel}）。`
        : `Saved to settings.json, but ${overrideSourceLabel(settingNotice.source, false).toLowerCase()} (effective: ${settingNotice.effectiveLevel}).`;
    }
    if (settingNotice.kind === "telemetry_overridden") {
      const effLabel = settingNotice.effectiveEnabled ? (zh ? "开启" : "On") : zh ? "关闭" : "Off";
      return zh
        ? `已写入配置文件，但当前运行${overrideSourceLabel(settingNotice.source, true)}（生效值：${effLabel}）。`
        : `Saved to settings.json, but ${overrideSourceLabel(settingNotice.source, false).toLowerCase()} (effective: ${effLabel}).`;
    }
    return settingNotice.effectiveEnabled
      ? zh
        ? "已开启本地使用统计（仅保存在本机）。"
        : "Local telemetry enabled (stored locally only)."
      : zh
        ? "已关闭本地使用统计。"
        : "Local telemetry disabled.";
  })();

  const vitalEntries = obsSummary
    ? VITAL_ORDER.filter((name) => Boolean(obsSummary.telemetry.webVitals[name])).map((name) => ({
        name,
        stat: obsSummary.telemetry.webVitals[name]!,
      }))
    : [];
  const all = station === "service";
  const areas: Record<string, string> = zh
    ? {
        "recent-work": "工作回顾",
        activity: "运行动态",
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
            <span>{e.durationMs}\u00a0ms</span>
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
      {obsSummary && obsSummary.available && activeMetrics && (
        <div className="arch-obs" data-slot="observability-panel">
          <div className="arch-obs-head">
            <div>
              <h3>{zh ? "诊断与延迟统计" : "Diagnostics & latency"}</h3>
              <p className="arch-obs-sub">
                {station === "service"
                  ? zh
                    ? `全部接口 · 已采样 ${activeMetrics.sampleCount} 条（共 ${activeMetrics.requests} 次）`
                    : `All routes · ${activeMetrics.sampleCount} sampled (${activeMetrics.requests} total)`
                  : zh
                    ? `${labels[station]} · 已采样 ${activeMetrics.sampleCount} 条（共 ${activeMetrics.requests} 次）`
                    : `${labels[station]} · ${activeMetrics.sampleCount} sampled (${activeMetrics.requests} total)`}
              </p>
            </div>
            <button
              type="button"
              className="wb-btn-ghost"
              disabled={exportState.kind === "busy"}
              onClick={() => void handleExportDiagnostics()}
            >
              <Download size={14} aria-hidden="true" />
              {exportState.kind === "busy"
                ? zh
                  ? "正在导出…"
                  : "Exporting…"
                : zh
                  ? "导出脱敏诊断包"
                  : "Export sanitized diagnostics"}
            </button>
          </div>

          {exportState.kind === "done" && (
            <p role="status" className="arch-obs-status">
              {zh
                ? `已下载 ${exportState.filename}（${formatBytes(exportState.bytes)}）${exportState.truncated ? " · 已按 2\u00a0MiB 上限截断较早记录" : ""}。`
                : `Downloaded ${exportState.filename} (${formatBytes(exportState.bytes)})${exportState.truncated ? " · oldest records trimmed to 2\u00a0MiB cap" : ""}.`}
            </p>
          )}
          {exportState.kind === "error" && (
            <p role="alert" className="arch-obs-status is-error">
              {zh
                ? "脱敏诊断包导出失败，请稍后重试。"
                : "Could not export sanitized diagnostics bundle."}
            </p>
          )}

          <div className="arch-obs-metrics" role="list" aria-label={zh ? "延迟分位与错误计数" : "Latency percentiles and errors"}>
            <div className="arch-obs-stat" role="listitem">
              <span>p50</span>
              <strong>{formatMs(activeMetrics.p50Ms)}</strong>
            </div>
            <div className="arch-obs-stat" role="listitem">
              <span>p95</span>
              <strong>{formatMs(activeMetrics.p95Ms)}</strong>
            </div>
            <div className="arch-obs-stat" role="listitem">
              <span>p99</span>
              <strong>{formatMs(activeMetrics.p99Ms)}</strong>
            </div>
            <div className="arch-obs-stat" role="listitem">
              <span>{zh ? "峰值" : "Max"}</span>
              <strong>{formatMs(activeMetrics.maxMs)}</strong>
            </div>
            <div className="arch-obs-stat" role="listitem" data-tone={errorTotal > 0 ? "danger" : undefined}>
              <span>{zh ? "错误" : "Errors"}</span>
              <strong>{errorTotal}</strong>
            </div>
            <div className="arch-obs-stat" role="listitem" data-tone={activeMetrics.slowRequests > 0 ? "warn" : undefined}>
              <span>{zh ? "慢请求" : "Slow"}</span>
              <strong>{activeMetrics.slowRequests}</strong>
            </div>
          </div>

          <div className="arch-obs-controls">
            <label className="arch-obs-control">
              <span>{zh ? "日志级别" : "Log level"}</span>
              <select
                aria-label={zh ? "日志级别" : "Log level"}
                value={effectiveLogLevel}
                disabled={logLevelLocked || obs.saving}
                title={overrideSourceLabel(effectiveLogSource, zh)}
                onChange={(e) => void handleLogLevelChange(e.target.value as LogLevel)}
              >
                {LOG_LEVELS.map((lvl) => (
                  <option key={lvl} value={lvl}>
                    {lvl}
                  </option>
                ))}
              </select>
              {logLevelLocked && (
                <small>{overrideSourceLabel(effectiveLogSource, zh)}</small>
              )}
            </label>

            <div className="arch-obs-control">
              <span>{zh ? "本地使用统计" : "Local telemetry"}</span>
              <div
                role="group"
                className="arch-obs-toggle"
                aria-label={zh ? "本地使用统计" : "Local telemetry"}
              >
                <button
                  type="button"
                  aria-pressed={!effectiveTelemetryEnabled}
                  disabled={telemetryLocked || obs.saving}
                  onClick={() => void handleTelemetryToggle(false)}
                >
                  {zh ? "关闭" : "Off"}
                </button>
                <button
                  type="button"
                  aria-pressed={effectiveTelemetryEnabled}
                  disabled={telemetryLocked || obs.saving}
                  onClick={() => void handleTelemetryToggle(true)}
                >
                  {zh ? "开启" : "On"}
                </button>
              </div>
              {telemetryLocked && (
                <small>{overrideSourceLabel(effectiveTelemetrySource, zh)}</small>
              )}
            </div>
          </div>

          {settingNoticeText && (
            <p
              role={settingNoticeIsError ? "alert" : "status"}
              className={`arch-obs-status${settingNoticeIsError ? " is-error" : ""}`}
            >
              {settingNoticeText}
            </p>
          )}

          <div className="arch-obs-storage">
            <span>
              {zh ? "本地日志目录" : "Local logs"}: <code>{obsSummary.config.logsDisplayDir}</code>
            </span>
            <span>
              {zh ? "占用空间" : "Disk usage"}:{" "}
              <strong>{formatBytes(obsSummary.storage.totalBytes)}</strong>
              {obsSummary.storage.includesRotated
                ? zh
                  ? "（含轮转归档）"
                  : " (incl. rotated)"
                : ""}
            </span>
            {!obsSummary.config.logToFile && (
              <span>{zh ? "文件写入已关闭" : "File logging off"}</span>
            )}
          </div>

          {vitalEntries.length > 0 && (
            <div className="arch-obs-vitals" aria-label={zh ? "前端体验指标" : "Web Vitals"}>
              <span className="arch-obs-vitals-label">{zh ? "页面体验" : "Web Vitals"}</span>
              {vitalEntries.map(({ name, stat }) => (
                <span
                  key={name}
                  className="arch-obs-vital"
                  data-rating={stat.rating}
                  title={vitalRatingLabel(stat.rating, zh)}
                >
                  {name} <strong>{formatVitalValue(name, stat.p75)}</strong>{" "}
                  <span>{vitalRatingLabel(stat.rating, zh)}</span>
                </span>
              ))}
            </div>
          )}

          <div className="arch-obs-traces">
            <h4 className="arch-obs-traces-title">
              {zh
                ? `近期慢请求与异常链路（${filteredTraces.length}）`
                : `Recent slow & error traces (${filteredTraces.length})`}
            </h4>
            {filteredTraces.length > 0 ? (
              <div className="arch-trace-list">
                {filteredTraces.slice(0, 8).map((trace) => (
                  <details key={`${trace.requestId}-${trace.tsMs}`} className="arch-trace-item">
                    <summary>
                      <time>{timeOf(trace.tsMs, obsSummary.sampledAt)}</time>
                      <strong className="arch-trace-route">
                        {trace.method} {trace.route}
                      </strong>
                      <span data-error={trace.status >= 400}>HTTP {trace.status}</span>
                      <span>{formatMs(trace.durationMs)}</span>
                      <code className="arch-trace-req">{trace.requestId}</code>
                    </summary>
                    <div className="arch-trace-body">
                      <p className="arch-trace-meta">
                        <span>
                          {zh ? "原因" : "Reason"}: {traceReasonLabel(trace.reason, zh)}
                        </span>
                        {trace.errorCode && (
                          <span>
                            {zh ? "错误码" : "Code"}: <code>{trace.errorCode}</code>
                          </span>
                        )}
                        <span>
                          Trace: <code>{trace.traceId}</code>
                        </span>
                      </p>
                      {trace.spans.length > 0 && (
                        <ul className="arch-trace-spans">
                          {trace.spans.map((sp) => (
                            <li key={sp.spanId}>
                              <code>{sp.name}</code>
                              <span>+{formatMs(sp.offsetMs)}</span>
                              <strong data-error={sp.status === "error"}>{formatMs(sp.durationMs)}</strong>
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  </details>
                ))}
              </div>
            ) : (
              <p className="arch-obs-empty">
                {zh
                  ? `当前没有慢请求（≥\u00a0${obsSummary.config.slowRequestMs}\u00a0ms）或错误链路。`
                  : `No slow requests (≥\u00a0${obsSummary.config.slowRequestMs}\u00a0ms) or error traces recorded.`}
              </p>
            )}
          </div>
        </div>
      )}
      {obsState === "unavailable" && (
        <div className="arch-obs arch-obs-unavailable" role="status" data-slot="observability-unavailable">
          <div className="arch-obs-head">
            <div>
              <h3>{zh ? "诊断与延迟统计暂不可用" : "Diagnostics & latency unavailable"}</h3>
              <p className="arch-obs-sub">
                {zh
                  ? "服务状态正常，但未能读取本地诊断摘要。"
                  : "Server activity is live, but the local diagnostics summary could not be read."}
              </p>
            </div>
            <button type="button" className="wb-btn-ghost" onClick={onRefreshSummary}>
              <RefreshCw size={14} aria-hidden="true" />
              {zh ? "重试" : "Retry"}
            </button>
          </div>
        </div>
      )}
      <p className="arch-note">
        {zh
          ? "统计本次服务启动后的 API 请求。显示最近 16 条中的至多 5 条。本页状态轮询和健康检查除外。接口活动无法证明助手仍在执行。"
          : "API calls since server startup, showing up to five of the last 16. Excludes status and health polls. Activity alone cannot confirm that an agent is running."}
      </p>
    </section>
  );
}
