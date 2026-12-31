import { useReadEffect } from "../api/useReadEffect";
import { memo, useRef, useState } from "react";
import { consumeBootOrNav, consumeBootOrNavSync, getNavToken, hasUrlMockStateParam } from "../api/bootFetch";
import { useLocale } from "../i18n/locale";
import { notifyRouteSettled } from "../routeRegistry";
import type { Reading, OpenTurn } from "./RecentWork";
import ReadingStory from "./ReadingStory";

const RECENT_READING_URL = "/api/recent-work?view=reading";

export const LiveRecent = memo(function LiveRecent({
  tick,
  jump,
  onBusy,
}: {
  tick: number;
  jump: OpenTurn;
  onBusy: (busy: boolean) => void;
}) {
  const zh = useLocale() === "zh-CN";
  const mountNavTokenRef = useRef<number>(getNavToken());
  const [bootData] = useState<Reading | null>(() =>
    tick === 0 && !hasUrlMockStateParam()
      ? consumeBootOrNavSync<Reading>(RECENT_READING_URL, mountNavTokenRef.current)
      : null,
  );
  const [result, setResult] = useState<Reading | null>(bootData);
  const [error, setError] = useState(false);
  const [reading, setReading] = useState(() => !bootData);
  const skipInitialRef = useRef(Boolean(bootData));

  useReadEffect(() => {
    if (skipInitialRef.current) {
      skipInitialRef.current = false;
      onBusy(false);
      notifyRouteSettled();
      return;
    }
    setReading(true);
    onBusy(true);
    const controller = new AbortController();
    const run = async () => {
      if (tick === 0 && !hasUrlMockStateParam()) {
        const booted = await consumeBootOrNav<Reading>(
          RECENT_READING_URL,
          controller.signal,
          mountNavTokenRef.current,
        );
        if (booted) return booted;
      }
      const r = await fetch(RECENT_READING_URL, { signal: controller.signal, cache: "no-store" });
      if (!r.ok) throw Error("read");
      return (await r.json()) as Reading;
    };
    run()
      .then((d) => {
        if (!controller.signal.aborted) {
          setResult(d);
          setError(false);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setReading(false);
          onBusy(false);
          notifyRouteSettled();
        }
      });
    return () => controller.abort();
  }, [tick, onBusy]);

  return (
    <>
      {reading && result && (
        <span role="status" className="rw-hint">
          {zh ? "正在重新核对来源…" : "Rechecking sources…"}
        </span>
      )}
      {error && (
        <p role="alert" className="rw-caution">
          {zh
            ? "工作回顾读取失败。可以重试或查看运行动态。"
            : "Could not read recent work. Retry or see activity."}
        </p>
      )}
      {result ? (
        <ReadingStory data={result} jump={jump} />
      ) : (
        !error && (
          <p role="status" className="rw-blank">
            {zh ? "正在核对本机会话…" : "Checking local conversations…"}
          </p>
        )
      )}
    </>
  );
});

export default LiveRecent;
