import { useEffect, useRef, useState } from "react";
import { ArrowRight, ChevronDown, Code2, Copy, FileText, RefreshCw, Search, X } from "lucide-react";
import { appendMockStateParam } from "../../api/client";
import {
  changed,
  fileState,
  handoff,
  type Project,
  type ProjectTopic,
  type SourceFile,
} from "./projectEvidence";

type Props = { zh: boolean; impact: boolean; enabled: boolean; onReview: () => void };
type Result = Project | { available: false; reason?: string; mockOnly?: boolean };

const links: Record<string, string> = {
  Learning: "/matters?view=learning",
  Intake: "/matters?view=intake",
  Checkup: "/manage?view=checkup",
  Config: "/manage",
  Replay: "/matters?replay=1",
  Sessions: "/sessions",
  Attention: "/?view=activity",
  Recent: "/?view=recent",
  Usage: "/?view=usage",
  Matters: "/matters",
};
const label = (topic: ProjectTopic, zh: boolean) =>
  zh
    ? (
        { Learning: "学习计划", Intake: "借鉴评估", Sessions: "会话时间轴", Checkup: "项目体检" } as Record<
          string,
          string
        >
      )[topic.id] || topic.label
    : (
        {
          Project: "How it fits together",
          Intake: "Review practices",
          Recent: "Recent work",
          Runtime: "Server status",
        } as Record<string, string>
      )[topic.id] || topic.label;

// Fetch on disclosure only. An evidence refresh must see edits made since the last preview.
function SourceExcerpt({
  path,
  line,
  symbol,
  zh,
}: {
  path: string;
  line: number;
  symbol?: string | null;
  zh: boolean;
}) {
  const [lines, setLines] = useState<string[] | null>(null);
  const [failed, fail] = useState(false);
  useEffect(() => {
    const request = new AbortController();
    const params = new URLSearchParams({ path, lines: "15", startLine: String(line) });
    void fetch(appendMockStateParam(`/api/preview?${params}`), { cache: "no-store", signal: request.signal })
      .then(async (r) => {
        if (!r.ok) throw Error();
        const data = await r.json();
        if (!data.ok || data.startLine !== line || typeof data.content !== "string") throw Error();
        const excerpt = data.content.split("\n");
        if (symbol && !excerpt[0].split(/[^A-Za-z0-9_]+/).includes(symbol)) throw Error();
        if (!request.signal.aborted) setLines(excerpt);
      })
      .catch(() => {
        if (!request.signal.aborted) fail(true);
      });
    return () => request.abort();
  }, [line, path, symbol]);
  if (failed)
    return (
      <p role="alert">
        {zh ? "当前无法核对这段源码，请刷新项目。" : "Cannot verify the source. Refresh the project."}
      </p>
    );
  if (!lines) return <p role="status">{zh ? "正在读取源码…" : "Reading source…"}</p>;
  return (
    <pre tabIndex={0} className="inspect-code" aria-label={zh ? "源码片段" : "Source excerpt"}>
      {lines.map((text, i) => (
        <code key={line + i}>
          <span aria-hidden="true">{line + i}</span>
          {text}
          {"\n"}
        </code>
      ))}
    </pre>
  );
}

function Source({
  file,
  root,
  zh,
  open,
  toggle,
  compact,
}: {
  compact?: boolean;
  file: SourceFile;
  root: string;
  zh: boolean;
  open: boolean;
  toggle: () => void;
}) {
  return (
    <div className="inspect-source" data-compact={compact}>
      <button type="button" title={file.name} onClick={toggle} disabled={!file.present} aria-expanded={open}>
        {file.test ? <FileText size={15} /> : <Code2 size={15} />}
        {compact && <span>{zh ? "源码" : "Code"}</span>}
        {!compact && file.role && <span className="inspect-role">{file.role}</span>}
        {!compact && (
          <span className="inspect-filename">
            {file.name.split("/").at(-1)}
            {file.line && <small> · L{file.line}</small>}
          </span>
        )}
        {!compact && (
          <span className="inspect-condition" data-changed={!!file.change}>
            {fileState(file, zh)}
          </span>
        )}
        <ChevronDown size={14} />
      </button>
      {open && file.present && (
        <div>
          <code>
            {file.name}
            {file.symbol && ` · ${file.symbol}`}
          </code>
          <SourceExcerpt
            path={`${root}/${file.name}`}
            line={file.line || 1}
            symbol={file.line ? file.symbol : null}
            zh={zh}
          />
        </div>
      )}
    </div>
  );
}

