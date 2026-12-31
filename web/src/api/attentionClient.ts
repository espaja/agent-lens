import type {
  AttentionProjectionResponse,
  BridgeCapabilitiesResponse,
  BridgeSnapshotResponse,
  ClearedRequest,
  Intervention,
  ObserverHealthResponse,
  ObserverInstallResponse,
  ObserverStatusResponse,
  ObserverUninstallResponse,
  PostmortemDraftResponse,
} from "../types/attention";
import { appendMockStateParam, createJsonHttpClient, parseErrorFields, readUrlMockState } from "./client";
import {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  isAbortLikeError,
  recordApiError,
} from "../utils/observability";

export class AttentionApiError extends Error {
  status: number;
  code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "AttentionApiError";
    this.status = status;
    this.code = code;
  }
}

const http = createJsonHttpClient({
  strictJson: true,
  buildError: (status, parsed) => {
    const { code, serverMessage } = parseErrorFields(parsed);
    return new AttentionApiError(serverMessage || code || `Request failed (HTTP ${status})`, status, code);
  },
  buildParseError: (status, msg) => new AttentionApiError(`Invalid JSON: ${msg}`, status, "invalid_json"),
});

function withMock(base: string, mockState?: string | null): string {
  const active = mockState === undefined ? readUrlMockState() : mockState;
  return appendMockStateParam(base, active);
}

/** Direct uncached fetch for transient/sensitive payloads so nothing enters application caches. */
async function fetchUncachedJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const startedAt = typeof performance !== "undefined" ? performance.now() : 0;
  const corr = buildCorrelationHeaders({ Accept: "application/json" });
  let res: Response;
  try {
    res = await fetch(url, {
      method: "GET",
      cache: "no-store",
      headers: corr.headers,
      signal,
    });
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
  const resolvedCorr = extractResponseCorrelation(res, corr);
  let parsed: unknown = null;
  try {
    parsed = await res.json();
  } catch (err) {
    recordApiError({
      url,
      status: res.status,
      code: res.ok ? "invalid_json" : "http_error",
      durationMs: elapsedMs,
      requestId: resolvedCorr.requestId,
      traceId: resolvedCorr.traceId,
    });
    if (!res.ok) {
      throw new AttentionApiError(`Request failed (HTTP ${res.status})`, res.status);
    }
    throw new AttentionApiError(
      `Invalid JSON: ${err instanceof Error ? err.message : String(err)}`,
      res.status,
      "invalid_json",
    );
  }
  if (!res.ok) {
    const { code, serverMessage } = parseErrorFields(parsed);
    recordApiError({
      url,
      status: res.status,
      code,
      durationMs: elapsedMs,
      requestId: resolvedCorr.requestId,
      traceId: resolvedCorr.traceId,
    });
    throw new AttentionApiError(serverMessage || code || `Request failed (HTTP ${res.status})`, res.status, code);
  }
  return parsed as T;
}

export function fetchInterventionTurn<T>(params: URLSearchParams, signal: AbortSignal) {
  return fetchUncachedJson<T>("/api/attention?view=turn&" + params, signal);
}

export function fetchMenuAttention(signal: AbortSignal) {
  return fetchUncachedJson<{ ok: boolean; requests: Intervention[] }>("/api/attention?view=menu", signal);
}

export function fetchIgnoredRequests(signal: AbortSignal) {
  return fetchUncachedJson<{ ok: boolean; requests: Intervention[] }>("/api/attention?view=ignored", signal);
}

export async function fetchClearedRequests(signal: AbortSignal, target?: ClearedRequest) {
  const params = new URLSearchParams({ view: "cleared" });
  if (target) {
    params.set("id", target.sessionId);
    params.set("attention", target.id);
    params.set("turn", String(target.turn));
    params.set("clearing", target.clearing.id);
  }
  const data = await fetchUncachedJson<{ ok: boolean; requests: ClearedRequest[] }>(
    "/api/attention?" + params, signal,
  );
  if (!data?.ok || !Array.isArray(data.requests) ||
      data.requests.some((r) => !r?.id || !r.sessionId || !Number.isInteger(r.turn) || r.turn < 1 ||
        (r.turnUnavailable !== undefined && typeof r.turnUnavailable !== "boolean") ||
        !r.clearing?.id || !Number.isFinite(r.clearing.at) || !Number.isFinite(r.clearing.expiresAt))) {
    throw new AttentionApiError("Recent clearances unavailable", 502);
  }
  return data.requests;
}

export type RequestTarget = Pick<Intervention, "id" | "sessionId" | "turn">;
export type RequestAction = "ignore" | "restore" | "remove" | "recover";

export function requestTarget({ id, sessionId, turn }: RequestTarget): RequestTarget {
  return { id, sessionId, turn };
}

