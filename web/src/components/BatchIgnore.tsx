import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { ListChecks } from "lucide-react";
import { requestTarget, type RequestTarget } from "../api/attentionClient";
import { useLocale } from "../i18n/locale";
import type { Intervention } from "../types/attention";
import { describe } from "./RequestSummary";
import type { useRequestIgnore } from "./RequestIgnore";

type Actions = Pick<ReturnType<typeof useRequestIgnore>, "ignoreSelected" | "busy" | "ignoreButton">;

export function useBatchIgnore(eligible: Map<string, Intervention>, actions: Actions, unavailable: boolean) {
  const zh = useLocale() === "zh-CN";
  // null is normal reading mode. No wildcard or "all future rows" selection exists.
  const [picks, setPicks] = useState<RequestTarget[] | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const cancelButton = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef(false);
  const active = picks !== null;
  const disabled = unavailable || actions.busy;
  const selected = useMemo(() => (picks ?? []).filter(({ id, sessionId, turn }) => {
    const row = eligible.get(id);
    return row?.sessionId === sessionId && row.turn === turn;
  }), [picks, eligible]);
  const ids = new Set(selected.map((row) => row.id));

  // Cancel hidden picks immediately, including when a filter is later removed.
  useLayoutEffect(() => {
    if (!picks || actions.busy) return;
    if (!eligible.size && !unavailable) setPicks(null);
    else if (selected.length !== picks.length) setPicks(selected);
  }, [picks, eligible, selected, actions.busy, unavailable]);

  useLayoutEffect(() => {
    // A filter or refresh can leave too few rows for the original trigger.
    const next = active ? cancelButton.current : returnFocus.current ? trigger.current ?? heading.current : null;
    returnFocus.current = false;
    next?.focus({ preventScroll: true });
    next?.scrollIntoView({ block: "nearest" });
  }, [active]);

  function cancel() {
    if (actions.busy) return;
    returnFocus.current = true;
    setPicks(null);
  }

  async function submit() {
    if (disabled || !selected.length) return;
    setSubmitting(true);
    try {
      const result = await actions.ignoreSelected(selected);
      if (result === "applied" || result === "changed") setPicks(null);
    } finally {
      setSubmitting(false);
    }
  }

  const start = !active && !unavailable && eligible.size >= 2 && (
    <button type="button" ref={trigger} data-action="select-requests" disabled={actions.busy}
      title={zh ? "选择待核实的权限或输入请求" : "Select unverified permission or input requests"}
      onClick={() => setPicks([])}>
      <ListChecks size={15} aria-hidden="true" />
      {zh ? "批量忽略" : "Bulk ignore"}
    </button>
  );

  function checkbox(request: Intervention) {
    if (!eligible.has(request.id)) return null;
    const checked = ids.has(request.id);
    const { title, meta, stamp } = describe(request, zh);
    return (
      <label className="br-batch-pick">
        <input type="checkbox" checked={checked} disabled={disabled}
          aria-label={[zh ? "选择" : "Select", title, ...meta, stamp].join(" · ")}
          onChange={() => setPicks(checked ? selected.filter((r) => r.id !== request.id)
            : [...selected, requestTarget(request)])} />
        {checked ? (zh ? "已选" : "Selected") : zh ? "选择" : "Select"}
      </label>
    );
  }

  function toolbar(shown: Intervention[]) {
    const count = selected.length;
    const all = shown.length > 0 && count === shown.length;
    return (
      <div className="br-batch-tools" role="group" aria-busy={submitting}
        aria-label={zh ? "批量忽略待核实请求" : "Ignore selected unverified requests"}>
        <label className="br-batch-pick">
          <input type="checkbox" checked={all} disabled={disabled || !shown.length}
            ref={(node) => { if (node) node.indeterminate = count > 0 && !all; }}
            onChange={() => setPicks(all ? [] : shown.map(requestTarget))} />
          {zh ? `选择已显示的 ${shown.length} 条` : `Select ${shown.length} shown`}
        </label>
        <button type="button" ref={cancelButton} disabled={actions.busy} onClick={cancel}>
          {zh ? "取消" : "Cancel"}
        </button>
        <button type="button" className="br-primary" data-action="ignore-selected" disabled={disabled || !count}
          title={zh ? "仅忽略勾选的这几次请求，后续仍会提醒。" : "Hide only these reminders. Future requests will still appear."}
          onClick={() => void submit()}>
          <span aria-live="polite" aria-atomic="true">
            {submitting ? (zh ? "正在忽略…" : "Ignoring…")
              : zh ? `忽略所选（${count}）` : `Ignore selected (${count})`}
          </span>
        </button>
      </div>
    );
  }

  return { active, start, cancel, heading, ids, toolbar, ignoreButton: active ? checkbox : actions.ignoreButton };
}
