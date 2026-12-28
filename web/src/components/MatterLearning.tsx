import { useEffect, useState } from "react";
import { ArrowLeft, ArrowRight, BookOpen, Check, Plus } from "lucide-react";
import { fetchLearning, fetchPracticeHistory, recordPractice } from "../api/mattersClient";
import { useLocale } from "../i18n/locale";
import type { LearningSnapshot, MatterPlaybookItem, MatterProfileItem, MattersListResponse, PracticeEntry, PracticeResult } from "../types/matters";
import { matterError } from "../utils/matterCopy";

interface Props {
  matters: MatterProfileItem[];
  playbooks: MatterPlaybookItem[];
  initialCode: string | null;
  readOnly: boolean;
  onOpen: (code:string) => void;
  onMap: () => void;
  onNew: () => void;
  onUpdate: (res:{ snapshot?: MattersListResponse }) => void;
}

const grades: PracticeResult[] = ["independent","hint","solution","stuck"];
const resultLabels = {
  independent: ["Solved unaided", "独立完成"],
  hint: ["Needed a hint", "用过提示"],
  solution: ["Read a solution", "看过答案"],
  stuck: ["Still stuck", "还卡着"],
};
const gradeLabel = (result: PracticeResult, zh: boolean) => resultLabels[result][zh ? 1 : 0];

