import { useEffect, useRef, useState } from "react";
import { Check, Copy, RefreshCw, ShieldCheck, X } from "lucide-react";
import { fetchGatePolicy, getCachedGatePolicy } from "../../api/bountyClient";
import { t, useLocale } from "../../i18n/locale";
import type { GatePolicyResponse } from "../../types/bounty";
import { useClipboardCopy } from "../manage/useClipboardCopy";

export interface GatePolicyDrawerProps { open: boolean; mockState: string | null; repo?: string | null; onClose: () => void; }

export function GatePolicyDrawer({ open, mockState, repo, onClose }: GatePolicyDrawerProps) {
  const locale = useLocale();
  const effectiveRepo = mockState ? undefined : repo || undefined;
  const cacheKey = `${mockState ?? ""}|${effectiveRepo ?? ""}`;
  const cachedPolicy = open ? getCachedGatePolicy(mockState, effectiveRepo) : null;
  const [policyState, setPolicyState] = useState<{ key: string; payload: GatePolicyResponse } | null>(() => {
    const init = open ? getCachedGatePolicy(mockState, effectiveRepo) : null;
    return init ? { key: cacheKey, payload: init } : null;
  });
  const policy = policyState && policyState.key === cacheKey ? policyState.payload : cachedPolicy;
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const openerRef = useRef<HTMLElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const { copiedKey, handleCopyText } = useClipboardCopy();

  useEffect(() => {
    if (open) {
      openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      window.setTimeout(() => closeBtnRef.current?.focus({ preventScroll: true }), 20);
      return;
    }
    const op = openerRef.current;
    openerRef.current = null;
    if (op?.isConnected) op.focus({ preventScroll: true });
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape" && !e.defaultPrevented) { e.preventDefault(); onClose(); } };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController(), warm = getCachedGatePolicy(mockState, effectiveRepo);
    setLoading(!warm); setError(null);
    fetchGatePolicy(mockState, ctrl.signal, effectiveRepo)
      .then((res) => { if (!ctrl.signal.aborted) { setPolicyState({ key: cacheKey, payload: res }); setError(null); } })
      .catch((err: unknown) => { if (!ctrl.signal.aborted && !warm) setError(err instanceof Error ? err.message : t("bounty.hall.unavailableTitle", undefined, locale)); })
      .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    return () => ctrl.abort();
  }, [open, mockState, effectiveRepo, cacheKey, reloadTick, locale]);

  if (!open) return null;
  const cmds = policy?.commands;
  const commandRows = ([
    ["merge", "bounty.policy.cmdMerge", cmds?.mergeGateCmd],
    ["fast", "bounty.policy.cmdFast", cmds?.fastGateCmd],
    ["smoke", "bounty.policy.cmdSmoke", cmds?.spikeSmokeCmd],
    ["visual", "bounty.policy.cmdVisual", cmds?.visualProbeCmd],
  ] as const).filter(([, , v]) => Boolean(v)).map(([id, lk, value]) => ({ id, label: t(lk), value: value as string }));

  return (
    <div className="tp-sheet-backdrop bh-drawer-backdrop" onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <aside role="dialog" aria-modal="true" data-slot="gate-policy-drawer" data-open="true" className="tp-sheet bh-drawer bh-policy-drawer" aria-label={t("bounty.policy.title")}>
        <div className="tp-sheet-head">
          <div className="tp-sheet-head-copy">
            <h2 className="tp-sheet-title bh-policy-head-title"><ShieldCheck size={16} className="icon-shrink" aria-hidden="true" /><span>{t("bounty.policy.title")}</span></h2>
            <span className="tp-sheet-sub">{t("bounty.policy.sub")}</span>
          </div>
          <div className="tp-sheet-actions">
            <button type="button" className="tp-keycap bh-icon-keycap" onClick={() => setReloadTick((n) => n + 1)} disabled={loading} aria-label={t("common.action.refresh")} title={t("common.action.refresh")}><RefreshCw size={13} className={loading ? "is-spinning" : ""} aria-hidden="true" /></button>
            <button ref={closeBtnRef} type="button" className="tp-keycap bh-icon-keycap" onClick={onClose} aria-label={t("bounty.drawer.closeTip")} title={t("bounty.drawer.closeTip")}><X size={14} aria-hidden="true" /></button>
          </div>
        </div>
        <div className="tp-sheet-body">
          {loading && !policy ? <p className="tp-popover-meta tp-mono">{t("bounty.policy.loading")}</p>
            : error ? <p className="bh-form-error" role="alert">{error}</p>
            : policy ? (
              <div className="bh-drawer-section-stack">
                <div className="bh-policy-status-strip">
                  <span className="tp-mono bh-policy-repo" title={policy.repoPath}>{policy.repoPath}</span>
                  <div className="bh-policy-badges">
                    <span className={`bh-policy-badge tp-mono${policy.manifestFound === false ? " is-warn" : " is-ok"}`}>{t(policy.manifestFound === false ? "bounty.policy.manifestMissing" : "bounty.policy.manifestFound")}</span>
                    <span className={`bh-policy-badge tp-mono${policy.visualProbeAvailable ? " is-ok" : " is-muted"}`} title={policy.visualProbeReason || undefined}>{t("bounty.policy.visualProbe")}: {t(policy.visualProbeAvailable ? "bounty.policy.visualAvailable" : "bounty.policy.visualUnavailable")}</span>
                  </div>
                </div>
                <section className="tp-inspector-block">
                  <span className="tp-inspector-label">{t("bounty.policy.protectedPaths", { n: policy.protectedPaths.length })}</span>
                  {policy.protectedPaths.length === 0 ? <p className="bh-empty-copy">{t("bounty.policy.noProtectedPaths")}</p>
                    : <div className="bh-policy-path-pills">{policy.protectedPaths.map((p) => <code key={p} className="bh-policy-path-pill tp-mono">{p}</code>)}</div>}
                </section>
                {commandRows.length > 0 && (
                  <section className="tp-inspector-block">
                    <span className="tp-inspector-label">{t("bounty.policy.commands")}</span>
                    <div className="bh-policy-cmd-list">
                      {commandRows.map((row) => (
                        <div key={row.id} className="bh-policy-cmd-row">
                          <div className="bh-policy-cmd-head">
                            <span className="bh-policy-cmd-label">{row.label}</span>
                            <button type="button" className="tp-keycap bh-compact-btn" onClick={() => handleCopyText(`policy-cmd-${row.id}`, row.value)}>
                              {copiedKey === `policy-cmd-${row.id}` ? <Check size={12} className="icon-shrink" aria-hidden="true" /> : <Copy size={12} className="icon-shrink" aria-hidden="true" />}
                              <span>{t(copiedKey === `policy-cmd-${row.id}` ? "common.action.copied" : "common.action.copy")}</span>
                            </button>
                          </div>
                          <pre className="bh-policy-cmd-pre tp-mono">{row.value}</pre>
                        </div>
                      ))}
                    </div>
                  </section>
                )}
                <section className="tp-inspector-block">
                  <span className="tp-inspector-label">{t("bounty.policy.stages", { n: policy.stages.length })}</span>
                  <ol className="bh-policy-stage-list">
                    {policy.stages.map((stage, idx) => {
                      const dk = `bounty.stage.${stage.id}.desc`, tr = t(dk);
                      return (
                        <li key={stage.id} className="bh-policy-stage-item">
                          <span className="bh-policy-stage-num tp-mono">{idx + 1}</span>
                          <div className="bh-policy-stage-copy"><span className="bh-policy-stage-name">{stage.label}</span><p className="bh-policy-stage-desc">{tr !== dk ? tr : stage.description}</p></div>
                        </li>
                      );
                    })}
                  </ol>
                </section>
                <section className="tp-inspector-block">
                  <span className="tp-inspector-label">{t("bounty.policy.astRules", { n: policy.astGrepRules.length })}</span>
                  {policy.astGrepRules.length === 0 ? <p className="bh-empty-copy">{t("bounty.policy.noAstRules")}</p> : (
                    <ul className="bh-policy-rule-list">
                      {policy.astGrepRules.map((rule) => (
                        <li key={rule.id} className="bh-policy-rule-card">
                          <div className="bh-policy-rule-head">
                            <code className="bh-policy-rule-id tp-mono">{rule.id}</code>
                            <div className="bh-policy-rule-tags tp-mono">
                              {rule.language && <span className="bh-policy-rule-lang">{rule.language}</span>}
                              <span className={`bh-policy-rule-sev is-${rule.severity.toLowerCase()}`}>{rule.severity}</span>
                            </div>
                          </div>
                          <p className="bh-policy-rule-msg">{rule.message}</p>
                          {rule.files.length > 0 && <div className="bh-policy-rule-files tp-mono">{rule.files.join(" · ")}</div>}
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              </div>
            ) : null}
        </div>
      </aside>
    </div>
  );
}
