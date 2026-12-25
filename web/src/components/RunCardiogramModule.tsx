import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type PointerEvent,
} from "react";
import { ChevronLeft, ChevronRight, X } from "lucide-react";
import { CommandRiskStrip } from "./CommandRiskStrip";
import { t, useLocale } from "../i18n/locale";
import type {
  OscilloscopeData,
  OscilloscopeStep,
  SessionDetailResponse,
} from "../types/lens";
import { useRovingTabs } from "./ui/useRovingTabs";

export interface RunCardiogramModuleProps {
  detail: SessionDetailResponse;
  focusedTurn?: { sessionId: string; turnIndex: number; seq: number } | null;
  activeToolFilter?: string | null;
  onClearToolFilter?: () => void;
  onInspectFile?: (relPath: string, fullPath?: string) => void;
  onInspectSkill?: (skillName: string) => void;
}

interface ScrubberBin {
  binIdx: number;
  startIdx: number;
  endIdx: number;
  repIdx: number;
  turnIndex: number;
  heightPct: number;
  tone: "" | " is-wake" | " is-warn" | " is-error";
  hasWake: boolean;
  matchesTool: boolean;
}

const MAX_SCRUBBER_BINS = 96;

function formatClock(sec: number): string {
  const safe = Number.isFinite(sec) && sec > 0 ? Math.round(sec) : 0;
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function formatStepDur(sec: number): string {
  if (!Number.isFinite(sec) || sec <= 0.05) return "";
  if (sec < 10) return `${sec.toFixed(1)}s`;
  if (sec < 60) return `${Math.round(sec)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return s > 0 ? `${m}m ${s}s` : `${m}m`;
}

function localizeStepSummary(raw: string, isZh: boolean): string {
  if (!isZh || !raw) return raw;
  return raw
    .replace(/^Session initialized$/i, "初始化")
    .replace(/^Command execution failed$/i, "命令失败")
    .replace(/^Awakened\s+(.+)$/i, "◆ $1")
    .replace(/^Used\s+(.+)$/i, "$1")
    .replace(/^Ran\s+(.+)$/i, "$1")
    .replace(/^Step latency\s+(.+)$/i, "耗时 $1")
    .replace(/^Turn\s+(\d+)\s*·\s*Step\s+(\d+)$/i, "T$1 · #$2");
}

function buildFallbackOscilloscope(detail: SessionDetailResponse): OscilloscopeData {
  const dur = detail.durationSec ?? 0;
  const isRunning = detail.status === "running";
  const bootItems = (detail.awakened ?? [])
    .filter((a) => a.triggerKind === "auto_injected")
    .map((a) => ({ id: a.id, name: a.name, scopeLabel: a.scopeLabel, path: a.path }));
  return {
    durationSec: dur,
    isRunning,
    sparkline: [20, 40, 35, 50],
    bootItems,
    lanes: [],
    steps: [
      {
        id: "fallback:0",
        pct: 0,
        offsetSec: 0,
        handle: detail.roster?.[0]?.handle ?? "@agent-main",
        role: detail.roster?.[0]?.role ?? "Main",
        model: detail.primaryModel || "",
        turnIndex: 1,
        stepIndex: 1,
        category: "none",
        summary: detail.title,
        activeSkills: [],
        toolNames: [],
        cmd: "",
        exitCode: null,
        stderrExcerpt: "",
        touchedFiles: (detail.filesModified ?? []).map((f) => f.relPath),
        readFiles: (detail.filesRead ?? []).map((f) => f.relPath),
        durationSec: dur,
      },
    ],
  };
}

export function RunCardiogramModule({
  detail,
  focusedTurn,
  activeToolFilter,
  onClearToolFilter,
  onInspectFile,
  onInspectSkill,
}: RunCardiogramModuleProps) {
  const locale = useLocale();
  const isZh = locale === "zh-CN";
  const tx = (k: string, params?: Record<string, string | number>) => t(k, params, locale);

  const osc = useMemo<OscilloscopeData>(
    () => detail.oscilloscope ?? buildFallbackOscilloscope(detail),
    [detail],
  );

  const [agentFilter, setAgentFilter] = useState<string>("all");
  const [selectedStepId, setSelectedStepId] = useState<string | null>(null);
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const draggingRef = useRef<boolean>(false);
  const trackRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setAgentFilter("all");
    setSelectedStepId(null);
    setHoverIdx(null);
  }, [detail.id]);

  const multiAgentHandles = useMemo(() => {
    const handles = Array.from(new Set((osc.lanes ?? []).map((l) => l.handle).filter(Boolean)));
    return handles.length > 1 ? handles : [];
  }, [osc.lanes]);

  const agentTabIds = useMemo(
    () => (multiAgentHandles.length > 1 ? ["all", ...multiAgentHandles] : []),
    [multiAgentHandles],
  );
  const agentTabs = useRovingTabs({
    tabs: agentTabIds,
    activeTab: agentFilter,
    onSelect: setAgentFilter,
  });

  const visibleSteps = useMemo<OscilloscopeStep[]>(() => {
    const base = osc.steps.length > 0 ? osc.steps : buildFallbackOscilloscope(detail).steps;
    if (agentFilter !== "all" && multiAgentHandles.includes(agentFilter)) {
      const filtered = base.filter((s) => s.handle === agentFilter);
      if (filtered.length > 0) return filtered;
    }
    return base;
  }, [osc.steps, detail, agentFilter, multiAgentHandles]);

  const defaultIdx = useMemo(() => {
    const errIdx = visibleSteps.findIndex((s) => s.category === "error" || s.category === "permission");
    if (errIdx >= 0) return errIdx;
    const wakeIdx = visibleSteps.findIndex((s) => s.category === "wake");
    if (wakeIdx >= 0) return wakeIdx;
    const slowIdx = visibleSteps.findIndex((s) => s.category === "timeout");
    if (slowIdx >= 0) return slowIdx;
    return Math.max(0, visibleSteps.length - 1);
  }, [visibleSteps]);

  useEffect(() => {
    if (!focusedTurn || focusedTurn.sessionId !== detail.id) return;
    const turnSteps = visibleSteps.filter((s) => s.turnIndex === focusedTurn.turnIndex);
    if (!turnSteps.length) return;
    const pick =
      turnSteps.find((s) => s.category === "error" || s.category === "permission") ??
      turnSteps.find((s) => s.category === "wake") ??
      turnSteps.find((s) => s.category === "timeout") ??
      turnSteps[0];
    setSelectedStepId(pick.id);
  }, [focusedTurn, detail.id, visibleSteps]);

  useEffect(() => {
    if (!activeToolFilter) return;
    const match = visibleSteps.find((s) => s.toolNames.includes(activeToolFilter));
    if (match) setSelectedStepId(match.id);
  }, [activeToolFilter, visibleSteps]);

  const activeIdx = useMemo(() => {
    if (selectedStepId) {
      const idx = visibleSteps.findIndex((s) => s.id === selectedStepId);
      if (idx >= 0) return idx;
    }
    return defaultIdx;
  }, [selectedStepId, visibleSteps, defaultIdx]);

  const displayIdx =
    hoverIdx !== null && hoverIdx >= 0 && hoverIdx < visibleSteps.length
      ? hoverIdx
      : activeIdx;
  const displayStep = visibleSteps[displayIdx] ?? visibleSteps[0];

  const bootNameSet = useMemo(
    () => new Set((osc.bootItems ?? []).map((b) => b.name)),
    [osc.bootItems],
  );

  const wakeMapByStepKey = useMemo(() => {
    const m = new Map<string, string[]>();
    for (const lane of osc.lanes ?? []) {
      for (const ev of lane.events ?? []) {
        if (ev.kind === "wake" && ev.label) {
          const k = `${lane.handle}:${ev.stepIndex}`;
          const prev = m.get(k) ?? [];
          if (!prev.includes(ev.label)) prev.push(ev.label);
          m.set(k, prev);
        }
      }
    }
    return m;
  }, [osc.lanes]);

  const { wakeIndices, errorIndices, slowIndices, blockIndices, toolMatchIndices } = useMemo(() => {
    const wake: number[] = [];
    const err: number[] = [];
    const slow: number[] = [];
    const blk: number[] = [];
    const toolM: number[] = [];
    visibleSteps.forEach((s, idx) => {
      const hasWake =
        s.category === "wake" ||
        (wakeMapByStepKey.get(`${s.handle}:${s.stepIndex}`)?.length ?? 0) > 0;
      if (hasWake) wake.push(idx);
      if (s.category === "error") err.push(idx);
      if (s.category === "timeout") slow.push(idx);
      if (s.category === "permission") blk.push(idx);
      if (activeToolFilter && s.toolNames.includes(activeToolFilter)) toolM.push(idx);
    });
    return {
      wakeIndices: wake,
      errorIndices: err,
      slowIndices: slow,
      blockIndices: blk,
      toolMatchIndices: toolM,
    };
  }, [visibleSteps, wakeMapByStepKey, activeToolFilter]);

  const stepHeights = useMemo(() => {
    const weights = visibleSteps.map((s) => {
      const durW = Math.log1p(Math.max(0, s.durationSec || 0));
      const toolW = Math.min(1.4, (s.toolNames?.length || 0) * 0.32);
      const catW =
        s.category === "error" || s.category === "timeout"
          ? 0.9
          : s.category === "wake" || s.category === "permission"
            ? 0.55
            : 0;
      return 0.35 + durW + toolW + catW;
    });
    const maxW = Math.max(1, ...weights);
    return weights.map((w) => Math.round(24 + Math.min(1, w / maxW) * 76));
  }, [visibleSteps]);

  const scrubberBins = useMemo<ScrubberBin[]>(() => {
    const total = visibleSteps.length;
    if (total === 0) return [];
    const binCount = Math.min(total, MAX_SCRUBBER_BINS);
    const out: ScrubberBin[] = [];

    const scoreStep = (idx: number): number => {
      const st = visibleSteps[idx];
      if (activeToolFilter && st.toolNames.includes(activeToolFilter)) return 100 + stepHeights[idx];
      if (st.category === "error") return 80 + stepHeights[idx];
      if (st.category === "permission") return 70 + stepHeights[idx];
      const hasWake =
        st.category === "wake" ||
        (wakeMapByStepKey.get(`${st.handle}:${st.stepIndex}`)?.length ?? 0) > 0;
      if (hasWake) return 60 + stepHeights[idx];
      if (st.category === "timeout") return 50 + stepHeights[idx];
      return stepHeights[idx];
    };

    for (let b = 0; b < binCount; b++) {
      const startIdx = Math.floor((b * total) / binCount);
      const endIdx = Math.max(startIdx, Math.floor(((b + 1) * total) / binCount) - 1);
      let maxH = 24;
      let hasErr = false;
      let hasWarn = false;
      let hasWake = false;
      let matchesTool = !activeToolFilter;
      let bestRep = startIdx;
      let bestScore = -1;

      for (let i = startIdx; i <= endIdx; i++) {
        const st = visibleSteps[i];
        if (stepHeights[i] > maxH) maxH = stepHeights[i];
        if (st.category === "error") hasErr = true;
        if (st.category === "timeout" || st.category === "permission") hasWarn = true;
        if (
          st.category === "wake" ||
          (wakeMapByStepKey.get(`${st.handle}:${st.stepIndex}`)?.length ?? 0) > 0
        ) {
          hasWake = true;
        }
        if (activeToolFilter && st.toolNames.includes(activeToolFilter)) {
          matchesTool = true;
        }
        const sc = scoreStep(i);
        if (sc > bestScore) {
          bestScore = sc;
          bestRep = i;
        }
      }

      const tone: ScrubberBin["tone"] = hasErr
        ? " is-error"
        : hasWarn
          ? " is-warn"
          : hasWake
            ? " is-wake"
            : "";

      out.push({
        binIdx: b,
        startIdx,
        endIdx,
        repIdx: bestRep,
        turnIndex: visibleSteps[startIdx].turnIndex,
        heightPct: maxH,
        tone,
        hasWake,
        matchesTool,
      });
    }
    return out;
  }, [visibleSteps, stepHeights, wakeMapByStepKey, activeToolFilter]);

  const fileMap = useMemo(() => {
    const m = new Map<string, string>();
    for (const f of detail.filesModified ?? []) m.set(f.relPath, f.fullPath);
    for (const d of detail.deliverables ?? []) m.set(d.relPath, d.fullPath);
    for (const r of detail.filesRead ?? []) m.set(r.relPath, r.fullPath);
    return m;
  }, [detail.filesModified, detail.deliverables, detail.filesRead]);

  const stepIdxAtClientX = (clientX: number): number => {
    const el = trackRef.current;
    if (!el || scrubberBins.length === 0) return 0;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return 0;
    const ratio = (clientX - rect.left) / rect.width;
    const bIdx = Math.min(
      scrubberBins.length - 1,
      Math.max(0, Math.floor(ratio * scrubberBins.length)),
    );
    return scrubberBins[bIdx].repIdx;
  };

  const handlePointerDown = (e: PointerEvent<HTMLDivElement>) => {
    draggingRef.current = true;
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch (err) {
      if (err instanceof Error) {
        draggingRef.current = true;
      }
    }
    const idx = stepIdxAtClientX(e.clientX);
    setHoverIdx(idx);
    const pick = visibleSteps[idx];
    if (pick) setSelectedStepId(pick.id);
  };

  const handlePointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const idx = stepIdxAtClientX(e.clientX);
    setHoverIdx(idx);
    if (draggingRef.current) {
      const pick = visibleSteps[idx];
      if (pick) setSelectedStepId(pick.id);
    }
  };

  const handlePointerUp = (e: PointerEvent<HTMLDivElement>) => {
    if (!draggingRef.current) return;
    draggingRef.current = false;
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch (err) {
      if (err instanceof Error) {
        draggingRef.current = false;
      }
    }
  };

  const stepByDelta = (delta: -1 | 1) => {
    if (visibleSteps.length === 0) return;
    if (activeToolFilter && toolMatchIndices.length > 0) {
      let nextMatchIdx: number;
      if (delta > 0) {
        const pos = toolMatchIndices.findIndex((i) => i > activeIdx);
        nextMatchIdx = pos >= 0 ? toolMatchIndices[pos] : toolMatchIndices[0];
      } else {
        const prevCandidates = toolMatchIndices.filter((i) => i < activeIdx);
        nextMatchIdx =
          prevCandidates.length > 0
            ? prevCandidates[prevCandidates.length - 1]
            : toolMatchIndices[toolMatchIndices.length - 1];
      }
      setSelectedStepId(visibleSteps[nextMatchIdx].id);
      return;
    }
    const next = Math.min(visibleSteps.length - 1, Math.max(0, activeIdx + delta));
    setSelectedStepId(visibleSteps[next].id);
  };

  const cycleThrough = (indices: number[]) => {
    if (indices.length === 0) return;
    const nextInGroup = indices.find((i) => i > activeIdx) ?? indices[0];
    const target = visibleSteps[nextInGroup];
    if (target) setSelectedStepId(target.id);
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      stepByDelta(-1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      stepByDelta(1);
    } else if (e.key === "Home" && visibleSteps[0]) {
      e.preventDefault();
      setSelectedStepId(visibleSteps[0].id);
    } else if (e.key === "End" && visibleSteps[visibleSteps.length - 1]) {
      e.preventDefault();
      setSelectedStepId(visibleSteps[visibleSteps.length - 1].id);
    }
  };

  const exactWokenOnStep =
    wakeMapByStepKey.get(`${displayStep.handle}:${displayStep.stepIndex}`) ?? [];
  const invokedSkillsOnStep =
    exactWokenOnStep.length > 0
      ? exactWokenOnStep
      : (displayStep.activeSkills ?? []).filter((sk) => !bootNameSet.has(sk));

  const rawSummaryTrim = (displayStep.summary || "").trim();
  const rawStderrTrim = (displayStep.stderrExcerpt || "").trim();
  const isErrorLike =
    displayStep.category === "error" ||
    displayStep.category === "permission" ||
    (displayStep.exitCode !== null && displayStep.exitCode !== 0);
  const dedupedStderr =
    rawStderrTrim &&
    rawStderrTrim !== rawSummaryTrim &&
    !rawSummaryTrim.includes(rawStderrTrim)
      ? rawStderrTrim
      : "";
  const errorHeadline =
    isErrorLike &&
    rawSummaryTrim &&
    !/^(Used|Ran|Turn)\b/i.test(rawSummaryTrim)
      ? localizeStepSummary(rawSummaryTrim, isZh)
      : "";

  const readFiles = displayStep.readFiles ?? [];
  const touchedFiles = displayStep.touchedFiles ?? [];
  const durLabel = formatStepDur(displayStep.durationSec);
  const showModelOnStep =
    Boolean(displayStep.model) && (detail.modelsUsed?.length ?? 0) > 1;

  const cleanFileChip = (fp: string) =>
    fp.includes("/.gemini/") && fp.includes("/brain/")
      ? fp.split("/").pop() || fp
      : fp;

  return (
    <section className="osc-module" data-slot="lifecycle-oscilloscope">
      <div className="osc-toolbar">
        <div className="osc-nav-cluster">
          <button
            type="button"
            className="osc-step-btn"
            aria-label={tx("sessions.osc.prevStep")}
            title={tx("sessions.osc.prevStep")}
            disabled={visibleSteps.length <= 1 || (!activeToolFilter && activeIdx <= 0)}
            onClick={() => stepByDelta(-1)}
          >
            <ChevronLeft size={14} aria-hidden="true" />
          </button>

          <span className="osc-step-counter">
            <strong>{`#${displayIdx + 1}`}</strong>
            <span className="osc-muted-slash">{`/ ${visibleSteps.length}`}</span>
          </span>

          <button
            type="button"
            className="osc-step-btn"
            aria-label={tx("sessions.osc.nextStep")}
            title={tx("sessions.osc.nextStep")}
            disabled={
              visibleSteps.length <= 1 ||
              (!activeToolFilter && activeIdx >= visibleSteps.length - 1)
            }
            onClick={() => stepByDelta(1)}
          >
            <ChevronRight size={14} aria-hidden="true" />
          </button>

          <span className="osc-step-meta">
            <span>{`T${displayStep.turnIndex}`}</span>
            <span>·</span>
            <span>{formatClock(displayStep.offsetSec)}</span>
            {durLabel && (
              <>
                <span>·</span>
                <span>{durLabel}</span>
              </>
            )}
            {multiAgentHandles.length > 1 && (
              <>
                <span>·</span>
                <span>{displayStep.handle}</span>
              </>
            )}
            {showModelOnStep && (
              <>
                <span>·</span>
                <span>{displayStep.model}</span>
              </>
            )}
          </span>
        </div>

        <div className="osc-jump-cluster">
          {activeToolFilter && onClearToolFilter && (
            <button
              type="button"
              className="osc-jump-pill is-active"
              onClick={onClearToolFilter}
            >
              <span>{`${activeToolFilter} (${toolMatchIndices.length})`}</span>
              <X size={11} aria-hidden="true" />
            </button>
          )}
          {wakeIndices.length > 0 && (
            <button
              type="button"
              className="osc-jump-pill"
              onClick={() => cycleThrough(wakeIndices)}
            >
              {`◆ ${wakeIndices.length}`}
            </button>
          )}
          {errorIndices.length > 0 && (
            <button
              type="button"
              className="osc-jump-pill is-error"
              onClick={() => cycleThrough(errorIndices)}
            >
              {`⊗ ${errorIndices.length}`}
            </button>
          )}
          {slowIndices.length > 0 && (
            <button
              type="button"
              className="osc-jump-pill is-warn"
              onClick={() => cycleThrough(slowIndices)}
            >
              {`⏱ ${slowIndices.length}`}
            </button>
          )}
          {blockIndices.length > 0 && (
            <button
              type="button"
              className="osc-jump-pill is-warn"
              onClick={() => cycleThrough(blockIndices)}
            >
              {`⊘ ${blockIndices.length}`}
            </button>
          )}
        </div>
      </div>

      {multiAgentHandles.length > 1 && (
        <div
          className="osc-agent-pills"
          role="tablist"
          aria-label={tx("sessions.osc.agentFilterAria")}
        >
          <button
            type="button"
            {...agentTabs.getTabProps("all")}
            className={`osc-jump-pill${agentFilter === "all" ? " is-active" : ""}`}
            onClick={() => setAgentFilter("all")}
          >
            {tx("sessions.osc.allAgents")}
          </button>
          {multiAgentHandles.map((h) => (
            <button
              key={h}
              type="button"
              {...agentTabs.getTabProps(h)}
              className={`osc-jump-pill${agentFilter === h ? " is-active" : ""}`}
              onClick={() => setAgentFilter(h)}
            >
              {h}
            </button>
          ))}
        </div>
      )}

      <div
        className="osc-tabpanel"
        {...(multiAgentHandles.length > 1 ? agentTabs.getPanelProps(agentFilter) : {})}
      >
      <div
        ref={trackRef}
        role="slider"
        tabIndex={0}
        aria-label={tx("sessions.osc.activityLane")}
        aria-valuemin={1}
        aria-valuemax={visibleSteps.length}
        aria-valuenow={displayIdx + 1}
        className="osc-scrubber"
        onKeyDown={handleKeyDown}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
        onPointerLeave={() => {
          if (!draggingRef.current) setHoverIdx(null);
        }}
      >
        {scrubberBins.map((bin, idx) => {
          const isTurnStart = idx > 0 && bin.turnIndex !== scrubberBins[idx - 1].turnIndex;
          const isCurrent = displayIdx >= bin.startIdx && displayIdx <= bin.endIdx;
          return (
            <span
              key={`bin:${bin.binIdx}`}
              className={`osc-bar-slot${isTurnStart ? " is-turn-start" : ""}${isCurrent ? " is-selected" : ""}${!bin.matchesTool ? " is-dimmed" : ""}`}
            >
              {bin.hasWake && <span className="osc-wake-dot" aria-hidden="true" />}
              <span
                className={`osc-bar-fill${bin.tone}`}
                style={{ height: `${bin.heightPct}%` }}
              />
            </span>
          );
        })}
      </div>

      <div className="osc-evidence" data-slot="selected-step-evidence">
        <div className="osc-step-chips">
          {exactWokenOnStep.map((sk) =>
            onInspectSkill ? (
              <button
                key={`w:${sk}`}
                type="button"
                className="sw-pill is-skill"
                onClick={() => onInspectSkill(sk)}
              >
                {`◆ ${sk}`}
              </button>
            ) : (
              <span key={`w:${sk}`} className="osc-context-tag is-strong">
                {`◆ ${sk}`}
              </span>
            ),
          )}

          {exactWokenOnStep.length === 0 &&
            invokedSkillsOnStep.slice(0, 2).map((sk) =>
              onInspectSkill ? (
                <button
                  key={`sk:${sk}`}
                  type="button"
                  className="sw-pill"
                  onClick={() => onInspectSkill(sk)}
                >
                  {`◆ ${sk}`}
                </button>
              ) : (
                <span key={`sk:${sk}`} className="osc-context-tag">
                  {`◆ ${sk}`}
                </span>
              ),
            )}

          {displayStep.toolNames.map((tn) => (
            <span
              key={`tool:${tn}`}
              className={`osc-context-tag${activeToolFilter === tn ? " is-strong" : ""}`}
            >
              {tn}
            </span>
          ))}

          {displayStep.exitCode !== null && displayStep.exitCode !== 0 && (
            <span className="osc-context-tag is-error">
              {tx("sessions.osc.exitCode", { code: displayStep.exitCode })}
            </span>
          )}

          {displayStep.toolNames.length === 0 &&
            exactWokenOnStep.length === 0 &&
            !displayStep.cmd &&
            !errorHeadline && (
              <span className="osc-quiet-summary">
                {localizeStepSummary(rawSummaryTrim, isZh)}
              </span>
            )}
        </div>

        {(displayStep.cmd || errorHeadline || dedupedStderr) && (
          <div className="osc-payload-box">
            {displayStep.cmd && <div>{`$ ${displayStep.cmd}`}</div>}
            {displayStep.commandRisk && <CommandRiskStrip risk={displayStep.commandRisk} compact />}
            {errorHeadline && <div className="osc-payload-err">{errorHeadline}</div>}
            {dedupedStderr && <div className="osc-payload-err">{dedupedStderr}</div>}
          </div>
        )}

        {(readFiles.length > 0 || touchedFiles.length > 0) && (
          <div className="osc-files-stack">
            {readFiles.length > 0 && (
              <div className="osc-file-line">
                <span className="osc-io-tag">{tx("sessions.osc.readTag")}</span>
                <div className="osc-chip-row">
                  {readFiles.map((fp) => (
                    <button
                      key={`r:${fp}`}
                      type="button"
                      className="sw-pill"
                      onClick={() => onInspectFile?.(fp, fileMap.get(fp))}
                    >
                      {cleanFileChip(fp)}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {touchedFiles.length > 0 && (
              <div className="osc-file-line">
                <span className="osc-io-tag is-edit">{tx("sessions.osc.editTag")}</span>
                <div className="osc-chip-row">
                  {touchedFiles.map((fp) => (
                    <button
                      key={`w:${fp}`}
                      type="button"
                      className="sw-pill"
                      onClick={() => onInspectFile?.(fp, fileMap.get(fp))}
                    >
                      {cleanFileChip(fp)}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}
      </div>
      </div>
    </section>
  );
}
