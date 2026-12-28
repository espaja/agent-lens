import type {
  LearningSnapshot,
  PracticeEntry,
  PracticeInput,
  MatterDetailResponse,
  MatterDiscoverResponse,
  MatterFocusAction,
  MatterImportResponse,
  MatterLinkDirection,
  MatterLinkRelation,
  MatterMutationResponse,
  MatterOutcome,
  MatterPlaybooksResponse,
  MattersListResponse,
  MatterSourceItem,
  MatterStatusGate,
  MatterTraceKind,
} from "../types/matters";
import { consumeBootOrNav, hasUrlMockStateParam } from "./bootFetch";
import { ApiError, appendMockStateParam, createJsonHttpClient, parseErrorFields } from "./client";

const API_BASE = "/api/matters";

const mattersHttp = createJsonHttpClient({
  buildError: (status, parsed) => {
    const { code, serverMessage } = parseErrorFields(parsed);
    return new ApiError(code ? `API_ERROR:${code}` : `API_ERROR_${status}`, {
      status,
      code,
      serverMessage,
    });
  },
  validateCacheable: (url, data) => {
    const rec = data as Record<string, unknown>;
    const path = url.split("?")[0];
    if (path === API_BASE) return Array.isArray(rec.matters);
    if (path === `${API_BASE}/playbooks`) return Array.isArray(rec.playbooks);
    return true;
  },
});

function buildMattersListUrl(mockState?: string | null, includeResolved = true): string {
  const base = includeResolved ? API_BASE : `${API_BASE}?includeResolved=0`;
  return appendMockStateParam(base, mockState);
}

function buildMatterDetailUrl(code: string, mockState?: string | null): string {
  return appendMockStateParam(`${API_BASE}/${encodeURIComponent(code.trim())}`, mockState);
}

function buildMattersDiscoverUrl(
  query: string,
  mockState?: string | null,
  matterCode?: string | null,
): string {
  const params = new URLSearchParams({ q: query.trim() });
  if (matterCode && matterCode.trim()) {
    params.set("code", matterCode.trim());
  }
  return appendMockStateParam(`${API_BASE}/discover?${params.toString()}`, mockState);
}

export const invalidateMattersCache = () => mattersHttp.invalidate();

export const getCachedMatters = (mockState?: string | null, includeResolved = true) =>
  mattersHttp.getCached<MattersListResponse>(buildMattersListUrl(mockState, includeResolved));

export const prefetchMatters = (mockState?: string | null, includeResolved = true) =>
  mattersHttp.prefetch<MattersListResponse>(buildMattersListUrl(mockState, includeResolved));

export const fetchMatters = async (
  mockState?: string | null,
  signal?: AbortSignal,
  includeResolved = true,
): Promise<MattersListResponse> => {
  const url = buildMattersListUrl(mockState, includeResolved);
  if (!mockState && !hasUrlMockStateParam() && includeResolved && url === API_BASE) {
    const booted = await consumeBootOrNav<MattersListResponse>(url, signal);
    if (booted) return booted;
  }
  const prefetched = mattersHttp.consumePrefetch<MattersListResponse>(url);
  if (prefetched) return prefetched;
  return mattersHttp.get<MattersListResponse>(url, signal, {
    cache: true,
  });
};

export const fetchMatterDetail = (code: string, mockState?: string | null, signal?: AbortSignal) =>
  mattersHttp.get<MatterDetailResponse>(buildMatterDetailUrl(code, mockState), signal, {
    cache: false,
  });

export const discoverMatters = (
  query: string,
  mockState?: string | null,
  matterCode?: string | null,
  signal?: AbortSignal,
) =>
  mattersHttp.get<MatterDiscoverResponse>(buildMattersDiscoverUrl(query, mockState, matterCode), signal, {
    cache: false,
  });

export const fetchMatterPlaybooks = async (
  mockState?: string | null,
  signal?: AbortSignal,
): Promise<MatterPlaybooksResponse> => {
  const url = appendMockStateParam(`${API_BASE}/playbooks`, mockState);
  if (!mockState && !hasUrlMockStateParam() && url === `${API_BASE}/playbooks`) {
    const booted = await consumeBootOrNav<MatterPlaybooksResponse>(url, signal);
    if (booted) return booted;
  }
  return mattersHttp.get<MatterPlaybooksResponse>(url, signal, {
    cache: true,
  });
};

