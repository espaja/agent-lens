import { useEffect, useMemo, useState } from "react";
import { Camera, ChevronDown, ChevronRight, SlidersHorizontal } from "lucide-react";
import { captureVisualDiff } from "../../api/bountyClient";
import { t, useLocale } from "../../i18n/locale";
import type { VisualArtifactItem } from "../../types/bounty";
import { useRovingTabs } from "../ui/useRovingTabs";

export interface VisualDiffPanelProps {
  bountyId: string; repoPath?: string | null; artifacts: VisualArtifactItem[]; changedFilePaths?: string[];
  probeAvailable?: boolean; probeReason?: string | null; mockState?: string | null;
  onArtifactsCaptured?: (artifacts: VisualArtifactItem[]) => void;
}

const UI_FILE_RE = /(?:^|\/)(?:web\/src\/|src\/(?:components|pages|styles|views)\/)|(?:\.(?:tsx|jsx|css|scss|less|html|svg|vue|svelte))$/i;

function loadImg(src: string): Promise<HTMLImageElement> {
  return new Promise((res, rej) => {
    const img = new Image();
    if (!src.startsWith("data:")) img.crossOrigin = "anonymous";
    img.onload = () => res(img); img.onerror = () => rej(new Error("image_load_failed")); img.src = src;
  });
}

function computeCanvasPixelDiffPct(baseImg: HTMLImageElement, headImg: HTMLImageElement): number | null {
  if (typeof document === "undefined") return null;
  const maxW = Math.max(baseImg.naturalWidth, headImg.naturalWidth), maxH = Math.max(baseImg.naturalHeight, headImg.naturalHeight);
  if (maxW <= 0 || maxH <= 0) return null;
  const sc = maxW > 720 ? 720 / maxW : 1, w = Math.max(1, Math.round(maxW * sc)), h = Math.max(1, Math.round(maxH * sc));
  const draw = (img: HTMLImageElement) => {
    const c = document.createElement("canvas"); c.width = w; c.height = h;
    const ctx = c.getContext("2d"); if (!ctx) return null;
    ctx.clearRect(0, 0, w, h); ctx.drawImage(img, 0, 0, Math.max(1, Math.round(img.naturalWidth * sc)), Math.max(1, Math.round(img.naturalHeight * sc)));
    return ctx.getImageData(0, 0, w, h).data;
  };
  const d1 = draw(baseImg), d2 = draw(headImg);
  if (!d1 || !d2) return null;
  let changed = 0;
  for (let i = 0; i < d1.length; i += 4) if (Math.abs(d1[i] - d2[i]) > 10 || Math.abs(d1[i + 1] - d2[i + 1]) > 10 || Math.abs(d1[i + 2] - d2[i + 2]) > 10 || Math.abs(d1[i + 3] - d2[i + 3]) > 10) changed += 1;
  return (changed / (w * h)) * 100;
}

function appendRepoParam(url: string, repoPath?: string | null, mockState?: string | null): string {
  const repo = (repoPath || "").trim();
  if (!url || !repo || mockState || url.startsWith("data:") || /[?&]repo=/.test(url)) return url;
  return `${url}${url.includes("?") ? "&" : "?"}repo=${encodeURIComponent(repo)}`;
}

