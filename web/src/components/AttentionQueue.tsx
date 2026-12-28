import { memo, useId, useMemo, useState, type ReactNode } from "react";
import { ArrowUpRight, ChevronDown, ChevronRight, CircleAlert, Clock3, Inbox, SlidersHorizontal } from "lucide-react";
import { needsVerification, type QueueEntry } from "../utils/attention";
import { t, useLocale, type Locale } from "../i18n/locale";
import type { AttentionProjectionResponse, Intervention } from "../types/attention";
import { names, timeOf, when } from "./ToolTrace";
import { describe } from "./RequestSummary";
import { AttentionEvidence, type AttentionEvidenceProps } from "./AttentionEvidence";
import { useBatchIgnore } from "./BatchIgnore";
import type { useRequestIgnore } from "./RequestIgnore";
import { CommandRiskStrip } from "./CommandRiskStrip";

type Workspace = AttentionProjectionResponse["workspaces"][number];
export type QueueSelection = { key: string; leading: boolean };
type RowActions = Omit<AttentionEvidenceProps, "item" | "riskShown"> & {
  ignoreButton: (row: Intervention) => ReactNode;
};

interface AttentionQueueProps extends Omit<RowActions, "ignoreButton"> {
  actions: ReturnType<typeof useRequestIgnore>;
  batchUnavailable: boolean;
  entries: QueueEntry[];
  history?: ReactNode;
  stale: boolean;
  selection: QueueSelection | null;
  onSelect: (selection: QueueSelection | null) => void;
  workspaces: Workspace[];
  workspaceFilter: Workspace | null;
  onWorkspaceFilterChange: (workspace: Workspace | null) => void;
  agentFilter: string;
  onAgentFilterChange: (agent: string) => void;
  agentOptions: string[];
}

function agentDisplay(raw: string, locale: Locale): string {
  if (raw === "goal" || raw === "goal_observer") return t("attention.agent.goal", undefined, locale);
  return names[raw] || raw;
}

// A related request has its own observer summary. Never show another call's
// command, transcript or terminal target as the evidence for this request.
function RelatedEvidence({ request }: { request: Intervention }) {
  const locale = useLocale();
  const agent = agentDisplay(request.agent, locale);
  return (
    <div className="br-evidence-pane" data-slot="attention-evidence">
      <p className="br-evidence-head">{describe(request, locale === "zh-CN").stamp}</p>
      {request.description && <p className="br-evidence-detail">{request.description}</p>}
      {request.turnUnavailable ? (
        <p className="br-muted">{t("attention.evidence.missingRestored", { n: request.turn, agent }, locale)}</p>
      ) : needsVerification(request) && (
        <p className="br-muted">{t(request.recovered ? "attention.health.recovered" : "attention.evidence.unverifiedResult", { agent }, locale)}</p>
      )}
    </div>
  );
}

