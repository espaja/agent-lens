import { StrictMode } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import "./styles/obsidian.css";
import "./styles/canvas-session.css";
import "./styles/controls.css";
import "./styles/manage.css";
import "./styles/tactile.css";
import "./styles/matters.css";
import "./styles/intake.css";
import "./styles/overview.css";
import "./styles/attention.css";
import "./styles/usage.css";
import "./styles/recent-work.css";
import "./styles/reading-story.css";
import "./styles/session-page.css";
import "./styles/replay.css";
import { App } from "./App";
import {
  clearCommitStaging,
  getNavToken,
  hasUrlMockStateParam,
  peekBootFetchPromise,
  raceShort,
  startNavHandoffFetch,
} from "./api/bootFetch";
import { loadInitialRoute, resolveRoute } from "./routeRegistry";

const USAGE_PREFS_KEY = "backread-usage-prefs-v1";

function readBootUsageRange(): string {
  try {
    const raw = window.localStorage?.getItem(USAGE_PREFS_KEY);
    if (!raw) return "7d";
    const parsed = JSON.parse(raw) as { range?: string };
    return parsed?.range && typeof parsed.range === "string" ? parsed.range : "7d";
  } catch (err) {
    document.documentElement.dataset.usagePrefsFallback =
      err instanceof Error ? err.name : "storage_unavailable";
    return "7d";
  }
}

function kickInitialRouteFetches(
  pathname: string,
  search: string,
  navToken: number,
): { promise: Promise<unknown>; maxWaitMs: number } | null {
  if (hasUrlMockStateParam(search)) return null;
  const params = new URLSearchParams(search || "");
  const route = resolveRoute(pathname);
  if (route === "overview") {
    const view = params.get("view")?.trim().toLowerCase();
    const checkupP = startNavHandoffFetch("/api/checkup", navToken);
    if (view === "usage") {
      const range = readBootUsageRange();
      const usageP = startNavHandoffFetch(
        `/api/usage?range=${encodeURIComponent(range)}&limit=50`,
        navToken,
      );
      return { promise: Promise.all([usageP, checkupP]), maxWaitMs: 45 };
    }
    if (view === "activity") {
      // Kick bridge capabilities in parallel without delaying initial Activity mount;
      // /api/matters is already started by __BR_BOOT in index.html
      void startNavHandoffFetch("/api/bridge/capabilities", navToken);
      const mattersP =
        peekBootFetchPromise("/api/matters") ?? startNavHandoffFetch("/api/matters", navToken);
      return {
        promise: Promise.all([
          startNavHandoffFetch("/api/activity", navToken),
          startNavHandoffFetch("/api/attention", navToken),
          mattersP,
          checkupP,
        ]),
        maxWaitMs: 45,
      };
    }
    // Default Recent Work: await in-flight __BR_BOOT for up to 25 ms so warm reloads mount in 1 pass
    const recentBoot = peekBootFetchPromise("/api/recent-work?view=reading");
    if (recentBoot) {
      return { promise: Promise.all([recentBoot, checkupP]), maxWaitMs: 25 };
    }
    return null;
  }
  if (route === "sessions") {
    if (params.get("diagnose")?.trim() !== "1" && !params.get("ref")?.trim()) {
      // Only block mount on primary conversations list; matters & replay links stay in __BR_BOOT
      const convBoot = peekBootFetchPromise("/api/conversations?q=&app=&system=0&offset=0");
      if (convBoot) {
        return { promise: convBoot, maxWaitMs: 35 };
      }
    }
    return null;
  }
  if (route === "matters") {
    if (!params.has("replay") && params.get("view")?.trim() !== "intake") {
      const matBoot = peekBootFetchPromise("/api/matters");
      if (matBoot) {
        return { promise: matBoot, maxWaitMs: 20 };
      }
    }
    return null;
  }
  if (route === "manage") {
    // Fire Stage 2 usage-telemetry in parallel without blocking Stage 1 mount on slow cold runs
    void startNavHandoffFetch("/api/manage/usage-telemetry", navToken);
    const invBoot = peekBootFetchPromise("/api/manage/inventory?usage=0");
    const critical: Promise<unknown>[] = [
      startNavHandoffFetch("/api/observer/status", navToken),
      startNavHandoffFetch("/api/bridge/capabilities", navToken),
      startNavHandoffFetch("/api/checkup", navToken),
    ];
    if (invBoot) critical.push(invBoot);
    return {
      promise: Promise.all(critical),
      maxWaitMs: 35,
    };
  }
  return null;
}

async function bootstrap() {
  const bootToken = getNavToken();
  if (typeof window !== "undefined") {
    const pathname = window.location.pathname || "/";
    const search = window.location.search || "";
    const routePromise = loadInitialRoute(pathname, search);
    const waitSpec = kickInitialRouteFetches(pathname, search, bootToken);
    if (waitSpec) {
      await Promise.all([routePromise, raceShort(waitSpec.promise, waitSpec.maxWaitMs)]);
    } else {
      await routePromise;
    }
  }
  const rootElement = document.getElementById("root");
  if (rootElement) {
    const root = createRoot(rootElement);
    flushSync(() => {
      root.render(
        <StrictMode>
          <App />
        </StrictMode>,
      );
    });
  }
  // Wipe any unconsumed staged responses immediately after initial mount commits (0 ms post-mount retention)
  clearCommitStaging(bootToken);
}

void bootstrap();
