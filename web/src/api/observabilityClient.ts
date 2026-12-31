export type LogLevel = "DEBUG" | "INFO" | "WARNING" | "ERROR";
export type OverrideSource = "cli" | "env" | "file" | "default";
export type ObservabilityGroup = "overview" | "sessions" | "matters" | "config" | "service";
export type WebVitalMetricName = "CLS" | "FCP" | "INP" | "LCP" | "TTFB";
export type WebVitalRating = "good" | "needs-improvement" | "poor";
export type ClientErrorSource = "window.error" | "unhandledrejection" | "error_boundary";

export interface LatencyMetrics {
  requests: number;
  errors4xx: number;
  errors5xx: number;
  slowRequests: number;
  sampleCount: number;
  p50Ms: number | null;
  p95Ms: number | null;
  p99Ms: number | null;
  avgMs: number | null;
  maxMs: number | null;
}

export interface RouteMetricRow {
  route: string;
  group: ObservabilityGroup;
  requests: number;
  errors: number;
  slowRequests: number;
  sampleCount: number;
  p50Ms: number | null;
  p95Ms: number | null;
  maxMs: number | null;
}

export interface SpanRecord {
  spanId: string;
  parentSpanId: string | null;
  name: string;
  offsetMs: number;
  durationMs: number;
  status: "ok" | "error";
}

export interface TraceRecord {
  schemaVersion: 1;
  ts: string;
  tsMs: number;
  requestId: string;
  traceId: string;
  spanId: string;
  parentSpanId: string | null;
  method: string;
  route: string;
  routeGroup: ObservabilityGroup;
  status: number;
  durationMs: number;
  reason: string;
  errorCode: string | null;
  spans: SpanRecord[];
}

export interface ConfigSummary {
  logLevel: LogLevel;
  logLevelSource: OverrideSource;
  logToFile: boolean;
  logToStderr: boolean;
  slowRequestMs: number;
  slowRequestMsSource: OverrideSource;
  telemetryEnabled: boolean;
  telemetrySource: OverrideSource;
  logsDisplayDir: string;
}

export interface StorageSummary {
  serverLogBytes: number;
  tracesLogBytes: number;
  telemetryLogBytes: number;
  totalBytes: number;
  includesRotated: boolean;
}

export interface WebVitalStat {
  count: number;
  latest: number;
  p75: number;
  rating: WebVitalRating;
}

export interface RecentClientError {
  tsMs: number;
  route: string;
  errorName: string;
  message: string;
  source: ClientErrorSource;
  component: string | null;
}

export interface TelemetrySummary {
  enabled: boolean;
  acceptedTotal: number;
  droppedTotal: number;
  rateLimitedTotal: number;
  byEvent: Record<string, number>;
  errorTotal: number;
  recentErrors: RecentClientError[];
  webVitals: Partial<Record<WebVitalMetricName, WebVitalStat>>;
}

export interface ObservabilitySummaryResponse {
  ok: boolean;
  schemaVersion: 1;
  available: boolean;
  mockOnly: boolean;
  sampledAt: number;
  service: {
    pid: number;
    port: number;
    python: string;
    uptimeSec: number;
  };
  config: ConfigSummary;
  storage: StorageSummary;
  metrics: {
    overall: LatencyMetrics;
    byGroup: Record<ObservabilityGroup, LatencyMetrics>;
    topSlowRoutes: RouteMetricRow[];
  };
  recentTraces: TraceRecord[];
  telemetry: TelemetrySummary;
}

export interface ObservabilityConfigResponse {
  ok: boolean;
  schemaVersion: 1;
  mockOnly: boolean;
  telemetryEnabled: boolean;
  telemetrySource: OverrideSource;
  logLevel: LogLevel;
  logLevelSource: OverrideSource;
  slowRequestMs: number;
  slowRequestMsSource: OverrideSource;
}

export type OverridableSettingKey = "logLevel" | "telemetryEnabled" | "slowRequestMs";

export interface ObservabilitySettingsPatch {
  telemetryEnabled?: boolean;
  logLevel?: LogLevel;
  slowRequestMs?: number;
}

export interface ObservabilitySettingsResponse {
  ok: boolean;
  config: ConfigSummary;
  backupPath: string | null;
  overriddenFields: OverridableSettingKey[];
}

