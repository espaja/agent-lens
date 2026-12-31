import { Bot, CalendarDays, FoldVertical, Info, X } from "lucide-react";
import { useState } from "react";
import { useLocale } from "../i18n/locale";
import { formatClock23, formatMonthDay } from "../utils/timeLabels";
import { formatCount, formatCurrency, formatTokens } from "./usage/format";
import { readUsagePreferences } from "./usage/preferences";
import { clockRange, compactionCount, elapsed, periodLabel, type overview, type ReviewUsage } from "./sessionReviewData";
import { runTotals } from "./RunEvidence";
import type { SessionData } from "./ask/data";

type Summary = ReturnType<typeof overview>;
type Props = {
  app: string;
  stats: Summary;
  turns: number;
  usage?: ReviewUsage | null;
  run?: SessionData;
  period: number | null;
  choose: (index: number | null) => void;
  limited: boolean;
  pending: boolean;
  inspecting: boolean;
  compactedOnly: boolean;
  onCompactions: () => void;
};

function ActivityPlot({
  stats,
  period,
  choose,
  usage,
}: Pick<Props, "stats" | "period" | "choose" | "usage">) {
  const zh = useLocale() === "zh-CN";
  const { periods, peak } = stats;
  const currency = readUsagePreferences().currency ?? usage?.currency ?? "USD";
  const selected = period != null ? periods[period] : undefined;
  const price = (row: Summary["periods"][number]) => {
    const value = row.usage;
    if (!usage || !value || value.unpriced === value.tokens) return "";
    return (value.unpriced ? "≥ " : "") + formatCurrency(value.costUsd, currency, usage.exchangeRates);
  };
  const [pointer, point] = useState<{ column: number; bin: number }>();
  if (periods.length < 2 || !peak) return null;
  const oneDay = periods[0].singleDay;
  if (oneDay && periods.reduce((n, p) => n + p.messages + p.compactions.length, 0) < 3) return null;
  const hourly = !oneDay && periods.every((p) => p.until - p.from <= 25 * 3600000);
  const binMinutes = (periods[0].until - periods[0].from) / periods[0].bins.length / 60000;
  const legend = hourly ? (zh ? "每小时消息数" : "Messages per hour") : zh ? "消息数" : "Messages";
  const ticks = (d: Date) =>
    formatClock23(d) + (binMinutes < 1 ? ":" + String(d.getSeconds()).padStart(2, "0") : "");
  const hover = pointer && periods[pointer.column];
  const bin = hover && hover.bins[pointer.bin];
  const from = hover && hover.from + ((hover.until - hover.from) * pointer.bin) / hover.bins.length;
  const until = hover && from && from + (hover.until - hover.from) / hover.bins.length;
  const readout = bin && from && hover && until && (
    <span className="review-hover">
      {formatMonthDay(new Date(from), zh)} {ticks(new Date(from))} – {ticks(new Date(until))} ·{" "}
      {zh
        ? bin.messages + " 条消息，含 " + bin.requests + " 次提问"
        : bin.messages +
          (bin.messages === 1 ? " message" : " messages") +
          " · " +
          bin.requests +
          (bin.requests === 1 ? " request" : " requests")}
      {!!bin.compactions && " · " + compactionCount(bin.compactions, zh)}
    </span>
  );
  return (
    <section className="review-plot" aria-label={zh ? "会话时间线" : "Session timeline"}>
      <div className="review-line">
        <h2>{zh ? "会话时间线" : "Session timeline"}</h2>
        <span className="review-legend">{legend}</span>
        {stats.requests > 0 && (
          <span className="review-legend review-request-key">{zh ? "有提问" : "Request"}</span>
        )}
        {readout ||
          (period === null && (
            <span className="review-plot-hint">
              {zh ? "点选时段筛选对话" : "Select a period to filter turns"}
            </span>
          ))}
        {period !== null && (
          <button type="button" className="review-reset" onClick={() => choose(null)}>
            {zh ? "查看全部" : "Show all"}
            <X size={13} />
          </button>
        )}
      </div>
      <div
        className="review-periods"
        data-dense={periods.length > 4 || undefined}
        data-count={periods.length}
        onPointerLeave={() => point(undefined)}
      >
        {periods.map((p, i) => {
          const label = periodLabel(p, zh);
          const count = p.requests
            ? zh
              ? p.requests + " 次提问"
              : p.requests + (p.requests === 1 ? " request" : " requests")
            : !p.messages
              ? zh
                ? "无消息"
                : "No messages"
              : p.replies === p.messages
                ? zh
                  ? p.replies + " 条回复"
                  : p.replies + (p.replies === 1 ? " reply" : " replies")
                : zh
                  ? p.messages + " 条消息"
                  : p.messages + (p.messages === 1 ? " message" : " messages");
          const description = [
            label,
            count,
            p.usage && formatCount(p.usage.samples) + (zh ? " 次模型请求" : " model requests"),
            p.compactions.length && compactionCount(p.compactions.length, zh),
            price(p),
          ]
            .filter(Boolean)
            .join(" · ");
          return (
            <button
              type="button"
              key={p.from}
              disabled={!p.messages && !p.usage && !p.compactions.length}
              aria-label={description}
              aria-pressed={period === i}
              onClick={(event) => {
                const next = period === i ? null : i;
                choose(next);
                if (next != null && window.matchMedia("(max-width: 740px)").matches)
                  event.currentTarget.closest(".review-plot")?.scrollIntoView({ block: "start" });
              }}
            >
              <span
                className="review-bars"
                aria-hidden="true"
                onPointerMove={(event) => {
                  if (event.pointerType === "touch") return;
                  const rect = event.currentTarget.getBoundingClientRect();
                  const bin = Math.min(
                    p.bins.length - 1,
                    Math.max(0, Math.floor(((event.clientX - rect.left) / rect.width) * p.bins.length)),
                  );
                  if (pointer?.column !== i || pointer.bin !== bin) point({ column: i, bin });
                }}
                onPointerLeave={() => point(undefined)}
              >
                {p.bins.map(({ messages, requests }, j) => (
                  <span
                    key={j}
                    data-request={!!requests || undefined}
                    data-point={(pointer?.column === i && pointer.bin === j) || undefined}
                  >
                    <i
                      data-active={!!messages || undefined}
                      style={{ height: messages ? Math.max(6, (messages / peak) * 100) + "%" : "2px" }}
                    />
                  </span>
                ))}
              </span>
              <span className="review-period-label">
                <strong>{label}</strong>
                <span>{count}</span>
              </span>
              <span className="review-period-details">
                {price(p) && <span className="review-period-cost">{price(p)}</span>}
                {!!p.compactions.length &&
                  <span className="review-period-compactions" title={compactionCount(p.compactions.length, zh)}>
                    <FoldVertical size={12} aria-hidden="true" />
                    <span>{compactionCount(p.compactions.length, zh)}</span>
                    <span aria-hidden="true">{p.compactions.length}</span>
                  </span>}
              </span>
            </button>
          );
        })}
      </div>
      {selected?.usage && (
        <p className="review-period-usage" role="status">
          <span>
            {formatCount(selected.usage.samples)} {zh ? "次模型请求" : "model requests"}
          </span>
          <span>{formatTokens(selected.usage.tokens)} tokens</span>
          {price(selected) && (
            <span>
              {usage?.estimated ? (zh ? "估算 " : "Est. ") : ""}
              {price(selected)}
            </span>
          )}
        </p>
      )}
    </section>
  );
}