export function MatterLearning({ matters, playbooks, initialCode, readOnly, onOpen, onNew, onUpdate, onMap }: Props) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [chosen, choose] = useState<string | null>(initialCode);
  const [data, setData] = useState<LearningSnapshot | null>(null);
  const [error, setError] = useState(false);
  const [reload, refresh] = useState(0);
  const [saved, setSaved] = useState("");
  const [showPast, setShowPast] = useState(false);
  const method = (id: string) => playbooks.find(p => p.id === id)?.title[locale] || id;

  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    fetchLearning(controller.signal).then(result => {
      if (!controller.signal.aborted) setData(result);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [reload]);

  const selected = matters.find(m => m.code === chosen);
  const topics = matters.filter(m => data?.items[m.code] || ["学习","learning"].includes(m.category?.toLowerCase() || ""));
  const due = topics.filter(m => m.isReviewDue);
  const active = topics.filter(m => !m.isReviewDue && m.statusGate === "active");
  const pending = topics.filter(m => !m.isReviewDue && m.statusGate === "proposed");
  const past = topics.filter(m => !m.isReviewDue && m.statusGate === "resolved");
  const byDate = (a:MatterProfileItem, b:MatterProfileItem) =>
    (a.reviewDueDate || "").localeCompare(b.reviewDueDate || "");
  const unscheduled = active.filter(item => !item.reviewDueDate);
  const next = [...due].sort(byDate).at(0)
    || unscheduled.find(item => data?.items[item.code]?.result === "stuck")
    || [...unscheduled, ...pending].find(item => !data?.items[item.code]?.count)
    || unscheduled.at(0);
  const upcoming = active.filter(item => item.reviewDueDate).sort(byDate).at(0);
  const first = next?.links?.find(link => link.relation === "prereq" && link.direction === "outgoing"
    && link.targetStatusGate !== "resolved" && link.targetCode !== next.code);
  const last = next && data?.items[next.code];
  const jump = (code:string | null) => {
    setSaved("");
    choose(code);
  };
  const rows = (items: MatterProfileItem[], label:string) => items.length > 0 && (
    <section className="learn-section">
      <h2>{label} <span>{items.length}</span></h2>
      {items.map(m => {
        const info = data?.items[m.code];
        const project = m.links?.find(l => l.relation === "supports" && l.direction === "outgoing");
        const prereqs = m.links?.filter(l => l.relation==="prereq" && l.direction==="outgoing" && l.targetStatusGate!=="resolved") ?? [];
        return <div className="learn-row" key={m.code}>
          <button type="button" className="learn-topic" onClick={()=>jump(m.code)}>
            <strong>{m.displayTitle}</strong>
            <span>{info?.result ? `${gradeLabel(info.result, zh)} · ${info.count} ${zh ? "次练习" : "attempts"}` :
              zh ? "尚未练习" : "No attempts yet"}
              {m.reviewDueDate && ` · ${zh ? "复习" : "Review"} ${m.reviewDueDate}`}
              {m.statusGate==="proposed" && m.ageDays>=2 && (zh ? " · 48 小时未开始" : " · Pending for 48h+")}
            </span>
            {m.nextAction && <span>{m.nextAction}</span>}
          </button>
          <button className="mt-btn mt-btn-quiet" onClick={()=>jump(m.code)}>{zh ? "练习" : "Practice"}<ArrowRight size={14}/></button>
          {(project || prereqs.length>0) && <div className="learn-links">
            {prereqs.map(l=><button key={l.targetCode} onClick={()=>onOpen(l.targetCode)}>{zh ? "先修" : "First"} · {l.targetTitle}</button>)}
            {project && <button onClick={()=>onOpen(project.targetCode)}>{zh ? "用于" : "For"} · {project.targetTitle}</button>}
          </div>}
        </div>;
      })}
    </section>
  );

  return <div className="mt-detail-canvas learn" data-slot="matter-learning">
    {saved && <p className="learn-saved" role="status"><Check size={16}/>{saved}</p>}
    {error ? <p role="alert">{zh ? "读不到练习记录。" : "Could not read practice records."}
      <button className="mt-btn" onClick={()=>refresh(n=>n+1)}>{zh ? "重试" : "Retry"}</button></p> :
      !data ? <p>{zh ? "正在读取…" : "Loading…"}</p> :
      selected ? <Practice key={selected.code} topic={selected} info={data.items[selected.code]} playbooks={playbooks}
        readOnly={readOnly} onClose={()=>jump(null)} onOpen={()=>onOpen(selected.code)}
        onSaved={res=>{
          onUpdate(res);
          const next = res.snapshot?.matters.find(m=>m.code===selected.code);
          const suffix = next?.reviewDueDate ? ` · ${zh ? "下次复习" : "Next review"} ${next.reviewDueDate}` : "";
          setSaved((zh ? "已记录练习" : "Practice recorded") + suffix);
          setData(null); choose(null); refresh(n=>n+1);
        }} /> :
      <>
        <div className="mt-section-head">
          <h1 className="mt-hero-title">{zh ? "学习计划" : "Learning plan"}</h1>
          <button disabled={readOnly} type="button" className="mt-btn mt-btn-primary" onClick={onNew}>
            <Plus size={14}/>{zh ? "新增待学" : "Add topic"}
          </button>
        </div>
        {next ? <section className="learn-next" aria-label={zh ? "建议练习" : "Suggested practice"}>
          <span>{next.isReviewDue ? zh ? "已到复习日，先不看答案试一次" : "Due for review. Try without the answer."
            : last?.result === "stuck" ? zh ? "上次卡在这里，换个例子再试" : "You got stuck here. Try another example."
            : !last?.count ? zh ? "还没做过，先试一道题" : "Start with an untried question"
            : zh ? "接着上次的问题练习" : "Continue your last question"}</span>
          <h2>{last?.question || next.displayTitle}</h2>
          {first && <p>{zh ? "还有一项先修内容待确认" : "An open prerequisite"}
            <button className="mt-step-jump" type="button" onClick={() => onOpen(first.targetCode)}>
              {first.targetTitle} <ArrowRight size={13}/>
            </button>
          </p>}
          <button className="mt-btn mt-btn-primary" type="button" onClick={() => jump(next.code)}>
            {zh ? "开始这道题" : "Try this question"} <ArrowRight size={14}/>
          </button>
        </section> : upcoming ? <p className="learn-lead">
          {zh ? "下一次复习" : "Next review"} · {upcoming.reviewDueDate} · {upcoming.displayTitle}
        </p> : null}
        {topics.length>0 && <button className="mt-btn mt-btn-quiet" onClick={onMap}>
          {zh ? "查看先修关系和支撑的项目" : "See prerequisites and related projects"}<ArrowRight size={14}/>
        </button>}
        {topics.length===0 && <div className="learn-empty">
          <BookOpen size={24}/>
          <h2>{zh ? "从一个真实问题开始" : "Start with a real question"}</h2>
          <p>{zh ? "例如，后台进程过了三轮才退出，它属于哪一轮？可以从会话里点“关联事项 → 留作待学”，保留原话。" :
            "If a background process ends three turns later, which turn owns it? In Sessions, choose Link to matter → Save for practice to retain the source."}</p>
        </div>}
        {rows(due,zh ? "到期复习" : "Due for recall")}
        {rows(active,zh ? "正在学" : "In progress")}
        {rows(pending,zh ? "待学" : "Up next")}
        {past.length>0 && <>
          <button className="mt-btn mt-btn-quiet" aria-expanded={showPast} onClick={()=>setShowPast(v=>!v)}>
            {showPast ? zh ? "收起已归档" : "Hide archived" : zh ? `已归档 · ${past.length}` : `Archived · ${past.length}`}
          </button>
          {showPast && rows(past,zh ? "已归档" : "Archived")}
        </>}
        <section className="learn-section">
          <h2>{zh ? "换一天，还能独立做出来吗？" : "Could you solve it unaided on another day?"}</h2>
          {data.methods.map(m=><div key={m.playbookId} className="learn-method">
            <span>{method(m.playbookId)}</span>
            <meter min={0} max={Math.max(1,m.retests)} value={m.independent}
              aria-label={method(m.playbookId)} aria-valuetext={m.independent+" / "+m.retests} />
            <strong>{m.independent} / {m.retests}</strong>
          </div>)}
          <p>{!data.methods.length
            ? zh ? "还没有跨日复测。改天再做一次同一道题，就能看到上次用过的学法和这次的结果。" :
              "No later-day retries yet. Try the same question on another day to see the result beside the previous method."
            : zh ? "独立完成次数 / 跨日复测次数。只比较同一事项下的同一道题，结果归在上次学法下。自评数据无法说明因果。" :
              "Unaided solves / later-day retries. Only repeats of the same question and matter count toward the preceding method. Self-reports cannot establish causality."}</p>
        </section>
      </>}
  </div>;
}

