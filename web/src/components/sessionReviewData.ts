import type { UsageCurrency } from "../types/usage";
import { formatClock23, formatMonthDay, formatMonthDayYear } from "../utils/timeLabels";
import { read } from "./ask/data";
import type { Message } from "./ConversationMessages";

export type UsageSlice = { samples: number; tokens: number; costUsd: number; unpriced: number };

export type ReviewUsage = {
  intervals?: (UsageSlice & { at: number })[];
  tokens: number;
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
  samples: number;
  firstMs?: number | null;
  lastMs: number | null;
  models: string[];
  estimated: boolean;
  unpriced: number;
  costUsd: number | null;
  currency: UsageCurrency;
  exchangeRates: Record<UsageCurrency, number>;
};

export type RecapMode = "local" | "partial" | "unavailable";
export type TurnRecap = { ask: string; answer: string };

export type ReviewTurn = {
  turn: number;
  role: Message["role"];
  stamp: string;
  at?: number | null;
  prompt: string;
  replies: (number | null)[];
  revision?: string;
  recapAsk?: string;
  recap?: TurnRecap;
};

export type Period = {
  from: number;
  until: number;
  bins: { messages: number; requests: number; compactions: number }[];
  compactions: number[];
  turns: Set<number>;
  requests: number;
  messages: number;
  replies: number;
  singleDay: boolean;
  usage?: UsageSlice;
};

export function clockRange(start: number, end: number, zh: boolean) {
  const a = new Date(start),
    b = new Date(end);
  const date =
    a.getFullYear() !== b.getFullYear() || a.getFullYear() !== new Date().getFullYear()
      ? formatMonthDayYear
      : formatMonthDay;
  const precise = start !== end && Math.floor(start / 60000) === Math.floor(end / 60000);
  const time = (d: Date) => formatClock23(d) + (precise ? ":" + String(d.getSeconds()).padStart(2, "0") : "");
  const first = date(a, zh) + " " + time(a);
  if (start === end || (precise && a.getSeconds() === b.getSeconds())) return first;
  return first + " – " + (a.toDateString() === b.toDateString() ? "" : date(b, zh) + " ") + time(b);
}

export function elapsed(ms: number, zh: boolean, days = false) {
  if (!(ms > 0)) return "—";
  if (ms < 1000) return zh ? "不足 1 秒" : "<1s";
  const seconds = Math.floor(ms / 1000);
  const d = days ? Math.floor(seconds / 86400) : 0;
  const h = Math.floor(seconds / 3600) - 24 * d;
  const m = Math.floor(seconds / 60) % 60;
  const s = seconds % 60;
  return [
    d && (zh ? d + " 天" : d + "d"),
    h && (zh ? h + " 小时" : h + "h"),
    m && (zh ? m + " 分" : m + "m"),
    !h && !d && s && (zh ? s + " 秒" : s + "s"),
  ]
    .filter(Boolean)
    .slice(0, 2)
    .join(" ");
}

export function turnDuration(row: ReviewTurn) {
  const end = row.replies.at(-1);
  return row.at && end && end > row.at ? end - row.at : 0;
}

export function periodLabel(period: Period, zh: boolean) {
  const start = new Date(period.from);
  const end = new Date(period.until - 1);
  if (period.singleDay) return formatClock23(start);
  const label = formatMonthDay(start, zh);
  return start.toDateString() === end.toDateString() ? label : label + " – " + formatMonthDay(end, zh);
}