export const saveMatterPlaybook = (
  payload: { slug: string; title: string; summary?: string; prompt: string },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterPlaybooksResponse>(
    `${API_BASE}/playbooks`,
    { action: "save", ...payload },
    signal,
  );

export const deleteMatterPlaybook = (slug: string, signal?: AbortSignal) =>
  mattersHttp.post<MatterPlaybooksResponse>(
    `${API_BASE}/playbooks`,
    { action: "delete", slug },
    signal,
  );

export const seedMatter = (
  payload: {
    seedText: string;
    learning?: boolean;
    isPinned?: boolean;
    statusGate?: Extract<MatterStatusGate, "active" | "proposed">;
    scopeHint?: string;
    nextAction?: string;
    doneWhen?: string;
    resumePoint?: string;
    category?: string;
    projectGroup?: string;
    playbookId?: string;
    links?: Array<{ targetCode: string; relation: MatterLinkRelation }>;
    scheduleReview?: boolean | number;
    sources?: MatterSourceItem[];
    repos?: string[];
    localOnly?: boolean;
  },
  signal?: AbortSignal,
) => mattersHttp.post<MatterMutationResponse>(`${API_BASE}/seed`, payload, signal);

export const bufferUnassignedTrace = (
  payload: {
    kind: MatterTraceKind;
    summary: string;
    rawRef?: string;
    scopeHint?: string;
    occurredAt?: number;
    localOnly?: boolean;
  },
  signal?: AbortSignal,
) => mattersHttp.post<MatterMutationResponse>(`${API_BASE}/buffer`, payload, signal);

export const importMatters = (
  payload: { content: string; sourceName?: string; dryRun?: boolean },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterImportResponse>(`${API_BASE}/import`, payload, signal, {
    invalidateCache: !payload.dryRun,
  });

export const attachUnassignedTrace = (payload: { traceId: string; code: string }, signal?: AbortSignal) =>
  mattersHttp.post<MatterMutationResponse>(`${API_BASE}/attach`, payload, signal);

export const focusMatter = (
  code: string,
  payload: { action: MatterFocusAction; isPinned?: boolean },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/focus`,
    payload,
    signal,
  );

export const claimMatterCandidates = (
  code: string,
  payload: {
    sources?: MatterSourceItem[];
    sessions?: Array<{
      sessionId: string;
      agent?: string;
      title?: string;
      turnIndex?: number | null;
    }>;
  },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/claim`,
    payload,
    signal,
  );

export const appendExternalChat = (
  code: string,
  payload: {
    source?: string;
    title: string;
    url?: string;
    kind?: MatterTraceKind;
    occurredAt?: number;
    localOnly?: boolean;
  },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/external-chat`,
    payload,
    signal,
  );

export const appendMatterTrace = (
  code: string,
  payload: {
    summary: string;
    rawRef?: string;
    occurredAt?: number;
    setResumePoint?: boolean;
    localOnly?: boolean;
  } & (
    | { kind: "blocker"; nextAction: string }
    | { kind: Exclude<MatterTraceKind, "blocker">; nextAction?: string }
  ),
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/trace`,
    payload,
    signal,
  );

export const waitMatter = (code: string, payload: { wakeCondition: string }, signal?: AbortSignal) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/wait`,
    payload,
    signal,
  );

export const resolveMatter = (
  code: string,
  payload: { outcome: MatterOutcome; note?: string },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/resolve`,
    payload,
    signal,
  );

export const foldMatter = (
  code: string,
  payload: {
    brief?: string;
    clearBrief?: boolean;
    nextAction?: string;
    doneWhen?: string;
    resumePoint?: string;
    category?: string;
    projectGroup?: string;
    playbookId?: string;
    sources?: MatterSourceItem[];
    repos?: string[];
    lockBrief?: boolean;
    auto?: boolean;
  },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/fold`,
    payload,
    signal,
  );

export const mutateMatterLink = (
  code: string,
  payload: {
    action: "add" | "remove";
    targetCode: string;
    relation: MatterLinkRelation;
    direction?: MatterLinkDirection;
  },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/link`,
    payload,
    signal,
  );

export const updateMatterReview = (
  code: string,
  payload: {
    action: "schedule" | "pass" | "miss" | "clear";
    nextDays?: number;
    note?: string;
  },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/review`,
    payload,
    signal,
  );

export const submitMatterNote = (
  code: string,
  payload: { text: string; localOnly?: boolean },
  signal?: AbortSignal,
) =>
  mattersHttp.post<MatterMutationResponse>(
    `${API_BASE}/${encodeURIComponent(code.trim())}/note`,
    payload,
    signal,
  );

export const fetchLearning = (signal?: AbortSignal) =>
  mattersHttp.get<LearningSnapshot>(appendMockStateParam(`${API_BASE}/learning`), signal, {cache: false});

export const fetchPracticeHistory = (code: string, signal?: AbortSignal) =>
  mattersHttp.get<{ history: PracticeEntry[] }>(
    appendMockStateParam(`${API_BASE}/learning?code=${encodeURIComponent(code)}`), signal, {cache: false},
  );

export const recordPractice = (code: string, input: PracticeInput) =>
  mattersHttp.post<MatterMutationResponse>(`${API_BASE}/${encodeURIComponent(code)}/practice`, input);
