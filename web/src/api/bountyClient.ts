import type {
  AttentionBatchResponse,
  AttentionInboxResponse,
  BountyActionResponse,
  BountyCreatePayload,
  BountyExecutionBackend,
  BountyInspectResponse,
  BountyLinkageResponse,
  BountyListResponse,
  BountyPreflightResponse,
  BundleImportPayload,
  BundleImportResponse,
  BundlePreflightResponse,
  GatePolicyResponse,
  ReviewAnnotation,
  VisualArtifactItem,
} from "../types/bounty";
import { appendMockStateParam, createJsonHttpClient, parseErrorFields, readUrlMockState } from "./client";

const API_BASE = "/api/bounties";

export class BountyApiError extends Error {
  status: number;
  code?: string;
  serverMessage?: string;
  constructor(message: string, opts: { status: number; code?: string; serverMessage?: string }) {
    super(message);
    this.name = "BountyApiError";
    this.status = opts.status;
    this.code = opts.code;
    this.serverMessage = opts.serverMessage;
  }
}

const http = createJsonHttpClient({
  strictJson: true,
  buildError: (status, parsed) => {
    const { code, serverMessage } = parseErrorFields(parsed);
    const label =
      serverMessage ||
      (code === "revert_rate_locked"
        ? "Revert Rate exceeds 10%. New task creation is paused."
        : code ? `Request failed (${code})` : `Request failed (HTTP ${status})`);
    return new BountyApiError(label, { status, code, serverMessage });
  },
  buildParseError: (status, msg) => new BountyApiError(`Invalid JSON response: ${msg}`, { status, code: "invalid_json" }),
});

function withBountyQuery(baseUrl: string, mockState?: string | null, repo?: string | null): string {
  const activeMock = mockState === undefined ? readUrlMockState() : mockState;
  let url = appendMockStateParam(baseUrl, activeMock);
  const trimmedRepo = typeof repo === "string" ? repo.trim() : "";
  if (!activeMock && trimmedRepo && !/[?&]repo=/.test(url)) {
    url = `${url}${url.includes("?") ? "&" : "?"}repo=${encodeURIComponent(trimmedRepo)}`;
  }
  return url;
}

const bountyUrl = (id: string, suffix: string, mockState?: string | null, repo?: string | null) =>
  withBountyQuery(`${API_BASE}/${encodeURIComponent(id)}${suffix}`, mockState, repo);

const withRepoBody = <T extends Record<string, unknown>>(body: T, repo?: string | null): T & { repoPath?: string } => {
  const trimmed = typeof repo === "string" ? repo.trim() : "";
  return trimmed && trimmed.toLowerCase() !== "all" ? { ...body, repoPath: trimmed } : body;
};

export const getCachedBounties = (mockState?: string | null, repo?: string | null) =>
  http.getCached<BountyListResponse>(withBountyQuery(API_BASE, mockState, repo));
export const prefetchBounties = (mockState?: string | null, repo?: string | null) =>
  http.prefetch<BountyListResponse>(withBountyQuery(API_BASE, mockState, repo));
export const fetchBounties = (mockState?: string | null, signal?: AbortSignal, repo?: string | null) =>
  http.get<BountyListResponse>(withBountyQuery(API_BASE, mockState, repo), signal);

export const getCachedPreflight = (mockState?: string | null, repo?: string | null) =>
  http.getCached<BountyPreflightResponse>(withBountyQuery(`${API_BASE}/preflight`, mockState, repo));
export const prefetchPreflight = (mockState?: string | null, repo?: string | null) =>
  http.prefetch<BountyPreflightResponse>(withBountyQuery(`${API_BASE}/preflight`, mockState, repo));
export const fetchBountyPreflight = (mockState?: string | null, signal?: AbortSignal, repo?: string | null) =>
  http.get<BountyPreflightResponse>(withBountyQuery(`${API_BASE}/preflight`, mockState, repo), signal);

export const getCachedGatePolicy = (mockState?: string | null, repo?: string | null) =>
  http.getCached<GatePolicyResponse>(withBountyQuery(`${API_BASE}/policy`, mockState, repo));
export const prefetchGatePolicy = (mockState?: string | null, repo?: string | null) =>
  http.prefetch<GatePolicyResponse>(withBountyQuery(`${API_BASE}/policy`, mockState, repo));
export const fetchGatePolicy = (mockState?: string | null, signal?: AbortSignal, repo?: string | null) =>
  http.get<GatePolicyResponse>(withBountyQuery(`${API_BASE}/policy`, mockState, repo), signal);

export const getCachedBountyInspect = (id: string, mockState?: string | null, repo?: string | null) =>
  id ? http.getCached<BountyInspectResponse>(bountyUrl(id, "/inspect", mockState, repo)) : null;
export const prefetchBountyInspect = (id: string, mockState?: string | null, repo?: string | null) =>
  id ? http.prefetch<BountyInspectResponse>(bountyUrl(id, "/inspect", mockState, repo)) : Promise.resolve(undefined);
export const fetchBountyInspect = (id: string, mockState?: string | null, signal?: AbortSignal, repo?: string | null) =>
  http.get<BountyInspectResponse>(bountyUrl(id, "/inspect", mockState, repo), signal);

export const getCachedAttentionInbox = (mockState?: string | null, repo?: string | null) =>
  http.getCached<AttentionInboxResponse>(withBountyQuery(`${API_BASE}/inbox`, mockState, repo));
export const prefetchAttentionInbox = (mockState?: string | null, repo?: string | null) =>
  http.prefetch<AttentionInboxResponse>(withBountyQuery(`${API_BASE}/inbox`, mockState, repo));
export const fetchAttentionInbox = (mockState?: string | null, signal?: AbortSignal, repo?: string | null) =>
  http.get<AttentionInboxResponse>(withBountyQuery(`${API_BASE}/inbox`, mockState, repo), signal);

