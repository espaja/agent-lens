import { useLocale } from "../i18n/locale";
import type { ClearedRequest, Intervention } from "../types/attention";
import { formatMonthDay, formatMonthDayYear, names } from "../utils/timeLabels";

export function describe(row: Intervention | ClearedRequest, zh: boolean, hasTurnLink = false) {
  const time = new Date(row.observedAt * 1000);
  const kind = row.kind === "permission" ? (zh ? "权限请求" : "Permission request")
    : (zh ? "输入请求" : "Input request");
  const workspace = row.workspaceLabel === "Unbound workspace"
    ? (zh ? "未关联项目" : "No project") : row.workspaceLabel;
  const agent = names[row.agent] || row.agent;
  const turn = zh ? "第 " + row.turn + " 轮" : "Turn " + row.turn;
  const meta = row.turnUnavailable ? [turn] : [agent, workspace, !hasTurnLink ? turn : "", [row.tool, kind].filter(Boolean).join(" ")].filter(Boolean);
  const date = time.getFullYear() === new Date().getFullYear() ? formatMonthDay(time, zh) : formatMonthDayYear(time, zh);
  const stamp = date + (zh ? " " : ", ") + time.toTimeString().slice(0, 8);
  const title = row.turnUnavailable ? agent + " · " + kind : row.title || kind;
  return { title, time, meta, stamp };
}

export function ReminderSummary({ row, id }: { row: Intervention | ClearedRequest; id: string }) {
  const zh = useLocale() === "zh-CN";
  const { title, time, meta, stamp } = describe(row, zh);
  return (
    <div id={id} className="br-ignored-summary">
      <strong title={title}>{title}</strong>
      <div className="br-ignored-meta">
        {meta.map((text, index) => <span key={index}>{text}</span>)}
        {row.turnUnavailable && !("clearing" in row) && <span>{zh ? "原轮次无法核实" : "Original turn unavailable"}</span>}
        {!("clearing" in row) && <time dateTime={time.toISOString()}>{stamp}</time>}
      </div>
    </div>
  );
}
