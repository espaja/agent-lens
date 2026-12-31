import type { UsageMetricKey, UsageRangeKey } from "../../types/usage";
import type { RunUsageRow } from "../../types/lens";

export type Subject = "session" | "checkup" | "latency" | "usage" | "project" | "matters" | "decisions" | "live";
export type Focus = "overview" | "failures" | "tools" | "resources" | "files" | "slow" | "reply";
export type CheckFilter = "priority" | "all" | "missing" | "high" | "protected" | "history";
export type Resource = RunUsageRow["kind"];
export type Question = {
  parts: Subject[];
  focus: Focus;
  narrative: boolean;
  showTrace: boolean;
  turns: number[];
  tools: string[];
  resources: Resource[];
  checks: CheckFilter;
  range: UsageRangeKey;
  dates?: { start: string; end: string };
  metric: UsageMetricKey;
  group: "model" | "workspace";
  topic: string;
  sessionId?: string;
  choose: boolean;
  countOnly: boolean;
  sessionUsage: boolean;
  wrappers: boolean;
  onlyUnverified?: boolean;
  original?: boolean;
  layer?: "inner" | "outer";
  writeRequest: boolean;
};

// Questions choose axes, records and projections independently. They never become
// code, a server URL, a shell command, or permission to run a check or edit a file.
const concepts: Array<[Resource, RegExp]> = [
  ["rule", /规则|指令文件|\brules?\b|agents\.md/i],
  ["skill", /技能|\bskills?\b/i],
  ["mcp", /mcp/i],
  ["plugin", /插件|plug-?ins?/i],
];
const toolNames = [
  "exec_command",
  "write_stdin",
  "apply_patch",
  "view_image",
  "web__run",
  "spawn_agent",
  "wait_agent",
  "read_file",
  "shell_command",
];
const defaults: Question = {
  parts: [],
  focus: "overview",
  narrative: false,
  showTrace: false,
  turns: [],
  tools: [],
  resources: [],
  checks: "priority",
  range: "7d",
  metric: "cost",
  group: "model",
  topic: "",
  choose: false,
  countOnly: false,
  sessionUsage: false,
  wrappers: false,
  writeRequest: false,
};

type Period = Pick<Question, "range" | "dates">;

// An explicit but unsupported period needs a choice, never a silent 7-day fallback.
function usagePeriod(q: string): Period | undefined {
  const unknown: Period = { range: "custom" };
  const periods = [
    ...q.matchAll(
      /昨天|昨日|前天|今天|今日|最近一周|过去一周|近一个月|两周|全部时间|所有时间|上周|本周|上个月|本月|(?:\d+|[一二两三四五六七八九十]+)\s*(?:天|小时|周|个月|days?\b|hours?\b|weeks?\b|[hd]\b)|\b(?:today|yesterday|(?:this|past|last) (?:week|month)|two weeks|all time)\b|\d{4}-\d{2}-\d{2}/g,
    ),
  ];
  if (!periods.length) return;
  if (periods.length > 1) return unknown;
  const value = periods[0][0]
    .replace(/\s+/g, "")
    .replace(/^[一二两三四五六七八九](?=天)/, (n) =>
      n === "两" ? "2" : String("零一二三四五六七八九".indexOf(n)),
    );
  if (/\d+\.\d+\s*(?:天|小时|days?|hours?)/.test(q)) return unknown;
  if (/今天|今日|today/.test(value)) return { range: "today" };
  if (/^24(?:小时|hours?|h)$/.test(value)) return { range: "24h" };
  if (/最近一周|过去一周|pastweek|lastweek/.test(value)) return { range: "7d" };
  if (/两周|twoweeks/.test(value)) return { range: "14d" };
  if (/近一个月|pastmonth|lastmonth/.test(value)) return { range: "30d" };
  if (/全部时间|所有时间|alltime/.test(value)) return { range: "all" };
  const ago = /昨天|昨日|yesterday/.test(value) ? 1 : value === "前天" ? 2 : 0;
  const days = ago ? 1 : Number(value.match(/^(\d+)(?:天|days?|d)$/)?.[1]);
  if (!days || days > 366) return unknown;
  if (days === 7 || days === 14 || days === 30) return { range: `${days}d` };
  const today = new Date();
  const localDay = (offset: number) =>
    new Date(Date.UTC(today.getFullYear(), today.getMonth(), today.getDate() - offset))
      .toISOString()
      .slice(0, 10);
  return { range: "custom", dates: { start: localDay(ago + days - 1), end: localDay(ago) } };
}

