import type {
  BundleExportResponse,
  BundleImportResponse,
  HealthBatchFixResponse,
  HealthFixResponse,
  ManageAgentId,
  ManageInventoryResponse,
  PreviewResponse,
  RuleSaveResponse,
  SessionDetailResponse,
  SkillCheckUpdateResponse,
  SkillInspectResponse,
  SkillInstallResponse,
  SkillMountsResponse,
  SkillScopesPayload,
  SkillSyncCopiesResponse,
  SkillUninstallResponse,
  SkillUpdateResponse,
  SkillUploadPayload,
  SnapshotResponse,
} from "../types/lens";

const API_BASE = "/api";
const MAX_CACHE_ENTRIES = 160;
const PREFETCH_FRESH_MS = 5_000;

export class ApiError extends Error {
  status: number;
  code?: string;
  serverMessage?: string;
  constructor(message: string, opts: { status: number; code?: string; serverMessage?: string }) {
    super(message);
    this.name = "ApiError";
    this.status = opts.status;
    this.code = opts.code;
    this.serverMessage = opts.serverMessage;
  }
}

export function readUrlMockState(): string | null {
  if (typeof window === "undefined") return null;
  const trimmed = (new URLSearchParams(window.location.search).get("mockState") || "").trim();
  return trimmed || null;
}

export function appendMockStateParam(url: string, explicitMockState?: string | null): string {
  const activeMock = explicitMockState === undefined ? readUrlMockState() : explicitMockState?.trim() || null;
  if (!activeMock || /[?&]mockState=/.test(url)) return url;
  return `${url}${url.includes("?") ? "&" : "?"}mockState=${encodeURIComponent(activeMock)}`;
}

function createAbortError(signal: AbortSignal): Error {
  if (signal.reason instanceof Error) return signal.reason;
  if (typeof DOMException !== "undefined") return new DOMException("The operation was aborted.", "AbortError");
  const err = new Error("The operation was aborted.");
  err.name = "AbortError";
  return err;
}

function raceWithAbort<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(createAbortError(signal));
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(createAbortError(signal));
    signal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (v) => { signal.removeEventListener("abort", onAbort); resolve(v); },
      (e: unknown) => { signal.removeEventListener("abort", onAbort); reject(e); },
    );
  });
}

export function parseErrorFields(parsed: unknown): { code?: string; serverMessage?: string } {
  let code: string | undefined;
  let serverMessage: string | undefined;
  if (parsed && typeof parsed === "object") {
    const obj = parsed as { error?: unknown; message?: unknown };
    if (typeof obj.error === "string" && obj.error.trim()) {
      const val = obj.error.trim();
      if (/^[a-z0-9_]+$/i.test(val)) code = val;
      else serverMessage = val;
    }
    if (!serverMessage && typeof obj.message === "string" && obj.message.trim()) {
      serverMessage = obj.message.trim();
    }
  }
  return { code, serverMessage };
}