function Answer({
  topic,
  data,
  zh,
  impact,
  onInspectLive,
  openFile,
  expand,
  more,
  showMore,
  related,
  onRelated,
  onReview,
}: {
  data: Project;
  onReview: () => void;
  openFile: string;
  expand: (name: string) => void;
  more: boolean;
  showMore: (next: boolean) => void;
  related: ProjectTopic[];
  onRelated: (id: string) => void;
  topic: ProjectTopic;
  zh: boolean;
  impact: boolean;
  onInspectLive: () => void;
}) {
  const [copy, setCopy] = useState<"ok" | "manual" | null>(null);
  const home = !impact && data.backread && topic.id === "Project";
  const root = data.root;
  const route = data.backread && Object.hasOwn(links, topic.id) ? links[topic.id] : undefined;
  const text = handoff(topic, zh);
  const touched = changed(topic);
  const files = impact && !more ? touched : topic.files;
  const allMissing = !topic.files.some((f) => f.present);
  const lang = zh ? "zh-CN" : "en";
  return (
    <article className="inspect-answer">
      <div className="inspect-title">
        <h2>{label(topic, zh)}</h2>
        {route && (
          <a
            className="inspect-open"
            href={appendMockStateParam(route + (route.includes("?") ? "&" : "?") + "lang=" + lang)}
          >
            {zh ? "打开功能" : "Open feature"}
            <ArrowRight size={14} />
          </a>
        )}
        {topic.id === "Runtime" && (
          <button type="button" className="inspect-open" onClick={onInspectLive}>
            {zh ? "检查服务" : "Inspect server"}
            <ArrowRight size={14} />
          </button>
        )}
      </div>
      {allMissing && (
        <p role="status">
          {zh ? "未找到对应文件，以下仅为文档记录。" : "Sources missing. Only documentation is available."}
        </p>
      )}
      <p className="inspect-decision">{topic.decision}</p>
      {home ? (
        <div className="inspect-context">
          {data.changeCount !== null && data.changeCount > 0 && (
            <button type="button" className="inspect-open" onClick={onReview}>
              {zh
                ? "复核当前 " + data.changeCount + " 个文件的改动"
                : "Review " + data.changeCount + (data.changeCount === 1 ? " changed file" : " changed files")}{" "}
              <ArrowRight size={14} />
            </button>
          )}
          <button type="button" className="inspect-open" onClick={onInspectLive}>
            {zh ? "查看服务在做什么" : "See what the server is doing"} <ArrowRight size={14} />
          </button>
        </div>
      ) : (
        <section className="inspect-proof">
          <h3>
            {impact
              ? zh
                ? "改动后怎么验证"
                : "Check after editing"
              : zh
                ? "怎样确认它能用"
                : "How to verify it"}
          </h3>
          <p>{topic.check}</p>
          {topic.pitfall && (
            <>
              <h3>{zh ? "容易踩的坑" : "Watch out for"}</h3>
              <p>{topic.pitfall}</p>
            </>
          )}
        </section>
      )}
      <div className="inspect-files">
        <h3>
          {impact && !more
            ? zh
              ? "有改动的文件"
              : "Changed files"
            : zh
              ? "各部分怎样工作"
              : "How the pieces work"}
        </h3>
        {files.map((f) => {
          const route =
            home &&
            (
              {
                Overview: [zh ? "工作台" : "Overview", "/"],
                ConversationArchive: [zh ? "会话" : "Sessions", "/sessions"],
                MattersView: [zh ? "事项" : "Matters", "/matters"],
                ManageView: [zh ? "配置" : "Config", "/manage"],
                LensHTTPServer: [zh ? "运行实况" : "Live activity", "/guide?view=runtime"],
              } as Record<string, string[]>
            )[f.symbol || ""];
          return (
            <div className={route ? "inspect-entry" : undefined} key={f.name}>
              {route && (
                <a
                  className="inspect-route"
                  href={appendMockStateParam(
                    route[1] + (route[1].includes("?") ? "&" : "?") + "lang=" + lang,
                  )}
                >
                  <strong>{route[0]}</strong>
                  <span>{f.role}</span>
                  <ArrowRight size={14} />
                </a>
              )}
              <Source
                file={f}
                root={root}
                zh={zh}
                compact={!!route}
                open={openFile === f.name}
                toggle={() => expand(openFile === f.name ? "" : f.name)}
              />
            </div>
          );
        })}
        {impact && touched.length < topic.files.length && (
          <button type="button" className="inspect-open" onClick={() => showMore(!more)}>
            {more ? (zh ? "只看改动" : "Only changes") : zh ? "查看完整实现" : "All related files"}
          </button>
        )}
      </div>
      {!home && related.length > 0 && (
        <div className="inspect-related">
          <span>
            {impact
              ? zh
                ? "同一改动也涉及"
                : "Also touched by these edits"
              : zh
                ? "共用文件的功能"
                : "Features sharing these files"}
          </span>
          {related.map((row) => (
            <button key={row.id} className="inspect-open" type="button" onClick={() => onRelated(row.id)}>
              {label(row, zh)} <ArrowRight size={12} />
            </button>
          ))}
        </div>
      )}
      {home && <p className="inspect-home-note">{topic.pitfall}</p>}
      <div className="inspect-actions">
        <span>{zh ? "文档出处" : "Documentation"} · <code>{topic.source}</code></span>
        {!home && (
          <button
            type="button"
            className="wb-btn-ghost"
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(text);
                setCopy("ok");
              } catch {
                setCopy("manual");
              }
            }}
          >
            <Copy size={13} />
            {copy === "ok" ? (zh ? "已复制" : "Copied") : zh ? "复制核对清单" : "Copy checklist"}
          </button>
        )}
      </div>
      {copy === "manual" && (
        <textarea
          readOnly
          aria-label={zh ? "核对清单" : "Checklist"}
          value={text}
          onFocus={(e) => e.target.select()}
        />
      )}
    </article>
  );
}

