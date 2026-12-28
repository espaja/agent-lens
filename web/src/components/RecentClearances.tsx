import "../i18n/registerAttention";
import { useEffect, useId, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { ArrowUpRight, ChevronRight, RefreshCw, RotateCcw, Search } from "lucide-react";
import { fetchClearedRequests } from "../api/attentionClient";
import { t, useLocale } from "../i18n/locale";
import type { AttentionProjectionResponse, ClearedRequest } from "../types/attention";
import { useRequestIgnore } from "./RequestIgnore";
import { describe } from "./RequestSummary";
import type { OverviewProps } from "./ToolTrace";
import { formatClock23, formatMonthDay } from "../utils/timeLabels";

const live = (row: ClearedRequest) => row.clearing.expiresAt * 1000 > Date.now();

function useClearances(refresh?: AttentionProjectionResponse, target?: ClearedRequest) {
  const [rows, setRows] = useState<ClearedRequest[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  const reading = useRef<AbortController | null>(null);
  const retry = () => setRevision((n) => n + 1);
  useEffect(() => {
    let timer: number;
    const read = async () => {
      window.clearTimeout(timer);
      reading.current?.abort();
      if (document.hidden) return;
      const controller = new AbortController();
      reading.current = controller;
      try {
        const data = await fetchClearedRequests(AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]), target);
        if (!controller.signal.aborted) {
          setRows(data.filter(live));
          setFailed(false);
        }
      } catch {
        if (!controller.signal.aborted) {
          setRows(null);
          setFailed(true);
        }
      } finally {
        // Activity refreshes normally drive the panel. Keep a fallback if
        // an unrelated Activity read stalls. The standalone reader polls itself.
        if (!controller.signal.aborted) timer = window.setTimeout(read, refresh ? 30000 : 15000);
      }
    };
    void read();
    document.addEventListener("visibilitychange", read);
    return () => {
      window.clearTimeout(timer);
      reading.current?.abort();
      document.removeEventListener("visibilitychange", read);
    };
  }, [refresh, revision, target]);

  useEffect(() => {
    if (!rows?.length) return;
    const expire = () => setRows((current) => current?.filter(live) ?? null);
    const deadline = rows.reduce((at, row) => Math.min(at, row.clearing.expiresAt * 1000), Infinity);
    const timer = window.setTimeout(expire, Math.max(0, Math.ceil(deadline - Date.now())));
    document.addEventListener("visibilitychange", expire);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", expire);
    };
  }, [rows]);

  function discard(key: string) {
    reading.current?.abort();
    setRows((current) => current?.filter((row) => row.clearing.id !== key) ?? null);
    retry();
  }
  return { rows, failed, retry, discard };
}

function Evidence({ row, inList = false }: { row: ClearedRequest; inList?: boolean }) {
  const locale = useLocale();
  const stamp = (seconds: number) => {
    const date = new Date(seconds * 1000);
    return (
      <time dateTime={date.toISOString()} title={date.toLocaleString(locale)}>
        {date.toLocaleString(locale, {
          month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
        })}
      </time>
    );
  };
  return (
    <div className="br-cleared-evidence">
      <div className="br-ignored-meta">
        <span>{t("attention.cleared.request", undefined, locale)} {stamp(row.observedAt)}</span>
        <span>{t("attention.cleared.time", undefined, locale)} {stamp(row.clearing.at)}</span>
      </div>
      <p>{t("attention.cleared." + row.clearing.reason, { n: row.turn }, locale)}</p>
      {inList && row.turnUnavailable && <p className="br-turn-unavailable" data-slot="turn-unavailable">
        {t("attention.cleared.noTurn", undefined, locale)}
      </p>}
    </div>
  );
}

type Props = {
  attention: AttentionProjectionResponse;
  actions: ReturnType<typeof useRequestIgnore>;
  onSession: OverviewProps["onSession"];
  toggle: RefObject<HTMLButtonElement | null>;
};

type Notice = { result: "applied" | "changed" | "failed"; id: string };

