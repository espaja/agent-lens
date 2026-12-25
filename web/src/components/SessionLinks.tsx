import { useEffect, useMemo, useState } from "react";
import { fetchMatters } from "../api/mattersClient";
import { useLocale } from "../i18n/locale";
import type { MatterProfileItem } from "../types/matters";
import { localized } from "../utils/matterCopy";

type Citation = { id: string; title: string };

export function useSessionLinks(mockState: string | null, refreshTick: number, linkRevision: number) {
  const locale = useLocale();
  const [linkedMatters, setLinkedMatters] = useState<MatterProfileItem[]>([]);
  const [replayLinks, setReplayLinks] = useState<Record<string, Citation[]>>({});

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setLinkedMatters([]);
    setReplayLinks({});
    void fetchMatters(mockState, signal).then(({ matters }) => {
      if (!signal.aborted) setLinkedMatters(matters.map(m => localized(m, locale)));
    }).catch(() => { if (!signal.aborted) setLinkedMatters([]); });
    if (!mockState) {
      void fetch("/api/replay/links", { signal, cache: "no-store" })
        .then(res => res.ok ? res.json() : null)
        .then(data => { if (!signal.aborted && data?.links) setReplayLinks(data.links); })
        .catch(() => { if (!signal.aborted) setReplayLinks({}); });
    }
    return () => controller.abort();
  }, [mockState, refreshTick, linkRevision, locale]);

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
  return { bySession, replayLinks };
}

export function ReplayLinks({ citations }: { citations: Citation[] }) {
  const locale = useLocale();
  const isZh = locale === "zh-CN";
  return (
    <>
      {citations.map(c => (
        <a key={c.id} title={c.title}
          href={`/matters?replay=1&engine=goals&topic=${encodeURIComponent(c.id)}&lang=${locale}`}>
          {isZh ? "回放引用" : "Cited by replay"} · {c.title}
        </a>
      ))}
    </>
  );
}
