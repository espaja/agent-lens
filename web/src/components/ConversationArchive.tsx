import "../styles/session-page.css";
import { ReplayLinks, useSessionLinks } from "./SessionLinks";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { ChevronLeft, ChevronRight, ExternalLink, Link2, RefreshCw, Search, X } from "lucide-react";
import {
  ApiError,
  createJsonHttpClient,
  fetchSessionDetail,
  fetchSnapshot,
  formatTokens,
  getCachedSessionDetail,
  getCachedSnapshot,
  isRunningStatus,
} from "../api/client";
import {
  appendMatterTrace,
  bufferUnassignedTrace,
  fetchMatters,
  seedMatter,
} from "../api/mattersClient";
import { t, useLocale, type Locale } from "../i18n/locale";
import type {
  InspectorPayload,
  ReadFileItem,
  SessionDetailResponse,
  SessionSummary,
  SnapshotResponse,
} from "../types/lens";
import type { MatterProfileItem } from "../types/matters";
import { localized, matterError } from "../utils/matterCopy";
import { DeliverablesBay } from "./DeliverablesBay";
import { EquipmentLensBay } from "./EquipmentLensBay";
import { InspectorDrawer } from "./InspectorDrawer";
import { RunCardiogramModule } from "./RunCardiogramModule";
import type { SessionsWorkspaceProps } from "./SessionsWorkspace";
import { TactilePicker } from "./TactilePicker";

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
    | "user"
    | "assistant"
    | "intent"
    | "outcome"
    | "actions"
    | "learned"
    | "skill"
    | "command"
    | "attachment";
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
type SessionDetailTab = "timeline" | "read" | "files" | "config" | "swarm";
type TurnAttachKind = "progress" | "dead_end" | "blocker" | "grounding";
type NoticeState = {
  text: string;
  tone?: "info" | "error";
  retry?: () => void;
};

const TURN_ATTACH_KINDS: ReadonlyArray<TurnAttachKind> = [
  "progress",
  "dead_end",
  "blocker",
  "grounding",
];
const MAX_INLINE_TOOLS = 7;

const ConversationText = lazy(() => import("./ConversationText"));
const service = createJsonHttpClient({
  strictJson: true,
  buildError: (status) => new ApiError("archive", { status }),
});
const endpoint = "/api/conversations";

function formatDurationShort(sec?: number): string {
  const n = typeof sec === "number" && Number.isFinite(sec) && sec > 0 ? Math.round(sec) : 0;
  if (n <= 0) return "0s";
  if (n < 60) return `${n}s`;
  const m = Math.floor(n / 60);
  const s = n % 60;
  return s > 0 ? `${m}m ${s}s` : `${m}m`;
}

function formatDurationCompact(sec?: number): string {
  const n = typeof sec === "number" && Number.isFinite(sec) && sec > 0 ? Math.round(sec) : 0;
  if (n <= 0) return "0s";
  if (n < 60) return `${n}s`;
  const m = Math.round(n / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem > 0 ? `${h}h${rem}m` : `${h}h`;
}

function localizeWorkspaceLabel(raw: string, isZh: boolean): string {
  if (!isZh) return raw;
  if (raw === "Unbound workspace") return "未绑定";
  return raw;
}

function formatMultiFolderProject(s: SessionSummary, isZh = false): string {
  if (Array.isArray(s.mountedFolders) && s.mountedFolders.length > 0) {
    return s.mountedFolders.map((x) => localizeWorkspaceLabel(x, isZh)).join(" + ");
  }
  if (Array.isArray(s.workspaceLabels) && s.workspaceLabels.length > 1) {
    return s.workspaceLabels.map((x) => localizeWorkspaceLabel(x, isZh)).join(" + ");
  }
  if (s.projectName && s.projectName.trim()) {
    return localizeWorkspaceLabel(s.projectName.trim(), isZh);
  }
  return localizeWorkspaceLabel(s.workspaceLabel || "Workspace", isZh);
}

function localizeRosterRole(raw: string, isZh: boolean): string {
  if (!isZh || !raw) return raw;
  const map: Record<string, string> = {
    Main: "主节点",
    Coordinator: "协调",
    Lead: "主控",
    Worker: "节点",
    "Swarm Worker": "节点",
    Subagent: "子代理",
    Verifier: "校验",
    Monitor: "监控",
  };
  return map[raw] ?? raw;
}

function localizeRosterStatus(raw: string, isZh: boolean): string {
  if (!isZh || !raw) return raw;
  const map: Record<string, string> = {
    Running: "运行中",
    Working: "运行中",
    Idle: "完成",
    "Idle / Done": "完成",
    Recycled: "已回收",
    Dispatched: "已派发",
  };
  return map[raw] ?? raw;
}

function formatCompactAlertVerdict(raw: string | undefined, isZh: boolean): string {
  const s = (raw || "").trim();
  if (!s || /^Clean run\b/i.test(s)) return "";
  if (!isZh) return s;
  return s
    .replace(/(\d+)\s+unresolved error\(s\)/gi, "⊗ $1 错误")
    .replace(/(\d+)\s+slow\/timeout spike\(s\)/gi, "⏱ $1 慢步骤")
    .replace(/(\d+)\s+rule\/permission block\(s\)/gi, "⊘ $1 拦截")
    .replace(/Live run active \((\d+) member\(s\)\)/gi, "运行中 ($1)");
}

function shortRuleLabel(name: string, path?: string): string {
  if (name.includes("GEMINI.md")) return "GEMINI.md";
  if (path) {
    const parts = path.replace(/\\/g, "/").split("/").filter(Boolean);
    if (parts.length >= 2) {
      const file = parts[parts.length - 1];
      const parent = parts[parts.length - 2];
      if (file === "AGENTS.md" && parent && !parent.startsWith(".")) {
        return `${parent}/AGENTS.md`;
      }
      return file;
    }
  }
  return name;
}

function matchesDrilldownFilter(
  s: SessionSummary,
  worktreeFilter?: string | null,
  bountyFilter?: string | null,
  sessionFilter?: string | null,
): boolean {
  const wt = (worktreeFilter || "").trim().toLowerCase();
  const bty = (bountyFilter || "").trim().toLowerCase();
  const sid = (sessionFilter || "").trim().toLowerCase();
  if (!wt && !bty && !sid) return true;

  if (sid && (s.id.toLowerCase() === sid || s.id.toLowerCase().includes(sid))) return true;
  if (bty) {
    const linked = (s.linkedCardId || "").toLowerCase();
    const wlbl = (s.workspaceLabel || "").toLowerCase();
    if (linked === bty || wlbl === bty || s.id.toLowerCase().includes(bty)) return true;
  }
  if (wt) {
    const wtBase = wt.replace(/\/+$/, "").split("/").pop() || "";
    const wsid = (s.workspaceId || "").toLowerCase();
    const wlbl = (s.workspaceLabel || "").toLowerCase();
    if (
      wsid.includes(wt) ||
      wlbl.includes(wt) ||
      (wtBase.length >= 3 && (wlbl === wtBase || wsid.includes(wtBase)))
    ) {
      return true;
    }
  }
  return false;
}

function countOf(chat: Chat, locale: Locale) {
  if (chat.turns === 1) {
    return t(chat.summaries ? "sessions.archive.oneSummary" : "sessions.archive.oneTurn", undefined, locale);
  }
  return t(chat.summaries ? "sessions.archive.summaryCount" : "matters.drawer.turnsCount", { n: chat.turns }, locale);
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
  mockState,
  onSave,
  onClose,
}: {
  id: string;
  turn: number;
  stamp: string;
  mockState: string | null;
  onSave: () => void;
  onClose: () => void;
}) {
  const locale = useLocale();
  const [choices, setChoices] = useState<MatterProfileItem[]>([]);
  const [code, setCode] = useState("");
  const [kind, setKind] = useState<TurnAttachKind>("progress");
  const [text, setText] = useState("");
  const [action, setAction] = useState("");
  const [loadError, setLoadError] = useState("");
  const [saveError, setSaveError] = useState("");
  const [busy, setBusy] = useState(false);
  const [mattersReload, setMattersReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoadError("");
    fetchMatters(mockState, controller.signal, false)
      .then((r) => {
        if (controller.signal.aborted) return;
        setChoices(r.matters.filter((m) => m.statusGate !== "resolved"));
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setLoadError(t("sessions.archive.mattersFailed", undefined, locale));
        }
      });
    return () => controller.abort();
  }, [mockState, mattersReload, locale]);

  const matterOptions = useMemo(
    () => [
      { value: "", label: t("sessions.archive.pick", undefined, locale) },
      { value: "new", label: t("sessions.archive.new", undefined, locale) },
      { value: "inbox", label: t("matters.filter.unassigned", undefined, locale) },
      ...choices.map((m) => ({
        value: m.code,
        label: localized(m, locale).displayTitle,
      })),
    ],
    [choices, locale],
  );

  const kindOptions = useMemo(
    () =>
      TURN_ATTACH_KINDS.map((k) => ({
        value: k,
        label: t(`matters.mode.${k}`, undefined, locale),
      })),
    [locale],
  );

  async function save(e: FormEvent) {
    e.preventDefault();
    if (!code || !text.trim() || busy) return;
    if (mockState) {
      setSaveError(t("matters.notice.mockReadOnly", undefined, locale));
      return;
    }
    setBusy(true);
    setSaveError("");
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
      } else if (code === "inbox") {
        await bufferUnassignedTrace({
          summary: text.trim(),
          rawRef,
          kind,
          occurredAt,
          localOnly: true,
        });
      } else if (kind === "blocker") {
        await appendMatterTrace(code, {
          summary: text.trim(),
          rawRef,
          kind: "blocker",
          nextAction: action.trim(),
          occurredAt,
          localOnly: true,
        });
      } else {
        await appendMatterTrace(code, {
          summary: text.trim(),
          rawRef,
          kind,
          occurredAt,
          localOnly: true,
        });
      }
      onSave();
    } catch (err) {
      setSaveError(matterError(err, locale));
    } finally {
      setBusy(false);
    }
  }

  const needsNextAction = code === "new" || (kind === "blocker" && code !== "" && code !== "inbox");

  return (
    <form
      className="chat-link-form"
      data-slot="turn-matter-attach-bar"
      onClick={(e) => e.stopPropagation()}
      onSubmit={(e) => void save(e)}
    >
      <div className="chat-link-row">
        <select
          aria-hidden="true"
          tabIndex={-1}
          className="sr-only"
          value={code}
          onChange={(e) => setCode(e.target.value)}
        >
          {matterOptions.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
        <TactilePicker
          value={code}
          options={matterOptions}
          onChange={setCode}
          ariaLabel={t("sessions.archive.pick", undefined, locale)}
          placeholder={t("sessions.archive.pick", undefined, locale)}
          triggerClassName="chat-link-picker-btn"
        />
        {code !== "new" && (
          <TactilePicker
            value={kind}
            options={kindOptions}
            onChange={(val) => setKind(val as TurnAttachKind)}
            ariaLabel={t("sessions.archive.recordKind", undefined, locale)}
            triggerClassName="chat-link-picker-btn"
          />
        )}
        <input
          className="mt-field-input chat-link-input"
          value={text}
          required
          onChange={(e) => setText(e.target.value)}
          placeholder={t(code === "new" ? "sessions.archive.subject" : "sessions.archive.note", undefined, locale)}
        />
        <div className="chat-link-actions">
          <button
            type="submit"
            className="mt-btn mt-btn-primary"
            disabled={!text.trim() || !code || (needsNextAction && !action.trim()) || busy}
          >
            {t("matters.action.save", undefined, locale)}
          </button>
          <button className="mt-btn mt-btn-quiet" type="button" onClick={onClose}>
            {t("common.action.cancel", undefined, locale)}
          </button>
        </div>
      </div>
      {needsNextAction && (
        <input
          className="mt-field-input"
          value={action}
          required
          onChange={(e) => setAction(e.target.value)}
          placeholder={t("matters.drawer.nextActionStepPrefix", undefined, locale)}
        />
      )}
      {loadError && (
        <div className="chat-inline-error" role="alert">
          <span>{loadError}</span>
          <button
            type="button"
            className="chat-retry-btn"
            data-action="retry-matters-load"
            onClick={() => setMattersReload((v) => v + 1)}
          >
            {t("sessions.archive.retry", undefined, locale)}
          </button>
        </div>
      )}
      {saveError && (
        <p className="chat-inline-error" role="alert">
          {saveError}
        </p>
      )}
    </form>
  );
}

