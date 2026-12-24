import { useState, type ReactNode } from "react";
import { Check, Copy, X } from "lucide-react";
import { useLocale } from "../i18n/locale";
import type { MatterProfileItem, MatterTraceItem } from "../types/matters";

type Props = {
  matter: MatterProfileItem;
  review?: MatterTraceItem;
  source: ReactNode;
  date: string;
};

export function MatterBrief({ matter, review, source, date }: Props) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [preview, setPreview] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState("");
  const [failed, setFailed] = useState(false);
  const points = review?.summary.split("\n").filter(Boolean) || [];
  const fields = [
    [zh ? "进展" : "Progress", matter.currentBrief],
    [zh ? "阻碍" : "Blocker", matter.hasOpenBlocker && matter.latestBlockerSummary],
    [zh ? "等待" : "Waiting for", matter.wakeCondition],
    [zh ? "下一步" : "Next", matter.statusGate !== "resolved" && matter.nextAction],
    [zh ? "完成条件" : "Done when", matter.doneWhen],
  ];
  const handoff = [
    matter.displayTitle,
    ...fields.filter(([, value]) => value).map(([label, value]) => label + " · " + value),
    ...(points.length ? [(zh ? "记录于 " : "Recorded ") + date, ...points.map((p) => "• " + p)] : []),
    ...(review?.rawRef ? [(zh ? "来源 " : "Source ") + review.rawRef] : []),
  ].join("\n");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(handoff);
      setCopied(handoff);
      setFailed(false);
    } catch {
      setFailed(true);
    }
  };
  return (
    <>
      <div className="mt-hero-meta-row">
        <button
          type="button"
          className="mt-btn"
          aria-expanded={preview}
          onClick={() => {
            setPreview(!preview);
            setFailed(false);
            setCopied("");
          }}
        >
          {preview ? <X size={14} /> : <Copy size={14} />}
          {preview ? (zh ? "收起交接内容" : "Close handoff") : zh ? "生成交接内容" : "Prepare handoff"}
        </button>
        {matter.linkedSessionCount > 0 && (
          <span className="mt-live-badge">
            {zh
              ? `${matter.linkedSessionCount} 个关联会话`
              : `${matter.linkedSessionCount} linked session${matter.linkedSessionCount === 1 ? "" : "s"}`}
          </span>
        )}
      </div>
      {preview && (
        <div className="mt-handoff-preview">
          <textarea
            aria-label={zh ? "交接内容" : "Handoff"}
            readOnly
            rows={7}
            value={handoff}
            onFocus={(e) => e.target.select()}
          />
          <button className="mt-btn mt-btn-primary" type="button" onClick={() => void copy()}>
            {copied === handoff ? <Check size={14} /> : <Copy size={14} />}
            {copied === handoff ? (zh ? "已复制" : "Copied") : zh ? "复制到剪贴板" : "Copy handoff"}
          </button>
          {failed && (
            <span role="alert">
              {zh ? "请选中上方文字手动复制。" : "Select the text above and copy it manually."}
            </span>
          )}
        </div>
      )}
      {review && (
        <section className="mt-review">
          <div className="mt-section-head">
            <h2 className="mt-section-heading">{zh ? "已记录的结论" : "Recorded findings"}</h2>
            <span>{date}</span>
          </div>
          <ul>
            {points.slice(0, expanded ? points.length : 2).map((p, i) => (
              <li key={i}>{p}</li>
            ))}
          </ul>
          <div className="mt-hero-meta-row">
            {points.length > 2 && (
              <button
                className="mt-btn mt-btn-quiet"
                type="button"
                aria-expanded={expanded}
                onClick={() => setExpanded(!expanded)}
              >
                {expanded
                  ? zh
                    ? "收起"
                    : "Show less"
                  : zh
                    ? `展开其余 ${points.length - 2} 条`
                    : `Show ${points.length - 2} more`}
              </button>
            )}
            {source}
          </div>
        </section>
      )}
    </>
  );
}

export function HistoryFilter({
  traces,
  onSelect,
  value,
}: {
  traces: MatterTraceItem[];
  onSelect: (value: string) => void;
  value: string;
}) {
  const zh = useLocale() === "zh-CN";
  const options = [
    ["", zh ? "概览" : "Overview"],
    ["progress", zh ? "进展" : "Progress"],
    ["intent", zh ? "目标" : "Goals"],
    ["blocker", zh ? "阻碍" : "Blockers"],
    ["dead_end", zh ? "已排除" : "Ruled out"],
    ["context", zh ? "背景" : "Context"],
    ["grounding", zh ? "依据" : "Evidence"],
  ];
  if (traces.length < 4) return null;
  return (
    <div className="mt-history-filter">
      {options.map(([key, label]) => {
        const count = traces.filter((t) => t.kind === key).length;
        if (key && !count) return null;
        return (
          <button
            key={key}
            type="button"
            className={`mt-mode-pill${value === key ? " is-active" : ""}`}
            aria-pressed={value === key}
            onClick={() => onSelect(key)}
          >
            {label}
            {key && " " + count}
          </button>
        );
      })}
    </div>
  );
}
