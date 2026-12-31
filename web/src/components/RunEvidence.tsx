import { useLocale } from "../i18n/locale";
import type { RunReceipts, SessionDetailResponse, SessionTurn } from "../types/lens";

export function runDuration(seconds: number | undefined, zh: boolean) {
  if (!seconds || !Number.isFinite(seconds) || seconds < 0) return "—";
  if (seconds < 1) return zh ? "不足 1 秒" : "<1s";
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total / 60) % 60;
  const remaining = total % 60;
  const parts = [
    hours && (zh ? hours + " 小时" : hours + "h"),
    minutes && (zh ? minutes + " 分" : minutes + "m"),
    remaining && (zh ? remaining + " 秒" : remaining + "s"),
  ];
  return parts.filter(Boolean).join(" ");
}

// The recap and the run inspector must agree, even with partial telemetry.
// Wrapper-internal actions must never be added to the outer call count.
export function runTotals(
  data: Pick<SessionDetailResponse, "durationSec" | "turns" | "toolUsage" | "evidencePartial"> & {
    sourceApp?: string;
  },
  zh: boolean,
) {
  const turns = data.turns ?? [];
  const calls = data.toolUsage?.length
    ? data.toolUsage.reduce((n, item) => n + item.count, 0)
    : turns.reduce((n, t) => n + t.toolCallCount, 0);
  const seconds = data.durationSec ?? turns.reduce((n, t) => n + (t.durationSec || 0), 0);
  const partial = data.evidencePartial || turns.some((t) => t.durationPartial);
  const label =
    data.sourceApp === "antigravity"
      ? zh
        ? "活跃用时"
        : "Active time"
      : data.sourceApp === "claude" || data.sourceApp === "pi"
        ? zh
          ? "记录用时"
          : "Recorded time"
        : zh
          ? "累计用时"
          : "Time in turns";
  return { calls, label, partial, time: (seconds >= 1 && partial ? "≥ " : "") + runDuration(seconds, zh) };
}

export function formatElapsed(turn: SessionTurn, zh = false) {
  const sec = turn.durationSec;
  return (turn.durationPartial && sec && sec >= 1 ? "≥ " : "") + runDuration(sec, zh);
}

export function RunCoverage({
  detail,
}: {
  detail: Pick<SessionDetailResponse, "evidencePartial" | "evidenceLimitMiB">;
}) {
  const zh = useLocale() === "zh-CN";
  const limit = detail.evidenceLimitMiB;
  if (!detail.evidencePartial) return null;
  return (
    <small role="status" className="run-partial">
      {limit
        ? zh
          ? `仅统计日志前 ${limit} MiB 内的完整记录。后续轮次和调用未计入。`
          : `Counts cover complete events in the first ${limit} MiB only. Later turns and calls are excluded.`
        : zh
          ? "日志不完整，部分轮次和调用可能未计入。"
          : "Incomplete log. Some turns or calls may be missing."}
    </small>
  );
}

export function hasGaps(record: RunReceipts) {
  return Boolean(record.unverifiedWrappers || record.unverifiedPolls || record.conditionalScripts);
}

export function RunGaps({ record }: { record: RunReceipts }) {
  const zh = useLocale() === "zh-CN";
  if (!hasGaps(record)) return null;
  const { unverifiedWrappers: wrappers, unverifiedPolls: polls, conditionalScripts: scripts } = record;
  const items = [
    wrappers &&
      (zh
        ? `${wrappers} 个封装缺少可核实的内部回执`
        : `${wrappers} ${wrappers === 1 ? "wrapper" : "wrappers"} without verified inner events`),
    polls && (zh ? `${polls} 次轮询待核实` : `${polls} unverified ${polls === 1 ? "poll" : "polls"}`),
    scripts &&
      (zh
        ? `${scripts} 条命令含未展开的脚本分支或循环`
        : `${scripts} ${scripts === 1 ? "command" : "commands"} with unresolved script branches or loops`),
  ].filter(Boolean);
  return (
    <small className="run-gaps">
      {items.join(" · ")}
      {zh ? "。仅计已核实的动作。" : ". Only verified actions count."}
    </small>
  );
}

export function PollEvidence({ receipts }: { receipts: RunReceipts }) {
  const zh = useLocale() === "zh-CN";
  const proof = receipts.pollEvidence;
  const parts = [
    [proof?.full, zh ? "完整回执" : "full receipts"],
    [proof?.exit, zh ? "核对进程和退出码" : "matched process and exit"],
    [proof?.output, zh ? "核对进程和输出" : "matched process and output"],
  ]
    .filter(([count]) => count)
    .map(([count, label]) => label + " " + count);
  const breakdown = parts.length > 0 && (
    <small className="run-poll-proof">
      {zh ? "轮询依据" : "Poll evidence"} · {parts.join(" · ")}
    </small>
  );
  return breakdown;
}
