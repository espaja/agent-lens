const BOOT_TTL_MS = 5_000;
const STAGING_MAX_MS = 120;

interface BootFetchEntry {
  at: number;
  ac?: AbortController | null;
  p: Promise<{ ok: true; data: unknown } | null>;
  resolved?: { ok: true; data: unknown };
}

type BootStore = Record<string, BootFetchEntry>;

declare global {
  interface Window {
    __BR_BOOT?: BootStore;
  }
}

function getBootStore(): BootStore | null {
  if (typeof window === "undefined") return null;
  const store = window.__BR_BOOT;
  return store && typeof store === "object" ? store : null;
}

function abortController(ac: AbortController | null | undefined): void {
  if (ac && typeof ac.abort === "function" && !ac.signal?.aborted) {
    ac.abort();
  }
}

function isUsablePayload(data: unknown): boolean {
  if (!data || typeof data !== "object") return false;
  if ((data as { ok?: unknown }).ok === false) return false;
  return true;
}

export function hasUrlMockStateParam(search?: string): boolean {
  if (typeof window === "undefined" && search === undefined) return false;
  const qs = search ?? window.location.search ?? "";
  return new URLSearchParams(qs).has("mockState");
}

/* =========================================================================
   1. Index-HTML Bootstrap Store (`window.__BR_BOOT`)
      Strictly non-`no-store` bootstrap routes only (Guardrail 4).
      One-shot, HTTP 200 only, TTL <= 5s, cleared on nav/mutation.
   ========================================================================= */

export function peekBootFetchPromise(url: string): Promise<unknown> | null {
  const store = getBootStore();
  if (!store) return null;
  const entry = store[url];
  if (!entry) return null;
  if (Date.now() - entry.at > BOOT_TTL_MS) {
    delete store[url];
    abortController(entry.ac);
    return null;
  }
  if (entry.resolved?.ok) return Promise.resolve();
  return entry.p;
}

export function consumeBootFetchSync<T>(url: string): T | null {
  const store = getBootStore();
  if (!store) return null;
  const entry = store[url];
  if (!entry) return null;
  if (Date.now() - entry.at > BOOT_TTL_MS) {
    delete store[url];
    abortController(entry.ac);
    return null;
  }
  if (entry.resolved?.ok) {
    delete store[url];
    return isUsablePayload(entry.resolved.data) ? (entry.resolved.data as T) : null;
  }
  return null;
}