export function createJsonHttpClient<E extends Error>(opts: {
  buildError: (status: number, parsed: unknown) => E;
  strictJson?: boolean;
  buildParseError?: (status: number, msg: string) => E;
}) {
  const cache = new Map<string, { data: unknown; updatedAt: number }>();
  const pending = new Map<string, Promise<unknown>>();
  const inflightPrefetch = new Map<string, Promise<unknown>>();
  let generation = 0;

  const setCache = (key: string, data: unknown) => {
    cache.delete(key);
    cache.set(key, { data, updatedAt: Date.now() });
    while (cache.size > MAX_CACHE_ENTRIES) {
      const oldest = cache.keys().next().value;
      if (oldest === undefined) break;
      cache.delete(oldest);
    }
  };

  const getCached = <T>(key: string): T | null => (cache.get(key)?.data as T) ?? null;

  const invalidate = (prefix?: string) => {
    generation += 1;
    for (const m of [cache, pending, inflightPrefetch]) {
      if (!prefix) m.clear();
      else for (const k of Array.from(m.keys())) if (k.startsWith(prefix)) m.delete(k);
    }
  };

  const parseBody = (text: string): { data: unknown; parseError?: string } => {
    const trimmed = text.trim();
    if (!trimmed) return { data: null };
    try {
      return { data: JSON.parse(trimmed) };
    } catch (err) {
      return { data: null, parseError: err instanceof Error ? err.message : "Invalid JSON response" };
    }
  };

  const get = async <T>(url: string, signal?: AbortSignal, reqOpts?: { cache?: boolean }): Promise<T> => {
    const useCache = reqOpts?.cache !== false;
    if (signal?.aborted) throw createAbortError(signal);
    if (useCache) {
      const existing = pending.get(url);
      if (existing) return raceWithAbort(existing as Promise<T>, signal);
    }
    const reqGen = generation;
    let reqPromise: Promise<T> | null = null;
    reqPromise = (async (): Promise<T> => {
      try {
        const res = await fetch(url, { headers: { Accept: "application/json" }, signal: useCache ? undefined : signal });
        if (useCache && pending.get(url) === reqPromise) pending.delete(url);
        const text = await res.text().catch(() => "");
        const parsed = parseBody(text);
        if (!res.ok) throw opts.buildError(res.status, parsed.data);
        if (opts.strictJson && parsed.parseError && opts.buildParseError) {
          throw opts.buildParseError(res.status, parsed.parseError);
        }
        const typed = parsed.data as T;
        if (useCache && reqGen === generation) setCache(url, typed);
        return typed;
      } finally {
        if (useCache && pending.get(url) === reqPromise) pending.delete(url);
        if (useCache && inflightPrefetch.get(url) === reqPromise) inflightPrefetch.delete(url);
      }
    })();

    if (useCache) {
      pending.set(url, reqPromise);
      inflightPrefetch.set(url, reqPromise);
      return raceWithAbort(reqPromise, signal);
    }
    return reqPromise;
  };

  const prefetch = <T>(url: string, maxAgeMs = PREFETCH_FRESH_MS): Promise<T | undefined> => {
    const entry = cache.get(url);
    if (entry && Date.now() - entry.updatedAt < maxAgeMs) return Promise.resolve(entry.data as T);
    const existing = inflightPrefetch.get(url);
    if (existing) return (existing as Promise<T>).catch(() => undefined);
    return get<T>(url).catch(() => undefined);
  };

  const post = async <T>(url: string, body: unknown, signal?: AbortSignal, postOpts?: { invalidateCache?: boolean }): Promise<T> => {
    const res = await fetch(url, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
    const text = await res.text().catch(() => "");
    const parsed = parseBody(text);
    if (!res.ok) throw opts.buildError(res.status, parsed.data);
    if (opts.strictJson && parsed.parseError && opts.buildParseError) {
      throw opts.buildParseError(res.status, parsed.parseError);
    }
    if (postOpts?.invalidateCache !== false) invalidate();
    return parsed.data as T;
  };

  return { getCached, prefetch, get, post, invalidate };
}

const http = createJsonHttpClient({
  buildError: (status, parsed) => {
    const { code, serverMessage } = parseErrorFields(parsed);
    return new ApiError(code ? `API_ERROR:${code}` : `API_ERROR_${status}`, { status, code, serverMessage });
  },
});

export interface SnapshotQueryOpts {
  includeSystem?: boolean;
  mockState?: string | null;
  worktree?: string | null;
  bounty?: string | null;
  session?: string | null;
}

function buildSnapshotUrl(opts?: SnapshotQueryOpts): string {
  const params = new URLSearchParams();
  if (opts?.includeSystem) params.set("includeSystem", "1");
  const activeMock = opts?.mockState === undefined ? readUrlMockState() : opts.mockState?.trim() || null;
  if (!activeMock) {
    if (opts?.worktree?.trim()) params.set("worktree", opts.worktree.trim());
    if (opts?.bounty?.trim()) params.set("bounty", opts.bounty.trim());
    if (opts?.session?.trim()) params.set("session", opts.session.trim());
  }
  const qs = params.toString();
  return appendMockStateParam(qs ? `${API_BASE}/snapshot?${qs}` : `${API_BASE}/snapshot`, opts?.mockState);
}

const buildSessionDetailUrl = (sessionId: string, mockState?: string | null) =>
  appendMockStateParam(`${API_BASE}/sessions/${encodeURIComponent(sessionId)}`, mockState);

function buildFilePreviewUrl(absPath: string, lines = 100, opts?: { startLine?: number }): string {
  const params = new URLSearchParams({ path: absPath, lines: String(lines) });
  if (typeof opts?.startLine === "number" && Number.isFinite(opts.startLine) && opts.startLine > 1) {
    params.set("startLine", String(Math.floor(opts.startLine)));
  }
  return appendMockStateParam(`${API_BASE}/preview?${params.toString()}`);
}

const buildManageInventoryUrl = (usage = false) => appendMockStateParam(`${API_BASE}/manage/inventory${usage ? "" : "?usage=0"}`);

export const getCachedSnapshot = (opts?: SnapshotQueryOpts) => http.getCached<SnapshotResponse>(buildSnapshotUrl(opts));
export const prefetchSnapshot = (opts?: SnapshotQueryOpts) => http.prefetch<SnapshotResponse>(buildSnapshotUrl(opts));
export const fetchSnapshot = (signal?: AbortSignal, opts?: SnapshotQueryOpts) => http.get<SnapshotResponse>(buildSnapshotUrl(opts), signal);

export const getCachedSessionDetail = (sessionId: string, mockState?: string | null) =>
  sessionId ? http.getCached<SessionDetailResponse>(buildSessionDetailUrl(sessionId, mockState)) : null;
export const prefetchSessionDetail = (sessionId: string, mockState?: string | null) =>
  sessionId ? http.prefetch<SessionDetailResponse>(buildSessionDetailUrl(sessionId, mockState)) : Promise.resolve(undefined);
export const fetchSessionDetail = (sessionId: string, signal?: AbortSignal, mockState?: string | null) =>
  http.get<SessionDetailResponse>(buildSessionDetailUrl(sessionId, mockState), signal);

export const getCachedFilePreview = (absPath: string, lines = 100, opts?: { startLine?: number }) =>
  absPath ? http.getCached<PreviewResponse>(buildFilePreviewUrl(absPath, lines, opts)) : null;
export const prefetchFilePreview = (absPath: string, lines = 100, opts?: { startLine?: number }) =>
  absPath ? http.prefetch<PreviewResponse>(buildFilePreviewUrl(absPath, lines, opts)) : Promise.resolve(undefined);
export const fetchFilePreview = (absPath: string, lines = 100, signal?: AbortSignal, opts?: { startLine?: number }) =>
  http.get<PreviewResponse>(buildFilePreviewUrl(absPath, lines, opts), signal);

export const getCachedManageInventory = () => http.getCached<ManageInventoryResponse>(buildManageInventoryUrl());
export const prefetchManageInventory = () => http.prefetch<ManageInventoryResponse>(buildManageInventoryUrl());
export const fetchManageInventory = (signal?: AbortSignal, usage = false) => http.get<ManageInventoryResponse>(buildManageInventoryUrl(usage), signal);
export const saveHook = (payload: { path: string; previous: string; location: (string | number)[]; command: string; name: string; eventName: string; matcher?: string; confirmed: true }) =>
  http.post<{ok: boolean; backupPath: string}>(`${API_BASE}/hooks/save`, payload);

export const inspectSkillSource = (input: string | { source?: string; upload?: SkillUploadPayload }, signal?: AbortSignal) =>
  http.post<SkillInspectResponse>(`${API_BASE}/skills/inspect`, typeof input === "string" ? { source: input } : input, signal, { invalidateCache: false });

export const installSkill = (
  payload: { source?: string; uploadToken?: string; selectedSubpaths?: string[]; scopes: SkillScopesPayload; agents: ManageAgentId[]; overwrite: boolean; excludeInGitInfo?: boolean },
  signal?: AbortSignal,
) => http.post<SkillInstallResponse>(`${API_BASE}/skills/install`, payload, signal);

export const updateSkillMounts = (
  payload: { canonicalPath: string; slug: string; scopes: SkillScopesPayload; agents: ManageAgentId[]; excludeInGitInfo?: boolean },
  signal?: AbortSignal,
) => http.post<SkillMountsResponse>(`${API_BASE}/skills/mounts`, payload, signal);

export const syncManagedCopies = (payload: { canonicalPath: string; slug: string }, signal?: AbortSignal) =>
  http.post<SkillSyncCopiesResponse>(`${API_BASE}/skills/sync-copies`, payload, signal);

export const uninstallSkill = (payload: { canonicalPath: string; slug: string; removeStore: boolean }, signal?: AbortSignal) =>
  http.post<SkillUninstallResponse>(`${API_BASE}/skills/uninstall`, payload, signal);

export const saveRuleFile = (payload: { path: string; content: string; revision?: string }, signal?: AbortSignal) =>
  http.post<RuleSaveResponse>(`${API_BASE}/rules/save`, payload, signal);

export const checkSkillUpdates = (payload: { canonicalPath?: string; slug?: string; checkAll?: boolean }, signal?: AbortSignal) =>
  http.post<SkillCheckUpdateResponse>(`${API_BASE}/skills/check-update`, payload, signal, { invalidateCache: false });

export const updateInstalledSkill = (payload: { canonicalPath: string; slug: string; sourceUrl?: string }, signal?: AbortSignal) =>
  http.post<SkillUpdateResponse>(`${API_BASE}/skills/update`, payload, signal);

export const fixHealthFinding = (payload: { fixAction: string; fixPayload: Record<string, unknown> }, signal?: AbortSignal) =>
  http.post<HealthFixResponse>(`${API_BASE}/health/fix`, payload, signal);

export const fixHealthFindingsBatch = (
  payload: { fixAction: "remove_stale_permissions_batch"; path?: string; grantEntries: string[]; confirm: boolean },
  signal?: AbortSignal,
) => http.post<HealthBatchFixResponse>(`${API_BASE}/health/fix-batch`, payload, signal);

export const exportSkillBundle = (signal?: AbortSignal) =>
  http.get<BundleExportResponse>(appendMockStateParam(`${API_BASE}/bundle/export`), signal, { cache: false });

export const importSkillBundle = (payload: { bundle: unknown; dryRun: boolean; overwrite?: boolean }, signal?: AbortSignal) =>
  http.post<BundleImportResponse>(`${API_BASE}/bundle/import`, payload, signal, { invalidateCache: !payload.dryRun });

export function isRunningStatus(status: string | undefined): boolean {
  const s = (status || "").toLowerCase();
  return s === "running" || s === "working" || s === "active";
}

export function formatTokens(count: number | undefined): string {
  const n = typeof count === "number" && Number.isFinite(count) ? count : 0;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

export function isAbsoluteLocalPath(value: string | undefined): boolean {
  const trimmed = (value || "").trim();
  return trimmed.startsWith("/") && !trimmed.includes(" + ");
}