export async function changeSelectedVisibility(selected: RequestTarget[], ignored: boolean, signal: AbortSignal) {
  const targets = selected.map(requestTarget);
  const result = await http.post<{ ok: boolean; ids: string[]; ignored: boolean; skipped: number }>(
    "/api/attention/ignore", { targets, ignored }, signal,
  );
  if (result?.ok !== true || result.ignored !== ignored || !Array.isArray(result.ids) || !result.ids.length) {
    throw new AttentionApiError("Invalid response", 502);
  }
  // A concurrent close or a change in another window can shrink the undo list.
  // Only accept a receipt for a unique subset of the submitted occurrences.
  const ids = new Set(result.ids);
  const changed = targets.filter((target) => ids.has(target.id));
  if (ids.size !== result.ids.length || changed.length !== ids.size || result.skipped !== targets.length - ids.size) {
    throw new AttentionApiError("Invalid response", 502);
  }
  return changed;
}

export async function changeRequestVisibility(
  target: RequestTarget, action: RequestAction, signal: AbortSignal, clearing?: string,
) {
  const { id, sessionId, turn } = target;
  const change = action === "recover" ? { action, clearing } :
    action === "remove" ? { action } : { ignored: action === "ignore" };
  const result = await http.post<{ ok: boolean; id: string; ignored?: boolean; removed?: boolean; recovered?: boolean }>(
    "/api/attention/ignore", { id, sessionId, turn, ...change }, signal,
  );
  if (!result?.ok || result.id !== id ||
      (action === "recover" ? result.recovered !== true :
        action === "remove" ? result.removed !== true : result.ignored !== change.ignored)) {
    throw new AttentionApiError("Invalid response", 502);
  }
}

export const fetchAttention = (mockState?: string | null, signal?: AbortSignal) =>
  fetchUncachedJson<AttentionProjectionResponse>(withMock("/api/attention", mockState), signal);

export const fetchPostmortemDraft = (
  kind: "session",
  id: string,
  opts?: { repo?: string | null; mockState?: string | null; signal?: AbortSignal },
) => {
  const params = new URLSearchParams({ kind, id });
  if (opts?.repo) params.set("repo", opts.repo);
  return fetchUncachedJson<PostmortemDraftResponse>(
    withMock(`/api/postmortem/draft?${params.toString()}`, opts?.mockState),
    opts?.signal,
  );
};

export const fetchObserverStatus = (mockState?: string | null, signal?: AbortSignal) =>
  fetchUncachedJson<ObserverStatusResponse>(withMock("/api/observer/status", mockState), signal);

export async function fetchObserverHealth(signal: AbortSignal) {
  const report = await fetchUncachedJson<ObserverHealthResponse>("/api/observer/status?view=health", signal);
  // Older hosts ignore the view parameter and return installation settings.
  // Those contain no delivery evidence and must not render as an empty scan.
  if (typeof report?.ok !== "boolean" || !Array.isArray(report.agents) ||
      (report.ok && (!report.agents.length || !Number.isFinite(report.checkedAt))) ||
      report.agents.some((row) => !row?.configuration?.state || (report.ok && !Array.isArray(row.records)))) {
    throw new AttentionApiError("Observer diagnostics unavailable", 502);
  }
  return report;
}

export const installObserver = (
  payload: { agent: "pi" | "claude" | "codex"; dryRun: boolean; confirmed?: boolean; revision?: string },
  signal?: AbortSignal,
) => http.post<ObserverInstallResponse>("/api/observer/install", payload, signal);

export const uninstallObserver = (
  payload: { agent: "pi" | "claude" | "codex"; confirmed: boolean; revision?: string },
  signal?: AbortSignal,
) => http.post<ObserverUninstallResponse>("/api/observer/uninstall", payload, signal);

export const consumeLiveInbox = (signal?: AbortSignal) =>
  http.post<{ ok: boolean; error?: string; ingested: number; quarantined: number; duplicates: number }>("/api/observer/consume", {}, signal);

export const fetchBridgeCapabilities = (mockState?: string | null, signal?: AbortSignal) =>
  fetchUncachedJson<BridgeCapabilitiesResponse>(withMock("/api/bridge/capabilities", mockState), signal);

/** Strictly transient read-only visible screen capture (never cached). */
export const fetchBridgeSnapshot = (
  opts: { paneId?: string; cwd?: string; mockState?: string | null; signal?: AbortSignal },
) => {
  const params = new URLSearchParams();
  if (opts.paneId) params.set("paneId", opts.paneId);
  if (opts.cwd) params.set("cwd", opts.cwd);
  return fetchUncachedJson<BridgeSnapshotResponse>(
    withMock(`/api/bridge/snapshot?${params.toString()}`, opts.mockState),
    opts.signal,
  );
};

export const focusHostTerminal = (
  payload: { adapter?: string; paneId?: string; cwd?: string },
  signal?: AbortSignal,
) => http.post<{ ok: boolean; adapter?: string; focused?: boolean; error?: string; message?: string }>("/api/bridge/focus", payload, signal);
