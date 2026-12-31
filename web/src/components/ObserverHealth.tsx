import { useReadEffect } from "../api/useReadEffect";
import "../i18n/registerAttention";
import { useId, useState } from "react";
import { ArrowUpRight, ChevronRight, RefreshCw } from "lucide-react";
import { fetchObserverHealth } from "../api/attentionClient";
import { t, useLocale } from "../i18n/locale";
import { localizeBackendText } from "../i18n/messages";
import type {
  AttentionProjectionResponse, Intervention, ObserverHealthAgent, ObserverHealthResponse, ObserverSignal,
} from "../types/attention";
import { formatMonthDay, formatMonthDayYear, names, timeOf } from "../utils/timeLabels";
import type { OverviewProps } from "./ToolTrace";

type Props = {
  attention?: AttentionProjectionResponse;
  onSession?: OverviewProps["onSession"];
};

const states: ObserverSignal["status"][] = ["possible", "unverified", "progress", "logOnly"];

function SignalTime({ at }: { at?: number | null }) {
  const locale = useLocale();
  if (!at) return <span>{t("attention.health.noTime", undefined, locale)}</span>;
  const date = new Date(at * 1000);
  const now = new Date();
  const zh = locale === "zh-CN";
  const day = now.getFullYear() !== date.getFullYear() ? formatMonthDayYear(date, zh) :
    now.toDateString() === date.toDateString() ? "" : formatMonthDay(date, zh);
  return (
    <time dateTime={date.toISOString()} title={date.toLocaleString(locale)}>
      {day && day + " "}{timeOf(date.toISOString(), true)}
    </time>
  );
}

function HealthCard({ source, available, seconds, limit, links, onSession }: {
  source: ObserverHealthAgent;
  available: boolean;
  seconds?: number;
  limit?: number;
  links: Map<string, Intervention>;
  onSession?: Props["onSession"];
}) {
  const locale = useLocale();
  const { agent, configuration, records = [] } = source;
  const label = agent === "claude" ? "Claude Code" : names[agent] || agent;
  const aged = records.filter((r) => r.reason === "aged").length;
  return (
    <article className="br-health-card" data-observer={agent} aria-label={label}>
      <div className="br-health-line">
        <strong>{label}</strong>
        <span className="br-health-config">{t("attention.health.config." + configuration.state, undefined, locale)}</span>
      </div>
      {configuration.missing?.length ? (
        <p>{t("attention.health.missing", { slots: configuration.missing.join(", ") }, locale)}</p>
      ) : null}
      {available && (
        <>
          <dl className="br-health-times">
            <div>
              <dt>{t("attention.health.request", undefined, locale)}</dt>
              <dd><SignalTime at={source.lastRequestAt} /></dd>
            </div>
            <div>
              <dt>{t("attention.health.paired", undefined, locale)}</dt>
              <dd><SignalTime at={source.lastPairedEndAt} /></dd>
            </div>
          </dl>
          {source.unavailable ? <p>{t("attention.health.unknown", undefined, locale)}</p>
            : records.length === 0 ? (
              <p>{t(source.lastRequestAt ? "attention.health.noEvidence" : "attention.health.empty", undefined, locale)}</p>
            ) : (
              <>
                <dl className="br-health-counts">
                  {states.map((state) => {
                    const count = records.filter((r) => r.status === state).length;
                    return count ? (
                      <div key={state} data-health-state={state}>
                        <dt>{t("attention.health." + state, undefined, locale)}</dt>
                        <dd>{count}</dd>
                      </div>
                    ) : null;
                  })}
                </dl>
                {aged > 0 && <p>{t("attention.health.aged", { n: aged }, locale)}</p>}
                {source.repeated && <p className="br-health-hint">{t("attention.health.repeated", undefined, locale)}</p>}
                <details className="br-health-evidence">
                  <summary>
                    <ChevronRight size={13} aria-hidden="true" />
                    {t("attention.health.details", undefined, locale)}
                  </summary>
                  <ol>
                    {records.map((record, index) => {
                      const row = record.linkId && links.get(record.linkId);
                      const link = row && !row.turnUnavailable && row.turn === record.turn && row.agent === agent ? row : null;
                      const turn = record.turn && t("attention.health.turn", { n: record.turn }, locale);
                      const reason = record.reason === "aged" ? "old" : record.reason;
                      return (
                        <li key={record.linkId || record.at + "-" + index}>
                          <div className="br-health-line">
                            <strong>{t("attention.health." + record.status, undefined, locale)}</strong>
                            {link && onSession ? (
                              <button type="button" onClick={() =>
                                onSession(link.sessionId, false, undefined, link.turn, undefined, link.id)}>
                                {t("attention.ignored.view", { n: link.turn }, locale)}
                                <ArrowUpRight size={12} aria-hidden="true" />
                              </button>
                            ) : turn && <span>{turn}</span>}
                          </div>
                          <div className="br-health-stamps">
                            <SignalTime at={record.at} />
                            {record.resultAt && <> → <SignalTime at={record.resultAt} /></>}
                          </div>
                          {link && <p className="br-health-target">
                            {[localizeBackendText(link.workspaceLabel, locale), link.tool].filter(Boolean).join(" · ")}
                          </p>}
                          <p>{t("attention.health." + reason, { seconds: seconds ?? 60 }, locale)}</p>
                          {record.clearedByLog && <p>{t("attention.health.cleared", undefined, locale)}</p>}
                        </li>
                      );
                    })}
                  </ol>
                </details>
              </>
            )}
          {source.limited && <p>{t("attention.health.limited", { limit: limit ?? 20 }, locale)}</p>}
        </>
      )}
    </article>
  );
}

