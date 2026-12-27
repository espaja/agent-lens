import "../../i18n/registerGoals";
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronUp,
  ClipboardCopy,
  FileCode2,
  GitBranch,
  Lock,
  Pencil,
  RefreshCw,
  ShieldAlert,
  Target,
  Terminal,
  Unlink,
} from "lucide-react";
import { formatTokens } from "../../api/client";
import {
  bindMatterGoal,
  decideSideEffect,
  enableMatterGoal,
  fetchMatterGoal,
  fetchMatterSideEffects,
  saveMatterGoal,
  unbindMatterGoal,
} from "../../api/goalsClient";
import { t, useLocale } from "../../i18n/locale";
import type {
  GoalAgentId,
  GoalAttributionDecision,
  GoalBindingStatus,
  GoalEffectsProjection,
  GoalPromptTier,
  MatterGoalResponse,
} from "../../types/goals";
import type { MatterProfileItem } from "../../types/matters";
import { CommandRiskStrip } from "../CommandRiskStrip";
import { names, when } from "../../utils/timeLabels";
import { useClipboardCopy } from "../manage/useClipboardCopy";
import { useRovingTabs } from "../ui/useRovingTabs";

export interface MatterGoalPanelProps {
  matter: MatterProfileItem;
  mockState: string | null;
  onJumpToSessionTurn?: (sessionId: string, turnIndex?: number | null) => void;
}

const GOAL_AGENTS: readonly GoalAgentId[] = ["antigravity", "claude", "codex", "pi", "generic"];
const GOAL_TIERS: readonly GoalPromptTier[] = ["minimal", "standard", "guarded"];
type SideEffectTab = "all" | "git" | "sessions" | "usage" | "verification" | "candidates";
const SIDE_EFFECT_TABS: readonly SideEffectTab[] = [
  "all",
  "git",
  "sessions",
  "usage",
  "verification",
  "candidates",
];
const KNOWN_ALERT_RULES = new Set(["soft_budget", "error_streak", "stalled", "worktree_unclean"]);

function formatUsd(val: number | null | undefined): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "";
  return val < 0.01 && val > 0 ? val.toFixed(4) : val.toFixed(2);
}

function displayAgentName(raw: string | undefined, tx: (k: string) => string): string {
  const key = (raw || "").trim().toLowerCase();
  if (!key) return "—";
  if (key in names) return names[key];
  if (GOAL_AGENTS.includes(key as GoalAgentId)) {
    return tx(`goals.handoff.agent.${key}`);
  }
  return raw || "—";
}

function shortSha(sha?: string | null): string {
  const cleaned = (sha || "").trim();
  return cleaned ? cleaned.slice(0, 7) : "";
}

function countField(val: string[] | number | null | undefined): number {
  if (Array.isArray(val)) return val.length;
  return typeof val === "number" && Number.isFinite(val) ? val : 0;
}

