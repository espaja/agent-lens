import { useLayoutEffect, useRef, useState } from "react";
import { ArrowRight, Check, ChevronRight, CircleAlert, CircleCheck, Copy, List, RefreshCw } from "lucide-react";
import { useLocale } from "../i18n/locale";
import { formatMonthDay, timeOf } from "../utils/timeLabels";
import { read, useAnswer } from "./ask/data";
import type { Session } from "./ToolTrace";

type Receipt = { at: string; step?: number; code?: number };
type Failure = Receipt & {
  key: string;
  cause: string;
  tool: string;
  program?: string;
  turn?: number;
  replyAt?: string;
  retry?: Receipt;
  method?: "read_text" | "read_bytes";
};
type FailureList = { id: string; partial: boolean; total: number; failures: Failure[] };

const causes: Record<string, [string, string]> = {
  path_read: ["Python 的 Path 对象没有 read() 方法", "Python’s Path object has no read() method"],
  invalid_json: ["输入内容无法解析为 JSON", "The input could not be parsed as JSON"],
  syntax: ["脚本有语法错误", "The script has a syntax error"],
  missing_module: ["找不到依赖模块", "A required module was not found"],
  missing_program: ["找不到要运行的命令", "The command was not found"],
  missing_path: ["找不到文件或目录", "A file or directory was not found"],
  attribute: ["对象缺少指定的属性或方法", "The object is missing an attribute or method"],
  type: ["参数或数据类型不匹配", "An argument or data type did not match"],
  address_used: ["地址或端口已被占用", "The address or port was already in use"],
  rate_limit: ["请求频率超过限制", "The request hit a rate limit"],
  permission: ["操作未获授权", "Access was denied"],
  timeout: ["操作超时", "The operation timed out"],
  request_failed: ["请求未能完成", "The request failed"],
};

const labels: Record<string, [string, string]> = {
  path_read: ["文件读取失败", "File read failed"],
  invalid_json: ["JSON 解析失败", "Invalid JSON"],
  syntax: ["语法错误", "Syntax error"],
  missing_module: ["缺少模块", "Missing module"],
  missing_program: ["找不到命令", "Command not found"],
  missing_path: ["找不到路径", "Path not found"],
  attribute: ["属性错误", "Attribute error"],
  type: ["类型错误", "Type error"],
  address_used: ["地址占用", "Address in use"],
  rate_limit: ["请求受限", "Rate limit"],
  permission: ["权限受限", "Access denied"],
  timeout: ["超时", "Timeout"],
  request_failed: ["请求失败", "Request failed"],
};

function brief(f: Failure, zh: boolean) {
  return labels[f.cause]?.[zh ? 0 : 1] ?? (f.code != null
    ? (f.program || (zh ? "命令" : "Command")) + (zh ? "报错" : " failed") : describe(f, zh));
}

function describe(f: Failure, zh: boolean) {
  const known = causes[f.cause]?.[zh ? 0 : 1];
  if (known) return known;
  if (f.tool === "agent") return zh ? "Agent 请求出错" : "The agent request failed";
  if (f.code != null) return zh ? "命令异常退出" : "The command exited with an error";
  return zh ? "工具调用失败" : "The tool call failed";
}

function advice(f: Failure, zh: boolean) {
  if (f.cause === "permission") return zh
    ? "回到原会话核对请求的权限和操作范围，再决定是否授权。"
    : "Check the requested access and scope in the original session before granting permission.";
  if (f.cause === "timeout" || f.cause === "request_failed" || f.cause === "rate_limit") return zh
    ? "先核对操作是否已生效，避免重复提交。"
    : "Check whether the operation took effect before submitting it again.";
  if (f.cause === "missing_path" || f.cause === "missing_program" || f.cause === "missing_module") return zh
    ? "核对这一轮使用的路径和运行环境，再决定是否重试。"
    : "Check the path and environment used in this turn before retrying.";
  if (f.replyAt) return zh
    ? "先看这轮回复是否交付了你要的结果。若有遗漏，把排查问题发回原会话。"
    : "Check the reply for the result you requested. If anything is missing, send the follow-up to the original session.";
  return zh ? "回原会话检查执行进度。若仍卡在这一步，复制排查问题询问 Agent。"
    : "Check progress in the original session. If this step is still blocked, copy the follow-up for your agent.";
}

function position(r: Receipt, zh: boolean) {
  return r.step != null ? (zh ? "第 " + r.step + " 步" : "Step " + r.step) : timeOf(r.at, true);
}

