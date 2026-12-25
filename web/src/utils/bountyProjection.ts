import { BOUNTY_EN } from "../i18n/dict/bounty.en";
import { BOUNTY_ZH_CN } from "../i18n/dict/bounty.zh-CN";
import type { Locale } from "../i18n/locale";
import type {
  BountyCardAction,
  BountyCardSummary,
  BountyListItem,
  BountyMode,
  BountyStatus,
} from "../types/bounty";

export const MAX_HEADLINE_CHARS = 74;
export const MAX_CARD_ID_CHARS = 24;

const ABSOLUTE_POSIX_PATH_RE =
  /(?:file:\/\/)?(?:^|(?<=[\s'"(=:\[{]))\/(?:private|var|tmp|Users|home|Volumes|opt|etc|root|usr|Library|System|mnt|srv)(?:\/[^\s'",;:()[\]{}]+)*/g;
const GENERIC_ABS_MULTI_PATH_RE =
  /(?:file:\/\/)?(?:^|(?<=[\s'"(=:\[{]))\/[A-Za-z0-9._-]+(?:\/[A-Za-z0-9._@+-]+){2,}/g;
const WINDOWS_ABS_PATH_RE = /\b[A-Za-z]:\\(?:[^\s'",;:()[\]{}]+\\?)*/g;
const SLASH_DIRECTIVE_PREFIX_RE =
  /^(?:please\s+)?(?:use|invoke|run|activate|with)\s+(?:the\s+)?\/[A-Za-z0-9_-]+(?:\s+(?:skill|workflow|command|mode|tool))?\s*(?:to\s+|for\s+|and\s+|[:\-–—]\s*)?/i;
const LEADING_SLASH_CMD_RE = /^\/[A-Za-z0-9_-]+\s*(?:[:\-–—]\s*)?/i;

function lookupBountyText(key: string, locale: Locale = "en"): string {
  const dict: Record<string, string> = locale === "zh-CN" ? BOUNTY_ZH_CN : BOUNTY_EN;
  return dict[key] ?? key;
}

export function stripLeadingSlashCommand(raw: string): string {
  if (!raw) return "";
  for (const rawLine of raw.replace(/\r\n/g, "\n").split("\n")) {
    let line = rawLine.trim();
    if (!line) continue;
    let strippedAny = false;
    for (let i = 0; i < 3; i += 1) {
      const next = line.replace(SLASH_DIRECTIVE_PREFIX_RE, "").replace(LEADING_SLASH_CMD_RE, "").trim();
      if (next === line) break;
      line = next;
      strippedAny = true;
    }
    if (line) return strippedAny && /^[a-z]/.test(line) ? line[0].toUpperCase() + line.slice(1) : line;
  }
  return "";
}

const INBOX_ZH_PREFIXES: readonly [RegExp, string][] = [
  [/^Gate blocked:\s*/i, "门禁阻塞："],
  [/^Ready for decision:\s*/i, "待合并决策："],
  [/^Dependency blocked:\s*/i, "等待前置依赖："],
  [/^Paused:\s*/i, "已暂停："],
  [/^Circuit breaker:\s*/i, "熔断暂停："],
];

export function localizeInboxTitle(raw: string, locale: Locale = "en"): string {
  let out = (raw || "").trim();
  if (!out || locale !== "zh-CN") return out;
  for (const [re, rep] of INBOX_ZH_PREFIXES) out = out.replace(re, rep);
  return out;
}

function localizeCardSummaryLine(raw: string, locale: Locale = "en"): string {
  const s = (raw || "").trim();
  if (!s) return "";
  const zh = locale === "zh-CN";
  const patterns: readonly [RegExp, (...m: string[]) => string][] = [
    [/^(?:Merged|已合并)\s+([0-9a-f]{6,40})\b(.*)$/i, (_, sha, tail = "") => `${zh ? "已合并" : "Merged"} ${sha}${tail}`],
    [/^(?:Reverted|已回滚)\s+([0-9a-f]{6,40})\b(.*)$/i, (_, sha, tail = "") => `${zh ? "已回滚" : "Reverted"} ${sha}${tail}`],
    [/^Running\s+(?:attempt|strike)\s+(\d+)\/(\d+)(.*)$/i, (_, n, max, tail = "") => zh ? `正在执行第 ${n}/${max} 次尝试${tail}` : `Running attempt ${n}/${max}${tail}`],
    [/^(?:Attempt|Strike)\s+(\d+)\/(\d+)\s*·\s*(.+)$/i, (_, n, max, rest) => zh ? `第 ${n}/${max} 次尝试 · ${rest}` : `Attempt ${n}/${max} · ${rest}`],
    [/^Gate passed on\s+(?:attempt|strike)\s+(\d+)(.*)$/i, (_, n, tail = "") => zh ? `第 ${n} 次尝试已通过门禁${tail}` : `Gate passed on attempt ${n}${tail}`],
    [/^Retry\s+(\d+)\/(\d+)\s*:\s*(.+)$/i, (_, n, max, rest) => zh ? `第 ${n}/${max} 次重试：${rest}` : `Retry ${n}/${max}: ${rest}`],
  ];
  for (const [re, fn] of patterns) {
    if (re.test(s)) return s.replace(re, fn);
  }
  if (!zh) return s;
  if (/^Explore smoke passed$/i.test(s)) return "探索验证已通过";
  if (/^(?:Purged|Discarded)$/i.test(s)) return "已废弃";
  return s
    .replace(/^Blocked on\s+/i, "阻塞于 ")
    .replace(/^Gate blocked:\s*/i, "门禁阻塞：")
    .replace(/^Ready for decision:\s*/i, "待合并决策：")
    .replace(/^Gate passed\s*\(Verify\s*#(\d+)\)$/i, "门禁通过（手动验证 #$1）")
    .replace(/\(Verify\s*#(\d+)\)/gi, "（手动验证 #$1）")
    .replace(/\bAttempt\s+(\d+)\/(\d+)\b/gi, "第 $1/$2 次尝试")
    .replace(/\bVerify\s*#(\d+)\b/gi, "手动验证 #$1");
}

function sanitizeSurfaceText(raw: string): string {
  return (raw || "")
    .replace(ABSOLUTE_POSIX_PATH_RE, "[path]")
    .replace(GENERIC_ABS_MULTI_PATH_RE, "[path]")
    .replace(WINDOWS_ABS_PATH_RE, "[path]")
    .replace(/\s+/g, " ")
    .trim();
}

export function clampText(raw: string, maxChars: number): string {
  const normalized = raw.replace(/\s+/g, " ").trim();
  if (normalized.length <= maxChars) return normalized;
  if (maxChars <= 1) return normalized.slice(0, Math.max(0, maxChars));
  const budget = maxChars - 1;
  let slice = normalized.slice(0, budget);
  if (normalized[budget] && !/\s/.test(normalized[budget])) {
    const lastSpace = slice.lastIndexOf(" ");
    if (lastSpace >= Math.floor(budget * 0.6)) slice = slice.slice(0, lastSpace);
  }
  return `${slice.replace(/[\s,.;:·-]+$/, "")}…`;
}

export function formatMetricPercent(rate: number | null | undefined, pct?: number | string): string {
  if (typeof pct === "string" && pct.trim()) return pct.trim();
  if (typeof pct === "number" && Number.isFinite(pct)) return `${pct.toFixed(1)}%`;
  return `${((typeof rate === "number" && Number.isFinite(rate) ? rate : 0) * 100).toFixed(1)}%`;
}

export function getStatusLabel(status: BountyStatus, locale: Locale = "en"): string {
  const key = `bounty.status.${status}`;
  const val = lookupBountyText(key, locale);
  return val !== key ? val : status;
}

export function getModeLabel(mode: BountyMode, locale: Locale = "en"): string {
  return lookupBountyText(mode === "explore" ? "bounty.mode.explore" : "bounty.mode.deliver", locale);
}

function buildHeadline(item: BountyListItem, locale: Locale): string {
  const title = sanitizeSurfaceText(stripLeadingSlashCommand(item.title || "") || item.title || "");
  const detail = localizeCardSummaryLine(sanitizeSurfaceText(item.summaryLine || ""), locale);
  const distinct = Boolean(title && detail && detail.toLowerCase() !== title.toLowerCase());
  if (item.status === "GATE_BLOCKED" && detail) {
    return clampText(distinct && title.length <= 28 ? `${title} · ${detail}` : detail, MAX_HEADLINE_CHARS);
  }
  if (distinct) return clampText(`${title} · ${detail}`, MAX_HEADLINE_CHARS);
  return clampText(
    title || detail || sanitizeSurfaceText(item.id || (locale === "zh-CN" ? "未命名任务" : "Untitled task")),
    MAX_HEADLINE_CHARS,
  );
}

function buildActions(item: BountyListItem, locale: Locale): BountyCardAction[] {
  const isExplore = item.mode === "explore";
  const zh = locale === "zh-CN";
  const lbl = (k: string) => lookupBountyText(`bounty.action.${k}`, locale);
  const discard: BountyCardAction = { kind: "purge", label: lbl("purge"), disabled: false };
  const inspect: BountyCardAction = { kind: "inspect", label: lbl("inspect"), disabled: false };

  switch (item.status) {
    case "PENDING":
      return [inspect, discard];
    case "RUNNING":
      return [{ kind: "pause", label: lbl("pause"), disabled: false, title: zh ? "暂停当前执行并保留工作树检查点" : "Pause mid-run and preserve worktree checkpoint" }, discard];
    case "PAUSED":
      return [{ kind: "steer", label: lbl("steer"), disabled: false, title: zh ? "输入纠偏指令并在原工作树恢复执行" : "Add steering instructions and resume without context loss" }, discard];
    case "AWAITING_TRIAGE":
    case "READY_TO_MERGE":
      return [{
        kind: "merge",
        label: lbl("merge"),
        disabled: isExplore,
        title: isExplore
          ? lbl("mergeDisabledExplore")
          : zh ? "将已验证变更合并入目标分支" : "Merge verified changes into base branch",
      }, discard];
    case "GATE_BLOCKED":
      return [{
        kind: "resume",
        label: lbl("resume"),
        disabled: Boolean(item.impossibleArchived),
        title: item.impossibleArchived
          ? (zh ? "已归档至 IMPOSSIBLE.md（工作树已清理）" : "Already archived to IMPOSSIBLE.md (worktree cleaned up)")
          : (zh ? "携带上次失败诊断在原工作树恢复执行" : "Resume execution in the existing worktree with prior failure diagnostics"),
      }, discard];
    case "MERGED":
      return [{
        kind: "revert",
        label: lbl("revert"),
        disabled: false,
        title: item.mergeCommitSha
          ? (zh ? `回滚提交 ${item.mergeCommitSha.slice(0, 8)}` : `Revert commit ${item.mergeCommitSha.slice(0, 8)}`)
          : (zh ? "回滚已合并的提交" : "Revert merged commit"),
      }];
    default:
      return [inspect];
  }
}

export function toBountyCardSummary(item: BountyListItem, locale: Locale = "en"): BountyCardSummary {
  return {
    id: item.id,
    mode: item.mode === "explore" ? "explore" : "deliver",
    status: item.status,
    headline: buildHeadline(item, locale),
    actions: buildActions(item, locale).slice(0, 2),
  };
}

export interface BountyCardDisplayMeta {
  upstreamJumpId: string | null;
  upstreamIsBlocker: boolean;
  openAnnotationsCount: number;
  attentionCategory: string | null;
  isTerminal: boolean;
  repoName: string;
  repoPath: string;
}

export function toBountyCardDisplayMeta(item: BountyListItem): BountyCardDisplayMeta {
  const blockedBy = item.blockedBy?.trim() || null;
  const firstDep = Array.isArray(item.dependsOn) && item.dependsOn[0] ? item.dependsOn[0].trim() : null;
  const repoPath = (item.repoPath || "").trim();
  const repoName = (item.repoName || "").trim() || (repoPath ? repoPath.replace(/\/+$/, "").split("/").pop() || "local-repo" : "");
  return {
    upstreamJumpId: blockedBy || firstDep,
    upstreamIsBlocker: Boolean(blockedBy),
    openAnnotationsCount: Math.max(0, Number(item.openAnnotationsCount) || 0),
    attentionCategory: item.attentionCategory || null,
    isTerminal: item.status === "MERGED" || item.status === "PURGED" || item.status === "REVERTED",
    repoName,
    repoPath,
  };
}
