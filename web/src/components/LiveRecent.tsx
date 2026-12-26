import { lazy, Suspense, useEffect, useState } from "react";
import { useLocale } from "../i18n/locale";
import type { Reading, OpenTurn } from "./RecentWork";
const ReadingStory = lazy(() => import("./ReadingStory"));

export function LiveRecent({
  tick,
  jump,
  onBusy,
}: {
  tick: number;
  jump: OpenTurn;
  onBusy: (busy: boolean) => void;
}) {
  const zh = useLocale() === "zh-CN";
  const [result, setResult] = useState<Reading | null>(null);
  const [error, setError] = useState(false);
  const [reading, setReading] = useState(false);
  useEffect(() => {
    void import("./ReadingStory");
    void import("./ReadingSurface");
  }, []);
  useEffect(() => {
    setReading(true);
    onBusy(true);
    const controller = new AbortController();
    fetch("/api/recent-work?view=reading", { signal: controller.signal, cache: "no-store" })
      .then((r) => {
        if (!r.ok) throw Error("read");
        return r.json();
      })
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
            ? "近期工作读取失败。可以重试或查看活动记录。"
            : "Could not read recent work. Retry or see activity."}
        </p>
      )}
      {result ? (
        <Suspense fallback={<p role="status">{zh ? "正在打开近期工作…" : "Opening your work…"}</p>}>
          <ReadingStory data={result} jump={jump} />
        </Suspense>
      ) : (
        !error && (
          <p role="status" className="rw-blank">
            {zh ? "正在核对本机会话…" : "Checking local conversations…"}
          </p>
        )
      )}
    </>
  );
}
