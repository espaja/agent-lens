import { useEffect, useRef, useState, type FormEvent } from "react";
import { Check, ChevronDown, X } from "lucide-react";
import type { BountyDraftIntent } from "../App";
import { createBounty } from "../api/bountyClient";
import { t, useLocale } from "../i18n/locale";
import type {
  BountyActionResponse,
  BountyExecutionBackend,
  BountyMode,
  BountyRepoOption,
} from "../types/bounty";
import { useDialogSurface } from "./ui/useDialogSurface";

export interface NewBountyModalProps {
  open: boolean;
  initialLaunchMode?: "open_app" | "background";
  draftIntent?: BountyDraftIntent | null;
  repos?: BountyRepoOption[];
  defaultRepoPath?: string;
  onClose: () => void;
  onCreated: (res: BountyActionResponse, launchMode: "open_app" | "background") => void;
}

export function NewBountyModal({
  open,
  initialLaunchMode = "background",
  draftIntent,
  repos = [],
  defaultRepoPath = "",
  onClose,
  onCreated,
}: NewBountyModalProps) {
  const locale = useLocale();
  const tx = (k: string, params?: Record<string, string | number>) => t(k, params, locale);

  const [launchMode, setLaunchMode] = useState<"open_app" | "background">(initialLaunchMode);
  const [mode, setMode] = useState<BountyMode>(draftIntent?.mode ?? "deliver");
  const [repoPath, setRepoPath] = useState<string>(
    draftIntent?.repoPath || defaultRepoPath || repos[0]?.repoPath || "",
  );
  const [objective, setObjective] = useState<string>(draftIntent?.objective ?? "");
  const [invariantsText, setInvariantsText] = useState<string>(
    draftIntent?.hardInvariants?.join("\n") ?? "",
  );
  const [maxStrikes, setMaxStrikes] = useState<string>("2");
  const [bountyId, setBountyId] = useState<string>("");
  const [executionBackend, setExecutionBackend] = useState<BountyExecutionBackend>("auto");
  const [repoMenuOpen, setRepoMenuOpen] = useState<boolean>(false);
  const [advancedOpen, setAdvancedOpen] = useState<boolean>(false);
  const [busy, setBusy] = useState<boolean>(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const objectiveRef = useRef<HTMLTextAreaElement | null>(null);
  const repoPickerRef = useRef<HTMLDivElement | null>(null);
  const repoTriggerRef = useRef<HTMLButtonElement | null>(null);
  const menuClosedByPointerDownRef = useRef<boolean>(false);
  const prevOpenRef = useRef<boolean>(false);

  const { surfaceRef, backdropProps } = useDialogSurface<HTMLDivElement>({
    open,
    onClose,
    canClose: !busy,
    initialFocusRef: objectiveRef,
    onBeforeEscape: () => {
      if (repoMenuOpen) {
        setRepoMenuOpen(false);
        repoTriggerRef.current?.focus({ preventScroll: true });
        return true;
      }
      return false;
    },
    onBeforeBackdropDismiss: () => {
      if (menuClosedByPointerDownRef.current) {
        menuClosedByPointerDownRef.current = false;
        repoTriggerRef.current?.focus({ preventScroll: true });
        return true;
      }
      if (repoMenuOpen) {
        setRepoMenuOpen(false);
        repoTriggerRef.current?.focus({ preventScroll: true });
        return true;
      }
      return false;
    },
  });

  useEffect(() => {
    if (open && !prevOpenRef.current) {
      setLaunchMode(initialLaunchMode);
      setMode(draftIntent?.mode ?? "deliver");
      setRepoPath(draftIntent?.repoPath || defaultRepoPath || repos[0]?.repoPath || "");
      setObjective(draftIntent?.objective ?? "");
      setInvariantsText(draftIntent?.hardInvariants?.join("\n") ?? "");
      setMaxStrikes("2");
      setBountyId("");
      setExecutionBackend("auto");
      setRepoMenuOpen(false);
      setAdvancedOpen(false);
      setErrorMsg(null);
    } else if (!open && prevOpenRef.current) {
      setRepoMenuOpen(false);
    }
    prevOpenRef.current = open;
  }, [open, initialLaunchMode, draftIntent, defaultRepoPath, repos]);

  useEffect(() => {
    if (!open || repoPath) return;
    const fallback = defaultRepoPath || repos[0]?.repoPath || "";
    if (fallback) setRepoPath(fallback);
  }, [open, repoPath, defaultRepoPath, repos]);

  useEffect(() => {
    if (!open || !repoMenuOpen) return;
    const onDocMouseDown = (e: MouseEvent) => {
      if (
        repoPickerRef.current &&
        e.target instanceof Node &&
        !repoPickerRef.current.contains(e.target)
      ) {
        menuClosedByPointerDownRef.current = true;
        setRepoMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, [open, repoMenuOpen]);

  if (!open) return null;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const trimmedObj = objective.trim();
    if (!trimmedObj) {
      setErrorMsg(tx("bounty.modal.objectiveRequired"));
      objectiveRef.current?.focus();
      return;
    }
    const parsedStrikes = Math.max(1, Math.min(5, Number.parseInt(maxStrikes, 10) || 2));
    const invariants = invariantsText
      .split("\n")
      .map((ln) => ln.replace(/^[-*•]\s*/, "").trim())
      .filter(Boolean);

    const resolvedRepoPath = repoPath.trim() || defaultRepoPath.trim() || repos[0]?.repoPath || "";

    setBusy(true);
    setErrorMsg(null);
    try {
      const res = await createBounty({
        id: bountyId.trim() || undefined,
        repoPath: resolvedRepoPath || undefined,
        mode,
        launchMode,
        executionBackend: launchMode === "open_app" ? "auto" : executionBackend,
        objective: trimmedObj,
        hardInvariants: invariants.length > 0 ? invariants : undefined,
        maxStrikes: parsedStrikes,
      });
      setObjective("");
      setInvariantsText("");
      setBountyId("");
      onCreated(res, launchMode);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="bh-modal-backdrop" {...backdropProps}>
      <div
        ref={surfaceRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        data-slot="new-bounty-modal"
        aria-labelledby="bh-new-task-title"
        className="bh-modal"
      >
        <header className="bh-modal-head">
          <h2 id="bh-new-task-title" className="bh-modal-title">
            {tx("bounty.modal.title")}
          </h2>
          <button
            type="button"
            data-action="close-modal"
            disabled={busy}
            aria-label={tx("common.action.close")}
            className="bh-keycap-quiet bh-icon-keycap"
            onClick={onClose}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </header>

        <form onSubmit={handleSubmit} className="bh-modal-body">
          <div className="bh-field-group">
            <span className="bh-field-label">{tx("bounty.launch.label")}</span>
            <div className="bh-launch-grid">
              <button
                type="button"
                data-launch-mode="open_app"
                aria-pressed={launchMode === "open_app"}
                disabled={busy}
                className={`bh-launch-card${launchMode === "open_app" ? " is-selected" : ""}`}
                onClick={() => setLaunchMode("open_app")}
              >
                <span className="bh-launch-title">{tx("bounty.launch.openAppTitle")}</span>
                <span className="bh-launch-desc">{tx("bounty.launch.openAppDesc")}</span>
              </button>
              <button
                type="button"
                data-launch-mode="background"
                aria-pressed={launchMode === "background"}
                disabled={busy}
                className={`bh-launch-card${launchMode === "background" ? " is-selected" : ""}`}
                onClick={() => setLaunchMode("background")}
              >
                <span className="bh-launch-title">{tx("bounty.launch.bgTitle")}</span>
                <span className="bh-launch-desc">{tx("bounty.launch.bgDesc")}</span>
              </button>
            </div>
          </div>

          <div className="bh-field-group">
            <span className="bh-field-label">{tx("bounty.modal.mode")}</span>
            <div className="bh-mode-grid">
              {(["deliver", "explore"] as const).map((m) => (
                <button
                  key={m}
                  type="button"
                  data-mode-option={m}
                  aria-pressed={mode === m}
                  disabled={busy}
                  className={`bh-mode-option${mode === m ? " is-selected" : ""}`}
                  onClick={() => setMode(m)}
                >
                  <span className="bh-launch-title">
                    {tx(m === "deliver" ? "bounty.mode.deliver" : "bounty.mode.explore")}
                  </span>
                  <span className="bh-launch-desc">
                    {tx(m === "deliver" ? "bounty.modal.deliverDesc" : "bounty.modal.exploreDesc")}
                  </span>
                </button>
              ))}
            </div>
          </div>

          {repos.length > 1 && (
            <div className="bh-field-group">
              <span className="bh-field-label">{tx("bounty.bundle.defaultRepo")}</span>
              <div ref={repoPickerRef} className="bh-repo-picker">
                <button
                  ref={repoTriggerRef}
                  type="button"
                  disabled={busy}
                  aria-expanded={repoMenuOpen}
                  aria-haspopup="listbox"
                  className="bh-repo-trigger"
                  onClick={() => setRepoMenuOpen((v) => !v)}
                >
                  <span className="bh-repo-trigger-name">
                    {repos.find((r) => r.repoPath === repoPath)?.repoName ||
                      repos[0]?.repoName ||
                      repoPath}
                  </span>
                  <ChevronDown size={13} className="icon-shrink" aria-hidden="true" />
                </button>
                {repoMenuOpen && (
                  <div className="bh-repo-popover" role="listbox">
                    {repos.map((r) => {
                      const isSel = repoPath === r.repoPath;
                      return (
                        <button
                          key={r.repoPath}
                          type="button"
                          role="option"
                          aria-selected={isSel}
                          className={`bh-repo-option${isSel ? " is-selected" : ""}`}
                          onClick={() => {
                            setRepoPath(r.repoPath);
                            setRepoMenuOpen(false);
                          }}
                        >
                          <span className="bh-repo-option-name">{r.repoName}</span>
                          {isSel && <Check size={12} className="icon-shrink" aria-hidden="true" />}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </div>
          )}

          <div className="bh-field-group">
            <label htmlFor="bh-objective-field" className="bh-field-label">
              {tx("bounty.modal.objective")}
            </label>
            <textarea
              ref={objectiveRef}
              id="bh-objective-field"
              data-field="objective"
              rows={4}
              disabled={busy}
              value={objective}
              placeholder={tx("bounty.modal.objectivePlaceholder")}
              className="bh-textarea"
              onChange={(e) => setObjective(e.target.value)}
            />
          </div>

          <div className="bh-field-group">
            <label htmlFor="bh-invariants-field" className="bh-field-label">
              {tx("bounty.modal.invariants")}
            </label>
            <textarea
              id="bh-invariants-field"
              data-field="invariants"
              rows={2}
              disabled={busy}
              value={invariantsText}
              placeholder={tx("bounty.modal.invariantsPlaceholder")}
              className="bh-textarea"
              onChange={(e) => setInvariantsText(e.target.value)}
            />
          </div>

          <div className="bh-field-group">
            <label htmlFor="bh-max-strikes" className="bh-field-label">
              {tx("bounty.modal.maxStrikes")}
            </label>
            <input
              id="bh-max-strikes"
              data-field="max-strikes"
              type="number"
              min={1}
              max={5}
              disabled={busy}
              value={maxStrikes}
              className="bh-input"
              onChange={(e) => setMaxStrikes(e.target.value)}
            />
          </div>

          <button
            type="button"
            data-action="toggle-advanced"
            aria-expanded={advancedOpen}
            disabled={busy}
            className="bh-advanced-toggle"
            onClick={() => setAdvancedOpen((v) => !v)}
          >
            {tx("bounty.modal.advanced")}
          </button>

          {advancedOpen && (
            <div className="bh-advanced-panel">
              <div className="bh-advanced-row">
                <div className="bh-field-group">
                  <label htmlFor="bh-custom-id" className="bh-field-label">
                    {tx("bounty.modal.customId")}
                  </label>
                  <input
                    id="bh-custom-id"
                    data-field="bounty-id"
                    type="text"
                    disabled={busy}
                    value={bountyId}
                    placeholder="dlv-custom-001"
                    className="bh-input"
                    onChange={(e) => setBountyId(e.target.value)}
                  />
                </div>
                {launchMode === "background" && (
                  <div className="bh-field-group">
                    <span className="bh-field-label">{tx("bounty.modal.engine")}</span>
                    <div className="bh-card-actions">
                      {(["auto", "headless_cli", "desktop_native"] as const).map((eng) => (
                        <button
                          key={eng}
                          type="button"
                          disabled={busy}
                          className={executionBackend === eng ? "bh-keycap-primary" : "bh-keycap-quiet"}
                          onClick={() => setExecutionBackend(eng)}
                        >
                          {eng === "auto" ? "Auto" : eng === "headless_cli" ? "CLI" : "Native"}
                        </button>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}

          {errorMsg && (
            <div role="alert" className="bh-form-error">
              {errorMsg}
            </div>
          )}

          <footer className="bh-modal-foot">
            <button
              type="button"
              disabled={busy}
              className="bh-keycap-quiet"
              onClick={onClose}
            >
              {tx("common.action.cancel")}
            </button>
            <button
              type="submit"
              data-action="submit-bounty"
              disabled={busy}
              className="bh-keycap-primary"
            >
              {busy
                ? tx("bounty.modal.starting")
                : launchMode === "open_app"
                  ? tx("bounty.launch.submitOpenApp")
                  : tx("bounty.launch.submitBg")}
            </button>
          </footer>
        </form>
      </div>
    </div>
  );
}
