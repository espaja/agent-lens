import { useEffect, useRef, useState } from "react";
import { appendMockStateParam } from "../../api/client";
import {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  isAbortLikeError,
  recordApiError,
} from "../../utils/observability";
import type {
  RunReceipts,
  RunUsageRow,
  SessionDetailResponse,
  SessionTurn,
  ToolUsageItem,
} from "../../types/lens";

export interface SessionRef {
  id: string;
  title: string;
  sourceApp?: string;
  workspaceLabel?: string;
  lastModifiedIso?: string;
}
export interface EventRecord {
  id: number;
  turn: number | null;
  name: string;
  at?: number;
  ms?: number;
  parent?: number;
  result?: string;
  program?: string;
  files?: string[];
  fileCount?: number;
  code?: number;
  resources?: RunUsageRow[];
  resourcesLimited?: boolean;
  proof?: "exit" | "full" | "output";
}
export interface AnswerTurn extends SessionTurn {
  reported?: string;
  progress?: string;
}
export interface SessionData extends SessionRef, RunReceipts {
  compactions?: { count: number; times: number[]; partial: boolean };
  durationSec?: number;
  runWindow?: SessionDetailResponse["runWindow"];
  turns: AnswerTurn[];
  runUsage?: RunUsageRow[];
  toolUsage?: ToolUsageItem[];
  records?: EventRecord[];
  editRecords?: Pick<EventRecord, "turn" | "result" | "fileCount" | "files">[];
  recordRevisions?: Record<string, string | null>;
  recordsLimited?: boolean;
  skillDescriptions?: Record<string, string>;
  measuredTokens?: {
    input_tokens?: number;
    cached_input_tokens?: number;
    output_tokens?: number;
    total_tokens: number;
  } | null;
  evidencePartial?: boolean;
  evidenceLimitMiB?: number;
}
export type QueryState<T> = { value?: T; error?: boolean; retry: () => void };

export async function read<T>(path: string, signal: AbortSignal): Promise<T> {
  const url = appendMockStateParam("/api/" + path);
  const startedAt = typeof performance !== "undefined" ? performance.now() : 0;
  const corr = buildCorrelationHeaders({ Accept: "application/json" });
  let result: Response;
  try {
    result = await fetch(url, { signal, cache: "no-store", headers: corr.headers });
  } catch (err) {
    if (!isAbortLikeError(err)) {
      const elapsedMs = typeof performance !== "undefined" ? performance.now() - startedAt : 0;
      recordApiError({
        url,
        status: 0,
        code: "network_error",
        durationMs: elapsedMs,
        requestId: corr.requestId,
        traceId: corr.traceId,
      });
    }
    throw err;
  }
  const elapsedMs = typeof performance !== "undefined" ? performance.now() - startedAt : 0;
  const resolvedCorr = extractResponseCorrelation(result, corr);
  if (!result.ok) {
    recordApiError({
      url,
      status: result.status,
      code: "http_error",
      durationMs: elapsedMs,
      requestId: resolvedCorr.requestId,
      traceId: resolvedCorr.traceId,
    });
    throw new Error("Read unavailable");
  }
  const body = await result.json();
  if (!body || body.ok === false) {
    recordApiError({
      url,
      status: result.status,
      code: typeof body?.error === "string" ? body.error : "read_failed",
      durationMs: elapsedMs,
      requestId: resolvedCorr.requestId,
      traceId: resolvedCorr.traceId,
    });
    throw new Error("Read failed");
  }
  return body;
}

