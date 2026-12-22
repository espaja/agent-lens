import {
  DEFAULT_LOCALE,
  getLocale,
  setLocale,
  subscribeLocale,
  useLocale,
  type Locale,
} from "./locale";

export { DEFAULT_LOCALE, getLocale, setLocale, subscribeLocale, useLocale };
export type { Locale };

type PatternRule = readonly [RegExp, string | ((...args: string[]) => string)];

function applyRules(s: string, rules: readonly PatternRule[]): string {
  for (const [re, rep] of rules) {
    if (!re.test(s)) continue;
    return typeof rep === "string" ? s.replace(re, rep) : s.replace(re, (...m) => rep(...m));
  }
  return s;
}

function applyAll(s: string, rules: readonly [RegExp, string][]): string {
  let out = s;
  for (const [re, rep] of rules) out = out.replace(re, rep);
  return out;
}

export function localizeConfigSubtitle(raw: string | undefined | null, localeOverride?: Locale): string {
  const s = (raw ?? "").trim();
  if (!s) return "";
  const zh = (localeOverride ?? getLocale()) === "zh-CN";
  return applyRules(s, [
    [/^(?:Loaded every session|每次会话加载)\s*·\s*(\d+)\s*(?:lines?|L|行)$/i, (_, n) => zh ? `每次会话加载 · ${n} 行` : `Loaded every session · ${n} lines`],
    [/^(?:On-demand|按需加载)\s*·\s*(\d+)\s*(?:lines?|L|行)$/i, (_, n) => zh ? `按需加载 · ${n} 行` : `On-demand · ${n} lines`],
    [/^(?:Always-on|常驻生效)\s*·\s*(\d+)\s*(?:lines?|L|行)$/i, (_, n) => zh ? `常驻生效 · ${n} 行` : `Always-on · ${n} lines`],
    [/^(?:Enabled plugin|已启用插件)(?:\s*·\s*(.+))?$/i, (_, tail = "") => `${zh ? "已启用插件" : "Enabled plugin"}${tail.trim() ? ` · ${tail.trim()}` : ""}`],
    [/^(?:Local tool server|本地工具服务)(?:\s*·\s*(.+))?$/i, (_, tail = "") => `${zh ? "本地工具服务" : "Local tool server"}${tail.trim() ? ` · ${tail.trim()}` : ""}`],
    [/^(?:No global rules detected|未检测到全局规则)$/i, zh ? "未检测到全局规则" : "No global rules detected"],
  ]);
}

const TIME_UNITS: readonly [RegExp, string, string][] = [
  [/^(\d+)\s*(?:s\s*ago|秒前)$/i, "s ago", " 秒前"],
  [/^(\d+)\s*(?:m\s*ago|分钟前)$/i, "m ago", " 分钟前"],
  [/^(\d+)\s*(?:h\s*ago|小时前)$/i, "h ago", " 小时前"],
  [/^(\d+)\s*(?:d\s*ago|天前)$/i, "d ago", " 天前"],
  [/^(\d+)\s*(?:w\s*ago|周前)$/i, "w ago", " 周前"],
];

export function localizeTimeAgo(raw: string | undefined | null, localeOverride?: Locale): string {
  const s = (raw ?? "").trim();
  if (!s) return "";
  const zh = (localeOverride ?? getLocale()) === "zh-CN";
  if (/^(?:just now|刚刚)$/i.test(s)) return zh ? "刚刚" : "just now";
  for (const [re, enUnit, zhUnit] of TIME_UNITS) {
    const m = s.match(re);
    if (m) return `${m[1]}${zh ? zhUnit : enUnit}`;
  }
  return s;
}

