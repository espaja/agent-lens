import type {
  CheckupHandoffResponse,
  CheckupSummary,
  CheckupGaps,
  CheckupSuppressResponse,
  CheckupViewResponse,
  RegressionReview,
} from "../types/checkup";
import { appendMockStateParam, parseErrorFields, readUrlMockState } from "./client";
import {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  isAbortLikeError,
  recordApiError,
  trackAction,
} from "../utils/observability";

export class CheckupApiError extends Error {
  status: number;
  code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "CheckupApiError";
    this.status = status;
    this.code = code;
  }
}

function withMock(base: string, mockState?: string | null): string {
  const active = mockState === undefined ? readUrlMockState() : mockState;
  return appendMockStateParam(base, active);
}

/** Direct uncached fetch for no-store checkup endpoints (never cached client-side). */
async function requestUncached<T>(
  url: string,
  opts: { method: "GET" | "POST"; body?: Record<string, unknown>; signal?: AbortSignal },
): Promise<T> {
  const startedAt = typeof performance !== "undefined" ? performance.now() : 0;
  const baseHeaders: Record<string, string> = { Accept: "application/json" };
  let payload: string | undefined;
  if (opts.method === "POST") {
    baseHeaders["Content-Type"] = "application/json";
    payload = JSON.stringify(opts.body ?? {});
  }
  const corr = buildCorrelationHeaders(baseHeaders);
  let res: Response;
  try {
    res = await fetch(url, {
      method: opts.method,
      cache: "no-store",
      headers: corr.headers,
      body: payload,
      signal: opts.signal,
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
      throw new CheckupApiError(`Request failed (HTTP ${res.status})`, res.status);
    }
    throw new CheckupApiError(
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
    throw new CheckupApiError(
      serverMessage || code || `Request failed (HTTP ${res.status})`,
      res.status,
      code,
    );
  }
  return parsed as T;
}

export const fetchCheckupSummary = (mockState?: string | null, signal?: AbortSignal) =>
  requestUncached<CheckupSummary>(withMock("/api/checkup?view=summary", mockState), {
    method: "GET",
    signal,
  });

export const fetchCheckup = (mockState?: string | null, signal?: AbortSignal) =>
  requestUncached<CheckupViewResponse>(withMock("/api/checkup?view=panel", mockState), {
    method: "GET",
    signal,
  });

export const fetchCheckupGaps = (mockState?: string | null, signal?: AbortSignal) =>
  requestUncached<CheckupGaps>(withMock("/api/checkup?view=gaps", mockState), { method: "GET", signal });

export const fetchCheckupHistory = (mockState?: string | null, signal?: AbortSignal) =>
  requestUncached<Pick<CheckupViewResponse, "ok" | "regressionReview">>(
    withMock("/api/checkup?view=history", mockState), { method: "GET", signal },
  );

export const fetchBoundHistory = (mockState?: string | null, signal?: AbortSignal) =>
  requestUncached<{ ok: true; regressionReview: RegressionReview }>(
    withMock("/api/checkup?view=bound-history", mockState), { method: "GET", signal },
  );

export const runCheckupScan = async (opts?: { days?: number; mockState?: string | null; signal?: AbortSignal }) => {
  const res = await requestUncached<CheckupViewResponse>(withMock("/api/checkup/run", opts?.mockState), {
    method: "POST",
    body: opts?.days ? { days: opts.days } : {},
    signal: opts?.signal,
  });
  trackAction("checkup_run");
  return res;
};

export const suppressCheckupItem = (
  findingKey: string,
  opts?: { reason?: string; ttlDays?: number; mockState?: string | null },
) =>
  requestUncached<CheckupSuppressResponse>(withMock("/api/checkup/suppress", opts?.mockState), {
    method: "POST",
    body: {
      findingKey,
      reason: opts?.reason ?? "",
      ttlDays: opts?.ttlDays ?? 14,
    },
  });

export const unsuppressCheckupItem = (findingKey: string, mockState?: string | null) =>
  requestUncached<CheckupSuppressResponse>(withMock("/api/checkup/unsuppress", mockState), {
    method: "POST",
    body: { findingKey },
  });

export const buildCheckupHandoff = (findingKeys: string[], mockState?: string | null) =>
  requestUncached<CheckupHandoffResponse>(withMock("/api/checkup/handoff", mockState), {
    method: "POST",
    body: { findingKeys },
  });