// Calendar boundaries follow the browser's local zone, including 23/25-hour days.
// A turn belongs to every period with a message, but only its input counts as a request.
function makePeriods(first: number, last: number) {
  const start = new Date(first),
    end = new Date(last);
  const day = (date: Date) => Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86400000;
  const days = day(end) - day(start) + 1;
  const periods: Period[] = [];
  const add = (from: number, until: number, bins: number) =>
    periods.push({
      from,
      until,
      bins: Array.from({ length: bins }, () => ({ messages: 0, requests: 0, compactions: 0 })),
      compactions: [],
      turns: new Set(),
      requests: 0,
      messages: 0,
      replies: 0,
      singleDay: days === 1,
    });
  if (days === 1) {
    const midnight = +new Date(start.getFullYear(), start.getMonth(), start.getDate());
    const minutes = (last - first) / 60000;
    const step = [1, 2, 5, 10, 15, 30, 60, 120, 180, 240, 360].find((m) => minutes < m * 4) ?? 360;
    const size = step * 60000;
    const from = midnight + Math.floor((first - midnight) / size) * size;
    // Align short conversations with normal clock ticks instead of arbitrary quarters.
    for (let t = from; t <= last; t += size) add(t, t + size, step >= 15 && step % 15 === 0 ? 15 : 10);
  } else {
    const midnight = (offset: number) =>
      +new Date(start.getFullYear(), start.getMonth(), start.getDate() + offset);
    const step = Math.ceil(days / 7);
    for (let i = 0; i < days; i += step) {
      const until = midnight(Math.min(days, i + step));
      const from = midnight(i);
      add(from, until, step === 1 ? Math.round((until - from) / 3600000) : 24);
    }
  }
  return periods;
}

export function overview(rows: ReviewTurn[], usage?: ReviewUsage | null, compactions: number[] = []) {
  let first = Infinity,
    last = 0,
    untimed = 0,
    requests = 0,
    duration = 0,
    timed = 0,
    replies = 0;
  const observe = (at: number | null | undefined) => {
    if (at && Number.isFinite(at)) {
      first = Math.min(first, at);
      last = Math.max(last, at);
    } else untimed++;
  };
  for (const row of rows) {
    if (row.role !== "assistant") observe(row.at);
    if (row.role === "user") requests++;
    replies += row.replies.length;
    row.replies.forEach(observe);
    const ms = turnDuration(row);
    if (ms) {
      duration += ms;
      timed++;
    }
  }
  // A long run can keep spending after the last visible reply. Include those
  // dates without synthesizing another request or stretching a reply's duration.
  if (usage?.firstMs) first = Math.min(first, usage.firstMs);
  if (usage?.lastMs) last = Math.max(last, usage.lastMs);
  compactions.forEach(observe);
  const periods = last > first ? makePeriods(first, last) : [];
  // Show spending only for complete time buckets. A 15-minute reading must
  // never be allocated to one of several shorter exchanges by guesswork.
  for (const interval of usage?.intervals ?? []) {
    const p = periods.find((v) => v.from <= interval.at && interval.at + 900000 <= v.until);
    if (!p || p.from % 900000 || p.until % 900000) continue;
    const slice = (p.usage ??= { samples: 0, tokens: 0, costUsd: 0, unpriced: 0 });
    slice.samples += interval.samples;
    slice.tokens += interval.tokens;
    slice.costUsd += interval.costUsd;
    slice.unpriced += interval.unpriced;
  }
  let peak = 0;
  function add(turn: number, at?: number | null, role?: string) {
    if (!at) return;
    const period = periods.find((p) => p.from <= at && at < p.until);
    if (!period) return;
    const i = Math.floor(((at - period.from) / (period.until - period.from)) * period.bins.length);
    peak = Math.max(peak, ++period.bins[i].messages);
    period.messages++;
    period.turns.add(turn);
    if (role === "user") {
      period.requests++;
      period.bins[i].requests++;
    } else if (role === "assistant") period.replies++;
  }
  for (const row of rows) {
    add(row.turn, row.at, row.role);
    row.replies.forEach((at) => add(row.turn, at, "assistant"));
  }
  // A checkpoint is neither a message nor a request. Never give it a turn
  // number when the visible inputs cannot establish a unique time interval.
  const byTurn = new Map<number, number[]>();
  const inputs = rows.filter(row => row.role !== "assistant");
  const ordered = inputs.every((row, i) => row.at && (!i || row.at > inputs[i - 1].at!));
  let cursor = -1;
  for (const at of compactions) {
    const p = periods.find(v => v.from <= at && at < v.until);
    if (p) {
      p.compactions.push(at);
      const bin = Math.floor(((at - p.from) / (p.until - p.from)) * p.bins.length);
      p.bins[bin].compactions++;
    }
    if (!ordered) continue;
    while (cursor + 1 < inputs.length && inputs[cursor + 1].at! <= at) cursor++;
    if (cursor < 0) continue;
    const turn = inputs[cursor].turn;
    const times = byTurn.get(turn) ?? [];
    times.push(at);
    byTurn.set(turn, times);
  }
  return { first: last ? first : 0, last, duration, timed, untimed, requests, replies, periods, peak, byTurn };
}