export function VisualDiffPanel({ bountyId, repoPath, artifacts, changedFilePaths, probeAvailable, probeReason, mockState, onArtifactsCaptured }: VisualDiffPanelProps) {
  const locale = useLocale();
  const tx = (k: string, vars?: Record<string, string | number>) => t(k, vars, locale);
  const hasUiChanges = useMemo(() => changedFilePaths === undefined ? true : changedFilePaths.some((fp) => UI_FILE_RE.test(fp)), [changedFilePaths]);
  const [expanded, setExpanded] = useState(false);
  const [userToggled, setUserToggled] = useState(false);
  const [selectedIdx, setSelectedIdx] = useState(0);
  const [splitPct, setSplitPct] = useState(50);
  const [capturing, setCapturing] = useState(false);
  const [captureError, setCaptureError] = useState<string | null>(null);
  const [pixelDiffPct, setPixelDiffPct] = useState<number | null>(null);
  const [measuring, setMeasuring] = useState(false);

  useEffect(() => { setSelectedIdx(0); setSplitPct(50); setCaptureError(null); setUserToggled(false); setExpanded(false); }, [bountyId, repoPath, artifacts.length]);
  const resolvedArtifacts = useMemo(
    () =>
      artifacts.map((a) => ({
        ...a,
        baseUrl: appendRepoParam(a.baseUrl, repoPath, mockState),
        headUrl: appendRepoParam(a.headUrl, repoPath, mockState),
      })),
    [artifacts, repoPath, mockState],
  );
  const active = resolvedArtifacts[selectedIdx] ?? resolvedArtifacts[0] ?? null;
  const activeIdxKey = String(active ? (resolvedArtifacts[selectedIdx] ? selectedIdx : 0) : 0);
  const vpTabKeys = useMemo(() => resolvedArtifacts.map((_, idx) => String(idx)), [resolvedArtifacts]);
  const vpTabs = useRovingTabs({
    tabs: vpTabKeys,
    activeTab: active ? activeIdxKey : null,
    onSelect: (key) => setSelectedIdx(Number(key)),
  });

  useEffect(() => {
    if (!active) { setPixelDiffPct(null); setMeasuring(false); return; }
    let cancelled = false; setMeasuring(true); setPixelDiffPct(null);
    Promise.all([loadImg(active.baseUrl), loadImg(active.headUrl)])
      .then(([b, h]) => { if (!cancelled) setPixelDiffPct(computeCanvasPixelDiffPct(b, h)); })
      .catch(() => { if (!cancelled) setPixelDiffPct(null); })
      .finally(() => { if (!cancelled) setMeasuring(false); });
    return () => { cancelled = true; };
  }, [active]);

  useEffect(() => { if (!userToggled && artifacts.length > 0 && hasUiChanges && pixelDiffPct !== null && pixelDiffPct >= 0.005) setExpanded(true); }, [artifacts.length, hasUiChanges, pixelDiffPct, userToggled]);

  const isMock = Boolean(mockState), canCapture = !isMock && probeAvailable !== false && !capturing;
  const disabledReason = isMock ? tx("bounty.visual.mockReadOnly") : probeAvailable === false ? (probeReason || tx("bounty.visual.unavailable")) : undefined;
  const isQuiet = !expanded && (artifacts.length === 0 || !hasUiChanges || (pixelDiffPct !== null && pixelDiffPct < 0.005));

  const handleCapture = async () => {
    if (!canCapture) return;
    setCapturing(true); setCaptureError(null);
    try {
      const res = await captureVisualDiff(bountyId, undefined, repoPath);
      setUserToggled(true); setExpanded(true); setSelectedIdx(0); onArtifactsCaptured?.(res.visualArtifacts || []);
    } catch (err: unknown) { setCaptureError(err instanceof Error ? err.message : tx("bounty.visual.unavailable")); }
    finally { setCapturing(false); }
  };

  return (
    <section className="bh-visual-panel" data-slot="visual-diff-panel" aria-label={tx("bounty.visual.title")}>
      <div className="bh-visual-head">
        <button type="button" className="bh-visual-toggle" aria-expanded={expanded} onClick={() => { setUserToggled(true); setExpanded((p) => !p); }}>
          {expanded ? <ChevronDown size={14} className="icon-shrink" aria-hidden="true" /> : <ChevronRight size={14} className="icon-shrink" aria-hidden="true" />}
          <SlidersHorizontal size={13} className="icon-shrink" aria-hidden="true" />
          <span className="bh-visual-title">{tx(isQuiet ? "bounty.visual.noVisualChanges" : "bounty.visual.title")}</span>
          {artifacts.length > 0 && !isQuiet && <span className="bh-visual-count tp-mono">{artifacts.length}</span>}
        </button>
        <div className="bh-visual-head-actions">
          {active && !isQuiet && (
            <span className="bh-visual-diff-badge tp-mono" data-slot="visual-pixel-diff">
              {measuring ? tx("bounty.visual.pixelMeasuring") : pixelDiffPct === null ? "--" : pixelDiffPct < 0.005 ? tx("bounty.visual.pixelIdentical") : tx("bounty.visual.pixelDiff", { pct: pixelDiffPct.toFixed(2) })}
            </span>
          )}
          <button type="button" data-action="capture-visual-diff" className="tp-keycap bh-compact-btn" disabled={!canCapture} title={disabledReason || tx("bounty.visual.capture")} onClick={() => void handleCapture()}>
            <Camera size={12} className="icon-shrink" aria-hidden="true" />
            <span>{tx(capturing ? "bounty.visual.capturing" : "bounty.visual.capture")}</span>
          </button>
        </div>
      </div>
      {captureError && <p className="bh-form-error bh-visual-error" role="alert">{captureError}</p>}
      {expanded && (
        <div className="bh-visual-body">
          {!active ? <p className="bh-visual-empty-hint">{disabledReason || tx("bounty.visual.emptyHint")}</p> : (
            <>
              <div className="bh-visual-meta-bar">
                <div className="tp-well bh-visual-vp-tabs" role="tablist" aria-label={locale === "zh-CN" ? "已采集视口" : "Captured viewports"}>
                  {artifacts.map((item, idx) => (
                    <button key={`${item.attemptId}-${item.viewport}-${item.route}-${idx}`} type="button" {...vpTabs.getTabProps(String(idx))} className={`bh-visual-vp-btn tp-mono${idx === selectedIdx ? " is-active" : ""}`} onClick={() => setSelectedIdx(idx)}>{item.viewport}</button>
                  ))}
                </div>
                <span className="bh-visual-route tp-mono" title={active.route}>{active.route}</span>
              </div>
              <div {...vpTabs.getPanelProps(activeIdxKey)}>
              <div className="bh-visual-stage">
                <img src={active.baseUrl} alt={`${tx("bounty.visual.before")} (${active.viewport})`} className="bh-visual-img bh-visual-img-base" />
                <div className="bh-visual-head-overlay" style={{ clipPath: `inset(0 0 0 ${splitPct}%)` }}>
                  <img src={active.headUrl} alt={`${tx("bounty.visual.after")} (${active.viewport})`} className="bh-visual-img bh-visual-img-head" />
                </div>
                <div className="bh-visual-divider" style={{ left: `${splitPct}%` }} aria-hidden="true" />
                <span className="bh-visual-corner is-base tp-mono">{tx("bounty.visual.before")}</span>
                <span className="bh-visual-corner is-head tp-mono">{tx("bounty.visual.after")}</span>
              </div>
              <div className="bh-visual-slider-row">
                <span className="tp-mono bh-visual-slider-label">{tx("bounty.visual.before")}</span>
                <input type="range" min={0} max={100} value={splitPct} aria-label={tx("bounty.visual.sliderAria")} className="bh-visual-range" onChange={(e) => setSplitPct(Number(e.target.value))} />
                <span className="tp-mono bh-visual-slider-label">{tx("bounty.visual.after")}</span>
              </div>
              </div>
            </>
          )}
        </div>
      )}
    </section>
  );
}
