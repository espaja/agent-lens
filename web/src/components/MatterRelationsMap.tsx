import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { t, useLocale, type Locale } from "../i18n/locale";
import type { MatterLinkRelation, MatterProfileItem } from "../types/matters";

interface MapEdge {
  id: string;
  fromCode: string;
  toCode: string;
  relation: MatterLinkRelation;
}

interface SvgEdgePath {
  id: string;
  fromCode: string;
  toCode: string;
  relation: MatterLinkRelation;
  d: string;
}

export interface MatterRelationsMapProps {
  matters: MatterProfileItem[];
  includeResolved: boolean;
  setIncludeResolved: (value: boolean) => void;
  onSelectMatter: (code: string) => void;
}

function statusPillLabel(m: MatterProfileItem, locale: Locale): string {
  if (m.statusGate === "resolved") {
    if (m.outcome === "achieved") return t("matters.status.completed", undefined, locale);
    if (m.outcome === "falsified") return t("matters.status.ruledOut", undefined, locale);
    return t("matters.status.archived", undefined, locale);
  }
  if (m.statusGate === "proposed") return t("matters.status.suggested", undefined, locale);
  if (m.needsMeReason !== null) return t("matters.status.needsAttention", undefined, locale);
  if (m.wakeCondition) return t("matters.status.waiting", undefined, locale);
  return t("matters.status.inProgress", undefined, locale);
}

