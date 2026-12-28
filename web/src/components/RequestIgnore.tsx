import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  AttentionApiError, changeRequestVisibility, changeSelectedVisibility, requestTarget,
  type RequestAction, type RequestTarget,
} from "../api/attentionClient";
import { useLocale } from "../i18n/locale";
import type { ClearedRequest, Intervention } from "../types/attention";
import { names } from "../utils/timeLabels";

type Undo = { targets: RequestTarget[]; batch: boolean; skipped: number; until: number };
type Notice = { kind: "changed"; skipped: number } | { kind: "failed"; batch: boolean }
  | { kind: "restored"; count: number; skipped: number };

function withoutTargets(previous: Undo | null, targets: RequestTarget[]) {
  if (!previous) return null;
  const ids = new Set(targets.map((r) => r.id));
  const remaining = previous.targets.filter((r) => !ids.has(r.id));
  if (remaining.length === previous.targets.length) return previous;
  return remaining.length ? { ...previous, targets: remaining } : null;
}

function skippedCopy(count: number, zh: boolean) {
  if (!count) return "";
  return zh ? `另有 ${count} 条状态已变化，已跳过。` : ` Skipped ${count} that changed.`;
}

function noticeCopy(notice: Notice, zh: boolean) {
  if (notice.kind === "restored") {
    return (zh ? `已恢复 ${notice.count} 条为待核实。` : `Restored ${notice.count} for verification.`)
      + skippedCopy(notice.skipped, zh);
  }
  if (notice.kind === "changed") {
    if (notice.skipped) return zh ? `所选的 ${notice.skipped} 条状态已变化，本次未作更改。`
      : `Skipped ${notice.skipped} because their status changed. No changes made.`;
    return zh ? "请求状态已变化，正在重新核对。" : "The request changed. Checking again.";
  }
  if (notice.batch) return zh ? "未能确认批量操作结果，正在重新核对。" : "Couldn’t confirm the batch update. Checking again.";
  return zh ? "未能更新提醒，请重试。" : "Couldn’t update this reminder. Try again.";
}

export function useRequestIgnore(onChange: (ignored?: boolean) => void) {
  const zh = useLocale() === "zh-CN";
  const saving = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [undo, setUndo] = useState<Undo | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const focusFeedback = useRef(false);
  const message = useRef<HTMLDivElement>(null);
  const undoButton = useRef<HTMLButtonElement>(null);

  useEffect(() => () => saving.current?.abort(), []);
  useEffect(() => {
    if (!undo) return;
    const timer = window.setTimeout(() => setUndo(null), Math.max(0, undo.until - Date.now()));
    return () => window.clearTimeout(timer);
  }, [undo]);
  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), 10000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  // Batch actions may be submitted from the bottom of a long list.
  useLayoutEffect(() => {
    if (!focusFeedback.current || busy) return;
    focusFeedback.current = false;
    const next = message.current ?? undoButton.current;
    next?.focus({ preventScroll: true });
    next?.closest(".br-ignore-feedback")?.scrollIntoView({ block: "nearest" });
  }, [busy, notice, undo]);

  async function change(
    selection: RequestTarget | RequestTarget[], action: RequestAction, fromList = false, clearing?: string,
  ) {
    if (saving.current) return;
    const controller = new AbortController();
    saving.current = controller;
    setBusy(true);
    setNotice(null);
    const batch = Array.isArray(selection);
    const targets = batch ? selection : [requestTarget(selection)];
    const ignored = action === "ignore";
    try {
      let changed = targets;
      if (batch) {
        changed = await changeSelectedVisibility(targets, ignored, controller.signal);
      } else {
        await changeRequestVisibility(targets[0], action, controller.signal, clearing);
      }
      if (controller.signal.aborted) return;
      const skipped = targets.length - changed.length;
      if (ignored) setUndo({ targets: changed, batch, skipped, until: Date.now() + 10000 });
      else setUndo((previous) => withoutTargets(previous, targets));
      if (batch && !ignored) setNotice({ kind: "restored", count: changed.length, skipped });
      onChange(ignored);
      return "applied" as const;
    } catch (err) {
      if (controller.signal.aborted) return;
      const conflict = err instanceof AttentionApiError && err.status === 409;
      if (conflict) setUndo((previous) => withoutTargets(previous, targets));
      if (!fromList) setNotice(conflict ? { kind: "changed", skipped: batch ? targets.length : 0 } : { kind: "failed", batch });
      // On a lost response a write may have succeeded. Never fabricate an undo list.
      if (conflict || batch) onChange();
      return conflict ? "changed" as const : "failed" as const;
    } finally {
      saving.current = null;
      if (!controller.signal.aborted) {
        focusFeedback.current = batch;
        setBusy(false);
      }
    }
  }

  const first = undo?.targets[0];
  const undoAgent = first && names[first.sessionId.split(":", 1)[0]];
  const count = undo?.targets.length ?? 0;
  const feedback = (undo || notice) && (
    <>
      {notice && (
        <div className="br-ignore-feedback" role={notice.kind === "restored" ? "status" : "alert"}
          tabIndex={-1} ref={message}>
          {noticeCopy(notice, zh)}
        </div>
      )}
      {undo && first && (
        <div className="br-ignore-feedback" role="status">
          <span>
            {undo.batch
              ? (zh ? `已忽略 ${count} 条提醒。后续请求仍会提醒。`
                : `Ignored ${count} ${count === 1 ? "reminder" : "reminders"}. Future requests will still appear.`) + skippedCopy(undo.skipped, zh)
              : zh ? `已忽略 ${undoAgent || "Agent"} 第 ${first.turn} 轮的这条提醒。后续请求仍会提醒。`
                : `Ignored this reminder for ${undoAgent || "agent"} turn ${first.turn}. Future requests will still appear.`}
          </span>
          <button className="mt-btn" type="button" ref={undoButton} disabled={busy}
            onClick={() => void change(undo.batch ? undo.targets : first, "restore")}>
            {zh ? "撤销" : "Undo"}
          </button>
        </div>
      )}
    </>
  );

  function ignoreButton(request: Intervention) {
    const action = zh ? "忽略本次" : "Ignore once";
    return (
      <button
        type="button"
        className="mt-btn br-ignore-once"
        data-action="ignore-once"
        aria-label={action + " · " + request.agent + (zh ? " 第 " + request.turn + " 轮 " : " turn " + request.turn + " ") + request.tool}
        title={zh ? "仅隐藏这条提醒，不影响后续请求。" : "Hide this reminder. Future requests will still appear."}
        disabled={busy}
        onClick={() => void change(request, "ignore")}
      >
        {action}
      </button>
    );
  }

  return {
    ignoreButton, feedback, busy,
    ignoreSelected: (targets: RequestTarget[]) => change(targets, "ignore"),
    recover: (row: ClearedRequest) => change(row, "recover", true, row.clearing.id),
    changeIgnored: (request: RequestTarget, action: "restore" | "remove") => change(request, action, true),
  };
}