export const getCachedBountyLinkage = (id: string, mockState?: string | null, repo?: string | null) =>
  id ? http.getCached<BountyLinkageResponse>(bountyUrl(id, "/linkage", mockState, repo)) : null;
export const prefetchBountyLinkage = (id: string, mockState?: string | null, repo?: string | null) =>
  id ? http.prefetch<BountyLinkageResponse>(bountyUrl(id, "/linkage", mockState, repo)) : Promise.resolve(undefined);
export const fetchBountyLinkage = (id: string, mockState?: string | null, signal?: AbortSignal, repo?: string | null) =>
  http.get<BountyLinkageResponse>(bountyUrl(id, "/linkage", mockState, repo), signal);

export interface VisualDiffCaptureResponse {
  ok: boolean;
  bountyId: string;
  attemptId: string;
  visualArtifacts: VisualArtifactItem[];
}

export const captureVisualDiff = (id: string, signal?: AbortSignal, repo?: string | null) =>
  http.post<VisualDiffCaptureResponse>(`${API_BASE}/${encodeURIComponent(id)}/visual-diff`, withRepoBody({}, repo), signal);
export const createBounty = (payload: BountyCreatePayload, signal?: AbortSignal) =>
  http.post<BountyActionResponse>(API_BASE, payload, signal);
export const mergeBounty = (id: string, signal?: AbortSignal, repo?: string | null) =>
  http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/merge`, withRepoBody({}, repo), signal);
export const purgeBounty = (id: string, signal?: AbortSignal, repo?: string | null) =>
  http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/purge`, withRepoBody({}, repo), signal);
export const revertBounty = (id: string, signal?: AbortSignal, repo?: string | null) =>
  http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/revert`, withRepoBody({}, repo), signal);
export const archiveImpossibleBounty = (id: string, signal?: AbortSignal, repo?: string | null) =>
  http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/impossible`, withRepoBody({}, repo), signal);
export const verifyBounty = (id: string, signal?: AbortSignal, repo?: string | null) =>
  http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/verify`, withRepoBody({}, repo), signal);

export const resumeBounty = (
  id: string,
  opts?: { executionBackend?: BountyExecutionBackend; additionalStrikes?: number; steeringNote?: string; includeOpenAnnotations?: boolean; annotationIds?: string[]; sync?: boolean; repoPath?: string },
  signal?: AbortSignal,
) => http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/resume`, withRepoBody(opts ?? {}, opts?.repoPath), signal);

export const pauseBounty = (id: string, reason = "Paused by user", signal?: AbortSignal, repo?: string | null) =>
  http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/pause`, withRepoBody({ reason }, repo), signal);

export const steerBounty = (
  id: string,
  opts: {
    steeringNote: string;
    autoResume?: boolean;
    interruptIfRunning?: boolean;
    executionBackend?: BountyExecutionBackend;
    annotationIds?: string[];
    repoPath?: string;
    expectedCheckpointId?: number;
    expectedRevision?: string;
  },
  signal?: AbortSignal,
) => http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/steer`, withRepoBody(opts, opts.repoPath), signal);

export const requestTargetedFix = (
  id: string,
  opts?: { steeringNote?: string; annotationIds?: string[]; executionBackend?: BountyExecutionBackend; repoPath?: string },
  signal?: AbortSignal,
) => http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/request-fix`, withRepoBody(opts ?? {}, opts?.repoPath), signal);

export interface InboxBatchTargetItem {
  repoId?: string;
  repoPath?: string;
  bountyId: string;
  attentionId?: string;
  expectedRevision?: string;
  expectedStatus?: string;
}

export const resolveInboxBatch = (
  payload: {
    bountyIds?: string[];
    items?: InboxBatchTargetItem[];
    action: "approve" | "continue" | "retry" | "terminate" | "purge" | "merge" | "dismiss";
    steeringNote?: string;
    riskAcknowledge?: boolean;
    persistRiskAck?: boolean;
    repoPath?: string;
  },
  signal?: AbortSignal,
) => http.post<AttentionBatchResponse>(`${API_BASE}/inbox/batch`, payload, signal);

export const addReviewAnnotation = (
  id: string,
  payload: { filePath: string; lineNumber: number; side: "old" | "new"; comment: string; hunkHeader?: string; codeAnchor?: string; repoPath?: string },
  signal?: AbortSignal,
) => http.post<{ ok: boolean; annotation: ReviewAnnotation }>(`${API_BASE}/${encodeURIComponent(id)}/annotations`, withRepoBody(payload, payload.repoPath), signal);

export const dismissReviewAnnotation = (bountyId: string, annotationId: string, signal?: AbortSignal, repo?: string | null) =>
  http.post<{ ok: boolean; annotation: ReviewAnnotation }>(`${API_BASE}/${encodeURIComponent(bountyId)}/annotations/${encodeURIComponent(annotationId)}/dismiss`, withRepoBody({}, repo), signal);

export const openBountyInAntigravity = (id: string, appName = "Antigravity", signal?: AbortSignal, repo?: string | null) =>
  http.post<BountyActionResponse>(`${API_BASE}/${encodeURIComponent(id)}/open`, withRepoBody({ appName }, repo), signal);

export const preflightBountyBundle = (
  payload: { content: string; format?: "auto" | "markdown" | "json"; defaultRepo?: string },
  signal?: AbortSignal,
) => http.post<BundlePreflightResponse>(`${API_BASE}/bundle/preflight`, payload, signal);

export const importBountyBundle = (payload: BundleImportPayload, signal?: AbortSignal) =>
  http.post<BundleImportResponse>(`${API_BASE}/bundle/import`, payload, signal);