export async function consumeBootFetch<T>(url: string, signal?: AbortSignal): Promise<T | null> {
  if (signal?.aborted) {
    throw new DOMException("The operation was aborted.", "AbortError");
  }
  const store = getBootStore();
  if (!store) return null;
  const entry = store[url];
  if (!entry) return null;
  delete store[url];

  if (Date.now() - entry.at > BOOT_TTL_MS) {
    abortController(entry.ac);
    return null;
  }
  if (entry.resolved?.ok) {
    return isUsablePayload(entry.resolved.data) ? (entry.resolved.data as T) : null;
  }

  if (!signal) {
    const out = await entry.p;
    return out && out.ok && isUsablePayload(out.data) ? (out.data as T) : null;
  }

  return new Promise<T | null>((resolve, reject) => {
    const onAbort = () => {
      abortController(entry.ac);
      reject(new DOMException("The operation was aborted.", "AbortError"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    entry.p.then(
      (out) => {
        signal.removeEventListener("abort", onAbort);
        resolve(out && out.ok && isUsablePayload(out.data) ? (out.data as T) : null);
      },
      () => {
        signal.removeEventListener("abort", onAbort);
        resolve(null);
      },
    );
  });
}

/* =========================================================================
   2. Navigation-Bound Strictly In-Flight Handoffs (ZERO Resolved Caching!)
      - Bound strictly to a monotonic `navToken` (originating navigation).
      - In-flight map entry is DELETED immediately in `.finally()` when HTTP
        completes (NEVER retained in the map after completion!).
      - If a fetch completes inside the short pre-mount `raceShort()` window
        for that exact `navToken`, its single result may be staged into the
        `commitStaging` slot ONLY until `flushCommitStaging(token)` runs
        immediately after that originating mount commits (0 ms post-mount
        retention — impossible for refreshes or later reads to ever reuse!).
      - Requires HTTP 200 and valid JSON payload; discards all errors.
   ========================================================================= */

interface InflightNavEntry {
  token: number;
  ac: AbortController;
  p: Promise<{ ok: true; data: unknown } | null>;
}

interface StagedValue {
  data: unknown;
  at: number;
}

let currentNavToken = 1;
const navInflightStore = new Map<string, InflightNavEntry>();
let commitStagingToken = 0;
let commitStagingMap: Map<string, StagedValue> | null = null;
let commitStagingExpiryTimer: number | null = null;

export function getNavToken(): number {
  return currentNavToken;
}

export function advanceNavToken(): number {
  currentNavToken += 1;
  clearNavHandoffs();
  return currentNavToken;
}

export function clearCommitStaging(expectedToken?: number): void {
  if (expectedToken !== undefined && commitStagingToken !== expectedToken) return;
  if (commitStagingExpiryTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(commitStagingExpiryTimer);
    commitStagingExpiryTimer = null;
  }
  commitStagingMap = null;
  commitStagingToken = 0;
}

export function clearNavHandoffs(): void {
  navInflightStore.forEach((entry) => abortController(entry.ac));
  navInflightStore.clear();
  clearCommitStaging();
}

export function clearBootFetches(): void {
  const store = getBootStore();
  if (store) {
    for (const key of Object.keys(store)) {
      const entry = store[key];
      delete store[key];
      abortController(entry?.ac);
    }
  }
  clearNavHandoffs();
}

export function clearAllBootAndNavFetches(): void {
  currentNavToken += 1;
  clearBootFetches();
}

/**
 * Starts a fresh `cache: "no-store"` fetch bound to `token` (originating nav).
 * - Entry stays in `navInflightStore` ONLY while the HTTP request is in flight.
 * - If it resolves with HTTP 200 while `token` is still active AND before
 *   the originating mount commits, stages it into `commitStagingMap` for that
 *   exact `token` ONLY (wiped immediately upon mount commit / next nav).
 */
export function startNavHandoffFetch(url: string, token: number): Promise<void> {
  if (token !== currentNavToken) return Promise.resolve();
  const prev = navInflightStore.get(url);
  if (prev) {
    navInflightStore.delete(url);
    abortController(prev.ac);
  }
  if (commitStagingToken !== token) {
    clearCommitStaging();
    commitStagingToken = token;
    commitStagingMap = new Map<string, StagedValue>();
  } else if (!commitStagingMap) {
    commitStagingMap = new Map<string, StagedValue>();
  }

  const ac = new AbortController();
  const entry: InflightNavEntry = {
    token,
    ac,
    p: Promise.resolve(null),
  };

  entry.p = fetch(url, {
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal: ac.signal,
  })
    .then(
      (res) => {
        if (res.status !== 200) return null;
        return res.json().then(
          (data) => {
            if (!isUsablePayload(data)) return null;
            // Stage ONLY if this exact navigation is still active, with a hard 120ms expiry cap
            if (token === currentNavToken && commitStagingToken === token && commitStagingMap) {
              commitStagingMap.set(url, { data, at: Date.now() });
              if (typeof window !== "undefined" && commitStagingExpiryTimer === null) {
                commitStagingExpiryTimer = window.setTimeout(() => {
                  commitStagingExpiryTimer = null;
                  clearCommitStaging(token);
                }, STAGING_MAX_MS);
              }
            }
            return { ok: true as const, data };
          },
          () => null,
        );
      },
      () => null,
    )
    .finally(() => {
      // Strictly in-flight ONLY: remove from map immediately upon settlement
      if (navInflightStore.get(url) === entry) {
        navInflightStore.delete(url);
      }
    });

  navInflightStore.set(url, entry);
  return entry.p.then(() => undefined);
}

/**
 * Consumes a staged response for `url` ONLY if it belongs to `currentNavToken`.
 * Deletes the entry immediately (strictly one-shot).
 */
export function consumeNavHandoffSync<T>(url: string, expectedToken?: number): T | null {
  const tok = expectedToken ?? currentNavToken;
  if (tok !== currentNavToken || commitStagingToken !== tok || !commitStagingMap) {
    return null;
  }
  const staged = commitStagingMap.get(url);
  if (!staged) return null;
  commitStagingMap.delete(url);
  if (Date.now() - staged.at > STAGING_MAX_MS) {
    return null;
  }
  return isUsablePayload(staged.data) ? (staged.data as T) : null;
}

/**
 * Consumes either an active in-flight promise OR a just-staged response for
 * `url` bound strictly to `currentNavToken`. Deletes immediately (one-shot).
 */
export async function consumeNavHandoff<T>(
  url: string,
  signal?: AbortSignal,
  expectedToken?: number,
): Promise<T | null> {
  if (signal?.aborted) {
    throw new DOMException("The operation was aborted.", "AbortError");
  }
  const tok = expectedToken ?? currentNavToken;
  if (tok !== currentNavToken) return null;

  const staged = consumeNavHandoffSync<T>(url, tok);
  if (staged !== null) return staged;

  const entry = navInflightStore.get(url);
  if (!entry || entry.token !== tok) return null;
  navInflightStore.delete(url);

  if (!signal) {
    const out = await entry.p;
    // Also remove from staging if it resolved right before we got here
    if (commitStagingToken === tok && commitStagingMap) commitStagingMap.delete(url);
    return out && out.ok && isUsablePayload(out.data) ? (out.data as T) : null;
  }

  return new Promise<T | null>((resolve, reject) => {
    const onAbort = () => {
      abortController(entry.ac);
      reject(new DOMException("The operation was aborted.", "AbortError"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    entry.p.then(
      (out) => {
        signal.removeEventListener("abort", onAbort);
        if (commitStagingToken === tok && commitStagingMap) commitStagingMap.delete(url);
        resolve(out && out.ok && isUsablePayload(out.data) ? (out.data as T) : null);
      },
      () => {
        signal.removeEventListener("abort", onAbort);
        resolve(null);
      },
    );
  });
}

export function consumeBootOrNavSync<T>(url: string, expectedToken?: number): T | null {
  return consumeBootFetchSync<T>(url) ?? consumeNavHandoffSync<T>(url, expectedToken);
}

export async function consumeBootOrNav<T>(
  url: string,
  signal?: AbortSignal,
  expectedToken?: number,
): Promise<T | null> {
  const booted = await consumeBootFetch<T>(url, signal);
  if (booted !== null) return booted;
  return consumeNavHandoff<T>(url, signal, expectedToken);
}

export function raceShort(promise: Promise<unknown>, maxWaitMs = 30): Promise<void> {
  return new Promise<void>((resolve) => {
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      resolve();
    };
    const timer = window.setTimeout(done, maxWaitMs);
    promise.then(done, done);
  });
}