export type ObservabilityScalar = string | number | boolean;

export interface ObservabilityEventItem {
  event:
    | "ui.app_boot"
    | "ui.route_view"
    | "ui.action"
    | "ui.web_vital"
    | "ui.error"
    | "ui.api_error"
    | "ui.slow_interaction";
  tsMs: number;
  route: string;
  requestId?: string;
  traceId?: string;
  props: Record<string, ObservabilityScalar>;
}

export interface ObservabilityEventPayload {
  schemaVersion: 1;
  clientSessionId: string;
  locale: "en" | "zh-CN";
  theme: "paper" | "dark-film";
  events: ObservabilityEventItem[];
}

export interface ObservabilityEventsResponse {
  ok: boolean;
  mockOnly?: boolean;
  accepted: number;
  dropped: number;
  telemetryEnabled: boolean;
  rateLimited?: boolean;
}

export interface ObservabilityExportTruncated {
  logs?: boolean;
  traces?: boolean;
  telemetry?: boolean;
  summary?: boolean;
}

export interface ObservabilityExportResult {
  filename: string;
  bytes: number;
  mockOnly: boolean;
  truncated: ObservabilityExportTruncated;
}

export class ObservabilityApiError extends Error {
  status: number;
  code?: string;
  serverMessage?: string;
  constructor(message: string, opts: { status: number; code?: string; serverMessage?: string }) {
    super(message);
    this.name = "ObservabilityApiError";
    this.status = opts.status;
    this.code = opts.code;
    this.serverMessage = opts.serverMessage;
  }
}

const VALID_REQUEST_ID_RE = /^[A-Za-z0-9._-]{8,64}$/;
const STRICT_OUTBOUND_TRACEPARENT_RE = /^00-([0-9a-f]{32})-([0-9a-f]{16})-01$/;
const VALID_RESPONSE_TRACEPARENT_RE = /^00-([0-9a-f]{32})-([0-9a-f]{16})-(?:00|01)$/;

const VALID_LOG_LEVELS = new Set<LogLevel>(["DEBUG", "INFO", "WARNING", "ERROR"]);
const VALID_OVERRIDE_SOURCES = new Set<OverrideSource>(["cli", "env", "file", "default"]);
const VALID_OVERRIDABLE_FIELDS = new Set<OverridableSettingKey>([
  "logLevel",
  "telemetryEnabled",
  "slowRequestMs",
]);
const EXACT_API_ROUTES = new Set([
  "/api/health",
  "/api/architecture",
  "/api/recent-work",
  "/api/recent-work/session",
  "/api/replay",
  "/api/replay/links",
  "/api/replay/source",
  "/api/conversations",
  "/api/conversations/sync",
  "/api/conversations/compactions",
  "/api/conversations/recap",
  "/api/answers/session",
  "/api/activity",
  "/api/activity/preview",
  "/api/activity/failures",
  "/api/usage",
  "/api/usage/day",
  "/api/usage/summary",
  "/api/usage/pricing",
  "/api/checkup",
  "/api/checkup/run",
  "/api/checkup/suppress",
  "/api/checkup/unsuppress",
  "/api/checkup/handoff",
  "/api/attention",
  "/api/attention/ignore",
  "/api/postmortem/draft",
  "/api/observer/status",
  "/api/observer/install",
  "/api/observer/uninstall",
  "/api/observer/consume",
  "/api/bridge/capabilities",
  "/api/bridge/snapshot",
  "/api/bridge/focus",
  "/api/snapshot",
  "/api/manage/inventory",
  "/api/manage/usage-telemetry",
  "/api/skills/inspect",
  "/api/skills/install",
  "/api/skills/mounts",
  "/api/skills/sync-copies",
  "/api/skills/uninstall",
  "/api/skills/check-update",
  "/api/skills/update",
  "/api/hooks/save",
  "/api/rules/save",
  "/api/health/fix",
  "/api/health/fix-batch",
  "/api/bundle/export",
  "/api/bundle/import",
  "/api/workspace-artifacts",
  "/api/preview",
  "/api/matters",
  "/api/matters/learning",
  "/api/matters/playbooks",
  "/api/matters/discover",
  "/api/matters/import",
  "/api/intake",
]);

