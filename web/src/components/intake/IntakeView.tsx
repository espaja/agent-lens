import "../../i18n/registerIntake";
import { fetchBoundHistory, fetchCheckupHistory } from "../../api/checkupClient";
import type { RegressionRepo } from "../../types/checkup";
import { regressionProposal, regressionPrompt } from "../../utils/regressionReview";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import {
  AlertTriangle,
  ArrowLeft,
  Bookmark,
  Check,
  CheckCircle2,
  ClipboardCopy,
  ExternalLink,
  FolderPlus,
  RefreshCw,
  Scale,
  Search,
  ShieldAlert,
  Sparkles,
  X,
} from "lucide-react";
import {
  evaluateIntake,
  fetchIntakeEvaluationDetail,
  fetchIntakeEvaluations,
  fetchIntakeProjects,
  registerIntakeProject,
  updateIntakeStatus,
} from "../../api/intakeClient";
import { t, useLocale } from "../../i18n/locale";
import type {
  IntakeDiscoveredWorkspace,
  IntakeEvaluateResponse,
  IntakeEvaluationItem,
  IntakeInferenceCapabilities,
  IntakePainEntry,
  IntakeProjectItem,
  IntakeStatus,
  IntakeVerdict,
  IntakeWakeupItem,
} from "../../types/intake";
import { useDialogSurface } from "../ui/useDialogSurface";
import { useRovingTabs } from "../ui/useRovingTabs";

export interface IntakeViewProps {
  mockState: string | null;
  onExitToMatters: () => void;
}

type IntakeFilterTab = "ALL" | "PENDING_HANDOFF" | "DEFERRED" | "NEEDS_PASTE" | "ARCHIVED";

const FILTER_TABS: readonly IntakeFilterTab[] = [
  "ALL",
  "PENDING_HANDOFF",
  "DEFERRED",
  "NEEDS_PASTE",
  "ARCHIVED",
];

const EMPTY_COUNTS: Record<IntakeStatus, number> = {
  NEEDS_PASTE: 0,
  PENDING_HANDOFF: 0,
  ADOPTED: 0,
  ARCHIVED_COVERED: 0,
  DEFERRED: 0,
  ARCHIVED_REJECTED: 0,
};

function decodeBookmarkletClip(): { url?: string; raw_text?: string; focus_hint?: string } | null {
  if (typeof window === "undefined") return null;
  const hash = window.location.hash || "";
  if (hash.startsWith("#clip=")) {
    const b64url = hash.slice("#clip=".length).trim();
    if (!b64url) return null;
    try {
      const b64 = b64url.replace(/-/g, "+").replace(/_/g, "/");
      const pad = b64.length % 4 === 0 ? "" : "=".repeat(4 - (b64.length % 4));
      const binary = window.atob(b64 + pad);
      const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
      const jsonStr = new TextDecoder().decode(bytes);
      const parsed: unknown = JSON.parse(jsonStr);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const obj = parsed as Record<string, unknown>;
        return {
          url: typeof obj.url === "string" ? obj.url : undefined,
          raw_text: typeof obj.raw_text === "string" ? obj.raw_text : undefined,
          focus_hint: typeof obj.focus_hint === "string" ? obj.focus_hint : undefined,
        };
      }
    } catch {
      return null;
    }
  }
  const params = new URLSearchParams(window.location.search);
  const qUrl = params.get("url")?.trim();
  const qFocus = params.get("focus_hint")?.trim() || params.get("focus")?.trim();
  if (qUrl || qFocus) {
    return { url: qUrl || undefined, focus_hint: qFocus || undefined };
  }
  return null;
}

function verdictTone(verdict: IntakeVerdict | null, status: IntakeStatus): "ready" | "attention" | "danger" | "info" {
  if (status === "NEEDS_PASTE") return "attention";
  if (verdict === "APPLY") return "ready";
  if (verdict === "PARTIAL") return "info";
  if (verdict === "SKIP_DEFER") return "attention";
  if (verdict === "KEEP_CURRENT") return "info";
  return "danger";
}

function shortSourceHost(url: string): string {
  if (!url) return "pasted://inline";
  try {
    const parsed = new URL(url);
    const path = parsed.pathname.replace(/\/+$/, "");
    return `${parsed.hostname}${path}`.slice(0, 64);
  } catch {
    return url.slice(0, 64);
  }
}

