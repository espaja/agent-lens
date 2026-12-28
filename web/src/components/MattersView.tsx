import "../i18n/registerMatters";
import { registerDictionary, t, useLocale, type Locale } from "../i18n/locale";
import { loadRouteChunk, notifyRouteSettled, useRouteChunkState } from "../routeRegistry";
import { consumeBootOrNavSync, getNavToken, hasUrlMockStateParam } from "../api/bootFetch";
import { MatterLearning } from "./MatterLearning";
import { MatterBrief, HistoryFilter } from "./MatterBrief";

registerDictionary(
  "matters-cross-route",
  {
    "intake.nav.openIntake": "Review practices",
    "sessions.archive.openSummary": "Open summary #{n}",
  },
  {
    "intake.nav.openIntake": "借鉴评估",
    "sessions.archive.openSummary": "查看第 {n} 条摘要",
  },
);
import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent,
  type DragEvent,
  type FormEvent,
} from "react";
import {
  BookOpen,
  ArrowRight,
  ArrowUp,
  Check,
  ChevronLeft,
  CornerUpLeft,
  ExternalLink,
  FileText,
  FolderGit2,
  GitBranch,
  History,
  Link2,
  PanelLeft,
  Pin,
  PinOff,
  Plus,
  RotateCcw,
  Scale,
  X,
} from "lucide-react";
import { localized, matterError as formatErrorMessage } from "../utils/matterCopy";
import { formatEpochDotTimeFast } from "../utils/timeLabels";
import { fetchFilePreview } from "../api/client";
import {
  appendExternalChat,
  attachUnassignedTrace,
  claimMatterCandidates,
  deleteMatterPlaybook,
  discoverMatters,
  fetchMatterDetail,
  fetchMatterPlaybooks,
  fetchMatters,
  focusMatter,
  foldMatter,
  getCachedMatters,
  importMatters,
  mutateMatterLink,
  resolveMatter,
  saveMatterPlaybook,
  seedMatter,
  submitMatterNote,
  updateMatterReview,
  waitMatter,
} from "../api/mattersClient";
import type {
  BilingualPair,
  MatterAdaptiveBlock,
  MatterChecklistEntry,
  MatterDecisionOption,
  MatterDetailResponse,
  MatterDiscoverResponse,
  MatterImportPreview,
  MatterLinkDirection,
  MatterLinkItem,
  MatterLinkRelation,
  MatterOutcome,
  MatterPlaybookItem,
  MatterProfileItem,
  MattersListResponse,
  MatterSourceItem,
  MattersSummary,
  MatterTraceItem,
} from "../types/matters";

export interface MattersViewProps {
  mockState: string | null;
  initialMatterCode?: string | null;
  onClearInitialMatter?: () => void;
  onSelectMatter?: (code: string) => void;
  onOpenIntake?: () => void;
  onJumpToSessionTurn?: (sessionId: string, turnIndex?: number | null) => void;
}

type MattersRailTab = "active" | "unassigned" | "resolved";
type MattersWorkspaceMode = "briefing" | "map" | "learning" | "matter";
type InlineContextDrawer = "files" | "sessions" | "links" | "customize" | null;

type ParsedReferenceAction =
  | { kind: "session"; sessionId: string; turnIndex: number | null }
  | { kind: "url"; href: string };

const ALL_CATEGORIES = "__all__";
const UNCATEGORIZED_KEY = "__uncategorized__";
const CHECKLIST_STORAGE_KEY = "al-matter-checks-v1";

const EMPTY_SUMMARY: MattersSummary = {
  needsMeCount: 0,
  pinnedCount: 0,
  maxPinned: 4,
  activeCount: 0,
  ungroundedCount: 0,
  waitingCount: 0,
  proposedCount: 0,
  resolvedCount: 0,
  unassignedTraceCount: 0,
};

function readStoredChecks(): Record<string, boolean> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage?.getItem(CHECKLIST_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const out: Record<string, boolean> = {};
      for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
        if (typeof v === "boolean") out[k] = v;
      }
      return out;
    }
    return {};
  } catch (err) {
    if (typeof document !== "undefined") {
      document.documentElement.dataset.checklistStorageFallback =
        err instanceof Error ? err.name : "storage_unavailable";
    }
    return {};
  }
}

function pickPair(pair: BilingualPair | null | undefined, locale: Locale, fallback = ""): string {
  if (!pair) return fallback;
  return (pair[locale] || pair["zh-CN"] || pair.en || fallback).trim();
}

function formatEpochDotTime(epochSec: number, locale: Locale): string {
  return formatEpochDotTimeFast(epochSec, locale === "zh-CN");
}

function looksLikeTabularPayload(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("[{") || (trimmed.startsWith("{") && trimmed.includes('"matters"'))) {
    return true;
  }
  const lines = trimmed.split(/\r?\n/).filter((ln) => ln.trim().length > 0);
  if (lines.length < 2) return false;
  if (lines[0].includes("\t")) return true;
  const firstLow = lines[0].toLowerCase();
  return (
    lines[0].includes(",") &&
    (firstLow.includes("事项") ||
      firstLow.includes("title") ||
      firstLow.includes("seed_text") ||
      firstLow.includes("matter"))
  );
}