function localizeSummaryLine(s: string, zh: boolean): string {
  return applyRules(s, [
    [/^(?:Merged|已合并)\s+([0-9a-f]{6,40})\b(.*)$/i, (_, sha, tail = "") => `${zh ? "已合并" : "Merged"} ${sha}${tail}`],
    [/^(?:Reverted|已回滚)\s+([0-9a-f]{6,40})\b(.*)$/i, (_, sha, tail = "") => `${zh ? "已回滚" : "Reverted"} ${sha}${tail}`],
    [/^Running\s+(?:attempt|strike)\s+(\d+)\/(\d+)(.*)$/i, (_, n, max, tail = "") => zh ? `正在执行第 ${n}/${max} 次尝试${tail}` : `Running attempt ${n}/${max}${tail}`],
    [/^(?:Attempt|Strike)\s+(\d+)\/(\d+)\s*·\s*(.+)$/i, (_, n, max, rest) => zh ? `第 ${n}/${max} 次尝试 · ${rest}` : `Attempt ${n}/${max} · ${rest}`],
    [/^Gate passed on\s+(?:attempt|strike)\s+(\d+)(.*)$/i, (_, n, tail = "") => zh ? `第 ${n} 次尝试已通过门禁${tail}` : `Gate passed on attempt ${n}${tail}`],
    [/^Retry\s+(\d+)\/(\d+)\s*:\s*(.+)$/i, (_, n, max, rest) => zh ? `第 ${n}/${max} 次重试：${rest}` : `Retry ${n}/${max}: ${rest}`],
  ]);
}

const EXACT_PAIRS: readonly [string, string][] = [
  ["Global Rules (GEMINI.md)", "全局规则 (GEMINI.md)"],
  ["Unbound workspace", "未绑定工作区"],
  ["Enabled plugin", "已启用插件"],
  ["Local tool server", "本地工具服务"],
  ["just now", "刚刚"],
  ["Global", "全局"],
  ["Global Rule", "全局规则"],
  ["Global Skill", "全局技能"],
  ["Workspace", "工作区"],
  ["Workspace Rule", "工作区规则"],
  ["Workspace Skill", "工作区技能"],
  ["Built-in", "官方内置"],
  ["Official Plugin", "官方插件"],
  ["Plugin", "插件"],
  ["External", "外部安装"],
  ["Custom", "自建"],
  ["Always-on", "常驻"],
  ["Called", "已调用"],
  ["Mounted", "已挂载"],
  ["Shadow", "遮蔽"],
  ["Symlink", "软链"],
  ["Dup x2", "双挂载"],
  ["Coordinator", "主控"],
  ["Verifier", "复核"],
  ["Worker", "执行"],
  ["Monitor", "监控"],
  ["Tool Error", "工具异常"],
  ["Command execution failed", "命令执行失败"],
  ["Up to date", "已是最新版本"],
];

const CN_TO_EN_EXACT: Record<string, string> = {
  ...Object.fromEntries(EXACT_PAIRS.map(([en, zh]) => [zh, en])),
  "GEMINI.md 全局规则": "Global Rules (GEMINI.md)",
  "空间": "Workspace", "空间规则": "Workspace Rule", "局部技能": "Workspace Skill",
  "内置": "Built-in", "实调": "Called", "本局实调": "Called in run",
  "闲置": "Unused", "待命": "Unused", "软链忽略": "Symlink ignored",
  "路径异常": "Path error", "路径越界": "Path error", "路径失效": "Path error",
  "漂移": "Issue", "过期": "Stale", "悬空": "Broken", "失效": "Broken",
  "异常": "Error", "重复": "Dup x2", "重复 ×2": "Dup x2", "挂载": "Mounted",
  "编队主控": "Coordinator", "任务主控": "Lead", "会话主控": "Main", "独立审验": "Verifier",
  "工具报错": "Tool Error", "命令执行异常": "Command execution failed",
  "本局未调用 · 闲置": "0 calls · unused",
  "本局通过工具调用触发的 MCP 服务": "MCP server · Called in run",
  "已配置 MCP 服务，本局未调用": "MCP server · 0 calls · unused",
};

