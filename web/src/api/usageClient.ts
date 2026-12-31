import { ApiError, appendMockStateParam, parseErrorFields } from "./client";
import {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  isAbortLikeError,
  recordApiError,
} from "../utils/observability";
import type {
  UsageCurrency,
  UsageDashboardResponse,
  UsageDayDrilldownResponse,
  UsageRangeKey,
} from "../types/usage";

export interface UsageQueryParams {
  range: UsageRangeKey;
  start?: string;
  end?: string;
  agent?: string;
  model?: string;
  workspace?: string;
  limit?: number;
  offset?: number;
  refresh?: boolean;
  mockState?: string | null;
}

async function fetchNoStoreJson<T>(url: string, init?: RequestInit): Promise<T> {
  const startedAt = typeof performance !== "undefined" ? performance.now() : 0;
  const corr = buildCorrelationHeaders({
    Accept: "application/json",
    ...(init?.headers ?? {}),
  });
  let resp: Response;
  try {
    resp = await fetch(url, {
      ...init,
      cache: "no-store",
      headers: corr.headers,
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
  const resolvedCorr = extractResponseCorrelation(resp, corr);
  const text = await resp.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch (err) {
    recordApiError({
      url,
      status: resp.status,
      code: "invalid_json",
      durationMs: elapsedMs,
      requestId: resolvedCorr.requestId,
      traceId: resolvedCorr.traceId,
    });
    throw new ApiError(err instanceof Error ? err.message : "Invalid JSON response", {
      status: resp.status,
      code: "invalid_json",
    });
  }
  if (!resp.ok) {
    const fields = parseErrorFields(parsed);
    recordApiError({
      url,
      status: resp.status,
      code: fields.code,
      durationMs: elapsedMs,
      requestId: resolvedCorr.requestId,
      traceId: resolvedCorr.traceId,
    });
    throw new ApiError(fields.serverMessage || `HTTP ${resp.status}`, {
      status: resp.status,
      code: fields.code,
      serverMessage: fields.serverMessage,
    });
  }
  return parsed as T;
}

export function fetchUsageDashboard(
  params: UsageQueryParams,
  signal?: AbortSignal,
): Promise<UsageDashboardResponse> {
  const qs = new URLSearchParams();
  qs.set("range", params.range);
  if (params.start) qs.set("start", params.start);
  if (params.end) qs.set("end", params.end);
  if (params.agent) qs.set("agent", params.agent);
  if (params.model) qs.set("model", params.model);
  if (params.workspace) qs.set("workspace", params.workspace);
  if (params.limit) qs.set("limit", String(params.limit));
  if (params.offset) qs.set("offset", String(params.offset));
  if (params.refresh) qs.set("refresh", "1");
  const url = appendMockStateParam(`/api/usage?${qs.toString()}`, params.mockState);
  return fetchNoStoreJson<UsageDashboardResponse>(url, { signal });
}

export function fetchUsageDayDrilldown(
  params: {
    startDate: string;
    endDate?: string;
    agent?: string;
    model?: string;
    workspace?: string;
    mockState?: string | null;
  },
  signal?: AbortSignal,
): Promise<UsageDayDrilldownResponse> {
  const qs = new URLSearchParams();
  qs.set("date", params.startDate);
  if (params.endDate) qs.set("endDate", params.endDate);
  if (params.agent) qs.set("agent", params.agent);
  if (params.model) qs.set("model", params.model);
  if (params.workspace) qs.set("workspace", params.workspace);
  const url = appendMockStateParam(`/api/usage/day?${qs.toString()}`, params.mockState);
  return fetchNoStoreJson<UsageDayDrilldownResponse>(url, { signal });
}

export function saveUsagePricing(payload: {
  action?: "save" | "reset";
  currency?: UsageCurrency;
  exchangeRates?: Partial<Record<UsageCurrency, number>>;
  customModels?: Record<string, { input: number; output: number; cacheRead: number; cacheWrite: number } | null>;
}): Promise<{ ok: boolean; currency: UsageCurrency; exchangeRates: Record<UsageCurrency, number> }> {
  return fetchNoStoreJson("/api/usage/pricing", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}