export function parseQuestion(raw: string, last?: Question): Question {
  const digits = "零一二三四五六七八九";
  const q = raw
    .normalize("NFKC")
    .toLowerCase()
    .trim()
    .slice(0, 800)
    .replace(
      /第([一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])(?=轮|段|次)/g,
      (_, num: string) => {
        if (!num.includes("十")) return "第" + digits.indexOf(num);
        const [a, b] = num.split("十");
        return "第" + ((a ? digits.indexOf(a) : 1) * 10 + (b ? digits.indexOf(b) : 0));
      },
    );
  const plan: Question = { ...defaults, parts: [], turns: [], resources: [], tools: [] };
  const add = (subject: Subject) => {
    if (!plan.parts.includes(subject)) plan.parts.push(subject);
  };
  const has = (r: RegExp) => r.test(q);
  const prior = last?.parts[0];
  const id = q.match(
    /(?:session:\/\/|session=)?((?:(?:codex|claude|pi):)?[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})(?![a-f0-9])/,
  );
  if (id) {
    const provider = q.match(/\b(codex|claude|pi)\b/);
    plan.sessionId = (!id[1].includes(":") && provider ? provider[1] + ":" : "") + id[1];
  }
  plan.choose = has(
    /换个?会话|切换.{0,4}(会话|对话)|其他会话|另一[个条次]|(change|switch|another|other) (the )?(session|chat)/,
  );
  const compare = has(/对比|比较|相比|差异|分别|\b(vs\.?|versus|compare|between|difference)\b/);
  const numbered = q.matchAll(
    /第\s*(\d{1,5})\s*(?:次|段|轮|条|个问题)|(?:#|turn\s*#?\s*|round\s*#?\s*)(\d{1,5})|\b(\d{1,5})\s*轮/g,
  );
  for (const m of numbered) plan.turns.push(Number(m[1] || m[2] || m[3]));
  if (compare && has(/轮|turn|round|#/)) {
    const pair = q.match(
      /(\d{1,5})\s*(?:轮|段)?\s*(?:和|与|跟|、|and|vs\.?|versus|[,-])\s*(?:第|turn|#)?\s*(\d{1,5})/,
    );
    if (pair) plan.turns = [Number(pair[1]), Number(pair[2])];
  }
  if (has(/上(?:一)?轮|previous turn/))
    plan.turns.push(last?.turns[0] && last.turns[0] > 0 ? last.turns[0] - 1 : -2);
  if (has(/最后一[段轮条]|最新一[段轮条]|\b(last|latest) turn\b/)) plan.turns.push(-1);
  if (has(/第一[段轮条]|最开始|\bfirst turn\b/)) plan.turns.unshift(1);
  plan.turns = [...new Set(plan.turns)].slice(0, 2);
  plan.resources = concepts.filter(([, r]) => has(r)).map(([key]) => key);
  plan.tools = toolNames.filter((name) => q.includes(name));
  const summary = has(
    /聊到哪|聊了|回顾一下|做了(哪|什|啥)|干了|干过|干嘛|干了啥|发生了什么|总结|概括|回顾|复盘|進度|进展|做过什么|结果如何|what (?:did|happened|was|have|changed)|recap|summari[zs]e|overview/,
  );
  const session = has(
    /会话|对话|聊天|聊到哪|时间[轴线]|运行详情|运行时长|(?:运行|跑|用|花)了?(?:多久|多长时间)|总耗时|总用时|run (?:details?|duration)|how long did (?:it|this|that) (?:run|take)|这[次轮].{0,6}(?:进展|工作|结果)|这次.{0,5}(工作|干|做|聊|改)|\bsessions?\b|\b(chat|timeline|conversation|transcript|thread|turns?)\b/,
  );
  const errors = has(
    /失败|没成功|出了?错|非零|异常|报错|出问题|哪里错|哪里.{0,2}问题|挂了|错在哪|出过错|failed|failure|errors?|went wrong|non.?zero|broke|problem/,
  );
  const slow = has(
    /慢|卡住|卡在|卡顿|[么很太好]卡|转圈|等(?:好久|很久|半天|很长|多久|几秒|[一二三四五六七八九十0-9]+秒)|耗时|最久|用时|延迟|要多久|多久|速度|slow|latenc|longest|duration|took|tak(?:e|es|ing) (?:so |too |this )?long/,
  );
  const durationQuestion = has(/多久|时长|耗时|用时|用了多少时间|多长时间|how long|total time|duration/);
  const calls = has(/调用|命令|工具|明细|回执|轮询|封装|\b(tools?|calls?|commands?|wrappers?|polls?)\b/);
  plan.wrappers = has(/封装|内层|外层|wrapper|\b(inner|outer) (?:calls?|actions?)/);
  plan.onlyUnverified =
    plan.wrappers && has(/缺少|缺内部|没有内部|没回执|未核实|without receipts|lack (?:inner )?receipts/);
  plan.original = has(
    /原话|原文|当时怎么说|最初怎么说|exact words|original (?:question|prompt|message)|verbatim/,
  );
  if (has(/最初怎么说/) && !plan.turns.length) plan.turns = [1];
  if (has(/(?:只看|仅看|只要|只列出).{0,4}(?:外层|最外)|(?:only|just) (?:the )?outer/)) plan.layer = "outer";
  if (has(/(?:只看|仅看|只要|只列出).{0,4}(?:内层|封装内|内部)|(?:only|just) (?:the )?inner/))
    plan.layer = "inner";
  const files = has(
    /改了|改过|改动|修改|变更|动了|写入|编辑|改哪些|files? (?:(?:were|have been|did (?:you|we|it)) )?(?:change|edit|modif)|(?:changed|edited|modified) (?:the )?files?|patches/,
  );
  const scan = has(
    /体检|还没检查|未检查|清理|高风险|受保护|漏扫|没查到|扫描|回测|历史故障|check.?up|checks? (?:were |are )?(?:incomplete|failed|missing)|incomplete checks?|high.risk|unscanned|protected|scan(ned|ning)?\b/,
  );
  const usage =
    (!durationQuestion || has(/用量|费[用钱]|成本|钱|tokens?|cost|expenses/)) &&
    has(
      /用量|花了|花费|花销|花钱|用钱|费用|成本|费钱|最贵|烧钱|开销|多少钱|请求量|请求数|[用消]耗|多少次请求|tokens?|cost|spen[dt]|expenses|most expensive|\busage\b|how many requests/,
    );
  const budget = usagePeriod(q);
  const workflow = has(
    /新(?:开|建)?(?:会话|对话).{0,18}(?:brief|工作流|找回|手动)|动态工作流|之前的坑|重复实现|踩过的坑|\b(?:workflow|decision recall|duplicate work)\b|new session.{0,24}\bbrief\b/,
  );
  const explicitScope = !!plan.sessionId || (session && !workflow) || !!plan.turns.length || plan.choose;
  const config = has(/配置|设置|config|settings/);
  const architecture = has(
    /功能|架构|模块|在哪里实现|already (build|built|implement)|do we have|already exists|已有实现|代码在哪|\b(implementation|module|architecture|feature)\b/,
  );
  plan.writeRequest = has(
    /^(?:请|帮我|现在|直接|能否|please\s*)*(?:删[除掉]|执行|运行体检|重新扫描|重新体检|安装|卸载|启用|禁用|修改配置|清空|delete\b|remove\b|install\b|uninstall\b|run (?:a |the )?(?:checkup|scan)|rescan\b)/,
  );
  if (plan.writeRequest) return plan;
  if (workflow && !explicitScope) add("project");
  if (config && (slow || has(/加载|打不开|一直转|load/))) add("latency");
  const follow = has(
    /^(?:再|那|就|只|换|按|还有|然后|其中|这[些两]|它|上面|展开|详细|看看|看一下|继续|具体|改成|同样|最|比较|对比|why|how about|what about|now|and |only|just|filter|compare|show|the )/,
  );
  if (
    (config &&
      has(
        /需要核对|要处理|哪些配置.{0,6}问题|配置.{0,8}(?:有问题|风险|不对|出(?:了)?问题)|what.{0,20}wrong.{0,16}(config|settings)/,
      )) ||
    scan ||
    (prior === "checkup" && !explicitScope && !usage && (errors || has(/保护|优先|哪些|原因|新增/)))
  ) {
    add("checkup");
    plan.checks = has(/回测|历史故障|回归|regression|historical fixes/)
      ? "history"
      : has(
            /没查到|还没检查|未检查|漏扫|没扫|不完整|没查完|失败|原因|哪里|哪些没|缺口|incomplete|failed|why|missed|unscanned/,
          )
        ? "missing"
        : has(/受保护|不能删|保留|protected|locked/)
          ? "protected"
          : has(/高风险|危险|high.risk/)
            ? "high"
            : has(/全部|所有|all /)
              ? "all"
              : "priority";
  }
  if (
    has(
      /服务.{0,12}(运行|请求|在线|进程|在做|状态|工作)|运行实况|哪个进程|running (?:right )?now|现在在跑|正在跑什么|(?:系统|服务).{0,8}(忙不忙|忙吗|在做什么|状态如何)|\bserver\b|\bpid\b/,
    )
  )
    add("live");
  const modelUsage =
    usage || (prior === "usage" && (budget || has(/模型|工作区|按项目|by model|workspace|by project/)));
  plan.sessionUsage =
    usage &&
    (explicitScope || (!budget && prior === "session" && follow && !has(/模型|工作区|by model|workspace/)));
  if (plan.sessionUsage) add("session");
  if (modelUsage && !plan.sessionUsage) {
    add("usage");
    plan.range = budget?.range ?? (prior === "usage" ? last!.range : "7d");
    if (plan.range === "custom") plan.dates = budget ? budget.dates : last?.dates;
    plan.group = has(/工作区|各项目|按项目|workspace|by project/)
      ? "workspace"
      : has(/模型|model/)
        ? "model"
        : (last?.group ?? "model");
    plan.metric = has(/tokens?|消耗量/)
      ? "tokens"
      : has(/请求量|请求数|多少次请求|requests?/)
        ? "requests"
        : usage
          ? "cost"
          : (last?.metric ?? "cost");
  }
  if (
    (architecture || has(/项目.{0,8}(设计|原理|怎么工作|由什么组成)|有没有实现|怎么实现|做过.{0,6}功能/)) &&
    !explicitScope &&
    !scan
  )
    add("project");
  if (!explicitScope && !workflow && !architecture) {
    if (has(/(?:之前|项目).{0,6}决定|\bdecisions?\b/) && !has(/待决定|待办|pending decisions?/))
      add("decisions");
    else if (has(/事项|待办|下一步|待决定|待处理的工作|接下来|复习|待学|\bmatters?\b|next step|what (?:should|can) (?:we|i) do next|to.do|pending decisions?|practice|review due/))
      add("matters");
  }
  const step = has(/哪一?步|步骤|step|operation/) && slow;
  const sessionFollowup =
    prior === "session" && (slow || durationQuestion || has(/原话|结论|答复|回复|回答|最终|answer|reply/));
  const specificAction = has(
    /(?:失败|报错)的?(?:命令|调用|工具)|(?:命令|调用|工具).{0,3}(?:失败|报错)|failed (?:calls?|commands?)/,
  );
  if (
    explicitScope ||
    specificAction ||
    (!plan.parts.length &&
      (calls ||
        plan.wrappers ||
        plan.original ||
        errors ||
        plan.tools.length ||
        plan.resources.length ||
        files ||
        step ||
        summary ||
        sessionFollowup))
  )
    add("session");
  if (plan.parts.includes("session")) {
    const sameScope =
      prior === "session" &&
      !plan.sessionId &&
      !plan.choose &&
      !has(/全部轮次|所有轮次|整个|全程|整段|会话|对话|session|all turns/);
    if (!plan.turns.length && sameScope) plan.turns = last!.turns;
    if (!plan.tools.length && !plan.wrappers && has(/命令|shell command|\bcommands?\b/))
      plan.tools = ["exec_command"];
    if (!plan.tools.length && has(/轮询|\bpolls?\b/)) plan.tools = ["write_stdin"];
    plan.narrative = summary;
    plan.showTrace =
      plan.original || has(/时间轴|每一轮|调用明细|展开|详细|具体记录|timeline|details?|breakdown/);
    // A question about the run as a whole can ask for elapsed time and counts together.
    const totalTime =
      durationQuestion &&
      !step &&
      !config &&
      !plan.tools.length &&
      !has(
        /最慢|最长|最久|longest|slowest|哪[个次轮].{0,6}(耗时|用时)|(?:调用|命令|工具)(?:的)?(?:耗时|用时|时长)|(?:call|tool|command) duration/,
      );
    plan.focus =
      errors && (!scan || specificAction || has(/报错|非零/))
        ? "failures"
        : totalTime && !plan.original && !files
          ? "overview"
          : plan.resources.length
            ? "resources"
            : files
              ? "files"
              : slow && !config && (!durationQuestion || calls || step || has(/最慢|最长|longest|slowest/))
                ? "slow"
                : plan.tools.length || ((calls || plan.wrappers) && !summary)
                  ? "tools"
                  : plan.original || has(/原话|结论|答复|回复|最终|answer|reply/)
                    ? "reply"
                    : "overview";
    if (
      sameScope &&
      plan.turns.length &&
      !calls &&
      !summary &&
      plan.focus === "overview" &&
      !plan.showTrace &&
      !plan.sessionUsage &&
      !durationQuestion
    ) {
      plan.focus = last!.focus;
      plan.resources = last!.resources;
      plan.tools = last!.tools;
      plan.wrappers = last!.wrappers;
    }
    plan.countOnly =
      !plan.narrative &&
      !durationQuestion &&
      !plan.showTrace &&
      has(/多少|几次|计数|总共|how many|count/) &&
      !compare &&
      !has(/明细|详细|哪些|details|which/);
  }
  if (!plan.parts.length && prior && has(/^(再[看查]一次|刷新|重新读取|refresh|again)[?？。. !]*$/))
    return { ...last!, choose: false };
  if (!plan.parts.length && prior && has(/^(全部|所有|all)[?？。. !]*$/)) {
    return {
      ...last!,
      focus: "overview",
      turns: [],
      resources: [],
      tools: [],
      checks: "all",
      countOnly: false,
      sessionUsage: false,
      wrappers: false,
      layer: undefined,
      onlyUnverified: false,
      original: false,
      choose: false,
    };
  }
  plan.topic = workflow
    ? "workflow"
    : q
        .replace(/(?:学习计划|learning plan)/gi, " learning ")
        .replace(
          /(?:由什么组成|有哪些组成|project architecture|项目|架构|已有|我们|现在|之前|这个|请|有关|的|有哪些|里|功能|怎么|实现|代码|模块|the |project|feature|implement(?:ed|ation)?|where|how|does|is )/gi,
          " ",
        )
        .replace(/[?？。.，,]/g, " ")
        .trim()
        .slice(0, 96);
  return plan;
}