function AttentionRow({ entry, expanded, onToggle, ignoreButton, statusInHeading, ...evidence }: RowActions & {
  entry: QueueEntry;
  statusInHeading: boolean;
  expanded: boolean;
  onToggle: () => void;
}) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const bodyId = useId();
  const labelId = bodyId + "-label";
  const { item, request, level, risk, unverified } = entry;
  const active = level === "waiting";
  const question = request?.kind === "question";
  const event = item.liveEvents?.find((ev) => ev.observationId === item.observationId);
  const heading = request?.turnUnavailable ? describe(request, zh).title
    : request?.title || (event && !event.summary ? event.tool || (zh ? "观察器记录" : "Observer event")
      : item.title.replace(/^\[(Codex|Claude|Pi)\]\s*/i, ""));
  const kind = request && !question && !request.turnUnavailable
    ? request.kind === "permission" ? (zh ? "权限请求" : "Permission") : (zh ? "输入请求" : "Input")
    : "";
  const workspace = request?.workspaceLabel || item.workspaceLabel;
  const status = unverified ? t("attention.group.unverified", undefined, locale)
    : question ? (zh ? "近期提问" : "Recent question")
    : item.attention === "needs_input" ? (zh ? "待确认" : "Unconfirmed")
    : item.attention !== "none" ? t("attention.bucket." + item.attention, undefined, locale)
    : t("attention.exec." + item.execution, undefined, locale);
  const source = [
    !statusInHeading && status,
    !request?.turnUnavailable && agentDisplay(request?.agent || item.agent, locale),
    workspace === "Unbound workspace" ? "" : workspace,
  ].filter(Boolean).join(" · ");
  const at = request ? new Date(request.observedAt * 1000).toISOString() : item.updatedAt;
  const stamp = entry.sameTurn && request
    ? new Date(at).toDateString() === new Date().toDateString() ? timeOf(at, true) : describe(request, zh).stamp
    : when(at, zh);
  const detail = [
    [request?.tool, kind].filter(Boolean).join(" "),
    request?.turnUnavailable && (zh ? "第 " + request.turn + " 轮无法核实" : "Turn " + request.turn + " unavailable"),
    item.unverifiedPrompt && !request && (zh ? "原轮次无法核实" : "Original turn unavailable"),
    stamp,
  ].filter(Boolean).join(" · ");

  return (
    <li className="br-queue-row" data-level={level}>
      <div className="br-queue-line">
        <button type="button" className="br-triage-item" data-attention-key={item.compositeKey}
          aria-expanded={expanded} aria-controls={bodyId} onClick={onToggle}>
          <ChevronRight className="br-row-caret" size={15} aria-hidden="true" />
          <span className="br-triage-copy" id={labelId}>
            <strong title={heading}>{heading}</strong>
            <span className="br-queue-context">
              {source && <span>{source}</span>}
              <span>{detail}</span>
            </span>
          </span>
        </button>
        {request && (
          <div className="br-turn-actions">
            {!request.turnUnavailable && (
              <button type="button" className={active ? "br-primary" : undefined}
                data-action="view-request-turn" aria-describedby={labelId}
                onClick={() => evidence.onSession(request.sessionId, false, undefined, request.turn, undefined, request.id)}>
                {t("attention.ignored.view", { n: request.turn }, locale)}
                <ArrowUpRight size={14} aria-hidden="true" />
              </button>
            )}
            {needsVerification(request) && !evidence.mockState && ignoreButton(request)}
          </div>
        )}
      </div>
      {risk && <CommandRiskStrip risk={item.commandRisk} compact collapsible />}
      <div id={bodyId} hidden={!expanded}>
        {expanded && (request && request !== item.intervention
          ? <RelatedEvidence request={request} />
          : <AttentionEvidence {...evidence} item={item} riskShown={risk} />)}
      </div>
    </li>
  );
}