export function IntakeView({ mockState, onExitToMatters }: IntakeViewProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [reviewParams] = useState(() => new URLSearchParams(window.location.search));
  const reviewKey = reviewParams.get("ciReview");
  const boundReview = reviewParams.get("ciScope") === "bound";
  const seconds = reviewKey && reviewParams.get("budget") === "60" ? 60 : 15;
  const [reviewRepos, setReviewRepos] = useState<RegressionRepo[]>([]);
  const [attachTo, setAttachTo] = useState("");
  const sourceRepo = reviewRepos.find(r => r.key === reviewKey);
  const [projects, setProjects] = useState<IntakeProjectItem[]>([]);
  const [discovered, setDiscovered] = useState<IntakeDiscoveredWorkspace[]>([]);
  const [capabilities, setCapabilities] = useState<IntakeInferenceCapabilities | null>(null);
  const [bookmarkletHref, setBookmarkletHref] = useState<string>("");
  const [selectedProjectId, setSelectedProjectId] = useState<string>("");

  const [evaluations, setEvaluations] = useState<IntakeEvaluationItem[]>([]);
  const [counts, setCounts] = useState<Record<IntakeStatus, number>>(EMPTY_COUNTS);
  const [wakeups, setWakeups] = useState<IntakeWakeupItem[]>([]);
  const [activeTab, setActiveTab] = useState<IntakeFilterTab>("ALL");
  const [searchQuery, setSearchQuery] = useState<string>("");
  const [selectedEvalId, setSelectedEvalId] = useState<string>("");
  const [pinnedEvaluation, setPinnedEvaluation] = useState<IntakeEvaluationItem | null>(null);
  const [mobileDetailOpen, setMobileDetailOpen] = useState<boolean>(false);

  // Submission composer state (preserved across EN <-> zh-CN locale changes)
  const [urlInput, setUrlInput] = useState<string>("");
  const [focusInput, setFocusInput] = useState<string>("");
  const [rawTextInput, setRawTextInput] = useState(() => reviewKey ? regressionProposal(zh, seconds) : "");
  const [showRawText, setShowRawText] = useState(Boolean(reviewKey));
  const [clipBanner, setClipBanner] = useState<boolean>(false);

  // Detail pane state (paste drafts scoped per evaluation ID)
  const [pasteDraftsById, setPasteDraftsById] = useState<Record<string, string>>({});
  const [dryRunResult, setDryRunResult] = useState<IntakeEvaluateResponse | null>(null);
  const [lastCachedHit, setLastCachedHit] = useState<boolean>(false);
  const [painClosureNotice, setPainClosureNotice] = useState<{
    evaluationId: string;
    hints: IntakePainEntry[];
  } | null>(null);
  const [copiedKey, setCopiedKey] = useState<string>("");

  const selectedProjectIdRef = useRef<string>(selectedProjectId);
  selectedProjectIdRef.current = selectedProjectId;
  const pinnedEvalIdRef = useRef<string>(pinnedEvaluation?.evaluation_id || "");
  pinnedEvalIdRef.current = pinnedEvaluation?.evaluation_id || "";

  // Loading & errors
  const [loadingProjects, setLoadingProjects] = useState<boolean>(true);
  const [loadingList, setLoadingList] = useState<boolean>(false);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [mutatingStatus, setMutatingStatus] = useState<boolean>(false);
  const [errorMsg, setErrorMsg] = useState<string>("");

  // Dialogs
  const [registerOpen, setRegisterOpen] = useState<boolean>(false);
  const [repoPathInput, setRepoPathInput] = useState<string>("");
  const [registerError, setRegisterError] = useState<string>("");
  const [registerBusy, setRegisterBusy] = useState<boolean>(false);
  const [bookmarkletOpen, setBookmarkletOpen] = useState<boolean>(false);

  const repoInputRef = useRef<HTMLInputElement | null>(null);
  const bookmarkletCloseRef = useRef<HTMLButtonElement | null>(null);

  const registerDialog = useDialogSurface<HTMLDivElement>({
    open: registerOpen,
    onClose: () => {
      if (!registerBusy) setRegisterOpen(false);
    },
    initialFocusRef: repoInputRef,
  });

  const bookmarkletDialog = useDialogSurface<HTMLDivElement>({
    open: bookmarkletOpen,
    onClose: () => setBookmarkletOpen(false),
    initialFocusRef: bookmarkletCloseRef,
  });

  const filterTabs = useRovingTabs<IntakeFilterTab>({
    tabs: FILTER_TABS,
    activeTab,
    onSelect: (tab) => setActiveTab(tab),
    hasPanel: false,
  });

  // Decode Bookmarklet clip once on mount
  useEffect(() => {
    if (reviewKey) return;
    const clip = decodeBookmarkletClip();
    if (!clip) return;
    if (clip.url) setUrlInput(clip.url);
    if (clip.focus_hint) setFocusInput(clip.focus_hint);
    if (clip.raw_text) {
      setRawTextInput(clip.raw_text);
      setShowRawText(true);
    }
    setClipBanner(true);
    if (typeof window !== "undefined" && window.location.hash.startsWith("#clip=")) {
      window.history.replaceState(
        window.history.state,
        "",
        `${window.location.pathname}${window.location.search}`,
      );
    }
  }, []);

  const loadProjects = useCallback(
    async (signal?: AbortSignal) => {
      setLoadingProjects(true);
      try {
        const [res, view] = await Promise.all([
          fetchIntakeProjects({ mockState, signal }),
          reviewKey ? (boundReview ? fetchBoundHistory : fetchCheckupHistory)(mockState, signal).catch(() => null) : null,
        ]);
        if (signal?.aborted) return;
        const repos = view?.regressionReview?.repos ?? [];
        const target = repos.find(r => r.key === reviewKey);
        if (reviewKey) {
          setReviewRepos(repos);
          if (target) setRepoPathInput(target.root);
        }
        setProjects(res.projects);
        setDiscovered(res.discovered);
        setCapabilities(res.capabilities);
        setBookmarkletHref(res.bookmarkletHref);
        setSelectedProjectId((prev) => {
          if (prev && res.projects.some((p) => p.project_id === prev)) return prev;
          if (reviewKey) return res.projects.find(p => p.repo_root_path === target?.root)?.project_id ?? "";
          return res.projects[0]?.project_id || "";
        });
      } catch (err) {
        if (!signal?.aborted) {
          setErrorMsg(err instanceof Error ? err.message : String(err));
        }
      } finally {
        if (!signal?.aborted) setLoadingProjects(false);
      }
    },
    [mockState, reviewKey, boundReview],
  );

  const loadEvaluations = useCallback(
    async (projectId: string, tab: IntakeFilterTab, q: string, signal?: AbortSignal) => {
      setLoadingList(true);
      try {
        const res = await fetchIntakeEvaluations({
          projectId: projectId || undefined,
          status: tab === "ALL" ? undefined : tab,
          q: q.trim() || undefined,
          mockState,
          signal,
        });
        if (signal?.aborted) return;
        if (projectId && selectedProjectIdRef.current && selectedProjectIdRef.current !== projectId) return;
        setEvaluations(res.evaluations);
        setCounts(res.counts);
        setWakeups(res.wakeups);
        setSelectedEvalId((prev) => {
          if (prev && res.evaluations.some((e) => e.evaluation_id === prev)) return prev;
          if (prev && pinnedEvalIdRef.current === prev) return prev;
          return res.evaluations[0]?.evaluation_id || "";
        });
      } catch (err) {
        if (!signal?.aborted) {
          setErrorMsg(err instanceof Error ? err.message : String(err));
        }
      } finally {
        if (!signal?.aborted) setLoadingList(false);
      }
    },
    [mockState],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadProjects(controller.signal);
    return () => controller.abort();
  }, [loadProjects]);

  useEffect(() => {
    const controller = new AbortController();
    if (reviewKey && !selectedProjectId) return;
    const timer = window.setTimeout(() => {
      void loadEvaluations(selectedProjectId, activeTab, searchQuery, controller.signal);
    }, searchQuery.trim() ? 180 : 0);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [selectedProjectId, activeTab, searchQuery, loadEvaluations, reviewKey]);

  const activeProject = useMemo(
    () => projects.find((p) => p.project_id === selectedProjectId) ?? null,
    [projects, selectedProjectId],
  );

  const selectedEvaluation = useMemo(
    () =>
      evaluations.find((e) => e.evaluation_id === selectedEvalId) ??
      (pinnedEvaluation && pinnedEvaluation.evaluation_id === selectedEvalId
        ? pinnedEvaluation
        : null),
    [evaluations, pinnedEvaluation, selectedEvalId],
  );

  const ruleReview = selectedEvaluation?.absorption_level === "L1_RULE_OR_GATE" &&
    selectedEvaluation.status === "PENDING_HANDOFF" && selectedEvaluation.project_id === selectedProjectId &&
    selectedEvaluation.profile_hash === activeProject?.profile?.profile_hash;
  useEffect(() => {
    if (!ruleReview || reviewKey) return;
    const controller = new AbortController();
    fetchCheckupHistory(mockState, controller.signal).then(view => {
      if (!controller.signal.aborted) setReviewRepos(view.regressionReview?.repos ?? []);
    }).catch(() => setReviewRepos([]));
    return () => controller.abort();
  }, [ruleReview, reviewKey, mockState, selectedProjectId]);
  const replayRepo = ruleReview && reviewRepos.find(r => r.root === activeProject?.repo_root_path &&
    (!reviewKey || r.key === reviewKey) && r.pairs.length);
  const includeReplay = replayRepo && attachTo === selectedEvaluation?.evaluation_id;
  const contract = selectedEvaluation?.handoff_contract;
  const instructions = contract ? [
    t("intake.detail.absorbedScope", undefined, locale), contract.absorbed_scope, "",
    t("intake.detail.excludedScope", undefined, locale), contract.excluded_scope, "",
    t("intake.detail.invariants", undefined, locale), ...contract.acceptance_invariants.map(item => "- "+item),
    "", contract.agent_prompt,
  ].join("\n") : "";
  const pasteField = useRef<HTMLTextAreaElement>(null);
  const handoffField = useRef<HTMLTextAreaElement>(null);
  const pasteLength = Array.from((pasteDraftsById[selectedEvalId] || "").trim()).length;
  const agentPrompt = instructions +
    (includeReplay && replayRepo ? "\n\n" + (zh ? "仅限上述裁决允许的范围。 " : "Stay within the approved scope above. ") +
      regressionPrompt(replayRepo, zh, seconds) : "");

  useEffect(() => { setCopiedKey(""); }, [agentPrompt, dryRunResult, selectedEvalId]);
  const copyText = useCallback(async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? "" : cur)), 1800);
    } catch {
      setErrorMsg("Clipboard write unavailable.");
    }
  }, []);

  const runAdjudication = useCallback(
    async (opts: {
      url?: string;
      raw_text?: string;
      focus_hint?: string;
      dry_run?: boolean;
      force_refresh?: boolean;
      paste_recovery?: boolean;
      evaluation_id?: string;
    }) => {
      if (mockState) {
        setErrorMsg(t("intake.form.mockDisabled", undefined, locale));
        return;
      }
      const submittedProjectId = selectedProjectIdRef.current;
      if (!submittedProjectId) {
        setRegisterOpen(true);
        return;
      }
      setSubmitting(true);
      setErrorMsg("");
      setDryRunResult(null);
      setLastCachedHit(false);
      setPainClosureNotice(null);
      try {
        const res = await evaluateIntake({
          target_project_id: submittedProjectId,
          url: opts.url,
          raw_text: opts.raw_text,
          focus_hint: opts.focus_hint,
          dry_run: opts.dry_run,
          force_refresh: opts.force_refresh,
          paste_recovery: opts.paste_recovery,
          evaluation_id: opts.evaluation_id,
        });
        // Ignore stale completion if user switched away from the submitted project
        if (selectedProjectIdRef.current !== submittedProjectId) {
          return;
        }
        if (res.dryRun) {
          if (res.qualityGateTriggered || !res.prompt) {
            setErrorMsg(res.message || t("intake.detail.pasteBody", undefined, locale));
            setShowRawText(true);
            window.requestAnimationFrame(() => document.getElementById("intake-raw-textarea")?.focus());
            return;
          }
          setDryRunResult(res);
          setMobileDetailOpen(true);
          return;
        }
        setLastCachedHit(Boolean(res.cached));
        setWakeups(res.wakeups || []);
        if (res.evaluation) {
          const evId = res.evaluation.evaluation_id;
          setPinnedEvaluation(res.evaluation);
          setSelectedEvalId(evId);
          setActiveTab("ALL");
          setSearchQuery("");
          setMobileDetailOpen(true);
          setPasteDraftsById((prev) => {
            if (!(evId in prev) && !(opts.evaluation_id && opts.evaluation_id in prev)) return prev;
            const next = { ...prev };
            delete next[evId];
            if (opts.evaluation_id) delete next[opts.evaluation_id];
            return next;
          });
        }
        await Promise.all([
          loadProjects(),
          loadEvaluations(submittedProjectId, "ALL", ""),
        ]);
      } catch (err) {
        if (selectedProjectIdRef.current === submittedProjectId) {
          setErrorMsg(err instanceof Error ? err.message : String(err));
        }
      } finally {
        setSubmitting(false);
      }
    },
    [locale, loadEvaluations, loadProjects, mockState, searchQuery],
  );

  const handleSubmitForm = (e: FormEvent) => {
    e.preventDefault();
    void runAdjudication({
      url: urlInput.trim() || undefined,
      raw_text: rawTextInput.trim() || undefined,
      focus_hint: focusInput.trim() || undefined,
    });
  };

  const handleRegisterProject = async (repoPath: string) => {
    const clean = repoPath.trim();
    if (!clean) return;
    setRegisterBusy(true);
    setRegisterError("");
    try {
      const res = await registerIntakeProject(clean);
      setSelectedProjectId(res.project.project_id);
      setRepoPathInput("");
      setRegisterOpen(false);
      await loadProjects();
    } catch (err) {
      setRegisterError(err instanceof Error ? err.message : String(err));
    } finally {
      setRegisterBusy(false);
    }
  };

  const handleTransitionStatus = async (
    evaluationId: string,
    nextStatus: "ADOPTED" | "ARCHIVED_REJECTED" | "DEFERRED",
  ) => {
    if (mockState) {
      setErrorMsg(t("intake.form.mockDisabled", undefined, locale));
      return;
    }
    const submittedProjectId = selectedProjectIdRef.current;
    setMutatingStatus(true);
    setErrorMsg("");
    try {
      const res = await updateIntakeStatus(evaluationId, nextStatus);
      if (selectedProjectIdRef.current !== submittedProjectId) {
        return;
      }
      const nextHints = res.painClosureHints || [];
      if (nextStatus === "ADOPTED") {
        setPainClosureNotice(nextHints.length > 0 ? { evaluationId, hints: nextHints } : null);
        setPinnedEvaluation(res.evaluation);
        setSelectedEvalId(evaluationId);
        setActiveTab("ALL");
        await loadEvaluations(submittedProjectId, "ALL", searchQuery);
      } else {
        setPainClosureNotice((cur) => (cur?.evaluationId === evaluationId ? null : cur));
        setPinnedEvaluation((cur) => (cur?.evaluation_id === evaluationId ? null : cur));
        await loadEvaluations(submittedProjectId, activeTab, searchQuery);
      }
    } catch (err) {
      if (selectedProjectIdRef.current === submittedProjectId) {
        setErrorMsg(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setMutatingStatus(false);
    }
  };

  const totalCount =
    counts.PENDING_HANDOFF +
    counts.DEFERRED +
    counts.NEEDS_PASTE +
    counts.ADOPTED +
    counts.ARCHIVED_COVERED +
    counts.ARCHIVED_REJECTED;
  const archivedCount = counts.ADOPTED + counts.ARCHIVED_COVERED + counts.ARCHIVED_REJECTED;

  const tabCount = (tab: IntakeFilterTab): number => {
    if (tab === "ALL") return totalCount;
    if (tab === "ARCHIVED") return archivedCount;
    return counts[tab] ?? 0;
  };

  const tabLabel = (tab: IntakeFilterTab): string => {
    if (tab === "ALL") return t("intake.tabs.all", undefined, locale);
    if (tab === "PENDING_HANDOFF") return t("intake.tabs.pending", undefined, locale);
    if (tab === "DEFERRED") return t("intake.tabs.deferred", undefined, locale);
    if (tab === "NEEDS_PASTE") return t("intake.tabs.needsPaste", undefined, locale);
    return t("intake.tabs.archived", undefined, locale);
  };

  const providerBadge = useMemo(() => {
    const def = capabilities?.defaultProvider || "none";
    return t(`intake.form.provider.${def}`, undefined, locale);
  }, [capabilities, locale]);

  const discoveredWithProfile = useMemo(
    () => discovered.filter((d) => d.hasProfile),
    [discovered],
  );

  return (
    <section
      className="mt-shell intake-shell"
      data-slot="matters-view"
      data-matters-subview="intake"
      data-mobile-detail={mobileDetailOpen ? "true" : "false"}
      aria-label={t("intake.aria", undefined, locale)}
    >
      {/* Left Rail: Target Project + Intake Composer + Wakeups + Ledger Stream */}
      <aside className="intake-rail" data-slot="intake-rail">
        <div className="intake-rail-head">
          <div className="intake-subnav" role="navigation" aria-label={t("intake.aria", undefined, locale)}>
            <button
              type="button"
              className="intake-subnav-btn"
              onClick={onExitToMatters}
            >
              <ArrowLeft size={14} aria-hidden="true" />
              <span>{t("intake.nav.matters", undefined, locale)}</span>
            </button>
            <span className="intake-subnav-current">
              <Scale size={14} aria-hidden="true" />
              <span>{t("intake.nav.intake", undefined, locale)}</span>
            </span>
            <div className="intake-subnav-actions">
              <button
                type="button"
                className="intake-icon-btn"
                title={t("intake.project.bookmarklet", undefined, locale)}
                aria-label={t("intake.project.bookmarklet", undefined, locale)}
                onClick={() => setBookmarkletOpen(true)}
              >
                <Bookmark size={14} aria-hidden="true" />
              </button>
              <button
                type="button"
                className="intake-icon-btn"
                title={t("intake.project.register", undefined, locale)}
                aria-label={t("intake.project.register", undefined, locale)}
                onClick={() => {
                  setRegisterError("");
                  setRegisterOpen(true);
                }}
              >
                <FolderPlus size={14} aria-hidden="true" />
              </button>
            </div>
          </div>

          <div className="intake-project-row">
            <label className="intake-field-label" htmlFor="intake-project-select">
              {t("intake.project.label", undefined, locale)}
            </label>
            <div className="intake-project-select-wrap">
              <select
                id="intake-project-select"
                className="intake-select"
                value={selectedProjectId}
                onChange={(e) => {
                  setSelectedProjectId(e.target.value);
                  setDryRunResult(null);
                  setPainClosureNotice(null);
                  setPinnedEvaluation(null);
                  setWakeups([]);
                }}
                disabled={loadingProjects || projects.length === 0 || submitting || mutatingStatus}
              >
                {reviewKey && !selectedProjectId && projects.length > 0 && (
                  <option value="" disabled>{zh ? "请选择项目" : "Choose a project"}</option>
                )}
                {projects.length === 0 ? (
                  <option value="">{t("intake.project.none", undefined, locale)}</option>
                ) : (
                  projects.map((p) => (
                    <option key={p.project_id} value={p.project_id}>
                      {p.project_id}
                    </option>
                  ))
                )}
              </select>
              {activeProject?.profile && (
                <div className="intake-project-meta">
                  <span className="mono">
                    {t("intake.project.profileHash", { hash: activeProject.profile.profile_hash.slice(0, 8) }, locale)}
                  </span>
                  <span>·</span>
                  <span>
                    {t("intake.project.painCount", { count: activeProject.profile.pain_ledger.length }, locale)}
                  </span>
                </div>
              )}
            </div>
          </div>

          {!activeProject && !loadingProjects && !mockState && <button type="button"
            className="intake-btn is-primary intake-register" onClick={() => {
              setRegisterError("");
              setRegisterOpen(true);
            }}>
            <FolderPlus size={14} aria-hidden="true"/>
            {zh ? "先登记要评估的项目" : "Register a target project"}
          </button>}
          {reviewKey && !loadingProjects && (
            <div className="intake-banner is-info" role="status">
              <span>{sourceRepo?.label} · {sourceRepo && activeProject?.repo_root_path === sourceRepo.root
                ? zh ? "已预填静态检查方案。裁决输入不含本地提交记录。" : "Static checks proposal filled in. Local commits stay out of the review input."
                : zh ? "未匹配体检仓库。请核对项目或注册含 .backread.yaml 的仓库。" : "No matching Checkup target. Verify the project or register a repo with .backread.yaml."}</span>
            </div>
          )}
          {clipBanner && (
            <div className="intake-banner is-info" role="status">
              <span>{t("intake.form.clipLoaded", undefined, locale)}</span>
              <button
                type="button"
                className="intake-icon-btn"
                aria-label={t("intake.dialog.close", undefined, locale)}
                onClick={() => setClipBanner(false)}
              >
                <X size={13} aria-hidden="true" />
              </button>
            </div>
          )}

          {errorMsg && (
            <div className="intake-banner is-danger" role="alert">
              <span>{errorMsg}</span>
              <button
                type="button"
                className="intake-icon-btn"
                aria-label={t("intake.dialog.close", undefined, locale)}
                onClick={() => setErrorMsg("")}
              >
                <X size={13} aria-hidden="true" />
              </button>
            </div>
          )}

          {activeProject && <form className="intake-composer" onSubmit={handleSubmitForm}>
            <div className="intake-field">
              <label className="intake-field-label" htmlFor="intake-url-input">
                {t("intake.form.urlLabel", undefined, locale)}
              </label>
              <input
                id="intake-url-input"
                type="url"
                className="intake-input"
                value={urlInput}
                onChange={(e) => setUrlInput(e.target.value)}
                placeholder={t("intake.form.urlPlaceholder", undefined, locale)}
                autoComplete="off"
              />
            </div>

            <div className="intake-field">
              <label className="intake-field-label" htmlFor="intake-focus-input">
                {t("intake.form.focusLabel", undefined, locale)}
              </label>
              <input
                id="intake-focus-input"
                type="text"
                className="intake-input"
                value={focusInput}
                onChange={(e) => setFocusInput(e.target.value)}
                placeholder={t("intake.form.focusPlaceholder", undefined, locale)}
              />
            </div>

            {showRawText && (
              <div className="intake-field">
                <label className="intake-field-label" htmlFor="intake-raw-textarea">
                  {t("intake.form.rawLabel", undefined, locale)}
                </label>
                <textarea
                  id="intake-raw-textarea"
                  className="intake-textarea"
                  rows={4}
                  value={rawTextInput}
                  onChange={(e) => setRawTextInput(e.target.value)}
                  placeholder={t("intake.form.rawPlaceholder", undefined, locale)}
                />
              </div>
            )}

            <div className="intake-composer-actions">
              <button
                type="button"
                className="intake-link-btn"
                onClick={() => setShowRawText((v) => !v)}
              >
                {t(showRawText ? "intake.form.rawToggleHide" : "intake.form.rawToggleShow", undefined, locale)}
              </button>
              <div className="intake-composer-right">
                <span className="intake-provider-tag">{providerBadge}</span>
                <button
                  type="button"
                  className="intake-btn"
                  disabled={submitting || (!urlInput.trim() && !rawTextInput.trim())}
                  onClick={() =>
                    void runAdjudication({
                      url: urlInput.trim() || undefined,
                      raw_text: rawTextInput.trim() || undefined,
                      focus_hint: focusInput.trim() || undefined,
                      dry_run: true,
                    })
                  }
                >
                  {t("intake.form.dryRun", undefined, locale)}
                </button>
                <button
                  type="submit"
                  className="intake-btn is-primary"
                  disabled={submitting || (!urlInput.trim() && !rawTextInput.trim())}
                >
                  {submitting
                    ? t("intake.form.submitting", undefined, locale)
                    : t("intake.form.submit", undefined, locale)}
                </button>
              </div>
            </div>
          </form>}

          {wakeups.length > 0 && (
            <div className="intake-wakeup-box" data-slot="intake-wakeups">
              <div className="intake-wakeup-head">
                <Sparkles size={14} aria-hidden="true" />
                <span>{t("intake.wakeup.title", undefined, locale)}</span>
              </div>
              <div className="intake-wakeup-list">
                {wakeups.slice(0, 3).map((w) => (
                  <div key={w.evaluation.evaluation_id} className="intake-wakeup-row">
                    <div className="intake-wakeup-copy">
                      <span className="intake-wakeup-pains">
                        {w.matched_pains.map((p) => p.id).join(", ")}
                        {w.has_new_pain_match && (
                          <span className="intake-pill is-attention">
                            {t("intake.wakeup.newBadge", undefined, locale)}
                          </span>
                        )}
                      </span>
                      <span className="intake-wakeup-url">{shortSourceHost(w.evaluation.canonical_url)}</span>
                    </div>
                    <button
                      type="button"
                      className="intake-btn"
                      onClick={() => {
                        const targetEv = w.evaluation;
                        setSearchQuery("");
                        setActiveTab("DEFERRED");
                        setPinnedEvaluation(targetEv);
                        setSelectedEvalId(targetEv.evaluation_id);
                        setDryRunResult(null);
                        setMobileDetailOpen(true);
                        void fetchIntakeEvaluationDetail(targetEv.evaluation_id, { mockState })
                          .then((res) => {
                            if (selectedProjectIdRef.current === targetEv.project_id && res.evaluation) {
                              setPinnedEvaluation(res.evaluation);
                            }
                          })
                          .catch((err) => {
                            setErrorMsg(err instanceof Error ? err.message : String(err));
                          });
                      }}
                    >
                      {t("intake.wakeup.open", undefined, locale)}
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}

          {activeProject && <div className="intake-filter-bar">
            <div className="intake-tabs" role="tablist" aria-label={t("intake.tabs.aria", undefined, locale)}>
              {FILTER_TABS.map((tab) => (
                <button
                  key={tab}
                  type="button"
                  className={`intake-tab${activeTab === tab ? " is-active" : ""}`}
                  {...filterTabs.getTabProps(tab)}
                  onClick={() => setActiveTab(tab)}
                >
                  <span>{tabLabel(tab)}</span>
                  <span className="intake-tab-count">{tabCount(tab)}</span>
                </button>
              ))}
            </div>
            <div className="intake-search-wrap">
              <Search size={13} aria-hidden="true" className="intake-search-icon" />
              <input
                type="search"
                className="intake-search-input"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder={t("intake.search.placeholder", undefined, locale)}
                aria-label={t("intake.search.placeholder", undefined, locale)}
              />
            </div>
          </div>}
        </div>

        <div className="intake-ledger-list" data-slot="intake-ledger-list" hidden={!activeProject}>
          {!loadingList && evaluations.length === 0 ? (
            <div className="intake-empty-list">
              <p className="intake-empty-title">{t("intake.list.empty", undefined, locale)}</p>
              <p className="intake-empty-body">{t("intake.list.emptyHint", undefined, locale)}</p>
            </div>
          ) : (
            evaluations.map((ev) => {
              const isSelected = ev.evaluation_id === selectedEvalId && !dryRunResult;
              const tone = verdictTone(ev.verdict, ev.status);
              const verdictKey = ev.verdict ? `intake.verdict.${ev.verdict}` : "intake.verdict.NEEDS_PASTE";
              return (
                <button
                  key={ev.evaluation_id}
                  type="button"
                  className={`intake-card${isSelected ? " is-selected" : ""}`}
                  aria-pressed={isSelected}
                  onClick={() => {
                    setPinnedEvaluation(null);
                    setSelectedEvalId(ev.evaluation_id);
                    setDryRunResult(null);
                    setLastCachedHit(false);
                    setPainClosureNotice((cur) => (cur?.evaluationId === ev.evaluation_id ? cur : null));
                    setMobileDetailOpen(true);
                  }}
                >
                  <div className="intake-card-top">
                    <span className={`intake-pill is-${tone}`}>{t(verdictKey, undefined, locale)}</span>
                    {ev.absorption_level && ev.absorption_level !== "NONE" && (
                      <span className="intake-pill is-neutral">{ev.absorption_level}</span>
                    )}
                    {ev.clean_room_only && (
                      <span className="intake-pill is-attention">
                        {t("intake.detail.cleanRoom", undefined, locale)}
                      </span>
                    )}
                    <span className="intake-card-status">
                      {t(`intake.status.${ev.status}`, undefined, locale)}
                    </span>
                  </div>
                  <div className="intake-card-url mono">{shortSourceHost(ev.canonical_url)}</div>
                  <p className="intake-card-tldr">{ev.archive_tldr}</p>
                </button>
              );
            })
          )}
        </div>
      </aside>

      {/* Right Stage: Decision Evidence & Handoff Contract */}
      <div className="intake-stage" data-slot="intake-stage">
        <div className="intake-mobile-bar">
          <button
            type="button"
            className="intake-btn"
            onClick={() => setMobileDetailOpen(false)}
          >
            <ArrowLeft size={14} aria-hidden="true" />
            <span>{t("intake.detail.back", undefined, locale)}</span>
          </button>
        </div>

        {dryRunResult?.prompt ? (
          <article className="intake-detail">
            <header className="intake-detail-head">
              <div>
                <h2 className="intake-detail-title">{t("intake.detail.dryRunTitle", undefined, locale)}</h2>
                {dryRunResult.sourceMeta && (
                  <p className="intake-detail-sub mono">
                    {dryRunResult.sourceMeta.canonical_url} · {dryRunResult.sourceMeta.fetch_depth} ·{" "}
                    {dryRunResult.sourceMeta.license_spdx} · {dryRunResult.sourceMeta.sanitized_chars} chars
                  </p>
                )}
              </div>
              <button
                type="button"
                className="intake-btn is-primary"
                onClick={() => void copyText("dryrun", dryRunResult.prompt || "")}
              >
                {copiedKey === "dryrun" ? <Check size={14} aria-hidden="true" /> : <ClipboardCopy size={14} aria-hidden="true" />}
                <span>
                  {t(copiedKey === "dryrun" ? "intake.detail.copied" : "intake.detail.dryRunCopy", undefined, locale)}
                </span>
              </button>
            </header>
            <textarea
              readOnly
              className="intake-prompt-area"
              rows={24}
              value={dryRunResult.prompt}
              aria-label={t("intake.detail.dryRunTitle", undefined, locale)}
            />
          </article>
        ) : !selectedEvaluation ? (
          <div className="intake-empty-stage">
            {!loadingProjects && !activeProject ? (
              <>
                <h2 className="intake-detail-title">{zh ? "先选定项目，再评估做法" : "Choose a project to start a review"}</h2>
                <ol className="intake-steps">
                  <li>{zh ? "登记目标项目。读取 .backread.yaml 或 AGENTS.md 中的项目说明。" : "Register a target project. Its profile comes from .backread.yaml or AGENTS.md."}</li>
                  <li>{zh ? "添加来源链接或粘贴原文，再预览将要评估的内容。" : "Add a link or paste the source, then preview what will be evaluated."}</li>
                  <li>{zh ? "对照项目约束，查看哪些做法值得采用、哪些需要调整。评估不会改动项目文件。" : "Review what fits and what needs adapting. Evaluation leaves project files unchanged."}</li>
                </ol>
              </>
            ) : <>
            <h2 className="intake-detail-title">{t("intake.detail.emptyTitle", undefined, locale)}</h2>
            <p className="intake-prose">{t("intake.detail.emptyBody", undefined, locale)}</p>
            {activeProject?.profile ? <div className="intake-action-row">
              <button className="intake-btn" type="button" onClick={() => {
                setMobileDetailOpen(false);
                setShowRawText(true);
                window.requestAnimationFrame(() => document.getElementById("intake-raw-textarea")?.focus());
              }}>{zh ? "粘贴要借鉴的内容" : "Paste a practice to review"}</button>
            </div> : !loadingProjects && <p className="intake-prose">
              {zh ? "登记时读取仓库里的 .backread.yaml 或 AGENTS.md 项目画像。目标仓库保持只读。"
                : "Registration reads the profile from .backread.yaml or AGENTS.md and leaves the target repo unchanged."}
            </p>}
            {activeProject?.profile && (
              <details className="intake-profile-details">
                <summary>
                  {t(
                    "intake.profile.summary",
                    {
                      file: activeProject.profile.source_file,
                      hash: activeProject.profile.profile_hash.slice(0, 10),
                    },
                    locale,
                  )}
                </summary>
                <ProfileSummaryBlock profile={activeProject.profile} locale={locale} />
              </details>
            )}
            </>}
          </div>
        ) : (
          <article className="intake-detail">
            <header className="intake-detail-head">
              <div className="intake-detail-head-main">
                <div className="intake-pill-row">
                  <span className={`intake-pill is-${verdictTone(selectedEvaluation.verdict, selectedEvaluation.status)}`}>
                    {t(
                      selectedEvaluation.verdict
                        ? `intake.verdict.${selectedEvaluation.verdict}`
                        : "intake.verdict.NEEDS_PASTE",
                      undefined,
                      locale,
                    )}
                  </span>
                  {selectedEvaluation.absorption_level && selectedEvaluation.absorption_level !== "NONE" && (
                    <span className="intake-pill is-neutral">{selectedEvaluation.absorption_level}</span>
                  )}
                  {selectedEvaluation.evidence_confidence && (
                    <span className="intake-pill is-neutral">{selectedEvaluation.evidence_confidence}</span>
                  )}
                  <span className="intake-pill is-neutral">{selectedEvaluation.fetch_depth}</span>
                  <span className="intake-pill is-neutral">{selectedEvaluation.license_spdx}</span>
                  {selectedEvaluation.clean_room_only && (
                    <span className="intake-pill is-attention">
                      <ShieldAlert size={12} aria-hidden="true" />
                      <span>{t("intake.detail.cleanRoom", undefined, locale)}</span>
                    </span>
                  )}
                  {lastCachedHit && (
                    <span className="intake-pill is-info">{t("intake.detail.cached", undefined, locale)}</span>
                  )}
                </div>
                <h2 className="intake-detail-title">{selectedEvaluation.archive_tldr}</h2>
                <div className="intake-detail-meta">
                  <span className="mono">{selectedEvaluation.canonical_url}</span>
                  {selectedEvaluation.canonical_url.startsWith("http") && (
                    <a
                      href={selectedEvaluation.canonical_url}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="intake-ext-link"
                    >
                      <span>{t("intake.detail.openSource", undefined, locale)}</span>
                      <ExternalLink size={12} aria-hidden="true" />
                    </a>
                  )}
                </div>
                {selectedEvaluation.focus_hint && (
                  <p className="intake-focus-note">
                    <strong>{t("intake.form.focusLabel", undefined, locale)}:</strong>{" "}
                    {selectedEvaluation.focus_hint}
                  </p>
                )}
              </div>

              <div className="intake-action-row">
                {selectedEvaluation.handoff_contract && <button type="button" className="intake-btn is-primary"
                  onClick={() => {
                    handoffField.current?.focus({preventScroll:true});
                    handoffField.current?.closest("section")?.scrollIntoView({block:"start"});
                  }}>{zh ? "核对交接内容" : "Review handoff"}</button>}
                {selectedEvaluation.status === "NEEDS_PASTE" && <button type="button" className="intake-btn is-primary"
                  onClick={() => pasteField.current?.focus()}>{zh ? "补充原文" : "Add source text"}</button>}
                {selectedEvaluation.status === "PENDING_HANDOFF" && (
                  <>
                    <button
                      type="button"
                      className="intake-btn"
                      disabled={mutatingStatus}
                      onClick={() =>
                        void handleTransitionStatus(selectedEvaluation.evaluation_id, "ADOPTED")
                      }
                    >
                      <CheckCircle2 size={14} aria-hidden="true" />
                      <span>{t("intake.detail.markAdopted", undefined, locale)}</span>
                    </button>
                    <button
                      type="button"
                      className="intake-btn"
                      disabled={mutatingStatus}
                      onClick={() =>
                        void handleTransitionStatus(selectedEvaluation.evaluation_id, "ARCHIVED_REJECTED")
                      }
                    >
                      <span>{t("intake.detail.markRejected", undefined, locale)}</span>
                    </button>
                  </>
                )}
                {selectedEvaluation.status === "DEFERRED" && (
                  <>
                    <button
                      type="button"
                      className="intake-btn is-primary"
                      disabled={submitting}
                      onClick={() => {
                        const fetchableUrl = [
                          selectedEvaluation.input_url,
                          selectedEvaluation.canonical_url,
                        ].find((u) => typeof u === "string" && /^https?:\/\//i.test(u.trim()));
                        const reusePasted =
                          selectedEvaluation.evidence_origin === "pasted" || !fetchableUrl;
                        void runAdjudication({
                          url: fetchableUrl || undefined,
                          raw_text: reusePasted
                            ? selectedEvaluation.extracted_snapshot || undefined
                            : undefined,
                          paste_recovery: reusePasted,
                          focus_hint: selectedEvaluation.focus_hint || undefined,
                          force_refresh: true,
                          evaluation_id: selectedEvaluation.evaluation_id,
                        });
                      }}
                    >
                      <RefreshCw size={14} aria-hidden="true" />
                      <span>{t("intake.detail.reEvaluate", undefined, locale)}</span>
                    </button>
                    <button
                      type="button"
                      className="intake-btn"
                      disabled={mutatingStatus}
                      onClick={() =>
                        void handleTransitionStatus(selectedEvaluation.evaluation_id, "ARCHIVED_REJECTED")
                      }
                    >
                      <span>{t("intake.detail.markRejected", undefined, locale)}</span>
                    </button>
                  </>
                )}
              </div>
            </header>

            {painClosureNotice &&
              painClosureNotice.evaluationId === selectedEvaluation.evaluation_id &&
              painClosureNotice.hints.length > 0 && (
              <section className="intake-callout is-ready" role="status">
                <h3>{t("intake.detail.painClosureTitle", undefined, locale)}</h3>
                <p className="intake-prose">{t("intake.detail.painClosureBody", undefined, locale)}</p>
                <ul className="intake-list">
                  {painClosureNotice.hints.map((p) => (
                    <li key={p.id}>
                      <code className="mono">{p.id}</code>
                      {p.summary ? ` — ${p.summary}` : ""}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {selectedEvaluation.status === "NEEDS_PASTE" && (
              <section className="intake-callout is-attention">
                <div className="intake-callout-head">
                  <AlertTriangle size={15} aria-hidden="true" />
                  <h3>{t("intake.detail.pasteHeading", undefined, locale)}</h3>
                </div>
                <p className="intake-prose">{t("intake.detail.pasteBody", undefined, locale)}</p>
                <textarea
                  className="intake-textarea"
                  ref={pasteField}
                  aria-label={t("intake.detail.pasteHeading", undefined, locale)}
                  rows={7}
                  value={pasteDraftsById[selectedEvaluation.evaluation_id] ?? ""}
                  onChange={(e) => {
                    const evKey = selectedEvaluation.evaluation_id;
                    const val = e.target.value;
                    setPasteDraftsById((prev) => ({ ...prev, [evKey]: val }));
                  }}
                  placeholder={t("intake.form.rawPlaceholder", undefined, locale)}
                />
                <div className="intake-action-row">
                  <button
                    type="button"
                    className="intake-btn is-primary"
                    disabled={
                      submitting ||
                      pasteLength < 300
                    }
                    onClick={() =>
                      void runAdjudication({
                        url: selectedEvaluation.canonical_url.startsWith("http")
                          ? selectedEvaluation.canonical_url
                          : undefined,
                        raw_text: (pasteDraftsById[selectedEvaluation.evaluation_id] ?? "").trim(),
                        paste_recovery: true,
                        focus_hint: selectedEvaluation.focus_hint || undefined,
                        evaluation_id: selectedEvaluation.evaluation_id,
                      })
                    }
                  >
                    {submitting
                      ? t("intake.form.submitting", undefined, locale)
                      : t("intake.detail.pasteSubmit", undefined, locale)}
                  </button>
                  <span className="intake-detail-sub" role="status">{pasteLength < 300
                    ? zh ? "还需 "+(300-pasteLength)+" 个字符" : (300-pasteLength)+" more characters needed"
                    : zh ? "已填 "+pasteLength+" 个字符" : pasteLength+" characters"}</span>
                </div>
              </section>
            )}

            {selectedEvaluation.revisit_trigger && (
              <section className="intake-callout is-attention">
                <h3>{t("intake.detail.revisitHeading", undefined, locale)}</h3>
                <p className="intake-prose">{selectedEvaluation.revisit_trigger}</p>
              </section>
            )}

            {selectedEvaluation.matched_pain_ids.length > 0 && (
              <div className="intake-pain-strip">
                {selectedEvaluation.matched_pain_ids.map((pid) => (
                  <span key={pid} className="intake-pill is-ready mono">
                    {pid}
                  </span>
                ))}
              </div>
            )}

            {selectedEvaluation.handoff_contract && (
              <section className="intake-section">
                <h3 className="intake-section-title">{t("intake.detail.handoffHeading", undefined, locale)}</h3>
                <div className="intake-two-col">
                  <div className="intake-card-block">
                    <h4>{t("intake.detail.absorbedScope", undefined, locale)}</h4>
                    <p className="intake-prose">{selectedEvaluation.handoff_contract.absorbed_scope}</p>
                  </div>
                  <div className="intake-card-block">
                    <h4>{t("intake.detail.excludedScope", undefined, locale)}</h4>
                    <p className="intake-prose">{selectedEvaluation.handoff_contract.excluded_scope}</p>
                  </div>
                </div>
                <div className="intake-card-block">
                  <h4>{t("intake.detail.invariants", undefined, locale)}</h4>
                  <ul className="intake-list">
                    {selectedEvaluation.handoff_contract.acceptance_invariants.map((inv, idx) => (
                      <li key={idx}>{inv}</li>
                    ))}
                  </ul>
                </div>
                <div className="intake-card-block">
                  <h4>{t("intake.detail.agentPrompt", undefined, locale)}</h4>
                  {replayRepo && (
                    <label className="intake-field-label">
                      <input type="checkbox" checked={Boolean(includeReplay)}
                        onChange={e => { setCopiedKey(""); setAttachTo(e.target.checked ? selectedEvaluation.evaluation_id : ""); }} />
                      {zh ? `交接时附上体检回测任务（${replayRepo.pairs.length} 组候选）` : `Attach Checkup replay to handoff (${replayRepo.pairs.length} pairs)`}
                    </label>
                  )}
                  <textarea
                    readOnly
                    className="intake-prompt-area"
                    ref={handoffField}
                    rows={8}
                    value={agentPrompt}
                    aria-label={t("intake.detail.agentPrompt", undefined, locale)}
                  />
                  {selectedEvaluation.profile_hash !== activeProject?.profile?.profile_hash &&
                    <p className="intake-prose" role="status">{zh ? "当前画像已变化或无法读取，复制前请重新核对。"
                      : "Project profile changed or unavailable. Recheck the scope before copying."}</p>}
                  <div className="intake-action-row">
                {selectedEvaluation.handoff_contract && (
                  <button
                    type="button"
                    className="intake-btn is-primary"
                    onClick={() =>
                      void copyText("prompt:"+selectedEvaluation.evaluation_id, agentPrompt)
                    }
                  >
                    {copiedKey === "prompt:"+selectedEvaluation.evaluation_id ? (
                      <Check size={14} aria-hidden="true" />
                    ) : (
                      <ClipboardCopy size={14} aria-hidden="true" />
                    )}
                    <span>
                      {t(
                        copiedKey === "prompt:"+selectedEvaluation.evaluation_id ? "intake.detail.copied" : "intake.detail.copyPrompt",
                        undefined,
                        locale,
                      )}
                    </span>
                  </button>
                )}
                    <span className="intake-detail-sub">{zh ? "只复制到剪贴板，项目和状态保持不变。"
                      : "Only copies text. Project files and status stay unchanged."}</span>
                  </div>
                </div>
              </section>
            )}

            {selectedEvaluation.verdict_payload?.adversarial_critique && (
              <section className="intake-section">
                <h3 className="intake-section-title">{t("intake.detail.critiqueHeading", undefined, locale)}</h3>
                <div className="intake-two-col">
                  <div className="intake-card-block">
                    <h4>{t("intake.detail.valueProof", undefined, locale)}</h4>
                    <p className="intake-prose">
                      {selectedEvaluation.verdict_payload.adversarial_critique.value_proof}
                    </p>
                  </div>
                  <div className="intake-card-block">
                    <h4>{t("intake.detail.costConflict", undefined, locale)}</h4>
                    <p className="intake-prose">
                      {selectedEvaluation.verdict_payload.adversarial_critique.cost_and_conflict}
                    </p>
                  </div>
                </div>
                {selectedEvaluation.verdict_payload.adversarial_critique.blind_spots && (
                  <div className="intake-card-block">
                    <h4>{t("intake.detail.blindSpots", undefined, locale)}</h4>
                    <p className="intake-prose">
                      {selectedEvaluation.verdict_payload.adversarial_critique.blind_spots}
                    </p>
                  </div>
                )}
                {selectedEvaluation.verdict_payload.prior_comparison && (
                  <div className="intake-card-block">
                    <h4>{t("intake.detail.priorComparison", undefined, locale)}</h4>
                    <p className="intake-prose">{selectedEvaluation.verdict_payload.prior_comparison}</p>
                  </div>
                )}
              </section>
            )}

            {selectedEvaluation.extracted_essence && (
              <section className="intake-section">
                <h3 className="intake-section-title">{t("intake.detail.essenceHeading", undefined, locale)}</h3>
                <p className="intake-prose">{selectedEvaluation.extracted_essence}</p>
              </section>
            )}

            {activeProject?.profile && (
              <details className="intake-profile-details">
                <summary>
                  {t(
                    "intake.profile.summary",
                    {
                      file: activeProject.profile.source_file,
                      hash: activeProject.profile.profile_hash.slice(0, 10),
                    },
                    locale,
                  )}
                </summary>
                <ProfileSummaryBlock profile={activeProject.profile} locale={locale} />
              </details>
            )}

            {selectedEvaluation.extracted_snapshot && (
              <details className="intake-profile-details">
                <summary>
                  {t(
                    "intake.detail.snapshotSummary",
                    { chars: selectedEvaluation.extracted_snapshot.length },
                    locale,
                  )}
                </summary>
                <textarea
                  readOnly
                  className="intake-prompt-area"
                  rows={12}
                  value={selectedEvaluation.extracted_snapshot}
                  aria-label="Extracted source snapshot"
                />
              </details>
            )}
          </article>
        )}
      </div>

      {/* Register Project Modal */}
      {registerOpen && (
        <div className="intake-modal-backdrop" {...registerDialog.backdropProps}>
          <div
            ref={registerDialog.surfaceRef}
            className="intake-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="intake-register-title"
            tabIndex={-1}
          >
            <header className="intake-modal-head">
              <h2 id="intake-register-title">{t("intake.dialog.registerTitle", undefined, locale)}</h2>
              <button
                type="button"
                className="intake-icon-btn"
                aria-label={t("intake.dialog.close", undefined, locale)}
                onClick={() => setRegisterOpen(false)}
              >
                <X size={16} aria-hidden="true" />
              </button>
            </header>
            <p className="intake-prose">{t("intake.dialog.registerBody", undefined, locale)}</p>
            {registerError && (
              <div className="intake-banner is-danger" role="alert">
                <span>{registerError}</span>
              </div>
            )}
            <form
              className="intake-modal-form"
              onSubmit={(e) => {
                e.preventDefault();
                void handleRegisterProject(repoPathInput);
              }}
            >
              <label className="intake-field-label" htmlFor="intake-repo-path">
                {t("intake.dialog.repoPathLabel", undefined, locale)}
              </label>
              <div className="intake-modal-inline">
                <input
                  ref={repoInputRef}
                  id="intake-repo-path"
                  type="text"
                  className="intake-input mono"
                  value={repoPathInput}
                  onChange={(e) => setRepoPathInput(e.target.value)}
                  placeholder={t("intake.dialog.repoPathPlaceholder", undefined, locale)}
                />
                <button
                  type="submit"
                  className="intake-btn is-primary"
                  disabled={registerBusy || !repoPathInput.trim()}
                >
                  {t("intake.dialog.registerSubmit", undefined, locale)}
                </button>
              </div>
            </form>

            <div className="intake-discovered-section">
              <h3>{t("intake.dialog.discoveredHeading", undefined, locale)}</h3>
              {discoveredWithProfile.length === 0 ? (
                <p className="intake-empty-body">{t("intake.dialog.discoveredEmpty", undefined, locale)}</p>
              ) : (
                <div className="intake-discovered-list">
                  {discoveredWithProfile.map((ws) => (
                    <div key={ws.repoRootPath} className="intake-discovered-row">
                      <div className="intake-discovered-info">
                        <strong>{ws.projectId || ws.workspaceName}</strong>
                        <span className="mono intake-discovered-path">{ws.repoRootPath}</span>
                      </div>
                      <button
                        type="button"
                        className="intake-btn"
                        disabled={registerBusy}
                        onClick={() => void handleRegisterProject(ws.repoRootPath)}
                      >
                        {t("intake.dialog.useWorkspace", undefined, locale)}
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Bookmarklet Setup Modal */}
      {bookmarkletOpen && (
        <div className="intake-modal-backdrop" {...bookmarkletDialog.backdropProps}>
          <div
            ref={bookmarkletDialog.surfaceRef}
            className="intake-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="intake-bookmarklet-title"
            tabIndex={-1}
          >
            <header className="intake-modal-head">
              <h2 id="intake-bookmarklet-title">{t("intake.dialog.bookmarkletTitle", undefined, locale)}</h2>
              <button
                ref={bookmarkletCloseRef}
                type="button"
                className="intake-icon-btn"
                aria-label={t("intake.dialog.close", undefined, locale)}
                onClick={() => setBookmarkletOpen(false)}
              >
                <X size={16} aria-hidden="true" />
              </button>
            </header>
            <p className="intake-prose">{t("intake.dialog.bookmarkletBody", undefined, locale)}</p>
            <ol className="intake-list">
              <li>{t("intake.dialog.bookmarkletStep1", undefined, locale)}</li>
              <li>{t("intake.dialog.bookmarkletStep2", undefined, locale)}</li>
            </ol>
            <div className="intake-action-row">
              <button
                type="button"
                className="intake-btn is-primary"
                onClick={() => void copyText("bookmarklet", bookmarkletHref)}
              >
                {copiedKey === "bookmarklet" ? <Check size={14} aria-hidden="true" /> : <ClipboardCopy size={14} aria-hidden="true" />}
                <span>
                  {t(
                    copiedKey === "bookmarklet" ? "intake.detail.copied" : "intake.dialog.copyBookmarklet",
                    undefined,
                    locale,
                  )}
                </span>
              </button>
            </div>
            <textarea
              readOnly
              className="intake-prompt-area"
              rows={4}
              value={bookmarkletHref}
              aria-label="Bookmarklet snippet"
            />
          </div>
        </div>
      )}
    </section>
  );
}

function ProfileSummaryBlock({
  profile,
  locale,
}: {
  profile: NonNullable<IntakeProjectItem["profile"]>;
  locale: "en" | "zh-CN";
}) {
  return (
    <div className="intake-profile-grid">
      <div className="intake-card-block">
        <h4>{t("intake.profile.positioning", undefined, locale)}</h4>
        <p className="intake-prose">{profile.positioning}</p>
      </div>
      {profile.architecture_redlines.length > 0 && (
        <div className="intake-card-block">
          <h4>{t("intake.profile.redlines", undefined, locale)}</h4>
          <ul className="intake-list">
            {profile.architecture_redlines.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        </div>
      )}
      {profile.stack_constraints.length > 0 && (
        <div className="intake-card-block">
          <h4>{t("intake.profile.constraints", undefined, locale)}</h4>
          <ul className="intake-list">
            {profile.stack_constraints.map((c, i) => (
              <li key={i}>{c}</li>
            ))}
          </ul>
        </div>
      )}
      {profile.pain_ledger.length > 0 && (
        <div className="intake-card-block">
          <h4>{t("intake.profile.pains", undefined, locale)}</h4>
          <ul className="intake-list">
            {profile.pain_ledger.map((p) => (
              <li key={p.id}>
                <code className="mono">{p.id}</code> — {p.summary}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