export function compactionCount(count: number, zh: boolean, partial = false) {
  const number = (partial ? "≥ " : "") + count.toLocaleString(zh ? "zh-CN" : "en");
  return zh ? "压缩 " + number + " 次" : number + (count === 1 ? " compaction" : " compactions");
}

export function lastExchange(messages: Message[], turn: number): ReviewTurn {
  const group = messages.filter((m) => m.turn === turn);
  const input = group.find((m) => m.role !== "assistant");
  const replies = group.filter((m) => m.role === "assistant" && m.body.trim());
  return {
    turn,
    role: input?.role ?? "assistant",
    stamp: input?.stamp ?? "",
    at: Date.parse(input?.stamp ?? "") || null,
    prompt: input?.body ?? "",
    replies: replies.map((m) => Date.parse(m.stamp) || null),
  };
}

export type RunTarget = { run: number; resource?: string };
export type CompactionTarget = { compaction: number; at?: number; request?: number };
export type InspectionTarget = number | "run" | RunTarget | { index: number; replyAt: number } | CompactionTarget;

export function isCompaction(target: InspectionTarget | null): target is CompactionTarget {
  return !!target && typeof target === "object" && "compaction" in target;
}

export function linkedCompaction(id: string): CompactionTarget | null {
  const params = new URLSearchParams(window.location.search);
  if (!id || params.get("session") !== id || params.getAll("compaction").length !== 1) return null;
  const turn = params.get("compaction")!;
  if (!/^[1-9]\d{0,4}$/.test(turn) || Number(turn) > 20000) return null;
  const at = params.get("checkpoint");
  const request = params.get("request");
  return {
    compaction: Number(turn),
    at: at && /^\d{1,13}$/.test(at) ? Number(at) : undefined,
    request: request && /^[1-9]\d{0,4}$/.test(request) && Number(request) <= Number(turn)
      ? Number(request) : undefined,
  };
}

export function updateCompactionLink(target: CompactionTarget | null) {
  const url = new URL(window.location.href);
  if (target) url.searchParams.set("compaction", String(target.compaction));
  else url.searchParams.delete("compaction");
  if (target?.at) url.searchParams.set("checkpoint", String(target.at));
  else url.searchParams.delete("checkpoint");
  if (target?.request) url.searchParams.set("request", String(target.request));
  else url.searchParams.delete("request");
  window.history.replaceState(window.history.state, "", url);
}

export function isRun(target: InspectionTarget | null): target is "run" | RunTarget {
  return target === "run" || (!!target && typeof target === "object" && "run" in target);
}

export async function readTurn(id: string, index: number, signal: AbortSignal, expected?: ReviewTurn) {
  const params = new URLSearchParams({ id, turn: String(index), view: "turn" });
  const page = await read<{
    item: { id: string; summaries?: number; system?: number } | null;
    messages: Message[];
    first: number;
    intervention?: unknown;
  }>("conversations?" + params, signal);
  if (
    page.item?.id !== id ||
    page.first !== index ||
    page.intervention ||
    page.item.summaries ||
    page.item.system
  )
    throw Error("Turn unavailable");
  const messages = page.messages.filter((m) => m.turn === index);
  if (!messages.length) throw Error("No messages");
  if (expected) {
    const first = messages.find((m) => m.role !== "assistant");
    if (
      expected.role === "assistant"
        ? !!first
        : !first ||
          first.role !== expected.role ||
          first.stamp !== expected.stamp ||
          Array.from(first.body.trim().slice(0, 2402)).slice(0, 1201).join("") !== expected.prompt
    )
      throw Error("The original input changed");
  }
  return messages;
}