function parseReferenceAction(rawRef: string | null | undefined): ParsedReferenceAction | null {
  const trimmed = (rawRef || "").trim();
  if (!trimmed || trimmed.includes(";") || /\s/.test(trimmed)) return null;
  const sessionMatch = /^(?:session|conversation):\/\/([^#?\s]+)(?:#turn=(\d+))?$/i.exec(trimmed);
  if (sessionMatch) {
    let sid = sessionMatch[1].replace(/\/+$/, "");
    try {
      sid = decodeURIComponent(sid);
    } catch (err) {
      if (err instanceof URIError) sid = sessionMatch[1];
    }
    if (!sid) return null;
    const rawTurn = sessionMatch[2];
    const parsedTurn = rawTurn ? Number(rawTurn) : null;
    return {
      kind: "session",
      sessionId: sid,
      turnIndex: parsedTurn && Number.isFinite(parsedTurn) && parsedTurn > 0 ? parsedTurn : null,
    };
  }
  if (/^(?:https?|file):\/\/\S+$/i.test(trimmed)) {
    return { kind: "url", href: trimmed };
  }
  return null;
}

function isKeyTimelineTrace(tr: MatterTraceItem, latestProgressId: string | null): boolean {
  if (tr.kind === "intent" || tr.kind === "grounding" || tr.kind === "dead_end" || tr.kind === "blocker") {
    return true;
  }
  if (tr.kind === "progress" && latestProgressId && tr.id === latestProgressId) {
    return true;
  }
  return false;
}

function buildSourceKey(src: MatterSourceItem): string {
  return `${src.kind}|${src.path || ""}|${src.branch || ""}|${src.label}`;
}

function sourceStatusTone(status?: string): string {
  if (status === "unmerged" || status === "warn") return " is-warn";
  if (status === "merged" || status === "cleaned" || status === "done") return " is-ready";
  if (status === "missing") return " is-danger";
  return "";
}

function sectionFor(m: MatterProfileItem): MattersRailTab {
  if (m.statusGate === "resolved") return "resolved";
  return "active";
}

function categoryKey(m: MatterProfileItem): string {
  return (m.copy?.category?.["zh-CN"] || m.category || "").trim() || UNCATEGORIZED_KEY;
}

function deriveStatusDescriptor(
  m: MatterProfileItem,
  locale: Locale,
): { label: string; isAttention: boolean; isDone: boolean } {
  if (m.statusGate === "resolved") {
    if (m.outcome === "falsified") {
      return {
        label: t("matters.status.ruledOut", undefined, locale),
        isAttention: false,
        isDone: false,
      };
    }
    if (m.outcome === "dropped") {
      return {
        label: t("matters.status.archived", undefined, locale),
        isAttention: false,
        isDone: false,
      };
    }
    return {
      label: t("matters.status.completed", undefined, locale),
      isAttention: false,
      isDone: true,
    };
  }
  if (m.needsMeReason !== null) {
    return {
      label: t("matters.status.needsAttention", undefined, locale),
      isAttention: true,
      isDone: false,
    };
  }
  if (m.wakeCondition) {
    return {
      label: t("matters.status.waiting", undefined, locale),
      isAttention: false,
      isDone: false,
    };
  }
  if (m.statusGate === "proposed" || !m.isGrounded) {
    return {
      label: t("matters.status.suggested", undefined, locale),
      isAttention: false,
      isDone: false,
    };
  }
  return {
    label: t("matters.status.inProgress", undefined, locale),
    isAttention: false,
    isDone: false,
  };
}

function deriveRowSummaryBody(m: MatterProfileItem, locale: Locale): string {
  if (m.statusGate !== "resolved" && m.nextAction && (!m.wakeCondition || m.isWakeDue)) return m.nextAction;
  if (m.needsMeReason === "blocker" && m.latestBlockerSummary) {
    return m.latestBlockerSummary;
  }
  if (m.needsMeReason === "wake_due" && m.wakeCondition) {
    return `${t("matters.why.wakeDue", undefined, locale)}${m.wakeCondition}`;
  }
  if (m.wakeCondition) return m.wakeCondition;
  if (m.currentBrief) return m.currentBrief;
  if (m.doneWhen) return m.doneWhen;
  const lastDeadEnd = m.recentDeadEnds.length > 0 ? m.recentDeadEnds[m.recentDeadEnds.length - 1] : null;
  if (lastDeadEnd) return `${t("matters.deadEnd.prefix", undefined, locale)} ${lastDeadEnd.summary}`;
  return "";
}

function splitTraceHeadlineAndBody(rawSummary: string): { headline: string; body: string } {
  const cleaned = (rawSummary || "").trim();
  if (!cleaned) return { headline: "", body: "" };
  for (const sep of ["：", ": ", "；"]) {
    const idx = cleaned.indexOf(sep);
    if (idx >= 4 && idx <= 44 && idx + sep.length < cleaned.length) {
      return {
        headline: cleaned.slice(0, idx).trim(),
        body: cleaned.slice(idx + sep.length).trim(),
      };
    }
  }
  return { headline: cleaned, body: "" };
}

export const MattersView = memo(function MattersView({
  mockState,
  initialMatterCode,
  onClearInitialMatter,
  onSelectMatter,
  onOpenIntake,
  onJumpToSessionTurn,
}: MattersViewProps) {
  const locale = useLocale();
  const mountNavTokenRef = useRef<number>(getNavToken());
  const [bootSnapshot] = useState<MattersListResponse | null>(() =>
    !mockState && !hasUrlMockStateParam()
      ? consumeBootOrNavSync<MattersListResponse>("/api/matters", mountNavTokenRef.current)
      : null,
  );
  const [bootPlaybooks] = useState<{
    ok?: boolean;
    playbooks?: MatterPlaybookItem[];
    playbooksDir?: string;
  } | null>(() =>
    !mockState && !hasUrlMockStateParam()
      ? consumeBootOrNavSync<{
          ok?: boolean;
          playbooks?: MatterPlaybookItem[];
          playbooksDir?: string;
        }>("/api/matters/playbooks", mountNavTokenRef.current)
      : null,
  );
  const cached = bootSnapshot ?? getCachedMatters(mockState, true);
  const initialCodeTrimmed = (initialMatterCode || "").trim();

  const [snapshot, setSnapshot] = useState<MattersListResponse | null>(cached);
  const [loading, setLoading] = useState<boolean>(!cached);
  const [busy, setBusy] = useState<boolean>(false);
  const [notice, setNotice] = useState<{ isError?: boolean; text: string } | null>(null);

  const [activeTab, setActiveTab] = useState<MattersRailTab>("active");
  const initialLearning = !initialCodeTrimmed && new URLSearchParams(window.location.search).get("view") === "learning";
  const [practiceCode, setPracticeCode] = useState<string | null>(null);
  const composerRef = useRef<HTMLInputElement>(null);
  const [viewMode, setViewMode] = useState<MattersWorkspaceMode>(
    initialCodeTrimmed ? "matter" : initialLearning ? "learning" : "briefing",
  );
  const {
    Component: LazyMatterRelationsMap,
    error: mapChunkError,
    retry: retryMapChunk,
  } = useRouteChunkState(viewMode === "map" ? "matter-relations-map" : null);
  const {
    Component: LazyMatterGoalPanel,
    error: goalChunkError,
    retry: retryGoalChunk,
  } = useRouteChunkState(viewMode === "matter" ? "matter-goal-panel" : null);
  const [selectedCategory, setSelectedCategory] = useState<string>(ALL_CATEGORIES);

  const [railCollapsed, setRailCollapsed] = useState<boolean>(false);
  const [mobileDetailOpen, setMobileDetailOpen] = useState<boolean>(Boolean(initialCodeTrimmed) || initialLearning);
  const [inlineDrawer, setInlineDrawer] = useState<InlineContextDrawer>(null);

  // Unified Search / Create capsule state
  const [composerText, setComposerText] = useState<string>("");
  const [creatingNew, setCreatingNew] = useState<boolean>(false);
  const [newStep, setNewStep] = useState<string>("");
  const [createAsLearning, setCreateAsLearning] = useState<boolean>(false);
  const [createQueueMode, setCreateQueueMode] = useState<"active" | "proposed">("active");
  const [newDoneWhen, setNewDoneWhen] = useState<string>("");
  const [newSupportsCode, setNewSupportsCode] = useState<string>("");
  const [newPlaybookId, setNewPlaybookId] = useState<string>("builtin:jit-drill");
  const [dragOver, setDragOver] = useState<boolean>(false);
  const [pendingImport, setPendingImport] = useState<{
    content: string;
    sourceName: string;
    preview: MatterImportPreview;
  } | null>(null);

  const [playbooks, setPlaybooks] = useState<MatterPlaybookItem[]>(() =>
    bootPlaybooks?.ok ? bootPlaybooks.playbooks || [] : [],
  );
  const [playbooksDir, setPlaybooksDir] = useState<string>(() =>
    bootPlaybooks?.ok ? bootPlaybooks.playbooksDir || "" : "",
  );
  const [linkRelation, setLinkRelation] = useState<MatterLinkRelation>("prereq");
  const [linkTargetCode, setLinkTargetCode] = useState<string>("");
  const [reviewNote, setReviewNote] = useState<string>("");

  const [attachTargets, setAttachTargets] = useState<Record<string, string>>({});

  const [selectedCode, setSelectedCode] = useState<string | null>(initialCodeTrimmed || null);
  const [detail, setDetail] = useState<MatterDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [keyOnly, setKeyOnly] = useState<boolean>(true);

  const [checkedItems, setCheckedItems] = useState<Record<string, boolean>>(readStoredChecks);
  const [openPreviews, setOpenPreviews] = useState<Record<string, string>>({});
  const [previewBusyKey, setPreviewBusyKey] = useState<string | null>(null);

  const [discoverOpen, setDiscoverOpen] = useState<boolean>(false);
  const [discoverQuery, setDiscoverQuery] = useState<string>("");
  const [discoverBusy, setDiscoverBusy] = useState<boolean>(false);
  const [discoverData, setDiscoverData] = useState<MatterDiscoverResponse | null>(null);
  const [pickedSources, setPickedSources] = useState<Record<string, boolean>>({});
  const [pickedSessions, setPickedSessions] = useState<Record<string, boolean>>({});

  type DraftKey = "currentBrief" | "nextAction" | "doneWhen" | "resumePoint" | "category" | "projectGroup";
  const [edits, setEdits] = useState<Partial<Record<DraftKey, string>>>({});
  const edit = (key: DraftKey, value: string) => setEdits((previous) => ({ ...previous, [key]: value }));
  const [external, setExternal] = useState<boolean>(false);
  const [chat, setChat] = useState({ source: "", title: "", url: "", date: "" });

  // Single conversational bottom input
  const [noteInput, setNoteInput] = useState<string>("");

  const mountedRef = useRef(true);
  const listReqSeqRef = useRef(0);
  const detailReqSeqRef = useRef(0);
  const skipInitialListFetchRef = useRef(Boolean(bootSnapshot));
  const skipInitialPlaybooksFetchRef = useRef(Boolean(bootPlaybooks?.ok));
  const appliedInitialCodeRef = useRef<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const noteInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const toggleCheckItem = useCallback((id: string) => {
    setCheckedItems((prev) => {
      const next = { ...prev, [id]: !prev[id] };
      try {
        window.localStorage?.setItem(CHECKLIST_STORAGE_KEY, JSON.stringify(next));
      } catch (err) {
        document.documentElement.dataset.checklistStorageFallback =
          err instanceof Error ? err.name : "storage_unavailable";
      }
      return next;
    });
  }, []);

  const loadList = useCallback(async () => {
    const seq = ++listReqSeqRef.current;
    setLoading((prev) => prev && snapshot === null);
    try {
      const res = await fetchMatters(mockState, undefined, true);
      if (mountedRef.current && seq === listReqSeqRef.current) {
        setSnapshot(res);
        setLoading(false);
        notifyRouteSettled();
      }
    } catch (err) {
      if (mountedRef.current && seq === listReqSeqRef.current) {
        setLoading(false);
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    }
  }, [mockState, locale, snapshot]);

  useLayoutEffect(() => {
    if (skipInitialListFetchRef.current) {
      skipInitialListFetchRef.current = false;
      notifyRouteSettled();
      return;
    }
    void loadList();
  }, [mockState]); // eslint-disable-line react-hooks/exhaustive-deps

  const loadPlaybooks = useCallback(async () => {
    try {
      const res = await fetchMatterPlaybooks(mockState);
      if (mountedRef.current && res.ok) {
        setPlaybooks(res.playbooks || []);
        setPlaybooksDir(res.playbooksDir || "");
      }
    } catch (err) {
      if (mountedRef.current) {
        setPlaybooks([]);
        document.documentElement.dataset.playbooksLoadFallback =
          err instanceof Error ? err.name : "playbooks_unavailable";
      }
    }
  }, [mockState]);

  useLayoutEffect(() => {
    if (skipInitialPlaybooksFetchRef.current) {
      skipInitialPlaybooksFetchRef.current = false;
      return;
    }
    void loadPlaybooks();
  }, [loadPlaybooks]);

  const openDetail = useCallback(
    async (code: string, opts?: { fromUserClick?: boolean }) => {
      const cleaned = code.trim();
      if (!cleaned) return;
      setSelectedCode(cleaned);
      setViewMode("matter");
      void loadRouteChunk("matter-goal-panel").catch(() => undefined);
      setEdits({});
      setDetail((previous) => (previous?.matter.code === cleaned ? previous : null));
      setExternal(false);
      setChat({ source: "", title: "", url: "", date: "" });
      setNotice(null);
      if (opts?.fromUserClick) {
        setMobileDetailOpen(true);
        appliedInitialCodeRef.current = cleaned;
        onSelectMatter?.(cleaned);
      }
      setDetailLoading(true);
      setInlineDrawer(null);
      setKeyOnly(true);
      setOpenPreviews({});
      setDiscoverOpen(false);
      setDiscoverData(null);
      setNoteInput("");
      const seq = ++detailReqSeqRef.current;
      try {
        const res = await fetchMatterDetail(cleaned, mockState);
        if (mountedRef.current && seq === detailReqSeqRef.current) {
          setDetail(res);
          setEdits({});
          setDetailLoading(false);
        }
      } catch (err) {
        if (mountedRef.current && seq === detailReqSeqRef.current) {
          setDetailLoading(false);
          setNotice({ isError: true, text: formatErrorMessage(err, locale) });
        }
      }
    },
    [mockState, locale, onSelectMatter],
  );

  useEffect(() => {
    const target = (initialMatterCode || "").trim();
    if (!target) {
      if (appliedInitialCodeRef.current) setMobileDetailOpen(false);
      appliedInitialCodeRef.current = null;
      return;
    }
    if (appliedInitialCodeRef.current === target) return;
    appliedInitialCodeRef.current = target;
    setViewMode("matter");
    setMobileDetailOpen(true);
    void openDetail(target);
  }, [initialMatterCode, openDetail]);

  const applyMutationResult = useCallback(
    (res: { snapshot?: MattersListResponse; detail?: MatterDetailResponse }) => {
      listReqSeqRef.current += 1;
      if (res.snapshot) setSnapshot(res.snapshot);
      if (res.detail && res.detail.matter.code === selectedCode) {
        detailReqSeqRef.current += 1;
        setDetail(res.detail);
        setEdits({});
      }
    },
    [selectedCode],
  );

  const previewTabularImport = useCallback(
    async (rawContent: string, sourceName: string) => {
      setBusy(true);
      try {
        const res = await importMatters({
          content: rawContent,
          sourceName,
          dryRun: true,
        });
        if (mountedRef.current) {
          setPendingImport({
            content: rawContent,
            sourceName,
            preview: res.importResult,
          });
          setNotice(null);
        }
      } catch (err) {
        if (mountedRef.current) {
          setNotice({ isError: true, text: formatErrorMessage(err, locale) });
        }
      } finally {
        if (mountedRef.current) setBusy(false);
      }
    },
    [locale],
  );

  const handleConfirmImport = async () => {
    if (!pendingImport) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await importMatters({
        content: pendingImport.content,
        sourceName: pendingImport.sourceName,
        dryRun: false,
      });
      if (mountedRef.current) {
        applyMutationResult({ snapshot: res.snapshot });
        setPendingImport(null);
        setComposerText("");
        setCreatingNew(false);
        setNotice({
          text: t("matters.import.done", { n: res.importResult.importedCount }, locale),
        });
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleFilePicked = async (file: File | null | undefined) => {
    if (!file) return;
    const text = await file.text();
    await previewTabularImport(text, file.name);
  };

  const handleFileInputChange = (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    void handleFilePicked(file);
  };

  const handleComposerPaste = (e: ClipboardEvent<HTMLInputElement>) => {
    const raw = e.clipboardData?.getData("text/plain") || "";
    if (looksLikeTabularPayload(raw)) {
      e.preventDefault();
      void previewTabularImport(raw, "clipboard.tsv");
    }
  };

  const handleComposerDrop = (e: DragEvent<HTMLFormElement>) => {
    e.preventDefault();
    setDragOver(false);
    const file = e.dataTransfer?.files?.[0];
    if (file) {
      void handleFilePicked(file);
    }
  };

  const handleComposerSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmed = composerText.trim();
    if (!trimmed) return;
    if (looksLikeTabularPayload(trimmed)) {
      await previewTabularImport(trimmed, "clipboard.tsv");
      return;
    }
    const isQueuedLearning = createAsLearning && createQueueMode === "proposed";
    if (!newStep.trim() && !isQueuedLearning) {
      setCreatingNew(true);
      return;
    }
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const defaultCategory = createAsLearning
        ? t("matters.composer.defaultLearningCategory", undefined, locale)
        : selectedCategory !== ALL_CATEGORIES && selectedCategory !== UNCATEGORIZED_KEY
          ? selectedCategory
          : undefined;
      const res = await seedMatter({
        seedText: trimmed,
        nextAction: newStep.trim() || undefined,
        doneWhen: createAsLearning && newDoneWhen.trim() ? newDoneWhen.trim() : undefined,
        statusGate: createAsLearning ? createQueueMode : "active",
        isPinned: false,
        category: defaultCategory,
        learning: createAsLearning,
        playbookId: createAsLearning && newPlaybookId ? newPlaybookId : undefined,
        links:
          createAsLearning && newSupportsCode
            ? [{ targetCode: newSupportsCode, relation: "supports" }]
            : undefined,
      });
      if (mountedRef.current) {
        applyMutationResult(res);
        setComposerText("");
        setCreatingNew(false);
        setCreateAsLearning(false);
        setCreateQueueMode("active");
        setNewDoneWhen("");
        setNewSupportsCode("");
        setNotice(null);
        setNewStep("");
        setActiveTab("active");
        if (res.matter?.code) {
          if (createAsLearning && viewMode === "learning") {
            setPracticeCode(res.matter.code);
            setMobileDetailOpen(true);
          } else {
            void openDetail(res.matter.code, { fromUserClick: true });
          }
        }
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleSaveDefaultPlaybook = async (playbookId: string) => {
    if (!selectedCode) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await foldMatter(selectedCode, {
        playbookId: playbookId === "builtin:default" ? "" : playbookId,
      });
      if (mountedRef.current) {
        applyMutationResult(res);
        setNotice({ text: t("matters.playbook.savedDefault", undefined, locale) });
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleSaveCustomPlaybook = async (payload: {
    slug: string;
    title: string;
    summary?: string;
    prompt: string;
  }): Promise<MatterPlaybookItem | null> => {
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return null;
    }
    const res = await saveMatterPlaybook(payload);
    if (mountedRef.current && res.ok) {
      setPlaybooks(res.playbooks || []);
      setPlaybooksDir(res.playbooksDir || "");
      setNotice({ text: t("matters.notice.saved", undefined, locale) });
      return res.playbook || null;
    }
    return null;
  };

  const handleDeleteCustomPlaybook = async (slug: string) => {
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    const res = await deleteMatterPlaybook(slug);
    if (mountedRef.current && res.ok) {
      setPlaybooks(res.playbooks || []);
      setPlaybooksDir(res.playbooksDir || "");
    }
  };

  const handleAddLink = async (e: FormEvent) => {
    e.preventDefault();
    if (!selectedCode || !linkTargetCode) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await mutateMatterLink(selectedCode, {
        action: "add",
        targetCode: linkTargetCode,
        relation: linkRelation,
      });
      if (mountedRef.current) {
        applyMutationResult(res);
        setLinkTargetCode("");
        setNotice({ text: t("matters.notice.saved", undefined, locale) });
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleRemoveLink = async (
    targetCode: string,
    relation: MatterLinkRelation,
    direction: MatterLinkDirection,
  ) => {
    if (!selectedCode) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await mutateMatterLink(selectedCode, {
        action: "remove",
        targetCode,
        relation,
        direction,
      });
      if (mountedRef.current) {
        applyMutationResult(res);
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleReviewAction = async (
    code: string,
    action: "schedule" | "pass" | "miss" | "clear",
    note?: string,
  ) => {
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await updateMatterReview(code, {
        action,
        note: note?.trim() ? note.trim() : undefined,
      });
      if (mountedRef.current) {
        applyMutationResult({
          snapshot: res.snapshot,
          detail: selectedCode === code ? res.detail : undefined,
        });
        if (selectedCode === code && note) setReviewNote("");
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleFocusAction = async (code: string, action: "pin" | "unpin" | "promote" | "reopen") => {
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await focusMatter(code, { action });
      if (mountedRef.current) {
        applyMutationResult({
          snapshot: res.snapshot,
          detail: selectedCode === code ? res.detail : undefined,
        });
      }
    } catch (err) {
      if (mountedRef.current) setNotice({ isError: true, text: formatErrorMessage(err, locale) });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleQuickResolve = async (code: string, outcome: MatterOutcome) => {
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await resolveMatter(code, { outcome });
      if (mountedRef.current) {
        applyMutationResult({
          snapshot: res.snapshot,
          detail: selectedCode === code ? res.detail : undefined,
        });
      }
    } catch (err) {
      if (mountedRef.current) setNotice({ isError: true, text: formatErrorMessage(err, locale) });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleDecisionOption = async (code: string, opt: MatterDecisionOption) => {
    if (opt.action === "drop") {
      await handleQuickResolve(code, "dropped");
      return;
    }
    if (opt.action === "promote") {
      await handleFocusAction(code, "promote");
      return;
    }
    await handleFocusAction(code, "pin");
  };

  const handleClearWait = async (code: string) => {
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await waitMatter(code, { wakeCondition: "" });
      if (mountedRef.current) {
        applyMutationResult({
          snapshot: res.snapshot,
          detail: selectedCode === code ? res.detail : undefined,
        });
      }
    } catch (err) {
      if (mountedRef.current) setNotice({ isError: true, text: formatErrorMessage(err, locale) });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleAttachTrace = async (traceId: string, fallbackCode: string) => {
    const code = (attachTargets[traceId] || fallbackCode || "").trim();
    if (!code) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await attachUnassignedTrace({ traceId, code });
      if (mountedRef.current) {
        applyMutationResult({
          snapshot: res.snapshot,
          detail: selectedCode === code ? res.detail : undefined,
        });
      }
    } catch (err) {
      if (mountedRef.current) setNotice({ isError: true, text: formatErrorMessage(err, locale) });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleSaveCustomize = async (e: FormEvent) => {
    e.preventDefault();
    if (!selectedCode || !detail) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    if (!Object.keys(edits).length) {
      setInlineDrawer(null);
      return;
    }
    setBusy(true);
    try {
      const { currentBrief, ...fields } = edits;
      const res = await foldMatter(selectedCode, {
        ...fields,
        ...(currentBrief === undefined
          ? {}
          : { brief: currentBrief.trim(), clearBrief: !currentBrief.trim() }),
      });
      if (mountedRef.current) {
        applyMutationResult(res);
        setInlineDrawer(null);
        setNotice({ text: t("matters.notice.saved", undefined, locale) });
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleTogglePathPreview = async (key: string, filePath: string | null | undefined) => {
    if (key in openPreviews) {
      setOpenPreviews((prev) => {
        const copy = { ...prev };
        delete copy[key];
        return copy;
      });
      return;
    }
    if (!filePath) return;
    setPreviewBusyKey(key);
    try {
      const res = await fetchFilePreview(filePath, 90);
      if (mountedRef.current) {
        setOpenPreviews((prev) => ({
          ...prev,
          [key]: res.content || "",
        }));
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setPreviewBusyKey(null);
    }
  };

  const runDiscoveryScan = useCallback(
    async (rawQuery: string, curMatter: MatterProfileItem | null) => {
      const kw = rawQuery.trim();
      if (kw.length < 2) return;
      setDiscoverBusy(true);
      try {
        const res = await discoverMatters(kw, mockState);
        if (!mountedRef.current) return;
        setDiscoverData(res);

        const existingSourceKeys = new Set((curMatter?.sources || []).map((s) => buildSourceKey(s)));
        const existingSessionIds = new Set(
          (curMatter?.linkedSessions || []).map((s) => s.sessionId.toLowerCase()),
        );

        const nextSources: Record<string, boolean> = {};
        for (const b of res.branches) {
          const k = buildSourceKey(b);
          if (!existingSourceKeys.has(k)) nextSources[k] = false;
        }
        for (const d of res.docs) {
          const k = buildSourceKey(d);
          if (!existingSourceKeys.has(k)) nextSources[k] = false;
        }

        const nextSessions: Record<string, boolean> = {};
        for (const s of res.sessions) {
          if (!existingSessionIds.has(s.sessionId.toLowerCase())) {
            nextSessions[s.sessionId] = false;
          }
        }
        setPickedSources(nextSources);
        setPickedSessions(nextSessions);
      } catch (err) {
        if (mountedRef.current) {
          setNotice({ isError: true, text: formatErrorMessage(err, locale) });
        }
      } finally {
        if (mountedRef.current) setDiscoverBusy(false);
      }
    },
    [mockState, locale],
  );

  const handleToggleDiscoverPanel = () => {
    if (discoverOpen) {
      setDiscoverOpen(false);
      return;
    }
    const active = detail?.matter || null;
    const seedKw = (
      active?.projectGroup ||
      active?.scopeLabel ||
      active?.displayTitle.slice(0, 16) ||
      ""
    ).trim();
    setDiscoverOpen(true);
    setDiscoverQuery(seedKw);
    if (seedKw.length >= 2) {
      void runDiscoveryScan(seedKw, active);
    }
  };

  const handleClaimPicked = async () => {
    if (!selectedCode || !discoverData) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    const allCandSources = [...discoverData.branches, ...discoverData.docs];
    const chosenSources = allCandSources.filter((s) => pickedSources[buildSourceKey(s)]);
    const chosenSessions = discoverData.sessions
      .filter((s) => pickedSessions[s.sessionId])
      .map((s) => ({
        sessionId: s.sessionId,
        agent: s.agent,
        title: s.title,
        turnIndex: s.turnIndex,
      }));
    if (chosenSources.length === 0 && chosenSessions.length === 0) return;

    setBusy(true);
    try {
      const res = await claimMatterCandidates(selectedCode, {
        sources: chosenSources,
        sessions: chosenSessions,
      });
      if (mountedRef.current) {
        applyMutationResult(res);
        setDiscoverOpen(false);
        setDiscoverData(null);
      }
    } catch (err) {
      if (mountedRef.current) {
        setNotice({ isError: true, text: formatErrorMessage(err, locale) });
      }
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleNoteSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!selectedCode) return;
    const trimmed = noteInput.trim();
    if (!trimmed) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await submitMatterNote(selectedCode, { text: trimmed });
      if (mountedRef.current) {
        applyMutationResult(res);
        setNoteInput("");
      }
    } catch (err) {
      if (mountedRef.current) setNotice({ isError: true, text: formatErrorMessage(err, locale) });
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  useEffect(() => {
    if (viewMode !== "matter" || !detail || selectedCode !== detail.matter.code) return;
    setActiveTab(sectionFor(detail.matter));
  }, [viewMode, selectedCode, detail?.matter.code, detail?.matter.statusGate]);

  const summary = snapshot?.summary || EMPTY_SUMMARY;
  const allMatters = useMemo(
    () => (Array.isArray(snapshot?.matters) ? snapshot.matters : []).map((m) => localized(m, locale)),
    [snapshot, locale],
  );
  const unassignedTraces = snapshot?.unassignedTraces || [];
  const isTabularComposer = looksLikeTabularPayload(composerText);
  const needle = !creatingNew && !isTabularComposer ? composerText.trim().toLowerCase() : "";

  const matches = useMemo(() => {
    return allMatters.filter((m) => {
      if (!needle) return true;
      const srcText = (m.sources || []).map((s) => `${s.label} ${s.branch || ""}`).join(" ");
      const hay = [
        m.code,
        m.displayTitle,
        m.category || "",
        m.projectGroup || "",
        m.currentBrief || "",
        m.nextAction || "",
        m.seedText,
        ...Object.values(m.copy ?? {}).flatMap((pair) => Object.values(pair)),
        m.doneWhen || "",
        m.resumePoint || "",
        m.scopeLabel || "",
        m.wakeCondition || "",
        m.latestBlockerSummary || "",
        srcText,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(needle);
    });
  }, [allMatters, needle]);

  const categoryChips = useMemo(() => {
    const items = matches.filter((m) => sectionFor(m) === activeTab);
    const counts = new Map<string, number>();
    for (const m of items) {
      const key = categoryKey(m);
      counts.set(key, (counts.get(key) || 0) + 1);
    }
    if (selectedCategory !== ALL_CATEGORIES && !counts.has(selectedCategory)) {
      counts.set(selectedCategory, 0);
    }
    if (
      !counts.size ||
      (counts.size === 1 && counts.has(UNCATEGORIZED_KEY) && selectedCategory === ALL_CATEGORIES)
    ) {
      return [];
    }
    const chips = [
      { key: ALL_CATEGORIES, label: t("matters.category.all", undefined, locale), count: items.length },
    ];
    for (const [key, count] of counts) {
      const label = allMatters.find((m) => categoryKey(m) === key)?.category;
      chips.push({ key, count, label: label || t("matters.category.uncategorized", undefined, locale) });
    }
    return chips;
  }, [matches, activeTab, selectedCategory, allMatters, locale]);

  useEffect(() => {
    if (selectedCategory !== ALL_CATEGORIES && !allMatters.some((m) => categoryKey(m) === selectedCategory)) {
      setSelectedCategory(ALL_CATEGORIES);
    }
  }, [allMatters, selectedCategory]);

  const filteredMatters = useMemo(
    () => matches.filter((m) => selectedCategory === ALL_CATEGORIES || categoryKey(m) === selectedCategory),
    [matches, selectedCategory],
  );

  const { needsMeList, pinnedList, activeList, waitingList, proposedList, resolvedList, attachChoices } =
    useMemo(() => {
      const needsMe: MatterProfileItem[] = [];
      const pinned: MatterProfileItem[] = [];
      const active: MatterProfileItem[] = [];
      const waiting: MatterProfileItem[] = [];
      const proposed: MatterProfileItem[] = [];
      const resolved: MatterProfileItem[] = [];

      for (const m of filteredMatters) {
        if (m.statusGate === "resolved") {
          resolved.push(m);
          continue;
        }
        if (m.statusGate === "proposed") {
          proposed.push(m);
          continue;
        }
        if (m.needsMeReason !== null) {
          needsMe.push(m);
        } else if (m.wakeCondition && !m.isWakeDue) {
          waiting.push(m);
        } else if (m.isPinned) {
          pinned.push(m);
        } else {
          active.push(m);
        }
      }

      return {
        needsMeList: needsMe,
        pinnedList: pinned,
        activeList: active,
        waitingList: waiting,
        proposedList: proposed,
        resolvedList: resolved,
        attachChoices: allMatters.filter((m) => m.statusGate !== "resolved"),
      };
    }, [filteredMatters, allMatters]);

  // Assign each open matter one next action before limiting any list. A pinned
  // item due for review should not also displace another item in the briefing.
  const [briefingFilter, setBriefingFilter] = useState<"all" | "review" | "focus" | "decision" | "handoff">("all");
  const briefingGroups = useMemo(() => {
    const groups: Record<Exclude<typeof briefingFilter, "all">, MatterProfileItem[]> =
      { review: [], focus: [], decision: [], handoff: [] };
    for (const m of allMatters) {
      if (m.isReviewDue) groups.review.push(m);
      else if (m.statusGate === "resolved") continue;
      else if (m.needsMeReason) groups.focus.push(m);
      else if (m.statusGate === "proposed" || m.adaptiveBlock?.kind === "decision") groups.decision.push(m);
      else if (m.isPinned) groups.focus.push(m);
      else if (!m.wakeCondition || m.isWakeDue) groups.handoff.push(m);
    }
    groups.focus.sort((a,b) => Number(!!b.needsMeReason) - Number(!!a.needsMeReason));
    return groups;
  }, [allMatters]);

  const firstInView =
    activeTab === "resolved"
      ? resolvedList[0]
      : activeTab === "active"
        ? (needsMeList[0] ?? pinnedList[0] ?? activeList[0] ?? waitingList[0] ?? proposedList[0])
        : undefined;

  const hasDraft = Boolean(
    noteInput || Object.keys(edits).length || Object.values(chat).some(Boolean),
  );
  const selectionVisible = filteredMatters.some(
    (m) => m.code === selectedCode && sectionFor(m) === activeTab,
  );

  useEffect(() => {
    if (viewMode !== "matter") return;
    if (loading || busy || detailLoading || hasDraft || !firstInView || selectionVisible) return;
    if (initialMatterCode && !detail && selectedCode === initialMatterCode) return;
    if (
      detail &&
      sectionFor(detail.matter) !== activeTab &&
      initialMatterCode === detail.matter.code &&
      !needle &&
      selectedCategory === ALL_CATEGORIES
    ) {
      return;
    }
    if (initialMatterCode) onClearInitialMatter?.();
    void openDetail(firstInView.code);
  }, [
    viewMode,
    loading,
    busy,
    detailLoading,
    hasDraft,
    firstInView,
    selectionVisible,
    selectedCode,
    initialMatterCode,
    detail,
    activeTab,
    needle,
    selectedCategory,
    onClearInitialMatter,
    openDetail,
  ]);

  const pinQuotaFull = summary.pinnedCount >= summary.maxPinned;
  const hasAnyRecords = allMatters.length > 0 || unassignedTraces.length > 0;
  const showNewStepInput =
    Boolean(composerText.trim()) &&
    !pendingImport &&
    !isTabularComposer &&
    (creatingNew || matches.length === 0);

  const mapMatters = useMemo(() => {
    const base = showNewStepInput ? allMatters : matches;
    if (selectedCategory === ALL_CATEGORIES) return base;
    return base.filter((m) => categoryKey(m) === selectedCategory);
  }, [allMatters, matches, showNewStepInput, selectedCategory]);

  const renderDotRow = (m: MatterProfileItem) => {
    const statusDesc = deriveStatusDescriptor(m, locale);
    const bodyText = deriveRowSummaryBody(m, locale);
    const isSelected = viewMode === "matter" && selectedCode === m.code;
    return (
      <button
        key={m.id}
        type="button"
        className={`mt-dot-row${isSelected ? " is-selected" : ""}`}
        data-slot={m.isPinned ? "matter-pin-card" : "matter-row"}
        data-matter-code={m.code}
        data-action="inspect-matter"
        aria-current={isSelected ? "true" : undefined}
        disabled={busy}
        onClick={() => {
          if (selectedCode === m.code && detail?.matter.code === m.code) {
            setViewMode("matter");
            setMobileDetailOpen(true);
            appliedInitialCodeRef.current = m.code;
            onSelectMatter?.(m.code);
          } else {
            void openDetail(m.code, { fromUserClick: true });
          }
        }}
      >
        <span className="mt-dot-row-body">
          <span className="mt-dot-row-head">
            {(statusDesc.isAttention || m.isReviewDue) && (
              <span className="mt-attention-dot" aria-hidden="true" />
            )}
            <span className="mt-dot-row-title">{m.displayTitle}</span>
          </span>
          {bodyText && <span className="mt-dot-row-preview">{bodyText}</span>}
          {m.isReviewDue && (
            <span className="mt-row-why">
              {t("matters.badge.reviewDue", undefined, locale)}
              {m.reviewIntervalDays
                ? ` · ${t("matters.briefing.reviewInterval", { n: m.reviewIntervalDays }, locale)}`
                : ""}
            </span>
          )}
          {m.statusGate === "proposed" && m.ageDays >= 2 && (
            <span className="mt-row-why">{t("matters.badge.stale48h", undefined, locale)}</span>
          )}
          {m.needsMeReason === "wake_due" && m.nextAction && (
            <span className="mt-row-why">
              {t("matters.why.wakeDue", undefined, locale)}
              {m.wakeCondition}
            </span>
          )}
          {statusDesc.isAttention &&
            m.needsMeReason === "blocker" &&
            m.latestBlockerSummary &&
            bodyText !== m.latestBlockerSummary && (
              <span className="mt-row-why">{m.latestBlockerSummary}</span>
            )}
        </span>
      </button>
    );
  };

  const showDetail =
    viewMode === "matter" &&
    (selectionVisible ||
      hasDraft ||
      activeTab === "unassigned" ||
      (initialMatterCode === selectedCode && !needle && selectedCategory === ALL_CATEGORIES && detailLoading));

  const activeMatter = useMemo(
    () => (detail && showDetail ? localized(detail.matter, locale) : null),
    [detail, locale, showDetail],
  );
  const detailTraces = useMemo(
    () => (detail?.traces ?? []).map((tr) => localized(tr, locale)),
    [detail, locale],
  );

  // Only the snapshot folded into this matter can describe its current state.
  const review = detailTraces.find(
    tr => tr.id === activeMatter?.foldedTraceId && tr.actorSource === "reviewed-summary",
  );

  const [historyKind, setHistoryKind] = useState("");
  useEffect(() => setHistoryKind(""), [activeMatter?.id]);
  const { visibleTraces, hasRoutineTraces } = useMemo(() => {
    if (detailTraces.length === 0) {
      return { visibleTraces: [] as MatterTraceItem[], hasRoutineTraces: false };
    }
    let latestProgressId: string | null = null;
    for (let i = detailTraces.length - 1; i >= 0; i -= 1) {
      if (detailTraces[i].kind === "progress") {
        latestProgressId = detailTraces[i].id;
        break;
      }
    }
    let keyList = detailTraces.filter(
      (tr) =>
        isKeyTimelineTrace(tr, latestProgressId) &&
        tr.actorSource !== "git" &&
        tr.actorSource !== "hook" &&
        !tr.idempotencyKey?.startsWith("claim-session:") &&
        !(
          tr.kind === "blocker" &&
          tr.summary === activeMatter?.latestBlockerSummary &&
          activeMatter.needsMeReason === "blocker"
        ),
    );
    if (keyList.length === 0) {
      keyList = [detailTraces[detailTraces.length - 1]];
    }
    const collapsible = keyList.length < detailTraces.length;
    return {
      visibleTraces: collapsible && keyOnly ? keyList : detailTraces,
      hasRoutineTraces: collapsible,
    };
  }, [detailTraces, keyOnly, activeMatter]);

  const chatHeadlines = useMemo(() => {
    const titles = new Map<string, string>();
    for (const tr of detailTraces) {
      if (!tr.rawRef || tr.idempotencyKey?.startsWith("claim-session:") || tr.actorSource === "external_chat") {
        continue;
      }
      titles.set(tr.rawRef, splitTraceHeadlineAndBody(tr.summary).headline);
    }
    return titles;
  }, [detailTraces]);

  const selectedClaimCount = useMemo(() => {
    const srcCount = Object.values(pickedSources).filter(Boolean).length;
    const sessCount = Object.values(pickedSessions).filter(Boolean).length;
    return srcCount + sessCount;
  }, [pickedSources, pickedSessions]);

  const latestSessionTarget = useMemo((): { sessionId: string; turnIndex: number | null } | null => {
    if (!activeMatter) return null;
    if (activeMatter.needsMeReason === "blocker") {
      const blocker = [...detailTraces].reverse().find((tr) => tr.kind === "blocker");
      const ref = parseReferenceAction(blocker?.rawRef);
      if (
        ref?.kind === "session" &&
        activeMatter.linkedSessions.some((s) => s.sessionId === ref.sessionId && s.resolvable)
      ) {
        return ref;
      }
    }
    const first = activeMatter.linkedSessions.find((s) => s.kind !== "external" && s.resolvable);
    if (first) return { sessionId: first.sessionId, turnIndex: first.turnIndex };
    const resumeAct = parseReferenceAction(activeMatter.resumePoint);
    if (resumeAct?.kind === "session") return resumeAct;
    return null;
  }, [activeMatter, detailTraces]);

  const heroStatus = activeMatter ? deriveStatusDescriptor(activeMatter, locale) : null;

  const saveExternal = async (event: FormEvent) => {
    event.preventDefault();
    if (!selectedCode || !chat.title.trim() || busy) return;
    if (mockState) {
      setNotice({ text: t("matters.notice.mockReadOnly", undefined, locale) });
      return;
    }
    setBusy(true);
    try {
      const res = await appendExternalChat(selectedCode, {
        source: chat.source.trim(),
        title: chat.title.trim(),
        url: chat.url.trim(),
        occurredAt: chat.date ? Math.floor(new Date(chat.date + "T12:00:00").getTime() / 1000) : undefined,
        kind: "context",
        localOnly: true,
      });
      applyMutationResult(res);
      setChat({ source: "", title: "", url: "", date: "" });
      setExternal(false);
      setNotice({ text: t("matters.notice.saved", undefined, locale) });
    } catch (error) {
      setNotice({ isError: true, text: formatErrorMessage(error, locale) });
    } finally {
      setBusy(false);
    }
  };

  const breadcrumbText = useMemo(() => {
    if (viewMode === "briefing") return t("matters.briefing.title", undefined, locale);
    if (viewMode === "map") return t("matters.map.title", undefined, locale);
    if (viewMode === "learning") return locale === "zh-CN" ? "学习计划" : "Learning plan";
    if (!activeMatter) return "";
    return [activeMatter.category, activeMatter.projectGroup].filter(Boolean).join(" · ");
  }, [viewMode, activeMatter, locale]);

  const renderRefJumpLink = (rawRef: string | null | undefined, checkMatter?: MatterProfileItem | null) => {
    if (!rawRef) return null;
    const act = parseReferenceAction(rawRef);
    const owner = checkMatter ?? activeMatter;
    if (act?.kind === "session" && onJumpToSessionTurn) {
      const link = owner?.linkedSessions?.find((item) => item.sessionId === act.sessionId);
      if (link?.turnCount && act.turnIndex && act.turnIndex > link.turnCount) {
        return <span className="mt-flat-sub">{t("matters.drawer.noTurn", undefined, locale)}</span>;
      }
      return (
        <button
          type="button"
          className="mt-step-jump"
          data-action="jump-session-turn"
          onClick={() => onJumpToSessionTurn(act.sessionId, act.turnIndex)}
        >
          <CornerUpLeft size={12} aria-hidden="true" />
          <span>
            {act.turnIndex
              ? t(
                  act.sessionId.startsWith("trae-summary:")
                    ? "sessions.archive.openSummary"
                    : "matters.drawer.openSessionTurn",
                  { n: act.turnIndex },
                  locale,
                )
              : t("matters.drawer.openSession", undefined, locale)}
          </span>
        </button>
      );
    }
    if (act?.kind === "url") {
      return (
        <a className="mt-step-jump" href={act.href} target="_blank" rel="noreferrer">
          <span>{t("matters.drawer.openLink", undefined, locale)}</span>
          <ExternalLink size={11} aria-hidden="true" />
        </a>
      );
    }
    return null;
  };

  const renderChecklistEntry = (entry: MatterChecklistEntry, compact = false) => {
    const isChecked = Boolean(checkedItems[entry.id]) || entry.status === "merged" || entry.status === "done";
    const labelText = pickPair(entry.label, locale);
    const subText = pickPair(entry.sub, locale);
    const pKey = `chk:${entry.id}`;
    const isPreviewOpen = pKey in openPreviews;
    const badgeStatus: "merged" | "unmerged" | "cleaned" | "missing" | null =
      !compact &&
      (entry.status === "merged" ||
        entry.status === "unmerged" ||
        entry.status === "cleaned" ||
        entry.status === "missing")
        ? entry.status
        : null;

    return (
      <div key={entry.id} className="mt-ui-check-wrap">
        <div className={`mt-ui-check-row${isChecked ? " is-checked" : ""}`}>
          <button
            type="button"
            role="checkbox"
            aria-label={labelText}
            aria-checked={isChecked}
            className={`mt-ui-checkbox${isChecked ? " is-checked" : ""}`}
            onClick={() => toggleCheckItem(entry.id)}
          >
            {isChecked && <Check size={12} strokeWidth={2.8} aria-hidden="true" />}
          </button>
          <div className="mt-ui-check-text">
            <span className="mt-ui-check-label">{labelText}</span>
            {!compact && subText && subText !== labelText && (
              <span className="mt-ui-check-sub">{subText}</span>
            )}
          </div>
          <div className="mt-ui-check-actions">
            {badgeStatus && (
              <span className={`mt-live-badge${sourceStatusTone(badgeStatus)}`}>
                {t(`matters.source.${badgeStatus}`, undefined, locale)}
              </span>
            )}
            {!compact && entry.path && (
              <button
                type="button"
                className="mt-btn mt-btn-quiet"
                disabled={previewBusyKey === pKey}
                onClick={() => void handleTogglePathPreview(pKey, entry.path)}
              >
                {isPreviewOpen
                  ? t("matters.drawer.sourceHidePreview", undefined, locale)
                  : t("matters.drawer.sourcePreview", undefined, locale)}
              </button>
            )}
            {!compact && renderRefJumpLink(entry.rawRef)}
          </div>
        </div>
        {isPreviewOpen && <pre className="mt-source-preview">{openPreviews[pKey]}</pre>}
      </div>
    );
  };

  const renderAdaptiveBlock = (m: MatterProfileItem, block: MatterAdaptiveBlock | undefined) => {
    const fallbackAction =
      m.nextAction ||
      (m.needsMeReason === "wake_due"
        ? t("matters.drawer.followUp", undefined, locale)
        : m.needsMeReason === "blocker"
          ? t("matters.drawer.reviewBlocker", undefined, locale)
          : "");
    const blockerNote =
      m.needsMeReason === "blocker" && m.latestBlockerSummary ? m.latestBlockerSummary : null;

    if (!block) {
      if (!fallbackAction && !blockerNote) return null;
      return (
        <section className="mt-ui-block" data-slot="matter-next-step">
          <span className="mt-ui-eyebrow">{t("matters.adaptive.handoffLabel", undefined, locale)}</span>
          {fallbackAction && <p className="mt-ui-headline">{fallbackAction}</p>}
          {blockerNote && <p className="mt-ui-context">{blockerNote}</p>}
        </section>
      );
    }

    if (block.kind === "decision") {
      return (
        <section className="mt-ui-block" data-slot="matter-next-step" data-adaptive-kind="decision">
          <span className="mt-ui-eyebrow">{t("matters.adaptive.decisionLabel", undefined, locale)}</span>
          {blockerNote && <p className="mt-ui-context">{blockerNote}</p>}
          <div className="mt-ui-decision-grid">
            {block.options.map((opt, index) => (
              <button
                key={opt.id}
                type="button"
                className={`mt-ui-decision-card${index === 0 ? " is-primary" : ""}`}
                data-action={opt.action === "promote" ? "promote-proposed-matter" : opt.action === "drop" ? "drop-proposed-matter" : "commit-decision"}
                disabled={busy}
                onClick={() => void handleDecisionOption(m.code, opt)}
              >
                <span className="mt-ui-decision-title">
                  <span>{pickPair(opt.title, locale)}</span>
                  <ArrowRight size={14} aria-hidden="true" />
                </span>
                <span className="mt-ui-decision-detail">{pickPair(opt.detail, locale)}</span>
              </button>
            ))}
          </div>
        </section>
      );
    }

    if (block.kind === "checklist") {
      const doneCnt = block.items.filter(
        (it) => Boolean(checkedItems[it.id]) || it.status === "merged" || it.status === "done",
      ).length;
      return (
        <section className="mt-ui-block" data-slot="matter-next-step" data-adaptive-kind="checklist">
          <div className="mt-section-head">
            <span className="mt-ui-eyebrow">{t("matters.adaptive.checklistLabel", undefined, locale)}</span>
            <span className="mt-ui-progress">
              {t("matters.adaptive.checklistProgress", { done: doneCnt, total: block.items.length }, locale)}
            </span>
          </div>
          {blockerNote && <p className="mt-ui-context">{blockerNote}</p>}
          <div className="mt-ui-checklist">
            {block.items.map((entry) => renderChecklistEntry(entry, false))}
          </div>
          {m.statusGate !== "resolved" && (
            <div className="chat-tools">
              <button
                type="button"
                className="mt-btn mt-btn-primary"
                data-action="quick-complete-matter"
                disabled={busy}
                onClick={() => void handleQuickResolve(m.code, "achieved")}
              >
                {t("matters.outcome.achieved", undefined, locale)}
              </button>
              {latestSessionTarget && onJumpToSessionTurn && (
                <button
                  type="button"
                  className="mt-step-jump"
                  onClick={() =>
                    onJumpToSessionTurn(latestSessionTarget.sessionId, latestSessionTarget.turnIndex)
                  }
                >
                  <span>{t("matters.drawer.openEvidence", undefined, locale)}</span>
                  <ExternalLink size={13} aria-hidden="true" />
                </button>
              )}
            </div>
          )}
        </section>
      );
    }

    if (block.kind === "handoff") {
      const headlineTxt = pickPair(block.headline, locale, fallbackAction);
      const contextTxt = pickPair(block.context, locale, blockerNote || "");
      return (
        <section className="mt-ui-block" data-slot="matter-next-step" data-adaptive-kind="handoff">
          <span className="mt-ui-eyebrow">{t("matters.adaptive.handoffLabel", undefined, locale)}</span>
          {headlineTxt && <p className="mt-ui-headline">{headlineTxt}</p>}
          {contextTxt && contextTxt !== headlineTxt && <p className="mt-ui-context">{contextTxt}</p>}
          {blockerNote && blockerNote !== contextTxt && blockerNote !== headlineTxt && (
            <p className="mt-ui-context">{blockerNote}</p>
          )}
          {block.isStale && (
            <p className="mt-ui-stale-note">{t("matters.adaptive.handoffStale", undefined, locale)}</p>
          )}
          {m.statusGate !== "resolved" && (
            <div className="chat-tools">
              {block.isWaiting ? (
                <button
                  type="button"
                  className="mt-btn mt-btn-primary"
                  data-action="clear-wait"
                  disabled={busy}
                  onClick={() => void handleClearWait(m.code)}
                >
                  {t("matters.action.clearWait", undefined, locale)}
                </button>
              ) : (
                <button
                  type="button"
                  className="mt-btn mt-btn-primary"
                  data-action="quick-complete-matter"
                  disabled={busy}
                  onClick={() => void handleQuickResolve(m.code, "achieved")}
                >
                  {t("matters.outcome.achieved", undefined, locale)}
                </button>
              )}
              {latestSessionTarget && onJumpToSessionTurn && (
                <button
                  type="button"
                  className="mt-step-jump"
                  onClick={() =>
                    onJumpToSessionTurn(latestSessionTarget.sessionId, latestSessionTarget.turnIndex)
                  }
                >
                  <span>{t("matters.drawer.openEvidence", undefined, locale)}</span>
                  <ExternalLink size={13} aria-hidden="true" />
                </button>
              )}
            </div>
          )}
        </section>
      );
    }

    const nextTxt = pickPair(block.nextStep, locale, m.statusGate !== "resolved" ? fallbackAction : "");
    return (
      <section className="mt-ui-block" data-slot="matter-next-step" data-adaptive-kind="takeaways">
        {nextTxt && (
          <div className="mt-ui-takeaway-next">
            <span className="mt-ui-eyebrow">{t("matters.adaptive.handoffLabel", undefined, locale)}</span>
            <p className="mt-ui-headline">{nextTxt}</p>
            {blockerNote && <p className="mt-ui-context">{blockerNote}</p>}
          </div>
        )}
        {block.points.length > 0 && (
          <div className="mt-ui-takeaway-group">
            <span className="mt-ui-eyebrow">{t("matters.adaptive.takeawaysLabel", undefined, locale)}</span>
            <ul className="mt-ui-takeaway-list">
              {block.points.map((pt) => (
                <li key={pt.id} className="mt-ui-takeaway-item">
                  <span>{pickPair(pt.text, locale)}</span>
                  {renderRefJumpLink(pt.rawRef)}
                </li>
              ))}
            </ul>
          </div>
        )}
        {block.ruledOut.length > 0 && (
          <div className="mt-ui-ruledout">
            <span className="mt-ui-eyebrow">{t("matters.adaptive.ruledOutLabel", undefined, locale)}</span>
            <ul className="mt-ui-takeaway-list">
              {block.ruledOut.map((rd) => (
                <li key={rd.id} className="mt-ui-takeaway-item">
                  <span>{pickPair(rd.text, locale)}</span>
                  {renderRefJumpLink(rd.rawRef)}
                </li>
              ))}
            </ul>
          </div>
        )}
        {m.statusGate !== "resolved" && (
          <div className="chat-tools">
            <button
              type="button"
              className="mt-btn mt-btn-primary"
              data-action="quick-complete-matter"
              disabled={busy}
              onClick={() => void handleQuickResolve(m.code, "achieved")}
            >
              {t("matters.outcome.achieved", undefined, locale)}
            </button>
            {latestSessionTarget && onJumpToSessionTurn && (
              <button
                type="button"
                className="mt-step-jump"
                onClick={() =>
                  onJumpToSessionTurn(latestSessionTarget.sessionId, latestSessionTarget.turnIndex)
                }
              >
                <span>{t("matters.drawer.openEvidence", undefined, locale)}</span>
                <ExternalLink size={13} aria-hidden="true" />
              </button>
            )}
          </div>
        )}
      </section>
    );
  };

  const renderBriefingCanvas = () => {
    const zh = locale === "zh-CN";
    const categories = ["focus", "review", "decision", "handoff"] as const;
    const labels = {
      focus: zh ? "优先处理" : "Priorities", review: zh ? "复习" : "Review",
      decision: zh ? "待确认" : "Decide", handoff: zh ? "可继续" : "Resume",
    };
    const current = briefingFilter !== "all" && briefingGroups[briefingFilter].length ? briefingFilter : "all";
    const total = categories.reduce((sum, key) => sum + briefingGroups[key].length, 0);
    const visible = (key: typeof categories[number], limit: number) => current === key
      ? briefingGroups[key] : current === "all" ? briefingGroups[key].slice(0,limit) : [];
    const reviewDueItems = visible("review", 4);
    const focusItems = visible("focus", 4);
    const decisionItems = visible("decision", 4);
    const handoffItems = visible("handoff", 3);
    const more = (key: typeof categories[number], count: number) => {
      const remaining = briefingGroups[key].length - count;
      return remaining > 0 && <button type="button" className="mt-step-jump mt-briefing-more"
        onClick={() => setBriefingFilter(key)}>{zh ? "再看 "+remaining+" 件" : "Show "+remaining+" more"}</button>;
    };

    return (
      <div className="mt-detail-canvas" data-slot="matters-briefing">
        <header className="mt-hero">
          <h1 className="mt-hero-title">{t("matters.briefing.title", undefined, locale)}</h1>
          {total ? <div className="mt-briefing-filters" role="group" aria-label={zh ? "按下一步筛选" : "Filter by next step"}>
            <button type="button" aria-pressed={current === "all"} onClick={() => setBriefingFilter("all")}>
              {zh ? "全部" : "All"} <span>{total}</span>
            </button>
            {categories.map(key => briefingGroups[key].length > 0 && (
              <button key={key} type="button" aria-pressed={current === key} onClick={() => setBriefingFilter(key)}>
                {labels[key]} <span>{briefingGroups[key].length}</span>
              </button>
            ))}
          </div> : <p className="mt-lead-prose">{t("matters.briefing.leadMinimal", undefined, locale)}</p>}
        </header>

        {focusItems.length > 0 && (
          <section className="mt-briefing-section">
            <h2 className="mt-section-heading">{t("matters.briefing.focusHeading", undefined, locale)}</h2>
            <div className="mt-briefing-stack">
              {focusItems.map((m) => {
                const block = m.adaptiveBlock;
                const refTarget = parseReferenceAction(m.resumePoint);
                const crumb = [m.category, m.projectGroup].filter(Boolean).join(" · ");
                return (
                  <article key={m.id} className="mt-briefing-card" data-briefing-code={m.code}>
                    <div className="mt-section-head">
                      {crumb && <span className="mt-ui-eyebrow">{crumb}</span>}
                      <button
                        type="button"
                        className="mt-step-jump"
                        onClick={() => void openDetail(m.code, { fromUserClick: true })}
                      >
                        <span>{t("matters.action.openMatter", undefined, locale)}</span>
                        <ArrowRight size={12} aria-hidden="true" />
                      </button>
                    </div>
                    <button
                      type="button"
                      className="mt-briefing-title-btn"
                      onClick={() => void openDetail(m.code, { fromUserClick: true })}
                    >
                      {m.displayTitle}
                    </button>
                    {m.currentBrief && <p className="mt-ui-context">{m.currentBrief}</p>}
                    {block?.kind === "checklist" ? (
                      <div className="mt-ui-checklist">
                        {block.items.slice(0, 3).map((entry) => renderChecklistEntry(entry, true))}
                      </div>
                    ) : (
                      m.nextAction && <p className="mt-ui-headline">{m.nextAction}</p>
                    )}
                    <div className="chat-tools">
                      <button
                        type="button"
                        className="mt-btn mt-btn-primary"
                        disabled={busy}
                        onClick={() => void handleQuickResolve(m.code, "achieved")}
                      >
                        {t("matters.outcome.achieved", undefined, locale)}
                      </button>
                      {refTarget?.kind === "session" && onJumpToSessionTurn && (
                        <button
                          type="button"
                          className="mt-step-jump"
                          onClick={() => onJumpToSessionTurn(refTarget.sessionId, refTarget.turnIndex)}
                        >
                          <span>{t("matters.drawer.openEvidence", undefined, locale)}</span>
                          <ExternalLink size={12} aria-hidden="true" />
                        </button>
                      )}
                    </div>
                  </article>
                );
              })}
            </div>
            {more("focus", focusItems.length)}
          </section>
        )}

        {reviewDueItems.length > 0 && (
          <section className="mt-briefing-section" data-slot="matters-briefing-review">
            <h2 className="mt-section-heading">{t("matters.briefing.reviewHeading", undefined, locale)}</h2>
            <div className="mt-briefing-stack">
              {reviewDueItems.map((m) => (
                <div key={m.id} className="mt-briefing-decision-row" data-briefing-review={m.code}>
                  <div className="mt-briefing-decision-copy">
                    <button
                      type="button"
                      className="mt-briefing-title-btn"
                      onClick={() => void openDetail(m.code, { fromUserClick: true })}
                    >
                      {m.displayTitle}
                    </button>
                    <p className="mt-ui-context">
                      {[
                        m.category,
                        m.reviewIntervalDays
                          ? t("matters.briefing.reviewInterval", { n: m.reviewIntervalDays }, locale)
                          : null,
                        m.reviewCount
                          ? t("matters.briefing.reviewChecks", { n: m.reviewCount }, locale)
                          : null,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </p>
                  </div>
                  <div className="mt-briefing-decision-actions">
                    {!mockState && <button type="button" className="mt-btn mt-btn-primary" disabled={busy}
                      onClick={() => { setPracticeCode(m.code); setViewMode("learning"); setMobileDetailOpen(true); }}>
                      <BookOpen size={14} aria-hidden="true" />{zh ? "先练习" : "Practice first"}
                    </button>}
                    <button
                      type="button"
                      className="mt-btn"
                      data-action="briefing-review-pass"
                      disabled={busy}
                      onClick={() => void handleReviewAction(m.code, "pass")}
                    >
                      {t("matters.review.pass", undefined, locale)}
                    </button>
                    <button
                      type="button"
                      className="mt-btn"
                      data-action="briefing-review-miss"
                      disabled={busy}
                      onClick={() => void handleReviewAction(m.code, "miss")}
                    >
                      {t("matters.review.miss", undefined, locale)}
                    </button>
                    <button
                      type="button"
                      className="mt-btn mt-btn-quiet"
                      onClick={() => void openDetail(m.code, { fromUserClick: true })}
                    >
                      {t("matters.action.openMatter", undefined, locale)}
                    </button>
                  </div>
                </div>
              ))}
            </div>
            {more("review", reviewDueItems.length)}
          </section>
        )}

        {decisionItems.length > 0 && (
          <section className="mt-briefing-section">
            <h2 className="mt-section-heading">
              {t("matters.briefing.decisionsHeading", undefined, locale)}
            </h2>
            <div className="mt-briefing-stack">
              {decisionItems.map((m) => (
                <div key={m.id} className="mt-briefing-decision-row" data-briefing-decision={m.code}>
                  <div className="mt-briefing-decision-copy">
                    <button
                      type="button"
                      className="mt-briefing-title-btn"
                      onClick={() => void openDetail(m.code, { fromUserClick: true })}
                    >
                      {m.displayTitle}
                    </button>
                    {m.statusGate === "proposed" && m.ageDays >= 2 && (
                      <span className="mt-live-badge is-attention">
                        {t("matters.badge.stale48h", undefined, locale)}
                      </span>
                    )}
                    {(m.nextAction || m.currentBrief) && (
                      <p className="mt-ui-context">{m.nextAction || m.currentBrief}</p>
                    )}
                  </div>
                  <div className="mt-briefing-decision-actions">
                    <button
                      type="button"
                      className="mt-btn mt-btn-primary"
                      disabled={busy}
                      onClick={() =>
                        void handleFocusAction(
                          m.code,
                          m.statusGate === "proposed" ? "promote" : "pin",
                        )
                      }
                    >
                      {t("matters.action.promote", undefined, locale)}
                    </button>
                    <button
                      type="button"
                      className="mt-btn"
                      disabled={busy}
                      onClick={() => void handleQuickResolve(m.code, "dropped")}
                    >
                      {t("matters.outcome.dropped", undefined, locale)}
                    </button>
                  </div>
                </div>
              ))}
            </div>
            {more("decision", decisionItems.length)}
          </section>
        )}

        {handoffItems.length > 0 && (
          <section className="mt-briefing-section">
            <h2 className="mt-section-heading">
              {t("matters.briefing.handoffsHeading", undefined, locale)}
            </h2>
            <div className="mt-flat-list">
              {handoffItems.map((m) => (
                <div key={m.id} className="mt-flat-item">
                  <div className="mt-flat-row">
                    <div className="mt-flat-text">
                      <button
                        type="button"
                        className="mt-briefing-title-btn"
                        onClick={() => void openDetail(m.code, { fromUserClick: true })}
                      >
                        {m.displayTitle}
                      </button>
                      {m.nextAction && <p className="mt-flat-sub">{m.nextAction}</p>}
                    </div>
                    <div className="mt-flat-right">
                      <button
                        type="button"
                        className="mt-btn"
                        onClick={() => void openDetail(m.code, { fromUserClick: true })}
                      >
                        {t("matters.action.openMatter", undefined, locale)}
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
            {more("handoff", handoffItems.length)}
          </section>
        )}
      </div>
    );
  };

  return (
    <section
      className={`mt-shell${railCollapsed ? " is-rail-collapsed" : ""}`}
      data-slot="matters-view"
      data-mobile-detail={mobileDetailOpen ? "true" : "false"}
      aria-label={t("matters.aria", undefined, locale)}
    >
      {/* Left Calm Stream Rail */}
      <aside className="mt-rail" data-slot="matters-rail">
        <div className="mt-rail-head">
          <form
            id="new-matter"
            className={`mt-composer${dragOver ? " is-dragover" : ""}`}
            onSubmit={(e) => void handleComposerSubmit(e)}
            onDragOver={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={handleComposerDrop}
          >
            <input
              ref={fileInputRef}
              type="file"
              accept=".csv,.tsv,.json,text/csv,text/tab-separated-values,application/json"
              className="mt-composer-file-input"
              onChange={handleFileInputChange}
            />
            <button
              type="button"
              className="mt-circle-btn"
              data-action="import-file"
              aria-label={t("matters.composer.attachAria", undefined, locale)}
              title={t("matters.composer.attachAria", undefined, locale)}
              onClick={() => fileInputRef.current?.click()}
            >
              <Plus size={15} aria-hidden="true" />
            </button>
            <input
              type="text"
              className="mt-composer-input"
              ref={composerRef}
              data-slot="matters-composer-input"
              value={composerText}
              onChange={(e) => {
                setComposerText(e.target.value);
                if (!e.target.value.trim()) {
                  setNewStep("");
                  setCreatingNew(false);
                }
              }}
              onPaste={handleComposerPaste}
              placeholder={createAsLearning ? locale === "zh-CN" ? "想独立弄懂什么问题？" : "What do you want to understand?" : t("matters.composer.placeholder", undefined, locale)}
              aria-label={t("matters.composer.placeholder", undefined, locale)}
            />
            {composerText && !isTabularComposer && (
              <button
                type="button"
                className="mt-circle-btn"
                aria-label={t("matters.composer.clearAria", undefined, locale)}
                onClick={() => {
                  setComposerText("");
                  setNewStep("");
                  setCreatingNew(false);
                }}
              >
                <X size={13} aria-hidden="true" />
              </button>
            )}
            {(isTabularComposer || showNewStepInput) && (
              <button
                type="submit"
                className="mt-circle-btn is-send"
                data-action="submit-seed"
                aria-label={t("matters.composer.sendAria", undefined, locale)}
                disabled={
                  busy ||
                  !composerText.trim() ||
                  (!isTabularComposer && !(createAsLearning && createQueueMode === "proposed") && !newStep.trim())
                }
              >
                <ArrowUp size={14} aria-hidden="true" />
              </button>
            )}
          </form>

          {composerText.trim() && !pendingImport && !isTabularComposer && !showNewStepInput && (
            <div className="mt-composer-assist">
              <button
                type="button"
                className="mt-cat-chip is-active"
                onClick={() => setCreatingNew(true)}
              >
                <Plus size={12} aria-hidden="true" />
                <span>{t("matters.composer.createToggle", undefined, locale)}</span>
              </button>
            </div>
          )}

          <div className="mt-rail-sublinks">
            <button type="button" className="replay-link" data-action="open-learning"
              aria-pressed={viewMode==="learning"} onClick={()=>{
                setPracticeCode(null);
                setViewMode("learning");
                setMobileDetailOpen(true);
              }}>
              <BookOpen size={15} aria-hidden="true"/>
              {locale === "zh-CN" ? "学习计划" : "Learning plan"}
            </button>
            <a
              className="replay-link"
              data-action="open-intake"
              href={`/matters?view=intake${mockState ? `&mockState=${encodeURIComponent(mockState)}` : ""}&lang=${locale}`}
              onClick={(e) => {
                if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                if (onOpenIntake) {
                  e.preventDefault();
                  onOpenIntake();
                }
              }}
            >
              <Scale size={15} aria-hidden="true" />
              <span>{t("intake.nav.openIntake", undefined, locale)}</span>
            </a>
            {!mockState && (
              <a className="replay-link" href={`/matters?replay=1&lang=${locale}`}>
                <History size={15} aria-hidden="true" />
                <span>{locale === "zh-CN" ? "自动回放" : "Session replay"}</span>
              </a>
            )}
          </div>
          {showNewStepInput && (
            <div className="mt-create-extra" data-slot="matters-create-extra">
              <div className="mt-create-toggle-row">
                <button
                  type="button"
                  className={`mt-cat-chip${createAsLearning ? " is-active" : ""}`}
                  data-action="toggle-create-learning"
                  aria-pressed={createAsLearning}
                  onClick={() => {
                    setCreateAsLearning((prev) => {
                      const next = !prev;
                      if (next) setCreatingNew(true);
                      return next;
                    });
                  }}
                >
                  <span>{t("matters.composer.learningToggle", undefined, locale)}</span>
                </button>
                {createAsLearning && (
                  <>
                    <button
                      type="button"
                      className={`mt-mode-pill${createQueueMode === "active" ? " is-active" : ""}`}
                      aria-pressed={createQueueMode === "active"}
                      onClick={() => setCreateQueueMode("active")}
                    >
                      {t("matters.composer.modeActive", undefined, locale)}
                    </button>
                    <button
                      type="button"
                      className={`mt-mode-pill${createQueueMode === "proposed" ? " is-active" : ""}`}
                      aria-pressed={createQueueMode === "proposed"}
                      onClick={() => setCreateQueueMode("proposed")}
                    >
                      {t("matters.composer.modeQueue", undefined, locale)}
                    </button>
                  </>
                )}
              </div>
              <input
                className="mt-field-input"
                value={newStep}
                name="newStep"
                onChange={(e) => setNewStep(e.target.value)}
                form="new-matter"
                aria-label={t("matters.drawer.fieldNextAction", undefined, locale)}
                placeholder={
                  createAsLearning
                    ? t("matters.composer.learningStepPlaceholder", undefined, locale)
                    : t("matters.drawer.newStep", undefined, locale)
                }
                required={!(createAsLearning && createQueueMode === "proposed")}
              />
              {createAsLearning && (
                <>
                  <input
                    className="mt-field-input"
                    value={newDoneWhen}
                    onChange={(e) => setNewDoneWhen(e.target.value)}
                    form="new-matter"
                    aria-label={t("matters.drawer.fieldDoneWhen", undefined, locale)}
                    placeholder={t("matters.composer.doneWhenOptional", undefined, locale)}
                  />
                  <select
                    className="mt-assign-select"
                    value={newSupportsCode}
                    onChange={(e) => setNewSupportsCode(e.target.value)}
                    aria-label={t("matters.composer.supportsPrefix", undefined, locale)}
                  >
                    <option value="">{t("matters.composer.supportsNone", undefined, locale)}</option>
                    {allMatters
                      .filter((m) => m.statusGate !== "resolved")
                      .map((m) => (
                        <option key={m.id} value={m.code}>
                          {t("matters.composer.supportsPrefix", undefined, locale)} · {m.displayTitle.slice(0, 34)}
                        </option>
                      ))}
                  </select>
                  {playbooks.length > 0 && (
                    <select
                      className="mt-assign-select"
                      value={newPlaybookId}
                      onChange={(e) => setNewPlaybookId(e.target.value)}
                      aria-label={t("matters.playbook.label", undefined, locale)}
                    >
                      {playbooks.map((pb) => (
                        <option key={pb.id} value={pb.id}>
                          {t("matters.playbook.label", undefined, locale)} · {pb.title[locale]}
                        </option>
                      ))}
                    </select>
                  )}
                </>
              )}
            </div>
          )}

          {hasAnyRecords && (
            <div className="mt-rail-filters">
              <div className="mt-pills" role="tablist">
                <button
                  type="button"
                  role="tab"
                  data-matters-tab="briefing"
                  aria-selected={viewMode === "briefing"}
                  className={`mt-pill${viewMode === "briefing" ? " is-active" : ""}`}
                  onClick={() => {
                    setViewMode("briefing");
                    setActiveTab("active");
                    setMobileDetailOpen(true);
                    if (initialMatterCode) onClearInitialMatter?.();
                  }}
                >
                  <span>{t("matters.filter.briefing", undefined, locale)}</span>
                  {(summary.reviewDueCount ?? 0) > 0 && (
                    <span className="mt-pill-num">{summary.reviewDueCount}</span>
                  )}
                </button>

                <button
                  type="button"
                  role="tab"
                  data-matters-tab="map"
                  aria-selected={viewMode === "map"}
                  className={`mt-pill${viewMode === "map" ? " is-active" : ""}`}
                  onClick={() => {
                    setViewMode("map");
                    setMobileDetailOpen(true);
                    if (initialMatterCode) onClearInitialMatter?.();
                  }}
                >
                  <span>{t("matters.filter.map", undefined, locale)}</span>
                </button>

                <button
                  type="button"
                  role="tab"
                  data-matters-tab="active"
                  aria-selected={viewMode === "matter" && activeTab === "active"}
                  className={`mt-pill${viewMode === "matter" && activeTab === "active" ? " is-active" : ""}`}
                  onClick={() => {
                    setActiveTab("active");
                    const first =
                      needsMeList[0] ?? pinnedList[0] ?? activeList[0] ?? waitingList[0] ?? proposedList[0];
                    if (first) {
                      if (initialMatterCode) onClearInitialMatter?.();
                      void openDetail(first.code);
                    }
                  }}
                >
                  <span>{t("matters.filter.active", undefined, locale)}</span>
                </button>

                {summary.unassignedTraceCount > 0 && (
                  <button
                    type="button"
                    role="tab"
                    data-matters-tab="unassigned"
                    aria-selected={activeTab === "unassigned"}
                    className={`mt-pill${activeTab === "unassigned" ? " is-active" : ""}`}
                    onClick={() => {
                      setActiveTab("unassigned");
                      setViewMode("matter");
                    }}
                  >
                    <span>{t("matters.filter.unassigned", undefined, locale)}</span>
                    <span className="mt-pill-num">{summary.unassignedTraceCount}</span>
                  </button>
                )}

                <button
                  type="button"
                  role="tab"
                  data-matters-tab="resolved"
                  aria-selected={activeTab === "resolved"}
                  className={`mt-pill${activeTab === "resolved" ? " is-active" : ""}`}
                  onClick={() => {
                    setActiveTab("resolved");
                    setViewMode("matter");
                    if (resolvedList[0] && resolvedList[0].code !== selectedCode) {
                      if (initialMatterCode) onClearInitialMatter?.();
                      void openDetail(resolvedList[0].code);
                    }
                  }}
                >
                  <span>{t("matters.filter.resolved", undefined, locale)}</span>
                </button>
              </div>

              {categoryChips.length > 0 && activeTab !== "unassigned" && (
                <div className="mt-cat-row">
                  <div className="mt-cat-bar" data-slot="matters-category-bar">
                    {categoryChips.map((chip) => (
                      <button
                        key={chip.key}
                        type="button"
                        data-category-filter={chip.key}
                        aria-pressed={selectedCategory === chip.key}
                        className={`mt-cat-chip${selectedCategory === chip.key ? " is-active" : ""}`}
                        onClick={() => {
                          setSelectedCategory(chip.key);
                          if (chip.key !== ALL_CATEGORIES) {
                            const nextFirst = matches.find(
                              (m) => sectionFor(m) === activeTab && categoryKey(m) === chip.key,
                            );
                            setViewMode("matter");
                            if (nextFirst) {
                              if (initialMatterCode) onClearInitialMatter?.();
                              void openDetail(nextFirst.code);
                            }
                          }
                        }}
                      >
                        <span>{chip.label}</span>
                        <span>{chip.count}</span>
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>

        {pendingImport && (
          <div className="mt-import-card" data-slot="matters-import-card" role="region">
            <h2 className="mt-import-title">
              {t("matters.import.cardTitle", { n: pendingImport.preview.importedCount }, locale)}
            </h2>
            <p className="mt-import-meta">
              {t(
                "matters.import.cardMeta",
                {
                  pinned: pendingImport.preview.pinnedCount,
                  waiting: pendingImport.preview.waitingCount,
                  resolved: pendingImport.preview.resolvedCount,
                },
                locale,
              )}
              {pendingImport.preview.skippedCount > 0
                ? ` · ${t("matters.import.skippedMeta", { n: pendingImport.preview.skippedCount }, locale)}`
                : ""}
            </p>
            {pendingImport.preview.previewTitles.length > 0 && (
              <div className="mt-import-samples">
                {pendingImport.preview.previewTitles.slice(0, 3).map((title) => (
                  <span key={title}>{title}</span>
                ))}
              </div>
            )}
            <div className="mt-import-actions">
              <button type="button" className="mt-btn" onClick={() => setPendingImport(null)}>
                {t("common.action.cancel", undefined, locale)}
              </button>
              <button
                type="button"
                className="mt-btn mt-btn-primary"
                data-action="confirm-import"
                disabled={busy || pendingImport.preview.importedCount === 0}
                onClick={() => void handleConfirmImport()}
              >
                {t("matters.import.confirm", undefined, locale)}
              </button>
            </div>
          </div>
        )}

        {notice && (
          <div className={`mt-notice${notice.isError ? " is-error" : ""}`} role="status">
            <span>{notice.text}</span>
            <button
              type="button"
              className="mt-circle-btn"
              aria-label={t("common.action.dismissNotice", undefined, locale)}
              onClick={() => setNotice(null)}
            >
              <X size={13} aria-hidden="true" />
            </button>
          </div>
        )}

        <div className="mt-rail-scroll">
          {loading && !snapshot ? (
            <div className="mt-calm-empty">
              <p className="mt-calm-hint">{t("common.status.loading", undefined, locale)}</p>
            </div>
          ) : !hasAnyRecords ? (
            <div className="mt-calm-empty" data-slot="matters-calm-empty">
              <h1 className="mt-calm-title">{t("matters.empty.title", undefined, locale)}</h1>
              <p className="mt-calm-hint">{t("matters.empty.hint", undefined, locale)}</p>
              <button type="button" className="mt-btn" onClick={() => fileInputRef.current?.click()}>
                {t("matters.empty.importChip", undefined, locale)}
              </button>
            </div>
          ) : (
            <>
              {activeTab === "active" && (
                <>
                  {needsMeList.length > 0 && (
                    <div className="mt-group" data-slot="matters-needs-me">
                      <span className="mt-group-label">
                        {t("matters.section.needsMe", undefined, locale)}
                      </span>
                      {needsMeList.map(renderDotRow)}
                    </div>
                  )}

                  {pinnedList.length > 0 && (
                    <div className="mt-group" data-slot="matters-pinned">
                      <span className="mt-group-label">{t("matters.section.pinned", undefined, locale)}</span>
                      {pinnedList.map(renderDotRow)}
                    </div>
                  )}

                  {activeList.length > 0 && (
                    <div className="mt-group" data-slot="matters-active">
                      {(needsMeList.length > 0 || pinnedList.length > 0) && (
                        <span className="mt-group-label">
                          {t("matters.section.active", undefined, locale)}
                        </span>
                      )}
                      {activeList.map(renderDotRow)}
                    </div>
                  )}

                  {waitingList.length > 0 && (
                    <div className="mt-group" data-slot="matters-waiting">
                      <span className="mt-group-label">
                        {t("matters.section.waiting", undefined, locale)}
                      </span>
                      {waitingList.map(renderDotRow)}
                    </div>
                  )}

                  {proposedList.length > 0 && (
                    <div className="mt-group" data-slot="matters-proposed">
                      <span className="mt-group-label">
                        {t("matters.section.proposed", undefined, locale)}
                      </span>
                      {proposedList.map(renderDotRow)}
                    </div>
                  )}

                  {needsMeList.length === 0 &&
                    pinnedList.length === 0 &&
                    activeList.length === 0 &&
                    waitingList.length === 0 &&
                    proposedList.length === 0 && (
                      <div className="mt-calm-empty">
                        <p className="mt-calm-hint">{t("matters.empty.filtered", undefined, locale)}</p>
                      </div>
                    )}
                </>
              )}

              {activeTab === "unassigned" &&
                (unassignedTraces.length === 0 ? (
                  <div className="mt-calm-empty">
                    <p className="mt-calm-hint">{t("matters.empty.filtered", undefined, locale)}</p>
                  </div>
                ) : (
                  <div className="mt-group" data-slot="matters-unassigned">
                    {unassignedTraces.map((tr) => {
                      const defaultCode = attachChoices[0]?.code || "";
                      const pickedCode = attachTargets[tr.id] ?? defaultCode;
                      return (
                        <div key={tr.id} className="mt-inbox-row" data-trace-id={tr.id}>
                          <span className="mt-dot-row-title">{tr.summary}</span>
                          <div className="mt-step-meta">
                            <span>{formatEpochDotTime(tr.occurredAt ?? tr.createdAt, locale)}</span>
                            {renderRefJumpLink(tr.rawRef)}
                          </div>
                          {attachChoices.length > 0 && (
                            <div className="mt-inbox-actions">
                              <select
                                className="mt-assign-select"
                                value={pickedCode}
                                aria-label={t("matters.unassigned.selectTarget", undefined, locale)}
                                onChange={(e) =>
                                  setAttachTargets((prev) => ({
                                    ...prev,
                                    [tr.id]: e.target.value,
                                  }))
                                }
                              >
                                {attachChoices.map((choice) => (
                                  <option key={choice.id} value={choice.code}>
                                    {choice.displayTitle.slice(0, 26)}
                                  </option>
                                ))}
                              </select>
                              <button
                                type="button"
                                className="mt-btn mt-btn-primary"
                                data-action="attach-trace"
                                disabled={busy || !pickedCode}
                                onClick={() => void handleAttachTrace(tr.id, defaultCode)}
                              >
                                {t("matters.action.attach", undefined, locale)}
                              </button>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                ))}

              {activeTab === "resolved" &&
                (resolvedList.length === 0 ? (
                  <div className="mt-calm-empty">
                    <p className="mt-calm-hint">{t("matters.empty.filtered", undefined, locale)}</p>
                  </div>
                ) : (
                  <div className="mt-group" data-slot="matters-resolved">
                    {resolvedList.map(renderDotRow)}
                  </div>
                ))}
            </>
          )}
        </div>
      </aside>

      {/* Right Intelligent UI Workspace */}
      <div
        className="mt-workspace"
        data-slot="matter-drawer"
        aria-label={t("matters.drawer.aria", undefined, locale)}
      >
        <div className="mt-detail-topbar">
          <div className="mt-topbar-left">
            <button
              type="button"
              className="mt-circle-btn mt-mobile-back"
              aria-label={t("matters.action.backToList", undefined, locale)}
              title={t("matters.action.backToList", undefined, locale)}
              onClick={() => {
                setMobileDetailOpen(false);
                if (railCollapsed) setRailCollapsed(false);
                if (initialMatterCode) onClearInitialMatter?.();
              }}
            >
              <ChevronLeft size={17} aria-hidden="true" />
            </button>
            {breadcrumbText && <span className="mt-breadcrumb">{breadcrumbText}</span>}
          </div>

          <div className="mt-topbar-right">
            {viewMode === "matter" && activeMatter && (
              <button type="button" className="mt-btn mt-btn-quiet" data-action="practice-this"
                onClick={()=>{setPracticeCode(activeMatter.code);setViewMode("learning");setMobileDetailOpen(true);}}>
                <BookOpen size={14}/>{locale === "zh-CN" ? "练习" : "Practice"}
              </button>
            )}
            {(viewMode === "matter" || viewMode === "learning") && (
              <button
                type="button"
                className="mt-btn mt-btn-quiet"
                onClick={() => {
                  setViewMode("briefing");
                  setActiveTab("active");
                  if (initialMatterCode) onClearInitialMatter?.();
                }}
              >
                {t("matters.filter.briefing", undefined, locale)}
              </button>
            )}

            {viewMode === "matter" &&
              activeMatter &&
              activeMatter.statusGate === "active" &&
              activeMatter.wakeCondition && (
                <button
                  type="button"
                  className="mt-btn mt-btn-quiet"
                  data-action="clear-wait"
                  disabled={busy}
                  onClick={() => void handleClearWait(activeMatter.code)}
                >
                  {t("matters.action.clearWait", undefined, locale)}
                </button>
              )}

            {viewMode === "matter" && latestSessionTarget && onJumpToSessionTurn && (
              <button
                type="button"
                className="mt-circle-btn"
                data-action="open-resume-session"
                aria-label={t("matters.drawer.openLatestSession", undefined, locale)}
                title={t("matters.drawer.openLatestSession", undefined, locale)}
                onClick={() =>
                  onJumpToSessionTurn(latestSessionTarget.sessionId, latestSessionTarget.turnIndex)
                }
              >
                <CornerUpLeft size={15} aria-hidden="true" />
              </button>
            )}

            {viewMode === "matter" &&
              activeMatter &&
              activeMatter.statusGate === "active" &&
              activeMatter.isPinned && (
                <button
                  type="button"
                  className="mt-circle-btn is-active"
                  aria-label={t("matters.action.unpin", undefined, locale)}
                  title={t("matters.action.unpin", undefined, locale)}
                  disabled={busy}
                  onClick={() => void handleFocusAction(activeMatter.code, "unpin")}
                >
                  <PinOff size={14} aria-hidden="true" />
                </button>
              )}

            {viewMode === "matter" &&
              activeMatter &&
              activeMatter.statusGate === "active" &&
              !activeMatter.isPinned &&
              !activeMatter.wakeCondition && (
                <button
                  type="button"
                  className="mt-circle-btn"
                  aria-label={t("matters.action.pin", undefined, locale)}
                  title={t("matters.action.pin", undefined, locale)}
                  disabled={busy || pinQuotaFull}
                  onClick={() => void handleFocusAction(activeMatter.code, "pin")}
                >
                  <Pin size={14} aria-hidden="true" />
                </button>
              )}

            <button
              type="button"
              className={`mt-circle-btn${railCollapsed ? " is-active" : ""}`}
              aria-label={t("matters.action.toggleRail", undefined, locale)}
              title={t("matters.action.toggleRail", undefined, locale)}
              onClick={() => setRailCollapsed((prev) => !prev)}
            >
              <PanelLeft size={15} aria-hidden="true" />
            </button>
          </div>
        </div>

        {notice && (
          <div className={`mt-mobile-notice mt-notice${notice.isError ? " is-error" : ""}`} role="status">
            {notice.text}
            <button
              className="mt-circle-btn"
              aria-label={t("common.action.dismissNotice", undefined, locale)}
              onClick={() => setNotice(null)}
            >
              <X size={14} />
            </button>
          </div>
        )}

        <div className="mt-detail-scroll" key={viewMode === "matter" ? selectedCode || "none" : viewMode}>
          {viewMode === "learning" ? (
            <MatterLearning key={practiceCode ?? "list"} initialCode={practiceCode} matters={allMatters}
              playbooks={playbooks} readOnly={Boolean(mockState)} onUpdate={applyMutationResult}
              onMap={()=>{
                setViewMode("map");
                setMobileDetailOpen(true);
                if (initialMatterCode) onClearInitialMatter?.();
              }}
              onOpen={code=>{
                setSelectedCategory(ALL_CATEGORIES);
                if (!creatingNew) setComposerText("");
                setActiveTab(allMatters.find(m=>m.code===code)?.statusGate==="resolved" ? "resolved" : "active");
                void openDetail(code,{fromUserClick:true});
              }}
              onNew={()=>{
                setRailCollapsed(false);
                setMobileDetailOpen(false);
                setCreateAsLearning(true);
                setCreateQueueMode("proposed");
                setCreatingNew(true);
                window.requestAnimationFrame(()=>composerRef.current?.focus());
              }} />
          ) : viewMode === "briefing" ? (
            loading && !snapshot ? (
              <div className="mt-calm-empty">
                <p className="mt-calm-hint">{t("common.status.loading", undefined, locale)}</p>
              </div>
            ) : !hasAnyRecords ? (
              <div className="mt-calm-empty">
                <p className="mt-calm-hint">{t("matters.empty.hint", undefined, locale)}</p>
              </div>
            ) : (
              renderBriefingCanvas()
            )
          ) : viewMode === "map" ? (
            loading && !snapshot ? (
              <div className="mt-calm-empty">
                <p className="mt-calm-hint">{t("common.status.loading", undefined, locale)}</p>
              </div>
            ) : LazyMatterRelationsMap ? (
              <LazyMatterRelationsMap
                matters={mapMatters}
                onSelectMatter={(code: string) => void openDetail(code, { fromUserClick: true })}
              />
            ) : mapChunkError ? (
              <div className="mt-calm-empty" role="alert">
                <p className="mt-calm-hint">
                  {locale === "zh-CN" ? "关系图加载失败，请重试。" : "Could not load relations map. Please retry."}
                </p>
                <button type="button" className="mt-btn" onClick={retryMapChunk}>
                  {t("common.action.retry", undefined, locale)}
                </button>
              </div>
            ) : (
              <div className="mt-calm-empty">
                <p className="mt-calm-hint">{t("common.status.loading", undefined, locale)}</p>
              </div>
            )
          ) : !selectedCode || (!detailLoading && !activeMatter) ? (
            <div className="mt-calm-empty">
              <p className="mt-calm-hint">
                {t(
                  !firstInView && hasAnyRecords && activeTab !== "unassigned"
                    ? "matters.empty.filtered"
                    : "matters.empty.selectPrompt",
                  undefined,
                  locale,
                )}
              </p>
            </div>
          ) : detailLoading && !activeMatter ? (
            <div className="mt-calm-empty">
              <p className="mt-calm-hint">{t("common.status.loading", undefined, locale)}</p>
            </div>
          ) : (
            activeMatter &&
            heroStatus && (
              <div className="mt-detail-canvas">
                <header className="mt-hero">
                  <h1 className="mt-hero-title">{activeMatter.displayTitle}</h1>
                  <div className="mt-hero-meta-row">
                    <span className={`mt-hero-status${heroStatus.isAttention ? " is-attention" : ""}`}>
                      {heroStatus.label}
                    </span>
                    {activeMatter.visibility === "local_only" && (
                      <span className="mt-live-badge">
                        {t("matters.badge.localOnly", undefined, locale)}
                      </span>
                    )}
                  </div>

                  {activeMatter.currentBrief && (
                    <p className="mt-lead-prose">{activeMatter.currentBrief}</p>
                  )}
                  <MatterBrief
                    key={activeMatter.id}
                    matter={activeMatter}
                    review={review}
                    source={review && renderRefJumpLink(review.rawRef)}
                    date={review ? formatEpochDotTime(review.occurredAt ?? review.createdAt, locale) : ""}
                    playbooks={playbooks}
                    playbooksDir={playbooksDir}
                    mockState={mockState}
                    busy={busy}
                    onSaveDefaultPlaybook={handleSaveDefaultPlaybook}
                    onSaveCustomPlaybook={handleSaveCustomPlaybook}
                    onDeleteCustomPlaybook={handleDeleteCustomPlaybook}
                  />
                  {activeMatter.doneWhen && (
                    <p className="mt-done-line">
                      <strong>{t("matters.drawer.doneWhenPrefix", undefined, locale)}</strong>
                      {" · "}
                      {activeMatter.doneWhen}
                    </p>
                  )}
                  {((activeMatter.links && activeMatter.links.length > 0) || activeMatter.reviewDueDate) && (
                    <div className="mt-hero-links-strip" data-slot="matter-hero-links">
                      {(activeMatter.links || []).slice(0, 4).map((lnk) => (
                        <button
                          key={`${lnk.relation}:${lnk.direction}:${lnk.targetCode}`}
                          type="button"
                          className="mt-link-chip"
                          onClick={() => void openDetail(lnk.targetCode, { fromUserClick: true })}
                        >
                          <Link2 size={11} aria-hidden="true" />
                          <span className="mt-link-chip-kind">
                            {lnk.relation === "prereq"
                              ? lnk.direction === "outgoing"
                                ? t("matters.links.group.prereqOut", undefined, locale)
                                : t("matters.links.group.prereqIn", undefined, locale)
                              : lnk.relation === "supports"
                                ? lnk.direction === "outgoing"
                                  ? t("matters.links.group.supportsOut", undefined, locale)
                                  : t("matters.links.group.supportsIn", undefined, locale)
                                : t("matters.links.group.related", undefined, locale)}
                          </span>
                          <span className="mt-link-chip-title">{lnk.targetTitle}</span>
                        </button>
                      ))}
                      {activeMatter.reviewDueDate && (
                        <button
                          type="button"
                          className={`mt-link-chip${activeMatter.isReviewDue ? " is-due" : ""}`}
                          onClick={() => setInlineDrawer("links")}
                        >
                          <RotateCcw size={11} aria-hidden="true" />
                          <span>
                            {activeMatter.isReviewDue
                              ? t(
                                  "matters.review.dueToday",
                                  { n: activeMatter.reviewIntervalDays || 1 },
                                  locale,
                                )
                              : t(
                                  "matters.review.scheduled",
                                  {
                                    date: activeMatter.reviewDueDate,
                                    n: activeMatter.reviewIntervalDays || 1,
                                  },
                                  locale,
                                )}
                          </span>
                        </button>
                      )}
                    </div>
                  )}
                </header>

                {!activeMatter.isGrounded && activeMatter.statusGate !== "resolved" && (
                  <div className="mt-unverified-strip" data-slot="ungrounded-callout">
                    <span>{t("matters.drawer.ungroundedNote", undefined, locale)}</span>
                    <button
                      type="button"
                      className="mt-btn"
                      onClick={() => noteInputRef.current?.focus()}
                    >
                      {t("matters.drawer.verifyNow", undefined, locale)}
                    </button>
                  </div>
                )}

                {review && activeMatter.adaptiveBlock?.kind === "takeaways" ? (
                  activeMatter.nextAction && (
                    <p className="mt-lead-prose">
                      <strong>{t("matters.drawer.fieldNextAction", undefined, locale)}</strong>
                      {" · "}{activeMatter.nextAction}
                    </p>
                  )
                ) : renderAdaptiveBlock(activeMatter, activeMatter.adaptiveBlock)}

                {LazyMatterGoalPanel ? (
                  <LazyMatterGoalPanel
                    key={activeMatter.code}
                    matter={activeMatter}
                    mockState={mockState}
                    onJumpToSessionTurn={onJumpToSessionTurn}
                  />
                ) : goalChunkError ? (
                  <div className="state-panel" role="alert">
                    <p>
                      {locale === "zh-CN"
                        ? "目标面板加载失败，请重试。"
                        : "Could not load the goal panel. Please retry."}
                    </p>
                    <button type="button" className="mt-btn" onClick={retryGoalChunk}>
                      {t("common.action.retry", undefined, locale)}
                    </button>
                  </div>
                ) : null}

                <div className="mt-dot-tabs" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    data-detail-tab="files"
                    aria-selected={inlineDrawer === "files"}
                    className={`mt-dot-tab${inlineDrawer === "files" ? " is-active" : ""}`}
                    onClick={() => setInlineDrawer((prev) => (prev === "files" ? null : "files"))}
                  >
                    <span>{t("matters.tab.files", undefined, locale)}</span>
                    {activeMatter.sources.length > 0 && (
                      <span className="mt-dot-tab-num">{activeMatter.sources.length}</span>
                    )}
                  </button>

                  <button
                    type="button"
                    role="tab"
                    data-detail-tab="sessions"
                    aria-selected={inlineDrawer === "sessions"}
                    className={`mt-dot-tab${inlineDrawer === "sessions" ? " is-active" : ""}`}
                    onClick={() => setInlineDrawer((prev) => (prev === "sessions" ? null : "sessions"))}
                  >
                    <span>{t("matters.tab.sessions", undefined, locale)}</span>
                    {activeMatter.linkedSessions.length > 0 && (
                      <span className="mt-dot-tab-num">{activeMatter.linkedSessions.length}</span>
                    )}
                  </button>

                  <button
                    type="button"
                    role="tab"
                    data-detail-tab="links"
                    aria-selected={inlineDrawer === "links"}
                    className={`mt-dot-tab${inlineDrawer === "links" ? " is-active" : ""}`}
                    onClick={() => setInlineDrawer((prev) => (prev === "links" ? null : "links"))}
                  >
                    <span>{t("matters.tab.links", undefined, locale)}</span>
                    {((activeMatter.links?.length ?? 0) > 0 || activeMatter.isReviewDue) && (
                      <span className="mt-dot-tab-num">
                        {activeMatter.links?.length || "!"}
                      </span>
                    )}
                  </button>

                  <button
                    type="button"
                    role="tab"
                    data-detail-tab="customize"
                    aria-selected={inlineDrawer === "customize"}
                    className={`mt-dot-tab${inlineDrawer === "customize" ? " is-active" : ""}`}
                    onClick={() => setInlineDrawer((prev) => (prev === "customize" ? null : "customize"))}
                  >
                    <span>{t("matters.tab.customize", undefined, locale)}</span>
                  </button>

                  {inlineDrawer !== null && (
                    <button
                      type="button"
                      role="tab"
                      data-detail-tab="activity"
                      aria-selected={false}
                      className="mt-dot-tab"
                      onClick={() => setInlineDrawer(null)}
                    >
                      <span>{t("matters.tab.activity", undefined, locale)}</span>
                    </button>
                  )}
                </div>

                {/* Inline Drawer: Files & Local Branch Scan */}
                {inlineDrawer === "files" && (
                  <section className="mt-inline-drawer" data-slot="matter-sources-section">
                    <div className="mt-section-head">
                      <h2 className="mt-section-heading">
                        {t("matters.drawer.sourcesTitle", undefined, locale)}
                      </h2>
                      <button
                        type="button"
                        className="mt-mode-pill is-active"
                        data-action="toggle-discover"
                        onClick={handleToggleDiscoverPanel}
                      >
                        {discoverOpen
                          ? t("matters.drawer.discoverClose", undefined, locale)
                          : t("matters.drawer.discoverBtn", undefined, locale)}
                      </button>
                    </div>

                    {discoverOpen && (
                      <div className="mt-discover-panel" data-slot="matter-discover-panel">
                        <form
                          className="mt-discover-bar"
                          onSubmit={(e) => {
                            e.preventDefault();
                            void runDiscoveryScan(discoverQuery, activeMatter);
                          }}
                        >
                          <input
                            type="text"
                            className="mt-discover-input"
                            value={discoverQuery}
                            onChange={(e) => setDiscoverQuery(e.target.value)}
                            placeholder={t("matters.drawer.discoverPlaceholder", undefined, locale)}
                          />
                          <button
                            type="submit"
                            className="mt-btn"
                            disabled={discoverBusy || discoverQuery.trim().length < 2}
                          >
                            {t("matters.drawer.discoverScan", undefined, locale)}
                          </button>
                        </form>

                        {discoverBusy ? (
                          <p className="mt-calm-hint">{t("common.status.loading", undefined, locale)}</p>
                        ) : discoverData &&
                          discoverData.branches.length === 0 &&
                          discoverData.docs.length === 0 &&
                          discoverData.sessions.length === 0 ? (
                          <p className="mt-calm-hint">
                            {t("matters.drawer.discoverEmpty", undefined, locale)}
                          </p>
                        ) : (
                          discoverData && (
                            <>
                              {discoverData.branches.length > 0 && (
                                <div className="mt-discover-group">
                                  <span className="mt-discover-group-title">
                                    {t("matters.drawer.discoverBranches", undefined, locale)}
                                  </span>
                                  {discoverData.branches.map((br) => {
                                    const k = buildSourceKey(br);
                                    return (
                                      <label key={k} className="mt-discover-item">
                                        <input
                                          type="checkbox"
                                          checked={Boolean(pickedSources[k])}
                                          onChange={(e) =>
                                            setPickedSources((prev) => ({
                                              ...prev,
                                              [k]: e.target.checked,
                                            }))
                                          }
                                        />
                                        <span className="mt-discover-item-text">
                                          <span className="mt-discover-item-title">{br.label}</span>
                                          {br.note && <span className="mt-discover-item-sub">{br.note}</span>}
                                        </span>
                                      </label>
                                    );
                                  })}
                                </div>
                              )}

                              {discoverData.docs.length > 0 && (
                                <div className="mt-discover-group">
                                  <span className="mt-discover-group-title">
                                    {t("matters.drawer.discoverDocs", undefined, locale)}
                                  </span>
                                  {discoverData.docs.map((doc) => {
                                    const k = buildSourceKey(doc);
                                    return (
                                      <label key={k} className="mt-discover-item">
                                        <input
                                          type="checkbox"
                                          checked={Boolean(pickedSources[k])}
                                          onChange={(e) =>
                                            setPickedSources((prev) => ({
                                              ...prev,
                                              [k]: e.target.checked,
                                            }))
                                          }
                                        />
                                        <span className="mt-discover-item-text">
                                          <span className="mt-discover-item-title">{doc.label}</span>
                                          {doc.note && (
                                            <span className="mt-discover-item-sub">{doc.note}</span>
                                          )}
                                        </span>
                                      </label>
                                    );
                                  })}
                                </div>
                              )}

                              {discoverData.sessions.length > 0 && (
                                <div className="mt-discover-group">
                                  <span className="mt-discover-group-title">
                                    {t("matters.drawer.discoverSessions", undefined, locale)}
                                  </span>
                                  {discoverData.sessions.map((sess) => (
                                    <label key={sess.sessionId} className="mt-discover-item">
                                      <input
                                        type="checkbox"
                                        checked={Boolean(pickedSessions[sess.sessionId])}
                                        onChange={(e) =>
                                          setPickedSessions((prev) => ({
                                            ...prev,
                                            [sess.sessionId]: e.target.checked,
                                          }))
                                        }
                                      />
                                      <span className="mt-discover-item-text">
                                        <span className="mt-discover-item-title">
                                          [{sess.agent}] {sess.title}
                                        </span>
                                        <span className="mt-discover-item-sub">
                                          {[sess.workspace, sess.updatedDate].filter(Boolean).join(" · ")}
                                        </span>
                                      </span>
                                    </label>
                                  ))}
                                </div>
                              )}

                              <div className="mt-discover-foot">
                                <button
                                  type="button"
                                  className="mt-btn mt-btn-primary"
                                  data-action="claim-discovered"
                                  disabled={busy || selectedClaimCount === 0}
                                  onClick={() => void handleClaimPicked()}
                                >
                                  {t("matters.drawer.discoverClaim", { n: selectedClaimCount }, locale)}
                                </button>
                              </div>
                            </>
                          )
                        )}
                      </div>
                    )}

                    {activeMatter.sources.length === 0 ? (
                      <p className="mt-calm-hint">{t("matters.drawer.sourcesEmpty", undefined, locale)}</p>
                    ) : (
                      <div className="mt-flat-list">
                        {activeMatter.sources.map((src) => {
                          const sKey = buildSourceKey(src);
                          const isPreviewOpen = sKey in openPreviews;
                          return (
                            <div key={sKey} className="mt-flat-item">
                              <div className="mt-flat-row">
                                <div className="mt-flat-left">
                                  <span className="mt-mini-tile" aria-hidden="true">
                                    {src.kind === "branch" ? (
                                      <GitBranch size={15} />
                                    ) : src.kind === "worktree" || src.kind === "repo" ? (
                                      <FolderGit2 size={15} />
                                    ) : (
                                      <FileText size={15} />
                                    )}
                                  </span>
                                  <div className="mt-flat-text">
                                    <span className="mt-flat-title">
                                      {src.displayLabel?.[locale] ||
                                        t(`matters.drawer.sourceKind.${src.kind}`, undefined, locale)}
                                    </span>
                                    {src.updatedDate && <p className="mt-flat-sub">{src.updatedDate}</p>}
                                    <details className="mt-original">
                                      <summary>{t("matters.drawer.evidence", undefined, locale)}</summary>
                                      <p>{src.label}</p>
                                      {src.path && <p>{src.path}</p>}
                                      {src.note && <p>{src.note}</p>}
                                      {src.commitSha && <p>{src.commitSha}</p>}
                                    </details>
                                  </div>
                                </div>
                                <div className="mt-flat-right">
                                  {src.liveStatus &&
                                    src.liveStatus !== "unknown" &&
                                    !(src.previewable && src.liveStatus === "present") && (
                                      <span className={`mt-live-badge${sourceStatusTone(src.liveStatus)}`}>
                                        {t(`matters.source.${src.liveStatus}`, undefined, locale)}
                                      </span>
                                    )}
                                  {src.previewable && src.path && (
                                    <button
                                      type="button"
                                      className="mt-btn mt-btn-quiet"
                                      disabled={previewBusyKey === sKey}
                                      onClick={() => void handleTogglePathPreview(sKey, src.path)}
                                    >
                                      {isPreviewOpen
                                        ? t("matters.drawer.sourceHidePreview", undefined, locale)
                                        : t("matters.drawer.sourcePreview", undefined, locale)}
                                    </button>
                                  )}
                                </div>
                              </div>
                              {isPreviewOpen && <pre className="mt-source-preview">{openPreviews[sKey]}</pre>}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </section>
                )}

                {/* Inline Drawer: Linked Conversations & External Web Chats */}
                {inlineDrawer === "sessions" && (
                  <section className="mt-inline-drawer" data-slot="matter-linked-sessions-section">
                    <div className="mt-section-head">
                      <h2 className="mt-section-heading">
                        {t("matters.drawer.linkedSessionsTitle", undefined, locale)}
                      </h2>
                      <button
                        type="button"
                        className="mt-btn"
                        aria-expanded={external}
                        data-action="add-external-chat"
                        onClick={() => setExternal(!external)}
                      >
                        {t(
                          external ? "matters.drawer.hideExternalBtn" : "matters.drawer.addExternalBtn",
                          undefined,
                          locale,
                        )}
                      </button>
                    </div>
                    {external && (
                      <form className="mt-customize-form" onSubmit={(ev) => void saveExternal(ev)}>
                        {(["source", "title", "url", "date"] as const).map((key) => {
                          const label = t(
                            {
                              source: "matters.drawer.externalSourcePlaceholder",
                              title: "matters.drawer.externalTitlePlaceholder",
                              url: "matters.drawer.externalUrlPlaceholder",
                              date: "matters.drawer.externalDate",
                            }[key],
                            undefined,
                            locale,
                          );
                          return (
                            <label className="mt-field" key={key}>
                              <span className="mt-field-label">{label}</span>
                              <input
                                className="mt-field-input"
                                type={key === "url" || key === "date" ? key : "text"}
                                required={key === "title"}
                                value={chat[key]}
                                onChange={(e) => setChat({ ...chat, [key]: e.target.value })}
                              />
                            </label>
                          );
                        })}
                        <button
                          className="mt-btn mt-btn-primary"
                          type="submit"
                          disabled={busy || !chat.title.trim()}
                        >
                          {t("matters.drawer.externalSubmit", undefined, locale)}
                        </button>
                      </form>
                    )}

                    {activeMatter.linkedSessions.length === 0 ? (
                      <p className="mt-calm-hint">
                        {t("matters.drawer.linkedSessionsEmpty", undefined, locale)}
                      </p>
                    ) : (
                      <div className="mt-flat-list">
                        {activeMatter.linkedSessions.map((sess) => (
                          <div
                            key={sess.sessionId}
                            className="mt-flat-item"
                            data-linked-session={sess.sessionId}
                          >
                            <div className="mt-flat-row">
                              <div className="mt-flat-left">
                                <div className="mt-flat-text">
                                  <span className="mt-flat-title">
                                    {chatHeadlines.get(sess.rawRef) || sess.title}
                                  </span>
                                  <p className="mt-flat-sub">
                                    {[
                                      sess.agent === "外部对话"
                                        ? t("matters.mode.external_chat", undefined, locale)
                                        : sess.agent === "飞书讨论"
                                          ? t("matters.drawer.feishu", undefined, locale)
                                          : sess.agent,
                                      sess.updatedDate,
                                      sess.note && sess.note !== sess.title ? sess.note : "",
                                    ]
                                      .filter(Boolean)
                                      .join(" · ")}
                                  </p>
                                </div>
                              </div>
                              {sess.kind === "external" ? (
                                sess.externalUrl &&
                                /^https?:\/\//i.test(sess.externalUrl) && (
                                  <a
                                    className="mt-btn"
                                    href={sess.externalUrl}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                  >
                                    {t("matters.drawer.openLink", undefined, locale)}
                                  </a>
                                )
                              ) : !sess.resolvable ? (
                                <div className="mt-flat-right">
                                  <span className="mt-flat-sub">
                                    {t("matters.drawer.noTurn", undefined, locale)}
                                  </span>
                                  {sess.turnCount && onJumpToSessionTurn && (
                                    <button
                                      className="mt-btn"
                                      type="button"
                                      onClick={() => onJumpToSessionTurn(sess.sessionId, null)}
                                    >
                                      {t("matters.drawer.openSession", undefined, locale)}
                                    </button>
                                  )}
                                </div>
                              ) : (
                                onJumpToSessionTurn && (
                                  <div className="mt-flat-right">
                                    <button
                                      type="button"
                                      className="mt-btn"
                                      data-action="open-linked-session"
                                      onClick={() => onJumpToSessionTurn(sess.sessionId, sess.turnIndex)}
                                    >
                                      <span>
                                        {sess.turnIndex
                                          ? t(
                                              sess.sessionId.startsWith("trae-summary:")
                                                ? "sessions.archive.openSummary"
                                                : "matters.drawer.openSessionTurn",
                                              { n: sess.turnIndex },
                                              locale,
                                            )
                                          : t("matters.drawer.openSession", undefined, locale)}
                                      </span>
                                      <ExternalLink size={11} aria-hidden="true" />
                                    </button>
                                  </div>
                                )
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </section>
                )}

                {/* Inline Drawer: Links & Spaced Recall */}
                {inlineDrawer === "links" && (
                  <section className="mt-inline-drawer" data-slot="matter-links-section">
                    <div className="mt-section-head">
                      <h2 className="mt-section-heading">{t("matters.links.title", undefined, locale)}</h2>
                      <button
                        type="button"
                        className="mt-btn mt-btn-quiet"
                        onClick={() => setViewMode("map")}
                      >
                        {t("matters.filter.map", undefined, locale)}
                      </button>
                    </div>

                    {(() => {
                      const links = activeMatter.links || [];
                      const groups: Array<{ key: string; label: string; items: MatterLinkItem[] }> = [
                        {
                          key: "prereqOut",
                          label: t("matters.links.group.prereqOut", undefined, locale),
                          items: links.filter((l) => l.relation === "prereq" && l.direction === "outgoing"),
                        },
                        {
                          key: "supportsOut",
                          label: t("matters.links.group.supportsOut", undefined, locale),
                          items: links.filter((l) => l.relation === "supports" && l.direction === "outgoing"),
                        },
                        {
                          key: "prereqIn",
                          label: t("matters.links.group.prereqIn", undefined, locale),
                          items: links.filter((l) => l.relation === "prereq" && l.direction === "incoming"),
                        },
                        {
                          key: "supportsIn",
                          label: t("matters.links.group.supportsIn", undefined, locale),
                          items: links.filter((l) => l.relation === "supports" && l.direction === "incoming"),
                        },
                        {
                          key: "related",
                          label: t("matters.links.group.related", undefined, locale),
                          items: links.filter((l) => l.relation === "related"),
                        },
                      ].filter((g) => g.items.length > 0);

                      const existingSet = new Set(
                        links
                          .filter((l) => l.relation === linkRelation && l.direction !== "incoming")
                          .map((l) => l.targetCode),
                      );
                      const candidateTargets = allMatters.filter(
                        (m) => m.code !== activeMatter.code && !existingSet.has(m.code),
                      );

                      return (
                        <>
                          {groups.length === 0 ? (
                            <p className="mt-calm-hint">{t("matters.links.empty", undefined, locale)}</p>
                          ) : (
                            <div className="mt-links-groups">
                              {groups.map((grp) => (
                                <div key={grp.key} className="mt-discover-group">
                                  <span className="mt-discover-group-title">{grp.label}</span>
                                  <div className="mt-flat-list">
                                    {grp.items.map((lnk) => (
                                      <div
                                        key={`${lnk.relation}:${lnk.direction}:${lnk.targetCode}`}
                                        className="mt-flat-item"
                                        data-linked-matter={lnk.targetCode}
                                      >
                                        <div className="mt-flat-row">
                                          <button
                                            type="button"
                                            className="mt-link-row-btn"
                                            onClick={() => void openDetail(lnk.targetCode, { fromUserClick: true })}
                                          >
                                            <span className="mt-flat-title">{lnk.targetTitle}</span>
                                            <span className="mt-flat-sub">
                                              {[
                                                lnk.targetCode,
                                                lnk.targetCategory,
                                                lnk.targetStatusGate === "resolved"
                                                  ? t(
                                                      lnk.targetOutcome === "achieved"
                                                        ? "matters.status.completed"
                                                        : lnk.targetOutcome === "falsified"
                                                          ? "matters.status.ruledOut"
                                                          : "matters.status.archived",
                                                      undefined,
                                                      locale,
                                                    )
                                                  : lnk.targetStatusGate === "proposed"
                                                    ? t("matters.status.suggested", undefined, locale)
                                                    : t("matters.status.inProgress", undefined, locale),
                                              ]
                                                .filter(Boolean)
                                                .join(" · ")}
                                            </span>
                                          </button>
                                          {!mockState && (
                                            <button
                                              type="button"
                                              className="mt-circle-btn"
                                              data-action="remove-matter-link"
                                              aria-label={t("matters.links.removeAria", undefined, locale)}
                                              disabled={busy}
                                              onClick={() =>
                                                void handleRemoveLink(lnk.targetCode, lnk.relation, lnk.direction)
                                              }
                                            >
                                              <X size={13} aria-hidden="true" />
                                            </button>
                                          )}
                                        </div>
                                      </div>
                                    ))}
                                  </div>
                                </div>
                              ))}
                            </div>
                          )}

                          {!mockState && (
                            <form className="mt-link-add-form" onSubmit={(e) => void handleAddLink(e)}>
                              <select
                                className="mt-assign-select"
                                aria-label={t("matters.links.addRelationAria", undefined, locale)}
                                value={linkRelation}
                                onChange={(e) => setLinkRelation(e.target.value as MatterLinkRelation)}
                              >
                                <option value="prereq">{t("matters.links.opt.prereq", undefined, locale)}</option>
                                <option value="supports">{t("matters.links.opt.supports", undefined, locale)}</option>
                                <option value="related">{t("matters.links.opt.related", undefined, locale)}</option>
                              </select>
                              <select
                                className="mt-assign-select"
                                aria-label={t("matters.links.addTargetAria", undefined, locale)}
                                value={linkTargetCode}
                                onChange={(e) => setLinkTargetCode(e.target.value)}
                              >
                                <option value="">{t("matters.links.selectTarget", undefined, locale)}</option>
                                {candidateTargets.map((cand) => (
                                  <option key={cand.id} value={cand.code}>
                                    {cand.displayTitle.slice(0, 40)} ({cand.code})
                                  </option>
                                ))}
                              </select>
                              <button
                                type="submit"
                                className="mt-btn mt-btn-primary"
                                data-action="add-matter-link"
                                disabled={busy || !linkTargetCode}
                              >
                                {t("matters.links.addBtn", undefined, locale)}
                              </button>
                            </form>
                          )}
                        </>
                      );
                    })()}

                    <div className="mt-review-panel" data-slot="matter-review-panel">
                      <div className="mt-section-head">
                        <h2 className="mt-section-heading">{t("matters.review.title", undefined, locale)}</h2>
                        {(activeMatter.reviewCount ?? 0) > 0 && (
                          <span className="mt-flat-sub">
                            {t("matters.review.count", { n: activeMatter.reviewCount || 0 }, locale)}
                          </span>
                        )}
                      </div>
                      <p className="mt-flat-sub">
                        {!activeMatter.reviewDueDate
                          ? t("matters.review.offHint", undefined, locale)
                          : activeMatter.isReviewDue
                            ? t("matters.review.dueToday", { n: activeMatter.reviewIntervalDays || 1 }, locale)
                            : t(
                                "matters.review.scheduled",
                                {
                                  date: activeMatter.reviewDueDate,
                                  n: activeMatter.reviewIntervalDays || 1,
                                },
                                locale,
                              )}
                      </p>
                      {!mockState && activeMatter.reviewDueDate && (
                        <input
                          type="text"
                          className="mt-field-input"
                          value={reviewNote}
                          onChange={(e) => setReviewNote(e.target.value)}
                          placeholder={t("matters.review.notePlaceholder", undefined, locale)}
                          aria-label={t("matters.review.notePlaceholder", undefined, locale)}
                        />
                      )}
                      <div className="mt-review-actions">
                        {!activeMatter.reviewDueDate ? (
                          <button
                            type="button"
                            className="mt-btn mt-btn-primary"
                            data-action="schedule-review"
                            disabled={busy || Boolean(mockState)}
                            onClick={() => void handleReviewAction(activeMatter.code, "schedule")}
                          >
                            {t("matters.review.schedule", undefined, locale)}
                          </button>
                        ) : (
                          <>
                            <button
                              type="button"
                              className="mt-btn mt-btn-primary"
                              data-action="review-pass"
                              disabled={busy || Boolean(mockState)}
                              onClick={() => void handleReviewAction(activeMatter.code, "pass", reviewNote)}
                            >
                              {t("matters.review.pass", undefined, locale)}
                            </button>
                            <button
                              type="button"
                              className="mt-btn"
                              data-action="review-miss"
                              disabled={busy || Boolean(mockState)}
                              onClick={() => void handleReviewAction(activeMatter.code, "miss", reviewNote)}
                            >
                              {t("matters.review.miss", undefined, locale)}
                            </button>
                            <button
                              type="button"
                              className="mt-btn mt-btn-quiet"
                              data-action="review-clear"
                              disabled={busy || Boolean(mockState)}
                              onClick={() => void handleReviewAction(activeMatter.code, "clear")}
                            >
                              {t("matters.review.pause", undefined, locale)}
                            </button>
                          </>
                        )}
                      </div>
                    </div>
                  </section>
                )}

                {/* Inline Drawer: Edit Fields */}
                {inlineDrawer === "customize" && (
                  <form
                    className="mt-inline-drawer mt-customize-form"
                    data-slot="matter-status-card"
                    onSubmit={(e) => void handleSaveCustomize(e)}
                  >
                    <label className="mt-field">
                      <span className="mt-field-label">
                        {t("matters.drawer.fieldNextAction", undefined, locale)}
                      </span>
                      <input
                        className="mt-field-input"
                        name="nextAction"
                        required={Boolean(activeMatter.needsMeReason)}
                        value={edits.nextAction ?? activeMatter.nextAction ?? ""}
                        placeholder={t("matters.drawer.nextActionPlaceholder", undefined, locale)}
                        onChange={(e) => edit("nextAction", e.target.value)}
                      />
                    </label>
                    <div className="mt-field-grid">
                      <label className="mt-field">
                        <span className="mt-field-label">
                          {t("matters.drawer.categoryLabel", undefined, locale)}
                        </span>
                        <input
                          type="text"
                          className="mt-field-input"
                          value={edits.category ?? activeMatter.category ?? ""}
                          onChange={(e) => edit("category", e.target.value)}
                          placeholder={t("matters.drawer.categoryPlaceholder", undefined, locale)}
                        />
                      </label>

                      <label className="mt-field">
                        <span className="mt-field-label">
                          {t("matters.drawer.projectLabel", undefined, locale)}
                        </span>
                        <input
                          type="text"
                          className="mt-field-input"
                          value={edits.projectGroup ?? activeMatter.projectGroup ?? ""}
                          onChange={(e) => edit("projectGroup", e.target.value)}
                          placeholder={t("matters.drawer.projectPlaceholder", undefined, locale)}
                        />
                      </label>
                    </div>

                    <label className="mt-field">
                      <span className="mt-field-label">
                        {t("matters.drawer.fieldNext", undefined, locale)}
                      </span>
                      <textarea
                        className="mt-field-textarea"
                        value={edits.currentBrief ?? activeMatter.currentBrief ?? ""}
                        onChange={(e) => edit("currentBrief", e.target.value)}
                        placeholder={t("matters.drawer.nextPlaceholder", undefined, locale)}
                      />
                    </label>

                    <label className="mt-field">
                      <span className="mt-field-label">
                        {t("matters.drawer.fieldDoneWhen", undefined, locale)}
                      </span>
                      <input
                        type="text"
                        className="mt-field-input"
                        value={edits.doneWhen ?? activeMatter.doneWhen ?? ""}
                        onChange={(e) => edit("doneWhen", e.target.value)}
                        placeholder={t("matters.drawer.doneWhenPlaceholder", undefined, locale)}
                      />
                    </label>

                    <label className="mt-field">
                      <span className="mt-field-label">
                        {t("matters.drawer.fieldResume", undefined, locale)}
                      </span>
                      <input
                        type="text"
                        className="mt-field-input"
                        value={edits.resumePoint ?? activeMatter.resumePoint ?? ""}
                        onChange={(e) => edit("resumePoint", e.target.value)}
                        placeholder={t("matters.drawer.resumePlaceholder", undefined, locale)}
                      />
                    </label>

                    <div className="mt-customize-actions">
                      <span className="mt-breadcrumb">
                        {activeMatter.code}
                        {activeMatter.scopeHint ? ` · ${activeMatter.scopeHint}` : ""}
                      </span>
                      <button type="submit" className="mt-btn mt-btn-primary" disabled={busy}>
                        {t("matters.action.save", undefined, locale)}
                      </button>
                    </div>
                  </form>
                )}

                {/* Compact Chronological Context History */}
                <section className="mt-progress-section" data-slot="matter-progress-stepper">
                  <div className="mt-section-head">
                    <h2 className="mt-section-heading">
                      {t("matters.drawer.timelineTitle", undefined, locale)}
                    </h2>
                    {hasRoutineTraces && !historyKind && (
                      <button
                        type="button"
                        className="mt-mode-pill is-active"
                        data-action="toggle-timeline-filter"
                        onClick={() => setKeyOnly((prev) => !prev)}
                      >
                        {keyOnly
                          ? t("matters.drawer.filterAll", { n: detailTraces.length }, locale)
                          : t("matters.drawer.filterKey", undefined, locale)}
                      </button>
                    )}
                  </div>

                  <HistoryFilter value={historyKind} onSelect={setHistoryKind} traces={detailTraces} />
                  <div className="mt-stepper">
                    {(historyKind ? detailTraces.filter(tr => tr.kind === historyKind) : [...visibleTraces]).reverse().map((tr) => {
                      const isAttentionStep = tr.kind === "blocker";
                      const isDangerStep = tr.kind === "dead_end";
                      const nodeTone = isAttentionStep
                        ? " is-attention"
                        : isDangerStep
                          ? " is-danger"
                          : "";
                      const { headline, body } = splitTraceHeadlineAndBody(
                        tr.idempotencyKey?.startsWith("claim-session:")
                          ? t("matters.drawer.linked", undefined, locale)
                          : tr.summary,
                      );

                      return (
                        <div key={tr.id} className="mt-step" data-trace-id={tr.id}>
                          <span className={`mt-step-node${nodeTone}`} aria-hidden="true">
                            {isAttentionStep || isDangerStep ? (
                              <span>!</span>
                            ) : (
                              <Check size={12} strokeWidth={2.5} />
                            )}
                          </span>
                          <div className="mt-step-body">
                            <p className="mt-step-headline">{headline}</p>
                            {body && <p className="mt-step-detail">{body}</p>}
                            {tr.originalSummary && (
                              <details className="mt-original">
                                <summary>{t("matters.drawer.original", undefined, locale)}</summary>
                                <p>{tr.originalSummary}</p>
                              </details>
                            )}
                            <div className="mt-step-meta">
                              <span>{formatEpochDotTime(tr.occurredAt ?? tr.createdAt, locale)}</span>
                              {renderRefJumpLink(tr.rawRef)}
                            </div>
                          </div>
                        </div>
                      );
                    })}

                    <div className="mt-step" data-slot="step-task-started">
                      <span className="mt-step-node" aria-hidden="true">
                        <Check size={12} strokeWidth={2.5} />
                      </span>
                      <div className="mt-step-body">
                        <p className="mt-step-headline">
                          {t("matters.drawer.taskStarted", undefined, locale)}
                        </p>
                        <div className="mt-step-meta">
                          <span>{formatEpochDotTime(activeMatter.createdAt, locale)}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                </section>
              </div>
            )
          )}
        </div>

        {/* Single Natural-Language Conversational Composer (Zero 6-enum mode bar) */}
        {viewMode === "matter" && activeMatter && (
          <div className="mt-detail-dock">
            <div className="mt-dock-inner">
              {activeMatter.statusGate === "resolved" ? (
                <div className="mt-dock-resolved">
                  <span className="mt-flat-sub">{heroStatus?.label}</span>
                  <button
                    type="button"
                    className="mt-btn"
                    disabled={busy}
                    onClick={() => void handleFocusAction(activeMatter.code, "reopen")}
                  >
                    {t("matters.action.reopen", undefined, locale)}
                  </button>
                </div>
              ) : (
                <form className="mt-composer" onSubmit={(e) => void handleNoteSubmit(e)}>
                  <input
                    ref={noteInputRef}
                    type="text"
                    className="mt-composer-input"
                    value={noteInput}
                    onChange={(e) => setNoteInput(e.target.value)}
                    placeholder={t("matters.note.placeholder", undefined, locale)}
                    aria-label={t("matters.note.placeholder", undefined, locale)}
                  />
                  <button
                    type="submit"
                    className="mt-circle-btn is-send"
                    data-action="append-trace"
                    aria-label={t("matters.note.sendAria", undefined, locale)}
                    disabled={busy || !noteInput.trim()}
                  >
                    <ArrowUp size={14} aria-hidden="true" />
                  </button>
                </form>
              )}
            </div>
          </div>
        )}
      </div>
    </section>
  );
});