const MATTER_GOAL_ACTIONS = new Set([
  "goal",
  "goal-enable",
  "goal-bind",
  "goal-save",
  "goal-unbind",
  "side-effects",
  "side-effects-decide",
]);

const VALID_GROUPS: readonly ObservabilityGroup[] = ["overview", "sessions", "matters", "config", "service"];
const VALID_VITAL_KEYS = new Set<WebVitalMetricName>(["CLS", "FCP", "INP", "LCP", "TTFB"]);
const VALID_VITAL_RATINGS = new Set<WebVitalRating>(["good", "needs-improvement", "poor"]);
const VALID_ERROR_SOURCES = new Set<ClientErrorSource>([
  "window.error",
  "unhandledrejection",
  "error_boundary",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function isValidLogLevel(value: unknown): value is LogLevel {
  return typeof value === "string" && VALID_LOG_LEVELS.has(value as LogLevel);
}

export function isValidOverrideSource(value: unknown): value is OverrideSource {
  return typeof value === "string" && VALID_OVERRIDE_SOURCES.has(value as OverrideSource);
}

export function isValidConfigSummary(value: unknown): value is ConfigSummary {
  if (!isRecord(value)) return false;
  return (
    isValidLogLevel(value.logLevel) &&
    isValidOverrideSource(value.logLevelSource) &&
    typeof value.logToFile === "boolean" &&
    typeof value.logToStderr === "boolean" &&
    typeof value.slowRequestMs === "number" &&
    Number.isFinite(value.slowRequestMs) &&
    isValidOverrideSource(value.slowRequestMsSource) &&
    typeof value.telemetryEnabled === "boolean" &&
    isValidOverrideSource(value.telemetrySource) &&
    typeof value.logsDisplayDir === "string"
  );
}

function isValidLatencyMetrics(value: unknown): value is LatencyMetrics {
  if (!isRecord(value)) return false;
  const nullableNum = (v: unknown) => v === null || (typeof v === "number" && Number.isFinite(v));
  return (
    typeof value.requests === "number" &&
    typeof value.errors4xx === "number" &&
    typeof value.errors5xx === "number" &&
    typeof value.slowRequests === "number" &&
    typeof value.sampleCount === "number" &&
    nullableNum(value.p50Ms) &&
    nullableNum(value.p95Ms) &&
    nullableNum(value.p99Ms) &&
    nullableNum(value.avgMs) &&
    nullableNum(value.maxMs)
  );
}

export function isValidObservabilityConfigResponse(value: unknown): value is ObservabilityConfigResponse {
  if (!isRecord(value)) return false;
  return (
    value.ok === true &&
    value.schemaVersion === 1 &&
    typeof value.mockOnly === "boolean" &&
    typeof value.telemetryEnabled === "boolean" &&
    isValidOverrideSource(value.telemetrySource) &&
    isValidLogLevel(value.logLevel) &&
    isValidOverrideSource(value.logLevelSource) &&
    typeof value.slowRequestMs === "number" &&
    Number.isFinite(value.slowRequestMs) &&
    isValidOverrideSource(value.slowRequestMsSource)
  );
}

function isValidSpanRecord(value: unknown): value is SpanRecord {
  if (!isRecord(value)) return false;
  return (
    typeof value.spanId === "string" &&
    (value.parentSpanId === null || typeof value.parentSpanId === "string") &&
    typeof value.name === "string" &&
    typeof value.offsetMs === "number" &&
    Number.isFinite(value.offsetMs) &&
    typeof value.durationMs === "number" &&
    Number.isFinite(value.durationMs) &&
    (value.status === "ok" || value.status === "error")
  );
}

function isValidTraceRecord(value: unknown): value is TraceRecord {
  if (!isRecord(value)) return false;
  return (
    value.schemaVersion === 1 &&
    typeof value.ts === "string" &&
    typeof value.tsMs === "number" &&
    Number.isFinite(value.tsMs) &&
    typeof value.requestId === "string" &&
    typeof value.traceId === "string" &&
    typeof value.spanId === "string" &&
    (value.parentSpanId === null || typeof value.parentSpanId === "string") &&
    typeof value.method === "string" &&
    typeof value.route === "string" &&
    typeof value.routeGroup === "string" &&
    VALID_GROUPS.includes(value.routeGroup as ObservabilityGroup) &&
    typeof value.status === "number" &&
    Number.isFinite(value.status) &&
    typeof value.durationMs === "number" &&
    Number.isFinite(value.durationMs) &&
    typeof value.reason === "string" &&
    (value.errorCode === null || typeof value.errorCode === "string") &&
    Array.isArray(value.spans) &&
    value.spans.every(isValidSpanRecord)
  );
}

function isValidWebVitalStat(value: unknown): value is WebVitalStat {
  if (!isRecord(value)) return false;
  return (
    typeof value.count === "number" &&
    Number.isFinite(value.count) &&
    typeof value.latest === "number" &&
    Number.isFinite(value.latest) &&
    typeof value.p75 === "number" &&
    Number.isFinite(value.p75) &&
    typeof value.rating === "string" &&
    VALID_VITAL_RATINGS.has(value.rating as WebVitalRating)
  );
}

function isValidRecentClientError(value: unknown): value is RecentClientError {
  if (!isRecord(value)) return false;
  return (
    typeof value.tsMs === "number" &&
    Number.isFinite(value.tsMs) &&
    typeof value.route === "string" &&
    typeof value.errorName === "string" &&
    typeof value.message === "string" &&
    typeof value.source === "string" &&
    VALID_ERROR_SOURCES.has(value.source as ClientErrorSource) &&
    (value.component === null || typeof value.component === "string")
  );
}

export function isValidObservabilitySummaryResponse(value: unknown): value is ObservabilitySummaryResponse {
  if (!isRecord(value)) return false;
  if (
    value.ok !== true ||
    value.schemaVersion !== 1 ||
    typeof value.available !== "boolean" ||
    typeof value.mockOnly !== "boolean" ||
    typeof value.sampledAt !== "number" ||
    !Number.isFinite(value.sampledAt) ||
    !isRecord(value.service) ||
    typeof value.service.pid !== "number" ||
    typeof value.service.port !== "number" ||
    typeof value.service.python !== "string" ||
    typeof value.service.uptimeSec !== "number" ||
    !isValidConfigSummary(value.config) ||
    !isRecord(value.storage) ||
    typeof value.storage.serverLogBytes !== "number" ||
    typeof value.storage.tracesLogBytes !== "number" ||
    typeof value.storage.telemetryLogBytes !== "number" ||
    typeof value.storage.totalBytes !== "number" ||
    typeof value.storage.includesRotated !== "boolean" ||
    !isRecord(value.metrics) ||
    !isValidLatencyMetrics(value.metrics.overall) ||
    !isRecord(value.metrics.byGroup) ||
    !Array.isArray(value.recentTraces) ||
    !isRecord(value.telemetry) ||
    typeof value.telemetry.enabled !== "boolean" ||
    value.telemetry.enabled !== value.config.telemetryEnabled ||
    !Array.isArray(value.telemetry.recentErrors) ||
    !isRecord(value.telemetry.webVitals)
  ) {
    return false;
  }
  const byGroup = value.metrics.byGroup;
  for (const grp of VALID_GROUPS) {
    if (!isValidLatencyMetrics(byGroup[grp])) return false;
  }
  if (!value.recentTraces.every(isValidTraceRecord)) return false;
  if (!value.telemetry.recentErrors.every(isValidRecentClientError)) return false;
  for (const [key, stat] of Object.entries(value.telemetry.webVitals)) {
    if (!VALID_VITAL_KEYS.has(key as WebVitalMetricName)) return false;
    if (!isValidWebVitalStat(stat)) return false;
  }
  return true;
}

export function isValidObservabilitySettingsResponse(value: unknown): value is ObservabilitySettingsResponse {
  if (!isRecord(value)) return false;
  if (value.ok !== true || !isValidConfigSummary(value.config)) return false;
  if (value.backupPath !== null && typeof value.backupPath !== "string") return false;
  if (!Array.isArray(value.overriddenFields)) return false;
  return value.overriddenFields.every(
    (field) => typeof field === "string" && VALID_OVERRIDABLE_FIELDS.has(field as OverridableSettingKey),
  );
}

function randomHex(byteCount: number): string {
  const bytes = new Uint8Array(byteCount);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < byteCount; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  let nonZero = false;
  let out = "";
  for (let i = 0; i < bytes.length; i += 1) {
    if (bytes[i] !== 0) nonZero = true;
    out += bytes[i].toString(16).padStart(2, "0");
  }
  if (!nonZero) {
    return `${"0".repeat(byteCount * 2 - 1)}1`;
  }
  return out;
}

export function generateRequestId(): string {
  return `req_${randomHex(8)}`;
}

export function generateTraceparent(): { traceparent: string; traceId: string; spanId: string } {
  const traceId = randomHex(16);
  const spanId = randomHex(8);
  return {
    traceparent: `00-${traceId}-${spanId}-01`,
    traceId,
    spanId,
  };
}

export function buildCorrelationHeaders(existing?: HeadersInit): {
  headers: Record<string, string>;
  requestId: string;
  traceId: string;
  traceparent: string;
} {
  const normalized = new Headers(existing);

  const rawReqId = (normalized.get("X-Request-Id") || "").trim();
  const requestId = VALID_REQUEST_ID_RE.test(rawReqId) ? rawReqId : generateRequestId();
  normalized.set("X-Request-Id", requestId);

  const rawTp = (normalized.get("traceparent") || "").trim();
  const tpMatch = STRICT_OUTBOUND_TRACEPARENT_RE.exec(rawTp);
  let traceId: string;
  let traceparent: string;
  if (tpMatch && !/^0+$/.test(tpMatch[1]) && !/^0+$/.test(tpMatch[2])) {
    traceId = tpMatch[1];
    traceparent = rawTp;
  } else {
    const generated = generateTraceparent();
    traceId = generated.traceId;
    traceparent = generated.traceparent;
  }
  normalized.set("traceparent", traceparent);

  const headers: Record<string, string> = {};
  normalized.forEach((value, key) => {
    headers[key] = value;
  });
  return { headers, requestId, traceId, traceparent };
}

export function extractResponseCorrelation(
  res: Response | null | undefined,
  fallback: { requestId: string; traceId: string },
): { requestId: string; traceId: string } {
  if (!res) return fallback;
  const headerReqId = (res.headers.get("X-Request-Id") || "").trim();
  const requestId = VALID_REQUEST_ID_RE.test(headerReqId) ? headerReqId : fallback.requestId;
  const headerTp = (res.headers.get("traceparent") || "").trim();
  const tpMatch = VALID_RESPONSE_TRACEPARENT_RE.exec(headerTp);
  const traceId =
    tpMatch && !/^0+$/.test(tpMatch[1]) && !/^0+$/.test(tpMatch[2]) ? tpMatch[1] : fallback.traceId;
  return { requestId, traceId };
}

export interface ParsedServerTiming {
  totalMs: number | null;
  spans: Array<{ name: string; durMs: number }>;
}

export function parseServerTimingHeader(headerValue: string | null | undefined): ParsedServerTiming {
  if (!headerValue || !headerValue.trim()) {
    return { totalMs: null, spans: [] };
  }
  const spans: Array<{ name: string; durMs: number }> = [];
  let totalMs: number | null = null;
  const entries = headerValue.split(",");
  for (const rawEntry of entries) {
    const parts = rawEntry
      .split(";")
      .map((p) => p.trim())
      .filter(Boolean);
    if (!parts.length) continue;
    const name = parts[0];
    if (!/^[a-zA-Z0-9_.-]{1,64}$/.test(name)) continue;
    let dur: number | null = null;
    for (let i = 1; i < parts.length; i += 1) {
      const part = parts[i];
      if (part.toLowerCase().startsWith("dur=")) {
        const rawDur = part.slice(4).trim();
        if (!rawDur) continue;
        const num = Number(rawDur);
        if (Number.isFinite(num) && num >= 0) {
          dur = Math.round(num * 10) / 10;
        }
      }
    }
    if (dur === null) continue;
    if (name === "total") {
      totalMs = dur;
    } else {
      spans.push({ name, durMs: dur });
    }
  }
  return { totalMs, spans };
}

function extractUrlPathname(url: string): string {
  const trimmed = (url || "").trim();
  if (!trimmed) return "";
  const hashIdx = trimmed.indexOf("#");
  const noHash = hashIdx >= 0 ? trimmed.slice(0, hashIdx) : trimmed;
  const qIdx = noHash.indexOf("?");
  const noQuery = qIdx >= 0 ? noHash.slice(0, qIdx) : noHash;
  if (noQuery.startsWith("http://") || noQuery.startsWith("https://")) {
    try {
      return new URL(noQuery).pathname;
    } catch {
      return "";
    }
  }
  return noQuery;
}

export function isObservabilityEndpoint(url: string): boolean {
  const path = extractUrlPathname(url);
  return path === "/api/observability" || path.startsWith("/api/observability/");
}

export function normalizeEndpointTemplate(url: string): string | null {
  const path = extractUrlPathname(url).replace(/\/+$/, "") || "/";
  if (!path.startsWith("/api/")) return null;
  if (path === "/api/observability" || path.startsWith("/api/observability/")) return null;
  if (EXACT_API_ROUTES.has(path)) return path;
  if (path.startsWith("/api/sessions/")) return "/api/sessions/:id";
  if (path.startsWith("/api/matters/")) {
    const rest = path.slice("/api/matters/".length);
    const parts = rest.split("/").filter(Boolean);
    if (parts.length === 1) return "/api/matters/:code";
    if (parts.length === 2 && MATTER_GOAL_ACTIONS.has(parts[1])) {
      return "/api/matters/:code/:action";
    }
    return "/api/matters/:code";
  }
  if (path.startsWith("/api/intake/")) return "/api/intake/:action";
  return "/api/unknown";
}

function parseErrorPayload(parsed: unknown): { code?: string; serverMessage?: string } {
  if (!isRecord(parsed)) return {};
  const code = typeof parsed.error === "string" && parsed.error.trim() ? parsed.error.trim() : undefined;
  const serverMessage =
    typeof parsed.message === "string" && parsed.message.trim() ? parsed.message.trim() : undefined;
  return { code, serverMessage };
}

/** Direct uncached fetch for /api/observability/* endpoints (never cached client-side). */
async function requestObservabilityJson<T>(
  url: string,
  opts: {
    method: "GET" | "POST";
    body?: unknown;
    signal?: AbortSignal;
    keepalive?: boolean;
    validate?: (data: unknown) => data is T;
  },
): Promise<T> {
  const baseHeaders: Record<string, string> = { Accept: "application/json" };
  let serialized: string | undefined;
  if (opts.method === "POST") {
    baseHeaders["Content-Type"] = "application/json";
    serialized = JSON.stringify(opts.body ?? {});
  }
  const { headers } = buildCorrelationHeaders(baseHeaders);
  const res = await fetch(url, {
    method: opts.method,
    cache: "no-store",
    keepalive: opts.keepalive,
    headers,
    body: serialized,
    signal: opts.signal,
  });
  const text = await res.text().catch(() => "");
  let parsed: unknown = null;
  if (text.trim()) {
    try {
      parsed = JSON.parse(text);
    } catch (err) {
      if (!res.ok) {
        throw new ObservabilityApiError(`Request failed (HTTP ${res.status})`, { status: res.status });
      }
      throw new ObservabilityApiError(
        `Invalid JSON: ${err instanceof Error ? err.message : String(err)}`,
        { status: res.status, code: "invalid_json" },
      );
    }
  }
  if (!res.ok) {
    const { code, serverMessage } = parseErrorPayload(parsed);
    throw new ObservabilityApiError(serverMessage || code || `Request failed (HTTP ${res.status})`, {
      status: res.status,
      code,
      serverMessage,
    });
  }
  if (opts.validate && !opts.validate(parsed)) {
    throw new ObservabilityApiError("Invalid observability payload", {
      status: res.status,
      code: "invalid_response",
    });
  }
  return parsed as T;
}

export function fetchObservabilityConfig(signal?: AbortSignal): Promise<ObservabilityConfigResponse> {
  return requestObservabilityJson<ObservabilityConfigResponse>("/api/observability/summary?view=config", {
    method: "GET",
    signal,
    validate: isValidObservabilityConfigResponse,
  });
}

export function fetchObservabilitySummary(signal?: AbortSignal): Promise<ObservabilitySummaryResponse> {
  return requestObservabilityJson<ObservabilitySummaryResponse>("/api/observability/summary", {
    method: "GET",
    signal,
    validate: isValidObservabilitySummaryResponse,
  });
}

export function updateObservabilitySettings(
  patch: ObservabilitySettingsPatch,
  signal?: AbortSignal,
): Promise<ObservabilitySettingsResponse> {
  return requestObservabilityJson<ObservabilitySettingsResponse>("/api/observability/settings", {
    method: "POST",
    body: patch,
    signal,
    validate: isValidObservabilitySettingsResponse,
  });
}

export async function postObservabilityEvents(
  payload: ObservabilityEventPayload,
  opts?: { keepalive?: boolean; signal?: AbortSignal },
): Promise<ObservabilityEventsResponse | null> {
  try {
    const res = await requestObservabilityJson<ObservabilityEventsResponse>("/api/observability/events", {
      method: "POST",
      body: payload,
      keepalive: opts?.keepalive ?? true,
      signal: opts?.signal,
    });
    if (!isRecord(res) || res.ok !== true) return null;
    return res;
  } catch {
    return null;
  }
}

function parseDownloadFilename(disposition: string | null): string {
  if (disposition) {
    const match = /filename="?([A-Za-z0-9._-]{1,120})"?/i.exec(disposition);
    if (match?.[1]) return match[1];
  }
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  const stamp = `${now.getUTCFullYear()}${pad(now.getUTCMonth() + 1)}${pad(now.getUTCDate())}-${pad(now.getUTCHours())}${pad(now.getUTCMinutes())}${pad(now.getUTCSeconds())}`;
  return `backread-diagnostics-${stamp}.json`;
}

export async function downloadSanitizedDiagnostics(opts?: {
  logLines?: number;
  traceLimit?: number;
  telemetryLimit?: number;
  signal?: AbortSignal;
}): Promise<ObservabilityExportResult> {
  const params = new URLSearchParams();
  if (opts?.logLines !== undefined) params.set("logLines", String(opts.logLines));
  if (opts?.traceLimit !== undefined) params.set("traceLimit", String(opts.traceLimit));
  if (opts?.telemetryLimit !== undefined) params.set("telemetryLimit", String(opts.telemetryLimit));
  const qs = params.toString();
  const url = qs ? `/api/observability/export?${qs}` : "/api/observability/export";
  const { headers } = buildCorrelationHeaders({ Accept: "application/json" });
  const res = await fetch(url, {
    method: "GET",
    cache: "no-store",
    headers,
    signal: opts?.signal,
  });
  const text = await res.text().catch(() => "");
  if (!res.ok) {
    let parsed: unknown = null;
    try {
      parsed = text.trim() ? JSON.parse(text) : null;
    } catch {
      parsed = null;
    }
    const { code, serverMessage } = parseErrorPayload(parsed);
    throw new ObservabilityApiError(serverMessage || code || `Request failed (HTTP ${res.status})`, {
      status: res.status,
      code,
      serverMessage,
    });
  }

  let mockOnly = false;
  let truncated: ObservabilityExportTruncated = {};
  try {
    const parsed = JSON.parse(text) as {
      ok?: unknown;
      mockOnly?: unknown;
      truncated?: ObservabilityExportTruncated;
    };
    if (!isRecord(parsed) || parsed.ok !== true) {
      throw new ObservabilityApiError("Invalid export response", {
        status: res.status,
        code: "invalid_response",
      });
    }
    mockOnly = parsed.mockOnly === true;
    if (isRecord(parsed.truncated)) {
      truncated = parsed.truncated as ObservabilityExportTruncated;
    }
  } catch (err) {
    if (err instanceof ObservabilityApiError) throw err;
    throw new ObservabilityApiError("Invalid JSON export response", {
      status: res.status,
      code: "invalid_json",
    });
  }

  const filename = parseDownloadFilename(res.headers.get("Content-Disposition"));
  const blob = new Blob([text], { type: "application/json;charset=utf-8" });
  if (typeof document !== "undefined" && typeof URL.createObjectURL === "function") {
    const objectUrl = URL.createObjectURL(blob);
    let link: HTMLAnchorElement | null = null;
    try {
      link = document.createElement("a");
      link.href = objectUrl;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
    } finally {
      link?.remove();
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    }
  }
  return {
    filename,
    bytes: blob.size,
    mockOnly,
    truncated,
  };
}
