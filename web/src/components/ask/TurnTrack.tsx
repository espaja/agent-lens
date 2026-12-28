import { useEffect, useRef, useState } from "react";
import { useLocale } from "../../i18n/locale";
import { timeAt, type AnswerTurn } from "./data";
import { formatElapsed } from "../RunEvidence";

interface Props {
  rows: AnswerTurn[];
  active?: AnswerTurn;
  select: (n?: number) => void;
  counts?: Map<number, number>;
}

export function TurnTrack({ rows, active, select, counts }: Props) {
  const zh = useLocale() === "zh-CN";
  const [hover, inspect] = useState<number>();
  const box = useRef<HTMLDivElement>(null);
  const amount = (row: AnswerTurn) => (counts ? (counts.get(row.turnIndex) ?? 0) : row.toolCallCount);
  const peak = rows.reduce((top, row) => Math.max(top, amount(row)), 1);
  const detail = rows.find((r) => r.turnIndex === hover) ?? active;
  const description = (t: AnswerTurn) =>
    `#${t.turnIndex} · ${t.inputStamp ? timeAt(t.inputStamp, true) : t.timestamp} · ${formatElapsed(t, zh)} · ${amount(t)} ${zh ? "次" : "calls"}`;
  useEffect(() => {
    const el = box.current;
    const btn = el?.querySelector<HTMLElement>("[aria-pressed=true]");
    if (!el || !btn) return;
    const rect = btn.getBoundingClientRect(),
      bound = el.getBoundingClientRect();
    if (rect.left < bound.left || rect.right > bound.right)
      el.scrollLeft += rect.left - bound.left - (bound.width - rect.width) / 2;
  }, [active?.id, rows.length]);
  if (rows.length < 2) return null;
  return (
    <section className="ask-track">
      <div className="ask-between">
        <div>
          <h3>{zh ? "时间轴" : "Timeline"}</h3>
          <small>
            {counts
              ? zh
                ? "每轮匹配的记录"
                : "Matches by turn"
              : zh
                ? "每轮的外层调用次数"
                : "Outer calls by turn"}
          </small>
        </div>
        <select
          aria-label={zh ? "选择轮次" : "Choose a turn"}
          value={active?.turnIndex ?? ""}
          onChange={(e) => select(e.target.value ? Number(e.target.value) : undefined)}
        >
          <option value="">{zh ? `全部 ${rows.length} 轮` : `All ${rows.length} turns`}</option>
          {rows.map((t) => (
            <option key={t.id} value={t.turnIndex}>
              #{t.turnIndex} · {t.timestamp}
            </option>
          ))}
        </select>
      </div>
      <div
        className="ask-bars"
        ref={box}
        role="group"
        aria-label={zh ? "按轮次查看" : "Inspect turns"}
        onMouseLeave={() => inspect(undefined)}
      >
        {rows.map((t) => {
          const value = amount(t);
          const h = value ? Math.max(2, Math.round((49 * value) / peak)) : 0;
          return (
            <button
              type="button"
              className="ask-turn"
              key={t.id}
              data-turn={t.turnIndex}
              aria-label={description(t)}
              aria-pressed={active?.turnIndex === t.turnIndex}
              onClick={() => select(active?.turnIndex === t.turnIndex ? undefined : t.turnIndex)}
              onFocus={() => inspect(t.turnIndex)}
              onBlur={() => inspect(undefined)}
              onMouseEnter={() => inspect(t.turnIndex)}
            >
              <span>{value}</span>
              <svg viewBox="0 0 24 50" width="24" height="50" aria-hidden="true">
                <rect y={50 - h} width="24" height={h} rx={Math.min(h / 2, 3)} fill="currentColor" />
              </svg>
              <b>#{t.turnIndex}</b>
            </button>
          );
        })}
      </div>
      <div className="ask-readout">
        {detail ? (
          <>
            <b>{description(detail)}</b>
            {!counts && (
              <span>
                {(detail.nestedToolUsage?.length ? detail.nestedToolUsage : detail.toolUsage)
                  ?.slice(0, 3)
                  .map((r) => r.name + " ×" + r.count)
                  .join(" · ")}
              </span>
            )}
          </>
        ) : (
          <span>
            {zh
              ? "选一轮查看对应调用，按需展开原文。"
              : "Select a turn for its calls and optional transcript."}
          </span>
        )}
      </div>
    </section>
  );
}