function CopyFollowUp({ item }: { item: Failure }) {
  const zh = useLocale() === "zh-CN";
  const [state, setState] = useState<"copied" | "manual">();
  const where = (item.turn ? (zh ? "第 " + item.turn + " 轮 " : "turn " + item.turn + ", ") : "") + position(item, zh);
  const reason = describe(item, zh) + (item.code == null ? "" : zh ? "（退出码 " + item.code + "）" : " (exit code " + item.code + ")");
  const text = zh
    ? "请核对" + where + "的报错。" + reason + "。它影响了最终交付吗？请指出后续验证结果或还缺什么，先不要重复执行。"
    : "Please check the error at " + where + ". " + reason + ". Did it affect the final result? Identify the verification or what is still missing before rerunning anything.";
  return (
    <>
      <button type="button" className="br-follow-up" title={text} onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setState("copied");
        } catch {
          setState("manual");
        }
      }}>
        {state === "copied" ? <Check size={14} /> : <Copy size={14} />}
        <span aria-live="polite">{state === "copied" ? zh ? "已复制，粘贴到原会话" : "Copied for the original session"
          : zh ? "复制排查问题" : "Copy follow-up"}</span>
      </button>
      {state === "manual" && <p role="status">{text}</p>}
    </>
  );
}

function ReceiptRow({ event, label, program }: { event: Receipt; label: string; program?: string }) {
  const zh = useLocale() === "zh-CN";
  return (
    <li data-ok={event.code === 0}>
      <span className="br-event-mark" aria-hidden="true" />
      <div>
        <p>{label}</p>
        <div className="br-receipt-facts">
          {event.step != null && <span>{position(event, zh)}</span>}
          {event.at && <time dateTime={event.at}>{formatMonthDay(new Date(event.at), zh)} {timeOf(event.at, true)}</time>}
          {program && <code>{program}</code>}
          {event.code != null && <span>{zh ? "退出码 " : "Exit code "}{event.code}</span>}
        </div>
      </div>
    </li>
  );
}

function Outcome({ item, onRead }: { item: Failure; onRead?: (turn?: number, key?: string) => void }) {
  const zh = useLocale() === "zh-CN";
  const ok = item.retry?.code === 0;
  const next = item.method ? (zh ? "改用 " + item.method + "() 读取同一文件" : "Switched to " + item.method + "() for the same file")
    : zh ? "再次执行同一条命令" : "The same command ran again";
  const program = item.program ?? (["command", "agent", "tool"].includes(item.tool) ? undefined : item.tool);
  return (
    <section className="br-failure-outcome">
      <div aria-live="polite" aria-atomic="true">
        <h3 data-ok={ok}>
          {ok ? <CircleCheck size={19} /> : <CircleAlert size={19} />}
          {ok ? zh ? "重试成功，无需重跑这条命令" : "Retry succeeded. No need to rerun this command."
            : item.retry ? zh ? "重试仍然失败" : "The retry also failed"
            : item.replyAt ? zh ? "之后有回复，重试结果未确认" : "Later reply, no confirmed retry"
            : zh ? "尚未确认是否恢复" : "Recovery not confirmed"}
        </h3>
        <ol>
          <ReceiptRow event={item} label={describe(item, zh)} program={program} />
          {item.retry && <ReceiptRow event={item.retry} label={next} />}
        </ol>
        {!ok && <p className="br-failure-advice">{advice(item, zh)}</p>}
      </div>
      {onRead && <div className="br-actions">
        <button className="br-primary" type="button" onClick={() => onRead(item.turn, item.key)}>
          {item.turn ? zh ? "查看第 " + item.turn + (item.replyAt ? " 轮问答" : " 轮记录") : "View turn " + item.turn
            : zh ? "查看会话复盘" : "Review session"}
          <ArrowRight size={14} />
        </button>
        {!ok && <CopyFollowUp key={item.key} item={item} />}
      </div>}
    </section>
  );
}

type Props = {
  session: Session;
  selected?: string | null;
  choose: (key: string) => void;
  onRead?: (turn?: number, key?: string) => void;
  onTrace: () => void;
  stale?: boolean;
  refresh?: number;
};