const EN_TO_ZH_EXACT: Record<string, string> = {
  ...Object.fromEntries(EXACT_PAIRS),
  "Unbound Workspace": "未绑定工作区",
  "ALWAYS": "常驻", "CALLED": "已调用", "Called in run": "本次已调用",
  "HOOKED": "已挂载", "IDLE": "未用", "Idle": "未用", "Unused": "未用",
  "SHADOW": "遮蔽", "SYMLINK": "软链", "PATH ERR": "路径错误",
  "DRIFT": "配置漂移", "STALE": "过期", "DANGLING": "悬空", "BROKEN": "失效",
  "DUP ×2": "双挂载", "Lead": "主控", "Main": "主代理",
  "Command details not recorded in log": "日志未记录具体命令",
  "background task": "日志未记录具体命令",
  "0 calls · idle": "本次未调用 · 闲置", "0 calls · unused": "本次未调用 · 闲置",
  "MCP server · Called in run": "MCP 服务 · 本次已调用",
  "MCP server · 0 calls · idle": "MCP 服务 · 未调用", "MCP server · 0 calls · unused": "MCP 服务 · 未调用",
  "Passed": "已通过", "Failed": "执行失败", "Timed out": "已超时", "Blocked": "受阻",
  "Completed": "已完成", "Running": "运行中", "Ready": "可合并", "Merged": "已合并",
  "Purged": "已废弃", "Discarded": "已废弃", "Reverted": "已回滚",
};

