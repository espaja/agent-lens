import "../i18n/registerSessions";
import { registerDictionary, t, useLocale, type Locale } from "../i18n/locale";
import { ReplayLinks, useSessionLinks } from "./SessionLinks";
import { lazy, memo, Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { ChevronLeft, ChevronRight, Link2, RefreshCw, Search, X } from "lucide-react";
import { consumeBootOrNav, consumeBootOrNavSync, getNavToken, hasUrlMockStateParam } from "../api/bootFetch";
import { ApiError, createJsonHttpClient } from "../api/client";
import { appendMatterTrace, bufferUnassignedTrace, fetchMatters, seedMatter } from "../api/mattersClient";
import { loadRouteChunk, notifyRouteSettled, useRouteChunkState } from "../routeRegistry";
import type { MatterProfileItem } from "../types/matters";
import { localized, matterError } from "../utils/matterCopy";
import { formatMonthDayTime23, formatMonthDayYear } from "../utils/timeLabels";
import type { SessionsWorkspaceProps } from "./SessionsWorkspace";

registerDictionary(
  "sessions-cross-route",
  {
    "matters.filter.unassigned": "Inbox",
    "matters.action.save": "Save",
    "matters.drawer.turnsCount": "{n} turns",
    "matters.drawer.nextActionStepPrefix": "Next step",
    "matters.notice.saved": "Saved",
    "matters.drawer.noTurn": "Original turn unavailable",
  },
  {
    "matters.filter.unassigned": "待归属",
    "matters.action.save": "保存",
    "matters.drawer.turnsCount": "{n} 轮",
    "matters.drawer.nextActionStepPrefix": "下一步",
    "matters.notice.saved": "已更新",
    "matters.drawer.noTurn": "原轮次不可用",
  },
);

type Chat = {
  system?: number;
  id: string;
  title: string;
  app: string;
  updated: number;
  turns: number;
  partial?: number;
  summaries?: number;
  hit?: number | null;
};
type Results = { ready: boolean; items: Chat[]; total: number; apps: string[] };
type Message = {
  role:
    "user" | "assistant" | "intent" | "outcome" | "actions" | "learned" | "skill" | "command" | "attachment";
  body: string;
  turn: number;
  stamp: string;
};
type Link = Pick<MatterProfileItem, "code" | "displayTitle" | "copy"> & { turn: number | null };
type Thread = {
  item: Chat;
  messages: Message[];
  first: number;
  links: Link[];
  anchor?: number;
  malformed?: number;
  context?: { item: string; title: Record<Locale, string>; change: Record<Locale, string> }[];
};

const ConversationText = lazy(() => import("./ConversationText"));
const preloadConversationText = () => {
  void import("./ConversationText").catch(() => undefined);
};
const service = createJsonHttpClient({
  strictJson: true,
  buildError: (status) => new ApiError("archive", { status }),
});
const endpoint = "/api/conversations";
const INITIAL_ARCHIVE_URL = "/api/conversations?q=&app=&system=0&offset=0";
function formatRowDate(ms: number, locale: Locale): string {
  return formatMonthDayYear(new Date(ms), locale === "zh-CN");
}

function formatTurnTime(ms: number, locale: Locale): string {
  return formatMonthDayTime23(new Date(ms), locale === "zh-CN");
}

function countOf(chat: Chat) {
  if (chat.turns === 1) return t(chat.summaries ? "sessions.archive.oneSummary" : "sessions.archive.oneTurn");
  return t(chat.summaries ? "sessions.archive.summaryCount" : "matters.drawer.turnsCount", { n: chat.turns });
}

function titleOf(chat: Chat, locale: Locale) {
  const text = chat.title
    .replace(
      /<[^>]+>|(?:\S*:\/\/|~?\/|\b(?:feat|fix|feature|chore)\/)\S+|\b[0-9a-f]{7,64}\b|\x60[^\x60]*\x60/gi,
      " ",
    )
    .replace(/\s+/g, " ")
    .trim();
  return text && !text.startsWith("This session is being continued")
    ? text
    : t("sessions.archive.untitled", undefined, locale);
}

function MessageText({ message, search }: { message: Message; search: string }) {
  const [original, setOriginal] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const text = message.body;
  const index = search ? text.toLowerCase().indexOf(search.toLowerCase()) : -1;
  const start = expanded ? 0 : Math.max(0, index - 240);
  const end = expanded ? text.length : start + Math.max(1200, search.length + 240);
  if (message.role === "attachment")
    return <span className="mt-original">{t("sessions.archive.attachment")}</span>;
  if (message.role === "skill" || message.role === "command") {
    return (
      <details className="mt-original" open={index >= 0 || undefined}>
        <summary>
          {t(message.role === "skill" ? "sessions.archive.skill" : "sessions.archive.command")}
        </summary>
        <p>{text}</p>
      </details>
    );
  }
  if (message.role === "actions" || message.role === "learned") {
    return (
      <details className="mt-original" open={index >= 0 || undefined}>
        <summary>
          {t(message.role === "actions" ? "sessions.archive.actions" : "sessions.archive.learned")}
        </summary>
        <MessageText message={{ ...message, role: "assistant" }} search={search} />
      </details>
    );
  }
  return (
    <div className={`chat-message is-${message.role}`}>
      {original ? (
        <div>{text}</div>
      ) : index < 0 ? (
        <Suspense fallback={<div>{text.slice(start, end)}</div>}>
          <ConversationText text={text.slice(start, end) + (end < text.length ? "…" : "")} />
        </Suspense>
      ) : (
        <div>
          {start > 0 && "…"}
          {text.slice(start, index)}
          <mark>{text.slice(index, index + search.length)}</mark>
          {text.slice(index + search.length, end)}
          {end < text.length && "…"}
        </div>
      )}
      {(text.includes("`") || text.includes("<") || text.includes("](")) && (
        <button className="mt-step-jump" aria-pressed={original} onClick={() => setOriginal(!original)}>
          {t(original ? "sessions.archive.formatted" : "sessions.archive.original")}
        </button>
      )}
      {!original && text.length > 1200 && (
        <button className="mt-step-jump" onClick={() => setExpanded(!expanded)}>
          {t(expanded ? "sessions.archive.less" : "sessions.archive.expand")}
        </button>
      )}
    </div>
  );
}

function LinkTurn({
  id,
  turn,
  stamp,
  onSave,
  onClose,
}: {
  id: string;
  turn: number;
  stamp: string;
  onSave: () => void;
  onClose: () => void;
}) {
  const locale = useLocale();
  const [choices, setChoices] = useState<MatterProfileItem[]>([]);
  const [code, setCode] = useState("");
  const [text, setText] = useState("");
  const [action, setAction] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    fetchMatters(null, controller.signal, false)
      .then((r) => setChoices(r.matters))
      .catch(() => {
        if (!controller.signal.aborted) setError(t("sessions.archive.failed"));
      });
    return () => controller.abort();
  }, []);
  async function save(e: FormEvent) {
    e.preventDefault();
    if (!code || !text.trim() || busy) return;
    setBusy(true);
    const rawRef = `session://${id}#turn=${turn}`;
    const occurredAt = Math.floor(Date.parse(stamp) / 1000) || undefined;
    try {
      if (code === "new") {
        await seedMatter({
          seedText: text.trim(),
          resumePoint: rawRef,
          localOnly: true,
          nextAction: action.trim(),
        });
      } else {
        const payload = {
          summary: text.trim(),
          rawRef,
          kind: "context" as const,
          occurredAt,
          localOnly: true,
        };
        if (code === "inbox") await bufferUnassignedTrace(payload);
        else await appendMatterTrace(code, payload);
      }
      onSave();
    } catch (err) {
      setError(matterError(err, locale));
    } finally {
      setBusy(false);
    }
  }
  return (
    <form className="chat-link-form" onSubmit={save}>
      <select
        className="mt-field-input"
        aria-label={t("sessions.archive.pick")}
        value={code}
        onChange={(e) => setCode(e.target.value)}
        required
      >
        <option value="">{t("sessions.archive.pick")}</option>
        <option value="new">{t("sessions.archive.new")}</option>
        <option value="inbox">{t("matters.filter.unassigned")}</option>
        {choices.map((m) => (
          <option key={m.code} value={m.code}>
            {localized(m, locale).displayTitle}
          </option>
        ))}
      </select>
      <input
        className="mt-field-input"
        value={text}
        required
        onChange={(e) => setText(e.target.value)}
        placeholder={t(code === "new" ? "sessions.archive.subject" : "sessions.archive.note")}
      />
      {code === "new" && (
        <input
          className="mt-field-input"
          value={action}
          required
          onChange={(e) => setAction(e.target.value)}
          placeholder={t("matters.drawer.nextActionStepPrefix")}
        />
      )}
      {error && <p role="alert">{error}</p>}
      <div>
        <button className="mt-btn mt-btn-primary" disabled={!text.trim() || !code || busy}>
          {t("matters.action.save")}
        </button>
        <button className="mt-btn mt-btn-quiet" type="button" onClick={onClose}>
          {t("common.action.cancel")}
        </button>
      </div>
    </form>
  );
}

