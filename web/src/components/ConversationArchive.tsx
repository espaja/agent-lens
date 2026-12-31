import { useReadEffect } from "../api/useReadEffect";
import "../i18n/registerSessions";
import { registerDictionary, t, useLocale, type Locale } from "../i18n/locale";
import { ReplayLinks, useSessionLinks } from "./SessionLinks";
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Activity, ChevronLeft, ChevronRight, Link2, RefreshCw, Search, X } from "lucide-react";
import { consumeBootOrNav, consumeBootOrNavSync, getNavToken, hasUrlMockStateParam } from "../api/bootFetch";
import { fetchInterventionTurn, fetchMenuAttention } from "../api/attentionClient";
import type { ClearedRequest, Intervention } from "../types/attention";
import type { OverviewProps } from "./ToolTrace";
import { ClearedTurnNotice } from "./RecentClearances";
import { requestStatus } from "../utils/attention";
import { useRequestIgnore } from "./RequestIgnore";
import { ApiError, createJsonHttpClient } from "../api/client";
import { appendMatterTrace, bufferUnassignedTrace, fetchMatters, seedMatter } from "../api/mattersClient";
import { loadRouteChunk, notifyRouteSettled, useRouteChunkState } from "../routeRegistry";
import type { MatterProfileItem } from "../types/matters";
import { localized, matterError } from "../utils/matterCopy";
import { formatMonthDayTime23, formatMonthDayYear } from "../utils/timeLabels";
import { hasOriginal } from "../utils/originalTurn";
import { useRovingTabs } from "./ui/useRovingTabs";
import { SessionReview } from "./SessionReview";
import { MessageText, TurnMessages, preloadConversationText, type Message } from "./ConversationMessages";
import {
  isCompaction, isRun, linkedCompaction, updateCompactionLink,
  type InspectionTarget, type RecapMode, type ReviewTurn, type ReviewUsage,
} from "./sessionReviewData";
import { SessionRunSummary } from "./SessionRunSummary";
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
type Link = Pick<MatterProfileItem, "code" | "displayTitle" | "copy"> & { turn: number | null };
type Thread = {
  ready?: boolean;
  turnUnavailable?: boolean;
  savedClearance?: ClearedRequest;
  item: Chat;
  messages: Message[];
  first: number;
  links: Link[];
  linksUnavailable?: boolean;
  reviewTurns?: ReviewTurn[];
  recapMode?: RecapMode;
  usage?: ReviewUsage | null;
  anchor?: number;
  intervention?: Intervention | ClearedRequest;
  malformed?: number;
  context?: { item: string; title: Record<Locale, string>; change: Record<Locale, string> }[];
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

type NoticeStatus = Intervention["status"] | "gone" | "unavailable";

function RequestNotice({ request, app, onTurnLost }: {
  request: Intervention; app: string; onTurnLost: () => void;
}) {
  const zh = useLocale() === "zh-CN";
  const [status, setStatus] = useState<NoticeStatus>(() => requestStatus(request));
  const [revision, setRevision] = useState(0);
  const ignore = useRequestIgnore((ignored) => {
    if (ignored) setStatus("gone");
    setRevision((n) => n + 1);
  });
  useEffect(() => {
    // Aging changes urgency only. Keep checking the exact request without moving the reader.
    const controller = new AbortController();
    let timer: number;
    let pending = false;
    let misses = 0;
    const updateAge = () => {
      if (Date.now() >= request.expiresAt * 1000) {
        setStatus((previous) => previous === "waiting" || previous === "unverified" ? requestStatus(request) : previous);
      }
    };
    const remaining = Math.ceil(request.expiresAt * 1000 - Date.now());
    const deadline = remaining > 0 ? window.setTimeout(updateAge, remaining) : undefined;
    const verify = async () => {
      if (controller.signal.aborted || document.hidden) return;
      updateAge();
      if (pending) return;
      window.clearTimeout(timer);
      pending = true;
      try {
        const menu = await fetchMenuAttention(controller.signal);
        if (controller.signal.aborted) return;
        if (!menu.ok) {
          setStatus("unavailable");
          return;
        }
        const match = menu.requests.find((row) =>
          row.id === request.id && row.sessionId === request.sessionId && row.turn === request.turn);
        if (match?.turnUnavailable) {
          onTurnLost();
          return;
        }
        setStatus(match ? requestStatus(match) : "gone");
        // Stop periodic checks for absent requests, but recheck when returning
        // to the tab after a later restore in Attention.
        misses = match ? 0 : misses + 1;
      } catch {
        if (!controller.signal.aborted) setStatus("unavailable");
      } finally {
        pending = false;
        if (!controller.signal.aborted && misses < 2) timer = window.setTimeout(verify, 15000);
      }
    };
    if (revision) void verify();
    else timer = window.setTimeout(verify, 15000);
    document.addEventListener("visibilitychange", verify);
    window.addEventListener("pageshow", verify);
    return () => {
      controller.abort();
      window.clearTimeout(deadline);
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", verify);
      window.removeEventListener("pageshow", verify);
    };
  }, [request, revision, onTurnLost]);

  const label = request.kind === "permission" ? (zh ? "权限请求" : "Permission request")
    : request.kind === "input" ? (zh ? "输入请求" : "Input request")
    : (zh ? "日志中的提问" : "Logged question");
  const note = status === "gone"
    ? (zh ? "这条请求已不在列表中。下方保留当时的对话。" :
      "This request is no longer listed. The original conversation is shown below.")
    : status === "unavailable"
      ? (zh ? "暂时无法核实请求状态，请在 " + app + " 中确认。" :
        "Status is temporarily unavailable. Check " + app + " for updates.")
      : request.kind === "question"
        ? (zh ? "请在 " + app + " 中确认是否还需要回答。" : "Check " + app + " to see if a reply is still needed.")
        : status === "unverified" && request.recovered
          ? t("attention.health.recovered", undefined, zh ? "zh-CN" : "en")
        : status === "unverified"
          ? (zh ? "暂时无法确认这次请求是否结束。请在 " + app + " 中核对。" :
            "It’s unclear whether this request ended. Check " + app + " to confirm.")
          : (zh ? "请回到 " + app + " 查看当前状态并处理。Backread 只展示原文。" :
            "Check the current prompt and respond in " + app + ". Backread is read-only.");
  return (
    <div className="chat-request" role="status" data-status={status}>
      <strong>
        {status === "unverified" && (zh ? "待核实 · " : "Needs verification · ")}
        {label}{request.tool && " · " + request.tool}
      </strong>
      {request.description && <span>{request.description}</span>}
      {!ignore.feedback && <span>{note}</span>}
      {ignore.feedback}
      {status === "unverified" && request.kind !== "question" && ignore.ignoreButton(request)}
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
      if (code === "new" || code === "learn") {
        await seedMatter({
          seedText: text.trim(),
          resumePoint: rawRef,
          localOnly: true,
          ...(code === "learn" ? {
            learning: true, category: locale === "zh-CN" ? "学习" : "Learning",
            statusGate: "proposed" as const, playbookId: "builtin:jit-drill",
          } : { nextAction: action.trim() }),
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
        <option value="learn">{locale === "zh-CN" ? "留作待学" : "Save for practice"}</option>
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
        placeholder={code==="learn" ? locale==="zh-CN" ? "想独立弄懂哪个问题？" : "What do you want to understand?"
          : t(code === "new" ? "sessions.archive.subject" : "sessions.archive.note")}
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
    latestTurn?: boolean;
    attentionId?: string | null;
    clearingId?: string | null;
    onRecovered: OverviewProps["onSession"];
    reading?: { ref: string; revision: string };
    onBackToReading: () => void;
    onBackToMatter?: () => void;
    sessionOrigin?: "home" | "review" | "usage" | "activity";
    runView?: boolean;
    onOpenReviewDetail: (id: string, destination: number | "run") => void;
    onChooseTurn: (id: string, turn?: number) => void;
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
  const selected = props.sessionFilter ?? "";
  const turn = props.turnFilter ?? 1;
  const [thread, setThread] = useState<Thread | null>(null);
  const [inspection, setInspection] = useState<InspectionTarget | null>(null);
  const [linkTurn, setLinkTurn] = useState<number | null>(null);
  const [reloadThread, setReloadThread] = useState(0);
  const [reviewRevision, setReviewRevision] = useState(0);
  const reloadReview = useCallback(() => setReviewRevision((n) => n + 1), []);
  const [refresh, setRefresh] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState("");
  const [unsupported, setUnsupported] = useState(false);
  const [missing, setMissing] = useState<boolean | "turn" | "unavailable" | ClearedRequest>(false);
  const onTurnLost = useCallback((receipt?: ClearedRequest) => {
    setThread(null);
    setMissing(receipt ?? "turn");
  }, []);
  const reader = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const beforeInspection = useRef<{ scroll: number; trigger: HTMLElement | null } | null>(null);
  function inspectReview(target: InspectionTarget | null) {
    if (target !== null && inspection === null) {
      beforeInspection.current = {
        scroll: reader.current?.scrollTop ?? 0,
        trigger: document.activeElement instanceof HTMLElement ? document.activeElement : null,
      };
    }
    if (!isCompaction(target) && isCompaction(inspection)) updateCompactionLink(null);
    setInspection(target);
  }
  useLayoutEffect(() => {
    if (inspection !== null || !beforeInspection.current) return;
    const position = beforeInspection.current;
    beforeInspection.current = null;
    if (!position.trigger?.isConnected || !reader.current) return;
    reader.current.scrollTop = position.scroll;
    if (!document.activeElement?.closest(".review-tools")) position.trigger.focus({ preventScroll: true });
  }, [inspection]);
  const legacy = !props.attentionId && Boolean(unsupported || props.mockState);
  const directInspector = Boolean(diagnostics && props.diagnose && !props.reading && !props.attentionId);
  const needsWorkspace = legacy || diagnostics;
  const {
    Component: LazySessionsWorkspace,
    error: workspaceChunkError,
    retry: retryWorkspaceChunk,
  } = useRouteChunkState(needsWorkspace ? "sessions-workspace" : null);
  const { bySession, replayLinks, linkedMatters } = useSessionLinks(props.mockState, refresh, reloadThread);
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
  const verifiedJump = useRef<Thread | null>(null);
  const focusJump = useRef<Thread | null>(null);
  const [transcript, setTranscript] = useState<{ id: string; open: boolean; target?: number }>();
  const attentionId = selected ? props.attentionId : null;
  const inspectable = !!thread && selected === thread.item.id && !thread.item.summaries &&
    !citation && !thread.intervention && !attentionId;
  // An ordinary selection asks for a review. A citation, search hit, or
  // numbered/latest link is a request to read a particular original instead.
  const listed = results?.items.find(row => row.id === selected);
  const reviewEntry = !!selected && !props.turnFilter && !props.latestTurn && !citation &&
    !attentionId && !props.runView && !props.diagnose && !props.onBackToMatter && !search &&
    !listed?.system && !listed?.summaries;
  const reviewing = reviewEntry && inspectable && !thread.item.system && thread.item.turns > 0;
  const showTranscript = !inspectable || (transcript?.id === selected ? transcript.open : !props.runView);
  const jump = transcript?.id === selected ? transcript.target : undefined;
  const textScroll = useRef(0);
  const switchingView = useRef(false);
  const selectView = (view: "text" | "run") => {
    if (showTranscript === (view === "text")) return;
    if (showTranscript) textScroll.current = reader.current?.scrollTop ?? 0;
    switchingView.current = true;
    setTranscript((state) => ({ id: selected, open: view === "text", target: state?.target }));
  };
  useLayoutEffect(() => {
    if (!switchingView.current || !reader.current) return;
    switchingView.current = false;
    reader.current.scrollTop = showTranscript ? textScroll.current : 0;
  }, [showTranscript]);
  const viewTabs = useRovingTabs({
    tabs: ["text", "run"] as const,
    activeTab: showTranscript ? "text" : "run",
    onSelect: selectView,
  });
  const inCompactions = isCompaction(inspection);
  const reviewTab = inspection === null || inCompactions ? "review" : isRun(inspection) ? "run" : "text";
  const selectReview = (tab: "review" | "run" | "text") => {
    if (tab === reviewTab && !inCompactions) return;
    inspectReview(tab === "review" ? null : tab === "run" ? "run" : 1);
  };
  const reviewTabs = useRovingTabs({
    tabs: ["review", "run", "text"] as const,
    activeTab: reviewTab,
    onSelect: selectReview,
  });
  const diagnosticBack = useRef<HTMLButtonElement>(null);
  const diagnosticTrigger = useRef<HTMLButtonElement | null>(null);
  const inspect = (event: React.MouseEvent<HTMLButtonElement>) => {
    diagnosticTrigger.current = event.currentTarget;
    setDiagnostics(true);
  };
  useLayoutEffect(() => {
    if (diagnostics) diagnosticBack.current?.focus({ preventScroll: true });
    else if (diagnosticTrigger.current) {
      diagnosticTrigger.current.focus({ preventScroll: true });
      diagnosticTrigger.current = null;
    }
  }, [diagnostics]);
  useEffect(() => {
    if (!showTranscript || !jump) return;
    const el = reader.current?.querySelector<HTMLElement>(`[data-turn-index="${jump}"]`);
    if (el) {
      el.focus({ preventScroll: true });
      el.scrollIntoView({ block: "start" });
    }
  }, [showTranscript, jump, transcript, selected, thread]);
  function showOriginal(index: number) {
    if (!selected || !thread?.messages.some((m) => m.turn === index)) return false;
    setTranscript({ id: selected, open: true, target: index });
    return true;
  }
  useEffect(() => {
    if (thread && thread === focusJump.current && selected === thread.item.id) {
      focusJump.current = null;
      showOriginal(thread.first);
    } else if (thread && selected) focusTitle.current?.focus({ preventScroll: true });
    if (!selected && lastSelection.current) {
      const row = list.current?.querySelector<HTMLButtonElement>(
        '[data-chat="' + CSS.escape(lastSelection.current) + '"]',
      );
      row?.focus({ preventScroll: true });
      lastSelection.current = "";
    }
    if (selected) lastSelection.current = selected;
  }, [selected, thread]);
  useLayoutEffect(() => {
    setTranscript(undefined);
    beforeInspection.current = null;
    setInspection(reviewEntry ? linkedCompaction(selected) : null);
    textScroll.current = 0;
  }, [selected, props.turnFilter, props.latestTurn, props.runView]);
  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(query.trim()), 220);
    return () => window.clearTimeout(timer);
  }, [query]);
  useReadEffect(() => {
    if (legacy || citation) return;
    // A direct inspector link does not need the search index or a page of messages.
    if (directInspector) {
      notifyRouteSettled();
      return;
    }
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
  }, [search, app, offset, system, refresh, legacy, directInspector, Boolean(citation)]);

  const clearingId = attentionId ? props.clearingId : null;
  const latest = !attentionId && props.latestTurn && !citation && !!selected;
  const requestedTurn = hit?.hit || (latest || reviewEntry ? "latest" : turn);
  const start = requestedTurn === "latest" ? (thread?.first ?? 1) : requestedTurn;
  useReadEffect(() => {
    if (directInspector) return;
    const page = verifiedJump.current;
    if (page && !legacy && !citation && !attentionId && page.item.id === current && props.turnFilter === page.first) {
      verifiedJump.current = null;
      focusJump.current = page;
      setLinkTurn(null);
      setMissing(false);
      setThread(page);
      if (reader.current) reader.current.dataset.page = current + ":" + requestedTurn;
      return;
    }
    verifiedJump.current = null;
    setThread((previous) =>
      previous && !attentionId && !previous.intervention && previous.item.id === current &&
        previous.first === (requestedTurn === "latest" ? Math.max(1, previous.item.turns) : requestedTurn)
        ? previous
        : null,
    );
    setMissing(false);
    setLinkTurn(null);
    if (!current || legacy) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ id: current, turn: String(requestedTurn) });
    if (reviewEntry) params.set("view", "review");
    if (citation) {
      params.set("ref", citation.ref);
      params.set("revision", citation.revision);
    }
    const readEndpoint = citation ? "/api/recent-work/session" : endpoint;
    if (attentionId) {
      params.set("attention", attentionId);
      if (clearingId) params.set("clearing", clearingId);
      params.set("turn", String(props.turnFilter ?? 0));
    }
    const request = attentionId
      ? fetchInterventionTurn<Thread>(params, controller.signal)
      : service.get<Thread>(readEndpoint + "?" + params, controller.signal, { cache: false });
    request
      .then((r) => {
        if (controller.signal.aborted) return;
        const returnedClearing = r.intervention && "clearing" in r.intervention ? r.intervention.clearing.id : null;
        const receipt = r.savedClearance;
        if (attentionId && (r.turnUnavailable || r.intervention?.turnUnavailable)) {
          onTurnLost(clearingId && receipt?.turnUnavailable && receipt.id === attentionId &&
            receipt.sessionId === current && receipt.turn === props.turnFilter && receipt.clearing?.id === clearingId
            ? receipt : undefined);
        }
        else if (attentionId && r.ready === false && !r.item) setMissing("unavailable");
        else if (!r.item || (attentionId && (r.intervention?.id !== attentionId || returnedClearing !== (clearingId ?? null) ||
            r.item.id !== current || r.intervention.sessionId !== current ||
            r.intervention.turn !== props.turnFilter || r.anchor !== props.turnFilter || r.first !== props.turnFilter))) setMissing(true);
        else {
          if (props.sessionFilter === current && Boolean(r.item.system) !== system) {
            setSystem(Boolean(r.item.system));
            setOffset(0);
            setApp("");
          }
          setThread(r);
          if (reader.current && reader.current.dataset.page !== current + ":" + requestedTurn) {
            reader.current.dataset.page = current + ":" + requestedTurn;
            reader.current.scrollTop = 0;
          }
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setMissing(attentionId ? "unavailable" : true);
      });
    return () => controller.abort();
  }, [current, requestedTurn, reviewEntry, attentionId, clearingId, props.turnFilter, refresh, reloadThread, reviewRevision, legacy, directInspector, citation?.ref, citation?.revision, onTurnLost]);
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

  // A request for a verified original only opens that turn. The full
  // conversation remains available without navigating away from the run.
  const visibleTurns = jump ? turns.filter(([index]) => index === jump) : turns;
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
    setTranscript(undefined);
    if (props.sessionFilter) props.onClearFilter?.();
  }
  function open(id: string, index?: number) {
    if (reader.current) reader.current.scrollTop = 0;
    setTranscript(undefined);
    props.onChooseTurn(id, index);
    setNotice("");
  }
  const returnToOrigin = citation ? props.onBackToReading : props.onBackToMatter ??
    (props.sessionOrigin ? () => window.history.back() : () => resetSelection(false));
  const returnLabel = citation ? (zh ? "返回工作回顾" : "Back to recent work")
    : props.onBackToMatter ? (zh ? "返回事项" : "Back to matters")
    : props.sessionOrigin === "review" ? (zh ? "返回会话复盘" : "Back to review")
    : props.sessionOrigin === "usage" ? (zh ? "返回用量" : "Back to usage")
    : props.sessionOrigin === "activity" ? (zh ? "返回运行动态" : "Back to activity")
    : props.sessionOrigin === "home" ? (zh ? "返回工作台" : "Back to overview")
    : (zh ? "全部会话" : "All sessions");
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
  const diagnosticView = diagnostics ? (
    <div className="chat-diagnostics">
      <button
        ref={diagnosticBack}
        className="mt-btn mt-btn-quiet"
        onClick={() => {
          setDiagnostics(false);
          if (props.diagnose) {
            if (selected) props.onChooseTurn(selected, props.turnFilter ?? undefined);
            else props.onClearFilter?.();
          }
        }}
      >
        <ChevronLeft size={16} />
        {selected ? (zh ? "返回会话" : "Back to session") : t("sessions.archive.back")}
      </button>
      {LazySessionsWorkspace ? (
        <LazySessionsWorkspace
          {...props}
          onReadConversation={(id: string, n: number) => {
            setDiagnostics(false);
            open(id, n);
          }}
          exactSession={Boolean(selected)}
          sessionFilter={selected || null}
          turnFilter={props.diagnose ? props.turnFilter : undefined}
        />
      ) : workspaceChunkError ? (
        <div className="state-panel" role="alert">
          <p>
            {locale === "zh-CN" ? "诊断视图加载失败，请重试。" : "Could not load diagnostics. Please retry."}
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
  ) : null;
  if (diagnostics && (!selected || props.diagnose)) return diagnosticView;
  return (
    <>
    {diagnosticView}
    <section
      hidden={diagnostics}
      className="mt-shell chat-shell chat-page"
      data-slot={diagnostics ? undefined : "sessions-workspace"}
      data-mobile-detail={Boolean(selected)}
    >
      <aside className="mt-rail" data-slot="session-board" aria-label={t("sessions.archive.title")}>
        <div className="mt-rail-head">
          <div className="mt-section-head">
            <h1 className="mt-section-heading">{t("sessions.archive.title")}</h1>
            <div className="chat-tools">
              <button
                className="mt-btn"
                onPointerOver={() => void loadRouteChunk("sessions-workspace").catch(() => undefined)}
                onFocus={() => void loadRouteChunk("sessions-workspace").catch(() => undefined)}
                onClick={inspect}
              >
                <Activity size={14} aria-hidden="true" /> {t("sessions.archive.details")}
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
                onClick={() => open(row.id, search && row.hit ? row.hit : undefined)}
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
                    {row.app}{row.summaries ? " · " + countOf(row) : ""}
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
        <div className="mt-detail-topbar" data-review={reviewing || undefined}>
          <button type="button" className="mt-btn mt-btn-quiet"
            onClick={reviewing && inCompactions ? () => inspectReview(null) : returnToOrigin}>
            <ChevronLeft size={16} />
            {reviewing && inCompactions ? zh ? "返回复盘" : "Back to review" : returnLabel}
          </button>
          {reviewing ? (
            <div className="review-tools" role="tablist" aria-label={zh ? "会话内容" : "Session view"}
              onKeyDown={e => {
                if (e.key === "Escape" && inspection !== null) {
                  e.preventDefault();
                  inspectReview(null);
                  document.getElementById(reviewTabs.tabId("review"))?.focus({ preventScroll: true });
                }
              }}>
              <button type="button" data-action="read-review" {...reviewTabs.getTabProps("review")}
                onClick={() => selectReview("review")}>{zh ? "复盘" : "Review"}</button>
              <button type="button" data-action="open-run" {...reviewTabs.getTabProps("run")}
                onClick={() => selectReview("run")}>{zh ? "运行明细" : "Run details"}</button>
              <button type="button" data-action="read-transcript" {...reviewTabs.getTabProps("text")}
                onClick={() => selectReview("text")}>{zh ? "对话原文" : "Transcript"}</button>
            </div>
          ) : inspectable && props.sessionOrigin === "activity" && !thread?.item.system ? (
            <button type="button" className="mt-btn mt-btn-quiet" onClick={() => open(selected)}>
              {zh ? "会话复盘" : "Review session"} <ChevronRight size={14} />
            </button>
          ) : <strong>{thread?.item.app}</strong>}
          {thread && (thread.item.summaries || citation || thread.intervention) && <span>{countOf(thread.item)}</span>}
          {(citation || props.onBackToMatter) && (
            <button className="mt-btn mt-btn-quiet" onClick={() => resetSelection(false)}>
              {zh ? "全部会话" : "All sessions"}
            </button>
          )}
          {thread && !citation && !inspectable && (
            <button className="mt-btn" onClick={inspect}>
              <Activity size={14} aria-hidden="true" /> {t("sessions.archive.details")}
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
                {zh ? "返回工作回顾" : "Back to recent work"}
              </button>
            </div>
          ) : typeof missing === "object" && attentionId ? (
            <div className="mt-detail-canvas">
              <ClearedTurnNotice key={missing.clearing.id} row={missing} onRecovered={props.onRecovered}
                onTurnLost={onTurnLost} recheck={() => setReloadThread((n) => n + 1)} />
            </div>
          ) : missing && attentionId ? (
            <div className="mt-calm-empty" role="status">
              <p>{missing === "turn" ? t("attention.cleared.missing", { n: props.turnFilter ?? 0 }, locale)
                : missing === "unavailable" ? (zh ? "暂时无法核对这条请求，请重试。" : "Couldn’t check this request. Try again.")
                : clearingId ? t("attention.cleared.changed", undefined, locale) : zh ? "请求已不在列表中，或暂时无法核实原轮次。" :
                "The request is no longer listed or its original turn could not be verified."}</p>
              <button className="mt-btn" onClick={() => setReloadThread((n) => n + 1)}>
                {zh ? "重新核对" : "Check again"}
              </button>
              <a className="mt-btn" href={"/?view=activity&" + (clearingId ? "panel=cleared&" : "") + "lang=" + locale}>
                {clearingId ? t("attention.cleared.back", undefined, locale) : zh ? "查看运行动态" : "View activity"}
              </a>
            </div>
          ) : missing ? (
            <div className="mt-calm-empty">
              <p>{t("sessions.archive.lost")}</p>
              <button className="mt-btn mt-btn-primary" disabled={syncing} onClick={() => void sync()}>
                <RefreshCw size={14} />
                {t(syncing ? "common.action.syncing" : "sessions.archive.sync")}
              </button>
              {notice && <span role="status">{notice}</span>}
              <button className="mt-btn" onClick={inspect}>
                <Activity size={14} aria-hidden="true" /> {t("sessions.archive.details")}
              </button>
            </div>
          ) : !thread || thread.item.id !== selected ? (
            <p className="mt-calm-empty">
              {t(current || loading ? "common.status.loading" : "sessions.archive.none")}
            </p>
          ) : reviewing ? (
            <div className="mt-detail-canvas review-canvas" {...reviewTabs.getPanelProps(reviewTab)}>
              <h1 tabIndex={-1} ref={focusTitle} className="mt-hero-title">{titleOf(thread.item, locale)}</h1>
              <SessionReview key={selected} item={thread.item} messages={thread.messages}
                reviewTurns={thread.reviewTurns} recapMode={thread.recapMode} usage={thread.usage} malformed={thread.malformed}
                links={thread.links} linksUnavailable={thread.linksUnavailable}
                matters={bySession.get(selected) ?? []} replay={replayLinks[selected] ?? []}
                candidates={props.mockState || hasUrlMockStateParam() ? [] : linkedMatters}
                inspection={inspection} onInspect={inspectReview} onDismiss={() => inspectReview(null)} onReviewChanged={reloadReview}
                onOpen={destination => props.onOpenReviewDetail(selected, destination)}
                onMatter={props.onJumpToMatter} onRefresh={() => setReloadThread(v => v + 1)} />
            </div>
          ) : (
            <div className="mt-detail-canvas" data-run={(!showTranscript && inspectable) || undefined}>
              <h1 tabIndex={-1} ref={focusTitle} className="mt-hero-title">
                {(citation ? undefined : focusedTitle) || titleOf(thread.item, locale)}
              </h1>
              {inspectable && (
                <div className="chat-reader-bar">
                  <div className="mt-dot-tabs" role="tablist" aria-label={zh ? "会话内容" : "Session view"}>
                    <button type="button" {...viewTabs.getTabProps("text")} className="mt-dot-tab"
                      onClick={() => selectView("text")} data-reader-tab="text">
                      {zh ? "对话原文" : "Conversation"}
                      <span className="mt-dot-tab-num">{countOf(thread.item)}</span>
                    </button>
                    <button type="button" {...viewTabs.getTabProps("run")} className="mt-dot-tab"
                      onClick={() => selectView("run")} data-reader-tab="run">
                      <Activity size={14} aria-hidden="true" />
                      {zh ? "运行记录" : "Run details"}
                    </button>
                  </div>
                  {!showTranscript ? (
                    <button type="button" className="mt-btn mt-btn-quiet" onClick={inspect}>
                      {zh ? "详细诊断" : "Full diagnostics"} <ChevronRight size={14} aria-hidden="true" />
                    </button>
                  ) : thread.item.turns > 1 && (
                    <div className="chat-turn-nav">
                    {thread.item.turns > 5 && (
                      <form className="chat-turn-jump" onSubmit={(event) => {
                        event.preventDefault();
                        const input = event.currentTarget.elements.namedItem("turn") as HTMLInputElement;
                        const n = input.valueAsNumber;
                        if (!Number.isInteger(n) || n < 1 || n > thread.item.turns) return;
                        input.value = "";
                        open(selected, n);
                      }}>
                        <input type="number" min={1} max={thread.item.turns} name="turn" required
                          aria-label={zh ? "跳到指定轮次" : "Jump to turn"}
                          placeholder={zh ? "输入轮次" : "Turn no."} />
                        <button type="submit">{zh ? "跳转" : "Go"}</button>
                      </form>
                    )}
                    <button type="button" className="mt-btn mt-btn-quiet" data-action="reader-end"
                      onClick={() => open(selected, thread.first === thread.item.turns ? 1 : thread.item.turns)}>
                      {thread.first === thread.item.turns ? (zh ? "回到开头" : "First turn") : (zh ? "最新一轮" : "Latest turn")}
                      <ChevronRight size={14} aria-hidden="true" />
                    </button>
                    </div>
                  )}
                </div>
              )}
              {!showTranscript && (
                <div {...viewTabs.getPanelProps("run")} className="chat-run-panel">
                  <SessionRunSummary
                    key={selected}
                    id={selected}
                    updated={thread.item.updated}
                    conversationTurns={thread.item.turns}
                    onLocate={async (target, signal) => {
                      const index = target.turnIndex;
                      if (index < 1 || index > thread.item.turns || attentionId || clearingId || citation)
                        return false;
                      if (index >= thread.first && index < thread.first + 20)
                        return hasOriginal(thread, target) && showOriginal(index);
                      const params = new URLSearchParams({ id: selected, turn: String(index) });
                      const page = await service.get<Thread>(endpoint + "?" + params, signal, {
                        cache: false,
                      });
                      if (
                        signal.aborted ||
                        page.item?.id !== selected ||
                        page.first !== index ||
                        page.intervention ||
                        page.item.summaries ||
                        !hasOriginal(page, target)
                      )
                        return false;
                      verifiedJump.current = page;
                      props.onChooseTurn(selected, index);
                      return true;
                    }}
                  />
                </div>
              )}
              <div {...(inspectable ? viewTabs.getPanelProps("text") : {})} className="chat-reading" hidden={!showTranscript}>
              {thread.intervention && ("clearing" in thread.intervention ? (
                <ClearedTurnNotice key={thread.intervention.clearing.id} row={thread.intervention}
                  onRecovered={props.onRecovered} onTurnLost={onTurnLost} />
              ) : (
                <RequestNotice key={thread.intervention.id} request={thread.intervention}
                  app={thread.item.app} onTurnLost={onTurnLost} />
              ))}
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
                  {jump && turns.length > 1 && (
                    <button
                      type="button"
                      className="mt-btn mt-btn-quiet"
                      data-action="more-context"
                      onClick={() => setTranscript({ id: selected, open: true })}
                    >
                      {zh ? "展开本页其他轮次" : "Show other turns on this page"}
                    </button>
                  )}
                  {visibleTurns.map(([index, messages]) => (
                    <article
                      key={thread.item.id + ":" + index}
                      className="chat-turn"
                      tabIndex={-1}
                      data-turn-index={index}
                      data-cited={index === thread.anchor || undefined}
                    >
                      <div className="mt-section-head">
                        <span>
                          {index === thread.anchor && (
                            <b className="chat-cited">
                              {thread.intervention
                                ? zh
                                  ? "请求所在轮次"
                                  : "Requested turn"
                                : zh
                                  ? "引用原文"
                                  : "Cited turn"}
                            </b>
                          )}
                          {t(
                            thread.item.summaries
                              ? "sessions.archive.summaryNumber"
                              : "sessions.wake.turnLabel",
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
                        <details
                          className="mt-original"
                          open={Boolean(selected && index === start) || undefined}
                        >
                          <summary>{t("sessions.archive.original")}</summary>
                          {messages.map((msg, i) => (
                            <MessageText key={i} message={msg} search={search} />
                          ))}
                        </details>
                      ) : (
                        <TurnMessages messages={messages} search={search}
                          complete={!!(citation || thread.intervention || thread.item.summaries || jump)} />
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
    </>
  );
});
