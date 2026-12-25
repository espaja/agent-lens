import { useEffect, useMemo, useRef, useState } from "react";
import { Activity, ArrowUpRight, Command, Filter, RefreshCw, Search, Sparkles } from "lucide-react";
import { t, type Locale } from "../../../i18n/locale";
import type {
  UsageCurrency,
  UsageLiveSession,
  UsageMetricKey,
  UsageRangeKey,
} from "../../../types/usage";
import { useDialogSurface } from "../../ui/useDialogSurface";
import { agentDotClass, formatCurrency, formatTokens } from "../format";

export interface UsageCommandPaletteProps {
  open: boolean;
  onClose: () => void;
  locale: Locale;
  liveSessions: UsageLiveSession[];
  models: string[];
  workspaces: Array<{ id: string; label: string }>;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
  onSelectRange: (range: UsageRangeKey) => void;
  onSelectAgent: (agent: string) => void;
  onSelectModel: (model: string) => void;
  onSelectWorkspace: (wsId: string) => void;
  onSelectMetric: (metric: UsageMetricKey) => void;
  onSelectCurrency: (currency: UsageCurrency) => void;
  onSync: () => void;
  onResetFilters: () => void;
  onOpenSession: (sessionId: string) => void;
}

interface PaletteItem {
  id: string;
  group: string;
  label: string;
  hint?: string;
  keywords: string;
  kind: "live" | "action" | "range" | "agent" | "model" | "workspace";
  agentDot?: string;
  onRun: () => void;
}

/**
 * Keyboard-first ⌘K command & filter palette inspired by pacocoursey/cmdk.
 * Reuses Backread's useDialogSurface for strict focus trap & Escape handling.
 */
