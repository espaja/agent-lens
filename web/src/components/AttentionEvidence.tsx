import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowUpRight, CircleAlert, FileText, RefreshCw, Terminal } from "lucide-react";
import { fetchBridgeSnapshot, focusHostTerminal } from "../api/attentionClient";
import { needsVerification } from "../utils/attention";
import { t, useLocale } from "../i18n/locale";
import type { AttentionItem, BridgeCapabilitiesResponse, BridgeSnapshotResponse } from "../types/attention";
import type { MatterProfileItem } from "../types/matters";
import { CommandRiskStrip } from "./CommandRiskStrip";
import { PostmortemPreviewModal } from "./PostmortemPreviewModal";
import { TracePanel, names, when, type OverviewProps, type Session } from "./ToolTrace";

export interface AttentionEvidenceProps {
  riskShown?: boolean;
  item: AttentionItem;
  mockState: string | null;
  bridgeCaps: BridgeCapabilitiesResponse | null;
  matters: MatterProfileItem[];
  onMatter: OverviewProps["onMatter"];
  onSession: OverviewProps["onSession"];
}

function toTraceSession(item: AttentionItem): Session {
  return {
    id: item.sessionId || item.id,
    title: item.title,
    sourceApp: item.agent,
    lastModifiedIso: item.updatedAt,
    workspaceLabel: item.workspaceLabel,
    archivedAt: item.archivedAt,
    activity: item.activity ?? null,
  };
}

function normalizePath(raw?: string | null): string {
  return (raw || "").trim().replace(/\/+$/, "");
}