function Practice({ topic, info, playbooks, readOnly, onSaved, onClose, onOpen }: {
  topic: MatterProfileItem; info?: LearningSnapshot["items"][string]; playbooks: MatterPlaybookItem[];
  readOnly: boolean; onSaved: Props["onUpdate"]; onClose: ()=>void; onOpen: ()=>void;
}) {
  const locale = useLocale();
  const zh = locale === "zh-CN";
  const [question, setQuestion] = useState(info?.question || topic.displayTitle);
  const [answer, setAnswer] = useState("");
  const [method, setMethod] = useState(info?.playbookId || topic.playbookId || "builtin:jit-drill");
  const [reflection, setReflection] = useState("");
  const [result, setResult] = useState<PracticeResult | null>(null);
  const [schedule, setSchedule] = useState(true);
  const [compare, setCompare] = useState(false);
  const [history, setHistory] = useState<PracticeEntry[] | null>(null);
  const [historyFailed, setHistoryFailed] = useState(false);
  const [peeked, setPeeked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [attemptId] = useState(()=>crypto.randomUUID());
  const current = playbooks.find(p=>p.id===method);
  const promoting = topic.statusGate === "proposed";
  const showHistory = async (beforeAnswer = false) => {
    setHistoryFailed(false);
    if (beforeAnswer) setPeeked(true);
    try { setHistory((await fetchPracticeHistory(topic.code)).history); }
    catch { setHistoryFailed(true); }
  };
  const save = async () => {
    if (!result || (peeked && result === "independent") || busy || !question.trim() || !answer.trim() || readOnly) return;
    setBusy(true);
    setError("");
    try {
      const res = await recordPractice(topic.code,{attemptId, question, answer, reflection,
        result, playbookId:method, scheduleReview:schedule});
      onSaved(res);
    } catch (e) { setError(matterError(e,locale)); }
    finally { setBusy(false); }
  };
  return <>
    <div className="mt-section-head">
      <button className="mt-btn mt-btn-quiet" disabled={busy} onClick={onClose}><ArrowLeft size={14}/>{zh ? "学习计划" : "Learning plan"}</button>
      <button className="mt-btn mt-btn-quiet" disabled={busy} onClick={onOpen}>{zh ? "查看原事项" : "Open matter"}<ArrowRight size={14}/></button>
    </div>
    <h1 className="mt-hero-title">{topic.displayTitle}</h1>
    <fieldset disabled={busy} className="learn-practice">
      <label>{zh ? "这次用哪种方法？" : "Practice method"}
        <select className="mt-field-input" value={method} onChange={e=>setMethod(e.target.value)}>
          {!current && <option value={method}>{method}</option>}
          {playbooks.map(p=><option key={p.id} value={p.id}>{p.title[locale]}</option>)}
        </select>
      </label>
      {current && <p>{current.summary[locale]}</p>}
      <label>{zh ? "要独立回答的问题" : "Question to answer unaided"}
        <textarea className="mt-field-input" rows={2} maxLength={500} value={question} readOnly={compare} onChange={e=>setQuestion(e.target.value)} />
      </label>
      <label>{zh ? "先写下你的解释、最小实验或卡住的那一步" : "Write your explanation, smallest experiment or sticking point"}
        <textarea className="mt-field-input" rows={4} value={answer} maxLength={4000} readOnly={compare} onChange={e=>setAnswer(e.target.value)}/>
      </label>
      {!compare ? <div className="learn-buttons">
        <button type="button" className="mt-btn mt-btn-primary" disabled={!question.trim() || !answer.trim()}
          onClick={()=>{setCompare(true); if(info?.count) void showHistory();}}>
          {zh ? "写好了，开始核对" : "Compare my attempt"} <ArrowRight size={14}/>
        </button>
        {!!info?.count && !history && <button className="mt-btn mt-btn-quiet" onClick={()=>void showHistory(true)}>
          {zh ? "只看练习历史" : "Read history"}
        </button>}
      </div> : <>
        <div className="learn-check">
          <strong>{zh ? "用反例检查你的解释" : "Try a counterexample"}</strong>
          <p>{topic.doneWhen || (zh ? "改变一个前提，结果会怎样？请用原始材料或亲手运行的结果核对。" :
            "Change one assumption. What happens? Check the source or run the smallest test yourself.")}</p>
        </div>
      </>}
      {peeked && <p>{zh ? "作答前已选择查看历史，本次不计为独立完成。" : "History was requested before the answer was final. This attempt cannot count as unaided."}</p>}
      {historyFailed && <button className="mt-btn" onClick={()=>void showHistory(!compare)}>{zh ? "历史读取失败，重试" : "Retry history"}</button>}
      {history && history.length>0 && <details className="learn-history" open>
        <summary>{zh ? "历史作答（最近 50 次以内）" : "Previous attempts (up to 50)"}</summary>
        {history.map(h=><article key={h.id}>
          <strong>{new Date(h.createdAt*1000).toLocaleDateString(locale)} · {gradeLabel(h.result,zh)} · {playbooks.find(p=>p.id===h.playbookId)?.title[locale] || h.playbookId}</strong>
          <p>{h.question}</p><p>{h.answer}</p>{h.reflection && <p>{h.reflection}</p>}
        </article>)}
      </details>}
      {compare && <>
        <fieldset className="learn-results">
          <legend>{zh ? "这次实际用了多少帮助？" : "How much help did you use?"}</legend>
          {grades.map(g=><label key={g}><input type="radio" name="result" value={g} disabled={peeked && g==="independent"} checked={result===g}
            onChange={()=>setResult(g)} />{gradeLabel(g,zh)}</label>)}
        </fieldset>
        <label>{zh ? "AI 做了哪一步？下次怎么验证？（可选）" : "What did AI do? How will you check next time? (optional)"}
          <textarea className="mt-field-input" rows={2} maxLength={1800} value={reflection} onChange={e=>setReflection(e.target.value)}/>
        </label>
        <label className="learn-schedule"><input type="checkbox" checked={schedule} onChange={e=>setSchedule(e.target.checked)}/>
          {zh ? "更新事项复习时间，首次安排在明天" : "Update review schedule, starting tomorrow"}
        </label>
        <p>{zh ? "作答只保存在本地，不写入事项结论或交接提示。" : "Answers stay local, outside matter decisions and handoffs."}</p>
        <div className="learn-buttons">
          <button className="mt-btn" onClick={()=>{
            if (info?.count) setPeeked(true);
            setResult(null);
            setCompare(false);
          }}>{zh ? "返回修改" : "Edit"}</button>
          <button type="button" className="mt-btn mt-btn-primary" disabled={!result || readOnly} onClick={()=>void save()}>
            {promoting ? zh ? "开始学习并保存记录" : "Start topic and save" : zh ? "保存练习" : "Save attempt"}
          </button>
        </div>
      </>}
      {error && <p role="alert">{error}</p>}
    </fieldset>
  </>;
}
