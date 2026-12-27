import { memo, useCallback, useLayoutEffect, useRef, useState } from "react";
import { ArrowRight, Clock3, RefreshCw } from "lucide-react";
import {
  advanceNavToken,
  clearCommitStaging,
  consumeNavHandoff,
  consumeNavHandoffSync,
  getNavToken,
  hasUrlMockStateParam,
  raceShort,
  startNavHandoffFetch,
} from "../api/bootFetch";
import { fetchCheckup } from "../api/checkupClient";
import { useLocale } from "../i18n/locale";
import {
  cancelPendingPostSettlePreload,
  preloadOverviewMode,
  useRouteChunkState,
} from "../routeRegistry";
import type { CheckupViewResponse } from "../types/checkup";
import type { UsageRangeKey } from "../types/usage";
import type { OverviewProps } from "./ToolTrace";

const USAGE_PREFS_STORAGE_KEY = "backread-usage-prefs-v1";

function readInitialUsageRange(): UsageRangeKey {
  if (typeof window === "undefined") return "7d";
  try {
    const raw = window.localStorage?.getItem(USAGE_PREFS_STORAGE_KEY);
    if (!raw) return "7d";
    const parsed = JSON.parse(raw) as { range?: UsageRangeKey };
    return parsed?.range ?? "7d";
  } catch (err) {
    document.documentElement.dataset.usagePrefsFallback =
      err instanceof Error ? err.name : "storage_unavailable";
    return "7d";
  }
}

function formatClock(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(+date)) return "—";
  return date.toTimeString().slice(0, 8);
}

