import { useCallback, useEffect, useSyncExternalStore, type ComponentType } from "react";
import type { TopNavRoute } from "./components/BountyTopBar";

export type RouteChunkKey =
  | "ask"
  | "overview"
  | "overview-recent"
  | "overview-activity"
  | "overview-usage"
  | "usage-drawer"
  | "usage-cmdk"
  | "matters"
  | "matter-goal-panel"
  | "matter-relations-map"
  | "replay"
  | "intake"
  | "sessions"
  | "sessions-workspace"
  | "manage"
  | "manage-modals"
  | "guide";

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type AnyComponent = ComponentType<any>;

const LOADERS: Record<RouteChunkKey, () => Promise<AnyComponent>> = {
  ask: () => import("./components/ask/AskWorkspace").then((m) => m.AskWorkspace),
  overview: () => import("./components/Overview").then((m) => m.Overview),
  "overview-recent": () => import("./components/LiveRecent").then((m) => m.LiveRecent),
  "overview-activity": () => import("./components/OverviewActivity").then((m) => m.OverviewActivity),
  "overview-usage": () => import("./components/usage/UsageDashboard").then((m) => m.UsageDashboard),
  "usage-drawer": () =>
    import("./components/usage/RequestDetailDrawer").then((m) => m.RequestDetailDrawer),
  "usage-cmdk": () =>
    import("./components/usage/primitives/UsageCommandPalette").then((m) => m.UsageCommandPalette),
  matters: () => import("./components/MattersView").then((m) => m.MattersView),
  "matter-goal-panel": () =>
    import("./components/goals/MatterGoalPanel").then((m) => m.MatterGoalPanel),
  "matter-relations-map": () =>
    import("./components/MatterRelationsMap").then((m) => m.MatterRelationsMap),
  replay: () => import("./components/ReplayView").then((m) => m.ReplayView),
  intake: () => import("./components/intake/IntakeView").then((m) => m.IntakeView),
  sessions: () => import("./components/ConversationArchive").then((m) => m.ConversationArchive),
  "sessions-workspace": () =>
    import("./components/SessionsWorkspace").then((m) => m.SessionsWorkspace),
  manage: () => import("./components/ManageView").then((m) => m.ManageView),
  "manage-modals": () =>
    import("./components/manage/ManageModals").then((m) => m.ManageModalContent),
  guide: () => import("./components/GuideView").then((m) => m.GuideView),
};

const resolvedCache = new Map<RouteChunkKey, AnyComponent>();
const inflightCache = new Map<RouteChunkKey, Promise<AnyComponent>>();
const chunkErrors = new Map<RouteChunkKey, string>();
const registryListeners = new Set<() => void>();

function notifyRegistryListeners(): void {
  registryListeners.forEach((fn) => fn());
}

function subscribeRegistry(listener: () => void): () => void {
  registryListeners.add(listener);
  return () => {
    registryListeners.delete(listener);
  };
}

export function resolveRoute(pathname: string): TopNavRoute {
  const c = (pathname || "/").replace(/\/+$/, "") || "/";
  if (c === "/matters" || c.startsWith("/matters/")) return "matters";
  if (c === "/sessions" || c.startsWith("/sessions/")) return "sessions";
  if (c === "/manage" || c.startsWith("/manage/")) return "manage";
  if (c === "/guide" || c.startsWith("/guide/")) return "guide";
  return "overview";
}

export function isQuestionView(search: string): boolean {
  const params = new URLSearchParams(search);
  const view = params.get("view")?.trim().toLowerCase();
  return view === "ask" || view === "run" || (!view && !params.has("mockState"));
}

export function resolveRouteChunkKeys(pathname: string, search: string): RouteChunkKey[] {
  const route = resolveRoute(pathname);
  const params = new URLSearchParams(search || "");
  const mockState = params.get("mockState")?.trim() || null;

  if (route === "overview") {
    if (isQuestionView(search)) return ["ask"];
    const view = params.get("view")?.trim().toLowerCase();
    if (view === "usage") return ["overview", "overview-usage"];
    if (view === "activity" || mockState) return ["overview", "overview-activity"];
    return ["overview", "overview-recent"];
  }
  if (route === "matters") {
    if (params.has("replay") && !mockState) return ["replay"];
    if (params.get("view")?.trim() === "intake") return ["intake"];
    if (params.get("matter")?.trim()) return ["matters", "matter-goal-panel"];
    return ["matters"];
  }
  if (route === "sessions") {
    if (params.get("diagnose")?.trim() === "1" || mockState) {
      return ["sessions", "sessions-workspace"];
    }
    return ["sessions"];
  }
  return [route];
}

export function getLoadedRouteChunk(key: RouteChunkKey): AnyComponent | null {
  return resolvedCache.get(key) ?? null;
}

export function areRouteChunksLoaded(keys: readonly RouteChunkKey[]): boolean {
  for (let i = 0; i < keys.length; i++) {
    if (!resolvedCache.has(keys[i])) return false;
  }
  return true;
}