export function ActivityFailures({ session: s, selected, choose, onRead, onTrace, stale, refresh }: Props) {
  const zh = useLocale() === "zh-CN";
  const activity = s.activity;
  const scope = JSON.stringify([s.id, s.lastModifiedIso, activity?.latestFailure, activity?.latest, activity?.failures, refresh]);
  const review = useAnswer<FailureList>(stale ? null : scope, async signal => {
    const data = await read<FailureList>("activity/failures?id=" + encodeURIComponent(s.id), signal);
    if (data.id !== s.id || !Array.isArray(data.failures)) throw new Error("Session changed");
    return data;
  });
  const rows = review.value?.failures.slice().reverse() ?? [];
  const current = selected ? rows.find(f => f.key === selected) : rows[0];
  const more = (review.value?.total ?? 0) > rows.length;
  const recovered = rows.filter(f => f.retry?.code === 0).length;
  const list = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const revealed = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    const element = panel.current;
    const row = element?.closest(".br-session-trace")?.previousElementSibling;
    const scroller = row?.closest(".bh-stage");
    if (!element || !row || !scroller || !current || current.key === revealed.current) return;
    revealed.current = current.key;
    // Reveal the next action after a tap near the bottom of the viewport.
    // Leave the reader alone if they scrolled away while the request ran.
    const viewport = scroller.getBoundingClientRect();
    const top = row.getBoundingClientRect().top;
    if (top < viewport.top || top > viewport.bottom) return;
    const overflow = element.getBoundingClientRect().bottom - viewport.bottom + 16;
    if (overflow > 0) scroller.scrollTop += Math.min(overflow, top - viewport.top);
  }, [current]);
  useLayoutEffect(() => {
    const parent = list.current;
    const child = parent?.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (parent && child && (child.offsetTop < parent.scrollTop ||
      child.offsetTop + child.offsetHeight > parent.scrollTop + parent.clientHeight)) {
      parent.scrollTop = child.offsetTop;
    }
  }, [current?.key]);
  const title = review.value?.partial ? zh ? "最近报错" : "Recent errors" : zh ? "报错记录" : "Errors";
  const again = rows.filter(f => f.retry && f.retry.code !== 0).length;
  const unknown = rows.length - recovered - again;
  const summary = [
    recovered && (zh ? recovered + " 次重试成功" : recovered + (recovered === 1 ? " successful retry" : " successful retries")),
    again && (zh ? again + " 次重试失败" : again + (again === 1 ? " failed retry" : " failed retries")),
    unknown && (zh ? unknown + " 次未确认" : unknown + " unverified"),
  ].filter(Boolean).join(" · ");
  return (
    <div className="br-failure-review" ref={panel}>
      <header>
        <strong>{title}</strong>
        {!!rows.length && <span>
          {more ? zh ? "仅显示最近 " + rows.length + " 条" : "Latest " + rows.length
            : rows.length > 1 && summary}
        </span>}
        <button type="button" onClick={onTrace}><List size={14} />{zh ? "最近调用" : "Recent calls"}</button>
      </header>
      {!review.value ? (
        <div className="br-failure-notice" role="status">
          {stale ? zh ? "会话记录已过期。请刷新运行动态后再核对。" : "Session data is stale. Refresh Activity to check again."
            : review.error ? zh ? "暂时读不到报错的后续记录。" : "Could not verify what happened after this error."
            : zh ? "正在核对报错和后续执行记录…" : "Checking the error and subsequent attempts…"}
          {review.error && !stale && <button onClick={review.retry} type="button"><RefreshCw size={14} />{zh ? "重试" : "Retry"}</button>}
          {(stale || review.error) && onRead && <button type="button" onClick={() => onRead()}>{zh ? "查看会话复盘" : "Review session"}<ArrowRight size={14} /></button>}
        </div>
      ) : !current ? (
        <div className="br-failure-notice" role="status">
          {zh ? "最近的记录里已找不到这次报错。" : "This error is no longer in the recent sample."}
          {rows.length ? <button type="button" onClick={() => choose(rows[0].key)}>{zh ? "查看最近一次报错" : "View latest error"}</button>
          : <button type="button" onClick={review.retry}>{zh ? "重新读取" : "Reload"}</button>}
        </div>
      ) : (
        <div className="br-failure-body" data-single={rows.length === 1}>
          {rows.length > 1 && <>
            <div className="br-failure-list" ref={list} role="group" aria-label={title}>
              {rows.map(f => (
                <button type="button" key={f.key} aria-pressed={f.key === current.key} onClick={() => choose(f.key)}>
                  {f.retry?.code === 0 ? <CircleCheck className="br-recovered" size={14} aria-label={zh ? "重试成功" : "Retry succeeded"} />
                    : <CircleAlert size={14} aria-label={zh ? "待核对" : "Check outcome"} />}
                  <span>{brief(f, zh)}</span>
                  <span>{position(f, zh)}</span>
                  <ChevronRight size={13} aria-hidden="true" />
                </button>
              ))}
            </div>
            <select className="br-failure-select" aria-label={title} value={current.key} onChange={e => choose(e.target.value)}>
              {rows.map(f => <option key={f.key} value={f.key}>
                {position(f, zh)} · {brief(f, zh)}
              </option>)}
            </select>
          </>}
          <Outcome item={current} onRead={onRead} />
        </div>
      )}
    </div>
  );
}
