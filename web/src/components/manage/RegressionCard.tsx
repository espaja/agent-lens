import { useState } from "react";
import { useLocale } from "../../i18n/locale";
import type { RegressionReview } from "../../types/checkup";
import { regressionPrompt } from "../../utils/regressionReview";
import type { CopyHandler } from "./types";

export function RegressionCard({ review, copiedKey, onCopy, bound = false }: {
  review: RegressionReview;
  bound?: boolean;
  copiedKey: string | null;
  onCopy: CopyHandler;
}) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [key, setKey] = useState("");
  const [seconds, setSeconds] = useState(15);
  const [fix, setFix] = useState("");
  const repos = review.repos.filter(r => r.pairs.length);
  const repo = repos.find(r => r.key === key) ?? repos[0];
  const prompt = repo && regressionPrompt(repo, zh, seconds);
  const pair = repo?.pairs.find(p => p.after === fix) ?? repo?.pairs[0];
  const validHash = (value: string) => /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(value);
  const guard = repo && pair && validHash(repo.head) && validHash(pair.after)
    && repo.root?.startsWith("/") && !/[\p{Cc}\p{Cf}]/u.test(repo.root)
    ? `./scripts/backread checkup guard --repo '${repo.root.replaceAll("'", "'\\''")}' --fix ${pair.after} --expect-head ${repo.head}`
    : "";
  const copyKey = `regression-${repo?.key}-${repo?.head}-${seconds}-${locale}`;
  const params = new URLSearchParams({ view: "intake", lang: locale, ciReview: repo?.key ?? "", budget: String(seconds) });
  if (bound) params.set("ciScope", "bound");
  const mock = new URLSearchParams(window.location.search).get("mockState");
  if (mock) params.set("mockState", mock);
  return (
    <section className="chk-card" data-slot="regression-review">
      <div className="chk-card-head-main chk-review-intro">
        <h3 className="chk-card-title">{zh ? "历史故障与 CI 防护" : "Historical fixes and CI checks"}</h3>
        <p className="chk-card-desc">{zh
          ? `每仓最多看最近 ${review.limit} 条提交。按标题筛出 ${repos.length} 个有修复候选的仓库，尚未回测。`
          : `Up to ${review.limit} recent commits per repo. Repositories with possible fixes: ${repos.length}. No checks replayed yet.`}</p>
      </div>
      {repo && <>
        <div className="chk-card-actions">
          <select className="chk-repo-select" aria-label={zh ? "目标仓库" : "Target repository"} value={repo.key} onChange={e => setKey(e.target.value)}>
            {repos.map(r => <option key={r.key} value={r.key}>{r.label} · {r.pairs.length}</option>)}
          </select>
          <select className="chk-repo-select" aria-label={zh ? "新增耗时上限" : "Added runtime limit"} value={seconds} onChange={e => setSeconds(Number(e.target.value))}>
            <option value={15}>{zh ? "本地 · 15 秒" : "Local · 15 s"}</option>
            <option value={60}>{zh ? "远端 CI · 60 秒" : "Remote CI · 60 s"}</option>
          </select>
        </div>
        <details className="chk-fold">
          <summary>{zh ? `预览回测任务 · ${repo.pairs.length} 组候选` : `Preview replay task · ${repo.pairs.length} candidate${repo.pairs.length === 1 ? "" : "s"}`} · {repo.head.slice(0, 10)}</summary>
          <pre className="chk-handoff-pre">{prompt}</pre>
        </details>
        {guard && <details className="chk-fold">
          <summary>{zh ? "用本地 Python 规则核对一组提交" : "Check a pair with the local Python rule"}</summary>
          <p className="chk-item-summary">{zh
            ? "检查可选开关是否把非空字符串当成真值。在 Backread 源码目录运行下面的命令。只读已提交的 Python 文件，按 15 秒预算验收。命中后仍需核对原始缺陷。"
            : "Checks nullable flags for truth-value casts on a present field. Run from your Backread checkout. Reads committed Python only. The budget is 15 seconds. Verify a match against the original defect."}</p>
          <select className="chk-repo-select" aria-label={zh ? "修复前后提交" : "Commit pair"}
            value={pair.after} onChange={e => setFix(e.target.value)}>
            {repo.pairs.map(p => <option key={p.after} value={p.after}>{p.before.slice(0,10)} → {p.after.slice(0,10)}</option>)}
          </select>
          <pre className="chk-handoff-pre">{guard}</pre>
          <button type="button" className="wb-btn-ghost" onClick={() => onCopy(guard, guard)}>
            {copiedKey === guard ? (zh ? "已复制" : "Copied") : (zh ? "复制本地命令" : "Copy local command")}
          </button>
        </details>}
        <div className="chk-card-actions">
          <a className="wb-btn-primary" href={`/matters?${params}`}>{zh ? "去借鉴评估" : "Evaluate practice"}</a>
          <button type="button" className="wb-btn-ghost" onClick={() => onCopy(copyKey, prompt)}>
            {copiedKey === copyKey ? (zh ? "已复制" : "Copied") : (zh ? "复制回测任务" : "Copy replay task")}
          </button>
        </div>
      </>}
      <details className="chk-fold">
        <summary>{zh ? "扫描范围" : "Scan scope"} · {review.repos.length} {zh ? "个仓库" : "repos"} · {review.unavailable.length} {zh ? "不可用" : "unavailable"}</summary>
        {review.repos.map(r => <p className="chk-item-summary" key={r.key}>{r.label} · {zh
          ? `${r.examined} 条提交，${r.pairs.length} 组候选，${r.missingParent} 条缺父提交`
          : `${r.examined} commits, ${r.pairs.length} pairs, ${r.missingParent} missing parents`}</p>)}
        {review.unavailable.map(label => <p className="chk-item-summary" key={label}>{label} · {zh ? "历史不可用" : "History unavailable"}</p>)}
      </details>
    </section>
  );
}
