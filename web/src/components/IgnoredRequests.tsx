import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { ArrowLeft, ArrowUpRight, History, RotateCcw, Search, Trash2 } from "lucide-react";
import { fetchIgnoredRequests } from "../api/attentionClient";
import { t, useLocale } from "../i18n/locale";
import type { AttentionProjectionResponse, Intervention } from "../types/attention";
import { describe, ReminderSummary } from "./RequestSummary";
import { RecentClearances } from "./RecentClearances";
import type { useRequestIgnore } from "./RequestIgnore";
import type { OverviewProps } from "./ToolTrace";
import { useDialogSurface } from "./ui/useDialogSurface";
import { ObserverHealth } from "./ObserverHealth";
import { useRovingTabs } from "./ui/useRovingTabs";

type Props = {
  attention: AttentionProjectionResponse;
  stale: boolean;
  actions: ReturnType<typeof useRequestIgnore>;
  onRetry: () => void;
  onSession: OverviewProps["onSession"];
};

type Notice = { result: "applied" | "changed" | "failed" | "removed" | "removeChanged"; id: string };

function RemoveConfirmation({ row, busy, failed, onCancel, onConfirm }: {
  row: Intervention;
  busy: boolean;
  failed: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const locale = useLocale();
  const id = useId();
  const cancel = useRef<HTMLButtonElement>(null);
  const { surfaceRef, backdropProps } = useDialogSurface({
    open: true, onClose: onCancel, canClose: !busy, initialFocusRef: cancel,
  });
  return createPortal(
    <div className="bh-modal-backdrop" {...backdropProps}>
      <div
        className="br-remove-dialog" role="alertdialog" aria-modal="true" ref={surfaceRef} tabIndex={-1}
        aria-labelledby={id} aria-describedby={id + "-summary " + id + "-detail"}
      >
        <h2 id={id} className="tp-sheet-title">{t("attention.ignored.removeTitle", undefined, locale)}</h2>
        <ReminderSummary row={row} id={id + "-summary"} />
        <p id={id + "-detail"}>{t("attention.ignored.removeDetail", undefined, locale)}</p>
        {failed && <p role="alert">{t("attention.ignored.removeFailed", undefined, locale)}</p>}
        <div className="tp-sheet-actions">
          <button type="button" className="tp-keycap" ref={cancel} onClick={onCancel} disabled={busy}>
            {t("common.action.cancel", undefined, locale)}
          </button>
          <button type="button" className="manage-danger-confirm-btn" data-action="confirm-remove"
            disabled={busy} onClick={onConfirm}>
            {t(busy ? "attention.ignored.removing" : "attention.ignored.confirm", undefined, locale)}
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}

const sections = ["current", "cleared", "ignored", "health"] as const;
type Section = typeof sections[number];

export function AttentionPanels({ attention, stale, actions, onRetry, onSession, waiting, children }: Props & {
  waiting: number;
  children: (history: ReactNode) => ReactNode;
}) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [section, setSection] = useState<Section>(() =>
    new URLSearchParams(window.location.search).get("panel") === "cleared" ? "cleared" : "current");
  const recentToggle = useRef<HTMLButtonElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const history = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const focusOnChange = useRef(false);
  const lastSection = useRef<Exclude<Section, "current">>("cleared");
  const open = section === "ignored";
  useLayoutEffect(() => {
    if (!focusOnChange.current) return;
    focusOnChange.current = false;
    const next = section === "current" ? history.current
      : panel.current?.querySelector<HTMLButtonElement>('[aria-selected="true"]');
    next?.focus({ preventScroll: true });
  }, [section]);
  const panelId = useId();
  function select(next: Section) {
    if (next === section || actions.busy || confirmId) return;
    if (next !== "current") lastSection.current = next;
    focusOnChange.current = next === "current" || section === "current";
    setSection(next);
    setNotice(null);
    setQuery("");
    setOldest(false);
    const url = new URL(window.location.href);
    if (next === "cleared") url.searchParams.set("panel", "cleared");
    else if (url.searchParams.get("panel") === "cleared") url.searchParams.delete("panel");
    window.history.replaceState(window.history.state, "", url);
  }
  const tabs = useRovingTabs({ tabs: sections, activeTab: section, onSelect: select });
  const list = useRef<HTMLUListElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const nextFocus = useRef<number | null>(null);
  const reading = useRef<AbortController | null>(null);
  const [rows, setRows] = useState<Intervention[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [confirmId, setConfirmId] = useState("");
  const [removeFailed, setRemoveFailed] = useState(false);
  const [query, setQuery] = useState("");
  const [oldest, setOldest] = useState(false);
  const unavailable = stale || attention.counts.ignored === null;
  const confirming = open && !unavailable && !failed ? rows?.find((row) => row.id === confirmId) : null;
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const matches = terms.length ? rows?.filter((row) => {
    const { title, meta, stamp } = describe(row, zh);
    // A search for "权限请求" should keep matching when the user switches to English.
    const alternate = describe(row, !zh);
    const text = [title, ...meta, stamp, alternate.title, ...alternate.meta, alternate.stamp].join(" ").toLowerCase();
    return terms.every((term) => text.includes(term));
  }) : rows;
  const visible = oldest ? [...(matches ?? [])].reverse() : (matches ?? []);

  // Recheck on each successful Attention refresh. Discard rows when collapsed.
  useEffect(() => {
    if (!open || unavailable) {
      setRows(null);
      setFailed(false);
      return;
    }
    const controller = new AbortController();
    reading.current = controller;
    fetchIgnoredRequests(controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        if (!data.ok || !Array.isArray(data.requests)) throw new Error("unavailable");
        setRows(data.requests);
        // Re-ignoring a restored request supersedes its confirmation.
        setNotice((last) => last?.result === "applied" && data.requests.some((r) => r.id === last.id)
          ? null : last);
        setFailed(false);
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setFailed(true);
        setRows(null);
      });
    return () => controller.abort();
  }, [open, attention, unavailable]);

  useEffect(() => {
    if (!notice || notice.result === "applied") return;
    const timer = window.setTimeout(() => setNotice(null), 10000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  // A refresh can resolve a reminder while its confirmation is open.
  // Always match the original ID, never the row now occupying its position.
  useEffect(() => {
    if (!confirmId || confirming || actions.busy) return;
    setConfirmId("");
    if (open && !failed && !unavailable) setNotice({ id: confirmId, result: "removeChanged" });
    toggle.current?.focus({ preventScroll: true });
  }, [actions.busy, confirmId, confirming, failed, open, unavailable]);

  useLayoutEffect(() => {
    if (nextFocus.current === null || actions.busy || confirmId) return;
    const controls = list.current?.querySelectorAll<HTMLButtonElement>('[data-action="restore-request"]');
    const adjacent = controls?.[Math.min(nextFocus.current, controls.length - 1)];
    nextFocus.current = null;
    (adjacent ?? search.current ?? toggle.current)?.focus({ preventScroll: true });
    adjacent?.scrollIntoView({ block: "nearest" });
  }, [actions.busy, confirmId, rows]);

  async function change(row: Intervention, action: "restore" | "remove") {
    setRemoveFailed(false);
    const result = await actions.changeIgnored(row, action);
    if (!result) return;
    if (action === "remove" && result === "failed") {
      setRemoveFailed(true);
      return;
    }
    setConfirmId("");
    setNotice({ id: row.id, result: action === "restore" ? result : result === "applied" ? "removed" : "removeChanged" });
    if (result !== "failed") {
      // A GET that started before this action must not bring the row back.
      reading.current?.abort();
      nextFocus.current = visible.findIndex((r) => r.id === row.id);
      setRows((current) => current?.filter((r) => r.id !== row.id) ?? null);
    }
  }

  const count = unavailable || failed ? null : (rows?.length ?? attention.counts.ignored);
  const restored = notice?.result === "applied" ? attention.items
    .flatMap((item) => [item.intervention, ...(item.otherInterventions ?? [])])
    .find((row) => row?.id === notice.id) : null;

  const labels = {
    current: t("attention.queue.title", undefined, locale),
    cleared: t("attention.cleared.title", undefined, locale),
    ignored: t("attention.ignored.title", undefined, locale),
    health: t("attention.health.toggle", undefined, locale),
  };
  const compact = zh ? { ...labels, current: "提醒" }
    : { current: "Queue", cleared: "Cleared", ignored: "Ignored", health: "Health" };

  if (section === "current") {
    const historyButton = (
      <button type="button" className="br-history-trigger" ref={history} disabled={actions.busy}
        title={[labels.cleared, labels.ignored, labels.health].join(" · ")}
        onClick={() => select(lastSection.current)}>
        <History size={14} aria-hidden="true" />
        {zh ? "历史与诊断" : "History & health"}
      </button>
    );
    return (
      <section className="br-attention" aria-label={labels.current} data-slot="ignored-requests">
        {children(historyButton)}
      </section>
    );
  }

  return (
    <section className="br-attention" aria-label={labels.current} data-slot="ignored-requests"
      onKeyDown={(event) => {
        if (event.key === "Escape" && !event.defaultPrevented && !confirmId
          && !(event.target instanceof HTMLInputElement || event.target instanceof HTMLSelectElement)) {
          event.preventDefault();
          select("current");
        }
      }}>
      <div className="br-queue-heading" ref={panel} role="tablist" aria-label={labels.current}>
        {sections.map((name) => {
          const tab = tabs.getTabProps(name);
          const badge = name === "ignored" ? count : name === "current" && !stale ? waiting : null;
          const waitingLabel = name === "current" && badge
            ? zh ? `${badge} 个会话需要你介入` : `${badge} ${badge === 1 ? "session needs" : "sessions need"} your input`
            : undefined;
          return (
            <button type="button" key={name} {...tab}
              className={`br-${name}-toggle`} onClick={() => select(name)}
              ref={(node) => {
                tab.ref(node);
                if (name === "ignored") toggle.current = node;
                if (name === "cleared") recentToggle.current = node;
              }}
              title={waitingLabel} aria-label={labels[name] + (badge ? " " + (waitingLabel || badge) : "")}>
              {name === "current" && <ArrowLeft size={14} aria-hidden="true" />}
              <span className="br-tab-full">{labels[name]}</span>
              <span className="br-tab-short">{compact[name]}</span>
              {!!badge && <span className="br-tab-count">{badge}</span>}
            </button>
          );
        })}
      </div>
      <div {...tabs.getPanelProps(section)} className="br-attention-panel">
        {section === "health" && <ObserverHealth attention={attention} onSession={stale ? undefined : onSession} />}
        {section === "cleared" && <RecentClearances attention={attention} actions={actions} onSession={onSession}
          toggle={recentToggle} />}
        {open && <div className="br-ignored-panel">
          {notice && (notice.result !== "applied" || restored) && !unavailable && !failed && (
            <div className="br-ignore-feedback" role="status">
              {t(restored?.turnUnavailable ? "attention.cleared.restoredMissing" : `attention.ignored.${notice.result}`, undefined, locale)}
              {restored && !restored.turnUnavailable && (
                <button type="button" onClick={() =>
                  onSession(restored.sessionId, false, undefined, restored.turn, undefined, restored.id)}>
                  {t("attention.ignored.view", { n: restored.turn }, locale)}
                  <ArrowUpRight size={13} aria-hidden="true" />
                </button>
              )}
            </div>
          )}
          {unavailable || failed ? (
            <div className="br-between" role="alert">
              <p>{t("attention.ignored.unavailable", undefined, locale)}</p>
              <button type="button" onClick={onRetry}>{zh ? "重试" : "Retry"}</button>
            </div>
          ) : rows === null ? (
            <p role="status">{zh ? "正在核对…" : "Checking…"}</p>
          ) : rows.length === 0 ? (
            <p>{t("attention.ignored.empty", undefined, locale)}</p>
          ) : (
            <>
              <div className="br-between br-ignored-head">
                <p>{t("attention.ignored.hint", undefined, locale)}</p>
                {(rows.length >= 5 || query || oldest) && (
                  <div className="br-search">
                    <label>
                      <Search size={14} aria-hidden="true" />
                      <input type="search" ref={search} value={query}
                        aria-label={t("attention.ignored.search", undefined, locale)}
                        placeholder={t("attention.ignored.placeholder", undefined, locale)}
                        onChange={(event) => {
                          setQuery(event.target.value);
                          list.current?.scrollTo(0, 0);
                        }}
                      />
                    </label>
                    <select
                      aria-label={t("attention.ignored.order", undefined, locale)}
                      value={oldest ? "oldest" : "newest"}
                      onChange={(event) => {
                        setOldest(event.target.value === "oldest");
                        list.current?.scrollTo(0, 0);
                      }}
                    >
                      <option value="newest">{t("attention.ignored.newest", undefined, locale)}</option>
                      <option value="oldest">{t("attention.ignored.oldest", undefined, locale)}</option>
                    </select>
                  </div>
                )}
              </div>
              {visible.length === 0 ? (
                <div className="br-between br-ignored-empty" role="status">
                  <span>{t("attention.ignored.noMatches", undefined, locale)}</span>
                  <button type="button" onClick={() => { setQuery(""); search.current?.focus(); }}>
                    {t("attention.ignored.clear", undefined, locale)}
                  </button>
                </div>
              ) : (
                <ul ref={list}>
                  {visible.map((row) => (
                    <li key={row.id}>
                      <ReminderSummary row={row} id={panelId + row.id} />
                      <div className="br-ignored-actions">
                        <button
                          type="button"
                          aria-describedby={panelId + row.id}
                          disabled={actions.busy}
                          data-action="restore-request"
                          onClick={() => void change(row, "restore")}
                        >
                          <RotateCcw size={13} aria-hidden="true" />
                          {t("attention.ignored.restore", undefined, locale)}
                        </button>
                        <button
                          type="button"
                          aria-describedby={panelId + row.id}
                          aria-haspopup="dialog"
                          disabled={actions.busy}
                          data-action="remove-request"
                          onClick={() => {
                            setNotice((last) => last?.result === "applied" ? last : null);
                            setRemoveFailed(false);
                            setConfirmId(row.id);
                          }}
                        >
                          <Trash2 size={13} aria-hidden="true" />
                          {t("attention.ignored.remove", undefined, locale)}
                        </button>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </div>}
      </div>
      {confirming && (
        <RemoveConfirmation row={confirming} busy={actions.busy} failed={removeFailed}
          onCancel={() => setConfirmId("")} onConfirm={() => void change(confirming, "remove")} />
      )}
    </section>
  );
}
