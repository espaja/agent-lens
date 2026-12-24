import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type PointerEvent,
} from "react";
import { fetchBounties, getCachedBounties, prefetchBounties, prefetchGatePolicy } from "./api/bountyClient";
import { prefetchManageInventory, prefetchSnapshot } from "./api/client";
import { prefetchMatters } from "./api/mattersClient";
import { Overview } from "./components/Overview";
import { BountyHall } from "./components/BountyHall";
import { BountyTopBar, type TopNavRoute } from "./components/BountyTopBar";
import type { BountyMetrics, BountyMode } from "./types/bounty";
import type { ManageIntent, TpTheme } from "./types/lens";
import { t, normalizeLocale, setLocale, useLocale, type Locale } from "./i18n/locale";

const MattersView = lazy(() =>
  import("./components/MattersView").then((module) => ({ default: module.MattersView })),
);
const ReplayView = lazy(() =>
  import("./components/ReplayView").then((module) => ({ default: module.ReplayView })),
);
const ConversationArchive = lazy(() =>
  import("./components/ConversationArchive").then((module) => ({ default: module.ConversationArchive })),
);
const ManageView = lazy(() =>
  import("./components/ManageView").then((module) => ({ default: module.ManageView })),
);
const GuideView = lazy(() =>
  import("./components/GuideView").then((module) => ({ default: module.GuideView })),
);
export interface BountyDraftIntent {
  mode?: BountyMode;
  repoPath?: string;
  objective?: string;
  hardInvariants?: string[];
  worktree?: string;
  sessionId?: string;
}

export interface BountyInspectIntent {
  bountyId: string;
  tab?: "overview" | "diff" | "logs";
}

export { setLocale, useLocale };
export type { Locale };

const THEME_STORAGE_KEY = "tp-lens-theme";
const DEFAULT_METRICS: BountyMetrics = {
  revertRate: 0,
  revertRatePct: "0.0%",
  decisionLatencySec: null,
  purgeRatio: 0,
  purgeRatioPct: "0.0%",
  entryLocked: false,
};

interface LocationState {
  pathname: string;
  search: string;
}

const ROUTE_PATHS: Record<TopNavRoute, string> = {
  bounties: "/",
  tasks: "/tasks",
  matters: "/matters",
  sessions: "/sessions",
  manage: "/manage",
  guide: "/guide",
};

const readLocationState = (): LocationState =>
  typeof window === "undefined"
    ? { pathname: "/", search: "" }
    : { pathname: window.location.pathname || "/", search: window.location.search || "" };

const resolveRoute = (p: string): TopNavRoute => {
  const c = p.replace(/\/+$/, "") || "/";
  if (c === "/tasks") return "tasks";
  if (c === "/matters" || c.startsWith("/matters/")) return "matters";
  if (c === "/sessions" || c.startsWith("/sessions/")) return "sessions";
  if (c === "/manage" || c.startsWith("/manage/")) return "manage";
  if (c === "/guide" || c.startsWith("/guide/")) return "guide";
  return "bounties";
};

const parseBountyDrawerTab = (raw: string | null): "overview" | "diff" | "logs" | undefined =>
  raw === "overview" || raw === "diff" || raw === "logs" ? raw : undefined;

function readInitialTheme(): TpTheme {
  if (typeof window === "undefined") return "paper";
  try {
    return window.localStorage?.getItem(THEME_STORAGE_KEY) === "dark-film" ? "dark-film" : "paper";
  } catch (err) {
    if (typeof document !== "undefined") {
      document.documentElement.dataset.themeStorageFallback =
        err instanceof Error ? err.name : "storage_unavailable";
    }
    return "paper";
  }
}

