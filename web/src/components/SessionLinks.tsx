import { useReadEffect } from "../api/useReadEffect";
import { useMemo, useRef, useState } from "react";
import { consumeBootOrNav, consumeBootOrNavSync, getNavToken, hasUrlMockStateParam } from "../api/bootFetch";
import { fetchMatters } from "../api/mattersClient";
import { useLocale } from "../i18n/locale";
import type { MatterProfileItem, MattersListResponse } from "../types/matters";
import { localized } from "../utils/matterCopy";

type Citation = { id: string; title: string };
type ReplayLinksResponse = { links?: Record<string, Citation[]> };

export function useSessionLinks(mockState: string | null, refreshTick: number, linkRevision: number) {
  const locale = useLocale();
  const mountNavTokenRef = useRef<number>(getNavToken());
  const [bootMatters] = useState<MattersListResponse | null>(() =>
    !mockState && !hasUrlMockStateParam() && refreshTick === 0 && linkRevision === 0
      ? consumeBootOrNavSync<MattersListResponse>("/api/matters", mountNavTokenRef.current)
      : null,
  );
  const [bootLinks] = useState<ReplayLinksResponse | null>(() =>
    !mockState && !hasUrlMockStateParam() && refreshTick === 0 && linkRevision === 0
      ? consumeBootOrNavSync<ReplayLinksResponse>("/api/replay/links", mountNavTokenRef.current)
      : null,
  );
  const [rawMatters, setRawMatters] = useState<MatterProfileItem[]>(() => bootMatters?.matters ?? []);
  const [replayLinks, setReplayLinks] = useState<Record<string, Citation[]>>(
    () => bootLinks?.links ?? {},
  );
  const skipInitialMattersRef = useRef(Boolean(bootMatters));
  const skipInitialLinksRef = useRef(Boolean(bootLinks));

  useReadEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;

    if (skipInitialMattersRef.current) {
      skipInitialMattersRef.current = false;
    } else {
      void fetchMatters(mockState, signal)
        .then(({ matters }) => {
          if (!signal.aborted) setRawMatters(matters);
        })
        .catch(() => {
          if (!signal.aborted) setRawMatters([]);
        });
    }

    if (!mockState) {
      if (skipInitialLinksRef.current) {
        skipInitialLinksRef.current = false;
      } else {
        const loadLinks = async () => {
          if (refreshTick === 0 && linkRevision === 0 && !hasUrlMockStateParam()) {
            const booted = await consumeBootOrNav<ReplayLinksResponse>(
              "/api/replay/links",
              signal,
              mountNavTokenRef.current,
            );
            if (booted) return booted;
          }
          const res = await fetch("/api/replay/links", { signal, cache: "no-store" });
          return res.ok ? ((await res.json()) as ReplayLinksResponse) : null;
        };
        void loadLinks()
          .then((data) => {
            if (!signal.aborted && data?.links) setReplayLinks(data.links);
          })
          .catch(() => {
            if (!signal.aborted) setReplayLinks({});
          });
      }
    } else {
      setReplayLinks({});
    }
    return () => controller.abort();
  }, [mockState, refreshTick, linkRevision]);

  const linkedMatters = useMemo(
    () => rawMatters.map((m) => localized(m, locale)),
    [rawMatters, locale],
  );

  const bySession = useMemo(() => {
    const index = new Map<string, MatterProfileItem[]>();
    for (const m of linkedMatters) {
      for (const sid of m.linkedSessionIds ?? []) {
        const items = index.get(sid) ?? [];
        items.push(m);
        index.set(sid, items);
      }
    }
    return index;
  }, [linkedMatters]);
  return { bySession, replayLinks, linkedMatters };
}

export function ReplayLinks({ citations }: { citations: Citation[] }) {
  const locale = useLocale();
  const isZh = locale === "zh-CN";
  return (
    <>
      {citations.map((c) => (
        <a
          key={c.id}
          title={c.title}
          href={`/matters?replay=1&engine=goals&topic=${encodeURIComponent(c.id)}&lang=${locale}`}
        >
          {isZh ? "回放引用" : "Cited by replay"} · {c.title}
        </a>
      ))}
    </>
  );
}
