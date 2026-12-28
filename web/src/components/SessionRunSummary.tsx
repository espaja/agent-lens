import { useEffect, useRef, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { fetchSessionDetail } from "../api/client";
import { useLocale } from "../i18n/locale";
import { RunOverview } from "./RunOverview";
import { hasGaps, formatElapsed } from "./RunEvidence";
import { TurnEvidence } from "./TurnEvidence";
import type { RunUsageRow, SessionDetailResponse, SessionTurn } from "../types/lens";

type Filter =
  "all" | "error" | "exit" | "missing" | { tool: string; inner: boolean } | { resource: RunUsageRow };

function nonzero(t: SessionTurn) {
  return t.commandExits?.some((exit) => exit.code !== 0 && exit.count > 0);
}

function matches(t: SessionTurn, filter: Filter) {
  if (filter === "all") return true;
  if (filter === "error") return !!t.errorCount;
  if (filter === "exit") return nonzero(t);
  if (filter === "missing") return hasGaps(t);
  if ("resource" in filter) return filter.resource.byTurn?.some((row) => row.turn === t.turnIndex);
  const counts = filter.inner ? t.nestedToolUsage : t.toolUsage;
  return counts?.some((item) => item.name === filter.tool);
}

export function SessionRunSummary({
  id,
  updated,
  onLocate,
  onTextOnly,
}: {
  id: string;
  updated: number;
  onTextOnly: (id: string) => void;
  onLocate: (turn: SessionTurn, signal: AbortSignal) => Promise<boolean>;
}) {
  const zh = useLocale() === "zh-CN";
  const [detail, setDetail] = useState<SessionDetailResponse | null>(null);
  const [turnId, setTurnId] = useState("");
  const [locating, setLocating] = useState<"loading" | "missing" | "failed" | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const locator = useRef<AbortController | null>(null);
  const track = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const controller = new AbortController();
    setFailed(false);
    setDetail(null);
    setFilter("all");
    setTurnId("");
    setLocating(null);
    const timer = window.setTimeout(() => {
      fetchSessionDetail(id, controller.signal)
        .then((result) => {
          if (controller.signal.aborted) return;
          if (result.id === id) {
            setDetail(result);
            // A catalog link (e.g. global rules) says nothing about a run.
            const textOnly =
              result.turns?.length === 1 &&
              !result.durationSec &&
              !result.runUsage?.some((row) => row.evidence !== "linked") &&
              !result.toolUsage?.length &&
              !result.nestedToolUsage?.length &&
              !result.turns[0].toolCallCount &&
              !result.turns[0].durationSec &&
              !result.turns[0].errorCount &&
              !result.turns[0].triggeredSkills?.length;
            onTextOnly(textOnly ? id : "");
          } else setFailed(true);
        })
        .catch(() => {
          if (!controller.signal.aborted) setFailed(true);
        });
    }, 0);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
      locator.current?.abort();
    };
  }, [id, updated, retry, onTextOnly]);

  useEffect(() => {
    const box = track.current;
    const button = box?.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (!box || !button) return;
    const rect = button.getBoundingClientRect();
    const view = box.getBoundingClientRect();
    if (typeof filter !== "string") {
      button.focus({ preventScroll: true });
      box.scrollIntoView({ block: "start" });
    }
    if (rect.left < view.left || rect.right > view.right)
      box.scrollLeft += rect.left - view.left - (view.width - rect.width) / 2;
  }, [turnId, filter]);

  if (!detail || detail.id !== id)
    return (
      <div className="chat-run-line" role="status">
        {failed ? (
          <>
            {zh ? "此会话的运行记录不可用" : "Run data unavailable for this session"}
            <button className="mt-btn" onClick={() => setRetry((n) => n + 1)}>
              {zh ? "重试" : "Retry"}
            </button>
          </>
        ) : zh ? (
          "读取运行记录…"
        ) : (
          "Loading run data…"
        )}
      </div>
    );
  const timeline = detail.turns ?? [];
  const rows = timeline.filter((turn) => matches(turn, filter));
  const index = rows.findIndex((t) => t.id === turnId);
  const selected = rows[index];
  const scoped = typeof filter !== "string";
  const occurrences = new Map<number, number>();
  if (typeof filter !== "string" && "resource" in filter)
    for (const r of filter.resource.byTurn ?? []) occurrences.set(r.turn, r.count);
  function amount(t: SessionTurn) {
    if (typeof filter === "string") return t.toolCallCount;
    if ("resource" in filter) return occurrences.get(t.turnIndex) ?? 0;
    return (
      (filter.inner ? t.nestedToolUsage : t.toolUsage)?.find((item) => item.name === filter.tool)?.count ?? 0
    );
  }
  const peak = rows.reduce((n, t) => Math.max(n, amount(t)), 1);
  const pick = (id: string) => {
    locator.current?.abort();
    setLocating(null);
    setTurnId(id);
  };
  function show(next: Filter) {
    setFilter(next);
    pick(next === "all" ? "" : timeline.find((turn) => matches(turn, next))?.id || "");
    if (track.current) {
      track.current.scrollLeft = 0;
    }
  }
  async function locate(turn: SessionTurn) {
    locator.current?.abort();
    const request = new AbortController();
    locator.current = request;
    setLocating("loading");
    try {
      const found = await onLocate(turn, request.signal);
      if (!request.signal.aborted) setLocating(found ? null : "missing");
    } catch {
      if (!request.signal.aborted) setLocating("failed");
    }
  }
  const filters = zh
    ? { all: "全部", error: "报错", exit: "非零退出", missing: "待核实" }
    : { all: "All", error: "Errors", exit: "Nonzero exit", missing: "Needs verification" };
  const tool = (name: string, inner: boolean) => show({ tool: name, inner });
  return (
    <section className="chat-run" aria-label={zh ? "运行时间轴" : "Run timeline"}>
      <RunOverview
        data={detail}
        onTool={tool}
        onResource={(resource) => show({ resource })}
        onTurn={(n, resource) => {
          const target = timeline.find((t) => t.turnIndex === n);
          if (!target) return;
          setFilter({ resource });
          pick(target.id);
        }}
      />
      {timeline.length > 0 && (
        <>
          <div className="run-filter" role="group" aria-label={zh ? "筛选轮次" : "Filter turns"}>
            <strong>{zh ? "运行时间轴" : "Run timeline"}</strong>
            {(["all", "error", "exit", "missing"] as const).map((key) => {
              const count = timeline.filter((t) => matches(t, key)).length;
              return count ? (
                <button key={key} type="button" aria-pressed={key === filter} onClick={() => show(key)}>
                  {filters[key]} {count}
                </button>
              ) : null;
            })}
            {typeof filter !== "string" && (
              <button type="button" aria-pressed="true" onClick={() => show("all")}>
                {"resource" in filter
                  ? filter.resource.name
                  : (filter.inner ? (zh ? "封装内 · " : "Inner · ") : "") + filter.tool}{" "}
                · {zh ? rows.length + " 轮" : rows.length + (rows.length === 1 ? " turn" : " turns")} ×
              </button>
            )}
          </div>
          {rows.length > 0 ? (
            <>
              <div className="run-pager">
                <small>
                  {scoped
                    ? zh
                      ? "每轮匹配次数"
                      : "Matches per turn"
                    : zh
                      ? "每轮外层调用次数"
                      : "Outer calls per turn"}
                </small>
                <div>
                  <button
                    type="button"
                    disabled={index <= 0}
                    aria-label={zh ? "上一轮" : "Previous turn"}
                    onClick={() => pick(rows[index - 1].id)}
                  >
                    <ChevronLeft size={15} />
                  </button>
                  <select
                    aria-label={zh ? "选择轮次" : "Choose a turn"}
                    value={selected?.id ?? ""}
                    onChange={(event) => pick(event.target.value)}
                  >
                    <option value="">{zh ? "选择轮次" : "Choose turn"}</option>
                    {rows.map((row) => (
                      <option key={row.id} value={row.id}>
                        #{row.turnIndex} · {row.timestamp}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    disabled={index >= rows.length - 1}
                    aria-label={zh ? "下一轮" : "Next turn"}
                    onClick={() => pick(rows[index + 1].id)}
                  >
                    <ChevronRight size={15} />
                  </button>
                </div>
              </div>
              <div className="chat-run-track" ref={track}>
                {rows.map((turn) => (
                  <button
                    key={turn.id}
                    data-turn-number={turn.turnIndex}
                    type="button"
                    aria-pressed={turnId === turn.id}
                    title={turn.timestamp}
                    aria-label={
                      scoped
                        ? zh
                          ? `第 ${turn.turnIndex} 轮，匹配 ${amount(turn)} 次`
                          : `Turn ${turn.turnIndex}, ${amount(turn)} matches`
                        : (zh
                            ? "第 " + turn.turnIndex + " 轮，调用 " + turn.toolCallCount + " 次"
                            : "Turn " + turn.turnIndex + ", " + turn.toolCallCount + " calls") +
                          (turn.errorCount
                            ? zh
                              ? "，报错"
                              : ", error"
                            : nonzero(turn)
                              ? zh
                                ? "，非零退出"
                                : ", nonzero exit"
                              : "")
                    }
                    onClick={() => pick(turnId === turn.id ? "" : turn.id)}
                  >
                    <span className="run-bar-count">{amount(turn)}</span>
                    <span
                      className="chat-run-bar"
                      data-error={!scoped && Boolean(turn.errorCount)}
                      data-exit={!scoped && !!nonzero(turn)}
                      style={{ height: amount(turn) ? Math.max(2, (50 * amount(turn)) / peak) : 0 }}
                    />
                    <span>
                      #{turn.turnIndex}
                      {!scoped && (turn.errorCount || nonzero(turn)) ? " !" : ""}
                    </span>
                  </button>
                ))}
              </div>
            </>
          ) : (
            <p role="status">
              {zh ? "记录没有关联到具体轮次。" : "No turn-level evidence for this selection."}
            </p>
          )}
        </>
      )}
      {selected && (
        <div className="chat-run-turn">
          <strong>
            {zh ? "第 " + selected.turnIndex + " 轮" : "Turn " + selected.turnIndex} · {selected.timestamp} ·{" "}
            {formatElapsed(selected, zh)}
          </strong>
          <TurnEvidence
            key={selected.id + JSON.stringify(filter)}
            data={detail}
            turn={selected}
            selection={typeof filter === "string" ? undefined : filter}
          />
          {!scoped && Boolean(selected.errorCount) && (
            <div>
              {zh ? "错误" : "Errors"} ×{selected.errorCount} · {selected.errorSummaries?.[0]}
            </div>
          )}
          <button
            type="button"
            className="mt-btn"
            disabled={locating === "loading"}
            onClick={() => void locate(selected)}
          >
            {locating === "loading" ? (zh ? "核对中…" : "Checking…") : zh ? "定位原文" : "Find original turn"}
          </button>
          {locating === "missing" && (
            <small role="status">
              {zh ? "找不到一致的原文，请核对归档。" : "No matching original turn. Check archive coverage."}
            </small>
          )}
          {locating === "failed" && (
            <small role="status">{zh ? "读取失败，请重试。" : "Could not read this turn. Retry."}</small>
          )}
        </div>
      )}
    </section>
  );
}