export function MatterGoalPanel({ matter, mockState, onJumpToSessionTurn }: MatterGoalPanelProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const tx = useCallback(
    (k: string, params?: Record<string, string | number>) => t(k, params, locale),
    [locale],
  );
  const { copiedKey, handleCopyText } = useClipboardCopy();

  const [goalData, setGoalData] = useState<MatterGoalResponse | null>(null);
  const [effects, setEffects] = useState<GoalEffectsProjection | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [actionError, setActionError] = useState("");
  const [actionBusy, setActionBusy] = useState(false);

  // Persistent UI state across EN <-> zh-CN locale switches
  const [expanded, setExpanded] = useState(false);
  const [quickHandoffOpen, setQuickHandoffOpen] = useState(false);
  const [activeTab, setActiveTab] = useState<SideEffectTab>("all");
  const [selectedAgent, setSelectedAgent] = useState<GoalAgentId>("antigravity");
  const [selectedTier, setSelectedTier] = useState<GoalPromptTier>("minimal");
  const [inlineMode, setInlineMode] = useState(false);
  const [localOnlyConsent, setLocalOnlyConsent] = useState(false);
  const [pendingLocalOnlyAction, setPendingLocalOnlyAction] = useState<"enable" | "bind" | null>(null);

  // Bind repo .md form state
  const [bindOpen, setBindOpen] = useState(false);
  const [bindPath, setBindPath] = useState("");

  // Managed Markdown editor state (preserved across EN <-> zh-CN)
  const [editorOpen, setEditorOpen] = useState(false);
  const [draftContent, setDraftContent] = useState("");
  const [draftBudget, setDraftBudget] = useState("");
  const [draftStatus, setDraftStatus] = useState<GoalBindingStatus>("active");
  const [isDraftDirty, setIsDraftDirty] = useState(false);
  const [unbindConfirmOpen, setUnbindConfirmOpen] = useState(false);

  const reqSeqRef = useRef(0);
  const initializedPrefsRef = useRef(false);
  const isDraftDirtyRef = useRef(false);
  isDraftDirtyRef.current = isDraftDirty;

  const isLocalOnly = (goalData?.visibility ?? matter.visibility) === "local_only";

  const syncFromGoalResponse = useCallback((res: MatterGoalResponse, forceDraft = false) => {
    setGoalData(res);
    if (!initializedPrefsRef.current) {
      if (GOAL_AGENTS.includes(res.preferredAgent)) setSelectedAgent(res.preferredAgent);
      if (GOAL_TIERS.includes(res.preferredTier)) setSelectedTier(res.preferredTier);
      initializedPrefsRef.current = true;
    }
    if (res.goal && (forceDraft || !isDraftDirtyRef.current)) {
      setDraftContent(res.goal.content || "");
      setDraftBudget(res.goal.softBudgetUsd != null ? String(res.goal.softBudgetUsd) : "");
      setDraftStatus(res.goal.status || "active");
      setIsDraftDirty(false);
    }
  }, []);

  const loadAll = useCallback(
    async (opts?: { silent?: boolean; allowLocalOnly?: boolean; signal?: AbortSignal }) => {
      const seq = ++reqSeqRef.current;
      if (!opts?.silent) setLoading(true);
      else setRefreshing(true);
      setLoadError("");
      try {
        const allowLocal = opts?.allowLocalOnly ?? localOnlyConsent;
        const gRes = await fetchMatterGoal(matter.code, {
          mockState,
          signal: opts?.signal,
          allowLocalOnly: allowLocal,
        });
        if (opts?.signal?.aborted || reqSeqRef.current !== seq) return;
        syncFromGoalResponse(gRes);

        if (gRes.bound) {
          try {
            const effRes = await fetchMatterSideEffects(matter.code, {
              mockState,
              signal: opts?.signal,
            });
            if (!opts?.signal?.aborted && reqSeqRef.current === seq) {
              setEffects(effRes);
            }
          } catch (effErr: unknown) {
            if (!opts?.signal?.aborted && reqSeqRef.current === seq) {
              setActionError(
                effErr instanceof Error ? effErr.message : tx("goals.sideEffectsFailed"),
              );
            }
          }
        } else {
          setEffects(null);
        }
      } catch (err: unknown) {
        if (!opts?.signal?.aborted && reqSeqRef.current === seq) {
          setLoadError(err instanceof Error ? err.message : tx("goals.loadFailed"));
        }
      } finally {
        if (!opts?.signal?.aborted && reqSeqRef.current === seq) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [matter.code, mockState, localOnlyConsent, syncFromGoalResponse, tx],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadAll({ signal: controller.signal });
    return () => controller.abort();
  }, [matter.code, mockState]); // intentionally do NOT reset/refetch on locale change

  const handleSelectAgent = useCallback(
    (nextAgent: GoalAgentId) => {
      setSelectedAgent(nextAgent);
      if (!mockState && goalData?.bound) {
        void saveMatterGoal(matter.code, {
          preferredAgent: nextAgent,
          preferredTier: selectedTier,
        })
          .then((res) => syncFromGoalResponse(res))
          .catch(() => undefined);
      }
    },
    [mockState, goalData?.bound, matter.code, selectedTier, syncFromGoalResponse],
  );

  const handleSelectTier = useCallback(
    (nextTier: GoalPromptTier) => {
      setSelectedTier(nextTier);
      if (!mockState && goalData?.bound) {
        void saveMatterGoal(matter.code, {
          preferredAgent: selectedAgent,
          preferredTier: nextTier,
        })
          .then((res) => syncFromGoalResponse(res))
          .catch(() => undefined);
      }
    },
    [mockState, goalData?.bound, matter.code, selectedAgent, syncFromGoalResponse],
  );

  const agentTabs = useRovingTabs<GoalAgentId>({
    tabs: GOAL_AGENTS,
    activeTab: selectedAgent,
    onSelect: handleSelectAgent,
    hasPanel: false,
  });

  const tierTabs = useRovingTabs<GoalPromptTier>({
    tabs: GOAL_TIERS,
    activeTab: selectedTier,
    onSelect: handleSelectTier,
    hasPanel: false,
  });

  const sideTabs = useRovingTabs<SideEffectTab>({
    tabs: SIDE_EFFECT_TABS,
    activeTab,
    onSelect: setActiveTab,
    hasPanel: true,
  });

  const handleEnableGoal = async (confirmedLocalOnly = false) => {
    if (mockState) {
      setActionError(tx("goals.mockReadOnly"));
      return;
    }
    if (isLocalOnly && !confirmedLocalOnly && !localOnlyConsent) {
      setPendingLocalOnlyAction("enable");
      return;
    }
    setActionBusy(true);
    setActionError("");
    setPendingLocalOnlyAction(null);
    if (confirmedLocalOnly) setLocalOnlyConsent(true);
    try {
      const res = await enableMatterGoal(matter.code, {
        allowLocalOnly: confirmedLocalOnly || localOnlyConsent || undefined,
      });
      syncFromGoalResponse(res, true);
      setExpanded(true);
      const effRes = await fetchMatterSideEffects(matter.code, { mockState });
      setEffects(effRes);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : tx("goals.loadFailed"));
    } finally {
      setActionBusy(false);
    }
  };

  const handleBindSubmit = async (e?: FormEvent, confirmedLocalOnly = false) => {
    e?.preventDefault();
    const cleaned = bindPath.trim();
    if (!cleaned) return;
    if (mockState) {
      setActionError(tx("goals.mockReadOnly"));
      return;
    }
    if (isLocalOnly && !confirmedLocalOnly && !localOnlyConsent) {
      setPendingLocalOnlyAction("bind");
      return;
    }
    setActionBusy(true);
    setActionError("");
    setPendingLocalOnlyAction(null);
    if (confirmedLocalOnly) setLocalOnlyConsent(true);
    try {
      const res = await bindMatterGoal(matter.code, {
        path: cleaned,
        allowLocalOnly: confirmedLocalOnly || localOnlyConsent || undefined,
      });
      syncFromGoalResponse(res, true);
      setBindOpen(false);
      setBindPath("");
      setExpanded(true);
      const effRes = await fetchMatterSideEffects(matter.code, { mockState });
      setEffects(effRes);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : tx("goals.loadFailed"));
    } finally {
      setActionBusy(false);
    }
  };

  const handleSaveContract = async (e: FormEvent) => {
    e.preventDefault();
    if (mockState) {
      setActionError(tx("goals.mockReadOnly"));
      return;
    }
    const parsedBudget = draftBudget.trim() === "" ? null : Number(draftBudget.trim());
    if (parsedBudget !== null && (!Number.isFinite(parsedBudget) || parsedBudget < 0)) {
      setActionError(tx("goals.contract.softBudgetPlaceholder"));
      return;
    }
    setActionBusy(true);
    setActionError("");
    try {
      const res = await saveMatterGoal(matter.code, {
        content: draftContent,
        softBudgetUsd: parsedBudget,
        status: draftStatus,
        preferredAgent: selectedAgent,
        preferredTier: selectedTier,
      });
      syncFromGoalResponse(res, true);
      setEditorOpen(false);
      const effRes = await fetchMatterSideEffects(matter.code, { mockState });
      setEffects(effRes);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : tx("goals.loadFailed"));
    } finally {
      setActionBusy(false);
    }
  };

  const handleUnbind = async () => {
    if (mockState) {
      setActionError(tx("goals.mockReadOnly"));
      return;
    }
    setActionBusy(true);
    setActionError("");
    try {
      const res = await unbindMatterGoal(matter.code);
      syncFromGoalResponse(res, true);
      setEffects(null);
      setUnbindConfirmOpen(false);
      setEditorOpen(false);
      setExpanded(false);
      setQuickHandoffOpen(false);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : tx("goals.loadFailed"));
    } finally {
      setActionBusy(false);
    }
  };

  const handleConfirmLocalOnlyHandoff = () => {
    setLocalOnlyConsent(true);
    if (!mockState) {
      void loadAll({ silent: true, allowLocalOnly: true });
    }
  };

  const handleDecideAttribution = async (
    payload: { attributionId?: string; obsId?: string; decision: GoalAttributionDecision },
  ) => {
    if (mockState) {
      setActionError(tx("goals.mockReadOnly"));
      return;
    }
    setActionBusy(true);
    setActionError("");
    try {
      const res = await decideSideEffect(matter.code, payload);
      if (res.projection) {
        setEffects(res.projection);
      } else {
        const effRes = await fetchMatterSideEffects(matter.code, { mockState });
        setEffects(effRes);
      }
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : tx("goals.sideEffectsFailed"));
    } finally {
      setActionBusy(false);
    }
  };

  const handleAlertAction = async (alertId: string, alertAction: "ack" | "unack") => {
    if (mockState) {
      setActionError(tx("goals.mockReadOnly"));
      return;
    }
    setActionBusy(true);
    setActionError("");
    try {
      const res = await decideSideEffect(matter.code, { alertId, alertAction });
      if (res.projection) {
        setEffects(res.projection);
      } else {
        const effRes = await fetchMatterSideEffects(matter.code, { mockState });
        setEffects(effRes);
      }
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : tx("goals.sideEffectsFailed"));
    } finally {
      setActionBusy(false);
    }
  };

  const goal = goalData?.goal ?? null;
  const adapters = goalData?.adapters ?? null;

  const activeAdapter = useMemo(() => {
    if (!adapters) return { command: "", prompt: "" };
    const variant = adapters.byAgent?.[selectedAgent]?.[selectedTier];
    const basePrompt = variant?.prompt || adapters.prompt || "";
    const command = variant?.command || adapters.command || "";
    const prompt = inlineMode && adapters.inlinePrompt ? adapters.inlinePrompt : basePrompt;
    return { command, prompt };
  }, [adapters, selectedAgent, selectedTier, inlineMode]);

  const handoffBlockedByLocalOnly = Boolean(
    (isLocalOnly || adapters?.localOnlyBlocked) && !localOnlyConsent,
  );

  const openAlerts = useMemo(
    () => (effects?.alerts ?? []).filter((a) => !a.ackAt && !a.acknowledged && !a.resolvedAt),
    [effects?.alerts],
  );

  const sourceErrorKeys = useMemo(
    () => Object.keys(effects?.sourceErrors ?? {}).filter((k) => Boolean(effects?.sourceErrors?.[k])),
    [effects?.sourceErrors],
  );

  const renderHandoffStrip = () => {
    if (!goal) return null;
    return (
      <section className="mt-goal-card mt-goal-handoff" data-slot="goal-handoff-strip">
        <div className="mt-goal-card-head">
          <div>
            <h3 className="mt-goal-card-title">{tx("goals.handoff.title")}</h3>
            <p className="mt-goal-card-sub">{tx("goals.handoff.subtitle")}</p>
          </div>
        </div>

        <div className="mt-goal-control-rows">
          <div className="mt-goal-pill-row" role="tablist" aria-label={tx("goals.handoff.agentAria")}>
            {GOAL_AGENTS.map((ag) => (
              <button
                key={ag}
                type="button"
                data-goal-agent={ag}
                className={`mt-pill${selectedAgent === ag ? " is-active" : ""}`}
                {...agentTabs.getTabProps(ag)}
                onClick={() => handleSelectAgent(ag)}
              >
                {tx(`goals.handoff.agent.${ag}`)}
              </button>
            ))}
          </div>

          <div className="mt-goal-pill-row" role="tablist" aria-label={tx("goals.handoff.tierAria")}>
            {GOAL_TIERS.map((tier) => (
              <button
                key={tier}
                type="button"
                data-goal-tier={tier}
                className={`mt-pill${selectedTier === tier ? " is-active" : ""}`}
                {...tierTabs.getTabProps(tier)}
                onClick={() => handleSelectTier(tier)}
              >
                {tx(`goals.handoff.tier.${tier}`)}
              </button>
            ))}
          </div>
        </div>

        <label className="mt-goal-checkbox">
          <input
            type="checkbox"
            checked={inlineMode}
            onChange={(e) => setInlineMode(e.target.checked)}
          />
          <span>{tx("goals.handoff.inlineToggle")}</span>
        </label>

        {handoffBlockedByLocalOnly ? (
          <div className="mt-goal-local-gate" data-slot="goal-local-only-handoff-gate">
            <div className="mt-goal-local-gate-copy">
              <ShieldAlert size={15} className="icon-shrink" aria-hidden="true" />
              <div>
                <strong>{tx("goals.localOnly.title")}</strong>
                <p>{tx("goals.localOnly.handoffDesc")}</p>
              </div>
            </div>
            <button
              type="button"
              className="mt-btn mt-btn-primary"
              data-action="goal-confirm-local-only-handoff"
              onClick={handleConfirmLocalOnlyHandoff}
            >
              {tx("goals.localOnly.handoffConfirm")}
            </button>
          </div>
        ) : (
          <div className="mt-goal-preview-stack">
            {activeAdapter.command && (
              <div className="mt-goal-preview-block">
                <div className="mt-goal-preview-head">
                  <span className="mt-goal-preview-label">{tx("goals.handoff.commandLabel")}</span>
                  <button
                    type="button"
                    className="mt-btn mt-btn-quiet"
                    data-action="goal-copy-command"
                    onClick={() => handleCopyText("goal-cmd", activeAdapter.command)}
                  >
                    {copiedKey === "goal-cmd" ? (
                      <Check size={12} aria-hidden="true" />
                    ) : (
                      <ClipboardCopy size={12} aria-hidden="true" />
                    )}
                    <span>
                      {copiedKey === "goal-cmd"
                        ? tx("common.action.copied")
                        : tx("goals.action.copyCommand")}
                    </span>
                  </button>
                </div>
                <pre className="mt-goal-code">{activeAdapter.command}</pre>
              </div>
            )}

            <div className="mt-goal-preview-block">
              <div className="mt-goal-preview-head">
                <span className="mt-goal-preview-label">{tx("goals.handoff.promptLabel")}</span>
                <button
                  type="button"
                  className="mt-btn mt-btn-primary"
                  data-action="goal-copy-prompt"
                  disabled={!activeAdapter.prompt}
                  onClick={() => handleCopyText("goal-prompt", activeAdapter.prompt)}
                >
                  {copiedKey === "goal-prompt" ? (
                    <Check size={12} aria-hidden="true" />
                  ) : (
                    <ClipboardCopy size={12} aria-hidden="true" />
                  )}
                  <span>
                    {copiedKey === "goal-prompt"
                      ? tx("common.action.copied")
                      : tx("goals.action.copyPrompt")}
                  </span>
                </button>
              </div>
              <pre className="mt-goal-code">{activeAdapter.prompt || "—"}</pre>
            </div>
          </div>
        )}
      </section>
    );
  };

  if (loading && !goalData) {
    return (
      <section className="mt-goal-shell is-loading" data-slot="matter-goal-panel" aria-label={tx("goals.aria")}>
        <div className="mt-goal-quiet-row">
          <span className="mt-goal-quiet-label">
            <Target size={14} className="icon-shrink" aria-hidden="true" />
            <span>{tx("goals.loading")}</span>
          </span>
        </div>
      </section>
    );
  }

  if (loadError && !goalData) {
    return (
      <section className="mt-goal-shell" data-slot="matter-goal-panel" aria-label={tx("goals.aria")}>
        <div className="mt-goal-quiet-row" role="alert">
          <span className="mt-goal-quiet-label">{loadError}</span>
          <button type="button" className="mt-btn mt-btn-quiet" onClick={() => void loadAll()}>
            {tx("common.action.retry")}
          </button>
        </div>
      </section>
    );
  }

  // Unbound Matter: quiet compact single-row action strip
  if (!goalData?.bound || !goal) {
    return (
      <section className="mt-goal-shell is-unbound" data-slot="matter-goal-panel" aria-label={tx("goals.aria")}>
        <div className="mt-goal-quiet-row" data-slot="matter-goal-unbound">
          <div className="mt-goal-quiet-copy">
            <span className="mt-goal-quiet-label">
              <Target size={14} className="icon-shrink" aria-hidden="true" />
              <strong>{tx("goals.kicker")}</strong>
              <span className="mt-goal-muted">· {tx("goals.passiveTag")}</span>
            </span>
            <p className="mt-goal-unbound-hint">{tx("goals.unboundHint")}</p>
          </div>
          <div className="mt-goal-quiet-actions">
            <button
              type="button"
              className="mt-btn mt-btn-primary"
              data-action="goal-enable"
              disabled={actionBusy}
              onClick={() => void handleEnableGoal(false)}
            >
              {actionBusy ? tx("goals.action.enabling") : tx("goals.action.enable")}
            </button>
            <button
              type="button"
              className="mt-btn mt-btn-quiet"
              data-action="goal-bind-toggle"
              aria-expanded={bindOpen}
              onClick={() => {
                setBindOpen((v) => !v);
                setPendingLocalOnlyAction(null);
                setActionError("");
              }}
            >
              <FileCode2 size={13} className="icon-shrink" aria-hidden="true" />
              <span>{tx("goals.action.bindRepo")}</span>
            </button>
          </div>
        </div>

        {pendingLocalOnlyAction && (
          <div className="mt-goal-local-gate" data-slot="goal-local-only-gate">
            <div className="mt-goal-local-gate-copy">
              <ShieldAlert size={15} className="icon-shrink" aria-hidden="true" />
              <div>
                <strong>{tx("goals.localOnly.title")}</strong>
                <p>{tx("goals.localOnly.enableDesc")}</p>
              </div>
            </div>
            <div className="mt-goal-inline-btns">
              <button
                type="button"
                className="mt-btn mt-btn-primary"
                data-action="goal-confirm-local-only"
                disabled={actionBusy}
                onClick={() =>
                  pendingLocalOnlyAction === "enable"
                    ? void handleEnableGoal(true)
                    : void handleBindSubmit(undefined, true)
                }
              >
                {tx("goals.localOnly.enableConfirm")}
              </button>
              <button
                type="button"
                className="mt-btn mt-btn-quiet"
                onClick={() => setPendingLocalOnlyAction(null)}
              >
                {tx("common.action.cancel")}
              </button>
            </div>
          </div>
        )}

        {bindOpen && (
          <form className="mt-goal-bind-form" data-slot="goal-bind-form" onSubmit={(e) => void handleBindSubmit(e, false)}>
            <label className="mt-goal-field">
              <span className="mt-goal-field-label">{tx("goals.bind.pathLabel")}</span>
              <input
                type="text"
                className="mt-field-input mono"
                value={bindPath}
                onChange={(e) => setBindPath(e.target.value)}
                placeholder={tx("goals.bind.pathPlaceholder")}
                required
              />
            </label>
            <p className="mt-goal-hint">{tx("goals.bind.readOnlyHint")}</p>
            <div className="mt-goal-inline-btns">
              <button
                type="submit"
                className="mt-btn mt-btn-primary"
                data-action="goal-bind-submit"
                disabled={actionBusy || !bindPath.trim()}
              >
                {actionBusy ? tx("goals.action.binding") : tx("goals.action.bindSubmit")}
              </button>
              <button
                type="button"
                className="mt-btn mt-btn-quiet"
                onClick={() => {
                  setBindOpen(false);
                  setPendingLocalOnlyAction(null);
                }}
              >
                {tx("common.action.cancel")}
              </button>
            </div>
          </form>
        )}

        {actionError && (
          <p className="mt-goal-error" role="alert">
            {actionError}
          </p>
        )}
      </section>
    );
  }

  // Bound Matter
  const revTag = goal.revisionShort || effects?.revision?.revisionShort || null;
  const sessCount = effects?.sessions?.length ?? 0;
  const filesCount = effects?.git?.totalFilesChanged ?? 0;
  const usage = effects?.usage;
  const hasKnownCost = usage && typeof usage.knownCostUsd === "number" && (usage.knownCostUsd > 0 || usage.unpricedTokens === 0);
  const costLabel = !usage
    ? null
    : hasKnownCost
      ? tx("goals.summary.costKnown", { cost: formatUsd(usage.knownCostUsd) })
      : usage.unpricedTokens > 0
        ? tx("goals.summary.costUnknown")
        : null;

  const showGit = activeTab === "all" || activeTab === "git";
  const showSessions = activeTab === "all" || activeTab === "sessions";
  const showUsage = activeTab === "all" || activeTab === "usage";
  const showVerification = activeTab === "all" || activeTab === "verification";
  const showCandidates =
    activeTab === "candidates" || (activeTab === "all" && (effects?.candidates?.length ?? 0) > 0);

  return (
    <section className="mt-goal-shell is-bound" data-slot="matter-goal-panel" aria-label={tx("goals.aria")}>
      {/* Compact Top Summary Bar */}
      <div className="mt-goal-summary" data-slot="matter-goal-summary">
        <div className="mt-goal-summary-left">
          <span className="mt-goal-badge" data-goal-mode={goal.mode}>
            {goal.mode === "bound_readonly" ? (
              <Lock size={11} className="icon-shrink" aria-hidden="true" />
            ) : (
              <Target size={11} className="icon-shrink" aria-hidden="true" />
            )}
            <span>{tx(`goals.mode.${goal.mode}`)}</span>
          </span>
          {revTag && <code className="mt-goal-rev">{`[rev:${revTag}]`}</code>}
          <span className={`mt-goal-status is-${goal.status}`}>{tx(`goals.status.${goal.status}`)}</span>
          {isDraftDirty && <span className="mt-goal-dirty">{tx("goals.contract.unsavedDraft")}</span>}

          {effects && (
            <div className="mt-goal-counters">
              <span className="mt-goal-counter">{tx("goals.summary.sessions", { count: sessCount })}</span>
              <span className="mt-goal-counter">
                {tx("goals.summary.files", { count: filesCount })}
                {(effects.git.totalAdditions > 0 || effects.git.totalDeletions > 0) && (
                  <>
                    {" "}
                    <span className="tp-delta-add">+{effects.git.totalAdditions}</span>
                    {" "}
                    <span className="tp-delta-del">-{effects.git.totalDeletions}</span>
                  </>
                )}
              </span>
              {costLabel && <span className="mt-goal-counter">{costLabel}</span>}
              {openAlerts.length > 0 && (
                <span className="mt-goal-counter is-alert" data-slot="goal-open-alerts-count">
                  <AlertTriangle size={11} className="icon-shrink" aria-hidden="true" />
                  <span>{tx("goals.summary.alerts", { count: openAlerts.length })}</span>
                </span>
              )}
            </div>
          )}
        </div>

        <div className="mt-goal-summary-actions">
          <button
            type="button"
            className={`mt-btn mt-btn-quiet${quickHandoffOpen && !expanded ? " is-active" : ""}`}
            data-action="goal-quick-handoff"
            aria-expanded={expanded ? true : quickHandoffOpen}
            onClick={() => {
              if (expanded) setExpanded(false);
              setQuickHandoffOpen((v) => !v);
            }}
          >
            <ClipboardCopy size={12} className="icon-shrink" aria-hidden="true" />
            <span>
              {tx("goals.action.quickHandoff", {
                agent: tx(`goals.handoff.agent.${selectedAgent}`),
              })}
            </span>
          </button>

          <button
            type="button"
            className="mt-circle-btn"
            data-action="goal-refresh"
            disabled={refreshing}
            aria-label={tx("goals.action.refresh")}
            title={tx("goals.action.refresh")}
            onClick={() => void loadAll({ silent: true })}
          >
            <RefreshCw size={13} className={refreshing ? "is-spinning" : ""} aria-hidden="true" />
          </button>

          <button
            type="button"
            className="mt-btn mt-btn-quiet"
            data-action="goal-toggle-expand"
            aria-expanded={expanded}
            onClick={() => {
              setExpanded((v) => !v);
              setQuickHandoffOpen(false);
            }}
          >
            <span>{expanded ? tx("goals.action.collapse") : tx("goals.action.expand")}</span>
            {expanded ? (
              <ChevronUp size={13} className="icon-shrink" aria-hidden="true" />
            ) : (
              <ChevronDown size={13} className="icon-shrink" aria-hidden="true" />
            )}
          </button>
        </div>
      </div>

      {/* Inline Quick Handoff Preview (when collapsed) */}
      {!expanded && quickHandoffOpen && (
        <div className="mt-goal-quick-drawer">{renderHandoffStrip()}</div>
      )}

      {/* Expanded Goal & Side-Effects Workspace */}
      {expanded && (
        <div className="mt-goal-workspace" data-slot="matter-goal-workspace">
          {actionError && (
            <p className="mt-goal-error" role="alert">
              {actionError}
            </p>
          )}

          {effects && (effects.partial || sourceErrorKeys.length > 0) && (
            <p className="mt-goal-warn" role="status">
              {tx("goals.partialWarning", {
                sources: sourceErrorKeys.length > 0 ? sourceErrorKeys.join(", ") : "partial",
              })}
            </p>
          )}

          {/* 1. External Agent Handoff Strip (D7) */}
          {renderHandoffStrip()}

          {/* 2. Goal Markdown Contract */}
          <section className="mt-goal-card" data-slot="goal-contract-section">
            <div className="mt-goal-card-head">
              <div className="mt-goal-contract-meta">
                <h3 className="mt-goal-card-title">{tx("goals.contract.title")}</h3>
                <code className="mt-goal-path" title={goal.mdPath}>
                  {goal.mdPath}
                </code>
              </div>
              <div className="mt-goal-inline-btns">
                <button
                  type="button"
                  className="mt-btn mt-btn-quiet"
                  onClick={() => handleCopyText("goal-path", goal.mdPath)}
                >
                  {copiedKey === "goal-path" ? (
                    <Check size={12} aria-hidden="true" />
                  ) : (
                    <ClipboardCopy size={12} aria-hidden="true" />
                  )}
                  <span>
                    {copiedKey === "goal-path"
                      ? tx("common.action.copied")
                      : tx("common.action.copyPath")}
                  </span>
                </button>
                {goal.mode === "managed" && (
                  <button
                    type="button"
                    className="mt-btn mt-btn-quiet"
                    data-action="goal-toggle-edit"
                    aria-pressed={editorOpen}
                    onClick={() => setEditorOpen((v) => !v)}
                  >
                    <Pencil size={12} aria-hidden="true" />
                    <span>{editorOpen ? tx("goals.action.preview") : tx("goals.action.edit")}</span>
                  </button>
                )}
                <button
                  type="button"
                  className="mt-btn mt-btn-quiet"
                  data-action="goal-unbind-prompt"
                  onClick={() => setUnbindConfirmOpen((v) => !v)}
                >
                  <Unlink size={12} aria-hidden="true" />
                  <span>{tx("goals.action.unbind")}</span>
                </button>
              </div>
            </div>

            {goal.mode === "bound_readonly" && (
              <p className="mt-goal-hint" data-slot="goal-readonly-notice">
                <Lock size={12} className="icon-shrink" aria-hidden="true" />
                <span>{tx("goals.contract.readOnlyNotice")}</span>
              </p>
            )}

            {unbindConfirmOpen && (
              <div className="mt-goal-local-gate" data-slot="goal-unbind-confirm">
                <p>{tx("goals.contract.unbindConfirmMsg")}</p>
                <div className="mt-goal-inline-btns">
                  <button
                    type="button"
                    className="mt-btn mt-btn-primary"
                    data-action="goal-unbind-confirm"
                    disabled={actionBusy}
                    onClick={() => void handleUnbind()}
                  >
                    {tx("goals.action.unbindConfirm")}
                  </button>
                  <button
                    type="button"
                    className="mt-btn mt-btn-quiet"
                    onClick={() => setUnbindConfirmOpen(false)}
                  >
                    {tx("common.action.cancel")}
                  </button>
                </div>
              </div>
            )}

            {editorOpen && goal.mode === "managed" ? (
              <form className="mt-goal-editor" data-slot="goal-editor-form" onSubmit={(e) => void handleSaveContract(e)}>
                <p className="mt-goal-hint">{tx("goals.contract.oneWayNotice")}</p>
                <div className="mt-goal-editor-row">
                  <label className="mt-goal-field">
                    <span className="mt-goal-field-label">{tx("goals.contract.softBudget")}</span>
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      className="mt-field-input mono"
                      value={draftBudget}
                      placeholder={tx("goals.contract.softBudgetPlaceholder")}
                      onChange={(e) => {
                        setDraftBudget(e.target.value);
                        setIsDraftDirty(true);
                      }}
                    />
                  </label>
                  <label className="mt-goal-field">
                    <span className="mt-goal-field-label">{tx("goals.contract.statusLabel")}</span>
                    <select
                      className="mt-field-input"
                      value={draftStatus}
                      onChange={(e) => {
                        setDraftStatus(e.target.value as GoalBindingStatus);
                        setIsDraftDirty(true);
                      }}
                    >
                      <option value="active">{tx("goals.status.active")}</option>
                      <option value="paused">{tx("goals.status.paused")}</option>
                      <option value="closed">{tx("goals.status.closed")}</option>
                    </select>
                  </label>
                </div>
                <label className="mt-goal-field">
                  <span className="mt-goal-field-label">{tx("goals.contract.markdownLabel")}</span>
                  <textarea
                    className="mt-field-input mt-goal-textarea mono"
                    rows={10}
                    value={draftContent}
                    onChange={(e) => {
                      setDraftContent(e.target.value);
                      setIsDraftDirty(true);
                    }}
                  />
                </label>
                <div className="mt-goal-inline-btns">
                  <button
                    type="submit"
                    className="mt-btn mt-btn-primary"
                    data-action="goal-save"
                    disabled={actionBusy}
                  >
                    {actionBusy ? tx("goals.action.saving") : tx("goals.action.save")}
                  </button>
                  <button
                    type="button"
                    className="mt-btn mt-btn-quiet"
                    onClick={() => {
                      setDraftContent(goal.content || "");
                      setDraftBudget(goal.softBudgetUsd != null ? String(goal.softBudgetUsd) : "");
                      setDraftStatus(goal.status || "active");
                      setIsDraftDirty(false);
                      setEditorOpen(false);
                    }}
                  >
                    {tx("common.action.cancel")}
                  </button>
                </div>
              </form>
            ) : (
              <div className="mt-goal-parsed">
                {goal.parsed.goal && (
                  <div className="mt-goal-parsed-row">
                    <span className="mt-goal-parsed-label">{tx("goals.contract.fieldGoal")}</span>
                    <p className="mt-goal-parsed-val">{goal.parsed.goal}</p>
                  </div>
                )}
                {goal.parsed.doneWhen.length > 0 && (
                  <div className="mt-goal-parsed-row">
                    <span className="mt-goal-parsed-label">{tx("goals.contract.fieldDoneWhen")}</span>
                    <ul className="mt-goal-parsed-list">
                      {goal.parsed.doneWhen.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {goal.parsed.guardrails.length > 0 && (
                  <div className="mt-goal-parsed-row">
                    <span className="mt-goal-parsed-label">{tx("goals.contract.fieldGuardrails")}</span>
                    <ul className="mt-goal-parsed-list">
                      {goal.parsed.guardrails.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {goal.parsed.suggestedVerifyCmd && (
                  <div className="mt-goal-parsed-row">
                    <span className="mt-goal-parsed-label">{tx("goals.contract.fieldVerify")}</span>
                    <code className="mt-goal-inline-code">{goal.parsed.suggestedVerifyCmd}</code>
                  </div>
                )}
                {!goal.parsed.goal &&
                  goal.parsed.doneWhen.length === 0 &&
                  goal.parsed.guardrails.length === 0 && (
                    <p className="mt-goal-hint">{tx("goals.contract.emptyParsed")}</p>
                  )}
                {goal.content && (
                  <details className="mt-original mt-goal-raw-details">
                    <summary>{tx("goals.contract.rawSource")}</summary>
                    <pre className="mt-goal-code">{goal.content}</pre>
                  </details>
                )}
              </div>
            )}
          </section>

          {/* 3. Persistent Goal Alerts */}
          {effects && effects.alerts.length > 0 && (
            <section className="mt-goal-card mt-goal-alerts" data-slot="goal-alerts">
              <div className="mt-goal-card-head">
                <h3 className="mt-goal-card-title">{tx("goals.alerts.title")}</h3>
              </div>
              <div className="mt-goal-list">
                {effects.alerts.map((al) => {
                  const isAcked = Boolean(al.ackAt || al.acknowledged);
                  const isResolved = Boolean(al.resolvedAt);
                  const ruleLabel = KNOWN_ALERT_RULES.has(al.rule)
                    ? tx(`goals.alerts.rule.${al.rule}`)
                    : al.rule;
                  return (
                    <div
                      key={al.alertId}
                      className={`mt-goal-alert-row${isAcked || isResolved ? " is-muted" : ""}`}
                      data-goal-alert-id={al.alertId}
                    >
                      <div className="mt-goal-alert-copy">
                        <div className="mt-goal-row-meta">
                          <span className={`mt-goal-tag${al.severity === "critical" ? " is-danger" : " is-warn"}`}>
                            {ruleLabel}
                          </span>
                          {isAcked && <span className="mt-goal-tag">{tx("goals.alerts.acknowledged")}</span>}
                          {isResolved && <span className="mt-goal-tag is-ready">{tx("goals.alerts.resolved")}</span>}
                          {al.triggeredAt && <time className="mt-goal-muted">{when(al.triggeredAt, zh)}</time>}
                        </div>
                        {al.title && <strong className="mt-goal-item-title">{al.title}</strong>}
                        {al.detail && <p className="mt-goal-item-sub">{al.detail}</p>}
                      </div>
                      {!isResolved && (
                        <button
                          type="button"
                          className="mt-btn mt-btn-quiet"
                          data-action={isAcked ? "goal-alert-unack" : "goal-alert-ack"}
                          disabled={actionBusy}
                          onClick={() => void handleAlertAction(al.alertId, isAcked ? "unack" : "ack")}
                        >
                          {isAcked ? tx("goals.action.unack") : tx("goals.action.ack")}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            </section>
          )}

          {/* 4. Four-Dimension Side-Effects + Candidates */}
          {effects && (
            <div className="mt-goal-effects" data-slot="goal-side-effects">
              <div className="mt-dot-tabs" role="tablist" aria-label={tx("goals.tabs.aria")}>
                {SIDE_EFFECT_TABS.map((tab) => {
                  const count =
                    tab === "git"
                      ? effects.git.worktrees.length
                      : tab === "sessions"
                        ? effects.sessions.length
                        : tab === "verification"
                          ? effects.verification.observedRuns.length
                          : tab === "candidates"
                            ? effects.candidates.length
                            : null;
                  return (
                    <button
                      key={tab}
                      type="button"
                      data-goal-tab={tab}
                      className={`mt-dot-tab${activeTab === tab ? " is-active" : ""}`}
                      {...sideTabs.getTabProps(tab)}
                      onClick={() => setActiveTab(tab)}
                    >
                      <span>{tx(`goals.tabs.${tab}`)}</span>
                      {count !== null && count > 0 && <span className="mt-dot-tab-num">{count}</span>}
                    </button>
                  );
                })}
              </div>

              <div className="mt-goal-panels" {...sideTabs.getPanelProps(activeTab)}>
                {/* Dimension 1: Git & Native Worktrees */}
                {showGit && (
                  <section className="mt-goal-card" data-dimension="git">
                    <div className="mt-goal-card-head">
                      <h3 className="mt-goal-card-title">
                        <GitBranch size={14} className="icon-shrink" aria-hidden="true" />
                        <span>{tx("goals.dim.git.title")}</span>
                      </h3>
                      <span className="mt-goal-muted mono">
                        {tx("goals.summary.files", { count: effects.git.totalFilesChanged })} ·{" "}
                        <span className="tp-delta-add">+{effects.git.totalAdditions}</span>{" "}
                        <span className="tp-delta-del">-{effects.git.totalDeletions}</span>
                      </span>
                    </div>

                    {effects.git.worktrees.length === 0 ? (
                      <p className="mt-goal-hint">{tx("goals.dim.git.empty")}</p>
                    ) : (
                      <div className="mt-goal-list">
                        {effects.git.worktrees.map((wt) => {
                          const wtFiles = wt.worktreeChangedFiles ?? wt.changedFiles ?? [];
                          const sessionFiles = wt.sessionMatchedFiles ?? [];
                          return (
                            <div key={wt.worktreePath} className="mt-goal-row">
                              <div className="mt-goal-row-head">
                                <span className="mt-goal-item-title mono">
                                  {wt.branch || shortSha(wt.headSha) || wt.repoName || wt.worktreePath}
                                </span>
                                <span
                                  className={`mt-goal-tag${
                                    wt.state === "error"
                                      ? " is-danger"
                                      : wt.state === "gone"
                                        ? " is-warn"
                                        : " is-ready"
                                  }`}
                                >
                                  {tx(`goals.dim.git.state.${wt.state}`)}
                                </span>
                              </div>
                              <code className="mt-goal-path" title={wt.worktreePath}>
                                {wt.worktreePath}
                              </code>
                              {wt.error && (
                                <p className="mt-goal-error" role="status">
                                  {wt.error}
                                </p>
                              )}
                              <div className="mt-goal-row-meta mono">
                                <span>{tx("goals.dim.git.commits", { count: wt.commitsSinceBase })}</span>
                                <span>· {tx("goals.dim.git.staged", { count: countField(wt.stagedFiles) })}</span>
                                <span>· {tx("goals.dim.git.unstaged", { count: countField(wt.unstagedFiles) })}</span>
                                <span>· {tx("goals.dim.git.untracked", { count: wt.untrackedCount })}</span>
                                {(wt.additions > 0 || wt.deletions > 0) && (
                                  <span>
                                    · <span className="tp-delta-add">+{wt.additions}</span>{" "}
                                    <span className="tp-delta-del">-{wt.deletions}</span>
                                  </span>
                                )}
                              </div>

                              {wtFiles.length > 0 && (
                                <div className="mt-goal-file-group">
                                  <span className="mt-goal-sub-label">
                                    {tx("goals.dim.git.worktreeChanges")} ({wtFiles.length})
                                  </span>
                                  <div className="mt-goal-file-chips">
                                    {wtFiles.slice(0, 10).map((f) => (
                                      <code key={f} className="mt-goal-file-chip">
                                        {f}
                                      </code>
                                    ))}
                                    {wtFiles.length > 10 && (
                                      <span className="mt-goal-muted">{`+${wtFiles.length - 10}`}</span>
                                    )}
                                  </div>
                                </div>
                              )}

                              {sessionFiles.length > 0 && (
                                <div className="mt-goal-file-group">
                                  <span className="mt-goal-sub-label">
                                    {tx("goals.dim.git.sessionEdits")} ({sessionFiles.length})
                                  </span>
                                  <div className="mt-goal-file-chips">
                                    {sessionFiles.slice(0, 10).map((f) => (
                                      <code key={f} className="mt-goal-file-chip is-matched">
                                        {f}
                                      </code>
                                    ))}
                                    {sessionFiles.length > 10 && (
                                      <span className="mt-goal-muted">{`+${sessionFiles.length - 10}`}</span>
                                    )}
                                  </div>
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </section>
                )}

                {/* Dimension 2: Cross-Agent Sessions & Anomalies */}
                {showSessions && (
                  <section className="mt-goal-card" data-dimension="sessions">
                    <div className="mt-goal-card-head">
                      <h3 className="mt-goal-card-title">{tx("goals.dim.sessions.title")}</h3>
                      <span className="mt-goal-muted mono">{effects.sessions.length}</span>
                    </div>

                    {effects.sessions.length === 0 ? (
                      <p className="mt-goal-hint">{tx("goals.dim.sessions.empty")}</p>
                    ) : (
                      <div className="mt-goal-list">
                        {effects.sessions.map((s) => {
                          const canDecide = Boolean(s.attributionId || s.obsId);
                          const turnText =
                            s.turnStart != null && s.turnEnd != null && s.turnEnd !== s.turnStart
                              ? tx("goals.dim.sessions.turns", { start: s.turnStart, end: s.turnEnd })
                              : s.turnStart != null
                                ? tx("goals.dim.sessions.turnSingle", { turn: s.turnStart })
                                : null;
                          return (
                            <div
                              key={s.attributionId || s.obsId || `${s.provider}:${s.sessionId}`}
                              className="mt-goal-row"
                            >
                              <div className="mt-goal-row-head">
                                <div className="mt-goal-row-meta">
                                  <span className={`mt-goal-tag is-level-${s.level}`}>
                                    {tx(`goals.dim.sessions.level.${s.level}`)}
                                  </span>
                                  <span className="mt-goal-tag">
                                    {displayAgentName(s.agent || s.provider, tx)}
                                  </span>
                                  {turnText && <span className="mt-goal-muted mono">{turnText}</span>}
                                  {(s.anomalyCount ?? 0) > 0 && (
                                    <span className="mt-goal-tag is-danger">
                                      {tx("goals.dim.sessions.anomalies", { count: s.anomalyCount ?? 0 })}
                                    </span>
                                  )}
                                </div>
                                {(s.updatedAt || s.observedAt) && (
                                  <time className="mt-goal-muted">
                                    {when(s.updatedAt || s.observedAt || "", zh)}
                                  </time>
                                )}
                              </div>

                              <strong className="mt-goal-item-title">{s.title || s.sessionId}</strong>
                              {s.reason && <p className="mt-goal-item-sub">{s.reason}</p>}
                              {s.failureSummary && (
                                <p className="mt-goal-error" role="status">
                                  {s.failureSummary}
                                </p>
                              )}
                              {s.commandRisk && <CommandRiskStrip risk={s.commandRisk} compact />}

                              <div className="mt-goal-inline-btns">
                                {onJumpToSessionTurn && (
                                  <button
                                    type="button"
                                    className="mt-btn mt-btn-quiet"
                                    data-action="goal-open-session"
                                    onClick={() => onJumpToSessionTurn(s.sessionId, s.turnStart ?? null)}
                                  >
                                    <span>{tx("goals.action.inspectSession")}</span>
                                    <ArrowUpRight size={12} aria-hidden="true" />
                                  </button>
                                )}
                                {canDecide && s.level !== "confirmed" && (
                                  <button
                                    type="button"
                                    className="mt-btn mt-btn-quiet"
                                    disabled={actionBusy}
                                    onClick={() =>
                                      void handleDecideAttribution({
                                        attributionId: s.attributionId,
                                        obsId: s.obsId,
                                        decision: "confirmed",
                                      })
                                    }
                                  >
                                    {tx("goals.action.confirm")}
                                  </button>
                                )}
                                {canDecide && s.decision === "confirmed" && (
                                  <button
                                    type="button"
                                    className="mt-btn mt-btn-quiet"
                                    disabled={actionBusy}
                                    onClick={() =>
                                      void handleDecideAttribution({
                                        attributionId: s.attributionId,
                                        obsId: s.obsId,
                                        decision: "auto",
                                      })
                                    }
                                  >
                                    {tx("goals.action.undo")}
                                  </button>
                                )}
                                {canDecide && (
                                  <button
                                    type="button"
                                    className="mt-btn mt-btn-quiet"
                                    disabled={actionBusy}
                                    onClick={() =>
                                      void handleDecideAttribution({
                                        attributionId: s.attributionId,
                                        obsId: s.obsId,
                                        decision: "dismissed",
                                      })
                                    }
                                  >
                                    {tx("goals.action.dismiss")}
                                  </button>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </section>
                )}

                {/* Dimension 3: Usage & Cost */}
                {showUsage && (
                  <section className="mt-goal-card" data-dimension="usage">
                    <div className="mt-goal-card-head">
                      <h3 className="mt-goal-card-title">{tx("goals.dim.usage.title")}</h3>
                      <span
                        className={`mt-goal-tag${
                          effects.usage.coverage === "complete"
                            ? " is-ready"
                            : effects.usage.coverage === "partial"
                              ? " is-warn"
                              : ""
                        }`}
                      >
                        {tx("goals.dim.usage.coverageLabel")}:{" "}
                        {tx(`goals.dim.usage.coverage.${effects.usage.coverage}`)}
                      </span>
                    </div>

                    <div className="mt-goal-kpi-grid">
                      <div className="mt-goal-kpi">
                        <span className="mt-goal-kpi-label">{tx("goals.dim.usage.attributedTokens")}</span>
                        <strong className="mt-goal-kpi-val mono">
                          {formatTokens(effects.usage.attributedTokens)}
                        </strong>
                      </div>
                      <div className="mt-goal-kpi">
                        <span className="mt-goal-kpi-label">{tx("goals.dim.usage.knownCost")}</span>
                        <strong className="mt-goal-kpi-val mono">
                          {effects.usage.knownCostUsd != null
                            ? `$${formatUsd(effects.usage.knownCostUsd)}`
                            : tx("goals.dim.usage.unknownCost")}
                        </strong>
                      </div>
                      <div className="mt-goal-kpi">
                        <span className="mt-goal-kpi-label">{tx("goals.dim.usage.unpricedTokens")}</span>
                        <strong className="mt-goal-kpi-val mono">
                          {formatTokens(effects.usage.unpricedTokens)}
                        </strong>
                        {effects.usage.unpricedTokens > 0 && (
                          <span className="mt-goal-kpi-note">{tx("goals.dim.usage.unpricedNote")}</span>
                        )}
                      </div>
                      <div className="mt-goal-kpi">
                        <span className="mt-goal-kpi-label">{tx("goals.dim.usage.pendingCandidates")}</span>
                        <strong className="mt-goal-kpi-val mono">
                          {effects.usage.candidateSessionCount}
                        </strong>
                        <span className="mt-goal-kpi-note">{tx("goals.dim.usage.candidatesExcluded")}</span>
                      </div>
                    </div>

                    {effects.usage.byAgent.length > 0 && (
                      <div className="mt-goal-sub-section">
                        <span className="mt-goal-sub-label">{tx("goals.dim.usage.byAgent")}</span>
                        <div className="mt-goal-list">
                          {effects.usage.byAgent.map((row) => (
                            <div key={row.agent} className="mt-goal-usage-row mono">
                              <span>{displayAgentName(row.agent, tx)}</span>
                              <span>{formatTokens(row.tokens)} tok</span>
                              <span>
                                {row.knownCostUsd != null
                                  ? `$${formatUsd(row.knownCostUsd)}`
                                  : tx("goals.dim.usage.unknownCost")}
                              </span>
                              {row.unpricedTokens > 0 && (
                                <span className="mt-goal-muted">
                                  ({formatTokens(row.unpricedTokens)} {tx("goals.dim.usage.unknownCost")})
                                </span>
                              )}
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {effects.providerCoverage.length > 0 && (
                      <div className="mt-goal-sub-section">
                        <span className="mt-goal-sub-label">{tx("goals.dim.usage.providerCoverage")}</span>
                        <div className="mt-goal-coverage-list">
                          {effects.providerCoverage.map((pc) => (
                            <div key={pc.provider} className="mt-goal-coverage-row">
                              <div className="mt-goal-row-meta">
                                <strong>{pc.label || displayAgentName(pc.provider, tx)}</strong>
                                <span
                                  className={`mt-goal-tag${
                                    pc.status === "complete"
                                      ? " is-ready"
                                      : pc.status === "partial"
                                        ? " is-warn"
                                        : ""
                                  }`}
                                >
                                  {tx(`goals.dim.usage.coverage.${pc.status}`)}
                                </span>
                              </div>
                              {pc.note && <span className="mt-goal-item-sub">{pc.note}</span>}
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                  </section>
                )}

                {/* Dimension 4: Passive Verification Evidence */}
                {showVerification && (
                  <section className="mt-goal-card" data-dimension="verification">
                    <div className="mt-goal-card-head">
                      <h3 className="mt-goal-card-title">
                        <Terminal size={14} className="icon-shrink" aria-hidden="true" />
                        <span>{tx("goals.dim.verify.title")}</span>
                      </h3>
                    </div>

                    <p className="mt-goal-hint">{tx("goals.dim.verify.passiveNotice")}</p>

                    {effects.verification.suggestedVerifyCmd && (
                      <div className="mt-goal-verify-suggested" data-slot="goal-suggested-verify">
                        <div className="mt-goal-preview-head">
                          <span className="mt-goal-preview-label">
                            {tx("goals.dim.verify.suggestedLabel")}
                          </span>
                          <button
                            type="button"
                            className="mt-btn mt-btn-quiet"
                            data-action="goal-copy-verify"
                            onClick={() =>
                              handleCopyText("goal-verify", effects.verification.suggestedVerifyCmd || "")
                            }
                          >
                            {copiedKey === "goal-verify" ? (
                              <Check size={12} aria-hidden="true" />
                            ) : (
                              <ClipboardCopy size={12} aria-hidden="true" />
                            )}
                            <span>
                              {copiedKey === "goal-verify"
                                ? tx("common.action.copied")
                                : tx("goals.action.copyVerify")}
                            </span>
                          </button>
                        </div>
                        <pre className="mt-goal-code">{effects.verification.suggestedVerifyCmd}</pre>
                        {effects.verification.commandRisk && (
                          <CommandRiskStrip risk={effects.verification.commandRisk} compact />
                        )}
                      </div>
                    )}

                    <div className="mt-goal-sub-section">
                      <span className="mt-goal-sub-label">{tx("goals.dim.verify.observedTitle")}</span>
                      {effects.verification.observedRuns.length === 0 ? (
                        <p className="mt-goal-hint">{tx("goals.dim.verify.empty")}</p>
                      ) : (
                        <div className="mt-goal-list">
                          {effects.verification.observedRuns.map((run, idx) => {
                            const exitTone =
                              run.exitCode === 0
                                ? " is-ready"
                                : typeof run.exitCode === "number"
                                  ? " is-danger"
                                  : "";
                            return (
                              <div key={run.obsId || `${run.command}:${idx}`} className="mt-goal-row">
                                <div className="mt-goal-row-head">
                                  <code className="mt-goal-inline-code">{run.command}</code>
                                  <span className={`mt-goal-tag mono${exitTone}`}>
                                    {typeof run.exitCode === "number"
                                      ? tx("goals.dim.verify.exitCode", { code: run.exitCode })
                                      : tx("goals.dim.verify.exitUnknown")}
                                  </span>
                                </div>
                                {run.summary && <p className="mt-goal-item-sub">{run.summary}</p>}
                                {run.commandRisk && <CommandRiskStrip risk={run.commandRisk} compact />}
                                <div className="mt-goal-row-meta">
                                  {run.provider && (
                                    <span>{displayAgentName(run.provider, tx)}</span>
                                  )}
                                  {run.observedAt && (
                                    <time className="mt-goal-muted">{when(run.observedAt, zh)}</time>
                                  )}
                                  {run.sessionId && onJumpToSessionTurn && (
                                    <button
                                      type="button"
                                      className="mt-btn mt-btn-quiet"
                                      onClick={() => onJumpToSessionTurn(run.sessionId!, null)}
                                    >
                                      <span>{tx("goals.action.inspectSession")}</span>
                                      <ArrowUpRight size={12} aria-hidden="true" />
                                    </button>
                                  )}
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  </section>
                )}

                {/* Candidate Side-Effects */}
                {showCandidates && (
                  <section className="mt-goal-card mt-goal-candidates" data-slot="goal-candidates">
                    <div className="mt-goal-card-head">
                      <h3 className="mt-goal-card-title">{tx("goals.candidates.title")}</h3>
                      <span className="mt-goal-muted mono">{effects.candidates.length}</span>
                    </div>
                    <p className="mt-goal-hint">{tx("goals.candidates.notice")}</p>

                    {effects.candidates.length === 0 ? (
                      <p className="mt-goal-hint">{tx("goals.candidates.empty")}</p>
                    ) : (
                      <div className="mt-goal-list">
                        {effects.candidates.map((cand) => {
                          const isDismissed = cand.decision === "dismissed";
                          return (
                            <div
                              key={cand.attributionId || cand.obsId || `${cand.provider}:${cand.sessionId}`}
                              className={`mt-goal-row${isDismissed ? " is-muted" : ""}`}
                              data-goal-candidate-id={cand.attributionId || cand.obsId || cand.sessionId}
                            >
                              <div className="mt-goal-row-head">
                                <div className="mt-goal-row-meta">
                                  <span className="mt-goal-tag">
                                    {displayAgentName(cand.agent || cand.provider, tx)}
                                  </span>
                                  {isDismissed && (
                                    <span className="mt-goal-tag">{tx("goals.candidates.dismissed")}</span>
                                  )}
                                  {typeof cand.tokens === "number" && cand.tokens > 0 && (
                                    <span className="mt-goal-muted mono">
                                      {formatTokens(cand.tokens)} tok
                                    </span>
                                  )}
                                </div>
                                {(cand.updatedAt || cand.observedAt) && (
                                  <time className="mt-goal-muted">
                                    {when(cand.updatedAt || cand.observedAt || "", zh)}
                                  </time>
                                )}
                              </div>
                              <strong className="mt-goal-item-title">{cand.title || cand.sessionId}</strong>
                              {cand.reason && <p className="mt-goal-item-sub">{cand.reason}</p>}
                              <div className="mt-goal-inline-btns">
                                <button
                                  type="button"
                                  className="mt-btn mt-btn-primary"
                                  data-action="goal-candidate-confirm"
                                  disabled={actionBusy}
                                  onClick={() =>
                                    void handleDecideAttribution({
                                      attributionId: cand.attributionId,
                                      obsId: cand.obsId,
                                      decision: "confirmed",
                                    })
                                  }
                                >
                                  {tx("goals.action.confirm")}
                                </button>
                                {!isDismissed ? (
                                  <button
                                    type="button"
                                    className="mt-btn mt-btn-quiet"
                                    data-action="goal-candidate-dismiss"
                                    disabled={actionBusy}
                                    onClick={() =>
                                      void handleDecideAttribution({
                                        attributionId: cand.attributionId,
                                        obsId: cand.obsId,
                                        decision: "dismissed",
                                      })
                                    }
                                  >
                                    {tx("goals.action.dismiss")}
                                  </button>
                                ) : (
                                  <button
                                    type="button"
                                    className="mt-btn mt-btn-quiet"
                                    data-action="goal-candidate-undo"
                                    disabled={actionBusy}
                                    onClick={() =>
                                      void handleDecideAttribution({
                                        attributionId: cand.attributionId,
                                        obsId: cand.obsId,
                                        decision: "auto",
                                      })
                                    }
                                  >
                                    {tx("goals.action.undo")}
                                  </button>
                                )}
                                {onJumpToSessionTurn && (
                                  <button
                                    type="button"
                                    className="mt-btn mt-btn-quiet"
                                    onClick={() => onJumpToSessionTurn(cand.sessionId, cand.turnStart ?? null)}
                                  >
                                    <span>{tx("goals.action.inspectSession")}</span>
                                    <ArrowUpRight size={12} aria-hidden="true" />
                                  </button>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </section>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