export function ObserverHealth({ attention, onSession }: Props) {
  const locale = useLocale();
  const [report, setReport] = useState<ObserverHealthResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const titleId = useId();
  const links = new Map<string, Intervention>();
  for (const item of attention?.items ?? []) {
    if (item.intervention) links.set(item.intervention.id, item.intervention);
    for (const row of item.otherInterventions ?? []) links.set(row.id, row);
  }
  const visibleRequests = [...links.keys()].sort().join(",") + "|" + attention?.counts.ignored;

  // Keep checking independently if Activity fails. A visibility change or
  // an ignore/restore also invalidates any in-flight diagnostic immediately.
  useReadEffect(() => {
    let timer: number | undefined;
    let controller: AbortController | undefined;
    const reload = async () => {
      window.clearTimeout(timer);
      controller?.abort();
      if (document.hidden) return;
      controller = new AbortController();
      const { signal } = controller;
      setLoading(true);
      try {
        const data = await fetchObserverHealth(AbortSignal.any([signal, AbortSignal.timeout(15000)]));
        if (signal.aborted) return;
        setReport(data);
        let delay = 15000;
        for (const agent of data.agents) {
          for (const record of agent.records ?? []) {
            if (record.expiresAt) delay = Math.min(delay, record.expiresAt * 1000 - Date.now());
          }
        }
        timer = window.setTimeout(reload, Math.max(500, Math.ceil(delay)));
      } catch {
        if (!signal.aborted) {
          setReport(null);
          timer = window.setTimeout(reload, 15000);
        }
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    };
    void reload();
    document.addEventListener("visibilitychange", reload);
    return () => {
      window.clearTimeout(timer);
      controller?.abort();
      document.removeEventListener("visibilitychange", reload);
    };
  }, [visibleRequests, revision]);

  if (report?.error === "mock_only") return null;
  return (
    <section className="br-observer-health" data-slot="observer-health" aria-labelledby={titleId} aria-busy={loading}>
      <div className="br-health-head">
        <h3 id={titleId}>{t("attention.health.title", undefined, locale)}</h3>
        <div className="br-health-actions">
          {attention && (
            <a href={"/manage?section=observers&lang=" + locale}>
              {t("attention.health.settings", undefined, locale)} <ArrowUpRight size={12} aria-hidden="true" />
            </a>
          )}
          {report?.checkedAt && <SignalTime at={report.checkedAt} />}
          <button type="button" disabled={loading} className="tp-keycap bh-icon-keycap"
            aria-label={t("attention.health.refresh", undefined, locale)}
            title={t("attention.health.refresh", undefined, locale)} onClick={() => setRevision((v) => v + 1)}>
            <RefreshCw size={13} aria-hidden="true" />
          </button>
        </div>
      </div>
      <p>{t("attention.health.scope", undefined, locale)}</p>
      {!report && loading ? <p role="status">{t("attention.health.checking", undefined, locale)}</p>
        : !report?.ok ? <p role="status">{t("attention.health.failed", undefined, locale)}</p>
        : report.incomplete && <p role="status">{t("attention.health.partial", undefined, locale)}</p>}
      {report && report.agents.length > 0 && (
        <div className="br-health-grid">
          {report.agents.map((source) => (
            <HealthCard key={source.agent} source={source} available={report.ok} limit={report.limit}
              seconds={report.graceSeconds} links={links} onSession={onSession} />
          ))}
        </div>
      )}
      {report?.ok && (
        <details className="br-health-method">
          <summary><ChevronRight size={13} aria-hidden="true" />{t("attention.health.method", undefined, locale)}</summary>
          <p>{t("attention.health.rules", { limit: report.limit ?? 20, seconds: report.graceSeconds ?? 60 }, locale)}</p>
          <p>{t("attention.health.delivery", undefined, locale)}</p>
        </details>
      )}
    </section>
  );
}
