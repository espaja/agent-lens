import type {
  AttentionProjectionResponse,
  BridgeCapabilitiesResponse,
  BridgeSnapshotResponse,
  ObserverInstallResponse,
  ObserverStatusResponse,
  ObserverUninstallResponse,
  PostmortemDraftResponse,
} from "../types/attention";
import { appendMockStateParam, createJsonHttpClient, parseErrorFields, readUrlMockState } from "./client";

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
  const res = await fetch(url, {
    method: "GET",
    cache: "no-store",
    headers: { Accept: "application/json" },
    signal,
  });
  let parsed: unknown = null;
  try {
    parsed = await res.json();
  } catch (err) {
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
    throw new AttentionApiError(serverMessage || code || `Request failed (HTTP ${res.status})`, res.status, code);
  }
  return parsed as T;
}

export const fetchAttention = (mockState?: string | null, signal?: AbortSignal) =>
  fetchUncachedJson<AttentionProjectionResponse>(withMock("/api/attention", mockState), signal);

export const fetchPostmortemDraft = (
  kind: "session" | "bounty",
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