export function MatterRelationsMap({ matters, includeResolved, setIncludeResolved, onSelectMatter }: MatterRelationsMapProps) {
  const locale = useLocale();
  const [hoveredCode, setHoveredCode] = useState<string | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const cardRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const [svgSize, setSvgSize] = useState<{ w: number; h: number }>({ w: 0, h: 0 });
  const [edgePaths, setEdgePaths] = useState<SvgEdgePath[]>([]);

  const visibleMatters = useMemo(
    () => (includeResolved ? matters : matters.filter((m) => m.statusGate !== "resolved")),
    [matters, includeResolved],
  );

  const { columns, edges, unlinked, neighborSetByCode } = useMemo(() => {
    const byCode = new Map(visibleMatters.map((m) => [m.code, m]));
    const edgeMap = new Map<string, MapEdge>();
    const flowOut = new Map<string, Set<string>>();
    const flowIn = new Map<string, Set<string>>();
    const neighbors = new Map<string, Set<string>>();

    const addNeighbor = (a: string, b: string) => {
      if (!neighbors.has(a)) neighbors.set(a, new Set());
      if (!neighbors.has(b)) neighbors.set(b, new Set());
      neighbors.get(a)!.add(b);
      neighbors.get(b)!.add(a);
    };

    for (const m of visibleMatters) {
      for (const lnk of m.links || []) {
        if (!byCode.has(lnk.targetCode)) continue;
        if (lnk.relation === "prereq" && lnk.direction === "outgoing") {
          // m requires targetCode => flow is targetCode -> m
          const key = `prereq:${lnk.targetCode}->${m.code}`;
          if (!edgeMap.has(key)) {
            edgeMap.set(key, {
              id: key,
              fromCode: lnk.targetCode,
              toCode: m.code,
              relation: "prereq",
            });
          }
          if (!flowOut.has(lnk.targetCode)) flowOut.set(lnk.targetCode, new Set());
          if (!flowIn.has(m.code)) flowIn.set(m.code, new Set());
          flowOut.get(lnk.targetCode)!.add(m.code);
          flowIn.get(m.code)!.add(lnk.targetCode);
          addNeighbor(lnk.targetCode, m.code);
        } else if (lnk.relation === "supports" && lnk.direction === "outgoing") {
          // m supports targetCode => flow is m -> targetCode
          const key = `supports:${m.code}->${lnk.targetCode}`;
          if (!edgeMap.has(key)) {
            edgeMap.set(key, {
              id: key,
              fromCode: m.code,
              toCode: lnk.targetCode,
              relation: "supports",
            });
          }
          if (!flowOut.has(m.code)) flowOut.set(m.code, new Set());
          if (!flowIn.has(lnk.targetCode)) flowIn.set(lnk.targetCode, new Set());
          flowOut.get(m.code)!.add(lnk.targetCode);
          flowIn.get(lnk.targetCode)!.add(m.code);
          addNeighbor(m.code, lnk.targetCode);
        } else if (lnk.relation === "related") {
          const [a, b] = m.code < lnk.targetCode ? [m.code, lnk.targetCode] : [lnk.targetCode, m.code];
          const key = `related:${a}<->${b}`;
          if (!edgeMap.has(key)) {
            edgeMap.set(key, { id: key, fromCode: a, toCode: b, relation: "related" });
          }
          addNeighbor(a, b);
        }
      }
    }

    const connectedMatters = visibleMatters.filter((m) => (neighbors.get(m.code)?.size ?? 0) > 0);
    const orphanMatters = visibleMatters.filter((m) => (neighbors.get(m.code)?.size ?? 0) === 0);

    // Longest-path layering over directed edges (prereq + supports)
    const depthCache = new Map<string, number>();
    const computeDepth = (code: string, visiting: Set<string>): number => {
      const cached = depthCache.get(code);
      if (cached !== undefined) return cached;
      if (visiting.has(code)) return 0;
      visiting.add(code);
      let maxPrev = -1;
      for (const prev of flowIn.get(code) ?? []) {
        maxPrev = Math.max(maxPrev, computeDepth(prev, visiting));
      }
      visiting.delete(code);
      const d = maxPrev + 1;
      depthCache.set(code, d);
      return d;
    };

    const grouped = new Map<number, MatterProfileItem[]>();
    for (const m of connectedMatters) {
      const hasDirected = (flowIn.get(m.code)?.size ?? 0) > 0 || (flowOut.get(m.code)?.size ?? 0) > 0;
      const d = hasDirected ? Math.min(computeDepth(m.code, new Set()), 3) : 1;
      if (!grouped.has(d)) grouped.set(d, []);
      grouped.get(d)!.push(m);
    }

    const sortedKeys = [...grouped.keys()].sort((a, b) => a - b);
    type MapLayerKey =
      | "matters.map.layerFoundations"
      | "matters.map.layerMid"
      | "matters.map.layerTargets";
    const cols = sortedKeys.map((depth, idx) => {
      const labelKey: MapLayerKey =
        sortedKeys.length <= 1
          ? "matters.map.layerMid"
          : idx === 0
            ? "matters.map.layerFoundations"
            : idx === sortedKeys.length - 1
              ? "matters.map.layerTargets"
              : "matters.map.layerMid";
      return {
        depth,
        labelKey,
        items: grouped.get(depth)!,
      };
    });

    return {
      columns: cols,
      edges: [...edgeMap.values()],
      unlinked: orphanMatters,
      neighborSetByCode: neighbors,
    };
  }, [visibleMatters]);

  const recomputePaths = useCallback(() => {
    const stage = stageRef.current;
    if (!stage || edges.length === 0) {
      setEdgePaths([]);
      return;
    }
    const stageRect = stage.getBoundingClientRect();
    if (stageRect.width < 10 || stageRect.height < 10) return;

    const nextPaths: SvgEdgePath[] = [];
    for (const edge of edges) {
      const fromEl = cardRefs.current.get(edge.fromCode);
      const toEl = cardRefs.current.get(edge.toCode);
      if (!fromEl || !toEl) continue;
      const r1 = fromEl.getBoundingClientRect();
      const r2 = toEl.getBoundingClientRect();

      const sameColumn = Math.abs(r1.left - r2.left) < 40;
      let d = "";
      if (sameColumn) {
        const x1 = r1.right - stageRect.left;
        const y1 = r1.top + r1.height / 2 - stageRect.top;
        const x2 = r2.right - stageRect.left;
        const y2 = r2.top + r2.height / 2 - stageRect.top;
        const bend = Math.max(26, Math.min(48, Math.abs(y2 - y1) * 0.35));
        d = `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${(x1 + bend).toFixed(1)} ${y1.toFixed(1)}, ${(x2 + bend).toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`;
      } else {
        const leftToRight = r1.left < r2.left;
        const x1 = (leftToRight ? r1.right : r1.left) - stageRect.left;
        const y1 = r1.top + r1.height / 2 - stageRect.top;
        const x2 = (leftToRight ? r2.left : r2.right) - stageRect.left;
        const y2 = r2.top + r2.height / 2 - stageRect.top;
        const dx = Math.max(28, Math.abs(x2 - x1) * 0.45);
        const c1x = leftToRight ? x1 + dx : x1 - dx;
        const c2x = leftToRight ? x2 - dx : x2 + dx;
        d = `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${c1x.toFixed(1)} ${y1.toFixed(1)}, ${c2x.toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`;
      }
      nextPaths.push({ ...edge, d });
    }
    setSvgSize({ w: Math.ceil(stageRect.width), h: Math.ceil(stageRect.height) });
    setEdgePaths(nextPaths);
  }, [edges]);

  useLayoutEffect(() => {
    recomputePaths();
    const stage = stageRef.current;
    if (!stage || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => recomputePaths());
    ro.observe(stage);
    return () => ro.disconnect();
  }, [recomputePaths, columns, locale]);

  const highlightedCodes = useMemo(() => {
    if (!hoveredCode) return null;
    const set = new Set<string>([hoveredCode]);
    for (const nb of neighborSetByCode.get(hoveredCode) ?? []) set.add(nb);
    return set;
  }, [hoveredCode, neighborSetByCode]);

  const registerCardRef = (code: string) => (el: HTMLButtonElement | null) => {
    if (el) cardRefs.current.set(code, el);
    else cardRefs.current.delete(code);
  };

  return (
    <div className="mt-detail-canvas mt-map-canvas" data-slot="matters-relations-map">
      <header className="mt-hero">
        <div className="mt-section-head">
          <h1 className="mt-hero-title">{t("matters.map.title", undefined, locale)}</h1>
          <div className="mt-map-controls">
            <button
              type="button"
              className={`mt-mode-pill${!includeResolved ? " is-active" : ""}`}
              aria-pressed={!includeResolved}
              onClick={() => setIncludeResolved(false)}
            >
              {t("matters.map.openOnly", undefined, locale)}
            </button>
            <button
              type="button"
              className={`mt-mode-pill${includeResolved ? " is-active" : ""}`}
              aria-pressed={includeResolved}
              onClick={() => setIncludeResolved(true)}
            >
              {t("matters.map.includeResolved", undefined, locale)}
            </button>
          </div>
        </div>
        <p className="mt-lead-prose">{t("matters.map.subtitle", undefined, locale)}</p>
        <div className="mt-map-legend" aria-label={t("matters.map.title", undefined, locale)}>
          <span className="mt-map-legend-item">
            <span className="mt-map-swatch is-prereq" aria-hidden="true" />
            <span>{t("matters.map.legendPrereq", undefined, locale)}</span>
          </span>
          <span className="mt-map-legend-item">
            <span className="mt-map-swatch is-supports" aria-hidden="true" />
            <span>{t("matters.map.legendSupports", undefined, locale)}</span>
          </span>
          <span className="mt-map-legend-item">
            <span className="mt-map-swatch is-related" aria-hidden="true" />
            <span>{t("matters.map.legendRelated", undefined, locale)}</span>
          </span>
        </div>
      </header>

      {visibleMatters.length === 0 ? (
        <div className="mt-calm-empty">
          <p className="mt-calm-hint">{t("matters.map.empty", undefined, locale)}</p>
        </div>
      ) : (
        <>
          {columns.length === 0 ? (
            <div className="mt-inline-drawer">
              <p className="mt-calm-hint">{t("matters.map.noLinksYet", undefined, locale)}</p>
            </div>
          ) : (
            <div className="mt-map-stage" ref={stageRef} data-slot="matters-map-stage">
              {svgSize.w > 0 && svgSize.h > 0 && edgePaths.length > 0 && (
                <svg
                  className="mt-map-svg"
                  width={svgSize.w}
                  height={svgSize.h}
                  viewBox={`0 0 ${svgSize.w} ${svgSize.h}`}
                  aria-hidden="true"
                >
                  <defs>
                    <marker
                      id="mt-arrow-prereq"
                      viewBox="0 0 8 8"
                      refX="7"
                      refY="4"
                      markerWidth="6"
                      markerHeight="6"
                      orient="auto"
                    >
                      <path d="M 0 1 L 7 4 L 0 7 z" className="mt-map-marker-prereq" />
                    </marker>
                    <marker
                      id="mt-arrow-supports"
                      viewBox="0 0 8 8"
                      refX="7"
                      refY="4"
                      markerWidth="6"
                      markerHeight="6"
                      orient="auto"
                    >
                      <path d="M 0 1 L 7 4 L 0 7 z" className="mt-map-marker-supports" />
                    </marker>
                  </defs>
                  {edgePaths.map((ep) => {
                    const active =
                      !hoveredCode || ep.fromCode === hoveredCode || ep.toCode === hoveredCode;
                    return (
                      <path
                        key={ep.id}
                        d={ep.d}
                        className={`mt-map-edge is-${ep.relation}${active ? "" : " is-dim"}`}
                        markerEnd={
                          ep.relation === "prereq"
                            ? "url(#mt-arrow-prereq)"
                            : ep.relation === "supports"
                              ? "url(#mt-arrow-supports)"
                              : undefined
                        }
                      />
                    );
                  })}
                </svg>
              )}

              <div className="mt-map-columns" data-cols={String(columns.length)}>
                {columns.map((col) => (
                  <div key={col.depth} className="mt-map-col">
                    <span className="mt-ui-eyebrow">{t(col.labelKey, undefined, locale)}</span>
                    <div className="mt-map-col-stack">
                      {col.items.map((m) => {
                        const dimmed = highlightedCodes !== null && !highlightedCodes.has(m.code);
                        const isResolved = m.statusGate === "resolved";
                        return (
                          <button
                            key={m.id}
                            ref={registerCardRef(m.code)}
                            type="button"
                            className={`mt-map-node${dimmed ? " is-dim" : ""}${isResolved ? " is-resolved" : ""}${m.isReviewDue ? " is-review-due" : ""}`}
                            data-map-node={m.code}
                            onMouseEnter={() => setHoveredCode(m.code)}
                            onMouseLeave={() => setHoveredCode(null)}
                            onFocus={() => setHoveredCode(m.code)}
                            onBlur={() => setHoveredCode(null)}
                            onClick={() => onSelectMatter(m.code)}
                          >
                            <span className="mt-map-node-head">
                              <span className="mt-map-node-meta">
                                {[m.category, statusPillLabel(m, locale)].filter(Boolean).join(" · ")}
                              </span>
                              {m.isReviewDue && (
                                <span className="mt-live-badge is-attention">
                                  {t("matters.badge.reviewDue", undefined, locale)}
                                </span>
                              )}
                            </span>
                            <span className="mt-map-node-title">{m.displayTitle}</span>
                            {m.nextAction && !isResolved && (
                              <span className="mt-map-node-sub">{m.nextAction}</span>
                            )}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {unlinked.length > 0 && (
            <section className="mt-briefing-section" data-slot="matters-map-unlinked">
              <div>
                <h2 className="mt-section-heading">
                  {t("matters.map.unlinkedTitle", { n: unlinked.length }, locale)}
                </h2>
                <p className="mt-flat-sub">{t("matters.map.unlinkedHint", undefined, locale)}</p>
              </div>
              <div className="mt-map-orphan-grid">
                {unlinked.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    className={`mt-map-node${m.statusGate === "resolved" ? " is-resolved" : ""}`}
                    data-map-orphan={m.code}
                    onClick={() => onSelectMatter(m.code)}
                  >
                    <span className="mt-map-node-head">
                      <span className="mt-map-node-meta">
                        {[m.category, statusPillLabel(m, locale)].filter(Boolean).join(" · ")}
                      </span>
                      {m.statusGate === "proposed" && m.ageDays >= 2 && (
                        <span className="mt-live-badge is-attention">
                          {t("matters.badge.stale48h", undefined, locale)}
                        </span>
                      )}
                      {m.isReviewDue && (
                        <span className="mt-live-badge is-attention">
                          {t("matters.badge.reviewDue", undefined, locale)}
                        </span>
                      )}
                    </span>
                    <span className="mt-map-node-title">{m.displayTitle}</span>
                    {(m.nextAction || m.currentBrief) && (
                      <span className="mt-map-node-sub">{m.nextAction || m.currentBrief}</span>
                    )}
                  </button>
                ))}
              </div>
            </section>
          )}
        </>
      )}
    </div>
  );
}