const EN_RULES: readonly [RegExp, string][] = [
  [/^轨\s*(\d+)$/, "Lane $1"],
  [/^(?:慢响应|慢步|较慢)\s+/, "Slow "],
  [/^重试\s*/, "Retry "],
  [/^退出\s*(\d+)/, "Exit $1"],
  [/^外部空间\s*·\s*/, "External · "],
  [/^第\s*(\d+)\s*轮步耗时\s*/, "Turn $1 step latency "],
  [/^第\s*(\d+)\s*轮耗时\s*/, "Turn $1 duration "],
  [/^常驻生效\s*·\s*(\d+)\s*行$/, "Always-on · $1 lines"],
  [/^过期全局白名单授权\s*\(#(\d+)\)$/, "Stale global allowlist grant (#$1)"],
  [/^软链技能可能被 Antigravity 忽略[：:]\s*/, "Symlinked skill may be ignored: "],
  [/^悬空软链[：:]\s*/, "Broken symlink: "],
  [/^过期项目(?:配置|记录)[：:]\s*/, "Stale project entry: "],
  [/^失效 MCP 服务[：:]\s*/, "Broken MCP server: "],
  [/^MCP 配置异常[：:]\s*/, "Broken MCP config: "],
  [/^同名技能冲突[：:]\s*(.+?)\s*[（(](.+?)[）)]$/, "Shadowed skill: $1 ($2)"],
  [/^技能同名遮蔽[：:]\s*/, "Shadowed skill: "],
  [/^全局 skills\.json 包含未展开的 ~ 路径[：:]\s*/, "Unexpanded ~ path in global skills.json: "],
  [/^工作区 skills\.json 越界路径\s*[（(](.+?)[）)]$/, "Invalid workspace skills.json path ($1)"],
  [/^路径越界[：:]\s*/, "Invalid manifest path: "],
  [/^全局技能\s*·\s*/, "Global Skill · "],
  [/^插件\s*·\s*/, "Plugin · "],
  [/^内置\s*·\s*/, "Built-in · "],
  [/^已将单文件「(.+?)」规范化为\s*(.+)$/, "Normalized $1 to $2"],
  [/^检测到 SKILL\.markdown，安装时将自动规范为 SKILL\.md$/, "Detected SKILL.markdown; will be normalized to SKILL.md on install."],
  [/^已自动定位到子目录\s*(.+)$/, "Auto-detected skill subdirectory $1."],
  [/^工作空间\s+(.+?)\s+已通过 skills\.json 挂载$/, "Mounted in $1 via skills.json"],
  [/^工作空间\s+(.+?)\s+已挂载$/, "Mounted in $1"],
  [/(\d+)\s*行/g, "$1L"],
  [/全局与工作区双挂载/g, "Mounted globally + workspace"],
  [/软链被运行时忽略/g, "Symlink ignored by runtime"],
  [/本局实调/g, "Called in run"],
  [/本局未调用/g, "0 calls"],
  [/闲置/g, "unused"],
];

const ZH_RULES: readonly [RegExp, string][] = [
  [/^Used\s+(.+)$/i, "调用工具：$1"],
  [/^Steps\s+(\d+)-(\d+)$/i, "第 $1-$2 步"],
  [/^Step\s+(\d+)$/i, "第 $1 步"],
  [/^Slice\s+(\d+)\s*·\s*Steps\s+(\d+)-(\d+)$/i, "分片 $1 · 第 $2-$3 步"],
  [/^Slice\s+(\d+)\s*·\s*Step\s+(\d+)$/i, "分片 $1 · 第 $2 步"],
  [/^LANE\s*(\d+)$/i, "泳道 $1"],
  [/^Slow\s+/i, "较慢 "],
  [/^Retry\s+/i, "重试 "],
  [/^Exit\s+(-?\d+)/i, "退出码 $1"],
  [/^External\s*·\s*/i, "外部工作区 · "],
  [/^Turn\s+(\d+)\s+step latency\s+/i, "第 $1 轮单步耗时 "],
  [/^Turn\s+(\d+)\s+duration\s+/i, "第 $1 轮总耗时 "],
  [/^Stale global allowlist grant\s*\(#(\d+)\)$/i, "过期全局白名单授权 (#$1)"],
  [/^Symlinked skill may be ignored:\s*/i, "软链技能可能被 Antigravity 忽略："],
  [/^Broken symlink:\s*/i, "悬空软链："],
  [/^Stale project entry:\s*/i, "过期项目记录："],
  [/^Broken MCP server:\s*/i, "失效 MCP 服务："],
  [/^Broken MCP config:\s*/i, "MCP 配置异常："],
  [/^Shadowed skill:\s*(.+?)\s*\((.+?)\)$/i, "同名技能冲突：$1（$2）"],
  [/^Shadowed skill:\s*/i, "技能同名遮蔽："],
  [/^Unexpanded ~ path in global skills\.json:\s*/i, "全局 skills.json 包含未展开的 ~ 路径："],
  [/^Invalid workspace skills\.json path\s*\((.+?)\)$/i, "工作区 skills.json 越界路径（$1）"],
  [/^Invalid manifest path:\s*/i, "清单路径无效："],
  [/^Global Skill\s*·\s*/i, "全局技能 · "],
  [/^Plugin\s*·\s*/i, "插件 · "],
  [/^Built-in\s*·\s*/i, "内置 · "],
  [/^Blocked:\s*/i, "受阻："],
  [/^Failed:\s*/i, "失败："],
  [/^Mounted globally \+ workspace$/i, "全局与工作区双挂载"],
  [/^Symlink ignored by runtime$/i, "软链被运行时忽略"],
  [/(\d+)\s+unresolved error\(s\)/gi, "$1 处未恢复错误"],
  [/(\d+)\s+slow\/timeout spike\(s\)/gi, "$1 处耗时过长"],
  [/(\d+)\s+rule\/permission block\(s\)/gi, "$1 处规则/权限拦截"],
  [/Live run active \((\d+)\s+member\(s\)\)/gi, "运行中（$1 个成员）"],
  [/Clean run\s*·\s*(\d+)\s+file\(s\) changed/gi, "运行正常 · 改动 $1 个文件"],
  [/\b(\d+)\s+lines?\b/gi, "$1 行"],
];

export function localizeBackendText(raw: string | undefined | null, localeOverride?: Locale): string {
  const s = (raw ?? "").trim();
  if (!s) return "";
  const loc = localeOverride ?? getLocale();
  const zh = loc === "zh-CN";
  const exact = zh ? EN_TO_ZH_EXACT : CN_TO_EN_EXACT;
  if (s in exact) return exact[s];
  if (zh && /^unbound workspace$/i.test(s)) return "未绑定工作区";
  for (const cand of [localizeConfigSubtitle(s, loc), localizeTimeAgo(s, loc), localizeSummaryLine(s, zh)]) {
    if (cand !== s) return cand;
  }
  return applyAll(s, zh ? ZH_RULES : EN_RULES);
}
