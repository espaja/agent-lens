import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type RefObject,
} from "react";
import {
  ArrowLeft,
  ArrowUp,
  ChevronDown,
  Clock3,
  Files,
  History,
  MessageSquareText,
  Plus,
  Search,
  Stethoscope,
  X,
} from "lucide-react";
import { useLocale } from "../../i18n/locale";
import { appendMockStateParam } from "../../api/client";
import { notifyRouteSettled } from "../../routeRegistry";
import { trackAction } from "../../utils/observability";
import type { Browse } from "./WorkbenchActions";
import { SessionChooser } from "./SessionChooser";
import { SessionAnswer } from "./SessionAnswer";
import {
  HealthAnswer,
  LatencyAnswer,
  LiveAnswer,
  MatterAnswer,
  ProjectAnswer,
  UsageAnswer,
} from "./OtherAnswers";
import { parseQuestion, type Question } from "./question";
import { concise, type SessionRef } from "./data";

// Keep only user input and query choices across views. Re-read results on return.
export type AskState = {
  draft: string;
  history: Step[];
  scope: SessionRef | null;
  contextChange: Partial<Question>;
};
type Props = {
  saved?: RefObject<AskState | null>;
  sessionId?: string | null;
  direct?: boolean;
  onBrowse?: Browse;
  onOpenSession?: (id?: string) => void;
  onExit?: () => void;
  context?: string;
};
type Step = { index: number; question: string; plan: Question; session: SessionRef | null };
const defaultQuestion = (zh: boolean) => (zh ? "这次会话做了什么？" : "What happened in this session?");
const ref = (id?: string | null): SessionRef | null => (id ? { id, title: "" } : null);