function buildRouteUrl(
  route: TopNavRoute,
  opts: {
    mockState: string | null;
    lang?: string | null;
    worktree?: string | null;
    bountyId?: string | null;
    sessionId?: string | null;
    diagnose?: boolean;
    event?: string;
    turn?: number | null;
    matterCode?: string | null;
    tab?: "overview" | "diff" | "logs" | null;
  },
): string {
  const params = new URLSearchParams();
  const add = (k: string, v?: string | null) => {
    if (v && v.trim()) params.set(k, v.trim());
  };
  if (route === "sessions") {
    add("worktree", opts.worktree);
    add("bounty", opts.bountyId);
    add("session", opts.sessionId);
    if (opts.diagnose) params.set("diagnose", "1");
    add("event", opts.event);
    if (typeof opts.turn === "number" && Number.isFinite(opts.turn) && opts.turn > 0) {
      params.set("turn", String(Math.floor(opts.turn)));
    }
  } else if (route === "matters") {
    add("matter", opts.matterCode);
  } else if (route === "bounties" || route === "tasks") {
    add("bounty", opts.bountyId);
    add("tab", opts.tab);
  }
  add("mockState", opts.mockState);
  add("lang", opts.lang);
  const qs = params.toString();
  return qs ? `${ROUTE_PATHS[route]}?${qs}` : ROUTE_PATHS[route];
}

function scheduleIdleTask(fn: () => void, timeoutMs = 400): () => void {
  if (typeof window === "undefined") return () => undefined;
  const win = window as Window & {
    requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => number;
    cancelIdleCallback?: (id: number) => void;
  };
  if (typeof win.requestIdleCallback === "function") {
    const id = win.requestIdleCallback(fn, { timeout: timeoutMs });
    return () => {
      win.cancelIdleCallback?.(id);
    };
  }
  const timer = window.setTimeout(fn, 0);
  return () => window.clearTimeout(timer);
}

const readTrimParam = (search: string, key: string): string | null => {
  const v = new URLSearchParams(search).get(key)?.trim();
  return v || null;
};

const parseTurnParam = (search: string): number | null => {
  const raw = readTrimParam(search, "turn");
  if (!raw || !/^\d+$/.test(raw)) return null;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 ? n : null;
};

const readInitialInspectIntent = (loc: LocationState): BountyInspectIntent | null => {
  if (!["tasks", "bounties"].includes(resolveRoute(loc.pathname))) return null;
  const bountyId = readTrimParam(loc.search, "bounty");
  return bountyId ? { bountyId, tab: parseBountyDrawerTab(readTrimParam(loc.search, "tab")) } : null;
};

