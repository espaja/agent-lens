import { CircleAlert, Clock3, Radio, Target } from "lucide-react";
import { t, useLocale, type Locale } from "../i18n/locale";
import type { AttentionItem } from "../types/attention";
import { names, when } from "./ToolTrace";

export interface AttentionQueueProps {
  items: AttentionItem[];
  selectedKey: string;
  onSelect: (compositeKey: string) => void;
  workspaces: Array<{ id: string; label: string }>;
  workspaceFilter: string;
  onWorkspaceFilterChange: (wsId: string) => void;
  agentFilter: string;
  onAgentFilterChange: (agent: string) => void;
  agentOptions: string[];
}

function agentDisplay(raw: string, locale: Locale): string {
  if (raw === "goal" || raw === "goal_observer") {
    return t("attention.agent.goal", undefined, locale);
  }
  return names[raw] || raw;
}

export function AttentionQueue({
  items,
  selectedKey,
  onSelect,
  workspaces,
  workspaceFilter,
  onWorkspaceFilterChange,
  agentFilter,
  onAgentFilterChange,
  agentOptions,
}: AttentionQueueProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";

  const needsAttention = items.filter((it) => it.attention !== "none");
  const working = items.filter((it) => it.attention === "none" && it.execution === "working");
  const waiting = items.filter(
    (it) => it.attention === "none" && (it.category === "dependency_blocked" || it.execution === "paused"),
  );
  const unverified = items.filter((it) => it.attention === "none" && it.execution === "unknown");
  const finished = items.filter(
    (it) =>
      it.attention === "none" &&
      it.execution !== "working" &&
      it.execution !== "unknown" &&
      it.execution !== "paused" &&
      it.category !== "dependency_blocked",
  );

  const groups: Array<{ id: string; label: string; rows: AttentionItem[] }> = [
    { id: "needs", label: t("attention.group.needsAttention", undefined, locale), rows: needsAttention },
    { id: "working", label: t("attention.group.working", undefined, locale), rows: working },
    { id: "waiting", label: t("attention.group.waiting", undefined, locale), rows: waiting },
    { id: "unverified", label: t("attention.group.unverified", undefined, locale), rows: unverified },
    { id: "finished", label: t("attention.group.finished", undefined, locale), rows: finished },
  ].filter((g) => g.rows.length > 0);

  return (
    <section className="br-triage-rail" aria-label={t("attention.queue.aria", undefined, locale)}>
      <div className="br-triage-filters">
        <select
          aria-label={t("attention.queue.allWorkspaces", undefined, locale)}
          value={workspaceFilter}
          onChange={(e) => onWorkspaceFilterChange(e.target.value)}
        >
          <option value="">{t("attention.queue.allWorkspaces", undefined, locale)}</option>
          {workspaces.map((ws) => (
            <option key={ws.id} value={ws.id}>
              {ws.label}
            </option>
          ))}
        </select>

        <select
          aria-label={t("attention.queue.allAgents", undefined, locale)}
          value={agentFilter}
          onChange={(e) => onAgentFilterChange(e.target.value)}
        >
          <option value="">{t("attention.queue.allAgents", undefined, locale)}</option>
          {agentOptions.map((ag) => (
            <option key={ag} value={ag}>
              {agentDisplay(ag, locale)}
            </option>
          ))}
        </select>
      </div>

      {groups.length === 0 ? (
        <p className="br-triage-empty">{t("attention.queue.empty", undefined, locale)}</p>
      ) : (
        <div className="br-triage-groups">
          {groups.map((grp) => (
            <div key={grp.id} className="br-triage-group">
              <div className="br-triage-group-head">
                <span>{grp.label}</span>
                <span>{grp.rows.length}</span>
              </div>
              <div className="br-triage-list">
                {grp.rows.map((it) => {
                  const isSel = it.compositeKey === selectedKey;
                  const tone =
                    it.attention === "needs_input" || it.severity === "critical"
                      ? "is-danger"
                      : it.attention === "loop_risk" || it.attention === "review_required"
                        ? "is-warn"
                        : it.execution === "working"
                          ? "is-live"
                          : "is-quiet";
                  return (
                    <button
                      key={it.compositeKey}
                      type="button"
                      data-attention-key={it.compositeKey}
                      aria-pressed={isSel}
                      className={`br-triage-item ${tone}${isSel ? " is-selected" : ""}`}
                      onClick={() => onSelect(it.compositeKey)}
                    >
                      <div className="br-triage-item-top">
                        <span className="br-triage-status">
                          {it.attention !== "none" ? (
                            <CircleAlert size={13} aria-hidden="true" />
                          ) : it.kind === "goal_alert" ? (
                            <Target size={13} aria-hidden="true" />
                          ) : it.kind === "live_observation" ? (
                            <Radio size={13} aria-hidden="true" />
                          ) : (
                            <Clock3 size={13} aria-hidden="true" />
                          )}
                          <span>
                            {it.attention !== "none"
                              ? t(`attention.bucket.${it.attention}`, undefined, locale)
                              : t(`attention.exec.${it.execution}`, undefined, locale)}
                          </span>
                        </span>
                        <time className="br-triage-time">{when(it.updatedAt, zh)}</time>
                      </div>
                      <strong className="br-triage-title">{it.title}</strong>
                      <div className="br-triage-sub">
                        <span>{agentDisplay(it.agent, locale)}</span>
                        <span>·</span>
                        <span>{it.workspaceLabel}</span>
                        <span>·</span>
                        <span className={`br-fresh-tag is-${it.freshness}`}>
                          {t(`attention.fresh.${it.freshness}`, undefined, locale)}
                        </span>
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