// A new scope clears the old answer immediately. An update to that same
// scope can refresh the data without unmounting the reader's selection.
export function useAnswer<T>(
  key: string | null,
  get: (signal: AbortSignal) => Promise<T>,
  update?: string,
): QueryState<T> {
  const [revision, setRevision] = useState(0);
  const [result, setResult] = useState<{ key: string; value?: T; error?: boolean }>();
  const active = key === null ? null : JSON.stringify([key, revision]);
  const load = useRef(get);
  load.current = get;
  useEffect(() => {
    if (!active) {
      setResult(undefined);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    const start = load.current;
    const timeout = window.setTimeout(() => {
      controller.abort();
      setResult({ key: active, error: true });
    }, 30000);
    void Promise.resolve().then(async () => {
      if (signal.aborted) return;
      try {
        const value = await start(signal);
        if (!signal.aborted) setResult({ key: active, value });
      } catch {
        if (!signal.aborted) setResult({ key: active, error: true });
      } finally {
        window.clearTimeout(timeout);
      }
    });
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [active, update]);
  return { ...((result?.key === active && result) || {}), retry: () => setRevision((n) => n + 1) };
}

export function concise(text: string, max = 150) {
  const message = text.includes("## My request:") ? text.split("## My request:").at(-1)! : text;
  const plain = message
    .slice(0, 2600)
    .replace(/&#(?:x20|32);/gi, " ")
    .replace(/&amp;/g, "&")
    .replace(/!?\[([^\]\n]{1,180})\]\([^)]{1,960}\)/g, "$1")
    .replace(/(?:^|\s)#{1,6}\s/g, " ")
    .replace(/[\x60*]/g, "")
    .replace(/\s+/g, " ")
    .trim();
  if (plain.length <= max) return plain;
  const cut = plain.slice(0, max);
  const end = Math.max(cut.lastIndexOf("。"), cut.lastIndexOf(". "));
  return end > max / 2 ? cut.slice(0, end + 1) : cut + "…";
}
export function timeAt(stamp: string | number | undefined, date = false) {
  if (stamp === undefined || stamp === "") return "—";
  const d = new Date(stamp);
  if (!Number.isFinite(+d)) return "—";
  const time = d.toTimeString().slice(0, date ? 5 : 8);
  return date ? `${d.getMonth() + 1}/${d.getDate()} ${time}` : time;
}
export function count(items?: ToolUsageItem[]) {
  return items?.reduce((sum, row) => sum + row.count, 0) ?? 0;
}
export function isIssue(r: EventRecord) {
  return (
    (typeof r.code === "number" && r.code !== 0) ||
    ["error", "timeout", "permission", "failed", "request_failed", "declined"].includes(r.result ?? "")
  );
}

// Preserve the speaker's wording. A short status line is useful only if
// it says what changed, and bare Markdown links add no evidence here.
export function headline(text: string) {
  const line = text
    .replace(/!?\[[^\]\n]{1,120}\]\([^)\n]{1,720}\)/g, " ")
    .replace(/^[^。.!?]{1,18}[。.!?]\s+#{1,4}\s*(?:\d+[.)]\s*)?/, "")
    .replace(/\s*[-·]\s+(?=[^a-zA-Z])/, " · ");
  const short = concise(line, 116);
  const end = short.match(/^(.{15,94}?(?:。|\.\s|！|!\s))/u);
  return end ? end[1].trim() : short;
}

export function resourceCount(record: EventRecord, resource: RunUsageRow) {
  return (
    record.resources?.reduce(
      (n, r) =>
        n +
        (r.kind === resource.kind && r.name === resource.name && r.evidence === resource.evidence
          ? r.count
          : 0),
      0,
    ) ?? 0
  );
}
export function matchesResource(record: EventRecord, resource: RunUsageRow) {
  return resourceCount(record, resource) > 0;
}

export async function readRun(id: string, signal: AbortSignal, view?: "review" | number) {
  const params = new URLSearchParams({ id });
  if (view !== undefined) {
    params.set("view", "review");
    params.set("records", view === "review" ? "summary" : String(view));
  }
  const data = await read<SessionData>("answers/session?" + params, signal);
  if (data.id !== id) throw Error("Session mismatch");
  return data;
}

// The event name remains visible in the expanded record and in filter options.
export function actionName(name: string, zh: boolean) {
  const actions: Record<string, [string, string]> = {
    exec: ["封装调用", "Wrapper"],
    exec_command: ["运行命令", "Run command"],
    write_stdin: ["进程交互", "Process interaction"],
    apply_patch: ["修改文件", "Edit files"],
    view_image: ["查看图片", "View image"],
    web__run: ["网页查询", "Web lookup"],
    spawn_agent: ["启动子代理", "Start agent"],
    wait_agent: ["等待子代理", "Wait for agent"],
    list_agents: ["查看子代理", "List agents"],
    send_message: ["发送消息", "Send message"],
    read_file: ["读取文件", "Read file"],
    shell_command: ["运行命令", "Run command"],
  };
  const words = actions[name];
  if (Array.isArray(words)) return words[zh ? 0 : 1];
  if (name.startsWith("mcp__")) {
    const [, server, ...tool] = name.split("__");
    if (server && tool.length) return server + " · " + tool.join("__");
  }
  return name;
}
