import type {
  BindGoalPayload,
  EnableGoalPayload,
  GoalEffectsProjection,
  MatterGoalResponse,
  SaveGoalPayload,
  SideEffectDecidePayload,
} from "../types/goals";
import { appendMockStateParam, parseErrorFields, readUrlMockState } from "./client";
import {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  isAbortLikeError,
  recordApiError,
} from "../utils/observability";

export class GoalsApiError extends Error {
  status: number;
  code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "GoalsApiError";
    this.status = status;
    this.code = code;
  }
}

function withMock(base: string, mockState?: string | null): string {
  const active = mockState === undefined ? readUrlMockState() : mockState;
  return appendMockStateParam(base, active);
}

async function parseJsonResponse<T>(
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
      throw new GoalsApiError(`Request failed (HTTP ${res.status})`, res.status);
    }
    throw new GoalsApiError(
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
    throw new GoalsApiError(serverMessage || code || `Request failed (HTTP ${res.status})`, res.status, code);
  }
  return parsed as T;
}

/** Direct uncached GET (`cache: "no-store"`) — goal & side-effects payloads never enter client caches. */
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
  return parseJsonResponse<T>(res, { url, elapsedMs, ...resolvedCorr });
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
  return parseJsonResponse<T>(res, { url, elapsedMs, ...resolvedCorr });
}

export const fetchMatterGoal = (
  matterCode: string,
  opts?: { mockState?: string | null; signal?: AbortSignal; allowLocalOnly?: boolean },
) => {
  const base = `/api/matters/${encodeURIComponent(matterCode)}/goal${opts?.allowLocalOnly ? "?allowLocalOnly=1" : ""}`;
  return getNoStore<MatterGoalResponse>(withMock(base, opts?.mockState), opts?.signal);
};

export const fetchMatterSideEffects = (
  matterCode: string,
  opts?: { mockState?: string | null; signal?: AbortSignal },
) =>
  getNoStore<GoalEffectsProjection>(
    withMock(`/api/matters/${encodeURIComponent(matterCode)}/side-effects`, opts?.mockState),
    opts?.signal,
  );

export const enableMatterGoal = (
  matterCode: string,
  payload: EnableGoalPayload = {},
  signal?: AbortSignal,
) => postNoStore<MatterGoalResponse>(`/api/matters/${encodeURIComponent(matterCode)}/goal-enable`, payload, signal);

export const bindMatterGoal = (
  matterCode: string,
  payload: BindGoalPayload,
  signal?: AbortSignal,
) => postNoStore<MatterGoalResponse>(`/api/matters/${encodeURIComponent(matterCode)}/goal-bind`, payload, signal);

export const saveMatterGoal = (
  matterCode: string,
  payload: SaveGoalPayload,
  signal?: AbortSignal,
) => postNoStore<MatterGoalResponse>(`/api/matters/${encodeURIComponent(matterCode)}/goal-save`, payload, signal);

export const unbindMatterGoal = (matterCode: string, signal?: AbortSignal) =>
  postNoStore<MatterGoalResponse>(`/api/matters/${encodeURIComponent(matterCode)}/goal-unbind`, {}, signal);

export const decideSideEffect = (
  matterCode: string,
  payload: SideEffectDecidePayload,
  signal?: AbortSignal,
) =>
  postNoStore<{ ok: boolean; projection?: GoalEffectsProjection }>(
    `/api/matters/${encodeURIComponent(matterCode)}/side-effects-decide`,
    payload,
    signal,
  );