export function UsageCommandPalette({
  open,
  onClose,
  locale,
  liveSessions,
  models,
  workspaces,
  currency,
  exchangeRates,
  onSelectRange,
  onSelectAgent,
  onSelectModel,
  onSelectWorkspace,
  onSelectMetric,
  onSelectCurrency,
  onSync,
  onResetFilters,
  onOpenSession,
}: UsageCommandPaletteProps) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);

  const { surfaceRef, backdropProps } = useDialogSurface<HTMLDivElement>({
    open,
    onClose,
    initialFocusRef: inputRef,
  });

  useEffect(() => {
    if (open) {
      setQuery("");
      setActiveIndex(0);
    }
  }, [open]);

  const allItems = useMemo<PaletteItem[]>(() => {
    const zh = locale === "zh-CN";
    const items: PaletteItem[] = [];

    for (const ls of liveSessions) {
      const tps = ls.recentTps ? `${ls.recentTps} tok/s` : "";
      items.push({
        id: `live:${ls.sessionId}`,
        group: t("usage.cmdk.groupLive", undefined, locale),
        label: ls.title,
        hint: [ls.agentLabel, ls.model, tps, formatCurrency(ls.costUsd, currency, exchangeRates)]
          .filter(Boolean)
          .join(" · "),
        keywords: `${ls.title} ${ls.agentLabel} ${ls.model} ${ls.workspaceLabel} live running`,
        kind: "live",
        agentDot: ls.agent,
        onRun: () => onOpenSession(ls.sessionId),
      });
    }

    items.push(
      {
        id: "act:sync",
        group: t("usage.cmdk.groupActions", undefined, locale),
        label: t("usage.action.sync", undefined, locale),
        hint: zh ? "立即扫描最新日志" : "Scan latest local transcripts",
        keywords: "sync refresh scan 同步 刷新",
        kind: "action",
        onRun: onSync,
      },
      {
        id: "act:clear",
        group: t("usage.cmdk.groupActions", undefined, locale),
        label: t("usage.cmdk.clearFilters", undefined, locale),
        hint: zh ? "恢复全部 Agent / 模型 / 工作区" : "Reset agent, model & workspace",
        keywords: "clear reset filter 清空 重置 筛选",
        kind: "action",
        onRun: onResetFilters,
      },
    );

    const ranges: UsageRangeKey[] = ["today", "24h", "7d", "14d", "30d", "all"];
    for (const rk of ranges) {
      items.push({
        id: `range:${rk}`,
        group: t("usage.cmdk.groupRanges", undefined, locale),
        label: `${t("usage.cmdk.rangePrefix", undefined, locale)} ${t(`usage.range.${rk}`, undefined, locale)}`,
        keywords: `range time ${rk} ${t(`usage.range.${rk}`, undefined, locale)}`,
        kind: "range",
        onRun: () => onSelectRange(rk),
      });
    }

    for (const mk of ["cost", "tokens", "requests"] as const) {
      const lbl = t(
        mk === "cost"
          ? "usage.trend.metricCost"
          : mk === "tokens"
            ? "usage.trend.metricTokens"
            : "usage.trend.metricRequests",
        undefined,
        locale,
      );
      items.push({
        id: `metric:${mk}`,
        group: t("usage.cmdk.groupActions", undefined, locale),
        label: `${t("usage.cmdk.metricPrefix", undefined, locale)} ${lbl}`,
        keywords: `metric chart ${mk} ${lbl}`,
        kind: "action",
        onRun: () => onSelectMetric(mk),
      });
    }

    for (const cur of ["USD", "CNY", "EUR", "JPY"] as const) {
      items.push({
        id: `cur:${cur}`,
        group: t("usage.cmdk.groupActions", undefined, locale),
        label: `${t("usage.cmdk.currencyPrefix", undefined, locale)} ${cur}`,
        keywords: `currency money ${cur} 币种 汇率`,
        kind: "action",
        onRun: () => onSelectCurrency(cur),
      });
    }

    for (const [id, lbl] of [
      ["antigravity", "Antigravity"],
      ["claude", "Claude Code"],
      ["codex", "Codex"],
      ["pi", "Pi"],
    ] as const) {
      items.push({
        id: `agent:${id}`,
        group: t("usage.cmdk.groupAgents", undefined, locale),
        label: lbl,
        hint: zh ? "仅看该 Agent" : "Filter agent",
        keywords: `agent ${id} ${lbl}`,
        kind: "agent",
        agentDot: id,
        onRun: () => onSelectAgent(id),
      });
    }

    for (const m of models.slice(0, 24)) {
      items.push({
        id: `model:${m}`,
        group: t("usage.cmdk.groupModels", undefined, locale),
        label: m,
        hint: zh ? "按模型筛选" : "Filter model",
        keywords: `model ${m}`,
        kind: "model",
        onRun: () => onSelectModel(m),
      });
    }

    for (const ws of workspaces.slice(0, 16)) {
      items.push({
        id: `ws:${ws.id}`,
        group: t("usage.cmdk.groupWorkspaces", undefined, locale),
        label: ws.label,
        hint: zh ? "按工作区筛选" : "Filter workspace",
        keywords: `workspace project ${ws.label} ${ws.id}`,
        kind: "workspace",
        onRun: () => onSelectWorkspace(ws.id),
      });
    }

    return items;
  }, [
    locale,
    liveSessions,
    models,
    workspaces,
    currency,
    exchangeRates,
    onOpenSession,
    onSync,
    onResetFilters,
    onSelectRange,
    onSelectMetric,
    onSelectCurrency,
    onSelectAgent,
    onSelectModel,
    onSelectWorkspace,
  ]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return allItems.slice(0, 28);
    const terms = q.split(/\s+/).filter(Boolean);
    return allItems.filter((it) => {
      const hay = `${it.label} ${it.hint ?? ""} ${it.keywords}`.toLowerCase();
      return terms.every((term) => hay.includes(term));
    });
  }, [allItems, query]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query]);

  if (!open) return null;

  const grouped: Array<{ group: string; items: Array<{ item: PaletteItem; flatIdx: number }> }> = [];
  const groupIdx = new Map<string, number>();
  filtered.forEach((item, flatIdx) => {
    const existing = groupIdx.get(item.group);
    if (existing !== undefined) {
      grouped[existing].items.push({ item, flatIdx });
    } else {
      groupIdx.set(item.group, grouped.length);
      grouped.push({ group: item.group, items: [{ item, flatIdx }] });
    }
  });

  const runItem = (item: PaletteItem | undefined) => {
    if (!item) return;
    onClose();
    item.onRun();
  };

  return (
    <div className="usg-cmdk-backdrop" {...backdropProps}>
      <div
        ref={surfaceRef}
        className="usg-cmdk-dialog"
        role="dialog"
        aria-modal="true"
        aria-label={t("usage.cmdk.title", undefined, locale)}
        data-slot="usage-cmdk"
        tabIndex={-1}
      >
        <div className="usg-cmdk-input-row">
          <Search size={15} className="usg-cmdk-icon" aria-hidden="true" />
          <input
            ref={inputRef}
            type="text"
            className="usg-cmdk-input"
            placeholder={t("usage.cmdk.placeholder", undefined, locale)}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "ArrowDown") {
                e.preventDefault();
                setActiveIndex((prev) => (filtered.length ? (prev + 1) % filtered.length : 0));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setActiveIndex((prev) =>
                  filtered.length ? (prev - 1 + filtered.length) % filtered.length : 0,
                );
              } else if (e.key === "Enter") {
                e.preventDefault();
                runItem(filtered[activeIndex]);
              }
            }}
          />
          <kbd className="usg-kbd">ESC</kbd>
        </div>

        <div className="usg-cmdk-list" role="listbox">
          {filtered.length === 0 ? (
            <div className="usg-cmdk-empty">{t("usage.cmdk.empty", undefined, locale)}</div>
          ) : (
            grouped.map((section) => (
              <div key={section.group} className="usg-cmdk-group">
                <div className="usg-cmdk-group-title">{section.group}</div>
                {section.items.map(({ item, flatIdx }) => {
                  const isAct = flatIdx === activeIndex;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      role="option"
                      aria-selected={isAct}
                      className={`usg-cmdk-item${isAct ? " is-active" : ""}`}
                      onMouseEnter={() => setActiveIndex(flatIdx)}
                      onClick={() => runItem(item)}
                    >
                      <span className="usg-cmdk-item-main">
                        {item.kind === "live" && <span className="usg-live-dot" aria-hidden="true" />}
                        {item.kind !== "live" && item.agentDot && (
                          <span className={agentDotClass(item.agentDot)} aria-hidden="true" />
                        )}
                        {item.kind === "action" && item.id === "act:sync" && (
                          <RefreshCw size={13} aria-hidden="true" />
                        )}
                        {item.kind === "action" && item.id !== "act:sync" && (
                          <Sparkles size={13} aria-hidden="true" />
                        )}
                        {item.kind === "range" && <Activity size={13} aria-hidden="true" />}
                        {(item.kind === "model" || item.kind === "workspace") && (
                          <Filter size={13} aria-hidden="true" />
                        )}
                        <span className="usg-cmdk-item-label">{item.label}</span>
                      </span>
                      <span className="usg-cmdk-item-right">
                        {item.hint && <span className="usg-cmdk-item-hint mono">{item.hint}</span>}
                        {item.kind === "live" && <ArrowUpRight size={13} aria-hidden="true" />}
                      </span>
                    </button>
                  );
                })}
              </div>
            ))
          )}
        </div>

        <div className="usg-cmdk-foot">
          <span>
            <Command size={11} aria-hidden="true" />K · {t("usage.cmdk.footerHint", undefined, locale)}
          </span>
          <span className="mono">{formatTokens(filtered.length)}</span>
        </div>
      </div>
    </div>
  );
}