export function RecentClearances({ attention, actions, onSession, toggle }: Props) {
  const locale = useLocale();
  const prefix = useId();
  const { rows, failed, retry, discard } = useClearances(attention);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [query, setQuery] = useState("");
  const [expanded, setExpanded] = useState("");
  const zh = locale === "zh-CN";
  const list = useRef<HTMLUListElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const nextFocus = useRef<number | null>(null);
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const visible = terms.length ? rows?.filter((row) => {
    const words = [true, false].map((zh) => {
      const { title, meta, stamp } = describe(row, zh);
      const lang = zh ? "zh-CN" : "en";
      return [title, ...meta, stamp, t("attention.cleared." + row.clearing.reason, { n: row.turn }, lang)].join(" ");
    }).join(" ").toLowerCase();
    return terms.every((term) => words.includes(term));
  }) : rows;
  const restored = notice?.result === "applied" ? attention.items
    .flatMap((item) => [item.intervention, ...(item.otherInterventions ?? [])])
    .find((request) => request?.id === notice.id && request.recovered) : undefined;

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), 10000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  useEffect(() => {
    if (expanded && rows && !rows.some((r) => r.clearing.id === expanded)) setExpanded("");
  }, [rows, expanded]);

  useLayoutEffect(() => {
    if (nextFocus.current === null || actions.busy) return;
    const buttons = list.current?.querySelectorAll<HTMLButtonElement>('[data-action="clearance-details"]');
    const next = buttons?.[Math.min(nextFocus.current, buttons.length - 1)];
    nextFocus.current = null;
    (next ?? search.current ?? toggle.current)?.focus({ preventScroll: true });
    next?.scrollIntoView({ block: "nearest" });
  }, [actions.busy, rows, toggle]);

  async function recover(row: ClearedRequest) {
    const result = await actions.recover(row);
    if (!result) return;
    setNotice({ result, id: row.id });
    if (result !== "failed") {
      nextFocus.current = visible?.indexOf(row) ?? 0;
      setExpanded("");
      discard(row.clearing.id);
    }
  }

  return (
    <section className="br-ignored-panel br-cleared-panel" data-slot="recent-clearances"
      aria-label={t("attention.cleared.title", undefined, locale)}>
      <div className="br-between br-ignored-head">
        <div>
          {!!rows?.length && <span title={t("attention.cleared.hint", undefined, locale)}>
            {t("attention.cleared.count", { n: rows.length }, locale)}
          </span>}
        </div>
        {rows && (rows.length >= 5 || query) && (
          <div className="br-search">
            <label>
              <Search size={14} aria-hidden="true" />
              <input ref={search} type="search" value={query}
                aria-label={t("attention.cleared.search", undefined, locale)}
                placeholder={t("attention.ignored.placeholder", undefined, locale)}
                onChange={(event) => {
                  setQuery(event.target.value);
                  list.current?.scrollTo(0, 0);
                }} />
            </label>
          </div>
        )}
        <button type="button" className="tp-keycap bh-icon-keycap" disabled={actions.busy} onClick={retry}
          title={t("attention.cleared.refresh", undefined, locale)} aria-label={t("attention.cleared.refresh", undefined, locale)}>
          <RefreshCw size={13} aria-hidden="true" />
        </button>
      </div>
      {notice && <div className="br-ignore-feedback" role={notice.result === "failed" ? "alert" : "status"}>
        {t(restored?.turnUnavailable ? "attention.cleared.restoredMissing" : "attention.cleared." + notice.result, undefined, locale)}
        {restored && !restored.turnUnavailable && <button type="button" onClick={() =>
          onSession(restored.sessionId, false, undefined, restored.turn, undefined, restored.id)}>
          {t("attention.ignored.view", { n: restored.turn }, locale)} <ArrowUpRight size={13} aria-hidden="true" />
        </button>}
      </div>}
      {failed ? <p role="alert">{t("attention.cleared.unavailable", undefined, locale)}</p>
        : !rows || !visible ? <p role="status">{t("common.status.loading", undefined, locale)}</p>
        : !rows.length ? <p role="status">{t("attention.cleared.empty", undefined, locale)}</p>
        : !visible.length ? (
          <div className="br-between br-ignored-empty" role="status">
            <span>{t("attention.ignored.noMatches", undefined, locale)}</span>
            <button type="button" onClick={() => { setQuery(""); search.current?.focus(); }}>
              {t("attention.ignored.clear", undefined, locale)}
            </button>
          </div>
        ) : (
          <ul ref={list}>
            {visible.map((row) => {
              const id = prefix + row.clearing.id;
              const active = expanded === row.clearing.id;
              const { title, meta } = describe(row, zh, !row.turnUnavailable);
              const date = new Date(row.clearing.at * 1000);
              const clock = (date.toDateString() === new Date().toDateString() ? "" : formatMonthDay(date, zh) + " ") + formatClock23(date);
              const label = row.turnUnavailable ? (zh ? "原轮次无法核实" : "Original turn unavailable") : "";
              return (
                <li key={row.clearing.id}>
                  <div className="br-queue-line">
                    <button type="button" className="br-clearance-summary" id={id} data-action="clearance-details"
                      aria-controls={id + "-details"} aria-expanded={active}
                      onClick={() => setExpanded(active ? "" : row.clearing.id)}>
                      <ChevronRight className="br-row-caret" size={15} aria-hidden="true" />
                      <span className="br-triage-copy">
                        <strong title={title}>{title}</strong>
                        <span>
                          <time dateTime={date.toISOString()} title={date.toLocaleString(locale)}
                            aria-label={t("attention.cleared.time", undefined, locale) + " " + clock}>
                            {clock}
                          </time>
                          {" · "}{meta.join(" · ")}
                          {label && <span data-slot="turn-unavailable"> · {label}</span>}
                        </span>
                      </span>
                    </button>
                    {!row.turnUnavailable && (
                      <button type="button" aria-describedby={id} data-action="view-cleared-turn"
                        aria-label={t("attention.ignored.view", { n: row.turn }, locale)}
                        onClick={() => onSession(row.sessionId, false, undefined, row.turn, undefined, row.id, row.clearing.id)}>
                        <span className="br-tab-full">{t("attention.ignored.view", { n: row.turn }, locale)}</span>
                        <span className="br-tab-short">{t("attention.health.turn", { n: row.turn }, locale)}</span>
                        <ArrowUpRight size={13} aria-hidden="true" />
                      </button>
                    )}
                  </div>
                  <div id={id + "-details"} hidden={!active}>
                    {active && <div className="br-clearance-body">
                      <div id={id + "-reason"}><Evidence row={row} inList /></div>
                      <button type="button" aria-describedby={id + " " + id + "-reason"} data-action="recover-request"
                        disabled={actions.busy} onClick={() => void recover(row)}>
                        <RotateCcw size={13} aria-hidden="true" />{t("attention.cleared.restore", undefined, locale)}
                      </button>
                    </div>}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
    </section>
  );
}

export function ClearedTurnNotice({ row, onRecovered, onTurnLost, recheck }: {
  row: ClearedRequest;
  onRecovered: OverviewProps["onSession"];
  onTurnLost: (receipt: ClearedRequest) => void;
  recheck?: () => void;
}) {
  const locale = useLocale();
  const { rows, failed, retry } = useClearances(undefined, row);
  const [status, setStatus] = useState<Notice["result"]>();
  const actions = useRequestIgnore(() => {});
  const match = rows?.find((r) => r.id === row.id && r.sessionId === row.sessionId &&
    r.turn === row.turn && r.clearing.id === row.clearing.id);
  const available = live(row) && status !== "changed" && (!rows || !!match);
  const missing = row.turnUnavailable;
  const applied = status === "applied";
  useLayoutEffect(() => {
    if (!missing && match?.turnUnavailable) onTurnLost(match);
  }, [match, missing, onTurnLost]);
  async function recover() {
    const result = await actions.recover(row);
    if (result === "applied" && !missing) {
      onRecovered(row.sessionId, false, undefined, row.turn, undefined, row.id);
    }
    setStatus(result);
  }
  return (
    <div className="chat-request" data-status={missing ? "missing-turn" : "cleared"}>
      <strong>{t("attention.cleared.title", undefined, locale)} · {missing
        ? describe(row, locale === "zh-CN").title : row.tool || row.agent}</strong>
      {available && !failed && !applied && <Evidence row={row} />}
      <span role="status">{t(applied && missing ? "attention.cleared.restoredMissing"
        : failed ? "attention.cleared.unavailable" : !available ? "attention.cleared.changed"
        : status ? "attention.cleared." + status : missing ? "attention.cleared.missing"
        : "attention.cleared.confirm", { n: row.turn }, locale)}</span>
      <div className="br-cleared-actions">
        {failed && !applied ? <button type="button" className="mt-btn" onClick={retry}>
          {t("attention.cleared.refresh", undefined, locale)}
        </button> : available && !applied && (
          <button type="button" className="mt-btn" data-action="recover-request"
            onClick={() => void recover()} disabled={actions.busy}>
            <RotateCcw size={13} aria-hidden="true" />{t("attention.cleared.restore", undefined, locale)}
          </button>
        )}
        {recheck && available && !applied && !failed && <button type="button" className="mt-btn"
          disabled={actions.busy} onClick={recheck}>
          {locale === "zh-CN" ? "重新核对" : "Check again"}
        </button>}
        <a className="mt-btn" href={"/?view=activity&panel=cleared&lang=" + locale}>
          {t("attention.cleared.back", undefined, locale)}
        </a>
      </div>
    </div>
  );
}
