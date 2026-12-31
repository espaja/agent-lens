import { useReadEffect } from "../api/useReadEffect";
import { memo, useCallback, useLayoutEffect, useRef, useState } from "react";
import { ArrowRight, Clock3, RefreshCw } from "lucide-react";
import {
  consumeNavHandoff,
  consumeNavHandoffSync,
  getNavToken,
  hasUrlMockStateParam,
} from "../api/bootFetch";
import { fetchCheckupSummary } from "../api/checkupClient";
import { useLocale } from "../i18n/locale";
import { useRouteChunkState } from "../routeRegistry";
import type { CheckupSummary } from "../types/checkup";
import type { OverviewProps } from "./ToolTrace";
import type { ActivityVisit } from "./OverviewActivity";
import type { UsageDashboardProps } from "./usage/UsageDashboard";

function formatClock(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(+date)) return "—";
  return date.toTimeString().slice(0, 8);
}

export const Overview = memo(function Overview({
  mockState,
  onMatter,
  onSession,
  onSessionContext,
  onOpenCheckup,
  usageVisit,
  activityVisit,
  viewMode,
}: OverviewProps & {
  viewMode: "recent" | "activity" | "usage";
  usageVisit: Omit<UsageDashboardProps, "mockState">;
  activityVisit: ActivityVisit;
}) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const mountNavTokenRef = useRef<number>(getNavToken());
  const [bootCheckup] = useState<CheckupSummary | null>(() =>
    !mockState && !hasUrlMockStateParam()
      ? consumeNavHandoffSync<CheckupSummary>("/api/checkup?view=summary", mountNavTokenRef.current)
      : null,
  );
  const [checkup, setCheckup] = useState<CheckupSummary | null>(bootCheckup);
  const skipInitialCheckupRef = useRef(Boolean(bootCheckup));
  const [checkupDismissed, setCheckupDismissed] = useState(false);
  const [tick, setTick] = useState(0);
  const [busy, setBusy] = useState(false);
  const [activityStatus, setActivityStatus] = useState<{
    hasAnyError: boolean;
    lastUpdatedIso: string;
  }>({ hasAnyError: false, lastUpdatedIso: "" });

  const usageMode = viewMode === "usage";
  const reading = viewMode === "recent";
  const showActivity = viewMode === "activity";
  const root = useRef<HTMLDivElement>(null);
  const previousMode = useRef(viewMode);
  useLayoutEffect(() => {
    if (previousMode.current !== viewMode) root.current?.parentElement?.scrollTo({ top: 0 });
    previousMode.current = viewMode;
  }, [viewMode]);

  const activeSubChunkKey = reading ? "overview-recent" : usageMode ? "overview-usage" : "overview-activity";

  const {
    Component: ActiveSubView,
    error: subChunkError,
    retry: retrySubChunk,
  } = useRouteChunkState(activeSubChunkKey);

  useReadEffect(() => {
    if (skipInitialCheckupRef.current && tick === 0 && !mockState) {
      skipInitialCheckupRef.current = false;
      return;
    }
    const controller = new AbortController();
    const run = async () => {
      if (tick === 0 && !mockState && !hasUrlMockStateParam()) {
        const handed = await consumeNavHandoff<CheckupSummary>(
          "/api/checkup?view=summary",
          controller.signal,
          mountNavTokenRef.current,
        );
        if (handed) return handed;
      }
      return fetchCheckupSummary(mockState, controller.signal);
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

  const checkupReminder = !usageMode && checkup?.overdue && !checkupDismissed && onOpenCheckup && (
    <div className="br-checkup-banner" role="status" data-slot="checkup-overdue-banner">
      <div className="br-checkup-banner-copy">
        <Clock3 size={14} aria-hidden="true" />
        <span>
          {checkup.hasSnapshot
            ? zh
              ? `距离上次每周体检已超过 ${Math.floor(checkup.ageDays ?? 7)}\u00A0天，建议到配置页复核一次。`
              : `Last weekly checkup was ${Math.floor(checkup.ageDays ?? 7)} days ago (over 7 days).`
            : zh
              ? "本周尚未体检"
              : "No weekly checkup yet"}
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
  );

  return (
    <div
      ref={root}
      className={
        reading
          ? "br-overview br-reading"
          : showActivity
            ? "br-overview br-activity-view"
            : "br-overview br-usage"
      }
    >
      {!usageMode && (
        <header className="br-between br-heading">
          <h1>{reading ? (zh ? "工作回顾" : "Recent work") : zh ? "运行动态" : "Activity"}</h1>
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
            <span className={!busy && !activityStatus.hasAnyError ? "br-updated-time" : undefined}>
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
            </span>
            <RefreshCw size={14} />
          </button>
        </header>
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
        <ActiveSubView mockState={mockState} {...usageVisit} />
      ) : showActivity ? (
        <ActiveSubView
          activityVisit={activityVisit}
          mockState={mockState}
          tick={tick}
          onBusy={handleBusy}
          onStatusChange={handleStatusChange}
          onMatter={onMatter}
          onSession={onSession}
          onSessionContext={onSessionContext}
        />
      ) : null}
      {checkupReminder}
    </div>
  );
});

export default Overview;