export function AskWorkspace({ saved, sessionId, direct, onExit, context, onBrowse, onOpenSession }: Props) {
  const locale = useLocale(),
    zh = locale === "zh-CN";
  const [initial] = useState(() => saved?.current);
  const nextStep = useRef((initial?.history.at(-1)?.index ?? 0) + 1);
  const [draft, write] = useState(initial?.draft ?? "");
  const [history, record] = useState<Step[]>(() => {
    if (initial)
      return initial.history.map((step, i) =>
        i === initial.history.length - 1
          ? { ...step, plan: { ...step.plan, ...initial.contextChange } }
          : step,
      );
    const question = defaultQuestion(zh);
    return direct ? [{ index: 0, question, plan: parseQuestion(question), session: ref(sessionId) }] : [];
  });
  const current = history.at(-1);
  const [scope, pin] = useState<SessionRef | null>(initial?.scope ?? ref(sessionId));
  const [picking, choose] = useState(false);
  const [contextChange, adjust] = useState<Partial<Question>>(initial?.contextChange ?? {});
  useLayoutEffect(() => {
    if (saved) saved.current = { draft, history, scope, contextChange };
  }, [saved, draft, history, scope, contextChange]);
  const box = useRef<HTMLTextAreaElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  const focus = useCallback(() => box.current?.focus({ preventScroll: true }), []);
  const clear = () => {
    write("");
    choose(false);
    adjust({});
    stage.current?.scrollTo({ top: 0 });
  };
  useEffect(() => {
    notifyRouteSettled();
    if (onExit) focus();
  }, [focus, onExit]);
  const changeScope = (value: SessionRef | null) => {
    pin(value);
    choose(false);
    adjust({});
    if (current) {
      const plan = { ...current.plan, sessionId: value?.id, choose: false };
      record((prev) => [...prev.slice(0, -1), { ...current, plan, session: value }]);
    }
    stage.current?.scrollTo({ top: 0 });
  };
  const submit = (text: string, session?: SessionRef) => {
    const question = text.trim();
    if (!question) return;
    const contextPlan = current ? { ...current.plan, ...contextChange } : undefined;
    const plan = parseQuestion(question, contextPlan);
    trackAction("ask_submit", plan.parts[0] || "unmatched");
    const bound = session ?? scope;
    const named = plan.sessionId && bound?.id.endsWith(":" + plan.sessionId) ? bound : ref(plan.sessionId);
    const chosen = plan.choose ? null : (named ?? bound);
    if (plan.parts.includes("session")) pin(chosen);
    clear();
    const index = nextStep.current++;
    record((prev) => {
      const steps = prev.slice(-11);
      if (current && contextPlan) steps[steps.length - 1] = { ...current, plan: contextPlan };
      return [...steps, { index, question, plan, session: chosen }];
    });
  };
  const back = () => {
    clear();
    record((prev) => prev.slice(0, -1));
    pin(history.at(-2)?.session ?? ref(sessionId));
    focus();
  };
  const fresh = () => {
    clear();
    record([]);
    if (onBrowse) pin(ref(sessionId));
    focus();
  };
  const key = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      submit(draft);
    }
    if (e.key === "ArrowUp" && !draft && current) {
      e.preventDefault();
      write(current.question);
    }
  };
  const suggestions = [
    [scope ? defaultQuestion(zh) : zh ? "回顾一次会话" : "Review a session", History],
    [zh ? "哪些调用报错了？" : "Which calls failed?", MessageSquareText],
    [zh ? "配置页加载慢在哪里？" : "Why is Config slow?", Clock3],
    [zh ? "哪些配置还没检查？" : "Which config checks were incomplete?", Stethoscope],
    [zh ? "最近 7 天哪个模型最费钱？" : "Which model cost the most in 7 days?", Files],
  ] as const;
  const list =
    context === "manage"
      ? [suggestions[3], suggestions[2], suggestions[0]]
      : scope
        ? [suggestions[0], suggestions[1], suggestions[4]]
        : [suggestions[0], suggestions[4], suggestions[3]];
  const plan = current?.plan;
  const followTip = plan?.parts.includes("session")
    ? zh
      ? "继续问，例如「只看失败的调用」"
      : "Follow up, e.g. “Only failed calls”"
    : plan?.parts.includes("usage")
      ? zh
        ? "继续问，例如「只看昨天」"
        : "Try “Only yesterday”"
      : plan?.parts.includes("checkup")
        ? zh
          ? "继续问，例如「哪些受保护？」"
          : "Try “Which are protected?”"
        : zh
          ? "继续提问…"
          : "Ask a follow-up…";
  const preferred =
    scope?.title ||
    (scope ? (zh ? "当前会话" : "Current session") + " · " + scope.id.split(":").at(-1)?.slice(0, 8) : "");
  const hasAnswer = !!current;
  const browse = !scope && !picking ? onBrowse : undefined;
  const openSession = browse && !draft.trim() ? onOpenSession : undefined;
  const label = hasAnswer ? (zh ? "继续追问" : "Ask a follow-up") : zh ? "问 Backread" : "Ask Backread";
  const answer = () => {
    if (!current || !plan) return null;
    if (plan.writeRequest)
      return (
        <p role="status">
          {zh
            ? "提问只查本机记录，不执行修改。可以先问「哪些配置需要核对？」或「哪些配置还没检查？」。"
            : "Questions are read-only. Ask which checks were incomplete or what needs attention."}
        </p>
      );
    if (!plan.parts.length)
      return (
        <div role="status">
          <p>
            {zh
              ? "没能确定要查哪份记录。可以把问题改成会话、用量、体检或项目相关的提问。"
              : "I couldn’t match that to a local record. Try a question about sessions, usage, checks or this project."}
          </p>
          <div className="ask-samples">
            {list.map(([q]) => (
              <button type="button" key={q} onClick={() => submit(q)}>
                {q}
              </button>
            ))}
          </div>
        </div>
      );
    return plan.parts.map((part) => {
      if (part === "session")
        return picking || !current.session ? (
          <div key="picker">
            {current.session && (
              <button type="button" className="ask-link" onClick={() => choose(false)}>
                <ArrowLeft size={14} />
                {zh ? "保留原会话" : "Keep current session"}
              </button>
            )}
            <SessionChooser expanded onChoose={changeScope} />
          </div>
        ) : (
          <SessionAnswer
            key={current.index}
            session={current.session}
            plan={plan}
            choose={() => choose(true)}
            adjust={adjust}
            follow={submit}
          />
        );
      const id = part + current.index;
      if (part === "usage") return <UsageAnswer key={id} plan={plan} adjust={adjust} />;
      if (part === "latency") return <LatencyAnswer key={id} />;
      if (part === "checkup") return <HealthAnswer key={id} plan={plan} />;
      if (part === "project") return <ProjectAnswer key={id} plan={plan} />;
      if (part === "live") return <LiveAnswer key={id} />;
      if (part === "decisions") {
        return (
          <section key={id} className="ask-decision">
            <p>
              {zh
                ? "需要从记录里核对历史决定。按项目名查会话原文，或在事项里查看归档结论。"
                : "To verify a past decision, search conversations by project or check the outcome of an archived matter."}
            </p>
            <a href={appendMockStateParam("/sessions?lang=" + locale)}>
              {zh ? "查会话原文" : "Search conversations"}
            </a>
            <a href={appendMockStateParam("/matters?lang=" + locale)}>{zh ? "查看事项" : "Browse matters"}</a>
          </section>
        );
      }
      return <MatterAnswer key={id} practice={/复习|待学|practice|review due/i.test(current.question)} />;
    });
  };
  return (
    <div className="ask-workspace br-overview" ref={stage} data-slot="ask-workspace" data-answer={hasAnswer}>
      <div className="ask-page">
        <div className="ask-top">
          {onExit && (
            <button type="button" className="ask-link" onClick={onExit}>
              <X size={15} />
              {zh ? "回到原页" : "Return to page"}
            </button>
          )}
          {hasAnswer && (
            <>
              {history.length > 1 && (
                <button className="ask-link" type="button" onClick={back}>
                  <ArrowLeft size={15} />
                  {zh ? "上一个问题" : "Previous question"}
                </button>
              )}
              <button className="ask-link ask-new" type="button" onClick={fresh}>
                <Plus size={15} />
                {zh ? "新问题" : "New question"}
              </button>
            </>
          )}
        </div>
        {!hasAnswer && (onExit || scope) && <h1>{zh ? "想查什么？" : "What would you like to look up?"}</h1>}
        {hasAnswer && (
          <h1 className="ask-question-title" aria-live="polite">
            {current.index === 0 ? (zh ? "运行详情" : "Run details") : current.question}
          </h1>
        )}
        <form
          className="ask-form"
          data-bound={(!!scope && !hasAnswer) || undefined}
          onSubmit={(e) => {
            e.preventDefault();
            submit(draft);
          }}
        >
          {!scope && !hasAnswer && <Search size={19} aria-hidden="true" />}
          <textarea
            ref={box}
            rows={1}
            maxLength={800}
            aria-label={label}
            value={draft}
            onKeyDown={key}
            onChange={(e) => write(e.target.value)}
            placeholder={
              hasAnswer
                ? followTip
                : zh
                  ? "查会话、报错、用量或配置…"
                  : "Find a session, error, usage or setting…"
            }
          />
          <div className="ask-between">
            {scope && !hasAnswer ? (
              <button type="button" className="ask-link ask-bound" onClick={() => choose(!picking)}>
                <MessageSquareText size={14} />
                {concise(preferred || "", 42)} <ChevronDown size={14} />
              </button>
            ) : null}
            <button
              aria-label={zh ? "提问" : "Submit question"}
              className="ask-send"
              type="submit"
              disabled={!draft.trim()}
            >
              <ArrowUp size={19} />
            </button>
          </div>
        </form>
        {current ? (
          <div className="ask-results">{answer()}</div>
        ) : (
          <>
            {!browse && (
              <div className="ask-samples">
                {list.map(([q, Icon]) => (
                  <button type="button" key={q} onClick={() => submit(q)}>
                    <Icon size={15} />
                    {q}
                  </button>
                ))}
              </div>
            )}
            {picking && scope && (
              <button type="button" className="ask-link" onClick={() => changeScope(null)}>
                {zh ? "取消会话关联" : "Clear session"}
              </button>
            )}
            <SessionChooser
              expanded={picking}
              onBrowse={browse}
              onChoose={(s) => {
                if (picking) changeScope(s);
                else if (openSession) openSession(s.id);
                else submit(draft || defaultQuestion(zh), s);
              }}
            />
          </>
        )}
      </div>
    </div>
  );
}