export function App() {
  const locale = useLocale();
  const [theme, setTheme] = useState<TpTheme>(readInitialTheme);
  const [loc, setLoc] = useState<LocationState>(readLocationState);
  const [metrics, setMetrics] = useState<BountyMetrics>(() => {
    const mock = readTrimParam(readLocationState().search, "mockState");
    return getCachedBounties(mock, mock ? undefined : "all")?.metrics || DEFAULT_METRICS;
  });
  const [bountyDraftIntent, setBountyDraftIntent] = useState<BountyDraftIntent | null>(null);
  const [bountyInspectIntent, setBountyInspectIntent] = useState<BountyInspectIntent | null>(() =>
    readInitialInspectIntent(readLocationState()),
  );
  const [manageIntent, setManageIntent] = useState<ManageIntent | null>(null);
  const [sessionsRefreshTick, setSessionsRefreshTick] = useState(0);

  const activeRoute = useMemo(() => resolveRoute(loc.pathname), [loc.pathname]);
  const { mockState, langParam, worktreeFilter, bountyFilter, sessionFilter, turnFilter, matterFilter } =
    useMemo(
      () => ({
        mockState: readTrimParam(loc.search, "mockState"),
        langParam: normalizeLocale(readTrimParam(loc.search, "lang")) === "zh-CN" ? "zh-CN" : null,
        worktreeFilter: readTrimParam(loc.search, "worktree"),
        bountyFilter: readTrimParam(loc.search, "bounty"),
        sessionFilter: readTrimParam(loc.search, "session"),
        turnFilter: parseTurnParam(loc.search),
        matterFilter: readTrimParam(loc.search, "matter"),
      }),
      [loc.search],
    );

  useEffect(() => {
    const isDark = theme === "dark-film";
    document.documentElement.classList.toggle("dark-film", isDark);
    document.documentElement.dataset.theme = isDark ? "dark" : "light";
    try {
      window.localStorage?.setItem(THEME_STORAGE_KEY, theme);
    } catch (err) {
      document.documentElement.dataset.themeStorageFallback =
        err instanceof Error ? err.name : "storage_unavailable";
    }
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", isDark ? "#111110" : "#FAF9F6");
  }, [theme]);

  useEffect(() => {
    const onPop = () => {
      const nextLoc = readLocationState();
      setLoc(nextLoc);
      const popLang = normalizeLocale(readTrimParam(nextLoc.search, "lang"));
      if (popLang) setLocale(popLang);
      const nextInspect = readInitialInspectIntent(nextLoc);
      if (nextInspect) setBountyInspectIntent(nextInspect);
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  const handleChangeLocale = useCallback((next: Locale) => {
    setLocale(next);
    if (typeof window !== "undefined") setLoc(readLocationState());
  }, []);

  const metricsReqSeqRef = useRef(0);
  const handleMetricsChange = useCallback((nextMetrics: BountyMetrics) => {
    metricsReqSeqRef.current += 1;
    setMetrics(nextMetrics);
  }, []);

  useEffect(() => {
    if (activeRoute === "bounties" || activeRoute === "tasks") {
      metricsReqSeqRef.current += 1;
      return;
    }
    const repoScope = mockState ? undefined : "all";
    const cached = getCachedBounties(mockState, repoScope);
    if (cached?.metrics) setMetrics(cached.metrics);
    const seq = ++metricsReqSeqRef.current;
    let cancelled = false;
    fetchBounties(mockState, undefined, repoScope)
      .then((res) => {
        if (!cancelled && seq === metricsReqSeqRef.current) {
          setMetrics(res.metrics || DEFAULT_METRICS);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled && seq === metricsReqSeqRef.current) {
          document.documentElement.dataset.metricsLoadFallback =
            err instanceof Error ? err.message : "metrics_unavailable";
        }
      });
    return () => {
      cancelled = true;
    };
  }, [activeRoute, mockState]);

  const prefetchRouteData = useCallback(
    (route: TopNavRoute) => {
      const repoScope = mockState ? undefined : "all";
      if (route === "bounties" || route === "tasks") {
        void prefetchBounties(mockState, repoScope);
      } else if (route === "matters") {
        void prefetchMatters(mockState, true);
      } else if (route === "sessions" && mockState) {
        void prefetchSnapshot({ includeSystem: true, mockState });
      } else if (route === "manage") {
        void prefetchManageInventory();
      }
    },
    [mockState],
  );

  useEffect(() => {
    const repoScope = mockState ? undefined : "all";
    return scheduleIdleTask(() => {
      if (activeRoute !== "bounties") {
        void prefetchBounties(mockState, repoScope);
      }
      if (activeRoute !== "matters" && activeRoute !== "bounties") void prefetchMatters(mockState, true);
      if (mockState && activeRoute !== "sessions") void prefetchSnapshot({ includeSystem: true, mockState });

      void prefetchGatePolicy(mockState);
    });
  }, [activeRoute, mockState]);

  const prefetchTarget = useCallback(
    (target: EventTarget | null) => {
      const route =
        target instanceof Element
          ? target.closest<HTMLElement>("[data-nav-tab]")?.getAttribute("data-nav-tab")
          : null;
      if (
        route === "bounties" ||
        route === "matters" ||
        route === "sessions" ||
        route === "manage" ||
        route === "guide"
      ) {
        prefetchRouteData(route);
      }
    },
    [prefetchRouteData],
  );

  const navigate = useCallback(
    (
      route: TopNavRoute,
      opts?: {
        worktree?: string | null;
        bountyId?: string | null;
        sessionId?: string | null;
        diagnose?: boolean;
        event?: string;
        turn?: number | null;
        matterCode?: string | null;
        tab?: "overview" | "diff" | "logs" | null;
      },
    ) => {
      const nextUrl = buildRouteUrl(route, { mockState, lang: langParam, ...opts });
      if (nextUrl !== `${window.location.pathname}${window.location.search}`) {
        window.history.pushState({ route }, "", nextUrl);
      }
      setLoc(readLocationState());
    },
    [mockState, langParam],
  );

  const handleOpenBountyDiff = useCallback(
    (bountyId: string) => {
      const cleaned = bountyId.trim();
      if (!cleaned) {
        navigate("bounties");
        return;
      }
      setBountyInspectIntent({ bountyId: cleaned, tab: "diff" });
      navigate("bounties", { bountyId: cleaned, tab: "diff" });
    },
    [navigate],
  );

  return (
    <div
      className="al-shell"
      data-route={activeRoute}
      onPointerOver={(e: PointerEvent<HTMLDivElement>) => prefetchTarget(e.target)}
      onFocus={(e: FocusEvent<HTMLDivElement>) => prefetchTarget(e.target)}
    >
      <BountyTopBar
        metrics={metrics}
        activeRoute={activeRoute}
        onNavigate={(r) => navigate(r)}
        theme={theme}
        onChangeTheme={setTheme}
        locale={locale}
        onChangeLocale={handleChangeLocale}
      />
      <main className="al-stage">
        <Suspense
          fallback={
            <div className="state-panel" role="status">
              {t("common.status.loading")}
            </div>
          }
        >
          {(activeRoute === "bounties" || activeRoute === "tasks") && (
            <BountyHall
              key={activeRoute}
              theme={theme}
              mockState={mockState}
              draftIntent={bountyDraftIntent}
              onConsumeDraftIntent={() => setBountyDraftIntent(null)}
              inspectIntent={bountyInspectIntent}
              onConsumeInspectIntent={() => setBountyInspectIntent(null)}
              onChangeTheme={setTheme}
              onMetricsChange={handleMetricsChange}
              onJumpToSessions={(target) =>
                navigate("sessions", {
                  worktree: target.worktree,
                  bountyId: target.bountyId,
                  sessionId: target.sessionId ?? null,
                })
              }
            >
              {activeRoute === "bounties" && !bountyFilter && (
                <Overview
                  mockState={mockState}
                  onMatter={(matterCode) => navigate("matters", { matterCode })}
                  onSession={(sessionId, diagnose, event, turn) =>
                    navigate("sessions", { sessionId, diagnose, event, turn })
                  }
                  onTasks={() => navigate("tasks")}
                />
              )}
            </BountyHall>
          )}
          {activeRoute === "matters" &&
            (new URLSearchParams(loc.search).has("replay") && !mockState ? (
              <ReplayView onExit={() => navigate("matters")} />
            ) : (
              <MattersView
                mockState={mockState}
                initialMatterCode={matterFilter}
                onClearInitialMatter={() => navigate("matters")}
                onSelectMatter={(matterCode) => navigate("matters", { matterCode })}
                onJumpToSessionTurn={(sessionId, turnIndex) =>
                  navigate("sessions", { sessionId, turn: turnIndex ?? null })
                }
              />
            ))}
          {activeRoute === "sessions" && (
            <ConversationArchive
              eventFocus={readTrimParam(loc.search, "event")}
              diagnose={readTrimParam(loc.search, "diagnose") === "1"}
              mockState={mockState}
              worktreeFilter={worktreeFilter}
              bountyFilter={bountyFilter}
              sessionFilter={sessionFilter}
              turnFilter={turnFilter}
              refreshTick={sessionsRefreshTick}
              onClearFilter={() => navigate("sessions")}
              onChooseTurn={(sessionId, turn) => navigate("sessions", { sessionId, turn })}
              onJumpToManage={(intent) => {
                setManageIntent(intent);
                navigate("manage");
              }}
              onJumpToBounties={() => navigate("bounties")}
              onOpenBounty={(intent) => {
                if (intent) setBountyDraftIntent(intent);
                navigate("tasks");
              }}
              onOpenBountyDiff={handleOpenBountyDiff}
              onJumpToMatter={(code) => navigate("matters", { matterCode: code ?? null })}
            />
          )}
          {activeRoute === "manage" && (
            <ManageView
              active={true}
              escapeSuppressed={false}
              refreshTick={0}
              intent={manageIntent}
              onConsumeIntent={() => setManageIntent(null)}
              onMutated={() => setSessionsRefreshTick((n) => n + 1)}
              onBackToCockpit={() => navigate("bounties")}
            />
          )}
          {activeRoute === "guide" && <GuideView onNavigate={(r) => navigate(r)} />}
        </Suspense>
      </main>
    </div>
  );
}
