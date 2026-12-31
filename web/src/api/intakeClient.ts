import type {
  IntakeEvaluateRequest,
  IntakeEvaluateResponse,
  IntakeEvaluationItem,
  IntakeEvaluationsResponse,
  IntakeProjectItem,
  IntakeProjectsResponse,
  IntakeStatusResponse,
  IntakeWakeupItem,
} from "../types/intake";
import { appendMockStateParam, parseErrorFields, readUrlMockState } from "./client";
import {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  isAbortLikeError,
  recordApiError,
} from "../utils/observability";

export class IntakeApiError extends Error {
  status: number;
  code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "IntakeApiError";
    this.status = status;
    this.code = code;
  }
}

function withMock(base: string, mockState?: string | null): string {
  const active = mockState === undefined ? readUrlMockState() : mockState;
  return appendMockStateParam(base, active);
}

async function parseJson<T>(
  res: Response,
  meta: { url: string; elapsedMs: number; requestId: string; traceId: string },
): Promise<T> {
  let parsed: unknown = null;
  try {
    parsed = await res.json();
  } catch (err) {
    recordApiError({
      url: meta.url,
      status: res.status,
      code: res.ok ? "invalid_json" : "http_error",
      durationMs: meta.elapsedMs,
      requestId: meta.requestId,
      traceId: meta.traceId,
    });
    if (!res.ok) {
      throw new IntakeApiError(`Request failed (HTTP ${res.status})`, res.status);
    }
    throw new IntakeApiError(
      `Invalid JSON: ${err instanceof Error ? err.message : String(err)}`,
      res.status,
      "invalid_json",
    );
  }
  if (!res.ok) {
    const { code, serverMessage } = parseErrorFields(parsed);
    recordApiError({
      url: meta.url,
      status: res.status,
      code,
      durationMs: meta.elapsedMs,
      requestId: meta.requestId,
      traceId: meta.traceId,
    });
    throw new IntakeApiError(
      serverMessage || code || `Request failed (HTTP ${res.status})`,
      res.status,
      code,
    );
  }
  return parsed as T;
}

/** Direct uncached GET (`cache: "no-store"`) — live profile hashes and wakeups never use client cache. */
async function getNoStore<T>(url: string, signal?: AbortSignal): Promise<T> {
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
  return parseJson<T>(res, { url, elapsedMs, ...resolvedCorr });
}

async function postNoStore<T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const startedAt = typeof performance !== "undefined" ? performance.now() : 0;
  const corr = buildCorrelationHeaders({ Accept: "application/json", "Content-Type": "application/json" });
  let res: Response;
  try {
    res = await fetch(url, {
      method: "POST",
      cache: "no-store",
      headers: corr.headers,
      body: JSON.stringify(body),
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
  return parseJson<T>(res, { url, elapsedMs, ...resolvedCorr });
}

export const fetchIntakeProjects = (opts?: { mockState?: string | null; signal?: AbortSignal }) =>
  getNoStore<IntakeProjectsResponse>(withMock("/api/intake/projects", opts?.mockState), opts?.signal);

export const fetchIntakeEvaluations = (opts?: {
  projectId?: string;
  status?: string;
  q?: string;
  mockState?: string | null;
  signal?: AbortSignal;
}) => {
  const params = new URLSearchParams();
  if (opts?.projectId) params.set("projectId", opts.projectId);
  if (opts?.status && opts.status !== "ALL") params.set("status", opts.status);
  if (opts?.q?.trim()) params.set("q", opts.q.trim());
  const qs = params.toString();
  const base = qs ? `/api/intake/evaluations?${qs}` : "/api/intake/evaluations";
  return getNoStore<IntakeEvaluationsResponse>(withMock(base, opts?.mockState), opts?.signal);
};

export const fetchIntakeEvaluationDetail = (
  evaluationId: string,
  opts?: { mockState?: string | null; signal?: AbortSignal },
) =>
  getNoStore<{ ok: boolean; evaluation: IntakeEvaluationItem }>(
    withMock(`/api/intake/evaluations/${encodeURIComponent(evaluationId)}`, opts?.mockState),
    opts?.signal,
  );

export const registerIntakeProject = (repoRootPath: string, signal?: AbortSignal) =>
  postNoStore<{ ok: boolean; project: IntakeProjectItem; wakeups: IntakeWakeupItem[] }>(
    "/api/intake/projects/register",
    { repo_root_path: repoRootPath },
    signal,
  );

export const evaluateIntake = (payload: IntakeEvaluateRequest, signal?: AbortSignal) =>
  postNoStore<IntakeEvaluateResponse>("/api/intake/evaluate", payload, signal);

export const updateIntakeStatus = (
  evaluationId: string,
  status: "ADOPTED" | "ARCHIVED_REJECTED" | "DEFERRED",
  signal?: AbortSignal,
) =>
  postNoStore<IntakeStatusResponse>(
    `/api/intake/evaluations/${encodeURIComponent(evaluationId)}/status`,
    { status },
    signal,
  );
