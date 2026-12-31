import { useEffect, useMemo, useRef, useState } from "react";
import type { Period, RecapMode, ReviewTurn, TurnRecap } from "./sessionReviewData";

type Status = "loading" | "unavailable" | "changed" | "failed" | "partial";
export type RecapResult = TurnRecap | Status;

// An exchange may continue after midnight. Never borrow a later outcome for a
// selected day, even when the full exchange already has a summary.
function target(id: string, row: ReviewTurn, period?: Period) {
  const replies = period
    ? row.replies.filter((at) => at != null && at >= period.from && at < period.until)
    : row.replies;
  const split = replies.length !== row.replies.length;
  // The intent was generated independently of the answer. It is safe to
  // reuse immediately even if no reply had arrived in this period.
  let cached = row.recap;
  if (split && cached) cached = replies.length ? undefined : { ask: cached.ask, answer: "" };
  const payload = {
    id,
    turn: row.turn,
    revision: row.revision,
    ...(split && period && { fromMs: period.from, untilMs: period.until }),
  };
  return {
    key: JSON.stringify(payload),
    turn: row.turn,
    cached,
    heading: row.recap?.ask ?? row.recapAsk,
    valid: !!row.revision,
  };
}

export function useTurnRecaps(
  sid: string,
  rows: ReviewTurn[],
  mode: RecapMode | undefined,
  period: Period | undefined,
  active: boolean,
) {
  const list = useRef<HTMLOListElement>(null);
  const [results, update] = useState<Record<string, RecapResult>>({});
  const [intents, setIntents] = useState<Record<string, string>>({});
  const [visible, setVisible] = useState<Set<number>>(new Set());
  const [offline, setOffline] = useState(false);
  const items = useMemo(() => rows.map((row) => target(sid, row, period)), [sid, rows, period]);
  const missing = items
    .filter((item) => item.valid && !item.cached && !results[item.key])
    .map((item) => item.turn)
    .join();

  // Do no new model work for hidden tabs, the transcript or distant turns.
  useEffect(() => {
    if (!list.current || !active || mode !== "local" || !missing || offline) return;
    const needed = new Set(missing.split(","));
    const nearby = new Set<number>();
    const observe = () => setVisible(new Set(document.hidden ? [] : nearby));
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const index = Number((entry.target as HTMLElement).dataset.turnIndex);
          if (entry.isIntersecting) nearby.add(index);
          else nearby.delete(index);
        }
        observe();
      },
      { root: list.current.closest(".mt-detail-scroll"), rootMargin: "280px 0px" },
    );
    list.current.querySelectorAll<HTMLElement>(".review-exchange").forEach((el) => {
      if (needed.has(el.dataset.turnIndex ?? "")) observer.observe(el);
    });
    document.addEventListener("visibilitychange", observe);
    return () => {
      document.removeEventListener("visibilitychange", observe);
      observer.disconnect();
    };
  }, [active, mode, missing, offline]);

  const states = new Map<number, RecapResult>();
  const headings = new Map<number, string>();
  let pending: string | undefined;
  for (const item of items) {
    const value =
      item.cached ??
      results[item.key] ??
      (!item.valid || offline ? "unavailable" : mode === "local" ? "loading" : (mode ?? "unavailable"));
    states.set(item.turn, value);
    const heading = item.heading || intents[item.key];
    if (heading && value !== "changed") headings.set(item.turn, heading);
    if (active && !pending && value === "loading" && visible.has(item.turn)) pending = item.key;
  }

  useEffect(() => {
    if (!pending) return;
    const controller = new AbortController();
    const { signal } = controller;
    const requested = JSON.parse(pending);
    let waitingForReply = false;
    let timer: number;
    const accept = (result: RecapResult) => {
      if (!signal.aborted) update((prev) => ({ ...prev, [pending]: result }));
    };
    const load = async () => {
      try {
        const response = await fetch("/api/conversations/recap", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          cache: "no-store",
          signal,
          body: pending,
        });
        if (signal.aborted) return;
        if (response.status === 409) return accept("changed");
        if (response.status === 422) return accept("failed");
        if (!response.ok) throw Error("Summary service unavailable");
        const data = await response.json();
        if (signal.aborted) return;
        if (response.status === 202 && data.busy === true) {
          timer = window.setTimeout(load, 1200);
          return;
        }
        if (data.turn !== requested.turn || data.revision !== requested.revision) return accept("failed");
        if (response.status === 202) {
          if (waitingForReply || typeof data.ask !== "string" || !data.ask) return accept("failed");
          waitingForReply = true;
          setIntents((prev) => ({ ...prev, [pending]: data.ask }));
          timer = window.setTimeout(load, 0);
          return;
        }
        if (typeof data.recap?.ask !== "string" || typeof data.recap?.answer !== "string")
          return accept("failed");
        accept(data.recap);
      } catch {
        if (!signal.aborted) setOffline(true);
      }
    };
    // Let a quick browse or a fast scroll settle before starting local inference.
    timer = window.setTimeout(load, requested.fromMs == null ? 240 : 80);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [pending]);

  function retry() {
    setOffline(false);
    update((prev) =>
      Object.fromEntries(Object.entries(prev).filter(([, value]) => typeof value !== "string")),
    );
  }
  return { list, states, headings, generating: !!pending, retry, offline };
}