export function ConversationArchive(
  props: SessionsWorkspaceProps & {
    diagnose?: boolean;
    reading?: { ref: string; revision: string };
    onBackToReading: () => void;
    onChooseTurn: (id: string, turn: number) => void;
  },
) {
  const {
    mockState,
    worktreeFilter,
    bountyFilter,
    sessionFilter,
    turnFilter,
    refreshTick = 0,
    onClearFilter,
    onChooseTurn,
    onJumpToManage,
    onOpenBountyDiff,
    onJumpToMatter,
  } = props;

  const locale = useLocale();
  const isZh = locale === "zh-CN";
  const tx = useCallback(
    (k: string, params?: Record<string, string | number>) => t(k, params, locale),
    [locale],
  );
  const citation = props.reading;

  // Shared left-rail and view state (never discarded when toggling Diagnostics or tabs)
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [app, setApp] = useState("");
  const [system, setSystem] = useState(false);
  const [offset, setOffset] = useState(0);
  const [results, setResults] = useState<Results | null>(null);
  const [selected, setSelected] = useState(sessionFilter ?? "");
  const [turn, setTurn] = useState(turnFilter ?? 1);
  const [thread, setThread] = useState<Thread | null>(null);
  const [linkTurn, setLinkTurn] = useState<number | null>(null);
  const [reloadThread, setReloadThread] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState<NoticeState | null>(null);
  const [missing, setMissing] = useState(false);
  const [threadError, setThreadError] = useState(false);

  // Inline telemetry & diagnostics state
  const [showDiagnostics, setShowDiagnostics] = useState(Boolean(props.diagnose));
  useEffect(() => setShowDiagnostics(Boolean(props.diagnose)), [props.diagnose, props.sessionFilter]);
  const [activeTab, setActiveTab] = useState<SessionDetailTab>("timeline");
  const [focusedTurn, setFocusedTurn] = useState<{
    sessionId: string;
    turnIndex: number;
    seq: number;
  } | null>(null);
  const [activeToolFilter, setActiveToolFilter] = useState<string | null>(null);
  const [showAllTools, setShowAllTools] = useState(false);
  const [inspectorStack, setInspectorStack] = useState<InspectorPayload[]>([]);

  const queryOpts = useMemo(
    () => ({
      includeSystem: true,
      mockState,
      worktree: worktreeFilter,
      bounty: bountyFilter,
      session: sessionFilter,
    }),
    [mockState, worktreeFilter, bountyFilter, sessionFilter],
  );
  const [snapshot, setSnapshot] = useState<SnapshotResponse | null>(() => getCachedSnapshot(queryOpts));
  const [detail, setDetail] = useState<SessionDetailResponse | null>(null);

  const reader = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const mountedRef = useRef(true);
  const snapshotSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const focusTitle = useRef<HTMLHeadingElement>(null);
  const { bySession, replayLinks } = useSessionLinks(props.mockState, refresh, reloadThread);
  const [, setFocusedHit] = useState("");
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (sessionFilter !== undefined) {
      setSelected(sessionFilter ?? "");
    }
    if (turnFilter !== undefined && turnFilter !== null) {
      setTurn(turnFilter);
    } else if (turnFilter === null) {
      setTurn(1);
    }
  }, [sessionFilter, turnFilter]);

  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(query.trim()), 220);
    return () => window.clearTimeout(timer);
  }, [query]);

  // Load telemetry snapshot (powers status dots, diagnostics, tabs, drilldown filter, and .bh-session-picker)
  const loadSnapshot = useCallback(async () => {
    const seq = ++snapshotSeqRef.current;
    try {
      const res = await fetchSnapshot(undefined, queryOpts);
      if (!mountedRef.current || seq !== snapshotSeqRef.current) return;
      setSnapshot(res);
    } catch {
      // Snapshot is additive to archive; keep current state silently if unavailable.
    }
  }, [queryOpts]);

  useEffect(() => {
    void loadSnapshot();
  }, [loadSnapshot, refreshTick, refresh]);

  const nonProbeSessions = useMemo(
    () => (snapshot?.sessions ?? []).filter((s) => s.sessionKind !== "probe"),
    [snapshot],
  );

  const snapshotById = useMemo(() => {
    const map = new Map<string, SessionSummary>();
    for (const s of nonProbeSessions) {
      map.set(s.id, s);
    }
    return map;
  }, [nonProbeSessions]);

  const hasDrilldown = Boolean(
    (worktreeFilter && worktreeFilter.trim()) ||
      (bountyFilter && bountyFilter.trim()),
  );

  const visibleSnapshotSessions = useMemo(() => {
    const q = query.trim().toLowerCase();
    return nonProbeSessions.filter((s) => {
      if (
        (hasDrilldown || (sessionFilter && sessionFilter.trim())) &&
        !matchesDrilldownFilter(s, worktreeFilter, bountyFilter, sessionFilter)
      ) {
        return false;
      }
      if (q) {
        const hay = `${s.title} ${formatMultiFolderProject(s, isZh)} ${s.linkedCardId || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [nonProbeSessions, hasDrilldown, worktreeFilter, bountyFilter, sessionFilter, query, isZh]);

  // Load conversation archive list
  useEffect(() => {
    if (citation) return;
    const controller = new AbortController();
    const params = new URLSearchParams({
      q: search,
      app,
      system: system ? "1" : "0",
      offset: String(offset),
    });
    setLoading(true);
    service
      .get<Results>(endpoint + "?" + params, controller.signal, { cache: false })
      .then((r) => {
        if (controller.signal.aborted) return;
        setResults((old) => (offset && old ? { ...r, items: [...old.items, ...r.items] } : r));
        if (!offset && list.current) list.current.scrollTop = 0;
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setNotice({
          text: t("sessions.archive.listFailed", undefined, locale),
          tone: "error",
          retry: () => {
            setNotice(null);
            setRefresh((v) => v + 1);
          },
        });
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [search, app, offset, system, refresh, locale, Boolean(citation)]);

  // Unified rail items: filter by drilldown when worktree/bounty filter is active, otherwise show archive items
  const railItems = useMemo(() => {
    const archiveItems = results?.items ?? [];
    if (hasDrilldown) {
      const archiveById = new Map(archiveItems.map((c) => [c.id, c]));
      return visibleSnapshotSessions.map((s) => {
        const arch = archiveById.get(s.id);
        return {
          id: s.id,
          title: arch ? titleOf(arch, locale) : s.title,
          app: arch?.app || formatMultiFolderProject(s, isZh),
          updated: arch?.updated ?? 0,
          turns: arch?.turns ?? 1,
          summaries: arch?.summaries ?? 0,
          hit: arch?.hit ?? null,
          summary: s,
        };
      });
    }
    if (archiveItems.length > 0) {
      return archiveItems.map((row) => ({
        id: row.id,
        title: titleOf(row, locale),
        app: row.app,
        updated: row.updated,
        turns: row.turns,
        summaries: row.summaries ?? 0,
        hit: row.hit ?? null,
        summary: snapshotById.get(row.id) ?? null,
      }));
    }
    if (results && !results.ready && visibleSnapshotSessions.length > 0) {
      return visibleSnapshotSessions.map((s) => ({
        id: s.id,
        title: s.title,
        app: formatMultiFolderProject(s, isZh),
        updated: 0,
        turns: 1,
        summaries: 0,
        hit: null,
        summary: s,
      }));
    }
    return [];
  }, [results, hasDrilldown, visibleSnapshotSessions, snapshotById, locale, isZh]);

  const current = useMemo(() => {
    if (selected) {
      if (hasDrilldown && visibleSnapshotSessions.length > 0) {
        const match = visibleSnapshotSessions.find(
          (s) => s.id === selected || s.id.toLowerCase().includes(selected.toLowerCase()),
        );
        if (match) return match.id;
        return visibleSnapshotSessions[0].id;
      }
      return selected;
    }
    if (railItems.length > 0) return railItems[0].id;
    if (hasDrilldown || results !== null) return visibleSnapshotSessions[0]?.id ?? "";
    return "";
  }, [selected, hasDrilldown, visibleSnapshotSessions, railItems, results]);

  const selectedSummary = useMemo(
    () => (current ? snapshotById.get(current) ?? null : null),
    [current, snapshotById],
  );

  const currentRailItem = useMemo(
    () => railItems.find((item) => item.id === current) ?? null,
    [railItems, current],
  );

  const start = selected ? turn : currentRailItem?.hit || 1;

  // Load selected conversation thread from archive
  useEffect(() => {
    setThread((previous) =>
      previous && previous.item.id === current && previous.first === start ? previous : null,
    );
    setMissing(false);
    setThreadError(false);
    setLinkTurn(null);
    if (!current) return;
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
        if (!r.item) {
          setMissing(true);
        } else {
          if (sessionFilter === current && Boolean(r.item.system) !== system) {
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
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 404) {
          setMissing(true);
        } else {
          setThreadError(true);
        }
      });
    return () => controller.abort();
  }, [current, start, refresh, reloadThread, sessionFilter, system, citation?.ref, citation?.revision]);

  // Load telemetry detail ONLY when current session exists in snapshot (avoids 404 for archive-only sessions)
  useEffect(() => {
    setActiveToolFilter(null);
    setShowAllTools(false);
  }, [current]);

  useEffect(() => {
    if (!current || !selectedSummary) {
      setDetail(null);
      return;
    }
    const cached = getCachedSessionDetail(current, mockState);
    if (cached) setDetail(cached);

    let cancelled = false;
    const seq = ++detailSeqRef.current;
    fetchSessionDetail(current, undefined, mockState)
      .then((res) => {
        if (!cancelled && mountedRef.current && seq === detailSeqRef.current) {
          setDetail(res);
        }
      })
      .catch(() => {
        if (!cancelled && mountedRef.current && seq === detailSeqRef.current && !cached) {
          setDetail(null);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [current, selectedSummary, mockState, refreshTick, refresh]);

  const activeDetail = detail && detail.id === current ? detail : null;

  // Keep focusedTurn aligned with turnFilter/start without discarding it on tab switch
  useEffect(() => {
    if (!current) return;
    if (turnFilter && turnFilter > 0) {
      setFocusedTurn({ sessionId: current, turnIndex: turnFilter, seq: Date.now() });
    }
  }, [current, turnFilter]);

  const isMultiAgent = useMemo(() => {
    if (!activeDetail) return false;
    return (
      (activeDetail.roster?.length ?? 0) > 1 ||
      activeDetail.mode === "swarm" ||
      activeDetail.mode === "subagent"
    );
  }, [activeDetail]);

  useEffect(() => {
    if (activeDetail && !isMultiAgent && activeTab === "swarm") {
      setActiveTab("timeline");
    }
  }, [activeDetail, isMultiAgent, activeTab]);

  const inspectFile = useCallback(
    (relPath: string, fullPath?: string) => {
      const resolvedPath =
        fullPath ||
        activeDetail?.filesModified?.find((f) => f.relPath === relPath)?.fullPath ||
        activeDetail?.deliverables?.find((d) => d.relPath === relPath)?.fullPath ||
        activeDetail?.filesRead?.find((r) => r.relPath === relPath)?.fullPath ||
        relPath;
      const cleanTitle =
        resolvedPath.includes("/.gemini/") && resolvedPath.includes("/brain/")
          ? resolvedPath.split("/").pop() || relPath
          : relPath;
      setInspectorStack([
        {
          id: `file:${resolvedPath}`,
          title: cleanTitle,
          subtitle: activeDetail?.workspaceLabel || "",
          path: resolvedPath,
          fileUrl: resolvedPath.startsWith("/") ? `file://${resolvedPath}` : "",
        },
      ]);
    },
    [activeDetail],
  );

  const inspectSkillOrConfig = useCallback(
    (name: string, explicitPath?: string, scopeLabel?: string, reason?: string) => {
      const aw = activeDetail?.awakened?.find((a) => a.name === name);
      const eq = activeDetail?.equipment?.find((e) => e.name === name);
      const effPath = explicitPath || aw?.path || eq?.filePath || "";
      setInspectorStack([
        {
          id: `cfg:${name}`,
          title: shortRuleLabel(name, effPath),
          subtitle: scopeLabel || aw?.scopeLabel || "",
          path: effPath,
          preview: aw?.excerpt || reason || "",
          fileUrl: effPath.startsWith("/") ? `file://${effPath}` : "",
          actionManageIntent: { search: name },
        },
      ]);
    },
    [activeDetail],
  );

  const footprint = useMemo(() => {
    if (!activeDetail) {
      return { models: [], rules: [], skills: [], tools: [] };
    }
    const models =
      activeDetail.modelUsage && activeDetail.modelUsage.length > 0
        ? activeDetail.modelUsage
        : (activeDetail.modelsUsed && activeDetail.modelsUsed.length > 0
            ? activeDetail.modelsUsed
            : [activeDetail.primaryModel]
          )
            .filter(Boolean)
            .map((m) => ({ model: m, steps: 0 }));

    const rules = (activeDetail.awakened ?? [])
      .filter((a) => a.triggerKind === "auto_injected" || a.scopeLabel.toUpperCase().includes("RULE"))
      .map((a) => ({
        id: a.id,
        name: a.name,
        displayName: shortRuleLabel(a.name, a.path),
        path: a.path,
        scopeLabel: a.scopeLabel,
        reason: a.reason,
      }));

    const skills = (activeDetail.awakened ?? [])
      .filter((a) => a.triggerKind === "invoked")
      .map((a) => ({
        id: a.id,
        name: a.name,
        path: a.path,
        scopeLabel: a.scopeLabel,
        reason: a.reason,
      }));

    let tools = activeDetail.toolUsage ?? [];
    if (tools.length === 0 && activeDetail.oscilloscope?.steps) {
      const counts = new Map<string, number>();
      for (const st of activeDetail.oscilloscope.steps) {
        for (const tn of st.toolNames ?? []) {
          counts.set(tn, (counts.get(tn) ?? 0) + 1);
        }
      }
      tools = Array.from(counts.entries())
        .map(([name, count]) => ({ name, count }))
        .sort((a, b) => b.count - a.count);
    }

    return { models, rules, skills, tools };
  }, [activeDetail]);

  const filesReadList = useMemo<ReadFileItem[]>(
    () => activeDetail?.filesRead ?? [],
    [activeDetail],
  );
  const repoReadRows = useMemo(
    () => filesReadList.filter((r) => !r.isArtifact),
    [filesReadList],
  );
  const artReadRows = useMemo(
    () => filesReadList.filter((r) => r.isArtifact),
    [filesReadList],
  );

  const changedFilesCount = useMemo(() => {
    if (!activeDetail) return 0;
    const delivs = activeDetail.deliverables ?? [];
    if (delivs.length > 0) {
      const repoOnly = delivs.filter((d) => !d.isArtifact);
      return repoOnly.length > 0 ? repoOnly.length : delivs.length;
    }
    return activeDetail.filesModified?.length ?? 0;
  }, [activeDetail]);

  const activeConfigCount = useMemo(() => {
    if (!activeDetail) return 0;
    if (activeDetail.equipment && activeDetail.equipment.length > 0) {
      return activeDetail.equipment.filter(
        (eq) => eq.state === "anomaly" || eq.usedInRun || (eq.badge || "").toUpperCase() !== "IDLE",
      ).length;
    }
    return (activeDetail.awakened ?? []).filter((a) => a.triggerKind !== "dormant").length;
  }, [activeDetail]);

  const telemetryTurnByIndex = useMemo(() => {
    const map = new Map<number, NonNullable<SessionDetailResponse["turns"]>[number]>();
    for (const tr of activeDetail?.turns ?? []) {
      map.set(tr.turnIndex, tr);
    }
    return map;
  }, [activeDetail]);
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

  const tabItems = useMemo(() => {
    const turnCount = thread?.item.turns ?? activeDetail?.turns?.length ?? 0;
    const tabs: Array<[SessionDetailTab, string, number]> = [
      ["timeline", tx("sessions.tab.timeline"), turnCount],
      ["read", tx("sessions.tab.read"), repoReadRows.length || filesReadList.length],
      ["files", tx("sessions.tab.files"), changedFilesCount],
      ["config", tx("sessions.tab.config"), activeConfigCount],
    ];
    if (isMultiAgent) {
      tabs.push(["swarm", tx("sessions.tab.swarm"), activeDetail?.roster?.length ?? 0]);
    }
    return tabs;
  }, [
    thread?.item.turns,
    activeDetail?.turns?.length,
    activeDetail?.roster?.length,
    repoReadRows.length,
    filesReadList.length,
    changedFilesCount,
    activeConfigCount,
    isMultiAgent,
    tx,
  ]);

  const appPickerOptions = useMemo(
    () => [
      { value: "", label: tx("sessions.archive.all") },
      ...(results?.apps ?? []).map((name) => ({ value: name, label: name })),
    ],
    [results?.apps, tx],
  );

  const visibleTools = showAllTools ? footprint.tools : footprint.tools.slice(0, MAX_INLINE_TOOLS);
  const hiddenToolCount = Math.max(0, footprint.tools.length - MAX_INLINE_TOOLS);

  const rosterCount =
    activeDetail?.roster?.length ?? (selectedSummary ? selectedSummary.childCount + 1 : 1);
  const linkedBountyId = activeDetail?.linkedCardId || selectedSummary?.linkedCardId || "";
  const effectiveDurationSec =
    activeDetail?.oscilloscope?.durationSec ??
    activeDetail?.durationSec ??
    selectedSummary?.durationSec ??
    0;
  const alertVerdict = formatCompactAlertVerdict(activeDetail?.diagnosticVerdict, isZh);
  const verdictSeverity =
    (activeDetail?.anomalySeverity || selectedSummary?.anomalySeverity) === "danger"
      ? " is-error"
      : (activeDetail?.anomalySeverity || selectedSummary?.anomalySeverity) === "warn"
        ? " is-warn"
        : "";

  const sync = useCallback(async () => {
    setSyncing(true);
    try {
      const report = await service.post<{ updated: number; failures: string[] }>(endpoint + "/sync", {});
      if (report.failures.length) {
        setNotice({
          text: t("sessions.archive.partial", undefined, locale),
          tone: "error",
          retry: () => void sync(),
        });
      } else {
        setNotice({
          text: t("sessions.archive.synced", { n: report.updated }, locale),
          tone: "info",
        });
      }
      setOffset(0);
      setRefresh((v) => v + 1);
    } catch {
      setNotice({
        text: t("sessions.archive.syncFailed", undefined, locale),
        tone: "error",
        retry: () => void sync(),
      });
    } finally {
      setSyncing(false);
    }
  }, [locale]);

  function resetSelection(resetPage = true) {
    if (resetPage) setOffset(0);
    setSelected("");
    setTurn(1);
    if (sessionFilter) onClearFilter?.();
  }

  function open(id: string, index: number) {
    setSelected(id);
    setTurn(index);
    onChooseTurn(id, index);
    setNotice(null);
  }
  const headerTitle =
    (citation ? undefined : focusedTitle) ||
    activeDetail?.title ||
    (thread ? titleOf(thread.item, locale) : selectedSummary?.title || currentRailItem?.title || "");

  return (
    <section
      className="sw-shell tp-topology-shell mt-shell chat-shell chat-unified-shell"
      data-slot="sessions-workspace"
      aria-label={tx("common.nav.sessions")}
    >
      <aside className="sw-rail" aria-label={tx("sessions.rail.aria")}>
        <div className="sw-rail-controls">
          <div className="sw-search-wrap">
            <Search size={12} className="sw-search-icon" aria-hidden="true" />
            <input
              type="search"
              aria-label={tx("sessions.archive.search")}
              className="sw-search-input"
              placeholder={tx("sessions.rail.searchPlaceholder")}
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setFocusedHit("");
                resetSelection();
              }}
            />
            {query && (
              <button
                type="button"
                aria-label={tx("common.action.close")}
                className="sw-search-clear"
                onClick={() => {
                  setQuery("");
                  resetSelection();
                }}
              >
                <X size={12} aria-hidden="true" />
              </button>
            )}
          </div>

          <div className="chat-scope-row">
            <div className="chat-scope-pills" role="group" aria-label={tx("sessions.archive.title")}>
              {[false, true].map((value) => (
                <button
                  key={String(value)}
                  type="button"
                  aria-pressed={system === value}
                  className={`chat-scope-pill${value === system ? " is-active" : ""}`}
                  onClick={() => {
                    setSystem(value);
                    setApp("");
                    resetSelection();
                  }}
                >
                  {tx(value ? "sessions.archive.system" : "sessions.archive.personal")}
                </button>
              ))}
            </div>
            <TactilePicker
              value={app}
              options={appPickerOptions}
              onChange={(nextApp) => {
                setApp(nextApp);
                resetSelection();
              }}
              ariaLabel={tx("sessions.archive.all")}
              triggerClassName="chat-app-picker-btn"
              popoverClassName="sw-ws-popover"
              align="right"
            />
          </div>
          <select
            aria-hidden="true"
            tabIndex={-1}
            className="sr-only bh-session-picker"
            value={current}
            onChange={(e) => open(e.target.value, 1)}
          >
            {visibleSnapshotSessions.map((s) => (
              <option key={s.id} value={s.id}>
                {s.title}
              </option>
            ))}
          </select>
        </div>

        <div className="sw-rail-list" role="list" ref={list}>
          {results?.ready === false && (
            <div className="chat-rail-empty-cta">
              <button type="button" className="mt-btn" onClick={() => void sync()} disabled={syncing}>
                {tx("sessions.archive.empty")}
              </button>
            </div>
          )}

          {railItems.map((row) => {
            const isSel = row.id === current;
            const s = row.summary;
            const live = s ? isRunningStatus(s.status) : false;
            const anomCount = s?.anomalyCount ?? 0;
            const dotTone = live
              ? " is-running"
              : s?.anomalySeverity === "danger"
                ? " is-error"
                : s?.anomalySeverity === "warn"
                  ? " is-warn"
                  : "";
            const subLeft = s ? formatMultiFolderProject(s, isZh) : row.app;
            const subRight = s
              ? formatDurationCompact(s.durationSec)
              : row.updated
                ? new Date(row.updated * 1000).toLocaleDateString(locale, {
                    month: "short",
                    day: "numeric",
                  })
                : countOf(
                    {
                      id: row.id,
                      title: row.title,
                      app: row.app,
                      updated: row.updated,
                      turns: row.turns,
                      summaries: row.summaries,
                    },
                    locale,
                  );

            return (
              <button
                key={row.id}
                type="button"
                data-chat={row.id}
                data-session-item={row.id}
                aria-current={isSel ? "true" : undefined}
                className={`sw-rail-item mt-dot-row${isSel ? " is-selected" : ""}`}
                onClick={() => open(row.id, row.hit || 1)}
              >
                <span className="sw-rail-row-top">
                  <span className="sw-rail-title-wrap">
                    <span className={`sw-status-dot${dotTone}`} aria-hidden="true" />
                    <span className="sw-rail-title">{row.title}</span>
                  </span>
                  {anomCount > 0 && (
                    <span
                      data-session-anomalies={anomCount}
                      className={`sw-rail-anom-badge${s?.anomalySeverity === "warn" ? " is-warn" : ""}`}
                    >
                      {anomCount}
                    </span>
                  )}
                </span>
                <span className="sw-rail-row-sub">
                  <span className="sw-rail-project">
                    {subLeft}
                    {bySession.has(row.id) && (
                      <Link2 size={11} aria-label={tx("common.nav.matters")} />
                    )}
                  </span>
                  <span className="sw-rail-dur">{subRight}</span>
                </span>
              </button>
            );
          })}

          {!loading && railItems.length === 0 && (
            <div className="chat-rail-status">{tx("sessions.archive.none")}</div>
          )}

          {!hasDrilldown && results && results.items.length < results.total && (
            <div className="chat-rail-more">
              <button
                type="button"
                disabled={loading}
                className="mt-btn"
                onClick={() => setOffset(results.items.length)}
              >
                {tx("sessions.archive.more")}
              </button>
            </div>
          )}
        </div>
      </aside>

      <div className="sw-canvas mt-workspace" ref={reader}>
        <div data-slot="session-board" className="session-board mt-detail-canvas">
          {hasDrilldown && (
            <div className="ws-action-bar-anchor tp-ws-action-tray">
              <div data-slot="worktree-filter" className="ws-action-bar">
                <div className="bh-worktree-filter-meta">
                  <span>{bountyFilter || worktreeFilter || sessionFilter}</span>
                  <span className="bh-worktree-filter-count">
                    {tx(
                      visibleSnapshotSessions.length === 1
                        ? "sessions.filter.one"
                        : "sessions.filter.many",
                      { count: visibleSnapshotSessions.length },
                    )}
                  </span>
                </div>
                {onClearFilter && (
                  <button
                    type="button"
                    data-action="clear-worktree-filter"
                    className="bh-keycap-quiet"
                    onClick={onClearFilter}
                  >
                    {tx("common.action.close")}
                  </button>
                )}
              </div>
            </div>
          )}

          {current ? (
            <>
              <header className="sw-head">
                <div className="sw-overline-row">
                  <div className="sw-overline">
                    <span>
                      {selectedSummary
                        ? formatMultiFolderProject(activeDetail ?? selectedSummary, isZh)
                        : thread?.item.app || currentRailItem?.app || ""}
                    </span>
                    {effectiveDurationSec > 0 ? (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>{formatDurationShort(effectiveDurationSec)}</span>
                      </>
                    ) : thread ? (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>{countOf(thread.item, locale)}</span>
                      </>
                    ) : null}
                    {isMultiAgent && (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>{isZh ? `${rosterCount} 成员` : `${rosterCount} agents`}</span>
                      </>
                    )}
                    {activeDetail?.tokenBudget && (
                      <>
                        <span className="sw-overline-sep">·</span>
                        <span>
                          {`${formatTokens(activeDetail.tokenBudget.totalTokens)} / 40k (${activeDetail.tokenBudget.totalPct.toFixed(1)}%)`}
                        </span>
                      </>
                    )}
                  </div>

                  <div className="sw-head-actions">
                    {citation && (
                      <button
                        type="button"
                        className="mt-btn mt-btn-quiet"
                        onClick={props.onBackToReading}
                      >
                        <ChevronLeft size={14} aria-hidden="true" />
                        <span>{isZh ? "返回近期工作" : "Back to recent work"}</span>
                      </button>
                    )}
                    <button
                      type="button"
                      data-action="toggle-session-diagnostics"
                      aria-pressed={showDiagnostics}
                      aria-expanded={showDiagnostics}
                      className={`chat-diag-btn${showDiagnostics ? " is-active" : ""}`}
                      onClick={() => setShowDiagnostics((v) => !v)}
                    >
                      <span>{tx("sessions.archive.diagnostics")}</span>
                    </button>
                    {linkedBountyId && onOpenBountyDiff && (
                      <button
                        type="button"
                        data-action="jump-bounty-task"
                        className="bh-keycap-quiet"
                        onClick={() => onOpenBountyDiff(linkedBountyId)}
                      >
                        <span>{tx("sessions.overline.openTask")}</span>
                        <ExternalLink size={11} className="icon-shrink" aria-hidden="true" />
                      </button>
                    )}
                    <button
                      type="button"
                      data-action="refresh-sessions"
                      disabled={syncing}
                      aria-label={tx("sessions.archive.sync")}
                      title={tx("sessions.archive.sync")}
                      className="sw-icon-btn"
                      onClick={() => void sync()}
                    >
                      <RefreshCw size={13} className={syncing ? "is-spinning" : ""} aria-hidden="true" />
                    </button>
                  </div>
                </div>

                {headerTitle && (
                  <h1 tabIndex={-1} ref={focusTitle} className="sw-title mt-hero-title">
                    {headerTitle}
                  </h1>
                )}

                {thread?.context && (
                  <div className="chat-origin">
                    <span>{thread.context.map((c) => c.title[locale]).join(" · ")}</span>
                    {thread.anchor !== thread.first && thread.anchor != null && (
                      <button
                        type="button"
                        className="mt-btn mt-btn-quiet"
                        onClick={() => open(thread.item.id, thread.anchor!)}
                      >
                        {isZh ? "回到引用的第 " + thread.anchor + " 轮" : "Return to cited turn " + thread.anchor}
                      </button>
                    )}
                  </div>
                )}

                {!!thread?.malformed && (
                  <p role="status">
                    {isZh ? "部分原始记录无法解析。" : "Some original records could not be parsed."}
                  </p>
                )}

                {alertVerdict && (
                  <div className={`sw-verdict-line${verdictSeverity}`} data-slot="diagnostic-verdict">
                    <span>{alertVerdict}</span>
                  </div>
                )}

                {(related.length > 0 || (thread && (replayLinks[thread.item.id]?.length ?? 0) > 0)) && (
                  <div className="chat-tools">
                    <div className="sw-matter-links">
                      {related.map((link) => (
                        <button
                          key={link.code + String(link.turn ?? "")}
                          type="button"
                          className="mt-btn"
                          title={link.copy?.displayTitle?.[locale] ?? link.displayTitle}
                          onClick={() => onJumpToMatter?.(link.code)}
                        >
                          <Link2 size={14} />
                          {focusedTitle
                            ? tx("sessions.archive.viewMatter")
                            : (link.copy?.displayTitle?.[locale] ?? link.displayTitle)}
                          {link.turn && thread && link.turn <= thread.item.turns
                            ? " · " +
                              tx(
                                thread.item.summaries
                                  ? "sessions.archive.summaryNumber"
                                  : "sessions.wake.turnLabel",
                                { turn: link.turn },
                              )
                            : ""}
                        </button>
                      ))}
                      {thread && <ReplayLinks citations={replayLinks[thread.item.id] ?? []} />}
                    </div>
                    {focusedTitle && thread?.item.title && thread.item.title !== focusedTitle && (
                      <details className="mt-original">
                        <summary>{tx("sessions.archive.sourceTitle")}</summary>
                        <p>{thread.item.title}</p>
                      </details>
                    )}
                  </div>
                )}
              </header>

              <nav className="sw-tabs-nav" role="tablist">
                {tabItems.map(([tabId, label, count]) => (
                  <button
                    key={tabId}
                    type="button"
                    role="tab"
                    data-session-tab={tabId}
                    aria-selected={activeTab === tabId}
                    className={`sw-tab-trigger${activeTab === tabId ? " is-active" : ""}`}
                    onClick={() => setActiveTab(tabId)}
                  >
                    <span>{label}</span>
                    <span className="sw-tab-count">{count}</span>
                  </button>
                ))}
              </nav>

              {showDiagnostics && (
                activeDetail ? (
                  <>
                    <section className="sw-footprint" data-slot="session-footprint">
                      <div className="sw-fp-row">
                        <span className="sw-fp-label">{tx("sessions.footprint.models")}</span>
                        <div className="sw-fp-items">
                          {footprint.models.map((m) => (
                            <span key={m.model} className="sw-tag-static">
                              <span>{m.model}</span>
                              {m.steps > 0 && <span className="sw-tag-cnt">{m.steps}</span>}
                            </span>
                          ))}
                        </div>
                      </div>

                      <div className="sw-fp-row">
                        <span className="sw-fp-label">{tx("sessions.footprint.rules")}</span>
                        <div className="sw-fp-items">
                          {footprint.rules.length > 0 ? (
                            footprint.rules.map((r) => (
                              <button
                                key={r.id}
                                type="button"
                                title={r.path}
                                className="sw-pill"
                                onClick={() =>
                                  inspectSkillOrConfig(r.name, r.path, r.scopeLabel, r.reason)
                                }
                              >
                                {r.displayName}
                              </button>
                            ))
                          ) : (
                            <span className="sw-fp-none">—</span>
                          )}
                        </div>
                      </div>

                      <div className="sw-fp-row">
                        <span className="sw-fp-label">{tx("sessions.footprint.skills")}</span>
                        <div className="sw-fp-items">
                          {footprint.skills.length > 0 ? (
                            footprint.skills.map((sk) => (
                              <button
                                key={sk.id}
                                type="button"
                                title={sk.path}
                                className="sw-pill is-skill"
                                onClick={() =>
                                  inspectSkillOrConfig(sk.name, sk.path, sk.scopeLabel, sk.reason)
                                }
                              >
                                {`◆ ${sk.name}`}
                              </button>
                            ))
                          ) : (
                            <span className="sw-fp-none">—</span>
                          )}
                        </div>
                      </div>

                      <div className="sw-fp-row">
                        <span className="sw-fp-label">{tx("sessions.footprint.tools")}</span>
                        <div className="sw-fp-items">
                          {visibleTools.length > 0 ? (
                            <>
                              {visibleTools.map((tl) => {
                                const isAct = activeToolFilter === tl.name;
                                return (
                                  <button
                                    key={tl.name}
                                    type="button"
                                    aria-pressed={isAct}
                                    className={`sw-pill${isAct ? " is-active" : ""}`}
                                    onClick={() =>
                                      setActiveToolFilter((cur) => (cur === tl.name ? null : tl.name))
                                    }
                                  >
                                    <span>{tl.name}</span>
                                    <span className="sw-tag-cnt">{tl.count}</span>
                                  </button>
                                );
                              })}
                              {hiddenToolCount > 0 && (
                                <button
                                  type="button"
                                  className="sw-pill is-quiet"
                                  onClick={() => setShowAllTools((v) => !v)}
                                >
                                  {showAllTools
                                    ? tx("sessions.footprint.collapse")
                                    : tx("sessions.footprint.more", { count: hiddenToolCount })}
                                </button>
                              )}
                            </>
                          ) : (
                            <span className="sw-fp-none">—</span>
                          )}
                        </div>
                      </div>
                    </section>

                    <RunCardiogramModule
                      detail={activeDetail}
                      focusedTurn={focusedTurn}
                      activeToolFilter={activeToolFilter}
                      onClearToolFilter={() => setActiveToolFilter(null)}
                      onInspectFile={inspectFile}
                      onInspectSkill={(sk) => inspectSkillOrConfig(sk)}
                    />
                  </>
                ) : (
                  <p className="sw-empty" role="status">
                    {tx("sessions.archive.noDiagnostics")}
                  </p>
                )
              )}

              {activeTab === "timeline" && (
                <div className="sw-section-list" data-slot="session-turns-list">
                  {threadError ? (
                    <div className="mt-calm-empty" role="alert" data-slot="thread-error-state">
                      <p>{tx("sessions.archive.threadFailed")}</p>
                      <button
                        type="button"
                        className="mt-btn"
                        data-action="retry-thread-load"
                        onClick={() => setReloadThread((v) => v + 1)}
                      >
                        {tx("sessions.archive.retry")}
                      </button>
                    </div>
                  ) : missing && citation ? (
                    <div className="mt-calm-empty" role="alert" data-slot="thread-missing-state">
                      <p>
                        {isZh
                          ? "原会话已变化或无法读取，无法确认这条引用。"
                          : "The original conversation changed or is unavailable. This citation could not be verified."}
                      </p>
                      <button type="button" className="mt-btn" onClick={props.onBackToReading}>
                        {isZh ? "返回近期工作" : "Back to recent work"}
                      </button>
                    </div>
                  ) : missing && !activeDetail?.turns?.length ? (
                    <div className="mt-calm-empty" data-slot="thread-missing-state">
                      <p>{tx("sessions.archive.lost")}</p>
                      <button
                        type="button"
                        className="mt-btn"
                        onClick={() => setShowDiagnostics(true)}
                      >
                        {tx("sessions.archive.diagnostics")}
                      </button>
                    </div>
                  ) : thread ? (
                    <>
                      {!!thread.item.partial && <p role="status">{tx("sessions.archive.noteOnly")}</p>}
                      {!!thread.item.summaries && (
                        <p role="status">{tx("sessions.archive.summaryOnly")}</p>
                      )}
                      {start > thread.item.turns && <p role="status">{tx("matters.drawer.noTurn")}</p>}
                      {thread.first > 1 && (
                        <button
                          type="button"
                          className="mt-btn"
                          onClick={() => open(thread.item.id, Math.max(1, thread.first - 20))}
                        >
                          <ChevronLeft size={16} />
                          {tx("sessions.archive.previous")}
                        </button>
                      )}
                      {turns.map(([index, messages]) => {
                        const telTurn = telemetryTurnByIndex.get(index);
                        const turnTools = telTurn?.toolUsage ?? [];
                        const matchesTool =
                          !activeToolFilter ||
                          turnTools.some((tu) => tu.name === activeToolFilter);
                        const turnReads = telTurn?.filesRead?.length ?? 0;
                        const turnWrites = telTurn?.filesModified?.length ?? 0;
                        const isFocused =
                          focusedTurn?.sessionId === thread.item.id &&
                          focusedTurn?.turnIndex === index;

                        return (
                          <article
                            key={thread.item.id + ":" + index}
                            className={`chat-turn chat-turn-card${isFocused ? " is-focused" : ""}${!matchesTool ? " is-dimmed" : ""}`}
                            data-turn-index={index}
                            data-cited={index === thread.anchor || undefined}
                            onClick={() =>
                              setFocusedTurn({
                                sessionId: thread.item.id,
                                turnIndex: index,
                                seq: Date.now(),
                              })
                            }
                          >
                            <div className="sw-turn-head mt-section-head">
                              <span className="sw-turn-title">
                                {index === thread.anchor && (
                                  <b className="chat-cited">{isZh ? "引用原文" : "Cited turn"}</b>
                                )}
                                <span className="sw-turn-idx">{`#${index}`}</span>
                                <span>
                                  {telTurn?.userPrompt ||
                                    messages.find((m) => m.role === "user")?.body.slice(0, 140) ||
                                    tx(
                                      thread.item.summaries
                                        ? "sessions.archive.summaryNumber"
                                        : "sessions.wake.turnLabel",
                                      { turn: index },
                                    )}
                                </span>
                              </span>
                              <span className="sw-turn-head-right">
                                {messages[0]?.stamp && Number.isFinite(Date.parse(messages[0].stamp)) && (
                                  <time dateTime={messages[0].stamp} className="chat-turn-time">
                                    {new Date(messages[0].stamp).toLocaleString(locale, {
                                      month: "short",
                                      day: "numeric",
                                      hour: "2-digit",
                                      minute: "2-digit",
                                      hourCycle: "h23",
                                    })}
                                  </time>
                                )}
                                <button
                                  type="button"
                                  data-action="attach-turn-matter"
                                  className={`sw-turn-matter-trigger${index === linkTurn ? " is-open" : ""}`}
                                  aria-expanded={index === linkTurn}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setLinkTurn(index === linkTurn ? null : index);
                                  }}
                                >
                                  {tx("sessions.archive.attach")}
                                </button>
                                {telTurn && (
                                  <span className="sw-turn-meta">
                                    {formatDurationShort(telTurn.durationSec)}
                                  </span>
                                )}
                              </span>
                            </div>

                            {telTurn &&
                              (telTurn.triggeredSkills.length > 0 ||
                                turnTools.length > 0 ||
                                turnReads > 0 ||
                                turnWrites > 0) && (
                                <div className="sw-turn-chips">
                                  {telTurn.triggeredSkills.map((sk) => (
                                    <span key={sk.id} className="sw-mini-tag is-strong">
                                      {`◆ ${sk.name}`}
                                    </span>
                                  ))}
                                  {turnTools.slice(0, 4).map((tu) => (
                                    <span
                                      key={tu.name}
                                      className={`sw-mini-tag${activeToolFilter === tu.name ? " is-strong" : ""}`}
                                    >
                                      {tu.count > 1 ? `${tu.name} ×${tu.count}` : tu.name}
                                    </span>
                                  ))}
                                  {turnReads > 0 && (
                                    <span className="sw-mini-tag">
                                      {`${tx("sessions.osc.readTag")} ${turnReads}`}
                                    </span>
                                  )}
                                  {turnWrites > 0 && (
                                    <span className="sw-mini-tag">
                                      {`${tx("sessions.osc.editTag")} ${turnWrites}`}
                                    </span>
                                  )}
                                </div>
                              )}

                            {(telTurn?.errorSummaries ?? []).map((es, idx) => (
                              <div key={`${index}:err:${idx}`} className="sw-turn-err">
                                {`⊗ ${es}`}
                              </div>
                            ))}

                            {thread.item.system && !search ? (
                              <details
                                className="mt-original"
                                open={Boolean(selected && index === start) || undefined}
                              >
                                <summary>{tx("sessions.archive.original")}</summary>
                                {messages.map((msg, i) => (
                                  <MessageText key={i} message={msg} search={search} />
                                ))}
                              </details>
                            ) : (
                              messages.map((msg, i) => (
                                <MessageText key={i} message={msg} search={search} />
                              ))
                            )}

                            {index === linkTurn && (
                              <LinkTurn
                                id={thread.item.id}
                                turn={index}
                                stamp={messages[0]?.stamp || ""}
                                mockState={mockState}
                                onClose={() => setLinkTurn(null)}
                                onSave={() => {
                                  setNotice({
                                    text: tx("matters.notice.saved"),
                                    tone: "info",
                                  });
                                  setLinkTurn(null);
                                  setReloadThread((v) => v + 1);
                                }}
                              />
                            )}
                          </article>
                        );
                      })}
                      {thread.first + 20 <= thread.item.turns && (
                        <button
                          type="button"
                          className="mt-btn"
                          onClick={() => open(thread.item.id, thread.first + 20)}
                        >
                          {tx("sessions.archive.next")}
                          <ChevronRight size={16} />
                        </button>
                      )}
                    </>
                  ) : activeDetail?.turns && activeDetail.turns.length > 0 ? (
                    activeDetail.turns.map((tr) => (
                      <article
                        key={tr.id}
                        className={`chat-turn chat-turn-card${
                          focusedTurn?.sessionId === activeDetail.id &&
                          focusedTurn?.turnIndex === tr.turnIndex
                            ? " is-focused"
                            : ""
                        }`}
                        data-turn-index={tr.turnIndex}
                        onClick={() =>
                          setFocusedTurn({
                            sessionId: activeDetail.id,
                            turnIndex: tr.turnIndex,
                            seq: Date.now(),
                          })
                        }
                      >
                        <div className="sw-turn-head">
                          <span className="sw-turn-title">
                            <span className="sw-turn-idx">{`#${tr.turnIndex}`}</span>
                            <span>{tr.userPrompt || activeDetail.title}</span>
                          </span>
                          <span className="sw-turn-head-right">
                            <button
                              type="button"
                              data-action="attach-turn-matter"
                              className={`sw-turn-matter-trigger${tr.turnIndex === linkTurn ? " is-open" : ""}`}
                              aria-expanded={tr.turnIndex === linkTurn}
                              onClick={(e) => {
                                e.stopPropagation();
                                setLinkTurn(tr.turnIndex === linkTurn ? null : tr.turnIndex);
                              }}
                            >
                              {tx("sessions.archive.attach")}
                            </button>
                            <span className="sw-turn-meta">
                              {formatDurationShort(tr.durationSec)}
                            </span>
                          </span>
                        </div>
                        {tr.turnIndex === linkTurn && (
                          <LinkTurn
                            id={activeDetail.id}
                            turn={tr.turnIndex}
                            stamp=""
                            mockState={mockState}
                            onClose={() => setLinkTurn(null)}
                            onSave={() => {
                              setNotice({ text: tx("matters.notice.saved"), tone: "info" });
                              setLinkTurn(null);
                              setReloadThread((v) => v + 1);
                            }}
                          />
                        )}
                      </article>
                    ))
                  ) : (
                    <p className="sw-empty">{tx("sessions.loadingDetail")}</p>
                  )}
                </div>
              )}

              {activeTab === "read" && (
                <div className="dlv-list" data-slot="read-files-list">
                  {repoReadRows.length === 0 && artReadRows.length === 0 ? (
                    <div className="sw-empty">—</div>
                  ) : (
                    <>
                      {repoReadRows.map((row) => (
                        <button
                          key={row.fullPath || row.relPath}
                          type="button"
                          className="dlv-row"
                          onClick={() => inspectFile(row.relPath, row.fullPath)}
                        >
                          <span className="dlv-main">
                            <span className="dlv-path">{row.relPath}</span>
                          </span>
                          <span className="dlv-stats">
                            {row.turnIndices.length > 0 && (
                              <span className="dlv-actor">
                                {row.turnIndices
                                  .slice(0, 3)
                                  .map((ti) => `T${ti}`)
                                  .join(", ") +
                                  (row.turnIndices.length > 3
                                    ? ` +${row.turnIndices.length - 3}`
                                    : "")}
                              </span>
                            )}
                            <span>{`×${row.readCount}`}</span>
                          </span>
                        </button>
                      ))}
                      {artReadRows.length > 0 && (
                        <div className="dlv-artifact-group">
                          <div className="tp-inspector-label dlv-artifact-kicker">
                            {tx("sessions.artifactsHeading", { count: artReadRows.length })}
                          </div>
                          {artReadRows.map((row) => (
                            <button
                              key={row.fullPath || row.relPath}
                              type="button"
                              className="dlv-row"
                              onClick={() => inspectFile(row.relPath, row.fullPath)}
                            >
                              <span className="dlv-main">
                                <span className="dlv-path">{row.relPath}</span>
                                <span className="dlv-actor">{tx("sessions.artifactTag")}</span>
                              </span>
                              <span className="dlv-stats">
                                <span>{`×${row.readCount}`}</span>
                              </span>
                            </button>
                          ))}
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}

              {activeTab === "swarm" && isMultiAgent && activeDetail && (
                <div className="sw-section-list" data-slot="swarm-members-list">
                  {(activeDetail.roster ?? []).map((rm) => (
                    <div key={rm.id} className="sw-member-row">
                      <div className="sw-member-head">
                        <span className="sw-member-handle">
                          {`${rm.handle} · ${localizeRosterRole(rm.role, isZh)}`}
                        </span>
                        <span className="sw-member-meta">
                          {`${localizeRosterStatus(rm.status, isZh)} · ${rm.stepCount} · ${rm.model}`}
                        </span>
                      </div>
                      {rm.brief && <div className="sw-member-brief">{rm.brief}</div>}
                    </div>
                  ))}
                </div>
              )}

              {activeTab === "files" && activeDetail && (
                <DeliverablesBay
                  deliverables={activeDetail.deliverables}
                  filesModified={activeDetail.filesModified}
                  onInspectFile={inspectFile}
                />
              )}

              {activeTab === "config" && activeDetail && (
                <EquipmentLensBay
                  equipment={activeDetail.equipment}
                  awakened={activeDetail.awakened}
                  tokenBudget={activeDetail.tokenBudget}
                  onInspectConfig={(cfg) =>
                    inspectSkillOrConfig(cfg.name, cfg.path, cfg.scopeLabel, cfg.reason)
                  }
                />
              )}
            </>
          ) : (
            <div className="sw-empty">
              {tx(loading ? "common.status.loading" : "sessions.archive.none")}
            </div>
          )}
        </div>
      </div>

      <InspectorDrawer
        stack={inspectorStack}
        onClose={() => setInspectorStack([])}
        onBack={() => setInspectorStack((prev) => prev.slice(0, -1))}
        onPush={(p) => setInspectorStack((prev) => [...prev, p])}
        onJumpToSession={(sid) => {
          open(sid, 1);
          setInspectorStack([]);
        }}
        onJumpToWorkspaceSessions={() => {
          setInspectorStack([]);
        }}
        onJumpToManage={(intent) => {
          setInspectorStack([]);
          onJumpToManage(intent);
        }}
      />

      {notice && (
        <div
          className={`mt-notice chat-notice${notice.tone === "error" ? " is-error" : ""}`}
          role={notice.tone === "error" ? "alert" : "status"}
          data-slot="sessions-notice"
        >
          {notice.tone === "error" && <span className="chat-notice-dot" aria-hidden="true" />}
          <span className="chat-notice-text">{notice.text}</span>
          {notice.retry && (
            <button
              type="button"
              className="chat-retry-btn"
              data-action="retry-notice"
              onClick={notice.retry}
            >
              {tx("sessions.archive.retry")}
            </button>
          )}
          <button
            type="button"
            className="mt-circle-btn"
            aria-label={tx("common.action.dismissNotice")}
            onClick={() => setNotice(null)}
          >
            <X size={14} />
          </button>
        </div>
      )}
    </section>
  );
}