export const ConversationArchive = memo(function ConversationArchive(
  props: SessionsWorkspaceProps & {
    diagnose?: boolean;
    reading?: { ref: string; revision: string };
    onBackToReading: () => void;
    onChooseTurn: (id: string, turn: number) => void;
  },
) {
  const locale = useLocale();
  const mountNavTokenRef = useRef<number>(getNavToken());
  const [diagnostics, setDiagnostics] = useState(Boolean(props.diagnose));
  useEffect(() => setDiagnostics(Boolean(props.diagnose)), [props.diagnose, props.sessionFilter]);
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [app, setApp] = useState("");
  const [system, setSystem] = useState(false);
  const [offset, setOffset] = useState(0);
  const [bootResults] = useState<Results | null>(() =>
    !props.mockState && !hasUrlMockStateParam() && !props.diagnose && !props.reading
      ? consumeBootOrNavSync<Results>(INITIAL_ARCHIVE_URL, mountNavTokenRef.current)
      : null,
  );
  const [results, setResults] = useState<Results | null>(bootResults);
  const skipInitialListRef = useRef(Boolean(bootResults));
  const [selected, setSelected] = useState(props.sessionFilter ?? "");
  const [turn, setTurn] = useState(props.turnFilter ?? 1);
  const [thread, setThread] = useState<Thread | null>(null);
  const [linkTurn, setLinkTurn] = useState<number | null>(null);
  const [reloadThread, setReloadThread] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState("");
  const [unsupported, setUnsupported] = useState(false);
  const [missing, setMissing] = useState(false);
  const reader = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const legacy = Boolean(unsupported || props.mockState);
  const needsWorkspace = legacy || diagnostics;
  const {
    Component: LazySessionsWorkspace,
    error: workspaceChunkError,
    retry: retryWorkspaceChunk,
  } = useRouteChunkState(needsWorkspace ? "sessions-workspace" : null);
  const { bySession, replayLinks } = useSessionLinks(props.mockState, refresh, reloadThread);
  // Searching can show a match in the list without opening a conversation.
  // Read one matching page only, initially the first hit, then the focused row.
  const [focusedHit, setFocusedHit] = useState("");
  const hit =
    !selected && !loading && search && !props.reading && !diagnostics
      ? (results?.items.find((r) => r.id === focusedHit && r.hit) ?? results?.items.find((r) => r.hit))
      : undefined;
  const current = selected || hit?.id || "";
  const zh = locale === "zh-CN";
  const citation = props.reading;
  const focusTitle = useRef<HTMLHeadingElement>(null);
  const lastSelection = useRef("");
  useEffect(() => {
    if (thread && selected) focusTitle.current?.focus({ preventScroll: true });
    if (!selected && lastSelection.current) {
      const row = list.current?.querySelector<HTMLButtonElement>(
        '[data-chat="' + CSS.escape(lastSelection.current) + '"]',
      );
      row?.focus({ preventScroll: true });
      lastSelection.current = "";
    }
    if (selected) lastSelection.current = selected;
  }, [selected, thread]);
  useEffect(() => {
    setSelected(props.sessionFilter ?? "");
    setTurn(props.turnFilter ?? 1);
  }, [props.sessionFilter, props.turnFilter]);
  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(query.trim()), 220);
    return () => window.clearTimeout(timer);
  }, [query]);
  useLayoutEffect(() => {
    if (legacy || citation) return;
    if (skipInitialListRef.current && !search && !app && !system && offset === 0 && refresh === 0) {
      skipInitialListRef.current = false;
      notifyRouteSettled();
      return;
    }
    const controller = new AbortController();
    const params = new URLSearchParams({
      q: search,
      app,
      system: system ? "1" : "0",
      offset: String(offset),
    });
    const url = endpoint + "?" + params;
    setLoading(true);
    const loadList = async () => {
      if (url === INITIAL_ARCHIVE_URL && refresh === 0 && !hasUrlMockStateParam()) {
        const booted = await consumeBootOrNav<Results>(
          url,
          controller.signal,
          mountNavTokenRef.current,
        );
        if (booted) return booted;
      }
      return service.get<Results>(url, controller.signal, { cache: false });
    };
    loadList()
      .then((r) => {
        if (controller.signal.aborted) return;
        setResults((old) => (offset && old ? { ...r, items: [...old.items, ...r.items] } : r));
        if (!offset && list.current) list.current.scrollTop = 0;
        notifyRouteSettled();
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 404) setUnsupported(true);
        else setNotice(t("sessions.archive.failed"));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [search, app, offset, system, refresh, legacy, Boolean(citation)]);

  const start = hit?.hit || turn;
  useEffect(() => {
    setThread((previous) =>
      previous && previous.item.id === current && previous.first === start ? previous : null,
    );
    setMissing(false);
    setLinkTurn(null);
    if (!current || legacy) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ id: current, turn: String(start) });
    if (citation) {
      params.set("ref", citation.ref);
      params.set("revision", citation.revision);
    }
    const readEndpoint = citation ? "/api/recent-work/session" : endpoint;
    service
      .get<Thread>(readEndpoint + "?" + params, controller.signal, { cache: false })
      .then((r) => {
        if (controller.signal.aborted) return;
        if (!r.item) setMissing(true);
        else {
          if (props.sessionFilter === current && Boolean(r.item.system) !== system) {
            setSystem(Boolean(r.item.system));
            setOffset(0);
            setApp("");
          }
          setThread(r);
          if (reader.current && reader.current.dataset.page !== current + ":" + start) {
            reader.current.dataset.page = current + ":" + start;
            reader.current.scrollTop = 0;
          }
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setMissing(true);
      });
    return () => controller.abort();
  }, [current, start, refresh, reloadThread, legacy, citation?.ref, citation?.revision]);
  const related = useMemo(() => {
    const byCode = new Map<string, Link>();
    for (const link of thread?.links ?? []) {
      const previous = byCode.get(link.code);
      if (
        !previous ||
        link.turn === start ||
        (previous.turn !== start && (link.turn ?? 0) > (previous.turn ?? 0))
      ) {
        byCode.set(link.code, link);
      }
    }
    return [...byCode.values()];
  }, [thread, start]);
  // A reviewed title describes the cited turn. Other turns in the same
  // conversation may cover different subjects and keep their native title.
  const focusedTitle =
    selected && related.length === 1 && related[0].turn === start && thread?.first === start
      ? related[0].copy?.displayTitle?.[locale]
      : undefined;
  const turns = useMemo(() => {
    const grouped = new Map<number, Message[]>();
    for (const message of thread?.messages ?? []) {
      if (!grouped.has(message.turn)) grouped.set(message.turn, []);
      grouped.get(message.turn)?.push(message);
    }
    return Array.from(grouped);
  }, [thread]);

  const match =
    hit && thread?.item.id === hit.id
      ? thread.messages.find((m) => m.turn === hit.hit && m.body.toLowerCase().includes(search.toLowerCase()))
      : undefined;
  const matchAt = match ? match.body.toLowerCase().indexOf(search.toLowerCase()) : -1;
  async function sync() {
    setSyncing(true);
    try {
      const report = await service.post<{ updated: number; failures: string[] }>(endpoint + "/sync", {});
      setNotice(
        report.failures.length
          ? t("sessions.archive.partial")
          : t("sessions.archive.synced", { n: report.updated }),
      );
      setOffset(0);
      setRefresh((v) => v + 1);
    } catch {
      setNotice(t("sessions.archive.failed"));
    } finally {
      setSyncing(false);
    }
  }
  function resetSelection(resetPage = true) {
    if (resetPage) setOffset(0);
    setSelected("");
    setTurn(1);
    if (props.sessionFilter) props.onClearFilter?.();
  }
  function open(id: string, index: number) {
    setSelected(id);
    setTurn(index);
    props.onChooseTurn(id, index);
    setNotice("");
  }
  if (legacy) {
    if (!LazySessionsWorkspace) {
      return workspaceChunkError ? (
        <div className="state-panel" role="alert">
          <p>
            {locale === "zh-CN"
              ? "会话工作台加载失败，请重试。"
              : "Could not load the sessions workspace. Please retry."}
          </p>
          <button type="button" className="mt-btn" onClick={retryWorkspaceChunk}>
            {t("common.action.retry", undefined, locale)}
          </button>
        </div>
      ) : (
        <div className="state-panel" role="status">
          {t("common.status.loading")}
        </div>
      );
    }
    return <LazySessionsWorkspace {...props} />;
  }
  if (diagnostics) {
    return (
      <div className="chat-diagnostics">
        <button
          className="mt-btn mt-btn-quiet"
          onClick={() => {
            setDiagnostics(false);
            if (props.diagnose && selected) props.onChooseTurn(selected, 1);
          }}
        >
          <ChevronLeft size={16} />
          {t("sessions.archive.back")}
        </button>
        {LazySessionsWorkspace ? (
          <LazySessionsWorkspace {...props} sessionFilter={selected || null} turnFilter={props.turnFilter} />
        ) : workspaceChunkError ? (
          <div className="state-panel" role="alert">
            <p>
              {locale === "zh-CN"
                ? "诊断视图加载失败，请重试。"
                : "Could not load diagnostics. Please retry."}
            </p>
            <button type="button" className="mt-btn" onClick={retryWorkspaceChunk}>
              {t("common.action.retry", undefined, locale)}
            </button>
          </div>
        ) : (
          <div className="state-panel" role="status">
            {t("common.status.loading")}
          </div>
        )}
      </div>
    );
  }
  return (
    <section
      className="mt-shell chat-shell chat-page"
      data-slot="sessions-workspace"
      data-mobile-detail={Boolean(selected)}
    >
      <aside className="mt-rail" data-slot="session-board" aria-label={t("sessions.archive.title")}>
        <div className="mt-rail-head">
          <div className="mt-section-head">
            <h1 className="mt-section-heading">{t("sessions.archive.title")}</h1>
            <div className="chat-tools">
              <button
                className="mt-btn mt-btn-quiet"
                onPointerOver={() => void loadRouteChunk("sessions-workspace").catch(() => undefined)}
                onFocus={() => void loadRouteChunk("sessions-workspace").catch(() => undefined)}
                onClick={() => setDiagnostics(true)}
              >
                {t("sessions.archive.details")}
              </button>
              <button
                className="mt-circle-btn"
                disabled={syncing}
                onClick={() => void sync()}
                title={t("sessions.archive.sync")}
                aria-label={t("sessions.archive.sync")}
              >
                <RefreshCw size={16} />
              </button>
            </div>
          </div>
          <label className="mt-composer">
            <Search size={16} />
            <input
              type="search"
              aria-label={t("sessions.archive.search")}
              className="mt-composer-input"
              placeholder={t("sessions.archive.search")}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setFocusedHit("");
                resetSelection();
              }}
            />
          </label>
          <div className="mt-section-head">
            <div className="mt-pills">
              {[false, true].map((value) => (
                <button
                  key={String(value)}
                  aria-pressed={system === value}
                  className={`mt-pill${value === system ? " is-active" : ""}`}
                  onClick={() => {
                    setSystem(value);
                    setApp("");
                    resetSelection();
                  }}
                >
                  {t(value ? "sessions.archive.system" : "sessions.archive.personal")}
                </button>
              ))}
            </div>
            <select
              aria-label={t("sessions.archive.all")}
              value={app}
              onChange={(e) => {
                setApp(e.target.value);
                resetSelection();
              }}
            >
              <option value="">{t("sessions.archive.all")}</option>
              {results?.apps.map((name) => (
                <option key={name}>{name}</option>
              ))}
            </select>
          </div>
        </div>
        <div className="mt-rail-scroll" ref={list}>
          {results?.ready === false && (
            <button className="mt-btn" onClick={() => void sync()} disabled={syncing}>
              {t("sessions.archive.empty")}
            </button>
          )}
          <div className="mt-group">
            <span className="mt-group-label">
              {syncing
                ? t("sessions.syncing")
                : loading
                  ? t("common.status.loading")
                  : results?.total
                    ? results.total === 1
                      ? t("sessions.archive.oneChat")
                      : t("sessions.archive.count", { n: results.total })
                    : t("sessions.archive.none")}
            </span>
            {results?.items.map((row) => (
              <button
                key={row.id}
                data-chat={row.id}
                className={`mt-dot-row${row.id === selected ? " is-selected" : ""}`}
                aria-current={selected === row.id}
                onPointerOver={preloadConversationText}
                onFocus={() => {
                  preloadConversationText();
                  if (search && row.hit) setFocusedHit(row.id);
                }}
                onClick={() => open(row.id, row.hit || 1)}
              >
                <span className="mt-dot-row-body">
                  <span className="mt-dot-row-title">{titleOf(row, locale)}</span>
                  {hit?.id === row.id && match && (
                    <span className="chat-message chat-hit" dir="auto">
                      {matchAt > 44 && "…"}
                      {match.body.slice(Math.max(0, matchAt - 44), matchAt)}
                      <mark>{match.body.slice(matchAt, matchAt + search.length)}</mark>
                      {match.body.slice(matchAt + search.length, matchAt + search.length + 72)}
                      {match.body.length > matchAt + search.length + 72 && "…"}
                    </span>
                  )}
                  <span className="chat-row-meta">
                    {row.app} · {countOf(row)}
                    {search && !!row.hit && (
                      <span>
                        {t(row.summaries ? "sessions.archive.summaryNumber" : "sessions.wake.turnLabel", {
                          turn: row.hit,
                        })}
                      </span>
                    )}
                    {bySession.has(row.id) ? (
                      <Link2 size={13} aria-label={t("common.nav.matters")}>
                        <title>
                          {bySession
                            .get(row.id)
                            ?.map((m) => m.displayTitle)
                            .join(" · ")}
                        </title>
                      </Link2>
                    ) : replayLinks[row.id]?.length ? (
                      <span>
                        {locale === "zh-CN" ? "回放引用" : "Replay"} · {replayLinks[row.id].length}
                      </span>
                    ) : null}
                    <time>{formatRowDate(row.updated * 1000, locale)}</time>
                  </span>
                </span>
              </button>
            ))}
            {results && results.items.length < results.total && (
              <button disabled={loading} className="mt-btn" onClick={() => setOffset(results.items.length)}>
                {t("sessions.archive.more")}
              </button>
            )}
          </div>
        </div>
      </aside>
      <div className="mt-workspace" data-slot="session-board" hidden={!selected}>
        <div className="mt-detail-topbar">
          <button
            className="mt-btn mt-btn-quiet"
            onClick={() => (citation ? props.onBackToReading() : resetSelection(false))}
          >
            <ChevronLeft size={16} />
            {citation ? (zh ? "返回近期工作" : "Back to recent work") : zh ? "全部会话" : "All sessions"}
          </button>
          <strong>{thread?.item.app}</strong>
          {thread && <span>{countOf(thread.item)}</span>}
          {citation && (
            <button className="mt-btn mt-btn-quiet" onClick={() => resetSelection(false)}>
              {zh ? "全部会话" : "All sessions"}
            </button>
          )}
          {thread && !citation && (
            <button className="mt-btn mt-btn-quiet" onClick={() => setDiagnostics(true)}>
              {t("sessions.archive.details")}
            </button>
          )}
        </div>
        <div className="mt-detail-scroll" ref={reader}>
          {!selected ? null : missing && citation ? (
            <div className="mt-calm-empty" role="alert">
              {zh
                ? "原会话已变化或无法读取，无法确认这条引用。"
                : "The original conversation changed or is unavailable. This citation could not be verified."}
              <button className="mt-btn" onClick={props.onBackToReading}>
                {zh ? "返回近期工作" : "Back to recent work"}
              </button>
            </div>
          ) : missing ? (
            <div className="mt-calm-empty">
              <p>{t("sessions.archive.lost")}</p>
              <button className="mt-btn mt-btn-primary" disabled={syncing} onClick={() => void sync()}>
                <RefreshCw size={14} />
                {t(syncing ? "common.action.syncing" : "sessions.archive.sync")}
              </button>
              {notice && <span role="status">{notice}</span>}
              <button className="mt-btn" onClick={() => setDiagnostics(true)}>
                {t("sessions.archive.details")}
              </button>
            </div>
          ) : !thread ? (
            <p className="mt-calm-empty">
              {t(current || loading ? "common.status.loading" : "sessions.archive.none")}
            </p>
          ) : (
            <div className="mt-detail-canvas">
              <h1 tabIndex={-1} ref={focusTitle} className="mt-hero-title">
                {(citation ? undefined : focusedTitle) || titleOf(thread.item, locale)}
              </h1>
              {thread.context && (
                <div className="chat-origin">
                  <span>{thread.context.map((c) => c.title[locale]).join(" · ")}</span>
                  {thread.anchor !== thread.first && (
                    <button
                      className="mt-btn mt-btn-quiet"
                      onClick={() => open(thread.item.id, thread.anchor!)}
                    >
                      {zh ? "回到引用的第 " + thread.anchor + " 轮" : "Return to cited turn " + thread.anchor}
                    </button>
                  )}
                </div>
              )}
              {!!thread.malformed && (
                <p role="status">
                  {zh ? "部分原始记录无法解析。" : "Some original records could not be parsed."}
                </p>
              )}
              {(related.length > 0 || replayLinks[thread.item.id]?.length > 0) && (
                <div className="chat-tools">
                  <div className="sw-matter-links">
                    {related.map((link) => (
                      <button
                        key={link.code + link.turn}
                        title={link.copy?.displayTitle?.[locale] ?? link.displayTitle}
                        onClick={() => props.onJumpToMatter?.(link.code)}
                      >
                        <Link2 size={12} />
                        {focusedTitle
                          ? t("sessions.archive.viewMatter")
                          : (link.copy?.displayTitle?.[locale] ?? link.displayTitle)}
                        {link.turn && link.turn <= thread.item.turns
                          ? " · " +
                            t(
                              thread.item.summaries
                                ? "sessions.archive.summaryNumber"
                                : "sessions.wake.turnLabel",
                              { turn: link.turn },
                            )
                          : ""}
                      </button>
                    ))}
                    <ReplayLinks citations={replayLinks[thread.item.id] ?? []} />
                  </div>
                  {focusedTitle && thread.item.title && thread.item.title !== focusedTitle && (
                    <details className="mt-original">
                      <summary>{t("sessions.archive.sourceTitle")}</summary>
                      <p>{thread.item.title}</p>
                    </details>
                  )}
                </div>
              )}
              {!!thread.item.partial && thread.item.turns > 0 && <p role="status">{t("sessions.archive.noteOnly")}</p>}
              {!!thread.item.summaries && <p role="status">{t("sessions.archive.summaryOnly")}</p>}
              {thread.item.turns === 0 ? (
                <p role="status">{t("sessions.archive.noTurns")}</p>
              ) : (
                start > thread.item.turns && <p role="status">{t("matters.drawer.noTurn")}</p>
              )}
              {thread.first > 1 && (
                <button
                  className="mt-btn"
                  onClick={() => open(thread.item.id, Math.max(1, thread.first - 20))}
                >
                  <ChevronLeft size={16} />
                  {t("sessions.archive.previous")}
                </button>
              )}
              {turns.map(([index, messages]) => (
                <article
                  key={thread.item.id + ":" + index}
                  className="chat-turn"
                  data-turn-index={index}
                  data-cited={index === thread.anchor || undefined}
                >
                  <div className="mt-section-head">
                    <span>
                      {index === thread.anchor && (
                        <b className="chat-cited">{zh ? "引用原文" : "Cited turn"}</b>
                      )}
                      {t(
                        thread.item.summaries ? "sessions.archive.summaryNumber" : "sessions.wake.turnLabel",
                        { turn: index },
                      )}
                    </span>
                    {Number.isFinite(Date.parse(messages[0].stamp)) && (
                      <time dateTime={messages[0].stamp} className="chat-turn-time">
                        {formatTurnTime(Date.parse(messages[0].stamp), locale)}
                      </time>
                    )}
                    <button
                      className="mt-btn mt-btn-quiet"
                      aria-expanded={index === linkTurn}
                      onClick={() => setLinkTurn(index === linkTurn ? null : index)}
                    >
                      <Link2 size={14} />
                      {t("sessions.archive.attach")}
                    </button>
                  </div>
                  {index === linkTurn && (
                    <LinkTurn
                      id={thread.item.id}
                      turn={index}
                      stamp={messages[0].stamp}
                      onClose={() => setLinkTurn(null)}
                      onSave={() => {
                        setNotice(t("matters.notice.saved"));
                        setLinkTurn(null);
                        setReloadThread((v) => v + 1);
                      }}
                    />
                  )}
                  {thread.item.system && !search ? (
                    <details className="mt-original" open={Boolean(selected && index === start) || undefined}>
                      <summary>{t("sessions.archive.original")}</summary>
                      {messages.map((msg, i) => (
                        <MessageText key={i} message={msg} search={search} />
                      ))}
                    </details>
                  ) : (
                    messages.map((msg, i) => <MessageText key={i} message={msg} search={search} />)
                  )}
                </article>
              ))}
              {thread.first + 20 <= thread.item.turns && (
                <button className="mt-btn" onClick={() => open(thread.item.id, thread.first + 20)}>
                  {t("sessions.archive.next")}
                  <ChevronRight size={16} />
                </button>
              )}
            </div>
          )}
        </div>
      </div>
      {notice && (
        <div className="mt-notice chat-notice" role="status">
          {notice}
          <button
            className="mt-circle-btn"
            aria-label={t("common.action.dismissNotice")}
            onClick={() => setNotice("")}
          >
            <X size={14} />
          </button>
        </div>
      )}
    </section>
  );
});