export function AttentionEvidence({
  riskShown,
  item,
  mockState,
  bridgeCaps,
  matters,
  onMatter,
  onSession,
}: AttentionEvidenceProps) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [mirrorOpen, setMirrorOpen] = useState(false);
  const [selectedPaneId, setSelectedPaneId] = useState("");
  const [snapshot, setSnapshot] = useState<{ key: string; data: BridgeSnapshotResponse } | null>(null);
  const [mirrorBusy, setMirrorBusy] = useState(false);
  const [mirrorError, setMirrorError] = useState(false);
  const [focusStatus, setFocusStatus] = useState<{ key: string; kind: "done" | "failed" } | null>(null);
  const [pmOpen, setPmOpen] = useState(false);

  const evidenceKey = `${item.compositeKey}|${item.revision}|${item.repoPath || ""}`;
  const request = item.intervention;
  const missingTurn = item.unverifiedPrompt || request?.turnUnavailable;

  const mirrorAbortRef = useRef<AbortController | null>(null);
  const focusAbortRef = useRef<AbortController | null>(null);
  const mirrorSeqRef = useRef(0);
  const focusSeqRef = useRef(0);

  const abortInFlight = () => {
    mirrorAbortRef.current?.abort();
    mirrorAbortRef.current = null;
    focusAbortRef.current?.abort();
    focusAbortRef.current = null;
    mirrorSeqRef.current += 1;
    focusSeqRef.current += 1;
  };

  useEffect(() => {
    abortInFlight();
    setMirrorOpen(false);
    setSelectedPaneId("");
    setSnapshot(null);
    setMirrorBusy(false);
    setMirrorError(false);
    setFocusStatus(null);
    return () => {
      abortInFlight();
    };
  }, [evidenceKey]);

  const matchingPanes = useMemo(() => {
    const panes = bridgeCaps?.panes ?? [];
    if (missingTurn || !panes.length) return [];
    const normRepo = normalizePath(item.repoPath);
    if (!normRepo) return [];
    // Prefer exact canonical path matches before subdirectory containment; never match loose workspace substrings.
    const exact = panes.filter((p) => normalizePath(p.cwd) === normRepo);
    if (exact.length > 0) return exact;
    return panes.filter((p) => normalizePath(p.cwd).startsWith(`${normRepo}/`));
  }, [item.repoPath, bridgeCaps, missingTurn]);

  const isPaneAmbiguous = matchingPanes.length > 1;
  const matchingPane = useMemo(() => {
    if (matchingPanes.length === 1) return matchingPanes[0];
    if (matchingPanes.length > 1 && selectedPaneId) {
      return matchingPanes.find((p) => p.paneId === selectedPaneId) ?? null;
    }
    return null;
  }, [matchingPanes, selectedPaneId]);

  const loadSnapshot = async (overridePaneId?: string) => {
    const effPaneId = overridePaneId ?? matchingPane?.paneId;
    if (isPaneAmbiguous && !effPaneId) return;
    mirrorAbortRef.current?.abort();
    const controller = new AbortController();
    mirrorAbortRef.current = controller;
    const seq = ++mirrorSeqRef.current;
    const targetKey = evidenceKey;

    setMirrorBusy(true);
    setMirrorError(false);
    setSnapshot(null);
    try {
      const res = await fetchBridgeSnapshot({
        paneId: effPaneId,
        cwd: item.repoPath || undefined,
        mockState,
        signal: controller.signal,
      });
      if (!controller.signal.aborted && mirrorSeqRef.current === seq) {
        setSnapshot({ key: targetKey, data: res });
      }
    } catch {
      if (!controller.signal.aborted && mirrorSeqRef.current === seq) {
        setSnapshot(null);
        setMirrorError(true);
      }
    } finally {
      if (!controller.signal.aborted && mirrorSeqRef.current === seq) {
        setMirrorBusy(false);
      }
    }
  };

  const handleToggleMirror = () => {
    if (mirrorOpen) {
      mirrorAbortRef.current?.abort();
      mirrorAbortRef.current = null;
      mirrorSeqRef.current += 1;
      setMirrorOpen(false);
      setSnapshot(null);
      setMirrorError(false);
      setMirrorBusy(false);
      return;
    }
    if (isPaneAmbiguous && !matchingPane) return;
    setMirrorOpen(true);
    void loadSnapshot();
  };

  const handleFocusTerminal = async () => {
    if (isPaneAmbiguous && !matchingPane) return;
    focusAbortRef.current?.abort();
    const controller = new AbortController();
    focusAbortRef.current = controller;
    const seq = ++focusSeqRef.current;
    const targetKey = evidenceKey;

    setFocusStatus(null);
    try {
      const res = await focusHostTerminal(
        {
          adapter: matchingPane ? "tmux" : "auto",
          paneId: matchingPane?.paneId || undefined,
          cwd: item.repoPath || undefined,
        },
        controller.signal,
      );
      if (!controller.signal.aborted && focusSeqRef.current === seq) {
        setFocusStatus({ key: targetKey, kind: res.ok ? "done" : "failed" });
      }
    } catch {
      if (!controller.signal.aborted && focusSeqRef.current === seq) {
        setFocusStatus({ key: targetKey, kind: "failed" });
      }
    }
  };

  const normalizedMatterCode = (item.matterCode || "").trim().toLowerCase();
  const linkedMatters = useMemo(() => {
    if (missingTurn) return [];
    const out: MatterProfileItem[] = [];
    const seen = new Set<string>();
    for (const m of matters) {
      const matchCode =
        Boolean(normalizedMatterCode) &&
        (m.code.trim().toLowerCase() === normalizedMatterCode ||
          m.id.trim().toLowerCase() === normalizedMatterCode);
      const matchSession = Boolean(item.sessionId) && Boolean(m.linkedSessionIds?.includes(item.sessionId || ""));
      if ((matchCode || matchSession) && !seen.has(m.id)) {
        seen.add(m.id);
        out.push(m);
      }
    }
    return out;
  }, [item.sessionId, matters, normalizedMatterCode, missingTurn]);

  const needsCheck = item.unverifiedPrompt || needsVerification(request);
  const events = item.kind === "live_observation" ? item.liveEvents?.slice(0, 5) : undefined;
  const oldOpener = item.unverifiedPrompt && Date.parse(item.updatedAt) <= Date.now() - 24 * 60 * 60 * 1000;
  const agentLabel =
    item.agent === "goal" || item.agent === "goal_observer"
      ? t("attention.agent.goal", undefined, locale)
      : names[item.agent] || item.agent;
  const fallbackMatterCode = !missingTurn && !linkedMatters.length && item.matterCode;
  const knownGoalRules = new Set(["soft_budget", "error_streak", "stalled", "worktree_unclean"]);
  const alertRuleLabel = item.alertRule
    ? knownGoalRules.has(item.alertRule)
      ? t(`attention.goalRule.${item.alertRule}`, undefined, locale)
      : item.alertRule
    : null;
  const canMirror = Boolean(
    !missingTurn && bridgeCaps?.adapters.tmux.mirrorSupported && (matchingPanes.length > 0 || (mockState && item.repoPath)),
  );
  const canFocus = Boolean(
    !mockState && !missingTurn &&
      (bridgeCaps?.adapters.tmux.focusSupported ||
        bridgeCaps?.adapters.ghostty.focusSupported ||
        bridgeCaps?.adapters.iterm2.focusSupported ||
        bridgeCaps?.adapters.terminalApp.focusSupported),
  );
  const canDraftPostmortem = item.kind === "session";
  const activeSnapshot = snapshot && snapshot.key === evidenceKey ? snapshot.data : null;
  const activeFocusStatus = focusStatus && focusStatus.key === evidenceKey ? focusStatus : null;

  return (
    <div className="br-evidence-pane" data-slot="attention-evidence">
      <div className="br-evidence-head">
        <span>{[t(`attention.source.${item.signalSource}`, undefined, locale),
          !needsCheck && t(`attention.exec.${item.execution}`, undefined, locale),
          !needsCheck && t(`attention.fresh.${item.freshness}`, undefined, locale),
          alertRuleLabel].filter(Boolean).join(" · ")}</span>
      </div>
      {request?.description ? <p className="br-evidence-detail">{request.description}</p>
        : !request && !events?.length && item.detail && <p className="br-evidence-detail">{item.detail}</p>}

      {item.kind === "live_observation" && item.attention === "needs_input" && !request && (
        <p className="br-muted">
          {zh ? "还不能确认请求仍在等待或定位原轮次。请在原应用核对，菜单栏暂不提醒。" :
            "The request or original turn is unconfirmed. Check the agent app. No menu bar alert was raised."}
        </p>
      )}

      {item.openIncidentCount > 1 && (
        <p className="br-alert">
          <CircleAlert size={13} aria-hidden="true" />
          {t("attention.evidence.incidents", { count: item.openIncidentCount }, locale)}
        </p>
      )}

      {needsCheck ? (
        <p className="br-muted" role="status">
          {request?.turnUnavailable ? t("attention.evidence.missingRestored", { n: request.turn, agent: agentLabel }, locale)
            : oldOpener ? t("attention.evidence.oldOpener", { agent: agentLabel }, locale)
            : item.unverifiedPrompt ? t("attention.evidence.unverifiedTurn", { agent: agentLabel }, locale)
            : request?.recovered ? t("attention.health.recovered", undefined, locale)
            : t("attention.evidence.unverifiedResult", { agent: agentLabel }, locale)}
        </p>
      ) : item.freshness === "stale" && (
        <p className="br-evidence-warn" role="status">
          {t("attention.evidence.staleWarning", undefined, locale)}
        </p>
      )}

      {!riskShown && item.commandRisk && <CommandRiskStrip risk={item.commandRisk} />}

      {!!events?.length && (
        <details className="br-live-events">
          <summary>{zh ? "观察器记录" : "Observer events"} · {events.length}</summary>
          {events.map((ev) => (
            <div key={ev.observationId} className="br-live-event-row">
              <code>{ev.eventType}</code>
              <span>{ev.summary || ev.tool || "—"}</span>
              <time>{when(ev.occurredAt || ev.receivedAt, zh)}</time>
            </div>
          ))}
        </details>
      )}

      {item.kind === "session" && (
        <TracePanel
          key={item.compositeKey}
          session={toTraceSession(item)}
          onMatter={onMatter}
          onSession={onSession}
          links={linkedMatters}
        />
      )}

      <div className="br-evidence-actions">
        {item.kind !== "session" &&
          linkedMatters.map((m, idx) => (
            <button
              key={m.id}
              type="button"
              className={item.kind === "goal_alert" && idx === 0 ? "br-primary" : undefined}
              data-action="open-linked-matter"
              onClick={() => onMatter(m.code)}
            >
              <span>{item.kind === "goal_alert" ? `${t("attention.evidence.openMatter", undefined, locale)} · ${m.displayTitle}` : m.displayTitle}</span>
              <ArrowUpRight size={14} aria-hidden="true" />
            </button>
          ))}

        {item.kind !== "session" && fallbackMatterCode && (
          <button
            type="button"
            className={item.kind === "goal_alert" ? "br-primary" : undefined}
            data-action="open-linked-matter"
            onClick={() => onMatter(fallbackMatterCode)}
          >
            <span>{`${t("attention.evidence.openMatter", undefined, locale)} · ${fallbackMatterCode}`}</span>
            <ArrowUpRight size={14} aria-hidden="true" />
          </button>
        )}

        {!request && !item.unverifiedPrompt && item.kind !== "session" && item.sessionId && (
          <button
            type="button"
            onClick={() => onSession(item.sessionId || undefined, true)}
          >
            <span>{t("attention.evidence.openSession", undefined, locale)}</span>
            <ArrowUpRight size={14} aria-hidden="true" />
          </button>
        )}

        {canDraftPostmortem && (
          <button
            type="button"
            data-action="open-postmortem-draft"
            onClick={() => setPmOpen(true)}
          >
            <FileText size={13} aria-hidden="true" />
            <span>{t("attention.evidence.postmortemDraft", undefined, locale)}</span>
          </button>
        )}

        {canMirror && (
          <button
            type="button"
            data-action="toggle-tty-mirror"
            aria-expanded={mirrorOpen}
            disabled={isPaneAmbiguous && !matchingPane}
            onClick={handleToggleMirror}
          >
            <Terminal size={13} aria-hidden="true" />
            <span>
              {mirrorOpen
                ? t("attention.evidence.hideTty", undefined, locale)
                : t("attention.evidence.mirrorTty", undefined, locale)}
            </span>
          </button>
        )}

        {canFocus && (
          <button
            type="button"
            data-action="focus-terminal"
            disabled={isPaneAmbiguous && !matchingPane}
            onClick={() => void handleFocusTerminal()}
          >
            <span>{t("attention.evidence.focusTerminal", undefined, locale)}</span>
            <ArrowUpRight size={13} aria-hidden="true" />
          </button>
        )}
      </div>

      {isPaneAmbiguous && (
        <div className="br-tty-picker">
          <select
            data-action="select-tty-pane"
            aria-label={t("attention.evidence.ttySelectPane", { count: matchingPanes.length }, locale)}
            value={selectedPaneId}
            onChange={(e) => {
              const nextPane = e.target.value;
              setSelectedPaneId(nextPane);
              setSnapshot(null);
              setMirrorError(false);
              if (mirrorOpen && nextPane) {
                void loadSnapshot(nextPane);
              }
            }}
          >
            <option value="">
              {t("attention.evidence.ttySelectPane", { count: matchingPanes.length }, locale)}
            </option>
            {matchingPanes.map((p) => (
              <option key={p.paneId} value={p.paneId}>
                {p.paneId} · {p.command || p.title || "shell"} · {p.cwd}
              </option>
            ))}
          </select>
          {!matchingPane && (
            <p className="br-tty-target">{t("attention.evidence.ttyAmbiguous", undefined, locale)}</p>
          )}
        </div>
      )}

      {matchingPane && (
        <p className="br-tty-target">
          {t("attention.evidence.ttyTarget", { paneId: matchingPane.paneId, cwd: matchingPane.cwd }, locale)}
        </p>
      )}

      {activeFocusStatus && (
        <p role="status" className="br-muted">
          {t(
            activeFocusStatus.kind === "done"
              ? "attention.evidence.focusDone"
              : "attention.evidence.focusFailed",
            undefined,
            locale,
          )}
        </p>
      )}

      {mirrorOpen && (
        <section className="br-tty-mirror" data-slot="tty-mirror">
          <div className="br-tty-head">
            <span>{t("attention.evidence.ttyReadOnlyNotice", undefined, locale)}</span>
            <button type="button" disabled={mirrorBusy} onClick={() => void loadSnapshot()}>
              <RefreshCw size={12} className={mirrorBusy ? "is-spinning" : ""} aria-hidden="true" />
              <span>{t("attention.evidence.ttyRefresh", undefined, locale)}</span>
            </button>
          </div>
          {mirrorError && <p className="br-muted">{t("attention.evidence.ttyUnavailable", undefined, locale)}</p>}
          {activeSnapshot && (
            <pre className="br-tty-buffer">{activeSnapshot.content || "—"}</pre>
          )}
        </section>
      )}

      {canDraftPostmortem && pmOpen && (
        <PostmortemPreviewModal
          open={pmOpen}
          kind="session"
          targetId={item.sessionId || item.id}
          repoPath={item.repoPath}
          mockState={mockState}
          onClose={() => setPmOpen(false)}
        />
      )}
    </div>
  );
}
