import { useSyncExternalStore } from "react";
import { hasUrlMockStateParam } from "../api/bootFetch";
import {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  fetchObservabilityConfig,
  isObservabilityEndpoint,
  isValidConfigSummary,
  isValidObservabilityConfigResponse,
  isValidObservabilitySummaryResponse,
  normalizeEndpointTemplate,
  parseServerTimingHeader,
  postObservabilityEvents,
  updateObservabilitySettings,
  type ClientErrorSource,
  type ConfigSummary,
  type LogLevel,
  type ObservabilityEventItem,
  type ObservabilityEventPayload,
  type ObservabilitySettingsResponse,
  type ObservabilitySummaryResponse,
  type OverrideSource,
  type WebVitalMetricName,
  type WebVitalRating,
} from "../api/observabilityClient";

export {
  buildCorrelationHeaders,
  extractResponseCorrelation,
  isObservabilityEndpoint,
  normalizeEndpointTemplate,
  parseServerTimingHeader,
};

export type ConsentState = "unknown" | "enabled" | "disabled";

export type TelemetryActionName =
  | "ask_submit"
  | "theme_change"
  | "locale_change"
  | "checkup_run"
  | "checkup_probe"
  | "bundle_export"
  | "diagnostics_export"
  | "telemetry_toggle"
  | "log_level_change"
  | "session_open"
  | "matter_open"
  | "replay_open"
  | "intake_open"
  | "guide_mode_change";

export interface ObservabilityClientSnapshot {
  consentState: ConsentState;
  configLoaded: boolean;
  mockOnly: boolean;
  urlMockState: boolean;
  telemetryEnabled: boolean;
  telemetrySource: OverrideSource;
  logLevel: LogLevel;
  logLevelSource: OverrideSource;
  slowRequestMs: number;
  slowRequestMsSource: OverrideSource;
  configEpoch: number;
  saving: boolean;
}

const PRE_HANDSHAKE_CAP = 16;
const MAX_QUEUE_SIZE = 100;
const FLUSH_BATCH_SIZE = 20;
const MAX_FLUSH_EVENTS = 50;
const MAX_FLUSH_BYTES = 60 * 1024;
const FLUSH_INTERVAL_MS = 10_000;
const BOOT_HANDSHAKE_DELAY_MS = 1_500;
const SAFE_TOKEN_RE = /^[a-z0-9_.:-]{1,48}$/;
const SAFE_IDENT_RE = /^[A-Za-z0-9_.-]{1,48}$/;
const FALLBACK_CLIENT_ERROR = "Unexpected client error";

const VALID_ACTIONS = new Set<TelemetryActionName>([
  "ask_submit",
  "theme_change",
  "locale_change",
  "checkup_run",
  "checkup_probe",
  "bundle_export",
  "diagnostics_export",
  "telemetry_toggle",
  "log_level_change",
  "session_open",
  "matter_open",
  "replay_open",
  "intake_open",
  "guide_mode_change",
]);

function generateClientSessionId(): string {
  const bytes = new Uint8Array(12);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  let hex = "";
  for (let i = 0; i < bytes.length; i += 1) {
    hex += bytes[i].toString(16).padStart(2, "0");
  }
  return `cs_${hex}`;
}

const clientSessionId = generateClientSessionId();
const utf8Encoder = typeof TextEncoder !== "undefined" ? new TextEncoder() : null;

function utf8ByteLength(text: string): number {
  if (utf8Encoder) return utf8Encoder.encode(text).byteLength;
  if (typeof Blob !== "undefined") return new Blob([text]).size;
  return text.length * 2;
}

function getViewportBucket(): string {
  if (typeof window === "undefined") return "unknown";
  const w = window.innerWidth || 0;
  if (w < 640) return "mobile";
  if (w < 1024) return "tablet";
  if (w < 1440) return "desktop";
  return "wide";
}

function sanitizeSafeToken(raw: string | undefined | null): string | undefined {
  if (!raw) return undefined;
  const cleaned = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_.:-]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 48);
  return SAFE_TOKEN_RE.test(cleaned) ? cleaned : undefined;
}