function Uncovered({ data, zh }: { data: Project; zh: boolean }) {
  const [group, setGroup] = useState("");
  const areas = Object.entries(data.uncovered || {});
  const unlinked = (data.unlinked ?? []).filter((f) => f.area === group);
  if (!areas.length || !data.changeCount || data.matchedCount == null) return null;
  const name: Record<string, string> = zh
    ? {
        code: "代码",
        docs: "文档",
        ui: "界面",
        other: "其他",
        tests: "测试",
        interface: "接口",
        build: "构建",
      }
    : {
        code: "Code",
        docs: "Docs",
        ui: "UI",
        other: "Other",
        tests: "Tests",
        interface: "Interfaces",
        build: "Build",
      };
  const n = data.changeCount - data.matchedCount;
  return (
    <details className="inspect-uncovered">
      <summary>
        {zh
          ? "还有 " + n + " 个文件未关联，涉及哪些部分？"
          : "Which areas contain the " + n + " unlinked files?"}
      </summary>
      {areas.map(([key, value]) => (
        <button
          type="button"
          key={key}
          aria-expanded={group === key}
          onClick={() => setGroup((prev) => (prev === key ? "" : key))}
        >
          <span>{name[key] || key}</span>
          <i aria-hidden="true">
            <i style={{ width: (value / n) * 100 + "%" }} />
          </i>
          <span>{value}</span>
        </button>
      ))}
      {group && (
        <div className="inspect-track-list">
          {unlinked.map((row) => (
            <code key={row.name}>{row.name}</code>
          ))}
          {data.uncovered[group] > unlinked.length && (
            <small>
              {zh
                ? "还有 " +
                  (data.uncovered[group] - unlinked.length) +
                  " 个文件只计入总数。仅列出已跟踪且可展示的源码和文档。"
                : data.uncovered[group] -
                  unlinked.length +
                  " names omitted. Only tracked, displayable source and documentation paths are listed."}
            </small>
          )}
        </div>
      )}
      {!group && <p>{zh ? "选一类查看可显示的文件名。" : "Select a category to see available paths."}</p>}
    </details>
  );
}