export const AttentionQueue = memo(function AttentionQueue({
  entries, history, stale, selection, onSelect, workspaces, workspaceFilter, onWorkspaceFilterChange,
  agentFilter, onAgentFilterChange, agentOptions, actions, batchUnavailable, ...evidence
}: AttentionQueueProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [expanded, setExpanded] = useState<"review" | "other" | null>(null);
  const [limit, setLimit] = useState(6);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const moreId = useId();
  const filterId = useId();
  const selectedKey = selection?.key;
  const filtered = !!(workspaceFilter || agentFilter);
  const { waiting, warning, review, other, pinned, eligible } = useMemo(() => {
    const groups: Record<QueueEntry["level"], QueueEntry[]> = { waiting: [], warning: [], review: [], other: [] };
    const eligible = new Map<string, Intervention>();
    let pinned = 0;
    for (const entry of entries) {
      const { item, request, level } = entry;
      const matchesWorkspace = !workspaceFilter || (request && request !== item.intervention
        ? request.workspaceLabel === workspaceFilter.label
        : item.workspaceId === workspaceFilter.id);
      const mismatch = !matchesWorkspace || (agentFilter && (request?.agent || item.agent) !== agentFilter);
      if (mismatch) {
        const inspecting = level === "review" && selection?.leading && entry.key === selection.key;
        if (level !== "waiting" && level !== "warning" && !inspecting) continue;
        pinned++;
      } else if (needsVerification(request)) {
        // Pinned warnings outside the filter remain readable, never selectable.
        eligible.set(request.id, request);
      }
      groups[level].push(entry);
    }
    return { ...groups, pinned, eligible };
  }, [entries, workspaceFilter, agentFilter, selection]);

  const batch = useBatchIgnore(eligible, actions, batchUnavailable);
  const priority = [...waiting, ...warning];
  // Do not move an open row to a different list when it loses urgency.
  // That would reset keyboard focus and expand the entire review backlog.
  const inspected = selection?.leading && review.find((entry) => entry.key === selectedKey);
  const preview = inspected || (!priority.length ? review[0] : undefined);
  const leading = preview ? [...priority, preview] : priority;
  const remaining = preview ? review.filter((entry) => entry !== preview) : review;
  const quiet = leading.length === 0;
  const canFilter = filtered || filtersOpen || ((leading.length + remaining.length > 1 || expanded === "other")
    && (workspaces.length > 1 || agentOptions.length > 1));
  const allUnverified = review.every((entry) => entry.unverified);
  const inboxLabel = stale ? (zh ? "暂时无法核对提醒" : "Reminders unavailable")
    : waiting.length > 1 ? (zh ? `${waiting.length} 条请求需介入` : `${waiting.length} need your input`)
    : waiting.length ? (zh ? "需要你介入" : "Needs your input")
    : warning.length || (preview && !allUnverified) ? (zh ? "需要检查" : "For review")
    : preview ? t("attention.group.unverified", undefined, locale)
    : filtered ? (zh ? "筛选范围内暂无提醒" : "No matching reminders")
    : zh ? "暂未收到提醒" : "No reminders";
  const row = (entry: QueueEntry) => (
    <AttentionRow key={entry.key} entry={entry} {...evidence} ignoreButton={batch.ignoreButton}
      expanded={selectedKey === entry.key}
      statusInHeading={entry.level === "waiting" || (!stale && !priority.length && (batch.active || entry === preview) && allUnverified)}
      onToggle={() => onSelect(selectedKey === entry.key ? null : { key: entry.key, leading: leading.includes(entry) })} />
  );

  // Keep the selection reachable when a refresh inserts rows before it.
  const selectedReview = remaining.findIndex((entry) => entry.key === selectedKey);
  const selectedOther = other.findIndex((entry) => entry.key === selectedKey);
  const showing = selectedReview >= 0 ? "review" : selectedOther >= 0 ? "other" : expanded;
  const more = batch.active ? review.filter((entry) => entry.request && eligible.has(entry.request.id))
    : showing === "review" ? remaining : showing === "other" ? other : [];
  // Keep checked rows visible even if the next poll inserts a new item above them.
  const shown = batch.active ? more.reduce((end, entry, i) =>
    (entry.request && batch.ids.has(entry.request.id)) || entry.key === selectedKey ? i + 1 : end, 0)
    : Math.max(selectedReview + 1, selectedOther + 1);
  const visible = more.slice(0, Math.max(limit, shown));
  const front = batch.active ? waiting : leading;
  const toggle = (group: "review" | "other") => {
    if (selectedReview >= 0 || selectedOther >= 0) onSelect(null);
    setExpanded(showing === group ? null : group);
    setLimit(6);
  };
  const otherButton = !!other.length && (
    <button type="button" className="br-other-activity" aria-expanded={showing === "other"}
      aria-controls={moreId} onClick={() => toggle("other")}>
      <span className="br-tab-full">{t("attention.group.recorded", undefined, locale)} {other.length}</span>
      <span className="br-tab-short">{zh ? "其他活动" : "Other"} {other.length}</span>
      <ChevronDown size={13} aria-hidden="true" />
    </button>
  );
  const reviewLabel = remaining.every((entry) => entry.unverified)
    ? t("attention.group.unverified", undefined, locale) : zh ? "待检查" : "For review";
  return (
    <section className="br-queue" data-quiet={quiet} aria-label={t("attention.queue.aria", undefined, locale)}
      onKeyDown={(event) => {
        if (batch.active && event.key === "Escape" && !event.defaultPrevented && !(event.target instanceof HTMLSelectElement)) {
          event.preventDefault();
          batch.cancel();
        }
      }}>
      <div className="br-queue-top">
        <h2 className="br-queue-state" aria-live="polite" aria-atomic="true" tabIndex={-1} ref={batch.heading}>
          {quiet ? <Inbox size={16} aria-hidden="true" />
            : waiting.length || warning.length ? <CircleAlert size={16} aria-hidden="true" /> : <Clock3 size={15} aria-hidden="true" />}
          {inboxLabel}
        </h2>
        {!batch.active && quiet && otherButton}
        {canFilter && (
          <button type="button" className="br-queue-filter" aria-expanded={filtersOpen || filtered}
            aria-controls={filterId} title={zh ? "筛选活动" : "Filter activity"}
            aria-label={filtered ? t("attention.queue.clear", undefined, locale) : zh ? "筛选活动" : "Filter activity"}
            onClick={() => {
              if (filtered) { onWorkspaceFilterChange(null); onAgentFilterChange(""); }
              setFiltersOpen(!filtered && !filtersOpen);
            }}>
            <SlidersHorizontal size={14} aria-hidden="true" />
            {filtered && t("attention.queue.clear", undefined, locale)}
          </button>
        )}
        {history}
      </div>
      <div className="br-triage-filters" id={filterId} hidden={!canFilter || !(filtersOpen || filtered)}>
        <select aria-label={t("attention.queue.allWorkspaces", undefined, locale)}
          value={workspaceFilter?.id ?? ""}
          onChange={(e) => onWorkspaceFilterChange(workspaces.find((ws) => ws.id === e.target.value) ?? null)}>
          <option value="">{t("attention.queue.allWorkspaces", undefined, locale)}</option>
          {workspaceFilter && !workspaces.some((ws) => ws.id === workspaceFilter.id) && (
            <option value={workspaceFilter.id}>{workspaceFilter.label}</option>
          )}
          {workspaces.map((ws) => <option key={ws.id} value={ws.id}>{ws.label}</option>)}
        </select>
        <select aria-label={t("attention.queue.allAgents", undefined, locale)} value={agentFilter}
          onChange={(e) => onAgentFilterChange(e.target.value)}>
          <option value="">{t("attention.queue.allAgents", undefined, locale)}</option>
          {agentFilter && !agentOptions.includes(agentFilter) && (
            <option value={agentFilter}>{agentDisplay(agentFilter, locale)}</option>
          )}
          {agentOptions.map((ag) => <option key={ag} value={ag}>{agentDisplay(ag, locale)}</option>)}
        </select>
        {pinned > 0 && <span role="status">{zh ? `另显示 ${pinned} 条筛选范围外的提醒`
          : `Also showing ${pinned} ${pinned === 1 ? "item" : "items"} outside the filter`}</span>}
      </div>
      {!!front.length && <ul className="br-queue-list">{front.map(row)}</ul>}
      {batch.active && batch.toolbar([...warning, ...visible].flatMap(({ request }) =>
        request && eligible.has(request.id) ? [request] : []))}
      {batch.active && !!warning.length && <ul className="br-queue-list">{warning.map(row)}</ul>}
      {!batch.active && !quiet && (!!remaining.length || !!other.length || batch.start) && <div className="br-queue-foot">
        {!!remaining.length && <button type="button" className="br-review-toggle" aria-expanded={showing === "review"}
          aria-controls={moreId} onClick={() => toggle("review")}>
          <Clock3 size={14} aria-hidden="true" />
          {preview || warning.some((entry) => entry.unverified)
            ? (zh ? `另有 ${remaining.length} 条${reviewLabel}` : `${remaining.length} more to review`)
            : `${reviewLabel} ${remaining.length}`}
          <ChevronDown size={13} aria-hidden="true" />
        </button>}
        {batch.start}
        {otherButton}
      </div>}
      <div id={moreId} hidden={!more.length} className="br-queue-extra">
        {!!more.length && <ul className="br-queue-list">{visible.map(row)}</ul>}
        {more.length > visible.length && <button type="button" className="br-more" onClick={() => setLimit(visible.length + 12)}>
          {zh ? "显示更多" : "Show more"}
        </button>}
      </div>
    </section>
  );
});