export function SessionOverview({
  app,
  stats,
  turns,
  usage,
  run,
  period,
  choose,
  limited,
  pending,
  inspecting,
  compactedOnly,
  onCompactions,
}: Props) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [expanded, setExpanded] = useState(false);
  const currency = readUsagePreferences().currency ?? usage?.currency ?? "USD";
  const fmt = (n: number) => n.toLocaleString(locale);
  const compactions = run?.compactions;
  const compactLabel = compactions && (zh ? "上下文" + compactionCount(compactions.count, true, compactions.partial)
    : (compactions.partial ? "≥ " : "") + fmt(compactions.count) +
      (compactions.count === 1 ? " context compaction" : " context compactions"));
  const index = usage?.lastMs;
  const fallback = run?.measuredTokens;
  const tokens = usage?.tokens ?? fallback?.total_tokens;
  const cost = usage?.costUsd;
  const usingIndex = !!usage;
  const models = usage?.models ?? [];
  const first = Math.min(stats.first || Infinity, run?.runWindow?.startMs || Infinity);
  const last = Math.max(stats.last, run?.runWindow?.endMs ?? 0);
  const stale = !!index && last > index + 60000;
  const sameDay = stale && new Date(index).toDateString() === new Date(last).toDateString();
  const span = last - first;
  const incomplete = limited && !stats.requests && !stats.replies;
  const logged =
    run?.durationSec && run.durationSec > 0 && (run.turns?.length === turns || !stats.duration)
      ? runTotals(run, zh)
      : null;
  const timeLimited = !!logged && (logged.partial || run?.turns?.length !== turns);
  const timed = logged ? (run?.turns ?? []).filter((t) => (t.durationSec ?? 0) > 0).length : stats.timed;
  const duration =
    logged && run?.durationSec
      ? (timeLimited ? "≥ " : "") +
        elapsed(span > 0 && Math.abs(run.durationSec * 1000 - span) < 100 ? span : run.durationSec * 1000, zh)
      : elapsed(stats.duration, zh);
  const priceLabel =
    usage && !usage.estimated && cost != null
      ? zh
        ? "记录费用"
        : "Reported cost"
      : zh
        ? "估算费用"
        : "Est. cost";
  return (
    <>
      <div className="review-byline">
        <span>
          <Bot size={16} aria-hidden="true" />
          <strong>{app}</strong>
          {models.length > 0 && (
            <span title={(zh ? "用量索引中的模型 · " : "Usage index models · ") + models.join(" · ")}>
              {models[0]}
              {models.length > 1 && " +" + (models.length - 1)}
            </span>
          )}
        </span>
        {Number.isFinite(first) && (
          <span>
            <CalendarDays size={14} aria-hidden="true" />
            {clockRange(first, last, zh)}
          </span>
        )}
        {!!compactions?.count && !inspecting && (stats.byTurn.size ? (
          <button type="button" className="review-compaction-filter" aria-pressed={compactedOnly}
            title={compactedOnly ? zh ? "显示全部轮次" : "Show all turns"
              : zh ? "仅看发生上下文压缩的轮次和时间" : "Show turns and times with context compactions"}
            onClick={onCompactions}>
            <FoldVertical size={15} aria-hidden="true" />{compactLabel}
            {compactedOnly && <X size={13} aria-hidden="true" />}
          </button>
        ) : <span><FoldVertical size={15} aria-hidden="true" />{compactLabel}</span>)}
      </div>
      {!inspecting && (
        <section className="review-overview" aria-label={zh ? "会话概况" : "Session overview"}>
          <div className="review-metrics">
            <dl className="review-stats">
              <div>
                <dt>{zh ? "会话跨度" : "Session span"}</dt>
                <dd>{span > 0 ? elapsed(span, zh, true) : "—"}</dd>
                <dd>{zh ? "含轮次间的等待" : "Includes gaps"}</dd>
              </div>
              <div>
                <dt>
                  {logged?.label ??
                    (pending ? (zh ? "累计用时" : "Time in turns") : zh ? "消息用时" : "Message time")}
                </dt>
                <dd aria-busy={pending}>{pending ? "…" : duration}</dd>
                <dd>
                  {pending
                    ? zh
                      ? "正在核对日志"
                      : "Reading log"
                    : zh
                      ? timed + " 轮可计时"
                      : timed + (timed === 1 ? " timed turn" : " timed turns")}
                </dd>
              </div>
              <div>
                <dt>{zh ? "我的提问" : "My requests"}</dt>
                <dd>
                  {incomplete ? "—" : fmt(stats.requests)}
                  {zh && stats.requests > 0 && " 次"}
                </dd>
                <dd>
                  {zh
                    ? fmt(stats.replies) + " 条回复"
                    : fmt(stats.replies) + (stats.replies === 1 ? " reply" : " replies")}
                </dd>
              </div>
              <div>
                <dt>{zh ? "模型请求" : "Model requests"}</dt>
                <dd>{usage ? fmt(usage.samples) : "—"}</dd>
                <dd>
                  {sameDay
                    ? (zh ? "用量截至 " : "Usage through ") + formatClock23(new Date(index))
                    : usage
                      ? zh
                        ? "按用量记录统计"
                        : "From usage records"
                      : zh
                        ? "记录不可用"
                        : "No usage records"}
                </dd>
              </div>
              <div>
                <dt>{usingIndex ? (zh ? "Token 用量" : "Tokens") : zh ? "日志 Token" : "Log tokens"}</dt>
                <dd title={tokens == null ? undefined : fmt(tokens)}>
                  {tokens != null ? formatTokens(tokens) : "—"}
                </dd>
                <dd>
                  {usage
                    ? (zh ? "其中缓存读取 " : "Cache reads ") + formatTokens(usage.cacheRead)
                    : tokens != null
                      ? zh
                        ? "最近一次累计读数"
                        : "Last log reading"
                      : zh
                        ? "暂无记录"
                        : "No record"}
                </dd>
              </div>
              <div>
                <dt>
                  {priceLabel}
                  {!!usage?.unpriced && (zh ? " · 部分" : " · partial")}
                </dt>
                <dd>{cost != null && usage ? formatCurrency(cost, currency, usage.exchangeRates) : "—"}</dd>
                <dd>
                  {cost == null
                    ? zh
                      ? "缺少计价依据"
                      : "Pricing unavailable"
                    : (usage?.estimated
                        ? zh
                          ? "按本地单价"
                          : "Local rates"
                        : zh
                          ? "来自提供方"
                          : "Provider") +
                      " · " +
                      currency}
                </dd>
              </div>
            </dl>
            <div className="review-notes-button">
              <button
                type="button"
                aria-label={zh ? "统计说明" : "How metrics are calculated"}
                title={zh ? "统计说明" : "How metrics are calculated"}
                aria-expanded={expanded}
                onClick={() => setExpanded((v) => !v)}
              >
                <Info size={15} />
              </button>
            </div>
          </div>
          {(limited ||
            stats.untimed > 0 ||
            stale ||
            (!usingIndex && run?.evidencePartial && tokens != null)) && (
            <div className="review-limits" role="status">
              {limited && (
                <span>{zh ? "原文不完整，仅统计可见消息。" : "Only available messages are counted."}</span>
              )}
              {!!stats.untimed && (
                <span>{zh ? stats.untimed + " 条消息缺少时间。" : "Some messages lack timestamps."}</span>
              )}
              {stale && (
                <span className={sameDay ? "review-mobile-cutoff" : undefined}>
                  {zh ? "用量记录截至 " : "Usage recorded through "}
                  {clockRange(index, index, zh)}
                </span>
              )}
              {!usingIndex && run?.evidencePartial && tokens != null && (
                <span>{zh ? "Token 仅覆盖部分运行日志。" : "Token usage covers part of the log."}</span>
              )}
            </div>
          )}
          {expanded && (
            <div className="review-method">
              <div>
                <strong>{zh ? "时间与提问" : "Timing and requests"}</strong>
                <p>
                  {zh
                    ? "跨度按最早与最晚的会话记录计算，包含轮次间的等待。提问只计用户消息。"
                    : "Span covers the first to last recorded event, including gaps. Only user messages count as prompts."}
                </p>
                <p>
                  {logged
                    ? zh
                      ? "累计用时取自运行日志，轮内可能包含等待。≥ 表示可计时记录的下限。"
                      : "Logged duration can include pauses within a turn. ≥ marks a lower bound on recorded time."
                    : zh
                      ? "消息用时从输入算到该轮最后一条可见回复，期间可能包含停顿。"
                      : "Message time runs from each input to its last visible reply and can include pauses."}
                </p>
                <p>
                  {zh
                    ? "共 " + turns + " 轮，" + timed + " 轮可计时。"
                    : timed + " of " + turns + " turns could be timed."}
                </p>
                {compactions && <p>
                  {zh
                    ? "上下文压缩只计日志中明确记录的压缩事件，同一次的完成通知不重复计数。"
                    : "Only logged context compactions count. A checkpoint and its completion notice count once."}
                  {compactions.count === 0 && (zh ? " 未发现压缩记录。" : " No compactions were recorded.")}
                  {compactions.partial && (zh ? " 日志不完整，次数为下限。" : " The partial log gives a lower bound.")}
                  {compactions.times.length < compactions.count && (zh
                    ? " 缺少时间的压缩只计入总数。" : " Untimed compactions appear only in the total.")}
                </p>}
              </div>
              <div>
                <strong>{zh ? "用量与计价" : "Usage and pricing"}</strong>
                {usage ? (
                  <>
                    <p>
                      {zh
                        ? "模型请求按本会话中去重的用量记录计数，一次提问可能触发多次请求。"
                        : "Model requests count deduplicated usage records. One prompt can generate many requests."}
                      {index && (zh ? " 最近记录于 " : " Last recorded ") + clockRange(index, index, zh)}
                    </p>
                    <p>
                      {zh ? "输入 " : "Input "}
                      {fmt(usage.input)} · {zh ? "输出 " : "Output "}
                      {fmt(usage.output)}
                      {" · "}
                      {zh ? "缓存读取 " : "Cache read "}
                      {fmt(usage.cacheRead)}
                      {!!usage.cacheWrite &&
                        (zh ? " · 缓存写入 " : " · Cache write ") + fmt(usage.cacheWrite)}
                    </p>
                    <p>
                      {models.length > 0 && (zh ? "计价模型 " : "Pricing models ") + models.join(", ") + " "}
                      {usage.estimated &&
                        (zh
                          ? "按本机单价估算，实际费用以账单为准。"
                          : "Estimated using local rates. Actual charges may differ.")}
                      {!!usage.unpriced &&
                        (zh
                          ? fmt(usage.unpriced) + " 个 Token 缺少定价。"
                          : fmt(usage.unpriced) + " unpriced tokens.")}
                    </p>
                  </>
                ) : (
                  <p>
                    {zh
                      ? "没有可核对的会话用量索引。若有日志读数，仅显示最近一次累计值。"
                      : "No indexed usage is available. The latest cumulative log reading is shown when present."}
                  </p>
                )}
              </div>
            </div>
          )}
          <ActivityPlot stats={stats} period={period} choose={choose} usage={usage} />
        </section>
      )}
    </>
  );
}