export const Overview = memo(function Overview({
  mockState,
  onMatter,
  onSession,
  onOpenCheckup,
}: OverviewProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const mountNavTokenRef = useRef<number>(getNavToken());
  const [bootCheckup] = useState<CheckupViewResponse | null>(() =>
    !mockState && !hasUrlMockStateParam()
      ? consumeNavHandoffSync<CheckupViewResponse>("/api/checkup", mountNavTokenRef.current)
      : null,
  );
  const [checkup, setCheckup] = useState<CheckupViewResponse | null>(bootCheckup);
  const skipInitialCheckupRef = useRef(Boolean(bootCheckup));
  const [checkupDismissed, setCheckupDismissed] = useState(false);
  const [tick, setTick] = useState(0);
  const [busy, setBusy] = useState(false);
  const [activityStatus, setActivityStatus] = useState<{
    hasAnyError: boolean;
    lastUpdatedIso: string;
  }>({ hasAnyError: false, lastUpdatedIso: "" });

  const initialMode = (): "recent" | "activity" | "usage" => {
    if (typeof window === "undefined") return "recent";
    const v = new URLSearchParams(window.location.search).get("view")?.trim().toLowerCase();
    if (v === "usage") return "usage";
    if (v === "activity") return "activity";
    return "recent";
  };

  const [viewMode, setViewMode] = useState<"recent" | "activity" | "usage">(initialMode);
  const [pressedMode, setPressedMode] = useState<"recent" | "activity" | "usage">(initialMode);
  const modeSwitchSeqRef = useRef(0);
  const pendingModeCommitTokenRef = useRef(0);

  // Flush staged handoffs synchronously right AFTER the switched sub-view commits
  // (0 ms post-mount retention, 0 duplicate Activity/Usage API fetches!)
  useLayoutEffect(() => {
    const tok = pendingModeCommitTokenRef.current;
    if (tok) {
      pendingModeCommitTokenRef.current = 0;
      clearCommitStaging(tok);
    }
  }, [viewMode]);

  const usageMode =
    viewMode === "usage" &&
    (!mockState ||
      (typeof window !== "undefined" &&
        new URLSearchParams(window.location.search).get("view") === "usage"));
  const reading = !mockState && viewMode === "recent";
  const showActivity = !reading && !usageMode;

  const activeSubChunkKey = reading
    ? "overview-recent"
    : usageMode
      ? "overview-usage"
      : "overview-activity";

  const {
    Component: ActiveSubView,
    error: subChunkError,
    retry: retrySubChunk,
  } = useRouteChunkState(activeSubChunkKey);

  const selectViewMode = (next: "recent" | "activity" | "usage") => {
    cancelPendingPostSettlePreload();
    const seq = ++modeSwitchSeqRef.current;
    setPressedMode(next);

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

    if (next === viewMode) {
      // Cancel & evict any pending mode-switch handoffs immediately (B1)
      advanceNavToken();
      return;
    }
    const navToken = advanceNavToken();
    const chunkPromise = preloadOverviewMode(next);

    if (!mockState && !hasUrlMockStateParam() && (next === "usage" || next === "activity")) {
      const dataPromise =
        next === "usage"
          ? (() => {
              const initialRange = readInitialUsageRange();
              const url = `/api/usage?range=${encodeURIComponent(initialRange)}&limit=50`;
              return startNavHandoffFetch(url, navToken);
            })()
          : (() => {
              // Fire bridge capabilities in parallel without delaying Activity mount
              void startNavHandoffFetch("/api/bridge/capabilities", navToken);
              return Promise.all([
                startNavHandoffFetch("/api/activity", navToken),
                startNavHandoffFetch("/api/attention", navToken),
                startNavHandoffFetch("/api/matters", navToken),
              ]);
            })();

      void raceShort(Promise.all([chunkPromise, dataPromise]), 55).then(() => {
        if (seq === modeSwitchSeqRef.current) {
          pendingModeCommitTokenRef.current = navToken;
          setViewMode(next);
        }
      });
      return;
    }

    pendingModeCommitTokenRef.current = navToken;
    setViewMode(next);
  };

  useLayoutEffect(() => {
    if (skipInitialCheckupRef.current && tick === 0 && !mockState) {
      skipInitialCheckupRef.current = false;
      return;
    }
    const controller = new AbortController();
    const run = async () => {
      if (tick === 0 && !mockState && !hasUrlMockStateParam()) {
        const handed = await consumeNavHandoff<CheckupViewResponse>(
          "/api/checkup",
          controller.signal,
          mountNavTokenRef.current,
        );
        if (handed) return handed;
      }
      return fetchCheckup(mockState, controller.signal);
    };
    void run()
      .then((data) => {
        if (!controller.signal.aborted) setCheckup(data);
      })
      .catch(() => {
        if (!controller.signal.aborted) setCheckup(null);
      });
    return () => controller.abort();
  }, [mockState, tick]);

  const handleBusy = useCallback((next: boolean) => setBusy(next), []);
  const handleStatusChange = useCallback(
    (status: { hasAnyError: boolean; lastUpdatedIso: string }) => setActivityStatus(status),
    [],
  );
  const handleRecentJump = useCallback(
    (id: string, turn: number, citation?: { ref: string; revision: string }) =>
      onSession(id, false, undefined, turn, citation),
    [onSession],
  );
  const handleUsageOpenSession = useCallback(
    (sessionId: string) => onSession(sessionId),
    [onSession],
  );

  return (
    <div className={reading ? "br-overview br-reading" : "br-overview"}>
      <header className="br-between br-heading">
        <h1 className={mockState ? undefined : "br-title-accessible"}>
          {zh ? "工作概览" : "Work overview"}
        </h1>
        {!mockState && (
          <div role="group" className="rw-tabs" aria-label={zh ? "概览视角" : "Overview mode"}>
            <button
              aria-pressed={pressedMode === "recent"}
              onPointerOver={() => void preloadOverviewMode("recent")}
              onFocus={() => void preloadOverviewMode("recent")}
              onClick={() => selectViewMode("recent")}
            >
              {zh ? "近期工作" : "Recent work"}
            </button>
            <button
              aria-pressed={pressedMode === "activity"}
              onPointerOver={() => void preloadOverviewMode("activity")}
              onFocus={() => void preloadOverviewMode("activity")}
              onClick={() => selectViewMode("activity")}
            >
              {zh ? "活动记录" : "Activity"}
            </button>
            <button
              aria-pressed={pressedMode === "usage"}
              data-overview-tab="usage"
              onPointerOver={() => void preloadOverviewMode("usage")}
              onFocus={() => void preloadOverviewMode("usage")}
              onClick={() => selectViewMode("usage")}
            >
              {zh ? "用量统计" : "Usage"}
            </button>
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
            title={
              reading
                ? zh
                  ? "重新读取本机会话"
                  : "Recheck local sources"
                : zh
                  ? "页面可见时每 15 秒更新"
                  : "Updates every 15 seconds while visible"
            }
          >
            {busy
              ? zh
                ? "正在读取"
                : "Reading"
              : !reading && activityStatus.hasAnyError
                ? zh
                  ? "重试"
                  : "Retry"
                : reading
                  ? zh
                    ? "重新读取"
                    : "Refresh"
                  : (zh ? "更新于 " : "Updated ") + formatClock(activityStatus.lastUpdatedIso)}
            <RefreshCw size={14} />
          </button>
        )}
      </header>
      {checkup?.overdue && !checkupDismissed && onOpenCheckup && (
        <div className="br-checkup-banner" role="status" data-slot="checkup-overdue-banner">
          <div className="br-checkup-banner-copy">
            <Clock3 size={14} aria-hidden="true" />
            <span>
              {checkup.hasSnapshot
                ? zh
                  ? `距离上次每周体检已超过 ${Math.floor(checkup.ageDays ?? 7)}\u00A0天，建议到配置页复核一次。`
                  : `Last weekly checkup was ${Math.floor(checkup.ageDays ?? 7)} days ago (over 7 days).`
                : zh
                  ? "尚未运行每周环境与 AI 治理体检，可随时在配置页生成只读快照。"
                  : "Weekly environment & AI governance checkup has not been run yet."}
            </span>
          </div>
          <div className="br-checkup-banner-actions">
            <button type="button" className="br-checkup-cta" onClick={onOpenCheckup}>
              <span>{zh ? "打开体检" : "Open Checkup"}</span>
              <ArrowRight size={13} aria-hidden="true" />
            </button>
            <button
              type="button"
              aria-label={zh ? "本次隐藏提醒" : "Dismiss reminder"}
              onClick={() => setCheckupDismissed(true)}
            >
              <span>{zh ? "忽略" : "Dismiss"}</span>
            </button>
          </div>
        </div>
      )}
      {!ActiveSubView ? (
        subChunkError ? (
          <div role="alert" className="rw-blank">
            <span>{zh ? "视图加载失败，请重试。" : "Could not load this view. Please retry."}</span>{" "}
            <button type="button" className="br-refresh" onClick={retrySubChunk}>
              {zh ? "重试" : "Retry"}
            </button>
          </div>
        ) : (
          <p role="status" className="rw-blank">
            {zh ? "正在读取…" : "Loading…"}
          </p>
        )
      ) : reading ? (
        <ActiveSubView tick={tick} onBusy={handleBusy} jump={handleRecentJump} />
      ) : usageMode ? (
        <ActiveSubView mockState={mockState} onOpenSession={handleUsageOpenSession} />
      ) : showActivity ? (
        <ActiveSubView
          mockState={mockState}
          tick={tick}
          onBusy={handleBusy}
          onStatusChange={handleStatusChange}
          onMatter={onMatter}
          onSession={onSession}
        />
      ) : null}
    </div>
  );
});

export default Overview;