export function loadRouteChunk(key: RouteChunkKey): Promise<AnyComponent> {
  const cached = resolvedCache.get(key);
  if (cached) return Promise.resolve(cached);
  const inflight = inflightCache.get(key);
  if (inflight) return inflight;
  if (chunkErrors.has(key)) {
    chunkErrors.delete(key);
    notifyRegistryListeners();
  }
  const promise = LOADERS[key]()
    .then((comp) => {
      resolvedCache.set(key, comp);
      chunkErrors.delete(key);
      inflightCache.delete(key);
      notifyRegistryListeners();
      return comp;
    })
    .catch((err) => {
      // Never cache failed chunk loads; surface recoverable error state
      inflightCache.delete(key);
      chunkErrors.set(key, err instanceof Error && err.message ? err.message : "chunk_load_failed");
      notifyRegistryListeners();
      throw err;
    });
  inflightCache.set(key, promise);
  return promise;
}

export function clearRouteChunkError(key: RouteChunkKey): void {
  if (chunkErrors.delete(key)) {
    notifyRegistryListeners();
  }
}

export function preloadRoute(route: TopNavRoute, search = ""): Promise<unknown> {
  const path =
    route === "overview"
      ? "/"
      : route === "matters"
        ? "/matters"
        : route === "sessions"
          ? "/sessions"
          : route === "manage"
            ? "/manage"
            : "/guide";
  const keys = resolveRouteChunkKeys(path, search);
  return Promise.all(keys.map((k) => loadRouteChunk(k).catch(() => undefined)));
}

export function preloadOverviewMode(mode: "recent" | "activity" | "usage"): Promise<unknown> {
  const key: RouteChunkKey =
    mode === "recent"
      ? "overview-recent"
      : mode === "usage"
        ? "overview-usage"
        : "overview-activity";
  return loadRouteChunk(key).catch(() => undefined);
}

/**
 * Resolves the initial route (and active Overview sub-view) BEFORE React mounts
 * so the first render is 100% synchronous with ZERO `<Suspense>` fallback throttle.
 */
export async function loadInitialRoute(pathname: string, search: string): Promise<void> {
  const keys = resolveRouteChunkKeys(pathname, search);
  await Promise.all(keys.map((k) => loadRouteChunk(k).catch(() => undefined)));
}

let postSettlePreloadScheduled = false;
let postSettleTimer: number | null = null;
const IDLE_PRELOAD_KEYS: readonly RouteChunkKey[] = [
  "overview",
  "overview-recent",
  "overview-activity",
  "overview-usage",
  "matters",
  "sessions",
  "manage",
];

export function notifyRouteSettled(): void {
  if (typeof window === "undefined" || postSettlePreloadScheduled) return;
  postSettlePreloadScheduled = true;
  // Preload static immutable sibling JS chunks (never API data!) after 1200ms idle
  // quiescence so initial route measurement and targeted hover clicks stay uncontended.
  postSettleTimer = window.setTimeout(() => {
    postSettleTimer = null;
    for (let i = 0; i < IDLE_PRELOAD_KEYS.length; i++) {
      const k = IDLE_PRELOAD_KEYS[i];
      if (!resolvedCache.has(k) && !inflightCache.has(k)) {
        void loadRouteChunk(k).catch(() => undefined);
      }
    }
  }, 1_200);
}

export function cancelPendingPostSettlePreload(): void {
  if (postSettleTimer !== null) {
    window.clearTimeout(postSettleTimer);
    postSettleTimer = null;
    postSettlePreloadScheduled = false;
  }
}

export function useRouteChunk(key: RouteChunkKey | null): AnyComponent | null {
  return useRouteChunkState(key).Component;
}

export function useRouteChunkState(key: RouteChunkKey | null): {
  Component: AnyComponent | null;
  error: string | null;
  retry: () => void;
} {
  const Component = useSyncExternalStore(
    subscribeRegistry,
    () => (key ? (resolvedCache.get(key) ?? null) : null),
    () => null,
  );
  const error = useSyncExternalStore(
    subscribeRegistry,
    () => (key ? (chunkErrors.get(key) ?? null) : null),
    () => null,
  );

  useEffect(() => {
    if (!key || resolvedCache.has(key) || chunkErrors.has(key)) return;
    void loadRouteChunk(key).catch(() => undefined);
  }, [key]);

  const retry = useCallback(() => {
    if (!key) return;
    chunkErrors.delete(key);
    notifyRegistryListeners();
    void loadRouteChunk(key).catch(() => {
      // Chromium caches rejected ES module URLs in the per-document module map;
      // fall back to a full navigation reload at the already-pushed URL to recover cleanly.
      if (typeof window !== "undefined") {
        window.location.reload();
      }
    });
  }, [key]);

  return { Component, error, retry };
}