function sanitizeSafeIdent(raw: string | undefined | null, fallback: string): string {
  if (!raw) return fallback;
  const cleaned = raw
    .trim()
    .replace(/[^A-Za-z0-9_.-]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .slice(0, 48);
  return SAFE_IDENT_RE.test(cleaned) ? cleaned : fallback;
}

/**
 * Maps frontend route identifiers to canonical slash-prefixed routes accepted
 * by backend `lens_data/observability.py` (never including query params).
 */
export function sanitizeSafeRoute(raw: string | undefined | null): string {
  const cleaned = (raw || "").trim().toLowerCase().split("?")[0].split("#")[0];
  if (cleaned === "/" || cleaned === "overview") return "/";
  if (cleaned === "/sessions" || cleaned === "sessions") return "/sessions";
  if (cleaned === "/matters" || cleaned === "matters" || cleaned === "replay" || cleaned === "intake") {
    return "/matters";
  }
  if (cleaned === "/manage" || cleaned === "manage") return "/manage";
  if (cleaned === "/guide" || cleaned === "guide") return "/guide";
  return "/";
}

function isAsciiAlpha(code: number): boolean {
  return (code >= 65 && code <= 90) || (code >= 97 && code <= 122);
}

function isAsciiDigit(code: number): boolean {
  return code >= 48 && code <= 57;
}

function isSchemeChar(code: number): boolean {
  return isAsciiAlpha(code) || isAsciiDigit(code) || code === 43 || code === 45 || code === 46;
}

function isWhitespaceChar(ch: string): boolean {
  return ch === " " || ch === "\t" || ch === "\r" || ch === "\n" || ch === "\f" || ch === "\v";
}

function hasUnsafeIpOrTokenLinear(line: string): boolean {
  const len = line.length;
  let i = 0;
  while (i < len) {
    const ch = line[i];
    const code = line.charCodeAt(i);

    // Path separators, parent traversals, email/stack '@' markers
    if (ch === "/" || ch === "\\" || ch === "@") return true;
    if (ch === "." && i + 1 < len && line[i + 1] === ".") return true;

    // Query string marker followed by non-whitespace
    if (ch === "?" && i + 1 < len && !isWhitespaceChar(line[i + 1])) return true;

    // Scheme/URI/drive/file:line token: identifier immediately followed by ':' and non-whitespace
    // (Allows ordinary error prefixes like "TypeError: Failed to fetch" where ':' is followed by space)
    if (ch === ":" && i > 0 && i + 1 < len && !isWhitespaceChar(line[i + 1])) {
      let k = i - 1;
      while (k >= 0 && isSchemeChar(line.charCodeAt(k))) k -= 1;
      const tokenStart = k + 1;
      if (tokenStart < i && isAsciiAlpha(line.charCodeAt(tokenStart))) {
        return true;
      }
    }

    // Non-loopback IPv4 scan (strictly linear forward scan)
    if (isAsciiDigit(code) && (i === 0 || !isAsciiDigit(line.charCodeAt(i - 1)))) {
      let cursor = i;
      const octets: number[] = [];
      let valid = true;
      for (let part = 0; part < 4; part += 1) {
        if (part > 0) {
          if (cursor >= len || line[cursor] !== ".") {
            valid = false;
            break;
          }
          cursor += 1;
        }
        const start = cursor;
        while (cursor < len && isAsciiDigit(line.charCodeAt(cursor)) && cursor - start < 4) {
          cursor += 1;
        }
        if (cursor === start || cursor - start > 3) {
          valid = false;
          break;
        }
        const num = Number(line.slice(start, cursor));
        if (num < 0 || num > 255) {
          valid = false;
          break;
        }
        octets.push(num);
      }
      if (valid && octets.length === 4 && (cursor >= len || !isAsciiDigit(line.charCodeAt(cursor)))) {
        const isLoopback = octets[0] === 127 && octets[1] === 0 && octets[2] === 0 && octets[3] === 1;
        if (!isLoopback) return true;
        i = cursor;
        continue;
      }
    }

    i += 1;
  }
  return false;
}

function hasStackOrSecretPrefix(line: string): boolean {
  const lower = line.toLowerCase();
  if (lower.startsWith("at ")) return true;
  if (line[0] === "#" && line.length > 1 && isAsciiDigit(line.charCodeAt(1))) return true;
  if (
    lower.includes("bearer ") ||
    lower.includes("basic ") ||
    lower.includes("token ") ||
    line.includes("sk-") ||
    line.includes("ghp_") ||
    line.includes("gho_") ||
    line.includes("github_pat_") ||
    line.includes("AIza") ||
    line.includes("eyJ")
  ) {
    return true;
  }
  return false;
}

/**
 * Single-pass O(N) fail-closed client error sanitizer:
 * drops stack-frame shapes, URI/scheme tokens, filesystem/relative paths (including spaces),
 * query strings, emails, non-loopback IPv4 literals, and secret-like tokens by failing closed
 * to a safe generic summary whenever classification is uncertain.
 */
export function sanitizeClientErrorMessage(raw: unknown): string {
  const str = typeof raw === "string" ? raw : raw instanceof Error ? raw.message : String(raw ?? "");
  if (str.length > 4096) return FALLBACK_CLIENT_ERROR;

  // Extract first non-empty line in O(N)
  let start = 0;
  let firstLine = "";
  while (start < str.length) {
    let end = str.indexOf("\n", start);
    if (end < 0) end = str.length;
    const candidate = str.slice(start, end).trim();
    if (candidate) {
      firstLine = candidate;
      break;
    }
    start = end + 1;
  }

  if (!firstLine || firstLine.length > 512) return FALLBACK_CLIENT_ERROR;
  if (hasStackOrSecretPrefix(firstLine) || hasUnsafeIpOrTokenLinear(firstLine)) {
    return FALLBACK_CLIENT_ERROR;
  }

  // Collapse whitespace linearly
  let normalized = "";
  let inSpace = false;
  let hasAlnum = false;
  for (let i = 0; i < firstLine.length; i += 1) {
    const ch = firstLine[i];
    if (isWhitespaceChar(ch)) {
      if (!inSpace && normalized.length > 0) {
        normalized += " ";
        inSpace = true;
      }
    } else {
      const code = firstLine.charCodeAt(i);
      if (isAsciiAlpha(code) || isAsciiDigit(code)) hasAlnum = true;
      normalized += ch;
      inSpace = false;
    }
  }
  normalized = normalized.trim();
  if (!normalized || !hasAlnum) return FALLBACK_CLIENT_ERROR;

  if (normalized.length <= 120) return normalized;
  const sliced = normalized.slice(0, 117);
  const lastSpace = sliced.lastIndexOf(" ");
  const bounded = lastSpace >= 40 ? sliced.slice(0, lastSpace) : sliced;
  return `${bounded}...`;
}

function roundMs(value: number): number {
  if (!Number.isFinite(value) || value < 0) return 0;
  return Math.round(value * 10) / 10;
}

function rateWebVital(metric: WebVitalMetricName, value: number): WebVitalRating {
  if (metric === "CLS") return value <= 0.1 ? "good" : value <= 0.25 ? "needs-improvement" : "poor";
  if (metric === "FCP") return value <= 1800 ? "good" : value <= 3000 ? "needs-improvement" : "poor";
  if (metric === "LCP") return value <= 2500 ? "good" : value <= 4000 ? "needs-improvement" : "poor";
  if (metric === "INP") return value <= 200 ? "good" : value <= 500 ? "needs-improvement" : "poor";
  return value <= 800 ? "good" : value <= 1800 ? "needs-improvement" : "poor";
}

interface ContextReaders {
  getRoute: () => string;
  getLocale: () => "en" | "zh-CN";
  getTheme: () => "paper" | "dark-film";
}

let contextReaders: ContextReaders = {
  getRoute: () => "/",
  getLocale: () => "en",
  getTheme: () => "paper",
};

let snapshot: ObservabilityClientSnapshot = {
  consentState: "unknown",
  configLoaded: false,
  mockOnly: false,
  urlMockState: typeof window !== "undefined" ? hasUrlMockStateParam() : false,
  telemetryEnabled: false,
  telemetrySource: "default",
  logLevel: "INFO",
  logLevelSource: "default",
  slowRequestMs: 250,
  slowRequestMsSource: "default",
  configEpoch: 0,
  saving: false,
};

const listeners = new Set<() => void>();
const eventQueue: ObservabilityEventItem[] = [];
let flushTimer: number | null = null;
let flushing = false;
let initialized = false;
let bootTracked = false;
let pendingHandshakeTimer: number | null = null;
let pendingIdleHandle: number | null = null;
let inFlightMutations = 0;
let optOutLatch = false;

export interface ObservabilityReadToken {
  epoch: number;
  startedDuringMutation: boolean;
}

function emitSnapshot(next: Partial<ObservabilityClientSnapshot>): void {
  snapshot = { ...snapshot, ...next };
  listeners.forEach((fn) => fn());
}

export function getObservabilityConfigSnapshot(): ObservabilityClientSnapshot {
  return snapshot;
}

export function captureObservabilityReadToken(): ObservabilityReadToken {
  return {
    epoch: snapshot.configEpoch,
    startedDuringMutation: inFlightMutations > 0,
  };
}

export function isObservabilityReadCurrent(token: ObservabilityReadToken): boolean {
  return !token.startedDuringMutation && inFlightMutations === 0 && token.epoch === snapshot.configEpoch;
}

export function subscribeObservabilityConfig(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useObservabilityConfig(): ObservabilityClientSnapshot {
  return useSyncExternalStore(
    subscribeObservabilityConfig,
    getObservabilityConfigSnapshot,
    getObservabilityConfigSnapshot,
  );
}

function clearQueueAndTimer(): void {
  eventQueue.length = 0;
  if (flushTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(flushTimer);
    flushTimer = null;
  }
}

function scheduleFlush(): void {
  if (typeof window === "undefined") return;
  if (snapshot.consentState !== "enabled" || snapshot.mockOnly || hasUrlMockStateParam()) {
    return;
  }
  if (eventQueue.length >= FLUSH_BATCH_SIZE) {
    void flushObservabilityQueue({ keepalive: false });
    return;
  }
  if (flushTimer === null && eventQueue.length > 0) {
    flushTimer = window.setTimeout(() => {
      flushTimer = null;
      void flushObservabilityQueue({ keepalive: false });
    }, FLUSH_INTERVAL_MS);
  }
}

function canAcceptTelemetryNow(): boolean {
  if (typeof window !== "undefined" && hasUrlMockStateParam()) return false;
  if (snapshot.mockOnly) return false;
  return snapshot.consentState === "enabled";
}

function enqueueEvent(item: ObservabilityEventItem): void {
  if (typeof window !== "undefined" && hasUrlMockStateParam()) {
    clearQueueAndTimer();
    return;
  }
  if (snapshot.consentState === "disabled" || snapshot.mockOnly) {
    return;
  }
  const cap = snapshot.consentState === "unknown" ? PRE_HANDSHAKE_CAP : MAX_QUEUE_SIZE;
  if (eventQueue.length >= cap) {
    eventQueue.shift();
  }
  eventQueue.push(item);
  if (snapshot.consentState === "enabled") {
    scheduleFlush();
  }
}

function buildEnvelope(events: ObservabilityEventItem[]): ObservabilityEventPayload {
  return {
    schemaVersion: 1,
    clientSessionId,
    locale: contextReaders.getLocale(),
    theme: contextReaders.getTheme(),
    events,
  };
}

/**
 * Greedily packs up to 50 events while strictly keeping the encoded UTF-8 JSON
 * payload <= 60 KiB. Any single event that alone exceeds 60 KiB is dropped so
 * it can never wedge the flush queue.
 */
function dequeueByteCappedBatch(): ObservabilityEventPayload | null {
  const packed: ObservabilityEventItem[] = [];
  while (eventQueue.length > 0 && packed.length < MAX_FLUSH_EVENTS) {
    const candidate = eventQueue[0];
    const probe = buildEnvelope([...packed, candidate]);
    const byteLen = utf8ByteLength(JSON.stringify(probe));
    if (byteLen <= MAX_FLUSH_BYTES) {
      eventQueue.shift();
      packed.push(candidate);
      continue;
    }
    if (packed.length === 0) {
      eventQueue.shift();
      continue;
    }
    break;
  }
  return packed.length > 0 ? buildEnvelope(packed) : null;
}

export async function flushObservabilityQueue(opts?: { keepalive?: boolean }): Promise<void> {
  if (flushTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(flushTimer);
    flushTimer = null;
  }
  if (!canAcceptTelemetryNow()) {
    if (snapshot.consentState === "disabled" || snapshot.mockOnly || hasUrlMockStateParam()) {
      clearQueueAndTimer();
    }
    return;
  }
  if (flushing || eventQueue.length === 0) return;

  const batch = dequeueByteCappedBatch();
  if (!batch) return;

  if (!canAcceptTelemetryNow()) {
    clearQueueAndTimer();
    return;
  }

  flushing = true;
  try {
    const res = await postObservabilityEvents(batch, { keepalive: opts?.keepalive ?? true });
    if (res && (res.mockOnly === true || res.telemetryEnabled === false)) {
      clearQueueAndTimer();
      emitSnapshot({
        consentState: "disabled",
        mockOnly: res.mockOnly === true ? true : snapshot.mockOnly,
        telemetryEnabled: false,
      });
    }
  } finally {
    flushing = false;
    if (eventQueue.length > 0 && canAcceptTelemetryNow()) {
      scheduleFlush();
    }
  }
}

function applyEffectiveConfig(
  cfg: {
    mockOnly: boolean;
    telemetryEnabled: boolean;
    telemetrySource: OverrideSource;
    logLevel: LogLevel;
    logLevelSource: OverrideSource;
    slowRequestMs: number;
    slowRequestMsSource: OverrideSource;
  },
  readToken: ObservabilityReadToken,
): void {
  if (!isObservabilityReadCurrent(readToken)) return;
  const urlMock = typeof window !== "undefined" ? hasUrlMockStateParam() : false;
  const effectiveEnabled =
    !optOutLatch && cfg.telemetryEnabled === true && cfg.mockOnly === false && !urlMock;
  const nextConsent: ConsentState = effectiveEnabled ? "enabled" : "disabled";

  if (nextConsent === "disabled") {
    clearQueueAndTimer();
  }

  emitSnapshot({
    consentState: nextConsent,
    configLoaded: true,
    mockOnly: cfg.mockOnly,
    urlMockState: urlMock,
    telemetryEnabled: optOutLatch ? false : cfg.telemetryEnabled,
    telemetrySource: cfg.telemetrySource,
    logLevel: cfg.logLevel,
    logLevelSource: cfg.logLevelSource,
    slowRequestMs: cfg.slowRequestMs,
    slowRequestMsSource: cfg.slowRequestMsSource,
  });

  if (nextConsent === "enabled" && eventQueue.length > 0) {
    scheduleFlush();
  }
}

function failClosedHandshake(readToken: ObservabilityReadToken): void {
  if (!isObservabilityReadCurrent(readToken)) return;
  clearQueueAndTimer();
  emitSnapshot({
    consentState: "disabled",
    configLoaded: false,
    telemetryEnabled: false,
  });
}

export function notifyObservabilityReadFailed(readToken: ObservabilityReadToken): void {
  if (!isObservabilityReadCurrent(readToken)) return;
  if (snapshot.consentState === "unknown") {
    failClosedHandshake(readToken);
  }
}

export async function syncObservabilityConfig(signal?: AbortSignal): Promise<void> {
  const urlMock = typeof window !== "undefined" ? hasUrlMockStateParam() : false;
  if (urlMock) {
    clearQueueAndTimer();
    emitSnapshot({
      consentState: "disabled",
      configLoaded: true,
      urlMockState: true,
      telemetryEnabled: false,
    });
    return;
  }
  const readToken = captureObservabilityReadToken();
  if (readToken.startedDuringMutation) return;
  try {
    const cfg = await fetchObservabilityConfig(signal);
    if (!isValidObservabilityConfigResponse(cfg)) {
      failClosedHandshake(readToken);
      return;
    }
    applyEffectiveConfig(cfg, readToken);
  } catch {
    failClosedHandshake(readToken);
  }
}

/**
 * Applies config from a polled summary response ONLY when `readToken`
 * (captured BEFORE starting the summary fetch) is still current and no
 * settings mutation was active when the read started or finished.
 */
export function applySummaryConfig(
  summary: ObservabilitySummaryResponse,
  readToken: ObservabilityReadToken,
): boolean {
  if (!isObservabilityReadCurrent(readToken)) return false;
  if (!isValidObservabilitySummaryResponse(summary)) {
    failClosedHandshake(readToken);
    return false;
  }
  applyEffectiveConfig(
    {
      mockOnly: summary.mockOnly,
      telemetryEnabled: summary.config.telemetryEnabled,
      telemetrySource: summary.config.telemetrySource,
      logLevel: summary.config.logLevel,
      logLevelSource: summary.config.logLevelSource,
      slowRequestMs: summary.config.slowRequestMs,
      slowRequestMsSource: summary.config.slowRequestMsSource,
    },
    readToken,
  );
  return true;
}

function applyConfigSummaryFromMutation(
  config: ConfigSummary,
  mutationStartEpoch: number,
  completionEpoch: number,
  clearLatch: boolean,
): void {
  if (mutationStartEpoch !== snapshot.configEpoch) {
    emitSnapshot({
      configEpoch: completionEpoch,
      saving: inFlightMutations > 0,
    });
    return;
  }
  if (!isValidConfigSummary(config)) {
    clearQueueAndTimer();
    emitSnapshot({
      configEpoch: completionEpoch,
      consentState: "disabled",
      configLoaded: false,
      telemetryEnabled: false,
      saving: inFlightMutations > 0,
    });
    return;
  }
  if (clearLatch) {
    optOutLatch = false;
  }
  const urlMock = typeof window !== "undefined" ? hasUrlMockStateParam() : false;
  const effectiveEnabled =
    !optOutLatch && config.telemetryEnabled === true && snapshot.mockOnly === false && !urlMock;
  const nextConsent: ConsentState = effectiveEnabled ? "enabled" : "disabled";
  if (nextConsent === "disabled") {
    clearQueueAndTimer();
  }
  emitSnapshot({
    configEpoch: completionEpoch,
    consentState: nextConsent,
    configLoaded: true,
    urlMockState: urlMock,
    telemetryEnabled: optOutLatch ? false : config.telemetryEnabled,
    telemetrySource: config.telemetrySource,
    logLevel: config.logLevel,
    logLevelSource: config.logLevelSource,
    slowRequestMs: config.slowRequestMs,
    slowRequestMsSource: config.slowRequestMsSource,
    saving: inFlightMutations > 0,
  });
}

export async function updateTelemetryPreference(enabled: boolean): Promise<ObservabilitySettingsResponse> {
  inFlightMutations += 1;
  const startEpoch = snapshot.configEpoch + 1;
  if (!enabled) {
    // Latch opt-out fail-closed until the user explicitly toggles telemetry ON again.
    optOutLatch = true;
    clearQueueAndTimer();
  }
  emitSnapshot({
    configEpoch: startEpoch,
    saving: true,
    consentState: enabled ? snapshot.consentState : "disabled",
    telemetryEnabled: enabled ? snapshot.telemetryEnabled : false,
  });
  try {
    const res = await updateObservabilitySettings({ telemetryEnabled: enabled });
    inFlightMutations = Math.max(0, inFlightMutations - 1);
    const completionEpoch = snapshot.configEpoch + 1;
    const shouldClearLatch =
      enabled &&
      res.config.telemetryEnabled === true &&
      !res.overriddenFields.includes("telemetryEnabled");
    applyConfigSummaryFromMutation(res.config, startEpoch, completionEpoch, shouldClearLatch);
    if (shouldClearLatch && completionEpoch === snapshot.configEpoch) {
      trackAction("telemetry_toggle", "enabled");
    }
    return res;
  } catch (err) {
    inFlightMutations = Math.max(0, inFlightMutations - 1);
    const completionEpoch = snapshot.configEpoch + 1;
    if (startEpoch === snapshot.configEpoch) {
      // Keep optOutLatch active on ambiguous opt-out error so polling never re-enables.
      emitSnapshot({
        configEpoch: completionEpoch,
        saving: inFlightMutations > 0,
        consentState: enabled && !optOutLatch ? snapshot.consentState : "disabled",
        telemetryEnabled: optOutLatch ? false : snapshot.telemetryEnabled,
      });
    } else {
      emitSnapshot({ configEpoch: completionEpoch, saving: inFlightMutations > 0 });
    }
    throw err;
  }
}

export async function updateLogLevelPreference(logLevel: LogLevel): Promise<ObservabilitySettingsResponse> {
  inFlightMutations += 1;
  const startEpoch = snapshot.configEpoch + 1;
  emitSnapshot({
    configEpoch: startEpoch,
    saving: true,
  });
  try {
    const res = await updateObservabilitySettings({ logLevel });
    inFlightMutations = Math.max(0, inFlightMutations - 1);
    const completionEpoch = snapshot.configEpoch + 1;
    applyConfigSummaryFromMutation(res.config, startEpoch, completionEpoch, false);
    if (!res.overriddenFields.includes("logLevel") && completionEpoch === snapshot.configEpoch) {
      trackAction("log_level_change", res.config.logLevel.toLowerCase());
    }
    return res;
  } catch (err) {
    inFlightMutations = Math.max(0, inFlightMutations - 1);
    const completionEpoch = snapshot.configEpoch + 1;
    emitSnapshot({
      configEpoch: completionEpoch,
      saving: inFlightMutations > 0,
    });
    throw err;
  }
}

export function trackAction(action: TelemetryActionName, target?: string): void {
  if (!VALID_ACTIONS.has(action)) return;
  const props: Record<string, string | number | boolean> = { action };
  const safeTarget = sanitizeSafeToken(target);
  if (safeTarget) props.target = safeTarget;
  enqueueEvent({
    event: "ui.action",
    tsMs: Date.now(),
    route: sanitizeSafeRoute(contextReaders.getRoute()),
    props,
  });
}

export function trackRouteView(
  route: string,
  fromRoute?: string,
  overviewMode?: string,
  durationMs?: number,
): void {
  const props: Record<string, string | number | boolean> = {};
  if (fromRoute) props.fromRoute = sanitizeSafeRoute(fromRoute);
  const safeMode = sanitizeSafeToken(overviewMode);
  if (safeMode) props.overviewMode = safeMode;
  if (typeof durationMs === "number" && Number.isFinite(durationMs) && durationMs >= 0) {
    props.durationMs = roundMs(durationMs);
  }
  enqueueEvent({
    event: "ui.route_view",
    tsMs: Date.now(),
    route: sanitizeSafeRoute(route),
    props,
  });
}

export function trackSlowInteraction(interaction: string, durationMs: number): void {
  const safeInteraction = sanitizeSafeToken(interaction);
  if (!safeInteraction || !Number.isFinite(durationMs) || durationMs < 0) return;
  enqueueEvent({
    event: "ui.slow_interaction",
    tsMs: Date.now(),
    route: sanitizeSafeRoute(contextReaders.getRoute()),
    props: {
      interaction: safeInteraction,
      durationMs: roundMs(durationMs),
    },
  });
}

export function recordClientError(opts: {
  errorName?: string;
  message?: unknown;
  source: ClientErrorSource;
  component?: string;
}): void {
  const props: Record<string, string | number | boolean> = {
    errorName: sanitizeSafeIdent(opts.errorName, "Error"),
    message: sanitizeClientErrorMessage(opts.message),
    source: opts.source,
  };
  if (opts.component) {
    props.component = sanitizeSafeIdent(opts.component, "Unknown");
  }
  enqueueEvent({
    event: "ui.error",
    tsMs: Date.now(),
    route: sanitizeSafeRoute(contextReaders.getRoute()),
    props,
  });
}

export function recordApiError(opts: {
  url: string;
  status: number;
  code?: string;
  durationMs: number;
  requestId?: string;
  traceId?: string;
}): void {
  if (isObservabilityEndpoint(opts.url)) return;
  const endpoint = normalizeEndpointTemplate(opts.url);
  if (!endpoint) return;
  const props: Record<string, string | number | boolean> = {
    endpoint,
    status: Math.max(0, Math.min(599, Math.round(opts.status))),
    durationMs: roundMs(opts.durationMs),
  };
  const safeCode = sanitizeSafeToken(opts.code);
  if (safeCode) props.code = safeCode;
  const item: ObservabilityEventItem = {
    event: "ui.api_error",
    tsMs: Date.now(),
    route: sanitizeSafeRoute(contextReaders.getRoute()),
    props,
  };
  if (opts.requestId && /^[A-Za-z0-9._-]{8,64}$/.test(opts.requestId)) {
    item.requestId = opts.requestId;
  }
  if (opts.traceId && /^[0-9a-f]{32}$/.test(opts.traceId)) {
    item.traceId = opts.traceId;
  }
  enqueueEvent(item);
}

export function isAbortLikeError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const name = (err as { name?: unknown }).name;
  return name === "AbortError";
}

function recordWebVital(metric: WebVitalMetricName, rawValue: number): void {
  if (!Number.isFinite(rawValue) || rawValue < 0) return;
  const value = metric === "CLS" ? Math.round(rawValue * 10_000) / 10_000 : roundMs(rawValue);
  enqueueEvent({
    event: "ui.web_vital",
    tsMs: Date.now(),
    route: sanitizeSafeRoute(contextReaders.getRoute()),
    props: {
      metric,
      value,
      rating: rateWebVital(metric, value),
    },
  });
}

function installWebVitalsObservers(): { reportDeferred: () => void; disconnect: () => void } {
  const noop = () => {
    return;
  };
  if (typeof window === "undefined" || typeof PerformanceObserver !== "function") {
    return { reportDeferred: noop, disconnect: noop };
  }
  const supported = Array.isArray(PerformanceObserver.supportedEntryTypes)
    ? new Set(PerformanceObserver.supportedEntryTypes)
    : new Set<string>();
  const observers: PerformanceObserver[] = [];

  let latestLcp: number | null = null;
  let lcpReported = false;
  let clsTotal = 0;
  let clsObserved = false;
  let clsReported = false;
  let maxInp: number | null = null;
  let inpReported = false;
  let ttfbReported = false;
  let fcpReported = false;

  const tryObserve = (
    entryType: string,
    opts: PerformanceObserverInit,
    cb: (entries: PerformanceEntryList) => void,
  ): void => {
    if (!supported.has(entryType)) return;
    try {
      const obs = new PerformanceObserver((list) => cb(list.getEntries()));
      obs.observe(opts);
      observers.push(obs);
    } catch {
      return;
    }
  };

  if (typeof performance !== "undefined" && typeof performance.getEntriesByType === "function") {
    const navEntries = performance.getEntriesByType("navigation") as PerformanceNavigationTiming[];
    const nav = navEntries[0];
    if (nav && Number.isFinite(nav.responseStart) && nav.responseStart > 0 && !ttfbReported) {
      ttfbReported = true;
      recordWebVital("TTFB", Math.max(0, nav.responseStart - nav.startTime));
    }
  }

  tryObserve("paint", { type: "paint", buffered: true }, (entries) => {
    if (fcpReported) return;
    for (const entry of entries) {
      if (entry.name === "first-contentful-paint") {
        fcpReported = true;
        recordWebVital("FCP", entry.startTime);
        break;
      }
    }
  });

  tryObserve("largest-contentful-paint", { type: "largest-contentful-paint", buffered: true }, (entries) => {
    const last = entries[entries.length - 1];
    if (last && Number.isFinite(last.startTime)) {
      latestLcp = last.startTime;
    }
  });

  tryObserve("layout-shift", { type: "layout-shift", buffered: true }, (entries) => {
    for (const entry of entries) {
      const shift = entry as PerformanceEntry & { value?: number; hadRecentInput?: boolean };
      if (!shift.hadRecentInput && typeof shift.value === "number" && Number.isFinite(shift.value)) {
        clsTotal += shift.value;
        clsObserved = true;
      }
    }
  });

  tryObserve(
    "event",
    { type: "event", buffered: true, durationThreshold: 40 } as PerformanceObserverInit,
    (entries) => {
      for (const entry of entries) {
        const evt = entry as PerformanceEntry & { interactionId?: number };
        if (evt.interactionId && Number.isFinite(entry.duration)) {
          if (maxInp === null || entry.duration > maxInp) {
            maxInp = entry.duration;
          }
        }
      }
    },
  );

  const reportDeferred = () => {
    if (latestLcp !== null && !lcpReported) {
      lcpReported = true;
      recordWebVital("LCP", latestLcp);
    }
    if (clsObserved && !clsReported) {
      clsReported = true;
      recordWebVital("CLS", clsTotal);
    }
    if (maxInp !== null && !inpReported) {
      inpReported = true;
      recordWebVital("INP", maxInp);
    }
  };

  const disconnect = () => {
    for (const obs of observers) {
      obs.disconnect();
    }
  };

  return { reportDeferred, disconnect };
}

export function initObservability(readers: ContextReaders): () => void {
  contextReaders = readers;
  if (typeof window === "undefined") {
    return () => {
      return;
    };
  }
  if (initialized) {
    return () => {
      return;
    };
  }
  initialized = true;

  const urlMock = hasUrlMockStateParam();
  if (urlMock) {
    clearQueueAndTimer();
    emitSnapshot({
      consentState: "disabled",
      configLoaded: true,
      urlMockState: true,
      telemetryEnabled: false,
    });
  } else {
    if (!bootTracked) {
      bootTracked = true;
      const bootMs = typeof performance !== "undefined" ? roundMs(performance.now()) : 0;
      enqueueEvent({
        event: "ui.app_boot",
        tsMs: Date.now(),
        route: sanitizeSafeRoute(contextReaders.getRoute()),
        props: {
          locale: contextReaders.getLocale(),
          theme: contextReaders.getTheme(),
          bootMs,
          viewportBucket: getViewportBucket(),
        },
      });
    }

    const triggerHandshake = () => {
      pendingHandshakeTimer = null;
      pendingIdleHandle = null;
      void syncObservabilityConfig();
    };
    const ric = (
      window as Window & {
        requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      }
    ).requestIdleCallback;
    if (typeof ric === "function") {
      pendingIdleHandle = ric(triggerHandshake, { timeout: BOOT_HANDSHAKE_DELAY_MS });
    } else {
      pendingHandshakeTimer = window.setTimeout(triggerHandshake, BOOT_HANDSHAKE_DELAY_MS);
    }
  }

  const onWindowError = (event: ErrorEvent) => {
    const err = event.error;
    recordClientError({
      errorName: err instanceof Error ? err.name : "Error",
      message: err instanceof Error ? err.message : event.message || "Uncaught error",
      source: "window.error",
    });
  };

  const onUnhandledRejection = (event: PromiseRejectionEvent) => {
    const reason = event.reason;
    if (isAbortLikeError(reason)) return;
    recordClientError({
      errorName: reason instanceof Error ? reason.name : "UnhandledRejection",
      message: reason instanceof Error ? reason.message : reason ?? "Unhandled promise rejection",
      source: "unhandledrejection",
    });
  };

  const vitals = installWebVitalsObservers();

  const onVisibilityChange = () => {
    if (document.hidden) {
      vitals.reportDeferred();
      void flushObservabilityQueue({ keepalive: true });
    }
  };

  const onPageHide = () => {
    vitals.reportDeferred();
    void flushObservabilityQueue({ keepalive: true });
  };

  window.addEventListener("error", onWindowError);
  window.addEventListener("unhandledrejection", onUnhandledRejection);
  document.addEventListener("visibilitychange", onVisibilityChange);
  window.addEventListener("pagehide", onPageHide);

  return () => {
    initialized = false;
    window.removeEventListener("error", onWindowError);
    window.removeEventListener("unhandledrejection", onUnhandledRejection);
    document.removeEventListener("visibilitychange", onVisibilityChange);
    window.removeEventListener("pagehide", onPageHide);
    vitals.disconnect();
    if (pendingHandshakeTimer !== null) {
      window.clearTimeout(pendingHandshakeTimer);
      pendingHandshakeTimer = null;
    }
    const cic = (window as Window & { cancelIdleCallback?: (id: number) => void }).cancelIdleCallback;
    if (pendingIdleHandle !== null && typeof cic === "function") {
      cic(pendingIdleHandle);
      pendingIdleHandle = null;
    }
  };
}