export function ProjectAnswers({
  zh,
  impact,
  enabled,
  onInspectLive,
  onReview,
}: Props & { onInspectLive: () => void }) {
  const [draft, setDraft] = useState("");
  const [query, submit] = useState("");
  const topicFromUrl = () => new URLSearchParams(window.location.search).get("topic") ?? "";
  const [feature, pickFeature] = useState(() => (impact ? "" : topicFromUrl()));
  const [review, pickReview] = useState(() => (impact ? topicFromUrl() : ""));
  const [file, expand] = useState("");
  const [more, showMore] = useState(false);
  const choices = useRef<HTMLDivElement>(null);
  const picker = useRef<HTMLSelectElement>(null);
  const picked = impact ? review : feature;
  const pick = (id: string) => {
    if (impact) pickReview(id);
    else pickFeature(id);
    expand("");
    showMore(false);
  };
  const [version, refresh] = useState(0);
  const [response, setResponse] = useState<{ key: string; data: Result } | null>(null);
  const activeQuery = impact ? "" : query;
  const key = JSON.stringify([zh, impact, activeQuery, version]);
  const data = response?.key === key ? response.data : null;
  const search = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const params = new URLSearchParams({
      view: "project",
      lang: zh ? "zh-CN" : "en",
      q: activeQuery,
      impact: impact ? "1" : "0",
    });
    void fetch(appendMockStateParam(`/api/architecture?${params}`), {
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (result) => {
        if (!result.ok) throw Error();
        const model: Result = await result.json();
        if (!controller.signal.aborted) setResponse({ key, data: model });
      })
      .catch(() => {
        if (!controller.signal.aborted) setResponse({ key, data: { available: false, reason: "offline" } });
      });
    return () => controller.abort();
  }, [enabled, key, zh, impact, activeQuery]);
  const rows = data?.available
    ? impact
      ? data.topics.filter((e) => changed(e).length).sort((a, b) => changed(b).length - changed(a).length)
      : data.topics
    : [];
  const selected = rows.find((row) => row.id === picked) || rows[0];
  // A link can reveal a built-in topic. Keep searches and local filenames out of history.
  const builtIn = data?.available && data.backread;
  useEffect(() => {
    if (!enabled || !builtIn) return;
    const url = new URL(window.location.href);
    const id = selected?.id;
    if (id && (Object.hasOwn(links, id) || id === "Workflow" || id === "Runtime")) {
      url.searchParams.set("topic", id);
    } else {
      url.searchParams.delete("topic");
    }
    if (url.href !== window.location.href) window.history.replaceState(window.history.state, "", url);
  }, [enabled, builtIn, selected?.id, impact, zh]);
  const neighbors = new Set(
    (selected ? (impact ? changed(selected) : selected.files) : []).flatMap((f) => f.related || []),
  );
  const related = rows.filter((row) => neighbors.has(row.id));
  const chooseQuery = (value: string) => {
    setDraft(value);
    submit(value.trim());
    pick("");
  };
  if (!enabled) return null;
  return (
    <div className="inspect-wrap">
      <div className="inspect-tools">
        {!impact ? (
          <form
            className="inspect-search"
            role="search"
            onSubmit={(e) => {
              e.preventDefault();
              chooseQuery(draft);
            }}
          >
            <Search size={17} />
            <input
              ref={search}
              maxLength={160}
              type="text"
              value={draft}
              onChange={(e) => (e.target.value ? setDraft(e.target.value) : chooseQuery(""))}
              aria-label={zh ? "查找已有实现" : "Find an implementation"}
              placeholder={zh ? "查功能、文件名或函数名" : "Find a feature, file or function"}
            />
            {(draft || query) && (
              <button
                type="button"
                aria-label={zh ? "清除" : "Clear"}
                onClick={() => {
                  chooseQuery("");
                  search.current?.focus();
                }}
              >
                <X size={15} />
              </button>
            )}
            <button type="submit">
              {zh ? "查找" : "Find"}
              <ArrowRight size={14} />
            </button>
          </form>
        ) : (
          <h2>{zh ? "这次改动需要复核什么？" : "What should I recheck?"}</h2>
        )}
        <button
          className="inspect-refresh"
          type="button"
          onClick={() => refresh((v) => v + 1)}
          aria-label={zh ? "重新读取工作区" : "Refresh checkout"}
          title={zh ? "重新读取工作区" : "Refresh checkout"}
        >
          <RefreshCw size={15} />
        </button>
      </div>
      {!data ? (
        <p role="status">{zh ? "正在核对项目记录…" : "Checking project notes…"}</p>
      ) : !data.available ? (
        <p role="status">
          {data.mockOnly
            ? zh
              ? "示例模式未读取本机仓库。"
              : "Sample mode does not read a local checkout."
            : zh
              ? "无法读取服务绑定的仓库。可以重试，或切到运行实况。"
              : "Cannot read the bound checkout. Retry or inspect live activity."}
        </p>
      ) : (
        <>
          <p className="inspect-summary" role="status">
            <b>{data.name}</b> ·{" "}
            {impact
              ? data.changeCount === null
                ? zh
                  ? "无法读取改动。"
                  : "Change list unavailable."
                : zh
                  ? `${data.changeCount} 个文件有改动，${data.matchedCount} 个能对应到已有记录。${data.changeCount !== data.matchedCount ? "其他文件仍需另查。" : ""}`
                  : `${data.matchedCount} of ${data.changeCount} changed files are linked to notes. Check uncovered files separately.`
              : query
                ? zh
                  ? `“${query}” 匹配 ${rows.length} 个主题`
                  : `${rows.length} topics match “${query}”`
                : zh
                  ? `已记录 ${data.count} 个主题。选一个查看决定和代码。`
                  : `${data.count} documented topics. Select one to inspect the current code.`}
          </p>
          {impact && <Uncovered data={data} zh={zh} />}
          {!selected ? (
            <div className="inspect-none">
              <strong>
                {!data.count
                  ? zh
                    ? "项目还没有决定记录"
                    : "No project notes yet"
                  : impact
                    ? zh
                      ? "改动未匹配到已记录的文件"
                      : "No changed files matched"
                    : zh
                      ? "没有匹配的决定"
                      : "No matching decision"}
              </strong>
              <p>
                {!data.count
                  ? zh
                    ? "可在 docs/decisions.md 维护项目决定、关联文件和反例。"
                    : "Document decisions, files and counterexamples in docs/decisions.md."
                  : zh
                    ? "记录没有覆盖全部代码。请核对现有实现，再决定是否需要新增。"
                    : "Notes cover only part of the project. Check the code before adding a feature."}
              </p>
              {query && !impact && (
                <button className="wb-btn-ghost" onClick={() => chooseQuery("")}>
                  {zh ? "显示全部主题" : "Show all topics"}
                </button>
              )}
            </div>
          ) : (
            <div className="inspect-split">
              <select
                ref={picker}
                className="inspect-picker"
                aria-label={zh ? "选择主题" : "Choose a topic"}
                value={selected.id}
                onChange={(e) => pick(e.target.value)}
              >
                {rows.map((row) => (
                  <option value={row.id} key={row.id}>
                    {label(row, zh)}
                    {impact ? " · " + changed(row).length : ""}
                  </option>
                ))}
              </select>
              <div
                ref={choices}
                className="inspect-choices"
                role="group"
                aria-label={zh ? "相关功能" : "Related features"}
              >
                {rows.map((row) => (
                  <button
                    key={row.id}
                    type="button"
                    aria-pressed={row.id === selected.id}
                    onClick={() => pick(row.id)}
                  >
                    {label(row, zh)}
                    {impact && <span>{changed(row).length}</span>}
                  </button>
                ))}
              </div>
              <Answer
                key={`${selected.id}-${version}`}
                topic={selected}
                data={data}
                onReview={onReview}
                zh={zh}
                impact={impact}
                onInspectLive={onInspectLive}
                openFile={file}
                expand={expand}
                more={more}
                showMore={showMore}
                related={related}
                onRelated={(id) => {
                  pick(id);
                  window.requestAnimationFrame(() => {
                    const title = choices.current?.querySelector<HTMLElement>("[aria-pressed=true]");
                    (title?.offsetWidth ? title : picker.current)?.focus({ preventScroll: true });
                    choices.current?.parentElement?.scrollIntoView({ block: "start" });
                  });
                }}
              />
            </div>
          )}
        </>
      )}
    </div>
  );
}
